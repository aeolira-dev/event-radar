"""Zero-LLM Dual-Market (CN A-Share vs US/Global) macro & sector intelligence engine.

Computes strictly objective, rule-based mood gauges and market-aligned sector
breakdowns from immutable L0 + L1 JSONL archives, separating:
- Global cross-market macro mood (rates, FX, geopolitics, commodities)
- China / A-share dedicated macro mood + 5-group Shenwan 31-sector ETF breakdown
- US / Global dedicated macro mood + 6 core US sector ETF & flagship breakdown
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from event_radar.impact import _classify_alignment, _quote_1d_and_5d
from event_radar.models import L0Event, L1Fact, parse_iso_utc8
from event_radar.provenance import (
    classify_source_tier,
    compute_publish_lag_minutes,
    extract_origin_publisher,
    is_non_financial_local_incident,
    is_non_market_entertainment_noise,
    source_tier_label,
)
from event_radar.sentiment import (
    _CN_EXPLICIT_ANCHORS,
    _FOREIGN_FIN_EXCLUSIONS,
    MarketSentimentSnapshot,
    _classify_macro_regime,
    _classify_regime,
    _saturate_side_sum,
    load_sentiment_rules,
)
from event_radar.sessions import count_completed_closes

# Global cross-market pricing anchors displayed in the top Global Macro strip
_GLOBAL_MACRO_QUOTE_SPECS: tuple[tuple[str, str, str], ...] = (
    ("US10Y", "10Y 美债", "global_rates_bonds"),
    ("DXY", "美元指数 DXY", "fx_usd_cnh"),
    ("USDCNH", "离岸人民币", "fx_usd_cnh"),
    ("VIX", "恐慌 VIX", "global_risk_vix"),
    ("BRENT", "布伦特原油", "crude_oil_gas"),
    ("XAU", "COMEX 黄金", "gold_precious"),
    ("LME_CU", "LME 伦铜", "industrial_metals"),
)

# Left column (CN / A-share) benchmark tape
_CN_BENCHMARK_SPECS: tuple[tuple[str, str, str], ...] = (
    ("CSI300", "沪深300", "cn_hk_equities"),
    ("SHCOMP", "上证指数", "cn_hk_equities"),
    ("CYB", "创业板指", "cn_hk_equities"),
    ("HSTECH", "恒生科技", "cn_hk_equities"),
    ("CN10Y_ETF", "十年国债ETF", "global_rates_bonds"),
    ("USDCNH", "离岸人民币", "fx_usd_cnh"),
)

# Right column (US / Global) benchmark tape
_US_BENCHMARK_SPECS: tuple[tuple[str, str, str], ...] = (
    ("NDX", "纳斯达克", "us_global_equities"),
    ("SPX", "标普500", "us_global_equities"),
    ("SOX", "费城半导体", "sector_ai_semi"),
    ("US_QQQ", "纳指100 ETF", "us_global_equities"),
    ("VIX", "恐慌 VIX", "global_risk_vix"),
    ("US10Y", "10Y 美债", "global_rates_bonds"),
)

# Investor-friendly grouping of Shenwan 2021 31 L1 sectors for Left Column
CN_SECTOR_GROUPS: tuple[dict[str, Any], ...] = (
    {
        "id": "cn_tech",
        "icon": "💻",
        "name": "科技与 AI 算力",
        "sectors": ("电子", "通信", "计算机", "传媒"),
    },
    {
        "id": "cn_resources",
        "icon": "⛏️",
        "name": "周期与上游资源",
        "sectors": ("有色金属", "石油石化", "基础化工", "煤炭", "钢铁"),
    },
    {
        "id": "cn_mfg",
        "icon": "⚡",
        "name": "先进制造与出海",
        "sectors": ("电力设备", "汽车", "机械设备", "国防军工", "交通运输"),
    },
    {
        "id": "cn_fin_prop",
        "icon": "🏦",
        "name": "金融地产与公用红利",
        "sectors": ("银行", "非银金融", "房地产", "建筑装饰", "建筑材料", "公用事业", "环保"),
    },
    {
        "id": "cn_domestic",
        "icon": "🩺",
        "name": "医药与内需消费",
        "sectors": (
            "医药生物",
            "食品饮料",
            "家用电器",
            "商贸零售",
            "社会服务",
            "农林牧渔",
            "轻工制造",
            "纺织服饰",
            "美容护理",
            "综合",
        ),
    },
)

# Right Column: 6 Core US Market Sectors with real US ETF + flagship tickers
US_SECTOR_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": "us_ai_semi",
        "icon": "🤖",
        "name": "AI 算力与半导体",
        "subtitle": "GPU · 晶圆代工 · 光刻机 · HBM存储 · 光互联",
        "etf_key": "US_SMH",
        "etf_fallback": "SOX",
        "etf_label": "SMH / SOX",
        "tickers": ("NVDA", "TSM", "ASML", "AVGO", "AMD", "MU"),
        "macro_node": "sector_ai_semi",
        "keywords": (
            "nvidia",
            "英伟达",
            "tsmc",
            "台积电",
            "asml",
            "阿斯麦",
            "broadcom",
            "博通",
            "amd",
            "micron",
            "美光",
            "hbm",
            "cowos",
            "blackwell",
            "rubin",
            "gpu",
            "tpu",
            "semiconductor",
            "半导体",
            "晶圆",
            "光刻机",
            "费城半导体",
            "sox",
            "smci",
            "超微电脑",
            "arm",
            "intel",
            "英特尔",
            "高通",
            "qualcomm",
            "sk海力士",
            "存储芯片",
            "算力芯片",
        ),
    },
    {
        "id": "us_cloud_bigtech",
        "icon": "☁️",
        "name": "云计算与美股科技巨头",
        "subtitle": "北美云厂 Capex · 前沿大模型 · 软件与平台",
        "etf_key": "US_XLK",
        "etf_fallback": "NDX",
        "etf_label": "XLK / QQQ",
        "tickers": ("MSFT", "META", "GOOGL", "AAPL"),
        "macro_node": "us_global_equities",
        "keywords": (
            "microsoft",
            "微软",
            "meta",
            "alphabet",
            "google",
            "谷歌",
            "amazon",
            "亚马逊",
            "aws",
            "azure",
            "apple",
            "苹果",
            "openai",
            "anthropic",
            "claude",
            "gemini",
            "chatgpt",
            "oracle",
            "甲骨文",
            "palantir",
            "salesforce",
            "cloud capex",
            "云厂",
            "大模型",
            "纳斯达克",
            "nasdaq",
            "mag 7",
            "七巨头",
            "ai agent",
        ),
    },
    {
        "id": "us_energy_commodities",
        "icon": "🛢️",
        "name": "全球能源、贵金属与大宗",
        "subtitle": "国际原油 · 天然气 · 黄金白银 · 伦铜资源",
        "etf_key": "US_XLE",
        "etf_fallback": "BRENT",
        "etf_label": "XLE / 原油黄金",
        "tickers": ("BRENT", "WTI", "XAU", "XAG", "LME_CU", "US_NG"),
        "macro_node": "crude_oil_gas",
        "keywords": (
            "brent",
            "wti",
            "crude oil",
            "opec",
            "eia",
            "原油",
            "布伦特",
            "国际油价",
            "天然气",
            "lng",
            "comex",
            "spot gold",
            "gold price",
            "黄金",
            "白银",
            "lme",
            "伦铜",
            "铜价",
            "copper",
            "exxon",
            "chevron",
            "埃克森",
            "雪佛龙",
            "霍尔木兹",
            "油轮",
            "炼厂",
        ),
    },
    {
        "id": "us_nev_industrial",
        "icon": "⚡",
        "name": "智能车、AI 电力与工业制造",
        "subtitle": "Tesla/智驾 · AIDC 液冷电源 · 电网核电 · 航空工业",
        "etf_key": "US_XLI",
        "etf_fallback": "TSLA",
        "etf_label": "XLI / TSLA",
        "tickers": ("TSLA", "VRT"),
        "macro_node": "sector_nev_mfg",
        "keywords": (
            "tesla",
            "特斯拉",
            "马斯克",
            "musk",
            "fsd",
            "robotaxi",
            "optimus",
            "人形机器人",
            "vertiv",
            "维谛",
            "boeing",
            "波音",
            "ge vernova",
            "核电",
            "smr",
            "数据中心电力",
            "燃气轮机",
            "储能",
            "ev sales",
            "spacex",
            "starlink",
            "星链",
            "商业航天",
        ),
    },
    {
        "id": "us_rates_financials",
        "icon": "🏛️",
        "name": "美债利率、华尔街与美元流动",
        "subtitle": "大行财报 · 长债曲线 · 美元指数 · 加密流动性",
        "etf_key": "US_XLF",
        "etf_fallback": "US_TLT",
        "etf_label": "XLF / TLT",
        "tickers": ("US_TLT", "US10Y", "DXY", "VIX"),
        "macro_node": "global_rates_bonds",
        "keywords": (
            "jpmorgan",
            "摩根大通",
            "goldman",
            "高盛",
            "morgan stanley",
            "摩根士丹利",
            "bank of america",
            "美国银行",
            "citigroup",
            "花旗",
            "blackrock",
            "贝莱德",
            "berkshire",
            "伯克希尔",
            "wall street",
            "华尔街",
            "美债",
            "treasury",
            "收益率",
            "bitcoin",
            "比特币",
            "稳定币",
            "sec",
            "银行股",
            "私募信贷",
            "套息交易",
        ),
    },
    {
        "id": "us_health_biotech",
        "icon": "🧬",
        "name": "海外医药与生物科技",
        "subtitle": "GLP-1 减肥药 · FDA 新药审批 · 创新药与医疗器械",
        "etf_key": "US_XLV",
        "etf_fallback": "US_XBI",
        "etf_label": "XLV / XBI",
        "tickers": ("US_XLV", "US_XBI"),
        "macro_node": "sector_fin_def_cons",
        "keywords": (
            "fda",
            "eli lilly",
            "礼来",
            "novo nordisk",
            "诺和诺德",
            "glp-1",
            "减肥药",
            "pfizer",
            "辉瑞",
            "merck",
            "默沙东",
            "biotech",
            "生物科技",
            "创新药",
            "医药",
            "临床试验",
            "unitedhealth",
            "强生",
            "johnson & johnson",
            "astrazeneca",
            "阿斯利康",
        ),
    },
    {
        "id": "us_consumer_retail",
        "icon": "🛒",
        "name": "美国消费、零售与出行",
        "subtitle": "美国零售销售 · 沃尔玛/Costco · 电商与品牌消费",
        "etf_key": "US_XLY",
        "etf_fallback": "SPX",
        "etf_label": "XLY / SPX",
        "tickers": ("US_XLY",),
        "macro_node": "sector_fin_def_cons",
        "keywords": (
            "walmart",
            "沃尔玛",
            "costco",
            "开市客",
            "零售销售",
            "retail sales",
            "消费者信心",
            "consumer sentiment",
            "home depot",
            "nike",
            "耐克",
            "starbucks",
            "星巴克",
            "mcdonald",
            "麦当劳",
            "disney",
            "迪士尼",
            "netflix",
            "奈飞",
            "airbnb",
            "uber",
            "美国消费",
            "黑五",
        ),
    },
    {
        "id": "us_defense_aero",
        "icon": "🛡️",
        "name": "国防军工与商业航天",
        "subtitle": "欧美防务预算 · 导弹无人机 · SpaceX / 商业航天",
        "etf_key": "US_XLI",
        "etf_fallback": "SPX",
        "etf_label": "XLI / 防务",
        "tickers": ("US_XLI",),
        "macro_node": "geopolitics_trade",
        "keywords": (
            "lockheed",
            "洛克希德",
            "raytheon",
            "雷神",
            "northrop",
            "诺斯罗普",
            "boeing",
            "波音",
            "spacex",
            "starlink",
            "星链",
            "商业航天",
            "国防预算",
            "军费",
            "五角大楼",
            "pentagon",
            "美军",
            "北约",
            "nato",
            "军工",
            "防务",
            "无人机",
        ),
    },
)

# Keywords classifying US-dedicated macro vs China-dedicated macro vs Global cross-market macro
_US_MACRO_KEYWORDS: tuple[str, ...] = (
    "美联储",
    "fomc",
    "鲍威尔",
    "沃什",
    "联邦基金利率",
    "点阵图",
    "美债",
    "美国cpi",
    "核心pce",
    "非农",
    "初请失业金",
    "美国经济",
    "美国gdp",
    "白宫",
    "特朗普",
    "美国财政",
    "美财政",
    "美国关税",
    "对华关税",
    "出口管制",
    "实体清单",
    "芯片禁令",
    "美国商务部",
    "美国贸易代表",
    "美元指数",
    "federal reserve",
    "fed rate",
    "powell",
    "treasury yield",
    "us cpi",
    "core pce",
    "nonfarm",
    "payroll",
    "white house",
    "tariff",
    "sec ",
    "u.s. ",
    "united states",
)

_CN_MACRO_KEYWORDS: tuple[str, ...] = (
    "人民银行",
    "中国央行",
    "央行",
    "lpr",
    "mlf",
    "dr007",
    "降准",
    "逆回购",
    "社融",
    "m1",
    "m2",
    "财政部",
    "特别国债",
    "超长期国债",
    "发改委",
    "国常会",
    "政治局",
    "证监会",
    "金融监管总局",
    "国资委",
    "商务部",
    "工信部",
    "中国政府网",
    "稳增长",
    "化债",
    "以旧换新",
    "国补",
    "人民币汇率",
    "离岸人民币",
    "在岸人民币",
    "制造业pmi",
    "财新pmi",
    "海关总署",
    "统计局",
    "社零",
    "中国cpi",
    "中国ppi",
    "楼市",
    "房地产",
    "城中村",
    "保交房",
    "a股",
    "上交所",
    "深交所",
    "沪深300",
)

_GLOBAL_CROSS_MACRO_KEYWORDS: tuple[str, ...] = (
    "美联储",
    "fomc",
    "欧洲央行",
    "欧央行",
    "日本央行",
    "日央行",
    "英国央行",
    "bis",
    "国际清算银行",
    "imf",
    "美债",
    "美元指数",
    "人民币汇率",
    "日元",
    "套息交易",
    "关税",
    "贸易摩擦",
    "贸易战",
    "制裁",
    "出口管制",
    "霍尔木兹",
    "中东",
    "伊朗",
    "俄乌",
    "红海",
    "地缘",
    "opec",
    "国际原油",
    "布伦特",
    "现货黄金",
    "央行购金",
    "集运",
    "波罗的海",
    "全球经济",
    "央行",
    "财政",
    "降息",
    "加息",
    "通胀",
    "federal reserve",
    "ecb",
    "boj",
    "bank of england",
    "tariff",
    "sanction",
    "hormuz",
    "opec",
    "inflation",
    "treasury",
    "geopolit",
)


def _score_single_event(
    ev: L0Event,
    fact: L1Fact,
    rules: dict[str, Any],
    as_of_utc8: datetime,
    apply_decay: bool,
) -> tuple[float, float, int, float]:
    """Deterministically compute (bull_delta, bear_delta, sessions_elapsed, decay_factor)."""
    base_map = rules.get("event_type_strength") or rules.get("base_weights") or {}
    conf_map = rules.get("confirmation_multiplier") or {}
    unexp_map = rules.get("unexpected_multiplier") or {}
    link_map = rules.get("link_level_multiplier") or rules.get("link_multiplier") or {}
    scope_map = rules.get("impact_scope_multiplier") or {}
    asym_cfg = rules.get("polarity_asymmetry") or {}
    pol_split = rules.get("polarity_split") or {}
    ret_cfg = rules.get("session_retention") or {}

    base = float(base_map.get(fact.event_type, 10.0))
    conf_m = float(conf_map.get(fact.confirmation_level, 1.0))
    unexp_m = float(
        unexp_map.get("unexpected_true", 1.35)
        if fact.is_unexpected
        else unexp_map.get("unexpected_false", 0.85)
    )
    if fact.key_numbers:
        unexp_m *= float(unexp_map.get("has_key_numbers_bonus", 1.1))
    link_m = float(link_map.get(fact.a_share_link_level, 1.0))
    scope_m = float(scope_map.get(fact.impact_scope, 1.0))
    weight = base * conf_m * unexp_m * link_m * scope_m

    cap_dt = parse_iso_utc8(ev.captured_at)
    sessions_elapsed = count_completed_closes(cap_dt, as_of_utc8) if apply_decay else 0
    if apply_decay and sessions_elapsed > 0:
        if fact.event_type == "policy_macro":
            gamma_key = (
                "policy_macro_official"
                if fact.confirmation_level == "official"
                else "policy_macro_media"
            )
            gamma = float(ret_cfg.get(gamma_key, 0.55))
        else:
            gamma = float(ret_cfg.get(fact.event_type, 0.45))
        if fact.confirmation_level == "rumor_or_commentary":
            gamma *= float(ret_cfg.get("rumor_multiplier", 0.55))
        floor = float(ret_cfg.get("min_effective_weight", 0.10))
        decay = gamma**sessions_elapsed
        if decay < floor:
            decay = 0.0
    else:
        decay = 1.0
    weight *= decay

    bull_bias = float(asym_cfg.get("bull_bias", 1.0))
    bear_bias = float(asym_cfg.get("bear_bias", 1.25))
    split = pol_split.get(fact.fact_polarity)
    if isinstance(split, (list, tuple)) and len(split) == 2:
        b_share, s_share = float(split[0]), float(split[1])
        return weight * b_share * bull_bias, weight * s_share * bear_bias, sessions_elapsed, decay

    pol = fact.fact_polarity
    if pol == "positive":
        return weight * bull_bias, 0.0, sessions_elapsed, decay
    if pol == "negative":
        return 0.0, weight * bear_bias, sessions_elapsed, decay
    if pol == "mixed":
        return weight * 0.45 * bull_bias, weight * 0.45 * bear_bias, sessions_elapsed, decay
    return 0.0, 0.0, sessions_elapsed, decay


def _event_card_dict(
    ev: L0Event,
    fact: L1Fact,
    bull_d: float,
    bear_d: float,
    sessions_elapsed: int,
    decay: float,
) -> dict[str, Any]:
    tier = classify_source_tier(ev.source)
    return {
        "event_id": ev.event_id,
        "summary": (fact.fact_summary or ev.title).strip(),
        "title": ev.title,
        "url": ev.url,
        "source": ev.source,
        "source_tier": tier,
        "source_tier_label": source_tier_label(tier),
        "origin_publisher": extract_origin_publisher(ev.source, ev.title),
        "origin_market": fact.origin_market,
        "published_at": ev.published_at,
        "captured_at": ev.captured_at,
        "publish_lag_min": compute_publish_lag_minutes(ev.published_at, ev.captured_at),
        "event_type": fact.event_type,
        "fact_polarity": fact.fact_polarity,
        "confirmation_level": fact.confirmation_level,
        "is_unexpected": fact.is_unexpected,
        "key_numbers": list(fact.key_numbers[:3]),
        "bull_delta": round(bull_d, 1),
        "bear_delta": round(bear_d, 1),
        "sessions_elapsed": sessions_elapsed,
        "decay_factor": round(decay, 2),
    }


def _dedup_and_sort_events(items: list[dict[str, Any]], cap: int = 16) -> list[dict[str, Any]]:
    seen_titles: set[str] = set()
    out: list[dict[str, Any]] = []
    # Sort strictly by recency first with impact tie-breaker for readable live feed
    ranked = sorted(
        items,
        key=lambda x: (
            x.get("captured_at", ""),
            1 if x.get("is_unexpected") else 0,
            max(float(x.get("bull_delta", 0.0)), float(x.get("bear_delta", 0.0))),
        ),
        reverse=True,
    )
    for it in ranked:
        key = "".join(ch for ch in str(it.get("summary", "")).lower() if ch.isalnum())[:24]
        if key and key in seen_titles:
            continue
        if key:
            seen_titles.add(key)
        out.append(it)
        if len(out) >= cap:
            break
    return out


def _dedup_for_gauge(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse cross-wire duplicate headlines before diminishing-return aggregation."""
    by_key: dict[str, dict[str, Any]] = {}
    counts: dict[str, int] = {}
    passthrough: list[dict[str, Any]] = []
    for it in items:
        prefix = "".join(ch for ch in str(it.get("summary", "")).lower() if ch.isalnum())[:24]
        if not prefix:
            passthrough.append(it)
            continue
        k = f"{it.get('fact_polarity', '')}:{prefix}"
        counts[k] = counts.get(k, 0) + 1
        cur = by_key.get(k)
        if cur is None or max(float(it["bull_delta"]), float(it["bear_delta"])) > max(
            float(cur["bull_delta"]), float(cur["bear_delta"])
        ):
            by_key[k] = it
    out = list(passthrough)
    for k, rep in by_key.items():
        extra = min(0.24, 0.08 * max(0, counts[k] - 1))
        if extra > 0:
            rep = {
                **rep,
                "bull_delta": round(float(rep["bull_delta"]) * (1.0 + extra), 1),
                "bear_delta": round(float(rep["bear_delta"]) * (1.0 + extra), 1),
            }
        out.append(rep)
    return out


def _aggregate_gauge(
    items: list[dict[str, Any]],
    slope: float,
    *,
    index_scale: float = 85.0,
    balance_scale: float = 0.42,
    is_macro: bool = True,
) -> dict[str, Any]:
    deduped = _dedup_for_gauge(items)
    bull = round(_saturate_side_sum([float(x["bull_delta"]) for x in deduped], slope), 1)
    bear = round(_saturate_side_sum([float(x["bear_delta"]) for x in deduped], slope), 1)
    net = round(bull - bear, 1)
    denom = max(1.0, index_scale + balance_scale * (bull + bear))
    sent_idx = round(100.0 * math.tanh(net / denom), 1) if (bull + bear) > 0 else 0.0
    if is_macro:
        regime = _classify_macro_regime(bull, bear, net)
    else:
        regime = _classify_regime(bull, bear, net)
    pos_cnt = sum(1 for x in deduped if x["fact_polarity"] == "positive")
    neg_cnt = sum(1 for x in deduped if x["fact_polarity"] == "negative")
    mixed_cnt = sum(1 for x in deduped if x["fact_polarity"] == "mixed")
    neu_cnt = sum(1 for x in deduped if x["fact_polarity"] == "neutral")
    unexp_cnt = sum(1 for x in deduped if x["is_unexpected"])
    return {
        "sentiment_index": sent_idx,
        "bull_score": bull,
        "bear_score": bear,
        "net_score": net,
        "regime": regime,
        "pos_count": pos_cnt,
        "neg_count": neg_cnt,
        "mixed_count": mixed_cnt,
        "neutral_count": neu_cnt,
        "total_count": len(deduped),
        "unexpected_count": unexp_cnt,
        "events": _dedup_and_sort_events(deduped, cap=18),
    }


def _pack_quote_tile(
    qkey: str,
    short_label: str,
    target_node: str,
    quotes: dict[str, dict[str, Any]],
    price_history: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    price, chg_1d, chg_5d, as_of = _quote_1d_and_5d(qkey, quotes, price_history)
    raw = quotes.get(qkey) or {}
    return {
        "key": qkey,
        "short_label": short_label,
        "label": str(raw.get("label") or short_label),
        "price": price,
        "change_pct": chg_1d,
        "change_5d_pct": chg_5d,
        "unit": str(raw.get("unit") or ""),
        "as_of": as_of,
        "target_node": target_node,
    }


def _is_cn_macro_event(ev: L0Event, fact: L1Fact, blob_lower: str) -> bool:
    if any(fk in blob_lower for fk in _FOREIGN_FIN_EXCLUSIONS) and not any(
        ck in blob_lower for ck in _CN_EXPLICIT_ANCHORS
    ):
        return False
    if ev.source.startswith("gov_cn:") or ev.source == "rss:gnews_cn_policy":
        return True
    if "财政部" in blob_lower and not any(ck in blob_lower for ck in _CN_EXPLICIT_ANCHORS):
        return False
    is_macro_like = (
        fact.impact_scope == "macro"
        or fact.event_type == "policy_macro"
        or "宏观与全市场" in fact.sectors
    )
    if not is_macro_like and fact.origin_market != "A_share":
        return False
    hits = sum(1 for k in _CN_MACRO_KEYWORDS if k in blob_lower)
    return hits >= 1 and (is_macro_like or hits >= 2)


def _is_us_macro_event(ev: L0Event, fact: L1Fact, blob_lower: str) -> bool:
    if ev.source in ("rss:fed_monetary", "rss:fed_all", "rss:sec_press"):
        return True
    is_macro_like = (
        fact.impact_scope == "macro"
        or fact.event_type == "policy_macro"
        or fact.origin_market in ("Global_macro", "US_tech")
    )
    if not is_macro_like:
        return False
    hits = sum(1 for k in _US_MACRO_KEYWORDS if k in blob_lower)
    return hits >= 1


def _is_global_macro_event(ev: L0Event, fact: L1Fact, blob_lower: str) -> bool:
    if ev.source in (
        "rss:fed_monetary",
        "rss:fed_all",
        "rss:ecb_press",
        "rss:boj_whatsnew",
        "rss:boe_news",
        "rss:bis_speeches",
        "rss:eia_press",
        "rss:eia_today",
        "flash:wallstreetcn_global",
        "flash:eastmoney_macro",
    ):
        return True
    if fact.impact_scope == "macro" or fact.event_type == "policy_macro":
        return True
    if fact.origin_market == "Global_macro" and any(k in blob_lower for k in _GLOBAL_CROSS_MACRO_KEYWORDS):
        return True
    return False


def build_dual_market_summary(
    *,
    pairs: list[tuple[L0Event, L1Fact | None]],
    cn_snapshot: MarketSentimentSnapshot,
    quotes: dict[str, dict[str, Any]],
    price_history: dict[str, list[dict[str, Any]]],
    etf_lookup: dict[str, dict[str, Any]],
    chain_cfgs: list[dict[str, Any]],
    as_of_utc8: datetime,
    apply_decay: bool = True,
    rules_path: Any = None,
) -> dict[str, Any]:
    """Build complete Dual-Market (Global + CN A-Share + US Market) payload."""
    rules = load_sentiment_rules(rules_path)
    sat_cfg = rules.get("saturation") or {}
    sector_slope = float(sat_cfg.get("sector_rank_slope", 0.16))
    macro_slope = float(sat_cfg.get("macro_rank_slope", 0.30))
    index_scale = float(sat_cfg.get("index_scale", 85.0))
    balance_scale = float(sat_cfg.get("balance_scale", 0.42))

    # Map plugin chains by CN sector and US sector automatically from tracker_*.toml
    chains_by_cn_sector: dict[str, list[dict[str, str]]] = {}
    chains_by_us_sector: dict[str, list[dict[str, str]]] = {}
    for cfg in chain_cfgs:
        cid = str(cfg.get("id", "")).strip()
        if not cid:
            continue
        ref = {
            "id": cid,
            "icon": str(cfg.get("icon", "🧬")),
            "short_name": str(cfg.get("short_name", cid)),
            "category": str(cfg.get("category", cfg.get("commodity_group", "产业链"))),
        }
        for sec in cfg.get("parent_sectors", []):
            chains_by_cn_sector.setdefault(str(sec), []).append(ref)
        for usec in cfg.get("us_sectors", []):
            chains_by_us_sector.setdefault(str(usec), []).append(ref)

    global_macro_items: list[dict[str, Any]] = []
    cn_macro_items: list[dict[str, Any]] = []
    us_macro_items: list[dict[str, Any]] = []
    us_sector_buckets: dict[str, list[dict[str, Any]]] = {s["id"]: [] for s in US_SECTOR_SPECS}

    seen_ids: set[str] = set()
    for ev, fact in pairs:
        if fact is None or fact.is_noise or ev.event_id in seen_ids:
            continue
        seen_ids.add(ev.event_id)
        blob = f"{fact.fact_summary} {ev.title} {ev.snippet}"
        if is_non_market_entertainment_noise(blob) or is_non_financial_local_incident(blob):
            continue
        blob_lower = blob.lower()
        bull_d, bear_d, sess_el, dec = _score_single_event(ev, fact, rules, as_of_utc8, apply_decay)
        card = _event_card_dict(ev, fact, bull_d, bear_d, sess_el, dec)

        if _is_global_macro_event(ev, fact, blob_lower):
            global_macro_items.append(card)
        if _is_cn_macro_event(ev, fact, blob_lower):
            cn_macro_items.append(card)
        if _is_us_macro_event(ev, fact, blob_lower):
            us_macro_items.append(card)

        # Match into US/Global Market Sectors (right column)
        # Skip pure domestic A-share routine announcements unless they mention global leaders/commodities
        is_us_relevant = fact.origin_market in ("US_tech", "Global_macro") or not ev.source.startswith("cninfo:")
        if is_us_relevant:
            scored_us: list[tuple[int, str]] = []
            for spec in US_SECTOR_SPECS:
                hits = sum(1 for kw in spec["keywords"] if kw in blob_lower)
                if hits > 0:
                    scored_us.append((hits, spec["id"]))
            if scored_us:
                scored_us.sort(key=lambda x: -x[0])
                top_h = scored_us[0][0]
                for hits, sid in scored_us[:2]:
                    if hits == top_h or hits >= 2:
                        us_sector_buckets[sid].append(card)

    global_macro = _aggregate_gauge(
        global_macro_items,
        macro_slope,
        index_scale=index_scale * 1.35,
        balance_scale=balance_scale,
        is_macro=True,
    )
    global_macro["quotes"] = [
        _pack_quote_tile(qk, lbl, node_id, quotes, price_history)
        for qk, lbl, node_id in _GLOBAL_MACRO_QUOTE_SPECS
    ]
    global_macro["drilldown_url"] = "./tracker.html?view=macro_global"
    global_macro["geo_url"] = "./tracker.html?view=macro_topic_geopolitics"

    cn_macro = _aggregate_gauge(
        cn_macro_items,
        macro_slope * 0.85,
        index_scale=index_scale * 1.15,
        balance_scale=balance_scale,
        is_macro=True,
    )
    cn_macro["drilldown_url"] = "./tracker.html?view=macro_topic_cn_policy"

    us_macro = _aggregate_gauge(
        us_macro_items,
        macro_slope * 0.85,
        index_scale=index_scale * 1.15,
        balance_scale=balance_scale,
        is_macro=True,
    )
    us_macro["drilldown_url"] = "./tracker.html?view=macro_topic_us_liquidity"

    # Left Column: A-share grouped sectors (1:1 synced with cn_snapshot)
    row_by_sec = {r.sector: r for r in cn_snapshot.sectors}
    cn_groups_out: list[dict[str, Any]] = []
    for grp in CN_SECTOR_GROUPS:
        sec_items: list[dict[str, Any]] = []
        grp_bull = 0.0
        grp_bear = 0.0
        grp_total = 0
        for sec_name in grp["sectors"]:
            row = row_by_sec.get(sec_name)
            etf_info = etf_lookup.get(sec_name) or {}
            s_idx = round(row.sentiment_index, 1) if row else 0.0
            net_s = round(row.net_score, 1) if row else 0.0
            bull_s = round(row.bull_score, 1) if row else 0.0
            bear_s = round(row.bear_score, 1) if row else 0.0
            tot_c = row.total_count if row else 0
            ret_1d = etf_info.get("change_1d_pct")
            align_code, align_label = _classify_alignment(s_idx, net_s, ret_1d)
            grp_bull += bull_s
            grp_bear += bear_s
            grp_total += tot_c
            sec_items.append(
                {
                    "sector": sec_name,
                    "sentiment_index": s_idx,
                    "bull_score": bull_s,
                    "bear_score": bear_s,
                    "net_score": net_s,
                    "regime": row.regime if row else "中性观望",
                    "pos_count": row.pos_count if row else 0,
                    "neg_count": row.neg_count if row else 0,
                    "total_count": tot_c,
                    "etf_symbol": etf_info.get("symbol", ""),
                    "etf_name": etf_info.get("name", f"{sec_name}ETF"),
                    "etf_price": etf_info.get("price"),
                    "etf_change_1d_pct": ret_1d,
                    "etf_change_5d_pct": etf_info.get("change_5d_pct"),
                    "alignment_status": align_code,
                    "alignment_label": align_label,
                    "chains": chains_by_cn_sector.get(sec_name, []),
                    "lead_summary": row.events[0].summary if (row and row.events) else "",
                    "events": [e.to_dict() for e in (row.events[:10] if row else [])],
                }
            )
        sec_items.sort(key=lambda x: (-abs(x["net_score"]), -x["total_count"], x["sector"]))
        g_denom = grp_bull + grp_bear
        g_net = round(grp_bull - grp_bear, 1)
        g_idx = (
            round(100.0 * math.tanh(g_net / max(1.0, index_scale * 1.4 + balance_scale * g_denom)), 1)
            if g_denom > 0
            else 0.0
        )
        cn_groups_out.append(
            {
                "id": grp["id"],
                "icon": grp["icon"],
                "name": grp["name"],
                "total_count": grp_total,
                "bull_score": round(grp_bull, 1),
                "bear_score": round(grp_bear, 1),
                "net_score": g_net,
                "sentiment_index": g_idx,
                "sectors": sec_items,
            }
        )

    cn_market = {
        "benchmarks": [
            _pack_quote_tile(qk, lbl, node_id, quotes, price_history)
            for qk, lbl, node_id in _CN_BENCHMARK_SPECS
        ],
        "groups": cn_groups_out,
        "industry_map_url": "./tracker.html?view=sw_industries",
    }

    # Right Column: US / Global Core Sectors
    us_sectors_out: list[dict[str, Any]] = []
    for spec in US_SECTOR_SPECS:
        sid = spec["id"]
        gauge = _aggregate_gauge(
            us_sector_buckets[sid],
            sector_slope,
            index_scale=index_scale,
            balance_scale=balance_scale,
            is_macro=False,
        )
        primary_key = spec["etf_key"] if quotes.get(spec["etf_key"]) else spec["etf_fallback"]
        etf_price, etf_1d, etf_5d, etf_as_of = _quote_1d_and_5d(primary_key, quotes, price_history)
        align_code, align_label = _classify_alignment(
            gauge["sentiment_index"], gauge["net_score"], etf_1d
        )
        ticker_chips: list[dict[str, Any]] = []
        for tk in spec["tickers"]:
            tp, t1d, t5d, _ = _quote_1d_and_5d(tk, quotes, price_history)
            if tp is not None or t1d is not None:
                ticker_chips.append(
                    {
                        "key": tk,
                        "label": tk.replace("US_", ""),
                        "price": tp,
                        "change_pct": t1d,
                        "change_5d_pct": t5d,
                    }
                )
        us_sectors_out.append(
            {
                "id": sid,
                "icon": spec["icon"],
                "name": spec["name"],
                "subtitle": spec["subtitle"],
                "etf_key": primary_key,
                "etf_label": spec["etf_label"],
                "etf_price": etf_price,
                "etf_change_1d_pct": etf_1d,
                "etf_change_5d_pct": etf_5d,
                "etf_as_of": etf_as_of,
                "tickers": ticker_chips,
                "macro_node": spec["macro_node"],
                "alignment_status": align_code,
                "alignment_label": align_label,
                "chains": chains_by_us_sector.get(sid, []),
                **gauge,
            }
        )
    us_sectors_out.sort(key=lambda x: (-abs(x["net_score"]), -x["total_count"], x["id"]))

    us_market = {
        "benchmarks": [
            _pack_quote_tile(qk, lbl, node_id, quotes, price_history)
            for qk, lbl, node_id in _US_BENCHMARK_SPECS
        ],
        "sectors": us_sectors_out,
        "macro_map_url": "./tracker.html?view=macro_topic_us_liquidity",
    }

    return {
        "global_macro": global_macro,
        "cn_macro": cn_macro,
        "us_macro": us_macro,
        "cn_market": cn_market,
        "us_market": us_market,
    }
