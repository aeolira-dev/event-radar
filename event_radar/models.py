"""Strict L0 / L1 / L2 data contracts, UTC+8 PIT timestamp helpers, and schema validators."""

from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

from event_radar.security import canonicalize_url, sanitize_media_urls

UTC_PLUS_8 = timezone(timedelta(hours=8))
SNIPPET_MAX_LEN = 240
FACT_SUMMARY_MAX_LEN = 120
L1_SCHEMA_VERSION = "l1.v2"

VALID_EVENT_TYPES = frozenset(
    {
        "earnings_surprise",
        "major_order",
        "product_launch",
        "exec_change",
        "policy_macro",
        "risk_negative",
        "industry_supply",
        # Structured-source-only types (deterministic struct-v1 L1; never guessed by LLM)
        "capital_action",
        "fund_flow",
        "expectation_shift",
        "other",
    }
)

VALID_ORIGIN_MARKETS = frozenset({"A_share", "US_tech", "Global_macro"})

VALID_LINK_LEVELS = frozenset({"direct_company", "core_supply_chain", "theme_only"})

VALID_FACT_POLARITIES = frozenset({"positive", "negative", "mixed", "neutral"})

VALID_CONFIRMATION_LEVELS = frozenset({"official", "media_reported", "rumor_or_commentary"})

VALID_IMPACT_SCOPES = frozenset({"company", "industry", "macro"})

# Hard ban on subjective directional/sentiment score keys in L1 records.
FORBIDDEN_L1_KEYS = frozenset(
    {
        "score",
        "sentiment",
        "sentiment_score",
        "bullish_score",
        "bearish_score",
        "direction_score",
        "price_prediction",
        "target_price",
        "signal",
        "rating",
        "alpha_score",
    }
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
_FINGERPRINT_STRIP_RE = re.compile(r"[^\w\u4e00-\u9fff]+")


def now_utc8() -> datetime:
    """Return current time in UTC+08:00 with second precision."""
    return datetime.now(UTC_PLUS_8).replace(microsecond=0)


def now_utc8_iso() -> str:
    """Return current UTC+08:00 timestamp as second-precision ISO 8601 string."""
    return now_utc8().isoformat()


def clean_text(raw: str | None) -> str:
    """Strip HTML tags, unescape entities, and collapse whitespace."""
    if not raw:
        return ""
    unescaped = html.unescape(raw)
    no_tags = _HTML_TAG_RE.sub(" ", unescaped)
    return _WHITESPACE_RE.sub(" ", no_tags).strip()


def truncate_snippet(raw: str | None, max_len: int = SNIPPET_MAX_LEN) -> str:
    """Clean and hard-truncate text to <= max_len characters (default 240)."""
    cleaned = clean_text(raw)
    if len(cleaned) <= max_len:
        return cleaned
    if max_len <= 1:
        return cleaned[:max_len]
    return cleaned[: max_len - 1].rstrip() + "…"


_TZ_ABBREV_OFFSETS: dict[str, int] = {
    "UTC": 0,
    "GMT": 0,
    "Z": 0,
    "EST": -5,
    "EDT": -4,
    "CST": -6,
    "CDT": -5,
    "MST": -7,
    "MDT": -6,
    "PST": -8,
    "PDT": -7,
    "CET": 1,
    "CEST": 2,
    "BST": 1,
    "JST": 9,
    "KST": 9,
    "HKT": 8,
    "SGT": 8,
    "BJT": 8,
}

_TRAILING_TZ_ABBREV_RE = re.compile(
    r"^(?P<prefix>.+?)\s+(?P<abbr>UTC|GMT|EST|EDT|CST|CDT|MST|MDT|PST|PDT|CET|CEST|BST|JST|KST|HKT|SGT|BJT)$",
    re.IGNORECASE,
)


def parse_iso_datetime(value: str) -> datetime:
    """Parse timezone-aware ISO 8601 string into datetime."""
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp must include timezone offset: {value!r}")
    return dt


def parse_iso_utc8(value: str) -> datetime:
    """Parse timezone-aware ISO 8601 string and convert strictly to UTC+08:00."""
    return parse_iso_datetime(value).astimezone(UTC_PLUS_8)


def normalize_timestamp_iso(
    raw: str | int | float | None,
    fallback_iso: str,
    default_tz: timezone = UTC_PLUS_8,
) -> str:
    """Normalize any source timestamp (ISO, RFC 2822, tz abbrevs, CN datetime, epoch) strictly to UTC+08:00."""
    if raw is None or raw == "":
        return fallback_iso

    if isinstance(raw, (int, float)):
        ts = float(raw)
        if ts > 1e12:  # milliseconds
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=UTC_PLUS_8).replace(microsecond=0).isoformat()

    text = str(raw).strip()
    if not text:
        return fallback_iso

    if text.isdigit():
        ts = float(text)
        if ts > 1e12:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=UTC_PLUS_8).replace(microsecond=0).isoformat()

    # Try ISO 8601
    iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return dt.astimezone(UTC_PLUS_8).replace(microsecond=0).isoformat()
    except ValueError:
        pass

    # Normalize trailing timezone abbreviations (e.g. EST/EDT/PST/HKT) into numeric offsets for RFC 2822 / strptime
    rfc_candidate = text
    m_abbr = _TRAILING_TZ_ABBREV_RE.match(text)
    if m_abbr:
        abbr = m_abbr.group("abbr").upper()
        # Disambiguate CST: China Standard Time (+0800) when default_tz is UTC+8, US Central (-0600) otherwise
        if abbr == "CST" and default_tz == UTC_PLUS_8:
            off_h = 8
        else:
            off_h = _TZ_ABBREV_OFFSETS[abbr]
        sign = "+" if off_h >= 0 else "-"
        rfc_candidate = f"{m_abbr.group('prefix')} {sign}{abs(off_h):02d}00"

    # Try RFC 2822 (common in RSS/Atom feeds)
    try:
        dt = parsedate_to_datetime(rfc_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return dt.astimezone(UTC_PLUS_8).replace(microsecond=0).isoformat()
    except (TypeError, ValueError):
        pass

    # Try common datetime formats (with or without explicit trailing numeric offset)
    for fmt in (
        "%Y-%m-%d %H:%M:%S %z",
        "%Y-%m-%d %H:%M %z",
        "%Y/%m/%d %H:%M:%S %z",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%d",
    ):
        try:
            dt = datetime.strptime(rfc_candidate, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=default_tz)
            return dt.astimezone(UTC_PLUS_8).replace(microsecond=0).isoformat()
        except ValueError:
            continue

    return fallback_iso


def compute_event_id(source: str, canonical_url: str, title: str) -> str:
    """Deterministic event_id derived from source, canonical URL, and normalized title."""
    norm_title = clean_text(title).lower()
    basis = f"{source.strip()}|{canonical_url.strip()}|{norm_title}"
    digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]
    return f"ev_{digest}"


def compute_content_sha256(title: str, snippet: str) -> str:
    """Content fingerprint for cross-source deduplication and integrity audit."""
    payload = f"{clean_text(title)}\n{clean_text(snippet)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_title_fingerprint(title: str) -> str:
    """Normalized title hash for alert deduplication across near-duplicate headlines."""
    compact = _FINGERPRINT_STRIP_RE.sub("", clean_text(title).lower())
    return hashlib.sha256(compact.encode("utf-8")).hexdigest()[:16]


def utc8_date_from_iso(iso_ts: str) -> str:
    """Extract YYYY-MM-DD date shard in UTC+08:00 from an ISO 8601 timestamp."""
    dt = parse_iso_datetime(iso_ts).astimezone(UTC_PLUS_8)
    return dt.strftime("%Y-%m-%d")


@dataclass(slots=True)
class RawFeedItem:
    """Normalized raw item returned by any source adapter before L0 persistence."""

    source: str
    url: str
    title: str
    snippet: str
    published_at: str | int | float | None = None
    lang: str = "zh"
    origin_market_hint: str = "A_share"
    media_urls: list[str] = field(default_factory=list)
    extra_text_for_l1: str = ""
    raw_fulltext: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_l0_event(self, captured_at: str | None = None) -> L0Event:
        """Convert to an immutable, validated L0Event with strict truncation and URL hygiene."""
        cap = captured_at or now_utc8_iso()
        # Ensure captured_at is UTC+8 second-precision ISO
        cap_dt = parse_iso_datetime(cap).astimezone(UTC_PLUS_8).replace(microsecond=0)
        cap_iso = cap_dt.isoformat()

        canon_url = canonicalize_url(self.url)
        clean_title = clean_text(self.title)
        # Prefer explicit snippet; fall back to extra_text_for_l1 or title
        snippet_source = self.snippet or self.extra_text_for_l1 or clean_title
        short_snippet = truncate_snippet(snippet_source, SNIPPET_MAX_LEN)
        # Naive English/overseas timestamps default to UTC; Chinese feeds default to UTC+8; all output UTC+8
        lang_norm = (self.lang or "zh").strip().lower()
        default_tz = UTC if lang_norm.startswith("en") else UTC_PLUS_8
        pub_iso = normalize_timestamp_iso(
            self.published_at,
            fallback_iso=cap_iso,
            default_tz=default_tz,
        )
        event_id = compute_event_id(self.source, canon_url, clean_title)
        sha = compute_content_sha256(clean_title, short_snippet)
        media = sanitize_media_urls(self.media_urls)

        event = L0Event(
            event_id=event_id,
            source=self.source.strip(),
            url=canon_url,
            title=clean_title,
            snippet=short_snippet,
            published_at=pub_iso,
            captured_at=cap_iso,
            content_sha256=sha,
            lang=(self.lang or "zh").strip(),
            media_urls=media,
        )
        event.validate()
        return event


@dataclass(slots=True)
class L0Event:
    """L0 immutable raw index record (append-only, <= 240 char snippet, dual timestamps)."""

    event_id: str
    source: str
    url: str
    title: str
    snippet: str
    published_at: str
    captured_at: str
    content_sha256: str
    lang: str
    media_urls: list[str] = field(default_factory=list)

    def validate(self) -> None:
        if not self.event_id or not self.event_id.startswith("ev_"):
            raise ValueError(f"Invalid event_id: {self.event_id!r}")
        if not self.source:
            raise ValueError("L0Event.source is required")
        if not self.url:
            raise ValueError("L0Event.url is required")
        if not self.title:
            raise ValueError("L0Event.title is required")
        if len(self.snippet) > SNIPPET_MAX_LEN:
            raise ValueError(
                f"L0Event.snippet exceeds {SNIPPET_MAX_LEN} chars: {len(self.snippet)}"
            )
        pub_dt = parse_iso_datetime(self.published_at)
        cap_dt = parse_iso_datetime(self.captured_at)
        if cap_dt.utcoffset() != timedelta(hours=8):
            raise ValueError(f"captured_at must be UTC+08:00: {self.captured_at!r}")
        if pub_dt.tzinfo is None:
            raise ValueError("published_at must include timezone")
        if len(self.content_sha256) != 64:
            raise ValueError("content_sha256 must be 64-char hex SHA-256")
        if not self.lang:
            raise ValueError("L0Event.lang is required")
        for m_url in self.media_urls:
            if not (m_url.startswith("http://") or m_url.startswith("https://")):
                raise ValueError(f"Invalid media URL (binary/data URIs prohibited): {m_url!r}")

    def date_shard(self) -> str:
        return utc8_date_from_iso(self.captured_at)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "event_id": self.event_id,
            "source": self.source,
            "url": self.url,
            "title": self.title,
            "snippet": self.snippet,
            "published_at": self.published_at,
            "captured_at": self.captured_at,
            "content_sha256": self.content_sha256,
            "lang": self.lang,
        }
        if self.media_urls:
            payload["media_urls"] = list(self.media_urls)
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> L0Event:
        obj = cls(
            event_id=str(data["event_id"]),
            source=str(data["source"]),
            url=str(data["url"]),
            title=str(data["title"]),
            snippet=str(data["snippet"]),
            published_at=str(data["published_at"]),
            captured_at=str(data["captured_at"]),
            content_sha256=str(data["content_sha256"]),
            lang=str(data["lang"]),
            media_urls=list(data.get("media_urls") or []),
        )
        obj.validate()
        return obj


@dataclass(slots=True)
class L1Fact:
    """L1 real-time frozen objective fact extraction record (strictly NO subjective scores)."""

    event_id: str
    extracted_at: str
    model_version: str
    schema_version: str
    is_noise: bool
    event_type: str
    is_unexpected: bool
    origin_market: str
    entities: list[str]
    a_share_link_level: str
    linked_targets: list[str]
    key_numbers: list[str]
    # l1.v2 objective enrichment fields (backward-compatible defaults when reading l1.v1 rows)
    fact_summary: str = ""
    sectors: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    fact_polarity: str = "neutral"
    confirmation_level: str = "media_reported"
    impact_scope: str = "company"

    def validate(self) -> None:
        if not self.event_id:
            raise ValueError("L1Fact.event_id is required")
        parse_iso_datetime(self.extracted_at)
        if not self.model_version:
            raise ValueError("L1Fact.model_version is required")
        if not self.schema_version:
            raise ValueError("L1Fact.schema_version is required")
        if not isinstance(self.is_noise, bool):
            raise ValueError("L1Fact.is_noise must be bool")
        if self.event_type not in VALID_EVENT_TYPES:
            raise ValueError(f"Invalid event_type: {self.event_type!r}")
        if not isinstance(self.is_unexpected, bool):
            raise ValueError("L1Fact.is_unexpected must be bool")
        if self.origin_market not in VALID_ORIGIN_MARKETS:
            raise ValueError(f"Invalid origin_market: {self.origin_market!r}")
        if self.a_share_link_level not in VALID_LINK_LEVELS:
            raise ValueError(f"Invalid a_share_link_level: {self.a_share_link_level!r}")
        if self.fact_polarity not in VALID_FACT_POLARITIES:
            raise ValueError(f"Invalid fact_polarity: {self.fact_polarity!r}")
        if self.confirmation_level not in VALID_CONFIRMATION_LEVELS:
            raise ValueError(f"Invalid confirmation_level: {self.confirmation_level!r}")
        if self.impact_scope not in VALID_IMPACT_SCOPES:
            raise ValueError(f"Invalid impact_scope: {self.impact_scope!r}")
        if not isinstance(self.fact_summary, str):
            raise ValueError("L1Fact.fact_summary must be str")
        if len(self.fact_summary) > FACT_SUMMARY_MAX_LEN:
            self.fact_summary = truncate_snippet(self.fact_summary, FACT_SUMMARY_MAX_LEN)
        for attr in ("entities", "linked_targets", "key_numbers", "sectors", "tags"):
            val = getattr(self, attr)
            if not isinstance(val, list) or any(not isinstance(item, str) for item in val):
                raise ValueError(f"L1Fact.{attr} must be list[str]")

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "extracted_at": self.extracted_at,
            "model_version": self.model_version,
            "schema_version": self.schema_version,
            "is_noise": self.is_noise,
            "event_type": self.event_type,
            "is_unexpected": self.is_unexpected,
            "origin_market": self.origin_market,
            "fact_summary": self.fact_summary,
            "sectors": list(self.sectors),
            "tags": list(self.tags),
            "fact_polarity": self.fact_polarity,
            "confirmation_level": self.confirmation_level,
            "impact_scope": self.impact_scope,
            "entities": list(self.entities),
            "a_share_link_level": self.a_share_link_level,
            "linked_targets": list(self.linked_targets),
            "key_numbers": list(self.key_numbers),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> L1Fact:
        forbidden_found = FORBIDDEN_L1_KEYS.intersection(k.lower() for k in data.keys())
        if forbidden_found:
            raise ValueError(
                f"Forbidden subjective score/prediction keys in L1 record: {sorted(forbidden_found)}"
            )
        raw_summary = truncate_snippet(str(data.get("fact_summary") or ""), FACT_SUMMARY_MAX_LEN)
        obj = cls(
            event_id=str(data["event_id"]),
            extracted_at=str(data["extracted_at"]),
            model_version=str(data["model_version"]),
            schema_version=str(data["schema_version"]),
            is_noise=bool(data["is_noise"]) if isinstance(data["is_noise"], bool) else _strict_bool(data["is_noise"], "is_noise"),
            event_type=str(data["event_type"]),
            is_unexpected=bool(data["is_unexpected"]) if isinstance(data["is_unexpected"], bool) else _strict_bool(data["is_unexpected"], "is_unexpected"),
            origin_market=str(data["origin_market"]),
            entities=_str_list(data.get("entities")),
            a_share_link_level=str(data["a_share_link_level"]),
            linked_targets=_str_list(data.get("linked_targets")),
            key_numbers=_str_list(data.get("key_numbers")),
            fact_summary=raw_summary,
            sectors=_str_list(data.get("sectors")),
            tags=_str_list(data.get("tags"))[:6],
            fact_polarity=str(data.get("fact_polarity") or "neutral"),
            confirmation_level=str(data.get("confirmation_level") or "media_reported"),
            impact_scope=str(data.get("impact_scope") or "company"),
        )
        obj.validate()
        return obj


def _strict_bool(value: Any, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    raise ValueError(f"L1Fact.{field_name} must be boolean, got {type(value).__name__}")


def _str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"Expected list[str], got {type(value).__name__}")
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _opt_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    return float(val)


def _round_opt(val: float | None, digits: int = 4) -> float | None:
    return None if val is None else round(float(val), digits)


def _normalize_excess_map(raw: Any) -> dict[str, dict[str, float]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, float]] = {}
    for bm_key, metrics in raw.items():
        bm = str(bm_key).strip()
        if not bm or not isinstance(metrics, dict):
            continue
        clean_metrics: dict[str, float] = {}
        for m_key, m_val in metrics.items():
            if m_val is None or m_val == "":
                continue
            try:
                clean_metrics[str(m_key)] = round(float(m_val), 4)
            except (TypeError, ValueError):
                continue
        if clean_metrics:
            out[bm] = clean_metrics
    return out


@dataclass(slots=True)
class L2ImpulseRecord:
    """L2 post-hoc market reaction aligned strictly via L0.captured_at."""

    event_id: str
    captured_at: str
    target_raw: str
    sector: str
    target_symbol: str
    t1_date: str
    t3_date: str | None
    t5_date: str | None
    horizon_days: int
    next_open_gap_pct: float
    open_to_close_t1_pct: float
    max_impulse_3d_pct: float | None
    close_t3_pct: float | None
    max_impulse_5d_pct: float | None
    close_t5_pct: float | None
    labeled_at: str
    # Backward-compatible extensions (all defaulted for legacy L2 JSONL & callers)
    market: str = "A_share"  # "A_share" | "US"
    benchmark_symbol: str = ""  # Primary benchmark key, e.g. "CSI300" or "US_SPY"
    t1_close_pct: float | None = None  # Close-to-close T1 return: (T1.close / pre_close - 1) * 100
    pre_5d_ret_pct: float | None = None  # Strictly PIT pre-event 5d return prior to T1
    pre_5d_excess_pct: float | None = None  # Pre-event 5d excess return vs primary benchmark
    excess_gap_pct: float | None = None  # T1 open gap excess vs primary benchmark
    excess_t1_intraday_pct: float | None = None  # T1 open->close excess vs primary benchmark
    excess_t1_close_pct: float | None = None  # T1 close-to-close excess vs primary benchmark
    excess_t3_pct: float | None = None  # T1 open->T3 close excess vs primary benchmark
    excess_t5_pct: float | None = None  # T1 open->T5 close excess vs primary benchmark
    excess_by_benchmark: dict[str, dict[str, float]] = field(default_factory=dict)

    def date_shard(self) -> str:
        return utc8_date_from_iso(self.captured_at)

    @staticmethod
    def _is_weekend_iso(date_str: str | None) -> bool:
        if not date_str:
            return False
        try:
            return date.fromisoformat(str(date_str)[:10]).weekday() >= 5
        except ValueError:
            return True

    def has_weekend_t1(self) -> bool:
        return self._is_weekend_iso(self.t1_date)

    def has_weekend_t3(self) -> bool:
        return self._is_weekend_iso(self.t3_date)

    def has_weekend_t5(self) -> bool:
        return self._is_weekend_iso(self.t5_date)

    def dedup_rank(self) -> tuple[int, int, int, int]:
        """Monotonic preference rank for deduplicating append-only L2 rows per (event_id, target_symbol).

        1. Rows whose t3/t5 dates are free of legacy synthetic weekend bars always beat corrupted rows.
        2. Among clean rows, prefer higher completed horizon_days (1 -> 3 -> 5).
        3. At equal horizon, prefer benchmark-enriched rows and broader multi-benchmark coverage.
        """
        clean_dates = 0 if (self.has_weekend_t3() or self.has_weekend_t5()) else 1
        return (
            clean_dates,
            int(self.horizon_days),
            1 if self.benchmark_symbol else 0,
            len(self.excess_by_benchmark),
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "event_id": self.event_id,
            "captured_at": self.captured_at,
            "target_raw": self.target_raw,
            "sector": self.sector,
            "target_symbol": self.target_symbol,
            "t1_date": self.t1_date,
            "t3_date": self.t3_date,
            "t5_date": self.t5_date,
            "horizon_days": self.horizon_days,
            "next_open_gap_pct": round(self.next_open_gap_pct, 4),
            "open_to_close_t1_pct": round(self.open_to_close_t1_pct, 4),
            "max_impulse_3d_pct": _round_opt(self.max_impulse_3d_pct),
            "close_t3_pct": _round_opt(self.close_t3_pct),
            "max_impulse_5d_pct": _round_opt(self.max_impulse_5d_pct),
            "close_t5_pct": _round_opt(self.close_t5_pct),
            "labeled_at": self.labeled_at,
            "market": self.market or "A_share",
        }
        if self.benchmark_symbol:
            payload["benchmark_symbol"] = self.benchmark_symbol
        if self.t1_close_pct is not None:
            payload["t1_close_pct"] = _round_opt(self.t1_close_pct)
        if self.pre_5d_ret_pct is not None:
            payload["pre_5d_ret_pct"] = _round_opt(self.pre_5d_ret_pct)
        if self.pre_5d_excess_pct is not None:
            payload["pre_5d_excess_pct"] = _round_opt(self.pre_5d_excess_pct)
        if self.excess_gap_pct is not None:
            payload["excess_gap_pct"] = _round_opt(self.excess_gap_pct)
        if self.excess_t1_intraday_pct is not None:
            payload["excess_t1_intraday_pct"] = _round_opt(self.excess_t1_intraday_pct)
        if self.excess_t1_close_pct is not None:
            payload["excess_t1_close_pct"] = _round_opt(self.excess_t1_close_pct)
        if self.excess_t3_pct is not None:
            payload["excess_t3_pct"] = _round_opt(self.excess_t3_pct)
        if self.excess_t5_pct is not None:
            payload["excess_t5_pct"] = _round_opt(self.excess_t5_pct)
        clean_excess = _normalize_excess_map(self.excess_by_benchmark)
        if clean_excess:
            payload["excess_by_benchmark"] = clean_excess
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> L2ImpulseRecord:
        return cls(
            event_id=str(data["event_id"]),
            captured_at=str(data["captured_at"]),
            target_raw=str(data["target_raw"]),
            sector=str(data.get("sector", "")),
            target_symbol=str(data["target_symbol"]),
            t1_date=str(data["t1_date"]),
            t3_date=data.get("t3_date"),
            t5_date=data.get("t5_date"),
            horizon_days=int(data["horizon_days"]),
            next_open_gap_pct=float(data["next_open_gap_pct"]),
            open_to_close_t1_pct=float(data["open_to_close_t1_pct"]),
            max_impulse_3d_pct=_opt_float(data.get("max_impulse_3d_pct")),
            close_t3_pct=_opt_float(data.get("close_t3_pct")),
            max_impulse_5d_pct=_opt_float(data.get("max_impulse_5d_pct")),
            close_t5_pct=_opt_float(data.get("close_t5_pct")),
            labeled_at=str(data["labeled_at"]),
            market=str(data.get("market") or "A_share"),
            benchmark_symbol=str(data.get("benchmark_symbol") or ""),
            t1_close_pct=_opt_float(data.get("t1_close_pct")),
            pre_5d_ret_pct=_opt_float(data.get("pre_5d_ret_pct")),
            pre_5d_excess_pct=_opt_float(data.get("pre_5d_excess_pct")),
            excess_gap_pct=_opt_float(data.get("excess_gap_pct")),
            excess_t1_intraday_pct=_opt_float(data.get("excess_t1_intraday_pct")),
            excess_t1_close_pct=_opt_float(data.get("excess_t1_close_pct")),
            excess_t3_pct=_opt_float(data.get("excess_t3_pct")),
            excess_t5_pct=_opt_float(data.get("excess_t5_pct")),
            excess_by_benchmark=_normalize_excess_map(data.get("excess_by_benchmark")),
        )
