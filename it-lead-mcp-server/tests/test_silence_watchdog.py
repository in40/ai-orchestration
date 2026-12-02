"""Silence-watchdog tests: 'no steps' must not be reported as 'stuck' while the
workspace is clearly moving. No DB, no network, no threads.

Run: it-lead-mcp-server/venv/bin/python -m pytest it-lead-mcp-server/tests -q
"""
import os
import tempfile
import time

import pytest

from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402

TID = "task-watchdog-test"
ROOT = None  # set per-test by the sandbox fixture below


@pytest.fixture(autouse=True)
def _ws_sandbox(tmp_path, monkeypatch):
    """Sandbox the watchdog's workspace root <tempdir>/oc-builds/<task_id>:
    the real tempdir/oc-builds belongs to the build tree and is not writable
    by a non-root test runner (same pattern as test_artifact_publish)."""
    global ROOT
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    ROOT = str(tmp_path / "oc-builds" / TID)
    yield


def _write(rel, text="x\n"):
    path = os.path.join(ROOT, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)
    return path


def test_missing_workspace_reports_nothing():
    assert T.__new__(T)._workspace_progress(TID, 0) is None


def test_fresh_edits_are_counted_and_cache_noise_ignored():
    _write("app/main.py")
    _write("it-lead-mcp-server/__pycache__/junk.pyc")
    _write("node_modules/pkg/index.js")
    _write("input/photo.png")
    prog = T.__new__(T)._workspace_progress(TID, time.time() - 5)
    assert prog["touched"] == 1, prog          # only the real source file
    assert prog["newest"] > time.time() - 5


def test_old_files_are_not_progress():
    path = _write("app/stale.py")
    old = time.time() - 7200
    os.utime(path, (old, old))
    prog = T.__new__(T)._workspace_progress(TID, time.time() - 3600)
    assert prog["touched"] == 0


def test_short_silence_is_not_an_alert_at_all():
    m = T.__new__(T)
    assert m._silence_verdict(TID, {"ts": time.time() - 60}, time.time()) is None


def test_quiet_but_writing_workspace_is_progress_not_stuck():
    _write("it-lead-mcp-server/utils/task_assignment.py")
    now = time.time()
    beat = {"ts": now - 400, "ws_mark": now - 400}
    ev, detail = T.__new__(T)._silence_verdict(TID, beat, now)
    assert ev == "build_quiet_progress"
    assert "сборка жива" in detail
    assert beat["ws_mark"] >= now - 5, "window must advance, else it re-alerts"


def test_silent_stream_and_frozen_workspace_is_a_real_alert():
    path = _write("app/dead.py")
    old = time.time() - 3600
    os.utime(path, (old, old))
    now = time.time()
    ev, detail = T.__new__(T)._silence_verdict(
        TID, {"ts": now - 400, "ws_mark": now - 400}, now)
    assert ev == "build_silent"
    assert "завис" in detail
