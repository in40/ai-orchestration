import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from it_lead_mcp_server.utils import task_assignment as ta


class _FakeStorage:
    def __init__(self, statuses):
        self.statuses = statuses
        self.connection = self

    def cursor(self):
        return _FakeCur(self)

    def commit(self):
        pass


class _FakeCur:
    def __init__(self, st):
        self.st = st
        self.q = None

    def execute(self, sql, args=None):
        self.q = args[0] if args else None

    def fetchone(self):
        if self.q in self.st.statuses:
            return (self.st.statuses[self.q],)
        return None

    def close(self):
        pass


def _mk(tmp_path, name, age_s):
    d = Path(tmp_path) / name
    d.mkdir(parents=True)
    (d / "f.txt").write_text("x")
    old = time.time() - age_s
    os.utime(d, (old, old))
    return d


def test_tmp_gc(tmp_path, monkeypatch):
    monkeypatch.setattr(ta.tempfile, "gettempdir", lambda: str(tmp_path))
    m = ta.TaskAssignmentManager.__new__(ta.TaskAssignmentManager)
    m.task_storage = _FakeStorage({"t-live": "in_progress", "t-done": "done"})
    oc = tmp_path / "oc-builds"
    oc.mkdir()
    stale_scratch = _mk(tmp_path, "sec-orphan", 3600)
    fresh_scratch = _mk(tmp_path, "qa-running", 60)
    contracts = _mk(tmp_path, "qa-contracts", 86400)  # cache: never touched
    ws_live = _mk(oc, "t-live", 8*3600)
    ws_done = _mk(oc, "t-done", 8*3600)
    ws_deleted = _mk(oc, "t-gone", 8*3600)
    ws_fresh = _mk(oc, "t-recent-done", 60)  # terminal but fresh: kept
    m._tmp_gc()
    assert not stale_scratch.exists()      # old scratch always goes
    assert fresh_scratch.exists()          # in-flight scan untouched
    assert contracts.exists()              # qa-contracts cache is not scratch
    assert ws_live.exists()                # live task workspace kept
    assert not ws_done.exists()            # terminal task purged
    assert not ws_deleted.exists()         # deleted task purged
    assert ws_fresh.exists()               # age guard: recent untouched
