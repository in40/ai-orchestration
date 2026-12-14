"""Clarification-context tests: the task answers what the task already knows.

Covers the bp-diary-web case (planner asked "укажите путь к существующему
артефакту" / "приложите картинку" although product_id + an attachment were on
the task) and the cancelled-task clarify bug (409). No DB: pure functions and
a fake storage, per tests/test_autoanswer.py.

Run: python3 -m pytest it-lead-mcp-server/tests -q
"""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402
from it_lead_mcp_server.handlers.human_interface_handlers import HumanInterfaceHandlers  # noqa: E402


# ------------------------------------------------- context filter (pure, no DB)
def test_existing_artifact_path_autoanswered_when_product():
    got = T._context_autoanswer("EXISTING_ARTIFACT_PATH",
                                "укажите путь к существующему артефакту",
                                has_product=True)
    assert got and got[1] is False
    assert "код в зеркале продукта" in got[0]


def test_existing_artifact_path_not_answered_without_product():
    assert T._context_autoanswer("EXISTING_ARTIFACT_PATH", "путь к артефакту?") is None


def test_reference_image_autoanswered_when_attachments():
    got = T._context_autoanswer("REFERENCE_IMAGE", "приложите картинку",
                                has_attachments=True)
    assert got and got[1] is False
    assert "изображение приложено" in got[0]


def test_reference_image_not_answered_without_attachments():
    assert T._context_autoanswer("REFERENCE_IMAGE", "приложите картинку") is None


def test_unrelated_field_passes_through():
    assert T._context_autoanswer("API_KEY", "какой ключ?", has_product=True,
                                 has_attachments=True) is None


def test_question_text_heuristic_catches_free_form_field():
    got = T._context_autoanswer("SOMETHING_ODD", "Приложите фото-образец",
                                has_attachments=True)
    assert got and "изображение приложено" in got[0]


# ------------------------------------------------------- planner prompt block
def test_planner_block_has_product_card_and_rules():
    txt = T._planner_context_block(product={"name": "bp-diary-web",
                                            "mirror_url": "ssh://h/bp.git"})
    assert "bp-diary-web" in txt and "ssh://h/bp.git" in txt
    assert "путь к существующему артефакту" in txt      # the ban travels
    assert "git ls-remote" in txt
    assert "OUTPUT_FORMAT" in txt and "наследу" in txt  # tech inheritance rule


def test_planner_block_has_attachments_and_bans_picture_requests():
    txt = T._planner_context_block(attachments=["doctor.png"],
                                   sample_passport="exif: model=X")
    assert "doctor.png" in txt and "sample_passport" in txt
    assert "приложите картинку" in txt


def test_planner_block_empty_without_context():
    assert T._planner_context_block() == ""


# ---------------------------------------------------------------- fake storage
class _FakeCursor:
    def __init__(self, store):
        self.store = store

    def execute(self, sql, params=None):
        if "UPDATE task_registry SET metadata" in sql and params:
            self.store.task["metadata"].update(json.loads(params[0]))

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeConn:
    def __init__(self, store):
        self.store = store

    def cursor(self):
        return _FakeCursor(self.store)

    def commit(self):
        pass


class _FakeStorage:
    def __init__(self, status="awaiting_input", metadata=None):
        self.task = {"task_id": "t-1", "status": status,
                     "metadata": metadata if metadata is not None else {}}
        self.events = []

    @property
    def connection(self):
        return _FakeConn(self)

    def get_task(self, task_id):
        return json.loads(json.dumps(self.task))   # copy, like a DB read

    def update_task_status_only(self, task_id, status, status_reason, metadata=None):
        self.task["status"] = status
        if metadata is not None:
            self.task["metadata"] = metadata
        return True

    def log_activity(self, task_id, event, agent=None, detail=None):
        self.events.append((event, detail))


def _mgr(storage):
    m = T.__new__(T)
    m.task_storage = storage
    return m


# ------------------------------------------- _create_clarifications behaviour
def test_create_clarifications_refused_on_cancelled_task():
    st = _FakeStorage(status="cancelled")
    added = _mgr(st)._create_clarifications(
        "t-1", [{"field": "X", "question": "q"}], asked_by="planner")
    assert added == []
    assert "clarifications" not in st.task["metadata"]   # nothing written
    assert any(e[0] == "clarification_rejected" for e in st.events)


def test_create_clarifications_autoanswers_artifact_path_from_product(tmp_path, monkeypatch):
    from it_lead_mcp_server.utils import task_assignment as ta
    monkeypatch.setattr(ta, "_BASE_DIR", str(tmp_path))
    st = _FakeStorage(metadata={"product_id": 7})
    added = _mgr(st)._create_clarifications(
        "t-1", [{"field": "EXISTING_ARTIFACT_PATH",
                 "question": "укажите путь к существующему артефакту"}],
        asked_by="planner")
    assert added == []                       # nothing reaches the human
    cl = st.task["metadata"]["clarifications"]
    assert cl[0]["status"] == "answered"
    assert "код в зеркале продукта" in cl[0]["answer"]
    assert cl[0]["answered_by"] == "task_context"
    assert any(e[0] == "clarification_autoanswered" for e in st.events)


def test_create_clarifications_autoanswers_reference_image_from_attachments(tmp_path, monkeypatch):
    from it_lead_mcp_server.utils import task_assignment as ta
    monkeypatch.setattr(ta, "_BASE_DIR", str(tmp_path))
    d = tmp_path / "data" / "task-files" / "t-1"
    d.mkdir(parents=True)
    (d / "doctor.png").write_text("x")
    st = _FakeStorage()
    added = _mgr(st)._create_clarifications(
        "t-1", [{"field": "REFERENCE_IMAGE", "question": "приложите картинку"}],
        asked_by="planner")
    assert added == []
    cl = st.task["metadata"]["clarifications"]
    assert cl[0]["status"] == "answered"
    assert "изображение приложено" in cl[0]["answer"]
    assert cl[0]["answered_by"] == "task_context"


# ------------------------------------------------- cancel extinguishes pending
def test_cancel_task_extinguishes_pending_clarifications():
    st = _FakeStorage(status="awaiting_input", metadata={"clarifications": [
        {"id": "c1", "field": "X", "status": "pending"},
        {"id": "c2", "field": "Y", "status": "answered", "answer": "a"}]})
    res = _mgr(st).cancel_task("t-1")
    assert res.get("success")
    cl = st.task["metadata"]["clarifications"]
    assert cl[0]["status"] == "cancelled" and cl[0]["answer"] == "задача отменена"
    assert cl[1]["status"] == "answered"          # untouched
    assert any(e[0] == "clarifications_cancelled" for e in st.events)


# --------------------------------------------------- terminal clarify rejected
@pytest.mark.parametrize("status", ["cancelled", "failed", "done"])
def test_answer_clarification_rejects_terminal_task(status):
    h = HumanInterfaceHandlers(task_storage=_FakeStorage(status=status))
    res = h._answer_clarification({"task_id": "t-1", "answers": {"X": "y"}})
    assert res["success"] is False and res.get("terminal") is True
    assert status in res["error"]


def test_answer_clarification_still_works_on_active_task():
    st = _FakeStorage(status="awaiting_input", metadata={"clarifications": [
        {"id": "c1", "field": "X", "status": "pending"}]})
    res = HumanInterfaceHandlers(task_storage=st)._answer_clarification(
        {"task_id": "t-1", "answers": {"X": "y"}})
    assert res["success"] and res["answered"] == 1


# --------------------------------------- web-ui endpoint maps terminal -> 409
def _load_webui_main():
    os.environ.setdefault("LLM_MODEL", "test-model")
    backend = Path(__file__).resolve().parents[1] / "web-ui" / "backend"
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))
    try:
        return __import__("main")
    except Exception:
        pytest.skip("web-ui backend not importable in this environment")


def test_clarify_endpoint_returns_409_for_cancelled_task(monkeypatch):
    main = _load_webui_main()

    async def fake_tool(name, arguments):
        return {"success": False, "terminal": True,
                "error": "задача в терминальном статусе 'cancelled': "
                         "уточнения не принимаются"}
    monkeypatch.setattr(main, "_it_lead_tool", fake_tool)
    with pytest.raises(main.HTTPException) as ei:
        asyncio.run(main.answer_clarification_endpoint(
            "t-1", main.ClarificationAnswer(answers={"X": "y"})))
    assert ei.value.status_code == 409


def test_clarify_endpoint_keeps_400_for_plain_rejection(monkeypatch):
    main = _load_webui_main()

    async def fake_tool(name, arguments):
        return {"success": False, "error": "bad request"}
    monkeypatch.setattr(main, "_it_lead_tool", fake_tool)
    with pytest.raises(main.HTTPException) as ei:
        asyncio.run(main.answer_clarification_endpoint(
            "t-1", main.ClarificationAnswer(answers={"X": "y"})))
    assert ei.value.status_code == 400
