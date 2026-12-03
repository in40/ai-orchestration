"""Stale-base detection for product pull requests.

A task's workspace is seeded from a product main commit (recorded in the
workspace's ``.build-base`` file as ``<repo>\\n<sha>``). If main moves while
the task builds, the resulting PR can silently REVERT newer merged work even
though GitHub marks it ``mergeable:clean`` — there is no textual conflict, the
coder's copy of a file simply predates current main, so "changing" it rolls
real work back. Observed twice in two days: PR #33 mirror-reverted PR #32
across seven files (ArtifactBlock, artifact_publish, Navigation, ...); PR #27
the day before.

This module is pure git plumbing driven by an injected ``run`` callable so it
can be tested against a throwaway repo (or with git mocked) without touching
the network. ``run`` is any callable ``run(args: list[str]) -> obj`` where the
returned object exposes ``.returncode`` (int) and ``.stdout`` (str) — a
``subprocess.CompletedProcess`` fits directly.
"""
from pathlib import Path


def seed_base_sha(ws):
    """The commit the workspace was seeded from (``.build-base`` second token).

    Returns "" when the file is missing or malformed so the caller can fall
    back to a merge-base."""
    try:
        parts = Path(ws, ".build-base").read_text(encoding="utf-8").split()
    except Exception:
        return ""
    return parts[1] if len(parts) >= 2 else ""


def remote_head_sha(run, url, branch="main"):
    """Current HEAD sha of ``branch`` on a remote, via ``git ls-remote``.

    Falls back to the remote's symbolic HEAD when the named branch is absent.
    Returns "" if the remote is unreachable."""
    if not url:
        return ""
    for ref in (f"refs/heads/{branch}", "HEAD"):
        try:
            r = run(["git", "ls-remote", url, ref])
        except Exception:
            return ""
        if getattr(r, "returncode", 1) == 0:
            out = (getattr(r, "stdout", "") or "").strip()
            if out:
                return out.split()[0]
    return ""


def rev_parse(run, cwd, ref):
    """Resolve ``ref`` inside ``cwd`` (fallback when ls-remote is unavailable)."""
    try:
        r = run(["git", "-C", cwd, "rev-parse", ref])
    except Exception:
        return ""
    return (getattr(r, "stdout", "") or "").strip() if getattr(r, "returncode", 1) == 0 else ""


def merge_base(run, cwd, ref_a, ref_b):
    """Best-common-ancestor of two refs, or "" if it cannot be computed."""
    try:
        r = run(["git", "-C", cwd, "merge-base", ref_a, ref_b])
    except Exception:
        return ""
    return (getattr(r, "stdout", "") or "").strip() if getattr(r, "returncode", 1) == 0 else ""


def changed_files(run, cwd, a, b):
    """Set of paths that differ between two commits (empty on any failure)."""
    try:
        r = run(["git", "-C", cwd, "diff", "--name-only", a, b])
    except Exception:
        return set()
    if getattr(r, "returncode", 1) != 0:
        return set()
    return {ln.strip() for ln in (getattr(r, "stdout", "") or "").splitlines() if ln.strip()}


def count_commits(run, cwd, a, b):
    """How many commits ``b`` is ahead of ``a`` (0 on any failure)."""
    try:
        r = run(["git", "-C", cwd, "rev-list", "--count", f"{a}..{b}"])
    except Exception:
        return 0
    if getattr(r, "returncode", 1) != 0:
        return 0
    try:
        return int((getattr(r, "stdout", "") or "0").split()[0])
    except (ValueError, IndexError):
        return 0


def detect(run, cwd, base_sha, head_sha, pr_files):
    """Compare the seeding base with the current main HEAD and intersect files.

    Returns a verdict dict:
      status   "clean"      base == head (or unknown) -> nothing to do
               "no_overlap" main moved, PR touches none of the moved files
               "stale_base" main moved AND the PR touches files main also
                            changed since the base -> a naive merge would
                            clobber real work
      behind   int, commits main moved since the base
      overlap  sorted list of files present in BOTH (main changes) and the PR
      main_files sorted list of files main changed between base and head
    """
    pr_files = set(pr_files or set())
    if not base_sha or not head_sha or base_sha == head_sha:
        return {"status": "clean", "behind": 0, "overlap": [], "main_files": []}
    main_files = changed_files(run, cwd, base_sha, head_sha)
    behind = count_commits(run, cwd, base_sha, head_sha)
    overlap = sorted(main_files & pr_files)
    if not overlap:
        return {"status": "no_overlap", "behind": behind,
                "overlap": [], "main_files": sorted(main_files)}
    return {"status": "stale_base", "behind": behind,
            "overlap": overlap, "main_files": sorted(main_files)}
