"""Read-only L2 PIT market impulse alignment (sector-first ETF mapping + stock codes)."""

from __future__ import annotations

import bisect
import csv
import json
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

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

_SYMBOL_ALIASES = ("ts_code", "symbol", "code", "ticker", "sec_code")
_DATE_ALIASES = ("trade_date", "date", "dt")


@dataclass(slots=True)
class DailyBar:
    symbol: str
    trade_date: str  # YYYY-MM-DD
    open: float
    high: float
    low: float
    close: float
    pre_close: float | None = None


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


def load_bars_from_price_history(
    price_history_path: Path,
    *,
    exclude_incomplete_today: bool = True,
    now_dt: datetime | None = None,
) -> dict[str, list[DailyBar]]:
    """Load A-share ETF & chain-stock daily OHLC bars directly from derived views/price_history.json.

    Reads ``ETF_<CODE>`` and ``STK_<CODE>`` entries (pure stdlib JSON), excludes synthetic weekend
    bars and any unfinished intraday bar (before 15:05 UTC+8 close), and computes ``pre_close``
    strictly from the prior trading day's close so ``label-impulse`` never freezes partial intraday
    prices into append-only L2 JSONL.
    """
    path = Path(price_history_path)
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    series = raw.get("series") if isinstance(raw, dict) else None
    if not isinstance(series, dict):
        return {}

    incomplete_dates: set[str] = set()
    if exclude_incomplete_today:
        snap_updated = str(raw.get("updated_at") or "").strip()
        if snap_updated:
            try:
                upd_dt = parse_iso_datetime(snap_updated).astimezone(UTC_PLUS_8)
                if upd_dt.weekday() < 5 and upd_dt.time() < A_SHARE_CLOSE_CUTOFF:
                    incomplete_dates.add(upd_dt.strftime("%Y-%m-%d"))
            except ValueError:
                pass
        cur = (now_dt or now_utc8()).astimezone(UTC_PLUS_8)
        if cur.weekday() < 5 and cur.time() < A_SHARE_CLOSE_CUTOFF:
            incomplete_dates.add(cur.strftime("%Y-%m-%d"))

    by_symbol: dict[str, list[DailyBar]] = {}
    for key, entries in series.items():
        if not isinstance(entries, list) or not entries:
            continue
        raw_code = ""
        if key.startswith(("ETF_", "STK_")):
            raw_code = key.split("_", 1)[1]
        else:
            continue
        symbol = normalize_ashare_code(raw_code)
        if not symbol:
            continue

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
            continue
        bars.sort(key=lambda b: b.trade_date)
        for i in range(1, len(bars)):
            bars[i].pre_close = bars[i - 1].close
        by_symbol[symbol] = bars
    return by_symbol


def find_t1_index(bars: list[DailyBar], captured_at_iso: str) -> int | None:
    """Strictly PIT index of T1 trading day using ONLY `captured_at` (UTC+08:00).

    - If captured before 09:25:00 UTC+8 on a trading day D -> T1 is D.
    - If captured at/after 09:25:00 UTC+8 on a trading day D -> T1 is first trading day > D.
    - If captured on a non-trading day -> T1 is first trading day > D.
    """
    if not bars:
        return None
    cap_dt = parse_iso_datetime(captured_at_iso).astimezone(UTC_PLUS_8)
    cap_date = cap_dt.strftime("%Y-%m-%d")
    dates = [b.trade_date for b in bars]

    if cap_dt.time() < A_SHARE_OPEN_CUTOFF:
        idx = bisect.bisect_left(dates, cap_date)
    else:
        idx = bisect.bisect_right(dates, cap_date)

    if idx >= len(bars):
        return None
    return idx


def compute_impulse_for_event(
    event: L0Event,
    target_raw: str,
    sector: str,
    target_symbol: str,
    bars: list[DailyBar],
) -> L2ImpulseRecord | None:
    """Compute post-hoc impulse metrics for one (event, target_symbol) pair strictly from captured_at."""
    t1_idx = find_t1_index(bars, event.captured_at)
    if t1_idx is None:
        return None

    t1_bar = bars[t1_idx]
    pre_close = t1_bar.pre_close
    if pre_close is None or pre_close <= 0 or t1_bar.open <= 0:
        return None

    next_open_gap_pct = (t1_bar.open / pre_close - 1.0) * 100.0
    open_to_close_t1_pct = (t1_bar.close / t1_bar.open - 1.0) * 100.0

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
    )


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
) -> tuple[list[L2ImpulseRecord], dict[str, int]]:
    """Align L0+L1 events to external daily bars (or views/price_history.json) and optionally append L2 JSONL."""
    smap = sector_map or SectorMap.load()
    if from_price_history or (market_path is not None and market_path.suffix.lower() == ".json"):
        ph_path = market_path or (store.data_dir / "views" / "price_history.json")
        bars_by_symbol = load_bars_from_price_history(ph_path)
    else:
        if market_path is None:
            raise ValueError("Either market_path or from_price_history=True is required.")
        bars_by_symbol = load_market_bars(market_path, use_adjusted=use_adjusted)

    l0_by_id = {ev.event_id: ev for ev in store.iter_l0(date_from=date_from, date_to=date_to)}
    l1_by_id: dict[str, L1Fact] = {}
    for fact in store.iter_l1(date_from=date_from, date_to=date_to):
        l1_by_id[fact.event_id] = fact

    records: list[L2ImpulseRecord] = []
    skipped_unmatched = 0

    for event_id, fact in l1_by_id.items():
        if fact.is_noise:
            continue
        event = l0_by_id.get(event_id)
        if event is None:
            continue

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

            bars = bars_by_symbol.get(symbol)
            if not bars:
                skipped_unmatched += 1
                continue
            rec = compute_impulse_for_event(
                event=event,
                target_raw=raw_target,
                sector=sector,
                target_symbol=symbol,
                bars=bars,
            )
            if rec is not None:
                records.append(rec)

    written_count = 0
    dedup_skipped = 0
    if write_l2 and records:
        written, dedup_skipped = store.append_l2(records)
        written_count = len(written)

    stats = {
        "events_scanned": len(l1_by_id),
        "labeled_records": len(records),
        "written_l2": written_count,
        "dedup_skipped": dedup_skipped,
        "unmatched_symbols": skipped_unmatched,
    }
    return records, stats
