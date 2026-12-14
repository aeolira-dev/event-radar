"""Primary-source US official macro adapters: US Treasury auctions (TreasuryDirect) & BLS releases."""

from __future__ import annotations

import json
import logging
import os
from collections import defaultdict
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode

from event_radar.models import RawFeedItem, now_utc8
from event_radar.sources.base import SourceSkippedError
from event_radar.sources.eco_calendar import load_macro_registry
from event_radar.sources.fact_builders import build_macro_release, build_treasury_auction
from event_radar.sources.structured import StructuredSourceAdapter, norm_date, to_float, within_days

logger = logging.getLogger(__name__)

TREASURY_SEARCH_URL = "https://www.treasurydirect.gov/TA_WS/securities/search"
BLS_V2_URL = "https://api.bls.gov/publicAPI/v2/timeseries/data/"
BLS_V1_URL = "https://api.bls.gov/publicAPI/v1/timeseries/data/"

KEY_TREASURY_TERMS = frozenset({"2-Year", "3-Year", "5-Year", "7-Year", "10-Year", "20-Year", "30-Year"})


def _calc_indirect_pct(row: dict[str, Any]) -> float | None:
    ind = to_float(row.get("indirectBiddersCompetitiveParAwarded"))
    sub = to_float(row.get("subtotalCompetitiveParAwardedInsideOfOfferingAmount"))
    if ind is not None and sub and sub > 0:
        return round(ind / sub * 100.0, 2)
    return to_float(row.get("indirectBidderPercentage"))


class TreasuryAuctionAdapter(StructuredSourceAdapter):
    """Fetch US Treasury Note/Bond auction results directly from TreasuryDirect TA_WS."""

    def fetch(self) -> list[RawFeedItem]:
        th = self.thresholds()
        today = now_utc8().date()
        start_s = (today - timedelta(days=210)).strftime("%Y-%m-%d")
        end_s = (today + timedelta(days=15)).strftime("%Y-%m-%d")
        lookback = max(3, int(self.config.extra.get("lookback_days", 7)))

        all_rows: list[dict[str, Any]] = []
        hdrs = {"User-Agent": self.config.user_agent or "event-radar/0.1", "Accept": "application/json"}
        for sec_type in ("Note", "Bond"):
            qs = urlencode(
                {
                    "format": "json",
                    "type": sec_type,
                    "issueDate": f"{start_s},{end_s}",
                    "pagesize": 100,
                }
            )
            try:
                raw = self.http_fetch(f"{TREASURY_SEARCH_URL}?{qs}", hdrs, None, self.config.timeout_sec)
                part = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(part, list):
                    all_rows.extend(r for r in part if isinstance(r, dict))
            except Exception as exc:  # noqa: BLE001
                logger.debug("TreasuryDirect %s failed: %s", sec_type, exc)

        if not all_rows:
            return []

        # Group settled auctions by originalSecurityTerm so we can compute trailing 6-auction averages
        by_term: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in all_rows:
            term = str(r.get("originalSecurityTerm") or r.get("securityTerm") or "").strip()
            if term not in KEY_TREASURY_TERMS:
                continue
            adate = norm_date(r.get("competitiveAuctionCloseDate") or r.get("issueDate"))
            hy = to_float(r.get("highYield"))
            btc = to_float(r.get("bidToCoverRatio"))
            if not adate or hy is None or btc is None:
                continue
            by_term[term].append(
                {
                    "date": adate,
                    "cusip": str(r.get("cusip") or "").strip(),
                    "type": str(r.get("securityType") or "Note").strip(),
                    "term": term,
                    "high_yield": hy,
                    "btc": btc,
                    "indirect_pct": _calc_indirect_pct(r),
                    "offering_usd": to_float(r.get("offeringAmount")) or to_float(r.get("subtotalCompetitiveParAwardedInsideOfOfferingAmount")),
                }
            )

        facts = []
        for term, items in sorted(by_term.items()):
            # Deduplicate by (cusip, date) and sort newest first
            uniq: dict[tuple[str, str], dict[str, Any]] = {}
            for it in items:
                uniq[(it["cusip"], it["date"])] = it
            ordered = sorted(uniq.values(), key=lambda x: x["date"], reverse=True)
            for idx, cur in enumerate(ordered):
                if not within_days(cur["date"], lookback):
                    break
                hist = ordered[idx + 1 : idx + 7]
                btc_avg = round(sum(h["btc"] for h in hist) / len(hist), 3) if hist else None
                ind_hist = [h["indirect_pct"] for h in hist if h["indirect_pct"] is not None]
                ind_avg = round(sum(ind_hist) / len(ind_hist), 2) if ind_hist else None
                f = build_treasury_auction(
                    source=self.source_id,
                    security_term=term,
                    security_type=cur["type"],
                    auction_date=cur["date"],
                    cusip=cur["cusip"],
                    high_yield=cur["high_yield"],
                    bid_to_cover=cur["btc"],
                    btc_avg=btc_avg,
                    indirect_pct=cur["indirect_pct"],
                    indirect_avg=ind_avg,
                    offering_usd=cur["offering_usd"],
                    th=th,
                )
                if f is not None:
                    facts.append(f)
        return self.emit(facts)


class BlsMacroAdapter(StructuredSourceAdapter):
    """Fetch official US CPI/Core-CPI/NFP/Unemployment/PPI directly from BLS Public Data API."""

    def fetch(self) -> list[RawFeedItem]:
        registry = load_macro_registry()
        bls_inds = [x for x in (registry.get("indicators") or []) if x.get("bls_series")]
        if not bls_inds:
            return []

        api_key = os.environ.get("BLS_API_KEY", "").strip()
        url = BLS_V2_URL if api_key else BLS_V1_URL
        today = now_utc8().date()
        series_ids = sorted({str(x["bls_series"]) for x in bls_inds})

        payload: dict[str, Any] = {
            "seriesid": series_ids,
            "startyear": str(today.year - 1),
            "endyear": str(today.year),
        }
        if api_key:
            payload["registrationkey"] = api_key

        hdrs = {
            "User-Agent": self.config.user_agent or "event-radar/0.1",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        raw = self.http_fetch(url, hdrs, json.dumps(payload).encode("utf-8"), self.config.timeout_sec)
        resp = json.loads(raw.decode("utf-8", errors="replace"))
        status = str(resp.get("status") or "")
        if status != "REQUEST_SUCCEEDED":
            msg = "; ".join(str(m) for m in (resp.get("message") or [])) or status
            raise SourceSkippedError(f"BLS API skipped ({status}): {msg[:120]}")

        series_map: dict[str, list[tuple[int, int, float]]] = {}
        for s in (resp.get("Results") or {}).get("series") or []:
            sid = str(s.get("seriesID") or "")
            pts: list[tuple[int, int, float]] = []
            for d in s.get("data") or []:
                per = str(d.get("period") or "")
                if not per.startswith("M") or per == "M13":
                    continue
                yr = int(d.get("year") or 0)
                mo = int(per[1:])
                val = to_float(d.get("value"))
                if yr and 1 <= mo <= 12 and val is not None:
                    pts.append((yr, mo, val))
            pts.sort(reverse=True)
            if pts:
                series_map[sid] = pts

        facts = []
        today_iso = today.strftime("%Y-%m-%d")
        for ind in bls_inds:
            sid = str(ind["bls_series"])
            pts = series_map.get(sid)
            if not pts:
                continue
            by_ym = {(y, m): v for y, m, v in pts}
            yr0, mo0, val0 = pts[0]
            # Only emit recent period (within 2 months of current UTC+8 month) to stay PIT
            if (today.year * 12 + today.month) - (yr0 * 12 + mo0) > 2:
                continue
            calc = str(ind.get("bls_calc") or "level")
            scale = float(ind.get("bls_scale") or 1.0)
            prev_y, prev_m = (yr0 - 1, 12) if mo0 == 1 else (yr0, mo0 - 1)
            prev2_y, prev2_m = (prev_y - 1, 12) if prev_m == 1 else (prev_y, prev_m - 1)

            actual: float | None = None
            previous: float | None = None
            if calc == "level":
                actual = val0 * scale
                if (prev_y, prev_m) in by_ym:
                    previous = by_ym[(prev_y, prev_m)] * scale
            elif calc == "mom":
                if (prev_y, prev_m) in by_ym and by_ym[(prev_y, prev_m)]:
                    actual = (val0 / by_ym[(prev_y, prev_m)] - 1.0) * 100.0 * scale
                if (prev_y, prev_m) in by_ym and (prev2_y, prev2_m) in by_ym and by_ym[(prev2_y, prev2_m)]:
                    previous = (by_ym[(prev_y, prev_m)] / by_ym[(prev2_y, prev2_m)] - 1.0) * 100.0 * scale
            elif calc == "yoy":
                if (yr0 - 1, mo0) in by_ym and by_ym[(yr0 - 1, mo0)]:
                    actual = (val0 / by_ym[(yr0 - 1, mo0)] - 1.0) * 100.0 * scale
                if (prev_y, prev_m) in by_ym and (prev_y - 1, prev_m) in by_ym and by_ym[(prev_y - 1, prev_m)]:
                    previous = (by_ym[(prev_y, prev_m)] / by_ym[(prev_y - 1, prev_m)] - 1.0) * 100.0 * scale
            elif calc == "diff":
                if (prev_y, prev_m) in by_ym:
                    actual = (val0 - by_ym[(prev_y, prev_m)]) * scale
                if (prev_y, prev_m) in by_ym and (prev2_y, prev2_m) in by_ym:
                    previous = (by_ym[(prev_y, prev_m)] - by_ym[(prev2_y, prev2_m)]) * scale

            if actual is None:
                continue
            period = f"{yr0}年{mo0}月"
            f = build_macro_release(
                source=self.source_id,
                indicator_id=str(ind["id"]),
                indicator_name=str(ind["name"]),
                country=str(ind["country"]),
                period=period,
                actual=round(actual, 2),
                unit=str(ind.get("unit") or ""),
                previous=round(previous, 2) if previous is not None else None,
                surprise_threshold=to_float(ind.get("surprise_threshold")),
                release_time=f"{today_iso} 21:30:00",
                sectors=list(ind.get("sectors") or []),
                base_url=str(ind.get("base_url") or ""),
                origin_market=str(ind.get("origin_market") or "Global_macro"),
            )
            if f is not None:
                facts.append(f)

        return self.emit(facts)
