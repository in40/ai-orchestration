"""Product deploy edge tests - no DB, no docker, no nginx binaries.

Covers the three bp-diary postmortem fixes:
1) stable alias URL: nginx conf generators + apply_alias switch/rollback
2) declarative product env: PRODUCT_<NAME>_ENV_* source selection, docker
   --env-file materialization, and the devops deploy passing it to docker run
3) retirement: previous prod container stopped after the new one is healthy,
   test-* containers never touched
Plus the ban: tasks without a product_id keep the old task-URL behavior.

Run: python -m pytest it-lead-mcp-server/tests -q
"""
import os
import stat
import sys
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # it-lead-mcp-server/
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(os.path.dirname(ROOT), "devops-release-engineer-mcp-server"))

from it_lead_mcp_server.utils import product_deploy as pd  # noqa: E402
from it_lead_mcp_server.utils import products as prod_mod  # noqa: E402
from it_lead_mcp_server.utils import task_assignment as ta  # noqa: E402
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402


# ------------------------------------------------------------------ slugs/alias

def test_alias_slug_normalizes_product_name():
    assert pd.alias_for("bp-diary") == "bp-diary"
    assert pd.alias_for("BP Diary") == "bp-diary"
    assert pd.alias_for("  bp/diary! ") == "bp-diary"
    assert pd.slug("task-1773183204546") == "task-1773183204546"


def test_env_prefix_convention():
    assert pd.env_prefix("bp-diary") == "PRODUCT_BP_DIARY_ENV_"
    assert pd.env_prefix("my.app") == "PRODUCT_MY_APP_ENV_"
    assert pd.env_prefix("") == ""


# ---------------------------------------------------------------- env source

def test_product_env_selects_only_own_prefix(tmp_path):
    src = tmp_path / "host.env"
    src.write_text(
        "# comment\n"
        "LLM_MODEL=unrelated\n"
        "PRODUCT_BP_DIARY_ENV_LLM_PROVIDER_MODEL_AND_KEY_SOURCE=/root/qwen/llm.env\n"
        "PRODUCT_BP_DIARY_ENV_PORT=5000\n"
        "PRODUCT_OTHER_ENV_SECRET=x\n"
        "PRODUCT_BP_DIARY_ENV\n",  # malformed: no '=', skipped
        encoding="utf-8")
    env = pd.product_env("bp-diary", source=str(src))
    assert env == {"LLM_PROVIDER_MODEL_AND_KEY_SOURCE": "/root/qwen/llm.env",
                   "PORT": "5000"}


def test_product_env_empty_when_undeclared(tmp_path):
    src = tmp_path / "host.env"
    src.write_text("LLM_MODEL=x\n", encoding="utf-8")
    assert pd.product_env("bp-diary", source=str(src)) == {}
    assert pd.product_env("ghost", source=str(tmp_path / "missing.env")) == {}


def test_write_env_file_content_and_mode(tmp_path):
    path = pd.write_env_file("bp-diary", {"B_VAR": "2", "A_VAR": "1"},
                             dest_dir=str(tmp_path))
    assert os.path.basename(path) == "bp-diary.env"
    assert open(path, encoding="utf-8").read() == "A_VAR=1\nB_VAR=2\n"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_host_env_path_follows_base_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("PRODUCT_ENV_SOURCE", raising=False)
    monkeypatch.setenv("BASE_DIR", str(tmp_path))
    assert pd.host_env_path() == os.path.join(str(tmp_path), ".env")
    monkeypatch.setenv("PRODUCT_ENV_SOURCE", "/srv/custom.env")
    assert pd.host_env_path() == "/srv/custom.env"


# ---------------------------------------------------------- nginx conf render

def test_render_alias_location():
    conf = pd.render_alias_location("bp-diary", 5001)
    assert "location /bp-diary/ {" in conf
    assert "proxy_pass http://127.0.0.1:5001/;" in conf
    assert "proxy_set_header Host $host;" in conf


def test_render_task_redirect():
    conf = pd.render_task_redirect("task-1773", "bp-diary")
    assert "location /task-1773/ {" in conf
    assert "return 301 /bp-diary/;" in conf


def test_apply_alias_writes_stable_url(tmp_path, monkeypatch):
    d = tmp_path / "edge"
    monkeypatch.setenv("MCP_EDGE_CONF_DIR", str(d))
    monkeypatch.setenv("NGINX_BIN", "/bin/true")
    monkeypatch.setenv("DEPLOYMENT_HOST", "10.0.0.5")
    monkeypatch.setenv("DEPLOY_EDGE_PORT", "3080")
    url = pd.apply_alias("bp-diary", "task-1773", 5001)
    assert url == "http://10.0.0.5:3080/bp-diary/"
    assert "proxy_pass http://127.0.0.1:5001/;" in (d / "bp-diary.conf").read_text()
    assert "return 301 /bp-diary/;" in (d / "task-1773.conf").read_text()


def test_apply_alias_redeploy_switches_port_same_url(tmp_path, monkeypatch):
    """Acceptance (1): two deploys -> ONE stable URL pointing at the NEW port."""
    d = tmp_path / "edge"
    monkeypatch.setenv("MCP_EDGE_CONF_DIR", str(d))
    monkeypatch.setenv("NGINX_BIN", "/bin/true")
    monkeypatch.setenv("DEPLOYMENT_HOST", "127.0.0.1")
    u1 = pd.apply_alias("bp-diary", "task-1", 5001)
    u2 = pd.apply_alias("bp-diary", "task-2", 5002)
    assert u1 == u2
    assert "proxy_pass http://127.0.0.1:5002/;" in (d / "bp-diary.conf").read_text()


def test_apply_alias_rollback_when_nginx_rejects(tmp_path, monkeypatch):
    d = tmp_path / "edge"
    monkeypatch.setenv("MCP_EDGE_CONF_DIR", str(d))
    monkeypatch.setenv("NGINX_BIN", "/bin/false")
    assert pd.apply_alias("bp-diary", "task-1", 5001) is None
    assert not (d / "bp-diary.conf").exists()
    assert not (d / "task-1.conf").exists()


def test_apply_alias_restores_previous_conf_on_failure(tmp_path, monkeypatch):
    d = tmp_path / "edge"
    d.mkdir()
    (d / "bp-diary.conf").write_text("# old good conf\n", encoding="utf-8")
    monkeypatch.setenv("MCP_EDGE_CONF_DIR", str(d))
    monkeypatch.setenv("NGINX_BIN", "/bin/false")
    assert pd.apply_alias("bp-diary", "task-1", 5001) is None
    assert (d / "bp-diary.conf").read_text() == "# old good conf\n"


# ---------------------------------------------------------------- retirement

def test_is_test_container():
    assert pd.is_test_container("deploy-test-abc") is True
    assert pd.is_test_container("test-abc") is True
    assert pd.is_test_container("deploy-task-1773") is False
    assert pd.is_test_container("") is False


def test_retire_container_stops_prod_but_refuses_test(monkeypatch):
    calls = []

    class R:
        returncode = 0

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        return R()

    monkeypatch.setattr(pd.subprocess, "run", fake_run)
    assert pd.retire_container("deploy-test-x") is False
    assert calls == []
    assert pd.retire_container("deploy-task-1") is True
    assert calls[0][:2] == ["docker", "stop"]
    assert calls[0][2] == "deploy-task-1"
    assert calls[1][:2] == ["docker", "rm"]


# ------------------------------------------------------- manager: no product

def _mgr():
    m = T.__new__(T)
    m.task_storage = types.SimpleNamespace(connection=object(),
                                           get_task=lambda tid: {})
    m._activity = []
    m._log_activity = lambda tid, ev, agent=None, detail=None: m._activity.append((ev, detail))
    return m


def test_promote_returns_none_without_product():
    """Ban: preview deploys (no product_id) keep the task URL untouched."""
    m = _mgr()
    assert m._promote_product_alias("task-1", {"host_port": 5001,
                                               "container_id": "deploy-task-1"}, {}) is None
    assert m._product_env_file("task-1", {}) is None


def test_promote_returns_none_without_port():
    m = _mgr()
    assert m._promote_product_alias("task-1", {}, {"product_id": 7}) is None


# ------------------------------------------- manager: alias switch + retire

def _patch_product(monkeypatch, prev=None):
    monkeypatch.setattr(prod_mod, "urls", lambda conn, pid: {"name": "bp-diary"})
    state = {"prev": prev, "remembered": None, "retired": []}

    def fake_apply(name, tid, port):
        state["alias"] = (name, tid, port)
        return f"http://h:3080/{name}/"

    monkeypatch.setattr(pd, "previous_deployment", lambda conn, pid: state["prev"])
    monkeypatch.setattr(pd, "apply_alias", fake_apply)
    monkeypatch.setattr(pd, "remember_deployment",
                        lambda conn, pid, c, p, t, a, u=None: state.update(
                            remembered=(c, p, t, a), url=u))
    monkeypatch.setattr(pd, "retire_container",
                        lambda c: state["retired"].append(c) or True)
    return state


def test_promote_switches_alias_and_retires_previous(monkeypatch):
    """Acceptance (1): second deploy -> same URL, first container stopped,
    deploy_retired in activity."""
    state = _patch_product(monkeypatch,
                           prev={"container": "deploy-task-1", "port": 5001,
                                 "task_id": "task-1"})
    m = _mgr()
    url = m._promote_product_alias("task-2", {"host_port": 5002,
                                              "container_id": "deploy-task-2"},
                                   {"product_id": 7})
    assert url == "http://h:3080/bp-diary/"
    assert state["alias"] == ("bp-diary", "task-2", 5002)
    assert state["retired"] == ["deploy-task-1"]
    assert state["remembered"] == ("deploy-task-2", 5002, "task-2", "bp-diary")
    assert state["url"] == "http://h:3080/bp-diary/"  # gap #39: deploy_url persisted
    evs = [e for e in m._activity if e[0] == "deploy_retired"]
    assert evs and "deploy-task-1" in evs[0][1]


def test_promote_first_deploy_has_nothing_to_retire(monkeypatch):
    state = _patch_product(monkeypatch, prev=None)
    m = _mgr()
    assert m._promote_product_alias("task-1", {"host_port": 5001,
                                               "container_id": "deploy-task-1"},
                                    {"product_id": 7}) == "http://h:3080/bp-diary/"
    assert state["retired"] == []
    assert not [e for e in m._activity if e[0] == "deploy_retired"]


def test_promote_never_retires_test_container(monkeypatch):
    state = _patch_product(monkeypatch,
                           prev={"container": "deploy-test-x", "port": 5003,
                                 "task_id": "test-x"})
    m = _mgr()
    assert m._promote_product_alias("task-2", {"host_port": 5002,
                                               "container_id": "deploy-task-2"},
                                    {"product_id": 7})
    assert state["retired"] == []
    assert any(e[0] == "deploy_retired" and "test" in e[1] for e in m._activity)


def test_promote_keeps_task_url_when_nginx_fails(monkeypatch):
    monkeypatch.setattr(prod_mod, "urls", lambda conn, pid: {"name": "bp-diary"})
    monkeypatch.setattr(pd, "previous_deployment", lambda conn, pid: None)
    monkeypatch.setattr(pd, "apply_alias", lambda *a: None)
    m = _mgr()
    assert m._promote_product_alias("task-1", {"host_port": 5001,
                                               "container_id": "c"},
                                    {"product_id": 7}) is None


# ------------------------------------------------------ manager: env source

def test_product_env_file_materializes_declared_vars(monkeypatch, tmp_path):
    monkeypatch.setattr(prod_mod, "urls", lambda conn, pid: {"name": "bp-diary"})
    src = tmp_path / "host.env"
    src.write_text("PRODUCT_BP_DIARY_ENV_LLM_PROVIDER_MODEL_AND_KEY_SOURCE=/root/qwen/llm.env\n",
                   encoding="utf-8")
    monkeypatch.setenv("PRODUCT_ENV_SOURCE", str(src))
    monkeypatch.setenv("PRODUCT_ENV_DIR", str(tmp_path / "gen"))
    m = _mgr()
    path = m._product_env_file("task-1", {"product_id": 7})
    assert path and path.endswith("bp-diary.env")
    assert "LLM_PROVIDER_MODEL_AND_KEY_SOURCE=/root/qwen/llm.env" in open(path).read()
    assert any(e[0] == "deploy_env" for e in m._activity)


def test_product_env_file_none_when_nothing_declared(monkeypatch, tmp_path):
    monkeypatch.setattr(prod_mod, "urls", lambda conn, pid: {"name": "bp-diary"})
    src = tmp_path / "host.env"
    src.write_text("LLM_MODEL=x\n", encoding="utf-8")
    monkeypatch.setenv("PRODUCT_ENV_SOURCE", str(src))
    m = _mgr()
    assert m._product_env_file("task-1", {"product_id": 7}) is None


# ----------------------------------------------------- deploy payload wiring

def _deploy_mgr():
    m = T.__new__(T)

    class Reg:
        @staticmethod
        def list_services(use_cache=False):
            return [{"name": "devops-release-engineer", "endpoint": "http://127.0.0.1:9/mcp"}]
    m.mcp_registry_client = Reg()
    m._calls = []
    return m


def test_deploy_multifile_passes_env_file(monkeypatch):
    m = _deploy_mgr()
    payloads = []

    class Resp:
        @staticmethod
        def json():
            return {"result": {"deployment_url": "http://h:3080/task-1/"}}

    def fake_post(url, json=None, timeout=None):
        payloads.append(json)
        return Resp()

    monkeypatch.setattr(ta.requests, "post", fake_post)
    out = m._deploy_multifile("task-1", "git://x", env_file="/gen/bp-diary.env")
    args = payloads[0]["params"]["arguments"]
    assert args["env_file"] == "/gen/bp-diary.env"
    assert out.get("deployment_url")


def test_deploy_multifile_payload_unchanged_without_product(monkeypatch):
    """Ban: preview deploys send exactly the old payload (no env_file key)."""
    m = _deploy_mgr()
    payloads = []

    class Resp:
        @staticmethod
        def json():
            return {"result": {"deployment_url": "http://h:3080/task-1/"}}

    def fake_post(url, json=None, timeout=None):
        payloads.append(json)
        return Resp()

    monkeypatch.setattr(ta.requests, "post", fake_post)
    m._deploy_multifile("task-1", "git://x")
    assert "env_file" not in payloads[0]["params"]["arguments"]


# ------------------------------------------- devops: docker run gets --env-file

def test_devops_multi_file_docker_run_uses_env_file(tmp_path, monkeypatch):
    """Acceptance (2): the container always starts with --env-file from the
    declarative source, not env baked into the image."""
    from devops_release_engineer_mcp_server.handlers import server_handlers as sh

    calls = []

    class R:
        returncode = 0
        stdout = "running 0"
        stderr = ""

    def fake_run(cmd, *a, **kw):
        calls.append([str(x) for x in cmd])
        return R()

    monkeypatch.setattr(sh.subprocess, "run", fake_run)
    monkeypatch.setattr(sh.time, "sleep", lambda s: None)

    h = sh.DevOpsReleaseEngineerHandlers.__new__(sh.DevOpsReleaseEngineerHandlers)
    h._get_deploy_env = lambda tid: {}
    h._find_available_port = lambda: 5001
    h._edge_route = lambda tid, port: f"http://h:3080/{tid}/"
    h._store_deployment = lambda *a, **k: None
    h._update_task_with_deployment_url = lambda *a, **k: None

    res_root = tmp_path / "res"
    res_root.mkdir()
    (res_root / "app.py").write_text("print('ok')\n", encoding="utf-8")
    envf = tmp_path / "bp-diary.env"
    envf.write_text("LLM_PROVIDER_MODEL_AND_KEY_SOURCE=/root/qwen/llm.env\n", encoding="utf-8")

    out = h._deploy_multi_file("task-1", str(res_root), str(tmp_path / "dep"),
                               5000, types.SimpleNamespace(info=lambda *a: None),
                               "git://x", str(tmp_path / "gw"), "256m", "0.5",
                               env_file=str(envf))
    assert out.get("success")
    run = next(c for c in calls if c[:2] == ["docker", "run"])
    i = run.index("--env-file")
    assert run[i + 1] == str(envf)

    # and without env_file the payload is exactly as before (ban)
    calls.clear()
    out2 = h._deploy_multi_file("task-2", str(res_root), str(tmp_path / "dep2"),
                                5000, types.SimpleNamespace(info=lambda *a: None),
                                "git://x", str(tmp_path / "gw"), "256m", "0.5")
    assert out2.get("success")
    run2 = next(c for c in calls if c[:2] == ["docker", "run"])
    assert "--env-file" not in run2


# --------------------------------- acceptance (2): env survives the image swap

_CONFIG_STUB = '''
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/api/config"):
            body = json.dumps({
                "llm_source": os.environ.get("LLM_PROVIDER_MODEL_AND_KEY_SOURCE", ""),
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *a):
        pass


srv = HTTPServer(("127.0.0.1", 0), H)
sys.stdout.write(str(srv.server_address[1]) + "\\n")
sys.stdout.flush()
srv.serve_forever()
'''


def _docker_env_from_file(path):
    """What `docker run --env-file` puts into the container: KEY=VALUE lines of
    the file, on top of a base env that has NO product var (the 'fresh image')."""
    env = {k: v for k, v in os.environ.items()
           if k != "LLM_PROVIDER_MODEL_AND_KEY_SOURCE"}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def test_env_file_feeds_config_endpoint_after_image_swap(tmp_path):
    """Acceptance (2): the declared product var reaches a /api/config-like stub
    from the --env-file, so a new image without the baked-in var still works."""
    import json
    import subprocess
    import urllib.request

    monkey_src = tmp_path / "host.env"
    monkey_src.write_text(
        "PRODUCT_BP_DIARY_ENV_LLM_PROVIDER_MODEL_AND_KEY_SOURCE=/root/qwen/llm.env\n",
        encoding="utf-8")
    env_file = pd.write_env_file("bp-diary", pd.product_env("bp-diary", str(monkey_src)),
                                 dest_dir=str(tmp_path))

    stub = tmp_path / "stub_app.py"
    stub.write_text(_CONFIG_STUB, encoding="utf-8")
    try:
        proc = subprocess.Popen([sys.executable, str(stub)], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=_docker_env_from_file(env_file),
                                text=True)
    except OSError as e:  # sandbox without process spawning
        pytest.skip(f"cannot start stub app: {e}")
    try:
        port = (proc.stdout.readline() or "").strip()
        if not port.isdigit():
            pytest.skip("stub app did not bind")
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/config", timeout=10) as r:
            got = json.loads(r.read().decode("utf-8"))
        assert got["llm_source"] == "/root/qwen/llm.env"
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_env_file_empty_image_env_is_the_only_difference(tmp_path):
    """Without the declared var the deploy passes no env-file at all, so the
    container runs on image env exactly as before (ban on behavior change)."""
    src = tmp_path / "host.env"
    src.write_text("SOMETHING_ELSE=1\n", encoding="utf-8")
    assert pd.product_env("bp-diary", source=str(src)) == {}


# --------------------------------------- nginx -t on the generated locations

NGINX_BIN = os.environ.get("NGINX_BIN") or "/usr/sbin/nginx"


@pytest.mark.skipif(not os.path.exists(NGINX_BIN), reason="nginx not installed")
def test_generated_locations_pass_nginx_t(tmp_path):
    """The generator output must be a valid nginx http/server include: real
    `nginx -t`, scratch prefix, alongside the shipped artifacts.conf."""
    import subprocess

    conf_dir = tmp_path / "mcp-deployments"
    conf_dir.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()
    (conf_dir / "bp-diary.conf").write_text(
        pd.render_alias_location(pd.alias_for("bp-diary"), 5001), encoding="utf-8")
    (conf_dir / "task-1773183204546.conf").write_text(
        pd.render_task_redirect("task-1773183204546", "bp-diary"), encoding="utf-8")
    shipped = os.path.join(os.path.dirname(ROOT), "deploy", "nginx", "artifacts.conf")
    if os.path.exists(shipped):
        (conf_dir / "artifacts.conf").write_text(
            open(shipped, encoding="utf-8").read(), encoding="utf-8")
    main = tmp_path / "nginx.conf"
    main.write_text(f"""
worker_processes 1;
pid {logs}/nginx.pid;
error_log {logs}/error.log;
events {{ worker_connections 64; }}
http {{
    access_log {logs}/access.log;
    client_body_temp_path {logs}/client_body;
    proxy_temp_path {logs}/proxy;
    fastcgi_temp_path {logs}/fastcgi;
    uwsgi_temp_path {logs}/uwsgi;
    scgi_temp_path {logs}/scgi;
    server {{
        listen 3999;
        server_name _;
        include {conf_dir}/*.conf;
        location / {{ return 404; }}
    }}
}}
""", encoding="utf-8")
    r = subprocess.run([NGINX_BIN, "-t", "-c", str(main), "-p", str(tmp_path)],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, (r.stdout or "") + (r.stderr or "")
