"""Optional zero-dependency macro, ETF, futures & tech-chain quote snapshot fetcher.

Fetches lightweight public benchmark quotes (global commodities, US/CN rates & FX,
major equity indices, all 31 Shenwan 2021 industry ETFs, domestic commodity futures,
and flagship US tech supply-chain anchors) using pure Python 3.11+ stdlib HTTP and
writes a derived JSON snapshot to `<data-dir>/views/quotes.json` (never touching
immutable append-only `data/l0|l1|l2` JSONL files).

Resilience guarantees:
- Multi-source fallback: Sina Finance batch (`hq.sinajs.cn`) + Yahoo Finance v8 chart
  API (`^TNX`, `^VIX`, global futures/indices fallback) + Eastmoney fallback.
- Merge-preserve writes: existing valid quotes in `views/quotes.json` are preserved
  when a single upstream ticker temporarily fails.
- Every single network request is strictly isolated so offline or restricted
  environments remain 100% resilient.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from event_radar.config import SectorMap
from event_radar.models import now_utc8_iso
from event_radar.storage import JsonlArchiveStore

# Format: (quote_key, label, sina_code, kind, unit)
# kind: "ashare" | "hk" | "hf" (overseas futures) | "nf" (CN domestic futures) | "fx" | "gb" (US)
_SINA_CORE_SPECS: list[tuple[str, str, str, str, str]] = [
    # ---- Global & China Macro Benchmarks ----
    ("BRENT", "布伦特原油", "hf_OIL", "hf", "美元/桶"),
    ("WTI", "WTI 原油", "hf_CL", "hf", "美元/桶"),
    ("XAU", "COMEX 黄金", "hf_GC", "hf", "美元/盎司"),
    ("XAG", "COMEX 白银", "hf_SI", "hf", "美元/盎司"),
    ("LME_CU", "LME 伦铜", "hf_CAD", "hf", "美元/吨"),
    ("US_NG", "NYMEX 天然气", "hf_NG", "hf", "美元/百万英热"),
    ("DXY", "美元指数 DXY", "DINIW", "fx", "点"),
    ("USDCNH", "离岸人民币 USD/CNH", "fx_susdcnh", "fx", ""),
    ("NDX", "纳斯达克综合", "gb_ixic", "gb", "点"),
    ("SPX", "标普500", "gb_inx", "gb", "点"),
    ("SOX", "费城半导体 SOX", "gb_sox", "gb", "点"),
    ("SEMI", "费城半导体 SOX", "gb_sox", "gb", "点"),
    ("CSI300", "沪深300", "sh000300", "ashare", "点"),
    ("SHCOMP", "上证指数", "sh000001", "ashare", "点"),
    ("HSI", "恒生指数", "hkHSI", "hk", "点"),
    ("DR007", "十年国债 ETF", "sh511260", "ashare", "元"),
    ("CN10Y_ETF", "十年国债 ETF", "sh511260", "ashare", "元"),
    ("GEO_RISK", "军工 ETF (地缘代理)", "sh512660", "ashare", "元"),
    ("INFRA", "基建 ETF", "sh516970", "ashare", "元"),
    ("NEV", "新能源 ETF", "sh516160", "ashare", "元"),
    ("CPI", "消费 ETF", "sz159928", "ashare", "元"),
    ("CHEM_IDX", "化工 ETF", "sz159870", "ashare", "元"),
    # ---- China Domestic Futures (Energy / Chemicals / Metals / Shipping) ----
    ("SC_CRUDE", "上海 SC 原油连续", "nf_SC0", "nf", "元/桶"),
    ("PP_FUT", "聚丙烯 PP 连续", "nf_PP0", "nf", "元/吨"),
    ("PE_FUT", "塑料 PE 连续", "nf_L0", "nf", "元/吨"),
    ("PVC_FUT", "PVC 连续", "nf_V0", "nf", "元/吨"),
    ("PTA_FUT", "PTA 连续", "nf_TA0", "nf", "元/吨"),
    ("LPG_FUT", "LPG 丙烷连续", "nf_PG0", "nf", "元/吨"),
    ("EB_FUT", "苯乙烯连续", "nf_EB0", "nf", "元/吨"),
    ("COAL", "焦煤期货连续", "nf_JM0", "nf", "元/吨"),
    ("SCFI", "集运欧线期货", "nf_EC0", "nf", "点"),
    ("SH_AU", "沪金连续", "nf_AU0", "nf", "元/克"),
    ("SH_CU", "沪铜连续", "nf_CU0", "nf", "元/吨"),
    ("SH_AL", "沪铝连续", "nf_AL0", "nf", "元/吨"),
    ("LC_FUT", "碳酸锂连续", "nf_LC0", "nf", "元/吨"),
    ("SI_FUT", "工业硅连续", "nf_SI0", "nf", "元/吨"),
    # ---- Global Tech & NVIDIA AI Compute Chain Benchmarks ----
    ("NVDA", "NVIDIA (NVDA)", "gb_nvda", "gb", "美元"),
    ("TSM", "台积电 (TSM)", "gb_tsm", "gb", "美元"),
    ("ASML", "ASML", "gb_asml", "gb", "美元"),
    ("AVGO", "博通 (AVGO)", "gb_avgo", "gb", "美元"),
    ("AMD", "AMD", "gb_amd", "gb", "美元"),
    ("MU", "美光 (MU)", "gb_mu", "gb", "美元"),
    ("VRT", "维谛技术 (VRT)", "gb_vrt", "gb", "美元"),
    ("SMCI", "超微电脑 (SMCI)", "gb_smci", "gb", "美元"),
    ("MSFT", "微软 (MSFT)", "gb_msft", "gb", "美元"),
    ("META", "Meta (META)", "gb_meta", "gb", "美元"),
    ("GOOGL", "Alphabet (GOOGL)", "gb_googl", "gb", "美元"),
    ("AAPL", "Apple (AAPL)", "gb_aapl", "gb", "美元"),
    ("TSLA", "Tesla (TSLA)", "gb_tsla", "gb", "美元"),
]

# Yahoo Finance v8 specs: primary for rates/volatility (^TNX, ^VIX), fallback for global indices/commodities
_YAHOO_PRIMARY_SPECS: list[tuple[str, str, str, str]] = [
    ("US10Y", "10Y 美债收益率", "^TNX", "%"),
    ("VIX", "恐慌指数 VIX", "^VIX", "点"),
]

_YAHOO_FALLBACK_SPECS: list[tuple[str, str, str, str]] = [
    ("BRENT", "布伦特原油", "BZ=F", "美元/桶"),
    ("WTI", "WTI 原油", "CL=F", "美元/桶"),
    ("XAU", "COMEX 黄金", "GC=F", "美元/盎司"),
    ("LME_CU", "COMEX 铜", "HG=F", "美元/磅"),
    ("DXY", "美元指数 DXY", "DX-Y.NYB", "点"),
    ("NDX", "纳斯达克综合", "^IXIC", "点"),
    ("SOX", "费城半导体 SOX", "^SOX", "点"),
    ("SEMI", "费城半导体 SOX", "^SOX", "点"),
    ("NVDA", "NVIDIA (NVDA)", "NVDA", "美元"),
    ("TSM", "台积电 (TSM)", "TSM", "美元"),
    ("ASML", "ASML", "ASML", "美元"),
    ("CSI300", "沪深300", "000300.SS", "点"),
]

# Eastmoney final fallback for A-share / macro indices
_EASTMONEY_FALLBACK_SECIDS: list[tuple[str, str, str, str]] = [
    ("CSI300", "沪深300", "1.000300", "点"),
    ("BRENT", "布伦特原油", "102.B00Y", "美元/桶"),
    ("XAU", "COMEX 黄金", "101.GC00Y", "美元/盎司"),
    ("DXY", "美元指数 DXY", "100.UDI", "点"),
    ("NDX", "纳斯达克指数", "100.NDX", "点"),
]


def _to_float(raw: str | float | int | None) -> float | None:
    if raw is None:
        return None
    try:
        val = float(str(raw).strip())
        return val if val == val else None
    except (ValueError, TypeError):
        return None


def _sina_etf_code(etf_symbol: str) -> str | None:
    sym = etf_symbol.strip().upper()
    if "." not in sym:
        return None
    code, exch = sym.split(".", 1)
    if not (len(code) == 6 and code.isdigit()):
        return None
    if exch == "SH":
        return f"sh{code}"
    if exch == "SZ":
        return f"sz{code}"
    return None


def parse_sina_quote_fields(
    raw_val: str,
    kind: str,
) -> tuple[float | None, float | None]:
    """Parse price and percentage change from a Sina `hq_str_*` payload string."""
    parts = [p.strip() for p in raw_val.split(",")]
    if len(parts) < 4:
        return None, None

    if kind == "ashare":
        # name, open, prev_close, price, high, low, ...
        prev = _to_float(parts[2])
        price = _to_float(parts[3])
        if (price is None or price <= 0) and prev is not None and prev > 0:
            price = prev
        if price is None or price <= 0:
            return None, None
        pct = ((price - prev) / prev * 100.0) if (prev and prev > 0) else None
        return price, pct

    if kind == "hk":
        # code, name, open, prev_close, high, low, price, chg, pct, ...
        if len(parts) < 9:
            return None, None
        price = _to_float(parts[6])
        prev = _to_float(parts[3])
        pct = _to_float(parts[8])
        if (price is None or price <= 0) and prev and prev > 0:
            price = prev
        if price is None or price <= 0:
            return None, None
        if pct is None and prev and prev > 0:
            pct = (price - prev) / prev * 100.0
        return price, pct

    if kind == "gb":
        # name, price, pct, time, chg, open, high, low, ...
        price = _to_float(parts[1])
        pct = _to_float(parts[2])
        if price is None or price <= 0:
            return None, None
        return price, pct

    if kind == "hf":
        # price, "", bid, ask, high, low, time, prev_settle, open, ...
        if len(parts) < 8:
            return None, None
        price = _to_float(parts[0])
        prev = _to_float(parts[7])
        if price is None or price <= 0:
            return None, None
        pct = ((price - prev) / prev * 100.0) if (prev and prev > 0) else None
        return price, pct

    if kind == "nf":
        # name, time, open, high, low, prev_close, bid, ask, latest, settle, prev_settle, ...
        if len(parts) < 11:
            return None, None
        price = _to_float(parts[8]) or _to_float(parts[6]) or _to_float(parts[2])
        prev = _to_float(parts[10]) or _to_float(parts[5])
        if price is None or price <= 0:
            return None, None
        pct = ((price - prev) / prev * 100.0) if (prev and prev > 0) else None
        return price, pct

    if kind == "fx":
        # time, bid, ask, prev_close, ?, open, high, low, price, name, ...
        if len(parts) < 9:
            return None, None
        price = _to_float(parts[8]) or _to_float(parts[1])
        prev = _to_float(parts[3])
        if price is None or price <= 0:
            return None, None
        pct = ((price - prev) / prev * 100.0) if (prev and prev > 0) else None
        return price, pct

    return None, None


def _fetch_sina_batch(
    codes: list[str],
    timeout_sec: float = 8.0,
) -> dict[str, str]:
    """Fetch a batch of Sina Finance quote strings in a single HTTP request."""
    unique_codes = list(dict.fromkeys(c for c in codes if c))
    if not unique_codes:
        return {}
    out: dict[str, str] = {}
    # Chunk into batches of 50 to keep URL lengths modest
    for start in range(0, len(unique_codes), 50):
        chunk = unique_codes[start : start + 50]
        url = "https://hq.sinajs.cn/list=" + ",".join(chunk)
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 EventRadar/0.3",
                "Referer": "https://finance.sina.com.cn/",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                text = resp.read().decode("gbk", errors="replace")
        except Exception:
            continue
        for line in text.splitlines():
            if "=" not in line:
                continue
            lhs, rhs = line.split("=", 1)
            code = lhs.replace("var hq_str_", "").strip()
            val = rhs.strip().rstrip(";").strip('"')
            if code and val:
                out[code] = val
    return out


def _fetch_yahoo_quote(
    symbol: str,
    timeout_sec: float = 6.0,
) -> tuple[float | None, float | None]:
    encoded = urllib.parse.quote(symbol, safe="")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range=5d&interval=1d"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    results = (payload.get("chart") or {}).get("result") or []
    if not results or not isinstance(results[0], dict):
        return None, None
    meta = results[0].get("meta") or {}
    price = _to_float(meta.get("regularMarketPrice"))
    prev = _to_float(meta.get("chartPreviousClose")) or _to_float(meta.get("previousClose"))
    if price is None or price <= 0:
        return None, None
    # Use last two closes if available for accurate 1-day pct
    closes: list[float] = []
    quotes_arr = ((results[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    for c in quotes_arr:
        fv = _to_float(c)
        if fv is not None and fv > 0:
            closes.append(fv)
    ref_prev = closes[-2] if len(closes) >= 2 else prev
    pct = ((price - ref_prev) / ref_prev * 100.0) if (ref_prev and ref_prev > 0) else None
    return price, pct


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
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) EventRadar/0.3",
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


def _build_etf_specs(sector_map: SectorMap | None = None) -> list[tuple[str, str, str, str, str]]:
    """Build Sina quote specs for all Shenwan 2021 Level-1 sector benchmark ETFs."""
    try:
        smap = sector_map or SectorMap.load()
    except Exception:
        return []
    specs: list[tuple[str, str, str, str, str]] = []
    seen_keys: set[str] = set()
    for sec in smap.sectors:
        if not sec.etf_symbol:
            continue
        sc = _sina_etf_code(sec.etf_symbol)
        if not sc:
            continue
        q_key = f"ETF_{sec.etf_symbol}"
        if q_key in seen_keys:
            continue
        seen_keys.add(q_key)
        specs.append((q_key, f"{sec.name} ETF ({sec.etf_symbol})", sc, "ashare", "元"))
    return specs


def _format_quote_entry(
    key: str,
    label: str,
    price: float,
    pct: float | None,
    unit: str,
    captured: str,
    source: str,
) -> dict[str, Any]:
    decimals = 4 if price < 10 else (2 if price < 10000 else 1)
    return {
        "key": key,
        "label": label,
        "price": round(price, decimals),
        "change_pct": round(pct, 2) if pct is not None else None,
        "unit": unit,
        "as_of": captured,
        "source": source,
    }


def fetch_macro_quotes(
    timeout_sec: float = 8.0,
    sector_map: SectorMap | None = None,
) -> dict[str, dict[str, Any]]:
    """Best-effort multi-source fetch of macro, futures, ETF & tech-chain quotes."""
    captured = now_utc8_iso()
    quotes: dict[str, dict[str, Any]] = {}

    etf_specs = _build_etf_specs(sector_map=sector_map)
    all_sina_specs = [*_SINA_CORE_SPECS, *etf_specs]

    # 1. Primary fast batch via Sina Finance (covers global futures, CN futures, FX, US tech, 31 A-share ETFs)
    sina_payloads = _fetch_sina_batch(
        [spec[2] for spec in all_sina_specs],
        timeout_sec=timeout_sec,
    )
    for key, label, scode, kind, unit in all_sina_specs:
        raw_val = sina_payloads.get(scode)
        if not raw_val:
            continue
        price, pct = parse_sina_quote_fields(raw_val, kind)
        if price is None:
            continue
        quotes[key] = _format_quote_entry(
            key=key,
            label=label,
            price=price,
            pct=pct,
            unit=unit,
            captured=captured,
            source="public_quote",
        )

    # 2. Primary Yahoo Finance rates/volatility (^TNX 10Y US Treasury yield, ^VIX)
    for key, label, yf_sym, unit in _YAHOO_PRIMARY_SPECS:
        try:
            price, pct = _fetch_yahoo_quote(yf_sym, timeout_sec=min(timeout_sec, 6.0))
            if price is not None:
                quotes[key] = _format_quote_entry(
                    key=key,
                    label=label,
                    price=price,
                    pct=pct,
                    unit=unit,
                    captured=captured,
                    source="public_quote",
                )
        except Exception:
            continue

    # 3. Yahoo Finance fallback for any missing core global macro/tech symbols
    for key, label, yf_sym, unit in _YAHOO_FALLBACK_SPECS:
        if key in quotes:
            continue
        try:
            price, pct = _fetch_yahoo_quote(yf_sym, timeout_sec=min(timeout_sec, 6.0))
            if price is not None:
                quotes[key] = _format_quote_entry(
                    key=key,
                    label=label,
                    price=price,
                    pct=pct,
                    unit=unit,
                    captured=captured,
                    source="public_quote",
                )
        except Exception:
            continue

    # 4. Eastmoney final fallback only if any core benchmark is still absent
    for key, label, secid, unit in _EASTMONEY_FALLBACK_SECIDS:
        if key in quotes:
            continue
        try:
            price, pct = _fetch_eastmoney_quote(secid, timeout_sec=min(timeout_sec, 5.0))
            if price is not None:
                quotes[key] = _format_quote_entry(
                    key=key,
                    label=label,
                    price=price,
                    pct=pct,
                    unit=unit,
                    captured=captured,
                    source="public_quote",
                )
        except Exception:
            continue

    return quotes


def write_macro_quotes_snapshot(
    store: JsonlArchiveStore,
    quotes: dict[str, dict[str, Any]],
    merge_existing: bool = True,
) -> Path:
    """Persist derived macro/ETF/chain quotes snapshot to `<data-dir>/views/quotes.json`."""
    merged: dict[str, dict[str, Any]] = {}
    if merge_existing:
        merged.update(load_macro_quotes_snapshot(store))
    merged.update(quotes)

    payload = {
        "updated_at": now_utc8_iso(),
        "count": len(merged),
        "quotes": merged,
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
