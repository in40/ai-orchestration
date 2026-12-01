"""Build-environment recipe: declarative description of build-host needs.

A task/product declares its build environment in ``build-environment.json``
at the repository root of ``it-lead-mcp-server``. This module parses and
validates that declaration. No network access happens here.
"""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import constants
from .exceptions import RecipeError

# Default location of the recipe declaration (repo root of it-lead-mcp-server).
RECIPE_PATH = Path(__file__).resolve().parent.parent / "build-environment.json"


@dataclass
class BuildEnvironmentRecipe:
    """Parsed build-environment declaration.

    Fields mirror the JSON keys of ``build-environment.json``:
    name, components, toolchain_dir, licenses_accepted, emulator_enabled.
    """

    name: str
    components: list = field(default_factory=list)
    toolchain_dir: str = ""
    licenses_accepted: bool = False
    emulator_enabled: bool = False

    @property
    def effective_toolchain_dir(self) -> str:
        """Toolchain root: env override (from .env) wins, then recipe, then default.

        The root must NOT be under /tmp (tmpfiles cleanup has eaten toolchain
        clones there); see DEPLOY.md "Build toolchain".
        """
        return (
            os.environ.get(constants.TOOLCHAIN_DIR_ENV, "").strip()
            or self.toolchain_dir
            or constants.DEFAULT_TOOLCHAIN_DIR
        )


def recipe_from_dict(data: Any) -> BuildEnvironmentRecipe:
    """Build a recipe from a parsed mapping; raise RecipeError on bad shape."""
    if not isinstance(data, dict):
        raise RecipeError("recipe must be a JSON object, got %s" % type(data).__name__)
    required = ("name", "components", "toolchain_dir", "licenses_accepted", "emulator_enabled")
    missing = [key for key in required if key not in data]
    if missing:
        raise RecipeError("recipe is missing required keys: %s" % ", ".join(missing))
    recipe = BuildEnvironmentRecipe(
        name=data["name"],
        components=data["components"],
        toolchain_dir=data["toolchain_dir"],
        licenses_accepted=data["licenses_accepted"],
        emulator_enabled=data["emulator_enabled"],
    )
    validate_recipe(recipe)
    return recipe


def validate_recipe(recipe: BuildEnvironmentRecipe) -> None:
    """Structural validation only; host feasibility is checked in host.py."""
    if not isinstance(recipe.name, str) or not recipe.name.strip():
        raise RecipeError("recipe 'name' must be a non-empty string")
    if not isinstance(recipe.components, list) or not recipe.components:
        raise RecipeError("recipe 'components' must be a non-empty list")
    if not all(isinstance(c, str) and c.strip() for c in recipe.components):
        raise RecipeError("recipe 'components' must contain non-empty strings")
    if not isinstance(recipe.toolchain_dir, str):
        raise RecipeError("recipe 'toolchain_dir' must be a string")
    if recipe.toolchain_dir and not os.path.isabs(recipe.toolchain_dir):
        raise RecipeError("recipe 'toolchain_dir' must be an absolute path")
    if not isinstance(recipe.licenses_accepted, bool):
        raise RecipeError("recipe 'licenses_accepted' must be a boolean")
    if not isinstance(recipe.emulator_enabled, bool):
        raise RecipeError("recipe 'emulator_enabled' must be a boolean")


def load_recipe(path: "str | os.PathLike | None" = None) -> BuildEnvironmentRecipe:
    """Load and validate the recipe JSON from disk (RECIPE_PATH by default)."""
    recipe_path = Path(path) if path is not None else RECIPE_PATH
    try:
        raw = Path(recipe_path).read_text(encoding="utf-8")
    except OSError as exc:
        raise RecipeError("cannot read recipe %s: %s" % (recipe_path, exc)) from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise RecipeError("recipe %s is not valid JSON: %s" % (recipe_path, exc)) from exc
    return recipe_from_dict(data)
