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
