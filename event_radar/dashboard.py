"""Zero-LLM standalone interactive Dual-Market Cockpit with 10-second Plain Briefing & Dual Cloud UI.

Generates the primary homepage (`docs/index.html` & `views/index.html`) plus lightweight ~450-byte
redirect stubs (`docs/dashboard.html` & `views/dashboard.html`) to preserve legacy links while
cutting repository bloat by >95%:

1. Top bar: Unified navigation + Beginner/Pro toggle (`🎓 小白白话` / `🧠 专业投研`) +
   Color convention toggle (`🔴 红涨绿跌` default / `🟢 绿涨红跌`) + Light/Dark theme toggle.
2. Screen 1 Hero: 10-Second Plain-Language Market Briefing (CN/US 5-tier Weather + One-Sentence
   Conclusion — live rule synthesis or today's cached morning/evening LLM-polished brief + 3 Quick
   Takeaway capsules: Hottest Mainline / Top Risk / Biggest News-vs-Price Divergence).
3. Screen 1 Visuals: Dual Interactive Cloud Canvas (zero-CDN pure JS Squarified Treemap Heatmap for
   CN 31 SW sectors & US core sectors + Interactive Topic/Catalyst Word Cloud with click-to-filter).
4. Global Macro Pulse Strip (with beginner plain-Chinese tooltips) + Structured Signals & 7-Day
   Calendar panel (`struct-v1`).
5. Deep Dual-Market Split (CN A-Share vs US/Global), Cross-Market Supply-Chain Shock Radar, and
   Collapsible Zero-LLM PIT Verification Lab.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from event_radar.briefing import (
    PLAIN_GLOSSARY,
    SECTOR_PLAIN_NAMES,
    US_SECTOR_PLAIN_NAMES,
    build_plain_briefing,
    build_sector_cloud_data,
    build_structured_signals_panel,
    build_topic_word_cloud,
    load_cached_daily_brief,
)
from event_radar.config import SectorMap
from event_radar.dual_market import build_dual_market_summary
from event_radar.impact import build_market_impact_report
from event_radar.macro_rotation import build_macro_sector_signals
from event_radar.models import L0Event, L1Fact, now_utc8, now_utc8_iso, parse_iso_utc8
from event_radar.quotes import load_macro_quotes_snapshot, load_price_history_snapshot
from event_radar.sentiment import (
    compute_market_sentiment,
    compute_sector_heat_baselines,
    load_sentiment_rules,
)
from event_radar.sessions import (
    build_continuous_checkpoint_spec,
    filter_pairs_for_window,
    resolve_continuous_lookback_days,
)
from event_radar.storage import JsonlArchiveStore
from event_radar.templates import load_template as _load_template

_REDIRECT_STUB_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta http-equiv="refresh" content="0;url=./index.html" />
  <title>Event Radar · 跳转至首页</title>
  <script>
    (function () {
      var target = "./index.html" + (window.location.search || "") + (window.location.hash || "");
      window.location.replace(target);
    })();
  </script>
</head>
<body>
  <p>正在跳转至 <a href="./index.html">Event Radar 双市场总览首页</a>…</p>
</body>
</html>
"""

_DASHBOARD_HTML_TEMPLATE = _load_template("dashboard.html")

_POL_CODE = {"positive": "p", "negative": "n", "mixed": "m", "neutral": "u"}


def _build_dashboard_sector_sparks(
    pairs: list[tuple[L0Event, L1Fact | None]],
    price_history: dict[str, list[dict[str, Any]]],
    sector_map: SectorMap,
) -> dict[str, dict[str, Any]]:
    """Build compact 60-day K-line sparklines + excess meta + PIT event dots for CN 31 SW & US sectors."""
    from event_radar.dual_market import (
        _US_GLOBAL_ANCHOR_RE,
        US_SECTOR_SPECS,
        _match_us_keyword,
    )
    from event_radar.path_tracker import build_sparkline_with_meta
    from event_radar.provenance import (
        is_non_financial_local_incident,
        is_non_market_entertainment_noise,
        is_routine_it_patch_or_recovery,
    )
    from event_radar.sentiment import MACRO_FALLBACK_SECTOR, _resolve_sentiment_sectors

    sec_day_best: dict[str, dict[str, dict[str, Any]]] = {}

    def _record_dot(
        bucket_key: str,
        ev_d: str,
        pol: str,
        summ: str,
        url: str,
        rank: float,
    ) -> None:
        by_day = sec_day_best.setdefault(bucket_key, {})
        cur = by_day.get(ev_d)
        if cur is None:
            by_day[ev_d] = {
                "d": ev_d,
                "p": pol,
                "s": summ,
                "u": url,
                "c": 1,
                "pos": 1 if pol == "p" else 0,
                "neg": 1 if pol == "n" else 0,
                "_rank": rank,
            }
        else:
            cur["c"] += 1
            if pol == "p":
                cur["pos"] += 1
            elif pol == "n":
                cur["neg"] += 1
            if rank > cur["_rank"]:
                cur["_rank"] = rank
                cur["p"] = pol
                cur["s"] = summ
                cur["u"] = url

    seen_ids: set[str] = set()
    for ev, fact in pairs:
        if fact is None or fact.is_noise or ev.event_id in seen_ids:
            continue
        seen_ids.add(ev.event_id)
        ev_d = str(ev.captured_at or "")[:10]
        if len(ev_d) != 10:
            continue
        blob = f"{fact.fact_summary} {ev.title} {ev.snippet}"
        if (
            is_non_market_entertainment_noise(blob)
            or is_non_financial_local_incident(blob)
            or is_routine_it_patch_or_recovery(blob)
        ):
            continue
        rank = 10.0
        if fact.is_unexpected:
            rank += 6.0
        if fact.confirmation_level == "official":
            rank += 5.0
        if fact.impact_scope == "macro":
            rank += 4.0
        elif fact.impact_scope == "industry":
            rank += 3.0
        elif fact.impact_scope == "company":
            rank -= 5.0
        if fact.event_type in ("earnings_surprise", "major_order", "policy_macro", "industry_supply", "risk_negative"):
            rank += 3.0

        pol = _POL_CODE.get(fact.fact_polarity or "neutral", "u")
        summ = (fact.fact_summary or ev.title).strip()[:76]

        for sec in _resolve_sentiment_sectors(ev, fact, sector_map):
            if sec and sec != MACRO_FALLBACK_SECTOR:
                _record_dot(sec, ev_d, pol, summ, ev.url, rank)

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
                for _, sid in scored_us[:2]:
                    _record_dot(sid, ev_d, pol, summ, ev.url, rank)

    def _finalize_dots(bucket_key: str) -> list[dict[str, Any]]:
        by_day = sec_day_best.get(bucket_key) or {}
        ordered = sorted(by_day.values(), key=lambda x: x["d"])[-18:]
        out_dots: list[dict[str, Any]] = []
        for item in ordered:
            p_final = "m" if (item["pos"] > 0 and item["neg"] > 0) else item["p"]
            out_dots.append(
                {
                    "d": item["d"],
                    "p": p_final,
                    "s": item["s"],
                    "u": item["u"],
                    "c": item["c"],
                }
            )
        return out_dots

    sparks: dict[str, dict[str, Any]] = {}
    for sec_name, sec_def in sector_map.by_name.items():
        bars, meta = build_sparkline_with_meta(
            price_history,
            etf_symbol=sec_def.etf_symbol,
            max_points=60,
        )
        if len(bars) >= 2:
            sparks[sec_name] = {
                "bars": bars,
                "meta": meta,
                "dots": _finalize_dots(sec_name),
            }

    for spec in US_SECTOR_SPECS:
        sid = str(spec["id"])
        bars, meta = build_sparkline_with_meta(
            price_history,
            quote_key=str(spec.get("etf_key", "")),
            max_points=60,
        )
        if len(bars) < 2 and spec.get("etf_fallback"):
            bars, meta = build_sparkline_with_meta(
                price_history,
                quote_key=str(spec.get("etf_fallback", "")),
                max_points=60,
            )
        if len(bars) >= 2:
            sparks[sid] = {
                "bars": bars,
                "meta": meta,
                "dots": _finalize_dots(sid),
            }
    return sparks


def _pool_add_event(pool: dict[str, dict[str, Any]], ev_dict: dict[str, Any]) -> str:
    """Intern a compact event entry into the shared events_pool and return its event_id."""
    eid = str(ev_dict.get("event_id") or "")
    if not eid:
        return ""
    if eid not in pool:
        cap = str(ev_dict.get("captured_at") or "")
        compact: dict[str, Any] = {
            "s": str(ev_dict.get("summary") or ev_dict.get("title") or "")[:110],
            "u": str(ev_dict.get("url") or "#"),
            "p": _POL_CODE.get(str(ev_dict.get("fact_polarity") or "neutral"), "u"),
            "t": cap[5:16].replace("T", " ") if len(cap) >= 16 else cap,
            "r": str(ev_dict.get("source_tier_label") or ev_dict.get("source") or ""),
        }
        if ev_dict.get("is_unexpected"):
            compact["x"] = 1
        knums = ev_dict.get("key_numbers") or []
        if knums:
            compact["k"] = [str(x) for x in knums[:2]]
        pub = str(ev_dict.get("origin_publisher") or "").strip()
        if pub:
            compact["o"] = pub[:24]
        scnt = int(ev_dict.get("source_count") or 1)
        if scnt > 1:
            compact["c"] = scnt
        pool[eid] = compact
    return eid


def _compact_dual_market_payload(
    dm: dict[str, Any],
    pool: dict[str, dict[str, Any]],
    max_events: int = 8,
) -> dict[str, Any]:
    """Replace repeated nested event dicts inside dual_market with compact event_id lists."""
    def _shrink_box(box: dict[str, Any]) -> dict[str, Any]:
        eids = [
            eid
            for ev in (box.get("events") or [])[:max_events]
            if (eid := _pool_add_event(pool, ev))
        ]
        out = {k: v for k, v in box.items() if k != "events"}
        out["eids"] = eids
        return out

    res: dict[str, Any] = {
        "global_macro": _shrink_box(dm.get("global_macro") or {}),
        "cn_macro": _shrink_box(dm.get("cn_macro") or {}),
        "us_macro": _shrink_box(dm.get("us_macro") or {}),
    }

    cn_m = dm.get("cn_market") or {}
    groups_out = []
    for g in cn_m.get("groups") or []:
        secs_out = [_shrink_box(s) for s in (g.get("sectors") or [])]
        groups_out.append({**g, "sectors": secs_out})
    res["cn_market"] = {**cn_m, "groups": groups_out}

    us_m = dm.get("us_market") or {}
    res["us_market"] = {**us_m, "sectors": [_shrink_box(s) for s in (us_m.get("sectors") or [])]}
    return res


def _compact_macro_signals(
    ms: dict[str, Any],
    pool: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Intern macro super-sector top_events into shared events_pool to keep dashboard HTML compact."""
    rows_out: list[dict[str, Any]] = []
    for row in ms.get("super_sectors") or []:
        compact_evs: list[dict[str, Any]] = []
        for ev in row.get("top_events") or []:
            eid = str(ev.get("event_id") or "")
            if eid:
                if eid not in pool:
                    cap = str(ev.get("captured_at") or "")
                    pool[eid] = {
                        "s": str(ev.get("summary") or "")[:110],
                        "u": str(ev.get("url") or "#"),
                        "p": _POL_CODE.get(str(ev.get("polarity") or "neutral"), "u"),
                        "t": cap[5:16].replace("T", " ") if len(cap) >= 16 else cap,
                        "r": "",
                    }
                compact_evs.append(
                    {
                        "eid": eid,
                        "sec": str(ev.get("sector") or ""),
                        "f": 1 if ev.get("fresh") else 0,
                        "imp": ev.get("impact", 0.0),
                    }
                )
            else:
                compact_evs.append(ev)
        rows_out.append({**row, "top_events": compact_evs})
    return {**ms, "super_sectors": rows_out}


def _intern_pair_into_pool(pool: dict[str, dict[str, Any]], ev: L0Event, fact: L1Fact) -> None:
    if ev.event_id in pool:
        return
    from event_radar.provenance import (
        classify_source_tier,
        extract_origin_publisher,
        source_tier_label,
    )

    cap = str(ev.captured_at or "")
    compact: dict[str, Any] = {
        "s": (fact.fact_summary or ev.title).strip()[:110],
        "u": ev.url,
        "p": _POL_CODE.get(fact.fact_polarity or "neutral", "u"),
        "t": cap[5:16].replace("T", " ") if len(cap) >= 16 else cap,
        "r": source_tier_label(classify_source_tier(ev.source)),
    }
    if fact.is_unexpected:
        compact["x"] = 1
    if fact.key_numbers:
        compact["k"] = [str(x) for x in fact.key_numbers[:2]]
    pub = extract_origin_publisher(ev.source, ev.title)
    if pub:
        compact["o"] = pub[:24]
    pool[ev.event_id] = compact


def build_html_dashboard(
    store: JsonlArchiveStore,
    sector_map: SectorMap | None = None,
    rules_path: Path | None = None,
    max_days: int = 7,
    max_events_per_sector: int = 10,
    outlook_context_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate standalone zero-CDN Dual-Market Cockpit (`docs/index.html`) + lightweight redirect stubs."""
    smap = sector_map or SectorMap.load()
    rules = load_sentiment_rules(rules_path)
    lookback_days = resolve_continuous_lookback_days(rules)
    # Only process up to max_days (default 7) instead of computing unused 30-day snapshots
    display_days = max(1, min(int(max_days), 14))
    all_dates = sorted(store.list_dates("l0"), reverse=True)[:display_days]

    all_pairs: list[tuple[L0Event, L1Fact | None]] = []
    baseline_pairs: list[tuple[L0Event, L1Fact | None]] = []
    l0_all: list[L0Event] = []
    l1_by_id: dict[str, L1Fact] = {}
    if all_dates:
        earliest = (date.fromisoformat(all_dates[-1]) - timedelta(days=lookback_days + 2)).isoformat()
        latest = all_dates[0]
        baseline_earliest = min(
            earliest,
            (date.fromisoformat(latest) - timedelta(days=34)).isoformat(),
        )
        l0_base = list(store.iter_l0(date_from=baseline_earliest, date_to=latest))
        l1_base_by_id = {f.event_id: f for f in store.iter_l1(date_from=baseline_earliest, date_to=latest)}
        baseline_pairs = [(ev, l1_base_by_id.get(ev.event_id)) for ev in l0_base]
        l0_all = [ev for ev in l0_base if ev.date_shard() >= earliest]
        l1_by_id = l1_base_by_id
        all_pairs = [(ev, l1_by_id.get(ev.event_id)) for ev in l0_all]

    raw_quotes = load_macro_quotes_snapshot(store)
    price_history = load_price_history_snapshot(store)
    sector_sparks = _build_dashboard_sector_sparks(baseline_pairs, price_history, smap)

    chain_cfgs: list[dict[str, Any]] = []
    sector_chains: dict[str, list[dict[str, str]]] = {}
    featured_chains: list[dict[str, str]] = []
    try:
        from event_radar.chain_pages import _CATEGORY_ORDER, _CHAIN_DISPLAY_ORDER
        from event_radar.path_tracker import discover_tracker_rule_files, load_tracker_rules

        chain_cfgs = [load_tracker_rules(p) for p in discover_tracker_rule_files()]
        chain_cfgs.sort(
            key=lambda c: (
                _CATEGORY_ORDER.get(str(c.get("category_id", "")), 99),
                _CHAIN_DISPLAY_ORDER.get(str(c.get("id", "")), 99),
                str(c.get("id", "")),
            )
        )
        for cfg in chain_cfgs:
            cid = str(cfg.get("id", ""))
            if not cid:
                continue
            ref = {
                "id": cid,
                "icon": str(cfg.get("icon", "🧬")),
                "short_name": str(cfg.get("short_name", cid)),
                "category": str(cfg.get("category", cfg.get("commodity_group", "专题产业链"))),
            }
            featured_chains.append(ref)
            for sec_name in cfg.get("parent_sectors", []):
                sector_chains.setdefault(str(sec_name), []).append(ref)
    except Exception:
        chain_cfgs = []
        sector_chains = {}
        featured_chains = []

    live_now_utc8 = now_utc8()
    latest_cap_by_date: dict[str, Any] = {}
    for ev in l0_all:
        cap_dt = parse_iso_utc8(ev.captured_at)
        d_key = cap_dt.strftime("%Y-%m-%d")
        prev_dt = latest_cap_by_date.get(d_key)
        if prev_dt is None or cap_dt > prev_dt:
            latest_cap_by_date[d_key] = cap_dt

    rules_version = str(rules.get("version", "sentiment-v2"))
    latest_rolling_snap = None
    etf_lookup: dict[str, dict[str, Any]] = {}
    win_cache: dict[tuple[str, str], tuple[Any, Any, list[tuple[L0Event, L1Fact | None]]]] = {}

    # Compute continuous-decay checkpoints (no hard midnight/session cutoff; latest date anchored to live clock)
    # Deduplicate identical live intraday checkpoints (e.g. rolling == session_day == post_close before 15:00)
    from dataclasses import replace as _dc_replace

    snap_memo: dict[tuple[str, int, str, str], Any] = {}
    for date_idx, date_str in enumerate(all_dates):
        windows_to_build = ("rolling", "pre_open", "session_day", "post_close") if date_idx == 0 else ("rolling",)
        for win in windows_to_build:
            spec = build_continuous_checkpoint_spec(
                date_str=date_str,
                checkpoint=win,
                lookback_days=lookback_days,
                live_now_utc8=live_now_utc8 if date_idx == 0 else None,
                latest_captured_utc8=latest_cap_by_date.get(date_str),
            )
            win_pairs = filter_pairs_for_window(all_pairs, spec)
            memo_key = (
                spec.as_of_utc8.isoformat(),
                len(win_pairs),
                win_pairs[0][0].event_id if win_pairs else "",
                win_pairs[-1][0].event_id if win_pairs else "",
            )
            base_snap = snap_memo.get(memo_key)
            if base_snap is not None:
                snap = _dc_replace(
                    base_snap,
                    date=date_str,
                    window=win,
                    target_session_label=spec.target_session_label,
                )
            else:
                snap = compute_market_sentiment(
                    pairs=win_pairs,
                    date_str=date_str,
                    window=win,
                    rules_path=rules_path,
                    sector_map=smap,
                    as_of_utc8=spec.as_of_utc8,
                    apply_decay=spec.apply_decay,
                    target_session_label=spec.target_session_label,
                    price_history=price_history,
                    quotes=raw_quotes,
                )
                snap_memo[memo_key] = snap
            if date_idx == 0 and win == "rolling":
                latest_rolling_snap = snap
            rules_version = snap.rules_version
            win_cache[(date_str, win)] = (spec, snap, win_pairs)

    impact_full: dict[str, Any] = {}
    impact_payload: dict[str, Any] = {}
    if latest_rolling_snap is not None:
        impact_full = build_market_impact_report(
            store=store,
            snapshot=latest_rolling_snap,
            quotes=raw_quotes,
            price_history=price_history,
            sector_map=smap,
            l0_events=l0_all,
            l1_facts=l1_by_id,
            max_shocks=16,
            max_cases=20,
        )
        for r in impact_full.get("sector_alignment", []):
            row_item: dict[str, Any] = {
                "symbol": r.get("etf_symbol", ""),
                "name": r.get("etf_name", ""),
                "is_proxy": bool(r.get("etf_is_proxy", False)),
                "price": r.get("etf_price"),
                "change_1d_pct": r.get("etf_change_1d_pct"),
                "change_5d_pct": r.get("etf_change_5d_pct"),
            }
            if r.get("ref_etf"):
                row_item["ref_etf"] = r["ref_etf"]
            etf_lookup[str(r["sector"])] = row_item
        impact_payload = {
            "market_pulse": impact_full.get("market_pulse", {}),
            "top_shocks": impact_full.get("top_shocks", [])[:8],
            "pit_impact_stats": {
                k: v for k, v in (impact_full.get("pit_impact_stats") or {}).items() if k != "cases"
            },
        }

    events_pool: dict[str, dict[str, Any]] = {}
    l0_lookup = {ev.event_id: ev for ev in l0_all}
    l2_all = list(store.iter_l2())
    dual_market_by_date: dict[str, dict[str, Any]] = {}
    briefing_by_date: dict[str, dict[str, Any]] = {}
    clouds_by_date: dict[str, dict[str, Any]] = {}
    macro_signals_by_date: dict[str, dict[str, Any]] = {}

    from event_radar.outlook_page import parse_upcoming_calendar_entries

    upcoming_cal_items = parse_upcoming_calendar_entries(all_pairs, max_items=6).get("items") or []

    for date_idx, date_str in enumerate(all_dates):
        dm_win_map: dict[str, Any] = {}
        br_win_map: dict[str, Any] = {}
        cl_win_map: dict[str, Any] = {}
        ms_win_map: dict[str, Any] = {}
        cached_polish = load_cached_daily_brief(store, date_str)
        rolling_entry = win_cache.get((date_str, "rolling"))
        day_as_of = rolling_entry[0].as_of_utc8 if rolling_entry is not None else None
        day_baselines = compute_sector_heat_baselines(
            baseline_pairs,
            target_date=date_str,
            sector_map=smap,
            as_of_utc8=day_as_of,
        )
        dm_memo: dict[tuple[str, int, str, str], tuple[dict[str, Any], list[dict[str, Any]]]] = {}
        windows_to_build = ("rolling", "pre_open", "session_day", "post_close") if date_idx == 0 else ("rolling",)
        for win in windows_to_build:
            cached = win_cache.get((date_str, win))
            if cached is None:
                continue
            spec, snap, win_pairs = cached
            d_key = (
                spec.as_of_utc8.isoformat(),
                len(win_pairs),
                win_pairs[0][0].event_id if win_pairs else "",
                win_pairs[-1][0].event_id if win_pairs else "",
            )
            cached_dm = dm_memo.get(d_key)
            if cached_dm is not None:
                dm_full, word_cloud = cached_dm
            else:
                dm_full = build_dual_market_summary(
                    pairs=win_pairs,
                    cn_snapshot=snap,
                    quotes=raw_quotes,
                    price_history=price_history,
                    etf_lookup=etf_lookup,
                    chain_cfgs=chain_cfgs,
                    as_of_utc8=spec.as_of_utc8,
                    apply_decay=spec.apply_decay,
                    rules_path=rules_path,
                )
                word_cloud = build_topic_word_cloud(
                    win_pairs,
                    target_date=date_str,
                    as_of_utc8=spec.as_of_utc8,
                    max_words=36,
                )
                dm_memo[d_key] = (dm_full, word_cloud)
            for w_item in word_cloud:
                for eid in w_item.get("eids") or []:
                    ev_obj = l0_lookup.get(eid)
                    f_obj = l1_by_id.get(eid)
                    if ev_obj is not None and f_obj is not None:
                        _intern_pair_into_pool(events_pool, ev_obj, f_obj)

            cloud_obj = build_sector_cloud_data(dm_full, heat_baselines=day_baselines)
            cloud_obj["words"] = word_cloud
            cl_win_map[win] = cloud_obj

            ms_full = build_macro_sector_signals(
                dual_market=dm_full,
                quotes=raw_quotes,
                price_history=price_history,
                heat_baselines=day_baselines,
                l2_records=l2_all,
                chain_cfgs=chain_cfgs,
                sector_map=smap,
                date_str=date_str,
            )
            br_win_map[win] = build_plain_briefing(
                dual_market=dm_full,
                snapshot=snap,
                quotes=raw_quotes,
                impact_report=impact_full if date_idx == 0 else None,
                date_str=date_str,
                window=win,
                word_cloud=word_cloud,
                cached_polish=cached_polish,
                macro_signals=ms_full,
                calendar_entries=upcoming_cal_items if date_idx == 0 else None,
                as_of_utc8=spec.as_of_utc8,
            )
            dm_win_map[win] = _compact_dual_market_payload(
                dm_full,
                events_pool,
                max_events=min(8, max_events_per_sector),
            )
            if outlook_context_out is not None and date_idx == 0 and win == "rolling":
                outlook_context_out.update(
                    {
                        "latest_date": date_str,
                        "as_of_utc8": spec.as_of_utc8,
                        "quotes": raw_quotes,
                        "price_history": price_history,
                        "briefing": br_win_map[win],
                        "macro_signals": ms_full,
                        "recent_pairs": all_pairs,
                        "policy_pairs": baseline_pairs,
                    }
                )
            ms_win_map[win] = _compact_macro_signals(ms_full, events_pool)
        dual_market_by_date[date_str] = dm_win_map
        briefing_by_date[date_str] = br_win_map
        clouds_by_date[date_str] = cl_win_map
        macro_signals_by_date[date_str] = ms_win_map

    # Empty-archive graceful fallback
    if not dual_market_by_date:
        today_str = now_utc8_iso()[:10]
        spec = build_continuous_checkpoint_spec(
            date_str=today_str,
            checkpoint="rolling",
            lookback_days=lookback_days,
            live_now_utc8=live_now_utc8,
        )
        empty_snap = compute_market_sentiment(
            pairs=[],
            date_str=today_str,
            window="rolling",
            rules_path=rules_path,
            sector_map=smap,
            as_of_utc8=spec.as_of_utc8,
            apply_decay=False,
            target_session_label=spec.target_session_label,
        )
        empty_dm = build_dual_market_summary(
            pairs=[],
            cn_snapshot=empty_snap,
            quotes=raw_quotes,
            price_history=price_history,
            etf_lookup=etf_lookup,
            chain_cfgs=chain_cfgs,
            as_of_utc8=spec.as_of_utc8,
            apply_decay=False,
            rules_path=rules_path,
        )
        dual_market_by_date[today_str] = {"rolling": _compact_dual_market_payload(empty_dm, events_pool)}
        clouds_by_date[today_str] = {"rolling": {**build_sector_cloud_data(empty_dm), "words": []}}
        empty_ms = build_macro_sector_signals(
            dual_market=empty_dm,
            quotes=raw_quotes,
            price_history=price_history,
            heat_baselines=None,
            l2_records=l2_all,
            chain_cfgs=chain_cfgs,
            sector_map=smap,
            date_str=today_str,
        )
        briefing_by_date[today_str] = {
            "rolling": build_plain_briefing(
                dual_market=empty_dm,
                snapshot=empty_snap,
                quotes=raw_quotes,
                impact_report=None,
                date_str=today_str,
                window="rolling",
                macro_signals=empty_ms,
                calendar_entries=upcoming_cal_items,
                as_of_utc8=live_now_utc8,
            )
        }
        macro_signals_by_date[today_str] = {"rolling": _compact_macro_signals(empty_ms, events_pool)}
        if outlook_context_out is not None:
            outlook_context_out.update(
                {
                    "latest_date": today_str,
                    "as_of_utc8": live_now_utc8,
                    "quotes": raw_quotes,
                    "price_history": price_history,
                    "briefing": briefing_by_date[today_str]["rolling"],
                    "macro_signals": empty_ms,
                    "recent_pairs": [],
                    "policy_pairs": [],
                }
            )

    # Structured signals panel + homepage Policy & Breaking News preview from continuous archive
    from event_radar.news_page import build_homepage_news_preview

    structured_panel = build_structured_signals_panel(all_pairs)
    latest_as_of = (
        win_cache[(all_dates[0], "rolling")][0].as_of_utc8
        if all_dates and (all_dates[0], "rolling") in win_cache
        else live_now_utc8
    )
    news_preview = build_homepage_news_preview(
        baseline_pairs,
        as_of_utc8=latest_as_of,
        max_policy=5,
        max_wire=5,
    )

    from event_radar.ai_judgment import load_cached_ai_judgment
    from event_radar.pre_open_forecast import build_pre_open_forecast

    cached_ai_judgment = load_cached_ai_judgment(store, all_dates[0] if all_dates else None)
    pre_open_fc: dict[str, Any] | None = None
    if price_history and "CSI300" in price_history:
        try:
            pre_open_fc = build_pre_open_forecast(
                store=store,
                as_of_utc8=live_now_utc8,
                price_history=price_history,
                quotes=raw_quotes,
                sector_map=smap,
                precomputed_pairs=baseline_pairs,
                include_oos_backtest=True,
            )
        except Exception:  # noqa: BLE001
            pre_open_fc = None
    if outlook_context_out is not None:
        outlook_context_out["pre_open_forecast"] = pre_open_fc

    # Keep dashboard HTML compact by trimming full 27-sector driver arrays while keeping top/bottom picks & full 7 super-sectors
    fc_for_html: dict[str, Any] | None = None
    if pre_open_fc is not None:
        secs_fc = pre_open_fc.get("sectors") or {}
        fc_for_html = {
            "target_trade_date": pre_open_fc.get("target_trade_date", ""),
            "session_phase": pre_open_fc.get("session_phase", ""),
            "session_badge": pre_open_fc.get("session_badge", ""),
            "calibration_mode": pre_open_fc.get("calibration_mode", ""),
            "china_adr_enabled": bool(pre_open_fc.get("china_adr_enabled", False)),
            "train_days_available": pre_open_fc.get("train_days_available", 0),
            "overnight_us_date": pre_open_fc.get("overnight_us_date", ""),
            "cn_prev_date": pre_open_fc.get("cn_prev_date", ""),
            "summary_zh": pre_open_fc.get("summary_zh", ""),
            "a50_barometer": pre_open_fc.get("a50_barometer"),
            "broad_market": pre_open_fc.get("broad_market"),
            "sectors": {
                "super_sectors": secs_fc.get("super_sectors") or [],
                "top_bullish_super": secs_fc.get("top_bullish_super") or [],
                "top_caution_super": secs_fc.get("top_caution_super") or [],
                "intraday_best_super": secs_fc.get("intraday_best_super") or [],
                "top_bullish_sw": secs_fc.get("top_bullish_sw") or [],
                "top_caution_sw": secs_fc.get("top_caution_sw") or [],
                "intraday_best_sw": secs_fc.get("intraday_best_sw") or [],
                "divergences": secs_fc.get("divergences") or [],
            },
            "oos_scorecard": pre_open_fc.get("oos_scorecard"),
            "live_ledger": pre_open_fc.get("live_ledger"),
            "disclaimer": pre_open_fc.get("disclaimer", ""),
        }

    generated_at = now_utc8_iso()
    payload = {
        "generated_at": generated_at,
        "rules_version": rules_version,
        "dates": all_dates,
        "pool": events_pool,
        "ai_judgment": cached_ai_judgment,
        "pre_open_forecast": fc_for_html,
        "briefing": briefing_by_date,
        "macro_signals": macro_signals_by_date,
        "clouds": clouds_by_date,
        "sparks": sector_sparks,
        "structured": structured_panel,
        "news_preview": news_preview,
        "dual_market": dual_market_by_date,
        "impact": impact_payload,
        "glossary": PLAIN_GLOSSARY,
        "sector_plain": SECTOR_PLAIN_NAMES,
        "us_plain": US_SECTOR_PLAIN_NAMES,
        "sector_chains": sector_chains,
        "featured_chains": featured_chains,
    }
    json_blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html_content = _DASHBOARD_HTML_TEMPLATE.replace("__EVENT_RADAR_DATA__", json_blob)
    meta_content = (
        json.dumps(
            {
                "generated_at": generated_at,
                "rules_version": rules_version,
                "latest_date": all_dates[0] if all_dates else "",
                "dates_included": len(all_dates),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )

    store.guard.assert_clean(html_content, context="dashboard_html")
    store.guard.assert_clean(meta_content, context="dashboard_meta")

    views_index_path = store.data_dir / "views" / "index.html"
    views_html_path = store.data_dir / "views" / "dashboard.html"
    views_meta_path = store.data_dir / "views" / "meta.json"
    views_impact_path = store.data_dir / "views" / "impact.json"
    docs_index_path = store.data_dir / "docs" / "index.html"
    docs_html_path = store.data_dir / "docs" / "dashboard.html"
    docs_meta_path = store.data_dir / "docs" / "meta.json"
    nojekyll_path = store.data_dir / "docs" / ".nojekyll"

    # Write full slimmed cockpit to index.html and lightweight ~450B redirect stubs to dashboard.html
    for target in (views_index_path, docs_index_path):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(html_content, encoding="utf-8")
    for stub_target in (views_html_path, docs_html_path):
        stub_target.parent.mkdir(parents=True, exist_ok=True)
        stub_target.write_text(_REDIRECT_STUB_HTML, encoding="utf-8")
    for target in (views_meta_path, docs_meta_path):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(meta_content, encoding="utf-8")
    if impact_full:
        impact_content = json.dumps(impact_full, ensure_ascii=False, separators=(",", ":")) + "\n"
        store.guard.assert_clean(impact_content, context="impact_json")
        views_impact_path.parent.mkdir(parents=True, exist_ok=True)
        views_impact_path.write_text(impact_content, encoding="utf-8")
    nojekyll_path.write_text("", encoding="utf-8")

    aligned_cnt = int(impact_full.get("pit_impact_stats", {}).get("aligned_count", 0))
    return {
        "views_index": str(views_index_path),
        "views_html": str(views_index_path),
        "views_dashboard": str(views_html_path),
        "pages_index": str(docs_index_path),
        "pages_html": str(docs_index_path),
        "pages_dashboard": str(docs_html_path),
        "views_meta": str(views_meta_path),
        "pages_meta": str(docs_meta_path),
        "dates_included": len(all_dates),
        "latest_date": all_dates[0] if all_dates else "",
        "rules_version": rules_version,
        "pit_aligned_count": aligned_cnt,
        "impact_aligned_count": aligned_cnt,
        "top_shocks_count": len(impact_full.get("top_shocks", [])),
        "pool_events": len(events_pool),
        "html_bytes": len(html_content.encode("utf-8")),
    }
