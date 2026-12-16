"""Repo-derived auto-answers (planner-repo-context design v4, branch 7(а)).

Executable boundary — an auto-answer without a human is posted when and only
when ALL three conditions hold:

1. field ∈ ALLOWLIST (open list; replenished by one commit: field + regex + test);
2. the question text matches the field's canonical template (one regex per
   field — a finite set bound to fields, not a semantic classifier);
3. the text carries NO sensitive marker (stop-list checks the text in the
   prohibiting direction: a mixed question goes to the human even when the
   field and template passed).

A sensitive category outranks presence-in-repo and outranks the allowlist.

Reader contract (design v4 п.3): freshness is evaluated AT ANSWER TIME
(ls-remote vs local clone sha; pull only on divergence; failed pull → degraded
read with stale_source flag, never a question to the human for a fact we hold).
Failure modes are exhaustive: empty read → repo_reader_empty, crash →
repo_reader_failed, both end in awaiting_input. An empty answer is never posted.
"""
import os
import re
import shutil
import subprocess
import time

# --- boundary tables ---------------------------------------------------------

# field -> canonical question template (regex). A field without a template
# cannot exist here: the replenishment commit must carry field + regex + test.
ALLOWLIST = {
    "EXISTING_PROJECT_STRUCTURE":
        r"структур|пакет|модул|compose|xml|архитектур",
    "DEPENDENCIES":
        r"зависимост|библиотек|gradle|npm|pip|пакет-менедж|верси",
    "ENTRY_POINTS":
        r"точка входа|entry.?point|activity|main|экран запуска",
}

# sensitive markers: text-level prohibition (test 5-ter). Category outranks field.
SENSITIVE_STOP = (r"ключ|токен|пароль|секрет|cred|api.?key|endpoint|эндпоинт"
                  r"|secret|password")

# summary for the planner prompt (4 КБ) and on-demand reader answer (32 КБ)
SUMMARY_LIMIT = 4 * 1024
READER_LIMIT = 32 * 1024
TREE_TTL_SEC = int(os.environ.get("REPO_TREE_TTL_SEC", "900") or 900)
CANDIDATE_WINDOW_SEC = 30 * 24 * 3600  # replenishment counter window: a month

_MANIFESTS = ("libs.versions.toml", "build.gradle.kts", "build.gradle",
              "settings.gradle.kts", "settings.gradle", "package.json",
              "requirements.txt", "pyproject.toml", "pom.xml", "go.mod",
              "Gemfile", "composer.json")
_SKIP_DIRS = {".git", ".gradle", "build", "node_modules", "dist", "venv",
              ".venv", "__pycache__", ".idea", "out", "vendor", ".next"}


class ReaderEmpty(Exception):
    """allowlist field, template matched, but the repo has no answer."""


class ReaderFailed(Exception):
    """the read itself crashed (IO/timeout). One attempt, no retry by design."""


def classify(field, question):
    """'repo' | 'stoplist' | 'template_miss' | 'offlist' — pure function.

    offlist fields keep the legacy auto-answer chain untouched; the three
    other verdicts are the repo-context boundary and short-circuit the chain
    (a stoplist/template_miss answer must not be papered over by legacy hosts).
    """
    f = (field or "").strip().upper().replace(" ", "_")
    q = (question or "").lower()
    if f not in ALLOWLIST:
        return "offlist"
    if re.search(SENSITIVE_STOP, q):
        return "stoplist"
    if not re.search(ALLOWLIST[f], q):
        return "template_miss"
    return "repo"


# --- mirror management -------------------------------------------------------

def mirror_dir(base_dir, product_id):
    return os.path.join(base_dir, "data", "mirrors", str(product_id))


def _git(args, timeout=180):
    return subprocess.run(["git"] + args, capture_output=True, text=True,
                          timeout=timeout)


def _head_sha(d):
    r = _git(["-C", d, "rev-parse", "HEAD"], timeout=30)
    return r.stdout.strip() if r.returncode == 0 else ""


def ensure_mirror(git_url, d):
    """(ok, stale_source). Clone if absent; ls-remote vs local HEAD; pull on
    divergence. A failed pull over an existing clone degrades (stale_source),
    a failed clone is a hard failure. No background cycles: this runs in the
    planning call and at answer time only."""
    if not git_url:
        return False, False
    if not os.path.isdir(os.path.join(d, ".git")):
        os.makedirs(os.path.dirname(d), exist_ok=True)
        shutil.rmtree(d, ignore_errors=True)
        r = _git(["clone", "--depth", "1", git_url, d])
        return r.returncode == 0, False
    try:
        r = _git(["ls-remote", git_url, "HEAD"], timeout=30)
        remote = r.stdout.split()[0] if r.returncode == 0 and r.stdout else ""
    except Exception:
        remote = ""
    if not remote:
        return True, True          # ls-remote unavailable: degraded local read
    if remote == _head_sha(d):
        return True, False         # fresh, nothing to pull
    r = _git(["-C", d, "pull", "--ff-only"])
    if r.returncode != 0:
        return True, True          # pull failed: degraded, but honest
    return True, False


# --- content readers ---------------------------------------------------------

def _walk_files(d, limit_files=4000):
    out = []
    for root, dirs, files in os.walk(d):
        dirs[:] = [x for x in dirs if x not in _SKIP_DIRS and not x.startswith(".")]
        for fn in files:
            out.append(os.path.relpath(os.path.join(root, fn), d))
            if len(out) >= limit_files:
                return out
    return sorted(out)


def _section_manifests(d):
    parts = []
    for rel in _walk_files(d):
        base = os.path.basename(rel)
        if base in _MANIFESTS and rel.count("/") <= 3:
            try:
                with open(os.path.join(d, rel), encoding="utf-8",
                          errors="replace") as fh:
                    body = fh.read(8 * 1024)
                parts.append(f"### {rel}\n{body}")
            except OSError:
                continue
    return "\n".join(parts)


def _section_tree(d):
    dirs = set()
    for rel in _walk_files(d):
        segs = rel.split("/")[:-1]
        for i in range(1, min(len(segs), 3) + 1):
            dirs.add("/".join(segs[:i]))
    top = sorted(dirs)[:400]
    return "dirs:\n" + "\n".join(top) if top else ""


_ENTRY_PATTERNS = (re.compile(r"(MainActivity|Activity|ViewModel|Application)"
                              r"[A-Za-z0-9_]*\.(kt|java)$"),
                   re.compile(r"^(main|app|index|server|manage|wsgi|asgi)\.(py|js|ts|go)$"),
                   re.compile(r"(AndroidManifest\.xml|Main\.kt)$"))


def _section_entries(d):
    hits = [rel for rel in _walk_files(d)
            if any(p.search(os.path.basename(rel)) or p.search(rel)
                   for p in _ENTRY_PATTERNS)]
    return "entry candidates:\n" + "\n".join(sorted(hits)[:400]) if hits else ""


def _assemble(sections, limit):
    """Priority order is the caller's: keep whole sections until the limit;
    the section that crosses it is cut, everything after it is dropped."""
    out, used, truncated = [], 0, False
    for sec in sections:
        if not sec:
            continue
        block = sec + "\n"
        if used + len(block) <= limit:
            out.append(block)
            used += len(block)
            continue
        room = limit - used
        if room > 0:
            out.append(block[:room] + "\n…[truncated]\n")
        else:
            out.append("…[truncated]\n")
        truncated = True
        break
    return "".join(out), truncated


def read_field(d, field, limit=READER_LIMIT):
    """(text, truncated) for an allowlist field from the FULL mirror.
    Raises ReaderEmpty when the repo genuinely has no answer, ReaderFailed
    when the read itself crashed. Never returns empty text."""
    f = (field or "").strip().upper()
    try:
        if f == "DEPENDENCIES":
            sections = [_section_manifests(d)]
        elif f == "ENTRY_POINTS":
            sections = [_section_entries(d), _section_manifests(d)]
        else:  # EXISTING_PROJECT_STRUCTURE (and future structural fields):
            # manifest first by the agreed cut priority, then tree, then classes
            sections = [_section_manifests(d), _section_tree(d),
                        _section_entries(d)]
        text, truncated = _assemble(sections, limit)
    except (OSError, subprocess.SubprocessError) as e:
        raise ReaderFailed(str(e)[:200])
    if not text.strip():
        raise ReaderEmpty(f)
    return text, truncated


# --- summary cache (platform_state, key = commit-sha, TTL axis = pull time) --

def cached_summary(get_state, set_state, key, ttl=TREE_TTL_SEC):
    """(tree_or_None, fresh) — pure w.r.t. storage functions (spy-able)."""
    st = None
    try:
        st = get_state(key)
    except Exception as e:
        print(f"⚠️ repo_context.cached_summary get_state: {e}")
    if not st or not st.get("tree"):
        return None, False
    if time.time() - float(st.get("pulled_at", 0)) >= ttl:
        return None, False          # TTL expired: caller must re-pull first
    return st["tree"], True


def store_summary(set_state, key, sha, tree, pulled_at=None):
    try:
        set_state(key, {"sha": sha, "tree": tree,
                        "pulled_at": pulled_at or time.time()})
    except Exception as e:
        print(f"⚠️ repo_context.store_summary set_state: {e}")


def build_summary(d, limit=SUMMARY_LIMIT):
    """PRODUCT TREE for the planner prompt: manifests whole → module tree →
    top-40 entry classes, ≤4 КБ (cut priority is baked into _assemble)."""
    entries = _section_entries(d)
    top40 = "\n".join(entries.splitlines()[:41])
    text, _ = _assemble([_section_manifests(d), _section_tree(d), top40], limit)
    return text


# --- replenishment counter (design: open allowlist with an artifact process) --

def note_candidate(get_state, set_state, field, question, key="clarify_candidates"):
    """Count an offlist pending question; on the 2nd hit in a month emit the
    verdict event name: 'allowlist_candidate' (operator commits field+regex+
    test) or 'allowlist_rejection' (sensitive category — never enters the list).
    Returns the event name on threshold, else None."""
    q = (question or "").lower()
    try:
        st = get_state(key) or {}
    except Exception as e:
        print(f"⚠️ repo_context.note_candidate get_state: {e}")
        return None
    now = time.time()
    cut = now - CANDIDATE_WINDOW_SEC
    f = (field or "").strip().upper()
    # sensitive questions are not structural candidates: they are gated out
    # of the replenishment by category, before counting.
    if re.search(SENSITIVE_STOP, q):
        if len([t for t in (st.get("_sensitive") or []) if t > cut]) >= 1:
            return "allowlist_rejection"
        st["_sensitive"] = (st.get("_sensitive") or []) + [now]
        st["_sensitive"] = [t for t in st["_sensitive"] if t > cut]
        try:
            set_state(key, st)
        except Exception as e:
            print(f"⚠️ repo_context.note_candidate set_state: {e}")
        return None
    hits = [t for t in (st.get(f) or []) if t > cut]
    hits.append(now)
    st[f] = hits
    try:
        set_state(key, st)
    except Exception as e:
        print(f"⚠️ repo_context.note_candidate set_state: {e}")
        return None
    return "allowlist_candidate" if len(hits) >= 2 else None
