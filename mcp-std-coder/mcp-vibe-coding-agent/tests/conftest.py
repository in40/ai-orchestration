"""Collection policy and shared helpers for this package's tests.

`test_async_tasks.py` is a manual script inherited from the original skeleton,
not a unit test: it drives a live vibe-coding server on :3030 and ends in
`asyncio.run(main())`. Collected by pytest it fails outright ("async functions
are not natively supported") on a runner without an asyncio plugin, and would
block on a connection to a server that is not there. It is ignored here the same
way the repository-root pytest.ini scopes the legacy script-style tests out of
the platform run, so `pytest tests` in this package is green and hermetic.

Run it by hand when a server is actually up:
    python tests/test_async_tasks.py
"""
import importlib
import importlib.util
import os
import sys

import pytest

collect_ignore = ["test_async_tasks.py"]

_PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PKG not in sys.path:
    sys.path.insert(0, _PKG)


@pytest.fixture(autouse=True)
def _hermetic_builds_root(tmp_path, monkeypatch):
    """Keep every test's build workspaces out of the real /tmp/oc-builds.

    vibe_coder.build_project resolves its workspace root as
    `Path(tempfile.gettempdir()) / "oc-builds" / task_id`, so ANY test that
    drives the real handler (build_project in test_build_jobs.py, the variant
    policy tests in test_coder_variant.py) would otherwise create folders in
    the pipeline's live workspace directory - and on a runner where that
    directory is read-only the same tests fail outright. Redirecting
    tempfile.gettempdir for the whole package makes the suite hermetic by
    construction instead of per file.
    """
    import tempfile
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))


@pytest.fixture(scope="module")
def vibe_coder_module():
    """`dependencies.vibe_coder`, importable in ANY suite-combination order.

    vibe_coder.py binds `from config import settings, results_repo_url` at
    module level (line 11), but the module name `config` is ambiguous in a
    combined platform run: the workspace root carries its own config.py (the
    IT-Lead orchestrator Settings, WITHOUT results_repo_url), and `python -m
    pytest it-lead-mcp-server/tests mcp-std-coder/mcp-vibe-coding-agent/tests`
    executes the it-lead suite first, caching the ROOT config in
    sys.modules - a plain `from dependencies import vibe_coder` then dies with
    ImportError. This fixture loads THIS package's own config.py by path,
    binds it as `config` only for the duration of the vibe_coder import (so
    vibe_coder caches the right references in its own globals), and restores
    the previous sys.modules state afterwards - leaving the it-lead suite's
    view of `config` untouched regardless of run order.
    """
    saved = sys.modules.get("config")
    cached = sys.modules.get("dependencies.vibe_coder")
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(
        "config", os.path.join(_PKG, "config.py"))
    pkg_cfg = importlib.util.module_from_spec(spec)
    sys.modules["config"] = pkg_cfg
    try:
        spec.loader.exec_module(pkg_cfg)
        return importlib.import_module("dependencies.vibe_coder")
    finally:
        if saved is not None:
            sys.modules["config"] = saved
        else:
            sys.modules.pop("config", None)
