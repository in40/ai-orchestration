"""Tests for the product no-op done guard (ENABLE_PRODUCT_NOOP_CHECK).

A product task must not become ``done`` unless at least one added/modified/
deleted diff path existed in the pre-task product mirror. Otherwise the status
becomes ``needs_revision`` with reason ``'product files untouched'`` and a
``product_noop`` event lands in the task activity.

Uses a tmp_path mirror and a fake diff/results tree.
"""

import pytest

from it_lead_mcp_server.utils.task_assignment import (
    ENABLE_NO_ARTIFACT_CHECK,
    ENABLE_PRODUCT_NOOP_CHECK,
    _product_files_touched,
    apply_done_guards,
)


def _make_mirror(tmp_path):
    """Pre-task product mirror with two existing product files."""
    mirror = tmp_path / "mirror"
    (mirror / "app").mkdir(parents=True)
    (mirror / "app" / "main.py").write_text("print('main')\n", encoding="utf-8")
    (mirror / "app" / "utils.py").write_text("X = 1\n", encoding="utf-8")
    return mirror


def _make_results_tree(tmp_path):
    """Fake non-empty results tree so the artifact guard passes."""
    tree = tmp_path / "results"
    tree.mkdir()
    (tree / "artifact.patch").write_text("--- a/app/main.py\n", encoding="utf-8")
    return tree


def _product_task(tmp_path, monkeypatch, **overrides):
    """Baseline product task that passes both guards."""
    monkeypatch.setenv(ENABLE_PRODUCT_NOOP_CHECK, "1")
    task = {
        "id": "task-1796049405138",
        "product_id": "prod-42",
        "status": "done",
        "git_url": "https://git.example.invalid/prod-42.git",
        "results_tree": str(_make_results_tree(tmp_path)),
        "product_mirror": str(_make_mirror(tmp_path)),
        "diff": {"added": [], "modified": ["app/main.py"], "deleted": []},
        "activity": [],
    }
    task.update(overrides)
    return task


def _noop_events(task):
    return [e for e in task.get("activity", []) if e.get("event") == "product_noop"]


def test_existing_product_file_edited_remains_done(tmp_path, monkeypatch):
    task = _product_task(
        tmp_path,
        monkeypatch,
        diff={"added": ["app/new_module.py"], "modified": ["app/utils.py"], "deleted": []},
    )
    result = apply_done_guards(task)
    assert result["status"] == "done"
    assert "reason" not in result
    assert _noop_events(result) == []


def test_only_new_package_needs_revision(tmp_path, monkeypatch):
    task = _product_task(
        tmp_path,
        monkeypatch,
        diff={"added": ["newpkg/__init__.py", "newpkg/core.py"], "modified": [], "deleted": []},
    )
    result = apply_done_guards(task)
    assert result["status"] == "needs_revision"
    assert result["reason"] == "product files untouched"
    events = _noop_events(result)
    assert len(events) == 1
    assert events[0]["reason"] == "product files untouched"


def test_deleted_product_file_counts_as_touched(tmp_path, monkeypatch):
    task = _product_task(
        tmp_path,
        monkeypatch,
        diff={"added": [], "modified": [], "deleted": ["app/main.py"]},
    )
    result = apply_done_guards(task)
    assert result["status"] == "done"
    assert _noop_events(result) == []


def test_unreadable_mirror_needs_revision(tmp_path, monkeypatch):
    task = _product_task(tmp_path, monkeypatch, product_mirror=str(tmp_path / "no-such-mirror"))
    result = apply_done_guards(task)
    assert result["status"] == "needs_revision"
    assert result["reason"] == "product files untouched"
    assert _noop_events(result)


def test_task_without_product_id_unchanged(tmp_path, monkeypatch):
    task = _product_task(
        tmp_path,
        monkeypatch,
        diff={"added": ["newpkg/__init__.py"], "modified": [], "deleted": []},
    )
    del task["product_id"]
    result = apply_done_guards(task)
    assert result["status"] == "done"
    assert "reason" not in result
    assert _noop_events(result) == []


@pytest.mark.parametrize("flag", ["0", "false", "no", "off"])
def test_disabled_flag_skips_check(tmp_path, monkeypatch, flag):
    monkeypatch.setenv(ENABLE_PRODUCT_NOOP_CHECK, flag)
    task = _product_task(
        tmp_path,
        monkeypatch,
        diff={"added": ["newpkg/__init__.py", "newpkg/core.py"], "modified": [], "deleted": []},
    )
    # _product_task re-sets the flag to "1"; override again after construction.
    monkeypatch.setenv(ENABLE_PRODUCT_NOOP_CHECK, flag)
    result = apply_done_guards(task)
    assert result["status"] == "done"
    assert "reason" not in result
    assert _noop_events(result) == []


def test_product_files_touched_helper(tmp_path):
    mirror = _make_mirror(tmp_path)
    assert _product_files_touched({"modified": ["app/main.py"]}, mirror) is True
    assert _product_files_touched({"added": ["newpkg/core.py"]}, mirror) is False
    assert _product_files_touched({"added": [], "modified": [], "deleted": []}, mirror) is False
    assert _product_files_touched({"modified": ["app/main.py"]}, None) is False
    assert _product_files_touched({"modified": ["app/main.py"]}, tmp_path / "missing") is False
