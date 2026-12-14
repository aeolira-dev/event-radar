"""Primary-source Shanghai Stock Exchange (SSE) structured data adapters.

Directly queries ``query.sse.com.cn`` JSON endpoints (pure stdlib, reachable from overseas CI runners):
- ``SseBlockTradeAdapter``: daily block-trade details (aggregated per stock-day via ``build_block_trade``).
- ``SseEtfShareAdapter``: daily ETF total fund shares (latest vs prior stat date via ``build_etf_share_change``).
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode

from event_radar.models import RawFeedItem, now_utc8
from event_radar.sources.fact_builders import build_block_trade, build_etf_share_change
from event_radar.sources.structured import (
    StructuredSourceAdapter,
    norm_date,
        to_float,
    within_days,
)

logger = logging.getLogger(__name__)

SSE_COMMON_QUERY = "https://query.sse.com.cn/commonQuery.do"
SSE_REFERER = "https://www.sse.com.cn/"

# Core SSE broad-market & flagship thematic ETFs to track when no explicit list is configured.
DEFAULT_SSE_ETFS: tuple[str, ...] = (
    "510300",  # 沪深300ETF
    "510050",  # 上证50ETF
    "510500",  # 中证500ETF
    "512100",  # 中证1000ETF
    "588000",  # 科创50ETF
    "512480",  # 半导体ETF
    "515880",  # 通信ETF
    "512720",  # 计算机ETF
    "512000",  # 券商ETF
    "512800",  # 银行ETF
    "512010",  # 医药ETF
    "516160",  # 新能源ETF
    "518880",  # 黄金ETF
    "513180",  # 恒生科技ETF
    "513100",  # 纳指ETF
)


def _sse_headers(ua: str) -> dict[str, str]:
    return {
        "User-Agent": ua or "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36",
        "Referer": SSE_REFERER,
        "Accept": "application/json, text/javascript, */*; q=0.01",
    }


def _sse_query(
    http_fetch: Any,
    params: dict[str, Any],
    *,
    ua: str = "",
    timeout_sec: int = 12,
) -> list[dict[str, Any]]:
    url = f"{SSE_COMMON_QUERY}?{urlencode(params)}"
    raw = http_fetch(url, _sse_headers(ua), None, timeout_sec)
    payload = json.loads(raw.decode("utf-8", errors="replace"))
    res = payload.get("result")
    if isinstance(res, list):
        return [r for r in res if isinstance(r, dict)]
    if isinstance(res, dict) and isinstance(res.get("data"), list):
        return [r for r in res["data"] if isinstance(r, dict)]
    return []


class SseBlockTradeAdapter(StructuredSourceAdapter):
    """Fetch SSE daily block-trade details directly from query.sse.com.cn."""

    def fetch(self) -> list[RawFeedItem]:
        page_size = int(self.config.extra.get("page_size", 200))
        max_pages = int(self.config.extra.get("max_pages", 3))
        th = self.thresholds()
        grouped: dict[tuple[str, str], dict[str, Any]] = {}

        for page_no in range(1, max_pages + 1):
            params = {
                "sqlId": "COMMON_SSE_XXPL_JYXXPL_DZJYXX_L_1",
                "isPagination": "true",
                "pageHelp.pageSize": page_size,
                "pageHelp.pageNo": page_no,
            }
            try:
                rows = _sse_query(self.http_fetch, params, ua=self.config.user_agent, timeout_sec=self.config.timeout_sec)
            except Exception as exc:  # noqa: BLE001
                if page_no == 1:
                    raise
                logger.debug("SSE block trade page %d failed: %s", page_no, exc)
                break
            if not rows:
                break

            reached_old = False
            for r in rows:
                tdate = norm_date(r.get("tradedate") or r.get("TRADE_DATE"))
                if not tdate:
                    continue
                if not within_days(tdate, self.lookback_days):
                    reached_old = True
                    continue
                code = str(r.get("stockid") or "").strip()
                if not code:
                    continue
                name = str(r.get("abbrname") or "").strip()
                price = to_float(r.get("tradeprice"))
                amt_wan = to_float(r.get("tradeamount"))  # SSE returns 万元
                qty_wan = to_float(r.get("tradeqty"))  # SSE returns 万股
                key = (f"{code}.SH" if len(code) == 6 and code.isdigit() else code, tdate)
                bucket = grouped.setdefault(key, {"name": name, "trades": []})
                if name and not bucket["name"]:
                    bucket["name"] = name
                bucket["trades"].append(
                    {
                        "price": price,
                        "amount": amt_wan * 1e4 if amt_wan is not None else None,
                        "volume": qty_wan * 1e4 if qty_wan is not None else None,
                        "buyer": str(r.get("branchbuy") or "").strip(),
                        "seller": str(r.get("branchsell") or "").strip(),
                    }
                )
            if reached_old or len(rows) < page_size:
                break

        facts = []
        for (code, tdate), info in sorted(grouped.items()):
            f = build_block_trade(
                source=self.source_id,
                code=code,
                name=info["name"],
                trade_date=tdate,
                trades=info["trades"],
                close_price=None,  # SSE block-trade endpoint omits close; triggers on huge_amount_yuan
                th=th,
            )
            if f is not None:
                facts.append(f)
        return self.emit(facts)


class SseEtfShareAdapter(StructuredSourceAdapter):
    """Fetch SSE daily ETF total fund shares (latest vs prior trading day) directly from query.sse.com.cn."""

    def _fetch_date(self, stat_date: str) -> dict[str, tuple[str, float]]:
        params = {
            "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
            "isPagination": "true",
            "pageHelp.pageSize": 1000,
            "pageHelp.pageNo": 1,
            "STAT_DATE": stat_date,
        }
        rows = _sse_query(self.http_fetch, params, ua=self.config.user_agent, timeout_sec=self.config.timeout_sec)
        out: dict[str, tuple[str, float]] = {}
        for r in rows:
            code = str(r.get("SEC_CODE") or "").strip()
            vol_wan = to_float(r.get("TOT_VOL"))  # 万份
            if code and vol_wan is not None and vol_wan > 0:
                out[code] = (str(r.get("SEC_NAME") or "").strip(), vol_wan * 1e4)
        return out

    def fetch(self) -> list[RawFeedItem]:
        explicit_codes = self.config.extra.get("etf_codes")
        if explicit_codes:
            watch_codes = {str(c).split(".")[0].strip() for c in explicit_codes if str(c).strip()}
        else:
            watch_codes = set(DEFAULT_SSE_ETFS)
            try:
                from event_radar.config import SectorMap

                for etf_code in SectorMap.load().by_etf:
                    if etf_code.endswith(".SH"):
                        watch_codes.add(etf_code.split(".")[0])
            except Exception:  # noqa: BLE001
                pass
        th = self.thresholds()

        # First call without STAT_DATE to learn the latest published date, then probe recent dates for prior day.
        probe_rows = _sse_query(
            self.http_fetch,
            {
                "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
                "isPagination": "true",
                "pageHelp.pageSize": 20,
                "pageHelp.pageNo": 1,
            },
            ua=self.config.user_agent,
            timeout_sec=self.config.timeout_sec,
        )
        dates_found = sorted({norm_date(r.get("STAT_DATE")) for r in probe_rows if norm_date(r.get("STAT_DATE"))}, reverse=True)
        if not dates_found:
            return []
        latest_date = dates_found[0]
        if not within_days(latest_date, max(self.lookback_days, 5)):
            return []

        today_map = self._fetch_date(latest_date)
        if not today_map:
            return []

        # Walk back up to 7 calendar days to find the immediately preceding trading day with share data.
        prev_map: dict[str, tuple[str, float]] = {}
        base_d = now_utc8().date()
        try:
            y, m, d = (int(x) for x in latest_date.split("-"))
            base_d = base_d.replace(year=y, month=m, day=d)
        except ValueError:
            pass
        for back in range(1, 8):
            cand = (base_d - timedelta(days=back)).strftime("%Y-%m-%d")
            try:
                m_prev = self._fetch_date(cand)
            except Exception:  # noqa: BLE001
                continue
            if m_prev:
                prev_map = m_prev
                break
        if not prev_map:
            return []

        facts = []
        by_code = defaultdict(tuple)
        for code, (name, shares_now) in today_map.items():
            if watch_codes and code not in watch_codes:
                continue
            prev_entry = prev_map.get(code)
            if not prev_entry:
                continue
            by_code[code] = (name or prev_entry[0], shares_now, prev_entry[1])

        for code in sorted(by_code):
            name, shares_now, shares_prev = by_code[code]
            f = build_etf_share_change(
                source=self.source_id,
                code=f"{code}.SH",
                name=name,
                trade_date=latest_date,
                shares_today=shares_now,
                shares_prev=shares_prev,
                price=None,
                th=th,
            )
            if f is not None:
                facts.append(f)
        return self.emit(facts)
