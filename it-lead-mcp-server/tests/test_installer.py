"""Tests for build_environment.installer — no network: downloads are mocked."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from build_environment import installer
from build_environment.installer import (
    InstallerError,
    install_build_environment,
    install_gradle,
    sha256_file,
    verify_sha256,
)
from build_environment.recipe import load_recipe

from .conftest import GRADLE_VERSION


def _fake_download_factory(payload: bytes, calls: list):
    def fake_download(url, dest, **kwargs):
        calls.append(url)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
        return dest

    return fake_download


def test_install_gradle_downloads_and_verifies_sha256(
    recipe_path, toolchain_dir, fake_gradle_zip_bytes, monkeypatch
):
    expected_sha = hashlib.sha256(fake_gradle_zip_bytes).hexdigest()
    recipe = load_recipe(recipe_path)
    recipe.gradle().sha256 = expected_sha

    calls: list[str] = []
    monkeypatch.setattr(installer, "download_file", _fake_download_factory(fake_gradle_zip_bytes, calls))

    out = install_gradle(recipe)

    assert out == toolchain_dir / "gradle" / GRADLE_VERSION
    assert calls == [recipe.gradle().url]
    assert (out / "bin" / "gradle").is_file()
    assert (out / "lib" / "gradle-launcher.jar").is_file()
    assert (out / installer.GRADLE_MARKER).is_file()
    # sha256 helpers behave as documented
    assert verify_sha256(out / "bin" / "gradle", sha256_file(out / "bin" / "gradle"))


def test_install_gradle_idempotent(recipe_path, toolchain_dir, fake_gradle_zip_bytes, monkeypatch):
    recipe = load_recipe(recipe_path)
    recipe.gradle().sha256 = hashlib.sha256(fake_gradle_zip_bytes).hexdigest()
    calls: list[str] = []
    monkeypatch.setattr(installer, "download_file", _fake_download_factory(fake_gradle_zip_bytes, calls))

    first = install_gradle(recipe)
    assert len(calls) == 1

    def no_download(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("download must not happen on reinstall")

    monkeypatch.setattr(installer, "download_file", no_download)
    second = install_gradle(recipe)
    assert second == first
    assert (second / installer.GRADLE_MARKER).is_file()


def test_install_gradle_rejects_bad_sha256(recipe_path, toolchain_dir, fake_gradle_zip_bytes, monkeypatch):
    recipe = load_recipe(recipe_path)
    recipe.gradle().sha256 = hashlib.sha256(fake_gradle_zip_bytes).hexdigest()
    # The "server" returns different bytes than the pinned digest promises.
    monkeypatch.setattr(installer, "download_file", _fake_download_factory(b"trojan-payload", []))

    with pytest.raises(InstallerError, match="sha256 mismatch"):
        install_gradle(recipe)

    install_dir = toolchain_dir / "gradle" / GRADLE_VERSION
    assert not (install_dir / "bin" / "gradle").exists()
    assert not (install_dir / installer.GRADLE_MARKER).exists()


def test_install_build_environment_installs_gradle(
    recipe_path, toolchain_dir, fake_gradle_zip_bytes, monkeypatch
):
    expected_sha = hashlib.sha256(fake_gradle_zip_bytes).hexdigest()
    real_load = load_recipe

    def patched_load(path=None, **kwargs):
        recipe = real_load(path, **kwargs)
        recipe.gradle().sha256 = expected_sha
        return recipe

    calls: list[str] = []
    monkeypatch.setattr(installer, "download_file", _fake_download_factory(fake_gradle_zip_bytes, calls))
    monkeypatch.setattr(installer, "load_recipe", patched_load)

    results = install_build_environment(recipe_path)

    gradle_dir = Path(results["gradle"])
    assert gradle_dir == toolchain_dir / "gradle" / GRADLE_VERSION
    assert (gradle_dir / "bin" / "gradle").is_file()
    assert (gradle_dir / installer.GRADLE_MARKER).is_file()
    # documented layout (DEPLOY.md): gradle-home cache dir exists after install
    assert (toolchain_dir / "gradle-home").is_dir()
    assert calls == [
        f"https://services.gradle.org/distributions/gradle-{GRADLE_VERSION}-bin.zip"
    ]
    # android-sdk is operator-provisioned: reported, not downloaded.
    assert results["android-sdk"].startswith("missing")

    (toolchain_dir / "android-sdk").mkdir()
    results2 = install_build_environment(recipe_path)
    assert results2["android-sdk"].startswith("present")
