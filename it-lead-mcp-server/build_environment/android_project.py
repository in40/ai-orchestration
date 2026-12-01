"""Android project builds: real gradle assembleDebug + test-only fake build.

The real build runs ``<toolchain>/gradle/<v>/bin/gradle assembleDebug`` with
``ANDROID_HOME`` taken from ``os.environ`` (fallback
``<toolchain_dir>/android-sdk``) and ``GRADLE_USER_HOME`` pointing at
``<toolchain_dir>/gradle-home`` (created on demand). No absolute paths are
hardcoded — everything derives from the recipe and the environment.

``build_hello_apk``/``create_fake_apk`` remain for unit tests so they never
need network or a real SDK.
"""

from __future__ import annotations

import glob
import os
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Optional

from .recipe import Recipe, RecipeError, load_recipe

APK_GLOB = "app/build/outputs/apk/*/*.apk"


class AndroidBuildError(Exception):
    """Raised when an Android build cannot be started or produces no APK."""


def create_fake_apk(dest_dir: str | os.PathLike[str], apk_name: str = "hello-debug.apk") -> Path:
    """Write a minimal zip-based fake APK (test fixture, not a real app)."""
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    apk_path = dest / apk_name
    fd, tmp_name = tempfile.mkstemp(dir=str(dest), suffix=".apk.tmp")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("AndroidManifest.xml", "<manifest fake='true'/>")
            zf.writestr("classes.dex", "fake-dex")
            zf.writestr("build-data/fake.txt", "created by build_environment.create_fake_apk\n")
        os.replace(tmp_path, apk_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return apk_path


def build_hello_apk(
    project_dir: Optional[str | os.PathLike[str]] = None,
    *,
    apk_name: str = "hello-debug.apk",
) -> Path:
    """Fake 'hello' build kept for unit tests (no real SDK required)."""
    base = Path(project_dir) if project_dir is not None else Path.cwd()
    out_dir = base / "app" / "build" / "outputs" / "apk" / "debug"
    return create_fake_apk(out_dir, apk_name)


def gradle_executable(recipe: Recipe) -> Path:
    """Path to ``<toolchain>/gradle/<version>/bin/gradle`` from the recipe."""
    comp = recipe.gradle()
    install_dir = comp.install_dir
    if install_dir is None:
        raise AndroidBuildError("gradle component has no install_dir in the recipe")
    return install_dir / "bin" / "gradle"


def android_home(
    recipe: Optional[Recipe] = None, *, recipe_path: Optional[str | os.PathLike[str]] = None
) -> Path:
    """ANDROID_HOME from the environment, falling back to the recipe SDK dir."""
    env_home = os.environ.get("ANDROID_HOME")
    if env_home:
        return Path(env_home).expanduser()
    recipe = recipe or load_recipe(recipe_path)
    sdk = recipe.components.get("android-sdk")
    if sdk is not None and sdk.install_dir is not None:
        return sdk.install_dir
    return recipe.toolchain_dir / "android-sdk"


def find_apk(project_dir: str | os.PathLike[str]) -> Optional[Path]:
    """Newest APK under ``app/build/outputs/apk/*/*.apk``, or None."""
    base = Path(project_dir)
    matches = sorted(
        (Path(m) for m in glob.glob(str(base / APK_GLOB))),
        key=lambda p: p.stat().st_mtime,
    )
    return matches[-1] if matches else None


def build_android_apk(
    project_dir: str | os.PathLike[str],
    *,
    recipe: Optional[Recipe] = None,
    recipe_path: Optional[str | os.PathLike[str]] = None,
    extra_args: Optional[list[str]] = None,
    timeout: int = 1800,
) -> Path:
    """Real build: run gradle ``assembleDebug`` in *project_dir*, return APK path."""
    try:
        recipe = recipe or load_recipe(recipe_path)
    except RecipeError as exc:
        raise AndroidBuildError(str(exc)) from exc
    base = Path(project_dir)
    if not base.is_dir():
        raise AndroidBuildError(f"project directory does not exist: {base}")

    gradle_bin = gradle_executable(recipe)
    if not gradle_bin.is_file():
        raise AndroidBuildError(
            f"gradle not installed at {gradle_bin}; run "
            "'python -m build_environment.installer' first"
        )

    home = android_home(recipe)
    if not home.is_dir():
        raise AndroidBuildError(
            f"Android SDK not found at {home}; set ANDROID_HOME or pre-provision "
            "<toolchain_dir>/android-sdk"
        )

    gradle_user_home = Path(
        os.environ.get("GRADLE_USER_HOME") or recipe.toolchain_dir / "gradle-home"
    )
    gradle_user_home.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env["ANDROID_HOME"] = str(home)
    env["ANDROID_SDK_ROOT"] = str(home)
    env["GRADLE_USER_HOME"] = str(gradle_user_home)

    cmd = [str(gradle_bin), "assembleDebug", *(extra_args or [])]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(base),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise AndroidBuildError(f"cannot execute gradle at {gradle_bin}: {exc}") from exc
    except subprocess.SubprocessError as exc:
        raise AndroidBuildError(f"gradle invocation failed: {exc}") from exc

    if proc.returncode != 0:
        tail = "\n".join((proc.stdout + "\n" + proc.stderr).splitlines()[-25:])
        raise AndroidBuildError(
            f"gradle assembleDebug failed (exit {proc.returncode}):\n{tail}"
        )

    apk = find_apk(base)
    if apk is None:
        raise AndroidBuildError(
            f"gradle succeeded but no APK matched {APK_GLOB} under {base}"
        )
    return apk
