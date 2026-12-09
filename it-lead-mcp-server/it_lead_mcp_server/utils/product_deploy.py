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
import socket
import subprocess
import time
from pathlib import Path

DEFAULT_EDGE_PORT = "3080"
DEFAULT_NGINX_BIN = "/usr/sbin/nginx"
DEFAULT_EDGE_CONF_DIR = "/etc/nginx/mcp-deployments"
DEFAULT_PRODUCT_ENV_DIR = "/var/lib/mcp-deploy/product-env"
# Host ports the pipeline may bind product containers to, when the saved one is
# taken by a foreign process (PORT_POOL env overrides; '5010-5099' syntax).
DEFAULT_PORT_POOL = (5010, 5099)
# Container-side port to publish when a container has neither PortBindings nor
# ExposedPorts (defensive: recreating it on a new host port still needs one).
DEFAULT_CONTAINER_PORT = 8080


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


def product_env_file(product_name, dest_dir=None):
    """The product's docker --env-file path, materialized from the host .env.
    None when the product declares no runtime env - then the container runs
    without --env-file, exactly as it did at deploy time."""
    env = product_env(product_name)
    if not env:
        return None
    try:
        return write_env_file(product_name, env, dest_dir)
    except OSError:
        return None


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


def remember_deployment(conn, product_id, container_name, host_port, task_id, alias,
                        url=None):
    """Record the container that now serves the product (before the previous
    one is retired), so the next redeploy knows exactly what to stop.

    When the stable alias URL is known it lands in the SAME UPDATE as the
    container/port (#42): deploy_url must never lag behind the container it
    belongs to, or the Продукты tab shows N/A for a working alias. Callers
    that do not know the URL keep the old statement."""
    try:
        ensure_schema(conn)
        cur = conn.cursor()
        if url:
            cur.execute("UPDATE products SET deploy_container=%s, deploy_port=%s, "
                        "deploy_task_id=%s, deploy_alias=%s, deploy_url=%s "
                        "WHERE id=%s",
                        (str(container_name or ""), int(host_port or 0),
                         str(task_id or ""), str(alias or ""), str(url),
                         int(product_id)))
        else:
            cur.execute("UPDATE products SET deploy_container=%s, deploy_port=%s, "
                        "deploy_task_id=%s, deploy_alias=%s WHERE id=%s",
                        (str(container_name or ""), int(host_port or 0),
                         str(task_id or ""), str(alias or ""), int(product_id)))
        conn.commit()
        cur.close()
        # .187 is the backup mirror: after a deploy the pipeline pushes the
        # product's github there (mirror_synced in activity). Best-effort.
        try:
            from . import products
            products.sync_backup_mirror(conn, int(product_id))
        except Exception:
            pass
    except Exception:
        pass


# --- product runtime registry --------------------------------------------------
# The Deployments tab must show, per product, which container serves it, whether
# it runs, and its stable URL - so an operator never mistakes a product's
# container for "unneeded" task debris and stops production (flux2-image-studio
# live case). PR #31 only wrote these columns during a deploy run, so products
# deployed before it had nothing: adopt_existing_deployments() backfills the
# registry from the live docker state. Docker CLI + env only - no secrets,
# no hardcoded paths.

RUNTIME_ACTIONS = ("start", "stop", "restart")


def _docker(args, timeout=30):
    """docker CLI call: stdout on success, None on any failure (no daemon,
    no binary, bad container...)."""
    try:
        r = subprocess.run(["docker", *args], capture_output=True,
                           text=True, timeout=timeout)
    except Exception:
        return None
    if getattr(r, "returncode", 1) != 0:
        return None
    return getattr(r, "stdout", "") or ""


def container_state(container):
    """docker State.Status ('running'/'exited'/...), '' when unknown/gone."""
    return (_docker(["inspect", "-f", "{{.State.Status}}", str(container)])
            or "").strip().lower()


def container_host_port(container):
    """First published host port from HostConfig.PortBindings, None if none."""
    out = (_docker(["inspect", "-f",
                    "{{range $p, $b := .HostConfig.PortBindings}}"
                    "{{if $b}}{{(index $b 0).HostPort}}{{break}}{{end}}{{end}}",
                    str(container)]) or "").strip()
    return int(out) if out.isdigit() else None


def port_is_listening(port, host="127.0.0.1"):
    """True when something actually accepts TCP on host:port. A recorded
    PortBindings entry is not enough: the incident was an alias pointing at a
    port whose original container had stopped and a foreign one had taken."""
    try:
        p = int(port)
    except (TypeError, ValueError):
        return False
    if p <= 0:
        return False
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(1)
        try:
            return s.connect_ex((host, p)) == 0
        finally:
            s.close()
    except Exception:
        return False


def container_image(container):
    """Image name the container was created from, '' when docker doesn't know
    it. Needed to recreate the container on another port (same image)."""
    return (_docker(["inspect", "-f", "{{.Config.Image}}", str(container)])
            or "").strip()


def container_port_bindings(container):
    """[(container_port, host_port)] from HostConfig.PortBindings.

    [] is the incident signature: docker could not bind the requested host
    port, the container came up anyway and NetworkSettings/PortBindings stayed
    empty - so the alias proxied to a stranger. Empty bindings must never be
    reported as a healthy deployment."""
    out = (_docker(["inspect", "-f",
                    "{{range $p, $b := .HostConfig.PortBindings}}"
                    "{{if $b}}{{$p}}={{(index $b 0).HostPort}} {{end}}{{end}}",
                    str(container)]) or "").strip()
    pairs = []
    for chunk in out.split():
        cport, _, hport = chunk.partition("=")
        cport = cport.split("/")[0]
        if cport.isdigit() and hport.isdigit():
            pairs.append((int(cport), int(hport)))
    return pairs


def container_exposed_ports(container):
    """Container-side ports the image EXPOSEs, e.g. [8080]. Fallback for the
    private port when HostConfig.PortBindings came back empty (the incident:
    docker could not bind the host port, so nothing was recorded there)."""
    out = (_docker(["inspect", "-f",
                    "{{range $p, $_ := .Config.ExposedPorts}}{{$p}} {{end}}",
                    str(container)]) or "").strip()
    ports = []
    for chunk in out.split():
        cport = chunk.split("/")[0]
        if cport.isdigit() and int(cport) not in ports:
            ports.append(int(cport))
    return ports


def docker_published_ports():
    """{host_port: {container_name}} over every RUNNING container, from
    `docker ps --format {{.Names}}\\t{{.Ports}}`. {} when docker is
    unavailable. A port published by docker is not free for a new container,
    even when the socket probe is inconclusive."""
    out = _docker(["ps", "--format", "{{.Names}}\t{{.Ports}}"])
    pubs = {}
    for line in (out or "").splitlines():
        name, _, ports = line.partition("\t")
        name = name.strip()
        if not name:
            continue
        for m in re.finditer(r":(\d+)->", ports or ""):
            pubs.setdefault(int(m.group(1)), set()).add(name)
    return pubs


def port_free(port, ignore=()):
    """True when 127.0.0.1:port can be bound by a product container: nobody
    accepts TCP there AND no docker container publishes it.

    `ignore` names containers whose claim on the port does not count - the
    product's own container, which legitimately holds its port while being
    restarted. Use before docker start/run of a product: the flux2-image-studio
    incident was a foreign process on :5001, so `docker restart` came up
    without PortBindings and the alias served the stranger's 404."""
    try:
        p = int(port)
    except (TypeError, ValueError):
        return False
    if p <= 0 or p > 65535:
        return False
    ignored = {str(i) for i in (ignore or ()) if i}
    pubs = docker_published_ports()
    for name in pubs.get(p, ()):
        if name not in ignored:
            return False
    if p in pubs:
        # only the product's own container publishes it: restarting that
        # container re-binds the same port, so there is nothing to move
        return True
    return not port_is_listening(p)


def port_pool():
    """Inclusive [lo, hi] range of host ports the pipeline may bind products
    to. PORT_POOL env: '5010-5099', '5010,5020-5030'. Default 5010-5099."""
    raw = (os.environ.get("PORT_POOL") or "").strip()
    ranges = []
    if raw:
        for part in raw.replace(";", ",").split(","):
            part = part.strip()
            if not part:
                continue
            lo, sep, hi = part.partition("-")
            try:
                a = int(lo)
                b = int(hi) if sep and hi.strip() else a
            except ValueError:
                continue
            if sep and not hi.strip():
                continue
            if a > b:
                a, b = b, a
            ranges.append((max(1, a), min(65535, b)))
    if not ranges:
        ranges = [DEFAULT_PORT_POOL]
    return ranges


def pool_ports():
    """Every candidate port of PORT_POOL, ascending, deduplicated."""
    seen = []
    for lo, hi in port_pool():
        for p in range(lo, hi + 1):
            if p not in seen:
                seen.append(p)
    return sorted(seen)


def pick_free_port(current=None, ignore=(), exclude=()):
    """Nearest free port to `current` inside PORT_POOL (`current` itself is
    tried first). None when the whole pool is occupied.

    `exclude` lists ports that must not be offered even when they look free -
    a forced move («Переехать на свободный порт») has to land on a port other
    than the port it is leaving, and the product's own container makes its
    current port look free via `ignore`."""
    skip = {int(e) for e in exclude if e}
    base = int(current) if current else pool_ports()[0]
    cands = [base] + sorted(pool_ports(), key=lambda p: (abs(p - base), p))
    tried = set()
    for p in cands:
        if p in tried or p in skip:
            continue
        tried.add(p)
        if port_free(p, ignore=ignore):
            return p
    return None


def pool_description():
    """Human-readable PORT_POOL for error messages, e.g. '5010-5099'."""
    return ",".join(f"{lo}-{hi}" if lo != hi else str(lo)
                    for lo, hi in port_pool())


def runtime_status(container, port=None, state=None):
    """Honest runtime status of a product container.

    'running' requires ALL THREE: docker says running, the container really has
    a published host port (PortBindings non-empty) and that port answers TCP.
    A running container whose port is not bound or does not answer is
    'degraded' - the misleading 'running' of the incident is exactly this.
    'exited' when the container exists but is stopped, 'none' when it is gone."""
    st = state if state is not None else container_state(container)
    st = (st or "").strip().lower()
    if not container or not st:
        return "none"
    if st != "running":
        return "exited"
    bindings = container_port_bindings(container)
    if not bindings:
        return "degraded"
    if port is None:
        port = bindings[0][1]
    return "running" if port_is_listening(port) else "degraded"


def list_deploy_containers():
    """Every deploy-task-* / deploy-test-* container (running or not):
    [{container, task_id, state}]. [] when docker is unavailable. test-* rows
    are returned too so the backfill can reject them explicitly (they must
    never be adopted into a product)."""
    out = _docker(["ps", "-a", "--filter", "name=deploy-",
                   "--format", "{{.Names}}\t{{.State}}"])
    rows = []
    for line in (out or "").splitlines():
        name, _, state = line.partition("\t")
        name = name.strip()
        if not (name.startswith("deploy-task-") or name.startswith("deploy-test-")):
            continue
        rows.append({"container": name,
                     "task_id": name[len("deploy-"):],
                     "state": (state or "").strip().lower()})
    return rows


def task_titles(conn, task_ids):
    """{task_id: title} from task_registry - for the clickable-task_id tooltip
    on the Deployments tab. {} on any DB problem (the tab still renders)."""
    ids = [str(t) for t in (task_ids or []) if t]
    if not ids:
        return {}
    try:
        cur = conn.cursor()
        cur.execute("SELECT task_id, title FROM task_registry "
                    "WHERE task_id = ANY(%s)", (ids,))
        rows = cur.fetchall()
        conn.commit()
        cur.close()
    except Exception:
        return {}
    return {r[0]: (r[1] or "") for r in rows}


def _live_ports_of_other_products(products, exclude_pid, state_of):
    """{port: product_id} for every OTHER product whose recorded container is
    currently running. Used to refuse pointing a product's alias at a port that
    already serves a live container of a different product (req #3)."""
    out = {}
    for pid, name, container, port in products:
        if pid == exclude_pid or not container or not port:
            continue
        if state_of(container) == "running":
            try:
                out[int(port)] = pid
            except (TypeError, ValueError):
                pass
    return out


def adopt_existing_deployments(conn, log_activity=None):
    """Backfill the runtime registry from live docker state.

    For every RUNNING container named deploy-task-<id> (test-* containers are
    never adopted): find its task in task_registry, take its product_id, and -
    when that product has no VALID runtime yet - store container/port/URL on
    the products row. Rules that fixed the PR #37 regression:

    1) a candidate is accepted only if it is running (state from `docker ps`,
       not an inspect of a stopped historical container) AND its published
       port is actually listening; among several candidates the container of
       the product's most recently created task wins (created_at), not the last
       by name/id;
    2) a product whose deploy_container still exists and runs is left untouched
       - no rewrite, no alias regeneration;
    3) before regenerating an alias, if the candidate port is already served by
       a live container of ANOTHER product, that is a port conflict: an
       alias_port_conflict activity event is logged and nothing is written.

    Idempotent; [] when docker/DB are unavailable.
    Returns [{product_id, container, port, url}]."""
    adopted = []
    try:
        ensure_schema(conn)
        cur = conn.cursor()
        cur.execute("SELECT id, name, deploy_container, deploy_port "
                    "FROM products ORDER BY id")
        products = cur.fetchall()
        conn.commit()
    except Exception:
        return adopted

    _states = {}

    def state_of(container):
        if container not in _states:
            _states[container] = container_state(container)
        return _states[container]

    # a product needs a runtime only when it has no container OR its container
    # is no longer running (a valid running runtime is never touched - req #2)
    need = []
    for row in products:
        pid, name, container, port = row[0], row[1], row[2], row[3]
        if container and state_of(container) == "running":
            continue
        need.append((pid, name, container, port))
    if not need:
        cur.close()
        return adopted  # every product already bound to a live container

    try:
        containers = [c for c in list_deploy_containers()
                      if c["state"] == "running"
                      and not is_test_container(c["container"])]
    except Exception:
        containers = []
    by_task = {}
    for c in containers:
        by_task.setdefault(c["task_id"], c)  # first wins per task
    pid_by_task = {}
    created_by_task = {}
    if by_task:
        try:
            cur.execute("SELECT task_id, metadata->>'product_id', created_at "
                        "FROM task_registry WHERE task_id = ANY(%s)",
                        (list(by_task.keys()),))
            for tid, pidv, created in cur.fetchall():
                try:
                    pid_by_task[tid] = int(pidv)
                except (TypeError, ValueError):
                    continue
                created_by_task[tid] = created
            conn.commit()
        except Exception:
            pass
    for pid, name, container, port in need:
        # candidates for this product, newest task first (created_at - req #1)
        cands = [c for tid, c in by_task.items() if pid_by_task.get(tid) == pid]
        if not cands:
            continue
        cands.sort(key=lambda c: str(created_by_task.get(c["task_id"]) or ""),
                   reverse=True)
        match = cands[0]
        cport = container_host_port(match["container"])
        # req #1: running AND its published port really listens
        if not cport or not port_is_listening(cport):
            continue
        # req #3: never point this product's alias at another product's live port
        others = _live_ports_of_other_products(products, pid, state_of)
        if cport in others:
            if log_activity:
                try:
                    log_activity(match["task_id"], "alias_port_conflict",
                                 agent="it-lead",
                                 detail=f"порт :{cport} уже слушается живым "
                                        f"контейнером продукта id={others[cport]} "
                                        f"({match['container']} не усыновлён), "
                                        f"алиас не изменён")
                except Exception:
                    pass
            continue
        url = apply_alias(name, match["task_id"], cport)
        alias = alias_for(name) if url else ""
        try:
            cur.execute(
                "UPDATE products SET deploy_container=%s, deploy_port=%s, "
                "deploy_url=%s, deploy_task_id=%s, deploy_alias=%s WHERE id=%s",
                (match["container"], cport, url, match["task_id"], alias, pid))
            conn.commit()
        except Exception:
            continue
        adopted.append({"product_id": pid, "container": match["container"],
                        "port": cport, "url": url})
    cur.close()
    return adopted


def get_product_runtime(conn, product_id):
    """{container, status (running/degraded/exited/none), url, port} of one
    product. 'running' is only reported when the container is up AND its host
    port is really bound and answering - see runtime_status."""
    ensure_schema(conn)
    cur = conn.cursor()
    cur.execute("SELECT deploy_container, deploy_port, deploy_url FROM products "
                "WHERE id=%s", (int(product_id),))
    row = cur.fetchone()
    conn.commit()
    cur.close()
    if not row or not row[0]:
        return {"container": None, "status": "none", "url": None, "port": None}
    container, port, url = row[0], row[1], row[2]
    port = int(port) if port else None
    status = runtime_status(container, port)
    rt = {"container": container, "status": status,
          "url": url, "port": port}
    if status == "degraded":
        rt["reason"] = degraded_reason(container, port)
    return rt


def degraded_reason(container, port=None):
    """Plain-text explanation of a 'degraded' status, for the UI tooltip."""
    if not container_port_bindings(container):
        return (f"контейнер {container} запущен, но порт :{port or '?'} к нему "
                "не привязан (PortBindings пуст) - алиас отдаёт чужое")
    return f"контейнер {container} запущен, но порт :{port} не отвечает"


def product_runtime_row(conn, product_id):
    """{name, container, port, task_id, url} of a product's deploy state.
    None when the product or its container record is missing."""
    try:
        ensure_schema(conn)
        cur = conn.cursor()
        cur.execute("SELECT name, deploy_container, deploy_port, "
                    "deploy_task_id, deploy_url FROM products WHERE id=%s",
                    (int(product_id),))
        row = cur.fetchone()
        conn.commit()
        cur.close()
    except Exception:
        return None
    if not row or not row[1]:
        return None
    return {"name": row[0], "container": row[1],
            "port": int(row[2]) if row[2] else None,
            "task_id": row[3], "url": row[4]}


def recreate_container_on_port(row, new_port, env_file=None):
    """docker rm -f + docker run of the SAME image, publishing `new_port`
    instead of the bound one (plus the product's --env-file). Returns
    (True, '') or (False, <plain text error>)."""
    container, image = row["container"], row.get("image") or ""
    bindings = row.get("bindings") or []
    if not image:
        return False, f"docker inspect {container}: образ не определён"
    cports = [c for c, _h in bindings] or container_exposed_ports(container) \
        or [DEFAULT_CONTAINER_PORT]
    try:
        subprocess.run(["docker", "rm", "-f", str(container)],
                       capture_output=True, text=True, timeout=90)
        cmd = ["docker", "run", "-d", "--name", str(container),
               "--restart", "unless-stopped"]
        for cp in cports:
            # bind loopback: the :3080 edge proxies to 127.0.0.1:<port> and
            # port_free probes the same address
            cmd += ["-p", f"127.0.0.1:{int(new_port)}:{cp}"]
        if env_file:
            cmd += ["--env-file", str(env_file)]
        cmd.append(image)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return False, f"docker run {container}: таймаут"
    except Exception as e:
        return False, f"docker run {container}: {e}"
    if getattr(r, "returncode", 1) != 0:
        err = ((getattr(r, "stderr", "") or "") or
               (getattr(r, "stdout", "") or "")).strip()
        return False, f"docker run {container}: {err or 'контейнер не создан'}"
    return True, ""


def rebind_product_port(conn, product_id, log_activity=None, force=False):
    """Move the product's container to the nearest free port of PORT_POOL.

    Live case (flux2-image-studio): a foreign process took :5001, the operator
    pressed «Перезапустить продукт», docker came up WITHOUT PortBindings, the
    nginx alias started serving the stranger's 404 and the UI still said
    'running'. Here the saved port is checked before anything is started, the
    container is recreated on a free port with the same image and the product's
    --env-file, products.deploy_port is updated, the alias is regenerated and a
    port_rebound activity event is written.

    force=True rebinds even when the saved port looks free (the UI's «Переехать
    на свободный порт» button). Returns {"success", "port", "container", "url"}
    or {"success": False, "error": <plain text>} - never a traceback."""
    row = product_runtime_row(conn, product_id)
    if not row:
        return {"success": False,
                "error": "у продукта ещё нет задеплоенного контейнера"}
    container, old_port = row["container"], row["port"]
    if not force and port_free(old_port, ignore=[container]):
        return {"success": True, "port": old_port, "container": container,
                "url": row["url"], "rebound": False}
    image = container_image(container)
    if not image:
        return {"success": False,
                "error": f"docker inspect {container}: контейнер не найден, "
                         "пересоздание на новый порт невозможно"}
    new_port = pick_free_port(old_port, ignore=[container],
                              exclude=[old_port] if force else ())
    if not new_port:
        return {"success": False,
                "error": (
                    f"весь пул {pool_description()} занят - освободите порт "
                    "или расширьте PORT_POOL" if force else
                    f"порт :{old_port} занят и весь пул "
                    f"{pool_description()} тоже - освободите порт или "
                    "расширьте PORT_POOL")}
    bindings = container_port_bindings(container)
    env_file = product_env_file(row["name"])
    ok, err = recreate_container_on_port(
        {"container": container, "image": image, "bindings": bindings},
        new_port, env_file)
    if not ok:
        return {"success": False, "error": err}
    alias = alias_for(row["name"])
    url = apply_alias(row["name"], row["task_id"], new_port) or row["url"]
    remember_deployment(conn, product_id, container, new_port,
                        row["task_id"], alias, url)
    if log_activity and row["task_id"]:
        try:
            log_activity(row["task_id"], "port_rebound", agent="it-lead",
                         detail=f"порт :{old_port} был занят - контейнер "
                                f"{container} пересоздан на :{new_port}, "
                                f"алиас /{alias}/ обновлён"
                                + (" (принудительно)" if force else ""))
        except Exception:
            pass
    return {"success": True, "port": new_port, "container": container,
            "url": url, "rebound": True, "old_port": old_port}


def control_product_runtime(conn, product_id, action, force_new_port=False,
                            log_activity=None):
    """docker start/stop/restart of the product's own container. Any failure
    comes back as {"success": False, "error": <plain text>} - never a traceback.

    start/restart first check that the saved deploy_port is still free for this
    product (port_free); when it is held by a foreign process or docker
    container - or force_new_port is set - the container is recreated on the
    nearest free port of PORT_POOL instead of coming up without PortBindings."""
    action = str(action or "").strip().lower()
    if action not in RUNTIME_ACTIONS:
        return {"success": False,
                "error": f"неизвестное действие '{action}': "
                         f"допустимы start, stop, restart"}
    rt = get_product_runtime(conn, product_id)
    container = rt.get("container")
    if not container:
        return {"success": False,
                "error": "у продукта ещё нет задеплоенного контейнера"}
    if action in ("start", "restart"):
        if force_new_port or not port_free(rt.get("port"), ignore=[container]):
            res = rebind_product_port(conn, product_id,
                                      log_activity=log_activity,
                                      force=bool(force_new_port))
            if not res.get("success"):
                return res
            rt = get_product_runtime(conn, product_id)
            return {"success": True, "action": action, "container": container,
                    "status": rt.get("status"), "url": rt.get("url"),
                    "port": res.get("port"), "rebound": res.get("rebound", True)}
    try:
        r = subprocess.run(["docker", action, str(container)],
                           capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        return {"success": False,
                "error": f"docker {action} {container}: таймаут 90s"}
    except Exception as e:
        return {"success": False, "error": f"docker {action} {container}: {e}"}
    if getattr(r, "returncode", 1) != 0:
        err = ((getattr(r, "stderr", "") or "") or
               (getattr(r, "stdout", "") or "")).strip()
        return {"success": False,
                "error": f"docker {action} {container}: "
                         f"{err or f'код выхода {getattr(r, 'returncode', 1)}'}"}
    rt = get_product_runtime(conn, product_id)
    return {"success": True, "action": action, "container": container,
            "status": rt.get("status"), "url": rt.get("url")}


def list_product_runtimes(conn):
    """Rows for the «Продукты» section: per product - name, runtime status,
    stable URL, and the last task that deployed it (with its title)."""
    ensure_schema(conn)
    cur = conn.cursor()
    cur.execute("SELECT id, name, deploy_container, deploy_port, deploy_url, "
                "deploy_task_id FROM products ORDER BY id")
    rows = cur.fetchall()
    conn.commit()
    cur.close()
    titles = task_titles(conn, [r[5] for r in rows if r[5]])
    pending = deploy_pending_map(conn)
    out = []
    for pid, name, container, port, url, task_id in rows:
        port = int(port) if port else None
        status = runtime_status(container, port) if container else "none"
        row = {"product_id": pid, "name": name,
               "container": container or None,
               "port": port,
               "url": url or None,
               "status": status,
               "task_id": task_id or None,
               "title": titles.get(task_id, "") if task_id else ""}
        if status == "degraded":
            row["reason"] = degraded_reason(container, port)
        # 'deploy pending' chip: an unfinished deploy task exists for this
        # product - the section is not broken, the pipeline is still working
        if pid in pending:
            row["deploy_pending"] = True
        out.append(row)
    return out


# --- «Задеплоить»: deploy task for a product -----------------------------------
# A product without a container ("не деплоился") used to be raised only by a
# manual task with deploy_after_implementation (the operator dictated, the
# IT Lead wrote the ТЗ - flux2-image-studio, vless-subscription-ui). The
# deploy button automates exactly that: validations first, then the task goes
# through the same assign mechanism as POST /api/tasks/assign.

DEPLOY_TERMINAL_STATUSES = ("done", "failed", "cancelled")


def deploy_task_title(product_name):
    """Title the requestor dictated for manual deploy tasks."""
    return (f"Деплой продукта {product_name}: "
            f"Dockerfile, контейнер, стабильный URL")


def deploy_task_description(product_name):
    """Deploy ТЗ by the manual deploy tasks' pattern: Dockerfile if missing,
    healthcheck on GET /, fill products.deploy_* with the stable alias.
    The port is deliberately NOT mentioned as a requirement: the deploy stage
    hands it out."""
    alias = alias_for(product_name) or slug(product_name)
    return (
        f"Продукт «{product_name}» ещё не поднят: контейнера нет, но код в "
        "репозитории продукта уже есть. Поднять его как продукт.\n\n"
        "Требования:\n"
        "1. Если в репозитории нет Dockerfile — добавить его (собрать "
        "приложение и запустить контейнер; порт НЕ указывать — его раздаёт "
        "деплой-стейдж).\n"
        "2. Healthcheck по GET / — контейнер считается поднятым только при "
        "успешном ответе.\n"
        f"3. После деплоя заполнить products.deploy_* (deploy_container, "
        f"deploy_port, deploy_url) со стабильным алиасом /{alias}/.\n"
    )


def _deploy_pid_of(md, depth=0):
    """product_id of a deploy task's metadata, None when the task is not a
    deploy task. product_id may sit at top level or nested in the assign
    wrappers (same tolerance as task_assignment._pid_from)."""
    if not isinstance(md, dict) or depth > 4:
        return None
    if md.get("deploy_after_implementation"):
        try:
            return int(md.get("product_id"))
        except (TypeError, ValueError):
            pass
    for v in md.values():
        pid = _deploy_pid_of(v, depth + 1)
        if pid:
            return pid
    return None


def _unfinished_deploy_tasks(conn):
    """[(task_id, metadata-dict)] of unfinished tasks, newest first; [] on any
    DB problem (the deploy button then simply creates a new task)."""
    try:
        cur = conn.cursor()
        cur.execute("SELECT task_id, metadata FROM task_registry "
                    "WHERE status NOT IN ('done', 'failed', 'cancelled') "
                    "ORDER BY created_at DESC")
        rows = cur.fetchall()
        conn.commit()
        cur.close()
    except Exception:
        return []
    out = []
    for task_id, raw in rows:
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (TypeError, ValueError):
                continue
        out.append((task_id, raw or {}))
    return out


def active_deploy_task(conn, product_id):
    """task_id of the product's unfinished deploy task, None when there is
    none. Idempotency guard: a second click never duplicates the task."""
    for task_id, md in _unfinished_deploy_tasks(conn):
        if _deploy_pid_of(md) == int(product_id):
            return task_id
    return None


def deploy_pending_map(conn):
    """{product_id: task_id} for products with an unfinished deploy task -
    the 'deploy pending' chip of the «Продукты» section."""
    out = {}
    for task_id, md in _unfinished_deploy_tasks(conn):
        pid = _deploy_pid_of(md)
        if pid:
            out.setdefault(pid, task_id)
    return out


def deploy_product(conn, product_id, create_task=None):
    """POST /api/products/{id}/deploy backend: create (idempotently) a
    deploy task for a product that has code but no running container.

    Validations, in the order the requestor listed them:
    1) mirror_url must exist and contain commits -> else 400
       'в репозитории нет кода';
    2) deploy_container exists and runs -> 409 'продукт уже задеплоен,
       используйте start/restart';
    3) an unfinished deploy task for the product -> return its task_id
       (idempotent, no duplicates);
    4) otherwise create the task through create_task(task_id, title,
       description, context) - the assign mechanism, same path as
       POST /api/tasks/assign.

    Returns {"task_id", "status": "queued"} ("existing": true on reuse) or
    {"success": False, "code": <http code>, "error": <plain text>}."""
    try:
        ensure_schema(conn)
        cur = conn.cursor()
        cur.execute("SELECT name, mirror_url, deploy_container FROM products "
                    "WHERE id=%s", (int(product_id),))
        row = cur.fetchone()
        conn.commit()
        cur.close()
    except Exception as e:
        return {"success": False, "code": 502,
                "error": f"продукт не прочитан: {str(e)[:200]}"}
    if not row:
        return {"success": False, "code": 404,
                "error": f"продукт {product_id} не найден"}
    name, mirror_url, container = row[0], (row[1] or "").strip(), row[2]

    from . import products as _products
    try:
        has_code = bool(mirror_url) and _products._mirror_has_commits(mirror_url)
    except Exception:
        has_code = False
    if not has_code:
        return {"success": False, "code": 400, "error": "в репозитории нет кода"}
    if container and container_state(container) == "running":
        return {"success": False, "code": 409,
                "error": "продукт уже задеплоен, используйте start/restart"}
    existing = active_deploy_task(conn, product_id)
    if existing:
        return {"task_id": existing, "status": "queued", "existing": True}
    if not callable(create_task):
        return {"success": False, "code": 502, "error": "механизм assign недоступен"}
    task_id = f"task-{int(time.time() * 1000)}"
    context = {"product_id": int(product_id),
               "deploy_after_implementation": True,
               "spec_first": False,
               "visual_assets": "forbid"}
    try:
        create_task(task_id, deploy_task_title(name),
                    deploy_task_description(name), context)
    except Exception as e:
        return {"success": False, "code": 502,
                "error": f"задача-деплой не создана: {str(e)[:200]}"}
    return {"task_id": task_id, "status": "queued"}
