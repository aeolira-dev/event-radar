"""Read-only L2 PIT market impulse alignment (A-share & US, multi-benchmark excess returns, pre-event run-up)."""

from __future__ import annotations

import bisect
import csv
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from event_radar.config import SectorMap, normalize_ashare_code
from event_radar.models import (
    UTC_PLUS_8,
    L0Event,
    L1Fact,
    L2ImpulseRecord,
    now_utc8,
    now_utc8_iso,
    parse_iso_datetime,
)
from event_radar.storage import JsonlArchiveStore

A_SHARE_OPEN_CUTOFF = time(9, 25, 0)
A_SHARE_CLOSE_CUTOFF = time(15, 5, 0)

US_EASTERN = ZoneInfo("America/New_York")
US_OPEN_CUTOFF = time(9, 30, 0)
US_CLOSE_CUTOFF = time(16, 5, 0)

# Broad & size-style benchmarks tracked for simultaneous excess-return computation
A_SHARE_BENCHMARK_KEYS: tuple[str, ...] = (
    "CSI300",
    "CSI500",
    "CSI1000",
    "CSI2000",
    "CYB",
    "STAR50",
)
US_BENCHMARK_KEYS: tuple[str, ...] = (
    "US_SPY",
    "US_QQQ",
    "US_IWM",
    "SPX",
    "NDX",
)

BENCHMARK_ALIASES: dict[str, str] = {
    "CSI300": "CSI300",
    "HS300": "CSI300",
    "000300.SH": "CSI300",
    "SH000300": "CSI300",
    "CSI500": "CSI500",
    "ZZ500": "CSI500",
    "000905.SH": "CSI500",
    "SH000905": "CSI500",
    "CSI1000": "CSI1000",
    "ZZ1000": "CSI1000",
    "000852.SH": "CSI1000",
    "SH000852": "CSI1000",
    "CSI2000": "CSI2000",
    "ZZ2000": "CSI2000",
    "563300.SH": "CSI2000",
    "SH563300": "CSI2000",
    "932000.CSI": "CSI2000",
    "CYB": "CYB",
    "399006.SZ": "CYB",
    "SZ399006": "CYB",
    "STAR50": "STAR50",
    "KC50": "STAR50",
    "000688.SH": "STAR50",
    "SH000688": "STAR50",
    "US_SPY": "US_SPY",
    "SPY": "US_SPY",
    "US_QQQ": "US_QQQ",
    "QQQ": "US_QQQ",
    "US_IWM": "US_IWM",
    "IWM": "US_IWM",
    "RUT": "US_IWM",
    "RUSSELL2000": "US_IWM",
    "SPX": "SPX",
    "^GSPC": "SPX",
    "GSPC": "SPX",
    "NDX": "NDX",
    "^IXIC": "NDX",
    "IXIC": "NDX",
}

US_SECTOR_ETF_ALIASES: dict[str, tuple[str, str]] = {
    "US_SMH": ("US_SMH", "美股半导体"),
    "SMH": ("US_SMH", "美股半导体"),
    "US_XLK": ("US_XLK", "美股科技"),
    "XLK": ("US_XLK", "美股科技"),
    "US_XLE": ("US_XLE", "美股能源"),
    "XLE": ("US_XLE", "美股能源"),
    "US_XLF": ("US_XLF", "美股金融"),
    "XLF": ("US_XLF", "美股金融"),
    "US_XLI": ("US_XLI", "美股工业"),
    "XLI": ("US_XLI", "美股工业"),
    "US_XLV": ("US_XLV", "美股医疗"),
    "XLV": ("US_XLV", "美股医疗"),
    "US_XLY": ("US_XLY", "美股消费"),
    "XLY": ("US_XLY", "美股消费"),
    "US_TLT": ("US_TLT", "美债长债"),
    "TLT": ("US_TLT", "美债长债"),
    "US_XBI": ("US_XBI", "美股生物科技"),
    "XBI": ("US_XBI", "美股生物科技"),
    "US_QQQ": ("US_QQQ", "纳指100"),
    "QQQ": ("US_QQQ", "纳指100"),
    "US_SPY": ("US_SPY", "标普500"),
    "SPY": ("US_SPY", "标普500"),
    "US_IWM": ("US_IWM", "罗素2000"),
    "IWM": ("US_IWM", "罗素2000"),
}

# Direct US flagship tickers tracked in views/price_history.json:
# ticker -> (sector_label, case-insensitive keywords, strict-token-only tickers)
US_FLAGSHIP_SPECS: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "NVDA": ("AI 算力与半导体", ("nvidia", "英伟达"), ("NVDA",)),
    "TSM": ("AI 算力与半导体", ("tsmc", "台积电"), ("TSM",)),
    "ASML": ("AI 算力与半导体", ("asml", "阿斯麦"), ("ASML",)),
    "AVGO": ("AI 算力与半导体", ("broadcom", "博通"), ("AVGO",)),
    "AMD": ("AI 算力与半导体", ("超威半导体",), ("AMD",)),
    "MU": ("AI 算力与半导体", ("micron", "美光"), ("MU",)),
    "VRT": ("智能车、AI 电力与工业制造", ("vertiv", "维谛"), ("VRT",)),
    "SMCI": ("AI 算力与半导体", ("super micro", "supermicro", "超微电脑"), ("SMCI",)),
    "MSFT": ("云计算与美股科技巨头", ("microsoft", "微软"), ("MSFT",)),
    "META": ("云计算与美股科技巨头", ("meta platforms",), ("META", "Meta")),
    "GOOGL": ("云计算与美股科技巨头", ("alphabet", "google", "谷歌"), ("GOOGL", "GOOG")),
    "AAPL": ("云计算与美股科技巨头", ("apple", "苹果"), ("AAPL",)),
    "TSLA": ("智能车、AI 电力与工业制造", ("tesla", "特斯拉"), ("TSLA",)),
    "AMZN": ("云计算与美股科技巨头", ("amazon", "亚马逊"), ("AMZN",)),
    "ORCL": ("云计算与美股科技巨头", ("oracle", "甲骨文"), ("ORCL",)),
    "ANET": ("AI 算力与半导体", ("arista",), ("ANET",)),
}

US_EQUITY_KEYS: frozenset[str] = frozenset(
    {
        *(v[0] for v in US_SECTOR_ETF_ALIASES.values()),
        *US_FLAGSHIP_SPECS.keys(),
    }
)

_APPLE_COMMODITY_EXCLUSIONS = ("苹果期货", "苹果主力", "苹果合约", "红富士", "苹果现货", "郑商所苹果")
_US_RATE_MACRO_KEYWORDS = (
    "美联储",
    "fomc",
    "federal reserve",
    "powell",
    "鲍威尔",
    "非农",
    "nonfarm",
    "美国cpi",
    "美国pce",
    "美债拍卖",
    "美债收益率",
    "降息",
    "加息",
)

_SYMBOL_ALIASES = ("ts_code", "symbol", "code", "ticker", "sec_code")
_DATE_ALIASES = ("trade_date", "date", "dt")


def normalize_benchmark_key(raw: str | None) -> str:
    """Normalize benchmark aliases (e.g. 000852.SH -> CSI1000, SPY -> US_SPY)."""
    cleaned = str(raw or "").strip().upper()
    if not cleaned:
        return ""
    return BENCHMARK_ALIASES.get(cleaned, cleaned)


def _is_ascii_word(text: str) -> bool:
    return all(ord(ch) < 128 for ch in text)


def _match_keyword(text_lower: str, kw: str) -> bool:
    kw_l = kw.lower().strip()
    if not kw_l:
        return False
    if _is_ascii_word(kw_l):
        return re.search(rf"(?<![a-z0-9]){re.escape(kw_l)}(?![a-z0-9])", text_lower) is not None
    return kw_l in text_lower


def _match_strict_ticker(text: str, ticker: str) -> bool:
    """Match an exact-case US ticker/brand token in free text safely."""
    if len(ticker) <= 2:
        tk = ticker.upper()
        # 2-letter tickers (e.g. MU) require explicit ticker decoration in free text
        return re.search(rf"(?:\${tk}\b|\({tk}\)|（{tk}）|\b{tk}\.US\b)", text) is not None
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(ticker)}(?![A-Za-z0-9])", text) is not None


@dataclass(slots=True)
class DailyBar:
    symbol: str
    trade_date: str  # YYYY-MM-DD
    open: float
    high: float
    low: float
    close: float
    pre_close: float | None = None


@dataclass(slots=True)
class PriceHistoryBarsBundle:
    """Market-separated bars and multi-benchmark indices loaded from views/price_history.json."""

    ashare_bars: dict[str, list[DailyBar]] = field(default_factory=dict)
    ashare_benchmarks: dict[str, list[DailyBar]] = field(default_factory=dict)
    us_bars: dict[str, list[DailyBar]] = field(default_factory=dict)
    us_benchmarks: dict[str, list[DailyBar]] = field(default_factory=dict)


def _normalize_trade_date(raw: Any) -> str:
    text = str(raw).strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    if len(text) >= 10:
        return text[:10].replace("/", "-")
    raise ValueError(f"Unrecognized trade_date format: {raw!r}")


def _pick_column(headers: set[str], candidates: tuple[str, ...]) -> str | None:
    lower_map = {h.lower(): h for h in headers}
    for cand in candidates:
        if cand in lower_map:
            return lower_map[cand]
    return None


def _rows_to_bars(rows: list[dict[str, Any]], use_adjusted: bool = False) -> dict[str, list[DailyBar]]:
    if not rows:
        return {}
    headers = set(rows[0].keys())
    sym_col = _pick_column(headers, _SYMBOL_ALIASES)
    date_col = _pick_column(headers, _DATE_ALIASES)
    open_col = _pick_column(headers, ("adj_open", "open") if use_adjusted else ("open", "adj_open"))
    high_col = _pick_column(headers, ("adj_high", "high") if use_adjusted else ("high", "adj_high"))
    low_col = _pick_column(headers, ("adj_low", "low") if use_adjusted else ("low", "adj_low"))
    close_col = _pick_column(headers, ("adj_close", "close") if use_adjusted else ("close", "adj_close"))
    pre_col = _pick_column(
        headers,
        ("adj_pre_close", "pre_close", "prev_close") if use_adjusted else ("pre_close", "prev_close", "adj_pre_close"),
    )

    missing = [
        name
        for name, col in (
            ("symbol/ts_code", sym_col),
            ("trade_date/date", date_col),
            ("open", open_col),
            ("high", high_col),
            ("low", low_col),
            ("close", close_col),
        )
        if col is None
    ]
    if missing:
        raise ValueError(f"Market data missing required columns: {', '.join(missing)}")

    by_symbol: dict[str, list[DailyBar]] = {}
    for row in rows:
        symbol = normalize_ashare_code(str(row[sym_col]))  # type: ignore[index]
        tdate = _normalize_trade_date(row[date_col])  # type: ignore[index]
        pre_val = row.get(pre_col) if pre_col else None
        pre_float = None if pre_val in (None, "") else float(pre_val)
        bar = DailyBar(
            symbol=symbol,
            trade_date=tdate,
            open=float(row[open_col]),  # type: ignore[index]
            high=float(row[high_col]),  # type: ignore[index]
            low=float(row[low_col]),  # type: ignore[index]
            close=float(row[close_col]),  # type: ignore[index]
            pre_close=pre_float,
        )
        by_symbol.setdefault(symbol, []).append(bar)

    for bars in by_symbol.values():
        bars.sort(key=lambda b: b.trade_date)
        # Fill missing pre_close from prior bar's close
        for i in range(1, len(bars)):
            if bars[i].pre_close is None:
                bars[i].pre_close = bars[i - 1].close
    return by_symbol


def load_market_bars(market_path: Path, use_adjusted: bool = False) -> dict[str, list[DailyBar]]:
    """Load daily OHLCV bars from CSV, JSONL, or optional Parquet file (or directory of files)."""
    path = Path(market_path)
    if not path.exists():
        raise FileNotFoundError(f"Market data path not found: {path}")

    files = sorted(path.rglob("*")) if path.is_dir() else [path]
    all_rows: list[dict[str, Any]] = []

    for fpath in files:
        if not fpath.is_file():
            continue
        suffix = fpath.suffix.lower()
        if suffix == ".csv":
            with fpath.open("r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                all_rows.extend(dict(r) for r in reader)
        elif suffix == ".jsonl":
            with fpath.open("r", encoding="utf-8") as fh:
                for line in fh:
                    stripped = line.strip()
                    if stripped:
                        all_rows.append(json.loads(stripped))
        elif suffix == ".parquet":
            try:
                import pyarrow.parquet as pq  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "Reading .parquet requires optional dependency `pyarrow` "
                    "(install via `pip install event-radar[parquet]` or export CSV/JSONL)."
                ) from exc
            table = pq.read_table(fpath)
            all_rows.extend(table.to_pylist())

    return _rows_to_bars(all_rows, use_adjusted=use_adjusted)


def _is_weekend_iso(date_str: str) -> bool:
    try:
        return date.fromisoformat(date_str[:10]).weekday() >= 5
    except ValueError:
        return False


def _compute_incomplete_dates(
    snap_updated: str,
    now_dt: datetime | None,
    *,
    tz: Any,
    close_cutoff: time,
) -> set[str]:
    incomplete: set[str] = set()
    if snap_updated:
        try:
            upd_dt = parse_iso_datetime(snap_updated).astimezone(tz)
            if upd_dt.weekday() < 5 and upd_dt.time() < close_cutoff:
                incomplete.add(upd_dt.strftime("%Y-%m-%d"))
        except ValueError:
            pass
    cur = (now_dt or now_utc8()).astimezone(tz)
    if cur.weekday() < 5 and cur.time() < close_cutoff:
        incomplete.add(cur.strftime("%Y-%m-%d"))
    return incomplete


def _parse_series_entries(
    symbol: str,
    entries: list[Any],
    incomplete_dates: set[str],
) -> list[DailyBar]:
    bars: list[DailyBar] = []
    seen_dates: set[str] = set()
    for row in entries:
        if not isinstance(row, dict):
            continue
        d_raw = row.get("d") or row.get("date") or row.get("trade_date")
        c_raw = row.get("c") if row.get("c") is not None else row.get("close")
        if not d_raw or c_raw is None:
            continue
        try:
            tdate = _normalize_trade_date(d_raw)
            close_v = float(c_raw)
            open_v = float(row["o"]) if row.get("o") is not None else close_v
            high_v = float(row["h"]) if row.get("h") is not None else max(open_v, close_v)
            low_v = float(row["l"]) if row.get("l") is not None else min(open_v, close_v)
        except (TypeError, ValueError):
            continue
        if (
            tdate in seen_dates
            or tdate in incomplete_dates
            or _is_weekend_iso(tdate)
            or close_v <= 0
            or open_v <= 0
        ):
            continue
        seen_dates.add(tdate)
        bars.append(
            DailyBar(
                symbol=symbol,
                trade_date=tdate,
                open=open_v,
                high=high_v,
                low=low_v,
                close=close_v,
                pre_close=None,
            )
        )
    if not bars:
        return []
    bars.sort(key=lambda b: b.trade_date)
    for i in range(1, len(bars)):
        bars[i].pre_close = bars[i - 1].close
    return bars


def load_price_history_bundle(
    price_history_path: Path,
    *,
    exclude_incomplete_today: bool = True,
    now_dt: datetime | None = None,
) -> PriceHistoryBarsBundle:
    """Load A-share + US target bars and style benchmarks from derived views/price_history.json.

    Applies market-specific EOD close guards (15:05 UTC+8 for A-share, 16:05 America/New_York
    for US) and drops synthetic weekend bars so unfinished intraday snapshots never pollute L2.
    """
    bundle = PriceHistoryBarsBundle()
    path = Path(price_history_path)
    if not path.is_file():
        return bundle
    raw = json.loads(path.read_text(encoding="utf-8"))
    series = raw.get("series") if isinstance(raw, dict) else None
    if not isinstance(series, dict):
        return bundle

    snap_updated = str(raw.get("updated_at") or "").strip()
    if exclude_incomplete_today:
        cn_incomplete = _compute_incomplete_dates(
            snap_updated, now_dt, tz=UTC_PLUS_8, close_cutoff=A_SHARE_CLOSE_CUTOFF
        )
        us_incomplete = _compute_incomplete_dates(
            snap_updated, now_dt, tz=US_EASTERN, close_cutoff=US_CLOSE_CUTOFF
        )
    else:
        cn_incomplete = set()
        us_incomplete = set()

    cn_bm_set = set(A_SHARE_BENCHMARK_KEYS)
    us_bm_set = set(US_BENCHMARK_KEYS)

    for key, entries in series.items():
        if not isinstance(entries, list) or not entries:
            continue
        if key.startswith(("ETF_", "STK_")):
            raw_code = key.split("_", 1)[1]
            symbol = normalize_ashare_code(raw_code)
            if not symbol:
                continue
            bars = _parse_series_entries(symbol, entries, cn_incomplete)
            if bars:
                bundle.ashare_bars[symbol] = bars
        elif key in cn_bm_set:
            bars = _parse_series_entries(key, entries, cn_incomplete)
            if bars:
                bundle.ashare_benchmarks[key] = bars
        elif key in us_bm_set or key in US_EQUITY_KEYS:
            bars = _parse_series_entries(key, entries, us_incomplete)
            if not bars:
                continue
            if key in us_bm_set:
                bundle.us_benchmarks[key] = bars
            if key in US_EQUITY_KEYS:
                bundle.us_bars[key] = bars

    return bundle


def load_bars_from_price_history(
    price_history_path: Path,
    *,
    exclude_incomplete_today: bool = True,
    now_dt: datetime | None = None,
) -> dict[str, list[DailyBar]]:
    """Load A-share ETF & chain-stock daily OHLC bars directly from derived views/price_history.json.

    Preserves legacy return shape (``dict[symbol, list[DailyBar]]`` for ``ETF_*`` and ``STK_*``).
    For multi-benchmark & US bars, call :func:`load_price_history_bundle`.
    """
    return load_price_history_bundle(
        price_history_path,
        exclude_incomplete_today=exclude_incomplete_today,
        now_dt=now_dt,
    ).ashare_bars


def find_t1_index(
    bars: list[DailyBar],
    captured_at_iso: str,
    *,
    market: str = "A_share",
) -> int | None:
    """Strictly PIT index of T1 trading day using ONLY `captured_at`.

    - A-share (`market="A_share"`): `UTC+08:00`, cutoff `09:25:00`.
    - US (`market="US"`): `America/New_York` (auto EST/EDT), cutoff `09:30:00`.
    - If captured before cutoff on a trading day D -> T1 is D.
    - If captured at/after cutoff on a trading day D -> T1 is first trading day > D.
    - If captured on a non-trading day -> T1 is first trading day > D.
    """
    if not bars:
        return None
    if market == "US":
        cap_dt = parse_iso_datetime(captured_at_iso).astimezone(US_EASTERN)
        cutoff = US_OPEN_CUTOFF
    else:
        cap_dt = parse_iso_datetime(captured_at_iso).astimezone(UTC_PLUS_8)
        cutoff = A_SHARE_OPEN_CUTOFF

    cap_date = cap_dt.strftime("%Y-%m-%d")
    dates = [b.trade_date for b in bars]

    if cap_dt.time() < cutoff:
        idx = bisect.bisect_left(dates, cap_date)
    else:
        idx = bisect.bisect_right(dates, cap_date)

    if idx >= len(bars):
        return None
    return idx


def _compute_benchmark_excess(
    *,
    bars: list[DailyBar],
    t1_idx: int,
    t1_date: str,
    t3_date: str | None,
    t5_date: str | None,
    next_open_gap_pct: float,
    open_to_close_t1_pct: float,
    t1_close_pct: float,
    close_t3_pct: float | None,
    close_t5_pct: float | None,
    pre_5d_ret_pct: float | None,
    bm_bars: list[DailyBar],
    bm_date_index: dict[str, int] | None = None,
) -> dict[str, float] | None:
    """Compute strictly date-aligned excess returns against one benchmark series."""
    if not bm_bars:
        return None
    date_idx = bm_date_index if bm_date_index is not None else {b.trade_date: i for i, b in enumerate(bm_bars)}
    bm_t1_idx = date_idx.get(t1_date)
    if bm_t1_idx is None:
        return None
    bm_t1 = bm_bars[bm_t1_idx]
    bm_pre = bm_t1.pre_close
    if bm_pre is None or bm_pre <= 0 or bm_t1.open <= 0 or bm_t1.close <= 0:
        return None

    bm_gap = (bm_t1.open / bm_pre - 1.0) * 100.0
    bm_t1_intra = (bm_t1.close / bm_t1.open - 1.0) * 100.0
    bm_t1_close = (bm_t1.close / bm_pre - 1.0) * 100.0

    out: dict[str, float] = {
        "gap": round(next_open_gap_pct - bm_gap, 4),
        "t1_intraday": round(open_to_close_t1_pct - bm_t1_intra, 4),
        "t1_close": round(t1_close_pct - bm_t1_close, 4),
    }

    if t3_date is not None and close_t3_pct is not None:
        bm_t3_idx = date_idx.get(t3_date)
        if bm_t3_idx is not None:
            bm_t3_ret = (bm_bars[bm_t3_idx].close / bm_t1.open - 1.0) * 100.0
            out["t3"] = round(close_t3_pct - bm_t3_ret, 4)

    if t5_date is not None and close_t5_pct is not None:
        bm_t5_idx = date_idx.get(t5_date)
        if bm_t5_idx is not None:
            bm_t5_ret = (bm_bars[bm_t5_idx].close / bm_t1.open - 1.0) * 100.0
            out["t5"] = round(close_t5_pct - bm_t5_ret, 4)

    if pre_5d_ret_pct is not None and t1_idx >= 6:
        prev_d = bars[t1_idx - 1].trade_date
        base_d = bars[t1_idx - 6].trade_date
        bm_prev_idx = date_idx.get(prev_d)
        bm_base_idx = date_idx.get(base_d)
        bm_pre_5d: float | None = None
        if (
            bm_prev_idx is not None
            and bm_base_idx is not None
            and bm_prev_idx < bm_t1_idx
            and bm_bars[bm_base_idx].close > 0
        ):
            bm_pre_5d = (bm_bars[bm_prev_idx].close / bm_bars[bm_base_idx].close - 1.0) * 100.0
        elif bm_t1_idx >= 6 and bm_bars[bm_t1_idx - 6].close > 0:
            bm_pre_5d = (bm_bars[bm_t1_idx - 1].close / bm_bars[bm_t1_idx - 6].close - 1.0) * 100.0
        if bm_pre_5d is not None:
            out["pre_5d"] = round(pre_5d_ret_pct - bm_pre_5d, 4)

    return out


def compute_impulse_for_event(
    event: L0Event,
    target_raw: str,
    sector: str,
    target_symbol: str,
    bars: list[DailyBar],
    *,
    market: str = "A_share",
    primary_benchmark_symbol: str = "",
    benchmark_bars_map: dict[str, list[DailyBar]] | None = None,
    benchmark_date_indices: dict[str, dict[str, int]] | None = None,
) -> L2ImpulseRecord | None:
    """Compute post-hoc impulse + pre-5d run-up + multi-benchmark excess metrics strictly from captured_at."""
    t1_idx = find_t1_index(bars, event.captured_at, market=market)
    if t1_idx is None:
        return None

    t1_bar = bars[t1_idx]
    pre_close = t1_bar.pre_close
    if pre_close is None or pre_close <= 0 or t1_bar.open <= 0:
        return None

    next_open_gap_pct = (t1_bar.open / pre_close - 1.0) * 100.0
    open_to_close_t1_pct = (t1_bar.close / t1_bar.open - 1.0) * 100.0
    t1_close_pct = (t1_bar.close / pre_close - 1.0) * 100.0

    # Strictly PIT pre-event 5-trading-day cumulative return using ONLY bars prior to t1_idx
    pre_5d_ret_pct: float | None = None
    if t1_idx >= 6 and bars[t1_idx - 6].close > 0:
        pre_5d_ret_pct = (bars[t1_idx - 1].close / bars[t1_idx - 6].close - 1.0) * 100.0

    horizon_days = 1
    t3_date: str | None = None
    max_impulse_3d_pct: float | None = None
    close_t3_pct: float | None = None
    t5_date: str | None = None
    max_impulse_5d_pct: float | None = None
    close_t5_pct: float | None = None

    if t1_idx + 2 < len(bars):
        horizon_days = 3
        window_3 = bars[t1_idx : t1_idx + 3]
        t3_date = window_3[-1].trade_date
        max_high_3 = max(b.high for b in window_3)
        max_impulse_3d_pct = (max_high_3 / t1_bar.open - 1.0) * 100.0
        close_t3_pct = (window_3[-1].close / t1_bar.open - 1.0) * 100.0

    if t1_idx + 4 < len(bars):
        horizon_days = 5
        window_5 = bars[t1_idx : t1_idx + 5]
        t5_date = window_5[-1].trade_date
        max_high_5 = max(b.high for b in window_5)
        max_impulse_5d_pct = (max_high_5 / t1_bar.open - 1.0) * 100.0
        close_t5_pct = (window_5[-1].close / t1_bar.open - 1.0) * 100.0

    # Compute excess returns simultaneously against every available benchmark in this market
    excess_by_benchmark: dict[str, dict[str, float]] = {}
    if benchmark_bars_map:
        for bm_key, bm_bars in benchmark_bars_map.items():
            bm_idx_map = benchmark_date_indices.get(bm_key) if benchmark_date_indices else None
            bm_ex = _compute_benchmark_excess(
                bars=bars,
                t1_idx=t1_idx,
                t1_date=t1_bar.trade_date,
                t3_date=t3_date,
                t5_date=t5_date,
                next_open_gap_pct=next_open_gap_pct,
                open_to_close_t1_pct=open_to_close_t1_pct,
                t1_close_pct=t1_close_pct,
                close_t3_pct=close_t3_pct,
                close_t5_pct=close_t5_pct,
                pre_5d_ret_pct=pre_5d_ret_pct,
                bm_bars=bm_bars,
                bm_date_index=bm_idx_map,
            )
            if bm_ex:
                excess_by_benchmark[bm_key] = bm_ex

    # Select primary benchmark
    chosen_bm = ""
    preferred_primary = normalize_benchmark_key(primary_benchmark_symbol)
    if preferred_primary and preferred_primary in excess_by_benchmark:
        chosen_bm = preferred_primary
    elif excess_by_benchmark:
        default_order = US_BENCHMARK_KEYS if market == "US" else A_SHARE_BENCHMARK_KEYS
        for cand in default_order:
            if cand in excess_by_benchmark:
                chosen_bm = cand
                break
        if not chosen_bm:
            chosen_bm = next(iter(excess_by_benchmark.keys()))

    primary_ex = excess_by_benchmark.get(chosen_bm, {})

    return L2ImpulseRecord(
        event_id=event.event_id,
        captured_at=event.captured_at,
        target_raw=target_raw,
        sector=sector,
        target_symbol=target_symbol,
        t1_date=t1_bar.trade_date,
        t3_date=t3_date,
        t5_date=t5_date,
        horizon_days=horizon_days,
        next_open_gap_pct=next_open_gap_pct,
        open_to_close_t1_pct=open_to_close_t1_pct,
        max_impulse_3d_pct=max_impulse_3d_pct,
        close_t3_pct=close_t3_pct,
        max_impulse_5d_pct=max_impulse_5d_pct,
        close_t5_pct=close_t5_pct,
        labeled_at=now_utc8_iso(),
        market=market,
        benchmark_symbol=chosen_bm,
        t1_close_pct=t1_close_pct,
        pre_5d_ret_pct=pre_5d_ret_pct,
        pre_5d_excess_pct=primary_ex.get("pre_5d"),
        excess_gap_pct=primary_ex.get("gap"),
        excess_t1_intraday_pct=primary_ex.get("t1_intraday"),
        excess_t1_close_pct=primary_ex.get("t1_close"),
        excess_t3_pct=primary_ex.get("t3"),
        excess_t5_pct=primary_ex.get("t5"),
        excess_by_benchmark=excess_by_benchmark,
    )


def resolve_us_targets(
    event: L0Event,
    fact: L1Fact,
    available_us_symbols: set[str] | frozenset[str],
) -> list[tuple[str, str, str]]:
    """Resolve US equity/ETF targets for an event: returns list of ``(raw_target, symbol, sector)``.

    - Always checks explicit US tickers / US ETF codes in ``linked_targets`` / ``entities`` / title.
    - Matches US sector ETFs (``US_SMH``, ``US_XLK``, ``US_XLE``, ``US_XLF``, ``US_XLI``, ``US_XLV``,
      ``US_XLY``, ``US_TLT``, ``US_XBI``) when ``origin_market in ("US_tech", "Global_macro")`` or
      when a direct US flagship company is matched, preventing false US tagging of domestic A-share news.
    """
    if not available_us_symbols:
        return []

    from event_radar.dual_market import US_SECTOR_SPECS

    out: list[tuple[str, str, str]] = []
    seen_syms: set[str] = set()

    def _add(raw_t: str, sym: str, sec: str) -> None:
        if sym in available_us_symbols and sym not in seen_syms:
            seen_syms.add(sym)
            out.append((raw_t, sym, sec))

    # 1. Explicit US tickers / US ETFs in structured fields
    for cand in (*fact.linked_targets, *fact.entities):
        tok = str(cand or "").strip().upper()
        if not tok:
            continue
        if tok in US_SECTOR_ETF_ALIASES:
            sym, sec = US_SECTOR_ETF_ALIASES[tok]
            _add(cand, sym, sec)
        elif tok in US_FLAGSHIP_SPECS:
            sec = US_FLAGSHIP_SPECS[tok][0]
            _add(cand, tok, sec)

    # 2. Direct flagship US company/ticker matching in title + summary + entities
    raw_text = " ".join(p for p in (event.title, fact.fact_summary, " ".join(fact.entities)) if p)
    text_lower = raw_text.lower()
    is_apple_commodity = any(ex in raw_text for ex in _APPLE_COMMODITY_EXCLUSIONS)

    direct_matched_count = 0
    for ticker, (sec_name, kws, strict_tickers) in US_FLAGSHIP_SPECS.items():
        if ticker not in available_us_symbols or ticker in seen_syms:
            continue
        if direct_matched_count >= 3:
            break
        hit = any(_match_strict_ticker(raw_text, tk) for tk in strict_tickers)
        if not hit:
            for kw in kws:
                if ticker == "AAPL" and kw == "苹果" and is_apple_commodity:
                    continue
                if _match_keyword(text_lower, kw):
                    hit = True
                    break
        if hit:
            _add(ticker, ticker, sec_name)
            direct_matched_count += 1

    # 3. US sector ETF matching for US_tech / Global_macro events (or events with direct US stock hits)
    if fact.origin_market in ("US_tech", "Global_macro") or direct_matched_count > 0:
        scored_specs: list[tuple[int, dict[str, Any]]] = []
        for spec in US_SECTOR_SPECS:
            etf_key = str(spec.get("etf_key") or "")
            if etf_key not in available_us_symbols:
                continue
            hits = sum(1 for kw in spec.get("keywords", ()) if _match_keyword(text_lower, str(kw)))
            if hits > 0:
                scored_specs.append((hits, spec))
        scored_specs.sort(key=lambda item: item[0], reverse=True)
        for _hits, spec in scored_specs[:2]:
            etf_key = str(spec["etf_key"])
            sec_name = str(spec["name"])
            _add(sec_name, etf_key, sec_name)

        # Fallback for broad US Fed / inflation / payroll macro prints with no sector hit -> TLT & QQQ
        if not scored_specs and fact.origin_market == "Global_macro":
            if any(_match_keyword(text_lower, kw) for kw in _US_RATE_MACRO_KEYWORDS):
                _add("美债利率", "US_TLT", "美债利率、华尔街与美元流动")
                _add("纳指100", "US_QQQ", "云计算与美股科技巨头")

    return out


def _partition_external_bars(
    bars_by_symbol: dict[str, list[DailyBar]],
) -> PriceHistoryBarsBundle:
    """Partition flat external CSV/JSONL/Parquet bars into A-share, US, and benchmark buckets."""
    bundle = PriceHistoryBarsBundle()
    cn_bm_set = set(A_SHARE_BENCHMARK_KEYS)
    us_bm_set = set(US_BENCHMARK_KEYS)

    for sym, bars in bars_by_symbol.items():
        if not bars:
            continue
        sym_u = sym.strip().upper()
        canon_bm = normalize_benchmark_key(sym_u)
        if canon_bm in cn_bm_set:
            bundle.ashare_benchmarks.setdefault(canon_bm, bars)
        if canon_bm in us_bm_set:
            bundle.us_benchmarks.setdefault(canon_bm, bars)

        if sym_u in US_SECTOR_ETF_ALIASES:
            us_sym, _ = US_SECTOR_ETF_ALIASES[sym_u]
            bundle.us_bars.setdefault(us_sym, bars)
        elif sym_u in US_FLAGSHIP_SPECS:
            bundle.us_bars.setdefault(sym_u, bars)
        else:
            bundle.ashare_bars[sym] = bars

    return bundle


def label_impulse_dataset(
    store: JsonlArchiveStore,
    market_path: Path | None = None,
    sector_map: SectorMap | None = None,
    sector_filter: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    use_adjusted: bool = False,
    write_l2: bool = False,
    from_price_history: bool = False,
    include_us: bool = True,
    benchmark: str = "CSI300",
    us_benchmark: str = "US_SPY",
) -> tuple[list[L2ImpulseRecord], dict[str, int]]:
    """Align L0+L1 events to daily bars (A-share + optional US) with multi-benchmark excess returns."""
    smap = sector_map or SectorMap.load()
    if from_price_history or (market_path is not None and market_path.suffix.lower() == ".json"):
        ph_path = market_path or (store.data_dir / "views" / "price_history.json")
        bundle = load_price_history_bundle(ph_path)
    else:
        if market_path is None:
            raise ValueError("Either market_path or from_price_history=True is required.")
        raw_bars = load_market_bars(market_path, use_adjusted=use_adjusted)
        bundle = _partition_external_bars(raw_bars)

    # Pre-index benchmark dates once for O(1) excess alignment across all events
    cn_bm_indices = {
        k: {b.trade_date: idx for idx, b in enumerate(bars)}
        for k, bars in bundle.ashare_benchmarks.items()
    }
    us_bm_indices = {
        k: {b.trade_date: idx for idx, b in enumerate(bars)}
        for k, bars in bundle.us_benchmarks.items()
    }
    available_us_syms = frozenset(bundle.us_bars.keys())

    l0_by_id = {ev.event_id: ev for ev in store.iter_l0(date_from=date_from, date_to=date_to)}
    l1_by_id: dict[str, L1Fact] = {}
    for fact in store.iter_l1(date_from=date_from, date_to=date_to):
        l1_by_id[fact.event_id] = fact

    records: list[L2ImpulseRecord] = []
    skipped_unmatched = 0
    ashare_count = 0
    us_count = 0

    for event_id, fact in l1_by_id.items():
        if fact.is_noise:
            continue
        event = l0_by_id.get(event_id)
        if event is None:
            continue

        # ---- 1. A-share targets (sector-first ETF + direct stock codes) ----
        seen_symbols: set[str] = set()
        raw_targets: list[str] = []
        for candidate in (*fact.sectors, *fact.linked_targets):
            if candidate and candidate not in raw_targets:
                raw_targets.append(candidate)

        for raw_target in raw_targets:
            symbol, sector = smap.resolve_target(raw_target)
            if not symbol or symbol in seen_symbols:
                continue
            if sector_filter and sector != sector_filter:
                continue
            seen_symbols.add(symbol)

            bars = bundle.ashare_bars.get(symbol)
            if not bars:
                skipped_unmatched += 1
                continue
            rec = compute_impulse_for_event(
                event=event,
                target_raw=raw_target,
                sector=sector,
                target_symbol=symbol,
                bars=bars,
                market="A_share",
                primary_benchmark_symbol=benchmark,
                benchmark_bars_map=bundle.ashare_benchmarks,
                benchmark_date_indices=cn_bm_indices,
            )
            if rec is not None:
                records.append(rec)
                ashare_count += 1

        # ---- 2. US targets (strict America/New_York 09:30 ET PIT + US excess benchmarks) ----
        if include_us and available_us_syms:
            for raw_target, us_sym, us_sec in resolve_us_targets(event, fact, available_us_syms):
                if us_sym in seen_symbols:
                    continue
                if sector_filter and us_sec != sector_filter:
                    continue
                seen_symbols.add(us_sym)
                bars = bundle.us_bars.get(us_sym)
                if not bars:
                    continue
                rec = compute_impulse_for_event(
                    event=event,
                    target_raw=raw_target,
                    sector=us_sec,
                    target_symbol=us_sym,
                    bars=bars,
                    market="US",
                    primary_benchmark_symbol=us_benchmark,
                    benchmark_bars_map=bundle.us_benchmarks,
                    benchmark_date_indices=us_bm_indices,
                )
                if rec is not None:
                    records.append(rec)
                    us_count += 1

    written_count = 0
    dedup_skipped = 0
    if write_l2 and records:
        written, dedup_skipped = store.append_l2(records)
        written_count = len(written)

    stats = {
        "events_scanned": len(l1_by_id),
        "labeled_records": len(records),
        "a_share_records": ashare_count,
        "us_records": us_count,
        "a_share_benchmarks_loaded": len(bundle.ashare_benchmarks),
        "us_benchmarks_loaded": len(bundle.us_benchmarks),
        "written_l2": written_count,
        "dedup_skipped": dedup_skipped,
        "unmatched_symbols": skipped_unmatched,
    }
    return records, stats
