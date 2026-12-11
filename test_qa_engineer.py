import os
import subprocess
import sys
import tempfile

# Run against THIS workspace tree; never hardcode another machine's base path.
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "qa-engineer-mcp-server"))

from mcp_std_server.handlers.qa_engineer_handlers import QaEngineerServerHandlers

GOOD_ID = "607572f7-d636-46ba-8fef-602483ed7edc"
TRUNCATED_ID = "c2686db9-0060-4f8d-b9e5-ee8db973ac85"

_GOOD_HTML = (
    "<!doctype html>\n<html>\n<head><title>Snake Game</title></head>\n"
    "<body><canvas id=\"game\" width=\"400\" height=\"400\"></canvas>\n"
    "<script>\n"
    "const ctx = document.getElementById('game').getContext('2d');\n"
    "let snake = [{x: 4, y: 4}];\n"
    "function tick() { ctx.fillRect(snake[0].x, snake[0].y, 20, 20); }\n"
    "setInterval(tick, 120);\n"
    "</script>\n</body>\n</html>\n"
)

# A result envelope whose JSON is cut off mid-stream: _extract_code must
# report it as a truncated envelope instead of treating it as code.
_TRUNCATED = (
    '{"files": [{"path": "game.html", "content": "<!doctype html>\\n<html>\\n'
    '<body><canvas id="game"></canvas>\\n<script>const c = document.getEle'
)


def _build_fixture_repo() -> str:
    """Local git repo with known-good and known-truncated artifacts.

    The validator tests must be hermetic: the original versions depended on a
    deployment-specific remote results repo (MCP_GIT_REPO_URL) that is not
    reachable from a clean checkout, so they failed for environmental reasons
    instead of testing _validate_artifact/_smoke_run behavior.
    """
    repo = tempfile.mkdtemp(prefix="qa-fixture-results-")
    for tid, fname, body in ((GOOD_ID, "result.html", _GOOD_HTML),
                             (TRUNCATED_ID, "result.py", _TRUNCATED)):
        d = os.path.join(repo, "results", tid)
        os.makedirs(d)
        with open(os.path.join(d, fname), "w") as fh:
            fh.write(body)
    git = ["git", "-C", repo]
    subprocess.run(git + ["init", "-q", "-b", "master"], check=True, capture_output=True)
    subprocess.run(git + ["add", "-A"], check=True, capture_output=True)
    subprocess.run(git + ["-c", "user.email=qa@fixture.local", "-c", "user.name=qa-fixture",
                          "commit", "-qm", "qa fixtures"], check=True, capture_output=True)
    return repo


os.environ["MCP_GIT_REPO_URL"] = _build_fixture_repo()

qa = QaEngineerServerHandlers.__new__(QaEngineerServerHandlers)


def test_validate_truncated_template():
    r = qa._validate_artifact({"task_id": TRUNCATED_ID})
    assert not r["valid"] and "truncated" in r["errors"][0], r


def test_validate_good_html():
    r = qa._validate_artifact({"task_id": GOOD_ID})
    assert r["valid"], r


def test_smoke_html_game():
    r = qa._smoke_run({"task_id": GOOD_ID})
    assert r["passed"] and r["kind"] == "html", r


def test_smoke_truncated_fails():
    r = qa._smoke_run({"task_id": TRUNCATED_ID})
    assert not r["passed"], r