"""Binary artifact publishing tests - no DB, no network.

Covers: fixture publication (url+sha256+size agree), no deploy-stage calls
for artifact_kind=binary, artifact cleanup when the task is deleted.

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
from it_lead_mcp_server.utils import task_lifecycle as tl  # noqa: E402
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402

APK_BYTES = b"PK\x03\x04fake-apk-payload" * 1024


def _mgr():
    """Fixture manager (same style as test_prereq.py) with deploy-stage
    tripwires: any web-gate call during the binary path fails the test."""
    m = T.__new__(T)
    m.task_storage = None
    m._activity = []
    m._status = []
    m._merged = []
    m._calls = []
    m._log_activity = lambda tid, ev, agent=None, detail=None: m._activity.append((ev, detail))
    m._update_task_status = lambda tid, st, reason="": m._status.append((st, reason))
    m._merge_metadata = lambda tid, patch: m._merged.append(patch)
    m._finalize_selffix = lambda tid: False
    m._sync_product_mirror = lambda tid, md: None
    m._generate_docs = lambda tid: None
    for name in ("_deploy_multifile", "_deployment_healthy", "_capture_screenshot",
                 "_visual_gate", "_run_client_acceptance"):
        def trip(*a, _n=name, **k):
            m._calls.append(_n)
            raise AssertionError(f"{_n} must not be called for binary artifacts")
        setattr(m, name, trip)
    return m


# ---------------------------------------------------------------- publishing

def test_publish_fixture_url_sha_size_agree(tmp_path, monkeypatch):
    root = tmp_path / "artifacts"
    monkeypatch.setenv("ARTIFACTS_DIR", str(root))
    src_dir = tmp_path / "build"
    src_dir.mkdir()
    src = src_dir / "app-release.apk"
    src.write_bytes(APK_BYTES)

    patch = ap.publish_artifact_file("task-100", src)

    dest = root / "task-100" / "app-release.apk"
    assert dest.is_file() and dest.read_bytes() == APK_BYTES
    assert patch["artifact_url"] == "/artifacts/task-100/app-release.apk"
    assert patch["artifact_sha256"] == hashlib.sha256(APK_BYTES).hexdigest()
    assert patch["artifact_size"] == len(APK_BYTES)
    assert patch["artifact_filename"] == "app-release.apk"


def test_publish_rejects_unsafe_ids_and_names(tmp_path):
    with pytest.raises(ValueError):
        ap.task_artifacts_dir("../escape")
    with pytest.raises(ValueError):
        ap.publish_artifact_file("ok-task", tmp_path / ".hidden")


# --------------------------------------------------------- phone-friendly zip
# MIUI silently blocks direct .apk downloads, so every published file gets a
# single-file .zip sibling; old tasks without one keep working unchanged.

def test_publish_creates_zip_next_to_binary(tmp_path, monkeypatch):
    root = tmp_path / "artifacts"
    monkeypatch.setenv("ARTIFACTS_DIR", str(root))
    src = tmp_path / "app-release.apk"
    src.write_bytes(APK_BYTES)

    patch = ap.publish_artifact_file("task-zip", src)

    assert (root / "task-zip" / "app-release.apk").is_file()
    assert (root / "task-zip" / "app-release.apk.zip").is_file()
    assert patch["artifact_zip_url"] == "/artifacts/task-zip/app-release.apk.zip"


def test_zip_content_is_byte_identical(tmp_path, monkeypatch):
    import zipfile
    root = tmp_path / "artifacts"
    monkeypatch.setenv("ARTIFACTS_DIR", str(root))
    src = tmp_path / "app-release.apk"
    src.write_bytes(APK_BYTES)

    ap.publish_artifact_file("task-zip", src)

    with zipfile.ZipFile(root / "task-zip" / "app-release.apk.zip") as zf:
        assert zf.namelist() == ["app-release.apk"]
        assert zf.read("app-release.apk") == APK_BYTES


def test_metadata_zip_sha256_matches_file(tmp_path, monkeypatch):
    root = tmp_path / "artifacts"
    monkeypatch.setenv("ARTIFACTS_DIR", str(root))
    src = tmp_path / "app-release.apk"
    src.write_bytes(APK_BYTES)

    patch = ap.publish_artifact_file("task-zip", src)
    zp = root / "task-zip" / "app-release.apk.zip"

    assert patch["artifact_zip_sha256"] == hashlib.sha256(zp.read_bytes()).hexdigest()
    # republishing the same bytes yields a byte-identical zip (stable metadata)
    assert ap.publish_artifact_file("task-zip", src) == patch


def test_find_binary_file_picks_largest_by_subtype(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "small.apk").write_bytes(b"x" * 10)
    (tmp_path / "app" / "big.apk").write_bytes(b"x" * 100)
    (tmp_path / "notes.txt").write_bytes(b"y" * 1000)
    assert ap.find_binary_file([str(tmp_path)], "android-apk").name == "big.apk"
    assert ap.find_binary_file([str(tmp_path)], "cli") is None
    (tmp_path / "tool.bin").write_bytes(b"z" * 5)
    assert ap.find_binary_file([str(tmp_path)], "cli").name == "tool.bin"
    # unknown subtype: union of all patterns
    assert ap.find_binary_file([str(tmp_path)], None) is not None


# ------------------------------------------------- artifact_kind resolution

def test_resolve_artifact_kind_flag_wins():
    m = _mgr()
    assert m._resolve_artifact_kind(
        "нужен apk для андроида",
        {"artifact_kind": "web-service"}) == ("web-service", None, "flag")
    assert m._resolve_artifact_kind(
        "что-то", {"artifact_kind": "binary", "artifact_subtype": "android-apk"}
    ) == ("binary", "android-apk", "flag")


def test_resolve_artifact_kind_keywords_and_default():
    m = _mgr()
    # keywords are a suggestion only: mentioning 'apk' in prose must NOT flip
    # a task to binary (two platform tasks died at finalization this way)
    assert m._resolve_artifact_kind("Собери apk для андроида", {}) == \
        ("web-service", "android-apk", "suggested")
    assert m._resolve_artifact_kind("нужна консольная утилита", {}) == \
        ("web-service", "cli", "suggested")
    assert m._resolve_artifact_kind("сделай лендинг", {}) == \
        ("web-service", None, "default")


# ------------------------------------------------------- binary pipeline

def test_binary_skips_deploy_stages_and_publishes(tmp_path, monkeypatch):
    root = tmp_path / "artifacts"
    monkeypatch.setenv("ARTIFACTS_DIR", str(root))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    ws = tmp_path / "oc-builds" / "task-9" / "out"
    ws.mkdir(parents=True)
    (ws / "app-release.apk").write_bytes(APK_BYTES)

    m = _mgr()
    handled = m._finalize_binary_artifact(
        "task-9", {"artifact_kind": "binary", "artifact_subtype": "android-apk"})

    assert handled is True
    assert m._calls == []  # no deploy/healthcheck/screenshot/visual/acceptance
    events = [ev for ev, _ in m._activity]
    assert "web_gates_skipped" in events
    assert "artifact_published" in events
    assert "deploy_done" not in events
    pub = m._merged[-1]
    assert pub["artifact_url"] == "/artifacts/task-9/app-release.apk"
    assert pub["artifact_sha256"] == hashlib.sha256(APK_BYTES).hexdigest()
    assert pub["artifact_size"] == len(APK_BYTES)
    assert (root / "task-9" / "app-release.apk").read_bytes() == APK_BYTES
    assert m._status and m._status[-1][0] == "done"


def test_binary_without_file_needs_revision(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    (tmp_path / "oc-builds" / "task-empty").mkdir(parents=True)

    m = _mgr()
    assert m._finalize_binary_artifact("task-empty", {"artifact_kind": "binary"}) is True
    assert [s for s, _ in m._status] == ["needs_revision"]
    assert "artifact_published" not in [ev for ev, _ in m._activity]


def test_web_service_path_untouched():
    m = _mgr()
    assert m._finalize_binary_artifact("task-w", {"artifact_kind": "web-service"}) is False
    assert m._activity == [] and m._status == []


# ------------------------------------------------------------- cleanup

def test_delete_task_purges_artifacts(tmp_path, monkeypatch):
    root = tmp_path / "artifacts"
    monkeypatch.setenv("ARTIFACTS_DIR", str(root))
    task = "task-purge-artifacts-1"
    d = root / task
    d.mkdir(parents=True)
    (d / "app-release.apk").write_bytes(APK_BYTES)

    report = tl._purge_disk(task)

    assert not d.exists()
    assert report[str(root / task)] == "removed"
