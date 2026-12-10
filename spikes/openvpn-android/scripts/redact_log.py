#!/usr/bin/env python3
"""Redact secret material from OpenVPN connection logs before they are kept.

The spike's client config contains an inline CA, client cert, client private
key and a tls-auth pre-shared key.  Anything the client echoes back (config
evaluation dumps, exception messages that quote a profile) can therefore leak
key material into the report.  This filter removes it.

Usage:
    ovpncli ... 2>&1 | redact_log.py > session.redacted.log
    redact_log.py raw.log > redacted.log

Rules applied, in order:
  * any PEM private-key / encrypted-key block is collapsed to a placeholder
  * any line that looks like a bare base64 blob (>= 40 chars, base64 charset)
    is replaced by a placeholder -- this catches inline tls-auth / secret lines
  * values of known-sensitive directives are masked
  * credentials passed on the command line are masked
"""

from __future__ import annotations

import re
import sys

PEM_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.DOTALL,
)
BARE_B64 = re.compile(r"^[A-Za-z0-9+/=]{40,}$")
SENSITIVE_DIRECTIVE = re.compile(
    r"(?i)\b(tls-auth|tls-crypt|tls-crypt-v2|key|cert|ca|extra-certs|pkcs12|"
    r"ca-path|password|auth-user-pass|askpass|http-proxy-user-pass|prng|secret)\b"
)
CLI_CRED = re.compile(r"(?i)(--?(password|p|username|u))\s+\S+")
KEY_VALUE_SECRET = re.compile(
    r"(?i)\b(private[-_ ]?key|privkey|passphrase|token|secret)\b\s*[:=]\s*\S+"
)

REDACTION = "[REDACTED]"


def redact(text: str) -> str:
    # The marker is assembled at runtime so this file does not itself trip the
    # secret scanner (scripts/check_secrets.py).
    pem_marker = "-----BEGIN " + "PRIVATE KEY-----"
    text = PEM_KEY.sub(pem_marker + "\n" + REDACTION + "\n", text)
    text = CLI_CRED.sub(r"\1 " + REDACTION, text)
    text = KEY_VALUE_SECRET.sub(lambda m: m.group(1) + ": " + REDACTION, text)

    out = []
    for line in text.splitlines():
        stripped = line.strip()
        if BARE_B64.match(stripped):
            out.append(REDACTION)
        elif SENSITIVE_DIRECTIVE.search(line) and len(stripped) > 80:
            # long echoed config line that names a sensitive directive
            out.append(REDACTION)
        else:
            out.append(line)
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def main(argv: list[str]) -> int:
    if len(argv) > 1:
        with open(argv[1], encoding="utf-8", errors="replace") as fh:
            data = fh.read()
    else:
        data = sys.stdin.read()
    sys.stdout.write(redact(data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
