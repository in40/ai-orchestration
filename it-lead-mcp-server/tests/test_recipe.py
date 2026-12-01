"""Tests for build_environment.recipe (gradle component parsing/validation)."""

from __future__ import annotations

import json

import pytest

from build_environment.recipe import RecipeError, load_recipe

from .conftest import GRADLE_SHA256, GRADLE_VERSION, write_recipe


def test_load_recipe_includes_gradle(recipe_path, toolchain_dir):
    recipe = load_recipe(recipe_path)
    assert "gradle" in recipe.components
    gradle = recipe.gradle()
    assert gradle.version == GRADLE_VERSION
    assert gradle.sha256 == GRADLE_SHA256
    assert gradle.install_dir == toolchain_dir / "gradle" / GRADLE_VERSION
    assert gradle.url == (
        f"https://services.gradle.org/distributions/gradle-{GRADLE_VERSION}-bin.zip"
    )
    assert "android-sdk" in recipe.components
    assert recipe.components["android-sdk"].install_dir == toolchain_dir / "android-sdk"


def test_load_recipe_includes_gradle_from_default_file(toolchain_dir):
    # The shipped build-environment.json must parse with the env-resolved dir.
    recipe = load_recipe()
    assert recipe.gradle().version == GRADLE_VERSION
    assert recipe.toolchain_dir == toolchain_dir


def test_load_recipe_requires_gradle_sha256(tmp_path, toolchain_dir):
    bad = write_recipe(tmp_path / "no-sha.json", include_sha=False)
    with pytest.raises(RecipeError, match="sha256"):
        load_recipe(bad)

    bad2 = tmp_path / "bad-sha.json"
    bad2.write_text(
        json.dumps(
            {
                "toolchain_dir": "${MCP_TOOLCHAIN_DIR}",
                "components": {"gradle": {"version": "8.7", "sha256": "not-hex"}},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RecipeError, match="sha256"):
        load_recipe(bad2)


def test_load_recipe_rejects_old_gradle(tmp_path, toolchain_dir):
    bad = tmp_path / "old.json"
    bad.write_text(
        json.dumps(
            {
                "toolchain_dir": "${MCP_TOOLCHAIN_DIR}",
                "components": {"gradle": {"version": "7.6", "sha256": GRADLE_SHA256}},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RecipeError, match="version"):
        load_recipe(bad)


def test_load_recipe_expands_toolchain_dir(recipe_path, toolchain_dir, tmp_path, monkeypatch):
    # ${MCP_TOOLCHAIN_DIR} placeholder resolves from the environment...
    recipe = load_recipe(recipe_path)
    assert recipe.toolchain_dir == toolchain_dir

    # ...changing the env var changes the resolved root (no hardcoded paths).
    other = tmp_path / "other-toolchain"
    monkeypatch.setenv("MCP_TOOLCHAIN_DIR", str(other))
    recipe2 = load_recipe(recipe_path)
    assert recipe2.toolchain_dir == other
    assert recipe2.gradle().install_dir == other / "gradle" / GRADLE_VERSION

    # explicit argument wins over the environment
    explicit = tmp_path / "explicit"
    recipe3 = load_recipe(recipe_path, toolchain_dir=explicit)
    assert recipe3.toolchain_dir == explicit
