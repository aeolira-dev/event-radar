"""L1 real-time objective fact extraction (OpenAI-compatible API + deterministic l1.v2 rule fallback)."""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from event_radar.config import SectorMap, load_toml, normalize_ashare_code, project_root
from event_radar.models import (
    FACT_SUMMARY_MAX_LEN,
    L1_SCHEMA_VERSION,
    L0Event,
    L1Fact,
    now_utc8_iso,
    truncate_snippet,
)
from event_radar.sources.structured import STRUCT_METADATA_KEY, build_structured_l1
from event_radar.supply_chain import analyze_supply_chain_context

logger = logging.getLogger(__name__)

LlmHttpPostFn = Callable[[str, dict[str, str], bytes, int], bytes]

# Matches explicit A-share stock codes with exchange suffix or parenthesized stock context
_EXPLICIT_CODE_RE = re.compile(
    r"(?:(?P<suffixed>\b[036]\d{5}\.(?:SH|SZ|BJ)\b)"
    r"|[（(](?P<paren>(?:688|600|601|603|605|000|001|002|003|300|301)\d{3})(?:\.(?:SH|SZ|BJ))?[）)])",
    re.IGNORECASE,
)

# Objective numeric patterns with units (strictly extracted from source text)
_KEY_NUMBER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\d+(?:\.\d+)?\s*(?:万亿|亿元|万元|千万|百万|亿美元|万美元|亿港元|亿欧元|万台|万辆|万片|万颗|GW|MW|GWh|MWh|万吨)"
    ),
    re.compile(
        r"(?:同比|环比)?(?:增长|上涨|下降|下滑|减少|提升|增幅|跌幅|预增|预降)?\s*[+-]?\d+(?:\.\d+)?%"
    ),
    re.compile(
        r"(?:\$|USD\s*|€)\d+(?:\.\d+)?\s*(?:trillion|billion|million|[TBMK]\b)",
        re.IGNORECASE,
    ),
    re.compile(r"\d+(?:\.\d+)?\s*倍"),
)


def _default_llm_post(url: str, headers: dict[str, str], body: bytes, timeout_sec: int) -> bytes:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return resp.read()


class RuleFallbackExtractor:
    """Deterministic l1.v2 objective fact extractor driven by rules/l1_fallback_rules.toml."""

    def __init__(
        self,
        rules_path: Path | None = None,
        sector_map: SectorMap | None = None,
    ) -> None:
        target = rules_path or (project_root() / "rules" / "l1_fallback_rules.toml")
        self.rules = load_toml(target)
        self.sector_map = sector_map or SectorMap.load()
        self.model_version = str(self.rules.get("version", "rule-fallback-v2"))
        self.schema_version = str(self.rules.get("schema_version", L1_SCHEMA_VERSION))

        noise_cfg = self.rules.get("noise", {})
        self.min_title_len = int(noise_cfg.get("min_title_length", 6))
        self.noise_title_res = [re.compile(p, re.IGNORECASE) for p in noise_cfg.get("title_patterns", [])]
        self.pure_price_res = [re.compile(p, re.IGNORECASE) for p in noise_cfg.get("pure_price_patterns", [])]

        et_cfg = self.rules.get("event_types", {})
        self.event_priority: list[str] = list(et_cfg.get("priority", []))
        raw_et_patterns = et_cfg.get("patterns", {})
        self.event_type_res: dict[str, list[re.Pattern[str]]] = {
            et: [re.compile(p, re.IGNORECASE) for p in raw_et_patterns.get(et, [])]
            for et in self.event_priority
        }

        unexp_cfg = self.rules.get("unexpected", {})
        self.scheduled_res = [re.compile(p, re.IGNORECASE) for p in unexp_cfg.get("scheduled_patterns", [])]
        self.sudden_res = [re.compile(p, re.IGNORECASE) for p in unexp_cfg.get("sudden_patterns", [])]
        self.default_sudden_types = set(unexp_cfg.get("default_sudden_event_types", []))

        pol_cfg = self.rules.get("polarity", {})
        self.pos_res = [re.compile(p, re.IGNORECASE) for p in pol_cfg.get("positive_patterns", [])]
        self.neg_res = [re.compile(p, re.IGNORECASE) for p in pol_cfg.get("negative_patterns", [])]

        conf_cfg = self.rules.get("confirmation", {})
        self.official_prefixes = tuple(str(p) for p in conf_cfg.get("official_sources", []))
        self.rumor_res = [re.compile(p, re.IGNORECASE) for p in conf_cfg.get("rumor_patterns", [])]

        tags_cfg = self.rules.get("tags", {})
        self.tag_catalog: list[tuple[str, list[re.Pattern[str]]]] = [
            (str(entry["tag"]), [re.compile(p, re.IGNORECASE) for p in entry.get("patterns", [])])
            for entry in tags_cfg.get("catalog", [])
        ]

        theme_cfg = self.rules.get("theme_only_overrides", {})
        self.theme_only_res = [re.compile(p, re.IGNORECASE) for p in theme_cfg.get("patterns", [])]

        self.known_entities: list[str] = list(self.rules.get("entities", {}).get("known", []))

    def extract(
        self,
        event: L0Event,
        extra_text: str = "",
        metadata: dict[str, Any] | None = None,
        origin_market_hint: str | None = None,
    ) -> L1Fact:
        meta = metadata or {}
        combined = " ".join(part for part in (event.title, event.snippet, extra_text) if part).strip()

        event_type = self._classify_event_type(event.title, combined)
        is_noise = self._detect_noise(event.title, combined, event_type)
        is_unexpected = False if is_noise else self._detect_unexpected(combined, event_type)

        stock_codes = self._extract_stock_codes(combined, meta)
        origin_market = self._classify_origin_market(event, combined, stock_codes, origin_market_hint)
        a_share_link_level, linked_targets, sectors = self._classify_a_share_link(
            event=event,
            combined=combined,
            stock_codes=stock_codes,
            origin_market=origin_market,
        )
        entities = self._extract_entities(combined, meta)
        key_numbers = self._extract_key_numbers(combined)
        fact_polarity = self._classify_polarity(combined, event_type)
        confirmation_level = self._classify_confirmation(event.source, combined)
        impact_scope = self._classify_impact_scope(
            event_type=event_type,
            origin_market=origin_market,
            stock_codes=stock_codes,
            sectors=sectors,
            a_share_link_level=a_share_link_level,
            combined=combined,
        )
        tags = self._extract_tags(combined, sectors, event_type)
        fact_summary = truncate_snippet(event.title, FACT_SUMMARY_MAX_LEN)

        fact = L1Fact(
            event_id=event.event_id,
            extracted_at=now_utc8_iso(),
            model_version=self.model_version,
            schema_version=self.schema_version,
            is_noise=is_noise,
            event_type=event_type,
            is_unexpected=is_unexpected,
            origin_market=origin_market,
            entities=entities,
            a_share_link_level=a_share_link_level,
            linked_targets=linked_targets,
            key_numbers=key_numbers,
            fact_summary=fact_summary,
            sectors=sectors,
            tags=tags,
            fact_polarity=fact_polarity,
            confirmation_level=confirmation_level,
            impact_scope=impact_scope,
        )
        fact.validate()
        return fact

    def _classify_event_type(self, title: str, combined: str) -> str:
        if any(pat.search(combined) for pat in self.event_type_res.get("risk_negative", [])):
            return "risk_negative"
        for event_type in self.event_priority:
            if event_type == "risk_negative":
                continue
            if any(pat.search(title) for pat in self.event_type_res.get(event_type, [])):
                return event_type
        for event_type in self.event_priority:
            if event_type == "risk_negative":
                continue
            if any(pat.search(combined) for pat in self.event_type_res.get(event_type, [])):
                return event_type
        return "other"

    def _detect_noise(self, title: str, combined: str, event_type: str) -> bool:
        if len(title.strip()) < self.min_title_len:
            return True
        if any(pat.search(title) for pat in self.noise_title_res):
            return True
        if event_type == "other" and any(pat.search(combined) for pat in self.pure_price_res):
            return True
        return False

    def _detect_unexpected(self, combined: str, event_type: str) -> bool:
        hard_emergency = re.search(
            r"(立案调查|立案告知书|被留置|采取强制措施|突发|闪辞|\bbreaking\b|\bsubpoena\b|\bousted\b)",
            combined,
            re.IGNORECASE,
        )
        if hard_emergency:
            return True
        if any(pat.search(combined) for pat in self.scheduled_res):
            return False
        if any(pat.search(combined) for pat in self.sudden_res):
            return True
        return event_type in self.default_sudden_types

    def _classify_polarity(self, combined: str, event_type: str) -> str:
        if event_type == "risk_negative":
            return "negative"
        pos_hit = any(pat.search(combined) for pat in self.pos_res)
        neg_hit = any(pat.search(combined) for pat in self.neg_res)
        if pos_hit and neg_hit:
            return "mixed"
        if neg_hit:
            return "negative"
        if pos_hit or event_type in ("earnings_surprise", "major_order"):
            return "positive"
        return "neutral"

    def _classify_confirmation(self, source: str, combined: str) -> str:
        if any(pat.search(combined) for pat in self.rumor_res):
            return "rumor_or_commentary"
        if any(source.startswith(prefix) for prefix in self.official_prefixes):
            return "official"
        return "media_reported"

    def _classify_impact_scope(
        self,
        event_type: str,
        origin_market: str,
        stock_codes: list[str],
        sectors: list[str],
        a_share_link_level: str,
        combined: str = "",
    ) -> str:
        if event_type == "policy_macro" or (origin_market == "Global_macro" and not stock_codes):
            return "macro"
        if combined and not stock_codes:
            sc_ctx = analyze_supply_chain_context(combined, event_type=event_type)
            if sc_ctx.matched_entities and (
                sc_ctx.shock_category in ("cyberattack", "supply_disruption", "export_compliance", "price_hike_tight")
                or a_share_link_level == "core_supply_chain"
            ):
                return "industry"
        if (a_share_link_level == "core_supply_chain" or event_type == "industry_supply" or sectors) and not stock_codes:
            return "industry"
        return "company"

    def _extract_tags(self, combined: str, sectors: list[str], event_type: str) -> list[str]:
        tags: list[str] = []
        seen: set[str] = set()
        for tag, pats in self.tag_catalog:
            if any(p.search(combined) for p in pats):
                if tag not in seen:
                    seen.add(tag)
                    tags.append(tag)
            if len(tags) >= 5:
                break
        if len(tags) < 2:
            for sec in sectors:
                if sec not in seen:
                    seen.add(sec)
                    tags.append(sec)
                if len(tags) >= 3:
                    break
        if not tags and event_type != "other":
            fallback_map = {
                "earnings_surprise": "业绩预告",
                "major_order": "重大合同",
                "product_launch": "新品发布",
                "exec_change": "高管变动",
                "policy_macro": "宏观政策",
                "risk_negative": "风险提示",
                "industry_supply": "行业供需",
            }
            if event_type in fallback_map:
                tags.append(fallback_map[event_type])
        return tags[:5]

    def _extract_stock_codes(self, text: str, meta: dict[str, Any]) -> list[str]:
        codes: list[str] = []
        seen: set[str] = set()

        meta_code = str(meta.get("stock_code") or "").strip()
        if meta_code:
            norm = normalize_ashare_code(meta_code)
            if norm not in seen:
                seen.add(norm)
                codes.append(norm)

        for match in _EXPLICIT_CODE_RE.finditer(text):
            raw = match.group("suffixed") or match.group("paren")
            if raw:
                norm = normalize_ashare_code(raw)
                if norm not in seen:
                    seen.add(norm)
                    codes.append(norm)
        return codes

    def _classify_origin_market(
        self,
        event: L0Event,
        combined: str,
        stock_codes: list[str],
        hint: str | None,
    ) -> str:
        if event.source.startswith(("cninfo:", "tushare:")) or stock_codes:
            return "A_share"
        if hint in ("A_share", "US_tech", "Global_macro"):
            if hint == "US_tech" and re.search(
                r"(\bfederal reserve\b|\bfomc\b|\btariffs?\b|\bpayrolls\b|美联储|加征关税)",
                combined,
                re.IGNORECASE,
            ):
                return "Global_macro"
            return hint
        if event.lang.lower().startswith("zh"):
            if re.search(r"(美联储|欧央行|非农|美国CPI|中东局势|OPEC)", combined, re.IGNORECASE):
                return "Global_macro"
            return "A_share"
        if re.search(r"(\bfed\b|\bfomc\b|\btariff\b|\binflation\b|\bgdp\b|\bsanctions\b)", combined, re.IGNORECASE):
            return "Global_macro"
        return "US_tech"

    def _classify_a_share_link(
        self,
        event: L0Event,
        combined: str,
        stock_codes: list[str],
        origin_market: str,
    ) -> tuple[str, list[str], list[str]]:
        # 1. Explicit A-share listed company filings or explicit A-share stock codes:
        #    Prefer official Shenwan 2021 L1 stock lookup to prevent underwriter/keyword mislabeling!
        if event.source.startswith("cninfo:") or stock_codes:
            mapped_from_code = _dedupe_list(
                [
                    sec
                    for code in stock_codes
                    if (sec := self.sector_map.lookup_stock_sector(code))
                ]
            )
            if mapped_from_code:
                targets = _dedupe_list([*stock_codes, *mapped_from_code])
                return "direct_company", targets, mapped_from_code
            direct_sectors, supply_sectors, _excluded = self.sector_map.match_text(combined)
            matched_sectors = _dedupe_list([*direct_sectors, *supply_sectors])
            targets = _dedupe_list([*stock_codes, *matched_sectors])
            return "direct_company", targets, matched_sectors

        direct_sectors, supply_sectors, sector_excluded = self.sector_map.match_text(combined)
        theme_override = any(pat.search(combined) for pat in self.theme_only_res)
        matched_sectors = _dedupe_list([*direct_sectors, *supply_sectors])

        # 2. Explicit overseas pure entertainment/consumer theme-only overrides (e.g. GTA 6)
        if theme_override or (sector_excluded and not matched_sectors):
            return "theme_only", [], []

        # 2.5 Global / Taiwan supply-chain entity penetration (e.g. Hon Hai/Foxconn -> 601138.SH + 电子/计算机)
        sc_ctx = analyze_supply_chain_context(combined)
        extra_codes: list[str] = []
        if sc_ctx.matched_entities:
            for sec in sc_ctx.inferred_sectors:
                if sec not in matched_sectors:
                    matched_sectors.append(sec)
            # Parent-subsidiary direct equity link for Foxconn/Hon Hai -> 601138.SH
            if any(e.id == "foxconn" for e in sc_ctx.matched_entities):
                extra_codes.append("601138.SH")

        # 3. Matched curated domestic sector or global core supply chain anchors
        if matched_sectors:
            targets = _dedupe_list([*extra_codes, *matched_sectors])
            return "core_supply_chain", targets, matched_sectors

        if origin_market == "A_share":
            return "theme_only", [], []
        return "theme_only", [], []

    def _extract_entities(self, text: str, meta: dict[str, Any]) -> list[str]:
        entities: list[str] = []
        seen_lower: set[str] = set()

        def _add(name: str) -> None:
            cleaned = name.strip()
            if not cleaned:
                return
            key = cleaned.lower()
            if key not in seen_lower:
                seen_lower.add(key)
                entities.append(cleaned)

        stock_name = str(meta.get("stock_name") or "").strip()
        if stock_name:
            _add(stock_name)

        lower_text = text.lower()
        for candidate in self.known_entities:
            cand_lower = candidate.lower()
            if all(ord(ch) < 128 for ch in cand_lower):
                if re.search(rf"(?<![a-z0-9]){re.escape(cand_lower)}(?![a-z0-9])", lower_text):
                    _add(candidate)
            elif cand_lower in lower_text:
                _add(candidate)
        return entities[:10]

    def _extract_key_numbers(self, text: str) -> list[str]:
        numbers: list[str] = []
        seen: set[str] = set()
        for pat in _KEY_NUMBER_PATTERNS:
            for match in pat.finditer(text):
                val = re.sub(r"\s+", "", match.group(0)).strip()
                if val and val not in seen:
                    seen.add(val)
                    numbers.append(val)
        return numbers[:8]


def _dedupe_list(items: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


_PROVIDER_ERROR_BANNER_RE = re.compile(r"^【[^】]{1,24}】\s*err\.", re.IGNORECASE)
_AUTO_MODEL_CACHE: dict[str, str] = {}


def is_provider_error_banner(text: str) -> bool:
    """Detect non-JSON proxy/provider error banners returned inside HTTP 200 chat completion content."""
    s = (text or "").lstrip()
    return bool(_PROVIDER_ERROR_BANNER_RE.match(s))


def resolve_auto_model(base_url: str, api_key: str, *, timeout_sec: int = 8) -> str:
    """When model='auto', query OpenAI-compatible GET /models and pick the first available model ID."""
    cache_key = base_url.rstrip("/")
    if cache_key in _AUTO_MODEL_CACHE:
        return _AUTO_MODEL_CACHE[cache_key]
    url = f"{cache_key}/models"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {api_key}", "User-Agent": "event-radar/0.1"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        entries = data.get("data") or []
        ids = [str(m.get("id") or "").strip() for m in entries if isinstance(m, dict) and m.get("id")]
        if not ids:
            _AUTO_MODEL_CACHE[cache_key] = ""
            return ""
        # Prefer fast, cost-effective general models when multiple are available
        for pref in ("deepseek-chat", "deepseek-flash", "gpt-4o-mini", "gpt-4.1-mini", "gemini-2.5-flash"):
            for mid in ids:
                if pref in mid.lower():
                    _AUTO_MODEL_CACHE[cache_key] = mid
                    return mid
        _AUTO_MODEL_CACHE[cache_key] = ids[0]
        return ids[0]
    except Exception:  # noqa: BLE001
        _AUTO_MODEL_CACHE[cache_key] = ""
        return ""


@dataclass(frozen=True, slots=True)
class LlmEndpoint:
    name: str
    base_url: str
    api_key: str
    model: str
    reasoning_effort: str = ""
    timeout_sec: int = 35


@dataclass(slots=True)
class LlmConfig:
    base_url: str
    api_key: str
    model: str
    reasoning_effort: str = "low"
    timeout_sec: int = 35
    max_items_per_run: int = 100
    concurrency: int = 6
    batch_size: int = 6
    priority_base_url: str = ""
    priority_api_key: str = ""
    priority_model: str = ""
    priority_reasoning_effort: str = "low"
    fallback_base_url: str = ""
    fallback_api_key: str = ""
    fallback_model: str = ""
    fallback_reasoning_effort: str = "none"

    @property
    def has_priority(self) -> bool:
        return bool(
            self.priority_base_url.strip()
            and self.priority_api_key.strip()
            and self.priority_model.strip()
        )

    @property
    def has_primary(self) -> bool:
        return bool(self.base_url.strip() and self.api_key.strip() and self.model.strip())

    @property
    def is_enabled(self) -> bool:
        return self.has_priority or self.has_primary or self.has_fallback

    @property
    def has_fallback(self) -> bool:
        return bool(
            self.fallback_base_url.strip()
            and self.fallback_api_key.strip()
            and self.fallback_model.strip()
        )

    @property
    def active_model(self) -> str:
        if self.has_priority:
            return self.priority_model.strip()
        if self.has_primary:
            return self.model.strip()
        if self.has_fallback:
            return self.fallback_model.strip()
        return "rule-fallback-v2"

    def iter_endpoints(self) -> Iterator[LlmEndpoint]:
        """Yield ordered active endpoints lazily: priority (optional) -> primary -> fallback."""
        if self.has_priority:
            pm = self.priority_model.strip()
            if pm.lower() == "auto":
                pm = resolve_auto_model(self.priority_base_url.strip(), self.priority_api_key.strip())
            if pm:
                yield LlmEndpoint(
                    name="priority",
                    base_url=self.priority_base_url.strip(),
                    api_key=self.priority_api_key.strip(),
                    model=pm,
                    reasoning_effort=self.priority_reasoning_effort.strip().lower(),
                    timeout_sec=self.timeout_sec,
                )
        if self.has_primary:
            m = self.model.strip()
            if m.lower() == "auto":
                m = resolve_auto_model(self.base_url.strip(), self.api_key.strip())
            if m:
                yield LlmEndpoint(
                    name="primary",
                    base_url=self.base_url.strip(),
                    api_key=self.api_key.strip(),
                    model=m,
                    reasoning_effort=self.reasoning_effort.strip().lower(),
                    timeout_sec=self.timeout_sec,
                )
        if self.has_fallback:
            fm = self.fallback_model.strip()
            if fm.lower() == "auto":
                fm = resolve_auto_model(self.fallback_base_url.strip(), self.fallback_api_key.strip())
            if fm:
                yield LlmEndpoint(
                    name="fallback",
                    base_url=self.fallback_base_url.strip(),
                    api_key=self.fallback_api_key.strip(),
                    model=fm,
                    reasoning_effort=self.fallback_reasoning_effort.strip().lower(),
                    timeout_sec=self.timeout_sec,
                )

    @classmethod
    def from_env(cls) -> LlmConfig:
        raw_conc = int(os.environ.get("LLM_CONCURRENCY", "6"))
        raw_batch = int(os.environ.get("LLM_BATCH_SIZE", "6"))
        return cls(
            base_url=os.environ.get("LLM_BASE_URL", "https://api.deepseek.com/v1").strip(),
            api_key=os.environ.get("LLM_API_KEY", "").strip(),
            model=os.environ.get("LLM_MODEL", "deepseek-flash").strip(),
            reasoning_effort=os.environ.get("LLM_REASONING_EFFORT", "low").strip().lower(),
            timeout_sec=int(os.environ.get("LLM_TIMEOUT_SEC", "35")),
            max_items_per_run=int(os.environ.get("LLM_MAX_ITEMS_PER_RUN", "100")),
            concurrency=max(1, min(16, raw_conc)),
            batch_size=max(1, min(12, raw_batch)),
            priority_base_url=os.environ.get("LLM_PRIORITY_BASE_URL", "").strip(),
            priority_api_key=os.environ.get("LLM_PRIORITY_API_KEY", "").strip(),
            priority_model=os.environ.get("LLM_PRIORITY_MODEL", "").strip(),
            priority_reasoning_effort=os.environ.get("LLM_PRIORITY_REASONING_EFFORT", "low").strip().lower(),
            fallback_base_url=os.environ.get("LLM_FALLBACK_BASE_URL", "").strip(),
            fallback_api_key=os.environ.get("LLM_FALLBACK_API_KEY", "").strip(),
            fallback_model=os.environ.get("LLM_FALLBACK_MODEL", "").strip(),
            fallback_reasoning_effort=os.environ.get("LLM_FALLBACK_REASONING_EFFORT", "none").strip().lower(),
        )


_EXPLICIT_TARGET_CODE_RE = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$", re.IGNORECASE)


class L1Extractor:
    """Real-time L1 objective fact extractor using OpenAI-compatible HTTP API with rule fallback."""

    def __init__(
        self,
        llm_config: LlmConfig | None = None,
        fallback: RuleFallbackExtractor | None = None,
        http_post: LlmHttpPostFn | None = None,
    ) -> None:
        import threading

        self.llm_config = llm_config or LlmConfig.from_env()
        self.fallback = fallback or RuleFallbackExtractor()
        self.http_post = http_post or _default_llm_post
        self._llm_calls_used = 0
        self._lock = threading.Lock()

    def extract_one(
        self,
        event: L0Event,
        extra_text: str = "",
        metadata: dict[str, Any] | None = None,
        origin_market_hint: str | None = None,
    ) -> L1Fact:
        # Structured numeric sources: deterministic struct-v1 L1, zero LLM spend, exact numbers
        if metadata and isinstance(metadata.get(STRUCT_METADATA_KEY), dict):
            return build_structured_l1(
                event=event,
                payload=metadata[STRUCT_METADATA_KEY],
                sector_map=self.fallback.sector_map,
                schema_version=self.fallback.schema_version,
            )

        # Fast deterministic pre-check first; skip LLM spend on obvious noise
        rule_fact = self.fallback.extract(
            event=event,
            extra_text=extra_text,
            metadata=metadata,
            origin_market_hint=origin_market_hint,
        )
        if rule_fact.is_noise:
            return rule_fact

        if not self.llm_config.is_enabled:
            return rule_fact

        with self._lock:
            if self._llm_calls_used >= self.llm_config.max_items_per_run:
                logger.info(
                    "LLM per-run cap (%d) reached; falling back to rules",
                    self.llm_config.max_items_per_run,
                )
                return rule_fact
            self._llm_calls_used += 1

        try:
            return self._call_openai_compatible(
                event=event,
                extra_text=extra_text,
                rule_fact=rule_fact,
            )
        except Exception as exc:  # noqa: BLE001 — graceful fallback guaranteed
            logger.warning("LLM extraction failed for %s (%s); using rule fallback", event.event_id, exc)
            return rule_fact

    def extract_batch(
        self,
        items: list[tuple[L0Event, str, dict[str, Any] | None, str | None]],
    ) -> list[L1Fact]:
        """Extract L1 facts for multiple events using micro-batched concurrent LLM calls with deterministic fallback."""
        if not items:
            return []

        results: list[L1Fact | None] = [None] * len(items)
        llm_queue: list[tuple[int, L0Event, str, L1Fact]] = []

        for idx, (ev, extra_text, metadata, market_hint) in enumerate(items):
            if metadata and isinstance(metadata.get(STRUCT_METADATA_KEY), dict):
                results[idx] = build_structured_l1(
                    event=ev,
                    payload=metadata[STRUCT_METADATA_KEY],
                    sector_map=self.fallback.sector_map,
                    schema_version=self.fallback.schema_version,
                )
                continue
            rule_fact = self.fallback.extract(
                event=ev,
                extra_text=extra_text,
                metadata=metadata,
                origin_market_hint=market_hint,
            )
            if rule_fact.is_noise or not self.llm_config.is_enabled:
                results[idx] = rule_fact
                continue
            with self._lock:
                if self._llm_calls_used >= self.llm_config.max_items_per_run:
                    results[idx] = rule_fact
                    continue
                self._llm_calls_used += 1
            llm_queue.append((idx, ev, extra_text, rule_fact))

        if not llm_queue:
            return [r for r in results if r is not None]

        bsize = max(1, int(self.llm_config.batch_size))
        chunks = [llm_queue[i : i + bsize] for i in range(0, len(llm_queue), bsize)]

        def _run_chunk(chunk: list[tuple[int, L0Event, str, L1Fact]]) -> list[tuple[int, L1Fact]]:
            if len(chunk) == 1:
                idx, ev, extra_text, rule_fact = chunk[0]
                try:
                    return [(idx, self._call_openai_compatible(ev, extra_text, rule_fact=rule_fact))]
                except Exception as exc:  # noqa: BLE001
                    logger.warning("LLM extraction failed for %s (%s); using rule fallback", ev.event_id, exc)
                    return [(idx, rule_fact)]
            try:
                return self._call_openai_batch(chunk)
            except Exception as exc:  # noqa: BLE001
                logger.warning("LLM micro-batch (%d items) failed (%s); falling back per-item", len(chunk), exc)
                out: list[tuple[int, L1Fact]] = []
                for idx, ev, extra_text, rule_fact in chunk:
                    try:
                        out.append((idx, self._call_openai_compatible(ev, extra_text, rule_fact=rule_fact)))
                    except Exception:  # noqa: BLE001
                        out.append((idx, rule_fact))
                return out

        if self.llm_config.concurrency > 1 and len(chunks) > 1:
            from concurrent.futures import ThreadPoolExecutor

            workers = min(self.llm_config.concurrency, len(chunks))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for chunk_out in pool.map(_run_chunk, chunks):
                    for idx, fact in chunk_out:
                        results[idx] = fact
        else:
            for chunk in chunks:
                for idx, fact in _run_chunk(chunk):
                    results[idx] = fact

        return [r for r in results if r is not None]

    def _build_system_prompt(self, batch_mode: bool = False) -> str:
        sectors = ", ".join(self.fallback.sector_map.by_name.keys())
        output_rule = (
            '2. Return ONLY a valid JSON object of shape {"items": [ ... ]} containing one object per input event, '
            "each with event_id copied verbatim plus EXACTLY these 14 keys:\n"
            if batch_mode
            else "2. Return ONLY a valid JSON object with EXACTLY these 14 keys:\n"
        )
        try:
            from event_radar.prompts import load_prompt

            spec = load_prompt("l1_extract")
            rendered = spec.render_system({"sectors": sectors, "output_rule": output_rule})
            if rendered.strip():
                return rendered
        except Exception as exc:  # noqa: BLE001 — fallback cleanly to built-in prompt
            logger.debug("Falling back to built-in l1_extract prompt (%s)", exc)

        return (
            "You are a strictly objective financial/tech event fact extractor (schema l1.v2).\n"
            "HARD RULES:\n"
            "1. NEVER output subjective stock price predictions, buy/sell ratings, or bullish/bearish scores.\n"
            f"{output_rule}"
            "   - is_noise (boolean: true for ads, daily/morning/evening wraps, pure price-ticker chatter, "
            "retail self-media/财富号 opinion pieces, generic SEO market-research spam like IndexBox/2035 outlooks, "
            "routine IPO lottery/中签号 notices, empty diplomatic/official platitudes without concrete policy/rate/tariff changes, "
            "or non-financial local crime/entertainment trivia like GTA bans)\n"
            "   - event_type (one of: earnings_surprise, major_order, product_launch, exec_change, "
            "policy_macro, risk_negative, industry_supply, capital_action, expectation_shift, other; "
            "classify buybacks/M&A/divestitures/stake changes as capital_action, broker rating/target-price revisions as expectation_shift, "
            "product sales-volume/capacity/grid-connection breakthroughs as industry_supply; use 'other' ONLY as a strict last resort)\n"
            "   - is_unexpected (boolean: true ONLY if sudden/unscheduled; false for scheduled/pre-announced)\n"
            "   - origin_market (one of: A_share, US_tech, Global_macro)\n"
            "   - fact_summary (string in concise Chinese, <= 80 chars, purely objective 1-sentence factual summary; translate English news accurately)\n"
            f"   - sectors (array of official Shenwan 2021 Level-1 industries strictly chosen from [{sectors}]; empty [] for pure global macro/crypto/local military skirmishes without industry revenue/supply link)\n"
            "   - tags (array of 2 to 5 concise Chinese objective catalyst/theme tags, e.g. AI算力, 服务器代工, 网络安全, 订单落地, 光模块, 出口管制, 原油石化链, 涨价)\n"
            "   - fact_polarity (one of: positive, negative, mixed, neutral — objective business/industry direction of the fact itself; routine regional meetings/action plans without concrete capital/supply changes MUST be neutral)\n"
            "   - confirmation_level (one of: official, media_reported, rumor_or_commentary — e.g. 'reportedly'/传闻 MUST be rumor_or_commentary)\n"
            "   - impact_scope (one of: company, industry, macro — routine single-company board/buyback/wealth-management/related-party filings MUST be company; sector-wide supply/price/policy or major ODM/foundry shocks MUST be industry; central-bank/tariff/geopolitical/national policy MUST be macro)\n"
            "   - entities (array of company, executive, or product names explicitly mentioned)\n"
            "   - a_share_link_level (one of: direct_company, core_supply_chain, theme_only; "
            "global/Taiwan core supply-chain hubs like Hon Hai/Foxconn(鸿海/富士康->601138.SH), Quanta, Wiwynn, TSMC, ASML, SK Hynix, Micron, Vertiv, Amphenol MUST be core_supply_chain; "
            "pure overseas entertainment/consumer/local civic events without direct A-share supply link MUST be theme_only)\n"
            "   - linked_targets (array of explicit A-share stock codes like 688981.SH, 601138.SH plus matched sectors; leave [] if uncertain, NEVER fabricate)\n"
            "   - key_numbers (array of exact factual numbers with units from the text; NEVER fabricate)\n"
        )

    def _build_prompt(self, event: L0Event, extra_text: str) -> tuple[str, str]:
        system_prompt = self._build_system_prompt(batch_mode=False)
        user_prompt = (
            f"source: {event.source}\n"
            f"published_at: {event.published_at}\n"
            f"title: {event.title}\n"
            f"snippet: {event.snippet}\n"
        )
        if extra_text:
            user_prompt += f"extra_context: {extra_text[:900]}\n"
        return system_prompt, user_prompt

    def _postprocess_llm_payload(
        self,
        extracted_json: dict[str, Any],
        event: L0Event,
        extra_text: str,
        rule_fact: L1Fact | None = None,
        model_version: str | None = None,
    ) -> L1Fact:
        """Canonicalize sectors to SW2021, preserve deterministic cninfo/stock-code mappings & supply-chain anchors."""
        payload = dict(extracted_json)
        smap = self.fallback.sector_map
        combined_hint = " ".join(
            part
            for part in (event.title, event.snippet, extra_text, str(payload.get("fact_summary") or ""))
            if part
        )

        # 1. Canonicalize LLM-returned sectors strictly onto official Shenwan 2021 L1 industries
        raw_sectors = [str(s).strip() for s in (payload.get("sectors") or []) if str(s).strip()]
        sectors: list[str] = []
        for raw_sec in raw_sectors:
            for norm in smap.normalize_sector_name(raw_sec, text_hint=combined_hint):
                if norm and norm != "宏观与全市场" and norm not in sectors:
                    sectors.append(norm)

        # Preserve explicit stock codes & canonicalize non-code targets
        raw_targets = [str(t).strip() for t in (payload.get("linked_targets") or []) if str(t).strip()]
        targets: list[str] = []
        for raw_t in raw_targets:
            if _EXPLICIT_TARGET_CODE_RE.match(raw_t):
                code = normalize_ashare_code(raw_t)
                if code and code not in targets:
                    targets.append(code)
            else:
                for norm in smap.normalize_sector_name(raw_t, text_hint=combined_hint):
                    if norm and norm != "宏观与全市场" and norm not in targets:
                        targets.append(norm)

        # 2. Preserve deterministic direct-company stock codes & official sw_l1_stock_map.json sectors (e.g. cninfo)
        if rule_fact is not None and (
            event.source.startswith("cninfo:") or rule_fact.a_share_link_level == "direct_company"
        ):
            rule_codes = [
                normalize_ashare_code(t)
                for t in rule_fact.linked_targets
                if _EXPLICIT_TARGET_CODE_RE.match(str(t).strip())
            ]
            for code in rule_codes:
                if code and code not in targets:
                    targets.insert(0, code)
            if rule_codes:
                payload["a_share_link_level"] = "direct_company"
                mapped_from_code = _dedupe_list(
                    [sec for code in rule_codes if (sec := smap.lookup_stock_sector(code))]
                )
                if mapped_from_code:
                    # Official stock -> SW2021 mapping is ground truth for listed company filings
                    sectors = mapped_from_code
                elif not sectors and rule_fact.sectors:
                    sectors = list(rule_fact.sectors)
            elif event.source.startswith("cninfo:") and not sectors and rule_fact.sectors:
                sectors = list(rule_fact.sectors)

        # 3. Global supply-chain hub penetration (e.g. Hon Hai/Foxconn -> 601138.SH + core_supply_chain)
        theme_override = any(pat.search(combined_hint) for pat in self.fallback.theme_only_res)
        if not bool(payload.get("is_noise")) and not theme_override:
            sc_ctx = analyze_supply_chain_context(
                combined_hint,
                is_unexpected=bool(payload.get("is_unexpected")),
                event_type=str(payload.get("event_type") or ""),
            )
            if sc_ctx.matched_entities:
                has_foxconn = any(e.id == "foxconn" for e in sc_ctx.matched_entities)
                if payload.get("a_share_link_level") == "theme_only":
                    payload["a_share_link_level"] = "core_supply_chain"
                if not sectors or sc_ctx.is_major_supply_chain_shock or has_foxconn:
                    for sec in sc_ctx.inferred_sectors:
                        if sec not in sectors:
                            sectors.append(sec)
                if has_foxconn and "601138.SH" not in targets:
                    targets.append("601138.SH")
                if payload.get("impact_scope") == "company" and sc_ctx.shock_category in (
                    "cyberattack", "supply_disruption", "export_compliance", "price_hike_tight"
                ):
                    payload["impact_scope"] = "industry"

        payload["sectors"] = sectors
        payload["linked_targets"] = _dedupe_list([*targets, *sectors])
        payload["event_id"] = event.event_id
        payload["extracted_at"] = now_utc8_iso()
        payload["model_version"] = model_version or self.llm_config.model
        payload["schema_version"] = L1_SCHEMA_VERSION
        return L1Fact.from_dict(payload)

    def _post_chat_with_model(
        self, system_prompt: str, user_prompt: str, max_tokens: int = 2048
    ) -> tuple[dict[str, Any], str]:
        last_exc: Exception | None = None
        attempted = 0
        for ep in self.llm_config.iter_endpoints():
            attempted += 1
            url = f"{ep.base_url.rstrip('/')}/chat/completions"
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {ep.api_key}",
            }
            payload_base: dict[str, Any] = {
                "model": ep.model,
                "temperature": 0,
                "max_tokens": max_tokens,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
            variants: list[dict[str, Any]] = []
            if ep.reasoning_effort in ("none", "low", "medium", "high", "max"):
                v1 = dict(payload_base)
                v1["reasoning_effort"] = ep.reasoning_effort
                variants.append(v1)
            variants.append(payload_base)

            for vi, req_payload in enumerate(variants):
                try:
                    req_body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
                    raw_resp = self.http_post(url, headers, req_body, ep.timeout_sec)
                    parsed = json.loads(raw_resp.decode("utf-8"))
                    content = str(parsed["choices"][0]["message"]["content"] or "")
                    if is_provider_error_banner(content):
                        raise ValueError("LLM endpoint returned provider error banner")
                    return _extract_json_object(content), ep.model
                except urllib.error.HTTPError as exc:
                    last_exc = exc
                    # If provider rejects optional reasoning_effort with HTTP 400, retry once without it
                    if exc.code == 400 and vi == 0 and len(variants) > 1:
                        continue
                    logger.warning("LLM %s endpoint HTTP %s (%s); trying fallback if available", ep.name, exc.code, ep.model)
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    logger.warning("LLM %s endpoint failed (%s); trying fallback if available", ep.name, type(exc).__name__)
                    break
        if attempted == 0:
            raise RuntimeError("No active LLM endpoints available")
        assert last_exc is not None
        raise last_exc

    def _post_chat(self, system_prompt: str, user_prompt: str, max_tokens: int = 2048) -> dict[str, Any]:
        obj, _ = self._post_chat_with_model(system_prompt, user_prompt, max_tokens=max_tokens)
        return obj

    def _call_openai_compatible(
        self,
        event: L0Event,
        extra_text: str,
        rule_fact: L1Fact | None = None,
    ) -> L1Fact:
        system_prompt, user_prompt = self._build_prompt(event, extra_text)
        extracted_json, used_model = self._post_chat_with_model(system_prompt, user_prompt, max_tokens=2048)
        return self._postprocess_llm_payload(
            extracted_json, event, extra_text, rule_fact=rule_fact, model_version=used_model
        )

    def _call_openai_batch(
        self,
        chunk: list[tuple[int, L0Event, str, L1Fact]],
    ) -> list[tuple[int, L1Fact]]:
        system_prompt = self._build_system_prompt(batch_mode=True)
        batch_inputs = [
            {
                "event_id": ev.event_id,
                "source": ev.source,
                "published_at": ev.published_at,
                "title": ev.title,
                "snippet": ev.snippet,
                **({"extra_context": extra_text[:500]} if extra_text else {}),
            }
            for _idx, ev, extra_text, _rf in chunk
        ]
        user_prompt = "Extract l1.v2 JSON objects for these events:\n" + json.dumps(
            batch_inputs, ensure_ascii=False
        )
        raw_obj, used_model = self._post_chat_with_model(
            system_prompt, user_prompt, max_tokens=min(4096, 650 * len(chunk))
        )
        items_list = raw_obj.get("items")
        if not isinstance(items_list, list):
            raise ValueError("LLM batch response missing 'items' array")

        by_eid: dict[str, dict[str, Any]] = {}
        for entry in items_list:
            if isinstance(entry, dict) and entry.get("event_id"):
                by_eid[str(entry["event_id"])] = entry

        out: list[tuple[int, L1Fact]] = []
        for pos, (idx, ev, extra_text, rule_fact) in enumerate(chunk):
            entry = by_eid.get(ev.event_id)
            if entry is None and len(items_list) == len(chunk) and isinstance(items_list[pos], dict):
                entry = items_list[pos]
            if entry is None:
                out.append((idx, rule_fact))
                continue
            try:
                fact = self._postprocess_llm_payload(
                    entry, ev, extra_text, rule_fact=rule_fact, model_version=used_model
                )
                out.append((idx, fact))
            except Exception as exc:  # noqa: BLE001
                logger.warning("LLM batch item invalid for %s (%s); using rule fallback", ev.event_id, exc)
                out.append((idx, rule_fact))
        return out


def _extract_json_object(raw_content: str) -> dict[str, Any]:
    text = raw_content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("LLM response did not contain a valid JSON object")
    obj = json.loads(text[start : end + 1])
    if not isinstance(obj, dict):
        raise ValueError("LLM JSON payload must be an object")
    return obj
