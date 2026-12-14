"""product_sync must find the product even when the caller passed minimal
metadata — the rework path calls the plan with {"deploy_after_implementation":
...} only, and product_sync silently did nothing, so a rework never reached the
PR branch (observed on task-aichat-v2-002). No silent degradation: every skip
is logged with its reason.

Run: python -m pytest it-lead-mcp-server/tests -q
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from it_lead_mcp_server.utils import products as prod_mod  # noqa: E402
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T  # noqa: E402


class _Storage:
    connection = None

    def log_activity(self, task_id, event, agent=None, detail=None):
        _activity.append((event, detail))
        return True


_activity = []


def _mgr(stored_md):
    m = T.__new__(T)
    m.task_storage = _Storage()
    m._md_of = lambda tid: ({}, stored_md)
    _activity.clear()
    return m


def test_rework_metadata_falls_back_to_stored_product_id(monkeypatch):
    seen = {}

    def fake_urls(conn, pid):
        seen["pid"] = pid
        return None  # no work repo -> stop right after the pid lookup

    monkeypatch.setattr(prod_mod, "urls", fake_urls)
    m = _mgr({"context": {"product_id": 11}})
    # exactly what the rework path passes: no product_id anywhere
    m._sync_product_mirror("task-x", {"deploy_after_implementation": False})
    assert seen["pid"] == 11
    # the skip reason must be the work-repo one, proving the fallback found pid
    assert any("no work repo" in (d or "") for _, d in _activity)


def test_no_product_id_anywhere_is_logged_not_silent(monkeypatch):
    monkeypatch.setattr(prod_mod, "urls", lambda conn, pid: None)
    m = _mgr({})
    m._sync_product_mirror("task-x", {})
    assert any("no product_id" in (d or "") for _, d in _activity)
