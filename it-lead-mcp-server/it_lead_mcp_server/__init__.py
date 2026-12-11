"""
IT Lead MCP Server Package

Lazy exports (PEP 562): importing this package - or any of its submodules such
as ``it_lead_mcp_server.utils.*`` - must NOT pull in the FastAPI/uvicorn
server stack. The server is only needed to actually run the MCP server
(entry point ``it_lead_mcp_server.server:main``), never for the pure-logic
utils/handlers. This keeps the package importable in minimal environments;
the test suite relies on it (see tests/conftest.py, whose docstring notes the
QA smoke runs in a throwaway venv with pytest and nothing else - the eager
``from .server import ...`` here made every test module fail collection with
``ModuleNotFoundError: No module named 'fastapi'`` in such a venv).
"""

__version__ = "1.0.0"

__all__ = ["ItLeadMcpServer", "main"]


def __getattr__(name):
    # PEP 562 module-level __getattr__: resolved on first attribute access.
    if name in __all__:
        from . import server  # lazy sibling import (AGENTS.md convention)
        value = getattr(server, name)
        globals()[name] = value  # cache: __getattr__ is not re-queried
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()) | set(__all__))