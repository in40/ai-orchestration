"""Product deploy edge: stable alias URL, declarative runtime env, retirement
of the previous container.

Postmortem (bp-diary): task deploys were published at :3080/task-<id>/, so
every redeploy changed the product's URL (bookmarks and phones broke); a new
image silently lost runtime env that had been baked into the old container
(OCR died with 'LLM не настроена'); and old product containers kept running
side by side with copies of personal data.

Fixes, per the repo's existing conventions:
1) stable per-product alias /<alias>/ on the :3080 edge (deploy/nginx-edge.conf
   includes /etc/nginx/mcp-deployments/*.conf). The alias follows the product
   NAME and proxies to the port of the product's CURRENT prod container; the
   retired task URL stays alive as a 301 to the alias.
2) product runtime env is declarative in the host .env (PRODUCT_<NAME>_ENV_*),
   the same gitignored config source products.py already reads (PAT_FILE).
   Every deploy materializes it into a docker --env-file (mode 0600). Secrets
   are never committed and never baked into images.
3) after the new deploy passes its healthcheck, the previous prod container of
   the SAME product is stopped (deploy_retired in activity). test-* containers
   are never touched.

Tasks without a product_id (one-off previews) keep the old behavior entirely:
task URL, no alias, no retirement. Paths/URLs come from .env/config only.
"""
import json
import os
import re
import subprocess
from pathlib import Path

DEFAULT_EDGE_PORT = "3080"
DEFAULT_NGINX_BIN = "/usr/sbin/nginx"
DEFAULT_EDGE_CONF_DIR = "/etc/nginx/mcp-deployments"
DEFAULT_PRODUCT_ENV_DIR = "/var/lib/mcp-deploy/product-env"


def edge_port():
    return (os.environ.get("DEPLOY_EDGE_PORT") or DEFAULT_EDGE_PORT).strip()


def deployment_host():
    return (os.environ.get("DEPLOYMENT_HOST") or "127.0.0.1").strip()


def edge_conf_dir():
    return (os.environ.get("MCP_EDGE_CONF_DIR") or DEFAULT_EDGE_CONF_DIR).strip()


def slug(text):
    """nginx-safe path segment: lowercase [a-z0-9_.-], same normalization the
    devops edge uses for task ids."""
    s = re.sub(r"[^a-z0-9_.-]", "-", str(text or "").strip().lower())
    return s.strip("-.")


def alias_for(product_name):
    """Stable product alias: product 'bp-diary' -> /bp-diary/."""
    return slug(product_name)


def env_prefix(product_name):
    """Product 'bp-diary' -> PRODUCT_BP_DIARY_ENV_ (host .env convention)."""
    core = re.sub(r"[^A-Z0-9]", "_", str(product_name or "").strip().upper())
    return f"PRODUCT_{core}_ENV_" if core else ""


def host_env_path():
    """Host .env - the repo's declarative config source (same convention as
    products.PAT_FILE: BASE_DIR/.env, overridable via PRODUCT_ENV_SOURCE)."""
    p = (os.environ.get("PRODUCT_ENV_SOURCE") or "").strip()
    if p:
        return p
    base = os.environ.get("BASE_DIR") or str(Path(__file__).resolve().parents[3])
    return os.path.join(base, ".env")


def parse_env_file(path):
    """Minimal dotenv parse: KEY=VALUE lines, comments and blanks skipped,
    surrounding quotes stripped."""
    out = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k:
                    out[k] = v
    except OSError:
        pass
    return out


def product_env(product_name, source=None):
    """Declarative runtime env of a product: PRODUCT_<NAME>_ENV_<VAR> lines
    from the host .env, prefix stripped. {} when nothing is declared - the
    deploy then runs without --env-file, exactly as before."""
    prefix = env_prefix(product_name)
    if not prefix:
        return {}
    raw = parse_env_file(source or host_env_path())
    return {k[len(prefix):]: v for k, v in raw.items()
            if k.startswith(prefix) and len(k) > len(prefix)}


def write_env_file(product_name, env_map, dest_dir=None):
    """Materialize the product env as a docker --env-file. Mode 0600: it may
    carry secrets, it lives outside any repo, it is never committed."""
    d = (dest_dir or os.environ.get("PRODUCT_ENV_DIR") or DEFAULT_PRODUCT_ENV_DIR).strip()
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, slug(product_name) + ".env")
    body = "".join(f"{k}={v}\n" for k, v in sorted((env_map or {}).items()))
    with open(path, "w", encoding="utf-8") as f:
        f.write(body)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def render_alias_location(alias, host_port):
    """nginx location for the stable product URL: /<alias>/ -> the CURRENT
    prod container's loopback port (the :3080 edge is the only public door)."""
    return (f"# product alias {alias}: stable URL -> current prod container :{host_port}\n"
            f"location /{alias}/ {{\n"
            f"    proxy_pass http://127.0.0.1:{host_port}/;\n"
            "    proxy_set_header Host $host;\n"
            "    proxy_read_timeout 300s;\n"
            "}\n")


def render_task_redirect(task_slug, alias):
    """Retired task URL stays valid as a 301 to the stable alias, so phones
    and bookmarks survive the next redeploy under a new task id."""
    return (f"# task {task_slug}: retired -> 301 to product alias /{alias}/\n"
            f"location /{task_slug}/ {{\n"
            f"    return 301 /{alias}/;\n"
            "}\n")


def nginx_reload(nginx_bin=None):
    """nginx -t first; reload only a config that validates. False on any
    failure (caller keeps the previous routing)."""
    nb = nginx_bin or os.environ.get("NGINX_BIN") or DEFAULT_NGINX_BIN
    try:
        t = subprocess.run([nb, "-t"], capture_output=True, timeout=20)
        if t.returncode != 0:
            return False
        subprocess.run([nb, "-s", "reload"], capture_output=True, timeout=20)
        return True
    except Exception:
        return False


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def _write(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def apply_alias(product_name, task_id, host_port):
    """Point /<alias>/ at the new container and 301 the task URL to it, each
    step gated by nginx -t + reload. Returns the stable URL, or None when
    nginx rejected the config (then nothing on disk changed and the caller
    keeps the task URL)."""
    alias = alias_for(product_name)
    tslug = slug(task_id)
    if not alias or not tslug or not host_port:
        return None
    d = edge_conf_dir()
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        return None
    alias_path = os.path.join(d, f"{alias}.conf")
    task_path = os.path.join(d, f"{tslug}.conf")
    old_alias, old_task = _read(alias_path), _read(task_path)
    _write(alias_path, render_alias_location(alias, host_port))
    if not nginx_reload():
        _remove(alias_path)
        if old_alias is not None:
            _write(alias_path, old_alias)
        return None
    if tslug != alias:
        _write(task_path, render_task_redirect(tslug, alias))
        if not nginx_reload():
            # revert both files: the new container stays reachable by task URL
            if old_alias is None:
                _remove(alias_path)
            else:
                _write(alias_path, old_alias)
            if old_task is None:
                _remove(task_path)
            else:
                _write(task_path, old_task)
            nginx_reload()
            return None
    return f"http://{deployment_host()}:{edge_port()}/{alias}/"


def is_test_container(name):
    """test-* containers belong to test tasks and are never retired."""
    n = str(name or "").strip().lower()
    base = n[len("deploy-"):] if n.startswith("deploy-") else n
    return base.startswith("test-") or base.startswith("test_")


def retire_container(container_name):
    """Stop (then remove) the retired prod container of the product. Refuses
    empty and test-* names; other products' containers are never passed here
    because the caller looks the name up from the product's own record."""
    if not container_name or is_test_container(container_name):
        return False
    try:
        st = subprocess.run(["docker", "stop", str(container_name)],
                            capture_output=True, timeout=90)
        subprocess.run(["docker", "rm", "-f", str(container_name)],
                       capture_output=True, timeout=30)
        return st.returncode == 0
    except Exception:
        return False


# --- product deploy state ----------------------------------------------------
# Which container currently serves a product: stored on the products row, same
# ALTER TABLE ADD COLUMN IF NOT EXISTS convention as products._sql().

def ensure_schema(conn):
    cur = conn.cursor()
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS deploy_container text")
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS deploy_port integer")
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS deploy_task_id text")
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS deploy_alias text")
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS deploy_url text")
    conn.commit()
    cur.close()


def previous_deployment(conn, product_id):
    """{container, port, task_id} of the product's current prod container, or
    None when the product has never been deployed (or state is unavailable)."""
    try:
        ensure_schema(conn)
        cur = conn.cursor()
        cur.execute("SELECT deploy_container, deploy_port, deploy_task_id "
                    "FROM products WHERE id=%s", (int(product_id),))
        row = cur.fetchone()
        conn.commit()
        cur.close()
    except Exception:
        return None
    if not row or not row[0]:
        return None
    return {"container": row[0], "port": row[1], "task_id": row[2]}


def remember_deployment(conn, product_id, container_name, host_port, task_id, alias):
    """Record the container that now serves the product (before the previous
    one is retired), so the next redeploy knows exactly what to stop."""
    try:
        ensure_schema(conn)
        url = None
        if alias and host_port:
            url = f"http://{deployment_host()}:{edge_port()}/{alias}/"
        cur = conn.cursor()
        cur.execute("UPDATE products SET deploy_container=%s, deploy_port=%s, "
                    "deploy_task_id=%s, deploy_alias=%s, deploy_url=%s WHERE id=%s",
                    (str(container_name or ""), int(host_port or 0),
                     str(task_id or ""), str(alias or ""), url, int(product_id)))
        conn.commit()
        cur.close()
    except Exception:
        pass


# --- product runtime registry --------------------------------------------------
# The Deployments tab must show "what serves a product" without the operator
# having to find the original task: products keep deploy_container/port/url
# (backfilled here from live deploy-task-* containers), and start/stop/restart
# goes straight to the docker CLI. No secrets, no hardcoded paths: docker + env.

DEPLOY_PREFIX = "deploy-task-"
DOCKER_TIMEOUT = 30


def _docker(args, timeout=None):
    """docker CLI call; args already includes the leading 'docker'."""
    return subprocess.run([str(a) for a in args], capture_output=True,
                          text=True, timeout=timeout or DOCKER_TIMEOUT)


def container_status(name, run=None):
    """running / exited / created / ... / none (container missing)."""
    if not name:
        return "none"
    run = run or _docker
    try:
        r = run(["docker", "inspect", "-f", "{{.State.Status}}", str(name)])
    except Exception:
        return "none"
    if getattr(r, "returncode", 1) != 0:
        return "none"
    return ((getattr(r, "stdout", "") or "").strip() or "none")


def container_host_port(name, run=None):
    """First published host port from HostConfig.PortBindings, or None."""
    run = run or _docker
    try:
        r = run(["docker", "inspect", "-f", "{{json .HostConfig.PortBindings}}",
                 str(name)])
    except Exception:
        return None
    if getattr(r, "returncode", 1) != 0:
        return None
    try:
        pb = json.loads((getattr(r, "stdout", "") or "").strip() or "null")
    except Exception:
        return None
    if not isinstance(pb, dict):
        return None
    for bindings in pb.values():
        for b in bindings or []:
            hp = str((b or {}).get("HostPort") or "")
            if hp.isdigit():
                return int(hp)
    return None


def control_container(container, action, run=None, timeout=90):
    """docker start|stop|restart one container. Returns (ok, message) with a
    plain-text error the UI can show as-is."""
    if action not in ("start", "stop", "restart"):
        return False, f"неизвестное действие {action!r}: нужно start, stop или restart"
    if not container:
        return False, "у продукта нет записанного контейнера — сначала задеплойте его задачу"
    run = run or _docker
    try:
        r = run(["docker", action, str(container)], timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"docker {action} не завершился за {timeout}s"
    except FileNotFoundError:
        return False, "docker CLI не найден на этом хосте"
    except Exception as e:
        return False, f"docker {action} не выполнен: {e}"
    if getattr(r, "returncode", 1) != 0:
        err = ((getattr(r, "stderr", "") or "") or
               (getattr(r, "stdout", "") or "")).strip()
        return False, err or f"docker {action} завершился с кодом {getattr(r, 'returncode', '?')}"
    return True, f"{container}: {action} выполнен"


def _pid_from_metadata(md, depth=0):
    """product_id may sit at top level or nested in assign wrappers (same
    walk as task_assignment._pid_from)."""
    if not isinstance(md, dict) or depth > 4:
        return None
    if md.get("product_id"):
        return md["product_id"]
    for v in md.values():
        r = _pid_from_metadata(v, depth + 1)
        if r:
            return r
    return None


def _metadata_of(row):
    """task_registry.metadata arrives as dict (psycopg2 JSONB) or JSON text."""
    md = (row or [None, None])[1]
    if isinstance(md, str):
        try:
            md = json.loads(md)
        except Exception:
            md = {}
    return md if isinstance(md, dict) else {}


def task_titles(conn, task_ids):
    """{task_id: title} join for the Deployments tab (unknown ids omitted)."""
    ids = [str(t) for t in (task_ids or []) if t]
    out = {}
    if not ids:
        return out
    try:
        cur = conn.cursor()
        cur.execute("SELECT task_id, title FROM task_registry WHERE task_id = ANY(%s)",
                    (ids,))
        for tid, title in cur.fetchall():
            out[str(tid)] = title or ""
        cur.close()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    return out


def product_containers(conn):
    """Lowercased set of container names registered as product runtimes."""
    out = set()
    try:
        ensure_schema(conn)
        cur = conn.cursor()
        cur.execute("SELECT COALESCE(deploy_container, '') FROM products")
        for row in cur.fetchall():
            name = str(row[0] or "").strip().lower()
            if name:
                out.add(name)
        cur.close()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    return out


def adopt_existing_deployments(conn, run=None):
    """Backfill products.deploy_* from existing deploy-task-* containers.

    For every container named deploy-task-*: derive the task_id (container =
    deploy-<task_id>), find the task in task_registry, take its product_id,
    and record container/port/URL on the product - but only when the product
    has no runtime registered yet (never overwrite a live deploy state). Port
    comes from HostConfig.PortBindings, URL from apply_alias when a port was
    found. Returns the list of adopted entries; safe to call repeatedly."""
    run = run or _docker
    adopted = []
    try:
        ensure_schema(conn)
    except Exception:
        return adopted
    try:
        ps = run(["docker", "ps", "-a", "--filter", f"name={DEPLOY_PREFIX}",
                  "--format", "{{.Names}}\t{{.State}}"])
    except Exception:
        return adopted
    if getattr(ps, "returncode", 1) != 0:
        return adopted
    lines = [ln for ln in (getattr(ps, "stdout", "") or "").splitlines() if ln.strip()]
    # prefer live containers: a stopped old deploy must not win over a running one
    lines.sort(key=lambda ln: 0 if "\trunning" in ln else 1)
    cur = conn.cursor()
    for line in lines:
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        name, state = parts[0].strip(), (parts[1].strip() or "unknown")
        if not name.lower().startswith(DEPLOY_PREFIX):
            continue  # --filter matches substrings: keep only real deploy-task-*
        task_id = name[len("deploy-"):]
        try:
            cur.execute("SELECT title, metadata FROM task_registry WHERE task_id=%s",
                        (task_id,))
            trow = cur.fetchone()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            continue
        if not trow:
            continue
        pid = _pid_from_metadata(_metadata_of(trow))
        if not pid:
            continue
        try:
            cur.execute("SELECT name, deploy_container, deploy_port FROM products "
                        "WHERE id=%s", (int(pid),))
            prow = cur.fetchone()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            continue
        if not prow:
            continue
        pname, have_container, have_port = prow
        if have_container and have_port:
            continue  # runtime already registered: backfill never overwrites
        port = container_host_port(name, run=run)
        url = None
        if port:
            try:
                url = apply_alias(pname, task_id, port)
            except Exception:
                url = None
        cur.execute("UPDATE products SET deploy_container=%s, deploy_port=%s, "
                    "deploy_url=%s, deploy_task_id=%s WHERE id=%s",
                    (name, port, url, task_id, int(pid)))
        adopted.append({"product_id": int(pid), "name": pname, "container": name,
                        "port": port, "url": url, "task_id": task_id,
                        "state": state})
    try:
        conn.commit()
    except Exception:
        pass
    cur.close()
    return adopted


def product_runtime(conn, pid, run=None):
    """{container, status, url, port, ...} for one product, or None when the
    product does not exist."""
    ensure_schema(conn)
    cur = conn.cursor()
    cur.execute("SELECT name, deploy_container, deploy_port, deploy_url, "
                "deploy_task_id FROM products WHERE id=%s", (int(pid),))
    row = cur.fetchone()
    cur.close()
    if not row:
        return None
    name, container, port, url, task_id = row
    return {"product_id": int(pid), "name": name or "",
            "container": container or "", "port": port,
            "url": url or "", "task_id": task_id or "",
            "status": container_status(container, run=run) if container else "none"}


def product_runtimes(conn, run=None):
    """Rows for the 'Продукты' section: every product with its live runtime."""
    ensure_schema(conn)
    cur = conn.cursor()
    cur.execute("SELECT id, name, deploy_container, deploy_port, deploy_url, "
                "deploy_task_id FROM products ORDER BY id")
    rows = cur.fetchall()
    cur.close()
    out = []
    for pid, name, container, port, url, task_id in rows:
        title = ""
        if task_id:
            title = task_titles(conn, [task_id]).get(str(task_id), "")
        out.append({"product_id": pid, "name": name or "",
                    "container": container or "", "port": port,
                    "url": url or "", "task_id": task_id or "",
                    "task_title": title,
                    "status": container_status(container, run=run) if container else "none"})
    return out


def stop_non_product_deployments(conn, run=None):
    """Stop running deploy-task-* containers that are NOT registered product
    runtimes. test-* containers are never touched. Returns stopped names."""
    run = run or _docker
    keep = product_containers(conn)
    stopped = []
    try:
        ps = run(["docker", "ps", "--filter", f"name={DEPLOY_PREFIX}",
                  "--format", "{{.Names}}"])
    except Exception:
        return stopped
    if getattr(ps, "returncode", 1) != 0:
        return stopped
    for line in (getattr(ps, "stdout", "") or "").splitlines():
        name = line.strip()
        if not name.lower().startswith(DEPLOY_PREFIX):
            continue
        if name.lower() in keep or is_test_container(name):
            continue
        ok, _ = control_container(name, "stop", run=run)
        if ok:
            stopped.append(name)
    return stopped
