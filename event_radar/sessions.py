"""A-share & US trading-session calendar, UTC+8/ET alignment, continuous trading-time decay & PIT helpers."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from event_radar.config import load_toml, project_root
from event_radar.models import UTC_PLUS_8, L0Event, L1Fact, parse_iso_datetime, parse_iso_utc8

OPEN_AUCTION_CUTOFF = time(9, 25, 0)
MARKET_CLOSE_TIME = time(15, 0, 0)

US_EASTERN = ZoneInfo("America/New_York")
US_OPEN_CUTOFF = time(9, 30, 0)
US_CLOSE_TIME = time(16, 0, 0)

VALID_SESSION_WINDOWS = frozenset(
    {"rolling", "pre_open", "session_day", "post_close", "full", "morning", "evening"}
)


@dataclass(frozen=True, slots=True)
class MarketCalendar:
    """Market trading schedule and statutory holiday set."""

    market: str
    tz: Any
    open_auction_cutoff: time
    open_pulse_time: time
    close_time: time
    open_auction_digestion: float
    sessions: tuple[tuple[time, time], ...]
    total_session_seconds: float
    holidays: frozenset[date]

    def is_trading_day(self, d: date) -> bool:
        return d.weekday() < 5 and d not in self.holidays


def _parse_hms(raw: str, fallback: time) -> time:
    text = str(raw or "").strip()
    if not text:
        return fallback
    parts = text.split(":")
    try:
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
        s = int(parts[2]) if len(parts) > 2 else 0
        return time(h, m, s)
    except (ValueError, IndexError):
        return fallback


def _default_calendar(market: str) -> MarketCalendar:
    if market == "US":
        sessions = ((time(9, 30, 0), time(16, 0, 0)),)
        return MarketCalendar(
            market="US",
            tz=US_EASTERN,
            open_auction_cutoff=US_OPEN_CUTOFF,
            open_pulse_time=time(9, 30, 0),
            close_time=US_CLOSE_TIME,
            open_auction_digestion=0.25,
            sessions=sessions,
            total_session_seconds=390.0 * 60.0,
            holidays=frozenset(),
        )
    sessions = ((time(9, 30, 0), time(11, 30, 0)), (time(13, 0, 0), time(15, 0, 0)))
    return MarketCalendar(
        market="A_share",
        tz=UTC_PLUS_8,
        open_auction_cutoff=OPEN_AUCTION_CUTOFF,
        open_pulse_time=time(9, 30, 0),
        close_time=MARKET_CLOSE_TIME,
        open_auction_digestion=0.25,
        sessions=sessions,
        total_session_seconds=240.0 * 60.0,
        holidays=frozenset(),
    )


def _normalize_market_key(market: str | None) -> str:
    low = str(market or "A_share").strip().lower()
    if low in ("us", "us_tech", "us_stock", "usa"):
        return "US"
    return "A_share"


@lru_cache(maxsize=8)
def _load_calendars_cached(path_str: str) -> dict[str, MarketCalendar]:
    cal_path = Path(path_str)
    out: dict[str, MarketCalendar] = {
        "A_share": _default_calendar("A_share"),
        "US": _default_calendar("US"),
    }
    if not cal_path.is_file():
        return out
    data = load_toml(cal_path)
    markets = data.get("markets") or {}
    for m_key in ("A_share", "US"):
        cfg = markets.get(m_key)
        if not isinstance(cfg, dict):
            continue
        base = out[m_key]
        tz_name = str(cfg.get("timezone") or "").strip()
        tz_obj = UTC_PLUS_8 if tz_name in ("Asia/Shanghai", "UTC+8", "") and m_key == "A_share" else (
            ZoneInfo(tz_name) if tz_name else base.tz
        )
        open_cut = _parse_hms(str(cfg.get("open_auction_cutoff") or ""), base.open_auction_cutoff)
        open_pulse = _parse_hms(str(cfg.get("open_pulse_time") or ""), base.open_pulse_time)
        close_t = _parse_hms(str(cfg.get("close_time") or ""), base.close_time)
        digestion = max(0.0, min(0.85, float(cfg.get("open_auction_digestion", base.open_auction_digestion))))

        raw_sessions = cfg.get("sessions") or []
        parsed_sessions: list[tuple[time, time]] = []
        total_sec = 0.0
        for pair in raw_sessions:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                st = _parse_hms(str(pair[0]), time(9, 30, 0))
                en = _parse_hms(str(pair[1]), time(15, 0, 0))
                sec = (en.hour * 3600 + en.minute * 60 + en.second) - (st.hour * 3600 + st.minute * 60 + st.second)
                if sec > 0:
                    parsed_sessions.append((st, en))
                    total_sec += float(sec)
        if not parsed_sessions:
            parsed_sessions = list(base.sessions)
            total_sec = base.total_session_seconds

        holidays: set[date] = set()
        for raw_d in cfg.get("holidays") or []:
            try:
                holidays.add(date.fromisoformat(str(raw_d).strip()[:10]))
            except ValueError:
                continue

        out[m_key] = MarketCalendar(
            market=m_key,
            tz=tz_obj,
            open_auction_cutoff=open_cut,
            open_pulse_time=open_pulse,
            close_time=close_t,
            open_auction_digestion=digestion,
            sessions=tuple(parsed_sessions),
            total_session_seconds=total_sec,
            holidays=frozenset(holidays),
        )
    return out


_DEFAULT_CALENDARS: dict[str, MarketCalendar] | None = None


def get_market_calendar(market: str = "A_share", calendar_path: Path | None = None) -> MarketCalendar:
    """Return cached MarketCalendar for 'A_share' or 'US' (loaded from rules/trading_calendar.toml)."""
    global _DEFAULT_CALENDARS
    m_key = _normalize_market_key(market)
    if calendar_path is None:
        if _DEFAULT_CALENDARS is None:
            _DEFAULT_CALENDARS = _load_calendars_cached(str((project_root() / "rules" / "trading_calendar.toml").resolve()))
        return _DEFAULT_CALENDARS[m_key]
    return _load_calendars_cached(str(calendar_path.resolve()))[m_key]


def is_trading_day(
    d: date,
    market: str = "A_share",
    *,
    extra_holidays: frozenset[date] | set[date] | None = None,
) -> bool:
    """Return True iff `d` is a non-weekend, non-statutory-holiday trading day for `market`."""
    if d.weekday() >= 5:
        return False
    if extra_holidays and d in extra_holidays:
        return False
    return get_market_calendar(market).is_trading_day(d)


def prev_trading_day(d: date, market: str = "A_share") -> date:
    """Return the latest trading day strictly before `d` (respecting statutory holidays)."""
    cur = d - timedelta(days=1)
    while not is_trading_day(cur, market=market):
        cur -= timedelta(days=1)
    return cur


def next_trading_day(d: date, market: str = "A_share") -> date:
    """Return the earliest trading day strictly after `d` (respecting statutory holidays)."""
    cur = d + timedelta(days=1)
    while not is_trading_day(cur, market=market):
        cur += timedelta(days=1)
    return cur


def iter_trading_days(start_date: date, end_date: date, market: str = "A_share") -> list[date]:
    """Return all trading days in `[start_date, end_date]` inclusive."""
    if end_date < start_date:
        return []
    out: list[date] = []
    cur = start_date
    while cur <= end_date:
        if is_trading_day(cur, market=market):
            out.append(cur)
        cur += timedelta(days=1)
    return out


def effective_open_date(dt: datetime, market: str = "A_share") -> date:
    """Match L2 PIT iron law: < open cutoff on trading day D acts on D open; otherwise next trading day."""
    cal = get_market_calendar(market)
    local = dt.astimezone(cal.tz)
    d = local.date()
    if cal.is_trading_day(d) and local.time() < cal.open_auction_cutoff:
        return d
    return next_trading_day(d, market=cal.market)


def is_fresh_for_trading_day(
    captured_at: str | datetime,
    target_date: str,
    *,
    market: str = "A_share",
) -> bool:
    """Return True if an event arrived after the previous trading day's close (overnight/weekend/today).

    Prevents evening post-close breakthroughs (e.g. 20:30 BJT model releases or policy announcements)
    from losing fresh priority on the next morning simply because midnight crossed.
    """
    if not target_date:
        return False
    try:
        target_d = date.fromisoformat(str(target_date)[:10])
        ev_dt = parse_iso_utc8(captured_at) if isinstance(captured_at, str) else captured_at
    except (ValueError, TypeError):
        return False
    cal = get_market_calendar(market)
    ev_local = ev_dt.astimezone(cal.tz)
    prev_d = prev_trading_day(target_d, market=cal.market)
    cutoff_start = datetime.combine(prev_d, cal.close_time, tzinfo=cal.tz)
    cutoff_end = datetime.combine(target_d, time(23, 59, 59), tzinfo=cal.tz)
    return cutoff_start < ev_local <= cutoff_end


def count_completed_closes(
    event_dt_utc8: datetime,
    as_of_utc8: datetime,
    *,
    market: str = "A_share",
) -> int:
    """Count market closing bells strictly between `event_dt` and `as_of` (holiday- & weekend-aware).

    - Weekend, overnight, and statutory holiday closures add 0 (zero decay while closed).
    - A-share (`market="A_share"`): counts 15:00 UTC+8 closing bells on A-share trading days.
    - US (`market="US"`): counts 16:00 America/New_York (DST-aware) closing bells on NYSE trading days.
    """
    cal = get_market_calendar(market)
    ev = event_dt_utc8.astimezone(cal.tz)
    ref = as_of_utc8.astimezone(cal.tz)
    if ev >= ref:
        return 0

    closes = 0
    cur = ev.date()
    end_date = ref.date()
    while cur <= end_date:
        if cal.is_trading_day(cur):
            close_bell = datetime.combine(cur, cal.close_time, tzinfo=cal.tz)
            if ev < close_bell < ref:
                closes += 1
        cur += timedelta(days=1)
    return closes


def elapsed_trading_sessions(
    start_dt: datetime,
    end_dt: datetime,
    *,
    market: str = "A_share",
    open_auction_digestion: float | None = None,
) -> float:
    """Compute continuous elapsed trading sessions between `start_dt` and `end_dt`.

    Properties (strictly additive & monotone, zero 14:55->15:01 cliff):
    - Clock completely freezes during overnight, lunch break (A-share 11:30-13:00), weekends,
      and statutory holidays (Spring Festival, National Day, US holidays, etc.).
    - Crossing the market open pulse (09:30 local) absorbs `open_auction_digestion` (default 0.25)
      of one session; continuous trading absorbs the remaining `(1 - open_auction_digestion)`
      linearly across active trading minutes.
    - A full pre-open -> close trading day equals EXACTLY `1.000` trading sessions.
    - An event captured 5 min before close (14:55 -> 15:01) accumulates only ~0.0156 sessions
      instead of cliff-dropping to 1.0.
    """
    cal = get_market_calendar(market)
    ev = start_dt.astimezone(cal.tz)
    ref = end_dt.astimezone(cal.tz)
    if ev >= ref:
        return 0.0

    open_dig = cal.open_auction_digestion if open_auction_digestion is None else max(0.0, min(0.85, float(open_auction_digestion)))
    cont_share = 1.0 - open_dig
    total_sec = cal.total_session_seconds
    if total_sec <= 0:
        return float(count_completed_closes(start_dt, end_dt, market=cal.market))

    elapsed = 0.0
    cur = ev.date()
    end_date = ref.date()
    while cur <= end_date:
        if cal.is_trading_day(cur):
            # Open auction / market open digestion step (half-open (ev, ref] for exact additivity)
            if open_dig > 0.0:
                open_pulse = datetime.combine(cur, cal.open_pulse_time, tzinfo=cal.tz)
                if ev < open_pulse <= ref:
                    elapsed += open_dig
            # Continuous trading minutes overlap
            if cont_share > 0.0:
                day_overlap = 0.0
                for seg_start, seg_end in cal.sessions:
                    s_dt = datetime.combine(cur, seg_start, tzinfo=cal.tz)
                    e_dt = datetime.combine(cur, seg_end, tzinfo=cal.tz)
                    lo = ev if ev > s_dt else s_dt
                    hi = ref if ref < e_dt else e_dt
                    if hi > lo:
                        day_overlap += (hi - lo).total_seconds()
                if day_overlap > 0.0:
                    elapsed += (day_overlap / total_sec) * cont_share
        cur += timedelta(days=1)

    return round(elapsed, 6)


def effective_info_timestamp(
    ev: L0Event,
    *,
    max_publish_lag_hours: float = 48.0,
) -> datetime:
    """Return the information-age anchor for decay (`min(published_at, captured_at)` with PIT guard).

    - PIT trade-entry & visibility ALWAYS uses `L0Event.captured_at` (never look ahead).
    - Information staleness / market-digestion age uses `published_at` when `0 <= lag <= max_publish_lag_hours`,
      so an article published 2 trading sessions ago and crawled late today is properly decayed instead of
      being treated as 100% fresh.
    - Negative lags (e.g. CNINFO evening filings timestamped with next disclosure day) clamp to `captured_at`.
    """
    cap = parse_iso_utc8(ev.captured_at)
    pub = parse_iso_utc8(ev.published_at)
    lag_h = (cap - pub).total_seconds() / 3600.0
    if lag_h <= 0.0:
        return cap
    if max_publish_lag_hours > 0 and lag_h > max_publish_lag_hours:
        return cap
    return pub


def recommended_lookback_calendar_days(
    max_gamma: float,
    min_weight: float = 0.10,
    *,
    min_days: int = 7,
    max_days: int = 35,
) -> int:
    """Compute calendar lookback window so slow-decay events reach `min_weight` without a hard 7d cliff."""
    g = max(0.05, min(0.97, float(max_gamma)))
    mw = max(0.01, min(0.5, float(min_weight)))
    sessions_needed = math.ceil(math.log(mw) / math.log(g))
    # Convert trading sessions -> calendar days with weekend + holiday buffer (e.g. 7-day CN holidays)
    cal_days = int(math.ceil(sessions_needed * 1.55)) + 5
    return max(min_days, min(max_days, cal_days))


def compute_priced_in_factor(
    fact_polarity: str,
    effective_open_d: date,
    as_of_utc8: datetime,
    bars: list[dict[str, Any]] | None,
    *,
    market: str = "A_share",
    live_quote: dict[str, Any] | None = None,
    threshold_pct: float = 1.5,
    sensitivity: float = 0.25,
    min_factor: float = 0.35,
) -> float:
    """PIT market-digestion discount: accelerates decay when target already moved strongly in event direction.

    Strictly Point-in-Time:
    - Only reads daily bars strictly on or before `as_of` local date.
    - If `as_of` is before market close on `as_of_date`, ignores `as_of_date`'s closing bar and
      optionally uses `live_quote` only if its trade_date matches `as_of_date` and its `as_of` <= `as_of_utc8`.
    - Returns `1.0` whenever target hasn't moved materially in the event's direction or bars are unavailable.
    """
    pol = (fact_polarity or "").strip().lower()
    if pol not in ("positive", "negative"):
        return 1.0
    if not bars:
        return 1.0

    cal = get_market_calendar(market)
    ref_local = as_of_utc8.astimezone(cal.tz)
    ref_date_str = ref_local.date().isoformat()
    open_date_str = effective_open_d.isoformat()
    if ref_date_str < open_date_str:
        return 1.0

    ref_after_close = ref_local.time() >= cal.close_time

    # Find base reference close (last trading bar strictly before effective_open_d) and latest PIT price
    base_close: float | None = None
    latest_price: float | None = None
    first_open_on_target: float | None = None

    # Walk backward from newest bar (sorted ascending) and stop at first bar strictly before effective_open_d
    for b in reversed(bars):
        d_raw = b.get("d")
        if not d_raw:
            continue
        d_str = d_raw[:10] if isinstance(d_raw, str) else str(d_raw)[:10]
        if len(d_str) != 10 or d_str > ref_date_str:
            continue
        c_raw = b.get("c")
        if c_raw is None:
            continue
        try:
            c_val = float(c_raw)
        except (TypeError, ValueError):
            continue
        if c_val <= 0:
            continue

        if d_str < open_date_str:
            base_close = c_val
            break
        if d_str == open_date_str and first_open_on_target is None and b.get("o") is not None:
            try:
                o_val = float(b["o"])
                if o_val > 0:
                    first_open_on_target = o_val
            except (TypeError, ValueError):
                pass
        # Exclude today's closing bar if as_of is intraday before close
        if latest_price is None and not (d_str == ref_date_str and not ref_after_close):
            latest_price = c_val

    # Optional intraday live price if strictly PIT (quote timestamp <= as_of_utc8 and on ref_date)
    if not ref_after_close and isinstance(live_quote, dict) and live_quote.get("price") is not None:
        q_td = str(live_quote.get("trade_date") or "").strip()[:10]
        q_as_of = str(live_quote.get("as_of") or "").strip()
        q_ok = q_td == ref_date_str and q_td >= open_date_str
        if q_ok and q_as_of:
            try:
                if parse_iso_datetime(q_as_of) > as_of_utc8:
                    q_ok = False
            except ValueError:
                q_ok = False
        if q_ok:
            try:
                q_px = float(live_quote["price"])
                if q_px > 0:
                    latest_price = q_px
            except (TypeError, ValueError):
                pass

    ref_base = base_close if base_close is not None else first_open_on_target
    if ref_base is None or ref_base <= 0 or latest_price is None or latest_price <= 0:
        return 1.0

    cum_ret_pct = (latest_price / ref_base - 1.0) * 100.0
    directional_move = cum_ret_pct if pol == "positive" else -cum_ret_pct
    if directional_move <= threshold_pct:
        return 1.0

    excess = directional_move - threshold_pct
    factor = 1.0 / (1.0 + max(0.0, sensitivity) * excess)
    return round(max(min_factor, min(1.0, factor)), 4)


def publish_lag_hours(ev: L0Event) -> float:
    """Return (captured_at - published_at) in hours after unifying both timestamps to UTC+8."""
    cap = parse_iso_utc8(ev.captured_at)
    pub = parse_iso_utc8(ev.published_at)
    return (cap - pub).total_seconds() / 3600.0


@dataclass(slots=True)
class SessionWindowSpec:
    window: str
    target_date: str
    start_utc8: datetime
    end_utc8: datetime
    as_of_utc8: datetime
    apply_decay: bool
    display_label: str
    target_session_label: str


def resolve_continuous_lookback_days(
    rules: dict[str, Any] | None = None,
    *,
    min_days: int = 14,
    max_days: int = 35,
) -> int:
    """Compute continuous calendar lookback days covering the full smooth decay tail without hard cliffs."""
    cfg = rules or {}
    fresh_cfg = cfg.get("freshness") or {}
    ret_cfg = cfg.get("session_retention") or {}
    base_days = int(fresh_cfg.get("rolling_lookback_days", 21))
    min_eff_w = float(ret_cfg.get("min_effective_weight", 0.02))
    lookback = base_days
    if bool(fresh_cfg.get("rolling_lookback_auto", True)) and ret_cfg:
        gammas = [
            float(v)
            for k, v in ret_cfg.items()
            if k not in ("rumor_multiplier", "min_effective_weight") and isinstance(v, (int, float))
        ]
        if gammas:
            lookback = max(
                lookback,
                recommended_lookback_calendar_days(
                    max(gammas),
                    min_eff_w,
                    min_days=min_days,
                    max_days=max_days,
                ),
            )
    return max(min_days, min(max_days, lookback))


def build_continuous_checkpoint_spec(
    date_str: str,
    checkpoint: str = "rolling",
    lookback_days: int = 21,
    *,
    live_now_utc8: datetime | None = None,
    latest_captured_utc8: datetime | None = None,
) -> SessionWindowSpec:
    """Build a strictly PIT, continuous-decay window anchored at a live or intraday checkpoint.

    Unlike legacy hard-sliced `pre_open`/`session_day`/`post_close` buckets that drop all history
    prior to yesterday's close (or today's 15:00), every checkpoint here carries the full continuous
    multi-week history (`start = D - lookback_days`) with continuous trading-clock decay (`apply_decay=True`)
    evaluated strictly as of the checkpoint timestamp (`<= as_of_utc8`, zero lookahead, zero hard cutoff).
    """
    d = date.fromisoformat(date_str)
    next_td = next_trading_day(d)
    norm = (checkpoint or "rolling").strip().lower()
    start = datetime.combine(d - timedelta(days=max(7, int(lookback_days))), time(0, 0, 0), tzinfo=UTC_PLUS_8)
    eod = datetime.combine(d, time(23, 59, 59), tzinfo=UTC_PLUS_8)

    # Effective live clock on today's date (clamped to >= latest_captured_utc8 if events exist later on date d)
    live_cap: datetime | None = None
    if live_now_utc8 is not None:
        now_cn = live_now_utc8.astimezone(UTC_PLUS_8).replace(microsecond=0)
        if now_cn.date() == d and now_cn < eod:
            live_cap = now_cn
            if latest_captured_utc8 is not None:
                lat_cn = latest_captured_utc8.astimezone(UTC_PLUS_8).replace(microsecond=0)
                if lat_cn.date() == d and lat_cn > live_cap:
                    live_cap = min(eod, lat_cn)

    if norm == "pre_open":
        end = datetime.combine(d, OPEN_AUCTION_CUTOFF, tzinfo=UTC_PLUS_8)
        as_of = min(end, live_cap) if live_cap is not None else end
        target_open = d if is_trading_day(d) else next_td
        return SessionWindowSpec(
            window="pre_open",
            target_date=date_str,
            start_utc8=start,
            end_utc8=end,
            as_of_utc8=as_of,
            apply_decay=True,
            display_label="盘前 09:25",
            target_session_label=f"截至 {as_of.strftime('%m-%d %H:%M')} 连续存续（作用于 {target_open.isoformat()} 开盘，不断流）",
        )

    if norm == "session_day":
        end = datetime.combine(d, MARKET_CLOSE_TIME, tzinfo=UTC_PLUS_8)
        as_of = min(end, live_cap) if live_cap is not None else end
        return SessionWindowSpec(
            window="session_day",
            target_date=date_str,
            start_utc8=start,
            end_utc8=end,
            as_of_utc8=as_of,
            apply_decay=True,
            display_label="收盘 15:00",
            target_session_label=f"截至 {as_of.strftime('%m-%d %H:%M')} 连续存续（含盘中与历日平滑衰减）",
        )

    if norm == "post_close":
        as_of = live_cap if live_cap is not None else eod
        return SessionWindowSpec(
            window="post_close",
            target_date=date_str,
            start_utc8=start,
            end_utc8=eod,
            as_of_utc8=as_of,
            apply_decay=True,
            display_label="晚间 23:59",
            target_session_label=f"截至 {as_of.strftime('%m-%d %H:%M')} 连续存续（含盘后新催化，作用于 {next_td.isoformat()} 开盘）",
        )

    # Default: "rolling" — clamp to real live clock when viewing today so intraday news doesn't prematurely decay!
    anchor = live_cap if live_cap is not None else eod
    if live_cap is not None:
        lbl = f"截至 {anchor.strftime('%m-%d %H:%M')} 连续实时衰减（交易时钟不断流 · 无硬截断）"
    else:
        lbl = f"截至 {d.strftime('%m-%d')} 23:59 连续存续（交易时钟连续衰减 & 反转覆盖）"
    return SessionWindowSpec(
        window="rolling",
        target_date=date_str,
        start_utc8=start,
        end_utc8=anchor,
        as_of_utc8=anchor,
        apply_decay=True,
        display_label="连续实时",
        target_session_label=lbl,
    )


def build_session_window_spec(
    date_str: str,
    window: str = "rolling",
    lookback_days: int = 21,
    *,
    as_of_utc8: datetime | None = None,
) -> SessionWindowSpec:
    """Resolve a trading-aligned UTC+8 window specification for `date_str`."""
    d = date.fromisoformat(date_str)
    prev_td = prev_trading_day(d)
    next_td = next_trading_day(d)
    norm = (window or "rolling").strip().lower()

    if norm == "pre_open":
        start = datetime.combine(prev_td, MARKET_CLOSE_TIME, tzinfo=UTC_PLUS_8)
        end = datetime.combine(d, OPEN_AUCTION_CUTOFF, tzinfo=UTC_PLUS_8)
        target_open = d if is_trading_day(d) else next_td
        return SessionWindowSpec(
            window="pre_open",
            target_date=date_str,
            start_utc8=start,
            end_utc8=end,
            as_of_utc8=end,
            apply_decay=False,
            display_label="盘前增量",
            target_session_label=f"作用于 {target_open.isoformat()} 开盘（{prev_td.strftime('%m-%d')} 15:00 ~ {d.strftime('%m-%d')} 09:25）",
        )

    if norm == "session_day":
        start = datetime.combine(prev_td, MARKET_CLOSE_TIME, tzinfo=UTC_PLUS_8)
        end = datetime.combine(d, MARKET_CLOSE_TIME, tzinfo=UTC_PLUS_8)
        return SessionWindowSpec(
            window="session_day",
            target_date=date_str,
            start_utc8=start,
            end_utc8=end,
            as_of_utc8=end,
            apply_decay=False,
            display_label="今日盘面",
            target_session_label=f"对应 {date_str} 盘面走势（截至 15:00 收盘，不含盘后）",
        )

    if norm == "post_close":
        start = datetime.combine(d, MARKET_CLOSE_TIME, tzinfo=UTC_PLUS_8)
        end = datetime.combine(d, time(23, 59, 59), tzinfo=UTC_PLUS_8)
        return SessionWindowSpec(
            window="post_close",
            target_date=date_str,
            start_utc8=start,
            end_utc8=end,
            as_of_utc8=end,
            apply_decay=False,
            display_label="盘后增量",
            target_session_label=f"作用于 {next_td.isoformat()} 开盘（{d.strftime('%m-%d')} 15:00 后新增）",
        )

    if norm == "morning":
        # 08:30 morning briefing: rolling multi-day context anchored strictly at D 09:25 open
        start = datetime.combine(d - timedelta(days=lookback_days), time(0, 0, 0), tzinfo=UTC_PLUS_8)
        end = datetime.combine(d, OPEN_AUCTION_CUTOFF, tzinfo=UTC_PLUS_8)
        target_open = d if is_trading_day(d) else next_td
        return SessionWindowSpec(
            window="morning",
            target_date=date_str,
            start_utc8=start,
            end_utc8=end,
            as_of_utc8=end,
            apply_decay=True,
            display_label="早间盘前",
            target_session_label=f"作用于 {target_open.isoformat()} 开盘（含存续衰减）",
        )

    if norm == "evening":
        # 20:30 evening briefing: rolling multi-day context anchored at D 23:59 -> targets next trading day open
        start = datetime.combine(d - timedelta(days=lookback_days), time(0, 0, 0), tzinfo=UTC_PLUS_8)
        end = datetime.combine(d, time(23, 59, 59), tzinfo=UTC_PLUS_8)
        return SessionWindowSpec(
            window="evening",
            target_date=date_str,
            start_utc8=start,
            end_utc8=end,
            as_of_utc8=end,
            apply_decay=True,
            display_label="晚间盘后预演",
            target_session_label=f"作用于 {next_td.isoformat()} 开盘（15:00后新增 + 存续衰减）",
        )

    if norm == "full":
        # Full natural day archive view (with rolling decay anchored at end of day D or live as_of)
        start = datetime.combine(d - timedelta(days=lookback_days), time(0, 0, 0), tzinfo=UTC_PLUS_8)
        end = datetime.combine(d, time(23, 59, 59), tzinfo=UTC_PLUS_8)
        anchor = end
        if as_of_utc8 is not None:
            cand = as_of_utc8.astimezone(UTC_PLUS_8)
            if cand.date() == d and cand < end:
                anchor = cand.replace(microsecond=0)
        return SessionWindowSpec(
            window="full",
            target_date=date_str,
            start_utc8=start,
            end_utc8=anchor,
            as_of_utc8=anchor,
            apply_decay=True,
            display_label="综合存续",
            target_session_label=f"作用于 {next_td.isoformat()} 开盘（综合存续 · UTC+8）",
        )

    # Default: "rolling"
    start = datetime.combine(d - timedelta(days=lookback_days), time(0, 0, 0), tzinfo=UTC_PLUS_8)
    end = datetime.combine(d, time(23, 59, 59), tzinfo=UTC_PLUS_8)
    anchor = end
    if as_of_utc8 is not None:
        cand = as_of_utc8.astimezone(UTC_PLUS_8)
        if cand.date() == d and cand < end:
            anchor = cand.replace(microsecond=0)
    return SessionWindowSpec(
        window="rolling",
        target_date=date_str,
        start_utc8=start,
        end_utc8=anchor,
        as_of_utc8=anchor,
        apply_decay=True,
        display_label="综合存续",
        target_session_label=f"作用于 {next_td.isoformat()} 开盘（含交易时钟连续衰减 & 反转覆盖）",
    )


def filter_pairs_for_window(
    pairs: list[tuple[L0Event, L1Fact | None]],
    spec: SessionWindowSpec,
) -> list[tuple[L0Event, L1Fact | None]]:
    """Filter (L0Event, L1Fact) pairs strictly by unified UTC+8 captured_at boundaries."""
    out: list[tuple[L0Event, L1Fact | None]] = []
    for ev, fact in pairs:
        cap = parse_iso_utc8(ev.captured_at)
        if spec.window == "post_close":
            if not (spec.start_utc8 < cap <= spec.end_utc8):
                continue
        elif spec.window in ("pre_open", "morning"):
            if not (spec.start_utc8 <= cap < spec.end_utc8):
                continue
        else:
            if not (spec.start_utc8 <= cap <= spec.end_utc8):
                continue
        out.append((ev, fact))
    return out
