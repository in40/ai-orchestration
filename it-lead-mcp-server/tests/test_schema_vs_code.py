"""P2: schema == code, both directions, plus the static "no status outside
the CHECK list" guard (function calls AND raw SQL).

Forward: every literal status the code writes must be legal (⊆ CHECK).
Reverse: every status in the CHECK must have at least one writer in the code
— dead statuses fail until P10 resolves them (whitelist below).

Run: python -m pytest it-lead-mcp-server/tests -q
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from it_lead_mcp_server.utils.task_storage import TASK_STATUSES  # noqa: E402

SRC = os.path.dirname(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "..", "it_lead_mcp_server"))

# statuses in the CHECK whose writer is pending an operator decision (P10:
# requirements flow — operator said "connect honestly", blocked — unused).
# 'received' is written by the column DEFAULT (schema, not code);
# 'pending_assignment' — no writer found, dead until P10.
# P10 step A writes requirements_collection now (design v8) — de-whitelisted.
REVERSE_WHITELIST = {
                     "pending_assignment", "received"}


def _sources():
    for root, _, files in os.walk(SRC):
        if "__pycache__" in root:
            continue
        for fn in files:
            if fn.endswith(".py"):
                yield os.path.join(root, fn)


def _written_statuses():
    """Literal statuses written via _update_task_status(...) or raw SQL."""
    out = set()
    call = re.compile(r"_update_task_status\(\s*[^,()]+,\s*[\"'](\w+)[\"']", re.S)
    # raw SQL: only statements that touch task_registry (selffix has its own
    # status vocabulary — merged/rejected there are not task statuses)
    raw = re.compile(r"task_registry[^;]{0,400}?SET\s+status\s*=\s*[\"'](\w+)[\"']", re.S)
    # parameterized raw writes: SET status = %s ... ("literal", task_id)
    rawp = re.compile(r"SET status = %s[^\"]{0,80}\"\s*,\s*\(\s*[\"'](\w+)[\"']", re.S)
    for path in _sources():
        txt = open(path, encoding="utf-8", errors="ignore").read()
        out |= set(call.findall(txt))
        out |= set(raw.findall(txt))
        out |= set(rawp.findall(txt))
    return out


ALL_KNOWN = set(TASK_STATUSES) | {"rework_in_progress"}


def test_forward_every_written_status_is_legal():
    illegal = _written_statuses() - set(TASK_STATUSES)
    assert not illegal, f"code writes statuses outside the CHECK: {illegal}"


def test_reverse_every_checked_status_has_a_writer():
    no_writer = set(TASK_STATUSES) - _written_statuses() - REVERSE_WHITELIST
    assert not no_writer, f"CHECK statuses without any writer in code: {no_writer}"


def test_whitelist_entries_are_still_dead_or_resolved():
    """A whitelisted status that gained a writer must leave the whitelist —
    otherwise P10's 'dead status' finding silently rots back in."""
    written = _written_statuses()
    alive = REVERSE_WHITELIST & written
    assert not alive, f"whitelisted but written now: {alive} — remove from whitelist"
