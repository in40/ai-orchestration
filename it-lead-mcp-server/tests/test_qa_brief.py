"""The QA failure text must survive truncation - a FAIL nobody can read is a
silent failure with extra steps.

Run: it-lead-mcp-server/venv/bin/python -m pytest it-lead-mcp-server/tests -q
"""
import json

from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402


def test_stdout_survives_even_with_a_long_json_prefix():
    info = {
        "validate_artifact": {"valid": True, "errors": [], "checks": ["a"] * 50},
        "smoke_run": {
            "passed": False, "kind": "cli", "stage": "run", "exit": 1,
            "contract": {"install": "pip install -r r.txt", "run": "python -m pytest -q t"},
            # the real shape: the interesting line is at the START of stdout
            "stdout": "FAILED t/test_x.py::test_y - assert 1 == 2\n" + ("x" * 3000),
            "stderr": "",
        },
    }
    brief = T._qa_fail_brief(info)
    assert "stage=run" in brief and "exit: 1" in brief
    assert "assert 1 == 2" in brief, brief[-200:]
    assert len(brief) <= 1200


def test_skipped_gate_is_named_as_skipped():
    assert "skipped" in T._qa_fail_brief({"skipped": "smoke_run error: timeout"})


def test_falls_back_to_json_when_shape_is_unknown():
    assert "weird" in T._qa_fail_brief({"weird": 1})
