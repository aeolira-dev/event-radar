"""China domestic commodity futures daily move adapters (SHFE/INE primary crawler + Tushare 5-exchange backfill).

- ``ShfeFuturesAdapter``: directly fetches official ``www.shfe.com.cn/data/tradedata/future/dailydata/kxYYYYMMDD.dat``
  (covers both SHFE and INE contracts, directly reachable from overseas CI runners).
- ``TushareFuturesAdapter``: backfills all 5 commodity exchanges (SHFE, INE, GFEX, DCE, CZCE) via
  ``fut_daily`` (covering GFEX/DCE/CZCE whose official websites block or time out on US runners).

Both pick the dominant contract per product by highest open interest, compute ``(close - pre_settle) / pre_settle``,
and emit via ``build_futures_move`` using identical ``fact_key = "<EXCHANGE>:<PRODUCT>:<DATE>"`` so duplicate facts
from SHFE primary and Tushare backfill automatically deduplicate (primary wins).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

from event_radar.config import load_toml, project_root
from event_radar.models import RawFeedItem, now_utc8
from event_radar.sources.fact_builders import build_futures_move
from event_radar.sources.structured import StructuredSourceAdapter, norm_date, to_float
from event_radar.sources.tushare_client import tushare_query

logger = logging.getLogger(__name__)

SHFE_KX_URL_TMPL = "https://www.shfe.com.cn/data/tradedata/future/dailydata/kx{ymd}.dat"
_CONTRACT_RE = re.compile(r"^([A-Z]+)(\d{3,4})\.[A-Z]+$")


def load_futures_registry(path: Path | None = None) -> dict[str, dict[str, Any]]:
    target = path or (project_root() / "rules" / "futures_products.toml")
    cfg = load_toml(target)
    return {str(p["code"]).upper(): p for p in (cfg.get("products") or []) if p.get("code")}


class ShfeFuturesAdapter(StructuredSourceAdapter):
    """Primary-source SHFE + INE daily settlement crawler via official ``kxYYYYMMDD.dat``."""

    def fetch(self) -> list[RawFeedItem]:
        registry = load_futures_registry()
        shfe_prods = {k: v for k, v in registry.items() if v.get("exchange") in ("SHFE", "INE")}
        today = now_utc8().date()
        hdrs = {
            "User-Agent": self.config.user_agent or "Mozilla/5.0",
            "Referer": "https://www.shfe.com.cn/",
            "Accept": "application/json, text/plain, */*",
        }

        # Walk back up to 5 calendar days to find the latest published trading day
        rows: list[dict[str, Any]] = []
        trade_date_iso = ""
        for back in range(0, 6):
            d = today - timedelta(days=back)
            if d.isoweekday() >= 6:
                continue
            ymd = d.strftime("%Y%m%d")
            url = SHFE_KX_URL_TMPL.format(ymd=ymd)
            try:
                raw = self.http_fetch(url, hdrs, None, self.config.timeout_sec)
                data = json.loads(raw.decode("utf-8", errors="replace"))
                cand = [r for r in (data.get("o_curinstrument") or []) if isinstance(r, dict)]
                if cand and any(to_float(r.get("CLOSEPRICE")) is not None for r in cand):
                    rows = cand
                    trade_date_iso = d.strftime("%Y-%m-%d")
                    break
            except HTTPError as exc:
                if exc.code == 404:
                    continue
                logger.debug("SHFE kx %s HTTP %s", ymd, exc.code)
            except Exception as exc:  # noqa: BLE001
                logger.debug("SHFE kx %s failed: %s", ymd, exc)

        if not rows or not trade_date_iso:
            return []

        # Pick dominant contract per product by max OPENINTEREST (skip subtotal/total rows)
        dominant: dict[str, dict[str, Any]] = {}
        for r in rows:
            pid_raw = str(r.get("PRODUCTID") or "").strip().split("_")[0].upper()
            month = str(r.get("DELIVERYMONTH") or "").strip()
            if pid_raw not in shfe_prods or not month.isdigit():
                continue
            oi = to_float(r.get("OPENINTEREST")) or 0.0
            close = to_float(r.get("CLOSEPRICE"))
            pre_settle = to_float(r.get("PRESETTLEMENTPRICE"))
            settle = to_float(r.get("SETTLEMENTPRICE"))
            if close is None or not pre_settle or pre_settle <= 0:
                continue
            prev = dominant.get(pid_raw)
            if prev is None or oi > prev["oi"]:
                dominant[pid_raw] = {
                    "contract": f"{pid_raw.lower()}{month}",
                    "close": close,
                    "pre_settle": pre_settle,
                    "settle": settle,
                    "oi": oi,
                }

        facts = []
        for code, dom in sorted(dominant.items()):
            spec = shfe_prods[code]
            pct = (dom["close"] - dom["pre_settle"]) / dom["pre_settle"] * 100.0
            f = build_futures_move(
                source=self.source_id,
                exchange=str(spec["exchange"]),
                product=code,
                product_name=str(spec["name"]),
                contract=dom["contract"],
                trade_date=trade_date_iso,
                close=dom["close"],
                pct_chg=round(pct, 2),
                settle=dom["settle"],
                open_interest=dom["oi"],
                sectors=list(spec.get("sectors") or []),
                tags=list(spec.get("tags") or []),
                min_abs_pct=to_float(spec.get("threshold_pct")),
            )
            if f is not None:
                facts.append(f)
        return self.emit(facts)


class TushareFuturesAdapter(StructuredSourceAdapter):
    """5-exchange China commodity futures daily move adapter via Tushare ``fut_daily`` (backfills GFEX/DCE/CZCE + SHFE/INE)."""

    def fetch(self) -> list[RawFeedItem]:
        registry = load_futures_registry()
        exchanges = list(self.config.extra.get("exchanges") or ["GFEX", "DCE", "CZCE", "SHFE", "INE"])
        today = now_utc8().date()
        end_s = today.strftime("%Y%m%d")
        start_s = (today - timedelta(days=15)).strftime("%Y%m%d")

        cal_rows = tushare_query(
            "trade_cal",
            params={"exchange": "SHFE", "start_date": start_s, "end_date": end_s, "is_open": "1"},
            fields="cal_date",
            http_fetch=self.http_fetch,
            timeout_sec=self.config.timeout_sec,
        )
        tdates = sorted({str(r.get("cal_date") or "").strip() for r in cal_rows if r.get("cal_date")}, reverse=True)[:3]
        if not tdates:
            return []

        facts = []
        for ex in exchanges:
            ex_prods = {k: v for k, v in registry.items() if v.get("exchange") == ex}
            if not ex_prods:
                continue
            rows: list[dict[str, Any]] = []
            td_used = ""
            for td in tdates:
                try:
                    part = tushare_query(
                        "fut_daily",
                        params={"trade_date": td, "exchange": ex},
                        fields="ts_code,trade_date,pre_settle,close,settle,vol,oi",
                        http_fetch=self.http_fetch,
                        timeout_sec=self.config.timeout_sec,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Tushare fut_daily %s %s failed: %s", ex, td, exc)
                    continue
                if part:
                    rows = part
                    td_used = norm_date(td)
                    break
            if not rows or not td_used:
                continue

            dominant: dict[str, dict[str, Any]] = {}
            for r in rows:
                ts_code = str(r.get("ts_code") or "").strip().upper()
                m = _CONTRACT_RE.match(ts_code)
                if not m:
                    continue  # skip continuous/index synthetic codes like LCL.GFE, ML.DCE
                prod, month = m.group(1), m.group(2)
                if prod not in ex_prods:
                    continue
                oi = to_float(r.get("oi")) or 0.0
                close = to_float(r.get("close"))
                pre_settle = to_float(r.get("pre_settle"))
                settle = to_float(r.get("settle"))
                if close is None or not pre_settle or pre_settle <= 0:
                    continue
                prev = dominant.get(prod)
                if prev is None or oi > prev["oi"]:
                    dominant[prod] = {
                        "contract": f"{prod.lower()}{month}",
                        "close": close,
                        "pre_settle": pre_settle,
                        "settle": settle,
                        "oi": oi,
                    }

            for code, dom in sorted(dominant.items()):
                spec = ex_prods[code]
                pct = (dom["close"] - dom["pre_settle"]) / dom["pre_settle"] * 100.0
                f = build_futures_move(
                    source=self.source_id,
                    exchange=ex,
                    product=code,
                    product_name=str(spec["name"]),
                    contract=dom["contract"],
                    trade_date=td_used,
                    close=dom["close"],
                    pct_chg=round(pct, 2),
                    settle=dom["settle"],
                    open_interest=dom["oi"],
                    sectors=list(spec.get("sectors") or []),
                    tags=list(spec.get("tags") or []),
                    min_abs_pct=to_float(spec.get("threshold_pct")),
                )
                if f is not None:
                    facts.append(f)

        return self.emit(facts)
