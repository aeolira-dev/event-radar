---
name: event-radar
description: >-
  Query PIT-safe global and A-share financial intelligence via Event Radar MCP tools:
  overseas risk gate, 7 macro super-sectors, 31 Shenwan industry heat/divergence,
  6 cross-market supply chains, portfolio hidden crowding & risk screening, scheduled
  AI judgment, and strict PIT pre-open quantitative forecasts. Use when researching
  macro regimes, sector rotation, supply-chain impacts, portfolio risk, or historical
  financial events without lookahead bias.
---

# Event Radar

Use the bundled `event-radar` MCP server to perform objective, Point-in-Time (PIT) macro, industry, supply-chain, and portfolio risk research.

## Core Guardrails
- **Zero buy/sell recommendations**: All metrics are objective facts or deterministic rule-derived indicators (`rules/*.toml`). Never output trade instructions, target prices, or position sizing advice, and never treat raw news sentiment as a chase-high signal.
- **Strict Point-in-Time (`captured_at`)**: Historical event queries MUST enforce `captured_at <= as_of_cutoff` (`UTC+08:00`), never `published_at`.
- **Explicit missing data**: Preserve `null` and `missing_reason` whenever a quote or snapshot is unavailable; never fabricate or substitute `0.0`.
- **Distinguish A-share linkage**: Clearly separate `direct_company` and `core_supply_chain` catalysts from `theme_only` overseas headlines.

## Standardized Read-Only MCP Tools (9 tools, always available)
1. `radar_get_pre_open_brief()`: Ultra-compact (3–6 KB) pre-aggregated pre-open brief (`api/v1/pre_open_brief.json`) with readiness gate (`meta`), overseas risk gate & overnight quotes, 5-index/sector forecast summary, AI pre-open summary, top-5 divergent industries, top-5 24h risks (dual timestamps), and top-5 high-importance 7-day calendar. Use this first for latency-sensitive morning reviews.
2. `radar_get_snapshot(date?, include_calendar?)`: Overseas risk gate (10 global indicators), market weather, plain summary, 7 A-share macro super-sectors, top risk alerts, and 7-day forward calendar.
3. `radar_get_pre_open_forecast(compact?, include_all_sw?)`: Strict PIT pre-open broad-market (CSI300/SHCOMP/CYB/CSI1000/STAR50) and industry rotation forecast with OOS accuracy scorecard (`compact=true, include_all_sw=false` by default < 15 KB; pass `compact=false` for full raw object).
4. `radar_get_ai_judgment()`: Latest scheduled deep AI research judgment (plain summary, stance, core themes, policy transmission, expectation gaps, risk checklist, and falsifiable watchpoints).
5. `radar_get_industry_heat(date?, sort_by?, top_n?, compact?)`: Shenwan Level-1 industries ranked by `divergence_abs`, `divergence_desc`, `divergence_asc`, `heat`, `sentiment`, `etf_pct_chg`, or `event_count` (`top_n=10, compact=true` by default < 12 KB; pass `top_n=31, compact=false` for all 31 full rows).
6. `radar_query_chains(symbol?, chain_id?)`: O(1) reverse lookup by standardized security code (`600000.SH` / `000001.SZ` / `0981.HK` / `NVDA`) or full upstream-to-downstream structure across all 6 supply chains.
7. `radar_screen_portfolio_risk(symbols, date?, lookback_days?, compact?)`: One-shot basket audit detecting cross-industry hidden chain crowding, direct & spillover negative/shock alerts (pass `compact=true` to strip verbose snippets for fast trading windows), and overseas risk gate + high-importance 7-day calendar.
8. `radar_query_events_pit(start_date, end_date, as_of_cutoff?, symbol?, industry?, chain_id?, limit?)`: Strictly PIT-clamped monthly event stream (`captured_at <= as_of_cutoff`).
9. `radar_get_pit_stats()`: Objective PIT L2 empirical accuracy (hit rate, T+1/T+3 excess returns, `scoring-v2` RankIC, and decay curves) with anti-misuse notice.

## Additional Local Archive Tools (when `EVENT_RADAR_DATA_SOURCE` points to a local `event-radar-data` clone)
- `list_events`, `render_digest`, `daily_brief`, `live_quotes`, `impact_report`, `get_macro_sector_signals`, `get_pre_open_forecast`, `score_replay`, `export_quant_factors` (in-memory JSON in no-write plugin mode), `source_scorecard`.

## Research Playbooks & Parameters
For step-by-step multi-tool analyst playbooks (pre-open checkup, portfolio crowding & risk audit, and policy/supply-chain deep dive), read [references/workflows.md](references/workflows.md).
