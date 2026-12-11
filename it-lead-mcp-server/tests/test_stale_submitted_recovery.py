import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from it_lead_mcp_server.utils import stale_task_recovery as sr


class FakeStorage:
    def __init__(self, tasks):
        self.tasks = tasks
        self.queries = []

    def get_tasks_by_status(self, status):
        self.queries.append(status)
        return [t for t in self.tasks if t.get("status") == status]


class FakeManager:
    def __init__(self):
        self.requeued = []

    def assign_and_forward_task(self, **kw):
        self.requeued.append(kw.get("task_id"))


def test_requeue_stale_submitted_only_submitted_and_respects_age():
    from datetime import datetime, timedelta
    now = datetime.now()
    old = {"task_id": "t-old", "status": "submitted", "description": "d",
           "assigned_to": "IT Lead", "priority": "high",
           "updated_at": now - timedelta(seconds=2000)}
    fresh = {"task_id": "t-fresh", "status": "submitted", "description": "d",
             "assigned_to": "IT Lead", "priority": "high",
             "updated_at": now - timedelta(seconds=10)}
    st = FakeStorage([old, fresh])
    mgr = FakeManager()

    res = sr.requeue_stale_submitted(mgr, st, max_age_seconds=1800)

    assert st.queries == ["submitted"]
    assert res["requeued"] == ["t-old"]
    assert res["skipped"] == ["t-fresh"]
    assert mgr.requeued == ["t-old"]


def test_requeue_stale_submitted_empty_storage_is_safe():
    st = FakeStorage([])
    mgr = FakeManager()
    res = sr.requeue_stale_submitted(mgr, st, max_age_seconds=1)
    assert res == {"requeued": [], "skipped": [], "failed": []}
