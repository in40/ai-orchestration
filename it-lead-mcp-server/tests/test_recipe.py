"""Recipe parsing and validation tests (no network, no real SDK)."""

import json

import pytest

from build_environment.exceptions import RecipeError
from build_environment.recipe import (
    RECIPE_PATH,
    BuildEnvironmentRecipe,
    load_recipe,
    recipe_from_dict,
    validate_recipe,
)

VALID = {
    "name": "android-hello-world",
    "components": ["android-sdk", "platform-34", "build-tools", "platform-tools"],
    "toolchain_dir": "/var/lib/mcp-buildtoolchain",
    "licenses_accepted": True,
    "emulator_enabled": False,
}


def test_repo_recipe_loads():
    recipe = load_recipe(RECIPE_PATH)
    assert recipe.name == "android-hello-world"
    assert "android-sdk" in recipe.components
    assert "platform-34" in recipe.components
    assert "build-tools" in recipe.components
    assert "platform-tools" in recipe.components
    assert recipe.licenses_accepted is True
    assert recipe.emulator_enabled is False


def test_load_recipe_from_fixture_file(recipe_path):
    recipe = load_recipe(recipe_path)
    assert recipe.name == VALID["name"]
    assert recipe.components == VALID["components"]


def test_effective_toolchain_dir_env_override(recipe, toolchain_dir):
    # BUILD_TOOLCHAIN_DIR from .env wins over the recipe value.
    assert recipe.effective_toolchain_dir == str(toolchain_dir)


def test_effective_toolchain_dir_falls_back_to_recipe(monkeypatch):
    monkeypatch.delenv("BUILD_TOOLCHAIN_DIR", raising=False)
    recipe = recipe_from_dict(dict(VALID))
    assert recipe.effective_toolchain_dir == "/var/lib/mcp-buildtoolchain"


def test_load_recipe_missing_file(tmp_path):
    with pytest.raises(RecipeError):
        load_recipe(tmp_path / "nope.json")


def test_load_recipe_bad_json(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(RecipeError):
        load_recipe(bad)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("name"),
        lambda d: d.update(components=[]),
        lambda d: d.update(name=""),
        lambda d: d.update(licenses_accepted="yes"),
        lambda d: d.update(emulator_enabled=1),
        lambda d: d.update(toolchain_dir="relative/path"),
        lambda d: d.update(toolchain_dir=None),
    ],
)
def test_recipe_from_dict_rejects_bad_shapes(mutate):
    data = json.loads(json.dumps(VALID))
    mutate(data)
    with pytest.raises(RecipeError):
        recipe_from_dict(data)


def test_validate_recipe_rejects_non_dict():
    with pytest.raises(RecipeError):
        recipe_from_dict(["not", "a", "dict"])


def test_validate_recipe_accepts_good_recipe():
    validate_recipe(BuildEnvironmentRecipe(**VALID))
