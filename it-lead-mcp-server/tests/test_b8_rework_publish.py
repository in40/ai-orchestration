"""B8: rework completion must publish binary artifacts BEFORE done."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                   "it_lead_mcp_server", "utils", "task_assignment.py")


def test_web_service_kind_publishes_nothing():
    """Acceptance (б): non-binary rework must not publish/probe/log artifact."""
    m = T.__new__(T)
    called = []
    m._md_value = lambda md, k: "web-service"
    m._publish_binary_artifact = lambda *a, **k: called.append(1)
    m._log_activity = lambda *a, **k: called.append(2)
    assert m._finalize_binary_artifact("t", {}) is False
    assert called == []


def test_rework_publishes_before_done():
    """Acceptance (а) — order guard: the B8 call sits BEFORE the rework done
    write. Red if someone moves publication after _update_task_status(done)."""
    src = open(SRC, encoding="utf-8").read()
    i = src.index("B8: binary deliverables")
    j = src.index('"Rework deliverable: " + _qa_note')
    assert i < j, "binary publish must precede the done status write"
