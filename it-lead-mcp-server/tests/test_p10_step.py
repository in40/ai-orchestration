"""P10 step A — tests per design v8 plan п.4 (all groups)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from it_lead_mcp_server.utils import requirements_step as rs  # noqa: E402


class FakeStorage:
    def __init__(self, task):
        self.task = task
        self.get_task_calls = 0

    def get_task(self, tid):
        self.get_task_calls += 1
        return self.task


class FakeRegistry:
    def __init__(self, ok=True):
        self.ok = ok

    def list_services(self, use_cache=False):
        if not self.ok:
            raise RuntimeError("registry down")
        return [{"name": "Requirements Engineer", "endpoint": "http://x/mcp",
                 "last_seen": 9e12}]  # fresh


class FakeMgr:
    def __init__(self, status="received", md=None, pending=None):
        self.task = {"task_id": "t1", "status": status, "title": "T",
                     "description": ("Система должна работать с внешним API в реальном "
                     "времени. Нужна интеграция с базой данных для "
                     "всех пользователей; SLA обсуждается."),
                     "metadata": md or {}}
        self.task_storage = FakeStorage(self.task)
        self.mcp_registry_client = FakeRegistry()
        self.merged, self.events, self.statuses = [], [], []
        self._pending = pending or []
        self.asked = []

    def _merge_metadata(self, tid, patch):
        self.merged.append(patch)
        self.task["metadata"].update(patch)

    def _log_activity(self, tid, event, agent=None, detail=None):
        self.events.append((event, detail))

    def _update_task_status(self, tid, status, reason, force=False):
        self.statuses.append(status)
        self.task["status"] = status

    def _pending_clarifications(self, tid):
        return self._pending

    def _create_clarifications(self, tid, items, asked_by):
        added = [{"field": i["field"], "question": i["question"],
                  "status": "pending"} for i in items]
        self.asked.extend(added)
        self._pending.extend(added)
        return added

    def _md_of(self, tid):
        return self.task, self.task["metadata"]


def _snap(mgr):
    return rs.task_snapshot(mgr, "t1")


# --- selection criteria (markers/length/spec/proxy) ---

def test_criteria_marker_and_no_acceptance():
    m = FakeMgr()
    snap = _snap(m)
    run, why = rs.select_criteria(snap)
    assert run and "markers" in why and "no-acceptance-criteria" in why


def test_criteria_spec_in_body_or_attachments_skips():
    m = FakeMgr()
    m.task["description"] += "\n## Requirements\nREQ-1 The system shall X"
    snap = _snap(m)
    assert rs.select_criteria(snap) == (False, "criteria_not_met")
    m2 = FakeMgr(md={"attachments": ["spec.md"]})
    assert rs.select_criteria(_snap(m2))[0] is False


def test_criteria_short_proxy_not_duration():
    """'short' uses pre-computable proxies only — no estimate fields read."""
    m = FakeMgr()
    m.task["description"] = "починить иконку"
    snap = _snap(m)
    assert rs._short_task_proxy(snap) is True
    assert rs.select_criteria(snap) == (False, "criteria_not_met")
    # the snapshot never carries a planning estimate
    assert "estimate" not in snap and "duration" not in snap


def test_marker_mechanism_new_marker_reclassifies(monkeypatch):
    """Design v3: markers live in a constant WITH a mechanism test — adding a
    marker must reclassify a task into step A (not just today's list pass)."""
    m = FakeMgr()
    m.task["title"] = ""
    m.task["description"] = ("нужен кэш ответов. Кэш греется медленно. "
                             "expected поведение зафиксирован.")
    snap = _snap(m)
    assert rs.select_criteria(snap)[0] is False      # no current marker fits
    monkeypatch.setattr(rs, "AMBIGUITY_MARKERS", ("кэш",))
    assert rs.select_criteria(snap)[0] is True       # mechanism works


# --- rework/simple skip ---

def test_rework_skips_step():
    m = FakeMgr(status="needs_revision")
    r = rs.run_step_a(m, "t1")
    assert r == {"skipped": "criteria_not_met"}


# --- service failures -> distinguishable skips ---

def test_service_unavailable_registry(monkeypatch):
    m = FakeMgr()
    m.mcp_registry_client = FakeRegistry(ok=False)
    assert rs.run_step_a(m, "t1") == {"skipped": "service_unavailable"}


def test_service_unavailable_call_timeout(monkeypatch):
    m = FakeMgr()
    def boom(ep, name, args):
        raise TimeoutError("300s")
    monkeypatch.setattr(rs, "_call_service", boom)
    assert rs.run_step_a(m, "t1") == {"skipped": "service_unavailable"}


# --- findings bridge and the pool rules ---

def _findings(n_block, n_ref=0):
    def fake_call(ep, name, args):
        if name == "analyze_requirements":
            return {"ambiguities": [{"field": f"f{i}", "question": f"q{i}",
                                     "why": "w", "blocking": True}
                                    for i in range(n_block)]}
        return {"edge_cases": [{"field": f"e{i}", "question": f"eq{i}",
                                "blocking": False} for i in range(n_ref)]}
    return fake_call


def test_main_pool_gt3_step_not_used(monkeypatch):
    """>3 blockers: step A NOT used, questions to human, nothing cut silently."""
    m = FakeMgr()
    monkeypatch.setattr(rs, "_call_service", _findings(4))
    r = rs.run_step_a(m, "t1")
    assert r["skipped"] == "too_many_blockers"
    assert m.task["metadata"]["needs_human_untangle"] is True
    assert len(m.asked) == 3          # first 3 go to clarify, the rest — activity line
    assert ("requirements_too_many_blockers", m.events[-1][1]) in m.events or \
        any(e[0] == "requirements_too_many_blockers" for e in m.events)


def test_pool_room_with_existing_coder_questions(monkeypatch):
    """2 coder questions pending + 2 blocking findings: 1 joins (room=1),
    1 overflows to the human — coder questions untouched (design v5 case а)."""
    m = FakeMgr(pending=[{"field": "c1", "status": "pending", "source": "coder"},
                         {"field": "c2", "status": "pending", "source": "coder"}])
    monkeypatch.setattr(rs, "_call_service", _findings(2))
    r = rs.run_step_a(m, "t1")
    assert r["blocking"] == 1 and r["overflow"] == 1
    assert [a["field"] for a in m.asked] == ["f0"]
    assert m.task["metadata"]["needs_human_untangle"] is True
    assert m._pending[0]["source"] == "coder"   # not displaced


def test_full_pool_all_overflow(monkeypatch):
    """Pool =3 (design v5 case б): findings do NOT enter, too_many_blockers
    path, coder questions untouched, nothing stays silently in MANIFEST."""
    m = FakeMgr(pending=[{"field": f"c{i}", "status": "pending", "source": "coder"}
                         for i in range(3)])
    monkeypatch.setattr(rs, "_call_service", _findings(2))
    r = rs.run_step_a(m, "t1")
    assert m.asked == []
    assert r["overflow"] == 2
    assert m.task["metadata"].get("needs_human_untangle") is True


def test_reference_findings_to_manifest_not_pool(monkeypatch):
    m = FakeMgr()
    monkeypatch.setattr(rs, "_call_service", _findings(0, 3))
    r = rs.run_step_a(m, "t1")
    assert r["ran"] and r["blocking"] == 0 and r["reference"] == 3
    assert m.asked == []
    assert len(m.task["metadata"]["requirements_reference"]) == 3


# --- unified snapshot: one read, snapshot-id recorded ---

def test_single_snapshot_read(monkeypatch):
    m = FakeMgr()
    monkeypatch.setattr(rs, "_call_service", _findings(0))
    before = m.task_storage.get_task_calls
    rs.run_step_a(m, "t1")
    # exactly one get_task for the snapshot; criteria never re-read the row
    assert m.task_storage.get_task_calls - before == 1
    assert m.task["metadata"].get("requirements_snapshot")  # snapshot id stored
