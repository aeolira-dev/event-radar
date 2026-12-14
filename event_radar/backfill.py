"""Verifiable-timestamp historical structured & announcement backfill engine (strict PIT, zero LLM).

Breaks the multi-month cold-start wait for quantitative event-driven research by backfilling ONLY
sources whose upstream APIs provide verifiable disclosure/trade dates:
- Eastmoney Datacenter: earnings pre-announcements, institutional top-list, holder trades,
  buybacks, block trades, margin financing, northbound/southbound, broker research ratings.
- Tushare Pro (optional token): limit-up/down market breadth (`limit_list_d`), THS sector money flow.
- CNINFO: historical A-share announcements filtered to high-signal disclosure categories.

Strict PIT Guardrails:
1. Date-only historical disclosures/trade-date tables are stamped conservatively at `20:00:00+08:00`
   on `ann_date`/`trade_date`, ensuring `T1` is ALWAYS strictly the next trading day (zero lookahead).
2. All records carry `source = "backfill:<provider>:<kind>"` so live-crawled PIT news audits and
   historical structured backfills can be analyzed separately or together cleanly.
3. Zero LLM calls: structured tables freeze deterministically as `struct-v1`; CNINFO uses `rule-fallback-v2`.
"""

from __future__ import annotations

import json
import logging
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from event_radar.config import SectorMap
from event_radar.extractor import RuleFallbackExtractor
from event_radar.models import UTC_PLUS_8, L0Event, L1Fact, RawFeedItem
from event_radar.security import SecretLeakGuard
from event_radar.sources.base import HttpFetchFn, default_http_fetch
from event_radar.sources.eastmoney_data import (
    _BUYBACK_STAGE_MAP,
    _em_headers,
    _em_query,
    _report_period_label,
    _sec_code,
    _sec_name,
)
from event_radar.sources.eastmoney_reports import EM_REPORT_LIST_URL, _is_downgrade, _is_upgrade
from event_radar.sources.fact_builders import (
    build_block_trade,
    build_buyback,
    build_earnings_preannounce,
    build_holder_trade,
    build_margin_market,
    build_market_sentiment,
    build_northbound,
    build_research_rating,
    build_sector_flow,
    build_southbound,
    build_top_list_inst,
)
from event_radar.sources.structured import (
    STRUCT_METADATA_KEY,
    StructuredFact,
    build_structured_l1,
    norm_date,
    to_float,
)
from event_radar.sources.tushare_client import tushare_query, tushare_token
from event_radar.storage import JsonlArchiveStore

logger = logging.getLogger(__name__)

VALID_BACKFILL_SOURCES: tuple[str, ...] = (
    "em_earnings",
    "em_top_list",
    "em_holder",
    "em_buyback",
    "em_block",
    "em_margin",
    "em_northbound",
    "em_southbound",
    "em_research",
    "tushare_sentiment",
    "tushare_sector_flow",
    "cninfo",
)

DEFAULT_BACKFILL_SOURCES: tuple[str, ...] = (
    "em_earnings",
    "em_top_list",
    "em_holder",
    "em_buyback",
    "em_margin",
    "em_northbound",
    "em_southbound",
)

CNINFO_HIS_URL = "http://www.cninfo.com.cn/new/hisAnnouncement/query"


def _conservative_captured_at(iso_day: str, hhmmss: str = "20:00:00") -> str:
    """Stamp date-only historical disclosures conservatively after close so T1 is strictly next trading day."""
    return f"{iso_day}T{hhmmss}+08:00"


def _fact_to_pit_pair(
    fact: StructuredFact,
    captured_day: str,
    *,
    sector_map: SectorMap,
    hhmmss: str = "20:00:00",
) -> tuple[L0Event, L1Fact]:
    raw = fact.to_raw_item()
    cap_iso = _conservative_captured_at(captured_day, hhmmss)
    ev = raw.to_l0_event(captured_at=cap_iso)
    l1 = build_structured_l1(
        event=ev,
        payload=raw.metadata[STRUCT_METADATA_KEY],
        sector_map=sector_map,
    )
    return ev, l1


def _paginate_em(
    http_fetch: HttpFetchFn,
    report_name: str,
    *,
    sort_columns: str,
    filter_expr: str = "",
    page_size: int = 200,
    max_pages: int = 10,
    timeout_sec: int = 15,
    delay_sec: float = 0.15,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for pno in range(1, max_pages + 1):
        if pno > 1 and delay_sec > 0:
            time.sleep(delay_sec)
        part = _em_query(
            http_fetch,
            report_name,
            sort_columns=sort_columns,
            page_size=page_size,
            page_number=pno,
            filter_expr=filter_expr,
            timeout_sec=timeout_sec,
        )
        if not part:
            break
        rows.extend(part)
        if len(part) < page_size:
            break
    return rows


def backfill_em_earnings(
    date_from: str,
    date_to: str,
    *,
    http_fetch: HttpFetchFn,
    sector_map: SectorMap,
    max_pages: int = 15,
) -> list[tuple[L0Event, L1Fact]]:
    source_id = "backfill:em:earnings_preannounce"
    f_expr = f"(PREDICT_FINANCE_CODE='004')(NOTICE_DATE>='{date_from}')(NOTICE_DATE<='{date_to}')"
    rows = _paginate_em(
        http_fetch,
        "RPT_PUBLIC_OP_NEWPREDICT",
        sort_columns="NOTICE_DATE",
        filter_expr=f_expr,
        page_size=200,
        max_pages=max_pages,
    )
    out: list[tuple[L0Event, L1Fact]] = []
    seen: set[tuple[str, str]] = set()
    for r in rows:
        ann_d = norm_date(r.get("NOTICE_DATE"))
        code = _sec_code(r)
        if not ann_d or not code or not (date_from <= ann_d <= date_to):
            continue
        period = _report_period_label(r.get("REPORT_DATE"))
        if (code, period) in seen:
            continue
        seen.add((code, period))
        f = build_earnings_preannounce(
            source=source_id,
            code=code,
            name=_sec_name(r),
            ann_date=ann_d,
            period=period,
            pre_type=str(r.get("PREDICT_TYPE") or "").strip() or "业绩预告",
            change_min_pct=to_float(r.get("ADD_AMP_LOWER")),
            change_max_pct=to_float(r.get("ADD_AMP_UPPER")),
            np_min_yuan=to_float(r.get("PREDICT_AMT_LOWER")),
            np_max_yuan=to_float(r.get("PREDICT_AMT_UPPER")),
        )
        if f is not None:
            out.append(_fact_to_pit_pair(f, ann_d, sector_map=sector_map))
    return out


def backfill_em_top_list(
    date_from: str,
    date_to: str,
    *,
    http_fetch: HttpFetchFn,
    sector_map: SectorMap,
    max_pages: int = 15,
) -> list[tuple[L0Event, L1Fact]]:
    source_id = "backfill:em:top_list_inst"
    f_expr = f"(TRADE_DATE>='{date_from}')(TRADE_DATE<='{date_to}')"
    rows = _paginate_em(
        http_fetch,
        "RPT_ORGANIZATION_TRADE_DETAILS",
        sort_columns="TRADE_DATE",
        filter_expr=f_expr,
        page_size=200,
        max_pages=max_pages,
    )
    out: list[tuple[L0Event, L1Fact]] = []
    for r in rows:
        td = norm_date(r.get("TRADE_DATE"))
        code = _sec_code(r)
        if not td or not code or not (date_from <= td <= date_to):
            continue
        f = build_top_list_inst(
            source=source_id,
            code=code,
            name=_sec_name(r),
            trade_date=td,
            inst_buy_yuan=to_float(r.get("BUY_AMT")),
            inst_sell_yuan=to_float(r.get("SELL_AMT")),
            reason=str(r.get("EXPLANATION") or "").strip(),
            pct_chg=to_float(r.get("CHANGE_RATE")),
        )
        if f is not None:
            out.append(_fact_to_pit_pair(f, td, sector_map=sector_map))
    return out


def backfill_em_holder(
    date_from: str,
    date_to: str,
    *,
    http_fetch: HttpFetchFn,
    sector_map: SectorMap,
    max_pages: int = 12,
) -> list[tuple[L0Event, L1Fact]]:
    source_id = "backfill:em:holder_trade"
    f_expr = f"(NOTICE_DATE>='{date_from}')(NOTICE_DATE<='{date_to}')"
    rows = _paginate_em(
        http_fetch,
        "RPT_SHARE_HOLDER_INCREASE",
        sort_columns="NOTICE_DATE",
        filter_expr=f_expr,
        page_size=200,
        max_pages=max_pages,
    )
    out: list[tuple[L0Event, L1Fact]] = []
    for r in rows:
        ann_d = norm_date(r.get("NOTICE_DATE") or r.get("END_DATE"))
        code = _sec_code(r)
        if not ann_d or not code or not (date_from <= ann_d <= date_to):
            continue
        chg_wan = to_float(r.get("CHANGE_NUM"))
        shares = abs(chg_wan) * 1e4 if chg_wan is not None else None
        ratio_pct = to_float(r.get("AFTER_CHANGE_RATE"))
        if ratio_pct is None:
            ratio_pct = to_float(r.get("CHANGE_RATIO"))
        avg_price = (
            to_float(r.get("TRADE_AVERAGE_PRICE"))
            or to_float(r.get("REAL_PRICE"))
            or to_float(r.get("AVERAGE_PRICE"))
            or to_float(r.get("CLOSE_PRICE"))
        )
        direction = str(r.get("DIRECTION") or "").strip()
        if not direction:
            sym = to_float(r.get("CHANGE_NUM_SYMBOL"))
            direction = "增持" if (sym is not None and sym > 0) else "减持"
        f = build_holder_trade(
            source=source_id,
            code=code,
            name=_sec_name(r),
            ann_date=ann_d,
            holder_name=str(r.get("HOLDER_NAME") or "").strip(),
            direction=direction,
            change_shares=shares,
            change_ratio_pct=abs(ratio_pct) if ratio_pct is not None else None,
            avg_price=avg_price,
            holder_type=str(r.get("HOLDER_TYPE") or "").strip(),
        )
        if f is not None:
            out.append(_fact_to_pit_pair(f, ann_d, sector_map=sector_map))
    return out


def backfill_em_buyback(
    date_from: str,
    date_to: str,
    *,
    http_fetch: HttpFetchFn,
    sector_map: SectorMap,
    max_pages: int = 12,
) -> list[tuple[L0Event, L1Fact]]:
    source_id = "backfill:em:buyback"
    f_expr = f"(DIM_TRADEDATE>='{date_from}')(DIM_TRADEDATE<='{date_to}')"
    rows = _paginate_em(
        http_fetch,
        "RPTA_WEB_GETHGLIST_NEW",
        sort_columns="DIM_TRADEDATE",
        filter_expr=f_expr,
        page_size=200,
        max_pages=max_pages,
    )
    out: list[tuple[L0Event, L1Fact]] = []
    for r in rows:
        ann_d = norm_date(r.get("DIM_TRADEDATE") or r.get("UPDATEDATE"))
        code = _sec_code(r)
        if not ann_d or not code or not (date_from <= ann_d <= date_to):
            continue
        raw_stage = str(r.get("REPURPROGRESS") or "").strip()
        stage = _BUYBACK_STAGE_MAP.get(raw_stage, raw_stage or "回购")
        f = build_buyback(
            source=source_id,
            code=code,
            name=_sec_name(r),
            ann_date=ann_d,
            stage=stage,
            amount_max_yuan=to_float(r.get("REPURAMOUNTLIMIT")),
            amount_min_yuan=to_float(r.get("REPURAMOUNTLOWER")),
            price_cap=to_float(r.get("REPURPRICECAP")),
            executed_amount_yuan=to_float(r.get("REPURAMOUNT")),
        )
        if f is not None:
            out.append(_fact_to_pit_pair(f, ann_d, sector_map=sector_map))
    return out


def backfill_em_block(
    date_from: str,
    date_to: str,
    *,
    http_fetch: HttpFetchFn,
    sector_map: SectorMap,
    max_pages: int = 15,
) -> list[tuple[L0Event, L1Fact]]:
    source_id = "backfill:em:block_trade"
    f_expr = f"(TRADE_DATE>='{date_from}')(TRADE_DATE<='{date_to}')"
    rows = _paginate_em(
        http_fetch,
        "RPT_DATA_BLOCKTRADE",
        sort_columns="TRADE_DATE",
        filter_expr=f_expr,
        page_size=200,
        max_pages=max_pages,
    )
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        td = norm_date(r.get("TRADE_DATE"))
        code = _sec_code(r)
        if not td or not code or not (date_from <= td <= date_to):
            continue
        b = grouped.setdefault((code, td), {"name": _sec_name(r), "close": to_float(r.get("CLOSE_PRICE")), "trades": []})
        amt_wan = to_float(r.get("DEAL_AMT"))
        vol_wan = to_float(r.get("DEAL_VOLUME"))
        b["trades"].append(
            {
                "price": to_float(r.get("DEAL_PRICE")),
                "amount": amt_wan * 1e4 if amt_wan is not None else None,
                "volume": vol_wan * 1e4 if vol_wan is not None else None,
                "buyer": str(r.get("BUYER_NAME") or "").strip(),
                "seller": str(r.get("SELLER_NAME") or "").strip(),
            }
        )
    out: list[tuple[L0Event, L1Fact]] = []
    for (code, td), info in sorted(grouped.items()):
        f = build_block_trade(
            source=source_id,
            code=code,
            name=info["name"],
            trade_date=td,
            trades=info["trades"],
            close_price=info["close"],
        )
        if f is not None:
            out.append(_fact_to_pit_pair(f, td, sector_map=sector_map))
    return out


def backfill_em_margin(
    date_from: str,
    date_to: str,
    *,
    http_fetch: HttpFetchFn,
    sector_map: SectorMap,
    max_pages: int = 6,
) -> list[tuple[L0Event, L1Fact]]:
    source_id = "backfill:em:margin_market"
    start_pad = (date.fromisoformat(date_from) - timedelta(days=10)).isoformat()
    f_expr = f"(DIM_DATE>='{start_pad}')(DIM_DATE<='{date_to}')"
    rows = _paginate_em(
        http_fetch,
        "RPTA_RZRQ_LSHJ",
        sort_columns="DIM_DATE",
        filter_expr=f_expr,
        page_size=200,
        max_pages=max_pages,
    )
    ordered = sorted(
        [(norm_date(r.get("DIM_DATE")), r) for r in rows if norm_date(r.get("DIM_DATE"))],
        key=lambda x: x[0],
    )
    out: list[tuple[L0Event, L1Fact]] = []
    for i in range(1, len(ordered)):
        td, cur = ordered[i]
        if not (date_from <= td <= date_to):
            continue
        prev = ordered[i - 1][1]
        f = build_margin_market(
            source=source_id,
            trade_date=td,
            balance_yuan=to_float(cur.get("RZYE")),
            prev_balance_yuan=to_float(prev.get("RZYE")),
            scope="两市",
            always_emit_daily=True,
            margin_ratio_pct=to_float(cur.get("RZYEZB")),
        )
        if f is not None:
            out.append(_fact_to_pit_pair(f, td, sector_map=sector_map, hhmmss="21:00:00"))
    return out


def backfill_em_mutual_flow(
    date_from: str,
    date_to: str,
    *,
    direction: str,  # "northbound" | "southbound"
    http_fetch: HttpFetchFn,
    sector_map: SectorMap,
    max_pages: int = 8,
) -> list[tuple[L0Event, L1Fact]]:
    is_nb = direction == "northbound"
    source_id = f"backfill:em:{direction}"
    mtypes = ("001", "003", "005") if is_nb else ("002", "004", "006")
    comb_code = "005" if is_nb else "006"
    f_expr = f"(TRADE_DATE>='{date_from}')(TRADE_DATE<='{date_to}')"
    rows = _paginate_em(
        http_fetch,
        "RPT_MUTUAL_DEAL_HISTORY",
        sort_columns="TRADE_DATE",
        filter_expr=f_expr,
        page_size=200,
        max_pages=max_pages,
    )
    by_date: dict[str, dict[str, Any]] = defaultdict(dict)
    for r in rows:
        td = norm_date(r.get("TRADE_DATE"))
        mt = str(r.get("MUTUAL_TYPE") or "").strip()
        if td and mt in mtypes and (date_from <= td <= date_to):
            by_date[td][mt] = r

    out: list[tuple[L0Event, L1Fact]] = []
    for td in sorted(by_date.keys()):
        b = by_date[td]
        row_all = b.get(comb_code)
        tov = None
        net = None
        if row_all:
            da = to_float(row_all.get("DEAL_AMT"))
            na = to_float(row_all.get("NET_DEAL_AMT"))
            tov = da * 1e6 if da and da > 0 else None
            net = na * 1e6 if na is not None else None
        if is_nb:
            f = build_northbound(source=source_id, trade_date=td, net_buy_yuan=net, turnover_yuan=tov)
        else:
            f = build_southbound(source=source_id, trade_date=td, net_buy_hkd=net, turnover_hkd=tov)
        if f is not None:
            out.append(_fact_to_pit_pair(f, td, sector_map=sector_map))
    return out


def backfill_em_research(
    date_from: str,
    date_to: str,
    *,
    http_fetch: HttpFetchFn,
    sector_map: SectorMap,
    max_pages: int = 8,
) -> list[tuple[L0Event, L1Fact]]:
    source_id = "backfill:em:research_rating"
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for rc_code, action in (("0", "upgrade"), ("1", "downgrade")):
        for pno in range(1, max_pages + 1):
            params = {
                "industryCode": "*",
                "pageSize": 100,
                "industry": "*",
                "rating": "",
                "ratingChange": rc_code,
                "beginTime": date_from,
                "endTime": date_to,
                "pageNo": pno,
                "fields": "",
                "qType": 0,
                "orgCode": "",
                "code": "*",
                "rcode": "",
                "p": pno,
                "pageNum": pno,
            }
            url = f"{EM_REPORT_LIST_URL}?{urlencode(params)}"
            raw = http_fetch(url, _em_headers(""), None, 15)
            part = (json.loads(raw.decode("utf-8", errors="replace")).get("data")) or []
            if not isinstance(part, list) or not part:
                break
            for r in part:
                code = str(r.get("stockCode") or "").strip()
                pdate = norm_date(r.get("publishDate"))
                if not code or not code.isdigit() or not pdate or not (date_from <= pdate <= date_to):
                    continue
                raw_rc = r.get("ratingChange")
                rc_s = "" if raw_rc is None else str(raw_rc).strip()
                if action == "upgrade" and not _is_upgrade(rc_s):
                    continue
                if action == "downgrade" and not _is_downgrade(rc_s):
                    continue
                key = (code, pdate, action)
                b = grouped.setdefault(
                    key,
                    {
                        "name": str(r.get("stockName") or "").strip(),
                        "brokers": [],
                        "rating_label": str(r.get("emRatingName") or r.get("sRatingName") or "买入").strip(),
                        "eps_this": to_float(r.get("predictThisYearEps")),
                        "eps_next": to_float(r.get("predictNextYearEps")),
                        "title": str(r.get("title") or "").strip(),
                    },
                )
                org = str(r.get("orgSName") or r.get("orgName") or "券商").strip()
                if org and org not in b["brokers"]:
                    b["brokers"].append(org)
            if len(part) < 100:
                break

    out: list[tuple[L0Event, L1Fact]] = []
    for (code, pdate, action), info in sorted(grouped.items()):
        f = build_research_rating(
            source=source_id,
            code=code,
            name=info["name"],
            as_of=pdate,
            action=action,
            broker_count=max(1, len(info["brokers"])),
            brokers=info["brokers"],
            rating_label=info["rating_label"],
            eps_this_year=info["eps_this"],
            eps_next_year=info["eps_next"],
            sample_title=info["title"],
        )
        if f is not None:
            out.append(_fact_to_pit_pair(f, pdate, sector_map=sector_map))
    return out


def backfill_tushare_daily_series(
    date_from: str,
    date_to: str,
    *,
    kind: str,  # "tushare_sentiment" | "tushare_sector_flow"
    http_fetch: HttpFetchFn,
    sector_map: SectorMap,
    max_days: int = 60,
) -> list[tuple[L0Event, L1Fact]]:
    if not tushare_token():
        return []
    start_c = date_from.replace("-", "")
    end_c = date_to.replace("-", "")
    cal_rows = tushare_query(
        "trade_cal",
        params={"exchange": "SSE", "start_date": start_c, "end_date": end_c, "is_open": "1"},
        fields="cal_date",
        http_fetch=http_fetch,
    )
    tdates = sorted({str(r.get("cal_date") or "").strip() for r in cal_rows if r.get("cal_date")})[-max_days:]
    out: list[tuple[L0Event, L1Fact]] = []

    for td in tdates:
        iso_td = norm_date(td)
        if kind == "tushare_sentiment":
            rows = tushare_query(
                "limit_list_d",
                params={"trade_date": td},
                fields="ts_code,name,limit,open_times,limit_times,pct_chg",
                http_fetch=http_fetch,
            )
            if not rows:
                continue
            up = sum(1 for r in rows if str(r.get("limit") or "").upper() == "U")
            down = sum(1 for r in rows if str(r.get("limit") or "").upper() == "D")
            broken = sum(1 for r in rows if str(r.get("limit") or "").upper() == "Z")
            streaks = [int(to_float(r.get("limit_times")) or 0) for r in rows if str(r.get("limit") or "").upper() == "U"]
            f = build_market_sentiment(
                source="backfill:tushare:market_sentiment",
                trade_date=iso_td,
                limit_up=up,
                limit_down=down,
                broken=broken,
                max_streak=max(streaks) if streaks else None,
            )
            if f is not None:
                out.append(_fact_to_pit_pair(f, iso_td, sector_map=sector_map))
        else:
            rows = tushare_query(
                "moneyflow_ind_ths",
                params={"trade_date": td},
                fields="ts_code,industry,pct_change,net_amount",
                http_fetch=http_fetch,
            )
            if not rows:
                continue
            items = [
                (str(r.get("industry") or "").strip(), float(net) * 1e8)
                for r in rows
                if str(r.get("industry") or "").strip() and (net := to_float(r.get("net_amount"))) is not None
            ]
            if not items:
                continue
            items.sort(key=lambda x: x[1], reverse=True)
            top_in = [x for x in items[:5] if x[1] > 0][:3]
            top_out = [x for x in reversed(items[-5:]) if x[1] < 0][:3]
            secs: list[str] = []
            for ind_name, _ in [*top_in, *top_out]:
                for sw in sector_map.normalize_sector_name(ind_name):
                    if sw not in secs:
                        secs.append(sw)
            f = build_sector_flow(
                source="backfill:tushare:sector_flow",
                trade_date=iso_td,
                top_in=top_in,
                top_out=top_out,
                sectors=secs[:6],
            )
            if f is not None:
                out.append(_fact_to_pit_pair(f, iso_td, sector_map=sector_map))
    return out


def backfill_cninfo_announcements(
    date_from: str,
    date_to: str,
    *,
    http_fetch: HttpFetchFn,
    sector_map: SectorMap,
    max_pages_per_column: int = 5,
) -> list[tuple[L0Event, L1Fact]]:
    """Backfill high-signal CNINFO announcements with verifiable exact announcement timestamps."""
    extractor = RuleFallbackExtractor(sector_map=sector_map)
    hdrs = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36",
        "Referer": "http://www.cninfo.com.cn/new/commonUrl/pageOfSearch?url=disclosure/list/search",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Accept": "application/json, text/plain, */*",
    }
    trigger_kws = ("业绩", "中标", "合同", "订单", "立案", "处罚", "警示函", "回购", "减持", "增持", "定点", "停产", "收购", "重组")
    out: list[tuple[L0Event, L1Fact]] = []

    for col in ("szse", "sse"):
        for pno in range(1, max_pages_per_column + 1):
            body = urlencode(
                {
                    "pageNum": pno,
                    "pageSize": 30,
                    "column": col,
                    "tabName": "fulltext",
                    "plate": "",
                    "stock": "",
                    "searchkey": "",
                    "secid": "",
                    "category": "",
                    "trade": "",
                    "seDate": f"{date_from}~{date_to}",
                    "sortName": "",
                    "sortType": "",
                    "isHLtitle": "true",
                }
            ).encode("utf-8")
            raw = http_fetch(CNINFO_HIS_URL, hdrs, body, 15)
            anns = (json.loads(raw.decode("utf-8", errors="replace")).get("announcements")) or []
            if not isinstance(anns, list) or not anns:
                break
            for a in anns:
                title = str(a.get("announcementTitle") or "").replace("<em>", "").replace("</em>", "").strip()
                if not title or not any(k in title for k in trigger_kws):
                    continue
                sec_code = str(a.get("secCode") or "").strip()
                sec_name = str(a.get("secName") or "").strip()
                ann_id = str(a.get("announcementId") or "").strip()
                ts_ms = a.get("announcementTime")
                if not sec_code or not ts_ms:
                    continue
                dt = datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=UTC_PLUS_8).replace(microsecond=0)
                # If CNINFO timestamp is midnight (date-only disclosure), stamp conservatively at 20:00
                if dt.hour == 0 and dt.minute == 0 and dt.second == 0:
                    dt = dt.replace(hour=20, minute=0, second=0)
                cap_iso = dt.isoformat()
                if not (date_from <= cap_iso[:10] <= date_to):
                    continue
                url = f"http://www.cninfo.com.cn/new/disclosure/detail?stockCode={sec_code}&announcementId={ann_id}"
                raw_item = RawFeedItem(
                    source="backfill:cninfo:announcements",
                    url=url,
                    title=f"{sec_name}({sec_code})：{title}" if sec_name else title,
                    snippet=title,
                    published_at=cap_iso,
                    lang="zh",
                    origin_market_hint="A_share",
                    metadata={"stock_code": sec_code, "stock_name": sec_name},
                )
                ev = raw_item.to_l0_event(captured_at=cap_iso)
                fact = extractor.extract(ev, metadata=raw_item.metadata, origin_market_hint="A_share")
                if not fact.is_noise:
                    out.append((ev, fact))
            if len(anns) < 30:
                break
    return out


def run_historical_backfill(
    store: JsonlArchiveStore,
    *,
    date_from: str,
    date_to: str,
    sources: list[str] | None = None,
    sector_map: SectorMap | None = None,
    http_fetch: HttpFetchFn | None = None,
    max_pages: int = 10,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run verifiable-timestamp historical structured backfill and append idempotently to L0 + L1."""
    smap = sector_map or SectorMap.load()
    fetch = http_fetch or default_http_fetch
    chosen = list(sources) if sources else list(DEFAULT_BACKFILL_SOURCES)
    invalid = [s for s in chosen if s not in VALID_BACKFILL_SOURCES]
    if invalid:
        raise ValueError(f"Unsupported backfill sources {invalid!r}; valid: {list(VALID_BACKFILL_SOURCES)}")

    per_source: dict[str, dict[str, Any]] = {}
    all_l0: list[L0Event] = []
    all_l1: list[L1Fact] = []
    event_dates: dict[str, str] = {}

    dispatch = {
        "em_earnings": lambda: backfill_em_earnings(date_from, date_to, http_fetch=fetch, sector_map=smap, max_pages=max_pages),
        "em_top_list": lambda: backfill_em_top_list(date_from, date_to, http_fetch=fetch, sector_map=smap, max_pages=max_pages),
        "em_holder": lambda: backfill_em_holder(date_from, date_to, http_fetch=fetch, sector_map=smap, max_pages=max_pages),
        "em_buyback": lambda: backfill_em_buyback(date_from, date_to, http_fetch=fetch, sector_map=smap, max_pages=max_pages),
        "em_block": lambda: backfill_em_block(date_from, date_to, http_fetch=fetch, sector_map=smap, max_pages=max_pages),
        "em_margin": lambda: backfill_em_margin(date_from, date_to, http_fetch=fetch, sector_map=smap, max_pages=max_pages),
        "em_northbound": lambda: backfill_em_mutual_flow(date_from, date_to, direction="northbound", http_fetch=fetch, sector_map=smap, max_pages=max_pages),
        "em_southbound": lambda: backfill_em_mutual_flow(date_from, date_to, direction="southbound", http_fetch=fetch, sector_map=smap, max_pages=max_pages),
        "em_research": lambda: backfill_em_research(date_from, date_to, http_fetch=fetch, sector_map=smap, max_pages=max_pages),
        "tushare_sentiment": lambda: backfill_tushare_daily_series(date_from, date_to, kind="tushare_sentiment", http_fetch=fetch, sector_map=smap),
        "tushare_sector_flow": lambda: backfill_tushare_daily_series(date_from, date_to, kind="tushare_sector_flow", http_fetch=fetch, sector_map=smap),
        "cninfo": lambda: backfill_cninfo_announcements(date_from, date_to, http_fetch=fetch, sector_map=smap, max_pages_per_column=max(1, min(max_pages, 5))),
    }

    for src in chosen:
        t0 = time.monotonic()
        try:
            pairs = dispatch[src]()
            for ev, fact in pairs:
                all_l0.append(ev)
                all_l1.append(fact)
                event_dates[ev.event_id] = ev.date_shard()
            per_source[src] = {
                "status": "ok",
                "fetched": len(pairs),
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }
        except Exception as exc:  # noqa: BLE001 — strict per-source isolation
            per_source[src] = {
                "status": "error",
                "fetched": 0,
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "message": f"{type(exc).__name__}: {exc}",
            }

    written_l0 = 0
    skipped_l0 = 0
    written_l1 = 0
    skipped_l1 = 0
    if not dry_run and all_l0:
        if store.guard is None:
            store.guard = SecretLeakGuard()
        all_l0_sorted = sorted(all_l0, key=lambda e: (e.captured_at, e.event_id))
        w0, s0 = store.append_l0(all_l0_sorted)
        written_l0, skipped_l0 = len(w0), int(s0)
        w0_ids = {e.event_id for e in w0}
        l1_by_id: dict[str, L1Fact] = {}
        for f in all_l1:
            if f.event_id in w0_ids and f.event_id not in l1_by_id:
                l1_by_id[f.event_id] = f
        l1_to_write = [l1_by_id[e.event_id] for e in w0 if e.event_id in l1_by_id]
        w1, s1 = store.append_l1(l1_to_write, event_dates=event_dates)
        written_l1, skipped_l1 = len(w1), int(s1)

    return {
        "date_from": date_from,
        "date_to": date_to,
        "dry_run": dry_run,
        "sources": per_source,
        "total_fetched": len(all_l0),
        "l0_written": written_l0,
        "l0_skipped": skipped_l0,
        "l1_written": written_l1,
        "l1_skipped": skipped_l1,
    }
