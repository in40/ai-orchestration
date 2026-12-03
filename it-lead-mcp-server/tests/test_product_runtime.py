"""Product runtime registry tests (Deployments-tab rework).

Covers:
1) adopt_existing_deployments backfill over a FAKE `docker ps` output (docker
   is never real here): task -> product_id lookup, port from PortBindings,
   URL from apply_alias, never overwrites a registered runtime;
2) runtime endpoints on the web-ui backend (GET runtime, POST start/stop with
   the docker control mocked, stop-all-except-products);
3) GET /api/deployments joins the task title from task_registry and flags
   product containers.

Run: python -m pytest it-lead-mcp-server/tests/test_product_runtime.py -q
"""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)                      # it-lead-mcp-server/
BACKEND = os.path.join(ROOT, "web-ui", "backend")
sys.path.insert(0, ROOT)

from it_lead_mcp_server.utils import product_deploy as pd  # noqa: E402


# --------------------------------------------------------------------- fakes

class FakeCursor:
    def __init__(self, db):
        self.db = db
        self.rows = []

    def execute(self, sql, params=None):
        self.db.log.append((" ".join(str(sql).split()), params))
        self.rows = self.db.match(sql, params)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows or []

    def close(self):
        pass


class FakeDB:
    """Pattern-matched canned query results, psycopg2-cursor-shaped."""

    def __init__(self, responses=None):
        self.responses = responses or []
        self.log = []
        self.commits = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def match(self, sql, params):
        for pattern, result in self.responses:
            if pattern in sql:
                return result(params) if callable(result) else result
        return []

    def updates(self, prefix="UPDATE"):
        return [s for s, _ in self.log if s.startswith(prefix)]


def fake_docker(ps_out="", portbindings=None, states=None, stop_rc=0):
    """Stand-in for subprocess docker: `docker ps`, inspect status/ports and
    start/stop/restart. Returns (run, calls)."""
    calls = []

    def run(args, timeout=None):
        args = [str(a) for a in args]
        calls.append(args)

        class R:
            returncode = 0
            stdout = ""
            stderr = ""
        r = R()
        if args[:2] == ["docker", "ps"]:
            r.stdout = ps_out
        elif any("State.Status" in a for a in args):
            r.stdout = (states or {}).get(args[-1], "running") + "\n"
        elif any("PortBindings" in a for a in args):
            r.stdout = json.dumps((portbindings or {}).get(args[-1], {}))
        elif args[1] in ("start", "stop", "restart"):
            r.returncode = stop_rc
            if stop_rc:
                r.stderr = f"Error response from daemon: no such container: {args[-1]}"
        return r

    return run, calls


# ------------------------------------------------- 1) backfill (fake docker ps)

def test_adopt_backfills_product_from_fake_docker_ps(monkeypatch):
    run, _ = fake_docker(
        ps_out="deploy-task-100\trunning\n",
        portbindings={"deploy-task-100":
                      {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "5055"}]}})
    db = FakeDB([
        ("FROM task_registry", [("Собрать flux2", {"creation_params": {"product_id": 2}})]),
        ("FROM products WHERE id", [("flux2-image-studio", None, None)]),
        ("UPDATE products SET deploy_container", []),
    ])
    monkeypatch.setattr(pd, "apply_alias",
                        lambda name, tid, port: f"http://h:3080/{name}/")

    adopted = pd.adopt_existing_deployments(db, run=run)

    assert len(adopted) == 1
    a = adopted[0]
    assert a["product_id"] == 2 and a["name"] == "flux2-image-studio"
    assert a["container"] == "deploy-task-100"
    assert a["port"] == 5055                       # from HostConfig.PortBindings
    assert a["url"] == "http://h:3080/flux2-image-studio/"  # alias via apply_alias
    assert a["task_id"] == "task-100"
    upd = db.updates("UPDATE products SET deploy_container")
    assert len(upd) == 1
    params = [p for s, p in db.log if s.startswith("UPDATE products")][0]
    assert params == ("deploy-task-100", 5055, "http://h:3080/flux2-image-studio/",
                      "task-100", 2)


def test_adopt_never_overwrites_registered_runtime():
    run, _ = fake_docker(ps_out="deploy-task-100\trunning\n")
    db = FakeDB([
        ("FROM task_registry", [("t", {"product_id": 2})]),
        ("FROM products WHERE id", [("flux2-image-studio", "deploy-task-77", 5044)]),
    ])
    assert pd.adopt_existing_deployments(db, run=run) == []
    assert db.updates("UPDATE products") == []


def test_adopt_skips_tasks_without_product_and_foreign_names():
    run, _ = fake_docker(ps_out="deploy-task-200\texited\nhelper-deploy-task-9\trunning\n")
    db = FakeDB([
        ("FROM task_registry", [("preview", {"creation_params": {}})]),
    ])
    assert pd.adopt_existing_deployments(db, run=run) == []
    assert db.updates("UPDATE products") == []


def test_adopt_reads_metadata_arriving_as_json_text(monkeypatch):
    run, _ = fake_docker(
        ps_out="deploy-task-300\trunning\n",
        portbindings={"deploy-task-300": {"5000/tcp": [{"HostPort": "5061"}]}})
    db = FakeDB([
        ("FROM task_registry",
         [("t", json.dumps({"original_arguments": {"metadata": {"product_id": 5}}}))]),
        ("FROM products WHERE id", [("bp-diary", None, None)]),
        ("UPDATE products SET deploy_container", []),
    ])
    monkeypatch.setattr(pd, "apply_alias",
                        lambda name, tid, port: f"http://h:3080/{name}/")
    adopted = pd.adopt_existing_deployments(db, run=run)
    assert adopted and adopted[0]["product_id"] == 5 and adopted[0]["port"] == 5061


def test_stop_non_product_deployments_keeps_products_and_tests():
    run, calls = fake_docker(ps_out="deploy-task-1\ndeploy-task-2\ndeploy-test-3\n")
    db = FakeDB([("SELECT COALESCE(deploy_container", [("deploy-task-1",)])])
    stopped = pd.stop_non_product_deployments(db, run=run)
    assert stopped == ["deploy-task-2"]
    stops = [c for c in calls if c[1] == "stop"]
    assert stops == [["docker", "stop", "deploy-task-2"]]


def test_control_container_messages(monkeypatch):
    run, _ = fake_docker()
    ok, msg = pd.control_container("c1", "start", run=run)
    assert ok and "c1" in msg
    ok, msg = pd.control_container("", "start", run=run)
    assert not ok and "контейнера" in msg
    ok, msg = pd.control_container("c1", "launch", run=run)
    assert not ok
    bad, _ = fake_docker(stop_rc=1)
    ok, msg = pd.control_container("ghost", "stop", run=bad)
    assert not ok and "no such container" in msg


# ------------------------------------------- web-ui backend endpoint wiring

os.environ.setdefault("LLM_MODEL", "test-model")
os.environ.setdefault("LLM_PROVIDER_URL", "http://127.0.0.1:1/v1")
sys.path.insert(0, BACKEND)
import main as webui_main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture()
def client(monkeypatch):
    # no startup backfill against a real DB/docker in tests
    monkeypatch.setattr(webui_main, "_backfill_product_runtimes", lambda: [])
    with TestClient(webui_main.app) as c:
        yield c


PRODUCT_ROW = ("flux2-image-studio", "deploy-task-100", 5055,
               "http://h:3080/flux2-image-studio/", "task-100")


def _product_db():
    return FakeDB([
        ("FROM products WHERE id", [PRODUCT_ROW]),
        ("SELECT COALESCE(deploy_container", [("deploy-task-100",)]),
    ])


def test_get_product_runtime_endpoint(client, monkeypatch):
    db = _product_db()
    monkeypatch.setattr(webui_main, "_runtime_db", lambda: db)
    monkeypatch.setattr(webui_main._pd(), "container_status",
                        lambda name, run=None: "running")
    r = client.get("/api/products/2/runtime")
    assert r.status_code == 200
    body = r.json()
    assert body["container"] == "deploy-task-100"
    assert body["status"] == "running"
    assert body["url"] == "http://h:3080/flux2-image-studio/"
    assert body["port"] == 5055


def test_get_product_runtime_unknown_product_404(client, monkeypatch):
    monkeypatch.setattr(webui_main, "_runtime_db", lambda: FakeDB([]))
    assert client.get("/api/products/99/runtime").status_code == 404


def test_product_runtime_start_stop_mocks_docker(client, monkeypatch):
    monkeypatch.setattr(webui_main, "_runtime_db", lambda: _product_db())
    seen = []

    def fake_control(container, action, run=None, timeout=90):
        seen.append((container, action))
        return True, f"{container}: {action} выполнен"

    monkeypatch.setattr(webui_main._pd(), "control_container", fake_control)
    assert client.post("/api/products/2/runtime/start").status_code == 200
    assert client.post("/api/products/2/runtime/stop").status_code == 200
    assert client.post("/api/products/2/runtime/restart").status_code == 200
    assert seen == [("deploy-task-100", "start"),
                    ("deploy-task-100", "stop"),
                    ("deploy-task-100", "restart")]


def test_product_runtime_stop_error_surfaces_text(client, monkeypatch):
    monkeypatch.setattr(webui_main, "_runtime_db", lambda: _product_db())
    monkeypatch.setattr(
        webui_main._pd(), "control_container",
        lambda c, a, run=None, timeout=90: (False, "Error response from daemon: nope"))
    r = client.post("/api/products/2/runtime/stop")
    assert r.status_code == 500
    assert "nope" in r.json()["detail"]


def test_product_runtime_bad_action_400(client, monkeypatch):
    monkeypatch.setattr(webui_main, "_runtime_db", lambda: _product_db())
    assert client.post("/api/products/2/runtime/launch").status_code == 400


def test_product_runtime_without_container_409(client, monkeypatch):
    db = FakeDB([("FROM products WHERE id", [("ghost", "", None, "", "")])])
    monkeypatch.setattr(webui_main, "_runtime_db", lambda: db)
    r = client.post("/api/products/3/runtime/start")
    assert r.status_code == 409
    assert "нет задеплоенного контейнера" in r.json()["detail"]


def test_products_runtimes_endpoint(client, monkeypatch):
    db = FakeDB([
        ("FROM products ORDER BY id", [(2, *PRODUCT_ROW)]),
        ("FROM task_registry", [("task-100", "Собрать flux2")]),
    ])
    monkeypatch.setattr(webui_main, "_runtime_db", lambda: db)
    monkeypatch.setattr(webui_main._pd(), "container_status",
                        lambda name, run=None: "exited")
    rows = client.get("/api/products/runtimes").json()
    assert rows[0]["product_id"] == 2
    assert rows[0]["status"] == "exited"
    assert rows[0]["task_title"] == "Собрать flux2"
    assert rows[0]["url"] == "http://h:3080/flux2-image-studio/"


def test_stop_all_except_products_endpoint(client, monkeypatch):
    monkeypatch.setattr(webui_main, "_runtime_db", lambda: FakeDB())
    monkeypatch.setattr(webui_main._pd(), "stop_non_product_deployments",
                        lambda conn, run=None: ["deploy-task-5"])
    r = client.post("/api/deployments/stop-all-except-products")
    assert r.status_code == 200
    assert r.json()["stopped"] == ["deploy-task-5"]


# --------------------------------------- GET /api/deployments joins task title

def test_deployments_join_title_and_product_flag(monkeypatch):
    import asyncio

    async def fake_fetch(status_filter="running"):
        return [{"task_id": "task-100", "container_id": "deploy-task-100",
                 "status": "running"},
                {"task_id": "task-200", "container_id": "deploy-task-200",
                 "status": "running"}]

    db = FakeDB([
        ("FROM task_registry", [("task-100", "Собрать flux2")]),
        ("SELECT COALESCE(deploy_container", [("deploy-task-100",)]),
    ])
    monkeypatch.setattr(webui_main, "fetch_deployments_from_it_lead", fake_fetch)
    monkeypatch.setattr(webui_main, "_backfill_product_runtimes", lambda: [])
    monkeypatch.setattr(webui_main, "_runtime_db", lambda: db)

    out = asyncio.run(webui_main.get_deployments(status_filter="all"))
    by_id = {d["task_id"]: d for d in out}
    assert by_id["task-100"]["task_title"] == "Собрать flux2"
    assert by_id["task-100"]["is_product"] is True
    assert by_id["task-200"]["task_title"] == ""
    assert by_id["task-200"]["is_product"] is False
