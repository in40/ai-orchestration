import asyncio
import os
import sys

# Run against THIS workspace tree; never hardcode another machine's base path.
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = _HERE  # central config.py (get_settings) lives at the repo root
_BACKEND = os.path.join(_HERE, "it-lead-mcp-server", "web-ui", "backend")

# Sibling test scripts in this repo insert other service directories into
# sys.path, and their config.py / main.py can shadow the web-ui backend's
# modules. Put our directories first and drop anything already bound to a
# different file, so `from config import get_settings` and `import main`
# resolve to THIS tree.
for _p in (_ROOT, _BACKEND):
    while _p in sys.path:
        sys.path.remove(_p)
    sys.path.insert(0, _p)
for _name in ("config", "main"):
    _mod = sys.modules.get(_name)
    if _mod is not None and not str(getattr(_mod, "__file__", "") or "").startswith(
        (_ROOT, _BACKEND)
    ):
        del sys.modules[_name]

# web-ui/backend/main.py instantiates Settings at import time; the fields it
# requires from .env have no safe product defaults. Provide inert placeholders
# so the import smoke check works on a clean checkout without deployment
# secrets (a real .env / real environment always wins via os.environ).
for _k, _v in {
    "LLM_MODEL": "test-placeholder",
    "LLM_PROVIDER_URL": "",
    "LLM_API_KEY": "",
    "GIT_REPO_PATH": "/tmp/mcp-results",
    "GIT_REPO_URL": "ssh://git@localhost/mcp-results.git",
    "WEB_UI_PUBLIC_URL": "http://localhost:8501",
}.items():
    os.environ.setdefault(_k, _v)

from main import browse_git_directory


async def _manual_check():
    try:
        result = await browse_git_directory("ae01686a-e9a7-4825-9022-7d6c3c1801a0")
        print("✅ Function returned:", result)
    except Exception as e:
        print("❌ Exception:", type(e).__name__, e)


if __name__ == "__main__":
    # Was `asyncio.run(test())` at import time: pytest collected `test` and
    # executing the module fired a live git-backend call during collection.
    asyncio.run(_manual_check())