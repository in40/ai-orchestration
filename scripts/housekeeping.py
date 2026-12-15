#!/usr/bin/env python3
"""P8/P9 housekeeping (daily timer + called by disk-watchdog over threshold).

 * artifact retention: files in /var/www/artifacts belonging to tasks in a
   TERMINAL status for >= RETENTION_DAYS (default 30) are deleted; the task
   gets an activity line (URL stays in metadata — a 404 must be explainable,
   not silent). Live tasks are never touched.
 * selffix cleanup: rejected rows older than 30 days are deleted.
 * clone dirs from the P8 config list are temp-cleaned by the OS tmp policy;
   the baseline-B clone dir is listed here for disk-threshold cleanup only.
"""
import json
import os
import subprocess
import sys
import time

RETENTION_DAYS = int(os.environ.get("ARTIFACT_RETENTION_DAYS", "30"))
ART_DIR = os.environ.get("ARTIFACTS_DIR", "/var/www/artifacts")
CLONE_DIRS = ["/tmp/mcp-vibe-coding-git", "/tmp/prod-sync-"]  # P8 config list
PSQL = ["psql", "-h", "127.0.0.1", "-U", "postgres", "-d", "mcp_registry", "-tAc"]


def q(sql):
    return subprocess.run(PSQL + [sql], capture_output=True, text=True,
                          env={**os.environ,
                               "PGPASSWORD": os.environ.get("POSTGRES_PASSWORD", "postgres")})


def main():
    removed = 0
    res = q(f"""
        SELECT task_id FROM task_registry
        WHERE status IN ('done','failed','cancelled')
          AND GREATEST(completed_at, updated_at) < now() - interval '{RETENTION_DAYS} days'
    """)
    for tid in filter(None, res.stdout.split()):
        for suffix in (".apk", ".apk.zip"):
            f = os.path.join(ART_DIR, tid + suffix)
            if os.path.exists(f):
                os.remove(f)
                removed += 1
                ev = json.dumps([{"ts": time.time(), "event": "artifact_retired",
                                  "agent": "housekeeping",
                                  "detail": f"retention {RETENTION_DAYS}d: удалён "
                                            f"{os.path.basename(f)}, URL больше не отдаётся"}])
                q(f"UPDATE task_registry SET activity = COALESCE(activity,'[]'::jsonb) || '{ev}'::jsonb WHERE task_id='{tid}'")
    sf = q(f"DELETE FROM selffix WHERE status='rejected' AND ts < now() - interval '30 days' RETURNING id")
    n_sf = len([x for x in sf.stdout.split() if x.strip()])
    # disk-threshold mode: also purge old clone workdirs
    use = int(subprocess.run("df --output=pcent / | tail -1 | tr -dc 0-9",
                             shell=True, capture_output=True, text=True).stdout or 0)
    clones_purged = 0
    if use >= int(os.environ.get("DISK_CLEAN_THRESHOLD", "85")):
        import shutil
        for d in CLONE_DIRS:
            if os.path.isdir(d):
                shutil.rmtree(d, ignore_errors=True)
                clones_purged += 1
    # P11: static measure of silent except-pass sites in the hot files
    # (the nightly "how many and where" — runtime frequency needs
    # per-site logging, deliberately not added to the hot path).
    import re as _re
    hot = ["it-lead-mcp-server/it_lead_mcp_server/utils/task_assignment.py",
           "it-lead-mcp-server/it_lead_mcp_server/utils/products.py",
           "it-lead-mcp-server/it_lead_mcp_server/utils/task_storage.py",
           "scripts/deployment_warden.py"]
    base = "/root/qwen/base/"
    total = 0
    for f in hot:
        try:
            src = open(base + f, encoding="utf-8", errors="ignore").read()
            n = len(_re.findall(r"except[^\n]*:\s*\n\s*pass", src))
            total += n
            print(f"p11-except-pass {f}: {n}")
        except Exception as e:
            print(f"p11-except-pass {f}: measure failed {e}")
    print(f"p11-except-pass TOTAL: {total}")
    # P10: dead-table activity measurement (0 rows + 0 code readers for 30
    # days is the precondition for dropping async_tasks/tasks/tasks_trash)
    for tbl in ("async_tasks", "tasks", "tasks_trash"):
        cnt = q(f"SELECT count(*) FROM {tbl}").stdout.strip()
        print(f"p10-measure {tbl}: rows={cnt}")
    print(f"housekeeping: artifacts removed={removed}, selffix rejected deleted={n_sf}, "
          f"clone dirs purged={clones_purged} (disk {use}%)")
    return 0


sys.exit(main())
