"""Binary artifact publishing (artifact_kind=binary).

The built file (APK, CLI binary, container image tarball) is copied into the
task's slice of ARTIFACTS_DIR and served read-only over HTTP by the web-ui
backend at /artifacts/<task>/<file> - the exact pattern of /shots
(SHOTS_DIR). The root comes from the environment (.env ARTIFACTS_DIR), never
hardcoded. sha256 + size are computed on the PUBLISHED copy, so the requestor
can verify integrity after download (install an APK with one tap and check
the hash against the one shown in the task dialog).
"""
import hashlib
import os
import re
import shutil
from pathlib import Path
from urllib.parse import quote

SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
DEFAULT_ARTIFACTS_DIR = "/var/www/artifacts"

# which file in the build tree IS the deliverable, per artifact_subtype
BINARY_GLOBS = {
    "android-apk": ("*.apk",),
    "cli": ("*.bin", "*.exe", "*.elf"),
    "container-only": ("*.tar", "*.tar.gz", "*.tgz"),
}


def artifacts_root() -> str:
    """Root of the served artifacts tree: env ARTIFACTS_DIR (from .env),
    same convention as SHOTS_DIR. Never hardcoded at call sites."""
    return os.environ.get("ARTIFACTS_DIR") or DEFAULT_ARTIFACTS_DIR


def task_artifacts_dir(task_id: str, root: str = None) -> str:
    """ARTIFACTS_DIR/<task_id> - the task's slice, purged with the task."""
    if not task_id or not SAFE_ID.match(task_id):
        raise ValueError(f"unsafe task id: {task_id!r}")
    return os.path.join(root or artifacts_root(), task_id)


def sha256_of(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def find_binary_file(search_dirs, subtype: str = None):
    """Largest file matching the subtype's patterns across the search dirs
    (deterministic pick: a gradle build leaves several .apk intermediates,
    the deliverable is the biggest). Returns Path or None."""
    pats = BINARY_GLOBS.get(subtype) or sum(BINARY_GLOBS.values(), ())
    best = None
    for d in search_dirs or []:
        if not d or not os.path.isdir(d):
            continue
        for pat in pats:
            for p in Path(d).rglob(pat):
                try:
                    if not p.is_file() or {".git", "node_modules"} & set(p.parts):
                        continue
                    if best is None or p.stat().st_size > best.stat().st_size:
                        best = p
                except OSError:
                    continue
    return best


def publish_artifact_file(task_id: str, src, root: str = None) -> dict:
    """Copy src into ARTIFACTS_DIR/<task>/<name> and return the metadata
    patch: artifact_url (HTTP path), artifact_sha256, artifact_size,
    artifact_filename. url+sha256+size always describe the published copy."""
    src = Path(src)
    name = src.name
    if not name or name.startswith(".") or any(c in name for c in "/\\\x00"):
        raise ValueError(f"unsafe artifact filename: {name!r}")
    d = task_artifacts_dir(task_id, root)
    os.makedirs(d, exist_ok=True)
    dest = os.path.join(d, name)
    shutil.copyfile(src, dest)
    return {
        "artifact_filename": name,
        "artifact_url": f"/artifacts/{quote(task_id)}/{quote(name)}",
        "artifact_sha256": sha256_of(dest),
        "artifact_size": os.path.getsize(dest),
    }
