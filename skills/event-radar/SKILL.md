---
name: event-radar
description: Read-only & PIT-safe quantitative market intelligence via standardized api/v1 contracts and STDIO MCP (overseas risk gate, 7 macro sectors, 31 SW industry heat/divergence, 6 industry chains, portfolio crowding/risk screening, and strict PIT event streams).
---

# event-radar Plugin Skill (Read-Only & Quantitative PIT)

Use `event-radar` MCP tools to safely query global/A-share macro regimes, 31 Shenwan industry heat & news-vs-ETF divergence, 6 cross-market industry chains, portfolio hidden crowding & risk screening, and strictly Point-in-Time historical event streams without lookahead bias.

## Core Invariants
- **Zero subjective buy/sell advice**: All signals are objective facts or deterministic rule-derived indicators (`rules/*.toml`); raw sentiment must never be used blindly as a chase-high signal.
- **Strict Point-in-Time (`captured_at`)**: Historical queries MUST filter by `captured_at <= as_of_cutoff` (UTC+08:00), never `published_at`.
- **Explicit Missing Data**: Missing quotes/metrics remain `null` with `missing_reason`; never assume missing equals `0.0`.
- **Zero-dependency Read-Only Fallback**: Local `EVENT_RADAR_API_DIR` / `EVENT_RADAR_DATA_DIR` takes priority, automatically falling back to `EVENT_RADAR_API_BASE_URL` (public static `api/v1/`).

## Standardized Read-Only MCP Tools (`--read-only`)
1. `radar_get_snapshot(date?, include_calendar?)`: Overseas risk gate (10 global indicators), market weather, plain summary, 7 macro super-sectors, top risk alerts, and 7-day forward calendar.
2. `radar_get_industry_heat(date?, sort_by?)`: All 31 Shenwan Level-1 industries ranked by `divergence_abs`, `divergence_desc`, `divergence_asc`, `heat`, `sentiment`, `etf_pct_chg`, or `event_count`.
3. `radar_query_chains(symbol?, chain_id?)`: O(1) reverse lookup by standardized code (`600000.SH` / `000001.SZ` / `0981.HK` / `NVDA`) or full upstream-to-downstream chain breakdown across all 6 chains.
4. `radar_screen_portfolio_risk(symbols, date?, lookback_days?)`: One-shot basket audit returning:
   - Hidden chain-crowding penetration (detects stocks spanning distinct SW industries yet concentrated in the same chain);
   - Direct symbol & chain-spillover negative/shock alerts over the last N days;
   - Current overseas risk gate & high-importance 7-day macro calendar.
5. `radar_query_events_pit(start_date, end_date, as_of_cutoff?, symbol?, industry?, chain_id?, limit?)`: Strictly PIT-clamped event stream retrieval from monthly `api/v1/events_pit/{YYYY-MM}.jsonl`.
6. `radar_get_pit_stats()`: Objective PIT L2 empirical verification (hit rate, T+1/T+3 excess returns, scoring v2 RankIC, and decay curves) with anti-misuse notice.
7. `radar_get_ai_judgment()`: Latest scheduled deep AI research judgment (stance, core themes, policy/catalyst chain transmission, divergence watch, risk checklist, and falsifiable watchpoints).

## Static Export & Research CLI
```bash
# Export standardized api/v1/ (also runs automatically at end of build-views)
python3 -m event_radar export-api --data-dir /path/to/event-radar-data --mirror-dir /path/to/shared

# Run thin read-only STDIO MCP (local-first, remote static URL fallback)
python3 -m event_radar mcp --read-only --api-dir /path/to/api/v1 --api-base-url https://<owner>.github.io/<data-repo>/api/v1
```
