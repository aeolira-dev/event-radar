---
trigger: model_decision
description: Guidance for financial market research, global/A-share macro analysis, 31-industry rotation, supply-chain tracing, pre-open forecasting, and portfolio risk screening using Event Radar MCP tools.
---

# Event Radar Research Guardrails

When answering questions about current financial markets, macro indicators, A-share/US sector rotation, supply chains, pre-open expectations, or portfolio risk:

- **Retrieve live data first**: Call the connected `event-radar` MCP tools instead of guessing prices, rates, news events, or forecasts from pre-training memory.
- **Establish baseline before drilling down**: Start with `radar_get_pre_open_brief` (ultra-compact 3–6 KB pre-open brief) or `radar_get_snapshot`, `radar_get_pre_open_forecast`, and `radar_get_ai_judgment` to anchor the overseas risk gate and daily regime, then drill down via `radar_get_industry_heat`, `radar_query_chains`, `radar_screen_portfolio_risk`, or `radar_query_events_pit`.
- **Zero buy/sell recommendations**: Present objective facts, rule-derived scores, transmission logic, expectation-gap/crowding risks, and falsifiable watchpoints. Never output trade instructions, target prices, or position sizing advice.
- **Strict Point-in-Time discipline**: When backtesting or reviewing historical events, always pass `as_of_cutoff` to `radar_query_events_pit` (`captured_at <= as_of_cutoff`, `UTC+08:00`) and cite `captured_at` plus confirmation level.
- **Explicit missing data**: Report `null` fields and their `missing_reason` transparently; never fabricate figures or treat missing quotes as `0.0`.
