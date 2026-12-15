"""Market shock radar, 31-sector ETF alignment, and zero-LLM PIT empirical verification lab."""

from __future__ import annotations

from collections import defaultdict
from datetime import time as dtime
from typing import Any

from event_radar.config import SectorMap, normalize_ashare_code
from event_radar.models import L0Event, L1Fact, now_utc8_iso, parse_iso_utc8
from event_radar.provenance import (
    is_non_financial_local_incident,
    is_non_market_entertainment_noise,
)
from event_radar.quotes import (
    load_macro_quotes_snapshot,
    load_price_history_snapshot,
)
from event_radar.sentiment import (
    MACRO_FALLBACK_SECTOR,
    MarketSentimentSnapshot,
    SectorEventContribution,
    SectorSentimentRow,
    _jaccard,
    _text_shingles,
)
from event_radar.sessions import OPEN_AUCTION_CUTOFF
from event_radar.storage import JsonlArchiveStore
from event_radar.supply_chain import analyze_supply_chain_context

_PULSE_TICKER_SPECS: tuple[tuple[str, str, str], ...] = (
    ("CSI300", "沪深300", "cn_hk"),
    ("SHCOMP", "上证指数", "cn_hk"),
    ("HSTECH", "恒生科技ETF", "cn_hk"),
    ("HSI", "恒生指数", "cn_hk"),
    ("NDX", "纳斯达克", "us_tech"),
    ("SPX", "标普500", "us_tech"),
    ("SOX", "费城半导体", "us_tech"),
    ("NVDA", "英伟达 NVDA", "us_tech"),
    ("TSM", "台积电 TSM", "us_tech"),
    ("VIX", "恐慌指数 VIX", "macro_fx"),
    ("US10Y", "10Y 美债", "macro_fx"),
    ("USDCNH", "离岸人民币", "macro_fx"),
    ("BRENT", "布伦特原油", "macro_fx"),
    ("XAU", "COMEX 黄金", "macro_fx"),
)

_SECTOR_CHAIN_STOCK_HINTS: dict[str, tuple[str, ...]] = {
    "电子": ("601138.SH", "688981.SH", "002463.SZ", "002371.SZ", "002475.SZ"),
    "通信": ("300308.SZ", "300502.SZ", "300394.SZ"),
    "计算机": ("000977.SZ", "300454.SZ", "688561.SH", "002439.SZ"),
    "机械设备": ("002837.SZ",),
    "电力设备": ("300750.SZ", "002851.SZ", "300870.SZ"),
    "汽车": ("601689.SH",),
    "石油石化": ("600938.SH",),
    "有色金属": ("601899.SH",),
    "交通运输": ("601919.SH",),
}

_SHOCK_DIRECTION_HINTS: dict[str, str] = {
    "cyberattack": "负面运营冲击 (利多网安对冲)",
    "supply_disruption": "停产/断供风险 (利空链上承接/利多涨价)",
    "export_compliance": "出口管制冲击 (利多国产替代)",
    "price_hike_tight": "涨价/紧缺催化 (利多上游/承压中下游)",
    "regulatory_risk": "监管合规风险 (偏空个股/情绪)",
    "capex_order": "扩产/大单催化 (利多核心供链)",
}


def _safe_pct_from_bars(bars: list[dict[str, Any]], lookback: int) -> float | None:
    if len(bars) < 2:
        return None
    end_bar = bars[-1]
    idx_start = max(0, len(bars) - 1 - lookback)
    if idx_start == len(bars) - 1:
        return None
    start_c = float(bars[idx_start].get("c") or 0.0)
    end_c = float(end_bar.get("c") or 0.0)
    if start_c <= 0 or end_c <= 0:
        return None
    return round((end_c - start_c) / start_c * 100.0, 2)


def _quote_1d_and_5d(
    key: str,
    quotes: dict[str, dict[str, Any]],
    price_history: dict[str, list[dict[str, Any]]],
) -> tuple[float | None, float | None, float | None, str]:
    q = quotes.get(key) or {}
    bars = price_history.get(key) or []
    price = float(q["price"]) if q.get("price") is not None else (float(bars[-1]["c"]) if bars else None)
    chg_1d = float(q["change_pct"]) if q.get("change_pct") is not None else _safe_pct_from_bars(bars, 1)
    chg_5d = _safe_pct_from_bars(bars, 5)
    as_of = str(q.get("as_of") or (bars[-1].get("d") if bars else "") or "")
    return price, chg_1d, chg_5d, as_of


def _classify_alignment(sent_index: float, net_score: float, ret_1d: float | None) -> tuple[str, str]:
    if ret_1d is None:
        return "no_quote", "⚪ 暂无行情"
    bull_sig = sent_index >= 12.0 or net_score >= 18.0
    bear_sig = sent_index <= -12.0 or net_score <= -18.0
    if bull_sig and ret_1d >= 0.45:
        return "bull_resonance", "🔥 利好共振"
    if bear_sig and ret_1d <= -0.45:
        return "bear_confirm", "⚡ 利空兑现"
    if bull_sig and ret_1d <= -0.80:
        return "div_bull_drop", "⚠️ 情绪背离·承压"
    if bear_sig and ret_1d >= 0.80:
        return "div_bear_rally", "🛡️ 利空抗跌"
    if abs(sent_index) < 12.0 and abs(net_score) < 18.0:
        if ret_1d >= 1.50:
            return "quiet_surge", "📈 无消息异动"
        if ret_1d <= -1.50:
            return "quiet_drop", "📉 无消息下挫"
    return "neutral_chop", "⚖️ 震荡定价"


def _build_sector_alignment(
    snapshot: MarketSentimentSnapshot,
    quotes: dict[str, dict[str, Any]],
    price_history: dict[str, list[dict[str, Any]]],
    sector_map: SectorMap,
) -> list[dict[str, Any]]:
    row_by_sector: dict[str, SectorSentimentRow] = {r.sector: r for r in snapshot.sectors}
    out: list[dict[str, Any]] = []

    for sec_def in sector_map.sectors:
        sec_name = sec_def.name
        row = row_by_sector.get(sec_name)
        etf_sym = sec_def.etf_symbol
        q_key = f"ETF_{etf_sym}" if etf_sym else ""
        price, ret_1d, ret_5d, as_of = _quote_1d_and_5d(q_key, quotes, price_history) if q_key else (None, None, None, "")

        s_index = round(row.sentiment_index, 1) if row else 0.0
        net_score = round(row.net_score, 1) if row else 0.0
        bull_score = round(row.bull_score, 1) if row else 0.0
        bear_score = round(row.bear_score, 1) if row else 0.0
        regime = row.regime if row else "中性观望"
        total_cnt = row.total_count if row else 0
        pos_cnt = row.pos_count if row else 0
        neg_cnt = row.neg_count if row else 0

        align_status, align_label = _classify_alignment(s_index, net_score, ret_1d)
        lead_ev = next((c for c in (row.events if row else []) if not c.superseded), None)

        chain_quotes: list[dict[str, Any]] = []
        for code in _SECTOR_CHAIN_STOCK_HINTS.get(sec_name, ()):
            sq = quotes.get(f"STK_{code}")
            if sq:
                chain_quotes.append(
                    {
                        "code": code,
                        "label": str(sq.get("label") or code),
                        "price": sq.get("price"),
                        "change_pct": sq.get("change_pct"),
                    }
                )

        item: dict[str, Any] = {
            "sector": sec_name,
            "etf_symbol": etf_sym,
            "etf_name": sec_def.etf_name or f"{sec_name}ETF",
            "etf_is_proxy": sec_def.etf_is_proxy,
            "etf_price": price,
            "etf_change_1d_pct": ret_1d,
            "etf_change_5d_pct": ret_5d,
            "etf_as_of": as_of,
            "sentiment_index": s_index,
            "bull_score": bull_score,
            "bear_score": bear_score,
            "net_score": net_score,
            "regime": regime,
            "pos_count": pos_cnt,
            "neg_count": neg_cnt,
            "total_count": total_cnt,
            "alignment_status": align_status,
            "alignment_label": align_label,
            "top_headline": lead_ev.summary if lead_ev else "",
            "top_url": lead_ev.url if lead_ev else "",
            "top_polarity": lead_ev.fact_polarity if lead_ev else "",
            "top_shock_label": lead_ev.shock_label if lead_ev else "",
            "chain_stocks": chain_quotes[:3],
        }
        if sec_name == "电子":
            _, semi_1d, semi_5d, _ = _quote_1d_and_5d("ETF_512480.SH", quotes, price_history)
            if semi_1d is not None:
                item["ref_etf"] = {
                    "symbol": "512480.SH",
                    "name": "半导体ETF",
                    "change_1d_pct": semi_1d,
                    "change_5d_pct": semi_5d,
                }
        out.append(item)

    out.sort(
        key=lambda r: (
            -(abs(r["etf_change_1d_pct"]) * 12.0 if r["etf_change_1d_pct"] is not None else 0.0)
            - abs(r["sentiment_index"]) * 0.45
            - (18.0 if r["alignment_status"].startswith("div_") else 0.0),
            r["sector"],
        )
    )
    return out


def _enrich_stock_quotes(
    stock_labels: list[str],
    quotes: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw in stock_labels:
        parts = raw.strip().split(maxsplit=1)
        if not parts:
            continue
        code = normalize_ashare_code(parts[0])
        name = parts[1] if len(parts) > 1 else ""
        sq = quotes.get(f"STK_{code}")
        out.append(
            {
                "code": code,
                "name": name or (str(sq.get("label", "")).split(" (", 1)[0] if sq else code),
                "price": sq.get("price") if sq else None,
                "change_pct": sq.get("change_pct") if sq else None,
            }
        )
    return out


def _build_top_shocks(
    snapshot: MarketSentimentSnapshot,
    quotes: dict[str, dict[str, Any]],
    sector_alignment: list[dict[str, Any]],
    max_shocks: int = 18,
) -> list[dict[str, Any]]:
    align_map = {r["sector"]: r for r in sector_alignment}
    best_by_id: dict[str, tuple[float, str, SectorEventContribution]] = {}

    for row in snapshot.sectors:
        for c in row.events:
            if c.superseded:
                continue
            has_sc = bool(c.supply_chain_entity)
            has_shock = bool(c.shock_category)
            if not (has_sc or has_shock or (c.is_unexpected and (c.bull_delta + c.bear_delta) >= 16.0)):
                continue
            # Prefer specific industry row over MACRO_FALLBACK_SECTOR if duplicated across buckets
            base_score = c.bull_delta + c.bear_delta
            score = base_score * (1.35 if has_sc else 1.0) * (1.25 if has_shock else 1.0)
            if row.sector != MACRO_FALLBACK_SECTOR:
                score *= 1.05
            prev = best_by_id.get(c.event_id)
            if prev is None or score > prev[0]:
                best_by_id[c.event_id] = (score, row.sector, c)

    # Story-level deduplication + per-entity diversity cap so one company does not crowd out the shock radar
    selected_shingles: list[tuple[str, str, set[str]]] = []
    entity_counts: dict[str, int] = {}
    items: list[dict[str, Any]] = []
    for score, sec, c in sorted(best_by_id.values(), key=lambda x: -x[0]):
        if c.supply_chain_entity and entity_counts.get(c.supply_chain_entity, 0) >= 2:
            continue
        sh = _text_shingles(c.summary or c.title)
        is_dup = False
        for p_ent, p_cat, p_sh in selected_shingles:
            sim = _jaccard(sh, p_sh)
            if sim >= 0.30 or (
                sim >= 0.16
                and c.supply_chain_entity
                and c.supply_chain_entity == p_ent
                and c.shock_category == p_cat
            ):
                is_dup = True
                break
        if is_dup:
            continue
        selected_shingles.append((c.supply_chain_entity, c.shock_category, sh))
        if c.supply_chain_entity:
            entity_counts[c.supply_chain_entity] = entity_counts.get(c.supply_chain_entity, 0) + 1
        sec_info = align_map.get(sec)
        stock_quotes = _enrich_stock_quotes(c.a_share_stocks, quotes)
        reverse_etfs: list[dict[str, Any]] = []
        for rsec in c.reverse_sectors:
            ri = align_map.get(rsec)
            if ri:
                reverse_etfs.append(
                    {
                        "sector": rsec,
                        "etf_symbol": ri["etf_symbol"],
                        "etf_name": ri["etf_name"],
                        "etf_change_1d_pct": ri["etf_change_1d_pct"],
                    }
                )
        items.append(
            {
                "event_id": c.event_id,
                "title": c.title,
                "summary": c.summary,
                "url": c.url,
                "source": c.source,
                "origin_publisher": c.origin_publisher or c.source_tier_label,
                "captured_at": c.captured_at,
                "published_at": c.published_at,
                "sector": sec,
                "sector_etf": sec_info["etf_symbol"] if sec_info else "",
                "sector_etf_name": sec_info["etf_name"] if sec_info else "",
                "sector_etf_1d_pct": sec_info["etf_change_1d_pct"] if sec_info else None,
                "event_type": c.event_type,
                "fact_polarity": c.fact_polarity,
                "confirmation_level": c.confirmation_level,
                "is_unexpected": c.is_unexpected,
                "a_share_link_level": c.a_share_link_level,
                "shock_score": round(score, 1),
                "shock_category": c.shock_category,
                "shock_label": c.shock_label,
                "shock_hint": _SHOCK_DIRECTION_HINTS.get(c.shock_category, "突发事件脉冲"),
                "supply_chain_entity": c.supply_chain_entity,
                "supply_chain_role": c.supply_chain_role,
                "materiality_label": c.materiality_label,
                "a_share_stocks": stock_quotes,
                "reverse_sectors": reverse_etfs,
                "key_numbers": list(c.key_numbers[:4]),
            }
        )
        if len(items) >= max_shocks:
            break
    return items


def _find_pit_t1_index(
    bars: list[dict[str, Any]],
    captured_at: str,
    cutoff: dtime = OPEN_AUCTION_CUTOFF,
) -> int | None:
    """Strict Point-in-Time T+1 bar resolution using ONLY L0.captured_at."""
    if len(bars) < 2:
        return None
    cap_dt = parse_iso_utc8(captured_at)
    cap_date = cap_dt.strftime("%Y-%m-%d")
    cap_time = cap_dt.time()

    if cap_time < cutoff:
        # Captured before 09:25 open auction -> tradable on cap_date open (or next available bar)
        for i, bar in enumerate(bars):
            if str(bar["d"]) >= cap_date:
                return i if i >= 1 else None
    else:
        # Captured >= 09:25 -> only strictly next trading session is clean PIT T+1
        for i, bar in enumerate(bars):
            if str(bar["d"]) > cap_date:
                return i if i >= 1 else None
    return None


def _summarize_pit_group(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {
            "sample_count": 0,
            "pos_count": 0,
            "neg_count": 0,
            "mean_gap_pct": None,
            "mean_intraday_pct": None,
            "mean_t1_close_pct": None,
            "mean_pos_t1_pct": None,
            "mean_neg_t1_pct": None,
            "hit_rate_pct": None,
            "high_open_fade_rate_pct": None,
            "mean_t3_pct": None,
        }

    def _avg(vals: list[float]) -> float | None:
        return round(sum(vals) / len(vals), 2) if vals else None

    pos_rows = [r for r in rows if r["polarity"] == "positive"]
    neg_rows = [r for r in rows if r["polarity"] == "negative"]
    hits = sum(1 for r in rows if r["hit"])
    # For positive catalysts, quantify high-open fade trap rate; across all directional events check gap->close reversal
    pos_gap_up = [r for r in pos_rows if r["gap_pct"] > 0.10]
    fade_cnt = sum(1 for r in pos_gap_up if r["intraday_pct"] < -0.10)
    t3_vals = [float(r["t3_pct"]) for r in rows if r["t3_pct"] is not None]

    return {
        "sample_count": n,
        "pos_count": len(pos_rows),
        "neg_count": len(neg_rows),
        "mean_gap_pct": _avg([float(r["gap_pct"]) for r in rows]),
        "mean_intraday_pct": _avg([float(r["intraday_pct"]) for r in rows]),
        "mean_t1_close_pct": _avg([float(r["t1_close_pct"]) for r in rows]),
        "mean_pos_t1_pct": _avg([float(r["t1_close_pct"]) for r in pos_rows]),
        "mean_neg_t1_pct": _avg([float(r["t1_close_pct"]) for r in neg_rows]),
        "hit_rate_pct": round(hits / n * 100.0, 1),
        "high_open_fade_rate_pct": round(fade_cnt / len(pos_gap_up) * 100.0, 1) if pos_gap_up else None,
        "mean_t3_pct": _avg(t3_vals),
    }


def _build_pit_impact_stats(
    l0_events: list[L0Event],
    l1_facts: dict[str, L1Fact],
    price_history: dict[str, list[dict[str, Any]]],
    sector_map: SectorMap,
    max_cases: int = 24,
) -> dict[str, Any]:
    """Build strict Point-in-Time (captured_at only) empirical verification across all archived days."""
    sorted_bars: dict[str, list[dict[str, Any]]] = {
        k: sorted(v, key=lambda b: str(b.get("d") or ""))
        for k, v in price_history.items()
        if isinstance(v, list) and len(v) >= 2
    }

    aligned_samples: list[dict[str, Any]] = []
    seen_bucket_shingles: dict[tuple[str, str], list[set[str]]] = defaultdict(list)
    unaligned_count = 0

    for ev in sorted(l0_events, key=lambda e: e.captured_at):
        fact = l1_facts.get(ev.event_id)
        if fact is None or fact.is_noise:
            continue
        pol = (fact.fact_polarity or "neutral").strip().lower()
        if pol not in ("positive", "negative"):
            continue

        headline = fact.fact_summary.strip() or ev.title
        text_hint = f"{ev.title} {headline} {ev.snippet}"
        if is_non_market_entertainment_noise(text_hint):
            continue
        if is_non_financial_local_incident(text_hint) and fact.impact_scope != "macro":
            continue

        sc_ctx = analyze_supply_chain_context(
            text_hint,
            is_unexpected=fact.is_unexpected,
            event_type=fact.event_type,
        )

        # Resolve target sector/benchmark deterministically
        target_sector = MACRO_FALLBACK_SECTOR
        benchmark_key = "CSI300"
        benchmark_label = "沪深300"

        resolved_sectors: list[str] = []
        for tgt in fact.linked_targets:
            mapped = sector_map.lookup_stock_sector(tgt)
            if mapped and mapped not in resolved_sectors:
                resolved_sectors.append(mapped)
        if not resolved_sectors:
            for sec in fact.sectors:
                for norm in sector_map.normalize_sector_name(sec, text_hint=text_hint):
                    if norm not in resolved_sectors:
                        resolved_sectors.append(norm)
        if not resolved_sectors and sc_ctx.inferred_sectors:
            resolved_sectors.extend(sc_ctx.inferred_sectors)

        industry_sec = next((s for s in resolved_sectors if s != MACRO_FALLBACK_SECTOR), None)
        if industry_sec and (sec_def := sector_map.by_name.get(industry_sec)) and sec_def.etf_symbol:
            etf_key = f"ETF_{sec_def.etf_symbol}"
            if etf_key in sorted_bars:
                target_sector = industry_sec
                benchmark_key = etf_key
                benchmark_label = f"{sec_def.etf_name or industry_sec} ({sec_def.etf_symbol})"

        bars = sorted_bars.get(benchmark_key)
        if not bars:
            unaligned_count += 1
            continue

        idx_t1 = _find_pit_t1_index(bars, ev.captured_at)
        if idx_t1 is None or idx_t1 < 1:
            unaligned_count += 1
            continue

        bar_t0 = bars[idx_t1 - 1]
        bar_t1 = bars[idx_t1]
        t0_c = float(bar_t0.get("c") or 0.0)
        t1_o = float(bar_t1.get("o") or 0.0)
        t1_c = float(bar_t1.get("c") or 0.0)
        if t0_c <= 0 or t1_o <= 0 or t1_c <= 0:
            unaligned_count += 1
            continue

        t1_date = str(bar_t1["d"])
        # Collapse multi-wire reposts targeting the exact same T+1 bar via shingle similarity
        hl_sh = _text_shingles(headline)
        bucket_list = seen_bucket_shingles[(t1_date, benchmark_key)]
        if any(_jaccard(hl_sh, prev_sh) >= 0.34 for prev_sh in bucket_list):
            continue
        bucket_list.append(hl_sh)

        gap_pct = round((t1_o - t0_c) / t0_c * 100.0, 2)
        intraday_pct = round((t1_c - t1_o) / t1_o * 100.0, 2)
        t1_close_pct = round((t1_c - t0_c) / t0_c * 100.0, 2)

        t3_pct: float | None = None
        if idx_t1 + 2 < len(bars):
            t3_c = float(bars[idx_t1 + 2].get("c") or 0.0)
            if t3_c > 0:
                t3_pct = round((t3_c - t0_c) / t0_c * 100.0, 2)

        # Prefer an A-share supply-chain benchmark belonging to target_sector
        stock_bench: dict[str, Any] | None = None
        if sc_ctx.inferred_stocks:
            ordered_stocks = sorted(
                sc_ctx.inferred_stocks,
                key=lambda s: 0 if sector_map.lookup_stock_sector(normalize_ashare_code(s.split()[0])) == target_sector else 1,
            )
            for stk_label in ordered_stocks:
                code = normalize_ashare_code(stk_label.split()[0])
                stk_bars = sorted_bars.get(f"STK_{code}")
                if not stk_bars:
                    continue
                s_idx = _find_pit_t1_index(stk_bars, ev.captured_at)
                if s_idx is not None and s_idx >= 1:
                    s_t0 = float(stk_bars[s_idx - 1].get("c") or 0.0)
                    s_t1 = float(stk_bars[s_idx].get("c") or 0.0)
                    if s_t0 > 0 and s_t1 > 0:
                        stock_bench = {
                            "code": code,
                            "label": stk_label,
                            "t1_close_pct": round((s_t1 - s_t0) / s_t0 * 100.0, 2),
                        }
                        break

        hit = (t1_close_pct > 0.0) if pol == "positive" else (t1_close_pct < 0.0)
        aligned_samples.append(
            {
                "event_id": ev.event_id,
                "captured_at": ev.captured_at,
                "t1_date": t1_date,
                "summary": headline,
                "title": ev.title,
                "url": ev.url,
                "sector": target_sector,
                "benchmark_key": benchmark_key,
                "benchmark_label": benchmark_label,
                "event_type": fact.event_type,
                "polarity": pol,
                "confirmation_level": fact.confirmation_level,
                "is_unexpected": fact.is_unexpected,
                "a_share_link_level": (
                    "core_supply_chain"
                    if (fact.a_share_link_level == "theme_only" and sc_ctx.inferred_stocks)
                    else fact.a_share_link_level
                ),
                "shock_category": sc_ctx.shock_category,
                "shock_label": sc_ctx.shock_label,
                "supply_chain_entity": sc_ctx.primary_entity.name if sc_ctx.primary_entity else "",
                "supply_chain_role": sc_ctx.primary_entity.role_zh if sc_ctx.primary_entity else "",
                "gap_pct": gap_pct,
                "intraday_pct": intraday_pct,
                "t1_close_pct": t1_close_pct,
                "t3_pct": t3_pct,
                "hit": hit,
                "stock_bench": stock_bench,
            }
        )

    def _grouped(field: str, min_samples: int = 1) -> list[dict[str, Any]]:
        buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in aligned_samples:
            key = str(item.get(field) or "").strip()
            if key:
                buckets[key].append(item)
        res = []
        for k, items in buckets.items():
            if len(items) < min_samples:
                continue
            stats = _summarize_pit_group(items)
            stats["key"] = k
            if field == "shock_category":
                stats["label"] = next((x["shock_label"] for x in items if x.get("shock_label")), k)
            res.append(stats)
        res.sort(key=lambda d: (-d["sample_count"], -(d["hit_rate_pct"] or 0.0)))
        return res

    # Highlight diverse, strongest empirical cases (collapse paraphrases of same entity+shock+T1 bar)
    ranked_cases = sorted(
        aligned_samples,
        key=lambda x: (
            -(1 if x["shock_category"] or x["supply_chain_entity"] else 0),
            -(1 if x["is_unexpected"] else 0),
            -(1 if x["hit"] else 0),
            -abs(float(x["t1_close_pct"])),
            x["captured_at"],
        ),
    )
    verified_cases: list[dict[str, Any]] = []
    seen_story_keys: set[tuple[str, str, str]] = set()
    seen_case_shingles: list[tuple[str, set[str]]] = []
    overflow_cases: list[dict[str, Any]] = []
    for cand in ranked_cases:
        sh_set = _text_shingles(cand["summary"])
        ent_shock = (
            (cand["t1_date"], cand["supply_chain_entity"], cand["shock_category"])
            if (cand["supply_chain_entity"] and cand["shock_category"])
            else None
        )
        near_dup = any(
            t1d == cand["t1_date"] and _jaccard(sh_set, prev_sh) >= 0.20
            for t1d, prev_sh in seen_case_shingles
        )
        if near_dup or (ent_shock is not None and ent_shock in seen_story_keys):
            overflow_cases.append(cand)
            continue
        if ent_shock is not None:
            seen_story_keys.add(ent_shock)
        seen_case_shingles.append((cand["t1_date"], sh_set))
        verified_cases.append(cand)
        if len(verified_cases) >= max_cases:
            break
    if len(verified_cases) < max_cases:
        for extra_c in overflow_cases:
            if len(verified_cases) >= max_cases:
                break
            verified_cases.append(extra_c)

    return {
        "pit_timestamp_field": "L0.captured_at",
        "aligned_count": len(aligned_samples),
        "pending_or_unaligned_count": unaligned_count,
        "overall": _summarize_pit_group(aligned_samples),
        "by_shock_category": _grouped("shock_category", min_samples=1),
        "by_event_type": _grouped("event_type", min_samples=1),
        "by_confirmation": _grouped("confirmation_level", min_samples=1),
        "by_sector": _grouped("sector", min_samples=2),
        "verified_cases": verified_cases,
    }


def _build_market_pulse(
    snapshot: MarketSentimentSnapshot,
    quotes: dict[str, dict[str, Any]],
    price_history: dict[str, list[dict[str, Any]]],
    sector_alignment: list[dict[str, Any]],
    top_shocks: list[dict[str, Any]],
) -> dict[str, Any]:
    tickers: list[dict[str, Any]] = []
    for key, default_label, group in _PULSE_TICKER_SPECS:
        q = quotes.get(key) or {}
        price, c1d, c5d, as_of = _quote_1d_and_5d(key, quotes, price_history)
        if price is None and c1d is None:
            continue
        tickers.append(
            {
                "key": key,
                "label": str(q.get("label") or default_label),
                "group": group,
                "price": price,
                "change_1d_pct": c1d,
                "change_5d_pct": c5d,
                "unit": str(q.get("unit") or ""),
                "as_of": as_of,
            }
        )

    with_1d = [r for r in sector_alignment if r["etf_change_1d_pct"] is not None]
    laggards = sorted(with_1d, key=lambda r: r["etf_change_1d_pct"])[:3]
    leaders = sorted(with_1d, key=lambda r: -r["etf_change_1d_pct"])[:3]
    divergences = [r for r in with_1d if r["alignment_status"].startswith("div_")]

    parts: list[str] = []
    sox = next((t for t in tickers if t["key"] == "SOX"), None)
    vix = next((t for t in tickers if t["key"] == "VIX"), None)
    csi = next((t for t in tickers if t["key"] == "CSI300"), None)
    if csi and csi["change_1d_pct"] is not None:
        parts.append(f"沪深300 {csi['change_1d_pct']:+.2f}%")
    if sox and sox["change_1d_pct"] is not None:
        parts.append(f"费城半导体 {sox['change_1d_pct']:+.2f}%")
    if vix and vix["price"] is not None and vix["change_1d_pct"] is not None:
        parts.append(f"VIX {vix['price']:.2f} ({vix['change_1d_pct']:+.1f}%)")

    lead_txt = "；".join(parts)
    if laggards and laggards[0]["etf_change_1d_pct"] <= -1.2:
        lag_desc = "、".join(
            f"{r['sector']}({r['etf_change_1d_pct']:+.2f}%)"
            for r in laggards
            if r["etf_change_1d_pct"] <= -0.8
        )
        if lag_desc:
            lead_txt += f" ｜ 领跌方向：{lag_desc}"
    if leaders and leaders[0]["etf_change_1d_pct"] >= 0.4:
        up_desc = "、".join(
            f"{r['sector']}({r['etf_change_1d_pct']:+.2f}%)"
            for r in leaders[:2]
            if r["etf_change_1d_pct"] > 0
        )
        if up_desc:
            lead_txt += f" ｜ 抗跌/领涨：{up_desc}"
    if divergences:
        lead_txt += f" ｜ 注意 {len(divergences)} 个情绪-资金背离板块"
    if top_shocks:
        sc_hits = [s for s in top_shocks if s.get("supply_chain_entity") or s.get("shock_category")]
        if sc_hits:
            lead_txt += f" ｜ 捕获 {len(sc_hits)} 条核心产业链突发冲击"

    return {
        "tickers": tickers,
        "divergences_count": len(divergences),
        "shock_count": len(top_shocks),
        "attribution_summary_zh": lead_txt or "等待实时行情与事件数据同步…",
    }


def build_market_impact_report(
    store: JsonlArchiveStore,
    snapshot: MarketSentimentSnapshot,
    quotes: dict[str, dict[str, Any]] | None = None,
    price_history: dict[str, list[dict[str, Any]]] | None = None,
    sector_map: SectorMap | None = None,
    *,
    l0_events: list[L0Event] | None = None,
    l1_facts: dict[str, L1Fact] | None = None,
    max_shocks: int = 18,
    max_cases: int = 24,
) -> dict[str, Any]:
    """Assemble full investment impact bundle: Market Pulse, 31-Sector ETF Alignment, Shock Radar & PIT Lab."""
    smap = sector_map or SectorMap.load()
    q_map = quotes if quotes is not None else load_macro_quotes_snapshot(store)
    hist_map = price_history if price_history is not None else load_price_history_snapshot(store)
    events = l0_events if l0_events is not None else list(store.iter_l0())
    facts = l1_facts if l1_facts is not None else {f.event_id: f for f in store.iter_l1()}

    sector_alignment = _build_sector_alignment(snapshot, q_map, hist_map, smap)
    top_shocks = _build_top_shocks(snapshot, q_map, sector_alignment, max_shocks=max_shocks)
    pit_stats = _build_pit_impact_stats(events, facts, hist_map, smap, max_cases=max_cases)
    market_pulse = _build_market_pulse(snapshot, q_map, hist_map, sector_alignment, top_shocks)

    return {
        "generated_at": now_utc8_iso(),
        "date": snapshot.date,
        "window": snapshot.window,
        "market_sentiment_index": round(snapshot.market_sentiment_index, 1),
        "market_regime": snapshot.market_regime,
        "market_pulse": market_pulse,
        "sector_alignment": sector_alignment,
        "top_shocks": top_shocks,
        "pit_impact_stats": pit_stats,
    }
