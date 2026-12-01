"""Shared fixtures: recipe file, toolchain dir, valid/broken APK fixtures."""

from __future__ import annotations

import json
import sys
import tempfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent  # it-lead-mcp-server/
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# also importable in a combined run: qa-engineer package + sibling service dir
_ROOT2 = ROOT.parent
for _p in (_ROOT2 / "qa-engineer-mcp-server",):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _stub_requests_if_absent():
    """The QA smoke runs this suite in a throwaway venv that has pytest and
    nothing else, while it_lead_mcp_server imports `requests` at module level
    (used only inside functions). A real `requests` always wins; the stub
    exists so pure-logic gate tests can be collected without third-party
    packages, and it never performs network I/O."""
    try:
        import requests  # noqa: F401
        return
    except ImportError:
        pass
    import types

    stub = types.ModuleType("requests")

    class _Resp:
        def json(self, *args, **kwargs):
            return {}

        @property
        def text(self):
            return ""

        status_code = 200
        content = b""

    def _no_network(*args, **kwargs):
        raise RuntimeError("requests stub: network access is not available in tests")

    class _Session:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def __getattr__(self, name):
            return _no_network

    stub.Session = _Session
    stub.Response = _Resp
    for _m in ("get", "post", "put", "delete", "patch", "head", "options", "request"):
        setattr(stub, _m, _no_network)
    sys.modules["requests"] = stub


_stub_requests_if_absent()

GRADLE_VERSION = "8.7"
GRADLE_SHA256 = "544c35d6bd849ae8a5ed0bcea39ba677dc40f49df7d1835561582da2009b961d"


def write_recipe(path: Path, *, gradle_sha256: str = GRADLE_SHA256, include_sha: bool = True) -> Path:
    recipe = {
        "toolchain_dir": "${MCP_TOOLCHAIN_DIR}",
        "components": {
            "android-sdk": {"version": "34"},
            "gradle": {"version": GRADLE_VERSION, "path": "gradle/${version}"},
        },
    }
    if include_sha:
        recipe["components"]["gradle"]["sha256"] = gradle_sha256
    path.write_text(json.dumps(recipe, indent=2), encoding="utf-8")
    return path


@pytest.fixture
def toolchain_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "toolchain"
    d.mkdir()
    monkeypatch.setenv("MCP_TOOLCHAIN_DIR", str(d))
    monkeypatch.delenv("ANDROID_HOME", raising=False)
    monkeypatch.delenv("GRADLE_USER_HOME", raising=False)
    return d


@pytest.fixture
def recipe_path(tmp_path: Path, toolchain_dir: Path) -> Path:
    return write_recipe(tmp_path / "build-environment.json")


@pytest.fixture
def valid_apk(tmp_path: Path) -> Path:
    """Synthetic APK fixture: a well-formed zip with typical entries."""
    apk = tmp_path / "valid.apk"
    with zipfile.ZipFile(apk, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("AndroidManifest.xml", "<manifest package='com.example.hello'/>")
        zf.writestr("classes.dex", "dex\n035\x00fake")
        zf.writestr("resources.arsc", "fake-arsc")
    return apk


@pytest.fixture
def broken_apk(tmp_path: Path) -> Path:
    """Not a zip at all — validation must fail on integrity."""
    apk = tmp_path / "broken.apk"
    apk.write_bytes(b"PK\x03\x04 this is not a real archive")
    return apk


@pytest.fixture
def fake_gradle_zip_bytes() -> bytes:
    """Bytes of a zip shaped like a gradle -bin.zip distribution."""
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"gradle-{GRADLE_VERSION}/bin/gradle", "#!/bin/sh\necho 'Gradle 8.7'\n")
        zf.writestr(f"gradle-{GRADLE_VERSION}/lib/gradle-launcher.jar", "fake-jar")
    return buf.getvalue()
