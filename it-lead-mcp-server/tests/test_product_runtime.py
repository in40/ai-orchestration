"""Product runtime registry tests (rework: Deployments tab «Продукты»).

Covers:
1) adopt_existing_deployments backfill over a FAKE `docker ps` output
   (docker CLI fully mocked, DB is a canned fake conn)
2) runtime endpoints on the web-ui backend (start/stop mocked via
   _it_lead_tool monkeypatch; FastAPI TestClient)
3) title join from task_registry in GET /api/deployments
4) ensure_schema guarantees products.deploy_* columns idempotently

Run: python -m pytest it-lead-mcp-server/tests/test_product_runtime.py -q
"""
import os
import sys
import tempfile
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # it-lead-mcp-server/
sys.path.insert(0, ROOT)

from it_lead_mcp_server.utils import product_deploy as pd  # noqa: E402


# ------------------------------------------------------------- fake DB plumbing

class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []

    def execute(self, sql, params=None):
        s = " ".join(str(sql).split())
        self.conn.log.append((s, params))
        d = self.conn.data
        if s.startswith("ALTER") or s.startswith("CREATE"):
            self._rows = []
        elif s.startswith("UPDATE products"):
            d.setdefault("updates", []).append(params)
            self._rows = []
        elif s.startswith("UPDATE task_registry"):
            d.setdefault("activity", []).append(params)
            self._rows = []
        elif s.startswith("SELECT id, name, deploy_container") and "deploy_url" in s:
            self._rows = d.get("products_full", [])
        elif s.startswith("SELECT id, name, deploy_container"):
            self._rows = d.get("products", [])
        elif "metadata->>'product_id'" in s:
            self._rows = d.get("task_products", [])
        elif s.startswith("SELECT task_id, title"):
            self._rows = d.get("titles", [])
        elif s.startswith("SELECT deploy_container, deploy_port, deploy_url"):
            self._rows = d.get("one_product", [])
        else:
            self._rows = []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def close(self):
        pass


class FakeConn:
    def __init__(self, data=None):
        self.data = data or {}
        self.log = []

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        pass


def fake_docker(states=None, ports=None, ps_lines=None, fail=False):
    """Stand in for subprocess.run on docker CLI calls. Returns (calls, run)."""
    states = states or {}
    ports = ports or {}
    calls = []

    def run(cmd, *a, **kw):
        calls.append([str(x) for x in cmd])
        if fail:
            return types.SimpleNamespace(returncode=1, stdout="", stderr="docker: not found")
        joined = " ".join(str(x) for x in cmd)
        out = ""
        if cmd[:2] == ["docker", "ps"]:
            out = "\n".join(ps_lines or [])
        elif "State.Status" in joined:
            name = cmd[-1]
            if name in states:
                out = states[name]
            else:
                return types.SimpleNamespace(returncode=1, stdout="",
                                             stderr="Error: No such object")
        elif "PortBindings" in joined:
            out = str(ports.get(cmd[-1], ""))
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")

    return calls, run


# ------------------------------------------------------------------ schema

def test_ensure_schema_adds_deploy_url_idempotently():
    conn = FakeConn()
    pd.ensure_schema(conn)
    pd.ensure_schema(conn)  # idempotent: plain IF NOT EXISTS ALTERs
    sqls = [s for s, _ in conn.log]
    for col in ("deploy_container", "deploy_port", "deploy_url"):
        assert any(f"ADD COLUMN IF NOT EXISTS {col}" in s for s in sqls)


# ------------------------------------------------------------------ backfill

def _listening(monkeypatch, ok_ports):
    """Only the listed host ports 'actually listen' (docker is mocked, so the
    real socket probe is stubbed to the ports a test declares live)."""
    ok = {str(p) for p in ok_ports}
    monkeypatch.setattr(pd, "port_is_listening",
                        lambda port, host="127.0.0.1": str(port) in ok)


def _flux_scenario():
    """flux2-image-studio (products.id=2) has no runtime row; bp-diary (id=1)
    is bound to a running container and must be left alone."""
    return FakeConn({
        "products": [(1, "bp-diary", "deploy-task-1", 5001),
                     (2, "flux2-image-studio", None, None)],
        "task_products": [("task-9", "2", "2026-01-05"), ("task-1", "1", "2026-01-01")],
    })


def test_adopt_binds_running_container(monkeypatch):
    """A running candidate whose published port listens is adopted."""
    conn = _flux_scenario()
    calls, run = fake_docker(
        ps_lines=["deploy-task-9\trunning", "deploy-task-1\trunning"],
        states={"deploy-task-9": "running", "deploy-task-1": "running"},
        ports={"deploy-task-9": "5005"})
    monkeypatch.setattr(pd.subprocess, "run", run)
    _listening(monkeypatch, [5005])
    monkeypatch.setattr(pd, "apply_alias",
                        lambda name, tid, port: f"http://h:3080/{name}/")

    adopted = pd.adopt_existing_deployments(conn)

    assert adopted == [{"product_id": 2, "container": "deploy-task-9",
                        "port": 5005,
                        "url": "http://h:3080/flux2-image-studio/"}]
    upd = conn.data["updates"][0]
    assert upd == ("deploy-task-9", 5005, "http://h:3080/flux2-image-studio/",
                   "task-9", "flux2-image-studio", 2)


def test_adopt_rejects_exited_candidate(monkeypatch):
    """req #1: an exited candidate is never adopted (the PR #37 regression)."""
    conn = FakeConn({
        "products": [(2, "flux2-image-studio", None, None)],
        "task_products": [("task-9", "2", "2026-01-05")],
    })
    _, run = fake_docker(
        ps_lines=["deploy-task-9\texited"],
        states={"deploy-task-9": "exited"},
        ports={"deploy-task-9": "5005"})
    monkeypatch.setattr(pd.subprocess, "run", run)
    _listening(monkeypatch, [5005])
    assert pd.adopt_existing_deployments(conn) == []
    assert "updates" not in conn.data


def test_adopt_rejects_port_not_listening(monkeypatch):
    """req #1: running is not enough - the PortBindings port must listen."""
    conn = FakeConn({
        "products": [(2, "flux2-image-studio", None, None)],
        "task_products": [("task-9", "2", "2026-01-05")],
    })
    _, run = fake_docker(
        ps_lines=["deploy-task-9\trunning"],
        states={"deploy-task-9": "running"},
        ports={"deploy-task-9": "5005"})
    monkeypatch.setattr(pd.subprocess, "run", run)
    _listening(monkeypatch, [])  # nothing listening on 5005
    assert pd.adopt_existing_deployments(conn) == []
    assert "updates" not in conn.data


def test_adopt_picks_freshest_of_two_live(monkeypatch):
    """req #1: among several live candidates pick the newest task (created_at),
    not the last by name/id."""
    conn = FakeConn({
        "products": [(2, "flux2-image-studio", None, None)],
        "task_products": [("task-old", "2", "2026-01-01"),
                          ("task-new", "2", "2026-06-01")],
    })
    _, run = fake_docker(
        ps_lines=["deploy-task-old\trunning", "deploy-task-new\trunning"],
        states={"deploy-task-old": "running", "deploy-task-new": "running"},
        ports={"deploy-task-old": "5010", "deploy-task-new": "5020"})
    monkeypatch.setattr(pd.subprocess, "run", run)
    _listening(monkeypatch, [5010, 5020])
    monkeypatch.setattr(pd, "apply_alias",
                        lambda name, tid, port: f"http://h:3080/{name}/")
    adopted = pd.adopt_existing_deployments(conn)
    assert adopted[0]["container"] == "deploy-task-new"
    assert adopted[0]["port"] == 5020


def test_adopt_valid_runtime_not_overwritten(monkeypatch):
    """req #2: a product whose container exists and runs is untouched - no
    rewrite, no alias regeneration, no candidate scan."""
    conn = FakeConn({
        "products": [(2, "flux2-image-studio", "deploy-task-9", 5005)],
        "task_products": [("task-9", "2", "2026-01-05")],
    })
    calls, run = fake_docker(
        ps_lines=["deploy-task-9\trunning"],
        states={"deploy-task-9": "running"},
        ports={"deploy-task-9": "5005"})
    monkeypatch.setattr(pd.subprocess, "run", run)
    alias_calls = []
    monkeypatch.setattr(pd, "apply_alias",
                        lambda *a: alias_calls.append(a) or "http://x/")
    assert pd.adopt_existing_deployments(conn) == []
    assert "updates" not in conn.data
    assert alias_calls == []
    assert not [c for c in calls if c[:2] == ["docker", "ps"]]


def test_adopt_port_conflict_logs_event_without_record(monkeypatch):
    """req #3: candidate port already served by another product's live
    container -> alias_port_conflict activity, no writes, no alias change."""
    conn = FakeConn({
        "products": [(10, "bp-diary-web", None, None),
                     (7, "other-prod", "deploy-task-7", 5001)],
        "task_products": [("task-10", "10", "2026-01-05"),
                          ("task-7", "7", "2026-01-01")],
    })
    _, run = fake_docker(
        ps_lines=["deploy-task-10\trunning", "deploy-task-7\trunning"],
        states={"deploy-task-10": "running", "deploy-task-7": "running"},
        ports={"deploy-task-10": "5001", "deploy-task-7": "5001"})
    monkeypatch.setattr(pd.subprocess, "run", run)
    _listening(monkeypatch, [5001])
    events = []
    monkeypatch.setattr(pd, "apply_alias",
                        lambda *a: (_ for _ in ()).throw(AssertionError("alias touched")))

    def log_act(tid, ev, agent=None, detail=None):
        events.append((tid, ev, detail))

    adopted = pd.adopt_existing_deployments(conn, log_activity=log_act)
    assert adopted == []
    assert "updates" not in conn.data
    assert any(e[1] == "alias_port_conflict" for e in events)


def test_adopt_skips_test_containers(monkeypatch):
    """req #3: test-* containers are never backfilled into a product."""
    conn = FakeConn({
        "products": [(2, "flux2-image-studio", None, None)],
        "task_products": [("test-flappy", "2", "2026-06-01")],
    })
    _, run = fake_docker(
        ps_lines=["deploy-test-flappy\trunning"],
        states={"deploy-test-flappy": "running"},
        ports={"deploy-test-flappy": "5001"})
    monkeypatch.setattr(pd.subprocess, "run", run)
    _listening(monkeypatch, [5001])
    assert pd.adopt_existing_deployments(conn) == []
    assert "updates" not in conn.data


def test_adopt_survives_docker_down(monkeypatch):
    conn = _flux_scenario()
    _, run = fake_docker(fail=True)
    monkeypatch.setattr(pd.subprocess, "run", run)
    assert pd.adopt_existing_deployments(conn) == []
    assert "updates" not in conn.data


# ------------------------------------------------------------------ runtime

def test_get_product_runtime_states(monkeypatch):
    conn = FakeConn({"one_product": [("deploy-task-9", 5005, "http://h:3080/f/")]})
    _, run = fake_docker(states={"deploy-task-9": "running"})
    monkeypatch.setattr(pd.subprocess, "run", run)
    rt = pd.get_product_runtime(conn, 2)
    assert rt == {"container": "deploy-task-9", "status": "running",
                  "url": "http://h:3080/f/", "port": 5005}

    _, run2 = fake_docker(states={"deploy-task-9": "exited"})
    monkeypatch.setattr(pd.subprocess, "run", run2)
    assert pd.get_product_runtime(conn, 2)["status"] == "exited"

    _, run3 = fake_docker(states={})  # container gone from docker
    monkeypatch.setattr(pd.subprocess, "run", run3)
    assert pd.get_product_runtime(conn, 2)["status"] == "none"

    empty = FakeConn({"one_product": [(None, None, None)]})
    assert pd.get_product_runtime(empty, 3) == {"container": None, "status": "none",
                                                "url": None, "port": None}


def test_get_product_runtime_checks_docker_not_columns(monkeypatch):
    """req #4: a deploy_container column that no longer exists in docker reports
    status 'none' (not 'error'), because the real docker state is checked."""
    conn = FakeConn({"one_product": [("deploy-gone", 5005, "http://h:3080/f/")]})
    _, run = fake_docker(states={})  # docker has no such container
    monkeypatch.setattr(pd.subprocess, "run", run)
    rt = pd.get_product_runtime(conn, 2)
    assert rt["status"] == "none"
    assert "error" not in rt


def test_control_product_runtime_start_stop(monkeypatch):
    conn = FakeConn({"one_product": [("deploy-task-9", 5005, "http://h:3080/f/")]})
    calls, run = fake_docker(states={"deploy-task-9": "running"})
    monkeypatch.setattr(pd.subprocess, "run", run)

    res = pd.control_product_runtime(conn, 2, "start")
    assert res["success"] is True and res["status"] == "running"
    docker_calls = [c for c in calls if c[:2] == ["docker", "start"]]
    assert docker_calls and docker_calls[0][2] == "deploy-task-9"

    res = pd.control_product_runtime(conn, 2, "stop")
    assert res["success"] is True
    assert any(c[:2] == ["docker", "stop"] for c in calls)


def test_control_product_runtime_errors_are_plain_text(monkeypatch):
    conn = FakeConn({"one_product": [("deploy-task-9", 5005, None)]})

    def run_fail(cmd, *a, **kw):
        return types.SimpleNamespace(returncode=1, stdout="",
                                     stderr="Error response from daemon: no such container")
    monkeypatch.setattr(pd.subprocess, "run", run_fail)
    res = pd.control_product_runtime(conn, 2, "restart")
    assert res["success"] is False
    assert "no such container" in res["error"]

    res = pd.control_product_runtime(conn, 2, "destroy")
    assert res["success"] is False and "start, stop, restart" in res["error"]

    empty = FakeConn({"one_product": [(None, None, None)]})
    res = pd.control_product_runtime(empty, 3, "start")
    assert res["success"] is False and "нет задеплоенного контейнера" in res["error"]


# ------------------------------------------------------------------ titles

def test_task_titles_join():
    conn = FakeConn({"titles": [("task-9", "Задеплоить flux2-image-studio")]})
    assert pd.task_titles(conn, ["task-9", "task-1"]) == {
        "task-9": "Задеплоить flux2-image-studio"}
    assert pd.task_titles(conn, []) == {}


def test_list_product_runtimes_rows(monkeypatch):
    conn = FakeConn({
        "products_full": [(2, "flux2-image-studio", "deploy-task-9", 5005,
                           "http://h:3080/flux2-image-studio/", "task-9")],
        "titles": [("task-9", "Задеплоить flux2-image-studio")],
    })
    _, run = fake_docker(states={"deploy-task-9": "exited"})
    monkeypatch.setattr(pd.subprocess, "run", run)
    rows = pd.list_product_runtimes(conn)
    assert rows == [{"product_id": 2, "name": "flux2-image-studio",
                     "container": "deploy-task-9", "port": 5005,
                     "url": "http://h:3080/flux2-image-studio/",
                     "status": "exited", "task_id": "task-9",
                     "title": "Задеплоить flux2-image-studio"}]


# ------------------------------------------------------- web-ui backend routes

@pytest.fixture(scope="module")
def webui_main():
    """Import the FastAPI app with the env it needs (settings + static mounts)."""
    os.environ.setdefault("LLM_MODEL", "test/model")
    os.environ.setdefault("SHOTS_DIR", tempfile.mkdtemp(prefix="shots-"))
    os.environ.setdefault("ARTIFACTS_DIR", tempfile.mkdtemp(prefix="arts-"))
    sys.path.insert(0, os.path.join(ROOT, "web-ui", "backend"))
    import main as m
    return m


def _client(webui_main, monkeypatch, tool_impl=None, deps=None):
    from fastapi.testclient import TestClient
    calls = []

    async def fake_tool(name, arguments):
        calls.append((name, dict(arguments or {})))
        if tool_impl:
            return tool_impl(name, arguments)
        return {}

    async def fake_fetch(status_filter="running"):
        return list(deps or [])

    monkeypatch.setattr(webui_main, "_it_lead_tool", fake_tool)
    monkeypatch.setattr(webui_main, "fetch_deployments_from_it_lead", fake_fetch)
    return TestClient(webui_main.app), calls


def test_products_runtime_endpoints(webui_main, monkeypatch):
    def impl(name, args):
        if name == "get_product_runtime":
            return {"container": "deploy-task-9", "status": "exited",
                    "url": "http://h:3080/flux2-image-studio/", "port": 5005}
        if name == "control_product_runtime":
            return {"success": True, "action": args["action"],
                    "container": "deploy-task-9", "status": "running"}
        return {}

    client, calls = _client(webui_main, monkeypatch, tool_impl=impl)

    r = client.get("/api/products/2/runtime")
    assert r.status_code == 200
    assert r.json()["status"] == "exited"
    assert ("get_product_runtime", {"id": 2}) in calls

    r = client.post("/api/products/2/runtime/start")
    assert r.status_code == 200 and r.json()["success"] is True
    assert ("control_product_runtime", {"id": 2, "action": "start"}) in calls

    r = client.post("/api/products/2/runtime/stop")
    assert r.status_code == 200

    r = client.post("/api/products/2/runtime/nuke")
    assert r.status_code == 400
    assert "start" in r.json()["detail"]


def test_products_runtime_error_surfaces_as_text(webui_main, monkeypatch):
    def impl(name, args):
        if name == "control_product_runtime":
            return {"success": False,
                    "error": "docker stop deploy-task-9: Error response from daemon"}
        return {}

    client, _ = _client(webui_main, monkeypatch, tool_impl=impl)
    r = client.post("/api/products/2/runtime/stop")
    assert r.status_code == 502
    assert "Error response from daemon" in r.json()["detail"]


def test_products_runtimes_backfills_first(webui_main, monkeypatch):
    def impl(name, args):
        if name == "list_product_runtimes":
            return {"success": True, "runtimes": [
                {"product_id": 2, "name": "flux2-image-studio",
                 "status": "exited", "url": "http://h:3080/flux2-image-studio/"}]}
        return {"success": True, "adopted": []}

    client, calls = _client(webui_main, monkeypatch, tool_impl=impl)
    r = client.get("/api/products/runtimes")
    assert r.status_code == 200
    assert r.json()["runtimes"][0]["name"] == "flux2-image-studio"
    names = [n for n, _ in calls]
    assert names.index("adopt_existing_deployments") < names.index("list_product_runtimes")


def test_deployments_join_titles_from_task_registry(webui_main, monkeypatch):
    deps = [{"task_id": "task-9", "status": "running",
             "container_id": "deploy-task-9", "deployment_url": "http://h:3080/task-9/"},
            {"task_id": "task-7", "status": "stopped", "container_id": "deploy-task-7"}]

    def impl(name, args):
        if name == "get_task_titles":
            assert sorted(args["task_ids"]) == ["task-7", "task-9"]
            return {"titles": {"task-9": "Задеплоить flux2-image-studio"}}
        return {"success": True, "adopted": []}

    client, calls = _client(webui_main, monkeypatch, tool_impl=impl, deps=deps)
    r = client.get("/api/deployments?status_filter=all")
    assert r.status_code == 200
    rows = r.json()
    assert rows[0]["title"] == "Задеплоить flux2-image-studio"
    assert rows[1]["title"] == ""  # unknown task -> empty, row still returned
    assert ("adopt_existing_deployments", {}) in calls[:1]
