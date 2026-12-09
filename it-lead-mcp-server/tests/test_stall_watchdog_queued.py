"""Stall-watchdog queue tests (follow-up to PR #36, pattern of
test_stall_watchdog_kill.py): a task that merely WAITS for a slot - no
build_project/rework event after its last assign/restart, no workspace - is
NOT hung and must never be killed, however long it waits (flux2 deploy died
after 13 min in queued_slot). A started build keeps the #29 behaviour:
silence -> kill, 2 kills -> give_up. Queue silence is made visible with a
'slot_waiting' event, once per SLOT_WAIT_LOG_SECONDS, never a spam.

Run: it-lead-mcp-server/venv/bin/python -m pytest it-lead-mcp-server/tests -q
"""
import time

import pytest

from it_lead_mcp_server.utils import task_assignment as ta
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T

M = 60.0


@pytest.fixture(autouse=True)
def _default_watchdog_knobs(monkeypatch):
    """Hermeticity (same pattern as test_slot_queue._restore_tunables): the
    watchdog reads its thresholds from the environment / module globals at call
    time, and the deploy host tunes them (STALL_KILL_MINUTES=240 there). The
    rules under test are the documented defaults, so pin them - the suite must
    give the same verdict wherever it runs."""
    monkeypatch.delenv("STALL_KILL_MINUTES", raising=False)
    monkeypatch.setattr(ta, "SLOT_WAIT_LOG_SECONDS", 1800.0)


def _ev(*names):
    """Activity log entries in order (same shape task_storage.log_activity writes)."""
    return [{"ts": time.time(), "event": n, "agent": "it-lead"} for n in names]


def _ev_ago(mins, *names):
    """Same, but every entry is `mins` minutes old (a run that went quiet)."""
    ts = time.time() - mins * M
    return [{"ts": ts, "event": n, "agent": "it-lead"} for n in names]


def _dec(activity, status="in_progress", md=None, steps_min_ago=60,
         ws_min_ago=None, now=None):
    """Decision with an activity log; steps_min_ago/ws_min_ago as in the
    #29 tests (ws_min_ago=None -> no workspace yet)."""
    now = now or time.time()
    ws = None if ws_min_ago is None else now - ws_min_ago * M
    m = dict(md or {})
    m["activity"] = activity
    return T.__new__(T)._stall_kill_decision(
        status, m, now, now - steps_min_ago * M, ws)


# --- queued task: silence is normal waiting, never a kill --------------------

def test_queued_no_build_event_after_assign_60min_silence_is_never_killed():
    assert _dec(_ev("task_assigned", "queued_slot"),
                steps_min_ago=60, ws_min_ago=None) is None


def test_queued_task_survives_any_length_wait():
    # "сколько бы она ни ждала": hours of queue silence still must not kill
    assert _dec(_ev("task_assigned", "queued_slot"),
                steps_min_ago=10000, ws_min_ago=None) is None


def test_queued_with_pending_clarification_is_never_killed():
    md = {"clarifications": [{"field": "SPEC_APPROVAL", "status": "pending"}]}
    assert _dec(_ev("task_assigned", "queued_slot"), md=md,
                steps_min_ago=60, ws_min_ago=60) is None


def test_restarted_task_awaiting_build_is_not_killed():
    # build ran in a PREVIOUS attempt; the restart re-queued it - the wait
    # after 'restarted' is a fresh queue wait, not a hang
    acts = _ev("task_assigned", "build_project", "restarted", "queued_slot")
    assert _dec(acts, steps_min_ago=60, ws_min_ago=None) is None


def test_no_steps_and_no_workspace_is_never_killed():
    # second tell: last_step_ts empty/None AND no workspace -> nothing ran
    now = time.time()
    assert T.__new__(T)._stall_kill_decision(
        "in_progress", {}, now, None, None) is None
    assert T.__new__(T)._stall_kill_decision(
        "in_progress", {}, now, "", None) is None


def test_empty_activity_log_counts_as_not_started():
    assert _dec([], steps_min_ago=60, ws_min_ago=None) is None


# --- started build: the #29 regression stays intact ---------------------------

def test_started_build_silence_is_still_a_kill():
    acts = _ev("task_assigned", "queued_slot", "build_project")
    assert _dec(acts, steps_min_ago=30, ws_min_ago=30) == ("kill", 30)


def test_rework_stage_counts_as_started():
    acts = _ev("task_assigned", "rework_requested")
    assert _dec(acts, steps_min_ago=30, ws_min_ago=30) == ("kill", 30)


def test_give_up_after_two_kills_preserved():
    acts = _ev("task_assigned", "build_project")
    assert _dec(acts, md={"watchdog_kills": 1},
                steps_min_ago=30, ws_min_ago=30) == ("kill", 30)
    assert _dec(acts, md={"watchdog_kills": 2},
                steps_min_ago=30, ws_min_ago=30) == ("give_up", 30)


def test_decision_without_activity_log_keeps_old_two_signal_behaviour():
    # pure callers that pass no activity (the #29 suite) are unaffected
    now = time.time()
    assert T.__new__(T)._stall_kill_decision(
        "in_progress", {}, now, now - 30 * M, now - 30 * M) == ("kill", 30)


# --- observability: slot_waiting event, throttled, never a punishment --------

class _Store:
    def __init__(self, task, activity):
        self.task = task
        self.activity = activity

    def get_task(self, task_id):
        return self.task

    def get_task_activity(self, task_id):
        return self.activity


class _ActMgr:
    """Borrows the real DB-side watchdog path; everything external mocked."""
    _stall_act = T._stall_act
    _stall_kill_decision = T._stall_kill_decision
    _slot_wait_visible = T._slot_wait_visible
    _md_of = T._md_of
    _abort_build_session = T._abort_build_session  # no routing_engine -> safe no-op

    def __init__(self, activity, md=None):
        self.task_storage = _Store(
            {"status": "in_progress", "metadata": md or {}}, activity)
        self.events = []
        self.statuses = []
        self.merged = {}

    def _workspace_progress(self, task_id, since):
        return None  # no workspace: the queued case

    def _merge_metadata(self, task_id, patch):
        # real merge writes to the row; _stall_act re-reads md every sweep
        self.task_storage.task.setdefault("metadata", {}).update(patch)
        self.merged.update(patch)

    def _log_activity(self, task_id, event, agent=None, detail=None):
        self.events.append(event)

    def _update_task_status(self, tid, status, reason="", **kw):
        self.statuses.append(status)


def test_stall_act_logs_slot_waiting_for_queued_task():
    m = _ActMgr(_ev("task_assigned", "queued_slot"))
    m._stall_act("t1", "in_progress", 2000)  # 33 min of queue silence
    assert m.events == ["slot_waiting"]      # visible...
    assert m.merged.get("slot_waiting_at")   # ...with a throttle marker
    assert "watchdog_kill" not in m.events   # ...but not punished


def test_slot_waiting_is_not_spammed():
    m = _ActMgr(_ev("task_assigned", "queued_slot"))
    m._stall_act("t1", "in_progress", 2000)
    m._stall_act("t1", "in_progress", 2300)  # next sweep, 5 min later
    m._stall_act("t1", "in_progress", 2600)
    assert m.events == ["slot_waiting"]      # once per interval only


def test_slot_waiting_resumes_after_interval():
    m = _ActMgr(_ev("task_assigned", "queued_slot"))
    m._stall_act("t1", "in_progress", 2000)
    # pretend the previous marker is older than the interval
    m.task_storage.task["metadata"]["slot_waiting_at"] = \
        time.time() - ta.SLOT_WAIT_LOG_SECONDS - 1
    m._stall_act("t1", "in_progress", 4000)
    assert m.events == ["slot_waiting", "slot_waiting"]


def test_stall_act_below_queue_interval_is_silent():
    m = _ActMgr(_ev("task_assigned", "queued_slot"))
    m._stall_act("t1", "in_progress", 900)   # 15 min: too early to log
    assert m.events == []


def test_stall_act_still_kills_started_build():
    # end-to-end regression #29 on the DB side: started build + silence -> kill.
    # The silence is the agent_step gap, NOT the heartbeat: idle_s=0 here means
    # the pipeline thread is alive (stuck in a long HTTP call) and must not
    # save the dead build - that was the flux2 blind spot.
    m = _ActMgr(_ev_ago(30, "task_assigned", "queued_slot", "build_project",
                        "agent_step"))
    m._stall_act("t1", "in_progress", 0)
    assert "pipeline_stalled" in m.events
    assert "watchdog_kill" in m.events
    assert "slot_waiting" not in m.events
    assert m.merged.get("watchdog_kills") == 1


def test_stall_act_ignores_a_live_heartbeat_with_no_steps_this_run():
    # flux2: build started 15 min ago, coder never emitted a step, workspace
    # untouched since the start, heartbeat perfectly alive -> kill anyway
    m = _ActMgr(_ev_ago(15, "task_assigned", "build_project"))
    m._stall_act("t1", "in_progress", 0)
    assert "watchdog_kill" in m.events


def test_stall_act_spares_a_fresh_run_without_steps_yet():
    # build started 2 min ago and has not reached a step: not a hang yet
    m = _ActMgr(_ev_ago(2, "task_assigned", "build_project"))
    m._stall_act("t1", "in_progress", 0)
    assert m.events == []
