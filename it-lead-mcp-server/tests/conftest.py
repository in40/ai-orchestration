"""sys.path setup for platform tests: the service directories contain hyphens
and are not installed packages, so tests import them by path."""
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
for _p in (_ROOT / "it-lead-mcp-server", _ROOT / "qa-engineer-mcp-server"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
