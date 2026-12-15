"""Zero-LLM deterministic Sentiment v2 engine: UTC+8 alignment, session-step decay, and topic reversal."""

from __future__ import annotations

import html
import math
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from event_radar.config import SectorMap, load_toml, project_root
from event_radar.magnitude import assess_event_magnitude
from event_radar.models import L0Event, L1Fact, now_utc8_iso, parse_iso_utc8
from event_radar.provenance import (
    classify_source_tier,
    compute_publish_lag_minutes,
    extract_origin_publisher,
    is_non_financial_local_incident,
    is_non_market_entertainment_noise,
    is_official_policy_source,
    is_routine_it_patch_or_recovery,
    source_tier_label,
    source_tier_rank,
)
from event_radar.sessions import (
    build_session_window_spec,
    compute_priced_in_factor,
    count_completed_closes,
    effective_info_timestamp,
    effective_open_date,
    elapsed_trading_sessions,
    is_fresh_for_trading_day,
    publish_lag_hours,
    resolve_continuous_lookback_days,
)
from event_radar.supply_chain import analyze_supply_chain_context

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
# Blockbuster leader-level profit/subsidy/tax-refund/order announcements that move entire sectors
# (e.g. >=20% of net profit or >=10 billion CNY/USD subsidy/contract/refund) even if frozen L1 tagged `company`
_MAJOR_PROFIT_CATALYST_RE = re.compile(
    r"(?:占|相当于).{0,18}(?:净利润|净利|归母净利润).{0,6}(?:[2-9]\d|\d{3,})(?:\.\d+)?%"
    r"|(?:收到|获得|获批|签署|中标|斩获).{0,18}(?:补贴|退税|补助|大单|订单|合同|框架协议).{0,14}(?:[1-9]\d+(?:\.\d+)?)\s*亿"
    r"|(?:[1-9]\d+(?:\.\d+)?)\s*亿.{0,10}(?:补贴|退税|补助|大单|订单|合同)",
    re.IGNORECASE,
)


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
    trading_sessions_elapsed: float = 0.0
    priced_in_factor: float = 1.0
    magnitude_tier: str = "normal"
    magnitude_multiplier: float = 1.0
    superseded: bool = False
    superseded_by: str = ""
    entities: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)
    source_tier: str = "tier2_wire"
    source_tier_label: str = "财经专线"
    origin_publisher: str = ""
    publish_lag_min: int = 0
    shock_category: str = ""
    shock_label: str = ""
    supply_chain_entity: str = ""
    supply_chain_role: str = ""
    a_share_stocks: list[str] = field(default_factory=list)
    reverse_sectors: list[str] = field(default_factory=list)
    materiality_label: str = ""

    @property
    def is_fresh(self) -> bool:
        if self.trading_sessions_elapsed > 0.0:
            return self.trading_sessions_elapsed < 0.05
        return self.sessions_elapsed == 0

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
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
            "trading_sessions_elapsed": round(self.trading_sessions_elapsed, 3),
            "decay_factor": round(self.decay_factor, 3),
            "priced_in_factor": round(self.priced_in_factor, 3),
            "magnitude_tier": self.magnitude_tier,
            "magnitude_multiplier": round(self.magnitude_multiplier, 2),
            "is_fresh": self.is_fresh,
            "superseded": self.superseded,
            "superseded_by": self.superseded_by,
        }
        if self.shock_category:
            payload["shock_category"] = self.shock_category
            payload["shock_label"] = self.shock_label
        if self.supply_chain_entity:
            payload["supply_chain_entity"] = self.supply_chain_entity
            payload["supply_chain_role"] = self.supply_chain_role
        if self.a_share_stocks:
            payload["a_share_stocks"] = self.a_share_stocks
        if self.reverse_sectors:
            payload["reverse_sectors"] = self.reverse_sectors
        if self.materiality_label:
            payload["materiality_label"] = self.materiality_label
        return payload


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
    sentiment_index: float = 0.0
    fast_index: float = 0.0
    slow_index: float = 0.0
    cs_zscore: float = 0.0
    cs_rank_pct: float = 50.0

    def to_dict(self, max_events: int = 35) -> dict[str, Any]:
        return {
            "sector": self.sector,
            "etf_symbol": self.etf_symbol,
            "etf_name": self.etf_name,
            "etf_is_proxy": self.etf_is_proxy,
            "bull_score": round(self.bull_score, 1),
            "bear_score": round(self.bear_score, 1),
            "net_score": round(self.net_score, 1),
            "sentiment_index": round(self.sentiment_index, 1),
            "fast_index": round(self.fast_index, 1),
            "slow_index": round(self.slow_index, 1),
            "cs_zscore": round(self.cs_zscore, 3),
            "cs_rank_pct": round(self.cs_rank_pct, 1),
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
    market_sentiment_index: float = 0.0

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
            "market_sentiment_index": round(self.market_sentiment_index, 1),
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
            "加拿大央行", "韩国央行", "新西兰央行", "federal reserve", "rate hike", "rate cut",
            "treasury yield", "warsh", "powell", "central bank",
        ),
    ),
    (
        "cn_policy",
        "🇨🇳",
        "国内政策与流动性",
        (
            "中央经济工作会议", "国常会", "政治局会议", "人民银行", "中国央行", "降准", "lpr", "mlf", "dr007",
            "发改委", "中国财政部", "能源局", "工信部", "证监会", "自然资源部", "商务部",
            "稳股市", "国补", "以旧换新", "特别国债", "社融", "十五五", "国内货币政策", "国内财政",
        ),
    ),
    (
        "energy_commodities",
        "🛢️",
        "能源与大宗通胀",
        (
            "原油", "布伦特", "wti", "opec", "eia", "霍尔木兹", "油轮", "油价",
            "黄金", "白银", "贵金属", "伦铜", "沪铜", "铜价", "铝价", "碳酸锂",
            "美国cpi", "核心cpi", "核心pce", "通胀", "天然气", "动力煤", "crude oil", "gold",
        ),
    ),
    (
        "fx_risk",
        "💱",
        "汇率与跨境风险",
        (
            "美元指数", "人民币汇率", "离岸人民币", "在岸人民币", "人民币中间价", "美元兑人民币",
            "cnh", "日元", "套息", "外资净", "美股", "纳斯达克", "标普500", "港股", "vix",
            "沪深300", "dxy", "nasdaq", "s&p 500", "wall street", "yen",
        ),
    ),
    (
        "geopolitics_trade",
        "🌐",
        "地缘与关税贸易",
        (
            "关税", "制裁", "出口管制", "实体清单", "贸易战", "贸易摩擦", "霍尔木兹",
            "红海", "停火", "芯片禁令", "反制措施", "tariff", "sanction",
            "export control", "hormuz", "ceasefire",
        ),
    ),
    (
        "tech_cycle",
        "🤖",
        "全球科技与产业周期",
        (
            "英伟达", "nvidia", "ai算力", "算力", "半导体", "台积电", "cowos",
            "hbm", "大模型", "资本开支", "capex", "光伏", "新能源车", "机器人",
            "鸿海", "富士康", "工业富联", "semiconductor", "openai", "blackwell",
        ),
    ),
)

_FOREIGN_FIN_EXCLUSIONS = (
    "荷兰", "新西兰", "澳大利亚", "澳洲", "法国", "德国", "英国财政部", "美国财政部",
    "日本财务省", "伊拉克", "美联储", "fomc", "欧央行", "日央行", "加拿大央行",
    "federal reserve", "ecb", "boj",
)
_CN_EXPLICIT_ANCHORS = (
    "中国", "人民银行", "国务院", "国常会", "政治局", "中央经济工作会议",
    "发改委", "工信部", "证监会", "能源局", "社融", "以旧换新", "特别国债", "a股",
)

_PREVIEW_DEMOTE_KWS = (
    "静待", "前瞻", "关注点", "即将", "今夜", "今晚", "能否", "会否",
    "ahead of", "awaits", "expected to", "poised to", "looms", "what to expect",
    "名家点金", "早报：", "早餐",
)
_TIER1_MACRO_KWS = (
    "12-0", "fomc", "点阵图", "美联储如期", "美联储宣布", "美联储主席", "联邦基金利率",
    "中央经济工作会议", "政治局会议", "国常会", "全面降准", "央行降息", "lpr",
    "核心cpi", "核心pce", "出口管制", "加征关税",
    "raises interest rates", "cuts interest rates", "fomc statement",
)
_DECISION_BOOST_KWS = (
    "12-0", "点阵图", "宣布加息", "宣布降息", "如期加息", "如期降息", "加息25",
    "降息25", "维持利率", "政策利率升至", "政策利率降至", "新闻发布会要点",
    "中央经济工作会议", "国常会", "政治局", "正式批复", "印发通知", "一揽子政策",
    "反制措施", "加码ai风险审查",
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
    is_local_or_trivia = is_non_financial_local_incident(text) or is_non_market_entertainment_noise(text)
    has_zh = any("\u4e00" <= ch <= "\u9fff" for ch in (c.summary or ""))
    score = (c.bull_delta + c.bear_delta + 12.0) * conf_bonus
    if is_tier1:
        score *= 1.65
    elif is_decision:
        score *= 1.35
    if is_preview and not is_decision:
        score *= 0.40
    if is_local_or_trivia:
        score *= 0.08
    if has_zh:
        score *= 1.12
    if c.source_tier == "tier1_official":
        score *= 1.15
    elif c.source_tier == "tier3_aggregator":
        score *= 0.88
    if c.is_fresh:
        score *= 1.15
    return (1 if c.superseded else 0, -round(score, 2), c.published_at)


def _saturate_side_sum(deltas: list[float], slope: float) -> float:
    """Apply diminishing marginal weights so high-volume low-grade chatter never explodes total score."""
    if not deltas:
        return 0.0
    active = sorted((d for d in deltas if d > 0.0), reverse=True)
    if slope <= 0.0:
        return sum(active)
    return sum(val / (1.0 + slope * idx) for idx, val in enumerate(active))


def _build_macro_overview(
    base_entries: list[tuple[SectorEventContribution, list[str]]],
    sector_rows: list[SectorSentimentRow],
    macro_slope: float = 0.30,
) -> dict[str, Any]:
    """Synthesize a deterministic 6-pillar macro weather report from market-relevant macro-scope events."""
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
        blob = f"{contrib.summary} {contrib.title}"
        if is_non_market_entertainment_noise(blob) or is_non_financial_local_incident(blob):
            continue
        seen_ids.add(contrib.event_id)
        macro_contribs.append(contrib)

    macro_bull = round(_saturate_side_sum([c.bull_delta for c in macro_contribs], macro_slope), 1)
    macro_bear = round(_saturate_side_sum([c.bear_delta for c in macro_contribs], macro_slope), 1)
    macro_net = round(macro_bull - macro_bear, 1)
    macro_regime = _classify_macro_regime(macro_bull, macro_bear, macro_net)

    pillar_buckets: dict[str, list[SectorEventContribution]] = {p[0]: [] for p in _MACRO_PILLAR_SPECS}
    for c in macro_contribs:
        blob = f"{c.summary} {c.title}".lower()
        scores: list[tuple[int, str]] = []
        for pid, _icon, _name, kws in _MACRO_PILLAR_SPECS:
            if pid == "cn_policy":
                if any(fk in blob for fk in _FOREIGN_FIN_EXCLUSIONS) and not any(ck in blob for ck in _CN_EXPLICIT_ANCHORS):
                    continue
                # Avoid generic "财政部"/"央行" matching foreign ministries when Chinese anchor is absent
                if "财政部" in blob and not any(ck in blob for ck in _CN_EXPLICIT_ANCHORS):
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
        pbull = round(_saturate_side_sum([x.bull_delta for x in items], macro_slope * 0.65), 1)
        pbear = round(_saturate_side_sum([x.bear_delta for x in items], macro_slope * 0.65), 1)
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
            f"宏观层面【{macro_regime} · 净 {net_sign}】：共 {len(macro_contribs)} 条市场宏观催化，核心焦点为 {top_p_names}"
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
    peak = max(bull, bear)
    if peak < 1.0:
        return "中性观望"
    ratio = net / peak
    if bull >= 18.0 and bear >= 18.0 and abs(ratio) < 0.25:
        return "多空分歧"
    if net >= 45.0 and ratio >= 0.40:
        return "多头主线"
    if net >= 15.0 and ratio >= 0.18:
        return "偏多催化"
    if net <= -45.0 and ratio <= -0.40:
        return "风险密集"
    if net <= -15.0 and ratio <= -0.18:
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


_COMMON_STOP_SHINGLES: frozenset[str] = frozenset(
    {
        "公司", "公告", "表示", "市场", "中国", "美国", "今日", "今年", "预计", "同比",
        "增长", "下降", "发布", "目前", "行业", "相关", "进行", "开展", "推动", "发展",
        "企业", "平台", "数据", "消息", "亿元", "万元", "股份", "集团", "银行", "基金",
        "the", "and", "for", "with", "that", "from", "this", "will", "says", "said",
    }
)


@lru_cache(maxsize=65536)
def _text_shingles(text: str) -> frozenset[str]:
    """Build deterministic CJK bigram + ASCII word token set for cross-source story clustering."""
    low = text.lower()
    cleaned = _TOKEN_CLEAN_RE.sub("", low)
    shingles: set[str] = set()
    cjk_chars = [ch for ch in cleaned if "\u4e00" <= ch <= "\u9fff"]
    for i in range(len(cjk_chars) - 1):
        shingles.add(cjk_chars[i] + cjk_chars[i + 1])
    for tok in _ALNUM_RE.findall(low):
        shingles.add(tok)
    if not shingles and cleaned:
        shingles.add(cleaned)
    return frozenset(shingles)


def _jaccard(a: set[str] | frozenset[str], b: set[str] | frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / (len(a) + len(b) - inter)


_GENERIC_ASCII_ENTITIES: frozenset[str] = frozenset(
    {
        "news", "data", "year", "time", "china", "report", "market", "stock", "price",
        "share", "bond", "rate", "fund", "bank", "corp", "group", "tech", "global",
        "world", "trade", "plan", "bill", "deal", "high", "growth", "sales", "index",
    }
)


def _cluster_pairs_cross_source(
    pairs: list[tuple[L0Event, L1Fact]],
    jaccard_threshold: float = 0.34,
    story_entity_threshold: float = 0.20,
) -> tuple[list[tuple[L0Event, L1Fact, int]], int]:
    """Merge multi-source re-posts & rephrased same-story articles via inverted token/entity index."""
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
    shingle_index: dict[tuple[str, str], list[int]] = defaultdict(list)
    entity_index: dict[tuple[str, str], list[int]] = defaultdict(list)
    merged_count = 0

    for ev, fact in ordered:
        text = fact.fact_summary.strip() or ev.title
        shingles = _text_shingles(text)
        sel_shingles = frozenset(sh for sh in shingles if sh not in _COMMON_STOP_SHINGLES) or shingles
        index_shingles = list(sel_shingles)
        pol = _effective_polarity(fact)
        entities_lc = {
            e.strip().lower()
            for e in (*fact.entities, *(t for t in fact.linked_targets if t and t[0].isdigit()))
            if e and e.strip()
        }
        # Also harvest distinctive ASCII brand/product tokens (e.g. nscale, blackwell, azure)
        for tok in _ALNUM_RE.findall(text.lower()):
            if len(tok) >= 4 and tok.isalpha() and tok not in _COMMON_STOP_SHINGLES and tok not in _GENERIC_ASCII_ENTITIES:
                entities_lc.add(tok)
        nums_lc = {n.strip().lower() for n in fact.key_numbers if n.strip()}
        ev_pub_dt = parse_iso_utc8(ev.published_at)
        ev_cap_dt = parse_iso_utc8(ev.captured_at)

        # Gather candidate clusters via selective shingles + shared entity posting lists.
        # Skip saturated common-bigram lists (>=64) on normal headlines and require >=1 shared shingle
        # before expanding frequent entity lists (>16 postings) to keep large rolling windows linear.
        cand_hits: dict[int, int] = {}
        n_idx_sh = len(index_shingles)
        for sh in index_shingles:
            plist = shingle_index.get((pol, sh))
            if not plist or (n_idx_sh > 8 and len(plist) >= 64):
                continue
            for cidx in plist:
                cand_hits[cidx] = cand_hits.get(cidx, 0) + 1
        min_overlap = 1 if n_idx_sh <= 5 else 2
        cand_set = {cidx for cidx, cnt in cand_hits.items() if cnt >= min_overlap}
        if entities_lc:
            for ent in entities_lc:
                elist = entity_index.get((pol, ent))
                if not elist:
                    continue
                if len(elist) <= 16:
                    cand_set.update(elist)
                elif cand_hits:
                    for cidx in elist:
                        if cidx in cand_hits:
                            cand_set.add(cidx)

        matched_idx: int | None = None
        for idx in sorted(cand_set):
            cl = clusters[idx]
            c_fact: L1Fact = cl[1]
            c_shingles: frozenset[str] = cl[2]
            c_entities: set[str] = cl[3]
            c_nums: set[str] = cl[4]
            c_sel_shingles: frozenset[str] = cl[9]
            sim = _jaccard(shingles, c_shingles)
            if sim >= jaccard_threshold:
                matched_idx = idx
                break
            time_gap_h = abs((ev_cap_dt - cl[7]).total_seconds()) / 3600.0
            shared_sel = len(sel_shingles & c_sel_shingles)
            min_sel = min(len(sel_shingles), len(c_sel_shingles))
            overlap_sel = (shared_sel / min_sel) if min_sel > 0 else 0.0
            # Rephrased short-vs-long coverage of the same story within 48h (e.g. 6 agencies condemning same bill)
            if time_gap_h <= 48.0 and min_sel >= 5 and shared_sel >= 4 and overlap_sel >= 0.48:
                matched_idx = idx
                break
            shared_ent = entities_lc & c_entities if (entities_lc and c_entities) else set()
            if shared_ent:
                # Within 36h: same company/entity + shared number OR same event_type with moderate overlap
                if nums_lc and (nums_lc & c_nums) and sim >= 0.14:
                    matched_idx = idx
                    break
                if time_gap_h <= 36.0:
                    if (
                        sim >= story_entity_threshold
                        or (shared_sel >= 3 and overlap_sel >= 0.30)
                    ) and (
                        c_fact.event_type == fact.event_type
                        or len(shared_ent) >= 2
                        or fact.event_type in ("risk_negative", "policy_macro", "major_order")
                    ):
                        matched_idx = idx
                        break
                    # Same stock code + same risk_negative within 24h (e.g. 5 headlines on CSRC investigation)
                    if (
                        time_gap_h <= 24.0
                        and fact.event_type == "risk_negative"
                        and c_fact.event_type == "risk_negative"
                        and any(e[0].isdigit() for e in shared_ent)
                        and sim >= 0.12
                    ):
                        matched_idx = idx
                        break

        if matched_idx is not None:
            cl = clusters[matched_idx]
            cl[5].add(ev.source)
            cl[8] += 1
            if ev_pub_dt < cl[6]:
                cl[6] = ev_pub_dt
                cl[0] = replace(cl[0], published_at=ev.published_at)
            if ev_cap_dt < cl[7]:
                cl[7] = ev_cap_dt
                cl[0] = replace(cl[0], captured_at=ev.captured_at)
            merged_count += 1
        else:
            new_idx = len(clusters)
            clusters.append(
                [ev, fact, shingles, entities_lc, nums_lc, {ev.source}, ev_pub_dt, ev_cap_dt, 1, sel_shingles]
            )
            for sh in index_shingles:
                posting = shingle_index[(pol, sh)]
                if len(posting) < 64:
                    posting.append(new_idx)
            for ent in entities_lc:
                ent_posting = entity_index[(pol, ent)]
                if len(ent_posting) < 64:
                    ent_posting.append(new_idx)

    result = [(cl[0], cl[1], max(len(cl[5]), cl[8])) for cl in clusters]
    return result, merged_count


def dedupe_story_pairs(
    pairs: list[tuple[L0Event, L1Fact]],
    jaccard_threshold: float = 0.34,
) -> list[tuple[L0Event, L1Fact, int]]:
    """Public helper to collapse same-story multi-source duplicates for digests & views."""
    clustered, _ = _cluster_pairs_cross_source(
        pairs,
        jaccard_threshold=jaccard_threshold,
        story_entity_threshold=0.20,
    )
    return clustered


def _resolve_sentiment_sectors(
    ev: L0Event,
    fact: L1Fact,
    sector_map: SectorMap,
) -> list[str]:
    cache = getattr(sector_map, "_sentiment_sector_cache", None)
    cache_key: tuple[Any, ...] | None = None
    if cache is not None:
        cache_key = (
            ev.event_id,
            fact.extracted_at,
            ev.source,
            ev.title,
            ev.snippet,
            fact.fact_summary,
            fact.a_share_link_level,
            fact.impact_scope,
            fact.event_type,
            fact.origin_market,
            fact.fact_polarity,
            tuple(fact.sectors),
            tuple(fact.linked_targets),
        )
        hit = cache.get(cache_key)
        if hit is not None:
            return list(hit)

    sectors: list[str] = []
    seen: set[str] = set()
    text_hint = f"{ev.title} {fact.fact_summary} {ev.snippet}"

    def _finish(res: list[str]) -> list[str]:
        if cache is not None and cache_key is not None:
            if len(cache) >= 65536:
                cache.clear()
            cache[cache_key] = tuple(res)
        return res

    # Hard guard: keep non-market entertainment trivia & non-financial military/civic skirmishes out of SW sectors
    if is_non_market_entertainment_noise(text_hint):
        return _finish([])
    if is_non_financial_local_incident(text_hint):
        return _finish([MACRO_FALLBACK_SECTOR] if fact.impact_scope == "macro" else [])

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

    # 2.5 Read-only supply-chain entity resolution for historical L1 records (e.g. Hon Hai/Foxconn -> 电子/计算机)
    sc_ctx = analyze_supply_chain_context(text_hint)
    if sc_ctx.matched_entities and not sectors:
        for sec in sc_ctx.inferred_sectors:
            _add(sec)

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

    return _finish(sectors)


def _compute_session_decay(
    fact: L1Fact,
    sessions_elapsed: float,
    retention_cfg: dict[str, Any],
) -> float:
    """Compute trading-session exponential decay gamma^tau (tau=0 during closed markets -> 1.0)."""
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

    return max(0.0, min(1.0, gamma)) ** float(sessions_elapsed)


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
    by_topic: dict[str, list[int]] = defaultdict(list)
    by_entity: dict[str, list[int]] = defaultdict(list)
    _topic_eligible = {"policy_macro", "risk_negative", "industry_supply"}

    for j in range(len(chrono)):
        newer = chrono[j]
        if j > 0:
            newer_text = f"{newer.summary} {newer.title}".lower()
            newer_has_rev_kw = any(kw in newer_text for kw in reversal_keywords)
            newer_conf = _CONF_RANK.get(newer.confirmation_level, 1)
            newer_topics = topic_cache[newer.event_id]
            newer_entities = entity_cache[newer.event_id]
            newer_shingles = shingle_cache[newer.event_id]

            topic_cands: set[int] = set()
            for t in newer_topics:
                topic_cands.update(by_topic.get(t, ()))
            entity_cands: set[int] = set()
            for ent in newer_entities:
                entity_cands.update(by_entity.get(ent, ()))

            if topic_cands or entity_cands:
                for i in sorted(topic_cands | entity_cands):
                    older = chrono[i]
                    if older.event_id in superseded_ids:
                        continue
                    if older.bull_delta <= 0.0 and older.bear_delta <= 0.0:
                        continue
                    if older.captured_at >= newer.captured_at:
                        continue

                    shared_topic = (i in topic_cands) and (older.event_type in _topic_eligible)
                    shared_entity_story = False
                    if not shared_topic and (i in entity_cands):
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

        if newer.bull_delta > 0.0 or newer.bear_delta > 0.0:
            if newer.event_type in _topic_eligible:
                for t in topic_cache[newer.event_id]:
                    bucket = by_topic[t]
                    if len(bucket) >= 180:
                        del bucket[:60]
                    bucket.append(j)
            for ent in entity_cache[newer.event_id]:
                bucket = by_entity[ent]
                if len(bucket) >= 180:
                    del bucket[:60]
                bucket.append(j)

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
    price_history: dict[str, list[dict[str, Any]]] | None = None,
    quotes: dict[str, dict[str, Any]] | None = None,
    market: str = "A_share",
) -> MarketSentimentSnapshot:
    """Deterministically aggregate L1 objective facts with continuous trading-time decay, magnitude & topic reversal."""
    rules = load_sentiment_rules(rules_path)
    smap = sector_map or SectorMap.load()
    rules_version = str(rules.get("version", "sentiment-v2"))

    fresh_cfg = rules.get("freshness", {})
    max_publish_lag_hours = float(fresh_cfg.get("max_publish_lag_hours", 48.0))
    official_policy_max_lag_hours = float(fresh_cfg.get("official_policy_max_publish_lag_hours", 168.0))
    lookback_days = resolve_continuous_lookback_days(rules)
    retention_cfg = rules.get("session_retention", {})
    min_eff_weight = float(retention_cfg.get("min_effective_weight", 0.02))

    spec = build_session_window_spec(date_str=date_str, window=window, lookback_days=lookback_days)
    resolved_as_of = as_of_utc8 or spec.as_of_utc8
    resolved_apply_decay = spec.apply_decay if apply_decay is None else apply_decay
    resolved_label = target_session_label or spec.target_session_label

    et_weights = rules.get("event_type_strength", {})
    conf_mults = rules.get("confirmation_multiplier", {})
    link_mults = rules.get("link_level_multiplier", {})
    scope_mults = rules.get("impact_scope_multiplier", {})
    unexp_cfg = rules.get("unexpected_multiplier", {})
    mag_mults = rules.get("magnitude_multiplier", {})
    asym_cfg = rules.get("polarity_asymmetry", {})
    dedup_cfg = rules.get("dedup", {})
    decay_cfg = rules.get("decay", {})
    priced_in_cfg = decay_cfg.get("priced_in") or {}
    rev_cfg = rules.get("reversal", {})
    pol_split = rules.get("polarity_split", {})
    sec_mults = rules.get("sector_multipliers", {})
    boiler_cfg = rules.get("boilerplate", {})
    sat_cfg = rules.get("saturation", {})

    decay_mode = str(decay_cfg.get("mode", "continuous")).strip().lower()
    open_digestion = float(decay_cfg.get("open_auction_digestion", 0.25))
    use_pub_anchor = bool(decay_cfg.get("use_published_anchor", True))
    pub_lag_weight = max(0.0, min(1.0, float(decay_cfg.get("published_lag_weight", 0.45))))
    fast_hl = max(0.1, float(decay_cfg.get("fast_half_life_sessions", 0.5)))
    slow_hl = max(1.0, float(decay_cfg.get("slow_half_life_sessions", 8.0)))

    priced_in_enabled = bool(priced_in_cfg.get("enabled", True)) and bool(price_history)
    priced_in_th = float(priced_in_cfg.get("threshold_pct", 1.5))
    priced_in_sens = float(priced_in_cfg.get("sensitivity", 0.25))
    priced_in_min = float(priced_in_cfg.get("min_factor", 0.35))

    bull_bias = float(asym_cfg.get("bull_bias", 1.0))
    bear_bias = float(asym_cfg.get("bear_bias", 1.08))
    jaccard_th = float(dedup_cfg.get("jaccard_threshold", 0.36))
    story_ent_th = float(dedup_cfg.get("story_entity_jaccard_threshold", 0.22))
    corrob_step = float(dedup_cfg.get("corroboration_step", 0.08))
    corrob_max = float(dedup_cfg.get("corroboration_max_extra", 0.24))

    routine_policy_mult = float(boiler_cfg.get("routine_policy_multiplier", 0.42))
    spray_exp = float(boiler_cfg.get("multi_sector_spray_exponent", 0.72))
    routine_policy_res = [
        re.compile(str(pat), re.IGNORECASE)
        for pat in boiler_cfg.get("routine_policy_patterns", [])
        if str(pat).strip()
    ]
    sector_slope = float(sat_cfg.get("sector_rank_slope", 0.16))
    macro_slope = float(sat_cfg.get("macro_rank_slope", 0.30))
    index_scale = float(sat_cfg.get("index_scale", 85.0))
    balance_scale = float(sat_cfg.get("balance_scale", 0.42))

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

    # Filter out noise and stale cold-start/historical articles (> 48h wire lag; 168h for backdated official policy docs)
    fresh_valid_pairs: list[tuple[L0Event, L1Fact]] = []
    stale_skipped = 0
    for ev, fact in pair_list:
        if fact is None or fact.is_noise:
            continue
        eff_max_lag = (
            official_policy_max_lag_hours
            if is_official_policy_source(ev.source)
            else max_publish_lag_hours
        )
        if eff_max_lag > 0 and publish_lag_hours(ev) > eff_max_lag:
            stale_skipped += 1
            continue
        fresh_valid_pairs.append((ev, fact))

    clustered, dedup_merged = _cluster_pairs_cross_source(
        fresh_valid_pairs,
        jaccard_threshold=jaccard_th,
        story_entity_threshold=story_ent_th,
    )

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
        eff_max_lag = (
            official_policy_max_lag_hours
            if is_official_policy_source(ev.source)
            else max_publish_lag_hours
        )
        # Dual-anchor: PIT visibility strictly uses captured_at; pre-capture lag receives partial staleness weight
        info_dt = (
            effective_info_timestamp(ev, max_publish_lag_hours=eff_max_lag)
            if use_pub_anchor
            else cap_utc8
        )
        sessions_elapsed = (
            count_completed_closes(cap_utc8, resolved_as_of, market=market)
            if resolved_apply_decay
            else 0
        )
        if resolved_apply_decay and decay_mode == "continuous":
            post_cap_elapsed = elapsed_trading_sessions(
                cap_utc8,
                resolved_as_of,
                market=market,
                open_auction_digestion=open_digestion,
            )
            pre_cap_elapsed = (
                elapsed_trading_sessions(
                    info_dt,
                    cap_utc8,
                    market=market,
                    open_auction_digestion=open_digestion,
                )
                if (use_pub_anchor and info_dt < cap_utc8 and pub_lag_weight > 0.0)
                else 0.0
            )
            trading_elapsed = round(post_cap_elapsed + pub_lag_weight * pre_cap_elapsed, 6)
        else:
            trading_elapsed = float(sessions_elapsed)
        decay_factor = (
            _compute_session_decay(fact, trading_elapsed, retention_cfg)
            if resolved_apply_decay
            else 1.0
        )
        if resolved_apply_decay and trading_elapsed > 0 and decay_factor < min_eff_weight:
            continue

        headline = fact.fact_summary.strip() or ev.title
        text_for_sc = f"{ev.title} {headline} {ev.snippet}"
        if is_non_market_entertainment_noise(text_for_sc):
            continue

        sectors = _resolve_sentiment_sectors(ev, fact, smap)
        if not sectors:
            continue

        if trading_elapsed < 0.05:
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

        is_it_recovery_or_patch = is_routine_it_patch_or_recovery(text_for_sc)
        sc_ctx = analyze_supply_chain_context(
            text_for_sc,
            is_unexpected=fact.is_unexpected,
            event_type=fact.event_type,
        )
        primary_sc = sc_ctx.primary_entity

        base = float(et_weights.get(fact.event_type, 10.0))
        c_mul = float(conf_mults.get(fact.confirmation_level, 1.0))
        eff_link_level = fact.a_share_link_level
        l_mul = float(link_mults.get(eff_link_level, 1.0))
        has_industry_sectors = any(s != MACRO_FALLBACK_SECTOR for s in sectors)
        if fact.impact_scope == "macro":
            # Global/domestic macro decisions keep full authority on macro view,
            # while avoiding overpowering direct industry catalysts when sprayed into industry buckets.
            if fact.confirmation_level == "official":
                l_mul = max(l_mul, 0.85 if has_industry_sectors else 1.0)
            elif fact.confirmation_level == "media_reported":
                l_mul = max(l_mul, 0.72 if has_industry_sectors else 0.85)
        elif not is_it_recovery_or_patch and eff_link_level == "theme_only" and sc_ctx.matched_entities:
            # Read-only supply-chain fixup for historical frozen L1 rows (e.g. Foxconn -> 601138.SH)
            eff_link_level = "core_supply_chain" if sc_ctx.inferred_stocks else eff_link_level
            l_mul = max(l_mul, float(link_mults.get("core_supply_chain", 1.15)))

        eff_impact_scope = fact.impact_scope
        sc_mul = float(scope_mults.get(eff_impact_scope, 1.0))
        if (
            not is_it_recovery_or_patch
            and sc_ctx.matched_entities
            and sc_ctx.is_major_supply_chain_shock
            and eff_impact_scope == "company"
        ):
            eff_impact_scope = "industry"
            sc_mul = max(sc_mul, float(scope_mults.get("industry", 1.0)))
        elif (
            not is_it_recovery_or_patch
            and pol == "positive"
            and eff_impact_scope == "company"
            and _MAJOR_PROFIT_CATALYST_RE.search(text_for_sc)
        ):
            # Blockbuster profit/subsidy/order catalyst (>=20% profit or >=10亿) moves its sector ETF
            base = max(base, float(et_weights.get("earnings_surprise", 28.0)))
            sc_mul = max(sc_mul, 0.85)
            if resolved_apply_decay and trading_elapsed > 0:
                earn_gamma = float(retention_cfg.get("earnings_surprise", 0.58))
                if fact.confirmation_level == "rumor_or_commentary":
                    earn_gamma *= float(retention_cfg.get("rumor_multiplier", 0.55))
                decay_factor = max(decay_factor, max(0.0, min(1.0, earn_gamma)) ** trading_elapsed)
        elif not is_it_recovery_or_patch and fact.event_type == "risk_negative" and eff_impact_scope == "company":
            if fact.confirmation_level == "official" and eff_link_level == "direct_company":
                sc_mul = max(sc_mul, 0.52)
            else:
                sc_mul = max(sc_mul, 0.34)

        u_mul = float(
            unexp_cfg.get("unexpected_true", 1.22)
            if fact.is_unexpected
            else unexp_cfg.get("unexpected_false", 0.92)
        )
        n_mul = float(unexp_cfg.get("has_key_numbers_bonus", 1.08)) if fact.key_numbers else 1.0
        mag_assess = assess_event_magnitude(
            fact,
            title=ev.title,
            snippet=ev.snippet,
            tier_multipliers=mag_mults or None,
        )
        mag_mul = mag_assess.multiplier if mag_mults else 1.0
        corrob_mul = 1.0 + min(corrob_max, corrob_step * max(0, source_count - 1))

        local_incident_mul = 0.28 if is_non_financial_local_incident(f"{ev.title} {headline}") else 1.0
        if is_it_recovery_or_patch:
            # Routine CVE patches & "99.99% recovered" IT outage updates are not fresh bearish equity shocks
            local_incident_mul = min(local_incident_mul, 0.12)
        policy_boiler_mul = 1.0
        if (
            fact.event_type in ("policy_macro", "other")
            and not fact.key_numbers
            and routine_policy_res
            and any(rx.search(text_for_sc) for rx in routine_policy_res)
        ):
            policy_boiler_mul = routine_policy_mult
        shock_mul = 1.0
        if not is_it_recovery_or_patch and sc_ctx.shock_category:
            if pol == "positive" and sc_ctx.shock_category in ("capex_order", "price_hike_tight"):
                shock_mul = sc_ctx.shock_severity_mult
            elif sc_ctx.matched_entities or sc_ctx.materiality_status == "operational_halt":
                shock_mul = sc_ctx.shock_severity_mult
                if pol == "negative":
                    shock_mul = min(shock_mul, 1.22)

        magnitude = (
            base
            * c_mul
            * l_mul
            * sc_mul
            * u_mul
            * n_mul
            * mag_mul
            * corrob_mul
            * decay_factor
            * local_incident_mul
            * policy_boiler_mul
            * shock_mul
        )
        split_pair = pol_split.get(pol, [0.0, 0.0])
        raw_bull = magnitude * float(split_pair[0]) * bull_bias
        raw_bear = magnitude * float(split_pair[1]) * bear_bias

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
            a_share_link_level=eff_link_level,
            key_numbers=list(fact.key_numbers),
            tags=list(fact.tags),
            bull_delta=raw_bull,
            bear_delta=raw_bear,
            impact_scope=eff_impact_scope,
            source_count=source_count,
            sessions_elapsed=sessions_elapsed,
            decay_factor=decay_factor,
            trading_sessions_elapsed=trading_elapsed,
            priced_in_factor=1.0,
            magnitude_tier=mag_assess.tier,
            magnitude_multiplier=mag_mul,
            entities=list(fact.entities),
            topics=topics,
            source_tier=src_tier,
            source_tier_label=src_tier_lbl,
            origin_publisher=orig_pub,
            publish_lag_min=lag_min,
            shock_category=sc_ctx.shock_category,
            shock_label=sc_ctx.shock_label,
            supply_chain_entity=primary_sc.name if primary_sc else "",
            supply_chain_role=primary_sc.role_zh if primary_sc else "",
            a_share_stocks=list(sc_ctx.inferred_stocks),
            reverse_sectors=list(sc_ctx.reverse_sectors),
            materiality_label=sc_ctx.materiality_label or mag_assess.reason,
        )
        base_entries.append((base_contrib, sectors))

    # Global cross-sector policy/macro reversal detection (so a macro tariff pause supersedes sector threats too)
    superseded_count = _apply_topic_reversals(
        [b for b, _ in base_entries],
        reversal_keywords=rev_keywords,
        auth_factor=auth_override,
        contested_factor=contested_override,
    )

    ph_map = price_history or {}
    q_map = quotes or {}
    buckets: dict[str, list[SectorEventContribution]] = defaultdict(list)
    for base_c, sectors in base_entries:
        ind_sector_cnt = sum(1 for s in sectors if s != MACRO_FALLBACK_SECTOR)
        spray_mul = 1.0
        if (
            ind_sector_cnt >= 3
            and spray_exp > 0
            and (
                (base_c.event_type in ("policy_macro", "other") and not base_c.key_numbers)
                or (base_c.event_type == "risk_negative" and base_c.a_share_link_level != "direct_company")
            )
        ):
            spray_mul = 1.0 / (ind_sector_cnt**spray_exp)
        ev_open_d = effective_open_date(parse_iso_utc8(base_c.captured_at), market=market) if priced_in_enabled else None
        for sec in sectors:
            sec_cfg = sec_mults.get(sec, {})
            eff_spray = spray_mul if sec != MACRO_FALLBACK_SECTOR else 1.0
            pi_factor = 1.0
            if priced_in_enabled and ev_open_d is not None and resolved_apply_decay:
                sec_def_pi = smap.by_name.get(sec)
                series_key = (
                    "CSI300"
                    if sec == MACRO_FALLBACK_SECTOR
                    else (f"ETF_{sec_def_pi.etf_symbol}" if (sec_def_pi and sec_def_pi.etf_symbol) else "")
                )
                sec_bars = ph_map.get(series_key) if series_key else None
                if sec_bars:
                    pi_factor = compute_priced_in_factor(
                        base_c.fact_polarity,
                        ev_open_d,
                        resolved_as_of,
                        sec_bars,
                        market=market,
                        live_quote=q_map.get(series_key),
                        threshold_pct=priced_in_th,
                        sensitivity=priced_in_sens,
                        min_factor=priced_in_min,
                    )
            s_bull = base_c.bull_delta * float(sec_cfg.get("bull", 1.0)) * eff_spray * pi_factor
            s_bear = base_c.bear_delta * float(sec_cfg.get("bear", 1.0)) * eff_spray * pi_factor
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
                    trading_sessions_elapsed=base_c.trading_sessions_elapsed,
                    priced_in_factor=pi_factor,
                    magnitude_tier=base_c.magnitude_tier,
                    magnitude_multiplier=base_c.magnitude_multiplier,
                    superseded=base_c.superseded,
                    superseded_by=base_c.superseded_by,
                    entities=list(base_c.entities),
                    topics=list(base_c.topics),
                    source_tier=base_c.source_tier,
                    source_tier_label=base_c.source_tier_label,
                    origin_publisher=base_c.origin_publisher,
                    publish_lag_min=base_c.publish_lag_min,
                    shock_category=base_c.shock_category,
                    shock_label=base_c.shock_label,
                    supply_chain_entity=base_c.supply_chain_entity,
                    supply_chain_role=base_c.supply_chain_role,
                    a_share_stocks=list(base_c.a_share_stocks),
                    reverse_sectors=list(base_c.reverse_sectors),
                    materiality_label=base_c.materiality_label,
                )
            )

    _cn_disp_re = re.compile(
        r"中国|国产|A股|沪深|科创|央企|国务院|财政部|人民银行|发改委|工信部|卫健委|医保局|统计局|证监会|"
        r"华为|昇腾|DeepSeek|深度求索|比亚迪|宁德时代|中芯|寒武纪|海光|腾讯|阿里|字节|小米|中船|商飞",
        re.IGNORECASE,
    )
    _weak_foreign_disp_re = re.compile(
        r"美国最高法院.*苹果|Masimo|Apple\s*Watch|WhatsApp.*(?:SIM|Meta|印度)|美印签署贸易协议|津巴布韦|BancFirst|肯尼亚央行|香港学生宿位",
        re.IGNORECASE,
    )

    def _display_rank_score(c: SectorEventContribution) -> float:
        raw_imp = c.bull_delta + c.bear_delta
        fresh_ok = c.is_fresh or (bool(date_str) and is_fresh_for_trading_day(c.captured_at, date_str, market=market))
        fresh_lift = 1.55 if (fresh_ok and raw_imp >= 5.0) else 1.0
        rel_mul = 1.0
        if market == "A_share":
            blob_d = f"{c.summary} {c.title}"
            if _weak_foreign_disp_re.search(blob_d):
                rel_mul = 0.45
            elif _cn_disp_re.search(blob_d):
                rel_mul = 1.24
            if c.magnitude_tier == "blockbuster":
                rel_mul *= 1.18
        return raw_imp * fresh_lift * rel_mul

    sector_rows: list[SectorSentimentRow] = []
    for sec, contribs in buckets.items():
        # Active high-impact events first with overnight-fresh & A-share relevance display lift (aggregation math unchanged)
        contribs.sort(
            key=lambda c: (
                1 if c.superseded else 0,
                -_display_rank_score(c),
                c.captured_at,
            )
        )
        slope = macro_slope if sec == MACRO_FALLBACK_SECTOR else sector_slope
        bull = _saturate_side_sum([c.bull_delta for c in contribs], slope)
        bear = _saturate_side_sum([c.bear_delta for c in contribs], slope)
        net = bull - bear
        denom = max(1.0, index_scale + balance_scale * (bull + bear))
        s_index = 100.0 * math.tanh(net / denom)

        # Multi-horizon fast (impulse) and slow (trend) indices derived cleanly from continuous trading age
        if resolved_apply_decay:
            fast_bull_deltas = [
                (c.bull_delta / max(1e-6, c.decay_factor)) * (0.5 ** (c.trading_sessions_elapsed / fast_hl))
                for c in contribs
                if c.bull_delta > 0.0
            ]
            fast_bear_deltas = [
                (c.bear_delta / max(1e-6, c.decay_factor)) * (0.5 ** (c.trading_sessions_elapsed / fast_hl))
                for c in contribs
                if c.bear_delta > 0.0
            ]
            slow_bull_deltas = [
                (c.bull_delta / max(1e-6, c.decay_factor)) * (0.5 ** (c.trading_sessions_elapsed / slow_hl))
                for c in contribs
                if c.bull_delta > 0.0
            ]
            slow_bear_deltas = [
                (c.bear_delta / max(1e-6, c.decay_factor)) * (0.5 ** (c.trading_sessions_elapsed / slow_hl))
                for c in contribs
                if c.bear_delta > 0.0
            ]
            fb = _saturate_side_sum(fast_bull_deltas, slope)
            fr = _saturate_side_sum(fast_bear_deltas, slope)
            sb = _saturate_side_sum(slow_bull_deltas, slope)
            sr = _saturate_side_sum(slow_bear_deltas, slope)
            fast_idx = 100.0 * math.tanh((fb - fr) / max(1.0, index_scale + balance_scale * (fb + fr)))
            slow_idx = 100.0 * math.tanh((sb - sr) / max(1.0, index_scale + balance_scale * (sb + sr)))
        else:
            fast_idx = s_index
            slow_idx = s_index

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
                sentiment_index=round(s_index, 1),
                fast_index=round(fast_idx, 1),
                slow_index=round(slow_idx, 1),
                pos_count=pos_c,
                neg_count=neg_c,
                mixed_count=mix_c,
                neu_count=neu_c,
                total_count=len(contribs),
                regime=_classify_regime(bull, bear, net),
                events=contribs,
            )
        )

    # Cross-sectional standardization (Z-score & percentile rank) across industry sectors (market-neutral)
    ind_sector_rows = [r for r in sector_rows if r.sector != MACRO_FALLBACK_SECTOR]
    if len(ind_sector_rows) >= 2:
        vals = [r.sentiment_index for r in ind_sector_rows]
        mu = sum(vals) / len(vals)
        var = sum((v - mu) ** 2 for v in vals) / len(vals)
        sd = math.sqrt(var)
        n_ind = len(ind_sector_rows)
        for r in ind_sector_rows:
            r.cs_zscore = round((r.sentiment_index - mu) / sd, 3) if sd > 1e-6 else 0.0
            less = sum(1 for v in vals if v < r.sentiment_index)
            equal = sum(1 for v in vals if v == r.sentiment_index)
            r.cs_rank_pct = round(((less + 0.5 * equal) / n_ind) * 100.0, 1)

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
    market_denom = max(1.0, index_scale * 2.5 + balance_scale * (bull_total + bear_total))
    market_s_index = 100.0 * math.tanh(net_total / market_denom)
    macro_overview = _build_macro_overview(
        base_entries=base_entries,
        sector_rows=sector_rows,
        macro_slope=macro_slope,
    )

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
        market_sentiment_index=round(market_s_index, 1),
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
    quotes: dict[str, dict[str, Any]] | None = None,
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

    q_map = quotes or {}

    def _fmt_line(row: SectorSentimentRow) -> str:
        icon = _row_direction_icon(row)
        label = html.escape(_COMPACT_SECTOR_LABELS.get(row.sector, row.sector))
        net_int = int(round(row.net_score))
        net_str = f"{net_int:+d}" if net_int != 0 else "0"
        bull_i = int(round(row.bull_score))
        bear_i = int(round(row.bear_score))
        etf_note = ""
        if row.etf_symbol and row.etf_symbol != "-" and (eq := q_map.get(f"ETF_{row.etf_symbol}")):
            chg = eq.get("change_pct")
            if chg is not None:
                etf_note = f" · 实盘<code>{float(chg):+.1f}%</code>"
        return (
            f"{icon} <b>{label}</b> · <code>{html.escape(row.regime)}</code> · "
            f"<b>{net_str}</b>（+{bull_i}/-{bear_i}）{etf_note}"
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


def render_sentiment_markdown_table(
    snapshot: MarketSentimentSnapshot,
    quotes: dict[str, dict[str, Any]] | None = None,
) -> str:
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

    q_map = quotes or {}
    target_note = f" | 🎯 {snapshot.target_session_label}" if snapshot.target_session_label else ""
    lines = [
        f"## 0. 分行业多空催化温度（{snapshot.market_regime} · 情绪指数 `{snapshot.market_sentiment_index:+.1f}` · `{snapshot.rules_version}`）",
        "",
        f"> 去重后极性：🟢 **{snapshot.pos_total}** | 🔴 **{snapshot.neg_total}** | 🟡 **{snapshot.mixed_total}** | ⚪ **{snapshot.neu_total}**（{' · '.join(meta_bits)}）{target_note}",
        "",
        "| 行业 | 基准ETF | ETF当日 | 情绪指数 | 利多/利空 | 净分 | 有效样本(多/空/混/中) | 状态 |",
        "|---|---|---:|---:|---:|---:|---|---|",
    ]
    for r in active:
        net_int = int(round(r.net_score))
        net_str = f"{net_int:+d}" if net_int != 0 else "0"
        idx_str = f"{r.sentiment_index:+.1f}"
        if r.etf_name and r.etf_symbol and r.etf_symbol != "-":
            etf_cell = f"{r.etf_name}{'(代理)' if r.etf_is_proxy else ''} `{r.etf_symbol}`"
        else:
            etf_cell = f"`{r.etf_symbol}`"
        etf_chg = "-"
        if r.etf_symbol and r.etf_symbol != "-" and (eq := q_map.get(f"ETF_{r.etf_symbol}")):
            if eq.get("change_pct") is not None:
                etf_chg = f"`{float(eq['change_pct']):+.2f}%`"
        elif r.sector == MACRO_FALLBACK_SECTOR and (cq := q_map.get("CSI300")):
            if cq.get("change_pct") is not None:
                etf_chg = f"沪深300 `{float(cq['change_pct']):+.2f}%`"
        lines.append(
            f"| {r.sector} | {etf_cell} | {etf_chg} | `{idx_str}` | +{r.bull_score:.0f}/-{r.bear_score:.0f} | "
            f"**{net_str}** | {r.pos_count}/{r.neg_count}/{r.mixed_count}/{r.neu_count} | {r.regime} |"
        )
    lines.append("")
    return "\n".join(lines)


def compute_sector_heat_baselines(
    pairs: list[tuple[L0Event, L1Fact | None]],
    *,
    target_date: str,
    sector_map: SectorMap | None = None,
    min_prior_days: int = 3,
    max_prior_days: int = 30,
    as_of_utc8: datetime | None = None,
) -> dict[str, Any]:
    """Compute PIT trailing daily attention baselines & burst ratios per CN SW sector and US core sector.

    When `as_of_utc8` is provided, aggregates over continuous trailing 24-hour buckets
    `(as_of - 24h*(k+1), as_of - 24h*k]` (zero midnight drop-off at 09:30 AM!).
    When `as_of_utc8` is None, falls back to calendar-day bucketing on `target_date`.
    """
    from event_radar.dual_market import (
        _US_GLOBAL_ANCHOR_RE,
        US_SECTOR_SPECS,
        _match_us_keyword,
    )

    smap = sector_map or SectorMap.load()
    cn_daily: dict[str, dict[str, float]] = {}
    us_daily: dict[str, dict[str, float]] = {}
    seen_ids: set[str] = set()
    dates_seen: set[str] = set()
    bucket_indices_seen: set[int] = set()

    for ev, fact in pairs:
        if fact is None or fact.is_noise or ev.event_id in seen_ids:
            continue
        seen_ids.add(ev.event_id)
        if as_of_utc8 is not None:
            cap_dt = parse_iso_utc8(ev.captured_at)
            delta_hours = (as_of_utc8 - cap_dt).total_seconds() / 3600.0
            if delta_hours < 0.0:
                continue
            b_idx = int(delta_hours // 24.0)
            if b_idx > max_prior_days:
                continue
            bucket_key = str(b_idx)
        else:
            d = str(ev.captured_at or "")[:10]
            if len(d) != 10 or d > target_date:
                continue
            bucket_key = d
        blob = f"{fact.fact_summary} {ev.title} {ev.snippet}"
        if is_non_market_entertainment_noise(blob) or is_non_financial_local_incident(blob):
            continue
        if as_of_utc8 is not None:
            bucket_indices_seen.add(int(bucket_key))
        else:
            dates_seen.add(bucket_key)

        w = 1.0
        if fact.is_unexpected:
            w *= 1.30
        if fact.confirmation_level == "official":
            w *= 1.20
        if fact.impact_scope == "company":
            w *= 0.35
        if is_routine_it_patch_or_recovery(blob):
            w *= 0.15

        secs = _resolve_sentiment_sectors(ev, fact, smap)
        cn_bucket = cn_daily.setdefault(bucket_key, {})
        for sec in secs:
            if sec and sec != MACRO_FALLBACK_SECTOR:
                cn_bucket[sec] = cn_bucket.get(sec, 0.0) + w

        is_us_rel = fact.origin_market in ("US_tech", "Global_macro") or (
            not ev.source.startswith("cninfo:") and bool(_US_GLOBAL_ANCHOR_RE.search(blob))
        )
        if is_us_rel:
            blob_lower = blob.lower()
            scored_us: list[tuple[int, str]] = []
            for spec in US_SECTOR_SPECS:
                hits = sum(1 for kw in spec["keywords"] if _match_us_keyword(blob, blob_lower, kw))
                if hits > 0:
                    scored_us.append((hits, str(spec["id"])))
            if scored_us:
                scored_us.sort(key=lambda x: -x[0])
                us_bucket = us_daily.setdefault(bucket_key, {})
                for _, sid in scored_us[:2]:
                    us_bucket[sid] = us_bucket.get(sid, 0.0) + w

    if as_of_utc8 is not None:
        cur_key = "0"
        prior_keys = [str(idx) for idx in sorted(bucket_indices_seen) if 1 <= idx <= max_prior_days]
    else:
        cur_key = target_date
        prior_keys = [d for d in sorted(dates_seen) if d < target_date][-max_prior_days:]
    n_prior = len(prior_keys)
    if n_prior < min_prior_days:
        return {"cn": {}, "us": {}, "prior_days": n_prior}

    def _summarize(daily_map: dict[str, dict[str, float]], keys: set[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        cur_day_map = daily_map.get(cur_key, {})
        for k in keys:
            prior_sum = sum(daily_map.get(pk, {}).get(k, 0.0) for pk in prior_keys)
            prior_mean = prior_sum / float(n_prior)
            # Bayesian shrinkage with pseudo-count=2 days @ 1.6 weight and floor=1.8
            smoothed_base = max(1.8, (prior_sum + 3.2) / float(n_prior + 2))
            cur_w = float(cur_day_map.get(k, 0.0))
            ratio = round(cur_w / smoothed_base, 2)
            if ratio >= 3.0 and cur_w >= 4.0:
                status, label = "surge", "🔥 罕见爆发"
            elif ratio >= 1.8 and cur_w >= 3.0:
                status, label = "burst", "⚡ 热度异动"
            elif ratio <= 0.40 and prior_mean >= 3.0:
                status, label = "cool", "❄️ 明显降温"
            else:
                status, label = "normal", ""
            out[k] = {
                "ratio": ratio,
                "cur_w": round(cur_w, 1),
                "base_w": round(smoothed_base, 1),
                "prior_days": n_prior,
                "status": status,
                "label": label,
            }
        return out

    cn_keys = set(smap.by_name.keys())
    us_keys = {str(spec["id"]) for spec in US_SECTOR_SPECS}
    return {
        "cn": _summarize(cn_daily, cn_keys),
        "us": _summarize(us_daily, us_keys),
        "prior_days": n_prior,
    }

