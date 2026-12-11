"""Background build jobs for `build_project`.

Why this exists: `build_project` used to run the whole opencode coder session
inside the HTTP handler and the caller (it-lead) waited on a single blocking
`requests` call with read timeout 3600. A legitimate long C++/NDK compile ran
past that hour, the caller died with 'Read timed out' and a live task was killed
at step 89 for no reason. The fix is not a bigger timeout: the tool now returns
a job id immediately, the build runs in a daemon thread of this service, and
the caller polls for status.

Contract (see MANIFEST task-1796909889496):
  start_build_job(args, worker) -> {"job_id": ..., "status": "started"}
  build_job_status(job_id)      -> {"status": running|done|failed|cancelled,
                                    "steps_count", "last_step",
                                    "files_changed", "mtime_newest",
                                    "error"?, "result"?}
The internal limit is BUILD_MAX_SECONDS from the environment (default 4 h);
when it is exceeded the job is aborted (serve session deleted + build children
killed) and marked failed, so a wedged build still cannot run forever.

No network and no threads are started at import time; everything is opt-in
through the functions below, which is what makes the module unit-testable.
"""
import json
import os
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path

# finished jobs are kept for a while so a slow caller can still read the result
JOB_RETENTION_SECONDS = 3 * 3600
# how often the progress sampler looks at the workspace / session
PROGRESS_INTERVAL_SECONDS = 10
# consecutive status polls that must fail before the caller gives up
DEFAULT_MISS_LIMIT = 3

DEFAULT_BUILD_MAX_SECONDS = 4 * 3600

_JOBS = {}            # job_id -> job dict
_LOCK = threading.RLock()


def build_max_seconds():
    """BUILD_MAX_SECONDS from .env (default 4 hours); never shorter than 60 s."""
    raw = os.environ.get("BUILD_MAX_SECONDS")
    if not raw:
        raw = os.environ.get("OPENCODE_BUILD_TIMEOUT")  # legacy name, still honoured
    try:
        return max(60, int(float(raw)))
    except (TypeError, ValueError):
        return DEFAULT_BUILD_MAX_SECONDS


# --------------------------------------------------------------------------
# workspace / session progress probes (best effort, never raise)
# --------------------------------------------------------------------------
def _skip_dir(name):
    return name in (".git", "node_modules", "__pycache__", ".venv", ".qa_venv",
                    ".pytest_cache", ".mypy_cache", "venv")


def tree_progress(ws, since=None):
    """(files_changed, mtime_newest) for a build workspace; (0, 0.0) if absent."""
    root = Path(ws) if ws else None
    if root is None or not root.is_dir():
        return 0, 0.0
    files, newest = 0, 0.0
    try:
        for dirpath, dirnames, filenames in os.walk(str(root)):
            dirnames[:] = [d for d in dirnames if not _skip_dir(d)]
            for fn in filenames:
                try:
                    st = os.stat(os.path.join(dirpath, fn))
                except OSError:
                    continue
                newest = max(newest, st.st_mtime)
                if since is None or st.st_mtime >= since - 1:
                    files += 1
    except Exception:
        return files, newest
    return files, newest


def session_progress(sid):
    """(steps_count, last_step) of an opencode serve session, or (None, '').

    Delegates to opencode_run so both copies of that module stay the single
    place that knows the serve HTTP API. Returns (None, '') when no serve is
    configured (CLI fallback) - the caller then keeps the workspace-derived
    progress it already has.
    """
    try:
        from .opencode_run import session_progress as _sp
    except Exception:
        return None, ""
    try:
        return _sp(sid)
    except Exception:
        return None, ""


# --------------------------------------------------------------------------
# job lifecycle
# --------------------------------------------------------------------------
def _kill_orphan_coder_procs(max_age_s: int = 1800):
    """Kill orphaned opencode-pty processes (ppid==1) older than max_age_s.

    CLI-fallback orphans outlive the session that spawned them and keep
    holding GPU/LLM connections and memory; a fresh job start sweeps them."""
    try:
        out = subprocess.run(["ps", "-eo", "pid,ppid,etimes,args"],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    killed = []
    for line in out.splitlines()[1:]:
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        pid, ppid, etimes, args = parts
        if "opencode-pty" in args and ppid == "1" and int(etimes) > max_age_s:
            try:
                os.kill(int(pid), 15)
                killed.append(pid)
            except Exception:
                pass
    return killed


def _prune_locked(now):
    stale = [jid for jid, j in _JOBS.items()
             if j["status"] != "running" and (now - (j["finished"] or j["started"])) > JOB_RETENTION_SECONDS]
    for jid in stale:
        _JOBS.pop(jid, None)


def start_build_job(arguments, worker, workspace=None):
    """Register a job and run `worker(arguments, job)` in a daemon thread.

    Returns the immediate response: {"job_id", "status": "started", "task_id"}.
    """
    arguments = dict(arguments or {})
    tid = str(arguments.get("task_id") or "unassigned")
    jid = f"build-{tid}-{uuid.uuid4().hex[:8]}"
    job = {
        "job_id": jid,
        "task_id": tid,
        "status": "running",
        "started": time.time(),
        "finished": None,
        "steps_count": 0,
        "last_step": "queued",
        "files_changed": 0,
        "mtime_newest": 0.0,
        "error": None,
        "result": None,
        "session": f"ses-build-{tid}",
        "ws": str(workspace) if workspace else "",
        "cancel": threading.Event(),
        "deadline": time.time() + build_max_seconds(),
        "max_seconds": build_max_seconds(),
    }
    with _LOCK:
        _prune_locked(job["started"])
        _JOBS[jid] = job
    threading.Thread(target=_run_job, args=(job, arguments, worker),
                     name=f"build-job-{jid}", daemon=True).start()
    threading.Thread(target=_monitor_job, args=(job,),
                     name=f"build-job-mon-{jid}", daemon=True).start()
    return {"job_id": jid, "status": "started", "task_id": tid}


def _set_final(job, status, error=None, result=None):
    with _LOCK:
        if job["status"] != "running":
            return False
        job["status"] = status
        job["finished"] = time.time()
        if error:
            job["error"] = str(error)[:600]
        if result is not None:
            job["result"] = result
        job["last_step"] = status
    # persist the terminal state: a lost/degraded status response must not
    # orphan a finished job (the poller fell back to the serve probe and
    # waited on a session whose turn had already ended with need_info)
    try:
        ws = job.get("ws") or ""
        if ws:
            p = Path(ws) / ".build-result.json"
            p.write_text(json.dumps({
                "job_id": job["job_id"], "status": status,
                "error": job.get("error"), "result": job.get("result"),
                "finished": job["finished"]}), encoding="utf-8")
    except Exception:
        pass
    return True


def _run_job(job, arguments, worker):
    """Job thread: run the build, then record the terminal state."""
    try:
        out = worker(arguments, job)
    except Exception as e:                      # a crash is a failed build
        _set_final(job, job.get("forced_status") or "failed", f"{type(e).__name__}: {e}")
        return
    # An abort sets the cancel event and the worker unwinds with an error of its
    # own; the abort's verdict (cancelled, or failed on a BUILD_MAX_SECONDS
    # timeout) is the one that counts, so it wins over the unwind message.
    forced = job.get("forced_status") if job["cancel"].is_set() else None
    if forced:
        _set_final(job, forced, job.get("forced_error"), result=out)
        return
    if isinstance(out, dict) and out.get("error"):
        _set_final(job, "failed", out["error"], result=out)
        return
    _set_final(job, "done", result=out if out is not None else {})


def _monitor_job(job, interval=None):
    """Sample workspace/session progress; enforce BUILD_MAX_SECONDS.

    Runs in its own thread so a wedged build (no HTTP response, no exception)
    still gets a terminal state instead of living forever.
    """
    interval = interval or PROGRESS_INTERVAL_SECONDS
    while True:
        if job["cancel"].wait(interval):
            return
        with _LOCK:
            if job["status"] != "running":
                return
        if time.time() > job["deadline"]:
            abort_build_job(job["job_id"],
                            reason=f"BUILD_MAX_SECONDS ({job['max_seconds']}s) exceeded",
                            status="failed")
            return
        try:
            files, newest = tree_progress(job["ws"], job["started"])
            steps, last = session_progress(job["session"])
        except Exception:
            return
        with _LOCK:
            if job["status"] != "running":
                return
            job["files_changed"] = files
            job["mtime_newest"] = newest
            if steps is not None:
                job["steps_count"] = steps
            if last:
                job["last_step"] = last


def build_job_status(job_id):
    """Status snapshot for GET /build/{job_id}; None when the job is unknown."""
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return None
        out = {"job_id": job["job_id"], "task_id": job["task_id"],
               "status": job["status"], "steps_count": job["steps_count"],
               "last_step": job["last_step"], "files_changed": job["files_changed"],
               "mtime_newest": job["mtime_newest"], "session": job["session"],
               "started": job["started"], "elapsed": round(
                   (job["finished"] or time.time()) - job["started"], 1)}
        if job["error"]:
            out["error"] = job["error"]
        if job["result"] is not None:
            # a failed build still carries its payload (need_info, partial
            # output): the caller unwinds exactly as it did on the synchronous
            # response instead of losing the coder's last words
            out["result"] = job["result"]
        return out


def running_job_for_task(task_id):
    """The running job of a task, or None."""
    with _LOCK:
        for job in _JOBS.values():
            if job["task_id"] == str(task_id) and job["status"] == "running":
                return job
    return None


def kill_build_children(ws):
    """SIGKILL processes whose command line references the build workspace.

    Deleting the serve session stops the agent, but a compile it already
    spawned (ninja/gradle/cc1plus) keeps running as an orphan and holds the
    toolchain slot. The workspace path is unique per task, so the match cannot
    hit unrelated processes; this service's own command line never contains it.
    """
    if not ws:
        return 0
    killed = 0
    me = os.getpid()
    try:
        pids = os.listdir("/proc")
    except OSError:
        return 0
    for entry in pids:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == me:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode("utf-8", "ignore")
        except OSError:
            continue
        if str(ws) not in cmd:
            continue
        try:
            os.kill(pid, signal.SIGKILL)
            killed += 1
        except OSError:
            pass
    return killed


def abort_build_job(job_id, reason="aborted by operator", status="cancelled"):
    """Mark a job cancelled, drop its serve session and kill its build children.

    `status` is 'cancelled' for an operator abort and 'failed' when the service
    stops a build that blew past BUILD_MAX_SECONDS: a timeout is a failure the
    pipeline must report, not a cancellation nobody asked for.
    """
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return None
        if job["status"] != "running":
            return job
        job["forced_status"] = status
        job["forced_error"] = reason
        job["cancel"].set()
    ws = job["ws"]
    sid = job["session"]
    try:
        from .opencode_run import abort_session
        abort_session(sid)
    except Exception:
        pass
    try:
        kill_build_children(ws)
    except Exception:
        pass
    _set_final(job, status, reason)
    return job


def abort_build_jobs_for_task(task_id):
    """Cancel every running job of a task. Returns how many were cancelled."""
    job = running_job_for_task(task_id)
    return 1 if job and abort_build_job(job["job_id"]) else 0


def reset_build_jobs():
    """Test hook: forget all jobs."""
    with _LOCK:
        for job in _JOBS.values():
            job["cancel"].set()
        _JOBS.clear()


def job_count():
    with _LOCK:
        return len(_JOBS)
