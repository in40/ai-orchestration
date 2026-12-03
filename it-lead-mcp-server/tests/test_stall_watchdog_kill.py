"""Stall-watchdog kill-detector tests: the decision must consider BOTH liveness
signals (agent steps and workspace file mtimes) and must never touch tasks that
wait on a human. Pure decision function - no DB, no network, no threads.

Run: it-lead-mcp-server/venv/bin/python -m pytest it-lead-mcp-server/tests -q
"""
import time

import pytest

from it_lead_mcp_server.utils.task_assignment import (  # noqa: E402
    TaskAssignmentManager as T, _stall_kill_minutes)

M = 60.0


@pytest.fixture(autouse=True)
def _default_stall_threshold(monkeypatch):
    """Hermeticity: STALL_KILL_MINUTES is an ops knob read at call time, and
    the deploy host exports it (e.g. 240 on the flux2 box). The rule under
    test here is the documented default (10 min), so pin it - otherwise the
    suite passes or fails depending on where it is run. Tests that exercise
    the knob itself set their own value and are unaffected."""
    monkeypatch.delenv("STALL_KILL_MINUTES", raising=False)


def _dec(status="in_progress", md=None, steps_min_ago=30, ws_min_ago=30,
         now=None, kill_min=None):
    """steps_min_ago / ws_min_ago: minutes since the last signal;
    ws_min_ago=None means 'no workspace yet' (no second signal)."""
    now = now or time.time()
    ws = None if ws_min_ago is None else now - ws_min_ago * M
    return T.__new__(T)._stall_kill_decision(
        status, md or {}, now, now - steps_min_ago * M, ws, kill_min=kill_min)


# --- the two-signal rule -----------------------------------------------------

def test_both_signals_quiet_is_a_kill():
    assert _dec(steps_min_ago=25, ws_min_ago=15) == ("kill", 15)


def test_fresh_workspace_edits_mean_alive_even_without_steps():
    # CLI fallback: serve streams no steps, but the coder keeps writing files
    assert _dec(steps_min_ago=60, ws_min_ago=2) is None


def test_fresh_steps_mean_alive_even_with_frozen_workspace():
    assert _dec(steps_min_ago=1, ws_min_ago=90) is None


def test_silence_below_threshold_is_not_a_kill():
    assert _dec(steps_min_ago=9, ws_min_ago=9) is None


def test_no_workspace_falls_back_to_steps_signal():
    assert _dec(steps_min_ago=30, ws_min_ago=None) == ("kill", 30)
    assert _dec(steps_min_ago=5, ws_min_ago=None) is None


def test_threshold_comes_from_env_with_default_10(monkeypatch):
    monkeypatch.delenv("STALL_KILL_MINUTES", raising=False)
    assert _stall_kill_minutes() == 10
    assert _dec(steps_min_ago=11, ws_min_ago=11, kill_min=None) == ("kill", 11)
    monkeypatch.setenv("STALL_KILL_MINUTES", "30")
    assert _stall_kill_minutes() == 30
    assert _dec(steps_min_ago=11, ws_min_ago=11) is None
    monkeypatch.setenv("STALL_KILL_MINUTES", "junk")  # bad value -> default
    assert _stall_kill_minutes() == 10


# --- tasks waiting on a human are never touched ------------------------------

def test_awaiting_input_is_never_killed():
    assert _dec(status="awaiting_input", steps_min_ago=600, ws_min_ago=600) is None


def test_pending_clarification_is_never_killed():
    md = {"clarifications": [{"field": "SPEC_APPROVAL", "status": "pending"}]}
    assert _dec(md=md, steps_min_ago=600, ws_min_ago=600) is None


def test_answered_clarification_does_not_block_the_kill():
    md = {"clarifications": [{"field": "SPEC_APPROVAL", "status": "answered"}]}
    assert _dec(md=md, steps_min_ago=20, ws_min_ago=20) == ("kill", 20)


def test_pending_permission_is_never_killed():
    md = {"pending_permission": {"request_id": "r1", "session_id": "s1"}}
    assert _dec(md=md, steps_min_ago=600, ws_min_ago=600) is None


def test_finished_or_cancelled_statuses_are_ignored():
    for st in ("done", "failed", "cancelled", "needs_revision", "queued"):
        assert _dec(status=st, steps_min_ago=600, ws_min_ago=600) is None


def test_rework_in_progress_is_a_valid_kill_target():
    assert _dec(status="rework_in_progress", steps_min_ago=15,
                ws_min_ago=15) == ("kill", 15)


# --- the 2-kill cap -----------------------------------------------------------

def test_first_and_second_kill_then_give_up():
    assert _dec(md={"watchdog_kills": 0}) == ("kill", 30)
    assert _dec(md={"watchdog_kills": 1}) == ("kill", 30)
    assert _dec(md={"watchdog_kills": 2}) == ("give_up", 30)
    assert _dec(md={"watchdog_kills": 5}) == ("give_up", 30)


def test_garbage_counter_treated_as_zero():
    assert _dec(md={"watchdog_kills": "oops"}) == ("kill", 30)
