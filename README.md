# it-lead-mcp-server — product done guards

Task acceptance logic for the it-lead pipeline. Product tasks can no longer
reach status `done` through two known holes:

1. **No artifact** — a product task with an empty `git_url` and an empty (or
   missing) results tree (e.g. routing picked a tool that returned an empty
   result and the task "completed" in 0 seconds) is rejected: `needs_revision`,
   reason `no artifact`. Guard flag: `ENABLE_NO_ARTIFACT_CHECK` (default on).
2. **Product no-op** — a product task whose added/modified/deleted diff paths
   did not exist in the pre-task product mirror (only new packages/files), or
   whose mirror is unreadable, is rejected: `needs_revision`, reason
   `product files untouched`, plus a `product_noop` event in the task activity
   (not a silent rejection). Guard flag: `ENABLE_PRODUCT_NOOP_CHECK`
   (default on).

Tasks without `product_id` are never modified. See `.env.example`.

## Layout

- `it_lead_mcp_server/utils/task_assignment.py` — exports
  `ENABLE_PRODUCT_NOOP_CHECK`, `ENABLE_NO_ARTIFACT_CHECK`, `_env_enabled`,
  `_has_artifact`, `_is_safe_rel_path`, `_norm_rel_path`, `_contained_path`,
  `_product_files_touched`, `apply_done_guards`.
- `tests/test_task_assignment_product_noop.py` — no-op guard tests
  (tmp_path mirror, fake diff/results tree).
- `tests/test_task_assignment_no_artifact.py` — no-artifact guard tests.
- `tests/test_task_assignment_path_traversal.py` — mirror-escape tests for
  untrusted diff paths.

## Diff paths are untrusted input

The `diff` payload is produced by upstream tooling (LLM/agent output), so the
no-op guard treats every path in it as hostile: `_norm_rel_path` normalises
separators and drops anything absolute, drive-qualified (`C:/…`), UNC
(`//host/share`), NUL-bearing, or containing a `..` segment; `_contained_path`
then `realpath`-resolves the join and refuses it unless it stays inside the
mirror root (this also blocks symlinks pointing out of the mirror). Only the
existence of in-mirror paths is probed — file contents are never read, and no
path is opened, executed or written, so the guard cannot leak or touch anything
outside `product_mirror`. Dropping an escaping path is fail-closed: it simply
does not count as "touched", so a task whose only diff paths escape is rejected
as `product files untouched` instead of being accepted.

## Run tests

From the repository root:

```bash
python -m pytest it-lead-mcp-server/tests -q
```

`conftest.py` puts `it-lead-mcp-server/` on `sys.path`, so the package imports
without installation. Dependencies: `pytest` only (`pip install -r
requirements.txt`); the module itself is stdlib-only.

### Dependency security

`requirements.txt` pins `pytest==9.2.0`. The previous pin (`9.0.2`) was flagged
by the dependency scanner for CVE-2025-71176 (GHSA-6w46-j5rx-g56g /
PYSEC-2026-1845): on UNIX, pytest reused predictable `/tmp/pytest-of-{user}`
directories, letting a local user cause a denial of service or escalate
privileges. Upstream fixed it in 9.0.3, so the pin was raised to the current
patched release. Safe to bump: pytest is a test-only dependency (the shipped
module is stdlib-only and never imports it), the guard tests use `tmp_path`
rather than the legacy `tmpdir` fixture, and the full suite passes on 9.2.0
(`21 passed`). Keep the pin exact so installs stay reproducible and auditable.

## Usage

```python
from it_lead_mcp_server.utils.task_assignment import apply_done_guards

task = apply_done_guards(task)  # call before persisting status "done"
```

Task fields: `product_id`, `status`, `git_url`, `results_tree` (path),
`product_mirror` (path), `diff` (`{"added": [...], "modified": [...],
"deleted": [...]}`), `activity`.

## Visual assets

No images generated: this is a backend/pipeline logic change with no UI, so
CSS/SVG/image assets are not applicable.
