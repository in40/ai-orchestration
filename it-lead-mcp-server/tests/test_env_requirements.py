"""Env-requirements detector/resolver/bell tests - no DB, no docker, no network.

Covers the four acceptance points of the task:
1) detector: a fictive product tree with
   os.environ.get('FLUX2_BASE_URL', 'http://fedora:8081') -> a requirement
   with its code default and file:line; PATH/HOME are ignored
2) resolver: LLM_* resolves from the platform .env (tmp); an unknown SECRET
   stays unresolved and says honestly where to get it
3) applying: 'применить' writes PRODUCT_X_ENV_Y lines into a tmp .env exactly
   once (idempotent) and leaves a .env.bak-<ts> backup
4) no env_proposal is created when the variables are already declared

Run: python -m pytest it-lead-mcp-server/tests/test_env_requirements.py -q
"""
import json
import os
import sys
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # it-lead-mcp-server/
sys.path.insert(0, ROOT)

from it_lead_mcp_server.utils import env_requirements as er  # noqa: E402
from it_lead_mcp_server.utils import product_deploy as pd  # noqa: E402
from it_lead_mcp_server.utils import task_assignment as ta  # noqa: E402
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402


# ------------------------------------------------------------------- detector

PRODUCT_MAIN = '''
import os
from flask import Flask

BASE = os.environ.get('FLUX2_BASE_URL', 'http://fedora:8081')
MODEL = os.getenv("FLUX2_MODEL", "flux-dev")
KEY = os.environ["FLUX2_API_KEY"]
TIMEOUT = int(os.environ.get("REQUEST_TIMEOUT", "30"))
SHOTS = os.environ.get("SHOTS_DIR", "/var/www/shots")
_ = os.environ.get("PATH")
_ = os.environ.get("HOME")
_ = os.environ.get("PORT", "5000")
'''


def _tree(tmp_path):
    d = tmp_path / "product"
    (d / "static").mkdir(parents=True)
    (d / "main.py").write_text(PRODUCT_MAIN, encoding="utf-8")
    (d / "static" / "app.js").write_text(
        "const api = process.env.API_BASE_URL || 'http://localhost:3000';\n"
        "const token = process.env['SESSION_TOKEN'];\n", encoding="utf-8")
    (d / "run.sh").write_text(
        "#!/bin/sh\nexport LOG_DIR=${LOG_DIR:-/var/log/app}\n"
        "python3 main.py --port $PORT\n", encoding="utf-8")
    (d / "node_modules").mkdir()
    (d / "node_modules" / "noise.py").write_text(
        "import os\nX = os.environ.get('NOISE_VAR')\n", encoding="utf-8")
    return d


def test_detector_extracts_name_default_and_location(tmp_path):
    reqs = {r["name"]: r for r in er.scan_env_requirements(_tree(tmp_path))}
    assert "FLUX2_BASE_URL" in reqs
    r = reqs["FLUX2_BASE_URL"]
    assert r["default"] == "http://fedora:8081"
    assert r["file"] == "main.py"
    assert r["line"] == 5
    assert r["location"] == "main.py:5"
    # os.getenv with a default, os.environ[...] without one, non-str default
    assert reqs["FLUX2_MODEL"]["default"] == "flux-dev"
    assert reqs["FLUX2_API_KEY"]["default"] is None
    assert reqs["REQUEST_TIMEOUT"]["default"] == "30"
    assert reqs["SHOTS_DIR"]["default"] == "/var/www/shots"


def test_detector_ignores_standard_container_vars(tmp_path):
    names = {r["name"] for r in er.scan_env_requirements(_tree(tmp_path))}
    assert not ({"PATH", "HOME", "PORT"} & names)


def test_detector_reads_js_and_sh_too(tmp_path):
    reqs = {r["name"]: r for r in er.scan_env_requirements(_tree(tmp_path))}
    assert reqs["API_BASE_URL"]["lang"] == "js"
    assert reqs["API_BASE_URL"]["default"] == "http://localhost:3000"
    assert reqs["SESSION_TOKEN"]["lang"] == "js"
    assert reqs["LOG_DIR"]["lang"] == "sh"
    assert reqs["LOG_DIR"]["default"] == "/var/log/app"
    # vendor dirs are never product code
    assert "NOISE_VAR" not in reqs


def test_detector_on_missing_or_single_file(tmp_path):
    assert er.scan_env_requirements(tmp_path / "nowhere") == []
    one = tmp_path / "only.py"
    one.write_text("import os\nA = os.environ.get('ONLY_VAR', 'x')\n", encoding="utf-8")
    reqs = er.scan_env_requirements(str(one))
    assert [r["name"] for r in reqs] == ["ONLY_VAR"]


# ------------------------------------------------------------------- resolver

def _platform(tmp_path):
    p = tmp_path / "platform.env"
    p.write_text(
        "LLM_PROVIDER_URL=http://10.0.0.5:8081\n"
        "LLM_MODEL=qwen3.8-next\n"
        "DEPLOYMENT_HOST=10.0.0.5\n"
        "DATA_DIR=/srv/mcp-data\n", encoding="utf-8")
    return p


def test_resolver_llm_from_platform_env(tmp_path):
    reqs = er.scan_env_requirements(_tree(tmp_path))
    platform = pd.parse_env_file(str(_platform(tmp_path)))
    res = {r["name"]: r for r in er.resolve_requirements(reqs, platform=platform)}
    # 'http://localhost:8081' is a stub on an external host -> provider address
    flux = res["FLUX2_BASE_URL"]
    assert flux["resolved"] and flux["value"] == "http://10.0.0.5:8081"
    assert "платформа" in flux["source"]
    # exact name match in the platform .env
    model = res["FLUX2_MODEL"]
    assert model["resolved"] and model["source"]
    # *_DIR -> platform path
    assert res["SHOTS_DIR"]["resolved"]
    # every resolution carries a justification
    for r in res.values():
        if r["resolved"]:
            assert r["source"]


def test_resolver_keeps_a_matching_code_default(tmp_path):
    platform = {"DEPLOYMENT_HOST": "fedora", "LLM_PROVIDER_URL": "http://fedora:8081"}
    req = {"name": "FLUX2_BASE_URL", "default": "http://fedora:8081",
           "file": "main.py", "line": 5, "location": "main.py:5"}
    got = er.resolve_requirements([req], platform=platform)[0]
    assert got["resolved"] and got["value"] == "http://fedora:8081"
    assert got["source"].startswith("код продукта")


def test_resolver_unknown_secret_is_unresolved_with_hint(tmp_path):
    reqs = er.scan_env_requirements(_tree(tmp_path))
    platform = pd.parse_env_file(str(_platform(tmp_path)))
    res = {r["name"]: r for r in er.resolve_requirements(reqs, platform=platform)}
    key = res["FLUX2_API_KEY"]
    assert key["secret"] and not key["resolved"] and key["value"] is None
    assert key["manual"]
    line = er.manual_line(key)
    assert "нужно значение FLUX2_API_KEY" in line and "впишите в .env вручную" in line
    assert "main.py:7" in line  # the hint says where the value is described


def test_resolver_secret_from_platform_never_shows_the_value(tmp_path):
    platform = {"LLM_PROVIDER_API_KEY": "super-secret-value"}
    req = {"name": "LLM_API_KEY", "default": None, "file": "main.py", "line": 3,
           "location": "main.py:3"}
    got = er.resolve_requirements([req], platform=platform)[0]
    assert got["resolved"] and got["redact"] and got["value"] is None
    assert got["from_platform"] == "LLM_PROVIDER_API_KEY"
    assert "super-secret-value" not in json.dumps(got)


def test_resolver_hints_from_last_task_and_readme(tmp_path):
    req = {"name": "REPORTS_URL", "default": None, "file": "main.py", "line": 9,
           "location": "main.py:9"}
    hints = er.hints_from_metadata(
        {"deploy_env": {"REPORTS_URL": "http://10.0.0.5:3080/reports/"},
         "sample_passport": {"files": []}}, task_id="task-77")
    got = er.resolve_requirements([req], platform={}, hints=hints)[0]
    assert got["resolved"] and got["value"] == "http://10.0.0.5:3080/reports/"
    assert "task-77" in got["source"]
    readme = er.hints_from_text("Запуск: `export REPORTS_URL=http://h:8081`")
    assert readme["REPORTS_URL"] == "http://h:8081"


# --------------------------------------------------------------------- bell

def _resolutions(tmp_path):
    platform = pd.parse_env_file(str(_platform(tmp_path)))
    return er.resolve_requirements(er.scan_env_requirements(_tree(tmp_path)),
                                   platform=platform)


def test_proposal_lists_values_with_sources(tmp_path):
    note = er.build_env_proposal("flux2-studio", _resolutions(tmp_path),
                                 declared={}, task_id="task-1")
    assert note and note["type"] == "env_proposal" and note["requires_answer"]
    assert "FLUX2_BASE_URL=http://10.0.0.5:8081" in note["text"]
    assert "(источник:" in note["text"]
    assert any("нужно значение FLUX2_API_KEY" in l for l in note["lines"])
    assert note["options"][0] == "применить всё"
    assert note["values"]["FLUX2_BASE_URL"] == "http://10.0.0.5:8081"
    assert "FLUX2_API_KEY" not in note["values"]  # secrets are not carried here


def test_proposal_not_created_when_vars_already_declared(tmp_path):
    """Acceptance (4): nothing to ask when PRODUCT_<NAME>_ENV_* already covers
    every requirement - and no duplicate page for the same pending set."""
    res = _resolutions(tmp_path)
    declared = {r["name"]: "x" for r in res}
    assert er.build_env_proposal("flux2-studio", res, declared=declared) is None
    note = er.build_env_proposal("flux2-studio", res, declared={}, task_id="task-1")
    assert er.build_env_proposal("flux2-studio", res, declared={},
                                 existing=[note], task_id="task-1") is None
    # a different product with the same variables is a different question
    assert er.build_env_proposal("other", res, declared={})["product"] == "other"


def test_proposal_idempotent_end_to_end(tmp_path):
    """Acceptance (3): 'применить' writes the lines once, backup created."""
    env = tmp_path / ".env"
    env.write_text("LLM_MODEL=qwen3.8-next\n", encoding="utf-8")
    note = er.build_env_proposal("x", [
        {"name": "Y", "resolved": True, "value": "1", "source": "код продукта",
         "secret": False, "redact": False, "manual": False},
    ], declared={}, task_id="task-1")
    first = er.apply_env_answer("x", "применить всё", note, env_path=str(env))
    assert first["success"] and first["added"] == ["Y"]
    body = env.read_text(encoding="utf-8")
    assert body.count("PRODUCT_X_ENV_Y=1") == 1
    assert "LLM_MODEL=qwen3.8-next" in body  # existing lines untouched
    assert first["backup"] and os.path.isfile(first["backup"])
    second = er.apply_env_answer("x", "применить всё", note, env_path=str(env))
    assert second["added"] == [] and second["updated"] == []
    assert second["unchanged"] == ["Y"] and second["backup"] is None
    assert env.read_text(encoding="utf-8").count("PRODUCT_X_ENV_Y=1") == 1
    assert len(list(tmp_path.glob(".env.bak-*"))) == 1


def test_apply_replaces_value_from_an_override(tmp_path):
    env = tmp_path / ".env"
    env.write_text("PRODUCT_X_ENV_Y=1\n", encoding="utf-8")
    note = {"values": {"Y": "1"}}
    out = er.apply_env_answer("x", "применить, но Y=42", note, env_path=str(env))
    assert out["updated"] == ["Y"]
    assert env.read_text(encoding="utf-8").count("PRODUCT_X_ENV_Y=42") == 1


def test_apply_pulls_platform_secret_without_showing_it(tmp_path):
    env = tmp_path / ".env"
    env.write_text("LLM_PROVIDER_API_KEY=super-secret-value\n", encoding="utf-8")
    out = er.apply_env_proposal("x", {"LLM_API_KEY": {"from_platform": "LLM_PROVIDER_API_KEY"}},
                                env_path=str(env), platform={"LLM_PROVIDER_API_KEY": "super-secret-value"})
    assert out["success"] and out["added"] == ["LLM_API_KEY"]
    assert "PRODUCT_X_ENV_LLM_API_KEY=super-secret-value" in env.read_text(encoding="utf-8")


def test_reject_changes_nothing(tmp_path):
    env = tmp_path / ".env"
    env.write_text("LLM_MODEL=x\n", encoding="utf-8")
    out = er.apply_env_answer("x", "отклонить", {"values": {"Y": "1"}},
                              env_path=str(env))
    assert out["action"] == "reject" and env.read_text(encoding="utf-8") == "LLM_MODEL=x\n"
    assert not list(tmp_path.glob(".env.bak-*"))


@pytest.mark.parametrize("answer,action", [
    ("применить всё", "apply"), ("применить", "apply"), ("apply", "apply"),
    ("отклонить", "reject"), ("нет", "reject"), ("", "noop"),
    ("применить, но Y=42", "apply"),
])
def test_parse_env_answer(answer, action):
    d = er.parse_env_answer(answer, {"values": {"Y": "1"}})
    assert d["action"] == action
    if answer == "применить, но Y=42":
        assert d["values"]["Y"] == "42"


# ------------------------------------------------------- deploy-stage wiring

def _mgr():
    m = T.__new__(T)
    m.task_storage = types.SimpleNamespace(connection=object(),
                                           get_task=lambda tid: {"metadata": {}})
    m._activity = []
    m._log_activity = lambda tid, ev, agent=None, detail=None: m._activity.append((ev, detail))
    m._merge_metadata = lambda tid, patch: m._activity.append(("merge", patch))
    return m


def test_env_guard_pages_the_bell_without_blocking(tmp_path, monkeypatch):
    """Integration: the deploy stage scans the tree, pages the bell and still
    returns the env file it has - an unanswered proposal never stops a deploy."""
    tree = _tree(tmp_path)
    monkeypatch.setattr(ta.TaskAssignmentManager, "_product_name",
                        lambda self, pid: "flux2-studio")
    monkeypatch.setattr(ta.TaskAssignmentManager, "_product_id_of",
                        lambda self, tid, md: 7)
    monkeypatch.setattr(ta.TaskAssignmentManager, "_artifact_tree_dir",
                        lambda self, tid: str(tree))
    src = tmp_path / "host.env"
    src.write_text("LLM_PROVIDER_URL=http://10.0.0.5:8081\n", encoding="utf-8")
    monkeypatch.setenv("PRODUCT_ENV_SOURCE", str(src))
    m = _mgr()
    note = m._product_env_guard("task-1", {"product_id": 7})
    assert note and note["type"] == "env_proposal"
    assert any(e[0] == "env_proposal" for e in m._activity)
    assert ("merge", {"notifications": [note]}) in m._activity


def test_env_guard_silent_when_product_declares_everything(tmp_path, monkeypatch):
    tree = tmp_path / "p"
    tree.mkdir()
    (tree / "main.py").write_text(
        "import os\nA = os.environ.get('FLUX2_BASE_URL', 'http://h:8081')\n",
        encoding="utf-8")
    monkeypatch.setattr(ta.TaskAssignmentManager, "_product_name",
                        lambda self, pid: "flux2-studio")
    monkeypatch.setattr(ta.TaskAssignmentManager, "_product_id_of",
                        lambda self, tid, md: 7)
    monkeypatch.setattr(ta.TaskAssignmentManager, "_artifact_tree_dir",
                        lambda self, tid: str(tree))
    src = tmp_path / "host.env"
    src.write_text("PRODUCT_FLUX2_STUDIO_ENV_FLUX2_BASE_URL=http://h:8081\n",
                   encoding="utf-8")
    monkeypatch.setenv("PRODUCT_ENV_SOURCE", str(src))
    m = _mgr()
    assert m._product_env_guard("task-1", {"product_id": 7}) is None
    assert not [e for e in m._activity if e[0] == "env_proposal"]


def test_env_guard_never_raises(tmp_path, monkeypatch):
    """A broken tree must not stop a deploy: the guard is best effort."""
    monkeypatch.setattr(ta.TaskAssignmentManager, "_product_name",
                        lambda self, pid: "x")
    monkeypatch.setattr(ta.TaskAssignmentManager, "_product_id_of",
                        lambda self, tid, md: 7)
    monkeypatch.setattr(ta.TaskAssignmentManager, "_artifact_tree_dir",
                        lambda self, tid: str(tmp_path / "missing-tree"))
    m = _mgr()
    assert m._product_env_guard("task-1", {}) is None


# --------------------------------------------------- answering the bell page

def _bell(tmp_path, monkeypatch):
    """HumanInterfaceHandlers wired to a fake task row + fake host .env."""
    from it_lead_mcp_server.handlers.human_interface_handlers import (
        HumanInterfaceHandlers as H)

    env = tmp_path / ".env"
    env.write_text("LLM_MODEL=qwen3.8-next\n", encoding="utf-8")
    monkeypatch.setenv("PRODUCT_ENV_SOURCE", str(env))
    note = er.build_env_proposal("x", [
        {"name": "Y", "resolved": True, "value": "1", "source": "код продукта",
         "secret": False, "redact": False, "manual": False, "location": "main.py:1"},
    ], declared={}, task_id="task-1")
    task = {"status": "done", "metadata": {"notifications": [note]}}
    saved, logged = {}, []
    h = H.__new__(H)
    h.task_assignment_manager = None
    h.task_storage = types.SimpleNamespace(
        connection=object(),
        get_task=lambda tid: task if tid == "task-1" else None,
        update_task_status_only=lambda task_id, status, status_reason, metadata:
        saved.update(status=status, reason=status_reason, metadata=metadata),
        log_activity=lambda tid, ev, agent=None, detail=None: logged.append((ev, detail)))
    return h, note, saved, logged, env


def test_answer_env_proposal_apply_writes_env_and_logs(tmp_path, monkeypatch):
    h, note, saved, logged, env = _bell(tmp_path, monkeypatch)
    out = h._execute_tool({"name": "answer_env_proposal"},
                          {"task_id": "task-1", "answer": "применить всё"})
    assert out["success"] and out["action"] == "apply" and out["added"] == ["Y"]
    assert "PRODUCT_X_ENV_Y=1" in env.read_text(encoding="utf-8")
    assert out["backup"] and os.path.isfile(out["backup"])
    assert note["status"] == "applied" and note["answer"] == "применить всё"
    assert saved["metadata"]["notifications"][0]["status"] == "applied"
    assert [e[0] for e in logged] == ["env_applied"]
    # the page is closed: answering twice is an error, not a double write
    again = h._execute_tool({"name": "answer_env_proposal"},
                            {"task_id": "task-1", "answer": "применить всё"})
    assert again["success"] is False and "env-предложения" in again["error"]
    assert env.read_text(encoding="utf-8").count("PRODUCT_X_ENV_Y=1") == 1


def test_answer_env_proposal_reject_keeps_env(tmp_path, monkeypatch):
    h, note, saved, logged, env = _bell(tmp_path, monkeypatch)
    out = h._execute_tool({"name": "answer_env_proposal"},
                          {"task_id": "task-1", "answer": "отклонить"})
    assert out["success"] and out["action"] == "reject" and out["added"] == []
    assert note["status"] == "rejected"
    assert env.read_text(encoding="utf-8") == "LLM_MODEL=qwen3.8-next\n"
    assert logged and logged[0][0] == "env_proposal_declined"
    assert "отклонено" in logged[0][1]


def test_answer_env_proposal_override(tmp_path, monkeypatch):
    h, note, saved, logged, env = _bell(tmp_path, monkeypatch)
    out = h._execute_tool({"name": "answer_env_proposal"},
                          {"task_id": "task-1", "answer": "применить, но Y=42"})
    assert out["success"] and out["added"] == ["Y"] and out["updated"] == []
    assert "PRODUCT_X_ENV_Y=42" in env.read_text(encoding="utf-8")


def test_answer_env_proposal_unknown_task(tmp_path, monkeypatch):
    h, note, saved, logged, env = _bell(tmp_path, monkeypatch)
    out = h._execute_tool({"name": "answer_env_proposal"},
                          {"task_id": "ghost", "answer": "применить всё"})
    assert out["success"] is False
