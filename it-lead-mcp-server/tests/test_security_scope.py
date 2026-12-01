"""Security-gate scoping tests: a product task must not be blocked by findings
in files that were already in the product. No DB, no network.

Run: it-lead-mcp-server/venv/bin/python -m pytest it-lead-mcp-server/tests -q
"""
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402

LEGACY = {"file": "team-management-ui/start_server.sh", "line": 31,
          "severity": "high", "pattern": "hardcoded-password"}
MINE = {"file": "it-lead-mcp-server/utils/task_assignment.py", "line": 10,
        "severity": "high", "pattern": "subprocess-shell-true"}
BASE = {"team-management-ui/start_server.sh", "README.md"}   # product 'before'
MAN = {"it-lead-mcp-server/utils/task_assignment.py"}         # task manifest


def test_legacy_findings_do_not_block_but_are_reported():
    out = T._scope_findings({"safe": False, "findings": [LEGACY]}, MAN, BASE)
    assert out["safe"] is True
    assert out["findings"] == []
    assert out["pre_existing"]["count"] == 1
    assert out["pre_existing"]["high"] == 1
    assert LEGACY["file"] in out["pre_existing"]["sample"][0]


def test_findings_in_the_manifest_still_block():
    out = T._scope_findings({"safe": False, "findings": [LEGACY, MINE]}, MAN, BASE)
    assert out["safe"] is False
    assert out["findings"] == [MINE]


def test_new_file_not_in_manifest_is_still_ours():
    """The coder created the file (it is not in the 'before' snapshot), so a
    high finding there blocks even if it was not declared in the manifest."""
    new = {"file": "it-lead-mcp-server/new_helper.py", "line": 3,
           "severity": "high", "pattern": "eval-used"}
    out = T._scope_findings({"safe": False, "findings": [new]}, MAN, BASE)
    assert out["safe"] is False and out["findings"] == [new]


def test_nothing_is_filtered_without_a_before_snapshot():
    """No manifest and no base = we cannot tell; keep the strict behaviour."""
    verdict = {"safe": False, "findings": [LEGACY]}
    assert T._scope_findings(verdict, set(), set()) is verdict
    assert T._scope_findings(verdict, None, None) is verdict


def test_without_a_base_snapshot_unlisted_files_stay_blocking():
    out = T._scope_findings({"safe": False, "findings": [LEGACY]}, MAN, set())
    assert out["safe"] is False and out["findings"] == [LEGACY]


def test_dependency_advisories_do_not_veto_a_product_task():
    """pip-audit reports versions the product already pins. Blocking every task
    for a CVE in an existing pin means nothing can ever merge."""
    vuln = {"file": "requirements.txt", "line": 0, "severity": "high",
            "pattern": "dependency-vuln", "detail": "Found 2 known vulnerabilities"}
    out = T._scope_findings({"safe": False, "findings": [vuln]}, MAN, BASE)
    assert out["safe"] is True
    assert out["findings"] == []
    assert out["dependency_advisories"]["count"] == 1


def test_a_newly_added_vulnerable_pin_still_blocks():
    """If THIS task wrote the requirements file, its advisories are its own."""
    vuln = {"file": "requirements.txt", "line": 0, "severity": "high",
            "pattern": "dependency-vuln", "detail": "Found 1 vulnerability"}
    out = T._scope_findings({"safe": False, "findings": [vuln]},
                            {"requirements.txt"}, BASE)
    assert out["safe"] is False


def test_medium_findings_never_block_even_inside_the_diff():
    med = dict(MINE, severity="medium")
    out = T._scope_findings({"safe": False, "findings": [med]}, MAN, BASE)
    assert out["safe"] is True and out["findings"] == [med]
