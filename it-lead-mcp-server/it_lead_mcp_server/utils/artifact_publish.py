"""Binary artifact publishing (artifact_kind=binary).

The built file (APK, CLI binary, container image tarball) is copied into the
task's slice of ARTIFACTS_DIR and served read-only over HTTP by the web-ui
backend at /artifacts/<task>/<file> - the exact pattern of /shots
(SHOTS_DIR). The root comes from the environment (.env ARTIFACTS_DIR) only,
never hardcoded: without ARTIFACTS_DIR publishing fails loudly instead of
writing to a guessed location. sha256 + size are computed on the PUBLISHED
copy, so the requestor can verify integrity after download (install an APK
with one tap and check the hash against the one shown in the task dialog).

MIUI's stock browser silently blocks direct .apk downloads (the "Загрузить"
dialog does nothing), while a plain .zip downloads fine - so every published
file also gets a single-file .zip sibling next to it (artifact_zip_url /
artifact_zip_sha256 in the task metadata). Stdlib zipfile only.
"""
import hashlib
import os
import re
import shutil
import zipfile
from pathlib import Path
from urllib.parse import quote

SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")

# which file in the build tree IS the deliverable, per artifact_subtype
BINARY_GLOBS = {
    "android-apk": ("*.apk",),
    "cli": ("*.bin", "*.exe", "*.elf"),
    "container-only": ("*.tar", "*.tar.gz", "*.tgz"),
}


def artifacts_root() -> str:
    """Root of the served artifacts tree: env ARTIFACTS_DIR (from .env),
    same convention as SHOTS_DIR. There is deliberately no fallback path -
    publishing without the env set is a configuration error, not a guess."""
    root = os.environ.get("ARTIFACTS_DIR")
    if not root:
        raise RuntimeError("ARTIFACTS_DIR is not set: refusing to publish "
                           "binary artifacts to a hardcoded location")
    return root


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


def zip_sibling(path) -> str:
    """Create <path>.zip next to the file, containing exactly that one file
    (stored under its basename, so unzip yields the artifact itself). Returns
    the zip path. MIUI blocks direct .apk downloads - the zip is the
    phone-friendly sibling of every published binary. The entry timestamp is
    pinned so republishing the same bytes yields a byte-identical zip."""
    zip_path = str(path) + ".zip"
    info = zipfile.ZipInfo(os.path.basename(str(path)), date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        with zf.open(info, "w") as zout, open(str(path), "rb") as fin:
            shutil.copyfileobj(fin, zout)
    return zip_path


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


def publish_binary(task_id: str, src, root: str = None) -> dict:
    """Copy src into ARTIFACTS_DIR/<task>/<name>, create the phone-friendly
    .zip sibling next to it, and return the metadata patch: artifact_url
    (HTTP path), artifact_sha256, artifact_size, artifact_name/artifact_filename
    + the artifact_zip_url/artifact_zip_sha256 of the sibling. url+sha256+size
    always describe the published copy, not the build-tree original."""
    src = Path(src)
    name = src.name
    if not name or name.startswith(".") or any(c in name for c in "/\\\x00"):
        raise ValueError(f"unsafe artifact filename: {name!r}")
    d = task_artifacts_dir(task_id, root)  # raises RuntimeError w/o ARTIFACTS_DIR
    os.makedirs(d, exist_ok=True)
    dest = os.path.join(d, name)
    shutil.copyfile(src, dest)
    zpath = zip_sibling(dest)
    return {
        "artifact_name": name,
        "artifact_filename": name,
        "artifact_url": f"/artifacts/{quote(task_id)}/{quote(name)}",
        "artifact_sha256": sha256_of(dest),
        "artifact_size": os.path.getsize(dest),
        "artifact_zip_url": f"/artifacts/{quote(task_id)}/{quote(name + '.zip')}",
        "artifact_zip_sha256": sha256_of(zpath),
    }
