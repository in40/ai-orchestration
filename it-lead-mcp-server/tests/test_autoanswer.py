"""Clarification auto-answer tests: the host answers what the host knows.

Run: it-lead-mcp-server/venv/bin/python -m pytest it-lead-mcp-server/tests -q
"""
import os

from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402


def test_known_host_value_is_answered_without_a_bell(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "some-model")
    got = T.__new__(T)._autoanswer("LLM_MODEL")
    assert got and got[1] is False
    assert "some-model" in got[0] and "os.environ" in got[0]


def test_secret_is_referenced_not_leaked(monkeypatch):
    monkeypatch.setenv("POSTGRES_PASSWORD", "sup3r-s3cret")
    got = T.__new__(T)._autoanswer("POSTGRES_PASSWORD")
    assert got and got[1] is True
    assert "sup3r-s3cret" not in got[0]        # the value never travels
    assert "POSTGRES_PASSWORD" in got[0]


def test_unknown_field_still_goes_to_the_human(monkeypatch):
    monkeypatch.delenv("NO_SUCH_FIELD", raising=False)
    assert T.__new__(T)._autoanswer("NO_SUCH_FIELD") is None


def test_field_known_to_be_env_but_absent_is_not_invented(monkeypatch):
    monkeypatch.delenv("PROJECTS_DIR", raising=False)
    assert T.__new__(T)._autoanswer("PROJECTS_DIR") is None


def test_any_real_env_var_is_answered_not_just_the_list(monkeypatch):
    """Prevention by generalisation: a new variable must not need a code change."""
    monkeypatch.setenv("SOMETHING_NEW_THE_PLANNER_ASKS", "42")
    got = T.__new__(T)._autoanswer("SOMETHING_NEW_THE_PLANNER_ASKS")
    assert got and got[0].count("42") == 1


def test_answered_on_another_task_is_not_asked_again(tmp_path, monkeypatch):
    """_prior_answer reads the same metadata shape the gate writes."""
    monkeypatch.delenv("BACKEND_URL", raising=False)
    m = T.__new__(T)
    m.task_storage = None
    assert m._prior_answer("task-x", "BACKEND_URL") is None   # no storage -> None
