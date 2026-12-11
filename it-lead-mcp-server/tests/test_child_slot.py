import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from it_lead_mcp_server.utils import task_assignment as ta


def test_child_task_runs_on_mini_slot_even_when_main_slots_exhausted(monkeypatch):
    """A test-* smoke child must not queue behind the parent's main slot."""
    # exhaust every main permit
    taken = []
    for _ in range(ta.PIPELINE_SLOTS):
        assert ta._PIPELINE_SEM.acquire(blocking=False)
        taken.append(1)
    mgr = ta.TaskAssignmentManager.__new__(ta.TaskAssignmentManager)
    try:
        with mgr._task_slot("test-smoke-child") as h:
            assert h.get("child") is True
    finally:
        for _ in taken:
            ta._PIPELINE_SEM.release()


def test_child_slot_is_serialized(monkeypatch):
    """Only one smoke child at a time (mini-slot = 1)."""
    mgr = ta.TaskAssignmentManager.__new__(ta.TaskAssignmentManager)
    entered = []
    gate = threading.Event()

    def hold():
        with mgr._task_slot("test-a"):
            entered.append("a")
            gate.wait(2)

    t = threading.Thread(target=hold, daemon=True)
    t.start()
    for _ in range(50):
        if entered:
            break
        threading.Event().wait(0.02)
    assert entered == ["a"]
    # second child cannot enter while the first holds the mini-slot
    acquired = []
    def second():
        with mgr._task_slot("test-b"):
            acquired.append("b")
    t2 = threading.Thread(target=second, daemon=True)
    t2.start()
    threading.Event().wait(0.2)
    assert acquired == []
    gate.set()
    t.join(3)
    t2.join(3)
    assert acquired == ["b"]
