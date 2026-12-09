"""A-share trading-session calendar, UTC+8 time alignment, and session-step decay helpers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from event_radar.models import UTC_PLUS_8, L0Event, L1Fact, parse_iso_utc8

OPEN_AUCTION_CUTOFF = time(9, 25, 0)
MARKET_CLOSE_TIME = time(15, 0, 0)

VALID_SESSION_WINDOWS = frozenset(
    {"rolling", "pre_open", "session_day", "post_close", "full", "morning", "evening"}
)


def is_trading_day(d: date) -> bool:
    """Return True for Mon-Fri A-share weekdays (weekend market closure)."""
    return d.weekday() < 5


def prev_trading_day(d: date) -> date:
    """Return the latest trading day strictly before `d`."""
    cur = d - timedelta(days=1)
    while not is_trading_day(cur):
        cur -= timedelta(days=1)
    return cur


def next_trading_day(d: date) -> date:
    """Return the earliest trading day strictly after `d`."""
    cur = d + timedelta(days=1)
    while not is_trading_day(cur):
        cur += timedelta(days=1)
    return cur


def effective_open_date(dt_utc8: datetime) -> date:
    """Match L2 PIT iron law: < 09:25 on trading day D acts on D open; otherwise next trading day."""
    local = dt_utc8.astimezone(UTC_PLUS_8)
    d = local.date()
    if is_trading_day(d) and local.time() < OPEN_AUCTION_CUTOFF:
        return d
    return next_trading_day(d)


def count_completed_closes(event_dt_utc8: datetime, as_of_utc8: datetime) -> int:
    """Count A-share 15:00 closing bells strictly between event_dt and as_of.

    - Weekend / overnight closures add 0 (zero decay while the market cannot trade!).
    - An event captured before 15:00 on day D has k=0 at D 15:00 (full weight for D's session),
      and k=1 at D 20:30 or D+1 08:30 (digested by D's trading session).
    - A post-close event captured after 15:00 on day D has k=0 at D 20:30 and D+1 08:30
      (100% fresh for next trading day's 09:25 open!).
    """
    ev = event_dt_utc8.astimezone(UTC_PLUS_8)
    ref = as_of_utc8.astimezone(UTC_PLUS_8)
    if ev >= ref:
        return 0

    closes = 0
    cur = ev.date()
    end_date = ref.date()
    while cur <= end_date:
        if is_trading_day(cur):
            close_bell = datetime.combine(cur, MARKET_CLOSE_TIME, tzinfo=UTC_PLUS_8)
            if ev < close_bell < ref:
                closes += 1
        cur += timedelta(days=1)
    return closes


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


def build_session_window_spec(
    date_str: str,
    window: str = "rolling",
    lookback_days: int = 7,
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
        # Full natural day archive view (with rolling decay anchored at end of day D)
        start = datetime.combine(d - timedelta(days=lookback_days), time(0, 0, 0), tzinfo=UTC_PLUS_8)
        end = datetime.combine(d, time(23, 59, 59), tzinfo=UTC_PLUS_8)
        return SessionWindowSpec(
            window="full",
            target_date=date_str,
            start_utc8=start,
            end_utc8=end,
            as_of_utc8=end,
            apply_decay=True,
            display_label="综合存续",
            target_session_label=f"作用于 {next_td.isoformat()} 开盘（综合存续 · UTC+8）",
        )

    # Default: "rolling"
    start = datetime.combine(d - timedelta(days=lookback_days), time(0, 0, 0), tzinfo=UTC_PLUS_8)
    end = datetime.combine(d, time(23, 59, 59), tzinfo=UTC_PLUS_8)
    return SessionWindowSpec(
        window="rolling",
        target_date=date_str,
        start_utc8=start,
        end_utc8=end,
        as_of_utc8=end,
        apply_decay=True,
        display_label="综合存续",
        target_session_label=f"作用于 {next_td.isoformat()} 开盘（含交易日衰减 & 反转覆盖）",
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
