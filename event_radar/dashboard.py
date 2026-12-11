"""Zero-LLM standalone interactive HTML macro-first sentiment dashboard generator (unified warm editorial UI)."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from event_radar.config import SectorMap
from event_radar.impact import build_market_impact_report
from event_radar.models import L0Event, L1Fact, now_utc8_iso
from event_radar.quotes import load_macro_quotes_snapshot, load_price_history_snapshot
from event_radar.sentiment import compute_market_sentiment, load_sentiment_rules
from event_radar.sessions import build_session_window_spec, filter_pairs_for_window
from event_radar.storage import JsonlArchiveStore

_MACRO_PULSE_KEYS: tuple[tuple[str, str], ...] = (
    ("CSI300", "沪深 300"),
    ("SHCOMP", "上证指数"),
    ("HSTECH", "恒生科技 ETF"),
    ("NDX", "纳指综合"),
    ("SOX", "费城半导体"),
    ("NVDA", "英伟达 NVDA"),
    ("TSM", "台积电 TSM"),
    ("VIX", "恐慌 VIX"),
    ("US10Y", "10Y 美债"),
    ("USDCNH", "离岸人民币"),
    ("BRENT", "布伦特原油"),
    ("XAU", "COMEX 黄金"),
)

_DASHBOARD_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>Event Radar · 宏观定调与分行业情绪看板（UTC+8）</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><text y='24' font-size='24'>📊</text></svg>" />
  <style>
    /* Unified Warm Editorial Paper & Warm Charcoal Design System (100% synced with index.html & chains.html) */
    :root, :root[data-theme="light"] {
      --bg: #f6f4ef;
      --paper: #efeae1;
      --card: #ffffff;
      --card-glass: rgba(255, 255, 255, 0.90);
      --border: rgba(28, 25, 20, 0.09);
      --border-strong: rgba(28, 25, 20, 0.16);
      --text: #1c1914;
      --text-2: #575249;
      --muted: #8a8377;
      --accent: #c95628;
      --accent-soft: rgba(201, 86, 40, 0.11);
      --accent-2: #1d5b96;
      --blue-soft: rgba(29, 91, 150, 0.11);
      --bull: #15803d;
      --bull-soft: rgba(21, 128, 61, 0.11);
      --bear: #c2392d;
      --bear-soft: rgba(194, 57, 45, 0.11);
      --warn: #b4690e;
      --warn-soft: rgba(180, 105, 14, 0.12);
      --shadow-sm: 0 2px 8px rgba(28, 25, 20, 0.045);
      --shadow-md: 0 12px 32px rgba(28, 25, 20, 0.075);
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      --sans: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Segoe UI", "Microsoft YaHei", sans-serif;
    }
    :root[data-theme="dark"] {
      --bg: #121417;
      --paper: #191d22;
      --card: #1f242b;
      --card-glass: rgba(31, 36, 43, 0.90);
      --border: rgba(244, 240, 232, 0.09);
      --border-strong: rgba(244, 240, 232, 0.18);
      --text: #f1ede6;
      --text-2: #b9b2a7;
      --muted: #827c72;
      --accent: #e0764a;
      --accent-soft: rgba(224, 118, 74, 0.16);
      --accent-2: #62a5e8;
      --blue-soft: rgba(98, 165, 232, 0.15);
      --bull: #34d399;
      --bull-soft: rgba(52, 211, 153, 0.16);
      --bear: #f87171;
      --bear-soft: rgba(248, 113, 113, 0.16);
      --warn: #fbbf24;
      --warn-soft: rgba(251, 191, 36, 0.16);
      --shadow-sm: 0 2px 10px rgba(0, 0, 0, 0.28);
      --shadow-md: 0 16px 38px rgba(0, 0, 0, 0.45);
    }

    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 0 0 48px;
      background: var(--bg);
      color: var(--text);
      font-family: var(--sans);
      font-size: 14px;
      line-height: 1.55;
      -webkit-font-smoothing: antialiased;
    }
    .page { max-width: 1360px; margin: 0 auto; padding: 14px 18px 0; display: flex; flex-direction: column; gap: 14px; }
    .mono { font-family: var(--mono); font-variant-numeric: tabular-nums; }
    .muted { color: var(--muted); }
    .row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .grp { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }

    /* Unified Editorial Top Bar */
    .topbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 2px 2px 4px; }
    .brand { display: flex; align-items: center; gap: 9px; font-weight: 700; font-size: 15px; letter-spacing: -0.01em; }
    .brand-mark {
      width: 28px; height: 28px; border-radius: 9px;
      background: var(--card); border: 1px solid var(--border); box-shadow: var(--shadow-sm);
      display: inline-flex; align-items: center; justify-content: center; font-size: 15px;
    }
    .nav-btn {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 6px 13px; border-radius: 999px;
      border: 1px solid var(--border); background: var(--card); color: var(--text-2);
      font-size: 12.5px; font-weight: 600; text-decoration: none; cursor: pointer;
      box-shadow: var(--shadow-sm); transition: all 0.14s ease;
    }
    .nav-btn:hover { border-color: var(--border-strong); color: var(--text); transform: translateY(-1px); }
    .nav-btn.primary { background: var(--text); color: var(--bg); border-color: var(--text); }
    .nav-btn.on { background: var(--accent-soft); color: var(--accent); border-color: var(--accent); }

    /* Hero Editorial Header */
    .hero-head { padding: 4px 2px 2px; display: flex; flex-direction: column; gap: 6px; }
    .hero-title { margin: 0; font-size: clamp(22px, 2.8vw, 31px); font-weight: 800; letter-spacing: -0.025em; line-height: 1.22; }
    .hero-title .accent { color: var(--accent); }
    .hero-sub { font-size: 13px; color: var(--text-2); display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }

    /* Shared Editorial Section Cards */
    .section-card {
      background: var(--card); border: 1px solid var(--border); border-radius: 18px;
      padding: 16px 20px; box-shadow: var(--shadow-sm);
    }
    h2 { margin: 0; font-size: 16px; font-weight: 700; }
    .sub { font-size: 12.5px; color: var(--muted); margin-top: 2px; }

    .badge {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 3px 9px; border-radius: 999px; font-size: 12px; font-weight: 600;
      background: var(--paper); color: var(--text-2); white-space: nowrap; border: 1px solid transparent;
    }
    .badge.bull { background: var(--bull-soft); color: var(--bull); }
    .badge.bear { background: var(--bear-soft); color: var(--bear); }
    .badge.warn { background: var(--warn-soft); color: var(--warn); }
    .badge.info { background: var(--blue-soft); color: var(--accent-2); }
    .badge.warm { background: var(--accent-soft); color: var(--accent); }

    /* Integrated Control & Clock Strip */
    .ctrl-bar {
      background: var(--card); border: 1px solid var(--border); border-radius: 16px;
      padding: 12px 16px; box-shadow: var(--shadow-sm);
      display: flex; flex-direction: column; gap: 10px;
    }
    select.ctrl-select {
      appearance: none; background: var(--paper); color: var(--text);
      border: 1px solid var(--border); border-radius: 999px;
      padding: 6px 14px; font-size: 12.5px; font-weight: 600; cursor: pointer;
    }
    .seg {
      display: inline-flex; flex-wrap: wrap; background: var(--paper); border: 1px solid var(--border);
      border-radius: 999px; padding: 2px; gap: 2px;
    }
    .seg button {
      border: 0; background: transparent; color: var(--text-2);
      padding: 4px 11px; border-radius: 999px; font-size: 12px; font-weight: 600; cursor: pointer;
      transition: all 0.14s ease;
    }
    .seg button.active { background: var(--text); color: var(--bg); }
    .clock-strip {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;
      padding: 8px 12px; border-radius: 12px; background: var(--paper); border: 1px solid var(--border);
      font-size: 12px; color: var(--text-2);
    }

    /* Macro Verdict & 6-Pillar Weather Engine */
    .macro-verdict {
      padding: 13px 16px; border-radius: 14px;
      background: linear-gradient(135deg, var(--accent-soft), var(--paper));
      border: 1px solid var(--border-strong);
      display: flex; flex-direction: column; gap: 8px;
    }
    .verdict-text { font-size: 13.5px; color: var(--text); line-height: 1.6; font-weight: 500; }

    /* 12-Tile Live Global & A-Share Benchmark Tape */
    .pulse-grid {
      display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 8px; margin-top: 12px;
    }
    @media (max-width: 1120px) { .pulse-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); } }
    @media (max-width: 640px) { .pulse-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .pulse-tile {
      background: var(--paper); border: 1px solid var(--border); border-radius: 12px;
      padding: 9px 11px; display: flex; flex-direction: column; gap: 3px;
      text-decoration: none; color: inherit; transition: border-color 0.14s ease, transform 0.14s ease;
    }
    .pulse-tile:hover { border-color: var(--accent); transform: translateY(-1px); }
    .pulse-lbl { font-size: 11.5px; color: var(--muted); font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .pulse-val { font-family: var(--mono); font-size: 15px; font-weight: 800; color: var(--text); }
    .pulse-chg { font-family: var(--mono); font-size: 11.5px; font-weight: 700; display: flex; align-items: center; justify-content: space-between; gap: 4px; }

    /* 6-Pillar Macro Drivers */
    .pillars-grid {
      display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; margin-top: 12px;
    }
    @media (max-width: 980px) { .pillars-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    @media (max-width: 620px) { .pillars-grid { grid-template-columns: 1fr; } }
    .pillar-card {
      text-align: left; width: 100%; cursor: pointer;
      background: var(--paper); border: 1px solid var(--border); border-radius: 14px;
      padding: 12px 14px; display: flex; flex-direction: column; gap: 7px;
      transition: all 0.14s ease; color: inherit; font-family: inherit;
    }
    .pillar-card:hover { border-color: var(--accent); background: var(--card); box-shadow: var(--shadow-sm); transform: translateY(-1px); }
    .pillar-card.selected { border-color: var(--accent); background: var(--card); box-shadow: 0 0 0 2px var(--accent-soft); }
    .pillar-head { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
    .pillar-name { font-size: 13.5px; font-weight: 700; display: flex; align-items: center; gap: 6px; }
    .pillar-lead {
      font-size: 12.5px; color: var(--text-2); line-height: 1.48;
      display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
    }
    .pillar-foot { display: flex; align-items: center; justify-content: space-between; font-size: 11.5px; color: var(--muted); }

    /* KPI Row */
    .kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }
    @media (max-width: 780px) { .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .kpi {
      background: var(--paper); border: 1px solid var(--border); border-radius: 14px;
      padding: 11px 14px;
    }
    .kpi-label { font-size: 12px; color: var(--muted); font-weight: 600; }
    .kpi-val { font-size: 21px; font-weight: 800; font-family: var(--mono); font-variant-numeric: tabular-nums; margin-top: 3px; }
    .kpi-sub { font-size: 11.5px; color: var(--muted); margin-top: 3px; }

    /* Shock Radar & Supply-Chain Role Penetration */
    .shock-grid {
      display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; margin-top: 12px;
    }
    @media (max-width: 880px) { .shock-grid { grid-template-columns: 1fr; } }
    .shock-card {
      background: var(--paper); border: 1px solid var(--border); border-radius: 14px;
      padding: 12px 14px; display: flex; flex-direction: column; gap: 8px;
      border-left: 3.5px solid var(--accent); transition: border-color 0.14s ease, box-shadow 0.14s ease;
    }
    .shock-card.neg { border-left-color: var(--bear); }
    .shock-card.pos { border-left-color: var(--bull); }
    .shock-card:hover { box-shadow: var(--shadow-sm); border-color: var(--border-strong); }
    .shock-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px; }
    .shock-title { font-weight: 700; font-size: 13.5px; color: var(--text); text-decoration: none; line-height: 1.45; }
    .shock-title:hover { color: var(--accent); text-decoration: underline; }
    .role-banner {
      background: var(--card); border: 1px solid var(--border); border-radius: 10px;
      padding: 7px 10px; font-size: 12px; color: var(--text-2);
      display: flex; flex-wrap: wrap; align-items: center; gap: 6px;
    }
    .role-banner strong { color: var(--text); }
    .stk-chip {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 2px 8px; border-radius: 8px; background: var(--card);
      border: 1px solid var(--border-strong); font-size: 11.5px; font-weight: 600;
      font-family: var(--mono); color: var(--text);
    }
    .mat-pill { font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 999px; }
    .mat-pill.halt { background: var(--bear-soft); color: var(--bear); }
    .mat-pill.contained { background: var(--bull-soft); color: var(--bull); }
    .attr-line {
      margin-top: 4px; padding: 6px 10px; border-radius: 10px;
      background: var(--card); border: 1px solid var(--border);
      font-size: 12px; color: var(--text-2); font-family: var(--sans);
    }

    /* Schedule Collapsible Panel */
    .sched-panel { display: none; padding-top: 10px; border-top: 1px solid var(--border); }
    .sched-panel.open { display: block; }
    .sched-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; margin-top: 8px; }
    @media (max-width: 760px) { .sched-grid { grid-template-columns: 1fr; } }
    .sched-item {
      border: 1px solid var(--border); border-radius: 12px; padding: 9px 11px;
      background: var(--paper); font-size: 12px;
    }
    .sched-item.now { border-color: var(--accent); background: var(--accent-soft); }
    .sched-time { font-family: var(--mono); font-weight: 700; color: var(--text); }
    .sched-desc { color: var(--muted); margin-top: 2px; }

    /* Dual Bar & ETF Alignment Matrix */
    .bar-head, .bar-row {
      display: grid; grid-template-columns: 235px 1fr 78px 108px 118px; align-items: center; gap: 10px;
    }
    @media (max-width: 820px) {
      .bar-head, .bar-row { grid-template-columns: 145px 1fr 62px 84px; gap: 6px; }
      .hide-md { display: none !important; }
    }
    @media (max-width: 580px) {
      .bar-head, .bar-row { grid-template-columns: 120px 1fr 54px; gap: 6px; }
      .hide-sm { display: none !important; }
    }
    .bar-head { font-size: 12px; color: var(--muted); padding: 0 10px 8px; font-weight: 600; }
    .bar-head-mid { display: flex; justify-content: space-between; padding: 0 4px; }
    .bar-row {
      width: 100%; border: 1px solid transparent; background: transparent; color: inherit;
      text-align: left; padding: 8px 10px; border-radius: 11px; cursor: pointer;
      transition: background 0.12s ease, border-color 0.12s ease; font-family: inherit;
    }
    .bar-row:hover { background: var(--paper); }
    .bar-row.selected { background: var(--accent-soft); border-color: var(--accent); }
    .bar-row.pinned { background: var(--paper); border-color: var(--border); }
    .bar-row.pinned.selected { border-color: var(--accent); background: var(--accent-soft); }
    .pin-tag {
      display: inline-block; font-size: 10px; font-weight: 700; padding: 1px 6px;
      border-radius: 999px; background: var(--accent); color: #ffffff;
      margin-right: 5px; vertical-align: 1px;
    }
    .macro-divider { height: 1px; background: var(--border); margin: 8px 10px 10px; }
    .sec-name { font-weight: 700; font-size: 13.5px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .sec-etf { font-size: 11px; color: var(--muted); font-family: var(--mono); }
    .etf-cell { text-align: right; font-family: var(--mono); font-variant-numeric: tabular-nums; line-height: 1.25; }
    .etf-5d { font-size: 10.5px; color: var(--muted); }
    .dual-track { display: grid; grid-template-columns: 1fr 1px 1fr; align-items: center; gap: 2px; }
    .track-left, .track-right {
      height: 18px; background: var(--paper); border: 1px solid var(--border); overflow: hidden; display: flex;
    }
    .track-left { justify-content: flex-end; border-radius: 6px 0 0 6px; border-right: 0; }
    .track-right { justify-content: flex-start; border-radius: 0 6px 6px 0; border-left: 0; }
    .axis-mid { width: 1px; height: 22px; background: var(--muted); opacity: 0.45; }
    .fill-bear { height: 100%; background: var(--bear); opacity: 0.86; transition: width 0.25s ease; }
    .fill-bull { height: 100%; background: var(--bull); opacity: 0.86; transition: width 0.25s ease; }
    .num { font-family: var(--mono); font-variant-numeric: tabular-nums; font-weight: 800; text-align: right; font-size: 13.5px; }
    .c-bull { color: var(--bull); }
    .c-bear { color: var(--bear); }
    .c-warn { color: var(--warn); }

    .donut-grid { display: grid; grid-template-columns: 220px 1fr; gap: 18px; align-items: start; }
    @media (max-width: 680px) { .donut-grid { grid-template-columns: 1fr; } }
    .donut-wrap { display: flex; flex-direction: column; align-items: center; gap: 8px; padding-top: 8px; }
    .legend { display: flex; flex-wrap: wrap; justify-content: center; gap: 10px; font-size: 12px; color: var(--muted); }

    /* Zero-LLM PIT Verification Lab */
    .pit-summary-grid {
      display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 8px; margin-top: 10px;
    }
    @media (max-width: 920px) { .pit-summary-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .pit-kpi {
      background: var(--paper); border: 1px solid var(--border); border-radius: 12px; padding: 9px 12px;
    }
    .pit-kpi-lbl { font-size: 11.5px; color: var(--muted); font-weight: 600; }
    .pit-kpi-val { font-family: var(--mono); font-size: 17px; font-weight: 800; margin-top: 2px; }
    .pit-table-wrap { overflow-x: auto; margin-top: 12px; border: 1px solid var(--border); border-radius: 12px; }
    .pit-table { width: 100%; border-collapse: collapse; font-size: 12.5px; min-width: 640px; }
    .pit-table th {
      background: var(--paper); color: var(--muted); font-weight: 700; text-align: left;
      padding: 8px 11px; border-bottom: 1px solid var(--border); white-space: nowrap;
    }
    .pit-table th.r, .pit-table td.r { text-align: right; font-family: var(--mono); font-variant-numeric: tabular-nums; }
    .pit-table td { padding: 8px 11px; border-bottom: 1px solid var(--border); vertical-align: middle; }
    .pit-table tr:last-child td { border-bottom: 0; }
    .pit-table tr:hover td { background: var(--paper); }

    /* Event Stream */
    .search-box {
      background: var(--paper); border: 1px solid var(--border); color: var(--text);
      border-radius: 999px; padding: 6px 14px; font-size: 12.5px; min-width: 190px; outline: none;
    }
    .search-box:focus { border-color: var(--accent); }
    .ev-list { display: flex; flex-direction: column; gap: 8px; margin-top: 12px; }
    .ev-item {
      border: 1px solid var(--border); border-radius: 13px; padding: 11px 14px;
      background: var(--paper); display: flex; flex-direction: column; gap: 6px;
    }
    .ev-item.superseded { opacity: 0.62; border-style: dashed; }
    .ev-top { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
    .ev-title { font-weight: 600; font-size: 13.5px; color: var(--text); text-decoration: none; line-height: 1.45; }
    .ev-title:hover { color: var(--accent); text-decoration: underline; }
    .ev-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 12px; color: var(--muted); }
    .pill {
      padding: 2px 8px; border-radius: 999px; background: var(--card); border: 1px solid var(--border);
      font-size: 11px; color: var(--text-2); font-weight: 600;
    }
    .pill.fresh { background: var(--accent-soft); color: var(--accent); border-color: transparent; }
    .pill.rev { background: var(--warn-soft); color: var(--warn); border-color: transparent; }
    .pill.t1 { background: var(--blue-soft); color: var(--accent-2); border-color: transparent; }
    .pill.t2 { background: var(--bull-soft); color: var(--bull); border-color: transparent; }
    .pill.t3 { background: transparent; color: var(--muted); border-style: dashed; border-color: var(--border-strong); }
    .pill.lag { background: var(--warn-soft); color: var(--warn); border-color: transparent; }
    .pill.sc { background: var(--accent-soft); color: var(--accent); border-color: transparent; }
    .empty { padding: 28px 14px; text-align: center; color: var(--muted); font-size: 13px; }
    .footer { text-align: center; font-size: 12px; color: var(--muted); padding: 6px 0; }
  </style>
</head>
<body>
  <div class="page">
    <!-- Unified Editorial Top Navigation -->
    <header class="topbar">
      <div class="brand">
        <span class="brand-mark">🌡️</span>
        <span>Event Radar</span>
        <span id="regime-badge" class="badge">加载中</span>
        <span id="market-phase-badge" class="badge info">时间同步中</span>
      </div>
      <div class="grp">
        <a class="nav-btn" href="./index.html" title="首页：26节点全球宏观、民生与行业全景星图">🌐 全景星图</a>
        <a class="nav-btn" href="./prices.html" title="全物品价格海报墙、参考价格区间与生活商品供应链拆解">🏷️ 万物价格墙</a>
        <a class="nav-btn" href="./chains.html" title="按行业大类浏览特定产业链深度介绍专页">🧬 产业链手册</a>
        <span class="nav-btn primary">🌡️ 每日冷暖榜</span>
        <button id="theme-btn" class="nav-btn" type="button" onclick="toggleTheme()" title="切换浅色纸面 / 深色炭黑">🌓</button>
      </div>
    </header>

    <!-- Editorial Hero Header -->
    <section class="hero-head">
      <h1 class="hero-title">先看大盘宏观风向，<span class="accent">再看各行业好坏消息。</span></h1>
      <div class="hero-sub">
        <span id="session-target-text">🎯 交易时段加载中…</span>
        <span id="session-meta-pills" class="badge warm">规则 sentiment-v2</span>
      </div>
    </section>

    <!-- Controls & Live UTC+8 Clock Bar -->
    <section class="ctrl-bar">
      <div class="row">
        <div class="grp">
          <select id="date-select" class="ctrl-select" aria-label="选择日期"></select>
          <div class="seg" role="tablist">
            <button id="win-rolling" type="button" onclick="setWindow('rolling')" title="近5个交易日综合消息（按开盘消化逐步衰减 + 政策反转自动覆盖）">近5日综合</button>
            <button id="win-pre_open" type="button" onclick="setWindow('pre_open')" title="上一交易日15:00 ~ 今日09:25，影响今日开盘">盘前→今开</button>
            <button id="win-session_day" type="button" onclick="setWindow('session_day')" title="上一交易日15:00 ~ 今日15:00，对应今日收盘行情">今日盘面</button>
            <button id="win-post_close" type="button" onclick="setWindow('post_close')" title="今日15:00后新增，影响下一交易日开盘">盘后→明开</button>
          </div>
        </div>
        <div class="grp">
          <button id="sched-btn" type="button" class="nav-btn" onclick="toggleSchedule()">⏰ 7×24 时间表</button>
          <button id="auto-btn" type="button" class="nav-btn on" onclick="toggleAutoRefresh()">🔄 自动刷新</button>
          <button id="check-btn" type="button" class="nav-btn" onclick="checkForUpdate(true)">立即同步</button>
        </div>
      </div>

      <div class="clock-strip">
        <div class="grp" style="gap:8px;">
          <span>🕒 北京时间 (UTC+8)：<strong id="live-clock" class="mono">--:--:--</strong></span>
          <span>·</span>
          <span>数据更新：<strong id="data-updated" class="mono">-</strong></span>
          <span id="stale-badge" class="badge warn" style="display:none;"></span>
        </div>
        <div id="refresh-status" class="muted">自动检测更新中</div>
      </div>

      <div id="sched-panel" class="sched-panel">
        <div class="row">
          <strong style="font-size:13px;">⏰ 7×24 采集、交易切分与 Telegram 推送时间表（全部统一北京时间 UTC+8）</strong>
          <span class="muted" style="font-size:12px;">海外美股/美联储/大宗消息入库时自动换算为 UTC+8；高亮为当前活跃时段</span>
        </div>
        <div id="sched-grid" class="sched-grid"></div>
      </div>
    </section>

    <!-- Flagship Section 1: Macro-First Market Sentiment & Global Price Pulse -->
    <section class="section-card">
      <div class="row" style="margin-bottom:10px;">
        <div>
          <h2>🧭 宏观大环境风向 × 全球核心行情（先看大气候，再看细分行业）</h2>
          <div class="sub">汇总利率、政策、油价、汇率、地缘与科技周期六大宏观板块，搭配全球核心实时行情；点击任一卡片直接筛选新闻明细</div>
        </div>
        <div class="grp">
          <span id="macro-regime-badge" class="badge">宏观风向</span>
          <a class="nav-btn" href="./index.html" style="padding:5px 11px;font-size:12px;">🌐 打开宏观传导星图 →</a>
        </div>
      </div>

      <div class="macro-verdict">
        <div class="row">
          <div class="grp" style="gap:6px;">
            <span class="badge warm">大盘宏观 × 各行业综合速览</span>
            <span id="macro-score-pill" class="badge">宏观净分 -</span>
          </div>
          <span id="macro-pillar-hint" class="muted" style="font-size:12px;">不做主观涨跌预测 · 纯按已落地客观新闻统计</span>
        </div>
        <div id="macro-summary-text" class="verdict-text">加载宏观环境研判中…</div>
        <div id="market-attribution-line" class="attr-line" style="display:none;"></div>
      </div>

      <!-- 12-Tile Live Global & A-Share Benchmark Tape -->
      <div id="macro-pulse-grid" class="pulse-grid"></div>

      <!-- 6-Pillar Macro Drivers -->
      <div id="macro-pillars-grid" class="pillars-grid"></div>
    </section>

    <!-- Key KPI Summary Strip -->
    <section class="kpis">
      <div class="kpi">
        <div class="kpi-label">今日新消息 / 近期延续</div>
        <div id="kpi-valid" class="kpi-val">-</div>
        <div id="kpi-noise" class="kpi-sub">-</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">好消息 vs 坏消息占比</div>
        <div id="kpi-pol" class="kpi-val">-</div>
        <div id="kpi-pol-sub" class="kpi-sub">-</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">全市场情绪指数 (-100~+100)</div>
        <div id="kpi-net" class="kpi-val">-</div>
        <div id="kpi-net-sub" class="kpi-sub">-</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">最强情绪主线 / 承压方向</div>
        <div id="kpi-leaders" class="kpi-val" style="font-size:15.5px; margin-top:6px;">-</div>
        <div id="kpi-leaders-sub" class="kpi-sub">-</div>
      </div>
    </section>

    <!-- Flagship Section 2: Unexpected Shock Radar & Supply-Chain Role Penetration -->
    <section class="section-card" id="shock-radar-section">
      <div class="row" style="margin-bottom:8px;">
        <div>
          <h2>⚡ 突发冲击雷达 &amp; 产业链角色穿透（为什么一条消息砸盘/拉升某个板块）</h2>
          <div class="sub">自动穿透海外核心枢纽（如 鸿海精密=英伟达最大AI服务器代工厂 → 601138.SH 工业富联），标明实质停摆 vs 局部可控与反向对冲受益方向</div>
        </div>
        <div class="seg" title="按冲击属性过滤突发信号">
          <button id="shk-all" type="button" onclick="setShockFilter('all')">全部重磅</button>
          <button id="shk-supply" type="button" onclick="setShockFilter('supply')">🧩 链上枢纽</button>
          <button id="shk-disrupt" type="button" onclick="setShockFilter('disrupt')">🛡️ 网安/停产/管制</button>
        </div>
      </div>
      <div id="shock-radar-grid" class="shock-grid"></div>
    </section>

    <!-- Section 3: Industry Sentiment Cold/Warm Ranking x Live ETF Alignment -->
    <section class="section-card" id="sector-alignment-section">
      <div class="row" style="margin-bottom:12px;">
        <div>
          <h2>📊 各行业好坏消息冷暖榜（31 申万行业情绪指数 × 真实 ETF 涨跌对照）</h2>
          <div class="sub">左侧采用平滑非线性指数 (-100~+100) 避免低质通稿刷量失真；右侧实时对照交易所 ETF 当日/5日实盘涨跌与「共振 / 背离」状态，一眼识别情绪背离或无消息异动</div>
        </div>
        <div class="grp">
          <div class="seg" title="按情绪与实盘ETF共振状态过滤">
            <button id="align-active" type="button" onclick="setAlignFilter('active')">活跃行业</button>
            <button id="align-all31" type="button" onclick="setAlignFilter('all31')">全部31行业</button>
            <button id="align-div" type="button" onclick="setAlignFilter('div')">⚠️ 仅看背离</button>
            <button id="align-res" type="button" onclick="setAlignFilter('res')">🔥 共振兑现</button>
          </div>
          <div class="seg">
            <button id="chart-bar" type="button" onclick="setChartMode('bar')">左右对比图</button>
            <button id="chart-donut" type="button" onclick="setChartMode('donut')">占比环形图</button>
          </div>
        </div>
      </div>
      <div id="chart-stage"></div>
    </section>

    <!-- Section 4: Zero-LLM Strict PIT Empirical Shock Verification Lab -->
    <section class="section-card" id="pit-lab-section">
      <div class="row" style="margin-bottom:8px;">
        <div>
          <h2>🧪 零大模型 PIT 资讯冲击实证验证台（消息落地后 A 股 ETF 次日到底怎么走）</h2>
          <div class="sub">严格以 <code>L0.captured_at</code> 捕获时间为准，绝不读源站发布时间（09:25 前对应当日开盘，09:25 后对应次一交易日），客观统计跳空、盘中承接、T+1 收盘兑现率</div>
        </div>
        <span class="badge info">🔒 Strict PIT · Zero-LLM</span>
      </div>
      <div id="pit-summary-grid" class="pit-summary-grid"></div>
      <div class="row" style="margin-top:12px;">
        <div class="seg" title="切换实证聚合维度">
          <button id="pit-tab-shock" type="button" onclick="setPitTab('shock')">按冲击类别</button>
          <button id="pit-tab-confirm" type="button" onclick="setPitTab('confirm')">按信息确定度</button>
          <button id="pit-tab-type" type="button" onclick="setPitTab('type')">按事件类型</button>
          <button id="pit-tab-sector" type="button" onclick="setPitTab('sector')">按申万行业</button>
          <button id="pit-tab-cases" type="button" onclick="setPitTab('cases')">📌 实盘对照个案</button>
        </div>
        <span id="pit-meta-note" class="muted" style="font-size:12px;"></span>
      </div>
      <div id="pit-stage"></div>
    </section>

    <!-- Section 5: Synchronized Event Detail Stream -->
    <section class="section-card" id="detail-section">
      <div class="row" style="margin-bottom:10px;">
        <div>
          <h2 id="detail-title">📰 最新新闻与消息明细</h2>
          <div id="detail-sub" class="sub"></div>
          <div id="detail-chains" style="display:none;margin-top:8px;flex-wrap:wrap;gap:6px;align-items:center;"></div>
        </div>
        <div class="grp">
          <div class="seg" title="切换新闻排序方式">
            <button id="sort-published" type="button" onclick="setSortBy('published')">🕒 按发布时间</button>
            <button id="sort-captured" type="button" onclick="setSortBy('captured')">📥 按捕获时间</button>
            <button id="sort-weight" type="button" onclick="setSortBy('weight')">⚖️ 按影响权重</button>
          </div>
          <div class="seg" title="按信源层级过滤（一手官方/财经专线/第三方聚合）">
            <button id="tier-all" type="button" onclick="setSourceTier('all')">全部信源</button>
            <button id="tier-direct" type="button" onclick="setSourceTier('direct')">🏛️ 一手+专线</button>
          </div>
        </div>
      </div>
      <div class="row" style="margin-bottom:4px;">
        <div class="seg">
          <button id="flt-macro_ind" type="button" onclick="setPolFilter('macro_ind')">🏛️ 宏观与行业</button>
          <button id="flt-all" type="button" onclick="setPolFilter('all')">全部(含单家公司)</button>
          <button id="flt-fresh" type="button" onclick="setPolFilter('fresh')">⚡最新未开盘消息</button>
          <button id="flt-pos" type="button" onclick="setPolFilter('positive')">🟢利好</button>
          <button id="flt-neg" type="button" onclick="setPolFilter('negative')">🔴利空</button>
          <button id="flt-unexp" type="button" onclick="setPolFilter('unexpected')">🔥突发重磅</button>
        </div>
        <input id="search-input" class="search-box" type="search" placeholder="🔍 筛选关键词 / 标签 / 来源..." oninput="renderEvents()" />
      </div>
      <div id="events-stage" class="ev-list"></div>
    </section>

    <div id="footer-meta" class="footer"></div>
  </div>

  <script>
    const DATA = __EVENT_RADAR_DATA__;
    const CONFIRM_ZH = { official: "官宣", media_reported: "媒体", rumor_or_commentary: "传闻" };
    const SCOPE_ZH = { macro: "宏观", industry: "行业", company: "个股" };
    const POL_ICON = { positive: "🟢", negative: "🔴", mixed: "🟡", neutral: "⚪" };
    const TYPE_ZH = {
      earnings_surprise: "业绩超预期", major_order: "重大订单", product_launch: "新品发布",
      policy_macro: "政策宏观", industry_supply: "行业供需", exec_change: "高管变动",
      risk_negative: "风险排雷", other: "综合"
    };
    const TIER_META = {
      tier1_official: { icon: "🏛️", label: "一手官方", cls: "t1" },
      tier2_wire: { icon: "📡", label: "财经专线", cls: "t2" },
      tier3_aggregator: { icon: "🔗", label: "第三方聚合", cls: "t3" }
    };
    const PULSE_PRICE_ID = {
      US10Y: "us10y", VIX: "vix", DXY: "dxy", USDCNH: "usdcnh",
      BRENT: "brent", XAU: "xau", NDX: "ndx", CSI300: "csi300"
    };
    const PULSE_CHAIN_HREF = {
      SOX: "./chains/nvidia_ai_chain.html",
      NVDA: "./chains/nvidia_ai_chain.html",
      TSM: "./chains/nvidia_ai_chain.html",
      NDX: "./chains/ai_tech.html",
      BRENT: "./chains/crude_oil.html",
      XAU: "./chains/metals_gold.html"
    };
    const LEGACY_WIN_MAP = { full: "rolling", morning: "pre_open", evening: "post_close" };
    const VALID_WINDOWS = ["rolling", "pre_open", "session_day", "post_close"];
    const VALID_SORTS = ["published", "captured", "weight"];
    const SCHEDULE_SLOTS = [
      { id: "pre", time: "08:00 - 09:25", title: "盘前冲刺采集 + 08:30 早报推送", desc: "每15分钟抓取隔夜外盘与早间公告；08:30推送高清卡片（作用于今日 09:25 开盘）", check: (d, h, m) => d >= 1 && d <= 5 && ((h === 8) || (h === 9 && m < 25)) },
      { id: "intra", time: "09:25 - 15:00", title: "A 股盘中 15 分钟高频追踪", desc: "实时捕获盘中突发催化与自选排雷；「今日盘面」窗口严格截断于 15:00 收盘", check: (d, h, m) => d >= 1 && d <= 5 && ((h === 9 && m >= 25) || (h >= 10 && h < 15)) },
      { id: "post_quiet", time: "15:00 - 17:59", title: "盘后公告入库（归入明日预演）", desc: "15:00后新捕获公告不再混入今日盘面，自动归入下一交易日开盘预演", check: (d, h, _m) => d >= 1 && d <= 5 && h >= 15 && h < 18 },
      { id: "post_eve", time: "18:00 - 23:59", title: "晚间公告高频 + 20:30 晚报预演", desc: "每15分钟采集晚间巨潮公告与美股开盘；20:30推送下一交易日开盘预演高清卡", check: (d, h, _m) => d >= 1 && d <= 5 && h >= 18 },
      { id: "overnight", time: "00:00 - 07:59", title: "隔夜美股 / 美联储 / 币圈监控", desc: "每15分钟监控 SEC/Fed/Bloomberg/币圈，全部统一换算 UTC+8 并计入次日盘前", check: (d, h, _m) => d >= 1 && d <= 5 && h < 8 },
      { id: "weekend", time: "周六 & 周日全天", title: "周末休市冻结 · 每 30 分钟巡检", desc: "休市期间不触发交易日衰减（k=0 保持 100%），周一 08:30 早报完整呈现周末重磅", check: (d, _h, _m) => d === 0 || d === 6 }
    ];

    // Sync unified theme preference with index.html & chains.html
    try {
      const savedTheme = localStorage.getItem("er_tracker_theme");
      if (savedTheme === "light" || savedTheme === "dark") {
        document.documentElement.setAttribute("data-theme", savedTheme);
      }
    } catch (_e) {}

    let savedState = {};
    try { savedState = JSON.parse(sessionStorage.getItem("er_dash_state") || "{}"); } catch (_e) {}
    const params = new URLSearchParams(window.location.search);
    const rawWin = params.get("window") || savedState.window || "rolling";
    const normWin = LEGACY_WIN_MAP[rawWin] || rawWin;
    const explicitParamDate = params.get("date") || "";
    const latestDate = DATA.dates[0] || "";
    const initialDate = (explicitParamDate && DATA.dates.includes(explicitParamDate))
      ? explicitParamDate
      : ((savedState.followLatest === false && savedState.date && DATA.dates.includes(savedState.date))
        ? savedState.date
        : latestDate);

    const state = {
      date: initialDate,
      followLatest: !explicitParamDate && (initialDate === latestDate),
      window: VALID_WINDOWS.includes(normWin) ? normWin : "rolling",
      chartMode: savedState.chartMode === "donut" ? "donut" : "bar",
      alignFilter: savedState.alignFilter || "active",
      shockFilter: savedState.shockFilter || "all",
      pitTab: savedState.pitTab || "shock",
      selectedSector: savedState.selectedSector || null,
      selectedMacroPillar: savedState.selectedMacroPillar || null,
      polFilter: savedState.polFilter || "macro_ind",
      sortBy: VALID_SORTS.includes(savedState.sortBy) ? savedState.sortBy : "published",
      sourceTier: savedState.sourceTier === "direct" ? "direct" : "all",
      autoRefresh: savedState.autoRefresh !== false,
      nextCheckSec: 180
    };

    if (window.Telegram && window.Telegram.WebApp) {
      try {
        window.Telegram.WebApp.ready();
        window.Telegram.WebApp.expand();
        if (window.Telegram.WebApp.colorScheme === "dark") {
          document.documentElement.setAttribute("data-theme", "dark");
        } else if (window.Telegram.WebApp.colorScheme === "light") {
          document.documentElement.setAttribute("data-theme", "light");
        }
      } catch (_e) {}
    }

    function saveState() {
      try {
        sessionStorage.setItem("er_dash_state", JSON.stringify({
          date: state.date,
          followLatest: state.date === (DATA.dates[0] || ""),
          window: state.window,
          chartMode: state.chartMode,
          alignFilter: state.alignFilter,
          shockFilter: state.shockFilter,
          pitTab: state.pitTab,
          selectedSector: state.selectedSector,
          selectedMacroPillar: state.selectedMacroPillar,
          polFilter: state.polFilter,
          sortBy: state.sortBy,
          sourceTier: state.sourceTier,
          autoRefresh: state.autoRefresh
        }));
      } catch (_e) {}
    }

    function esc(str) {
      return String(str || "")
        .replace(/&/g, "&amp;").replace(/</g, "&lt;")
        .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    }

    function safeUrl(raw) {
      const s = String(raw || "").trim();
      return /^https?:\/\//i.test(s) ? s : "#";
    }

    function nowUtc8Parts() {
      const utcMs = Date.now() + new Date().getTimezoneOffset() * 60000;
      const bj = new Date(utcMs + 8 * 3600000);
      const pad = n => String(n).padStart(2, "0");
      return {
        dow: bj.getDay(),
        h: bj.getHours(),
        m: bj.getMinutes(),
        s: bj.getSeconds(),
        str: `${bj.getFullYear()}-${pad(bj.getMonth() + 1)}-${pad(bj.getDate())} ${pad(bj.getHours())}:${pad(bj.getMinutes())}:${pad(bj.getSeconds())}`
      };
    }

    function marketPhaseLabel(dow, h, m) {
      if (dow === 0 || dow === 6) return { text: "⏸ 周末休市（权重冻结）", cls: "" };
      const mins = h * 60 + m;
      if (mins < 555) return { text: "🌅 盘前等待开盘", cls: "info" };
      if (mins < 570) return { text: "🟡 集合竞价 09:15-09:30", cls: "warn" };
      if (mins <= 690) return { text: "🟢 A 股早盘交易中", cls: "bull" };
      if (mins < 780) return { text: "☕ 午间休市 11:30-13:00", cls: "" };
      if (mins <= 900) return { text: "🟢 A 股午盘交易中", cls: "bull" };
      return { text: "🔵 已收盘 · 盘后/外盘预演", cls: "info" };
    }

    let lastScheduleKey = "";
    function updateClockAndSchedule() {
      const t = nowUtc8Parts();
      document.getElementById("live-clock").textContent = t.str;
      const phase = marketPhaseLabel(t.dow, t.h, t.m);
      const badge = document.getElementById("market-phase-badge");
      badge.textContent = phase.text;
      badge.className = "badge " + phase.cls;

      const staleBadge = document.getElementById("stale-badge");
      const genMs = Date.parse(DATA.generated_at || "");
      if (staleBadge && !Number.isNaN(genMs)) {
        const lagMin = Math.floor((Date.now() - genMs) / 60000);
        if (lagMin >= 45) {
          const hrs = Math.floor(lagMin / 60);
          const mins = lagMin % 60;
          staleBadge.textContent = hrs > 0 ? `⚠️ 距上次采集 ${hrs}小时${mins}分` : `⚠️ 距上次采集 ${lagMin} 分钟`;
          staleBadge.style.display = "inline-flex";
        } else {
          staleBadge.style.display = "none";
        }
      }

      const slotKey = `${t.dow}-${t.h}-${t.m}`;
      if (slotKey !== lastScheduleKey) {
        lastScheduleKey = slotKey;
        const grid = document.getElementById("sched-grid");
        grid.innerHTML = SCHEDULE_SLOTS.map(slot => {
          const isNow = slot.check(t.dow, t.h, t.m);
          return `<div class="sched-item ${isNow ? "now" : ""}">
            <div class="sched-time">${esc(slot.time)} ${isNow ? '<span class="pin-tag">当前</span>' : ""}</div>
            <div style="font-weight:700;margin-top:2px;">${esc(slot.title)}</div>
            <div class="sched-desc">${esc(slot.desc)}</div>
          </div>`;
        }).join("");
      }

      const statusEl = document.getElementById("refresh-status");
      if (state.autoRefresh) {
        state.nextCheckSec = Math.max(0, state.nextCheckSec - 1);
        const mm = String(Math.floor(state.nextCheckSec / 60)).padStart(2, "0");
        const ss = String(state.nextCheckSec % 60).padStart(2, "0");
        statusEl.textContent = `🔄 自动检测更新 · 下次检查 ${mm}:${ss}`;
        if (state.nextCheckSec === 0) {
          state.nextCheckSec = 180;
          checkForUpdate(false);
        }
      } else {
        statusEl.textContent = "⏸ 自动刷新已暂停";
      }
    }

    async function checkForUpdate(manual) {
      const statusEl = document.getElementById("refresh-status");
      if (manual) statusEl.textContent = "⏳ 正在检查最新数据…";
      try {
        const resp = await fetch("meta.json?_t=" + Date.now(), { cache: "no-store" });
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        const meta = await resp.json();
        if (meta && meta.generated_at && meta.generated_at !== DATA.generated_at) {
          statusEl.textContent = "✨ 发现新数据，正在同步最新归档…";
          saveState();
          const nextUrl = new URL(window.location.href);
          nextUrl.searchParams.set("_v", meta.generated_at);
          window.location.replace(nextUrl.toString());
          return;
        }
        state.nextCheckSec = 180;
        if (manual) statusEl.textContent = "✅ 当前已是最新归档";
      } catch (_e) {
        state.nextCheckSec = 180;
        if (manual) statusEl.textContent = "ℹ️ 本地离线文件模式（无远程 meta.json）";
      }
    }

    function toggleAutoRefresh() {
      state.autoRefresh = !state.autoRefresh;
      if (state.autoRefresh) state.nextCheckSec = 180;
      const btn = document.getElementById("auto-btn");
      btn.classList.toggle("on", state.autoRefresh);
      btn.textContent = state.autoRefresh ? "🔄 自动刷新" : "⏸ 自动刷新";
      saveState();
      updateClockAndSchedule();
    }

    function toggleSchedule() {
      const panel = document.getElementById("sched-panel");
      const open = panel.classList.toggle("open");
      document.getElementById("sched-btn").classList.toggle("on", open);
    }

    function toggleTheme() {
      const cur = document.documentElement.getAttribute("data-theme");
      const next = cur === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("er_tracker_theme", next); } catch (_e) {}
    }

    function currentSnapshot() {
      const dayBucket = DATA.snapshots[state.date] || {};
      return dayBucket[state.window] || dayBucket.rolling || null;
    }

    function setWindow(win) {
      state.window = win;
      state.selectedSector = null;
      state.selectedMacroPillar = null;
      saveState();
      renderAll();
    }

    function setChartMode(m) {
      state.chartMode = m;
      saveState();
      renderChart();
      updateSegActive();
    }

    function setPolFilter(f) {
      state.polFilter = f;
      saveState();
      renderEvents();
      updateSegActive();
    }

    function setSortBy(s) {
      if (!VALID_SORTS.includes(s)) return;
      state.sortBy = s;
      saveState();
      renderEvents();
      updateSegActive();
    }

    function setSourceTier(t) {
      state.sourceTier = t === "direct" ? "direct" : "all";
      saveState();
      renderEvents();
      updateSegActive();
    }

    function selectSector(name) {
      state.selectedMacroPillar = null;
      state.selectedSector = (state.selectedSector === name) ? null : name;
      saveState();
      renderMacroWeather(currentSnapshot());
      renderChart();
      renderEvents();
    }

    function setShockFilter(f) {
      state.shockFilter = f;
      saveState();
      renderShockRadar(currentSnapshot());
      updateSegActive();
    }

    function setAlignFilter(f) {
      state.alignFilter = f;
      saveState();
      renderChart();
      updateSegActive();
    }

    function setPitTab(t) {
      state.pitTab = t;
      saveState();
      renderPitLab();
      updateSegActive();
    }

    function jumpToSectorFromShock(secName) {
      state.selectedMacroPillar = null;
      state.selectedSector = secName || null;
      state.polFilter = "all";
      saveState();
      renderMacroWeather(currentSnapshot());
      renderChart();
      renderEvents();
      updateSegActive();
      const el = document.getElementById("detail-section");
      if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
    }

    function selectMacroPillar(pid) {
      state.selectedSector = null;
      state.selectedMacroPillar = (state.selectedMacroPillar === pid) ? null : pid;
      saveState();
      renderMacroWeather(currentSnapshot());
      renderChart();
      renderEvents();
      if (state.selectedMacroPillar) {
        const el = document.getElementById("detail-section");
        if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    }

    function updateSegActive() {
      VALID_WINDOWS.forEach(w => {
        const el = document.getElementById("win-" + w);
        if (el) el.classList.toggle("active", state.window === w);
      });
      ["bar", "donut"].forEach(m => {
        const el = document.getElementById("chart-" + m);
        if (el) el.classList.toggle("active", state.chartMode === m);
      });
      ["active", "all31", "div", "res"].forEach(a => {
        const el = document.getElementById("align-" + a);
        if (el) el.classList.toggle("active", state.alignFilter === a);
      });
      ["all", "supply", "disrupt"].forEach(s => {
        const el = document.getElementById("shk-" + s);
        if (el) el.classList.toggle("active", state.shockFilter === s);
      });
      ["shock", "confirm", "type", "sector", "cases"].forEach(p => {
        const el = document.getElementById("pit-tab-" + p);
        if (el) el.classList.toggle("active", state.pitTab === p);
      });
      [
        ["macro_ind", "flt-macro_ind"],
        ["all", "flt-all"],
        ["fresh", "flt-fresh"],
        ["positive", "flt-pos"],
        ["negative", "flt-neg"],
        ["unexpected", "flt-unexp"]
      ].forEach(([k, id]) => {
        document.getElementById(id).classList.toggle("active", state.polFilter === k);
      });
      VALID_SORTS.forEach(s => {
        const el = document.getElementById("sort-" + s);
        if (el) el.classList.toggle("active", state.sortBy === s);
      });
      ["all", "direct"].forEach(t => {
        const el = document.getElementById("tier-" + t);
        if (el) el.classList.toggle("active", state.sourceTier === t);
      });
      const autoBtn = document.getElementById("auto-btn");
      autoBtn.classList.toggle("on", state.autoRefresh);
      autoBtn.textContent = state.autoRefresh ? "🔄 自动刷新" : "⏸ 自动刷新";
    }

    function initDateSelect() {
      const sel = document.getElementById("date-select");
      sel.innerHTML = DATA.dates.map(d => `<option value="${esc(d)}">${esc(d)}</option>`).join("");
      sel.value = state.date;
      sel.onchange = () => {
        state.date = sel.value;
        state.selectedSector = null;
        state.selectedMacroPillar = null;
        saveState();
        renderAll();
      };
    }

    function regimeClass(net, bull, bear) {
      if (bull >= 18 && bear >= 18 && Math.abs(net) < Math.max(bull, bear) * 0.25) return "warn";
      if (net >= 15) return "bull";
      if (net <= -15) return "bear";
      return "";
    }

    function macroRegimeClass(reg) {
      if (reg === "宏观顺风" || reg === "宏观偏暖") return "bull";
      if (reg === "宏观逆风" || reg === "宏观承压") return "bear";
      if (reg === "多空拉锯" || reg === "宏观震荡") return "warn";
      return "";
    }

    function fmtPct(v) {
      if (v == null || Number.isNaN(Number(v))) return "-";
      const n = Number(v);
      return `${n > 0 ? "+" : ""}${n.toFixed(2)}%`;
    }

    function pctCls(v) {
      if (v == null || Number.isNaN(Number(v))) return "muted";
      const n = Number(v);
      return n > 0 ? "c-bull" : (n < 0 ? "c-bear" : "muted");
    }

    function classifyAlignJs(sentIdx, netScore, ret1d) {
      if (ret1d == null) return { status: "no_quote", label: "⚪ 暂无行情", cls: "" };
      const bullSig = sentIdx >= 12 || netScore >= 18;
      const bearSig = sentIdx <= -12 || netScore <= -18;
      if (bullSig && ret1d >= 0.45) return { status: "bull_resonance", label: "🔥 利好共振", cls: "bull" };
      if (bearSig && ret1d <= -0.45) return { status: "bear_confirm", label: "⚡ 利空兑现", cls: "bear" };
      if (bullSig && ret1d <= -0.80) return { status: "div_bull_drop", label: "⚠️ 情绪背离·承压", cls: "warn" };
      if (bearSig && ret1d >= 0.80) return { status: "div_bear_rally", label: "🛡️ 利空抗跌", cls: "info" };
      if (!bullSig && !bearSig) {
        if (ret1d >= 1.50) return { status: "quiet_surge", label: "📈 无消息异动", cls: "warn" };
        if (ret1d <= -1.50) return { status: "quiet_drop", label: "📉 无消息下挫", cls: "warn" };
      }
      return { status: "neutral_chop", label: "⚖️ 震荡定价", cls: "" };
    }

    function renderMacroPulseQuotes() {
      const box = document.getElementById("macro-pulse-grid");
      const items = DATA.macro_quotes || [];
      const pulse5d = (DATA.impact && DATA.impact.pulse_5d) ? DATA.impact.pulse_5d : {};
      if (!items.length) {
        box.style.display = "none";
        return;
      }
      box.style.display = "grid";
      box.innerHTML = items.map(q => {
        const chg = q.change_pct;
        const chgStr = chg == null ? "-" : `${chg >= 0 ? "+" : ""}${chg}%`;
        const cls = pctCls(chg);
        const c5d = pulse5d[q.key];
        const c5dStr = c5d != null ? `5日 ${c5d >= 0 ? "+" : ""}${c5d}%` : (q.unit && q.unit !== "%" ? esc(q.unit) : "");
        const pid = PULSE_PRICE_ID[q.key];
        const href = PULSE_CHAIN_HREF[q.key] || (pid ? `./prices/${pid}.html` : "./prices.html");
        return `<a class="pulse-tile" href="${href}" title="${esc(q.label)} · 点击深入查看价格或产业链 · 更新 ${esc(q.as_of || '')}">
          <div class="pulse-lbl">${esc(q.short_label || q.label)}</div>
          <div class="pulse-val">${esc(q.price)}${q.unit === "%" ? "%" : ""}</div>
          <div class="pulse-chg"><span class="${cls}">${chgStr}</span><span class="muted" style="font-weight:500;font-size:10.5px;">${esc(c5dStr)}</span></div>
        </a>`;
      }).join("");
    }

    function renderMacroWeather(snap) {
      const badge = document.getElementById("macro-regime-badge");
      const scorePill = document.getElementById("macro-score-pill");
      const summaryEl = document.getElementById("macro-summary-text");
      const attrEl = document.getElementById("market-attribution-line");
      const grid = document.getElementById("macro-pillars-grid");
      const mo = (snap && snap.macro_overview) ? snap.macro_overview : null;

      const pulse = DATA.impact && DATA.impact.market_pulse;
      if (attrEl && pulse && pulse.attribution_summary_zh) {
        attrEl.style.display = "block";
        attrEl.innerHTML = `<strong>📈 实盘归因速览：</strong>${esc(pulse.attribution_summary_zh)}`;
      } else if (attrEl) {
        attrEl.style.display = "none";
      }

      if (!mo) {
        badge.textContent = "暂无宏观数据";
        badge.className = "badge";
        scorePill.textContent = "宏观净值 -";
        summaryEl.textContent = "当前窗口暂无宏观级事件。";
        grid.innerHTML = "";
        return;
      }

      const mCls = macroRegimeClass(mo.regime);
      badge.textContent = `宏观定调：${mo.regime}`;
      badge.className = "badge " + mCls;
      const mSign = mo.net_score > 0 ? "+" : "";
      scorePill.textContent = `宏观净催化 ${mSign}${Math.round(mo.net_score)}（多 +${Math.round(mo.bull_score)} / 空 -${Math.round(mo.bear_score)} · ${mo.total_events}条）`;
      scorePill.className = "badge " + mCls;
      summaryEl.textContent = mo.market_summary_zh || "当期暂无宏观综合说明。";

      const pillars = mo.pillars || [];
      grid.innerHTML = pillars.map(p => {
        const isSel = state.selectedMacroPillar === p.id;
        const pCls = macroRegimeClass(p.regime);
        const pSign = p.net_score > 0 ? "+" : "";
        const leadTxt = p.lead_summary || "当期该维度暂无显著宏观事件";
        const confTag = p.lead_confirmation ? (CONFIRM_ZH[p.lead_confirmation] || "") : "";
        const ts = (p.lead_published_at || p.lead_captured_at) ? fmtUtc8Short(p.lead_published_at || p.lead_captured_at) : "";
        return `<button type="button" class="pillar-card ${isSel ? "selected" : ""}" onclick="selectMacroPillar(${esc(JSON.stringify(p.id))})">
          <div class="pillar-head">
            <span class="pillar-name"><span>${esc(p.icon)}</span><span>${esc(p.name)}</span></span>
            <span class="badge ${pCls}" style="font-size:11px;">${esc(p.regime)} ${p.count ? `${pSign}${Math.round(p.net_score)}` : ""}</span>
          </div>
          <div class="pillar-lead">${esc(leadTxt)}</div>
          <div class="pillar-foot">
            <span>${p.count} 条宏观动态${confTag ? ` · ${confTag}` : ""}</span>
            <span class="mono">${esc(ts || (isSel ? "已筛选 ✓" : "点击拆解 →"))}</span>
          </div>
        </button>`;
      }).join("");
    }

    function renderKpis(snap) {
      const rb = document.getElementById("regime-badge");
      rb.textContent = `全市场：${snap.market_regime}`;
      rb.className = "badge " + regimeClass(snap.net_total, snap.bull_total, snap.bear_total);

      document.getElementById("session-target-text").textContent =
        `🎯 ${snap.target_session_label || "UTC+8 交易时段视图"}`;
      const metaBits = [];
      if (snap.dedup_merged) metaBits.push(`跨源合并 ${snap.dedup_merged}`);
      if (snap.stale_skipped) metaBits.push(`过滤>48h旧闻 ${snap.stale_skipped}`);
      if (snap.superseded_count) metaBits.push(`政策反转覆盖 ${snap.superseded_count}`);
      document.getElementById("session-meta-pills").textContent =
        metaBits.length ? metaBits.join(" · ") : `规则 ${snap.rules_version}`;

      document.getElementById("kpi-valid").textContent = `${snap.fresh_events} / ${snap.carried_events}`;
      document.getElementById("kpi-noise").textContent = `今日新增 ${snap.fresh_events} · 近期延续 ${snap.carried_events} · 过滤杂讯 ${snap.noise_events}`;

      document.getElementById("kpi-pol").textContent = `🟢${snap.pos_total} 🔴${snap.neg_total}`;
      document.getElementById("kpi-pol-sub").textContent = `多空参半 🟡${snap.mixed_total} · 中性 ⚪${snap.neu_total}`;

      const netEl = document.getElementById("kpi-net");
      const mIdx = (snap.market_sentiment_index != null) ? Number(snap.market_sentiment_index) : Number(snap.net_total || 0);
      const sign = mIdx > 0 ? "+" : "";
      netEl.textContent = `${sign}${mIdx.toFixed(1)}`;
      netEl.className = "kpi-val " + (mIdx >= 12 ? "c-bull" : (mIdx <= -12 ? "c-bear" : "c-warn"));
      const rawNet = Math.round(snap.net_total || 0);
      document.getElementById("kpi-net-sub").textContent =
        `校准净分 ${rawNet >= 0 ? "+" : ""}${rawNet} ｜ 多 +${Math.round(snap.bull_total)} / 空 -${Math.round(snap.bear_total)}`;

      const active = snap.sectors.filter(s => s.bull_score > 0 || s.bear_score > 0);
      const industryActive = active.filter(s => s.sector !== "宏观与全市场");
      const leaderPool = industryActive.length ? industryActive : active;
      if (leaderPool.length) {
        const topBull = [...leaderPool].sort((a, b) => (b.sentiment_index ?? b.net_score) - (a.sentiment_index ?? a.net_score))[0];
        const topBear = [...leaderPool].sort((a, b) => (a.sentiment_index ?? a.net_score) - (b.sentiment_index ?? b.net_score))[0];
        const bVal = topBull.sentiment_index ?? topBull.net_score;
        const rVal = topBear.sentiment_index ?? topBear.net_score;
        document.getElementById("kpi-leaders").innerHTML =
          `<span class="c-bull">${esc(topBull.sector)}</span>` +
          (topBear.sector !== topBull.sector ? ` / <span class="c-bear">${esc(topBear.sector)}</span>` : "");
        document.getElementById("kpi-leaders-sub").textContent =
          `情绪指数 ${bVal >= 0 ? "+" : ""}${bVal.toFixed(0)} vs ${rVal >= 0 ? "+" : ""}${rVal.toFixed(0)}`;
      } else {
        document.getElementById("kpi-leaders").textContent = "暂无明显分歧";
        document.getElementById("kpi-leaders-sub").textContent = "当前窗口暂无有效行业消息";
      }
    }

    function renderShockRadar(snap) {
      const box = document.getElementById("shock-radar-grid");
      const impact = DATA.impact || {};
      const stkMap = impact.stock_lookup || {};
      const etfMap = impact.etf_lookup || {};
      let shocks = [];

      const isLatestRolling = state.date === (DATA.dates[0] || "") && state.window === "rolling";
      if (isLatestRolling && Array.isArray(impact.top_shocks) && impact.top_shocks.length) {
        shocks = impact.top_shocks;
      } else if (snap && Array.isArray(snap.sectors)) {
        const seen = new Set();
        const raw = [];
        for (const row of snap.sectors) {
          for (const ev of (row.events || [])) {
            if (ev.superseded || seen.has(ev.event_id)) continue;
            const hasSc = !!ev.supply_chain_entity;
            const hasShk = !!ev.shock_category;
            if (!hasSc && !hasShk && !(ev.is_unexpected && (ev.bull_delta + ev.bear_delta) >= 16)) continue;
            seen.add(ev.event_id);
            const eq = etfMap[row.sector] || {};
            const stks = (ev.a_share_stocks || []).map(lbl => {
              const code = String(lbl).split(" ")[0];
              const name = String(lbl).split(" ").slice(1).join(" ") || code;
              const sq = stkMap[code] || {};
              return { code, name, price: sq.price ?? null, change_pct: sq.change_pct ?? null };
            });
            const revSecs = (ev.reverse_sectors || []).map(rs => {
              const req = etfMap[rs] || {};
              return { sector: rs, etf_symbol: req.symbol || "", etf_name: req.name || "", etf_change_1d_pct: req.change_1d_pct ?? null };
            });
            raw.push({
              event_id: ev.event_id,
              title: ev.title,
              summary: ev.summary,
              url: ev.url,
              origin_publisher: ev.origin_publisher || ev.source_tier_label || ev.source,
              captured_at: ev.captured_at,
              sector: row.sector,
              sector_etf: eq.symbol || row.etf_symbol || "",
              sector_etf_1d_pct: eq.change_1d_pct ?? null,
              fact_polarity: ev.fact_polarity,
              confirmation_level: ev.confirmation_level,
              shock_score: (ev.bull_delta + ev.bear_delta) * (hasSc ? 1.35 : 1) * (hasShk ? 1.25 : 1),
              shock_category: ev.shock_category || "",
              shock_label: ev.shock_label || "",
              supply_chain_entity: ev.supply_chain_entity || "",
              supply_chain_role: ev.supply_chain_role || "",
              materiality_label: ev.materiality_label || "",
              a_share_stocks: stks,
              reverse_sectors: revSecs
            });
          }
        }
        shocks = raw.sort((a, b) => b.shock_score - a.shock_score).slice(0, 14);
      }

      if (state.shockFilter === "supply") {
        shocks = shocks.filter(s => !!s.supply_chain_entity);
      } else if (state.shockFilter === "disrupt") {
        shocks = shocks.filter(s => ["cyberattack", "supply_disruption", "export_compliance", "price_hike_tight"].includes(s.shock_category));
      }

      if (!shocks.length) {
        box.innerHTML = `<div class="empty" style="grid-column:1 / -1;">当前筛选窗口暂无核心产业链突发冲击事件（可切至「近5日综合」或「全部重磅」查看）。</div>`;
        return;
      }

      box.innerHTML = shocks.slice(0, 8).map(sh => {
        const polCls = sh.fact_polarity === "positive" ? "pos" : (sh.fact_polarity === "negative" ? "neg" : "");
        const icon = POL_ICON[sh.fact_polarity] || "⚡";
        const etfChg = sh.sector_etf_1d_pct;
        const etfBadge = sh.sector
          ? `<button type="button" class="badge ${etfChg != null && etfChg < 0 ? "bear" : (etfChg > 0 ? "bull" : "")}" style="cursor:pointer;" onclick="jumpToSectorFromShock(${esc(JSON.stringify(sh.sector))})">${esc(sh.sector)} ${etfChg != null ? fmtPct(etfChg) : (sh.sector_etf || "明细")} →</button>`
          : "";
        const shkBadge = sh.shock_label ? `<span class="badge warn">${esc(sh.shock_label)}</span>` : `<span class="badge info">突发重磅</span>`;
        const matCls = (sh.materiality_label || "").includes("局部") ? "contained" : "halt";
        const matBadge = sh.materiality_label ? `<span class="mat-pill ${matCls}">${esc(sh.materiality_label)}</span>` : "";
        const roleHtml = sh.supply_chain_entity
          ? `<div class="role-banner"><span>🧩</span><strong>${esc(sh.supply_chain_entity)}</strong><span>· ${esc(sh.supply_chain_role || "核心供应链枢纽")}</span></div>`
          : "";
        const stksHtml = (sh.a_share_stocks || []).slice(0, 4).map(st => {
          const chg = st.change_pct;
          return `<span class="stk-chip">${esc(st.name)} <span class="muted">${esc(st.code)}</span> ${chg != null ? `<span class="${pctCls(chg)}">${fmtPct(chg)}</span>` : ""}</span>`;
        }).join("");
        const revHtml = (sh.reverse_sectors || []).map(rv =>
          `<span class="pill rev">🔄 对冲/关联：${esc(rv.sector)} ${rv.etf_change_1d_pct != null ? fmtPct(rv.etf_change_1d_pct) : ""}</span>`
        ).join("");
        return `<div class="shock-card ${polCls}">
          <div class="shock-head">
            <div class="grp" style="gap:5px;">${shkBadge}${matBadge}</div>
            <div class="grp" style="gap:5px;">${etfBadge}</div>
          </div>
          <a class="shock-title" href="${esc(safeUrl(sh.url))}" target="_blank" rel="noopener noreferrer">${icon} ${esc(sh.summary || sh.title)}</a>
          ${roleHtml}
          <div class="ev-meta" style="gap:5px;">
            ${stksHtml}
            ${revHtml}
            <span class="muted mono" style="margin-left:auto;font-size:11px;">${esc(fmtUtc8Short(sh.captured_at))} · ${esc(CONFIRM_ZH[sh.confirmation_level] || "")}</span>
          </div>
        </div>`;
      }).join("");
    }

    const SECTOR_HINT = {
      "电子": "芯片·半导体·消费电子",
      "电力设备": "新能源·电池·光伏",
      "计算机": "AI软件·算力·信创",
      "通信": "光模块·运营商",
      "机械设备": "机器人·工业装备",
      "非银金融": "券商·保险",
      "石油石化": "油气·炼化",
      "基础化工": "化工·塑胶材料",
      "有色金属": "黄金·铜·铝·锂",
      "交通运输": "航运·物流·航空",
      "公用事业": "电力·水务·燃气",
      "医药生物": "创新药·医疗",
      "建筑装饰": "基建·工程",
      "建筑材料": "水泥·玻璃",
      "国防军工": "军工·航天",
      "农林牧渔": "猪周期·农业",
      "社会服务": "旅游·酒店·餐饮",
      "商贸零售": "电商·商超",
      "轻工制造": "造纸·家居",
      "纺织服饰": "服装·纺织",
      "美容护理": "美妆·医美",
      "食品饮料": "白酒·食品",
      "家用电器": "白电·小家电",
      "汽车": "整车·汽零·智驾",
      "传媒": "游戏·影视·AI应用",
      "煤炭": "动力煤·焦煤",
      "钢铁": "普钢·特钢"
    };

    function renderChart() {
      const snap = currentSnapshot();
      const stage = document.getElementById("chart-stage");
      if (!snap || !snap.sectors.length) {
        stage.innerHTML = `<div class="empty">当前日期与交易窗口暂无有效行业消息（可切换至「近5日综合」查看）。</div>`;
        return;
      }

      const etfLookup = (DATA.impact && DATA.impact.etf_lookup) ? DATA.impact.etf_lookup : {};
      const rowBySec = {};
      snap.sectors.forEach(r => { rowBySec[r.sector] = r; });

      // Merge 31 SW sectors when alignment filter requests full coverage or divergence scanning
      let pool = snap.sectors.filter(s => s.bull_score > 0 || s.bear_score > 0);
      if (["all31", "div", "res"].includes(state.alignFilter)) {
        const merged = [...pool];
        Object.keys(etfLookup).forEach(secName => {
          if (!rowBySec[secName] && secName !== "宏观与全市场") {
            const eq = etfLookup[secName];
            merged.push({
              sector: secName,
              etf_symbol: eq.symbol || "-",
              etf_name: eq.name || "",
              etf_is_proxy: !!eq.is_proxy,
              bull_score: 0, bear_score: 0, net_score: 0, sentiment_index: 0,
              pos_count: 0, neg_count: 0, mixed_count: 0, neu_count: 0, total_count: 0,
              regime: "中性观望", events: []
            });
          }
        });
        pool = merged;
      }

      const enrichRow = s => {
        const eq = etfLookup[s.sector] || {};
        const sIdx = (s.sentiment_index != null) ? Number(s.sentiment_index) : (100 * Math.tanh((s.net_score || 0) / 85));
        const ret1d = eq.change_1d_pct ?? null;
        const ret5d = eq.change_5d_pct ?? null;
        const align = s.sector === "宏观与全市场"
          ? { status: "macro", label: s.regime, cls: regimeClass(s.net_score, s.bull_score, s.bear_score) }
          : classifyAlignJs(sIdx, s.net_score || 0, ret1d);
        return { ...s, _sIdx: sIdx, _ret1d: ret1d, _ret5d: ret5d, _align: align, _refSemi: eq.ref_etf || null };
      };

      let enriched = pool.map(enrichRow);
      if (state.alignFilter === "div") {
        enriched = enriched.filter(s => s.sector === "宏观与全市场" || s._align.status.startsWith("div_") || s._align.status.startsWith("quiet_"));
      } else if (state.alignFilter === "res") {
        enriched = enriched.filter(s => s.sector === "宏观与全市场" || s._align.status === "bull_resonance" || s._align.status === "bear_confirm");
      }

      const macroRow = enriched.find(s => s.sector === "宏观与全市场") || null;
      const industryRows = enriched.filter(s => s.sector !== "宏观与全市场").sort((a, b) => {
        const aMove = Math.abs(a._ret1d ?? 0) * 14 + Math.abs(a._sIdx) * 0.45 + (a._align.status.startsWith("div_") ? 20 : 0);
        const bMove = Math.abs(b._ret1d ?? 0) * 14 + Math.abs(b._sIdx) * 0.45 + (b._align.status.startsWith("div_") ? 20 : 0);
        return bMove - aMove;
      });
      const rowsData = macroRow ? [macroRow, ...industryRows] : industryRows;

      if (!rowsData.length) {
        stage.innerHTML = `<div class="empty">当前过滤模式下暂无符合条件的行业（可切回「活跃行业」或「全部31行业」）。</div>`;
        return;
      }

      if (state.chartMode === "donut") {
        const total = Math.max(1, snap.pos_total + snap.neg_total + snap.mixed_total + snap.neu_total);
        const posPct = Math.round((snap.pos_total / total) * 100);
        const negPct = Math.round((snap.neg_total / total) * 100);
        const mixPct = Math.round((snap.mixed_total / total) * 100);
        const neuPct = Math.max(0, 100 - posPct - negPct - mixPct);
        const r = 64, c = 2 * Math.PI * r;
        const lPos = (posPct / 100) * c;
        const lNeg = (negPct / 100) * c;
        const lMix = (mixPct / 100) * c;
        const lNeu = Math.max(0, c - lPos - lNeg - lMix);

        const listHtml = rowsData.map((s, idx) => {
          const isMacro = s.sector === "宏观与全市场";
          const isSel = state.selectedSector === s.sector;
          const sign = s._sIdx > 0 ? "+" : "";
          const cls = s._sIdx >= 12 ? "c-bull" : (s._sIdx <= -12 ? "c-bear" : "c-warn");
          const pinBadge = isMacro ? `<span class="pin-tag">置顶</span>` : "";
          const hint = SECTOR_HINT[s.sector] ? `（${SECTOR_HINT[s.sector]}）` : "";
          const etfTxt = isMacro ? "" : `${s.etf_name ? s.etf_name + " " : ""}${s.etf_symbol || ""}`;
          const divider = (isMacro && idx === 0 && industryRows.length) ? `<div class="macro-divider"></div>` : "";
          return `<button type="button" class="bar-row ${isMacro ? "pinned" : ""} ${isSel ? "selected" : ""}" style="grid-template-columns:1fr auto auto auto;" onclick="selectSector(${esc(JSON.stringify(s.sector))})">
            <span class="sec-name">${pinBadge}${esc(s.sector)}<span class="muted" style="font-weight:500;font-size:12px;">${esc(hint)}</span> ${etfTxt ? `<span class="sec-etf">· ${esc(etfTxt)}</span>` : ""}</span>
            <span class="badge ${s._align.cls}">${esc(s._align.label)}</span>
            <span class="num ${pctCls(s._ret1d)}" style="font-size:12.5px;">${s._ret1d != null ? fmtPct(s._ret1d) : "-"}</span>
            <span class="num ${cls}">${sign}${s._sIdx.toFixed(0)}</span>
          </button>${divider}`;
        }).join("");

        stage.innerHTML = `<div class="donut-grid">
          <div class="donut-wrap">
            <svg width="164" height="164" viewBox="0 0 164 164">
              <circle cx="82" cy="82" r="${r}" fill="none" stroke="var(--paper)" stroke-width="20"/>
              <circle cx="82" cy="82" r="${r}" fill="none" stroke="var(--bull)" stroke-width="20" stroke-dasharray="${lPos} ${c}" transform="rotate(-90 82 82)"/>
              <circle cx="82" cy="82" r="${r}" fill="none" stroke="var(--bear)" stroke-width="20" stroke-dasharray="${lNeg} ${c}" stroke-dashoffset="${-lPos}" transform="rotate(-90 82 82)"/>
              <circle cx="82" cy="82" r="${r}" fill="none" stroke="var(--warn)" stroke-width="20" stroke-dasharray="${lMix} ${c}" stroke-dashoffset="${-(lPos + lNeg)}" transform="rotate(-90 82 82)"/>
              <circle cx="82" cy="82" r="${r}" fill="none" stroke="var(--muted)" opacity="0.35" stroke-width="20" stroke-dasharray="${lNeu} ${c}" stroke-dashoffset="${-(lPos + lNeg + lMix)}" transform="rotate(-90 82 82)"/>
              <text x="82" y="78" text-anchor="middle" fill="var(--text)" font-size="22" font-weight="800">${posPct}%</text>
              <text x="82" y="98" text-anchor="middle" fill="var(--muted)" font-size="12">利好占比</text>
            </svg>
            <div class="legend">
              <span>🟢 利好 ${posPct}%</span>
              <span>🔴 利空 ${negPct}%</span>
              <span>🟡 参半 ${mixPct}%</span>
              <span>⚪ 中性 ${neuPct}%</span>
            </div>
          </div>
          <div>${listHtml}</div>
        </div>`;
        return;
      }

      const scalePool = industryRows.length ? industryRows : rowsData;
      const industryMaxScale = Math.max(40, ...scalePool.map(s => Math.max(s.bull_score, s.bear_score)));
      const csi300 = (DATA.macro_quotes || []).find(q => q.key === "CSI300");

      const rowsHtml = rowsData.map((s, idx) => {
        const isMacro = s.sector === "宏观与全市场";
        const isSel = state.selectedSector === s.sector;
        const rowScale = isMacro ? Math.max(40, s.bull_score, s.bear_score) : industryMaxScale;
        const leftPct = Math.min(100, Math.round((s.bear_score / rowScale) * 100));
        const rightPct = Math.min(100, Math.round((s.bull_score / rowScale) * 100));
        const sign = s._sIdx > 0 ? "+" : "";
        const cls = s._sIdx >= 12 ? "c-bull" : (s._sIdx <= -12 ? "c-bear" : "c-warn");
        const pinBadge = isMacro ? `<span class="pin-tag">置顶</span>` : "";
        const hint = SECTOR_HINT[s.sector] ? `（${SECTOR_HINT[s.sector]}）` : "";
        const etfDisp = s.etf_name ? `${s.etf_name}${s.etf_is_proxy ? "(代理)" : ""} ${s.etf_symbol}` : s.etf_symbol;
        const refSemiTxt = s._refSemi && s._refSemi.change_1d_pct != null ? ` · 半导体ETF ${fmtPct(s._refSemi.change_1d_pct)}` : "";
        const subMeta = isMacro
          ? `大盘宏观全览 · ${s.pos_count}好/${s.neg_count}坏`
          : `${esc(etfDisp)} · ${s.pos_count}好/${s.neg_count}坏${esc(refSemiTxt)}`;

        const live1d = isMacro ? (csi300 ? csi300.change_pct : null) : s._ret1d;
        const live5d = isMacro ? null : s._ret5d;
        const etfCellHtml = live1d != null
          ? `<div class="${pctCls(live1d)}" style="font-weight:800;font-size:13px;">${fmtPct(live1d)}</div>` +
            (live5d != null ? `<div class="etf-5d">5日 ${fmtPct(live5d)}</div>` : `<div class="etf-5d">${isMacro ? "沪深300" : "实盘ETF"}</div>`)
          : `<span class="muted">-</span>`;

        const rawSign = s.net_score > 0 ? "+" : "";
        const divider = (isMacro && idx === 0 && industryRows.length) ? `<div class="macro-divider"></div>` : "";
        return `<button type="button" class="bar-row ${isMacro ? "pinned" : ""} ${isSel ? "selected" : ""}" onclick="selectSector(${esc(JSON.stringify(s.sector))})">
          <div>
            <div class="sec-name">${pinBadge}${esc(s.sector)}<span class="muted" style="font-weight:500;font-size:11.5px;">${esc(hint)}</span></div>
            <div class="sec-etf">${subMeta}</div>
          </div>
          <div class="dual-track">
            <div class="track-left"><div class="fill-bear" style="width:${leftPct}%"></div></div>
            <div class="axis-mid"></div>
            <div class="track-right"><div class="fill-bull" style="width:${rightPct}%"></div></div>
          </div>
          <div class="num ${cls}" title="非线性指数 ${sign}${s._sIdx.toFixed(1)} ｜ 饱和净分 ${rawSign}${Math.round(s.net_score)}">
            <div>${sign}${s._sIdx.toFixed(0)}</div>
            <div class="etf-5d">净${rawSign}${Math.round(s.net_score)}</div>
          </div>
          <div class="etf-cell hide-sm">${etfCellHtml}</div>
          <div class="hide-md" style="text-align:right;"><span class="badge ${s._align.cls}">${esc(s._align.label)}</span></div>
        </button>${divider}`;
      }).join("");

      stage.innerHTML = `
        <div class="bar-head">
          <span>申万一级行业（对应场内 ETF）</span>
          <div class="bar-head-mid"><span>◀ 利空 / 风险</span><span>利好 / 催化 ▶</span></div>
          <span style="text-align:right;">情绪指数</span>
          <span class="hide-sm" style="text-align:right;">ETF 实盘</span>
          <span class="hide-md" style="text-align:right;">共振/背离</span>
        </div>
        ${rowsHtml}
      `;
    }

    function renderPitLab() {
      const pit = (DATA.impact && DATA.impact.pit_impact_stats) ? DATA.impact.pit_impact_stats : null;
      const sumEl = document.getElementById("pit-summary-grid");
      const stageEl = document.getElementById("pit-stage");
      const noteEl = document.getElementById("pit-meta-note");
      if (!pit || !pit.aligned_count) {
        sumEl.innerHTML = `<div class="pit-kpi" style="grid-column:1/-1;"><div class="pit-kpi-lbl">PIT 实证验证状态</div><div class="pit-kpi-val" style="font-size:14px;">待累积更多跨越交易日开盘的实盘 K 线后自动计算（需运行含 --refresh-quotes 的采集/视图生成）</div></div>`;
        stageEl.innerHTML = "";
        if (noteEl) noteEl.textContent = "";
        return;
      }

      const ov = pit.overall || {};
      sumEl.innerHTML = `
        <div class="pit-kpi"><div class="pit-kpi-lbl">已对齐 PIT 有效样本</div><div class="pit-kpi-val">${pit.aligned_count}</div></div>
        <div class="pit-kpi"><div class="pit-kpi-lbl">T+1 方向命中率</div><div class="pit-kpi-val ${ov.hit_rate_pct >= 55 ? "c-bull" : ""}">${ov.hit_rate_pct != null ? ov.hit_rate_pct + "%" : "-"}</div></div>
        <div class="pit-kpi"><div class="pit-kpi-lbl">利好新闻 T+1 均值</div><div class="pit-kpi-val ${pctCls(ov.mean_pos_t1_pct)}">${fmtPct(ov.mean_pos_t1_pct)}</div></div>
        <div class="pit-kpi"><div class="pit-kpi-lbl">利空新闻 T+1 均值</div><div class="pit-kpi-val ${pctCls(ov.mean_neg_t1_pct)}">${fmtPct(ov.mean_neg_t1_pct)}</div></div>
        <div class="pit-kpi"><div class="pit-kpi-lbl">利好高开低走陷阱率</div><div class="pit-kpi-val c-warn">${ov.high_open_fade_rate_pct != null ? ov.high_open_fade_rate_pct + "%" : "-"}</div></div>
      `;
      if (noteEl) {
        noteEl.textContent = `未对齐/待开盘：${pit.pending_or_unaligned_count || 0} 条 · 去重按 (T+1, 基准ETF) 自动折叠多源转载`;
      }

      if (state.pitTab === "cases") {
        const cases = pit.verified_cases || [];
        if (!cases.length) {
          stageEl.innerHTML = `<div class="empty">暂无可对照个案。</div>`;
          return;
        }
        stageEl.innerHTML = `<div class="pit-table-wrap"><table class="pit-table">
          <thead><tr>
            <th>捕获时间(PIT) → 验证日</th><th>客观事件摘要</th><th>基准 ETF / 链上股</th><th class="r">开盘跳空</th><th class="r">T+1 收盘</th><th class="r">实证结果</th>
          </tr></thead>
          <tbody>${cases.map(c => {
            const stk = c.stock_bench ? `<div class="etf-5d">${esc(c.stock_bench.label)} <span class="${pctCls(c.stock_bench.t1_close_pct)}">${fmtPct(c.stock_bench.t1_close_pct)}</span></div>` : "";
            const polTag = c.polarity === "positive" ? `<span class="c-bull">🟢利好</span>` : `<span class="c-bear">🔴利空</span>`;
            const hitPill = c.hit ? `<span class="badge bull">✅ 兑现</span>` : `<span class="badge bear">❌ 反向</span>`;
            return `<tr>
              <td class="mono" style="font-size:11.5px;white-space:nowrap;">${esc(fmtUtc8Short(c.captured_at))}<br/><span class="muted">→ ${esc(c.t1_date)}</span></td>
              <td><div>${polTag} <a class="ev-title" href="${esc(safeUrl(c.url))}" target="_blank" rel="noopener noreferrer">${esc(c.summary)}</a></div>${c.supply_chain_entity ? `<div class="etf-5d">🧩 ${esc(c.supply_chain_entity)} · ${esc(c.shock_label || c.sector)}</div>` : ""}</td>
              <td><div style="font-weight:600;">${esc(c.benchmark_label)}</div>${stk}</td>
              <td class="r ${pctCls(c.gap_pct)}">${fmtPct(c.gap_pct)}</td>
              <td class="r ${pctCls(c.t1_close_pct)}" style="font-weight:800;">${fmtPct(c.t1_close_pct)}</td>
              <td class="r">${hitPill}</td>
            </tr>`;
          }).join("")}</tbody>
        </table></div>`;
        return;
      }

      const groupMap = {
        shock: { rows: pit.by_shock_category || [], col: "突发冲击类别", nameFn: r => r.label || r.key },
        confirm: { rows: pit.by_confirmation || [], col: "信息确定度", nameFn: r => CONFIRM_ZH[r.key] || r.key },
        type: { rows: pit.by_event_type || [], col: "事件分类", nameFn: r => TYPE_ZH[r.key] || r.key },
        sector: { rows: pit.by_sector || [], col: "申万一级行业", nameFn: r => r.key }
      };
      const cfg = groupMap[state.pitTab] || groupMap.shock;
      if (!cfg.rows.length) {
        stageEl.innerHTML = `<div class="empty">当前分类下暂无足够样本（可切换至「按信息确定度」或「📌 实盘对照个案」查看）。</div>`;
        return;
      }
      stageEl.innerHTML = `<div class="pit-table-wrap"><table class="pit-table">
        <thead><tr>
          <th>${cfg.col}</th><th class="r">样本(多/空)</th><th class="r">方向命中率</th><th class="r">T+1跳空均值</th><th class="r">利好T+1均值</th><th class="r">利空T+1均值</th><th class="r">T+3均值</th>
        </tr></thead>
        <tbody>${cfg.rows.map(r => `<tr>
          <td><strong>${esc(cfg.nameFn(r))}</strong></td>
          <td class="r">${r.sample_count} <span class="muted">(${r.pos_count}/${r.neg_count})</span></td>
          <td class="r ${r.hit_rate_pct >= 55 ? "c-bull" : (r.hit_rate_pct < 45 ? "c-bear" : "")}" style="font-weight:800;">${r.hit_rate_pct != null ? r.hit_rate_pct + "%" : "-"}</td>
          <td class="r ${pctCls(r.mean_gap_pct)}">${fmtPct(r.mean_gap_pct)}</td>
          <td class="r ${pctCls(r.mean_pos_t1_pct)}">${fmtPct(r.mean_pos_t1_pct)}</td>
          <td class="r ${pctCls(r.mean_neg_t1_pct)}">${fmtPct(r.mean_neg_t1_pct)}</td>
          <td class="r ${pctCls(r.mean_t3_pct)}">${fmtPct(r.mean_t3_pct)}</td>
        </tr>`).join("")}</tbody>
      </table></div>`;
    }

    function fmtUtc8Short(iso) {
      if (!iso) return "-";
      return String(iso).slice(5, 16).replace("T", " ");
    }

    function fmtLagText(lagMin) {
      const m = Number(lagMin || 0);
      if (m < 30) return "";
      const h = Math.floor(m / 60);
      const r = m % 60;
      if (h > 0 && r > 0) return `延迟 ${h}h${r}m`;
      if (h > 0) return `延迟 ${h}h`;
      return `延迟 ${m}m`;
    }

    function renderEvents() {
      const snap = currentSnapshot();
      const stage = document.getElementById("events-stage");
      const titleEl = document.getElementById("detail-title");
      const subEl = document.getElementById("detail-sub");
      if (!snap) {
        stage.innerHTML = `<div class="empty">暂无数据。</div>`;
        return;
      }

      const sortDescMap = {
        published: "按源头发布时间倒序",
        captured: "按程序捕获时间倒序",
        weight: "按有效衰减权重排序"
      };
      const sortDesc = sortDescMap[state.sortBy] || "按源头发布时间倒序";

      const chainsBox = document.getElementById("detail-chains");
      const secChainsMap = DATA.sector_chains || {};
      let events = [];

      if (state.selectedMacroPillar && snap.macro_overview) {
        const pillar = (snap.macro_overview.pillars || []).find(p => p.id === state.selectedMacroPillar);
        if (pillar) {
          titleEl.textContent = `${pillar.icon} 宏观支柱：${pillar.name}（${sortDesc} · 再次点击取消筛选）`;
          subEl.textContent = `状态：${pillar.regime} ｜ 多头 +${Math.round(pillar.bull_score)} ｜ 空头 -${Math.round(pillar.bear_score)} ｜ 共 ${pillar.count} 条宏观催化`;
          events = (pillar.events || []).map(ev => ({ ...ev, _sector: pillar.name }));
          if (chainsBox) {
            chainsBox.style.display = "flex";
            chainsBox.innerHTML = `<button type="button" class="nav-btn" style="padding:3px 10px;font-size:12px;" onclick="selectMacroPillar(null)">✕ 清除宏观支柱筛选</button>
              <a href="./index.html" class="nav-btn" style="padding:3px 10px;font-size:12px;">🧭 在宏观星图查看传导 →</a>`;
          }
        }
      } else if (state.selectedSector) {
        const targetRows = snap.sectors.filter(s => s.sector === state.selectedSector);
        const row = targetRows[0];
        const etfInfo = row ? (row.etf_name ? `${row.etf_name}${row.etf_is_proxy ? "(代理)" : ""} ${row.etf_symbol}` : row.etf_symbol) : "";
        titleEl.textContent = `📂 ${state.selectedSector} · 事件拆解（${sortDesc} · 再次点击取消筛选）`;
        subEl.textContent = row
          ? `利好 +${Math.round(row.bull_score)} ｜ 利空 -${Math.round(row.bear_score)} ｜ 净分 ${row.net_score >= 0 ? "+" : ""}${Math.round(row.net_score)} ｜ 对应场内 ${etfInfo}`
          : "";
        const relChains = secChainsMap[state.selectedSector] || [];
        if (chainsBox && relChains.length) {
          chainsBox.style.display = "flex";
          chainsBox.innerHTML = `<span class="muted" style="font-size:12px;font-weight:700;">🧬 深入产业链专页：</span>` + relChains.map(c =>
            `<a href="./chains/${esc(c.id)}.html" class="nav-btn on" style="padding:3px 10px;font-size:12px;">${esc(c.icon)} ${esc(c.short_name)} →</a>`
          ).join("");
        } else if (chainsBox) {
          chainsBox.style.display = "none";
        }
        for (const r of targetRows) {
          for (const ev of r.events) events.push({ ...ev, _sector: r.sector });
        }
      } else {
        titleEl.textContent = `📰 最新新闻与消息明细（${sortDesc} · 全部时间已统一为 UTC+8）`;
        subEl.textContent = "点击上方六大宏观板块或任意行业冷暖榜条可精准筛选；支持按发布/捕获时间与信源层级过滤";
        const allChains = DATA.featured_chains || [];
        if (chainsBox && allChains.length) {
          chainsBox.style.display = "flex";
          chainsBox.innerHTML = `<span class="muted" style="font-size:12px;font-weight:700;">🧬 特定产业链专页：</span>` + allChains.map(c =>
            `<a href="./chains/${esc(c.id)}.html" class="nav-btn" style="padding:3px 10px;font-size:12px;">${esc(c.icon)} ${esc(c.short_name)}</a>`
          ).join("") + `<a href="./chains.html" class="nav-btn" style="padding:3px 10px;font-size:12px;">全部专题 →</a>`;
        } else if (chainsBox) {
          chainsBox.style.display = "none";
        }
        const seen = new Set();
        for (const r of snap.sectors) {
          for (const ev of r.events) {
            if (seen.has(ev.event_id)) continue;
            seen.add(ev.event_id);
            events.push({ ...ev, _sector: r.sector });
          }
        }
      }

      const q = (document.getElementById("search-input").value || "").trim().toLowerCase();
      events = events.filter(ev => {
        if (state.sourceTier === "direct" && ev.source_tier === "tier3_aggregator") return false;
        if (state.polFilter === "macro_ind" && ev.impact_scope === "company") return false;
        if (state.polFilter === "fresh" && !ev.is_fresh) return false;
        if (state.polFilter === "positive" && ev.fact_polarity !== "positive") return false;
        if (state.polFilter === "negative" && ev.fact_polarity !== "negative") return false;
        if (state.polFilter === "unexpected" && !ev.is_unexpected) return false;
        if (q) {
          const hay = `${ev.summary} ${ev.title} ${ev._sector} ${ev.source} ${ev.origin_publisher || ""} ${(ev.tags || []).join(" ")}`.toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });

      events.sort((a, b) => {
        if (state.sortBy === "published") {
          const pa = a.published_at || a.captured_at || "";
          const pb = b.published_at || b.captured_at || "";
          return pb.localeCompare(pa) ||
            (b.captured_at || "").localeCompare(a.captured_at || "") ||
            ((b.bull_delta + b.bear_delta) - (a.bull_delta + a.bear_delta));
        }
        if (state.sortBy === "captured") {
          return (b.captured_at || "").localeCompare(a.captured_at || "") ||
            (b.published_at || "").localeCompare(a.published_at || "");
        }
        return ((a.superseded ? 1 : 0) - (b.superseded ? 1 : 0)) ||
          ((b.bull_delta + b.bear_delta) - (a.bull_delta + a.bear_delta)) ||
          (b.published_at || b.captured_at || "").localeCompare(a.published_at || a.captured_at || "");
      });

      if (!events.length) {
        stage.innerHTML = `<div class="empty">当前筛选条件下暂无匹配事件（可切换至「全部信源」或「全部(含个股)」）。</div>`;
        return;
      }

      const scImpact = DATA.impact || {};
      const scStkMap = scImpact.stock_lookup || {};
      stage.innerHTML = events.slice(0, 80).map(ev => {
        const icon = POL_ICON[ev.fact_polarity] || "⚪";
        const delta = ev.bull_delta - ev.bear_delta;
        const deltaStr = delta > 0 ? `+${delta.toFixed(1)}` : (delta < 0 ? `${delta.toFixed(1)}` : "0.0");
        const deltaCls = delta > 0 ? "c-bull" : (delta < 0 ? "c-bear" : "");
        const nums = (ev.key_numbers || []).slice(0, 3).map(n => `<span class="pill">🔢 ${esc(n)}</span>`).join("");
        const tags = (ev.tags || []).slice(0, 3).map(t => `<span class="pill">#${esc(t)}</span>`).join("");
        const srcBadge = (ev.source_count && ev.source_count > 1) ? `<span class="pill">${ev.source_count}源报道</span>` : "";
        const scopeBadge = ev.impact_scope ? `<span class="pill">${esc(SCOPE_ZH[ev.impact_scope] || ev.impact_scope)}</span>` : "";
        const tierInfo = TIER_META[ev.source_tier] || TIER_META.tier2_wire;
        const tierText = (ev.source_tier === "tier3_aggregator" && ev.origin_publisher)
          ? `${tierInfo.icon} ${tierInfo.label}·${ev.origin_publisher}`
          : `${tierInfo.icon} ${tierInfo.label}`;
        const tierBadge = `<span class="pill ${tierInfo.cls}" title="信源分级：一手官方 > 财经专线 > 第三方聚合">${esc(tierText)}</span>`;
        const lagStr = fmtLagText(ev.publish_lag_min);
        const lagBadge = lagStr ? `<span class="pill lag" title="捕获时间晚于源头发布时间 ${ev.publish_lag_min} 分钟（第三方转载或非实时抓取常见延迟）">⏱ ${esc(lagStr)}</span>` : "";
        const decayBadge = ev.is_fresh
          ? `<span class="pill fresh">⚡未开盘增量</span>`
          : `<span class="pill">⏳留存 ${Math.round((ev.decay_factor || 1) * 100)}% · T-${ev.sessions_elapsed}</span>`;
        const revBadge = ev.superseded
          ? `<span class="pill rev">🔄 已覆盖${ev.superseded_by ? "：" + esc(ev.superseded_by) : ""}</span>`
          : "";
        const scBadge = ev.supply_chain_entity
          ? `<span class="pill sc" title="${esc(ev.supply_chain_role || '')}">🧩 ${esc(ev.supply_chain_entity)}</span>`
          : "";
        const shkPill = ev.shock_label
          ? `<span class="pill rev">${esc(ev.shock_label)}${ev.materiality_label ? "·" + esc(ev.materiality_label) : ""}</span>`
          : "";
        const scStkBadge = (ev.a_share_stocks || []).slice(0, 2).map(s => {
          const code = String(s).split(" ")[0];
          const sq = scStkMap[code] || {};
          const chg = sq.change_pct;
          return `<span class="pill mono">${esc(s)}${chg != null ? ` <span class="${pctCls(chg)}">${fmtPct(chg)}</span>` : ""}</span>`;
        }).join("");
        const unexp = ev.is_unexpected ? `<span class="badge warn">🔥突发</span>` : "";
        const pubDisp = fmtUtc8Short(ev.published_at);
        const capDisp = fmtUtc8Short(ev.captured_at);
        const timeHtml = state.sortBy === "captured"
          ? `<span>📥 <strong class="mono">${esc(capDisp)}</strong> 捕获 · 🕒 发布 ${esc(pubDisp)} (UTC+8) · ${esc(ev.source)}</span>`
          : `<span>🕒 <strong class="mono">${esc(pubDisp)}</strong> 发布 · 📥 捕获 ${esc(capDisp)} (UTC+8) · ${esc(ev.source)}</span>`;
        return `<div class="ev-item ${ev.superseded ? "superseded" : ""}">
          <div class="ev-top">
            <a class="ev-title" href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${icon} ${esc(ev.summary || ev.title)}</a>
            <span class="num ${deltaCls}" style="flex-shrink:0;">${deltaStr}</span>
          </div>
          <div class="ev-meta">
            ${tierBadge}
            ${lagBadge}
            <span class="pill">${esc(ev._sector)}</span>
            ${scopeBadge}
            <span class="pill">${esc(TYPE_ZH[ev.event_type] || ev.event_type)}</span>
            <span class="pill">${esc(CONFIRM_ZH[ev.confirmation_level] || ev.confirmation_level)}</span>
            ${scBadge}
            ${shkPill}
            ${scStkBadge}
            ${decayBadge}
            ${revBadge}
            ${srcBadge}
            ${unexp}
            ${nums}
            ${tags}
            ${timeHtml}
          </div>
        </div>`;
      }).join("");
    }

    function renderAll() {
      updateSegActive();
      document.getElementById("data-updated").textContent = String(DATA.generated_at || "").replace("T", " ");
      const snap = currentSnapshot();
      renderMacroPulseQuotes();
      renderMacroWeather(snap);
      if (snap) {
        renderKpis(snap);
      } else {
        const rb = document.getElementById("regime-badge");
        rb.textContent = "暂无数据";
        rb.className = "badge";
      }
      renderShockRadar(snap);
      renderChart();
      renderPitLab();
      renderEvents();
      document.getElementById("footer-meta").textContent =
        `Event Radar · 零外部 CDN · 宏观定调 × 产业链渗透 × PIT实证（${DATA.rules_version}）· 全部时间戳统一 UTC+08:00 · 生成于 ${DATA.generated_at} · 仅供客观事实复盘，非投资建议`;
    }

    initDateSelect();
    renderAll();
    updateClockAndSchedule();
    setInterval(updateClockAndSchedule, 1000);
    setTimeout(() => { if (state.autoRefresh) checkForUpdate(false); }, 1500);
  </script>
</body>
</html>
"""


def build_html_dashboard(
    store: JsonlArchiveStore,
    sector_map: SectorMap | None = None,
    rules_path: Path | None = None,
    max_days: int = 10,
    max_events_per_sector: int = 18,
) -> dict[str, Any]:
    """Generate standalone zero-CDN macro-first sentiment dashboard (`views/dashboard.html` & `docs/dashboard.html`)."""
    smap = sector_map or SectorMap.load()
    rules = load_sentiment_rules(rules_path)
    lookback_days = int(rules.get("freshness", {}).get("rolling_lookback_days", 7))
    all_dates = sorted(store.list_dates("l0"), reverse=True)[:max_days]

    all_pairs: list[tuple[L0Event, L1Fact | None]] = []
    l0_all: list[L0Event] = []
    l1_by_id: dict[str, L1Fact] = {}
    if all_dates:
        earliest = (date.fromisoformat(all_dates[-1]) - timedelta(days=lookback_days + 2)).isoformat()
        latest = all_dates[0]
        l0_all = list(store.iter_l0(date_from=earliest, date_to=latest))
        l1_by_id = {
            f.event_id: f for f in store.iter_l1(date_from=earliest, date_to=latest)
        }
        all_pairs = [(ev, l1_by_id.get(ev.event_id)) for ev in l0_all]

    snapshots_by_date: dict[str, dict[str, Any]] = {}
    rules_version = str(rules.get("version", "sentiment-v2"))
    latest_rolling_snap = None

    for date_idx, date_str in enumerate(all_dates):
        win_map: dict[str, Any] = {}
        ev_cap = max_events_per_sector if date_idx == 0 else min(10, max_events_per_sector)
        for win in ("rolling", "pre_open", "session_day", "post_close"):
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
            win_map[win] = snap.to_dict(max_events_per_sector=ev_cap)
        snapshots_by_date[date_str] = win_map

    # Embed live global macro benchmark quotes so the macro weather panel pairs news with live pricing
    raw_quotes = load_macro_quotes_snapshot(store)
    price_history = load_price_history_snapshot(store)
    macro_quotes: list[dict[str, Any]] = []
    for qkey, short_lbl in _MACRO_PULSE_KEYS:
        q = raw_quotes.get(qkey)
        if isinstance(q, dict) and q.get("price") is not None:
            macro_quotes.append(
                {
                    "key": qkey,
                    "short_label": short_lbl,
                    "label": str(q.get("label") or short_lbl),
                    "price": q.get("price"),
                    "change_pct": q.get("change_pct"),
                    "unit": str(q.get("unit") or ""),
                    "as_of": str(q.get("as_of") or ""),
                }
            )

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
        etf_lookup: dict[str, dict[str, Any]] = {}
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

        stock_lookup = {
            k[4:]: {
                "code": k[4:],
                "label": str(v.get("label") or k[4:]),
                "price": v.get("price"),
                "change_pct": v.get("change_pct"),
            }
            for k, v in raw_quotes.items()
            if k.startswith("STK_") and isinstance(v, dict)
        }
        pulse_5d = {
            t["key"]: t["change_5d_pct"]
            for t in (impact_full.get("market_pulse", {}).get("tickers") or [])
            if t.get("change_5d_pct") is not None
        }
        impact_payload = {
            "market_pulse": impact_full.get("market_pulse", {}),
            "pulse_5d": pulse_5d,
            "etf_lookup": etf_lookup,
            "stock_lookup": stock_lookup,
            "top_shocks": impact_full.get("top_shocks", []),
            "pit_impact_stats": impact_full.get("pit_impact_stats", {}),
        }

    sector_chains: dict[str, list[dict[str, str]]] = {}
    featured_chains: list[dict[str, str]] = []
    try:
        from event_radar.chain_pages import _CATEGORY_ORDER, _CHAIN_DISPLAY_ORDER
        from event_radar.path_tracker import discover_tracker_rule_files, load_tracker_rules

        loaded_cfgs = [load_tracker_rules(p) for p in discover_tracker_rule_files()]
        loaded_cfgs.sort(
            key=lambda c: (
                _CATEGORY_ORDER.get(str(c.get("category_id", "")), 99),
                _CHAIN_DISPLAY_ORDER.get(str(c.get("id", "")), 99),
                str(c.get("id", "")),
            )
        )
        for cfg in loaded_cfgs:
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
        sector_chains = {}
        featured_chains = []

    generated_at = now_utc8_iso()
    payload = {
        "generated_at": generated_at,
        "rules_version": rules_version,
        "dates": all_dates,
        "snapshots": snapshots_by_date,
        "macro_quotes": macro_quotes,
        "impact": impact_payload,
        "sector_chains": sector_chains,
        "featured_chains": featured_chains,
    }
    json_blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html_content = _DASHBOARD_HTML_TEMPLATE.replace("__EVENT_RADAR_DATA__", json_blob)
    meta_content = json.dumps(
        {
            "generated_at": generated_at,
            "rules_version": rules_version,
            "latest_date": all_dates[0] if all_dates else "",
            "dates_included": len(all_dates),
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"

    store.guard.assert_clean(html_content, context="dashboard_html")
    store.guard.assert_clean(meta_content, context="dashboard_meta")

    views_html_path = store.data_dir / "views" / "dashboard.html"
    views_meta_path = store.data_dir / "views" / "meta.json"
    views_impact_path = store.data_dir / "views" / "impact.json"
    docs_html_path = store.data_dir / "docs" / "dashboard.html"
    docs_meta_path = store.data_dir / "docs" / "meta.json"
    nojekyll_path = store.data_dir / "docs" / ".nojekyll"

    for target in (views_html_path, docs_html_path):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(html_content, encoding="utf-8")
    for target in (views_meta_path, docs_meta_path):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(meta_content, encoding="utf-8")
    if impact_full:
        impact_content = json.dumps(impact_full, ensure_ascii=False, separators=(",", ":")) + "\n"
        store.guard.assert_clean(impact_content, context="impact_json")
        views_impact_path.parent.mkdir(parents=True, exist_ok=True)
        views_impact_path.write_text(impact_content, encoding="utf-8")
    nojekyll_path.write_text("", encoding="utf-8")

    return {
        "dates_included": len(all_dates),
        "views_dashboard": str(views_html_path),
        "pages_dashboard": str(docs_html_path),
        "pages_meta": str(docs_meta_path),
        "impact_json": str(views_impact_path) if impact_full else "",
        "macro_quotes_count": len(macro_quotes),
        "pit_aligned_count": impact_full.get("pit_impact_stats", {}).get("aligned_count", 0) if impact_full else 0,
        "bytes": len(html_content.encode("utf-8")),
    }
