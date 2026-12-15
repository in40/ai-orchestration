#!/usr/bin/env python3
"""Liveness watchdog for implementation-engineer (:3060).

The server froze twice with all threads idle (a blocking MCP call on the
event loop thread took the whole HTTP layer down with it). systemd only
restarts on process exit, not on a hung-but-alive process, so an external
watchdog curls /health and restarts after 3 consecutive failures.

P9c (task-aichat-v3-001, 2026-12-14): a restart killed a LIVE resume_build —
the watchdog could not tell "hung" from "busy with a blocking build call"
(both freeze /health). Before restarting it now asks opencode serve whether
any session is active: busy -> skip (the build is real work, the it-lead
stall-watchdog owns stuck sessions); busy for > BUSY_MAX seconds -> restart
anyway (an orphaned active session means the service really is dead).
"""
import os
import subprocess
import time

import requests

URL = "http://127.0.0.1:3060/health"
FAILS_NEEDED = 3
BUSY_MAX = 7200  # a busy skip may not shield a dead service for longer


def serve_busy():
    """True when opencode serve reports active sessions (a build is running)."""
    url = (os.environ.get("OPENCODE_SERVE_URL") or "").rstrip("/")
    pw = os.environ.get("OPENCODE_SERVE_PASSWORD") or ""
    if not url or not pw:
        return False
    try:
        r = requests.get(url + "/api/session/active",
                         auth=("opencode", pw), timeout=5)
        return bool(r.json().get("data"))
    except Exception:
        return False


def main():
    fails = 0
    busy_since = 0.0
    while True:
        time.sleep(60)
        try:
            r = subprocess.run(["curl", "-s", "-m", "5", "-o", "/dev/null",
                                "-w", "%{http_code}", URL],
                               capture_output=True, text=True, timeout=10)
            ok = r.stdout.strip() == "200"
        except Exception:
            ok = False
        if ok:
            fails, busy_since = 0, 0.0
            continue
        fails += 1
        print(f"impl-eng liveness: fail {fails}/{FAILS_NEEDED}", flush=True)
        if fails < FAILS_NEEDED:
            continue
        if serve_busy():
            if not busy_since:
                busy_since = time.time()
            if time.time() - busy_since < BUSY_MAX:
                print("impl-eng liveness: restart SKIPPED — build session "
                      "active (hung HTTP layer is a known side effect of a "
                      "blocking build call; stall-watch owns real hangs)",
                      flush=True)
                continue
            print(f"impl-eng liveness: busy > {BUSY_MAX}s and /health still "
                  f"dead — orphaned session, restarting anyway", flush=True)
        subprocess.run(["systemctl", "restart", "mcp-implementation-engineer"])
        print("impl-eng restarted by liveness watchdog", flush=True)
        fails, busy_since = 0, 0.0


if __name__ == "__main__":
    main()
