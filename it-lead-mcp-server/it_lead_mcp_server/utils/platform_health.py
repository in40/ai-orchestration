"""P7: platform health — gate-service freshness and its reader.

The gates fail open by design, so a DEAD gate must be visible: this module
watches `services.last_seen` (heartbeat, written by the registry) and keeps
`platform_state` rows:

  gates_degraded      — list of gate roles whose registration is stale/missing
  registry_degraded   — the registry itself is unreachable (source, not gate)
  health_reader       — reader heartbeat (watchdog restarts a dead reader)

Transitions emit platform_degraded / platform_degraded_resolved (state in the
DB, survives an IT Lead restart). resolved clears ONLY source=gates_degraded
(clear-matrix, plan P3/P5). The reader runs under a supervisor: an exception
restarts the loop; a silent thread death is caught by the watchdog via the
heartbeat row (reader_dead).
"""
import json
import os
import socket
import threading
import time
import urllib.request

DEFAULT_GATE_ROLES = ("qa engineer", "security reviewer", "documentation")


def _env(name, default):
    v = os.environ.get(name)
    return (v if v not in (None, "") else default)


def gate_roles():
    return [r.strip().lower() for r in
            _env("PLATFORM_GATE_ROLES", ",".join(DEFAULT_GATE_ROLES)).split(",")
            if r.strip()]


def stale_seconds():
    return int(_env("PLATFORM_STALE_SECONDS", "300"))


def reader_interval():
    return int(_env("PLATFORM_READER_INTERVAL", "30"))


def set_state(conn, key, value):
    with conn.cursor() as c:
        if value is None:
            c.execute("DELETE FROM platform_state WHERE key=%s", (key,))
        else:
            c.execute(
                "INSERT INTO platform_state(key,value,updated_at) VALUES (%s,%s,now()) "
                "ON CONFLICT(key) DO UPDATE SET value=%s, updated_at=now()",
                (key, json.dumps(value), json.dumps(value)))
    conn.commit()


def get_state(conn, key):
    with conn.cursor() as c:
        c.execute("SELECT value FROM platform_state WHERE key=%s", (key,))
        row = c.fetchone()
    if not row:
        return None
    v = row[0]
    return json.loads(v) if isinstance(v, str) else v


def degraded_gates(services, now=None, roles=None, stale=None):
    """Pure: which gate roles are stale/missing. A role matches a service by
    substring of its name (same rule the gates use for lookup)."""
    now = now or time.time()
    roles = roles if roles is not None else gate_roles()
    stale = stale if stale is not None else stale_seconds()
    out = []
    for role in roles:
        recs = [s for s in services if isinstance(s, dict)
                and role in (s.get("name") or "").lower()]
        fresh = any(now - float(s.get("last_seen") or 0) <= stale for s in recs)
        if not fresh:
            out.append(role)
    return sorted(out)


def registry_alive(registry_url, timeout=3):
    """Registry has no guaranteed /health: try HTTP, fall back to TCP."""
    try:
        base = registry_url.rsplit("/mcp", 1)[0].rstrip("/")
        req = urllib.request.Request(base + "/health")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= r.status < 400
    except Exception:
        pass
    try:
        host = registry_url.split("//")[1].split("/")[0]
        h, _, port = host.partition(":")
        s = socket.create_connection((h, int(port or 3031)), timeout=timeout)
        s.close()
        return True
    except Exception:
        return False


class PlatformHealthMonitor:
    def __init__(self, registry_client, conn, registry_url):
        self._rc = registry_client
        self._conn = conn
        self._url = registry_url
        self._reader = None
        self._stop = threading.Event()

    def start(self):
        self._reader = threading.Thread(target=self._supervisor,
                                        daemon=True, name="platform-health")
        self._reader.start()

    def _supervisor(self):
        # P7: the reader is itself a single point for clearing gates_degraded,
        # so its life must be observed: exceptions restart it; a silent death
        # is caught via the heartbeat row by the watchdog below.
        threading.Thread(target=self._watchdog, daemon=True,
                         name="platform-health-watchdog").start()
        while not self._stop.is_set():
            try:
                self._loop()
            except Exception as e:
                import sys
                sys.stderr.write(f"platform_health reader crashed, restarting "
                                 f"in {reader_interval()}s: {e}\n")
                time.sleep(reader_interval())

    def _loop(self):
        while not self._stop.is_set():
            services = self._rc.list_services(use_cache=False)
            services = services.get("services") if isinstance(services, dict) else services
            now = time.time()
            deg = degraded_gates(services or [], now)
            prev = get_state(self._conn, "gates_degraded") or []
            if deg and deg != sorted(prev):
                set_state(self._conn, "gates_degraded", deg)
                print(f"⚠️ platform_degraded: {deg}", flush=True)
            elif not deg and prev:
                set_state(self._conn, "gates_degraded", None)
                print("✅ platform_degraded_resolved", flush=True)
            if registry_alive(self._url):
                set_state(self._conn, "registry_degraded", None)
            else:
                if not get_state(self._conn, "registry_degraded"):
                    set_state(self._conn, "registry_degraded",
                              {"since": now, "url": self._url})
                    print("⚠️ registry_degraded (source, not a slot flag)", flush=True)
            set_state(self._conn, "health_reader", {"ts": now})
            self._stop.wait(reader_interval())

    def _watchdog(self):
        while not self._stop.is_set():
            self._stop.wait(max(60, reader_interval() * 2))
            hb = get_state(self._conn, "health_reader") or {}
            if time.time() - float(hb.get("ts") or 0) > reader_interval() * 2:
                import sys
                sys.stderr.write("reader_dead: platform-health heartbeat is "
                                 "stale; supervisor restarts the reader\n")
                set_state(self._conn, "reader_dead", {"ts": time.time()})
                if self._reader and not self._reader.is_alive():
                    self._reader = threading.Thread(target=self._supervisor,
                                                    daemon=True, name="platform-health")
                    self._reader.start()


def is_fresh(service, now=None, stale=None):
    """Gate-lookup freshness filter (P7): a stale registration is 'not
    available' (skipped), never a pass."""
    now = now or time.time()
    stale = stale if stale is not None else stale_seconds()
    try:
        return now - float(service.get("last_seen") or 0) <= stale
    except (TypeError, ValueError):
        return False
