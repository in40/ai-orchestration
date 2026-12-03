"""The run-contract gate: a broken contract is re-planned, never blamed on the
coder.

The planning agent writes /tmp/qa-contracts/<task>.json and that contract is
then executed as-is. When it names a path that does not exist, collects nothing,
or forgot a dependency the tests import, the coder used to be sent to rewrite
code that was never wrong. These tests pin the three things that stop that:
the validator, the contract-bug detector, and the replan counter.

Run: python -m pytest it-lead-mcp-server/tests -q
No network, no docker, no real pytest run - the probe is injected.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from it_lead_mcp_server.utils import task_assignment as ta  # noqa: E402
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402

# ---------------------------------------------------------------- fixtures --

GOOD = {"kind": "cli", "install": "pip install -r requirements.txt",
        "run": "python -m pytest -q pkg/tests/test_calc.py", "cwd": "pkg",
        "env": {}, "healthcheck": {"type": "process"}}

# the exact defect from the field: a bare filename, no directory
BARE = {"kind": "cli", "install": "", "run": "python -m pytest -q test_calc.py",
        "cwd": "", "env": {}, "healthcheck": {"type": "process"}}

WHOLE_TREE = {"kind": "cli", "install": "",
              "run": "python -m pytest -q .", "cwd": "", "env": {},
              "healthcheck": {"type": "process"}}


def _tree(tmp_path):
    """An artifact tree shaped like a real product mirror."""
    d = tmp_path / "artifact"
    (d / "pkg" / "tests").mkdir(parents=True)
    (d / "pkg" / "__init__.py").write_text("")
    (d / "pkg" / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (d / "pkg" / "tests" / "test_calc.py").write_text(
        "from pkg.calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    (d / "requirements.txt").write_text("pytest\n")
    return str(d)


def _manifest():
    return [{"path": "pkg/calc.py", "spec": "add()"},
            {"path": "pkg/tests/test_calc.py", "spec": "test_add"}]


def _no_probe(*a, **k):
    return 0, ""


# ------------------------------------------------- 1. contract validator ---

def test_contract_with_missing_path_is_not_valid(tmp_path):
    v = ta.validate_run_contract(BARE, root=_tree(tmp_path), runner=_no_probe)
    assert v["valid"] is False
    assert "test_calc.py" in v["reason"]


def test_contract_with_existing_path_is_valid(tmp_path):
    assert ta.validate_run_contract(GOOD, root=_tree(tmp_path),
                                    runner=_no_probe)["valid"] is True


def test_validator_uses_the_manifest_when_there_is_no_local_tree():
    known = {e["path"] for e in _manifest()}
    assert ta.validate_run_contract(GOOD, files=known)["valid"] is True
    assert ta.validate_run_contract(BARE, files=known)["valid"] is False


def test_missing_cwd_is_a_contract_problem(tmp_path):
    bad = dict(GOOD, cwd="no-such-dir")
    v = ta.validate_run_contract(bad, root=_tree(tmp_path), runner=_no_probe)
    assert v["valid"] is False and "cwd" in v["reason"]


def test_empty_or_non_dict_contract_is_rejected():
    assert ta.validate_run_contract({})["valid"] is False
    assert ta.validate_run_contract(None)["valid"] is False


def test_collect_probe_failure_makes_contract_invalid(tmp_path):
    def probe(cmd, cwd=None):
        return 4, "ERROR: file or directory not found: pkg/tests/test_calc.py"
    v = ta.validate_run_contract(GOOD, root=_tree(tmp_path), runner=probe)
    assert v["valid"] is False and "file or directory not found" in v["reason"]


def test_collect_probe_builds_pytest_collect_only():
    cmd = ta.collect_probe_command(GOOD)
    assert cmd[:5] == ["python", "-m", "pytest", "--collect-only", "-q"]
    assert cmd[-1] == "pkg/tests/test_calc.py"


def test_collect_probe_for_shell_run_is_syntax_check():
    assert ta.collect_probe_command({"run": "bash deploy/run.sh"}) == ["bash", "-n",
                                                                       "deploy/run.sh"]


def test_probe_never_runs_outside_an_artifact_tree():
    """Without a root the probe would collect the CALLER's tests - worse than
    not checking at all."""
    assert ta.contract_collect_probe(WHOLE_TREE, root=None,
                                     runner=lambda *a: (2, "no tests ran")) == (True, "")


# --------------------------------------------- 2. contract-bug detector ----

CONTRACT_BUG_SAMPLES = [
    "ERROR: file or directory not found: test_calc.py\n",
    "ERROR: file or directory not found: the following test file is missing\n"
    "Exit code 2",
    "no tests ran in 0.00s",
    "usage: pytest [options] [file_or_dir] [file_or_dir] [...]\npytest: error: "
    "unrecognized arguments\n  inifile: None\n  rootdir: None\nexit code 2",
    "ModuleNotFoundError: No module named 'web_ui'",
    "ImportError: No module named 'multipart'",
]


def test_reference_contract_bug_lines_are_detected():
    for line in CONTRACT_BUG_SAMPLES:
        assert ta.is_contract_bug(line) is True, line


def test_real_test_failure_is_not_a_contract_bug():
    out = ("= FAILURES =\n"
           "_______________________________ test_add _______________________________\n"
           "    def test_add():\n>       assert add(1, 2) == 4\n"
           "E       assert 3 == 4\n"
           "FAILED pkg/tests/test_calc.py::test_add - assert 3 == 4\n"
           "1 failed, 12 passed in 0.31s\n")
    assert ta.is_contract_bug(out) is False
    assert ta.contract_bug_reason(out) == ""


def test_assert_failure_is_not_a_contract_bug_short():
    assert ta.is_contract_bug("FAILED t/test_x.py::test_y - assert 1 == 2") is False


def test_empty_output_is_not_a_contract_bug():
    assert ta.is_contract_bug("") is False
    assert ta.is_contract_bug(None) is False


def test_gate_text_is_gathered_from_every_place_qa_might_write():
    info = {"validate_artifact": {"errors": ["broken syntax"]},
            "smoke_run": {"stage": "install",
                          "errors": ["pip failed"],
                          "stderr": "ModuleNotFoundError: No module named 'multipart'",
                          "stdout": ""}}
    text = T._qa_gate_text(info)
    assert "broken syntax" in text and "ModuleNotFoundError" in text
    assert ta.is_contract_bug(text)


def test_last_error_line_is_the_one_the_planner_needs():
    text = "step 1 ok\nstep 2 ok\nModuleNotFoundError: No module named 'web_ui'\n"
    assert "ModuleNotFoundError" in T._last_error_line(text)


# ------------------------------------------------ 3. auto-replan counter ---

class _Gate:
    """Stands in for the QA gate: returns the scripted verdicts in order."""

    def __init__(self, verdicts):
        self.verdicts = list(verdicts)
        self.calls = []
        self.invalidated = 0

    def __call__(self, task_id, git_url, async_task_id, answers_text="", **kw):
        self.calls.append(answers_text)
        return self.verdicts.pop(0)


def _manager(gate):
    m = T.__new__(T)
    m._run_qa_gate = gate
    m._invalidate_qa_contract = lambda tid: setattr(gate, "invalidated",
                                                    gate.invalidated + 1)
    m._log_activity = lambda *a, **k: None
    return m


def _bug_info(reason="file or directory not found"):
    return {"smoke_run": {"passed": False, "stage": "run", "exit": 4,
                          "stderr": f"ERROR: {reason}: test_calc.py",
                          "contract": BARE}}


def _code_fail_info():
    return {"smoke_run": {"passed": False, "stage": "run", "exit": 1,
                          "stdout": "FAILED pkg/tests/test_calc.py::test_add - "
                                    "assert 3 == 4\n1 failed in 0.1s",
                          "contract": GOOD}}


def test_replan_limit_is_two():
    assert ta.MAX_CONTRACT_REPLANS == 2


def test_broken_contract_is_replanned_not_repaired():
    gate = _Gate([(False, _bug_info())] * 4)
    m = _manager(gate)
    ok, info, used, spent = m._replan_contract("t1", "git://x", _bug_info(),
                                               "file or directory not found")
    assert ok is False and spent is True
    assert used == 2, used
    assert len(gate.calls) == 2          # never more than the limit
    assert gate.invalidated == 2         # the cached contract was dropped each time


def test_replan_hint_carries_the_reason_and_the_error_line():
    gate = _Gate([(False, _bug_info())] * 4)
    m = _manager(gate)
    m._replan_contract("t1", "git://x", _bug_info(), "file or directory not found")
    assert all("НЕВАЛИДЕН" in c for c in gate.calls)
    assert all("file or directory not found" in c for c in gate.calls)


def test_replan_stops_as_soon_as_a_contract_works():
    gate = _Gate([(True, {"smoke_run": {"passed": True}}), (False, _bug_info())])
    m = _manager(gate)
    ok, info, used, spent = m._replan_contract("t1", "git://x", _bug_info(),
                                               "file or directory not found")
    assert ok is True and used == 1 and spent is False


def test_real_code_failure_is_not_replanned():
    """The whole point: an assertion failure must reach the coder, not the
    planner. Re-planning the contract would just re-run the same correct code."""
    gate = _Gate([(False, _code_fail_info())])
    m = _manager(gate)
    info = _code_fail_info()
    reason = ta.contract_bug_reason(T._qa_gate_text(info))
    assert reason == ""
    assert gate.calls == []              # the gate is not re-run for a code bug


def test_preflight_reads_the_contract_out_of_a_gate_result():
    m = _manager(_Gate([]))
    assert m._contract_preflight(_bug_info(), _manifest())["valid"] is False
    good = {"smoke_run": {"passed": True, "contract": GOOD}}
    assert m._contract_preflight(good, _manifest())["valid"] is True


def test_preflight_passes_through_a_gate_with_no_contract():
    m = _manager(_Gate([]))
    assert m._contract_preflight({"skipped": "qa not registered"})["valid"] is True


# ---------------------------------------------------- 4. scope + install ---

def test_manifest_test_files_are_the_scope():
    assert ta.manifest_test_files(_manifest()) == ["pkg/tests/test_calc.py"]


def test_scope_hint_names_the_tests_and_forbids_the_whole_repo():
    hint = ta.contract_scope_hint(_manifest())
    assert "pkg/tests/test_calc.py" in hint
    assert "НЕ запускай весь каталог" in ta.contract_scope_hint([{"path": "a.py"}])


def test_scope_hint_ignores_non_test_entries():
    assert ta.manifest_test_files([{"path": "src/app.py"}, {"path": "README.md"}]) == []


def test_run_path_tokens_skips_flags_and_interpreters():
    assert ta.run_path_tokens("python -m pytest -q --tb=short pkg/tests/test_a.py") \
        == ["pkg/tests/test_a.py"]


def test_planner_prompt_carries_the_new_rules():
    """The prompt is the other half of the fix: without these rules the planner
    keeps producing the contracts this gate now rejects."""
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    path = os.path.join(here, "opencode-agents", "contract-planner.md")
    text = open(path, encoding="utf-8").read()
    low = text.lower()
    assert "bare file names are not allowed" in low          # paths rule (п.4)
    assert "with their directory" in low                     # paths rule (п.4)
    assert "python-multipart" in text                        # install completeness (п.4)
    assert "test_*.py" in text                               # task-test scope (п.3)
    assert "never" in low and "whole repository" in low      # no repo-wide sweep (п.3)
