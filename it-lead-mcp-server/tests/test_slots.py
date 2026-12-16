"""Concurrency limiter for the heavy phase of the pipeline (build + gates).

Run: it-lead-mcp-server/venv/bin/python -m pytest it-lead-mcp-server/tests -q
"""
import threading
import time

from it_lead_mcp_server.utils import task_assignment as ta


class _Mgr:
    """Only the parts _task_slot touches."""
    _task_slot = ta.TaskAssignmentManager._task_slot
    _with_slot = ta.TaskAssignmentManager._with_slot
    _reclaim_slot = ta.TaskAssignmentManager._reclaim_slot
    _execute_rework_plan = ta.TaskAssignmentManager._execute_rework_plan

    def __init__(self):
        self.events = []
        self.statuses = []

    def _update_task_status(self, tid, status, reason=""):
        self.statuses.append(status)

    def _log_activity(self, tid, event, agent=None, detail=None):
        self.events.append(event)


def _set_slots(n):
    ta.PIPELINE_SLOTS = n
    ta._PIPELINE_SEM = threading.BoundedSemaphore(n)


def test_second_task_waits_when_limit_is_one():
    _set_slots(1)
    m = _Mgr()
    order = []
    gate = threading.Event()

    def first():
        with m._task_slot("t1"):
            order.append("t1-start")
            gate.wait(5)
            order.append("t1-end")

    th = threading.Thread(target=first)
    th.start()
    time.sleep(0.2)
    t2 = threading.Thread(target=lambda: m._with_slot("t2", lambda: order.append("t2")))
    t2.start()
    time.sleep(0.4)
    assert "t2" not in order, "second task ran over the limit"
    assert m.statuses == ["queued"], m.statuses
    assert "queued_slot" in m.events
    gate.set()
    t2.join(5)
    th.join(5)
    assert order[-1] == "t2"
    assert "slot_granted" in m.events


def test_rework_honours_the_pipeline_slot():
    """B10: rework used to build outside the slot — two heavy builds raced
    despite MAX_CONCURRENT_TASKS=1. Now it must queue behind a running task."""
    _set_slots(1)
    m = _Mgr()
    ran = []
    m._execute_rework_plan_inner = lambda *a, **k: ran.append("rework-ran")
    gate = threading.Event()

    def holder():
        with m._task_slot("other"):
            gate.wait(5)

    th = threading.Thread(target=holder)
    th.start()
    time.sleep(0.2)
    rw = threading.Thread(target=ta.TaskAssignmentManager._execute_rework_plan,
                          args=(m, "rw", "prompt", None, False))
    rw.start()
    time.sleep(0.4)
    assert ran == [], "rework built over the slot limit"
    assert m.statuses.count("queued") >= 1
    gate.set()
    rw.join(5)
    th.join(5)
    assert ran == ["rework-ran"], "rework never ran after the slot freed"


def test_two_slots_run_in_parallel():
    _set_slots(2)
    m = _Mgr()
    running = []
    peak = []
    lock = threading.Lock()

    def work(tid):
        with m._task_slot(tid):
            with lock:
                running.append(tid)
                peak.append(len(running))
            time.sleep(0.3)
            with lock:
                running.remove(tid)

    ths = [threading.Thread(target=work, args=(f"t{i}",)) for i in range(2)]
    [t.start() for t in ths]
    [t.join(5) for t in ths]
    assert max(peak) == 2, peak
    assert m.statuses == [], m.statuses      # nobody had to wait in the queue


def test_reclaim_frees_a_queued_task_when_the_owner_restarts():
    """The bug this guards: a restart left the zombie run holding the only slot,
    so the new run queued forever."""
    _set_slots(1)
    m = _Mgr()
    done = []

    def zombie():
        with m._task_slot("t"):
            threading.Event().wait(10)      # never finishes on its own

    th = threading.Thread(target=zombie, daemon=True)
    th.start()
    time.sleep(0.3)
    t2 = threading.Thread(target=lambda: m._with_slot("t", lambda: done.append("restarted")),
                          daemon=True)
    t2.start()
    time.sleep(0.3)
    assert done == [], "new run must wait while the old one holds the slot"
    m._reclaim_slot("t")
    t2.join(5)
    assert done == ["restarted"], "reclaim must let the restarted run proceed"
    th.join(2)


def test_reclaimed_zombie_does_not_free_an_extra_slot():
    """Double release would silently raise the limit: the zombie exits after its
    slot was reclaimed and must not hand out a second one."""
    _set_slots(1)
    m = _Mgr()
    ev = threading.Event()

    def zombie():
        with m._task_slot("t"):
            ev.wait(10)

    th = threading.Thread(target=zombie, daemon=True)
    th.start()
    time.sleep(0.3)
    m._reclaim_slot("t")            # restart takes the slot back (permit returns)
    ev.set()                        # zombie finishes now
    th.join(5)
    time.sleep(0.3)
    # exactly one permit must be free: the reclaimed one. If the zombie also
    # released, two would be - and the limit would silently double.
    first = ta._PIPELINE_SEM.acquire(blocking=False)
    second = ta._PIPELINE_SEM.acquire(blocking=False)
    assert first and not second, f"permits free: first={first} second={second}"
    if first:
        ta._PIPELINE_SEM.release()


def test_same_thread_may_reenter_its_own_slot():
    """A restart thread holds the slot and calls the plan flow, which asks again.
    Without re-entrancy it waits for a permit it owns - deadlock at limit 1."""
    _set_slots(1)
    m = _Mgr()
    log = []
    with m._task_slot("t"):
        with m._task_slot("t"):          # nested, same task, same thread
            log.append("inner")
        log.append("outer")
    assert log == ["inner", "outer"]
    # and the permit came back exactly once
    assert ta._PIPELINE_SEM.acquire(blocking=False)
    ta._PIPELINE_SEM.release()
    _set_slots(1)


def test_slot_is_released_even_when_the_body_raises():
    _set_slots(1)
    m = _Mgr()
    try:
        with m._task_slot("boom"):
            raise RuntimeError("x")
    except RuntimeError:
        pass
    assert ta._PIPELINE_SEM.acquire(blocking=False), "semaphore leaked after an exception"
    ta._PIPELINE_SEM.release()
    _set_slots(1)
