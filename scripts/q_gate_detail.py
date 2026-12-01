#!/usr/bin/env python3
"""Print full qa_gate activity details + task row for this task."""
import json, psycopg2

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
cur.execute("select * from task_registry where task_id=%s", ("task-1796129250634",))
cols = [d[0] for d in cur.description]
row = cur.fetchone()
d = dict(zip(cols, row))
acts = d.pop("activity", None)
for k, v in d.items():
    s = str(v)
    print(f"{k}: {s[:200]}")
if isinstance(acts, str):
    acts = json.loads(acts)
for a in acts or []:
    if a.get("event") in ("qa_gate", "validate_artifact", "smoke_run",
                          "artifact_published", "binary_artifact", "gates_result"):
        print("=" * 20, a.get("ts"), a.get("event"))
        print(a.get("detail"))
conn.close()
