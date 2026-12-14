"""A-share index futures basis (IF/IC/IM/IH vs spot) & size-style spread adapter (pure stdlib)."""

from __future__ import annotations

import re
from typing import Any

from event_radar.models import RawFeedItem, now_utc8
from event_radar.sources.base import HttpFetchFn, default_http_fetch
from event_radar.sources.fact_builders import build_futures_basis
from event_radar.sources.structured import StructuredSourceAdapter, to_float

SINA_BASIS_URL = (
    "https://hq.sinajs.cn/list="
    "CFF_RE_IF0,CFF_RE_IC0,CFF_RE_IM0,CFF_RE_IH0,"
    "s_sh000300,s_sh000905,s_sh000852,s_sh000016"
)

_SINA_LINE_RE = re.compile(r'var\s+hq_str_(?P<sym>[A-Za-z0-9_]+)="?(?P<body>[^"]*)"?;?')

# Futures main continuous -> corresponding spot index code
_PAIR_SPECS: tuple[tuple[str, str, str], ...] = (
    ("IF", "CFF_RE_IF0", "s_sh000300"),
    ("IC", "CFF_RE_IC0", "s_sh000905"),
    ("IM", "CFF_RE_IM0", "s_sh000852"),
    ("IH", "CFF_RE_IH0", "s_sh000016"),
)


def parse_sina_basis_payload(raw_bytes: bytes) -> dict[str, Any]:
    """Parse Sina CFFEX main continuous futures + spot indices into basis & style metrics."""
    text = raw_bytes.decode("gbk", errors="replace")
    parsed: dict[str, list[str]] = {}
    for line in text.splitlines():
        m = _SINA_LINE_RE.search(line.strip())
        if not m:
            continue
        body = m.group("body").strip()
        if body:
            parsed[m.group("sym")] = [part.strip() for part in body.split(",")]

    basis_map: dict[str, dict[str, float]] = {}
    spot_chg: dict[str, float] = {}
    total_turnover_yuan = 0.0
    detected_trade_date = ""

    for label, fut_sym, spot_sym in _PAIR_SPECS:
        f_parts = parsed.get(fut_sym) or []
        s_parts = parsed.get(spot_sym) or []
        # Sina CFFEX format: [open, high, low, latest, vol, amount, oi, ..., trade_date(idx 36)]
        fut_px = to_float(f_parts[3]) if len(f_parts) > 3 else None
        if len(f_parts) > 36 and re.match(r"^\d{4}-\d{2}-\d{2}$", f_parts[36]):
            detected_trade_date = f_parts[36]
        # Sina s_sh* format: [name, price, chg_pts, chg_pct, vol_lots, amount_wan]
        spot_px = to_float(s_parts[1]) if len(s_parts) > 1 else None
        chg_pct = to_float(s_parts[3]) if len(s_parts) > 3 else None
        amt_wan = to_float(s_parts[5]) if len(s_parts) > 5 else None
        if amt_wan is not None and amt_wan > 0:
            total_turnover_yuan += amt_wan * 1e4
        if chg_pct is not None:
            spot_chg[label] = chg_pct
        if fut_px and spot_px and spot_px > 0:
            basis_pts = fut_px - spot_px
            basis_pct = (basis_pts / spot_px) * 100.0
            basis_map[label] = {
                "futures_price": round(fut_px, 2),
                "spot_price": round(spot_px, 2),
                "basis_pts": round(basis_pts, 2),
                "basis_pct": round(basis_pct, 3),
            }

    small_minus_large: float | None = None
    if "IM" in spot_chg and "IH" in spot_chg:
        small_minus_large = round(spot_chg["IM"] - spot_chg["IH"], 3)
    elif "IC" in spot_chg and "IF" in spot_chg:
        small_minus_large = round(spot_chg["IC"] - spot_chg["IF"], 3)

    return {
        "trade_date": detected_trade_date or now_utc8().strftime("%Y-%m-%d"),
        "basis_map": basis_map,
        "spot_change_pct": spot_chg,
        "small_minus_large_pct": small_minus_large,
        "total_index_turnover_yuan": round(total_turnover_yuan, 2) if total_turnover_yuan > 0 else None,
    }


def fetch_index_futures_basis(
    http_fetch: HttpFetchFn | None = None,
    timeout_sec: int = 10,
    url: str = SINA_BASIS_URL,
) -> dict[str, Any]:
    """Fetch live/closing IF/IC/IM/IH futures basis snapshot via Sina Finance."""
    fetch = http_fetch or default_http_fetch
    headers = {
        "Referer": "https://finance.sina.com.cn",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36",
    }
    raw = fetch(url, headers, None, timeout_sec)
    return parse_sina_basis_payload(raw)


class IndexFuturesBasisAdapter(StructuredSourceAdapter):
    """Emit daily A-share IF/IC/IM/IH futures basis & size-style spread as a deterministic struct-v1 fact."""

    def fetch(self) -> list[RawFeedItem]:
        th = self.thresholds()
        url = self.config.url or SINA_BASIS_URL
        snap = fetch_index_futures_basis(
            http_fetch=self.http_fetch,
            timeout_sec=self.config.timeout_sec,
            url=url,
        )
        f = build_futures_basis(
            source=self.source_id,
            trade_date=str(snap["trade_date"]),
            basis_map=snap["basis_map"],
            small_minus_large_pct=snap.get("small_minus_large_pct"),
            total_index_turnover_yuan=snap.get("total_index_turnover_yuan"),
            th=th,
        )
        return self.emit([f] if f is not None else [])
