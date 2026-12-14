"""Structured (numeric, deterministic) source framework.

Structured sources crawl *primary* disclosure/data endpoints (exchanges, statistics bureaus,
regulators, futures exchanges, US Treasury/BLS/SEC) or third-party backfills (Tushare) and turn
threshold-crossing rows into :class:`StructuredFact` objects.

Design contract (see docs/architecture.md §结构化确定性源):

* Every fact carries a **provider-independent** ``fact_kind`` + ``fact_key``. The L0 URL embeds
  ``er_fact=<kind>:<key>`` on a provider-independent base page, so the same fact crawled first
  from the primary source and later from a backfill provider is dropped by the existing L0
  URL de-duplication (first/fastest provider wins).
* The L1 record is built **deterministically** from the numbers (``model_version=struct-v1``);
  no LLM is called, ``is_unexpected`` is computed from actual-vs-expectation, never guessed.
* Only derived one-sentence facts + key numbers are written; raw third-party tables are never
  mirrored into the public data repo.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from event_radar.config import bare_six_digit, normalize_ashare_code
from event_radar.models import (
    FACT_SUMMARY_MAX_LEN,
    UTC_PLUS_8,
    L1Fact,
    RawFeedItem,
    now_utc8,
    now_utc8_iso,
    truncate_snippet,
)
from event_radar.sources.base import BaseSourceAdapter

if TYPE_CHECKING:  # pragma: no cover
    from event_radar.config import SectorMap
    from event_radar.models import L0Event

STRUCT_MODEL_VERSION = "struct-v1"
STRUCT_METADATA_KEY = "structured_l1"
MARKET_WIDE_SECTOR = "宏观与全市场"

# Provider-independent base pages used to build canonical fact URLs.
CNINFO_STOCK_PAGE = "https://www.cninfo.com.cn/new/disclosure/stock"
FACT_BASE_PAGES: dict[str, str] = {
    "margin_market": "https://www.sse.com.cn/market/othersdata/margin/sum/",
    "etf_flow_summary": "https://www.sse.com.cn/market/funddata/volumn/etfvolumn/",
    "market_sentiment": "https://quote.eastmoney.com/ztb/",
    "sector_flow": "https://data.10jqka.com.cn/funds/hyzjl/",
    "northbound": "https://www.hkex.com.hk/Mutual-Market/Stock-Connect/Statistics/Historical-Daily",
    "southbound": "https://www.hkex.com.hk/Mutual-Market/Stock-Connect/Statistics/Historical-Daily",
    "macro_release": "https://www.stats.gov.cn/sj/zxfb/",
    "macro_calendar": "https://www.stats.gov.cn/sj/fbrc/",
    "futures_move": "https://www.shfe.com.cn/reports/tradedata/dailyandweeklydata/",
    "treasury_auction": "https://www.treasurydirect.gov/auctions/announcements-data-results/",
    "insider_trade": "https://www.sec.gov/cgi-bin/browse-edgar",
    "earnings_calendar_us": "https://www.nasdaq.com/market-activity/earnings",
    "earnings_surprise_us": "https://www.nasdaq.com/market-activity/earnings",
    "unlock_calendar": "https://www.cninfo.com.cn/new/commonUrl?url=data/ycjs",
    "futures_basis": "https://www.cffex.com.cn/sj/hqsj/rtj/",
    "research_rating": "https://data.eastmoney.com/report/",
    "interactive_qa": "https://irm.cninfo.com.cn/",
}

VALID_STRUCT_EVENT_TYPES = frozenset(
    {
        "earnings_surprise",
        "major_order",
        "product_launch",
        "risk_negative",
        "policy_macro",
        "industry_supply",
        "capital_action",
        "fund_flow",
        "expectation_shift",
        "other",
    }
)


# --------------------------------------------------------------------------------------
# Number formatting helpers (deterministic, identical across providers)
# --------------------------------------------------------------------------------------


def to_float(raw: Any) -> float | None:
    """Parse numbers like '1,234.5', '3.2%', '-', None, '6,743B' (suffix ignored) into float."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return None if math.isnan(val) or math.isinf(val) else val
    text = str(raw).strip().replace(",", "").replace("，", "")
    if not text or text in {"-", "--", "—", "None", "null", "NaN", "nan"}:
        return None
    text = text.rstrip("%").strip()
    mult = 1.0
    suffix_mult = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12, "万": 1e4, "亿": 1e8}
    if text and text[-1] in suffix_mult:
        mult = suffix_mult[text[-1]]
        text = text[:-1]
    try:
        val = float(text) * mult
    except ValueError:
        return None
    return None if math.isnan(val) or math.isinf(val) else val


def fmt_cny(amount_yuan: float | None) -> str:
    """Format CNY amount: >=1e8 -> 'x.xx亿元', >=1e4 -> 'x万元'."""
    if amount_yuan is None:
        return "-"
    sign = "-" if amount_yuan < 0 else ""
    val = abs(amount_yuan)
    if val >= 1e8:
        return f"{sign}{val / 1e8:.2f}亿元"
    if val >= 1e4:
        return f"{sign}{val / 1e4:.0f}万元"
    return f"{sign}{val:.0f}元"


def fmt_usd(amount_usd: float | None) -> str:
    if amount_usd is None:
        return "-"
    sign = "-" if amount_usd < 0 else ""
    val = abs(amount_usd)
    if val >= 1e9:
        return f"{sign}${val / 1e9:.2f}B"
    if val >= 1e6:
        return f"{sign}${val / 1e6:.2f}M"
    if val >= 1e3:
        return f"{sign}${val / 1e3:.0f}K"
    return f"{sign}${val:.0f}"


def fmt_shares(shares: float | None) -> str:
    if shares is None:
        return "-"
    val = abs(shares)
    sign = "-" if shares < 0 else ""
    if val >= 1e8:
        return f"{sign}{val / 1e8:.2f}亿股"
    if val >= 1e4:
        return f"{sign}{val / 1e4:.0f}万股"
    return f"{sign}{val:.0f}股"


def fmt_pct(value: float | None, signed: bool = True, digits: int = 2) -> str:
    if value is None:
        return "-"
    return f"{value:+.{digits}f}%" if signed else f"{value:.{digits}f}%"


def norm_date(raw: Any) -> str:
    """Normalize '20261210' / '2026-12-10' / '2026/12/10 15:00' / date / epoch-ms into 'YYYY-MM-DD'."""
    if raw is None:
        return ""
    if isinstance(raw, datetime):
        return raw.astimezone(UTC_PLUS_8).strftime("%Y-%m-%d") if raw.tzinfo else raw.strftime("%Y-%m-%d")
    if isinstance(raw, date):
        return raw.strftime("%Y-%m-%d")
    if isinstance(raw, (int, float)) and raw > 1e11:  # epoch milliseconds
        return datetime.fromtimestamp(raw / 1000, tz=UTC_PLUS_8).strftime("%Y-%m-%d")
    text = str(raw).strip()
    if not text:
        return ""
    head = text.split(" ")[0].split("T")[0].replace("/", "-").replace(".", "-")
    if len(head) == 8 and head.isdigit():
        return f"{head[:4]}-{head[4:6]}-{head[6:]}"
    parts = head.split("-")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
    return ""


def compact_date(iso_day: str) -> str:
    return iso_day.replace("-", "")


def today_utc8() -> str:
    return now_utc8().strftime("%Y-%m-%d")


def recent_days(n: int, end: str | None = None) -> list[str]:
    """Return the last ``n`` calendar days (newest first) as YYYY-MM-DD in UTC+8."""
    end_day = datetime.strptime(end, "%Y-%m-%d").date() if end else now_utc8().date()
    return [(end_day - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(max(1, n))]


def within_days(iso_day: str, max_age_days: int, ref: str | None = None) -> bool:
    """True if ``iso_day`` is not older than ``max_age_days`` before ``ref`` (default today UTC+8)."""
    if not iso_day:
        return False
    try:
        d = datetime.strptime(iso_day, "%Y-%m-%d").date()
        r = datetime.strptime(ref, "%Y-%m-%d").date() if ref else now_utc8().date()
    except ValueError:
        return False
    return (r - d).days <= max_age_days


def fact_url(fact_kind: str, fact_key: str, stock_code: str = "", base_url: str = "") -> str:
    """Provider-independent canonical URL embedding ``er_fact=<kind>:<key>`` for cross-source dedup."""
    if stock_code:
        six = bare_six_digit(normalize_ashare_code(stock_code))
        base = f"{CNINFO_STOCK_PAGE}?stockCode={six}" if six.isdigit() else (base_url or CNINFO_STOCK_PAGE)
    else:
        base = base_url or FACT_BASE_PAGES.get(fact_kind) or "https://github.com/aeolira-dev/event-radar"
    parts = urlsplit(base)
    params = [(k, v) for k, v in parse_qsl(parts.query) if k != "er_fact"]
    params.append(("er_fact", f"{fact_kind}:{fact_key}"))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), ""))


def fact_kind_from_url(url: str) -> str:
    """Recover ``fact_kind`` from a canonical structured-fact URL (``""`` if not a structured fact)."""
    try:
        query = urlsplit(url).query
    except ValueError:
        return ""
    for key, value in parse_qsl(query):
        if key == "er_fact":
            return value.split(":", 1)[0]
    return ""


# Digest / views panel grouping of structured fact kinds (display-only; unknown kinds fall into "其他结构化").
STRUCT_PANELS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("预期差", ("earnings_preannounce", "consensus_revision", "research_rating", "earnings_surprise_us", "macro_release")),
    ("资金流向", ("northbound", "southbound", "margin_market", "etf_share_change", "etf_flow_summary", "sector_flow", "market_sentiment", "futures_basis", "top_list_inst")),
    ("股东与资本动作", ("block_trade", "holder_trade", "buyback", "insider_trade", "unlock", "survey", "interactive_qa")),
    ("日历前瞻", ("unlock_calendar", "macro_calendar", "earnings_calendar_us", "treasury_auction")),
    ("商品期货", ("futures_move",)),
)
STRUCT_PANEL_OTHER = "其他结构化"


def struct_panel_for_kind(fact_kind: str) -> str:
    for panel, kinds in STRUCT_PANELS:
        if fact_kind in kinds:
            return panel
    return STRUCT_PANEL_OTHER

# --------------------------------------------------------------------------------------
# StructuredFact
# --------------------------------------------------------------------------------------


@dataclass(slots=True)
class StructuredFact:
    """A provider-independent, threshold-triggered numeric fact ready for L0/L1."""

    source: str
    fact_kind: str
    fact_key: str
    title: str
    snippet: str
    event_type: str
    origin_market: str = "A_share"
    published_at: str | None = None
    fact_polarity: str = "neutral"
    is_unexpected: bool = False
    impact_scope: str = "company"
    confirmation_level: str = "official"
    stock_codes: list[str] = field(default_factory=list)
    sectors: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    entities: list[str] = field(default_factory=list)
    key_numbers: list[str] = field(default_factory=list)
    fact_summary: str = ""
    a_share_link_level: str = ""
    base_url: str = ""
    lang: str = "zh"
    numbers: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.event_type not in VALID_STRUCT_EVENT_TYPES:
            raise ValueError(f"Invalid structured event_type: {self.event_type!r}")
        self.stock_codes = [normalize_ashare_code(c) for c in self.stock_codes if str(c).strip()]

    @property
    def url(self) -> str:
        primary_stock = self.stock_codes[0] if (self.stock_codes and not self.base_url) else ""
        return fact_url(self.fact_kind, self.fact_key, stock_code=primary_stock, base_url=self.base_url)

    def l1_payload(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "origin_market": self.origin_market,
            "fact_polarity": self.fact_polarity,
            "is_unexpected": bool(self.is_unexpected),
            "impact_scope": self.impact_scope,
            "confirmation_level": self.confirmation_level,
            "stock_codes": list(self.stock_codes),
            "sectors": list(self.sectors),
            "tags": list(self.tags),
            "entities": list(self.entities),
            "key_numbers": list(self.key_numbers),
            "fact_summary": self.fact_summary or self.title,
            "a_share_link_level": self.a_share_link_level,
        }

    def to_raw_item(self) -> RawFeedItem:
        meta: dict[str, Any] = {
            STRUCT_METADATA_KEY: self.l1_payload(),
            "fact_kind": self.fact_kind,
            "fact_key": self.fact_key,
            "provider": self.source,
        }
        if self.stock_codes:
            meta["stock_code"] = self.stock_codes[0]
        if self.numbers:
            meta["numbers"] = dict(self.numbers)
        return RawFeedItem(
            source=self.source,
            url=self.url,
            title=self.title,
            snippet=self.snippet or self.title,
            published_at=self.published_at,
            lang=self.lang,
            origin_market_hint=self.origin_market,
            metadata=meta,
        )


# --------------------------------------------------------------------------------------
# Deterministic L1 builder (called by L1Extractor before any LLM spend)
# --------------------------------------------------------------------------------------


def build_structured_l1(
    event: L0Event,
    payload: dict[str, Any],
    sector_map: SectorMap | None = None,
    schema_version: str = "l1.v2",
) -> L1Fact:
    """Build an L1Fact purely from the structured payload (zero LLM, exact numbers)."""
    stock_codes = [normalize_ashare_code(str(c)) for c in payload.get("stock_codes") or [] if str(c).strip()]
    sectors: list[str] = []
    for sec in payload.get("sectors") or []:
        sec_s = str(sec).strip()
        if not sec_s:
            continue
        if sector_map is not None:
            for norm in sector_map.normalize_sector_name(sec_s) or ([sec_s] if sec_s == MARKET_WIDE_SECTOR else []):
                if norm not in sectors:
                    sectors.append(norm)
        elif sec_s not in sectors:
            sectors.append(sec_s)
    if sector_map is not None:
        for code in stock_codes:
            found = sector_map.lookup_stock_sector(code)
            if not found and code in sector_map.by_etf:
                found = sector_map.by_etf[code].name
            if found and found not in sectors:
                sectors.append(found)

    link_level = str(payload.get("a_share_link_level") or "")
    if not link_level:
        if stock_codes:
            link_level = "direct_company"
        elif sectors and sectors != [MARKET_WIDE_SECTOR]:
            link_level = "core_supply_chain"
        else:
            link_level = "theme_only"

    linked_targets: list[str] = []
    for item in [*stock_codes, *sectors]:
        if item and item != MARKET_WIDE_SECTOR and item not in linked_targets:
            linked_targets.append(item)

    entities = [str(e) for e in payload.get("entities") or [] if str(e).strip()]
    tags = [str(t) for t in payload.get("tags") or [] if str(t).strip()][:6]
    key_numbers = [str(n) for n in payload.get("key_numbers") or [] if str(n).strip()]

    fact = L1Fact(
        event_id=event.event_id,
        extracted_at=now_utc8_iso(),
        model_version=STRUCT_MODEL_VERSION,
        schema_version=schema_version,
        is_noise=False,
        event_type=str(payload.get("event_type") or "other"),
        is_unexpected=bool(payload.get("is_unexpected", False)),
        origin_market=str(payload.get("origin_market") or "A_share"),
        entities=entities,
        a_share_link_level=link_level,
        linked_targets=linked_targets,
        key_numbers=key_numbers,
        fact_summary=truncate_snippet(str(payload.get("fact_summary") or event.title), FACT_SUMMARY_MAX_LEN),
        sectors=[s for s in sectors if s != MARKET_WIDE_SECTOR] or ([MARKET_WIDE_SECTOR] if MARKET_WIDE_SECTOR in sectors else []),
        tags=tags,
        fact_polarity=str(payload.get("fact_polarity") or "neutral"),
        confirmation_level=str(payload.get("confirmation_level") or "official"),
        impact_scope=str(payload.get("impact_scope") or "company"),
    )
    fact.validate()
    return fact


# --------------------------------------------------------------------------------------
# Adapter base
# --------------------------------------------------------------------------------------


class StructuredSourceAdapter(BaseSourceAdapter):
    """Base class for structured adapters: threshold lookup + StructuredFact -> RawFeedItem."""

    @property
    def source_id(self) -> str:
        return self.config.id

    def threshold(self, name: str, default: float) -> float:
        raw = self.config.extra.get(name, default)
        val = to_float(raw)
        return float(default) if val is None else val

    def thresholds(self, defaults: dict[str, float] | None = None) -> dict[str, float]:
        if defaults is not None:
            return {k: self.threshold(k, v) for k, v in defaults.items()}
        out: dict[str, float] = {}
        for k, v in self.config.extra.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                out[k] = float(v)
        return out

    @property
    def lookback_days(self) -> int:
        return max(1, int(self.config.extra.get("lookback_days", 3)))

    def emit(self, facts: list[StructuredFact | None]) -> list[RawFeedItem]:
        out: list[RawFeedItem] = []
        seen: set[str] = set()
        for fact in facts:
            if fact is None:
                continue
            ident = f"{fact.fact_kind}:{fact.fact_key}"
            if ident in seen:
                continue
            seen.add(ident)
            out.append(fact.to_raw_item())
            if self.config.max_items > 0 and len(out) >= self.config.max_items:
                break
        return out
