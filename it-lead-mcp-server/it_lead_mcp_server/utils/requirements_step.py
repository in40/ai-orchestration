"""P10: requirements-flow — step A (pre-planning ambiguity analysis).

Implements docs/p10-requirements-design.md (v8, frozen after 4 review rounds):
the requirements-engineer service becomes the SECOND analysis contour (its own
niche: pre-planning ambiguity analysis) with its own SLA (300s, skipped-policy
"б"). The built-in OpenSpec drafter is NOT touched.

Key rules from the design (each has a test):
 * selection by AMBIGUITY SIGNALS, not length; length is only an extra signal;
 * pre-criteria are computed ONCE on a single _task_snapshot BEFORE the step
   and are never re-read after it (no cyclical dependency on planning output);
 * clarify is ONE shared pool of <=3 open questions with a source
   (requirements_step / coder); >3 blockers => step A is NOT used
   (too_many_blockers goes to the human, coder questions are never cut);
 * skipped is distinguishable by reason: service_unavailable /
   criteria_not_met / too_many_blockers;
 * a reference finding re-evaluated by the coder as blocking joins the same
   pool with source=coder; with a full pool it goes to the human too.
"""
import json
import time
import uuid

# Selection markers (design v8: a constant WITH a test for the mechanism —
# adding a marker must reclassify a task into step A; tests/test_p10_step.py).
AMBIGUITY_MARKERS = (
    "auth", "rate", "sla", "должен", "в реальном времени", "для всех",
    "безопасн", "real-time", "must ", "shall ",
)
EXTERNAL_INTEGRATION_HINTS = (
    "api", "интеграц", "webhook", "oauth", "база данных", "database",
    "миграц", "migration",
)
ACCEPTANCE_HINTS = ("acceptance", "приёмка", "критерии", "should return",
                    "expected", "должен возвращать")
SPEC_IN_TEXT_MARKERS = ("spec.md", "## requirements", "shall")
SHORT_TASK_FILE_HINTS = ("интеграц", "миграц", "migration", "integration")
STEP_TIMEOUT_S = 300
CLARIFY_POOL = 3


def task_snapshot(mgr, task_id):
    """ONE read of everything the pre-criteria may use (design v8: unified
    snapshot, checked by snapshot-id, not by 'same time'). Returns a dict
    with a stable snapshot_id; the step and ALL criteria read from it."""
    t = mgr.task_storage.get_task(task_id) or {}
    md = t.get("metadata")
    if isinstance(md, str):
        try:
            md = json.loads(md)
        except Exception:
            md = {}
    md = md or {}
    ctx = md.get("context") or {}
    body = "{} {}".format(t.get("title") or "", t.get("description") or "")
    # "comments" carrier in this schema: operator notes inside metadata.
    extra = json.dumps({k: md.get(k) for k in
                        ("clarifications", "notes", "attachments", "spec")
                        if k in md}, ensure_ascii=False)
    return {
        "snapshot_id": uuid.uuid4().hex,
        "body": body,
        "body_lower": body.lower(),
        "extra_lower": (str(md) + " " + str(ctx)).lower(),
        "product_id": ctx.get("product_id") or md.get("product_id"),
        "requires_analysis": bool(ctx.get("requires_analysis")
                                  or md.get("requires_analysis")),
        "skip_flag": bool(ctx.get("skip_requirements")
                          or md.get("skip_requirements")),
        "is_rework": str(t.get("status") or "") in (
            "rework_in_progress", "needs_revision") or bool(md.get("rework")),
        "status": t.get("status"),
        "md": md,
    }


def _has_spec(snap):
    """Spec-in-context across ALL carriers (design v4): attachments, body,
    notes — a pre-computable signal, not the task type."""
    b = snap["body_lower"]
    e = snap["extra_lower"]
    if "spec.md" in b or "spec.md" in e:
        return True
    if "## requirements" in b and "shall" in b:
        return True
    return bool(snap["md"].get("spec_change") or snap["md"].get("openspec_spec"))


def _short_task_proxy(snap):
    """'Short task' by PRE-COMPUTABLE proxies only (design v3: the duration
    estimate does not exist before planning — cyclical dependency banned)."""
    b = snap["body_lower"]
    if len(b) > 400:
        return False
    if any(h in b for h in SHORT_TASK_FILE_HINTS):
        return False
    # one-sentence description mentioning at most one file-ish token
    if b.count(".") <= 1 and b.count("\n") <= 1:
        return True
    return False


def select_criteria(snap, route_kind="gated"):
    """(run: bool, reason: str) — ambiguity SIGNALS, not length (design v2)."""
    if snap["skip_flag"]:
        return False, "criteria_not_met"          # explicit operator skip
    if snap["is_rework"] or route_kind == "simple":
        return False, "criteria_not_met"
    if str(snap.get("status")) == "test-*" or "test-" in str(snap.get("snapshot_id")):
        return False, "criteria_not_met"
    if _has_spec(snap):
        return False, "criteria_not_met"          # spec already in context
    if _short_task_proxy(snap):
        return False, "criteria_not_met"
    b = snap["body_lower"]
    signals = []
    if any(m in b for m in AMBIGUITY_MARKERS):
        signals.append("markers")
    if any(h in b for h in EXTERNAL_INTEGRATION_HINTS):
        signals.append("integrations")
    if not any(a in b for a in ACCEPTANCE_HINTS):
        signals.append("no-acceptance-criteria")
    if snap["product_id"]:
        signals.append("product_id")
    if len(b) > 1500:
        signals.append("length")                  # extra cheap signal only
    if snap["requires_analysis"]:
        signals.append("operator_flag")
    if signals:
        return True, "+".join(signals)
    return False, "criteria_not_met"


def _call_service(ep, name, arguments):
    import requests
    r = requests.post(ep, json={"jsonrpc": "2.0", "id": f"req-{name}",
                                "method": "tools/call",
                                "params": {"name": name,
                                           "arguments": arguments}},
                      timeout=STEP_TIMEOUT_S)
    r.raise_for_status()
    out = r.json().get("result", {})
    if isinstance(out, dict) and isinstance(out.get("result"), dict):
        out = out["result"]
    return out


def run_step_a(mgr, task_id, route_kind="gated", manual=False):
    """Step A entry. Returns a small dict for the caller/tests; never raises
    into the pipeline (any failure becomes a distinguishable skip).
    manual=True (design v4 п.7): the step already runs by definition, so
    too_many_blockers is NOT written as a skip — questions go to the human
    via the clarify bridge + needs_human_untangle."""
    snap = task_snapshot(mgr, task_id)          # THE one snapshot read
    run, reason = select_criteria(snap, route_kind)
    if not run:
        mgr._merge_metadata(task_id, {"requirements_skipped": reason})
        mgr._log_activity(task_id, "requirements_skipped", agent="it-lead",
                          detail=f"reason={reason}")
        return {"skipped": reason}

    # --- service lookup with gate-style freshness (P7 pattern) ---
    try:
        services = mgr.mcp_registry_client.list_services(use_cache=False)
    except Exception as e:
        mgr._merge_metadata(task_id,
                            {"requirements_skipped": "service_unavailable"})
        mgr._log_activity(task_id, "requirements_skipped", agent="it-lead",
                          detail=f"service_unavailable: registry: {str(e)[:80]}")
        return {"skipped": "service_unavailable"}
    svc = next((s for s in services if isinstance(s, dict)
                and "requirement" in (s.get("name") or "").lower()
                and s.get("endpoint")), None)
    from .platform_health import is_fresh
    if not svc or not is_fresh(svc):
        why = "service_unavailable"
        mgr._merge_metadata(task_id, {"requirements_skipped": why})
        mgr._log_activity(task_id, "requirements_skipped", agent="it-lead",
                          detail=f"{why}: {'stale' if svc else 'not registered'}")
        return {"skipped": why}
    ep = svc["endpoint"].replace("0.0.0.0", "127.0.0.1")

    mgr._update_task_status(task_id, "requirements_collection",
                            "шаг A: разбор неоднозначностей до планирования",
                            force=True)
    try:
        body = snap["body"][:4000]
        an = _call_service(ep, "analyze_requirements",
                           {"stakeholder_inputs": body,
                            "business_context": f"product_id={snap['product_id']}"})
        ec = _call_service(ep, "identify_edge_cases",
                           {"functional_requirements": body,
                            "domain_context": str(snap["product_id"] or "")})
    except Exception as e:
        mgr._merge_metadata(task_id,
                            {"requirements_skipped": "service_unavailable"})
        mgr._log_activity(task_id, "requirements_skipped", agent="it-lead",
                          detail=f"service_unavailable: call: {str(e)[:120]}")
        _restore_status(mgr, task_id, snap)
        return {"skipped": "service_unavailable"}

    findings = _parse_findings(an, ec)
    blocking = [f for f in findings if f["blocking"]]
    reference = [f for f in findings if not f["blocking"]]

    # --- the pool rule (design v5/v8): >3 blockers => step A is NOT used ---
    if len(blocking) > CLARIFY_POOL:
        patch = {"needs_human_untangle": True}
        if not manual:
            patch["requirements_skipped"] = "too_many_blockers"
        mgr._merge_metadata(task_id, patch)
        items = [{"field": f["field"], "question": f["question"],
                  "why": "распутать до планирования (шаг A: >3 блокирующих)"}
                 for f in blocking[:CLARIFY_POOL]]
        # questions go to the human via the SAME clarify bridge; the rest are
        # summarized in the activity line — nothing is silently cut.
        mgr._log_activity(task_id, "requirements_too_many_blockers",
                          agent="it-lead",
                          detail=f"{len(blocking)} блокирующих — задача "
                                 f"распутывается человеком")
        mgr._create_clarifications(task_id, items, asked_by="requirements-engineer")
        _tag_sources(mgr, task_id, "requirements_step")
        _restore_status(mgr, task_id, snap)
        return {"skipped": "too_many_blockers", "blockers": len(blocking)}

    # --- normal bridge: blocking -> clarify (shared pool), reference -> MANIFEST ---
    existing_pending = len(mgr._pending_clarifications(task_id))
    room = CLARIFY_POOL - existing_pending
    asked = blocking[:max(0, room)]
    overflow = blocking[max(0, room):]
    if asked:
        mgr._create_clarifications(
            task_id, [{"field": f["field"], "question": f["question"],
                       "why": f["why"]} for f in asked],
            asked_by="requirements-engineer")
        _tag_sources(mgr, task_id, "requirements_step")
    if overflow:
        # pool was full with CODER questions: overflow goes to the human too,
        # it never silently stays in MANIFEST (design v4 third exit).
        patch = {"needs_human_untangle": True}
        if not manual:
            patch["requirements_skipped"] = "too_many_blockers"
        mgr._merge_metadata(task_id, patch)
        mgr._log_activity(task_id, "requirements_overflow_to_human",
                          agent="it-lead",
                          detail=f"{len(overflow)} блокирующих не влезли в пул "
                                 f"≤{CLARIFY_POOL} — уходят человеку")
    if reference:
        mgr._merge_metadata(task_id, {"requirements_reference": reference})
    _write_matrix(mgr, task_id, findings)
    mgr._merge_metadata(task_id, {"requirements_done": True,
                                  "requirements_snapshot": snap["snapshot_id"]})
    mgr._log_activity(task_id, "requirements_step_done", agent="it-lead",
                      detail=f"blocking={len(asked)}+overflow={len(overflow)}, "
                             f"reference={len(reference)}")
    _restore_status(mgr, task_id, snap)
    return {"ran": True, "blocking": len(asked), "overflow": len(overflow),
            "reference": len(reference)}


def _restore_status(mgr, task_id, snap):
    """requirements_collection is the step's own status; after the step the
    pipeline continues with whatever status flow it had."""
    if snap["status"] in ("received", "in_progress", "submitted"):
        mgr._update_task_status(task_id, snap["status"],
                                "шаг A завершён, планирование продолжается",
                                force=True)


def _parse_findings(an, ec):
    """Service JSON -> normalized findings. The real service answers
    {"structured_requirements": {"ambiguities": [{id, requirement_id,
    description, status: open, notes}], ...}}; open ambiguities are blocking
    (they are questions for the requestor BEFORE planning), edge cases are
    reference unless marked high/blocker severity."""
    def _unwrap(d):
        if isinstance(d, dict) and isinstance(d.get("structured_requirements"), dict):
            return d["structured_requirements"]
        return d
    an, ec = _unwrap(an), _unwrap(ec)
    out = []
    def _add(items, kind):
        for i, it in enumerate(items or []):
            if isinstance(it, str):
                it = {"question": it}
            if not isinstance(it, dict):
                continue
            q = str(it.get("question") or it.get("description")
                    or it.get("ambiguity") or it.get("edge_case") or "")[:600]
            if not q:
                continue
            out.append({
                "field": str(it.get("field") or it.get("id")
                             or it.get("requirement_id") or f"{kind}-{i}")[:60],
                "question": q,
                "why": str(it.get("why") or it.get("notes") or it.get("impact")
                           or kind)[:300],
                "blocking": bool(it.get("blocking")
                                 or it.get("blocks")
                                 or (kind == "ambiguity"
                                     and it.get("status") in (None, "open"))
                                 or (it.get("severity")
                                     in ("high", "blocker"))),
            })
    if isinstance(an, dict):
        _add(an.get("ambiguities") or an.get("findings") or an.get("questions"),
             "ambiguity")
    if isinstance(ec, dict):
        _add(ec.get("edge_cases") or ec.get("findings"), "edge")
    return out


def _tag_sources(mgr, task_id, source):
    """Mark the newest untagged pending clarifications with their source
    (design: one pool, sources visible in the PR body)."""
    _, md = mgr._md_of(task_id)
    cl = md.get("clarifications") or []
    changed = False
    for c in reversed(cl):
        if c.get("status") == "pending" and "source" not in c:
            c["source"] = source
            changed = True
    if changed:
        mgr._merge_metadata(task_id, {"clarifications": cl})


def _write_matrix(mgr, task_id, findings):
    """traceability_matrix rows: requirement -> task artifact. Design v8:
    table + PR body is the minimal working contour (no UI screen)."""
    try:
        with mgr.task_storage.connection.cursor() as cur:
            for f in findings:
                cur.execute(
                    "INSERT INTO traceability_matrix "
                    "(requirement_id, artifact_type, artifact_id, relationship) "
                    "VALUES (%s, 'task', %s, 'analyzed')",
                    (f["field"][:255], task_id))
            mgr.task_storage.connection.commit()
    except Exception as e:
        mgr._log_activity(task_id, "traceability_write_failed",
                          agent="it-lead", detail=str(e)[:120])
