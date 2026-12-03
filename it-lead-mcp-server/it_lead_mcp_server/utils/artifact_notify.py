"""notify_done bell page for a published binary artifact.

The requestor bell rides the pending-notification mechanism of clarifications
(metadata.clarifications -> get_pending_clarifications -> /api/clarifications/
pending). A clarification PAGES FOR AN ANSWER; a finished APK must page too -
«я не должен знать, где лежит: конвейер сам должен позвать» - but WITHOUT
requiring anything back, so the entry lives next to clarifications in
metadata.notifications with type=notify_done and requires_answer=False, and
is served by the same bell endpoint.

The link is ABSOLUTE (artifact_publish.public_base_url, env-driven): a
relative /artifacts/... href only works behind the web-ui proxy, so it cannot
be sent to a phone. Idempotent by task_id+sha256: retries and re-finalization
of the same bytes never page twice. Tasks without an artifact never get one.
"""
import time

NOTIFY_TYPE = "notify_done"

_SIZE_UNITS = ("Б", "КБ", "МБ", "ГБ", "ТБ")


def human_size(n) -> str:
    """'18374653' -> '17,5 МБ' (ru decimal comma, same look as the UI)."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    if n < 0:
        return ""
    v, u = float(n), 0
    while v >= 1024 and u < len(_SIZE_UNITS) - 1:
        v /= 1024
        u += 1
    main = str(int(v)) if u == 0 else f"{v:.1f}".rstrip("0").rstrip(".")
    return f"{main.replace('.', ',')} {_SIZE_UNITS[u]}"


def build_artifact_notification(task_id, artifact, existing=None):
    """Artifact metadata patch (publish_artifact_file output + subtype) ->
    a notify_done entry for metadata.notifications, or None when there is
    nothing to announce: no artifact/sha (task without a binary) or this very
    file was already announced (idempotent by task_id+sha256 - the task_id
    half is implicit: notifications live inside the task's own metadata)."""
    if not isinstance(artifact, dict) or not artifact.get("artifact_sha256"):
        return None
    sha = str(artifact["artifact_sha256"])
    note_id = f"{NOTIFY_TYPE}-{sha[:16]}"
    for e in existing or []:
        if isinstance(e, dict) and (e.get("id") == note_id
                                    or e.get("sha256") == sha):
            return None
    from .artifact_publish import absolute_artifact_url
    name = str(artifact.get("artifact_filename") or "артефакт")
    size = human_size(artifact.get("artifact_size"))
    subtype = str(artifact.get("artifact_subtype") or "android-apk")
    label = "APK готов" if subtype == "android-apk" else "Файл готов"
    zip_url = absolute_artifact_url(artifact.get("artifact_zip_url")
                                    or artifact.get("artifact_url"))
    return {
        "id": note_id,
        "type": NOTIFY_TYPE,
        "requires_answer": False,
        "text": f"{label}: {name}" + (f" ({size})" if size else ""),
        "url": zip_url,
        "file_url": absolute_artifact_url(artifact.get("artifact_url")),
        "filename": name,
        "size": artifact.get("artifact_size"),
        "sha256": sha,
        "task_id": task_id,
        "created_at": time.time(),
    }
