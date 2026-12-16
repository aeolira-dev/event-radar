---
name: event-radar
description: Query PIT dual-timestamp financial/tech event archives (L0/L1/L2), render daily Markdown briefings, run sector-first market impulse alignment, and replay deterministic scoring rules without LLM lookahead.
---

# event-radar Skill

Use `event-radar` when researching financial/tech breaking events, rendering daily Markdown briefings from archived `.jsonl` files, aligning historical events with external daily OHLCV bars, or replaying deterministic `rules/scoring_*.toml` rule tables.

## Core Invariants
- **Never** invent subjective bullish/bearish scores in L1; keep L1 strictly objective.
- **Always** align L2 market reactions using `captured_at` (UTC+08:00), never `published_at`.
- **Never** commit personal watchlists, raw fulltexts, binary databases, or secrets into public repos.
- **Never** hardcode time-sensitive market prices, rates, or benchmark figures from memory; pull live global macro, US/CN ETF, and futures quotes via `event_radar/quotes.py` into derived `views/quotes.json` and `views/price_history.json`.

## Quick CLI Commands

```bash
# Check configuration health (never prints secrets)
python3 -m event_radar doctor

# Collect into an isolated local data directory (dry-run notifications)
python3 -m event_radar collect --data-dir /path/to/event-radar-data --dry-run

# Render human-readable daily Markdown digest
python3 -m event_radar digest --data-dir /path/to/event-radar-data --date 2026-12-09

# Align against built-in views/price_history.json (A-share 6 benchmarks + US 5 benchmarks)
python3 -m event_radar label-impulse \
  --data-dir /path/to/event-radar-data \
  --from-price-history \
  --write-l2

# Zero-LLM deterministic scoring v2 replay with RankIC & empirical T+1/T+3/T+5 decay curves
python3 -m event_radar score-replay \
  --data-dir /path/to/event-radar-data \
  --rules rules/scoring_v2.toml \
  --group-by score_bucket \
  --decay-curve

# Export strict PIT daily quantitative factor panels (31-sector + stock-level CSV/JSONL/Parquet)
python3 -m event_radar export-factors \
  --data-dir /path/to/event-radar-data \
  --out-dir /tmp/er_factors \
  --cutoff pre_open \
  --format csv

# Zero-LLM verifiable-timestamp historical structured backfill (strict PIT 20:00+08:00)
python3 -m event_radar backfill-history \
  --data-dir /path/to/event-radar-data \
  --date-from 2026-10-01 \
  --date-to 2026-12-14
# Export standardized read-only api/v1/ static contracts (also runs automatically in build-views)
python3 -m event_radar export-api \
  --data-dir /path/to/event-radar-data \
  --mirror-dir /path/to/shared

# Run scheduled AI deep research judgment (defaults to gemini-4-hydrogen) & inspect prompt templates
python3 -m event_radar ai-judge --data-dir /path/to/event-radar-data --window auto
python3 -m event_radar prompts --list
```

## MCP Tools (via `uv run --no-project python scripts/run_mcp.py --auto-source --no-write` or `python3 -m event_radar mcp [--read-only]`)
### Standardized Read-Only Tools (9 tools, exposed in `--read-only` & remote URL mode)
- `radar_get_pre_open_brief`: ultra-compact (3–6 KB) pre-aggregated pre-open brief (`api/v1/pre_open_brief.json`) with readiness gate, overseas quotes, 5-index/sector forecast summary, AI pre-open summary, top-5 divergent industries, top-5 24h risks (dual timestamps), and top-5 high-importance 7d calendar.
- `radar_get_snapshot`: overseas risk gate (10 indicators), market weather, 7 macro super-sectors & 7-day calendar.
- `radar_get_pre_open_forecast`: strict PIT pre-open broad-market & sector rotation forecast (`api/v1/pre_open_forecast.json`, defaults to `compact=true, include_all_sw=false` < 15 KB; set `compact=false` for full raw object).
- `radar_get_industry_heat`: Shenwan Level-1 industries ranked by news-vs-ETF divergence, heat multiplier, sentiment, or ETF return (defaults to `top_n=10, compact=true` < 12 KB; pass `top_n=31, compact=false` for full 31-industry structure).
- `radar_query_chains`: O(1) reverse lookup by standardized code (`600000.SH`/`000001.SZ`/`NVDA`) or full 6-chain structure.
- `radar_screen_portfolio_risk`: hidden chain-crowding penetration + N-day negative/shock risk screening + macro gate & calendar (optional `compact=true` trims verbose risk snippets for fast trading windows).
- `radar_query_events_pit`: strict PIT (`captured_at <= as_of_cutoff`) monthly event stream query with zero lookahead.
- `radar_get_pit_stats`: objective PIT L2 empirical accuracy & return stats with anti-misuse warning.
- `radar_get_ai_judgment`: latest scheduled deep AI research judgment (stance, core themes, policy transmission, divergence watch, risk checklist & falsifiable watchpoints).

### Full Research & Archive Tools (local archive mode)
- `list_events`: filter L0+L1 records by date range, sector, `event_type`, or `a_share_link_level`.
- `render_digest`: generate Markdown daily/morning/evening digest.
- `score_replay`: zero-recompute rule replay over L1+L2 archives with Spearman RankIC, multi-benchmark excess returns, `magnitude_tier`/`source_tier` grouping, and optional `decay_curve=true`.
- `export_quant_factors`: build strict PIT daily 31-sector & stock-level factor panels (top bullish/bearish sectors, risk-vetoed stocks, optional CSV/JSONL/Parquet export).
- `get_macro_sector_signals`: top-down A-share Macro Super-Sector rotation & dual-horizon signals (1~3d pulse + 3~10d swing).
- `impact_report`: 31-sector sentiment vs live ETF alignment, supply-chain shock radar, and PIT empirical summary.
- `source_scorecard`: per-source signal/noise and L2 excess hit-rate scorecard.
- `daily_brief` / `live_quotes`: plain-language daily briefing and derived live market quotes snapshot.
- `collect_now`: trigger a single collection cycle (defaults to `dry_run=true`; disabled in `--read-only` mode).


