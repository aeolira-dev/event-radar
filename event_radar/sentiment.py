"""Zero-LLM deterministic Sentiment v2 engine: UTC+8 alignment, session-step decay, and topic reversal."""

from __future__ import annotations

import html
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from event_radar.config import SectorMap, load_toml, project_root
from event_radar.models import L0Event, L1Fact, now_utc8_iso, parse_iso_utc8
from event_radar.provenance import (
    classify_source_tier,
    compute_publish_lag_minutes,
    extract_origin_publisher,
    is_non_financial_local_incident,
    source_tier_label,
    source_tier_rank,
)
from event_radar.sessions import (
    build_session_window_spec,
    count_completed_closes,
    publish_lag_hours,
)

MACRO_FALLBACK_SECTOR = "宏观与全市场"

_COMPACT_SECTOR_LABELS = {
    "宏观与全市场": "宏观全盘",
    "石油石化": "石油石化",
    "基础化工": "基础化工",
    "煤炭": "煤炭",
    "有色金属": "有色金属",
    "钢铁": "钢铁",
    "电子": "电子",
    "通信": "通信",
    "计算机": "计算机",
    "电力设备": "电力设备",
    "机械设备": "机械设备",
    "汽车": "汽车",
    "国防军工": "国防军工",
    "医药生物": "医药生物",
    "家用电器": "家用电器",
    "食品饮料": "食品饮料",
    "农林牧渔": "农林牧渔",
    "纺织服饰": "纺织服饰",
    "轻工制造": "轻工制造",
    "商贸零售": "商贸零售",
    "社会服务": "社会服务",
    "美容护理": "美容护理",
    "公用事业": "公用事业",
    "交通运输": "交通运输",
    "房地产": "房地产",
    "建筑材料": "建筑材料",
    "建筑装饰": "建筑装饰",
    "环保": "环保",
    "银行": "银行",
    "非银金融": "非银金融",
    "传媒": "传媒",
    "综合": "综合",
}

_TOKEN_CLEAN_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]+")
_ALNUM_RE = re.compile(r"[a-z0-9]{2,}")
_CODE_IN_TEXT_RE = re.compile(r"(?:stockCode=|(?<![0-9]))((?:688|600|601|603|605|000|001|002|003|300|301|900|200|83|87|43|92)\d{3,4})(?:\.(?:SH|SZ|BJ))?(?![0-9])", re.IGNORECASE)
_CONF_RANK = {"official": 2, "media_reported": 1, "rumor_or_commentary": 0}


@dataclass(slots=True)
class SectorEventContribution:
    event_id: str
    title: str
    summary: str
    url: str
    source: str
    published_at: str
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
    impact_scope: str = "industry"
    source_count: int = 1
    sessions_elapsed: int = 0
    decay_factor: float = 1.0
    superseded: bool = False
    superseded_by: str = ""
    entities: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)
    source_tier: str = "tier2_wire"
    source_tier_label: str = "财经专线"
    origin_publisher: str = ""
    publish_lag_min: int = 0

    @property
    def is_fresh(self) -> bool:
        return self.sessions_elapsed == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "title": self.title,
            "summary": self.summary,
            "url": self.url,
            "source": self.source,
            "source_tier": self.source_tier,
            "source_tier_label": self.source_tier_label,
            "origin_publisher": self.origin_publisher,
            "publish_lag_min": self.publish_lag_min,
            "published_at": self.published_at,
            "captured_at": self.captured_at,
            "event_type": self.event_type,
            "fact_polarity": self.fact_polarity,
            "confirmation_level": self.confirmation_level,
            "impact_scope": self.impact_scope,
            "is_unexpected": self.is_unexpected,
            "a_share_link_level": self.a_share_link_level,
            "key_numbers": self.key_numbers,
            "tags": self.tags,
            "bull_delta": round(self.bull_delta, 1),
            "bear_delta": round(self.bear_delta, 1),
            "source_count": self.source_count,
            "sessions_elapsed": self.sessions_elapsed,
            "decay_factor": round(self.decay_factor, 2),
            "is_fresh": self.is_fresh,
            "superseded": self.superseded,
            "superseded_by": self.superseded_by,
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
    etf_name: str = ""
    etf_is_proxy: bool = False

    def to_dict(self, max_events: int = 35) -> dict[str, Any]:
        return {
            "sector": self.sector,
            "etf_symbol": self.etf_symbol,
            "etf_name": self.etf_name,
            "etf_is_proxy": self.etf_is_proxy,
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
    dedup_merged: int = 0
    as_of: str = ""
    target_session_label: str = ""
    fresh_events: int = 0
    carried_events: int = 0
    stale_skipped: int = 0
    superseded_count: int = 0
    macro_overview: dict[str, Any] = field(default_factory=dict)

    def to_dict(self, max_events_per_sector: int = 35) -> dict[str, Any]:
        return {
            "date": self.date,
            "window": self.window,
            "rules_version": self.rules_version,
            "generated_at": self.generated_at,
            "as_of": self.as_of,
            "target_session_label": self.target_session_label,
            "total_events": self.total_events,
            "valid_events": self.valid_events,
            "noise_events": self.noise_events,
            "dedup_merged": self.dedup_merged,
            "fresh_events": self.fresh_events,
            "carried_events": self.carried_events,
            "stale_skipped": self.stale_skipped,
            "superseded_count": self.superseded_count,
            "pos_total": self.pos_total,
            "neg_total": self.neg_total,
            "mixed_total": self.mixed_total,
            "neu_total": self.neu_total,
            "bull_total": round(self.bull_total, 1),
            "bear_total": round(self.bear_total, 1),
            "net_total": round(self.net_total, 1),
            "market_regime": self.market_regime,
            "macro_overview": self.macro_overview,
            "sectors": [s.to_dict(max_events=max_events_per_sector) for s in self.sectors],
        }


_MACRO_PILLAR_SPECS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "central_banks",
        "🏛️",
        "全球央行与利率",
        (
            "美联储", "fomc", "加息", "降息", "点阵图", "沃什", "鲍威尔", "美债",
            "联邦基金利率", "利率决议", "欧央行", "欧洲央行", "日央行", "日本央行",
            "加拿大央行", "韩国央行", "federal reserve", "rate hike", "rate cut",
            "treasury yield", "warsh", "powell", "central bank",
        ),
    ),
    (
        "cn_policy",
        "🇨🇳",
        "国内政策与流动性",
        (
            "国常会", "政治局", "人民银行", "央行", "降准", "lpr", "mlf", "dr007",
            "发改委", "财政部", "能源局", "工信部", "证监会", "自然资源部", "商务部",
            "稳股市", "国补", "以旧换新", "特别国债", "社融", "十五五",
        ),
    ),
    (
        "energy_commodities",
        "🛢️",
        "能源与大宗通胀",
        (
            "原油", "布伦特", "wti", "opec", "eia", "霍尔木兹", "油轮", "油价",
            "黄金", "白银", "贵金属", "伦铜", "沪铜", "铜价", "铝价", "碳酸锂",
            "美国cpi", "核心pce", "通胀", "天然气", "动力煤", "crude oil", "gold",
        ),
    ),
    (
        "fx_risk",
        "💱",
        "汇率与跨境风险",
        (
            "美元指数", "人民币", "离岸人民币", "cnh", "日元", "套息", "外资",
            "美股", "纳斯达克", "标普500", "港股", "vix", "沪深300", "dxy",
            "nasdaq", "s&p 500", "wall street", "yen",
        ),
    ),
    (
        "geopolitics_trade",
        "🌐",
        "地缘与关税贸易",
        (
            "关税", "制裁", "出口管制", "实体清单", "贸易战", "贸易摩擦", "中东",
            "伊朗", "以色列", "胡塞", "红海", "俄乌", "停火", "tariff", "sanction",
            "export control", "hormuz",
        ),
    ),
    (
        "tech_cycle",
        "🤖",
        "全球科技与产业周期",
        (
            "英伟达", "nvidia", "ai算力", "算力", "半导体", "台积电", "cowos",
            "hbm", "大模型", "资本开支", "capex", "光伏", "新能源车", "机器人",
            "semiconductor", "openai", "blackwell",
        ),
    ),
)

_PREVIEW_DEMOTE_KWS = (
    "静待", "前瞻", "关注点", "即将", "今夜", "今晚", "能否", "会否",
    "ahead of", "awaits", "expected to", "poised to", "looms", "what to expect",
    "名家点金", "早报：", "早餐",
)
_TIER1_MACRO_KWS = (
    "12-0", "fomc", "点阵图", "美联储如期", "美联储宣布", "美联储主席", "联邦基金利率",
    "政治局会议", "国常会", "全面降准", "央行降息", "lpr",
    "raises interest rates", "cuts interest rates", "fomc statement",
)
_DECISION_BOOST_KWS = (
    "12-0", "点阵图", "宣布加息", "宣布降息", "如期加息", "如期降息", "加息25",
    "降息25", "维持利率", "政策利率升至", "政策利率降至", "新闻发布会要点",
    "国常会", "政治局", "正式批复", "印发通知", "一揽子政策",
    "raises interest rates", "cuts interest rates", "fomc statement", "target range",
)


def _classify_macro_regime(bull: float, bear: float, net: float) -> str:
    peak = max(bull, bear)
    if peak < 1.0:
        return "中性观望"
    ratio = net / peak
    if ratio >= 0.42 and net >= 25.0:
        return "宏观顺风"
    if ratio >= 0.18 and net >= 12.0:
        return "宏观偏暖"
    if ratio <= -0.42 and net <= -25.0:
        return "宏观逆风"
    if ratio <= -0.18 and net <= -12.0:
        return "宏观承压"
    if bull >= 20.0 and bear >= 20.0:
        return "多空拉锯"
    return "宏观震荡"


def _macro_headline_priority(c: SectorEventContribution) -> tuple[int, float, str]:
    """Rank macro events so official central-bank/top-policy landed decisions outrank previews & punditry."""
    text = f"{c.summary} {c.title}".lower()
    conf_bonus = {"official": 2.0, "media_reported": 1.15, "rumor_or_commentary": 0.45}.get(
        c.confirmation_level, 1.0
    )
    is_tier1 = any(k in text for k in _TIER1_MACRO_KWS)
    is_decision = any(k in text for k in _DECISION_BOOST_KWS)
    is_preview = any(k in text for k in _PREVIEW_DEMOTE_KWS)
    has_zh = any("\u4e00" <= ch <= "\u9fff" for ch in (c.summary or ""))
    score = (c.bull_delta + c.bear_delta + 12.0) * conf_bonus
    if is_tier1:
        score *= 1.45
    elif is_decision:
        score *= 1.25
    if is_preview and not is_decision:
        score *= 0.40
    if has_zh:
        score *= 1.12
    if c.source_tier == "tier1_official":
        score *= 1.15
    elif c.source_tier == "tier3_aggregator":
        score *= 0.88
    if c.is_fresh:
        score *= 1.15
    return (1 if c.superseded else 0, -round(score, 2), c.published_at)


def _build_macro_overview(
    base_entries: list[tuple[SectorEventContribution, list[str]]],
    sector_rows: list[SectorSentimentRow],
) -> dict[str, Any]:
    """Synthesize a deterministic 6-pillar macro weather report from all macro-scope events (even if sector-tagged)."""
    seen_ids: set[str] = set()
    macro_contribs: list[SectorEventContribution] = []
    for contrib, sectors in base_entries:
        if contrib.event_id in seen_ids:
            continue
        is_macro = (
            contrib.impact_scope == "macro"
            or contrib.event_type == "policy_macro"
            or MACRO_FALLBACK_SECTOR in sectors
        )
        if not is_macro:
            continue
        seen_ids.add(contrib.event_id)
        macro_contribs.append(contrib)

    macro_bull = round(sum(c.bull_delta for c in macro_contribs), 1)
    macro_bear = round(sum(c.bear_delta for c in macro_contribs), 1)
    macro_net = round(macro_bull - macro_bear, 1)
    macro_regime = _classify_macro_regime(macro_bull, macro_bear, macro_net)

    pillar_buckets: dict[str, list[SectorEventContribution]] = {p[0]: [] for p in _MACRO_PILLAR_SPECS}
    for c in macro_contribs:
        blob = f"{c.summary} {c.title}".lower()
        scores: list[tuple[int, str]] = []
        for pid, _icon, _name, kws in _MACRO_PILLAR_SPECS:
            if pid == "cn_policy" and any(k in blob for k in ("美联储", "fomc", "欧央行", "日央行", "加拿大央行", "federal reserve")):
                if not any(ck in blob for ck in ("中国", "人民银行", "国常会", "发改委", "财政部", "政治局", "工信部", "证监会", "能源局")):
                    continue
            hits = sum(1 for k in kws if k in blob)
            if hits > 0:
                scores.append((hits, pid))
        if not scores:
            continue
        scores.sort(key=lambda x: -x[0])
        # Assign to primary pillar (and secondary only if equally strong or explicit cross-impact)
        top_hits = scores[0][0]
        for hits, pid in scores[:2]:
            if hits == top_hits or hits >= 2:
                pillar_buckets[pid].append(c)

    pillars_out: list[dict[str, Any]] = []
    used_leads: set[str] = set()
    for pid, icon, pname, _kws in _MACRO_PILLAR_SPECS:
        items = sorted(pillar_buckets[pid], key=_macro_headline_priority)
        pbull = round(sum(x.bull_delta for x in items), 1)
        pbear = round(sum(x.bear_delta for x in items), 1)
        pnet = round(pbull - pbear, 1)
        preg = _classify_macro_regime(pbull, pbear, pnet) if items else "静默"
        lead = next((x for x in items if x.event_id not in used_leads), items[0] if items else None)
        if lead:
            used_leads.add(lead.event_id)
        pillars_out.append(
            {
                "id": pid,
                "icon": icon,
                "name": pname,
                "count": len(items),
                "bull_score": pbull,
                "bear_score": pbear,
                "net_score": pnet,
                "regime": preg,
                "lead_summary": lead.summary if lead else "",
                "lead_url": lead.url if lead else "",
                "lead_published_at": lead.published_at if lead else "",
                "lead_captured_at": lead.captured_at if lead else "",
                "lead_confirmation": lead.confirmation_level if lead else "",
                "lead_polarity": lead.fact_polarity if lead else "neutral",
                "events": [x.to_dict() for x in items[:20]],
            }
        )

    ranked_macro = sorted(macro_contribs, key=_macro_headline_priority)
    top_events = [c.to_dict() for c in ranked_macro[:10]]

    # Build deterministic 2-part market-level synthesis (Macro Weather × Industry Breadth)
    active_pillars = sorted(
        [p for p in pillars_out if p["count"] > 0],
        key=lambda p: (-(p["bull_score"] + p["bear_score"]), -p["count"]),
    )
    ind_rows = [r for r in sector_rows if r.sector != MACRO_FALLBACK_SECTOR and (r.bull_score > 0 or r.bear_score > 0)]
    bull_ind = [r for r in ind_rows if r.net_score >= 15.0]
    bear_ind = [r for r in ind_rows if r.net_score <= -15.0]
    summary_parts: list[str] = []
    if macro_contribs:
        top_p_names = "、".join(f"{p['name']}({p['regime']})" for p in active_pillars[:2])
        lead_txt = ranked_macro[0].summary[:68] if ranked_macro else ""
        net_sign = f"+{macro_net:.1f}" if macro_net > 0 else f"{macro_net:.1f}"
        summary_parts.append(
            f"宏观层面【{macro_regime} · 净 {net_sign}】：共 {len(macro_contribs)} 条宏观催化，核心焦点为 {top_p_names}"
            + (f"；首要事实「{lead_txt}」" if lead_txt else "")
            + "。"
        )
    else:
        summary_parts.append("宏观层面【中性观望】：当期暂无新增宏观重磅事件。")

    if ind_rows:
        top_bull = sorted(bull_ind, key=lambda r: -r.net_score)[:2]
        top_bear = sorted(bear_ind, key=lambda r: r.net_score)[:2]
        ind_desc = f"行业广度：活跃 {len(ind_rows)} 个申万行业（偏多 {len(bull_ind)} / 偏空 {len(bear_ind)}）"
        if top_bull:
            ind_desc += "，偏强主线 " + "、".join(f"{r.sector}(+{r.net_score:.0f})" for r in top_bull)
        if top_bear:
            ind_desc += "，承压板块 " + "、".join(f"{r.sector}({r.net_score:.0f})" for r in top_bear)
        summary_parts.append(ind_desc + "。")

    return {
        "regime": macro_regime,
        "bull_score": macro_bull,
        "bear_score": macro_bear,
        "net_score": macro_net,
        "total_events": len(macro_contribs),
        "market_summary_zh": "".join(summary_parts),
        "pillars": pillars_out,
        "top_events": top_events,
    }


def _classify_regime(bull: float, bear: float, net: float) -> str:
    if bull < 1.0 and bear < 1.0:
        return "中性观望"
    if bull >= 18.0 and bear >= 18.0 and abs(net) < max(bull, bear) * 0.25:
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


def _classify_market_regime(bull: float, bear: float, net: float) -> str:
    peak = max(bull, bear)
    if peak < 1.0:
        return "中性观望"
    ratio = net / peak
    if ratio >= 0.45 and net >= 30.0:
        return "多头主线"
    if ratio >= 0.20 and net >= 15.0:
        return "偏多催化"
    if ratio <= -0.45 and net <= -30.0:
        return "风险密集"
    if ratio <= -0.20 and net <= -15.0:
        return "偏空承压"
    if bull >= 18.0 and bear >= 18.0:
        return "多空分歧"
    return "震荡平衡"


def _effective_polarity(fact: L1Fact) -> str:
    pol = (fact.fact_polarity or "neutral").strip().lower()
    if pol in ("positive", "negative", "mixed"):
        return pol
    if fact.event_type == "risk_negative":
        return "negative"
    return "neutral"


def _text_shingles(text: str) -> set[str]:
    """Build deterministic CJK bigram + ASCII word token set for cross-source story clustering."""
    cleaned = _TOKEN_CLEAN_RE.sub("", text.lower())
    shingles: set[str] = set()
    cjk_chars = [ch for ch in cleaned if "\u4e00" <= ch <= "\u9fff"]
    for i in range(len(cjk_chars) - 1):
        shingles.add(cjk_chars[i] + cjk_chars[i + 1])
    for tok in _ALNUM_RE.findall(text.lower()):
        shingles.add(tok)
    if not shingles and cleaned:
        shingles.add(cleaned)
    return shingles


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / len(a | b)


def _cluster_pairs_cross_source(
    pairs: list[tuple[L0Event, L1Fact]],
    jaccard_threshold: float = 0.38,
) -> tuple[list[tuple[L0Event, L1Fact, int]], int]:
    """Merge multi-source re-posts of the exact same news story so sentiment is never double-counted."""
    conf_order = {"official": 0, "media_reported": 1, "rumor_or_commentary": 2}
    ordered = sorted(
        pairs,
        key=lambda p: (
            source_tier_rank(p[0].source),
            conf_order.get(p[1].confirmation_level, 9),
            0 if p[1].key_numbers else 1,
            -len(p[1].fact_summary or p[0].title),
            parse_iso_utc8(p[0].captured_at).isoformat(),
        ),
    )

    clusters: list[list[Any]] = []
    merged_count = 0

    for ev, fact in ordered:
        text = fact.fact_summary.strip() or ev.title
        shingles = _text_shingles(text)
        pol = _effective_polarity(fact)
        entities_lc = {e.strip().lower() for e in fact.entities if e.strip()}
        nums_lc = {n.strip().lower() for n in fact.key_numbers if n.strip()}
        ev_pub_dt = parse_iso_utc8(ev.published_at)
        ev_cap_dt = parse_iso_utc8(ev.captured_at)

        matched_idx: int | None = None
        for idx, cl in enumerate(clusters):
            c_fact = cl[1]
            c_shingles = cl[2]
            c_entities = cl[3]
            c_nums = cl[4]
            if _effective_polarity(c_fact) != pol:
                continue
            sim = _jaccard(shingles, c_shingles)
            if sim >= jaccard_threshold:
                matched_idx = idx
                break
            if entities_lc and nums_lc and (entities_lc & c_entities) and (nums_lc & c_nums) and sim >= 0.18:
                matched_idx = idx
                break

        if matched_idx is not None:
            cl = clusters[matched_idx]
            cl[5].add(ev.source)
            # Preserve earliest origin published_at and earliest PIT captured_at across duplicates
            if ev_pub_dt < cl[6]:
                cl[6] = ev_pub_dt
                cl[0] = replace(cl[0], published_at=ev.published_at)
            if ev_cap_dt < cl[7]:
                cl[7] = ev_cap_dt
                cl[0] = replace(cl[0], captured_at=ev.captured_at)
            merged_count += 1
        else:
            clusters.append([ev, fact, shingles, entities_lc, nums_lc, {ev.source}, ev_pub_dt, ev_cap_dt])

    result = [(cl[0], cl[1], max(1, len(cl[5]))) for cl in clusters]
    return result, merged_count


def _resolve_sentiment_sectors(
    ev: L0Event,
    fact: L1Fact,
    sector_map: SectorMap,
) -> list[str]:
    sectors: list[str] = []
    seen: set[str] = set()
    text_hint = f"{ev.title} {fact.fact_summary} {ev.snippet}"

    def _add(name: str) -> None:
        cleaned = name.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            sectors.append(cleaned)

    # 1. Exact official SW2021 L1 stock-code lookup for CNINFO & stock-coded announcements
    if ev.source.startswith("cninfo:") or fact.a_share_link_level == "direct_company":
        for tgt in fact.linked_targets:
            mapped = sector_map.lookup_stock_sector(tgt)
            if mapped:
                _add(mapped)
        if not sectors:
            for m in _CODE_IN_TEXT_RE.finditer(f"{ev.url} {ev.title}"):
                mapped = sector_map.lookup_stock_sector(m.group(1))
                if mapped:
                    _add(mapped)
                    break

    # 2. Normalize frozen L1 sectors & linked_targets (supports both SW2021 L1 and legacy v1 aliases)
    if not sectors:
        for sec in fact.sectors:
            for norm in sector_map.normalize_sector_name(sec, text_hint=text_hint):
                _add(norm)
        for tgt in fact.linked_targets:
            mapped = sector_map.lookup_stock_sector(tgt)
            if mapped:
                _add(mapped)
            else:
                for norm in sector_map.normalize_sector_name(tgt, text_hint=text_hint):
                    _add(norm)

    if not sectors:
        direct, supply, excluded = sector_map.match_text(text_hint)
        if fact.a_share_link_level != "theme_only":
            for sec in (*direct, *supply):
                _add(sec)
        elif not excluded:
            for sec in direct:
                _add(sec)

    if not sectors and (
        fact.event_type == "policy_macro"
        or fact.origin_market == "Global_macro"
        or fact.impact_scope == "macro"
        or _effective_polarity(fact) != "neutral"
    ):
        _add(MACRO_FALLBACK_SECTOR)

    return sectors


def _compute_session_decay(
    fact: L1Fact,
    sessions_elapsed: int,
    retention_cfg: dict[str, Any],
) -> float:
    """Compute session-step decay gamma^k (k=0 during overnight/weekend closures -> 1.0)."""
    if sessions_elapsed <= 0:
        return 1.0

    if fact.event_type == "policy_macro":
        if fact.confirmation_level == "official":
            gamma = float(retention_cfg.get("policy_macro_official", 0.75))
        else:
            gamma = float(retention_cfg.get("policy_macro_media", 0.35))
    else:
        gamma = float(retention_cfg.get(fact.event_type, 0.25))

    if fact.confirmation_level == "rumor_or_commentary":
        gamma *= float(retention_cfg.get("rumor_multiplier", 0.55))

    return max(0.0, min(1.0, gamma)) ** sessions_elapsed


def _match_topic_anchors(text: str, topic_anchors: list[tuple[str, list[str]]]) -> list[str]:
    lowered = text.lower()
    matched: list[str] = []
    for topic_name, pats in topic_anchors:
        if any(p in lowered for p in pats):
            matched.append(topic_name)
    return matched


def _apply_topic_reversals(
    contribs: list[SectorEventContribution],
    reversal_keywords: list[str],
    auth_factor: float = 0.10,
    contested_factor: float = 0.50,
) -> int:
    """Detect newer policy/macro reversals or clarifications and discount superseded older events."""
    if len(contribs) < 2:
        return 0

    # Chronological order oldest -> newest
    chrono = sorted(contribs, key=lambda c: c.captured_at)
    shingle_cache = {c.event_id: _text_shingles(f"{c.summary} {c.title}") for c in chrono}
    entity_cache = {
        c.event_id: {e.strip().lower() for e in c.entities if e.strip()} for c in chrono
    }
    topic_cache = {c.event_id: set(c.topics) for c in chrono}

    superseded_ids: set[str] = set()

    for j in range(1, len(chrono)):
        newer = chrono[j]
        newer_text = f"{newer.summary} {newer.title}".lower()
        newer_has_rev_kw = any(kw in newer_text for kw in reversal_keywords)
        newer_conf = _CONF_RANK.get(newer.confirmation_level, 1)
        newer_topics = topic_cache[newer.event_id]
        newer_entities = entity_cache[newer.event_id]
        newer_shingles = shingle_cache[newer.event_id]

        for i in range(j):
            older = chrono[i]
            if older.event_id in superseded_ids:
                continue
            if older.bull_delta <= 0.0 and older.bear_delta <= 0.0:
                continue
            if older.captured_at >= newer.captured_at:
                continue

            # Must belong to the same policy/macro topic (for macro/policy/supply/risk) or same entity story
            shared_topic = bool(newer_topics & topic_cache[older.event_id]) and (
                older.event_type in ("policy_macro", "risk_negative", "industry_supply")
            )
            shared_entity_story = False
            if not shared_topic and newer_entities and entity_cache[older.event_id]:
                if newer_entities & entity_cache[older.event_id]:
                    if _jaccard(newer_shingles, shingle_cache[older.event_id]) >= 0.22:
                        shared_entity_story = True
            if not (shared_topic or shared_entity_story):
                continue

            # Check reversal or clarification trigger (never falsely supersede same-direction updates)
            opposite_pol = (
                (older.fact_polarity == "negative" and newer.fact_polarity == "positive")
                or (older.fact_polarity == "positive" and newer.fact_polarity == "negative")
            )
            clarifying_shift = newer_has_rev_kw and (newer.fact_polarity != older.fact_polarity)
            if not (opposite_pol or clarifying_shift):
                continue

            older_conf = _CONF_RANK.get(older.confirmation_level, 1)
            # Never allow an unverified rumor to override an official announcement
            if newer_conf < older_conf:
                continue

            if newer_conf > older_conf or newer_has_rev_kw or newer_conf == 2:
                older.bull_delta *= auth_factor
                older.bear_delta *= auth_factor
                older.superseded = True
                older.superseded_by = newer.summary[:36]
                superseded_ids.add(older.event_id)
            else:
                older.bull_delta *= contested_factor
                older.bear_delta *= contested_factor
                older.superseded = True
                older.superseded_by = f"口径分歧: {newer.summary[:28]}"
                superseded_ids.add(older.event_id)

    return len(superseded_ids)


def load_sentiment_rules(path: Path | None = None) -> dict[str, Any]:
    target = path or (project_root() / "rules" / "sentiment_v1.toml")
    return load_toml(target)


def compute_market_sentiment(
    pairs: Iterable[tuple[L0Event, L1Fact | None]],
    date_str: str,
    window: str = "rolling",
    rules_path: Path | None = None,
    sector_map: SectorMap | None = None,
    as_of_utc8: datetime | None = None,
    apply_decay: bool | None = None,
    target_session_label: str | None = None,
) -> MarketSentimentSnapshot:
    """Deterministically aggregate L1 objective facts with UTC+8 alignment, session decay & topic reversal."""
    rules = load_sentiment_rules(rules_path)
    smap = sector_map or SectorMap.load()
    rules_version = str(rules.get("version", "sentiment-v2"))

    fresh_cfg = rules.get("freshness", {})
    max_publish_lag_hours = float(fresh_cfg.get("max_publish_lag_hours", 48.0))
    lookback_days = int(fresh_cfg.get("rolling_lookback_days", 7))

    spec = build_session_window_spec(date_str=date_str, window=window, lookback_days=lookback_days)
    resolved_as_of = as_of_utc8 or spec.as_of_utc8
    resolved_apply_decay = spec.apply_decay if apply_decay is None else apply_decay
    resolved_label = target_session_label or spec.target_session_label

    et_weights = rules.get("event_type_strength", {})
    conf_mults = rules.get("confirmation_multiplier", {})
    link_mults = rules.get("link_level_multiplier", {})
    scope_mults = rules.get("impact_scope_multiplier", {})
    unexp_cfg = rules.get("unexpected_multiplier", {})
    asym_cfg = rules.get("polarity_asymmetry", {})
    dedup_cfg = rules.get("dedup", {})
    retention_cfg = rules.get("session_retention", {})
    rev_cfg = rules.get("reversal", {})
    pol_split = rules.get("polarity_split", {})
    sec_mults = rules.get("sector_multipliers", {})

    bull_bias = float(asym_cfg.get("bull_bias", 1.0))
    bear_bias = float(asym_cfg.get("bear_bias", 1.25))
    jaccard_th = float(dedup_cfg.get("jaccard_threshold", 0.38))
    corrob_step = float(dedup_cfg.get("corroboration_step", 0.08))
    corrob_max = float(dedup_cfg.get("corroboration_max_extra", 0.24))
    min_eff_weight = float(retention_cfg.get("min_effective_weight", 0.10))

    rev_keywords = [str(k).strip().lower() for k in rev_cfg.get("keywords", []) if str(k).strip()]
    rev_anchors: list[tuple[str, list[str]]] = [
        (
            str(entry.get("topic") or "").strip(),
            [str(p).strip().lower() for p in entry.get("patterns", []) if str(p).strip()],
        )
        for entry in rev_cfg.get("topic_anchors", [])
        if isinstance(entry, dict) and entry.get("topic")
    ]
    auth_override = float(rev_cfg.get("authoritative_override_factor", 0.10))
    contested_override = float(rev_cfg.get("contested_override_factor", 0.50))

    pair_list = list(pairs)
    total_events = len(pair_list)
    noise_events = sum(1 for _ev, f in pair_list if f is not None and f.is_noise)

    # Filter out noise and stale cold-start/historical articles (> 48h publish lag)
    fresh_valid_pairs: list[tuple[L0Event, L1Fact]] = []
    stale_skipped = 0
    for ev, fact in pair_list:
        if fact is None or fact.is_noise:
            continue
        if max_publish_lag_hours > 0 and publish_lag_hours(ev) > max_publish_lag_hours:
            stale_skipped += 1
            continue
        fresh_valid_pairs.append((ev, fact))

    clustered, dedup_merged = _cluster_pairs_cross_source(fresh_valid_pairs, jaccard_threshold=jaccard_th)

    pos_total = 0
    neg_total = 0
    mixed_total = 0
    neu_total = 0
    fresh_events = 0
    carried_events = 0

    base_entries: list[tuple[SectorEventContribution, list[str]]] = []

    for ev, fact, source_count in clustered:
        cap_utc8 = parse_iso_utc8(ev.captured_at)
        pub_utc8 = parse_iso_utc8(ev.published_at)
        sessions_elapsed = (
            count_completed_closes(cap_utc8, resolved_as_of) if resolved_apply_decay else 0
        )
        decay_factor = (
            _compute_session_decay(fact, sessions_elapsed, retention_cfg)
            if resolved_apply_decay
            else 1.0
        )
        if resolved_apply_decay and sessions_elapsed > 0 and decay_factor < min_eff_weight:
            continue

        if sessions_elapsed == 0:
            fresh_events += 1
        else:
            carried_events += 1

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
        if fact.impact_scope == "macro":
            # Global/domestic macro decisions (FOMC, PBOC, CPI, tariffs) are market-wide pricing anchors
            # and must never be crushed by the A-share stock-level `theme_only=0.40` penalty.
            if fact.confirmation_level == "official":
                l_mul = max(l_mul, 1.0)
            elif fact.confirmation_level == "media_reported":
                l_mul = max(l_mul, 0.85)
        sc_mul = float(scope_mults.get(fact.impact_scope, 1.0))
        if fact.event_type == "risk_negative" and fact.impact_scope == "company":
            sc_mul = max(sc_mul, 0.45)
        u_mul = float(
            unexp_cfg.get("unexpected_true", 1.35)
            if fact.is_unexpected
            else unexp_cfg.get("unexpected_false", 0.85)
        )
        n_mul = float(unexp_cfg.get("has_key_numbers_bonus", 1.1)) if fact.key_numbers else 1.0
        corrob_mul = 1.0 + min(corrob_max, corrob_step * max(0, source_count - 1))

        headline = fact.fact_summary.strip() or ev.title
        local_incident_mul = 0.28 if is_non_financial_local_incident(f"{ev.title} {headline}") else 1.0
        magnitude = (
            base * c_mul * l_mul * sc_mul * u_mul * n_mul * corrob_mul * decay_factor * local_incident_mul
        )
        split_pair = pol_split.get(pol, [0.0, 0.0])
        raw_bull = magnitude * float(split_pair[0]) * bull_bias
        raw_bear = magnitude * float(split_pair[1]) * bear_bias

        sectors = _resolve_sentiment_sectors(ev, fact, smap)
        if not sectors:
            continue

        topics = _match_topic_anchors(f"{headline} {ev.title} {ev.snippet}", rev_anchors)
        cap_iso_utc8 = cap_utc8.replace(microsecond=0).isoformat()
        pub_iso_utc8 = pub_utc8.replace(microsecond=0).isoformat()
        src_tier = classify_source_tier(ev.source)
        src_tier_lbl = source_tier_label(ev.source)
        orig_pub = extract_origin_publisher(ev.source, ev.title)
        lag_min = compute_publish_lag_minutes(pub_iso_utc8, cap_iso_utc8)

        base_contrib = SectorEventContribution(
            event_id=ev.event_id,
            title=ev.title,
            summary=headline,
            url=ev.url,
            source=ev.source,
            published_at=pub_iso_utc8,
            captured_at=cap_iso_utc8,
            event_type=fact.event_type,
            fact_polarity=pol,
            confirmation_level=fact.confirmation_level,
            is_unexpected=fact.is_unexpected,
            a_share_link_level=fact.a_share_link_level,
            key_numbers=list(fact.key_numbers),
            tags=list(fact.tags),
            bull_delta=raw_bull,
            bear_delta=raw_bear,
            impact_scope=fact.impact_scope,
            source_count=source_count,
            sessions_elapsed=sessions_elapsed,
            decay_factor=decay_factor,
            entities=list(fact.entities),
            topics=topics,
            source_tier=src_tier,
            source_tier_label=src_tier_lbl,
            origin_publisher=orig_pub,
            publish_lag_min=lag_min,
        )
        base_entries.append((base_contrib, sectors))

    # Global cross-sector policy/macro reversal detection (so a macro tariff pause supersedes sector threats too)
    superseded_count = _apply_topic_reversals(
        [b for b, _ in base_entries],
        reversal_keywords=rev_keywords,
        auth_factor=auth_override,
        contested_factor=contested_override,
    )

    buckets: dict[str, list[SectorEventContribution]] = defaultdict(list)
    for base_c, sectors in base_entries:
        for sec in sectors:
            sec_cfg = sec_mults.get(sec, {})
            s_bull = base_c.bull_delta * float(sec_cfg.get("bull", 1.0))
            s_bear = base_c.bear_delta * float(sec_cfg.get("bear", 1.0))
            buckets[sec].append(
                SectorEventContribution(
                    event_id=base_c.event_id,
                    title=base_c.title,
                    summary=base_c.summary,
                    url=base_c.url,
                    source=base_c.source,
                    published_at=base_c.published_at,
                    captured_at=base_c.captured_at,
                    event_type=base_c.event_type,
                    fact_polarity=base_c.fact_polarity,
                    confirmation_level=base_c.confirmation_level,
                    is_unexpected=base_c.is_unexpected,
                    a_share_link_level=base_c.a_share_link_level,
                    key_numbers=list(base_c.key_numbers),
                    tags=list(base_c.tags),
                    bull_delta=s_bull,
                    bear_delta=s_bear,
                    impact_scope=base_c.impact_scope,
                    source_count=base_c.source_count,
                    sessions_elapsed=base_c.sessions_elapsed,
                    decay_factor=base_c.decay_factor,
                    superseded=base_c.superseded,
                    superseded_by=base_c.superseded_by,
                    entities=list(base_c.entities),
                    topics=list(base_c.topics),
                    source_tier=base_c.source_tier,
                    source_tier_label=base_c.source_tier_label,
                    origin_publisher=base_c.origin_publisher,
                    publish_lag_min=base_c.publish_lag_min,
                )
            )

    sector_rows: list[SectorSentimentRow] = []
    for sec, contribs in buckets.items():

        # Active high-impact events first; superseded events sink neatly below active drivers
        contribs.sort(
            key=lambda c: (
                1 if c.superseded else 0,
                -(c.bull_delta + c.bear_delta),
                c.captured_at,
            )
        )
        bull = sum(c.bull_delta for c in contribs)
        bear = sum(c.bear_delta for c in contribs)
        net = bull - bear
        pos_c = sum(1 for c in contribs if c.fact_polarity == "positive" and not c.superseded)
        neg_c = sum(1 for c in contribs if c.fact_polarity == "negative" and not c.superseded)
        mix_c = sum(1 for c in contribs if c.fact_polarity == "mixed" and not c.superseded)
        neu_c = sum(1 for c in contribs if c.fact_polarity == "neutral" and not c.superseded)
        sec_def = smap.by_name.get(sec)
        etf = sec_def.etf_symbol if sec_def and sec_def.etf_symbol else "-"
        etf_nm = sec_def.etf_name if sec_def else ""
        etf_proxy = sec_def.etf_is_proxy if sec_def else False
        sector_rows.append(
            SectorSentimentRow(
                sector=sec,
                etf_symbol=etf,
                etf_name=etf_nm,
                etf_is_proxy=etf_proxy,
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
    macro_overview = _build_macro_overview(base_entries=base_entries, sector_rows=sector_rows)

    return MarketSentimentSnapshot(
        date=date_str,
        window=window,
        rules_version=rules_version,
        generated_at=now_utc8_iso(),
        total_events=total_events,
        valid_events=len(fresh_valid_pairs),
        noise_events=noise_events,
        pos_total=pos_total,
        neg_total=neg_total,
        mixed_total=mixed_total,
        neu_total=neu_total,
        bull_total=bull_total,
        bear_total=bear_total,
        net_total=net_total,
        market_regime=_classify_market_regime(bull_total, bear_total, net_total),
        sectors=sector_rows,
        dedup_merged=dedup_merged,
        as_of=resolved_as_of.replace(microsecond=0).isoformat(),
        target_session_label=resolved_label,
        fresh_events=fresh_events,
        carried_events=carried_events,
        stale_skipped=stale_skipped,
        superseded_count=superseded_count,
        macro_overview=macro_overview,
    )


def _row_direction_icon(row: SectorSentimentRow) -> str:
    if row.sector == MACRO_FALLBACK_SECTOR:
        return "📌"
    if row.regime == "多空分歧":
        return "🟡"
    if row.net_score >= 15.0:
        return "🟢"
    if row.net_score <= -15.0:
        return "🔴"
    return "⚪"


def render_telegram_sentiment_bar_html(
    snapshot: MarketSentimentSnapshot,
    max_sectors: int = 6,
    half_slots: int = 4,
) -> str:
    """Render a sleek, native Telegram <blockquote> sector sentiment card (zero ugly <pre> code chrome)."""
    _ = half_slots
    active = [s for s in snapshot.sectors if s.bull_score > 0 or s.bear_score > 0]
    if not active:
        return ""

    macro_row = next((s for s in active if s.sector == MACRO_FALLBACK_SECTOR), None)
    industry_active = [s for s in active if s.sector != MACRO_FALLBACK_SECTOR]
    industry_budget = max(1, max_sectors - (1 if macro_row is not None else 0))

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

    def _fmt_line(row: SectorSentimentRow) -> str:
        icon = _row_direction_icon(row)
        label = html.escape(_COMPACT_SECTOR_LABELS.get(row.sector, row.sector))
        net_int = int(round(row.net_score))
        net_str = f"{net_int:+d}" if net_int != 0 else "0"
        bull_i = int(round(row.bull_score))
        bear_i = int(round(row.bear_score))
        return (
            f"{icon} <b>{label}</b> · <code>{html.escape(row.regime)}</code> · "
            f"<b>{net_str}</b>（+{bull_i} / -{bear_i}）"
        )

    lines: list[str] = [
        f"<b>📊 分行业多空催化 · {html.escape(snapshot.market_regime)}</b>"
        f"（🟢{snapshot.pos_total} · 🔴{snapshot.neg_total} · 🟡{snapshot.mixed_total}）"
    ]
    if snapshot.target_session_label:
        lines.append(f"<i>🎯 {html.escape(snapshot.target_session_label)}</i>")
    if macro_row is not None:
        lines.append(_fmt_line(macro_row))
        if chosen_industries:
            lines.append("┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄")
    for row in chosen_industries:
        lines.append(_fmt_line(row))

    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def render_sentiment_markdown_table(snapshot: MarketSentimentSnapshot) -> str:
    """Render a deterministic sector sentiment table for Markdown daily digests."""
    active = [s for s in snapshot.sectors if s.bull_score > 0 or s.bear_score > 0]
    if not active:
        return ""
    meta_bits = [
        f"新增 **{snapshot.fresh_events}**",
        f"存续 **{snapshot.carried_events}**",
    ]
    if snapshot.dedup_merged:
        meta_bits.append(f"跨源合并 **{snapshot.dedup_merged}**")
    if snapshot.stale_skipped:
        meta_bits.append(f"过滤>48h旧闻 **{snapshot.stale_skipped}**")
    if snapshot.superseded_count:
        meta_bits.append(f"政策反转覆盖 **{snapshot.superseded_count}**")

    target_note = f" | 🎯 {snapshot.target_session_label}" if snapshot.target_session_label else ""
    lines = [
        f"## 0. 分行业多空催化温度（{snapshot.market_regime} · `{snapshot.rules_version}`）",
        "",
        f"> 去重后极性：🟢 **{snapshot.pos_total}** | 🔴 **{snapshot.neg_total}** | 🟡 **{snapshot.mixed_total}** | ⚪ **{snapshot.neu_total}**（{' · '.join(meta_bits)}）{target_note}",
        "",
        "| 行业 | 基准ETF | 利多催化 | 利空风险 | 净值 | 有效样本(多/空/混/中) | 状态 |",
        "|---|---|---:|---:|---:|---|---|",
    ]
    for r in active:
        net_int = int(round(r.net_score))
        net_str = f"{net_int:+d}" if net_int != 0 else "0"
        if r.etf_name and r.etf_symbol and r.etf_symbol != "-":
            etf_cell = f"{r.etf_name}{'(代理)' if r.etf_is_proxy else ''} `{r.etf_symbol}`"
        else:
            etf_cell = f"`{r.etf_symbol}`"
        lines.append(
            f"| {r.sector} | {etf_cell} | +{r.bull_score:.0f} | -{r.bear_score:.0f} | "
            f"**{net_str}** | {r.pos_count}/{r.neg_count}/{r.mixed_count}/{r.neu_count} | {r.regime} |"
        )
    lines.append("")
    return "\n".join(lines)
