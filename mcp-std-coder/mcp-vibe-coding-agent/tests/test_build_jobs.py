"""build_project job-mode tests (MANIFEST task-1796909889496).

The incident: a legitimate C++/NDK compile ran past the caller's 3600 s read
timeout and a live task died at step 89. build_project is a job now: it answers
with a job_id, compiles in a background thread, and the caller polls.

No network, no opencode, no database: the build worker is a plain callable and
the coder's serve API is absent (session_progress degrades to the workspace).

Run: python -m pytest mcp-std-coder/mcp-vibe-coding-agent/tests/test_build_jobs.py -q
"""
import importlib.util
import os
import sys
import threading
import time
import types
from pathlib import Path

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_PKG = os.path.dirname(_HERE)
if str(_PKG) not in sys.path:
    sys.path.insert(0, str(_PKG))

# imported as part of the package on purpose: vibe_coder does `from .build_jobs
# import ...`, so the tests must share that very module object (one registry).
from dependencies import build_jobs as bj  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_jobs(monkeypatch):
    """Hermeticity: BUILD_MAX_SECONDS is an ops knob read at call time, and the
    job registry is process-global. Pin the default and start from empty."""
    monkeypatch.delenv("BUILD_MAX_SECONDS", raising=False)
    monkeypatch.delenv("OPENCODE_BUILD_TIMEOUT", raising=False)
    bj.reset_build_jobs()
    yield
    bj.reset_build_jobs()


def _wait(jid, timeout=5.0):
    """Poll until the job leaves 'running' (never sleeps on a wedged test)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = bj.build_job_status(jid)
        if st and st["status"] != "running":
            return st
        time.sleep(0.02)
    raise AssertionError(f"job {jid} still running after {timeout}s: {bj.build_job_status(jid)}")


# --------------------------------------------------------------------------
# BUILD_MAX_SECONDS: the internal limit is 4 h, not a hard hour
# --------------------------------------------------------------------------
def test_build_max_seconds_defaults_to_four_hours():
    assert bj.build_max_seconds() == 4 * 3600


def test_build_max_seconds_from_env(monkeypatch):
    monkeypatch.setenv("BUILD_MAX_SECONDS", "7200")
    assert bj.build_max_seconds() == 7200


def test_build_max_seconds_legacy_name(monkeypatch):
    monkeypatch.setenv("OPENCODE_BUILD_TIMEOUT", "1800")
    assert bj.build_max_seconds() == 1800


def test_build_max_seconds_garbage_falls_back(monkeypatch):
    monkeypatch.setenv("BUILD_MAX_SECONDS", "not-a-number")
    assert bj.build_max_seconds() == 4 * 3600


# --------------------------------------------------------------------------
# job lifecycle: start -> poll -> terminal
# --------------------------------------------------------------------------
def test_job_starts_immediately_and_completes(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    gate = threading.Event()

    def worker(args, job):
        gate.wait(2)
        return {"success": True, "git_url": "u", "files": ["a.py"]}

    res = bj.start_build_job({"task_id": "t1", "manifest": "- a.py"}, worker,
                             workspace=tmp_path)
    # the answer comes back before the build is over - that is the whole point
    assert res["status"] == "started" and res["job_id"] and res["task_id"] == "t1"
    running = bj.build_job_status(res["job_id"])
    assert running["status"] == "running"
    for key in ("steps_count", "last_step", "files_changed", "mtime_newest"):
        assert key in running

    gate.set()
    done = _wait(res["job_id"])
    assert done["status"] == "done"
    assert done["result"]["git_url"] == "u"
    assert "error" not in done


def test_job_failure_carries_the_error():
    def worker(args, job):
        return {"error": "build_project agent failed: rc=1"}

    res = bj.start_build_job({"task_id": "t2"}, worker)
    st = _wait(res["job_id"])
    assert st["status"] == "failed"
    assert "rc=1" in st["error"]
    assert st["result"]["error"]                      # caller still gets the payload


def test_job_crash_is_a_failure_not_a_lost_job():
    def worker(args, job):
        raise RuntimeError("disk gone")

    st = _wait(bj.start_build_job({"task_id": "t3"}, worker)["job_id"])
    assert st["status"] == "failed" and "disk gone" in st["error"]


def test_unknown_job_has_no_status():
    assert bj.build_job_status("build-nope-00000000") is None


def test_progress_comes_from_the_workspace(tmp_path):
    """files_changed / mtime_newest are how a caller tells slow from wedged when
    opencode runs in the CLI fallback and streams no steps at all."""
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.py").write_text("y = 2\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "junk").write_text("ignored\n")
    files, newest = bj.tree_progress(tmp_path, time.time() - 5)
    assert files == 2 and newest > 0
    assert bj.tree_progress(tmp_path / "missing") == (0, 0.0)


def test_monitor_marks_overdue_job_failed(tmp_path, monkeypatch):
    """A wedged build must still reach a terminal state: BUILD_MAX_SECONDS is
    enforced by the monitor, not by the (absent) caller."""
    monkeypatch.setattr(bj, "PROGRESS_INTERVAL_SECONDS", 0.05)
    started = {"job": None}

    def worker(args, job):
        started["job"] = job
        job["cancel"].wait(30)
        return {"error": "cancelled"}

    res = bj.start_build_job({"task_id": "t4"}, worker, workspace=tmp_path)
    bj._JOBS[res["job_id"]]["deadline"] = time.time() - 1   # budget already spent
    st = _wait(res["job_id"], timeout=5)
    assert st["status"] == "failed"
    assert "BUILD_MAX_SECONDS" in st["error"]
    assert started["job"]["cancel"].is_set()   # the worker is told to stop


# --------------------------------------------------------------------------
# cancellation
# --------------------------------------------------------------------------
def test_abort_marks_job_cancelled_and_signals_the_worker():
    def worker(args, job):
        job["cancel"].wait(5)
        return {"error": "aborted"}

    res = bj.start_build_job({"task_id": "t5"}, worker)
    assert bj.build_job_status(res["job_id"])["status"] == "running"
    assert bj.abort_build_jobs_for_task("t5") == 1
    st = bj.build_job_status(res["job_id"])
    assert st["status"] == "cancelled"
    assert st["error"] == "aborted by operator"


def test_abort_of_a_finished_job_is_a_noop():
    def worker(args, job):
        return {"success": True}

    res = bj.start_build_job({"task_id": "t6"}, worker)
    _wait(res["job_id"])
    assert bj.abort_build_jobs_for_task("t6") == 0
    assert bj.build_job_status(res["job_id"])["status"] == "done"


def test_kill_build_children_ignores_unrelated_processes(tmp_path):
    # nothing in this test has the workspace path in its cmdline
    assert bj.kill_build_children(tmp_path / "definitely-not-a-path") == 0
    assert bj.kill_build_children("") == 0


# --------------------------------------------------------------------------
# the tool surface: job mode by default, sync=true for back-compat
# --------------------------------------------------------------------------
@pytest.fixture(scope="module")
def coder_handlers(vibe_coder_module):
    """Register the real vibe-coder tools against a stub server: the task
    manager is replaced so no database is touched. vibe_coder comes from the
    conftest fixture, which keeps its `from config import ...` working in
    combined-suite runs."""
    stub = types.ModuleType("dependencies.postgres_task_manager")

    class TaskStatus:
        PENDING, RUNNING, COMPLETED, FAILED = "p", "r", "c", "f"

    class _TM:
        def __init__(self, *a, **k):
            pass

        def __getattr__(self, n):
            return lambda *a, **k: None

    stub.TaskStatus = TaskStatus
    stub.create_task_manager = lambda *a, **k: _TM()
    stub.PostgresTaskManager = _TM
    sys.modules.setdefault("dependencies.postgres_task_manager", stub)
    if "dependencies.postgres_task_manager" not in sys.modules:
        sys.modules["dependencies.postgres_task_manager"] = stub

    vibe_coder = vibe_coder_module
    from types import SimpleNamespace
    h = SimpleNamespace(tools=[], prompts=[], resources=[], notification_manager=None)
    h._execute_tool = lambda t, a: {"error": f"unknown tool {t['name']}"}
    vibe_coder.register_vibe_coding_tool(h)
    # the build body itself is faked: no opencode, no git push in a unit test
    vibe_coder._opencode_coder_build = lambda ws, tid, p, variant=None: (True, '{"result":"ok"}', "")
    vibe_coder._read_need_info = lambda ws: None
    vibe_coder._push_tree = lambda tid, ws: {"success": True, "git_url": "u",
                                             "files": ["a.py"]}
    return h, vibe_coder


def test_build_status_tool_is_registered(coder_handlers):
    h, _ = coder_handlers
    assert any(t["name"] == "build_status" for t in h.tools)


def test_build_project_returns_a_job_and_builds_in_background(coder_handlers):
    h, _ = coder_handlers
    res = h._execute_tool({"name": "build_project"},
                          {"task_id": "jobmode", "manifest": "- a.py: x"})
    assert res["status"] == "started" and res["job_id"]
    st = _wait(res["job_id"])
    assert st["status"] == "done" and st["result"]["git_url"] == "u"
    # the same status through the tool surface the caller actually uses
    via_tool = h._execute_tool({"name": "build_status"}, {"job_id": res["job_id"]})
    assert via_tool["status"] == "done" and via_tool["result"]["git_url"] == "u"


def test_build_status_tool_on_an_unknown_job(coder_handlers):
    h, _ = coder_handlers
    st = h._execute_tool({"name": "build_status"}, {"job_id": "build-gone-00000000"})
    assert st["status"] == "unknown" and "unknown build job" in st["error"]


def test_sync_mode_keeps_the_old_blocking_behaviour(coder_handlers):
    """Back-compat (MANIFEST item 4): resume_build and other existing callers
    must not have to learn about jobs in one go."""
    h, _ = coder_handlers
    before = bj.job_count()
    out = h._execute_tool({"name": "build_project"},
                          {"task_id": "syncmode", "manifest": "- a.py: x",
                           "sync": True})
    assert out["success"] is True and out["git_url"] == "u"
    assert bj.job_count() == before            # no job was created


def test_abort_build_tool_cancels_the_running_job(coder_handlers):
    h, _ = coder_handlers

    def slow(args, job):
        job["cancel"].wait(5)
        return {"error": "aborted"}

    res = bj.start_build_job({"task_id": "abortme"}, slow)
    out = h._execute_tool({"name": "abort_build"}, {"task_id": "abortme"})
    assert out["success"] is True and out["jobs_cancelled"] == 1
    assert bj.build_job_status(res["job_id"])["status"] == "cancelled"


def test_get_build_route_is_registered(coder_handlers):
    pytest.importorskip("fastapi")
    _, vc = coder_handlers
    from fastapi import FastAPI
    app = FastAPI()
    vc._register_build_http_routes(app)
    paths = {getattr(r, "path", None) for r in app.routes}
    assert "/build/{job_id}" in paths
