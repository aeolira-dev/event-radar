"""Ultra-thin zero-dependency JSON-RPC 2.0 STDIO MCP server for event-radar."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, BinaryIO

from event_radar import __version__
from event_radar.cli import run_collect_pipeline
from event_radar.digest import render_daily_digest
from event_radar.scoring import (
    compute_empirical_decay_curves,
    format_decay_curve_markdown,
    format_replay_markdown,
    run_score_replay,
)
from event_radar.storage import JsonlArchiveStore

PROTOCOL_VERSION = "2024-11-05"

TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "list_events",
        "description": "Query archived L0+L1 events by date range, sector/target, event_type, or a_share_link_level.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date_from": {"type": "string", "description": "Start date YYYY-MM-DD (UTC+8)"},
                "date_to": {"type": "string", "description": "End date YYYY-MM-DD (UTC+8)"},
                "sector": {"type": "string", "description": "Filter by linked target / sector name"},
                "event_type": {"type": "string", "description": "Filter by L1 event_type enum"},
                "a_share_link_level": {"type": "string", "description": "direct_company | core_supply_chain | theme_only"},
                "exclude_noise": {"type": "boolean", "default": True},
                "limit": {"type": "integer", "default": 30},
            },
        },
    },
    {
        "name": "render_digest",
        "description": "Render a human-readable Markdown daily/morning/evening digest from archived JSONL.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Target date YYYY-MM-DD (UTC+8, defaults to today)"},
                "window": {"type": "string", "enum": ["full", "morning", "evening"], "default": "full"},
            },
        },
    },
    {
        "name": "score_replay",
        "description": (
            "Zero-LLM deterministic rule replay over L1+L2 archives with Spearman RankIC/Pearson IC, "
            "multi-benchmark excess returns (CSI300/CSI500/CSI1000/CSI2000/CYB/STAR50 & US_SPY/US_QQQ/US_IWM), "
            "pre-5d crowding filters, and optional empirical T+1/T+3/T+5 decay curves."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "rules_path": {"type": "string", "description": "Optional path to rules/scoring_*.toml (e.g. rules/scoring_v2.toml)"},
                "group_by": {
                    "type": "string",
                    "enum": [
                        "event_type",
                        "a_share_link_level",
                        "sector",
                        "origin_market",
                        "score_bucket",
                        "fact_polarity",
                        "confirmation_level",
                        "impact_scope",
                        "market",
                        "pre_5d_bucket",
                        "magnitude_tier",
                        "source_tier",
                    ],
                    "default": "event_type",
                },
                "sector": {"type": "string", "description": "Optional sector filter (e.g. 半导体)"},
                "model_version": {"type": "string", "description": "Optional L1 model_version filter"},
                "benchmark": {
                    "type": "string",
                    "description": "Optional excess-return benchmark (e.g. CSI300, CSI500, CSI1000, CSI2000, US_SPY, US_QQQ, US_IWM)",
                },
                "market": {
                    "type": "string",
                    "enum": ["A_share", "US"],
                    "description": "Optional market filter (A_share or US)",
                },
                "max_pre_5d_pct": {
                    "type": "number",
                    "description": "Optional cap on pre-event 5d return % (e.g. 3.0 to exclude already-extended rallies)",
                },
                "decay_curve": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, also compute empirical T+1/T+3/T+5 directional decay curves and suggested per-type gammas",
                },
                "format": {"type": "string", "enum": ["md", "json"], "default": "md"},
            },
        },
    },
    {
        "name": "collect_now",
        "description": "Run one collection cycle (fetch -> L0 append -> L1 freeze -> optional dry-run notify).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run": {"type": "boolean", "default": True},
                "offline_fixture": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "impact_report",
        "description": (
            "Zero-LLM investment impact report: 31-sector sentiment vs live ETF returns, "
            "supply-chain shock radar, and strict L0.captured_at PIT empirical verification."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Target date YYYY-MM-DD (UTC+8, defaults to latest)"},
                "window": {
                    "type": "string",
                    "enum": ["rolling", "pre_open", "session_day", "post_close", "full", "morning", "evening"],
                    "default": "rolling",
                },
            },
        },
    },
    {
        "name": "source_scorecard",
        "description": "Zero-LLM per-source value scorecard (volume, noise%, linked%, struct%, and L2 hit-rate).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "default": 7, "description": "Rolling UTC+8 calendar days"},
                "date_to": {"type": "string", "description": "End date YYYY-MM-DD (UTC+8, defaults to today)"},
                "format": {"type": "string", "enum": ["md", "json"], "default": "md"},
            },
        },
    },
    {
        "name": "daily_brief",
        "description": "Get the 10-second plain-language market briefing (cached LLM polish if present, else live rule synthesis).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Target date YYYY-MM-DD (UTC+8, defaults to latest)"},
                "window": {
                    "type": "string",
                    "enum": ["rolling", "pre_open", "session_day", "post_close", "full", "morning", "evening"],
                    "default": "rolling",
                },
            },
        },
    },
    {
        "name": "live_quotes",
        "description": "Read the derived public macro/ETF/futures/chain quotes snapshot from views/quotes.json.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of quote keys (e.g. ['CSI300', 'US10Y', 'NVDA', 'ETF_159997.SZ'])",
                },
            },
        },
    },
    {
        "name": "get_macro_sector_signals",
        "description": (
            "Top-down deterministic A-share Macro Super-Sector rotation & dual-horizon signals "
            "(Global/US Risk Gate -> 7 A-share macro sectors with 1~3d pulse + 3~10d swing scores -> "
            "SW sub-sector ETFs & objective supply-chain stocks)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Target date YYYY-MM-DD (UTC+8, defaults to latest)"},
                "window": {
                    "type": "string",
                    "enum": ["rolling", "pre_open", "session_day", "post_close", "full", "morning", "evening"],
                    "default": "rolling",
                },
                "sector": {
                    "type": "string",
                    "description": "Optional single macro super-sector id/name or SW sub-sector filter (e.g. cn_tech_ai, 汽车, 硬科技)",
                },
                "format": {"type": "string", "enum": ["md", "json"], "default": "md"},
            },
        },
    },
    {
        "name": "export_quant_factors",
        "description": (
            "Generate strict Point-in-Time daily quantitative factor panels (31-sector + stock-level) with "
            "multi-horizon decay, cross-sectional Z-scores, heat burst, and optional CSV/JSONL/Parquet file output."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "date_from": {"type": "string", "description": "Start trade date YYYY-MM-DD (defaults to archive start)"},
                "date_to": {"type": "string", "description": "End trade date YYYY-MM-DD (defaults to archive end)"},
                "cutoff": {
                    "type": "string",
                    "enum": ["pre_open", "post_close"],
                    "default": "pre_open",
                    "description": "Strict PIT visibility cutoff: pre_open (<09:25) or post_close (<=15:00)",
                },
                "granularity": {
                    "type": "string",
                    "enum": ["both", "sector", "stock"],
                    "default": "both",
                },
                "top_n": {
                    "type": "integer",
                    "default": 8,
                    "description": "Number of top bullish/bearish sectors & stocks to return for latest trade_date",
                },
                "out_dir": {
                    "type": "string",
                    "description": "Optional output directory to write sector_factors.* / stock_factors.*",
                },
                "format": {
                    "type": "string",
                    "enum": ["csv", "jsonl", "parquet"],
                    "default": "csv",
                },
                "include_backfill": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "get_pre_open_forecast",
        "description": (
            "Strict Point-in-Time pre-open broad-market (CSI300/SHCOMP/CYB/CSI1000/STAR50, gap/full-day/intraday path, "
            "style preference) & industry rotation forecast (7 macro super-sectors + 27 unique-ETF SW industries) with "
            "live Walk-Forward OOS accuracy scorecard and immutable forecast ledger."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {
                    "type": "string",
                    "description": "Optional target A-share trade date YYYY-MM-DD (defaults to today pre-open or next trading day)",
                },
                "include_backtest": {"type": "boolean", "default": True},
                "format": {"type": "string", "enum": ["md", "json"], "default": "md"},
            },
        },
    },
]

RADAR_READONLY_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "radar_get_pre_open_brief",
        "description": (
            "Read the ultra-compact (3-6 KB) pre-aggregated pre-open brief (`api/v1/pre_open_brief.json`) "
            "designed for latency-sensitive morning reviews: readiness gate (`meta`), overseas risk gate & "
            "overnight quotes, 5-index & sector forecast summary, AI pre-open summary, top 5 divergent "
            "industries, top 5 24h breaking risks (dual timestamps), and top 5 high-importance 7-day calendar."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "radar_get_snapshot",
        "description": (
            "Read standardized api/v1 snapshot: overseas risk gate (10 global indicators), "
            "market weather & plain summary, 7 A-share macro super-sectors, top risk alerts, "
            "and optional 7-day forward macro/earnings/auction/unlock calendar."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Optional YYYY-MM-DD (defaults to latest.json)"},
                "include_calendar": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "radar_get_industry_heat",
        "description": (
            "Read Shenwan Level-1 industries ranked by news-vs-tape divergence, heat multiplier, sentiment, "
            "ETF return, or event count (defaults to compact top 10 < 12 KB; pass top_n=31, compact=false "
            "for the full 31-industry structure)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Optional YYYY-MM-DD (defaults to latest.json)"},
                "sort_by": {
                    "type": "string",
                    "enum": [
                        "divergence_abs",
                        "divergence_desc",
                        "divergence_asc",
                        "heat",
                        "sentiment",
                        "etf_pct_chg",
                        "event_count",
                    ],
                    "default": "divergence_abs",
                },
                "top_n": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 31,
                    "default": 10,
                    "description": "Number of ranked SW industries to return (1..31; pass 31 for all industries)",
                },
                "compact": {
                    "type": "boolean",
                    "default": True,
                    "description": "Return compact core scalar fields + up to 2 representative titles (< 12 KB); false returns full legacy objects",
                },
            },
        },
    },
    {
        "name": "radar_query_chains",
        "description": (
            "Query 6 industry chains: O(1) reverse lookup by standardized security symbol (e.g. 601138.SH, 300750.SZ, NVDA) "
            "to inspect chain & stage positioning, or pull full upstream/midstream/downstream chain structure by chain_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Optional security code (auto-normalized to 600000.SH / 000001.SZ / US)"},
                "chain_id": {"type": "string", "description": "Optional chain_id (e.g. nvidia_ai_chain, cn_ai_chain, metals_gold_chain, new_energy_ev_chain, crude_oil_plastics, ai_tech_chain)"},
            },
        },
    },
    {
        "name": "radar_screen_portfolio_risk",
        "description": (
            "Screen a basket of holding/candidate symbols in one call: (1) hidden chain-crowding penetration across "
            "seemingly diversified Shenwan industries, (2) recent N-day direct & chain-spillover negative/shock alerts, "
            "and (3) current overseas risk gate + high-importance 7-day macro calendar."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["symbols"],
            "properties": {
                "symbols": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of stock/ETF codes (e.g. ['601138.SH', '300308.SZ', '002837.SZ'])",
                },
                "date": {"type": "string", "description": "Optional YYYY-MM-DD (defaults to latest)"},
                "lookback_days": {"type": "integer", "default": 7, "description": "Lookback days for risk screening (1..60)"},
                "compact": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, trim direct/spillover risk events to core metadata & dual timestamps for fast trading windows",
                },
            },
        },
    },
    {
        "name": "radar_query_events_pit",
        "description": (
            "Query strict Point-in-Time historical event stream (`api/v1/events_pit/*.jsonl`) enforcing "
            "`captured_at <= as_of_cutoff` to eliminate future leakage for quantitative research."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["start_date", "end_date"],
            "properties": {
                "start_date": {"type": "string", "description": "Start date YYYY-MM-DD (inclusive)"},
                "end_date": {"type": "string", "description": "End date YYYY-MM-DD (inclusive)"},
                "as_of_cutoff": {
                    "type": "string",
                    "description": "Strict PIT UTC+8 cutoff ISO-8601 (e.g. 2026-12-10T09:25:00+08:00) or YYYY-MM-DD; rejects any later events",
                },
                "symbol": {"type": "string", "description": "Optional security code filter"},
                "industry": {"type": "string", "description": "Optional SW2021 industry filter"},
                "chain_id": {"type": "string", "description": "Optional industry chain_id filter"},
                "limit": {"type": "integer", "default": 50, "description": "Max returned events (1..500)"},
            },
        },
    },
    {
        "name": "radar_get_pit_stats",
        "description": (
            "Read objective PIT empirical verification statistics (L2 hit rate, T+1/T+3 excess returns, "
            "scoring v2 RankIC, and decay curves) with explicit anti-misuse warning."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "radar_get_ai_judgment",
        "description": (
            "Read the latest scheduled deep AI research judgment (stance, core themes, policy/catalyst "
            "chain transmission, expectation-gap divergences, risk checklist, and falsifiable watchpoints)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "radar_get_pre_open_forecast",
        "description": (
            "Read the latest strict PIT pre-open broad-market & sector rotation forecast from standardized "
            "api/v1/pre_open_forecast.json (defaults to compact < 15 KB summary with 5 indices, style tilt, "
            "intraday path, 7 macro sectors, SW top/bottom summary & core OOS metrics; set compact=false for full raw object)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "compact": {
                    "type": "boolean",
                    "default": True,
                    "description": "Strip daily OOS curves, long factor attribution arrays, and full ledger rows (< 15 KB); false returns full original object",
                },
                "include_all_sw": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include all 27 SW industry rows (defaults to false in compact mode)",
                },
            },
        },
    },
]

_RADAR_READONLY_NAMES = frozenset(t["name"] for t in RADAR_READONLY_TOOLS_SCHEMA)
_WRITE_TOOL_NAMES = frozenset({"collect_now"})
TOOLS_SCHEMA = [*TOOLS_SCHEMA, *RADAR_READONLY_TOOLS_SCHEMA]


class EventRadarMcpServer:
    """Stateless JSON-RPC 2.0 handler exposing event-radar CLI & read-only api/v1 capabilities."""

    def __init__(
        self,
        data_dir: Path,
        state_dir: Path,
        *,
        api_dir: Path | None = None,
        api_base_url: str | None = None,
        read_only: bool = False,
        allow_write: bool = True,
        remote_fetch: Any = None,
    ) -> None:
        from event_radar.radar_api import RadarApiReader

        self.data_dir = Path(data_dir)
        self.state_dir = Path(state_dir)
        self.api_dir = Path(api_dir) if api_dir is not None else None
        self.api_base_url = api_base_url
        self.read_only = bool(read_only)
        self.allow_write = bool(allow_write) and not self.read_only
        self.api_reader = RadarApiReader(
            data_dir=self.data_dir,
            api_dir=self.api_dir,
            api_base_url=self.api_base_url,
            remote_fetch=remote_fetch,
        )

    def handle_request(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = message.get("method")
        req_id = message.get("id")
        params = message.get("params") or {}

        # Notifications have no id and expect no response
        if req_id is None:
            return None

        try:
            if method == "initialize":
                return _ok(
                    req_id,
                    {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "event-radar", "version": __version__},
                    },
                )
            if method == "ping":
                return _ok(req_id, {})
            if method == "tools/list":
                if self.read_only:
                    active_tools = RADAR_READONLY_TOOLS_SCHEMA
                elif not self.allow_write:
                    active_tools = [t for t in TOOLS_SCHEMA if t["name"] not in _WRITE_TOOL_NAMES]
                else:
                    active_tools = TOOLS_SCHEMA
                return _ok(req_id, {"tools": active_tools})
            if method == "tools/call":
                tool_name = str(params.get("name", ""))
                arguments = params.get("arguments") or {}
                if self.read_only and tool_name not in _RADAR_READONLY_NAMES:
                    raise PermissionError(f"Tool {tool_name!r} is disabled in read-only MCP mode")
                if not self.allow_write and tool_name in _WRITE_TOOL_NAMES:
                    raise PermissionError(f"Tool {tool_name!r} is disabled in no-write MCP mode")
                text_output = self._call_tool(tool_name, arguments)
                return _ok(
                    req_id,
                    {"content": [{"type": "text", "text": text_output}], "isError": False},
                )
            return _error(req_id, -32601, f"Method not found: {method}")
        except Exception as exc:  # noqa: BLE001
            return _error(req_id, -32000, f"{type(exc).__name__}: {exc}")

    def _call_tool(self, name: str, args: dict[str, Any]) -> str:
        if name == "list_events":
            store = JsonlArchiveStore(data_dir=self.data_dir)
            date_from = args.get("date_from")
            date_to = args.get("date_to")
            sector = args.get("sector")
            event_type = args.get("event_type")
            link_level = args.get("a_share_link_level")
            exclude_noise = bool(args.get("exclude_noise", True))
            limit = max(1, int(args.get("limit", 30)))

            # Iterate newest dates and newest events first so limit=30 returns the most recent matches
            candidate_dates = [
                d
                for d in reversed(store.list_dates("l0"))
                if (not date_from or d >= str(date_from)) and (not date_to or d <= str(date_to))
            ]
            results: list[dict[str, Any]] = []
            for d_str in candidate_dates:
                l1_day = {f.event_id: f for f in store.iter_l1(date_from=d_str, date_to=d_str)}
                day_events = sorted(
                    store.iter_l0(date_from=d_str, date_to=d_str),
                    key=lambda ev: ev.captured_at,
                    reverse=True,
                )
                for ev in day_events:
                    fact = l1_day.get(ev.event_id)
                    if exclude_noise and fact is not None and fact.is_noise:
                        continue
                    if event_type and (fact is None or fact.event_type != event_type):
                        continue
                    if link_level and (fact is None or fact.a_share_link_level != link_level):
                        continue
                    if sector and (
                        fact is None
                        or (sector not in fact.sectors and sector not in fact.linked_targets)
                    ):
                        continue
                    results.append(
                        {
                            "l0": ev.to_dict(),
                            "l1": fact.to_dict() if fact else None,
                        }
                    )
                    if len(results) >= limit:
                        break
                if len(results) >= limit:
                    break
            return json.dumps({"count": len(results), "events": results}, ensure_ascii=False, indent=2)

        if name == "render_digest":
            store = JsonlArchiveStore(data_dir=self.data_dir)
            md, _stats = render_daily_digest(
                store=store,
                date_str=args.get("date"),
                window=str(args.get("window", "full")),
            )
            return md

        if name == "score_replay":
            store = JsonlArchiveStore(data_dir=self.data_dir)
            rules_path = Path(args["rules_path"]) if args.get("rules_path") else None
            max_pre = args.get("max_pre_5d_pct")
            report = run_score_replay(
                store=store,
                rules_path=rules_path,
                group_by=str(args.get("group_by", "event_type")),
                sector_filter=args.get("sector"),
                model_version_filter=args.get("model_version"),
                benchmark=args.get("benchmark"),
                market_filter=args.get("market"),
                max_pre_5d_pct=None if max_pre is None else float(max_pre),
            )
            decay_curves: dict[str, Any] | None = None
            if bool(args.get("decay_curve", False)):
                decay_curves = compute_empirical_decay_curves(
                    store=store,
                    benchmark=args.get("benchmark"),
                    market_filter=args.get("market"),
                )
                report["decay_curves"] = decay_curves
            if args.get("format") == "json":
                return json.dumps(report, ensure_ascii=False, indent=2)
            md_out = format_replay_markdown(report)
            if decay_curves is not None:
                md_out = md_out + "\n" + format_decay_curve_markdown(decay_curves)
            return md_out

        if name == "collect_now":
            summary = run_collect_pipeline(
                data_dir=self.data_dir,
                state_dir=self.state_dir,
                dry_run=bool(args.get("dry_run", True)),
                offline_fixture=bool(args.get("offline_fixture", False)),
            )
            return json.dumps(summary, ensure_ascii=False, indent=2)

        if name == "impact_report":
            from datetime import date, timedelta

            from event_radar.impact import build_market_impact_report
            from event_radar.models import now_utc8_iso
            from event_radar.sentiment import compute_market_sentiment

            store = JsonlArchiveStore(data_dir=self.data_dir)
            dates = store.list_dates("l0")
            target_date = str(args.get("date") or (dates[-1] if dates else now_utc8_iso()[:10]))
            try:
                win_start = (date.fromisoformat(target_date[:10]) - timedelta(days=7)).isoformat()
            except ValueError:
                win_start = None
            l0_events = list(store.iter_l0(date_from=win_start, date_to=target_date))
            l1_facts = {f.event_id: f for f in store.iter_l1(date_from=win_start, date_to=target_date)}
            pairs = [(ev, l1_facts.get(ev.event_id)) for ev in l0_events]
            snap = compute_market_sentiment(
                pairs=pairs,
                date_str=target_date,
                window=str(args.get("window", "rolling")),
            )
            report = build_market_impact_report(
                store=store,
                snapshot=snap,
                l0_events=l0_events,
                l1_facts=l1_facts,
            )
            return json.dumps(report, ensure_ascii=False, indent=2)

        if name == "source_scorecard":
            from event_radar.scorecard import build_source_scorecard, format_scorecard_markdown

            store = JsonlArchiveStore(data_dir=self.data_dir)
            report = build_source_scorecard(
                store,
                days=int(args.get("days", 7)),
                date_to=args.get("date_to"),
            )
            if args.get("format") == "json":
                return json.dumps(report, ensure_ascii=False, indent=2)
            return format_scorecard_markdown(report)

        if name == "daily_brief":
            from datetime import date, timedelta

            from event_radar.briefing import build_plain_briefing, load_cached_daily_brief
            from event_radar.dual_market import build_dual_market_summary
            from event_radar.models import now_utc8, now_utc8_iso
            from event_radar.quotes import load_macro_quotes_snapshot, load_price_history_snapshot
            from event_radar.sentiment import compute_market_sentiment

            store = JsonlArchiveStore(data_dir=self.data_dir)
            dates = store.list_dates("l0")
            target_date = str(args.get("date") or (dates[-1] if dates else now_utc8_iso()[:10]))
            win = str(args.get("window", "rolling"))
            try:
                win_start = (date.fromisoformat(target_date[:10]) - timedelta(days=3)).isoformat()
            except ValueError:
                win_start = None
            l0_events = list(store.iter_l0(date_from=win_start, date_to=target_date))
            l1_facts = {f.event_id: f for f in store.iter_l1(date_from=win_start, date_to=target_date)}
            pairs = [(ev, l1_facts.get(ev.event_id)) for ev in l0_events]
            snap = compute_market_sentiment(pairs=pairs, date_str=target_date, window=win)
            quotes = load_macro_quotes_snapshot(store)
            price_history = load_price_history_snapshot(store)
            dm = build_dual_market_summary(
                pairs=pairs,
                cn_snapshot=snap,
                quotes=quotes,
                price_history=price_history,
                etf_lookup={},
                chain_cfgs=[],
                as_of_utc8=now_utc8(),
            )
            cached = load_cached_daily_brief(store, target_date=target_date)
            brief = build_plain_briefing(
                dual_market=dm,
                snapshot=snap,
                quotes=quotes,
                impact_report=None,
                date_str=target_date,
                window=win,
                cached_polish=cached,
            )
            return json.dumps(brief, ensure_ascii=False, indent=2)

        if name == "live_quotes":
            from event_radar.quotes import load_macro_quotes_snapshot

            store = JsonlArchiveStore(data_dir=self.data_dir)
            quotes = load_macro_quotes_snapshot(store)
            req_keys = args.get("keys")
            if isinstance(req_keys, list) and req_keys:
                wanted = {str(k).strip() for k in req_keys if str(k).strip()}
                quotes = {k: v for k, v in quotes.items() if k in wanted}
            return json.dumps({"count": len(quotes), "quotes": quotes}, ensure_ascii=False, indent=2)

        if name == "get_macro_sector_signals":
            from event_radar.macro_rotation import (
                compute_macro_signals_from_store,
                render_macro_signals_markdown,
            )

            store = JsonlArchiveStore(data_dir=self.data_dir)
            report = compute_macro_signals_from_store(
                store,
                date_str=args.get("date"),
                window=str(args.get("window", "rolling")),
            )
            sector_filter = str(args.get("sector") or "").strip()
            if args.get("format") == "json":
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
                return json.dumps(out_report, ensure_ascii=False, indent=2)
            return render_macro_signals_markdown(report, sector_filter=sector_filter)

        if name == "export_quant_factors":
            from event_radar.factors import (
                SECTOR_FACTOR_COLUMNS,
                STOCK_FACTOR_COLUMNS,
                build_quant_factor_panels,
                write_factor_table,
            )
            from event_radar.sentiment import MACRO_FALLBACK_SECTOR

            store = JsonlArchiveStore(data_dir=self.data_dir)
            cutoff = str(args.get("cutoff") or "pre_open").strip().lower()
            gran = str(args.get("granularity") or "both").strip().lower()
            top_n = max(1, int(args.get("top_n", 8)))
            fmt = str(args.get("format") or "csv").strip().lower()
            include_bf = bool(args.get("include_backfill", True))

            panels = build_quant_factor_panels(
                store=store,
                date_from=args.get("date_from"),
                date_to=args.get("date_to"),
                cutoff=cutoff,
                include_backfill=include_bf,
            )
            written_files: dict[str, str] = {}
            out_dir_raw = str(args.get("out_dir") or "").strip()
            if out_dir_raw:
                if not self.allow_write:
                    raise PermissionError(
                        "Writing factor files via out_dir is disabled in no-write MCP mode; omit out_dir for in-memory JSON"
                    )
                out_dir = Path(out_dir_raw)
                if gran in ("both", "sector"):
                    sec_p = out_dir / f"sector_factors.{fmt}"
                    write_factor_table(panels["sector_rows"], SECTOR_FACTOR_COLUMNS, sec_p, fmt=fmt)
                    written_files["sector"] = str(sec_p)
                if gran in ("both", "stock"):
                    stk_p = out_dir / f"stock_factors.{fmt}"
                    write_factor_table(panels["stock_rows"], STOCK_FACTOR_COLUMNS, stk_p, fmt=fmt)
                    written_files["stock"] = str(stk_p)

            tdates = panels.get("trade_dates") or []
            latest_td = tdates[-1] if tdates else None
            latest_secs = [
                r
                for r in panels["sector_rows"]
                if r.get("trade_date") == latest_td and r.get("sector") != MACRO_FALLBACK_SECTOR
            ]
            latest_stks = [r for r in panels["stock_rows"] if r.get("trade_date") == latest_td]

            top_sec_bull = sorted(latest_secs, key=lambda r: (-float(r["sent_cs_z"]), -float(r["sent_index"])))[:top_n]
            top_sec_bear = sorted(latest_secs, key=lambda r: (float(r["sent_cs_z"]), float(r["sent_index"])))[:top_n]
            top_stk_bull = sorted(
                [r for r in latest_stks if float(r["direct_event_score"]) > 0],
                key=lambda r: (-float(r["direct_event_score"]), -float(r["stock_sent_med"])),
            )[:top_n]
            risk_stks = sorted(
                [r for r in latest_stks if int(r["has_official_risk"]) == 1 or float(r["risk_veto_score"]) > 0],
                key=lambda r: (-int(r["has_official_risk"]), -float(r["risk_veto_score"])),
            )[:top_n]

            result: dict[str, Any] = {
                "cutoff": panels["cutoff"],
                "trade_dates_count": len(tdates),
                "latest_trade_date": latest_td,
                "sector_rows": len(panels["sector_rows"]),
                "stock_rows": len(panels["stock_rows"]),
                "written_files": written_files,
                "latest_top_sectors_bull": top_sec_bull if gran in ("both", "sector") else [],
                "latest_top_sectors_bear": top_sec_bear if gran in ("both", "sector") else [],
                "latest_top_stocks_bull": top_stk_bull if gran in ("both", "stock") else [],
                "latest_risk_vetoed_stocks": risk_stks if gran in ("both", "stock") else [],
            }
            return json.dumps(result, ensure_ascii=False, indent=2)

        if name == "get_pre_open_forecast":
            from event_radar.pre_open_forecast import (
                build_pre_open_forecast,
                render_pre_open_forecast_markdown,
            )

            store = JsonlArchiveStore(data_dir=self.data_dir)
            include_bt = bool(args.get("include_backtest", True))
            fc = build_pre_open_forecast(
                store=store,
                target_date=args.get("date"),
                include_oos_backtest=include_bt,
            )
            if args.get("format") == "json":
                return json.dumps(fc, ensure_ascii=False, indent=2)
            return render_pre_open_forecast_markdown(fc, include_backtest=include_bt)

        if name == "radar_get_pre_open_brief":
            res = self.api_reader.get_pre_open_brief()
            return json.dumps(res, ensure_ascii=False, separators=(",", ":"))

        if name == "radar_get_snapshot":
            res = self.api_reader.get_snapshot(
                date_str=args.get("date"),
                include_calendar=bool(args.get("include_calendar", True)),
            )
            return json.dumps(res, ensure_ascii=False, indent=2)

        if name == "radar_get_industry_heat":
            compact_flag = bool(args.get("compact", True))
            res = self.api_reader.get_industry_heat(
                date_str=args.get("date"),
                sort_by=str(args.get("sort_by") or "divergence_abs"),
                top_n=int(args.get("top_n", 10)),
                compact=compact_flag,
            )
            if compact_flag:
                return json.dumps(res, ensure_ascii=False, separators=(",", ":"))
            return json.dumps(res, ensure_ascii=False, indent=2)

        if name == "radar_query_chains":
            res = self.api_reader.query_chains(
                symbol=args.get("symbol"),
                chain_id=args.get("chain_id"),
            )
            return json.dumps(res, ensure_ascii=False, indent=2)

        if name == "radar_screen_portfolio_risk":
            raw_syms = args.get("symbols")
            if not isinstance(raw_syms, list) or not raw_syms:
                raise ValueError("radar_screen_portfolio_risk requires a non-empty 'symbols' array")
            compact_flag = bool(args.get("compact", False))
            res = self.api_reader.screen_portfolio_risk(
                symbols=[str(s) for s in raw_syms],
                date_str=args.get("date"),
                lookback_days=int(args.get("lookback_days", 7)),
                compact=compact_flag,
            )
            if compact_flag:
                return json.dumps(res, ensure_ascii=False, separators=(",", ":"))
            return json.dumps(res, ensure_ascii=False, indent=2)

        if name == "radar_query_events_pit":
            start_d = str(args.get("start_date") or "").strip()
            end_d = str(args.get("end_date") or "").strip()
            if not start_d or not end_d:
                raise ValueError("radar_query_events_pit requires 'start_date' and 'end_date' (YYYY-MM-DD)")
            res = self.api_reader.query_events_pit(
                start_date=start_d,
                end_date=end_d,
                as_of_cutoff=args.get("as_of_cutoff"),
                symbol=args.get("symbol"),
                industry=args.get("industry"),
                chain_id=args.get("chain_id"),
                limit=int(args.get("limit", 50)),
            )
            return json.dumps(res, ensure_ascii=False, indent=2)

        if name == "radar_get_pit_stats":
            res = self.api_reader.get_pit_stats()
            return json.dumps(res, ensure_ascii=False, indent=2)

        if name == "radar_get_ai_judgment":
            res = self.api_reader.get_ai_judgment()
            return json.dumps(res, ensure_ascii=False, indent=2)

        if name == "radar_get_pre_open_forecast":
            compact_flag = bool(args.get("compact", True))
            raw_inc_sw = args.get("include_all_sw")
            res = self.api_reader.get_pre_open_forecast(
                include_all_sw=None if raw_inc_sw is None else bool(raw_inc_sw),
                compact=compact_flag,
            )
            if compact_flag:
                return json.dumps(res, ensure_ascii=False, separators=(",", ":"))
            return json.dumps(res, ensure_ascii=False, indent=2)

        raise ValueError(f"Unknown MCP tool: {name!r}")


def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _clean_env_or_var(raw: str | None) -> str:
    """Strip whitespace and ignore values containing unexpanded ${VAR} placeholders."""
    val = str(raw or "").strip()
    if "${" in val and "}" in val:
        return ""
    return val


def resolve_mcp_runtime_config(
    *,
    data_source: str | None = None,
    data_dir: str | Path | None = None,
    state_dir: str | Path | None = None,
    api_dir: str | Path | None = None,
    api_base_url: str | None = None,
    read_only: bool = False,
    allow_write: bool = True,
    auto_source: bool = False,
    plugin_data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Resolve unified EVENT_RADAR_DATA_SOURCE (HTTPS URL or local path) into server kwargs.

    When `auto_source=True` (used by the native Antigravity plugin):
    - HTTP(S) URL -> sets `api_base_url` and forces `read_only=True` (9 standardized `radar_*` tools).
    - Local standalone `api/v1` dir -> sets `api_dir` and forces `read_only=True`.
    - Local full archive repo (has `data/` subdir) -> sets `data_dir`, exposing all non-write
      research tools (or strictly `radar_*` if `read_only=True` was explicitly requested).
    """
    src = _clean_env_or_var(data_source)
    raw_data_dir = _clean_env_or_var(str(data_dir) if data_dir is not None else "")
    raw_state_dir = _clean_env_or_var(str(state_dir) if state_dir is not None else "")
    raw_api_dir = _clean_env_or_var(str(api_dir) if api_dir is not None else "")
    raw_api_url = _clean_env_or_var(api_base_url)
    raw_plugin_data = _clean_env_or_var(str(plugin_data_dir) if plugin_data_dir is not None else "")

    resolved_data_dir = Path(raw_data_dir).expanduser() if raw_data_dir else Path("./_data_repo")
    if raw_state_dir:
        resolved_state_dir = Path(raw_state_dir).expanduser()
    elif raw_plugin_data:
        resolved_state_dir = Path(raw_plugin_data).expanduser() / "state"
    else:
        resolved_state_dir = Path("./.cache/event-radar-state")

    resolved_api_dir: Path | None = Path(raw_api_dir).expanduser() if raw_api_dir else None
    resolved_api_url: str | None = raw_api_url or None
    resolved_read_only = bool(read_only)
    resolved_allow_write = bool(allow_write)

    if src:
        if src.startswith(("http://", "https://")):
            resolved_api_url = src
            if auto_source:
                resolved_read_only = True
        else:
            p = Path(src).expanduser()
            is_pure_api_dir = (
                ((p / "manifest.json").is_file() or (p / "latest.json").is_file())
                and not (p / "data").is_dir()
            )
            if is_pure_api_dir:
                resolved_api_dir = p
                if auto_source:
                    resolved_read_only = True
            else:
                resolved_data_dir = p
                if auto_source and not (p / "data").is_dir():
                    resolved_read_only = True
    elif auto_source:
        has_local_archive = (resolved_data_dir / "data").is_dir()
        if not has_local_archive:
            resolved_read_only = True

    if resolved_read_only:
        resolved_allow_write = False

    return {
        "data_dir": resolved_data_dir,
        "state_dir": resolved_state_dir,
        "api_dir": resolved_api_dir,
        "api_base_url": resolved_api_url,
        "read_only": resolved_read_only,
        "allow_write": resolved_allow_write,
    }


def _read_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, str]:
    """Read either newline-delimited JSON or Content-Length framed JSON-RPC message."""
    first_line = stream.readline()
    if not first_line:
        return None, "line"

    stripped = first_line.strip()
    if not stripped:
        return _read_message(stream)

    if stripped.lower().startswith(b"content-length:"):
        length = int(stripped.split(b":", 1)[1].strip())
        # Consume headers until empty line
        while True:
            hdr = stream.readline()
            if not hdr or hdr in (b"\r\n", b"\n"):
                break
        body = stream.read(length)
        return json.loads(body.decode("utf-8")), "framed"

    return json.loads(stripped.decode("utf-8")), "line"


def _write_message(stream: BinaryIO, payload: dict[str, Any], framing: str) -> None:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "framed":
        header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
        stream.write(header + raw)
    else:
        stream.write(raw + b"\n")
    stream.flush()


def run_mcp_stdio(
    data_dir: Path,
    state_dir: Path,
    in_stream: BinaryIO | None = None,
    out_stream: BinaryIO | None = None,
    *,
    api_dir: Path | None = None,
    api_base_url: str | None = None,
    read_only: bool = False,
    allow_write: bool = True,
) -> None:
    """Serve MCP JSON-RPC 2.0 loop over STDIO."""
    server = EventRadarMcpServer(
        data_dir=data_dir,
        state_dir=state_dir,
        api_dir=api_dir,
        api_base_url=api_base_url,
        read_only=read_only,
        allow_write=allow_write,
    )
    stdin_bin = in_stream or sys.stdin.buffer
    stdout_bin = out_stream or sys.stdout.buffer

    while True:
        msg, framing = _read_message(stdin_bin)
        if msg is None:
            break
        response = server.handle_request(msg)
        if response is not None:
            _write_message(stdout_bin, response, framing=framing)


def main(argv: list[str] | None = None) -> int:
    import argparse
    import os

    parser = argparse.ArgumentParser(prog="event-radar-mcp")
    parser.add_argument(
        "--data-source",
        default=os.environ.get("EVENT_RADAR_DATA_SOURCE", "") or None,
        help="Unified source: public static api/v1 HTTPS URL OR local event-radar-data / api/v1 path",
    )
    parser.add_argument("--data-dir", default=os.environ.get("EVENT_RADAR_DATA_DIR", "./_data_repo"))
    parser.add_argument(
        "--state-dir",
        default=os.environ.get("EVENT_RADAR_STATE_DIR", "") or None,
    )
    parser.add_argument("--api-dir", default=os.environ.get("EVENT_RADAR_API_DIR", "") or None)
    parser.add_argument("--api-base-url", default=os.environ.get("EVENT_RADAR_API_BASE_URL", "") or None)
    parser.add_argument(
        "--read-only",
        action="store_true",
        default=os.environ.get("EVENT_RADAR_MCP_READ_ONLY", "").strip().lower() in ("1", "true", "yes"),
    )
    parser.add_argument(
        "--no-write",
        action="store_true",
        default=os.environ.get("EVENT_RADAR_MCP_NO_WRITE", "").strip().lower() in ("1", "true", "yes"),
        help="Disable mutating tools (collect_now & factor file output) while allowing read-only archive queries",
    )
    parser.add_argument(
        "--auto-source",
        action="store_true",
        help="Auto-select read-only radar_* mode for URLs/api_dir and full non-write archive mode for local data repos",
    )
    args = parser.parse_args(argv)
    cfg = resolve_mcp_runtime_config(
        data_source=args.data_source,
        data_dir=args.data_dir,
        state_dir=args.state_dir,
        api_dir=args.api_dir,
        api_base_url=args.api_base_url,
        read_only=bool(args.read_only),
        allow_write=not bool(args.no_write),
        auto_source=bool(args.auto_source),
        plugin_data_dir=os.environ.get("PLUGIN_DATA", "") or None,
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

