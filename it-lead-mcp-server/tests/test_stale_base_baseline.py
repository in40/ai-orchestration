"""P4b/P4: baseline B is a precondition of the stale-base rebase, and a clean
rebase triggers a security rescan scoped by B (plan rounds 4-5).

Run: python -m pytest it-lead-mcp-server/tests -q
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402


class _R:
    def __init__(self, rc=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = rc, stdout, stderr


def _mgr(monkeypatch):
    m = T.__new__(T)
    m._activity = []
    m._log_activity = lambda t, e, agent=None, detail=None: m._activity.append((e, detail))
    m._update_task_status = lambda t, st, r, **k: m._activity.append(("status", st, r)) or True
    m._md_value = staticmethod(lambda md, k: (md or {}).get(k))
    m._recheck_qa_after_rebase = lambda t, md: True
    m._reseed_count = lambda t, md: 0
    return m


VERDICT = {"overlap": ["app/Main.java"]}
MD = {"git_url": "git@x/repo", "file_manifest": [{"path": "app/New.java"}]}


def test_baseline_b_failure_blocks_the_rebase(monkeypatch):
    m = _mgr(monkeypatch)
    calls = []

    def run(*a):
        calls.append(a)
        return _R(128, stderr="fatal: not a tree object")
    m._security_gate = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("security must not run when B failed"))
    took = m._treat_stale_base("t", MD, None, run, "mirror", "work",
                               "task/t", "p", "deadbeef", VERDICT)
    assert took is True
    events = [e[0] for e in m._activity]
    assert "baseline_write_failed" in events
    assert ("status", "needs_revision") == tuple(m._activity[-1][:2])
    assert not any("rebase" in a for c in calls for a in c[0])


def test_clean_rebase_rescans_security_scoped_by_main(monkeypatch):
    m = _mgr(monkeypatch)
    seen = {}

    def run(*a):
        if a[:3] == ("git", "ls-tree", "-r"):
            return _R(0, stdout="app/Main.java\nREADME.md\n")
        return _R(0)  # rebase ok
    def sec(task_id, gu, manifest=None, base=None, baseline_findings=None):
        seen.update(gu=gu, manifest=manifest, base=base)
        return True, {"safe": True}
    m._security_gate = sec
    took = m._treat_stale_base("t", MD, None, run, "mirror", "work",
                               "task/t", "p", "deadbeef", VERDICT)
    assert took is False  # clean: caller pushes + opens PR
    assert seen["base"] == ["app/Main.java", "README.md"]  # B, not A
    assert seen["manifest"] == ["app/New.java"]
    assert "security_gate_rebase" in [e[0] for e in m._activity]


def test_rebase_rescan_fail_parks_the_task(monkeypatch):
    m = _mgr(monkeypatch)
    def run(*a):
        if a[:3] == ("git", "ls-tree", "-r"):
            return _R(0, stdout="app/Main.java\n")
        return _R(0)
    m._security_gate = lambda *a, **k: (False, {"findings": [{"rule": "eval"}]})
    took = m._treat_stale_base("t", MD, None, run, "mirror", "work",
                               "task/t", "p", "deadbeef", VERDICT)
    assert took is True
    assert m._activity[-1][1] == "needs_revision"


def test_p4c_findings_level_baseline():
    """A high finding that already exists in main's tree (same file+pattern)
    does not block; a NEW pattern in the same file does."""
    out = {"safe": False, "findings": [
        {"file": "app.py", "pattern": "eval", "severity": "high"},
        {"file": "app.py", "pattern": "secret", "severity": "high"}]}
    res = T._scope_findings(out, manifest=["app.py"], base=["app.py"],
                            baseline_findings=[{"file": "app.py", "pattern": "eval"}])
    assert res["safe"] is False                       # 'secret' is new -> blocks
    assert [f["pattern"] for f in res["findings"]] == ["secret"]
    assert res.get("baseline_matched") == 1
    # only-baseline-matching findings => pass
    out2 = {"safe": False, "findings": [
        {"file": "app.py", "pattern": "eval", "severity": "high"}]}
    res2 = T._scope_findings(out2, manifest=["app.py"], base=["app.py"],
                             baseline_findings=[{"file": "app.py", "pattern": "eval"}])
    assert res2["safe"] is True and res2["findings"] == []
