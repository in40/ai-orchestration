"""sys.path setup for platform tests: the service directories contain hyphens
and are not installed packages, so tests import them by path.

Also makes the suite importable in a bare environment: the QA smoke runs it in
a throwaway venv that has pytest and nothing else, while `it_lead_mcp_server`
imports `requests` at module level (used only inside functions). A real
`requests` always wins; the stub exists so the pure-logic gate tests can be
collected and run without third-party packages, and never performs network I/O.
"""
import sys
import types
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
for _p in (_ROOT / "it-lead-mcp-server", _ROOT / "qa-engineer-mcp-server"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _stub_requests_if_absent():
    """Inert stand-in for `requests` when the package is not installed."""
    try:
        import requests  # noqa: F401
        return
    except ImportError:
        pass

    class RequestException(Exception):
        """Stand-in for requests.exceptions.RequestException."""

    class Response:
        status_code = 0
        text = ""
        content = b""
        headers = {}

        def json(self, *args, **kwargs):
            raise ValueError("requests stub: no response")

    def _no_network(*args, **kwargs):
        raise RequestException("requests stub: network disabled in the test sandbox")

    class Session:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        request = post = get = put = delete = head = options = patch = _no_network

    req = types.ModuleType("requests")
    req.__all__ = ["RequestException", "Response", "Session", "exceptions"]
    req.RequestException = RequestException
    req.Response = Response
    req.Session = Session
    req.request = req.post = req.get = req.put = req.delete = _no_network
    exceptions = types.ModuleType("requests.exceptions")
    exceptions.RequestException = RequestException
    exceptions.ConnectionError = type("ConnectionError", (RequestException,), {})
    exceptions.Timeout = type("Timeout", (RequestException,), {})
    exceptions.HTTPError = type("HTTPError", (RequestException,), {})
    req.exceptions = exceptions
    sys.modules["requests"] = req
    sys.modules["requests.exceptions"] = exceptions


_stub_requests_if_absent()
