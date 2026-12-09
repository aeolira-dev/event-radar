"""Zero-LLM deterministic sector bullish/bearish sentiment aggregator & Telegram bar renderer."""

from __future__ import annotations

import html
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from event_radar.config import SectorMap, load_toml, project_root
from event_radar.models import L0Event, L1Fact, now_utc8_iso

MACRO_FALLBACK_SECTOR = "宏观与全市场"

# Compact <=4-CJK-char labels for phone-safe monospace Telegram diverging bar charts
_COMPACT_SECTOR_LABELS = {
    "新能源储能": "新能源",
    "加密与流动性": "加密流动",
    "宏观与全市场": "宏观全盘",
    "消费电子": "消费电子",
    "游戏传媒": "游戏传媒",
    "医药生物": "医药生物",
    "军工航天": "军工航天",
    "金融券商": "金融券商",
    "智能汽车": "智能汽车",
    "AI算力": "AI算力",
    "半导体": "半导体",
    "机器人": "机器人",
}


@dataclass(slots=True)
class SectorEventContribution:
    event_id: str
    title: str
    summary: str
    url: str
    source: str
    captured_at: str
    event_type: str
    fact_polarity: str
    confirmation_level: str
    is_unexpected: bool
    a_share_link_level: str
    key_numbers: list[str]
    tags: list[str]
    bull_delta: float
    bear_delta: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "title": self.title,
            "summary": self.summary,
            "url": self.url,
            "source": self.source,
            "captured_at": self.captured_at,
            "event_type": self.event_type,
            "fact_polarity": self.fact_polarity,
            "confirmation_level": self.confirmation_level,
            "is_unexpected": self.is_unexpected,
            "a_share_link_level": self.a_share_link_level,
            "key_numbers": self.key_numbers,
            "tags": self.tags,
            "bull_delta": round(self.bull_delta, 1),
            "bear_delta": round(self.bear_delta, 1),
        }


@dataclass(slots=True)
class SectorSentimentRow:
    sector: str
    etf_symbol: str
    bull_score: float
    bear_score: float
    net_score: float
    pos_count: int
    neg_count: int
    mixed_count: int
    neu_count: int
    total_count: int
    regime: str
    events: list[SectorEventContribution] = field(default_factory=list)

    def to_dict(self, max_events: int = 30) -> dict[str, Any]:
        return {
            "sector": self.sector,
            "etf_symbol": self.etf_symbol,
            "bull_score": round(self.bull_score, 1),
            "bear_score": round(self.bear_score, 1),
            "net_score": round(self.net_score, 1),
            "pos_count": self.pos_count,
            "neg_count": self.neg_count,
            "mixed_count": self.mixed_count,
            "neu_count": self.neu_count,
            "total_count": self.total_count,
            "regime": self.regime,
            "events": [e.to_dict() for e in self.events[:max_events]],
        }


@dataclass(slots=True)
class MarketSentimentSnapshot:
    date: str
    window: str
    rules_version: str
    generated_at: str
    total_events: int
    valid_events: int
    noise_events: int
    pos_total: int
    neg_total: int
    mixed_total: int
    neu_total: int
    bull_total: float
    bear_total: float
    net_total: float
    market_regime: str
    sectors: list[SectorSentimentRow] = field(default_factory=list)

    def to_dict(self, max_events_per_sector: int = 30) -> dict[str, Any]:
        return {
            "date": self.date,
            "window": self.window,
            "rules_version": self.rules_version,
            "generated_at": self.generated_at,
            "total_events": self.total_events,
            "valid_events": self.valid_events,
            "noise_events": self.noise_events,
            "pos_total": self.pos_total,
            "neg_total": self.neg_total,
            "mixed_total": self.mixed_total,
            "neu_total": self.neu_total,
            "bull_total": round(self.bull_total, 1),
            "bear_total": round(self.bear_total, 1),
            "net_total": round(self.net_total, 1),
            "market_regime": self.market_regime,
            "sectors": [s.to_dict(max_events=max_events_per_sector) for s in self.sectors],
        }


def _classify_regime(bull: float, bear: float, net: float) -> str:
    if bull < 1.0 and bear < 1.0:
        return "中性观望"
    if bull >= 20.0 and bear >= 20.0 and abs(net) < max(bull, bear) * 0.35:
        return "多空分歧"
    if net >= 45.0:
        return "多头主线"
    if net >= 15.0:
        return "偏多催化"
    if net <= -45.0:
        return "风险密集"
    if net <= -15.0:
        return "偏空承压"
    return "震荡平衡"


def _effective_polarity(fact: L1Fact) -> str:
    pol = (fact.fact_polarity or "neutral").strip().lower()
    if pol in ("positive", "negative", "mixed"):
        return pol
    if fact.event_type == "risk_negative":
        return "negative"
    return "neutral"


def _resolve_sentiment_sectors(
    ev: L0Event,
    fact: L1Fact,
    sector_map: SectorMap,
) -> list[str]:
    sectors: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        cleaned = name.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            sectors.append(cleaned)

    for sec in fact.sectors:
        _add(sec)
    for tgt in fact.linked_targets:
        if tgt in sector_map.by_name:
            _add(tgt)

    if not sectors and fact.a_share_link_level != "theme_only":
        direct, supply, _excluded = sector_map.match_text(f"{ev.title} {ev.snippet}")
        for sec in (*direct, *supply):
            _add(sec)

    if not sectors and (
        fact.event_type == "policy_macro"
        or fact.origin_market == "Global_macro"
        or fact.impact_scope == "macro"
        or _effective_polarity(fact) != "neutral"
    ):
        _add(MACRO_FALLBACK_SECTOR)

    return sectors


def load_sentiment_rules(path: Path | None = None) -> dict[str, Any]:
    target = path or (project_root() / "rules" / "sentiment_v1.toml")
    return load_toml(target)


def compute_market_sentiment(
    pairs: Iterable[tuple[L0Event, L1Fact | None]],
    date_str: str,
    window: str = "full",
    rules_path: Path | None = None,
    sector_map: SectorMap | None = None,
) -> MarketSentimentSnapshot:
    """Deterministically aggregate L1 objective facts into per-sector bullish/bearish scores."""
    rules = load_sentiment_rules(rules_path)
    smap = sector_map or SectorMap.load()
    rules_version = str(rules.get("version", "sentiment-v1"))

    et_weights = rules.get("event_type_strength", {})
    conf_mults = rules.get("confirmation_multiplier", {})
    link_mults = rules.get("link_level_multiplier", {})
    unexp_cfg = rules.get("unexpected_multiplier", {})
    pol_split = rules.get("polarity_split", {})
    sec_mults = rules.get("sector_multipliers", {})

    pair_list = list(pairs)
    total_events = len(pair_list)
    noise_events = sum(1 for _ev, f in pair_list if f is not None and f.is_noise)
    valid_pairs = [(ev, f) for ev, f in pair_list if f is not None and not f.is_noise]

    pos_total = 0
    neg_total = 0
    mixed_total = 0
    neu_total = 0

    buckets: dict[str, list[SectorEventContribution]] = defaultdict(list)

    for ev, fact in valid_pairs:
        pol = _effective_polarity(fact)
        if pol == "positive":
            pos_total += 1
        elif pol == "negative":
            neg_total += 1
        elif pol == "mixed":
            mixed_total += 1
        else:
            neu_total += 1

        base = float(et_weights.get(fact.event_type, 10.0))
        c_mul = float(conf_mults.get(fact.confirmation_level, 1.0))
        l_mul = float(link_mults.get(fact.a_share_link_level, 1.0))
        u_mul = float(
            unexp_cfg.get("unexpected_true", 1.35)
            if fact.is_unexpected
            else unexp_cfg.get("unexpected_false", 0.85)
        )
        n_mul = float(unexp_cfg.get("has_key_numbers_bonus", 1.1)) if fact.key_numbers else 1.0

        magnitude = base * c_mul * l_mul * u_mul * n_mul
        split_pair = pol_split.get(pol, [0.0, 0.0])
        raw_bull = magnitude * float(split_pair[0])
        raw_bear = magnitude * float(split_pair[1])

        sectors = _resolve_sentiment_sectors(ev, fact, smap)
        if not sectors:
            continue

        headline = fact.fact_summary.strip() or ev.title
        for sec in sectors:
            sec_cfg = sec_mults.get(sec, {})
            s_bull = raw_bull * float(sec_cfg.get("bull", 1.0))
            s_bear = raw_bear * float(sec_cfg.get("bear", 1.0))
            buckets[sec].append(
                SectorEventContribution(
                    event_id=ev.event_id,
                    title=ev.title,
                    summary=headline,
                    url=ev.url,
                    source=ev.source,
                    captured_at=ev.captured_at,
                    event_type=fact.event_type,
                    fact_polarity=pol,
                    confirmation_level=fact.confirmation_level,
                    is_unexpected=fact.is_unexpected,
                    a_share_link_level=fact.a_share_link_level,
                    key_numbers=list(fact.key_numbers),
                    tags=list(fact.tags),
                    bull_delta=s_bull,
                    bear_delta=s_bear,
                )
            )

    sector_rows: list[SectorSentimentRow] = []
    for sec, contribs in buckets.items():
        # Sort each sector's events by highest impact first, then latest timestamp
        contribs.sort(key=lambda c: (-(c.bull_delta + c.bear_delta), c.captured_at), reverse=False)
        bull = sum(c.bull_delta for c in contribs)
        bear = sum(c.bear_delta for c in contribs)
        net = bull - bear
        pos_c = sum(1 for c in contribs if c.fact_polarity == "positive")
        neg_c = sum(1 for c in contribs if c.fact_polarity == "negative")
        mix_c = sum(1 for c in contribs if c.fact_polarity == "mixed")
        neu_c = sum(1 for c in contribs if c.fact_polarity == "neutral")
        sec_def = smap.by_name.get(sec)
        etf = sec_def.etf_symbol if sec_def and sec_def.etf_symbol else "-"
        sector_rows.append(
            SectorSentimentRow(
                sector=sec,
                etf_symbol=etf,
                bull_score=round(bull, 1),
                bear_score=round(bear, 1),
                net_score=round(net, 1),
                pos_count=pos_c,
                neg_count=neg_c,
                mixed_count=mix_c,
                neu_count=neu_c,
                total_count=len(contribs),
                regime=_classify_regime(bull, bear, net),
                events=contribs,
            )
        )

    # Pin macro/market-wide overview first, then order industry sectors by net impact prominence
    sector_rows.sort(
        key=lambda r: (
            0 if r.sector == MACRO_FALLBACK_SECTOR else 1,
            0 if (r.bull_score > 0 or r.bear_score > 0) else 1,
            -r.net_score,
            -r.total_count,
            r.sector,
        )
    )

    bull_total = round(sum(r.bull_score for r in sector_rows), 1)
    bear_total = round(sum(r.bear_score for r in sector_rows), 1)
    net_total = round(bull_total - bear_total, 1)

    return MarketSentimentSnapshot(
        date=date_str,
        window=window,
        rules_version=rules_version,
        generated_at=now_utc8_iso(),
        total_events=total_events,
        valid_events=len(valid_pairs),
        noise_events=noise_events,
        pos_total=pos_total,
        neg_total=neg_total,
        mixed_total=mixed_total,
        neu_total=neu_total,
        bull_total=bull_total,
        bear_total=bear_total,
        net_total=net_total,
        market_regime=_classify_regime(bull_total, bear_total, net_total),
        sectors=sector_rows,
    )


def _compact_label(name: str, width_cjk: int = 4) -> str:
    label = _COMPACT_SECTOR_LABELS.get(name, name)
    # Approximate display width (CJK = 2, ASCII = 1); target 8 half-width cols
    target_cols = width_cjk * 2
    out: list[str] = []
    cols = 0
    for ch in label:
        w = 2 if ord(ch) > 127 else 1
        if cols + w > target_cols:
            break
        out.append(ch)
        cols += w
    while cols < target_cols:
        if target_cols - cols >= 2:
            out.append("\u3000")
            cols += 2
        else:
            out.append(" ")
            cols += 1
    return "".join(out)


def render_telegram_sentiment_bar_html(
    snapshot: MarketSentimentSnapshot,
    max_sectors: int = 6,
    half_slots: int = 4,
) -> str:
    """Render a compact mobile-safe diverging horizontal bar chart inside a Telegram HTML <pre> block."""
    active = [s for s in snapshot.sectors if s.bull_score > 0 or s.bear_score > 0]
    if not active:
        return ""

    macro_row = next((s for s in active if s.sector == MACRO_FALLBACK_SECTOR), None)
    industry_active = [s for s in active if s.sector != MACRO_FALLBACK_SECTOR]
    industry_budget = max(1, max_sectors - (1 if macro_row is not None else 0))

    # Pick top bullish + top bearish industry sectors so both sides are always visible
    if len(industry_active) > industry_budget:
        by_bull = sorted(industry_active, key=lambda r: (-r.net_score, -r.bull_score))
        by_bear = sorted(industry_active, key=lambda r: (r.net_score, -r.bear_score))
        chosen_map: dict[str, SectorSentimentRow] = {}
        for r in by_bull[: max(1, industry_budget - 2)]:
            chosen_map[r.sector] = r
        for r in by_bear[:2]:
            chosen_map[r.sector] = r
        for r in by_bull:
            if len(chosen_map) >= industry_budget:
                break
            chosen_map[r.sector] = r
        chosen_industries = sorted(
            chosen_map.values(),
            key=lambda r: (-r.net_score, -r.total_count, r.sector),
        )
    else:
        chosen_industries = industry_active

    industry_scale = max(
        [40.0] + [max(r.bull_score, r.bear_score) for r in (chosen_industries or active)]
    )

    def _fmt_row(row: SectorSentimentRow, row_scale: float) -> str:
        left_n = (
            max(1, min(half_slots, round((row.bear_score / row_scale) * half_slots)))
            if row.bear_score > 0
            else 0
        )
        right_n = (
            max(1, min(half_slots, round((row.bull_score / row_scale) * half_slots)))
            if row.bull_score > 0
            else 0
        )
        left_bar = "⬜" * (half_slots - left_n) + "🟥" * left_n
        right_bar = "🟩" * right_n + "⬜" * (half_slots - right_n)
        net_int = int(round(row.net_score))
        net_str = f"{net_int:+d}" if net_int != 0 else " 0"
        return f"{_compact_label(row.sector)} {left_bar}│{right_bar} {net_str:>4}"

    lines = ["行业\u3000\u3000    ◀利空│利多▶    净值"]
    if macro_row is not None:
        macro_scale = max(40.0, macro_row.bull_score, macro_row.bear_score)
        lines.append(_fmt_row(macro_row, macro_scale))
        if chosen_industries:
            lines.append("──────────────────────────")
    for row in chosen_industries:
        lines.append(_fmt_row(row, industry_scale))

    header = (
        f"<b>📊 分行业多空催化（{html.escape(snapshot.market_regime)} · "
        f"🟢{snapshot.pos_total} / 🔴{snapshot.neg_total} / 🟡{snapshot.mixed_total}）</b>"
    )
    pre_body = html.escape("\n".join(lines))
    return f"{header}\n<pre>{pre_body}</pre>"


def render_sentiment_markdown_table(snapshot: MarketSentimentSnapshot) -> str:
    """Render a deterministic sector sentiment table for Markdown daily digests."""
    active = [s for s in snapshot.sectors if s.bull_score > 0 or s.bear_score > 0]
    if not active:
        return ""
    lines = [
        f"## 0. 分行业多空催化温度（{snapshot.market_regime} · `{snapshot.rules_version}`）",
        "",
        f"> 全市场有效事件极性分布：🟢 正面 **{snapshot.pos_total}** | 🔴 负面 **{snapshot.neg_total}** | 🟡 喜忧参半 **{snapshot.mixed_total}** | ⚪ 中性 **{snapshot.neu_total}**",
        "",
        "| 行业 | 基准ETF | 利多催化 | 利空风险 | 净值 | 样本(多/空/混/中) | 状态 |",
        "|---|---|---:|---:|---:|---|---|",
    ]
    for r in active:
        net_int = int(round(r.net_score))
        net_str = f"{net_int:+d}" if net_int != 0 else "0"
        lines.append(
            f"| {r.sector} | `{r.etf_symbol}` | +{r.bull_score:.0f} | -{r.bear_score:.0f} | "
            f"**{net_str}** | {r.pos_count}/{r.neg_count}/{r.mixed_count}/{r.neu_count} | {r.regime} |"
        )
    lines.append("")
    return "\n".join(lines)
