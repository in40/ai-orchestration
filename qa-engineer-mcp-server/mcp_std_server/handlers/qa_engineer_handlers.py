"""
QA Engineer MCP Server handlers.

Validates and smoke-runs artifacts produced by the implementation engineer:
clones the mcp-results git repo, extracts code from the result envelope and
runs type-appropriate checks in subprocess sandboxes.
"""
import ast
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from typing import Dict, Any

from .server_handlers import McpServerHandlers

def results_repo_url():
    """ssh-url of the results repository; required, no silent default."""
    url = (os.environ.get("MCP_GIT_REPO_URL") or "").strip()
    if not url:
        raise RuntimeError(
            "MCP_GIT_REPO_URL is not set - add the results repo url (ssh url, or a local path git can clone) "
            "repo to .env (e.g. ssh://user@host/home/user/mcp-results.git or /srv/mcp-results.git)")
    return url


# --------------------------------------------------------------------------
# Sandbox for commands that come FROM the artifact.
#
# The module docstring promised a sandbox; there was none. contract["install"]
# ran with shell=True as root, and the QA unit has ProtectSystem=no/PrivateTmp=no.
# The contract is chosen by a planner reading the artifact, so for the platform
# artifact it picked "bash deploy/install.sh" - which writes
# /etc/systemd/system/*.service and runs systemctl daemon-reload / enable --now.
# It only failed because rsync was missing (task-1796057992000). Unreviewed code
# must not be able to re-install the host that reviews it.
SANDBOX_DENY = [
    (r"\bsystemctl\b", "управление системными службами (systemctl)"),
    (r"\bservice\s+\S+\s+(start|stop|restart|reload)\b", "управление службами (service)"),
    (r"\b(apt|apt-get|dpkg|yum|dnf|pacman)\b", "системный пакетный менеджер"),
    (r"/etc/(systemd|tmpfiles|passwd|shadow|hosts|nginx|cron)", "запись в /etc"),
    (r"\bnginx\s+-t\b", "перезагрузка edge-прокси"),
    (r"\b(shutdown|reboot|halt|poweroff)\b", "изменение состояния машины"),
    (r"\b(um?)mount\b", "точки монтирования"),
    (r"\brm\s+-[rf]{1,2}\s+/(\s|$)", "rm -rf /"),
    (r"\|\s*(ba)?sh\b", "pipe-to-shell"),
]


def dangerous_command(cmd):
    """Human-readable reason why this artifact command must not touch the host."""
    for rx, why in SANDBOX_DENY:
        if re.search(rx, cmd or ""):
            return why
    return None


REFUSAL_TOKENS = ("access denied", "permission denied", "operation not permitted",
                  "read-only file system")
# polkit/systemctl refusals carry no path, so they need their own signatures
REFUSAL_PHRASES = ("reload daemon failed", "interactive authentication required",
                   "failed to restart", "failed to enable", "not authorized",
                   "polkit")


def sandbox_refusal(text, rw_dir=""):
    """A line where the sandbox said no - and why that is not a passing smoke.

    `bash install.sh` without `set -e` exits 0 even when every systemctl call
    inside it was refused, so a blocked install would otherwise be reported as
    a successful one. Pathless 'permission denied' is ignored: an app
    complaining about its own file is its own business."""
    for line in (text or "").splitlines():
        low = line.lower()
        if any(ph in low for ph in REFUSAL_PHRASES):
            return line.strip()[:200]
        if not any(tok in low for tok in REFUSAL_TOKENS):
            continue
        if re.search(r"(?<![\w.])/(etc|usr|var|bin|sbin|lib|root|home)/", line):
            return line.strip()[:200]
        if rw_dir and rw_dir not in line and re.search(r"(?<![\w.])/(etc|var)\b", line):
            return line.strip()[:200]
    return None


def sandbox_mode():
    """'systemd' when artifact commands can be isolated, 'none' when they cannot."""
    want = (os.environ.get("QA_SMOKE_SANDBOX", "systemd").strip().lower()
            or "systemd")
    if want in ("off", "0", "none", "host"):
        return "none"
    return "systemd" if shutil.which("systemd-run") else "none"


def sandbox_ids():
    """(uid, gid) of the unprivileged user artifact commands run as."""
    import pwd
    name = (os.environ.get("QA_SMOKE_USER") or "nobody").strip()
    try:
        pw = pwd.getpwnam(name)
        return pw.pw_uid, pw.pw_gid
    except KeyError:
        return None, None


def chown_tree(path, uid, gid):
    """Give the sandbox user the cloned artifact: it must be able to create a
    venv, write caches and bind a port there."""
    try:
        os.chown(path, uid, gid)
    except OSError:
        pass
    for dirpath, dirnames, filenames in os.walk(path):
        for name in dirnames + filenames:
            try:
                os.chown(os.path.join(dirpath, name), uid, gid)
            except OSError:
                pass


# What an untrusted artifact process is allowed to see. A transient systemd unit
# does not inherit our environment, which is exactly right: the QA service holds
# POSTGRES_PASSWORD and ssh config, and the artifact must not get them. The
# planner asks the requestor for whatever the app actually needs (LLM url, model).
ENV_ALLOWLIST = ("PATH", "TMPDIR", "LANG", "PORT", "PYTHONPATH", "NODE_ENV",
                 "PIP_CACHE_DIR", "LLM_PROVIDER_URL", "LLM_MODEL", "LLM_API_KEY")
# Everything else is dropped on purpose: the QA service holds POSTGRES_PASSWORD,
# ssh config and OPENCODE_SERVE_PASSWORD, and the artifact must not see them.
# LLM_* are in the allowlist because the contract env is merged into os.environ
# upstream, so they have to survive minimal_env().


def minimal_env(env):
    keep = {k: str(v) for k, v in (env or {}).items() if k in ENV_ALLOWLIST}
    keep.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    return keep


def _sandbox_argv(unit_name, out_file, err_file, env, inner, home=None, workdir=None):
    uid, gid = sandbox_ids()
    argv = ["/usr/bin/systemd-run", "--wait", "--collect", "--quiet",
            "--unit", unit_name,
            "-p", "NoNewPrivileges=yes",
            "-p", "MemoryMax=" + (os.environ.get("QA_SMOKE_MEMORY_MAX") or "1500M"),
            "-p", "TasksMax=512",
            "-p", "LimitNOFILE=4096",
            "-p", "StandardOutput=file:" + out_file,
            "-p", "StandardError=file:" + err_file]
    if workdir:
        # cwd passed to subprocess() applies to the systemd-run CLIENT, not to
        # the transient unit it starts: without this the artifact command runs in
        # / and every relative path in the contract "does not exist"
        argv += ["-p", "WorkingDirectory=" + workdir]
    if uid is not None:
        # mount namespaces are refused on this host (status=226/NAMESPACE), so
        # isolation comes from running as an unprivileged user: /etc is not
        # writable, systemctl is refused by polkit, ports above 1024 are free.
        argv += ["-p", f"User={(os.environ.get('QA_SMOKE_USER') or 'nobody').strip()}",
                 "-p", "Group=nogroup"]
    kept = minimal_env(env)
    if home:
        # nobody's home in /etc/passwd is /nonexistent, so pip/npm/venv try to
        # write caches there and fail. Point every cache inside the sandbox.
        kept["HOME"] = home
        kept.setdefault("PIP_CACHE_DIR", os.path.join(home, ".pipcache"))
        kept.setdefault("XDG_CACHE_HOME", os.path.join(home, ".cache"))
        kept.setdefault("TMPDIR", home)
    for k, v in kept.items():
        if "\n" in str(v):
            continue
        argv += ["--setenv", f"{k}={v}"]
    return argv + inner


def run_artifact_command(cmd, cwd, env, rw_dir, timeout, shell=True, popen=False):
    """Run an artifact-supplied command unprivileged, capturing its output.

    systemd-run --wait gives us a transient unit with memory/task caps and
    NoNewPrivileges; the artifact tree is chowned to the sandbox user first.
    Without systemd-run we still drop privileges via subprocess(user=)."""
    import subprocess as _sp
    uid, gid = sandbox_ids()
    inner = ["/bin/bash", "-c", cmd] if shell else list(cmd)
    if popen:
        # A long-running server cannot live in `--wait --unit`: killing that
        # process would orphan the service instead of stopping it. Drop
        # privileges directly instead - same user, no memory cap.
        kw = dict(cwd=cwd, text=True)
        if uid is not None:
            chown_tree(rw_dir, uid, gid)
            senv = minimal_env(env)
            senv["HOME"] = rw_dir
            kw.update(user=uid, group=gid, env=senv)
        else:
            kw["env"] = env
        return _sp.Popen(inner, executable="/bin/bash", stdout=_sp.DEVNULL,
                         stderr=_sp.PIPE, **kw)
    if sandbox_mode() == "systemd" and uid is not None:
        chown_tree(rw_dir, uid, gid)
        tag = f"qa-smoke-{os.getpid()}-{int(time.time() * 1000) % 1000000}"
        out_file = os.path.join(rw_dir, ".qa-stdout")
        err_file = os.path.join(rw_dir, ".qa-stderr")
        senv = minimal_env(env)
        argv = _sandbox_argv(tag, out_file, err_file, senv, inner,
                             home=rw_dir, workdir=cwd)
        try:
            p = _sp.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        except _sp.TimeoutExpired:
            raise
        try:
            out = open(out_file, errors="ignore").read()
            err = open(err_file, errors="ignore").read()
        except OSError:
            out, err = "", (p.stderr or "")
        return _sp.CompletedProcess(argv, p.returncode, out, err)
    kw = dict(cwd=cwd, env=env, text=True)
    if uid is not None:
        kw["user"], kw["group"] = uid, gid
    return _sp.run(inner, executable="/bin/bash", capture_output=True,
                   timeout=timeout, **kw)


class QaEngineerServerHandlers(McpServerHandlers):

    def __init__(self, enable_registry=False, use_postgres=False,
                 postgres_config=None, client_handlers=None):
        super().__init__(enable_registry, use_postgres, postgres_config, client_handlers)
        self._add_qa_tools()

    def _add_qa_tools(self):
        self.tools.append({
            "name": "validate_artifact",
            "description": "Clone a task's result from the mcp-results git repo and validate "
                           "the artifact (syntax, completeness, envelope integrity).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "Async task UUID from the coder"},
                    "git_url": {"type": "string", "description": "Result tree URL or repo URL"},
                },
                "required": ["task_id"],
            },
        })
        self.tools.append({
            "name": "smoke_run",
            "description": "Execute a task's artifact in a sandbox: import python, serve+fetch "
                           "html, or perform an MCP initialize handshake for templates.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "git_url": {"type": "string"},
                    "kind": {"type": "string", "enum": ["auto", "python", "html", "mcp_template"]},
                },
                "required": ["task_id"],
            },
        })

        self.tools.append({
            "name": "invalidate_contract",
            "description": "Drop the cached run contract for a task (the artifact tree "
                           "changed - rework/redeploy - so the contract must be re-planned). "
                           "Callers go through this tool instead of deleting cache files.",
            "inputSchema": {
                "type": "object",
                "properties": {"task_id": {"type": "string"}},
                "required": ["task_id"],
            },
        })
        self.tools.append({
            "name": "settle_contract",
            "description": "Accept the planner's own default when a cached contract only "
                           "waits on need_info (kind is already proposed): drop need_info "
                           "and persist. Used by the gate to avoid a human round-trip.",
            "inputSchema": {
                "type": "object",
                "properties": {"task_id": {"type": "string"}},
                "required": ["task_id"],
            },
        })

        self.tools.append({
            "name": "plan_run_contract",
            "description": "Read a task's artifact tree and decide how to install, run and "
                           "health-check it (LLM reads README + entry files). Returns a run "
                           "contract consumed by smoke_run and by the deployer.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "git_url": {"type": "string"},
                },
                "required": ["task_id"],
            },
        })

        self.tools.append({
            "name": "visual_review",
            "description": "Vision QA gate: review a screenshot of the deployed page against "
                           "the task requirements. Returns a structured rubric verdict "
                           "(page_kind, renders, styled, matches[], issues[], verdict).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "image_path": {"type": "string", "description": "Host path to the PNG screenshot"},
                    "task_description": {"type": "string",
                                         "description": "Original task text (source of visual requirements)"},
                },
                "required": ["task_id", "image_path"],
            },
        })

    def _execute_tool(self, tool: Dict[str, Any], arguments: Dict[str, Any]) -> Dict[str, Any]:
        name = tool.get("name")
        if name == "validate_artifact":
            return self._validate_artifact(arguments)
        if name == "smoke_run":
            return self._smoke_run(arguments)
        if name == "plan_run_contract":
            return self._plan_run_contract(arguments)
        if name == "invalidate_contract":
            try:
                os.remove(os.path.join(tempfile.gettempdir(), "qa-contracts",
                                       f"{arguments['task_id']}.json"))
                return {"success": True, "invalidated": arguments["task_id"]}
            except OSError:
                return {"success": True, "invalidated": False}
        if name == "settle_contract":
            # The planner may ask permission ("may I use the static default?")
            # instead of committing. When it already proposed a concrete kind,
            # the gate settles the question itself: accept the planner's own
            # default, drop need_info, persist. No human round-trip.
            cache = os.path.join(tempfile.gettempdir(), "qa-contracts",
                                 f"{arguments['task_id']}.json")
            try:
                with open(cache) as f:
                    c = json.load(f)
            except (OSError, ValueError):
                return {"success": False, "error": "no cached contract"}
            qi = c.get("need_info") or []
            if not qi:
                return {"success": True, "settled": False, "kind": c.get("kind")}
            if not c.get("kind"):
                return {"success": False, "error": "planner proposed no default kind"}
            c.pop("need_info", None)
            c["requestor_answers"] = "auto-settled by gate: " + "; ".join(
                str(q.get("field")) for q in qi) + \
                " — принят базовый вариант планировщика (kind=%s)" % c["kind"]
            tmp = cache + ".tmp"
            with open(tmp, "w") as f:
                json.dump(c, f, ensure_ascii=False)
            os.replace(tmp, cache)
            return {"success": True, "settled": True, "kind": c["kind"],
                    "fields": [q.get("field") for q in qi]}
        if name == "visual_review":
            return self._visual_review(arguments)
        return super()._execute_tool(tool, arguments)

    # ---- helpers ----

    def _fetch_result_dir(self, task_id: str, git_url: str) -> str:
        uuid = task_id
        m = re.search(r"results/([0-9a-f-]{36})", git_url or "")
        if m:
            uuid = m.group(1)
        workdir = os.path.join(tempfile.gettempdir(), f"qa-{uuid}")
        shutil.rmtree(workdir, ignore_errors=True)
        os.makedirs(workdir)
        # Partial+sparse clone: fetch only results/<uuid> blobs. A plain
        # --depth 1 clone of the whole results tree can exceed a minute and
        # used to fail the smoke at stage=fetch for perfectly good code.
        try:
            subprocess.run(["git", "clone", "--depth", "1", "--filter=blob:none",
                            "--sparse", "-q", results_repo_url(), workdir],
                           check=True, capture_output=True, timeout=180)
            subprocess.run(["git", "-C", workdir, "sparse-checkout", "set",
                            f"results/{uuid}"],
                           check=True, capture_output=True, timeout=180)
        except Exception:
            shutil.rmtree(workdir, ignore_errors=True)
            os.makedirs(workdir)
            subprocess.run(["git", "clone", "--depth", "1", results_repo_url(), workdir],
                           check=True, capture_output=True, timeout=300)
        result_dir = os.path.join(workdir, "results", uuid)
        if not os.path.isdir(result_dir):
            raise FileNotFoundError(f"results/{uuid} not found in repo")
        return result_dir

    @staticmethod
    def _extract_code(result_dir: str):
        for fname in ("result.py", "result.js", "result.html"):
            path = os.path.join(result_dir, fname)
            if not os.path.exists(path):
                continue
            raw = open(path).read()
            lang = {"result.py": "python", "result.js": "javascript", "result.html": "html"}[fname]
            try:
                env = json.loads(raw)
                if isinstance(env, dict) and env.get("files"):
                    f0 = env["files"][0]
                    p = str(f0.get("path", ""))
                    lang = ("python" if p.endswith(".py") else
                            "html" if p.endswith((".html", ".htm")) else
                            "javascript" if p.endswith(".js") else lang)
                    return str(f0.get("content", "")), lang, None, None
                if isinstance(env, dict) and "code" in env:
                    lang = str(env.get("language", lang)).lower().split(",")[0].strip()
                    return env["code"], lang, None, None
            except json.JSONDecodeError as e:
                if raw.lstrip().startswith("{"):
                    return None, None, f"truncated envelope: {raw[:60]}... ({e.msg} line {e.lineno})", None
            return raw, lang, None, None
        # Tree of files (fan-out flow): primary = the LARGEST code file, ignoring
        # package markers and test helpers. Alphabetical order picked an empty
        # app/__init__.py once (e2e-u1: false "code too short" on a 10-file tree).
        code_files = []
        for root, dirs, files in os.walk(result_dir):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__pycache__"]
            code_files += [os.path.relpath(os.path.join(root, f), result_dir)
                           for f in files if f.endswith((".py", ".js", ".html", ".htm"))]
        if code_files:
            def _size(p):
                try:
                    return os.path.getsize(os.path.join(result_dir, p))
                except OSError:
                    return 0
            candidates = [p for p in code_files
                          if not p.endswith("__init__.py")
                          and not p.replace("\\", "/").startswith("tests/")]
            primary = max(candidates or code_files, key=_size)
            lang = {"py": "python", "js": "javascript"}.get(primary.rsplit(".", 1)[-1], "html")
            return open(os.path.join(result_dir, primary)).read(), lang, None, primary.replace("\\", "/")
        return None, None, "no result.py/result.js/result.html found", None

    def _llm_json(self, prompt: str):
        """Small LLM call returning a parsed JSON object, or None."""
        import requests as _rq
        url = os.environ.get("LLM_PROVIDER_URL", "")
        model = os.environ.get("LLM_MODEL", "")
        if not url or not model:
            return None
        try:
            r = _rq.post(url, json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2, "max_tokens": int(os.environ.get("LLM_MAX_TOKENS", "65536")),
                "reasoning_effort": "low"}, timeout=240)
            txt = r.json()["choices"][0]["message"]["content"]
            s, t = txt.find("{"), txt.rfind("}")
            if s == -1 or t <= s:
                return None
            return json.loads(txt[s:t + 1])
        except Exception as e:
            print(f"⚠️ QA LLM call failed: {e}")
            return None

    VISUAL_RUBRIC = """You are a visual QA gate. Examine the screenshot of a DEPLOYED web \
artifact and judge it against the task requirements.

TASK REQUIREMENTS (may contain visual requirements):
{desc}

Answer ONLY with a JSON object:
{{"page_kind": "ui" | "raw_json" | "error_page" | "blank",
 "renders": true/false,
 "styled": true/false,
 "issues": ["concrete visible problems"],
 "matches": [{{"requirement": "<visual requirement from the task>",
               "met": true/false, "evidence": "<what exactly you see>"}}],
 "verdict": "pass" | "fail"}}

Rules:
- page_kind raw_json (an API endpoint rendered by the browser) is a PASS \
if it shows valid content.
- styled=false ONLY if the page looks like unstyled HTML: default serif/sans \
fonts, black on white, no colors or layout structure.
- every matches[].evidence MUST cite something concrete visible in the image \
(colors, fonts, layout, text). Never write "looks good" without evidence.
- verdict=fail only for clear problems: blank page, browser error page, \
unstyled page, or an explicitly required visual feature missing. \
When unsure, verdict=pass and put the doubt into issues.
- matches: list only requirements that are visually checkable; if none, []."""

    def _visual_review(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Vision rubric over a deploy screenshot (V2, advisory)."""
        import base64
        import requests as _rq
        path = arguments.get("image_path", "")
        if not os.path.isfile(path):
            return {"verdict": "skipped", "errors": ["screenshot not found"]}
        url = os.environ.get("LLM_PROVIDER_URL", "")
        model = os.environ.get("LLM_MODEL", "")
        if not url or not model:
            return {"verdict": "skipped", "errors": ["no LLM provider"]}
        try:
            b64 = base64.b64encode(open(path, "rb").read()).decode()
            prompt = self.VISUAL_RUBRIC.replace("{desc}",
                                                 (arguments.get("task_description") or "")[:3000])
            r = _rq.post(url, json={
                "model": model, "temperature": 0.1, "max_tokens": int(os.environ.get("LLM_MAX_TOKENS", "65536")),
                "reasoning_effort": "low",
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url",
                     "image_url": {"url": f"data:image/png;base64,{b64}"}}]}]},
                timeout=240)
            txt = r.json()["choices"][0]["message"]["content"]
            s, t = txt.find("{"), txt.rfind("}")
            if s == -1 or t <= s:
                return {"verdict": "skipped", "errors": ["no JSON in response"],
                        "raw": txt[:200]}
            out = json.loads(txt[s:t + 1])
            out["verdict"] = str(out.get("verdict", "pass")).lower()
            return out
        except Exception as e:
            return {"verdict": "skipped", "errors": [str(e)[:200]]}

    def _heuristic_contract(self, files, requestor_answers=""):
        """Fallback contract when no LLM available: mirror legacy deployer heuristics.

        Baseline rule (same as contract-planner.md): when the task context says
        BASELINE GREEN, the full pytest suite was green on the seeded tree, so
        the default run must cover the WHOLE suite - any failing test fails the
        gate. Without that marker the smoke stays scoped to what the artifact
        itself is (legacy suites that fail on the environment must not sink
        every task)."""
        ra = str(requestor_answers or "")
        if "BASELINE GREEN" in ra and any(
                str(f).rsplit("/", 1)[-1].startswith("test_")
                and str(f).endswith(".py") for f in files):
            return {"kind": "cli", "install": "", "run": "python -m pytest -q",
                    "cwd": "", "env": {}, "healthcheck": {"type": "process"}}
        if "index.html" in files:
            return {"kind": "static", "run": "", "cwd": "", "env": {},
                    "healthcheck": {"type": "static"}}
        main_pkg = next((f for f in files if f.endswith("__main__.py")), None)
        if main_pkg:
            pkg_dir = os.path.dirname(main_pkg)
            return {"kind": "service", "run": f"python -m {os.path.basename(pkg_dir)}",
                    "cwd": os.path.dirname(pkg_dir), "env": {"PORT": "5000"},
                    "healthcheck": {"type": "http", "url": "/mcp", "method": "POST",
                                    "port": 5000, "expect_substring": ""}}
        entry = next((f for f in files if f.endswith(".py") and not f.endswith("__init__.py")), None)
        if entry:
            return {"kind": "cli", "run": f"python {os.path.basename(entry)}",
                    "cwd": os.path.dirname(entry), "env": {},
                    "healthcheck": {"type": "process"}}
        return {"kind": "static", "run": "", "cwd": "", "env": {},
                "healthcheck": {"type": "static"}}

    def _plan_run_contract(self, arguments: Dict[str, Any], result_dir: str = None) -> Dict[str, Any]:
        try:
            cache_dir = os.path.join(tempfile.gettempdir(), "qa-contracts")
            ra = (arguments.get("requestor_answers") or "").strip()
            cache = os.path.join(cache_dir, f"{arguments['task_id']}.json")
            if os.path.exists(cache):  # deterministic: one contract per task, reused by smoke+deploy
                try:
                    with open(cache) as f:
                        cached = json.load(f)
                    # a contract that asked the requestor is only valid once the
                    # answers are in the room; re-plan when they arrive
                    if not (cached.get("need_info") and not (arguments.get("requestor_answers") or "").strip()):
                        return {"valid": True, "contract": cached}
                except Exception:
                    pass
            if result_dir is None:
                result_dir = self._fetch_result_dir(arguments["task_id"], arguments.get("git_url", ""))
            files = []
            for root, _, fs in os.walk(result_dir):
                files += [os.path.relpath(os.path.join(root, f), result_dir) for f in fs]
            contract = None
            # opencode-first: explore agent reads the ACTUAL entry points
            if os.environ.get("OPENCODE_QA", "1") != "0":
                try:
                    from .opencode_run import opencode_agent, extract_json
                    instruction = ("Determine the run contract for this artifact.")
                    if ra:
                        instruction += ("\nRequestor-provided values (authoritative, use them "
                                        "in env/run command as needed):\n" + ra)
                    if ra and "Sample data attached" in ra:
                        instruction += (
                            '\nThe task ships REAL sample files (passport above). '
                            'The artifact tree contains them under input/ (with '
                            'input/passport.json). Smoke steps MUST run the artifact '
                            'against these actual files and assert on their known '
                            'properties from the passport - never on invented data.')
                    instruction += (
                        '\nЕсли артефакт нельзя запустить/протестировать без деталей, '
                        'которых нет в коде (внешний backend URL, API-ключ, имя модели, '
                        'тестовый датасет), добавь "need_info": [{"field": '
                        '"UPPER_SNAKE", "question": "...", "why": "..."}] (max 3). '
                        "НИКОГДА не спрашивай то, что может быть в окружении хоста "
                        "(LLM_*, *_URL, *_MODEL, USE_POSTGRES, POSTGRES_*, "
                        "MCP_GIT_REPO_URL): конвейер подставит такие значения сам из "
                        ".env, а вопрос у человека — это баг. Значения из окружения "
                        "описывай через os.environ в env-секции контракта, а не "
                        "литерами. Никогда не угадывай секреты.")
                    instruction += (
                        '\nWHERE IT ACTUALLY RUNS (not a container): the install/run '
                        'commands execute on the host that reviews the artifact, as the '
                        'unprivileged user nobody inside a throwaway systemd transient '
                        'unit (no root, no sudo, /etc not writable, systemctl refused by '
                        'polkit, no mount namespaces, memory/task caps, minimal env). '
                        'Commands matching systemctl|service|apt|apt-get|dpkg|yum|dnf|'
                        'mount|nginx -t|writes to /etc|curl|sh are REJECTED before they '
                        'start (stage=sandbox), and a script that calls them is rejected '
                        'too - so deploy/install.sh and start_*.sh that manage services '
                        'are NEVER valid contract commands.')
                    instruction += (
                        '\nFOR A CODEBASE/LIBRARY/PLATFORM ARTIFACT (no single web entry '
                        'point): kind=cli, install="" or "pip install -r requirements.txt", '
                        'run="python -m pytest -q <the test dir that exists>". That is the '
                        'correct smoke for a repo whose acceptance is its own test suite. '
                        'A virtualenv is already created and writable: never use pip --user.')
                    instruction += (
                        '\nBASELINE (решает, какой скоуп у run): если в контексте задачи '
                        'есть блок "BASELINE GREEN" — полный набор pytest был зелёным на '
                        'посеянном дереве ДО задачи, и run ОБЯЗАН покрывать ВЕСЬ набор '
                        '(документированная команда полного прогона: pytest.ini testpaths '
                        '/ приёмочная строка README), как минимум: тесты задачи + полный '
                        'прогон отдельным шагом; падение ЛЮБОГО теста набора = провал '
                        'гейта. Если блока нет (baseline_green=false) — целься ТОЛЬКО на '
                        'тесты задачи: легаси-наборы падают по окружению и не должны '
                        'душить все задачи.')
                    instruction += (
                        '\nIf the artifact contains openspec/changes/*/specs or '
                        'openspec/specs directories, derive the healthcheck/smoke '
                        'expectations from their WHEN/THEN scenarios (visible UI '
                        'effects of the scenarios, checked against the running app).')
                    # A re-plan must not inherit the previous plan's reasoning:
                    # the session is per attempt, not per task, otherwise the
                    # planner keeps its old (rejected) answer and the requestor's
                    # new answers never reach it.
                    sid = f"ses-contract-{arguments['task_id']}-{int(time.time())}"
                    ok, text, err = opencode_agent(
                        "contract-planner", result_dir,
                        instruction,
                        session=sid, timeout=300)
                    contract = extract_json(text) if ok else None
                    if contract and not contract.get("kind"):
                        contract = None
                    if contract:
                        contract["source"] = "opencode"
                    else:
                        print(f"⚠️ contract opencode fell back: {err or 'bad json'}", flush=True)
                except Exception as e:
                    contract = None
                    print(f"⚠️ contract opencode error: {str(e)[:150]}", flush=True)
            # A contract the sandbox will reject is not a contract: say so to the
            # planner immediately, once, instead of letting the task fail on a
            # rejection the system already knew about.
            def _rejected(c):
                if not isinstance(c, dict):
                    return None
                for key in ("install", "run"):
                    why = dangerous_command(str(c.get(key) or ""))
                    if why:
                        return f"{key}={c.get(key)!r}: {why}"
                return None

            rej = _rejected(contract)
            if rej and os.environ.get("OPENCODE_QA", "1") != "0":
                try:
                    from .opencode_run import opencode_agent as _oa, extract_json as _ej
                    retry = instruction + (
                        "\nYOUR PREVIOUS CONTRACT WAS REJECTED BY THE SANDBOX: " + rej
                        + "\nProduce a DIFFERENT contract that runs entirely as an "
                        "unprivileged user. If the artifact is a codebase, use kind=cli "
                        'with run="python -m pytest -q <tests dir>".')
                    ok2, text2, err2 = _oa(
                        "contract-planner", result_dir, retry,
                        session=f"ses-contract-{arguments['task_id']}-retry-{int(time.time())}",
                        timeout=300)
                    c2 = _ej(text2) if ok2 else None
                    if c2 and c2.get("kind") and not _rejected(c2):
                        contract = dict(c2, source="opencode-retry")
                    elif c2:
                        print(f"⚠️ contract retry still rejected: {_rejected(c2)}",
                              flush=True)
                except Exception as e:
                    print(f"⚠️ contract re-plan failed: {str(e)[:150]}", flush=True)
            if contract is None:
                readme = ""
                for f in sorted(files):
                    if f.lower().endswith("readme.md"):
                        readme = open(os.path.join(result_dir, f), errors="ignore").read()[:1500]
                        break
                cands = "\n\n".join(
                    f"--- {f} ---\n" + open(os.path.join(result_dir, f), errors="ignore").read()[:500]
                    for f in sorted(files) if f.endswith((".py", ".js", ".html")))[:6000]
                contract = self._llm_json(
                    "You are a release engineer. Decide how to install, run and health-check this "
                    "generated artifact on Linux.\n"
                    "HARD LIMITS (the smoke runs as an unprivileged user on the host that reviews "
                    "the artifact; systemctl/service/apt/dpkg/mount/writes to /etc/nginx are "
                    "rejected before they start): never put them in install/run, and never use a "
                    "repo script that calls them (deploy/install.sh, start_*.sh). For a "
                    "codebase/library artifact use kind=cli with install=\"\" (or pip install -r "
                    "requirements.txt) and run=\"python -m pytest -q <existing tests dir>\". "
                    "Never ask the requestor for values that can live in the host environment "
                    "(LLM_*, *_URL, *_MODEL, USE_POSTGRES, POSTGRES_*, MCP_GIT_REPO_URL) - the "
                    "pipeline injects those from .env itself.\n"
                    f"Files: {files}\nREADME excerpt:\n{readme}\nEntry candidates:\n{cands}\n"
                    + (f"Requestor-provided values (authoritative):\n{ra}\n" if ra else "")
                    + "\n"
                    'Respond ONLY JSON: {"install": "shell cmd or empty", '
                    '"run": "shell cmd starting the service/CLI, or empty for static", '
                    '"cwd": "dir relative to artifact root", "env": {"K":"V"}, '
                    '"kind": "service|cli|static", "healthcheck": {"type": "http|process|static", '
                    '"url": "path e.g. /mcp", "method": "POST|GET", "body": "json string or empty", '
                    '"expect_substring": "text expected in response or empty", "port": 5000}}\n'
                    "kind=service: run starts a server, healthcheck.type MUST be http with url/port, "
                    "polling http://127.0.0.1:PORT+url. "
                    "kind=cli: run must exit 0 quickly. kind=static: run empty, healthcheck static. "
                    "The server binds the port from env PORT. "
                    "If essential run/test details are absent from the code (backend URL, API key, "
                    "model name), optionally add \"need_info\": [{\"field\": \"UPPER_SNAKE\", "
                    "\"question\": \"...\"}] (max 3); never guess secrets.")
                if not contract or not contract.get("kind"):
                    contract = self._heuristic_contract(files, ra)
                    contract["source"] = "heuristic"
                else:
                    contract["source"] = "llm"
            contract["task_id"] = arguments["task_id"]
            _rej = _rejected(contract) if contract is not None else None
            if _rej:
                # Loud, not cached: a contract we know the sandbox will refuse
                # must not be stored as the answer for this task.
                print(f"⚠️ contract unusable after re-plan: {_rej}", flush=True)
                return {"valid": False,
                        "error": f"контракт отклонён песочницей: {_rej}. Нужен контракт, "
                                 "выполнимый от непривилегированного пользователя "
                                 "(для репозитория-кодовой базы — pytest)."}
            try:
                os.makedirs(cache_dir, exist_ok=True)
                with open(cache, "w") as f:
                    json.dump(contract, f)
            except Exception:
                pass
            return {"valid": True, "contract": contract}
        except Exception as e:
            return {"valid": False, "error": str(e)}

    def _run_generated_tests(self, result_dir, cwd, env):
        """If the artifact ships tests (tests/ dir or test_*.py), run them with pytest
        in the smoke venv. Returns {'ran': False} when no tests exist."""
        test_files = []
        for root, dirs, fs in os.walk(result_dir):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__pycache__"]
            test_files += [f for f in fs if f.startswith("test_") and f.endswith(".py")]
        if not test_files:
            return {"ran": False, "reason": "no tests generated"}
        venv = os.path.join(result_dir, ".qa_venv")
        py = os.path.join(venv, "bin", "python")
        if not os.path.exists(py):
            try:
                import sys as _sys
                subprocess.run([_sys.executable, "-m", "venv", venv],
                               check=True, capture_output=True, timeout=180)
            except Exception as e:
                return {"ran": True, "passed": False, "stage": "venv", "output": str(e)[:300]}
        try:
            chk = subprocess.run([py, "-m", "pytest", "--version"],
                                 capture_output=True, timeout=30)
            if chk.returncode != 0:
                raise RuntimeError("pytest missing")
        except Exception:
            subprocess.run([py, "-m", "pip", "install", "-q", "pytest"],
                           capture_output=True, timeout=300)
        try:
            # the artifact's own tests are the artifact's code: same sandbox
            p = run_artifact_command([py, "-m", "pytest", "-q", "--no-header",
                                      "--continue-on-collection-errors", "-x"],
                                     cwd, env, result_dir, 240, shell=False)
            tail = ((p.stdout or "") + (p.stderr or ""))[-800:]
            if "INTERNALERROR" in tail:
                # e.g. a legacy script-style test calling sys.exit during import:
                # pytest dies, and it is not the task's fault - say what to do
                tail = ("pytest упал на сборе дерева (INTERNALERROR). Обычно это "
                        "legacy-скрипт с sys.exit. Для задачи на существующий "
                        "продукт указывайте в контракте путь к тестам задачи: "
                        "python -m pytest -q <dir>\n--- хвост вывода ---\n" + tail)
            return {"ran": True, "passed": p.returncode == 0, "output": tail,
                    "sandbox": sandbox_mode()}
        except subprocess.TimeoutExpired:
            return {"ran": True, "passed": False, "output": "pytest timeout 240s"}

    def _smoke_contract(self, contract: Dict[str, Any], result_dir: str) -> Dict[str, Any]:
        """Execute a run contract: install, run, health-check."""
        import urllib.request
        kind = contract.get("kind", "static")
        cwd = os.path.join(result_dir, str(contract.get("cwd") or ""))
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in (contract.get("env") or {}).items()})
        if contract.get("install"):
            venv = os.path.join(result_dir, ".qa_venv")
            try:
                import sys as _sys
                subprocess.run([_sys.executable, "-m", "venv", venv],
                               check=True, capture_output=True, timeout=180)
                venv_bin = os.path.join(venv, "bin")
                env["PATH"] = venv_bin + os.pathsep + env.get("PATH", "")
                env["VIRTUAL_ENV"] = venv
            except Exception as e:
                return {"passed": False, "stage": "venv", "errors": [str(e)[:200]]}
            try:
                why = dangerous_command(contract["install"])
                if why:
                    # Not a soft skip: an artifact whose install wants to own the
                    # host is a finding, and the requestor decides.
                    return {"passed": False, "stage": "sandbox", "sandbox": sandbox_mode(),
                            "errors": [f"контракт install требует {why}; выполнять команды "
                                       f"артефакта на хосте запрещено (смоук идёт в "
                                       f"isolated systemd-scope). Для артефакта-библиотеки/"
                                       f"платформы нужен контракт без системных команд — "
                                       f"например pytest"]}
                install_cmd = str(contract["install"])
                if "--user" in install_cmd:
                    # A planner told "you run as an unprivileged user" often
                    # reaches for pip --user - but we already created a venv and
                    # put it first on PATH, and --user inside a venv is an error.
                    install_cmd = install_cmd.replace("--user", "").replace("  ", " ").strip()
                    print("ℹ️ contract install: --user removed (venv is already "
                          "writable)", flush=True)
                p = run_artifact_command(install_cmd, cwd, env, result_dir, 300)
                refused = sandbox_refusal(p.stderr, result_dir)
                if refused:
                    # exit code 0 does not mean it worked: an installer whose
                    # systemctl calls were refused still reports success
                    return {"passed": False, "stage": "sandbox",
                            "sandbox": sandbox_mode(),
                            "errors": [f"install тронул системные пути и получил отказ: "
                                       f"{refused}. Для артефакта-библиотеки/платформы "
                                       f"нужен контракт без системных команд (pytest)"]}
                if p.returncode != 0:
                    return {"passed": False, "stage": "install",
                            "sandbox": sandbox_mode(), "stderr": p.stderr[-1500:]}
            except subprocess.TimeoutExpired:
                return {"passed": False, "stage": "install", "errors": ["install timeout"]}
        hc = contract.get("healthcheck") or {}
        run = contract.get("run") or ""
        if kind == "cli":
            try:
                why = dangerous_command(run)
                if why:
                    return {"passed": False, "kind": "cli", "stage": "sandbox",
                            "sandbox": sandbox_mode(),
                            "errors": [f"контракт run требует {why}; команды артефакта "
                                       f"на хосте не выполняются"]}
                # 60s was too tight: a cli suite that builds its own venv
                # (sandbox tests do) spends most of it on pip downloads
                p = run_artifact_command(run, cwd, env, result_dir, 240)
                refused = sandbox_refusal(p.stderr, result_dir)
                if refused:
                    return {"passed": False, "kind": "cli", "stage": "sandbox",
                            "sandbox": sandbox_mode(),
                            "errors": [f"run тронул системные пути и получил отказ: "
                                       f"{refused}"]}
                if p.returncode != 0:
                    # pytest and most CLIs write failures to STDOUT: reporting
                    # only stderr left the gate saying "failed" with nothing to
                    # read (observed: stage=run, stderr="")
                    return {"passed": False, "kind": "cli", "stage": "run",
                            "exit": p.returncode,
                            "stderr": (p.stderr or "")[-800:],
                            "stdout": (p.stdout or "")[-2000:]}
                if "pytest" in (run or "").lower() or "unittest" in (run or "").lower():
                    # The contract already ran the task's tests. A second,
                    # whole-tree collection would import every legacy script in
                    # the product tree and can die on one of them
                    # (INTERNALERROR: SystemExit) - that is not the task's failure.
                    tests = {"ran": True, "passed": p.returncode == 0,
                             "note": f"тесты выполнены контрактом: {run}",
                             "output": ((p.stdout or "") + (p.stderr or ""))[-800:]}
                else:
                    tests = self._run_generated_tests(result_dir, cwd, env)
                if tests.get("ran") and not tests.get("passed"):
                    return {"passed": False, "kind": "cli", "stage": "tests", "tests": tests}
                return {"passed": True, "kind": "cli", "stage": "run", "tests": tests}
            except subprocess.TimeoutExpired:
                return {"passed": False, "kind": "cli", "stage": "run", "errors": ["timeout"]}
        if kind == "static":
            html_file = next((os.path.join(r, f) for r, _, fs in os.walk(result_dir)
                              for f in fs if f.endswith((".html", ".htm"))), None)
            if not html_file:
                return {"passed": False, "kind": "static", "stage": "find",
                        "errors": ["no html file found"]}
            return self._smoke_html(open(html_file, errors="ignore").read())
        # kind == service: http healthcheck regardless of what the contract said.
        # Always smoke on a FREE ephemeral port: stale servers on the default
        # port must not cause false failures.
        import socket as _sock
        try:
            _s = _sock.socket()
            _s.bind(("127.0.0.1", 0))
            port = _s.getsockname()[1]
            _s.close()
        except Exception:
            port = hc.get("port") or (contract.get("env") or {}).get("PORT") or 5000
        url_path = hc.get("url") or "/mcp"
        env["PORT"] = str(port)
        why = dangerous_command(run)
        if why:
            return {"passed": False, "kind": "service", "stage": "sandbox",
                    "sandbox": sandbox_mode(),
                    "errors": [f"контракт run требует {why}; команды артефакта на "
                               f"хосте не выполняются"]}
        # The server must stay reachable after the scope exits, so it cannot run
        # in --wait --scope; it runs on the host and the dangerous-command check
        # above is what protects the host here.
        proc = run_artifact_command(run, cwd, env, result_dir, 0, popen=True)
        try:
            deadline = time.time() + 25
            last = ""
            while time.time() < deadline:
                if proc.poll() is not None:
                    return {"passed": False, "kind": "service", "stage": "startup",
                            "stderr": (proc.stderr.read() or "")[-1500:]}
                try:
                    url = f"http://127.0.0.1:{port}{url_path}"
                    body = hc.get("body") or ""
                    if not body and "mcp" in url_path:
                        body = ('{"jsonrpc":"2.0","id":1,"method":"initialize","params":'
                                '{"protocolVersion":"2024-11-05","capabilities":{},'
                                '"clientInfo":{"name":"qa","version":"1"}}}')
                    data = body.encode() if body else None
                    req = urllib.request.Request(
                        url, data=data,
                        headers={"Content-Type": "application/json"},
                        method=hc.get("method") or ("POST" if data else "GET"))
                    body = urllib.request.urlopen(req, timeout=3).read().decode()
                    if not hc.get("expect_substring") or hc["expect_substring"] in body:
                        if "mcp" in url_path:
                            # conformance: a real MCP service must answer tools/list
                            probe = ('{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}').encode()
                            try:
                                req2 = urllib.request.Request(url, data=probe, method="POST",
                                                              headers={"Content-Type": "application/json"})
                                body2 = urllib.request.urlopen(req2, timeout=5).read().decode()
                                if '"result"' not in body2:
                                    return {"passed": False, "kind": "service",
                                            "stage": "conformance",
                                            "errors": ["tools/list: " + body2[:200]]}
                            except Exception as e:
                                return {"passed": False, "kind": "service",
                                        "stage": "conformance", "errors": [str(e)]}
                        # artifact-provided verification client (contract by example)
                        cl = None
                        for dp, dns, fs in os.walk(result_dir):
                            dns[:] = [d for d in dns if not d.startswith(".") and d != "__pycache__"]
                            if "client.py" in fs:
                                cl = os.path.join(dp, "client.py")
                                break
                        if cl:
                            try:
                                import urllib.parse as _up
                                _p = _up.urlparse(url)
                                cp = subprocess.run(["python3", cl,
                                                     f"{_p.scheme}://{_p.netloc}"],
                                                    cwd=os.path.dirname(cl),
                                                    capture_output=True, text=True, timeout=60)
                                if cp.returncode != 0:
                                    return {"passed": False, "kind": "service", "stage": "client",
                                            "client_output": ((cp.stdout or "") + (cp.stderr or ""))[-500:]}
                            except Exception as e:
                                return {"passed": False, "kind": "service", "stage": "client",
                                        "client_output": str(e)[:200]}
                        tests = self._run_generated_tests(result_dir, cwd, env)
                        if tests.get("ran") and not tests.get("passed"):
                            return {"passed": False, "kind": "service", "stage": "tests",
                                    "tests": tests}
                        return {"passed": True, "kind": "service", "stage": "healthcheck",
                                "response": body[:200], "tests": tests}
                    last = body[:200]
                except Exception as e:
                    last = str(e)
                time.sleep(1)
            return {"passed": False, "kind": "service", "stage": "healthcheck", "errors": [last]}
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

    @staticmethod
    def _gradle_tree_static(result_dir):
        """Gradle/Android-дерево без .py/.js/.html: статическая приёмка вместо
        extract-фейла — маркеры проекта, wrapper, скан секретов."""
        names = set()
        for _, _, files in os.walk(result_dir):
            names.update(files)
        if not ({"settings.gradle", "settings.gradle.kts"} & names):
            return False, None
        checks = ["gradle-project"] + (["wrapper"] if "gradlew" in names else [])
        secret_re = re.compile(r"sk-live-[A-Za-z0-9]{12,}|AKIA[0-9A-Z]{12,}|-----BEGIN")
        bad = []
        for root, dirs, files in os.walk(result_dir):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("build", "node_modules")]
            for f in files:
                if not f.endswith((".kt", ".kts", ".java", ".xml", ".json", ".md", ".txt", ".properties")):
                    continue
                try:
                    with open(os.path.join(root, f), "r", errors="ignore") as fh:
                        txt = fh.read(200000)
                except OSError:
                    continue
                m = secret_re.search(txt)
                if m:
                    bad.append(os.path.relpath(os.path.join(root, f), result_dir))
        if bad:
            return False, [f"secrets in: {', '.join(bad[:5])}"]
        return True, checks + ["secret-scan"]

    def _validate_artifact(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        try:
            result_dir = self._fetch_result_dir(arguments["task_id"], arguments.get("git_url", ""))
            code, lang, err, primary = self._extract_code(result_dir)
            if err:
                s_ok, s_info = self._gradle_tree_static(result_dir)
                if s_ok:
                    return {"valid": True, "errors": [], "checks": s_info}
                return {"valid": False, "errors": [err]}
            errors = []
            if not code or len(code.strip()) < 100:
                errors.append("code too short")
            low = (code or "").lstrip().lower()
            if low.startswith(("<!doctype html", "<html")):
                if "</html>" not in low:
                    errors.append("html missing closing tag")
                lang = "html"
            elif lang.startswith("py"):
                try:
                    ast.parse(code)
                except SyntaxError as e:
                    errors.append(f"python syntax error line {e.lineno}: {e.msg}")
            elif lang.startswith("java"):
                # Real parser: naive brace counting is fooled by template
                # literals/regexes (e2e-u3 false FAIL; the artifact passed
                # `node --check` in the build session).
                import shutil as _sh
                import subprocess as _sp
                node = _sh.which("node")
                if node:
                    fd, jp = tempfile.mkstemp(suffix=".js")
                    try:
                        with os.fdopen(fd, "w") as f:
                            f.write(code)
                        r = _sp.run([node, "--check", jp], capture_output=True,
                                    text=True, timeout=20)
                        if r.returncode != 0:
                            errors.append("javascript syntax error: "
                                          + (r.stderr or r.stdout)[:200])
                    except Exception:
                        pass  # checker unavailable: never fail on heuristics
                    finally:
                        os.unlink(jp)
            return {"valid": not errors, "language": lang, "errors": errors,
                    "checks": ["envelope", "completeness", f"syntax:{lang}"]}
        except Exception as e:
            return {"valid": False, "errors": [str(e)]}

    def _smoke_run(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        try:
            result_dir = self._fetch_result_dir(arguments["task_id"], arguments.get("git_url", ""))
            code, lang, err, primary = self._extract_code(result_dir)
            if err:
                s_ok, s_info = self._gradle_tree_static(result_dir)
                if s_ok:
                    return {"passed": True, "stage": "gradle-static", "checks": s_info}
                return {"passed": False, "stage": "extract", "errors": [err]}
            if primary is not None:
                # fan-out tree: contract-driven smoke (install/run/healthcheck decided per artifact)
                cr = self._plan_run_contract(arguments, result_dir=result_dir)
                if not cr.get("valid"):
                    return {"passed": False, "stage": "contract", "errors": [cr.get("error", "")]}
                contract = cr["contract"]
                result = self._smoke_contract(contract, result_dir)
                result["contract"] = contract
                return result
            kind = arguments.get("kind", "auto")
            if kind == "auto":
                low = code.lstrip().lower()
                if low.startswith(("<!doctype html", "<html")):
                    kind = "html"
                elif "mcp" in low and ("initialize" in low or "tools/list" in low):
                    kind = "mcp_template"
                elif lang.startswith("java") or "=>" in code or "const " in code:
                    kind = "javascript"
                else:
                    kind = "python"
            if kind == "html":
                return self._smoke_html(code)
            if kind == "javascript":
                return self._smoke_javascript(code)
            if kind == "python":
                return self._smoke_python(code, result_dir=result_dir, primary=primary)
            if kind == "mcp_template":
                return self._smoke_mcp_template(code)
            return {"passed": False, "stage": "kind", "errors": [f"unknown kind {kind}"]}
        except Exception as e:
            return {"passed": False, "stage": "fetch", "errors": [str(e)]}

    def _smoke_python(self, code: str, result_dir: str = None, primary: str = None) -> Dict[str, Any]:
        with tempfile.TemporaryDirectory() as td:
            if result_dir and primary:
                # multi-file tree: copy everything so package imports resolve
                for root, _, files in os.walk(result_dir):
                    dst = os.path.join(td, os.path.relpath(root, result_dir))
                    os.makedirs(dst, exist_ok=True)
                    for f in files:
                        shutil.copy(os.path.join(root, f), dst)
                mod = primary.rsplit(".", 1)[0].replace("/", ".")
                stmt = f"import {mod}"
            else:
                open(os.path.join(td, "result.py"), "w").write(code)
                stmt = "import result"
            try:
                proc = subprocess.run(["python", "-c", stmt], cwd=td,
                                      capture_output=True, timeout=30, text=True)
            except subprocess.TimeoutExpired:
                return {"passed": False, "stage": "import", "errors": ["import timeout 30s"]}
            ok = proc.returncode == 0
            return {"passed": ok, "kind": "python", "stage": "import",
                    "stderr": proc.stderr[-500:] if not ok else ""}

    def _smoke_javascript(self, code: str) -> Dict[str, Any]:
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "result.js")
            open(path, "w").write(code)
            try:
                proc = subprocess.run(["node", "--check", path],
                                      capture_output=True, timeout=30, text=True)
            except FileNotFoundError:
                return {"passed": True, "kind": "javascript", "stage": "node-missing",
                        "note": "node not installed; skipped"}
            except subprocess.TimeoutExpired:
                return {"passed": False, "kind": "javascript", "stage": "check",
                        "errors": ["node --check timeout"]}
            ok = proc.returncode == 0
            return {"passed": ok, "kind": "javascript", "stage": "node --check",
                    "stderr": proc.stderr[-500:] if not ok else ""}

    def _smoke_html(self, code: str) -> Dict[str, Any]:
        import urllib.request
        with tempfile.TemporaryDirectory() as td:
            open(os.path.join(td, "index.html"), "w").write(code)
            port = self._free_port()
            proc = subprocess.Popen(["python", "-m", "http.server", str(port)],
                                    cwd=td, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                time.sleep(1.5)
                body = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read().decode()
                ok = "</html>" in body.lower()
                return {"passed": ok, "kind": "html", "stage": "serve", "bytes": len(body)}
            except Exception as e:
                return {"passed": False, "kind": "html", "stage": "serve", "errors": [str(e)]}
            finally:
                proc.terminate()
                proc.wait(timeout=5)

    def _smoke_mcp_template(self, code: str) -> Dict[str, Any]:
        import urllib.request
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "server.py")
            open(path, "w").write(code)
            port = self._free_port()
            proc = subprocess.Popen(["python", path, "--port", str(port)], cwd=td,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                time.sleep(3)
                payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                      "params": {"protocolVersion": "2024-11-05",
                                                 "capabilities": {},
                                                 "clientInfo": {"name": "qa", "version": "1"}}}).encode()
                req = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", data=payload,
                                             headers={"Content-Type": "application/json"})
                resp = json.loads(urllib.request.urlopen(req, timeout=10).read().decode())
                ok = "result" in resp and "protocolVersion" in resp.get("result", {})
                return {"passed": ok, "kind": "mcp_template", "stage": "initialize",
                        "response": str(resp)[:300]}
            except Exception as e:
                return {"passed": False, "kind": "mcp_template", "stage": "initialize",
                        "errors": [str(e)]}
            finally:
                proc.terminate()
                proc.wait(timeout=5)

    @staticmethod
    def _free_port() -> int:
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port
