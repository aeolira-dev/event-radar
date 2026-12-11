"""Minimal shared Tushare Pro HTTP client (pure stdlib) for structured backfill adapters.

Token lookup order: ``TUSHARE_RAW_TOKEN`` then ``TUSHARE_TOKEN``. Missing token -> SourceSkippedError.
The token is only ever placed in the HTTPS POST body and is never logged or persisted.
"""

from __future__ import annotations

import json
import os
from typing import Any

from event_radar.sources.base import HttpFetchFn, SourceSkippedError, default_http_fetch

TUSHARE_API_URL = "https://api.tushare.pro"


def tushare_token() -> str:
    return os.environ.get("TUSHARE_RAW_TOKEN", "").strip() or os.environ.get("TUSHARE_TOKEN", "").strip()


def parse_tushare_table(payload_bytes: bytes) -> list[dict[str, Any]]:
    """Parse Tushare ``{code, msg, data: {fields, items}}`` into a list of row dicts."""
    data = json.loads(payload_bytes.decode("utf-8"))
    code = data.get("code")
    if code not in (0, None):
        raise RuntimeError(f"Tushare API error code={code}: {str(data.get('msg') or '')[:120]}")
    table = data.get("data") or {}
    fields = list(table.get("fields") or [])
    return [dict(zip(fields, row, strict=False)) for row in table.get("items") or []]


def tushare_query(
    api_name: str,
    params: dict[str, Any] | None = None,
    fields: str = "",
    http_fetch: HttpFetchFn | None = None,
    timeout_sec: int = 20,
    url: str = TUSHARE_API_URL,
) -> list[dict[str, Any]]:
    """Call one Tushare Pro API and return rows as dicts."""
    token = tushare_token()
    if not token:
        raise SourceSkippedError("TUSHARE_TOKEN not configured; skipping Tushare backfill")
    body = json.dumps(
        {"api_name": api_name, "token": token, "params": params or {}, "fields": fields}
    ).encode("utf-8")
    fetch = http_fetch or default_http_fetch
    raw = fetch(url, {"Content-Type": "application/json", "User-Agent": "event-radar/0.1"}, body, timeout_sec)
    return parse_tushare_table(raw)
