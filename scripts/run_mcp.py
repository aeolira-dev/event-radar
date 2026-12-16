#!/usr/bin/env python3
"""Zero-dependency STDIO MCP launcher for native Antigravity plugin execution.

Prepends the plugin root (`${PLUGIN_ROOT}`) onto `sys.path` so `event_radar`
runs directly from `~/.gemini/config/plugins/event-radar` without requiring
`pip install`.
"""

from __future__ import annotations

import sys
from pathlib import Path

_PLUGIN_ROOT = str(Path(__file__).resolve().parents[1])
if _PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, _PLUGIN_ROOT)

from event_radar.mcp_server import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
