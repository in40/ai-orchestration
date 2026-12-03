"""Slot queue: unified entry, honest starve rule, FIFO order.

Run: it-lead-mcp-server/venv/bin/python -m pytest it-lead-mcp-server/tests -q

The DB is mocked the same way as the existing slot tests (test_slots.py):
a stand-in manager borrowing the real methods, plus a minimal task_storage
for the restart path and the 'work already started' activity check.
"""
import threading
import time

import pytest

from it_lead_mcp_server.utils import task_assignment as ta


class _Store:
    """Minimal task_storage stand-in."""

    def __init__(self, task):
        self.task = task

    def get_task(self, task_id):
        return self.task

    def get_task_activity(self, task_id):
        return self.task.get("activity") or []


class _Mgr:
    """Only the parts _task_slot / restart_task touch."""
    _task_slot = ta.TaskAssignmentManager._task_slot
    _with_slot = ta.TaskAssignmentManager._with_slot
    _reclaim_slot = ta.TaskAssignmentManager._reclaim_slot
    restart_task = ta.TaskAssignmentManager.restart_task
    _guard = ta.TaskAssignmentManager._guard

    def __init__(self, task=None):
        self.events = []
        self.statuses = []
        self.task_storage = _Store(task) if task is not None else None
        self.plans = []          # _execute_multifile_plan calls that got through

    def _update_task_status(self, tid, status, reason="", **kw):
        self.statuses.append(status)

    def _log_activity(self, tid, event, agent=None, detail=None):
        self.events.append(event)

    def _failure_brief(self, task_id):
        return "mocked brief"

    def _execute_multifile_plan(self, task_id, *a, **kw):
        self.plans.append(task_id)


def _set_slots(n):
    ta.PIPELINE_SLOTS = n
    ta._PIPELINE_SEM = threading.BoundedSemaphore(n)


def _tune(starve=900.0, waitlog=1800.0, poll=0.05):
    ta.SLOT_STARVE_SECONDS = starve
    ta.SLOT_WAIT_LOG_SECONDS = waitlog
    ta.SLOT_POLL_SECONDS = poll


@pytest.fixture(autouse=True)
def _restore_tunables():
    yield
    ta.SLOT_STARVE_SECONDS = 900.0
    ta.SLOT_WAIT_LOG_SECONDS = 1800.0
    ta.SLOT_POLL_SECONDS = 60.0


def _hold_slot(m, tid, gate, started):
    """A thread that owns the only slot until `gate` is set."""
    def holder():
        with m._task_slot(tid):
            started.set()
            gate.wait(30)
    th = threading.Thread(target=holder, daemon=True)
    th.start()
    assert started.wait(5)
    return th


def test_rejected_restart_does_not_leak_the_slot():
    """The bug: restart_task reclaimed the slot BEFORE validating, so a restart
    rejected for an active task freed the live build's permit - and at
    MAX_CONCURRENT_TASKS=1 two builds then ran in parallel."""
    _set_slots(1)
    _tune()
    m = _Mgr(task={"status": "in_progress", "metadata": {}})
    gate, started = threading.Event(), threading.Event()
    th = _hold_slot(m, "live", gate, started)
    res = m.restart_task("live", from_step="gates")   # rejected: task is active
    assert res.get("success") is False
    time.sleep(0.2)
    assert not ta._PIPELINE_SEM.acquire(blocking=False), \
        "rejected restart must not free the permit the live build holds"
    gate.set()
    th.join(5)


def test_restart_with_busy_slot_queues_instead_of_building():
    """Unified entry: a restart with the slot taken waits in the same
    queued_slot queue; it does not build in parallel and it proceeds by
    itself when the slot frees."""
    _set_slots(1)
    _tune()
    task = {"status": "failed", "description": "d",
            "metadata": {"git_url": "https://example.invalid/repo"},
            "activity": []}
    m = _Mgr(task=task)
    gate, started = threading.Event(), threading.Event()
    th = _hold_slot(m, "other", gate, started)
    res = m.restart_task("t", from_step="gates")
    assert res.get("success"), res
    time.sleep(0.5)
    assert m.plans == [], "restart must not build while the slot is busy"
    assert "queued" in m.statuses
    assert "queued_slot" in m.events
    assert "needs_revision" not in m.statuses
    gate.set()
    th.join(5)
    for _ in range(100):
        if m.plans:
            break
        time.sleep(0.05)
    assert m.plans == ["t"], "restart must proceed when the slot frees"
    assert "slot_granted" in m.events


def test_queued_without_build_steps_never_starves():
    """A task that merely waits for a slot lost nothing: the starved timer
    must not fire for it; it logs slot_waiting with the duration instead."""
    _set_slots(1)
    _tune(starve=0.3, waitlog=0.2)
    m = _Mgr(task={"status": "queued", "activity": []})
    gate, started = threading.Event(), threading.Event()
    th = _hold_slot(m, "other", gate, started)
    order, err = [], []

    def waiter():
        try:
            m._with_slot("waiter", lambda: order.append("waiter"))
        except Exception as e:
            err.append(e)

    t2 = threading.Thread(target=waiter, daemon=True)
    t2.start()
    time.sleep(1.0)                      # far past the starve threshold
    assert order == [] and err == [], "pure queue wait must not starve"
    assert "slot_starved" not in m.events
    assert "slot_waiting" in m.events
    assert m.statuses[-1] == "queued"
    gate.set()
    t2.join(5)
    th.join(5)
    assert order == ["waiter"]


def test_started_build_then_silence_starves():
    """A task whose build already ran (build_project in the activity) and
    then went silent keeps the 15-minute starved rule: it is parked in
    needs_revision with the honest reason."""
    _set_slots(1)
    _tune(starve=0.3, waitlog=1000)
    m = _Mgr(task={"status": "queued",
                   "activity": [{"event": "build_project"}]})
    gate, started = threading.Event(), threading.Event()
    th = _hold_slot(m, "other", gate, started)
    err = []

    def waiter():
        try:
            m._with_slot("waiter", lambda: None)
        except Exception as e:
            err.append(e)

    t2 = threading.Thread(target=waiter, daemon=True)
    t2.start()
    t2.join(5)
    assert err and "pipeline slot starved" in str(err[0])
    assert "slot_starved" in m.events
    assert "needs_revision" in m.statuses
    gate.set()
    th.join(5)


def test_queue_is_fifo_and_resubmit_does_not_overtake():
    """Order is FIFO by enqueue time: the second queued task never starts
    before the first, and a resubmitted task queues behind the ones that
    were waiting longer (it supersedes only its own stale waiter)."""
    _set_slots(1)
    _tune()
    m = _Mgr()
    gate, started = threading.Event(), threading.Event()
    order = []

    def holder():
        with m._task_slot("A"):
            started.set()
            gate.wait(30)
            order.append("A")

    def work(tid):
        try:
            m._with_slot(tid, lambda: order.append(tid))
        except ta.SlotSuperseded:
            pass

    th = threading.Thread(target=holder, daemon=True)
    th.start()
    assert started.wait(5)
    tb = threading.Thread(target=work, args=("B",), daemon=True)
    tb.start()
    time.sleep(0.3)
    tc = threading.Thread(target=work, args=("C",), daemon=True)
    tc.start()
    time.sleep(0.3)
    # resubmit C: it must not overtake B, and the stale waiter steps aside
    tc2 = threading.Thread(target=work, args=("C",), daemon=True)
    tc2.start()
    time.sleep(0.3)
    gate.set()
    th.join(5)
    tb.join(5)
    tc.join(5)
    tc2.join(5)
    assert order == ["A", "B", "C"], order
