"""Rework tests: github is the source of truth for products (utils/products.py).

Covers the four required cases:
1) import_product with a mocked github -> mirror_url == github_url;
   without GITHUB_PAT -> origin == 'ssh_fallback' (explicit, not silent)
2) consistency check: mirror on .187 + github set -> warning; equal -> ok
3) migrate_products_to_github: product on .187 with a github repo -> switched;
   without github repo -> needs_github_repo (nothing touched)
4) env_status counts presence from a .env file in a temp dir (values never leak)

github / ssh / psycopg are fully mocked (FakeConn + monkeypatched helpers).

Run: python -m pytest it-lead-mcp-server/tests/test_products_github.py -q
"""
import sys
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # it-lead-mcp-server/
sys.path.insert(0, ROOT)

from it_lead_mcp_server.utils import products  # noqa: E402

SSH_M = "ssh://ops@192.168.1.187/srv"


# ------------------------------------------------------------- fake DB plumbing

class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []

    def execute(self, sql, params=None):
        s = " ".join(str(sql).split())
        self.conn.log.append((s, params))
        d = self.conn.data
        if s.startswith(("CREATE", "ALTER")):
            self._rows = []
        elif s.startswith("SELECT 1 FROM products"):
            self._rows = d.get("name_exists", [])
        elif s.startswith("INSERT INTO products"):
            self._rows = [(d.get("new_id", 7),)]
        elif s.startswith("UPDATE products"):
            self._rows = []
        elif s.startswith("SELECT name, github_url, mirror_url"):
            self._rows = d.get("sync_row", [])
        elif s.startswith("SELECT name, mirror_url, work_url, github_url"):
            self._rows = d.get("cons", [])
        elif s.startswith("SELECT id, name, mirror_url FROM products"):
            self._rows = d.get("rows", [])
        elif s.startswith("SELECT name, required_env"):
            self._rows = d.get("env", [])
        elif s.startswith("SELECT id, name, description, mirror_url"):
            self._rows = d.get("list", [])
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


class Proc:
    returncode = 0
    stdout = ""
    stderr = ""


def _ok_run(args, timeout=180, cwd=None):
    return Proc()


@pytest.fixture(autouse=True)
def _ssh_env(monkeypatch):
    monkeypatch.setattr(products, "SSH_TARGET", "ops@192.168.1.187")
    monkeypatch.setattr(products, "PROJECTS_DIR", "/srv")
    monkeypatch.setattr(products, "_run", _ok_run)
    monkeypatch.setattr(products, "_ssh_git", lambda args, timeout=180: Proc())


# ------------------------------------------------------------- 1) import_product

def test_import_product_github_primary(monkeypatch):
    """With a PAT: github repo is created/linked and mirror=work=github."""
    conn = FakeConn({"sync_row": [
        ("acme", "https://github.com/in40/acme", "https://github.com/in40/acme")]})
    monkeypatch.setattr(products, "get_pat", lambda: "tok123")
    monkeypatch.setattr(products, "_github_create_repo",
                        lambda pat, repo, private, desc: (201, {"html_url": "x"}))
    monkeypatch.setattr(products, "_mirror_has_commits", lambda u: True)
    res = products.import_product(conn, "acme", "desc")
    assert res["success"] is True
    assert res["mirror_url"] == res["github_url"] == "https://github.com/in40/acme"
    assert res["work_url"] == res["github_url"]
    assert res["origin"] == "github"
    assert res["consistency"] == []          # nothing diverges
    assert not res["warning"]
    # backup mirror synced: mirror_synced event landed in the product activity
    assert any(s.startswith("UPDATE products SET activity") for s, _ in conn.log)


def test_import_product_ssh_fallback_without_pat(monkeypatch):
    """No PAT: .187 as primary is allowed but EXPLICIT (origin=ssh_fallback)."""
    conn = FakeConn()
    monkeypatch.setattr(products, "get_pat", lambda: None)
    monkeypatch.setattr(products, "_mirror_has_commits", lambda u: False)
    res = products.import_product(conn, "old-prod")
    assert res["success"] is True
    assert res["origin"] == "ssh_fallback"
    assert res["warning"]                     # not silent
    assert res["github_url"] is None
    assert res["mirror_url"] == f"{SSH_M}/old-prod.git"


# ------------------------------------------------------------- 2) consistency

def test_consistency_diverged(monkeypatch):
    conn = FakeConn({"cons": [("p1", f"{SSH_M}/p1.git",
                               "https://github.com/in40/p1",
                               "https://github.com/in40/p1")]})
    res = products.check_consistency(conn, 1)
    assert res["success"] and res["ok"] is False
    assert products.MIRROR_DIVERGES in res["warnings"]
    assert "расходится с github" in products.MIRROR_DIVERGES


def test_consistency_ok(monkeypatch):
    gh = "https://github.com/in40/p1"
    conn = FakeConn({"cons": [("p1", gh, gh, gh)]})
    res = products.check_consistency(conn, 1)
    assert res["success"] and res["ok"] is True and res["warnings"] == []


def test_list_products_carries_consistency(monkeypatch):
    gh = "https://github.com/in40/p1"
    row = (1, "p1", "", f"{SSH_M}/p1.git", gh, "private", "draft", 0.0,
           "", "", False, gh)
    conn = FakeConn({"list": [row]})
    out = products.list_products(conn)
    assert out[0]["consistency_warnings"] == [products.MIRROR_DIVERGES]


# ------------------------------------------------------------- 3) migration

def test_migrate_switches_and_needs_repo(monkeypatch):
    conn = FakeConn({"rows": [(1, "old", f"{SSH_M}/old.git"),
                              (3, "podkop", f"{SSH_M}/podkop.git"),
                              (8, "done", "https://github.com/in40/done")]})
    monkeypatch.setattr(products, "get_pat", lambda: "tok123")
    exists = {"old": True, "podkop": False}
    monkeypatch.setattr(products, "_github_repo_exists", lambda n: exists.get(n, False))
    monkeypatch.setattr(products, "_mirror_has_commits", lambda u: True)
    pushed = []
    monkeypatch.setattr(products, "_push_mirror",
                        lambda s, d: (pushed.append((s, d)), (True, ""))[1])
    rep = products.migrate_products_to_github(conn)
    by = {e["name"]: e["action"] for e in rep["report"]}
    assert by["old"] == "migrated_github_wins"        # github non-empty -> wins
    assert by["podkop"] == "needs_github_repo"        # nothing touched
    assert by["done"] == "already_github"
    assert pushed                                     # content was pushed
    ups = [p for s, p in conn.log if s.startswith("UPDATE products SET mirror_url")]
    assert ups == [("https://github.com/in40/old",
                    "https://github.com/in40/old",
                    "https://github.com/in40/old", 1)]


def test_migrate_seeds_empty_github(monkeypatch):
    conn = FakeConn({"rows": [(2, "fresh", f"{SSH_M}/fresh.git")]})
    monkeypatch.setattr(products, "get_pat", lambda: "tok123")
    monkeypatch.setattr(products, "_github_repo_exists", lambda n: True)
    monkeypatch.setattr(products, "_mirror_has_commits", lambda u: False)  # gh empty
    monkeypatch.setattr(products, "_push_mirror", lambda s, d: (True, ""))
    rep = products.migrate_products_to_github(conn)
    assert rep["report"][0]["action"] == "migrated_github_seeded"


# ------------------------------------------------------------- 4) env-status

def test_env_status_presence(tmp_path, monkeypatch):
    envf = tmp_path / ".env"
    envf.write_text("PRODUCT_ACME_ENV_TOKEN=abc\n"
                    "PRODUCT_ACME_ENV_URL=\n"
                    "# comment\nOTHER=1\n", encoding="utf-8")
    monkeypatch.setenv("PRODUCT_ENV_SOURCE", str(envf))
    conn = FakeConn({"env": [("acme", ["TOKEN", "URL", "SECRET"])]})
    res = products.env_status(conn, 5)
    assert res["success"] is True
    assert res["total"] == 3          # TOKEN + URL from .env, SECRET from required_env
    assert res["set"] == 1            # only TOKEN has a value; URL is empty
    assert res["missing"] == ["PRODUCT_ACME_ENV_SECRET", "PRODUCT_ACME_ENV_URL"]
    # values NEVER leave the server
    assert "abc" not in str(res)


def test_env_status_required_env_json_string(tmp_path, monkeypatch):
    envf = tmp_path / ".env"
    envf.write_text("PRODUCT_ACME_ENV_TOKEN=x\n", encoding="utf-8")
    monkeypatch.setenv("PRODUCT_ENV_SOURCE", str(envf))
    conn = FakeConn({"env": [("acme", '["TOKEN", "EXTRA"]')]})
    res = products.env_status(conn, 9)
    assert res["total"] == 2 and res["set"] == 1
    assert res["missing"] == ["PRODUCT_ACME_ENV_EXTRA"]
