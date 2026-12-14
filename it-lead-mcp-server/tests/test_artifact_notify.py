"""notify_done bell page for published artifacts - no DB, no network.

Covers: absolute url assembly from env (ARTIFACT_PUBLIC_BASE_URL wins, else
DEPLOYMENT_HOST:DEPLOY_EDGE_PORT from product_deploy), the notification
generator (artifact -> notify with absolute zip link, «APK готов» text),
idempotency by task_id+sha256 (retries never page twice), and the finalization
hook (after a binary task the metadata patch carries the bell entry).

Run: python -m pytest it-lead-mcp-server/tests -q
"""
import hashlib
import os
import sys
import tempfile

import pytest


@pytest.fixture(autouse=True)
def _artifact_head_ok(monkeypatch):
    """P8 probe: tests have no nginx on the artifact URL — answer 200."""
    import requests
    monkeypatch.setattr(requests, "head",
                        lambda *a, **k: type("R", (), {"status_code": 200})())

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from it_lead_mcp_server.utils import artifact_publish as ap  # noqa: E402
from it_lead_mcp_server.utils import artifact_notify as an  # noqa: E402
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402

APK_BYTES = b"PK\x03\x04fake-apk-payload" * 1024


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for var in ("ARTIFACT_PUBLIC_BASE_URL", "DEPLOYMENT_HOST", "DEPLOY_EDGE_PORT"):
        monkeypatch.delenv(var, raising=False)


# ------------------------------------------------- absolute url from env

def test_public_base_url_explicit_env_wins(monkeypatch):
    monkeypatch.setenv("ARTIFACT_PUBLIC_BASE_URL", "https://files.example.test/")
    assert ap.public_base_url() == "https://files.example.test"


def test_public_base_url_falls_back_to_edge_vars(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_HOST", "10.0.0.7")
    monkeypatch.setenv("DEPLOY_EDGE_PORT", "3080")
    assert ap.public_base_url() == "http://10.0.0.7:3080"


def test_public_base_url_defaults_no_hardcode_at_callsite():
    # defaults come from product_deploy (DEPLOYMENT_HOST/DEPLOY_EDGE_PORT),
    # not from a literal in the notification code
    assert ap.public_base_url() == "http://127.0.0.1:3080"


def test_absolute_artifact_url_joins_and_passes_through():
    assert ap.absolute_artifact_url("/artifacts/t1/app.apk.zip") == \
        "http://127.0.0.1:3080/artifacts/t1/app.apk.zip"
    assert ap.absolute_artifact_url("https://other.host/x.zip") == "https://other.host/x.zip"
    assert ap.absolute_artifact_url("") == ""
    assert ap.absolute_artifact_url(None) == ""


# ------------------------------------------------------ notification generator

def _pub(task_id="task-77", name="app-release.apk"):
    return {
        "artifact_filename": name,
        "artifact_url": f"/artifacts/{task_id}/{name}",
        "artifact_sha256": hashlib.sha256(APK_BYTES).hexdigest(),
        "artifact_size": len(APK_BYTES),
        "artifact_zip_url": f"/artifacts/{task_id}/{name}.zip",
        "artifact_zip_sha256": "z" * 64,
        "artifact_subtype": "android-apk",
    }


def test_build_notification_absolute_zip_link():
    note = an.build_artifact_notification("task-77", _pub())
    assert note["type"] == "notify_done"
    assert note["requires_answer"] is False
    assert note["url"] == "http://127.0.0.1:3080/artifacts/task-77/app-release.apk.zip"
    assert note["file_url"] == "http://127.0.0.1:3080/artifacts/task-77/app-release.apk"
    assert note["text"].startswith("APK готов: app-release.apk (")
    assert note["text"].endswith(")")
    assert note["sha256"] == _pub()["artifact_sha256"]
    assert note["task_id"] == "task-77"


def test_build_notification_non_apk_subtype_label():
    art = _pub(name="tool.bin")
    art["artifact_subtype"] = "cli"
    note = an.build_artifact_notification("task-77", art)
    assert note["text"].startswith("Файл готов: tool.bin")


def test_build_notification_idempotent_by_sha():
    art = _pub()
    first = an.build_artifact_notification("task-77", art)
    # republish/retry of the SAME bytes: no second page
    assert an.build_artifact_notification("task-77", art, existing=[first]) is None
    # a NEW build (different sha) pages again
    art2 = dict(art, artifact_sha256="a" * 64)
    assert an.build_artifact_notification("task-77", art2, existing=[first]) is not None


def test_build_notification_no_artifact_no_page():
    assert an.build_artifact_notification("task-77", None) is None
    assert an.build_artifact_notification("task-77", {}) is None
    assert an.build_artifact_notification("task-77", {"artifact_filename": "x"}) is None


def test_human_size_ru_format():
    assert an.human_size(18374653) == "17,5 МБ"
    assert an.human_size(512) == "512 Б"
    assert an.human_size(2048) == "2 КБ"
    assert an.human_size(None) == ""


# --------------------------------------------------------- finalization hook

def _mgr():
    """Fixture manager (same style as test_artifact_publish.py)."""
    m = T.__new__(T)
    m.task_storage = None
    m._activity = []
    m._merged = []
    m._log_activity = lambda tid, ev, agent=None, detail=None: m._activity.append((ev, detail))
    m._update_task_status = lambda tid, st, reason="": None
    m._merge_metadata = lambda tid, patch: m._merged.append(patch)
    m._finalize_selffix = lambda tid: False
    m._sync_product_mirror = lambda tid, md: None
    m._generate_docs = lambda tid: None
    return m


def test_finalize_merges_bell_page_with_absolute_link(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    ws = tmp_path / "oc-builds" / "task-90" / "out"
    ws.mkdir(parents=True)
    (ws / "app-release.apk").write_bytes(APK_BYTES)

    m = _mgr()
    assert m._finalize_binary_artifact(
        "task-90", {"artifact_kind": "binary", "artifact_subtype": "android-apk"}) is True

    events = [ev for ev, _ in m._activity]
    assert "artifact_notified" in events
    patch = m._merged[-1]
    notes = patch["notifications"]
    assert len(notes) == 1
    assert notes[0]["url"] == "http://127.0.0.1:3080/artifacts/task-90/app-release.apk.zip"
    assert notes[0]["text"].startswith("APK готов: app-release.apk")


def test_finalize_republish_does_not_page_twice(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    ws = tmp_path / "oc-builds" / "task-91" / "out"
    ws.mkdir(parents=True)
    (ws / "app-release.apk").write_bytes(APK_BYTES)

    m = _mgr()
    md = {"artifact_kind": "binary", "artifact_subtype": "android-apk"}
    m._finalize_binary_artifact("task-91", md)
    first = m._merged[-1]["notifications"][0]
    # retry: the task metadata already carries the page for this sha256
    m._md_of = lambda tid: ({}, {"notifications": [first]})
    assert m._artifact_notification_patch("task-91", first_pub(md), md) == {}
    assert [ev for ev, _ in m._activity].count("artifact_notified") == 1


def first_pub(md):
    return {
        "artifact_filename": "app-release.apk",
        "artifact_url": "/artifacts/task-91/app-release.apk",
        "artifact_sha256": hashlib.sha256(APK_BYTES).hexdigest(),
        "artifact_size": len(APK_BYTES),
        "artifact_zip_url": "/artifacts/task-91/app-release.apk.zip",
        "artifact_zip_sha256": "z" * 64,
    }
