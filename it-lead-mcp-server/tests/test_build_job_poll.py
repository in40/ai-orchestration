"""build_project job-poll tests (MANIFEST task-1796909889496).

The incident: a legitimate C++/NDK compile ran past the hour and the single
blocking `requests` call to implementation-engineer (read timeout 3600) died
with 'Read timed out', killing a live task at step 89. The pipeline now polls a
build job instead of blocking on it.

Rules under test: the poll loop terminates on done/failed/cancelled, it turns a
vanished job (impl-eng restarted) into a readable error instead of spinning
forever, it keeps the old synchronous call for coders without job support, and
the periodic quiet-progress line is sourced from the job's own status fields.

No network, no threads waiting on real timers: `requests` is a scripted fake
and the poll interval is squeezed.

Run: python -m pytest it-lead-mcp-server/tests/test_build_job_poll.py -q
"""
import threading
import time

import pytest

from it_lead_mcp_server.utils import task_assignment as ta
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T

# the untouched knobs, for the test that asserts the shipped defaults
_ORIG_POLL = ta._build_poll_seconds
_ORIG_QUIET = ta._build_quiet_log_seconds
_ORIG_MAX = ta._build_max_seconds


@pytest.fixture(autouse=True)
def _no_real_serve_probe(monkeypatch):
    """Keep the poll loop hermetic.

    `_poll_build_job` reports quiet progress through
    `opencode_run.session_progress`, imported inside the function - so the
    scripted `ta.requests` fake never covers it and every status poll reaches
    for the real `opencode serve`. When that serve is slow or degraded each
    probe burns its 15 s read timeout and the whole suite blows past the CI
    budget. The probe is a progress line only: stub it to "no serve".
    """
    from it_lead_mcp_server.utils import opencode_run

    monkeypatch.setattr(opencode_run, "session_progress", lambda sid: (None, ""))


class _Clock:
    """A clock that burns `step` seconds per read: windows measured in minutes
    become testable in milliseconds without sleeping."""

    def __init__(self, start=1_000.0, step=60.0):
        self.t = start
        self.step = step

    def time(self):
        self.t += self.step
        return self.t


class _FakeRequests:
    """Scripted transport: each entry is either a dict (the JSON body) or an
    exception to raise. Calls beyond the script repeat the last entry."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def post(self, url, json=None, timeout=None, **kw):
        self.calls.append({"url": url, "body": json, "timeout": timeout})
        item = self.script.pop(0) if len(self.script) > 1 else (
            self.script[0] if self.script else {})
        if isinstance(item, Exception):
            raise item
        return type("R", (), {"json": lambda *a, **k: item})()


class _Mgr:
    """Borrows the real transport methods; storage and logging are stubs."""
    _coder_tool_call = T._coder_tool_call
    _coder_supports_build_jobs = T._coder_supports_build_jobs
    _coder_build_project = T._coder_build_project
    _poll_build_job = T._poll_build_job
    _log_build_quiet = T._log_build_quiet
    BUILD_JOB_MISS_LIMIT = T.BUILD_JOB_MISS_LIMIT

    def __init__(self):
        self.activity = []

    def _log_activity(self, task_id, event, agent=None, detail=""):
        self.activity.append({"event": event, "agent": agent, "detail": detail})


@pytest.fixture(autouse=True)
def _fast_poll(monkeypatch):
    """Hermeticity: the poll cadence and the quiet-log window are ops knobs read
    at call time; the job-capability cache is process-global."""
    monkeypatch.setattr(ta, "_build_poll_seconds", lambda: 0.01)
    monkeypatch.setattr(ta, "_build_quiet_log_seconds", lambda: 0.05)
    monkeypatch.setattr(ta, "_build_max_seconds", lambda: 3600)
    # session_progress (the OSError branch of _poll_build_job) reads
    # OPENCODE_SERVE_URL from the environment and makes a REAL http call:
    # a live serve answering with a JSON error parses as "session alive,
    # 0 steps" (0 is not None), misses never accumulate and the poll loop
    # spins forever. Unsetting the vars makes the probe answer "no serve"
    # immediately, as this file's no-network promise requires.
    monkeypatch.delenv("OPENCODE_SERVE_URL", raising=False)
    monkeypatch.delenv("OPENCODE_SERVE_PASSWORD", raising=False)
    ta._BUILD_JOB_CAPS.clear()
    yield
    ta._BUILD_JOB_CAPS.clear()


def _rpc(name, payload):
    """A JSON-RPC tools/call response wrapping `payload`."""
    return {"result": {"result": payload}}


def _tools_list(with_jobs=True):
    tools = [{"name": "build_project"}, {"name": "resume_build"}]
    if with_jobs:
        tools.append({"name": "build_status"})
    return {"result": {"tools": tools}}


def _running(**kw):
    st = {"job_id": "j1", "status": "running", "steps_count": 3, "last_step": "edit a.py",
          "files_changed": 2, "mtime_newest": time.time()}
    st.update(kw)
    return st


# --------------------------------------------------------------------------
# capability detection + back-compat
# --------------------------------------------------------------------------
def test_job_support_is_probed_once_and_cached(monkeypatch):
    m = _Mgr()
    fr = _FakeRequests([_tools_list()])
    monkeypatch.setattr(ta, "requests", fr)
    assert m._coder_supports_build_jobs("http://coder/mcp") is True
    assert m._coder_supports_build_jobs("http://coder/mcp") is True
    assert len(fr.calls) == 1                      # cached, not re-probed


def test_coder_without_job_support_keeps_the_blocking_call(monkeypatch):
    """Item 4: an older implementation-engineer must keep working unchanged."""
    m = _Mgr()
    done = {"git_url": "u", "files": ["a.py"]}
    fr = _FakeRequests([_tools_list(with_jobs=False), _rpc("build_project", done)])
    monkeypatch.setattr(ta, "requests", fr)
    out = m._coder_build_project("t", "http://coder/mcp", {"manifest": "m"},
                                 threading.Event())
    assert out == done
    sent = fr.calls[-1]["body"]["params"]
    assert sent["name"] == "build_project" and sent["arguments"]["sync"] is True
    assert fr.calls[-1]["timeout"] == 3600         # the legacy long read timeout


# --------------------------------------------------------------------------
# the happy path: start -> poll -> done
# --------------------------------------------------------------------------
def test_job_starts_then_polls_then_returns_the_result(monkeypatch):
    m = _Mgr()
    result = {"success": True, "git_url": "u", "files": ["a.py"]}
    script = [
        _tools_list(),
        _rpc("build_project", {"job_id": "j1", "status": "started"}),
        _rpc("build_status", _running()),
        _rpc("build_status", _running(steps_count=9, files_changed=5)),
        _rpc("build_status", {"job_id": "j1", "status": "done", "steps_count": 12,
                              "last_step": "done", "files_changed": 7,
                              "mtime_newest": time.time(), "result": result}),
    ]
    monkeypatch.setattr(ta, "requests", _FakeRequests(script))
    out = m._coder_build_project("t", "http://coder/mcp", {"manifest": "m"},
                                 threading.Event())
    assert out == result
    names = [c["body"]["params"]["name"] for c in ta.requests.calls
             if isinstance(c["body"].get("params"), dict) and "name" in c["body"]["params"]]
    assert names[0] == "build_project" and names[1] == "build_status"
    assert any(a["event"] == "build_job_started" for a in m.activity)


def test_quiet_progress_is_logged_from_the_job_fields(monkeypatch):
    """Item 2: every window the pipeline says 'the build is alive', using the
    job's own steps/files/mtime - the SSE stream is silent in CLI fallback."""
    m = _Mgr()
    monkeypatch.setattr(ta, "_build_quiet_log_seconds", lambda: 300)
    monkeypatch.setattr(ta, "time", _Clock(step=200.0))
    now = 1_000.0
    script = [
        _tools_list(),
        _rpc("build_project", {"job_id": "j1", "status": "started"}),
        _rpc("build_status", _running(mtime_newest=now)),
        _rpc("build_status", _running(steps_count=20, files_changed=9,
                                      mtime_newest=now + 300)),
        _rpc("build_status", _running(steps_count=20, files_changed=9,
                                      mtime_newest=now + 300)),
        _rpc("build_status", _running(steps_count=20, files_changed=9,
                                      mtime_newest=now + 300)),
        _rpc("build_status", {"job_id": "j1", "status": "done", "result": {"ok": 1}}),
    ]
    monkeypatch.setattr(ta, "requests", _FakeRequests(script))
    out = m._coder_build_project("t", "http://coder/mcp", {"manifest": "m"},
                                 threading.Event())
    assert out == {"ok": 1}
    events = [a["event"] for a in m.activity]
    assert "build_quiet_progress" in events          # steps moved
    assert "build_silent" in events                  # then it stopped moving


# --------------------------------------------------------------------------
# failure paths
# --------------------------------------------------------------------------
def test_failed_job_reports_the_coder_error(monkeypatch):
    m = _Mgr()
    payload = {"error": "build_project produced invalid python: app.py line 3"}
    script = [
        _tools_list(),
        _rpc("build_project", {"job_id": "j1", "status": "started"}),
        _rpc("build_status", dict(_running(), status="failed",
                                  error=payload["error"], result=payload)),
    ]
    monkeypatch.setattr(ta, "requests", _FakeRequests(script))
    out = m._coder_build_project("t", "http://coder/mcp", {"manifest": "m"},
                                 threading.Event())
    assert "invalid python" in out["error"]


def test_cancelled_job_reports_cancellation(monkeypatch):
    m = _Mgr()
    script = [
        _tools_list(),
        _rpc("build_project", {"job_id": "j1", "status": "started"}),
        _rpc("build_status", dict(_running(), status="cancelled",
                                  error="aborted by operator")),
    ]
    monkeypatch.setattr(ta, "requests", _FakeRequests(script))
    out = m._coder_build_project("t", "http://coder/mcp", {"manifest": "m"},
                                 threading.Event())
    assert out["error"] == "aborted by operator"


def test_vanished_job_is_an_error_not_an_infinite_loop(monkeypatch):
    """The impl-eng restarted mid-build: its job registry is in-memory, so the
    id is simply gone. Three unknown answers and the pipeline gets a clear
    failure instead of polling forever."""
    m = _Mgr()
    script = [
        _tools_list(),
        _rpc("build_project", {"job_id": "j1", "status": "started"}),
        _rpc("build_status", {"job_id": "j1", "status": "unknown",
                              "error": "unknown build job: j1"}),
    ]
    fr = _FakeRequests(script)
    monkeypatch.setattr(ta, "requests", fr)
    started = time.time()
    out = m._coder_build_project("t", "http://coder/mcp", {"manifest": "m"},
                                 threading.Event())
    assert "is gone on the coder" in out["error"]
    assert time.time() - started < 10              # bounded, not a hang
    polls = [c for c in fr.calls
             if isinstance(c["body"].get("params"), dict)
             and c["body"]["params"].get("name") == "build_status"]
    assert len(polls) == m.BUILD_JOB_MISS_LIMIT


def test_unreachable_coder_gives_up_after_the_miss_limit(monkeypatch):
    m = _Mgr()
    script = [
        _tools_list(),
        _rpc("build_project", {"job_id": "j1", "status": "started"}),
        OSError("connection reset"),
    ]
    monkeypatch.setattr(ta, "requests", _FakeRequests(script))
    started = time.time()
    out = m._coder_build_project("t", "http://coder/mcp", {"manifest": "m"},
                                 threading.Event())
    assert "unreachable" in out["error"] and "restarted" in out["error"]
    assert time.time() - started < 10


def test_deadline_stops_a_never_ending_running_job(monkeypatch):
    """A coder stuck in 'running' forever still cannot outlive BUILD_MAX_SECONDS:
    the caller's own deadline is the backstop when the service never answers."""
    m = _Mgr()
    monkeypatch.setattr(ta, "time", _Clock(step=600.0))
    script = [
        _tools_list(),
        _rpc("build_project", {"job_id": "j1", "status": "started"}),
        _rpc("build_status", _running()),
    ]
    monkeypatch.setattr(ta, "requests", _FakeRequests(script))
    started = time.time()
    out = m._coder_build_project("t", "http://coder/mcp", {"manifest": "m"},
                                 threading.Event())
    assert "BUILD_MAX_SECONDS" in out["error"]
    assert time.time() - started < 15                # bounded, not a hang


def test_stop_event_ends_the_poll_at_once(monkeypatch):
    m = _Mgr()
    script = [
        _tools_list(),
        _rpc("build_project", {"job_id": "j1", "status": "started"}),
        _rpc("build_status", _running()),
    ]
    monkeypatch.setattr(ta, "requests", _FakeRequests(script))
    stop = threading.Event()
    stop.set()
    out = m._coder_build_project("t", "http://coder/mcp", {"manifest": "m"}, stop)
    assert "cancelled" in out["error"]


# --------------------------------------------------------------------------
# transport plumbing
# --------------------------------------------------------------------------
def test_tool_call_unwraps_the_double_result_envelope(monkeypatch):
    m = _Mgr()
    monkeypatch.setattr(ta, "requests",
                        _FakeRequests([_rpc("build_status", {"status": "done"})]))
    assert m._coder_tool_call("http://coder/mcp", "build_status", {}, 5) == {"status": "done"}


def test_build_transport_knobs_have_safe_defaults(monkeypatch):
    """The autouse fixture squeezes the cadence for speed; this test checks the
    real defaults, so it calls the untouched functions."""
    monkeypatch.delenv("BUILD_POLL_SECONDS", raising=False)
    monkeypatch.delenv("BUILD_QUIET_LOG_SECONDS", raising=False)
    monkeypatch.delenv("BUILD_MAX_SECONDS", raising=False)
    monkeypatch.delenv("OPENCODE_BUILD_TIMEOUT", raising=False)
    assert _ORIG_POLL() == 30                      # poll every 30 s
    assert _ORIG_QUIET() == 300                    # quiet line every 5 min
    assert _ORIG_MAX() == 4 * 3600                 # 4 h, not a hard hour
    monkeypatch.setenv("BUILD_MAX_SECONDS", "10800")
    assert _ORIG_MAX() == 10800
    monkeypatch.setenv("BUILD_MAX_SECONDS", "junk")
    assert _ORIG_MAX() == 4 * 3600
