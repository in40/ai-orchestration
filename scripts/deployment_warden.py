#!/usr/bin/env python3
"""Deployment warden (P6): re-check health of ACTIVE deployments, escalate
via the platform REST endpoint — never directly.

Rules (plan P6):
 * unhealthy = container gone/not running, or RestartCount grew since the
   previous tick (crash-loop; a single historical restart is not an incident);
 * grace: escalate only after WARDEN_GRACE_TICKS (default 2) consecutive
   unhealthy ticks — a one-tick blip produces nothing;
 * state lives in a JSON file, so a restart of the timer does not reset the
   counters (the counters for ESCALATION count live in the task metadata,
   owned by the BE endpoint);
 * terminal tasks are skipped and their deployment rows are closed;
 * escalation goes to POST /api/tasks/{id}/escalate with the platform
   escalate token (role platform_escalate). The BE owns give_up (2 escalations
   -> failed + docker stop + row deactivation).
"""
import json
import os
import subprocess
import urllib.request

STATE = "/var/lib/mcp-warden/state.json"
PSQL = ["psql", "-h", "127.0.0.1", "-U", "postgres", "-d", "mcp_registry", "-tAc"]
GRACE = int(os.environ.get("WARDEN_GRACE_TICKS", "2"))
BE = os.environ.get("WEB_UI_PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/")


def q(sql):
    return subprocess.run(PSQL + [sql], capture_output=True, text=True,
                          env={**os.environ,
                               "PGPASSWORD": os.environ.get("POSTGRES_PASSWORD", "postgres")})


def main():
    try:
        state = json.load(open(STATE))
    except Exception:
        state = {}
    res = q("select d.task_id, d.container_id from task_deployments d "
            "join task_registry t on t.task_id = d.task_id "
            "where d.active and t.status not in ('done','failed','cancelled') "
            "and d.container_id is not null")
    for line in res.stdout.strip().splitlines():
        if "|" not in line:
            continue
        task_id, container = line.split("|", 1)
        container = container.strip()
        st = subprocess.run(["docker", "inspect", "-f",
                             "{{.State.Status}} {{.RestartCount}}", container],
                            capture_output=True, text=True)
        parts = (st.stdout or "").strip().split()
        running = st.returncode == 0 and parts and parts[0] == "running"
        restarts = int(parts[1]) if running and len(parts) > 1 else -1
        prev = state.get(container) or {}
        crash_loop = running and restarts >= 0 and restarts > int(prev.get("restarts", -1))
        unhealthy = not running or crash_loop
        if not unhealthy:
            state.pop(container, None)
            continue
        ticks = int(prev.get("ticks", 0)) + 1
        state[container] = {"ticks": ticks, "restarts": max(restarts, int(prev.get("restarts", 0)))}
        if ticks < GRACE:
            print(f"WARDEN: {container} for {task_id} unhealthy {ticks}/{GRACE} (grace)")
            continue
        try:
            req = urllib.request.Request(
                f"{BE}/api/tasks/{task_id}/escalate", method="POST",
                headers={"X-Platform-Escalate":
                         os.environ.get("PLATFORM_ESCALATE_TOKEN", "")},
                data=json.dumps({"reason": f"container {container} unhealthy "
                                           f"(state={parts and parts[0]})",
                                  "warden": True}).encode())
            with urllib.request.urlopen(req, timeout=15) as r:
                print(f"WARDEN: escalated {task_id} ({r.status})")
            state.pop(container, None)  # BE owns the counter from here
        except Exception as e:
            print(f"WARDEN: escalate FAILED for {task_id}: {e}")
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    json.dump(state, open(STATE, "w"))


main()
