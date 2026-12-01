"""Tests for the no-artifact done guard (ENABLE_NO_ARTIFACT_CHECK).

A product task with an empty ``git_url`` and an empty results tree cannot
become ``done``: the status becomes ``needs_revision`` with reason
``'no artifact'``. Reuses helpers from task_assignment.
"""

import pytest

from it_lead_mcp_server.utils.task_assignment import (
    ENABLE_NO_ARTIFACT_CHECK,
    ENABLE_PRODUCT_NOOP_CHECK,
    _env_enabled,
    _has_artifact,
    apply_done_guards,
)


def _make_results_tree(directory, files=()):
    directory.mkdir(parents=True, exist_ok=True)
    for name in files:
        (directory / name).write_text("content\n", encoding="utf-8")
    return directory


def _product_task(tmp_path, monkeypatch, **overrides):
    """Product task with the artifact guard on and the noop guard isolated off."""
    monkeypatch.setenv(ENABLE_NO_ARTIFACT_CHECK, "1")
    monkeypatch.setenv(ENABLE_PRODUCT_NOOP_CHECK, "0")
    task = {
        "id": "task-1796049405138",
        "product_id": "prod-42",
        "status": "done",
        "git_url": "https://git.example.invalid/prod-42.git",
        "results_tree": str(_make_results_tree(tmp_path / "results", files=["artifact.patch"])),
        "product_mirror": str(tmp_path / "mirror"),
        "diff": {"added": [], "modified": ["app/main.py"], "deleted": []},
        "activity": [],
    }
    task.update(overrides)
    return task


def test_empty_git_url_and_empty_results_tree_cannot_be_done(tmp_path, monkeypatch):
    empty_tree = _make_results_tree(tmp_path / "empty_results")
    task = _product_task(tmp_path, monkeypatch, git_url="", results_tree=str(empty_tree))
    result = apply_done_guards(task)
    assert result["status"] == "needs_revision"
    assert result["reason"] == "no artifact"


def test_missing_results_tree_and_no_git_url_needs_revision(tmp_path, monkeypatch):
    task = _product_task(
        tmp_path, monkeypatch, git_url=None, results_tree=str(tmp_path / "no-such-tree")
    )
    result = apply_done_guards(task)
    assert result["status"] == "needs_revision"
    assert result["reason"] == "no artifact"


def test_git_url_alone_passes(tmp_path, monkeypatch):
    empty_tree = _make_results_tree(tmp_path / "empty_results")
    task = _product_task(tmp_path, monkeypatch, results_tree=str(empty_tree))
    result = apply_done_guards(task)
    assert result["status"] == "done"
    assert "reason" not in result


def test_non_empty_results_tree_alone_passes(tmp_path, monkeypatch):
    tree = _make_results_tree(tmp_path / "full_results", files=["patch.diff"])
    task = _product_task(tmp_path, monkeypatch, git_url="", results_tree=str(tree))
    result = apply_done_guards(task)
    assert result["status"] == "done"
    assert "reason" not in result


def test_task_without_product_id_and_no_artifact_remains_done(tmp_path, monkeypatch):
    empty_tree = _make_results_tree(tmp_path / "empty_results")
    task = _product_task(tmp_path, monkeypatch, git_url="", results_tree=str(empty_tree))
    del task["product_id"]
    result = apply_done_guards(task)
    assert result["status"] == "done"
    assert "reason" not in result


@pytest.mark.parametrize("flag", ["0", "false", "no", "off"])
def test_disabled_flag_skips_check(tmp_path, monkeypatch, flag):
    empty_tree = _make_results_tree(tmp_path / "empty_results")
    task = _product_task(tmp_path, monkeypatch, git_url="", results_tree=str(empty_tree))
    monkeypatch.setenv(ENABLE_NO_ARTIFACT_CHECK, flag)
    result = apply_done_guards(task)
    assert result["status"] == "done"
    assert "reason" not in result


def test_has_artifact_helper(tmp_path):
    empty_tree = _make_results_tree(tmp_path / "empty_results")
    full_tree = _make_results_tree(tmp_path / "withfile", files=["a.txt"])
    assert _has_artifact("https://git.example.invalid/x.git", "") is True
    assert _has_artifact("", str(full_tree)) is True
    assert _has_artifact("", str(empty_tree)) is False
    assert _has_artifact("   ", None) is False
    assert _has_artifact("", str(tmp_path / "missing")) is False


def test_env_enabled_helper(monkeypatch):
    monkeypatch.delenv("SOME_FLAG_X", raising=False)
    assert _env_enabled("SOME_FLAG_X") is True
    assert _env_enabled("SOME_FLAG_X", default=False) is False
    monkeypatch.setenv("SOME_FLAG_X", "1")
    assert _env_enabled("SOME_FLAG_X", default=False) is True
    monkeypatch.setenv("SOME_FLAG_X", "0")
    assert _env_enabled("SOME_FLAG_X") is False
