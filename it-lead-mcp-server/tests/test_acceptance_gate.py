"""Done-acceptance gate tests (task-1796049405138) - no DB, no network.

The gate blocks 'done' for product tasks that produced no artifact or that
never touched a file existing in the product mirror before the task.
Run: it-lead-mcp-server/venv/bin/python -m pytest it-lead-mcp-server/tests -q
"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from it_lead_mcp_server.utils import self_fix as sf  # noqa: E402
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402

TID = "accept-gate-test"
PRODUCT_FILES = {"app/main.py", "app/util.py", "README.md"}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Both checks default to on; tests switch them off explicitly."""
    monkeypatch.delenv("ACCEPTANCE_REQUIRE_ARTIFACT", raising=False)
    monkeypatch.delenv("ACCEPTANCE_REQUIRE_PRODUCT_DIFF", raising=False)
    yield
    if getattr(sf, "RESULTS_LOCAL", "") and "accept-test-" in sf.RESULTS_LOCAL:
        shutil.rmtree(sf.RESULTS_LOCAL, ignore_errors=True)


class _Storage:
    def __init__(self, task):
        self.task = task
        self.updates = []

    def get_task(self, task_id):
        return self.task

    def update_task_status_only(self, task_id, status, status_reason, metadata=None):
        self.updates.append((status, status_reason))


def _mgr(task, base=()):
    m = T.__new__(T)
    m.task_storage = _Storage(task)
    m._activity = []
    m._log_activity = lambda tid, ev, agent=None, detail=None: m._activity.append((ev, detail))
    m._product_base_files = lambda md: set(base)
    return m


def _task(metadata):
    return {"task_id": TID, "status": "in_progress",
            "metadata": metadata, "status_history": []}


def _results_tree(files):
    """Materialise results/<TID>/ with the given {relpath: content}."""
    root = tempfile.mkdtemp(prefix="accept-test-")
    sf.RESULTS_LOCAL = root
    dest = os.path.join(root, "results", TID)
    for rel, content in files.items():
        path = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)
    return root


# --- check 1: product tasks must touch an existing product file -------------

def test_edit_of_existing_product_file_is_done():
    _results_tree({"app/main.py": "print('patched')\n",
                   "new_pkg/__init__.py": ""})
    m = _mgr(_task({"product_id": 7}), base=PRODUCT_FILES)
    assert m._done_gate(TID) is None
    assert m._activity == []


def test_only_new_package_is_needs_revision():
    _results_tree({"greenfield/__init__.py": "", "greenfield/app.py": ""})
    m = _mgr(_task({"product_id": 7}), base=PRODUCT_FILES)
    assert m._done_gate(TID) == "product files untouched"
    assert any(ev == "product_noop" for ev, _ in m._activity)


def test_unreachable_product_mirror_fails_open():
    # no base snapshot -> we cannot prove the task was a no-op -> don't block
    _results_tree({"greenfield/app.py": ""})
    m = _mgr(_task({"product_id": 7}), base=set())
    assert m._done_gate(TID) is None


# --- check 2: no artifact, no done -------------------------------------------

def test_empty_tool_result_is_not_done():
    # generate_test_suite returned nothing: no git_url, no results tree
    sf.RESULTS_LOCAL = tempfile.mkdtemp(prefix="accept-test-")
    m = _mgr(_task({"product_id": 7}), base=PRODUCT_FILES)
    assert m._done_gate(TID) == "no artifact"
    assert any(ev == "no_artifact" for ev, _ in m._activity)


def test_recorded_git_url_counts_as_artifact():
    sf.RESULTS_LOCAL = tempfile.mkdtemp(prefix="accept-test-")
    m = _mgr(_task({"product_id": 7, "git_url": "http://git/results/tree"}),
             base=PRODUCT_FILES)
    assert m._done_gate(TID) is None


# --- tasks without product_id keep the old behaviour --------------------------

def test_task_without_product_is_unchanged():
    # no product_id: even with no artifact at all, done is not blocked
    sf.RESULTS_LOCAL = tempfile.mkdtemp(prefix="accept-test-")
    m = _mgr(_task({"some": "metadata"}))
    assert m._done_gate(TID) is None
    assert m._activity == []


# --- .env toggles --------------------------------------------------------------

def test_artifact_check_can_be_disabled(monkeypatch):
    monkeypatch.setenv("ACCEPTANCE_REQUIRE_ARTIFACT", "0")
    sf.RESULTS_LOCAL = tempfile.mkdtemp(prefix="accept-test-")
    m = _mgr(_task({"product_id": 7}), base=PRODUCT_FILES)
    assert m._done_gate(TID) is None


def test_product_diff_check_can_be_disabled(monkeypatch):
    monkeypatch.setenv("ACCEPTANCE_REQUIRE_PRODUCT_DIFF", "0")
    _results_tree({"greenfield/app.py": ""})
    m = _mgr(_task({"product_id": 7}), base=PRODUCT_FILES)
    assert m._done_gate(TID) is None


# --- the gate is wired into _update_task_status --------------------------------

def test_update_task_status_downgrades_done_to_needs_revision():
    sf.RESULTS_LOCAL = tempfile.mkdtemp(prefix="accept-test-")
    task = _task({"product_id": 7})
    m = _mgr(task, base=PRODUCT_FILES)
    assert m._update_task_status(TID, "done", "workflow complete") is True
    assert m.task_storage.updates == [("needs_revision", "no artifact")]


def test_update_task_status_passes_done_when_gates_are_satisfied():
    _results_tree({"app/main.py": "print('patched')\n"})
    task = _task({"product_id": 7})
    m = _mgr(task, base=PRODUCT_FILES)
    assert m._update_task_status(TID, "done", "workflow complete") is True
    assert m.task_storage.updates == [("done", "workflow complete")]
