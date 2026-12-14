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
import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from event_radar.extractor import LlmConfig, _default_llm_post
from event_radar.models import L0Event, L1Fact, now_utc8_iso, parse_iso_utc8
from event_radar.sentiment import MACRO_FALLBACK_SECTOR, MarketSentimentSnapshot
from event_radar.sources.structured import STRUCT_MODEL_VERSION, fact_kind_from_url
from event_radar.storage import JsonlArchiveStore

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


def build_topic_word_cloud(
    pairs: list[tuple[L0Event, L1Fact | None]],
    *,
    target_date: str | None = None,
    max_words: int = 36,
) -> list[dict[str, Any]]:
    """Build interactive topic/catalyst word cloud data from fresh non-noise L1 tags & entities."""
    word_stats: dict[str, dict[str, Any]] = {}
    seen_eids: set[str] = set()

    # Prefer events captured on target_date (fallback to all provided pairs if too few)
    scoped: list[tuple[L0Event, L1Fact]] = []
    if target_date:
        for ev, fact in pairs:
            if fact is None or fact.is_noise or ev.event_id in seen_eids:
                continue
            if parse_iso_utc8(ev.captured_at).strftime("%Y-%m-%d") == target_date:
                seen_eids.add(ev.event_id)
                scoped.append((ev, fact))
    if len(scoped) < 15:
        scoped = []
        seen_eids.clear()
        for ev, fact in pairs:
            if fact is None or fact.is_noise or ev.event_id in seen_eids:
                continue
            seen_eids.add(ev.event_id)
            scoped.append((ev, fact))

    # Sort newest/unexpected first so attached event_ids are the most relevant
    scoped.sort(
        key=lambda p: (
            1 if p[1].is_unexpected else 0,
            1 if p[1].confirmation_level == "official" else 0,
            p[0].captured_at,
        ),
        reverse=True,
    )

    for ev, fact in scoped:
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
        for term in raw_terms:
            w = term.strip().lstrip("#").strip()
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
                    "pos": 0,
                    "neg": 0,
                    "neu": 0,
                    "sectors": Counter(),
                    "eids": [],
                }
                word_stats[wl] = st
            st["count"] += 1
            st["score"] += 1.45 if fact.is_unexpected else 1.0
            if pol == "positive":
                st["pos"] += 1
            elif pol == "negative":
                st["neg"] += 1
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
        pos_c = st["pos"]
        neg_c = st["neg"]
        if pos_c > 0 and neg_c == 0:
            pol_out = "positive"
        elif neg_c > 0 and pos_c == 0:
            pol_out = "negative"
        elif pos_c >= neg_c * 1.6 and pos_c >= 2:
            pol_out = "positive"
        elif neg_c >= pos_c * 1.6 and neg_c >= 2:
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
    """Extract deterministic struct-v1 facts into 4 frontend tabs (calendar/flows/futures/capital)."""
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen: set[str] = set()
    for ev, fact in pairs:
        if fact is None or fact.is_noise or fact.model_version != STRUCT_MODEL_VERSION:
            continue
        if ev.event_id in seen:
            continue
        seen.add(ev.event_id)
        kind = fact_kind_from_url(ev.url)
        tab = _STRUCT_TAB_MAP.get(kind, "capital")
        buckets[tab].append(
            {
                "event_id": ev.event_id,
                "kind": kind,
                "summary": (fact.fact_summary or ev.title).strip()[:100],
                "url": ev.url,
                "source": ev.source,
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


def _is_valid_polished_brief(text: str) -> bool:
    """Ensure cached or LLM-polished plain brief is complete, clean, and advice-free."""
    s = (text or "").strip()
    if not s or len(s) < 20 or len(s) > 280:
        return False
    if _FORBIDDEN_ADVICE_RE.search(s):
        return False
    return s.endswith(_TERMINAL_PUNCT)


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
    if not _is_valid_polished_brief(text):
        return None
    return data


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
) -> dict[str, Any]:
    """Deterministically generate a 10-second beginner-friendly & busy-pro market briefing (0 LLM)."""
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
        # Prefer ending cleanly at a Chinese punctuation boundary if past 55% of budget
        for sep in ("。", "；", "，", "、", ";", ","):
            pos = cut.rfind(sep)
            if pos >= int(limit * 0.55):
                return cut[:pos].rstrip("，,、；;：:")
        return cut.rstrip("，,、；;：:") + "…"

    gm_events = gm.get("events") or []
    gm_lead = ""
    for g_ev in gm_events[:12]:
        cand = str(g_ev.get("summary") or "").strip()
        if cand and not is_non_financial_local_incident(cand) and _MKT_MACRO_RE.search(cand):
            gm_lead = cand
            break
    if not gm_lead and gm_events:
        for g_ev in gm_events[:8]:
            cand = str(g_ev.get("summary") or "").strip()
            if cand and not is_non_financial_local_incident(cand):
                gm_lead = cand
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
        h_plain = SECTOR_PLAIN_NAMES.get(h_sec, "")
        h_chg = _fmt_pct_zh(hot_src.get("etf_change_1d_pct"))
        h_lead = _trim_zh_clause(str(hot_src.get("lead_summary") or "板块活跃度居前"), 54)
        takeaways.append(
            {
                "kind": "hot",
                "icon": "🔥",
                "title": f"最热主线 · {h_sec}（{h_chg}）",
                "sub": f"{h_plain}｜{h_lead}" if h_plain else h_lead,
            }
        )
    else:
        takeaways.append(
            {
                "kind": "hot",
                "icon": "🔥",
                "title": "最热主线 · 暂无明显领涨",
                "sub": "当前窗口各板块表现均衡，暂无单一主线大幅领跑",
            }
        )

    # Pill 2: Top risk / watch-out
    shocks = (impact_report or {}).get("top_shocks") or []
    neg_shocks = [sh for sh in shocks if sh.get("fact_polarity") == "negative"]
    if neg_shocks:
        # Prefer shocks with direct listed A-share / supply-chain relevance
        listed_shocks = [sh for sh in neg_shocks if sh.get("a_share_stocks") or sh.get("supply_chain_entity")]
        sh0 = listed_shocks[0] if listed_shocks else neg_shocks[0]
        r_lbl = sh0.get("shock_label") or sh0.get("sector") or "突发风险"
        r_sum = _trim_zh_clause(str(sh0.get("summary") or sh0.get("title") or ""), 58)
        takeaways.append(
            {
                "kind": "risk",
                "icon": "🛡️",
                "title": f"避雷焦点 · {r_lbl}",
                "sub": r_sum,
            }
        )
    elif top_bear_news:
        b0 = top_bear_news[0]
        b_lead = _trim_zh_clause(str(b0.get("lead_summary") or "负面消息偏密集"), 58)
        takeaways.append(
            {
                "kind": "risk",
                "icon": "🛡️",
                "title": f"承压观察 · {b0['sector']}（消息温度 {b0['sentiment_index']:+.0f}）",
                "sub": b_lead,
            }
        )
    else:
        takeaways.append(
            {
                "kind": "risk",
                "icon": "🛡️",
                "title": "避雷焦点 · 暂无系统性大雷",
                "sub": "当前窗口未监测到重大跨市场供应链中断或系统性黑天鹅",
            }
        )

    # Pill 3: Biggest contrast (news mood vs real ETF move — loved by busy pros)
    div_best: tuple[float, dict[str, Any], str] | None = None
    for s in active_cn:
        ret = s.get("etf_change_1d_pct")
        s_idx = float(s.get("sentiment_index") or 0.0)
        if ret is None:
            continue
        ret_f = float(ret)
        # Bearish news but ETF strongly up, OR bullish news but ETF down
        if s_idx <= -18.0 and ret_f >= 0.8:
            gap = abs(s_idx) + ret_f * 18.0
            msg = f"消息偏冷({s_idx:+.0f})但实盘ETF涨{ret_f:+.2f}%，警惕利空消化或资金抢跑"
            if div_best is None or gap > div_best[0]:
                div_best = (gap, s, msg)
        elif s_idx >= 20.0 and ret_f <= -0.5:
            gap = abs(s_idx) + abs(ret_f) * 18.0
            msg = f"好消息偏多({s_idx:+.0f})但实盘ETF跌{ret_f:+.2f}%，留意利好兑现分歧"
            if div_best is None or gap > div_best[0]:
                div_best = (gap, s, msg)

    if div_best is not None:
        _, ds, dmsg = div_best
        takeaways.append(
            {
                "kind": "divergence",
                "icon": "🔀",
                "title": f"最大反差 · {ds['sector']}（ETF {_fmt_pct_zh(ds.get('etf_change_1d_pct'))}）",
                "sub": dmsg,
            }
        )
    else:
        top_words = [w["word"] for w in (word_cloud or [])[:4]]
        takeaways.append(
            {
                "kind": "divergence",
                "icon": "☁️",
                "title": "今日焦点热词",
                "sub": (" · ".join(f"#{w}" for w in top_words)) if top_words else "行情与消息整体保持一致",
            }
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
        "takeaways": takeaways,
        "top_hot_words": [w["word"] for w in (word_cloud or [])[:8]],
        "disclaimer": "纯客观行情与公开新闻摘要，不构成任何投资买卖建议",
    }


_POLISH_SYSTEM_PROMPT = (
    "你是面向投资新手与忙碌投资者的客观财经翻译官。请根据提供的当日客观行情数据、行业冷暖与头号事实，"
    "用亲切、清晰、零晦涩术语的日常中文，写出 2~3 句「今日一眼看懂大白话总评」（总字数 70~140 字）。\n"
    "必须严格遵守以下红线：\n"
    "1. 只陈述已发生的客观事实、涨跌数据与因果关联，帮小白听懂“今天市场热不热、钱和好消息在哪、有哪些要留意的风险”；\n"
    "2. 严禁输出任何主观买卖建议、操作指令（严禁出现“建议买入/卖出/加仓/减仓/抄底/持有/推荐/目标价”等字样）；\n"
    "3. 严禁预测未来涨跌或输出主观情绪打分；\n"
    "4. 仅输出纯文本段落，不要使用 Markdown 标题、项目符号或免责声明套话。"
)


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
    """Optionally run 1 lightweight LLM call (morning/evening digest only) to polish plain-Chinese brief.

    Never touches L1 JSONL; falls back cleanly to None on missing key, network error, or guardrail breach.
    """
    cfg = llm_config or LlmConfig.from_env()
    if not cfg.is_enabled:
        return None

    post_fn = http_post or _default_llm_post
    user_lines = [
        f"日期：{date_str}（时段：{window}）",
        f"A股天气：{briefing.get('cn_weather', {}).get('label', '')}",
        f"美股/全球天气：{briefing.get('us_weather', {}).get('label', '')}",
        f"规则基准摘要：{briefing.get('rule_one_liner', '')}",
    ]
    for tk in briefing.get("takeaways", [])[:3]:
        user_lines.append(f"- {tk.get('title', '')}：{tk.get('sub', '')}")
    if briefing.get("top_hot_words"):
        user_lines.append("今日热词：" + "、".join(briefing["top_hot_words"][:8]))
    if top_headlines:
        user_lines.append("今日核心客观事实：")
        for hl in top_headlines[:6]:
            user_lines.append(f"  * {hl[:90]}")

    payload: dict[str, Any] = {
        "model": cfg.model,
        "messages": [
            {"role": "system", "content": _POLISH_SYSTEM_PROMPT},
            {"role": "user", "content": "\n".join(user_lines)},
        ],
        "temperature": 0.25,
        "max_tokens": 420,
    }
    url = f"{cfg.base_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {cfg.api_key}",
        "Content-Type": "application/json",
    }
    try:
        raw_resp = post_fn(
            url,
            headers,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            min(cfg.timeout_sec, 18),
        )
        data = json.loads(raw_resp.decode("utf-8"))
        choice0 = data["choices"][0]
        if str(choice0.get("finish_reason") or "").lower() == "length":
            return None
        msg = choice0["message"]
        text = str(msg.get("content") or "").strip()
        text = re.sub(r"\s+", " ", text).strip()
        if not _is_valid_polished_brief(text):
            return None
    except Exception:  # noqa: BLE001
        return None

    record = {
        "date": date_str,
        "window": window,
        "generated_at": now_utc8_iso(),
        "model": cfg.model,
        "polished_text": text,
        "rule_fallback": briefing.get("rule_one_liner", ""),
        "disclaimer": "客观新闻与行情白话整理，不构成投资建议",
    }
    serialized = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
    store.guard.assert_clean(serialized, context="daily_brief_json")
    if write_cache:
        out_path = store.data_dir / _DAILY_BRIEF_REL
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(serialized, encoding="utf-8")
    return record
