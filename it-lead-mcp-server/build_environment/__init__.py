"""build_environment: declarative build-env recipes + idempotent installer.

Public API (see MANIFEST): recipe parsing, host feasibility checks, the
idempotent installer, artifact validation and the end-to-end build task.
"""

from .constants import (
    DEFAULT_TOOLCHAIN_DIR,
    EMULATOR_DISABLED_REASON,
    EMULATOR_ENABLED,
    TOOLCHAIN_DIR_ENV,
)
from .exceptions import NeedsRevisionError, RecipeError
from .recipe import BuildEnvironmentRecipe, load_recipe
from .host import check_host_requirements
from .installer import install_recipe
from .artifact import sha256_file, validate_binary_artifact
from .task_runner import ActivityLog, TaskResult, run_build_task

__all__ = [
    "BuildEnvironmentRecipe",
    "load_recipe",
    "install_recipe",
    "check_host_requirements",
    "NeedsRevisionError",
    "RecipeError",
    "EMULATOR_ENABLED",
    "EMULATOR_DISABLED_REASON",
    "TOOLCHAIN_DIR_ENV",
    "DEFAULT_TOOLCHAIN_DIR",
    "sha256_file",
    "validate_binary_artifact",
    "run_build_task",
    "TaskResult",
    "ActivityLog",
]
