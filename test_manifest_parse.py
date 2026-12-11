import os
import sys

# Run against THIS workspace tree; never hardcode another machine's base path.
_HERE = os.path.dirname(os.path.abspath(__file__))
_IT_LEAD = os.path.join(_HERE, "it-lead-mcp-server")
if _IT_LEAD not in sys.path:
    sys.path.insert(0, _IT_LEAD)

# Import as a proper package module: task_assignment.py uses relative imports
# (e.g. `from ..utils.titles import ...`) that break when `utils` is imported
# as a top-level package.
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T

parse = T._parse_manifest_lines

def test_jsonl_clean():
    raw = '{"path": "a.py", "spec": "entry"}\n{"path": "README.md", "spec": "docs"}'
    assert parse(raw) == [{"path": "a.py", "spec": "entry"}, {"path": "README.md", "spec": "docs"}]

def test_skips_bad_lines_and_fences():
    raw = '```json\n{"path": "a.py", "spec": "x"}\n{broken line!!\n{"path": "b.py", "spec": "y"},'
    out = parse(raw)
    assert [e["path"] for e in out] == ["a.py", "b.py"]

def test_legacy_whole_json():
    raw = 'here you go:\n{"file_manifest": [{"path": "m.py", "spec": "s"}]}\nhope it helps'
    assert parse(raw) == [{"path": "m.py", "spec": "s"}]

def test_garbage_returns_none():
    assert parse("no json here at all") is None

def test_spec_with_quotes_survives_line_split():
    raw = '{"path": "a.py", "spec": "uses \\"quotes\\" inside"}'
    assert parse(raw)[0]["spec"] == 'uses "quotes" inside'