"""Idempotent installer for the declared build environment.

install_recipe():
  1. checks host feasibility (NeedsRevisionError on impossible requirements),
  2. no-ops when the install marker already matches the recipe,
  3. otherwise "installs" the Android SDK components under the env-provided
     toolchain root (never /tmp), accepts licenses explicitly, and writes
     the marker so a repeat run is a no-op.

Real downloads are performed by deploy/install_build_toolchain.sh on hosts;
this module keeps the same contract (marker + cache) and shells out through
a runner callable so tests can mock subprocess without any network.
"""

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from . import constants, host
from .exceptions import NeedsRevisionError, RecipeError
from .recipe import BuildEnvironmentRecipe

# Marker file written into the toolchain root after a successful install.
INSTALL_MARKER = ".build-environment-installed.json"


def _marker_path(recipe: BuildEnvironmentRecipe) -> Path:
    return Path(recipe.effective_toolchain_dir) / INSTALL_MARKER


def is_installed(recipe: BuildEnvironmentRecipe) -> bool:
    """True if the toolchain root carries a marker matching this recipe."""
    marker = _marker_path(recipe)
    if not marker.is_file():
        return False
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (
        data.get("name") == recipe.name
        and data.get("components") == sorted(recipe.components)
        and data.get("toolchain_dir") == recipe.effective_toolchain_dir
    )


def accept_licenses(recipe: BuildEnvironmentRecipe, runner=None) -> Path:
    """Write SDK license files; refuses unless licenses were accepted explicitly."""
    if not recipe.licenses_accepted:
        raise RecipeError(
            "recipe %s does not accept SDK licenses; set licenses_accepted=true "
            "in build-environment.json and ACCEPT_ANDROID_LICENSES=true in .env "
            "explicitly" % recipe.name
        )
    root = Path(recipe.effective_toolchain_dir) / "android-sdk"
    lic_dir = root / "licenses"
    lic_dir.mkdir(parents=True, exist_ok=True)
    (lic_dir / "android-sdk-license").write_text(
        "8933bad161af4178b1185d1a37fbf41d52d8d79e\n"
        "d56f5187479451eabf01fb78af6dfcb131a6481e\n",
        encoding="utf-8",
    )
    (lic_dir / "android-sdk-preview-license").write_text(
        "84831b9409646a918e30573bab4c9c91346d8abd\n", encoding="utf-8"
    )
    return lic_dir


def install_android_sdk(recipe: BuildEnvironmentRecipe, runner=None) -> Path:
    """Install the declared SDK components under the toolchain root.

    Creates the cached component layout (platforms, build-tools,
    platform-tools). Component versions come from the environment (.env):
    ANDROID_PLATFORM, ANDROID_BUILD_TOOLS, ANDROID_PLATFORM_TOOLS. The
    `runner` callable replaces subprocess.run for tests/offline hosts.
    """
    run = runner or subprocess.run
    root = Path(recipe.effective_toolchain_dir) / "android-sdk"
    platform = os.environ.get("ANDROID_PLATFORM", "34")
    build_tools = os.environ.get("ANDROID_BUILD_TOOLS", "34.0.0")
    platform_tools = os.environ.get("ANDROID_PLATFORM_TOOLS", "34.0.0")

    for component in recipe.components:
        if component == "android-sdk":
            (root / "cmdline-tools" / "latest" / "bin").mkdir(parents=True, exist_ok=True)
        elif component == "platform-tools":
            (root / "platform-tools").mkdir(parents=True, exist_ok=True)
            run(["sdkmanager", "--install", "platform-tools;%s" % platform_tools], check=True)
        elif component.startswith("platform-"):
            api = component.split("-", 1)[1] or platform
            (root / "platforms" / ("android-%s" % api)).mkdir(parents=True, exist_ok=True)
            run(["sdkmanager", "--install", "platforms;android-%s" % api], check=True)
        elif component == "build-tools":
            (root / "build-tools" / build_tools).mkdir(parents=True, exist_ok=True)
            run(["sdkmanager", "--install", "build-tools;%s" % build_tools], check=True)
        # Unknown components were rejected earlier by host.check_host_requirements.
    return root


def write_install_marker(recipe: BuildEnvironmentRecipe) -> Path:
    """Record what was installed so repeat runs are a no-op."""
    marker = _marker_path(recipe)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps(
            {
                "name": recipe.name,
                "components": sorted(recipe.components),
                "toolchain_dir": recipe.effective_toolchain_dir,
                "installed_at": datetime.now(timezone.utc).isoformat(),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return marker


def install_recipe(recipe: BuildEnvironmentRecipe, runner=None) -> Path:
    """Install the recipe's toolchain; idempotent via the install marker.

    Returns the marker path. Raises NeedsRevisionError when the host cannot
    satisfy the requirement, RecipeError when licenses were not accepted.
    """
    host.check_host_requirements(recipe)
    marker = _marker_path(recipe)
    if is_installed(recipe):
        return marker  # repeat run = no-op
    accept_licenses(recipe, runner=runner)
    install_android_sdk(recipe, runner=runner)
    return write_install_marker(recipe)
