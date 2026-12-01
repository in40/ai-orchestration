"""
IT Lead MCP Server Package

`server` drags in the transport stack (fastapi, uvicorn, requests), so it is
imported lazily through PEP 562 `__getattr__`: importing a utility submodule
(`it_lead_mcp_server.utils.*`) or running the unit tests must not require the
web dependencies to be installed. Public names are unchanged -
`from it_lead_mcp_server import ItLeadMcpServer` still works, it just loads
`server` on first access.
"""
__version__ = "1.0.0"
__all__ = ["ItLeadMcpServer", "main"]


def __getattr__(name):
    if name in __all__:
        from . import server
        return getattr(server, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()) | set(__all__))
