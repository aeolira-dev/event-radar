"""Zero-LLM standalone interactive Dual-Market (CN A-Share vs US/Global) Investment Cockpit.

Generates the primary homepage (`docs/index.html` & `views/index.html`, plus
backwards-compatible `docs/dashboard.html` & `views/dashboard.html`) with:
1. Top dual-timezone trading-session clock strip (Beijing UTC+8 / US Eastern ET)
2. Top Global Macro Pulse strip (5-second macro mood bar + 7 cross-market pricing anchors)
3. Symmetrical Left/Right Dual-Market Split:
   - Left:  CN A-Share dedicated macro bar + benchmarks + 5-group Shenwan 31 sectors & ETFs
   - Right: US/Global dedicated macro bar + benchmarks + 6 core US sectors & ETFs/flagships
4. Progressive drill-down: click any macro bar or sector to jump into multi-topic
   World Macro Star-Maps (`tracker.html?view=...`) or plugin Industry Chains (`chains/*.html`).
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from event_radar.config import SectorMap
from event_radar.dual_market import build_dual_market_summary
from event_radar.impact import build_market_impact_report
from event_radar.models import L0Event, L1Fact, now_utc8_iso
from event_radar.quotes import load_macro_quotes_snapshot, load_price_history_snapshot
from event_radar.sentiment import compute_market_sentiment, load_sentiment_rules
from event_radar.sessions import build_session_window_spec, filter_pairs_for_window
from event_radar.storage import JsonlArchiveStore

_DASHBOARD_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>Event Radar · 全球宏观与双市场（A股 / 美股）投研总览</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><text y='24' font-size='24'>🧭</text></svg>" />
  <style>
    /* Unified Warm Editorial Paper & Warm Charcoal Design System (synced with tracker.html & chains.html) */
    :root, :root[data-theme="light"] {
      --bg: #f6f4ef;
      --paper: #efeae1;
      --card: #ffffff;
      --card-glass: rgba(255, 255, 255, 0.92);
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
      --card-glass: rgba(31, 36, 43, 0.92);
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
      padding: 0 0 56px;
      background: var(--bg);
      color: var(--text);
      font-family: var(--sans);
      font-size: 14px;
      line-height: 1.55;
      -webkit-font-smoothing: antialiased;
    }
    .page { max-width: 1440px; margin: 0 auto; padding: 12px 18px 0; display: flex; flex-direction: column; gap: 13px; }
    .mono { font-family: var(--mono); font-variant-numeric: tabular-nums; }
    .muted { color: var(--muted); }
    .row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .grp { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }

    /* Unified 3-Link Editorial Top Bar */
    .topbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 2px 2px 2px; }
    .brand { display: flex; align-items: center; gap: 9px; font-weight: 800; font-size: 15px; letter-spacing: -0.015em; }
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
    .nav-btn.accent { background: var(--accent-soft); color: var(--accent); border-color: rgba(201, 86, 40, 0.35); }
    .nav-btn.blue { background: var(--blue-soft); color: var(--accent-2); border-color: rgba(29, 91, 150, 0.32); }
    .nav-btn.sm { padding: 4px 10px; font-size: 11.5px; }

    /* Dual-Timezone Anchor Bar (Time First!) */
    .time-bar {
      background: var(--card); border: 1px solid var(--border); border-radius: 16px;
      padding: 10px 16px; box-shadow: var(--shadow-sm);
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
    }
    .clock-group { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
    .clock-pill {
      display: inline-flex; align-items: center; gap: 7px;
      padding: 5px 11px; border-radius: 10px; background: var(--paper); border: 1px solid var(--border);
      font-size: 12.5px;
    }
    .clock-pill strong { font-family: var(--mono); font-weight: 800; color: var(--text); }
    .sess-tag {
      padding: 2px 7px; border-radius: 999px; font-size: 11px; font-weight: 700;
      background: var(--card); border: 1px solid var(--border); color: var(--text-2);
    }
    .sess-tag.live { background: var(--bull-soft); color: var(--bull); border-color: rgba(21,128,61,0.28); }
    .sess-tag.pre { background: var(--warn-soft); color: var(--warn); border-color: rgba(180,105,14,0.28); }

    select.ctrl-select {
      appearance: none; background: var(--paper); color: var(--text);
      border: 1px solid var(--border); border-radius: 999px;
      padding: 5px 12px; font-size: 12px; font-weight: 600; cursor: pointer;
    }
    .seg {
      display: inline-flex; flex-wrap: wrap; background: var(--paper); border: 1px solid var(--border);
      border-radius: 999px; padding: 2px; gap: 2px;
    }
    .seg button {
      border: 0; background: transparent; color: var(--text-2);
      padding: 4px 10px; border-radius: 999px; font-size: 11.5px; font-weight: 600; cursor: pointer;
      transition: all 0.14s ease;
    }
    .seg button.active { background: var(--text); color: var(--bg); }

    /* Shared Badges & Mood Gauge Bar */
    .badge {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 2px 8px; border-radius: 999px; font-size: 11.5px; font-weight: 700;
      background: var(--paper); color: var(--text-2); white-space: nowrap; border: 1px solid transparent;
    }
    .badge.bull { background: var(--bull-soft); color: var(--bull); }
    .badge.bear { background: var(--bear-soft); color: var(--bear); }
    .badge.warn { background: var(--warn-soft); color: var(--warn); }
    .badge.info { background: var(--blue-soft); color: var(--accent-2); }
    .badge.warm { background: var(--accent-soft); color: var(--accent); }

    .mood-bar-wrap { display: flex; align-items: center; gap: 8px; width: 100%; }
    .mood-track {
      flex: 1; height: 12px; border-radius: 999px; background: var(--paper);
      border: 1px solid var(--border-strong); display: flex; position: relative;
      overflow: visible;
    }
    .mood-track::after {
      content: ""; position: absolute; left: 50%; top: -3px; bottom: -3px;
      width: 2.5px; margin-left: -1.25px; border-radius: 2px;
      background: var(--text); box-shadow: 0 0 0 1.5px var(--card);
      z-index: 3; pointer-events: none;
    }
    .mood-half { width: 50%; height: 100%; display: flex; overflow: hidden; }
    .mood-half.left { justify-content: flex-end; border-radius: 999px 0 0 999px; padding-right: 1px; }
    .mood-half.right { justify-content: flex-start; border-radius: 0 999px 999px 0; padding-left: 1px; }
    .mood-fill-bear { height: 100%; background: var(--bear); border-radius: 999px 0 0 999px; transition: width 0.25s ease, opacity 0.2s ease; }
    .mood-fill-bull { height: 100%; background: var(--bull); border-radius: 0 999px 999px 0; transition: width 0.25s ease, opacity 0.2s ease; }
    .mood-fill-bear.trailing, .mood-fill-bull.trailing { opacity: 0.48; }
    .mood-idx { font-family: var(--mono); font-size: 12.5px; font-weight: 800; min-width: 48px; text-align: right; }

    /* Top Full-Width Global Macro Pulse Strip */
    .global-card {
      background: var(--card); border: 1px solid var(--border-strong); border-radius: 18px;
      padding: 15px 18px; box-shadow: var(--shadow-sm);
      display: flex; flex-direction: column; gap: 11px;
    }
    .global-top { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .global-title { display: flex; align-items: center; gap: 8px; font-size: 16px; font-weight: 800; }
    .quote-tape {
      display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 7px;
    }
    @media (max-width: 1180px) { .quote-tape { grid-template-columns: repeat(4, minmax(0, 1fr)); } }
    @media (max-width: 640px) { .quote-tape { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .q-tile {
      background: var(--paper); border: 1px solid var(--border); border-radius: 11px;
      padding: 7px 10px; text-decoration: none; color: inherit;
      display: flex; flex-direction: column; gap: 2px; transition: all 0.14s ease;
    }
    .q-tile:hover { border-color: var(--accent); transform: translateY(-1px); background: var(--card); }
    .q-lbl { font-size: 11px; color: var(--muted); font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .q-val-row { display: flex; align-items: baseline; justify-content: space-between; gap: 4px; }
    .q-val { font-family: var(--mono); font-size: 13.5px; font-weight: 800; }
    .q-chg { font-family: var(--mono); font-size: 11px; font-weight: 700; }

    .lead-strip {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;
      padding: 8px 12px; border-radius: 11px; background: var(--paper); border: 1px solid var(--border);
      font-size: 12.5px;
    }
    .lead-link { color: var(--text); text-decoration: none; font-weight: 600; flex: 1; min-width: 240px; }
    .lead-link:hover { color: var(--accent); text-decoration: underline; }

    /* Symmetrical Dual-Market Split Grid (Left CN A-Share | Right US/Global) */
    .dual-grid {
      display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; align-items: start;
    }
    @media (max-width: 1040px) { .dual-grid { grid-template-columns: 1fr; } }

    .market-col {
      background: var(--card); border: 1px solid var(--border); border-radius: 18px;
      padding: 16px 18px; box-shadow: var(--shadow-sm);
      display: flex; flex-direction: column; gap: 12px;
    }
    .market-col.cn { border-top: 3.5px solid var(--accent); }
    .market-col.us { border-top: 3.5px solid var(--accent-2); }
    .col-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
    .col-title { margin: 0; font-size: 17px; font-weight: 800; display: flex; align-items: center; gap: 7px; }

    /* Per-Market Dedicated Macro Box */
    .sub-macro-box {
      background: var(--paper); border: 1px solid var(--border); border-radius: 14px;
      padding: 11px 13px; display: flex; flex-direction: column; gap: 8px;
      transition: border-color 0.14s ease;
    }
    .sub-macro-box:hover { border-color: var(--border-strong); }
    .sub-macro-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px; }
    .sub-macro-title { font-size: 13px; font-weight: 800; display: flex; align-items: center; gap: 6px; }

    /* Per-Market 6-Benchmark Mini Tape */
    .bench-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px; }
    @media (max-width: 520px) { .bench-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }

    /* Group Filter Pills */
    .pill-row { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }
    .pill-btn {
      border: 1px solid var(--border); background: var(--paper); color: var(--text-2);
      padding: 4px 10px; border-radius: 999px; font-size: 11.5px; font-weight: 600; cursor: pointer;
      transition: all 0.14s ease;
    }
    .pill-btn:hover { border-color: var(--border-strong); color: var(--text); }
    .pill-btn.active { background: var(--text); color: var(--bg); border-color: var(--text); }

    /* Sector Row Cards (Expandable on Click!) */
    .sec-list { display: flex; flex-direction: column; gap: 7px; }
    .sec-card {
      border: 1px solid var(--border); border-radius: 13px; background: var(--paper);
      overflow: hidden; transition: border-color 0.14s ease, box-shadow 0.14s ease;
    }
    .sec-card:hover { border-color: var(--border-strong); }
    .sec-card.open { border-color: var(--accent); background: var(--card); box-shadow: var(--shadow-sm); }
    .market-col.us .sec-card.open { border-color: var(--accent-2); }
    .sec-head {
      padding: 10px 12px; cursor: pointer; display: flex; flex-direction: column; gap: 6px;
      user-select: none;
    }
    .sec-top { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px; }
    .sec-name { font-size: 13.5px; font-weight: 800; display: flex; align-items: center; gap: 6px; }
    .sec-sub { font-size: 11.5px; color: var(--muted); }
    .sec-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 11.5px; }

    .chip-row { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; margin-top: 2px; }
    .ticker-chip {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 2px 7px; border-radius: 7px; background: var(--card); border: 1px solid var(--border);
      font-family: var(--mono); font-size: 11px; font-weight: 700; color: var(--text-2);
    }
    .chain-chip {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 2px 8px; border-radius: 999px; background: var(--accent-soft); color: var(--accent);
      border: 1px solid rgba(201, 86, 40, 0.25); font-size: 11px; font-weight: 700;
      text-decoration: none; transition: all 0.12s ease;
    }
    .chain-chip:hover { background: var(--accent); color: #fff; }
    .market-col.us .chain-chip { background: var(--blue-soft); color: var(--accent-2); border-color: rgba(29, 91, 150, 0.28); }
    .market-col.us .chain-chip:hover { background: var(--accent-2); color: #fff; }

    /* Expandable Event Drawer */
    .ev-drawer {
      border-top: 1px solid var(--border); padding: 10px 12px 12px;
      background: var(--card); display: flex; flex-direction: column; gap: 8px;
    }
    .ev-item {
      display: flex; flex-direction: column; gap: 3px;
      padding: 7px 10px; border-radius: 10px; background: var(--paper); border: 1px solid var(--border);
      border-left: 3px solid var(--muted);
    }
    .ev-item.positive { border-left-color: var(--bull); }
    .ev-item.negative { border-left-color: var(--bear); }
    .ev-item.mixed { border-left-color: var(--warn); }
    .ev-item a { color: var(--text); text-decoration: none; font-weight: 600; font-size: 12.5px; line-height: 1.45; }
    .ev-item a:hover { color: var(--accent); text-decoration: underline; }
    .ev-foot { display: flex; flex-wrap: wrap; align-items: center; gap: 7px; font-size: 11px; color: var(--muted); }

    /* Bottom Research Sections (Shocks & Collapsible PIT Lab) */
    .section-card {
      background: var(--card); border: 1px solid var(--border); border-radius: 18px;
      padding: 15px 18px; box-shadow: var(--shadow-sm);
    }
    .shock-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; margin-top: 10px; }
    @media (max-width: 860px) { .shock-grid { grid-template-columns: 1fr; } }
    .shock-card {
      background: var(--paper); border: 1px solid var(--border); border-radius: 13px;
      padding: 11px 13px; display: flex; flex-direction: column; gap: 6px;
      border-left: 3.5px solid var(--accent);
    }
    .shock-card.neg { border-left-color: var(--bear); }
    .shock-card.pos { border-left-color: var(--bull); }

    details.pit-box summary {
      cursor: pointer; list-style: none; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;
      font-weight: 800; font-size: 15px;
    }
    details.pit-box summary::-webkit-details-marker { display: none; }
    .pit-kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; margin-top: 12px; }
    @media (max-width: 720px) { .pit-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .kpi { background: var(--paper); border: 1px solid var(--border); border-radius: 12px; padding: 9px 12px; }
    .kpi-lbl { font-size: 11.5px; color: var(--muted); font-weight: 600; }
    .kpi-val { font-family: var(--mono); font-size: 18px; font-weight: 800; margin-top: 2px; }

    .pos { color: var(--bull); }
    .neg { color: var(--bear); }
    .empty { padding: 14px; text-align: center; color: var(--muted); font-size: 12.5px; background: var(--paper); border-radius: 12px; }
    footer { text-align: center; font-size: 11.5px; color: var(--muted); padding-top: 8px; }
  </style>
</head>
<body>
  <div class="page">
    <!-- Unified 3-Tab Top Bar -->
    <div class="topbar">
      <div class="brand">
        <span class="brand-mark">🧭</span>
        <span>Event Radar · 全球宏观与双市场投研终端</span>
      </div>
      <div class="grp">
        <a class="nav-btn primary" href="./index.html" title="首页：时间锚 + 全球宏观条 + A股/美股左右分栏总览">🧭 双市场总览</a>
        <a class="nav-btn" href="./tracker.html" title="深度研究：世界宏观全景星图 & 可扩展宏观专题子图">🌍 世界宏观星图</a>
        <a class="nav-btn" href="./chains.html" title="深度研究：跨市场产业链图谱与百科手册库">🧬 深度产业链库</a>
        <button id="theme-toggle" class="nav-btn" type="button" onclick="toggleTheme()" title="切换浅色/深色主题">🌙</button>
      </div>
    </div>

    <!-- Step 1: Dual-Timezone & Session Anchor Bar (Time First!) -->
    <div class="time-bar">
      <div class="clock-group">
        <div class="clock-pill">
          <span>🇨🇳 北京</span>
          <strong id="clock-cn">--:--:--</strong>
          <span id="sess-cn" class="sess-tag">--</span>
        </div>
        <div class="clock-pill">
          <span>🇺🇸 美东</span>
          <strong id="clock-us">--:--:--</strong>
          <span id="sess-us" class="sess-tag">--</span>
        </div>
        <div class="clock-pill">
          <span class="muted">📡 数据快照</span>
          <strong id="snap-ts">--</strong>
        </div>
      </div>
      <div class="grp">
        <select id="date-select" class="ctrl-select" onchange="onDateChange(this.value)" title="切换归档日期"></select>
        <div id="win-seg" class="seg" role="tablist" aria-label="交易时段窗口">
          <button type="button" data-win="rolling" class="active" onclick="onWinChange('rolling')">实时滚动</button>
          <button type="button" data-win="pre_open" onclick="onWinChange('pre_open')">盘前</button>
          <button type="button" data-win="session_day" onclick="onWinChange('session_day')">盘中</button>
          <button type="button" data-win="post_close" onclick="onWinChange('post_close')">盘后</button>
        </div>
      </div>
    </div>

    <!-- Step 2: Top Full-Width Global Macro Pulse Strip -->
    <section class="global-card" id="global-macro-section">
      <div class="global-top">
        <div class="global-title">
          <span>🌍 全球宏观总情绪</span>
          <span id="gm-regime" class="badge">--</span>
          <span id="gm-counts" class="muted" style="font-size:12px;font-weight:600;">--</span>
        </div>
        <div class="grp">
          <button id="gm-toggle-btn" type="button" class="nav-btn sm" onclick="toggleDrawer('global_macro')">展开全球宏观快讯 ▾</button>
          <a class="nav-btn sm accent" href="./tracker.html?view=macro_global">🌍 进入世界宏观星图 ↗</a>
          <a class="nav-btn sm blue" href="./tracker.html?view=macro_topic_geopolitics">🌐 地缘关税与大宗专题 ↗</a>
        </div>
      </div>
      <div id="gm-gauge"></div>
      <div id="gm-quotes" class="quote-tape"></div>
      <div id="gm-lead" class="lead-strip"></div>
      <div id="gm-drawer" class="ev-drawer" style="display:none;border-radius:12px;border:1px solid var(--border);"></div>
    </section>

    <!-- Step 3: Symmetrical Dual-Market Split (Left: CN A-Share | Right: US/Global) -->
    <div class="dual-grid">
      <!-- LEFT COLUMN: CN A-SHARE -->
      <section class="market-col cn">
        <div class="col-head">
          <h2 class="col-title">🇨🇳 A 股 &amp; 中资市场</h2>
          <div class="grp">
            <a class="nav-btn sm accent" href="./tracker.html?view=macro_topic_cn_policy">🇨🇳 中国宏观专题 ↗</a>
            <a class="nav-btn sm" href="./tracker.html?view=sw_industries">🏭 31行业星图 ↗</a>
          </div>
        </div>

        <div class="sub-macro-box" id="cn-macro-box"></div>
        <div class="bench-grid" id="cn-benchmarks"></div>

        <div class="row" style="margin-top:2px;">
          <div style="font-size:13.5px;font-weight:800;">📊 A 股行业细分冷暖 × 真实 ETF 涨跌</div>
          <label style="font-size:11.5px;color:var(--muted);display:inline-flex;align-items:center;gap:4px;cursor:pointer;">
            <input type="checkbox" id="cn-show-quiet" onchange="renderDualColumns()" /> 显示静默行业
          </label>
        </div>
        <div id="cn-group-pills" class="pill-row"></div>
        <div id="cn-sector-list" class="sec-list"></div>
      </section>

      <!-- RIGHT COLUMN: US / GLOBAL -->
      <section class="market-col us">
        <div class="col-head">
          <h2 class="col-title">🇺🇸 美股 &amp; 全球科技/大宗</h2>
          <div class="grp">
            <a class="nav-btn sm blue" href="./tracker.html?view=macro_topic_us_liquidity">🇺🇸 美国宏观专题 ↗</a>
            <a class="nav-btn sm" href="./chains.html">🧬 跨市场产业链 ↗</a>
          </div>
        </div>

        <div class="sub-macro-box" id="us-macro-box"></div>
        <div class="bench-grid" id="us-benchmarks"></div>

        <div class="row" style="margin-top:2px;">
          <div style="font-size:13.5px;font-weight:800;">📊 美股核心板块冷暖 × ETF / 龙头锚</div>
          <span class="muted" style="font-size:11.5px;">点击板块展开事件与关联产业链</span>
        </div>
        <div id="us-sector-list" class="sec-list"></div>
      </section>
    </div>

    <!-- Step 4: Cross-Market Shock Radar -->
    <section class="section-card" id="shock-section">
      <div class="row">
        <div>
          <div style="font-size:15.5px;font-weight:800;">⚡ 跨市场突发冲击 &amp; 产业链角色穿透</div>
          <div class="muted" style="font-size:12px;">当海外龙头、核心供链或宏观政策突发异动时，自动穿透传导角色与关联板块</div>
        </div>
        <a class="nav-btn sm" href="./chains.html">查看全部产业链图谱 ↗</a>
      </div>
      <div id="shock-grid" class="shock-grid"></div>
    </section>

    <!-- Step 5: Collapsible Zero-LLM PIT Verification Lab -->
    <section class="section-card">
      <details class="pit-box" id="pit-details">
        <summary>
          <span>🧪 零大模型 PIT 资讯冲击实证验证台（点击展开统计）</span>
          <span id="pit-summary-badge" class="badge info">严格以 captured_at 对齐</span>
        </summary>
        <div id="pit-body"></div>
      </details>
    </section>

    <footer>
      Event Radar · 100% 确定性规则派生（零 LLM 主观涨跌预测 · 严格 PIT 双时间戳归档 · 仅作投研参考，不构成投资建议）
    </footer>
  </div>

  <script>
    const DATA = __EVENT_RADAR_DATA__;
    const STATE = {
      date: (DATA.dates && DATA.dates[0]) || "",
      win: "rolling",
      cnGroup: "all",
      cnExpanded: false,
      openDrawers: new Set(),
    };

    function esc(s) {
      return String(s == null ? "" : s)
        .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
    }

    function applyTheme(t) {
      document.documentElement.setAttribute("data-theme", t);
      const btn = document.getElementById("theme-toggle");
      if (btn) btn.textContent = t === "dark" ? "☀️" : "🌙";
      try { localStorage.setItem("event_radar_theme", t); } catch (e) {}
    }
    function toggleTheme() {
      const cur = document.documentElement.getAttribute("data-theme") || "light";
      applyTheme(cur === "dark" ? "light" : "dark");
    }
    (function initTheme() {
      try {
        const saved = localStorage.getItem("event_radar_theme");
        if (saved === "dark" || saved === "light") applyTheme(saved);
      } catch (e) {}
    })();

    // Live Dual-Timezone Market Session Clocks (Beijing UTC+8 & US Eastern ET)
    function updateClocks() {
      const now = new Date();
      try {
        const cnFmt = new Intl.DateTimeFormat("zh-CN", {
          timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit",
          hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
        });
        const cnParts = new Intl.DateTimeFormat("en-US", {
          timeZone: "Asia/Shanghai", weekday: "short", hour: "2-digit", minute: "2-digit", hour12: false,
        }).formatToParts(now);
        const cnMap = Object.fromEntries(cnParts.map(p => [p.type, p.value]));
        const cnMin = parseInt(cnMap.hour || "0", 10) * 60 + parseInt(cnMap.minute || "0", 10);
        const cnWk = cnMap.weekday || "";
        document.getElementById("clock-cn").textContent = cnFmt.format(now);
        const cnSessEl = document.getElementById("sess-cn");
        if (cnWk === "Sat" || cnWk === "Sun") {
          cnSessEl.textContent = "周末休市"; cnSessEl.className = "sess-tag";
        } else if (cnMin >= 555 && cnMin < 570) {
          cnSessEl.textContent = "集合竞价"; cnSessEl.className = "sess-tag pre";
        } else if ((cnMin >= 570 && cnMin <= 690) || (cnMin >= 780 && cnMin <= 900)) {
          cnSessEl.textContent = "A股交易中"; cnSessEl.className = "sess-tag live";
        } else if (cnMin > 690 && cnMin < 780) {
          cnSessEl.textContent = "午间休市"; cnSessEl.className = "sess-tag pre";
        } else if (cnMin < 555) {
          cnSessEl.textContent = "盘前准备"; cnSessEl.className = "sess-tag pre";
        } else {
          cnSessEl.textContent = "A股已收盘"; cnSessEl.className = "sess-tag";
        }

        const usFmt = new Intl.DateTimeFormat("zh-CN", {
          timeZone: "America/New_York", month: "2-digit", day: "2-digit",
          hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
        });
        const usParts = new Intl.DateTimeFormat("en-US", {
          timeZone: "America/New_York", weekday: "short", hour: "2-digit", minute: "2-digit", hour12: false,
        }).formatToParts(now);
        const usMap = Object.fromEntries(usParts.map(p => [p.type, p.value]));
        const usMin = parseInt(usMap.hour || "0", 10) * 60 + parseInt(usMap.minute || "0", 10);
        const usWk = usMap.weekday || "";
        document.getElementById("clock-us").textContent = usFmt.format(now);
        const usSessEl = document.getElementById("sess-us");
        if (usWk === "Sat" || usWk === "Sun") {
          usSessEl.textContent = "周末休市"; usSessEl.className = "sess-tag";
        } else if (usMin >= 240 && usMin < 570) {
          usSessEl.textContent = "美股盘前"; usSessEl.className = "sess-tag pre";
        } else if (usMin >= 570 && usMin <= 960) {
          usSessEl.textContent = "美股交易中"; usSessEl.className = "sess-tag live";
        } else if (usMin > 960 && usMin <= 1200) {
          usSessEl.textContent = "美股盘后"; usSessEl.className = "sess-tag pre";
        } else {
          usSessEl.textContent = "休市·昨夜已收"; usSessEl.className = "sess-tag";
        }
      } catch (e) {}
    }

    function fmtPct(v) {
      if (v == null || isNaN(Number(v))) return "--";
      const n = Number(v);
      return (n > 0 ? "+" : "") + n.toFixed(2) + "%";
    }
    function pctCls(v) {
      if (v == null || isNaN(Number(v))) return "muted";
      return Number(v) > 0 ? "pos" : (Number(v) < 0 ? "neg" : "muted");
    }
    function fmtPrice(v, unit) {
      if (v == null || isNaN(Number(v))) return "--";
      const n = Number(v);
      const s = n >= 1000 ? n.toFixed(1) : (n >= 10 ? n.toFixed(2) : n.toFixed(3));
      return unit === "%" ? s + "%" : s;
    }
    function regimeClass(regime, net) {
      const r = String(regime || "");
      if (r.includes("分歧") || r.includes("拉锯")) return "warn";
      if (r.includes("顺") || r.includes("暖") || r.includes("多头") || r.includes("偏多")) return "bull";
      if (r.includes("逆") || r.includes("空") || r.includes("险") || r.includes("冷") || r.includes("压")) return "bear";
      if (net >= 12) return "bull";
      if (net <= -12) return "bear";
      return "";
    }

    function renderMoodBar(gauge) {
      const bull = Number(gauge.bull_score || 0);
      const bear = Number(gauge.bear_score || 0);
      const idx = Number(gauge.sentiment_index || 0);
      const total = bull + bear;
      const denom = Math.max(120, total);
      const bullPct = Math.min(98, Math.round((bull / denom) * 100));
      const bearPct = Math.min(98, Math.round((bear / denom) * 100));
      const diff = bull - bear;
      const bearTrail = diff >= 12 ? " trailing" : "";
      const bullTrail = diff <= -12 ? " trailing" : "";
      const idxTxt = (idx > 0 ? "+" : "") + idx.toFixed(0);
      const idxCls = idx > 8 ? "pos" : (idx < -8 ? "neg" : "muted");
      return `
        <div class="mood-bar-wrap" title="空头权重 ${bear.toFixed(1)} vs 多头权重 ${bull.toFixed(1)}（中间竖线为 0 轴，条长按多空占比等比缩放）">
          <span class="mono neg" style="font-size:11px;min-width:38px;">空 ${bear.toFixed(0)}</span>
          <div class="mood-track">
            <div class="mood-half left"><div class="mood-fill-bear${bearTrail}" style="width:${bearPct}%"></div></div>
            <div class="mood-half right"><div class="mood-fill-bull${bullTrail}" style="width:${bullPct}%"></div></div>
          </div>
          <span class="mono pos" style="font-size:11px;min-width:38px;text-align:right;">多 ${bull.toFixed(0)}</span>
          <span class="mood-idx ${idxCls}">${idxTxt}</span>
        </div>`;
    }

    function renderQuoteTile(q, viewName) {
      const href = `./tracker.html?view=${encodeURIComponent(viewName || "macro_global")}&node=${encodeURIComponent(q.target_node || "")}`;
      return `
        <a class="q-tile" href="${href}" title="${esc(q.label)} · 点击在宏观星图查看因果传导">
          <span class="q-lbl">${esc(q.short_label || q.key)}</span>
          <div class="q-val-row">
            <span class="q-val">${esc(fmtPrice(q.price, q.unit))}</span>
            <span class="q-chg ${pctCls(q.change_pct)}">${esc(fmtPct(q.change_pct))}</span>
          </div>
        </a>`;
    }

    function renderEventList(events, emptyText) {
      if (!events || !events.length) {
        return `<div class="empty">${esc(emptyText || "当前窗口暂无新增重要事件")}</div>`;
      }
      return events.slice(0, 8).map(ev => {
        const pol = ev.fact_polarity || "neutral";
        const polIcon = pol === "positive" ? "🟢" : (pol === "negative" ? "🔴" : (pol === "mixed" ? "🟡" : "⚪"));
        const unexp = ev.is_unexpected ? `<span class="badge warm" style="padding:1px 6px;font-size:10.5px;">⚡突发</span>` : "";
        const ts = String(ev.captured_at || "").slice(5, 16).replace("T", " ");
        const nums = (ev.key_numbers && ev.key_numbers.length)
          ? `<span class="mono" style="color:var(--accent-2);">${esc(ev.key_numbers.slice(0, 2).join(" · "))}</span>` : "";
        return `
          <div class="ev-item ${esc(pol)}">
            <a href="${esc(ev.url || "#")}" target="_blank" rel="noopener noreferrer">${polIcon} ${esc(ev.summary || ev.title)}</a>
            <div class="ev-foot">
              ${unexp}
              <span>${esc(ev.source_tier_label || ev.source || "")}</span>
              ${ev.origin_publisher ? `<span>· ${esc(ev.origin_publisher)}</span>` : ""}
              <span class="mono">· ${esc(ts)}</span>
              ${nums}
            </div>
          </div>`;
      }).join("");
    }

    function currentDual() {
      const dmByDate = DATA.dual_market || {};
      const dateEntry = dmByDate[STATE.date] || Object.values(dmByDate)[0] || {};
      return dateEntry[STATE.win] || dateEntry.rolling || null;
    }

    function toggleDrawer(key) {
      if (STATE.openDrawers.has(key)) STATE.openDrawers.delete(key);
      else STATE.openDrawers.add(key);
      renderAll();
    }

    function onDateChange(val) {
      STATE.date = val;
      renderAll();
    }
    function onWinChange(win) {
      STATE.win = win;
      document.querySelectorAll("#win-seg button").forEach(b => {
        b.classList.toggle("active", b.getAttribute("data-win") === win);
      });
      renderAll();
    }
    function onCnGroup(gid) {
      STATE.cnGroup = gid;
      STATE.cnExpanded = false;
      renderDualColumns();
    }
    function toggleCnExpand() {
      STATE.cnExpanded = !STATE.cnExpanded;
      renderDualColumns();
    }

    function renderGlobalMacro(dm) {
      const gm = dm.global_macro || {};
      const regEl = document.getElementById("gm-regime");
      regEl.textContent = gm.regime || "中性观望";
      regEl.className = "badge " + regimeClass(gm.regime, gm.net_score || 0);
      document.getElementById("gm-counts").textContent =
        `共 ${gm.total_count || 0} 条全球宏观事实（利多 ${gm.pos_count || 0} / 利空 ${gm.neg_count || 0} · 突发 ${gm.unexpected_count || 0}）`;
      document.getElementById("gm-gauge").innerHTML = renderMoodBar(gm);
      document.getElementById("gm-quotes").innerHTML =
        (gm.quotes || []).map(q => renderQuoteTile(q, "macro_global")).join("");

      const lead = (gm.events || [])[0];
      const leadEl = document.getElementById("gm-lead");
      if (lead) {
        const ts = String(lead.captured_at || "").slice(5, 16).replace("T", " ");
        leadEl.innerHTML = `
          <span class="badge warm">首要动态</span>
          <a class="lead-link" href="${esc(lead.url || "#")}" target="_blank" rel="noopener noreferrer">${esc(lead.summary || lead.title)}</a>
          <span class="mono muted" style="font-size:11.5px;">${esc(ts)}</span>`;
      } else {
        leadEl.innerHTML = `<span class="muted">当前时段暂无新增全球宏观首要事件</span>`;
      }

      const open = STATE.openDrawers.has("global_macro");
      const dr = document.getElementById("gm-drawer");
      dr.style.display = open ? "flex" : "none";
      document.getElementById("gm-toggle-btn").textContent = open ? "收起全球宏观快讯 ▴" : "展开全球宏观快讯 ▾";
      if (open) {
        dr.innerHTML = renderEventList(gm.events, "暂无全球宏观快讯");
      }
    }

    function renderSubMacroBox(containerId, drawerKey, title, macroObj, btnText, btnCls) {
      const m = macroObj || {};
      const open = STATE.openDrawers.has(drawerKey);
      const lead = (m.events || [])[0];
      const el = document.getElementById(containerId);
      el.innerHTML = `
        <div class="sub-macro-head">
          <div class="sub-macro-title">
            <span>${title}</span>
            <span class="badge ${regimeClass(m.regime, m.net_score || 0)}">${esc(m.regime || "中性观望")}</span>
            <span class="muted" style="font-size:11.5px;font-weight:600;">${m.total_count || 0} 条 · 突发 ${m.unexpected_count || 0}</span>
          </div>
          <div class="grp">
            <button type="button" class="nav-btn sm" onclick="toggleDrawer('${drawerKey}')">${open ? "收起 ▴" : "快讯 ▾"}</button>
            <a class="nav-btn sm ${btnCls}" href="${esc(m.drilldown_url || "./tracker.html")}">${esc(btnText)}</a>
          </div>
        </div>
        ${renderMoodBar(m)}
        ${lead ? `<div style="font-size:12px;color:var(--text-2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">
          <strong style="color:var(--text);">最新：</strong><a href="${esc(lead.url || "#")}" target="_blank" rel="noopener noreferrer" style="color:inherit;text-decoration:none;">${esc(lead.summary || lead.title)}</a>
        </div>` : `<div class="muted" style="font-size:12px;">本窗口暂无新增本市场宏观事件</div>`}
        ${open ? `<div class="ev-drawer" style="margin-top:4px;border-radius:10px;border:1px solid var(--border);">${renderEventList(m.events, "暂无本市场宏观快讯")}</div>` : ""}`;
    }

    function renderDualColumns() {
      const dm = currentDual();
      if (!dm) return;

      // Left Column: CN Macro + Benchmarks + Grouped SW Sectors
      renderSubMacroBox("cn-macro-box", "cn_macro", "🧭 A 股专属宏观情绪", dm.cn_macro, "细究中国宏观 ↗", "accent");
      const cnM = dm.cn_market || {};
      document.getElementById("cn-benchmarks").innerHTML =
        (cnM.benchmarks || []).map(q => renderQuoteTile(q, "macro_topic_cn_policy")).join("");

      const groups = cnM.groups || [];
      const pillsHtml = [`<button type="button" class="pill-btn ${STATE.cnGroup === "all" ? "active" : ""}" onclick="onCnGroup('all')">全部分组</button>`]
        .concat(groups.map(g =>
          `<button type="button" class="pill-btn ${STATE.cnGroup === g.id ? "active" : ""}" onclick="onCnGroup('${esc(g.id)}')">${esc(g.icon)} ${esc(g.name)} (${g.total_count})</button>`
        )).join("");
      document.getElementById("cn-group-pills").innerHTML = pillsHtml;

      const showQuiet = document.getElementById("cn-show-quiet").checked;
      let cnSectors = [];
      groups.forEach(g => {
        if (STATE.cnGroup !== "all" && g.id !== STATE.cnGroup) return;
        (g.sectors || []).forEach(s => {
          if (!showQuiet && (s.total_count || 0) === 0) return;
          cnSectors.push({ ...s, group_name: g.name });
        });
      });
      cnSectors.sort((a, b) => Math.abs(b.net_score || 0) - Math.abs(a.net_score || 0) || (b.total_count || 0) - (a.total_count || 0));

      const cnListEl = document.getElementById("cn-sector-list");
      const defaultLimit = 8;
      const shouldSlice = STATE.cnGroup === "all" && !STATE.cnExpanded && cnSectors.length > defaultLimit;
      const visibleCn = shouldSlice ? cnSectors.slice(0, defaultLimit) : cnSectors;
      if (!visibleCn.length) {
        cnListEl.innerHTML = `<div class="empty">当前筛选暂无活跃行业，可勾选「显示静默行业」查看全部 31 个申万行业。</div>`;
      } else {
        const cardsHtml = visibleCn.map(s => {
          const dKey = "cn_sec_" + s.sector;
          const open = STATE.openDrawers.has(dKey);
          const chains = (s.chains || []).map(c =>
            `<a class="chain-chip" href="./chains/${esc(c.id)}.html" onclick="event.stopPropagation()" title="进入深度产业链百科">${esc(c.icon)} ${esc(c.short_name)} ↗</a>`
          ).join("");
          return `
            <div class="sec-card ${open ? "open" : ""}">
              <div class="sec-head" onclick="toggleDrawer('${esc(dKey)}')">
                <div class="sec-top">
                  <div class="sec-name">
                    <span>${esc(s.sector)}</span>
                    <span class="badge ${regimeClass(s.regime, s.net_score)}">${esc(s.regime)}</span>
                    <span class="muted" style="font-size:11px;font-weight:600;">${s.total_count}条</span>
                  </div>
                  <div class="sec-meta">
                    <span class="mono" style="font-weight:700;">${esc(s.etf_name || "")}</span>
                    <span class="mono ${pctCls(s.etf_change_1d_pct)}" style="font-weight:800;">${esc(fmtPct(s.etf_change_1d_pct))}</span>
                    <span class="badge" style="font-size:10.5px;">${esc(s.alignment_label || "")}</span>
                  </div>
                </div>
                ${renderMoodBar(s)}
                ${chains ? `<div class="chip-row">${chains}</div>` : ""}
              </div>
              ${open ? `
                <div class="ev-drawer">
                  <div class="row">
                    <span class="muted" style="font-size:11.5px;">申万一级 · ${esc(s.sector)}（${esc(s.etf_symbol || "-")} · 5日 ${esc(fmtPct(s.etf_change_5d_pct))}）</span>
                    <div class="grp">
                      ${chains}
                      <a class="nav-btn sm" href="./tracker.html?view=sw_industries">在行业星图查看 ↗</a>
                    </div>
                  </div>
                  ${renderEventList(s.events, "该行业本窗口暂无新增明细")}
                </div>` : ""}
            </div>`;
        }).join("");
        const moreBtn = (STATE.cnGroup === "all" && cnSectors.length > defaultLimit)
          ? `<button type="button" class="nav-btn" style="width:100%;justify-content:center;margin-top:4px;" onclick="toggleCnExpand()">${
              STATE.cnExpanded
                ? "收起至前 8 个最活跃申万行业（与右栏美股对称） ▴"
                : `展开全部 ${cnSectors.length} 个申万行业（还有 ${cnSectors.length - defaultLimit} 个） ▾`
            }</button>`
          : "";
        cnListEl.innerHTML = cardsHtml + moreBtn;
      }

      // Right Column: US Macro + Benchmarks + 6 Core US Sectors
      renderSubMacroBox("us-macro-box", "us_macro", "🧭 美股专属宏观情绪", dm.us_macro, "细究美国宏观 ↗", "blue");
      const usM = dm.us_market || {};
      document.getElementById("us-benchmarks").innerHTML =
        (usM.benchmarks || []).map(q => renderQuoteTile(q, "macro_topic_us_liquidity")).join("");

      const usSectors = usM.sectors || [];
      const usListEl = document.getElementById("us-sector-list");
      usListEl.innerHTML = usSectors.map(s => {
        const dKey = "us_sec_" + s.id;
        const open = STATE.openDrawers.has(dKey);
        const tickers = (s.tickers || []).slice(0, 5).map(t =>
          `<span class="ticker-chip">${esc(t.label)} <span class="${pctCls(t.change_pct)}">${esc(fmtPct(t.change_pct))}</span></span>`
        ).join("");
        const chains = (s.chains || []).map(c =>
          `<a class="chain-chip" href="./chains/${esc(c.id)}.html" onclick="event.stopPropagation()" title="进入跨市场深度产业链">${esc(c.icon)} ${esc(c.short_name)} ↗</a>`
        ).join("");
        return `
          <div class="sec-card ${open ? "open" : ""}">
            <div class="sec-head" onclick="toggleDrawer('${esc(dKey)}')">
              <div class="sec-top">
                <div>
                  <div class="sec-name">
                    <span>${esc(s.icon)} ${esc(s.name)}</span>
                    <span class="badge ${regimeClass(s.regime, s.net_score)}">${esc(s.regime)}</span>
                    <span class="muted" style="font-size:11px;font-weight:600;">${s.total_count}条</span>
                  </div>
                  <div class="sec-sub">${esc(s.subtitle || "")}</div>
                </div>
                <div class="sec-meta">
                  <span class="mono" style="font-weight:700;">${esc(s.etf_label || "")}</span>
                  <span class="mono ${pctCls(s.etf_change_1d_pct)}" style="font-weight:800;">${esc(fmtPct(s.etf_change_1d_pct))}</span>
                </div>
              </div>
              ${renderMoodBar(s)}
              <div class="chip-row">${tickers}${chains}</div>
            </div>
            ${open ? `
              <div class="ev-drawer">
                <div class="row">
                  <span class="muted" style="font-size:11.5px;">美股板块锚：${esc(s.etf_label || "-")}（5日 ${esc(fmtPct(s.etf_change_5d_pct))}）</span>
                  <div class="grp">
                    ${chains}
                    <a class="nav-btn sm blue" href="./tracker.html?view=macro_global&node=${encodeURIComponent(s.macro_node || "")}">在宏观星图定位 ↗</a>
                  </div>
                </div>
                ${renderEventList(s.events, "该美股板块本窗口暂无新增快讯")}
              </div>` : ""}
          </div>`;
      }).join("");
    }

    function renderShocksAndPit() {
      const impact = DATA.impact || {};
      const shocks = (impact.top_shocks || []).slice(0, 6);
      const shockSec = document.getElementById("shock-section");
      const shockGrid = document.getElementById("shock-grid");
      if (!shocks.length) {
        shockSec.style.display = "none";
      } else {
        shockSec.style.display = "block";
        shockGrid.innerHTML = shocks.map(sh => {
          const cls = sh.fact_polarity === "negative" ? "neg" : (sh.fact_polarity === "positive" ? "pos" : "");
          const role = sh.supply_chain_role || sh.shock_label || sh.sector;
          const etfTxt = sh.sector_etf_1d_pct != null ? `${sh.sector} ETF ${fmtPct(sh.sector_etf_1d_pct)}` : sh.sector;
          return `
            <div class="shock-card ${cls}">
              <div class="row">
                <span class="badge warm">${esc(sh.shock_icon || "⚡")} ${esc(role)}</span>
                <span class="mono ${pctCls(sh.sector_etf_1d_pct)}" style="font-size:11.5px;font-weight:700;">${esc(etfTxt)}</span>
              </div>
              <a href="${esc(sh.url || "#")}" target="_blank" rel="noopener noreferrer" style="color:var(--text);font-weight:700;font-size:13px;text-decoration:none;">${esc(sh.summary || sh.title)}</a>
              ${sh.plain_explainer ? `<div class="muted" style="font-size:11.5px;">${esc(sh.plain_explainer)}</div>` : ""}
            </div>`;
        }).join("");
      }

      const pit = impact.pit_impact_stats || {};
      const ov = pit.overall || {};
      const aligned = Number(pit.aligned_count || 0);
      document.getElementById("pit-summary-badge").textContent =
        aligned > 0 ? `已验证 ${aligned} 条 · 命中率 ${ov.hit_rate_pct ?? "--"}%` : "样本持续累积中（严格 captured_at 对齐）";
      document.getElementById("pit-body").innerHTML = `
        <div class="pit-kpis">
          <div class="kpi"><div class="kpi-lbl">PIT 对齐样本数</div><div class="kpi-val">${aligned}</div></div>
          <div class="kpi"><div class="kpi-lbl">方向命中率</div><div class="kpi-val">${ov.hit_rate_pct != null ? ov.hit_rate_pct + "%" : "--"}</div></div>
          <div class="kpi"><div class="kpi-lbl">利好 T+1 ETF 均值</div><div class="kpi-val ${pctCls(ov.mean_pos_t1_pct)}">${fmtPct(ov.mean_pos_t1_pct)}</div></div>
          <div class="kpi"><div class="kpi-lbl">利空 T+1 ETF 均值</div><div class="kpi-val ${pctCls(ov.mean_neg_t1_pct)}">${fmtPct(ov.mean_neg_t1_pct)}</div></div>
        </div>
        <div class="muted" style="font-size:12px;margin-top:8px;">
          严格使用 <code>L0.captured_at</code> 映射到次一交易日 A 股行业 ETF 涨跌幅，杜绝未来函数；随着每日归档积累，实证样本将持续自动扩充。
        </div>`;
    }

    function renderAll() {
      const dm = currentDual();
      if (dm) {
        renderGlobalMacro(dm);
        renderDualColumns();
      }
      renderShocksAndPit();
    }

    (function boot() {
      const sel = document.getElementById("date-select");
      const dates = DATA.dates || [];
      sel.innerHTML = dates.length
        ? dates.map(d => `<option value="${esc(d)}">${esc(d)}</option>`).join("")
        : `<option value="">暂无归档</option>`;
      if (STATE.date) sel.value = STATE.date;
      document.getElementById("snap-ts").textContent = String(DATA.generated_at || "").slice(0, 16).replace("T", " ");
      updateClocks();
      setInterval(updateClocks, 1000);
      renderAll();
    })();
  </script>
</body>
</html>
"""


def build_html_dashboard(
    store: JsonlArchiveStore,
    sector_map: SectorMap | None = None,
    rules_path: Path | None = None,
    max_days: int = 30,
    max_events_per_sector: int = 18,
) -> dict[str, Any]:
    """Generate standalone zero-CDN Dual-Market Investment Cockpit (`docs/index.html` & `docs/dashboard.html`)."""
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
        l1_by_id = {f.event_id: f for f in store.iter_l1(date_from=earliest, date_to=latest)}
        all_pairs = [(ev, l1_by_id.get(ev.event_id)) for ev in l0_all]

    raw_quotes = load_macro_quotes_snapshot(store)
    price_history = load_price_history_snapshot(store)

    # Load all plugin industry chain configs so left/right market sectors auto-attach relevant chains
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

    snapshots_by_date: dict[str, dict[str, Any]] = {}
    dual_market_by_date: dict[str, dict[str, Any]] = {}
    rules_version = str(rules.get("version", "sentiment-v2"))
    latest_rolling_snap = None
    etf_lookup: dict[str, dict[str, Any]] = {}

    # Compute latest rolling snapshot first so impact/ETF lookup is ready for all dual-market rows
    win_cache: dict[tuple[str, str], tuple[Any, Any, list[tuple[L0Event, L1Fact | None]]]] = {}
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
            # Only compute full dual-market payload for recent 7 dates to keep HTML lean & snappy
            if date_idx < 7:
                win_cache[(date_str, win)] = (spec, snap, win_pairs)
        snapshots_by_date[date_str] = win_map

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
            "etf_lookup": etf_lookup,
            "top_shocks": impact_full.get("top_shocks", []),
            "pit_impact_stats": impact_full.get("pit_impact_stats", {}),
        }

    for date_str in all_dates[:7]:
        dm_win_map: dict[str, Any] = {}
        for win in ("rolling", "pre_open", "session_day", "post_close"):
            cached = win_cache.get((date_str, win))
            if cached is None:
                continue
            spec, snap, win_pairs = cached
            dm_win_map[win] = build_dual_market_summary(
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
        dual_market_by_date[date_str] = dm_win_map

    # Ensure empty-archive renders cleanly with live quote tiles and empty gauges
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
        dual_market_by_date[today_str] = {
            "rolling": build_dual_market_summary(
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
        }

    generated_at = now_utc8_iso()
    payload = {
        "generated_at": generated_at,
        "rules_version": rules_version,
        "dates": all_dates,
        "dual_market": dual_market_by_date,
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

    views_index_path = store.data_dir / "views" / "index.html"
    views_html_path = store.data_dir / "views" / "dashboard.html"
    views_meta_path = store.data_dir / "views" / "meta.json"
    views_impact_path = store.data_dir / "views" / "impact.json"
    docs_index_path = store.data_dir / "docs" / "index.html"
    docs_html_path = store.data_dir / "docs" / "dashboard.html"
    docs_meta_path = store.data_dir / "docs" / "meta.json"
    nojekyll_path = store.data_dir / "docs" / ".nojekyll"

    for target in (views_index_path, views_html_path, docs_index_path, docs_html_path):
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

    aligned_cnt = int(impact_full.get("pit_impact_stats", {}).get("aligned_count", 0))
    return {
        "views_index": str(views_index_path),
        "views_html": str(views_html_path),
        "views_dashboard": str(views_html_path),
        "pages_index": str(docs_index_path),
        "pages_html": str(docs_html_path),
        "pages_dashboard": str(docs_html_path),
        "views_meta": str(views_meta_path),
        "pages_meta": str(docs_meta_path),
        "dates_included": len(all_dates),
        "latest_date": all_dates[0] if all_dates else "",
        "rules_version": rules_version,
        "pit_aligned_count": aligned_cnt,
        "impact_aligned_count": aligned_cnt,
        "top_shocks_count": len(impact_full.get("top_shocks", [])),
    }
