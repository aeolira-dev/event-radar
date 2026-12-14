"""Primary-source Eastmoney Datacenter structured A-share adapters (SH/SZ/BJ full-market coverage).

All endpoints use ``https://datacenter-web.eastmoney.com/api/data/v1/get`` (pure stdlib JSON,
reachable directly from overseas GitHub Actions runners) and normalize rows into shared
provider-independent builders in ``event_radar.sources.fact_builders`` so identical real-world
facts from SSE / Tushare automatically deduplicate via canonical ``er_fact`` URLs.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode

from event_radar.models import RawFeedItem, now_utc8
from event_radar.sources.fact_builders import (
    build_block_trade,
    build_buyback,
    build_earnings_preannounce,
    build_holder_trade,
    build_margin_market,
    build_northbound,
    build_southbound,
    build_survey,
    build_top_list_inst,
    build_unlock,
    build_unlock_calendar,
)
from event_radar.sources.structured import (
    StructuredSourceAdapter,
    norm_date,
    to_float,
    within_days,
)

logger = logging.getLogger(__name__)

EM_DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
EM_REFERER = "https://data.eastmoney.com/"

_BUYBACK_STAGE_MAP: dict[str, str] = {
    "001": "董事会预案",
    "002": "股东大会通过",
    "003": "实施回购",
    "004": "实施中",
    "005": "完成回购",
    "006": "停止实施",
    "007": "未通过",
}


def _em_headers(ua: str) -> dict[str, str]:
    return {
        "User-Agent": ua or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36",
        "Referer": EM_REFERER,
        "Accept": "application/json, text/plain, */*",
    }


def _em_query(
    http_fetch: Any,
    report_name: str,
    *,
    sort_columns: str,
    sort_types: int = -1,
    page_size: int = 100,
    page_number: int = 1,
    filter_expr: str = "",
    ua: str = "",
    timeout_sec: int = 12,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "reportName": report_name,
        "columns": "ALL",
        "pageSize": page_size,
        "pageNumber": page_number,
        "sortColumns": sort_columns,
        "sortTypes": sort_types,
        "source": "WEB",
        "client": "WEB",
    }
    if filter_expr:
        params["filter"] = filter_expr
    url = f"{EM_DATACENTER_URL}?{urlencode(params)}"
    raw = http_fetch(url, _em_headers(ua), None, timeout_sec)
    payload = json.loads(raw.decode("utf-8", errors="replace"))
    res = payload.get("result")
    if isinstance(res, dict) and isinstance(res.get("data"), list):
        return [r for r in res["data"] if isinstance(r, dict)]
    return []


def _sec_code(row: dict[str, Any]) -> str:
    return str(row.get("SECUCODE") or row.get("DERIVE_SECURITY_CODE") or row.get("SECURITY_CODE") or row.get("DIM_SCODE") or "").strip()


def _sec_name(row: dict[str, Any]) -> str:
    return str(row.get("SECURITY_NAME_ABBR") or row.get("SECURITYSHORTNAME") or row.get("SECURITY_NAME") or "").strip()


def _report_period_label(report_date: Any, qdate: Any = None) -> str:
    if qdate:
        return str(qdate).strip()
    d = norm_date(report_date)
    if len(d) != 10:
        return d
    yr, md = d[:4], d[5:]
    qmap = {"03-31": "Q1", "06-30": "Q2", "09-30": "Q3", "12-31": "Q4"}
    return f"{yr}{qmap.get(md, md)}"


class EastmoneyEarningsAdapter(StructuredSourceAdapter):
    """Fetch A-share earnings pre-announcements (业绩预告) + express reports (业绩快报)."""

    def fetch(self) -> list[RawFeedItem]:
        th = self.thresholds()
        page_size = int(self.config.extra.get("page_size", 100))
        facts = []

        # 1. 业绩预告 (归属于上市公司股东的净利润 PREDICT_FINANCE_CODE='004')
        try:
            rows = _em_query(
                self.http_fetch,
                "RPT_PUBLIC_OP_NEWPREDICT",
                sort_columns="NOTICE_DATE",
                page_size=page_size,
                filter_expr="(PREDICT_FINANCE_CODE='004')",
                ua=self.config.user_agent,
                timeout_sec=self.config.timeout_sec,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Eastmoney forecast query failed: %s", exc)
            rows = []

        seen_keys: set[tuple[str, str, str]] = set()
        for r in rows:
            ann_date = norm_date(r.get("NOTICE_DATE"))
            if not ann_date or not within_days(ann_date, self.lookback_days):
                continue
            code = _sec_code(r)
            if not code:
                continue
            period = _report_period_label(r.get("REPORT_DATE"))
            dedup_k = (code, period, "pre")
            if dedup_k in seen_keys:
                continue
            seen_keys.add(dedup_k)
            f = build_earnings_preannounce(
                source=self.source_id,
                code=code,
                name=_sec_name(r),
                ann_date=ann_date,
                period=period,
                pre_type=str(r.get("PREDICT_TYPE") or "").strip() or "业绩预告",
                change_min_pct=to_float(r.get("ADD_AMP_LOWER")),
                change_max_pct=to_float(r.get("ADD_AMP_UPPER")),
                np_min_yuan=to_float(r.get("PREDICT_AMT_LOWER")),
                np_max_yuan=to_float(r.get("PREDICT_AMT_UPPER")),
                is_express=False,
                th=th,
            )
            if f is not None:
                facts.append(f)

        # 2. 业绩快报
        try:
            exp_rows = _em_query(
                self.http_fetch,
                "RPT_FCI_PERFORMANCEE",
                sort_columns="NOTICE_DATE",
                page_size=min(page_size, 80),
                ua=self.config.user_agent,
                timeout_sec=self.config.timeout_sec,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Eastmoney express query failed: %s", exc)
            exp_rows = []

        for r in exp_rows:
            ann_date = norm_date(r.get("NOTICE_DATE") or r.get("UPDATE_DATE"))
            if not ann_date or not within_days(ann_date, self.lookback_days):
                continue
            code = _sec_code(r)
            if not code:
                continue
            yoy = to_float(r.get("JLRTBZCL"))
            np_val = to_float(r.get("PARENT_NETPROFIT"))
            pre_type = "业绩快报"
            if yoy is not None and yoy < -50:
                pre_type = "大幅下滑"
            elif yoy is not None and yoy >= 50:
                pre_type = "大幅增长"
            f = build_earnings_preannounce(
                source=self.source_id,
                code=code,
                name=_sec_name(r),
                ann_date=ann_date,
                period=_report_period_label(r.get("REPORT_DATE"), r.get("QDATE")),
                pre_type=pre_type,
                change_min_pct=yoy,
                change_max_pct=yoy,
                np_min_yuan=np_val,
                np_max_yuan=np_val,
                is_express=True,
                th=th,
            )
            if f is not None:
                facts.append(f)

        return self.emit(facts)


class EastmoneyBlockTradeAdapter(StructuredSourceAdapter):
    """Fetch SH/SZ/BJ full-market block trades with close price (computes exact discount/premium)."""

    def fetch(self) -> list[RawFeedItem]:
        th = self.thresholds()
        page_size = int(self.config.extra.get("page_size", 200))
        max_pages = int(self.config.extra.get("max_pages", 3))
        grouped: dict[tuple[str, str], dict[str, Any]] = {}

        for page_no in range(1, max_pages + 1):
            rows = _em_query(
                self.http_fetch,
                "RPT_DATA_BLOCKTRADE",
                sort_columns="TRADE_DATE",
                page_size=page_size,
                page_number=page_no,
                ua=self.config.user_agent,
                timeout_sec=self.config.timeout_sec,
            )
            if not rows:
                break
            reached_old = False
            for r in rows:
                tdate = norm_date(r.get("TRADE_DATE"))
                if not tdate:
                    continue
                if not within_days(tdate, self.lookback_days):
                    reached_old = True
                    continue
                code = _sec_code(r)
                if not code:
                    continue
                key = (code, tdate)
                b = grouped.setdefault(
                    key,
                    {"name": _sec_name(r), "close": to_float(r.get("CLOSE_PRICE")), "trades": []},
                )
                if not b["close"] and to_float(r.get("CLOSE_PRICE")):
                    b["close"] = to_float(r.get("CLOSE_PRICE"))
                b["trades"].append(
                    {
                        "price": to_float(r.get("DEAL_PRICE")),
                        "volume": to_float(r.get("DEAL_VOLUME")),
                        "amount": to_float(r.get("DEAL_AMT")),
                        "buyer": str(r.get("BUYER_NAME") or ""),
                        "seller": str(r.get("SELLER_NAME") or ""),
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
                close_price=info["close"],
                th=th,
            )
            if f is not None:
                facts.append(f)
        return self.emit(facts)


class EastmoneyHolderTradeAdapter(StructuredSourceAdapter):
    """Fetch major shareholder increase/decrease filings (重要股东增减持)."""

    def fetch(self) -> list[RawFeedItem]:
        th = self.thresholds()
        page_size = int(self.config.extra.get("page_size", 120))
        rows = _em_query(
            self.http_fetch,
            "RPT_SHARE_HOLDER_INCREASE",
            sort_columns="NOTICE_DATE",
            page_size=page_size,
            ua=self.config.user_agent,
            timeout_sec=self.config.timeout_sec,
        )
        facts = []
        for r in rows:
            ann_date = norm_date(r.get("NOTICE_DATE") or r.get("END_DATE"))
            if not ann_date or not within_days(ann_date, self.lookback_days):
                continue
            code = _sec_code(r)
            if not code:
                continue
            chg_wan = to_float(r.get("CHANGE_NUM"))  # 万股
            shares = abs(chg_wan) * 1e4 if chg_wan is not None else None
            ratio_pct = to_float(r.get("AFTER_CHANGE_RATE"))  # already in %
            avg_price = to_float(r.get("TRADE_AVERAGE_PRICE")) or to_float(r.get("REAL_PRICE")) or to_float(r.get("CLOSE_PRICE"))
            direction = str(r.get("DIRECTION") or "").strip()
            if not direction:
                sym = to_float(r.get("CHANGE_NUM_SYMBOL"))
                direction = "增持" if (sym is not None and sym > 0) else "减持"
            f = build_holder_trade(
                source=self.source_id,
                code=code,
                name=_sec_name(r),
                ann_date=ann_date,
                holder_name=str(r.get("HOLDER_NAME") or "").strip(),
                direction=direction,
                change_shares=shares,
                change_ratio_pct=abs(ratio_pct) if ratio_pct is not None else None,
                avg_price=avg_price,
                th=th,
            )
            if f is not None:
                facts.append(f)
        return self.emit(facts)


class EastmoneyBuybackAdapter(StructuredSourceAdapter):
    """Fetch A-share share buyback plans & progress (股份回购)."""

    def fetch(self) -> list[RawFeedItem]:
        th = self.thresholds()
        page_size = int(self.config.extra.get("page_size", 100))
        rows = _em_query(
            self.http_fetch,
            "RPTA_WEB_GETHGLIST_NEW",
            sort_columns="UPDATEDATE",
            page_size=page_size,
            ua=self.config.user_agent,
            timeout_sec=self.config.timeout_sec,
        )
        facts = []
        for r in rows:
            ann_date = norm_date(r.get("NOTICEDATE") or r.get("UPDATEDATE") or r.get("DIM_DATE"))
            if not ann_date or not within_days(ann_date, self.lookback_days):
                continue
            code = _sec_code(r)
            if not code:
                continue
            prog_code = str(r.get("REPURPROGRESS") or "").strip()
            stage = _BUYBACK_STAGE_MAP.get(prog_code, prog_code or "回购进展")
            f = build_buyback(
                source=self.source_id,
                code=code,
                name=_sec_name(r),
                ann_date=ann_date,
                stage=stage,
                amount_max_yuan=to_float(r.get("REPURAMOUNTLIMIT")),
                amount_min_yuan=to_float(r.get("REPURAMOUNTLOWER")),
                price_cap=to_float(r.get("REPURPRICECAP")),
                executed_amount_yuan=to_float(r.get("REPURAMOUNT")),
                th=th,
            )
            if f is not None:
                facts.append(f)
        return self.emit(facts)


class EastmoneyUnlockAdapter(StructuredSourceAdapter):
    """Fetch upcoming restricted-share unlocks (限售股解禁) + 7-day forward unlock calendar."""

    def fetch(self) -> list[RawFeedItem]:
        th = self.thresholds()
        horizon = int(self.config.extra.get("lookahead_days", 30))
        cal_horizon = int(self.config.extra.get("calendar_days", 7))
        today = now_utc8().date()
        start_s = today.strftime("%Y-%m-%d")
        end_s = (today + timedelta(days=horizon)).strftime("%Y-%m-%d")
        cal_end_s = (today + timedelta(days=cal_horizon)).strftime("%Y-%m-%d")

        rows = _em_query(
            self.http_fetch,
            "RPT_LIFT_STAGE",
            sort_columns="LIFT_MARKET_CAP",
            sort_types=-1,
            page_size=int(self.config.extra.get("page_size", 120)),
            filter_expr=f"(FREE_DATE>='{start_s}')(FREE_DATE<='{end_s}')",
            ua=self.config.user_agent,
            timeout_sec=self.config.timeout_sec,
        )

        facts = []
        cal_items: list[tuple[str, str, float | None]] = []
        for r in rows:
            fdate = norm_date(r.get("FREE_DATE"))
            code = _sec_code(r)
            name = _sec_name(r)
            if not fdate or not code:
                continue
            shares_wan = to_float(r.get("CURRENT_FREE_SHARES"))  # 万股
            mv_wan = to_float(r.get("LIFT_MARKET_CAP"))  # 万元
            ratio_raw = to_float(r.get("TOTAL_RATIO")) or to_float(r.get("FREE_RATIO"))  # decimal (e.g. 0.05 = 5%)
            ratio_pct = (ratio_raw * 100.0) if (ratio_raw is not None and ratio_raw <= 1.0) else ratio_raw
            mv_yuan = mv_wan * 1e4 if mv_wan is not None else None
            shares = shares_wan * 1e4 if shares_wan is not None else None

            f = build_unlock(
                source=self.source_id,
                code=code,
                name=name,
                float_date=fdate,
                float_shares=shares,
                float_ratio_pct=ratio_pct,
                float_mv_yuan=mv_yuan,
                holder_type=str(r.get("FREE_SHARES_TYPE") or "").strip(),
                th=th,
            )
            if f is not None:
                facts.append(f)
            if start_s <= fdate <= cal_end_s and mv_yuan and mv_yuan >= 5e8:
                cal_items.append((fdate, f"{name}({code})", mv_yuan))

        if cal_items:
            cal_items.sort(key=lambda x: -(x[2] or 0.0))
            cal_f = build_unlock_calendar(
                source=self.source_id,
                as_of=start_s,
                horizon_days=cal_horizon,
                items=cal_items[:12],
            )
            if cal_f is not None:
                facts.insert(0, cal_f)

        return self.emit(facts)


class EastmoneyTopListAdapter(StructuredSourceAdapter):
    """Fetch dragon-tiger list (龙虎榜) institutional dedicated-seat net buy/sell."""

    def fetch(self) -> list[RawFeedItem]:
        th = self.thresholds()
        rows = _em_query(
            self.http_fetch,
            "RPT_ORGANIZATION_TRADE_DETAILS",
            sort_columns="TRADE_DATE",
            page_size=int(self.config.extra.get("page_size", 120)),
            ua=self.config.user_agent,
            timeout_sec=self.config.timeout_sec,
        )
        facts = []
        for r in rows:
            tdate = norm_date(r.get("TRADE_DATE"))
            if not tdate or not within_days(tdate, self.lookback_days):
                continue
            code = _sec_code(r)
            if not code:
                continue
            f = build_top_list_inst(
                source=self.source_id,
                code=code,
                name=_sec_name(r),
                trade_date=tdate,
                inst_buy_yuan=to_float(r.get("BUY_AMT")),
                inst_sell_yuan=to_float(r.get("SELL_AMT")),
                reason=str(r.get("EXPLANATION") or "").strip(),
                pct_chg=to_float(r.get("CHANGE_RATE")),
                th=th,
            )
            if f is not None:
                facts.append(f)
        return self.emit(facts)


class EastmoneyMarginAdapter(StructuredSourceAdapter):
    """Fetch SH+SZ total margin financing balance daily summary (两市两融余额)."""

    def fetch(self) -> list[RawFeedItem]:
        th = self.thresholds()
        rows = _em_query(
            self.http_fetch,
            "RPTA_RZRQ_LSHJ",
            sort_columns="DIM_DATE",
            page_size=5,
            ua=self.config.user_agent,
            timeout_sec=self.config.timeout_sec,
        )
        if len(rows) < 2:
            return []
        cur, prev = rows[0], rows[1]
        tdate = norm_date(cur.get("DIM_DATE"))
        if not tdate or not within_days(tdate, max(self.lookback_days, 4)):
            return []
        f = build_margin_market(
            source=self.source_id,
            trade_date=tdate,
            balance_yuan=to_float(cur.get("RZYE")),
            prev_balance_yuan=to_float(prev.get("RZYE")),
            scope="两市",
            th=th,
            always_emit_daily=bool(self.config.extra.get("always_emit_daily", False)),
            margin_ratio_pct=to_float(cur.get("RZYEZB")),
        )
        return self.emit([f] if f is not None else [])


class EastmoneySurveyAdapter(StructuredSourceAdapter):
    """Fetch dense institutional research visits (机构密集调研, aggregated per stock-date)."""

    def fetch(self) -> list[RawFeedItem]:
        th = self.thresholds()
        page_size = int(self.config.extra.get("page_size", 300))
        max_pages = int(self.config.extra.get("max_pages", 4))
        counts: dict[tuple[str, str], dict[str, Any]] = {}

        for page_no in range(1, max_pages + 1):
            rows = _em_query(
                self.http_fetch,
                "RPT_ORG_SURVEYNEW",
                sort_columns="NOTICE_DATE",
                page_size=page_size,
                page_number=page_no,
                ua=self.config.user_agent,
                timeout_sec=self.config.timeout_sec,
            )
            if not rows:
                break
            reached_old = False
            for r in rows:
                ndate = norm_date(r.get("NOTICE_DATE") or r.get("RECEIVE_START_DATE"))
                if not ndate:
                    continue
                if not within_days(ndate, self.lookback_days):
                    reached_old = True
                    continue
                code = _sec_code(r)
                if not code:
                    continue
                sdate = norm_date(r.get("RECEIVE_START_DATE")) or ndate
                key = (code, sdate)
                b = counts.setdefault(key, {"name": _sec_name(r), "orgs": set()})
                org = str(r.get("RECEIVE_OBJECT") or r.get("OBJECT_CODE") or len(b["orgs"])).strip()
                b["orgs"].add(org)
            if reached_old or len(rows) < page_size:
                break

        facts = []
        for (code, sdate), info in sorted(counts.items()):
            f = build_survey(
                source=self.source_id,
                code=code,
                name=info["name"],
                survey_date=sdate,
                org_count=len(info["orgs"]),
                th=th,
            )
            if f is not None:
                facts.append(f)
        return self.emit(facts)


class EastmoneyNorthboundAdapter(StructuredSourceAdapter):
    """Fetch Stock Connect northbound daily turnover / net flow (沪深股通)."""

    def fetch(self) -> list[RawFeedItem]:
        rows = _em_query(
            self.http_fetch,
            "RPT_MUTUAL_DEAL_HISTORY",
            sort_columns="TRADE_DATE",
            page_size=12,
            ua=self.config.user_agent,
            timeout_sec=self.config.timeout_sec,
        )
        by_date: dict[str, dict[str, Any]] = defaultdict(dict)
        for r in rows:
            tdate = norm_date(r.get("TRADE_DATE"))
            mtype = str(r.get("MUTUAL_TYPE") or "").strip()
            if tdate and mtype in ("001", "003", "005"):
                by_date[tdate][mtype] = r

        facts = []
        for tdate in sorted(by_date.keys(), reverse=True):
            if not within_days(tdate, max(self.lookback_days, 4)):
                continue
            bucket = by_date[tdate]
            # 005 is combined northbound; DEAL_AMT is in 百万元 (1e6 RMB)
            row_all = bucket.get("005")
            tov_yuan = None
            net_yuan = None
            if row_all:
                d_amt = to_float(row_all.get("DEAL_AMT"))
                if d_amt is not None and d_amt > 0:
                    tov_yuan = d_amt * 1e6
                n_amt = to_float(row_all.get("NET_DEAL_AMT"))
                if n_amt is not None:
                    net_yuan = n_amt * 1e6
            elif "001" in bucket or "003" in bucket:
                t_sum = sum(to_float(bucket[k].get("DEAL_AMT")) or 0.0 for k in ("001", "003") if k in bucket)
                if t_sum > 0:
                    tov_yuan = t_sum * 1e6
            f = build_northbound(
                source=self.source_id,
                trade_date=tdate,
                net_buy_yuan=net_yuan,
                turnover_yuan=tov_yuan,
            )
            if f is not None:
                facts.append(f)
            break  # emit latest trading day only
        return self.emit(facts)


class EastmoneySouthboundAdapter(StructuredSourceAdapter):
    """Fetch Stock Connect southbound daily net buy & turnover (港股通南向资金)."""

    def fetch(self) -> list[RawFeedItem]:
        rows = _em_query(
            self.http_fetch,
            "RPT_MUTUAL_DEAL_HISTORY",
            sort_columns="TRADE_DATE",
            page_size=24,
            ua=self.config.user_agent,
            timeout_sec=self.config.timeout_sec,
        )
        by_date: dict[str, dict[str, Any]] = defaultdict(dict)
        for r in rows:
            tdate = norm_date(r.get("TRADE_DATE"))
            mtype = str(r.get("MUTUAL_TYPE") or "").strip()
            if tdate and mtype in ("002", "004", "006"):
                by_date[tdate][mtype] = r

        facts = []
        for tdate in sorted(by_date.keys(), reverse=True):
            if not within_days(tdate, max(self.lookback_days, 5)):
                continue
            bucket = by_date[tdate]
            # 006 is combined southbound (沪+深港股通); amounts in 百万元 (1e6 HKD)
            row_all = bucket.get("006")
            tov_hkd = None
            net_hkd = None
            if row_all:
                d_amt = to_float(row_all.get("DEAL_AMT"))
                if d_amt is not None and d_amt > 0:
                    tov_hkd = d_amt * 1e6
                n_amt = to_float(row_all.get("NET_DEAL_AMT"))
                if n_amt is not None:
                    net_hkd = n_amt * 1e6
            elif "002" in bucket or "004" in bucket:
                t_vals = [to_float(bucket[k].get("DEAL_AMT")) for k in ("002", "004") if k in bucket]
                n_vals = [to_float(bucket[k].get("NET_DEAL_AMT")) for k in ("002", "004") if k in bucket]
                if any(v is not None for v in t_vals):
                    tov_hkd = sum(v or 0.0 for v in t_vals) * 1e6
                if any(v is not None for v in n_vals):
                    net_hkd = sum(v or 0.0 for v in n_vals) * 1e6
            f = build_southbound(
                source=self.source_id,
                trade_date=tdate,
                net_buy_hkd=net_hkd,
                turnover_hkd=tov_hkd,
            )
            if f is not None:
                facts.append(f)
            break  # emit latest trading day only
        return self.emit(facts)
