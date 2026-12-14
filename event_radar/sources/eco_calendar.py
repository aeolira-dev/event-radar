"""Global economic calendar & actual-vs-consensus macro surprise adapter + shared macro indicator registry helpers.

Drives ``rules/macro_indicators.toml`` so primary official crawlers (NBS / BLS) and Tushare ``eco_cal``
emit identical ``fact_key = "<indicator_id>:<period>"`` values and automatically deduplicate (fastest wins).
"""

from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from event_radar.config import load_toml, project_root
from event_radar.models import RawFeedItem, now_utc8
from event_radar.sources.fact_builders import build_macro_calendar, build_macro_release
from event_radar.sources.structured import StructuredSourceAdapter, norm_date, to_float
from event_radar.sources.tushare_client import tushare_query

logger = logging.getLogger(__name__)

_CN_MONTH_MAP: dict[str, int] = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
    "十一": 11,
    "十二": 12,
    "1": 1,
    "2": 2,
    "3": 3,
    "4": 4,
    "5": 5,
    "6": 6,
    "7": 7,
    "8": 8,
    "9": 9,
    "10": 10,
    "11": 11,
    "12": 12,
}

_ECO_NUM_RE = re.compile(r"^\s*([+-]?\d+(?:,\d{3})*(?:\.\d+)?)\s*(%|亿|万|千|K|M|B|T)?\s*$", re.IGNORECASE)
_CN_MONTH_IN_EVENT_RE = re.compile(r"[(（]?(十[一二]|[一二三四五六七八九十]|1[0-2]|[1-9])月[)）]?")
_CN_QUARTER_IN_EVENT_RE = re.compile(r"(?:第?([一二三四1-4])季度|Q([1-4]))", re.IGNORECASE)

_UNIT_MULT: dict[str, float] = {
    "%": 1.0,
    "千": 1e3,
    "万": 1e4,
    "亿": 1e8,
    "k": 1e3,
    "m": 1e6,
    "b": 1e9,
    "t": 1e12,
}


def load_macro_registry(path: Path | None = None) -> dict[str, Any]:
    target = path or (project_root() / "rules" / "macro_indicators.toml")
    return load_toml(target)


def parse_eco_number(raw: Any, scale: float = 1.0) -> float | None:
    """Parse an economic calendar figure with optional %, K/M/B/T or 万/亿 suffix, scaled to target unit."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return round(float(raw) * scale, 4)
    s = str(raw).strip().replace("％", "%")
    if not s or s in ("-", "--", "None", "null", "N/A"):
        return None
    m = _ECO_NUM_RE.match(s)
    if not m:
        v = to_float(s.rstrip("%"))
        return round(v * scale, 4) if v is not None else None
    val = float(m.group(1).replace(",", ""))
    suf = (m.group(2) or "").lower()
    if suf == "%":
        return round(val, 4)
    mult = _UNIT_MULT.get(suf, 1.0)
    return round(val * mult * scale, 4)


def infer_macro_period(
    ind: dict[str, Any],
    release_date: str,
    event_text: str = "",
) -> str:
    """Compute canonical period label matching ``rules/macro_indicators.toml`` conventions."""
    freq = str(ind.get("frequency") or "monthly")
    rdate = norm_date(release_date)
    if freq == "event" or len(rdate) != 10:
        return rdate

    yr = int(rdate[:4])
    mo = int(rdate[5:7])

    if freq == "quarterly":
        mq = _CN_QUARTER_IN_EVENT_RE.search(event_text)
        if mq:
            q_raw = mq.group(1) or mq.group(2) or ""
            q_num = {"一": 1, "二": 2, "三": 3, "四": 4}.get(q_raw, int(q_raw) if q_raw.isdigit() else 1)
            q_yr = yr - 1 if (q_num == 4 and mo <= 3) else yr
            return f"{q_yr}年Q{q_num}"
        # Infer previous quarter
        cur_q = (mo - 1) // 3 + 1
        prev_q = 4 if cur_q == 1 else cur_q - 1
        prev_yr = yr - 1 if cur_q == 1 else yr
        return f"{prev_yr}年Q{prev_q}"

    # monthly
    mm = _CN_MONTH_IN_EVENT_RE.search(event_text)
    if mm:
        m_num = _CN_MONTH_MAP.get(mm.group(1), mo)
        m_yr = yr - 1 if (m_num > mo + 1) else yr
        return f"{m_yr}年{m_num}月"

    lag = int(ind.get("period_lag_months", 1))
    total_m = yr * 12 + (mo - 1) - lag
    p_yr, p_mo = divmod(total_m, 12)
    return f"{p_yr}年{p_mo + 1}月"


def match_indicator_for_eco_row(
    row: dict[str, Any],
    indicators: list[dict[str, Any]],
) -> dict[str, Any] | None:
    country = str(row.get("country") or "").strip()
    event = str(row.get("event") or "").strip()
    if not country or not event:
        return None
    for ind in indicators:
        if str(ind.get("eco_country") or "").strip() != country:
            continue
        pats = ind.get("eco_patterns") or []
        if not any(re.search(p, event) for p in pats):
            continue
        excludes = ind.get("eco_exclude") or []
        if any(re.search(p, event) for p in excludes):
            continue
        return ind
    return None


class EcoCalendarAdapter(StructuredSourceAdapter):
    """Fetch recent macro releases (actual vs consensus surprise) + 7-day forward macro calendar via Tushare ``eco_cal``."""

    def fetch(self) -> list[RawFeedItem]:
        registry = load_macro_registry()
        indicators = list(registry.get("indicators") or [])
        cal_cfg = dict(registry.get("calendar") or {})
        cal_countries = set(cal_cfg.get("countries") or ["中国", "美国", "欧元区", "日本"])
        extra_pats = [re.compile(p) for p in (cal_cfg.get("extra_patterns") or [])]
        cal_max = int(cal_cfg.get("max_items", 25))

        today: date = now_utc8().date()
        lookback = max(1, int(self.config.extra.get("lookback_days", 2)))
        horizon = max(1, int(self.config.extra.get("horizon_days", 7)))
        start_s = (today - timedelta(days=lookback)).strftime("%Y%m%d")
        end_s = (today + timedelta(days=horizon)).strftime("%Y%m%d")
        today_iso = today.strftime("%Y-%m-%d")

        rows = tushare_query(
            "eco_cal",
            params={"start_date": start_s, "end_date": end_s},
            fields="date,time,country,event,value,pre_value,fore_value",
            http_fetch=self.http_fetch,
            timeout_sec=self.config.timeout_sec,
        )

        facts = []
        cal_items: list[tuple[str, str, str]] = []
        seen_cal: set[tuple[str, str, str]] = set()

        for r in rows:
            d_iso = norm_date(r.get("date"))
            if not d_iso:
                continue
            tm = str(r.get("time") or "").strip()[:5]
            country = str(r.get("country") or "").strip()
            ev_name = str(r.get("event") or "").strip()
            ind = match_indicator_for_eco_row(r, indicators)

            # 1. Released actual value -> macro_release fact
            val_raw = r.get("value")
            if ind is not None and val_raw not in (None, "", "-", "--") and d_iso <= today_iso:
                scale = float(ind.get("eco_scale", 1.0))
                actual = parse_eco_number(val_raw, scale=scale)
                prev = parse_eco_number(r.get("pre_value"), scale=scale)
                fore = parse_eco_number(r.get("fore_value"), scale=scale)
                if actual is not None:
                    period = infer_macro_period(ind, d_iso, ev_name)
                    rel_time = f"{d_iso} {tm}:00" if len(tm) == 5 else f"{d_iso} 09:30:00"
                    f = build_macro_release(
                        source=self.source_id,
                        indicator_id=str(ind["id"]),
                        indicator_name=str(ind["name"]),
                        country=str(ind["country"]),
                        period=period,
                        actual=actual,
                        unit=str(ind.get("unit") or ""),
                        previous=prev,
                        consensus=fore,
                        surprise_threshold=to_float(ind.get("surprise_threshold")),
                        release_time=rel_time,
                        sectors=list(ind.get("sectors") or []),
                        base_url=str(ind.get("base_url") or ""),
                        origin_market=str(ind.get("origin_market") or "Global_macro"),
                    )
                    if f is not None:
                        facts.append(f)

            # 2. Upcoming high-importance event -> forward 7-day calendar
            if d_iso >= today_iso and country in cal_countries:
                in_cal = bool(ind and ind.get("calendar")) or any(p.search(ev_name) for p in extra_pats)
                if in_cal and val_raw in (None, "", "-", "--"):
                    when = f"{d_iso[5:]} {tm}".strip()
                    label = str(ind["name"]) if ind else ev_name
                    c_disp = str(ind["country"]) if ind else country
                    ck = (when, c_disp, label)
                    if ck not in seen_cal:
                        seen_cal.add(ck)
                        cal_items.append(ck)

        if cal_items:
            cal_items.sort(key=lambda x: x[0])
            cal_f = build_macro_calendar(
                source=self.source_id,
                as_of=today_iso,
                horizon_days=horizon,
                items=cal_items[:cal_max],
            )
            if cal_f is not None:
                facts.insert(0, cal_f)

        return self.emit(facts)
