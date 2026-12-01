"""Make the it_lead_mcp_server package importable when pytest is run from the
repository root (python -m pytest it-lead-mcp-server/tests -q)."""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
