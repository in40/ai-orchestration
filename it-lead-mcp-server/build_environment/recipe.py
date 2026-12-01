"""Recipe parsing for the Android build environment.

Reads ``build-environment.json`` (pinned toolchain components), validates the
gradle component (version + sha256) and resolves ``toolchain_dir`` from the
``MCP_TOOLCHAIN_DIR`` environment variable (or the JSON value). No absolute
host paths are hardcoded: every install directory is derived from
``recipe.toolchain_dir``.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

DEFAULT_RECIPE_FILENAME = "build-environment.json"

TOOLCHAIN_DIR_ENV = "MCP_TOOLCHAIN_DIR"
GRADLE_URL_TEMPLATE = "https://services.gradle.org/distributions/gradle-{version}-bin.zip"

_GRADLE_VERSION_RE = re.compile(r"^(\d+)\.\d+(?:\.\d+)?$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class RecipeError(Exception):
    """Raised when the build-environment recipe is missing or invalid."""


@dataclass
class Component:
    """One pinned toolchain component (e.g. ``gradle`` or ``android-sdk``)."""

    name: str
    version: str = ""
    sha256: Optional[str] = None
    url: Optional[str] = None
    install_dir: Optional[Path] = None


@dataclass
class Recipe:
    """Parsed build-environment recipe."""

    toolchain_dir: Path
    components: dict[str, Component] = field(default_factory=dict)
    path: Optional[Path] = None
    raw: dict[str, Any] = field(default_factory=dict)

    def component(self, name: str) -> Component:
        try:
            return self.components[name]
        except KeyError:
            raise RecipeError(f"recipe does not define component {name!r}") from None

    @property
    def emulator_enabled(self) -> bool:
        """Host feasibility flag (kept in raw JSON; host.py reads it)."""
        return bool(self.raw.get("emulator_enabled", False))

    @property
    def effective_toolchain_dir(self) -> Path:
        """Back-compat alias: host.py checks free space / writability there."""
        return self.toolchain_dir

    def gradle(self) -> Component:
        return self.component("gradle")


def _expand(value: str, extra: Optional[dict[str, str]] = None) -> str:
    """Expand ``${VAR}`` placeholders from os.environ, then from *extra*.

    Unresolved placeholders raise RecipeError instead of silently passing.
    """

    def repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in os.environ:
            return os.environ[key]
        if extra and key in extra:
            return extra[key]
        raise RecipeError(
            f"cannot expand placeholder ${{{key}}}: set the {key} environment "
            "variable (see .env.example)"
        )

    return _PLACEHOLDER_RE.sub(repl, value)


def _as_str(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RecipeError(f"{what} must be a non-empty string")
    return value.strip()


def _validate_gradle(comp: Component) -> None:
    version = _as_str(comp.version, "gradle version")
    match = _GRADLE_VERSION_RE.match(version)
    if not match or int(match.group(1)) < 8:
        raise RecipeError(
            f"gradle version {version!r} is invalid: expected a pinned 8.x "
            "(or newer) version such as 8.7"
        )
    if not comp.sha256:
        raise RecipeError(
            "gradle component must pin a sha256 for the distribution zip "
            "(see https://gradle.org/release-checksums/)"
        )
    if not _SHA256_RE.match(comp.sha256):
        raise RecipeError("gradle sha256 must be a 64-character hex digest")


def load_recipe(
    path: Optional[str | os.PathLike[str]] = None,
    *,
    toolchain_dir: Optional[str | os.PathLike[str]] = None,
) -> Recipe:
    """Load and validate ``build-environment.json``.

    Resolution order for the toolchain root: explicit *toolchain_dir*
    argument > ``MCP_TOOLCHAIN_DIR`` environment variable > ``toolchain_dir``
    key in the JSON (env placeholders expanded).
    """
    recipe_path = Path(path) if path is not None else Path(__file__).with_name(
        DEFAULT_RECIPE_FILENAME
    )
    try:
        raw = json.loads(recipe_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RecipeError(f"recipe file not found: {recipe_path}") from None
    except json.JSONDecodeError as exc:
        raise RecipeError(f"recipe {recipe_path} is not valid JSON: {exc}") from exc

    if not isinstance(raw, dict):
        raise RecipeError(f"recipe {recipe_path} must contain a JSON object")

    # --- toolchain_dir: explicit arg > env > JSON ---
    resolved_dir: Optional[Path] = None
    if toolchain_dir is not None:
        resolved_dir = Path(toolchain_dir).expanduser()
    elif os.environ.get(TOOLCHAIN_DIR_ENV):
        resolved_dir = Path(os.environ[TOOLCHAIN_DIR_ENV]).expanduser()
    else:
        json_dir = raw.get("toolchain_dir")
        if json_dir:
            resolved_dir = Path(_expand(_as_str(json_dir, "toolchain_dir"))).expanduser()
    if resolved_dir is None or not str(resolved_dir).strip():
        raise RecipeError(
            "toolchain_dir is not set: define MCP_TOOLCHAIN_DIR in the "
            "environment or in the recipe (see .env.example)"
        )

    components_raw = raw.get("components")
    if not isinstance(components_raw, dict) or not components_raw:
        raise RecipeError("recipe must define a non-empty 'components' object")

    components: dict[str, Component] = {}
    for name, spec in components_raw.items():
        if not isinstance(spec, dict):
            raise RecipeError(f"component {name!r} must be an object")
        version = spec.get("version")
        version = _expand(str(version)) if version is not None else ""
        extra = {"version": version}
        sha256 = spec.get("sha256")
        url = spec.get("url")
        rel_path = spec.get("path")
        if rel_path:
            rel = Path(_expand(_as_str(rel_path, f"component {name!r} path"), extra))
        elif name == "gradle":
            rel = Path("gradle") / version
        else:
            rel = Path(name)
        comp = Component(
            name=str(name),
            version=version,
            sha256=_expand(str(sha256)).lower() if sha256 else None,
            url=_expand(_as_str(url, f"component {name!r} url"), extra) if url else None,
            install_dir=resolved_dir / rel,
        )
        if name == "gradle" and not comp.url:
            comp.url = GRADLE_URL_TEMPLATE.format(version=comp.version)
        components[str(name)] = comp

    if "gradle" not in components:
        raise RecipeError("recipe must define the 'gradle' component")
    _validate_gradle(components["gradle"])

    return Recipe(toolchain_dir=resolved_dir, components=components, path=recipe_path, raw=raw)
