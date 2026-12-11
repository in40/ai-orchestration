import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from it_lead_mcp_server.utils import task_assignment as ta


def _mgr(reply, monkeypatch):
    m = ta.TaskAssignmentManager.__new__(ta.TaskAssignmentManager)
    m._md_of = lambda tid: ("Собери веб-сервис с портом. Порт берём 8090.", {})
    m.llm_client = type("C", (), {"call_llm": lambda self, p, **kw: reply})()
    monkeypatch.setenv("AUTOCLARIFY", "1")
    return m


def test_llm_autoanswer_uses_derivable_answer(monkeypatch):
    m = _mgr("8090", monkeypatch)
    assert m._llm_autoanswer("t", "PORT", "какой порт?", "") == ("8090", False)


def test_llm_autoanswer_declines_uncertain(monkeypatch):
    m = _mgr("NO", monkeypatch)
    assert m._llm_autoanswer("t", "API_KEY", "ключ API?", "") is None


def test_llm_autoanswer_disabled_by_env(monkeypatch):
    m = _mgr("8090", monkeypatch)
    monkeypatch.setenv("AUTOCLARIFY", "0")
    assert m._llm_autoanswer("t", "PORT", "какой порт?", "") is None
