"""Zero-LLM Universal Macro & Industry Interactive Node Map Engine (v3).

Builds a unified, zero-CDN, warm editorial interactive node constellation
(`views/tracker.html` & `docs/tracker.html`) strictly from immutable L0 + L1
(and optional L2 + optional derived `views/quotes.json`) archive files:

1. **Default View — `🌐 宏观全景` (`rules/macro_map.toml`)**:
   16 universal global & China macro hubs (Fed rates, China monetary/fiscal,
   geopolitics/tariffs, global FX/liquidity, crude oil, gold, industrial metals,
   coal/power, shipping, chemicals, equities, property/infra, A-share capital,
   AI/semiconductors, new energy/EV, consumption) on a clean universal dot-grid
   concentric field — zero hardcoded plastic background boxes.
2. **View 2 — `🏭 行业版图` (Official SW 2021 Level-1 31 Industries)**:
   Macro hub connected to active official Shenwan 2021 Level-1 industries using
   deterministic macro/industry weighting (quiet zero-activity nodes hidden by
   default with a 1-click toggle).
3. **View 3+ — Topic Drill-Down Chains (`rules/tracker_*.toml`, e.g. `🛢️ 能源化工链`)**:
   Standardized national/macro industry chains (zero local city/shop bias).

Key intellectual-honesty principles:
- Universal node metric is deterministic **影响权重** (`0..99`, signed `+`/`-`/`±`
  by objective event polarity, scope, confirmation authority, and surprise — NOT
  raw news counts and NEVER subjective LLM stock-price predictions).
- Graph edges show ONLY real causal mechanism labels (`成本冲击`, `利率传导`,
  `政策拉动`, etc.) — NEVER fabricated hardcoded lag days.
- Hovering any node reveals a floating preview card showing real macro reference
  prices (from optional `views/quotes.json` or verified PIT news rate/price
  mentions; cleanly omitted when unavailable) plus top key events.
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from event_radar.config import SectorMap, load_toml, project_root
from event_radar.models import L0Event, L1Fact, L2ImpulseRecord, now_utc8_iso, parse_iso_utc8
from event_radar.provenance import (
    classify_source_tier,
    compute_publish_lag_minutes,
    extract_origin_publisher,
    is_non_financial_local_incident,
    source_tier_label,
    source_tier_rank,
)
from event_radar.quotes import (
    load_macro_quotes_snapshot,
    load_price_history_snapshot,
    resolve_etf_info,
)
from event_radar.sentiment import (
    _resolve_sentiment_sectors,
    compute_market_sentiment,
    load_sentiment_rules,
)
from event_radar.sessions import publish_lag_hours
from event_radar.storage import JsonlArchiveStore

_ASCII_SHORT_RE = re.compile(r"^[a-z0-9_+.-]{1,5}$")
_SHINGLE_CLEAN_RE = re.compile(r"[^\w\u4e00-\u9fff]+", re.UNICODE)
_CODE_IN_TEXT_RE = re.compile(r"(?:stockCode=|(?<!\d))([0369]\d{5})(?:\.(?:SH|SZ|BJ))?(?!\d)")
_METRIC_RE = re.compile(
    r"(?:"
    r"[+-]?\d+(?:\.\d+)?\s*(?:%|个基点|bps|bp|个百分点|美元/桶|元/吨|万元/吨|万桶|亿吨|万吨|亿元|亿(?!人|次)|万美元|亿美元|吉瓦|GW|套|美元|港元)"
    r"|(?:指数为|指数报)\s*\d+(?:\.\d+)?"
    r"|\$\s*\d+(?:\.\d+)?(?:\s*[BMK])?"
    r")",
    re.IGNORECASE,
)

_CONF_ORDER = {"official": 0, "media_reported": 1, "rumor_or_commentary": 2}
_SENTIMENT_RULES_CACHE: dict[str, Any] | None = None
_RELATION_LABEL_MAP: dict[str, str] = {
    "cost_push": "成本传导",
    "substitute_benefit": "路线替代",
    "profit_lift": "盈利直连",
    "demand_pull": "需求拉动",
    "logistics": "航运物流",
    "macro_link": "宏观映射",
}
_OPS_TAGS = frozenset(
    {
        "price_up",
        "price_down",
        "price_quote",
        "supply_tight",
        "supply_loose",
        "inventory_draw",
        "inventory_build",
        "margin",
        "policy_geo",
    }
)

# Disjoint clockwise grouping of all 31 official SW2021 Level-1 industries around central Macro hub (680, 340)
_SW_CLUSTER_GROUPS: list[tuple[str, list[str]]] = [
    ("金融与地产", ["非银金融", "银行", "房地产", "建筑装饰", "综合"]),
    ("科技与数字", ["电子", "计算机", "通信", "传媒"]),
    ("高端制造", ["电力设备", "汽车", "机械设备", "国防军工", "交通运输", "公用事业", "环保"]),
    ("消费与医药", ["医药生物", "家用电器", "食品饮料", "农林牧渔", "社会服务", "商贸零售", "轻工制造", "纺织服饰", "美容护理"]),
    ("能源与周期", ["石油石化", "基础化工", "煤炭", "有色金属", "钢铁", "建筑材料"]),
]


def _sentiment_rules() -> dict[str, Any]:
    global _SENTIMENT_RULES_CACHE
    if _SENTIMENT_RULES_CACHE is None:
        _SENTIMENT_RULES_CACHE = load_sentiment_rules()
    return _SENTIMENT_RULES_CACHE


def _compile_keyword_pattern(raw_kw: str) -> re.Pattern[str] | None:
    kw = str(raw_kw).strip().lower()
    if not kw:
        return None
    escaped = re.escape(kw)
    if _ASCII_SHORT_RE.match(kw):
        return re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", re.IGNORECASE)
    return re.compile(escaped, re.IGNORECASE)


def _compile_pattern_list(keywords: list[str]) -> list[re.Pattern[str]]:
    out: list[re.Pattern[str]] = []
    for raw in keywords:
        pat = _compile_keyword_pattern(raw)
        if pat is not None:
            out.append(pat)
    return out


_BOUNDED_PAT_RE = re.compile(r"^\(\?<!\[a-z0-9\]\)(.+)\(\?!\[a-z0-9\]\)$")
_UNESCAPE_RE = re.compile(r"\\(.)")


def _build_node_fast_plan(
    patterns: list[re.Pattern[str]],
) -> tuple[tuple[str, ...], tuple[tuple[str, re.Pattern[str]], ...]]:
    direct_subs: list[str] = []
    gated_res: list[tuple[str, re.Pattern[str]]] = []
    for pat in patterns:
        raw_p = pat.pattern
        m = _BOUNDED_PAT_RE.match(raw_p)
        if m:
            lit = _UNESCAPE_RE.sub(r"\1", m.group(1)).lower()
            gated_res.append((lit, pat))
        else:
            lit = _UNESCAPE_RE.sub(r"\1", raw_p).lower()
            direct_subs.append(lit)
    return tuple(direct_subs), tuple(gated_res)


def _match_node_plan(
    text: str,
    text_low: str,
    plan: tuple[tuple[str, ...], tuple[tuple[str, re.Pattern[str]], ...]],
) -> bool:
    direct_subs, gated_res = plan
    for s in direct_subs:
        if s in text_low:
            return True
    for s, pat in gated_res:
        if s in text_low and pat.search(text):
            return True
    return False


@dataclass(slots=True)
class NodeMatcher:
    node_id: str
    direct_patterns: list[re.Pattern[str]]
    context_patterns: list[re.Pattern[str]]
    required_context_patterns: list[re.Pattern[str]]
    exclude_patterns: list[re.Pattern[str]]
    # tracker-v2 exact identifiers (normalized upper-case codes / futures product codes)
    codes: frozenset[str] = frozenset()
    etf_code: str = ""
    futures_products: frozenset[str] = frozenset()
    _direct_plan: tuple[tuple[str, ...], tuple[tuple[str, re.Pattern[str]], ...]] = field(
        init=False, repr=False
    )
    _context_plan: tuple[tuple[str, ...], tuple[tuple[str, re.Pattern[str]], ...]] = field(
        init=False, repr=False
    )
    _req_plan: tuple[tuple[str, ...], tuple[tuple[str, re.Pattern[str]], ...]] = field(
        init=False, repr=False
    )
    _exclude_plan: tuple[tuple[str, ...], tuple[tuple[str, re.Pattern[str]], ...]] = field(
        init=False, repr=False
    )

    def __post_init__(self) -> None:
        self._direct_plan = _build_node_fast_plan(self.direct_patterns)
        self._context_plan = _build_node_fast_plan(self.context_patterns)
        self._req_plan = _build_node_fast_plan(self.required_context_patterns)
        self._exclude_plan = _build_node_fast_plan(self.exclude_patterns)

    def matches(self, text: str, text_low: str | None = None) -> bool:
        tl = text.lower() if text_low is None else text_low
        if self.exclude_patterns and _match_node_plan(text, tl, self._exclude_plan):
            return False
        if self.direct_patterns and _match_node_plan(text, tl, self._direct_plan):
            return True
        if self.context_patterns and _match_node_plan(text, tl, self._context_plan):
            if not self.required_context_patterns:
                return True
            return _match_node_plan(text, tl, self._req_plan)
        return False

    def match_event(
        self,
        text: str,
        linked_codes: set[str] | frozenset[str] = frozenset(),
        futures_product: str = "",
        text_low: str | None = None,
    ) -> list[str]:
        """Return the list of match channels (`code` / `etf` / `futures` / `keyword`); empty = no match.

        Identifier channels are exact and are never vetoed by `exclude_keywords`.
        """
        via: list[str] = []
        if linked_codes:
            if self.codes and (self.codes & linked_codes):
                via.append("code")
            if self.etf_code and self.etf_code in linked_codes:
                via.append("etf")
        if futures_product and futures_product in self.futures_products:
            via.append("futures")
        if self.matches(text, text_low=text_low):
            via.append("keyword")
        return via


# ---------------------------------------------------------------------------------------------
# tracker-v2 identifier helpers (company codes / futures products / structured-fact references)
# ---------------------------------------------------------------------------------------------
_CN_CODE_RE = re.compile(r"^(\d{6})\.(SH|SZ|BJ)$")
_HK_CODE_RE = re.compile(r"^(\d{1,5})\.HK$")
_US_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,6}$")
_VALID_EDGE_RELATIONS = frozenset(_RELATION_LABEL_MAP)
_VALID_EDGE_CONFIDENCE = ("official", "media_reported", "inferred")
STRUCT_L1_MODEL_PREFIX = "struct-"


def normalize_identifier(raw: Any) -> str:
    """Normalize a security identifier: A-share `300308.SZ`, HK `0700.HK` (≥4 digits), US `NVDA`."""
    code = str(raw or "").strip().upper()
    if not code:
        return ""
    m = _HK_CODE_RE.match(code)
    if m:
        return f"{int(m.group(1)):04d}.HK"
    return code


def classify_identifier(code: str) -> str:
    """Return `cn` / `hk` / `us` / `` for a normalized identifier."""
    if _CN_CODE_RE.match(code):
        return "cn"
    if _HK_CODE_RE.match(code):
        return "hk"
    if _US_TICKER_RE.match(code):
        return "us"
    return ""


def node_identifiers(node_cfg: dict[str, Any]) -> dict[str, Any]:
    """Resolve v2 identifier fields of one tracker node (merging `companies` with explicit lists)."""
    buckets: dict[str, list[str]] = {"cn": [], "hk": [], "us": []}
    companies: list[dict[str, str]] = []
    for item in node_cfg.get("companies", []) or []:
        if not isinstance(item, dict):
            continue
        code = normalize_identifier(item.get("code", ""))
        market = classify_identifier(code) if code else ""
        name = str(item.get("name", "")).strip()
        if not name and not code:
            continue
        companies.append(
            {"name": name or code, "code": code, "market": market, "note": str(item.get("note", "")).strip()}
        )
        if market and code not in buckets[market]:
            buckets[market].append(code)
    for key, market in (("cn_codes", "cn"), ("hk_codes", "hk"), ("us_tickers", "us")):
        for raw in node_cfg.get(key, []) or []:
            code = normalize_identifier(raw)
            if code and code not in buckets[market]:
                buckets[market].append(code)
    known = {c["code"] for c in companies if c["code"]}
    for market in ("cn", "hk", "us"):
        for code in buckets[market]:
            if code not in known:
                companies.append({"name": code, "code": code, "market": market, "note": ""})
                known.add(code)
    futures = []
    for raw in node_cfg.get("futures_products", []) or []:
        p = str(raw or "").strip().upper()
        if p and p not in futures:
            futures.append(p)
    return {
        "companies": companies,
        "cn_codes": buckets["cn"],
        "hk_codes": buckets["hk"],
        "us_tickers": buckets["us"],
        "futures_products": futures,
    }


def parse_fact_ref(url: str) -> tuple[str, str]:
    """Extract (`fact_kind`, `fact_key`) from a structured-fact canonical URL (`...er_fact=<kind>:<key>`)."""
    if not url or "er_fact=" not in url:
        return "", ""
    try:
        for k, v in parse_qsl(urlsplit(url).query):
            if k == "er_fact" and ":" in v:
                kind, key = v.split(":", 1)
                return kind.strip(), key.strip()
    except ValueError:
        return "", ""
    return "", ""


def futures_product_from_fact(fact_kind: str, fact_key: str) -> str:
    """`futures_move` + `SHFE:CU:2026-12-10` → `CU` (any `futures*` kind with `<EX>:<PRODUCT>:...` keys)."""
    if not fact_kind.startswith("futures") or not fact_key:
        return ""
    parts = fact_key.split(":")
    if len(parts) >= 2 and re.fullmatch(r"[A-Za-z]{1,4}", parts[1].strip()):
        return parts[1].strip().upper()
    return ""


def normalize_edge_cfg(e: dict[str, Any]) -> dict[str, Any]:
    """Split v1 transmission enum `relation` from v2 commercial `biz_relation` (+ evidence/confidence)."""
    raw_rel = str(e.get("relation", "cost_push") or "cost_push").strip()
    biz = str(e.get("biz_relation", "") or "").strip()
    if raw_rel not in _VALID_EDGE_RELATIONS:
        if not biz:
            biz = raw_rel
        raw_rel = "cost_push"
    conf = str(e.get("confidence", "") or "").strip()
    if conf and conf not in _VALID_EDGE_CONFIDENCE:
        conf = "inferred"
    return {
        "relation": raw_rel,
        "biz_relation": biz,
        "evidence": str(e.get("evidence", "") or "").strip()[:120],
        "evidence_url": str(e.get("evidence_url", "") or "").strip(),
        "confidence": conf,
    }


def compile_node_matcher(node_cfg: dict[str, Any]) -> NodeMatcher:
    ids = node_identifiers(node_cfg)
    codes = frozenset([*ids["cn_codes"], *ids["hk_codes"], *ids["us_tickers"]])
    return NodeMatcher(
        node_id=str(node_cfg["id"]),
        direct_patterns=_compile_pattern_list(list(node_cfg.get("keywords", []))),
        context_patterns=_compile_pattern_list(list(node_cfg.get("context_keywords", []))),
        required_context_patterns=_compile_pattern_list(list(node_cfg.get("context_required", []))),
        exclude_patterns=_compile_pattern_list(list(node_cfg.get("exclude_keywords", []))),
        codes=codes,
        etf_code=normalize_identifier(node_cfg.get("etf_symbol", "")),
        futures_products=frozenset(ids["futures_products"]),
    )


def discover_tracker_rule_files(rules_dir: Path | None = None) -> list[Path]:
    base = rules_dir or (project_root() / "rules")
    if not base.is_dir():
        return []
    files = sorted(base.glob("tracker_*.toml"))
    priority = {
        "tracker_crude_oil.toml": 0,
        "tracker_ai_tech.toml": 1,
        "tracker_cn_ai.toml": 2,
        "tracker_nvidia_ai.toml": 3,
        "tracker_metals_gold.toml": 4,
        "tracker_new_energy_ev.toml": 5,
    }
    return sorted(files, key=lambda p: (priority.get(p.name, 99), p.name))


def load_tracker_rules(path: Path | None = None) -> dict[str, Any]:
    target = path or (project_root() / "rules" / "tracker_crude_oil.toml")
    return load_toml(target)


def load_macro_map_rules(path: Path | None = None) -> dict[str, Any]:
    target = path or (project_root() / "rules" / "macro_map.toml")
    return load_toml(target)


def discover_macro_topic_rule_files(rules_dir: Path | None = None) -> list[Path]:
    base = rules_dir or (project_root() / "rules")
    if not base.is_dir():
        return []
    files = sorted(base.glob("macro_topic_*.toml"))
    priority = {
        "macro_topic_us_liquidity.toml": 0,
        "macro_topic_cn_policy.toml": 1,
        "macro_topic_geopolitics.toml": 2,
    }
    return sorted(files, key=lambda p: (priority.get(p.name, 99), p.name))


def load_macro_topic_rules(path: Path) -> dict[str, Any]:
    return load_toml(path)


def _text_shingles(text: str) -> set[str]:
    cleaned = _SHINGLE_CLEAN_RE.sub("", text.lower())
    if not cleaned:
        return set()
    if len(cleaned) <= 3:
        return {cleaned}
    return {cleaned[i : i + 3] for i in range(len(cleaned) - 2)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / float(len(a | b))


def _extract_metrics(text: str, fact: L1Fact) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in fact.key_numbers:
        val = str(raw).strip()
        if val and val.lower() not in seen and len(val) <= 22:
            seen.add(val.lower())
            out.append(val)
    for m in _METRIC_RE.findall(text):
        val = re.sub(r"\s+", "", str(m).strip())
        val = re.sub(r"^(?:指数为|指数报)", "", val)
        if val and val.lower() not in seen and len(val) <= 20:
            seen.add(val.lower())
            out.append(val)
        if len(out) >= 3:
            break
    return out[:3]


def _extract_price_hints(text: str, patterns: list[re.Pattern[str]]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for pat in patterns:
        for m in pat.findall(text):
            val = re.sub(r"\s+", " ", str(m).strip())
            if val and val.lower() not in seen and len(val) <= 34:
                seen.add(val.lower())
                out.append(val)
            if len(out) >= 2:
                return out
    return out


def _compile_signal_rules(cfg: dict[str, Any]) -> dict[str, list[re.Pattern[str]]]:
    raw_rules = cfg.get("signal_rules", {})
    compiled: dict[str, list[re.Pattern[str]]] = {}
    for sig_key, words in raw_rules.items():
        if isinstance(words, list):
            compiled[str(sig_key)] = _compile_pattern_list([str(w) for w in words])
    return compiled


def _compile_company_noise_patterns(cfg: dict[str, Any]) -> list[re.Pattern[str]]:
    section = cfg.get("company_noise", {})
    patterns = section.get("patterns", []) if isinstance(section, dict) else []
    out: list[re.Pattern[str]] = []
    for raw in patterns:
        try:
            out.append(re.compile(str(raw), re.IGNORECASE))
        except re.error:
            continue
    return out


def _is_company_routine(
    ev: L0Event,
    fact: L1Fact,
    signal_tags: list[str],
    noise_patterns: list[re.Pattern[str]],
    text: str,
) -> bool:
    """Identify routine single-company announcements (board/wealth-mgmt/buyback/etc.)."""
    if any(p.search(text) for p in noise_patterns):
        return True
    if fact.impact_scope == "company":
        has_ops = any(t in _OPS_TAGS for t in signal_tags)
        if not has_ops and fact.event_type not in {"industry_supply", "policy_macro"}:
            return True
    if ev.source.startswith("cninfo:") and fact.impact_scope == "company":
        if fact.event_type == "other" and not any(t in _OPS_TAGS for t in signal_tags):
            return True
    return False


def _extract_signal_tags(
    text: str,
    fact: L1Fact,
    compiled_signals: dict[str, list[re.Pattern[str]]],
) -> list[str]:
    tags: list[str] = []
    for sig_key, patterns in compiled_signals.items():
        if any(p.search(text) for p in patterns):
            tags.append(sig_key)
    if fact.event_type == "risk_negative" and "risk" not in tags:
        tags.append("risk")
    if fact.event_type == "policy_macro" and "policy_geo" not in tags:
        tags.append("policy_geo")
    return tags


def _provenance_fields(ev: L0Event) -> dict[str, Any]:
    return {
        "source_tier": classify_source_tier(ev.source),
        "source_tier_label": source_tier_label(ev.source),
        "origin_publisher": extract_origin_publisher(ev.source, ev.title),
        "publish_lag_min": compute_publish_lag_minutes(ev.published_at, ev.captured_at),
    }


def _compute_event_impact_weight(
    fact: L1Fact,
    signal_tags: list[str] | None = None,
    source_count: int = 1,
    text_hint: str = "",
) -> float:
    """Deterministic objective event impact weight aligned 1:1 with `rules/sentiment_v1.toml`."""
    rules = _sentiment_rules()
    et_w = rules.get("event_type_strength", {})
    conf_m_cfg = rules.get("confirmation_multiplier", {})
    link_m_cfg = rules.get("link_level_multiplier", {})
    scope_m_cfg = rules.get("impact_scope_multiplier", {})
    unexp_cfg = rules.get("unexpected_multiplier", {})
    dedup_cfg = rules.get("dedup", {})

    base = float(et_w.get(fact.event_type, 10.0))
    scope_m = float(scope_m_cfg.get(fact.impact_scope, 1.0))
    conf_m = float(conf_m_cfg.get(fact.confirmation_level, 1.0))
    link_m = float(link_m_cfg.get(fact.a_share_link_level, 1.0))
    if fact.impact_scope == "macro":
        if fact.confirmation_level == "official":
            link_m = max(link_m, 1.0)
        elif fact.confirmation_level == "media_reported":
            link_m = max(link_m, 0.85)
    unexp_m = float(
        unexp_cfg.get("unexpected_true", 1.35) if fact.is_unexpected else unexp_cfg.get("unexpected_false", 0.85)
    )
    num_bonus = float(unexp_cfg.get("has_key_numbers_bonus", 1.10)) if fact.key_numbers else 1.0
    ops_bonus = 1.12 if signal_tags and any(t in _OPS_TAGS for t in signal_tags) else 1.0
    corrob_step = float(dedup_cfg.get("corroboration_step", 0.08))
    corrob_max = float(dedup_cfg.get("corroboration_max_extra", 0.24))
    corrob = 1.0 + min(corrob_max, corrob_step * max(0, source_count - 1))
    local_mul = 0.28 if text_hint and is_non_financial_local_incident(text_hint) else 1.0
    return round(base * scope_m * conf_m * link_m * unexp_m * num_bonus * ops_bonus * corrob * local_mul, 1)


def _session_bucket(cap_dt: datetime) -> tuple[str, str, str, str]:
    d_str = cap_dt.strftime("%Y-%m-%d")
    md_str = cap_dt.strftime("%m-%d")
    hh = cap_dt.hour
    if hh < 8:
        return (
            f"{d_str}#01_overnight",
            f"{d_str} 00:00–08:00 凌晨外盘",
            f"{md_str} 凌晨",
            f"{d_str}T07:59:59+08:00",
        )
    if hh < 12:
        return (
            f"{d_str}#02_morning",
            f"{d_str} 08:00–12:00 盘前早盘",
            f"{md_str} 早盘",
            f"{d_str}T11:59:59+08:00",
        )
    if hh < 15:
        return (
            f"{d_str}#03_afternoon",
            f"{d_str} 12:00–15:00 午后盘面",
            f"{md_str} 午后",
            f"{d_str}T14:59:59+08:00",
        )
    return (
        f"{d_str}#04_postclose",
        f"{d_str} 15:00–24:00 盘后晚间",
        f"{md_str} 盘后",
        f"{d_str}T23:59:59+08:00",
    )


def _dedup_matched_events(
    candidates: list[dict[str, Any]],
    jaccard_threshold: float = 0.42,
    window_hours: float = 36.0,
) -> tuple[list[dict[str, Any]], int]:
    """Cross-source deduplication preferring tier1/tier2 sources and preserving earliest published_at & captured_at."""
    ordered = sorted(
        candidates,
        key=lambda c: (
            source_tier_rank(str(c.get("source", ""))),
            _CONF_ORDER.get(c["confirmation_level"], 9),
            -float(c.get("impact_weight", 0.0)),
            0 if c["metrics"] else 1,
            -len(c["summary"]),
            c["captured_at"],
        ),
    )

    clusters: list[dict[str, Any]] = []
    buckets: dict[tuple[str, str], list[int]] = defaultdict(list)
    fact_clusters: dict[str, int] = {}
    window_sec = window_hours * 3600.0
    merged_count = 0

    for item in ordered:
        shingles = _text_shingles(item["summary"])
        n_shingles = len(shingles)
        item_dt = parse_iso_utc8(item["captured_at"])
        item_ts = item_dt.timestamp()
        item_pub_dt = parse_iso_utc8(item.get("published_at") or item["captured_at"])
        item_nodes = set(item["matched_nodes"])
        item_nums = {m.lower() for m in item["metrics"]}
        pol = item["polarity"]

        matched: dict[str, Any] | None = None
        seen_cl: set[int] = set()
        item_fact_ref = str(item.get("fact_ref") or "")
        if item_fact_ref:
            # Structured facts carry a canonical fact reference: merge ONLY exact same-fact duplicates
            # (templated titles of different stocks/products must never be text-merged).
            if item_fact_ref in fact_clusters:
                matched = clusters[fact_clusters[item_fact_ref]]
            item_nodes_iter: set[str] = set()
        else:
            item_nodes_iter = item_nodes
        for nid in item_nodes_iter:
            for cl_idx in buckets.get((pol, nid), ()):
                if cl_idx in seen_cl:
                    continue
                seen_cl.add(cl_idx)
                cl = clusters[cl_idx]
                if cl.get("fact_ref"):
                    continue
                if abs(item_ts - cl["_cap_ts"]) > window_sec:
                    continue
                cl_sh = cl["_shingles"]
                n_cl = len(cl_sh)
                if n_shingles == 0 or n_cl == 0:
                    continue
                min_n, max_n = (n_shingles, n_cl) if n_shingles <= n_cl else (n_cl, n_shingles)
                has_num_hit = bool(item_nums and cl["_num_set"] and (item_nums & cl["_num_set"]))
                req_thr = 0.22 if has_num_hit else jaccard_threshold
                if (min_n / max_n) < req_thr:
                    continue
                inter = len(shingles & cl_sh)
                if inter == 0:
                    continue
                sim = inter / float(n_shingles + n_cl - inter)
                if sim >= req_thr:
                    matched = cl
                    break
            if matched is not None:
                break

        if matched is not None:
            matched_idx = matched["_idx"]
            matched["_sources"].add(item["source"])
            new_nodes = item_nodes - matched["_node_set"]
            if new_nodes:
                matched["_node_set"].update(new_nodes)
                for nid in new_nodes:
                    buckets[(pol, nid)].append(matched_idx)
            matched["is_company_routine"] = matched["is_company_routine"] and item["is_company_routine"]
            matched["impact_weight"] = max(float(matched["impact_weight"]), float(item["impact_weight"]))
            for via in item.get("match_via", []):
                if via not in matched.setdefault("match_via", []):
                    matched["match_via"].append(via)
            for tag in item["signal_tags"]:
                if tag not in matched["signal_tags"]:
                    matched["signal_tags"].append(tag)
            for met in item["metrics"]:
                if met.lower() not in matched["_num_set"] and len(matched["metrics"]) < 3:
                    matched["metrics"].append(met)
                    matched["_num_set"].add(met.lower())
            for ph in item.get("price_hints", []):
                if ph not in matched["price_hints"] and len(matched["price_hints"]) < 2:
                    matched["price_hints"].append(ph)
            for nid, ph_list in (item.get("price_hints_by_node") or {}).items():
                dst = matched["price_hints_by_node"].setdefault(nid, [])
                for ph in ph_list:
                    if ph not in dst and len(dst) < 2:
                        dst.append(ph)
            if item_pub_dt < matched["_pub_dt"]:
                matched["_pub_dt"] = item_pub_dt
                matched["published_at"] = item.get("published_at") or item["captured_at"]
            if item_dt < matched["_cap_dt"]:
                matched["_cap_dt"] = item_dt
                matched["_cap_ts"] = item_ts
                matched["captured_at"] = item["captured_at"]
                matched["date"] = item["date"]
                matched["bucket_id"] = item["bucket_id"]
                matched["bucket_label"] = item["bucket_label"]
                matched["bucket_short"] = item["bucket_short"]
                matched["bucket_end"] = item["bucket_end"]
            merged_count += 1
        else:
            cl_idx = len(clusters)
            cl = dict(item)
            cl["price_hints"] = list(item.get("price_hints", []))
            cl["price_hints_by_node"] = {
                k: list(v) for k, v in (item.get("price_hints_by_node") or {}).items()
            }
            cl["_idx"] = cl_idx
            cl["_shingles"] = shingles
            cl["_cap_dt"] = item_dt
            cl["_cap_ts"] = item_ts
            cl["_pub_dt"] = item_pub_dt
            cl["_node_set"] = set(item_nodes)
            cl["_num_set"] = set(item_nums)
            cl["_sources"] = {item["source"]}
            cl["match_via"] = list(item.get("match_via", []))
            clusters.append(cl)
            if item_fact_ref:
                fact_clusters[item_fact_ref] = cl_idx
            for nid in item_nodes:
                buckets[(pol, nid)].append(cl_idx)

    result: list[dict[str, Any]] = []
    for cl in clusters:
        cl["matched_nodes"] = sorted(cl["_node_set"])
        cl["source_count"] = len(cl["_sources"])
        cl["sources"] = sorted(cl["_sources"])
        cl["publish_lag_min"] = compute_publish_lag_minutes(
            str(cl.get("published_at") or cl["captured_at"]),
            str(cl["captured_at"]),
        )
        corrob = min(1.25, 1.0 + 0.08 * max(0, cl["source_count"] - 1))
        cl["impact_weight"] = round(float(cl["impact_weight"]) * corrob, 1)
        for k in ("_idx", "_shingles", "_cap_dt", "_cap_ts", "_pub_dt", "_node_set", "_num_set", "_sources"):
            cl.pop(k, None)
        result.append(cl)

    result.sort(key=lambda x: x["captured_at"])
    return result, merged_count


def _build_frames(
    deduped: list[dict[str, Any]],
    selected_dates: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    daily_counts: dict[str, int] = {d: 0 for d in selected_dates}
    daily_core_counts: dict[str, int] = {d: 0 for d in selected_dates}
    for item in deduped:
        d = item["date"]
        daily_counts[d] = daily_counts.get(d, 0) + 1
        if not item["is_company_routine"]:
            daily_core_counts[d] = daily_core_counts.get(d, 0) + 1

    daily_frames = [
        {
            "id": d,
            "label": f"{d}（全天 UTC+8）",
            "short_label": d[5:],
            "date": d,
            "end_at": f"{d}T23:59:59+08:00",
            "count": daily_counts.get(d, 0),
            "core_count": daily_core_counts.get(d, 0),
        }
        for d in sorted(daily_counts.keys())
    ]

    buckets_map: dict[str, dict[str, Any]] = {}
    for item in deduped:
        bid = item["bucket_id"]
        if bid not in buckets_map:
            buckets_map[bid] = {
                "id": bid,
                "label": item["bucket_label"],
                "short_label": item["bucket_short"],
                "date": item["date"],
                "end_at": item["bucket_end"],
                "count": 0,
                "core_count": 0,
            }
        buckets_map[bid]["count"] += 1
        if not item["is_company_routine"]:
            buckets_map[bid]["core_count"] += 1

    session_frames = [buckets_map[k] for k in sorted(buckets_map.keys())][-48:]

    for item in deduped:
        item.pop("bucket_label", None)
        item.pop("bucket_short", None)
        item.pop("bucket_end", None)

    return daily_frames, session_frames


def _serialize_l2(rec: L2ImpulseRecord) -> dict[str, Any]:
    return {
        "target_symbol": rec.target_symbol,
        "sector": rec.sector,
        "t1_date": rec.t1_date,
        "horizon_days": rec.horizon_days,
        "next_open_gap_pct": rec.next_open_gap_pct,
        "open_to_close_t1_pct": rec.open_to_close_t1_pct,
        "max_impulse_3d_pct": rec.max_impulse_3d_pct,
        "close_t3_pct": rec.close_t3_pct,
        "max_impulse_5d_pct": rec.max_impulse_5d_pct,
        "close_t5_pct": rec.close_t5_pct,
    }


def _match_text_for_event(ev: L0Event, fact: L1Fact) -> str:
    summary = (fact.fact_summary or ev.title).strip()
    parts = [ev.title, summary, " ".join(fact.entities)]
    if summary == ev.title and len(ev.title) < 40 and ev.snippet:
        parts.append(ev.snippet[:160])
    return " ".join(p for p in parts if p)


def _resolve_live_quote(
    quotes_map: dict[str, dict[str, Any]],
    quote_key: str = "",
    etf_symbol: str = "",
) -> dict[str, Any] | None:
    if quote_key and quote_key in quotes_map:
        return quotes_map[quote_key]
    if etf_symbol:
        etf_key = f"ETF_{etf_symbol.strip().upper()}"
        if etf_key in quotes_map:
            return quotes_map[etf_key]
    return None


def _build_sparkline(
    price_history: dict[str, list[dict[str, Any]]] | None,
    quote_key: str = "",
    etf_symbol: str = "",
    max_points: int = 60,
) -> list[dict[str, Any]]:
    if not price_history:
        return []
    bars: list[dict[str, Any]] = []
    if quote_key and quote_key in price_history:
        bars = price_history[quote_key]
    elif etf_symbol:
        ek = f"ETF_{etf_symbol.strip().upper()}"
        if ek in price_history:
            bars = price_history[ek]
    if not bars:
        return []
    trimmed = bars[-max_points:]
    return [{"d": str(b.get("d", "")), "c": b.get("c")} for b in trimmed if b.get("c") is not None]


def collect_macro_map_dataset(
    store: JsonlArchiveStore,
    macro_cfg: dict[str, Any] | None = None,
    max_days: int = 30,
    max_publish_lag_hours: float = 48.0,
    quotes: dict[str, dict[str, Any]] | None = None,
    price_history: dict[str, list[dict[str, Any]]] | None = None,
    view_kind: str = "macro",
) -> dict[str, Any]:
    """Build investment-grade global macro hub or macro topic node constellation dataset (read-only PIT)."""
    cfg = macro_cfg or load_macro_map_rules()
    meta = cfg.get("meta", {})
    nodes_cfg = list(cfg.get("nodes", []))
    edges_cfg = list(cfg.get("edges", []))
    quotes_map = quotes if quotes is not None else load_macro_quotes_snapshot(store)
    hist_map = price_history if price_history is not None else load_price_history_snapshot(store)

    matchers = [compile_node_matcher(n) for n in nodes_cfg]
    price_hint_res: dict[str, list[re.Pattern[str]]] = {}
    for n in nodes_cfg:
        pats: list[re.Pattern[str]] = []
        for raw_p in n.get("price_hint_patterns", []):
            try:
                pats.append(re.compile(str(raw_p), re.IGNORECASE))
            except re.error:
                continue
        price_hint_res[str(n["id"])] = pats

    company_noise_patterns = _compile_company_noise_patterns(cfg)
    all_dates = sorted(store.list_dates("l0"))

    zones_cfg = [z for z in cfg.get("zones", []) if isinstance(z, dict)]
    base_nodes = []
    node_by_id: dict[str, dict[str, Any]] = {}
    for n in nodes_cfg:
        q_key = str(n.get("quote_key", ""))
        etf_sym = str(n.get("etf_symbol", ""))
        etf_nm, etf_proxy = resolve_etf_info(etf_sym)
        live_q = _resolve_live_quote(quotes_map, quote_key=q_key, etf_symbol=etf_sym)
        spark = _build_sparkline(hist_map, quote_key=q_key, etf_symbol=etf_sym, max_points=60)
        lenses = [str(x) for x in n.get("lenses", []) if str(x).strip()]
        node_routes = list(dict.fromkeys(["all", *lenses]))
        node_obj = {
            "id": str(n["id"]),
            "name": str(n["name"]),
            "short_name": str(n.get("short_name", n["name"])),
            "tier": str(n.get("tier", "sector")),
            "zone": str(n.get("zone", "")),
            "lenses": lenses,
            "cluster": str(n.get("cluster", meta.get("short_name", "宏观"))),
            "x": float(n.get("x", 680)),
            "y": float(n.get("y", 340)),
            "routes": node_routes,
            "sw_sector": str(n.get("cluster", "宏观")),
            "etf_symbol": etf_sym,
            "etf_name": etf_nm,
            "etf_is_proxy": etf_proxy,
            "quote_label": str(n.get("quote_label", "")),
            "live_quote": live_q,
            "sparkline": spark,
            "l0_quote_hint": "",
            "topic_id": str(n.get("topic_id", "")),
            "chain_ids": [str(x) for x in n.get("chain_ids", []) if str(x).strip()],
            "linked_chains": [],
            "role": str(n.get("role", "")),
            "spot_ref": str(n.get("quote_label", "")),
            "inventory_cycle": "",
            "lead_time_note": "",
        }
        base_nodes.append(node_obj)
        node_by_id[node_obj["id"]] = node_obj

    base_edges = [
        {
            "source": str(e["source"]),
            "target": str(e["target"]),
            "coupling": float(e.get("coupling", 0.7)),
            "effect": str(e.get("effect", "positive")),
            "relation_type": str(e.get("relation_type", "宏观联动")),
            "relation_label": str(e.get("relation_label", "宏观传导")),
            "mechanism_zh": str(e.get("mechanism_zh", "")),
        }
        for e in edges_cfg
    ]

    raw_routes = cfg.get("routes", [])
    if isinstance(raw_routes, list) and raw_routes:
        macro_routes = [
            {
                "id": str(r.get("id", "all")),
                "name": str(r.get("name", r.get("id", "全部"))),
                "short_name": str(r.get("short_name", r.get("name", "全部"))),
                "desc": str(r.get("desc", "")),
            }
            for r in raw_routes
            if isinstance(r, dict)
        ]
    else:
        macro_routes = [
            {"id": "all", "name": "🌐 全部全景", "short_name": "全部全景", "desc": str(meta.get("description", ""))},
        ]

    base_schema: dict[str, Any] = {
        "id": str(meta.get("id", "macro_global")),
        "kind": view_kind,
        "icon": str(meta.get("icon", "🌐")),
        "market": str(meta.get("market", "GLOBAL")),
        "name": str(meta.get("name", "世界宏观全景星图")),
        "short_name": str(meta.get("short_name", "世界宏观总览")),
        "version": str(meta.get("version", "macro-map-v3")),
        "subtitle": str(meta.get("description", "")),
        "reference_market": str(meta.get("reference_market", "全球宏观 · 利率汇率 · 大宗商品 · 权益资产")),
        "default_hide_quiet": False,
        "zones": zones_cfg,
        "routes": macro_routes,
        "process_routes": [],
        "nodes": base_nodes,
        "edges": base_edges,
    }

    if not all_dates:
        return {
            **base_schema,
            "stats": {
                "latest_date": "",
                "date_count": 0,
                "scanned_events": 0,
                "events_count": 0,
                "macro_industry_count": 0,
                "company_routine_count": 0,
                "dedup_merged": 0,
            },
            "daily_frames": [],
            "session_frames": [],
            "events": [],
        }

    selected_dates = all_dates[-max_days:]
    date_from, date_to = selected_dates[0], selected_dates[-1]
    l0_list = list(store.iter_l0(date_from=date_from, date_to=date_to))
    l1_by_id = {f.event_id: f for f in store.iter_l1(date_from=date_from, date_to=date_to)}

    candidates: list[dict[str, Any]] = []
    latest_l0_hint: dict[str, tuple[str, str]] = {}
    scanned = 0
    for ev in l0_list:
        fact = l1_by_id.get(ev.event_id)
        if fact is None:
            continue
        if max_publish_lag_hours > 0 and publish_lag_hours(ev) > max_publish_lag_hours:
            continue

        # Even pure-price L0 flashes marked is_noise=True can provide verified PIT spot price hints
        if fact.is_noise:
            raw_txt = f"{ev.title} {ev.snippet[:160]}"
            for m in matchers:
                pats = price_hint_res.get(m.node_id, [])
                if pats and m.matches(raw_txt):
                    found_h = _extract_price_hints(raw_txt, pats)
                    if found_h:
                        prev = latest_l0_hint.get(m.node_id)
                        if prev is None or ev.captured_at >= prev[0]:
                            latest_l0_hint[m.node_id] = (ev.captured_at, found_h[0])
            continue

        scanned += 1
        match_text = _match_text_for_event(ev, fact)
        matched_nodes = [m.node_id for m in matchers if m.matches(match_text)]
        if not matched_nodes:
            continue

        summary = (fact.fact_summary or ev.title).strip()
        metrics = _extract_metrics(f"{summary} {ev.title}", fact)
        hints_by_node: dict[str, list[str]] = {}
        hints: list[str] = []
        for nid in matched_nodes:
            node_hints = _extract_price_hints(f"{summary} {ev.title}", price_hint_res.get(nid, []))
            if node_hints:
                hints_by_node[nid] = node_hints
                for h in node_hints:
                    if h not in hints and len(hints) < 2:
                        hints.append(h)

        is_routine = _is_company_routine(ev, fact, [], company_noise_patterns, f"{ev.title} {summary}")
        cap_dt = parse_iso_utc8(ev.captured_at)
        bid, blabel, bshort, bend = _session_bucket(cap_dt)
        candidates.append(
            {
                "event_id": ev.event_id,
                "date": cap_dt.strftime("%Y-%m-%d"),
                "bucket_id": bid,
                "bucket_label": blabel,
                "bucket_short": bshort,
                "bucket_end": bend,
                "captured_at": ev.captured_at,
                "published_at": ev.published_at,
                "source": ev.source,
                **_provenance_fields(ev),
                "url": ev.url,
                "title": ev.title,
                "summary": summary,
                "polarity": fact.fact_polarity,
                "confirmation_level": fact.confirmation_level,
                "event_type": fact.event_type,
                "is_unexpected": fact.is_unexpected,
                "impact_scope": fact.impact_scope,
                "is_company_routine": is_routine,
                "matched_nodes": matched_nodes,
                "signal_tags": [],
                "metrics": metrics,
                "price_hints": hints,
                "price_hints_by_node": hints_by_node,
                "impact_weight": _compute_event_impact_weight(fact, text_hint=f"{ev.title} {summary}"),
                "l2": [],
            }
        )

    for nid, (_ts, hint_val) in latest_l0_hint.items():
        if nid in node_by_id:
            node_by_id[nid]["l0_quote_hint"] = hint_val

    deduped, dedup_merged = _dedup_matched_events(candidates)
    daily_frames, session_frames = _build_frames(deduped, selected_dates)
    macro_cnt = sum(1 for e in deduped if not e["is_company_routine"])

    return {
        **base_schema,
        "stats": {
            "latest_date": date_to,
            "date_count": len(daily_frames),
            "scanned_events": scanned,
            "events_count": len(deduped),
            "macro_industry_count": macro_cnt,
            "company_routine_count": len(deduped) - macro_cnt,
            "dedup_merged": dedup_merged,
        },
        "daily_frames": daily_frames,
        "session_frames": session_frames,
        "events": deduped,
    }


def _resolve_sw_sectors_for_event(ev: L0Event, fact: L1Fact, smap: SectorMap) -> list[str]:
    """Delegate directly to Sentiment v2 sector resolver so 行业版图 and 情绪看板 stay 100% synced."""
    return _resolve_sentiment_sectors(ev, fact, smap)


def collect_sw_industry_dataset(
    store: JsonlArchiveStore,
    sector_map: SectorMap | None = None,
    max_days: int = 30,
    max_publish_lag_hours: float = 48.0,
    quotes: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build 31-industry constellation synced 1:1 with Sentiment v2 (`docs/index.html`)."""
    smap = sector_map or SectorMap.load()
    quotes_map = quotes if quotes is not None else load_macro_quotes_snapshot(store)
    all_dates = sorted(store.list_dates("l0"))

    # Disjoint clockwise placement of all 31 industries across alternating outer/inner rings around (680, 340)
    ordered_sectors: list[tuple[str, str]] = []
    seen_secs: set[str] = set()
    for cluster_name, sec_list in _SW_CLUSTER_GROUPS:
        for sec_name in sec_list:
            if sec_name in smap.by_name and sec_name not in seen_secs:
                seen_secs.add(sec_name)
                ordered_sectors.append((cluster_name, sec_name))
    for sec_name in smap.by_name:
        if sec_name not in seen_secs:
            seen_secs.add(sec_name)
            ordered_sectors.append(("其他行业", sec_name))

    nodes: list[dict[str, Any]] = [
        {
            "id": "sw_macro",
            "name": "宏观与全市场",
            "short_name": "宏观与全市场",
            "tier": "core",
            "cluster": "宏观中枢",
            "x": 680.0,
            "y": 340.0,
            "routes": ["all"],
            "sw_sector": "宏观与全市场",
            "etf_symbol": "510300.SH",
            "etf_name": "沪深300ETF",
            "etf_is_proxy": False,
            "quote_label": "沪深300 / 全市场",
            "live_quote": _resolve_live_quote(quotes_map, quote_key="CSI300", etf_symbol="510300.SH"),
            "l0_quote_hint": "",
            "linked_chains": [],
            "sentiment_sync": None,
            "role": "全市场宏观政策、利率汇率、地缘与流动性总枢纽，与情绪看板同步计算并向 31 个一级行业辐射定价影响。",
            "spot_ref": "全市场宏观基准",
            "inventory_cycle": "",
            "lead_time_note": "",
        }
    ]
    edges: list[dict[str, Any]] = []
    sec_to_id: dict[str, str] = {"宏观与全市场": "sw_macro"}
    node_by_sec: dict[str, dict[str, Any]] = {"宏观与全市场": nodes[0]}

    total_secs = max(1, len(ordered_sectors))
    for idx_0, (cluster_name, sec_name) in enumerate(ordered_sectors):
        sec_def = smap.by_name[sec_name]
        nid = f"sw_{idx_0 + 1:02d}"
        sec_to_id[sec_name] = nid
        # Evenly spread across 360° starting from top-left (-115°) with alternating outer/inner rings
        deg = -115.0 + (360.0 * idx_0 / float(total_secs))
        rad = math.radians(deg)
        outer = (idx_0 % 2 == 0)
        rx = 548.0 if outer else 356.0
        ry = 268.0 if outer else 182.0
        x = max(108.0, min(1252.0, 680.0 + rx * math.cos(rad)))
        y = max(86.0, min(598.0, 340.0 + ry * math.sin(rad)))
        node_obj: dict[str, Any] = {
            "id": nid,
            "name": sec_name,
            "short_name": sec_name,
            "tier": "sector",
            "cluster": cluster_name,
            "x": round(x, 1),
            "y": round(y, 1),
            "routes": ["all"],
            "sw_sector": sec_name,
            "etf_symbol": sec_def.etf_symbol,
            "etf_name": sec_def.etf_name,
            "etf_is_proxy": sec_def.etf_is_proxy,
            "quote_label": sec_def.etf_display if sec_def.etf_symbol else "",
            "live_quote": _resolve_live_quote(quotes_map, etf_symbol=sec_def.etf_symbol),
            "l0_quote_hint": "",
            "linked_chains": [],
            "sentiment_sync": None,
            "role": f"{cluster_name}板块 · 对应场内 {sec_def.etf_display}，与情绪看板共享同一套规则（rules/sentiment_v1.toml）实时同步方向与强度。",
            "spot_ref": sec_def.etf_display if sec_def.etf_symbol else sec_name,
            "inventory_cycle": "",
            "lead_time_note": "",
        }
        nodes.append(node_obj)
        node_by_sec[sec_name] = node_obj
        edges.append(
            {
                "source": "sw_macro",
                "target": nid,
                "coupling": 0.65,
                "relation_type": "宏观映射",
                "relation_label": f"{cluster_name}板块映射",
            }
        )

    base_schema: dict[str, Any] = {
        "id": "sw_industries",
        "kind": "industry",
        "icon": "🏭",
        "name": "全市场 31 行业情绪同步星图",
        "short_name": "行业版图",
        "version": "sw-map-v2",
        "subtitle": "覆盖全部 31 个一级行业与宏观中枢，方向与分值直接同步情绪看板（rules/sentiment_v1.toml · 含交易日衰减与反转覆盖，默认隐藏零催化静默行业）",
        "reference_market": "全市场 31 行业（与情绪看板 1:1 同步）",
        "default_hide_quiet": True,
        "routes": [{"id": "all", "name": "全部 31 行业", "short_name": "全部", "desc": "覆盖全部 31 个一级行业，与情绪看板 1:1 同步"}],
        "process_routes": [],
        "nodes": nodes,
        "edges": edges,
    }

    if not all_dates:
        return {
            **base_schema,
            "stats": {
                "latest_date": "",
                "date_count": 0,
                "scanned_events": 0,
                "events_count": 0,
                "macro_industry_count": 0,
                "company_routine_count": 0,
                "dedup_merged": 0,
                "synced_active_sectors": 0,
            },
            "daily_frames": [],
            "session_frames": [],
            "events": [],
        }

    selected_dates = all_dates[-max_days:]
    date_from, date_to = selected_dates[0], selected_dates[-1]
    l0_list = list(store.iter_l0(date_from=date_from, date_to=date_to))
    l1_by_id = {f.event_id: f for f in store.iter_l1(date_from=date_from, date_to=date_to)}
    macro_cfg = load_macro_map_rules()
    company_noise_patterns = _compile_company_noise_patterns(macro_cfg)

    # 1:1 Sync with Sentiment v2 (rolling window on latest archive date)
    sentiment_pairs = [(ev, l1_by_id.get(ev.event_id)) for ev in l0_list]
    snap = compute_market_sentiment(
        pairs=sentiment_pairs,
        date_str=date_to,
        window="rolling",
        sector_map=smap,
    )
    synced_active = 0
    for row in snap.sectors:
        target_node = node_by_sec.get(row.sector)
        if target_node is not None:
            target_node["sentiment_sync"] = {
                "bull": round(row.bull_score, 1),
                "bear": round(row.bear_score, 1),
                "net": round(row.net_score, 1),
                "regime": row.regime,
                "pos": row.pos_count,
                "neg": row.neg_count,
                "mixed": row.mixed_count,
                "neu": row.neu_count,
                "total": row.total_count,
            }
            if row.total_count > 0:
                synced_active += 1

    candidates: list[dict[str, Any]] = []
    scanned = 0
    for ev in l0_list:
        fact = l1_by_id.get(ev.event_id)
        if fact is None or fact.is_noise:
            continue
        scanned += 1
        if max_publish_lag_hours > 0 and publish_lag_hours(ev) > max_publish_lag_hours:
            continue
        secs = _resolve_sw_sectors_for_event(ev, fact, smap)
        matched_ids = [sec_to_id[s] for s in secs if s in sec_to_id]
        if not matched_ids:
            continue

        summary = (fact.fact_summary or ev.title).strip()
        is_routine = _is_company_routine(ev, fact, [], company_noise_patterns, f"{ev.title} {summary}")
        cap_dt = parse_iso_utc8(ev.captured_at)
        bid, blabel, bshort, bend = _session_bucket(cap_dt)
        candidates.append(
            {
                "event_id": ev.event_id,
                "date": cap_dt.strftime("%Y-%m-%d"),
                "bucket_id": bid,
                "bucket_label": blabel,
                "bucket_short": bshort,
                "bucket_end": bend,
                "captured_at": ev.captured_at,
                "published_at": ev.published_at,
                "source": ev.source,
                **_provenance_fields(ev),
                "url": ev.url,
                "title": ev.title,
                "summary": summary,
                "polarity": fact.fact_polarity,
                "confirmation_level": fact.confirmation_level,
                "event_type": fact.event_type,
                "is_unexpected": fact.is_unexpected,
                "impact_scope": fact.impact_scope,
                "is_company_routine": is_routine,
                "matched_nodes": matched_ids,
                "signal_tags": [],
                "metrics": _extract_metrics(f"{summary} {ev.title}", fact),
                "price_hints": [],
                "impact_weight": _compute_event_impact_weight(fact, text_hint=f"{ev.title} {summary}"),
                "l2": [],
            }
        )

    deduped, dedup_merged = _dedup_matched_events(candidates)
    daily_frames, session_frames = _build_frames(deduped, selected_dates)
    macro_cnt = sum(1 for e in deduped if not e["is_company_routine"])

    return {
        **base_schema,
        "stats": {
            "latest_date": date_to,
            "date_count": len(daily_frames),
            "scanned_events": scanned,
            "events_count": len(deduped),
            "macro_industry_count": macro_cnt,
            "company_routine_count": len(deduped) - macro_cnt,
            "dedup_merged": dedup_merged,
            "synced_active_sectors": synced_active,
            "sentiment_market_regime": snap.market_regime,
            "sentiment_net_total": round(snap.net_total, 1),
        },
        "daily_frames": daily_frames,
        "session_frames": session_frames,
        "events": deduped,
    }


def collect_tracker_dataset(
    store: JsonlArchiveStore,
    tracker_cfg: dict[str, Any] | None = None,
    max_days: int = 30,
    max_publish_lag_hours: float = 48.0,
    quotes: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build strict Point-in-Time topic chain dataset (read-only on L0/L1/L2)."""
    cfg = tracker_cfg or load_tracker_rules()
    stages_cfg = sorted(list(cfg.get("stages", [])), key=lambda s: int(s.get("index", 0)))
    routes_cfg = list(cfg.get("routes", []))
    process_routes_cfg = list(cfg.get("process_routes", []))
    nodes_cfg = sorted(
        list(cfg.get("nodes", [])),
        key=lambda n: (int(n.get("stage", 0)), int(n.get("order", 0))),
    )
    edges_cfg = list(cfg.get("edges", []))
    quotes_map = quotes if quotes is not None else load_macro_quotes_snapshot(store)

    compiled_signals = _compile_signal_rules(cfg)
    company_noise_patterns = _compile_company_noise_patterns(cfg)
    matchers = [compile_node_matcher(n) for n in nodes_cfg]
    all_dates = sorted(store.list_dates("l0"))

    chain_quote_keys = {
        "brent_crude": "BRENT",
        "thermal_coal": "COAL",
        "us_ngl_ethane": "LPG_FUT",
        "vlcc_shipping": "SCFI",
        "cnooc": "SC_CRUDE",
        "oil_refining": "SC_CRUDE",
        "pdh_propane": "LPG_FUT",
        "spot_pp": "PP_FUT",
        "spot_pe": "PE_FUT",
        "spot_abs": "EB_FUT",
        "spot_pvc": "PVC_FUT",
        "spot_pta": "PTA_FUT",
    }
    default_icon = "💻" if "tech" in str(cfg.get("id", "")).lower() else "🛢️"

    def _edge_label(e: dict[str, Any]) -> str:
        mech = str(e.get("mechanism", "")).strip()
        if mech and len(mech) <= 14:
            return mech
        norm = normalize_edge_cfg(e)
        if norm["biz_relation"] and len(norm["biz_relation"]) <= 14:
            return norm["biz_relation"]
        return _RELATION_LABEL_MAP.get(norm["relation"], "上下游传导")

    node_short_by_id = {str(n["id"]): str(n.get("short_name", n.get("name", n["id"]))) for n in nodes_cfg}
    neighbors_by_node: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(
        lambda: {"upstream": [], "downstream": []}
    )
    for e in edges_cfg:
        src, tgt = str(e.get("source", "")), str(e.get("target", ""))
        if src not in node_short_by_id or tgt not in node_short_by_id:
            continue
        norm = normalize_edge_cfg(e)
        base_nb = {
            "relation_label": _edge_label(e),
            "relation": norm["relation"],
            "biz_relation": norm["biz_relation"],
            "confidence": norm["confidence"],
            "evidence": norm["evidence"],
            "coupling": float(e.get("coupling", 0.5)),
        }
        neighbors_by_node[tgt]["upstream"].append({"id": src, "short_name": node_short_by_id[src], **base_nb})
        neighbors_by_node[src]["downstream"].append({"id": tgt, "short_name": node_short_by_id[tgt], **base_nb})

    def _node_schema(n: dict[str, Any]) -> dict[str, Any]:
        nid = str(n["id"])
        q_key = str(n.get("quote_key", "") or chain_quote_keys.get(nid, ""))
        etf_sym = str(n.get("etf_symbol", ""))
        etf_nm, etf_proxy = resolve_etf_info(etf_sym)
        live_q = _resolve_live_quote(quotes_map, quote_key=q_key, etf_symbol=etf_sym)
        obj: dict[str, Any] = {
            "id": nid,
            "name": str(n["name"]),
            "short_name": str(n.get("short_name", n["name"])),
            "sw_sector": str(n.get("sw_sector", "")),
            "cluster": str(n.get("sw_sector", str(cfg.get("commodity_group", "专题链")))),
            "stage": int(n.get("stage", 0)),
            "tier": "core" if int(n.get("stage", 0)) == 0 else "sector",
            "order": int(n.get("order", 0)),
            "kind": str(n.get("kind", "")),
            "routes": list(n.get("routes", ["all"])),
            "symbol": str(n.get("symbol", "")),
            "etf_symbol": etf_sym,
            "etf_name": etf_nm,
            "etf_is_proxy": etf_proxy,
            "spot_ref": str(n.get("spot_ref", "")),
            "quote_label": str(n.get("symbol", "") or q_key),
            "live_quote": live_q,
            "l0_quote_hint": "",
            "unit": str(n.get("unit", "")),
            "pricing_power": float(n.get("pricing_power", 0.5)),
            "lead_time_note": str(n.get("lead_time_note", "")),
            "inventory_cycle": str(n.get("inventory_cycle", "")),
            "role": str(n.get("role", "")),
            "bottleneck": str(n.get("bottleneck", "")),
            "cost_share": str(n.get("cost_share", "")),
            "global_players": [str(x) for x in n.get("global_players", [])],
            "cn_players": [str(x) for x in n.get("cn_players", [])],
            "track_metrics": [str(x) for x in n.get("track_metrics", [])],
            "watch_points": list(n.get("watch_points", [])),
            "regime_notes": dict(n.get("regime_notes", {})),
            **node_identifiers(n),
            "neighbors": {
                "upstream": list(neighbors_by_node.get(nid, {}).get("upstream", [])),
                "downstream": list(neighbors_by_node.get(nid, {}).get("downstream", [])),
            },
        }
        if n.get("x") is not None and n.get("y") is not None:
            obj["x"] = float(n["x"])
            obj["y"] = float(n["y"])
        return obj

    raw_intro = cfg.get("intro")
    intro_schema: dict[str, Any] = {}
    if isinstance(raw_intro, dict):
        intro_schema = {
            "tagline": str(raw_intro.get("tagline", "")),
            "summary": str(raw_intro.get("summary", "")),
            "value_chain_flow": str(raw_intro.get("value_chain_flow", "")),
            "core_bottlenecks": [str(x) for x in raw_intro.get("core_bottlenecks", [])],
            "key_drivers": [
                {
                    "title": str(d.get("title", "")),
                    "desc": str(d.get("desc", "")),
                    "watch_signal": str(d.get("watch_signal", "")),
                }
                for d in raw_intro.get("key_drivers", [])
                if isinstance(d, dict)
            ],
        }

    base_schema: dict[str, Any] = {
        "id": str(cfg.get("id", "crude_oil_plastics")),
        "kind": "chain",
        "icon": str(cfg.get("icon", default_icon)),
        "version": str(cfg.get("version", "tracker-v1")),
        "category_id": str(cfg.get("category_id", "general")),
        "category": str(cfg.get("category", cfg.get("commodity_group", "专题产业链"))),
        "category_icon": str(cfg.get("category_icon", cfg.get("icon", default_icon))),
        "featured_anchor": str(cfg.get("featured_anchor", "")),
        "parent_macro_nodes": [str(x) for x in cfg.get("parent_macro_nodes", [])],
        "parent_sectors": [str(x) for x in cfg.get("parent_sectors", [])],
        "name": str(cfg.get("name", "能源化工专题链")),
        "short_name": str(cfg.get("short_name", "能源化工链")),
        "commodity_group": str(cfg.get("commodity_group", "能源化工")),
        "subtitle": str(cfg.get("subtitle", "")),
        "reference_market": str(cfg.get("reference_market", "")),
        "default_route": str(cfg.get("default_route", "all")),
        "default_hide_quiet": False,
        "intro": intro_schema,
        "stages": [
            {
                "index": int(s.get("index", 0)),
                "id": str(s.get("id", "")),
                "name": str(s.get("name", "")),
                "short_name": str(s.get("short_name", s.get("name", ""))),
                "color": str(s.get("color", "#64748b")),
                "description": str(s.get("description", "")),
            }
            for s in stages_cfg
        ],
        "routes": [
            {
                "id": str(r["id"]),
                "name": str(r["name"]),
                "short_name": str(r.get("short_name", r["name"])),
                "desc": str(r.get("desc", "")),
            }
            for r in routes_cfg
        ],
        "process_routes": process_routes_cfg,
        "nodes": [_node_schema(n) for n in nodes_cfg],
        "edges": [
            {
                "source": str(e["source"]),
                "target": str(e["target"]),
                "coupling": float(e.get("coupling", 0.5)),
                **normalize_edge_cfg(e),
                "relation_type": str(
                    e.get("relation_type")
                    or {
                        "cost_push": "上游供给/成本",
                        "demand_pull": "下游需求拉动",
                        "macro_link": "外部制约/博弈",
                        "substitution": "路线替代",
                        "logistics": "物流成本",
                    }.get(normalize_edge_cfg(e)["relation"], "传导联动")
                ),
                "relation_label": _edge_label(e),
                "mechanism": str(e.get("mechanism", "")),
            }
            for e in edges_cfg
        ],
    }

    if not all_dates:
        return {
            **base_schema,
            "stats": {
                "latest_date": "",
                "date_count": 0,
                "scanned_events": 0,
                "stale_skipped": 0,
                "raw_matched_events": 0,
                "dedup_merged": 0,
                "events_count": 0,
                "macro_industry_count": 0,
                "company_routine_count": 0,
                "l2_records": 0,
            },
            "daily_frames": [],
            "session_frames": [],
            "events": [],
        }

    selected_dates = all_dates[-max_days:]
    date_from = selected_dates[0]
    date_to = selected_dates[-1]

    l0_list: list[L0Event] = list(store.iter_l0(date_from=date_from, date_to=date_to))
    l1_by_id: dict[str, L1Fact] = {
        f.event_id: f for f in store.iter_l1(date_from=date_from, date_to=date_to)
    }
    l2_by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in store.iter_l2(date_from=date_from, date_to=date_to):
        l2_by_id[rec.event_id].append(_serialize_l2(rec))

    scanned = 0
    stale_skipped = 0
    candidates: list[dict[str, Any]] = []

    for ev in l0_list:
        fact = l1_by_id.get(ev.event_id)
        if fact is None or fact.is_noise:
            continue
        scanned += 1
        if max_publish_lag_hours > 0:
            lag_h = publish_lag_hours(ev)
            if lag_h > max_publish_lag_hours:
                stale_skipped += 1
                continue

        match_text = _match_text_for_event(ev, fact)
        fact_kind, fact_key = parse_fact_ref(ev.url)
        is_structured = bool(fact_kind) or str(fact.model_version).startswith(STRUCT_L1_MODEL_PREFIX)
        linked_codes = {c for c in (normalize_identifier(t) for t in fact.linked_targets) if classify_identifier(c)}
        fut_product = futures_product_from_fact(fact_kind, fact_key)
        matched_nodes: list[str] = []
        match_via: list[str] = []
        for m in matchers:
            via = m.match_event(match_text, linked_codes, fut_product)
            if via:
                matched_nodes.append(m.node_id)
                for v in via:
                    if v not in match_via:
                        match_via.append(v)
        if not matched_nodes:
            continue

        summary = (fact.fact_summary or ev.title).strip()
        signal_text = f"{ev.title} {summary} {ev.snippet[:160]}"
        signal_tags = _extract_signal_tags(signal_text, fact, compiled_signals)
        metrics = _extract_metrics(f"{summary} {ev.title}", fact)
        is_routine = _is_company_routine(ev, fact, signal_tags, company_noise_patterns, signal_text)
        impact_w = _compute_event_impact_weight(fact, signal_tags, text_hint=f"{ev.title} {summary}")
        if is_structured:
            # Exact numeric facts from primary sources: never folded as routine noise, modest weight boost
            # when the node was hit by an exact identifier (code / ETF / futures product).
            is_routine = False
            if any(v in match_via for v in ("code", "etf", "futures")):
                impact_w = round(impact_w * 1.15, 1)
        price_hints = [m for m in metrics if re.search(r"(?:%|元/吨|美元|万桶|^\d+\.\d+$)", m)][:2]
        cap_dt = parse_iso_utc8(ev.captured_at)
        bid, blabel, bshort, bend = _session_bucket(cap_dt)
        candidates.append(
            {
                "event_id": ev.event_id,
                "date": cap_dt.strftime("%Y-%m-%d"),
                "bucket_id": bid,
                "bucket_label": blabel,
                "bucket_short": bshort,
                "bucket_end": bend,
                "captured_at": ev.captured_at,
                "published_at": ev.published_at,
                "source": ev.source,
                **_provenance_fields(ev),
                "url": ev.url,
                "title": ev.title,
                "summary": summary,
                "polarity": fact.fact_polarity,
                "confirmation_level": fact.confirmation_level,
                "event_type": fact.event_type,
                "is_unexpected": fact.is_unexpected,
                "impact_scope": fact.impact_scope,
                "is_company_routine": is_routine,
                "matched_nodes": matched_nodes,
                "match_via": match_via,
                "is_structured": is_structured,
                "fact_kind": fact_kind,
                "fact_ref": f"{fact_kind}:{fact_key}" if fact_kind else "",
                "linked_targets": sorted(linked_codes)[:8],
                "key_numbers": [str(x) for x in fact.key_numbers][:6] if is_structured else [],
                "signal_tags": signal_tags,
                "metrics": metrics,
                "price_hints": price_hints,
                "impact_weight": impact_w,
                "l2": l2_by_id.get(ev.event_id, []),
            }
        )

    deduped, dedup_merged = _dedup_matched_events(candidates)
    daily_frames, session_frames = _build_frames(deduped, selected_dates)

    macro_cnt = sum(1 for e in deduped if not e["is_company_routine"])
    routine_cnt = len(deduped) - macro_cnt
    l2_attached = sum(len(item["l2"]) for item in deduped)
    return {
        **base_schema,
        "stats": {
            "latest_date": date_to,
            "date_count": len(daily_frames),
            "scanned_events": scanned,
            "stale_skipped": stale_skipped,
            "raw_matched_events": len(candidates),
            "dedup_merged": dedup_merged,
            "events_count": len(deduped),
            "macro_industry_count": macro_cnt,
            "company_routine_count": routine_cnt,
            "l2_records": l2_attached,
        },
        "daily_frames": daily_frames,
        "session_frames": session_frames,
        "events": deduped,
    }


_TRACKER_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>Event Radar · 宏观与行业节点星图</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><text y='24' font-size='24'>🧭</text></svg>" />
  <style>
    :root {
      --bg: #faf8f3;
      --paper: #f3efe6;
      --card: #ffffff;
      --card-glass: rgba(255, 255, 255, 0.95);
      --border: #e6dfd3;
      --border-strong: #d4cab9;
      --text: #1a1d21;
      --text-2: #474d56;
      --muted: #7c7a74;
      --accent: #b85d3b;
      --accent-2: #2563eb;
      --accent-soft: rgba(184, 93, 59, 0.11);
      --blue-soft: rgba(37, 99, 235, 0.10);
      --bull: #2a9d56;
      --bull-soft: rgba(42, 157, 86, 0.13);
      --bear: #d6453d;
      --bear-soft: rgba(214, 69, 61, 0.13);
      --warn: #c98a1c;
      --warn-soft: rgba(201, 138, 28, 0.14);
      --orb-anchor: #1f2937;
      --orb-quiet: #c0b9ad;
      --orb-ring: #ffffff;
      --dot-color: rgba(168, 154, 134, 0.30);
      --orbit-stroke: rgba(168, 154, 134, 0.30);
      --edge-idle: rgba(140, 131, 118, 0.19);
      --edge-active: rgba(42, 157, 86, 0.45);
      --edge-up: #d97706;
      --edge-down: #2a9d56;
      --pill-bg: #ffffff;
      --pill-border: rgba(26, 29, 33, 0.08);
      --shadow-sm: 0 2px 8px rgba(32, 26, 18, 0.05);
      --shadow-md: 0 12px 32px rgba(32, 26, 18, 0.10);
      --serif: "Songti SC", "Noto Serif SC", Georgia, "Times New Roman", serif;
      --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }
    :root[data-theme="dark"] {
      --bg: #0e1218;
      --paper: #141a23;
      --card: #18202c;
      --card-glass: rgba(24, 32, 44, 0.95);
      --border: #263143;
      --border-strong: #374761;
      --text: #f3f5f8;
      --text-2: #c5cedb;
      --muted: #8b96a8;
      --accent: #e07a52;
      --accent-2: #60a5fa;
      --accent-soft: rgba(224, 122, 82, 0.16);
      --blue-soft: rgba(96, 165, 250, 0.16);
      --bull: #4ade80;
      --bull-soft: rgba(74, 222, 128, 0.15);
      --bear: #f87171;
      --bear-soft: rgba(248, 113, 113, 0.15);
      --warn: #fbbf24;
      --warn-soft: rgba(251, 191, 36, 0.16);
      --orb-anchor: #3b82f6;
      --orb-quiet: #4e5d73;
      --orb-ring: #18202c;
      --dot-color: rgba(148, 163, 184, 0.16);
      --orbit-stroke: rgba(148, 163, 184, 0.18);
      --edge-idle: rgba(148, 163, 184, 0.16);
      --edge-active: rgba(74, 222, 128, 0.44);
      --edge-up: #fbbf24;
      --edge-down: #4ade80;
      --pill-bg: #1c2533;
      --pill-border: rgba(148, 163, 184, 0.18);
      --shadow-sm: 0 2px 10px rgba(0, 0, 0, 0.28);
      --shadow-md: 0 14px 36px rgba(0, 0, 0, 0.48);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; background: var(--bg); color: var(--text);
      font-family: var(--sans); font-size: 14px; line-height: 1.55;
      -webkit-font-smoothing: antialiased;
    }
    .page { max-width: 1400px; margin: 0 auto; padding: 14px 18px 64px; display: flex; flex-direction: column; gap: 16px; }
    .row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .grp { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    .mono { font-family: var(--mono); font-variant-numeric: tabular-nums; }
    .muted { color: var(--muted); }

    /* Minimal Topbar */
    .topbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 2px; }
    .brand { display: flex; align-items: center; gap: 9px; font-weight: 800; font-size: 16px; }
    .brand-mark {
      width: 28px; height: 28px; border-radius: 9px; display: inline-flex; align-items: center; justify-content: center;
      background: var(--text); color: var(--bg); font-size: 14px;
    }
    .nav-btn, a.nav-btn {
      display: inline-flex; align-items: center; gap: 5px;
      padding: 6px 13px; border-radius: 999px; font-size: 12.5px; font-weight: 600;
      border: 1px solid var(--border); background: var(--card); color: var(--text-2);
      text-decoration: none; cursor: pointer; transition: all 0.14s ease; box-shadow: var(--shadow-sm);
    }
    .nav-btn:hover, a.nav-btn:hover { border-color: var(--accent); color: var(--text); }
    .nav-btn.primary, span.nav-btn.primary { background: var(--text); color: var(--bg); border-color: var(--text); }
    .nav-btn.on { background: var(--accent-soft); color: var(--accent); border-color: var(--accent); }

    /* Hero Title */
    .hero-head { text-align: center; display: flex; flex-direction: column; align-items: center; gap: 5px; }
    .hero-title {
      margin: 0; font-family: var(--serif); font-size: clamp(22px, 3vw, 33px); font-weight: 800;
      letter-spacing: -0.02em; line-height: 1.22;
    }
    .hero-title .accent { color: var(--accent); }
    .hero-sub { font-size: 13px; color: var(--muted); display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 8px; }
    .hero-chip {
      display: inline-flex; align-items: center; gap: 5px;
      padding: 3px 11px; border-radius: 999px; font-size: 12px; font-weight: 600;
      background: var(--accent-2); color: #fff;
    }

    /* Timeline Bar */
    .tl-bar {
      background: var(--card); border: 1px solid var(--border); border-radius: 16px;
      padding: 10px 16px; box-shadow: var(--shadow-sm);
      display: flex; flex-direction: column; gap: 8px;
    }
    .seg {
      display: inline-flex; padding: 3px; border-radius: 999px;
      background: var(--paper); border: 1px solid var(--border); gap: 2px;
    }
    .seg button {
      border: 0; background: transparent; color: var(--muted);
      padding: 4px 11px; border-radius: 999px; font-size: 12px; font-weight: 600; cursor: pointer;
    }
    .seg button.active { background: var(--card); color: var(--text); box-shadow: 0 1px 3px rgba(0,0,0,0.08); }
    .tl-dots { display: flex; align-items: center; gap: 6px; overflow-x: auto; flex: 1 1 280px; }
    .tl-pill {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 4px 11px; border-radius: 999px; border: 1px solid var(--border);
      background: var(--paper); color: var(--text-2); font-size: 12px; font-weight: 600;
      cursor: pointer; white-space: nowrap; transition: all 0.14s;
    }
    .tl-pill:hover { border-color: var(--accent); }
    .tl-pill.in-win { background: var(--accent-soft); border-color: transparent; color: var(--accent); }
    .tl-pill.active { background: var(--text); color: var(--bg); border-color: var(--text); }
    .tl-slider-wrap { display: flex; align-items: center; gap: 10px; }
    .tl-slider-wrap input[type="range"] { flex: 1; accent-color: var(--accent); cursor: pointer; height: 4px; }

    /* Universal Editorial Dot-Grid Node Map */
    .map-shell {
      position: relative;
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 22px;
      box-shadow: var(--shadow-md);
      overflow: hidden;
      height: clamp(520px, 69vh, 680px);
      user-select: none;
      touch-action: none;
    }
    #node-map { width: 100%; height: 100%; display: block; cursor: grab; position: relative; z-index: 1; isolation: isolate; }
    #node-map.panning { cursor: grabbing; }

    .hud-tl {
      position: absolute; top: 14px; left: 16px; z-index: 5;
      display: flex; flex-wrap: wrap; align-items: center; gap: 7px;
      pointer-events: none;
    }
    .hud-pill {
      pointer-events: auto;
      display: inline-flex; align-items: center; gap: 8px;
      padding: 6px 12px; border-radius: 999px;
      background: var(--card-glass); border: 1px solid var(--border);
      backdrop-filter: blur(8px); box-shadow: var(--shadow-sm);
      font-size: 12px; color: var(--text-2);
    }
    .legend-dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
    .hud-tr {
      position: absolute; top: 14px; right: 16px; z-index: 6;
      display: flex; align-items: center; gap: 7px;
    }
    .map-search {
      width: 205px; padding: 7px 13px; border-radius: 999px;
      border: 1px solid var(--border); background: var(--card-glass);
      backdrop-filter: blur(8px); color: var(--text); font-size: 12.5px;
      outline: none; box-shadow: var(--shadow-sm); transition: width 0.18s, border-color 0.15s;
    }
    .map-search:focus { width: 245px; border-color: var(--accent); }
    .zoom-grp {
      display: inline-flex; align-items: center; padding: 3px; border-radius: 999px;
      background: var(--card-glass); border: 1px solid var(--border);
      backdrop-filter: blur(8px); box-shadow: var(--shadow-sm); gap: 2px;
    }
    .zoom-btn {
      width: 28px; height: 28px; border-radius: 50%; border: 0; background: transparent;
      color: var(--text-2); font-size: 14px; font-weight: 700; cursor: pointer;
      display: inline-flex; align-items: center; justify-content: center;
    }
    .zoom-btn:hover { background: var(--paper); color: var(--text); }

    /* Collapsible Overnight & Today Macro Briefing Strip */
    .tmood-wrap { display: flex; align-items: center; gap: 9px; width: 100%; }
    .tmood-track {
      flex: 1; height: 12px; border-radius: 999px; background: var(--paper);
      border: 1px solid var(--border-strong); display: flex; position: relative; overflow: visible;
    }
    .tmood-track::after {
      content: ""; position: absolute; left: 50%; top: -3px; bottom: -3px;
      width: 2.5px; margin-left: -1.25px; border-radius: 2px;
      background: var(--text); box-shadow: 0 0 0 1.5px var(--card);
      z-index: 3; pointer-events: none;
    }
    .tmood-half { width: 50%; height: 100%; display: flex; overflow: hidden; }
    .tmood-half.left { justify-content: flex-end; border-radius: 999px 0 0 999px; padding-right: 1px; }
    .tmood-half.right { justify-content: flex-start; border-radius: 0 999px 999px 0; padding-left: 1px; }
    .tmood-bear { height: 100%; background: var(--bear); border-radius: 999px 0 0 999px; transition: width 0.25s ease, opacity 0.2s ease; }
    .tmood-bull { height: 100%; background: var(--bull); border-radius: 0 999px 999px 0; transition: width 0.25s ease, opacity 0.2s ease; }
    .tmood-bear.trailing, .tmood-bull.trailing { opacity: 0.48; }
    .tmood-badge {
      display: inline-flex; align-items: center; gap: 4px; padding: 2px 9px;
      border-radius: 999px; font-size: 11.5px; font-weight: 700;
      background: var(--paper); color: var(--text-2); border: 1px solid var(--border);
    }
    .tmood-badge.bull { background: rgba(21,128,61,0.12); color: var(--bull); border-color: rgba(21,128,61,0.28); }
    .tmood-badge.bear { background: rgba(194,57,45,0.12); color: var(--bear); border-color: rgba(194,57,45,0.28); }
    .tmood-badge.warn { background: rgba(180,105,14,0.12); color: var(--warn); border-color: rgba(180,105,14,0.28); }

    .brief-card {
      background: var(--card); border: 1px solid var(--border); border-radius: 16px;
      padding: 11px 15px; box-shadow: var(--shadow-sm);
      display: flex; flex-direction: column; gap: 9px;
    }
    .brief-grid {
      display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 9px;
    }
    @media (max-width: 1080px) { .brief-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    @media (max-width: 580px) { .brief-grid { grid-template-columns: 1fr; } }
    .brief-item {
      text-align: left; width: 100%; cursor: pointer; font-family: inherit; color: inherit;
      background: var(--paper); border: 1px solid var(--border); border-radius: 12px;
      padding: 9px 11px; display: flex; flex-direction: column; gap: 5px;
      transition: all 0.14s ease;
    }
    .brief-item:hover { border-color: var(--accent); background: var(--card); box-shadow: var(--shadow-sm); transform: translateY(-1px); }
    .brief-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 12px; font-weight: 700; }
    .brief-txt {
      font-size: 12.2px; color: var(--text-2); line-height: 1.45;
      display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
    }
    .brief-meta { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 11px; color: var(--muted); }

    /* Universal Floating Bottom 2-Tier Category Switcher Dock */
    .view-dock-wrap {
      position: absolute; bottom: 14px; left: 16px; right: 16px; z-index: 20;
      display: flex; flex-direction: column; align-items: center; gap: 8px; pointer-events: none;
    }
    .view-dock {
      pointer-events: auto;
      display: flex; align-items: center; gap: 6px;
      padding: 6px 8px; border-radius: 999px;
      background: var(--card-glass); border: 1px solid var(--border-strong);
      backdrop-filter: blur(12px); box-shadow: var(--shadow-md);
      max-width: 100%; flex-wrap: nowrap; overflow-x: auto;
    }
    .dock-item {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 6px 14px; border-radius: 999px; border: 1px solid transparent;
      background: transparent; color: var(--text-2); font-size: 12.5px; font-weight: 600;
      cursor: pointer; white-space: nowrap; transition: all 0.15s ease; text-decoration: none;
    }
    .dock-item:hover { background: var(--paper); color: var(--text); }
    .dock-item.active {
      background: var(--card); color: var(--text); border-color: var(--border-strong);
      box-shadow: 0 2px 8px rgba(0, 0, 0, 0.08);
    }
    .dock-item.subpage-cta {
      background: var(--accent-soft); color: var(--accent); border-color: transparent; padding: 6px 12px;
    }
    .dock-item.subpage-cta:hover { border-color: var(--accent); }
    .dock-meta {
      font-family: var(--mono); font-size: 11px; font-weight: 700; color: var(--accent);
      padding-left: 6px; border-left: 1px solid var(--border);
    }
    .dock-sep { width: 1px; height: 20px; background: var(--border-strong); margin: 0 2px; flex-shrink: 0; }

    /* Scalable 2-Tier Category -> Sub-Chain Popover Menu */
    .chain-pop {
      pointer-events: auto;
      width: min(680px, calc(100vw - 44px));
      max-height: min(410px, 56vh);
      background: var(--card); border: 1px solid var(--border-strong);
      border-radius: 18px; box-shadow: 0 20px 48px rgba(26, 22, 16, 0.22);
      display: none; flex-direction: column; overflow: hidden;
    }
    .chain-pop.open { display: flex; }
    .cp-head {
      padding: 11px 14px; border-bottom: 1px solid var(--border);
      display: flex; flex-direction: column; gap: 8px; background: var(--paper);
    }
    .cp-head-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
    .cp-search {
      flex: 1; min-width: 190px; padding: 6px 12px; border-radius: 999px;
      border: 1px solid var(--border); background: var(--card); color: var(--text);
      font-size: 12.5px; outline: none;
    }
    .cp-search:focus { border-color: var(--accent); }
    .cp-cats { display: flex; flex-wrap: wrap; gap: 6px; }
    .cp-cat-btn {
      padding: 3px 10px; border-radius: 999px; border: 1px solid var(--border);
      background: var(--card); color: var(--text-2); font-size: 11.5px; font-weight: 600; cursor: pointer;
    }
    .cp-cat-btn.active { background: var(--text); color: var(--bg); border-color: var(--text); }
    .cp-body { overflow-y: auto; padding: 10px 14px 14px; display: flex; flex-direction: column; gap: 12px; }
    .cp-group-title {
      font-size: 11.5px; font-weight: 800; color: var(--muted); letter-spacing: 0.03em;
      margin-bottom: 6px; display: flex; align-items: center; justify-content: space-between;
    }
    .cp-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 7px; }
    @media (max-width: 560px) { .cp-grid { grid-template-columns: 1fr; } }
    .cp-item {
      display: flex; align-items: center; justify-content: space-between; gap: 8px;
      padding: 9px 11px; border-radius: 12px; border: 1px solid var(--border);
      background: var(--paper); transition: all 0.13s ease;
    }
    .cp-item:hover { border-color: var(--accent); background: var(--card); }
    .cp-item.active { border-color: var(--accent); background: var(--accent-soft); }
    .cp-item-btn {
      flex: 1; min-width: 0; border: 0; background: transparent; color: inherit; text-align: left;
      cursor: pointer; padding: 0; font-family: inherit; display: flex; flex-direction: column; gap: 2px;
    }
    .cp-item-title { font-size: 13px; font-weight: 700; display: flex; align-items: center; gap: 6px; }
    .cp-item-sub { font-size: 11px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .cp-page-link {
      flex-shrink: 0; padding: 4px 9px; border-radius: 999px; font-size: 11px; font-weight: 700;
      text-decoration: none; background: var(--card); color: var(--accent); border: 1px solid var(--border);
    }
    .cp-page-link:hover { border-color: var(--accent); background: var(--accent); color: #ffffff; }
    .rel-tag {
      display: inline-flex; align-items: center; padding: 1px 6px; border-radius: 6px;
      font-size: 10.5px; font-weight: 700; background: var(--accent-soft); color: var(--accent);
    }

    /* Rich Floating Hover Preview Card (Shows Macro Price + Top Related News!) */
    .hover-card {
      position: absolute; z-index: 40; width: 332px; max-width: calc(100% - 32px);
      background: var(--card); border: 1px solid var(--border-strong);
      border-radius: 15px; padding: 13px 15px;
      box-shadow: 0 18px 42px rgba(26, 22, 16, 0.16), 0 2px 6px rgba(26, 22, 16, 0.06);
      pointer-events: none;
      display: flex; flex-direction: column; gap: 8px;
      visibility: hidden; opacity: 0;
      transform: translate3d(0, 0, 0);
      will-change: transform, opacity;
    }
    .hover-card.show { visibility: visible; opacity: 1; }
    .hc-price {
      padding: 6px 9px; border-radius: 9px;
      background: var(--paper); border: 1px solid var(--border);
      font-size: 12px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px;
    }
    .hc-ev {
      font-size: 12px; color: var(--text-2); line-height: 1.45;
      padding-left: 9px; border-left: 2px solid var(--border-strong);
    }

    /* SVG Graph Animations */
    @keyframes dashflow { to { stroke-dashoffset: -28; } }
    @keyframes orbPulse {
      0%, 100% { transform: scale(1); opacity: 0.28; }
      50% { transform: scale(1.42); opacity: 0.07; }
    }
    .edge-path { fill: none; stroke-linecap: round; transition: opacity 0.2s ease, stroke-width 0.2s ease, stroke 0.2s ease; }
    .edge-path.animated { animation: dashflow 1.8s linear infinite; }
    .edge-path.dimmed { opacity: 0.05 !important; }
    .edge-hit { fill: none; stroke: transparent; stroke-width: 16; cursor: pointer; }
    .edge-rel-g { pointer-events: auto; cursor: pointer; transition: opacity 0.16s ease; }
    .causal-list { display: flex; flex-direction: column; gap: 7px; }
    .causal-card {
      text-align: left; width: 100%; font-family: inherit; color: inherit; cursor: pointer;
      padding: 9px 11px; border-radius: 11px; background: var(--paper); border: 1px solid var(--border);
      border-left: 3.5px solid var(--border-strong);
      display: flex; flex-direction: column; gap: 4px; transition: all 0.14s ease;
    }
    .causal-card:hover { background: var(--card); border-color: var(--border-strong); transform: translateY(-1px); }
    .causal-card.pos { border-left-color: var(--bull); }
    .causal-card.neg { border-left-color: var(--bear); }
    .causal-card.mix { border-left-color: var(--warn); }
    .causal-top { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 5px; font-size: 12px; font-weight: 700; }
    .causal-formula { font-size: 11.5px; font-weight: 700; color: var(--text); }
    .causal-mech { font-size: 11.5px; color: var(--text-2); line-height: 1.48; }
    .spark-box {
      padding: 9px 11px; border-radius: 11px; background: var(--paper); border: 1px solid var(--border);
      display: flex; flex-direction: column; gap: 6px;
    }
    .node-g { cursor: pointer; transition: opacity 0.2s ease; }
    .node-g.dragging { cursor: grabbing; }
    .node-g.dimmed { opacity: 0.18; }
    .node-g.ghost { opacity: 0.14; }
    .node-g.hidden-quiet { display: none; }
    .node-g.search-hit .pill-rect { stroke: var(--accent); stroke-width: 2; }
    .node-g .pulse-ring { transform-box: fill-box; transform-origin: center; animation: orbPulse 2.8s ease-in-out infinite; }
    .node-g:hover .orb-rim { stroke: var(--accent); stroke-width: 2; }
    .node-g.selected .orb-rim { stroke: var(--text); stroke-width: 2.2; }

    /* Right Floating Editorial Inspector Panel (Shown ONLY on Click) */
    .inspector {
      position: absolute; top: 58px; right: 16px; bottom: 72px; width: 395px; max-width: calc(100% - 32px);
      z-index: 16;
      background: var(--card-glass); border: 1px solid var(--border-strong);
      border-radius: 18px; backdrop-filter: blur(12px); box-shadow: var(--shadow-md);
      display: flex; flex-direction: column; overflow: hidden;
      transform: translateX(440px); opacity: 0; pointer-events: none;
      transition: transform 0.22s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.18s ease;
    }
    .inspector.open { transform: translateX(0); opacity: 1; pointer-events: auto; }
    .insp-head {
      padding: 14px 16px 12px; border-bottom: 1px solid var(--border);
      display: flex; align-items: flex-start; justify-content: space-between; gap: 10px;
    }
    .insp-body { flex: 1; overflow-y: auto; padding: 14px 16px 18px; display: flex; flex-direction: column; gap: 13px; }
    .insp-close {
      width: 28px; height: 28px; border-radius: 50%; border: 1px solid var(--border);
      background: var(--paper); color: var(--text-2); cursor: pointer; flex-shrink: 0;
      display: inline-flex; align-items: center; justify-content: center; font-size: 13px;
    }
    .insp-close:hover { border-color: var(--accent); color: var(--text); }
    .insp-sec-title { font-size: 11.5px; font-weight: 700; color: var(--muted); letter-spacing: 0.04em; margin-bottom: 6px; }
    .jump-chips { display: flex; flex-wrap: wrap; gap: 6px; }
    .jump-chip {
      display: inline-flex; align-items: center; gap: 5px;
      padding: 5px 10px; border-radius: 999px; border: 1px solid var(--border);
      background: var(--paper); color: var(--text); font-size: 12px; font-weight: 600;
      cursor: pointer; transition: all 0.14s;
    }
    .jump-chip:hover { border-color: var(--accent); background: var(--accent-soft); }
    .ev-card {
      padding: 10px 12px; border-radius: 12px; background: var(--paper);
      border: 1px solid var(--border); display: flex; flex-direction: column; gap: 5px;
    }
    .ev-card a { color: var(--text); text-decoration: none; font-weight: 600; font-size: 13px; line-height: 1.45; }
    .ev-card a:hover { color: var(--accent); text-decoration: underline; }
    .ev-meta { font-size: 11.5px; color: var(--muted); display: flex; flex-wrap: wrap; align-items: center; gap: 7px; }

    /* Badges */
    .badge {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 3px 9px; border-radius: 999px; font-size: 12px; font-weight: 600;
      background: var(--paper); color: var(--text-2); white-space: nowrap;
    }
    .badge.bull { background: var(--bull-soft); color: var(--bull); }
    .badge.bear { background: var(--bear-soft); color: var(--bear); }
    .badge.warn { background: var(--warn-soft); color: var(--warn); }
    .badge.info { background: var(--blue-soft); color: var(--accent-2); }
    .badge.warm { background: var(--accent-soft); color: var(--accent); }

    /* Editorial Sections Below Map */
    .section-card {
      background: var(--card); border: 1px solid var(--border); border-radius: 18px;
      padding: 18px 20px; box-shadow: var(--shadow-sm);
    }
    h2 { margin: 0; font-size: 16px; font-weight: 700; }
    .sub { font-size: 12.5px; color: var(--muted); margin-top: 2px; }
    .sub-routes { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 10px; }
    .r-pill {
      padding: 4px 12px; border-radius: 999px; font-size: 12px; font-weight: 600;
      border: 1px solid var(--border); background: var(--paper); color: var(--text-2); cursor: pointer;
    }
    .r-pill.active { background: var(--text); color: var(--bg); border-color: var(--text); }
    .tbl-wrap { margin-top: 12px; overflow-x: auto; border: 1px solid var(--border); border-radius: 13px; }
    table.tbl { width: 100%; border-collapse: collapse; min-width: 780px; }
    table.tbl th {
      background: var(--paper); color: var(--muted); font-size: 12px; font-weight: 700;
      text-align: left; padding: 11px 14px; border-bottom: 1px solid var(--border); white-space: nowrap;
    }
    table.tbl tr.n-row { cursor: pointer; transition: background 0.1s; }
    table.tbl tr.n-row td { padding: 12px 14px; border-bottom: 1px solid var(--border); vertical-align: middle; }
    table.tbl tr.n-row:hover td { background: var(--paper); }
    table.tbl tr.n-row.open td { background: var(--accent-soft); }
    table.tbl tr.n-row.quiet td { opacity: 0.58; }
    table.tbl tr.n-row.quiet:hover td { opacity: 1; }
    .n-title { font-weight: 700; font-size: 13.5px; }
    .n-meta { font-size: 12px; color: var(--muted); margin-top: 2px; }
    .weight-num { font-family: var(--mono); font-weight: 800; font-size: 14px; }
    .fact-line {
      font-size: 13px; color: var(--text-2);
      display: -webkit-box; -webkit-line-clamp: 1; -webkit-box-orient: vertical; overflow: hidden;
    }
    table.tbl tr.exp-row td { padding: 12px 14px 16px; background: var(--paper); border-bottom: 1.5px solid var(--accent); }
    .exp-grid { display: grid; grid-template-columns: 320px 1fr; gap: 14px; }
    @media (max-width: 900px) { .exp-grid { grid-template-columns: 1fr; } }
    .exp-box { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 12px 14px; display: flex; flex-direction: column; gap: 9px; }

    .stream-item {
      padding: 12px 14px; border-radius: 12px; background: var(--paper); border: 1px solid var(--border);
      display: flex; flex-direction: column; gap: 5px;
    }
    .stream-item a { color: var(--text); text-decoration: none; font-weight: 600; font-size: 13.5px; }
    .stream-item a:hover { color: var(--accent); text-decoration: underline; }
    .node-chip {
      border: 0; padding: 3px 9px; border-radius: 999px; font-size: 12px; font-weight: 600;
      background: var(--accent-soft); color: var(--accent); cursor: pointer;
    }
    .empty { padding: 26px 14px; text-align: center; color: var(--muted); font-size: 13px; }
    .badge.t1 { background: var(--blue-soft); color: var(--accent-2); }
    .badge.t2 { background: var(--bull-soft); color: var(--bull); }
    .badge.t3 { background: transparent; color: var(--muted); border: 1px dashed var(--border-strong); }
    .badge.lag { background: var(--warn-soft); color: var(--warn); }
    .footer { text-align: center; font-size: 12px; color: var(--muted); }

    @media (max-width: 760px) {
      .hud-tl { display: none; }
      .map-search { width: 150px; }
      .map-search:focus { width: 180px; }
      .hover-card { display: none !important; }
      .inspector { top: auto; left: 10px; right: 10px; bottom: 68px; width: auto; max-width: none; height: 56%; transform: translateY(115%); }
      .inspector.open { transform: translateY(0); }
    }
  </style>
</head>
<body>
  <div class="page">
    <!-- Unified 3-Link Editorial Top Bar -->
    <header class="topbar">
      <div class="brand">
        <span class="brand-mark">🌍</span>
        <span>Event Radar · 世界宏观星图</span>
        <span id="sync-badge" class="badge warn" style="display:none;cursor:pointer;"></span>
      </div>
      <div class="grp">
        <a class="nav-btn" href="./index.html" title="首页：时间锚 + 全球宏观条 + A股/美股左右分栏总览">🧭 双市场总览</a>
        <span class="nav-btn primary">🌍 世界宏观星图</span>
        <a class="nav-btn" href="./chains.html" title="按行业大类浏览跨市场产业链深度介绍专页">🧬 深度产业链库</a>
        <button class="nav-btn" type="button" onclick="toggleTheme()" title="切换浅色纸面 / 深色星图">🌓</button>
      </div>
    </header>

    <!-- Editorial Hero Title -->
    <section class="hero-head">
      <h1 class="hero-title" id="hero-title">世界宏观全景星图，<span class="accent">一眼看懂正反向因果与产业链传导。</span></h1>
      <div class="hero-sub">
        <span id="header-sub"></span>
        <a class="nav-btn" href="./index.html" style="padding:3px 11px;font-size:12px;">🧭 返回双市场左右总览（A股 / 美股）→</a>
        <a id="hero-chain-cta" class="nav-btn" href="./chains.html" style="padding:3px 11px;font-size:12px;display:none;"></a>
      </div>
    </section>

    <!-- Compact Integrated Timeline Bar -->
    <section class="tl-bar">
      <div class="row">
        <div class="grp">
          <div class="seg">
            <button id="gran-daily" type="button" onclick="setGran('daily')">按日</button>
            <button id="gran-session" type="button" onclick="setGran('session')">按时段</button>
          </div>
          <div class="seg">
            <button id="win-frame" type="button" onclick="setWin('frame')">仅看当期</button>
            <button id="win-all" type="button" onclick="setWin('all')">累计至当期</button>
          </div>
          <button id="play-btn" class="nav-btn" type="button" onclick="togglePlay()">▶ 回放</button>
        </div>
        <div id="tl-dots" class="tl-dots"></div>
        <div class="grp">
          <span id="pit-summary" class="badge warm"></span>
          <button id="quiet-btn" class="nav-btn" type="button" onclick="toggleQuiet()">隐藏静默节点</button>
          <button id="company-btn" class="nav-btn" type="button" onclick="toggleCompanyNoise()">含个股公告</button>
        </div>
      </div>
      <div class="tl-slider-wrap">
        <span id="tl-start" class="mono muted" style="font-size:11.5px;"></span>
        <input id="tl-slider" type="range" min="0" max="0" value="0" oninput="onSlider()" />
        <span id="tl-end" class="mono muted" style="font-size:11.5px;"></span>
      </div>
    </section>

    <!-- Collapsible Overnight & Today Core Macro Briefing Strip (Zero-LLM PIT Synthesis) -->
    <section class="brief-card" id="macro-briefing-bar" style="display:none;">
      <div class="row">
        <div class="grp" style="gap:7px;">
          <strong style="font-size:13.5px;">⚡ 今日全球宏观焦点速览</strong>
          <span id="brief-sub" class="muted" style="font-size:12px;">自动置顶美中欧日央行、利率汇率、能源大宗与算力动态，点击直达节点</span>
        </div>
        <div class="grp" style="gap:6px;">
          <a class="nav-btn" href="./index.html" style="padding:3px 10px;font-size:11.5px;">🧭 双市场冷暖总览 →</a>
          <button id="brief-toggle-btn" class="nav-btn" type="button" onclick="toggleBriefing()" style="padding:3px 10px;font-size:11.5px;">收起速览</button>
        </div>
      </div>
      <div id="brief-grid" class="brief-grid"></div>
    </section>

    <!-- Per-Market Dedicated Macro Mood Bar (Global / CN A-Share / US Market) -->
    <section class="brief-card" id="view-mood-bar" style="display:none;"></section>

    <!-- Universal Editorial Dot-Grid Interactive Node Map -->
    <section class="map-shell" id="map-shell">
      <div class="hud-tl">
        <div class="hud-pill" title="连线颜色与线型明确标注传导方向；悬停连线或点击节点查看白话因果机制">
          <span><span class="legend-dot" style="background:var(--bull);"></span> ↗ 同向推升</span>
          <span><span class="legend-dot" style="background:var(--bear);"></span> ↘ 反向压制</span>
          <span><span class="legend-dot" style="background:var(--warn);"></span> ⇄ 结构分化</span>
          <span class="muted" style="font-size:11px;">· 悬停连线看机制</span>
        </div>
        <div id="macro-lens-bar" class="hud-pill" style="display:none;gap:4px;padding:3px 6px;"></div>
      </div>

      <div class="hud-tr">
        <input id="search-box" class="map-search" type="search" placeholder="🔍 搜节点 / 美债 / 黄金 / AI..." oninput="onSearch()" />
        <div class="zoom-grp">
          <button class="zoom-btn" type="button" onclick="zoomBy(1.18)" title="放大">+</button>
          <button class="zoom-btn" type="button" onclick="zoomBy(0.85)" title="缩小">−</button>
          <button class="zoom-btn" type="button" onclick="resetView()" title="视野复位">⌖</button>
          <button class="zoom-btn" type="button" onclick="resetPositions()" title="重置拖拽排版">↺</button>
        </div>
      </div>

      <svg id="node-map" viewBox="0 -136 1372 912" preserveAspectRatio="xMidYMid meet">
        <defs>
          <pattern id="canvas-dots" width="16" height="16" patternUnits="userSpaceOnUse">
            <circle cx="2" cy="2" r="1.05" fill="var(--dot-color)" />
          </pattern>
          <filter id="pill-shadow" x="-18%" y="-25%" width="136%" height="165%">
            <feDropShadow dx="0" dy="2.5" stdDeviation="3.5" flood-color="#1a1814" flood-opacity="0.10" />
          </filter>
          <marker id="arr-up" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
            <path d="M 1 2 L 8 5 L 1 8 z" fill="var(--edge-up)" />
          </marker>
          <marker id="arr-down" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
            <path d="M 1 2 L 8 5 L 1 8 z" fill="var(--edge-down)" />
          </marker>
          <marker id="arr-active" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto">
            <path d="M 1 2 L 8 5 L 1 8 z" fill="var(--edge-active)" />
          </marker>
          <marker id="arr-pos" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
            <path d="M 1 2 L 8 5 L 1 8 z" fill="var(--bull)" />
          </marker>
          <marker id="arr-neg" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
            <path d="M 1 2 L 8 5 L 1 8 z" fill="var(--bear)" />
          </marker>
          <marker id="arr-mix" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
            <path d="M 1 2 L 8 5 L 1 8 z" fill="var(--warn)" />
          </marker>
        </defs>
        <!-- Pure universal warm-paper fine dot-grid background (zero hardcoded industry text) -->
        <rect x="-600" y="-400" width="2600" height="1600" fill="url(#canvas-dots)" />
        <g id="viewport">
          <g id="orbits-layer"></g>
          <g id="edges-layer"></g>
          <g id="rels-layer"></g>
          <g id="nodes-layer"></g>
        </g>
      </svg>

      <!-- Rich Floating Hover Preview Card -->
      <div id="hover-card" class="hover-card" aria-hidden="true"></div>

      <!-- Right Floating Editorial Inspector Panel (Shown ONLY on Click) -->
      <aside id="inspector-panel" class="inspector" aria-label="节点细则">
        <div class="insp-head">
          <div>
            <div class="grp" style="gap:6px;">
              <h2 id="insp-title" style="font-size:16px;"></h2>
              <span id="insp-status" class="badge"></span>
            </div>
            <div id="insp-sub" class="sub"></div>
          </div>
          <button class="insp-close" type="button" onclick="selectNode(null)" title="关闭 (Esc)">✕</button>
        </div>
        <div id="insp-body" class="insp-body"></div>
      </aside>

      <!-- Bottom Scalable 2-Tier Category Switcher Dock & Popover -->
      <div class="view-dock-wrap" id="dock-wrap">
        <div id="chain-pop" class="chain-pop" aria-hidden="true"></div>
        <div id="view-dock" class="view-dock"></div>
      </div>
    </section>

    <!-- Synchronized Editorial Summary Table -->
    <section class="section-card" id="master-card">
      <div class="row">
        <div>
          <h2 id="table-title">📊 宏观节点影响权重总表</h2>
          <div id="table-desc" class="sub"></div>
        </div>
        <div class="grp">
          <button id="only-active-btn" class="nav-btn" type="button" onclick="toggleOnlyActive()">仅看有动态</button>
          <button class="nav-btn" type="button" onclick="exportCsv()">⬇ 导出 CSV</button>
        </div>
      </div>
      <div id="sub-routes" class="sub-routes" style="display:none;"></div>
      <div class="tbl-wrap">
        <table class="tbl">
          <thead>
            <tr>
              <th style="width:195px;">节点 / 分类</th>
              <th style="width:125px;">影响权重</th>
              <th style="width:185px;">宏观参考价 / 关键指标</th>
              <th style="width:130px;">方向状态</th>
              <th>最重要宏观与行业动态（点击行联动星图）</th>
            </tr>
          </thead>
          <tbody id="master-tbody"></tbody>
        </table>
      </div>
    </section>

    <!-- Bottom Macro & Industry Stream -->
    <section class="section-card">
      <div class="row" style="margin-bottom:12px;">
        <div>
          <h2 id="bottom-title">🌊 当期动态流水</h2>
          <div id="bottom-meta" class="muted" style="font-size:12.5px;"></div>
        </div>
        <div class="grp">
          <div class="seg" title="切换动态流水排序方式">
            <button id="bsort-published" type="button" onclick="setStreamSort('published')">🕒 按发布时间</button>
            <button id="bsort-captured" type="button" onclick="setStreamSort('captured')">📥 按捕获时间</button>
            <button id="bsort-weight" type="button" onclick="setStreamSort('weight')">⚖️ 按影响权重</button>
          </div>
          <div class="seg" title="按信源层级过滤">
            <button id="btier-all" type="button" onclick="setStreamTier('all')">全部信源</button>
            <button id="btier-direct" type="button" onclick="setStreamTier('direct')">🏛️ 一手+专线</button>
          </div>
        </div>
      </div>
      <div id="bottom-body"></div>
    </section>

    <div class="footer">Event Radar · 零外部 CDN · 严格 PIT 不可变 JSONL 派生 · 影响权重由事件级别×权威度×突发度去重归一，绝不编造传导天数</div>
  </div>

  <script>
    const BUNDLE = __TRACKER_BUNDLE_DATA__;
    const SCOPE_ZH = { macro: "宏观", industry: "行业", company: "个股" };
    const CONF_ZH = { official: "官宣", media_reported: "媒体", rumor_or_commentary: "传闻" };
    const TIER_META = {
      tier1_official: { icon: "🏛️", label: "一手官方", cls: "t1" },
      tier2_wire: { icon: "📡", label: "财经专线", cls: "t2" },
      tier3_aggregator: { icon: "🔗", label: "第三方聚合", cls: "t3" }
    };
    const CATEGORY_ORDER = { tech_ai: 0, energy_materials: 1, new_energy_mfg: 2 };
    const PREVIEW_DEMOTE_RE = /静待|前瞻|关注点|即将|今夜|今晚|能否|会否|ahead of|awaits|expected to|poised to|looms|what to expect|名家点金|早报：|早餐/i;
    const DECISION_BOOST_RE = /12-0|点阵图|宣布加息|宣布降息|如期加息|如期降息|加息25|降息25|维持利率|政策利率升至|政策利率降至|新闻发布会要点|国常会|政治局|正式批复|印发通知|一揽子政策|raises interest rates|cuts interest rates|fomc statement|target range/i;

    // Clean organic coordinates for chain drill-down view when x/y aren't explicitly set in TOML (all y <= 544, clear of bottom dock)
    const CHAIN_PRESET_POS = {
      brent_crude: [145, 138], vlcc_shipping: [210, 265], us_ngl_ethane: [140, 392], thermal_coal: [200, 514],
      cnooc: [392, 92], oil_refining: [452, 182], pdh_propane: [368, 272], ethane_cracker: [456, 362], cto_coal_chem: [374, 452], shenhua: [446, 538],
      spot_pta: [678, 92], spot_abs: [766, 166], spot_pp: [646, 240], spot_pe: [762, 314], spot_eva: [648, 390], spot_pc_mdi: [768, 466], spot_pvc: [656, 540],
      tongkun: [974, 132], kingfa: [946, 260], plastic_processing: [1018, 386], first_eva: [956, 514],
      packaging_textile: [1208, 136], appliances: [1242, 264], auto_ev: [1192, 392], solar_install: [1234, 518]
    };

    const state = {
      viewIdx: 0,
      gran: "session",
      win: "all",
      frameIdx: 0,
      routeId: "all",
      search: "",
      onlyActive: false,
      hideQuiet: false,
      includeCompany: false,
      streamSort: "published",
      sourceTier: "all",
      selectedId: null,
      hoverId: null,
      hoverEdgeIdx: null,
      playing: false,
      timer: null,
      comp: null,
      pos: {},
      view: { x: 0, y: 0, k: 1 },
      drag: null,
      chainMenuOpen: false,
      chainCatFilter: "all",
      chainMenuQuery: "",
      briefingCollapsed: false,
    };

    const esc = s => String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;");
    const safeUrl = u => { const s = String(u || "").trim(); return (s.startsWith("http://") || s.startsWith("https://")) ? s : "#"; };
    const curView = () => (BUNDLE.views || [])[state.viewIdx] || (BUNDLE.views || [])[0];
    const curFrames = () => {
      const v = curView();
      return (state.gran === "session" && v.session_frames && v.session_frames.length) ? v.session_frames : (v.daily_frames || []);
    };

    function leadEventRank(ev) {
      const text = `${ev.summary || ""} ${ev.title || ""}`;
      const confMul = ev.confirmation_level === "official" ? 1.55 : (ev.confirmation_level === "rumor_or_commentary" ? 0.55 : 1.0);
      const isDec = DECISION_BOOST_RE.test(text);
      const isPrev = PREVIEW_DEMOTE_RE.test(text);
      const hasZh = /[\u4e00-\u9fff]/.test(ev.summary || "");
      let s = (Number(ev.impact_weight) || 10) * confMul;
      if (isDec) s *= 1.55;
      if (isPrev && !isDec) s *= 0.42;
      if (hasZh) s *= 1.1;
      return s;
    }

    function visualWidth(str) {
      let w = 0;
      for (const ch of String(str || "")) w += /[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]/.test(ch) ? 12.2 : 7.0;
      return w;
    }

    function computeDefaultPositions(v) {
      const pos = {};
      const byStage = {};
      for (const n of v.nodes) {
        if (typeof n.x === "number" && typeof n.y === "number") {
          pos[n.id] = { x: n.x, y: n.y };
        } else if (CHAIN_PRESET_POS[n.id]) {
          pos[n.id] = { x: CHAIN_PRESET_POS[n.id][0], y: CHAIN_PRESET_POS[n.id][1] };
        } else {
          const stIdx = typeof n.stage === "number" ? n.stage : 2;
          (byStage[stIdx] = byStage[stIdx] || []).push(n);
        }
      }
      const stageXs = [165, 412, 706, 976, 1218];
      for (const [sIdx, list] of Object.entries(byStage)) {
        const bx = stageXs[Number(sIdx)] || (160 + Number(sIdx) * 260);
        const step = Math.max(78, Math.min(120, 450 / Math.max(1, list.length)));
        const startY = 312 - ((list.length - 1) * step) / 2;
        list.forEach((n, i) => {
          pos[n.id] = { x: bx + (i % 2 === 0 ? -36 : 36), y: Math.max(74, Math.min(538, startY + i * step)) };
        });
      }
      return pos;
    }

    function initView() {
      const v = curView();
      const dLen = (v.daily_frames || []).length;
      const sLen = (v.session_frames || []).length;
      state.gran = (dLen <= 3 && sLen >= 2) ? "session" : "daily";
      state.frameIdx = Math.max(0, curFrames().length - 1);
      state.routeId = "all";
      state.hideQuiet = Boolean(v.default_hide_quiet);
      state.selectedId = null;
      state.hoverId = null;
      state.pos = computeDefaultPositions(v);
      state.view = { x: 0, y: 0, k: 1 };
    }

    function summarizeNodeImpact(st, useSync) {
      const ss = useSync ? st.node.sentiment_sync : null;
      const evCnt = (ss && ss.total > 0) ? ss.total : (st.events ? st.events.length : 0);
      const cntTxt = evCnt > 99 ? "99+" : (evCnt > 0 ? String(evCnt) : "");
      if (ss && ss.total > 0) {
        const mag = Math.max(ss.bull + ss.bear, Math.abs(ss.net), st.rawTotal, 10);
        const score = Math.min(99, Math.max(1, Math.round(21.5 * Math.log1p(mag / 26))));
        const reg = ss.regime || "中性观望";
        if (reg === "多头主线" || reg === "偏多催化") {
          return { score, signedLabel: `+${score}`, pillTag: "偏暖", orbText: cntTxt || `${score}`, regime: reg, shortTag: "利好偏多", cls: "bull", orb: "var(--bull)", ring: score >= 55 ? "pulse" : "soft" };
        }
        if (reg === "风险密集" || reg === "偏空承压") {
          return { score, signedLabel: `-${score}`, pillTag: "承压", orbText: cntTxt || `${score}`, regime: reg, shortTag: "风险承压", cls: "bear", orb: "var(--bear)", ring: score >= 55 ? "pulse" : "soft" };
        }
        if (reg === "多空分歧") {
          return { score, signedLabel: `±${score}`, pillTag: "分歧", orbText: cntTxt || `${score}`, regime: reg, shortTag: "分歧博弈", cls: "warn", orb: "var(--warn)", ring: score >= 55 ? "pulse" : "soft" };
        }
        return { score, signedLabel: `${score}`, pillTag: "关注", orbText: cntTxt || `${score}`, regime: reg, shortTag: "常规动态", cls: "info", orb: "var(--orb-anchor)", ring: "none" };
      }

      const rawTotal = st.rawTotal;
      if (rawTotal <= 0 || st.events.length === 0) {
        return {
          score: 0,
          signedLabel: "",
          pillTag: "",
          orbText: "",
          regime: "静默",
          shortTag: "",
          cls: "",
          orb: "var(--orb-quiet)",
          ring: "none",
        };
      }
      const score = Math.min(99, Math.max(1, Math.round(21.5 * Math.log1p(rawTotal / 26))));
      const bull = st.bullW, bear = st.bearW;
      if (bull >= 18 && bull > bear * 1.25) {
        return { score, signedLabel: `+${score}`, pillTag: "偏暖", orbText: cntTxt, regime: "偏多催化", shortTag: "利好偏多", cls: "bull", orb: "var(--bull)", ring: score >= 55 ? "pulse" : "soft" };
      }
      if (bear >= 18 && bear > bull * 1.25) {
        return { score, signedLabel: `-${score}`, pillTag: "承压", orbText: cntTxt, regime: "风险 / 承压", shortTag: "风险承压", cls: "bear", orb: "var(--bear)", ring: score >= 55 ? "pulse" : "soft" };
      }
      if (bull >= 18 && bear >= 18) {
        return { score, signedLabel: `±${score}`, pillTag: "分歧", orbText: cntTxt, regime: "多空分歧", shortTag: "分歧博弈", cls: "warn", orb: "var(--warn)", ring: score >= 55 ? "pulse" : "soft" };
      }
      return { score, signedLabel: `${score}`, pillTag: "动态", orbText: cntTxt, regime: "中性关注", shortTag: "常规动态", cls: "info", orb: "var(--orb-anchor)", ring: score >= 55 ? "soft" : "none" };
    }

    function computeState() {
      const v = curView();
      const frames = curFrames();
      const idx = Math.max(0, Math.min(state.frameIdx, frames.length - 1));
      const frame = frames[idx] || null;
      const isLatestCum = state.win === "all" && (frames.length === 0 || idx === frames.length - 1);
      const inRange = v.events.filter(ev => {
        if (!frame) return true;
        if (state.win === "frame") return state.gran === "session" ? ev.bucket_id === frame.id : ev.date === frame.date;
        return ev.captured_at <= frame.end_at;
      });
      const routineHidden = inRange.filter(ev => ev.is_company_routine && !state.includeCompany).length;
      const events = inRange.filter(ev => state.includeCompany || !ev.is_company_routine).sort((a, b) =>
        (leadEventRank(b) - leadEventRank(a)) || b.captured_at.localeCompare(a.captured_at)
      );

      const nodeMap = Object.fromEntries(v.nodes.map(n => [n.id, n]));
      const byNode = {};
      for (const n of v.nodes) {
        byNode[n.id] = {
          node: n,
          events: [],
          allInRangeEvents: [],
          priceHints: [],
          rawTotal: 0,
          bullW: 0,
          bearW: 0,
          upActive: [],
        };
      }

      for (const ev of inRange) {
        for (const nid of ev.matched_nodes) {
          if (byNode[nid]) byNode[nid].allInRangeEvents.push(ev);
        }
      }

      const isQuantHint = h => /[%$点桶元美元吉瓦GW]|利率|收益率|指数/.test(h);
      for (const ev of events) {
        const w = Number(ev.impact_weight) || 10;
        const perNode = (ev.price_hints_by_node && Object.keys(ev.price_hints_by_node).length > 0) ? ev.price_hints_by_node : null;
        for (const nid of ev.matched_nodes) {
          const st = byNode[nid];
          if (!st) continue;
          st.events.push(ev);
          st.rawTotal += w;
          if (ev.polarity === "positive") st.bullW += w;
          else if (ev.polarity === "negative") st.bearW += w;
          else if (ev.polarity === "mixed") { st.bullW += w * 0.45; st.bearW += w * 0.45; }
          const nodeHints = perNode ? (perNode[nid] || []) : (ev.price_hints || []);
          for (const ph of nodeHints) {
            const numSig = (ph.match(/\d+(?:\.\d+)?/g) || []).join("|");
            const dup = st.priceHints.some(ex => ex === ph || (numSig && (ex.match(/\d+(?:\.\d+)?/g) || []).join("|") === numSig));
            if (!dup && st.priceHints.length < 4) st.priceHints.push(ph);
          }
        }
      }

      for (const st of Object.values(byNode)) {
        st.events.sort((a, b) => (leadEventRank(b) - leadEventRank(a)) || b.captured_at.localeCompare(a.captured_at));
        st.allInRangeEvents.sort((a, b) => (leadEventRank(b) - leadEventRank(a)) || b.captured_at.localeCompare(a.captured_at));
        const useSync = v.kind === "industry" && isLatestCum && Boolean(st.node.sentiment_sync);
        st.impact = summarizeNodeImpact(st, useSync);
        // When an industry node is lit via Sentiment v2 sync but only has company filings in-range, surface them cleanly
        if (st.events.length === 0 && st.impact.score > 0 && st.allInRangeEvents.length > 0) {
          st.events = st.allInRangeEvents;
        }
        st.priceHints.sort((a, b) => (isQuantHint(b) ? 1 : 0) - (isQuantHint(a) ? 1 : 0));
        st.priceHints = st.priceHints.slice(0, 2);
        // Resolve honest macro price text (live quote > PIT news mention > L0 flash quote > Sentiment v2 sync > empty)
        if (st.node.live_quote && st.node.live_quote.price != null) {
          const lq = st.node.live_quote;
          const pctStr = lq.change_pct != null ? ` (${lq.change_pct >= 0 ? "+" : ""}${lq.change_pct}%)` : "";
          st.priceDisplay = `${lq.label} ${lq.price}${lq.unit ? " " + lq.unit : ""}${pctStr}`;
          st.priceSource = "公开参考行情";
        } else if (st.priceHints.length > 0) {
          st.priceDisplay = st.priceHints.join(" · ");
          st.priceSource = "当期新闻提及参考";
        } else if (st.node.l0_quote_hint) {
          st.priceDisplay = st.node.l0_quote_hint;
          st.priceSource = "快讯现货参考";
        } else if (useSync && st.node.sentiment_sync && st.node.sentiment_sync.total > 0) {
          const ss = st.node.sentiment_sync;
          const netStr = `${ss.net >= 0 ? "+" : ""}${ss.net}`;
          st.priceDisplay = `多 +${ss.bull} / 空 -${ss.bear} · 净 ${netStr}`;
          st.priceSource = `情绪看板同步 (${ss.regime})`;
        } else {
          st.priceDisplay = "";
          st.priceSource = "";
        }
      }

      for (const e of v.edges) {
        const s = byNode[e.source], t = byNode[e.target];
        if (s && t && s.impact.score > 0) t.upActive.push({ edge: e, src: s });
      }
      const ranked = Object.values(byNode).filter(x => x.impact.score > 0).sort((a, b) => b.impact.score - a.impact.score);
      const topIds = new Set(ranked.slice(0, 3).map(x => x.node.id));
      for (const st of Object.values(byNode)) st.isHot = topIds.has(st.node.id);

      return { view: v, frames, idx, frame, events, routineHidden, nodeMap, byNode, ranked };
    }

    function applyViewportTransform() {
      document.getElementById("viewport").setAttribute(
        "transform",
        `translate(${state.view.x.toFixed(1)}, ${state.view.y.toFixed(1)}) scale(${state.view.k.toFixed(3)})`
      );
    }

    function edgeCurve(p1, p2) {
      const dx = p2.x - p1.x, dy = p2.y - p1.y;
      const mx = (p1.x + p2.x) / 2, my = (p1.y + p2.y) / 2;
      const dist = Math.hypot(dx, dy) || 1;
      const arch = Math.min(48, dist * 0.13) * (dy >= 0 ? -1 : 1);
      const cx = mx - (dy / dist) * arch * 0.30;
      const cy = my + (dx / dist) * arch * 0.40 - Math.min(20, dist * 0.05);
      const lx = 0.25 * p1.x + 0.5 * cx + 0.25 * p2.x;
      const ly = 0.25 * p1.y + 0.5 * cy + 0.25 * p2.y;
      return { d: `M ${p1.x.toFixed(1)} ${p1.y.toFixed(1)} Q ${cx.toFixed(1)} ${cy.toFixed(1)} ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`, lx, ly };
    }

    function edgePolarityMeta(e) {
      const eff = String(e.effect || "").toLowerCase();
      if (eff === "negative") {
        return { stroke: "var(--bear)", marker: "url(#arr-neg)", dash: "7 4", cls: "bear", tag: "↘ 反向压制", pillStroke: "var(--bear)" };
      }
      if (eff === "mixed") {
        return { stroke: "var(--warn)", marker: "url(#arr-mix)", dash: "4 3 1.5 3", cls: "warn", tag: "⇄ 结构分化", pillStroke: "var(--warn)" };
      }
      if (eff === "positive") {
        return { stroke: "var(--bull)", marker: "url(#arr-pos)", dash: "", cls: "bull", tag: "↗ 同向推升", pillStroke: "var(--bull)" };
      }
      return { stroke: "var(--edge-active)", marker: "url(#arr-active)", dash: "5 5", cls: "info", tag: "→ 传导关联", pillStroke: "var(--border-strong)" };
    }

    function showEdgeHoverCard(idx, evt) {
      if (state.drag) return;
      const { view, byNode } = state.comp;
      const e = view.edges[idx];
      if (!e) return;
      const srcN = (byNode[e.source] || {}).node;
      const dstN = (byNode[e.target] || {}).node;
      if (!srcN || !dstN) return;
      state.hoverEdgeIdx = idx;
      applyGraphHighlight();
      const pm = edgePolarityMeta(e);
      const hc = document.getElementById("hover-card");
      hc.innerHTML = `
        <div class="hc-top">
          <div class="hc-title">${esc(srcN.short_name)} → ${esc(dstN.short_name)}</div>
          <span class="badge ${pm.cls}" style="padding:2px 8px;font-size:11px;">${esc(e.relation_type || pm.tag)}</span>
        </div>
        <div class="hc-price"><span class="muted">传导公式</span><strong style="color:${pm.stroke};">${esc(e.relation_label || "传导关联")}</strong></div>
        ${e.mechanism_zh ? `<div class="hc-ev" style="border-left-color:${pm.stroke};">${esc(e.mechanism_zh)}</div>` : ""}
        <div class="muted" style="font-size:11px;">点击连线可跳转下游节点「${esc(dstN.short_name)}」查看实时事件</div>
      `;
      const shell = document.getElementById("map-shell").getBoundingClientRect();
      const x = Math.min(shell.width - 332, Math.max(14, evt.clientX - shell.left + 16));
      const y = Math.min(shell.height - 210, Math.max(14, evt.clientY - shell.top + 14));
      hc.style.left = x + "px";
      hc.style.top = y + "px";
      hc.classList.add("show");
    }

    function hideEdgeHoverCard() {
      if (state.hoverEdgeIdx != null) {
        state.hoverEdgeIdx = null;
        document.getElementById("hover-card").classList.remove("show");
        applyGraphHighlight();
      }
    }

    function updateEdgeGeometry() {
      const { view } = state.comp;
      for (let i = 0; i < view.edges.length; i++) {
        const e = view.edges[i];
        const p1 = state.pos[e.source], p2 = state.pos[e.target];
        if (!p1 || !p2) continue;
        const c = edgeCurve(p1, p2);
        const pel = document.getElementById("edge-" + i);
        if (pel) pel.setAttribute("d", c.d);
        const hit = document.getElementById("edge-hit-" + i);
        if (hit) hit.setAttribute("d", c.d);
        const rel = document.getElementById("rel-" + i);
        if (rel) rel.setAttribute("transform", `translate(${c.lx.toFixed(1)}, ${c.ly.toFixed(1)})`);
      }
    }

    function applyGraphHighlight() {
      const { view, byNode } = state.comp;
      const focusId = state.hoverId || state.selectedId;
      const hoverEdge = state.hoverEdgeIdx != null ? view.edges[state.hoverEdgeIdx] : null;
      const q = state.search.trim().toLowerCase();
      const inRoute = new Set(view.nodes.filter(n => state.routeId === "all" || (n.routes || ["all"]).includes(state.routeId)).map(n => n.id));
      const upSet = new Set(), downSet = new Set();
      if (focusId) {
        for (const e of view.edges) {
          if (e.target === focusId) upSet.add(e.source);
          if (e.source === focusId) downSet.add(e.target);
        }
      }
      const searchHits = new Set();
      if (q) {
        for (const n of view.nodes) {
          const st = byNode[n.id];
          const hay = `${n.name} ${n.short_name} ${n.cluster} ${st.priceDisplay} ${st.events.slice(0,5).map(e=>e.summary).join(" ")}`.toLowerCase();
          if (hay.includes(q)) searchHits.add(n.id);
        }
      }

      const hiddenNodes = new Set();
      for (const el of document.querySelectorAll("#nodes-layer .node-g")) {
        const id = el.getAttribute("data-nid");
        const st = byNode[id];
        const isQuiet = st && st.impact.score === 0;
        const hideThis = state.hideQuiet && isQuiet && state.selectedId !== id && !searchHits.has(id);
        if (hideThis) hiddenNodes.add(id);
        el.classList.toggle("hidden-quiet", hideThis);

        const onRoute = inRoute.has(id);
        const isSel = state.selectedId === id;
        const isFocus = focusId === id;
        const isRel = upSet.has(id) || downSet.has(id) || (hoverEdge && (hoverEdge.source === id || hoverEdge.target === id));
        const isSearchHit = searchHits.has(id);
        const isGhost = !onRoute && !isFocus && !isRel;
        let isDim = false;
        if (focusId || hoverEdge) isDim = !isFocus && !isRel;
        else if (q) isDim = !isSearchHit;
        el.classList.toggle("selected", isSel);
        el.classList.toggle("ghost", isGhost);
        el.classList.toggle("dimmed", !isGhost && isDim);
        el.classList.toggle("search-hit", isSearchHit);
      }

      const isMacroView = view.kind === "macro" || view.kind === "macro_topic";
      for (let i = 0; i < view.edges.length; i++) {
        const e = view.edges[i];
        const pel = document.getElementById("edge-" + i);
        const rel = document.getElementById("rel-" + i);
        if (!pel) continue;
        if (hiddenNodes.has(e.source) || hiddenNodes.has(e.target)) {
          pel.setAttribute("opacity", "0");
          if (rel) rel.setAttribute("opacity", "0");
          continue;
        }
        const bothOnRoute = inRoute.has(e.source) && inRoute.has(e.target);
        const srcActive = byNode[e.source] && byNode[e.source].impact.score >= 30;
        const dstActive = byNode[e.target] && byNode[e.target].impact.score > 0;
        const isEdgeHover = state.hoverEdgeIdx === i;
        const isUp = focusId && e.target === focusId;
        const isDown = focusId && e.source === focusId;
        const pm = edgePolarityMeta(e);

        pel.classList.remove("animated", "dimmed");
        if (isEdgeHover || isUp || isDown) {
          pel.setAttribute("stroke", isMacroView || e.effect ? pm.stroke : (isUp ? "var(--edge-up)" : "var(--edge-down)"));
          pel.setAttribute("stroke-width", isEdgeHover ? "3.2" : "2.6");
          if (pm.dash) pel.setAttribute("stroke-dasharray", pm.dash);
          else pel.removeAttribute("stroke-dasharray");
          pel.setAttribute("opacity", "0.96");
          pel.setAttribute("marker-end", isMacroView || e.effect ? pm.marker : (isUp ? "url(#arr-up)" : "url(#arr-down)"));
          if (pm.dash) pel.classList.add("animated");
          if (rel) rel.setAttribute("opacity", "1");
        } else if (focusId || hoverEdge) {
          pel.setAttribute("stroke", "var(--edge-idle)");
          pel.setAttribute("stroke-width", "1");
          pel.setAttribute("stroke-dasharray", "3 5");
          pel.removeAttribute("marker-end");
          pel.classList.add("dimmed");
          if (rel) rel.setAttribute("opacity", "0");
        } else if (state.routeId !== "all" && bothOnRoute) {
          pel.setAttribute("stroke", pm.stroke);
          pel.setAttribute("stroke-width", "2.2");
          if (pm.dash) pel.setAttribute("stroke-dasharray", pm.dash);
          else pel.removeAttribute("stroke-dasharray");
          pel.setAttribute("opacity", "0.86");
          pel.setAttribute("marker-end", pm.marker);
          if (rel) rel.setAttribute("opacity", "0.95");
        } else if (isMacroView && e.effect) {
          pel.setAttribute("stroke", pm.stroke);
          pel.setAttribute("stroke-width", srcActive && dstActive ? "1.8" : "1.35");
          if (pm.dash) pel.setAttribute("stroke-dasharray", pm.dash);
          else pel.removeAttribute("stroke-dasharray");
          pel.setAttribute("opacity", state.routeId !== "all" ? "0.06" : (srcActive && dstActive ? "0.52" : "0.34"));
          pel.setAttribute("marker-end", pm.marker);
          if (rel) rel.setAttribute("opacity", "0");
        } else if (srcActive && dstActive) {
          pel.setAttribute("stroke", "var(--edge-active)");
          pel.setAttribute("stroke-width", "1.7");
          pel.setAttribute("stroke-dasharray", "5 5");
          pel.setAttribute("opacity", "0.40");
          pel.setAttribute("marker-end", "url(#arr-active)");
          pel.classList.add("animated");
          if (rel) rel.setAttribute("opacity", "0");
        } else {
          pel.setAttribute("stroke", "var(--edge-idle)");
          pel.setAttribute("stroke-width", "1.1");
          pel.setAttribute("stroke-dasharray", "3 5");
          pel.setAttribute("opacity", state.routeId !== "all" ? "0.05" : "0.22");
          pel.removeAttribute("marker-end");
          if (rel) rel.setAttribute("opacity", "0");
        }
      }
    }

    function renderMacroLensBar() {
      const view = curView();
      const lensBar = document.getElementById("macro-lens-bar");
      if (!lensBar) return;
      if ((view.kind === "macro" || view.kind === "macro_topic") && (view.routes || []).length > 1) {
        lensBar.style.display = "inline-flex";
        lensBar.innerHTML = view.routes.map(r => {
          const act = state.routeId === r.id;
          return `<button type="button" onclick="setRoute('${esc(r.id)}')" title="${esc(r.desc || "")}" style="border:0;border-radius:999px;padding:3px 9px;font-size:11.5px;font-weight:700;cursor:pointer;background:${act ? "var(--text)" : "transparent"};color:${act ? "var(--bg)" : "var(--text-2)"};">${esc(r.name)}</button>`;
        }).join("");
      } else {
        lensBar.style.display = "none";
        lensBar.innerHTML = "";
      }
    }

    function renderViewMoodBar() {
      const box = document.getElementById("view-mood-bar");
      if (!box) return;
      const view = curView();
      const moods = BUNDLE.market_moods || {};
      const m = moods[view.id];
      if (!m) {
        box.style.display = "none";
        box.innerHTML = "";
        return;
      }
      const bull = Number(m.bull_score || 0);
      const bear = Number(m.bear_score || 0);
      const idx = Number(m.sentiment_index || 0);
      const denom = Math.max(120, bull + bear);
      const bullPct = Math.min(98, Math.round((bull / denom) * 100));
      const bearPct = Math.min(98, Math.round((bear / denom) * 100));
      const diff = bull - bear;
      const bearTrail = diff >= 12 ? " trailing" : "";
      const bullTrail = diff <= -12 ? " trailing" : "";
      const rStr = String(m.regime || "中性观望");
      const rCls = (rStr.includes("分歧") || rStr.includes("拉锯"))
        ? "warn"
        : ((rStr.includes("顺") || rStr.includes("暖") || rStr.includes("多头") || rStr.includes("偏多"))
          ? "bull"
          : ((rStr.includes("逆") || rStr.includes("空") || rStr.includes("险") || rStr.includes("压")) ? "bear" : ""));
      const idxTxt = (idx > 0 ? "+" : "") + idx.toFixed(0);
      const idxColor = idx > 8 ? "var(--bull)" : (idx < -8 ? "var(--bear)" : "var(--muted)");
      const switchBtns = [
        { id: "macro_global", lbl: "🌍 全球宏观" },
        { id: "macro_topic_cn_policy", lbl: "🇨🇳 A股宏观" },
        { id: "macro_topic_us_liquidity", lbl: "🇺🇸 美股宏观" },
        { id: "macro_topic_geopolitics", lbl: "🌐 地缘大宗" },
      ].map(it => {
        const act = view.id === it.id;
        return `<button type="button" class="nav-btn" onclick="switchView('${it.id}')" style="padding:3px 9px;font-size:11.5px;${act ? "background:var(--text);color:var(--bg);border-color:var(--text);" : ""}">${it.lbl}</button>`;
      }).join("");
      box.style.display = "flex";
      box.innerHTML = `
        <div class="row">
          <div class="grp" style="gap:7px;">
            <strong style="font-size:13.5px;">${esc(m.title || "专属宏观情绪条")}</strong>
            <span class="tmood-badge ${rCls}">${esc(rStr)}</span>
            <span class="muted" style="font-size:11.5px;">共 ${m.total_count || 0} 条事实（利多 ${m.pos_count || 0} / 利空 ${m.neg_count || 0} · 突发 ${m.unexpected_count || 0}）</span>
          </div>
          <div class="grp" style="gap:5px;">${switchBtns}</div>
        </div>
        <div class="tmood-wrap" title="空头权重 ${bear.toFixed(1)} vs 多头权重 ${bull.toFixed(1)}（中间竖线为 0 轴，条长按多空占比等比缩放）">
          <span class="mono" style="font-size:11.5px;color:var(--bear);min-width:42px;font-weight:700;">空 ${bear.toFixed(0)}</span>
          <div class="tmood-track">
            <div class="tmood-half left"><div class="tmood-bear${bearTrail}" style="width:${bearPct}%"></div></div>
            <div class="tmood-half right"><div class="tmood-bull${bullTrail}" style="width:${bullPct}%"></div></div>
          </div>
          <span class="mono" style="font-size:11.5px;color:var(--bull);min-width:42px;text-align:right;font-weight:700;">多 ${bull.toFixed(0)}</span>
          <span class="mono" style="font-size:13px;font-weight:800;min-width:42px;text-align:right;color:${idxColor};">${idxTxt}</span>
        </div>`;
    }

    function renderGraph() {
      const { view, byNode } = state.comp;

      renderViewMoodBar();
      renderMacroLensBar();

      // Render 4 soft editorial zone frames for World Macro & Macro Topics, or concentric field rings for 31-industry view
      const orbits = document.getElementById("orbits-layer");
      if ((view.kind === "macro" || view.kind === "macro_topic") && view.zones && view.zones.length) {
        orbits.innerHTML = view.zones.map((z, idx) => `
          <g class="zone-frame">
            <rect x="${z.x}" y="${z.y}" width="${z.w}" height="${z.h}" rx="20"
              fill="${esc(z.tint || "rgba(28,25,20,0.03)")}" stroke="var(--orbit-stroke)" stroke-width="1.2" stroke-dasharray="5 5" />
            <text x="${z.x + 14}" y="${z.y - 25}" font-size="13" font-weight="800" fill="var(--text-2)">${esc(z.title)}</text>
            <text x="${z.x + 14}" y="${z.y - 9}" font-size="10.5" fill="var(--muted)">${esc(z.subtitle || "")}</text>
            ${idx < view.zones.length - 1 ? `<text x="${z.x + z.w + 9}" y="${z.y + z.h / 2}" text-anchor="middle" font-size="15" font-weight="800" fill="var(--orbit-stroke)">›</text>` : ""}
          </g>
        `).join("");
      } else if (view.kind === "macro" || view.kind === "macro_topic" || view.kind === "industry") {
        orbits.innerHTML = `
          <ellipse cx="680" cy="340" rx="285" ry="155" fill="none" stroke="var(--orbit-stroke)" stroke-width="1.2" stroke-dasharray="4 6" />
          <ellipse cx="680" cy="340" rx="560" ry="285" fill="none" stroke="var(--orbit-stroke)" stroke-width="1.1" stroke-dasharray="3 7" opacity="0.72" />
        `;
      } else {
        orbits.innerHTML = "";
      }

      // Polarity-coded Curved Edges + Hover Hit Targets + Causal Formula Badges
      let eHtml = "", rHtml = "";
      for (let i = 0; i < view.edges.length; i++) {
        const e = view.edges[i];
        const p1 = state.pos[e.source], p2 = state.pos[e.target];
        if (!p1 || !p2) continue;
        const c = edgeCurve(p1, p2);
        const pm = edgePolarityMeta(e);
        eHtml += `<path id="edge-${i}" class="edge-path" d="${c.d}" />`;
        eHtml += `<path id="edge-hit-${i}" class="edge-hit" d="${c.d}" onmouseenter="showEdgeHoverCard(${i}, event)" onmouseleave="hideEdgeHoverCard()" onclick="selectNode('${esc(e.target)}')" />`;
        const relText = e.relation_label || "传导关联";
        const rw = Math.max(64, visualWidth(relText) + 18);
        rHtml += `<g id="rel-${i}" class="edge-rel-g" opacity="0" transform="translate(${c.lx.toFixed(1)}, ${c.ly.toFixed(1)})" onmouseenter="showEdgeHoverCard(${i}, event)" onmouseleave="hideEdgeHoverCard()" onclick="selectNode('${esc(e.target)}')">
          <rect x="${(-rw / 2).toFixed(1)}" y="-10.5" width="${rw.toFixed(1)}" height="21" rx="10.5" fill="var(--pill-bg)" stroke="${pm.pillStroke}" stroke-width="1.2" />
          <text x="0" y="3.5" text-anchor="middle" font-size="10.5" font-weight="700" fill="var(--text)">${esc(relText)}</text>
        </g>`;
      }
      document.getElementById("edges-layer").innerHTML = eHtml;
      document.getElementById("rels-layer").innerHTML = rHtml;

      // Circular Orbs (showing intuitive event count) + Elevated Pill Labels (plain-language status)
      document.getElementById("nodes-layer").innerHTML = view.nodes.map(n => {
        const p = state.pos[n.id] || { x: 680, y: 340 };
        const st = byNode[n.id];
        const sc = st.impact.score;
        const orbR = sc >= 70 ? 14.5 : (sc >= 35 ? 12.5 : (sc > 0 ? 10 : 7));
        const rightStr = st.impact.pillTag || "";
        const nameW = visualWidth(n.short_name);
        const rightW = rightStr ? visualWidth(rightStr) + 8 : 0;
        const pillW = Math.max(76, 22 + nameW + rightW + 10);
        const pillY = -(orbR + 34);
        const rightColor = st.impact.cls === "bear" ? "var(--bear)" : (st.impact.cls === "bull" ? "var(--bull)" : (st.impact.cls === "warn" ? "var(--warn)" : "var(--accent)"));
        const hasProduct = (n.linked_products || []).length > 0;

        return `<g class="node-g" data-nid="${esc(n.id)}" transform="translate(${p.x.toFixed(1)}, ${p.y.toFixed(1)})"
          onmouseenter="onNodeHover('${esc(n.id)}', event)" onmousemove="moveHoverCard(event)" onmouseleave="onNodeLeave()">
          ${st.impact.ring === "pulse" || st.isHot ? `
            <circle class="pulse-ring" cx="0" cy="0" r="${orbR + 9}" fill="${st.impact.orb}" />
            <circle cx="0" cy="0" r="${orbR + 5}" fill="${st.impact.orb}" opacity="0.16" />
          ` : (sc > 0 ? `<circle cx="0" cy="0" r="${orbR + 4}" fill="${st.impact.orb}" opacity="0.13" />` : "")}
          ${st.isHot ? `<circle cx="0" cy="0" r="${orbR + 8}" fill="none" stroke="${st.impact.orb}" stroke-width="1.2" stroke-dasharray="3 3" opacity="0.65" />` : ""}
          <circle class="orb-rim" cx="0" cy="0" r="${orbR + 3}" fill="var(--orb-ring)" filter="url(#pill-shadow)" />
          <circle cx="0" cy="0" r="${orbR}" fill="${st.impact.orb}" />
          ${sc > 0 ? `<text x="0" y="3.5" text-anchor="middle" font-size="9.5" font-weight="800" font-family="var(--mono)" fill="#ffffff" pointer-events="none">${esc(st.impact.orbText)}</text>` : ""}

          <g transform="translate(0, ${pillY})">
            <rect class="pill-rect" x="${(-pillW / 2).toFixed(1)}" y="0" width="${pillW.toFixed(1)}" height="25" rx="12.5"
              fill="var(--pill-bg)" stroke="${hasProduct ? "var(--accent)" : "var(--pill-border)"}" stroke-width="${hasProduct ? "1.2" : "1"}" filter="url(#pill-shadow)" />
            <circle cx="${(-pillW / 2 + 11).toFixed(1)}" cy="12.5" r="3.5" fill="${st.impact.orb}" />
            <text x="${(-pillW / 2 + 20).toFixed(1)}" y="16.5" font-size="11.5" font-weight="700" fill="var(--text)">${esc(n.short_name)}</text>
            ${rightStr ? `<text x="${(pillW / 2 - 8).toFixed(1)}" y="16.5" text-anchor="end" font-size="10.5" font-weight="800" fill="${rightColor}">${esc(rightStr)}</text>` : ""}
          </g>

          ${st.isHot && st.impact.shortTag ? `<text x="0" y="${orbR + 15}" text-anchor="middle" font-size="10" font-weight="700" letter-spacing="0.03em" fill="${st.impact.orb}">${esc(st.impact.shortTag)}</text>` : ""}
        </g>`;
      }).join("");

      applyViewportTransform();
      applyGraphHighlight();
      renderViewDock();
    }

    // ---- Rich Floating Hover Preview Card (Macro Price + Top Key News + Linked Life Products!) ----
    function positionHoverCard(clientX, clientY) {
      const card = document.getElementById("hover-card");
      const shell = document.getElementById("map-shell");
      const rect = shell.getBoundingClientRect();
      const cw = 332, ch = card.offsetHeight || 235;
      let left = (clientX - rect.left) + 28;
      let top = (clientY - rect.top) - 24;
      if (left + cw > rect.width - 14) left = (clientX - rect.left) - cw - 28;
      if (left < 14) left = 14;
      if (top + ch > rect.height - 68) top = rect.height - ch - 72;
      if (top < 54) top = 54;
      card.style.left = left.toFixed(0) + "px";
      card.style.top = top.toFixed(0) + "px";
    }

    function onNodeHover(nid, ev) {
      if (state.drag) return;
      state.hoverId = nid;
      applyGraphHighlight();
      const st = state.comp.byNode[nid];
      if (!st || state.selectedId === nid) return;
      const card = document.getElementById("hover-card");
      const priceHtml = st.priceDisplay
        ? `<div class="hc-price"><span class="muted">${esc(st.priceSource)}</span><strong class="mono" style="color:var(--accent);">${esc(st.priceDisplay)}</strong></div>`
        : "";
      const topEvs = st.events.slice(0, 3);
      const evHtml = topEvs.length
        ? topEvs.map(e => `<div class="hc-ev"><span class="mono muted" style="font-size:11px;margin-right:5px;">${esc(e.captured_at.slice(5, 16).replace("T"," "))}</span>${esc(e.summary)}</div>`).join("")
        : `<div class="muted" style="font-size:12px;">当前时间窗暂无直接动态。</div>`;
      const linkedProds = st.node.linked_products || [];
      const prodHint = linkedProds.length
        ? `<div style="font-size:11.5px;color:var(--accent);font-weight:700;padding-top:4px;border-top:1px dashed var(--border);">🏷️ 直连生活商品价格拆解：${linkedProds.map(p => esc(p.icon + " " + p.short_name)).join(" · ")}（点击进入）</div>`
        : "";
      const linked = st.node.linked_chains || [];
      const chainHint = linked.length
        ? `<div style="font-size:11.5px;color:var(--accent-2);font-weight:700;padding-top:3px;">🧬 含产业链百科：${linked.map(c => esc(c.short_name)).join(" · ")}</div>`
        : "";
      const relHintWord = state.comp.view.kind === "chain" ? "上下游与制约跳转" : "驱动与传导机制跳转";
      card.innerHTML = `
        <div class="row" style="gap:6px;">
          <strong style="font-size:14px;">${esc(st.node.name)}</strong>
          <span class="badge ${st.impact.cls}">${st.impact.score > 0 ? `${esc(st.impact.pillTag || "动态")} · ${st.events.length}条` : "静默"}</span>
        </div>
        ${priceHtml}
        <div style="display:flex;flex-direction:column;gap:6px;">${evHtml}</div>
        ${prodHint}
        ${chainHint}
        <div class="muted" style="font-size:11px;border-top:1px solid var(--border);padding-top:6px;">点击节点查看白话拆解、生活商品链接与${relHintWord} · 按住可拖拽</div>
      `;
      card.classList.add("show");
      card.setAttribute("aria-hidden", "false");
      if (ev) positionHoverCard(ev.clientX, ev.clientY);
    }

    function moveHoverCard(ev) {
      const card = document.getElementById("hover-card");
      if (card.classList.contains("show")) positionHoverCard(ev.clientX, ev.clientY);
    }

    function onNodeLeave() {
      if (state.drag) return;
      state.hoverId = null;
      applyGraphHighlight();
      const card = document.getElementById("hover-card");
      card.classList.remove("show");
      card.setAttribute("aria-hidden", "true");
    }

    function getCategorizedChainGroups() {
      const views = BUNDLE.views || [];
      const groupsMap = {};
      views.forEach((v, idx) => {
        if (v.kind !== "chain") return;
        const cid = v.category_id || "other";
        if (!groupsMap[cid]) {
          groupsMap[cid] = {
            id: cid,
            name: v.category || v.commodity_group || "行业专题链",
            icon: v.category_icon || "🧬",
            order: CATEGORY_ORDER[cid] !== undefined ? CATEGORY_ORDER[cid] : 99,
            items: [],
          };
        }
        groupsMap[cid].items.push({ view: v, viewIdx: idx });
      });
      const groups = Object.values(groupsMap).sort((a, b) => (a.order - b.order) || a.name.localeCompare(b.name));
      for (const g of groups) {
        g.items.sort((a, b) => {
          const aPri = a.view.id === "nvidia_ai_chain" ? 0 : 1;
          const bPri = b.view.id === "nvidia_ai_chain" ? 0 : 1;
          return aPri - bPri;
        });
      }
      return groups;
    }

    function renderChainPopover() {
      const pop = document.getElementById("chain-pop");
      if (!pop) return;
      pop.classList.toggle("open", state.chainMenuOpen);
      pop.setAttribute("aria-hidden", state.chainMenuOpen ? "false" : "true");
      if (!state.chainMenuOpen) return;

      const groups = getCategorizedChainGroups();
      const q = (state.chainMenuQuery || "").trim().toLowerCase();
      const catBtns = [
        `<button type="button" class="cp-cat-btn ${state.chainCatFilter === "all" ? "active" : ""}" onclick="setChainCatFilter('all')">全部大类 (${groups.reduce((s, g) => s + g.items.length, 0)})</button>`,
        ...groups.map(g => `<button type="button" class="cp-cat-btn ${state.chainCatFilter === g.id ? "active" : ""}" onclick="setChainCatFilter('${esc(g.id)}')">${esc(g.icon)} ${esc(g.name)} (${g.items.length})</button>`)
      ].join("");

      const bodyParts = [];
      for (const g of groups) {
        if (state.chainCatFilter !== "all" && state.chainCatFilter !== g.id) continue;
        const matched = g.items.filter(({ view }) => {
          if (!q) return true;
          const hay = `${view.name} ${view.short_name} ${view.category || ""} ${view.featured_anchor || ""} ${view.subtitle || ""} ${(view.nodes || []).map(n => n.short_name).join(" ")}`.toLowerCase();
          return hay.includes(q);
        });
        if (!matched.length) continue;
        bodyParts.push(`
          <div>
            <div class="cp-group-title">
              <span>${esc(g.icon)} ${esc(g.name)}</span>
              <span class="mono">${matched.length} 条产业链</span>
            </div>
            <div class="cp-grid">
              ${matched.map(({ view, viewIdx }) => {
                const isAct = viewIdx === state.viewIdx;
                const cnt = state.includeCompany ? view.stats.events_count : view.stats.macro_industry_count;
                const anchor = view.featured_anchor || view.reference_market || `${view.nodes.length} 个核心环节`;
                return `<div class="cp-item ${isAct ? "active" : ""}">
                  <button type="button" class="cp-item-btn" onclick="selectChainFromMenu(${viewIdx})">
                    <div class="cp-item-title">
                      <span>${esc(view.icon || "🧬")}</span>
                      <span>${esc(view.short_name || view.name)}</span>
                      <span class="badge warm" style="padding:1px 6px;font-size:10.5px;">${cnt}条</span>
                    </div>
                    <div class="cp-item-sub">${esc(anchor)}</div>
                  </button>
                  <a class="cp-page-link" href="./chains/${esc(view.id)}.html" title="打开独立百科介绍专页">专页 ↗</a>
                </div>`;
              }).join("")}
            </div>
          </div>
        `);
      }

      pop.innerHTML = `
        <div class="cp-head">
          <div class="cp-head-row">
            <input id="cp-search-input" class="cp-search" type="search" value="${esc(state.chainMenuQuery)}" placeholder="🔍 搜索行业大类 / 产业链 / 锚点（如 英伟达、CoWoS、铜、锂）..." oninput="onChainMenuSearch(this.value)" />
            <a class="nav-btn" href="./chains.html" style="padding:5px 11px;font-size:11.5px;">📚 专题库总览 →</a>
          </div>
          <div class="cp-cats">${catBtns}</div>
        </div>
        <div class="cp-body">
          ${bodyParts.length ? bodyParts.join("") : `<div class="empty" style="padding:16px;">未找到匹配的产业链，试试搜索“英伟达”“原油”或“有色”。</div>`}
        </div>
      `;
    }

    function renderViewDock() {
      const views = BUNDLE.views || [];
      const cur = curView();
      const topViews = views.map((v, i) => ({ v, i })).filter(({ v }) => v.kind !== "chain");
      const chains = views.filter(v => v.kind === "chain");
      const isChainActive = cur && cur.kind === "chain";

      const topBtns = topViews.map(({ v, i }) => {
        const isAct = i === state.viewIdx;
        const cnt = state.includeCompany ? v.stats.events_count : v.stats.macro_industry_count;
        return `<button type="button" class="dock-item ${isAct ? "active" : ""}" onclick="switchView(${i})">
          <span>${esc(v.icon || "•")}</span>
          <span>${esc(v.short_name || v.name)}</span>
          <span class="dock-meta">${cnt}条</span>
        </button>`;
      }).join("");

      let chainTrigger = "";
      if (chains.length > 0) {
        if (isChainActive) {
          const catLabel = cur.category || cur.commodity_group || "专题链";
          const cnt = state.includeCompany ? cur.stats.events_count : cur.stats.macro_industry_count;
          chainTrigger = `
            <span class="dock-sep"></span>
            <button type="button" class="dock-item active" onclick="toggleChainMenu(event)" title="按行业大类切换特定产业链">
              <span>${esc(cur.category_icon || "🧬")}</span>
              <span class="muted" style="font-size:11.5px;">${esc(catLabel)} ›</span>
              <span>${esc(cur.icon || "")} ${esc(cur.short_name || cur.name)}</span>
              <span class="dock-meta">${cnt}条</span>
              <span style="font-size:10px;opacity:0.7;">${state.chainMenuOpen ? "▲" : "▾"}</span>
            </button>
            <a class="dock-item subpage-cta" href="./chains/${esc(cur.id)}.html" title="打开本产业链深度百科介绍专页">📖 百科专页 ↗</a>
          `;
        } else {
          chainTrigger = `
            <span class="dock-sep"></span>
            <button type="button" class="dock-item ${state.chainMenuOpen ? "active" : ""}" onclick="toggleChainMenu(event)" title="按行业大类浏览并切换全部细分产业链">
              <span>🧬</span>
              <span>产业链图谱</span>
              <span class="dock-meta">${chains.length}条链</span>
              <span style="font-size:10px;opacity:0.7;">${state.chainMenuOpen ? "▲" : "▾"}</span>
            </button>
          `;
        }
      }

      document.getElementById("view-dock").innerHTML = topBtns + chainTrigger;
      renderChainPopover();
    }

    function renderBriefing() {
      const bar = document.getElementById("macro-briefing-bar");
      const grid = document.getElementById("brief-grid");
      const btn = document.getElementById("brief-toggle-btn");
      if (!bar || !grid) return;

      const macroIdx = (BUNDLE.views || []).findIndex(v => v.id === "macro_global");
      const macroView = macroIdx >= 0 ? BUNDLE.views[macroIdx] : null;
      if (!macroView || !(macroView.events || []).length) {
        bar.style.display = "none";
        return;
      }

      const curFrame = state.comp && state.comp.frame ? state.comp.frame : null;
      const inRange = macroView.events.filter(ev => {
        if (ev.is_company_routine) return false;
        if (!curFrame) return true;
        return ev.captured_at <= curFrame.end_at;
      });
      if (!inRange.length) {
        bar.style.display = "none";
        return;
      }

      const nodeMap = Object.fromEntries((macroView.nodes || []).map(n => [n.id, n]));
      const bestByNode = {};
      for (const ev of inRange) {
        const rank = leadEventRank(ev);
        for (const nid of (ev.matched_nodes || [])) {
          if (!nodeMap[nid]) continue;
          if (!bestByNode[nid] || rank > bestByNode[nid].rank) {
            bestByNode[nid] = { nid, node: nodeMap[nid], ev, rank };
          }
        }
      }

      // Guarantee top global macro hubs appear distinctly without duplicate summaries
      const priorityIds = ["us_fed_cycle", "cn_policy_cycle", "geopolitics_trade", "global_rates_bonds", "crude_oil_gas", "gold_precious", "sector_ai_semi"];
      const picked = [];
      const seenEvIds = new Set();
      const candidates = Object.values(bestByNode).sort((a, b) => {
        const aP = priorityIds.includes(a.nid) ? 1 : 0;
        const bP = priorityIds.includes(b.nid) ? 1 : 0;
        return (b.rank * (bP ? 1.15 : 1) - a.rank * (aP ? 1.15 : 1));
      });
      for (const item of candidates) {
        if (seenEvIds.has(item.ev.event_id)) continue;
        seenEvIds.add(item.ev.event_id);
        picked.push(item);
        if (picked.length >= 4) break;
      }

      if (!picked.length) {
        bar.style.display = "none";
        return;
      }
      bar.style.display = "flex";
      if (btn) btn.textContent = state.briefingCollapsed ? "展开速览" : "收起速览";
      grid.style.display = state.briefingCollapsed ? "none" : "grid";
      if (state.briefingCollapsed) return;

      grid.innerHTML = picked.map(({ nid, node, ev }) => {
        const lq = node.live_quote;
        const qStr = lq && lq.price != null
          ? `${lq.price}${lq.unit === "%" ? "%" : ""} (${lq.change_pct >= 0 ? "+" : ""}${lq.change_pct ?? 0}%)`
          : (node.l0_quote_hint || "");
        const polCls = ev.polarity === "positive" ? "bull" : (ev.polarity === "negative" ? "bear" : (ev.polarity === "mixed" ? "warn" : "info"));
        const confTxt = CONF_ZH[ev.confirmation_level] || "媒体";
        const ts = String(ev.captured_at || "").slice(5, 16).replace("T", " ");
        return `<button type="button" class="brief-item" onclick="jumpToMacroNode('${esc(nid)}')">
          <div class="brief-top">
            <span>${esc(node.short_name)}</span>
            <span class="badge ${polCls}" style="padding:1px 7px;font-size:10.5px;">${esc(confTxt)}</span>
          </div>
          <div class="brief-txt">${esc(ev.summary)}</div>
          <div class="brief-meta">
            <span class="mono" style="color:var(--accent);font-weight:700;">${esc(qStr || node.cluster || "")}</span>
            <span class="mono">${esc(ts)}</span>
          </div>
        </button>`;
      }).join("");
    }

    function switchViewById(viewId) {
      const idx = (BUNDLE.views || []).findIndex(v => v.id === viewId);
      if (idx >= 0) switchView(idx);
    }

    function renderNodeSparkline(bars, titleLabel) {
      if (!bars || bars.length < 2) return "";
      const vals = bars.map(b => Number(b.c)).filter(v => !isNaN(v));
      if (vals.length < 2) return "";
      const minV = Math.min(...vals), maxV = Math.max(...vals);
      const span = (maxV - minV) || 1;
      const w = 340, h = 58, pad = 4;
      const pts = vals.map((v, i) => {
        const x = pad + (i / (vals.length - 1)) * (w - pad * 2);
        const y = h - pad - ((v - minV) / span) * (h - pad * 2);
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      }).join(" ");
      const first = vals[0], last = vals[vals.length - 1];
      const chg = first > 0 ? ((last - first) / first) * 100 : 0;
      const stroke = chg >= 0 ? "var(--bull)" : "var(--bear)";
      const chgTxt = `${chg >= 0 ? "+" : ""}${chg.toFixed(1)}%`;
      const dStart = (bars[0].d || "").slice(5);
      const dEnd = (bars[bars.length - 1].d || "").slice(5);
      return `
        <div class="spark-box">
          <div class="row" style="font-size:11px;">
            <span class="muted">📈 ${esc(titleLabel || "锚定基准")}（近 ${vals.length} 交易日）</span>
            <span class="mono" style="font-weight:800;color:${stroke};">${esc(chgTxt)}</span>
          </div>
          <svg viewBox="0 0 ${w} ${h}" style="width:100%;height:58px;display:block;">
            <polyline fill="none" stroke="${stroke}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" points="${pts}" />
          </svg>
          <div class="row mono muted" style="font-size:10.5px;">
            <span>${esc(dStart)} · 低 ${minV.toFixed(minV < 10 ? 3 : 1)}</span>
            <span>高 ${maxV.toFixed(maxV < 10 ? 3 : 1)} · ${esc(dEnd)}</span>
          </div>
        </div>`;
    }

    function renderInspector() {
      const panel = document.getElementById("inspector-panel");
      if (!state.selectedId || !state.comp.byNode[state.selectedId]) {
        panel.classList.remove("open");
        return;
      }
      document.getElementById("hover-card").classList.remove("show");
      const { view, byNode } = state.comp;
      const st = byNode[state.selectedId];
      const n = st.node;
      const ups = view.edges.filter(e => e.target === n.id);
      const downs = view.edges.filter(e => e.source === n.id);

      document.getElementById("insp-title").textContent = n.name;
      const stEl = document.getElementById("insp-status");
      stEl.className = `badge ${st.impact.cls}`;
      stEl.textContent = st.impact.score > 0 ? `影响权重 ${st.impact.signedLabel} · ${st.impact.regime}` : "静默";
      const etfDisp = n.etf_symbol ? `${n.etf_name ? `${n.etf_name}${n.etf_is_proxy ? "(代理)" : ""} ` : ""}${n.etf_symbol}` : "";
      document.getElementById("insp-sub").textContent = `${n.cluster || ""}${etfDisp ? ` · 参考 ${etfDisp}` : ""}`;

      // Deep Macro Topic Drill-down CTA (if node links to a deeper macro_topic_* sub-map)
      const topicTarget = n.topic_id ? (BUNDLE.views || []).find(v => v.id === n.topic_id) : null;
      const topicHtml = (topicTarget && topicTarget.id !== view.id) ? `
        <div style="padding:10px 12px;border-radius:12px;background:var(--accent-soft);border:1px solid var(--border-strong);display:flex;flex-direction:column;gap:7px;">
          <div style="font-size:12px;font-weight:800;color:var(--accent);">🧭 展开更细的宏观深度专题子图</div>
          <div class="jump-chips">
            <button type="button" class="nav-btn primary" onclick="switchViewById('${esc(topicTarget.id)}')" style="padding:5px 11px;font-size:12px;">${esc(topicTarget.icon || "🧭")} 进入「${esc(topicTarget.short_name || topicTarget.name)}」深度图 →</button>
          </div>
        </div>
      ` : (view.kind === "macro_topic" ? `
        <div style="display:flex;justify-content:flex-end;">
          <button type="button" class="nav-btn" onclick="switchViewById('macro_global')" style="padding:4px 10px;font-size:11.5px;">🌐 返回世界宏观全景总览</button>
        </div>
      ` : "");

      const linkedChains = n.linked_chains || [];
      const linkedHtml = topicHtml + (linkedChains.length ? `
        <div style="padding:10px 12px;border-radius:12px;background:var(--blue-soft);border:1px solid var(--border);display:flex;flex-direction:column;gap:7px;">
          <div style="font-size:12px;font-weight:800;color:var(--accent-2);">🧬 下钻关联深度产业链图谱</div>
          <div class="jump-chips">
            ${linkedChains.map(c => `<a class="nav-btn" href="${esc(c.page_href)}" style="padding:5px 11px;font-size:12px;">${esc(c.icon)} ${esc(c.short_name)}专页 →</a>`).join("")}
          </div>
        </div>
      ` : (view.kind === "chain" ? `
        <div style="display:flex;justify-content:flex-end;">
          <a class="nav-btn primary" href="./chains/${esc(view.id)}.html" style="padding:5px 11px;font-size:12px;">📖 打开「${esc(view.short_name)}」完整百科专页 →</a>
        </div>
      ` : ""));

      const encyHtml = (n.bottleneck || (n.global_players && n.global_players.length) || (n.cn_players && n.cn_players.length)) ? `
        <div style="padding:9px 11px;border-radius:11px;background:var(--paper);border:1px solid var(--border);display:flex;flex-direction:column;gap:5px;font-size:12px;color:var(--text-2);">
          ${n.bottleneck ? `<div><strong style="color:var(--text);">🔒 核心壁垒：</strong>${esc(n.bottleneck)}</div>` : ""}
          ${(n.global_players && n.global_players.length) ? `<div><strong style="color:var(--text);">🌍 全球代表：</strong>${esc(n.global_players.join(" · "))}</div>` : ""}
          ${(n.cn_players && n.cn_players.length) ? `<div><strong style="color:var(--text);">🇨🇳 国内映射：</strong>${esc(n.cn_players.join(" · "))}</div>` : ""}
        </div>
      ` : "";

      const isMacroKind = view.kind === "macro" || view.kind === "macro_topic";
      const relCopy = isMacroKind ? {
        inTitle: "⬅️ 上游谁在推动它（驱动原因与正/反向机制，点击跳转）",
        inEmpty: "本节点为顶层外生宏观总闸（无更上游前置节点）",
        outTitle: "➡️ 它动了会影响谁（下游资产传导与正/反向机制，点击跳转）",
        outEmpty: "本节点为终端权益/产业映射层（可点击上方下钻产业链）",
      } : (view.kind === "industry" ? {
        inTitle: "⬅️ 宏观驱动 / 成本输入（点击跳转）",
        inEmpty: "本节点为宏观全盘中枢",
        outTitle: "➡️ 景气传导 / 联动板块（点击跳转）",
        outEmpty: "本节点为申万一级细分行业",
      } : {
        inTitle: "⬅️ 上游供应 / 外部制约来源（点击跳转节点）",
        inEmpty: "本环节为本链起点或外部制约源",
        outTitle: "➡️ 下游需求 / 传导去向（点击跳转节点）",
        outEmpty: "本环节为产业链终端应用",
      });

      const renderCausalCard = (e, dir) => {
        const peerId = dir === "in" ? e.source : e.target;
        const peerSt = byNode[peerId];
        if (!peerSt) return "";
        const pm = edgePolarityMeta(e);
        const effCls = e.effect === "negative" ? "neg" : (e.effect === "mixed" ? "mix" : (e.effect === "positive" ? "pos" : ""));
        const arrow = dir === "in" ? "←" : "→";
        return `
          <button type="button" class="causal-card ${effCls}" onclick="selectNode('${esc(peerId)}')">
            <div class="causal-top">
              <span>${arrow} ${esc(peerSt.node.short_name)}</span>
              <span class="badge ${pm.cls}" style="padding:1px 7px;font-size:10.5px;">${esc(e.relation_type || pm.tag)}</span>
            </div>
            <div class="causal-formula">${esc(e.relation_label || "传导关联")}</div>
            ${e.mechanism_zh ? `<div class="causal-mech">${esc(e.mechanism_zh)}</div>` : ""}
          </button>`;
      };

      const sparkHtml = renderNodeSparkline(n.sparkline, n.quote_label || n.short_name);

      document.getElementById("insp-body").innerHTML = `
        ${st.priceDisplay ? `<div class="hc-price"><span class="muted">${esc(st.priceSource)}</span><strong class="mono" style="color:var(--accent);">${esc(st.priceDisplay)}</strong></div>` : ""}
        ${sparkHtml}
        ${linkedHtml}
        ${n.sentiment_sync ? `<div style="display:flex;justify-content:flex-end;"><a class="nav-btn" href="./index.html" style="padding:4px 10px;font-size:11.5px;">🧭 返回双市场总览对照 ETF →</a></div>` : ""}
        <div style="font-size:12.5px;color:var(--text-2);line-height:1.58;padding:8px 10px;border-radius:10px;background:var(--paper);border:1px solid var(--border);">
          <strong style="color:var(--text);">💡 一句话看懂：</strong>${esc(n.role)}
        </div>
        ${encyHtml}
        <div>
          <div class="insp-sec-title">${relCopy.inTitle}</div>
          <div class="causal-list">
            ${ups.length ? ups.map(e => renderCausalCard(e, "in")).join("") : `<span class="muted" style="font-size:12px;">${relCopy.inEmpty}</span>`}
          </div>
        </div>
        <div>
          <div class="insp-sec-title">${relCopy.outTitle}</div>
          <div class="causal-list">
            ${downs.length ? downs.map(e => renderCausalCard(e, "out")).join("") : `<span class="muted" style="font-size:12px;">${relCopy.outEmpty}</span>`}
          </div>
        </div>
        <div>
          <div class="insp-sec-title">本节点重要相关动态（优先落地决议 · 共 ${st.events.length} 条）</div>
          <div style="display:flex;flex-direction:column;gap:8px;">
            ${st.events.length ? st.events.slice(0, 20).map(ev => `
              <div class="ev-card">
                <a href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${esc(ev.summary)}</a>
                <div class="ev-meta">
                  ${fmtTierBadge(ev)}
                  ${fmtLagBadge(ev)}
                  <span class="mono">🕒 ${esc((ev.published_at || ev.captured_at).slice(5, 16).replace("T"," "))}</span>
                  <span>${esc(SCOPE_ZH[ev.impact_scope] || "行业")}</span>
                  <span>${esc(CONF_ZH[ev.confirmation_level] || "媒体")}</span>
                  ${ev.source_count > 1 ? `<span style="color:var(--accent-2);font-weight:700;">跨源×${ev.source_count}</span>` : ""}
                  <span>${esc(ev.source)}</span>
                </div>
              </div>
            `).join("") : `<div class="empty" style="padding:14px 8px;">当前时间窗暂无直接命中事件。</div>`}
          </div>
        </div>
      `;
      panel.classList.add("open");
    }

    function fmtTierBadge(ev) {
      const info = TIER_META[ev.source_tier] || TIER_META.tier2_wire;
      const txt = (ev.source_tier === "tier3_aggregator" && ev.origin_publisher)
        ? `${info.icon} ${info.label}·${ev.origin_publisher}`
        : `${info.icon} ${info.label}`;
      return `<span class="badge ${info.cls}" title="信源分级：一手官方 > 财经专线 > 第三方聚合">${esc(txt)}</span>`;
    }

    function fmtLagBadge(ev) {
      const m = Number(ev.publish_lag_min || 0);
      if (m < 30) return "";
      const h = Math.floor(m / 60), r = m % 60;
      const lbl = h > 0 ? (r > 0 ? `延迟 ${h}h${r}m` : `延迟 ${h}h`) : `延迟 ${m}m`;
      return `<span class="badge lag" title="捕获时间晚于源头发布时间 ${m} 分钟">⏱ ${esc(lbl)}</span>`;
    }

    function setStreamSort(mode) {
      state.streamSort = mode;
      renderBottom();
    }

    function setStreamTier(tier) {
      state.sourceTier = tier === "direct" ? "direct" : "all";
      renderBottom();
    }

    function renderTable() {
      const { view, byNode } = state.comp;
      document.getElementById("table-title").textContent = `📊 ${view.short_name} · 影响权重统计总表`;
      document.getElementById("table-desc").textContent = view.subtitle || "";
      document.getElementById("only-active-btn").classList.toggle("on", state.onlyActive);
      document.getElementById("quiet-btn").classList.toggle("on", state.hideQuiet);
      document.getElementById("quiet-btn").textContent = state.hideQuiet ? "已隐藏静默节点 ✓" : "隐藏静默节点";
      document.getElementById("company-btn").classList.toggle("on", state.includeCompany);
      document.getElementById("company-btn").textContent = state.includeCompany ? "已含个股公告 ✓" : "含个股公告";

      const subEl = document.getElementById("sub-routes");
      if (view.routes && view.routes.length > 1) {
        subEl.style.display = "flex";
        subEl.innerHTML = view.routes.map(r => `<button type="button" class="r-pill ${r.id === state.routeId ? "active" : ""}" onclick="setRoute('${esc(r.id)}')">${esc(r.short_name || r.name)}</button>`).join("");
      } else {
        subEl.style.display = "none";
      }

      const q = state.search.trim().toLowerCase();
      const rows = view.nodes.map(n => byNode[n.id]).filter(st => {
        const n = st.node;
        if (state.routeId !== "all" && !(n.routes || ["all"]).includes(state.routeId)) return false;
        if ((state.onlyActive || state.hideQuiet) && st.impact.score === 0) return false;
        if (q) {
          const hay = `${n.name} ${n.short_name} ${n.cluster} ${st.priceDisplay} ${st.events.slice(0,5).map(e=>e.summary).join(" ")}`.toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      }).sort((a, b) => b.impact.score - a.impact.score);

      const tbody = document.getElementById("master-tbody");
      if (!rows.length) {
        tbody.innerHTML = `<tr><td colspan="5"><div class="empty">当前筛选条件下暂无节点。</div></td></tr>`;
        return;
      }

      let html = "";
      for (const st of rows) {
        const n = st.node;
        const isOpen = state.selectedId === n.id;
        const wColor = st.impact.cls === "bear" ? "var(--bear)" : (st.impact.cls === "bull" ? "var(--bull)" : (st.impact.cls === "warn" ? "var(--warn)" : "var(--text)"));
        const factText = st.events[0]
          ? `<div class="fact-line"><span class="mono muted" style="margin-right:6px;font-size:12px;">${esc((st.events[0].published_at || st.events[0].captured_at).slice(5, 16).replace("T"," "))}</span>${esc(st.events[0].summary)}</div>`
          : `<div class="fact-line muted">${esc(n.role)}</div>`;

        html += `<tr id="row-${esc(n.id)}" class="n-row ${isOpen ? "open" : ""} ${st.impact.score === 0 ? "quiet" : ""}" onclick="toggleRow('${esc(n.id)}')">
          <td>
            <div class="n-title">${esc(n.short_name)}</div>
            <div class="n-meta">${esc(n.cluster || "")}</div>
          </td>
          <td><span class="weight-num" style="color:${wColor};">${st.impact.score > 0 ? esc(st.impact.signedLabel) : "—"}</span></td>
          <td>${st.priceDisplay ? `<span class="mono" style="font-size:12px;font-weight:700;color:var(--accent);">${esc(st.priceDisplay)}</span>` : `<span class="muted" style="font-size:12px;">—</span>`}</td>
          <td><span class="badge ${st.impact.cls}">${esc(st.impact.regime)}</span></td>
          <td>
            <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;">
              <div style="min-width:0;flex:1;">${factText}</div>
              <span class="muted" style="font-size:12px;flex-shrink:0;">${isOpen ? "收起 ▴" : "细则 ▾"}</span>
            </div>
          </td>
        </tr>`;

        if (isOpen) {
          html += `<tr class="exp-row"><td colspan="5">
            <div class="exp-grid">
              <div class="exp-box">
                <div class="row">
                  <strong style="font-size:13.5px;">${esc(n.name)}</strong>
                  <button type="button" class="nav-btn" style="padding:4px 10px;font-size:11.5px;" onclick="event.stopPropagation();focusOnMap('${esc(n.id)}')">🧭 在星图定位</button>
                </div>
                ${st.priceDisplay ? `<div class="hc-price"><span class="muted">${esc(st.priceSource)}</span><strong class="mono" style="color:var(--accent);">${esc(st.priceDisplay)}</strong></div>` : ""}
                <div style="font-size:12.5px;color:var(--text-2);">${esc(n.role)}</div>
              </div>
              <div class="exp-box">
                <div class="muted" style="font-size:12px;font-weight:700;">当期高权重动态（共 ${st.events.length} 条）</div>
                ${st.events.length ? st.events.slice(0, 6).map(ev => `
                  <div class="ev-card">
                    <a href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${esc(ev.summary)}</a>
                    <div class="ev-meta">${fmtTierBadge(ev)}${fmtLagBadge(ev)}<span class="mono">🕒 ${esc((ev.published_at || ev.captured_at).slice(5, 16).replace("T"," "))}</span><span>${esc(SCOPE_ZH[ev.impact_scope] || "行业")}</span><span>${esc(ev.source)}</span></div>
                  </div>
                `).join("") : `<div class="muted" style="font-size:12.5px;">当前窗口暂无直接动态。</div>`}
              </div>
            </div>
          </td></tr>`;
        }
      }
      tbody.innerHTML = html;
    }

    function renderBottom() {
      const { events, nodeMap } = state.comp;
      ["published", "captured", "weight"].forEach(m => {
        const el = document.getElementById("bsort-" + m);
        if (el) el.classList.toggle("active", state.streamSort === m);
      });
      ["all", "direct"].forEach(t => {
        const el = document.getElementById("btier-" + t);
        if (el) el.classList.toggle("active", state.sourceTier === t);
      });
      const q = state.search.trim().toLowerCase();
      const filtered = events.filter(ev => {
        if (state.sourceTier === "direct" && ev.source_tier === "tier3_aggregator") return false;
        if (state.routeId !== "all" && !ev.matched_nodes.some(id => ((nodeMap[id] || {}).routes || ["all"]).includes(state.routeId))) return false;
        if (q && !`${ev.summary} ${ev.source} ${ev.origin_publisher || ""}`.toLowerCase().includes(q)) return false;
        return true;
      }).slice();
      filtered.sort((a, b) => {
        if (state.streamSort === "published") {
          return (b.published_at || b.captured_at).localeCompare(a.published_at || a.captured_at) ||
            b.captured_at.localeCompare(a.captured_at);
        }
        if (state.streamSort === "captured") {
          return b.captured_at.localeCompare(a.captured_at) ||
            (b.published_at || "").localeCompare(a.published_at || "");
        }
        return (b.impact_weight - a.impact_weight) ||
          (b.published_at || b.captured_at).localeCompare(a.published_at || a.captured_at);
      });
      const sortLbl = state.streamSort === "published" ? "按源头发布时间倒序" : (state.streamSort === "captured" ? "按捕获时间倒序" : "按影响权重排序");
      document.getElementById("bottom-meta").textContent = `${sortLbl} · 共 ${filtered.length} 条（点击橙色节点标签在星图定位）`;
      const body = document.getElementById("bottom-body");
      if (!filtered.length) {
        body.innerHTML = `<div class="empty">当前筛选条件下暂无宏观/行业动态（可切换「全部信源」）。</div>`;
        return;
      }
      body.innerHTML = `<div style="display:flex;flex-direction:column;gap:8px;">${filtered.slice(0, 50).map(ev => {
        const pubDisp = (ev.published_at || ev.captured_at).slice(5, 16).replace("T", " ");
        const capDisp = ev.captured_at.slice(5, 16).replace("T", " ");
        const timeLead = state.streamSort === "captured"
          ? `📥 ${capDisp} 捕获`
          : `🕒 ${pubDisp} 发布`;
        return `
        <div class="stream-item">
          <div class="row">
            <div class="grp" style="gap:6px;">
              <span class="mono" style="font-size:12px;font-weight:700;color:var(--accent);">${esc(timeLead)}</span>
              ${fmtTierBadge(ev)}
              ${fmtLagBadge(ev)}
              <span class="badge">${esc(SCOPE_ZH[ev.impact_scope] || "行业")}</span>
              <span class="badge">${esc(CONF_ZH[ev.confirmation_level] || "媒体")}</span>
              ${ev.source_count > 1 ? `<span class="badge info">跨源×${ev.source_count}</span>` : ""}
            </div>
            <div class="grp" style="gap:5px;">
              ${ev.matched_nodes.map(id => nodeMap[id] ? `<button type="button" class="node-chip" onclick="focusOnMap('${esc(id)}')">${esc(nodeMap[id].short_name)}</button>` : "").join("")}
            </div>
          </div>
          <a href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${esc(ev.summary)}</a>
          <div class="muted" style="font-size:12px;">🕒 源头发布 ${esc(pubDisp)} · 📥 程序捕获 ${esc(capDisp)} (UTC+8) · 来源：${esc(ev.source)}</div>
        </div>`;
      }).join("")}</div>`;
    }

    function renderAll() {
      state.comp = computeState();
      const { view, frames, idx, frame, events, routineHidden, ranked } = state.comp;
      document.getElementById("header-sub").textContent = `${view.name} · 活跃节点 ${ranked.length}/${view.nodes.length} · 更新于 ${BUNDLE.generated_at.slice(0, 16).replace("T"," ")}`;
      const cta = document.getElementById("hero-chain-cta");
      const chainViewCount = (BUNDLE.views || []).filter(v => v.kind === "chain").length;
      if (cta) {
        if (view.kind === "chain") {
          cta.href = `./chains/${encodeURIComponent(view.id)}.html`;
          cta.textContent = `📖 打开「${view.short_name || view.name}」深度介绍与百科专页 →`;
          cta.style.display = "inline-flex";
        } else if (chainViewCount > 0) {
          cta.href = "./chains.html";
          cta.textContent = `🧬 浏览 ${chainViewCount} 大产业链手册 →`;
          cta.style.display = "inline-flex";
        } else {
          cta.style.display = "none";
        }
      }
      document.getElementById("gran-daily").classList.toggle("active", state.gran === "daily");
      document.getElementById("gran-session").classList.toggle("active", state.gran === "session");
      document.getElementById("win-frame").classList.toggle("active", state.win === "frame");
      document.getElementById("win-all").classList.toggle("active", state.win === "all");
      document.getElementById("play-btn").textContent = state.playing ? "⏸ 暂停" : "▶ 回放";

      if (frame) {
        document.getElementById("pit-summary").textContent = `活跃 ${ranked.length}/${view.nodes.length} 节点 · ${events.length} 条动态${routineHidden > 0 ? ` · 已折叠 ${routineHidden} 条个股公告` : ""}`;
        document.getElementById("tl-dots").innerHTML = frames.map((f, i) => {
          const isCur = i === idx, inWin = state.win === "all" && i < idx;
          return `<button type="button" class="tl-pill ${isCur ? "active" : (inWin ? "in-win" : "")}" onclick="jumpFrame(${i})">${esc(f.short_label)}</button>`;
        }).join("");
        const sl = document.getElementById("tl-slider");
        sl.max = String(Math.max(0, frames.length - 1));
        sl.value = String(idx);
        document.getElementById("tl-start").textContent = frames[0].short_label;
        document.getElementById("tl-end").textContent = frames[frames.length - 1].short_label;
      } else {
        document.getElementById("pit-summary").textContent = "暂无归档时间切片";
        document.getElementById("tl-dots").innerHTML = "";
      }

      renderBriefing();
      renderGraph();
      renderInspector();
      renderTable();
      renderBottom();
    }

    function clientToSvg(clientX, clientY) {
      const svg = document.getElementById("node-map");
      let sx = 0, sy = 0;
      const ctm = svg.getScreenCTM();
      if (ctm && typeof DOMPoint !== "undefined") {
        const pt = new DOMPoint(clientX, clientY).matrixTransform(ctm.inverse());
        sx = pt.x; sy = pt.y;
      } else {
        const rect = svg.getBoundingClientRect();
        sx = ((clientX - rect.left) / Math.max(1, rect.width)) * 1360;
        sy = -44 + ((clientY - rect.top) / Math.max(1, rect.height)) * 806;
      }
      return { sx, sy, wx: (sx - state.view.x) / state.view.k, wy: (sy - state.view.y) / state.view.k };
    }

    function bindMapInteractions() {
      const svg = document.getElementById("node-map");
      svg.addEventListener("pointerdown", e => {
        if (e.button !== 0) return;
        const nodeG = e.target.closest(".node-g");
        const pt = clientToSvg(e.clientX, e.clientY);
        document.getElementById("hover-card").classList.remove("show");
        if (nodeG) {
          const nid = nodeG.getAttribute("data-nid");
          const p = state.pos[nid];
          state.drag = { type: "node", nid, nodeG, startClientX: e.clientX, startClientY: e.clientY, offX: p.x - pt.wx, offY: p.y - pt.wy, moved: false };
          nodeG.classList.add("dragging");
          svg.setPointerCapture(e.pointerId);
        } else {
          state.drag = { type: "pan", startClientX: e.clientX, startClientY: e.clientY, startVx: state.view.x, startVy: state.view.y, startSx: pt.sx, startSy: pt.sy, moved: false };
          svg.classList.add("panning");
          svg.setPointerCapture(e.pointerId);
        }
      });

      svg.addEventListener("pointermove", e => {
        if (!state.drag) return;
        if (Math.hypot(e.clientX - state.drag.startClientX, e.clientY - state.drag.startClientY) > 5) state.drag.moved = true;
        const pt = clientToSvg(e.clientX, e.clientY);
        if (state.drag.type === "node" && state.drag.moved) {
          const nx = Math.max(40, Math.min(1320, pt.wx + state.drag.offX));
          const ny = Math.max(52, Math.min(648, pt.wy + state.drag.offY));
          state.pos[state.drag.nid] = { x: nx, y: ny };
          state.drag.nodeG.setAttribute("transform", `translate(${nx.toFixed(1)}, ${ny.toFixed(1)})`);
          updateEdgeGeometry();
        } else if (state.drag.type === "pan" && state.drag.moved) {
          state.view.x = state.drag.startVx + (pt.sx - state.drag.startSx);
          state.view.y = state.drag.startVy + (pt.sy - state.drag.startSy);
          applyViewportTransform();
        }
      });

      const finish = e => {
        if (!state.drag) return;
        const d = state.drag;
        state.drag = null;
        svg.classList.remove("panning");
        if (d.nodeG) d.nodeG.classList.remove("dragging");
        try { svg.releasePointerCapture(e.pointerId); } catch (_) {}
        if (!d.moved) {
          if (d.type === "node") selectNode(state.selectedId === d.nid ? null : d.nid);
          else if (d.type === "pan" && state.selectedId) selectNode(null);
        }
      };
      svg.addEventListener("pointerup", finish);
      svg.addEventListener("pointercancel", finish);

      svg.addEventListener("wheel", e => {
        e.preventDefault();
        const factor = e.deltaY < 0 ? 1.1 : 0.91;
        const pt = clientToSvg(e.clientX, e.clientY);
        const nk = Math.max(0.55, Math.min(2.4, state.view.k * factor));
        state.view.x = pt.sx - pt.wx * nk;
        state.view.y = pt.sy - pt.wy * nk;
        state.view.k = nk;
        applyViewportTransform();
      }, { passive: false });

      svg.addEventListener("dblclick", e => { if (!e.target.closest(".node-g")) resetView(); });
      document.addEventListener("click", e => {
        if (state.chainMenuOpen && !e.target.closest("#dock-wrap")) {
          state.chainMenuOpen = false;
          renderViewDock();
        }
      });
      document.addEventListener("keydown", e => {
        if (e.key === "Escape") {
          if (state.chainMenuOpen) { state.chainMenuOpen = false; renderViewDock(); }
          else if (state.selectedId) selectNode(null);
        }
      });
    }

    function stopPlay() { state.playing = false; if (state.timer) { clearInterval(state.timer); state.timer = null; } }
    function switchView(i) { stopPlay(); state.chainMenuOpen = false; state.viewIdx = i; initView(); renderAll(); }
    function toggleChainMenu(ev) {
      if (ev) ev.stopPropagation();
      state.chainMenuOpen = !state.chainMenuOpen;
      renderViewDock();
      if (state.chainMenuOpen) {
        const inp = document.getElementById("cp-search-input");
        if (inp) setTimeout(() => inp.focus(), 20);
      }
    }
    function selectChainFromMenu(i) { state.chainMenuOpen = false; switchView(i); }
    function setChainCatFilter(cid) { state.chainCatFilter = cid; renderChainPopover(); }
    function onChainMenuSearch(val) { state.chainMenuQuery = val || ""; renderChainPopover(); }
    function toggleBriefing() { state.briefingCollapsed = !state.briefingCollapsed; renderBriefing(); }
    function jumpToMacroNode(nid) {
      const macroIdx = (BUNDLE.views || []).findIndex(v => v.id === "macro_global");
      if (macroIdx >= 0 && state.viewIdx !== macroIdx) {
        switchView(macroIdx);
      }
      focusOnMap(nid);
    }
    function setGran(g) { stopPlay(); state.gran = g; state.frameIdx = Math.max(0, curFrames().length - 1); renderAll(); }
    function setWin(w) { state.win = w; renderAll(); }
    function jumpFrame(i) { const fs = curFrames(); if (!fs.length) return; state.frameIdx = Math.max(0, Math.min(i, fs.length - 1)); renderAll(); }
    function onSlider() { stopPlay(); jumpFrame(Number(document.getElementById("tl-slider").value) || 0); }
    function togglePlay() {
      const fs = curFrames();
      if (fs.length <= 1) return;
      if (state.playing) { stopPlay(); renderAll(); return; }
      state.playing = true;
      if (state.frameIdx >= fs.length - 1) state.frameIdx = 0;
      renderAll();
      state.timer = setInterval(() => {
        if (state.frameIdx >= curFrames().length - 1) { stopPlay(); renderAll(); return; }
        state.frameIdx += 1; renderAll();
      }, 1150);
    }
    function setRoute(rid) { state.routeId = rid; renderMacroLensBar(); applyGraphHighlight(); renderTable(); renderBottom(); }
    function onSearch() { state.search = document.getElementById("search-box").value; applyGraphHighlight(); renderTable(); renderBottom(); }
    function toggleOnlyActive() { state.onlyActive = !state.onlyActive; renderTable(); }
    function toggleQuiet() { state.hideQuiet = !state.hideQuiet; applyGraphHighlight(); renderTable(); }
    function toggleCompanyNoise() { state.includeCompany = !state.includeCompany; renderAll(); }
    function selectNode(nid) {
      state.selectedId = nid;
      applyGraphHighlight();
      renderInspector();
      renderTable();
    }
    function toggleRow(nid) { selectNode(state.selectedId === nid ? null : nid); }
    function focusOnMap(nid) {
      selectNode(nid);
      document.getElementById("map-shell").scrollIntoView({ behavior: "smooth", block: "center" });
    }
    function zoomBy(factor) {
      const cx = 680, cy = 340;
      const wx = (cx - state.view.x) / state.view.k, wy = (cy - state.view.y) / state.view.k;
      const nk = Math.max(0.55, Math.min(2.4, state.view.k * factor));
      state.view.x = cx - wx * nk;
      state.view.y = cy - wy * nk;
      state.view.k = nk;
      applyViewportTransform();
    }
    function resetView() { state.view = { x: 0, y: 0, k: 1 }; applyViewportTransform(); }
    function resetPositions() { state.pos = computeDefaultPositions(curView()); resetView(); renderGraph(); }
    function toggleTheme() {
      const cur = document.documentElement.getAttribute("data-theme");
      const next = cur === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try {
        localStorage.setItem("er_tracker_theme", next);
        localStorage.setItem("event_radar_theme", next);
      } catch (_) {}
    }
    function exportCsv() {
      const { view, frame, byNode } = state.comp;
      const q = v => `"${String(v == null ? "" : v).replace(/"/g, '""')}"`;
      const lines = [["时间锚点","分类","节点","影响权重","方向状态","宏观参考价/指标","最新动态"].map(q).join(",")];
      for (const n of view.nodes) {
        const st = byNode[n.id];
        if (!st || (state.hideQuiet && st.impact.score === 0)) continue;
        lines.push([frame ? frame.label : "", n.cluster, n.name, st.impact.signedLabel || "0", st.impact.regime, st.priceDisplay, st.events[0] ? st.events[0].summary : ""].map(q).join(","));
      }
      const blob = new Blob(["\uFEFF" + lines.join("\n")], { type: "text/csv;charset=utf-8;" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a"); a.href = url; a.download = `event-radar-${view.id}-${frame ? frame.date : "snapshot"}.csv`;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }

    async function pollMeta() {
      if (location.protocol === "file:" || location.protocol === "about:" || location.hostname === "127.0.0.1" || location.hostname === "localhost") return;
      try {
        const res = await fetch("./meta.json?t=" + Date.now(), { cache: "no-store" });
        if (!res.ok) return;
        const meta = await res.json();
        if (meta && meta.generated_at && meta.generated_at !== BUNDLE.generated_at) {
          const b = document.getElementById("sync-badge");
          b.style.display = "inline-flex"; b.textContent = "有新数据 · 点击刷新"; b.onclick = () => location.reload();
        }
      } catch (_) {}
    }
    try {
      const saved = localStorage.getItem("event_radar_theme") || localStorage.getItem("er_tracker_theme");
      if (saved === "light" || saved === "dark") document.documentElement.setAttribute("data-theme", saved);
    } catch (_) {}

    let reqNode = "";
    try {
      const params = new URLSearchParams(window.location.search);
      const reqView = params.get("view");
      reqNode = params.get("node") || "";
      if (reqView) {
        const hitIdx = (BUNDLE.views || []).findIndex(v => v.id === reqView);
        if (hitIdx >= 0) state.viewIdx = hitIdx;
      }
    } catch (_) {}

    initView();
    bindMapInteractions();
    renderAll();
    if (reqNode && state.comp && state.comp.byNode && state.comp.byNode[reqNode]) {
      selectNode(reqNode);
    }
    setInterval(pollMeta, 180000);
  </script>
</body>
</html>
"""


def _build_tracker_market_moods(store: JsonlArchiveStore) -> dict[str, dict[str, Any]]:
    """Compute per-market (Global / CN A-share / US) macro mood bars synced 1:1 with index.html."""
    from event_radar.dual_market import (
        _aggregate_gauge,
        _event_card_dict,
        _is_cn_macro_event,
        _is_global_macro_event,
        _is_us_macro_event,
        _score_single_event,
    )
    from event_radar.provenance import (
        is_non_financial_local_incident,
        is_non_market_entertainment_noise,
    )
    from event_radar.sentiment import load_sentiment_rules
    from event_radar.sessions import build_session_window_spec, filter_pairs_for_window

    dates = store.list_dates("l0")
    if not dates:
        return {}
    latest_date = sorted(dates)[-1]
    lookback = sorted(dates)[-7:]
    l0_by_id: dict[str, L0Event] = {}
    for d in lookback:
        for ev in store.iter_l0(d):
            l0_by_id[ev.event_id] = ev
    l1_by_id: dict[str, L1Fact] = {}
    for d in lookback:
        for fact in store.iter_l1(d):
            l1_by_id[fact.event_id] = fact

    all_pairs = [(ev, l1_by_id.get(eid)) for eid, ev in l0_by_id.items()]
    spec = build_session_window_spec(latest_date, "rolling")
    win_pairs = filter_pairs_for_window(all_pairs, spec)

    rules = load_sentiment_rules()
    sat_cfg = rules.get("saturation") or {}
    macro_slope = float(sat_cfg.get("macro_rank_slope", 0.30))
    index_scale = float(sat_cfg.get("index_scale", 85.0))

    global_items: list[dict[str, Any]] = []
    cn_items: list[dict[str, Any]] = []
    us_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for ev, fact in win_pairs:
        if fact is None or fact.is_noise or ev.event_id in seen_ids:
            continue
        seen_ids.add(ev.event_id)
        blob = f"{fact.fact_summary} {ev.title} {ev.snippet}"
        if is_non_market_entertainment_noise(blob) or is_non_financial_local_incident(blob):
            continue
        blob_lower = blob.lower()
        bull_d, bear_d, sess_el, dec = _score_single_event(ev, fact, rules, spec.as_of_utc8, True)
        card = _event_card_dict(ev, fact, bull_d, bear_d, sess_el, dec)
        if _is_global_macro_event(ev, fact, blob_lower):
            global_items.append(card)
        if _is_cn_macro_event(ev, fact, blob_lower):
            cn_items.append(card)
        if _is_us_macro_event(ev, fact, blob_lower):
            us_items.append(card)

    def _strip(g: dict[str, Any], title: str) -> dict[str, Any]:
        return {
            "title": title,
            "sentiment_index": g["sentiment_index"],
            "bull_score": g["bull_score"],
            "bear_score": g["bear_score"],
            "net_score": g["net_score"],
            "regime": g["regime"],
            "pos_count": g["pos_count"],
            "neg_count": g["neg_count"],
            "total_count": g["total_count"],
            "unexpected_count": g["unexpected_count"],
        }

    gm = _aggregate_gauge(global_items, macro_slope, index_scale=index_scale * 1.35, is_macro=True)
    cm = _aggregate_gauge(cn_items, macro_slope * 0.85, index_scale=index_scale * 1.15, is_macro=True)
    um = _aggregate_gauge(us_items, macro_slope * 0.85, index_scale=index_scale * 1.15, is_macro=True)
    return {
        "macro_global": _strip(gm, "🌍 全球宏观总情绪条（跨市场实时冷暖）"),
        "macro_topic_cn_policy": _strip(cm, "🇨🇳 A 股专属宏观情绪条（中国货币 · 财政 · 信用 · 汇率）"),
        "macro_topic_us_liquidity": _strip(um, "🇺🇸 美股专属宏观情绪条（美联储 · 美债 · 美元 · 通胀）"),
        "macro_topic_geopolitics": _strip(gm, "🌐 全球地缘与大宗宏观情绪条（航道 · 关税 · 油气黄金）"),
        "sw_industries": _strip(cm, "🇨🇳 A 股全市场宏观情绪条（31 申万行业底座）"),
    }


def build_path_tracker(
    store: JsonlArchiveStore,
    rules_path: Path | None = None,
    max_days: int = 30,
    max_publish_lag_hours: float = 48.0,
) -> dict[str, Any]:
    """Generate standalone zero-CDN World Macro Star-Map, Macro Topic Sub-Maps (`docs/tracker.html`) & chain pages."""
    from event_radar.chain_pages import build_chain_catalog_meta, build_chain_pages
    from event_radar.storage import ReadOnlyCachedStore

    store = ReadOnlyCachedStore.wrap(store)
    quotes = load_macro_quotes_snapshot(store)
    price_history = load_price_history_snapshot(store)
    macro_ds = collect_macro_map_dataset(
        store=store,
        max_days=max_days,
        max_publish_lag_hours=max_publish_lag_hours,
        quotes=quotes,
        price_history=price_history,
        view_kind="macro",
    )

    macro_topic_datasets: list[dict[str, Any]] = []
    for tpath in discover_macro_topic_rule_files():
        tcfg = load_macro_topic_rules(tpath)
        tds = collect_macro_map_dataset(
            store=store,
            macro_cfg=tcfg,
            max_days=max_days,
            max_publish_lag_hours=max_publish_lag_hours,
            quotes=quotes,
            price_history=price_history,
            view_kind="macro_topic",
        )
        macro_topic_datasets.append(tds)

    sw_ds = collect_sw_industry_dataset(
        store=store,
        max_days=max_days,
        max_publish_lag_hours=max_publish_lag_hours,
        quotes=quotes,
    )

    rule_files = [rules_path] if rules_path else discover_tracker_rule_files()
    if not rule_files:
        rule_files = [project_root() / "rules" / "tracker_crude_oil.toml"]

    chains_payload: list[dict[str, Any]] = []
    for rpath in rule_files:
        cfg = load_tracker_rules(rpath)
        ds = collect_tracker_dataset(
            store=store,
            tracker_cfg=cfg,
            max_days=max_days,
            max_publish_lag_hours=max_publish_lag_hours,
            quotes=quotes,
        )
        chains_payload.append(ds)

    # Wire contextual specific-chain subpage links onto Macro Hub, Macro Topics & SW31 Industry nodes
    catalog_meta = build_chain_catalog_meta(chains_payload)
    by_chain_id: dict[str, dict[str, str]] = {}
    by_macro_node: dict[str, list[dict[str, str]]] = defaultdict(list)
    by_sw_sector: dict[str, list[dict[str, str]]] = defaultdict(list)
    for item in catalog_meta:
        link_ref = {
            "id": item["id"],
            "icon": item["icon"],
            "short_name": item["short_name"],
            "category": item["category"],
            "page_href": item["page_href"],
        }
        by_chain_id[item["id"]] = link_ref
        for mn in item.get("parent_macro_nodes", []):
            by_macro_node[mn].append(link_ref)
        for sec in item.get("parent_sectors", []):
            by_sw_sector[sec].append(link_ref)

    def _wire_node_chains(ds: dict[str, Any]) -> None:
        for node in ds.get("nodes", []):
            merged: list[dict[str, str]] = []
            seen_cids: set[str] = set()
            for cid in node.get("chain_ids", []):
                ref = by_chain_id.get(str(cid))
                if ref and ref["id"] not in seen_cids:
                    seen_cids.add(ref["id"])
                    merged.append(ref)
            for ref in by_macro_node.get(str(node["id"]), []):
                if ref["id"] not in seen_cids:
                    seen_cids.add(ref["id"])
                    merged.append(ref)
            node["linked_chains"] = merged

    _wire_node_chains(macro_ds)
    for tds in macro_topic_datasets:
        _wire_node_chains(tds)
    for node in sw_ds.get("nodes", []):
        node["linked_chains"] = by_sw_sector.get(str(node.get("sw_sector", "")), [])

    def _slim_view_for_bundle(
        view_ds: dict[str, Any],
        *,
        max_non_routine: int,
        max_routine: int,
    ) -> dict[str, Any]:
        """Keep bundle HTML fast across months of archive while keeping every active node's top events."""
        raw_evs = list(view_ds.get("events", []))
        if len(raw_evs) <= max_non_routine + max_routine:
            kept_evs = raw_evs
        else:
            non_routine = [e for e in raw_evs if not e.get("is_company_routine")]
            routine = [e for e in raw_evs if e.get("is_company_routine")]

            by_rank = sorted(
                non_routine,
                key=lambda e: (float(e.get("impact_weight", 0.0)), str(e.get("captured_at", ""))),
                reverse=True,
            )
            picked_ids: set[str] = set()
            picked: list[dict[str, Any]] = []
            node_quota: dict[str, int] = defaultdict(int)
            for ev in by_rank:
                eid = str(ev.get("event_id", ""))
                if eid in picked_ids:
                    continue
                m_nodes = ev.get("matched_nodes") or []
                if any(node_quota[nid] < 6 for nid in m_nodes):
                    picked.append(ev)
                    picked_ids.add(eid)
                    for nid in m_nodes:
                        node_quota[nid] += 1
                    if len(picked) >= max_non_routine:
                        break
            if len(picked) < max_non_routine:
                by_time = sorted(non_routine, key=lambda e: str(e.get("captured_at", "")), reverse=True)
                for ev in by_time:
                    eid = str(ev.get("event_id", ""))
                    if eid in picked_ids:
                        continue
                    picked.append(ev)
                    picked_ids.add(eid)
                    if len(picked) >= max_non_routine:
                        break
            routine_kept = sorted(
                routine,
                key=lambda e: (float(e.get("impact_weight", 0.0)), str(e.get("captured_at", ""))),
                reverse=True,
            )[:max_routine]
            kept_evs = sorted(
                [*picked, *routine_kept],
                key=lambda e: str(e.get("captured_at", "")),
                reverse=True,
            )

        slim_evs: list[dict[str, Any]] = []
        for ev in kept_evs:
            se = dict(ev)
            if se.get("title") and se.get("summary") and se["title"] == se["summary"]:
                se.pop("title", None)
            slim_evs.append(se)

        slim_ds = dict(view_ds)
        slim_ds["events"] = slim_evs
        if view_ds.get("kind") == "chain":
            # tracker.html derives neighbours from `edges` itself; full neighbour lists live on chain subpages.
            slim_ds["nodes"] = [
                {k: v for k, v in n.items() if k != "neighbors"} for n in view_ds.get("nodes", [])
            ]
        return slim_ds

    slim_views_payload = [
        _slim_view_for_bundle(macro_ds, max_non_routine=260, max_routine=0),
        *[_slim_view_for_bundle(tds, max_non_routine=160, max_routine=0) for tds in macro_topic_datasets],
        _slim_view_for_bundle(sw_ds, max_non_routine=280, max_routine=30),
        *[_slim_view_for_bundle(c, max_non_routine=100, max_routine=15) for c in chains_payload],
    ]
    generated_at = now_utc8_iso()
    market_moods = _build_tracker_market_moods(store=store)
    bundle = {
        "schema_version": "tracker-bundle-v5",
        "generated_at": generated_at,
        "default_view": "macro_global",
        "market_moods": market_moods,
        "views": slim_views_payload,
    }

    json_blob = json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html_content = _TRACKER_HTML_TEMPLATE.replace("__TRACKER_BUNDLE_DATA__", json_blob)
    store.guard.assert_clean(html_content, context="path_tracker_html")

    views_path = store.data_dir / "views" / "tracker.html"
    docs_path = store.data_dir / "docs" / "tracker.html"
    nojekyll_path = store.data_dir / "docs" / ".nojekyll"

    for target in (views_path, docs_path):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(html_content, encoding="utf-8")
    nojekyll_path.parent.mkdir(parents=True, exist_ok=True)
    if not nojekyll_path.exists():
        nojekyll_path.write_text("", encoding="utf-8")

    chain_pages_info = build_chain_pages(
        store=store,
        chains_payload=chains_payload,
        quotes_count=len(quotes),
    )

    primary = chains_payload[0]
    return {
        "views_count": len(slim_views_payload),
        "default_view": "macro_global",
        "macro_nodes": len(macro_ds["nodes"]),
        "macro_events_count": macro_ds["stats"]["events_count"],
        "macro_topics_count": len(macro_topic_datasets),
        "macro_topic_ids": [t["id"] for t in macro_topic_datasets],
        "chains_count": len(chains_payload),
        "chain_subpages": chain_pages_info["subpages_count"],
        "chain_subpage_ids": chain_pages_info["subpage_ids"],
        "quotes_loaded": len(quotes),
        "primary_chain_id": primary["id"],
        "version": primary["version"],
        "nodes": len(primary["nodes"]),
        "edges": len(primary["edges"]),
        "events_count": primary["stats"]["events_count"],
        "macro_industry_count": primary["stats"]["macro_industry_count"],
        "company_routine_count": primary["stats"]["company_routine_count"],
        "dedup_merged": primary["stats"]["dedup_merged"],
        "daily_frames": len(primary["daily_frames"]),
        "session_frames": len(primary["session_frames"]),
        "views_tracker": str(views_path),
        "pages_tracker": str(docs_path),
        "pages_chains_index": chain_pages_info["chains_index"],
        "bytes": len(html_content.encode("utf-8")),
    }
