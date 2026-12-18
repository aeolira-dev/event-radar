"""Plain-language briefing, market weather, dual-cloud data & optional digest LLM polish.

Design principles (strictly aligned with AGENTS.md):
- Zero mandatory third-party dependencies (pure Python 3.11+ stdlib).
- ``build_plain_briefing``, ``build_sector_cloud_data``, ``build_topic_word_cloud``, and
  ``build_structured_signals_panel`` are 100% deterministic and zero-LLM (called by ``build-views``
  every 15 minutes).
- Optional ``polish_briefing_with_llm`` is called ONLY by morning/evening ``digest`` (at most 1
  lightweight call), strictly forbidden from producing buy/sell recommendations or subjective
  directional predictions, guarded by ``SecretLeakGuard``, and falls back cleanly to the
  deterministic plain-language conclusion whenever ``LLM_API_KEY`` is missing or the call fails.
"""

from __future__ import annotations

import json
import logging
import math
import re
import urllib.error
from collections import Counter, defaultdict
from datetime import datetime, time
from pathlib import Path
from typing import Any

from event_radar.extractor import LlmConfig, _default_llm_post, is_provider_error_banner
from event_radar.models import L0Event, L1Fact, now_utc8, now_utc8_iso, parse_iso_utc8
from event_radar.provenance import human_source_label
from event_radar.sentiment import MACRO_FALLBACK_SECTOR, MarketSentimentSnapshot
from event_radar.sources.structured import STRUCT_MODEL_VERSION, fact_kind_from_url
from event_radar.storage import JsonlArchiveStore

logger = logging.getLogger(__name__)

# Everyday plain-Chinese descriptions for all 31 Shenwan 2021 L1 sectors + macro
SECTOR_PLAIN_NAMES: dict[str, str] = {
    "宏观与全市场": "央行政策、利率汇率与整体大势",
    "电子": "芯片、手机、电脑与消费硬件",
    "通信": "光模块、算力网络与三大运营商",
    "计算机": "AI软件、大数据与网络安全",
    "传媒": "游戏、影视、广告与互联网内容",
    "电力设备": "光伏、锂电池、储能与电网设备",
    "汽车": "新能源车、整车与智能驾驶零件",
    "机械设备": "人形机器人、工业自动化与工程机械",
    "国防军工": "航空航天、军工装备与商业航天",
    "交通运输": "航运、航空、港口与快递物流",
    "石油石化": "原油开采、炼油与大化工",
    "基础化工": "塑料、化纤、农药与化工原料",
    "有色金属": "黄金、铜、铝、锂矿与稀土",
    "煤炭": "动力煤、焦煤与能源保供",
    "钢铁": "螺纹钢、特钢与基建钢材",
    "银行": "大型商业银行与高股息红利",
    "非银金融": "券商、保险与资本市场活跃度",
    "房地产": "房企开发、楼市政策与二手房",
    "建筑装饰": "铁路基建、工程施工与出海建筑",
    "建筑材料": "水泥、玻璃与家装建材",
    "公用事业": "火电水电核电、燃气与民生水务",
    "环保": "固废处理、节能减排与碳中和",
    "医药生物": "创新药、医疗器械、中药与集采",
    "食品饮料": "白酒、乳制品与日常吃喝消费",
    "家用电器": "空调冰箱彩电与以旧换新国补",
    "商贸零售": "电商、免税店、超市与百货消费",
    "社会服务": "旅游酒店、餐饮与出行服务",
    "农林牧渔": "生猪养殖、粮食种子与饲料",
    "轻工制造": "家居家具、造纸与包装文具",
    "纺织服饰": "服装品牌、面料与外贸出口",
    "美容护理": "化妆品、医美与个人护理",
    "综合": "多元控股与综合类企业",
}

US_SECTOR_PLAIN_NAMES: dict[str, str] = {
    "us_ai_semi": "英伟达芯片、台积电代工与存储",
    "us_cloud_bigtech": "微软谷歌苹果等科技巨头与大模型",
    "us_energy_commodities": "国际油价、黄金白银与大宗金属",
    "us_nev_industrial": "特斯拉智驾、AI数据中心电力与工业",
    "us_rates_financials": "美债利率、华尔街大行与美元松紧",
    "us_health_biotech": "减肥药、FDA新药审批与生物医药",
    "us_consumer_retail": "美国零售消费、沃尔玛与出行",
    "us_defense_aero": "欧美防务预算与商业航天星链",
}

# Beginner-friendly plain-language glossary for macro/market pricing anchors
PLAIN_GLOSSARY: dict[str, dict[str, str]] = {
    "US10Y": {"plain": "全球借钱基准利率", "tip": "美债收益率走高通常会压制高估值科技股，回落则偏利好成长资产"},
    "DXY": {"plain": "美元强弱指数", "tip": "美元走强通常压制黄金和新兴市场资金，走弱则利好大宗与非美股市"},
    "USDCNH": {"plain": "离岸人民币汇率", "tip": "数值升高表示人民币偏弱、外资偏谨慎；数值回落表示人民币走强"},
    "VIX": {"plain": "华尔街恐慌表", "tip": "低于 15 市场很平静，高于 20 波动加大，超过 30 说明市场明显恐慌"},
    "BRENT": {"plain": "国际基准油价", "tip": "油价大涨利好石油开采，但会推高通胀和航空/化工原料成本"},
    "XAU": {"plain": "国际避险金价", "tip": "局势紧张或降息预期升温时黄金往往走强，是经典避险资产"},
    "LME_CU": {"plain": "全球经济晴雨表铜", "tip": "铜广泛用于电力和工业制造，铜价上涨常反映全球工业景气升温"},
    "CSI300": {"plain": "A股300大龙头", "tip": "代表沪深两市最大最核心的 300 家上市公司整体走势"},
    "CSI500": {"plain": "A股中盘500", "tip": "代表沪深300之外的中等市值成长与制造板块整体表现"},
    "CSI1000": {"plain": "A股小盘1000", "tip": "代表中小盘高弹性股票与量化微盘风格的核心风向标"},
    "CSI2000": {"plain": "A股微盘2000", "tip": "聚焦更小市值公司，对题材催化和流动性冷暖最敏感"},
    "SHCOMP": {"plain": "上证大盘综合", "tip": "上海证券交易所全市场综合温度，银行石油央国企权重较高"},
    "CYB": {"plain": "创业板成长股", "tip": "新能源、医药、科技成长类公司占比高，弹性大于大盘"},
    "STAR50": {"plain": "科创板硬科技", "tip": "聚焦半导体、算力芯片、创新药等科创板核心龙头"},
    "HSTECH": {"plain": "港股互联网科技", "tip": "腾讯、阿里、美团、小米、中芯等中国科技龙头风向标"},
    "CN10Y_ETF": {"plain": "中国十年国债", "tip": "国债涨代表避险情绪或降息预期升温，股市资金偏防守"},
    "NDX": {"plain": "美股科技成长锚", "tip": "英伟达、苹果、微软等全球科技巨头聚集地，直接影响 A 股科技情绪"},
    "SPX": {"plain": "美股500大盘", "tip": "美国最具代表性的 500 家大型企业，全球股市总风向标"},
    "SOX": {"plain": "全球芯片温度计", "tip": "台积电、英伟达、ASML 等全球半导体链风向标，高度联动 A 股电子"},
    "US_SPY": {"plain": "标普500场内ETF", "tip": "全球流动性最高的美股大盘基准 ETF，常用于衡量美股超额收益"},
    "US_QQQ": {"plain": "纳指100场内ETF", "tip": "跟踪纳斯达克 100 科技巨头的流动性最高 ETF"},
    "US_IWM": {"plain": "罗素2000小盘ETF", "tip": "美股小盘股核心基准（美股版中证1000），对降息与内需弹性最敏感"},
    "A50_FUT": {"plain": "富时中国A50期货", "tip": "几乎全天交易的 A 股大盘夜盘风向标，直接映射次日早盘开盘情绪"},
    "US_ASHR": {"plain": "海外沪深300 ETF", "tip": "在纽交所交易的沪深300 ETF，其美股盘中走势浓缩了 A 股收盘后的纯隔夜增量信息"},
    "US_FXI": {"plain": "中国大盘股 ETF", "tip": "海外资金夜间交易中国核心大盘资产的重要窗口"},
    "US_KWEB": {"plain": "中概互联 ETF", "tip": "跟踪在美上市中国互联网龙头，领先反映外资对中国科技成长的风险偏好"},
}

_STOP_CLOUD_WORDS: frozenset[str] = frozenset(
    {
        "其他", "公告", "公司", "市场", "行业", "A股", "美股", "港股", "中国", "美国",
        "全球宏观", "政策", "政策宏观", "日常", "资讯", "新闻", "媒体", "分析", "数据",
        "股价", "股价异动", "板块异动", "业绩", "投资", "企业", "集团", "股份", "有限",
        "上涨", "下跌", "增长", "下滑", "变动", "调整", "合作", "推进", "发展", "前瞻",
        "structured", "other", "macro", "stock", "market", "news",
    }
)

_FORBIDDEN_ADVICE_RE = re.compile(
    r"(?:建议(?:买入|卖出|加仓|减仓|抄底|清仓|持有|逢低买入)|强烈推荐|目标价\s*\d+|"
    r"必涨|必跌|闭眼买|满仓|梭哈|稳赚|买进|抛售建议)",
    re.IGNORECASE,
)

_DAILY_BRIEF_REL = Path("views") / "daily_brief.json"


def _fmt_pct_zh(val: float | None) -> str:
    if val is None:
        return "--"
    return f"{val:+.2f}%"


def classify_weather(
    sentiment_index: float,
    benchmark_chg_pct: float | None = None,
    regime: str = "",
) -> dict[str, str]:
    """Translate market sentiment + real index move into a 5-tier intuitive weather badge."""
    chg = float(benchmark_chg_pct) if benchmark_chg_pct is not None else 0.0
    idx = float(sentiment_index or 0.0)

    # Strong bullish alignment
    if (idx >= 22.0 and chg >= -0.2) or (chg >= 1.2 and idx >= 5.0):
        return {
            "icon": "☀️",
            "label": "暖风偏多",
            "tone": "up",
            "hint": "好消息与盘面共振偏暖，热点主线清晰",
        }
    # Severe bearish alignment
    if (idx <= -42.0 and chg <= 0.1) or (chg <= -1.5 and idx <= -18.0):
        return {
            "icon": "⛈️",
            "label": "风险偏多",
            "tone": "down",
            "hint": "负面或不确定事件较集中，盘面承压明显，宜多看少动留意避雷",
        }
    # Divergence between price and news mood -> 结构分化
    if (chg >= 0.35 and idx <= -15.0) or (chg <= -0.35 and idx >= 15.0):
        return {
            "icon": "⛅",
            "label": "结构分化",
            "tone": "warn",
            "hint": "消息面冷暖与真实涨跌存在温差，行情偏向局部热点轮动",
        }
    if idx <= -18.0 or chg <= -0.7:
        return {
            "icon": "🌧️",
            "label": "偏冷承压",
            "tone": "down",
            "hint": "市场情绪偏谨慎，坏消息权重略占上风，板块防御味更浓",
        }
    if "分歧" in regime or "拉锯" in regime or abs(idx) >= 10.0:
        return {
            "icon": "⛅",
            "label": "结构分化",
            "tone": "warn",
            "hint": "好坏消息交织，部分板块有催化但整体难言普涨",
        }
    return {
        "icon": "☁️",
        "label": "震荡观望",
        "tone": "neutral",
        "hint": "整体风平浪静、缺乏一边倒大消息，大盘偏窄幅整理",
    }


def _extract_benchmark_move(benchmarks: list[dict[str, Any]], key: str) -> tuple[str, float | None]:
    for b in benchmarks:
        if b.get("key") == key:
            return str(b.get("short_label") or key), b.get("change_pct")
    if benchmarks:
        b0 = benchmarks[0]
        return str(b0.get("short_label") or b0.get("key") or ""), b0.get("change_pct")
    return "", None


def _flatten_cn_sectors(dual_market: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    cn_m = dual_market.get("cn_market") or {}
    for g in cn_m.get("groups") or []:
        gname = str(g.get("name") or "")
        for s in g.get("sectors") or []:
            out.append({**s, "group_name": gname})
    return out


def build_sector_cloud_data(
    dual_market: dict[str, Any],
    heat_baselines: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build compact dual-market sector heatmap cloud items (CN 31 SW sectors + US 6+ core sectors)."""
    cn_base_map = (heat_baselines or {}).get("cn") or {}
    us_base_map = (heat_baselines or {}).get("us") or {}

    cn_rows = _flatten_cn_sectors(dual_market)
    cn_items: list[dict[str, Any]] = []
    for s in cn_rows:
        sec = str(s.get("sector") or "")
        if not sec:
            continue
        tot = int(s.get("total_count") or 0)
        abs_net = abs(float(s.get("net_score") or 0.0))
        # Smooth sqrt area weight so hot sectors stand out clearly while quiet sectors stay legible
        weight = round(max(1.2, math.sqrt(tot + 1.0) * 1.6 + math.sqrt(abs_net + 1.0) * 0.45), 2)
        ev_ids = [
            str(e.get("event_id") or "")
            for e in (s.get("events") or [])[:6]
            if e.get("event_id")
        ]
        item: dict[str, Any] = {
            "id": sec,
            "name": sec,
            "plain": SECTOR_PLAIN_NAMES.get(sec, ""),
            "group": str(s.get("group_name") or ""),
            "weight": weight,
            "chg_1d": s.get("etf_change_1d_pct"),
            "chg_5d": s.get("etf_change_5d_pct"),
            "etf_name": str(s.get("etf_name") or ""),
            "etf_symbol": str(s.get("etf_symbol") or ""),
            "idx": round(float(s.get("sentiment_index") or 0.0), 1),
            "regime": str(s.get("regime") or "中性观望"),
            "align": str(s.get("alignment_status") or "neutral"),
            "align_lbl": str(s.get("alignment_label") or ""),
            "total": tot,
            "pos": int(s.get("pos_count") or 0),
            "neg": int(s.get("neg_count") or 0),
            "lead": str(s.get("lead_summary") or "")[:90],
            "chains": s.get("chains") or [],
            "eids": ev_ids,
        }
        b_info = cn_base_map.get(sec)
        if b_info:
            item["burst"] = b_info.get("ratio")
            item["b_st"] = str(b_info.get("status") or "normal")
            item["b_lbl"] = str(b_info.get("label") or "")
        cn_items.append(item)
    cn_items.sort(key=lambda x: (-x["weight"], -abs(x["idx"]), x["name"]))

    us_items: list[dict[str, Any]] = []
    us_m = dual_market.get("us_market") or {}
    for s in us_m.get("sectors") or []:
        sid = str(s.get("id") or "")
        tot = int(s.get("total_count") or 0)
        abs_net = abs(float(s.get("net_score") or 0.0))
        weight = round(max(1.8, math.sqrt(tot + 1.0) * 1.8 + math.sqrt(abs_net + 1.0) * 0.45), 2)
        ev_ids = [
            str(e.get("event_id") or "")
            for e in (s.get("events") or [])[:6]
            if e.get("event_id")
        ]
        item = {
            "id": sid,
            "name": str(s.get("name") or sid),
            "icon": str(s.get("icon") or "📊"),
            "plain": US_SECTOR_PLAIN_NAMES.get(sid, str(s.get("subtitle") or "")),
            "weight": weight,
            "chg_1d": s.get("etf_change_1d_pct"),
            "chg_5d": s.get("etf_change_5d_pct"),
            "etf_name": str(s.get("etf_label") or ""),
            "idx": round(float(s.get("sentiment_index") or 0.0), 1),
            "regime": str(s.get("regime") or "中性观望"),
            "align": str(s.get("alignment_status") or "neutral"),
            "align_lbl": str(s.get("alignment_label") or ""),
            "total": tot,
            "pos": int(s.get("pos_count") or 0),
            "neg": int(s.get("neg_count") or 0),
            "lead": str(((s.get("events") or [{}])[0]).get("summary") or "")[:90],
            "chains": s.get("chains") or [],
            "eids": ev_ids,
        }
        b_info = us_base_map.get(sid)
        if b_info:
            item["burst"] = b_info.get("ratio")
            item["b_st"] = str(b_info.get("status") or "normal")
            item["b_lbl"] = str(b_info.get("label") or "")
        us_items.append(item)
    us_items.sort(key=lambda x: (-x["weight"], -abs(x["idx"]), x["id"]))
    return {"cn": cn_items, "us": us_items}


_WORD_CLOUD_ALIASES: dict[str, str] = {
    "apple": "苹果",
    "aapl": "苹果",
    "nvidia": "英伟达",
    "nvda": "英伟达",
    "tsmc": "台积电",
    "tsm": "台积电",
    "microsoft": "微软",
    "msft": "微软",
    "google": "谷歌",
    "alphabet": "谷歌",
    "googl": "谷歌",
    "amazon": "亚马逊",
    "amzn": "亚马逊",
    "tesla": "特斯拉",
    "tsla": "特斯拉",
    "samsung": "三星",
    "intel": "英特尔",
    "micron": "美光",
    "broadcom": "博通",
    "asml": "阿斯麦",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "meta": "Meta",
    "amd": "AMD",
    "fed": "美联储",
    "federal reserve": "美联储",
    "fomc": "FOMC",
    "ecb": "欧央行",
    "boj": "日央行",
    "pboc": "中国央行",
    "pbc": "中国央行",
    "人民银行": "中国央行",
    "tariff": "关税",
    "tariffs": "关税",
    "加征关税": "关税",
    "美国关税": "关税",
    "对等关税": "关税",
    "人工智能": "AI",
    "aigc": "AI",
    "人形机器人": "机器人",
    "原油价格": "原油",
    "国际油价": "原油",
    "布伦特原油": "原油",
    "现货黄金": "黄金",
    "国际金价": "黄金",
    "美债收益率": "美债",
    "10年期美债": "美债",
    "降息预期": "降息",
    "半导体芯片": "半导体",
    "新能源汽车": "新能源车",
    "算力中心": "AI算力",
    "数据中心": "AI算力",
}

_SINGLE_SNAPSHOT_STRUCT_KINDS: frozenset[str] = frozenset(
    {
        "macro_calendar",
        "unlock_calendar",
        "earnings_calendar_us",
        "market_sentiment",
        "northbound",
        "southbound",
        "margin_market",
        "etf_flow_summary",
    }
)


def _normalize_cloud_term(raw: str) -> str:
    cleaned = raw.strip().lstrip("#").strip()
    if not cleaned:
        return ""
    alias = _WORD_CLOUD_ALIASES.get(cleaned.lower()) or _WORD_CLOUD_ALIASES.get(cleaned)
    return alias or cleaned


def build_topic_word_cloud(
    pairs: list[tuple[L0Event, L1Fact | None]],
    *,
    target_date: str | None = None,
    as_of_utc8: datetime | None = None,
    max_words: int = 36,
    half_life_hours: float = 36.0,
    max_age_days: int = 14,
) -> list[dict[str, Any]]:
    """Build interactive topic/catalyst word cloud using continuous exponential recency decay (no midnight cliff)."""
    word_stats: dict[str, dict[str, Any]] = {}
    seen_eids: set[str] = set()

    anchor_dt: datetime | None = as_of_utc8
    if anchor_dt is None and target_date:
        try:
            anchor_dt = parse_iso_utc8(f"{target_date[:10]}T23:59:59+08:00")
        except ValueError:
            anchor_dt = None

    scoped: list[tuple[L0Event, L1Fact, float]] = []
    max_age_h = float(max(1, max_age_days) * 24)
    hl = max(6.0, float(half_life_hours))
    for ev, fact in pairs:
        if fact is None or fact.is_noise or ev.event_id in seen_eids:
            continue
        seen_eids.add(ev.event_id)
        recency_w = 1.0
        if anchor_dt is not None:
            cap_dt = parse_iso_utc8(ev.captured_at)
            age_h = (anchor_dt - cap_dt).total_seconds() / 3600.0
            if age_h < -0.25 or age_h > max_age_h:
                continue
            recency_w = max(0.05, 0.5 ** (max(0.0, age_h) / hl))
        scoped.append((ev, fact, recency_w))

    # Sort highest continuous weight / newest / unexpected first so attached event_ids are the freshest & sharpest
    scoped.sort(
        key=lambda p: (
            round(p[2] * (1.45 if p[1].is_unexpected else 1.0) * (1.15 if p[1].confirmation_level == "official" else 1.0), 4),
            p[0].captured_at,
        ),
        reverse=True,
    )

    for ev, fact, recency_w in scoped:
        raw_terms: list[str] = []
        for t in fact.tags[:4]:
            raw_terms.append(t)
        for ent in fact.entities[:2]:
            # Keep concise recognizable entity names (skip long full corporate legal names)
            cleaned_e = ent.strip()
            if 2 <= len(cleaned_e) <= 10 and not cleaned_e.endswith(("股份有限公司", "有限责任公司", "有限公司")):
                raw_terms.append(cleaned_e)

        pol = (fact.fact_polarity or "neutral").strip().lower()
        used_in_ev: set[str] = set()
        ev_score = recency_w * (1.45 if fact.is_unexpected else 1.0)
        for term in raw_terms:
            w = _normalize_cloud_term(term)
            if len(w) < 2 or len(w) > 14:
                continue
            wl = w.lower()
            if wl in _STOP_CLOUD_WORDS or w in _STOP_CLOUD_WORDS or wl in used_in_ev:
                continue
            if w.isdigit():
                continue
            used_in_ev.add(wl)
            st = word_stats.get(wl)
            if st is None:
                st = {
                    "word": w,
                    "count": 0,
                    "score": 0.0,
                    "pos_w": 0.0,
                    "neg_w": 0.0,
                    "pos": 0,
                    "neg": 0,
                    "neu": 0,
                    "sectors": Counter(),
                    "eids": [],
                }
                word_stats[wl] = st
            st["count"] += 1
            st["score"] += ev_score
            if pol == "positive":
                st["pos"] += 1
                st["pos_w"] += recency_w
            elif pol == "negative":
                st["neg"] += 1
                st["neg_w"] += recency_w
            else:
                st["neu"] += 1
            for sec in fact.sectors[:2]:
                if sec and sec != MACRO_FALLBACK_SECTOR:
                    st["sectors"][sec] += 1
            if len(st["eids"]) < 8:
                st["eids"].append(ev.event_id)

    ranked = sorted(
        (st for st in word_stats.values() if st["count"] >= 2 or len(word_stats) <= 12),
        key=lambda x: (-x["score"], -x["count"], x["word"]),
    )[:max_words]

    out: list[dict[str, Any]] = []
    for st in ranked:
        pos_w = st["pos_w"]
        neg_w = st["neg_w"]
        pos_c = st["pos"]
        neg_c = st["neg"]
        if pos_c > 0 and neg_c == 0:
            pol_out = "positive"
        elif neg_c > 0 and pos_c == 0:
            pol_out = "negative"
        elif pos_w >= neg_w * 1.55 and pos_c >= 2:
            pol_out = "positive"
        elif neg_w >= pos_w * 1.55 and neg_c >= 2:
            pol_out = "negative"
        elif pos_c > 0 and neg_c > 0:
            pol_out = "mixed"
        else:
            pol_out = "neutral"
        top_secs = [s for s, _ in st["sectors"].most_common(2)]
        out.append(
            {
                "word": st["word"],
                "count": st["count"],
                "score": round(st["score"], 1),
                "polarity": pol_out,
                "pos": pos_c,
                "neg": neg_c,
                "sectors": top_secs,
                "eids": st["eids"],
            }
        )
    return out


_STRUCT_TAB_MAP: dict[str, str] = {
    "macro_calendar": "calendar",
    "earnings_calendar_us": "calendar",
    "unlock_calendar": "calendar",
    "treasury_auction": "calendar",
    "northbound": "flows",
    "southbound": "flows",
    "margin_market": "flows",
    "etf_share_change": "flows",
    "etf_flow_summary": "flows",
    "sector_flow": "flows",
    "market_sentiment": "flows",
    "top_list_inst": "flows",
    "futures_move": "futures",
    "earnings_preannounce": "capital",
    "consensus_revision": "capital",
    "earnings_surprise_us": "capital",
    "macro_release": "capital",
    "block_trade": "capital",
    "holder_trade": "capital",
    "buyback": "capital",
    "insider_trade": "capital",
    "unlock": "capital",
    "survey": "capital",
}


def build_structured_signals_panel(
    pairs: list[tuple[L0Event, L1Fact | None]],
    *,
    max_per_tab: int = 12,
) -> dict[str, Any]:
    """Extract deterministic struct-v1 facts into 4 frontend tabs with rolling-snapshot dedupe and human labels."""
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_ids: set[str] = set()
    seen_snapshot_kinds: set[str] = set()
    seen_summary_keys: set[tuple[str, str]] = set()

    # Sort newest first so rolling daily snapshots keep only the freshest version per kind
    ordered_pairs = sorted(
        (
            (ev, fact)
            for ev, fact in pairs
            if fact is not None and not fact.is_noise and fact.model_version == STRUCT_MODEL_VERSION
        ),
        key=lambda p: p[0].captured_at,
        reverse=True,
    )
    for ev, fact in ordered_pairs:
        if ev.event_id in seen_ids:
            continue
        seen_ids.add(ev.event_id)
        kind = fact_kind_from_url(ev.url)
        if kind in _SINGLE_SNAPSHOT_STRUCT_KINDS:
            if kind in seen_snapshot_kinds:
                continue
            seen_snapshot_kinds.add(kind)
        summary = (fact.fact_summary or ev.title).strip()[:100]
        sum_key = (kind, re.sub(r"[\s\W_]+", "", summary.lower())[:26])
        if sum_key[1] and sum_key in seen_summary_keys:
            continue
        if sum_key[1]:
            seen_summary_keys.add(sum_key)
        tab = _STRUCT_TAB_MAP.get(kind, "capital")
        buckets[tab].append(
            {
                "event_id": ev.event_id,
                "kind": kind,
                "summary": summary,
                "url": ev.url,
                "source": ev.source,
                "source_label": human_source_label(ev.source),
                "polarity": fact.fact_polarity,
                "is_unexpected": fact.is_unexpected,
                "sectors": list(fact.sectors[:2]),
                "key_numbers": list(fact.key_numbers[:3]),
                "captured_at": ev.captured_at,
            }
        )
    for items in buckets.values():
        items.sort(key=lambda x: (1 if x["is_unexpected"] else 0, x["captured_at"]), reverse=True)

    tabs = [
        {"id": "calendar", "icon": "📅", "label": "未来7日日历与拍卖", "items": buckets["calendar"][:max_per_tab]},
        {"id": "flows", "icon": "💰", "label": "资金流向与情绪", "items": buckets["flows"][:max_per_tab]},
        {"id": "futures", "icon": "🏭", "label": "国内期货异动", "items": buckets["futures"][:max_per_tab]},
        {"id": "capital", "icon": "🏢", "label": "业绩/回购/内幕", "items": buckets["capital"][:max_per_tab]},
    ]
    total = sum(len(t["items"]) for t in tabs)
    return {"total": total, "tabs": tabs}


_TERMINAL_PUNCT = ("。", "！", "？", ".", "!", "?", "”", "」", "》")

_MKT_MACRO_RE = re.compile(
    r"美联储|人民银行|中国央行|欧央行|欧洲央行|日央行|日本央行|英国央行|利率|美债|通胀|关税|贸易|原油|油价|黄金|美元|降息|加息|"
    r"GDP|CPI|PPI|PMI|非农|制裁|芯片|科技|股市|纳指|财报|OPEC|能源|财政|汇率|人民币",
    re.IGNORECASE,
)


def _trim_zh_clause(txt: str, limit: int) -> str:
    s = re.sub(r"\s+", " ", (txt or "")).strip().rstrip("，,、；;：:")
    if len(s) <= limit:
        return s
    cut = s[:limit]
    for sep in ("。", "；", "，", "、", ";", ","):
        pos = cut.rfind(sep)
        if pos >= int(limit * 0.55):
            return cut[:pos].rstrip("，,、；;：:")
    return cut.rstrip("，,、；;：:") + "…"


def _is_valid_polished_brief(text: str, *, max_len: int = 380) -> bool:
    """Ensure cached or LLM-polished plain brief is complete, clean, and advice-free."""
    s = (text or "").strip()
    if not s or len(s) < 20 or len(s) > max_len:
        return False
    if is_provider_error_banner(s):
        return False
    if _FORBIDDEN_ADVICE_RE.search(s):
        return False
    return s.endswith(_TERMINAL_PUNCT)


def _validate_polished_report(raw: Any) -> dict[str, Any] | None:
    """Validate optional structured newspaper-style LLM polish payload."""
    if not isinstance(raw, dict):
        return None
    headline = re.sub(r"\s+", " ", str(raw.get("headline") or "")).strip()
    overseas = re.sub(r"\s+", " ", str(raw.get("overseas_para") or "")).strip()
    logic = re.sub(r"\s+", " ", str(raw.get("logic_para") or "")).strip()
    watch = re.sub(r"\s+", " ", str(raw.get("watch_para") or "")).strip()
    if not (
        _is_valid_polished_brief(headline, max_len=180)
        and _is_valid_polished_brief(overseas, max_len=320)
        and _is_valid_polished_brief(logic, max_len=360)
        and _is_valid_polished_brief(watch, max_len=280)
    ):
        return None
    return {
        "headline": headline,
        "sections": [
            {"id": "overseas", "kicker": "一、隔夜外盘与大环境怎么走", "body": overseas},
            {"id": "logic", "kicker": "二、为什么关注这些方向（通俗拆解）", "body": logic},
            {"id": "watch", "kicker": "三、今日看盘与日程要点", "body": watch},
        ],
    }


def load_cached_daily_brief(store: JsonlArchiveStore, target_date: str) -> dict[str, Any] | None:
    """Read optional derived views/daily_brief.json if it matches target_date and has complete valid text."""
    path = store.data_dir / _DAILY_BRIEF_REL
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if str(data.get("date") or "") != target_date:
        return None
    text = str(data.get("polished_text") or "").strip()
    rep = _validate_polished_report(data.get("polished_report"))
    if not _is_valid_polished_brief(text) and rep is None:
        return None
    return data


def detect_market_edition(
    *,
    as_of_utc8: datetime | None = None,
    window: str = "rolling",
    quotes: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Detect exact DST-aware US/A-share session state & front-page newspaper edition label."""
    from event_radar.sessions import US_EASTERN, get_market_calendar

    now_cn = as_of_utc8 or now_utc8()
    now_us = now_cn.astimezone(US_EASTERN)
    cn_cal = get_market_calendar("A_share")
    us_cal = get_market_calendar("US")

    cn_is_trading_day = cn_cal.is_trading_day(now_cn.date())
    us_is_trading_day = us_cal.is_trading_day(now_us.date())
    cn_t = now_cn.time()
    us_t = now_us.time()

    # Determine US session status (DST-aware via America/New_York)
    if not us_is_trading_day:
        us_status = "weekend"
        us_status_label = "美股休市（最新以最近收盘为准）"
    elif time(9, 30) <= us_t < time(16, 0):
        us_status = "open_live"
        us_status_label = "美股正在交易中（尚未收盘）"
    elif time(4, 0) <= us_t < time(9, 30):
        us_status = "pre_market"
        us_status_label = "美股盘前交易时段"
    elif time(16, 0) <= us_t < time(20, 0):
        us_status = "after_hours"
        us_status_label = "美股常规盘已收盘（盘后时段）"
    else:
        us_status = "closed_fresh"
        us_status_label = "隔夜美股已收盘"

    us_trade_date = ""
    if quotes:
        for qk in ("NDX", "SPX", "US_SPY", "US_QQQ"):
            td = str((quotes.get(qk) or {}).get("trade_date") or "").strip()
            if td:
                us_trade_date = td
                break

    # Determine edition masthead (respect explicit morning/pre_open window override cleanly)
    win_l = str(window or "rolling").strip().lower()
    if win_l in ("morning", "pre_open") and (cn_is_trading_day or us_status in ("closed_fresh", "after_hours")):
        code = "pre_open_morning"
        badge = "🌅 今日盘前早报 · 美股已收盘，A股开盘前必读"
        note = "隔夜美股已收盘定格，以下为 09:30 A 股开盘前最新汇总；开盘后每 15 分钟自动更新盘中快报。"
    elif not cn_is_trading_day and us_status in ("weekend", "closed_fresh"):
        code = "weekend_review"
        badge = "🗓️ 休市宏观周报 · 复盘与下个交易日前瞻"
        note = "当前 A 股与美股均休市，以下为最新复盘整理；下个交易日 08:30 自动更新《盘前早报》。"
    elif us_status == "open_live":
        code = "us_live_evening"
        badge = "🌙 晚间连线 · 美股交易中（明早 08:30 自动出盘前早报）"
        note = "今晚美股尚未收盘，当前显示盘中最新动向；美股收盘后，系统将在明早 08:30（A 股开盘前 1 小时）自动生成完整《盘前早报》。"
    elif cn_is_trading_day and cn_t < time(9, 30):
        code = "pre_open_morning"
        badge = "🌅 今日盘前早报 · 美股已收盘，A股开盘前必读"
        note = "隔夜美股已收盘，以下为 09:30 A 股开盘前最新定稿（每日 08:30 准点更新，盘中每 15 分钟实时同步）。"
    elif cn_is_trading_day and time(9, 30) <= cn_t <= time(15, 5):
        code = "intraday_live"
        badge = "☀️ 今日盘中快报 · A股实时走势跟踪"
        note = "A 股正在交易中，每 15 分钟自动同步最新盘面与消息变化；15:00 收盘后切入盘后复盘。"
    else:
        code = "post_close_review"
        badge = "🌇 今日盘后复盘 · A股已收盘，静待今晚美股"
        note = "A 股今日已收盘，今晚 20:30 更新晚报；待今晚美股交易结束，明早 08:30 自动更新次日《盘前早报》。"

    return {
        "edition_code": code,
        "edition_badge": badge,
        "us_session_status": us_status,
        "us_status_label": us_status_label,
        "session_note": note,
        "us_trade_date": us_trade_date,
        "as_of_hhmm": now_cn.strftime("%m-%d %H:%M"),
    }


def _quote_num(quotes: dict[str, dict[str, Any]], *keys: str) -> tuple[float | None, float | None]:
    for k in keys:
        q = quotes.get(k)
        if isinstance(q, dict) and q.get("price") is not None:
            try:
                px = float(q["price"])
                chg = float(q["change_pct"]) if q.get("change_pct") is not None else None
                return px, chg
            except (TypeError, ValueError):
                continue
    return None, None


def _clean_plain_reason(reason: str) -> str:
    s = str(reason or "").strip()
    s = re.sub(r"[（(][^）)]*(?:分|z=|idx=|净分)[^）)]*[）)]", "", s)
    s = re.sub(r"大板块综合催化\s*[+-]?\d+(?:\.\d+)?", "板块消息与产业催化较活跃", s)
    s = re.sub(r"持续催化\s*[+-]?\d+(?:\.\d+)?", "中线逻辑与政策催化延续", s)
    s = re.sub(r"催化偏暖[：:]\s*", "", s)
    s = re.sub(r"催化偏冷[：:]\s*", "", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" ：:，,；;")
    return _trim_zh_clause(s, 72)


def build_market_report(
    *,
    dual_market: dict[str, Any],
    snapshot: MarketSentimentSnapshot | None,
    quotes: dict[str, dict[str, Any]],
    impact_report: dict[str, Any] | None,
    macro_signals: dict[str, Any] | None,
    date_str: str,
    window: str = "rolling",
    as_of_utc8: datetime | None = None,
    calendar_entries: list[dict[str, Any]] | None = None,
    cached_polish: dict[str, Any] | None = None,
    cn_weather: dict[str, str] | None = None,
    us_weather: dict[str, str] | None = None,
    gm_lead: str = "",
) -> dict[str, Any]:
    """Build deterministic newspaper-style front-page report (stance headline + favored/caution + 3 plain sections)."""
    edition = detect_market_edition(as_of_utc8=as_of_utc8, window=window, quotes=quotes)
    cn_m = dual_market.get("cn_market") or {}
    us_m = dual_market.get("us_market") or {}
    cn_macro = dual_market.get("cn_macro") or {}
    us_macro = dual_market.get("us_macro") or {}
    gm = dual_market.get("global_macro") or {}

    _, csi_chg = _extract_benchmark_move(cn_m.get("benchmarks") or [], "CSI300")
    _, ndx_chg = _extract_benchmark_move(us_m.get("benchmarks") or [], "NDX")
    _, spx_chg = _quote_num(quotes, "SPX", "US_SPY")
    _, sox_chg = _quote_num(quotes, "SOX", "US_SMH")
    us10y_px, us10y_chg = _quote_num(quotes, "US10Y")
    dxy_px, dxy_chg = _quote_num(quotes, "DXY")
    _, xau_chg = _quote_num(quotes, "XAU", "SH_AU")
    _, brent_chg = _quote_num(quotes, "BRENT", "WTI")
    vix_px, _ = _quote_num(quotes, "VIX")

    cn_idx = float(snapshot.market_sentiment_index if snapshot else cn_macro.get("sentiment_index") or 0.0)
    us_idx = float(us_macro.get("sentiment_index") or gm.get("sentiment_index") or 0.0)

    # 1. Deterministic composite directional stance (-100..+100)
    gate = (macro_signals or {}).get("us_risk_gate") or {}
    gate_status = str(gate.get("status") or "neutral")
    if gate.get("score") is not None:
        us_score = float(gate["score"])
    else:
        us_bits: list[float] = []
        if spx_chg is not None:
            us_bits.append(max(-100.0, min(100.0, spx_chg * 26.0)))
        if ndx_chg is not None:
            us_bits.append(max(-100.0, min(100.0, ndx_chg * 22.0)))
        if us_idx != 0.0:
            us_bits.append(us_idx)
        us_score = sum(us_bits) / len(us_bits) if us_bits else 0.0

    csi_score = max(-100.0, min(100.0, float(csi_chg) * 28.0)) if csi_chg is not None else 0.0
    super_rows = list((macro_signals or {}).get("super_sectors") or [])
    top_pulse_vals = sorted((float(r.get("pulse_score") or 0.0) for r in super_rows), reverse=True)[:2]
    top_pulse_avg = sum(top_pulse_vals) / len(top_pulse_vals) if top_pulse_vals else 0.0

    is_pre_open = edition["edition_code"] == "pre_open_morning"
    if is_pre_open:
        composite = 0.44 * us_score + 0.30 * cn_idx + 0.14 * csi_score + 0.12 * top_pulse_avg
    else:
        composite = 0.34 * us_score + 0.28 * cn_idx + 0.24 * csi_score + 0.14 * top_pulse_avg
    composite = round(max(-100.0, min(100.0, composite)), 1)

    if composite >= 20.0:
        stance_code, stance_label, stance_icon, stance_tone = "bullish", "偏多看待", "📈", "up"
        stance_phrase = "市场暖风较清晰，顺势跟踪领涨主线"
    elif composite >= 7.0:
        stance_code, stance_label, stance_icon, stance_tone = "mild_bull", "震荡偏多", "🌤️", "up"
        stance_phrase = "结构性机会占优，关注主线承接"
    elif composite > -10.0:
        stance_code, stance_label, stance_icon, stance_tone = "neutral", "中性震荡", "⚖️", "warn"
        stance_phrase = "板块轮动分化为主，控制节奏"
    elif composite > -24.0:
        stance_code, stance_label, stance_icon, stance_tone = "mild_bear", "震荡偏空", "🌧️", "down"
        stance_phrase = "防御情绪占上风，控制仓位为主"
    else:
        stance_code, stance_label, stance_icon, stance_tone = "bearish", "偏空防守", "🛡️", "down"
        stance_phrase = "优先防守避险，不宜盲目追高"

    # Hard overseas risk-off safety cap
    if gate_status == "risk_off" and stance_code in ("bullish", "mild_bull", "neutral"):
        stance_code = "bearish" if composite <= -16.0 else "mild_bear"
        stance_label = "偏空防守" if stance_code == "bearish" else "震荡偏空"
        stance_icon = "🛡️" if stance_code == "bearish" else "🌧️"
        stance_tone = "down"
        stance_phrase = "海外风险闸门偏紧，以防守谨慎为主"
    elif gate_status == "caution" and stance_code in ("bullish", "mild_bull"):
        stance_code, stance_label, stance_icon, stance_tone = "neutral", "中性震荡", "⚖️", "warn"
        stance_phrase = "外盘略有扰动，按结构分化看待"

    # 2. Extract Favored (相对看好/重点关注) & Caution (短期谨慎/留意承压)
    favored: list[dict[str, Any]] = []
    caution: list[dict[str, Any]] = []
    _neg_headline_re = re.compile(
        r"同比降|环比降|同比下降|环比下降|下降\d|下滑|大跌|暴跌|重挫|亏损|负增长|缩水|跌超|减持|违约|被查|立案|处罚",
        re.IGNORECASE,
    )

    if super_rows:
        is_bear_tape = stance_code in ("mild_bear", "bearish")

        def _fav_rank(r: dict[str, Any]) -> float:
            sc = float(r.get("pulse_score") or 0.0) * 0.72 + float(r.get("swing_score") or 0.0) * 0.28
            if r.get("crowded"):
                sc -= 14.0
            if is_bear_tape and str(r.get("style") or "") == "defensive":
                sc += 12.0
            return sc

        ranked_fav = sorted(super_rows, key=_fav_rank, reverse=True)
        for r in ranked_fav[:3]:
            p_sc = float(r.get("pulse_score") or 0.0)
            s_sc = float(r.get("swing_score") or 0.0)
            is_def = str(r.get("style") or "") == "defensive"
            if p_sc <= -4.0 and s_sc <= 0.0 and not (is_bear_tape and is_def and p_sc > -10.0):
                continue
            if len(favored) >= 2 and p_sc < 8.0 and s_sc < 8.0:
                break
            us_sp = float(r.get("us_spillover") or 0.0)
            pos60 = r.get("pos_60d")
            if is_bear_tape and is_def:
                tag = "避险防守"
            elif us_sp >= 15.0:
                tag = "外盘顺风"
            elif pos60 is not None and float(pos60) <= 35.0:
                tag = "低位催化"
            elif p_sc >= 12.0:
                tag = "资金与催化共振"
            else:
                tag = "相对占优"
            reasons = r.get("reasons") or []
            _weak_f_re = re.compile(
                r"美国最高法院.*苹果|Masimo|Apple\s*Watch|WhatsApp.*(?:SIM|Meta|印度)|美印签署贸易协议|津巴布韦|BancFirst|肯尼亚央行|香港学生宿位",
                re.IGNORECASE,
            )
            # Strictly exclude negative polarity or decline-worded headlines from favored rationale
            picked_ev: dict[str, Any] = {}
            top_evs = r.get("top_events") or []
            for cand_ev in top_evs:
                s_cand = str(cand_ev.get("summary") or "")
                pol_c = str(cand_ev.get("polarity") or "neutral")
                if pol_c == "positive" and s_cand and not _weak_f_re.search(s_cand) and not _neg_headline_re.search(s_cand):
                    picked_ev = cand_ev
                    break
            if not picked_ev:
                for cand_ev in top_evs:
                    s_cand = str(cand_ev.get("summary") or "")
                    pol_c = str(cand_ev.get("polarity") or "neutral")
                    if pol_c != "negative" and s_cand and not _weak_f_re.search(s_cand) and not _neg_headline_re.search(s_cand):
                        picked_ev = cand_ev
                        break
            ev_sum = _trim_zh_clause(str(picked_ev.get("summary") or ""), 36)
            r_clean = _trim_zh_clause(_clean_plain_reason(reasons[0]), 36) if reasons else ""
            if r_clean and _neg_headline_re.search(r_clean):
                r_clean = ""
            r_text = ev_sum if (ev_sum and ("板块消息与产业催化较活跃" in r_clean or not r_clean)) else (
                r_clean or _trim_zh_clause(str(r.get("macro_drivers") or "资金与景气度相对占优"), 36)
            )
            favored.append(
                {
                    "name": str(r.get("name") or ""),
                    "plain": str(r.get("plain") or ""),
                    "tag": tag,
                    "reason": r_text,
                    "etf_1d": r.get("etf_1d"),
                    "pos_60d": r.get("pos_60d"),
                }
            )

        fav_names = {f["name"] for f in favored}
        ranked_caut = sorted(super_rows, key=lambda r: float(r.get("pulse_score") or 0.0))
        for r in ranked_caut:
            if len(caution) >= 2:
                break
            nm = str(r.get("name") or "")
            p_sc = float(r.get("pulse_score") or 0.0)
            crowded = bool(r.get("crowded"))
            if nm in fav_names and not crowded:
                continue
            if p_sc <= -6.0:
                picked_neg: dict[str, Any] = {}
                for cand_ev in (r.get("top_events") or []):
                    if str(cand_ev.get("polarity") or "") == "negative" and cand_ev.get("summary"):
                        picked_neg = cand_ev
                        break
                if not picked_neg:
                    for cand_ev in (r.get("top_events") or []):
                        if str(cand_ev.get("polarity") or "") != "positive" and cand_ev.get("summary"):
                            picked_neg = cand_ev
                            break
                reasons = r.get("reasons") or []
                r_text = (
                    _trim_zh_clause(_clean_plain_reason(reasons[0]), 36)
                    if reasons
                    else _trim_zh_clause(str(picked_neg.get("summary") or "近期消息面或外盘映射偏冷"), 36)
                )
                caution.append(
                    {
                        "name": nm,
                        "plain": str(r.get("plain") or ""),
                        "tag": "短期承压",
                        "reason": r_text,
                        "etf_1d": r.get("etf_1d"),
                        "pos_60d": r.get("pos_60d"),
                    }
                )
            elif crowded and r.get("etf_5d") is not None:
                caution.append(
                    {
                        "name": nm,
                        "plain": str(r.get("plain") or ""),
                        "tag": "连涨防追高",
                        "reason": f"近5日涨 {float(r['etf_5d']):+.1f}%，短线偏快宜等回踩",
                        "etf_1d": r.get("etf_1d"),
                        "pos_60d": r.get("pos_60d"),
                    }
                )
    else:
        cn_rows = _flatten_cn_sectors(dual_market)
        priced = sorted([s for s in cn_rows if s.get("etf_change_1d_pct") is not None], key=lambda x: -float(x["etf_change_1d_pct"]))
        for s in priced[:2]:
            chg = float(s["etf_change_1d_pct"])
            if chg >= 0.3 or not favored:
                sec = str(s["sector"])
                raw_lead = str(s.get("lead_summary") or "")
                lead_safe = raw_lead if (raw_lead and not _neg_headline_re.search(raw_lead)) else "资金与板块表现相对靠前"
                favored.append(
                    {
                        "name": sec,
                        "plain": SECTOR_PLAIN_NAMES.get(sec, ""),
                        "tag": f"盘面走强 {chg:+.1f}%" if chg >= 0.3 else "相对活跃",
                        "reason": _trim_zh_clause(lead_safe, 36),
                        "etf_1d": chg,
                    }
                )
        bears = sorted(
            [s for s in cn_rows if float(s.get("sentiment_index") or 0.0) < -12.0],
            key=lambda x: float(x.get("sentiment_index") or 0.0),
        )
        for s in bears[:2]:
            sec = str(s["sector"])
            caution.append(
                {
                    "name": sec,
                    "plain": SECTOR_PLAIN_NAMES.get(sec, ""),
                    "tag": "消息偏冷",
                    "reason": _trim_zh_clause(str(s.get("lead_summary") or "负面消息偏集中，短期观望"), 36),
                    "etf_1d": s.get("etf_change_1d_pct"),
                }
            )

    if not caution and impact_report:
        neg_shocks = [sh for sh in (impact_report.get("top_shocks") or []) if sh.get("fact_polarity") == "negative"]
        if neg_shocks:
            sh0 = neg_shocks[0]
            caution.append(
                {
                    "name": str(sh0.get("sector") or sh0.get("shock_label") or "突发扰动方向"),
                    "plain": SECTOR_PLAIN_NAMES.get(str(sh0.get("sector") or ""), ""),
                    "tag": "留意消息风险",
                    "reason": _trim_zh_clause(str(sh0.get("summary") or sh0.get("title") or ""), 36),
                }
            )

    # 2.5 Detect overnight blockbuster domestic/tech catalyst even when US headwinds cap that super-sector
    spotlight: dict[str, str] | None = None
    _spot_milestone_re = re.compile(
        r"DeepSeek|深度求索|昇腾|大模型|OpenAI|Anthropic|Claude|Google|谷歌|Gemini|DeepMind|Gemma|"
        r"Mistral|Llama|Grok|通义|Qwen|混元|豆包|英伟达|台积电|美光|HBM|光刻机|国产算力|具身智能|"
        r"语音模型|视频模型|网络安全模型|逆回购|降息|降准",
        re.IGNORECASE,
    )
    fav_reason_blob = " ".join(f.get("reason", "") for f in favored)
    best_spot: tuple[float, dict[str, str]] | None = None
    for r in super_rows:
        r_name = str(r.get("name") or "")
        for ev in (r.get("top_events") or []):
            if not ev.get("fresh"):
                continue
            pol_e = str(ev.get("polarity") or "neutral")
            if pol_e not in ("positive", "mixed"):
                continue
            s_txt = str(ev.get("summary") or "").strip()
            if not s_txt or s_txt[:16] in fav_reason_blob:
                continue
            is_bb = str(ev.get("magnitude_tier") or "") == "blockbuster"
            is_ms = bool(_spot_milestone_re.search(s_txt))
            if not (is_bb or is_ms):
                continue
            rank_v = float(ev.get("impact") or 0.0) + (25.0 if is_bb else 0.0) + (20.0 if is_ms else 0.0) + int(ev.get("source_count") or 1) * 4.0
            if best_spot is None or rank_v > best_spot[0]:
                best_spot = (
                    rank_v,
                    {
                        "sector": r_name,
                        "summary": _trim_zh_clause(s_txt, 46),
                    },
                )
    if best_spot is not None:
        spotlight = best_spot[1]

    # 3. Build crisp 1-line headline (zero repetition of stance or direction cards below)
    time_prefix = "今日盘前定调" if is_pre_open else ("当前定调" if edition["edition_code"] == "us_live_evening" else "今日定调")
    rule_headline = f"{time_prefix}【{stance_label}】：{stance_phrase}。"

    # 4. Build 3 natural, everyday-Chinese newspaper paragraphs
    p1_bits: list[str] = []
    if edition["us_session_status"] == "open_live":
        p1_bits.append("今晚美股仍在交易中，尚未最终收盘（明早 08:30 收盘定稿后会自动刷新早报）。")
    elif edition["us_session_status"] == "weekend":
        p1_bits.append("周末全球主要股市休市，以下回顾最近一个交易日的收盘格局。")
    else:
        td_txt = f"（{edition['us_trade_date']}）" if edition["us_trade_date"] else ""
        p1_bits.append(f"隔夜美股{td_txt}已收盘。")

    us_moves: list[str] = []
    if spx_chg is not None:
        us_moves.append(f"标普500 {spx_chg:+.2f}%")
    if ndx_chg is not None:
        us_moves.append(f"纳斯达克 {ndx_chg:+.2f}%")
    if sox_chg is not None:
        us_moves.append(f"费城半导体 {sox_chg:+.2f}%")
    if us_moves:
        mood_tail = (
            "整体偏暖，给今日 A 股科技与成长情绪带来顺风"
            if (ndx_chg or spx_chg or 0.0) >= 0.45
            else ("整体偏弱，开盘对风险偏好形成一定牵制" if (ndx_chg or spx_chg or 0.0) <= -0.55 else "整体涨跌温和，外盘对 A 股影响偏中性")
        )
        p1_bits.append("主要股指方面，" + "、".join(us_moves) + "，" + mood_tail + "。")

    macro_anchors: list[str] = []
    if us10y_px is not None:
        u_dir = "回落（利好成长估值）" if (us10y_chg or 0.0) <= -0.5 else ("走高（压制高估值）" if (us10y_chg or 0.0) >= 0.5 else "大体平稳")
        macro_anchors.append(f"10年期美债利率在 {us10y_px:.2f}% 附近{u_dir}")
    if dxy_px is not None and dxy_chg is not None and abs(dxy_chg) >= 0.25:
        macro_anchors.append(f"美元指数 {dxy_chg:+.2f}%")
    if brent_chg is not None and abs(brent_chg) >= 0.6:
        macro_anchors.append(f"国际油价 {brent_chg:+.1f}%")
    if xau_chg is not None and abs(xau_chg) >= 0.5:
        macro_anchors.append(f"国际黄金 {xau_chg:+.1f}%")
    if vix_px is not None and vix_px >= 20.0:
        macro_anchors.append(f"华尔街恐慌指数 VIX 升至 {vix_px:.1f}（波动偏大）")
    if macro_anchors:
        p1_bits.append("宏观风向标上，" + "，".join(macro_anchors[:3]) + "。")
    if gm_lead:
        p1_bits.append(f"海外头号消息可留意「{_trim_zh_clause(gm_lead, 44)}」。")
    overseas_para = "".join(p1_bits)

    p2_bits: list[str] = []
    cn_lbl = (cn_weather or {}).get("label") or "震荡整理"
    if csi_chg is not None:
        p2_bits.append(f"回到 A 股自身，沪深300 最新波动 {csi_chg:+.2f}%，整体盘面温度处于「{cn_lbl}」。")
    else:
        p2_bits.append(f"回到 A 股自身，当前盘面与消息面综合温度处于「{cn_lbl}」。")

    if favored and caution:
        fav_names = "、".join(f["name"] for f in favored[:2])
        caut_names = "、".join(c["name"] for c in caution[:2])
        has_defensive = any(
            any(k in str(f.get("name") or "") for k in ("红利", "金融", "公用", "黄金", "防御"))
            for f in favored[:2]
        )
        style_hint = (
            "防御红利与低位赔率方向占优，资金更看重现金流与位置安全边际"
            if has_defensive
            else "顺周期或景气主线占优，资金愿意沿着政策与产业催化做结构扩散"
        )
        p2_bits.append(
            f"资金风格呈现明显分化：{style_hint}；节奏上更宜围绕「{fav_names}」观察主线承接力，对「{caut_names}」则先等情绪与量能企稳再评估。"
        )
    elif favored:
        fav_names = "、".join(f["name"] for f in favored[:2])
        p2_bits.append(f"盘面结构相对积极，资金主攻方向集中在「{fav_names}」，重点跟踪板块领涨ETF与成交放量能否形成共振。")
    elif caution:
        caut_names = "、".join(c["name"] for c in caution[:2])
        p2_bits.append(f"整体进攻意愿偏弱，「{caut_names}」短期承压较明显，市场以防守轮动与等待企稳为主。")
    else:
        p2_bits.append("当前各主线力量相对均衡，没有单一板块大幅一枝独秀，行情以高低切换与板块轮动为主。")

    if spotlight is not None:
        p2_bits.append(
            f"产业催化方面，「{spotlight['sector']}」出现「{spotlight['summary']}」，"
            "即使大盘震荡，具备硬催化的细分方向仍容易出现独立活跃窗口。"
        )
    logic_para = "".join(p2_bits)

    p3_bits: list[str] = []
    if is_pre_open:
        if stance_code in ("bullish", "mild_bull"):
            p3_bits.append("9:30 开盘重点观察前 30 分钟成交量与领涨主线能否稳住，避免集合竞价情绪高开后盲目追涨。")
        elif stance_code in ("mild_bear", "bearish"):
            p3_bits.append("9:30 开盘重点看大盘权重与红利防守板块是否托底，等待情绪企稳后再做判断。")
        else:
            p3_bits.append("9:30 开盘后重在观察哪条主线能走出持续性，震荡市里往往“买在分歧、少追一致性高开”。")
    elif edition["edition_code"] == "us_live_evening":
        p3_bits.append("今晚重点盯紧美股收盘涨跌以及美债利率、油金的尾盘变化，系统会在明早 08:30 自动更新次日盘前早报。")
    elif edition["edition_code"] == "intraday_live":
        p3_bits.append("盘中重点对比「新闻热度」与「板块 ETF 真实涨跌」是否同步，防范利好兑现后冲高回落。")
    else:
        p3_bits.append("盘后重点留意晚间重磅政策与外盘开盘表现，明早 08:30 前会自动汇合隔夜美股结果刷新盘前早报。")

    now_mmdd = (as_of_utc8 or now_utc8()).strftime("%m-%d")
    cal_items = list(calendar_entries or [])
    c_pick = None
    for item in cal_items:
        dt_s = str(item.get("date_label") or "").strip()
        m_dt = re.match(r"^(\d{2}-\d{2})", dt_s)
        if m_dt and m_dt.group(1) < now_mmdd:
            continue
        c_pick = item
        break
    if c_pick is None and cal_items:
        c_pick = cal_items[0]
    if c_pick is not None:
        c_dt = str(c_pick.get("date_label") or "").strip()
        c_title = _trim_zh_clause(str(c_pick.get("title") or ""), 44)
        if c_title:
            dt_pre = f"{c_dt} " if c_dt else ""
            p3_bits.append(f"近期日程重点盯住「{dt_pre}{c_title}」，数据公布值与市场预期的差值往往决定下一步节奏。")
    watch_para = "".join(p3_bits)

    rule_sections = [
        {"id": "overseas", "kicker": "一、隔夜外盘与大环境怎么走", "body": overseas_para},
        {"id": "logic", "kicker": "二、为什么关注这些方向（通俗拆解）", "body": logic_para},
        {"id": "watch", "kicker": "三、今日看盘与日程要点", "body": watch_para},
    ]

    # Merge optional LLM-polished newspaper report if present and valid for today
    polished_report = None
    polished_meta = ""
    if cached_polish and str(cached_polish.get("date") or "") == date_str:
        pr = _validate_polished_report(cached_polish.get("polished_report"))
        if pr is not None:
            polished_report = pr
            win_zh = {"morning": "盘前早报", "evening": "盘后晚报", "pre_open": "盘前早报"}.get(
                str(cached_polish.get("window") or ""), str(cached_polish.get("window") or "")
            )
            ts_hm = str(cached_polish.get("generated_at") or "")[11:16]
            polished_meta = f"{win_zh} · {ts_hm}".strip(" ·")

    return {
        "edition_code": edition["edition_code"],
        "edition_badge": edition["edition_badge"],
        "us_session_status": edition["us_session_status"],
        "us_status_label": edition["us_status_label"],
        "session_note": edition["session_note"],
        "us_trade_date": edition["us_trade_date"],
        "as_of_hhmm": edition["as_of_hhmm"],
        "composite_score": composite,
        "stance_code": stance_code,
        "stance_label": stance_label,
        "stance_icon": stance_icon,
        "stance_tone": stance_tone,
        "headline": polished_report["headline"] if polished_report else rule_headline,
        "rule_headline": rule_headline,
        "polished_headline": polished_report["headline"] if polished_report else "",
        "favored": favored,
        "caution": caution,
        "spotlight": spotlight,
        "sections": polished_report["sections"] if polished_report else rule_sections,
        "rule_sections": rule_sections,
        "polished_sections": polished_report["sections"] if polished_report else [],
        "is_llm_polished": bool(polished_report),
        "polished_meta": polished_meta,
        "disclaimer": "基于隔夜外盘、公开资讯与量化规则自动合成的市场倾向早报，供宏观学习与走势观察参考，不构成任何具体买卖建议。",
    }


def build_plain_briefing(
    *,
    dual_market: dict[str, Any],
    snapshot: MarketSentimentSnapshot | None,
    quotes: dict[str, dict[str, Any]],
    impact_report: dict[str, Any] | None,
    date_str: str,
    window: str = "rolling",
    word_cloud: list[dict[str, Any]] | None = None,
    cached_polish: dict[str, Any] | None = None,
    macro_signals: dict[str, Any] | None = None,
    calendar_entries: list[dict[str, Any]] | None = None,
    as_of_utc8: datetime | None = None,
) -> dict[str, Any]:
    """Deterministically generate plain-language market briefing + newspaper-style front-page report (0 LLM)."""
    cn_m = dual_market.get("cn_market") or {}
    us_m = dual_market.get("us_market") or {}
    cn_macro = dual_market.get("cn_macro") or {}
    us_macro = dual_market.get("us_macro") or {}
    gm = dual_market.get("global_macro") or {}

    csi_lbl, csi_chg = _extract_benchmark_move(cn_m.get("benchmarks") or [], "CSI300")
    ndx_lbl, ndx_chg = _extract_benchmark_move(us_m.get("benchmarks") or [], "NDX")

    cn_idx = float(snapshot.market_sentiment_index if snapshot else cn_macro.get("sentiment_index") or 0.0)
    cn_reg = str(snapshot.market_regime if snapshot else cn_macro.get("regime") or "中性观望")
    us_idx = float(us_macro.get("sentiment_index") or gm.get("sentiment_index") or 0.0)
    us_reg = str(us_macro.get("regime") or gm.get("regime") or "中性观望")

    cn_weather = classify_weather(cn_idx, csi_chg, cn_reg)
    us_weather = classify_weather(us_idx, ndx_chg, us_reg)

    cn_rows = _flatten_cn_sectors(dual_market)
    active_cn = [s for s in cn_rows if int(s.get("total_count") or 0) > 0]

    # Pick hottest / strongest sectors (combine real ETF move + positive news mood)
    priced_cn = [s for s in cn_rows if s.get("etf_change_1d_pct") is not None]
    top_gain = sorted(priced_cn, key=lambda x: -float(x["etf_change_1d_pct"]))[:2]
    top_bull_news = sorted(
        [s for s in active_cn if float(s.get("sentiment_index") or 0.0) > 10.0],
        key=lambda x: -float(x["sentiment_index"]),
    )[:2]
    top_bear_news = sorted(
        [s for s in active_cn if float(s.get("sentiment_index") or 0.0) < -15.0],
        key=lambda x: float(x["sentiment_index"]),
    )[:2]

    # Build concise, plain-Chinese 2-sentence conclusion (zero jargon, zero buy/sell advice)
    parts: list[str] = []
    csi_desc = f"{csi_lbl} {_fmt_pct_zh(csi_chg)}" if csi_chg is not None else "A股盘面"
    parts.append(f"今天 A 股整体偏【{cn_weather['label']}】（{csi_desc}）")

    hot_names: list[str] = []
    for s in top_gain:
        sec = s["sector"]
        short_p = SECTOR_PLAIN_NAMES.get(sec, "").split("、")[0]
        chg = float(s["etf_change_1d_pct"])
        if chg >= 0.5:
            hot_names.append(f"{sec}({short_p} {chg:+.1f}%)" if short_p else f"{sec}({chg:+.1f}%)")
    if not hot_names and top_bull_news:
        for s in top_bull_news:
            sec = s["sector"]
            short_p = SECTOR_PLAIN_NAMES.get(sec, "").split("、")[0]
            hot_names.append(f"{sec}({short_p})" if short_p else sec)

    if hot_names:
        parts.append("，实盘与资金亮点集中在 " + "、".join(hot_names[:2]))
    elif top_bull_news:
        parts.append("，消息面偏暖方向在 " + "、".join(s["sector"] for s in top_bull_news[:2]))

    if top_bear_news:
        bear_names = "、".join(s["sector"] for s in top_bear_news[:2])
        parts.append(f"；消息面承压或需留意避雷的方向主要是 {bear_names}")
    parts.append("。")

    # Second sentence: overseas / macro pricing anchors
    from event_radar.provenance import is_non_financial_local_incident

    gm_events = gm.get("events") or []
    _gm_minor_noise_re = re.compile(
        r"Shopping\s+Centers|津巴布韦|肯尼亚央行|BancFirst|Apple\s*Watch|Masimo|"
        r"WhatsApp.*(?:SIM|Meta|印度)|美印签署贸易协议|香港学生宿位",
        re.IGNORECASE,
    )
    gm_lead = ""
    # Prefer Chinese macro headlines first, then Chinese non-noise, then English macro non-noise
    for require_zh, require_macro in ((True, True), (True, False), (False, True), (False, False)):
        for g_ev in gm_events[:14]:
            cand = str(g_ev.get("summary") or "").strip()
            if not cand or is_non_financial_local_incident(cand) or _gm_minor_noise_re.search(cand):
                continue
            if require_zh and not re.search(r"[\u4e00-\u9fff]", cand):
                continue
            if require_macro and not _MKT_MACRO_RE.search(cand):
                continue
            gm_lead = cand
            break
        if gm_lead:
            break

    macro_bits: list[str] = []
    if ndx_chg is not None:
        macro_bits.append(f"美股{ndx_lbl} {_fmt_pct_zh(ndx_chg)}")
    for qk, qlabel in (("XAU", "黄金"), ("BRENT", "原油"), ("US10Y", "10Y美债")):
        qv = quotes.get(qk) or {}
        qchg = qv.get("change_pct")
        if qchg is not None and abs(float(qchg)) >= 0.6:
            macro_bits.append(f"{qlabel} {float(qchg):+.1f}%")
    if macro_bits:
        parts.append(f"海外与宏观【{us_weather['label']}】：" + "、".join(macro_bits[:3]))
        if gm_lead:
            parts.append(f"，重点关注「{_trim_zh_clause(gm_lead, 42)}」")
        parts.append("。")
    elif gm_lead:
        parts.append(f"海外宏观焦点：「{_trim_zh_clause(gm_lead, 46)}」。")

    rule_one_liner = "".join(parts)

    # 3 quick-glance takeaway pills
    takeaways: list[dict[str, str]] = []

    # Pill 1: Hottest main line
    hot_src = top_gain[0] if (top_gain and float(top_gain[0]["etf_change_1d_pct"]) >= 0.4) else (top_bull_news[0] if top_bull_news else None)
    if hot_src:
        h_sec = hot_src["sector"]
        h_chg = _fmt_pct_zh(hot_src.get("etf_change_1d_pct"))
        h_lead = _trim_zh_clause(str(hot_src.get("lead_summary") or "板块活跃度居前"), 30)
        takeaways.append(
            {
                "kind": "hot",
                "icon": "🔥",
                "title": f"最热 · {h_sec} {h_chg}",
                "sub": h_lead,
            }
        )
    else:
        takeaways.append(
            {
                "kind": "hot",
                "icon": "🔥",
                "title": "最热 · 均衡轮动",
                "sub": "各板块暂未出现单一主线大幅领跑",
            }
        )

    # Pill 2: Top risk / watch-out
    shocks = (impact_report or {}).get("top_shocks") or []
    neg_shocks = [sh for sh in shocks if sh.get("fact_polarity") == "negative"]
    if neg_shocks:
        listed_shocks = [sh for sh in neg_shocks if sh.get("a_share_stocks") or sh.get("supply_chain_entity")]
        sh0 = listed_shocks[0] if listed_shocks else neg_shocks[0]
        r_lbl = sh0.get("shock_label") or sh0.get("sector") or "突发风险"
        r_sum = _trim_zh_clause(str(sh0.get("summary") or sh0.get("title") or ""), 30)
        takeaways.append(
            {
                "kind": "risk",
                "icon": "🛡️",
                "title": f"留意 · {r_lbl}",
                "sub": r_sum,
            }
        )
    elif top_bear_news:
        b0 = top_bear_news[0]
        b_lead = _trim_zh_clause(str(b0.get("lead_summary") or "负面消息偏密集"), 30)
        takeaways.append(
            {
                "kind": "risk",
                "icon": "🛡️",
                "title": f"承压 · {b0['sector']} ({b0['sentiment_index']:+.0f})",
                "sub": b_lead,
            }
        )
    else:
        takeaways.append(
            {
                "kind": "risk",
                "icon": "🛡️",
                "title": "风险 · 暂无系统性冲击",
                "sub": "未监测到重大供应链中断或黑天鹅",
            }
        )

    # Pill 3: Biggest contrast (news mood vs real ETF move)
    div_best: tuple[float, dict[str, Any], str] | None = None
    for s in active_cn:
        ret = s.get("etf_change_1d_pct")
        s_idx = float(s.get("sentiment_index") or 0.0)
        if ret is None:
            continue
        ret_f = float(ret)
        if s_idx <= -18.0 and ret_f >= 0.8:
            gap = abs(s_idx) + ret_f * 18.0
            msg = f"消息冷({s_idx:+.0f})但ETF涨{ret_f:+.1f}%，资金逆势抢跑"
            if div_best is None or gap > div_best[0]:
                div_best = (gap, s, msg)
        elif s_idx >= 20.0 and ret_f <= -0.5:
            gap = abs(s_idx) + abs(ret_f) * 18.0
            msg = f"消息暖({s_idx:+.0f})但ETF跌{ret_f:+.1f}%，留意兑现分歧"
            if div_best is None or gap > div_best[0]:
                div_best = (gap, s, msg)

    if div_best is not None:
        _, ds, dmsg = div_best
        takeaways.append(
            {
                "kind": "divergence",
                "icon": "🔀",
                "title": f"最大反差 · {ds['sector']} {_fmt_pct_zh(ds.get('etf_change_1d_pct'))}",
                "sub": dmsg,
            }
        )
    else:
        top_words = [w["word"] for w in (word_cloud or [])[:4]]
        takeaways.append(
            {
                "kind": "divergence",
                "icon": "☁️",
                "title": "热词焦点",
                "sub": (" · ".join(f"#{w}" for w in top_words)) if top_words else "行情与消息整体一致",
            }
        )

    report = build_market_report(
        dual_market=dual_market,
        snapshot=snapshot,
        quotes=quotes,
        impact_report=impact_report,
        macro_signals=macro_signals,
        date_str=date_str,
        window=window,
        as_of_utc8=as_of_utc8,
        calendar_entries=calendar_entries,
        cached_polish=cached_polish,
        cn_weather=cn_weather,
        us_weather=us_weather,
        gm_lead=gm_lead,
    )

    polished_text = ""
    polished_meta = ""
    if cached_polish and str(cached_polish.get("date") or "") == date_str:
        cand = str(cached_polish.get("polished_text") or "").strip()
        if _is_valid_polished_brief(cand):
            polished_text = cand
            polished_meta = f"{cached_polish.get('window', '')} · {str(cached_polish.get('generated_at', ''))[11:16]}".strip(" ·")

    return {
        "date": date_str,
        "window": window,
        "cn_weather": cn_weather,
        "us_weather": us_weather,
        "rule_one_liner": rule_one_liner,
        "polished_text": polished_text,
        "polished_meta": polished_meta,
        "active_summary": polished_text or rule_one_liner,
        "is_polished": bool(polished_text),
        "report": report,
        "takeaways": takeaways,
        "top_hot_words": [w["word"] for w in (word_cloud or [])[:8]],
        "disclaimer": "纯客观行情与公开新闻摘要，不构成任何投资买卖建议",
    }


_POLISH_SYSTEM_PROMPT = (
    "你是面向大众读者的客观财经早晚报专栏编辑。请严格依据提供的隔夜美股与A股客观行情、"
    "规则定调（偏多/震荡偏多/中性震荡/震荡偏空/偏空防守）、相对关注方向、承压方向与近期事实，"
    "用温和、克制、清晰易懂的日常新闻中文（就像一份好读的财经晨报），输出一个严格 JSON 对象，包含以下 4 个字段：\n"
    '  "headline": 1 句话定调（45~100字），先说清楚整体偏多/偏空/震荡，再点名相对关注与需谨慎的方向，末尾用句号；\n'
    '  "overseas_para": 1 段通俗解读（65~150字），讲清隔夜美股（若盘中则说明尚未收盘）及利率/美元/油金走势对 A 股开盘的影响；\n'
    '  "logic_para": 1 段通俗解读（70~170字），用平实的话解释为什么重点关注这些方向、为什么另一些方向需谨慎；若输入包含隔夜重磅产业催化，务必自然点出它带来的细分机会；\n'
    '  "watch_para": 1 段实用提示（40~110字），提醒今日开盘节奏与近期要盯的宏观日程。\n'
    "必须严格遵守以下红线：\n"
    "1. 保持与输入规则定调方向一致，尊重读者，语气温和平等、克制专业，绝不使用居高临下的说教口吻；\n"
    "2. 严禁出现任何买卖操作指令或个股推荐（严禁“建议买入/卖出/加仓/减仓/抄底/持有/推荐/目标价/必涨/必跌/稳赚”等词）；\n"
    "3. 每段话必须完整通顺，以中文句号、感叹号或问号收尾；\n"
    "4. 仅输出合法 JSON，不要附带任何 Markdown 代码块或多余文字。"
)


def _extract_json_dict(raw_text: str) -> dict[str, Any] | None:
    s = (raw_text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s).strip()
    try:
        parsed = json.loads(s)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        m = re.search(r"\{.*\}", s, re.DOTALL)
        if not m:
            return None
        try:
            parsed = json.loads(m.group(0))
            return parsed if isinstance(parsed, dict) else None
        except ValueError:
            return None


def _load_daily_brief_prompt() -> tuple[str, str]:
    """Load daily_brief system prompt & version from prompts/daily_brief.toml with safe fallback."""
    try:
        from event_radar.prompts import load_prompt

        spec = load_prompt("daily_brief")
        if spec.system.strip():
            return spec.render_system(), spec.version
    except Exception as exc:  # noqa: BLE001
        logger.debug("Falling back to built-in daily_brief prompt (%s)", exc)
    return _POLISH_SYSTEM_PROMPT, "daily-brief-builtin"


def polish_briefing_with_llm(
    *,
    briefing: dict[str, Any],
    store: JsonlArchiveStore,
    date_str: str,
    window: str = "rolling",
    top_headlines: list[str] | None = None,
    llm_config: LlmConfig | None = None,
    http_post: Any = None,
    write_cache: bool = True,
) -> dict[str, Any] | None:
    """Optionally run 1 lightweight LLM call (morning/evening digest only) to polish newspaper-style brief.

    Supports primary -> fallback endpoint failover, automatically strips unsupported optional
    ``reasoning_effort`` on HTTP 400, rejects proxy error banners, never touches L1 JSONL, and
    falls back cleanly to None on missing key, network error, or guardrail breach.
    """
    cfg = llm_config or LlmConfig.from_env()
    if not cfg.is_enabled:
        return None

    post_fn = http_post or _default_llm_post
    rep = briefing.get("report") or {}
    user_lines = [
        f"日期：{date_str}（时段：{window}｜{rep.get('edition_badge', '')}）",
        f"美股状态：{rep.get('us_status_label', '')}",
        f"A股天气：{briefing.get('cn_weather', {}).get('label', '')}",
        f"美股/全球天气：{briefing.get('us_weather', {}).get('label', '')}",
        f"规则定调：{rep.get('stance_label', '')}｜{rep.get('rule_headline', briefing.get('rule_one_liner', ''))}",
    ]
    if rep.get("favored"):
        fav_txt = "；".join(f"{x.get('name', '')}({x.get('tag', '')}：{x.get('reason', '')})" for x in rep["favored"][:3])
        user_lines.append(f"相对关注方向：{fav_txt}")
    if rep.get("spotlight") and isinstance(rep.get("spotlight"), dict):
        sp = rep["spotlight"]
        user_lines.append(f"隔夜重磅产业催化：{sp.get('sector', '')} — {sp.get('summary', '')}")
    if rep.get("caution"):
        caut_txt = "；".join(f"{x.get('name', '')}({x.get('tag', '')}：{x.get('reason', '')})" for x in rep["caution"][:2])
        user_lines.append(f"短期谨慎方向：{caut_txt}")
    for sec in (rep.get("rule_sections") or [])[:3]:
        user_lines.append(f"- {sec.get('kicker', '')}：{sec.get('body', '')}")
    for tk in briefing.get("takeaways", [])[:3]:
        user_lines.append(f"- {tk.get('title', '')}：{tk.get('sub', '')}")
    if briefing.get("top_hot_words"):
        user_lines.append("今日热词：" + "、".join(briefing["top_hot_words"][:8]))
    if top_headlines:
        user_lines.append("今日核心客观事实：")
        for hl in top_headlines[:6]:
            user_lines.append(f"  * {hl[:90]}")

    system_prompt, prompt_version = _load_daily_brief_prompt()
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": "\n".join(user_lines)},
    ]

    polished_report: dict[str, Any] | None = None
    polished_text = ""
    used_model = cfg.model

    for ep in cfg.iter_endpoints():
        url = f"{ep.base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {ep.api_key}",
            "Content-Type": "application/json",
        }
        payload_plain: dict[str, Any] = {
            "model": ep.model,
            "messages": messages,
            "temperature": 0.25,
            "max_tokens": 2048,
            "response_format": {"type": "json_object"},
        }
        is_gemini3_plus = ep.model.lower().startswith(("gemini-3", "gemini-4"))
        payload_fast = dict(payload_plain)
        payload_fast["reasoning_effort"] = (
            ep.reasoning_effort if ep.reasoning_effort in ("low", "medium", "high", "max") else "low"
        ) if is_gemini3_plus else "none"
        variants = [payload_fast, payload_plain]

        timeout_s = min(max(ep.timeout_sec, 25), 40)
        for vi, req_payload in enumerate(variants):
            try:
                raw_resp = post_fn(
                    url,
                    headers,
                    json.dumps(req_payload, ensure_ascii=False).encode("utf-8"),
                    timeout_s,
                )
                data = json.loads(raw_resp.decode("utf-8"))
                choice0 = data["choices"][0]
                if str(choice0.get("finish_reason") or "").lower() == "length":
                    logger.warning("Brief polish %s (%s) truncated (finish_reason=length)", ep.name, ep.model)
                    break
                msg = choice0["message"]
                raw_content = str(msg.get("content") or "").strip()
                if is_provider_error_banner(raw_content):
                    logger.warning("Brief polish %s (%s) returned provider error banner", ep.name, ep.model)
                    break
                parsed_obj = _extract_json_dict(raw_content)
                if parsed_obj is not None:
                    valid_rep = _validate_polished_report(parsed_obj)
                    if valid_rep is None:
                        logger.warning(
                            "Brief polish %s (%s) JSON failed guardrail validation (keys=%s)",
                            ep.name,
                            ep.model,
                            sorted(parsed_obj.keys()),
                        )
                        break
                    polished_report = {
                        "headline": valid_rep["headline"],
                        "overseas_para": valid_rep["sections"][0]["body"],
                        "logic_para": valid_rep["sections"][1]["body"],
                        "watch_para": valid_rep["sections"][2]["body"],
                    }
                    polished_text = valid_rep["headline"]
                    used_model = ep.model
                    break
                text = re.sub(r"\s+", " ", raw_content).strip()
                if not _is_valid_polished_brief(text):
                    logger.warning(
                        "Brief polish %s (%s) plain text failed guardrail validation (len=%d)",
                        ep.name,
                        ep.model,
                        len(text),
                    )
                    break
                polished_text = text
                used_model = ep.model
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 400 and vi == 0 and len(variants) > 1:
                    logger.info("Brief polish %s (%s) returned HTTP 400 with reasoning_effort; retrying without it", ep.name, ep.model)
                    continue
                logger.warning("Brief polish %s (%s) HTTP %s; trying fallback if configured", ep.name, ep.model, exc.code)
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning("Brief polish %s (%s) failed (%s); trying fallback if configured", ep.name, ep.model, type(exc).__name__)
                break

        if polished_text:
            break

    if not polished_text:
        return None

    record: dict[str, Any] = {
        "date": date_str,
        "window": window,
        "generated_at": now_utc8_iso(),
        "model": used_model,
        "prompt_version": prompt_version,
        "polished_text": polished_text,
        "rule_fallback": briefing.get("rule_one_liner", ""),
        "disclaimer": "客观新闻与行情白话整理，不构成投资建议",
    }
    if polished_report is not None:
        record["polished_report"] = polished_report
    serialized = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
    store.guard.assert_clean(serialized, context="daily_brief_json")
    if write_cache:
        out_path = store.data_dir / _DAILY_BRIEF_REL
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(serialized, encoding="utf-8")
    return record
