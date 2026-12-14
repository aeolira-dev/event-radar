"""Pure-stdlib static HTML template loader (zero third-party template engine)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

_TEMPLATES_DIR = Path(__file__).resolve().parent


@lru_cache(maxsize=16)
def load_template(name: str) -> str:
    """Read a bundled UTF-8 HTML template from ``event_radar/templates/``."""
    path = _TEMPLATES_DIR / name
    return path.read_text(encoding="utf-8")
