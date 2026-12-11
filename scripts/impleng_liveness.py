#!/usr/bin/env python3
"""Liveness watchdog for implementation-engineer (:3060).

The server froze twice with all threads idle (a blocking MCP call on the
event loop thread took the whole HTTP layer down with it). systemd only
restarts on process exit, not on a hung-but-alive process, so an external
watchdog curls /health and restarts after 3 consecutive failures."""
import subprocess
import time

URL = "http://127.0.0.1:3060/health"
FAILS_NEEDED = 3


def main():
    fails = 0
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
            fails = 0
        else:
            fails += 1
            print(f"impl-eng liveness: fail {fails}/{FAILS_NEEDED}", flush=True)
            if fails >= FAILS_NEEDED:
                subprocess.run(["systemctl", "restart", "mcp-implementation-engineer"])
                print("impl-eng restarted by liveness watchdog", flush=True)
                fails = 0


if __name__ == "__main__":
    main()
