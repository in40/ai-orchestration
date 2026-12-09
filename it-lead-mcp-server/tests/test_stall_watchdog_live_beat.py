"""Stall-watchdog 'live thread on a dead build' tests (follow-up to #29/#41,
pattern of test_stall_watchdog_kill.py / test_stall_watchdog_queued.py).

The incident: flux2's coder session hung at 16:26 with 0 steps and 0 file
edits, while the pipeline thread sat alive inside a 3600 s build call and kept
refreshing last_beat. The sweep picked candidates by `last_beat < now() - 20min`,
so a live heartbeat meant 'task is healthy' and the step/workspace silence was
never analysed - the watchdog stayed silent for 25 min and an operator had to
free the slot by hand.

The rule under test: candidates are EVERY in_progress/rework_in_progress task,
and the verdict is taken from agent_step + workspace mtimes alone. The
heartbeat is not a signal any more. Pure decision + DB-side path, no Postgres,
no network, no threads.

Run: it-lead-mcp-server/venv/bin/python -m pytest it-lead-mcp-server/tests -q
"""
import time

import pytest

from it_lead_mcp_server.utils import task_assignment as ta
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T

M = 60.0


@pytest.fixture(autouse=True)
def _default_watchdog_knobs(monkeypatch):
    """Hermeticity (same pattern as the #29/#41 suites): STALL_KILL_MINUTES is
    an ops knob read at call time and the deploy host exports its own value.
    The rules under test are the documented defaults, so pin them."""
    monkeypatch.delenv("STALL_KILL_MINUTES", raising=False)
    monkeypatch.setattr(ta, "SLOT_WAIT_LOG_SECONDS", 1800.0)


def _acts(*names, mins_ago=0.0):
    """Activity log entries in order, all `mins_ago` minutes in the past
    (same shape task_storage.log_activity writes)."""
    ts = time.time() - mins_ago * M
    return [{"ts": ts, "event": n, "agent": "it-lead"} for n in names]


def _step_acts(step_min_ago, run_min_ago=None):
    """A run that started `run_min_ago` minutes ago and passed its last agent
    step `step_min_ago` minutes ago."""
    run_min_ago = step_min_ago if run_min_ago is None else run_min_ago
    return (_acts("task_assigned", "build_project", mins_ago=run_min_ago)
            + _acts("agent_step", mins_ago=step_min_ago))


class _Store:
    def __init__(self, task, activity):
        self.task = task
        self.activity = activity

    def get_task(self, task_id):
        return self.task

    def get_task_activity(self, task_id):
        return self.activity


class _Mgr:
    """Borrows the real DB-side watchdog path; everything external mocked.
    ws_min_ago=None means 'the workspace dir does not exist yet'."""
    _stall_act = T._stall_act
    _stall_kill_decision = T._stall_kill_decision
    _slot_wait_visible = T._slot_wait_visible
    _md_of = T._md_of
    _abort_build_session = T._abort_build_session  # no routing_engine -> safe no-op

    def __init__(self, activity, md=None, ws_min_ago=None, status="in_progress"):
        self.task_storage = _Store({"status": status, "metadata": md or {}}, activity)
        self.ws_min_ago = ws_min_ago
        self.events = []
        self.statuses = []
        self.merged = {}
        self.restarts = []

    def _workspace_progress(self, task_id, since):
        if self.ws_min_ago is None:
            return None
        return {"newest": time.time() - self.ws_min_ago * M,
                "touched": 1, "scanned": 4}

    def _merge_metadata(self, task_id, patch):
        self.task_storage.task.setdefault("metadata", {}).update(patch)
        self.merged.update(patch)

    def _log_activity(self, task_id, event, agent=None, detail=None):
        self.events.append(event)

    def _update_task_status(self, tid, status, reason="", **kw):
        self.statuses.append(status)

    def restart_task(self, task_id, from_step=None, **kw):
        self.restarts.append(from_step)
        return {"success": True}


# --- (1) live heartbeat + 15 min of step/workspace silence -> kill -----------

def test_live_heartbeat_and_silent_build_is_killed():
    # idle_s=0: the pipeline thread is alive (last_beat fresh) - flux2
    m = _Mgr(_step_acts(15), ws_min_ago=15)
    m._stall_act("t1", "in_progress", 0)
    assert "pipeline_stalled" in m.events
    assert "watchdog_kill" in m.events
    assert m.statuses == ["needs_revision"]
    assert m.restarts == ["build"]
    assert m.merged.get("watchdog_kills") == 1


def test_rework_in_progress_is_a_candidate_too():
    m = _Mgr(_step_acts(15), ws_min_ago=15, status="rework_in_progress")
    m._stall_act("t1", "rework_in_progress", 0)
    assert "watchdog_kill" in m.events


def test_build_with_no_step_at_all_is_measured_from_the_run_start():
    # 0 steps ever: 'no steps' is not 'steps just now' - the silence counts
    # from the build_project event, otherwise flux2 would look permanently alive
    m = _Mgr(_acts("task_assigned", "build_project", mins_ago=15), ws_min_ago=15)
    m._stall_act("t1", "in_progress", 0)
    assert "watchdog_kill" in m.events


def test_decision_ignores_the_heartbeat_entirely():
    # the pure verdict has no heartbeat parameter at all: both signals quiet
    # for 15 min is a kill however fresh the last_beat was
    now = time.time()
    md = {"activity": _step_acts(15)}
    assert T.__new__(T)._stall_kill_decision(
        "in_progress", md, now, now - 15 * M, now - 15 * M) == ("kill", 15)


def test_both_signals_must_be_quiet_not_just_the_steps():
    # long legitimate LLM turn with no file edits is fine only while the
    # workspace keeps moving; here steps are quiet 40 min but files are fresh
    now = time.time()
    md = {"activity": _step_acts(40)}
    assert T.__new__(T)._stall_kill_decision(
        "in_progress", md, now, now - 40 * M, now - 2 * M) is None


# --- (2) live heartbeat + fresh file edits -> no kill ------------------------

def test_live_heartbeat_with_fresh_workspace_edits_is_not_killed():
    # CLI fallback: the SSE stream sees no steps, but the coder keeps writing
    m = _Mgr(_step_acts(15), ws_min_ago=2)
    m._stall_act("t1", "in_progress", 0)
    assert m.events == []
    assert m.statuses == []


def test_fresh_agent_step_with_stale_workspace_is_not_killed():
    # the mirror case: steps are flowing, files are not (planning/research)
    m = _Mgr(_step_acts(1), ws_min_ago=60)
    m._stall_act("t1", "in_progress", 0)
    assert m.events == []


def test_run_that_just_started_is_not_cut_for_the_silence_of_the_previous_one():
    # restarted 2 min ago: the old run's steps and files are 60 min stale,
    # but they belong to an earlier attempt - the new run gets its grace
    acts = (_acts("task_assigned", "build_project", "agent_step", mins_ago=60)
            + _acts("restarted", "build_project", mins_ago=2))
    m = _Mgr(acts, ws_min_ago=60)
    m._stall_act("t1", "in_progress", 0)
    assert m.events == []


# --- (3) queued without build_project + live heartbeat -> no kill (#41) ------

def test_queued_without_build_project_and_live_heartbeat_is_not_killed():
    m = _Mgr(_acts("task_assigned", "queued_slot"))
    m._stall_act("t1", "in_progress", 0)
    assert "watchdog_kill" not in m.events
    assert m.statuses == []


def test_queued_task_with_a_stale_workspace_is_not_killed():
    # restarted into the queue: files from the previous attempt are old, the
    # current run has not started - waiting is not a hang
    acts = (_acts("task_assigned", "build_project", mins_ago=90)
            + _acts("restarted", "queued_slot", mins_ago=30))
    m = _Mgr(acts, ws_min_ago=90)
    m._stall_act("t1", "in_progress", 0)
    assert "watchdog_kill" not in m.events


# --- (4) tasks waiting on a human are never touched --------------------------

def test_awaiting_input_is_not_killed():
    m = _Mgr(_step_acts(60), ws_min_ago=60, status="awaiting_input")
    m._stall_act("t1", "awaiting_input", 0)
    assert m.events == []
    assert m.statuses == []


def test_pending_permission_is_not_killed():
    m = _Mgr(_step_acts(60), ws_min_ago=60, md={"pending_permission": {"id": "p1"}})
    m._stall_act("t1", "in_progress", 0)
    assert m.events == []


def test_pending_clarification_is_not_killed():
    md = {"clarifications": [{"field": "SPEC_APPROVAL", "status": "pending"}]}
    m = _Mgr(_step_acts(60), ws_min_ago=60, md=md)
    m._stall_act("t1", "in_progress", 0)
    assert m.events == []


def test_two_kill_cap_survives_the_new_candidate_rule():
    m = _Mgr(_step_acts(15), ws_min_ago=15, md={"watchdog_kills": 2})
    m._stall_act("t1", "in_progress", 0)
    assert "watchdog_gave_up" in m.events
    assert "watchdog_kill" not in m.events
    assert m.statuses == ["needs_revision"]


# --- the sweep itself: every in_progress task is a candidate -----------------

class _SweepCursor:
    def __init__(self, rows, sink):
        self._rows = rows
        self.sink = sink

    def execute(self, sql, params=None):
        self.sink.append((sql, params))

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _SweepStorage:
    """Minimal stand-in: a connection whose cursor returns the candidate rows."""

    def __init__(self, rows, sink):
        self.connection = self
        self._rows = rows
        self.sink = sink

    def cursor(self):
        return _SweepCursor(self._rows, self.sink)

    def commit(self):
        pass


def test_sweep_evaluates_every_in_progress_task_not_only_stale_beats(monkeypatch):
    """The candidate query must not filter on last_beat any more: a task whose
    heartbeat is fresh (idle 0 s) is exactly the flux2 case and has to reach
    _stall_act, where the step/workspace silence decides."""
    seen = []
    sqls = []
    rows = [("flux2", "in_progress", 0),        # live heartbeat - the blind spot
            ("zombie", "in_progress", 3600),
            ("rework", "rework_in_progress", 5)]

    class _Sweeper:
        _stall_watch = T._stall_watch
        task_storage = _SweepStorage(rows, sqls)

        def _stall_act(self, tid, status, idle_s):
            seen.append((tid, status, idle_s))

    ticks = []

    def _sleep(_s):
        # the loop sleeps before its first pass: let one sweep run, then stop
        ticks.append(_s)
        if len(ticks) > 1:
            raise _Done()

    monkeypatch.setattr(time, "sleep", _sleep)
    with pytest.raises(_Done):
        _Sweeper()._stall_watch()

    sql = sqls[0][0]
    assert "last_beat < now()" not in sql      # the heartbeat filter is gone
    assert "in_progress" in sql and "rework_in_progress" in sql
    assert seen == [("flux2", "in_progress", 0.0),
                    ("zombie", "in_progress", 3600.0),
                    ("rework", "rework_in_progress", 5.0)]


class _Done(Exception):
    """Ends the watchdog loop after its first pass (the sweep sleeps first)."""
