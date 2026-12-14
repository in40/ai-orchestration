"""Serve follow-up rescue tests for `opencode_run`.

A reasoning turn can end with no text part (the reasoning ate the output
budget) or with a failed provider outcome while the serve session stays alive.
That must be retried inside the same session, never answered with the blind CLI
fallback. `requests` is replaced by a scripted fake serve: no network, no
subprocess, no sleep.

Run: python -m pytest it-lead-mcp-server/tests/test_opencode_followup.py -q
"""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from it_lead_mcp_server.utils import opencode_run as mod  # noqa: E402

SID = "ses-build-test"
URL = "http://serve:4097"


def _now_ms():
    return int(time.time() * 1000)


def _asst(parts, error=None):
    msg = {"type": "assistant", "time": {"created": _now_ms()}, "content": list(parts)}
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


class FakeServe:
    """Scripted stand-in for `opencode serve`.

    turns[i] are the snapshots GET /message returns while the i-th prompt is in
    flight (the last one repeats). A snapshot is the list of messages produced
    for that prompt, on top of one stale base message.
    """

    def __init__(self, turns, alive=True):
        # a turn is either one snapshot (list of message dicts) or a list of
        # snapshots returned by successive GETs while that prompt is in flight
        self.turns = [[t] if t and isinstance(t[0], dict) else (t or [[]])
                      for t in turns]
        self.alive = alive
        self.base = [{"type": "user", "time": {"created": 0}}]
        self.prompts = []
        self.k = 0

    # --- fake transport ---
    def post(self, url, **kw):
        if url.endswith("/api/session"):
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
            turn = self.turns[min(len(self.prompts) - 1, len(self.turns) - 1)]
            snap = turn[min(self.k, len(turn) - 1)]
            self.k += 1
            return _Resp(list(self.base) + list(snap))
        if url.endswith("/active"):
            return _Resp([SID] if self.alive else [])
        return _Resp({})

    def delete(self, url, **kw):
        return _Resp(True)

    # --- helpers ---
    @property
    def followups(self):
        return [p for p in self.prompts[1:] if p == mod.FOLLOWUP_NO_TEXT]


class _Clock:
    """time shim for the module: real clock, no-op sleep (poll loops stay fast)."""

    @staticmethod
    def time():
        return time.time()

    @staticmethod
    def sleep(_seconds):
        return None


@pytest.fixture
def serve(monkeypatch):
    monkeypatch.setattr(mod, "_serve_cfg", lambda: (URL, "pw"))
    monkeypatch.setattr(mod, "_serve_up", lambda *a, **k: (URL, "pw"))
    monkeypatch.setattr(mod, "time", _Clock)
    monkeypatch.delenv("OPENCODE_FALLBACK", raising=False)

    def install(turns, alive=True):
        fake = FakeServe(turns, alive=alive)
        monkeypatch.setattr(mod, "requests", fake)
        return fake

    return install


@pytest.fixture
def cli(monkeypatch):
    """Records CLI fallbacks instead of spawning `opencode run`."""
    calls = []

    def fake_cli(agent, workdir, prompt, session, timeout, model):
        calls.append(prompt)
        return True, "CLI TEXT", ""

    monkeypatch.setattr(mod, "_via_cli", fake_cli)
    return calls


def run():
    return mod.opencode_agent("coder", ".", "PROMPT", session=SID, timeout=30)


def test_happy_path_sends_no_followup(serve, cli):
    serve([[_asst([{"type": "text", "text": "DONE"}]), _idle("succeeded")]])
    ok, text, err = run()
    assert (ok, text, err) == (True, "DONE", "")
    assert cli == []


def test_failed_outcome_followup_rescues_without_fallback(serve, cli):
    """(1) outcome=failed -> follow-up -> succeeded with text -> no fallback."""
    fake = serve([
        [_asst([{"type": "reasoning", "text": "thinking"}]), _idle("failed")],
        [_asst([{"type": "text", "text": '{"ok": true}'}]), _idle("succeeded")],
    ])
    ok, text, err = run()
    assert ok and text == '{"ok": true}' and err == ""
    assert len(fake.followups) == 1
    assert cli == []


def test_empty_text_followup_saves(serve, cli):
    """(2) turn ended on a tool-call (no text) -> the follow-up saves it."""
    fake = serve([
        [_asst([{"type": "tool-call", "tool": "shell"}]), _idle("succeeded")],
        [_asst([{"type": "text", "text": "DONE"}]), _idle("succeeded")],
    ])
    ok, text, _ = run()
    assert ok and text == "DONE"
    assert len(fake.followups) == 1
    assert cli == []


def test_empty_text_twice_second_followup_saves(serve, cli):
    """(2b) two textless turns -> the last allowed follow-up still rescues."""
    empty = [_asst([{"type": "reasoning", "text": "r"}]), _idle("succeeded")]
    fake = serve([empty, empty,
                  [_asst([{"type": "text", "text": "DONE"}]), _idle("succeeded")]])
    ok, text, _ = run()
    assert ok and text == "DONE"
    # rescued at the 2nd follow-up; budget (MAX_TEXT_RETRIES) is the ceiling,
    # not a quota — the scenario must not demand the full budget be spent
    assert len(fake.followups) == 2
    assert cli == []


def test_empty_text_retries_exhausted_reports_parts(serve, cli, capsys):
    """(3) empty text and the retries did not help -> error carrying parts=."""
    empty = [_asst([{"type": "reasoning", "text": "r"}]), _idle("succeeded")]
    fake = serve([empty, empty, empty])
    ok, text, err = run()
    assert not ok and text == ""
    assert "parts=" in err and "reasoning" in err and "outcome=succeeded" in err
    assert len(fake.followups) == mod.MAX_TEXT_RETRIES
    assert cli == []                      # never a blind restart
    assert "parts=['reasoning']" in capsys.readouterr().out


def test_failed_outcome_exhausted_reports_parts_no_fallback(serve, cli):
    turn = [_asst([{"type": "tool-call", "tool": "edit"}]), _idle("failed")]
    fake = serve([turn, turn, turn])
    ok, _, err = run()
    assert not ok and "outcome=failed" in err and "parts=" in err
    assert len(fake.followups) == mod.MAX_TEXT_RETRIES
    assert cli == []


def test_followup_skipped_while_session_still_working(serve, cli):
    """(4) no duplicate work: while messages keep arriving, wait instead of prompting."""
    idle_turn = [_asst([{"type": "reasoning", "text": "r"}]), _idle("succeeded")]
    fake = serve([[idle_turn, idle_turn + [_asst([{"type": "text", "text": "DONE"}]),
                                            _idle("succeeded")]]])
    ok, text, _ = run()
    assert ok and text == "DONE"
    assert fake.prompts == ["PROMPT"]     # no follow-up was posted
    assert cli == []


def test_serve_unreachable_falls_back_to_cli(monkeypatch, cli):
    """(4) serve is dead -> CLI fallback exactly as before."""
    monkeypatch.setattr(mod, "_serve_cfg", lambda: (URL, "pw"))
    monkeypatch.setattr(mod, "_serve_up", lambda *a, **k: None)
    monkeypatch.delenv("OPENCODE_FALLBACK", raising=False)
    ok, text, err = run()
    assert ok and text == "CLI TEXT"
    assert cli == ["PROMPT"] and "cli (serve not up)" in err


def test_session_death_falls_back_to_cli(serve, cli):
    """Session left the active list with no new messages -> transport death -> CLI."""
    serve([[]], alive=False)
    ok, text, err = run()
    assert ok and text == "CLI TEXT" and len(cli) == 1
    assert "cli-fallback" in err and "session died" in err


def test_transport_death_without_fallback_flag(serve, cli, monkeypatch):
    """OPENCODE_FALLBACK=0 keeps reporting the serve error instead of the CLI."""
    monkeypatch.setenv("OPENCODE_FALLBACK", "0")
    serve([[]], alive=False)
    ok, text, err = run()
    assert not ok and text == "" and cli == [] and err.startswith("serve:")


def test_dead_after_incomplete_gets_one_wake_and_recovers(serve, cli):
    """P9b (task-aichat-v3-001): serve evicted the session from the active list
    while opencode was still writing the final report — the poller went blind
    and a green build was declared failed. After an incomplete turn a 'dead'
    verdict must first try one wake prompt; a session that answers is alive."""
    fake = serve([
        [_asst([{"type": "reasoning", "text": "r"},
                {"type": "tool-call", "tool": "shell"}]), _idle("succeeded")],
        [[]],  # evicted: base only, not in active -> dead
        [_asst([{"type": "text", "text": "REPORT"}]), _idle("succeeded")],
    ], alive=False)
    ok, text, err = run()
    assert ok and text == "REPORT"
    assert cli == []  # no blind CLI restart
    assert len(fake.prompts) == 3  # original + follow-up + wake
