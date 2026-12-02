"""Tests for artifact_publish: every published binary gets a sibling .zip
(MIUI blocks direct .apk downloads), byte-identical inside, and the task
metadata carries artifact_zip_url / artifact_zip_sha256.

No network; ARTIFACTS_DIR is monkeypatched into tmp - nothing is written
outside pytest's tmp dirs.
"""
import hashlib
import os
import zipfile

import pytest

from it_lead_mcp_server.utils import artifact_publish as ap

TASK = "task-zip-test"
PAYLOAD = (bytes(range(256)) * 64) + b"\x00\xffAPK-ish\xfe"


@pytest.fixture()
def art_dir(tmp_path, monkeypatch):
    d = tmp_path / "artifacts"
    d.mkdir()
    monkeypatch.setenv("ARTIFACTS_DIR", str(d))
    return d


def _publish(tmp_path, name="app-debug.apk"):
    src = tmp_path / "build"
    src.mkdir(exist_ok=True)
    p = src / name
    p.write_bytes(PAYLOAD)
    return ap.publish_binary(TASK, str(p))


def test_publish_creates_zip_next_to_binary(art_dir, tmp_path):
    meta = _publish(tmp_path)
    task_dir = art_dir / TASK
    assert (task_dir / "app-debug.apk").is_file()
    assert (task_dir / "app-debug.apk.zip").is_file()
    assert meta["artifact_zip_url"] == f"/artifacts/{TASK}/app-debug.apk.zip"


def test_zip_content_is_byte_identical(art_dir, tmp_path):
    _publish(tmp_path)
    zp = art_dir / TASK / "app-debug.apk.zip"
    with zipfile.ZipFile(zp) as zf:
        assert zf.namelist() == ["app-debug.apk"]
        assert zf.read("app-debug.apk") == PAYLOAD


def test_metadata_has_zip_url_and_sha256(art_dir, tmp_path):
    meta = _publish(tmp_path)
    zp = art_dir / TASK / "app-debug.apk.zip"
    assert meta["artifact_url"] == f"/artifacts/{TASK}/app-debug.apk"
    assert meta["artifact_sha256"] == hashlib.sha256(PAYLOAD).hexdigest()
    assert meta["artifact_zip_sha256"] == hashlib.sha256(zp.read_bytes()).hexdigest()
    assert meta["artifact_size"] == len(PAYLOAD)


def test_publish_is_idempotent(art_dir, tmp_path):
    meta1 = _publish(tmp_path)
    meta2 = _publish(tmp_path)
    assert meta1 == meta2


def test_missing_artifacts_dir_raises(monkeypatch):
    monkeypatch.delenv("ARTIFACTS_DIR", raising=False)
    with pytest.raises(RuntimeError):
        ap.publish_binary(TASK, "app-debug.apk")


def test_bad_task_id_rejected(art_dir, tmp_path):
    src = tmp_path / "app.apk"
    src.write_bytes(PAYLOAD)
    with pytest.raises(ValueError):
        ap.publish_binary("../escape", str(src))
