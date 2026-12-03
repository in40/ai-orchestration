"""Gap #39 follow-up: alias promotion must persist the stable URL.

_promote_product_alias switched nginx (apply_alias) and registered the
container/port, but never wrote products.deploy_url - so the «Продукты» tab
showed «Стабильный URL» = N/A for freshly deployed products (vless-
subscription-ui) even though the alias worked. These tests run the REAL
pd.remember_deployment over a fake conn (mocks as in test_product_runtime.py)
and assert deploy_url/deploy_alias land in the SAME UPDATE/commit as the
container/port registration; when nginx fails (apply_alias -> None) the
columns stay untouched.

Run: python -m pytest it-lead-mcp-server/tests/test_promote_alias_url.py -q
"""
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # it-lead-mcp-server/
sys.path.insert(0, ROOT)

from it_lead_mcp_server.utils import product_deploy as pd  # noqa: E402
from it_lead_mcp_server.utils import products as prod_mod  # noqa: E402
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402


# ------------------------------------------------------------- fake DB plumbing
# Same shape as tests/test_product_runtime.py: every statement is logged as
# (normalized sql, params); UPDATE products rows are additionally recorded.

class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []

    def execute(self, sql, params=None):
        s = " ".join(str(sql).split())
        self.conn.log.append((s, params))
        if s.startswith("UPDATE products"):
            self.conn.data.setdefault("updates", []).append((s, params))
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
        self.commits = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1


def _mgr(conn):
    m = T.__new__(T)
    m.task_storage = types.SimpleNamespace(connection=conn,
                                           get_task=lambda tid: {})
    m._activity = []
    m._log_activity = lambda tid, ev, agent=None, detail=None: m._activity.append((ev, detail))
    return m


def _patch_env(monkeypatch, apply_alias_impl):
    """Product 'bp-diary' (id=7) exists; no previous deployment; nginx result
    comes from apply_alias_impl; backup mirror push stubbed out."""
    monkeypatch.setattr(prod_mod, "urls", lambda conn, pid: {"name": "bp-diary"})
    monkeypatch.setattr(prod_mod, "sync_backup_mirror", lambda conn, pid: None)
    monkeypatch.setattr(pd, "previous_deployment", lambda conn, pid: None)
    monkeypatch.setattr(pd, "apply_alias", apply_alias_impl)


def _product_updates(conn):
    return [u for u in conn.data.get("updates", []) if "deploy_container" in u[0]]


# --------------------------------------------------------------------- tests

def test_promotion_fills_deploy_url_and_alias(monkeypatch):
    """Acceptance: a healthy product deploy writes deploy_url + deploy_alias
    in the same UPDATE (same commit) as the container/port registration."""
    conn = FakeConn()
    _patch_env(monkeypatch, lambda name, tid, port: f"http://h:3080/{name}/")
    m = _mgr(conn)

    url = m._promote_product_alias("task-1", {"host_port": 5001,
                                              "container_id": "deploy-task-1"},
                                   {"product_id": 7})
    assert url == "http://h:3080/bp-diary/"

    updates = _product_updates(conn)
    assert len(updates) == 1, "container/port/url must land in ONE UPDATE"
    sql, params = updates[0]
    assert "deploy_url=%s" in sql and "deploy_alias=%s" in sql
    assert params == ("deploy-task-1", 5001, "task-1", "bp-diary",
                      "http://h:3080/bp-diary/", 7)


def test_promotion_nginx_failure_leaves_columns_untouched(monkeypatch):
    """apply_alias -> None (nginx/env problem): no registration at all, the
    deploy_url/deploy_alias columns are not touched, task URL is kept."""
    conn = FakeConn()
    _patch_env(monkeypatch, lambda *a: None)
    m = _mgr(conn)

    assert m._promote_product_alias("task-1", {"host_port": 5001,
                                               "container_id": "deploy-task-1"},
                                    {"product_id": 7}) is None
    assert not [s for s, _ in conn.log if s.startswith("UPDATE products")]


def test_remember_deployment_without_url_keeps_old_columns_only(monkeypatch):
    """Back-compat: callers that do not know the stable URL still get exactly
    the old UPDATE (no deploy_url in the statement)."""
    conn = FakeConn()
    monkeypatch.setattr(prod_mod, "sync_backup_mirror", lambda conn, pid: None)
    pd.remember_deployment(conn, 7, "deploy-task-1", 5001, "task-1", "bp-diary")
    updates = _product_updates(conn)
    assert len(updates) == 1
    sql, params = updates[0]
    assert "deploy_url" not in sql
    assert params == ("deploy-task-1", 5001, "task-1", "bp-diary", 7)
