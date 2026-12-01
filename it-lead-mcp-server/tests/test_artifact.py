"""Artifact validation + deterministic APK build/sign tests."""

import zipfile

from build_environment.android_project import (
    APK_NAME,
    SIGNING_KEYSTORE_NAME,
    build_hello_apk,
    create_fake_apk,
    sign_apk,
)
from build_environment.artifact import sha256_file, validate_binary_artifact


def test_build_hello_apk_is_valid_signed_apk(hello_project, output_dir):
    apk = build_hello_apk(hello_project, output_dir)
    assert apk.name == APK_NAME
    assert (output_dir / SIGNING_KEYSTORE_NAME).is_file()
    result = validate_binary_artifact(apk)
    assert result.passed is True
    assert result.reason == "PASS"
    with zipfile.ZipFile(apk) as archive:
        names = set(archive.namelist())
    assert "AndroidManifest.xml" in names
    assert "META-INF/MANIFEST.MF" in names
    assert "META-INF/HELLOWLD.SF" in names
    assert "META-INF/HELLOWLD.RSA" in names


def test_build_is_deterministic_same_sha256(hello_project, tmp_path):
    first = build_hello_apk(hello_project, tmp_path / "a")
    second = build_hello_apk(hello_project, tmp_path / "b")
    assert sha256_file(first) == sha256_file(second)


def test_validate_matches_server_sha256(hello_project, output_dir):
    apk = build_hello_apk(hello_project, output_dir)
    digest = sha256_file(apk)
    assert validate_binary_artifact(apk, expected_sha256=digest).passed is True


def test_validate_fails_on_sha256_mismatch(hello_project, output_dir):
    apk = build_hello_apk(hello_project, output_dir)
    result = validate_binary_artifact(apk, expected_sha256="0" * 64)
    assert result.passed is False
    assert "mismatch" in result.reason


def test_validate_fails_on_missing_file(tmp_path):
    result = validate_binary_artifact(tmp_path / "ghost.apk")
    assert result.passed is False
    assert "not found" in result.reason


def test_validate_fails_on_non_zip(tmp_path):
    junk = tmp_path / "junk.apk"
    junk.write_bytes(b"not a zip at all")
    result = validate_binary_artifact(junk)
    assert result.passed is False
    assert "zip" in result.reason


def test_validate_fails_without_manifest(tmp_path):
    plain = tmp_path / "plain.apk"
    with zipfile.ZipFile(plain, "w") as archive:
        archive.writestr("classes.dex", b"dex\n035\x00")
    result = validate_binary_artifact(plain)
    assert result.passed is False
    assert "AndroidManifest.xml" in result.reason


def test_create_fake_apk_without_project_still_valid(output_dir):
    apk = create_fake_apk(output_dir)
    assert validate_binary_artifact(apk).passed is True
