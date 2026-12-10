"""Optional zero-dependency macro benchmark quote snapshot fetcher.

Fetches lightweight public macro benchmark quotes (crude oil, gold, copper, DXY,
CNH, major equity indices) using pure Python 3.11+ stdlib HTTP and writes a
derived JSON snapshot to `<data-dir>/views/quotes.json` (never touching immutable
append-only `data/l0|l1|l2` JSONL files). Any single quote failure is isolated and
silently skipped so offline or restricted environments remain 100% resilient.
"""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from typing import Any

from event_radar.models import now_utc8_iso
from event_radar.storage import JsonlArchiveStore

# Public Eastmoney push2 secids for universal macro benchmarks
_EASTMONEY_MACRO_SECIDS: list[tuple[str, str, str, str]] = [
    ("BRENT", "布伦特原油", "102.B00Y", "美元/桶"),
    ("XAU", "COMEX 黄金", "101.GC00Y", "美元/盎司"),
    ("LME_CU", "LME 伦铜", "109.LMECU", "美元/吨"),
    ("DXY", "美元指数 DXY", "100.UDI", "点"),
    ("NDX", "纳斯达克指数", "100.NDX", "点"),
    ("CSI300", "沪深300", "1.000300", "点"),
]


def _fetch_eastmoney_quote(
    secid: str,
    timeout_sec: float = 5.0,
) -> tuple[float | None, float | None]:
    url = (
        "https://push2.eastmoney.com/api/qt/stock/get"
        f"?secid={secid}&fields=f43,f170,f59"
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) EventRadar/0.1",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    data = payload.get("data")
    if not isinstance(data, dict):
        return None, None
    raw_price = data.get("f43")
    raw_pct = data.get("f170")
    decimals = int(data.get("f59") or 2)
    scale = float(10**decimals)
    price = (float(raw_price) / scale) if isinstance(raw_price, (int, float)) else None
    pct = (float(raw_pct) / 100.0) if isinstance(raw_pct, (int, float)) else None
    if price is not None and price <= 0:
        price = None
    return price, pct


def fetch_macro_quotes(timeout_sec: float = 5.0) -> dict[str, dict[str, Any]]:
    """Best-effort fetch of public macro reference prices; returns {} if offline."""
    captured = now_utc8_iso()
    quotes: dict[str, dict[str, Any]] = {}
    for key, label, secid, unit in _EASTMONEY_MACRO_SECIDS:
        try:
            price, pct = _fetch_eastmoney_quote(secid, timeout_sec=timeout_sec)
            if price is None:
                continue
            quotes[key] = {
                "key": key,
                "label": label,
                "price": round(price, 4),
                "change_pct": round(pct, 2) if pct is not None else None,
                "unit": unit,
                "as_of": captured,
                "source": "public_quote",
            }
        except Exception:
            continue
    return quotes


def write_macro_quotes_snapshot(
    store: JsonlArchiveStore,
    quotes: dict[str, dict[str, Any]],
) -> Path:
    """Persist derived macro quotes snapshot to `<data-dir>/views/quotes.json`."""
    payload = {
        "updated_at": now_utc8_iso(),
        "quotes": quotes,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    store.guard.assert_clean(text, context="macro_quotes_json")
    out_path = store.data_dir / "views" / "quotes.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8")
    return out_path


def load_macro_quotes_snapshot(store: JsonlArchiveStore) -> dict[str, dict[str, Any]]:
    """Load derived macro quotes snapshot if present; gracefully returns {} if missing."""
    path = store.data_dir / "views" / "quotes.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    raw = data.get("quotes")
    return raw if isinstance(raw, dict) else {}
