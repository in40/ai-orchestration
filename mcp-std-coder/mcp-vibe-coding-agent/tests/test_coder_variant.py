"""Reasoning-effort variant policy tests (rework MANIFEST item 4).

Operator policy: the coder session starts at variant low for a FIRST build and
escalates to high for a REWORK of a failed tree (build_project called with
base_tree - the needs_revision/rework path seeded by it-lead). The variant
rides the serve session-create body as model.variant; the CLI fallback carries
it as the documented model#variant suffix. Mechanism documented at
dependencies/opencode_run.py::_via_serve/opencode_agent and
dependencies/vibe_coder.py::build_project.

All mocked: no network, no serve, no git, no database.

Run: python -m pytest mcp-std-coder/mcp-vibe-coding-agent/tests/test_coder_variant.py -q
"""
import base64
import importlib.util
import json
import os
import sys
import time
import types
from pathlib import Path

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_PKG = os.path.dirname(_HERE)
if str(_PKG) not in sys.path:
    sys.path.insert(0, str(_PKG))

# --------------------------------------------------------------------------
# helpers for the fake serve (same shapes as test_opencode_followup.py)
# --------------------------------------------------------------------------
SID = "ses-variant-test"
URL = "http://serve:4097"


# NOTE: the builds-root sandbox (tempfile.gettempdir -> tmp_path) that keeps
# these build_project calls out of the live /tmp/oc-builds is an autouse
# fixture in this package's conftest.py, so it applies to every test here.


def _now_ms():
    return int(time.time() * 1000)


def _asst(parts, error=None):
    msg = {"type": "assistant", "time": {"created": _now_ms()},
           "content": list(parts)}
    if error is not None:
        msg["error"] = error
    return msg


def _idle(outcome):
    return {"type": "idle", "time": {"created": _now_ms()}, "outcome": outcome}


class _Resp:
    def __init__(self, data=None, status=200, text=""):
        self._data = data if isinstance(data, dict) else {"data": data}
        self.status_code = status
        self.text = text

    def json(self):
        return self._data


class RecordingServe:
    """Fake serve that records every session-create body and ends the turn
    with a single text report."""

    def __init__(self):
        self.bodies = []
        self.prompts = []
        self.k = 0
        self.base = [{"type": "user", "time": {"created": 0}}]

    def post(self, url, **kw):
        if url.endswith("/api/session"):
            self.bodies.append(json.loads(kw["data"]))
            return _Resp({"id": SID})
        if url.endswith("/prompt"):
            self.prompts.append(json.loads(kw["data"])["text"])
            self.k = 0
            return _Resp(True)
        raise AssertionError("unexpected POST " + url)

    def get(self, url, **kw):
        if url.endswith("/message"):
            if not self.prompts:
                return _Resp(list(self.base))
            return _Resp(list(self.base) +
                         [_asst([{"type": "text", "text": "DONE"}]),
                          _idle("succeeded")])
        if url.endswith("/active"):
            return _Resp([SID])
        return _Resp({})

    def delete(self, url, **kw):
        return _Resp(True)


class _Clock:
    """time shim: real clock, no-op sleep (poll loops stay fast)."""

    @staticmethod
    def time():
        return time.time()

    @staticmethod
    def sleep(_seconds):
        return None


_OR_PATH = os.path.join(_PKG, "dependencies", "opencode_run.py")
_spec = importlib.util.spec_from_file_location(
    "opencode_run_variant_under_test", _OR_PATH)
orun = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(orun)


@pytest.fixture
def serve(monkeypatch):
    monkeypatch.setattr(orun, "_serve_cfg", lambda: (URL, "pw"))
    monkeypatch.setattr(orun, "_serve_up", lambda *a, **k: (URL, "pw"))
    monkeypatch.setattr(orun, "time", _Clock)
    monkeypatch.delenv("OPENCODE_FALLBACK", raising=False)
    fake = RecordingServe()
    monkeypatch.setattr(orun, "requests", fake)
    return fake


# --------------------------------------------------------------------------
# opencode_run: the variant rides the session-create body / CLI model string
# --------------------------------------------------------------------------
def test_serve_session_body_carries_variant(serve):
    ok, text, err = orun.opencode_agent("coder", ".", "PROMPT", session=SID,
                                        timeout=30, variant="high")
    assert ok and text == "DONE" and err == ""
    assert serve.bodies[-1]["model"]["variant"] == "high"


def test_serve_session_body_without_variant(serve):
    ok, _t, _e = orun.opencode_agent("coder", ".", "PROMPT", session=SID,
                                      timeout=30)
    assert ok
    assert "variant" not in serve.bodies[-1]["model"]


def test_cli_fallback_carries_variant_as_suffix(monkeypatch):
    monkeypatch.setattr(orun, "_serve_up", lambda *a, **k: None)
    monkeypatch.delenv("OPENCODE_FALLBACK", raising=False)
    monkeypatch.delenv("OPENCODE_MODEL", raising=False)
    seen = []

    def fake_cli(agent, workdir, prompt, session, timeout, model):
        seen.append(model)
        return True, "CLI TEXT", ""

    monkeypatch.setattr(orun, "_via_cli", fake_cli)
    ok, text, err = orun.opencode_agent("coder", ".", "PROMPT", session=SID,
                                        timeout=30, variant="low")
    assert ok and text == "CLI TEXT"
    assert seen == ["hallogen/qwen3.8-next#low"]


# --------------------------------------------------------------------------
# vibe_coder.build_project: first build -> low, rework (base_tree) -> high
# --------------------------------------------------------------------------
@pytest.fixture
def coder_handlers(vibe_coder_module, monkeypatch):
    """Register the real vibe-coder tools against a stub server (the task
    manager is replaced so no database is touched), same pattern as
    test_build_jobs.py. vibe_coder comes from the conftest fixture, which
    keeps its `from config import ...` working in combined-suite runs."""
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

    vibe_coder = vibe_coder_module
    from types import SimpleNamespace
    h = SimpleNamespace(tools=[], prompts=[], resources=[],
                        notification_manager=None)
    h._execute_tool = lambda t, a: {"error": f"unknown tool {t['name']}"}
    vibe_coder.register_vibe_coding_tool(h)
    # the build body itself is faked: no opencode, no git push in a unit test
    vibe_coder._read_need_info = lambda ws: None
    vibe_coder._push_tree = lambda tid, ws: {"success": True, "git_url": "u",
                                             "files": ["a.py"]}
    return h, vibe_coder


def _capture_variant(monkeypatch, vc):
    """Replace _opencode_coder_build with a recorder of the variant kwarg."""
    captured = []

    def fake(ws, tid, prompt, variant=None):
        captured.append(variant)
        return True, '{"result":"ok"}', ""

    monkeypatch.setattr(vc, "_opencode_coder_build", fake)
    return captured


def test_first_build_runs_coder_at_low_variant(coder_handlers, monkeypatch):
    h, vc = coder_handlers
    captured = _capture_variant(monkeypatch, vc)
    out = h._execute_tool({"name": "build_project"},
                          {"task_id": "variant-first", "manifest": "- a.py: x",
                           "sync": True})
    assert out["success"] is True
    assert captured == ["low"]


def test_rework_build_escalates_to_high_variant(coder_handlers, monkeypatch):
    h, vc = coder_handlers
    captured = _capture_variant(monkeypatch, vc)
    # base_tree seeding clones a repo - fake it so no network is touched
    monkeypatch.setattr(vc, "_clone_repo_auth",
                        lambda repo, dest: Path(dest).mkdir(parents=True,
                                                             exist_ok=True))
    out = h._execute_tool({"name": "build_project"},
                          {"task_id": "variant-rework", "manifest": "- a.py: x",
                           "sync": True,
                           "base_tree": "https://example.com/results.git",
                           "fix_instructions": "fix the bug"})
    assert out["success"] is True
    assert captured == ["high"]


# --------------------------------------------------------------------------
# the coder agent definition defaults to variant low (operator policy)
# --------------------------------------------------------------------------
def test_coder_agent_frontmatter_pins_low_variant():
    p = Path(__file__).resolve().parents[3] / "opencode-agents" / "coder.md"
    assert p.exists(), f"agent file missing: {p}"
    fm = p.read_text().split("---")[1]
    assert "model: hallogen/qwen3.8-next#low" in fm