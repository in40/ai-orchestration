"""Tests for the OpenVPN-3 spike's log redaction and secret-scan gates.

Pure stdlib -- no third-party dependencies.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import textwrap
from pathlib import Path

SPIKE = Path(__file__).resolve().parents[1]
SCRIPTS = SPIKE / "scripts"


def _load(name: str):
    path = SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


redact_log = _load("redact_log")
check_secrets = _load("check_secrets")

# Assembled at runtime so the fixture does not trip check_secrets.py itself.
FAKE_KEY = (
    "-----BEGIN " + "PRIVATE KEY-----\n"
    "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7VJTUt9Us8cKj\n"
    "MzEfYyjiWA4R4/M2bS1GB4t7NXp98C3SC6dVMvDuictGeurT8jNbvJZHtCSuYEvu\n"
    "-----END " + "PRIVATE KEY-----\n"
)


def test_redact_removes_pem_private_key():
    out = redact_log.redact("before\n" + FAKE_KEY + "after\n")
    assert "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj" not in out
    assert "[REDACTED]" in out
    assert "before" in out and "after" in out


def test_redact_removes_bare_base64_blob():
    blob = "A" * 200
    out = redact_log.redact(f"tls-auth [REDACTED] 1\n{blob}\nEVENT: CONNECTED\n")
    assert blob not in out
    assert "EVENT: CONNECTED" in out


def test_redact_masks_cli_password():
    out = redact_log.redact("ovpncli --password hunter2secret --config x\n")
    assert "hunter2secret" not in out


def test_redact_keeps_event_lines():
    log = textwrap.dedent(
        """\
        2026-12-10 11:00:00 EVENT: RESOLVE
        2026-12-10 11:00:01 EVENT: CONNECTED
        2026-12-10 11:00:01 EVENT: GET_CONFIG ifconfig_ipv4 10.8.0.6
        """
    )
    assert redact_log.redact(log) == log


def test_check_secrets_passes_on_clean_tree(tmp_path):
    (tmp_path / "keep.py").write_text("print('ok')\n")
    assert check_secrets.scan(tmp_path) == []


def test_check_secrets_flags_ovpn_file(tmp_path):
    (tmp_path / "dacha.ovpn").write_text("remote 1.2.3.4 1193 udp\n")
    findings = check_secrets.scan(tmp_path)
    assert any("dacha.ovpn" in f for f in findings)


def test_check_secrets_flags_pem_key_in_text(tmp_path):
    (tmp_path / "notes.md").write_text("here it is:\n" + FAKE_KEY)
    findings = check_secrets.scan(tmp_path)
    assert any("PEM private key block" in f for f in findings)


def test_check_secrets_flags_inline_tls_auth(tmp_path):
    (tmp_path / "conf.txt").write_text("tls-auth\n" + "B" * 100 + "\n")
    findings = check_secrets.scan(tmp_path)
    assert findings


def test_check_secrets_ignores_build_dirs(tmp_path):
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "x.ovpn").write_text("remote 1.2.3.4\n")
    assert check_secrets.scan(tmp_path) == []


def test_spike_tree_is_clean_of_secrets():
    """The spike repo itself must never contain key material."""
    assert check_secrets.scan(SPIKE) == []


def test_shell_scripts_parse():
    for sh in sorted(SCRIPTS.glob("*.sh")):
        r = subprocess.run(
            ["sh", "-n", str(sh)], capture_output=True, text=True, check=False
        )
        assert r.returncode == 0, f"{sh.name}: {r.stderr}"


def test_aar_script_discards_stale_cmake_cache():
    """build.ninja bakes in absolute paths + the source list, so a stale .cxx
    cache links the wrong objects (undefined OpenVPNClient symbols). The AAR
    script must drop the cache when CMakeLists.txt is newer or the tree moved.
    """
    text = (SCRIPTS / "04_build_android_aar.sh").read_text()
    assert 'CXX_CACHE="$ANDROID_DIR/o3core/.cxx"' in text
    assert '[ "$CML" -nt "$CXX_CACHE" ]' in text
    assert "rm -rf" in text


def test_toolchain_script_requires_full_jdk():
    """A JRE-only JDK passes the native build and then dies in JdkImageTransform
    because jlink is missing; checkpoint 1 must fail fast instead.
    """
    text = (SCRIPTS / "01_install_toolchain.sh").read_text()
    for tool in ("javac", "jlink"):
        assert tool in text, f"{tool} not checked"


def test_env_sh_paths_are_consistent(tmp_path):
    """env.sh must derive OVPN3_CLI under the build dir, not the source dir."""
    r = subprocess.run(
        ["sh", "-c", f'. {SCRIPTS}/env.sh >/dev/null 2>&1; echo "$OVPN3_CLI"'],
        capture_output=True, text=True, check=True,
    )
    assert r.stdout.strip().endswith("openvpn3-build/test/ovpncli/ovpncli")
