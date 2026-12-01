"""Done-acceptance gate — corrected pipeline logic (task-1796049405138).

Standalone artifact of the fix applied in
it-lead-mcp-server/it_lead_mcp_server/utils/task_assignment.py
(TaskAssignmentManager._done_gate, wired into _update_task_status and both
workflow-completion paths). This module mirrors that logic 1:1 so the gate
can be validated, smoke-run (`python result.py`) and unit-tested without the
pipeline runtime, DB or network.

Problem being fixed:
1. A product task could reach status 'done' without changing a single product
   file: the pipeline built a greenfield tree from scratch and the gates did
   not notice. Now: for a task with product_id, 'done' requires the artifact
   diff to touch at least one file that existed in the product mirror before
   the task; otherwise -> needs_revision, reason 'product files untouched',
   activity event 'product_noop' (never a silent refusal - the reason is
   logged with an explanation).
2. A task could close in 0 seconds on an empty tool result (routing picked
   generate_test_suite, it returned nothing). Now: no git_url and no
   results-tree -> no 'done'; instead needs_revision, reason 'no artifact',
   activity event 'no_artifact'.

Both checks are toggleable via .env and ON by default:
    ACCEPTANCE_REQUIRE_ARTIFACT=1|0
    ACCEPTANCE_REQUIRE_PRODUCT_DIFF=1|0
Tasks without product_id keep the old behaviour (gate returns None).

Run: python result.py   (prints the acceptance scenarios, exits 0)
"""
import json
import os

__all__ = [
    "acceptance_flag",
    "product_id_from",
    "has_artifact",
    "done_gate",
    "apply_done_transition",
]

# Reasons returned by done_gate (park the task in needs_revision with these).
NO_ARTIFACT = "no artifact"
PRODUCT_FILES_UNTOUCHED = "product files untouched"


def acceptance_flag(name):
    """.env toggle for the done-acceptance checks (on unless switched off:
    unset/empty means enabled; 0/false/no/off disables)."""
    return (os.environ.get(name) or "").strip().lower() not in (
        "0", "false", "no", "off")


def product_id_from(md, depth=0):
    """product_id may sit at top level or nested in assign wrappers."""
    if not isinstance(md, dict) or depth > 4:
        return None
    if md.get("product_id"):
        return md["product_id"]
    for v in md.values():
        r = product_id_from(v, depth + 1)
        if r:
            return r
    return None


def _metadata_of(task):
    md = (task or {}).get("metadata") or {}
    if isinstance(md, str):
        try:
            md = json.loads(md)
        except Exception:
            md = {}
    return md if isinstance(md, dict) else {}


def has_artifact(metadata, artifact_files=()):
    """A deliverable exists: a recorded git_url/path or a non-empty
    results tree. artifact_files is the set of task artifact paths relative
    to results/<task_id>/; an empty set means 'cannot enumerate', never
    'the task produced nothing' - the caller passes what it could list."""
    md = metadata or {}
    for k in ("git_url", "path"):
        if str(md.get(k) or "").strip():
            return True
    return bool(artifact_files)


def done_gate(task, product_base_files=None, artifact_files=None):
    """Acceptance gate for the 'done' transition.

    Returns None when 'done' is allowed, otherwise the reason string to park
    the task in needs_revision. `product_base_files` is the set of paths
    tracked in the product mirror before the task (empty set = mirror
    unavailable -> nothing to prove -> fail open). `artifact_files` is the
    task's artifact tree listing (see has_artifact).

    Mirrors TaskAssignmentManager._done_gate; the pipeline additionally
    logs activity events 'no_artifact' / 'product_noop' with an explanation
    (returned here in `activity` so callers can emit them)."""
    out = {"reason": None, "activity": []}
    try:
        md = _metadata_of(task)
        if not product_id_from(md):
            return out  # acceptance checks are for product tasks only
        files = set(artifact_files or ())
        if acceptance_flag("ACCEPTANCE_REQUIRE_ARTIFACT") \
                and not has_artifact(md, files):
            out["activity"].append((
                "no_artifact",
                "done отклонён: у задачи нет ни git_url, ни results-дерева "
                "(инструмент вернул пустой результат) — needs_revision вместо done"))
            out["reason"] = NO_ARTIFACT
            return out
        if acceptance_flag("ACCEPTANCE_REQUIRE_PRODUCT_DIFF"):
            base = set(product_base_files or ())
            if base:  # mirror unavailable -> nothing to prove -> don't block
                if files and not (files & base):
                    out["activity"].append((
                        "product_noop",
                        f"done отклонён: ни один из {len(files)} файлов артефакта "
                        f"не существовал в зеркале продукта до задачи "
                        f"({len(base)} файл(ов)) — конвейер собрал новое дерево "
                        "с нуля вместо правок существующих файлов продукта — "
                        "needs_revision вместо done"))
                    out["reason"] = PRODUCT_FILES_UNTOUCHED
        return out
    except Exception:
        # a broken gate must not break the pipeline itself
        return out


def apply_done_transition(task, product_base_files=None, artifact_files=None):
    """Decide the status a 'done' request must actually take.

    Returns (status, reason, activity): ('done', <requested reason>, []) when
    the gate passes, otherwise ('needs_revision', <gate reason>, events)."""
    gate = done_gate(task, product_base_files, artifact_files)
    if gate["reason"]:
        return "needs_revision", gate["reason"], gate["activity"]
    return "done", (task or {}).get("status_reason", "workflow complete"), []


def _self_check():
    """Run the four acceptance scenarios from the task spec."""
    base = {"app/main.py", "app/util.py", "README.md"}
    task = lambda md: {"task_id": "t", "status": "in_progress", "metadata": md}
    cases = [
        # edit of an existing product file -> done
        (task({"product_id": 7}), base, {"app/main.py"}, "done"),
        # only a new package in the artifact -> needs_revision
        (task({"product_id": 7}), base, {"greenfield/__init__.py"},
         "needs_revision"),
        # task without product_id -> behaviour unchanged even with no artifact
        (task({"some": "metadata"}), set(), set(), "done"),
        # empty tool result (no git_url, no tree) -> not done
        (task({"product_id": 7}), base, set(), "needs_revision"),
    ]
    failures = 0
    for t, b, f, want in cases:
        got, reason, _ = apply_done_transition(t, b, f)
        ok = got == want
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'}: {got:15s} ({reason})")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(_self_check())
