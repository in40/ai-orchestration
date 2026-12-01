"""Pipeline task wrapper: build an Android APK and validate the artifact.

Returns a structured result dict. ``fake=True`` uses the test-only fake
build so the pipeline (and unit tests) can run end-to-end without network
or a real SDK.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from .recipe import load_recipe, RecipeError
from .android_project import build_android_apk, build_hello_apk, AndroidBuildError
from .artifact import validate_apk, ApkValidationError


class TaskRunnerError(Exception):
    """Raised when the android build task cannot produce a valid artifact."""


def run_android_build_task(
    project_dir: Optional[str | os.PathLike[str]] = None,
    *,
    fake: bool = False,
    recipe_path: Optional[str | os.PathLike[str]] = None,
    extra_args: Optional[list[str]] = None,
) -> dict:
    """Build (real or fake) then validate the APK. Returns a structured dict.

    Result: ``{"ok": True, "mode": "real"|"fake", "apk": <path>,
    "validation": {...}}``. Raises TaskRunnerError on any build or
    validation failure.
    """
    try:
        recipe = load_recipe(recipe_path)
    except RecipeError as exc:
        raise TaskRunnerError(str(exc)) from exc

    base = Path(project_dir) if project_dir is not None else Path(os.getcwd())
    try:
        if fake:
            apk = build_hello_apk(base)
        else:
            if project_dir is None:
                raise TaskRunnerError("project_dir is required for a real build")
            apk = build_android_apk(base, recipe=recipe, extra_args=extra_args)
        validation = validate_apk(apk, recipe=recipe)
    except (AndroidBuildError, ApkValidationError, RecipeError) as exc:
        raise TaskRunnerError(str(exc)) from exc

    return {
        "ok": True,
        "mode": "fake" if fake else "real",
        "apk": str(apk),
        "validation": validation,
    }
