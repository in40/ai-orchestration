import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_orphan_kill_uses_ps_and_kills_only_old_ppid1_pty(monkeypatch):
    from dependencies import build_jobs

    ps_out = (
        "  PID  PPID  ETIMES COMMAND\n"
        " 100     1   4000 /root/.cache/opencode/bin/opencode-pty/0.6.0-x/opencode\n"
        " 200     1    60 /root/.cache/opencode/bin/opencode-pty/0.6.0-x/opencode\n"
        " 300   100   90000 /usr/bin/python3 something-else\n"
        " 400     1   90000 /root/.cache/opencode/bin/opencode serve --port 4096\n"
    )
    killed = []
    monkeypatch.setattr(build_jobs.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, ps_out, ""))
    monkeypatch.setattr(build_jobs.os, "kill", lambda pid, sig: killed.append((pid, sig)))

    res = build_jobs._kill_orphan_coder_procs(max_age_s=1800)

    assert res == ["100"]
    assert killed == [(100, 15)]


def test_orphan_kill_swallows_ps_failure(monkeypatch):
    from dependencies import build_jobs

    def boom(*a, **k):
        raise OSError("no ps")

    monkeypatch.setattr(build_jobs.subprocess, "run", boom)
    assert build_jobs._kill_orphan_coder_procs() == []
