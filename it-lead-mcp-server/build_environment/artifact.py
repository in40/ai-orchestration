"""Binary artifact validation (APK = zip container) and sha256 helpers."""

import hashlib
import zipfile
from dataclasses import dataclass
from pathlib import Path

_CHUNK = 65536


@dataclass
class ArtifactValidationResult:
    """Outcome of validate_binary_artifact: passed flag, digest, reason."""

    passed: bool
    sha256: str
    reason: str


def sha256_file(path: "str | Path") -> str:
    """Streaming sha256 hex digest of a file."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_binary_artifact(path: "str | Path", expected_sha256: "str | None" = None) -> ArtifactValidationResult:
    """Validate a built APK artifact.

    PASS requires: file exists, is a readable zip (APK container), contains
    AndroidManifest.xml, has no corrupt entries, and - when expected_sha256
    is given - matches it exactly.
    """
    target = Path(path)
    if not target.is_file():
        return ArtifactValidationResult(False, "", "artifact not found: %s" % target)

    digest = sha256_file(target)
    if expected_sha256 is not None and digest != expected_sha256:
        return ArtifactValidationResult(
            False, digest, "sha256 mismatch: expected %s, computed %s" % (expected_sha256, digest)
        )

    if not zipfile.is_zipfile(target):
        return ArtifactValidationResult(False, digest, "artifact is not a zip/APK container: %s" % target)

    try:
        with zipfile.ZipFile(target) as archive:
            names = set(archive.namelist())
            corrupt = archive.testzip()
    except zipfile.BadZipFile as exc:
        return ArtifactValidationResult(False, digest, "unreadable zip: %s" % exc)

    if corrupt is not None:
        return ArtifactValidationResult(False, digest, "corrupt zip entry: %s" % corrupt)
    if "AndroidManifest.xml" not in names:
        return ArtifactValidationResult(False, digest, "missing AndroidManifest.xml in APK")

    return ArtifactValidationResult(True, digest, "PASS")
