"""Shared pytest fixtures; makes build_environment importable."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from build_environment.recipe import BuildEnvironmentRecipe  # noqa: E402


@pytest.fixture
def toolchain_dir(tmp_path, monkeypatch):
    """Persistent (non-/tmp-semantics) toolchain root via BUILD_TOOLCHAIN_DIR env."""
    directory = tmp_path / "toolchain"
    monkeypatch.setenv("BUILD_TOOLCHAIN_DIR", str(directory))
    monkeypatch.delenv("ANDROID_PLATFORM", raising=False)
    monkeypatch.delenv("ANDROID_BUILD_TOOLS", raising=False)
    monkeypatch.delenv("ANDROID_PLATFORM_TOOLS", raising=False)
    return directory


@pytest.fixture
def recipe_path(tmp_path):
    """A valid recipe JSON file on disk."""
    path = tmp_path / "build-environment.json"
    path.write_text(
        json.dumps(
            {
                "name": "android-hello-world",
                "components": ["android-sdk", "platform-34", "build-tools", "platform-tools"],
                "toolchain_dir": "/var/lib/mcp-buildtoolchain",
                "licenses_accepted": True,
                "emulator_enabled": False,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def recipe(recipe_path, toolchain_dir):
    """Parsed BuildEnvironmentRecipe; toolchain_dir keeps it hermetic."""
    from build_environment.recipe import load_recipe

    return load_recipe(recipe_path)


@pytest.fixture
def hello_project():
    """Path to the minimal android hello-world fixture project."""
    return ROOT / "fixtures" / "android_hello_world"


@pytest.fixture
def output_dir(tmp_path):
    directory = tmp_path / "out"
    directory.mkdir()
    return directory


@pytest.fixture
def mock_subprocess(monkeypatch):
    """Replace subprocess.run with a recorder: no network, no real sdkmanager."""
    calls = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls
