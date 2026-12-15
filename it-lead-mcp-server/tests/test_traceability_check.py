"""RTM reverse check (non-blocking): gap event + file-level matrix rows."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402


class _Cur:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, sql, params=None):
        self.rows.append(params)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Conn:
    def __init__(self):
        self.rows = []

    def cursor(self):
        return _Cur(self.rows)

    def commit(self):
        pass


def _mgr(diff_files):
    m = T.__new__(T)
    m.task_storage = type("S", (), {"connection": _Conn()})()
    m._md_value = lambda md, k: ({"file_manifest": [{"path": "a.py"},
                                                    {"path": "b.py"}]}
                                 .get(k))
    logged = []
    m._log_activity = lambda t, e, agent=None, detail=None: logged.append((e, detail))

    def run(*a, **k):
        return type("R", (), {"stdout": "\n".join(diff_files) + "\n"})()
    return m, logged, run


def test_gap_is_warning_not_block():
    m, logged, run = _mgr(["a.py", "b.py", "c.py"])
    m._traceability_check(run, "t1", {}, "br")          # must not raise
    assert [e for e, _ in logged] == ["traceability_gap"]
    assert "c.py" in logged[0][1]
    rows = m.task_storage.connection.rows
    assert ("task:t1", "a.py") in rows and ("task:t1", "b.py") in rows


def test_no_gap_no_event():
    m, logged, run = _mgr(["a.py", "b.py"])
    m._traceability_check(run, "t1", {}, "br")
    assert logged == []
    assert len(m.task_storage.connection.rows) == 2


def test_failure_is_honest_not_silent():
    m, logged, _ = _mgr(["a.py"])
    def boom(*a, **k):
        raise RuntimeError("git died")
    m._traceability_check(boom, "t1", {}, "br")
    assert [e for e, _ in logged] == ["traceability_check_failed"]
