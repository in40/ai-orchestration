"""Product env requirements: detector, resolver, bell confirmation.

Problem (operator's words): to start a product the host .env needs
PRODUCT_<NAME>_ENV_<VAR> lines (the product_deploy mechanism), but WHERE those
values come from is not the operator's job to know. Today a human reads the
product's main.py, finds os.environ.get('FLUX2_BASE_URL', ...), and computes
the address from the platform context by hand. That is the same sin as a
planner asking "where is the artifact": the pipeline asks a person for
something it can find out itself.

Three parts, all pure logic (no DB, no network) so they are testable as-is:

1) DETECTOR - scan_env_requirements(tree): walk the product's *.py (and
   *.js/*.sh when present) entry points and pull out os.environ.get / os.environ[]
   / os.getenv / process.env.X / $VAR and ${VAR:-default} - variable name, the
   default written in the code, file:line. Standard container vars (PATH, HOME,
   PORT...) are ignored: the container already has them.

2) RESOLVER - resolve_requirements(reqs, platform, hints): a value plus an
   explicit justification ("откуда взято") for every requirement:
   (а) the code default, when it is not a stub (empty, 'changeme', or
       'localhost' while the platform .env says the host is elsewhere);
   (б) name/semantic match against the platform .env (LLM_* -> LLM_PROVIDER_*,
       *_BASE_URL on the provider port -> the provider address, *_DIR ->
       platform paths);
   (в) hints from the metadata of the product's last successful task
       (deploy_env, sample_passport) and from the product's README.
   Secrets never travel through the UI: a KEY/TOKEN/SECRET that resolves
   nowhere is reported honestly as "нужно значение <VAR>, источник: <подсказка>,
   впишите в .env вручную", and a secret that resolves from the platform .env
   is referenced by its platform key and read again at apply time - the value
   is never put into the notification.

3) BELL - build_env_proposal(...) creates a pending-notification entry
   (type=env_proposal: no knowledge required, only a decision) with the
   'VAR=value (источник: ...)' list and the answers 'применить всё' /
   'применить, но <VAR>=другое' / 'отклонить'. apply_env_answer() writes the
   lines into the host .env - idempotently, with a .env.bak-<ts> backup - and
   the caller logs env_applied in the product's activity.

Nothing here blocks a deploy: an unanswered proposal just stays in the bell and
the container starts with whatever the host .env already declares.
"""
import hashlib
import json
import os
import re
import shutil
import time

PROPOSAL_TYPE = "env_proposal"

# The container/platform already provides these: asking for them would be noise.
IGNORED_VARS = {
    "PATH", "HOME", "PORT", "HOST", "HOSTNAME", "LANG", "LC_ALL", "TERM",
    "SHELL", "USER", "LOGNAME", "UID", "GID", "PWD", "OLDPWD", "TMPDIR", "TZ",
    "DISPLAY", "EDITOR", "SHLVL", "PYTHONPATH", "PYTHONUNBUFFERED",
    "PYTHONHOME", "VIRTUAL_ENV", "PYTHONDONTWRITEBYTECODE", "DEBIAN_FRONTEND",
    "CYGWIN", "CI", "container", "CONTAINER",
}

# name looks like a credential -> its value must not be shown in the bell
SECRET_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL",
                  "APIKEY", "PAT")

# words that mark a code default as a placeholder rather than a real value
STUB_WORDS = ("changeme", "change-me", "placeholder", "your_", "your-",
              "example.com", "example.org", "todo", "fixme", "xxxx", "<", ">")

# dirs that never hold the product's own entry points
SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv",
             "venv", "env", ".tox", ".mypy_cache", ".pytest_cache", "dist",
             "build", "target", "vendor", ".next", ".cache", "site-packages"}

ENTRY_POINTS = ("main.py", "app.py", "server.py", "run.py", "index.py",
                "wsgi.py", "asgi.py", "manage.py", "application.py",
                "index.js", "server.js", "app.js", "start.sh", "run.sh",
                "entrypoint.sh", "docker-entrypoint.sh")

MAX_FILE_BYTES = 400_000
MAX_FILES = 600

# --- detector patterns --------------------------------------------------------
_PY_CALL = re.compile(r"""
    os\s*\.\s*(?:environ\s*\.\s*get|getenv)\s*\((?P<args>[^)]*)\)
  | os\s*\.\s*environ\s*\[(?P<item>[^\]]*)\]
""", re.VERBOSE)
_PY_BARE_GETENV = re.compile(r"""(?<![\w.])getenv\s*\((?P<args>[^)]*)\)""")
_FROM_OS_GETENV = re.compile(r"""^\s*from\s+os\s+import[^\n]*\bgetenv\b""",
                             re.MULTILINE)
_JS_ENV = re.compile(r"""process\s*\.\s*env\s*(?:\.\s*(?P<dot>[A-Za-z_$][\w$]*)"""
                     r"""\s*|\[\s*['"](?P<brk>[^'"]+)['"]\s*\])""")
_JS_DEFAULT = re.compile(r"""^\s*(?:\?\?|\|\|)\s*['"](?P<d>[^'"]*)['"]""")
_SH_VAR = re.compile(r"""\$\{(?P<n>[A-Za-z_][A-Za-z0-9_]*)(?::?-?(?P<d>[^}]*))?\}"""
                     r"""|\$(?P<plain>[A-Z][A-Z0-9_]{1,})\b""")
_STRINGS = re.compile(r"""['"]([^'"\n]*)['"]""")
_NAME_OK = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def is_secret(name) -> bool:
    """Variable NAME looks like a credential -> its value never goes to the UI."""
    n = str(name or "").upper()
    return any(m in n for m in SECRET_MARKERS)


def is_ignored(name) -> bool:
    n = str(name or "").strip()
    return (not n or not _NAME_OK.match(n) or n.upper() in IGNORED_VARS
            or n.upper().startswith("_"))


def _quoted(args):
    """String literals inside a call's argument text: [name, default]."""
    return _STRINGS.findall(args or "")


def _add(found, name, default, rel, lineno, lang):
    name = str(name or "").strip()
    if is_ignored(name):
        return
    found.setdefault(name, {"name": name,
                            "default": (str(default) if default is not None else None),
                            "file": rel, "line": lineno, "lang": lang,
                            "location": f"{rel}:{lineno}"})


def _iter_files(tree):
    """(relpath, language, full path) of candidate source files, entry points
    first. A single file is its own tree."""
    tree = str(tree)
    if os.path.isfile(tree):
        lang = _lang(os.path.basename(tree))
        return [(os.path.basename(tree), lang, tree)] if lang else []
    out = []
    for dirpath, dirnames, filenames in os.walk(tree):
        dirnames[:] = [d for d in dirnames
                       if d not in SKIP_DIRS and not d.startswith(".")]
        for fn in sorted(filenames):
            lang = _lang(fn)
            if not lang:
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, tree).replace(os.sep, "/")
            out.append((rel, lang, full))
            if len(out) >= MAX_FILES:
                break
    out.sort(key=lambda r: (0 if r[0].rsplit("/", 1)[-1] in ENTRY_POINTS else 1,
                            r[0]))
    return out


def _lang(filename):
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return {"py": "py", "js": "js", "mjs": "js", "cjs": "js",
            "ts": "js", "sh": "sh", "bash": "sh"}.get(ext)


def _scan_text(rel, text):
    """Env reads in one file -> {name: requirement} (first occurrence wins)."""
    found = {}
    lang = _lang(rel) or "py"
    bare_getenv = lang == "py" and bool(_FROM_OS_GETENV.search(text))
    for lineno, line in enumerate(text.splitlines(), 1):
        if lang == "py":
            for m in _PY_CALL.finditer(line):
                if m.group("item") is not None:
                    names = _quoted(m.group("item"))
                    if names:
                        _add(found, names[0], None, rel, lineno, lang)
                    continue
                vals = _quoted(m.group("args"))
                if vals:
                    _add(found, vals[0], (vals[1] if len(vals) > 1 else None),
                         rel, lineno, lang)
            if bare_getenv:
                for m in _PY_BARE_GETENV.finditer(line):
                    vals = _quoted(m.group("args"))
                    if vals:
                        _add(found, vals[0],
                             (vals[1] if len(vals) > 1 else None),
                             rel, lineno, lang)
        elif lang == "js":
            for m in _JS_ENV.finditer(line):
                name = m.group("dot") or m.group("brk")
                d = _JS_DEFAULT.match(line[m.end():])
                _add(found, name, (d.group("d") if d else None), rel, lineno, lang)
        else:  # shell
            for m in _SH_VAR.finditer(line):
                name = m.group("n") or m.group("plain")
                _add(found, name, m.group("d"), rel, lineno, lang)
    return found


def scan_env_requirements(tree):
    """Product artifact/tree (dir or single file) -> list of env requirements:
    {name, default, file, line, lang, location}. Standard container vars are
    excluded; one entry per variable, first (entry-point-most) occurrence wins.
    [] when the tree is missing or reads nothing from the environment."""
    found = {}
    try:
        files = _iter_files(tree)
    except OSError:
        return []
    for rel, _lang_, full in files:
        try:
            if os.path.getsize(full) > MAX_FILE_BYTES:
                continue
            with open(full, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        for name, req in _scan_text(rel, text).items():
            found.setdefault(name, req)
    return sorted(found.values(), key=lambda r: (r["file"], r["line"], r["name"]))


# --- resolver -----------------------------------------------------------------
def platform_context(env_path=None):
    """The platform's own knowledge: host .env overlaid by the process env of
    the running service (a real env always wins over a stale file)."""
    from .product_deploy import host_env_path, parse_env_file
    ctx = parse_env_file(env_path or host_env_path())
    ctx.update({k: v for k, v in os.environ.items() if v})
    return ctx


def _hosts_of(value):
    """Hosts mentioned by a value: 'http://fedora:8081/x' -> {'fedora'},
    '10.0.0.5' -> {'10.0.0.5'}."""
    s = str(value or "").strip().lower()
    out = set()
    for m in re.finditer(r"://([^/:?\s'\"]+)", s):
        out.add(m.group(1))
    for m in re.finditer(r"\b(?:\d{1,3}(?:\.\d{1,3}){3}|[a-z0-9][a-z0-9.-]*\.[a-z]{2,})\b", s):
        out.add(m.group(0))
    return {h for h in out if h}


def _platform_hosts(ctx):
    hosts = set()
    for key in ("DEPLOYMENT_HOST", "REGISTRY_HOST", "IT_LEAD_HOST",
                "WEB_UI_HOST", "GIT_SERVER_HOST", "POSTGRES_HOST"):
        if ctx.get(key):
            hosts |= _hosts_of(ctx[key])
    for key, val in ctx.items():
        if key.endswith("_URL") and val:
            hosts |= _hosts_of(val)
    return {h for h in hosts if h}


def is_stub_default(value, ctx=None):
    """(а) A code default is a stub when it is empty, says 'changeme', or
    points at localhost/127.0.0.1 while the platform .env describes a real
    (external) address - the classic 'works on my machine' placeholder."""
    ctx = ctx or {}
    v = str(value or "").strip()
    if not v:
        return True
    low = v.lower()
    if any(w in low for w in STUB_WORDS):
        return True
    hosts = _hosts_of(v)
    if hosts and hosts <= {"localhost", "127.0.0.1", "0.0.0.0", "::1"}:
        real = _platform_hosts(ctx)
        if real and not (real & hosts):
            return True
    return False


def _host_mismatch(value, ctx):
    """The default names a host, the platform .env names its own hosts, and the
    two do not intersect: the default is a leftover from another machine."""
    hosts = _hosts_of(value)
    if not hosts:
        return False
    real = _platform_hosts(ctx)
    return bool(real) and not (hosts & real)


def _platform_matches(name, default, ctx):
    """(б) [(platform_key, reason)] - name/semantic matches in the platform .env,
    best candidate first."""
    n = str(name or "").upper()
    out = []

    def take(key, reason):
        if ctx.get(key) and all(key != k for k, _ in out):
            out.append((key, reason))

    if ctx.get(n):
        take(n, f"платформа .env: {n}")
    if n.startswith("LLM_"):
        take("LLM_PROVIDER_" + n[4:],
             f"платформа .env: LLM_PROVIDER_* (совпадение по имени {n})")
    if n.endswith(("_BASE_URL", "_URL", "_BASE", "_ENDPOINT")):
        port = re.search(r":(\d{2,5})", str(default or ""))
        if n.startswith("LLM_") or (port and port.group(1) == "8081"):
            take("LLM_PROVIDER_URL",
                 "платформа .env: адрес провайдера LLM_PROVIDER_URL "
                 f"(*_BASE_URL на порт {port.group(1) if port else 'LLM'})")
    if n.endswith("_DIR"):
        stem = n[:-4]
        for kw, key in (("LOG", "LOG_DIR"), ("DATA", "DATA_DIR"),
                        ("ARTIFACT", "ARTIFACTS_DIR"), ("UPLOAD", "ARTIFACTS_DIR"),
                        ("OUTPUT", "ARTIFACTS_DIR"), ("PROJECT", "PROJECTS_DIR"),
                        ("TOOLCHAIN", "MCP_TOOLCHAIN_DIR")):
            if kw in stem:
                take(key, f"путь платформы из .env: {key} (семантика *_DIR)")
                break
        else:
            take("DATA_DIR", "путь платформы из .env: DATA_DIR (семантика *_DIR)")
    return out


def hints_from_metadata(md, task_id=""):
    """(в) Hints from a task's metadata: the deploy_env the operator already
    approved, the sample passport, README/result notes. -> {VAR: {value, source}}"""
    out = {}
    if not isinstance(md, dict):
        return out
    tid = task_id or md.get("task_id") or ""
    for key, label in (("deploy_env", f"задача {tid} (deploy_env)"),
                       ("env", f"задача {tid} (env)")):
        block = md.get(key)
        if isinstance(block, dict):
            for k, v in block.items():
                if isinstance(v, (str, int, float)) and str(v).strip():
                    out[str(k).upper()] = {"value": str(v), "source": label}
    for key in ("sample_passport", "readme", "result", "notes", "run_hint"):
        blob = md.get(key)
        if blob:
            text = blob if isinstance(blob, str) else json.dumps(blob, default=str)
            for k, v in hints_from_text(text).items():
                out.setdefault(k, {"value": v,
                                   "source": f"задача {tid} ({key})"})
    return out


def hints_from_text(text):
    """'FLUX2_BASE_URL=http://host:8081' / 'export FLUX2_BASE_URL=...' inside a
    README or passport -> {VAR: value}. Values that look like credentials are
    dropped: hints are shown in the bell, secrets are not."""
    out = {}
    for m in re.finditer(r"(?P<n>[A-Z][A-Z0-9_]{1,})\s*=\s*(?P<v>[^\s'\"`,;)]+)",
                         str(text or "")):
        name, val = m.group("n"), m.group("v")
        if is_ignored(name) or is_secret(name) or not val:
            continue
        out.setdefault(name, val)
    return out


def _hint_map(hints):
    """hints may be {VAR: {value, source}}, {VAR: value} or a list of such dicts."""
    out = {}
    if isinstance(hints, dict):
        items = [hints]
    elif hints:
        items = list(hints)
    else:
        items = []
    for h in items:
        if not isinstance(h, dict):
            continue
        for k, v in h.items():
            out.setdefault(str(k).upper(), v)
    return out


def resolve_requirements(requirements, platform=None, hints=None):
    """One resolution per requirement, each with an explicit justification:
    {name, default, location, resolved, value, source, secret, redact,
     from_platform, hint, manual}. `platform` is the platform .env dict,
    `hints` a {VAR: {value, source}} map (last successful task / README)."""
    ctx = platform if isinstance(platform, dict) else platform_context()
    hint_map = _hint_map(hints)
    out = []
    for req in requirements or []:
        name = str(req.get("name") or "").upper()
        default = req.get("default")
        loc = req.get("location") or f"{req.get('file', '?')}:{req.get('line', '?')}"
        rec = {"name": name, "default": default, "location": loc,
               "lang": req.get("lang", "py"), "secret": is_secret(name),
               "resolved": False, "value": None, "source": "",
               "redact": False, "from_platform": None,
               "hint": f"код продукта: {loc}" + (f" (дефолт {default})" if default else ""),
               "manual": False}
        # (а) default written in the code, when it is a real value and does not
        # contradict the platform .env: 'http://fedora:8081' left over from
        # another machine is not the address of THIS host
        plat = _platform_matches(name, default, ctx)
        default_ok = (default is not None and not is_stub_default(default, ctx)
                      and not rec["secret"])
        stale = bool(default_ok and plat and _host_mismatch(default, ctx))
        if default_ok and not stale:
            rec.update(resolved=True, value=str(default),
                       source=f"код продукта: {loc}")
        # (б) platform .env by name / semantics
        if not rec["resolved"]:
            for key, reason in plat:
                value = str(ctx[key])
                if rec["secret"]:
                    # the value never goes through the UI: remember WHERE it is
                    rec.update(resolved=True, value=None, from_platform=key,
                               redact=True, source=reason)
                else:
                    rec.update(resolved=True, value=value, source=reason)
                break
        # (в) hints of the product's last successful task / README
        if not rec["resolved"]:
            h = hint_map.get(name)
            if isinstance(h, dict):
                val, src = h.get("value"), h.get("source", "подсказка")
            else:
                val, src = h, "подсказка из задачи/README"
            if val and not is_secret(name):
                rec.update(resolved=True, value=str(val), source=src)
        # last resort: an unverifiable code default still beats "no value"
        if not rec["resolved"] and default_ok:
            rec.update(resolved=True, value=str(default),
                       source=f"код продукта: {loc} (дефолт из кода, "
                              "адрес платформы с ним не совпал)")
        if not rec["resolved"] and rec["secret"]:
            rec["manual"] = True
        out.append(rec)
    return out


def manual_line(rec):
    """Honest line for a secret the pipeline cannot know: no value, just where
    to get it."""
    return (f"нужно значение {rec['name']}, источник: {rec.get('hint') or 'код продукта'}, "
            "впишите в .env вручную")


def proposal_line(rec):
    """'VAR=value (источник: ...)' - or the honest manual line for secrets."""
    if rec.get("redact"):
        return (f"{rec['name']}=<значение берём из {rec['source']}, "
                "через UI не показываем)")
    return f"{rec['name']}={rec['value']} (источник: {rec['source']})"


def build_env_proposal(product_name, resolutions, declared=None, existing=None,
                       task_id=None, product_id=None):
    """The bell page for a product deploy: type=env_proposal, requires_answer,
    decision only. None when there is nothing to ask: every requirement is
    already declared as PRODUCT_<NAME>_ENV_<VAR>, or an identical proposal is
    still pending (no duplicate pages for the same set of variables)."""
    declared = declared or {}
    missing = [r for r in (resolutions or [])
               if str(r.get("name") or "") not in declared]
    if not missing:
        return None
    names = sorted(str(r["name"]) for r in missing)
    digest = hashlib.sha256(
        ("|".join([str(product_name)] + names)).encode("utf-8")).hexdigest()[:12]
    note_id = f"{PROPOSAL_TYPE}-{digest}"
    for e in existing or []:
        if (isinstance(e, dict) and e.get("type") == PROPOSAL_TYPE
                and e.get("status", "pending") == "pending"
                and (e.get("id") == note_id
                     or (e.get("product") == product_name
                         and sorted(e.get("names") or []) == names))):
            return None
    values, lines, manual = {}, [], []
    for r in missing:
        if r.get("manual"):
            lines.append(manual_line(r))
            manual.append(r["name"])
        elif r.get("resolved"):
            lines.append(proposal_line(r))
            if r.get("redact"):
                values[r["name"]] = {"from_platform": r["from_platform"]}
            else:
                values[r["name"]] = r["value"]
        else:
            lines.append(manual_line(r))
            manual.append(r["name"])
    text = (f"Продукту «{product_name}» для запуска нужны переменные окружения "
            f"({len(missing)}): " + "; ".join(lines))
    return {
        "id": note_id,
        "type": PROPOSAL_TYPE,
        "requires_answer": True,
        "status": "pending",
        "product": str(product_name or ""),
        "product_id": product_id,
        "task_id": task_id,
        "names": names,
        "text": text,
        "lines": lines,
        "values": values,
        "manual": manual,
        "options": ["применить всё",
                    "применить, но <VAR>=другое",
                    "отклонить"],
        "created_at": time.time(),
    }


# --- applying the answer ------------------------------------------------------
def parse_env_answer(answer, proposal=None):
    """Operator's decision -> {"action", "values"}.
    'применить всё' | 'применить, но VAR=другое[, VAR2=ещё]' | 'отклонить'."""
    a = str(answer or "").strip()
    low = a.lower()
    if not low:
        return {"action": "noop", "values": {}}
    if low.startswith(("отклон", "отверг", "reject", "нет", "не надо", "no")):
        return {"action": "reject", "values": {}}
    values = {}
    for k, v in ((proposal or {}).get("values") or {}).items():
        values[str(k)] = v
    overrides = {}
    tail = re.split(r"\bно\b|\bbut\b", a, maxsplit=1)
    if len(tail) > 1:
        for m in re.finditer(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^,;]+)", tail[1]):
            overrides[m.group(1).upper()] = m.group(2).strip().strip('"').strip("'")
    elif "=" in a and not low.startswith(("примен", "apply", "да", "yes", "ok")):
        for m in re.finditer(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^,;]+)", a):
            overrides[m.group(1).upper()] = m.group(2).strip().strip('"').strip("'")
    values.update(overrides)
    if low.startswith(("примен", "apply", "да", "yes", "ok", "соглас")) or overrides:
        return {"action": "apply", "values": values, "overrides": overrides}
    return {"action": "noop", "values": values}


def env_line(prefix, name, value):
    return f"{prefix}{name}={value}"


def apply_env_proposal(product_name, values, env_path=None, platform=None):
    """Append PRODUCT_<NAME>_ENV_<VAR> lines to the host .env. Idempotent: a
    line that is already there with the same value is left alone, a different
    value is replaced in place (that is what 'применить, но VAR=другое' means),
    and the file is backed up to .env.bak-<ts> before the first real change.
    {'from_platform': KEY} markers are read from the platform .env at this
    moment, so a secret never passes through the UI."""
    from .product_deploy import env_prefix, host_env_path
    prefix = env_prefix(product_name)
    if not prefix:
        return {"success": False, "error": "не задано имя продукта"}
    path = env_path or host_env_path()
    ctx = platform if isinstance(platform, dict) else platform_context()
    resolved = {}
    for name, val in (values or {}).items():
        name = str(name).upper()
        if isinstance(val, dict) and val.get("from_platform"):
            key = str(val["from_platform"])
            if not ctx.get(key):
                return {"success": False,
                        "error": f"{name}: не нашли {key} в платформенном .env"}
            resolved[name] = str(ctx[key])
        elif val is None:
            continue
        else:
            resolved[name] = str(val)
    if not resolved:
        return {"success": True, "added": [], "updated": [], "unchanged": [],
                "backup": None}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    index = {}
    for i, line in enumerate(lines):
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        index[s.split("=", 1)[0].strip()] = i
    added, updated, unchanged = [], [], []
    for name in sorted(resolved):
        key = prefix + name
        want = resolved[name]
        if key in index:
            cur = lines[index[key]].strip()
            cur_val = cur.split("=", 1)[1] if "=" in cur else ""
            if cur_val == want:
                unchanged.append(name)
                continue
            lines[index[key]] = f"{key}={want}"
            updated.append(name)
        else:
            lines.append(f"{key}={want}")
            index[key] = len(lines) - 1
            added.append(name)
    if not added and not updated:
        return {"success": True, "added": added, "updated": updated,
                "unchanged": unchanged, "backup": None}
    backup = None
    if os.path.isfile(path):
        backup = f"{path}.bak-{int(time.time())}"
        try:
            shutil.copyfile(path, backup)
        except OSError:
            backup = None
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError as e:
        return {"success": False, "error": f"не удалось записать {path}: {e}"}
    return {"success": True, "added": added, "updated": updated,
            "unchanged": unchanged, "backup": backup, "env_path": path}


def apply_env_answer(product_name, answer, proposal=None, env_path=None,
                     platform=None):
    """Bell answer -> host .env. Returns the apply report (action=reject is a
    no-op that only closes the proposal)."""
    decision = parse_env_answer(answer, proposal)
    if decision["action"] != "apply":
        return {"success": True, "action": decision["action"], "added": [],
                "updated": [], "unchanged": [], "backup": None}
    report = apply_env_proposal(product_name, decision["values"],
                                env_path=env_path, platform=platform)
    report["action"] = "apply"
    report["overrides"] = decision.get("overrides") or {}
    return report
