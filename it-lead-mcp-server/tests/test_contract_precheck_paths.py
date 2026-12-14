"""Bug #34: the static path check must never be stricter than the sandbox probe.

contract_precheck rejected three valid contracts (run='python -m pytest -q
it-lead-mcp-server/tests') because _path_known, with root=None, treated the
task manifest as the WHOLE artifact tree: any directory or repo file not
listed in the manifest counted as 'does not exist', and the planner's only
recourse was needs_revision. The manifest is a partial listing; the static
check is only honest against a real tree (the local build workspace), and the
authoritative check is the collect-only probe inside the QA sandbox, where
the tree really is. These tests pin: the honest check with a root, the
fail-open semantics without one, and the original bare-name defect the static
filter was written for.

Run: python -m pytest it-lead-mcp-server/tests -q
No network, no docker, no real pytest run - the probe is injected.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from it_lead_mcp_server.utils import task_assignment as ta  # noqa: E402
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402

# the exact contract from the field («Задеплоить» task): the directory exists
# in the workspace and in the repo, but the task's own manifest does not list it
DIR_TARGET = {"kind": "cli", "install": "",
              "run": "python -m pytest -q it-lead-mcp-server/tests",
              "cwd": "", "env": {}, "healthcheck": {"type": "process"}}

# the original defect: a bare filename, no directory
BARE = {"kind": "cli", "install": "", "run": "pytest test_foo.py",
        "cwd": "", "env": {}, "healthcheck": {"type": "process"}}

MANIFEST = [{"path": "pkg/calc.py"}, {"path": "pkg/tests/test_calc.py"}]
KNOWN = {e["path"] for e in MANIFEST}


def _tree(tmp_path):
    """An artifact tree on disk - the local build workspace stand-in."""
    d = tmp_path / "artifact"
    (d / "pkg" / "tests").mkdir(parents=True)
    (d / "pkg" / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (d / "pkg" / "tests" / "test_calc.py").write_text(
        "def test_add():\n    assert True\n")
    return str(d)


def _no_probe(*a, **k):
    return 0, ""


def _run(path, cwd=""):
    return {"kind": "cli", "install": "", "run": f"python -m pytest -q {path}",
            "cwd": cwd, "env": {}, "healthcheck": {"type": "process"}}


# ------------------------- 1. root exists: the check is real ---------------

def test_path_in_local_tree_is_valid(tmp_path):
    v = ta.validate_run_contract(_run("pkg/tests"), root=_tree(tmp_path),
                                 runner=_no_probe)
    assert v["valid"] is True, v["reason"]


def test_path_missing_from_local_tree_is_invalid(tmp_path):
    v = ta.validate_run_contract(DIR_TARGET, root=_tree(tmp_path),
                                 runner=_no_probe)
    assert v["valid"] is False and "it-lead-mcp-server/tests" in v["reason"]


def test_manifest_is_an_addition_to_the_tree(tmp_path):
    """A path only the manifest knows about still counts when root exists:
    files supplements the tree, it never replaces it."""
    v = ta.validate_run_contract(_run("pkg/new_tests"), root=_tree(tmp_path),
                                 files={"pkg/new_tests/test_x.py"},
                                 runner=_no_probe)
    assert v["valid"] is True, v["reason"]


# ------------------- 2. no usable root: fail open, probe decides -----------

def test_directory_path_without_root_is_valid():
    """The bug #34 case: a directory the manifest does not list is NOT proof
    of absence - the sandbox has the tree, the probe there decides."""
    assert ta.validate_run_contract(_run("pkg/tests"), files=set())["valid"] is True
    assert ta.validate_run_contract(DIR_TARGET, files=KNOWN)["valid"] is True


def test_bare_name_not_in_manifest_without_root_is_invalid():
    v = ta.validate_run_contract(_run("test_bare.py"), files=KNOWN)
    assert v["valid"] is False and "test_bare.py" in v["reason"]


def test_bare_name_in_manifest_without_root_is_valid():
    assert ta.validate_run_contract(
        _run("test_bare.py"), files=KNOWN | {"test_bare.py"})["valid"] is True


def test_nonexistent_root_behaves_like_no_root(tmp_path):
    gone = str(tmp_path / "no-such-workspace")
    assert ta.validate_run_contract(_run("pkg/tests"), root=gone,
                                    files=KNOWN)["valid"] is True
    assert ta.validate_run_contract(BARE, root=gone,
                                    files=KNOWN)["valid"] is False


def test_path_known_semantics():
    assert ta._path_known("pkg/tests", root=None, files=set()) is True
    assert ta._path_known("test_bare.py", root=None, files=set()) is False
    assert ta._path_known("test_bare.py", root=None, files={"test_bare.py"}) is True
    assert ta._path_known("pkg/tests", root=None, files=None) is True


# --------------------- 3. regression: the original defect ------------------

def test_bare_name_without_directory_is_invalid(tmp_path):
    """run='pytest test_foo.py' - the defect the check was written for -
    stays rejected both without a root and against a real tree."""
    assert ta.validate_run_contract(BARE, files=KNOWN)["valid"] is False
    v = ta.validate_run_contract(BARE, root=_tree(tmp_path), runner=_no_probe)
    assert v["valid"] is False and "test_foo.py" in v["reason"]


# ------------------- 4. the gate passes the local workspace ----------------

class _Resp:
    def __init__(self, payload):
        self._p = payload

    def json(self):
        return self._p


def _gate_manager(monkeypatch, contract):
    """TaskAssignmentManager wired to a scripted QA endpoint; the returned
    dict records what root the precheck handed to validate_run_contract."""
    m = T.__new__(T)

    class _Reg:
        def list_services(self, use_cache=False):
            return [{"name": "QA Engineer", "endpoint": "http://127.0.0.1:9/mcp",
                     "last_seen": __import__("time").time()}]

    m.mcp_registry_client = _Reg()
    m._md_of = lambda tid: ({}, {})
    m._log_activity = lambda *a, **k: None

    def fake_post(url, json=None, timeout=None):
        name = ((json or {}).get("params") or {}).get("name")
        if name == "plan_run_contract":
            return _Resp({"result": {"contract": contract}})
        if name == "validate_artifact":
            return _Resp({"result": {"valid": True}})
        return _Resp({"result": {"passed": True}})

    monkeypatch.setattr(ta.requests, "post", fake_post)
    real = ta.validate_run_contract
    seen = {}

    def spy(c, root=None, files=None, **kw):
        seen["root"] = root
        seen["kw"] = kw
        return real(c, root=root, files=files, **kw)

    monkeypatch.setattr(ta, "validate_run_contract", spy)
    return m, seen


def test_gate_uses_local_workspace_as_root(monkeypatch, tmp_path):
    ws = tmp_path / "oc-builds" / "t1"
    (ws / "pkg" / "tests").mkdir(parents=True)
    (ws / "pkg" / "tests" / "test_calc.py").write_text(
        "def test_a():\n    assert True\n")
    monkeypatch.setattr(ta.tempfile, "gettempdir", lambda: str(tmp_path))
    m, seen = _gate_manager(monkeypatch, _run("pkg/tests"))
    ok, info = m._run_qa_gate("t1", "git://x", "t1", file_manifest=MANIFEST)
    assert ok is True, info
    assert seen["root"] == str(ws)            # the local tree IS the root now
    assert seen["kw"].get("probe") is False   # the trial belongs to the sandbox


def test_gate_without_local_tree_fails_open(monkeypatch, tmp_path):
    monkeypatch.setattr(ta.tempfile, "gettempdir", lambda: str(tmp_path / "empty"))
    m, seen = _gate_manager(monkeypatch, DIR_TARGET)
    ok, info = m._run_qa_gate("t1", "git://x", "t1", file_manifest=MANIFEST)
    assert ok is True, info                   # bug #34: no false rejection
    assert seen["root"] is None
