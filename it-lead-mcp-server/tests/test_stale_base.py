"""Stale-base detector + treatment tests - no DB, no network.

Covers the PR #33 postmortem guard (it-lead-mcp-server/utils/task_assignment.py):
  (1) detector: base == HEAD -> silent (clean); main moved without file
      overlap -> "no_overlap"; with overlap -> "stale_base" (PR blocked).
  (2) successful rebase -> treatment returns False so the caller opens the PR
      with a 'rebased' note.
  (3) rebase conflict -> exactly one automatic re-seed for web tasks; binary
      tasks are blocked instead (no re-seed); a repeat detection becomes an
      honest needs_revision.

The detector runs against a real throwaway git repo; the treatment runs with
git mocked through an injected `run`. Mirrors the style of test_product_deploy.py.

Run: python -m pytest it-lead-mcp-server/tests/test_stale_base.py -q
"""
import os
import subprocess
import sys
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # it-lead-mcp-server/
sys.path.insert(0, ROOT)

from it_lead_mcp_server.utils import stale_base as sb  # noqa: E402
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402


def _run(args):
    return subprocess.run(args, capture_output=True, text=True, timeout=60)


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True, timeout=60)


@pytest.fixture
def repo(tmp_path):
    """A throwaway repo: main with a base commit, a task branch off base, and
    main that may or may not touch the same files as the task."""
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "config", "user.name", "t")
    (r / "base.txt").write_text("base\n", encoding="utf-8")
    (r / "keep.txt").write_text("keep\n", encoding="utf-8")
    _git(r, "add", "-A")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    base_sha = _git(r, "rev-parse", "HEAD").stdout.strip()
    return r, base_sha


def _commit_on_main(r, path, content):
    (r / path).write_text(content, encoding="utf-8")
    _git(r, "add", "-A")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", f"main {path}")
    return _git(r, "rev-parse", "HEAD").stdout.strip()


# ------------------------------------------------------------------ detector

def test_detector_clean_when_base_equals_head(repo):
    r, base = repo
    v = sb.detect(_run, str(r), base, base, {"anything"})
    assert v["status"] == "clean"
    assert v["behind"] == 0 and v["overlap"] == []


def test_detector_no_overlap_when_main_moved_elsewhere(repo):
    r, base = repo
    head = _commit_on_main(r, "main_only.txt", "new in main\n")
    # the PR touches a file main did NOT change
    v = sb.detect(_run, str(r), base, head, {"task_only.txt"})
    assert v["status"] == "no_overlap"
    assert v["behind"] == 1
    assert v["overlap"] == []
    assert "main_only.txt" in v["main_files"]


def test_detector_stale_base_on_overlap(repo):
    r, base = repo
    # main changes keep.txt after the task was seeded
    head = _commit_on_main(r, "keep.txt", "newer main version\n")
    # the PR also touches keep.txt -> a naive merge would revert main
    v = sb.detect(_run, str(r), base, head, {"keep.txt"})
    assert v["status"] == "stale_base"
    assert v["overlap"] == ["keep.txt"]
    assert v["behind"] == 1


def test_seed_base_sha_reads_build_base(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".build-base").write_text("git@example.com:p/r.git\n" + "a" * 40 + "\n",
                                    encoding="utf-8")
    assert sb.seed_base_sha(ws) == "a" * 40
    assert sb.seed_base_sha(tmp_path / "missing") == ""


def test_remote_head_sha_via_ls_remote(repo):
    r, base = repo
    head = _commit_on_main(r, "x.txt", "x\n")
    assert sb.remote_head_sha(_run, str(r), "main") == head


def test_changed_files_and_count(repo):
    r, base = repo
    head = _commit_on_main(r, "n.txt", "n\n")
    assert sb.changed_files(_run, str(r), base, head) == {"n.txt"}
    assert sb.count_commits(_run, str(r), base, head) == 1


# ----------------------------------------------------------------- treatment

class _R:
    def __init__(self, rc=0, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


def _mgr(md=None, rebase_rc=0):
    """Bare manager with the collaborators _treat_stale_base touches stubbed."""
    m = T.__new__(T)
    md = md or {}
    m._activity = []
    m._status = []
    m._reseed_calls = []
    m._log_activity = lambda tid, ev, agent=None, detail=None: m._activity.append((ev, detail))
    m._update_task_status = lambda tid, st, reason="", **k: m._status.append((st, reason))
    m._md_of = lambda tid: ({}, md)
    m._invalidate_qa_contract = lambda tid: None
    m._recheck_qa_after_rebase = lambda tid, metadata: True
    m._auto_reseed = lambda tid, metadata, mirror, files, head: m._reseed_calls.append(files)
    return m


def _run_for(rebase_rc):
    def run(*a):
        if "rebase" in a and "--abort" not in a:
            return _R(rebase_rc)
        return _R(0)
    return run


def _treat(m, rebase_rc, metadata=None, overlap=("keep.txt",)):
    return m._treat_stale_base(
        "task-1", metadata or {}, "work", _run_for(rebase_rc),
        "git@h:p/r.git", "git@h:p/r.git", "task/task-1", "prod",
        "b" * 40, {"overlap": list(overlap), "behind": 1,
                   "main_files": list(overlap), "status": "stale_base"})


def test_clean_rebase_returns_false_and_logs_pr_rebased():
    m = _mgr()
    assert _treat(m, rebase_rc=0) is False
    assert any(ev == "pr_rebased" for ev, _ in m._activity)
    assert m._reseed_calls == []  # no reseed when rebase is clean


def test_conflict_triggers_exactly_one_reseed():
    m = _mgr(md={})
    assert _treat(m, rebase_rc=1) is True
    assert len(m._reseed_calls) == 1
    assert m._reseed_calls[0] == ["keep.txt"]


def test_binary_conflict_blocks_pr_without_reseed():
    m = _mgr(md={"artifact_kind": "binary"})
    assert _treat(m, rebase_rc=1, metadata={"artifact_kind": "binary"}) is True
    assert m._reseed_calls == []
    stale = [d for ev, d in m._activity if ev == "pr_stale_base"]
    assert stale and "keep.txt" in stale[0]


def test_repeat_conflict_after_reseed_needs_revision():
    m = _mgr(md={"auto_reseed_count": 1})
    assert _treat(m, rebase_rc=1) is True
    assert m._reseed_calls == []  # second time: no more auto-reseed
    assert m._status and m._status[-1][0] == "needs_revision"
    assert "keep.txt" in m._status[-1][1]


def test_reseed_count_reads_metadata():
    m = _mgr(md={"auto_reseed_count": 2})
    assert m._reseed_count("task-1", {}) == 2
    # metadata is only the fallback when _md_of cannot answer
    m2 = T.__new__(T)
    def _boom(tid):
        raise RuntimeError("no storage")
    m2._md_of = _boom
    assert m2._reseed_count("task-1", {"auto_reseed_count": 1}) == 1
    assert m2._reseed_count("task-1", {}) == 0


def test_recheck_qa_fail_blocks_rebased_pr():
    m = _mgr()
    m._recheck_qa_after_rebase = lambda tid, metadata: False
    assert _treat(m, rebase_rc=0) is True  # clean rebase but QA failed -> handled
    assert m._status and m._status[-1][0] == "needs_revision"
