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
- **Never** hardcode time-sensitive retail prices, AI API rates, or model lineups from memory; wire live sources or L0 extraction via `event_radar/product_prices.py`, declare `data_verified_at` / `max_stale_days` / `live_feed_key` / `official_source_url` in `rules/products/*.toml`, and follow `docs/freshness_and_live_data.md`.

## Quick CLI Commands

```bash
# Check configuration health (never prints secrets)
python3 -m event_radar doctor

# Collect into an isolated local data directory (dry-run notifications)
python3 -m event_radar collect --data-dir /path/to/event-radar-data --dry-run

# Render human-readable daily Markdown digest
python3 -m event_radar digest --data-dir /path/to/event-radar-data --date 2026-12-09

# Align one sector at a time against external daily bars (CSV / JSONL / Parquet)
python3 -m event_radar label-impulse \
  --data-dir /path/to/event-radar-data \
  --market-data /path/to/etf_daily.csv \
  --sector 半导体 \
  --write-l2

# Zero-LLM deterministic scoring rule replay
python3 -m event_radar score-replay \
  --data-dir /path/to/event-radar-data \
  --rules rules/scoring_v1.toml \
  --group-by event_type
```

## MCP Tools (via `python3 -m event_radar mcp`)
- `list_events`: filter L0+L1 records by date range, sector, `event_type`, or `a_share_link_level`.
- `render_digest`: generate Markdown daily/morning/evening digest.
- `score_replay`: zero-recompute rule replay over L1+L2 archives.
- `collect_now`: trigger a single collection cycle (defaults to `dry_run=true`).
