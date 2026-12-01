"""Installer tests: idempotency, marker, explicit licenses. No real downloads."""

import json

import pytest

from build_environment.exceptions import RecipeError
from build_environment.installer import (
    INSTALL_MARKER,
    accept_licenses,
    install_android_sdk,
    install_recipe,
    is_installed,
    write_install_marker,
)


def test_install_creates_layout_and_marker(recipe, toolchain_dir, mock_subprocess):
    marker = install_recipe(recipe)
    assert marker == toolchain_dir / INSTALL_MARKER
    assert marker.is_file()
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert data["name"] == recipe.name
    assert data["components"] == sorted(recipe.components)
    sdk = toolchain_dir / "android-sdk"
    assert (sdk / "platforms" / "android-34").is_dir()
    assert (sdk / "build-tools" / "34.0.0").is_dir()
    assert (sdk / "platform-tools").is_dir()
    assert (sdk / "licenses" / "android-sdk-license").is_file()
    assert mock_subprocess  # sdkmanager invocations were recorded, not executed


def test_install_is_idempotent_repeat_is_noop(recipe, toolchain_dir, mock_subprocess):
    install_recipe(recipe)
    first_call_count = len(mock_subprocess)
    assert first_call_count > 0
    install_recipe(recipe)  # repeat run = no-op
    assert len(mock_subprocess) == first_call_count
    assert is_installed(recipe)


def test_is_installed_false_before_install(recipe):
    assert is_installed(recipe) is False


def test_marker_mismatch_forces_reinstall(recipe, toolchain_dir, mock_subprocess):
    install_recipe(recipe)
    marker = toolchain_dir / INSTALL_MARKER
    stale = json.loads(marker.read_text(encoding="utf-8"))
    stale["components"] = ["android-sdk"]
    marker.write_text(json.dumps(stale), encoding="utf-8")
    assert is_installed(recipe) is False
    calls_before = len(mock_subprocess)
    install_recipe(recipe)
    assert len(mock_subprocess) > calls_before


def test_install_requires_explicit_license_acceptance(recipe, recipe_path, toolchain_dir, mock_subprocess):
    from build_environment.recipe import load_recipe

    data = json.loads(recipe_path.read_text(encoding="utf-8"))
    data["licenses_accepted"] = False
    recipe_path.write_text(json.dumps(data), encoding="utf-8")
    unaccepted = load_recipe(recipe_path)
    with pytest.raises(RecipeError) as excinfo:
        install_recipe(unaccepted)
    assert "license" in str(excinfo.value).lower()
    assert mock_subprocess == []


def test_accept_licenses_writes_files(recipe, toolchain_dir):
    lic_dir = accept_licenses(recipe)
    assert (lic_dir / "android-sdk-license").is_file()


def test_install_android_sdk_uses_env_versions(recipe, toolchain_dir, mock_subprocess, monkeypatch):
    monkeypatch.setenv("ANDROID_BUILD_TOOLS", "35.0.0")
    install_android_sdk(recipe)
    assert (toolchain_dir / "android-sdk" / "build-tools" / "35.0.0").is_dir()


def test_write_install_marker_roundtrip(recipe, toolchain_dir):
    marker = write_install_marker(recipe)
    assert marker.is_file()
    assert is_installed(recipe)
