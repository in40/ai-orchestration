"""Baseline pytest gate: a green full suite at seeding makes the QA contract
cover the WHOLE suite; a red one keeps the old task-scoped contract.

The leak this closes: #44 broke the tests of #42/#43 and the gate never saw it,
because the contract (solution #34) is aimed only at the task's own tests.
Cross-task semantic conflicts need a full-suite run - but a full run cannot be
demanded blindly: on legacy trees it fails on the environment (the sandbox
test history). So the pipeline runs the full pytest suite on the seeded base
tree BEFORE the coder touches it (baseline), stores baseline_green + counts in
task metadata, logs a qa_baseline activity event, and the contract planner
scales its scope to the verdict.

Run: python -m pytest it-lead-mcp-server/tests -q
No network, no docker, no real pytest run - the baseline runner is injected.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from it_lead_mcp_server.utils import task_assignment as ta  # noqa: E402
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402

MANIFEST = [{"path": "pkg/calc.py"}, {"path": "pkg/tests/test_calc.py"}]

GREEN_OUT = ("................................................ [100%]\n"
             "287 passed in 10.44s\n")
RED_OUT = ("FFFFF............................................. [100%]\n"
           "5 failed, 287 passed in 10.73s\n")


def _mgr():
    """TaskAssignmentManager without storage: activity and metadata are
    captured in lists, everything else is untouched."""
    m = T.__new__(T)
    events, merged = [], {}
    m._log_activity = lambda tid, ev, agent=None, detail=None: \
        events.append((ev, detail))
    m._merge_metadata = lambda tid, patch: merged.update(patch)
    return m, events, merged


def _runner(exit_code, out):
    """A mocked baseline pytest run: records the command it was handed."""
    calls = []

    def run(cmd, cwd, timeout):
        calls.append((cmd, cwd, timeout))
        return exit_code, out
    run.calls = calls
    return run


# ------------------------------------------- 1. green baseline -> full -------

def test_green_baseline_writes_metadata_and_activity():
    m, events, merged = _mgr()
    res = m._seed_baseline_pytest("t1", {"artifact_kind": "web-service"},
                                  tree="/tmp/tree", runner=_runner(0, GREEN_OUT))
    assert res["green"] is True
    assert merged["baseline_green"] is True
    assert merged["baseline_passed"] == 287
    assert merged["baseline_failed"] == 0
    assert [e for e, _ in events] == ["qa_baseline"]
    assert json.loads(events[0][1])["baseline_green"] is True


def test_green_baseline_contract_covers_the_whole_suite():
    """The planner rule with a mocked green baseline: run must aim at the full
    suite, and any failing test fails the gate."""
    m, _, _ = _mgr()
    res = m._seed_baseline_pytest("t1", {"artifact_kind": "web-service"},
                                  tree="/tmp/tree", runner=_runner(0, GREEN_OUT))
    hint = ta.contract_scope_hint(MANIFEST, baseline_green=res["green"])
    assert "BASELINE GREEN" in hint
    assert "ЛЮБОГО" in hint
    assert "pkg/tests/test_calc.py" in hint   # the task's tests stay included


def test_baseline_runs_the_full_suite_not_a_path():
    m, _, _ = _mgr()
    r = _runner(0, GREEN_OUT)
    m._seed_baseline_pytest("t1", {"artifact_kind": "web-service"},
                            tree="/tmp/tree", runner=r)
    cmd, cwd, timeout = r.calls[0]
    assert cmd[:4][1:] == ["-m", "pytest", "-q"]
    assert cwd == "/tmp/tree"
    assert timeout >= 10
    assert not any(str(c).endswith(".py") for c in cmd)  # no task-only scope


# --------------------------------------------- 2. red baseline -> scope ------

def test_red_baseline_records_counts_and_fails_the_flag():
    m, events, merged = _mgr()
    res = m._seed_baseline_pytest("t1", {"artifact_kind": "web-service"},
                                  tree="/tmp/tree", runner=_runner(1, RED_OUT))
    assert res["green"] is False
    assert merged["baseline_green"] is False
    assert merged["baseline_failed"] == 5
    assert merged["baseline_passed"] == 287
    assert [e for e, _ in events] == ["qa_baseline"]


def test_red_baseline_keeps_the_task_scoped_contract():
    """Legacy trees must not be forced into a full-suite gate: without a green
    baseline the hint stays exactly the old task-scope text."""
    m, _, _ = _mgr()
    res = m._seed_baseline_pytest("t1", {"artifact_kind": "web-service"},
                                  tree="/tmp/tree", runner=_runner(1, RED_OUT))
    hint = ta.contract_scope_hint(MANIFEST, baseline_green=res["green"])
    assert "BASELINE GREEN" not in hint
    assert "ТЕСТЫ ЭТОЙ ЗАДАЧИ" in hint
    assert "pkg/tests/test_calc.py" in hint


def test_no_base_tree_reads_as_red():
    """Greenfield (no product mirror): no baseline -> task scope, never a
    full-suite gate nobody can satisfy."""
    m, events, merged = _mgr()
    res = m._seed_baseline_pytest("t1", {"artifact_kind": "web-service"},
                                  tree=None, runner=_runner(0, GREEN_OUT))
    assert res["green"] is False and "reason" in res
    assert merged["baseline_green"] is False
    assert [e for e, _ in events] == ["qa_baseline"]


def test_zero_tests_is_not_green():
    """'no tests ran' exits 0 nowhere near green: an empty suite must not
    unlock a full-suite contract."""
    m, _, merged = _mgr()
    res = m._seed_baseline_pytest("t1", {"artifact_kind": "web-service"},
                                  tree="/tmp/tree",
                                  runner=_runner(5, "no tests ran in 0.00s\n"))
    assert res["green"] is False and merged["baseline_green"] is False


# ------------------------------------------------- 3. binary exemption -------

def test_binary_tasks_are_exempt_from_the_baseline():
    m, events, merged = _mgr()
    r = _runner(0, GREEN_OUT)
    assert m._seed_baseline_pytest("t1", {"artifact_kind": "binary"},
                                   tree="/tmp/tree", runner=r) is None
    assert r.calls == []            # no run at all
    assert events == [] and merged == {}


# ---------------------------------------------------- 4. counts parsing ------

def test_parse_pytest_counts_various_summaries():
    assert ta.parse_pytest_counts(GREEN_OUT) == {
        "passed": 287, "failed": 0, "errors": 0, "skipped": 0}
    assert ta.parse_pytest_counts(RED_OUT)["failed"] == 5
    c = ta.parse_pytest_counts("2 failed, 30 passed, 1 error, 4 skipped in 3.1s")
    assert c == {"passed": 30, "failed": 2, "errors": 1, "skipped": 4}
    assert ta.parse_pytest_counts("")["passed"] == 0


# ------------------------------- 5. the QA-side default contract rule --------

def _qa_handlers():
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    qa_dir = os.path.join(here, "qa-engineer-mcp-server")
    # Combined-run robustness: a sibling product's test suite (e.g. vibe-coder,
    # which inserts its own package root at sys.path[0]) can put a DIFFERENT
    # `mcp_std_server` package ahead of qa-engineer's, and sys.modules caches
    # whichever imported first. Force qa-engineer's copy: move qa_dir to the
    # front and drop any stale mcp_std_server* cache pointing elsewhere.
    while qa_dir in sys.path:
        sys.path.remove(qa_dir)
    sys.path.insert(0, qa_dir)
    for name in [n for n in list(sys.modules)
                 if n == "mcp_std_server" or n.startswith("mcp_std_server.")]:
        mod = sys.modules[name]
        p = getattr(mod, "__path__", None)
        loc = (p[0] if isinstance(p, (list, tuple)) and p
               else p if isinstance(p, str)
               else getattr(mod, "__file__", "") or "")
        if not str(loc).startswith(qa_dir):
            del sys.modules[name]
    from mcp_std_server.handlers.qa_engineer_handlers import QaEngineerServerHandlers
    return QaEngineerServerHandlers


def test_default_contract_is_full_suite_when_baseline_green():
    Q = _qa_handlers()
    q = Q.__new__(Q)
    c = q._heuristic_contract(["pkg/tests/test_calc.py", "pkg/calc.py"],
                              "BASELINE GREEN (baseline_green=true): ...")
    assert c["kind"] == "cli" and c["run"] == "python -m pytest -q"


def test_default_contract_without_baseline_is_unchanged():
    Q = _qa_handlers()
    q = Q.__new__(Q)
    assert q._heuristic_contract(["index.html"], "")["kind"] == "static"
    # marker present but the tree has no tests: a full pytest run would be a
    # contract bug (exit 5), so the old heuristic stands
    assert q._heuristic_contract(["index.html"], "BASELINE GREEN")["kind"] == "static"


def test_qa_planner_instruction_carries_the_baseline_rule():
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    path = os.path.join(here, "qa-engineer-mcp-server", "mcp_std_server",
                        "handlers", "qa_engineer_handlers.py")
    text = open(path, encoding="utf-8").read()
    assert "BASELINE GREEN" in text and "ЛЮБОГО" in text


# ------------------------------ 6. the planning agent's contract -------------

def test_contract_planner_md_carries_the_baseline_rule():
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    path = os.path.join(here, "opencode-agents", "contract-planner.md")
    text = open(path, encoding="utf-8").read()
    assert "BASELINE GREEN" in text
    assert "baseline_green" in text
    assert "ENTIRE suite" in text
    assert "A failure of ANY test" in text
    assert "BASELINE RED" in text
