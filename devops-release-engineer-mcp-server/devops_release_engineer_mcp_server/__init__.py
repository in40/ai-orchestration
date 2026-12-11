"""DevOps Release Engineer MCP Server package

Lazy exports (PEP 562): importing this package - or a submodule such as
``devops_release_engineer_mcp_server.handlers.server_handlers`` - must NOT
pull in the FastAPI/uvicorn server stack (``.server`` -> transports.http_sse
-> fastapi). The server is only needed to run the MCP server itself; the
it-lead test suite imports handlers in a minimal venv without fastapi, so
the symbols are resolved on first access (same pattern as
it_lead_mcp_server/__init__.py).
"""

__all__ = ['DevOpsReleaseEngineerMcpServer', 'main']


def __getattr__(name):
    if name in __all__:
        from . import server  # lazy sibling import (AGENTS.md convention)
        value = getattr(server, name)
        globals()[name] = value  # cache: __getattr__ is not re-queried
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()) | set(__all__))