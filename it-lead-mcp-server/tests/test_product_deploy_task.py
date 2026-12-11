"""«Задеплоить» button tests: POST /api/products/{id}/deploy.

A product without a container used to be raised only by a manual task with
deploy_after_implementation; now the button creates that task automatically.
Covers the four acceptance cases (mocks as in test_product_runtime.py):
1) deploy for a product with code -> task created with the right context;
2) repeat call while a deploy task is active -> same task_id, no duplicate;
3) running container -> 409;
4) empty repository -> 400.
Plus: the 'deploy pending' chip data and the web-ui route error mapping.

Run: python -m pytest it-lead-mcp-server/tests/test_product_deploy_task.py -q
"""
import os
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # it-lead-mcp-server/
sys.path.insert(0, ROOT)

from it_lead_mcp_server.utils import product_deploy as pd  # noqa: E402
from it_lead_mcp_server.utils import products as prod_mod  # noqa: E402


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
        elif s.startswith("SELECT name, mirror_url, deploy_container"):
            self._rows = d.get("product", [])
        elif s.startswith("SELECT task_id, metadata FROM task_registry"):
            self._rows = d.get("tasks", [])
        elif s.startswith("SELECT id, name, deploy_container") and "deploy_url" in s:
            self._rows = d.get("products_full", [])
        elif s.startswith("SELECT task_id, title"):
            self._rows = d.get("titles", [])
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


def _assign_wrapped_meta(product_id):
    """metadata exactly as the assign path stores it (double original_arguments
    wrapper, product_id as the web-ui sends it - a string)."""
    base = {"task_id": "task-x", "task_description": "…",
            "metadata": {"product_id": str(product_id),
                         "deploy_after_implementation": True}}
    return {"tool_call": "assign_task",
            "original_arguments": {"tool_call": "assign_task",
                                   "original_arguments": base}}


# ------------------------------------------------------------------- util: deploy

def test_deploy_creates_task_with_right_context(monkeypatch):
    """(1) product with code -> a deploy task with the dictated title, the
    deploy ТЗ and context product_id/deploy_after_implementation/spec_first/
    visual_assets."""
    conn = FakeConn({"product": [("bp-diary", "ssh://h/srv/bp-diary.git", None)],
                     "tasks": []})
    monkeypatch.setattr(prod_mod, "_mirror_has_commits", lambda url: True)
    created = []

    def create_task(task_id, title, description, context):
        created.append((task_id, title, description, context))

    out = pd.deploy_product(conn, 7, create_task=create_task)
    assert out["status"] == "queued"
    assert out["task_id"].startswith("task-")
    assert "existing" not in out
    assert len(created) == 1
    task_id, title, description, context = created[0]
    assert title == "Деплой продукта bp-diary: Dockerfile, контейнер, стабильный URL"
    assert context == {"product_id": 7, "deploy_after_implementation": True,
                       "spec_first": False, "visual_assets": "forbid"}
    # the ТЗ template: Dockerfile if missing, healthcheck on GET /, stable
    # alias /<name>/; the port is NOT dictated (the deploy stage hands it out)
    assert "Dockerfile" in description
    assert "GET /" in description
    assert "/bp-diary/" in description
    assert "порт НЕ указывать" in description


def test_deploy_reuses_active_task_no_duplicate(monkeypatch):
    """(2) an unfinished deploy task for the product -> its task_id comes back,
    create_task is never called (idempotent, no duplicates)."""
    conn = FakeConn({
        "product": [("bp-diary", "ssh://h/srv/bp-diary.git", None)],
        "tasks": [("task-77", _assign_wrapped_meta(7)),
                  ("task-78", {"metadata": {"product_id": "9",
                                            "deploy_after_implementation": True}})],
    })
    monkeypatch.setattr(prod_mod, "_mirror_has_commits", lambda url: True)
    called = []
    out = pd.deploy_product(conn, 7, create_task=lambda *a: called.append(a))
    assert out == {"task_id": "task-77", "status": "queued", "existing": True}
    assert called == []


def test_deploy_running_container_409(monkeypatch):
    """(3) deploy_container exists and runs -> 409, start/restart is the way."""
    conn = FakeConn({"product": [("bp-diary", "ssh://h/srv/bp-diary.git",
                                  "deploy-task-1")],
                     "tasks": []})
    monkeypatch.setattr(prod_mod, "_mirror_has_commits", lambda url: True)
    monkeypatch.setattr(pd, "container_state", lambda c: "running")
    out = pd.deploy_product(conn, 7, create_task=lambda *a: pytest.fail("must not create"))
    assert out["success"] is False and out["code"] == 409
    assert out["error"] == "продукт уже задеплоен, используйте start/restart"


def test_deploy_empty_repo_400(monkeypatch):
    """(4) mirror without commits -> 400 'в репозитории нет кода'."""
    conn = FakeConn({"product": [("bp-diary", "ssh://h/srv/bp-diary.git", None)],
                     "tasks": []})
    monkeypatch.setattr(prod_mod, "_mirror_has_commits", lambda url: False)
    out = pd.deploy_product(conn, 7, create_task=lambda *a: pytest.fail("must not create"))
    assert out["success"] is False and out["code"] == 400
    assert out["error"] == "в репозитории нет кода"


def test_deploy_missing_mirror_url_is_400():
    """no mirror_url at all -> same 400, git is never called."""
    conn = FakeConn({"product": [("bp-diary", None, None)], "tasks": []})
    out = pd.deploy_product(conn, 7, create_task=lambda *a: pytest.fail("must not create"))
    assert out["success"] is False and out["code"] == 400


def test_deploy_exited_container_is_not_409(monkeypatch):
    """an exited container is NOT 'already deployed' - a redeploy task is fine."""
    conn = FakeConn({"product": [("bp-diary", "ssh://h/srv/bp-diary.git",
                                  "deploy-task-1")],
                     "tasks": []})
    monkeypatch.setattr(prod_mod, "_mirror_has_commits", lambda url: True)
    monkeypatch.setattr(pd, "container_state", lambda c: "exited")
    created = []
    out = pd.deploy_product(conn, 7, create_task=lambda *a: created.append(a))
    assert out["status"] == "queued" and len(created) == 1


def test_deploy_task_metadata_json_string(monkeypatch):
    """sqlite stores metadata as a JSON string - the reuse check parses it."""
    import json
    conn = FakeConn({
        "product": [("bp-diary", "ssh://h/srv/bp-diary.git", None)],
        "tasks": [("task-55", json.dumps(_assign_wrapped_meta(7)))],
    })
    monkeypatch.setattr(prod_mod, "_mirror_has_commits", lambda url: True)
    out = pd.deploy_product(conn, 7, create_task=lambda *a: pytest.fail("must not create"))
    assert out["task_id"] == "task-55" and out.get("existing") is True


# ------------------------------------------------------------- deploy pending chip

def test_deploy_pending_map_and_runtimes_chip(monkeypatch):
    """list_product_runtimes marks a product with an unfinished deploy task
    with deploy_pending (the 'задача деплоя идёт' state must not look broken)."""
    conn = FakeConn({
        "products_full": [(7, "bp-diary", None, None, None, None),
                          (8, "other", None, None, None, None)],
        "tasks": [("task-77", _assign_wrapped_meta(7))],
        "titles": [],
    })
    monkeypatch.setattr(pd, "container_state", lambda c: "")
    assert pd.deploy_pending_map(conn) == {7: "task-77"}
    rows = pd.list_product_runtimes(conn)
    assert rows[0]["deploy_pending"] is True
    assert "deploy_pending" not in rows[1]


# ------------------------------------------------------- web-ui backend route

@pytest.fixture(scope="module")
def webui_main():
    """Import the FastAPI app with the env it needs (settings + static mounts)."""
    # The QA smoke venv has pytest (+requests) only; these route tests
    # genuinely need FastAPI's TestClient, so skip (not error) without it.
    pytest.importorskip("fastapi", reason="web-ui route tests need FastAPI")
    os.environ.setdefault("LLM_MODEL", "test/model")
    os.environ.setdefault("SHOTS_DIR", tempfile.mkdtemp(prefix="shots-"))
    os.environ.setdefault("ARTIFACTS_DIR", tempfile.mkdtemp(prefix="arts-"))
    sys.path.insert(0, os.path.join(ROOT, "web-ui", "backend"))
    import main as m
    return m


def _client(webui_main, monkeypatch, tool_impl=None):
    from fastapi.testclient import TestClient
    calls = []

    async def fake_tool(name, arguments):
        calls.append((name, dict(arguments or {})))
        if tool_impl:
            return tool_impl(name, arguments)
        return {}

    monkeypatch.setattr(webui_main, "_it_lead_tool", fake_tool)
    return TestClient(webui_main.app), calls


def test_deploy_route_success(webui_main, monkeypatch):
    def impl(name, args):
        if name == "deploy_product":
            assert args == {"id": 7}
            return {"task_id": "task-123", "status": "queued"}
        return {}

    client, calls = _client(webui_main, monkeypatch, tool_impl=impl)
    r = client.post("/api/products/7/deploy")
    assert r.status_code == 200
    assert r.json() == {"task_id": "task-123", "status": "queued"}
    assert ("deploy_product", {"id": 7}) in calls


def test_deploy_route_idempotent_reuse(webui_main, monkeypatch):
    def impl(name, args):
        return {"task_id": "task-77", "status": "queued", "existing": True}

    client, _ = _client(webui_main, monkeypatch, tool_impl=impl)
    r = client.post("/api/products/7/deploy")
    assert r.status_code == 200
    assert r.json()["task_id"] == "task-77"


def test_deploy_route_409_and_400_surface_text(webui_main, monkeypatch):
    def impl(name, args):
        if name == "deploy_product":
            return {"success": False, "code": 409,
                    "error": "продукт уже задеплоен, используйте start/restart"}
        return {}

    client, _ = _client(webui_main, monkeypatch, tool_impl=impl)
    r = client.post("/api/products/7/deploy")
    assert r.status_code == 409
    assert "уже задеплоен" in r.json()["detail"]

    def impl400(name, args):
        return {"success": False, "code": 400, "error": "в репозитории нет кода"}

    client, _ = _client(webui_main, monkeypatch, tool_impl=impl400)
    r = client.post("/api/products/7/deploy")
    assert r.status_code == 400
    assert r.json()["detail"] == "в репозитории нет кода"


def test_deploy_route_without_task_id_is_502(webui_main, monkeypatch):
    client, _ = _client(webui_main, monkeypatch)  # tool returns {}
    r = client.post("/api/products/7/deploy")
    assert r.status_code == 502
