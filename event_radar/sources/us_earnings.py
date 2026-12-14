"""US key tech/AI/China-ADR earnings releases & optional Nasdaq consensus surprise / calendar adapters.

- ``UsEarningsEastmoneyAdapter``: queries Eastmoney ``RPT_USF10_FN_GMAININDICATOR`` (directly reachable
  from overseas CI runners) for a curated high-signal watchlist of US AI/semi/cloud & China ADR leaders.
- ``NasdaqEarningsAdapter``: queries ``api.nasdaq.com/api/calendar/earnings`` for EPS consensus beat/miss
  and 7-day forward earnings calendar; skips cleanly via ``SourceSkippedError`` if blocked (403/timeout)
  on datacenter IPs (works on residential/VPS nodes).
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from event_radar.models import RawFeedItem, now_utc8
from event_radar.sources.base import SourceSkippedError
from event_radar.sources.eastmoney_data import EM_DATACENTER_URL, _em_headers
from event_radar.sources.fact_builders import build_earnings_calendar_us, build_earnings_surprise_us
from event_radar.sources.structured import (
    StructuredFact,
    StructuredSourceAdapter,
    fmt_pct,
    fmt_usd,
    norm_date,
    to_float,
    within_days,
)

logger = logging.getLogger(__name__)

# Curated high-signal US AI/semi/cloud/bigtech + China ADR watchlist (ticker -> (zh_name, SW sectors))
US_EARNINGS_WATCHLIST: dict[str, tuple[str, list[str]]] = {
    "NVDA": ("英伟达", ["电子", "通信"]),
    "AAPL": ("苹果", ["电子"]),
    "MSFT": ("微软", ["计算机"]),
    "GOOGL": ("Alphabet", ["计算机", "传媒"]),
    "AMZN": ("亚马逊", ["计算机"]),
    "META": ("Meta", ["传媒", "计算机"]),
    "TSLA": ("特斯拉", ["汽车", "机械设备"]),
    "AVGO": ("博通", ["电子", "通信"]),
    "AMD": ("AMD", ["电子"]),
    "TSM": ("台积电", ["电子"]),
    "ASML": ("ASML", ["电子"]),
    "MU": ("美光科技", ["电子"]),
    "ORCL": ("甲骨文", ["计算机"]),
    "PLTR": ("Palantir", ["计算机"]),
    "ANET": ("Arista", ["通信"]),
    "VRT": ("维谛技术", ["电力设备", "机械设备"]),
    "SMCI": ("超微电脑", ["计算机", "电子"]),
    "DELL": ("戴尔科技", ["计算机"]),
    "COHR": ("Coherent", ["通信"]),
    "LITE": ("Lumentum", ["通信"]),
    "APH": ("安费诺", ["通信", "电子"]),
    "ARM": ("Arm", ["电子"]),
    "QCOM": ("高通", ["电子"]),
    "INTC": ("英特尔", ["电子"]),
    "MRVL": ("迈威尔", ["电子", "通信"]),
    "AMAT": ("应用材料", ["电子"]),
    "LRCX": ("泛林集团", ["电子"]),
    "CRWD": ("CrowdStrike", ["计算机"]),
    "APP": ("AppLovin", ["传媒", "计算机"]),
    "ADBE": ("Adobe", ["计算机"]),
    "CRM": ("Salesforce", ["计算机"]),
    "BABA": ("阿里巴巴", ["商贸零售", "计算机"]),
    "BIDU": ("百度", ["计算机", "传媒"]),
    "PDD": ("拼多多", ["商贸零售"]),
    "JD": ("京东", ["商贸零售"]),
    "NTES": ("网易", ["传媒"]),
    "LI": ("理想汽车", ["汽车"]),
    "XPEV": ("小鹏汽车", ["汽车"]),
    "NIO": ("蔚来", ["汽车"]),
    "GDS": ("万国数据", ["通信", "计算机"]),
    "VNET": ("世纪互联", ["通信", "计算机"]),
}


class UsEarningsEastmoneyAdapter(StructuredSourceAdapter):
    """Fetch recent quarterly/annual earnings releases for key US AI/tech/China-ADR leaders via Eastmoney."""

    def fetch(self) -> list[RawFeedItem]:
        tickers = [str(t).upper().strip() for t in (self.config.extra.get("tickers") or list(US_EARNINGS_WATCHLIST.keys()))]
        lookback = max(2, int(self.config.extra.get("lookback_days", 5)))
        in_clause = ",".join(f'"{t}"' for t in tickers)
        params = {
            "reportName": "RPT_USF10_FN_GMAININDICATOR",
            "columns": "SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,NOTICE_DATE,REPORT_DATE,REPORT_TYPE,BASIC_EPS,BASIC_EPS_YOY,OPERATE_INCOME,OPERATE_INCOME_YOY,PARENT_HOLDER_NETPROFIT,PARENT_HOLDER_NETPROFIT_YOY",
            "pageSize": 100,
            "pageNumber": 1,
            "sortColumns": "NOTICE_DATE,REPORT_DATE",
            "sortTypes": "-1,-1",
            "filter": f"(SECURITY_CODE in ({in_clause}))",
            "source": "WEB",
            "client": "WEB",
        }
        url = f"{EM_DATACENTER_URL}?{urlencode(params)}"
        raw = self.http_fetch(url, _em_headers(self.config.user_agent), None, self.config.timeout_sec)
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        rows = (payload.get("result") or {}).get("data") or []

        # Keep only the newest REPORT_DATE per (ticker, NOTICE_DATE) to discard prior-year comparative rows
        latest_by_notice: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            ndate = norm_date(r.get("NOTICE_DATE"))
            ticker = str(r.get("SECURITY_CODE") or "").upper().strip()
            rdate = norm_date(r.get("REPORT_DATE"))
            if not ndate or not ticker or not within_days(ndate, lookback):
                continue
            key = (ticker, ndate)
            prev = latest_by_notice.get(key)
            if prev is None or rdate > norm_date(prev.get("REPORT_DATE")):
                latest_by_notice[key] = r

        facts = []
        for (ticker, ndate), r in sorted(latest_by_notice.items(), key=lambda kv: kv[0][1], reverse=True):
            zh_name, sectors = US_EARNINGS_WATCHLIST.get(ticker, (str(r.get("SECURITY_NAME_ABBR") or ticker), []))
            period = str(r.get("REPORT_TYPE") or norm_date(r.get("REPORT_DATE"))[:7]).strip()
            eps = to_float(r.get("BASIC_EPS"))
            eps_yoy = to_float(r.get("BASIC_EPS_YOY"))
            rev = to_float(r.get("OPERATE_INCOME"))
            rev_yoy = to_float(r.get("OPERATE_INCOME_YOY"))
            np_yoy = to_float(r.get("PARENT_HOLDER_NETPROFIT_YOY"))

            bits: list[str] = []
            nums: list[str] = []
            if rev is not None:
                rev_txt = f"营收{fmt_usd(rev)}" + (f"（同比{fmt_pct(rev_yoy)}）" if rev_yoy is not None else "")
                bits.append(rev_txt)
                nums.append(f"营收{fmt_usd(rev)}")
                if rev_yoy is not None:
                    nums.append(f"营收同比{fmt_pct(rev_yoy)}")
            if eps is not None:
                eps_txt = f"EPS {eps:.2f}美元" + (f"（同比{fmt_pct(eps_yoy)}）" if eps_yoy is not None else "")
                bits.append(eps_txt)
                nums.append(f"EPS {eps:.2f}")
            if not bits:
                continue

            metric_for_pol = eps_yoy if eps_yoy is not None else (np_yoy if np_yoy is not None else rev_yoy)
            if metric_for_pol is not None and metric_for_pol >= 20:
                polarity = "positive"
                is_unexp = metric_for_pol >= 50
            elif metric_for_pol is not None and metric_for_pol <= -20:
                polarity = "negative"
                is_unexp = metric_for_pol <= -40
            else:
                polarity = "neutral"
                is_unexp = False

            ev_type = "risk_negative" if (polarity == "negative" and is_unexp) else "earnings_surprise"
            facts.append(
                StructuredFact(
                    source=self.source_id,
                    fact_kind="earnings_surprise_us",
                    fact_key=f"{ticker}:{period}",
                    title=f"{zh_name}({ticker}) 披露{period}财报：{'，'.join(bits)}",
                    snippet=f"{zh_name}({ticker})于{ndate}披露{period}财务报告，{'；'.join(bits)}。",
                    event_type=ev_type,
                    published_at=f"{ndate} 08:00:00",
                    origin_market="US_tech",
                    fact_polarity=polarity,
                    is_unexpected=is_unexp,
                    impact_scope="company",
                    a_share_link_level="core_supply_chain" if sectors else "theme_only",
                    sectors=list(sectors),
                    stock_codes=[ticker],
                    tags=["美股财报", ticker, "高增长" if polarity == "positive" else "财报披露"],
                    entities=[zh_name, ticker],
                    key_numbers=nums[:5],
                    numbers={"eps": eps, "eps_yoy": eps_yoy, "rev_yoy": rev_yoy},
                )
            )
        return self.emit(facts)


def _parse_dollar(raw: Any) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip().replace("$", "").replace(",", "")
    if not s or s.upper() in ("N/A", "NONE", "--"):
        return None
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    return to_float(s)


def _parse_mktcap_usd(raw: Any) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip().replace("$", "").replace(",", "")
    return to_float(s)


class NasdaqEarningsAdapter(StructuredSourceAdapter):
    """Fetch Nasdaq US earnings EPS surprise & 7-day forward calendar (skips cleanly if 403/timeout on CI)."""

    def fetch(self) -> list[RawFeedItem]:
        th = self.thresholds()
        today = now_utc8().date()
        horizon = int(self.config.extra.get("horizon_days", 7))
        min_mktcap = float(self.config.extra.get("min_market_cap_usd", 2e10))
        hdrs = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": "https://www.nasdaq.com",
            "Referer": "https://www.nasdaq.com/",
        }

        facts = []
        cal_items: list[tuple[str, str, float | None]] = []
        any_ok = False
        last_err: Exception | None = None

        # Check yesterday/today for reported surprises + next `horizon` days for calendar
        for off in range(-1, horizon + 1):
            d_iso = (today + timedelta(days=off)).strftime("%Y-%m-%d")
            url = f"https://api.nasdaq.com/api/calendar/earnings?date={d_iso}"
            try:
                raw = self.http_fetch(url, hdrs, None, self.config.timeout_sec)
                data = json.loads(raw.decode("utf-8", errors="replace"))
                any_ok = True
            except (HTTPError, URLError, TimeoutError, OSError) as exc:
                last_err = exc
                if not any_ok and off == -1:
                    raise SourceSkippedError(f"Nasdaq earnings API blocked/unreachable from this runner: {exc}") from exc
                continue

            rows = ((data.get("data") or {}).get("rows")) or []
            for r in rows:
                ticker = str(r.get("symbol") or "").upper().strip()
                if not ticker:
                    continue
                in_watch = ticker in US_EARNINGS_WATCHLIST
                mcap = _parse_mktcap_usd(r.get("marketCap"))
                if not in_watch and (not mcap or mcap < min_mktcap):
                    continue
                zh_name, sectors = US_EARNINGS_WATCHLIST.get(ticker, (str(r.get("name") or ticker), []))
                eps_act = _parse_dollar(r.get("eps"))
                eps_est = _parse_dollar(r.get("epsForecast"))
                if off <= 0 and eps_act is not None and eps_est is not None:
                    period = str(r.get("fiscalQuarterEnding") or d_iso[:7]).strip()
                    f = build_earnings_surprise_us(
                        source=self.source_id,
                        ticker=ticker,
                        company=zh_name,
                        period=period,
                        report_date=d_iso,
                        eps_actual=eps_act,
                        eps_consensus=eps_est,
                        sectors=sectors,
                        th=th,
                    )
                    if f is not None:
                        facts.append(f)
                elif off >= 0:
                    cal_items.append((d_iso[5:], f"{zh_name}({ticker})", mcap))

        if not any_ok and last_err is not None:
            raise SourceSkippedError(f"Nasdaq earnings API unavailable: {last_err}")

        if cal_items:
            cal_items.sort(key=lambda x: -(x[2] or 0.0))
            cal_f = build_earnings_calendar_us(
                source=self.source_id,
                as_of=today.strftime("%Y-%m-%d"),
                horizon_days=horizon,
                items=cal_items[:12],
            )
            if cal_f is not None:
                facts.insert(0, cal_f)

        return self.emit(facts)
