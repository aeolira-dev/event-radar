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
from event_radar.models import (
    L0Event,
    L1Fact,
    L2ImpulseRecord,
    now_utc8,
    now_utc8_iso,
    parse_iso_utc8,
)
from event_radar.provenance import (
    classify_source_tier,
    compute_publish_lag_minutes,
    extract_origin_publisher,
    human_source_label,
    is_non_financial_local_incident,
    is_official_policy_source,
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
from event_radar.templates import load_template as _load_template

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
    origin = extract_origin_publisher(ev.source, ev.title)
    return {
        "source_tier": classify_source_tier(ev.source),
        "source_tier_label": source_tier_label(ev.source),
        "origin_publisher": origin,
        "source_label": origin or human_source_label(ev.source),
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
    out: dict[str, Any] = {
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
    if rec.market and rec.market != "A_share":
        out["market"] = rec.market
    if rec.benchmark_symbol:
        out["benchmark_symbol"] = rec.benchmark_symbol
    if rec.pre_5d_ret_pct is not None:
        out["pre_5d_ret_pct"] = rec.pre_5d_ret_pct
    if rec.excess_t1_intraday_pct is not None:
        out["excess_t1_intraday_pct"] = rec.excess_t1_intraday_pct
    if rec.excess_t3_pct is not None:
        out["excess_t3_pct"] = rec.excess_t3_pct
    return out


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


_CN_EQUITY_KEYS = frozenset(
    {
        "CYB",
        "STAR50",
        "CSI500",
        "CSI1000",
        "CSI2000",
        "SHCOMP",
        "BANK_ETF",
        "ELEC_ETF",
        "MECH_ETF",
        "MED_ETF",
        "CHEM_IDX",
        "INFRA",
        "NEV",
        "SEMI",
    }
)
_US_EQUITY_KEYS = frozenset(
    {
        "NDX",
        "SOX",
        "US_QQQ",
        "US_IWM",
        "US_SMH",
        "US_XLK",
        "US_XLE",
        "US_XLF",
        "US_XLI",
        "US_XLV",
        "US_XLY",
        "US_XBI",
        "NVDA",
        "TSM",
        "AAPL",
        "MSFT",
        "GOOGL",
        "META",
        "AMZN",
        "AMD",
        "AVGO",
        "ASML",
        "MU",
        "SMCI",
        "TSLA",
        "VRT",
        "ORCL",
        "ANET",
    }
)


def _select_sparkline_benchmark(
    series_key: str,
    price_history: dict[str, list[dict[str, Any]]],
) -> tuple[str, str]:
    """Choose a sensible equity benchmark (CSI300 / SPY-SPX / HSI) for relative excess calculation."""
    sk = series_key.strip().upper()
    if not sk or sk in ("CSI300", "SPX", "US_SPY", "HSI"):
        return "", ""
    if sk.startswith(("ETF_", "STK_")) or sk in _CN_EQUITY_KEYS:
        if "CSI300" in price_history:
            return "CSI300", "沪深300"
    if sk in _US_EQUITY_KEYS:
        if "US_SPY" in price_history:
            return "US_SPY", "标普500"
        if "SPX" in price_history:
            return "SPX", "标普500"
    if sk == "HSTECH" and "HSI" in price_history:
        return "HSI", "恒生指数"
    return "", ""


def build_sparkline_with_meta(
    price_history: dict[str, list[dict[str, Any]]] | None,
    quote_key: str = "",
    etf_symbol: str = "",
    max_points: int = 60,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build trimmed 60-day close sparkline plus 60d range percentile and benchmark excess curve."""
    if not price_history:
        return [], {}
    series_key = ""
    bars: list[dict[str, Any]] = []
    if quote_key and quote_key in price_history:
        series_key = quote_key
        bars = price_history[quote_key]
    elif etf_symbol:
        ek = f"ETF_{etf_symbol.strip().upper()}"
        if ek in price_history:
            series_key = ek
            bars = price_history[ek]
    if not bars:
        return [], {}

    trimmed: list[dict[str, Any]] = []
    for b in bars[-max_points:]:
        c_raw = b.get("c")
        if c_raw is None:
            continue
        try:
            c_val = float(c_raw)
        except (TypeError, ValueError):
            continue
        trimmed.append({"d": str(b.get("d", "")), "c": round(c_val, 4 if c_val < 10 else 2)})
    if len(trimmed) < 2:
        return trimmed, {}

    vals = [float(b["c"]) for b in trimmed]
    first, last = vals[0], vals[-1]
    min_v, max_v = min(vals), max(vals)
    ret_pct = round(((last - first) / first) * 100.0, 2) if first > 0 else 0.0
    pos_pct = round(((last - min_v) / (max_v - min_v)) * 100.0, 1) if max_v > min_v else 50.0
    if pos_pct >= 80.0:
        pos_label = "高位区间"
    elif pos_pct >= 65.0:
        pos_label = "偏高位"
    elif pos_pct <= 20.0:
        pos_label = "低位区间"
    elif pos_pct <= 35.0:
        pos_label = "偏低位"
    else:
        pos_label = "中位区间"

    meta: dict[str, Any] = {
        "series_key": series_key,
        "ret_pct": ret_pct,
        "pos_pct": pos_pct,
        "pos_label": pos_label,
    }

    bench_key, bench_label = _select_sparkline_benchmark(series_key, price_history)
    if bench_key and bench_key in price_history:
        bench_bars = [
            (str(b.get("d", "")), float(b["c"]))
            for b in price_history[bench_key]
            if b.get("d") and b.get("c") is not None
        ]
        bench_bars.sort(key=lambda x: x[0])
        if bench_bars:
            b_dates = [x[0] for x in bench_bars]
            b_by_date = dict(bench_bars)
            # Align each trimmed trading bar with exact date or latest prior benchmark close (strict PIT)
            import bisect

            aligned_bench: list[float | None] = []
            for bar in trimmed:
                d_str = bar["d"]
                bv = b_by_date.get(d_str)
                if bv is None and d_str:
                    idx = bisect.bisect_right(b_dates, d_str) - 1
                    if idx >= 0:
                        bv = bench_bars[idx][1]
                aligned_bench.append(bv)

            valid_pairs = [
                (i, vals[i], aligned_bench[i])
                for i in range(len(trimmed))
                if aligned_bench[i] is not None and aligned_bench[i] > 0 and vals[i] > 0
            ]
            if len(valid_pairs) >= 6:
                _, c0, b0 = valid_pairs[0]
                _, c_end, b_end = valid_pairs[-1]
                bench_ret = ((b_end - b0) / b0) * 100.0
                excess_pct = round(ret_pct - bench_ret, 2)
                rel_series: list[float | None] = []
                for i in range(len(trimmed)):
                    bv = aligned_bench[i]
                    if bv is not None and bv > 0 and c0 > 0 and b0 > 0:
                        rel_series.append(round(100.0 * (vals[i] / c0) / (bv / b0), 2))
                    else:
                        rel_series.append(None)
                meta["bench_key"] = bench_key
                meta["bench_label"] = bench_label
                meta["bench_ret_pct"] = round(bench_ret, 2)
                meta["excess_pct"] = excess_pct
                meta["rel_series"] = rel_series

    return trimmed, meta


def _build_sparkline(
    price_history: dict[str, list[dict[str, Any]]] | None,
    quote_key: str = "",
    etf_symbol: str = "",
    max_points: int = 60,
) -> list[dict[str, Any]]:
    bars, _ = build_sparkline_with_meta(
        price_history,
        quote_key=quote_key,
        etf_symbol=etf_symbol,
        max_points=max_points,
    )
    return bars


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
        spark, spark_meta = build_sparkline_with_meta(
            hist_map,
            quote_key=q_key,
            etf_symbol=etf_sym,
            max_points=60,
        )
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
            "sparkline_meta": spark_meta,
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
        eff_max_lag = 168.0 if is_official_policy_source(ev.source) else max_publish_lag_hours
        if eff_max_lag > 0 and publish_lag_hours(ev) > eff_max_lag:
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
    price_history: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Build 31-industry constellation synced 1:1 with Sentiment v2 (`docs/index.html`)."""
    smap = sector_map or SectorMap.load()
    quotes_map = quotes if quotes is not None else load_macro_quotes_snapshot(store)
    hist_map = price_history if price_history is not None else load_price_history_snapshot(store)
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

    macro_spark, macro_spark_meta = build_sparkline_with_meta(
        hist_map,
        quote_key="CSI300",
        etf_symbol="510300.SH",
        max_points=60,
    )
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
            "sparkline": macro_spark,
            "sparkline_meta": macro_spark_meta,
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
        sec_spark, sec_spark_meta = build_sparkline_with_meta(
            hist_map,
            etf_symbol=sec_def.etf_symbol,
            max_points=60,
        )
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
            "sparkline": sec_spark,
            "sparkline_meta": sec_spark_meta,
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

    # 1:1 Sync with Sentiment v2 (continuous live checkpoint on latest archive date)
    from event_radar.sentiment import load_sentiment_rules
    from event_radar.sessions import (
        build_continuous_checkpoint_spec,
        resolve_continuous_lookback_days,
    )

    rules = load_sentiment_rules()
    lookback_days = resolve_continuous_lookback_days(rules)
    latest_cap_dt = max((parse_iso_utc8(ev.captured_at) for ev in l0_list), default=None)
    sync_spec = build_continuous_checkpoint_spec(
        date_str=date_to,
        checkpoint="rolling",
        lookback_days=lookback_days,
        live_now_utc8=now_utc8(),
        latest_captured_utc8=latest_cap_dt,
    )
    sentiment_pairs = [(ev, l1_by_id.get(ev.event_id)) for ev in l0_list]
    snap = compute_market_sentiment(
        pairs=sentiment_pairs,
        date_str=date_to,
        window="rolling",
        sector_map=smap,
        as_of_utc8=sync_spec.as_of_utc8,
        apply_decay=sync_spec.apply_decay,
        target_session_label=sync_spec.target_session_label,
    )
    synced_active = 0
    for row in snap.sectors:
        target_node = node_by_sec.get(row.sector)
        if target_node is not None:
            target_node["sentiment_sync"] = {
                "bull": round(row.bull_score, 1),
                "bear": round(row.bear_score, 1),
                "net": round(row.net_score, 1),
                "sentiment_index": round(row.sentiment_index, 1),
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
        eff_max_lag = 168.0 if is_official_policy_source(ev.source) else max_publish_lag_hours
        if eff_max_lag > 0 and publish_lag_hours(ev) > eff_max_lag:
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
    price_history: dict[str, list[dict[str, Any]]] | None = None,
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
    hist_map = price_history if price_history is not None else load_price_history_snapshot(store)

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
        sym_up = str(n.get("symbol", "")).strip().upper()
        if not q_key and sym_up and sym_up in hist_map:
            q_key = sym_up
        etf_sym = str(n.get("etf_symbol", ""))
        etf_nm, etf_proxy = resolve_etf_info(etf_sym)
        live_q = _resolve_live_quote(quotes_map, quote_key=q_key, etf_symbol=etf_sym)
        spark, spark_meta = build_sparkline_with_meta(
            hist_map,
            quote_key=q_key,
            etf_symbol=etf_sym,
            max_points=60,
        )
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
            "quote_label": str(n.get("symbol", "") or q_key or etf_nm),
            "live_quote": live_q,
            "sparkline": spark,
            "sparkline_meta": spark_meta,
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
    best_l2: dict[tuple[str, str], L2ImpulseRecord] = {}
    for rec in store.iter_l2(date_from=date_from, date_to=date_to):
        if rec.has_weekend_t1():
            continue
        k_l2 = (rec.event_id, rec.target_symbol)
        prev_l2 = best_l2.get(k_l2)
        if prev_l2 is None or rec.dedup_rank() > prev_l2.dedup_rank():
            best_l2[k_l2] = rec
    l2_by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in best_l2.values():
        l2_by_id[rec.event_id].append(_serialize_l2(rec))

    scanned = 0
    stale_skipped = 0
    candidates: list[dict[str, Any]] = []

    for ev in l0_list:
        fact = l1_by_id.get(ev.event_id)
        if fact is None or fact.is_noise:
            continue
        scanned += 1
        eff_max_lag = 168.0 if is_official_policy_source(ev.source) else max_publish_lag_hours
        if eff_max_lag > 0:
            lag_h = publish_lag_hours(ev)
            if lag_h > eff_max_lag:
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


_TRACKER_HTML_TEMPLATE = _load_template("tracker.html")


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
    from event_radar.sessions import (
        build_continuous_checkpoint_spec,
        filter_pairs_for_window,
        resolve_continuous_lookback_days,
    )

    dates = store.list_dates("l0")
    if not dates:
        return {}
    rules = load_sentiment_rules()
    lookback_days = resolve_continuous_lookback_days(rules)
    sorted_dates = sorted(dates)
    latest_date = sorted_dates[-1]
    lookback = sorted_dates[-lookback_days:]
    l0_by_id: dict[str, L0Event] = {}
    for d in lookback:
        for ev in store.iter_l0(d):
            l0_by_id[ev.event_id] = ev
    l1_by_id: dict[str, L1Fact] = {}
    for d in lookback:
        for fact in store.iter_l1(d):
            l1_by_id[fact.event_id] = fact

    all_pairs = [(ev, l1_by_id.get(eid)) for eid, ev in l0_by_id.items()]
    latest_cap_dt = max((parse_iso_utc8(ev.captured_at) for ev in l0_by_id.values()), default=None)
    spec = build_continuous_checkpoint_spec(
        latest_date,
        "rolling",
        lookback_days=lookback_days,
        live_now_utc8=now_utc8(),
        latest_captured_utc8=latest_cap_dt,
    )
    win_pairs = filter_pairs_for_window(all_pairs, spec)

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
        price_history=price_history,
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
            price_history=price_history,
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
            se.pop("l2", None)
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
