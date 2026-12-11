"""L1 real-time objective fact extraction (OpenAI-compatible API + deterministic l1.v2 rule fallback)."""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.request
from collections.abc import Callable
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


@dataclass(slots=True)
class LlmConfig:
    base_url: str
    api_key: str
    model: str
    reasoning_effort: str = "low"
    timeout_sec: int = 35
    max_items_per_run: int = 100
    concurrency: int = 6

    @property
    def is_enabled(self) -> bool:
        return bool(self.base_url.strip() and self.api_key.strip() and self.model.strip())

    @classmethod
    def from_env(cls) -> LlmConfig:
        raw_conc = int(os.environ.get("LLM_CONCURRENCY", "6"))
        return cls(
            base_url=os.environ.get("LLM_BASE_URL", "https://api.deepseek.com/v1").strip(),
            api_key=os.environ.get("LLM_API_KEY", "").strip(),
            model=os.environ.get("LLM_MODEL", "deepseek-flash").strip(),
            reasoning_effort=os.environ.get("LLM_REASONING_EFFORT", "low").strip().lower(),
            timeout_sec=int(os.environ.get("LLM_TIMEOUT_SEC", "35")),
            max_items_per_run=int(os.environ.get("LLM_MAX_ITEMS_PER_RUN", "100")),
            concurrency=max(1, min(16, raw_conc)),
        )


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
            return self._call_openai_compatible(event=event, extra_text=extra_text)
        except Exception as exc:  # noqa: BLE001 — graceful fallback guaranteed
            logger.warning("LLM extraction failed for %s (%s); using rule fallback", event.event_id, exc)
            return rule_fact

    def _build_prompt(self, event: L0Event, extra_text: str) -> tuple[str, str]:
        sectors = ", ".join(self.fallback.sector_map.by_name.keys())
        system_prompt = (
            "You are a strictly objective financial/tech event fact extractor (schema l1.v2).\n"
            "HARD RULES:\n"
            "1. NEVER output subjective stock price predictions, buy/sell ratings, or bullish/bearish scores.\n"
            "2. Return ONLY a valid JSON object with EXACTLY these 14 keys:\n"
            "   - is_noise (boolean: true for ads, daily/morning/evening wraps, pure price-ticker chatter, or non-financial local crime/entertainment bans like GTA bans)\n"
            "   - event_type (one of: earnings_surprise, major_order, product_launch, exec_change, "
            "policy_macro, risk_negative, industry_supply, other)\n"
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
        user_prompt = (
            f"source: {event.source}\n"
            f"published_at: {event.published_at}\n"
            f"title: {event.title}\n"
            f"snippet: {event.snippet}\n"
        )
        if extra_text:
            user_prompt += f"extra_context: {extra_text[:900]}\n"
        return system_prompt, user_prompt

    def _call_openai_compatible(self, event: L0Event, extra_text: str) -> L1Fact:
        system_prompt, user_prompt = self._build_prompt(event, extra_text)
        endpoint = f"{self.llm_config.base_url.rstrip('/')}/chat/completions"

        req_payload: dict[str, Any] = {
            "model": self.llm_config.model,
            "temperature": 0,
            "max_tokens": 2048,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if self.llm_config.reasoning_effort in ("none", "low", "high", "max"):
            req_payload["reasoning_effort"] = self.llm_config.reasoning_effort

        req_body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.llm_config.api_key}",
        }
        raw_resp = self.http_post(endpoint, headers, req_body, self.llm_config.timeout_sec)
        parsed = json.loads(raw_resp.decode("utf-8"))
        content = parsed["choices"][0]["message"]["content"]
        extracted_json = _extract_json_object(content)

        # Deterministic post-enrichment: preserve zero-subjective-score schema while fixing
        # global supply-chain hubs (e.g. Hon Hai/Foxconn -> 601138.SH + core_supply_chain)
        payload = dict(extracted_json)
        sectors = [s for s in (payload.get("sectors") or []) if str(s).strip()]
        targets = [t for t in (payload.get("linked_targets") or []) if str(t).strip()]
        combined_hint = " ".join(part for part in (event.title, event.snippet, extra_text, str(payload.get("fact_summary") or "")) if part)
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
                    payload["sectors"] = sectors
                if has_foxconn and "601138.SH" not in targets:
                    targets.append("601138.SH")
                if payload.get("impact_scope") == "company" and sc_ctx.shock_category in (
                    "cyberattack", "supply_disruption", "export_compliance", "price_hike_tight"
                ):
                    payload["impact_scope"] = "industry"

        if sectors:
            payload["linked_targets"] = _dedupe_list([*targets, *sectors])

        payload["event_id"] = event.event_id
        payload["extracted_at"] = now_utc8_iso()
        payload["model_version"] = self.llm_config.model
        payload["schema_version"] = L1_SCHEMA_VERSION
        return L1Fact.from_dict(payload)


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
