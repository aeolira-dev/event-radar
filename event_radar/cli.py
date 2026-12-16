"""Pure-stdlib CLI entry point for event-radar."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from event_radar import __version__
from event_radar.config import SectorMap, WatchlistConfig, load_dotenv, load_toml, project_root
from event_radar.digest import render_daily_digest, render_telegram_digest_html
from event_radar.extractor import L1Extractor, LlmConfig, RuleFallbackExtractor
from event_radar.labeling import label_impulse_dataset
from event_radar.models import L0Event, now_utc8, now_utc8_iso
from event_radar.notifier import NotificationDispatcher, NotifierConfig
from event_radar.scoring import (
    VALID_GROUP_BY,
    compute_empirical_decay_curves,
    format_decay_curve_markdown,
    format_replay_markdown,
    run_score_replay,
)
from event_radar.security import SecretLeakGuard
from event_radar.sources import (
    build_source_adapter,
    collect_all_sources,
    load_source_configs,
    offline_fixture_items,
)
from event_radar.storage import JsonlArchiveStore, NotificationStateStore


def _source_llm_priority(source_id: str) -> int:
    """Prioritize A-share filings & 7x24 flashes before overseas/crypto RSS when LLM per-run cap applies."""
    if source_id.startswith("cninfo:"):
        return 0
    if source_id.startswith(("flash:", "tushare:", "deepseek_search:", "sec_edgar:", "rss:fed_", "rss:sec_press")):
        return 1
    if source_id.startswith(
        (
            "rss:nvidia",
            "rss:openai",
            "rss:google_",
            "rss:apple",
            "rss:hkex_",
            "rss:bloomberg_",
        )
    ):
        return 2
    return 3


def run_collect_pipeline(
    data_dir: Path,
    state_dir: Path,
    sources_config: Path | None = None,
    watchlist_file: Path | None = None,
    local_fulltext_dir: Path | None = None,
    dry_run: bool = False,
    offline_fixture: bool = False,
    no_notify: bool = False,
) -> dict[str, Any]:
    """End-to-end collection cycle: fetch -> L0 append -> L1 freeze -> gated notify."""
    guard = SecretLeakGuard()
    store = JsonlArchiveStore(
        data_dir=data_dir,
        guard=guard,
        local_fulltext_dir=local_fulltext_dir,
    )
    state_store = NotificationStateStore(state_dir=state_dir)
    watchlist = WatchlistConfig.load(watchlist_file=watchlist_file)

    if offline_fixture:
        raw_items = offline_fixture_items()
        diagnostics = [
            {
                "source_id": "offline:fixture",
                "source_type": "fixture",
                "status": "ok",
                "items_fetched": len(raw_items),
                "duration_ms": 0,
                "message": "offline fixture mode",
            }
        ]
    else:
        source_configs = load_source_configs(sources_config)
        adapters = [build_source_adapter(cfg) for cfg in source_configs]
        raw_items, diag_objs = collect_all_sources(adapters)
        diagnostics = [d.to_dict() for d in diag_objs]

    captured_at = now_utc8_iso()
    l0_candidates: list[L0Event] = []
    extra_by_id: dict[str, tuple[str, dict[str, Any], str]] = {}
    fulltext_by_id: dict[str, str] = {}

    for raw in raw_items:
        try:
            ev = raw.to_l0_event(captured_at=captured_at)
        except ValueError:
            continue
        l0_candidates.append(ev)
        extra_by_id[ev.event_id] = (raw.extra_text_for_l1, raw.metadata, raw.origin_market_hint)
        if raw.raw_fulltext:
            fulltext_by_id[ev.event_id] = raw.raw_fulltext

    flash_near_dup_skipped = 0
    if l0_candidates and os.environ.get("EVENT_RADAR_FLASH_DEDUPE", "1").strip() not in ("0", "false", "no"):
        from datetime import timedelta

        from event_radar.dedupe import DEFAULT_AGGREGATOR_PREFIXES, filter_flash_near_duplicates

        today = now_utc8()
        recent_from = (today - timedelta(days=1)).strftime("%Y-%m-%d")
        try:
            recent = list(store.iter_l0(date_from=recent_from))
        except (OSError, ValueError):
            recent = []
        l0_candidates, dropped = filter_flash_near_duplicates(
            l0_candidates,
            recent,
            prefixes=DEFAULT_AGGREGATOR_PREFIXES,
        )
        flash_near_dup_skipped = len(dropped)

    written_l0, skipped_l0 = store.append_l0(
        l0_candidates,
        raw_fulltexts=fulltext_by_id if local_fulltext_dir else None,
    )

    # Prioritize domestic A-share announcements/flashes first when allocating per-run LLM budget
    prioritized_l0 = sorted(written_l0, key=lambda e: _source_llm_priority(e.source))

    extractor = L1Extractor()
    batch_inputs = [
        (ev, *extra_by_id.get(ev.event_id, ("", {}, "A_share")))
        for ev in prioritized_l0
    ]
    l1_facts = extractor.extract_batch(batch_inputs)
    event_dates: dict[str, str] = {}
    pairs = []

    for ev, fact in zip(prioritized_l0, l1_facts, strict=True):
        event_dates[ev.event_id] = ev.date_shard()
        pairs.append((ev, fact))

    written_l1, skipped_l1 = store.append_l1(l1_facts, event_dates=event_dates)

    if no_notify:
        notify_summary: dict[str, Any] = {"triggered": 0, "sent": 0, "dedup_skipped": 0, "disabled": True}
    else:
        dispatcher = NotificationDispatcher(state_store=state_store, guard=guard)
        notify_summary = dispatcher.dispatch_events(pairs, watchlist=watchlist, dry_run=dry_run)

    macro_quotes_updated = 0
    price_history_updated = 0
    if not offline_fixture:
        quotes: dict[str, Any] = {}
        try:
            from event_radar.quotes import (
                fetch_macro_quotes,
                fetch_price_history,
                should_refresh_price_history,
                write_macro_quotes_snapshot,
                write_price_history_snapshot,
            )

            quotes = fetch_macro_quotes()
            if quotes:
                write_macro_quotes_snapshot(store=store, quotes=quotes, merge_existing=True)
                macro_quotes_updated = len(quotes)
            hist: dict[str, list[dict[str, Any]]] = {}
            if should_refresh_price_history(store):
                hist = fetch_price_history()
            if hist or quotes:
                write_price_history_snapshot(
                    store=store,
                    history_map=hist,
                    live_quotes=quotes,
                    merge_existing=True,
                )
                price_history_updated = len(hist)
        except Exception:  # noqa: BLE001
            macro_quotes_updated = 0

    return {
        "captured_at": captured_at,
        "sources": diagnostics,
        "raw_items": len(raw_items),
        "l0_written": len(written_l0),
        "l0_dedup_skipped": skipped_l0,
        "l0_flash_near_dup_skipped": flash_near_dup_skipped,
        "l1_written": len(written_l1),
        "l1_dedup_skipped": skipped_l1,
        "llm_enabled": extractor.llm_config.is_enabled,
        "llm_model": extractor.llm_config.model if extractor.llm_config.is_enabled else "rule-fallback-v2",
        "watchlist_configured": watchlist.is_configured,
        "macro_quotes_updated": macro_quotes_updated,
        "price_history_updated": price_history_updated,
        "notifications": notify_summary,
    }


def _cmd_collect(args: argparse.Namespace) -> int:
    summary = run_collect_pipeline(
        data_dir=Path(args.data_dir),
        state_dir=Path(args.state_dir),
        sources_config=Path(args.sources_config) if args.sources_config else None,
        watchlist_file=Path(args.watchlist) if args.watchlist else None,
        local_fulltext_dir=Path(args.local_fulltext_dir) if args.local_fulltext_dir else None,
        dry_run=bool(args.dry_run),
        offline_fixture=bool(args.offline_fixture),
        no_notify=bool(args.no_notify),
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _cmd_extract(args: argparse.Namespace) -> int:
    target_date = args.date or now_utc8().strftime("%Y-%m-%d")
    today_str = now_utc8().strftime("%Y-%m-%d")
    if target_date != today_str and not args.allow_historical:
        print(
            f"[PIT GUARD] Refusing to run L1 extraction on historical date {target_date} "
            f"(today UTC+8 is {today_str}). Pass --allow-historical only if you explicitly accept PIT risk.",
            file=sys.stderr,
        )
        return 2

    store = JsonlArchiveStore(data_dir=Path(args.data_dir))
    l0_events = list(store.iter_l0(date_from=target_date, date_to=target_date))
    existing_l1_ids = {f.event_id for f in store.iter_l1(date_from=target_date, date_to=target_date)}

    extractor = L1Extractor(fallback=RuleFallbackExtractor())
    new_facts = []
    event_dates: dict[str, str] = {}
    for ev in l0_events:
        if ev.event_id in existing_l1_ids:
            continue
        fact = extractor.extract_one(ev)
        new_facts.append(fact)
        event_dates[ev.event_id] = ev.date_shard()

    written, skipped = store.append_l1(new_facts, event_dates=event_dates)
    print(
        json.dumps(
            {
                "date": target_date,
                "l0_total": len(l0_events),
                "l1_written": len(written),
                "l1_skipped": skipped,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_digest(args: argparse.Namespace) -> int:
    store = JsonlArchiveStore(data_dir=Path(args.data_dir))
    target_date = args.date or now_utc8().strftime("%Y-%m-%d")

    if bool(getattr(args, "refresh_quotes", False)):
        _maybe_refresh_quotes(store=store, force_history=True)

    if not bool(getattr(args, "no_polish", False)):
        from event_radar.digest import maybe_polish_daily_brief

        polished = maybe_polish_daily_brief(
            store=store,
            date_str=args.date,
            window=args.window,
        )
        if bool(getattr(args, "polish_only", False)):
            print(
                json.dumps(
                    {
                        "date": target_date,
                        "window": args.window,
                        "polished": bool(polished),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
    elif bool(getattr(args, "polish_only", False)):
        print(
            json.dumps(
                {"date": target_date, "window": args.window, "polished": False},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    markdown, stats = render_daily_digest(
        store=store,
        date_str=args.date,
        window=args.window,
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(markdown, encoding="utf-8")

    if args.notify:
        state_dir_raw = getattr(args, "state_dir", None)
        state_store = NotificationStateStore(Path(state_dir_raw)) if state_dir_raw else None
        force_notify = bool(getattr(args, "force_notify", False))
        if (
            state_store is not None
            and not bool(args.dry_run)
            and not force_notify
            and state_store.is_digest_sent(target_date, args.window)
        ):
            print(
                json.dumps(
                    {
                        "stats": stats,
                        "notify": {
                            "sent": False,
                            "skipped_duplicate_digest": True,
                            "date": target_date,
                            "window": args.window,
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                file=sys.stderr,
            )
            print(markdown, end="")
            return 0

        from event_radar.digest import render_telegram_sentiment_photo

        photo_png, photo_caption, photo_markup = render_telegram_sentiment_photo(
            store=store,
            date_str=args.date,
            window=args.window,
        )
        tg_pages, tg_stats, tg_markup = render_telegram_digest_html(
            store=store,
            date_str=args.date,
            window=args.window,
            include_sentiment_block=(photo_png is None),
        )
        # If the photo message already displays the dashboard button, keep only daily/sector links on follow-up text
        text_markup = tg_markup
        if photo_png is not None and photo_markup and tg_markup and len(tg_markup.get("inline_keyboard", [])) > 1:
            text_markup = {"inline_keyboard": tg_markup["inline_keyboard"][1:]}

        dispatcher = NotificationDispatcher()
        title = f"Event Radar 简报 ({target_date} · {args.window})"
        notify_res = dispatcher.send_text(
            title=title,
            text=markdown,
            dry_run=bool(args.dry_run),
            telegram_html_pages=tg_pages,
            telegram_reply_markup=text_markup,
            telegram_photo_png=photo_png,
            telegram_photo_caption=photo_caption if photo_png else None,
            telegram_photo_reply_markup=photo_markup if photo_png else None,
        )
        if state_store is not None and notify_res.get("sent"):
            state_store.mark_digest_sent(target_date, args.window)
        print(
            json.dumps({"stats": tg_stats, "notify": notify_res}, ensure_ascii=False, indent=2),
            file=sys.stderr,
        )

    print(markdown, end="")
    return 0


def _cmd_label_impulse(args: argparse.Namespace) -> int:
    store = JsonlArchiveStore(data_dir=Path(args.data_dir))
    sector_map = SectorMap.load(Path(args.sector_map) if args.sector_map else None)
    from_ph = bool(getattr(args, "from_price_history", False))
    market_path = Path(args.market_data) if args.market_data else None
    if not from_ph and market_path is None:
        print(
            "Error: provide either --market-data <path> or --from-price-history",
            file=sys.stderr,
        )
        return 2
    records, stats = label_impulse_dataset(
        store=store,
        market_path=market_path,
        sector_map=sector_map,
        sector_filter=args.sector,
        date_from=args.date_from,
        date_to=args.date_to,
        use_adjusted=bool(args.use_adjusted),
        write_l2=bool(args.write_l2),
        from_price_history=from_ph,
        include_us=not bool(getattr(args, "no_us", False)),
        benchmark=str(getattr(args, "benchmark", None) or "CSI300"),
        us_benchmark=str(getattr(args, "us_benchmark", None) or "US_SPY"),
    )
    if args.format == "json":
        print(
            json.dumps(
                {"stats": stats, "records": [r.to_dict() for r in records]},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


def _cmd_score_replay(args: argparse.Namespace) -> int:
    store = JsonlArchiveStore(data_dir=Path(args.data_dir))
    report = run_score_replay(
        store=store,
        rules_path=Path(args.rules) if args.rules else None,
        group_by=args.group_by,
        sector_filter=args.sector,
        model_version_filter=args.model_version,
        date_from=args.date_from,
        date_to=args.date_to,
        min_score=args.min_score,
        benchmark=getattr(args, "benchmark", None),
        market_filter=getattr(args, "market", None),
        max_pre_5d_pct=getattr(args, "max_pre_5d", None),
    )
    decay_curves: dict[str, Any] | None = None
    if bool(getattr(args, "decay_curve", False)):
        decay_curves = compute_empirical_decay_curves(
            store=store,
            benchmark=getattr(args, "benchmark", None),
            market_filter=getattr(args, "market", None),
            date_from=args.date_from,
            date_to=args.date_to,
        )
        report["decay_curves"] = decay_curves

    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_replay_markdown(report), end="")
        if decay_curves is not None:
            print("\n" + format_decay_curve_markdown(decay_curves), end="")
    return 0


def _cmd_export_factors(args: argparse.Namespace) -> int:
    from event_radar.factors import (
        SECTOR_FACTOR_COLUMNS,
        STOCK_FACTOR_COLUMNS,
        build_quant_factor_panels,
        write_factor_table,
    )

    store = JsonlArchiveStore(data_dir=Path(args.data_dir))
    sector_map = SectorMap.load(Path(args.sector_map) if args.sector_map else None)
    panels = build_quant_factor_panels(
        store=store,
        date_from=args.date_from,
        date_to=args.date_to,
        cutoff=str(args.cutoff or "pre_open"),
        rules_path=Path(args.rules) if args.rules else None,
        sector_map=sector_map,
        include_backfill=not bool(getattr(args, "no_backfill", False)),
    )
    out_dir = Path(args.out_dir)
    fmt = str(args.format or "csv").strip().lower()
    gran = str(args.granularity or "both").strip().lower()
    written_files: dict[str, str] = {}

    if gran in ("both", "sector"):
        sec_path = out_dir / f"sector_factors.{fmt}"
        write_factor_table(panels["sector_rows"], SECTOR_FACTOR_COLUMNS, sec_path, fmt=fmt)
        written_files["sector"] = str(sec_path)
    if gran in ("both", "stock"):
        stk_path = out_dir / f"stock_factors.{fmt}"
        write_factor_table(panels["stock_rows"], STOCK_FACTOR_COLUMNS, stk_path, fmt=fmt)
        written_files["stock"] = str(stk_path)

    tdates = panels.get("trade_dates") or []
    summary = {
        "cutoff": panels["cutoff"],
        "format": fmt,
        "granularity": gran,
        "trade_dates_count": len(tdates),
        "date_range": [tdates[0], tdates[-1]] if tdates else [],
        "sector_rows": len(panels["sector_rows"]),
        "stock_rows": len(panels["stock_rows"]),
        "files": written_files,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _cmd_backfill_history(args: argparse.Namespace) -> int:
    from event_radar.backfill import VALID_BACKFILL_SOURCES, run_historical_backfill

    store = JsonlArchiveStore(data_dir=Path(args.data_dir))
    sector_map = SectorMap.load(Path(args.sector_map) if args.sector_map else None)
    raw_sources = str(args.sources or "").strip()
    if not raw_sources:
        selected: list[str] | None = None
    elif raw_sources.lower() == "all":
        selected = list(VALID_BACKFILL_SOURCES)
    else:
        selected = [s.strip() for s in raw_sources.split(",") if s.strip()]

    date_to = args.date_to or now_utc8().strftime("%Y-%m-%d")
    summary = run_historical_backfill(
        store=store,
        date_from=str(args.date_from),
        date_to=str(date_to),
        sources=selected,
        sector_map=sector_map,
        max_pages=int(args.max_pages),
        dry_run=bool(args.dry_run),
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _maybe_refresh_quotes(
    store: JsonlArchiveStore,
    sector_map: SectorMap | None = None,
    *,
    force_history: bool = False,
) -> int:
    quotes: dict[str, Any] = {}
    try:
        from event_radar.quotes import (
            fetch_macro_quotes,
            fetch_price_history,
            should_refresh_price_history,
            write_macro_quotes_snapshot,
            write_price_history_snapshot,
        )

        quotes = fetch_macro_quotes(sector_map=sector_map)
        if quotes:
            write_macro_quotes_snapshot(store=store, quotes=quotes, merge_existing=True)
        hist: dict[str, list[dict[str, Any]]] = {}
        if force_history or should_refresh_price_history(store):
            hist = fetch_price_history()
        if hist or quotes:
            write_price_history_snapshot(
                store=store,
                history_map=hist,
                live_quotes=quotes,
                merge_existing=True,
            )
    except Exception:  # noqa: BLE001
        quotes = {}

    return len(quotes)


def _cmd_build_views(args: argparse.Namespace) -> int:
    from event_radar.views import build_archive_views

    store = JsonlArchiveStore(data_dir=Path(args.data_dir))
    sector_map = SectorMap.load(Path(args.sector_map) if args.sector_map else None)
    refreshed = 0
    if bool(getattr(args, "refresh_quotes", False)):
        refreshed = _maybe_refresh_quotes(store=store, sector_map=sector_map)
    mirror_raw = getattr(args, "api_mirror_dir", None)
    summary = build_archive_views(
        store=store,
        sector_map=sector_map,
        max_items_per_category=int(args.max_items_per_category),
        rebuild_all=bool(getattr(args, "rebuild_all", False)),
        export_api=not bool(getattr(args, "skip_api", False)),
        api_mirror_dir=Path(mirror_raw) if mirror_raw else None,
    )
    if refreshed:
        summary["quotes_refreshed"] = refreshed
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _cmd_export_api(args: argparse.Namespace) -> int:
    from event_radar.api_export import export_static_api_v1

    store = JsonlArchiveStore(data_dir=Path(args.data_dir))
    sector_map = SectorMap.load(Path(args.sector_map) if args.sector_map else None)
    out_roots = [Path(args.out_dir)] if getattr(args, "out_dir", None) else None
    mirror_raw = getattr(args, "mirror_dir", None)
    summary = export_static_api_v1(
        store=store,
        sector_map=sector_map,
        rules_path=Path(args.rules) if getattr(args, "rules", None) else None,
        max_daily_days=int(args.max_daily_days),
        max_event_months=int(args.max_event_months),
        rebuild_all=bool(getattr(args, "rebuild_all", False)),
        out_roots=out_roots,
        mirror_dir=Path(mirror_raw) if mirror_raw else None,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _cmd_build_tracker(args: argparse.Namespace) -> int:
    from event_radar.path_tracker import build_path_tracker

    store = JsonlArchiveStore(data_dir=Path(args.data_dir))
    refreshed = 0
    if bool(getattr(args, "refresh_quotes", False)):
        refreshed = _maybe_refresh_quotes(store=store)
    summary = build_path_tracker(
        store=store,
        rules_path=Path(args.rules) if args.rules else None,
        max_days=int(args.max_days),
    )
    if refreshed:
        summary["quotes_refreshed"] = refreshed
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    from event_radar.mcp_server import resolve_mcp_runtime_config, run_mcp_stdio

    cfg = resolve_mcp_runtime_config(
        data_source=getattr(args, "data_source", None) or os.environ.get("EVENT_RADAR_DATA_SOURCE", "").strip() or None,
        data_dir=args.data_dir,
        state_dir=args.state_dir,
        api_dir=getattr(args, "api_dir", None) or os.environ.get("EVENT_RADAR_API_DIR", "").strip() or None,
        api_base_url=getattr(args, "api_base_url", None) or os.environ.get("EVENT_RADAR_API_BASE_URL", "").strip() or None,
        read_only=bool(getattr(args, "read_only", False)),
        allow_write=not bool(getattr(args, "no_write", False)),
        auto_source=bool(getattr(args, "auto_source", False)),
        plugin_data_dir=os.environ.get("PLUGIN_DATA", "").strip() or None,
    )
    run_mcp_stdio(
        data_dir=cfg["data_dir"],
        state_dir=cfg["state_dir"],
        api_dir=cfg["api_dir"],
        api_base_url=cfg["api_base_url"],
        read_only=cfg["read_only"],
        allow_write=cfg["allow_write"],
    )
    return 0


def _cmd_impact_report(args: argparse.Namespace) -> int:
    from event_radar.impact import build_market_impact_report
    from event_radar.models import now_utc8_iso
    from event_radar.sentiment import compute_market_sentiment

    store = JsonlArchiveStore(data_dir=Path(args.data_dir))
    sector_map = SectorMap.load(Path(args.sector_map) if args.sector_map else None)
    if bool(getattr(args, "refresh_quotes", False)):
        _maybe_refresh_quotes(store=store, sector_map=sector_map)

    dates = store.list_dates("l0")
    target_date = args.date or (dates[-1] if dates else now_utc8_iso()[:10])
    l0_events = list(store.iter_l0())
    l1_facts = {f.event_id: f for f in store.iter_l1()}
    pairs = [(ev, l1_facts.get(ev.event_id)) for ev in l0_events]
    snap = compute_market_sentiment(
        pairs=pairs,
        date_str=target_date,
        window=str(args.window or "rolling"),
        sector_map=sector_map,
    )
    report = build_market_impact_report(
        store=store,
        snapshot=snap,
        sector_map=sector_map,
        l0_events=l0_events,
        l1_facts=l1_facts,
    )
    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        pulse = report.get("market_pulse", {})
        pit = report.get("pit_impact_stats", {})
        ov = pit.get("overall", {})
        lines = [
            f"# Event Radar 市场冲击归因与实证报告 ({target_date} · {args.window})",
            "",
            f"- 市场综合情绪指数: **{report['market_sentiment_index']:+.1f}** (`{report['market_regime']}`)",
            f"- 盘面速览: {pulse.get('attribution_summary_zh', '-')}",
            f"- PIT 实证样本 (strict `L0.captured_at`): **{pit.get('aligned_count', 0)}** 条"
            f"（命中率 **{ov.get('hit_rate_pct') or '-'}%**, 利好T+1均值 **{ov.get('mean_pos_t1_pct') or '-'}%**, "
            f"利空T+1均值 **{ov.get('mean_neg_t1_pct') or '-'}%**）",
            "",
            "## ⚡ 突发冲击 & 产业链穿透 (Top 5)",
        ]
        for sh in report.get("top_shocks", [])[:5]:
            stocks = ", ".join(s["code"] for s in sh.get("a_share_stocks", [])[:3]) or "-"
            role = sh.get("supply_chain_role") or sh.get("shock_label") or sh.get("sector")
            lines.append(
                f"- [{sh['sector']} {sh.get('sector_etf_1d_pct', '-')}%] {sh['summary']} "
                f"| 角色: `{role}` | A股: `{stocks}`"
            )
        print("\n".join(lines))
    return 0


def _cmd_doctor(_args: argparse.Namespace) -> int:
    root = project_root()
    checks: dict[str, Any] = {
        "version": __version__,
        "python": sys.version.split()[0],
        "project_root": str(root),
        "configs": {},
        "env_status": {},
    }

    static_configs = [
        "config/sources.toml",
        "rules/sector_etf_map.toml",
        "rules/supply_chain_entities.toml",
        "rules/l1_fallback_rules.toml",
        "rules/trading_calendar.toml",
        "rules/scoring_v1.toml",
        "rules/scoring_v2.toml",
        "rules/sentiment_v1.toml",
        "rules/macro_map.toml",
        "rules/macro_rotation_v1.toml",
        "rules/pre_open_forecast_v1.toml",
    ]
    sources_d = root / "config" / "sources.d"
    if sources_d.is_dir():
        for extra in sorted(sources_d.glob("*.toml")):
            static_configs.append(f"config/sources.d/{extra.name}")
    rules_dir = root / "rules"
    if rules_dir.is_dir():
        for extra in sorted(rules_dir.glob("macro_topic_*.toml")):
            static_configs.append(f"rules/{extra.name}")
        for extra in sorted(rules_dir.glob("tracker_*.toml")):
            static_configs.append(f"rules/{extra.name}")

    for rel in static_configs:
        fpath = root / rel
        if fpath.is_file():
            try:
                load_toml(fpath)
                checks["configs"][rel] = "ok"
            except Exception as exc:  # noqa: BLE001
                checks["configs"][rel] = f"invalid: {exc}"
        else:
            checks["configs"][rel] = "missing"

    sw_map_path = root / "rules" / "sw_l1_stock_map.json"
    if sw_map_path.is_file():
        try:
            sw_data = json.loads(sw_map_path.read_text(encoding="utf-8"))
            checks["configs"]["rules/sw_l1_stock_map.json"] = (
                "ok" if isinstance(sw_data.get("by_code"), dict) and len(sw_data["by_code"]) > 1000 else "invalid: empty"
            )
        except Exception as exc:  # noqa: BLE001
            checks["configs"]["rules/sw_l1_stock_map.json"] = f"invalid: {exc}"
    else:
        checks["configs"]["rules/sw_l1_stock_map.json"] = "missing"

    from event_radar.ai_judgment import AiJudgmentLlmConfig
    from event_radar.prompts import validate_prompts

    for rel_prompt, status in validate_prompts().items():
        checks["configs"][rel_prompt] = status

    for rel_json, required_key in (("plugin.json", "name"), ("mcp_config.json", "mcpServers")):
        jpath = root / rel_json
        if jpath.is_file():
            try:
                jobj = json.loads(jpath.read_text(encoding="utf-8"))
                checks["configs"][rel_json] = (
                    "ok" if isinstance(jobj, dict) and required_key in jobj else f"invalid: missing {required_key}"
                )
            except Exception as exc:  # noqa: BLE001
                checks["configs"][rel_json] = f"invalid: {exc}"
        else:
            checks["configs"][rel_json] = "missing"

    llm_cfg = LlmConfig.from_env()
    aij_cfg = AiJudgmentLlmConfig.from_env()
    notifier_cfg = NotifierConfig.from_env()
    wl = WatchlistConfig.load()
    # Report ONLY booleans/metadata — NEVER print secret values!
    checks["env_status"] = {
        "DATA_REPO_set": bool(os.environ.get("DATA_REPO", "").strip()),
        "DATA_REPO_TOKEN_set": bool(os.environ.get("DATA_REPO_TOKEN", "").strip()),
        "LLM_enabled": llm_cfg.is_enabled,
        "LLM_priority_enabled": llm_cfg.has_priority,
        "LLM_fallback_enabled": llm_cfg.has_fallback,
        "LLM_model": llm_cfg.active_model if llm_cfg.is_enabled else "rule-fallback-v2",
        "LLM_reasoning_effort": (
            llm_cfg.priority_reasoning_effort if llm_cfg.has_priority else llm_cfg.reasoning_effort
        ) if llm_cfg.is_enabled else "none",
        "LLM_max_items_per_run": llm_cfg.max_items_per_run,
        "AI_JUDGMENT_enabled": aij_cfg.is_enabled,
        "AI_JUDGMENT_dedicated": aij_cfg.has_dedicated,
        "AI_JUDGMENT_model": aij_cfg.active_model,
        "AI_JUDGMENT_reasoning_effort": aij_cfg.reasoning_effort if aij_cfg.is_enabled else "none",
        "active_notify_channels": notifier_cfg.active_channels,
        "watchlist_configured": wl.is_configured,
        "tushare_token_set": bool(
            os.environ.get("TUSHARE_RAW_TOKEN", "").strip()
            or os.environ.get("TUSHARE_TOKEN", "").strip()
        ),
    }

    print(json.dumps(checks, ensure_ascii=False, indent=2))
    has_error = any(v != "ok" for v in checks["configs"].values())
    return 1 if has_error else 0


def _cmd_ai_judge(args: argparse.Namespace) -> int:
    from event_radar.ai_judgment import (
        AiJudgmentLlmConfig,
        render_ai_judgment_markdown,
        run_ai_judgment,
    )

    store = JsonlArchiveStore(data_dir=Path(args.data_dir))
    if bool(getattr(args, "refresh_quotes", False)):
        _maybe_refresh_quotes(store=store, force_history=True)

    llm_cfg = AiJudgmentLlmConfig.from_env()
    if getattr(args, "model", None):
        llm_cfg.model = str(args.model).strip()

    record = run_ai_judgment(
        store=store,
        date_str=args.date,
        window=str(args.window or "auto"),
        llm_config=llm_cfg,
        prompts_dir=Path(args.prompts_dir) if getattr(args, "prompts_dir", None) else None,
        write_files=not bool(getattr(args, "dry_run", False)),
    )
    if record is None:
        print(
            json.dumps(
                {
                    "generated": False,
                    "date": args.date or now_utc8().strftime("%Y-%m-%d"),
                    "window": str(args.window or "auto"),
                    "llm_enabled": llm_cfg.is_enabled,
                    "model": llm_cfg.active_model,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    output_text = (
        render_ai_judgment_markdown(record)
        if args.format == "md"
        else json.dumps(record, ensure_ascii=False, indent=2) + "\n"
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(output_text, encoding="utf-8")
    else:
        sys.stdout.write(output_text)
    return 0


def _cmd_prompts(args: argparse.Namespace) -> int:
    from event_radar.prompts import list_prompts, load_prompt, validate_prompts

    p_dir = Path(args.prompts_dir) if getattr(args, "prompts_dir", None) else None

    if bool(getattr(args, "validate", False)):
        status_map = validate_prompts(prompts_dir=p_dir)
        print(json.dumps(status_map, ensure_ascii=False, indent=2))
        return 1 if any(v != "ok" for v in status_map.values()) else 0

    if getattr(args, "show", None):
        spec = load_prompt(str(args.show), prompts_dir=p_dir)
        sc = getattr(args, "scenario", None)
        if args.format == "json":
            payload: dict[str, Any] = {
                **spec.to_summary(),
                "model_defaults": spec.model_defaults,
                "guardrails": spec.guardrails,
                "system": spec.system,
                "user_template": spec.user_template,
                "scenarios": spec.scenarios,
                "templates": spec.templates,
            }
            if sc:
                payload["selected_scenario"] = spec.get_scenario(str(sc))
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        lines = [
            f"# Prompt: {spec.id} ({spec.version})",
            f"- Title: {spec.title}",
            f"- Source: {spec.source_path}",
            f"- Description: {spec.description}",
            "",
            "## System Prompt",
            spec.system,
        ]
        if sc:
            sc_obj = spec.get_scenario(str(sc))
            lines.extend(["", f"## Scenario: {sc} ({sc_obj.get('label', '')})", sc_obj.get("instruction", "")])
        if spec.user_template:
            lines.extend(["", "## User Template", spec.user_template])
        if spec.templates:
            lines.extend(["", "## Reusable Templates"])
            for tk, tv in spec.templates.items():
                lines.append(f"### {tk} ({tv.get('label', '')})")
                lines.append(tv.get("prompt", ""))
        sys.stdout.write("\n".join(lines).strip() + "\n")
        return 0

    specs = list_prompts(prompts_dir=p_dir)
    if args.format == "json":
        print(json.dumps([s.to_summary() for s in specs], ensure_ascii=False, indent=2))
        return 0
    for s in specs:
        extra = f" | scenarios={','.join(sorted(s.scenarios.keys()))}" if s.scenarios else ""
        if s.templates:
            extra += f" | templates={','.join(sorted(s.templates.keys()))}"
        print(f"- {s.id} ({s.version}) — {s.title} [{s.source_path}]{extra}")
    return 0


def _cmd_source_scorecard(args: argparse.Namespace) -> int:
    from event_radar.scorecard import build_source_scorecard, format_scorecard_markdown

    store = JsonlArchiveStore(data_dir=Path(args.data_dir))
    report = build_source_scorecard(store, days=args.days, date_to=args.date_to)
    text = (
        json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.format == "json"
        else format_scorecard_markdown(report)
    )
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


def _cmd_macro_signals(args: argparse.Namespace) -> int:
    from event_radar.macro_rotation import (
        compute_macro_signals_from_store,
        render_macro_signals_markdown,
    )

    store = JsonlArchiveStore(data_dir=Path(args.data_dir))
    sector_map = SectorMap.load(Path(args.sector_map) if args.sector_map else None)
    if bool(getattr(args, "refresh_quotes", False)):
        _maybe_refresh_quotes(store=store, sector_map=sector_map)

    report = compute_macro_signals_from_store(
        store,
        date_str=args.date,
        window=str(args.window or "rolling"),
        sector_map=sector_map,
        rules_path=Path(args.rules) if args.rules else None,
    )
    sector_filter = str(args.sector or "").strip()
    if args.format == "json":
        out_report = dict(report)
        if sector_filter:
            q = sector_filter.lower()
            out_report["super_sectors"] = [
                r
                for r in (report.get("super_sectors") or [])
                if q in str(r.get("id", "")).lower()
                or q in str(r.get("name", "")).lower()
                or any(q in str(s.get("sector", "")).lower() for s in (r.get("sub_sectors") or []))
            ]
        text = json.dumps(out_report, ensure_ascii=False, indent=2) + "\n"
    else:
        text = render_macro_signals_markdown(report, sector_filter=sector_filter) + "\n"
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


def _cmd_forecast(args: argparse.Namespace) -> int:
    from event_radar.pre_open_forecast import (
        build_pre_open_forecast,
        record_pre_open_forecast,
        render_pre_open_forecast_markdown,
        write_pre_open_forecast_views,
    )

    store = JsonlArchiveStore(data_dir=Path(args.data_dir))
    sector_map = SectorMap.load(Path(args.sector_map) if args.sector_map else None)
    if bool(getattr(args, "refresh_quotes", False)):
        _maybe_refresh_quotes(store=store, sector_map=sector_map, force_history=True)

    include_bt = not bool(getattr(args, "no_backtest", False))
    forecast = build_pre_open_forecast(
        store=store,
        target_date=args.date,
        sector_map=sector_map,
        rules_path=Path(args.rules) if args.rules else None,
        include_oos_backtest=include_bt,
    )

    if bool(getattr(args, "record", False)):
        rec_res = record_pre_open_forecast(
            store=store,
            forecast=forecast,
            force=bool(getattr(args, "force_record", False)),
        )
        forecast["record_status"] = rec_res

    if bool(getattr(args, "write_views", False)):
        forecast["written_views"] = write_pre_open_forecast_views(store=store, forecast=forecast)

    if args.format == "json":
        text = json.dumps(forecast, ensure_ascii=False, indent=2) + "\n"
    else:
        text = render_pre_open_forecast_markdown(forecast, include_backtest=include_bt)

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        store.guard.assert_clean(text, context="forecast_cli_out")
        out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


def build_parser() -> argparse.ArgumentParser:
    default_data_dir = os.environ.get("EVENT_RADAR_DATA_DIR", "./_data_repo")
    default_state_dir = os.environ.get("EVENT_RADAR_STATE_DIR", "./.cache/event-radar-state")

    parser = argparse.ArgumentParser(
        prog="event-radar",
        description="Platform-agnostic PIT event archive, objective fact extractor, and impulse replay CLI.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # collect
    p_collect = sub.add_parser("collect", help="Fetch sources, append L0/L1, and dispatch gated alerts.")
    p_collect.add_argument("--data-dir", default=default_data_dir, help="Archive data repository directory")
    p_collect.add_argument("--state-dir", default=default_state_dir, help="Local/ephemeral dedup state directory")
    p_collect.add_argument("--sources-config", default=None, help="Path to sources.toml")
    p_collect.add_argument("--watchlist", default=None, help="Optional local watchlist TOML path")
    p_collect.add_argument("--local-fulltext-dir", default=None, help="Optional gitignored local fulltext directory")
    p_collect.add_argument("--dry-run", action="store_true", help="Do not send external notifications")
    p_collect.add_argument("--no-notify", action="store_true", help="Skip alert evaluation & sending")
    p_collect.add_argument("--offline-fixture", action="store_true", help="Use built-in offline sample events")
    p_collect.set_defaults(func=_cmd_collect)

    # extract
    p_extract = sub.add_parser("extract", help="Run L1 extraction for L0 items missing L1 on a date.")
    p_extract.add_argument("--data-dir", default=default_data_dir)
    p_extract.add_argument("--date", default=None, help="Target date YYYY-MM-DD (UTC+8, default today)")
    p_extract.add_argument("--allow-historical", action="store_true", help="Allow extracting historical dates")
    p_extract.set_defaults(func=_cmd_extract)

    # digest
    p_digest = sub.add_parser("digest", help="Render human-readable Markdown digest from daily JSONL.")
    p_digest.add_argument("--data-dir", default=default_data_dir)
    p_digest.add_argument("--state-dir", default=None, help="Optional ephemeral state dir for digest slot idempotency")
    p_digest.add_argument("--date", default=None, help="Target date YYYY-MM-DD (UTC+8, default today)")
    p_digest.add_argument(
        "--window",
        choices=["rolling", "pre_open", "session_day", "post_close", "full", "morning", "evening"],
        default="rolling",
    )
    p_digest.add_argument("--out", default=None, help="Optional output Markdown file path")
    p_digest.add_argument("--notify", action="store_true", help="Also push digest to configured channels")
    p_digest.add_argument("--dry-run", action="store_true", help="Dry-run mode when --notify is set")
    p_digest.add_argument(
        "--force-notify",
        action="store_true",
        help="Bypass digest slot idempotency check when --state-dir is set",
    )
    p_digest.add_argument(
        "--refresh-quotes",
        action="store_true",
        help="Refresh public quotes & price_history snapshot before polishing/rendering digest",
    )
    p_digest.add_argument(
        "--polish-only",
        action="store_true",
        help="Only run the optional 1-call LLM brief polish (writes views/daily_brief.json) and exit",
    )
    p_digest.add_argument(
        "--no-polish",
        action="store_true",
        help="Skip optional 1-call LLM plain-language summary polish (use pure rule summary only)",
    )
    p_digest.set_defaults(func=_cmd_digest)

    # label-impulse
    p_label = sub.add_parser("label-impulse", help="Read-only PIT alignment with external daily market bars.")
    p_label.add_argument("--data-dir", default=default_data_dir)
    p_label.add_argument("--market-data", default=None, help="CSV / JSONL / Parquet file or directory")
    p_label.add_argument(
        "--from-price-history",
        action="store_true",
        help="Read A-share/US ETF, flagship stock & benchmark daily bars directly from views/price_history.json",
    )
    p_label.add_argument("--sector-map", default=None, help="Optional custom sector_etf_map.toml")
    p_label.add_argument("--sector", default=None, help="Filter to a single sector (e.g. 半导体)")
    p_label.add_argument("--date-from", default=None)
    p_label.add_argument("--date-to", default=None)
    p_label.add_argument(
        "--benchmark",
        default="CSI300",
        help="Primary A-share excess benchmark (CSI300/CSI500/CSI1000/CSI2000/CYB/STAR50; all available are stored)",
    )
    p_label.add_argument(
        "--us-benchmark",
        default="US_SPY",
        help="Primary US excess benchmark (US_SPY/US_QQQ/US_IWM/SPX/NDX; all available are stored)",
    )
    p_label.add_argument("--no-us", action="store_true", help="Skip US market target labeling")
    p_label.add_argument("--use-adjusted", action="store_true", help="Prefer adj_open/adj_close columns")
    p_label.add_argument("--write-l2", action="store_true", help="Append aligned records into data/l2/")
    p_label.add_argument("--format", choices=["summary", "json"], default="summary")
    p_label.set_defaults(func=_cmd_label_impulse)

    # score-replay
    p_score = sub.add_parser("score-replay", help="Zero-LLM deterministic rule replay over L1+L2 archives.")
    p_score.add_argument("--data-dir", default=default_data_dir)
    p_score.add_argument("--rules", default=None, help="Path to rules/scoring_*.toml")
    p_score.add_argument("--group-by", choices=sorted(VALID_GROUP_BY), default="event_type")
    p_score.add_argument("--sector", default=None, help="Filter to a single sector")
    p_score.add_argument("--model-version", default=None, help="Filter L1 by model_version")
    p_score.add_argument(
        "--benchmark",
        default=None,
        help="Excess-return benchmark override (e.g. CSI300, CSI500, CSI1000, CSI2000, CYB, STAR50, US_SPY, US_QQQ, US_IWM)",
    )
    p_score.add_argument("--market", choices=["A_share", "US"], default=None, help="Filter to A_share or US records")
    p_score.add_argument(
        "--max-pre-5d",
        type=float,
        default=None,
        help="Exclude samples whose pre-event 5-day return exceeded this %% (e.g. 3.0)",
    )
    p_score.add_argument("--date-from", default=None)
    p_score.add_argument("--date-to", default=None)
    p_score.add_argument("--min-score", type=float, default=None)
    p_score.add_argument(
        "--decay-curve",
        action="store_true",
        help="Also compute empirical T+1/T+3/T+5 directional decay curves and suggested per-type retention gammas",
    )
    p_score.add_argument("--format", choices=["md", "json"], default="md")
    p_score.set_defaults(func=_cmd_score_replay)

    # export-factors
    p_fac = sub.add_parser(
        "export-factors",
        help="Export strict Point-in-Time daily quantitative factor panels (31-sector + stock-level) to CSV/JSONL/Parquet.",
    )
    p_fac.add_argument("--data-dir", default=default_data_dir)
    p_fac.add_argument("--out-dir", required=True, help="Output directory for sector_factors.* / stock_factors.*")
    p_fac.add_argument("--date-from", default=None, help="Start trade date YYYY-MM-DD (default archive start)")
    p_fac.add_argument("--date-to", default=None, help="End trade date YYYY-MM-DD (default archive end)")
    p_fac.add_argument(
        "--cutoff",
        choices=["pre_open", "post_close"],
        default="pre_open",
        help="Strict PIT visibility cutoff: pre_open (<09:25) or post_close (<=15:00)",
    )
    p_fac.add_argument("--granularity", choices=["both", "sector", "stock"], default="both")
    p_fac.add_argument("--format", choices=["csv", "jsonl", "parquet"], default="csv")
    p_fac.add_argument("--rules", default=None, help="Optional custom rules/sentiment_v1.toml")
    p_fac.add_argument("--sector-map", default=None, help="Optional custom rules/sector_etf_map.toml")
    p_fac.add_argument("--no-backfill", action="store_true", help="Exclude backfill:* historical records")
    p_fac.set_defaults(func=_cmd_export_factors)

    # backfill-history
    p_bf = sub.add_parser(
        "backfill-history",
        help="Zero-LLM verifiable-timestamp historical structured & announcement backfill (strict PIT 20:00+08:00).",
    )
    p_bf.add_argument("--data-dir", default=default_data_dir)
    p_bf.add_argument("--date-from", required=True, help="Start date YYYY-MM-DD (inclusive)")
    p_bf.add_argument("--date-to", default=None, help="End date YYYY-MM-DD (inclusive, default today UTC+8)")
    p_bf.add_argument(
        "--sources",
        default=None,
        help="Comma-separated sources or 'all' (default: core Eastmoney structured suite)",
    )
    p_bf.add_argument("--max-pages", type=int, default=10, help="Max pagination pages per source (default 10)")
    p_bf.add_argument("--sector-map", default=None, help="Optional custom rules/sector_etf_map.toml")
    p_bf.add_argument("--dry-run", action="store_true", help="Fetch and report counts without appending to archive")
    p_bf.set_defaults(func=_cmd_backfill_history)

    # build-views
    p_views = sub.add_parser(
        "build-views",
        help="Generate zero-LLM Markdown category views, interactive sentiment dashboard, node map, chain subpages & api/v1/.",
    )
    p_views.add_argument("--data-dir", default=default_data_dir)
    p_views.add_argument("--sector-map", default=None)
    p_views.add_argument("--max-items-per-category", type=int, default=200)
    p_views.add_argument(
        "--refresh-quotes",
        action="store_true",
        help="Best-effort refresh of derived public macro/ETF/futures quotes snapshot (views/quotes.json)",
    )
    p_views.add_argument(
        "--rebuild-all",
        action="store_true",
        help="Rebuild all historical daily Markdown files instead of incremental latest 2 days",
    )
    p_views.add_argument(
        "--api-mirror-dir",
        default=None,
        help="Optional local shared directory to mirror standardized api/v1/ files (or set EVENT_RADAR_API_MIRROR_DIR)",
    )
    p_views.add_argument(
        "--skip-api",
        action="store_true",
        help="Skip generating standardized api/v1/ static export during build-views",
    )
    p_views.set_defaults(func=_cmd_build_views)

    # export-api
    p_api = sub.add_parser(
        "export-api",
        help="Export standardized read-only PIT static data contracts (api/v1/, schema_version=1).",
    )
    p_api.add_argument("--data-dir", default=default_data_dir)
    p_api.add_argument("--out-dir", default=None, help="Optional single target directory override (default: docs/api/v1)")
    p_api.add_argument("--mirror-dir", default=None, help="Optional additional local shared mirror directory")
    p_api.add_argument("--max-daily-days", type=int, default=14, help="Max daily/*.json snapshots to export (default 14)")
    p_api.add_argument("--max-event-months", type=int, default=6, help="Max monthly events_pit/*.jsonl shards to export (default 6)")
    p_api.add_argument("--rebuild-all", action="store_true", help="Recompute all historical daily/*.json instead of reusing cached older days")
    p_api.add_argument("--rules", default=None, help="Optional custom rules/sentiment_v1.toml")
    p_api.add_argument("--sector-map", default=None, help="Optional custom rules/sector_etf_map.toml")
    p_api.set_defaults(func=_cmd_export_api)

    # build-tracker
    p_tracker = sub.add_parser(
        "build-tracker",
        help="Generate interactive macro/industry node map, chain directory & dedicated chain subpages.",
    )
    p_tracker.add_argument("--data-dir", default=default_data_dir)
    p_tracker.add_argument("--rules", default=None, help="Optional single rules/tracker_*.toml path (default: auto-discover all)")
    p_tracker.add_argument("--max-days", type=int, default=30, help="Max archive days to include in timeline")
    p_tracker.add_argument(
        "--refresh-quotes",
        action="store_true",
        help="Best-effort refresh of derived public macro/ETF/futures quotes snapshot (views/quotes.json)",
    )
    p_tracker.set_defaults(func=_cmd_build_tracker)

    # impact-report
    p_impact = sub.add_parser(
        "impact-report",
        help="Generate 31-sector ETF alignment, supply-chain shock radar, and strict PIT empirical verification.",
    )
    p_impact.add_argument("--data-dir", default=default_data_dir)
    p_impact.add_argument("--date", default=None, help="Target date YYYY-MM-DD (UTC+8, default latest)")
    p_impact.add_argument(
        "--window",
        choices=["rolling", "pre_open", "session_day", "post_close", "full", "morning", "evening"],
        default="rolling",
    )
    p_impact.add_argument("--sector-map", default=None)
    p_impact.add_argument("--format", choices=["md", "json"], default="md")
    p_impact.add_argument("--refresh-quotes", action="store_true")
    p_impact.set_defaults(func=_cmd_impact_report)

    # source-scorecard
    p_card = sub.add_parser(
        "source-scorecard",
        help="Zero-LLM per-source value scorecard (volume, noise%, linked%, struct%, optional L2 hit-rate).",
    )
    p_card.add_argument("--data-dir", default=default_data_dir)
    p_card.add_argument("--days", type=int, default=7, help="Rolling UTC+8 calendar days (default 7)")
    p_card.add_argument("--date-to", default=None, help="Window end date YYYY-MM-DD (default today)")
    p_card.add_argument("--format", choices=["md", "json"], default="md")
    p_card.add_argument("--out", default=None, help="Optional output file path")
    p_card.set_defaults(func=_cmd_source_scorecard)

    # macro-signals
    p_macro = sub.add_parser(
        "macro-signals",
        help="Top-down deterministic A-share Macro Super-Sector rotation & dual-horizon signals (1~3d pulse + 3~10d swing).",
    )
    p_macro.add_argument("--data-dir", default=default_data_dir)
    p_macro.add_argument("--date", default=None, help="Target date YYYY-MM-DD (UTC+8, default latest)")
    p_macro.add_argument(
        "--window",
        choices=["rolling", "pre_open", "session_day", "post_close", "full", "morning", "evening"],
        default="rolling",
    )
    p_macro.add_argument(
        "--sector",
        default=None,
        help="Optional single macro super-sector id/name or SW sub-sector filter (e.g. cn_tech_ai, 汽车, 新能源)",
    )
    p_macro.add_argument("--sector-map", default=None)
    p_macro.add_argument("--rules", default=None, help="Optional custom rules/macro_rotation_v1.toml")
    p_macro.add_argument("--format", choices=["md", "json"], default="md")
    p_macro.add_argument("--out", default=None, help="Optional output file path")
    p_macro.add_argument("--refresh-quotes", action="store_true")
    p_macro.set_defaults(func=_cmd_macro_signals)

    # forecast
    p_fc = sub.add_parser(
        "forecast",
        help="Strict PIT pre-open broad-market (CSI300/SHCOMP/CYB/CSI1000/STAR50) & industry rotation forecast with live OOS scorecard.",
    )
    p_fc.add_argument("--data-dir", default=default_data_dir)
    p_fc.add_argument("--date", default=None, help="Target A-share trade date YYYY-MM-DD (default: auto pre-open / next trading day)")
    p_fc.add_argument("--rules", default=None, help="Optional custom rules/pre_open_forecast_v1.toml")
    p_fc.add_argument("--sector-map", default=None, help="Optional custom rules/sector_etf_map.toml")
    p_fc.add_argument("--format", choices=["md", "json"], default="md")
    p_fc.add_argument("--no-backtest", action="store_true", help="Omit historical walk-forward OOS tables from output")
    p_fc.add_argument("--record", action="store_true", help="Freeze pre-open forecast into append-only views/forecast_history.jsonl")
    p_fc.add_argument("--force-record", action="store_true", help="Allow appending even if target date was already recorded")
    p_fc.add_argument("--write-views", action="store_true", help="Write views/pre_open_forecast.json & views/pre_open_forecast.md")
    p_fc.add_argument("--out", default=None, help="Optional output file path")
    p_fc.add_argument("--refresh-quotes", action="store_true", help="Refresh live quotes & price history before forecasting")
    p_fc.set_defaults(func=_cmd_forecast)

    # mcp
    p_mcp = sub.add_parser("mcp", help="Run thin JSON-RPC 2.0 STDIO MCP server (supports local api/v1/ + URL fallback).")
    p_mcp.add_argument(
        "--data-source",
        default=None,
        help="Unified source: public static api/v1 HTTPS URL OR local event-radar-data / api/v1 path (or set EVENT_RADAR_DATA_SOURCE)",
    )
    p_mcp.add_argument("--data-dir", default=default_data_dir)
    p_mcp.add_argument("--state-dir", default=default_state_dir)
    p_mcp.add_argument(
        "--api-dir",
        default=None,
        help="Optional local api/v1 directory path (priority over remote URL; or set EVENT_RADAR_API_DIR)",
    )
    p_mcp.add_argument(
        "--api-base-url",
        default=None,
        help="Optional public static api/v1 base URL read-only fallback (or set EVENT_RADAR_API_BASE_URL)",
    )
    p_mcp.add_argument(
        "--read-only",
        action="store_true",
        help="Expose only read-only radar_* tools (disables collect_now write tool)",
    )
    p_mcp.add_argument(
        "--no-write",
        action="store_true",
        help="Disable mutating tools (collect_now & factor file output) while allowing read-only archive queries",
    )
    p_mcp.add_argument(
        "--auto-source",
        action="store_true",
        help="Auto-select read-only radar_* mode for URLs/api_dir and non-write archive mode for local data repos",
    )
    p_mcp.set_defaults(func=_cmd_mcp)

    # ai-judge
    p_aij = sub.add_parser(
        "ai-judge",
        help="Run scheduled AI deep research & judgment (defaults to gemini-4-hydrogen with strict PIT context & guardrails).",
    )
    p_aij.add_argument("--data-dir", default=default_data_dir)
    p_aij.add_argument("--date", default=None, help="Target date YYYY-MM-DD (UTC+8, default latest archive date)")
    p_aij.add_argument(
        "--window",
        choices=["auto", "morning", "evening", "weekly", "pre_open", "post_close"],
        default="auto",
        help="Judgment scenario window (auto selects morning / evening / Sunday weekly)",
    )
    p_aij.add_argument("--model", default=None, help="Optional model override (default: AI_JUDGMENT_MODEL / gemini-4-hydrogen)")
    p_aij.add_argument("--prompts-dir", default=None, help="Optional custom prompts directory")
    p_aij.add_argument("--refresh-quotes", action="store_true", help="Refresh live quotes & price history first")
    p_aij.add_argument("--dry-run", action="store_true", help="Do not write views/ai_judgment.* files")
    p_aij.add_argument("--format", choices=["json", "md"], default="json")
    p_aij.add_argument("--out", default=None, help="Optional output file path")
    p_aij.set_defaults(func=_cmd_ai_judge)

    # prompts
    p_pr = sub.add_parser(
        "prompts",
        help="List, inspect, or validate externalized prompt templates under prompts/*.toml.",
    )
    p_pr.add_argument("--list", action="store_true", help="List all registered prompts (default)")
    p_pr.add_argument("--show", default=None, help="Inspect a specific prompt ID (e.g. ai_research_judgment)")
    p_pr.add_argument("--scenario", default=None, help="Optional scenario to inspect with --show (morning/evening/weekly)")
    p_pr.add_argument("--validate", action="store_true", help="Validate all prompts/*.toml files")
    p_pr.add_argument("--prompts-dir", default=None, help="Optional custom prompts directory")
    p_pr.add_argument("--format", choices=["text", "json"], default="text")
    p_pr.set_defaults(func=_cmd_prompts)

    # doctor
    p_doc = sub.add_parser("doctor", help="Validate configs and runtime environment (never prints secrets).")
    p_doc.set_defaults(func=_cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
