"""Zero-LLM Standalone Full-Item Price Wall (`docs/prices.html`) & Detail Sub-Pages (`docs/prices/<id>.html`).

Builds a warm-editorial, zero-CDN standalone price wall and per-item interactive trend chart
pages strictly from:
- Declarative catalog `rules/price_wall.toml`
- Derived live quote snapshot `views/quotes.json`
- Derived historical daily OHLC snapshot `views/price_history.json`
- Immutable append-only `data/l0 + data/l1` JSONL archives (read-only)

Strict intellectual-honesty principles:
- ZERO LLM calls, ZERO subjective target prices, ZERO stock recommendations.
- All reference ranges, historical percentile positions, MA20 deviations, and event overlays
  are deterministically computed from real historical OHLC prices and frozen PIT L1 facts.
"""

from __future__ import annotations

import json
import re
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
from event_radar.quotes import load_macro_quotes_snapshot, load_price_history_snapshot
from event_radar.sessions import publish_lag_hours
from event_radar.storage import JsonlArchiveStore

_ASCII_SHORT_RE = re.compile(r"^[a-z0-9_+.-]{1,5}$")
_SHINGLE_CLEAN_RE = re.compile(r"[^\w\u4e00-\u9fff]+", re.UNICODE)
_CONF_ORDER = {"official": 0, "media_reported": 1, "rumor_or_commentary": 2}

# Plain-language household translation for upstream industrial/financial benchmarks
_DEFAULT_LIFE_LINKS: dict[str, str] = {
    "brent": "加油站 92/95 号汽油与塑料快递袋的全球源头油价",
    "wti": "北美汽油与全球化工原料的风向标",
    "sc_crude": "人民币计价原油基准，直接影响国内成品油调价与运费",
    "us_ng": "冬季取暖燃气、化肥成本与 AI 机房发电燃料参考",
    "coal": "国内火电电费底价与钢铁/煤化工原料底座",
    "scfi": "跨境网购、进口牛肉与日用消费品海运集装箱运费",
    "pp_fut": "外卖餐盒、矿泉水瓶盖、无纺布与编织袋的直接塑料原料",
    "pe_fut": "快递包装袋、保鲜膜、超市塑料袋与农膜的直接原料",
    "pvc_fut": "家里装修的下水管、电线套管与门窗型材原料",
    "pta_fut": "速干衣、羽绒服面料、运动服与矿泉水瓶（涤纶/PET）的原料",
    "eb_fut": "快递泡沫箱、家电外壳（冰箱/洗衣机内胆）的塑胶原料",
    "lpg_fut": "家用瓶装液化气与化工轻烃裂解原料",
    "glass_fut": "家里门窗玻璃、汽车挡风玻璃与建筑幕墙原片",
    "soda_fut": "制造门窗玻璃、光伏玻璃与日常洗涤剂的核心化工原料",
    "xau": "全球金价总锚，直接决定国内金店首饰与银行金条大方向",
    "sh_au": "商场金店手镯/项链的纯金原料底价，对比挂牌价一眼看清工费溢价",
    "xag": "银饰、光伏电池导电浆料与电子焊料原料",
    "lme_cu": "家里电线、空调铜管与 AI 机房供电铜缆的全球铜价风向标",
    "sh_cu": "空调铜管、家装电线与充电桩线束的国内原料价",
    "sh_al": "断桥铝门窗、手机金属中框、易拉罐与新能源车车身材料",
    "lc_fut": "一辆纯电车 60 度大电池里的核心锂盐成本，直接左右电车价格",
    "si_fut": "屋顶光伏板与有机硅密封胶/洗护原料的底层材料",
    "tsla": "全球电动车与智能驾驶定价风向标",
    "us10y": "全球无风险利率总锚，牵动黄金、汇率与海外科技定价",
    "cn10y_etf": "国内无风险利率晴雨表，间接折射存款与房贷利率趋势",
    "dxy": "美元强弱温度计，美元走强通常会压低大宗商品与非美货币",
    "usdcnh": "出国旅游、海淘数码与进口牛肉/大豆/芯片的人民币换算汇率",
    "vix": "海外金融市场恐慌温度计，数值越高代表市场波动越剧烈",
    "nvda": "ChatGPT / DeepSeek 等 AI 算力机房里最贵核心芯片的定价源头",
    "tsm": "苹果 iPhone、高通骁龙与 AI 芯片最上游的先进晶圆代工霸主",
    "asml": "造出手机 3nm 芯片与 AI 算力芯片必须依赖的光刻机源头",
    "avgo": "Google 自研 TPU 芯片与数据中心高速交换芯片的核心定制商",
    "mu": "智能手机 16G+512G 内存闪存涨价与 AI 高速显存 HBM 的核心原厂",
    "vrt": "AI 算力机房液冷散热与高功率供电设备核心代表",
    "sox": "全球芯片与消费电子上游景气度风向标",
    "ndx": "全球科技与消费互联网巨头整体景气度标尺",
    "spx": "美国 500 家核心企业大盘标尺",
    "csi300": "国内核心大盘企业整体表现标尺",
}

_DEFAULT_LINKED_PRODUCTS: dict[str, list[str]] = {
    "brent": ["gasoline_mobility"],
    "wti": ["gasoline_mobility"],
    "sc_crude": ["gasoline_mobility"],
    "coal": ["gasoline_mobility", "ai_pricing"],
    "scfi": ["beef", "gasoline_mobility"],
    "xau": ["gold_jewelry"],
    "sh_au": ["gold_jewelry"],
    "sh_cu": ["smartphone", "ai_pricing"],
    "sh_al": ["smartphone"],
    "lc_fut": ["gasoline_mobility", "smartphone"],
    "si_fut": ["gasoline_mobility"],
    "usdcnh": ["beef", "gold_jewelry", "smartphone"],
    "us10y": ["gold_jewelry"],
    "nvda": ["ai_pricing"],
    "tsm": ["smartphone", "ai_pricing"],
    "asml": ["smartphone", "ai_pricing"],
    "avgo": ["ai_pricing"],
    "mu": ["smartphone", "ai_pricing"],
    "vrt": ["ai_pricing"],
}


def load_price_wall_rules(path: Path | None = None) -> dict[str, Any]:
    target = path or (project_root() / "rules" / "price_wall.toml")
    return load_toml(target)


def _compile_kw_patterns(keywords: list[str]) -> list[re.Pattern[str]]:
    out: list[re.Pattern[str]] = []
    for raw in keywords:
        kw = str(raw).strip().lower()
        if not kw:
            continue
        esc = re.escape(kw)
        if _ASCII_SHORT_RE.match(kw):
            out.append(re.compile(rf"(?<![a-z0-9]){esc}(?![a-z0-9])", re.IGNORECASE))
        else:
            out.append(re.compile(esc, re.IGNORECASE))
    return out


def _shingles(text: str) -> set[str]:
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
    return (inter / float(len(a | b))) if inter else 0.0


def _round_px(val: float) -> float:
    decimals = 4 if val < 10 else (2 if val < 10000 else 1)
    return round(val, decimals)


def _compute_window_range(bars: list[dict[str, Any]], cur_price: float | None, window: int) -> dict[str, Any] | None:
    if not bars:
        return None
    sliced = bars[-window:] if len(bars) > window else bars
    lows = [float(b["l"]) for b in sliced if b.get("l") is not None]
    highs = [float(b["h"]) for b in sliced if b.get("h") is not None]
    closes = [float(b["c"]) for b in sliced if b.get("c") is not None]
    if not closes:
        return None
    lo = min(lows) if lows else min(closes)
    hi = max(highs) if highs else max(closes)
    ref_px = cur_price if (cur_price is not None and cur_price > 0) else closes[-1]
    lo = min(lo, ref_px)
    hi = max(hi, ref_px)
    mid = (lo + hi) / 2.0
    pct = 50.0 if hi <= lo else max(0.0, min(100.0, (ref_px - lo) / (hi - lo) * 100.0))
    return {
        "low": _round_px(lo),
        "high": _round_px(hi),
        "mid": _round_px(mid),
        "percentile": round(pct, 1),
        "bars": len(sliced),
        "from": str(sliced[0]["d"]),
        "to": str(sliced[-1]["d"]),
    }


def _compute_return_pct(bars: list[dict[str, Any]], cur_price: float | None, lookback: int) -> float | None:
    if len(bars) < 2 or cur_price is None or cur_price <= 0:
        return None
    idx = max(0, len(bars) - 1 - lookback)
    if idx >= len(bars) - 1:
        return None
    base = float(bars[idx]["c"])
    if base <= 0:
        return None
    return round((cur_price - base) / base * 100.0, 2)


def _classify_zone(percentile: float | None) -> tuple[str, str]:
    if percentile is None:
        return "待积累历史", ""
    if percentile >= 80.0:
        return "高位区", "warm"
    if percentile >= 60.0:
        return "偏高区", "warn"
    if percentile >= 40.0:
        return "中枢区", ""
    if percentile >= 20.0:
        return "偏低区", "info"
    return "低位区", "bull"


def _compute_price_analytics(
    bars: list[dict[str, Any]],
    live_quote: dict[str, Any] | None,
) -> dict[str, Any]:
    """Compute strictly objective historical range, percentile, returns, and MA20 stats."""
    cur_price: float | None = None
    change_pct: float | None = None
    as_of = ""
    if isinstance(live_quote, dict) and live_quote.get("price") is not None:
        try:
            cur_price = float(live_quote["price"])
        except (TypeError, ValueError):
            cur_price = None
        if live_quote.get("change_pct") is not None:
            try:
                change_pct = round(float(live_quote["change_pct"]), 2)
            except (TypeError, ValueError):
                change_pct = None
        as_of = str(live_quote.get("as_of") or "")

    if cur_price is None and bars:
        cur_price = float(bars[-1]["c"])
        as_of = as_of or str(bars[-1]["d"])
    if change_pct is None and len(bars) >= 2 and cur_price is not None:
        prev_c = float(bars[-2]["c"])
        if prev_c > 0:
            change_pct = round((cur_price - prev_c) / prev_c * 100.0, 2)

    r30 = _compute_window_range(bars, cur_price, 22)
    r90 = _compute_window_range(bars, cur_price, 63)
    r180 = _compute_window_range(bars, cur_price, 126)

    ma20: float | None = None
    ma20_diff_pct: float | None = None
    if len(bars) >= 5:
        tail20 = [float(b["c"]) for b in bars[-20:]]
        ma20 = _round_px(sum(tail20) / len(tail20))
        if cur_price is not None and ma20 > 0:
            ma20_diff_pct = round((cur_price - ma20) / ma20 * 100.0, 2)

    ret_5d = _compute_return_pct(bars, cur_price, 5)
    ret_30d = _compute_return_pct(bars, cur_price, 22)
    ret_90d = _compute_return_pct(bars, cur_price, 63)
    ret_180d = _compute_return_pct(bars, cur_price, 126)

    pct90 = r90["percentile"] if r90 else None
    zone_label, zone_cls = _classify_zone(pct90)
    spark60 = [float(b["c"]) for b in bars[-60:]]

    return {
        "price": _round_px(cur_price) if cur_price is not None else None,
        "change_pct": change_pct,
        "as_of": as_of,
        "bars_count": len(bars),
        "ret_5d": ret_5d,
        "ret_30d": ret_30d,
        "ret_90d": ret_90d,
        "ret_180d": ret_180d,
        "ma20": ma20,
        "ma20_diff_pct": ma20_diff_pct,
        "range_30d": r30,
        "range_90d": r90,
        "range_180d": r180,
        "zone_label": zone_label,
        "zone_cls": zone_cls,
        "sparkline": spark60,
    }


def _dedup_item_events(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(
        candidates,
        key=lambda c: (
            source_tier_rank(str(c.get("source", ""))),
            _CONF_ORDER.get(str(c.get("confirmation_level", "")), 9),
            -float(c.get("impact_weight", 0.0)),
            c["captured_at"],
        ),
    )
    clusters: list[dict[str, Any]] = []
    for item in ordered:
        sh = _shingles(item["summary"])
        pub_dt = parse_iso_utc8(item["published_at"])
        cap_dt = parse_iso_utc8(item["captured_at"])
        hit: dict[str, Any] | None = None
        for cl in clusters:
            if abs((cap_dt - cl["_cap_dt"]).total_seconds()) > 36 * 3600:
                continue
            if cl["polarity"] != item["polarity"]:
                continue
            if _jaccard(sh, cl["_sh"]) >= 0.42:
                hit = cl
                break
        if hit is not None:
            hit["_sources"].add(item["source"])
            hit["impact_weight"] = max(float(hit["impact_weight"]), float(item["impact_weight"]))
            if pub_dt < hit["_pub_dt"]:
                hit["_pub_dt"] = pub_dt
                hit["published_at"] = item["published_at"]
            if cap_dt < hit["_cap_dt"]:
                hit["_cap_dt"] = cap_dt
                hit["captured_at"] = item["captured_at"]
                hit["date"] = item["date"]
        else:
            cl = dict(item)
            cl["_sh"] = sh
            cl["_pub_dt"] = pub_dt
            cl["_cap_dt"] = cap_dt
            cl["_sources"] = {item["source"]}
            clusters.append(cl)

    out: list[dict[str, Any]] = []
    for cl in clusters:
        cl["source_count"] = len(cl["_sources"])
        cl["publish_lag_min"] = compute_publish_lag_minutes(cl["published_at"], cl["captured_at"])
        for k in ("_sh", "_pub_dt", "_cap_dt", "_sources"):
            cl.pop(k, None)
        out.append(cl)
    out.sort(key=lambda e: (e["published_at"], e["captured_at"]), reverse=True)
    return out


def _simple_event_weight(fact: L1Fact, text_hint: str) -> float:
    base = {
        "policy_macro": 26.0,
        "industry_supply": 22.0,
        "risk_negative": 24.0,
        "earnings_surprise": 18.0,
        "major_order": 16.0,
        "product_launch": 15.0,
    }.get(fact.event_type, 10.0)
    scope_m = {"macro": 1.35, "industry": 1.15, "company": 0.45}.get(fact.impact_scope, 1.0)
    conf_m = {"official": 1.3, "media_reported": 1.0, "rumor_or_commentary": 0.55}.get(
        fact.confirmation_level, 1.0
    )
    unexp_m = 1.3 if fact.is_unexpected else 0.9
    local_m = 0.28 if is_non_financial_local_incident(text_hint) else 1.0
    return round(base * scope_m * conf_m * unexp_m * local_m, 1)


def collect_price_wall_dataset(
    store: JsonlArchiveStore,
    rules_path: Path | None = None,
    sector_map: SectorMap | None = None,
    max_days: int = 30,
    max_publish_lag_hours: float = 48.0,
) -> dict[str, Any]:
    """Assemble full Price Wall dataset combining catalog, live quotes, 180D OHLC, and PIT events."""
    cfg = load_price_wall_rules(rules_path)
    meta = cfg.get("meta", {})
    categories = sorted(list(cfg.get("categories", [])), key=lambda c: int(c.get("order", 99)))
    cat_by_id = {str(c["id"]): c for c in categories if isinstance(c, dict) and c.get("id")}
    raw_items = [i for i in cfg.get("items", []) if isinstance(i, dict) and i.get("id")]

    quotes_map = load_macro_quotes_snapshot(store)
    history_map = load_price_history_snapshot(store)

    # Load linked chain metadata so Price Detail pages can jump cleanly to relevant Chain Explainer pages
    chain_meta_by_id: dict[str, dict[str, str]] = {}
    try:
        from event_radar.path_tracker import discover_tracker_rule_files, load_tracker_rules

        for p in discover_tracker_rule_files():
            ccfg = load_tracker_rules(p)
            cid = str(ccfg.get("id", ""))
            if cid:
                chain_meta_by_id[cid] = {
                    "id": cid,
                    "icon": str(ccfg.get("icon", "🧬")),
                    "short_name": str(ccfg.get("short_name", cid)),
                    "category": str(ccfg.get("category", "")),
                }
    except Exception:
        chain_meta_by_id = {}

    # Match immutable PIT L0+L1 archive events to each Price Wall item
    all_dates = sorted(store.list_dates("l0"))
    selected_dates = all_dates[-max_days:] if all_dates else []
    item_matchers = [
        (
            str(it["id"]),
            _compile_kw_patterns([str(k) for k in it.get("keywords", [])]),
            _compile_kw_patterns([str(k) for k in it.get("exclude_keywords", [])]),
        )
        for it in raw_items
    ]
    raw_events_by_item: dict[str, list[dict[str, Any]]] = {str(it["id"]): [] for it in raw_items}
    matched_pairs: list[tuple[L0Event, L1Fact]] = []

    if selected_dates:
        d_from, d_to = selected_dates[0], selected_dates[-1]
        l0_list: list[L0Event] = list(store.iter_l0(date_from=d_from, date_to=d_to))
        l1_by_id: dict[str, L1Fact] = {
            f.event_id: f for f in store.iter_l1(date_from=d_from, date_to=d_to)
        }
        for ev in l0_list:
            fact = l1_by_id.get(ev.event_id)
            if fact is None or fact.is_noise:
                continue
            matched_pairs.append((ev, fact))
            if max_publish_lag_hours > 0 and publish_lag_hours(ev) > max_publish_lag_hours:
                continue
            summary = (fact.fact_summary or ev.title).strip()
            blob = f"{ev.title} {summary} {' '.join(fact.entities)} {ev.snippet[:140]}"
            cap_dt = parse_iso_utc8(ev.captured_at)
            pub_dt = parse_iso_utc8(ev.published_at)
            cap_iso = cap_dt.replace(microsecond=0).isoformat()
            pub_iso = pub_dt.replace(microsecond=0).isoformat()
            weight = _simple_event_weight(fact, f"{ev.title} {summary}")
            base_ev = {
                "event_id": ev.event_id,
                "date": pub_dt.strftime("%Y-%m-%d"),
                "published_at": pub_iso,
                "captured_at": cap_iso,
                "source": ev.source,
                "source_tier": classify_source_tier(ev.source),
                "source_tier_label": source_tier_label(ev.source),
                "origin_publisher": extract_origin_publisher(ev.source, ev.title),
                "publish_lag_min": compute_publish_lag_minutes(pub_iso, cap_iso),
                "url": ev.url,
                "title": ev.title,
                "summary": summary,
                "polarity": fact.fact_polarity,
                "confirmation_level": fact.confirmation_level,
                "event_type": fact.event_type,
                "impact_scope": fact.impact_scope,
                "is_unexpected": fact.is_unexpected,
                "key_numbers": list(fact.key_numbers[:3]),
                "impact_weight": weight,
            }
            for iid, inc_pats, exc_pats in item_matchers:
                if exc_pats and any(p.search(blob) for p in exc_pats):
                    continue
                if inc_pats and any(p.search(blob) for p in inc_pats):
                    raw_events_by_item[iid].append(dict(base_ev))

    # Build everyday consumer products dataset (AI pricing / Smartphone / Beef / Pork / Gasoline / Gold Jewelry)
    from event_radar.product_pages import build_product_catalog_meta, collect_products_dataset

    raw_items_by_qkey: dict[str, dict[str, Any]] = {
        str(it.get("quote_key") or ""): it for it in raw_items if it.get("quote_key")
    }
    products_full = collect_products_dataset(
        pairs=matched_pairs,
        quotes_map=quotes_map,
        history_map=history_map,
        raw_items_by_qkey=raw_items_by_qkey,
        store=store,
    )
    products_meta = build_product_catalog_meta(products_full)
    product_meta_by_id = {p["id"]: p for p in products_meta}

    items_full: list[dict[str, Any]] = []
    for it in raw_items:
        iid = str(it["id"])
        qkey = str(it.get("quote_key", ""))
        cat_id = str(it.get("category_id", "general"))
        cat_cfg = cat_by_id.get(cat_id, {})
        bars = list(history_map.get(qkey, []))
        live_q = quotes_map.get(qkey)
        analytics = _compute_price_analytics(bars=bars, live_quote=live_q)

        deduped_evs = _dedup_item_events(raw_events_by_item.get(iid, []))
        pos_cnt = sum(1 for e in deduped_evs if e["polarity"] == "positive")
        neg_cnt = sum(1 for e in deduped_evs if e["polarity"] == "negative")
        latest_ev = deduped_evs[0] if deduped_evs else None

        # Objective factual synthesis (zero price predictions!)
        r90 = analytics["range_90d"]
        ma_diff = analytics["ma20_diff_pct"]
        parts: list[str] = []
        if r90 is not None:
            parts.append(
                f"当前位于近90日区间（{r90['low']} ~ {r90['high']}）第 {r90['percentile']}% 分位（{analytics['zone_label']}）"
            )
        if ma_diff is not None:
            sign = "+" if ma_diff >= 0 else ""
            parts.append(f"较 20 日均线（{analytics['ma20']}）偏离 {sign}{ma_diff}%")
        if deduped_evs:
            parts.append(f"近30日捕获 {len(deduped_evs)} 条关联催化（🟢{pos_cnt} 偏多 / 🔴{neg_cnt} 偏空）")
        else:
            parts.append("近30日归档中暂无直接高相关催化，可结合宏观利率与关联链条交叉观察")
        objective_summary = "；".join(parts) + "。"

        linked_chains = [
            chain_meta_by_id[cid]
            for cid in it.get("linked_chains", [])
            if str(cid) in chain_meta_by_id
        ]
        raw_lp_ids = [str(x) for x in it.get("linked_products", [])] or _DEFAULT_LINKED_PRODUCTS.get(iid, [])
        linked_products = [
            {
                "id": product_meta_by_id[pid]["id"],
                "icon": product_meta_by_id[pid]["icon"],
                "short_name": product_meta_by_id[pid]["short_name"],
                "price_range_label": product_meta_by_id[pid]["price_range_label"],
            }
            for pid in dict.fromkeys(raw_lp_ids)
            if pid in product_meta_by_id
        ]
        life_link = str(it.get("life_link") or _DEFAULT_LIFE_LINKS.get(iid, "")).strip()

        items_full.append(
            {
                "id": iid,
                "quote_key": qkey,
                "name": str(it["name"]),
                "short_name": str(it.get("short_name", it["name"])),
                "symbol_code": str(it.get("symbol_code", qkey)),
                "category_id": cat_id,
                "category": str(cat_cfg.get("name", cat_id)),
                "category_icon": str(cat_cfg.get("icon", "💰")),
                "icon": str(it.get("icon", "📌")),
                "unit": str(it.get("unit", "")),
                "exchange": str(it.get("exchange", "")),
                "accent": str(it.get("accent", "#c95628")),
                "life_link": life_link,
                "intro": str(it.get("intro", "")),
                "pricing_drivers": [str(x) for x in it.get("pricing_drivers", [])],
                "watch_guide": str(it.get("watch_guide", "")),
                "linked_chains": linked_chains,
                "linked_products": linked_products,
                "related_ids": [str(x) for x in it.get("related_items", [])],
                "sw_sectors": [str(x) for x in it.get("sw_sectors", [])],
                "analytics": analytics,
                "objective_summary": objective_summary,
                "events_count": len(deduped_evs),
                "pos_count": pos_cnt,
                "neg_count": neg_cnt,
                "latest_event": (
                    {
                        "summary": latest_ev["summary"],
                        "published_at": latest_ev["published_at"],
                        "polarity": latest_ev["polarity"],
                    }
                    if latest_ev
                    else None
                ),
                "bars": bars,
                "events": deduped_evs[:80],
            }
        )

    # Optional collapsible A-share industry ETF strip on the Poster Wall (grouped by unique real ETF)
    sw_etfs: list[dict[str, Any]] = []
    try:
        smap = sector_map or SectorMap.load()
        etf_buckets: dict[str, dict[str, Any]] = {}
        for sec in smap.sectors:
            if not sec.etf_symbol:
                continue
            q = quotes_map.get(f"ETF_{sec.etf_symbol}")
            if not (isinstance(q, dict) and q.get("price") is not None):
                continue
            if sec.etf_symbol not in etf_buckets:
                etf_buckets[sec.etf_symbol] = {
                    "etf_name": sec.etf_name or f"{sec.name}ETF",
                    "etf_is_proxy": sec.etf_is_proxy,
                    "sectors": [sec.name],
                    "symbol": sec.etf_symbol,
                    "price": q.get("price"),
                    "change_pct": q.get("change_pct"),
                    "as_of": str(q.get("as_of") or ""),
                }
            else:
                etf_buckets[sec.etf_symbol]["sectors"].append(sec.name)
        for item in etf_buckets.values():
            item["sector"] = " / ".join(item["sectors"])
            sw_etfs.append(item)
    except Exception:
        sw_etfs = []

    return {
        "generated_at": now_utc8_iso(),
        "version": str(meta.get("version", "price-wall-v2")),
        "title": str(meta.get("title", "全物品价格墙")),
        "subtitle": str(meta.get("subtitle", "")),
        "products": products_full,
        "products_meta": products_meta,
        "categories": categories,
        "items": items_full,
        "sw_etfs": sw_etfs,
    }


_PRICE_WALL_INDEX_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>Event Radar · 全物品价格墙与参考价格区间</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><text y='24' font-size='24'>💰</text></svg>" />
  <style>
    :root, :root[data-theme="light"] {
      --bg: #f6f4ef;
      --paper: #efeae1;
      --card: #ffffff;
      --border: rgba(28, 25, 20, 0.09);
      --border-strong: rgba(28, 25, 20, 0.17);
      --text: #1c1914;
      --text-2: #575249;
      --muted: #8a8377;
      --accent: #c95628;
      --accent-soft: rgba(201, 86, 40, 0.11);
      --accent-2: #1d5b96;
      --blue-soft: rgba(29, 91, 150, 0.11);
      --bull: #15803d;
      --bull-soft: rgba(21, 128, 61, 0.11);
      --bear: #c2392d;
      --bear-soft: rgba(194, 57, 45, 0.11);
      --warn: #b4690e;
      --warn-soft: rgba(180, 105, 14, 0.12);
      --shadow-sm: 0 2px 8px rgba(28, 25, 20, 0.045);
      --shadow-md: 0 14px 32px rgba(28, 25, 20, 0.085);
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      --sans: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Segoe UI", "Microsoft YaHei", sans-serif;
    }
    :root[data-theme="dark"] {
      --bg: #121417;
      --paper: #191d22;
      --card: #1f242b;
      --border: rgba(244, 240, 232, 0.09);
      --border-strong: rgba(244, 240, 232, 0.18);
      --text: #f1ede6;
      --text-2: #b9b2a7;
      --muted: #827c72;
      --accent: #e0764a;
      --accent-soft: rgba(224, 118, 74, 0.16);
      --accent-2: #62a5e8;
      --blue-soft: rgba(98, 165, 232, 0.15);
      --bull: #34d399;
      --bull-soft: rgba(52, 211, 153, 0.16);
      --bear: #f87171;
      --bear-soft: rgba(248, 113, 113, 0.16);
      --warn: #fbbf24;
      --warn-soft: rgba(251, 191, 36, 0.16);
      --shadow-sm: 0 2px 10px rgba(0, 0, 0, 0.28);
      --shadow-md: 0 18px 40px rgba(0, 0, 0, 0.48);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; background: var(--bg); color: var(--text);
      font-family: var(--sans); font-size: 14px; line-height: 1.5;
      -webkit-font-smoothing: antialiased; padding-bottom: 56px;
    }
    .page { max-width: 1380px; margin: 0 auto; padding: 14px 18px 0; display: flex; flex-direction: column; gap: 16px; }
    .mono { font-family: var(--mono); font-variant-numeric: tabular-nums; }
    .muted { color: var(--muted); }
    .row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .grp { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }

    /* Unified Top Navigation */
    .topbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 2px; }
    .brand { display: flex; align-items: center; gap: 9px; font-weight: 700; font-size: 15px; }
    .brand-mark {
      width: 28px; height: 28px; border-radius: 9px;
      background: var(--card); border: 1px solid var(--border); box-shadow: var(--shadow-sm);
      display: inline-flex; align-items: center; justify-content: center; font-size: 15px;
    }
    .nav-btn {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 6px 13px; border-radius: 999px;
      border: 1px solid var(--border); background: var(--card); color: var(--text-2);
      font-size: 12.5px; font-weight: 600; text-decoration: none; cursor: pointer;
      box-shadow: var(--shadow-sm); transition: all 0.14s ease;
    }
    .nav-btn:hover { border-color: var(--border-strong); color: var(--text); transform: translateY(-1px); }
    .nav-btn.primary { background: var(--text); color: var(--bg); border-color: var(--text); }

    /* Editorial Hero */
    .hero { display: flex; flex-direction: column; gap: 6px; padding: 4px 2px 2px; }
    .hero h1 { margin: 0; font-size: clamp(22px, 2.8vw, 32px); font-weight: 800; letter-spacing: -0.025em; line-height: 1.22; }
    .hero h1 .accent { color: var(--accent); }
    .hero-sub { font-size: 13px; color: var(--text-2); display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }

    /* Filter & Sort Bar */
    .filter-bar {
      background: var(--card); border: 1px solid var(--border); border-radius: 16px;
      padding: 12px 16px; box-shadow: var(--shadow-sm);
      display: flex; flex-direction: column; gap: 10px;
    }
    .cat-pills { display: flex; flex-wrap: wrap; gap: 7px; }
    .cat-pill {
      padding: 6px 13px; border-radius: 999px; border: 1px solid var(--border);
      background: var(--paper); color: var(--text-2); font-size: 12.5px; font-weight: 600;
      cursor: pointer; transition: all 0.13s ease;
    }
    .cat-pill:hover { border-color: var(--accent); color: var(--text); }
    .cat-pill.active { background: var(--text); color: var(--bg); border-color: var(--text); }
    .seg {
      display: inline-flex; flex-wrap: wrap; background: var(--paper); border: 1px solid var(--border);
      border-radius: 999px; padding: 2px; gap: 2px;
    }
    .seg button {
      border: 0; background: transparent; color: var(--text-2);
      padding: 4px 11px; border-radius: 999px; font-size: 12px; font-weight: 600; cursor: pointer;
    }
    .seg button.active { background: var(--text); color: var(--bg); }
    .search-box {
      background: var(--paper); border: 1px solid var(--border); color: var(--text);
      border-radius: 999px; padding: 6px 14px; font-size: 12.5px; min-width: 240px; max-width: 100%; outline: none;
    }
    .search-box:focus { border-color: var(--accent); background: var(--card); }

    /* Category Section & Poster Wall Grid */
    .cat-section { display: flex; flex-direction: column; gap: 11px; }
    .cat-head {
      display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 8px;
      padding: 2px 2px 7px; border-bottom: 1px solid var(--border);
    }
    .cat-head h2 { margin: 0; font-size: 17px; font-weight: 800; display: flex; align-items: center; gap: 7px; }
    .poster-grid {
      display: grid; grid-template-columns: repeat(auto-fill, minmax(292px, 1fr)); gap: 13px;
    }

    /* Editorial Poster Card */
    .poster-card {
      position: relative; overflow: hidden;
      background: var(--card); border: 1px solid var(--border); border-radius: 17px;
      padding: 15px 16px 14px; box-shadow: var(--shadow-sm);
      text-decoration: none; color: inherit;
      display: flex; flex-direction: column; gap: 10px;
      transition: transform 0.16s ease, border-color 0.16s ease, box-shadow 0.16s ease;
    }
    .poster-card::before {
      content: ""; position: absolute; top: 0; left: 0; right: 0; height: 3px;
      background: var(--card-accent, var(--accent)); opacity: 0.85;
    }
    .poster-card:hover {
      transform: translateY(-3px); border-color: var(--card-accent, var(--accent));
      box-shadow: var(--shadow-md);
    }
    .pc-top { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; }
    .pc-title-grp { display: flex; align-items: center; gap: 8px; min-width: 0; }
    .pc-icon {
      width: 34px; height: 34px; border-radius: 11px; flex-shrink: 0;
      background: var(--paper); border: 1px solid var(--border);
      display: inline-flex; align-items: center; justify-content: center; font-size: 17px;
    }
    .pc-name { font-size: 15px; font-weight: 800; line-height: 1.25; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .pc-code { font-size: 11px; color: var(--muted); font-family: var(--mono); }
    .chg-pill {
      padding: 3px 8px; border-radius: 999px; font-family: var(--mono);
      font-size: 12px; font-weight: 800; flex-shrink: 0;
      background: var(--paper); color: var(--text-2);
    }
    .chg-pill.up { background: var(--bull-soft); color: var(--bull); }
    .chg-pill.dn { background: var(--bear-soft); color: var(--bear); }

    .pc-price-row { display: flex; align-items: flex-end; justify-content: space-between; gap: 10px; }
    .pc-price { font-family: var(--mono); font-size: 24px; font-weight: 800; line-height: 1.1; letter-spacing: -0.02em; }
    .pc-unit { font-size: 11.5px; color: var(--muted); margin-top: 2px; }
    .spark-wrap { width: 116px; height: 40px; flex-shrink: 0; }

    /* Objective 90D Reference Price Range Gauge */
    .range-box {
      background: var(--paper); border: 1px solid var(--border); border-radius: 12px;
      padding: 8px 10px; display: flex; flex-direction: column; gap: 5px;
    }
    .range-top { display: flex; align-items: center; justify-content: space-between; font-size: 11.5px; }
    .zone-pill {
      padding: 1px 7px; border-radius: 999px; font-size: 11px; font-weight: 700;
      background: var(--card); color: var(--text-2); border: 1px solid var(--border);
    }
    .zone-pill.warm { background: var(--accent-soft); color: var(--accent); border-color: transparent; }
    .zone-pill.warn { background: var(--warn-soft); color: var(--warn); border-color: transparent; }
    .zone-pill.info { background: var(--blue-soft); color: var(--accent-2); border-color: transparent; }
    .zone-pill.bull { background: var(--bull-soft); color: var(--bull); border-color: transparent; }
    .gauge-track {
      position: relative; height: 7px; border-radius: 999px;
      background: linear-gradient(90deg, var(--blue-soft), var(--card), var(--accent-soft));
      border: 1px solid var(--border);
    }
    .gauge-dot {
      position: absolute; top: 50%; width: 12px; height: 12px; border-radius: 50%;
      background: var(--card-accent, var(--accent)); border: 2px solid var(--card);
      box-shadow: 0 1px 4px rgba(0,0,0,0.28); transform: translate(-50%, -50%);
    }
    .range-nums { display: flex; justify-content: space-between; font-size: 11px; color: var(--muted); font-family: var(--mono); }

    /* Recent Catalyst Preview on Card */
    .pc-foot {
      margin-top: auto; padding-top: 7px; border-top: 1px dashed var(--border);
      display: flex; flex-direction: column; gap: 4px;
    }
    .pc-news {
      font-size: 12px; color: var(--text-2); line-height: 1.4;
      display: -webkit-box; -webkit-line-clamp: 1; -webkit-box-orient: vertical; overflow: hidden;
    }
    .pc-foot-meta { display: flex; align-items: center; justify-content: space-between; font-size: 11.5px; color: var(--muted); }
    .pc-cta { color: var(--accent); font-weight: 700; }

    /* Collapsible SW 31 ETF Strip */
    .section-card {
      background: var(--card); border: 1px solid var(--border); border-radius: 18px;
      padding: 15px 18px; box-shadow: var(--shadow-sm);
    }
    .etf-grid {
      display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 9px; margin-top: 12px;
    }
    .etf-chip {
      background: var(--paper); border: 1px solid var(--border); border-radius: 11px;
      padding: 9px 11px; display: flex; flex-direction: column; gap: 3px;
      text-decoration: none; color: inherit; transition: border-color 0.13s ease;
    }
    .etf-chip:hover { border-color: var(--accent); }
    .c-up { color: var(--bull); }
    .c-dn { color: var(--bear); }
    .badge {
      display: inline-flex; align-items: center; gap: 4px; padding: 3px 9px; border-radius: 999px;
      font-size: 11.5px; font-weight: 600; background: var(--paper); color: var(--text-2);
    }
    .badge.warm { background: var(--accent-soft); color: var(--accent); }
    .life-tag {
      font-size: 11.5px; color: var(--text-2); background: var(--paper);
      border-left: 3px solid var(--card-accent, var(--accent));
      border-radius: 7px; padding: 5px 8px; line-height: 1.4;
    }

    /* Everyday Consumer Products Top Showcase */
    .prod-section { display: flex; flex-direction: column; gap: 12px; }
    .prod-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(340px, 1fr)); gap: 14px; }
    .prod-card {
      position: relative; overflow: hidden;
      background: var(--card); border: 1px solid var(--border); border-radius: 18px;
      padding: 16px 18px 15px; box-shadow: var(--shadow-sm);
      display: flex; flex-direction: column; gap: 10px;
      transition: transform 0.16s ease, border-color 0.16s ease, box-shadow 0.16s ease;
    }
    .prod-card::before {
      content: ""; position: absolute; top: 0; left: 0; right: 0; height: 4px;
      background: var(--card-accent, var(--accent));
    }
    .prod-card:hover { transform: translateY(-3px); border-color: var(--card-accent, var(--accent)); box-shadow: var(--shadow-md); }
    .prod-main-link { text-decoration: none; color: inherit; display: flex; flex-direction: column; gap: 9px; }
    .prod-range {
      font-size: 20px; font-weight: 800; color: var(--card-accent, var(--accent));
      letter-spacing: -0.01em; line-height: 1.25;
    }
    .variant-chips { display: flex; flex-wrap: wrap; gap: 6px; }
    .vchip {
      display: inline-flex; align-items: center; gap: 4px; padding: 4px 10px; border-radius: 999px;
      background: var(--paper); border: 1px solid var(--border); color: var(--text-2);
      font-size: 12px; font-weight: 600; text-decoration: none; transition: all 0.13s ease;
    }
    .vchip:hover { border-color: var(--accent); color: var(--accent); background: var(--card); }

    .empty { padding: 36px 14px; text-align: center; color: var(--muted); }
    .footer { text-align: center; font-size: 12px; color: var(--muted); padding-top: 4px; }
  </style>
</head>
<body>
  <div class="page">
    <header class="topbar">
      <div class="brand">
        <span class="brand-mark">🏷️</span>
        <span>Event Radar</span>
        <span id="wall-count-badge" class="badge warm">加载中</span>
      </div>
      <div class="grp">
        <a class="nav-btn" href="./index.html" title="首页：26节点全球宏观、民生与行业全景星图">🌐 全景星图</a>
        <span class="nav-btn primary">🏷️ 万物价格墙</span>
        <a class="nav-btn" href="./chains.html" title="按行业大类浏览特定产业链深度介绍专页">🧬 产业链手册</a>
        <a class="nav-btn" href="./dashboard.html" title="各行业每日好坏消息冷暖榜">🌡️ 每日冷暖榜</a>
        <button class="nav-btn" type="button" onclick="toggleTheme()" title="切换浅色纸面 / 深色炭黑">🌓</button>
      </div>
    </header>

    <section class="hero">
      <h1>全物品价格墙，<span class="accent">看懂东西为什么这么贵、谁在背后制造。</span></h1>
      <div class="hero-sub">
        <span id="hero-desc"></span>
        <span id="hero-updated" class="badge">更新中</span>
      </div>
    </section>

    <section class="filter-bar">
      <div class="row">
        <div class="seg" title="切换浏览层次">
          <button id="scope-all" type="button" onclick="setScope('all')">✨ 全部展示</button>
          <button id="scope-products" type="button" onclick="setScope('products')">🛒 只看生活商品</button>
          <button id="scope-raw" type="button" onclick="setScope('raw')">⛏️ 只看上游原料与锚点</button>
        </div>
        <input id="wall-search" class="search-box" style="min-width:290px;flex:1;max-width:440px;" type="search" placeholder="🔍 搜商品或原料（DeepSeek / 手机 / 牛腩 / 汽油 / 鸡蛋）" oninput="renderWall()" />
      </div>
      <div id="raw-controls" style="display:flex;flex-direction:column;gap:9px;">
        <div class="cat-pills" id="cat-pills"></div>
        <div class="row">
          <div class="seg" title="切换上游原料排序方式">
            <button id="psort-category" type="button" onclick="setSort('category')">📂 大类分组</button>
            <button id="psort-change" type="button" onclick="setSort('change')">📈 涨跌幅</button>
            <button id="psort-pct_desc" type="button" onclick="setSort('pct_desc')">🔺 90日分位高→低</button>
            <button id="psort-pct_asc" type="button" onclick="setSort('pct_asc')">🔻 90日分位低→高</button>
            <button id="psort-news" type="button" onclick="setSort('news')">🔥 资讯热度</button>
          </div>
          <span class="muted" style="font-size:12px;">💡 提示：生活商品卡片只放总参考区间，点进去按品牌/部位拆解独立供应链</span>
        </div>
      </div>
    </section>

    <div id="products-root" class="prod-section"></div>
    <div id="wall-root" style="display:flex;flex-direction:column;gap:22px;"></div>

    <section class="section-card" id="sw-etf-section" style="display:none;">
      <div class="row">
        <div>
          <strong style="font-size:15px;">📊 附：A 股主要行业场内 ETF 实时参考墙（真实简称 + 6 位代码）</strong>
          <div class="muted" style="font-size:12px;">供有进一步查询需求的朋友参考；已核对交易所真实简称与代码，标注「(代理)」表示尚无该细分单一 ETF</div>
        </div>
        <button id="etf-toggle-btn" class="nav-btn" type="button" onclick="toggleEtfStrip()">展开行业 ETF ▾</button>
      </div>
      <div id="sw-etf-grid" class="etf-grid" style="display:none;"></div>
    </section>

    <div id="footer-meta" class="footer"></div>
  </div>

  <script>
    const WALL = __PRICE_WALL_DATA__;
    const state = { scope: "all", cat: "all", sort: "category", etfOpen: false };

    try {
      const saved = localStorage.getItem("er_tracker_theme");
      if (saved === "light" || saved === "dark") document.documentElement.setAttribute("data-theme", saved);
    } catch (_e) {}

    function toggleTheme() {
      const cur = document.documentElement.getAttribute("data-theme");
      const next = cur === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("er_tracker_theme", next); } catch (_e) {}
    }

    const esc = s => String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;");

    function fmtNum(v) {
      if (v == null || Number.isNaN(Number(v))) return "—";
      const n = Number(v);
      if (Math.abs(n) >= 10000) return n.toLocaleString("en-US", { maximumFractionDigits: 1 });
      if (Math.abs(n) >= 100) return n.toLocaleString("en-US", { maximumFractionDigits: 2 });
      if (Math.abs(n) >= 10) return n.toFixed(2);
      return n.toFixed(4).replace(/0+$/, "").replace(/\.$/, "");
    }

    function renderSparklineSvg(vals, accent, chg) {
      if (!vals || vals.length < 2) {
        return `<svg viewBox="0 0 116 40" width="116" height="40"><line x1="4" y1="20" x2="112" y2="20" stroke="var(--border-strong)" stroke-dasharray="3 3" stroke-width="1.2"/></svg>`;
      }
      const min = Math.min(...vals), max = Math.max(...vals);
      const span = (max - min) || 1;
      const w = 112, h = 32, padX = 2, padY = 4;
      const pts = vals.map((v, i) => {
        const x = padX + (i / (vals.length - 1)) * w;
        const y = padY + (1 - (v - min) / span) * h;
        return [x.toFixed(1), y.toFixed(1)];
      });
      const poly = pts.map(p => `${p[0]},${p[1]}`).join(" ");
      const area = `${pts[0][0]},${h + padY} ${poly} ${pts[pts.length - 1][0]},${h + padY}`;
      const last = pts[pts.length - 1];
      const stroke = chg == null ? accent : (chg > 0 ? "var(--bull)" : (chg < 0 ? "var(--bear)" : accent));
      return `<svg viewBox="0 0 116 40" width="116" height="40" aria-hidden="true">
        <polygon points="${area}" fill="${stroke}" opacity="0.13" />
        <polyline points="${poly}" fill="none" stroke="${stroke}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" />
        <circle cx="${last[0]}" cy="${last[1]}" r="2.7" fill="${stroke}" />
      </svg>`;
    }

    function renderProductCard(p) {
      const chips = (p.variants_preview || []).map(v =>
        `<a class="vchip" href="./prices/${encodeURIComponent(p.id)}.html?item=${encodeURIComponent(v.id)}" title="直达 ${esc(v.short_name)} 价格与供应链拆解">${esc(v.icon)} ${esc(v.short_name)}</a>`
      ).join("");
      const latest = p.latest_event;
      const newsLine = latest
        ? `<div class="pc-news">${latest.polarity === "positive" ? "🟢 " : (latest.polarity === "negative" ? "🔴 " : "⚪ ")}${esc(latest.summary)}</div>`
        : `<div class="pc-news muted">${esc(p.sub_price_note || "")}</div>`;
      const fresh = p.freshness || {};
      const statusBadge = p.is_live
        ? `<span class="badge bull" title="${esc(p.live_source_name || "实时自动同步")}">🟢 实时 ${esc(String(p.live_data_date || fresh.ref_date || "").slice(5, 10))}</span>`
        : (fresh.is_stale
          ? `<span class="badge warn">⚠️ 核验超${fresh.age_days}天</span>`
          : `<span class="badge warm">${(p.variants_preview || []).length} 个分类</span>`);
      const liveHint = (p.live_headline_badges || []).length
        ? `<div style="font-size:11.5px;color:var(--bull);font-weight:700;margin-top:3px;">📡 ${esc(p.live_headline_badges[0])}</div>`
        : "";

      return `<div class="prod-card" style="--card-accent:${esc(p.accent)};">
        <a class="prod-main-link" href="./prices/${encodeURIComponent(p.id)}.html">
          <div class="pc-top">
            <div class="pc-title-grp">
              <span class="pc-icon">${esc(p.icon)}</span>
              <div style="min-width:0;">
                <div class="pc-name">${esc(p.name)}</div>
                <div class="pc-code">${esc(p.category)} · ${esc(p.variant_dimension)}</div>
              </div>
            </div>
            ${statusBadge}
          </div>
          <div>
            <div class="muted" style="font-size:11.5px;">${p.is_live ? "当日实时参考区间（点进看细分品牌/部位）" : "大致公开参考区间（点进看细分品牌/部位）"}</div>
            <div class="prod-range">${esc(p.price_range_label)}</div>
            ${liveHint}
          </div>
          <div style="font-size:12.5px;color:var(--text-2);line-height:1.5;">${esc(p.tagline)}</div>
        </a>
        <div class="variant-chips">${chips}</div>
        <div class="pc-foot">
          ${newsLine}
          <a href="./prices/${encodeURIComponent(p.id)}.html" style="text-decoration:none;" class="pc-foot-meta">
            <span>🧭 含独立微观供应链 · 📰 ${p.events_count || 0} 条动态</span>
            <span class="pc-cta">点进拆解与往回找 →</span>
          </a>
        </div>
      </div>`;
    }

    function renderCard(it) {
      const a = it.analytics || {};
      const chg = a.change_pct;
      const chgCls = chg == null ? "" : (chg > 0 ? "up" : (chg < 0 ? "dn" : ""));
      const chgTxt = chg == null ? "—" : `${chg >= 0 ? "+" : ""}${chg.toFixed(2)}%`;
      const r90 = a.range_90d;
      const pct = r90 ? r90.percentile : null;
      const rangeHtml = r90 ? `
        <div class="range-box">
          <div class="range-top">
            <span class="muted">90日参考价格区间</span>
            <span class="zone-pill ${esc(a.zone_cls || '')}">${esc(a.zone_label)} · ${pct}%</span>
          </div>
          <div class="gauge-track"><span class="gauge-dot" style="left:${Math.max(4, Math.min(96, pct))}%;"></span></div>
          <div class="range-nums">
            <span>低 ${esc(fmtNum(r90.low))}</span>
            <span>中 ${esc(fmtNum(r90.mid))}</span>
            <span>高 ${esc(fmtNum(r90.high))}</span>
          </div>
        </div>
      ` : `
        <div class="range-box">
          <div class="range-top"><span class="muted">历史参考区间</span><span class="zone-pill">积累中</span></div>
          <div class="muted" style="font-size:11.5px;">等待历史 K 线刷新后自动计算 30/90/180 日区间分位</div>
        </div>
      `;

      const latest = it.latest_event;
      const polDot = latest ? (latest.polarity === "positive" ? "🟢 " : (latest.polarity === "negative" ? "🔴 " : "⚪ ")) : "";
      const newsLine = latest
        ? `<div class="pc-news">${polDot}${esc(latest.summary)}</div>`
        : `<div class="pc-news muted">${esc(it.intro)}</div>`;

      return `<a class="poster-card" href="./prices/${encodeURIComponent(it.id)}.html" style="--card-accent:${esc(it.accent)};">
        <div class="pc-top">
          <div class="pc-title-grp">
            <span class="pc-icon">${esc(it.icon)}</span>
            <div style="min-width:0;">
              <div class="pc-name">${esc(it.name)}</div>
              <div class="pc-code">${esc(it.symbol_code)} · ${esc(it.exchange)}</div>
            </div>
          </div>
          <span class="chg-pill ${chgCls}">${esc(chgTxt)}</span>
        </div>
        <div class="pc-price-row">
          <div>
            <div class="pc-price">${esc(fmtNum(a.price))}${it.unit === "%" ? "%" : ""}</div>
            <div class="pc-unit">${esc(it.unit === "%" ? "年化收益率" : (it.unit || "基准点数"))}${a.ret_30d != null ? ` · 30日 ${a.ret_30d >= 0 ? "+" : ""}${a.ret_30d}%` : ""}</div>
          </div>
          <div class="spark-wrap">${renderSparklineSvg(a.sparkline, it.accent, chg)}</div>
        </div>
        ${it.life_link ? `<div class="life-tag">💡 ${esc(it.life_link)}</div>` : ""}
        ${rangeHtml}
        <div class="pc-foot">
          ${newsLine}
          <div class="pc-foot-meta">
            <span>📰 ${it.events_count} 条资讯${it.events_count ? ` (🟢${it.pos_count}/🔴${it.neg_count})` : ""}</span>
            <span class="pc-cta">走势与详情 →</span>
          </div>
        </div>
      </a>`;
    }

    function setScope(sc) { state.scope = sc; renderWall(); }
    function setCat(c) { state.cat = c; renderPills(); renderWall(); }
    function setSort(s) { state.sort = s; renderWall(); }

    function renderPills() {
      const counts = { all: WALL.items.length };
      for (const it of WALL.items) counts[it.category_id] = (counts[it.category_id] || 0) + 1;
      const pills = [`<button type="button" class="cat-pill ${state.cat === "all" ? "active" : ""}" onclick="setCat('all')">全部上游原料 (${counts.all})</button>`];
      for (const c of WALL.categories) {
        const cnt = counts[c.id] || 0;
        if (!cnt) continue;
        pills.push(`<button type="button" class="cat-pill ${state.cat === c.id ? "active" : ""}" onclick="setCat('${esc(c.id)}')">${esc(c.icon)} ${esc(c.name)} (${cnt})</button>`);
      }
      document.getElementById("cat-pills").innerHTML = pills.join("");
    }

    function renderWall() {
      ["all", "products", "raw"].forEach(k => {
        const el = document.getElementById("scope-" + k);
        if (el) el.classList.toggle("active", state.scope === k);
      });
      ["category", "change", "pct_desc", "pct_asc", "news"].forEach(k => {
        const el = document.getElementById("psort-" + k);
        if (el) el.classList.toggle("active", state.sort === k);
      });
      document.getElementById("raw-controls").style.display = state.scope === "products" ? "none" : "flex";

      const q = (document.getElementById("wall-search").value || "").trim().toLowerCase();

      // 1. Everyday consumer products section
      const prodRoot = document.getElementById("products-root");
      const allProds = WALL.products || [];
      if (state.scope === "raw" || !allProds.length) {
        prodRoot.innerHTML = "";
      } else {
        const filteredProds = allProds.filter(p => {
          if (!q) return true;
          const vNames = (p.variants_preview || []).map(v => `${v.short_name} ${v.price_range}`).join(" ");
          const hay = `${p.name} ${p.short_name} ${p.category} ${p.tagline} ${p.price_range_label} ${(p.search_keywords || []).join(" ")} ${vNames}`.toLowerCase();
          return hay.includes(q);
        });
        if (filteredProds.length) {
          prodRoot.innerHTML = `
            <div class="cat-head">
              <h2><span>🛒</span><span>生活日常与常见商品</span><span class="badge warm">${filteredProds.length} 大类 · 点进拆品牌/部位</span></h2>
              <span class="muted" style="font-size:12.5px;">总览只看参考区间，点击进入分类导航与专属「一路往回找」供应链图</span>
            </div>
            <div class="prod-grid">${filteredProds.map(renderProductCard).join("")}</div>
          `;
        } else if (state.scope === "products") {
          prodRoot.innerHTML = `<div class="empty">没有匹配的生活商品，试试搜索「DeepSeek」「手机」「牛肉」「汽油」「黄金」。</div>`;
        } else {
          prodRoot.innerHTML = "";
        }
      }

      // 2. Upstream raw materials & agricultural/macro benchmarks
      const root = document.getElementById("wall-root");
      if (state.scope === "products") {
        root.innerHTML = "";
        return;
      }
      const filtered = WALL.items.filter(it => {
        if (state.cat !== "all" && it.category_id !== state.cat) return false;
        if (q) {
          const hay = `${it.name} ${it.short_name} ${it.symbol_code} ${it.category} ${it.exchange} ${(it.sw_sectors || []).join(" ")} ${it.life_link || ""} ${it.intro}`.toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });

      if (!filtered.length) {
        if (!prodRoot.innerHTML) {
          root.innerHTML = `<div class="empty">没有匹配的物品，请尝试更换搜索关键词或切换到「全部展示」。</div>`;
        } else {
          root.innerHTML = "";
        }
        return;
      }

      if (state.sort === "category") {
        const byCat = new Map();
        for (const c of WALL.categories) byCat.set(c.id, []);
        for (const it of filtered) {
          if (!byCat.has(it.category_id)) byCat.set(it.category_id, []);
          byCat.get(it.category_id).push(it);
        }
        const sections = [];
        for (const c of WALL.categories) {
          const list = byCat.get(c.id) || [];
          if (!list.length) continue;
          sections.push(`<section class="cat-section">
            <div class="cat-head">
              <h2><span>${esc(c.icon)}</span><span>${esc(c.name)}</span><span class="badge">${list.length} 项</span></h2>
              <span class="muted" style="font-size:12.5px;">${esc(c.desc || "")}</span>
            </div>
            <div class="poster-grid">${list.map(renderCard).join("")}</div>
          </section>`);
        }
        root.innerHTML = sections.join("");
        return;
      }

      const sorted = filtered.slice().sort((a, b) => {
        const aa = a.analytics || {}, bb = b.analytics || {};
        if (state.sort === "change") {
          return (bb.change_pct ?? -999) - (aa.change_pct ?? -999);
        }
        if (state.sort === "pct_desc") {
          return ((bb.range_90d && bb.range_90d.percentile) ?? -1) - ((aa.range_90d && aa.range_90d.percentile) ?? -1);
        }
        if (state.sort === "pct_asc") {
          return ((aa.range_90d && aa.range_90d.percentile) ?? 999) - ((bb.range_90d && bb.range_90d.percentile) ?? 999);
        }
        return (b.events_count - a.events_count) || ((bb.change_pct ?? -999) - (aa.change_pct ?? -999));
      });
      root.innerHTML = `<div class="poster-grid">${sorted.map(renderCard).join("")}</div>`;
    }

    function toggleEtfStrip() {
      state.etfOpen = !state.etfOpen;
      const cnt = (WALL.sw_etfs || []).length;
      document.getElementById("sw-etf-grid").style.display = state.etfOpen ? "grid" : "none";
      document.getElementById("etf-toggle-btn").textContent = state.etfOpen
        ? `收起行业 ETF (${cnt} 只) ▴`
        : `展开行业 ETF (${cnt} 只) ▾`;
    }

    function init() {
      const liveCnt = WALL.items.filter(i => i.analytics && i.analytics.price != null).length;
      const prodCnt = (WALL.products || []).length;
      document.getElementById("wall-count-badge").textContent = `${prodCnt} 类生活商品 · ${liveCnt}/${WALL.items.length} 项上游实时原料`;
      document.getElementById("hero-desc").textContent = WALL.subtitle || "";
      document.getElementById("hero-updated").textContent = `更新于 ${String(WALL.generated_at || "").slice(0, 16).replace("T", " ")} (UTC+8)`;

      if (WALL.sw_etfs && WALL.sw_etfs.length) {
        document.getElementById("sw-etf-section").style.display = "block";
        document.getElementById("etf-toggle-btn").textContent = `展开行业 ETF (${WALL.sw_etfs.length} 只) ▾`;
        document.getElementById("sw-etf-grid").innerHTML = WALL.sw_etfs.map(e => {
          const chg = e.change_pct;
          const cls = chg == null ? "muted" : (chg > 0 ? "c-up" : (chg < 0 ? "c-dn" : "muted"));
          const chgTxt = chg == null ? "—" : `${chg >= 0 ? "+" : ""}${chg}%`;
          const etfTitle = `${e.etf_name || e.sector}${e.etf_is_proxy ? "(代理)" : ""}`;
          return `<a class="etf-chip" href="./dashboard.html" title="${esc(etfTitle)} (${esc(e.symbol)}) · 对应行业：${esc(e.sector)} · 点击去情绪看板查看行业消息">
            <div class="row" style="gap:4px;"><strong style="font-size:12.5px;">${esc(etfTitle)}</strong><span class="mono muted" style="font-size:11px;">${esc(e.symbol)}</span></div>
            <div class="row" style="gap:4px;"><span class="mono" style="font-weight:800;">${esc(fmtNum(e.price))}</span><span class="mono ${cls}" style="font-size:12px;font-weight:700;">${esc(chgTxt)}</span></div>
            <div class="muted" style="font-size:11px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">行业：${esc(e.sector)}</div>
          </a>`;
        }).join("");
      }

      document.getElementById("footer-meta").textContent =
        `Event Radar · 全物品价格墙 (${WALL.version}) · 零外部 CDN · 纯客观历史价格区间与分位统计，不构成任何价格预测或投资建议 · 生成于 ${WALL.generated_at}`;
      renderPills();
      renderWall();
    }

    init();
  </script>
</body>
</html>
"""


_PRICE_DETAIL_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>__PAGE_TITLE__ · Event Radar 价格详情</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><text y='24' font-size='24'>💰</text></svg>" />
  <style>
    :root, :root[data-theme="light"] {
      --bg: #f6f4ef;
      --paper: #efeae1;
      --card: #ffffff;
      --border: rgba(28, 25, 20, 0.09);
      --border-strong: rgba(28, 25, 20, 0.17);
      --text: #1c1914;
      --text-2: #575249;
      --muted: #8a8377;
      --accent: #c95628;
      --accent-soft: rgba(201, 86, 40, 0.11);
      --accent-2: #1d5b96;
      --blue-soft: rgba(29, 91, 150, 0.11);
      --bull: #15803d;
      --bull-soft: rgba(21, 128, 61, 0.11);
      --bear: #c2392d;
      --bear-soft: rgba(194, 57, 45, 0.11);
      --warn: #b4690e;
      --warn-soft: rgba(180, 105, 14, 0.12);
      --shadow-sm: 0 2px 8px rgba(28, 25, 20, 0.045);
      --shadow-md: 0 14px 32px rgba(28, 25, 20, 0.09);
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      --sans: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Segoe UI", "Microsoft YaHei", sans-serif;
    }
    :root[data-theme="dark"] {
      --bg: #121417;
      --paper: #191d22;
      --card: #1f242b;
      --border: rgba(244, 240, 232, 0.09);
      --border-strong: rgba(244, 240, 232, 0.18);
      --text: #f1ede6;
      --text-2: #b9b2a7;
      --muted: #827c72;
      --accent: #e0764a;
      --accent-soft: rgba(224, 118, 74, 0.16);
      --accent-2: #62a5e8;
      --blue-soft: rgba(98, 165, 232, 0.15);
      --bull: #34d399;
      --bull-soft: rgba(52, 211, 153, 0.16);
      --bear: #f87171;
      --bear-soft: rgba(248, 113, 113, 0.16);
      --warn: #fbbf24;
      --warn-soft: rgba(251, 191, 36, 0.16);
      --shadow-sm: 0 2px 10px rgba(0, 0, 0, 0.28);
      --shadow-md: 0 18px 40px rgba(0, 0, 0, 0.48);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; background: var(--bg); color: var(--text);
      font-family: var(--sans); font-size: 14px; line-height: 1.55;
      -webkit-font-smoothing: antialiased; padding-bottom: 56px;
    }
    .page { max-width: 1320px; margin: 0 auto; padding: 14px 18px 0; display: flex; flex-direction: column; gap: 15px; }
    .mono { font-family: var(--mono); font-variant-numeric: tabular-nums; }
    .muted { color: var(--muted); }
    .row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .grp { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }

    .topbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 2px; }
    .brand { display: flex; align-items: center; gap: 9px; font-weight: 700; font-size: 15px; }
    .brand-mark {
      width: 28px; height: 28px; border-radius: 9px;
      background: var(--card); border: 1px solid var(--border); box-shadow: var(--shadow-sm);
      display: inline-flex; align-items: center; justify-content: center; font-size: 15px;
    }
    .nav-btn {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 6px 13px; border-radius: 999px;
      border: 1px solid var(--border); background: var(--card); color: var(--text-2);
      font-size: 12.5px; font-weight: 600; text-decoration: none; cursor: pointer;
      box-shadow: var(--shadow-sm); transition: all 0.14s ease;
    }
    .nav-btn:hover { border-color: var(--border-strong); color: var(--text); transform: translateY(-1px); }
    .nav-btn.primary { background: var(--text); color: var(--bg); border-color: var(--text); }
    .nav-btn.on { background: var(--accent-soft); color: var(--accent); border-color: var(--accent); }

    .sibling-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
    .sib-pill {
      padding: 4px 11px; border-radius: 999px; border: 1px solid var(--border);
      background: var(--card); color: var(--text-2); font-size: 12px; font-weight: 600;
      text-decoration: none; transition: all 0.13s ease;
    }
    .sib-pill:hover { border-color: var(--accent); color: var(--text); }
    .sib-pill.cur { background: var(--accent-soft); color: var(--accent); border-color: var(--accent); }

    .section-card {
      background: var(--card); border: 1px solid var(--border); border-radius: 18px;
      padding: 18px 20px; box-shadow: var(--shadow-sm);
    }
    h1 { margin: 0; font-size: clamp(22px, 2.6vw, 30px); font-weight: 800; letter-spacing: -0.02em; }
    h2 { margin: 0; font-size: 16px; font-weight: 800; }
    .sub { font-size: 12.5px; color: var(--muted); margin-top: 2px; }

    /* Hero Card */
    .hero-card {
      position: relative; overflow: hidden;
      background: var(--card); border: 1px solid var(--border); border-radius: 18px;
      padding: 18px 22px; box-shadow: var(--shadow-sm);
      display: flex; flex-direction: column; gap: 14px;
    }
    .hero-card::before {
      content: ""; position: absolute; top: 0; left: 0; right: 0; height: 4px;
      background: var(--item-accent, var(--accent));
    }
    .hero-price { font-family: var(--mono); font-size: clamp(28px, 3.6vw, 40px); font-weight: 800; line-height: 1.05; letter-spacing: -0.025em; }
    .chg-badge {
      padding: 4px 11px; border-radius: 999px; font-family: var(--mono);
      font-size: 14px; font-weight: 800; background: var(--paper); color: var(--text-2);
    }
    .chg-badge.up { background: var(--bull-soft); color: var(--bull); }
    .chg-badge.dn { background: var(--bear-soft); color: var(--bear); }

    .kpi-strip { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 8px; }
    @media (max-width: 960px) { .kpi-strip { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
    @media (max-width: 540px) { .kpi-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .kpi-box {
      background: var(--paper); border: 1px solid var(--border); border-radius: 12px;
      padding: 9px 11px; display: flex; flex-direction: column; gap: 2px;
    }
    .kpi-lbl { font-size: 11.5px; color: var(--muted); font-weight: 600; }
    .kpi-val { font-family: var(--mono); font-size: 16px; font-weight: 800; }
    .c-bull { color: var(--bull); }
    .c-bear { color: var(--bear); }
    .c-warn { color: var(--warn); }

    /* Interactive Chart Box */
    .seg {
      display: inline-flex; flex-wrap: wrap; background: var(--paper); border: 1px solid var(--border);
      border-radius: 999px; padding: 2px; gap: 2px;
    }
    .seg button {
      border: 0; background: transparent; color: var(--text-2);
      padding: 4px 11px; border-radius: 999px; font-size: 12px; font-weight: 600; cursor: pointer;
    }
    .seg button.active { background: var(--text); color: var(--bg); }
    .chart-stage { position: relative; margin-top: 10px; width: 100%; }
    #price-svg { width: 100%; height: auto; display: block; touch-action: pan-y; cursor: crosshair; }
    .chart-tip {
      position: absolute; pointer-events: none; z-index: 20; display: none;
      background: var(--card); border: 1px solid var(--border-strong); border-radius: 12px;
      padding: 9px 12px; box-shadow: var(--shadow-md); min-width: 195px; max-width: 280px;
      font-size: 12px; line-height: 1.5;
    }
    .chart-tip.show { display: block; }

    /* 4-Card Objective Validation Grid */
    .val-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 13px; }
    @media (max-width: 860px) { .val-grid { grid-template-columns: 1fr; } }
    .val-card {
      background: var(--card); border: 1px solid var(--border); border-radius: 16px;
      padding: 15px 17px; box-shadow: var(--shadow-sm);
      display: flex; flex-direction: column; gap: 10px;
    }
    .range-row {
      background: var(--paper); border: 1px solid var(--border); border-radius: 11px;
      padding: 8px 11px; display: flex; flex-direction: column; gap: 5px;
    }
    .gauge-track {
      position: relative; height: 7px; border-radius: 999px;
      background: linear-gradient(90deg, var(--blue-soft), var(--card), var(--accent-soft));
      border: 1px solid var(--border);
    }
    .gauge-dot {
      position: absolute; top: 50%; width: 12px; height: 12px; border-radius: 50%;
      background: var(--item-accent, var(--accent)); border: 2px solid var(--card);
      box-shadow: 0 1px 4px rgba(0,0,0,0.28); transform: translate(-50%, -50%);
    }
    .driver-list { margin: 0; padding-left: 18px; color: var(--text-2); font-size: 13px; display: flex; flex-direction: column; gap: 5px; }
    .guide-box {
      padding: 9px 12px; border-radius: 11px; background: var(--accent-soft);
      border: 1px solid var(--border); font-size: 12.5px; color: var(--text);
    }
    .rel-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 8px; }
    .rel-chip {
      background: var(--paper); border: 1px solid var(--border); border-radius: 11px;
      padding: 8px 10px; text-decoration: none; color: inherit;
      display: flex; flex-direction: column; gap: 2px; transition: border-color 0.13s ease;
    }
    .rel-chip:hover { border-color: var(--accent); }

    /* Related News Stream */
    .search-box {
      background: var(--paper); border: 1px solid var(--border); color: var(--text);
      border-radius: 999px; padding: 6px 13px; font-size: 12.5px; min-width: 190px; outline: none;
    }
    .search-box:focus { border-color: var(--accent); background: var(--card); }
    .ev-list { display: flex; flex-direction: column; gap: 8px; margin-top: 12px; }
    .ev-item {
      border: 1px solid var(--border); border-radius: 13px; padding: 11px 14px;
      background: var(--paper); display: flex; flex-direction: column; gap: 6px;
    }
    .ev-title { font-weight: 600; font-size: 13.5px; color: var(--text); text-decoration: none; line-height: 1.45; }
    .ev-title:hover { color: var(--accent); text-decoration: underline; }
    .ev-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 12px; color: var(--muted); }
    .pill {
      padding: 2px 8px; border-radius: 999px; background: var(--card); border: 1px solid var(--border);
      font-size: 11px; color: var(--text-2); font-weight: 600;
    }
    .pill.t1 { background: var(--blue-soft); color: var(--accent-2); border-color: transparent; }
    .pill.t2 { background: var(--bull-soft); color: var(--bull); border-color: transparent; }
    .pill.t3 { background: transparent; color: var(--muted); border-style: dashed; border-color: var(--border-strong); }
    .pill.lag { background: var(--warn-soft); color: var(--warn); border-color: transparent; }
    .badge {
      display: inline-flex; align-items: center; gap: 4px; padding: 3px 9px; border-radius: 999px;
      font-size: 11.5px; font-weight: 600; background: var(--paper); color: var(--text-2);
    }
    .badge.warm { background: var(--accent-soft); color: var(--accent); }
    .badge.warn { background: var(--warn-soft); color: var(--warn); }
    .badge.info { background: var(--blue-soft); color: var(--accent-2); }
    .badge.bull { background: var(--bull-soft); color: var(--bull); }
    .empty { padding: 26px 12px; text-align: center; color: var(--muted); font-size: 13px; }
    .footer { text-align: center; font-size: 12px; color: var(--muted); }
  </style>
</head>
<body>
  <div class="page">
    <header class="topbar">
      <div class="brand">
        <span class="brand-mark">🏷️</span>
        <span>Event Radar</span>
        <span id="crumb-cat" class="badge">价格详情</span>
      </div>
      <div class="grp">
        <a class="nav-btn" href="../index.html">🌐 全景星图</a>
        <a class="nav-btn primary" href="../prices.html">🏷️ 万物价格墙</a>
        <a class="nav-btn" href="../chains.html">🧬 产业链手册</a>
        <a class="nav-btn" href="../dashboard.html">🌡️ 每日冷暖榜</a>
        <button class="nav-btn" type="button" onclick="toggleTheme()" title="切换浅色纸面 / 深色炭黑">🌓</button>
      </div>
    </header>

    <div class="sibling-bar" id="sibling-bar"></div>

    <!-- Hero Price & Objective Return KPI Strip -->
    <section class="hero-card" id="hero-card">
      <div class="row" style="align-items:flex-start;">
        <div style="display:flex;flex-direction:column;gap:6px;max-width:740px;">
          <div class="grp" style="gap:8px;">
            <span id="h-icon" style="font-size:26px;"></span>
            <h1 id="h-name"></h1>
            <span id="h-zone" class="badge"></span>
          </div>
          <div id="h-meta" class="muted mono" style="font-size:12px;"></div>
          <div id="h-life" class="guide-box" style="display:none;margin:2px 0;"></div>
          <div id="h-intro" style="font-size:13.5px;color:var(--text-2);line-height:1.6;"></div>
        </div>
        <div style="text-align:right;display:flex;flex-direction:column;align-items:flex-end;gap:5px;">
          <div class="grp" style="gap:8px;align-items:baseline;">
            <span id="h-price" class="hero-price"></span>
            <span id="h-chg" class="chg-badge"></span>
          </div>
          <div id="h-unit" class="muted" style="font-size:12px;"></div>
        </div>
      </div>
      <div id="kpi-strip" class="kpi-strip"></div>
    </section>

    <!-- Flagship Zero-CDN Interactive Historical Price Trend Chart -->
    <section class="section-card">
      <div class="row">
        <div>
          <h2>📈 历史价格走势与事件催化叠加图</h2>
          <div id="chart-sub" class="sub">悬停或拖动查看每日 OHLC 报价、20 日均线与当日关联资讯事件节点</div>
        </div>
        <div class="grp">
          <div class="seg" title="切换历史窗口">
            <button id="rng-30" type="button" onclick="setRange(22)">近 30 日</button>
            <button id="rng-90" type="button" onclick="setRange(63)">近 90 日</button>
            <button id="rng-180" type="button" onclick="setRange(126)">近 180 日</button>
          </div>
          <button id="ma-btn" class="nav-btn on" type="button" onclick="toggleMa()">MA20 均线</button>
          <button id="ev-btn" class="nav-btn on" type="button" onclick="toggleEvMarks()">📰 事件标记</button>
        </div>
      </div>
      <div class="chart-stage" id="chart-stage">
        <svg id="price-svg" viewBox="0 0 920 320" preserveAspectRatio="xMidYMid meet"></svg>
        <div id="chart-tip" class="chart-tip"></div>
      </div>
    </section>

    <!-- 4-Card Objective Price Position & Fundamental Cross-Check -->
    <section class="val-grid">
      <div class="val-card">
        <div>
          <h2>📏 多周期参考价格区间（客观历史位置）</h2>
          <div class="sub">对比当前实时价在 30 / 90 / 180 日历史高低区间内的精确分位，不作主观涨跌预测</div>
        </div>
        <div id="multi-range-box" style="display:flex;flex-direction:column;gap:8px;"></div>
      </div>

      <div class="val-card">
        <div>
          <h2>⚖️ 价格结构 × 资讯催化客观校验</h2>
          <div class="sub">结合均线偏离、近30日极性催化分布与产业链观察框架</div>
        </div>
        <div id="obj-summary" class="guide-box"></div>
        <div id="watch-guide" style="font-size:13px;color:var(--text-2);line-height:1.6;"></div>
      </div>

      <div class="val-card">
        <div>
          <h2>🔍 核心定价驱动因子</h2>
          <div class="sub">决定该物品中长期供需平衡与价格中枢的关键跟踪维度</div>
        </div>
        <ul id="driver-list" class="driver-list"></ul>
      </div>

      <div class="val-card">
        <div>
          <h2>🔗 关联产业链专页与上下游物品</h2>
          <div class="sub">一键跳转到关联产业链百科或对比上下游/跨市场基准物品价格</div>
        </div>
        <div id="linked-chains-box" class="grp"></div>
        <div id="related-items-box" class="rel-grid"></div>
      </div>
    </section>

    <!-- Dedicated Item-Specific Related News Stream -->
    <section class="section-card">
      <div class="row" style="margin-bottom:10px;">
        <div>
          <h2 id="news-title">📰 关联资讯与催化追踪</h2>
          <div id="news-sub" class="sub">自动从不可篡改 PIT 归档中筛出与该物品高度相关的资讯，默认按源头发布时间倒序</div>
        </div>
        <div class="grp">
          <div class="seg">
            <button id="nsort-published" type="button" onclick="setNewsSort('published')">🕒 按发布时间</button>
            <button id="nsort-captured" type="button" onclick="setNewsSort('captured')">📥 按捕获时间</button>
            <button id="nsort-weight" type="button" onclick="setNewsSort('weight')">⚖️ 按影响权重</button>
          </div>
          <div class="seg">
            <button id="ntier-all" type="button" onclick="setNewsTier('all')">全部信源</button>
            <button id="ntier-direct" type="button" onclick="setNewsTier('direct')">🏛️ 一手+专线</button>
          </div>
        </div>
      </div>
      <div class="row" style="margin-bottom:4px;">
        <div class="seg">
          <button id="npol-all" type="button" onclick="setNewsPol('all')">全部极性</button>
          <button id="npol-positive" type="button" onclick="setNewsPol('positive')">🟢 偏多</button>
          <button id="npol-negative" type="button" onclick="setNewsPol('negative')">🔴 偏空</button>
        </div>
        <input id="news-search" class="search-box" type="search" placeholder="🔍 筛选本物品相关资讯..." oninput="renderNews()" />
      </div>
      <div id="news-stage" class="ev-list"></div>
    </section>

    <div id="footer-meta" class="footer"></div>
  </div>

  <script>
    const DETAIL = __PRICE_DETAIL_DATA__;
    const ITEM = DETAIL.item;
    const TIER_META = {
      tier1_official: { icon: "🏛️", label: "一手官方", cls: "t1" },
      tier2_wire: { icon: "📡", label: "财经专线", cls: "t2" },
      tier3_aggregator: { icon: "🔗", label: "第三方聚合", cls: "t3" }
    };
    const CONF_ZH = { official: "官宣", media_reported: "媒体", rumor_or_commentary: "传闻" };
    const POL_ICON = { positive: "🟢", negative: "🔴", mixed: "🟡", neutral: "⚪" };
    const state = { rangeBars: 63, showMa: true, showEvents: true, newsSort: "published", newsTier: "all", newsPol: "all" };

    try {
      const saved = localStorage.getItem("er_tracker_theme");
      if (saved === "light" || saved === "dark") document.documentElement.setAttribute("data-theme", saved);
    } catch (_e) {}

    function toggleTheme() {
      const cur = document.documentElement.getAttribute("data-theme");
      const next = cur === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("er_tracker_theme", next); } catch (_e) {}
    }

    const esc = s => String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;");
    const safeUrl = u => { const s = String(u || "").trim(); return /^https?:\/\//i.test(s) ? s : "#"; };

    function fmtNum(v) {
      if (v == null || Number.isNaN(Number(v))) return "—";
      const n = Number(v);
      if (Math.abs(n) >= 10000) return n.toLocaleString("en-US", { maximumFractionDigits: 1 });
      if (Math.abs(n) >= 100) return n.toLocaleString("en-US", { maximumFractionDigits: 2 });
      if (Math.abs(n) >= 10) return n.toFixed(2);
      return n.toFixed(4).replace(/0+$/, "").replace(/\.$/, "");
    }
    function fmtPct(v) {
      if (v == null || Number.isNaN(Number(v))) return "—";
      const n = Number(v);
      return `${n >= 0 ? "+" : ""}${n.toFixed(2)}%`;
    }
    function pctCls(v) {
      if (v == null) return "muted";
      return v > 0 ? "c-bull" : (v < 0 ? "c-bear" : "");
    }
    function fmtShortTs(iso) { return iso ? String(iso).slice(5, 16).replace("T", " ") : "-"; }
    function fmtLag(m) {
      const n = Number(m || 0);
      if (n < 30) return "";
      const h = Math.floor(n / 60), r = n % 60;
      return h > 0 ? (r > 0 ? `延迟 ${h}h${r}m` : `延迟 ${h}h`) : `延迟 ${n}m`;
    }

    function setRange(n) { state.rangeBars = n; renderChart(); }
    function toggleMa() { state.showMa = !state.showMa; renderChart(); }
    function toggleEvMarks() { state.showEvents = !state.showEvents; renderChart(); }
    function setNewsSort(s) { state.newsSort = s; renderNews(); }
    function setNewsTier(t) { state.newsTier = t; renderNews(); }
    function setNewsPol(p) { state.newsPol = p; renderNews(); }

    let chartGeom = null;

    function renderChart() {
      [22, 63, 126].forEach(n => {
        const id = n === 22 ? "rng-30" : (n === 63 ? "rng-90" : "rng-180");
        const el = document.getElementById(id);
        if (el) el.classList.toggle("active", state.rangeBars === n);
      });
      document.getElementById("ma-btn").classList.toggle("on", state.showMa);
      document.getElementById("ev-btn").classList.toggle("on", state.showEvents);

      const svg = document.getElementById("price-svg");
      const allBars = ITEM.bars || [];
      if (allBars.length < 2) {
        svg.innerHTML = `<text x="460" y="160" text-anchor="middle" fill="var(--muted)" font-size="14">暂无足够历史日线数据（请运行 build-views --refresh-quotes 获取近 180 日行情）</text>`;
        chartGeom = null;
        return;
      }

      // Compute MA20 on full history before slicing so early bars in 30D/90D have accurate MA20
      const maFull = allBars.map((_, i) => {
        const start = Math.max(0, i - 19);
        let sum = 0;
        for (let k = start; k <= i; k++) sum += Number(allBars[k].c);
        return sum / (i - start + 1);
      });

      const sliceStart = Math.max(0, allBars.length - state.rangeBars);
      const bars = allBars.slice(sliceStart);
      const maVals = maFull.slice(sliceStart);

      const W = 920, H = 320;
      const padL = 68, padR = 26, padT = 22, padB = 34;
      const plotW = W - padL - padR, plotH = H - padT - padB;

      const highs = bars.map(b => Number(b.h));
      const lows = bars.map(b => Number(b.l));
      const pHigh = Math.max(...highs), pLow = Math.min(...lows);
      const padSpan = (pHigh - pLow) * 0.08 || Math.max(pHigh * 0.02, 0.01);
      const yMax = pHigh + padSpan, yMin = Math.max(0, pLow - padSpan);
      const ySpan = (yMax - yMin) || 1;

      const xOf = idx => padL + (bars.length > 1 ? (idx / (bars.length - 1)) * plotW : plotW / 2);
      const yOf = val => padT + (1 - (val - yMin) / ySpan) * plotH;

      // Map matched events by calendar date to nearest bar
      const evByDate = {};
      for (const ev of (ITEM.events || [])) {
        const d = String(ev.date || ev.published_at || "").slice(0, 10);
        if (!d) continue;
        if (!evByDate[d]) evByDate[d] = [];
        evByDate[d].push(ev);
      }

      const gridLines = [];
      for (let g = 0; g <= 4; g++) {
        const v = yMin + (g / 4) * ySpan;
        const y = yOf(v);
        gridLines.push(`<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="var(--border)" stroke-width="1"/>`);
        gridLines.push(`<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="var(--muted)" font-size="11" font-family="var(--mono)">${esc(fmtNum(v))}</text>`);
      }

      // Period High / Low dashed reference guides
      const yHi = yOf(pHigh), yLo = yOf(pLow);
      const guides = `
        <line x1="${padL}" y1="${yHi.toFixed(1)}" x2="${W - padR}" y2="${yHi.toFixed(1)}" stroke="var(--accent)" stroke-dasharray="4 4" stroke-width="1" opacity="0.55"/>
        <text x="${W - padR - 4}" y="${(yHi - 5).toFixed(1)}" text-anchor="end" fill="var(--accent)" font-size="10.5" font-family="var(--mono)">区间高 ${esc(fmtNum(pHigh))}</text>
        <line x1="${padL}" y1="${yLo.toFixed(1)}" x2="${W - padR}" y2="${yLo.toFixed(1)}" stroke="var(--accent-2)" stroke-dasharray="4 4" stroke-width="1" opacity="0.55"/>
        <text x="${W - padR - 4}" y="${(yLo + 13).toFixed(1)}" text-anchor="end" fill="var(--accent-2)" font-size="10.5" font-family="var(--mono)">区间低 ${esc(fmtNum(pLow))}</text>
      `;

      // X-axis date ticks (up to 6 evenly spaced)
      const xTicks = [];
      const tickCount = Math.min(6, bars.length);
      for (let t = 0; t < tickCount; t++) {
        const idx = Math.round((t / Math.max(1, tickCount - 1)) * (bars.length - 1));
        const x = xOf(idx);
        xTicks.push(`<text x="${x.toFixed(1)}" y="${H - 10}" text-anchor="middle" fill="var(--muted)" font-size="11" font-family="var(--mono)">${esc(bars[idx].d.slice(5))}</text>`);
      }

      const closePts = bars.map((b, i) => `${xOf(i).toFixed(1)},${yOf(Number(b.c)).toFixed(1)}`).join(" ");
      const areaPts = `${xOf(0).toFixed(1)},${(padT + plotH).toFixed(1)} ${closePts} ${xOf(bars.length - 1).toFixed(1)},${(padT + plotH).toFixed(1)}`;
      const maPts = maVals.map((v, i) => `${xOf(i).toFixed(1)},${yOf(v).toFixed(1)}`).join(" ");
      const lastX = xOf(bars.length - 1), lastY = yOf(Number(bars[bars.length - 1].c));

      // Event catalyst markers overlaid on matching bar dates
      const markers = [];
      if (state.showEvents) {
        bars.forEach((b, i) => {
          const evs = evByDate[b.d];
          if (!evs || !evs.length) return;
          const topEv = evs[0];
          const col = topEv.polarity === "positive" ? "var(--bull)" : (topEv.polarity === "negative" ? "var(--bear)" : "var(--warn)");
          markers.push(`<circle cx="${xOf(i).toFixed(1)}" cy="${yOf(Number(b.c)).toFixed(1)}" r="5" fill="${col}" stroke="var(--card)" stroke-width="2" />`);
        });
      }

      svg.innerHTML = `
        <defs>
          <linearGradient id="areaGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="${esc(ITEM.accent)}" stop-opacity="0.22" />
            <stop offset="100%" stop-color="${esc(ITEM.accent)}" stop-opacity="0.01" />
          </linearGradient>
        </defs>
        ${gridLines.join("")}
        ${guides}
        <polygon points="${areaPts}" fill="url(#areaGrad)" />
        ${state.showMa ? `<polyline points="${maPts}" fill="none" stroke="var(--warn)" stroke-width="1.6" stroke-dasharray="5 3" opacity="0.88" />` : ""}
        <polyline points="${closePts}" fill="none" stroke="${esc(ITEM.accent)}" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" />
        ${markers.join("")}
        <circle cx="${lastX.toFixed(1)}" cy="${lastY.toFixed(1)}" r="4.5" fill="${esc(ITEM.accent)}" stroke="var(--card)" stroke-width="2" />
        ${xTicks.join("")}
        <g id="crosshair" style="display:none;">
          <line id="ch-v" x1="0" y1="${padT}" x2="0" y2="${padT + plotH}" stroke="var(--muted)" stroke-dasharray="3 3" stroke-width="1" />
          <circle id="ch-dot" cx="0" cy="0" r="5" fill="${esc(ITEM.accent)}" stroke="var(--card)" stroke-width="2" />
        </g>
      `;

      chartGeom = { bars, maVals, evByDate, padL, padR, padT, plotW, plotH, W, H, xOf, yOf };
      document.getElementById("chart-sub").textContent =
        `区间 ${bars[0].d} ~ ${bars[bars.length - 1].d}（共 ${bars.length} 个交易日）· 高 ${fmtNum(pHigh)} / 低 ${fmtNum(pLow)} · 移动光标查看每日 OHLC 与当日催化`;
    }

    function bindChartHover() {
      const svg = document.getElementById("price-svg");
      const tip = document.getElementById("chart-tip");
      const stage = document.getElementById("chart-stage");

      function onMove(evt) {
        if (!chartGeom) return;
        const rect = svg.getBoundingClientRect();
        const relX = ((evt.clientX - rect.left) / Math.max(1, rect.width)) * chartGeom.W;
        const t = Math.max(0, Math.min(1, (relX - chartGeom.padL) / Math.max(1, chartGeom.plotW)));
        const idx = Math.round(t * (chartGeom.bars.length - 1));
        const b = chartGeom.bars[idx];
        const prev = idx > 0 ? chartGeom.bars[idx - 1] : null;
        const dayChg = (prev && Number(prev.c) > 0) ? ((Number(b.c) - Number(prev.c)) / Number(prev.c) * 100) : null;
        const ma = chartGeom.maVals[idx];
        const cx = chartGeom.xOf(idx), cy = chartGeom.yOf(Number(b.c));

        const ch = document.getElementById("crosshair");
        if (ch) {
          ch.style.display = "block";
          document.getElementById("ch-v").setAttribute("x1", cx.toFixed(1));
          document.getElementById("ch-v").setAttribute("x2", cx.toFixed(1));
          document.getElementById("ch-dot").setAttribute("cx", cx.toFixed(1));
          document.getElementById("ch-dot").setAttribute("cy", cy.toFixed(1));
        }

        const evs = chartGeom.evByDate[b.d] || [];
        const evHtml = evs.length ? `<div style="margin-top:6px;padding-top:5px;border-top:1px dashed var(--border);">
          <div class="muted" style="font-size:11px;font-weight:700;">📰 当日关联资讯 (${evs.length})</div>
          ${evs.slice(0, 2).map(e => `<div style="font-size:11.5px;margin-top:2px;">${POL_ICON[e.polarity] || "⚪"} ${esc(e.summary.slice(0, 48))}${e.summary.length > 48 ? "…" : ""}</div>`).join("")}
        </div>` : "";

        tip.innerHTML = `
          <div class="row" style="margin-bottom:4px;"><strong class="mono">${esc(b.d)}</strong><span class="mono ${pctCls(dayChg)}" style="font-weight:700;">${esc(fmtPct(dayChg))}</span></div>
          <div class="mono" style="display:grid;grid-template-columns:1fr 1fr;gap:2px 10px;font-size:11.5px;">
            <span>收 <strong>${esc(fmtNum(b.c))}</strong></span>
            <span>开 ${esc(fmtNum(b.o))}</span>
            <span>高 ${esc(fmtNum(b.h))}</span>
            <span>低 ${esc(fmtNum(b.l))}</span>
          </div>
          ${state.showMa ? `<div class="mono muted" style="font-size:11px;margin-top:3px;">MA20: ${esc(fmtNum(ma))}</div>` : ""}
          ${evHtml}
        `;
        tip.classList.add("show");
        const stageRect = stage.getBoundingClientRect();
        const pxX = evt.clientX - stageRect.left;
        const leftPos = (pxX > stageRect.width * 0.62) ? Math.max(8, pxX - 230) : Math.min(stageRect.width - 220, pxX + 14);
        tip.style.left = `${leftPos}px`;
        tip.style.top = "10px";
      }

      svg.addEventListener("pointermove", onMove);
      svg.addEventListener("pointerleave", () => {
        const ch = document.getElementById("crosshair");
        if (ch) ch.style.display = "none";
        tip.classList.remove("show");
      });
    }

    function renderNews() {
      ["published", "captured", "weight"].forEach(s => {
        const el = document.getElementById("nsort-" + s);
        if (el) el.classList.toggle("active", state.newsSort === s);
      });
      ["all", "direct"].forEach(t => {
        const el = document.getElementById("ntier-" + t);
        if (el) el.classList.toggle("active", state.newsTier === t);
      });
      ["all", "positive", "negative"].forEach(p => {
        const el = document.getElementById("npol-" + p);
        if (el) el.classList.toggle("active", state.newsPol === p);
      });

      const q = (document.getElementById("news-search").value || "").trim().toLowerCase();
      let list = (ITEM.events || []).filter(ev => {
        if (state.newsTier === "direct" && ev.source_tier === "tier3_aggregator") return false;
        if (state.newsPol !== "all" && ev.polarity !== state.newsPol) return false;
        if (q && !`${ev.summary} ${ev.title} ${ev.source} ${ev.origin_publisher || ""}`.toLowerCase().includes(q)) return false;
        return true;
      }).slice();

      list.sort((a, b) => {
        if (state.newsSort === "published") return (b.published_at || b.captured_at).localeCompare(a.published_at || a.captured_at);
        if (state.newsSort === "captured") return b.captured_at.localeCompare(a.captured_at);
        return (b.impact_weight - a.impact_weight) || (b.published_at || "").localeCompare(a.published_at || "");
      });

      document.getElementById("news-title").textContent = `📰 ${ITEM.short_name} 关联资讯与催化追踪（${list.length} 条）`;
      const stage = document.getElementById("news-stage");
      if (!list.length) {
        stage.innerHTML = `<div class="empty">当前筛选条件下暂无关联资讯（可切换至「全部信源」或「全部极性」）。</div>`;
        return;
      }

      stage.innerHTML = list.slice(0, 50).map(ev => {
        const icon = POL_ICON[ev.polarity] || "⚪";
        const ti = TIER_META[ev.source_tier] || TIER_META.tier2_wire;
        const tierTxt = (ev.source_tier === "tier3_aggregator" && ev.origin_publisher)
          ? `${ti.icon} ${ti.label}·${ev.origin_publisher}` : `${ti.icon} ${ti.label}`;
        const lagStr = fmtLag(ev.publish_lag_min);
        const nums = (ev.key_numbers || []).map(n => `<span class="pill">🔢 ${esc(n)}</span>`).join("");
        const pubDisp = fmtShortTs(ev.published_at);
        const capDisp = fmtShortTs(ev.captured_at);
        return `<div class="ev-item">
          <a class="ev-title" href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${icon} ${esc(ev.summary || ev.title)}</a>
          <div class="ev-meta">
            <span class="pill ${ti.cls}">${esc(tierTxt)}</span>
            ${lagStr ? `<span class="pill lag">⏱ ${esc(lagStr)}</span>` : ""}
            <span class="pill">${esc(CONF_ZH[ev.confirmation_level] || "媒体")}</span>
            ${ev.source_count > 1 ? `<span class="pill">${ev.source_count}源报道</span>` : ""}
            ${nums}
            <span>🕒 <strong class="mono">${esc(pubDisp)}</strong> 发布 · 📥 捕获 ${esc(capDisp)} (UTC+8) · ${esc(ev.source)}</span>
          </div>
        </div>`;
      }).join("");
    }

    function init() {
      document.documentElement.style.setProperty("--item-accent", ITEM.accent || "#c95628");
      document.getElementById("crumb-cat").textContent = `${ITEM.category_icon} ${ITEM.category}`;

      // Sibling navigation bar
      const sibHtml = [`<a class="sib-pill" href="../prices.html">← 返回价格墙</a>`];
      for (const s of (DETAIL.siblings || [])) {
        sibHtml.push(`<a class="sib-pill ${s.id === ITEM.id ? "cur" : ""}" href="./${encodeURIComponent(s.id)}.html">${esc(s.icon)} ${esc(s.short_name)}</a>`);
      }
      document.getElementById("sibling-bar").innerHTML = sibHtml.join("");

      const a = ITEM.analytics || {};
      document.getElementById("h-icon").textContent = ITEM.icon;
      document.getElementById("h-name").textContent = ITEM.name;
      const zEl = document.getElementById("h-zone");
      zEl.textContent = a.range_90d ? `90日 ${a.zone_label} (${a.range_90d.percentile}%)` : a.zone_label;
      zEl.className = `badge ${a.zone_cls || ""}`;
      document.getElementById("h-meta").textContent = `${ITEM.symbol_code} · ${ITEM.exchange} · 数据更新 ${a.as_of ? String(a.as_of).slice(0, 16).replace("T", " ") : "-"} (UTC+8)`;
      const lifeEl = document.getElementById("h-life");
      if (ITEM.life_link && lifeEl) {
        lifeEl.style.display = "block";
        lifeEl.innerHTML = `<strong>💡 跟普通人生活的关系：</strong>${esc(ITEM.life_link)}`;
      }
      document.getElementById("h-intro").textContent = ITEM.intro || "";
      document.getElementById("h-price").textContent = `${fmtNum(a.price)}${ITEM.unit === "%" ? "%" : ""}`;
      const chgEl = document.getElementById("h-chg");
      chgEl.textContent = fmtPct(a.change_pct);
      chgEl.className = `chg-badge ${a.change_pct == null ? "" : (a.change_pct > 0 ? "up" : (a.change_pct < 0 ? "dn" : ""))}`;
      document.getElementById("h-unit").textContent = `计价单位：${ITEM.unit || "点数"} · 历史 K 线 ${a.bars_count || 0} 个交易日`;

      const kpis = [
        { lbl: "5 日涨跌", val: fmtPct(a.ret_5d), cls: pctCls(a.ret_5d) },
        { lbl: "30 日涨跌", val: fmtPct(a.ret_30d), cls: pctCls(a.ret_30d) },
        { lbl: "90 日涨跌", val: fmtPct(a.ret_90d), cls: pctCls(a.ret_90d) },
        { lbl: "180 日涨跌", val: fmtPct(a.ret_180d), cls: pctCls(a.ret_180d) },
        { lbl: "90 日区间分位", val: a.range_90d ? `${a.range_90d.percentile}%` : "—", cls: "" },
        { lbl: "较 MA20 偏离", val: fmtPct(a.ma20_diff_pct), cls: pctCls(a.ma20_diff_pct) }
      ];
      document.getElementById("kpi-strip").innerHTML = kpis.map(k => `
        <div class="kpi-box"><div class="kpi-lbl">${esc(k.lbl)}</div><div class="kpi-val ${k.cls}">${esc(k.val)}</div></div>
      `).join("");

      // Multi-horizon reference range meters
      const ranges = [
        ["近 30 日参考区间", a.range_30d],
        ["近 90 日参考区间", a.range_90d],
        ["近 180 日参考区间", a.range_180d]
      ];
      document.getElementById("multi-range-box").innerHTML = ranges.map(([lbl, r]) => {
        if (!r) return `<div class="range-row"><div class="row"><span style="font-size:12.5px;font-weight:700;">${esc(lbl)}</span><span class="muted">数据积累中</span></div></div>`;
        return `<div class="range-row">
          <div class="row"><span style="font-size:12.5px;font-weight:700;">${esc(lbl)} <span class="muted mono" style="font-weight:500;font-size:11px;">(${esc(r.from)} ~ ${esc(r.to)})</span></span><span class="badge warm">分位 ${r.percentile}%</span></div>
          <div class="gauge-track"><span class="gauge-dot" style="left:${Math.max(4, Math.min(96, r.percentile))}%;"></span></div>
          <div class="row mono muted" style="font-size:11.5px;"><span>低 ${esc(fmtNum(r.low))}</span><span>中枢 ${esc(fmtNum(r.mid))}</span><span>高 ${esc(fmtNum(r.high))}</span></div>
        </div>`;
      }).join("");

      document.getElementById("obj-summary").textContent = ITEM.objective_summary || "";
      document.getElementById("watch-guide").innerHTML = ITEM.watch_guide
        ? `<strong>🧭 客观观察框架：</strong>${esc(ITEM.watch_guide)}` : "";
      document.getElementById("driver-list").innerHTML = (ITEM.pricing_drivers || []).map(d => `<li>${esc(d)}</li>`).join("");

      const prodBtns = (ITEM.linked_products || []).map(p =>
        `<a class="nav-btn primary" href="./${encodeURIComponent(p.id)}.html">${esc(p.icon)} 下游生活商品：${esc(p.short_name)} →</a>`
      );
      const chainBtns = (ITEM.linked_chains || []).map(c =>
        `<a class="nav-btn on" href="../chains/${encodeURIComponent(c.id)}.html">${esc(c.icon)} ${esc(c.short_name)}专页 →</a>`
      );
      chainBtns.push(`<a class="nav-btn" href="../dashboard.html">🌡️ 每日冷暖榜</a>`);
      document.getElementById("linked-chains-box").innerHTML = [...prodBtns, ...chainBtns].join("");

      const rels = DETAIL.related || [];
      document.getElementById("related-items-box").innerHTML = rels.length ? rels.map(r => {
        const cls = r.change_pct == null ? "muted" : (r.change_pct > 0 ? "c-bull" : (r.change_pct < 0 ? "c-bear" : "muted"));
        return `<a class="rel-chip" href="./${encodeURIComponent(r.id)}.html">
          <div style="font-size:12.5px;font-weight:700;">${esc(r.icon)} ${esc(r.short_name)}</div>
          <div class="row mono" style="font-size:12px;"><strong>${esc(fmtNum(r.price))}</strong><span class="${cls}">${esc(fmtPct(r.change_pct))}</span></div>
          <div class="muted" style="font-size:11px;">${r.pct90 != null ? `90日分位 ${r.pct90}%` : esc(r.unit || "")}</div>
        </a>`;
      }).join("") : `<span class="muted" style="font-size:12.5px;">暂无其他关联物品。</span>`;

      document.getElementById("footer-meta").textContent =
        `Event Radar · ${ITEM.name} 价格与资讯详情 · 零外部 CDN · 客观历史区间统计不构成投资建议 · 生成于 ${DETAIL.generated_at}`;

      renderChart();
      bindChartHover();
      renderNews();
    }

    init();
  </script>
</body>
</html>
"""


def build_price_wall(
    store: JsonlArchiveStore,
    rules_path: Path | None = None,
    sector_map: SectorMap | None = None,
    max_days: int = 30,
) -> dict[str, Any]:
    """Generate standalone Poster Wall (`prices.html`), Everyday Product pages, and Raw Item Detail pages."""
    from event_radar.product_pages import write_product_detail_pages

    dataset = collect_price_wall_dataset(
        store=store,
        rules_path=rules_path,
        sector_map=sector_map,
        max_days=max_days,
    )
    items = dataset["items"]
    items_by_id = {it["id"]: it for it in items}
    products = dataset.get("products", [])
    products_meta = dataset.get("products_meta", [])

    # 1. Build lightweight Poster Wall payload (omit full 180D OHLC bars & full event lists to keep prices.html snappy)
    wall_items = []
    for it in items:
        wall_items.append(
            {
                "id": it["id"],
                "quote_key": it["quote_key"],
                "name": it["name"],
                "short_name": it["short_name"],
                "symbol_code": it["symbol_code"],
                "category_id": it["category_id"],
                "category": it["category"],
                "category_icon": it["category_icon"],
                "icon": it["icon"],
                "unit": it["unit"],
                "exchange": it["exchange"],
                "accent": it["accent"],
                "life_link": it.get("life_link", ""),
                "intro": it["intro"],
                "sw_sectors": it["sw_sectors"],
                "analytics": it["analytics"],
                "events_count": it["events_count"],
                "pos_count": it["pos_count"],
                "neg_count": it["neg_count"],
                "latest_event": it["latest_event"],
            }
        )

    wall_payload = {
        "generated_at": dataset["generated_at"],
        "version": dataset["version"],
        "title": dataset["title"],
        "subtitle": dataset["subtitle"],
        "products": products_meta,
        "categories": dataset["categories"],
        "items": wall_items,
        "sw_etfs": dataset["sw_etfs"],
    }
    wall_blob = json.dumps(wall_payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    wall_html = _PRICE_WALL_INDEX_TEMPLATE.replace("__PRICE_WALL_DATA__", wall_blob)
    store.guard.assert_clean(wall_html, context="price_wall_index_html")

    for target in (
        store.data_dir / "views" / "prices.html",
        store.data_dir / "docs" / "prices.html",
    ):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(wall_html, encoding="utf-8")

    # 2. Build dedicated Everyday Product three-layer breakdown pages (prices/<product_id>.html)
    product_ids = write_product_detail_pages(
        store=store,
        products=products,
        products_meta=products_meta,
        generated_at=dataset["generated_at"],
    )
    written_names: set[str] = {f"{pid}.html" for pid in product_ids}

    # 3. Build dedicated Price Detail Sub-Page for every upstream raw-material catalog item
    siblings_by_cat: dict[str, list[dict[str, str]]] = {}
    for it in items:
        siblings_by_cat.setdefault(it["category_id"], []).append(
            {"id": it["id"], "icon": it["icon"], "short_name": it["short_name"]}
        )

    for it in items:
        related_cards = []
        for rid in it.get("related_ids", []):
            rel = items_by_id.get(rid)
            if not rel:
                continue
            ra = rel.get("analytics") or {}
            related_cards.append(
                {
                    "id": rel["id"],
                    "icon": rel["icon"],
                    "short_name": rel["short_name"],
                    "unit": rel["unit"],
                    "price": ra.get("price"),
                    "change_pct": ra.get("change_pct"),
                    "pct90": (ra.get("range_90d") or {}).get("percentile"),
                }
            )
        detail_payload = {
            "generated_at": dataset["generated_at"],
            "item": it,
            "siblings": siblings_by_cat.get(it["category_id"], []),
            "related": related_cards,
        }
        detail_blob = json.dumps(detail_payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        safe_title = it["name"].replace("<", "").replace(">", "")
        detail_html = (
            _PRICE_DETAIL_TEMPLATE
            .replace("__PAGE_TITLE__", safe_title)
            .replace("__PRICE_DETAIL_DATA__", detail_blob)
        )
        store.guard.assert_clean(detail_html, context=f"price_detail_html:{it['id']}")
        fname = f"{it['id']}.html"
        written_names.add(fname)
        for sub_dir in (
            store.data_dir / "views" / "prices",
            store.data_dir / "docs" / "prices",
        ):
            sub_dir.mkdir(parents=True, exist_ok=True)
            (sub_dir / fname).write_text(detail_html, encoding="utf-8")

    # Prune retired item HTML files so views/prices/ and docs/prices/ stay clean
    for sub_dir in (
        store.data_dir / "views" / "prices",
        store.data_dir / "docs" / "prices",
    ):
        if sub_dir.is_dir():
            for old_f in sub_dir.glob("*.html"):
                if old_f.name not in written_names:
                    old_f.unlink(missing_ok=True)

    return {
        "items_count": len(items),
        "products_count": len(products),
        "live_quotes_count": sum(1 for i in items if i["analytics"]["price"] is not None),
        "history_series_count": sum(1 for i in items if i["analytics"]["bars_count"] >= 2),
        "views_prices": str(store.data_dir / "views" / "prices.html"),
        "pages_prices": str(store.data_dir / "docs" / "prices.html"),
        "detail_pages": len(written_names),
    }
