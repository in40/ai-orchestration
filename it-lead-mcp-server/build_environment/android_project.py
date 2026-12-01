"""Deterministic signed fake-APK builder for the hello-world fixture.

The end-to-end fixture must produce a signed APK artifact without a real
Android SDK: we package the fixture's manifest/resources plus placeholder
dex into a zip (an APK is a zip), then "sign" it by appending deterministic
META-INF entries. Same inputs -> byte-identical output -> stable sha256.
"""

import hashlib
import zipfile
from pathlib import Path

APK_NAME = "hello-release.apk"
SIGNING_KEYSTORE_NAME = "hello-release.keystore"

# Fixed timestamp so zip bytes are reproducible across runs.
_FIXED_DATE_TIME = (1980, 1, 1, 0, 0, 0)

_FALLBACK_MANIFEST = (
    b'<?xml version="1.0" encoding="utf-8"?>\n'
    b'<manifest xmlns:android="http://schemas.android.com/apk/res/android" '
    b'package="com.example.hello">\n'
    b'  <application android:label="hello">\n'
    b'    <activity android:name=".MainActivity" android:exported="true">\n'
    b'      <intent-filter>\n'
    b'        <action android:name="android.intent.action.MAIN"/>\n'
    b'        <category android:name="android.intent.category.LAUNCHER"/>\n'
    b'      </intent-filter>\n'
    b'    </activity>\n'
    b'  </application>\n'
    b'</manifest>\n'
)


def _read_or(path: "Path | None", fallback: bytes) -> bytes:
    if path is not None and path.is_file():
        return path.read_bytes()
    return fallback


def _write_deterministic_zip(zip_path: Path, entries: "list[tuple[str, bytes]]") -> Path:
    """Write a zip with sorted entries and fixed timestamps (reproducible)."""
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in sorted(entries):
            info = zipfile.ZipInfo(name, date_time=_FIXED_DATE_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            archive.writestr(info, payload)
    return zip_path


def create_fake_apk(output_dir: "str | Path", project_dir: "str | Path | None" = None) -> Path:
    """Package the hello-world fixture into an unsigned APK-shaped zip."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    project = Path(project_dir) if project_dir is not None else None
    main_dir = project / "app" / "src" / "main" if project is not None else None

    entries = [
        ("AndroidManifest.xml", _read_or(main_dir / "AndroidManifest.xml" if main_dir else None, _FALLBACK_MANIFEST)),
        ("classes.dex", b"dex\n035\x00placeholder-dex-for-hello-world-fixture"),
        (
            "res/layout/activity_main.xml",
            _read_or(
                main_dir / "res" / "layout" / "activity_main.xml" if main_dir else None,
                b'<?xml version="1.0" encoding="utf-8"?>\n<LinearLayout/>\n',
            ),
        ),
        (
            "res/values/strings.xml",
            _read_or(
                main_dir / "res" / "values" / "strings.xml" if main_dir else None,
                b'<?xml version="1.0" encoding="utf-8"?>\n<resources/>\n',
            ),
        ),
    ]
    return _write_deterministic_zip(out / APK_NAME, entries)


def sign_apk(apk_path: "str | Path", keystore_path: "str | Path | None" = None) -> Path:
    """Deterministically 'sign' an APK: append META-INF manifest + signature stubs.

    This is not a real APK signature (no SDK/apksigner offline); it mirrors
    the structure so downstream validation and hashing behave like a signed
    artifact. The keystore file is created next to the APK when missing.
    """
    apk = Path(apk_path)
    keystore = Path(keystore_path) if keystore_path is not None else apk.parent / SIGNING_KEYSTORE_NAME
    if not keystore.is_file():
        keystore.write_bytes(b"FAKE-KEYSTORE hello-world fixture signing key\n")

    with zipfile.ZipFile(apk) as archive:
        entries = [(info.filename, archive.read(info.filename)) for info in archive.infolist()]

    manifest_lines = ["Manifest-Version: 1.0", "Created-By: build-environment android_project", ""]
    for name, payload in sorted(entries):
        manifest_lines.append("Name: %s" % name)
        manifest_lines.append("SHA-256-Digest: %s" % hashlib.sha256(payload).hexdigest())
    manifest_lines.append("")
    manifest_mf = "\n".join(manifest_lines).encode("utf-8")

    signature = hashlib.sha256(manifest_mf + keystore.read_bytes()).hexdigest()
    cert_sf = (
        "Signature-Version: 1.0\nSHA-256-Digest-Manifest: %s\n\n" % hashlib.sha256(manifest_mf).hexdigest()
    ).encode("utf-8")
    cert_rsa = ("FAKE-SIGNATURE %s\n" % signature).encode("utf-8")

    entries.extend(
        [
            ("META-INF/MANIFEST.MF", manifest_mf),
            ("META-INF/HELLOWLD.SF", cert_sf),
            ("META-INF/HELLOWLD.RSA", cert_rsa),
        ]
    )
    return _write_deterministic_zip(apk, entries)


def build_hello_apk(project_dir: "str | Path", output_dir: "str | Path") -> Path:
    """Build the signed hello-world APK (fixture, no real SDK required)."""
    apk = create_fake_apk(output_dir, project_dir)
    return sign_apk(apk, Path(output_dir) / SIGNING_KEYSTORE_NAME)
