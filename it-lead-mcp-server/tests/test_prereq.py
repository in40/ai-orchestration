"""Prerequisite (depends_on) gate tests - no DB, no network.

Run: it-lead-mcp-server/venv/bin/python -m pytest it-lead-mcp-server/tests -q
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402


class _Cur:
    def __init__(self, rows):
        self._rows = rows
        self.rowcount = len(rows)

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _Conn:
    def __init__(self, statuses):
        self.statuses = statuses

    def cursor(self):
        c = _Cur([])

        def execute(sql, params=None):
            wanted = list(params or [])
            if wanted and isinstance(wanted[0], (list, tuple)):
                wanted = list(wanted[0])
            c._rows = [(t, s) for t, s in self.statuses.items() if t in wanted]
        c.execute = execute
        return c

    def commit(self):
        pass

    def close(self):
        # the recovery code closes the connection it opened
        pass


class _Storage:
    def __init__(self, statuses):
        self.connection = _Conn(statuses)

    def new_connection(self):
        # the production code takes a fresh connection per call (thread safety);
        # the fake just hands out another cursor over the same rows
        return self.connection


def _mgr(statuses):
    m = T.__new__(T)
    m.task_storage = _Storage(statuses)
    m._activity = []
    m._log_activity = lambda tid, ev, agent=None, detail=None: m._activity.append((ev, detail))
    return m


def test_md_list_reads_nested_and_string_forms():
    assert T._md_list({"depends_on": ["a", "b"]}, "depends_on") == ["a", "b"]
    assert T._md_list({"depends_on": "a, b ;c"}, "depends_on") == ["a", "b", "c"]
    nested = {"original_arguments": {"original_arguments": {"metadata":
              {"depends_on": ["task-1"]}}}}
    assert T._md_list(nested, "depends_on") == ["task-1"]
    assert T._md_list({"x": 1}, "depends_on") == []


def test_blocked_until_dependency_done():
    m = _mgr({"task-1": "in_progress", "task-2": "done"})
    assert m._prereq_pending("me", {"depends_on": ["task-1", "task-2"]}) == ["task-1"]


def test_done_and_cancelled_dependencies_are_resolved():
    m = _mgr({"task-1": "done", "task-2": "cancelled"})
    assert m._prereq_pending("me", {"depends_on": ["task-1", "task-2"]}) == []


def test_unknown_dependency_blocks_and_is_reported():
    # a typo must not silently unlock the gate: we cannot verify a task that
    # does not exist, so it blocks - but the reason is visible in the activity
    m = _mgr({"task-1": "done"})
    assert m._prereq_pending("me", {"depends_on": ["task-1", "task-typo"]}) == ["task-typo"]
    assert any(ev == "prereq_unknown" for ev, _ in m._activity)


def test_self_dependency_ignored_and_no_deps_means_ready():
    m = _mgr({})
    assert m._prereq_pending("task-1", {"depends_on": ["task-1"]}) == []
    assert m._prereq_pending("task-1", {}) == []
