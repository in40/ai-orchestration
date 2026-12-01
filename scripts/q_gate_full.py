#!/usr/bin/env python3
"""Dump FULL detail of last N qa_gate events for this task."""
import json, sys, psycopg2

env = {}
with open("/root/qwen/base/.env") as f:
    for line in f:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k] = v.strip().strip('"').strip("'")

conn = psycopg2.connect(
    host=env.get("POSTGRES_HOST", "localhost"),
    port=int(env.get("POSTGRES_PORT", "5432")),
    dbname=env.get("POSTGRES_DB"),
    user=env.get("POSTGRES_USER"),
    password=env.get("POSTGRES_PASSWORD"),
)
cur = conn.cursor()
cur.execute("select activity from task_registry where task_id=%s", ("task-1796129250634",))
row = cur.fetchone()
acts = row[0]
if isinstance(acts, str):
    acts = json.loads(acts)
n = int(sys.argv[1]) if len(sys.argv) > 1 else 1
gates = [a for a in acts if a.get("event") == "qa_gate"]
for a in gates[-n:]:
    print("=" * 30, a.get("ts"))
    print(a.get("detail"))
conn.close()
