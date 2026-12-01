"""Regression tests for the `llm:path-traversal` finding in the no-op guard.

Diff paths are untrusted (they come from task data produced by upstream
tooling), and `_product_files_touched` joins them onto the mirror root. These
tests pin that a hostile diff can neither read outside the mirror nor use an
escaping path to make the guard pass: such paths are dropped, so the task is
still rejected as `product files untouched` (fail-closed).
"""

import os

import pytest

from it_lead_mcp_server.utils.task_assignment import (
    _contained_path,
    _is_safe_rel_path,
    _norm_rel_path,
    _product_files_touched,
    apply_done_guards,
)


@pytest.fixture
def mirror(tmp_path):
    root = tmp_path / "mirror"
    (root / "app").mkdir(parents=True)
    (root / "app" / "main.py").write_text("print('main')\n", encoding="utf-8")
    return root


def _diff(*paths):
    return {"added": list(paths), "modified": [], "deleted": []}


ESCAPES = [
    "../../../../etc/passwd",
    "..",
    "../..",
    "app/../../outside",
    "./../outside",
    "/etc/passwd",
    "//host/share/outside",
    "C:/Windows/win.ini",
    "\\\\host\\share\\outside",
    "app/main.py\x00.txt",
    "",
]


@pytest.mark.parametrize("raw", ESCAPES)
def test_norm_rel_path_drops_unsafe(raw):
    assert _norm_rel_path(raw) == ""
    assert _is_safe_rel_path(_norm_rel_path(raw)) is False


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("app/main.py", "app/main.py"),
        ("./app/main.py", "app/main.py"),
        ("/app/main.py", ""),
        ("app\\main.py", "app/main.py"),
        ("app//main.py", "app//main.py"),
    ],
)
def test_norm_rel_path_keeps_repo_relative(raw, expected):
    assert _norm_rel_path(raw) == expected


def test_contained_path_blocks_escape(mirror, tmp_path):
    assert _contained_path(mirror, "app/main.py") is not None
    assert _contained_path(mirror, "../../../../etc/passwd") is None
    assert _contained_path(mirror, os.path.relpath(tmp_path, mirror) + "/x") is None


def test_escaping_diff_path_cannot_touch_mirror(mirror, tmp_path):
    """A file that really exists outside the mirror must not count as touched."""
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    rel = os.path.relpath(outside, mirror)
    assert rel.startswith("..")
    assert (mirror / rel).exists() is True  # the raw join escapes...
    assert _product_files_touched(_diff(rel), mirror) is False  # ...the guard ignores it


def test_absolute_diff_path_cannot_touch_mirror(mirror, tmp_path):
    outside = tmp_path / "abs.txt"
    outside.write_text("secret\n", encoding="utf-8")
    assert _product_files_touched(_diff(str(outside)), mirror) is False


def test_symlink_escape_cannot_touch_mirror(mirror, tmp_path):
    outside = tmp_path / "target"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
    os.symlink(outside, mirror / "link")
    assert (mirror / "link" / "secret.txt").exists() is True
    assert _product_files_touched(_diff("link/secret.txt"), mirror) is False


def test_legitimate_nested_path_still_counts(mirror):
    assert _product_files_touched(_diff("app/main.py"), mirror) is True
    assert _product_files_touched(_diff("./app/main.py"), mirror) is True


def test_guard_rejects_when_only_escape_paths(mirror):
    task = {
        "product_id": "prod-42",
        "status": "done",
        "git_url": "https://git.example.invalid/prod-42.git",
        "results_tree": "",
        "product_mirror": str(mirror),
        "diff": _diff("../../../../etc/passwd"),
        "activity": [],
    }
    result = apply_done_guards(task)
    assert result["status"] == "needs_revision"
    assert result["reason"] == "product files untouched"
    assert [e["event"] for e in result["activity"]] == ["product_noop"]
