"""Primary-source China official macro release crawlers (NBS stats.gov.cn + Tushare PBoC/NBS backfill).

Both adapters use canonical indicator ids & period labels from ``rules/macro_indicators.toml``,
so facts from NBS official bulletins and ``tushare:eco_calendar`` share identical ``er_fact`` URLs
and automatically deduplicate (fastest primary source wins).
"""

from __future__ import annotations

import html
import logging
import re
from urllib.parse import urljoin

from event_radar.models import RawFeedItem, now_utc8
from event_radar.sources.eco_calendar import infer_macro_period, load_macro_registry
from event_radar.sources.fact_builders import build_macro_release
from event_radar.sources.structured import StructuredSourceAdapter, to_float, within_days
from event_radar.sources.tushare_client import tushare_query

logger = logging.getLogger(__name__)

NBS_ZXFB_URL = "https://www.stats.gov.cn/sj/zxfb/"
_NBS_LINK_RE = re.compile(r'href="([^"]*t(\d{8})_\d+\.html)"[^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_YR_MO_RE = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月")


def _strip_html(raw_html: str) -> str:
    txt = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.IGNORECASE | re.DOTALL)
    txt = _TAG_RE.sub(" ", txt)
    txt = html.unescape(txt)
    return _WS_RE.sub(" ", txt).strip()


def _extract_regex_value(pattern: str, text: str) -> tuple[float | None, int | None]:
    m = re.search(pattern, text)
    if not m:
        return None, None
    gd = m.groupdict()
    direction = (gd.get("dir") or "").strip()
    v_str = (gd.get("v") or "").strip()
    m_str = (gd.get("m") or "").strip()
    month = int(m_str) if m_str.isdigit() else None
    if direction == "持平" and not v_str:
        return 0.0, month
    val = to_float(v_str)
    if val is None:
        return None, month
    if direction in ("下降", "减少", "回落"):
        val = -abs(val)
    return val, month


class NbsMacroAdapter(StructuredSourceAdapter):
    """Crawl National Bureau of Statistics (stats.gov.cn/sj/zxfb/) latest statistical bulletins."""

    def fetch(self) -> list[RawFeedItem]:
        registry = load_macro_registry()
        nbs_inds = [x for x in (registry.get("indicators") or []) if x.get("nbs_title") and x.get("nbs_value")]
        if not nbs_inds:
            return []

        list_url = self.config.url or NBS_ZXFB_URL
        hdrs = self._headers()
        raw_list = self.http_fetch(list_url, hdrs, None, self.config.timeout_sec)
        list_html = raw_list.decode("utf-8", errors="replace")

        # Deduplicate links by canonical URL while keeping longest clean title
        articles: dict[str, tuple[str, str]] = {}
        for href, ymd, inner in _NBS_LINK_RE.findall(list_html):
            pub_iso = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}"
            if not within_days(pub_iso, max(self.lookback_days, 5)):
                continue
            full_url = urljoin(list_url, href)
            title = _strip_html(inner)
            if not title or "..." in title and full_url in articles:
                continue
            prev = articles.get(full_url)
            if prev is None or len(title) > len(prev[1]):
                articles[full_url] = (pub_iso, title)

        facts = []
        body_cache: dict[str, str] = {}
        max_fetches = int(self.config.extra.get("max_article_fetches", 8))
        fetched = 0

        for art_url, (pub_iso, title) in sorted(articles.items(), key=lambda kv: kv[1][0], reverse=True):
            matched_inds = [ind for ind in nbs_inds if re.search(str(ind["nbs_title"]), title)]
            if not matched_inds:
                continue
            if art_url not in body_cache:
                if fetched >= max_fetches:
                    break
                try:
                    raw_art = self.http_fetch(art_url, hdrs, None, self.config.timeout_sec)
                    body_cache[art_url] = _strip_html(raw_art.decode("utf-8", errors="replace"))
                    fetched += 1
                except Exception as exc:  # noqa: BLE001
                    logger.debug("NBS article fetch failed (%s): %s", art_url, exc)
                    continue
            body_text = body_cache[art_url]
            full_text = f"{title} {body_text}"

            for ind in matched_inds:
                val, mo_hit = _extract_regex_value(str(ind["nbs_value"]), title)
                if val is None:
                    val, mo_hit = _extract_regex_value(str(ind["nbs_value"]), body_text)
                if val is None:
                    continue
                ym = _YR_MO_RE.search(title) or _YR_MO_RE.search(body_text[:400])
                if mo_hit is not None:
                    yr = int(ym.group(1)) if ym else int(pub_iso[:4])
                    if mo_hit > int(pub_iso[5:7]) + 1:
                        yr -= 1
                    period = f"{yr}年{mo_hit}月"
                elif ym:
                    period = f"{int(ym.group(1))}年{int(ym.group(2))}月"
                else:
                    period = infer_macro_period(ind, pub_iso, full_text[:200])

                f = build_macro_release(
                    source=self.source_id,
                    indicator_id=str(ind["id"]),
                    indicator_name=str(ind["name"]),
                    country=str(ind["country"]),
                    period=period,
                    actual=val,
                    unit=str(ind.get("unit") or ""),
                    surprise_threshold=to_float(ind.get("surprise_threshold")),
                    release_time=f"{pub_iso} 09:30:00",
                    sectors=list(ind.get("sectors") or []),
                    base_url=str(ind.get("base_url") or ""),
                    origin_market=str(ind.get("origin_market") or "A_share"),
                )
                if f is not None:
                    facts.append(f)

        return self.emit(facts)


class TushareCnMacroAdapter(StructuredSourceAdapter):
    """Backfill China monthly PBoC credit/M2 & NBS CPI/PMI releases via Tushare (``cn_m``, ``sf_month``, ``cn_pmi``)."""

    def fetch(self) -> list[RawFeedItem]:
        registry = load_macro_registry()
        by_id = {str(x["id"]): x for x in (registry.get("indicators") or [])}
        today = now_utc8().date()
        # Only emit the most recent 1-2 months to respect PIT (never backfill years of history)
        prev_y, prev_m = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
        prev2_y, prev2_m = (prev_y - 1, 12) if prev_m == 1 else (prev_y, prev_m - 1)
        start_m = f"{prev2_y}{prev2_m:02d}"
        end_m = f"{today.year}{today.month:02d}"
        today_iso = today.strftime("%Y-%m-%d")
        facts = []

        def _emit_one(ind_id: str, ym_str: str, val: float | None, prev_val: float | None = None) -> None:
            ind = by_id.get(ind_id)
            if ind is None or val is None or len(ym_str) < 6:
                return
            period = f"{int(ym_str[:4])}年{int(ym_str[4:6])}月"
            f = build_macro_release(
                source=self.source_id,
                indicator_id=ind_id,
                indicator_name=str(ind["name"]),
                country=str(ind["country"]),
                period=period,
                actual=round(val, 2),
                unit=str(ind.get("unit") or ""),
                previous=round(prev_val, 2) if prev_val is not None else None,
                surprise_threshold=to_float(ind.get("surprise_threshold")),
                release_time=f"{today_iso} 16:00:00",
                sectors=list(ind.get("sectors") or []),
                base_url=str(ind.get("base_url") or ""),
                origin_market=str(ind.get("origin_market") or "A_share"),
            )
            if f is not None:
                facts.append(f)

        # 1. PBoC M2 YoY
        try:
            rows = tushare_query(
                "cn_m",
                params={"start_m": start_m, "end_m": end_m},
                fields="month,m2_yoy,m1_yoy",
                http_fetch=self.http_fetch,
                timeout_sec=self.config.timeout_sec,
            )
            rows.sort(key=lambda r: str(r.get("month") or ""), reverse=True)
            if rows:
                ym0 = str(rows[0].get("month") or "")
                _emit_one("CN_M2_YOY", ym0, to_float(rows[0].get("m2_yoy")), to_float(rows[1].get("m2_yoy")) if len(rows) > 1 else None)
                _emit_one("CN_M1_YOY", ym0, to_float(rows[0].get("m1_yoy")), to_float(rows[1].get("m1_yoy")) if len(rows) > 1 else None)
        except Exception as exc:  # noqa: BLE001
            logger.debug("tushare cn_m failed: %s", exc)

        # 2. PBoC Social Financing (社融)
        try:
            rows = tushare_query(
                "sf_month",
                params={"start_m": start_m, "end_m": end_m},
                fields="month,inc_month,stk_endval",
                http_fetch=self.http_fetch,
                timeout_sec=self.config.timeout_sec,
            )
            rows.sort(key=lambda r: str(r.get("month") or ""), reverse=True)
            if rows:
                ym0 = str(rows[0].get("month") or "")
                _emit_one("CN_TSF", ym0, to_float(rows[0].get("inc_month")), to_float(rows[1].get("inc_month")) if len(rows) > 1 else None)
        except Exception as exc:  # noqa: BLE001
            logger.debug("tushare sf_month failed: %s", exc)

        # 3. NBS Official PMI
        try:
            rows = tushare_query(
                "cn_pmi",
                params={"start_m": start_m, "end_m": end_m},
                fields="month,pmi010000,pmi020100",
                http_fetch=self.http_fetch,
                timeout_sec=self.config.timeout_sec,
            )
            rows.sort(key=lambda r: str(r.get("month") or ""), reverse=True)
            if rows:
                ym0 = str(rows[0].get("month") or "")
                _emit_one("CN_PMI_MFG", ym0, to_float(rows[0].get("pmi010000")), to_float(rows[1].get("pmi010000")) if len(rows) > 1 else None)
                _emit_one("CN_PMI_NONMFG", ym0, to_float(rows[0].get("pmi020100")), to_float(rows[1].get("pmi020100")) if len(rows) > 1 else None)
        except Exception as exc:  # noqa: BLE001
            logger.debug("tushare cn_pmi failed: %s", exc)

        return self.emit(facts)
