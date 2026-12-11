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
from it_lead_mcp_server.utils import products  # noqa: E402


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
        elif s.startswith("SELECT name, deploy_container"):
            self._rows = d.get("row5", [])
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


def fake_docker(states=None, ports=None, ps_lines=None, fail=False, bindings=None,
                exposed=None, images=None):
    """Stand in for subprocess.run on docker CLI calls. Returns (calls, run).

    `ports` answers the single-host-port inspect (container_host_port);
    `bindings` answers the full PortBindings dump (container_port_bindings)
    with strings like '8080/tcp=5005'; `exposed` answers ExposedPorts,
    `images` answers Config.Image; `ps_lines` is `docker ps --format`."""
    states = states or {}
    ports = ports or {}
    bindings = bindings or {}
    exposed = exposed or {}
    images = images or {}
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
            if "={{(index" in joined:
                out = str(bindings.get(cmd[-1], ""))
            else:
                out = str(ports.get(cmd[-1], ""))
        elif "Config.ExposedPorts" in joined:
            out = str(exposed.get(cmd[-1], ""))
        elif "Config.Image" in joined:
            out = str(images.get(cmd[-1], ""))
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
    # 'running' now requires a bound AND answering port, not just State.Status
    _listening(monkeypatch, [5005])
    _, run = fake_docker(states={"deploy-task-9": "running"},
                         bindings={"deploy-task-9": "8080/tcp=5005"})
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
    _listening(monkeypatch, [5005])
    calls, run = fake_docker(states={"deploy-task-9": "running"},
                             bindings={"deploy-task-9": "8080/tcp=5005"},
                             ps_lines=["deploy-task-9\t127.0.0.1:5005->8080/tcp"])
    monkeypatch.setattr(pd.subprocess, "run", run)

    res = pd.control_product_runtime(conn, 2, "start")
    assert res["success"] is True and res["status"] == "running"
    assert not res.get("rebound")
    docker_calls = [c for c in calls if c[:2] == ["docker", "start"]]
    assert docker_calls and docker_calls[0][2] == "deploy-task-9"

    res = pd.control_product_runtime(conn, 2, "stop")
    assert res["success"] is True
    assert any(c[:2] == ["docker", "stop"] for c in calls)


def test_control_product_runtime_errors_are_plain_text(monkeypatch):
    conn = FakeConn({"one_product": [("deploy-task-9", 5005, None)]})
    # Hermetic: the restart path first probes 127.0.0.1:5005 with a real
    # socket (port_free -> port_is_listening). On a host where :5005 is
    # taken the probe flips control_product_runtime into the rebind branch
    # and the docker error below never surfaces. Stub the probe like every
    # other test here does, so the assertion tests the docker-restart error
    # path independently of host port state.
    _listening(monkeypatch, [])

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


# ------------------------------------------- port pool / rebind (rework) ------

def _rebind_scenario(pool="5010-5015"):
    """flux2-image-studio: container runs, its saved port :5001 was taken by a
    FOREIGN process, so docker came up without PortBindings."""
    return FakeConn({
        "row5": [("flux2-image-studio", "deploy-task-9", 5001,
                  "task-9", "http://h:3080/flux2-image-studio/")],
        # same products row, as read by get_product_runtime (control endpoint)
        "one_product": [("deploy-task-9", 5001,
                         "http://h:3080/flux2-image-studio/")],
    }), pool


def test_port_free_checks_socket_and_docker(monkeypatch):
    """port_free = nothing listens on 127.0.0.1:port AND no docker container
    publishes it. Either alone is enough to call the port busy."""
    _, run = fake_docker(ps_lines=["other\t127.0.0.1:5050->8080/tcp"])
    monkeypatch.setattr(pd.subprocess, "run", run)
    _listening(monkeypatch, [])
    assert pd.port_free(5040) is True            # nothing there at all
    assert pd.port_free(5050) is False           # a container publishes it
    _listening(monkeypatch, [5040])
    assert pd.port_free(5040) is False           # a foreign process listens
    assert pd.port_free(5050, ignore=["other"]) is True   # our own port is ours


def test_rebind_moves_container_to_next_free_port(monkeypatch):
    """Acceptance (1): saved port occupied -> nearest free port of PORT_POOL,
    container recreated, products.deploy_port updated, port_rebound logged."""
    monkeypatch.setenv("PORT_POOL", "5010-5015")
    conn, _pool = _rebind_scenario()
    _listening(monkeypatch, [5001])          # the foreign process on :5001
    calls, run = fake_docker(
        states={"deploy-task-9": "running"},
        images={"deploy-task-9": "deploy-task-9:latest"},
        bindings={},                          # PortBindings empty: the incident
        exposed={"deploy-task-9": "8080/tcp"})
    monkeypatch.setattr(pd.subprocess, "run", run)
    monkeypatch.setattr(pd, "product_env_file", lambda name, dest_dir=None: "/env/f.env")
    urls = []
    monkeypatch.setattr(pd, "apply_alias",
                        lambda name, task_id, port: urls.append((name, task_id, port))
                        or f"http://h:3080/{pd.alias_for(name)}/")
    events = []
    monkeypatch.setattr(products, "sync_backup_mirror", lambda *a, **k: None)

    res = pd.rebind_product_port(conn, 2, log_activity=lambda *a, **k: events.append((a, k)))

    assert res["success"] is True and res["port"] == 5010 and res["rebound"] is True
    runs = [c for c in calls if c[:2] == ["docker", "run"]]
    assert any(c[:2] == ["docker", "rm"] for c in calls)
    assert runs and runs[0][0] == "docker"
    assert "127.0.0.1:5010:8080" in runs[0]
    assert "--env-file" in runs[0] and "/env/f.env" in runs[0]
    assert "deploy-task-9:latest" in runs[0]
    assert urls == [("flux2-image-studio", "task-9", 5010)]
    upd = conn.data["updates"][-1]
    assert 5010 in upd and upd[-1] == 2          # deploy_port updated for product 2
    assert events and events[0][0][1] == "port_rebound"
    assert "5001" in events[0][1]["detail"] and "5010" in events[0][1]["detail"]


def test_rebind_keeps_port_when_it_is_free(monkeypatch):
    """No conflict, no move: rebind without force is a no-op on a free port."""
    monkeypatch.setenv("PORT_POOL", "5010-5015")
    conn, _ = _rebind_scenario()
    _listening(monkeypatch, [])
    calls, run = fake_docker(states={"deploy-task-9": "running"},
                             images={"deploy-task-9": "img"})
    monkeypatch.setattr(pd.subprocess, "run", run)
    res = pd.rebind_product_port(conn, 2)
    assert res["success"] is True and res["rebound"] is False and res["port"] == 5001
    assert not [c for c in calls if c[:2] == ["docker", "run"]]


def test_rebind_whole_pool_busy_is_a_plain_text_error(monkeypatch):
    """Acceptance (3): every port of PORT_POOL occupied -> clear error, the
    container is left alone (no rm/run, no alias rewrite)."""
    monkeypatch.setenv("PORT_POOL", "5010-5011")
    conn, _ = _rebind_scenario()
    _listening(monkeypatch, [5001, 5010, 5011])
    calls, run = fake_docker(states={"deploy-task-9": "running"},
                             images={"deploy-task-9": "img"})
    monkeypatch.setattr(pd.subprocess, "run", run)
    res = pd.rebind_product_port(conn, 2)
    assert res["success"] is False
    assert "5010-5011" in res["error"] and "PORT_POOL" in res["error"]
    assert not [c for c in calls if c[:2] in (["docker", "run"], ["docker", "rm"])]
    assert "updates" not in conn.data


def test_control_runtime_rebinds_on_start_when_port_taken(monkeypatch):
    """«Перезапустить продукт» with :5001 taken must rebind, not restart into a
    container without PortBindings."""
    monkeypatch.setenv("PORT_POOL", "5010-5015")
    conn, _ = _rebind_scenario()
    _listening(monkeypatch, [5001])
    calls, run = fake_docker(states={"deploy-task-9": "running"},
                             images={"deploy-task-9": "img:1"},
                             exposed={"deploy-task-9": "8080/tcp"})
    monkeypatch.setattr(pd.subprocess, "run", run)
    monkeypatch.setattr(pd, "product_env_file", lambda name, dest_dir=None: None)
    monkeypatch.setattr(pd, "apply_alias", lambda *a: "http://h:3080/flux2-image-studio/")
    monkeypatch.setattr(products, "sync_backup_mirror", lambda *a, **k: None)
    events = []
    res = pd.control_product_runtime(conn, 2, "restart",
                                     log_activity=lambda *a, **k: events.append(a))
    assert res["success"] is True and res["rebound"] is True and res["port"] == 5010
    assert not [c for c in calls if c[:2] == ["docker", "restart"]]
    assert [c for c in calls if c[:2] == ["docker", "run"]]
    assert events and events[0][1] == "port_rebound"


def test_control_runtime_force_new_port(monkeypatch):
    """«Переехать на свободный порт»: force_new_port moves even a live product."""
    monkeypatch.setenv("PORT_POOL", "5010-5015")
    conn, _ = _rebind_scenario()
    _listening(monkeypatch, [5001])
    calls, run = fake_docker(states={"deploy-task-9": "running"},
                             images={"deploy-task-9": "img:1"},
                             exposed={"deploy-task-9": "8080/tcp"},
                             ps_lines=["deploy-task-9\t127.0.0.1:5001->8080/tcp"])
    monkeypatch.setattr(pd.subprocess, "run", run)
    monkeypatch.setattr(pd, "product_env_file", lambda name, dest_dir=None: None)
    monkeypatch.setattr(pd, "apply_alias", lambda *a: "http://h:3080/flux2-image-studio/")
    monkeypatch.setattr(products, "sync_backup_mirror", lambda *a, **k: None)
    res = pd.control_product_runtime(conn, 2, "start", force_new_port=True)
    assert res["success"] is True and res["port"] == 5010
    assert [c for c in calls if c[:2] == ["docker", "run"]]


def test_running_without_port_bindings_is_degraded(monkeypatch):
    """Acceptance (2): State.Status=running but PortBindings empty -> the UI
    must see 'degraded', never the false 'running'."""
    conn = FakeConn({"one_product": [("deploy-task-9", 5001,
                                      "http://h:3080/flux2-image-studio/")]})
    _listening(monkeypatch, [5001])   # a FOREIGN process answers on :5001
    _, run = fake_docker(states={"deploy-task-9": "running"}, bindings={})
    monkeypatch.setattr(pd.subprocess, "run", run)
    rt = pd.get_product_runtime(conn, 2)
    assert rt["status"] == "degraded"
    assert "не привязан" in rt["reason"]
    assert pd.runtime_status("deploy-task-9", 5001) == "degraded"


def test_running_with_unanswered_port_is_degraded(monkeypatch):
    """Bound port that does not answer is degraded too (not 'running')."""
    conn = FakeConn({"one_product": [("deploy-task-9", 5005, "http://h:3080/f/")]})
    _listening(monkeypatch, [])
    _, run = fake_docker(states={"deploy-task-9": "running"},
                         bindings={"deploy-task-9": "8080/tcp=5005"})
    monkeypatch.setattr(pd.subprocess, "run", run)
    rt = pd.get_product_runtime(conn, 2)
    assert rt["status"] == "degraded" and "не отвечает" in rt["reason"]


def test_list_product_runtimes_marks_degraded(monkeypatch):
    """The Deployments list carries the same honest status + tooltip reason."""
    conn = FakeConn({
        "products_full": [(2, "flux2-image-studio", "deploy-task-9", 5001,
                           "http://h:3080/flux2-image-studio/", "task-9")],
        "titles": [],
    })
    _listening(monkeypatch, [5001])
    _, run = fake_docker(states={"deploy-task-9": "running"}, bindings={})
    monkeypatch.setattr(pd.subprocess, "run", run)
    rows = pd.list_product_runtimes(conn)
    assert rows[0]["status"] == "degraded" and "reason" in rows[0]


def test_port_pool_parsing(monkeypatch):
    """PORT_POOL accepts 'lo-hi' and lists; default is 5010-5099."""
    monkeypatch.delenv("PORT_POOL", raising=False)
    assert pd.port_pool() == [(5010, 5099)]
    monkeypatch.setenv("PORT_POOL", "5010-5012,5020")
    assert pd.port_pool() == [(5010, 5012), (5020, 5020)]
    assert pd.pool_description() == "5010-5012,5020"
    monkeypatch.setenv("PORT_POOL", "junk")
    assert pd.port_pool() == [(5010, 5099)]


# ------------------------------------------------------- web-ui backend routes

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


def test_control_runtime_endpoint_forwards_force_new_port(webui_main, monkeypatch):
    """«Переехать на свободный порт» reaches the tool as force_new_port=true;
    a plain start does not carry the flag at all."""
    def impl(name, args):
        return {"success": True, "action": args.get("action"),
                "port": 5010, "rebound": bool(args.get("force_new_port"))}

    client, calls = _client(webui_main, monkeypatch, tool_impl=impl)

    r = client.post("/api/products/2/runtime/start", json={"force_new_port": True})
    assert r.status_code == 200 and r.json()["rebound"] is True
    assert ("control_product_runtime",
            {"id": 2, "action": "start", "force_new_port": True}) in calls

    r = client.post("/api/products/2/runtime/start")
    assert r.status_code == 200
    assert ("control_product_runtime", {"id": 2, "action": "start"}) in calls


def test_mcp_tool_forwards_force_new_port(monkeypatch):
    """The IT Lead MCP tool must not drop force_new_port on its way from the
    web-ui endpoint down to product_deploy.control_product_runtime."""
    from it_lead_mcp_server.handlers.human_interface_handlers import (
        HumanInterfaceHandlers)

    seen = {}

    def fake_control(conn, pid, action, force_new_port=False, log_activity=None):
        seen.update({"pid": pid, "action": action, "force": force_new_port})
        return {"success": True, "port": 5010, "rebound": force_new_port}

    monkeypatch.setattr(pd, "control_product_runtime", fake_control)
    stub = types.SimpleNamespace(
        task_storage=types.SimpleNamespace(connection=object()),
        task_assignment_manager=None)
    res = HumanInterfaceHandlers._execute_tool(
        stub, {"name": "control_product_runtime"},
        {"id": 2, "action": "start", "force_new_port": True})
    assert res["success"] is True
    assert seen == {"pid": 2, "action": "start", "force": True}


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
