"""P3∩P5: platform stop bundle — classifier, wake-step, marker guards."""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from it_lead_mcp_server.utils import platform_health as ph  # noqa: E402
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402


def test_classifier():
    assert ph.classify_failure("fatal: write error. Out of diskspace") == "unfixable"
    assert ph.classify_failure("Permission denied: /var/www") == "unfixable"
    assert ph.classify_failure("fatal: early EOF (network)") == "retryable"
    assert ph.classify_failure("") == "retryable"


def test_wake_step_by_status_and_reason():
    assert ph.wake_step_for("needs_revision") == "auto"          # timeout/gate-fail
    assert ph.wake_step_for("in_progress") == "finalize"
    assert ph.wake_step_for("done") is None


def test_marker_task_never_a_kill_candidate():
    m = T.__new__(T)
    now = time.time()
    verdict = m._stall_kill_decision("in_progress", {"platform_alert": True},
                                     now, now - 3600, None, kill_min=10)
    assert verdict is None
    # without the marker the same silence IS a kill candidate
    assert m._stall_kill_decision("in_progress", {}, now, now - 3600, None,
                                  kill_min=10) is not None


def test_alert_active_fail_closed_on_db_error():
    class Boom:
        def cursor(self, *a, **k): raise RuntimeError("db down")
    try:
        ph.alert_active(Boom())
        assert False, "must raise (callers fail closed)"
    except RuntimeError:
        pass
