"""Read-only Markdown daily digest and Telegram rich HTML briefing renderer."""

from __future__ import annotations

import html
import os
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

from event_radar.briefing import (
    build_plain_briefing,
    build_topic_word_cloud,
    load_cached_daily_brief,
    polish_briefing_with_llm,
)
from event_radar.config import SectorMap
from event_radar.dual_market import build_dual_market_summary
from event_radar.models import L0Event, L1Fact, now_utc8, parse_iso_utc8
from event_radar.provenance import is_official_policy_source
from event_radar.quotes import load_macro_quotes_snapshot, load_price_history_snapshot
from event_radar.sentiment import (
    MarketSentimentSnapshot,
    compute_market_sentiment,
    dedupe_story_pairs,
    load_sentiment_rules,
    render_sentiment_markdown_table,
    render_telegram_sentiment_bar_html,
)
from event_radar.sessions import (
    SessionWindowSpec,
    build_session_window_spec,
    filter_pairs_for_window,
    is_fresh_for_trading_day,
    publish_lag_hours,
    resolve_continuous_lookback_days,
)
from event_radar.sources.structured import (
    STRUCT_MODEL_VERSION,
    STRUCT_PANEL_OTHER,
    STRUCT_PANELS,
    fact_kind_from_url,
    struct_panel_for_kind,
)
from event_radar.storage import JsonlArchiveStore
from event_radar.supply_chain import analyze_supply_chain_context

_POLARITY_ICON = {
    "positive": "🟢",
    "negative": "🔴",
    "mixed": "🟡",
    "neutral": "⚪",
}

_CONFIRM_ZH = {
    "official": "官宣",
    "media_reported": "媒体",
    "rumor_or_commentary": "传闻",
}

_LINK_PRIORITY = {
    "direct_company": 0,
    "core_supply_chain": 1,
    "theme_only": 2,
}

_CONFIRM_PRIORITY = {
    "official": 0,
    "media_reported": 1,
    "rumor_or_commentary": 2,
}


def _load_window_pairs(
    store: JsonlArchiveStore,
    date_str: str | None = None,
    window: str = "full",
) -> tuple[str, list[tuple[L0Event, L1Fact | None]], SessionWindowSpec]:
    target_date = date_str or now_utc8().strftime("%Y-%m-%d")
    rules = load_sentiment_rules()
    lookback_days = resolve_continuous_lookback_days(rules)
    spec = build_session_window_spec(
        date_str=target_date,
        window=window,
        lookback_days=lookback_days,
    )
    # Load the date shards spanning [spec.start_utc8.date(), target_date]
    start_shard = min(spec.start_utc8.date(), date.fromisoformat(target_date)).isoformat()
    end_shard = max(spec.end_utc8.date(), date.fromisoformat(target_date)).isoformat()

    l0_events = list(store.iter_l0(date_from=start_shard, date_to=end_shard))
    l1_by_id: dict[str, L1Fact] = {}
    for fact in store.iter_l1(date_from=start_shard, date_to=end_shard):
        l1_by_id[fact.event_id] = fact

    all_pairs = [(ev, l1_by_id.get(ev.event_id)) for ev in l0_events]
    filtered_pairs = filter_pairs_for_window(all_pairs, spec)
    return target_date, filtered_pairs, spec


def _filter_fresh_highlights(
    pairs: list[tuple[L0Event, L1Fact | None]],
    target_date: str,
    window: str,
    max_publish_lag_hours: float = 48.0,
    official_policy_max_lag_hours: float = 168.0,
) -> list[tuple[L0Event, L1Fact | None]]:
    """Keep fresh non-stale items continuously across the overnight/trading-day horizon (no midnight hard drop)."""
    d = date.fromisoformat(target_date)
    cutoff_date = (d - timedelta(days=1)).isoformat() if window in ("pre_open", "morning", "session_day") else target_date
    out: list[tuple[L0Event, L1Fact | None]] = []
    for ev, fact in pairs:
        eff_max_lag = official_policy_max_lag_hours if is_official_policy_source(ev.source) else max_publish_lag_hours
        if eff_max_lag > 0 and publish_lag_hours(ev) > eff_max_lag:
            continue
        cap_date = parse_iso_utc8(ev.captured_at).strftime("%Y-%m-%d")
        is_td_fresh = is_fresh_for_trading_day(ev.captured_at, target_date, market="A_share")
        if window in ("rolling", "full", "evening"):
            if cap_date < target_date and not is_td_fresh:
                continue
        elif cap_date < cutoff_date and not is_td_fresh:
            continue
        out.append((ev, fact))
    return out


def _headline_for_display(ev: L0Event, fact: L1Fact | None) -> str:
    if fact is not None and fact.fact_summary.strip():
        return fact.fact_summary.strip()
    return ev.title


def _sector_keys(fact: L1Fact) -> list[str]:
    if fact.sectors:
        return list(fact.sectors)
    return list(fact.linked_targets)


def _rank_pair(pair: tuple[L0Event, L1Fact]) -> tuple[int, int, int, str]:
    ev, fact = pair
    return (
        _LINK_PRIORITY.get(fact.a_share_link_level, 9),
        _CONFIRM_PRIORITY.get(fact.confirmation_level, 9),
        0 if fact.key_numbers else 1,
        parse_iso_utc8(ev.captured_at).isoformat(),
    )


def _dedupe_ranked_pairs(
    items: list[tuple[L0Event, L1Fact]],
) -> list[tuple[L0Event, L1Fact, int]]:
    """Collapse cross-source duplicate reports of the same story while preserving priority ranking."""
    if not items:
        return []
    clustered = dedupe_story_pairs(items)
    clustered.sort(key=lambda item: (0 if item[2] >= 2 else 1, _rank_pair((item[0], item[1]))))
    return clustered


def _build_etf_lookup_from_quotes(
    sector_map: SectorMap,
    raw_quotes: dict[str, dict[str, Any]],
    price_history: dict[str, list[dict[str, Any]]],
) -> dict[str, dict[str, Any]]:
    """Build lightweight sector -> ETF 1d/5d move lookup from local snapshots (zero network)."""
    lookup: dict[str, dict[str, Any]] = {}
    for sec_name, sec_def in sector_map.by_name.items():
        sym = sec_def.etf_symbol
        if not sym:
            continue
        qkey = f"ETF_{sym}"
        qv = raw_quotes.get(qkey) or {}
        chg_1d = qv.get("change_pct")
        price = qv.get("price")
        chg_5d = None
        bars = price_history.get(qkey) or []
        if bars:
            last_c = bars[-1].get("c")
            if chg_1d is None and len(bars) >= 2 and bars[-2].get("c"):
                prev_c = float(bars[-2]["c"])
                if prev_c > 0 and last_c is not None:
                    chg_1d = round((float(last_c) - prev_c) / prev_c * 100.0, 2)
            if len(bars) >= 6 and bars[-6].get("c") and last_c is not None:
                c5 = float(bars[-6]["c"])
                if c5 > 0:
                    chg_5d = round((float(last_c) - c5) / c5 * 100.0, 2)
        lookup[sec_name] = {
            "symbol": sym,
            "name": sec_def.etf_name,
            "is_proxy": bool(sec_def.etf_is_proxy),
            "price": price,
            "change_1d_pct": chg_1d,
            "change_5d_pct": chg_5d,
        }
    return lookup


def _build_digest_briefing(
    *,
    store: JsonlArchiveStore,
    filtered_pairs: list[tuple[L0Event, L1Fact | None]],
    sentiment: MarketSentimentSnapshot,
    raw_quotes: dict[str, dict[str, Any]],
    target_date: str,
    window: str,
    spec: SessionWindowSpec,
) -> dict[str, Any]:
    """Build deterministic 10-second plain briefing + hot word cloud for digests and photo cards."""
    smap = SectorMap.load()
    price_history = load_price_history_snapshot(store)
    etf_lookup = _build_etf_lookup_from_quotes(smap, raw_quotes, price_history)
    dm = build_dual_market_summary(
        pairs=filtered_pairs,
        cn_snapshot=sentiment,
        quotes=raw_quotes,
        price_history=price_history,
        etf_lookup=etf_lookup,
        chain_cfgs=[],
        as_of_utc8=spec.as_of_utc8,
        apply_decay=spec.apply_decay,
    )
    from event_radar.macro_rotation import build_macro_sector_signals
    from event_radar.outlook_page import parse_upcoming_calendar_entries

    macro_signals = build_macro_sector_signals(
        dual_market=dm,
        quotes=raw_quotes,
        price_history=price_history,
        heat_baselines=None,
        l2_records=[],
        chain_cfgs=[],
        sector_map=smap,
        date_str=target_date,
    )
    cal_info = parse_upcoming_calendar_entries(filtered_pairs, max_items=4)
    word_cloud = build_topic_word_cloud(filtered_pairs, target_date=target_date, max_words=16)
    cached_polish = load_cached_daily_brief(store, target_date)
    return build_plain_briefing(
        dual_market=dm,
        snapshot=sentiment,
        quotes=raw_quotes,
        impact_report=None,
        date_str=target_date,
        window=window,
        word_cloud=word_cloud,
        cached_polish=cached_polish,
        macro_signals=macro_signals,
        calendar_entries=cal_info.get("items") or [],
        as_of_utc8=now_utc8(),
    )


def maybe_polish_daily_brief(
    store: JsonlArchiveStore,
    date_str: str | None = None,
    window: str = "rolling",
    llm_config: Any = None,
    http_post: Any = None,
) -> dict[str, Any] | None:
    """Optionally run 1 guarded LLM call during morning/evening digest to polish plain summary.

    Writes ``views/daily_brief.json`` on success; returns None cleanly when LLM is disabled or fails.
    """
    target_date, filtered_pairs, spec = _load_window_pairs(store, date_str=date_str, window=window)
    raw_quotes = load_macro_quotes_snapshot(store)
    sentiment = compute_market_sentiment(
        filtered_pairs,
        date_str=target_date,
        window=window,
        as_of_utc8=spec.as_of_utc8,
        apply_decay=spec.apply_decay,
        target_session_label=spec.target_session_label,
    )
    briefing = _build_digest_briefing(
        store=store,
        filtered_pairs=filtered_pairs,
        sentiment=sentiment,
        raw_quotes=raw_quotes,
        target_date=target_date,
        window=window,
        spec=spec,
    )
    rules = load_sentiment_rules()
    max_lag_h = float(rules.get("freshness", {}).get("max_publish_lag_hours", 48.0))
    headline_pairs = _filter_fresh_highlights(
        filtered_pairs,
        target_date=target_date,
        window=window,
        max_publish_lag_hours=max_lag_h,
    )
    valid_l1 = [(ev, f) for ev, f in headline_pairs if f is not None and not f.is_noise]
    clustered = _dedupe_ranked_pairs(valid_l1)
    top_headlines = [_headline_for_display(ev, fact) for ev, fact, _cnt in clustered[:6]]

    return polish_briefing_with_llm(
        briefing=briefing,
        store=store,
        date_str=target_date,
        window=window,
        top_headlines=top_headlines,
        llm_config=llm_config,
        http_post=http_post,
        write_cache=True,
    )


def _resolve_digest_pre_open_forecast(
    store: JsonlArchiveStore,
    *,
    target_date: str,
    window: str,
    raw_quotes: dict[str, dict[str, Any]],
    filtered_pairs: list[tuple[L0Event, L1Fact | None]],
) -> dict[str, Any] | None:
    """Resolve pre-open forecast for digest (cached JSON hit first, live PIT build for morning/pre_open/rolling)."""
    import json

    cached_p = store.data_dir / "views" / "pre_open_forecast.json"
    if cached_p.is_file():
        try:
            obj = json.loads(cached_p.read_text(encoding="utf-8"))
            if isinstance(obj, dict) and obj.get("target_trade_date") == target_date and (obj.get("broad_market") or {}).get("primary"):
                return obj
        except (OSError, ValueError):
            pass

    if window not in ("morning", "pre_open", "rolling"):
        return None

    ph = load_price_history_snapshot(store)
    if not ph or "CSI300" not in ph:
        return None
    try:
        from event_radar.pre_open_forecast import build_pre_open_forecast

        fc = build_pre_open_forecast(
            store=store,
            target_date=target_date,
            price_history=ph,
            quotes=raw_quotes,
            precomputed_pairs=filtered_pairs,
            include_oos_backtest=True,
        )
        return fc if (fc.get("broad_market") or {}).get("primary") else None
    except Exception:  # noqa: BLE001
        return None


def _render_digest_forecast_markdown(fc: dict[str, Any]) -> list[str]:
    bm = fc.get("broad_market") or {}
    pri = bm.get("primary") or {}
    secs = fc.get("sectors") or {}
    oos_csi = ((fc.get("oos_scorecard") or {}).get("broad_market") or {}).get("CSI300") or {}
    oos_sup = ((fc.get("oos_scorecard") or {}).get("super_sectors") or {})
    if not pri:
        return []
    g = pri.get("gap") or {}
    c = pri.get("c2c") or {}
    scn = pri.get("intraday_scenario") or {}
    st_pref = bm.get("style_preference") or {}
    lines = [
        f"## 🎯 盘前大盘与行业量化预测（{fc.get('target_trade_date', '')} · 严格 PIT）",
        "",
        f"- **大盘总锚（沪深300）**：**{pri.get('stance_label', '')}** ｜ 预计{g.get('dir_zh', '')} `{g.get('pred_pct', 0.0):+.2f}%`（高开概率 `{g.get('prob_up_pct', 50.0):.0f}%`）｜ 全天预期 `{c.get('pred_pct', 0.0):+.2f}%`（收涨概率 `{c.get('prob_up_pct', 50.0):.0f}%`）",
        f"- **盘中形态与风格**：{scn.get('icon', '')} **{scn.get('label', '')}** · 风格偏向 **{st_pref.get('label', '')}**（{scn.get('hint', '')}）",
    ]
    idx_bits = [
        f"{r['name']} 开盘 `{r['gap']['pred_pct']:+.2f}%` / 全天 `{r['c2c']['pred_pct']:+.2f}%`"
        for r in (bm.get("indices") or [])
        if r.get("key") != "CSI300"
    ]
    if idx_bits:
        lines.append("- **宽基分歧**：" + " ｜ ".join(idx_bits[:4]))
    top_sup = secs.get("top_bullish_super") or []
    bot_sup = secs.get("top_caution_super") or []
    if top_sup:
        lines.append(
            "- **相对看强行业**："
            + " · ".join(
                f"{r['icon']}**{r['name']}**(`{r['etf_symbol']}` 盘中`{r['o2c_excess_pct']:+.2f}%` / 全天`{r['c2c_excess_pct']:+.2f}%`)"
                for r in top_sup[:3]
            )
        )
    if bot_sup:
        lines.append(
            "- **短期承压行业**："
            + " · ".join(
                f"{r['icon']}**{r['name']}**(`{r['etf_symbol']}` 全天`{r['c2c_excess_pct']:+.2f}%`)"
                for r in bot_sup[:2]
            )
        )
    c2c_oos = oos_csi.get("c2c") or {}
    gap_oos = oos_csi.get("gap") or {}
    o2c_sup_oos = oos_sup.get("o2c") or {}
    if c2c_oos.get("n"):
        lines.append(
            f"- **样本外实证（{c2c_oos['n']}天零未来函数）**：沪深300 开盘高置信胜率 **{gap_oos.get('high_conf_hit_pct') or gap_oos.get('all_hit_pct')}%** · 全天胜率 **{c2c_oos.get('all_hit_pct')}%**"
            + (
                f" · 行业盘中O2C RankIC **`{o2c_sup_oos['rank_ic']:+.3f}`**（Top-Bot `{o2c_sup_oos['ls_spread_pct']:+.2f}%/日`）"
                if o2c_sup_oos.get("rank_ic") is not None
                else ""
            )
        )
    lines.append("")
    return lines


def _render_telegram_forecast_block(fc: dict[str, Any] | None) -> str:
    if not fc:
        return ""
    bm = fc.get("broad_market") or {}
    pri = bm.get("primary") or {}
    secs = fc.get("sectors") or {}
    if not pri:
        return ""
    g = pri.get("gap") or {}
    c = pri.get("c2c") or {}
    scn = pri.get("intraday_scenario") or {}
    st_pref = bm.get("style_preference") or {}
    lines = [
        f"<b>🎯 盘前大盘与行业量化预测（{html.escape(str(fc.get('target_trade_date') or ''))}）</b>",
        (
            f"📊 沪深300 <b>{html.escape(str(pri.get('stance_label') or ''))}</b> · "
            f"开盘 <code>{float(g.get('pred_pct') or 0.0):+.2f}%</code>({float(g.get('prob_up_pct') or 50.0):.0f}%) · "
            f"全天 <code>{float(c.get('pred_pct') or 0.0):+.2f}%</code>({float(c.get('prob_up_pct') or 50.0):.0f}%)"
        ),
        (
            f"{html.escape(str(scn.get('icon') or '⚖️'))} 形态：<b>{html.escape(str(scn.get('label') or ''))}</b> · "
            f"风格：{html.escape(str(st_pref.get('label') or ''))}"
        ),
    ]
    top_sup = secs.get("top_bullish_super") or []
    bot_sup = secs.get("top_caution_super") or []
    if top_sup:
        t_str = " · ".join(
            f"{html.escape(str(r['name']))}(<code>{float(r['o2c_excess_pct']):+.2f}%</code>)"
            for r in top_sup[:2]
        )
        lines.append(f"🟢 相对占优：{t_str}")
    if bot_sup:
        b_str = " · ".join(html.escape(str(r["name"])) for r in bot_sup[:2])
        lines.append(f"🔴 短期承压：{b_str}")
    return "\n".join(lines)


def _group_struct_panels(
    pairs: list[tuple[L0Event, L1Fact | None]],
) -> list[tuple[str, list[tuple[L0Event, L1Fact]]]]:
    """Group deterministic structured facts (struct-v1) into ordered display panels."""
    buckets: dict[str, list[tuple[L0Event, L1Fact]]] = defaultdict(list)
    for ev, fact in pairs:
        if fact is None or fact.model_version != STRUCT_MODEL_VERSION:
            continue
        buckets[struct_panel_for_kind(fact_kind_from_url(ev.url))].append((ev, fact))
    order = [name for name, _kinds in STRUCT_PANELS] + [STRUCT_PANEL_OTHER]
    out: list[tuple[str, list[tuple[L0Event, L1Fact]]]] = []
    for name in order:
        items = buckets.get(name)
        if items:
            items.sort(key=lambda p: (0 if p[1].is_unexpected else 1, _rank_pair(p)))
            out.append((name, items))
    return out


def render_daily_digest(
    store: JsonlArchiveStore,
    date_str: str | None = None,
    window: str = "full",
    max_items_per_section: int = 20,
) -> tuple[str, dict[str, int]]:
    """Render a clean human-readable Markdown digest aligned to A-share trading sessions (UTC+8)."""
    target_date, filtered_pairs, spec = _load_window_pairs(store, date_str=date_str, window=window)
    rules = load_sentiment_rules()
    max_lag_h = float(rules.get("freshness", {}).get("max_publish_lag_hours", 48.0))

    # For daily summary counts & headline sections, focus on the target date / session slice without stale old posts
    headline_pairs = _filter_fresh_highlights(
        filtered_pairs,
        target_date=target_date,
        window=window,
        max_publish_lag_hours=max_lag_h,
    )
    # Count raw items on target_date (for full/rolling) or session slice so total reflects actual day archive
    day_pairs = [
        p
        for p in filtered_pairs
        if (
            window in ("pre_open", "session_day", "post_close")
            or parse_iso_utc8(p[0].captured_at).strftime("%Y-%m-%d") == target_date
        )
    ]

    total = len(day_pairs)
    noise_count = sum(1 for _ev, f in day_pairs if f is not None and f.is_noise)
    valid_pairs = [(ev, f) for ev, f in headline_pairs if f is None or not f.is_noise]

    high_signal_raw: list[tuple[L0Event, L1Fact]] = []
    risk_items_raw: list[tuple[L0Event, L1Fact]] = []
    by_sector: dict[str, list[tuple[L0Event, L1Fact]]] = defaultdict(list)
    other_items: list[tuple[L0Event, L1Fact | None]] = []

    for ev, fact in valid_pairs:
        if fact is None:
            other_items.append((ev, None))
            continue
        if fact.event_type == "risk_negative":
            risk_items_raw.append((ev, fact))
        elif (
            fact.is_unexpected
            and fact.a_share_link_level != "theme_only"
            and fact.model_version != STRUCT_MODEL_VERSION  # structured facts get their own panel
        ):
            high_signal_raw.append((ev, fact))
        keys = _sector_keys(fact)
        if keys:
            for k in keys:
                by_sector[k].append((ev, fact))
        else:
            other_items.append((ev, fact))

    high_signal = _dedupe_ranked_pairs(high_signal_raw)
    risk_items = _dedupe_ranked_pairs(risk_items_raw)

    raw_quotes = load_macro_quotes_snapshot(store)
    sentiment = compute_market_sentiment(
        filtered_pairs,
        date_str=target_date,
        window=window,
        as_of_utc8=spec.as_of_utc8,
        apply_decay=spec.apply_decay,
        target_session_label=spec.target_session_label,
    )
    briefing = _build_digest_briefing(
        store=store,
        filtered_pairs=filtered_pairs,
        sentiment=sentiment,
        raw_quotes=raw_quotes,
        target_date=target_date,
        window=window,
        spec=spec,
    )
    sentiment_table = render_sentiment_markdown_table(sentiment, quotes=raw_quotes)
    pre_open_fc = _resolve_digest_pre_open_forecast(
        store,
        target_date=target_date,
        window=window,
        raw_quotes=raw_quotes,
        filtered_pairs=filtered_pairs,
    )

    cn_w = briefing.get("cn_weather") or {}
    us_w = briefing.get("us_weather") or {}
    hot_words = briefing.get("top_hot_words") or []
    brief_tag = "✨ 智能润色版" if briefing.get("is_polished") else "⚡ 规则实时版"

    lines: list[str] = [
        f"# Event Radar · {target_date}（{spec.display_label}）",
        "",
        f"> 🎯 **{spec.target_session_label}** | 统一时区 `UTC+08:00`",
        f"> 当期归档: **{total}** | 新鲜有效: **{len(valid_pairs)}** | 噪点过滤: **{noise_count}** | 突发线索: **{len(high_signal)}** | 风险排雷: **{len(risk_items)}**",
        "",
        f"## 🌤️ 一眼看懂今日市场（{brief_tag}）",
        "",
        f"- **市场天气**：A股 {cn_w.get('icon', '☁️')} **{cn_w.get('label', '震荡观望')}** ｜ 美股与全球 {us_w.get('icon', '☁️')} **{us_w.get('label', '震荡观望')}**",
        f"- **一句话总评**：{briefing.get('active_summary', '')}",
    ]
    for tk in briefing.get("takeaways", [])[:3]:
        lines.append(f"- {tk.get('icon', '•')} **{tk.get('title', '')}**：{tk.get('sub', '')}")
    if hot_words:
        lines.append("- ☁️ **今日热词**：" + " · ".join(f"`#{w}`" for w in hot_words[:8]))
    lines.append("")

    if pre_open_fc:
        lines.extend(_render_digest_forecast_markdown(pre_open_fc))

    from event_radar.ai_judgment import load_cached_ai_judgment

    cached_aj = load_cached_ai_judgment(store, target_date)
    if cached_aj and cached_aj.get("executive_summary"):
        aj_st = cached_aj.get("stance") or {}
        aj_tldr = cached_aj.get("plain_tldr") or {}
        lines.extend(
            [
                f"## 🤖 {cached_aj.get('window_label', '定时 AI 研判')}（`{cached_aj.get('model', '')}` · `{cached_aj.get('prompt_version', '')}`）",
                "",
                f"- **🌤️ 一句话大白话**：{aj_st.get('label', '')} — {aj_tldr.get('mood_in_one_line') or cached_aj.get('executive_summary', '')}",
            ]
        )
        if aj_tldr.get("what_matters_most"):
            lines.append(f"- **💡 最该知道的 1 件事**：{aj_tldr['what_matters_most']}")
        if aj_tldr.get("beginner_reminder"):
            lines.append(f"- **🧭 给普通人的提醒**：{aj_tldr['beginner_reminder']}")
        for th in (cached_aj.get("core_themes") or [])[:3]:
            lines.append(
                f"- **关注方向 · {th.get('title', '')}**（{th.get('direction', '')} · {th.get('horizon', '')}）：{th.get('plain_takeaway') or th.get('logic', '')}"
            )
        for wp in (cached_aj.get("watchpoints") or [])[:2]:
            lines.append(
                f"- **盯盘验证 · {wp.get('trigger', '')}**：看到「{wp.get('confirm', '')}」说明稳住｜出现「{wp.get('invalidate', '')}」先观望"
            )
        lines.append("")

    if sentiment_table:
        lines.append(sentiment_table)

    struct_panels = _group_struct_panels(valid_pairs)
    if struct_panels:
        lines.append("## 0. 结构化数据信号（交易所/统计局/监管一手数据，零大模型）")
        for panel_name, items in struct_panels:
            lines.append(f"### {panel_name}（{len(items)}）")
            for ev, fact in items[:max_items_per_section]:
                icon = _POLARITY_ICON.get(fact.fact_polarity, "⚪")
                flag = "⚡" if fact.is_unexpected else ""
                headline = _headline_for_display(ev, fact)
                cap_hm = parse_iso_utc8(ev.captured_at).strftime("%H:%M")
                lines.append(f"- {icon}{flag} [{headline}]({ev.url})（`{ev.source}` · `{cap_hm}`）")
            lines.append("")

    lines.append("## 1. 突发高关联线索")
    if not high_signal:
        lines.append("- 今日暂无触发突发高关联门禁的事件。")
    else:
        for ev, fact, dup_cnt in high_signal[:max_items_per_section]:
            icon = _POLARITY_ICON.get(fact.fact_polarity, "⚪")
            conf = _CONFIRM_ZH.get(fact.confirmation_level, "媒体")
            targets = ", ".join(fact.linked_targets) if fact.linked_targets else "-"
            tags = " ".join(f"#{t}" for t in fact.tags) if fact.tags else ""
            nums = f" | 数值: {', '.join(fact.key_numbers)}" if fact.key_numbers else ""
            dup_badge = f" 🔥 {dup_cnt}家报道" if dup_cnt >= 2 else ""
            headline = _headline_for_display(ev, fact)
            cap_hm = parse_iso_utc8(ev.captured_at).strftime("%H:%M:%S")
            sc_ctx = analyze_supply_chain_context(
                f"{ev.title} {headline} {ev.snippet}",
                is_unexpected=fact.is_unexpected,
                event_type=fact.event_type,
            )
            sc_note = ""
            if sc_ctx.primary_entity:
                stks = "/".join(sc_ctx.inferred_stocks[:2])
                sc_note = f" | 链路角色: `{sc_ctx.primary_entity.name}({sc_ctx.primary_entity.role_zh})`"
                if stks:
                    sc_note += f" -> `{stks}`"
                if sc_ctx.shock_label:
                    sc_note += f" [{sc_ctx.shock_label}]"
            lines.append(
                f"- {icon} **[{fact.event_type} · {conf}]** [{headline}]({ev.url}){dup_badge} "
                f"（行业/标的: {targets}{sc_note}{nums} {tags} · `{cap_hm}`）"
            )
    lines.append("")

    lines.append("## 2. 风险与排雷事件（risk_negative）")
    if not risk_items:
        lines.append("- 今日暂无风险类事件。")
    else:
        for ev, fact, dup_cnt in risk_items[:max_items_per_section]:
            targets = ", ".join(fact.linked_targets) if fact.linked_targets else "-"
            headline = _headline_for_display(ev, fact)
            dup_badge = f" 🔥 {dup_cnt}家报道" if dup_cnt >= 2 else ""
            cap_hm = parse_iso_utc8(ev.captured_at).strftime("%H:%M:%S")
            lines.append(
                f"- ⚠️ [{headline}]({ev.url}){dup_badge}（标的/行业: {targets} · `{ev.source}` · `{cap_hm}`）"
            )
    lines.append("")

    lines.append("## 3. 按行业 / 标的分组摘要")
    if not by_sector:
        lines.append("- 暂无明确映射到行业或个股的事件。")
    else:
        for sector_key in sorted(by_sector.keys()):
            bucket = by_sector[sector_key]
            lines.append(f"### {sector_key}（{len(bucket)}）")
            for ev, fact in bucket[:max_items_per_section]:
                flag = "⚡突发" if fact.is_unexpected else "常规"
                icon = _POLARITY_ICON.get(fact.fact_polarity, "⚪")
                headline = _headline_for_display(ev, fact)
                tags = (" " + " ".join(f"#{t}" for t in fact.tags)) if fact.tags else ""
                lines.append(f"- {icon} [{flag}·{fact.event_type}] [{headline}]({ev.url}){tags}")
            lines.append("")

    if other_items:
        lines.append("## 4. 其他未映射 / 宏观观察")
        for ev, fact in other_items[:max_items_per_section]:
            tag = f"{fact.origin_market}/{fact.event_type}" if fact else "L0-only"
            headline = _headline_for_display(ev, fact)
            cap_hm = parse_iso_utc8(ev.captured_at).strftime("%H:%M:%S")
            lines.append(f"- `[{tag}]` [{headline}]({ev.url})（`{cap_hm}`）")
        lines.append("")

    stats = {
        "total": total,
        "valid": len(valid_pairs),
        "noise": noise_count,
        "high_signal": len(high_signal),
        "risk": len(risk_items),
        "structured": sum(len(items) for _n, items in struct_panels),
        "stale_skipped": sentiment.stale_skipped,
        "superseded": sentiment.superseded_count,
    }
    return "\n".join(lines).strip() + "\n", stats


def split_telegram_html_blocks(blocks: list[str], max_chars: int = 3800) -> list[str]:
    """Pack logical HTML blocks into <= max_chars Telegram pages without breaking HTML tags."""
    cleaned = [b.strip() for b in blocks if b and b.strip()]
    if not cleaned:
        return []

    pages: list[str] = []
    current_parts: list[str] = []
    current_len = 0

    for block in cleaned:
        # Reserve room for pagination footer/header if needed
        if len(block) > max_chars:
            # Trim oversized single expandable block safely line-by-line
            block = _trim_oversized_block(block, max_chars)

        sep_len = 2 if current_parts else 0
        if current_parts and current_len + sep_len + len(block) > max_chars:
            pages.append("\n\n".join(current_parts))
            current_parts = [block]
            current_len = len(block)
        else:
            current_parts.append(block)
            current_len += sep_len + len(block)

    if current_parts:
        pages.append("\n\n".join(current_parts))

    if len(pages) > 1:
        total_pages = len(pages)
        pages = [
            f"<i>📄 第 {idx}/{total_pages} 页</i>\n\n{page}"
            for idx, page in enumerate(pages, start=1)
        ]
    return pages


def _trim_oversized_block(block: str, max_chars: int) -> str:
    is_quote = block.startswith("<blockquote expandable>") and block.endswith("</blockquote>")
    inner = block
    prefix = ""
    suffix = ""
    if is_quote:
        prefix = "<blockquote expandable>"
        suffix = "\n…（更多请点下方完整档案）</blockquote>"
        inner = block[len("<blockquote expandable>") : -len("</blockquote>")]
    else:
        suffix = "\n…（已精简）"

    budget = max(200, max_chars - len(prefix) - len(suffix))
    kept_lines: list[str] = []
    used = 0
    for line in inner.splitlines():
        add_len = len(line) + (1 if kept_lines else 0)
        if used + add_len > budget:
            break
        kept_lines.append(line)
        used += add_len
    return prefix + "\n".join(kept_lines) + suffix


def _resolve_dashboard_url(
    repo: str,
    explicit_url: str | None,
    target_date: str,
    window: str,
) -> str:
    base = (
        explicit_url
        if explicit_url is not None
        else os.environ.get("DASHBOARD_URL", "")
    ).strip()
    if not base and repo and "/" in repo:
        owner, name = repo.split("/", 1)
        if owner and name:
            base = f"https://{owner}.github.io/{name}/"
    if not base:
        return ""
    # Map CLI window names to the 4 dashboard tabs cleanly
    dash_win = {
        "rolling": "rolling",
        "pre_open": "pre_open",
        "session_day": "session_day",
        "post_close": "post_close",
        "morning": "rolling",
        "evening": "rolling",
        "full": "rolling",
    }.get(window, "rolling")
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}date={target_date}&window={dash_win}"


def render_telegram_digest_html(
    store: JsonlArchiveStore,
    date_str: str | None = None,
    window: str = "full",
    max_high_signal: int = 6,
    max_risk: int = 4,
    max_sectors: int = 5,
    max_per_sector: int = 3,
    max_sentiment_bars: int = 6,
    include_sentiment_block: bool = True,
    data_repo: str | None = None,
    dashboard_url: str | None = None,
    use_webapp: bool | None = None,
    max_chars: int = 3800,
) -> tuple[list[str], dict[str, int], dict[str, Any] | None]:
    """Render a strictly single-message curated Telegram HTML briefing aligned to A-share trading sessions."""
    target_date, filtered_pairs, spec = _load_window_pairs(store, date_str=date_str, window=window)
    rules = load_sentiment_rules()
    max_lag_h = float(rules.get("freshness", {}).get("max_publish_lag_hours", 48.0))

    headline_pairs = _filter_fresh_highlights(
        filtered_pairs,
        target_date=target_date,
        window=window,
        max_publish_lag_hours=max_lag_h,
    )
    day_pairs = [
        p
        for p in filtered_pairs
        if (
            window in ("pre_open", "session_day", "post_close")
            or parse_iso_utc8(p[0].captured_at).strftime("%Y-%m-%d") == target_date
        )
    ]

    total = len(day_pairs)
    noise_count = sum(1 for _ev, f in day_pairs if f is not None and f.is_noise)
    valid_pairs = [(ev, f) for ev, f in headline_pairs if f is None or not f.is_noise]

    high_signal_raw: list[tuple[L0Event, L1Fact]] = []
    risk_items_raw: list[tuple[L0Event, L1Fact]] = []
    by_sector: dict[str, list[tuple[L0Event, L1Fact]]] = defaultdict(list)

    for ev, fact in valid_pairs:
        if fact is None:
            continue
        if fact.event_type == "risk_negative":
            risk_items_raw.append((ev, fact))
        elif (
            fact.is_unexpected
            and fact.a_share_link_level != "theme_only"
            and fact.model_version != STRUCT_MODEL_VERSION
        ):
            high_signal_raw.append((ev, fact))
        for sec in _sector_keys(fact):
            by_sector[sec].append((ev, fact))

    high_signal = _dedupe_ranked_pairs(high_signal_raw)
    risk_items = _dedupe_ranked_pairs(risk_items_raw)

    raw_quotes = load_macro_quotes_snapshot(store)
    sentiment = compute_market_sentiment(
        filtered_pairs,
        date_str=target_date,
        window=window,
        as_of_utc8=spec.as_of_utc8,
        apply_decay=spec.apply_decay,
        target_session_label=spec.target_session_label,
    )
    briefing = _build_digest_briefing(
        store=store,
        filtered_pairs=filtered_pairs,
        sentiment=sentiment,
        raw_quotes=raw_quotes,
        target_date=target_date,
        window=window,
        spec=spec,
    )
    ranked_sectors = sorted(by_sector.items(), key=lambda kv: (-len(kv[1]), kv[0]))

    cn_w = briefing.get("cn_weather") or {}
    us_w = briefing.get("us_weather") or {}
    one_liner_esc = html.escape(str(briefing.get("active_summary") or ""))
    hot_words = briefing.get("top_hot_words") or []

    from event_radar.ai_judgment import load_cached_ai_judgment, render_ai_judgment_telegram_block

    ai_judgment_block = render_ai_judgment_telegram_block(load_cached_ai_judgment(store, target_date))
    tg_forecast_block = _render_telegram_forecast_block(
        _resolve_digest_pre_open_forecast(
            store,
            target_date=target_date,
            window=window,
            raw_quotes=raw_quotes,
            filtered_pairs=filtered_pairs,
        )
    )

    def _compose(
        lim_high: int,
        lim_risk: int,
        lim_sec: int,
        lim_per_sec: int,
        lim_sent_bars: int,
        include_hot_words: bool = True,
    ) -> str:
        blocks: list[str] = [
            (
                f"<b>📡 Event Radar · {html.escape(target_date)}（{html.escape(spec.display_label)}）</b>\n"
                f"🎯 <i>{html.escape(spec.target_session_label)}</i>\n"
                f"📊 归档 <b>{total}</b> 条 · 新鲜有效 <b>{len(valid_pairs)}</b> · "
                f"突发 <b>{len(high_signal)}</b> · 风险 <b>{len(risk_items)}</b> · 滤噪 {noise_count}"
            )
        ]

        if one_liner_esc:
            b_lines = [
                (
                    f"<b>🌤️ 一眼看懂今日市场</b> · "
                    f"A股 {cn_w.get('icon', '☁️')}{html.escape(str(cn_w.get('label', '震荡')))} ｜ "
                    f"海外 {us_w.get('icon', '☁️')}{html.escape(str(us_w.get('label', '震荡')))}"
                ),
                one_liner_esc,
            ]
            if include_hot_words and hot_words:
                tags_line = " ".join(f"<code>#{html.escape(w)}</code>" for w in hot_words[:6])
                b_lines.append(f"☁️ 热词：{tags_line}")
            blocks.append("<blockquote>" + "\n".join(b_lines) + "</blockquote>")

        if tg_forecast_block and include_hot_words:
            blocks.append(f"<blockquote>{tg_forecast_block}</blockquote>")

        if ai_judgment_block and include_hot_words:
            blocks.append(f"<blockquote>{ai_judgment_block}</blockquote>")

        if include_sentiment_block and lim_sent_bars > 0:
            bar_block = render_telegram_sentiment_bar_html(
                sentiment,
                max_sectors=lim_sent_bars,
                quotes=raw_quotes,
            )
            if bar_block:
                blocks.append(bar_block)

        tg_struct_panels = _group_struct_panels(valid_pairs)
        if tg_struct_panels and lim_high > 0:
            s_lines = [f"<b>📊 结构化数据信号（共 {sum(len(v) for _, v in tg_struct_panels)} 条）</b>"]
            shown = 0
            for panel_name, items in tg_struct_panels:
                if shown >= lim_high:
                    break
                s_lines.append(f"<b>【{html.escape(panel_name)} · {len(items)}】</b>")
                for ev, fact in items[: max(1, min(2, lim_high - shown))]:
                    icon = _POLARITY_ICON.get(fact.fact_polarity, "⚪")
                    summary = html.escape(_headline_for_display(ev, fact)[:60])
                    url_esc = html.escape(ev.url, quote=True)
                    s_lines.append(f"{icon} {summary} · <a href=\"{url_esc}\">详情</a>")
                    shown += 1
            blocks.append("<blockquote expandable>" + "\n".join(s_lines) + "</blockquote>")

        if high_signal:
            lead_lines = [
                f"<b>⚡ 核心突发线索（精选 {min(len(high_signal), lim_high)}/{len(high_signal)}）</b>"
            ]
            for ev, fact, dup_cnt in high_signal[:lim_high]:
                icon = _POLARITY_ICON.get(fact.fact_polarity, "⚪")
                conf = _CONFIRM_ZH.get(fact.confirmation_level, "媒体")
                headline = _headline_for_display(ev, fact)
                summary = html.escape(headline[:68])
                url_esc = html.escape(ev.url, quote=True)
                sec_str = html.escape(" / ".join(fact.sectors or fact.linked_targets[:2]) or "综合")
                tag_str = " ".join(f"#{html.escape(t)}" for t in fact.tags[:2])
                dup_str = f" · 🔥{dup_cnt}家" if dup_cnt >= 2 else ""
                num_str = (
                    f" · <code>{html.escape(', '.join(fact.key_numbers[:2]))}</code>"
                    if fact.key_numbers
                    else ""
                )
                sc_ctx = analyze_supply_chain_context(
                    f"{ev.title} {headline} {ev.snippet}",
                    is_unexpected=fact.is_unexpected,
                    event_type=fact.event_type,
                )
                sc_str = ""
                if sc_ctx.primary_entity:
                    stk0 = sc_ctx.inferred_stocks[0].split()[0] if sc_ctx.inferred_stocks else ""
                    sc_str = f" · 🧩{html.escape(sc_ctx.primary_entity.name)}" + (
                        f"→<code>{html.escape(stk0)}</code>" if stk0 else ""
                    )
                cap_hm = parse_iso_utc8(ev.captured_at).strftime("%H:%M")
                meta = f"└ [{sec_str}·{conf}·{cap_hm}]{dup_str}{sc_str}{num_str} {tag_str} · <a href=\"{url_esc}\">原文</a>"
                lead_lines.append(f"{icon} <b>{summary}</b>\n{meta.strip()}")
            blocks.append("\n".join(lead_lines))
        else:
            blocks.append("<b>⚡ 核心突发线索</b>\n当前窗口暂无触发高关联突发门禁的新鲜事件。")

        if risk_items and lim_risk > 0:
            risk_lines = [
                f"<b>⚠️ 风险与排雷（精选 {min(len(risk_items), lim_risk)}/{len(risk_items)}）</b>"
            ]
            for ev, fact, dup_cnt in risk_items[:lim_risk]:
                summary = html.escape(_headline_for_display(ev, fact)[:60])
                url_esc = html.escape(ev.url, quote=True)
                tgt = html.escape(", ".join(fact.linked_targets[:2]) or "-")
                dup_str = f" 🔥{dup_cnt}家" if dup_cnt >= 2 else ""
                risk_lines.append(f"🔴 {summary}{dup_str}（<code>{tgt}</code> · <a href=\"{url_esc}\">原文</a>）")
            blocks.append("\n".join(risk_lines))

        chosen_sectors = ranked_sectors[:lim_sec]
        if chosen_sectors and lim_per_sec > 0:
            q_lines = ["<b>📂 热门行业快览（点击展开）</b>"]
            for sec_name, items in chosen_sectors:
                items_sorted = sorted(items, key=_rank_pair)
                q_lines.append(f"<b>【{html.escape(sec_name)} · {len(items)}条】</b>")
                for ev, fact in items_sorted[:lim_per_sec]:
                    icon = _POLARITY_ICON.get(fact.fact_polarity, "⚪")
                    summary = html.escape(_headline_for_display(ev, fact)[:56])
                    url_esc = html.escape(ev.url, quote=True)
                    q_lines.append(f"{icon} {summary} · <a href=\"{url_esc}\">原文</a>")
            omitted_sectors = len(ranked_sectors) - len(chosen_sectors)
            if omitted_sectors > 0:
                q_lines.append(f"<i>…其余 {omitted_sectors} 个行业请点下方「行业分类日报」</i>")
            blocks.append("<blockquote expandable>" + "\n".join(q_lines) + "</blockquote>")

        return "\n\n".join(blocks)

    single_message = ""
    tiers = [
        (max_high_signal, max_risk, max_sectors, max_per_sector, max_sentiment_bars, True),
        (
            min(max_high_signal, 5),
            min(max_risk, 3),
            min(max_sectors, 4),
            min(max_per_sector, 2),
            min(max_sentiment_bars, 5),
            True,
        ),
        (
            min(max_high_signal, 4),
            min(max_risk, 2),
            min(max_sectors, 3),
            2,
            min(max_sentiment_bars, 4),
            True,
        ),
        (
            min(max_high_signal, 3),
            min(max_risk, 2),
            min(max_sectors, 2),
            1,
            min(max_sentiment_bars, 3),
            True,
        ),
        (min(max_high_signal, 3), 1, 0, 0, min(max_sentiment_bars, 3), False),
        (min(max_high_signal, 2), 1, 0, 0, 0, False),
    ]
    for lim_h, lim_r, lim_s, lim_ps, lim_sb, inc_hw in tiers:
        candidate = _compose(lim_h, lim_r, lim_s, lim_ps, lim_sb, include_hot_words=inc_hw)
        single_message = candidate
        if len(candidate) <= max_chars:
            break

    if len(single_message) > max_chars:
        single_message = _trim_oversized_block(single_message, max_chars)

    repo = (data_repo if data_repo is not None else os.environ.get("DATA_REPO", "")).strip()
    resolved_dashboard_url = _resolve_dashboard_url(
        repo=repo,
        explicit_url=dashboard_url,
        target_date=target_date,
        window=window,
    )
    webapp_flag = (
        use_webapp
        if use_webapp is not None
        else os.environ.get("TELEGRAM_USE_WEBAPP", "").strip().lower() in ("1", "true", "yes")
    )

    keyboard_rows: list[list[dict[str, Any]]] = []
    if resolved_dashboard_url:
        if webapp_flag:
            keyboard_rows.append(
                [{"text": "📊 打开交互情绪面板", "web_app": {"url": resolved_dashboard_url}}]
            )
        else:
            keyboard_rows.append(
                [{"text": "📊 打开交互情绪面板", "url": resolved_dashboard_url}]
            )
    if repo:
        year = target_date[:4]
        daily_view_url = f"https://github.com/{repo}/blob/main/views/daily/{year}/{target_date}.md"
        sector_view_url = f"https://github.com/{repo}/blob/main/views/README.md"
        keyboard_rows.append(
            [
                {"text": "📰 今日完整日报", "url": daily_view_url},
                {"text": "📂 行业分类日报", "url": sector_view_url},
            ]
        )

    reply_markup: dict[str, Any] | None = (
        {"inline_keyboard": keyboard_rows} if keyboard_rows else None
    )

    stats = {
        "total": total,
        "valid": len(valid_pairs),
        "noise": noise_count,
        "high_signal": len(high_signal),
        "risk": len(risk_items),
        "stale_skipped": sentiment.stale_skipped,
        "superseded": sentiment.superseded_count,
        "telegram_pages": 1,
        "telegram_chars": len(single_message),
    }
    return [single_message], stats, reply_markup


def render_telegram_sentiment_photo(
    store: JsonlArchiveStore,
    date_str: str | None = None,
    window: str = "full",
    data_repo: str | None = None,
    dashboard_url: str | None = None,
    use_webapp: bool | None = None,
    color_scheme: str = "cn",
) -> tuple[bytes | None, str, dict[str, Any] | None]:
    """Render optional in-memory HD diverging bar card PNG + plain-language caption + dashboard button."""
    from event_radar.chart_card import render_sentiment_card_png

    target_date, filtered_pairs, spec = _load_window_pairs(store, date_str=date_str, window=window)
    raw_quotes = load_macro_quotes_snapshot(store)
    sentiment = compute_market_sentiment(
        filtered_pairs,
        date_str=target_date,
        window=window,
        as_of_utc8=spec.as_of_utc8,
        apply_decay=spec.apply_decay,
        target_session_label=spec.target_session_label,
    )
    briefing = _build_digest_briefing(
        store=store,
        filtered_pairs=filtered_pairs,
        sentiment=sentiment,
        raw_quotes=raw_quotes,
        target_date=target_date,
        window=window,
        spec=spec,
    )
    cn_w = briefing.get("cn_weather") or {}
    us_w = briefing.get("us_weather") or {}
    weather_lbl = f"A股：{cn_w.get('label', '震荡观望')} ｜ 美股与全球：{us_w.get('label', '震荡观望')}"
    one_liner = str(briefing.get("active_summary") or "")
    hot_words = list(briefing.get("top_hot_words") or [])[:6]

    png_bytes = render_sentiment_card_png(
        sentiment,
        color_scheme=color_scheme,
        one_liner=one_liner,
        weather_label=weather_lbl,
        hot_words=hot_words,
    )
    if not png_bytes:
        return None, "", None

    one_liner_short = html.escape(one_liner[:260])
    caption_parts = [
        f"<b>📊 Event Radar · {html.escape(target_date)}（{html.escape(spec.display_label)}）</b>",
        f"🎯 {html.escape(spec.target_session_label)}",
        (
            f"🌤️ A股 {cn_w.get('icon', '☁️')}<b>{html.escape(str(cn_w.get('label', '')))}</b> ｜ "
            f"海外 {us_w.get('icon', '☁️')}<b>{html.escape(str(us_w.get('label', '')))}</b>"
        ),
    ]
    if one_liner_short:
        caption_parts.append(f"💬 {one_liner_short}")
    caption_parts.append(
        f"状态：<b>{html.escape(sentiment.market_regime)}</b> · "
        f"利多 {sentiment.pos_total} · 利空 {sentiment.neg_total} · 混合 {sentiment.mixed_total}"
    )
    caption = "\n".join(caption_parts)
    if len(caption) > 1000:
        caption = caption[:997] + "…"

    repo = (data_repo if data_repo is not None else os.environ.get("DATA_REPO", "")).strip()
    resolved_url = _resolve_dashboard_url(
        repo=repo,
        explicit_url=dashboard_url,
        target_date=target_date,
        window=window,
    )
    webapp_flag = (
        use_webapp
        if use_webapp is not None
        else os.environ.get("TELEGRAM_USE_WEBAPP", "").strip().lower() in ("1", "true", "yes")
    )
    markup: dict[str, Any] | None = None
    if resolved_url:
        btn = (
            {"text": "📊 打开交互双云图面板（点击板块/热词下钻）", "web_app": {"url": resolved_url}}
            if webapp_flag
            else {"text": "📊 打开交互双云图面板（点击板块/热词下钻）", "url": resolved_url}
        )
        markup = {"inline_keyboard": [[btn]]}
    return png_bytes, caption, markup
