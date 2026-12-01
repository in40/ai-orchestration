"""Task acceptance logic for the it-lead pipeline: done guards for product tasks.

Two guards run when a task with ``product_id`` transitions to status ``done``
(both enabled by default, both disableable via .env flags):

1. **No artifact** (``ENABLE_NO_ARTIFACT_CHECK``): a product task cannot be
   accepted as ``done`` without an artifact — no ``git_url`` and an empty
   (or missing) results tree means nothing was produced (e.g. routing picked a
   tool that returned an empty result and the task "completed" in 0 seconds).
   Status becomes ``needs_revision`` with reason ``'no artifact'``.

2. **Product no-op** (``ENABLE_PRODUCT_NOOP_CHECK``): a product task cannot be
   accepted as ``done`` unless at least one added/modified/deleted diff path
   existed in the pre-task product mirror. If the diff only adds brand-new
   files (the pipeline built a green field from scratch) — or the mirror is
   unreadable — status becomes ``needs_revision`` with reason
   ``'product files untouched'`` and a ``product_noop`` event is appended to
   the task activity (not a silent rejection, the explanation is recorded).

Tasks without ``product_id`` are never modified.

Expected task dict fields:

* ``product_id`` — product identifier (guards only apply when present).
* ``status`` — proposed status; only ``done`` is guarded.
* ``git_url`` — artifact repo URL, may be empty.
* ``results_tree`` — path to the results directory, may be empty/missing.
* ``product_mirror`` — path to the product mirror as it existed before the task.
* ``diff`` — ``{"added": [...], "modified": [...], "deleted": [...]}`` with
  paths relative to the product repo root. Untrusted input: absolute paths and
  paths containing ``..`` segments are ignored (see ``_is_safe_rel_path``), so a
  hostile diff cannot probe outside the mirror.
* ``activity`` — list of activity events (created if missing on rejection).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

__all__ = [
    "ENABLE_PRODUCT_NOOP_CHECK",
    "ENABLE_NO_ARTIFACT_CHECK",
    "_env_enabled",
    "_has_artifact",
    "_is_safe_rel_path",
    "_norm_rel_path",
    "_contained_path",
    "_product_files_touched",
    "apply_done_guards",
]

# Environment flag names for the two guards. Both default to enabled.
ENABLE_PRODUCT_NOOP_CHECK = "ENABLE_PRODUCT_NOOP_CHECK"
ENABLE_NO_ARTIFACT_CHECK = "ENABLE_NO_ARTIFACT_CHECK"

_FALSY = {"", "0", "false", "no", "off"}

REASON_NO_ARTIFACT = "no artifact"
REASON_PRODUCT_FILES_UNTOUCHED = "product files untouched"

_DIFF_KEYS = ("added", "modified", "deleted")


def _env_enabled(name: str, default: bool = True) -> bool:
    """Read a boolean feature flag from the environment.

    Unset falls back to ``default`` (True for the guards). Values ``0``,
    ``false``, ``no``, ``off`` (case-insensitive, blank included) disable the
    flag; anything else (e.g. ``1``, ``true``) enables it.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in _FALSY


def _has_artifact(git_url: Any, results_tree: Any) -> bool:
    """True if the task produced an artifact.

    An artifact exists when ``git_url`` is a non-empty string, or when
    ``results_tree`` points to a directory that contains at least one file
    (recursively). An empty tool result leaves both blank/empty, which is
    exactly the case the no-artifact guard must reject.
    """
    if str(git_url or "").strip():
        return True
    tree = str(results_tree or "").strip()
    if not tree:
        return False
    path = Path(tree)
    try:
        if not path.is_dir():
            return False
        for _root, _dirs, files in os.walk(path):
            if files:
                return True
    except OSError:
        return False
    return False


def _is_safe_rel_path(text: str) -> bool:
    """True when ``text`` is a plain repo-relative path (no escape attempt).

    Diff paths come from task data produced upstream (LLM/agent tool output),
    so they are untrusted input. Rejected here: empty strings, embedded NULs,
    POSIX/Windows absolute paths, drive-qualified paths (``C:/...``), UNC shares
    (``//host/share``) and any path containing a ``..`` segment. Dropping them
    is fail-closed: an escaping path can never make the no-op guard pass.
    """
    if not text or "\x00" in text:
        return False
    if text.startswith("/") or text.startswith("\\\\"):
        return False
    if len(text) >= 2 and text[1] == ":" and text[0].isalpha():  # "C:foo"
        return False
    return ".." not in text.split("/")


def _norm_rel_path(path: Any) -> str:
    """Normalise a diff path to a safe mirror-relative path, or ``""``.

    ``""`` means "not usable" (empty or path-traversal/absolute input) and the
    caller skips it, so ``..`` sequences can no longer escape the mirror root.
    """
    text = str(path or "").strip().replace("\\", "/")
    if text.startswith("/"):  # POSIX absolute or UNC share: not repo-relative
        return ""
    while text.startswith("./"):
        text = text[2:]
    text = text.strip("/")
    if not _is_safe_rel_path(text):
        return ""
    return text


def _diff_paths(diff: Optional[Mapping[str, Any]]) -> List[str]:
    paths: List[str] = []
    if not diff:
        return paths
    for key in _DIFF_KEYS:
        for raw in diff.get(key) or []:
            rel = _norm_rel_path(raw)
            if rel:
                paths.append(rel)
    return paths


def _contained_path(root: Path, rel: str) -> Optional[Path]:
    """Join ``rel`` onto ``root`` and keep it only if it stays inside ``root``.

    Defence in depth behind ``_is_safe_rel_path``: both sides are resolved with
    ``realpath`` (so symlinks pointing out of the mirror are caught too) before
    the containment test, and ``None`` is returned for anything that escapes.
    """
    try:
        root_real = Path(os.path.realpath(root))
        target = Path(os.path.realpath(root_real / rel))
    except (OSError, ValueError):
        return None
    if target == root_real or root_real in target.parents:
        return target
    return None


def _product_files_touched(
    diff: Optional[Mapping[str, Any]], mirror: Any
) -> bool:
    """True if any added/modified/deleted diff path existed in the pre-task mirror.

    ``mirror`` is the product mirror directory as it existed before the task;
    diff paths are relative to its root. Fail-closed: a missing, empty or
    unreadable mirror (or an empty diff) returns False, so the guard rejects
    the done transition instead of silently accepting an unverifiable task.
    Diff paths that are absolute or traverse out of the mirror (``../..``) are
    dropped rather than probed, so a hostile diff cannot read outside the root.
    """
    mirror_dir = str(mirror or "").strip()
    if not mirror_dir:
        return False
    root = Path(mirror_dir)
    try:
        if not root.is_dir():
            return False
        next(root.iterdir(), None)  # readability probe (an empty dir is fine)
    except OSError:
        return False
    for rel in _diff_paths(diff):
        target = _contained_path(root, rel)
        if target is None:
            continue
        try:
            if target.exists():
                return True
        except OSError:
            continue
    return False


def _reject(task: Dict[str, Any], reason: str, event: Optional[str] = None) -> Dict[str, Any]:
    """Flip the task to needs_revision with an explanation."""
    task["status"] = "needs_revision"
    task["reason"] = reason
    if event is not None:
        activity = task.setdefault("activity", [])
        if isinstance(activity, list):
            activity.append({"event": event, "reason": reason})
    return task


def apply_done_guards(task: Dict[str, Any]) -> Dict[str, Any]:
    """Apply the product done guards to a task transitioning to done.

    Mutates and returns the same task dict.

    * Tasks without ``product_id`` are returned unchanged.
    * Tasks whose status is not ``done`` are returned unchanged (the guards
      only gate the transition to done).
    * ``ENABLE_NO_ARTIFACT_CHECK`` on (default) and no artifact (empty
      ``git_url`` and empty/missing results tree): ``needs_revision`` with
      reason ``'no artifact'``.
    * Else ``ENABLE_PRODUCT_NOOP_CHECK`` on (default) and no added/modified/
      deleted diff path existed in the pre-task product mirror (or the mirror
      is unreadable): ``needs_revision`` with reason ``'product files
      untouched'`` plus a ``product_noop`` activity event.
    """
    if not task.get("product_id"):
        return task
    if task.get("status") != "done":
        return task

    if _env_enabled(ENABLE_NO_ARTIFACT_CHECK) and not _has_artifact(
        task.get("git_url"), task.get("results_tree")
    ):
        return _reject(task, REASON_NO_ARTIFACT)

    if _env_enabled(ENABLE_PRODUCT_NOOP_CHECK) and not _product_files_touched(
        task.get("diff"), task.get("product_mirror")
    ):
        return _reject(task, REASON_PRODUCT_FILES_UNTOUCHED, "product_noop")

    return task
