"""Gate tests for the strict platform self-fix area.

Run: it-lead-mcp-server/venv/bin/python -m pytest it-lead-mcp-server/tests -q
No network, no live services - only the verification logic.
"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from it_lead_mcp_server.utils import self_fix as sf  # noqa: E402

TID = "selffix-gate-test"


def _tree(files):
    """Materialise results/<TID>/ with the given {relpath: content}."""
    root = tempfile.mkdtemp(prefix="selffix-test-")
    sf.RESULTS_LOCAL = root  # the function under test reads this module global
    dest = os.path.join(root, "results", TID)
    for rel, content in files.items():
        path = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)
    return root


def _files(*rels):
    return [f"results/{TID}/{r}" for r in rels]


def teardown_function():
    if getattr(sf, "_last_tree", None):
        shutil.rmtree(sf._last_tree, ignore_errors=True)
        sf._last_tree = None


def test_platform_area_is_strict():
    assert sf.AREAS["platform"]["strict"] is True
    assert "platform" in sf.AREAS and "web-ui-frontend" in sf.AREAS


def test_change_without_test_is_rejected():
    root = _tree({"scripts/util.py": "def f():\n    return 1\n"})
    sf._last_tree = root
    ok, detail = sf._verify_strict("platform", TID, _files("scripts/util.py"))
    assert ok is False and "теста" in detail


def test_passing_test_is_accepted():
    root = _tree({"scripts/util.py": "def f():\n    return 1\n",
                  "scripts/test_util.py": "from util import f\n\ndef test_f():\n    assert f() == 1\n"})
    sf._last_tree = root
    ok, detail = sf._verify_strict("platform", TID,
                                   _files("scripts/util.py", "scripts/test_util.py"))
    assert ok is True, detail


def test_failing_test_blocks_the_gate():
    root = _tree({"scripts/bad.py": "def f():\n    return 2\n",
                  "scripts/test_bad.py": "from bad import f\n\ndef test_f():\n    assert f() == 1\n"})
    sf._last_tree = root
    ok, detail = sf._verify_strict("platform", TID,
                                   _files("scripts/bad.py", "scripts/test_bad.py"))
    assert ok is False and "pytest" in detail


def test_broken_python_blocks_the_gate():
    root = _tree({"scripts/x.py": "def broken(:\n",
                  "scripts/test_x.py": "def test_noop():\n    assert True\n"})
    sf._last_tree = root
    ok, detail = sf._verify_strict("platform", TID,
                                   _files("scripts/x.py", "scripts/test_x.py"))
    assert ok is False and "compileall" in detail


def test_restart_map_derives_units_from_paths():
    units = sf._units_for(["it-lead-mcp-server/it_lead_mcp_server/utils/x.py",
                           "qa-engineer-mcp-server/handlers/y.py"])
    assert "mcp-it-lead" in units and "mcp-qa-engineer" in units
    assert sf._units_for(["README.md"]) == []
