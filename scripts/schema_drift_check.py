#!/usr/bin/env python3
"""P2 weekly drift check: live PG CHECK == TASK_STATUSES from the repo.

The repo constant is the single source of truth; production must be migrated
ONLY by restarting the service (which rebuilds the constraint). A manual
ALTER at 3am shows up here as a red run. Exit 1 + journald line on drift.
"""
import os
import subprocess
import sys

sys.path.insert(0, "/root/qwen/base/it-lead-mcp-server")
from it_lead_mcp_server.utils.task_storage import TASK_STATUSES  # noqa: E402

env = dict(os.environ, PGPASSWORD=os.environ.get("POSTGRES_PASSWORD", "postgres"))
out = subprocess.run(
    ["psql", "-h", "127.0.0.1", "-U", "postgres", "-d", "mcp_registry", "-tAc",
     "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
     "WHERE conrelid='task_registry'::regclass "
     "AND conname='task_registry_status_check'"],
    capture_output=True, text=True, env=env).stdout
live = set(x for x in __import__("re").findall(r"'([a-z_]+)'", out))
drift = live ^ set(TASK_STATUSES)
if drift:
    sys.stderr.write(f"SCHEMA_DRIFT: {sorted(drift)}\n")
    sys.exit(1)
print(f"schema ok: {len(live)} statuses")
