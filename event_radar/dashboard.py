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
from event_radar.models import L0Event, L1Fact, now_utc8_iso
from event_radar.quotes import load_macro_quotes_snapshot, load_price_history_snapshot
from event_radar.sentiment import compute_market_sentiment, load_sentiment_rules
from event_radar.sessions import build_session_window_spec, filter_pairs_for_window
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
) -> dict[str, Any]:
    """Generate standalone zero-CDN Dual-Market Cockpit (`docs/index.html`) + lightweight redirect stubs."""
    smap = sector_map or SectorMap.load()
    rules = load_sentiment_rules(rules_path)
    lookback_days = int(rules.get("freshness", {}).get("rolling_lookback_days", 7))
    # Only process up to max_days (default 7) instead of computing unused 30-day snapshots
    display_days = max(1, min(int(max_days), 14))
    all_dates = sorted(store.list_dates("l0"), reverse=True)[:display_days]

    all_pairs: list[tuple[L0Event, L1Fact | None]] = []
    l0_all: list[L0Event] = []
    l1_by_id: dict[str, L1Fact] = {}
    if all_dates:
        earliest = (date.fromisoformat(all_dates[-1]) - timedelta(days=lookback_days + 2)).isoformat()
        latest = all_dates[0]
        l0_all = list(store.iter_l0(date_from=earliest, date_to=latest))
        l1_by_id = {f.event_id: f for f in store.iter_l1(date_from=earliest, date_to=latest)}
        all_pairs = [(ev, l1_by_id.get(ev.event_id)) for ev in l0_all]

    raw_quotes = load_macro_quotes_snapshot(store)
    price_history = load_price_history_snapshot(store)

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

    rules_version = str(rules.get("version", "sentiment-v2"))
    latest_rolling_snap = None
    etf_lookup: dict[str, dict[str, Any]] = {}
    win_cache: dict[tuple[str, str], tuple[Any, Any, list[tuple[L0Event, L1Fact | None]]]] = {}

    # Compute sentiment strictly for the rendered dates (latest date all 4 windows; older dates rolling only for speed!)
    for date_idx, date_str in enumerate(all_dates):
        windows_to_build = ("rolling", "pre_open", "session_day", "post_close") if date_idx < 2 else ("rolling",)
        for win in windows_to_build:
            spec = build_session_window_spec(
                date_str=date_str,
                window=win,
                lookback_days=lookback_days,
            )
            win_pairs = filter_pairs_for_window(all_pairs, spec)
            snap = compute_market_sentiment(
                pairs=win_pairs,
                date_str=date_str,
                window=win,
                rules_path=rules_path,
                sector_map=smap,
                as_of_utc8=spec.as_of_utc8,
                apply_decay=spec.apply_decay,
                target_session_label=spec.target_session_label,
            )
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
    dual_market_by_date: dict[str, dict[str, Any]] = {}
    briefing_by_date: dict[str, dict[str, Any]] = {}
    clouds_by_date: dict[str, dict[str, Any]] = {}

    for date_idx, date_str in enumerate(all_dates):
        dm_win_map: dict[str, Any] = {}
        br_win_map: dict[str, Any] = {}
        cl_win_map: dict[str, Any] = {}
        cached_polish = load_cached_daily_brief(store, date_str)
        windows_to_build = ("rolling", "pre_open", "session_day", "post_close") if date_idx < 2 else ("rolling",)
        for win in windows_to_build:
            cached = win_cache.get((date_str, win))
            if cached is None:
                continue
            spec, snap, win_pairs = cached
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
            word_cloud = build_topic_word_cloud(win_pairs, target_date=date_str, max_words=36)
            for w_item in word_cloud:
                for eid in w_item.get("eids") or []:
                    ev_obj = l0_lookup.get(eid)
                    f_obj = l1_by_id.get(eid)
                    if ev_obj is not None and f_obj is not None:
                        _intern_pair_into_pool(events_pool, ev_obj, f_obj)

            cloud_obj = build_sector_cloud_data(dm_full)
            cloud_obj["words"] = word_cloud
            cl_win_map[win] = cloud_obj

            br_win_map[win] = build_plain_briefing(
                dual_market=dm_full,
                snapshot=snap,
                quotes=raw_quotes,
                impact_report=impact_full if date_idx == 0 else None,
                date_str=date_str,
                window=win,
                word_cloud=word_cloud,
                cached_polish=cached_polish,
            )
            dm_win_map[win] = _compact_dual_market_payload(
                dm_full,
                events_pool,
                max_events=min(8, max_events_per_sector),
            )
        dual_market_by_date[date_str] = dm_win_map
        briefing_by_date[date_str] = br_win_map
        clouds_by_date[date_str] = cl_win_map

    # Empty-archive graceful fallback
    if not dual_market_by_date:
        today_str = now_utc8_iso()[:10]
        spec = build_session_window_spec(date_str=today_str, window="rolling", lookback_days=lookback_days)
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
        briefing_by_date[today_str] = {
            "rolling": build_plain_briefing(
                dual_market=empty_dm,
                snapshot=empty_snap,
                quotes=raw_quotes,
                impact_report=None,
                date_str=today_str,
                window="rolling",
            )
        }

    # Structured signals panel from recent 4 days
    recent_pairs_struct = [
        (ev, fact)
        for ev, fact in all_pairs
        if not all_dates or ev.date_shard() >= (date.fromisoformat(all_dates[0]) - timedelta(days=4)).isoformat()
    ]
    structured_panel = build_structured_signals_panel(recent_pairs_struct)

    generated_at = now_utc8_iso()
    payload = {
        "generated_at": generated_at,
        "rules_version": rules_version,
        "dates": all_dates,
        "pool": events_pool,
        "briefing": briefing_by_date,
        "clouds": clouds_by_date,
        "structured": structured_panel,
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
