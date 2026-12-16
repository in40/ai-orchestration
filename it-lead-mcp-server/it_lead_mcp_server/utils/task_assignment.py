"""
Task Assignment Module for IT Lead MCP Server - FIXED VERSION
Handles intelligent task routing and forwarding to specialized agents
Uses background threads for async task polling

ARCHITECTURE NOTE:
This module uses the MCP Registry Client to discover agent endpoints via MCP protocol.
It communicates with the central MCP Registry Server (port 3031) via HTTP POST to /mcp,
following proper MCP architecture - NOT direct database access.
"""
from pathlib import Path
import json
import os
import shlex
import time
import tempfile
import traceback
import requests  # Use sync HTTP client to match existing server handler pattern
import re
import threading  # Added for background polling
import contextlib

# How many tasks may run their heavy phase (build + gates) at once. One build
# spawns an opencode serve/CLI pair and a QA smoke on a two-core host: with
# several at once they starve each other and the slowest one gets blamed by the
# stall watchdog. Queued tasks wait in 'queued', they are not lost.
try:
    PIPELINE_SLOTS = max(1, int(os.environ.get("MAX_CONCURRENT_TASKS", "2") or 2))
except ValueError:
    PIPELINE_SLOTS = 2
_PIPELINE_SEM = threading.BoundedSemaphore(PIPELINE_SLOTS)
# smoke-children (test-*) spawned by a running task run on their own mini-slot:
# the parent waits for the child's result, so making the child queue behind the
# parent's own slot deadlocks the pair (the 'stuck coder turn' of 2026-12-11)
_CHILD_SEM = threading.BoundedSemaphore(1)

# Starved timer: how long a task may wait for a slot before it is declared
# dead - and ONLY for tasks whose work already started (a build_project/rework
# step in the activity: that run hung and the wait is a real loss). A task
# that merely waits for a slot has lost nothing and waits without a limit; it
# logs 'slot_waiting' every SLOT_WAIT_LOG_SECONDS for observability. Read at
# call time so tests and ops can tune them.
SLOT_STARVE_SECONDS = float(os.environ.get("SLOT_STARVE_SECONDS", "900") or 900)
SLOT_WAIT_LOG_SECONDS = float(os.environ.get("SLOT_WAIT_LOG_SECONDS", "1800") or 1800)

# Build transport knobs, read at call time so ops (and tests) can retune them
# without a restart. A build is a JOB now, not a blocking HTTP call: the coder
# returns a job_id and the pipeline polls, so the only real limit is how long a
# legitimate compile may take (BUILD_MAX_SECONDS, default 4 h) - not the read
# timeout of one request that used to kill live work at the hour mark.
_BUILD_JOB_CAPS = {}      # coder endpoint -> supports build_status?


def _build_poll_seconds():
    try:
        return max(1.0, float(os.environ.get("BUILD_POLL_SECONDS", "30") or 30))
    except ValueError:
        return 30.0


def _build_quiet_log_seconds():
    try:
        return max(30.0, float(os.environ.get("BUILD_QUIET_LOG_SECONDS", "300") or 300))
    except ValueError:
        return 300.0


def _build_max_seconds():
    try:
        raw = os.environ.get("BUILD_MAX_SECONDS") or os.environ.get("OPENCODE_BUILD_TIMEOUT")
        return max(60, int(float(raw or 4 * 3600)))
    except (TypeError, ValueError):
        return 4 * 3600
SLOT_POLL_SECONDS = float(os.environ.get("SLOT_POLL_SECONDS", "60") or 60)


class SlotRefused(RuntimeError):
    """P5: slot acquisition refused (platform stop / fail-closed read)."""


class StatusWriteFailed(RuntimeError):
    """P1: the status row could not be written twice — the step must
    stop instead of continuing with a stale status in the DB."""


class SlotSuperseded(RuntimeError):
    """A queued run was replaced by a newer submission/restart of the same
    task: the stale waiter must exit quietly - the new run owns the task."""


# --- FIFO slot queue helpers (module-level: they must work on any object
# that borrows _task_slot, like the slot tests' mock managers) ---------------
def _slot_cond(mgr):
    """Lazily created FIFO wait queue (condition + ordered waiter list)."""
    cond = getattr(mgr, "_slot_qcond", None)
    if cond is None:
        cond = mgr._slot_qcond = threading.Condition(threading.Lock())
        mgr._slot_q = []
    return cond


def _slot_head_locked(mgr):
    """First live waiter; caller holds the condition lock. Purges leading
    superseded entries so a dead waiter cannot block the whole queue."""
    q = getattr(mgr, "_slot_q", [])
    while q and q[0].get("superseded"):
        q.pop(0)
    return q[0] if q else None


def _slot_drop(mgr, entry):
    cond = _slot_cond(mgr)
    with cond:
        if entry in mgr._slot_q:
            mgr._slot_q.remove(entry)
        cond.notify_all()  # the head may have changed


def _slot_wake(mgr):
    """A permit was returned: let the head waiter pick it up."""
    cond = getattr(mgr, "_slot_qcond", None)
    if cond is None:
        return
    with cond:
        cond.notify_all()


# Activity events proving the build actually started. One source of truth for
# the slot-starve rule (_slot_work_started) and the stall watchdog: a task with
# none of these after its last restart/assign is merely queued, not hung.
BUILD_STARTED_EVENTS = {"build_project", "build_resumed", "rework_requested",
                        "rework_in_progress", "rework_started"}
# Events that (re)open a run: everything before the last one belongs to an
# earlier attempt and says nothing about the current wait for a slot.
BUILD_RESET_EVENTS = {"restarted", "assigned", "task_assigned", "assign"}


def _build_not_started(md, last_step_ts, ws_newest_ts):
    """True when the task's build has not begun - it is only queued for a slot
    (or was just restarted and has not reached the build yet), so silence is
    normal waiting, never a hang. Two tells, either is enough:

    * no liveness signal at all: no agent step was passed AND the workspace
      does not exist yet (ws_newest_ts is None) - nothing could have run;
    * the activity log is available and holds no build/rework event after the
      last restart/assign: the current run has not reached the build stage.
      An empty log counts the same way - nothing happened.

    When no activity log is passed at all the caller has no evidence either
    way (pure-decision callers, e.g. unit tests): 'not started' is not
    claimed and the classic two-signal rule decides."""
    if not last_step_ts and ws_newest_ts is None:
        return True
    acts = md.get("activity") if isinstance(md, dict) else None
    if not isinstance(acts, list):
        return False
    reset_at = -1
    for i, a in enumerate(acts):
        ev = a.get("event") if isinstance(a, dict) else str(a)
        if ev in BUILD_RESET_EVENTS:
            reset_at = i
    for a in acts[reset_at + 1:]:
        ev = a.get("event") if isinstance(a, dict) else str(a)
        if ev in BUILD_STARTED_EVENTS:
            return False
    return True


def _last_agent_step_ts(acts):
    """Newest 'agent_step' timestamp of the activity log, or None when the
    coder never passed a step. This - not the pipeline heartbeat - is the step
    liveness signal: a build thread stuck in a long HTTP call keeps last_beat
    fresh while the coder is dead (flux2: 0 steps, watchdog silent)."""
    newest = None
    for a in acts or []:
        if not isinstance(a, dict) or a.get("event") != "agent_step":
            continue
        try:
            ts = float(a.get("ts"))
        except (TypeError, ValueError):
            continue
        if newest is None or ts > newest:
            newest = ts
    return newest


def _run_started_ts(acts):
    """Timestamp of the build/rework event that opened the CURRENT run (the
    last one after the last restart/assign), or None when the run has not
    reached the build stage. Used to floor the liveness signals: entries and
    workspace files left by an earlier attempt say nothing about this one, so
    a task restarted a minute ago must not be cut for the old silence."""
    reset_at = -1
    for i, a in enumerate(acts or []):
        ev = a.get("event") if isinstance(a, dict) else str(a)
        if ev in BUILD_RESET_EVENTS:
            reset_at = i
    start = None
    for a in list(acts or [])[reset_at + 1:]:
        if not isinstance(a, dict) or a.get("event") not in BUILD_STARTED_EVENTS:
            continue
        try:
            ts = float(a.get("ts"))
        except (TypeError, ValueError):
            continue
        if start is None or ts > start:
            start = ts
    return start


def _stall_signals(md, ws_newest_ts):
    """The two liveness signals the watchdog decides on, derived from the
    activity log and the workspace - the heartbeat is deliberately ignored.

    * last_step_ts: newest agent_step of the current run; when the run has
      produced no step at all, the moment it started. 'No steps ever' is not
      'just now': measuring it from now would make a build that never emitted
      a step look permanently alive (exactly the flux2 blind spot).
    * ws_newest_ts: newest workspace mtime, floored at the run start.
    """
    acts = md.get("activity") if isinstance(md, dict) else None
    if not isinstance(acts, list):
        acts = []
    run_start = _run_started_ts(acts)
    step_ts = _last_agent_step_ts(acts)
    if run_start:
        step_ts = run_start if step_ts is None else max(step_ts, run_start)
        if ws_newest_ts:
            ws_newest_ts = max(float(ws_newest_ts), run_start)
    return step_ts, ws_newest_ts


def _slot_work_started(mgr, task_id):
    """True if the task already had a build/rework step: work was in
    progress and hung, so the starved timer applies to its slot wait.
    A task that never started a build only waits - it waits without a
    limit. Any doubt (no storage, unreadable log) counts as 'not
    started': waiting is the safe error, starving is not."""
    try:
        acts = mgr.task_storage.get_task_activity(task_id) \
            if mgr.task_storage else []
    except Exception:
        return False
    started = BUILD_STARTED_EVENTS
    for a in acts or []:
        ev = a.get("event") if isinstance(a, dict) else str(a)
        if ev in started:
            return True
    return False


def _slot_wait_for_turn(mgr, task_id, entry):
    """Block until this entry is at the head of the FIFO queue and has
    taken a permit. The 'queued' status and the queued_slot event say
    honestly why the task waits."""
    cond = _slot_cond(mgr)
    with cond:
        pos = sum(1 for e in mgr._slot_q if not e.get("superseded"))
    mgr._update_task_status(
        task_id, "queued",
        f"ждёт слот: одновременно выполняется не более {PIPELINE_SLOTS} "
        f"(MAX_CONCURRENT_TASKS)")
    mgr._log_activity(task_id, "queued_slot", agent="it-lead",
                      detail=f"активных уже {PIPELINE_SLOTS} - жду освобождения "
                             f"(позиция в очереди: {max(pos, 1)})")
    work_started = None
    last_wait_log = 0.0
    while True:
        with cond:
            if entry.get("superseded"):
                raise SlotSuperseded(
                    f"{task_id}: место в очереди слотов занято более новой подачей")
            if _slot_head_locked(mgr) is entry and \
                    _PIPELINE_SEM.acquire(blocking=False):
                if entry in mgr._slot_q:
                    mgr._slot_q.remove(entry)
                return
            cond.wait(timeout=SLOT_POLL_SECONDS)
        waited = time.time() - entry["t0"]
        if work_started is None:
            work_started = _slot_work_started(mgr, task_id)
        if work_started and waited > SLOT_STARVE_SECONDS:
            mgr._log_activity(
                task_id, "slot_starved", agent="it-lead",
                detail=f"слот не освободился за {int(waited // 60)} мин - "
                       "владелец, похоже, мёртв; задача возвращена в "
                       "needs_revision, перезапусти её")
            mgr._update_task_status(
                task_id, "needs_revision",
                f"не получила слот за {int(waited // 60)} мин")
            raise RuntimeError("pipeline slot starved")
        if not work_started and waited - last_wait_log >= SLOT_WAIT_LOG_SECONDS:
            last_wait_log = waited
            mgr._log_activity(
                task_id, "slot_waiting", agent="it-lead",
                detail=f"ждёт слота {int(waited)} с - сборка ещё не "
                       "начиналась, ничего не потеряно, жду без ограничения "
                       "времени")

# Stall watchdog: minutes of total silence (no agent steps AND no workspace
# file edits) after which a build is declared dead and auto-restarted. Read
# at call time from the environment (.env), so ops can tune it without a code
# change; 10 minutes is the default.
STALL_KILL_MINUTES_DEFAULT = 10


def _stall_kill_minutes():
    try:
        return max(1, int(os.environ.get("STALL_KILL_MINUTES",
                                         STALL_KILL_MINUTES_DEFAULT)
                          or STALL_KILL_MINUTES_DEFAULT))
    except ValueError:
        return STALL_KILL_MINUTES_DEFAULT
from typing import Dict, List, Any, Optional
from .task_routing_engine import TaskRoutingEngine, RoutingDecision
from .llm_task_planner import LLMTaskPlanner
from . import repo_context as _rc
from .mcp_registry_client import McpRegistryClient  # NEW: MCP protocol-based registry client
from .env_helpers import results_repo_url
from ..utils.titles import human_title

_BASE_DIR = os.environ.get("BASE_DIR") or str(Path(__file__).resolve().parents[3])


# --------------------------------------------------------------------------
# Run-contract gate
#
# The planning agent (opencode-agents/contract-planner.md) returns a JSON
# contract {install, run, cwd, ...} which is cached in /tmp/qa-contracts/<task>.json
# and then executed AS IS. A contract that names a path which does not exist,
# sweeps a whole legacy test directory, or forgets a dependency the tests import
# makes a perfectly valid coder artifact fail - and the coder used to be sent to
# rewrite code that was never broken. Everything below decides, BEFORE anyone is
# blamed, whether the CONTRACT is at fault rather than the code.
# --------------------------------------------------------------------------

# Auto-replans of a broken contract. Beyond this the planner is out of chances
# and the task goes to needs_revision with an honest reason - not to a rework.
MAX_CONTRACT_REPLANS = 2

# Reference lines that mean "the contract is broken", not "the code is broken".
CONTRACT_BUG_MARKERS = (
    "file or directory not found",   # pytest usage error (exit 2)
    "no tests ran",                  # pytest exit 5: nothing was collected
    "exit code 2",                   # usage error from the runner itself
    "modulenotfounderror",           # install did not provide what tests import
    "importerror: no module named",
)

# A test that was collected and then failed: the contract did its job here, so
# whatever went wrong belongs to the coder, not to the planner.
_REAL_TEST_FAILURE = re.compile(
    r"(?:^|\n)\s*(?:FAILED|ERROR)\s+\S+[^\n]*assert|AssertionError", re.I)

# Tokens of a run command that are never artifact paths.
_RUN_NOISE = {"python", "python3", "pytest", "bash", "sh", "zsh", "node", "npm",
              "npx", "make", "pip", "pip3", "uv", "poetry", "cargo", "go", "java"}

_PATH_SUFFIXES = (".py", ".sh", ".js", ".ts", ".json", ".txt", ".cfg", ".ini",
                  ".yaml", ".yml", ".toml", ".md", ".html")


def contract_bug_reason(text):
    """Why this install/run output blames the CONTRACT, or '' when it does not.

    'file or directory not found' / 'no tests ran' / ModuleNotFoundError mean the
    run never reached a single test of the task: re-running the same code against
    the same contract cannot help. A failing assertion is the opposite: the
    contract worked and the code is wrong, so the coder must get it."""
    t = str(text or "")
    if not t.strip():
        return ""
    if _REAL_TEST_FAILURE.search(t):
        return ""
    low = t.lower()
    for marker in CONTRACT_BUG_MARKERS:
        if marker in low:
            return marker
    return ""


def is_contract_bug(text):
    """True when the output is a contract bug (see contract_bug_reason)."""
    return bool(contract_bug_reason(text))


def run_path_tokens(run):
    """Artifact-path arguments of a shell command (test files/dirs, scripts).

    Flags, interpreters and bare words are dropped: only things that name a file
    or a directory inside the artifact tree are returned, because those are the
    only parts of a contract that can point at something missing."""
    run = str(run or "")
    if not run.strip():
        return []
    try:
        toks = shlex.split(run)
    except ValueError:
        toks = run.split()
    out = []
    for t in toks:
        if not t or t.startswith("-") or t in _RUN_NOISE:
            continue
        if "/" in t or t.lower().endswith(_PATH_SUFFIXES):
            out.append(t)
    return out


def _path_known(rel, root=None, files=None):
    """Does `rel` exist in the artifact tree (on disk, or in the known set)?

    Bug #34: without a USABLE root the manifest is only a partial listing, so
    the static check must not be stricter than the sandbox probe: a path with
    a directory ('pkg/tests') fails open - the collect-only probe inside the
    QA sandbox decides. A bare file name is the original defect the check was
    written for: outside the manifest it stays unknown."""
    rel = str(rel or "").lstrip("./").rstrip("/")
    if not rel:
        return True
    if files is not None:
        if rel in files:
            return True
        pref = rel + "/"
        if any(str(f).startswith(pref) for f in files):
            return True
    if root and os.path.isdir(root):
        try:
            return os.path.exists(os.path.join(root, rel))
        except OSError:
            return False
    if files is None:
        return True  # nothing to check against: fail open, the probe decides
    return "/" in rel


def validate_contract_paths(contract, root=None, files=None):
    """Static pre-flight: cwd and every path `run` points at must exist inside
    the artifact root. Returns a list of problems ([] = paths are plausible).

    Catches the bare-name defect (run='pytest test_foo.py' when the file lives
    in a tests/ directory) before a single container is started."""
    problems = []
    if not isinstance(contract, dict):
        return ["контракт не JSON-объект"]
    cwd = str(contract.get("cwd") or "").strip()
    if cwd and not _path_known(cwd, root, files):
        problems.append(f"cwd='{cwd}' не существует в дереве артефакта")
    base = cwd.rstrip("/") + "/" if cwd else ""
    for tok in run_path_tokens(contract.get("run")):
        rel = tok.lstrip("./")
        candidates = [rel]
        if base:
            candidates.append(base + rel)
        # a path written from the artifact root while cwd points elsewhere is
        # still fine, so both spellings are tried before calling it missing
        if not any(_path_known(c, root, files) for c in candidates):
            problems.append(f"run ссылается на несуществующий путь '{tok}'")
    return problems


def default_contract_runner(cmd, cwd=None):
    """Run a cheap probe command; returns (exit_code, combined_output).

    'python' is resolved to THIS interpreter: the probe must collect the
    artifact's tests with a pytest that exists, not with a name that may be
    missing from a sandbox PATH."""
    import subprocess
    import sys
    if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]) in ("python", "python3"):
        cmd = [sys.executable] + list(cmd[1:])
    try:
        p = subprocess.run(cmd, cwd=cwd or None, shell=isinstance(cmd, str),
                           capture_output=True, text=True, timeout=120)
        return p.returncode, ((p.stdout or "") + (p.stderr or ""))
    except subprocess.TimeoutExpired:
        return 124, "probe timeout 120s"
    except Exception as e:  # a probe that cannot start is not a passed probe
        return 127, str(e)


def collect_probe_command(contract):
    """The cheap trial-build for a contract, or None when there is nothing to
    collect: `python -m pytest --collect-only -q <targets>` for a pytest-like
    run, `bash -n <script>` for a shell-script run."""
    run = str((contract or {}).get("run") or "").strip()
    if not run:
        return None
    if "pytest" in run.lower():
        return ["python", "-m", "pytest", "--collect-only", "-q"] + run_path_tokens(run)
    for t in run_path_tokens(run):
        if t.endswith(".sh"):
            return ["bash", "-n", t]
    return None


def contract_collect_probe(contract, root=None, runner=None):
    """Trial collection of the contract in the same sandbox as the real run.

    Returns (ok, reason). exit 2/3, 'file or directory not found', 'no tests
    ran' or ModuleNotFoundError all mean the contract cannot drive this tree.
    Needs a real artifact root: without one there is nothing to collect, and
    collecting the caller's own tree would be worse than not checking."""
    if not root:
        return True, ""
    cmd = collect_probe_command(contract)
    if not cmd:
        return True, ""
    cwd = str((contract or {}).get("cwd") or "").strip()
    where = os.path.join(root, cwd) if root and cwd else (root or cwd or None)
    run = runner or default_contract_runner
    try:
        exit_code, out = run(cmd, where)
    except Exception as e:
        return False, f"пробный сбор не запустился: {str(e)[:160]}"
    text = str(out or "")
    if exit_code in (2, 3):
        return False, contract_bug_reason(text) or f"сбор вернул exit {exit_code}"
    reason = contract_bug_reason(text)
    if reason:
        return False, reason
    return True, ""


def validate_run_contract(contract, root=None, files=None, runner=None, probe=True):
    """Full pre-flight of a contract before it is allowed to judge a coder:
    static path check, then the cheap collect-only trial.

    Returns {'valid': bool, 'reason': str}. Never touches docker or a real
    pytest when `runner` is injected, so it is safe in unit tests."""
    if not isinstance(contract, dict) or not contract:
        return {"valid": False, "reason": "контракт пуст или не JSON-объект"}
    problems = validate_contract_paths(contract, root=root, files=files)
    if problems:
        return {"valid": False, "reason": "; ".join(problems[:3])}
    if probe:
        ok, reason = contract_collect_probe(contract, root=root, runner=runner)
        if not ok:
            return {"valid": False, "reason": reason or "пробный сбор не прошёл"}
    return {"valid": True, "reason": ""}


def manifest_test_files(file_manifest):
    """test_*.py paths a task's own manifest created or changed.

    This is the scope the contract must aim at: the task's tests, not the whole
    repository (legacy suites that need root or network must not sink a task)."""
    out = []
    for entry in file_manifest or []:
        path = entry.get("path") if isinstance(entry, dict) else entry
        path = str(path or "").strip()
        if not path:
            continue
        name = path.rsplit("/", 1)[-1]
        if name.startswith("test_") and name.endswith(".py") and path not in out:
            out.append(path)
    return out


def contract_scope_hint(file_manifest, baseline_green=False):
    """The line handed to the planner telling it which tests `run` must cover.

    baseline_green=True means the FULL pytest suite was green on the seeded
    base tree before this task started (see _seed_baseline_pytest): then run
    MUST cover the whole suite, so a cross-task regression (#44 breaking the
    tests of #42/#43) cannot slip through a task-scoped gate. Without a green
    baseline the scope stays on the task's own tests - legacy suites that fail
    on the environment must not sink every task again."""
    tests = manifest_test_files(file_manifest)
    if baseline_green:
        line = ("BASELINE GREEN (baseline_green=true): полный набор pytest на "
                "базовом дереве был зелёным ДО этой задачи. run ОБЯЗАН покрывать "
                "ВЕСЬ набор: документированная команда полного прогона "
                "(pytest.ini testpaths / приёмочная строка README), либо как "
                "минимум тесты задачи + полный прогон отдельным шагом. "
                "Падение ЛЮБОГО теста набора = провал гейта.")
        if tests:
            line += (" Тесты этой задачи (обязаны войти): " + ", ".join(tests[:12])
                     + ".")
        return line
    if tests:
        return ("ТЕСТЫ ЭТОЙ ЗАДАЧИ (целись run ровно на них, через каталог, "
                "а не на весь репозиторий): " + ", ".join(tests[:12]))
    return ("В манифесте задачи нет тестовых файлов: НЕ запускай весь каталог "
            "и чужие легаси-тесты - выбери ближайший релевантный набор.")


def baseline_pytest_timeout():
    """Cap for the seeding-time baseline run; the platform suite needs ~10s."""
    try:
        return max(10, int(os.environ.get("BASELINE_PYTEST_TIMEOUT", "120") or 120))
    except ValueError:
        return 120


def parse_pytest_counts(text):
    """passed/failed/errors/skipped counts from a pytest -q summary tail."""
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    tail = "\n".join(str(text or "").splitlines()[-8:])
    for num, word in re.findall(r"(\d+)\s+(passed|failed|errors?|skipped)\b", tail):
        key = "errors" if word.startswith("error") else word
        counts[key] = counts.get(key, 0) + int(num)
    return counts


def default_baseline_runner(cmd, cwd, timeout):
    """Run the baseline pytest in the base tree; returns (exit_code, output).

    Bytecode and .pytest_cache are suppressed: the tree may be a shared clone,
    the run must leave no residue behind."""
    import subprocess
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                           timeout=timeout, env=env)
        return p.returncode, ((p.stdout or "") + (p.stderr or ""))
    except subprocess.TimeoutExpired:
        return 124, f"baseline timeout {timeout}s"
    except Exception as e:  # a baseline that cannot start is not a green one
        return 127, str(e)


class TaskAssignmentManager:
    """Manages task assignment and forwarding to specialized agents"""

    def __init__(self, llm_client=None, service_registry=None, task_storage=None, mcp_registry_endpoint: Optional[str] = None):
        self.llm_client = llm_client
        self.service_registry = service_registry  # Deprecated: kept for backward compatibility
        
        # NEW: Initialize MCP Registry Client for proper MCP protocol-based agent discovery
        if mcp_registry_endpoint:
            self.mcp_registry_client = McpRegistryClient(mcp_registry_endpoint)
            print(f"✅ MCP Registry Client initialized: {mcp_registry_endpoint}")
        else:
            # Default to local MCP Registry Server on port 3031
            self.mcp_registry_client = McpRegistryClient("http://127.0.0.1:3031/mcp")
            print("✅ MCP Registry Client initialized (default: http://127.0.0.1:3031/mcp)")

        # CRITICAL: Force cache refresh BEFORE initializing routing engine
        # This ensures routing_engine gets fresh service data, not stale cache
        try:
            self.mcp_registry_client.list_services(use_cache=False)
            print("✅ MCP Registry cache refreshed with fresh service data")
        except Exception as e:
            print(f"⚠️  Could not refresh MCP Registry cache: {e}")

        self.task_storage = task_storage

        # Initialize routing components with MCP Registry Client
        # Pass mcp_registry_client to TaskRoutingEngine for proper agent discovery via MCP protocol
        self.routing_engine = TaskRoutingEngine(
            llm_client=llm_client,
            service_registry=service_registry,  # Deprecated, kept for backward compatibility
            mcp_registry_client=self.mcp_registry_client  # NEW: MCP protocol-based discovery
        )
        # Pass MCP Registry Client to LLM Planner for dynamic agent/tool discovery
        self.llm_planner = LLMTaskPlanner(
            llm_client=llm_client,
            agent_registry=service_registry,  # Deprecated, kept for backward compatibility
            mcp_registry_client=self.mcp_registry_client  # NEW: Dynamic discovery via MCP protocol
        )

        # Initialize result router
        self._init_result_router()

        # Update agent endpoints from registry if available
        if service_registry:
            try:
                services = service_registry.list_services()
                for service in services:
                    service_name = service.get("name", "").lower()
                    endpoint = service.get("endpoint")
                    if "implementation" in service_name and endpoint:
                        self.routing_engine.agent_endpoints["implementation-engineer"] = endpoint
                    elif "requirement" in service_name and endpoint:
                        self.routing_engine.agent_endpoints["requirements-engineer"] = endpoint
                    elif "devops" in service_name and endpoint:
                        self.routing_engine.agent_endpoints["devops-engineer"] = endpoint
            except Exception as e:
                print(f"Error updating agent endpoints from registry: {e}")

        # Restart resilience: pipeline threads live only inside this process,
        # so any task still marked in_progress/rework_in_progress at startup
        # was orphaned by the previous shutdown. Surface them as needs_revision
        # (actionable in the UI) instead of letting them hang forever.
        try:
            if self.task_storage:
                from . import task_lifecycle
                task_lifecycle._sql(self.task_storage.connection)
                cur = self.task_storage.connection.cursor()
                cur.execute(
                    "UPDATE task_registry SET status='needs_revision', "
                    "status_reason='pipeline thread lost on IT Lead restart; "
                    "request rework to resume' "
                    "WHERE (status IN ('in_progress','rework_in_progress','queued') "
                    "       OR (status='review' AND COALESCE(metadata->>'selffix_area','')='')) "
                    # freshness guard: this sweep runs ~5 min after startup, and
                    # the prereq-wake may have started a real pipeline in that
                    # window (seen: a woken task was swept to needs_revision and
                    # re-run from scratch, throwing away a live coder session).
                    # A live thread appends activity events; updated_at only moves
                    # on status changes, so measure the last event.
                    "AND GREATEST(updated_at, COALESCE(("
                    "  SELECT to_timestamp(max((a->>'ts')::double precision)) "
                    "  FROM jsonb_array_elements(COALESCE(activity,'[]'::jsonb)) a"
                    "  WHERE (a->>'ts') ~ '^[0-9]'), to_timestamp(0))) "
                    "< now() - interval '15 minutes' "
                    "RETURNING task_id")
                orphans = [r[0] for r in cur.fetchall()]
                self.task_storage.connection.commit()
                cur.close()
                for tid in orphans:
                    if self._recover_git_url(tid):
                        # reuse the requestor's own rework text when present,
                        # so a restart does not silently downgrade the task
                        prompt = ("Конвейер оборвался из-за рестарта сервиса; "
                                  "дерево артефакта восстановлено из results-репозитория. "
                                  "Код не меняй, если сборка не падает: прогони "
                                  "верификацию артефакта (компиляция/запуск/smoke) "
                                  "и заверши работу.")
                        try:
                            with self.task_storage.connection.cursor() as c2:
                                c2.execute("SELECT metadata->>'rework_issue_description' "
                                           "FROM task_registry WHERE task_id=%s", (tid,))
                                r2 = c2.fetchone()
                            self.task_storage.connection.commit()
                            if r2 and r2[0]:
                                prompt = r2[0]
                        except Exception as _sil_e:  # P11: silent swallow made visible
                            print(f"⚠️ except-pass task_assignment.py:728: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
                        print(f"🩹 orphan self-heal: re-running gates for {tid}")
                        self._pipe_thread(tid, self._trigger_rework_workflow,
                                          tid, prompt, "", "medium")
                    else:
                        # nothing pushed to adopt: re-run the original
                        # pipeline from scratch instead of dead-ending in
                        # needs_revision (a rework there would be rejected
                        # for lack of git_url)
                        restarted = False
                        try:
                            c3 = self.task_storage.connection.cursor()
                            c3.execute("SELECT description, priority, metadata "
                                       "FROM task_registry WHERE task_id=%s", (tid,))
                            row = c3.fetchone()
                            c3.close()
                            self.task_storage.connection.commit()
                            if row and row[0]:
                                desc, prio = row[0], (row[1] or "medium")
                                raw = row[2] if isinstance(row[2], dict) else {}
                                _oa = (raw.get("original_arguments") or {})
                                orig = ((_oa.get("original_arguments") or {}).get("metadata")
                                        or _oa.get("metadata") or {})
                                meta = {k: orig[k] for k in
                                        ("deploy_after_implementation", "requires_client",
                                         "spec_first", "product_id", "visual_assets",
                                         "artifact_kind", "artifact_subtype")
                                        if k in orig}
                                print(f"🩹 orphan re-run from scratch: {tid}")
                                threading.Thread(
                                    target=self.assign_and_forward_task,
                                    args=(tid, desc),
                                    kwargs={"priority": prio, "metadata": meta},
                                    daemon=True).start()
                                restarted = True
                        except Exception as e:
                            print(f"⚠️ orphan re-run failed for {tid}: {e}")
                        if not restarted:
                            print(f"⚠️ orphaned task swept to needs_revision: {tid}")
        except Exception as e:
            print(f"⚠️ orphan sweep failed: {e}")

        # Auto-recovery sweeper: needs_revision parked with an auto_retry
        # marker (transient infra failures: spec generation, approval
        # timeout) is retried by the IT Lead itself when the due time comes.
        # Humans stay for decisions, not for poking retry buttons.
        threading.Thread(target=self._auto_recovery_loop, daemon=True).start()
        try:
            from . import platform_health as _ph
            self._platform_health = _ph.PlatformHealthMonitor(
                self.mcp_registry_client, self.task_storage.connection,
                os.environ.get("MCP_REGISTRY_URL", "http://127.0.0.1:3031/mcp"),
                wake_callback=self._wake_marker_tasks)
            self._platform_health.start()
        except Exception as _phe:
            print(f"⚠️ platform health monitor not started: {_phe}")

        # Last-resort net for threads we do not wrap (fan-out, pollers):
        # an uncaught exception in ANY thread used to disappear into stdout.
        try:
            def _hook(args):
                tid = ""
                if args.thread and args.thread.name.startswith("pipe:"):
                    tid = args.thread.name.split(":", 1)[1]
                txt = "".join(traceback.format_exception(
                    type(args.exc_value), args.exc_value, args.exc_traceback))[-600:]
                print(f"❌ uncaught exception in thread "
                      f"{args.thread.name if args.thread else '?'}: {txt}", flush=True)
                if tid:
                    try:
                        self._log_activity(tid, "pipeline_thread_died", agent="it-lead",
                                           detail=txt[:400])
                    except Exception as _sil_e:  # P11: silent swallow made visible
                        print(f"⚠️ except-pass task_assignment.py:801: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            threading.excepthook = _hook
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_assignment.py:804: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        threading.Thread(target=self._stall_watch, daemon=True).start()

    def _tmp_gc(self):
        """Remove per-task scratch dirs in /tmp left by the build/gates.

        sec-<task>/qa-<task> are pure scan scratch (recreated with rm -rf at the
        start of every scan), so any copy older than 30 min is not in use and is
        dropped regardless of status. oc-builds/<task> is the coder workspace -
        kept while the task is live (rework resumes from it) and dropped only
        when the task is terminal or has been deleted. Age guards avoid racing a
        scan/build in flight."""
        import glob
        import shutil as _sh
        tmp = tempfile.gettempdir()
        now = time.time()
        # scratch dirs: age-only rule (a scan never runs 30 min)
        for pat in ("sec-*", "qa-*"):
            for d in glob.glob(os.path.join(tmp, pat)):
                # qa-contracts is the run-contract CACHE (small json), not
                # scratch - wiping it would re-plan contracts on the LLM
                if os.path.basename(d) == "qa-contracts":
                    continue
                try:
                    if os.path.isdir(d) and now - os.path.getmtime(d) > 1800:
                        _sh.rmtree(d, ignore_errors=True)
                except Exception as _sil_e:  # P11: silent swallow made visible
                    print(f"⚠️ except-pass task_assignment.py:831: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        # build workspaces: only for terminal/deleted tasks
        oc = os.path.join(tmp, "oc-builds")
        if not os.path.isdir(oc) or not self.task_storage:
            return
        cur = self.task_storage.connection.cursor()
        for d in glob.glob(os.path.join(oc, "*")):
            if not os.path.isdir(d):
                continue
            tid = os.path.basename(d)
            # keep anything touched in the last 6h (a live/recently-live task)
            if now - os.path.getmtime(d) < 6 * 3600:
                continue
            cur.execute("SELECT status FROM task_registry WHERE task_id=%s", (tid,))
            row = cur.fetchone()
            status = (row[0] if row else None)
            if status is None or status in ("done", "cancelled", "failed"):
                _sh.rmtree(d, ignore_errors=True)
        cur.close()
        self.task_storage.connection.commit()

    def _stall_watch(self):
        """A thread can also die silently by hanging (no exception at all).
        Silence is measured on TWO liveness signals, not just agent steps: in
        CLI fallback the SSE stream sees no steps while a live coder keeps
        editing files in the build workspace. A task quiet on both signals
        for STALL_KILL_MINUTES is exactly what an operator used to fix by
        hand (abort_build + needs_revision + restart from_step=build) - the
        pipeline now does it itself, max 2 auto-kills per task, then parks
        the task honestly and raises watchdog_gave_up. Tasks waiting on a
        human are never touched.

        Candidates are EVERY in_progress/rework_in_progress task, not only the
        ones with a stale last_beat: the heartbeat says the pipeline THREAD is
        alive, not that the BUILD is. A coder session hung inside a 3600 s
        HTTP call keeps last_beat fresh forever (flux2, 16:26: 0 steps, 0 file
        edits, watchdog silent for 25 min) - so the heartbeat is not a filter
        any more, _stall_act decides on step and workspace silence alone."""
        import time as _t
        while True:
            _t.sleep(300)
            try:
                # zombie slot sweep: a pipeline thread killed by crash/restart
                # never returns its permit; reclaim so the queue moves without
                # an it-lead restart (the 'слот держит зомби' starvation)
                try:
                    for _tid, _h in list(getattr(self, "_slots", {}).items()):
                        _th = _h.get("thread")
                        if _th is not None and not _th.is_alive() and not _h.get("released"):
                            self._reclaim_slot(_tid)
                            self._log_activity(_tid, "slot_reclaimed_zombie",
                                               agent="it-lead",
                                               detail="поток-владелец слота мёртв — "
                                                      "слот изъят, очередь разблокирована")
                except Exception as _sil_e:  # P11: silent swallow made visible
                    print(f"⚠️ except-pass task_assignment.py:886: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
                # periodic stale-submitted recovery: a restart orphans the
                # planning thread of a 'submitted' task and startup-only
                # recovery never picks it up again
                try:
                    from .stale_task_recovery import requeue_stale_submitted
                    requeue_stale_submitted(self, self.task_storage)
                except Exception as _sil_e:  # P11: silent swallow made visible
                    print(f"⚠️ except-pass task_assignment.py:894: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
                # temp GC: gates clone the results repo into /tmp per scan; a
                # finished/crashed/deleted task must not leave them behind
                # (tmpfs filled to 100% - operator rule 2026-12-12)
                try:
                    self._tmp_gc()
                except Exception as _sil_e:  # P11: silent swallow made visible
                    print(f"⚠️ except-pass task_assignment.py:901: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
                if not self.task_storage:
                    continue
                cur = self.task_storage.connection.cursor()
                cur.execute(
                    "SELECT task_id, status, EXTRACT(EPOCH FROM (now()-last_beat))::int FROM ("
                    "  SELECT task_id, GREATEST(updated_at, COALESCE(("
                    "    SELECT to_timestamp(max((a->>'ts')::double precision)) "
                    "    FROM jsonb_array_elements(COALESCE(activity,'[]'::jsonb)) a"
                    "    WHERE (a->>'ts') ~ '^[0-9]'), to_timestamp(0))) AS last_beat, status"
                    "  FROM task_registry) x "
                    "WHERE status IN ('in_progress','rework_in_progress') LIMIT 100")
                rows = cur.fetchall()
                self.task_storage.connection.commit()
                cur.close()
                for tid, status, idle in rows:
                    try:
                        self._stall_act(tid, status, float(idle or 0))
                    except Exception as _sil_e:  # P11: silent swallow made visible
                        print(f"⚠️ except-pass task_assignment.py:920: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:922: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")

    def _stall_kill_decision(self, status, md, now, last_step_ts, ws_newest_ts,
                             kill_min=None):
        """Watchdog verdict for one task - pure, no DB/network (unit-testable).

        Liveness signals: agent steps (`last_step_ts`, from the activity log)
        and workspace file mtimes (`ws_newest_ts`, from the build workspace
        dir; None when the workspace does not exist yet, then steps alone
        decide). A build is 'silent' only when BOTH signals are quiet for
        >= kill_min minutes. Tasks waiting on a human (awaiting_input,
        pending clarifications - which includes spec/mockup approval asks -
        or a pending permission request) are never touched. Returns
        ('kill'|'give_up', silence_minutes) or None. The third signal from
        the spec (live TCP connection of impl-eng to the LLM provider) is
        deliberately not needed: the first two are sufficient.

        A task whose build has not started yet (queued for a slot, freshly
        restarted - see _build_not_started) is never a kill candidate: it has
        no steps and no workspace by definition, and waiting for a slot is the
        norm, not a symptom (flux2 deploy: 13 min in queued_slot was killed
        here for 'silence' and the restart had nothing to restart from).
        """
        if status not in ("in_progress", "rework_in_progress"):
            return None
        md = md if isinstance(md, dict) else {}
        if _build_not_started(md, last_step_ts, ws_newest_ts):
            return None
        if md.get("pending_permission"):
            return None
        cl = md.get("clarifications")
        if isinstance(cl, list) and any(
                isinstance(c, dict) and c.get("status") == "pending" for c in cl) \
                or md.get("clarifications_pending"):
            return None
        if kill_min is None:
            kill_min = _stall_kill_minutes()
        if md.get("platform_alert"):
            # P3: a task parked by an unfixable platform stop is not
            # "stalled" — killing it writes needs_revision behind the stop's
            # back (the C6 bypass, plan round 8).
            return None
        idles = [max(0.0, now - float(last_step_ts or now))]
        if ws_newest_ts:
            idles.append(max(0.0, now - float(ws_newest_ts)))
        silence_min = int(min(idles) // 60)
        if silence_min < kill_min:
            return None
        try:
            kills = int(md.get("watchdog_kills") or 0)
        except (TypeError, ValueError):
            kills = 0
        if kills >= 2:
            return ("give_up", silence_min)
        return ("kill", silence_min)

    def _stall_act(self, task_id, status, idle_s):
        """Apply the watchdog verdict to one stalled candidate (DB side)."""
        import time as _t
        now = _t.time()
        task, md = self._md_of(task_id)
        # the sweep's status may be stale: the task could have finished or gone
        # awaiting_input in the meantime - trust the fresh row
        status = (task or {}).get("status") or status
        # liveness signal 2: newest mtime in the task's build workspace - the
        # same per-task dir the build thread uses (derived via
        # _workspace_progress from the build config, not hardcoded here).
        ws_newest = None
        try:
            prog = self._workspace_progress(task_id, 0)
            if prog and prog.get("newest"):
                ws_newest = prog["newest"]
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_assignment.py:995: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        md = dict(md) if isinstance(md, dict) else {}
        # the activity log tells whether the build ever started: a queued task
        # is silent by definition and must not be cut (see _build_not_started)
        try:
            md["activity"] = (self.task_storage.get_task_activity(task_id)
                              if self.task_storage else [])
        except Exception:
            md["activity"] = []
        # liveness signal 1: newest agent_step of the current run. idle_s is
        # the heartbeat gap - the pipeline thread can be alive while the build
        # is dead, so it must not enter the decision (flux2 blind spot).
        last_step_ts, ws_newest = _stall_signals(md, ws_newest)
        verdict = self._stall_kill_decision(status, md, now,
                                            last_step_ts, ws_newest)
        if not verdict:
            self._slot_wait_visible(task_id, md, now, idle_s, ws_newest)
            return
        action, silence_min = verdict
        reason = f"watchdog: сборка зависла (тишина {silence_min} мин)"
        self._merge_metadata(task_id, {"stall_alerted_at": now})
        self._log_activity(task_id, "pipeline_stalled", agent="it-lead",
                           detail=f"ни шагов, ни правок в воркспейсе {silence_min} мин — "
                                  + ("авто-килл и перезапуск сборки" if action == "kill"
                                     else "лимит авто-киллов исчерпан"))
        if action == "give_up":
            self._update_task_status(task_id, "needs_revision", reason)
            self._log_activity(task_id, "watchdog_gave_up", agent="it-lead",
                               detail="сделано 2 авто-килла, перезапуск не помог — "
                                      "нужен оператор")
            return
        self._merge_metadata(task_id, {"watchdog_kills":
                                       int(md.get("watchdog_kills") or 0) + 1})
        self._abort_build_session(task_id)
        self._update_task_status(task_id, "needs_revision", reason)
        self._log_activity(task_id, "watchdog_kill", agent="it-lead",
                           detail=f"abort_build + restart from_step=build "
                                  f"(авто-килл {int(md.get('watchdog_kills') or 0) + 1}/2)")
        try:
            res = self.restart_task(task_id, from_step="build")
            if not (isinstance(res, dict) and res.get("success")):
                self._log_activity(
                    task_id, "watchdog_restart_failed", agent="it-lead",
                    detail=str((res or {}).get("error") or res)[:200])
        except Exception as e:
            self._log_activity(task_id, "watchdog_restart_failed",
                               agent="it-lead", detail=str(e)[:200])

    def _slot_wait_visible(self, task_id, md, now, idle_s, ws_newest):
        """Observability for the queue path: a task that is merely waiting
        (build not started) and has been silent for SLOT_WAIT_LOG_SECONDS gets
        a 'slot_waiting' activity event - once per interval, never a spam.
        Silence in the queue stays visible, but it is not punished."""
        if idle_s < SLOT_WAIT_LOG_SECONDS:
            return
        if not _build_not_started(md, now - idle_s, ws_newest):
            return
        # a task waiting on a human is not waiting on a slot - say nothing
        if md.get("pending_permission"):
            return
        cl = md.get("clarifications")
        if isinstance(cl, list) and any(
                isinstance(c, dict) and c.get("status") == "pending" for c in cl) \
                or md.get("clarifications_pending"):
            return
        try:
            last = float(md.get("slot_waiting_at") or 0)
        except (TypeError, ValueError):
            last = 0.0
        if now - last < SLOT_WAIT_LOG_SECONDS:
            return
        self._merge_metadata(task_id, {"slot_waiting_at": now})
        self._log_activity(
            task_id, "slot_waiting", agent="it-lead",
            detail=f"тишина {int(idle_s // 60)} мин - сборка ещё не начиналась, "
                   "задача ждёт слот: это норма ожидания, не зависание")

    def _abort_build_session(self, task_id):
        """Ask implementation-engineer to kill the coder's build session
        (same JSON-RPC call cancel_task uses; best-effort)."""
        try:
            ep = self.routing_engine.get_agent_endpoint("implementation-engineer")
            ep = ep.replace("0.0.0.0", "127.0.0.1")
            r = requests.post(ep, json={
                "jsonrpc": "2.0", "id": f"watchdog-{task_id}", "method": "tools/call",
                "params": {"name": "abort_build", "arguments": {"task_id": task_id}}},
                timeout=30)
            body = r.json().get("result", {})
            if isinstance(body, dict) and isinstance(body.get("result"), dict):
                body = body["result"]
            return bool(isinstance(body, dict) and body.get("success"))
        except Exception as e:
            print(f"watchdog {task_id}: abort_build not confirmed ({e})", flush=True)
            return False

    def _auto_recovery_loop(self, interval: int = 120):
        import time as _t
        while True:
            _t.sleep(interval)
            conn = None
            try:
                if not self.task_storage:
                    continue
                conn = self.task_storage.new_connection()
                if conn is None:
                    continue
                cur = conn.cursor()
                cur.execute(
                    "SELECT task_id, metadata FROM task_registry "
                    "WHERE status='needs_revision' "
                    "AND metadata->'auto_retry' IS NOT NULL")
                rows = cur.fetchall()
                # blocked tasks wake up on their own once every prerequisite is
                # done - nobody has to remember to press a button
                cur.execute(
                    "SELECT task_id, metadata FROM task_registry "
                    "WHERE status='blocked' ORDER BY updated_at LIMIT 50")
                blocked = cur.fetchall()
                cur.connection.commit()
                cur.close()
                # without this the loop is invisible: when it silently stopped
                # waking tasks there was nothing to look at
                print(f"♻️ recovery tick: blocked={len(blocked)} "
                      f"auto_retry={len(rows)}", flush=True)
                for tid, raw in blocked:
                    try:
                        bmd = raw if isinstance(raw, dict) else json.loads(raw or "{}")
                        if self._prereq_pending(tid, bmd):
                            continue
                        self._log_activity(tid, "prereq_satisfied", agent="it-lead",
                                           detail="все предшественники done — стартую")
                        threading.Thread(target=self._auto_retry_task, args=(tid,),
                                         daemon=True, name=f"prereq:{tid}").start()
                    except Exception as e:
                        print(f"⚠️ prereq wake for {tid}: {e}", flush=True)
                now = _t.time()
                for tid, raw in rows:
                    try:
                        md = raw if isinstance(raw, dict) else json.loads(raw or "{}")
                        ar = md.get("auto_retry") or {}
                        if not ar or now < float(ar.get("next_at", 0)):
                            continue
                        left = int(ar.get("attempts_left", 0))
                        if left <= 0:
                            self._log_activity(
                                tid, "auto_retry_exhausted", agent="it-lead",
                                detail=f"reason={ar.get('reason')}: дальше нужен "
                                       "человек (restart из UI)")
                            self._merge_metadata(tid, {"auto_retry": None})
                            continue
                        # atomic claim: only proceed if THIS thread flips the
                        # row (status still needs_revision); a manual restart
                        # in the meantime makes the UPDATE match 0 rows
                        claim = cur.connection.cursor()
                        claim.execute(
                            "UPDATE task_registry SET metadata = "
                            "COALESCE(metadata::jsonb,'{}') || %s::jsonb "
                            "WHERE task_id=%s AND status='needs_revision'",
                            (json.dumps({"auto_retry": {
                                **ar, "attempts_left": left - 1,
                                "next_at": now + 3600}}), tid))
                        claimed = claim.rowcount
                        cur.connection.commit()
                        claim.close()
                        if not claimed:
                            continue
                        self._log_activity(
                            tid, "auto_retry", agent="it-lead",
                            detail=f"reason={ar.get('reason')}, attempts left: "
                                   f"{left - 1}")
                        # never run the pipeline inside the sweeper thread:
                        # planning is synchronous and one slow task would
                        # freeze recovery for every other task
                        threading.Thread(target=self._auto_retry_task, args=(tid,),
                                         daemon=True, name=f"retry:{tid}").start()
                    except Exception as e:
                        print(f"⚠️ auto-recovery tick for {tid}: {e}", flush=True)
            except Exception as e:
                import traceback as _tb
                print(f"⚠️ auto-recovery loop: {e}", flush=True)
                _tb.print_exc()
            finally:
                # one connection per tick, closed at the end of it: leaking these
                # would exhaust postgres max_connections within a day
                if conn is not None:
                    try:
                        conn.close()
                    except Exception as _sil_e:  # P11: silent swallow made visible
                        print(f"⚠️ except-pass task_assignment.py:1183: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")

    def _auto_retry_task(self, task_id):
        """Re-run the original pipeline for an auto-recoverable task: same
        description, same creation metadata (product/spec_first/deploy flags
        survive), fresh planning."""
        self._reclaim_slot(task_id)
        try:
            task, md = self._md_of(task_id)
            # the assign_task handler stores arguments one level deeper than
            # plain create_task does: original_arguments.original_arguments.metadata.
            # Reading only one level yields {} and the retry silently loses
            # product_id/spec_first/artifact_kind (seen: a retried task resolved
            # kind from keywords because its explicit flag never arrived).
            _oa = (md.get("original_arguments") or {})
            orig = ((_oa.get("original_arguments") or {}).get("metadata")
                    or _oa.get("metadata") or md.get("metadata") or {})
            meta = {k: orig[k] for k in
                    ("deploy_after_implementation", "requires_client",
                     "spec_first", "product_id", "visual_assets",
                     "depends_on", "artifact_kind", "artifact_subtype")
                    if k in orig}
            self.assign_and_forward_task(
                task_id, task.get("description", ""),
                priority=task.get("priority", "medium") or "medium",
                metadata=meta)
        except Exception as e:
            print(f"⚠️ auto-retry {task_id} failed to launch: {e}", flush=True)

    def _init_result_router(self):
        """Initialize result router for storing agent results"""
        try:
            from .result_router import get_result_router
            self.result_router = get_result_router()
            print("✅ Result router initialized")
        except ImportError as e:
            print(f"⚠️ Result router not available: {e}")
            self.result_router = None
        except Exception as e:
            print(f"⚠️ Error initializing result router: {e}")

    def _invalidate_qa_contract(self, task_id):
        """Ask QA to drop its cached run contract via MCP (QA owns that cache);
        local file removal only as a fallback for older QA builds."""
        try:
            services = self.mcp_registry_client.list_services(use_cache=False)
            ep = next((s["endpoint"].replace("0.0.0.0", "127.0.0.1")
                       for s in services if isinstance(s, dict)
                       and "qa engineer" in (s.get("name") or "").lower()
                       and s.get("endpoint")), None)
            if ep:
                requests.post(ep, json={"jsonrpc": "2.0", "id": f"inval-{task_id}",
                                        "method": "tools/call",
                                        "params": {"name": "invalidate_contract",
                                                   "arguments": {"task_id": task_id}}},
                              timeout=15)
                return
        except Exception as e:
            print(f"⚠️ invalidate_contract via MCP failed: {e}")
        try:
            os.remove(f"/tmp/qa-contracts/{task_id}.json")
        except OSError as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_assignment.py:1245: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")

    def _baseline_base_tree(self, metadata):
        """Local checkout of the seeded base tree for the baseline run: a
        shallow clone of the product mirror. Greenfield tasks have no base
        tree, and a clone that cannot happen (no network, no mirror) returns
        None - the baseline then reads as red and the task keeps the old,
        task-scoped contract instead of being doomed by a full one."""
        try:
            mirror = self._product_mirror(metadata or {})
            if not mirror:
                return None
            import subprocess
            import shutil
            work = tempfile.mkdtemp(prefix="qa-baseline-")
            try:
                r = subprocess.run(["git", "clone", "--depth", "1", "-q",
                                    mirror, work],
                                   capture_output=True, text=True, timeout=180)
                if r.returncode != 0:
                    shutil.rmtree(work, ignore_errors=True)
                    return None
                return work
            except Exception:
                shutil.rmtree(work, ignore_errors=True)
                return None
        except Exception:
            return None

    def _seed_baseline_pytest(self, task_id, metadata=None, tree=None, runner=None):
        """Fast baseline: is the FULL pytest suite green on the seeded tree?

        Runs at task seeding (web-service only; binary artifacts have no
        meaningful suite) BEFORE the coder touches anything, so the contract
        planner knows whether a full-suite gate is fair for this tree:
        baseline_green=true -> run must cover the whole suite and ANY failing
        test fails the gate; false/absent -> the old task-scoped contract.
        Result lands in metadata (baseline_green + counts) and in a
        qa_baseline activity event. `tree`/`runner` are injectable for tests."""
        kind = self._md_value(metadata, "artifact_kind")
        if not kind:
            try:
                kind = str((self._md_of(task_id)[1] or {}).get("artifact_kind") or "")
            except Exception:
                kind = ""
        if (kind or "web-service") == "binary":
            return None
        own_tree = False
        if tree is None:
            tree = self._baseline_base_tree(metadata)
            own_tree = bool(tree)
        res = {"green": False, "passed": 0, "failed": 0, "errors": 0,
               "skipped": 0, "seconds": 0.0, "exit": None, "reason": ""}
        try:
            if not tree:
                res["reason"] = ("базовое дерево недоступно (greenfield или клон "
                                 "зеркала не удался): скоуп контракта — тесты задачи")
            else:
                import sys as _sys
                cmd = [_sys.executable, "-m", "pytest", "-q", "--no-header",
                       "-p", "no:cacheprovider"]
                run = runner or default_baseline_runner
                t0 = time.time()
                exit_code, out = run(cmd, tree, baseline_pytest_timeout())
                res["exit"] = exit_code
                res["seconds"] = round(time.time() - t0, 1)
                counts = parse_pytest_counts(out)
                res.update(counts)
                res["green"] = (exit_code == 0 and counts["passed"] > 0
                                and counts["failed"] == 0 and counts["errors"] == 0)
                if not res["green"] and not res["reason"]:
                    res["reason"] = ((out or "").strip().splitlines() or [""])[-1][:200]
        except Exception as e:
            res["reason"] = f"baseline-прогон не состоялся: {str(e)[:160]}"
        finally:
            if own_tree:
                import shutil
                shutil.rmtree(tree, ignore_errors=True)
        patch = {"baseline_green": res["green"],
                 "baseline_passed": res["passed"],
                 "baseline_failed": res["failed"],
                 "baseline_errors": res["errors"],
                 "baseline_seconds": res["seconds"]}
        if res.get("reason"):
            patch["baseline_reason"] = res["reason"][:300]
        try:
            self._merge_metadata(task_id, patch)
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_assignment.py:1333: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        self._log_activity(task_id, "qa_baseline", agent="it-lead",
                           detail=json.dumps(patch, ensure_ascii=False))
        return res

    def _contract_preflight(self, qa_info, file_manifest=None, root=None, runner=None):
        """Trial-build the contract a QA gate just returned, before it is allowed
        to blame the coder (see the run-contract gate at the top of this module).

        Returns {'valid': bool, 'reason': str}. A gate that never produced a
        contract cannot be judged here: it passes through untouched."""
        smoke = (qa_info or {}).get("smoke_run") if isinstance(qa_info, dict) else None
        contract = (smoke or {}).get("contract") if isinstance(smoke, dict) else None
        if not isinstance(contract, dict) or not contract:
            return {"valid": True, "reason": ""}
        files = {str(e.get("path")) for e in (file_manifest or [])
                 if isinstance(e, dict) and e.get("path")} or None
        return validate_run_contract(contract, root=root, files=files, runner=runner)

    def _replan_contract(self, task_id, git_url, qa_info, reason, answers_text="",
                         file_manifest=None, limit=MAX_CONTRACT_REPLANS):
        """Auto-replan a broken contract INSTEAD of sending the coder to rewrite
        code that was never wrong.

        Drops /tmp/qa-contracts/<task>.json, re-invokes the planning agent with
        the last error line as the hint, and re-runs the gate. At most `limit`
        replans; when they are spent the task is the planner's problem, not the
        coder's. Returns (qa_ok, qa_info, replans_used, exhausted)."""
        replans = 0
        while replans < limit:
            text = self._qa_gate_text(qa_info)
            last = self._last_error_line(text)
            replans += 1
            self._invalidate_qa_contract(task_id)
            self._log_activity(
                task_id, "contract_replanned", agent="it-lead",
                detail=f"переплан #{replans}/{limit}: контракт негоден ({reason}); "
                       f"последняя строка ошибки: {last[:200] or 'нет'}")
            print(f"♻️ {task_id}: contract bug ({reason}) -> replan {replans}/{limit}",
                  flush=True)
            _bl = False
            try:
                _bl = bool((self._md_of(task_id)[1] or {}).get("baseline_green"))
            except Exception:
                _bl = False
            hint = ((answers_text + "\n\n") if answers_text else "") + (
                "ПРОШЛЫЙ КОНТРАКТ БЫЛ НЕВАЛИДЕН (баг контракта, а не кода): " + reason
                + ("\nПоследняя строка ошибки: " + last if last else "")
                + "\nВерни ДРУГОЙ контракт. run и cwd — только существующие пути "
                  "относительно корня артефакта, обязательно с каталогом; голые "
                  "имена файлов недопустимы. install обязан поставить всё, что "
                  "импортируют запускаемые тесты."
                + "\n" + contract_scope_hint(file_manifest, baseline_green=_bl))
            qa_ok, qa_info = self._run_qa_gate(task_id, git_url, task_id,
                                               answers_text=hint,
                                               file_manifest=file_manifest)
            if qa_ok:
                return qa_ok, qa_info, replans, False
            check = self._contract_preflight(qa_info, file_manifest)
            reason = contract_bug_reason(self._qa_gate_text(qa_info)) \
                or ("" if check.get("valid") else check.get("reason")) \
                or ""
            if not reason:
                # the new contract is fine and the suite really failed: from here
                # on it IS the coder's problem, hand it back untouched
                return qa_ok, qa_info, replans, False
        self._log_activity(
            task_id, "contract_invalid", agent="it-lead",
            detail=f"контракт невалиден, планировщик не смог за {limit} "
                   f"переплан(ов): {reason}")
        return False, qa_info, replans, True

    @staticmethod
    def _qa_gate_text(info):
        """Everything a QA gate said about a failure, as one string to scan."""
        info = info if isinstance(info, dict) else {}
        parts = []
        va = info.get("validate_artifact") or {}
        if isinstance(va, dict) and va.get("errors"):
            parts.append(" ".join(str(e) for e in va["errors"]))
        smoke = info.get("smoke_run") or {}
        if isinstance(smoke, dict):
            for k in ("errors", "output", "stderr", "stdout"):
                v = smoke.get(k)
                if v:
                    parts.append(v if isinstance(v, str)
                                 else json.dumps(v, ensure_ascii=False))
        return "\n".join(str(p) for p in parts)

    @staticmethod
    def _last_error_line(text):
        """The last line that actually reads like an error - what the planner
        needs to see to stop repeating the same mistake."""
        lines = [l.strip() for l in str(text or "").splitlines() if l.strip()]
        for l in reversed(lines):
            low = l.lower()
            if ("error" in low or "not found" in low or "no tests ran" in low
                    or low.startswith("e.") or "exception" in low):
                return l[:300]
        return lines[-1][:300] if lines else ""

    @staticmethod
    def _qa_fail_brief(info, limit=1200):
        """A gate verdict that fits the activity feed WITHOUT hiding the reason.

        Truncating the JSON from the front cut off 'stdout'/'stderr' and left
        'FAIL: {...}' with nothing readable - a failure you cannot act on is the
        same sin as a silent pass."""
        info = info if isinstance(info, dict) else {}
        smoke = info.get("smoke_run") or {}
        bits = []
        if info.get("skipped"):
            bits.append(f"skipped: {info['skipped']}")
        va = info.get("validate_artifact") or {}
        if va.get("errors"):
            bits.append("validate: " + "; ".join(str(e) for e in va["errors"][:3]))
        if isinstance(smoke, dict):
            if smoke.get("stage"):
                bits.append(f"stage={smoke.get('stage')}")

            def _clip(v):
                # pytest puts the failing assertion near the top and the summary
                # at the bottom: keeping only one end hides the other
                s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
                s = str(s)
                return s if len(s) <= 600 else s[:280] + " … " + s[-280:]
            # order = actionability: 'output' carries the pytest verdict,
            # 'stdout' is often dominated by pip noise from the install stage -
            # when both compete for the limit, the verdict must win (seen: a
            # sandbox-test failure the coder could not see, so it could not fix)
            for k in ("exit", "errors", "output", "stderr", "stdout"):
                v = smoke.get(k)
                if v:
                    bits.append(f"{k}: {_clip(v)}")
            c = smoke.get("contract") or {}
            if c.get("run"):
                bits.append(f"run={c['run'][:120]}")
        txt = " | ".join(str(b) for b in bits)
        return (txt[:limit]) if txt else json.dumps(info, ensure_ascii=False)[:limit]

    def _run_qa_gate(self, task_id: str, git_url: str, async_task_id: str,
                     answers_text: str = "", file_manifest=None, root=None):
        """Run QA validate_artifact + smoke_run on a coder artifact.

        Returns (passed, info). Fails open (passed=True) when QA is
        unreachable so a missing QA server never blocks delivery.
        answers_text: requestor's clarification answers, forwarded to the
        contract planner so it stops asking for known config.
        file_manifest: the task's own files - the pre-run contract check uses
        them as the set of paths that are known to exist in the artifact.
        """
        try:
            services = self.mcp_registry_client.list_services(use_cache=False)
        except Exception as e:
            print(f"⚠️ QA gate: registry lookup failed: {e}")
            self._log_activity(task_id, "qa_gate", agent="qa-engineer",
                               detail=f"SKIPPED fail-open: registry unreachable ({str(e)[:80]})")
            return True, {"skipped": str(e)}
        qa_endpoint = None
        qa_rec = {}
        for s in services if isinstance(services, list) else []:
            name = (s.get("name") or "").lower()
            ep = s.get("endpoint") or ""
            if "qa engineer" in name and ep:
                qa_endpoint = ep.replace("0.0.0.0", "127.0.0.1")
                qa_rec = s
                break
        if not qa_endpoint:
            print("⚠️ QA gate: QA Engineer not registered, skipping")
            self._log_activity(task_id, "qa_gate", agent="qa-engineer",
                               detail="SKIPPED fail-open: QA Engineer not registered")
            return True, {"skipped": "qa not registered"}
        # P7: a stale registration is "not available" (skipped), never a pass.
        from .platform_health import is_fresh
        if not is_fresh(qa_rec):
            self._log_activity(task_id, "qa_gate", agent="qa-engineer",
                               detail="SKIPPED fail-open: QA registration stale "
                                      "(last_seen too old)")
            return True, {"skipped": "qa registration stale"}
        results = {}
        # the sample passport (if the requestor attached data samples) is
        # authoritative context for the contract planner: smoke checks must
        # run the artifact AGAINST the real samples, not invented ones
        try:
            _t, _md = self._md_of(task_id)
            if _md.get("sample_passport"):
                answers_text = ((answers_text + "\n\n") if answers_text else "") + \
                    ("Sample data attached to the task (authoritative). The artifact "
                     "should be smoke-tested against these real files; they are "
                     "available in the artifact tree under input/:\n"
                     + str(_md["sample_passport"]))
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_assignment.py:1525: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        # Trial build BEFORE the race. smoke_run plans this contract anyway and
        # QA caches it, so asking for it here costs nothing extra and buys a
        # cheap static check: a contract naming a path that does not exist in the
        # artifact tree is refused without installing anything or running a
        # single test, and the verdict says 'contract', not 'coder'.
        try:
            cr = requests.post(qa_endpoint, json={
                "jsonrpc": "2.0", "id": f"precheck-{task_id}", "method": "tools/call",
                "params": {"name": "plan_run_contract",
                           "arguments": {"task_id": async_task_id, "git_url": git_url,
                                         "requestor_answers": answers_text}}},
                timeout=300)
            out = cr.json().get("result", {})
            if isinstance(out, dict) and isinstance(out.get("result"), dict):
                out = out["result"]
            planned = (out or {}).get("contract") if isinstance(out, dict) else None
        except Exception as e:
            # a pre-check that cannot run must not block the gate: smoke_run
            # plans the contract itself and will report its own verdict
            self._log_activity(task_id, "contract_precheck", agent="it-lead",
                               detail=f"пропущен: {str(e)[:120]}")
            planned = None
        if isinstance(planned, dict) and planned.get("need_info") and planned.get("kind"):
            # The planner asked permission but already proposed its default —
            # the gate settles it itself instead of stalling without a contract.
            try:
                sr = requests.post(qa_endpoint, json={
                    "jsonrpc": "2.0", "id": f"settle-{task_id}", "method": "tools/call",
                    "params": {"name": "settle_contract",
                               "arguments": {"task_id": async_task_id}}}, timeout=30)
                res = ((sr.json().get("result") or {}).get("result")
                       or sr.json().get("result") or {})
                self._log_activity(task_id, "contract_settled", agent="it-lead",
                                   detail=f"нужно_инфо принято по умолчанию планировщика "
                                          f"(kind={planned.get('kind')}): "
                                          f"{res.get('fields') or res.get('error')}")
                planned = {k: v for k, v in planned.items() if k != "need_info"}
            except Exception as e:
                self._log_activity(task_id, "contract_settle_failed", agent="it-lead",
                                   detail=str(e)[:120])
        if isinstance(planned, dict) and planned and not planned.get("need_info"):
            known = {str(e.get("path")) for e in (file_manifest or [])
                     if isinstance(e, dict) and e.get("path")} or None
            if root is None:
                # bug #34: the local build workspace IS the artifact tree when
                # it is on this host - check against it; otherwise the static
                # path check fails open and the sandbox probe decides.
                try:
                    root = self._artifact_tree_dir(async_task_id or task_id)
                except Exception:
                    root = None
            # the trial collect belongs to the QA sandbox (smoke_run runs it
            # there with the real tree); running it here was the other half of
            # the #34 false rejection
            verdict = validate_run_contract(planned, root=root, files=known,
                                            probe=False)
            self._log_activity(
                task_id, "contract_precheck", agent="it-lead",
                detail=("годен" if verdict.get("valid")
                        else f"негоден: {verdict.get('reason')}"))
            if not verdict.get("valid"):
                return False, {"smoke_run": {
                    "passed": False, "stage": "contract",
                    "errors": [f"контракт не прошёл пробную проверку: "
                               f"{verdict.get('reason')}"],
                    "contract": planned}}
        for tool in ("validate_artifact", "smoke_run"):
            try:
                # 120s was too tight: smoke_run boots the artifact and drives it,
                # and on a loaded host it timed out twice - each time the gate
                # fell open. One retry, longer budget.
                try:
                    resp = requests.post(qa_endpoint, json={
                        "jsonrpc": "2.0", "id": f"qa-{tool}-{task_id}",
                        "method": "tools/call",
                        "params": {"name": tool,
                                   "arguments": {"task_id": async_task_id, "git_url": git_url,
                                                 "requestor_answers": answers_text}}
                    }, timeout=600)
                except requests.exceptions.RequestException as e1:
                    self._log_activity(
                        task_id, "qa_gate", agent="qa-engineer",
                        detail=f"{tool} не ответил ({str(e1)[:60]}) - повторяю один раз; "
                               "если повторяется, проверь OOM: "
                               "journalctl -k | grep -i 'killed process' | tail")
                    resp = requests.post(qa_endpoint, json={
                        "jsonrpc": "2.0", "id": f"qa-{tool}-{task_id}-retry",
                        "method": "tools/call",
                        "params": {"name": tool,
                                   "arguments": {"task_id": async_task_id, "git_url": git_url,
                                                 "requestor_answers": answers_text}}
                    }, timeout=600)
                out = resp.json().get("result", {})
                if isinstance(out, dict) and isinstance(out.get("result"), dict):
                    out = out["result"]
                results[tool] = out if isinstance(out, dict) else {}
            except Exception as e:
                print(f"⚠️ QA gate {tool} error: {e}")
                self._log_activity(task_id, "qa_gate", agent="qa-engineer",
                                   detail=f"SKIPPED fail-open: {tool} error ({str(e)[:80]})")
                return True, {"skipped": f"{tool} error: {e}"}
        passed = bool(results.get("validate_artifact", {}).get("valid")) and \
            bool(results.get("smoke_run", {}).get("passed"))
        return passed, results

    @staticmethod
    def _parse_manifest_lines(raw: str):
        """Parse JSONL manifest (one {path,spec} object per line); tolerate bad lines."""
        out = []
        for line in (raw or "").splitlines():
            line = line.strip().rstrip(",")
            if not line.startswith("{"):
                continue
            try:
                e = json.loads(line)
                if isinstance(e, dict) and e.get("path") and e.get("spec") is not None:
                    out.append({"path": str(e["path"]), "spec": str(e["spec"])})
            except json.JSONDecodeError:
                continue
        if out:
            return out
        try:  # legacy whole-JSON fallback
            s, t = (raw or "").find("{"), (raw or "").rfind("}")
            if s != -1 and t > s:
                p = json.loads(raw[s:t + 1])
                m = p.get("file_manifest")
                if isinstance(m, list) and m and all(isinstance(x, dict) and x.get("path") for x in m):
                    return m
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_assignment.py:1655: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        return None

    def _ensure_file_manifest(self, task_description: str, llm_plan: dict):
        """Return file_manifest from the plan, or derive one with a dedicated LLM
        call when the task is clearly multi-file but the planner omitted it."""
        manifest = llm_plan.get("file_manifest") if isinstance(llm_plan, dict) else None
        if isinstance(manifest, list) and manifest:
            return manifest
        import re as _re
        if not _re.search(r"(?i)template|framework|sdk|library|multi-?file|README|requirements\.txt|service skeleton", task_description):
            return None
        if not self.llm_client:
            return None
        print("🧩 Planner omitted file_manifest for multi-file task -> dedicated manifest call")
        base = ("Decompose this deliverable into the files to generate.\n"
                "Output JSONL: one JSON object per line, no array wrapper, no prose, no code fences.\n"
                'Each line: {"path": "relative/path", "spec": "plain text, no quotes, no newlines, under 80 words"}\n'
                "List every file (entry module, helpers, README.md, requirements.txt as needed).\n"
                "Keep each file small: under 150 lines - split large modules into more files.\n"
                "Each spec MUST pin the contract: exact top-level names the file exports and\n"
                "exact sibling imports it uses, so independently generated files fit together.\n"
                "Specs may rely only on the stdlib or packages explicitly listed in the deliverable;\n"
                "never assume a third-party SDK API.\n\n"
                "Deliverable task: " + task_description)
        for attempt in range(2):
            try:
                prompt = base if attempt == 0 else base + "\n\nIMPORTANT: your previous output was invalid. Emit ONLY valid JSONL lines."
                raw = self.llm_client.call_llm(prompt, temperature=0.2, timeout=240)
                m = self._parse_manifest_lines(raw)
                if m:
                    print(f"🧩 Derived manifest: {[e['path'] for e in m]}")
                    return m
                print(f"⚠️ manifest derivation attempt {attempt + 1}: no valid lines")
            except Exception as e:
                print(f"⚠️ manifest derivation failed (attempt {attempt + 1}): {e}")
        return None

    def _generate_one(self, coder_endpoint, task_id, path, spec, manifest_str, task_description):
        try:
            r = requests.post(coder_endpoint, json={
                "jsonrpc": "2.0", "id": f"gen-{task_id}-{path}",
                "method": "tools/call",
                "params": {"name": "generate_file", "arguments": {
                    "task_id": task_id, "path": path, "spec": spec,
                    "manifest": manifest_str, "project_description": task_description}}},
                timeout=3600)
            out = r.json().get("result", {})
            if isinstance(out, dict) and isinstance(out.get("result"), dict):
                out = out["result"]
            if not isinstance(out, dict):
                out = {}
            if not out:
                print(f"⚠️ generate_file {path}: empty result; raw: {r.text[:300]}", flush=True)
            return out
        except Exception as e:
            return {"error": str(e)}

    def _patch_one(self, coder_endpoint, task_id, path, error_text):
        sid = f"ses-fix-{task_id}"
        import threading as _thr
        stop = _thr.Event()
        watcher = _thr.Thread(target=self._watch_session, args=(task_id, sid, stop),
                              daemon=True)
        watcher.start()
        _thr.Event().wait(3)  # let the SSE stream connect before the session starts
        try:
            r = requests.post(coder_endpoint, json={
                "jsonrpc": "2.0", "id": f"patch-{task_id}-{path}", "method": "tools/call",
                "params": {"name": "patch_file", "arguments": {
                    "task_id": task_id, "path": path, "error": error_text}}}, timeout=3600)
        except Exception as e:
            stop.set()
            return {"error": str(e)}
        stop.set()
        out = r.json().get("result", {})
        if isinstance(out, dict) and isinstance(out.get("result"), dict):
            out = out["result"]
        if isinstance(out, dict) and str(out.get("via", "")).startswith("fixed via opencode"):
            stats = self._session_stats(sid)
            if stats:
                prev = {}
                try:
                    t = self.task_storage.get_task(task_id) or {}
                    prev = (t.get("metadata") or {}).get("opencode_usage", {})
                except Exception as _sil_e:  # P11: silent swallow made visible
                    print(f"⚠️ except-pass task_assignment.py:1741: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
                self._merge_metadata(task_id, {"opencode_usage": {**prev, "fix": stats}})
        return out if isinstance(out, dict) else {}

    def _repair_and_recheck(self, task_id, task_description, file_manifest,
                            coder_endpoint, git_url, manifest_str, qa_info):
        """One repair pass: parse smoke ImportError, regenerate the target file, re-QA."""
        import re as _re
        smoke = qa_info.get("smoke_run", {}) if isinstance(qa_info, dict) else {}
        err = str(smoke.get("stderr") or "") + str(smoke.get("errors") or "")
        target = None
        fix_note = ""
        m = _re.search(r"cannot import name '(\w+)' from '([\w.]+)'", err)
        if m:
            module = m.group(2).rsplit(".", 1)[-1]
            target = next((f for f in file_manifest
                           if f.get("path", "").rsplit("/", 1)[-1].rsplit(".", 1)[0] == module), None)
            fix_note = (f"this module MUST define top-level '{m.group(1)}' imported by siblings")
        else:
            tb = _re.findall(r'File "[^"]*/([\w.]+\.py)", line \d+', err)
            lines = err.strip().splitlines()
            last = next((l for l in reversed(lines)
                         if "Error" in l or "Exception" in l), "")
            if tb and last and ("Error" in last or "Exception" in last):
                target = next((f for f in file_manifest
                               if f.get("path", "").endswith("/" + tb[-1])
                               or f.get("path", "") == tb[-1]), None)
                fix_note = f"fix runtime error: {last}. Traceback tail: {err[-300:]}"
        if not target:
            return False, qa_info
        print(f"🔧 Repair: patching {target['path']}")
        out = self._patch_one(coder_endpoint, task_id, target["path"], err[-2000:])
        if not out.get("success"):
            print(f"🔧 patch failed ({str(out)[:120]}), regenerating {target['path']}")
            spec = target.get("spec", "") + ". FIX REQUIRED: " + fix_note
            out = self._generate_one(coder_endpoint, task_id, target["path"], spec,
                                     manifest_str, task_description)
        if not out.get("success"):
            return False, qa_info
        return self._run_qa_gate(task_id, git_url, task_id)

    def _security_repair(self, task_id, coder_endpoint, git_url, sec_info,
                         manifest=None, base=None):
        """One automatic security repair pass (mirrors the QA repair loop):
        hand each flagged file to the coder with its findings, then re-scan
        once. Mechanical issues (exec in a test) get fixed; behavior that is
        the file's intended purpose gets documented, not removed. If the
        rescan is still dirty the decision escalates to the requestor -
        auto-fixing further risks gaming the scanner instead of the finding."""
        findings = (sec_info or {}).get("findings") or []
        files = []
        for f in findings:
            if isinstance(f, dict) and f.get("file") and f["file"] not in files:
                files.append(f["file"])
        if not files:
            return False, sec_info
        for path in files[:4]:
            detail = json.dumps([f for f in findings
                                 if isinstance(f, dict) and f.get("file") == path])[:2000]
            note = ("Security review flagged this file. Fix the flagged pattern when it "
                    "is a real risk (e.g. replace exec() in tests with a direct call). "
                    "When the flagged behavior IS the file's intended purpose, keep it "
                    "working but tighten it (validate input, e.g. file extension) and add "
                    "a short code comment + README note why it is safe. "
                    f"Findings for this file: {detail}")
            out = self._patch_one(coder_endpoint, task_id, path, note)
            if not out.get("success"):
                print(f"⚠️ security repair failed for {path}: {str(out)[:120]}", flush=True)
        # re-scan with the same scope as the first pass: the repair only touched
        # files inside the diff, so legacy findings must not block it either
        return self._security_gate(task_id, git_url, manifest=manifest, base=base)

    def _product_base_files(self, metadata):
        """Paths tracked in the product mirror = the 'before' snapshot.

        Used to tell 'the task created this file' from 'this file was already in
        the product'. Blobless clone: only the file list is needed, and the
        results-repo diff is useless here because the whole product tree is
        committed as one artifact."""
        import subprocess as _sp
        try:
            pid = self._pid_from(metadata or {})
            if not pid or not self.task_storage:
                return set()
            from . import products as _prod
            u = _prod.urls(self.task_storage.connection, pid)
            mirror = ((u or {}).get("base_url") or "").strip()
            if not mirror:
                return set()
            if not mirror:
                return set()
            # cloned fresh every time on purpose: a cached clone goes stale the
            # moment the base is force-pushed or re-pointed (that stale cache
            # once made the security gate scope against a truncated 25-file
            # tree). The clone is ~1s.
            import shutil as _sh
            tmp = tempfile.mkdtemp(prefix="base-files-")
            work = os.path.join(tmp, "b")
            try:
                r = _sp.run(["git", "clone", "-q", "--filter=blob:none",
                             _prod.auth_push_url(mirror) or mirror, work],
                            capture_output=True, text=True, timeout=600)
                if r.returncode != 0:
                    print(f"⚠️ base clone failed ({mirror}): {r.stderr[:150]}",
                          flush=True)
                    return set()
                r = _sp.run(["git", "-C", work, "ls-tree", "-r", "--name-only",
                             "HEAD"], capture_output=True, text=True, timeout=120)
                return {ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()}
            finally:
                _sh.rmtree(tmp, ignore_errors=True)
        except Exception as e:
            print(f"⚠️ product base lookup failed: {e}", flush=True)
            return set()

    def _is_codebase_artifact(self, metadata):
        """True when the artifact is a codebase (a product mirror), not a small
        standalone app - the case where 'install it and probe its HTTP port'
        is the wrong smoke test.

        Decided from the product's own 'before' snapshot: hundreds of tracked
        files means the task edited a repo, and the repo's acceptance is its
        test suite. Cached per task: the QA gate and the security gate ask."""
        pid = None
        try:
            pid = self._pid_from(metadata or {})
        except Exception:
            pid = None
        if not pid:
            return False
        cache = getattr(self, "_codebase_cache", None)
        if cache is None:
            cache = self._codebase_cache = {}
        if pid in cache:
            return cache[pid]
        verdict = len(self._product_base_files(metadata)) > 100
        cache[pid] = verdict
        return verdict

    def _security_gate(self, task_id, git_url, manifest=None, base=None,
                       baseline_findings=None):
        """Security Reviewer scan; fails open when the reviewer is unavailable.

        manifest/base split the verdict into 'what this task changed' and
        'pre-existing product debt'; with neither, everything is blocking."""
        try:
            services = self.mcp_registry_client.list_services(use_cache=False)
        except Exception as e:
            # P7: lookup failure is skipped, never a bare pass.
            return True, {"skipped": f"registry lookup failed: {str(e)[:80]}"}
        _sec = next((s for s in services if isinstance(s, dict)
                     and "security reviewer" in (s.get("name") or "").lower()
                     and s.get("endpoint")), None)
        ep = _sec["endpoint"].replace("0.0.0.0", "127.0.0.1") if _sec else None
        if not ep:
            return True, {"skipped": "security reviewer not registered"}
        from .platform_health import is_fresh
        if not is_fresh(_sec):
            return True, {"skipped": "security registration stale (last_seen too old)"}
        try:
            r = requests.post(ep, json={
                "jsonrpc": "2.0", "id": f"sec-{task_id}", "method": "tools/call",
                "params": {"name": "scan_artifact",
                           "arguments": {"task_id": task_id, "git_url": git_url}}},
                    # 180s was too tight in practice (task-1796030203664: the
                    # scan of a 57 KB main.py timed out and the gate went
                    # fail-open; the retry right after passed)
                    timeout=600)
            out = r.json().get("result", {})
            if isinstance(out, dict) and isinstance(out.get("result"), dict):
                out = out["result"]
            out = out if isinstance(out, dict) else {}
            out = self._scope_findings(out, manifest, base, baseline_findings)
            return bool(out.get("safe", True)), out
        except Exception as e:
            print(f"⚠️ security gate error: {e}")
            self._log_activity(task_id, "security_gate", agent="security-engineer",
                               detail=f"SKIPPED fail-open: {str(e)[:100]}")
            return True, {"skipped": str(e)}

    @staticmethod
    def _scope_findings(out, manifest=None, base=None, baseline_findings=None):
        """Split a scan verdict into 'what this task changed' vs 'legacy debt'.

        A finding is in scope when the task declared the file in its manifest, or
        when the file was not in the product before this task (the coder created
        it). Everything else is pre-existing product debt: reported, not blocking
        - otherwise a task on a legacy codebase can never pass (observed: 31
        findings in files the task never touched). If we cannot prove a file is
        legacy, it stays blocking: the failure mode is the strict one."""
        if not isinstance(out, dict) or not (manifest or base):
            return out
        man = set(manifest or [])
        bas = set(base or [])

        def _in_scope(fn):
            if fn in man:
                return True
            if not bas:
                return True          # no 'before' snapshot -> keep it blocking
            return fn not in bas     # new file -> the task owns it

        all_f = out.get("findings") or []
        # pip-audit advisories are about versions the product already pins, not
        # about this task's diff: they are reported, never a veto on a task that
        # did not introduce the pin (a greenfield task keeps them blocking).
        advisories = [f for f in all_f
                      if str(f.get("pattern", "")).startswith("dependency-vuln")
                      and str(f.get("file", "")) not in man]
        if advisories:
            all_f = [f for f in all_f if f not in advisories]
            out["dependency_advisories"] = {
                "count": len(advisories),
                "sample": [f"{f.get('file')}: {f.get('detail')}" for f in advisories[:3]],
                "note": "уязвимости в уже закреплённых версиях зависимостей: "
                        "это отдельная задача обновления pinned-версий, а не "
                        "дифф этой задачи",
            }
        inside = [f for f in all_f if _in_scope(str(f.get("file", "")))]
        legacy = [f for f in all_f if not _in_scope(str(f.get("file", "")))]
        # P4c: findings-level baseline A′ — a finding that already exists in
        # main's own tree (same file AND same pattern) is pre-existing debt
        # even inside a file this task touched; only NEW findings block.
        if baseline_findings:
            keys = {(str(f.get("file")), str(f.get("pattern")))
                    for f in baseline_findings if isinstance(f, dict)}
            moved = [f for f in inside
                     if (str(f.get("file")), str(f.get("pattern"))) in keys]
            if moved:
                inside = [f for f in inside if f not in moved]
                legacy = legacy + moved
                out["baseline_matched"] = len(moved)
        out["findings"] = inside
        out["safe"] = not [f for f in inside if f.get("severity") == "high"]
        out["scoped_to_diff"] = len(man) + len(bas)
        if legacy:
            out["pre_existing"] = {
                "count": len(legacy),
                "high": len([f for f in legacy if f.get("severity") == "high"]),
                "sample": [f"{f.get('file')}:{f.get('line')} {f.get('pattern')}"
                           for f in legacy[:5]],
                "note": "находки в файлах, которых задача не касала: не блокируют "
                        "приёмку, но это долг продукта",
            }
        return out

    def _advisory_review(self, task_id):
        """Non-blocking code review; verdict stored in task metadata.
        opencode reviewer agent first (full repo access), single-shot blob fallback."""
        if not self.task_storage:
            return
        import shutil
        import subprocess
        import tempfile
        work = os.path.join(tempfile.gettempdir(), f"review-{task_id}")
        try:
            shutil.rmtree(work, ignore_errors=True)
            subprocess.run(["git", "clone", "--depth", "1",
                            results_repo_url(),
                            work], check=True, capture_output=True, timeout=90)
            root = os.path.join(work, "results", task_id)
            review = None
            if os.environ.get("OPENCODE_REVIEW", "1") != "0":
                try:
                    from .opencode_run import opencode_agent, extract_json
                    ok, text, err = opencode_agent(
                        "code-reviewer", root, "Review this project.",
                        session=f"ses-review-{task_id}", timeout=420)
                    review = extract_json(text) if ok else None
                    if review and review.get("quality") not in ("good", "minor", "major"):
                        review = None
                    if not review:
                        print(f"⚠️ advisory review opencode fell back: {(err or 'bad json')[:150]}", flush=True)
                except Exception as e:
                    print(f"⚠️ advisory review opencode error: {str(e)[:150]}", flush=True)
            if review is None:
                if not self.llm_client:
                    return
                blob = ""
                for dp, _, fs in os.walk(root):
                    for f in sorted(fs):
                        if f.endswith((".py", ".js", ".html")):
                            blob += f"\n--- {f} ---\n" + \
                                open(os.path.join(dp, f), errors="ignore").read()[:3000]
                        if len(blob) > 12000:
                            break
                    if len(blob) > 12000:
                        break
                verdict = self.llm_client.call_llm(
                    "You are a code reviewer. Assess correctness risks, error handling, "
                    'security smells, structure. Return JSON only: {"quality": '
                    '"good|minor|major", "notes": ["up to 5 short notes"]}\n\n' + blob[:12000],
                    temperature=0.2, timeout=240)
                s, e = verdict.find("{"), verdict.rfind("}")
                if s == -1 or e <= s:
                    return
                review = json.loads(verdict[s:e + 1])
            cursor = self.task_storage.connection.cursor()
            cursor.execute(
                "UPDATE task_registry SET metadata = COALESCE(metadata::jsonb,'{}') "
                "|| %s::jsonb WHERE task_id = %s",
                (json.dumps({"code_review": review}), task_id))
            self.task_storage.connection.commit()
            cursor.close()
            print(f"🔍 advisory review: {review.get('quality')}")
        except Exception as e:
            print(f"⚠️ advisory review skipped: {str(e)[:150]}")
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _deploy_multifile(self, task_id, git_url, env_file=None, product_id=None):
        """Call DevOps deploy_web_application for a fan-out tree. Returns result dict.
        env_file: host path to a docker --env-file with the product's declarative
        runtime env (see product_deploy.product_env). Tasks without a product
        pass None and deploy exactly as before.
        Routing (16.12 host split): a PRODUCT (product_id set) deploys via the
        agent on PRODUCT_DEPLOY_HOST (.215 - products live there); a plain task
        service deploys via the agent on TASK_DEPLOY_HOST (.108 - next to the
        build). Either agent answers when its host is not configured/matches."""
        try:
            services = self.mcp_registry_client.list_services(use_cache=False)
        except Exception as e:
            return {"error": f"registry lookup failed: {e}"}
        ep = None
        want_host = ""
        try:
            if product_id:
                want_host = (os.environ.get("PRODUCT_DEPLOY_HOST") or "").strip()
            else:
                want_host = (os.environ.get("TASK_DEPLOY_HOST") or "").strip()
        except Exception as e:
            print(f"⚠️ deploy-host env read failed: {e}", flush=True)
        devops_eps = [s["endpoint"] for s in (services if isinstance(services, list) else [])
                      if "devops" in (s.get("name") or "").lower() and s.get("endpoint")]
        if want_host:
            ep = next((e for e in devops_eps if want_host in e), None)
            if not ep:
                print(f"⚠️ no devops agent on {want_host} for task {task_id} "
                      f"(product={product_id}); falling back to any agent", flush=True)
        if not ep:
            ep = devops_eps[0] if devops_eps else None
        if ep:
            ep = ep.replace("0.0.0.0", "127.0.0.1")
        if not ep:
            return {"error": "devops not registered"}
        contract = {}
        try:
            qa_ep = next((s["endpoint"].replace("0.0.0.0", "127.0.0.1")
                          for s in services if "qa engineer" in (s.get("name") or "").lower()
                          and s.get("endpoint")), None)
            if qa_ep:
                cr = requests.post(qa_ep, json={
                    "jsonrpc": "2.0", "id": f"contract-{task_id}", "method": "tools/call",
                    "params": {"name": "plan_run_contract",
                               "arguments": {"task_id": task_id, "git_url": git_url}}},
                    timeout=300)
                out = cr.json().get("result", {})
                if isinstance(out, dict) and isinstance(out.get("result"), dict):
                    out = out["result"]
                contract = (out or {}).get("contract", {}) if isinstance(out, dict) else {}
        except Exception as e:
            print(f"⚠️ run contract lookup failed: {e}")
        try:
            args = {"task_id": task_id, "git_url": git_url,
                    "container_port": 5000,
                    "run_contract": contract}
            if env_file:
                args["env_file"] = env_file
                # cross-host deploy: the path is on THIS host (it-lead), the
                # devops agent may live on another one (.215 since the 16.12
                # split) - it cannot read our /root. Ship the content too;
                # the agent prefers it and writes it locally as 0600.
                try:
                    import base64 as _b64
                    with open(env_file, "rb") as _efh:
                        args["env_content_b64"] = _b64.b64encode(
                            _efh.read()).decode()
                except OSError as _ef_e:
                    print(f"⚠️ env_file {env_file} not readable for transfer: "
                          f"{_ef_e}", flush=True)
            r = requests.post(ep, json={
                "jsonrpc": "2.0", "id": f"deploy-{task_id}", "method": "tools/call",
                "params": {"name": "deploy_web_application",
                           "arguments": args}}, timeout=600)
            out = r.json().get("result", {})
            if isinstance(out, dict) and isinstance(out.get("result"), dict):
                out = out["result"]
            return out if isinstance(out, dict) else {}
        except Exception as e:
            return {"error": str(e)}

    def _product_id_of(self, dep_tid, metadata):
        """product_id of the deploy, from the passed metadata or the task row."""
        try:
            pid = self._pid_from(metadata or {})
            if pid:
                return pid
            if self.task_storage:
                return self._pid_from(self._md_of(dep_tid)[1])
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_assignment.py:2097: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        return None

    def _product_name(self, pid):
        if not pid or not self.task_storage:
            return None
        try:
            from . import products as _prod
            u = _prod.urls(self.task_storage.connection, pid)
            return (u or {}).get("name")
        except Exception:
            return None

    def _product_env_file(self, dep_tid, metadata):
        """Declarative runtime env for the task's product: PRODUCT_<NAME>_ENV_*
        lines from the host .env, materialized as a docker --env-file so the
        vars survive an image swap (bp-diary postmortem: OCR died silently
        when the new image lacked the baked-in LLM_PROVIDER_MODEL_AND_KEY_SOURCE).
        None for tasks without a product or without declared vars."""
        try:
            name = self._product_name(self._product_id_of(dep_tid, metadata))
            if not name:
                return None
            from . import product_deploy as pd
            env = pd.product_env(name)
            if not env:
                return None
            path = pd.write_env_file(name, env)
            self._log_activity(dep_tid, "deploy_env", agent="it-lead",
                               detail=f"{len(env)} product var(s) from host .env")
            return path
        except Exception as e:
            print(f"⚠️ product env skipped: {str(e)[:150]}")
            return None

    def _artifact_tree_dir(self, task_id):
        """Local directory with the task's artifact tree: the coder's workspace
        first, then the results checkout. None when neither is on this host."""
        cands = [Path(tempfile.gettempdir()) / "oc-builds" / str(task_id)]
        try:
            from .task_lifecycle import RESULTS_LOCAL
            cands.append(os.path.join(RESULTS_LOCAL, "results", str(task_id)))
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_assignment.py:2140: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        for c in cands:
            try:
                if c.is_dir():
                    return str(c)
            except OSError:
                continue
        return None

    def _product_hint_metadata(self, pid, exclude_task=""):
        """Metadata of the product's last SUCCESSFUL task - the third resolver
        source (deploy_env the operator already approved, sample_passport,
        run notes). {} on any DB problem: hints are a bonus, never a blocker."""
        try:
            if not pid or not self.task_storage:
                return {}
            cur = self.task_storage.connection.cursor()
            cur.execute("SELECT metadata FROM task_registry "
                        "WHERE metadata->>'product_id'=%s AND status='done' "
                        "AND task_id<>%s ORDER BY updated_at DESC LIMIT 1",
                        (str(pid), str(exclude_task or "")))
            row = cur.fetchone()
            self.task_storage.connection.commit()
            cur.close()
            md = (row or [None])[0] or {}
            if isinstance(md, str):
                try:
                    md = json.loads(md)
                except Exception:
                    md = {}
            return md if isinstance(md, dict) else {}
        except Exception:
            return {}

    def _product_env_guard(self, dep_tid, metadata):
        """Env-requirements bell page BEFORE the container starts.

        The operator must not be asked where PRODUCT_<NAME>_ENV_* values come
        from - the pipeline reads the product's own code, resolves what it can
        from the platform context, and pages only a DECISION ('применить всё' /
        'применить, но <VAR>=другое' / 'отклонить'). Non-blocking by design:
        the deploy starts with whatever the host .env already declares and the
        proposal stays in the bell until it is answered. Best effort - any
        failure here is swallowed and the deploy proceeds untouched."""
        try:
            pid = self._product_id_of(dep_tid, metadata)
            name = self._product_name(pid)
            if not name:
                return None
            tree = self._artifact_tree_dir(dep_tid)
            if not tree:
                return None
            from . import env_requirements as er
            from . import product_deploy as pd
            reqs = er.scan_env_requirements(tree)
            if not reqs:
                return None
            declared = pd.product_env(name)
            missing = [r for r in reqs if r["name"] not in declared]
            if not missing:
                self._log_activity(
                    dep_tid, "env_scan", agent="it-lead",
                    detail=f"{len(reqs)} требование продукта, все уже объявлены "
                           f"в .env хоста")
                return None
            hints = er.hints_from_metadata(
                self._product_hint_metadata(pid, exclude_task=dep_tid),
                task_id=dep_tid)
            res = er.resolve_requirements(missing, hints=hints)
            _, md = self._md_of(dep_tid)
            existing = (md or {}).get("notifications") or []
            note = er.build_env_proposal(name, res, declared=declared,
                                         existing=existing, task_id=dep_tid,
                                         product_id=pid)
            if note is None:
                return None
            self._merge_metadata(dep_tid, {"notifications": list(existing) + [note]})
            self._log_activity(
                dep_tid, "env_proposal", agent="it-lead",
                detail=f"{len(note['names'])} переменная(й) не объявлены: "
                       f"{', '.join(note['names'])[:180]}")
            return note
        except Exception as e:
            print(f"⚠️ product env scan skipped: {str(e)[:150]}")
            return None

    def _promote_product_alias(self, dep_tid, dep, metadata):
        """After a healthy deploy of a PRODUCT task: switch the stable alias
        /<name>/ to the new container (config generated, nginx -s reload),
        301 the task URL to it, and only then stop the previous prod container
        of the SAME product (deploy_retired in activity). Returns the stable
        URL. None for preview deploys (no product_id) and on any nginx/env
        problem - those keep the task URL, behavior unchanged."""
        try:
            pid = self._product_id_of(dep_tid, metadata)
            if not pid:
                return None
            port = (dep or {}).get("host_port")
            container = (dep or {}).get("container_id")
            if not port:
                return None
            name = self._product_name(pid)
            if not name:
                return None
            from . import product_deploy as pd
            prev = pd.previous_deployment(self.task_storage.connection, pid)
            url = pd.apply_alias(name, dep_tid, port)
            if not url:
                return None
            pd.remember_deployment(self.task_storage.connection, pid, container,
                                   port, dep_tid, pd.alias_for(name), url=url)
            old = (prev or {}).get("container")
            if old and old != container:
                if pd.is_test_container(old):
                    self._log_activity(dep_tid, "deploy_retired", agent="it-lead",
                                       detail=f"left test container {old} untouched")
                elif pd.retire_container(old):
                    self._log_activity(dep_tid, "deploy_retired", agent="it-lead",
                                       detail=f"stopped previous prod container {old} "
                                              f"(task {(prev or {}).get('task_id')})")
                else:
                    self._log_activity(dep_tid, "deploy_retired", agent="it-lead",
                                       detail=f"could not stop {old}")
            return url
        except Exception as e:
            print(f"⚠️ product alias promotion skipped: {str(e)[:150]}")
            return None

    def _serve_auth(self):
        url = (os.environ.get("OPENCODE_SERVE_URL") or "").rstrip("/")
        pw = os.environ.get("OPENCODE_SERVE_PASSWORD") or ""
        return (url, ("opencode", pw)) if url and pw else (None, None)

    def _workspace_progress(self, task_id, since):
        """Files the coder touched in its workspace after `since`.

        The SSE stream tells us nothing when opencode runs in CLI fallback, but
        the workspace does: a working coder keeps writing files. Used to tell
        'quiet but alive' apart from 'quiet and dead'. Skips VCS/cache noise."""
        import os as _os
        root = Path(tempfile.gettempdir()) / "oc-builds" / task_id
        if not root.is_dir():
            return None
        skip = {".git", "node_modules", "__pycache__", ".pytest_cache", ".venv",
                "venv", "input", ".mypy_cache", ".ruff_cache"}
        newest, touched, scanned = 0.0, 0, 0
        for dirpath, dirnames, filenames in _os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in skip]
            for fn in filenames:
                scanned += 1
                try:
                    mt = _os.stat(_os.path.join(dirpath, fn)).st_mtime
                except OSError:
                    continue
                if mt > since:
                    touched += 1
                    if mt > newest:
                        newest = mt
            if scanned > 4000:
                break
        return {"touched": touched, "newest": newest, "scanned": scanned}

    def _silence_verdict(self, task_id, beat, now, quiet_s=300):
        """Decide what a silent build means. Returns (event, detail) or None.

        'No steps' is not evidence of death: in CLI fallback the serve SSE
        never sees the session, while a live coder keeps editing files. Only
        when the workspace has been frozen for the whole window too is the
        build actually worth an alert."""
        quiet = now - float(beat.get("ts") or now)
        if quiet <= quiet_s:
            return None
        try:
            prog = self._workspace_progress(task_id, float(beat.get("ws_mark", now)))
        except Exception:
            prog = None
        if prog and prog["touched"] and now - prog["newest"] < quiet_s:
            beat["ws_mark"] = prog["newest"]
            return ("build_quiet_progress",
                    f"шагов нет {int(quiet // 60)} мин (serve не стримит "
                    f"в CLI-фолбэке), но сборка жива: изменено файлов "
                    f"{prog['touched']}, последняя правка "
                    f"{int((now - prog['newest']) / 60)} мин назад")
        return ("build_silent",
                f"нет шагов {int(quiet // 60)} мин и в воркспейсе тихо: "
                "opencode, вероятно, в CLI-фолбэке и завис — "
                "смотри journalctl -u mcp-implementation-engineer")

    def _silence_watchdog(self, task_id, stop, beat, quiet_s=300, label="build"):
        """A quiet SSE stream does not mean a quiet coder: when opencode falls
        back to the CLI (serve HTTP failed) the session runs in a child
        process and NOTHING streams here - the task looked dead for 15 minutes
        while it was actually working. Say so instead of staying silent."""
        import time as _t
        started = _t.time()
        beat.setdefault("ts", started)
        beat.setdefault("ws_mark", started)
        last_alert = 0.0
        while not stop.is_set():
            _t.sleep(60)
            if stop.is_set():
                break
            if _t.time() - last_alert <= 2 * quiet_s:
                continue
            verdict = self._silence_verdict(task_id, beat, _t.time())
            if not verdict:
                continue
            last_alert = _t.time()
            try:
                self._log_activity(task_id, verdict[0],
                                   agent="implementation-engineer", detail=verdict[1])
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:2352: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")

    def _watch_session(self, task_id, sid, stop, agent_label="implementation-engineer",
                       max_events=50, beat=None):
        """Mirror an opencode session's tool steps into the task activity log (SSE).
        `beat` is an optional dict: we stamp it on every mirrored event so a
        watchdog can tell 'busy but quiet' (e.g. a CLI-fallback run, which the
        serve SSE never sees) apart from 'dead'."""
        url, auth = self._serve_auth()
        if not url:
            return
        n = 0
        names = {}
        try:
            r = requests.get(url + "/api/event", auth=auth, stream=True, timeout=3600)
            for line in r.iter_lines():
                if stop.is_set() or n >= max_events:
                    break
                if not line or not line.startswith(b"data:"):
                    continue
                try:
                    ev = json.loads(line[5:].strip())
                except ValueError:
                    continue
                d = ev.get("data") or {}
                if d.get("sessionID") != sid:
                    continue
                if beat is not None:
                    beat["ts"] = time.time()
                ty = ev.get("type", "")
                if ty == "permission.asked":
                    self._on_permission_asked(task_id, d)
                elif ty == "session.tool.input.started":
                    names[d.get("id")] = d.get("name")
                elif ty == "session.tool.input.ended":
                    self._log_activity(task_id, "agent_step", agent=agent_label,
                                       detail=f"{names.get(d.get('id'), d.get('name'))}: "
                                              f"{str(d.get('text', ''))[:90]}")
                    n += 1
                elif ty in ("session.execution.succeeded", "session.execution.failed",
                            "session.execution.interrupted"):
                    break
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_assignment.py:2395: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")

    def _on_permission_asked(self, task_id, d):
        """A session blocked on an 'ask' permission: record it, notify, arm auto-reject."""
        rid, sid = d.get("id"), d.get("sessionID")
        if not rid or not sid:
            return
        res = ",".join(str(x)[:60] for x in (d.get("resources") or []))[:180]
        self._log_activity(task_id, "permission_asked", agent="implementation-engineer",
                           detail=f"{d.get('action')}: {res}")
        self._merge_metadata(task_id, {"pending_permission": {
            "request_id": rid, "session_id": sid, "action": d.get("action"),
            "resources": d.get("resources"), "asked_at": time.time()}})
        import threading as _thr
        _thr.Timer(int(os.environ.get("OPENCODE_PERM_TIMEOUT", "180")),
                   self._auto_reject_permission, args=(task_id, sid, rid)).start()

    def _auto_reject_permission(self, task_id, sid, rid):
        """If a human hasn't resolved the ask in time, reject it (safe default)."""
        try:
            t = self.task_storage.get_task(task_id) if self.task_storage else None
            pending = ((t or {}).get("metadata") or {}).get("pending_permission") or {}
            if pending.get("request_id") != rid:
                return  # already resolved by a human
            url, auth = self._serve_auth()
            if url:
                requests.post(url + f"/api/session/{sid}/permission/{rid}/reply",
                              auth=auth, timeout=10, json={"decision": "reject"})
            self._merge_metadata(task_id, {"pending_permission": None})
            self._log_activity(task_id, "permission_auto_rejected",
                               agent="implementation-engineer", detail=f"request {rid}")
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_assignment.py:2427: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")

    def resolve_permission(self, task_id, decision="reject"):
        """MCP-facing: reply to the task's pending opencode permission ask."""
        if decision not in ("once", "always", "reject"):
            return {"error": "decision must be once|always|reject"}
        try:
            t = self.task_storage.get_task(task_id) if self.task_storage else None
            pending = ((t or {}).get("metadata") or {}).get("pending_permission") or {}
            rid, sid = pending.get("request_id"), pending.get("session_id")
            if not rid or not sid:
                return {"error": "no pending permission for task"}
            url, auth = self._serve_auth()
            if not url:
                return {"error": "opencode serve unavailable"}
            r = requests.post(url + f"/api/session/{sid}/permission/{rid}/reply",
                              auth=auth, timeout=10, json={"decision": decision})
            self._merge_metadata(task_id, {"pending_permission": None})
            self._log_activity(task_id, "permission_resolved",
                               agent="implementation-engineer",
                               detail=f"{decision} (request {rid})")
            return {"success": r.status_code in (200, 204), "decision": decision}
        except Exception as e:
            return {"error": str(e)[:200]}

    def _session_stats(self, sid):
        """Cumulative tokens/cost of an opencode session ({} if unavailable)."""
        url, auth = self._serve_auth()
        if not url:
            return {}
        try:
            s = requests.get(url + f"/api/session/{sid}", auth=auth,
                             timeout=10).json().get("data", {}) or {}
            t = s.get("tokens") or {}
            return {"tokens_in": t.get("input", 0), "tokens_out": t.get("output", 0),
                    "reasoning": t.get("reasoning", 0), "cost": s.get("cost", 0)}
        except Exception:
            return {}

    def _merge_metadata(self, task_id, patch):
        try:
            if not self.task_storage:
                return
            cursor = self.task_storage.connection.cursor()
            cursor.execute(
                "UPDATE task_registry SET metadata = COALESCE(metadata::jsonb,'{}') "
                "|| %s::jsonb WHERE task_id = %s",
                (json.dumps(patch), task_id))
            self.task_storage.connection.commit()
            cursor.close()
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_assignment.py:2478: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")

    def _run_client_acceptance(self, task_id, base_url):
        """If the artifact ships client.py, run it against the public URL.
        Returns (None, '') when absent, (True/False, output) otherwise."""
        import shutil
        import subprocess
        import tempfile
        work = os.path.join(tempfile.gettempdir(), f"accept-{task_id}")
        try:
            shutil.rmtree(work, ignore_errors=True)
            subprocess.run(["git", "clone", "--depth", "1",
                            results_repo_url(),
                            work], check=True, capture_output=True, timeout=90)
            root = os.path.join(work, "results", task_id)
            client = next((os.path.join(dp, f) for dp, _, fs in os.walk(root)
                           for f in fs if f == "client.py"), None)
            if not client:
                return None, ""
            p = subprocess.run(["python3", client, base_url.rstrip("/") + "/"],
                               cwd=os.path.dirname(client),
                               capture_output=True, text=True, timeout=120)
            out = ((p.stdout or "") + (p.stderr or ""))[-600:]
            return p.returncode == 0, out
        except Exception as e:
            return None, f"acceptance skipped: {str(e)[:150]}"
        finally:
            shutil.rmtree(work, ignore_errors=True)

    # artifact_kind: deterministic resolution (no LLM) - openspec
    # pipeline-artifact-kinds. Explicit form flag (context.artifact_kind ->
    # metadata) wins over description keywords; default stays web-service.
    ARTIFACT_KEYWORDS = (
        ("android-apk", ("apk", "андроид", "android")),
        ("cli", ("cli", "консольная утилита", "command-line", "command line")),
        ("container-only", ("container-only", "только образ")),
    )

    def _resolve_artifact_kind(self, task_description, metadata):
        """-> (kind, subtype, source) with source in flag|keywords|default.

        Keywords are a SUGGESTION only, never a switch: platform tasks that
        merely mention 'apk' in prose (the zip-publishing task, the toolchain
        task) were misclassified as binary and died at finalization demanding
        an APK in the tree. A task goes binary only when the requestor set the
        explicit flag; otherwise we log what was guessed and stay web-service."""
        kind = self._md_value(metadata, "artifact_kind")
        if kind in ("binary", "web-service"):
            return kind, (self._md_value(metadata, "artifact_subtype") or None), "flag"
        text = (task_description or "").lower()
        for subtype, keys in self.ARTIFACT_KEYWORDS:
            if any(k in text for k in keys):
                return "web-service", subtype, "suggested"
        return "web-service", None, "default"

    def _publish_binary_artifact(self, task_id, metadata=None, search_dirs=None):
        """Copy the built binary into ARTIFACTS_DIR/<task>/ and return the
        metadata patch (artifact_url/sha256/size/filename), or None when the
        build tree holds no deliverable. Root from env, never hardcoded."""
        from .artifact_publish import find_binary_file, publish_artifact_file
        if search_dirs is None:
            search_dirs = [str(Path(tempfile.gettempdir()) / "oc-builds" / task_id)]
            try:
                from .task_lifecycle import RESULTS_LOCAL
                search_dirs.append(os.path.join(RESULTS_LOCAL, "results", task_id))
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:2544: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        subtype = self._md_value(metadata, "artifact_subtype") or None
        src = find_binary_file(search_dirs, subtype)
        if src is None:
            return None
        try:
            return publish_artifact_file(task_id, src)
        except Exception as e:
            self._log_activity(task_id, "artifact_publish_failed", agent="it-lead",
                               detail=str(e)[:200])
            return None

    def _artifact_notification_patch(self, task_id, pub, metadata=None):
        """Bell page for the requestor (notify_done, no answer required):
        «APK готов: <file> (<size>)» + absolute zip link. Idempotent by
        task_id+sha256 - a retry/re-publish of the same bytes returns {} and
        never pages twice. Best effort: a notification failure must never
        fail the finalization of an already-published artifact."""
        try:
            from .artifact_notify import build_artifact_notification
            art = dict(pub or {})
            if not art.get("artifact_subtype"):
                art["artifact_subtype"] = self._md_value(metadata, "artifact_subtype") or None
            _, md = self._md_of(task_id)
            existing = md.get("notifications") or []
            note = build_artifact_notification(task_id, art, existing=existing)
            if note is None:
                return {}
            return {"notifications": list(existing) + [note]}
        except Exception as e:
            print(f"⚠️ artifact notification {task_id}: {e}")
            return {}

    def _finalize_binary_artifact(self, task_id, metadata, file_manifest=None,
                                  results=None, prebuilt_git_url=None):
        """artifact_kind=binary: the deliverable is the built FILE, not a
        running web app - deploy/healthcheck/screenshot/visual_review/client
        acceptance do not apply and are never called. Publishes the file and
        logs artifact_published in place of deploy_done. Returns True when
        this branch finalized the task (caller must return)."""
        kind = self._md_value(metadata, "artifact_kind") or "web-service"
        if kind == "web-service":
            return False
        self._log_activity(task_id, "web_gates_skipped", agent="it-lead",
                           detail=f"artifact_kind={kind}")
        pub = self._publish_binary_artifact(task_id, metadata)
        if not pub:
            self._update_task_status(
                task_id, "needs_revision",
                f"binary artifact not found in the build tree (kind={kind}): "
                "nothing was published")
            return True
        # P8 invariant: done => the artifact answers at the URL the user
        # gets. Probe (HEAD on artifact_url as published) BEFORE the bell
        # page; an unreachable artifact is a stop, not a silent success.
        try:
            import requests as _rq
            from .artifact_publish import absolute_artifact_url as _abs
            # publish stores a RELATIVE url (UI prepends the base); the probe
            # must HEAD the absolute one (bpd-retry-001: Invalid URL -> false
            # needs_revision).
            _hr = _rq.head(_abs(pub["artifact_url"]), timeout=10)
            if _hr.status_code != 200:
                self._update_task_status(
                    task_id, "needs_revision",
                    f"артефакт опубликован, но не отдаётся: HEAD "
                    f"{_abs(pub['artifact_url'])} → HTTP {_hr.status_code}")
                return True
        except Exception as _pe:
            self._update_task_status(
                task_id, "needs_revision",
                f"артефакт не проверен (HEAD {_abs(pub.get('artifact_url') or '')}): "
                f"{str(_pe)[:120]}")
            return True
        # one metadata merge: pub + the notify_done bell page (idempotent,
        # see _artifact_notification_patch) - a retry never pages twice
        note_patch = self._artifact_notification_patch(task_id, pub, metadata)
        self._merge_metadata(task_id, dict(pub, **note_patch))
        self._log_activity(task_id, "artifact_published", agent="it-lead",
                           detail=f"{pub['artifact_filename']} → {pub['artifact_url']}")
        if note_patch:
            self._log_activity(task_id, "artifact_notified", agent="it-lead",
                               detail=note_patch["notifications"][-1]["text"])
        if self._finalize_selffix(task_id):
            return True
        self._sync_product_mirror(task_id, metadata)
        self._generate_docs(task_id)
        self._update_task_status(
            task_id, "done",
            f"Binary artifact published: {pub['artifact_filename']} "
            f"({pub['artifact_size']} B, sha256 {pub['artifact_sha256'][:16]}…)")
        return True

    @staticmethod
    def _md_flag(metadata, name):
        """Flag lookup that tolerates nesting (context lands under
        original_arguments.original_arguments.metadata depending on the path)."""
        return ('"%s": true' % name) in json.dumps(metadata or {}).lower()

    @staticmethod
    def _md_value(metadata, name):
        """String-valued flag (same nesting tolerance as _md_flag)."""
        import re as _re
        m = _re.search(r'"%s":\s*"([a-z_-]+)"' % name,
                       json.dumps(metadata or {}).lower())
        return m.group(1) if m else ""

    @staticmethod
    def _md_list(metadata, name, depth=0):
        """First list-of-strings found under `name`, searched level by level.

        Breadth-first on purpose: metadata nests a copy of the original
        arguments (original_arguments.original_arguments.metadata...), and a
        depth-first search can return the stale nested copy while the fresh,
        shallow value sits right next to it - which made a re-pointed task keep
        waiting on dependencies it no longer had."""
        if not isinstance(metadata, dict):
            return []
        queue = [metadata]
        seen = 0
        while queue and seen < 200:
            level, queue = queue, []
            for node in level:
                seen += 1
                if not isinstance(node, dict):
                    continue
                v = node.get(name)
                if isinstance(v, list) and v:
                    return [str(x).strip() for x in v if str(x).strip()]
                if isinstance(v, str) and v.strip():
                    return [s.strip() for s in v.replace(";", ",").split(",") if s.strip()]
                queue.extend(val for val in node.values() if isinstance(val, dict))
        return []

    def _prereq_pending(self, task_id, metadata):
        """Task ids this task waits on that are not 'done' yet.

        A prerequisite is a hard gate: the pipeline must not build on top of
        work that has not landed. 'cancelled' counts as resolved (the requestor
        gave up on it) so a dead dependency cannot block the chain forever."""
        deps = [d for d in self._md_list(metadata, "depends_on") if d != task_id]
        if not deps or not self.task_storage:
            return []
        try:
            # own connection: this runs from the recovery thread too
            conn = self.task_storage.new_connection()
            if conn is None:
                raise RuntimeError("new_connection returned None")
            cur = conn.cursor()
            cur.execute(
                "SELECT task_id, status FROM task_registry WHERE task_id = ANY(%s)",
                (deps,))
            found = dict(cur.fetchall())
            conn.commit()
            cur.close()
            conn.close()
        except Exception as e:
            print(f"⚠️ prereq lookup failed for {task_id}: {e}", flush=True)
            # fail-closed: an unverified dependency list must keep the task
            # waiting; returning [] here would wake it without checking
            return deps
        pending = [d for d in deps if found.get(d) not in ("done", "cancelled")]
        # a dependency we cannot find blocks too (with a visible reason): a typo
        # must not silently unlock the gate
        missing = [d for d in deps if d not in found]
        if missing:
            self._log_activity(task_id, "prereq_unknown", agent="it-lead",
                               detail="нет таких задач: " + ", ".join(missing))
        return pending

    def _route_policy(self, task_description, metadata, llm_plan):
        """Deterministic routing policy: which pipeline a task takes.

        'gated'  = multi-file flow: build_project (or fan-out fallback) + QA
                   + security + deploy + client acceptance. Everything that
                   runs on a network or spans files belongs here.
        'simple' = build flow without deploy/security gates: plain scripts and
                   utilities; a single-file manifest is synthesized when the
                   planner omits one.
        First matching rule wins; the decision is logged to the activity feed.
        """
        md = metadata or {}
        desc = (task_description or "").lower()
        if self._md_flag(md, "requires_client") or self._md_flag(md, "deploy_after_implementation"):
            return "gated", "deploy/client flags force the gated pipeline"
        if isinstance(llm_plan, dict) and llm_plan.get("file_manifest"):
            return "gated", "planner emitted a multi-file manifest"
        if any(k in desc for k in ("service", "server", "api", "endpoint", "http",
                                   "mcp", "website", "microservice", "web ",
                                   "deploy", "publish", "url")):
            return "gated", "task describes a network service - must pass QA/security gates"
        if any(k in desc for k in ("template", "sdk", "library", "package")):
            return "gated", "multi-file deliverable keywords"
        return "simple", "plain script/utility - build flow, no deploy gates"

    def _gated_manifest_synth(self):
        """Minimal manifest for deployable/client tasks the planner gave no manifest for."""
        return [
            {"path": "main.py",
             "spec": "HTTP service entry point implementing exactly what the task "
                     "describes; bind 0.0.0.0, port from env PORT (default 5000); "
                     "stdlib only unless requirements.txt lists packages"},
            {"path": "requirements.txt",
             "spec": "third-party packages actually imported, or "
                     "'# dependencies (stdlib only)'"},
            {"path": "README.md",
             "spec": "run command (python main.py) and every endpoint: method, path, "
                     "request and response example"},
        ]

    def _single_manifest_synth(self, llm_plan):
        """One-file manifest for plain script/utility tasks (unified build flow)."""
        fname = str((llm_plan or {}).get("single_file_path") or "main.py").strip("/") or "main.py"
        return [{"path": fname,
                 "spec": "Implement exactly what the task describes in this single "
                         "file. Stdlib only unless the task explicitly names "
                         "third-party packages; add a __main__ guard for CLIs."}]

    def _deployment_healthy(self, url, timeout_s=60):
        """Poll the edge URL: any HTTP answer (even 4xx) means the app is up;
        502/504/connection errors mean crash-loop or dead container.
        A bare 404 right after deploy is usually the nginx reload race (e2e-u5:
        404 at gate time, 200 a minute later) - re-poll a few times before
        accepting it."""
        deadline = time.time() + timeout_s
        last, grace = "no attempt", 3
        while time.time() < deadline:
            try:
                r = requests.get(url, timeout=5)
                if r.status_code not in (502, 504):
                    if r.status_code == 404 and grace > 0:
                        grace -= 1
                        last = "HTTP 404"
                        time.sleep(5)
                        continue
                    return True, f"HTTP {r.status_code}"
                last = f"HTTP {r.status_code}"
            except Exception as e:
                last = str(e)[:100]
            time.sleep(5)
        return False, last

    def _retro_conventions_text(self):
        """Retro skill library travels with the build request (MCP argument),
        so the coder host needs no shared filesystem with IT Lead."""
        try:
            with open((os.environ.get("BASE_DIR") or str(Path(__file__).resolve().parents[3])) + "/retro/conventions.md") as f:
                return f.read()[:4000]
        except Exception:
            return ""

    # ------------------------------------------------------------------
    # build_project transport: job mode (default) + legacy synchronous fallback.
    #
    # The old code made ONE blocking requests call with read timeout 3600; a
    # legitimate C++/NDK compile that ran past the hour killed a live task at
    # step 89 with 'Read timed out'. The coder now hands back a job_id and
    # compiles in its own thread, and we poll its status. A coder without job
    # support keeps the old blocking path (back-compat: resume_build et al.).
    # ------------------------------------------------------------------
    BUILD_JOB_MISS_LIMIT = 3

    def _coder_tool_call(self, coder_endpoint, name, arguments, timeout, rid=None):
        """One JSON-RPC tools/call to the coder; returns the unwrapped result."""
        r = requests.post(coder_endpoint, json={
            "jsonrpc": "2.0", "id": rid or f"{name}-{int(time.time() * 1000)}",
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}, timeout=timeout)
        out = r.json().get("result", {})
        if isinstance(out, dict) and isinstance(out.get("result"), dict):
            out = out["result"]
        return out

    def _coder_supports_build_jobs(self, coder_endpoint):
        """Does this implementation-engineer expose build_status? Probed once
        per endpoint via tools/list and cached: an older coder must keep the
        old blocking call rather than fail on an unknown tool."""
        cached = _BUILD_JOB_CAPS.get(coder_endpoint)
        if cached is not None:
            return cached
        ok = False
        try:
            r = requests.post(coder_endpoint, json={"jsonrpc": "2.0", "id": "tools-list",
                                                    "method": "tools/list", "params": {}},
                              timeout=20)
            tools = (r.json().get("result") or {}).get("tools") or []
            ok = any(isinstance(t, dict) and t.get("name") == "build_status" for t in tools)
        except Exception as e:
            print(f"⚠️ build_status probe failed for {coder_endpoint}: {e}", flush=True)
        _BUILD_JOB_CAPS[coder_endpoint] = ok
        return ok

    def _coder_build_project(self, task_id, coder_endpoint, build_args, stop):
        """Run build_project over the coder endpoint; returns its result dict."""
        if not self._coder_supports_build_jobs(coder_endpoint):
            return self._coder_tool_call(coder_endpoint, "build_project",
                                         dict(build_args, sync=True), 3600,
                                         rid=f"build-{task_id}")
        started = self._coder_tool_call(coder_endpoint, "build_project",
                                        dict(build_args, sync=False), 120,
                                        rid=f"build-{task_id}")
        jid = started.get("job_id") if isinstance(started, dict) else None
        if not jid:
            # the coder answered without a job id: whatever it returned IS the
            # result (an intermediate build that knows `sync` but not jobs)
            return started if isinstance(started, dict) else {"error": str(started)[:400]}
        self._log_activity(task_id, "build_job_started", agent="implementation-engineer",
                           detail=f"job {jid}; poll {int(_build_poll_seconds())}s, "
                                  f"лимит {_build_max_seconds()}s")
        return self._poll_build_job(task_id, coder_endpoint, jid, stop)

    def _poll_build_job(self, task_id, coder_endpoint, job_id, stop):
        """Poll a build job to a terminal state; returns the build result dict.

        Never loops forever: a job that vanishes (implementation-engineer was
        restarted mid-build) or a coder that stops answering status polls turns
        into a plain error the pipeline can report, not a silent spin.
        """
        limit = _build_max_seconds()
        deadline = time.time() + limit + 600
        misses, last_quiet, prev = 0, time.time(), None
        while True:
            if stop.wait(_build_poll_seconds()):
                return {"error": "build cancelled while waiting for the job"}
            if time.time() > deadline:
                return {"error": f"build job {job_id} exceeded BUILD_MAX_SECONDS ({limit}s)"}
            # a finished job persists its terminal state (.build-result.json);
            # a lost/degraded/timed-out status route must not orphan it
            try:
                rf = Path(tempfile.gettempdir()) / "oc-builds" / str(task_id) \
                    / ".build-result.json"
                if rf.exists():
                    data = json.loads(rf.read_text(encoding="utf-8"))
                    if data.get("job_id") == job_id and \
                            data.get("status") in ("done", "failed", "cancelled"):
                        res = data.get("result") if isinstance(data.get("result"), dict) else None
                        if data["status"] == "done":
                            return res or {"error": "build job finished without a result"}
                        if data["status"] == "cancelled":
                            return res or {"error": data.get("error") or "build cancelled"}
                        return res or {"error": data.get("error") or "build job failed"}
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:2882: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            try:
                st = self._coder_tool_call(coder_endpoint, "build_status",
                                           {"job_id": job_id}, 30,
                                           rid=f"build-status-{task_id}")
            except Exception as e:
                # A status-poll timeout is NOT a lost job: the MCP dispatcher
                # can queue behind the running build. Probe the serve session
                # directly (it bypasses the queue); alive session => keep waiting.
                try:
                    from .opencode_run import session_progress
                    steps, last = session_progress(f"ses-build-{task_id}")
                except Exception:
                    steps, last = None, ""
                if steps is not None:
                    now = time.time()
                    if now - last_quiet >= _build_quiet_log_seconds():
                        self._log_activity(
                            task_id, "build_quiet_progress", agent="it-lead",
                            detail=f"status poll timed out, but the serve session "
                                   f"is alive: steps={steps}, last={last[:60]}")
                        last_quiet = now
                    continue
                misses += 1
                if misses >= self.BUILD_JOB_MISS_LIMIT:
                    return {"error": f"build job {job_id} unreachable after {misses} polls: "
                                     f"{str(e)[:150]} (implementation-engineer restarted?)"}
                continue
            if not isinstance(st, dict) or st.get("status") is None:
                # degraded response (error envelope / empty / malformed): the
                # server may be under load with parallel builds. This is NOT an
                # explicit "unknown" — probe the serve session like a timeout
                # before counting a loss (false-gone killed live builds).
                try:
                    from .opencode_run import session_progress
                    steps, last = session_progress(f"ses-build-{task_id}")
                except Exception:
                    steps, last = None, ""
                if steps is not None:
                    now = time.time()
                    if now - last_quiet >= _build_quiet_log_seconds():
                        self._log_activity(
                            task_id, "build_quiet_progress", agent="it-lead",
                            detail=f"degraded status response, but the serve "
                                   f"session is alive: steps={steps}, last={last[:60]}")
                        last_quiet = now
                    continue
                misses += 1
                if misses >= self.BUILD_JOB_MISS_LIMIT:
                    return {"error": f"build job {job_id} unreachable after "
                                     f"{misses} degraded polls (impl-eng under "
                                     f"load or restarted?) - resume needed"}
                continue
            if st.get("status") == "unknown":
                misses += 1
                if misses >= self.BUILD_JOB_MISS_LIMIT:
                    return {"error": f"build job {job_id} is gone on the coder "
                                     f"(explicit unknown x{misses}; "
                                     f"implementation-engineer restarted?) - resume needed"}
                continue
            misses = 0
            status = st.get("status")
            if status == "running":
                now = time.time()
                if now - last_quiet >= _build_quiet_log_seconds():
                    self._log_build_quiet(task_id, st, prev)
                    last_quiet = now
                prev = st
                continue
            res = st.get("result") if isinstance(st.get("result"), dict) else None
            if status == "done":
                return res if res is not None else {"error": "build job finished without a result"}
            if status == "cancelled":
                return res or {"error": st.get("error") or "build cancelled"}
            # failed: prefer the coder's own payload (it may carry need_info or
            # the validation error the synchronous response used to return)
            return res or {"error": st.get("error") or "build job failed"}

    def _log_build_quiet(self, task_id, st, prev):
        """The periodic 'the build is still alive' line, sourced from the job's
        own progress fields (steps/files/mtime) and not only from the SSE
        activity stream, which goes silent in the opencode CLI fallback."""
        moved = (not prev
                 or int(st.get("steps_count") or 0) > int(prev.get("steps_count") or 0)
                 or int(st.get("files_changed") or 0) > int(prev.get("files_changed") or 0)
                 or float(st.get("mtime_newest") or 0) > float(prev.get("mtime_newest") or 0))
        detail = (f"шагов {st.get('steps_count', 0)}, изменено файлов "
                  f"{st.get('files_changed', 0)}, последний шаг: "
                  f"{str(st.get('last_step') or '')[:90]}")
        if moved:
            self._log_activity(task_id, "build_quiet_progress",
                               agent="implementation-engineer", detail=detail)
        else:
            self._log_activity(task_id, "build_silent", agent="implementation-engineer",
                               detail=f"нет движения "
                                      f"{int(_build_quiet_log_seconds() // 60)} мин: {detail}")

    def _build_via_opencode(self, task_id, task_description, file_manifest,
                            coder_endpoint, metadata, base_tree=None):
        """Phase A: one opencode coder session for the whole manifest.
        Returns (git_url, why, err):
          (url, "ok", "")        - build succeeded
          (None, "failed", err) - opencode was available but the build failed;
                                  callers must NOT silently substitute a
                                  degraded fan-out artifact (task-1795526291181
                                  shipped an Angular stub this way)
          (None, "unavailable", err) - no opencode on this host: per-file
                                  fan-out is the legitimate mode
          (None, "awaiting_input", err) - clarification went unanswered;
                                  the task status already reflects that
        base_tree: rework mode - coder fixes the seeded existing tree instead
        of creating files from the manifest."""
        try:
            manifest_str = "\n".join(f"- {f.get('path')}: {f.get('spec', '')}"
                                     for f in file_manifest)
            self._log_activity(task_id, "build_project", agent="implementation-engineer",
                               detail=f"opencode coder session, {len(file_manifest)} files"
                                      + (" (rework of existing tree)" if base_tree else "")
                                      + (f" | imagery: {self._md_value(metadata, 'visual_assets')}"
                                         if self._md_value(metadata, "visual_assets") else ""))
            sid = f"ses-build-{task_id}"
            import threading as _thr
            stop = _thr.Event()
            beat = {}
            watcher = _thr.Thread(target=self._watch_session,
                                  args=(task_id, sid, stop),
                                  kwargs={"beat": beat}, daemon=True)
            watcher.start()
            # In job mode the poll loop itself reports quiet progress from the
            # job's status fields, so the SSE-based silence watchdog would only
            # duplicate it. Without job support nothing else is watching.
            job_mode = self._coder_supports_build_jobs(coder_endpoint)
            if not job_mode:
                _thr.Thread(target=self._silence_watchdog, args=(task_id, stop, beat),
                            daemon=True).start()
            _thr.Event().wait(3)  # let the SSE stream connect before the session starts
            # native attachments (photos shipped with the task): the web-ui
            # backend stores them on THIS host; the coder copies them into
            # the workspace as input/ and is told not to fabricate substitutes
            att_dir = os.path.join(_BASE_DIR, "data", "task-files", task_id)
            try:
                has_att = os.path.isdir(att_dir) and bool(os.listdir(att_dir))
            except Exception:
                has_att = False
            try:
                out = self._coder_build_project(task_id, coder_endpoint, {
                    "task_id": task_id, "manifest": manifest_str,
                    "project_description": task_description,
                    "spec_context": (metadata or {}).get("spec_context", ""),
                    "conventions": self._retro_conventions_text(),
                    **({"visual_assets": self._md_value(metadata, "visual_assets")}
                       if self._md_value(metadata, "visual_assets") else {}),
                    **({"mockup_html": (metadata or {}).get("mockup_html")}
                       if (metadata or {}).get("mockup_html") else {}),
                    **({"attachments_dir": att_dir} if has_att else {}),
                    **({"base_tree": base_tree,
                        "fix_instructions": task_description} if base_tree else {}),
                }, stop)
            finally:
                stop.set()
            # V2: coder paused mid-build on unguessable values. Ask the
            # requestor, then resume the SAME session - its context (files
            # already written, reasoning) survives the pause.
            for _round in range(3):
                need = out.get("need_info") if isinstance(out, dict) else None
                if not (isinstance(need, list) and need):
                    break
                added = self._create_clarifications(
                    task_id, need, asked_by="implementation-engineer")
                fields = [a["field"] for a in added] or \
                         [str(n.get("field")) for n in need if isinstance(n, dict)]
                self._update_task_status(task_id, "awaiting_input",
                                         "coder needs details: " + ", ".join(fields))
                self._log_activity(task_id, "clarification_requested",
                                   agent="implementation-engineer",
                                   detail="; ".join(str(n.get("question", n.get("field")))[:80]
                                                    for n in need if isinstance(n, dict)))
                if not self._wait_for_clarifications(task_id):
                    self._update_task_status(task_id, "needs_revision",
                                             "clarification timeout during build")
                    self._log_activity(task_id, "clarification_timeout", agent="it-lead")
                    return None, "awaiting_input", "clarification timeout during build"
                if self._is_terminal(task_id):
                    # operator cancelled mid-build: do not wake the coder session
                    self._log_activity(task_id, "clarification_resume_skipped",
                                       agent="it-lead",
                                       detail=f"задача в терминальном статусе "
                                              f"'{self._task_status(task_id)}'; сборку не возобновляем")
                    return None, "awaiting_input", "task terminal; build not resumed"
                self._log_activity(task_id, "clarification_resumed", agent="it-lead",
                                   detail="coder session resumed with requestor answers")
                self._update_task_status(task_id, "in_progress",
                                         "build resumed after clarification")
                resume_msg = ("CLARIFICATIONS FROM THE REQUESTOR (authoritative, use them, "
                              "do not ask again):\n" + self._answers_text(task_id) +
                              "\nContinue the build from where you stopped: implement the "
                              "remaining manifest files, verify, and finish. Delete "
                              ".need_info.json if it still exists.")
                r = requests.post(coder_endpoint, json={
                    "jsonrpc": "2.0", "id": f"resume-{task_id}", "method": "tools/call",
                    "params": {"name": "resume_build",
                               "arguments": {"task_id": task_id, "message": resume_msg}}},
                    timeout=3600)
                out = r.json().get("result", {})
                if isinstance(out, dict) and isinstance(out.get("result"), dict):
                    out = out["result"]
            if isinstance(out, dict) and out.get("success") and out.get("git_url"):
                stats = self._session_stats(sid)
                if stats:
                    self._merge_metadata(task_id, {"opencode_usage": {"build": stats}})
                print(f"🧩 build_project {task_id}: ok via {out.get('session')} "
                      f"({len(out.get('files', []))} files, {stats})", flush=True)
                return out["git_url"], "ok", ""
            err = str(out.get("error") if isinstance(out, dict) else out)[:600]
            why = "unavailable" if "binary not found" in err else "failed"
            print(f"⚠️ build_project {task_id} -> {why}: {err}", flush=True)
        except Exception as e:
            err, why = str(e)[:600], "failed"
            print(f"⚠️ build_project {task_id} -> {why}: {err}", flush=True)
        return None, why, err

    # ------------------------------------------------------------------
    # Clarifications: pipeline -> requestor Q&A (pause / answer / resume).
    # Any stage (planner, QA contract planner, later coder) may emit
    # need_info items instead of guessing critical config. The pipeline
    # pauses with status awaiting_input; the requestor answers via the UI
    # (answer_clarification tool); answers are injected into re-planning.
    # ------------------------------------------------------------------
    def _md_of(self, task_id):
        task = self.task_storage.get_task(task_id) if self.task_storage else {}
        task = task or {}
        md = task.get("metadata") or {}
        if isinstance(md, str):
            try:
                md = json.loads(md)
            except Exception:
                md = {}
        return task, md

    # Host facts the orchestrator already knows. An agent must not page a human
    # for something the running installation can answer: yesterday the QA planner
    # asked for LLM_PROVIDER_URL / LLM_MODEL / USE_POSTGRES, all of which are in
    # the .env of the very host that runs the gate (and were answered on another
    # task a day earlier).
    ENV_AUTOANSWER = ("LLM_PROVIDER_URL", "LLM_MODEL", "USE_POSTGRES",
                      "POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DB",
                      "MCP_GIT_REPO_URL", "OPENCODE_SERVE_URL", "BASE_DIR",
                      "DATA_DIR", "PROJECTS_SSH", "PROJECTS_DIR", "QA_SMOKE_USER")
    SECRET_MARKERS = ("PASSWORD", "TOKEN", "SECRET", "KEY", "PAT")

    # Terminal statuses: the pipeline is over for such a task. No clarification
    # may be written into one and no resume path may wake its planner
    # (live bug: an old form re-submitted to a cancelled task re-planned it
    # and re-raised fresh pending questions in the bell).
    TERMINAL_STATUSES = ("cancelled", "failed", "done")

    # Fields the planner keeps asking although the TASK CONTEXT already answers
    # them: product_id set -> the code lives in the product mirror; attachments
    # present -> the picture is already there (bp-diary-web case).
    ARTIFACT_PATH_FIELDS = ("EXISTING_ARTIFACT_PATH", "ARTIFACT_PATH", "CODE_PATH",
                            "EXISTING_CODE_PATH", "SOURCE_CODE_PATH", "REPO_PATH",
                            "REPOSITORY_PATH", "PROJECT_PATH", "ARTIFACT_LOCATION")
    REFERENCE_IMAGE_FIELDS = ("REFERENCE_IMAGE", "REFERENCE_PHOTO", "REFERENCE_PICTURE",
                              "MOCKUP_IMAGE", "SCREENSHOT", "IMAGE_ATTACHMENT",
                              "ATTACHED_IMAGE", "ATTACHED_PHOTO")
    ARTIFACT_PATH_HINTS = ("путь к существующ", "путь к артефакт", "путь к коду",
                           "путь к репозит", "где лежит код", "расположение кода",
                           "artifact path", "path to the existing", "path to the code",
                           "path to the repo", "existing artifact")
    REFERENCE_IMAGE_HINTS = ("приложите картинк", "приложите изображен", "приложите фото",
                             "приложите скриншот", "прикрепите картинк",
                             "прикрепите изображен", "прикрепите фото",
                             "скиньте картинк", "скиньте фото",
                             "attach image", "attach an image", "attach a picture",
                             "attach a photo", "attach screenshot", "reference image")

    def _repo_state(self):
        """platform_state accessors bound to this manager's connection."""
        from . import platform_health as _ph
        conn = self.task_storage.connection
        return ((lambda k: _ph.get_state(conn, k)),
                (lambda k, v: _ph.set_state(conn, k, v)))

    def _repo_context_answer(self, task_id, md, field, question):
        """(text, 'repo-context') or (None, '') — full-mirror read at ANSWER
        time (design v4 п.3: freshness lives in the moment of the auto-answer,
        one moment for reader and metric). Every failure mode ends in
        awaiting_input with a named event; an empty answer is never posted.
        Flags (stale_source/truncated) travel with the answer and are recorded
        on the clarification entry."""
        pid = self._pid_from(md or {})
        mirror = self._product_mirror(md)
        if not mirror:
            self._log_activity(task_id, "repo_context_unavailable", agent="it-lead",
                               detail='{"reason": "no_mirror"}')
            return None, ""
        d = _rc.mirror_dir(_BASE_DIR, pid)
        ok, stale = _rc.ensure_mirror(mirror, d)
        if not ok:
            self._log_activity(task_id, "repo_context_unavailable", agent="it-lead",
                               detail='{"reason": "pull_failed"}')
            return None, ""
        try:
            text, truncated = _rc.read_field(d, field)
        except _rc.ReaderEmpty:
            self._log_activity(task_id, "repo_reader_empty", agent="it-lead",
                               detail=f"{field}: в зеркале нет ответа по полю")
            return None, ""
        except _rc.ReaderFailed as e:
            self._log_activity(task_id, "repo_reader_failed", agent="it-lead",
                               detail=f"{field}: {e}")
            return None, ""
        flags = []
        if stale:
            flags.append("stale_source")
        if truncated:
            flags.append("truncated")
        if stale:
            text = ("(источник: локальное зеркало, удалённый репозиторий недоступен — "
                    "stale_source: true)\n" + text)
        self._last_repo_flags[field] = flags
        return text, "repo-context"

    def _product_tree_block(self, task_id, metadata):
        """PRODUCT TREE section for the planner prompt (design v4 п.1-2).
        Cache: platform_state, key = commit-sha (rev-parse HEAD); freshness is
        a separate axis — time of last successful pull, TTL 15 min, re-pull is
        lazy (only here, at planning time; no background cycles). Pull failed
        → no section + repo_context_unavailable; the planner then behaves as
        before this feature."""
        try:
            pid = self._pid_from(metadata or {})
            if not pid:
                return ""
            mirror = self._product_mirror(metadata)
            if not mirror:
                self._log_activity(task_id, "repo_context_unavailable", agent="it-lead",
                                   detail='{"reason": "no_mirror"}')
                return ""
            get_state, set_state = self._repo_state()
            key = f"repo_tree:{pid}"
            tree, fresh = _rc.cached_summary(get_state, set_state, key)
            if not fresh:
                d = _rc.mirror_dir(_BASE_DIR, pid)
                ok, _stale = _rc.ensure_mirror(mirror, d)
                if not ok:
                    self._log_activity(task_id, "repo_context_unavailable",
                                       agent="it-lead",
                                       detail='{"reason": "pull_failed"}')
                    return ""
                sha = _rc._head_sha(d)
                st = get_state(key)
                if st and st.get("sha") == sha and st.get("tree"):
                    tree = st["tree"]   # content identical — reuse, TTL axis renewed
                else:
                    tree = _rc.build_summary(d)
                _rc.store_summary(set_state, key, sha, tree)
            if not tree:
                return ""
            return ("\n\n## PRODUCT TREE (existing repo — authoritative)\n"
                    + tree
                    + "\n- need_info о структурных фактах, присутствующих в этом "
                      "дереве, запрещён; need_info — только решения, значения вне "
                      "репозитория и чувствительные категории (ключи, эндпоинты, "
                      "бизнес-семантика).\n")
        except Exception as e:
            print(f"⚠️ product_tree {task_id}: {e}", flush=True)
            return ""

    def _autoanswer(self, field):
        """(text, is_secret) if this host can answer `field` itself, else None.

        Not a whitelist: if the installation actually has an environment
        variable with that name, the host answers it - a list of names would rot
        the day someone adds a variable and the planner asks for it. The list
        above only documents the usual suspects; a field that is NOT in the
        environment still goes to the human."""
        f = (field or "").strip().upper()
        secret = any(m in f for m in self.SECRET_MARKERS)
        val = (os.environ.get(f) or "").strip()
        if not val and f not in self.ENV_AUTOANSWER:
            return None
        if not val:
            return None
        if secret:
            return (f"задано в .env прод-хоста как {f}; значение не передаётся — "
                    "читай его через os.environ, не подставляй в код и не печатай"
                    ), True
        return f"{f}={val} (взято из .env хоста, на котором крутится конвейер)" \
               f" - не хардкодь, читай os.environ['{f}']", False

    def _prior_answer(self, task_id, field):
        """An answer the requestor already gave for this field on another task."""
        try:
            if not self.task_storage:
                return None
            with self.task_storage.connection.cursor() as cur:
                cur.execute(
                    "SELECT task_id, jsonb_array_elements(c.value)->>'answer' "
                    "FROM task_registry t, "
                    "     jsonb_array_elements(t.metadata->'clarifications') c "
                    "WHERE t.task_id <> %s AND c.value->>'field' = %s "
                    "  AND c.value->>'status' = 'answered' "
                    "  AND (c.value->>'is_secret') IS DISTINCT FROM 'true' "
                    "ORDER BY t.updated_at DESC LIMIT 1", (task_id, field))
                row = cur.fetchone()
            self.task_storage.connection.commit()
            if row and row[1]:
                return f"{row[1]} (тот же ответ, что дан в задаче {row[0]})"
        except Exception:
            return None
        return None

    def _task_status(self, task_id):
        try:
            task = self.task_storage.get_task(task_id) if self.task_storage else None
            return str((task or {}).get("status") or "")
        except Exception:
            return ""

    def _is_terminal(self, task_id):
        return self._task_status(task_id) in self.TERMINAL_STATUSES

    def _product_card(self, metadata):
        """{name, mirror_url} of the product the task builds on, or None.
        Best-effort: no product_id, no DB or a query error all mean None."""
        try:
            pid = self._pid_from(metadata or {})
            if not pid or not self.task_storage:
                return None
            with self.task_storage.connection.cursor() as cur:
                cur.execute(
                    "SELECT name, COALESCE(NULLIF(mirror_url, ''), NULLIF(work_url, ''), "
                    "NULLIF(github_url, ''), NULLIF(upstream_url, '')) "
                    "FROM products WHERE id = %s", (int(pid),))
                row = cur.fetchone()
            self.task_storage.connection.commit()
            if not row:
                return None
            return {"name": str(row[0] or ""), "mirror_url": str(row[1] or "")}
        except Exception:
            return None

    def _attachment_names(self, task_id):
        """File names attached to the task (the web-ui keeps uploads in
        data/task-files/<task_id>/); [] when there are none."""
        try:
            d = os.path.join(_BASE_DIR, "data", "task-files", str(task_id))
            if os.path.isdir(d):
                return sorted(f for f in os.listdir(d)
                              if os.path.isfile(os.path.join(d, f)))
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_assignment.py:3241: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        return []

    def _mirror_autoanswer(self, task_id, field, question, md):
        """Mirror-inspection stage of auto-answering: questions about repo
        structure (package, path, where a file lives) are answered by grepping
        the product's own repo - the pipeline must not page the human for what
        it can look up itself (operator rule 2026-12-11)."""
        pid = self._pid_from(md or {})
        if not pid or not self.task_storage:
            return None
        q = (question or "").lower()
        if not any(h in q for h in ("пакет", "package", "путь", "path", "где",
                                    "расположен", "каталог", "директор", "файл")):
            return None
        idents = [i for i in re.findall(r"[A-Z][A-Za-z0-9]{3,}", question or "")
                  if i.upper() not in ("JAVA", "ANDROID", "OPENVPN")]
        if not idents:
            return None
        import shutil
        import subprocess as _sp
        from . import products as _prod
        tmp = Path(tempfile.mkdtemp(prefix="mirror-probe-"))
        try:
            u = _prod.urls(self.task_storage.connection, int(pid))
            if not u:
                return None
            url = _prod.auth_push_url(u["base_url"]) or u["base_url"]
            r = _sp.run(["git", "clone", "-q", "--depth", "1", url, str(tmp / "m")],
                        capture_output=True, text=True, timeout=180)
            if r.returncode != 0:
                return None
            listing = _sp.run(["git", "-C", str(tmp / "m"), "ls-files"],
                              capture_output=True, text=True, timeout=60).stdout.splitlines()
            found = []
            for ident in idents[:3]:
                hit = next((f for f in listing
                            if f.split("/")[-1] == f"{ident}.java"), None)
                if not hit:
                    continue
                pkg = ""
                if "src/main/java/" in hit:
                    pkg = hit.split("src/main/java/")[1].rsplit("/", 1)[0].replace("/", ".")
                found.append(f"{ident}: {hit}" + (f" (package {pkg})" if pkg else ""))
            if not found:
                return None
            return ("; ".join(found), False)
        except Exception:
            return None
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _llm_autoanswer(self, task_id, field, question, why=""):
        """autoclari: LLM stage of auto-answering. IT Lead answers from the
        task text itself when the answer is derivable or a safe default;
        anything uncertain returns None and the human is paged as before.
        Disable with AUTOCLARIFY=0."""
        if os.environ.get("AUTOCLARIFY", "1").strip().lower() in ("0", "false", "off"):
            return None
        try:
            desc, _md = self._md_of(task_id)
            desc = (desc or "")[:4000]
            prompt = (
                "Ты — IT Lead. Исполнитель задачи задал уточняющий вопрос. "
                "Ответь ОДНОЙ короткой строкой, только если ответ однозначно "
                "выводится из текста задачи или это безопасное стандартное "
                "значение (путь, имя, режим по умолчанию). Если ответа в тексте "
                "нет и угадать нельзя — ответь ровно NO.\n"
                f"ЗАДАЧА:\n{desc}\n"
                f"ВОПРОС: {question}\n"
                f"ПОЧЕМУ НУЖНО: {why}\n"
                "Ответ (или NO):")
            raw = self.llm_client.call_llm(prompt, temperature=0.1, timeout=90)
            ans = (raw or "").strip().strip('"')
            if not ans or ans.upper().startswith("NO") and len(ans) < 6:
                return None
            return (ans, False)
        except Exception:
            return None

    @classmethod
    def _context_autoanswer(cls, field, question="", has_product=False,
                            has_attachments=False):
        """(text, is_secret) when the task context already answers the question
        - the human must not be paged for what the task itself carries.
        Pure function: no DB, no env, so it is unit-testable as-is."""
        f = (field or "").strip().upper().replace(" ", "_")
        q = (question or "").lower()
        if has_product and (f in cls.ARTIFACT_PATH_FIELDS
                            or any(h in q for h in cls.ARTIFACT_PATH_HINTS)):
            return ("код в зеркале продукта (см. карточку продукта в промпте: "
                    "mirror_url); путь к существующему артефакту указывать не нужно "
                    "— осматривай зеркало сам (git ls-remote/описание из metadata "
                    "достаточно)", False)
        if has_attachments and (f in cls.REFERENCE_IMAGE_FIELDS
                                or any(h in q for h in cls.REFERENCE_IMAGE_HINTS)):
            return ("изображение приложено к задаче (лежит в task-files, "
                    "кодеру передаётся как input/) — просить вложение не нужно", False)
        return None

    @staticmethod
    def _planner_context_block(product=None, attachments=None, sample_passport=None):
        """Authoritative facts injected into the planner prompt so it stops
        asking what the task already answers: the product card (the existing
        code lives in the mirror) and the attachment list. '' when nothing."""
        lines = []
        if product and (product.get("name") or product.get("mirror_url")):
            lines.append("## PRODUCT CARD (existing code — authoritative)")
            lines.append(f"- name: {product.get('name') or '?'}")
            if product.get("mirror_url"):
                lines.append(f"- mirror_url: {product['mirror_url']}")
            lines.append("- существующий код — в этом репозитории; вопросы про путь к "
                         "существующему артефакту запрещены, осматривай зеркало сам "
                         "(git ls-remote/описание из metadata достаточно, клонировать "
                         "планировщику не обязательно).")
            lines.append("- если задача сформулирована как доработка продукта, "
                         "технология и формат существующего артефакта (OUTPUT_FORMAT "
                         "и т.п.) наследуются из продукта; спрашивать только при "
                         "реальном конфликте.")
        if attachments:
            lines.append("## ATTACHMENTS (already provided with the task)")
            lines.append("- files: " + ", ".join(list(attachments)[:20]))
            if sample_passport:
                lines.append("- sample_passport: " + str(sample_passport)[:600])
            lines.append("- вопросы вида «приложите картинку/файл» запрещены: "
                         "вложения есть, кодер получит их как input/.")
        return "\n".join(lines)

    def _create_clarifications(self, task_id, items, asked_by):
        """Normalize need_info items into metadata.clarifications. Fields that
        are already pending or answered are skipped: never re-ask the requestor
        the same question. A terminal task (cancelled/failed/done) accepts no
        clarifications at all - an old form must not resurrect its planner."""
        if self._is_terminal(task_id):
            self._log_activity(
                task_id, "clarification_rejected", agent="it-lead",
                detail=f"задача в терминальном статусе "
                       f"'{self._task_status(task_id)}'; уточнения не принимаются")
            self._last_auto = []
            return []
        # P11 (round 7): the pending marker is set BEFORE the items exist —
        # between this write and the items write the task is guard-protected
        # from the stall-kill exactly as with pending items.
        self._merge_metadata(task_id, {"clarifications_pending": True})
        try:
            pass
        finally:
            pass
        _, md = self._md_of(task_id)
        cl = md.get("clarifications") or []
        known = {c.get("field") for c in cl}
        added = []
        self._last_auto = []
        self._last_repo_flags = {}
        has_product = bool(self._pid_from(md))
        has_attachments = bool(self._attachment_names(task_id))
        for i, it in enumerate(items[:5]):
            if not isinstance(it, dict):
                continue
            field = str(it.get("field") or "").strip().upper().replace(" ", "_")[:60]
            if not field or field in known:
                continue
            # the host answers what the host knows; only the rest reaches the
            # requestor's bell
            question = str(it.get("question") or field)
            # repo-context boundary (design v4, 7(а)): field ∈ allowlist ∧
            # template matched ∧ no sensitive marker → answer from the full
            # mirror. stoplist/template_miss short-circuit the legacy chain:
            # the boundary says "human", a legacy host must not paper over it.
            # offlist fields keep the legacy chain exactly as before.
            auto, src = None, ""
            verdict = _rc.classify(field, question)
            if verdict == "repo":
                auto, src = self._repo_context_answer(task_id, md, field, question)
            elif verdict in ("stoplist", "template_miss"):
                self._log_activity(
                    task_id, f"clarification_{verdict}", agent="it-lead",
                    detail=f"{field}: вопрос человеку — рубеж repo-context "
                           "(" + ("чувствительный маркер в тексте" if verdict == "stoplist"
                                  else "текст не совпал с шаблоном поля") + ")")
            if verdict == "offlist":
                auto, src = self._autoanswer(field), "host_env"
                if not auto:
                    auto, src = self._prior_answer(task_id, field), "prior_answer"
                if not auto:
                    auto = self._context_autoanswer(field, question,
                                                    has_product, has_attachments)
                    src = "task_context"
                if not auto:
                    auto = self._mirror_autoanswer(task_id, field, question, md)
                    src = "mirror"
                if not auto:
                    auto = self._llm_autoanswer(task_id, field, question,
                                                str(it.get("why") or ""))
                    src = "llm_auto"
            if auto:
                text, is_secret = auto if isinstance(auto, tuple) else (auto, False)
                entry = {"id": f"clr-{int(time.time())}-{i}", "field": field,
                         "question": str(it.get("question") or field)[:6000],
                         "why": str(it.get("why") or "")[:300],
                         "asked_by": asked_by, "status": "answered",
                         "asked_at": time.time(), "answer": text[:4000],
                         "is_secret": is_secret, "answered_by": src,
                         "answer_source": ("repo-context" if src == "repo-context"
                                           else "legacy-host"),
                         "answered_at": time.time()}
                if self._last_repo_flags.get(field):
                    entry["flags"] = self._last_repo_flags.pop(field)
                cl.append(entry)
                known.add(field)
                self._last_auto.append(entry)
                continue
            entry = {"id": f"clr-{int(time.time())}-{i}", "field": field,
                     "question": str(it.get("question") or field)[:6000],
                     "why": str(it.get("why") or "")[:300],
                     "asked_by": asked_by, "status": "pending",
                     "asked_at": time.time()}
            if it.get("image"):
                entry["image"] = str(it["image"])[:200]
            cl.append(entry)
            added.append(entry)
            # replenishment counter (design: open allowlist): an offlist field
            # that reached the human is a candidate; the 2nd hit in a month
            # names the verdict — candidate commit or category rejection.
            if verdict == "offlist":
                self._log_activity(task_id, "clarification_offlist_structural",
                                   agent="it-lead", detail=field)
                try:
                    _get, _set = self._repo_state()
                    ev = _rc.note_candidate(_get, _set, field, question)
                    if ev:
                        self._log_activity(task_id, ev, agent="it-lead",
                                           detail=f"{field}: "
                                                  + ("чувствительная категория — в allowlist нельзя"
                                                     if ev == "allowlist_rejection"
                                                     else "повтор ≥2 — операторский коммит поле+regex+тест"))
                except Exception as e:
                    print(f"⚠️ clarify candidate counter {task_id}: {e}", flush=True)
        if added or self._last_auto:
            self._merge_metadata(task_id, {"clarifications": cl})
        if self._last_auto:
            self._log_activity(
                task_id, "clarification_autoanswered", agent="it-lead",
                detail="ответил хост, не человек: "
                       + ", ".join(
                           f"{a['field']}(source={a.get('answer_source', 'legacy-host')}"
                           + ("," + ",".join(a["flags"]) if a.get("flags") else "")
                           + ")"
                           for a in self._last_auto))
        # P11: the pre-write marker lives only while items are actually
        # pending — once nothing waits, the stall guard must see the truth.
        if not any(c.get("status") == "pending" for c in cl):
            self._merge_metadata(task_id, {"clarifications_pending": False})
        return added

    def _pending_clarifications(self, task_id):
        _, md = self._md_of(task_id)
        return [c for c in (md.get("clarifications") or []) if c.get("status") == "pending"]

    def _answers_text(self, task_id):
        _, md = self._md_of(task_id)
        lines = []
        for c in (md.get("clarifications") or []):
            if c.get("status") != "answered":
                continue
            if c.get("is_secret"):
                # V3: secrets never travel through prompts/code - the value
                # lives only in the container env (deploy_env, merged by devops)
                lines.append(f"- {c.get('field')}: <SECRET: provided at runtime via env "
                             f"variable {c.get('field')}; read it with os.environ, "
                             f"never hardcode or print it>")
            else:
                lines.append(f"- {c.get('field')}: {c.get('answer')}")
        return "\n".join(lines)

    def _wait_for_clarifications(self, task_id, deadline_hours=24):
        """Block until every pending question is answered (poll the registry).
        Returns True on resume, False on timeout."""
        deadline = time.time() + deadline_hours * 3600
        while time.time() < deadline:
            if not self._pending_clarifications(task_id):
                return True
            time.sleep(5)
        return False

    def _await_clarifications(self, task_id):
        """Watcher for a pipeline paused BEFORE the build (planner-side):
        once answered, re-enter assign_and_forward_task with the answers
        injected into the task text; the planner re-plans with real values."""
        ok_wait = self._wait_for_clarifications(task_id)
        # P11: whatever the outcome, the pre-write marker has served its
        # purpose — real pending items decide protection from now on.
        self._merge_metadata(task_id, {"clarifications_pending": False})
        if not ok_wait:
            self._update_task_status(task_id, "needs_revision",
                                     "clarification timeout: no answer from the requestor")
            self._log_activity(task_id, "clarification_timeout", agent="it-lead")
            return
        if self._is_terminal(task_id):
            # cancelled/failed while we waited: its questions are extinguished,
            # and re-planning a finished task is exactly the 10:40 live bug
            self._log_activity(task_id, "clarification_resume_skipped", agent="it-lead",
                               detail=f"задача в терминальном статусе "
                                      f"'{self._task_status(task_id)}'; возобновление отменено")
            return
        task, md = self._md_of(task_id)
        ctx = md.get("clarification_context") or {}
        desc = ctx.get("task_description") or task.get("description") or ""
        answers = self._answers_text(task_id)
        self._log_activity(task_id, "clarification_resumed", agent="it-lead",
                           detail=f"{len(answers.splitlines())} answer(s) injected, re-planning")
        # 'submitted' passes the secondary guard: this IS the same pipeline resuming
        self._update_task_status(task_id, "submitted", "clarification answered, re-planning")
        try:
            self.assign_and_forward_task(
                task_id,
                desc + "\n\nCLARIFICATIONS FROM THE REQUESTOR (authoritative values, "
                       "use them, do not ask again):\n" + answers,
                assignee=ctx.get("assignee"), priority=ctx.get("priority", "medium"),
                metadata=ctx.get("metadata"))
        except Exception as e:
            print(f"❌ clarification resume failed for {task_id}: {e}", flush=True)
            self._update_task_status(task_id, "needs_revision",
                                     f"clarification resume error: {str(e)[:150]}")

    # ------------------------------------------------------------------
    # Spec-first (P2, OpenSpec format): agree the change with the requestor
    # BEFORE any code is written. Storage follows the task type: product
    # tasks push the change folder into the mirror; greenfield tasks keep it
    # in task metadata. Approval rides the existing clarifications bell.
    # ------------------------------------------------------------------
    SPEC_APPROVE_WORDS = ("утвердить", "утв", "approve", "accept", "yes", "да",
                          "ок", "ok", "go", "принять", "поехали")

    def _spec_first_enabled(self, metadata):
        """Policy: spec-first is ON by default for product iterations (the
        mirror carries living specs, so agreeing the change before code is
        the team's default workflow). Explicit false in context opts out;
        greenfield tasks stay opt-in via the checkbox."""
        if self._md_flag(metadata, "spec_first"):
            return True
        if '"spec_first": false' in json.dumps(metadata or {}).lower():
            return False
        return bool(self._pid_from(metadata or {}))

    @staticmethod
    def _spec_slug(task_id):
        import re as _re
        return _re.sub(r"[^a-z0-9-]+", "-", str(task_id).lower()).strip("-")[:60]

    def _generate_spec_via_agent(self, task_id, task_description, mirror, feedback="",
                                 passport="", att_dir=""):
        """Spec generation for product tasks: the spec-writer agent explores
        the real mirror (living specs + code) and writes the change files.
        Returns {relpath: content} or None - there is no silent LLM fallback
        for product tasks; the caller parks the task for auto-retry."""
        try:
            import subprocess as _sp, tempfile as _tf, shutil as _sh
            work = _tf.mkdtemp(prefix="spec-agent-")
            try:
                _sp.run(["git", "clone", "-q", mirror, work], check=True,
                        capture_output=True, timeout=180)
                slug = self._spec_slug(task_id)
                cdir = os.path.join(work, "openspec", "changes", slug)
                os.makedirs(cdir, exist_ok=True)
                fb = (f"\nЗамечания запросившего к предыдущему черновику, "
                      f"учесть:\n{feedback}\n" if feedback else "")
                pp = ""
                if passport:
                    pp = ("\nОбразцы данных, приложенные к задаче (паспорт снят "
                          "детерминированно, поля соответствуют реальному EXIF — "
                          "требования должны опираться на них):\n" + passport + "\n")
                    with open(os.path.join(work, "SAMPLES.md"), "w") as f:
                        f.write("# Паспорт образцов\n\n" + passport)
                if att_dir and os.path.isdir(att_dir):
                    # the agent must SEE the samples, not just their passport:
                    # requirements about image content are only honest this way
                    _sh.copytree(att_dir, os.path.join(work, "samples"),
                                 dirs_exist_ok=True)
                    pp += ("Файлы образцов лежат в samples/ — открой 2–3 "
                           "изображений (инструмент read понимает картинки) и "
                           "основывай требования на том, что реально видно.\n")
                prompt = (
                    f"Задача от запросившего:\n\"\"\"{task_description[:4000]}\"\"\"\n"
                    f"{pp}{fb}\nЖивые спеки проекта — в openspec/specs/, код — в рабочем "
                    f"дереве. Запиши change строго в каталог "
                    f"openspec/changes/{slug}/ (proposal.md, design.md, tasks.md, "
                    f"specs/<capability>/spec.md). После записи выведи слово DONE.")
                from .opencode_run import opencode_agent
                ok, text, err = opencode_agent(
                    "spec-writer", work, prompt,
                    session=f"ses-spec-{task_id}",
                    # 600s was too tight for a big tree: on the platform
                    # mirror (738 files) the spec-writer timed out and the
                    # task went spec_gen_failed. Long work is normal here.
                    timeout=1500)
                change = {}
                if ok and os.path.isdir(cdir):
                    for root, _, files in os.walk(cdir):
                        for fn in files:
                            fp = os.path.join(root, fn)
                            rel = os.path.relpath(fp, cdir).replace(os.sep, "/")
                            try:
                                change[rel] = open(fp).read()
                            except Exception as _sil_e:  # P11: silent swallow made visible
                                print(f"⚠️ except-pass task_assignment.py:3604: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
                if change and "tasks.md" in change:
                    return change
                print(f"⚠️ spec-writer agent produced nothing usable "
                      f"(ok={ok}, {(err or '')[:100]})", flush=True)
                return None
            finally:
                _sh.rmtree(work, ignore_errors=True)
        except Exception as e:
            print(f"⚠️ spec-writer agent failed: {e}", flush=True)
            return None

    def _generate_spec_change(self, task_description, metadata, feedback="",
                              passport=""):
        """One LLM call -> OpenSpec change as {relpath: markdown} or None."""
        if not self.llm_client:
            return None
        try:
            pid = self._pid_from(metadata or {})
            product_note = ("This iterates on an existing product whose repo the "
                            "coder will clone; if it contains openspec/specs/, "
                            "treat those as the current behavior.") if pid else ""
            fb = (f"\nRequestor feedback on the previous draft - incorporate:\n{feedback}\n"
                  if feedback else "")
            pp = ("\nAttached sample data (passport extracted deterministically, "
                  "fields match the real EXIF - requirements must be grounded in it):\n"
                  + passport + "\n") if passport else ""
            prompt = (
                "You are a requirements engineer using the OpenSpec format.\n"
                f"Task from the requestor:\n\"\"\"{task_description[:4000]}\"\"\"\n"
                f"{product_note}{pp}{fb}\n"
                "Answer ONLY a JSON object mapping file paths to markdown, keys:\n"
                '"proposal.md" (## Why / ## What changes / ## Impact),\n'
                '"design.md" (technical approach; deploy image is python-only stdlib '
                'unless the repo already uses node),\n'
                '"tasks.md" (checklist "- [ ] 1.1 ...", each item one verifiable step),\n'
                '"specs/<capability>/spec.md" (delta: "## ADDED Requirements" / '
                '"## MODIFIED Requirements" with "### Requirement: X" (SHALL/ДОЛЖЕН) '
                'and "#### Scenario: Y" with **WHEN**/**THEN** bullets).\n'
                'Plus "ui_design.md" IF the deliverable has a user interface: layout '
                'blocks top-to-bottom, palette as exact hex values, typography '
                '(system font stack), key components, empty/loading/error states, and '
                'an explicit "Изображения:" line (генерация / CSS-SVG / файлы '
                'заказчика). A designer will build a mockup from it verbatim.\n'
                "Under 250 lines total. Russian prose, English paths/keys.")
            from .opencode_run import extract_json
            data = None
            for _try in range(2):  # observed: the LLM sometimes truncates the
                raw = self.llm_client.call_llm(prompt,          # big JSON mid-object
                                               temperature=0.3 if _try == 0 else 0.1,
                                               timeout=240)
                data = extract_json(raw)
                if isinstance(data, dict) and "tasks.md" in data:
                    break
            if not isinstance(data, dict) or "tasks.md" not in data:
                return None
            return {str(k): str(v) for k, v in data.items()
                    if isinstance(v, str) and v.strip() and "/" in k or k.endswith(".md")}
        except Exception as e:
            print(f"⚠️ spec generation failed: {e}", flush=True)
            return None

    def _spec_approval_gate(self, task_id, change, rnd):
        """Bell question with the full change text. Returns
        ('approve'|'revise', comment) or None on timeout."""
        body = "\n\n".join(f"──── {p} ────\n{c}" for p, c in sorted(change.items()))
        field = "SPEC_APPROVAL" if rnd == 1 else f"SPEC_APPROVAL_R{rnd}"
        self._create_clarifications(task_id, [{
            "field": field,
            "question": ("SPEC APPROVAL — согласование спецификации до кода. "
                         "Ответьте «утвердить», или напишите замечания — "
                         "план будет переработан.\n\n" + body)[:6000],
            "why": "spec-first: человек утверждает change до написания кода"}],
            asked_by="it-lead")
        self._update_task_status(task_id, "awaiting_input",
                                 f"ожидание утверждения спеки (раунд {rnd})")
        self._log_activity(task_id, "spec_proposed", agent="it-lead",
                           detail=f"round {rnd}: " + ", ".join(sorted(change)))
        if not self._wait_for_clarifications(task_id):
            return None
        ans = ""
        _, md = self._md_of(task_id)
        for c in (md.get("clarifications") or []):
            if c.get("field") == field and c.get("status") == "answered":
                ans = str(c.get("answer") or "")
        low = ans.strip().lower()
        if any(low.startswith(w) for w in self.SPEC_APPROVE_WORDS):
            return "approve", ""
        return "revise", ans[:500]

    def _push_spec_change(self, task_id, change, metadata):
        """Product tasks: commit the change folder into the mirror so the
        coder clones it and the future archive step finds it there."""
        try:
            import subprocess as _sp
            mirror = self._product_mirror(metadata)
            if not mirror:
                return
            slug = self._spec_slug(task_id)
            import tempfile as _tf, shutil as _sh
            work = _tf.mkdtemp(prefix="spec-change-")
            _sp.run(["git", "clone", "-q", mirror, work], check=True,
                    capture_output=True, timeout=180)
            cdir = os.path.join(work, "openspec", "changes", slug)
            for rel, content in change.items():
                fp = os.path.join(cdir, *rel.split("/"))
                os.makedirs(os.path.dirname(fp), exist_ok=True)
                open(fp, "w").write(content)
            _sp.run(["git", "-C", work, "config", "user.email", "it-lead@local"],
                    check=True)
            _sp.run(["git", "-C", work, "config", "user.name", "it-lead"], check=True)
            _sp.run(["git", "-C", work, "add", "-A"], check=True)
            r = _sp.run(["git", "-C", work, "commit", "-q", "-m",
                         f"openspec: change {slug} (spec-first, approved)"],
                        capture_output=True, timeout=60)
            if r.returncode == 0:
                _sp.run(["git", "-C", work, "push", "-q", "origin", "main"],
                        capture_output=True, timeout=180)
            _sh.rmtree(work, ignore_errors=True)
            self._log_activity(task_id, "spec_pushed", agent="it-lead",
                               detail=f"openspec/changes/{slug}/")
        except Exception as e:
            print(f"⚠️ spec mirror push failed (non-fatal): {e}", flush=True)
            self._log_activity(task_id, "spec_push_failed", agent="it-lead",
                               detail=f"change не попал в зеркало: {str(e)[:120]}")

    # -- auto-archive (P3): merge the approved delta into the living specs --
    @staticmethod
    def _delta_sections(text):
        """openspec delta -> {ADDED|MODIFIED|REMOVED: [(name, block)]}."""
        out, sec, name, blk, nsec = {}, None, None, [], None
        def flush():
            if name and nsec:
                out.setdefault(nsec, []).append((name, "\n".join(blk).rstrip()))
        for ln in (text or "").splitlines():
            h = ln.strip()
            up = h.upper()
            if up.startswith("## "):
                sec = None
                for k in ("ADDED", "MODIFIED", "REMOVED"):
                    if k in up:
                        sec = k
                        break
            if sec and h.startswith("### Requirement:"):
                flush()
                name, blk, nsec = h[len("### Requirement:"):].strip(), [ln], sec
            elif h.startswith("## ") or h.startswith("### "):
                flush()
                name, nsec = None, None
            elif name:
                blk.append(ln)
        flush()
        return out

    @staticmethod
    def _split_req_blocks(text):
        """living spec -> (preamble_lines, [(name, block_lines)])."""
        lines = (text or "").splitlines()
        pre, blocks, i = [], [], 0
        while i < len(lines) and not lines[i].strip().startswith("### Requirement:"):
            pre.append(lines[i])
            i += 1
        while i < len(lines):
            name = lines[i].strip()[len("### Requirement:"):].strip()
            blk = [lines[i]]
            i += 1
            while i < len(lines):
                s = lines[i].strip()
                if s.startswith("### ") or s.startswith("## "):
                    break
                blk.append(lines[i])
                i += 1
            blocks.append((name, blk))
        return pre, blocks

    @staticmethod
    def _join_req_blocks(pre, blocks):
        parts = ["\n".join(pre).rstrip()]
        parts += ["\n".join(b).rstrip() for _, b in blocks]
        return "\n\n".join(p for p in parts if p) + "\n"

    def _archive_spec_change(self, task_id, metadata, work=None, push=True):
        """On done: merge the approved change's delta into openspec/specs/
        and move the change folder to openspec/archive/<date>-<slug>/ so the
        living specs stay the current truth for the next task.

        work=/push=False: operate inside an existing clone and leave the files
        uncommitted, so the caller can fold the archive into its own branch."""
        try:
            import subprocess as _sp, tempfile as _tf, shutil as _sh, time as _t
            mirror = self._product_mirror(metadata)
            if not mirror and not work:
                return
            slug = self._spec_slug(task_id)
            own_work = work
            if not own_work:
                own_work = _tf.mkdtemp(prefix="spec-arch-")
                work = own_work
                cl = _sp.run(["git", "clone", "-q", mirror, work],
                             capture_output=True, text=True, timeout=180)
                if cl.returncode != 0:
                    return
            else:
                work = own_work
            try:
                cdir = os.path.join(work, "openspec", "changes", slug)
                if not os.path.isdir(cdir):
                    self._log_activity(task_id, "spec_archived", agent="it-lead",
                                       detail="skipped (no change folder in mirror)")
                    return
                merged, caps = 0, []
                for root, _, files in os.walk(os.path.join(cdir, "specs")):
                    for fn in files:
                        if not fn.endswith(".md"):
                            continue
                        fp = os.path.join(root, fn)
                        rel = os.path.relpath(fp, cdir)  # specs/<cap>/spec.md
                        delta = self._delta_sections(open(fp).read())
                        living = os.path.join(work, "openspec", rel)
                        os.makedirs(os.path.dirname(living), exist_ok=True)
                        pre, blocks = self._split_req_blocks(
                            open(living).read() if os.path.isfile(living) else
                            "# Specification\n")
                        for name, blk in delta.get("MODIFIED", []) + delta.get("ADDED", []):
                            blocks = [(n, b) for n, b in blocks if n != name]
                            blocks.append((name, blk.splitlines()))
                            merged += 1
                        for name, _b in delta.get("REMOVED", []):
                            blocks = [(n, b) for n, b in blocks if n != name]
                            merged += 1
                        open(living, "w").write(self._join_req_blocks(pre, blocks))
                        caps.append(os.path.basename(os.path.dirname(rel)))
                arch = os.path.join(work, "openspec", "archive",
                                    f"{_t.strftime('%Y-%m-%d')}-{slug}")
                os.makedirs(os.path.dirname(arch), exist_ok=True)
                if os.path.exists(arch):
                    _sh.rmtree(arch)
                _sh.move(cdir, arch)
                run = lambda *a: _sp.run(list(a), cwd=work, capture_output=True,
                                         text=True, timeout=120)
                if not push:
                    # the caller commits this onto its PR branch, so specs and
                    # code land together (or not at all)
                    self._log_activity(task_id, "spec_archived", agent="it-lead",
                                       detail=f"{merged} requirements -> living specs "
                                              f"[{', '.join(sorted(set(caps)))}] "
                                              "(в ветке PR)")
                    return
                run("git", "add", "-A")
                cm = run("git", "-c", "user.name=it-lead", "-c",
                         "user.email=it-lead@local", "commit", "-m",
                         f"openspec: archive {slug} ({merged} requirements merged)")
                if "nothing to commit" in (cm.stdout + cm.stderr):
                    return
                p = run("git", "push", "origin", "HEAD:main")
                if p.returncode != 0:
                    run("git", "pull", "--rebase", "origin", "main")
                    p = run("git", "push", "origin", "HEAD:main")
                self._log_activity(task_id, "spec_archived", agent="it-lead",
                                   detail=(f"{merged} requirements -> living specs "
                                           f"[{', '.join(sorted(set(caps)))}]; "
                                           f"change -> archive/")
                                   if p.returncode == 0 else f"failed: {p.stderr[:120]}")
            finally:
                if own_work is None:
                    _sh.rmtree(work, ignore_errors=True)
        except Exception as e:
            print(f"⚠️ spec archive failed (non-fatal): {e}", flush=True)
            try:
                self._log_activity(task_id, "spec_archive_failed", agent="it-lead",
                                   detail=f"живые спеки не обновлены: {str(e)[:120]}")
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:3876: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")

    def _traceability_check(self, run, task_id, metadata, branch):
        """RTM reverse check (P10 design; NON-BLOCKING warning mode).

        Every file the PR actually changed must have a matrix row. Manifest
        files get artifact_type='file' rows (requirement = the task's spec
        change or snapshot id); files in the diff the manifest never declared
        become a traceability_gap event. Nothing here vetoes the task — after
        a month of statistics the operator decides on blocking (design v8 п.6).
        """
        try:
            diff = run("git", "diff", "--name-only", "origin/main...", branch)
            files = [f.strip() for f in (diff.stdout or "").splitlines()
                     if f.strip()]
            man = {f.get("path") if isinstance(f, dict) else f
                   for f in (self._md_value(metadata, "file_manifest") or [])}
            req = (self._md_value(metadata, "spec_change")
                   or self._md_value(metadata, "requirements_snapshot")
                   or f"task:{task_id}")
            gaps = [f for f in files if f not in man]
            conn = self.task_storage.connection
            with conn.cursor() as cur:
                for f in sorted(str(x) for x in man):
                    cur.execute(
                        "INSERT INTO traceability_matrix "
                        "(requirement_id, artifact_type, artifact_id, relationship) "
                        "VALUES (%s, 'file', %s, 'implements')",
                        (str(req)[:255], f[:255]))
            conn.commit()
            if gaps:
                self._log_activity(
                    task_id, "traceability_gap", agent="it-lead",
                    detail=f"{len(gaps)} изменённых файлов без строки матрицы "
                           f"(манифест их не объявил): {', '.join(gaps[:8])}"
                           " — предупреждение, не блокировка")
        except Exception as e:
            self._log_activity(task_id, "traceability_check_failed",
                               agent="it-lead", detail=str(e)[:150])

    def _pr_body(self, task_id, pname):
        """PR description: what the task asked for and how it was verified."""
        parts = [f"Задача `{task_id}` для продукта **{pname}**, собранная "
                 f"конвейером ai-orchestration.", "",
                 "Мержится человеком: гейты (QA-смоук/тесты, security по диффу) "
                 "пройдены, но решение о попадании в main остаётся за ревьюером."]
        try:
            _, md = self._md_of(task_id)
            desc = ""
            if self.task_storage:
                with self.task_storage.connection.cursor() as cur:
                    cur.execute("SELECT description FROM task_registry WHERE task_id=%s",
                                (task_id,))
                    r = cur.fetchone()
                    self.task_storage.connection.commit()
                desc = (r[0] if r else "") or ""
            if desc:
                parts += ["", "## Задача", "", desc[:4000]]
            spec = (md or {}).get("spec_context") or ""
            if spec:
                parts += ["", "## Спека (утверждена заказчиком)", "", spec[:4000]]
            acts = []
            if self.task_storage:
                with self.task_storage.connection.cursor() as cur:
                    cur.execute("SELECT activity FROM task_registry WHERE task_id=%s",
                                (task_id,))
                    r = cur.fetchone()
                    self.task_storage.connection.commit()
                acts = (r[0] if r else []) or []
            gates = [a for a in acts if isinstance(a, dict)
                     and a.get("event") in ("qa_gate", "security_gate", "visual_gate",
                                            "spec_approved", "prereq_satisfied")]
            if gates:
                parts += ["", "## Гейты", ""] + [
                    f"- `{g.get('event')}`: {str(g.get('detail'))[:160]}"
                    for g in gates[-8:]]
            # P10: traceability section — table + PR body, no UI screen
            # (design v8; reverse-traceability CI check is a separate task).
            reqs = (md or {}).get("requirements_reference") or []
            req_ev = [a for a in acts if isinstance(a, dict) and a.get("event")
                      in ("requirements_step_done", "requirements_skipped",
                          "requirements_too_many_blockers")]
            if reqs or req_ev:
                parts += ["", "## Requirements traceability", ""]
                parts += [f"- `{r.get('event')}`: {str(r.get('detail'))[:140]}"
                          for r in req_ev[-4:]]
                parts += [f"- ref `{str(r.get('field'))[:40]}`: "
                          f"{str(r.get('question'))[:120]}" for r in reqs[:10]]
                parts += ["- Полная матрица: таблица `traceability_matrix` "
                          "(requirement → task)."]
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_assignment.py:3929: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        return "\n".join(parts)

    def _product_mirror(self, metadata):
        """Base repo a product's tasks build on: variant A makes that the work
        repo (the one we deploy from); for a read-only upstream product it is
        the upstream, while pushes go to our fork."""
        try:
            pid = self._pid_from(metadata or {})
            if not pid:
                return None
            from . import products as _prod
            u = _prod.urls(self.task_storage.connection, pid)
            return (u or {}).get("base_url") or None
        except Exception:
            return None

    def _spec_first_flow(self, task_id, task_description, metadata):
        """Returns: 'STOP' (status already set), or None to continue the
        build; on approval the change rides to the coder via
        metadata['spec_context'] and is stored in task metadata."""
        mirror = self._product_mirror(metadata)
        passport = (metadata or {}).get("sample_passport", "")
        feedback = ""
        for rnd in range(1, 4):
            if mirror:
                change = self._generate_spec_via_agent(
                    task_id, task_description, mirror, feedback, passport,
                    os.path.join(_BASE_DIR, "data", "task-files", task_id))
                src = "spec-writer agent (mirror explored)"
                why = "spec-writer agent не смог собрать change (см. logs it-lead)"
            else:
                # greenfield has no mirror to explore: the LLM call IS the
                # primary path there, not a fallback.
                change = self._generate_spec_change(task_description, metadata,
                                                    feedback, passport)
                src = "LLM (greenfield, no code to read)"
                why = "генерация спеки не удалась (см. logs it-lead)"
            if not change:
                # No silent degradation to the bare planner manifest, and no
                # LLM fallback for product tasks: a spec that did not come
                # from the real code must not sneak into the build. The task
                # parks in needs_revision and the auto-recovery sweeper below
                # re-runs it (infra failures are usually transient).
                self._update_task_status(
                    task_id, "needs_revision", f"spec_gen_failed: {why}",
                    metadata={"auto_retry": {"reason": "spec_gen_failed",
                                             "attempts_left": 3,
                                             "next_at": time.time() + 120}})
                self._log_activity(task_id, "spec_generation_failed", agent="it-lead",
                                   detail=why)
                return "STOP"
            self._log_activity(task_id, "spec_generated_by", agent="it-lead",
                               detail=src)
            verdict = self._spec_approval_gate(task_id, change, rnd)
            if verdict is None:
                # the requestor fell asleep: re-ask the approval automatically
                # (the bell question is re-raised on each retry) instead of
                # dead-ending in needs_revision
                self._update_task_status(
                    task_id, "needs_revision",
                    "спека не утверждена (таймаут ответа)",
                    metadata={"auto_retry": {"reason": "spec_approval_timeout",
                                             "attempts_left": 2,
                                             "next_at": time.time() + 3600}})
                return "STOP"
            v, comment = verdict
            if v == "approve":
                self._merge_metadata(task_id, {"spec_change": change})
                self._push_spec_change(task_id, change, metadata)
                text = "\n\n".join(f"## {p}\n{c}" for p, c in sorted(change.items()))
                if isinstance(metadata, dict):
                    metadata["spec_context"] = (
                        "APPROVED SPEC (OpenSpec change). Implement exactly this; "
                        "treat the WHEN/THEN scenarios as the acceptance criteria.\n\n"
                        + text)[:14000]
                self._log_activity(task_id, "spec_approved", agent="it-lead",
                                   detail=f"round {rnd}, files: "
                                          + ", ".join(sorted(change)))
                # UI tasks: agree the LOOK with the requestor before code too
                return self._mockup_flow(task_id, task_description, change, metadata)

            feedback = comment
            self._log_activity(task_id, "spec_rejected", agent="it-lead",
                               detail=f"round {rnd}: {comment[:150]}")
        self._update_task_status(task_id, "needs_revision",
                                 "спека отклонена 3 раза — переформулируйте задачу")
        return "STOP"

    # ------------------------------------------------------------------
    # UI mockup stage (P4): the spec says WHAT the interface must do, the
    # designer agent draws it, the requestor approves the picture, and the
    # coder reproduces the approved HTML instead of inventing the design.
    # ------------------------------------------------------------------
    def _generate_mockup(self, task_id, task_description, ui_design, feedback=""):
        """Run the ui-designer agent -> (screenshot path, mockup html) or None."""
        try:
            import subprocess as _sp, tempfile as _tf, shutil as _sh
            work = _tf.mkdtemp(prefix="mockup-")
            try:
                os.makedirs(os.path.join(work, "mockup"), exist_ok=True)
                fb = (f"\nЗамечания запросившего к предыдущему макету, учесть:\n"
                      f"{feedback}\n" if feedback else "")
                prompt = ("Экран, который нужно спроектировать.\n\n"
                          f"Задача:\n\"\"\"{task_description[:2500]}\"\"\"\n\n"
                          "УТВЕРЖДЁННЫЙ UI DESIGN (следовать буквально):\n"
                          + ui_design[:6000] + fb +
                          "\nЗапиши макет в mockup/index.html.")
                from .opencode_run import opencode_agent
                ok, text, err = opencode_agent(
                    "ui-designer", work, prompt,
                    session=f"ses-mockup-{task_id}", timeout=900)
                html_path = os.path.join(work, "mockup", "index.html")
                if not (ok and os.path.isfile(html_path)):
                    print(f"⚠️ ui-designer produced nothing (ok={ok}, "
                          f"{(err or '')[:100]})", flush=True)
                    return None
                html = open(html_path).read()
                if len(html) < 200:
                    return None
                shot = self._capture_screenshot(task_id, "file://" + html_path,
                                                stage=f"mockup")
                return shot, html
            finally:
                _sh.rmtree(work, ignore_errors=True)
        except Exception as e:
            print(f"⚠️ mockup generation failed: {e}", flush=True)
            return None

    def _mockup_approval_gate(self, task_id, ui_design, shot, rnd):
        """Bell question with the design text + a link to the screenshot."""
        field = "MOCKUP_APPROVAL" if rnd == 1 else f"MOCKUP_APPROVAL_R{rnd}"
        q = ("MOCKUP APPROVAL — согласование внешнего вида до кода. "
             "Ответьте «утвердить», или напишите замечания — дизайнер "
             "перерисует.\n\n" + ui_design[:5000])
        if shot:
            q += f"\n\nСкриншот макета: {shot} (открыть через UI: http://192.168.51.215:5173{shot})"
        self._create_clarifications(task_id, [{
            "field": field, "question": q,
            "why": "ui-designer нарисовал макет по утверждённой спеке; "
                   "кодер обязан воспроизвести его",
            "image": shot or ""}], asked_by="ui-designer")
        self._update_task_status(task_id, "awaiting_input",
                                 f"ожидание утверждения макета (раунд {rnd})")
        self._log_activity(task_id, "mockup_proposed", agent="ui-designer",
                           detail=f"round {rnd}" + (f": {shot}" if shot else ""))
        if not self._wait_for_clarifications(task_id):
            return None
        ans = ""
        _, md = self._md_of(task_id)
        for c in (md.get("clarifications") or []):
            if c.get("field") == field and c.get("status") == "answered":
                ans = str(c.get("answer") or "")
        low = ans.strip().lower()
        if any(low.startswith(w) for w in self.SPEC_APPROVE_WORDS):
            return "approve", ""
        return "revise", ans[:500]

    def _mockup_flow(self, task_id, task_description, change, metadata):
        """Returns 'STOP' (status set) or None to continue into the build."""
        ui = (change or {}).get("ui_design.md") or ""
        if not ui.strip():
            return None          # no UI in the spec: nothing to approve
        feedback = ""
        for rnd in range(1, 3):
            res = self._generate_mockup(task_id, task_description, ui, feedback)
            if not res:
                self._log_activity(task_id, "mockup_failed", agent="ui-designer",
                                   detail="кодер решает UI сам (по конвенциям)")
                return None
            shot, html = res
            verdict = self._mockup_approval_gate(task_id, ui, shot, rnd)
            if verdict is None:
                self._update_task_status(
                    task_id, "needs_revision", "макет не утверждён (таймаут ответа)",
                    metadata={"auto_retry": {"reason": "mockup_approval_timeout",
                                             "attempts_left": 2,
                                             "next_at": time.time() + 3600}})
                return "STOP"
            v, comment = verdict
            if v == "approve":
                if isinstance(metadata, dict):
                    metadata["mockup_html"] = html
                    metadata["ui_design_approved"] = True
                self._merge_metadata(task_id, {"mockup_html": html,
                                               "ui_design_approved": True})
                self._log_activity(task_id, "mockup_approved", agent="ui-designer",
                                   detail=f"round {rnd}, {len(html)} bytes"
                                          + (f", shot {shot}" if shot else ""))
                return None
            feedback = comment
            self._log_activity(task_id, "mockup_rejected", agent="ui-designer",
                               detail=f"round {rnd}: {comment[:150]}")
        self._update_task_status(task_id, "needs_revision",
                                 "макет отклонён 2 раза — уточните требования к UI")
        return "STOP"

    @contextlib.contextmanager
    def _task_slot(self, task_id):
        """One slot per concurrently running task (MAX_CONCURRENT_TASKS).

        A task that cannot get a slot waits in status 'queued' - visible, with a
        reason, and it starts by itself when a slot frees. Every entry point
        (first assign, restart, re-submit, resume) funnels through here, so no
        path can build in parallel beyond the limit.

        The wait queue is FIFO by enqueue time: a resubmitted task never
        overtakes one that queued earlier (priority is only a UI hint). A new
        request for a task that is still queued supersedes the stale waiter,
        which exits with SlotSuperseded instead of building twice.

        The starved timer (SLOT_STARVE_SECONDS) applies ONLY to tasks whose
        work already started (a build_project/rework step in the activity):
        that run hung and the wait is a real loss. A task that just waits for
        a slot waits without a time limit and logs 'slot_waiting' every
        SLOT_WAIT_LOG_SECONDS for observability.

        Slots are owned by a handle, not by a thread: restarting a task must be
        able to reclaim the slot its previous (now orphaned) run still holds,
        otherwise the new run queues behind a zombie and nothing ever moves."""
        slots = getattr(self, "_slots", None)
        if slots is None:
            slots = self._slots = {}
        tls = getattr(self, "_slot_tls", None)
        if tls is None:
            tls = self._slot_tls = threading.local()
        # P3∩P5: a platform stop (unfixable cause) pauses every new
        # acquisition; read errors fail CLOSED (no entry). The waiting task's
        # status is not mutated; one activity line per episode.
        from . import platform_health as _ph
        import psycopg2
        _conn = getattr(getattr(self, "task_storage", None), "connection", None)
        if _conn is not None and not getattr(tls, "in_slot", False):
            _refused = False
            while True:
                try:
                    # B5: dedicated short-lived connection — the shared one
                    # is not thread-safe; OperationalError retries inside.
                    _ac = None
                    try:
                        _ac = psycopg2.connect(**self.task_storage._conn_args)
                        _alert_on = _ph.alert_active(_ac)
                    finally:
                        if _ac is not None:
                            try:
                                _ac.close()
                            except Exception as _sil_e:  # P11: silent swallow made visible
                                print(f"⚠️ except-pass task_assignment.py:4176: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
                    if not _alert_on:
                        break
                except psycopg2.Error as _pe:
                    # transient DB clash is NOT a stop signal: retry next loop
                    self._log_activity(task_id, "slot_alert_read_retry",
                                       agent="it-lead", detail=str(_pe)[:120])
                except Exception as _ae:
                    raise SlotRefused(f"platform-alert unreadable (fail-closed): {_ae}")
                if not _refused:
                    _refused = True
                    self._log_activity(task_id, "slot_refused", agent="it-lead",
                                       detail="platform_alert: конвейер остановлен "
                                              "— см. /api/platform/status")
                time.sleep(30)
        held = getattr(tls, "held", None)
        if held is None:
            held = tls.held = set()
        if task_id in held:
            # RE-ENTRANT: a restart thread already holds this task's slot and
            # calls into the plan flow, which asks again. With a limit of 1 that
            # is a self-deadlock - the thread waits for a permit it owns.
            yield {"task_id": task_id, "released": True, "reentrant": True}
            return
        if str(task_id or "").lower().startswith("test-"):
            # smoke-child of a running task: inherits capacity via its own
            # mini-slot instead of the main queue (see _CHILD_SEM). The parent
            # is blocked waiting for this child - the main slot must never
            # gate it.
            with _CHILD_SEM:
                yield {"task_id": task_id, "released": True, "child": True}
            return
        cond = _slot_cond(self)
        handle = {"task_id": task_id, "released": False, "t0": time.time(),
                  "thread": threading.current_thread()}
        held.add(task_id)
        entry = None
        with cond:
            # fast path only while nobody is queued ahead: a free permit must
            # never be stolen from the head of the FIFO by a late arrival
            if _slot_head_locked(self) is None and \
                    _PIPELINE_SEM.acquire(blocking=False):
                granted = True
            else:
                granted = False
                # re-submission/restart of a task that is still queued: the
                # new run takes the old waiter's place; the old thread exits
                for e in list(self._slot_q):
                    if e["task_id"] == task_id and not e.get("superseded"):
                        e["superseded"] = True
                entry = {"task_id": task_id, "t0": time.time(), "superseded": False}
                self._slot_q.append(entry)
                cond.notify_all()  # a superseded head must wake and step aside
        if not granted:
            # honest queue display: a task waiting for its turn is 'queued'
            # with a reason, not 'in_progress' (operator rule 2026-12-11)
            marked = False
            try:
                # B5: hot-path read on a dedicated connection
                cur_status = (self.task_storage.read_short(
                    "SELECT status FROM task_registry WHERE task_id=%s",
                    (task_id,)) or "") if self.task_storage else ""
                if cur_status in ("submitted", "in_progress", "queued"):
                    # 'queued' here also covers the status the restart handler
                    # wrote itself — otherwise a restarted task wins the slot
                    # but keeps showing «ждёт слот» forever (dashboard 0)
                    self._update_task_status(task_id, "queued", "ждёт слот", force=True)
                    marked = True
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:4245: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            try:
                _slot_wait_for_turn(self, task_id, entry)
            except BaseException:
                held.discard(task_id)
                _slot_drop(self, entry)
                raise
            if marked:
                try:
                    self._update_task_status(task_id, "in_progress",
                                             "слот получен", force=True)
                except Exception as _sil_e:  # P11: silent swallow made visible
                    print(f"⚠️ except-pass task_assignment.py:4257: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            self._log_activity(task_id, "slot_granted", agent="it-lead",
                               detail="слот освобождён — продолжаю")
        slots[task_id] = handle
        try:
            yield handle
        finally:
            held.discard(task_id)
            if slots.get(task_id) is handle:
                slots.pop(task_id, None)
            if not handle.get("released"):
                handle["released"] = True
                _PIPELINE_SEM.release()
            # a reclaimed zombie skips this: reclaim already returned the permit
            _slot_wake(self)  # whoever freed the permit: let the head take it

    def _reclaim_slot(self, task_id):
        """Take the slot away from a previous run of this task (restart/rework).

        The permit is returned exactly once - here - and the zombie's finally is
        told to skip it (handle marked released). Otherwise the restart queues
        behind its own dead predecessor, or the permit is returned twice and the
        limit silently inflates. A stale queued waiter of the same task is not
        touched here: the new run supersedes it when it registers in the queue."""
        handle = getattr(self, "_slots", {}).get(task_id)
        if handle and not handle["released"]:
            handle["released"] = True
            getattr(self, "_slots", {}).pop(task_id, None)
            _PIPELINE_SEM.release()
            try:
                self._log_activity(task_id, "slot_reclaimed", agent="it-lead",
                                   detail="предыдущий поток задачи перезапущен — "
                                          "его слот освобождён, чтобы очередь не встала")
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:4291: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            _slot_wake(self)

    def _with_slot(self, task_id, fn):
        with self._task_slot(task_id):
            return fn()

    def _execute_multifile_plan(self, task_id: str, task_description: str, file_manifest: list,
                                llm_plan: dict = None, metadata: dict = None,
                                route: str = "gated", prebuilt_git_url: str = None,
                                deploy_task_id: str = None):
        with self._task_slot(task_id):
            return self._execute_multifile_plan_body(
                task_id, task_description, file_manifest, llm_plan=llm_plan,
                metadata=metadata, route=route, prebuilt_git_url=prebuilt_git_url,
                deploy_task_id=deploy_task_id)

    def _execute_multifile_plan_body(self, task_id: str, task_description: str, file_manifest: list,
                                llm_plan: dict = None, metadata: dict = None, route: str = "gated",
                                prebuilt_git_url: str = None, deploy_task_id: str = None):
        """Fan-out: one coder generate_file call per manifest file, then QA gate on the tree.
        route='simple' skips the security gate (plain scripts have no network surface).
        prebuilt_git_url: skip the build phase entirely (rework: tree already built);
        deploy_task_id: deploy under a different task's edge route (rework -> parent)."""
        try:
            from concurrent.futures import ThreadPoolExecutor
            coder_endpoint = self.routing_engine.get_agent_endpoint("implementation-engineer")
        except Exception as e:
            coder_endpoint = None
            print(f"⚠️ fan-out endpoint lookup failed: {e}")
        if not coder_endpoint:
            self._update_task_status(task_id, "failed", "implementation-engineer unavailable for fan-out")
            return
        coder_endpoint = coder_endpoint.replace("0.0.0.0", "127.0.0.1")
        # prerequisites: do not build on top of work that has not landed
        pending = self._prereq_pending(task_id, metadata)
        if pending:
            self._update_task_status(task_id, "blocked",
                                     "ждёт завершения: " + ", ".join(pending))
            self._log_activity(task_id, "prereq_pending", agent="it-lead",
                               detail="пока не done: " + ", ".join(pending))
            return
        # Baseline at seeding (web-service, не binary): is the FULL pytest suite
        # green on the base tree BEFORE the coder touches it? Green -> the QA
        # contract must cover the whole suite, so a cross-task regression
        # (#44 ломает тесты #42/#43) cannot slip through a task-scoped gate;
        # red/absent -> the old task-scoped contract, so legacy trees that fail
        # on the environment do not strangle every task.
        baseline_green = False
        if not prebuilt_git_url:
            try:
                _bl = self._seed_baseline_pytest(task_id, metadata)
                baseline_green = bool(_bl and _bl.get("green"))
            except Exception as e:
                print(f"⚠️ baseline pytest failed for {task_id}: {e}", flush=True)
        # Sample passport: if the requestor attached images, extract their
        # metadata deterministically (no LLM) BEFORE anything reasons about
        # the task - the spec writer, the coder and QA all get the same
        # factual picture of the samples first.
        att_dir = os.path.join(_BASE_DIR, "data", "task-files", task_id)
        if os.path.isdir(att_dir) and os.listdir(att_dir):
            try:
                from . import sample_passport
                pj = os.path.join(att_dir, "passport.json")
                if os.path.isfile(pj):
                    # the web-ui backend already built it at upload time
                    _pp = json.load(open(pj))
                    pp_md = (f"Sample set passport: {_pp['count']} images, "
                             f"{_pp['with_capture_time']} with capture time. "
                             f"Devices: {', '.join(_pp.get('devices') or []) or '—'}. "
                             f"Formats: {', '.join(_pp.get('formats') or [])}.")
                else:
                    _pp, pp_md = sample_passport.write_passport(att_dir)
                if pp_md:
                    if isinstance(metadata, dict):
                        metadata["sample_passport"] = pp_md
                    self._merge_metadata(task_id, {"sample_passport": pp_md})
                    self._log_activity(task_id, "samples_passported", agent="it-lead",
                                       detail=f"{_pp['count']} images, "
                                              f"{_pp['with_capture_time']} with "
                                              "capture time")
            except Exception as e:
                print(f"⚠️ sample passport failed: {e}", flush=True)
                self._log_activity(task_id, "samples_passport_failed", agent="it-lead",
                                   detail=f"спека и QA будут без паспорта образцов: {str(e)[:120]}")
        # spec-first (P2): agree the change with the requestor before coding.
        # Runs inside the plan thread, so the approval wait never blocks the
        # assignment request.
        if not prebuilt_git_url and self._spec_first_enabled(metadata):
            if not self._md_flag(metadata, "spec_first") and self._pid_from(metadata or {}):
                self._log_activity(task_id, "spec_first_auto", agent="it-lead",
                                   detail="product task: spec-first is the default, "
                                          "context.spec_first=false opts out")
            if self._spec_first_flow(task_id, task_description, metadata) == "STOP":
                return
        # "Requires client": guarantee a verification client regardless of planner mood
        if not prebuilt_git_url and self._md_flag(metadata, "requires_client") and \
                not any(str(f.get("path", "")).endswith("client.py") for f in file_manifest):
            file_manifest = list(file_manifest) + [{
                "path": "client.py",
                "spec": "standalone stdlib verification client. Usage: python client.py "
                        "<BASE_URL>. Exercises EVERY endpoint documented in README (for MCP: "
                        "POST /mcp initialize, tools/list, and one tools/call). Prints "
                        "'PASS <check>' or 'FAIL <check>' per check and exits 0 only if all pass.",
            }]
        # Derived boilerplate (requirements.txt is built from sibling .py imports)
        # must run AFTER the parallel code wave, not inside it.
        def _is_deferred(f):
            import os as _os
            return _os.path.basename(str(f.get("path", "")).lower()) in ("requirements.txt", ".env.example")
        deferred_files = [f for f in file_manifest if _is_deferred(f)]
        main_files = [f for f in file_manifest if not _is_deferred(f)]
        manifest_str = "\n".join(f"- {f.get('path')}: {f.get('spec', '')}" for f in file_manifest)

        def gen_one(entry):
            path = entry.get("path")
            last = {}
            for attempt in range(3):  # transient engine contention is real (batch-1 GPU)
                out = self._generate_one(coder_endpoint, task_id, path,
                                         entry.get("spec", ""), manifest_str, task_description)
                if out.get("success"):
                    return path, out
                last = out
                if attempt < 2:
                    import time as _t
                    _t.sleep(10 * (attempt + 1))
            return path, last

        # Phase A: one self-verifying opencode coder session for the whole
        # manifest. Fan-out is the LEGITIMATE mode only when opencode is absent
        # (OPENCODE_BUILD=0 / no binary); a failed build must fail the task
        # honestly, not silently ship a degraded per-file stub.
        # prebuilt_git_url skips building (rework).
        git_url = prebuilt_git_url
        results = None
        if not git_url and os.environ.get("OPENCODE_BUILD", "1") != "0":
            base = None
            try:
                md = metadata or {}
                pid = self._pid_from(md)
                if pid:
                    with self.task_storage.connection.cursor() as pc:
                        pc.execute("SELECT name, mirror_url FROM products WHERE id=%s",
                                   (int(pid),))
                        prow = pc.fetchone()
                    self.task_storage.connection.commit()
                    if prow:
                        base = prow[1]
                        # multi-file tree iteration, like rework: the planner's
                        # greenfield manifest would confuse the artifact validator
                        file_manifest = self._gated_manifest_synth()
                        self._log_activity(task_id, "product_source", agent="it-lead",
                                           detail=f"building on product '{prow[0]}' mirror")
            except Exception:
                base = None
            git_url, why, berr = self._build_via_opencode(
                task_id, task_description, file_manifest,
                coder_endpoint, metadata, base_tree=base)
            if git_url is None and why == "failed":
                # opencode was available but the build failed: fail the task
                # with the real error instead of shipping a degraded stub.
                self._log_activity(task_id, "build_failed",
                                   agent="implementation-engineer",
                                   detail=(berr or "")[:500])
                self._update_task_status(
                    task_id, "failed",
                    f"opencode build failed: {(berr or '')[:300]}")
                # P9: a self-fix that could not even start because the fixer
                # (opencode) is dead must be a platform-visible banner, not a
                # silently failed task. Signature-matched, cleared on the
                # next successful self-fix (see _finalize_selffix).
                try:
                    _md0, _md1 = self._md_of(task_id)
                    _b = (berr or "").lower()
                    if _md1.get("selffix_area") and any(
                            sig in _b for sig in ("binary not found",
                                                  "serve not up",
                                                  "connection refused",
                                                  "no such file")):
                        from . import platform_health as _ph
                        _ph.set_state(self.task_storage.connection,
                                      "selffix_unavailable",
                                      {"reason": (berr or "")[:200],
                                       "task_id": task_id,
                                       "ts": time.time()})
                        self._log_activity(
                            task_id, "selffix_unavailable", agent="it-lead",
                            detail="чинильщик (opencode) недоступен — "
                                   "см. /api/platform/status")
                except Exception as _sue:
                    print(f"⚠️ selffix_unavailable marker: {_sue}")
                return
            if git_url is None and why == "awaiting_input":
                # status already set to needs_revision by the timeout path
                return
            # why == "unavailable" -> fall through to per-file fan-out (legit)
            if git_url is None and why == "unavailable":
                self._log_activity(task_id, "build_mode", agent="it-lead",
                                   detail="opencode unavailable on host -> per-file fan-out")
        if git_url is None:
            results = {}
            with ThreadPoolExecutor(max_workers=3) as ex:
                for path, out in ex.map(gen_one, main_files):
                    results[path] = out
                    self._log_activity(task_id, "file_generated", agent="implementation-engineer",
                                       detail=f"{path}: {'ok' if out.get('success') else 'FAILED'}")
                    print(f"🧩 fan-out {task_id} {path}: "
                          f"{'ok' if out.get('success') else str(out)[:120]}", flush=True)
            for entry in deferred_files:  # deterministic, needs siblings on disk
                path, out = gen_one(entry)
                results[path] = out
                self._log_activity(task_id, "file_generated", agent="implementation-engineer",
                                   detail=f"{path}: {'ok' if out.get('success') else 'FAILED'}")
                print(f"🧩 fan-out {task_id} {path} (deferred): "
                      f"{'ok' if out.get('success') else str(out)[:120]}", flush=True)
            failed = [p for p, o in results.items() if not o.get("success")]
            for p in list(failed):  # sequential second pass after parallel burst
                entry = next((f for f in file_manifest if f.get("path") == p), None)
                if entry:
                    print(f"🧩 fan-out retry {task_id} {p}", flush=True)
                    _, out = gen_one(entry)
                    results[p] = out
                    print(f"🧩 fan-out {task_id} {p} (retry): "
                          f"{'ok' if out.get('success') else str(out)[:120]}", flush=True)
            failed = [p for p, o in results.items() if not o.get("success")]
            if failed:
                self._update_task_status(task_id, "failed", f"generate_file failed for: {failed}")
                return
            git_url = next((o["git_url"].rsplit("/", 1)[0] for o in results.values()
                            if o.get("git_url")), "")
        if git_url and self.task_storage:
            # persist the artifact location BEFORE gates run: if this thread
            # ever dies (service restart), the tree is not orphaned and a
            # rework can still be requested against it
            try:
                self._merge_metadata(task_id, {"git_url": git_url, "path": git_url,
                                               "storage_type": "git"})
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:4505: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        # A product artifact is a CODEBASE, not a web app to boot: without this
        # the contract planner keeps choosing "start the backend and probe it"
        # for tasks that only edited library code, and the smoke dies on
        # unrelated startup errors (observed: web-ui/backend/main.py import).
        _hint = ""
        if self._is_codebase_artifact(metadata):
            _hint = ("АРТЕФАКТ = кодовая база продукта (зеркало репозитория), а не "
                     "отдельное веб-приложение. Контракт обязан быть kind=cli: "
                     "install='' (или pip install -r <requirements>), run="
                     "\"python -m pytest -q <каталог тестов из дерева>\". Не "
                     "запускать серверы и не делать HTTP-healthcheck: приёмка "
                     "такой задачи - её собственный pytest.")
        # Scope the planner: with a GREEN baseline the contract must cover the
        # whole suite (any failing test = gate failure); otherwise it aims at
        # THIS task's tests only - a whole legacy directory would judge the
        # coder on suites the task never touched.
        _scope = contract_scope_hint(file_manifest, baseline_green=baseline_green)
        _hint = f"{_hint}\n{_scope}" if _hint else _scope
        qa_ok, qa_info = self._run_qa_gate(task_id, git_url, task_id,
                                           answers_text=_hint,
                                           file_manifest=file_manifest)
        # QA-side clarification: the contract planner could not decide how to
        # run/test this artifact without requestor input (backend URL, creds,
        # test target). Pause THIS thread, wait for answers, re-plan the
        # contract from scratch (the cached one was made without the answers).
        need = ((qa_info.get("smoke_run") or {}).get("contract") or {}).get("need_info") \
            if isinstance(qa_info, dict) else None
        if isinstance(need, list) and need:
            added = self._create_clarifications(task_id, need, asked_by="qa-engineer")
            if not added and getattr(self, "_last_auto", []):
                # nothing to ask the human: the host answered it. The contract
                # was still planned WITHOUT those values, so re-plan now.
                self._log_activity(task_id, "clarification_resumed", agent="it-lead",
                                   detail="QA contract re-planned с ответами хоста")
                self._invalidate_qa_contract(task_id)
                qa_ok, qa_info = self._run_qa_gate(
                    task_id, git_url, task_id,
                    answers_text=((_hint + "\n\n") if _hint else "")
                    + self._answers_text(task_id), file_manifest=file_manifest)
            if added:
                self._update_task_status(
                    task_id, "awaiting_input",
                    "QA needs details: " + ", ".join(a["field"] for a in added))
                self._log_activity(task_id, "clarification_requested", agent="qa-engineer",
                                   detail="; ".join(a["question"][:80] for a in added))
                if not self._wait_for_clarifications(task_id):
                    self._update_task_status(task_id, "needs_revision",
                                             "clarification timeout at QA gate")
                    self._log_activity(task_id, "clarification_timeout", agent="it-lead")
                    return
                self._log_activity(task_id, "clarification_resumed", agent="it-lead",
                                   detail="QA contract re-planned with requestor answers")
                self._invalidate_qa_contract(task_id)
                qa_ok, qa_info = self._run_qa_gate(task_id, git_url, task_id,
                                                   answers_text=(
                                                       (_hint + "\n\n") if _hint else "")
                                                       + self._answers_text(task_id),
                                                   file_manifest=file_manifest)
        # A gate that could not run is not a gate that passed: the fail-open
        # branch returns ok=True, and logging that as "PASS" right after a
        # "SKIPPED fail-open" line is exactly the silent degradation we are
        # removing. Say SKIPPED and keep the reason visible.
        if isinstance(qa_info, dict) and qa_info.get("skipped"):
            _qa_detail = f"SKIPPED (не проверено, а пропущено): {qa_info['skipped']}"[:200]
        else:
            _qa_detail = ("PASS" if qa_ok
                          else "FAIL: " + self._qa_fail_brief(qa_info))
        self._log_activity(task_id, "qa_gate", agent="qa-engineer", detail=_qa_detail)
        # A failed gate has two very different causes. If the run contract is
        # what is broken (bad path, nothing collected, missing dependency) the
        # coder's code was never judged: re-plan the contract instead of sending
        # a working implementation off to rewrite itself.
        if not qa_ok:
            _chk = self._contract_preflight(qa_info, file_manifest)
            _reason = contract_bug_reason(self._qa_gate_text(qa_info)) \
                or ("" if _chk.get("valid") else _chk["reason"])
            if _reason:
                qa_ok, qa_info, _used, _spent = self._replan_contract(
                    task_id, git_url, qa_info, _reason, answers_text=_hint,
                    file_manifest=file_manifest)
                if _spent:
                    self._update_task_status(
                        task_id, "needs_revision",
                        f"контракт невалиден, планировщик не смог ({_reason}); "
                        "код не переписывался: провал относится на контракт")
                    return
                if not qa_ok:
                    self._log_activity(
                        task_id, "qa_gate", agent="qa-engineer",
                        detail="FAIL после переплана контракта: "
                               + self._qa_fail_brief(qa_info))
        if not qa_ok:
            qa_ok, qa_info = self._repair_and_recheck(
                task_id, task_description, file_manifest, coder_endpoint,
                git_url, manifest_str, qa_info)
        if not qa_ok:
            self._update_task_status(task_id, "needs_revision",
                                     f"QA gate failed: " + self._qa_fail_brief(qa_info, 600))
            return
        if self.task_storage and git_url:
            # store git_url without flipping status to done mid-pipeline
            self._merge_metadata(task_id, {"git_url": git_url, "path": git_url,
                                                   "storage_type": "git"})
            self._update_task_status(task_id, "review", "QA passed, gates in progress")
        if route == "gated":
            # Scope the scan to what the task changed: on a product task the
            # artifact tree IS the product, and legacy findings in untouched
            # files would make the gate unwinnable forever.
            man = {str(e.get("path")) for e in (file_manifest or [])
                   if isinstance(e, dict) and e.get("path")}
            bas = self._product_base_files(metadata)
            self._log_activity(
                task_id, "security_scope", agent="it-lead",
                detail=(f"гейт проверяет дифф задачи: манифест {len(man)} файл(ов), "
                        f"в продукте до задачи было {len(bas)} файл(ов); находки "
                        "вне диффа показываются отдельной строкой как "
                        "предсуществующий долг"
                        if (man or bas) else
                        "ни манифеста, ни снимка продукта нет — сканирую всё дерево "
                        "и всё считается диффом"))
            sec_ok, sec_info = self._security_gate(task_id, git_url,
                                                  manifest=man, base=bas)
            _pre = (sec_info or {}).get("pre_existing") or {}
            _tail = (f" | вне диффа: {_pre.get('count')} находок "
                     f"(high: {_pre.get('high')}): "
                     f"{'; '.join(_pre.get('sample') or [])[:150]}" if _pre else "")
            self._log_activity(
                task_id, "security_gate", agent="security-reviewer",
                # a scan that could not run is not a scan that passed (seen: the
                # security service timed out at 600 s and the feed said PASS)
                detail=(f"SKIPPED (не проверено, а пропущено): {sec_info['skipped']}"[:200]
                        if isinstance(sec_info, dict) and sec_info.get("skipped")
                        else ("PASS" if sec_ok
                              else f"FAIL: {json.dumps(sec_info)[:200]}")) + _tail)
            if _pre and self.task_storage:
                self._merge_metadata(task_id, {"security_pre_existing": _pre})
            if not sec_ok:
                # one automatic repair pass before escalating to the requestor
                self._log_activity(task_id, "security_repair", agent="it-lead",
                                   detail=f"feeding {len(sec_info.get('findings') or [])} "
                                          f"finding(s) back to the coder, then rescan")
                sec_ok, sec_rescan = self._security_repair(
                    task_id, coder_endpoint, git_url, sec_info,
                    manifest=man, base=bas)
                self._log_activity(task_id, "security_gate_rescan", agent="security-reviewer",
                                   detail="PASS" if sec_ok else f"FAIL: {json.dumps(sec_rescan)[:200]}")
            if not sec_ok:
                self._update_task_status(task_id, "needs_revision",
                                         f"security scan failed: {json.dumps(sec_info)[:400]}")
                return
            self._advisory_review(task_id)  # non-blocking; verdict in metadata
        else:
            self._log_activity(task_id, "security_gate", agent="security-reviewer",
                               detail="skipped (simple route)")
        # artifact_kind=binary: publish the built file and skip every web
        # gate below (deploy/healthcheck/screenshot/visual_review/acceptance).
        if self._finalize_binary_artifact(task_id, metadata,
                                          file_manifest=file_manifest,
                                          results=results,
                                          prebuilt_git_url=prebuilt_git_url):
            return
        wf_join = " ".join((llm_plan or {}).get("workflow_sequence", []) if isinstance(llm_plan, dict) else [])
        want_deploy = "devops" in wf_join or \
            "deploy_after_implementation\": true" in json.dumps(metadata or {}).lower()
        if want_deploy and git_url:
            dep_tid = deploy_task_id or task_id
            self._log_activity(task_id, "deploy", agent="devops-release-engineer", detail="started")
            # env requirements of the product: page the bell with a DECISION
            # (never a question about where values come from) and start the
            # container with what the host .env already declares - non-blocking
            self._product_env_guard(dep_tid, metadata)
            env_file = self._product_env_file(dep_tid, metadata)
            dep = self._deploy_multifile(dep_tid, git_url, env_file=env_file,
                                         product_id=self._pid_from(metadata))
            url = dep.get("deployment_url")
            self._log_activity(task_id, "deploy_done", agent="devops-release-engineer",
                               detail=url or f"error: {str(dep.get('error'))[:200]}")
            if not url and dep.get("error"):
                # container crash after green QA: feed traceback into repair, redeploy once
                fake_qa = {"smoke_run": {"stderr": str(dep["error"])[-1500:]}}
                fixed, _ = self._repair_and_recheck(
                    task_id, task_description, file_manifest, coder_endpoint,
                    git_url, manifest_str, fake_qa)
                if fixed:
                    dep = self._deploy_multifile(dep_tid, git_url, env_file=env_file,
                                                 product_id=self._pid_from(metadata))
                    url = dep.get("deployment_url")
            if url:
                healthy, why = self._deployment_healthy(url)
                self._log_activity(task_id, "deploy_health", agent="it-lead",
                                   detail=why if healthy else f"unhealthy: {why}")
                if not healthy:
                    self._update_task_status(task_id, "needs_revision",
                                             f"deployed container unhealthy at {url}: {why}")
                    return
                # healthy: a product task gets its stable alias URL now, and the
                # previous prod container of THIS product is stopped (postmortem
                # fixes 1+3). Preview deploys (no product_id) keep the task URL.
                stable = self._promote_product_alias(dep_tid, dep, metadata)
                if stable:
                    self._log_activity(task_id, "deploy_alias", agent="it-lead", detail=stable)
                    self._merge_metadata(task_id, {"deployment_url": stable})
                    url = stable
                shot = self._capture_screenshot(task_id, url)
                if shot:
                    self._merge_metadata(task_id, {"screenshots": [
                        {"stage": "deploy", "url": shot, "ts": time.time()}]})
                    self._log_activity(task_id, "screenshot", agent="it-lead", detail=shot)
                    vis_ok = self._visual_gate(task_id, task_description)
                    if vis_ok is False:
                        _rv = ((self._md_of(task_id)[1] or {}).get("visual_review") or {})
                        self._update_task_status(
                            task_id, "needs_revision",
                            "visual review FAIL против утверждённого UI-дизайна: "
                            + "; ".join(str(x) for x in (_rv.get("issues") or []))[:300])
                        return
                acc_ok, acc_out = self._run_client_acceptance(task_id, url)
                self._log_activity(task_id, "client_acceptance", agent="qa-engineer",
                                   detail=("PASS" if acc_ok else f"FAIL: {acc_out[:200]}")
                                   if acc_ok is not None else "skipped (no client.py)")
                if acc_ok is False:
                    self._update_task_status(task_id, "needs_revision",
                                             f"client acceptance failed against {url}: {acc_out[:300]}")
                    return
                if self._finalize_selffix(task_id):
                    return
                if self._sync_product_mirror(task_id, metadata):
                    # stale base: PR blocked / auto-reseed triggered / needs_revision
                    return
                self._generate_docs(task_id)
                self._update_task_status(task_id, "done",
                                         ("Rework deliverable: gates passed, redeployed at " + url
                                          if prebuilt_git_url else
                                          f"Multi-file deliverable: {len(results or file_manifest)} files, "
                                          f"QA passed, deployed at {url}"))
                return
            self._update_task_status(task_id, "needs_revision",
                                     f"deploy failed: {str(dep)[:200]}")
            return
        if self._finalize_selffix(task_id):
            return
        if self._sync_product_mirror(task_id, metadata):
            # stale base: PR blocked / auto-reseed triggered / needs_revision
            return
        self._generate_docs(task_id)
        _qi = locals().get("qa_info")
        _qa_note = ("QA SKIPPED (гейт не выполнялся)"
                    if isinstance(_qi, dict) and _qi.get("skipped")
                    else "QA passed")
        # P5 policy (б): a skipped gate never stops the queue (safe with one
        # slot) but must be VISIBLE on the finished task — the flag rides in
        # status_reason, the UI shows it without reload.
        _skipped_gates = [g for g, info in (("qa", _qi),
                                            ("security", locals().get("sec_info")))
                          if isinstance(info, dict) and info.get("skipped")]
        if _skipped_gates:
            self._merge_metadata(task_id, {"gates_skipped": _skipped_gates})
        # B8: binary deliverables must be published BEFORE done — the rework/
        # resume path used to bypass _finalize_binary_artifact entirely
        # (task-aichat-v3-001: APK built, done, no artifact_url, P8 probe
        # never ran). The callee guards on kind (web-service -> False, nothing
        # published), publishes, runs the P8 HEAD probe and sets done itself.
        if self._finalize_binary_artifact(
                task_id, metadata,
                prebuilt_git_url=locals().get("prebuilt_git_url")):
            return
        self._update_task_status(task_id, "done",
                                 ("Rework deliverable: " + _qa_note + " (no deploy expected)"
                                  if prebuilt_git_url else
                                  f"Multi-file deliverable: {len(results or file_manifest)} files, " + _qa_note)
                                 + (f", gates_skipped={_skipped_gates}" if _skipped_gates else ""))

    def _generate_docs(self, task_id):
        """Post-gates best-effort: documentation-engineer writes
        docs/REQUIREMENTS.md + docs/ARCHITECTURE.md into the results tree.
        Fire-and-forget: never affects the task status."""
        def _run():
            try:
                services = self.mcp_registry_client.list_services(use_cache=True)
                ep = next((s["endpoint"].replace("0.0.0.0", "127.0.0.1")
                           for s in services if isinstance(s, dict)
                           and "documentation" in (s.get("name") or "").lower()
                           and s.get("endpoint")), None)
                if ep:
                    from .platform_health import is_fresh
                    _doc = next((x for x in services if isinstance(x, dict)
                                 and "documentation" in (x.get("name") or "").lower()), {})
                    if not is_fresh(_doc):
                        ep = None
                        _doc_stale = True
                    else:
                        _doc_stale = False
                if not ep:
                    self._log_activity(
                        task_id, "docs", agent="it-lead",
                        detail="skipped (documentation-engineer registration "
                               "stale)" if locals().get("_doc_stale") else
                               "skipped (documentation-engineer not registered)")
                    return
                import requests as _rq
                r = _rq.post(ep, json={"jsonrpc": "2.0", "id": f"docs-{task_id}",
                                       "method": "tools/call",
                                       "params": {"name": "generate_task_docs",
                                                  "arguments": {"task_id": task_id}}},
                             timeout=300)
                ok = r.status_code == 200 and "error" not in r.json()
                self._log_activity(task_id, "docs", agent="documentation-engineer",
                                   detail="ok" if ok else f"skipped (http {r.status_code})")
            except Exception as e:
                try:
                    self._log_activity(task_id, "docs", agent="documentation-engineer",
                                       detail=f"skipped ({str(e)[:80]})")
                except Exception as _sil_e:  # P11: silent swallow made visible
                    print(f"⚠️ except-pass task_assignment.py:4817: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        threading.Thread(target=_run, daemon=True).start()

    def _pid_from(self, md, depth=0):
        """product_id may sit at top level or nested in assign wrappers."""
        if not isinstance(md, dict) or depth > 4:
            return None
        if md.get("product_id"):
            return md["product_id"]
        for v in md.values():
            r = self._pid_from(v, depth + 1)
            if r:
                return r
        return None

    def _sync_stop(self, task_id, detail):
        """P3: a product_sync failure is either retryable (needs_revision)
        or unfixable-by-rebuild (platform stop + marker + page)."""
        from . import platform_health as _ph
        if _ph.classify_failure(detail) == "unfixable":
            _ph.raise_alert(self.task_storage.connection, detail)
            self._merge_metadata(task_id, {"platform_alert": True})
            self._log_activity(task_id, "platform_alert", agent="it-lead",
                               detail=f"стоп (непоправимо пересборкой): {detail[:200]}")
            return True
        self._update_task_status(task_id, "needs_revision", f"product_sync: {detail[:200]}")
        return True

    def _sync_product_mirror(self, task_id, metadata):
        """After gates: an accepted task becomes a PULL REQUEST to the product's
        work repo - never a silent push to main.

        Variant A: the work repo is the same repository the runtime is deployed
        from, so the coder's diff is always against live code, and a human
        decides when it lands. The PR carries the artifact tree and the openspec
        archive, so specs and code merge together."""
        try:
            md = metadata or {}
            pid = self._pid_from(md)
            if not pid:
                # rework (and self-fix) call the plan with a minimal metadata
                # dict that carries no product_id - the task's stored metadata
                # does. Falling back here is what makes a REWORK reach the PR
                # branch; without it product_sync silently did nothing (observed
                # on task-aichat-v2-002: rework passed gates, PR branch stale).
                try:
                    md = self._md_of(task_id)[1] or md
                    pid = self._pid_from(md)
                except Exception as _sil_e:  # P11: silent swallow made visible
                    print(f"⚠️ except-pass task_assignment.py:4866: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            if not pid:
                self._log_activity(task_id, "product_sync", agent="it-lead",
                                   detail="skipped (no product_id in task metadata)")
                return
            from . import products as _prod
            u = _prod.urls(self.task_storage.connection, pid)
            if not u or not u["work_url"]:
                self._log_activity(task_id, "product_sync", agent="it-lead",
                                   detail="skipped (product has no work repo)")
                return
            pname, mirror, work_repo = u["name"], u["base_url"], u["work_url"]
            import shutil as _sh
            import subprocess as _sp
            import tempfile as _tf
            res_repo = "/tmp/mcp-vibe-coding-git/repo"
            pl = _sp.run(["git", "-C", res_repo, "pull", "-q", "--rebase", "origin", "main"],
                         capture_output=True, timeout=300)
            if pl.returncode != 0:
                # dirty worktree (e.g. tmpfiles cleanup) blocks the rebase:
                # discard foreign changes to tracked files and retry once
                _sp.run(["git", "-C", res_repo, "rebase", "--abort"], capture_output=True)
                _sp.run(["git", "-C", res_repo, "checkout", "--", "."], capture_output=True)
                pl = _sp.run(["git", "-C", res_repo, "pull", "-q", "--rebase", "origin", "main"],
                             capture_output=True, timeout=300)
                if pl.returncode != 0:
                    return self._sync_stop(task_id, f"results clone unsynced: "
                                             f"{(pl.stderr or b'')[:100]!r}")
            src = os.path.join(res_repo, "results", task_id)
            if not os.path.isdir(src):
                self._log_activity(task_id, "product_sync", agent="it-lead",
                                   detail="skipped (no results tree)")
                return
            tmp = _tf.mkdtemp(prefix="prod-sync-")
            try:
                work = os.path.join(tmp, "w")
                # clone with credentials when the base is our GitHub repo
                clone_src = _prod.auth_push_url(mirror) or mirror
                cl = _sp.run(["git", "clone", "--", clone_src, work],
                             capture_output=True, text=True, timeout=300)
                if cl.returncode != 0:
                    return self._sync_stop(task_id, f"clone: {cl.stderr[:100]}")
                # ADDITIVE copy. The old code wiped the repo and pasted the
                # artifact tree over it: when a task's tree was partial (a
                # library task that only wrote 4 files), the product lost
                # everything else - observed: the platform mirror shrank from
                # 744 files to 25. Files the task did not touch are not the
                # task's to delete.
                before = {}
                for root, _, fs in os.walk(work):
                    if "/.git" in root:
                        continue
                    for fn in fs:
                        before[os.path.relpath(os.path.join(root, fn), work)] = True
                added, changed = 0, 0
                for item in os.listdir(src):
                    if item in (".git", "docs", "MANIFEST.md", "AGENTS.md", "openspec"):
                        continue
                    s = os.path.join(src, item)
                    d = os.path.join(work, item)
                    if os.path.isdir(s):
                        for root, _, fs in os.walk(s):
                            rel_root = os.path.relpath(root, s)
                            for fn in fs:
                                src_f = os.path.join(root, fn)
                                dst_f = os.path.join(d, rel_root, fn) if rel_root != "." \
                                    else os.path.join(d, fn)
                                os.makedirs(os.path.dirname(dst_f), exist_ok=True)
                                rel = os.path.relpath(dst_f, work)
                                _sh.copy(src_f, dst_f)
                                if rel in before:
                                    changed += 1
                                else:
                                    added += 1
                    else:
                        _sh.copy(s, d)
                        rel = os.path.relpath(d, work)
                        changed += 1 if rel in before else 0
                        added += 0 if rel in before else 1
                self._log_activity(task_id, "product_sync", agent="it-lead",
                                   detail=f"файлов: новых {added}, изменено {changed} "
                                          f"(удаляются только те, что явно удалены в диффе)")
                run = lambda *a: _sp.run(list(a), cwd=work, capture_output=True,
                                         text=True, timeout=300)
                # fold the spec delta into the SAME branch: living specs and code
                # merge together, or not at all
                try:
                    self._archive_spec_change(task_id, md, work=work, push=False)
                except Exception as e:
                    print(f"⚠️ spec archive into PR failed: {e}", flush=True)
                branch = f"task/{task_id}"
                # Commit the task's tree on top of the cloned base FIRST, so the
                # PR diff and the stale-base detector both have concrete refs to
                # compare (the old code rebased a dirty tree, which git always
                # refused - so the guard never actually ran).
                run("git", "checkout", "-q", "-B", branch)
                run("git", "add", "-A")
                cm = run("git", "-c", "user.name=it-lead", "-c",
                         "user.email=it-lead@local", "commit", "-m",
                         f"{pname}: task {task_id}")
                if "nothing to commit" in (cm.stdout + cm.stderr):
                    self._log_activity(task_id, "product_sync", agent="it-lead",
                                       detail="no changes")
                    return

                # --- stale-base detector (the #33 postmortem) -----------------
                # The workspace was seeded from a product main commit; if main
                # moved since, the PR can silently revert newer merged work even
                # though GitHub calls it mergeable:clean. Compare the seed base
                # with the current mirror HEAD and intersect the file sets.
                from . import stale_base as _sb
                _rl = lambda args: _sp.run(args, capture_output=True,
                                           text=True, timeout=300)
                ws_dir = Path(tempfile.gettempdir()) / "oc-builds" / task_id
                base_sha = _sb.seed_base_sha(ws_dir) or \
                    _sb.merge_base(_rl, work, "HEAD", "origin/main")
                run("git", "fetch", "-q", "origin")
                head_sha = _sb.remote_head_sha(_rl, mirror or work_repo) or \
                    _sb.rev_parse(_rl, work, "origin/main")
                pr_files = _sb.changed_files(_rl, work, "HEAD~1", "HEAD")
                verdict = _sb.detect(_rl, work, base_sha, head_sha, pr_files)

                pr_extra = ""
                if verdict["status"] == "no_overlap":
                    pr_extra = ("\n\nℹ️ **main ушёл вперёд**: с базы задачи в main "
                                f"вошло {verdict['behind']} коммит(ов), пересечений "
                                "по файлам с этим PR нет — PR актуален.\n")
                    self._log_activity(
                        task_id, "pr_main_moved", agent="it-lead",
                        detail=f"main ушёл на {verdict['behind']} коммитов, "
                               "пересечений с файлами PR нет")
                elif verdict["status"] == "stale_base":
                    handled = self._treat_stale_base(
                        task_id, metadata, work, run, mirror, work_repo,
                        branch, pname, head_sha, verdict)
                    if handled:
                        # reseed triggered / needs_revision set / binary blocked:
                        # the PR is NOT opened in its current form.
                        return True
                    # clean rebase: fall through to push + open with a note.
                    pr_extra = ("\n\n✅ **rebased на "
                                f"{head_sha[:8]}**: база задачи устарела, ветку "
                                "перебазировали на актуальный main; гейты "
                                "перепроверены на ребейзнутом дереве.\n")

                # unconditional sync with main before push (operator fix
                # 2026-12-11): the coder commits the whole seeded tree, so any
                # file main moved ahead of shows up in the PR as a silent
                # revert - the detector above only catches file intersections.
                # A clean merge makes the PR diff exactly the task's own work;
                # a conflict is parked honestly instead of merged by hand.
                mrg = run("git", "merge", "-q", "origin/main", "-m",
                          f"merge main before PR ({task_id})")
                if mrg.returncode != 0:
                    run("git", "merge", "--abort")
                    self._update_task_status(
                        task_id, "needs_revision",
                        "main разошёлся с файлами задачи — слияние с конфликтом; "
                        "нужен пересев задачи на актуальную базу", force=True)
                    self._log_activity(task_id, "pr_merge_conflict", agent="it-lead",
                                       detail="git merge origin/main: конфликт — "
                                              "PR не открыт")
                    return

                push_url = _prod.auth_push_url(work_repo) or work_repo
                p = run("git", "push", "--force", push_url,
                        f"HEAD:refs/heads/{branch}")
                if p.returncode != 0:
                    return self._sync_stop(task_id, f"push failed: "
                                             f"{_prod.redact(p.stderr)[:140]}")
                st = run("git", "diff", "--shortstat", "origin/main", "HEAD")
                m = re.search(r"(\d+) insertions?.*?(\d+) deletions?",
                              (st.stdout or ""))
                if m and int(m.group(2)) > 500 and int(m.group(2)) > 2 * int(m.group(1)):
                    # the signature of a stale base: the coder's copy of a file
                    # predates current main, so "changing" it reverts real work
                    pr_extra += ("\n\n⚠️ **Похоже на устаревшую базу**: удалено "
                                 f"{m.group(2)} строк против добавленных {m.group(1)}. "
                                 "Сравни содержимое с текущим main перед мержем.\n")
                    self._log_activity(
                        task_id, "pr_suspicious", agent="it-lead",
                        detail=f"дифф удаляет {m.group(2)} строк, добавляет "
                               f"{m.group(1)} - проверь актуальность базы")
                pr = _prod.open_pr(self.task_storage.connection, int(pid), branch,
                                   f"{pname}: task {task_id}",
                                   self._pr_body(task_id, pname) + pr_extra)
                if pr.get("success"):
                    self._log_activity(task_id, "pr_opened", agent="it-lead",
                                       detail=f"PR #{pr.get('number')} → "
                                              f"{pr.get('repo')}: {pr.get('pr_url')}")
                    self._merge_metadata(task_id, {"pr_url": pr.get("pr_url"),
                                                   "pr_number": pr.get("number")})
                    self._traceability_check(run, task_id, metadata, branch)
                else:
                    # the branch exists; say so loudly instead of pretending
                    err = str(pr.get("error") or "")
                    if "already exists" in err.lower():
                        # rework over an open PR: the force-push above already
                        # updated the branch, and an open PR shows new commits
                        # automatically - this is success, not a failure.
                        self._log_activity(
                            task_id, "product_sync", agent="it-lead",
                            detail=f"ветка {branch} обновлена; PR уже открыт — "
                                   "коммиты переделки в нём")
                        # P11: commits update automatically, the BODY does
                        # not — refresh it so gates/traceability of the NEW
                        # state are what the human reads. Failure is loud.
                        try:
                            _md0, _md1 = self._md_of(task_id)
                            _num = _md1.get("pr_number")
                            if _num:
                                up = _prod.update_pr(
                                    self.task_storage.connection, int(pid),
                                    _num, self._pr_body(task_id, pname))
                                if not up.get("success"):
                                    self._log_activity(
                                        task_id, "pr_body_update_failed",
                                        agent="it-lead",
                                        detail=str(up.get("error"))[:150])
                        except Exception as _upe:
                            self._log_activity(task_id, "pr_body_update_failed",
                                               agent="it-lead",
                                               detail=str(_upe)[:150])
                        self._traceability_check(run, task_id, metadata, branch)
                    else:
                        # P3: a branch without a PR is work nobody reviews —
                        # "done" here was three silent failures (v2-001 and
                        # two bp-daily tasks). One retry, then park honestly.
                        pr = _prod.open_pr(self.task_storage.connection, int(pid),
                                           branch, f"{pname}: task {task_id}",
                                           self._pr_body(task_id, pname) + pr_extra)
                        if pr.get("success"):
                            self._log_activity(
                                task_id, "pr_opened", agent="it-lead",
                                detail=f"PR #{pr.get('number')} (retry) → "
                                       f"{pr.get('repo')}")
                            self._traceability_check(run, task_id, metadata,
                                                     branch)
                        else:
                            self._log_activity(
                                task_id, "pr_failed", agent="it-lead",
                                detail=f"ветка {branch} в {pname}, PR не открыт: "
                                       f"{str(pr.get('error'))[:140]}")
                            self._update_task_status(
                                task_id, "needs_revision",
                                f"PR не создан: {str(pr.get('error'))[:140]}")
                            return True  # stop: do not finalize to done
            finally:
                _sh.rmtree(tmp, ignore_errors=True)
        except Exception as e:
            try:
                self._log_activity(task_id, "product_sync", agent="it-lead",
                                   detail=f"skipped ({str(e)[:100]})")
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:5116: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")

    def _reseed_count(self, task_id, metadata):
        """How many automatic re-seeds this task already had (max 1 allowed)."""
        try:
            _, md = self._md_of(task_id)
            return int((md or {}).get("auto_reseed_count") or 0)
        except Exception:
            try:
                return int((metadata or {}).get("auto_reseed_count") or 0)
            except Exception:
                return 0

    def _recheck_qa_after_rebase(self, task_id, metadata):
        """A clean rebase changed the tree QA signed off: drop the stale
        contract and re-run the QA gate on the rebased artifact. Fails open
        (returns True) when QA is unreachable, so a missing QA server never
        blocks an otherwise-correct rebased PR."""
        try:
            self._invalidate_qa_contract(task_id)
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_assignment.py:5137: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        try:
            _, md = self._md_of(task_id)
        except Exception:
            md = metadata or {}
        git_url = (md or {}).get("git_url") or (metadata or {}).get("git_url") or ""
        try:
            ok, info = self._run_qa_gate(task_id, git_url, task_id)
            self._log_activity(task_id, "qa_gate_rebase", agent="qa-engineer",
                               detail=("PASS" if ok else f"FAIL: {str(info)[:160]}"))
            return bool(ok)
        except Exception as e:
            self._log_activity(task_id, "qa_gate_rebase", agent="qa-engineer",
                               detail=f"skipped: {str(e)[:120]}")
            return True

    def _auto_reseed(self, task_id, metadata, mirror, conflict_files, head_sha):
        """Stage (b): reuse the manual-restart reseed (build_stale_base) — wipe
        the stale workspace and rebuild from the current product main. Once per
        task; the guard is the auto_reseed_count metadata flag."""
        import shutil as _sh
        self._merge_metadata(task_id, {"auto_reseed_count":
                                       self._reseed_count(task_id, metadata) + 1})
        ws = Path(tempfile.gettempdir()) / "oc-builds" / task_id
        _sh.rmtree(ws, ignore_errors=True)
        self._log_activity(
            task_id, "workspace_reseeded", agent="it-lead",
            detail=f"авто-пересев с актуальной базы {head_sha[:8]}: rebase "
                   f"конфликтует по файлам {', '.join(conflict_files)}")
        try:
            ep = self.routing_engine.get_agent_endpoint(
                "implementation-engineer").replace("0.0.0.0", "127.0.0.1")
        except Exception:
            ep = None
        if not ep:
            self._update_task_status(task_id, "needs_revision",
                                     "auto-reseed: implementation-engineer unavailable")
            return
        try:
            desc = (self.task_storage.get_task(task_id) or {}).get("description", "")
        except Exception:
            desc = ""
        git2, why2, err2 = self._build_via_opencode(
            task_id,
            "REWORK after an automatic re-seed: the task's base went stale and "
            "the branch could not be rebased onto current main (conflicting "
            "files: " + ", ".join(conflict_files) + "). The workspace was rebuilt "
            "from the current product main. Finish the original request against "
            "this tree.",
            [], ep, metadata, base_tree=(mirror or ""))
        if git2:
            self._merge_metadata(task_id, {"git_url": git2})
            self._execute_multifile_plan(task_id, desc, [], metadata=metadata,
                                         prebuilt_git_url=git2)
        else:
            self._update_task_status(
                task_id, "failed",
                f"auto-reseed build failed: {str(err2 or why2)[:300]}")

    def _treat_stale_base(self, task_id, metadata, work, run, mirror, work_repo,
                          branch, pname, head_sha, verdict):
        """Treatment for a detected stale base. Returns True when it took over
        the task's terminal state (caller must NOT open the PR / mark done);
        False when the rebase was clean and the caller should push + open the
        PR with a 'rebased' note.

        (a) rebase the branch onto the current main in the scratch clone;
        (b) on conflict: binary tasks are blocked (the deliverable is a built
        file, reseeding would throw it away) — operator decides; web tasks get
        exactly one automatic re-seed, and a repeat detection becomes an
        honest needs_revision with the conflicting file list."""
        files = verdict.get("overlap") or []
        # P4b: baseline B (GitHub main file list at rebase time) is a
        # PRECONDITION of the rebase — the post-rebase security rescan scopes
        # against it so rebase-brought files are inherited debt, not the
        # task's fault. Cannot read main's tree => do not rebase (a rescan
        # without B would block main's own code — the C4 trap inverted).
        lt = run("git", "ls-tree", "-r", "--name-only", head_sha)
        if lt.returncode != 0:
            self._log_activity(
                task_id, "baseline_write_failed", agent="it-lead",
                detail=f"baseline B: ls-tree {head_sha[:8]} не читается: "
                       f"{(lt.stderr or '')[:120] if isinstance(lt.stderr, str) else ''}")
            self._update_task_status(
                task_id, "needs_revision",
                "stale base: дерево main не читается — rebase отложен "
                "(baseline B — предусловие)")
            return True
        main_files = lt.stdout.splitlines()
        rb = run("git", "-c", "user.name=it-lead", "-c", "user.email=it-lead@local",
                 "rebase", head_sha)
        if rb.returncode == 0:
            self._log_activity(
                task_id, "pr_rebased", agent="it-lead",
                detail=f"ветка перебазирована на {head_sha[:8]}; пересечение "
                       f"по файлам: {', '.join(files[:10])}")
            if self._recheck_qa_after_rebase(task_id, metadata) is False:
                self._update_task_status(
                    task_id, "needs_revision",
                    "rebase чистый, но QA-контракт на ребейзнутом дереве не "
                    f"прошёл; конфликтующие файлы: {', '.join(files)}")
                return True
            # P4: the rebase changed the tree AFTER the security gate —
            # rescan, scoped by baseline B: findings in main's files are
            # pre-existing debt (reported), only the task's own new high
            # findings block.
            gu = self._md_value(metadata, "git_url")
            man = [f.get("path") if isinstance(f, dict) else f
                   for f in (self._md_value(metadata, "file_manifest") or [])]
            # P4c step 2: baseline A′ = scan of main's own tree (worktree of
            # head_sha on this host). If A′ cannot be obtained the gate falls
            # back to the file-level baseline B (strict, honest event).
            _a_prime = None
            _wt = os.path.join(tempfile.gettempdir(), f"secbase-{task_id}")
            try:
                run("git", "worktree", "add", "--detach", _wt, head_sha)
                try:
                    _svcs = self.mcp_registry_client.list_services(use_cache=False)
                    _sec = next((x for x in _svcs if isinstance(x, dict)
                                 and "security reviewer" in (x.get("name") or "").lower()
                                 and x.get("endpoint")), None)
                    if _sec:
                        import requests as _rq
                        _r = _rq.post(_sec["endpoint"].replace("0.0.0.0", "127.0.0.1"),
                                      json={"jsonrpc": "2.0", "id": "p4c",
                                            "method": "tools/call",
                                            "params": {"name": "scan_local",
                                                       "arguments": {"path": _wt}}},
                                      timeout=120)
                        _a_prime = (_r.json().get("result") or {}).get("findings")
                finally:
                    run("git", "worktree", "remove", "--force", _wt)
            except Exception as _p4e:
                self._log_activity(
                    task_id, "baseline_findings_unavailable", agent="it-lead",
                    detail=f"P4c: A′ не получена ({str(_p4e)[:100]}) — "
                           "блокировка по файлам (B)")
            sec_ok, sec_info = self._security_gate(task_id, gu,
                                                  manifest=man, base=main_files,
                                                  baseline_findings=_a_prime)
            self._log_activity(
                task_id, "security_gate_rebase", agent="security-reviewer",
                detail="PASS" if sec_ok else f"FAIL: {json.dumps(sec_info)[:200]}")
            if not sec_ok:
                self._update_task_status(
                    task_id, "needs_revision",
                    "rebase чистый, но security-рескан на ребейзнутом дереве "
                    f"нашёл блокирующие high: {json.dumps(sec_info)[:200]}")
                return True
            return False
        run("git", "rebase", "--abort")
        binary = (self._md_value(metadata, "artifact_kind") or "") == "binary"
        if binary:
            self._log_activity(
                task_id, "pr_stale_base", agent="it-lead",
                detail=f"rebase на {head_sha[:8]} конфликтует; бинарную задачу "
                       "нельзя пересевать (доставляемый файл). Файлы пересечения "
                       f"main и PR: {', '.join(files)} — PR не открыт, решает "
                       "оператор")
            return True
        if self._reseed_count(task_id, metadata) >= 1:
            self._update_task_status(
                task_id, "needs_revision",
                f"stale base: main ушёл на {head_sha[:8]}, rebase конфликтует "
                f"уже после авто-пересева. Конфликтующие файлы: {', '.join(files)}")
            self._log_activity(
                task_id, "pr_stale_base", agent="it-lead",
                detail=f"повторный stale-base после авто-пересева; файлы: "
                       f"{', '.join(files)}")
            return True
        self._auto_reseed(task_id, metadata, mirror, files, head_sha)
        return True

    def _finalize_selffix(self, task_id) -> bool:
        """M6: if this rework was a self-fix over a snapshot, compute the
        review diff and park the task in 'review' for the human instead of
        closing it as done."""
        try:
            with self.task_storage.connection.cursor() as cur:
                cur.execute("SELECT metadata->>'selffix_area' FROM task_registry "
                            "WHERE task_id=%s", (task_id,))
                row = cur.fetchone()
            self.task_storage.connection.commit()
            area = row and row[0]
        except Exception:
            area = None
        if not area:
            return False
        try:
            from . import self_fix
            res = self_fix.finalize(self.task_storage.connection, task_id)
        except Exception as e:
            self._log_activity(task_id, "selffix_error", agent="it-lead",
                               detail=str(e)[:200])
            res = None
        if res == "review":
            # P9: the fixer just worked — clear any earlier unavailable banner.
            try:
                from . import platform_health as _ph
                _ph.set_state(self.task_storage.connection,
                              "selffix_unavailable", None)
            except Exception as _suc:
                print(f"⚠️ selffix_unavailable clear: {_suc}")
            self._update_task_status(
                task_id, "review", "self-fix diff ready for human review (bell)")
            self._log_activity(task_id, "selffix_review", agent="it-lead",
                               detail=f"area={area}, awaiting approval")
        elif res == "failed":
            self._update_task_status(task_id, "needs_revision",
                                     "self-fix produced no diff")
            self._log_activity(task_id, "selffix_no_diff", agent="it-lead",
                               detail=f"area={area}")
        return res is not None

    def _capture_screenshot(self, task_id, url, stage="deploy"):
        """V1 visual evidence: headless screenshot of a live URL. PNGs live
        outside git (/var/www/shots, served by web-ui at /shots/)."""
        import subprocess
        binp = os.environ.get("HEADLESS_SHELL",
                              "/root/.cache/ms-playwright/chromium_headless_shell-1255"
                              "/chrome-headless-shell-linux64/chrome-headless-shell")
        if not os.path.exists(binp):
            self._log_activity(task_id, "screenshot", agent="it-lead",
                               detail="skipped (headless shell not found)")
            return None
        try:
            d = f"{os.environ.get('SHOTS_DIR', '/var/www/shots')}/{task_id}"
            os.makedirs(d, exist_ok=True)
            out = os.path.join(d, f"{stage}.png")
            subprocess.run([binp, "--headless", "--no-sandbox", "--disable-gpu",
                            f"--screenshot={out}", "--window-size=1280,900",
                            "--virtual-time-budget=5000", url],
                           capture_output=True, timeout=90)
            if os.path.exists(out) and os.path.getsize(out) > 1000:
                return f"/shots/{task_id}/{stage}.png"
        except Exception as e:
            print(f"⚠️ screenshot failed: {e}")
        self._log_activity(task_id, "screenshot", agent="it-lead", detail="failed")
        return None

    def _visual_gate(self, task_id, task_description):
        """V2 advisory visual QA over the deploy screenshot. Never blocks:
        the rubric verdict lands in metadata.visual_review + activity feed.
        Promotion to a blocking gate is a separate, measured decision."""
        try:
            services = self.mcp_registry_client.list_services(use_cache=False)
        except Exception:
            return
        ep = next((s["endpoint"].replace("0.0.0.0", "127.0.0.1")
                   for s in services if isinstance(s, dict)
                   and "qa engineer" in (s.get("name") or "").lower()
                   and s.get("endpoint")), None)
        if not ep:
            self._log_activity(task_id, "visual_gate", agent="qa-engineer",
                               detail="skipped (qa not registered)")
            return
        try:
            _, _tmd = self._md_of(task_id)
            va = self._md_value(_tmd, "visual_assets")
            note = {"generate": "\n[Requestor decision] AI-generated UI imagery is allowed; "
                                "README '## Visual assets' must list it.",
                    "forbid": "\n[Requestor decision] Generated artwork is forbidden; CSS/SVG "
                              "graphics are expected and their absence is NOT a defect."
                    }.get(va, "")
            try:
                _sc = ((_tmd.get("spec_change") or {}).get("ui_design.md")) or ""
                if _sc and _tmd.get("ui_design_approved"):
                    note += ("\n[Approved UI design - verify the screenshot against it]\n"
                             + str(_sc)[:2500])
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:5371: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            r = requests.post(ep, json={
                "jsonrpc": "2.0", "id": f"vis-{task_id}", "method": "tools/call",
                "params": {"name": "visual_review", "arguments": {
                    "task_id": task_id,
                    "image_path": f"{os.environ.get('SHOTS_DIR', '/var/www/shots')}/{task_id}/deploy.png",
                    "task_description": ((task_description or "")[:4000] + note)}}},
                timeout=300)
            out = r.json().get("result", {})
            if isinstance(out, dict) and isinstance(out.get("result"), dict):
                out = out["result"]
            if not isinstance(out, dict):
                out = {}
            verdict = str(out.get("verdict", "skipped")).lower()
            # with an approved design/mockup in play the visual check is no
            # longer a courtesy: the requestor agreed to a specific look, so
            # a FAIL means the artifact is not what was agreed
            blocking = bool(_tmd.get("ui_design_approved"))
            detail = f"{verdict.upper()} ({'blocking' if blocking else 'advisory'})"
            if verdict == "fail":
                detail += ": " + "; ".join(str(x) for x in (out.get("issues") or []))[:200]
            self._merge_metadata(task_id, {"visual_review": out})
            self._log_activity(task_id, "visual_gate", agent="qa-engineer", detail=detail)
            return not (blocking and verdict == "fail")
        except Exception as e:
            self._log_activity(task_id, "visual_gate", agent="qa-engineer",
                               detail=f"error (advisory): {str(e)[:120]}")
            return True

    def _poll_async_task_result(self, agent_endpoint: str, task_id: str, max_retries: int = 7200) -> Optional[Dict[str, Any]]:
        """
        Poll the agent's tasks/result endpoint to get async task result.

        Args:
            agent_endpoint: Agent's MCP endpoint
            task_id: Async task ID from the agent's response
            max_retries: Maximum number of poll attempts (default: 7200 = 4 hours at 2s intervals)

        Returns:
            Result dict with git_url or None if polling failed
        """
        import time

        for attempt in range(max_retries):
            try:
                response = requests.post(
                    agent_endpoint,
                    json={
                        "jsonrpc": "2.0",
                        "id": f"poll-{task_id}",
                        "method": "tools/call",
                        "params": {
                            "name": "tasks/result",
                            "arguments": {"taskId": task_id}
                        }
                    },
                    timeout=30
                )

                if response.status_code == 200:
                    result = response.json()
                    # Log full response for debugging
                    if attempt < 3:
                        print(f"📡 Poll attempt {attempt + 1}: response={result}", flush=True)
                    if "result" in result and isinstance(result["result"], dict):
                        result_data = result["result"]
                        # Check if result contains git_url (from git_push_llm_response)
                        if result_data.get("git_url"):
                            print(f"✅ Async task result retrieved: {result_data['git_url']}")
                            return result_data
                        # Check for error
                        if result_data.get("error"):
                            error_msg = result_data.get("error", "")
                            low = error_msg.lower()
                            if "failed" in low:
                                print(f"❌ Async task failed at agent: {error_msg}")
                                return None
                            # Only return None if it's a real error, not "working" or "submitted" status
                            if "not completed" in low or "working" in low or "submitted" in low:
                                print(f"⏳ Task still processing ({error_msg}), continuing to poll...")
                            else:
                                print(f"❌ Async task error: {error_msg}")
                                return None
                        # Task still working, continue polling
                        task_status = result_data.get("status", "unknown")
                        if task_status == "failed":
                            print(f"❌ Async task {task_id} failed at agent")
                            return None
                        if task_status in ("working", "submitted") and attempt < max_retries - 1:
                            wait_time = min(2 + (attempt * 0.5), 10)  # Exponential backoff, max 10s
                            print(f"⏳ Task status: {task_status}, waiting {wait_time}s before retry {attempt + 1}/{max_retries}...")
                            time.sleep(wait_time)
                    else:
                        # Response doesn't have expected structure
                        print(f"⚠️ Poll attempt {attempt + 1}: unexpected response structure: {result}", flush=True)
                else:
                    # Non-200 response
                    print(f"⚠️ Poll attempt {attempt + 1}: status_code={response.status_code}, body={response.text[:200]}", flush=True)
            except Exception as e:
                print(f"⚠️ Poll attempt {attempt + 1} failed: {e}")

            # Wait before next poll
            if attempt < max_retries - 1:
                time.sleep(2)

        print(f"⚠️ Failed to retrieve async task result after {max_retries} attempts")
        return None

    def assign_and_forward_task(self, task_id: str, task_description: str,
                                      assignee: Optional[str] = None,
                                      priority: str = "medium",
                                      deadline: Optional[str] = None,
                                      metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Assign a task and forward it to the appropriate agent

        Args:
            task_id: Unique task identifier
            task_description: Task description
            assignee: Explicit assignee (optional)
            priority: Task priority
            deadline: Task deadline
            metadata: Additional metadata

        Returns:
            Assignment result with status and details
        """
        print(f"🔥🔥🔥 assign_and_forward_task CALLED for {task_id} 🔥🔥🔥")
        print(f"   metadata received: {metadata}")

        # Registry hygiene (operator rule): test-* smoke children are allowed,
        # but they run on the dedicated child mini-slot (_CHILD_SEM in
        # _task_slot), never on the main queue - a parent blocked waiting for
        # its smoke child must not deadlock against the slot it holds.
        if str(task_id or "").lower().startswith("test-"):
            print(f"🧪 test-* child task {task_id}: will run on the child mini-slot")

        # Secondary guard (defense in depth): by this point a legitimate fresh
        # assignment has stored itself as 'submitted'; active states still mean
        # a concurrent pipeline owns this task. 'queued' counts too: the task
        # already holds its place in the slot queue, a second pipeline thread
        # for it would build the same task twice.
        try:
            existing = self.task_storage.get_task(task_id) if self.task_storage else None
            if existing and existing.get("status") in ("in_progress", "review",
                                                       "rework_in_progress",
                                                       "awaiting_input", "queued"):
                msg = (f"task {task_id} already has an active pipeline "
                       f"(status={existing.get('status')}); refusing concurrent run")
                print(f"⛔ {msg}")
                return {"task_id": task_id, "status": "rejected", "message": msg,
                        "assigned_to": None, "forwarded_to_agent": False,
                        "agent_response": None, "requires_llm_planning": False,
                        "llm_plan": None}
        except Exception as e:
            print(f"⚠️ concurrency guard check failed: {e}")
            self._log_activity(task_id, "concurrency_guard_error", agent="it-lead",
                               detail=f"защита от параллельных прогонов не сработала: {str(e)[:100]}")

        result = {
            "task_id": task_id,
            "status": "unknown",
            "message": "",
            "assigned_to": None,
            "forwarded_to_agent": False,
            "agent_response": None,
            "requires_llm_planning": False,
            "llm_plan": None
        }

        # artifact_kind (deterministic, no LLM) decides the gate set downstream:
        # web-service keeps the web gates, binary publishes the built file.
        # The decision is persisted to metadata and visible in activity, so it
        # never stays an implicit side-effect of the planner's mood.
        try:
            _kind, _subtype, _source = self._resolve_artifact_kind(task_description, metadata)
            if metadata is None:
                metadata = {}
            metadata["artifact_kind"] = _kind
            metadata["artifact_subtype"] = _subtype or ""
            metadata["artifact_kind_source"] = _source
            self._merge_metadata(task_id, {"artifact_kind": _kind,
                                           "artifact_subtype": _subtype or "",
                                           "artifact_kind_source": _source})
            self._log_activity(task_id, "artifact_kind_resolved", agent="it-lead",
                               detail=json.dumps({"kind": _kind,
                                                  "subtype": _subtype or "",
                                                  "source": _source},
                                                 ensure_ascii=False))
        except Exception as e:
            print(f"⚠️ artifact_kind resolution failed for {task_id}: {e}")

        # Step 1: Determine which agent should handle the task
        effective_assignee = assignee
        if assignee and assignee.lower() in ('it-lead', 'it lead', 'itlead'):
            print(f"DEBUG: Task assigned to IT Lead - using routing rules to determine specialized agent")
            effective_assignee = None

        # Step 1: Evaluate task against routing rules
        routing_context = {
            "code_diff": metadata.get("code_diff") if metadata else None,
            "document": metadata.get("document") if metadata else None,
        }

        routing_decision = self.routing_engine.evaluate_task(
            task_description, effective_assignee, routing_context
        )
        print(f"DEBUG: routing_decision: assign_to={routing_decision.assign_to}, tool={routing_decision.tool}, confidence={routing_decision.confidence}, requires_llm_planning={routing_decision.requires_llm_planning}")

        # Set primary_agent based on routing decision
        primary_agent = routing_decision.assign_to
        print(f"DEBUG: effective_assignee={effective_assignee}, primary_agent={primary_agent}")

        # P10 step A (design v8): pre-planning ambiguity analysis by the
        # requirements-engineer service (selection, skipped-reasons and the
        # shared clarify pool live in utils/requirements_step.py). Blocking
        # findings pause the pipeline through the SAME clarify mechanism as
        # the planner gate below.
        try:
            from . import requirements_step as _rs
            _rk = "gated" if routing_decision.requires_llm_planning else "simple"
            _rsr = _rs.run_step_a(self, task_id, route_kind=_rk)
            if self._pending_clarifications(task_id):
                self._merge_metadata(task_id, {"clarification_context": {
                    "task_description": task_description, "assignee": assignee,
                    "priority": priority, "metadata": metadata}})
                self._update_task_status(
                    task_id, "awaiting_input",
                    "шаг A: вопросы аналитика требований"
                    + (" (too_many_blockers — распутать)"
                       if _rsr.get("skipped") == "too_many_blockers" else ""))
                threading.Thread(target=self._await_clarifications,
                                 args=(task_id,), daemon=True).start()
                result["status"] = "awaiting_input"
                result["message"] = "Pipeline paused: questions from step A"
                return result
        except Exception as _rse:
            print(f"⚠️ requirements step A {task_id}: {_rse}")

        # Step 2: LLM planning is MANDATORY. Rule matches are advisory hints
        # only (logged + passed to the planner); they never select a tool.
        # The old rule->vibe_code_async short-circuit produced single-file
        # junk for complex web deliverables (task-1794818260746 postmortem).
        if True:
            print(f"🔍 LLM planning for task {task_id} "
                  f"(rule hint: {routing_decision.matched_rule_id}, "
                  f"reason: {routing_decision.llm_reason})")

            # bp-diary-web case: the planner asked "укажите путь к артефакту" and
            # "приложите картинку" although the task carried product_id (mirror
            # with the code) and an attachment. Feed it those facts up front.
            planner_context = ""
            try:
                _pp = (metadata or {}).get("sample_passport") or \
                    self._md_of(task_id)[1].get("sample_passport") or ""
                planner_context = self._planner_context_block(
                    product=self._product_card(metadata),
                    attachments=self._attachment_names(task_id),
                    sample_passport=_pp)
                # planner-repo-context (design v4): PRODUCT TREE goes ONLY into
                # the planner prompt — the coder prompt is built elsewhere and
                # never receives this section (isolation checked by test).
                planner_context += self._product_tree_block(task_id, metadata)
            except Exception as e:
                print(f"⚠️ planner context block failed for {task_id}: {e}", flush=True)
            try:
                # planning is LLM work too: on a batch-1 GPU it must queue
                # behind the running build's slot instead of piling onto the
                # same single LLM slot (operator note 2026-12-11)
                with self._task_slot(task_id):
                    llm_plan = self.llm_planner.plan_task_assignment(
                    task_description,
                    {
                        "llm_reason": routing_decision.llm_reason or "MANDATORY_PLANNING",
                        "failure_reasons": routing_decision.metadata.get("failure_reasons", []),
                        "matched_rule": routing_decision.metadata.get("matched_rule"),
                        "confidence": routing_decision.confidence,
                        "matched_rules": routing_decision.metadata.get("matched_rules", []),
                        "conflicting_assignees": routing_decision.metadata.get("conflicting_assignees", [])
                    },
                    extra_context=planner_context
                )
                    if isinstance(llm_plan, dict) and llm_plan.get("planner_fallback"):
                        # P11: planner degraded to keyword fallback — visible, not silent
                        self._log_activity(task_id, "planner_degraded", agent="it-lead",
                                           detail="LLM планировщик недоступен, применён keyword-fallback")
                        try:
                            from . import platform_health as _ph
                            _ph.set_state(self.task_storage.connection, "planner_degraded",
                                          {"ts": __import__("time").time(), "task_id": task_id})
                        except Exception as _sil_e:  # P11: silent swallow made visible
                            print(f"⚠️ except-pass task_assignment.py:5658: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
                print(f"✅ LLM planner returned, llm_plan type: {type(llm_plan)}")
            except Exception as e:
                print(f"❌ LLM planner ERROR: {e}")
                self._log_activity(task_id, "planner_failed", agent="it-lead",
                                   detail=f"правила вместо LLM-плана: {str(e)[:150]}")
                import traceback
                traceback.print_exc()
                # Fallback plan - check deployment flag FIRST
                llm_plan = {"primary_agent": "implementation-engineer",
                            "workflow_sequence": ["requirements-engineer", "implementation-engineer"],
                            "tools": {"implementation-engineer": "build_project"}}

                # Check if deployment is required even in fallback
                deploy_flag = False
                if metadata and metadata.get("deploy_after_implementation", False):
                    deploy_flag = True
                elif metadata and metadata.get("original_arguments", {}).get("metadata", {}).get("deploy_after_implementation", False):
                    deploy_flag = True
                elif metadata and metadata.get("original_arguments", {}).get("original_arguments", {}).get("metadata", {}).get("deploy_after_implementation", False):
                    deploy_flag = True

                if deploy_flag:
                    llm_plan["workflow_sequence"].append("devops-engineer")
                    llm_plan["tools"]["devops-engineer"] = "deploy_web_application"
                    print(f"🚀 Fallback plan: Added devops-engineer for deployment workflow")

            result["requires_llm_planning"] = True
            result["llm_plan"] = llm_plan

            # Clarification gate (planner side): critical unknowns (endpoint,
            # model name, API key, test target...) pause the pipeline and ask
            # the requestor instead of building a stub around guessed config.
            need = llm_plan.get("need_info") if isinstance(llm_plan, dict) else None
            if isinstance(need, list) and need:
                added = self._create_clarifications(task_id, need, asked_by="planner")
                if added:  # dedup: all fields already known -> continue silently
                    self._merge_metadata(task_id, {"clarification_context": {
                        "task_description": task_description, "assignee": assignee,
                        "priority": priority, "metadata": metadata}})
                    self._update_task_status(
                        task_id, "awaiting_input",
                        "need details from the requestor: "
                        + ", ".join(a["field"] for a in added))
                    self._log_activity(task_id, "clarification_requested", agent="planner",
                                       detail="; ".join(a["question"][:80] for a in added))
                    threading.Thread(target=self._await_clarifications,
                                     args=(task_id,), daemon=True).start()
                    result["status"] = "awaiting_input"
                    result["message"] = (f"Pipeline paused: {len(added)} question(s) for the "
                                         f"requestor ({', '.join(a['field'] for a in added)})")
                    return result

            print(f"✅ LLM planning completed for task {task_id}")
            print(f"   LLM plan keys: {list(llm_plan.keys())}")
            try:
                print(f"   LLM plan content: {json.dumps(llm_plan, indent=2)}")
            except Exception as e:
                print(f"   LLM plan content (str): {str(llm_plan)[:500]}...")
                print(f"   JSON dump error: {e}")

            # Try to get primary_agent (with fallback to recommended_agent)
            primary_agent = llm_plan.get("primary_agent") or llm_plan.get("recommended_agent")
            print(f"   primary_agent from LLM: {primary_agent}")

            # Fan-out flow: multi-file deliverable -> one generate_file call per file
            # Honor workflow order: if the plan starts with an analysis step
            # (requirements-engineer), forward there first — the "coding belongs
            # to implementation-engineer" rule scopes to execution, not ordering.
            wf_seq = (llm_plan.get("workflow_sequence") or []) if isinstance(llm_plan, dict) else []
            if wf_seq and wf_seq[0] == "requirements-engineer" and primary_agent != "requirements-engineer":
                print(f"↪️ Honoring workflow order: starting with requirements-engineer (was {primary_agent})")
                primary_agent = "requirements-engineer"
                tool = llm_plan.get("tools", {}).get("requirements-engineer", "analyze_requirements")

            file_manifest = self._ensure_file_manifest(task_description, llm_plan)
            route, route_reason = self._route_policy(task_description, metadata, llm_plan)
            self._log_activity(task_id, "route", agent="it-lead",
                               detail=f"{route}: {route_reason}")
            print(f"🧭 route={route} ({route_reason})")
            if route == "gated" and not file_manifest:
                # deploy/client/service tasks need the gated flow even when the
                # planner classified them as single-file
                file_manifest = self._gated_manifest_synth()
                print("🧩 deployable/client task without planner manifest -> "
                      "synthesized minimal manifest (gated flow)")
            if not file_manifest and primary_agent == "implementation-engineer":
                # Unified build flow: single-file deliverables go through
                # build_project too - the legacy vibe_code_async path is retired.
                file_manifest = self._single_manifest_synth(llm_plan)
                print(f"🧩 single-file deliverable -> synthesized manifest "
                      f"[{file_manifest[0]['path']}] (build flow, simple)")
            if file_manifest:
                print(f"🧩 Multi-file deliverable: {len(file_manifest)} files planned -> fan-out")
                if self.task_storage:
                    self._update_task_status(task_id, "in_progress",
                                             f"Multi-file plan: {len(file_manifest)} files")
                self._pipe_thread(task_id, self._execute_multifile_plan,
                                  task_id, task_description, file_manifest,
                                  llm_plan, metadata, route)
                result["status"] = "in_progress"
                result["message"] = f"Multi-file plan: {len(file_manifest)} files generated in parallel"
                result["forwarded_to_agent"] = True
                return result

            # Extract detected language from LLM plan
            detected_language = llm_plan.get("language")
            if detected_language:
                print(f"   Detected language: {detected_language}")
                # Add to metadata for passing to implementation engineer
                if metadata is None:
                    metadata = {}
                metadata["language"] = detected_language

            # CHECK FOR DEPLOYMENT FLAG (legacy path for non-implementation
            # primary agents, e.g. requirements-engineer workflows)
            # Check in multiple locations - the flag can be deeply nested!
            print(f"🔍 DEBUG: About to check for deployment flag...")
            print(f"   metadata type: {type(metadata)}, metadata is None: {metadata is None}")
            print(f"   llm_plan type: {type(llm_plan)}, llm_plan is None: {llm_plan is None}")
            print(f"🔍 DEBUG: Checking for deployment flag in metadata...")
            print(f"   metadata keys: {list(metadata.keys()) if metadata else 'None'}")
            deploy_flag = False
            
            # Level 1: In original_arguments.original_arguments.metadata (Web UI sends it here)
            # This is the MOST COMMON case - check FIRST!
            # Structure: metadata -> original_arguments -> original_arguments -> metadata -> deploy_after_implementation
            if metadata and metadata.get("original_arguments"):
                orig_args = metadata.get("original_arguments", {})
                print(f"   original_arguments keys: {list(orig_args.keys())}")
                
                # Go one level deeper: original_arguments.original_arguments
                inner_args = orig_args.get("original_arguments", {})
                print(f"   inner original_arguments keys: {list(inner_args.keys()) if inner_args else 'None'}")
                
                # Check in inner original_arguments.metadata
                if inner_args.get("metadata", {}).get("deploy_after_implementation", False):
                    deploy_flag = True
                    print(f"   ✅ Found deploy_after_implementation in original_arguments.original_arguments.metadata")
                elif inner_args.get("deploy_after_implementation", False):
                    deploy_flag = True
                    print(f"   ✅ Found deploy_after_implementation in original_arguments.original_arguments directly")

                # Level 2.5: Check for THREE levels of nesting (Web UI double-wraps)
                # Structure: metadata -> original_arguments -> original_arguments -> original_arguments -> metadata -> deploy_after_implementation
                elif inner_args.get("original_arguments", {}).get("metadata", {}).get("deploy_after_implementation", False):
                    deploy_flag = True
                    print(f"   ✅ Found deploy_after_implementation in original_arguments.original_arguments.original_arguments.metadata")
                elif inner_args.get("original_arguments", {}).get("original_arguments", {}).get("metadata", {}).get("deploy_after_implementation", False):
                    deploy_flag = True
                    print(f"   ✅ Found deploy_after_implementation in original_arguments.original_arguments.original_arguments.original_arguments.metadata")

                # Level 2: In original_arguments.metadata (fallback - one level less nesting)
                elif orig_args.get("metadata", {}).get("deploy_after_implementation", False):
                    deploy_flag = True
                    print(f"   ✅ Found deploy_after_implementation in original_arguments.metadata")
                elif orig_args.get("deploy_after_implementation", False):
                    deploy_flag = True
                    print(f"   ✅ Found deploy_after_implementation in original_arguments directly")
            
            # Level 3: Direct in metadata (fallback - rare case)
            if not deploy_flag and metadata and metadata.get("deploy_after_implementation", False):
                deploy_flag = True
                print(f"   ✅ Found deploy_after_implementation in metadata directly")

            print(f"   deploy_flag = {deploy_flag}")
            print(f"🔍 DEBUG: Deployment flag check completed, deploy_flag={deploy_flag}")

            if deploy_flag:
                print(f"🚀 DEPLOYMENT FLAG DETECTED: deploy_after_implementation=True")
                workflow_sequence = llm_plan.get("workflow_sequence", [])
                # Use correct agent name: devops-engineer (not devops-release-engineer)
                if "devops-engineer" not in workflow_sequence and "devops-release-engineer" not in workflow_sequence:
                    workflow_sequence.append("devops-engineer")
                    llm_plan["workflow_sequence"] = workflow_sequence
                    # Ensure devops has the right tool
                    if "tools" not in llm_plan:
                        llm_plan["tools"] = {}
                    llm_plan["tools"]["devops-engineer"] = "deploy_web_application"
                    print(f"🔧 Added devops-engineer to workflow: {workflow_sequence}")
                else:
                    print(f"✅ DevOps already in workflow")

            # Get tool from LLM plan - try multiple formats
            # Format 1: Direct recommended_tool field
            # Format 2: tools dict keyed by agent name
            # NOTE: implementation-engineer never reaches this point - the
            # unified build flow returns via fan-out above. The legacy
            # vibe_code_async forcing blocks were removed with it.
            tool = llm_plan.get("recommended_tool") or \
                   llm_plan.get("tools", {}).get(primary_agent, "analyze_requirements")
            
            print(f"   tool: {tool}")
            priority = llm_plan.get("priority", priority) if llm_plan else priority
            print(f"   priority: {priority}")
        # (The legacy rule-based else-branch that routed straight to
        # vibe_code_async/deploy_web_application was removed: the planner is
        # now the single decision point, rules are hints only.)

        # Step 3: Store task in database with initial status
        if self.task_storage:
            status_history_entry = {
                "status": "received",
                "timestamp": time.time(),
                "reason": f"Task assigned via assign_task tool, routed to {primary_agent}"
            }

            # Build metadata - preserve original_arguments if it exists in input metadata
            task_metadata = {
                "tool_call": "assign_task",
                "routing_decision": {
                    "matched_rule_id": routing_decision.matched_rule_id,
                    "confidence": routing_decision.confidence,
                    "requires_llm_planning": routing_decision.requires_llm_planning
                },
                "llm_plan": llm_plan
            }
            # Preserve original_arguments from input metadata if present
            if metadata and metadata.get("original_arguments"):
                task_metadata["original_arguments"] = metadata["original_arguments"]
            elif metadata:
                # If metadata exists but no original_arguments, include all metadata
                task_metadata.update(metadata)

            self.task_storage.store_received_task(
                task_id=task_id,
                title=human_title(task_id, task_description),
                description=task_description,
                submitter="api_user",
                submitter_type="api",
                transport_channel="streamable-http",
                assigned_to=primary_agent if primary_agent else "unassigned",
                priority=priority,
                deadline=deadline if deadline else None,
                source_server="internal",
                metadata=task_metadata,
                status="received",
                status_reason=f"Task received, routing to {primary_agent}"
            )

            print(f"DEBUG: After Step 3 task storage, before Step 4 forwarding")

        # Step 4: Forward task to agent if agent is available
        print(f"DEBUG: Step 4 - Checking primary_agent: {primary_agent}")
        if primary_agent:
            print(f"DEBUG: Step 4 - Entering forwarding logic for {primary_agent}")
            # Get agent endpoint from the dynamic agent list (NOT hardcoded)
            # First, try to get the agent list from routing_engine's mcp_registry_client
            agent_endpoint = None
            
            if hasattr(self.routing_engine, 'mcp_registry_client') and self.routing_engine.mcp_registry_client:
                # Get the dynamic agent list
                agents_list = self.routing_engine.mcp_registry_client.discover_all_agents_with_tools(use_cache=True)
                
                # Find the agent by matching agent_id or name
                # Normalize primary_agent for comparison: "Requirements Engineer" -> "requirements-engineer"
                primary_agent_normalized = primary_agent.lower().replace(" ", "-").replace("_", "-")

                for agent in agents_list:
                    agent_id = agent.get("agent_id", agent.get("name", ""))
                    agent_name = agent.get("name", "")
                    endpoint = agent.get("endpoint")

                    # Normalize agent_id for comparison (in case it's not already normalized)
                    agent_id_normalized = agent_id.lower().replace(" ", "-").replace("_", "-") if agent_id else ""

                    # Match by normalized agent_id or by normalized name
                    if (agent_id and (agent_id_normalized == primary_agent_normalized or agent_id.lower() == primary_agent.lower())) or \
                       (agent_name and agent_name.lower().replace(" ", "-").replace("_", "-") == primary_agent_normalized):
                        agent_endpoint = endpoint
                        print(f"✅ Found endpoint for {primary_agent}: {agent_endpoint}")
                        break
            
            # Fallback to routing_engine.get_agent_endpoint() if dynamic lookup failed
            if not agent_endpoint:
                agent_endpoint = self.routing_engine.get_agent_endpoint(primary_agent)
                print(f"⚠️  Using fallback endpoint for {primary_agent}: {agent_endpoint}")
            
            print(f"DEBUG: agent_endpoint for {primary_agent}: {agent_endpoint}")

            # Initialize forward_result for later use
            forward_result = {"success": False, "error": "No agent endpoint available"}

            if agent_endpoint:
                # Forward task to agent (sync call)
                forward_result = self._forward_task_to_agent(
                    task_id, task_description, primary_agent, tool,
                    priority, deadline, metadata
                )

                if forward_result.get("success"):
                    result["forwarded_to_agent"] = True
                    result["agent_response"] = forward_result.get("response")
                    result["status"] = "forwarded"
                    result["message"] = f"Task assigned and forwarded to {primary_agent}"

                    # Update task status to in_progress
                    if self.task_storage:
                        status_value = "in_progress"
                        self._update_task_status(
                            task_id, status_value,
                            f"Task forwarded to {primary_agent} at {agent_endpoint}",
                            {"agent_endpoint": agent_endpoint, "tool_used": tool}
                        )
                        print(f"✅ Task {task_id} status updated to {status_value}")

                    # Handle async task polling in background thread
                    agent_response = forward_result.get("response", {})
                    result_data = agent_response.get("result", {})

                    async_task_id = None
                    if isinstance(result_data, dict):
                        async_task_id = result_data.get("taskId")
                        if async_task_id and result_data.get("status") == "submitted":
                            print(f"⏳ Async task submitted: {async_task_id}, starting background polling...")

                            def background_poller():
                                """Background thread to poll for async task result and handle workflow sequence"""
                                print(f"🔄 Background thread started for task {task_id}, polling for {async_task_id}...")
                                # Increased polling to 360 retries (12 minutes) to handle longer-running tasks
                                async_result = self._poll_async_task_result(agent_endpoint, async_task_id, max_retries=360)
                                
                                if async_result and async_result.get("git_url"):
                                    git_url = async_result["git_url"]
                                    print(f"✅ Background thread found Git URL for task {task_id}: {git_url}")
                                    qa_ok, qa_info = self._run_qa_gate(task_id, git_url, async_task_id)
                                    if not qa_ok:
                                        print(f"❌ QA gate failed for {task_id}: {str(qa_info)[:200]}")
                                        self._update_task_status(
                                            task_id, "needs_revision",
                                            f"QA gate failed: " + self._qa_fail_brief(qa_info, 600))
                                        return
                                    # Update task with Git URL
                                    self.task_storage.update_task_with_git_url(task_id, git_url)
                                    
                                    # Check if there's a workflow sequence and forward to next agent
                                    self._handle_workflow_sequence(task_id, task_description, primary_agent, llm_plan, git_url, prev_result=async_result)
                                    
                                elif async_result:
                                    print(f"⚠️ Background thread completed but no Git URL found for task {task_id}")
                                    # Still check workflow sequence even without git_url
                                    self._handle_workflow_sequence(task_id, task_description, primary_agent, llm_plan, None, prev_result=async_result)
                                else:
                                    print(f"❌ Background thread failed to get result for task {task_id}")
                                    self._update_task_status(
                                        task_id, "failed",
                                        "Agent task failed or polling timed out without result")

                            threading.Thread(target=background_poller, daemon=True).start()
                            print(f"✅ Background polling thread spawned for task {task_id}")
                        else:
                            # Sync task or error, handle inline
                            print(f"⚠️ Task {task_id} is not async or already completed, handling inline")
                            print(f"   forward_result keys: {list(forward_result.keys())}")
                            print(f"   forward_result.success: {forward_result.get('success')}")
                            print(f"   forward_result.error: {forward_result.get('error')}")
                            
                            # Extract result_data from response
                            agent_response = forward_result.get("response", {})
                            result_data = agent_response.get("result", {})
                            
                            # ✅ CRITICAL FIX: Check for workflow sequence even if agent returned error or unexpected response
                            workflow_sequence = llm_plan.get("workflow_sequence", []) if llm_plan else []
                            
                            if workflow_sequence and len(workflow_sequence) > 1:
                                print(f"🔄 Task {task_id} has workflow sequence: {workflow_sequence}")
                                print(f"   Checking if we should forward to next agent...")
                                
                                # Extract git_url from result_data if available
                                sync_git_url = None
                                if isinstance(result_data, dict):
                                    sync_git_url = result_data.get("git_url")
                                
                                # Check if agent returned success OR if we have a git_url
                                if forward_result.get("success") or sync_git_url:
                                    print(f"   ✅ Agent completed successfully, git_url={sync_git_url}")
                                    # Store result if we have one
                                    if result_data and self.task_storage:
                                        storage_ref = {
                                            "storage_type": "inline" if not sync_git_url else "git",
                                            "result": str(result_data)[:500] if result_data else "No result",
                                            "git_url": sync_git_url
                                        }
                                        # ✅ CRITICAL FIX: Don't update status to 'done' for workflow sequences!
                                        # Keep status as 'in_progress' until ALL agents in workflow complete
                                        self.task_storage.update_task_result_reference(
                                            task_id=task_id,
                                            storage_ref=storage_ref,
                                            metadata={
                                                "routing_decision": {
                                                    "matched_rule_id": routing_decision.matched_rule_id,
                                                    "confidence": routing_decision.confidence,
                                                    "requires_llm_planning": routing_decision.requires_llm_planning
                                                }
                                            },
                                            update_status=False  # Don't set to 'done' - workflow still in progress!
                                        )

                                    # ✅ Forward to next agent in workflow
                                    self._handle_workflow_sequence(task_id, task_description, primary_agent, llm_plan, sync_git_url, prev_result=result_data)
                                else:
                                    # Agent failed but we have workflow sequence - log and mark task for manual review
                                    error_msg = forward_result.get("error", "Unknown error")
                                    print(f"   ❌ Agent failed but workflow sequence exists: {error_msg}")
                                    print(f"   ⚠️  Task requires manual intervention")
                                    
                                    if self.task_storage:
                                        self.task_storage.update_task_status(
                                            task_id, "failed",
                                            f"Agent {primary_agent} failed in workflow: {error_msg}. Manual review required."
                                        )
                            else:
                                # No workflow sequence, handle as simple sync task
                                if result_data and self.task_storage:
                                    storage_ref = {
                                        "storage_type": "inline",
                                        "result": str(result_data)[:500] if result_data else "No result"
                                    }
                                    self.task_storage.update_task_result_reference(
                                        task_id=task_id,
                                        storage_ref=storage_ref,
                                        metadata={
                                            "routing_decision": {
                                                "matched_rule_id": routing_decision.matched_rule_id,
                                                "confidence": routing_decision.confidence,
                                                "requires_llm_planning": routing_decision.requires_llm_planning
                                            }
                                        }
                                    )
                                    print(f"✅ Sync task {task_id} result stored")
                                
                                # Mark as done
                                status_value = "done"
                                self._update_task_status(
                                    task_id, status_value,
                                    "Task completed (sync processing)",
                                    {"storage_type": "inline"}
                                )
                                print(f"✅ Sync task {task_id} marked as done")

                else:
                    result["status"] = "assigned"
                    result["assigned_to"] = primary_agent
                    result["message"] = f"Task assigned to {primary_agent} but forwarding failed: {forward_result.get('error')}"

                    if self.task_storage:
                        self._update_task_status(
                            task_id, "assigned",
                            f"Agent forwarding failed: {forward_result.get('error')}"
                        )
            else:
                result["status"] = "assigned"
                result["assigned_to"] = primary_agent
                result["message"] = f"Task assigned to {primary_agent} (agent not currently available for forwarding)"
                print(f"DEBUG: Task {task_id} not forwarded - forward_result.success={forward_result.get('success')}, forward_result.error={forward_result.get('error')}")

                if self.task_storage:
                    self._update_task_status(
                        task_id, "assigned",
                        f"Task assigned to {primary_agent} (agent offline)"
                    )
        else:
            result["status"] = "pending_routing"
            result["message"] = "Task could not be routed - requires human intervention"

            if self.task_storage:
                self._update_task_status(
                    task_id, "pending_routing",
                    "Automatic routing failed, requires human review"
                )

        return result

    def _handle_sync_implementation_with_deployment_workflow(self, task_id: str):
        """
        Handle sync Implementation results when deployment is required.

        When Implementation processes synchronously (no async_task_id), the code
        is returned inline. This method extracts it, stores it in git, and forwards
        to DevOps for deployment.

        Args:
            task_id: Task identifier
        """
        print(f"🔧 Handling sync implementation with deployment workflow for {task_id}")

        try:
            # Get task from storage
            task = self.task_storage.get_task(task_id)
            if not task:
                print(f"❌ Task {task_id} not found")
                return

            # Get LLM plan with workflow sequence
            llm_plan = task.get("metadata", {}).get("llm_plan")
            if not llm_plan:
                print(f"⚠️ No LLM plan found for task {task_id}")
                return

            workflow_sequence = llm_plan.get("workflow_sequence", [])
            if "devops-engineer" not in workflow_sequence:
                print(f"⚠️ DevOps not in workflow sequence for {task_id}")
                return

            # Get inline result from task
            result_reference = task.get("result_reference", {})
            if not result_reference:
                print(f"⚠️ No result_reference found for task {task_id}")
                return

            storage_type = result_reference.get("storage_type", "")
            if storage_type != "inline":
                print(f"⚠️ Result already stored in git (storage_type={storage_type})")
                return

            # Extract code from inline result
            result_data = result_reference.get("result", "")
            if not result_data:
                print(f"⚠️ No inline result content found")
                return

            # Try to extract code from JSON string
            try:
                if isinstance(result_data, str):
                    # Try to parse as JSON
                    import json
                    try:
                        parsed = json.loads(result_data)
                        if isinstance(parsed, dict):
                            result_data = parsed.get("code") or parsed.get("result", result_data)
                    except Exception as _sil_e:  # P11: silent swallow made visible
                        print(f"⚠️ except-pass task_assignment.py:6262: "
                              f"{type(_sil_e).__name__}: {str(_sil_e)[:120]}")
                        # Keep as string
            except BaseException as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:6191: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")

            if not result_data or len(str(result_data)) < 10:
                print(f"⚠️ Code content too short or invalid: {str(result_data)[:100]}")
                return

            print(f"📝 Extracted {len(str(result_data))} bytes of code from inline result")

            # Store code in git
            import subprocess
            import uuid
            import os

            result_uuid = str(uuid.uuid4())
            git_workdir = "/tmp/mcp-vibe-coding-git/repo"

            # Ensure git workdir exists
            if not os.path.exists(git_workdir):
                os.makedirs(git_workdir, exist_ok=True)
                subprocess.run(["git", "init"], cwd=git_workdir, check=True, capture_output=True)
                subprocess.run(["git", "config", "user.email", "mcp@local"], cwd=git_workdir, check=True, capture_output=True)
                subprocess.run(["git", "config", "user.name", "MCP Agent"], cwd=git_workdir, check=True, capture_output=True)

            # Get git repo URL
            git_repo_url = results_repo_url()

            # Clone/pull repo
            if not os.path.exists(os.path.join(git_workdir, ".git")):
                subprocess.run(["git", "clone", git_repo_url, "."], cwd=git_workdir, check=True, capture_output=True, timeout=30)
            subprocess.run(["git", "pull"], cwd=git_workdir, check=True, capture_output=True, timeout=30)

            # Create result file
            result_dir = os.path.join(git_workdir, "results", result_uuid)
            os.makedirs(result_dir, exist_ok=True)
            result_file = os.path.join(result_dir, "result.py")
            with open(result_file, "w") as f:
                f.write(str(result_data))

            # Commit and push
            subprocess.run(["git", "add", "."], cwd=git_workdir, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", f"Result for {task_id} (sync extraction)"], cwd=git_workdir, check=True, capture_output=True)
            subprocess.run(["git", "push", git_repo_url, "main"], cwd=git_workdir, check=True, capture_output=True, timeout=30)

            # Construct git_url
            git_url = f"{git_repo_url}/tree/main/results/{result_uuid}/result.py"
            print(f"✅ Code stored in git: {git_url}")

            # Update task with git_url
            self.task_storage.update_task_with_git_url(task_id, git_url, None)

            # Forward to DevOps
            print(f"🔄 Forwarding to DevOps for deployment...")
            task_description = task.get("description", "")
            self._handle_workflow_sequence(task_id, task_description, "implementation-engineer", llm_plan, git_url)

        except Exception as e:
            print(f"❌ Error handling sync implementation: {e}")
            import traceback
            traceback.print_exc()

    def _forward_task_to_agent(self, task_id: str, task_description: str,
                                     agent_id: str, tool: str,
                                     priority: str, deadline: Optional[str],
                                     metadata: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Forward a task to a specific agent via MCP (sync HTTP)"""

        agent_endpoint = self.routing_engine.get_agent_endpoint(agent_id)
        print(f"DEBUG: _forward_task_to_agent: agent_id={agent_id}, tool={tool}, endpoint={agent_endpoint}")

        if not agent_endpoint:
            return {"success": False, "error": f"Agent {agent_id} endpoint not found"}

        # Build tool arguments based on agent and tool
        tool_arguments = self._build_tool_arguments(agent_id, tool, task_description, metadata, task_id)

        # Retry configuration for failed forwarding
        max_retries = 5
        base_delay = 5  # seconds

        self._log_activity(task_id, "agent_call", agent=agent_id,
                           detail=f"tool={tool} endpoint={agent_endpoint}")
        _t0 = time.time()
        for attempt in range(max_retries):
            try:
                # Use sync requests to match existing server handler pattern
                response = requests.post(
                    agent_endpoint,
                    json={
                        "jsonrpc": "2.0",
                        "id": f"forward-{task_id}",
                        "method": "tools/call",
                        "params": {
                            "name": tool,
                            "arguments": tool_arguments
                        }
                    },
                    timeout=720.0  # 12 minutes timeout for LLM processing (matches RE's max 600s + headroom)
                )

                if response.status_code == 200:
                    response_data = response.json()
                    self._log_activity(task_id, "agent_done", agent=agent_id,
                                       detail=f"tool={tool} in {time.time() - _t0:.0f}s")
                    return {
                        "success": True,
                        "response": response_data,
                        "agent_id": agent_id,
                        "tool": tool
                    }
                else:
                    if attempt == max_retries - 1:
                        self._log_activity(task_id, "agent_error", agent=agent_id,
                                           detail=f"status {response.status_code} after {time.time() - _t0:.0f}s")
                        return {
                            "success": False,
                            "error": f"Agent returned status {response.status_code}: {response.text}"
                        }
                    # Retry on non-200 status
                    print(f"⚠️ Attempt {attempt + 1}/{max_retries} failed with status {response.status_code}, retrying in {base_delay}s...")
                    time.sleep(base_delay * (2 ** attempt))

            except requests.RequestException as e:
                if attempt == max_retries - 1:
                    self._log_activity(task_id, "agent_error", agent=agent_id,
                                       detail=f"request failed after {time.time() - _t0:.0f}s: {str(e)[:200]}")
                    return {"success": False, "error": f"Request failed: {str(e)}"}
                # Retry on timeout/connection errors
                print(f"⚠️ Attempt {attempt + 1}/{max_retries} failed: {e}, retrying in {base_delay}s...")
                time.sleep(base_delay * (2 ** attempt))
            except Exception as e:
                if attempt == max_retries - 1:
                    return {"success": False, "error": f"Unexpected error: {str(e)}"}
                print(f"⚠️ Attempt {attempt + 1}/{max_retries} failed: {e}, retrying in {base_delay}s...")
                time.sleep(base_delay * (2 ** attempt))

        return {"success": False, "error": f"Max retries ({max_retries}) exceeded"}

    def _build_tool_arguments(self, agent_id: str, tool: str, task_description: str,
                             metadata: Optional[Dict[str, Any]], task_id: Optional[str] = None) -> Dict[str, Any]:
        """Build appropriate tool arguments for an agent"""

        # Common arguments for all tools
        base_args = {}

        # Agent-specific argument building
        if agent_id == "implementation-engineer":
            # Use vibe_code_async for async processing with LLM
            if tool == "vibe_code_async":
                desc = task_description
                spec_ctx = (metadata or {}).get("spec_context")
                if spec_ctx:
                    desc = (task_description +
                            "\n\nTECHNICAL SPECIFICATION from requirements analysis "
                            "(authoritative - follow it):\n" + str(spec_ctx)[:4000])
                return {
                    "task_description": desc,
                    "language": metadata.get("language", "python") if metadata else "python",
                    "vibe_level": metadata.get("vibe_level", 5) if metadata else 5,
                    "style_guide": metadata.get("style_guide", "") if metadata else ""
                }
            elif tool == "implement_feature" or tool == "generate_code_from_spec":
                return {
                    "feature_requirements": task_description,
                    "architectural_guidelines": "Follow project coding standards and best practices",
                    "dependencies": metadata.get("dependencies", []) if metadata else [],
                    "performance_requirements": metadata.get("performance_requirements", []) if metadata else []
                }
            elif tool == "generate_code_from_spec":
                return {
                    "specifications": task_description,
                    "programming_language": metadata.get("programming_language", "python") if metadata else "python",
                    "framework": metadata.get("framework", "") if metadata else "",
                    "coding_standards": "PEP 8" if metadata.get("programming_language", "").lower() == "python" else "Standard"
                }
            elif tool == "generate_unit_tests":
                return {
                    "code": metadata.get("code", "") if metadata else "",
                    "requirements": task_description,
                    "test_framework": metadata.get("test_framework", "pytest") if metadata else "pytest"
                }

        elif agent_id == "requirements-engineer":
            if tool == "analyze_requirements":
                return {
                    "stakeholder_inputs": task_description,
                    "business_context": metadata.get("business_context", "New feature request") if metadata else "New feature request"
                }

        elif agent_id == "code-reviewer":
            if tool == "review_code":
                return {
                    "pull_request_id": metadata.get("pull_request_id", task_id) if metadata else task_id,
                    "code_diff": metadata.get("code_diff", "") if metadata else ""
                }

        elif agent_id == "qa-test-engineer":
            if tool == "generate_test_suite":
                return {
                    "requirements": task_description,
                    "test_types": ["unit", "integration"],
                    "test_framework": metadata.get("test_framework", "pytest") if metadata else "pytest"
                }

        elif agent_id == "security-engineer":
            if tool == "perform_security_analysis":
                return {
                    "code": metadata.get("code", "") if metadata else "",
                    "application_type": metadata.get("application_type", "web") if metadata else "web",
                    "analysis_type": ["sast"]
                }

        elif agent_id == "devops-engineer":
            if tool == "orchestrate_deployments":
                return {
                    "application_artifacts": metadata.get("artifacts", "") if metadata else "",
                    "deployment_target": metadata.get("deployment_target", "production") if metadata else "production",
                    "infrastructure_as_code": metadata.get("infrastructure_as_code", False) if metadata else False
                }
            elif tool == "deploy_web_application":
                # deploy_web_application needs task_id and git_url
                return {
                    "task_id": metadata.get("task_id", task_id) if metadata else task_id,
                    "git_url": metadata.get("git_url", "") if metadata else ""
                }

        # Default
        return {"description": task_description}

    def _update_task_status(self, task_id: str, status: str, status_reason: str,
                          metadata: Optional[Dict[str, Any]] = None,
                          force: bool = False) -> bool:
        """Update task status with history tracking.

        'cancelled' is terminal for the pipeline: once an operator cancels a
        task, the still-unwinding build/gate threads must not overwrite it
        (they would mark it failed). Explicit transitions (cancel, restart)
        pass force=True."""
        try:
            if not self.task_storage:
                return False

            # Get current task to merge metadata
            task = self.task_storage.get_task(task_id)
            if not task:
                print(f"⚠️ Task {task_id} not found for status update")
                return False
            if not force and task.get("status") == "cancelled" and status != "cancelled":
                print(f"⛔ status update '{status}' ignored for cancelled task {task_id}")
                return False

            # Merge metadata
            merged_metadata = task.get("metadata", {}).copy() if task.get("metadata") else {}
            if metadata:
                merged_metadata.update(metadata)

            # Update status history
            status_history_entry = {
                "status": status,
                "timestamp": time.time(),
                "reason": status_reason
            }
            status_history = task.get("status_history", [])
            if isinstance(status_history, str):
                import json as json_module
                try:
                    status_history = json_module.loads(status_history)
                except:
                    status_history = []
            status_history.append(status_history_entry)

            # Update task status only (don't add duplicate history entry).
            # P1 contract: one retry with backoff; a second failure means the
            # DB itself is broken — continuing with a stale status is worse
            # than stopping the step (the slot is released in finally, the
            # orphan is picked up by startup-recovery / stall-watch).
            ok = self.task_storage.update_task_status_only(
                task_id=task_id, status=status,
                status_reason=status_reason, metadata=merged_metadata)
            if not ok:
                time.sleep(0.5)
                ok = self.task_storage.update_task_status_only(
                    task_id=task_id, status=status,
                    status_reason=status_reason, metadata=merged_metadata)
            if not ok:
                import sys as _sys
                _sys.stderr.write(f"status_write_failed {task_id} -> {status}: stopping the step\n")
                raise StatusWriteFailed(f"{task_id} -> {status}")

            if status in ("done", "failed", "cancelled") and \
                    (merged_metadata or {}).get("platform_alert"):
                merged_metadata = dict(merged_metadata, platform_alert=False)
                self.task_storage.update_task_status_only(
                    task_id=task_id, status=status,
                    status_reason=status_reason, metadata=merged_metadata)
                self._log_activity(task_id, "platform_alert_cleared",
                                   agent="it-lead",
                                   detail=f"маркер снят: задача в {status}")
            print(f"✅ Task {task_id} status updated to {status}")
            return True
        except StatusWriteFailed:
            raise
        except Exception as e:
            print(f"❌ Error updating task status: {e}")
            import traceback
            traceback.print_exc()
            return False

    def _guard(self, task_id, fn, *args, **kwargs):
        """Pipeline-thread body wrapper: an exception that escapes the stage
        code used to vanish into stdout (task-1796030203664 sat in
        in_progress for 13 minutes with a dead thread and no trace in the
        task history). Surface it in the activity feed and park the task in
        an auto-recoverable state instead."""
        try:
            fn(*args, **kwargs)
        except SlotSuperseded as e:
            # a newer submission/restart of this task took its queue place:
            # the stale thread exits quietly, the new run owns the status
            print(f"♻️ pipeline thread superseded for {task_id}", flush=True)
            try:
                self._log_activity(task_id, "pipeline_superseded", agent="it-lead",
                                   detail=str(e)[:200])
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:6514: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            return
        except Exception as e:
            tb = traceback.format_exc()
            tail = " | ".join(ln.strip() for ln in tb.strip().splitlines()[-3:])
            print(f"❌ pipeline thread died for {task_id}: {e}", flush=True)
            try:
                self._log_activity(task_id, "pipeline_thread_died", agent="it-lead",
                                   detail=f"{type(e).__name__}: {str(e)[:200]} :: {tail[:400]}")
                if "pipeline slot starved" in str(e):
                    # _task_slot already parked the task in needs_revision
                    # with the honest reason - do not overwrite it
                    return
                self._update_task_status(
                    task_id, "needs_revision",
                    f"внутренняя ошибка конвейера: {type(e).__name__}: {str(e)[:160]}",
                    metadata={"auto_retry": {"reason": "pipeline_thread_died",
                                             "attempts_left": 2,
                                             "next_at": time.time() + 120}})
            except Exception as e2:
                print(f"⚠️ could not record pipeline_thread_died for {task_id}: {e2}",
                      flush=True)

    def _pipe_thread(self, task_id, fn, *args, **kwargs):
        """Named, guarded pipeline thread (the name lets the global
        threading.excepthook attribute a crash to the task)."""
        t = threading.Thread(target=self._guard, args=(task_id, fn) + args,
                             kwargs=kwargs, daemon=True,
                             name=f"pipe:{task_id}")
        t.start()
        return t

    def _log_activity(self, task_id: str, event: str, agent: Optional[str] = None,
                      detail: Optional[str] = None):
        """Best-effort team-activity log entry (who was called, when it finished)."""
        try:
            if self.task_storage:
                self.task_storage.log_activity(task_id, event, agent, detail)
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_assignment.py:6553: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")

    def _handle_workflow_sequence(self, task_id: str, task_description: str, current_agent: str, llm_plan: Optional[Dict[str, Any]], git_url: Optional[str], prev_result=None):
        """
        Handle workflow sequence - forward task to next agent in sequence if applicable.

        Args:
            task_id: Task identifier
            task_description: Original task description
            current_agent: Agent that just completed
            llm_plan: LLM planning result with workflow_sequence
            git_url: Git URL from completed agent (if any)
        """
        if not llm_plan:
            print(f"⚠️  No LLM plan available for workflow sequence check")
            return

        # Get workflow sequence from LLM plan
        workflow_sequence = llm_plan.get("workflow_sequence") or llm_plan.get("sequence", [])

        # AUTO-ADD DEVOPS: If task mentions deployment OR has deploy_after_implementation flag
        task_lower = task_description.lower()
        deployment_keywords = ["deploy", "deployment", "accessible via url", "publish", "run as website", "make it available"]
        current_agent_normalized = current_agent.lower().replace("_", "-").replace(" ", "-")

        # Check for deploy_after_implementation flag in task metadata (deeply nested!)
        deploy_flag_enabled = False
        try:
            task_obj = self.task_storage.get_task(task_id)
            if task_obj:
                metadata = task_obj.get("metadata", {}) or {}
                # Check multiple locations for the flag
                if metadata.get("deploy_after_implementation", False):
                    deploy_flag_enabled = True
                elif metadata.get("original_arguments", {}).get("metadata", {}).get("deploy_after_implementation", False):
                    deploy_flag_enabled = True
                elif metadata.get("original_arguments", {}).get("original_arguments", {}).get("metadata", {}).get("deploy_after_implementation", False):
                    deploy_flag_enabled = True
                if deploy_flag_enabled:
                    print(f"✅ Deployment flag enabled for task {task_id} (from UI checkbox)")
        except Exception as e:
            print(f"⚠️  Could not check deployment flag: {e}")
            self._log_activity(task_id, "deploy_flag_unreadable", agent="it-lead",
                               detail=f"деплой может быть пропущен ошибкой: {str(e)[:120]}")

        if (any(kw in task_lower for kw in deployment_keywords) or deploy_flag_enabled) and "implementation-engineer" in current_agent_normalized:
            if not workflow_sequence or workflow_sequence[-1] != "devops-engineer":
                # Add devops-engineer to the end of workflow (use correct agent name!)
                if not workflow_sequence:
                    workflow_sequence = ["devops-engineer"]
                else:
                    workflow_sequence.append("devops-engineer")
                print(f"🔧 Auto-added devops-engineer to workflow (task mentions deployment or UI checkbox enabled)")
                # Update llm_plan with new workflow
                llm_plan["workflow_sequence"] = workflow_sequence
                if "tools" not in llm_plan:
                    llm_plan["tools"] = {}
                llm_plan["tools"]["devops-engineer"] = "deploy_web_application"

        if not workflow_sequence or len(workflow_sequence) < 2:
            # No sequence or only one agent - task is complete
            print(f"✅ Task {task_id} workflow complete (no sequence or single agent)")
            return
        
        # Find current agent position in sequence
        current_index = -1
        for i, agent in enumerate(workflow_sequence):
            agent_normalized = agent.lower().replace(" ", "-").replace("_", "-")
            current_normalized = current_agent.lower().replace(" ", "-").replace("_", "-")
            if agent_normalized == current_normalized:
                current_index = i
                break
        
        if current_index < 0:
            print(f"⚠️  Current agent {current_agent} not found in workflow sequence: {workflow_sequence}")
            return
        
        # Check if there's a next agent
        if current_index >= len(workflow_sequence) - 1:
            # Current agent is the last in sequence - task is complete
            print(f"✅ Task {task_id} workflow complete (agent {current_agent} is last in sequence)")
            return
        
        # Get next agent in sequence
        next_agent = workflow_sequence[current_index + 1]
        print(f"🔄 Forwarding task {task_id} to next agent in sequence: {next_agent}")

        # ✅ CRITICAL: Refresh agent endpoints from registry BEFORE looking up next agent
        # This prevents race conditions where IT Lead started before other agents registered
        print(f"   Refreshing agent endpoints from registry before forwarding...")
        try:
            if hasattr(self, 'mcp_registry_client') and self.mcp_registry_client:
                services = self.mcp_registry_client.list_services(use_cache=False)
                print(f"   📋 Refreshed: {len(services)} services from registry")
                
                # Update routing engine with fresh endpoints
                for service in services:
                    service_name = service.get("name", "").lower()
                    endpoint = service.get("endpoint")
                    
                    if "registry" in service_name and "mcp registry" in service_name:
                        continue
                    
                    if "devops" in service_name and endpoint:
                        old = self.routing_engine.agent_endpoints.get("devops-engineer")
                        self.routing_engine.agent_endpoints["devops-engineer"] = endpoint
                        if old != endpoint:
                            print(f"   ✅ Updated devops-engineer: {endpoint} (was: {old})")
                    elif "implementation" in service_name and endpoint:
                        self.routing_engine.agent_endpoints["implementation-engineer"] = endpoint
                    elif "requirement" in service_name and endpoint:
                        self.routing_engine.agent_endpoints["requirements-engineer"] = endpoint
        except Exception as e:
            print(f"   ⚠️  Could not refresh endpoints: {e}")

        # Get next agent's endpoint (now with refreshed data)
        next_agent_endpoint = self.routing_engine.get_agent_endpoint(next_agent)
        if not next_agent_endpoint:
            print(f"❌ Could not find endpoint for next agent: {next_agent}")
            print(f"   Available endpoints: {self.routing_engine.agent_endpoints}")
            return
        
        if next_agent == "implementation-engineer":
            # vibe_code_async retired: an implementation step inside a workflow
            # (e.g. after requirements analysis) also goes through the build flow.
            wf = " ".join(llm_plan.get("workflow_sequence", []) if isinstance(llm_plan, dict) else [])
            r2 = "gated" if "devops" in wf else "simple"
            manifest = (self._gated_manifest_synth() if r2 == "gated"
                        else self._single_manifest_synth(llm_plan))
            # carry the task's creation metadata into the build: passing {}
            # silently dropped spec_first/product_id/sample_passport and the
            # requirements engineer's output (task-1796030203664 built blind)
            meta = {}
            try:
                _, _tmd = self._md_of(task_id)
                _orig = ((_tmd.get("original_arguments") or {})
                         .get("original_arguments") or {}).get("metadata") or {}
                for k in ("deploy_after_implementation", "requires_client",
                          "spec_first", "product_id", "sample_passport",
                     "visual_assets", "artifact_kind", "artifact_subtype"):
                    if k in _orig:
                        meta[k] = _orig[k]
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:6696: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            if prev_result:
                try:
                    spec_text = (prev_result if isinstance(prev_result, str)
                                 else json.dumps(prev_result, ensure_ascii=False,
                                                 default=str))
                    meta["spec_context"] = ("REQUIREMENTS ANALYSIS (authoritative input "
                                            "from the requirements engineer):\n"
                                            + spec_text)[:14000]
                except Exception as _sil_e:  # P11: silent swallow made visible
                    print(f"⚠️ except-pass task_assignment.py:6706: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            self._log_activity(task_id, "route", agent="it-lead",
                               detail=f"{r2}: workflow continuation via build flow"
                                      + (" +req-analysis" if meta.get("spec_context") else ""))
            self._update_task_status(task_id, "in_progress",
                                     f"Build flow continuation: {len(manifest)} files")
            self._pipe_thread(task_id, self._execute_multifile_plan,
                              task_id, task_description, manifest,
                              llm_plan, meta, r2)
            return

        # Get tool for next agent from LLM plan
        tools = llm_plan.get("tools", {})
        next_tool = tools.get(next_agent, "analyze_requirements")

        # Forward task to next agent
        print(f"   Forwarding to {next_agent} at {next_agent_endpoint} with tool {next_tool}")

        # Build context from previous agent's result
        context_for_next = {
            "previous_agent": current_agent,
            "previous_git_url": git_url,
            "workflow_position": f"{current_index + 2}/{len(workflow_sequence)}"
        }
        if prev_result:
            try:
                spec_text = prev_result if isinstance(prev_result, str) else json.dumps(prev_result, default=str)
            except Exception:
                spec_text = str(prev_result)
            context_for_next["spec_context"] = spec_text[:4000]
            print(f"📋 Passing requirements spec ({len(spec_text[:4000])} chars) to {next_agent}")

        # Special handling for devops-release-engineer - pass git_url and result path
        next_agent_normalized = next_agent.lower().replace("_", "-")
        if "devops" in next_agent_normalized:
            # Extract UUID from git_url for devops
            import re
            uuid_match = re.search(r'/results/([a-f0-9-]+)/', git_url) if git_url else None
            if uuid_match:
                context_for_next["result_uuid"] = uuid_match.group(1)
                context_for_next["git_url"] = git_url
                # Use deploy_web_application tool for devops
                next_tool = "deploy_web_application"
                print(f"   DevOps deployment: UUID={context_for_next['result_uuid']}, GitURL={git_url}")

        # Forward to next agent
        forward_result = self._forward_task_to_agent(
            task_id, task_description, next_agent, next_tool,
            "medium", None, context_for_next
        )
        
        if forward_result.get("success"):
            print(f"✅ Task {task_id} forwarded to {next_agent} in workflow sequence")

            # Update assigned_to to next agent
            try:
                import json
                cursor = self.task_storage.connection.cursor()
                cursor.execute(
                    "UPDATE task_registry SET assigned_to = %s WHERE task_id = %s",
                    (next_agent, task_id)
                )
                self.task_storage.connection.commit()
                cursor.close()
                print(f"✅ Task {task_id} assigned_to updated to {next_agent}")

                # CRITICAL FIX: Also update agent_endpoint in metadata for the poller
                # The poller uses agent_endpoint from metadata to poll for async results
                # Without this, poller keeps using the stale endpoint from previous agent
                try:
                    cursor = self.task_storage.connection.cursor()
                    cursor.execute(
                        "SELECT metadata FROM task_registry WHERE task_id = %s",
                        (task_id,)
                    )
                    row = cursor.fetchone()
                    if row:
                        import json
                        metadata = json.loads(row[0]) if isinstance(row[0], str) else row[0]
                        if isinstance(metadata, dict):
                            metadata['agent_endpoint'] = next_agent_endpoint
                            cursor.execute(
                                "UPDATE task_registry SET metadata = %s WHERE task_id = %s",
                                (json.dumps(metadata), task_id)
                            )
                            self.task_storage.connection.commit()
                            print(f"✅ Task {task_id} agent_endpoint updated to {next_agent_endpoint} in metadata")
                    cursor.close()
                except Exception as e:
                    print(f"⚠️  Could not update agent_endpoint in metadata: {e}")
            except Exception as e:
                print(f"⚠️  Could not update assigned_to: {e}")

            # Update status_history to show workflow handoff
            try:
                task = self.task_storage.get_task(task_id)
                if task:
                    status_history = task.get("status_history", [])
                    if isinstance(status_history, str):
                        import json as json_module
                        try:
                            status_history = json_module.loads(status_history)
                        except:
                            status_history = []

                    status_history_entry = {
                        "status": "in_progress",
                        "timestamp": time.time(),
                        "reason": f"Task forwarded from {current_agent} to {next_agent} (step {current_index + 2}/{len(workflow_sequence)} in workflow)"
                    }
                    status_history.append(status_history_entry)

                    cursor = self.task_storage.connection.cursor()
                    cursor.execute(
                        "UPDATE task_registry SET status_history = %s WHERE task_id = %s",
                        (json.dumps(status_history), task_id)
                    )
                    self.task_storage.connection.commit()
                    cursor.close()
                    print(f"✅ Task {task_id} status_history updated with workflow handoff")
            except Exception as e:
                print(f"⚠️  Could not update status_history: {e}")
            
            agent_response = forward_result.get("response", {})
            result_data = agent_response.get("result", {})

            # Check if task is async (has taskId) or sync (completed inline)
            async_task_id = result_data.get("taskId") if isinstance(result_data, dict) else None

            if async_task_id and result_data.get("status") == "submitted":
                print(f"⏳ Async task submitted to {next_agent}: {async_task_id}, starting background polling...", flush=True)

                def workflow_poller():
                    """Background thread to poll for async task result in workflow"""
                    import sys
                    import traceback
                    # Log to file for debugging
                    try:
                        with open("/tmp/poller_debug.log", "a") as f:
                            f.write(f"[{time.time()}] Poller started for task {task_id}, async_task_id={async_task_id}\n")
                    except BaseException as _sil_e:  # P11: silent swallow made visible
                        print(f"⚠️ except-pass task_assignment.py:6847: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
                    
                    print(f"🔄 Workflow poller started for task {task_id}, polling for {async_task_id}...", flush=True)
                    sys.stdout.flush()
                    
                    print(f"🔍 Starting to poll async task result...", flush=True)
                    # Increased polling to 1800 retries (1 hour minimum) to handle longer-running tasks
                    # With 2s base wait + exponential backoff, this allows tasks up to 1+ hour to complete
                    async_result = self._poll_async_task_result(next_agent_endpoint, async_task_id, max_retries=1800)
                    
                    # Log result to file
                    try:
                        with open("/tmp/poller_debug.log", "a") as f:
                            f.write(f"[{time.time()}] Poller result: async_result type={type(async_result)}, has_git_url={bool(async_result and async_result.get('git_url'))}\n")
                            if async_result:
                                f.write(f"[{time.time()}] async_result keys: {list(async_result.keys()) if isinstance(async_result, dict) else 'N/A'}\n")
                    except BaseException as _sil_e:  # P11: silent swallow made visible
                        print(f"⚠️ except-pass task_assignment.py:6864: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
                    
                    print(f"📬 Poller returned: async_result type={type(async_result)}, has_git_url={bool(async_result and async_result.get('git_url'))}", flush=True)

                    if async_result and async_result.get("git_url"):
                        git_url = async_result["git_url"]
                        deployment_url = async_result.get("deployment_url")
                        print(f"✅ Workflow poller found Git URL for task {task_id}: {git_url}", flush=True)
                        
                        # Log to file
                        try:
                            with open("/tmp/poller_debug.log", "a") as f:
                                f.write(f"[{time.time()}] Found git_url: {git_url}\n")
                        except BaseException as _sil_e:  # P11: silent swallow made visible
                            print(f"⚠️ except-pass task_assignment.py:6878: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
                        
                        # Update task with Git URL and mark as done
                        self.task_storage.update_task_with_git_url(task_id, git_url, deployment_url)
                        msg = f"✅ Task {task_id} completed in workflow"
                        if deployment_url:
                            msg += f", deployment: {deployment_url}"
                        print(msg, flush=True)

                        # Check if there's a next agent in workflow BEFORE marking as done
                        # CRITICAL FIX: Only mark task as "done" when ALL agents have completed
                        should_mark_done = True  # Default to marking done unless we find a next agent

                        print(f"🔍 Checking for next agent in workflow...", flush=True)
                        if llm_plan:
                            updated_workflow = llm_plan.get("workflow_sequence", [])

                            # CRITICAL FIX APPLIED: Handle sync tasks with deployment workflow
                            # Check if deployment is required from the llm_plan metadata
                            deploy_flag = llm_plan.get("deploy_after_implementation", False) if llm_plan else False
                            print(f"   Checking critical conditions: deploy_flag={deploy_flag}, async_task_id={async_task_id}")
                            
                            # If deployment required but Implementation processed synchronously (no async_task_id)
                            implementation_agent = "implementation-engineer"
                            next_agent_normalized = next_agent.lower().replace("_", "-").replace(" ", "-") if next_agent else ""
                            is_implementation_step = "implementation" in next_agent_normalized
                            needs_devops_deployment = deploy_flag and is_implementation_step
                            
                            print(f"   Critical conditions met: needs_devops_deployment={needs_devops_deployment}")
                            
                            # Manually handle sync Implementation results when deployment required
                            if needs_devops_deployment:
                                self._handle_sync_implementation_with_deployment_workflow(task_id)
                            
                            # CRITICAL FIX: Recalculate current_index based on next_agent
                            actual_current_index = -1
                            for i, agent in enumerate(updated_workflow):
                                agent_normalized = agent.lower().replace(" ", "-").replace("_", "-")
                                if agent_normalized == next_agent_normalized:
                                    actual_current_index = i
                                    break

                            # Use actual_current_index if found, otherwise fall back to captured value
                            effective_index = actual_current_index if actual_current_index >= 0 else current_index

                            print(f"   Workflow: {updated_workflow}, actual_current_index: {actual_current_index}, effective_index: {effective_index}, len-1: {len(updated_workflow) - 1}", flush=True)
                            if effective_index < len(updated_workflow) - 1:
                                # There's another agent after this one - DO NOT mark as done yet!
                                should_mark_done = False
                                print(f"🔄 Workflow poller: next agent exists after {next_agent}, keeping task in_progress", flush=True)
                                print(f"   effective_index={effective_index}, workflow_length={len(updated_workflow)}, workflow={updated_workflow}", flush=True)

                                # Log to file
                                try:
                                    with open("/tmp/poller_debug.log", "a") as f:
                                        f.write(f"[{time.time()}] Calling _handle_workflow_sequence for next agent\n")
                                except BaseException as _sil_e:  # P11: silent swallow made visible
                                    print(f"⚠️ except-pass task_assignment.py:6935: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")

                                self._handle_workflow_sequence(task_id, task_description, next_agent, llm_plan, git_url)
                                print(f"✅ _handle_workflow_sequence called successfully", flush=True)
                            else:
                                print(f"⚠️ No more agents in workflow (current_index={current_index}, len={len(updated_workflow)})", flush=True)
                        else:
                            print(f"⚠️ llm_plan is None, cannot check for next agent", flush=True)

                        # Only mark task as done if there's no next agent
                        if should_mark_done:
                            print(f"✅ Task {task_id} workflow complete, marking as done", flush=True)
                            try:
                                import json

                                # CRITICAL FIX: Calculate effective_index BEFORE using it
                                # This must happen before status_history update
                                updated_workflow_for_index = llm_plan.get("workflow_sequence", []) if llm_plan else []
                                actual_current_index_for_status = -1
                                for i, agent in enumerate(updated_workflow_for_index):
                                    agent_normalized = agent.lower().replace(" ", "-").replace("_", "-")
                                    next_agent_normalized = next_agent.lower().replace(" ", "-").replace("_", "-")
                                    if agent_normalized == next_agent_normalized:
                                        actual_current_index_for_status = i
                                        break
                                effective_index_for_status = actual_current_index_for_status if actual_current_index_for_status >= 0 else current_index

                                task = self.task_storage.get_task(task_id)
                                if task:
                                    status_history = task.get("status_history", [])
                                    if isinstance(status_history, str):
                                        import json as json_module
                                        try:
                                            status_history = json_module.loads(status_history)
                                        except:
                                            status_history = []

                                    status_history_entry = {
                                        "status": "done",
                                        "timestamp": time.time(),
                                        "reason": f"Task completed by {next_agent} (step {effective_index_for_status + 2}/{len(updated_workflow_for_index)} in workflow)"
                                    }
                                    status_history.append(status_history_entry)

                                    cursor = self.task_storage.connection.cursor()
                                    cursor.execute(
                                        "UPDATE task_registry SET status = %s, status_history = %s WHERE task_id = %s",
                                        ('done', json.dumps(status_history), task_id)
                                    )
                                    self.task_storage.connection.commit()
                                    cursor.close()
                                    print(f"✅ Task {task_id} marked as done in workflow poller", flush=True)
                            except Exception as e:
                                print(f"⚠️  Could not update status_history in workflow poller: {e}", flush=True)
                                import traceback
                                traceback.print_exc()
                    elif async_result:
                        print(f"⚠️ Workflow poller completed but no Git URL for task {task_id}", flush=True)

                        # ✅ CHECK FOR PYTHON SYNTAX ERROR - Trigger automatic regeneration
                        error_message = async_result.get("error", "") or async_result.get("message", "")
                        if "python syntax error" in error_message.lower():
                            print(f"🔧 Detected Python syntax error in DevOps response - triggering automatic code regeneration", flush=True)
                            print(f"   Error: {error_message}", flush=True)
                            self._trigger_code_regeneration(task_id, task_description, error_message, workflow_sequence, llm_plan)

                # NOTE: no local `import threading` here - it shadowed the
                # module-level name and made earlier threading.Thread() calls
                # in this function raise UnboundLocalError (task-1796030203664
                # died silently in the build continuation)
                threading.Thread(target=workflow_poller, daemon=True).start()
                print(f"✅ Workflow polling thread spawned for task {task_id}")
            else:
                # Sync task - handle inline
                print(f"⚠️ Task {task_id} is not async or already completed, handling inline")
                git_url = None
                deployment_url = None

                if isinstance(result_data, dict):
                    git_url = result_data.get("git_url")
                    deployment_url = result_data.get("deployment_url")
                    
                    # SPECIAL CASE: DevOps returns deployment_url directly
                    # But we should NOT overwrite git_url with deployment_url!
                    # The git_url should come from the task's existing metadata
                    if deployment_url and not git_url:
                        # DevOps completed - get git_url from existing task metadata
                        task_obj = self.task_storage.get_task(task_id)
                        if task_obj:
                            metadata = task_obj.get("metadata", {})
                            git_url = metadata.get("git_url")
                        print(f"🚀 DevOps sync task completed with deployment_url: {deployment_url}, git_url: {git_url}")
                    
                    if git_url:
                        print(f"✅ Sync task {task_id} completed with git_url: {git_url}")
                        if deployment_url:
                            print(f"🚀 Deployment URL: {deployment_url}")
                        self.task_storage.update_task_with_git_url(task_id, git_url, deployment_url)

                        # ✅ CHECK FOR PYTHON SYNTAX ERROR in sync result
                        error_message = result_data.get("error", "") or result_data.get("message", "")
                        if "python syntax error" in error_message.lower():
                            print(f"🔧 Detected Python syntax error in sync DevOps response - triggering automatic code regeneration", flush=True)
                            print(f"   Error: {error_message}", flush=True)
                            self._trigger_code_regeneration(task_id, task_description, error_message, workflow_sequence, llm_plan)
                    elif deployment_url:
                        # Only deployment_url, no git_url - still save it
                        print(f"🚀 DevOps task completed with deployment_url only: {deployment_url}")
                        self.task_storage.update_task_with_git_url(task_id, None, deployment_url)
                    else:
                        print(f"⚠️ Sync task {task_id} completed but no git_url or deployment_url")
                        # Check if DevOps is in workflow - if so, we need to store code in git first
                        if workflow_sequence and "devops-engineer" in workflow_sequence:
                            print(f"🔧 DevOps in workflow but no git_url - extracting code from inline result")
                        # Extract code from result_data if available
                        code_content = None
                        language = "python"
                        if isinstance(result_data, dict):
                            code_content = result_data.get("code") or result_data.get("result", "")
                            language = result_data.get("language", "python")
                        
                        if code_content:
                            # Store code in git manually
                            print(f"📝 Storing inline code to git for DevOps deployment")
                            try:
                                import subprocess
                                import uuid
                                import os
                                
                                # Generate UUID for this result
                                result_uuid = str(uuid.uuid4())
                                git_workdir = f"/tmp/mcp-vibe-coding-git/repo"
                                
                                # Ensure git workdir exists
                                if not os.path.exists(git_workdir):
                                    os.makedirs(git_workdir, exist_ok=True)
                                    subprocess.run(["git", "init"], cwd=git_workdir, check=True, capture_output=True)
                                    subprocess.run(["git", "config", "user.email", "mcp@local"], cwd=git_workdir, check=True, capture_output=True)
                                    subprocess.run(["git", "config", "user.name", "MCP Agent"], cwd=git_workdir, check=True, capture_output=True)
                                
                                # Get the git_url from metadata or use default
                                task_obj = self.task_storage.get_task(task_id)
                                metadata = task_obj.get("metadata", {}) if task_obj else {}
                                original_args = metadata.get("original_arguments", {})
                                inner_metadata = original_args.get("original_arguments", {}).get("metadata", {})
                                deploy_flag = inner_metadata.get("deploy_after_implementation", False)
                                
                                # Use the configured git repo URL
                                git_repo_url = results_repo_url()
                                
                                # Clone/pull repo
                                if not os.path.exists(os.path.join(git_workdir, ".git")):
                                    subprocess.run(["git", "pull", git_repo_url, "main"], cwd=git_workdir, check=True, capture_output=True, timeout=30)
                                else:
                                    subprocess.run(["git", "pull"], cwd=git_workdir, check=True, capture_output=True, timeout=30)
                                
                                # Create result file
                                result_dir = os.path.join(git_workdir, "results", result_uuid)
                                os.makedirs(result_dir, exist_ok=True)
                                result_file = os.path.join(result_dir, f"result.{language if language != 'python' else 'py'}")
                                with open(result_file, "w") as f:
                                    f.write(code_content)
                                
                                # Commit and push
                                subprocess.run(["git", "add", "."], cwd=git_workdir, check=True, capture_output=True)
                                subprocess.run(["git", "commit", "-m", f"Result for {task_id}"], cwd=git_workdir, check=True, capture_output=True)
                                subprocess.run(["git", "push", git_repo_url, "main"], cwd=git_workdir, check=True, capture_output=True, timeout=30)
                                
                                # Construct git_url
                                git_url = f"{git_repo_url}/tree/main/results/{result_uuid}/result.{language if language != 'python' else 'py'}"
                                print(f"✅ Code stored in git: {git_url}")
                                
                                # Update task with git_url
                                self.task_storage.update_task_with_git_url(task_id, git_url, None)
                                
                            except Exception as e:
                                print(f"❌ Failed to store inline code to git: {e}")
                                self._log_activity(task_id, "artifact_store_failed",
                                                   agent="it-lead",
                                                   detail=f"код не сохранён в git: {str(e)[:150]}")
                                import traceback
                                traceback.print_exc()

                # Update status history for workflow completion
                if self.task_storage:
                    task = self.task_storage.get_task(task_id)
                    if task:
                        metadata = task.get("metadata", {})
                        status_history = task.get("status_history", [])
                        if isinstance(status_history, str):
                            import json as json_module
                            try:
                                status_history = json_module.loads(status_history)
                            except:
                                status_history = []

                        status_history_entry = {
                            "status": "done",
                            "timestamp": time.time(),
                            "reason": f"Task completed by {next_agent} (step {current_index + 2}/{len(workflow_sequence)} in workflow)"
                        }
                        status_history.append(status_history_entry)

                        try:
                            import json
                            cursor = self.task_storage.connection.cursor()
                            cursor.execute(
                                "UPDATE task_registry SET status = %s, status_history = %s WHERE task_id = %s",
                                ('done', json.dumps(status_history), task_id)
                            )
                            self.task_storage.connection.commit()
                            cursor.close()
                            print(f"✅ Task {task_id} marked as done in workflow")
                        except Exception as e:
                            print(f"⚠️  Could not update status: {e}")
        else:
            print(f"❌ Failed to forward task {task_id} to {next_agent}: {forward_result.get('error')}")

            # ✅ CHECK FOR PYTHON SYNTAX ERROR in forward failure - Trigger automatic regeneration
            error_message = forward_result.get("error", "")
            if error_message and "python syntax error" in error_message.lower():
                print(f"🔧 Detected Python syntax error in forward result - triggering automatic code regeneration", flush=True)
                print(f"   Error: {error_message}", flush=True)
                self._trigger_code_regeneration(task_id, task_description, error_message, workflow_sequence, llm_plan)

    def _trigger_code_regeneration(self, task_id: str, task_description: str, syntax_error: str, workflow_sequence: List[str], llm_plan: Dict[str, Any]):
        """
        Trigger automatic code regeneration when deployment fails with Python syntax error.

        This method:
        1. Creates a new sub-task for Requirements Engineer to regenerate the code
        2. Includes the original task, syntax error details, and original code
        3. Sets up a new workflow: Requirements Engineer → Implementation Engineer → DevOps (retry)

        Args:
            task_id: Original task identifier
            task_description: Original task description
            syntax_error: The Python syntax error message from DevOps
            workflow_sequence: Original workflow sequence
            llm_plan: Original LLM plan with workflow configuration
        """
        try:
            print(f"🔄 Starting code regeneration workflow for task {task_id}", flush=True)

            # Get original code from git_url in task metadata
            task_obj = self.task_storage.get_task(task_id)
            original_git_url = None
            if task_obj:
                metadata = task_obj.get("metadata", {}) or {}
                original_git_url = metadata.get("git_url")

            if not original_git_url:
                print(f"⚠️  No git_url found in task metadata - cannot regenerate code", flush=True)
                return

            # Get original language from task metadata or git_url filename
            original_language = "python"  # Default
            if task_obj:
                task_metadata = task_obj.get("metadata", {}) or {}
                original_language = task_metadata.get("language", "python")

            # Create regeneration prompt for Requirements Engineer
            regeneration_prompt = f"""I need you to regenerate the code for a deployment task that failed with a syntax error.

ORIGINAL TASK:
{task_description}

SYNTAX ERROR FROM DEPLOYMENT:
{syntax_error}

ORIGINAL CODE LOCATION:
{original_git_url}

LANGUAGE: {original_language}

Please analyze the original code, fix the syntax error, and generate corrected code in {original_language}. The code will be deployed as a web application.

After you provide the corrected code, it will go through the Implementation Engineer and then be redeployed by the DevOps Engineer.

Please generate the complete, corrected code with proper syntax in {original_language}."""

            # Create a new sub-task for Requirements Engineer
            regeneration_task_id = f"{task_id}-regenerate"

            # Store the regeneration task
            self.task_storage.create_task(
                task_id=regeneration_task_id,
                task_description=regeneration_prompt,
                priority="high",
                assigned_to="requirements-engineer",
                metadata={
                    "parent_task_id": task_id,
                    "regeneration_type": "python_syntax_fix",
                    "original_git_url": original_git_url,
                    "syntax_error": syntax_error,
                    "workflow_sequence": workflow_sequence,
                    "retry_attempt": 1
                }
            )

            print(f"✅ Created regeneration task: {regeneration_task_id}", flush=True)

            # Update the original task status to reflect regeneration in progress
            try:
                import json
                task = self.task_storage.get_task(task_id)
                if task:
                    status_history = task.get("status_history", [])
                    if isinstance(status_history, str):
                        status_history = json.loads(status_history)

                    status_history_entry = {
                        "status": "regeneration_in_progress",
                        "timestamp": time.time(),
                        "reason": f"Python syntax error detected - code regeneration requested: {syntax_error[:100]}..."
                    }
                    status_history.append(status_history_entry)

                    cursor = self.task_storage.connection.cursor()
                    cursor.execute(
                        "UPDATE task_registry SET status = %s, status_history = %s WHERE task_id = %s",
                        ("regeneration_in_progress", json.dumps(status_history), task_id)
                    )
                    self.task_storage.connection.commit()
                    cursor.close()
                    print(f"✅ Updated task {task_id} status to regeneration_in_progress")
            except Exception as e:
                print(f"⚠️  Could not update task status: {e}")

            # Forward the regeneration task to Requirements Engineer
            requirements_endpoint = self.routing_engine.get_agent_endpoint("requirements-engineer")
            if requirements_endpoint:
                print(f"📤 Forwarding regeneration task to Requirements Engineer at {requirements_endpoint}", flush=True)

                forward_result = self._forward_task_to_agent(
                    regeneration_task_id,
                    regeneration_prompt,
                    "requirements-engineer",
                    "vibe_code_async",
                    "high",
                    None,
                    {"regeneration_context": True, "parent_task_id": task_id}
                )

                if forward_result.get("success"):
                    print(f"✅ Regeneration task forwarded to Requirements Engineer", flush=True)

                    # If async, start polling for the result
                    async_task_id = forward_result.get("response", {}).get("result", {}).get("taskId")
                    if async_task_id:
                        print(f"⏳ Starting polling for regeneration task result: {async_task_id}", flush=True)

                        def regeneration_poller():
                            """Background thread to poll for regeneration result"""
                            try:
                                # Poll for the regenerated code
                                regenerated_result = self._poll_async_task_result(
                                    requirements_endpoint,
                                    async_task_id,
                                    max_retries=360
                                )

                                if regenerated_result and regenerated_result.get("git_url"):
                                    print(f"✅ Regenerated code available at: {regenerated_result['git_url']}", flush=True)

                                    # Update parent task with new git_url
                                    self.task_storage.update_task_with_git_url(
                                        task_id,
                                        regenerated_result["git_url"],
                                        None  # Will be redeployed in next step
                                    )

                                    # Trigger new workflow with regenerated code
                                    # Re-forward to Implementation Engineer for processing
                                    print(f"🔄 Forwarding regenerated code to Implementation Engineer", flush=True)

                                    # Get original language from task metadata
                                    original_language = "python"
                                    task_obj = self.task_storage.get_task(task_id)
                                    if task_obj:
                                        task_metadata = task_obj.get("metadata", {}) or {}
                                        original_language = task_metadata.get("language", "python")

                                    implementation_prompt = f"""A previous deployment attempt failed with a syntax error. The Requirements Engineer has now regenerated the code with the fix.

PARENT TASK: {task_description}

REGENERATED CODE LOCATION: {regenerated_result['git_url']}

LANGUAGE: {original_language}

Please implement this corrected code in {original_language} and prepare it for deployment. After implementation, the DevOps Engineer will redeploy the application."""

                                    implementation_task_id = f"{task_id}-implement"
                                    self.task_storage.create_task(
                                        task_id=implementation_task_id,
                                        task_description=implementation_prompt,
                                        priority="high",
                                        assigned_to="implementation-engineer",
                                        metadata={
                                            "parent_task_id": task_id,
                                            "regeneration_workflow": True,
                                            "git_url": regenerated_result["git_url"]
                                        }
                                    )

                                    implementation_endpoint = self.routing_engine.get_agent_endpoint("implementation-engineer")
                                    if implementation_endpoint:
                                        self._forward_task_to_agent(
                                            implementation_task_id,
                                            implementation_prompt,
                                            "implementation-engineer",
                                            "vibe_code_async",
                                            "high",
                                            None,
                                            {"regeneration_workflow": True, "parent_task_id": task_id}
                                        )

                                        # Update parent task status
                                        try:
                                            import json
                                            cursor = self.task_storage.connection.cursor()
                                            cursor.execute(
                                                "UPDATE task_registry SET status = %s WHERE task_id = %s",
                                                ("in_progress", task_id)
                                            )
                                            self.task_storage.connection.commit()
                                            cursor.close()
                                        except Exception as e:
                                            print(f"⚠️  Could not update parent task status: {e}")

                                else:
                                    print(f"⚠️  Regeneration task completed but no code generated", flush=True)

                            except Exception as e:
                                print(f"❌ Error in regeneration poller: {e}", flush=True)

                        import threading
                        threading.Thread(target=regeneration_poller, daemon=True).start()
                else:
                    print(f"❌ Failed to forward regeneration task: {forward_result.get('error')}", flush=True)
            else:
                print(f"❌ Could not find Requirements Engineer endpoint", flush=True)

        except Exception as e:
            print(f"❌ Error triggering code regeneration: {e}", flush=True)
            import traceback
            traceback.print_exc()

    def _recover_git_url(self, task_id):
        """Self-heal: the coder pushes results/<task_id> before the pipeline
        records git_url, so an interrupted task's tree may exist anyway. Probe
        the results repo and adopt the tree if found."""
        import subprocess
        repo = "/tmp/mcp-vibe-coding-git/repo"
        url = results_repo_url()
        try:
            if not os.path.isdir(os.path.join(repo, ".git")):
                subprocess.run(["git", "clone", "-q", "--filter=blob:none",
                                "--no-checkout", url, repo],
                               capture_output=True, timeout=300)
            else:
                subprocess.run(["git", "-C", repo, "fetch", "-q", "origin"],
                               capture_output=True, timeout=300)
            r = subprocess.run(["git", "-C", repo, "ls-tree", "--name-only",
                                "origin/main", f"results/{task_id}/"],
                               capture_output=True, text=True, timeout=60)
            if r.stdout.strip():
                tree = f"{url[:-4]}/tree/main/results/{task_id}"
                self._merge_metadata(task_id, {"git_url": tree, "path": tree,
                                               "storage_type": "git"})
                self._log_activity(task_id, "git_url_recovered", agent="it-lead",
                                   detail=f"adopted results/{task_id} from results repo")
                print(f"🩹 git_url recovered for {task_id}", flush=True)
                return tree
        except Exception as e:
            print(f"⚠️ git_url recovery probe failed for {task_id}: {e}", flush=True)
            self._log_activity(task_id, "git_url_probe_failed", agent="it-lead",
                               detail=f"артефакт не найден в results-репозитории: {str(e)[:100]}")
        return None

    def _trigger_rework_workflow(self, task_id: str, issue_description: str, additional_comments: str, priority: str = "medium"):
        """
        Trigger rework workflow when a task in 'done' status is found to have issues.

        This method:
        1. Updates the original task status to 'needs_revision'
        2. Creates a new sub-task for Implementation Engineer (and optionally Code Reviewer)
        3. Sets up a new workflow based on whether Code Reviewer is needed

        Args:
            task_id: Original task identifier
            issue_description: Description of the issue(s) found
            additional_comments: Optional additional comments from the user
            priority: Priority for the rework task
        """
        self._reclaim_slot(task_id)
        # prerequisites apply to reworks too (self-heal and manual rework both
        # come through here): a task waiting on another must not be rebuilt
        try:
            _, _md = self._md_of(task_id)
            pending = self._prereq_pending(task_id, _md)
            if pending:
                self._update_task_status(task_id, "blocked",
                                         "ждёт завершения: " + ", ".join(pending))
                self._log_activity(task_id, "prereq_pending", agent="it-lead",
                                   detail="rework отложен, пока не done: "
                                          + ", ".join(pending))
                return
        except Exception as e:
            print(f"⚠️ prereq check in rework failed for {task_id}: {e}", flush=True)
        try:
            print(f"🔄 Starting rework workflow for task {task_id}", flush=True)
            print(f"   Issue: {issue_description[:100]}...", flush=True)

            # Get original task details
            task_obj = self.task_storage.get_task(task_id)
            if not task_obj:
                print(f"❌ Task not found: {task_id}", flush=True)
                return
            if task_obj.get("status") in ("in_progress", "review", "rework_in_progress",
                                           "awaiting_input"):
                print(f"⛔ rework rejected: {task_id} already active "
                      f"(status={task_obj.get('status')})", flush=True)
                self._log_activity(task_id, "rework_rejected", agent="it-lead",
                                   detail=f"active pipeline status={task_obj.get('status')}")
                return

            # Get original task description and metadata
            original_description = task_obj.get("description", "")
            metadata = task_obj.get("metadata", {}) or {}
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except Exception:
                    metadata = {}
            if not metadata.get("git_url"):
                recovered = self._recover_git_url(task_id)
                if recovered:
                    metadata["git_url"] = recovered
                else:
                    print(f"⛔ rework rejected: {task_id} has no artifact tree (git_url)", flush=True)
                    self._log_activity(task_id, "rework_rejected", agent="it-lead",
                                       detail="no git_url - nothing to fix in place")
                    return

            # Check if code review is needed based on issue type
            # Issues related to code quality, architecture, or patterns suggest needing review
            needs_code_review = any(keyword in issue_description.lower() for keyword in [
                "code quality", "architecture", "design pattern", "best practices",
                "refactor", "structure", "organization", "maintainability"
            ])

            # Create rework prompt
            if needs_code_review:
                rework_prompt = f"""I need you to implement corrected code for a task that was deployed but has issues.

ORIGINAL TASK:
{original_description}

ISSUES FOUND:
{issue_description}

ADDITIONAL COMMENTS:
{additional_comments}

LANGUAGE: {metadata.get('language', 'python')}

ORIGINAL CODE LOCATION: {metadata.get('git_url', metadata.get('result_reference', {}).get('path', 'N/A'))}

IMPORTANT: Please review the original code and address all the issues mentioned above. Ensure:
1. The code quality issues are fixed
2. The architecture/design problems are addressed
3. The solution follows best practices for {metadata.get('language', 'python')}

After you provide the corrected code, it will go through the Code Reviewer and then be redeployed by the DevOps Engineer.

Please generate the complete, corrected code with proper {metadata.get('language', 'python')} syntax."""
            else:
                rework_prompt = f"""I need you to implement corrected code for a task that was deployed but has issues.

ORIGINAL TASK:
{original_description}

ISSUES FOUND:
{issue_description}

ADDITIONAL COMMENTS:
{additional_comments}

LANGUAGE: {metadata.get('language', 'python')}

ORIGINAL CODE LOCATION: {metadata.get('git_url', metadata.get('result_reference', {}).get('path', 'N/A'))}

Please analyze the original code, fix all the issues mentioned above, and generate corrected code in {metadata.get('language', 'python')}.

After you provide the corrected code, it will be deployed by the DevOps Engineer.

Please generate the complete, corrected code with proper {metadata.get('language', 'python')} syntax."""

            # Rework is an operation ON THE SAME TASK ROW (no second task):
            # the parent flips to rework_in_progress and one thread runs the
            # fix-build + full gate sequence under the parent's own id.
            # (The old <task>-rework sub-task raced for the same deploy route
            # and split git_url ownership - postmortem task-1794842620157.)
            self._log_activity(task_id, "rework_requested", agent="it-lead",
                               detail=issue_description[:150])
            self._merge_metadata(task_id, {
                "rework_issue_description": issue_description,
                "rework_additional_comments": additional_comments,
                "original_git_url": metadata.get("git_url")})
            try:
                # P11: through _update_task_status — rework now lands in
                # status_history (raw SQL bypassed it; P1 made the write safe).
                self._update_task_status(task_id, "rework_in_progress",
                                         issue_description[:150], force=True)
            except Exception as e:
                print(f"⚠️  Could not update task status: {e}")

            import threading
            # rework must not invent a deploy for tasks that never had one
            want_deploy = bool(metadata.get("deployment_url")) or \
                self._md_flag(metadata, "deploy_after_implementation")
            threading.Thread(target=self._execute_rework_plan,
                             args=(task_id, rework_prompt, metadata.get("git_url"),
                                   want_deploy),
                             daemon=True).start()

        except Exception as e:
            print(f"❌ Error triggering rework workflow: {e}", flush=True)
            try:
                self._log_activity(task_id, "rework_failed", agent="it-lead",
                                   detail=f"не удалось запустить доработку: {str(e)[:150]}")
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:7569: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            import traceback
            traceback.print_exc()

    def cancel_task(self, task_id: str) -> Dict[str, Any]:
        """Operator stop: mark an active task cancelled and abort the coder's
        opencode build session if one is running. Unwinding pipeline threads
        cannot overwrite 'cancelled' (see _update_task_status guard)."""
        if not self.task_storage:
            return {"success": False, "error": "no task storage"}
        task_obj = self.task_storage.get_task(task_id)
        if not task_obj:
            return {"success": False, "error": f"task not found: {task_id}"}
        status = task_obj.get("status", "")
        if status in ("cancelled",):
            return {"success": True, "already": True, "status": status}
        if status not in ("submitted", "in_progress", "review", "awaiting_input",
                          "rework_in_progress", "needs_revision"):
            return {"success": False,
                    "error": f"task is {status}; nothing to cancel"}
        self._update_task_status(task_id, "cancelled", "cancelled by operator",
                                 force=True)
        self._log_activity(task_id, "cancelled", agent="it-lead",
                           detail=f"operator cancel (was {status})")
        # Extinguish pending questions with the task: the bell must not show
        # forms of a cancelled task - a human clicking one used to wake the
        # planner and re-raise fresh clarifications on a dead task.
        try:
            _, md = self._md_of(task_id)
            cl = md.get("clarifications") or []
            n = 0
            for c in cl:
                if c.get("status") == "pending":
                    c["status"] = "cancelled"
                    c["answer"] = "задача отменена"
                    c["answered_at"] = time.time()
                    n += 1
            if n:
                self._merge_metadata(task_id, {"clarifications": cl})
                self._log_activity(task_id, "clarifications_cancelled", agent="it-lead",
                                   detail=f"погашено pending-уточнений: {n}")
        except Exception as e:
            print(f"⚠️ cancel_task {task_id}: clarifications not extinguished: {e}",
                  flush=True)
        aborted = False
        try:
            ep = self.routing_engine.get_agent_endpoint("implementation-engineer")
            ep = ep.replace("0.0.0.0", "127.0.0.1")
            r = requests.post(ep, json={
                "jsonrpc": "2.0", "id": f"cancel-{task_id}", "method": "tools/call",
                "params": {"name": "abort_build", "arguments": {"task_id": task_id}}},
                timeout=30)
            body = r.json().get("result", {})
            if isinstance(body, dict) and isinstance(body.get("result"), dict):
                body = body["result"]
            aborted = bool(isinstance(body, dict) and body.get("success"))
        except Exception as e:
            print(f"cancel_task {task_id}: session abort not confirmed ({e})", flush=True)
            self._log_activity(task_id, "cancel_unconfirmed", agent="it-lead",
                               detail=f"сессия сборки могла остаться живой: {str(e)[:100]}")
        return {"success": True, "task_id": task_id, "status": "cancelled",
                "session_aborted": aborted}

    def _failure_brief(self, task_id: str) -> str:
        """Last failure evidence from the activity log, so a restart tells the
        coder WHY the previous run died (deploy errors in particular happen
        after the coder's session is gone - without this it retries blind)."""
        try:
            task = self.task_storage.get_task(task_id) or {}
            acts = task.get("activity") or []
            if isinstance(acts, str):
                acts = json.loads(acts)
            notes = []
            for a in reversed(acts if isinstance(acts, list) else []):
                if not isinstance(a, dict):
                    continue
                ev = str(a.get("event", ""))
                d = str(a.get("detail") or "")[:300]
                if ev in ("build_failed", "rework_failed") or \
                   (ev in ("deploy_done", "deploy") and "error" in d.lower()) or \
                   (ev in ("qa_gate", "security_gate") and "fail" in d.lower()):
                    notes.append(f"{ev}: {d}")
                if len(notes) >= 3:
                    break
            return " | ".join(reversed(notes))
        except Exception:
            return ""

    def restart_task(self, task_id: str, from_step: str = "auto") -> Dict[str, Any]:
        """Restart a failed/stale task from a sensible step instead of redoing
        everything. from_step:
          auto   - infer from artifacts (git_url/workspace) and last activity
          build  - rerun the coder: resume a live opencode workspace if present,
                   else rebuild from the existing artifact tree (rework mode)
          gates  - rerun QA/security/docs on the existing artifact (no build)
          deploy - rerun only the devops deployment of the existing artifact
        Runs in a background thread; returns immediately with the chosen step.

        A restart is NOT a slot bypass: it enters the same queued_slot queue as
        every other pipeline entry point. The slot held by this task's own
        zombie run is reclaimed only AFTER the restart is accepted - reclaiming
        before validation used to free a live build's permit on a rejected
        restart, and two builds then ran at MAX_CONCURRENT_TASKS=1."""
        if not self.task_storage:
            return {"success": False, "error": "no task storage"}
        task_obj = self.task_storage.get_task(task_id)
        if not task_obj:
            return {"success": False, "error": f"task not found: {task_id}"}
        status = task_obj.get("status", "")
        if status in ("submitted", "in_progress", "review", "rework_in_progress",
                      "awaiting_input"):
            return {"success": False,
                    "error": f"task is {status}; restart applies to "
                             "failed/needs_revision/cancelled/done"}
        if from_step == "finalize":
            # P3∩P5: resume a platform-stopped task at finalization only
            # (no build, no gates — the tree already passed them). Missing
            # workspace => honest fallback to auto, never a silent entry.
            _t, _md = self._md_of(task_id)
            import os as _os
            ws = os.path.join(tempfile.gettempdir(), "oc-builds", str(task_id))
            if not (_md.get("git_url") and _os.path.isdir(ws)):
                from_step = "auto"
            else:
                def _fin():
                    try:
                        with self._task_slot(task_id):
                            if not self._sync_product_mirror(task_id, _md):
                                self._generate_docs(task_id)
                                self._update_task_status(
                                    task_id, "done",
                                    "finalize after unstick (build/гейты не "
                                    "перепрогонялись)")
                    except SlotRefused as _sil_e:  # P11: silent swallow made visible
                        print(f"⚠️ except-pass task_assignment.py:7703: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
                    except Exception as _fe:
                        self._update_task_status(task_id, "needs_revision",
                                                 f"finalize failed: {str(_fe)[:200]}")
                threading.Thread(target=_fin, daemon=True).start()
                return {"success": True, "restarted_from": "finalize",
                        "artifact": _md.get("git_url"), "workspace": True}
        if from_step not in ("auto", "build", "gates", "deploy"):
            return {"success": False, "error": f"unknown from_step: {from_step}"}
        metadata = task_obj.get("metadata", {}) or {}
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except Exception:
                metadata = {}
        git_url = (metadata.get("git_url") or "").strip() or \
                  (self._recover_git_url(task_id) or "")
        desc = task_obj.get("description", "")
        want_deploy = bool(metadata.get("deploy_after_implementation"))
        ws = Path(tempfile.gettempdir()) / "oc-builds" / task_id

        if from_step == "auto":
            # last activity event tells where it died; fall back to artifacts
            last_ev = ""
            try:
                acts = task_obj.get("activity") or task_obj.get("activity_log") or []
                for a in reversed(acts if isinstance(acts, list) else []):
                    ev = a.get("event") if isinstance(a, dict) else str(a)
                    if ev and ev not in ("restarted",):
                        last_ev = str(ev)
                        break
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:7735: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            if last_ev.startswith("deploy") and git_url:
                from_step = "deploy"
            elif last_ev.startswith(("qa_", "security_", "docs", "gate")) and git_url:
                from_step = "gates"
            elif git_url and not ws.exists():
                from_step = "gates"
            else:
                from_step = "build"

        if from_step == "build" and not git_url and not ws.exists():
            return {"success": False,
                    "error": "nothing to restart from: no artifact tree and no "
                             "opencode workspace - resubmit the task instead"}
        if from_step in ("gates", "deploy") and not git_url:
            return {"success": False,
                    "error": f"cannot restart from {from_step}: task has no "
                             "artifact (git_url) - restart from build instead"}

        # accepted: only now this run supersedes its own zombie predecessor,
        # then it enters the shared queue honestly ('queued' until a slot is
        # granted; in_progress is set inside the slot, not before the wait)
        self._reclaim_slot(task_id)
        self._update_task_status(task_id, "queued",
                                 f"restart from {from_step}: жду слот",
                                 metadata={"auto_retry": None}, force=True)
        self._log_activity(task_id, "restarted", agent="it-lead",
                           detail=f"from_step={from_step} git_url={'yes' if git_url else 'no'} "
                                  f"workspace={'yes' if ws.exists() else 'no'}")
        # tell the retry WHY the previous run died - deploy/gate failures happen
        # after the coder session ends, so without this it repeats the same mistake
        brief = self._failure_brief(task_id)

        def _run():
            try:
                # B2: _run executes INSIDE the acquired slot (_with_slot wraps
                # it), so the honest status here is in_progress, not queued —
                # the old queued-write made a running restart look like it was
                # still waiting for a slot (observed on task-aichat-v3-001).
                # Rollback on failure: every except path below sets a terminal
                # status (failed/needs_revision), and the slot is released by
                # _with_slot's finally.
                self._update_task_status(task_id, "in_progress",
                                         f"перезапуск: {from_step}", force=True)
                if from_step == "build":
                    if ws.exists():
                        # a resumed workspace carries the tree cloned when the
                        # build FIRST started; if the product moved meanwhile,
                        # the PR will be stale (seen: PR #24 deleted 43 pinned
                        # deps because its base predated a same-day merge).
                        # Compare the recorded seed commit with the remote tip
                        # and re-seed from the current main instead of resuming.
                        try:
                            _repo, _sha = (ws / ".build-base").read_text().split()[:2]
                        except Exception:
                            _repo = _sha = ""
                        if _repo and _sha:
                            try:
                                import subprocess as _bsp
                                ls = _bsp.run(["git", "ls-remote", _repo, "HEAD"],
                                              capture_output=True, text=True,
                                              timeout=60)
                                cur = (ls.stdout or "").split()
                                cur_sha = cur[0] if ls.returncode == 0 and cur else ""
                            except Exception:
                                cur_sha = ""
                            # binary tasks are exempt from re-seeding: the
                            # deliverable IS a built file inside the workspace
                            # (an APK that took 10 minutes to compile must not
                            # be thrown away because the repo tip moved; the
                            # PR rebase gate still guards the code part)
                            if (self._md_value(metadata, "artifact_kind") or "") == "binary":
                                _repo = ""
                            if _repo and _sha and cur_sha and cur_sha != _sha:
                                self._log_activity(
                                    task_id, "build_stale_base", agent="it-lead",
                                    detail=f"воркспейс посеян с {_sha[:8]}, в продукте "
                                           f"уже {cur_sha[:8]} — пересев из актуального "
                                           "main вместо resume (иначе PR понесёт "
                                           "устаревшие версии файлов)")
                                ep2 = self.routing_engine.get_agent_endpoint(
                                    "implementation-engineer").replace("0.0.0.0", "127.0.0.1")
                                git2, why2, err2 = self._build_via_opencode(
                                    task_id,
                                    "RETRY after a failed run on a STALE base: the "
                                    "workspace was re-seeded from the current product "
                                    "main." + (f" Previous failure: {brief}." if brief else "")
                                    + " Finish the original request against this tree.",
                                    [], ep2, metadata, base_tree=_repo)
                                if git2:
                                    self._merge_metadata(task_id, {"git_url": git2})
                                    self._execute_multifile_plan(
                                        task_id, desc, [], metadata=metadata,
                                        prebuilt_git_url=git2)
                                    return
                                self._update_task_status(
                                    task_id, "failed",
                                    f"restart(build/reseed) failed: "
                                    f"{str(err2 or why2)[:300]}")
                                return
                        # live workspace: resume the SAME opencode session
                        try:
                            ep = self.routing_engine.get_agent_endpoint(
                                "implementation-engineer").replace("0.0.0.0", "127.0.0.1")
                            # clear a stuck session from the interrupted run: serve
                            # queues prompts behind a phantom-busy session and never
                            # runs them silently. The workspace is the source of truth
                            # and the RETRY prompt is self-contained, so a fresh
                            # session over the same workspace is the correct restart.
                            try:
                                requests.post(ep, json={
                                    "jsonrpc": "2.0", "id": f"abort-{task_id}",
                                    "method": "tools/call", "params": {
                                        "name": "abort_build",
                                        "arguments": {"task_id": task_id}}}, timeout=30)
                            except Exception as _sil_e:  # P11: silent swallow made visible
                                print(f"⚠️ except-pass task_assignment.py:7851: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
                            # same observability as _build_via_opencode: a start
                            # event + the SSE watcher streaming agent_step entries,
                            # otherwise the history looks dead for the whole build
                            self._log_activity(task_id, "build_project",
                                               agent="implementation-engineer",
                                               detail="opencode session resumed (restart from build)")
                            sid = f"ses-build-{task_id}"
                            stop = threading.Event()
                            beat = {}
                            watcher = threading.Thread(
                                target=self._watch_session,
                                args=(task_id, sid, stop),
                                kwargs={"beat": beat}, daemon=True)
                            watcher.start()
                            threading.Thread(
                                target=self._silence_watchdog,
                                args=(task_id, stop, beat), daemon=True).start()
                            threading.Event().wait(3)  # let the SSE stream connect
                            try:
                                r = requests.post(ep, json={
                                    "jsonrpc": "2.0", "id": f"restart-{task_id}",
                                    "method": "tools/call", "params": {
                                        "name": "resume_build", "arguments": {
                                            "task_id": task_id,
                                            "message": ("RETRY after a failed run."
                                                        + (f" Previous failure from the pipeline "
                                                           f"history: {brief}." if brief else "")
                                                        + " Inspect the current workspace state, "
                                                        "fix the ROOT CAUSE of that failure "
                                                        "(do not just re-run the same steps), "
                                                        "verify, and finish the build.")}}},
                                    timeout=3600)
                            finally:
                                stop.set()
                            out = r.json().get("result", {})
                            if isinstance(out, dict) and isinstance(out.get("result"), dict):
                                out = out["result"]
                            if isinstance(out, dict) and out.get("success") and out.get("git_url"):
                                git = out["git_url"]
                                self._merge_metadata(task_id, {"git_url": git})
                                self._execute_multifile_plan(
                                    task_id, desc, [], metadata=metadata,
                                    prebuilt_git_url=git)
                                return
                            self._update_task_status(
                                task_id, "failed",
                                f"restart(build/resume) failed: "
                                f"{str(out.get('error') if isinstance(out, dict) else out)[:300]}")
                            return
                        except Exception as e:
                            self._update_task_status(
                                task_id, "failed", f"restart(build/resume) error: {str(e)[:300]}")
                            return
                    # no live workspace but artifact exists: rework-style rebuild
                    self._execute_rework_plan(
                        task_id,
                        "RETRY after a failed run." + (f" Previous failure from the "
                        f"pipeline history: {brief}." if brief else "") +
                        " Re-verify the existing tree, fix the ROOT CAUSE of that "
                        "failure, and complete the gates.",
                        git_url, want_deploy=want_deploy)
                elif from_step == "gates":
                    self._execute_multifile_plan(task_id, desc, [],
                                                 metadata=metadata,
                                                 prebuilt_git_url=git_url)
                elif from_step == "deploy":
                    self._product_env_guard(task_id, metadata)
                    res = self._deploy_multifile(task_id, git_url,
                                                 env_file=self._product_env_file(task_id, metadata),
                                                 product_id=self._pid_from(metadata))
                    if isinstance(res, dict) and res.get("error"):
                        self._update_task_status(task_id, "failed",
                                                 f"restart(deploy) failed: {str(res['error'])[:300]}")
                    else:
                        # devops already gated the container (running, no restart
                        # loops) before returning: a product task reclaims its
                        # stable alias and retires the container this replaced.
                        stable = self._promote_product_alias(task_id, res, metadata)
                        if stable:
                            self._merge_metadata(task_id, {"deployment_url": stable})
                        self._log_activity(task_id, "deploy_restarted_done",
                                           agent="devops-engineer", detail=str(res)[:200])
                        self._update_task_status(task_id, "done", "redeployed on restart")
            except Exception as e:
                self._update_task_status(task_id, "failed",
                                         f"restart error: {type(e).__name__}: {str(e)[:300]}")

        # guarded so a superseded/starved exit is logged honestly instead of
        # killing the thread in silence (or marking the task failed)
        threading.Thread(target=self._guard,
                         args=(task_id, self._with_slot, task_id, _run),
                         daemon=True, name=f"restart:{task_id}").start()
        return {"success": True, "task_id": task_id, "restarted_from": from_step,
                "artifact": bool(git_url), "workspace": ws.exists()}

    def _execute_rework_plan(self, task_id, rework_prompt, base_git_url, want_deploy=True):
        """B10: rework used to run OUTSIDE the pipeline slot - two heavy builds
        raced despite MAX_CONCURRENT_TASKS=1 (observed 16.12: rework + a fresh
        task building simultaneously). _task_slot's contract says every build
        path funnels through it; rework now honors that. Both call sites
        (rework thread, restart-style rebuild) are outside any slot, so the
        wrapper cannot double-acquire."""
        with self._task_slot(task_id):
            self._execute_rework_plan_inner(task_id, rework_prompt,
                                            base_git_url, want_deploy)

    def _execute_rework_plan_inner(self, task_id, rework_prompt, base_git_url, want_deploy=True):
        """In-place rework: fix the existing artifact tree (or rebuild from the
        task text when no tree is recorded), then run the standard gate
        sequence under the same task id. want_deploy must mirror the ORIGINAL
        task's nature: a component/library rework has nothing to deploy and a
        forced deploy would fail the health gate (postmortem
        task-1794919400099: Langflow component, container had no server).
        The stale run contract is invalidated: the tree is about to
        change and the old launch command must not be reused."""
        try:
            try:
                coder_endpoint = self.routing_engine.get_agent_endpoint("implementation-engineer")
            except Exception:
                coder_endpoint = None
            if not coder_endpoint:
                self._update_task_status(task_id, "needs_revision",
                                         "rework failed: implementation-engineer unavailable")
                return
            coder_endpoint = coder_endpoint.replace("0.0.0.0", "127.0.0.1")
            # P8: rework may change what the deliverable IS — recompute the
            # kind from the current task text instead of inheriting it.
            try:
                _t = self.task_storage.get_task(task_id) or {}
                self._merge_metadata(task_id, {"artifact_kind":
                    self._resolve_artifact_kind(_t.get("description") or "", None)})
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:7972: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            self._invalidate_qa_contract(task_id)
            self._log_activity(task_id, "contract_invalidated", agent="it-lead",
                               detail="stale run contract dropped before rework")
            if base_git_url:
                git_url, _why, _berr = self._build_via_opencode(
                    task_id, rework_prompt, [],
                    coder_endpoint, {}, base_tree=base_git_url)
                if not git_url:
                    self._update_task_status(task_id, "needs_revision",
                                             "rework failed: fix build error")
                    return
                manifest = []
            else:
                git_url, manifest = None, self._gated_manifest_synth()
            wf = ["implementation-engineer", "qa-engineer"]
            if want_deploy:
                wf.append("devops-engineer")
            self._execute_multifile_plan(
                task_id, rework_prompt, manifest,
                llm_plan={"workflow_sequence": wf},
                metadata={"deploy_after_implementation": bool(want_deploy)},
                route="gated", prebuilt_git_url=git_url)
            sub = self.task_storage.get_task(task_id) or {}
            self._log_activity(task_id,
                               "rework_done" if sub.get("status") == "done" else "rework_failed",
                               agent="it-lead", detail=f"status={sub.get('status')}")
        except Exception as e:
            print(f"❌ rework plan error: {e}", flush=True)
            try:
                self._update_task_status(task_id, "needs_revision",
                                         f"rework error: {str(e)[:200]}")
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_assignment.py:8005: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        # M6: if this was a self-fix and the rework died (gate fail / error),
        # close the selffix row too - otherwise it hangs in 'fixing' forever
        try:
            fin = self.task_storage.get_task(task_id) or {}
            if fin.get("status") not in ("done", "review"):
                from . import self_fix
                with self.task_storage.connection.cursor() as c:
                    c.execute("SELECT 1 FROM task_registry WHERE task_id=%s "
                              "AND metadata->>'selffix_area' IS NOT NULL", (task_id,))
                    if c.fetchone():
                        self_fix.fail(self.task_storage.connection, task_id,
                                      fin.get("status_reason") or fin.get("status"))
                        self._log_activity(task_id, "selffix_failed", agent="it-lead",
                                           detail=str(fin.get("status"))[:150])
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_assignment.py:8021: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")

    def _forward_to_code_reviewer(self, parent_task_id: str, code_git_url: str, original_prompt: str):
        """Forward code to Code Reviewer for review before deployment.

        The Code Reviewer functionality is implemented within the IT Lead server itself,
        so this method creates a review task that will be processed internally using
        the review_code tool.
        """
        try:
            print(f"📋 Forwarding code to Code Reviewer for task {parent_task_id}", flush=True)

            code_review_prompt = f"""Please review the following code for quality, architecture, and best practices.

PARENT TASK:
{original_prompt}

CODE LOCATION: {code_git_url}

Please analyze:
1. Code quality and readability
2. Architecture and design patterns
3. Best practices and conventions
4. Potential bugs or issues
5. Performance considerations

Return your findings and any recommended improvements."""

            # Create review task in the IT Lead server's task storage
            # This task will be processed internally by the IT Lead's review_code tool
            review_task_id = f"{parent_task_id}-review"
            self.task_storage.create_task(
                task_id=review_task_id,
                task_description=code_review_prompt,
                priority="high",
                assigned_to="code-reviewer",
                metadata={
                    "parent_task_id": parent_task_id,
                    "review_type": "code_quality",
                    "code_location": code_git_url,
                    "tool_call": "review_code",  # Tags it for internal processing by IT Lead
                    "is_code_review": True
                }
            )

            print(f"✅ Created code review task {review_task_id} for parent task {parent_task_id}", flush=True)

        except Exception as e:
            print(f"❌ Error forwarding to Code Reviewer: {e}", flush=True)


def _wake_marker_tasks_shim(self):
    """P5/R13: after an unstick the CODE wakes marker tasks — step chosen
    by status (wake_step_for), never by the human."""
    from .platform_health import wake_step_for
    try:
        with self.task_storage.connection.cursor() as c:
            c.execute("SELECT task_id, status FROM task_registry "
                      "WHERE metadata->>'platform_alert' = 'true' "
                      "AND status NOT IN ('done','failed','cancelled')")
            rows = c.fetchall()
    except Exception:
        return []
    woke = []
    for tid, status in rows:
        step = wake_step_for(status)
        if step:
            self.restart_task(tid, from_step=step)
            woke.append((tid, step))
    return woke


TaskAssignmentManager._wake_marker_tasks = _wake_marker_tasks_shim
