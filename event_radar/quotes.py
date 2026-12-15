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
import re
import time
import urllib.parse
import urllib.request
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from event_radar.config import SectorMap
from event_radar.models import UTC_PLUS_8, now_utc8_iso
from event_radar.storage import JsonlArchiveStore

_US_EASTERN = ZoneInfo("America/New_York")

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
    ("CSI500", "中证500", "sh000905", "ashare", "点"),
    ("CSI1000", "中证1000", "sh000852", "ashare", "点"),
    ("CSI2000", "中证2000 ETF", "sh563300", "ashare", "元"),
    ("SHCOMP", "上证指数", "sh000001", "ashare", "点"),
    ("CYB", "创业板指", "sz399006", "ashare", "点"),
    ("STAR50", "科创50", "sh000688", "ashare", "点"),
    ("HSI", "恒生指数", "hkHSI", "hk", "点"),
    ("DR007", "十年国债 ETF", "sh511260", "ashare", "元"),
    ("CN10Y_ETF", "十年国债 ETF", "sh511260", "ashare", "元"),
    ("GEO_RISK", "军工 ETF (地缘代理)", "sh512660", "ashare", "元"),
    ("INFRA", "基建 ETF", "sh516970", "ashare", "元"),
    ("NEV", "新能源 ETF", "sh516160", "ashare", "元"),
    ("CPI", "消费 ETF", "sz159928", "ashare", "元"),
    ("CHEM_IDX", "化工 ETF", "sz159870", "ashare", "元"),
    # ---- China Domestic Futures (Energy / Chemicals / Metals / Shipping / Building Materials) ----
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
    ("GLASS_FUT", "玻璃连续", "nf_FG0", "nf", "元/吨"),
    ("SODA_FUT", "纯碱连续", "nf_SA0", "nf", "元/吨"),
    ("RB_FUT", "螺纹钢连续", "nf_RB0", "nf", "元/吨"),
    ("PS_FUT", "多晶硅连续", "nf_PS0", "nf", "元/吨"),
    ("AG_FUT", "沪银连续", "nf_AG0", "nf", "元/千克"),
    ("I_FUT", "铁矿石连续", "nf_I0", "nf", "元/吨"),
    ("EG_FUT", "乙二醇连续", "nf_EG0", "nf", "元/吨"),
    ("MA_FUT", "甲醇连续", "nf_MA0", "nf", "元/吨"),
    # ---- Additional Domestic Macro Hub Anchors ----
    ("BANK_ETF", "银行 ETF", "sh512800", "ashare", "元"),
    ("MED_ETF", "医药 ETF", "sh512010", "ashare", "元"),
    ("ELEC_ETF", "电子 ETF", "sz159997", "ashare", "元"),
    ("MECH_ETF", "机械 ETF", "sz159886", "ashare", "元"),
    ("HSTECH", "恒生科技 ETF", "sh513180", "ashare", "元"),
    # ---- US Sector ETFs, Broad Size Benchmarks & Fixed Income (Dual-Market Right Column) ----
    ("US_SPY", "标普500 ETF (SPY)", "gb_spy", "gb", "美元"),
    ("US_QQQ", "纳指100 ETF (QQQ)", "gb_qqq", "gb", "美元"),
    ("US_IWM", "罗素2000 ETF (IWM)", "gb_iwm", "gb", "美元"),
    ("US_SMH", "美股半导体 ETF (SMH)", "gb_smh", "gb", "美元"),
    ("US_XLK", "美股科技 ETF (XLK)", "gb_xlk", "gb", "美元"),
    ("US_XLE", "美股能源 ETF (XLE)", "gb_xle", "gb", "美元"),
    ("US_XLF", "美股金融 ETF (XLF)", "gb_xlf", "gb", "美元"),
    ("US_XLI", "美股工业 ETF (XLI)", "gb_xli", "gb", "美元"),
    ("US_XLV", "美股医疗 ETF (XLV)", "gb_xlv", "gb", "美元"),
    ("US_XLY", "美股消费 ETF (XLY)", "gb_xly", "gb", "美元"),
    ("US_TLT", "20Y+长债 ETF (TLT)", "gb_tlt", "gb", "美元"),
    ("US_XBI", "生物科技 ETF (XBI)", "gb_xbi", "gb", "美元"),
    # ---- China Overnight Pricing Anchors (A50 Futures & US-Listed China ETFs for Pre-Open Forecasting) ----
    ("A50_FUT", "富时中国A50期货", "hf_CHA50CFD", "hf", "点"),
    ("US_ASHR", "沪深300海外ETF (ASHR)", "gb_ashr", "gb", "美元"),
    ("US_FXI", "中国大盘ETF (FXI)", "gb_fxi", "gb", "美元"),
    ("US_KWEB", "中概互联ETF (KWEB)", "gb_kweb", "gb", "美元"),
    ("US_MCHI", "MSCI中国ETF (MCHI)", "gb_mchi", "gb", "美元"),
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
    ("AMZN", "Amazon (AMZN)", "gb_amzn", "gb", "美元"),
    ("ORCL", "Oracle (ORCL)", "gb_orcl", "gb", "美元"),
    ("ANET", "Arista (ANET)", "gb_anet", "gb", "美元"),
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
    ("SPX", "标普500", "^GSPC", "点"),
    ("SOX", "费城半导体 SOX", "^SOX", "点"),
    ("SEMI", "费城半导体 SOX", "^SOX", "点"),
    ("US_SPY", "标普500 ETF (SPY)", "SPY", "美元"),
    ("US_QQQ", "纳指100 ETF (QQQ)", "QQQ", "美元"),
    ("US_IWM", "罗素2000 ETF (IWM)", "IWM", "美元"),
    ("US_SMH", "美股半导体 ETF (SMH)", "SMH", "美元"),
    ("US_XLK", "美股科技 ETF (XLK)", "XLK", "美元"),
    ("US_XLE", "美股能源 ETF (XLE)", "XLE", "美元"),
    ("US_XLF", "美股金融 ETF (XLF)", "XLF", "美元"),
    ("US_XLI", "美股工业 ETF (XLI)", "XLI", "美元"),
    ("US_XLV", "美股医疗 ETF (XLV)", "XLV", "美元"),
    ("US_XLY", "美股消费 ETF (XLY)", "XLY", "美元"),
    ("US_TLT", "20Y+长债 ETF (TLT)", "TLT", "美元"),
    ("US_XBI", "生物科技 ETF (XBI)", "XBI", "美元"),
    ("US_ASHR", "沪深300海外ETF (ASHR)", "ASHR", "美元"),
    ("US_FXI", "中国大盘ETF (FXI)", "FXI", "美元"),
    ("US_KWEB", "中概互联ETF (KWEB)", "KWEB", "美元"),
    ("US_MCHI", "MSCI中国ETF (MCHI)", "MCHI", "美元"),
    ("NVDA", "NVIDIA (NVDA)", "NVDA", "美元"),
    ("TSM", "台积电 (TSM)", "TSM", "美元"),
    ("ASML", "ASML", "ASML", "美元"),
    ("AMZN", "Amazon (AMZN)", "AMZN", "美元"),
    ("ORCL", "Oracle (ORCL)", "ORCL", "美元"),
    ("ANET", "Arista (ANET)", "ANET", "美元"),
    ("CSI300", "沪深300", "000300.SS", "点"),
    ("CSI500", "中证500", "000905.SS", "点"),
    ("CSI1000", "中证1000", "000852.SS", "点"),
    ("CSI2000", "中证2000 ETF", "563300.SS", "元"),
]

# Eastmoney final fallback for A-share / macro indices
_EASTMONEY_FALLBACK_SECIDS: list[tuple[str, str, str, str]] = [
    ("CSI300", "沪深300", "1.000300", "点"),
    ("CSI500", "中证500", "1.000905", "点"),
    ("CSI1000", "中证1000", "1.000852", "点"),
    ("CSI2000", "中证2000 ETF", "1.563300", "元"),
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


def parse_sina_quote_ohlc(raw_val: str, kind: str) -> dict[str, float]:
    """Extract optional intraday open/high/low values from a Sina `hq_str_*` string."""
    parts = [p.strip() for p in raw_val.split(",")]
    o = h = lo = None
    if kind == "ashare" and len(parts) >= 6:
        o, h, lo = _to_float(parts[1]), _to_float(parts[4]), _to_float(parts[5])
    elif kind == "hk" and len(parts) >= 6:
        o, h, lo = _to_float(parts[2]), _to_float(parts[4]), _to_float(parts[5])
    elif kind == "gb" and len(parts) >= 8:
        o, h, lo = _to_float(parts[5]), _to_float(parts[6]), _to_float(parts[7])
    elif kind == "nf" and len(parts) >= 5:
        o, h, lo = _to_float(parts[2]), _to_float(parts[3]), _to_float(parts[4])
    elif kind == "fx" and len(parts) >= 8:
        o, h, lo = _to_float(parts[5]), _to_float(parts[6]), _to_float(parts[7])

    out: dict[str, float] = {}
    if o is not None and o > 0:
        out["open"] = o
    if h is not None and h > 0:
        out["high"] = h
    if lo is not None and lo > 0:
        out["low"] = lo
    return out


_QUOTE_DATE_TOKEN_RE = re.compile(r"^(\d{4})[-/](\d{2})[-/](\d{2})(?:\b|\s|$)")
_QUOTE_DT_TOKEN_RE = re.compile(r"^(\d{4})[-/](\d{2})[-/](\d{2})\s+(\d{2}):(\d{2})(?::(\d{2}))?")
_US_MON_DAY_RE = re.compile(r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{1,2})\b", re.IGNORECASE)
_MON_MAP: dict[str, int] = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _extract_iso_date_token(raw: str) -> str:
    m = _QUOTE_DATE_TOKEN_RE.match(str(raw or "").strip())
    if not m:
        return ""
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"


def _parse_sina_gb_us_trade_date(parts: list[str]) -> str:
    """Resolve true US regular-session trading date (America/New_York) from a Sina `gb_*` payload.

    Sina `parts[3]` is a Beijing-time refresh timestamp (e.g. `2026-12-15 15:48:24` on Tuesday afternoon
    before US Tuesday opens!), while `parts[25]` carries the authoritative US regular close stamp
    (e.g. `Dec 14 04:00PM EST`) and `parts[29]` carries the year (`2026`).
    """
    ref_year: int | None = None
    ref_month: int | None = None
    if len(parts) > 29 and parts[29].isdigit() and len(parts[29]) == 4:
        ref_year = int(parts[29])
    if len(parts) > 3:
        m3 = _QUOTE_DATE_TOKEN_RE.match(parts[3].strip())
        if m3:
            ref_year = ref_year or int(m3.group(1))
            ref_month = int(m3.group(2))

    # 1. Authoritative regular-session US close timestamp in parts[25]
    if len(parts) > 25 and parts[25]:
        m_md = _US_MON_DAY_RE.match(parts[25].strip())
        if m_md and ref_year is not None:
            mon = _MON_MAP[m_md.group(1).lower()]
            day = int(m_md.group(2))
            yr = ref_year
            # Handle Jan 1 Beijing poll showing Dec 31 US close
            if ref_month == 1 and mon == 12:
                yr -= 1
            elif ref_month == 12 and mon == 1:
                yr += 1
            try:
                return datetime(yr, mon, day).strftime("%Y-%m-%d")
            except ValueError:
                pass

    # 2. Fallback for full-length real Sina gb payloads lacking parts[25]: convert Beijing timestamp in parts[3] to ET
    if len(parts) >= 20:
        m_dt = _QUOTE_DT_TOKEN_RE.match(parts[3].strip())
        if m_dt:
            try:
                cn_dt = datetime(
                    int(m_dt.group(1)),
                    int(m_dt.group(2)),
                    int(m_dt.group(3)),
                    int(m_dt.group(4)),
                    int(m_dt.group(5)),
                    int(m_dt.group(6) or 0),
                    tzinfo=UTC_PLUS_8,
                )
                us_dt = cn_dt.astimezone(_US_EASTERN)
                d_us = us_dt.date()
                # Before US regular open (09:30 ET), the quote still reflects the previous US trading session
                if us_dt.time() < dt_time(9, 30):
                    d_us -= timedelta(days=1)
                while d_us.weekday() >= 5:
                    d_us -= timedelta(days=1)
                return d_us.isoformat()
            except ValueError:
                pass
    return ""


def parse_sina_quote_trade_date(raw_val: str, kind: str) -> str:
    """Extract the real exchange trading date (YYYY-MM-DD) embedded in a Sina `hq_str_*` payload."""
    parts = [p.strip() for p in raw_val.split(",")]
    if kind == "gb":
        gb_date = _parse_sina_gb_us_trade_date(parts)
        if gb_date:
            return gb_date
    preferred_indices: dict[str, tuple[int, ...]] = {
        "ashare": (30,),
        "hk": (17,),
        "gb": (3,),
        "hf": (12,),
        "nf": (17,),
        "fx": (17, 16),
    }
    for idx in preferred_indices.get(kind, ()):
        if idx < len(parts):
            d_str = _extract_iso_date_token(parts[idx])
            if d_str:
                return d_str
    for token in parts:
        d_str = _extract_iso_date_token(token)
        if d_str:
            return d_str
    return ""


def _is_weekend_date(d_str: str) -> bool:
    try:
        return datetime.strptime(d_str[:10], "%Y-%m-%d").weekday() >= 5
    except ValueError:
        return False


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


def _fetch_yahoo_quote_with_date(
    symbol: str,
    timeout_sec: float = 6.0,
) -> tuple[float | None, float | None, str]:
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
        return None, None, ""
    meta = results[0].get("meta") or {}
    price = _to_float(meta.get("regularMarketPrice"))
    prev = _to_float(meta.get("chartPreviousClose")) or _to_float(meta.get("previousClose"))
    if price is None or price <= 0:
        return None, None, ""
    # Extract authoritative exchange trading date from regularMarketTime
    trade_date = ""
    mkt_ts = meta.get("regularMarketTime")
    if isinstance(mkt_ts, (int, float)) and mkt_ts > 0:
        tz_name = str(meta.get("exchangeTimezoneName") or "").strip()
        try:
            tz_obj = ZoneInfo(tz_name) if tz_name else _US_EASTERN
        except Exception:
            tz_obj = _US_EASTERN
        trade_date = datetime.fromtimestamp(float(mkt_ts), tz=UTC).astimezone(tz_obj).strftime("%Y-%m-%d")
    # Use last two closes if available for accurate 1-day pct
    closes: list[float] = []
    quotes_arr = ((results[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    for c in quotes_arr:
        fv = _to_float(c)
        if fv is not None and fv > 0:
            closes.append(fv)
    ref_prev = closes[-2] if len(closes) >= 2 else prev
    pct = ((price - ref_prev) / ref_prev * 100.0) if (ref_prev and ref_prev > 0) else None
    return price, pct, trade_date


def _fetch_yahoo_quote(
    symbol: str,
    timeout_sec: float = 6.0,
) -> tuple[float | None, float | None]:
    price, pct, _ = _fetch_yahoo_quote_with_date(symbol, timeout_sec=timeout_sec)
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


_EXTRA_THEMATIC_ETF_SPECS: tuple[tuple[str, str, str], ...] = (
    ("512480.SH", "半导体ETF", "sh512480"),
    ("512000.SH", "券商ETF", "sh512000"),
    ("159928.SZ", "消费ETF", "sz159928"),
    ("518880.SH", "黄金ETF", "sh518880"),
    ("513100.SH", "纳指ETF", "sh513100"),
    ("513180.SH", "恒生科技ETF", "sh513180"),
    ("513500.SH", "标普500ETF", "sh513500"),
    ("511260.SH", "十年国债ETF", "sh511260"),
)

_EXTRA_ETF_NAME_MAP: dict[str, str] = {sym: name for sym, name, _ in _EXTRA_THEMATIC_ETF_SPECS}

# Core A-share supply-chain leader benchmarks paired with rules/supply_chain_entities.toml
_A_SHARE_CHAIN_STOCK_SPECS: list[tuple[str, str, str, str, str]] = [
    ("STK_601138.SH", "工业富联 (601138.SH)", "sh601138", "ashare", "元"),
    ("STK_688981.SH", "中芯国际 (688981.SH)", "sh688981", "ashare", "元"),
    ("STK_300308.SZ", "中际旭创 (300308.SZ)", "sz300308", "ashare", "元"),
    ("STK_300502.SZ", "新易盛 (300502.SZ)", "sz300502", "ashare", "元"),
    ("STK_300394.SZ", "天孚通信 (300394.SZ)", "sz300394", "ashare", "元"),
    ("STK_002463.SZ", "沪电股份 (002463.SZ)", "sz002463", "ashare", "元"),
    ("STK_300476.SZ", "胜宏科技 (300476.SZ)", "sz300476", "ashare", "元"),
    ("STK_600183.SH", "生益科技 (600183.SH)", "sh600183", "ashare", "元"),
    ("STK_002837.SZ", "英维克 (002837.SZ)", "sz002837", "ashare", "元"),
    ("STK_002475.SZ", "立讯精密 (002475.SZ)", "sz002475", "ashare", "元"),
    ("STK_002371.SZ", "北方华创 (002371.SZ)", "sz002371", "ashare", "元"),
    ("STK_688012.SH", "中微公司 (688012.SH)", "sh688012", "ashare", "元"),
    ("STK_000977.SZ", "浪潮信息 (000977.SZ)", "sz000977", "ashare", "元"),
    ("STK_002130.SZ", "沃尔核材 (002130.SZ)", "sz002130", "ashare", "元"),
    ("STK_600584.SH", "长电科技 (600584.SH)", "sh600584", "ashare", "元"),
    ("STK_002156.SZ", "通富微电 (002156.SZ)", "sz002156", "ashare", "元"),
    ("STK_688256.SH", "寒武纪 (688256.SH)", "sh688256", "ashare", "元"),
    ("STK_688041.SH", "海光信息 (688041.SH)", "sh688041", "ashare", "元"),
    ("STK_603986.SH", "兆易创新 (603986.SH)", "sh603986", "ashare", "元"),
    ("STK_688008.SH", "澜起科技 (688008.SH)", "sh688008", "ashare", "元"),
    ("STK_300750.SZ", "宁德时代 (300750.SZ)", "sz300750", "ashare", "元"),
    ("STK_600938.SH", "中国海油 (600938.SH)", "sh600938", "ashare", "元"),
    ("STK_601899.SH", "紫金矿业 (601899.SH)", "sh601899", "ashare", "元"),
    ("STK_601919.SH", "中远海控 (601919.SH)", "sh601919", "ashare", "元"),
    ("STK_300454.SZ", "深信服 (300454.SZ)", "sz300454", "ashare", "元"),
    ("STK_688561.SH", "奇安信 (688561.SH)", "sh688561", "ashare", "元"),
    ("STK_002439.SZ", "启明星辰 (002439.SZ)", "sz002439", "ashare", "元"),
]


def resolve_etf_info(
    etf_symbol: str,
    sector_map: SectorMap | None = None,
) -> tuple[str, bool]:
    """Return ``(real_etf_name, is_proxy)`` for any A-share ETF symbol in rules."""
    sym = etf_symbol.strip().upper()
    if not sym:
        return "", False
    try:
        smap = sector_map or SectorMap.load()
        sec = smap.by_etf.get(sym)
        if sec is not None and sec.etf_name:
            return sec.etf_name, sec.etf_is_proxy
    except Exception:
        pass
    if sym in _EXTRA_ETF_NAME_MAP:
        return _EXTRA_ETF_NAME_MAP[sym], False
    return "", False


def _build_etf_specs(sector_map: SectorMap | None = None) -> list[tuple[str, str, str, str, str]]:
    """Build Sina quote specs for all sector benchmark ETFs using verified real official ETF names."""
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
        real_name = sec.etf_name or f"{sec.name}ETF"
        specs.append((q_key, f"{real_name} ({sec.etf_symbol})", sc, "ashare", "元"))
    for sym, real_name, sc in _EXTRA_THEMATIC_ETF_SPECS:
        q_key = f"ETF_{sym}"
        if q_key in seen_keys:
            continue
        seen_keys.add(q_key)
        specs.append((q_key, f"{real_name} ({sym})", sc, "ashare", "元"))
    return specs


def _format_quote_entry(
    key: str,
    label: str,
    price: float,
    pct: float | None,
    unit: str,
    captured: str,
    source: str,
    ohlc: dict[str, float] | None = None,
    trade_date: str = "",
) -> dict[str, Any]:
    decimals = 4 if price < 10 else (2 if price < 10000 else 1)
    entry: dict[str, Any] = {
        "key": key,
        "label": label,
        "price": round(price, decimals),
        "change_pct": round(pct, 2) if pct is not None else None,
        "unit": unit,
        "as_of": captured,
        "source": source,
    }
    if trade_date and _ISO_DATE_RE.match(trade_date):
        entry["trade_date"] = trade_date
    if ohlc:
        for k in ("open", "high", "low"):
            v = ohlc.get(k)
            if v is not None and v > 0:
                entry[k] = round(v, decimals)
    return entry


def fetch_macro_quotes(
    timeout_sec: float = 8.0,
    sector_map: SectorMap | None = None,
) -> dict[str, dict[str, Any]]:
    """Best-effort multi-source fetch of macro, futures, ETF & tech-chain quotes."""
    captured = now_utc8_iso()
    quotes: dict[str, dict[str, Any]] = {}

    etf_specs = _build_etf_specs(sector_map=sector_map)
    all_sina_specs = [*_SINA_CORE_SPECS, *etf_specs, *_A_SHARE_CHAIN_STOCK_SPECS]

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
            ohlc=parse_sina_quote_ohlc(raw_val, kind),
            trade_date=parse_sina_quote_trade_date(raw_val, kind),
        )

    # 2. Primary Yahoo Finance rates/volatility (^TNX 10Y US Treasury yield, ^VIX)
    for key, label, yf_sym, unit in _YAHOO_PRIMARY_SPECS:
        try:
            price, pct, tdate = _fetch_yahoo_quote_with_date(yf_sym, timeout_sec=min(timeout_sec, 6.0))
            if price is not None:
                quotes[key] = _format_quote_entry(
                    key=key,
                    label=label,
                    price=price,
                    pct=pct,
                    unit=unit,
                    captured=captured,
                    source="public_quote",
                    trade_date=tdate,
                )
        except Exception:
            continue

    # 3. Yahoo Finance fallback for any missing core global macro/tech symbols
    for key, label, yf_sym, unit in _YAHOO_FALLBACK_SPECS:
        if key in quotes:
            continue
        try:
            price, pct, tdate = _fetch_yahoo_quote_with_date(yf_sym, timeout_sec=min(timeout_sec, 6.0))
            if price is not None:
                quotes[key] = _format_quote_entry(
                    key=key,
                    label=label,
                    price=price,
                    pct=pct,
                    unit=unit,
                    captured=captured,
                    source="public_quote",
                    trade_date=tdate,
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


# ============================================================================
# Historical Daily OHLC Engine (Zero-API-Key, Pure-Stdlib -> views/price_history.json)
# ============================================================================

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SINA_US_INDEX_MAP = {
    "gb_ixic": ".ixic",
    "gb_inx": ".inx",
    "gb_sox": ".sox",
}
_YAHOO_HISTORY_SPECS: dict[str, str] = {
    "US10Y": "^TNX",
    "VIX": "^VIX",
}


def _round_price(val: float) -> float:
    decimals = 4 if val < 10 else (2 if val < 10000 else 1)
    return round(val, decimals)


def _normalize_ohlc_bars(
    raw_bars: list[dict[str, Any]],
    max_days: int = 180,
    drop_weekends: bool = True,
) -> list[dict[str, Any]]:
    """Validate, deduplicate by date, prune synthetic weekend bars, enforce OHLC invariants, and sort ascending."""
    by_date: dict[str, dict[str, Any]] = {}
    for row in raw_bars:
        if not isinstance(row, dict):
            continue
        d_raw = str(row.get("d") or "").strip()[:10]
        if not _ISO_DATE_RE.match(d_raw):
            continue
        if drop_weekends and _is_weekend_date(d_raw):
            continue
        c = _to_float(row.get("c"))
        if c is None or c <= 0:
            continue
        o = _to_float(row.get("o"))
        h = _to_float(row.get("h"))
        lo = _to_float(row.get("l"))
        o_val = o if (o is not None and o > 0) else c
        h_val = h if (h is not None and h > 0) else max(o_val, c)
        l_val = lo if (lo is not None and lo > 0) else min(o_val, c)
        high = max(o_val, h_val, l_val, c)
        low = min(o_val, h_val, l_val, c)
        by_date[d_raw] = {
            "d": d_raw,
            "o": _round_price(o_val),
            "h": _round_price(high),
            "l": _round_price(low),
            "c": _round_price(c),
        }
    ordered = [by_date[k] for k in sorted(by_date.keys())]
    return ordered[-max_days:] if max_days > 0 else ordered


def _extract_json_array(raw_text: str) -> list[dict[str, Any]]:
    start = raw_text.find("[")
    end = raw_text.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        parsed = json.loads(raw_text[start : end + 1])
    except Exception:
        return []
    return parsed if isinstance(parsed, list) else []


def parse_sina_global_futures_kline(raw_text: str, max_days: int = 180) -> list[dict[str, Any]]:
    """Parse Sina `GlobalFuturesService.getGlobalFuturesDailyKLine` JSONP payload."""
    rows = _extract_json_array(raw_text)
    bars = [
        {
            "d": r.get("date"),
            "o": r.get("open"),
            "h": r.get("high"),
            "l": r.get("low"),
            "c": r.get("close"),
        }
        for r in rows
        if isinstance(r, dict)
    ]
    return _normalize_ohlc_bars(bars, max_days=max_days)


def parse_sina_inner_futures_kline(raw_text: str, max_days: int = 180) -> list[dict[str, Any]]:
    """Parse Sina `InnerFuturesNewService.getDailyKLine` JSONP payload."""
    rows = _extract_json_array(raw_text)
    bars = [
        {
            "d": r.get("d"),
            "o": r.get("o"),
            "h": r.get("h"),
            "l": r.get("l"),
            "c": r.get("c"),
        }
        for r in rows
        if isinstance(r, dict)
    ]
    return _normalize_ohlc_bars(bars, max_days=max_days)


def parse_sina_us_kline(raw_text: str, max_days: int = 180) -> list[dict[str, Any]]:
    """Parse Sina `US_MinKService.getDailyK` JSONP payload."""
    rows = _extract_json_array(raw_text)
    bars = [
        {
            "d": r.get("d"),
            "o": r.get("o"),
            "h": r.get("h"),
            "l": r.get("l"),
            "c": r.get("c"),
        }
        for r in rows
        if isinstance(r, dict)
    ]
    return _normalize_ohlc_bars(bars, max_days=max_days)


def parse_sina_fx_kline(raw_text: str, max_days: int = 180) -> list[dict[str, Any]]:
    """Parse Sina `NewForexService.getDayKLine` payload (`date,open,low,high,close|...`)."""
    m = re.search(r'"([^"]+)"', raw_text)
    if not m:
        return []
    bars: list[dict[str, Any]] = []
    for chunk in m.group(1).split("|"):
        parts = [p.strip() for p in chunk.split(",") if p.strip()]
        if len(parts) < 5:
            continue
        # Sina Forex K-line column order is: date, open, low, high, close
        bars.append(
            {
                "d": parts[0],
                "o": parts[1],
                "l": parts[2],
                "h": parts[3],
                "c": parts[4],
            }
        )
    return _normalize_ohlc_bars(bars, max_days=max_days)


def parse_sina_cn_kline(raw_text: str, max_days: int = 180) -> list[dict[str, Any]]:
    """Parse Sina `CN_MarketDataService.getKLineData` JSONP payload."""
    rows = _extract_json_array(raw_text)
    bars = [
        {
            "d": r.get("day"),
            "o": r.get("open"),
            "h": r.get("high"),
            "l": r.get("low"),
            "c": r.get("close"),
        }
        for r in rows
        if isinstance(r, dict)
    ]
    return _normalize_ohlc_bars(bars, max_days=max_days)


def parse_yahoo_chart_kline(payload: dict[str, Any], max_days: int = 180) -> list[dict[str, Any]]:
    """Parse Yahoo Finance v8 chart JSON payload into daily OHLC bars."""
    results = (payload.get("chart") or {}).get("result") or []
    if not results or not isinstance(results[0], dict):
        return []
    res = results[0]
    timestamps = res.get("timestamp") or []
    quotes_list = (res.get("indicators") or {}).get("quote") or []
    if not timestamps or not quotes_list or not isinstance(quotes_list[0], dict):
        return []
    q = quotes_list[0]
    opens = q.get("open") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []

    bars: list[dict[str, Any]] = []
    for idx, ts in enumerate(timestamps):
        if not isinstance(ts, (int, float)):
            continue
        # Use US/UTC market date (UTC-5 offset aligns US close to its trading calendar date cleanly)
        d_str = datetime.fromtimestamp(float(ts), tz=UTC).astimezone(
            datetime.now(UTC).tzinfo
        )
        # Shift by -5h so US trading sessions don't spill onto next UTC date
        d_label = (d_str - timedelta(hours=5)).strftime("%Y-%m-%d")
        c_val = closes[idx] if idx < len(closes) else None
        if c_val is None:
            continue
        bars.append(
            {
                "d": d_label,
                "o": opens[idx] if idx < len(opens) else c_val,
                "h": highs[idx] if idx < len(highs) else c_val,
                "l": lows[idx] if idx < len(lows) else c_val,
                "c": c_val,
            }
        )
    return _normalize_ohlc_bars(bars, max_days=max_days)


def _http_get_text(url: str, timeout_sec: float = 8.0, referer: str = "https://finance.sina.com.cn/") -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 EventRadar/0.4",
            "Referer": referer,
            "Accept": "*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _sina_history_spec_map(sector_map: SectorMap | None = None) -> dict[str, tuple[str, str]]:
    """Derive daily K-line provider + symbol mapping from core, sector ETF, and chain stock specs."""
    mapping: dict[str, tuple[str, str]] = {}
    all_specs = [
        *_SINA_CORE_SPECS,
        *_build_etf_specs(sector_map=sector_map),
        *_A_SHARE_CHAIN_STOCK_SPECS,
    ]
    for key, _label, scode, kind, _unit in all_specs:
        if kind == "hf" and scode.startswith("hf_"):
            mapping[key] = ("sina_hf", scode[3:])
        elif kind == "nf" and scode.startswith("nf_"):
            mapping[key] = ("sina_nf", scode[3:])
        elif kind == "fx":
            mapping[key] = ("sina_fx", scode)
        elif kind == "gb":
            sym = _SINA_US_INDEX_MAP.get(scode, scode[3:] if scode.startswith("gb_") else scode)
            mapping[key] = ("sina_us", sym)
        elif kind == "ashare":
            mapping[key] = ("sina_cn", scode)
    return mapping


def _default_macro_quote_keys() -> list[str]:
    return list(dict.fromkeys([spec[0] for spec in _SINA_CORE_SPECS] + list(_YAHOO_HISTORY_SPECS.keys())))


def _default_history_quote_keys(sector_map: SectorMap | None = None) -> list[str]:
    """Return all quote keys tracked for World Macro + Dual-Market ETFs + 31 SW Sector ETFs + chain leaders."""
    base_keys = _default_macro_quote_keys()
    etf_keys = [spec[0] for spec in _build_etf_specs(sector_map=sector_map)]
    stock_keys = [spec[0] for spec in _A_SHARE_CHAIN_STOCK_SPECS]
    core_macro_tech = [
        "CSI300",
        "CSI500",
        "CSI1000",
        "CSI2000",
        "SHCOMP",
        "CYB",
        "STAR50",
        "HSI",
        "HSTECH",
        "NDX",
        "SPX",
        "SOX",
        "VIX",
        "US10Y",
        "USDCNH",
        "DXY",
        "US_SPY",
        "US_QQQ",
        "US_IWM",
        "US_SMH",
        "US_XLK",
        "US_XLE",
        "US_XLF",
        "US_XLI",
        "US_XLV",
        "US_XLY",
        "US_TLT",
        "US_XBI",
        "A50_FUT",
        "US_ASHR",
        "US_FXI",
        "US_KWEB",
        "US_MCHI",
        "NVDA",
        "TSM",
        "ASML",
        "AVGO",
        "AMD",
        "MU",
        "VRT",
        "SMCI",
        "MSFT",
        "META",
        "GOOGL",
        "AAPL",
        "TSLA",
        "AMZN",
        "ORCL",
        "ANET",
    ]
    return list(dict.fromkeys([*base_keys, *core_macro_tech, *etf_keys, *stock_keys]))


def _is_cloned_ohlc_bar(prev_bar: dict[str, Any], new_bar: dict[str, Any]) -> bool:
    """Detect stale holiday/pre-open quote cloning previous session OHLC (tolerant to 1-bp rounding noise)."""
    try:
        po, ph, pl, pc = float(prev_bar["o"]), float(prev_bar["h"]), float(prev_bar["l"]), float(prev_bar["c"])
        no, nh, nl, nc = float(new_bar["o"]), float(new_bar["h"]), float(new_bar["l"]), float(new_bar["c"])
    except (KeyError, TypeError, ValueError):
        return False
    ref = max(abs(pc), 1.0)
    tol = max(1e-4, ref * 1e-4)
    return abs(no - po) <= tol and abs(nh - ph) <= tol and abs(nl - pl) <= tol and abs(nc - pc) <= tol


def _fetch_one_sina_history(
    key: str,
    provider: str,
    symbol: str,
    days: int,
    timeout_sec: float,
) -> tuple[str, list[dict[str, Any]]]:
    try:
        if provider == "sina_hf":
            url = (
                "https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_k=/"
                f"GlobalFuturesService.getGlobalFuturesDailyKLine?symbol={urllib.parse.quote(symbol)}"
            )
            return key, parse_sina_global_futures_kline(_http_get_text(url, timeout_sec), max_days=days)
        if provider == "sina_nf":
            url = (
                "https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_k=/"
                f"InnerFuturesNewService.getDailyKLine?symbol={urllib.parse.quote(symbol)}"
            )
            return key, parse_sina_inner_futures_kline(_http_get_text(url, timeout_sec), max_days=days)
        if provider == "sina_us":
            url = (
                "https://stock.finance.sina.com.cn/usstock/api/jsonp_v2.php/var%20_k=/"
                f"US_MinKService.getDailyK?symbol={urllib.parse.quote(symbol)}"
            )
            return key, parse_sina_us_kline(_http_get_text(url, timeout_sec), max_days=days)
        if provider == "sina_fx":
            url = (
                "https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/var%20_k=/"
                f"NewForexService.getDayKLine?symbol={urllib.parse.quote(symbol)}"
            )
            return key, parse_sina_fx_kline(_http_get_text(url, timeout_sec), max_days=days)
        if provider == "sina_cn":
            url = (
                "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_k=/"
                f"CN_MarketDataService.getKLineData?symbol={urllib.parse.quote(symbol)}&scale=240&ma=no&datalen={days}"
            )
            return key, parse_sina_cn_kline(_http_get_text(url, timeout_sec), max_days=days)
    except Exception:
        return key, []
    return key, []


def fetch_price_history(
    keys: Iterable[str] | None = None,
    days: int = 180,
    timeout_sec: float = 8.0,
) -> dict[str, list[dict[str, Any]]]:
    """Fetch up to `days` trading days of daily OHLC history for Price Wall, sector ETFs, and chain benchmarks."""
    target_keys = list(dict.fromkeys(keys)) if keys is not None else _default_history_quote_keys()
    sina_specs = _sina_history_spec_map()
    out: dict[str, list[dict[str, Any]]] = {}

    sina_jobs: list[tuple[str, str, str]] = []
    yahoo_jobs: list[tuple[str, str]] = []
    for k in target_keys:
        if k in sina_specs:
            prov, sym = sina_specs[k]
            sina_jobs.append((k, prov, sym))
        elif k in _YAHOO_HISTORY_SPECS:
            yahoo_jobs.append((k, _YAHOO_HISTORY_SPECS[k]))

    if sina_jobs:
        workers = min(8, len(sina_jobs))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(_fetch_one_sina_history, k, prov, sym, days, timeout_sec)
                for k, prov, sym in sina_jobs
            ]
            for fut in futs:
                try:
                    k, bars = fut.result()
                    if bars:
                        out[k] = bars
                except Exception:
                    continue

    # Run gentle sequential Yahoo v8 history requests strictly for US10Y & VIX (prevents 429s)
    for idx, (k, yf_sym) in enumerate(yahoo_jobs):
        if idx > 0:
            time.sleep(0.35)
        try:
            encoded = urllib.parse.quote(yf_sym, safe="")
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range=6mo&interval=1d"
            raw = _http_get_text(url, timeout_sec=min(timeout_sec, 6.0), referer="https://finance.yahoo.com/")
            bars = parse_yahoo_chart_kline(json.loads(raw), max_days=days)
            if bars:
                out[k] = bars
        except Exception:
            continue

    return out


def merge_live_quotes_into_history(
    history_map: dict[str, list[dict[str, Any]]],
    live_quotes: dict[str, dict[str, Any]],
    max_days: int = 180,
) -> dict[str, list[dict[str, Any]]]:
    """Ensure each item's latest daily OHLC bar reflects its newest live quote snapshot without synthesizing weekend/holiday bars."""
    merged: dict[str, list[dict[str, Any]]] = {
        k: _normalize_ohlc_bars(v, max_days=max_days, drop_weekends=True)
        for k, v in history_map.items()
        if isinstance(v, list)
    }
    for k, q in live_quotes.items():
        if not isinstance(q, dict):
            continue
        price = _to_float(q.get("price"))
        trade_date = str(q.get("trade_date") or "").strip()[:10]
        as_of = str(q.get("as_of") or "").strip()[:10]
        bar_date = trade_date if _ISO_DATE_RE.match(trade_date) else as_of
        if price is None or price <= 0 or not _ISO_DATE_RE.match(bar_date) or _is_weekend_date(bar_date):
            continue
        bars = merged.get(k, [])
        q_open = _to_float(q.get("open"))
        q_high = _to_float(q.get("high"))
        q_low = _to_float(q.get("low"))
        if bars and bars[-1]["d"] == bar_date:
            last = dict(bars[-1])
            if q_open is not None and q_open > 0:
                last["o"] = _round_price(q_open)
            if (
                q_open is not None
                and q_open > 0
                and q_high is not None
                and q_high > 0
                and q_low is not None
                and q_low > 0
            ):
                # Authoritative intraday OHLC from exchange quote: replace rather than min/max with potentially stale pre-open values
                high_val = max(q_open, q_high, price)
                low_val = min(q_open, q_low, price)
            else:
                high_val = max(float(last["h"]), price, float(last["o"]), q_high or price)
                low_val = min(float(last["l"]), price, float(last["o"]), q_low or price)
            last["c"] = _round_price(price)
            last["h"] = _round_price(high_val)
            last["l"] = _round_price(low_val)
            bars[-1] = last
            merged[k] = bars[-max_days:]
        elif not bars or bar_date > bars[-1]["d"]:
            prev_bar = bars[-1] if bars else None
            prev_c = float(prev_bar["c"]) if prev_bar else price
            bar_open = q_open if (q_open is not None and q_open > 0) else prev_c
            high_val = max(bar_open, price, q_high or price)
            low_val = min(bar_open, price, q_low or price)
            new_bar = {
                "d": bar_date,
                "o": _round_price(bar_open),
                "h": _round_price(high_val),
                "l": _round_price(low_val),
                "c": _round_price(price),
            }
            # Guard against holiday / pre-open stale quote cloning the previous session OHLC onto a new calendar date
            if prev_bar is not None and _is_cloned_ohlc_bar(prev_bar, new_bar):
                continue
            merged[k] = [*bars, new_bar][-max_days:]
    return merged


def should_refresh_price_history(
    store: JsonlArchiveStore,
    *,
    min_interval_hours: float = 6.0,
    now_dt: datetime | None = None,
) -> bool:
    """Return True only when full 180d K-line sync is needed (missing/incomplete snapshot, stale, or post-close sync window)."""
    from event_radar.models import now_utc8, parse_iso_utc8

    path = store.data_dir / "views" / "price_history.json"
    if not path.is_file():
        return True
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return True
    series = payload.get("series") if isinstance(payload, dict) else None
    if not isinstance(series, dict):
        return True

    expected = _default_history_quote_keys()
    if len(series) < max(1, int(len(expected) * 0.8)):
        return True

    synced_raw = str(payload.get("history_synced_at") or "").strip()
    if not synced_raw:
        return True
    try:
        synced_dt = parse_iso_utc8(synced_raw)
    except Exception:
        return True

    cur = now_dt or now_utc8()
    age_sec = (cur - synced_dt).total_seconds()
    if age_sec >= max(0.5, min_interval_hours) * 3600.0:
        return True
    # Promptly backfill newly added A-share/US/China-overnight benchmarks once (>30m backoff prevents hot-looping)
    core_benchmarks = ("CSI300", "CSI500", "CSI1000", "US_SPY", "US_QQQ", "US_IWM", "US_ASHR", "US_FXI")
    if sum(1 for k in core_benchmarks if k not in series) >= 2 and age_sec >= 1800.0:
        return True
    # Trigger one fresh EOD K-line sync right after US close (06:00-08:59), A-share close (15:00-16:59), or evening digest (20:00-21:59)
    if cur.weekday() < 5 and cur.hour in (6, 7, 8, 15, 16, 20, 21) and age_sec >= 5400.0:
        return True
    return False


def write_price_history_snapshot(
    store: JsonlArchiveStore,
    history_map: dict[str, list[dict[str, Any]]],
    live_quotes: dict[str, dict[str, Any]] | None = None,
    merge_existing: bool = True,
    max_days: int = 180,
) -> Path:
    """Persist derived daily OHLC history snapshot to `<data-dir>/views/price_history.json`."""
    out_path = store.data_dir / "views" / "price_history.json"
    prev_synced_at = ""
    if merge_existing and out_path.is_file():
        try:
            prev_payload = json.loads(out_path.read_text(encoding="utf-8"))
            if isinstance(prev_payload, dict):
                prev_synced_at = str(prev_payload.get("history_synced_at") or "").strip()
        except Exception:
            prev_synced_at = ""

    combined: dict[str, list[dict[str, Any]]] = {}
    if merge_existing:
        for k, bars in load_price_history_snapshot(store).items():
            cleaned = _normalize_ohlc_bars(bars, max_days=max_days, drop_weekends=True)
            if cleaned:
                combined[k] = cleaned
    for k, bars in history_map.items():
        if not isinstance(bars, list) or not bars:
            continue
        prev = combined.get(k, [])
        combined[k] = _normalize_ohlc_bars([*prev, *bars], max_days=max_days, drop_weekends=True)

    if live_quotes:
        # Synchronize live quote tips for macro hubs, 31 SW Sector ETFs, and supply-chain stocks
        tracked_keys = set(combined.keys()) | set(_default_history_quote_keys())
        filtered_live = {k: v for k, v in live_quotes.items() if k in tracked_keys}
        combined = merge_live_quotes_into_history(combined, filtered_live, max_days=max_days)

    now_iso = now_utc8_iso()
    payload: dict[str, Any] = {
        "updated_at": now_iso,
        "history_synced_at": now_iso if history_map else (prev_synced_at or now_iso),
        "count": len(combined),
        "series": combined,
    }
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    store.guard.assert_clean(text, context="price_history_json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8")
    return out_path


def load_price_history_snapshot(store: JsonlArchiveStore) -> dict[str, list[dict[str, Any]]]:
    """Load derived daily OHLC history snapshot if present; gracefully returns {} if missing."""
    path = store.data_dir / "views" / "price_history.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    raw = data.get("series")
    if not isinstance(raw, dict):
        return {}
    return {
        str(k): v
        for k, v in raw.items()
        if isinstance(v, list)
    }

