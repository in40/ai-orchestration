"""Host feasibility checks for a build-environment recipe.

If a requirement is impossible on this host (no space, no write access, or
an emulator requirement while the emulator is disabled for gates), the task
must go to needs_revision with an honest reason instead of silently
degrading. See DEPLOY.md "Negative case".
"""

import os
import shutil
from pathlib import Path

from . import constants
from .exceptions import NeedsRevisionError


def free_space_mb(path: "str | os.PathLike") -> float:
    """Free disk space (MB) on the filesystem that will host ``path``.

    Walks up to the nearest existing ancestor so a not-yet-created toolchain
    directory can still be measured.
    """
    probe = Path(path)
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError:
        return 0.0
    return usage.free / (1024.0 * 1024.0)


def can_write_toolchain_dir(path: "str | os.PathLike") -> bool:
    """True if ``path`` can be created and written (probe file, then removed)."""
    target = Path(path)
    try:
        target.mkdir(parents=True, exist_ok=True)
        probe = target / ".write-probe.tmp"
        probe.write_text("probe", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def has_kvm() -> bool:
    """True if /dev/kvm exists and is read/writable by us."""
    kvm = Path("/dev/kvm")
    try:
        return kvm.exists() and os.access(kvm, os.R_OK | os.W_OK)
    except OSError:
        return False


def check_host_requirements(recipe) -> None:
    """Raise NeedsRevisionError with an honest reason if the host can't comply.

    Checks, in order: emulator requirement (disabled for gates), components
    the host does not provide, free space at the toolchain root, write access.
    """
    if recipe.emulator_enabled:
        if not constants.EMULATOR_ENABLED:
            raise NeedsRevisionError(constants.EMULATOR_DISABLED_REASON)
        if not has_kvm():
            raise NeedsRevisionError(
                "recipe requires the emulator but /dev/kvm is unavailable on this host"
            )

    # gradle is provided by the installer itself, not by the Android SDK
    _provided = set(constants.ANDROID_SDK_COMPONENTS) | {"gradle"}
    missing = [c for c in recipe.components if c not in _provided]
    if missing:
        raise NeedsRevisionError(
            "host does not provide required toolchain components: %s" % ", ".join(missing)
        )

    toolchain_dir = recipe.effective_toolchain_dir
    free = free_space_mb(toolchain_dir)
    if free < constants.MIN_FREE_MB:
        raise NeedsRevisionError(
            "only %.0f MB free at toolchain root %s; need at least %d MB"
            % (free, toolchain_dir, constants.MIN_FREE_MB)
        )

    if not can_write_toolchain_dir(toolchain_dir):
        raise NeedsRevisionError(
            "no write access to toolchain root %s" % toolchain_dir
        )
