"""Products: permanent homes for results the requestor chose to keep.

GitHub is the source of truth: import_product creates/links a github repo
(owner GITHUB_OWNER) and sets mirror_url = work_url = github_url = github.
The bare repo on the artifact host (.187, same ssh access as mcp-results) is
a BACKUP mirror: after import/publish/deploy the pipeline pushes github there
(git push --mirror) and logs a mirror_synced event into the product activity.
Without GITHUB_PAT a product may sit on .187 as primary, but explicitly:
origin='ssh_fallback' + a warning, never silently.

Nothing here is ever called from a task pipeline: publishing requires
confirm='publish' (UI button / bell action by a human).

Ported from the team's prototype (task-1795202524381) onto platform rails:
postgres storage, mirrors on .187 via ssh, PAT from /root/qwen/base/.env.
"""
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

RESULTS_LOCAL = "/tmp/mcp-vibe-coding-git/repo"
SSH_TARGET = os.environ.get("PROJECTS_SSH") or None
PROJECTS_DIR = os.environ.get("PROJECTS_DIR") or None
GITHUB_OWNER = os.environ.get("GITHUB_OWNER", "in40")
GITHUB_API = "https://api.github.com"
PAT_FILE = (os.environ.get("BASE_DIR") or str(Path(__file__).resolve().parents[3])) + "/.env"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
GIT_ID = ["-c", "user.name=it-lead", "-c", "user.email=it-lead@pipeline.local"]

_pat_cache = None


def get_pat():
    global _pat_cache
    if _pat_cache is not None:
        return _pat_cache or None
    tok = os.environ.get("GITHUB_PAT", "").strip()
    if not tok and os.path.isfile(PAT_FILE):
        for line in open(PAT_FILE, errors="replace"):
            line = line.strip()
            if line and not line.startswith("#") and line.startswith("GITHUB_PAT="):
                tok = line.split("=", 1)[1].strip().strip('"').strip("'")
                break
    _pat_cache = tok
    return tok or None


def redact(text):
    text = str(text or "")
    pat = _pat_cache
    if pat:
        text = text.replace(pat, "***PAT***")
    text = re.sub(r"x-access-token:[^@\s/]+@", "x-access-token:***@", text)
    text = re.sub(r"github_pat_[A-Za-z0-9_]{20,}", "***PAT***", text)
    text = re.sub(r"ghp_[A-Za-z0-9]{36}", "***PAT***", text)
    return text


def _sql(conn):
    conn.cursor().execute(
        "CREATE TABLE IF NOT EXISTS products("
        "id serial PRIMARY KEY, name text UNIQUE, description text, "
        "mirror_url text, github_url text, visibility text DEFAULT 'private', "
        "status text DEFAULT 'draft', created_at timestamptz DEFAULT now(), "
        "published_at timestamptz, result text)")
    # upstream provenance: where an imported product came from, and whether we
    # can ever push back to it (third-party repos: pull-only, read-only)
    cur = conn.cursor()
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS upstream_url text")
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS "
                "upstream_readonly boolean NOT NULL DEFAULT false")
    # Variant A: one repo is the source of truth for both the runtime and the
    # coder. work_url = where branches/PRs go (usually the GitHub repo we run
    # from); mirror_url stays as the legacy .187 copy.
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS work_url text")
    # product activity log (jsonb events: mirror_synced, migrated_to_github, ...)
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS activity jsonb "
                "NOT NULL DEFAULT '[]'::jsonb")
    # optional declared runtime-env var names (PRODUCT_<NAME>_ENV_* hint source)
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS required_env "
                "jsonb NOT NULL DEFAULT '[]'::jsonb")
    conn.commit()
    # product runtime registry (deploy_container/deploy_port/deploy_url/...):
    # guaranteed here too, not only during a deploy run - existing products get
    # the columns on the first touch of the products module (idempotent ALTER).
    try:
        from . import product_deploy
        product_deploy.ensure_schema(conn)
    except Exception as _sil_e:  # P11: silent swallow made visible
        print(f"⚠️ except-pass products.py:96: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")


def urls(conn, product_id):
    """(name, base_url, work_url, upstream_readonly) for a product.

    base_url = what a task builds ON TOP of. For our own products that is the
    same repo we run from (no more stale .187 snapshot); for a read-only
    upstream it is the upstream, while work goes to our fork.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT name, mirror_url, github_url, work_url, upstream_url, "
                    "upstream_readonly FROM products WHERE id=%s", (int(product_id),))
        row = cur.fetchone()
    conn.commit()
    if not row:
        return None
    name, mirror, github, work, upstream, ro = row
    work = (work or github or mirror or "").strip()
    base = (upstream or "").strip() if ro else work
    return {"name": name, "base_url": base or work, "work_url": work,
            "upstream_readonly": bool(ro)}


def _run(args, timeout=180, cwd=None):
    return subprocess.run(args, capture_output=True, text=True,
                          timeout=timeout, cwd=cwd)


def _ssh_git(args, timeout=180):
    if not SSH_TARGET:
        raise RuntimeError("products mirror not configured: set PROJECTS_SSH "
                           "(user@host) and PROJECTS_DIR in .env")
    return _run(["ssh", SSH_TARGET, "git", *args], timeout=timeout)


def _mirror_url(name):
    if not SSH_TARGET or not PROJECTS_DIR:
        raise RuntimeError("products mirror not configured: set PROJECTS_SSH "
                           "(user@host) and PROJECTS_DIR in .env")
    return f"ssh://{SSH_TARGET}{PROJECTS_DIR}/{name}.git"


def _mirror_has_commits(mirror_url):
    r = _run(["git", "ls-remote", "--heads", mirror_url], timeout=60)
    return r.returncode == 0 and bool(r.stdout.strip())


def _backup_url(name):
    """Backup .187 mirror url for a product; None when PROJECTS_SSH/DIR unset."""
    if not SSH_TARGET or not PROJECTS_DIR:
        return None
    return f"ssh://{SSH_TARGET}{PROJECTS_DIR}/{name}.git"


def _log_event(conn, product_id, event, detail=""):
    """Append one event to the product's activity (jsonb array). Best-effort."""
    try:
        cur = conn.cursor()
        cur.execute(
            "UPDATE products SET activity = "
            "COALESCE(activity,'[]'::jsonb) || jsonb_build_array(%s::jsonb) "
            "WHERE id=%s",
            (json.dumps({"ts": int(time.time()), "event": event,
                         "detail": str(detail or "")[:300]}), int(product_id)))
        conn.commit()
        cur.close()
    except Exception as _sil_e:  # P11: silent swallow made visible
        print(f"⚠️ except-pass products.py:164: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")


# ---------------------------------------------------------------- consistency
MIRROR_DIVERGES = ("product mirror расходится с github "
                   "(риск stale-tree PR)")


def consistency_warnings(mirror_url, work_url, github_url):
    """Compare mirror_url/work_url/github_url: a mirror that is not the github
    repo (while github is known) means the pipeline may seed stale trees."""
    w = []
    m = (mirror_url or "").strip()
    wk = (work_url or "").strip()
    g = (github_url or "").strip()
    if m and g and m != g:
        w.append(MIRROR_DIVERGES)
    if wk and g and wk != g:
        w.append("product work_url расходится с github (задачи могут сидеть "
                 "на другом дереве)")
    return w


def check_consistency(conn, product_id):
    _sql(conn)
    cur = conn.cursor()
    cur.execute("SELECT name, mirror_url, work_url, github_url FROM products "
                "WHERE id=%s", (int(product_id),))
    row = cur.fetchone()
    conn.commit()
    cur.close()
    if not row:
        return {"success": False, "error": f"product {product_id} not found"}
    w = consistency_warnings(row[1], row[2], row[3])
    return {"success": True, "id": int(product_id), "name": row[0],
            "ok": not w, "warnings": w,
            "mirror_url": row[1] or "", "work_url": row[2] or "",
            "github_url": row[3] or ""}


def _push_mirror(src, dst):
    """git clone --mirror src -> push --mirror dst. Returns (ok, error)."""
    tmp = tempfile.mkdtemp(prefix="prod-push-")
    try:
        work = os.path.join(tmp, "m")
        c = _run(["git", "clone", "--mirror", "--", src, work], timeout=600)
        if c.returncode != 0:
            return False, redact(c.stderr)[:200]
        p = _run(["git", "-C", work, "push", "--mirror", dst], timeout=600)
        if p.returncode != 0:
            return False, redact(p.stderr)[:200]
        return True, ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def sync_backup_mirror(conn, product_id):
    """Push the product's github repo into the backup .187 mirror and log a
    mirror_synced event. Called after import/publish/deploy. Best-effort:
    returns a dict, never raises."""
    try:
        cur = conn.cursor()
        cur.execute("SELECT name, github_url, mirror_url FROM products "
                    "WHERE id=%s", (int(product_id),))
        row = cur.fetchone()
        conn.commit()
        cur.close()
    except Exception:
        return {"success": False, "error": "product not readable"}
    if not row:
        return {"success": False, "error": "product not found"}
    name, gh, mirror = row
    backup = _backup_url(name)
    src = (gh or "").strip() or (mirror or "").strip()
    if not backup or not src or backup == src:
        return {"success": False, "skipped": True,
                "reason": "нет github-репо или backup-зеркала"}
    ok, err = _push_mirror(auth_push_url(src) or src, backup)
    if not ok:
        return {"success": False, "error": err}
    _log_event(conn, product_id, "mirror_synced", f"github -> backup {backup}")
    return {"success": True, "backup_url": backup}


def list_products(conn):
    _sql(conn)
    cur = conn.cursor()
    cur.execute("SELECT id, name, description, mirror_url, github_url, "
                "visibility, status, EXTRACT(EPOCH FROM created_at), result, "
                "upstream_url, upstream_readonly, work_url "
                "FROM products ORDER BY id DESC")
    out = [{"id": r[0], "name": r[1], "description": r[2] or "",
            "mirror_url": r[3], "github_url": r[4], "visibility": r[5],
            "status": r[6], "created_at": float(r[7]), "result": r[8] or "",
            "upstream_url": r[9] or "", "upstream_readonly": bool(r[10]),
            "work_url": r[11] or "",
            "consistency_warnings": consistency_warnings(r[3], r[11], r[4])}
           for r in cur.fetchall()]
    conn.commit()
    cur.close()
    return out


def migrate_products_to_github(conn):
    """Explicit migration (CLI/endpoint, NOT on every start) of products still
    sitting on the .187 ssh mirror over to github:

    * mirror_url points at .187 and a github repo with the same name exists:
      - github empty  -> push the .187 content into github;
      - github not empty -> github wins, push it back into .187;
      then mirror_url = work_url = github_url = github.
    * no github repo with that name -> action='needs_github_repo', nothing
      is touched (products 1/3/7 may live here).

    Returns {"success": True, "report": [{id, name, action}, ...]}.
    """
    _sql(conn)
    cur = conn.cursor()
    cur.execute("SELECT id, name, mirror_url FROM products ORDER BY id")
    rows = cur.fetchall()
    conn.commit()
    report = []
    for pid, name, mirror in rows:
        entry = {"id": pid, "name": name, "action": "skipped"}
        mirror = (mirror or "").strip()
        if not (SSH_TARGET and SSH_TARGET in mirror):
            if "github.com" in mirror:
                entry["action"] = "already_github"
            report.append(entry)
            continue
        if not get_pat():
            entry["action"] = "needs_github_pat"
            report.append(entry)
            continue
        if not _github_repo_exists(name):
            entry["action"] = "needs_github_repo"
            report.append(entry)
            continue
        gh_url = f"https://github.com/{GITHUB_OWNER}/{name}"
        gh_auth = auth_push_url(gh_url) or gh_url
        if _mirror_has_commits(gh_auth):
            ok, err = _push_mirror(gh_auth, mirror)
            entry["action"] = ("migrated_github_wins" if ok
                               else f"github_to_ssh_failed: {err}")
        else:
            ok, err = _push_mirror(mirror, gh_auth)
            entry["action"] = ("migrated_github_seeded" if ok
                               else f"ssh_to_github_failed: {err}")
        if ok:
            cur.execute("UPDATE products SET mirror_url=%s, work_url=%s, "
                        "github_url=%s WHERE id=%s",
                        (gh_url, gh_url, gh_url, pid))
            conn.commit()
            _log_event(conn, pid, "migrated_to_github", gh_url)
        report.append(entry)
    cur.close()
    return {"success": True, "report": report}


def env_status(conn, product_id):
    """Which runtime-env vars does this product expect, and which are set?
    Presence only - values NEVER leave the server. Expected = PRODUCT_<NAME>_ENV_*
    keys declared in the host .env + the product's required_env (jsonb) names."""
    _sql(conn)
    cur = conn.cursor()
    cur.execute("SELECT name, required_env FROM products WHERE id=%s",
                (int(product_id),))
    row = cur.fetchone()
    conn.commit()
    cur.close()
    if not row:
        return {"success": False, "error": f"product {product_id} not found"}
    name, required = row
    if isinstance(required, str):
        try:
            required = json.loads(required or "[]")
        except ValueError:
            required = []
    from . import product_deploy
    prefix = product_deploy.env_prefix(name)
    raw = product_deploy.parse_env_file(product_deploy.host_env_path())
    expected = {}
    if prefix:
        for k, v in raw.items():
            if k.startswith(prefix) and len(k) > len(prefix):
                expected[k] = bool(str(v).strip())
        for extra in (required or []):
            var = str(extra or "").strip()
            if not var:
                continue
            key = var if var.startswith(prefix) else prefix + var
            expected.setdefault(key, bool(str(raw.get(key, "")).strip()))
    items = [{"var": k, "set": bool(v)} for k, v in sorted(expected.items())]
    return {"success": True, "id": int(product_id), "name": name,
            "total": len(items), "set": sum(1 for i in items if i["set"]),
            "expected": items,
            "missing": [i["var"] for i in items if not i["set"]]}


def _github_link_repo(name, description="", private=True):
    """Create (or link, when it already exists) the product's github repo.
    Returns (url, error)."""
    pat = get_pat()
    if not pat:
        return None, "GITHUB_PAT not configured"
    code, payload = _github_create_repo(pat, name, private,
                                        description or f"product {name}")
    if code in (200, 201) or (code == 422 and "already exists" in json.dumps(payload)):
        return f"https://github.com/{GITHUB_OWNER}/{name}", None
    return None, (f"github create failed {code}: "
                  f"{redact(json.dumps(payload))[:200]}")


def _github_repo_exists(name):
    """Does github.com/<GITHUB_OWNER>/<name> exist? (PAT required)."""
    pat = get_pat()
    if not pat:
        return False
    req = urllib.request.Request(
        f"{GITHUB_API}/repos/{GITHUB_OWNER}/{name}",
        headers={"Authorization": f"Bearer {pat}",
                 "Accept": "application/vnd.github+json",
                 "User-Agent": "it-lead-products"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status == 200
    except Exception:
        return False


def import_product(conn, name, description="", source_url="", seed_task_id="",
                   adopt_existing=False, readonly=False):
    _sql(conn)
    name = (name or "").strip()
    if not NAME_RE.match(name):
        return {"success": False,
                "error": f"name must match {NAME_RE.pattern}"}
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM products WHERE name=%s", (name,))
    if cur.fetchone() and not adopt_existing:
        cur.close()
        return {"success": False, "error": f"product {name!r} already exists"}
    cur.close()

    pat = get_pat()
    backup = _backup_url(name)
    warning = ""
    gh_url = None
    if pat:
        # github is the source of truth: create/link the repo, seed goes there
        gh_url, err = _github_link_repo(name, description)
        if err:
            return {"success": False, "error": err}
        primary, origin = gh_url, "github"
    else:
        # no PAT: .187 as primary is allowed, but explicitly, not silently
        try:
            primary = _mirror_url(name)
        except RuntimeError as e:
            return {"success": False, "error": str(e)}
        backup = primary
        origin = "ssh_fallback"
        warning = ("GITHUB_PAT не задан — github не может быть источником "
                   "правды; продукт посажен на .187 (ssh_fallback). "
                   "Заведите PAT и выполните миграцию (POST /api/products/migrate).")
    push_target = auth_push_url(primary) or primary

    need_seed = True
    if not pat:
        if adopt_existing and _mirror_has_commits(primary):
            need_seed = False
            origin = "adopted existing mirror"
        else:
            init = _ssh_git(["init", "--bare", "-b", "main",
                             f"{PROJECTS_DIR}/{name}.git"])
            if init.returncode != 0:
                return {"success": False, "error": redact(init.stderr)[:200]}
    elif adopt_existing and _mirror_has_commits(push_target):
        need_seed = False
        origin = "adopted existing github repo"

    if need_seed:
        if source_url:
            tmp = tempfile.mkdtemp(prefix="prod-import-")
            try:
                c = _run(["git", "clone", "--mirror", "--", source_url,
                          os.path.join(tmp, "m")], timeout=600)
                if c.returncode != 0:
                    return {"success": False, "error": redact(c.stderr)[:200]}
                p = _run(["git", "-C", os.path.join(tmp, "m"), "push", "--mirror",
                          push_target], timeout=600)
                if p.returncode != 0:
                    return {"success": False, "error": redact(p.stderr)[:200]}
                origin = f"source_url={source_url}"
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        elif seed_task_id:
            seed = os.path.join(RESULTS_LOCAL, "results", seed_task_id)
            if not os.path.isdir(seed):
                return {"success": False,
                        "error": f"results/{seed_task_id} not found locally"}
            tmp = tempfile.mkdtemp(prefix="prod-seed-")
            try:
                work = os.path.join(tmp, "w")
                shutil.copytree(seed, work,
                                ignore=shutil.ignore_patterns(".git", "docs"))
                for cmd in (["init", "-b", "main"], ["add", "-A"],
                            GIT_ID + ["commit", "-m",
                                      f"seed {name} from results/{seed_task_id}"],
                            ["push", "--", push_target, "main:main"]):
                    r = _run(["git", *cmd], cwd=work)
                    if r.returncode != 0:
                        return {"success": False, "error": redact(r.stderr)[:200]}
                origin = f"seed_task_id={seed_task_id}"
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        elif adopt_existing and pat and backup and _mirror_has_commits(backup):
            # adopt the old .187 mirror content into github
            ok, err2 = _push_mirror(backup, push_target)
            if not ok:
                return {"success": False, "error": err2}
            origin = "adopted existing .187 mirror"

    cur = conn.cursor()
    cur.execute(
        "INSERT INTO products(name, description, mirror_url, work_url, "
        "github_url, status, upstream_url, upstream_readonly) "
        "VALUES (%s,%s,%s,%s,%s,'draft',%s,%s) ON CONFLICT (name) DO UPDATE SET "
        "description=EXCLUDED.description, mirror_url=EXCLUDED.mirror_url, "
        "work_url=EXCLUDED.work_url, github_url=EXCLUDED.github_url "
        "RETURNING id",
        (name, description, primary, primary, gh_url,
         source_url or None, bool(readonly)))
    pid = cur.fetchone()[0]
    cur.execute("UPDATE products SET result=%s WHERE id=%s",
                (f"imported: {origin}"[:400], pid))
    conn.commit()
    cur.close()

    # .187 is the backup mirror: make sure the bare repo exists and github is
    # pushed into it (mirror_synced in the product activity). Best-effort.
    if pat and backup and backup != primary:
        try:
            _ssh_git(["init", "--bare", "-b", "main",
                      f"{PROJECTS_DIR}/{name}.git"])
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass products.py:510: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        sync_backup_mirror(conn, pid)

    return {"success": True, "id": pid, "name": name, "mirror_url": primary,
            "work_url": primary, "github_url": gh_url,
            "mirror_ready": _mirror_has_commits(push_target),
            "origin": origin, "warning": warning,
            "consistency": consistency_warnings(primary, primary, gh_url)}


def _github_create_repo(pat, repo, private, description):
    body = json.dumps({"name": repo, "description": description,
                       "private": bool(private), "auto_init": False}).encode()
    req = urllib.request.Request(
        GITHUB_API + "/user/repos", data=body, method="POST",
        headers={"Authorization": f"Bearer {pat}",
                 "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json",
                 "User-Agent": "it-lead-products"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode() or "{}")
        except Exception:
            payload = {}
        return e.code, payload


def _owner_repo(url):
    """owner/repo from any GitHub url form (https, ssh, with .git)."""
    m = re.search(r"github\.com[:/]([^/]+)/([^/.#?]+)", url or "")
    return (m.group(1), re.sub(r"\.git$", "", m.group(2))) if m else (None, None)


def auth_push_url(url):
    """https url with the PAT embedded, for git push to our own GitHub repo."""
    owner, repo = _owner_repo(url)
    pat = get_pat()
    if not (owner and pat):
        return None
    return f"https://x-access-token:{pat}@github.com/{owner}/{repo}.git"


def open_pr(conn, product_id, branch, title, body="", base=None):
    """Open a pull request in the product's work repo. Never merges anything:
    merging stays a human action, which is the whole point of variant A."""
    u = urls(conn, product_id)
    if not u:
        return {"success": False, "error": f"product {product_id} not found"}
    owner, repo = _owner_repo(u["work_url"])
    pat = get_pat()
    if not (owner and repo and pat):
        return {"success": False,
                "error": f"не могу открыть PR: work_url={redact(u['work_url'])} "
                         "(нужен github-репозиторий у продукта) и GITHUB_PAT в .env"}
    payload = json.dumps({"title": title[:240], "head": branch,
                          "base": base or "main", "body": body[:60000]}).encode()
    req = urllib.request.Request(
        f"{GITHUB_API}/repos/{owner}/{repo}/pulls", data=payload, method="POST",
        headers={"Authorization": f"Bearer {pat}",
                 "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json",
                 "User-Agent": "it-lead-products"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            out = json.loads(resp.read().decode() or "{}")
        return {"success": True, "pr_url": out.get("html_url"),
                "number": out.get("number"), "repo": f"{owner}/{repo}"}
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode() or "{}")
        except Exception:
            detail = {}
        return {"success": False, "status": e.code,
                "error": redact(str(detail.get("message") or detail))[:300]}
    except Exception as e:
        return {"success": False, "error": redact(str(e))[:300]}


def update_pr(conn, product_id, number, body):
    """P11: rework must refresh the PR body — the new gates/traceability/
    rework notes ride in it; a stale body misleads the human reviewer.
    Title untouched; merging stays a human action."""
    u = urls(conn, product_id)
    if not u or not number:
        return {"success": False, "error": "no product or pr number"}
    owner, repo = _owner_repo(u["work_url"])
    pat = get_pat()
    if not (owner and repo and pat):
        return {"success": False, "error": "no owner/repo/pat"}
    payload = json.dumps({"body": body[:60000]}).encode()
    req = urllib.request.Request(
        f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{number}",
        data=payload, method="PATCH",
        headers={"Authorization": f"Bearer {pat}",
                 "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json",
                 "User-Agent": "it-lead-products"})
    try:
        with urllib.request.urlopen(req, timeout=60):
            return {"success": True}
    except Exception as e:
        return {"success": False, "error": redact(str(e))[:200]}


def publish_product(conn, product_id, github_repo, private=True, confirm="",
                    force=False):
    if confirm != "publish":
        return {"success": False,
                "error": "publish requires explicit human confirm='publish'"}
    _sql(conn)
    cur = conn.cursor()
    cur.execute("SELECT name, description, mirror_url, status, github_url "
                "FROM products WHERE id=%s", (product_id,))
    row = cur.fetchone()
    if not row:
        cur.close()
        return {"success": False, "error": "product not found"}
    name, desc, mirror, status, existing = row
    republish = bool(existing) and status == "published"
    if not _mirror_has_commits(mirror):
        cur.close()
        return {"success": False, "error": "mirror is empty — nothing to publish"}
    pat = get_pat()
    if not pat:
        cur.close()
        return {"success": False, "error": "GITHUB_PAT not configured"}

    if republish:
        m = re.search(r"github\.com/([^/]+)/([^/.]+)", existing)
        if not m:
            cur.close()
            return {"success": False, "error": f"bad github_url: {existing}"}
        owner, repo = m.group(1), m.group(2)
    else:
        github_repo = (github_repo or name).strip().removesuffix(".git")
        if "/" in github_repo:
            owner, _, repo = github_repo.partition("/")
        else:
            owner, repo = GITHUB_OWNER, github_repo
        code, payload = _github_create_repo(pat, repo, private,
                                            desc or f"product {repo}")
        if code == 422 and "already exists" in json.dumps(payload):
            pass  # reuse existing repo
        elif code not in (200, 201):
            cur.close()
            return {"success": False,
                    "error": f"github create failed {code}: {redact(json.dumps(payload))[:200]}"}

    tmp = tempfile.mkdtemp(prefix="prod-publish-")
    try:
        work = os.path.join(tmp, "w")
        c = _run(["git", "clone", "--", auth_push_url(mirror) or mirror, work],
                 timeout=300)
        if c.returncode != 0:
            return {"success": False, "error": redact(c.stderr)[:200]}
        auth_url = f"https://x-access-token:{pat}@github.com/{owner}/{repo}.git"
        _run(["git", "-C", work, "remote", "add", "gh", auth_url])
        push_cmd = ["git", "-C", work, "push"] + (["--force"] if force else []) + ["gh", "HEAD:main"]
        p = _run(push_cmd, timeout=600)
        if p.returncode != 0:
            msg = redact(p.stderr)[:300]
            if not force and ("rejected" in msg or "fetch first" in msg):
                msg += (" — удалённый репозиторий содержит другую историю; "
                        "повторите с force=true, чтобы перезаписать")
            return {"success": False, "error": msg}
        url = f"https://github.com/{owner}/{repo}"
        cur.execute("UPDATE products SET github_url=%s, status='published', "
                    "visibility=%s, published_at=now(), result=%s WHERE id=%s",
                    (url, "private" if private else "public",
                     f"published to {url}", product_id))
        conn.commit()
        cur.close()
        # .187 stays the backup mirror: push github there (best-effort)
        sync_backup_mirror(conn, product_id)
        return {"success": True, "github_url": url,
                "consistency": consistency_warnings(mirror, mirror, url)}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- upstream sync
# A mirror can have an upstream (imported source_url, or our own github_url).
# Sync is always human-triggered: check first (read-only diagnosis), then pull
# with an explicit mode. Every pull tags the mirror pre-sync-<ts> so any
# mistake is one rollback away. read-only upstreams are pull-only by design —
# nothing here ever pushes to upstream.

def _load_product(cur, product_id):
    cur.execute("SELECT name, mirror_url, upstream_url, github_url, "
                "upstream_readonly FROM products WHERE id=%s", (product_id,))
    return cur.fetchone()


def _upstream_branch(up_url):
    r = _run(["git", "ls-remote", "--symref", up_url, "HEAD"], timeout=60)
    m = re.search(r"refs/heads/(\S+)", r.stdout or "")
    return m.group(1) if m else "main"


def _prep_clone(mirror, up):
    """Clone mirror + add 'up' remote; returns (work, branch) or (None, err)."""
    tmp = tempfile.mkdtemp(prefix="prod-upsync-")
    work = os.path.join(tmp, "w")
    c = _run(["git", "clone", "--", mirror, work], timeout=600)
    if c.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        return None, redact(c.stderr)[:200]
    _run(["git", "-C", work, "remote", "add", "up", up], timeout=60)
    br = _upstream_branch(up)
    f = _run(["git", "-C", work, "fetch", "-q", "up", br], timeout=600)
    if f.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        return None, f"upstream fetch failed: {redact(f.stderr)[:150]}"
    return (work, br), None


def check_upstream(conn, product_id):
    """Read-only diagnosis: how do mirror and upstream differ?"""
    _sql(conn)
    cur = conn.cursor()
    row = _load_product(cur, product_id)
    conn.commit()
    cur.close()
    if not row:
        return {"success": False, "error": f"product {product_id} not found"}
    name, mirror, up_url, gh_url, ro = row
    up = up_url or gh_url or ""
    if not up:
        return {"success": False,
                "error": "нет upstream: импортируйте с source_url или опубликуйте"}
    prepped, err = _prep_clone(mirror, up)
    if err:
        return {"success": False, "error": err}
    work, br = prepped
    try:
        lr = _run(["git", "-C", work, "rev-list", "--left-right", "--count",
                   f"HEAD...up/{br}"], timeout=60)
        ahead, behind = (int(x) for x in lr.stdout.split())
        verdict = ("up_to_date" if not (ahead or behind) else
                   "behind" if behind and not ahead else
                   "ahead_only" if ahead and not behind else "diverged")
        up_commits = _run(["git", "-C", work, "log", "--oneline", "-n", "30",
                           f"HEAD..up/{br}"], timeout=60).stdout.splitlines()
        our_commits = _run(["git", "-C", work, "log", "--oneline", "-n", "30",
                            f"up/{br}..HEAD"], timeout=60).stdout.splitlines()
        diffstat = _run(["git", "-C", work, "diff", "--stat", "HEAD",
                         f"up/{br}"], timeout=120).stdout
        tags = _run(["git", "-C", work, "tag", "-l", "pre-sync-*",
                     "--sort=-refname"], timeout=60).stdout.splitlines()
        return {"success": True, "name": name, "upstream": up, "branch": br,
                "readonly": bool(ro), "verdict": verdict, "ahead": ahead,
                "behind": behind, "upstream_commits": up_commits,
                "our_commits": our_commits, "diffstat": diffstat[-3000:],
                "tags": tags[:10]}
    finally:
        shutil.rmtree(os.path.dirname(work), ignore_errors=True)


def pull_upstream(conn, product_id, mode="ff", confirm=""):
    """Apply upstream into the mirror. Modes: ff | merge | rebase | overwrite.
    overwrite (throw away our commits) requires confirm == product name.
    Always tags the mirror pre-sync-<ts> before touching main."""
    if mode not in ("ff", "merge", "rebase", "overwrite"):
        return {"success": False, "error": f"bad mode {mode!r}"}
    _sql(conn)
    cur = conn.cursor()
    row = _load_product(cur, product_id)
    conn.commit()
    if not row:
        cur.close()
        return {"success": False, "error": f"product {product_id} not found"}
    name, mirror, up_url, gh_url, ro = row
    up = up_url or gh_url or ""
    if not up:
        cur.close()
        return {"success": False, "error": "нет upstream у продукта"}
    if mode == "overwrite" and confirm != name:
        cur.close()
        return {"success": False,
                "error": f"overwrite теряет наши коммиты — введите имя продукта "
                         f"({name!r}) для подтверждения"}
    prepped, err = _prep_clone(mirror, up)
    if err:
        cur.close()
        return {"success": False, "error": err}
    work, br = prepped
    try:
        lr = _run(["git", "-C", work, "rev-list", "--left-right", "--count",
                   f"HEAD...up/{br}"], timeout=60)
        ahead, behind = (int(x) for x in lr.stdout.split())
        if behind == 0:
            return {"success": True, "detail": "уже актуально: новых коммитов "
                                               "в upstream нет"}
        if mode == "ff" and ahead > 0:
            return {"success": False,
                    "error": f"расхождение (наши {ahead}, их {behind}): "
                             "выберите merge, rebase или overwrite"}
        # insurance tag on the mirror BEFORE any change
        tag = f"pre-sync-{int(time.time())}"
        t = _run(["git", "-C", work, "tag", tag], timeout=60)
        _run(["git", "-C", work, "push", "--quiet", "origin", f"refs/tags/{tag}"],
             timeout=120)
        if t.returncode != 0:
            return {"success": False, "error": "не удалось поставить pre-sync тег"}

        def conflicts():
            return _run(["git", "-C", work, "diff", "--name-only",
                         "--diff-filter=U"], timeout=60).stdout.splitlines()

        if mode == "overwrite":
            p = _run(["git", "-C", work, "push", "--force", "origin",
                      f"up/{br}:main"], timeout=600)
            if p.returncode != 0:
                return {"success": False, "error": redact(p.stderr)[:200]}
            detail = f"overwrite: main = up/{br} ({behind} чужих коммитов принято как есть)"
        else:
            if mode == "ff":
                m = _run(["git", "-C", work, "merge", "--ff-only", f"up/{br}"],
                         timeout=300)
            elif mode == "merge":
                m = _run(["git", "-C", work, *GIT_ID, "merge", "--no-edit",
                          f"up/{br}"], timeout=300)
                if m.returncode != 0:
                    cf = conflicts()
                    _run(["git", "-C", work, "merge", "--abort"], timeout=60)
                    return {"success": False, "conflicts": cf,
                            "error": "конфликты merge — ничего не изменено; "
                                     "см. список файлов"}
            else:  # rebase
                m = _run(["git", "-C", work, *GIT_ID, "rebase", f"up/{br}"],
                         timeout=600)
                if m.returncode != 0:
                    cf = conflicts()
                    _run(["git", "-C", work, "rebase", "--abort"], timeout=60)
                    return {"success": False, "conflicts": cf,
                            "error": "конфликты rebase — ничего не изменено; "
                                     "см. список файлов"}
            if m.returncode != 0:
                return {"success": False, "error": redact(m.stderr)[:200]}
            push = ["git", "-C", work, "push"]
            if mode == "rebase":
                push.append("--force-with-lease")
            p = _run(push + ["origin", "HEAD:main"], timeout=600)
            if p.returncode != 0:
                return {"success": False, "error": redact(p.stderr)[:200]}
            detail = f"{mode}: подтянуто {behind} коммитов из up/{br}"
        cur.execute("UPDATE products SET result=%s WHERE id=%s",
                    (f"upstream sync ({mode}) {time.strftime('%Y-%m-%d %H:%M')}, "
                     f"откат: {tag}", product_id))
        conn.commit()
        cur.close()
        return {"success": True, "detail": detail, "rollback_tag": tag}
    finally:
        shutil.rmtree(os.path.dirname(work), ignore_errors=True)


def rollback_upstream(conn, product_id, tag):
    """Reset mirror main back to a pre-sync tag (undo a bad pull)."""
    if not re.match(r"^pre-sync-\d+$", tag or ""):
        return {"success": False, "error": "катиться можно только на pre-sync-* тег"}
    _sql(conn)
    cur = conn.cursor()
    row = _load_product(cur, product_id)
    conn.commit()
    cur.close()
    if not row:
        return {"success": False, "error": f"product {product_id} not found"}
    mirror = row[1]
    tmp = tempfile.mkdtemp(prefix="prod-rollback-")
    try:
        work = os.path.join(tmp, "w")
        c = _run(["git", "clone", "--", mirror, work], timeout=600)
        if c.returncode != 0:
            return {"success": False, "error": redact(c.stderr)[:200]}
        v = _run(["git", "-C", work, "rev-parse", "--verify", f"refs/tags/{tag}"],
                 timeout=60)
        if v.returncode != 0:
            return {"success": False, "error": f"тег {tag} не найден в зеркале"}
        p = _run(["git", "-C", work, "push", "--force", "origin",
                  f"{tag}^{{}}:main"], timeout=300)
        if p.returncode != 0:
            return {"success": False, "error": redact(p.stderr)[:200]}
        cur2 = conn.cursor()
        cur2.execute("UPDATE products SET result=%s WHERE id=%s",
                     (f"rollback к {tag}", product_id))
        conn.commit()
        cur2.close()
        return {"success": True, "detail": f"main зеркала откатан к {tag}"}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Mirror file browser (P3): read-only view into the product mirror on .187.
# Done over ssh with plumbing commands - no clone, no upload-archive needed.
# ---------------------------------------------------------------------------
FILE_SIZE_CAP = 512_000


def _mirror_path(name):
    return f"{PROJECTS_DIR}/{name}.git"


def list_product_files(conn, product_id):
    cur = conn.cursor()
    row = _load_product(cur, product_id)
    if not row or not row[1]:
        return {"success": False, "error": "продукт не найден или нет зеркала"}
    lt = _ssh_git(["-C", _mirror_path(row[0]), "ls-tree", "-r", "--long", "main"],
                  timeout=60)
    if lt.returncode != 0:
        return {"success": False, "error": redact(lt.stderr)[:200]}
    files = []
    for ln in lt.stdout.splitlines():
        # "<mode> <type> <sha> <size>\t<path>" (--long pads size with spaces)
        try:
            meta, path = ln.split("\t", 1)
            mode, typ, sha, size = meta.split()
            files.append({"path": path, "size": int(size) if size.isdigit() else -1,
                          "sha": sha if typ == "blob" else ""})
        except ValueError:
            continue
    return {"success": True, "product": row[0], "files": files}


def get_product_file(conn, product_id, path):
    if not path or path.startswith("/") or ".." in path.split("/"):
        return {"success": False, "error": "некорректный путь"}
    cur = conn.cursor()
    row = _load_product(cur, product_id)
    if not row or not row[1]:
        return {"success": False, "error": "продукт не найден или нет зеркала"}
    lt = _ssh_git(["-C", _mirror_path(row[0]), "ls-tree", "-r", "--long", "main",
                   "--", path], timeout=60)
    entry = next((ln for ln in lt.stdout.splitlines()
                  if ln.split("\t")[-1] == path), None)
    if not entry:
        return {"success": False, "error": "файл не найден"}
    try:
        size = int(entry.split("\t")[0].split()[3])
    except (ValueError, IndexError):
        size = -1
    if size > FILE_SIZE_CAP:
        return {"success": False,
                "error": f"файл больше {FILE_SIZE_CAP // 1000} КБ — только по ssh"}
    sh = _ssh_git(["-C", _mirror_path(row[0]), "cat-file", "blob", f"main:{path}"],
                  timeout=60)
    if sh.returncode != 0:
        return {"success": False, "error": redact(sh.stderr)[:200]}
    data = sh.stdout
    if "\x00" in data:
        return {"success": True, "path": path, "binary": True,
                "content": "", "size": len(data)}
    return {"success": True, "path": path, "binary": False,
            "content": data, "size": len(data)}
