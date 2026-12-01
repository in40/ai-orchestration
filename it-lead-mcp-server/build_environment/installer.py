"""Installer for pinned build-environment components (gradle).

Explicit operator-run script (``python -m build_environment.installer`` or
``deploy/install_build_toolchain.sh``). Downloads the pinned gradle
distribution with urllib, verifies its sha256 *before* unpacking, and
installs it idempotently into ``<toolchain_dir>/gradle/<version>/``.
No apt, no systemctl, no hardcoded absolute paths.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Optional

from .recipe import Component, Recipe, load_recipe, RecipeError

# Marker file written into the install dir after a successful install;
# same idempotency pattern as the android-sdk marker.
GRADLE_MARKER = ".gradle-installed.json"

_CHUNK = 1024 * 1024


class InstallerError(Exception):
    """Raised when a component cannot be downloaded, verified or installed."""


def sha256_file(path: str | os.PathLike[str]) -> str:
    """Hex sha256 digest of a file, read in chunks."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_sha256(path: str | os.PathLike[str], expected: str) -> bool:
    """True when the file digest matches *expected* (case-insensitive)."""
    return sha256_file(path).lower() == expected.strip().lower()


def download_file(url: str, dest: str | os.PathLike[str], *, timeout: int = 120) -> Path:
    """Download *url* to *dest* via urllib (streamed). No other backends."""
    dest_path = Path(dest)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp, open(dest_path, "wb") as fh:
            shutil.copyfileobj(resp, fh)
    except (urllib.error.URLError, OSError) as exc:
        raise InstallerError(f"download failed for {url}: {exc}") from exc
    return dest_path


def _safe_extract(zf: zipfile.ZipFile, target: Path) -> None:
    for member in zf.namelist():
        resolved = os.path.realpath(target / member)
        if not resolved.startswith(os.path.realpath(str(target)) + os.sep):
            raise InstallerError(f"refusing to extract unsafe zip member: {member!r}")
    zf.extractall(target)


def _marker_payload(comp: Component) -> dict:
    return {
        "component": comp.name,
        "version": comp.version,
        "sha256": comp.sha256,
        "url": comp.url,
    }


def install_gradle(recipe: Recipe, *, force: bool = False) -> Path:
    """Install the pinned gradle distribution into ``<toolchain>/gradle/<v>/``.

    Idempotent: a second call is a no-op unless *force* is set. The archive
    sha256 is verified before anything is unpacked.
    """
    comp = recipe.gradle()
    install_dir = comp.install_dir
    if install_dir is None:
        raise InstallerError("gradle component has no install_dir")
    marker = install_dir / GRADLE_MARKER

    if marker.exists() and not force:
        return install_dir

    if not comp.sha256:
        raise InstallerError("gradle component must pin a sha256")
    url = comp.url or f"https://services.gradle.org/distributions/gradle-{comp.version}-bin.zip"

    if install_dir.exists():
        shutil.rmtree(install_dir)

    with tempfile.TemporaryDirectory(prefix="gradle-install-") as tmp:
        tmp_path = Path(tmp)
        zip_path = download_file(url, tmp_path / f"gradle-{comp.version}-bin.zip")
        if not verify_sha256(zip_path, comp.sha256):
            actual = sha256_file(zip_path)
            raise InstallerError(
                f"sha256 mismatch for {url}: expected {comp.sha256}, got {actual}; "
                "nothing was unpacked"
            )
        staging = tmp_path / "stage"
        staging.mkdir()
        with zipfile.ZipFile(zip_path) as zf:
            _safe_extract(zf, staging)
        entries = [p for p in staging.iterdir() if not p.name.startswith("__MACOSX")]
        root = entries[0] if len(entries) == 1 and entries[0].is_dir() else staging
        install_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(root), str(install_dir))

    gradle_bin = install_dir / "bin" / "gradle"
    if gradle_bin.exists():
        gradle_bin.chmod(0o755)
    marker.write_text(json.dumps(_marker_payload(comp), indent=2) + "\n", encoding="utf-8")
    return install_dir


def install_build_environment(
    recipe_path: Optional[str | os.PathLike[str]] = None,
    *,
    toolchain_dir: Optional[str | os.PathLike[str]] = None,
    force: bool = False,
) -> dict:
    """Install every component in the recipe. Returns a name -> status mapping.

    gradle is downloaded/verified/unpacked; android-sdk is expected to be
    pre-provisioned by the operator and is only checked for presence.
    """
    recipe = load_recipe(recipe_path, toolchain_dir=toolchain_dir)
    recipe.toolchain_dir.mkdir(parents=True, exist_ok=True)
    # GRADLE_USER_HOME cache dir (see DEPLOY.md): created up-front so the
    # installed layout matches the documented structure; builds reuse it.
    (recipe.toolchain_dir / "gradle-home").mkdir(parents=True, exist_ok=True)
    results: dict[str, str] = {}
    for name, comp in recipe.components.items():
        if name == "gradle":
            results["gradle"] = str(install_gradle(recipe, force=force))
        elif name == "android-sdk":
            if comp.install_dir and comp.install_dir.is_dir():
                results["android-sdk"] = f"present: {comp.install_dir}"
            else:
                results["android-sdk"] = (
                    f"missing: pre-provision the Android SDK at {comp.install_dir} "
                    "(cmdline-tools, build-tools, platforms, platform-tools)"
                )
        else:
            results[name] = "skipped: no installer for this component"
    return results


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m build_environment.installer",
        description="Install pinned build toolchain components (idempotent).",
    )
    parser.add_argument("--recipe", default=None, help="path to build-environment.json")
    parser.add_argument(
        "--toolchain-dir",
        default=None,
        help="override toolchain root (default: MCP_TOOLCHAIN_DIR)",
    )
    parser.add_argument("--force", action="store_true", help="reinstall even if the marker exists")
    args = parser.parse_args(argv)

    try:
        results = install_build_environment(
            args.recipe, toolchain_dir=args.toolchain_dir, force=args.force
        )
    except (InstallerError, RecipeError) as exc:
        print(f"installer: ERROR: {exc}", file=sys.stderr)
        return 1

    for name, status in results.items():
        print(f"installer: {name}: {status}")

    gradle_dir = results.get("gradle")
    if gradle_dir:
        gradle_bin = Path(gradle_dir) / "bin" / "gradle"
        if gradle_bin.exists():
            try:
                proc = subprocess.run(
                    [str(gradle_bin), "--version"], capture_output=True, text=True, timeout=120
                )
                first = next(
                    (ln for ln in proc.stdout.splitlines() if ln.strip().startswith("Gradle ")),
                    "",
                )
                if first:
                    print(f"installer: verified: {first}")
            except (OSError, subprocess.SubprocessError):
                print("installer: could not run 'gradle --version' for verification")
    return 0


if __name__ == "__main__":
    sys.exit(main())
