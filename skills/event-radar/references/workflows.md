# Event Radar Research Playbooks

## 1. Pre-Open 3-Minute Market Checkup
Recommended tool sequence:
1. `radar_get_pre_open_brief()` — one-shot ultra-compact (3–6 KB) pre-open checkup: verify `meta.forecast_ready` & `meta.ai_judgment_ready`, read overseas risk gate & overnight quotes, 5-index/sector forecast summary, AI pre-open summary, top-5 divergent industries, top-5 24h risks, and high-importance 7-day calendar.
2. Drill down only if deeper detail is needed:
   - `radar_get_pre_open_forecast(compact=true, include_all_sw=false)` — full 5-index intraday path, 7 macro super-sectors, SW top/bottom summary, and OOS scorecard (< 15 KB).
   - `radar_get_ai_judgment()` — full scheduled deep AI research stance, core themes, expectation gaps, and falsifiable watchpoints.
   - `radar_get_industry_heat(sort_by="divergence_abs", top_n=10, compact=true)` — top 10 Shenwan Level-1 industries where news heat/sentiment diverges most sharply from actual ETF tape (< 12 KB).

Output checklist:
- Overseas risk gate state and overnight macro anchor moves (explicitly note any `null` / `missing_reason`).
- Broad-market pre-open forecast vs scheduled AI judgment alignment or disagreement.
- Top news-vs-tape divergence industries (flag overheated gap-fade risk vs quiet early strength).
- High-importance 7-day calendar items and falsifiable intraday watchpoints.

## 2. Portfolio / Watchlist Risk & Hidden Crowding Audit
Recommended tool sequence:
1. `radar_screen_portfolio_risk(symbols=[...], lookback_days=7)` — normalize codes (`600000.SH`, `000001.SZ`, `0981.HK`, `NVDA`), expose hidden chain crowding across distinct Shenwan industries, and collect direct + spillover risk alerts.
2. `radar_query_chains(chain_id=...)` — for any crowded chain flagged in step 1, inspect upstream/midstream/downstream bottleneck stages and representative ETFs.

Output checklist:
- Hidden chain concentration: highlight stocks sitting in different Shenwan Level-1 sectors that actually share the same supply-chain driver.
- Direct company risks vs upstream/downstream spillover risks with exact `captured_at` (`UTC+08:00`) and `confirmation_level`.
- Macro risk gate and 7-day calendar exposure plus falsifiable monitoring signals.

## 3. Policy or Catalyst Supply-Chain Deep Dive (Strict PIT)
Recommended tool sequence:
1. `radar_query_events_pit(start_date=..., end_date=..., as_of_cutoff=..., industry=..., chain_id=...)` — reconstruct chronological objective timeline strictly clamped by `captured_at <= as_of_cutoff`.
2. `radar_query_chains(chain_id=...)` — map affected upstream, midstream, and downstream nodes.
3. `radar_get_pit_stats()` — ground timing expectations in empirical L2 T+1 / T+3 / T+5 impulse decay statistics rather than intuition.

Output checklist:
- Objective event timeline ordered by `captured_at`, noting `source_tier` and `confirmation_level`.
- Differentiated upstream/midstream/downstream transmission and lag.
- Empirical 1–3 day impulse vs 1–2 week swing rhythm and clear falsification criteria.
