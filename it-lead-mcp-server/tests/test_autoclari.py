import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from it_lead_mcp_server.utils import task_assignment as ta


def _mgr(reply, monkeypatch):
    m = ta.TaskAssignmentManager.__new__(ta.TaskAssignmentManager)
    m._md_of = lambda tid: ("Собери веб-сервис с портом. Порт берём 8090.", {})
    m.llm_client = type("C", (), {"call_llm": lambda self, p, **kw: reply})()
    monkeypatch.setenv("AUTOCLARIFY", "1")
    return m


def test_llm_autoanswer_uses_derivable_answer(monkeypatch):
    m = _mgr("8090", monkeypatch)
    assert m._llm_autoanswer("t", "PORT", "какой порт?", "") == ("8090", False)


def test_llm_autoanswer_declines_uncertain(monkeypatch):
    m = _mgr("NO", monkeypatch)
    assert m._llm_autoanswer("t", "API_KEY", "ключ API?", "") is None


def test_llm_autoanswer_disabled_by_env(monkeypatch):
    m = _mgr("8090", monkeypatch)
    monkeypatch.setenv("AUTOCLARIFY", "0")
    assert m._llm_autoanswer("t", "PORT", "какой порт?", "") is None


def test_mirror_autoanswer_finds_package(tmp_path, monkeypatch):
    import subprocess
    from it_lead_mcp_server.utils import products as prod
    src = tmp_path / "repo"
    pkg_dir = src / "app/src/main/java/com/example/bpdaily"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "OpenVpnTunnelService.java").write_text("class OpenVpnTunnelService {}")
    for cmd in (["init", "-q"], ["add", "-A"],
                ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(src)] + cmd, check=True, capture_output=True)
    m = ta.TaskAssignmentManager.__new__(ta.TaskAssignmentManager)
    m.task_storage = type("S", (), {"connection": None})()
    m._pid_from = lambda md: 9
    monkeypatch.setattr(prod, "urls",
                        lambda conn, pid: {"base_url": f"file://{src}", "work_url": ""})
    monkeypatch.setattr(prod, "auth_push_url", lambda url: None)
    res = m._mirror_autoanswer("t", "PACKAGE_NAME",
                               "Какой Java-пакет у OpenVpnTunnelService?", {})
    assert res and "package com.example.bpdaily" in res[0]


def test_mirror_autoanswer_silent_for_non_structure_questions(tmp_path, monkeypatch):
    m = ta.TaskAssignmentManager.__new__(ta.TaskAssignmentManager)
    m.task_storage = type("S", (), {"connection": None})()
    m._pid_from = lambda md: 9
    assert m._mirror_autoanswer("t", "API_KEY", "какой ключ API?", {}) is None
