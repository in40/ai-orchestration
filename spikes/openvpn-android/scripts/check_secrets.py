#!/usr/bin/env python3
"""Security gate: fail if any secret material is present in the spike tree.

The spike's client config (inline CA/cert/key + tls-auth psk) lives on the
build host only.  This script proves nothing sensitive was committed:

  * no *.ovpn / *.key / *.p12 / *.pem / *.crt files anywhere in the tree
  * no PEM private-key blocks in any tracked text file
  * no inline tls-auth / tls-crypt directives
  * no long bare base64 blobs (the shape of an inline tls-auth psk)

Usage:  check_secrets.py [path]     (default: the spike root)
Exit:   0 clean, 1 findings
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

SKIP_DIRS = {".git", "work", "build", "logs", "node_modules", "__pycache__",
             ".gradle", "gradle"}
BINARY_EXT = {".so", ".a", ".o", ".png", ".jpg", ".jar", ".aar", ".zip",
              ".bin", ".pyc", ".woff", ".woff2", ".webp"}

FORBIDDEN_SUFFIX = {".ovpn", ".key", ".p12", ".pfx", ".pem", ".crt"}
PEM_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
TLS_AUTH_INLINE = re.compile(r"(?i)^\s*(tls-auth|tls-crypt)\b")
BARE_B64 = re.compile(r"^[A-Za-z0-9+/=]{64,}$")


def scan(root: Path) -> list[str]:
    findings: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        rel = path.relative_to(root)
        if path.suffix.lower() in FORBIDDEN_SUFFIX:
            findings.append(f"forbidden key material file: {rel}")
            continue
        if path.suffix.lower() in BINARY_EXT:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if PEM_KEY.search(text):
            findings.append(f"PEM private key block: {rel}")
        if TLS_AUTH_INLINE.search(text):
            findings.append(f"inline tls-auth/tls-crypt directive: {rel}")
        for line in text.splitlines():
            if BARE_B64.match(line.strip()):
                findings.append(f"long base64 blob ({len(line.strip())} chars): {rel}")
                break
    return findings


def main(argv: list[str]) -> int:
    root = Path(argv[1] if len(argv) > 1 else Path(__file__).resolve().parents[1])
    findings = scan(root)
    for f in findings:
        print(f"FINDING: {f}")
    if findings:
        print(f"FAIL: {len(findings)} secret-shaped item(s) in {root}")
        return 1
    print(f"OK: no secret material found under {root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
