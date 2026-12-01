"""build_environment: pinned Android build toolchain for the it-lead MCP pipeline.

Public API (lazy-loaded so importing the package and running submodules with
``python -m`` stays cheap and warning-free):
    load_recipe, install_build_environment, build_android_apk,
    build_hello_apk, validate_apk, run_android_build_task.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .android_project import build_android_apk, build_hello_apk
    from .artifact import validate_apk
    from .installer import install_build_environment
    from .recipe import load_recipe
    from .task_runner import run_android_build_task

__all__ = [
    "load_recipe",
    "install_build_environment",
    "build_android_apk",
    "build_hello_apk",
    "validate_apk",
    "run_android_build_task",
]

_EXPORTS = {
    "load_recipe": ("recipe", "load_recipe"),
    "install_build_environment": ("installer", "install_build_environment"),
    "build_android_apk": ("android_project", "build_android_apk"),
    "build_hello_apk": ("android_project", "build_hello_apk"),
    "validate_apk": ("artifact", "validate_apk"),
    "run_android_build_task": ("task_runner", "run_android_build_task"),
}


def __getattr__(name: str) -> object:
    try:
        module_name, attr = _EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    from importlib import import_module

    module = import_module(f".{module_name}", __name__)
    value = getattr(module, attr)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(list(globals()) + __all__)
