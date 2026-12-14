"""Deterministic supply-chain entity role penetration & market shock classifier."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from event_radar.config import load_toml, project_root

_ASCII_BOUNDARY_RE = re.compile(r"^[A-Za-z0-9_+.\- ]+$")


@dataclass(frozen=True, slots=True)
class SupplyChainEntitySpec:
    id: str
    name: str
    aliases: tuple[str, ...]
    role_zh: str
    chain_stage: str
    plain_explainer: str
    sectors: tuple[str, ...]
    a_share_stocks: tuple[str, ...]
    us_anchors: tuple[str, ...]
    etf_symbols: tuple[str, ...]
    alert_on_shock: bool
    patterns: tuple[re.Pattern[str], ...]


@dataclass(frozen=True, slots=True)
class ShockPatternSpec:
    id: str
    label: str
    icon: str
    severity_mult: float
    patterns: tuple[re.Pattern[str], ...]
    reverse_sectors: tuple[str, ...]
    reverse_stocks: tuple[str, ...]
    reverse_note: str


@dataclass(slots=True)
class SupplyChainContext:
    matched_entities: list[SupplyChainEntitySpec] = field(default_factory=list)
    shock_category: str = ""
    shock_label: str = ""
    shock_icon: str = ""
    shock_severity_mult: float = 1.0
    materiality_status: str = "neutral"  # "contained_or_immaterial" | "operational_halt" | "neutral"
    materiality_label: str = ""
    inferred_sectors: list[str] = field(default_factory=list)
    inferred_stocks: list[str] = field(default_factory=list)
    us_anchors: list[str] = field(default_factory=list)
    etf_symbols: list[str] = field(default_factory=list)
    reverse_sectors: list[str] = field(default_factory=list)
    reverse_stocks: list[str] = field(default_factory=list)
    reverse_note: str = ""
    is_major_supply_chain_shock: bool = False

    @property
    def primary_entity(self) -> SupplyChainEntitySpec | None:
        return self.matched_entities[0] if self.matched_entities else None

    def to_dict(self) -> dict[str, Any]:
        primary = self.primary_entity
        return {
            "primary_entity": primary.name if primary else "",
            "role_zh": primary.role_zh if primary else "",
            "chain_stage": primary.chain_stage if primary else "",
            "plain_explainer": primary.plain_explainer if primary else "",
            "matched_entities": [
                {
                    "id": e.id,
                    "name": e.name,
                    "role_zh": e.role_zh,
                    "chain_stage": e.chain_stage,
                    "a_share_stocks": list(e.a_share_stocks),
                    "us_anchors": list(e.us_anchors),
                }
                for e in self.matched_entities
            ],
            "shock_category": self.shock_category,
            "shock_label": self.shock_label,
            "shock_icon": self.shock_icon,
            "shock_severity_mult": round(self.shock_severity_mult, 2),
            "materiality_status": self.materiality_status,
            "materiality_label": self.materiality_label,
            "inferred_sectors": list(self.inferred_sectors),
            "inferred_stocks": list(self.inferred_stocks),
            "us_anchors": list(self.us_anchors),
            "etf_symbols": list(self.etf_symbols),
            "reverse_sectors": list(self.reverse_sectors),
            "reverse_stocks": list(self.reverse_stocks),
            "reverse_note": self.reverse_note,
            "is_major_supply_chain_shock": self.is_major_supply_chain_shock,
        }


def _compile_pattern(raw: str) -> re.Pattern[str]:
    text = raw.strip()
    if _ASCII_BOUNDARY_RE.match(text) and len(text) <= 12:
        return re.compile(rf"(?<![a-z0-9]){re.escape(text)}(?![a-z0-9])", re.IGNORECASE)
    return re.compile(text, re.IGNORECASE)


def _compile_alias(raw: str) -> re.Pattern[str]:
    text = raw.strip()
    if _ASCII_BOUNDARY_RE.match(text):
        return re.compile(rf"(?<![a-z0-9]){re.escape(text)}(?![a-z0-9])", re.IGNORECASE)
    return re.compile(re.escape(text), re.IGNORECASE)


_REGEX_META_RE = re.compile(r"[.*+?^$()\[\]{}|\\]")


def _build_fast_matchers(
    raw_terms: tuple[str, ...],
    compiled_patterns: tuple[re.Pattern[str], ...],
    *,
    is_alias: bool,
) -> tuple[tuple[str, ...], tuple[tuple[str, re.Pattern[str]], ...], tuple[re.Pattern[str], ...]]:
    """Split matchers into:
    1) exact lowercase substrings (Chinese/non-ASCII literals -> zero regex needed),
    2) ASCII literals gated by `sub in raw_low` before running boundary regex,
    3) true regex patterns (containing metacharacters like `.*` or `?`).
    """
    direct_subs: list[str] = []
    gated_res: list[tuple[str, re.Pattern[str]]] = []
    regex_only: list[re.Pattern[str]] = []
    for raw_t, pat in zip(raw_terms, compiled_patterns, strict=False):
        t = raw_t.strip()
        if not t:
            continue
        if is_alias:
            if _ASCII_BOUNDARY_RE.match(t):
                gated_res.append((t.lower(), pat))
            else:
                direct_subs.append(t.lower())
        else:
            if _REGEX_META_RE.search(t):
                regex_only.append(pat)
            elif _ASCII_BOUNDARY_RE.match(t) and len(t) <= 12:
                gated_res.append((t.lower(), pat))
            else:
                direct_subs.append(t.lower())
    return tuple(direct_subs), tuple(gated_res), tuple(regex_only)


def _match_fast(
    raw: str,
    raw_low: str,
    fast: tuple[tuple[str, ...], tuple[tuple[str, re.Pattern[str]], ...], tuple[re.Pattern[str], ...]],
) -> bool:
    direct_subs, gated_res, regex_only = fast
    for s in direct_subs:
        if s in raw_low:
            return True
    for s, rx in gated_res:
        if s in raw_low and rx.search(raw):
            return True
    for rx in regex_only:
        if rx.search(raw):
            return True
    return False


FastMatcher = tuple[tuple[str, ...], tuple[tuple[str, re.Pattern[str]], ...], tuple[re.Pattern[str], ...]]


@dataclass(frozen=True, slots=True)
class SupplyChainRegistry:
    version: str
    entities: tuple[SupplyChainEntitySpec, ...]
    shock_patterns: tuple[ShockPatternSpec, ...]
    contained_res: tuple[re.Pattern[str], ...]
    severe_res: tuple[re.Pattern[str], ...]
    entity_fast: tuple[FastMatcher, ...] = ()
    shock_fast: tuple[FastMatcher, ...] = ()
    contained_fast: FastMatcher | None = None
    severe_fast: FastMatcher | None = None


@lru_cache(maxsize=4)
def load_supply_chain_registry(path_str: str | None = None) -> SupplyChainRegistry:
    target = Path(path_str) if path_str else (project_root() / "rules" / "supply_chain_entities.toml")
    data = load_toml(target)
    entities: list[SupplyChainEntitySpec] = []
    entity_fast: list[FastMatcher] = []
    for raw in data.get("entities", []):
        aliases = tuple(str(a).strip() for a in raw.get("aliases", []) if str(a).strip())
        pats = tuple(_compile_alias(a) for a in aliases)
        entity_fast.append(_build_fast_matchers(aliases, pats, is_alias=True))
        entities.append(
            SupplyChainEntitySpec(
                id=str(raw["id"]),
                name=str(raw["name"]),
                aliases=aliases,
                role_zh=str(raw.get("role_zh", "")),
                chain_stage=str(raw.get("chain_stage", "")),
                plain_explainer=str(raw.get("plain_explainer", "")),
                sectors=tuple(str(s).strip() for s in raw.get("sectors", []) if str(s).strip()),
                a_share_stocks=tuple(str(s).strip() for s in raw.get("a_share_stocks", []) if str(s).strip()),
                us_anchors=tuple(str(s).strip() for s in raw.get("us_anchors", []) if str(s).strip()),
                etf_symbols=tuple(str(s).strip() for s in raw.get("etf_symbols", []) if str(s).strip()),
                alert_on_shock=bool(raw.get("alert_on_shock", False)),
                patterns=pats,
            )
        )

    shocks: list[ShockPatternSpec] = []
    shock_fast: list[FastMatcher] = []
    for raw in data.get("shock_patterns", []):
        raw_pats = tuple(str(p).strip() for p in raw.get("patterns", []) if str(p).strip())
        pats = tuple(_compile_pattern(p) for p in raw_pats)
        shock_fast.append(_build_fast_matchers(raw_pats, pats, is_alias=False))
        shocks.append(
            ShockPatternSpec(
                id=str(raw["id"]),
                label=str(raw.get("label", raw["id"])),
                icon=str(raw.get("icon", "⚡")),
                severity_mult=float(raw.get("severity_mult", 1.0)),
                patterns=pats,
                reverse_sectors=tuple(str(s).strip() for s in raw.get("reverse_sectors", []) if str(s).strip()),
                reverse_stocks=tuple(str(s).strip() for s in raw.get("reverse_stocks", []) if str(s).strip()),
                reverse_note=str(raw.get("reverse_note", "")),
            )
        )

    mat = data.get("materiality", {})
    raw_contained = tuple(str(p).strip() for p in mat.get("contained_patterns", []) if str(p).strip())
    raw_severe = tuple(str(p).strip() for p in mat.get("severe_patterns", []) if str(p).strip())
    contained_res = tuple(re.compile(p, re.IGNORECASE) for p in raw_contained)
    severe_res = tuple(re.compile(p, re.IGNORECASE) for p in raw_severe)

    return SupplyChainRegistry(
        version=str(data.get("version", "supply-chain-v1")),
        entities=tuple(entities),
        shock_patterns=tuple(shocks),
        contained_res=contained_res,
        severe_res=severe_res,
        entity_fast=tuple(entity_fast),
        shock_fast=tuple(shock_fast),
        contained_fast=_build_fast_matchers(raw_contained, contained_res, is_alias=False),
        severe_fast=_build_fast_matchers(raw_severe, severe_res, is_alias=False),
    )


def _analyze_uncached(
    raw: str,
    is_unexpected: bool,
    event_type: str,
    reg: SupplyChainRegistry,
) -> SupplyChainContext:
    """Internal worker resolving supply-chain context against a loaded registry (C-speed substring prefilter)."""
    raw_low = raw.lower()

    matched_entities: list[SupplyChainEntitySpec] = []
    inferred_sectors: list[str] = []
    inferred_stocks: list[str] = []
    us_anchors: list[str] = []
    etf_symbols: list[str] = []
    seen_sec: set[str] = set()
    seen_stk: set[str] = set()
    seen_us: set[str] = set()
    seen_etf: set[str] = set()

    ent_fast = reg.entity_fast
    for idx, ent in enumerate(reg.entities):
        hit = (
            _match_fast(raw, raw_low, ent_fast[idx])
            if idx < len(ent_fast)
            else any(p.search(raw) for p in ent.patterns)
        )
        if hit:
            matched_entities.append(ent)
            for s in ent.sectors:
                if s not in seen_sec:
                    seen_sec.add(s)
                    inferred_sectors.append(s)
            for st in ent.a_share_stocks:
                if st not in seen_stk:
                    seen_stk.add(st)
                    inferred_stocks.append(st)
            for us in ent.us_anchors:
                if us not in seen_us:
                    seen_us.add(us)
                    us_anchors.append(us)
            for etf in ent.etf_symbols:
                if etf not in seen_etf:
                    seen_etf.add(etf)
                    etf_symbols.append(etf)

    matched_shock: ShockPatternSpec | None = None
    sh_fast = reg.shock_fast
    for idx, sp in enumerate(reg.shock_patterns):
        hit = (
            _match_fast(raw, raw_low, sh_fast[idx])
            if idx < len(sh_fast)
            else any(p.search(raw) for p in sp.patterns)
        )
        if hit:
            matched_shock = sp
            break

    has_contained = (
        _match_fast(raw, raw_low, reg.contained_fast)
        if reg.contained_fast is not None
        else any(p.search(raw) for p in reg.contained_res)
    )
    has_severe = (
        _match_fast(raw, raw_low, reg.severe_fast)
        if reg.severe_fast is not None
        else any(p.search(raw) for p in reg.severe_res)
    )
    if has_contained and not has_severe:
        mat_status = "contained_or_immaterial"
        mat_label = "可控扰动（公司称运营/财务未受重大影响）"
    elif has_severe:
        mat_status = "operational_halt"
        mat_label = "⚠️ 实质停摆/业务受损信号"
    else:
        mat_status = "neutral"
        mat_label = ""

    shock_id = matched_shock.id if matched_shock else ""
    shock_label = matched_shock.label if matched_shock else ""
    shock_icon = matched_shock.icon if matched_shock else ""
    severity_mult = matched_shock.severity_mult if matched_shock else 1.0
    if mat_status == "contained_or_immaterial":
        severity_mult *= 0.72
    elif mat_status == "operational_halt":
        severity_mult *= 1.18

    rev_sectors = list(matched_shock.reverse_sectors) if matched_shock else []
    rev_stocks = list(matched_shock.reverse_stocks) if matched_shock else []
    rev_note = matched_shock.reverse_note if matched_shock else ""

    # Major supply-chain shock gate for unexpected disruptions on critical nodes
    is_major_shock = bool(
        is_unexpected
        and any(e.alert_on_shock for e in matched_entities)
        and (
            shock_id in ("cyberattack", "supply_disruption", "export_compliance")
            or event_type == "risk_negative"
        )
    )

    return SupplyChainContext(
        matched_entities=matched_entities,
        shock_category=shock_id,
        shock_label=shock_label,
        shock_icon=shock_icon,
        shock_severity_mult=severity_mult,
        materiality_status=mat_status,
        materiality_label=mat_label,
        inferred_sectors=inferred_sectors,
        inferred_stocks=inferred_stocks,
        us_anchors=us_anchors,
        etf_symbols=etf_symbols,
        reverse_sectors=rev_sectors,
        reverse_stocks=rev_stocks,
        reverse_note=rev_note,
        is_major_supply_chain_shock=is_major_shock,
    )


@lru_cache(maxsize=65536)
def _analyze_default_cached(
    raw: str,
    is_unexpected: bool,
    event_type: str,
) -> SupplyChainContext:
    return _analyze_uncached(
        raw=raw,
        is_unexpected=is_unexpected,
        event_type=event_type,
        reg=load_supply_chain_registry(),
    )


def analyze_supply_chain_context(
    text: str,
    *,
    is_unexpected: bool = False,
    event_type: str = "",
    registry: SupplyChainRegistry | None = None,
) -> SupplyChainContext:
    """Resolve global/A-share supply-chain roles, materiality, and shock category for an event text."""
    raw = str(text or "").strip()
    if not raw:
        return SupplyChainContext()
    if registry is not None:
        return _analyze_uncached(raw=raw, is_unexpected=is_unexpected, event_type=event_type, reg=registry)
    return _analyze_default_cached(raw, bool(is_unexpected), str(event_type or ""))
