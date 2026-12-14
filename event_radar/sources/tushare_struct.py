"""Tushare structured A-share adapters (unique sell-side/breadth/sector-flow factors + primary-source backfill).

All adapters require ``TUSHARE_RAW_TOKEN`` or ``TUSHARE_TOKEN`` and raise ``SourceSkippedError``
cleanly when absent. Only compact, threshold-triggered derived facts are emitted (never bulk raw
tables), using identical ``fact_builders`` keys so facts already captured by SSE/Eastmoney dedup.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import timedelta
from typing import Any

from event_radar.config import SectorMap
from event_radar.models import RawFeedItem, now_utc8
from event_radar.sources.fact_builders import (
    build_block_trade,
    build_buyback,
    build_consensus_revision,
    build_etf_flow_summary,
    build_etf_share_change,
    build_holder_trade,
    build_margin_market,
    build_market_sentiment,
    build_northbound,
    build_sector_flow,
)
from event_radar.sources.structured import (
    StructuredSourceAdapter,
    norm_date,
        to_float,
    within_days,
)
from event_radar.sources.tushare_client import tushare_query

logger = logging.getLogger(__name__)

# Flagship broad-market ETFs tracked for aggregate "宽基ETF" net flow summary (SH + SZ).
BROAD_ETFS: dict[str, str] = {
    "510300.SH": "沪深300ETF",
    "510310.SH": "沪深300ETF易方达",
    "159919.SZ": "沪深300ETF嘉实",
    "510050.SH": "上证50ETF",
    "510500.SH": "中证500ETF",
    "512100.SH": "中证1000ETF",
    "588000.SH": "科创50ETF",
    "159915.SZ": "创业板ETF",
    "510330.SH": "沪深300ETF华夏",
    "563300.SH": "中证2000ETF",
}


def _recent_trade_dates(http_fetch: Any, timeout_sec: int, count: int = 3) -> list[str]:
    """Return latest ``count`` open SSE trade dates (``YYYYMMDD``) up to today UTC+8, newest first."""
    today = now_utc8().date()
    end = today.strftime("%Y%m%d")
    start = (today - timedelta(days=20)).strftime("%Y%m%d")
    rows = tushare_query(
        "trade_cal",
        params={"exchange": "SSE", "start_date": start, "end_date": end, "is_open": "1"},
        fields="cal_date,pretrade_date",
        http_fetch=http_fetch,
        timeout_sec=timeout_sec,
    )
    dates = sorted({str(r.get("cal_date") or "").strip() for r in rows if r.get("cal_date")}, reverse=True)
    return dates[:count]


class TushareSentimentAdapter(StructuredSourceAdapter):
    """Daily A-share limit-up / limit-down / broken-board / max-streak breadth via ``limit_list_d``."""

    def fetch(self) -> list[RawFeedItem]:
        tdates = _recent_trade_dates(self.http_fetch, self.config.timeout_sec, count=3)
        for td in tdates:
            rows = tushare_query(
                "limit_list_d",
                params={"trade_date": td},
                fields="ts_code,name,limit,open_times,limit_times,pct_chg",
                http_fetch=self.http_fetch,
                timeout_sec=self.config.timeout_sec,
            )
            if not rows:
                continue
            up = sum(1 for r in rows if str(r.get("limit") or "").upper() == "U")
            down = sum(1 for r in rows if str(r.get("limit") or "").upper() == "D")
            broken = sum(1 for r in rows if str(r.get("limit") or "").upper() == "Z")
            streaks = [int(to_float(r.get("limit_times")) or 0) for r in rows if str(r.get("limit") or "").upper() == "U"]
            max_streak = max(streaks) if streaks else None
            f = build_market_sentiment(
                source=self.source_id,
                trade_date=norm_date(td),
                limit_up=up,
                limit_down=down,
                broken=broken,
                max_streak=max_streak,
            )
            return self.emit([f] if f is not None else [])
        return []


class TushareSectorFlowAdapter(StructuredSourceAdapter):
    """Daily industry money flow ranking via ``moneyflow_ind_ths``."""

    def fetch(self) -> list[RawFeedItem]:
        tdates = _recent_trade_dates(self.http_fetch, self.config.timeout_sec, count=3)
        sector_map = SectorMap.load()
        for td in tdates:
            rows = tushare_query(
                "moneyflow_ind_ths",
                params={"trade_date": td},
                fields="ts_code,industry,pct_change,net_amount",
                http_fetch=self.http_fetch,
                timeout_sec=self.config.timeout_sec,
            )
            if not rows:
                continue
            items: list[tuple[str, float]] = []
            for r in rows:
                name = str(r.get("industry") or "").strip()
                net_yi = to_float(r.get("net_amount"))  # Tushare THS net_amount is in 亿元
                if name and net_yi is not None:
                    items.append((name, net_yi * 1e8))
            if not items:
                continue
            items.sort(key=lambda x: x[1], reverse=True)
            top_in = [x for x in items[:5] if x[1] > 0][:3]
            top_out = [x for x in reversed(items[-5:]) if x[1] < 0][:3]
            sectors: list[str] = []
            for ind_name, _ in [*top_in, *top_out]:
                for sw in sector_map.normalize_sector_name(ind_name):
                    if sw not in sectors:
                        sectors.append(sw)
            f = build_sector_flow(
                source=self.source_id,
                trade_date=norm_date(td),
                top_in=top_in,
                top_out=top_out,
                sectors=sectors[:6],
            )
            return self.emit([f] if f is not None else [])
        return []


class TushareConsensusAdapter(StructuredSourceAdapter):
    """Detect sell-side EPS/profit consensus revisions via a SINGLE bulk ``report_rc`` call (rate-limit safe)."""

    def fetch(self) -> list[RawFeedItem]:
        th = self.thresholds()
        today = now_utc8().date()
        recent_days_n = int(self.config.extra.get("recent_days", 7))
        base_days_n = int(self.config.extra.get("baseline_days", 35))
        recent_cutoff = (today - timedelta(days=recent_days_n)).strftime("%Y%m%d")
        base_start = (today - timedelta(days=base_days_n)).strftime("%Y%m%d")
        end_s = today.strftime("%Y%m%d")

        # Single bulk API call (avoids hitting Tushare's strict 1/min & 10/hr cap on report_rc)
        from event_radar.sources.base import SourceSkippedError

        try:
            all_rows = tushare_query(
                "report_rc",
                params={"start_date": base_start, "end_date": end_s},
                fields="ts_code,name,report_date,quarter,eps,np,org_name",
                http_fetch=self.http_fetch,
                timeout_sec=self.config.timeout_sec,
            )
        except RuntimeError as exc:
            if "40203" in str(exc) or "频率超限" in str(exc) or "权限" in str(exc):
                raise SourceSkippedError(f"Tushare report_rc rate/permission skipped: {exc}") from exc
            raise

        recent_rows: list[dict[str, Any]] = []
        base_rows: list[dict[str, Any]] = []
        has_report_dates = any(str(r.get("report_date") or "").strip() for r in all_rows)

        if has_report_dates:
            for r in all_rows:
                rd = str(r.get("report_date") or "").replace("-", "").strip()[:8]
                if not rd:
                    continue
                if rd >= recent_cutoff:
                    recent_rows.append(r)
                else:
                    base_rows.append(r)
        else:
            # Backward-compatible path when a mock only returns baseline rows on start_date/end_date
            base_rows = list(all_rows)
            for off in range(min(recent_days_n, 3)):
                d_s = (today - timedelta(days=off)).strftime("%Y%m%d")
                try:
                    part = tushare_query(
                        "report_rc",
                        params={"report_date": d_s},
                        fields="ts_code,name,report_date,quarter,eps,np,org_name",
                        http_fetch=self.http_fetch,
                        timeout_sec=self.config.timeout_sec,
                    )
                    recent_rows.extend(part)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("report_rc %s fallback failed: %s", d_s, exc)

        if not recent_rows or not base_rows:
            return []

        recent_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for r in recent_rows:
            code = str(r.get("ts_code") or "").strip()
            quarter = str(r.get("quarter") or "").strip()
            eps = to_float(r.get("eps"))
            if not code or not quarter or eps is None:
                continue
            b = recent_by_key.setdefault((code, quarter), {"name": str(r.get("name") or ""), "vals": [], "orgs": set()})
            org = str(r.get("org_name") or len(b["vals"]))
            if org not in b["orgs"]:
                b["orgs"].add(org)
                b["vals"].append(eps)

        base_by_key: dict[tuple[str, str], list[float]] = defaultdict(list)
        for r in base_rows:
            code = str(r.get("ts_code") or "").strip()
            quarter = str(r.get("quarter") or "").strip()
            eps = to_float(r.get("eps"))
            if code and quarter and eps is not None:
                base_by_key[(code, quarter)].append(eps)

        min_reports = int(th.get("min_reports", 2))
        max_stocks = int(self.config.extra.get("max_stocks", 25))
        candidates = [(k, v) for k, v in recent_by_key.items() if len(v["vals"]) >= min_reports and k in base_by_key]
        candidates.sort(key=lambda kv: -len(kv[1]["vals"]))
        as_of = today.strftime("%Y-%m-%d")

        facts = []
        for (code, quarter), info in candidates[:max_stocks]:
            old_vals = base_by_key.get((code, quarter)) or []
            if not old_vals:
                continue
            new_avg = sum(info["vals"]) / len(info["vals"])
            old_avg = sum(old_vals) / len(old_vals)
            f = build_consensus_revision(
                source=self.source_id,
                code=code,
                name=info["name"],
                as_of=as_of,
                period=quarter,
                metric="EPS",
                new_avg=new_avg,
                old_avg=old_avg,
                n_reports=len(info["vals"]),
                th=th,
            )
            if f is not None:
                facts.append(f)
        return self.emit(facts)


class TushareEtfFlowAdapter(StructuredSourceAdapter):
    """SH+SZ core broad & 31-sector ETF daily share change + broad-market net flow via ``fund_share`` + ``fund_daily``."""

    def fetch(self) -> list[RawFeedItem]:
        th = self.thresholds()
        tdates = _recent_trade_dates(self.http_fetch, self.config.timeout_sec, count=4)
        if len(tdates) < 2:
            return []

        # Build watch universe: broad ETFs + all 31 SW sector ETFs
        sector_map = SectorMap.load()
        watch: dict[str, str] = dict(BROAD_ETFS)
        for etf_code, entry in sector_map.by_etf.items():
            watch.setdefault(etf_code, f"{entry.name}ETF")

        # Find latest two trading dates that have fund_share data
        day_shares: list[tuple[str, dict[str, float]]] = []
        for td in tdates:
            rows = tushare_query(
                "fund_share",
                params={"trade_date": td},
                fields="ts_code,fd_share",
                http_fetch=self.http_fetch,
                timeout_sec=self.config.timeout_sec,
            )
            if not rows:
                continue
            m: dict[str, float] = {}
            for r in rows:
                c = str(r.get("ts_code") or "").strip()
                sh_wan = to_float(r.get("fd_share"))  # 万份
                if c in watch and sh_wan is not None and sh_wan > 0:
                    m[c] = sh_wan * 1e4
            if m:
                day_shares.append((td, m))
            if len(day_shares) >= 2:
                break
        if len(day_shares) < 2:
            return []

        td_now, cur_map = day_shares[0]
        _td_prev, prev_map = day_shares[1]
        tdate_iso = norm_date(td_now)

        # Fetch close prices on latest trading day to convert shares -> RMB flow
        px_rows = tushare_query(
            "fund_daily",
            params={"trade_date": td_now},
            fields="ts_code,close",
            http_fetch=self.http_fetch,
            timeout_sec=self.config.timeout_sec,
        )
        px_map = {str(r.get("ts_code") or ""): to_float(r.get("close")) for r in px_rows if r.get("ts_code")}

        facts = []
        broad_net = 0.0
        broad_items: list[tuple[str, float]] = []
        for code, cur_sh in sorted(cur_map.items()):
            prev_sh = prev_map.get(code)
            if not prev_sh:
                continue
            price = px_map.get(code)
            name = watch.get(code, code)
            f = build_etf_share_change(
                source=self.source_id,
                code=code,
                name=name,
                trade_date=tdate_iso,
                shares_today=cur_sh,
                shares_prev=prev_sh,
                price=price,
                th=th,
            )
            if f is not None:
                facts.append(f)
            if code in BROAD_ETFS and price:
                amt = (cur_sh - prev_sh) * price
                broad_net += amt
                broad_items.append((name, amt))

        if broad_items:
            broad_items.sort(key=lambda x: -abs(x[1]))
            agg = build_etf_flow_summary(
                source=self.source_id,
                trade_date=tdate_iso,
                group_name="核心宽基ETF",
                net_amount_yuan=broad_net,
                top_items=broad_items[:5],
                th=th,
            )
            if agg is not None:
                facts.append(agg)

        return self.emit(facts)


class TushareCapitalBackfillAdapter(StructuredSourceAdapter):
    """Tushare backfill for block trades, holder trades, buybacks, margin & Stock Connect.

    Produces identical ``er_fact`` keys to SSE/Eastmoney so already-captured facts deduplicate automatically.
    """

    def fetch(self) -> list[RawFeedItem]:
        th = self.thresholds()
        kinds = set(self.config.extra.get("kinds") or ["block_trade", "holder_trade", "buyback", "margin", "northbound"])
        tdates = _recent_trade_dates(self.http_fetch, self.config.timeout_sec, count=3)
        if not tdates:
            return []
        td0 = tdates[0]
        facts = []

        if "block_trade" in kinds:
            try:
                rows = tushare_query(
                    "block_trade",
                    params={"trade_date": td0},
                    fields="ts_code,trade_date,price,vol,amount,buyer,seller",
                    http_fetch=self.http_fetch,
                    timeout_sec=self.config.timeout_sec,
                )
                grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
                for r in rows:
                    c = str(r.get("ts_code") or "").strip()
                    if not c:
                        continue
                    amt_wan = to_float(r.get("amount"))  # 万元
                    vol_wan = to_float(r.get("vol"))  # 万股
                    grouped[c].append(
                        {
                            "price": to_float(r.get("price")),
                            "amount": amt_wan * 1e4 if amt_wan is not None else None,
                            "volume": vol_wan * 1e4 if vol_wan is not None else None,
                            "buyer": str(r.get("buyer") or ""),
                            "seller": str(r.get("seller") or ""),
                        }
                    )
                for c, trs in grouped.items():
                    f = build_block_trade(
                        source=self.source_id,
                        code=c,
                        name="",
                        trade_date=norm_date(td0),
                        trades=trs,
                        th=th,
                    )
                    if f is not None:
                        facts.append(f)
            except Exception as exc:  # noqa: BLE001
                logger.debug("tushare block_trade backfill failed: %s", exc)

        if "holder_trade" in kinds:
            try:
                rows = tushare_query(
                    "stk_holdertrade",
                    params={"ann_date": td0},
                    fields="ts_code,ann_date,holder_name,holder_type,in_de,change_vol,change_ratio,avg_price",
                    http_fetch=self.http_fetch,
                    timeout_sec=self.config.timeout_sec,
                )
                for r in rows:
                    c = str(r.get("ts_code") or "").strip()
                    if not c:
                        continue
                    in_de = str(r.get("in_de") or "").upper()
                    direction = "增持" if in_de == "IN" else "减持"
                    f = build_holder_trade(
                        source=self.source_id,
                        code=c,
                        name="",
                        ann_date=norm_date(r.get("ann_date") or td0),
                        holder_name=str(r.get("holder_name") or ""),
                        direction=direction,
                        change_shares=to_float(r.get("change_vol")),
                        change_ratio_pct=to_float(r.get("change_ratio")),
                        avg_price=to_float(r.get("avg_price")),
                        holder_type=str(r.get("holder_type") or ""),
                        th=th,
                    )
                    if f is not None:
                        facts.append(f)
            except Exception as exc:  # noqa: BLE001
                logger.debug("tushare holder_trade backfill failed: %s", exc)

        if "buyback" in kinds:
            try:
                rows = tushare_query(
                    "repurchase",
                    params={"ann_date": td0},
                    fields="ts_code,ann_date,proc,amount,high_limit,low_limit",
                    http_fetch=self.http_fetch,
                    timeout_sec=self.config.timeout_sec,
                )
                for r in rows:
                    c = str(r.get("ts_code") or "").strip()
                    if not c:
                        continue
                    f = build_buyback(
                        source=self.source_id,
                        code=c,
                        name="",
                        ann_date=norm_date(r.get("ann_date") or td0),
                        stage=str(r.get("proc") or "回购进展"),
                        amount_max_yuan=to_float(r.get("amount")),
                        price_cap=to_float(r.get("high_limit")),
                        executed_amount_yuan=to_float(r.get("amount")),
                        th=th,
                    )
                    if f is not None:
                        facts.append(f)
            except Exception as exc:  # noqa: BLE001
                logger.debug("tushare buyback backfill failed: %s", exc)

        if "margin" in kinds and len(tdates) >= 2:
            try:
                cur_rows = tushare_query("margin", params={"trade_date": tdates[0]}, fields="exchange_id,rzye", http_fetch=self.http_fetch, timeout_sec=self.config.timeout_sec)
                prev_rows = tushare_query("margin", params={"trade_date": tdates[1]}, fields="exchange_id,rzye", http_fetch=self.http_fetch, timeout_sec=self.config.timeout_sec)
                cur_tot = sum(to_float(r.get("rzye")) or 0.0 for r in cur_rows if str(r.get("exchange_id") or "") in ("SSE", "SZSE"))
                prev_tot = sum(to_float(r.get("rzye")) or 0.0 for r in prev_rows if str(r.get("exchange_id") or "") in ("SSE", "SZSE"))
                if cur_tot > 0 and prev_tot > 0:
                    f = build_margin_market(
                        source=self.source_id,
                        trade_date=norm_date(tdates[0]),
                        balance_yuan=cur_tot,
                        prev_balance_yuan=prev_tot,
                        scope="两市",
                        th=th,
                    )
                    if f is not None:
                        facts.append(f)
            except Exception as exc:  # noqa: BLE001
                logger.debug("tushare margin backfill failed: %s", exc)

        if "northbound" in kinds:
            try:
                rows = tushare_query(
                    "moneyflow_hsgt",
                    params={"trade_date": td0},
                    fields="trade_date,north_money",
                    http_fetch=self.http_fetch,
                    timeout_sec=self.config.timeout_sec,
                )
                for r in rows:
                    nm_m = to_float(r.get("north_money"))  # 百万元
                    if nm_m is not None and nm_m > 0 and within_days(norm_date(r.get("trade_date") or td0), 4):
                        f = build_northbound(
                            source=self.source_id,
                            trade_date=norm_date(r.get("trade_date") or td0),
                            turnover_yuan=nm_m * 1e6,
                        )
                        if f is not None:
                            facts.append(f)
            except Exception as exc:  # noqa: BLE001
                logger.debug("tushare northbound backfill failed: %s", exc)

        return self.emit(facts)
