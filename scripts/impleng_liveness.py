#!/usr/bin/env python3
"""Liveness watchdog for implementation-engineer (:3060).

The server froze twice with all threads idle (a blocking MCP call on the
event loop thread took the whole HTTP layer down with it). systemd only
restarts on process exit, not on a hung-but-alive process, so an external
watchdog curls /health and restarts after 3 consecutive failures.

P9c: before restarting it asks opencode serve whether a build session is
active: busy -> skip (real work; the it-lead stall-watchdog owns stuck
sessions); busy for > BUSY_MAX seconds -> restart anyway (orphan).

B9 (15.12): under memory thrashing BOTH /health and serve go unresponsive,
and serve_busy() used to answer "not busy" on any error - the watchdog then
killed a live build (task-aichat-attach-001). Now: serve_busy retries with a
generous timeout and answers "unknown" on total failure; "unknown" while a
build is fresh in the DB means DO NOT RESTART (thrash, not hang) and sets
platform_state.coder_thrashing. Also watches serve RSS: over
SERVE_RSS_MAX_MB sets platform_state.serve_memory_high (the 7.4 GB / 11-day
leak) - the operator restarts serve in a window without active builds.
"""
import os
import subprocess
import time

import requests

URL = "http://127.0.0.1:3060/health"
FAILS_NEEDED = 3
BUSY_MAX = 7200
SERVE_RSS_MAX_MB = int(os.environ.get("SERVE_RSS_MAX_MB", "4096"))


def _db():
    import psycopg2
    # 17.12: PG moved off the pipeline host to .187 - the hardcoded loopback
    # made every watchdog write fail after the migration. Read the same .env
    # the services use (unit does not source it).
    try:
        with open(os.path.join(os.environ.get("BASE_DIR", "/root/qwen/base"), ".env")) as _e:
            for _l in _e:
                _l = _l.strip()
                if _l and not _l.startswith("#") and "=" in _l:
                    _k, _v = _l.split("=", 1)
                    os.environ.setdefault(_k, _v)
    except OSError as _e_e:
        print(f"⚠️ watchdog .env load: {_e_e}", flush=True)
    return psycopg2.connect(host=os.environ.get("POSTGRES_HOST", "127.0.0.1"),
                            port=int(os.environ.get("POSTGRES_PORT", "5432")),
                            database="mcp_registry",
                            user="postgres",
                            password=os.environ.get("POSTGRES_PASSWORD", "postgres"))


def set_state(key, value):
    try:
        c = _db()
        with c.cursor() as cur:
            if value is None:
                cur.execute("DELETE FROM platform_state WHERE key=%s", (key,))
            else:
                import json as _j
                cur.execute(
                    "INSERT INTO platform_state(key,value,updated_at) VALUES (%s,%s,now()) "
                    "ON CONFLICT(key) DO UPDATE SET value=%s, updated_at=now()",
                    (key, _j.dumps(value), _j.dumps(value)))
        c.commit()
        c.close()
    except Exception as e:
        print(f"platform_state write failed ({key}): {e}", flush=True)


def serve_busy():
    """True / False / 'unknown' (B9: unreachable is NOT 'free')."""
    url = (os.environ.get("OPENCODE_SERVE_URL") or "").rstrip("/")
    pw = os.environ.get("OPENCODE_SERVE_PASSWORD") or ""
    if not url or not pw:
        return False
    for i in range(3):
        try:
            r = requests.get(url + "/api/session/active",
                             auth=("opencode", pw), timeout=20)
            return bool(r.json().get("data"))
        except Exception:
            time.sleep(5)
    return "unknown"


def fresh_build_activity():
    """True if any task shows build activity within ~10 minutes."""
    try:
        c = _db()
        cur = c.cursor()
        cur.execute("SELECT count(*) FROM task_registry "
                    "WHERE updated_at > now() - interval '10 minutes' "
                    "AND status IN ('in_progress','queued','requirements_collection')")
        n = cur.fetchone()[0]
        c.close()
        return n > 0
    except Exception:
        return True  # DB unreadable -> act conservatively: do not restart


def serve_rss_mb():
    total = 0
    pids = subprocess.run(["pgrep", "-f", "opencode serve"],
                          capture_output=True, text=True).stdout.split()
    for pid in pids:
        try:
            with open(f"/proc/{pid}/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        total += int(line.split()[1]) // 1024
                        break
        except Exception:
            continue
    return total


def main():
    fails = 0
    busy_since = 0.0
    while True:
        time.sleep(60)
        # B9: serve memory watchdog (leak guard; restart is the operator's
        # call in a window without active builds)
        try:
            rss = serve_rss_mb()
            if rss > SERVE_RSS_MAX_MB:
                set_state("serve_memory_high", {"rss_mb": rss, "ts": time.time()})
                print(f"serve RSS {rss} MB > {SERVE_RSS_MAX_MB} — плановый "
                      "рестарт serve в окне без сборок", flush=True)
            else:
                set_state("serve_memory_high", None)
        except Exception as e:
            print(f"serve RSS check failed: {e}", flush=True)

        try:
            r = subprocess.run(["curl", "-s", "-m", "5", "-o", "/dev/null",
                                "-w", "%{http_code}", URL],
                               capture_output=True, text=True, timeout=10)
            ok = r.stdout.strip() == "200"
        except Exception:
            ok = False
        if ok:
            fails, busy_since = 0, 0.0
            set_state("coder_thrashing", None)
            continue
        fails += 1
        print(f"impl-eng liveness: fail {fails}/{FAILS_NEEDED}", flush=True)
        if fails < FAILS_NEEDED:
            continue
        busy = serve_busy()
        if busy == "unknown" and fresh_build_activity():
            set_state("coder_thrashing", {"ts": time.time(),
                                          "note": "health и serve молчат при "
                                                  "свежих build-событиях — "
                                                  "похоже на thrashing, не вешаем"})
            print("impl-eng liveness: restart SKIPPED — serve недоступен, но "
                  "сборки свежи (B9: thrash ≠ hang); coder_thrashing помечен",
                  flush=True)
            fails = FAILS_NEEDED - 1  # stay hot, recheck next cycle
            continue
        if busy is True:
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
