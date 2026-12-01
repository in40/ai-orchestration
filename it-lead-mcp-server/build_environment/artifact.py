"""APK artifact validation: zip integrity + aapt2 badging + optional apksigner.

aapt2 is taken from ``<sdk>/build-tools/*/aapt2`` (SDK dir = ``ANDROID_HOME``
env or ``<toolchain_dir>/android-sdk`` from the recipe). If aapt2 is missing
or its badging output cannot be read, validation FAILS with an explicit
ApkValidationError — it never silently passes. Signature verification via
``apksigner verify`` runs when apksigner is present in build-tools.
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


class ApkValidationError(Exception):
    """Raised when an APK fails integrity, badging or signature validation."""


def find_build_tool(sdk_dir: str | os.PathLike[str], tool_name: str) -> Optional[Path]:
    """Newest ``<sdk>/build-tools/*/<tool_name>`` executable, or None."""
    pattern = os.path.join(str(sdk_dir), "build-tools", "*", tool_name)
    candidates = [
        Path(m)
        for m in sorted(glob.glob(pattern))
        if os.path.isfile(m) and os.access(m, os.X_OK)
    ]
    return candidates[-1] if candidates else None


def _sdk_dir(
    recipe: Optional[Recipe] = None, *, recipe_path: Optional[str | os.PathLike[str]] = None
) -> Path:
    env_home = os.environ.get("ANDROID_HOME")
    if env_home:
        return Path(env_home).expanduser()
    recipe = recipe or load_recipe(recipe_path)
    sdk = recipe.components.get("android-sdk")
    if sdk is not None and sdk.install_dir is not None:
        return sdk.install_dir
    return recipe.toolchain_dir / "android-sdk"


def verify_apk_signature(
    apk_path: str | os.PathLike[str], sdk_dir: str | os.PathLike[str]
) -> Optional[bool]:
    """Run ``apksigner verify`` if available. True/False = result, None = skipped."""
    apksigner = find_build_tool(sdk_dir, "apksigner")
    if apksigner is None:
        return None
    try:
        proc = subprocess.run(
            [str(apksigner), "verify", str(apk_path)],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ApkValidationError(f"apksigner verify failed to run: {exc}") from exc
    if proc.returncode != 0:
        raise ApkValidationError(
            f"apksigner verify failed for {apk_path}: "
            f"{(proc.stdout + proc.stderr).strip()[:500]}"
        )
    return True


def _dump_badging(aapt2: Path, apk: Path) -> str:
    """Run ``aapt2 dump badging`` and return stdout (via a temp file)."""
    with tempfile.TemporaryDirectory(prefix="aapt2-badging-") as tmp:
        out_path = Path(tmp) / "badging.txt"
        try:
            with open(out_path, "wb") as out:
                proc = subprocess.run(
                    [str(aapt2), "dump", "badging", str(apk)],
                    stdout=out,
                    stderr=subprocess.PIPE,
                    text=False,
                    timeout=120,
                )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ApkValidationError(f"aapt2 badging failed to run: {exc}") from exc
        if proc.returncode != 0:
            err = (proc.stderr or b"").decode("utf-8", "replace").strip()
            raise ApkValidationError(
                f"aapt2 dump badging failed for {apk} (exit {proc.returncode}): {err[:500]}"
            )
        text = out_path.read_text(encoding="utf-8", errors="replace")
    if not text.strip():
        raise ApkValidationError(f"aapt2 produced empty badging output for {apk}")
    return text


def _parse_package(badging: str, apk: Path) -> str:
    for line in badging.splitlines():
        stripped = line.strip()
        if stripped.startswith("package:"):
            try:
                return stripped.split("name=", 1)[1].split("'")[1]
            except IndexError:
                break
    raise ApkValidationError(
        f"badging output for {apk} is unreadable: no 'package: name=' line found"
    )


def validate_apk(
    apk_path: str | os.PathLike[str],
    *,
    recipe: Optional[Recipe] = None,
    recipe_path: Optional[str | os.PathLike[str]] = None,
) -> dict:
    """Validate an APK artifact. Returns a structured dict or raises ApkValidationError."""
    apk = Path(apk_path)
    if not apk.is_file():
        raise ApkValidationError(f"APK not found: {apk}")

    # 1) zip integrity
    try:
        with zipfile.ZipFile(apk) as zf:
            bad = zf.testzip()
    except zipfile.BadZipFile as exc:
        raise ApkValidationError(f"{apk} is not a valid zip/APK archive: {exc}") from exc
    if bad is not None:
        raise ApkValidationError(f"{apk} is corrupt: first bad zip member {bad!r}")

    # 2) aapt2 badging (mandatory — explicit failure when unavailable)
    try:
        sdk = _sdk_dir(recipe, recipe_path=recipe_path)
    except RecipeError as exc:
        raise ApkValidationError(str(exc)) from exc
    aapt2 = find_build_tool(sdk, "aapt2")
    if aapt2 is None:
        raise ApkValidationError(
            f"aapt2 not found under {sdk}/build-tools/*/aapt2; install the Android "
            "SDK build-tools (see DEPLOY.md) — refusing to pass validation silently"
        )
    badging = _dump_badging(aapt2, apk)
    package = _parse_package(badging, apk)

    # 3) signature (apksigner verify when present)
    signature = verify_apk_signature(apk, sdk)
    return {
        "apk": str(apk),
        "package": package,
        "badging": "ok",
        "signature": "verified" if signature else "skipped (apksigner not found)",
    }
