"""P1: status contract — no silent status loss, no drift between code and CHECK.

Run: python -m pytest it-lead-mcp-server/tests -q
"""
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from it_lead_mcp_server.utils import task_storage as ts  # noqa: E402
from it_lead_mcp_server.utils.task_assignment import StatusWriteFailed  # noqa: E402


def test_queued_and_awaiting_input_are_legal_statuses():
    assert "queued" in ts.TASK_STATUSES
    assert "awaiting_input" in ts.TASK_STATUSES


def test_sql_literals_match_constant():
    """The CHECK literals in the source must equal TASK_STATUSES (single
    source of truth enforced by test, not by string concat inside SQL)."""
    src = open(ts.__file__).read()
    found = set()
    for m in re.finditer(r"CHECK \(status IN \(([^)]+)\)\)", src):
        found |= {x.strip().strip("'") for x in m.group(1).split(",")}
    assert found, "no CHECK (status IN ...) found in task_storage source"
    assert found == set(ts.TASK_STATUSES), f"drift: {found ^ set(ts.TASK_STATUSES)}"


class _BoomCur:
    def __init__(self, *a, **k): pass
    def execute(self, *a, **k): raise RuntimeError("check violation: status")
    def close(self): pass


class _BoomConn:
    def cursor(self): return _BoomCur()
    def commit(self): pass
    def rollback(self): pass


def test_update_status_only_failure_is_logged(capsys):
    import threading
    st = ts.TaskStorage.__new__(ts.TaskStorage)
    st._tl = threading.local()
    st.connection = _BoomConn()
    logged = []
    st.log_activity = lambda t, e, agent=None, detail=None: logged.append((e, detail))
    assert st.update_task_status_only("task-x", "queued", "ждёт слот") is False
    assert logged and logged[0][0] == "status_write_failed"
    assert "status_write_failed" in capsys.readouterr().err


class _FlakyStorage:
    def __init__(self): self.n = 0
    def get_task(self, tid):
        return {"status": "in_progress", "metadata": {}, "status_history": []}
    def update_task_status_only(self, **kw):
        self.n += 1
        return False


def test_double_failure_raises_and_retries_once():
    from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T
    mgr = T.__new__(T)
    mgr.task_storage = _FlakyStorage()
    with pytest.raises(StatusWriteFailed):
        mgr._update_task_status("task-y", "queued", "ждёт слот")
    assert mgr.task_storage.n == 2  # exactly one retry
