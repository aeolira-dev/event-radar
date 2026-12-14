"""Zero-LLM standalone interactive Dual-Market Cockpit with 10-second Plain Briefing & Dual Cloud UI.

Generates the primary homepage (`docs/index.html` & `views/index.html`) plus lightweight ~450-byte
redirect stubs (`docs/dashboard.html` & `views/dashboard.html`) to preserve legacy links while
cutting repository bloat by >95%:

1. Top bar: Unified navigation + Beginner/Pro toggle (`🎓 小白白话` / `🧠 专业投研`) +
   Color convention toggle (`🔴 红涨绿跌` default / `🟢 绿涨红跌`) + Light/Dark theme toggle.
2. Screen 1 Hero: 10-Second Plain-Language Market Briefing (CN/US 5-tier Weather + One-Sentence
   Conclusion — live rule synthesis or today's cached morning/evening LLM-polished brief + 3 Quick
   Takeaway capsules: Hottest Mainline / Top Risk / Biggest News-vs-Price Divergence).
3. Screen 1 Visuals: Dual Interactive Cloud Canvas (zero-CDN pure JS Squarified Treemap Heatmap for
   CN 31 SW sectors & US core sectors + Interactive Topic/Catalyst Word Cloud with click-to-filter).
4. Global Macro Pulse Strip (with beginner plain-Chinese tooltips) + Structured Signals & 7-Day
   Calendar panel (`struct-v1`).
5. Deep Dual-Market Split (CN A-Share vs US/Global), Cross-Market Supply-Chain Shock Radar, and
   Collapsible Zero-LLM PIT Verification Lab.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from event_radar.briefing import (
    PLAIN_GLOSSARY,
    SECTOR_PLAIN_NAMES,
    US_SECTOR_PLAIN_NAMES,
    build_plain_briefing,
    build_sector_cloud_data,
    build_structured_signals_panel,
    build_topic_word_cloud,
    load_cached_daily_brief,
)
from event_radar.config import SectorMap
from event_radar.dual_market import build_dual_market_summary
from event_radar.impact import build_market_impact_report
from event_radar.models import L0Event, L1Fact, now_utc8_iso
from event_radar.quotes import load_macro_quotes_snapshot, load_price_history_snapshot
from event_radar.sentiment import compute_market_sentiment, load_sentiment_rules
from event_radar.sessions import build_session_window_spec, filter_pairs_for_window
from event_radar.storage import JsonlArchiveStore

_REDIRECT_STUB_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta http-equiv="refresh" content="0;url=./index.html" />
  <title>Event Radar · 跳转至首页</title>
  <script>
    (function () {
      var target = "./index.html" + (window.location.search || "") + (window.location.hash || "");
      window.location.replace(target);
    })();
  </script>
</head>
<body>
  <p>正在跳转至 <a href="./index.html">Event Radar 双市场总览首页</a>…</p>
</body>
</html>
"""

_DASHBOARD_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="light" data-color="cn" data-mode="simple">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>Event Radar · 一眼看懂全球市场与双市场（A股 / 美股）投研总览</title>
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
      --warn: #fbbf24;
      --warn-soft: rgba(251, 191, 36, 0.16);
      --shadow-sm: 0 2px 10px rgba(0, 0, 0, 0.28);
      --shadow-md: 0 16px 38px rgba(0, 0, 0, 0.45);
    }

    /* Semantic Up/Down Colors: Default CN (红涨绿跌) vs Toggle Intl (绿涨红跌) */
    :root[data-color="cn"], :root[data-theme="light"][data-color="cn"] {
      --up: #c82d2d;
      --up-soft: rgba(200, 45, 45, 0.11);
      --down: #15803d;
      --down-soft: rgba(21, 128, 61, 0.11);
    }
    :root[data-theme="dark"][data-color="cn"] {
      --up: #f87171;
      --up-soft: rgba(248, 113, 113, 0.17);
      --down: #34d399;
      --down-soft: rgba(52, 211, 153, 0.17);
    }
    :root[data-color="intl"], :root[data-theme="light"][data-color="intl"] {
      --up: #15803d;
      --up-soft: rgba(21, 128, 61, 0.11);
      --down: #c82d2d;
      --down-soft: rgba(200, 45, 45, 0.11);
    }
    :root[data-theme="dark"][data-color="intl"] {
      --up: #34d399;
      --up-soft: rgba(52, 211, 153, 0.17);
      --down: #f87171;
      --down-soft: rgba(248, 113, 113, 0.17);
    }

    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 0 0 60px;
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
    .grp { display: flex; flex-wrap: wrap; align-items: center; gap: 7px; }
    .pos { color: var(--up); }
    .neg { color: var(--down); }

    /* Top Bar */
    .topbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 2px; }
    .brand { display: flex; align-items: center; gap: 9px; font-weight: 800; font-size: 15px; letter-spacing: -0.015em; }
    .brand-mark {
      width: 28px; height: 28px; border-radius: 9px;
      background: var(--card); border: 1px solid var(--border); box-shadow: var(--shadow-sm);
      display: inline-flex; align-items: center; justify-content: center; font-size: 15px;
    }
    .nav-btn {
      display: inline-flex; align-items: center; gap: 5px;
      padding: 6px 12px; border-radius: 999px;
      border: 1px solid var(--border); background: var(--card); color: var(--text-2);
      font-size: 12.5px; font-weight: 600; text-decoration: none; cursor: pointer;
      box-shadow: var(--shadow-sm); transition: all 0.14s ease;
    }
    .nav-btn:hover { border-color: var(--border-strong); color: var(--text); transform: translateY(-1px); }
    .nav-btn.primary { background: var(--text); color: var(--bg); border-color: var(--text); }
    .nav-btn.accent { background: var(--accent-soft); color: var(--accent); border-color: rgba(201, 86, 40, 0.35); }
    .nav-btn.blue { background: var(--blue-soft); color: var(--accent-2); border-color: rgba(29, 91, 150, 0.32); }
    .nav-btn.sm { padding: 4px 10px; font-size: 11.5px; }
    .nav-btn.pill-on { background: var(--accent-soft); color: var(--accent); border-color: rgba(201, 86, 40, 0.38); }

    /* Badges */
    .badge {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 2px 8px; border-radius: 999px; font-size: 11.5px; font-weight: 700;
      background: var(--paper); color: var(--text-2); white-space: nowrap; border: 1px solid transparent;
    }
    .badge.bull { background: var(--up-soft); color: var(--up); }
    .badge.bear { background: var(--down-soft); color: var(--down); }
    .badge.warn { background: var(--warn-soft); color: var(--warn); }
    .badge.info { background: var(--blue-soft); color: var(--accent-2); }
    .badge.warm { background: var(--accent-soft); color: var(--accent); }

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

    /* HERO: 10-Second Plain-Language Market Briefing Card */
    .hero-card {
      background: linear-gradient(135deg, var(--card) 0%, var(--paper) 100%);
      border: 1.5px solid var(--border-strong); border-radius: 20px;
      padding: 16px 20px; box-shadow: var(--shadow-md);
      display: flex; flex-direction: column; gap: 12px;
    }
    .hero-top { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .weather-strip { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    .weather-pill {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 5px 12px; border-radius: 999px; font-size: 12.5px; font-weight: 800;
      background: var(--card); border: 1px solid var(--border-strong); box-shadow: var(--shadow-sm);
    }
    .weather-pill.up { border-color: var(--up); color: var(--up); background: var(--up-soft); }
    .weather-pill.down { border-color: var(--down); color: var(--down); background: var(--down-soft); }
    .weather-pill.warn { border-color: var(--warn); color: var(--warn); background: var(--warn-soft); }

    .hero-conclusion {
      background: var(--card); border: 1px solid var(--border); border-left: 4px solid var(--accent);
      border-radius: 14px; padding: 13px 16px; display: flex; flex-direction: column; gap: 6px;
    }
    .hero-text { font-size: 15.5px; font-weight: 700; line-height: 1.65; color: var(--text); margin: 0; }
    .hero-sub { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; font-size: 11.5px; color: var(--muted); }

    .takeaway-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
    @media (max-width: 880px) { .takeaway-grid { grid-template-columns: 1fr; } }
    .takeaway-pill {
      background: var(--card); border: 1px solid var(--border); border-radius: 13px;
      padding: 10px 13px; display: flex; flex-direction: column; gap: 4px;
      box-shadow: var(--shadow-sm);
    }
    .takeaway-pill.hot { border-top: 3px solid var(--up); }
    .takeaway-pill.risk { border-top: 3px solid var(--down); }
    .takeaway-pill.divergence { border-top: 3px solid var(--warn); }
    .tk-title { font-size: 13px; font-weight: 800; color: var(--text); }
    .tk-sub { font-size: 12px; color: var(--text-2); line-height: 1.45; }

    /* DUAL CLOUD CARD (Treemap Heatmap + Interactive Word Cloud) */
    .cloud-card {
      background: var(--card); border: 1px solid var(--border-strong); border-radius: 20px;
      padding: 16px 18px; box-shadow: var(--shadow-sm);
      display: flex; flex-direction: column; gap: 12px;
    }
    .cloud-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .cloud-legend { display: flex; align-items: center; gap: 8px; font-size: 11.5px; color: var(--muted); }
    .legend-bar {
      width: 92px; height: 9px; border-radius: 999px;
      background: linear-gradient(90deg, var(--down) 0%, #9ca3af 50%, var(--up) 100%);
      border: 1px solid var(--border);
    }

    .treemap-stage {
      position: relative; width: 100%; height: 410px; border-radius: 14px;
      overflow: hidden; background: var(--paper); border: 1px solid var(--border);
    }
    .tm-tile {
      position: absolute; border-radius: 8px; padding: 7px 9px;
      display: flex; flex-direction: column; justify-content: space-between; overflow: hidden;
      cursor: pointer; border: 1.5px solid rgba(255, 255, 255, 0.22);
      transition: transform 0.14s ease, box-shadow 0.14s ease, filter 0.14s ease;
      user-select: none;
    }
    .tm-tile:hover { transform: scale(1.015); z-index: 5; box-shadow: 0 8px 20px rgba(0, 0, 0, 0.18); filter: brightness(1.04); }
    .tm-tile.selected { outline: 2.5px solid var(--text); z-index: 6; }
    .tm-name { font-weight: 800; line-height: 1.2; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .tm-plain { font-size: 10.5px; opacity: 0.88; line-height: 1.25; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .tm-val { font-family: var(--mono); font-weight: 800; line-height: 1.15; }
    .tm-meta { font-size: 10.5px; opacity: 0.86; font-family: var(--mono); }

    /* Mobile fallback grid for Treemap so tiles remain comfortable to tap */
    .tm-mobile-grid {
      display: none; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 7px;
    }
    @media (max-width: 660px) {
      .treemap-stage { display: none; }
      .tm-mobile-grid { display: grid; }
      .tm-m-tile {
        border-radius: 11px; padding: 9px 10px; cursor: pointer;
        display: flex; flex-direction: column; gap: 3px; border: 1px solid rgba(255,255,255,0.2);
      }
      .tm-m-tile.selected { outline: 2.5px solid var(--text); }
    }

    /* Word Cloud Stage */
    .wordcloud-stage {
      min-height: 240px; padding: 18px 14px; border-radius: 14px;
      background: radial-gradient(circle at 50% 45%, var(--card) 0%, var(--paper) 100%);
      border: 1px solid var(--border);
      display: flex; flex-wrap: wrap; align-items: center; justify-content: center;
      align-content: center; gap: 10px 12px;
    }
    .wc-word {
      display: inline-flex; align-items: baseline; gap: 4px;
      padding: 4px 12px; border-radius: 999px; cursor: pointer;
      border: 1px solid var(--border); background: var(--card);
      font-weight: 800; line-height: 1.25; transition: all 0.15s ease;
      box-shadow: var(--shadow-sm);
    }
    .wc-word:hover { transform: translateY(-2px) scale(1.05); box-shadow: var(--shadow-md); }
    .wc-word.selected { outline: 2.5px solid var(--text); transform: scale(1.05); }
    .wc-word.positive { color: var(--up); background: var(--up-soft); border-color: transparent; }
    .wc-word.negative { color: var(--down); background: var(--down-soft); border-color: transparent; }
    .wc-word.mixed { color: var(--warn); background: var(--warn-soft); border-color: transparent; }
    .wc-word.neutral { color: var(--text-2); background: var(--card); }
    .wc-cnt { font-family: var(--mono); font-size: 11px; opacity: 0.72; font-weight: 700; }

    .cloud-inspector {
      border-radius: 14px; background: var(--paper); border: 1px solid var(--border-strong);
      padding: 13px 15px; display: flex; flex-direction: column; gap: 9px;
    }

    /* Plain-Chinese gloss hint visibility */
    .gloss-hint { font-size: 10.5px; color: var(--muted); font-weight: 500; line-height: 1.25; }
    :root[data-mode="pro"] .gloss-only-simple { display: none !important; }

    /* Compact Clock Pill & Mood Bar */
    .clock-pill {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 4px 10px; border-radius: 10px; background: var(--paper); border: 1px solid var(--border);
      font-size: 12px;
    }
    .clock-pill strong { font-family: var(--mono); font-weight: 800; color: var(--text); }
    .sess-tag {
      padding: 1.5px 7px; border-radius: 999px; font-size: 10.5px; font-weight: 700;
      background: var(--card); border: 1px solid var(--border); color: var(--text-2);
    }
    .sess-tag.live { background: var(--up-soft); color: var(--up); }
    .sess-tag.pre { background: var(--warn-soft); color: var(--warn); }

    .mood-bar-wrap { display: flex; align-items: center; gap: 8px; width: 100%; }
    .mood-track {
      flex: 1; height: 11px; border-radius: 999px; background: var(--paper);
      border: 1px solid var(--border-strong); display: flex; position: relative; overflow: visible;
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
    .mood-fill-bear { height: 100%; background: var(--down); border-radius: 999px 0 0 999px; transition: width 0.25s ease; }
    .mood-fill-bull { height: 100%; background: var(--up); border-radius: 0 999px 999px 0; transition: width 0.25s ease; }
    .mood-fill-bear.trailing, .mood-fill-bull.trailing { opacity: 0.45; }
    .mood-idx { font-family: var(--mono); font-size: 12.5px; font-weight: 800; min-width: 46px; text-align: right; }

    /* Global Macro Strip */
    .global-card, .section-card {
      background: var(--card); border: 1px solid var(--border); border-radius: 18px;
      padding: 15px 18px; box-shadow: var(--shadow-sm);
      display: flex; flex-direction: column; gap: 11px;
    }
    .global-top { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .global-title { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 15.5px; font-weight: 800; }
    .quote-tape { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 7px; }
    @media (max-width: 1180px) { .quote-tape { grid-template-columns: repeat(4, minmax(0, 1fr)); } }
    @media (max-width: 640px) { .quote-tape { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .q-tile {
      background: var(--paper); border: 1px solid var(--border); border-radius: 11px;
      padding: 7px 10px; text-decoration: none; color: inherit;
      display: flex; flex-direction: column; gap: 2px; transition: all 0.14s ease;
    }
    .q-tile:hover { border-color: var(--accent); transform: translateY(-1px); background: var(--card); }
    .q-lbl { font-size: 11.5px; color: var(--text-2); font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .q-val-row { display: flex; align-items: baseline; justify-content: space-between; gap: 4px; }
    .q-val { font-family: var(--mono); font-size: 13.5px; font-weight: 800; }
    .q-chg { font-family: var(--mono); font-size: 11px; font-weight: 700; }

    .lead-strip {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;
      padding: 8px 12px; border-radius: 11px; background: var(--paper); border: 1px solid var(--border); font-size: 12.5px;
    }
    .lead-link { color: var(--text); text-decoration: none; font-weight: 600; flex: 1; min-width: 220px; }
    .lead-link:hover { color: var(--accent); text-decoration: underline; }

    /* Deep Research Toggle Banner (for Simple Mode) */
    .deep-toggle-bar {
      display: flex; align-items: center; justify-content: center;
      padding: 11px 16px; border-radius: 14px; border: 1.5px dashed var(--border-strong);
      background: var(--card); color: var(--text-2); font-weight: 700; font-size: 13px;
      cursor: pointer; transition: all 0.14s ease; gap: 8px;
    }
    .deep-toggle-bar:hover { border-color: var(--accent); color: var(--accent); }
    .deep-zone { display: flex; flex-direction: column; gap: 13px; }
    .deep-zone.collapsed { display: none; }

    /* Dual-Market Split */
    .dual-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; align-items: start; }
    @media (max-width: 1040px) { .dual-grid { grid-template-columns: 1fr; } }
    .market-col {
      background: var(--card); border: 1px solid var(--border); border-radius: 18px;
      padding: 16px 18px; box-shadow: var(--shadow-sm);
      display: flex; flex-direction: column; gap: 12px;
    }
    .market-col.cn { border-top: 3.5px solid var(--accent); }
    .market-col.us { border-top: 3.5px solid var(--accent-2); }
    .col-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
    .col-title { margin: 0; font-size: 16.5px; font-weight: 800; display: flex; align-items: center; gap: 7px; }

    .sub-macro-box {
      background: var(--paper); border: 1px solid var(--border); border-radius: 14px;
      padding: 11px 13px; display: flex; flex-direction: column; gap: 8px;
    }
    .sub-macro-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px; }
    .sub-macro-title { font-size: 13px; font-weight: 800; display: flex; align-items: center; gap: 6px; }
    .bench-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px; }
    @media (max-width: 520px) { .bench-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }

    .pill-row { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }
    .pill-btn {
      border: 1px solid var(--border); background: var(--paper); color: var(--text-2);
      padding: 4px 10px; border-radius: 999px; font-size: 11.5px; font-weight: 600; cursor: pointer;
    }
    .pill-btn.active { background: var(--text); color: var(--bg); border-color: var(--text); }

    .sec-list { display: flex; flex-direction: column; gap: 7px; }
    .sec-card { border: 1px solid var(--border); border-radius: 13px; background: var(--paper); overflow: hidden; }
    .sec-card.open { border-color: var(--accent); background: var(--card); box-shadow: var(--shadow-sm); }
    .market-col.us .sec-card.open { border-color: var(--accent-2); }
    .sec-head { padding: 10px 12px; cursor: pointer; display: flex; flex-direction: column; gap: 6px; user-select: none; }
    .sec-top { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px; }
    .sec-name { font-size: 13.5px; font-weight: 800; display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
    .sec-sub { font-size: 11.5px; color: var(--muted); }
    .sec-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 11.5px; }

    .chip-row { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; margin-top: 2px; }
    .ticker-chip {
      display: inline-flex; align-items: center; gap: 4px; padding: 2px 7px; border-radius: 7px;
      background: var(--card); border: 1px solid var(--border);
      font-family: var(--mono); font-size: 11px; font-weight: 700; color: var(--text-2);
    }
    .chain-chip {
      display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border-radius: 999px;
      background: var(--accent-soft); color: var(--accent); border: 1px solid rgba(201, 86, 40, 0.25);
      font-size: 11px; font-weight: 700; text-decoration: none;
    }
    .chain-chip:hover { background: var(--accent); color: #fff; }
    .market-col.us .chain-chip { background: var(--blue-soft); color: var(--accent-2); border-color: rgba(29, 91, 150, 0.28); }
    .market-col.us .chain-chip:hover { background: var(--accent-2); color: #fff; }

    .ev-drawer { border-top: 1px solid var(--border); padding: 10px 12px 12px; background: var(--card); display: flex; flex-direction: column; gap: 7px; }
    .ev-item {
      display: flex; flex-direction: column; gap: 3px; padding: 7px 10px; border-radius: 10px;
      background: var(--paper); border: 1px solid var(--border); border-left: 3px solid var(--muted);
    }
    .ev-item.positive { border-left-color: var(--up); }
    .ev-item.negative { border-left-color: var(--down); }
    .ev-item.mixed { border-left-color: var(--warn); }
    .ev-item a { color: var(--text); text-decoration: none; font-weight: 600; font-size: 12.5px; line-height: 1.45; }
    .ev-item a:hover { color: var(--accent); text-decoration: underline; }
    .ev-foot { display: flex; flex-wrap: wrap; align-items: center; gap: 7px; font-size: 11px; color: var(--muted); }

    .struct-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
    @media (max-width: 820px) { .struct-grid { grid-template-columns: 1fr; } }

    .shock-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
    @media (max-width: 860px) { .shock-grid { grid-template-columns: 1fr; } }
    .shock-card {
      background: var(--paper); border: 1px solid var(--border); border-radius: 13px;
      padding: 11px 13px; display: flex; flex-direction: column; gap: 6px; border-left: 3.5px solid var(--accent);
    }
    .shock-card.neg { border-left-color: var(--down); }
    .shock-card.pos { border-left-color: var(--up); }

    details.pit-box summary {
      cursor: pointer; list-style: none; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;
      font-weight: 800; font-size: 14.5px;
    }
    details.pit-box summary::-webkit-details-marker { display: none; }
    .pit-kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; margin-top: 12px; }
    @media (max-width: 720px) { .pit-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .kpi { background: var(--paper); border: 1px solid var(--border); border-radius: 12px; padding: 9px 12px; }
    .kpi-lbl { font-size: 11.5px; color: var(--muted); font-weight: 600; }
    .kpi-val { font-family: var(--mono); font-size: 18px; font-weight: 800; margin-top: 2px; }

    .empty { padding: 14px; text-align: center; color: var(--muted); font-size: 12.5px; background: var(--paper); border-radius: 12px; }
    footer { text-align: center; font-size: 11.5px; color: var(--muted); padding-top: 8px; }
  </style>
</head>
<body>
  <div class="page">
    <!-- Top Navigation & Preference Controls -->
    <div class="topbar">
      <div class="brand">
        <span class="brand-mark">🧭</span>
        <span>Event Radar · 一眼看懂全球市场</span>
      </div>
      <div class="grp">
        <a class="nav-btn primary" href="./index.html" title="首页：10秒人话总览 + 双云图 + A股/美股">🧭 首页总览</a>
        <a class="nav-btn" href="./tracker.html" title="世界宏观全景星图 & 可扩展专题子图">🌍 世界宏观星图</a>
        <a class="nav-btn" href="./tracker.html?view=sw_industries" title="全行业景气与关联星图">🏭 行业星图</a>
        <a class="nav-btn" href="./chains.html" title="跨市场深度产业链图谱与百科手册">🧬 产业链专题</a>
        <button id="mode-toggle" class="nav-btn pill-on" type="button" onclick="toggleMode()" title="切换小白白话模式与完整专业投研模式">🎓 小白白话</button>
        <button id="color-toggle" class="nav-btn" type="button" onclick="toggleColor()" title="切换中国红涨绿跌与国际绿涨红跌">🔴 红涨绿跌</button>
        <button id="theme-toggle" class="nav-btn" type="button" onclick="toggleTheme()" title="切换浅色/深色主题">🌙</button>
      </div>
    </div>

    <!-- SCREEN 1 HERO: 10-Second Plain-Language Market Briefing -->
    <section class="hero-card" id="hero-briefing">
      <div class="hero-top">
        <div class="weather-strip" id="hero-weather"></div>
        <div class="grp">
          <div class="clock-pill">
            <span class="muted">📡 更新</span>
            <strong id="snap-ts">--</strong>
          </div>
          <select id="date-select" class="ctrl-select" onchange="onDateChange(this.value)" title="切换归档日期"></select>
          <div id="win-seg" class="seg" role="tablist" aria-label="交易时段窗口">
            <button type="button" data-win="rolling" class="active" onclick="onWinChange('rolling')">实时</button>
            <button type="button" data-win="pre_open" onclick="onWinChange('pre_open')">盘前</button>
            <button type="button" data-win="session_day" onclick="onWinChange('session_day')">盘中</button>
            <button type="button" data-win="post_close" onclick="onWinChange('post_close')">盘后</button>
          </div>
        </div>
      </div>

      <div class="hero-conclusion">
        <div class="row" style="gap:6px;">
          <span id="hero-source-badge" class="badge warm">💬 一句话看懂今天</span>
          <button id="hero-brief-switch" type="button" class="nav-btn sm" style="display:none;" onclick="toggleBriefVariant()">切换实时规则版</button>
        </div>
        <p id="hero-one-liner" class="hero-text">正在加载今日市场总览…</p>
        <div class="hero-sub">
          <span id="hero-weather-hint">--</span>
          <span>纯客观行情与公开新闻摘要，不构成任何买卖建议</span>
        </div>
      </div>

      <div id="hero-takeaways" class="takeaway-grid"></div>
    </section>

    <!-- SCREEN 1 VISUALS: Dual Interactive Cloud (Sector Heatmap Treemap + Topic Word Cloud) -->
    <section class="cloud-card" id="cloud-section">
      <div class="cloud-head">
        <div class="grp">
          <div id="cloud-tab-seg" class="seg" role="tablist">
            <button type="button" data-tab="heatmap" class="active" onclick="onCloudTab('heatmap')">🧱 行业冷暖热力云图</button>
            <button type="button" data-tab="wordcloud" onclick="onCloudTab('wordcloud')">☁️ 今日热点词云</button>
          </div>
          <div id="hm-market-seg" class="seg">
            <button type="button" data-mkt="cn" class="active" onclick="onHmMarket('cn')">🇨🇳 A股31行业</button>
            <button type="button" data-mkt="us" onclick="onHmMarket('us')">🇺🇸 美股核心板块</button>
          </div>
          <div id="hm-metric-seg" class="seg">
            <button type="button" data-met="price" class="active" onclick="onHmMetric('price')">📈 按今日涨跌</button>
            <button type="button" data-met="mood" onclick="onHmMetric('mood')">🌡️ 按消息冷暖</button>
          </div>
        </div>
        <div class="cloud-legend" id="cloud-legend">
          <span id="lg-left">跌</span>
          <span class="legend-bar"></span>
          <span id="lg-right">涨</span>
          <span>· 方块面积 = 今日关注热度（点击查看详情）</span>
        </div>
      </div>

      <div id="heatmap-wrap">
        <div id="treemap-stage" class="treemap-stage"></div>
        <div id="tm-mobile-grid" class="tm-mobile-grid"></div>
      </div>
      <div id="wordcloud-stage" class="wordcloud-stage" style="display:none;"></div>
      <div id="cloud-inspector" class="cloud-inspector" style="display:none;"></div>
    </section>

    <!-- Global Macro Pulse Strip (with Plain-Chinese glosses in Simple Mode) -->
    <section class="global-card" id="global-macro-section">
      <div class="global-top">
        <div class="global-title">
          <span>🌍 全球大环境风向</span>
          <span id="gm-regime" class="badge">--</span>
          <span id="gm-counts" class="muted" style="font-size:12px;font-weight:600;">--</span>
        </div>
        <div class="grp">
          <button id="gm-toggle-btn" type="button" class="nav-btn sm" onclick="toggleDrawer('global_macro')">展开全球快讯 ▾</button>
          <a class="nav-btn sm accent" href="./tracker.html?view=macro_global">🌍 世界宏观星图 ↗</a>
          <a class="nav-btn sm blue" href="./tracker.html?view=macro_topic_geopolitics">🌐 地缘与大宗 ↗</a>
        </div>
      </div>
      <div id="gm-gauge"></div>
      <div id="gm-quotes" class="quote-tape"></div>
      <div id="gm-lead" class="lead-strip"></div>
      <div id="gm-drawer" class="ev-drawer" style="display:none;border-radius:12px;border:1px solid var(--border);"></div>
    </section>

    <!-- Structured Signals & Upcoming 7-Day Calendar -->
    <section class="section-card" id="struct-section" style="display:none;">
      <div class="row">
        <div>
          <div style="font-size:15px;font-weight:800;">📊 硬核数据信号 &amp; 未来 7 日大事日历</div>
          <div class="muted" style="font-size:12px;">交易所/统计局/监管一手结构化数据（零大模型，直看资金流、期货异动、财报与宏观日程）</div>
        </div>
        <div id="struct-tabs" class="seg"></div>
      </div>
      <div id="struct-body" class="struct-grid"></div>
    </section>

    <!-- Simple-Mode Gate for Deep Dual-Market Research Zone -->
    <button id="deep-toggle-bar" type="button" class="deep-toggle-bar" onclick="toggleDeepZone()">
      <span>🧠 想继续深挖？点击展开完整「A股 / 美股双栏拆解 · 突发冲击 · PIT 实证台」 ▾</span>
    </button>

    <div id="deep-zone" class="deep-zone">
      <!-- Symmetrical Dual-Market Split (Left: CN A-Share | Right: US/Global) -->
      <div class="dual-grid">
        <!-- LEFT COLUMN: CN A-SHARE -->
        <section class="market-col cn">
          <div class="col-head">
            <h2 class="col-title">🇨🇳 A 股 &amp; 中资市场</h2>
            <div class="clock-pill">
              <span>🇨🇳 北京</span>
              <strong id="clock-cn">--:--:--</strong>
              <span id="sess-cn" class="sess-tag">--</span>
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
            <div class="clock-pill">
              <span>🇺🇸 美东</span>
              <strong id="clock-us">--:--:--</strong>
              <span id="sess-us" class="sess-tag">--</span>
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

      <!-- Cross-Market Shock Radar -->
      <section class="section-card" id="shock-section">
        <div class="row">
          <div>
            <div style="font-size:15px;font-weight:800;">⚡ 跨市场突发冲击 &amp; 产业链角色穿透</div>
            <div class="muted" style="font-size:12px;">海外龙头、核心供应链或宏观政策突发异动时，自动穿透传导角色与关联板块</div>
          </div>
          <a class="nav-btn sm" href="./chains.html">查看全部产业链图谱 ↗</a>
        </div>
        <div id="shock-grid" class="shock-grid"></div>
      </section>

      <!-- Collapsible Zero-LLM PIT Verification Lab -->
      <section class="section-card">
        <details class="pit-box" id="pit-details">
          <summary>
            <span>🧪 零大模型 PIT 资讯冲击实证验证台（点击展开统计）</span>
            <span id="pit-summary-badge" class="badge info">严格以 captured_at 对齐</span>
          </summary>
          <div id="pit-body"></div>
        </details>
      </section>
    </div>

    <footer>
      Event Radar · 客观事实归档与确定性规则可视化（严格 PIT 双时间戳 · 零 L1 主观买卖打分 · 仅作投研参考，不构成投资建议）
    </footer>
  </div>

  <script>
    const DATA = __EVENT_RADAR_DATA__;
    const POOL = DATA.pool || {};
    const GLOSS = DATA.glossary || {};
    const SEC_PLAIN = DATA.sector_plain || {};
    const US_PLAIN = DATA.us_plain || {};

    const STATE = {
      date: (DATA.dates && DATA.dates[0]) || "",
      win: "rolling",
      mode: "simple",
      color: "cn",
      deepOpen: false,
      showRuleBrief: false,
      cloudTab: "heatmap",
      hmMarket: "cn",
      hmMetric: "price",
      selectedCloudId: null,
      selectedWord: null,
      structTab: "calendar",
      cnGroup: "all",
      cnExpanded: false,
      openDrawers: new Set(),
    };

    function esc(s) {
      return String(s == null ? "" : s)
        .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
    }

    function resolveEvent(item) {
      if (!item) return null;
      if (typeof item === "string") {
        const p = POOL[item];
        if (!p) return null;
        const polMap = { p: "positive", n: "negative", m: "mixed", u: "neutral" };
        return {
          event_id: item,
          summary: p.s || "",
          title: p.s || "",
          url: p.u || "#",
          fact_polarity: polMap[p.p] || "neutral",
          is_unexpected: !!p.x,
          captured_at: p.t || "",
          key_numbers: p.k || [],
          source_tier_label: p.r || "",
          origin_publisher: p.o || "",
          source_count: p.c || 1,
        };
      }
      return item;
    }

    function applyTheme(t) {
      document.documentElement.setAttribute("data-theme", t);
      const btn = document.getElementById("theme-toggle");
      if (btn) btn.textContent = t === "dark" ? "☀️" : "🌙";
      try { localStorage.setItem("event_radar_theme", t); } catch (e) {}
    }
    function toggleTheme() {
      applyTheme((document.documentElement.getAttribute("data-theme") || "light") === "dark" ? "light" : "dark");
      renderCloudSection();
    }

    function applyColor(c) {
      STATE.color = c === "intl" ? "intl" : "cn";
      document.documentElement.setAttribute("data-color", STATE.color);
      const btn = document.getElementById("color-toggle");
      if (btn) btn.textContent = STATE.color === "cn" ? "🔴 红涨绿跌" : "🟢 绿涨红跌";
      try { localStorage.setItem("event_radar_color", STATE.color); } catch (e) {}
    }
    function toggleColor() {
      applyColor(STATE.color === "cn" ? "intl" : "cn");
      renderAll();
    }

    function applyMode(m) {
      STATE.mode = m === "pro" ? "pro" : "simple";
      document.documentElement.setAttribute("data-mode", STATE.mode);
      const btn = document.getElementById("mode-toggle");
      if (btn) {
        btn.textContent = STATE.mode === "simple" ? "🎓 小白白话" : "🧠 专业投研";
        btn.classList.toggle("pill-on", STATE.mode === "simple");
      }
      if (STATE.mode === "pro") STATE.deepOpen = true;
      else STATE.deepOpen = false;
      syncDeepZone();
      try { localStorage.setItem("event_radar_mode", STATE.mode); } catch (e) {}
    }
    function toggleMode() {
      applyMode(STATE.mode === "simple" ? "pro" : "simple");
      renderAll();
    }

    function syncDeepZone() {
      const dz = document.getElementById("deep-zone");
      const bar = document.getElementById("deep-toggle-bar");
      if (!dz || !bar) return;
      if (STATE.mode === "pro") {
        dz.classList.remove("collapsed");
        bar.style.display = "none";
      } else {
        dz.classList.toggle("collapsed", !STATE.deepOpen);
        bar.style.display = "flex";
        bar.innerHTML = STATE.deepOpen
          ? "<span>收起下方 A股 / 美股完整专业双栏与 PIT 实证台 ▴</span>"
          : "<span>🧠 想继续深挖？点击展开完整「A股 / 美股双栏拆解 · 突发冲击 · PIT 实证台」 ▾</span>";
      }
    }
    function toggleDeepZone() {
      STATE.deepOpen = !STATE.deepOpen;
      syncDeepZone();
    }

    (function initPrefs() {
      try {
        const t = localStorage.getItem("event_radar_theme");
        if (t === "dark" || t === "light") applyTheme(t);
        const c = localStorage.getItem("event_radar_color");
        if (c === "cn" || c === "intl") applyColor(c); else applyColor("cn");
        const m = localStorage.getItem("event_radar_mode");
        if (m === "simple" || m === "pro") applyMode(m); else applyMode("simple");
      } catch (e) { applyColor("cn"); applyMode("simple"); }
      try {
        const sp = new URLSearchParams(window.location.search);
        if (sp.get("date") && (DATA.dates || []).includes(sp.get("date"))) STATE.date = sp.get("date");
        if (sp.get("win") && ["rolling", "pre_open", "session_day", "post_close"].includes(sp.get("win"))) STATE.win = sp.get("win");
      } catch (e) {}
    })();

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
        const cnEl = document.getElementById("clock-cn");
        if (cnEl) cnEl.textContent = cnFmt.format(now);
        const cnSessEl = document.getElementById("sess-cn");
        if (cnSessEl) {
          if (cnWk === "Sat" || cnWk === "Sun") { cnSessEl.textContent = "周末休市"; cnSessEl.className = "sess-tag"; }
          else if (cnMin >= 555 && cnMin < 570) { cnSessEl.textContent = "集合竞价"; cnSessEl.className = "sess-tag pre"; }
          else if ((cnMin >= 570 && cnMin <= 690) || (cnMin >= 780 && cnMin <= 900)) { cnSessEl.textContent = "A股交易中"; cnSessEl.className = "sess-tag live"; }
          else if (cnMin > 690 && cnMin < 780) { cnSessEl.textContent = "午间休市"; cnSessEl.className = "sess-tag pre"; }
          else if (cnMin < 555) { cnSessEl.textContent = "盘前准备"; cnSessEl.className = "sess-tag pre"; }
          else { cnSessEl.textContent = "A股已收盘"; cnSessEl.className = "sess-tag"; }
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
        const usEl = document.getElementById("clock-us");
        if (usEl) usEl.textContent = usFmt.format(now);
        const usSessEl = document.getElementById("sess-us");
        if (usSessEl) {
          if (usWk === "Sat" || usWk === "Sun") { usSessEl.textContent = "周末休市"; usSessEl.className = "sess-tag"; }
          else if (usMin >= 240 && usMin < 570) { usSessEl.textContent = "美股盘前"; usSessEl.className = "sess-tag pre"; }
          else if (usMin >= 570 && usMin <= 960) { usSessEl.textContent = "美股交易中"; usSessEl.className = "sess-tag live"; }
          else if (usMin > 960 && usMin <= 1200) { usSessEl.textContent = "美股盘后"; usSessEl.className = "sess-tag pre"; }
          else { usSessEl.textContent = "休市·昨夜已收"; usSessEl.className = "sess-tag"; }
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

    function currentDual() {
      const dmByDate = DATA.dual_market || {};
      const dateEntry = dmByDate[STATE.date] || Object.values(dmByDate)[0] || {};
      return dateEntry[STATE.win] || dateEntry.rolling || null;
    }
    function currentBriefing() {
      const bByDate = DATA.briefing || {};
      const dateEntry = bByDate[STATE.date] || Object.values(bByDate)[0] || {};
      return dateEntry[STATE.win] || dateEntry.rolling || null;
    }
    function currentCloud() {
      const cByDate = DATA.clouds || {};
      const dateEntry = cByDate[STATE.date] || Object.values(cByDate)[0] || {};
      return dateEntry[STATE.win] || dateEntry.rolling || { cn: [], us: [], words: [] };
    }

    function renderMoodBar(gauge) {
      const bull = Number(gauge.bull_score || 0);
      const bear = Number(gauge.bear_score || 0);
      const idx = Number(gauge.sentiment_index || 0);
      const denom = Math.max(120, bull + bear);
      const bullPct = Math.min(98, Math.round((bull / denom) * 100));
      const bearPct = Math.min(98, Math.round((bear / denom) * 100));
      const diff = bull - bear;
      const bearTrail = diff >= 12 ? " trailing" : "";
      const bullTrail = diff <= -12 ? " trailing" : "";
      const idxTxt = (idx > 0 ? "+" : "") + idx.toFixed(0);
      const idxCls = idx > 8 ? "pos" : (idx < -8 ? "neg" : "muted");
      return `
        <div class="mood-bar-wrap" title="偏空权重 ${bear.toFixed(1)} vs 偏多权重 ${bull.toFixed(1)}（中轴为平衡点）">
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
      const g = GLOSS[q.key] || null;
      const tip = g ? `${q.label}：${g.tip}（点击在宏观星图查看传导）` : `${q.label} · 点击查看宏观星图`;
      const glossLine = g ? `<span class="gloss-hint gloss-only-simple">${esc(g.plain)}</span>` : "";
      return `
        <a class="q-tile" href="${href}" title="${esc(tip)}">
          <span class="q-lbl">${esc(q.short_label || q.key)}</span>
          ${glossLine}
          <div class="q-val-row">
            <span class="q-val">${esc(fmtPrice(q.price, q.unit))}</span>
            <span class="q-chg ${pctCls(q.change_pct)}">${esc(fmtPct(q.change_pct))}</span>
          </div>
        </a>`;
    }

    function renderEventList(rawItems, emptyText) {
      const events = (rawItems || []).map(resolveEvent).filter(Boolean);
      if (!events.length) {
        return `<div class="empty">${esc(emptyText || "当前窗口暂无新增重要事件")}</div>`;
      }
      return events.slice(0, 8).map(ev => {
        const pol = ev.fact_polarity || "neutral";
        const polIcon = pol === "positive" ? (STATE.color === "cn" ? "🔺" : "🟢")
          : (pol === "negative" ? (STATE.color === "cn" ? "🔻" : "🔴")
          : (pol === "mixed" ? "🟡" : "⚪"));
        const unexp = ev.is_unexpected ? `<span class="badge warm" style="padding:1px 6px;font-size:10.5px;">⚡突发</span>` : "";
        const corrob = (ev.source_count && ev.source_count > 1)
          ? `<span class="badge info" style="padding:1px 6px;font-size:10.5px;">🔥 ${ev.source_count}家报道</span>` : "";
        const ts = String(ev.captured_at || "").length > 11 ? String(ev.captured_at).slice(5, 16).replace("T", " ") : String(ev.captured_at || "");
        const nums = (ev.key_numbers && ev.key_numbers.length)
          ? `<span class="mono" style="color:var(--accent-2);">${esc(ev.key_numbers.slice(0, 2).join(" · "))}</span>` : "";
        return `
          <div class="ev-item ${esc(pol)}">
            <a href="${esc(ev.url || "#")}" target="_blank" rel="noopener noreferrer">${polIcon} ${esc(ev.summary || ev.title)}</a>
            <div class="ev-foot">
              ${unexp}${corrob}
              <span>${esc(ev.source_tier_label || "")}</span>
              ${ev.origin_publisher ? `<span>· ${esc(ev.origin_publisher)}</span>` : ""}
              <span class="mono">· ${esc(ts)}</span>
              ${nums}
            </div>
          </div>`;
      }).join("");
    }

    /* ---------------- HERO BRIEFING ---------------- */
    function toggleBriefVariant() {
      STATE.showRuleBrief = !STATE.showRuleBrief;
      renderHero();
    }

    function renderHero() {
      const b = currentBriefing();
      if (!b) return;
      const cnW = b.cn_weather || { icon: "☁️", label: "震荡观望", tone: "neutral", hint: "" };
      const usW = b.us_weather || { icon: "☁️", label: "震荡观望", tone: "neutral", hint: "" };
      document.getElementById("hero-weather").innerHTML = `
        <span class="weather-pill ${esc(cnW.tone || "")}" title="${esc(cnW.hint || "")}">🇨🇳 A股天气：${esc(cnW.icon)} ${esc(cnW.label)}</span>
        <span class="weather-pill ${esc(usW.tone || "")}" title="${esc(usW.hint || "")}">🇺🇸 美股/全球：${esc(usW.icon)} ${esc(usW.label)}</span>`;

      const hasPolished = Boolean(b.polished_text);
      const usePolished = hasPolished && !STATE.showRuleBrief;
      const badgeEl = document.getElementById("hero-source-badge");
      const swBtn = document.getElementById("hero-brief-switch");
      if (usePolished) {
        badgeEl.textContent = `✨ 早晚白话总评${b.polished_meta ? " · " + b.polished_meta : ""}`;
        swBtn.style.display = "inline-flex";
        swBtn.textContent = "切看实时规则版";
      } else {
        badgeEl.textContent = "💬 一句话看懂今天（每15分钟实时合成）";
        swBtn.style.display = hasPolished ? "inline-flex" : "none";
        swBtn.textContent = "切回早晚润色版";
      }
      document.getElementById("hero-one-liner").textContent = usePolished ? b.polished_text : (b.rule_one_liner || "暂无当日数据");
      document.getElementById("hero-weather-hint").textContent = `🌤️ ${cnW.hint || ""}`;

      const tks = b.takeaways || [];
      document.getElementById("hero-takeaways").innerHTML = tks.map(tk => `
        <div class="takeaway-pill ${esc(tk.kind || "")}">
          <div class="tk-title">${esc(tk.icon || "")} ${esc(tk.title || "")}</div>
          <div class="tk-sub">${esc(tk.sub || "")}</div>
        </div>`).join("");
    }

    /* ---------------- DUAL CLOUD (SQUARIFIED TREEMAP + WORD CLOUD) ---------------- */
    function heatColors(val, isPrice) {
      const dark = document.documentElement.getAttribute("data-theme") === "dark";
      const cn = STATE.color === "cn"; // true = red up / green down
      if (val == null || isNaN(Number(val))) {
        return { bg: dark ? "#2a303a" : "#e5e0d6", fg: dark ? "#d8d3c9" : "#3a362e" };
      }
      const n = Number(val);
      const norm = isPrice ? Math.max(-1, Math.min(1, n / 3.2)) : Math.max(-1, Math.min(1, n / 70.0));
      if (Math.abs(norm) < 0.08) {
        return { bg: dark ? "#2f3540" : "#e8e3da", fg: dark ? "#ece8e0" : "#2d2a24" };
      }
      const isUp = norm > 0;
      const useRed = cn ? isUp : !isUp;
      const t = Math.min(1, Math.abs(norm));
      if (useRed) {
        const l = dark ? Math.round(28 + (1 - t) * 10) : Math.round(92 - t * 44);
        const s = dark ? Math.round(45 + t * 35) : Math.round(62 + t * 20);
        return { bg: `hsl(4, ${s}%, ${l}%)`, fg: (dark || l < 64) ? "#ffffff" : "#4a1212" };
      } else {
        const l = dark ? Math.round(24 + (1 - t) * 10) : Math.round(92 - t * 48);
        const s = dark ? Math.round(42 + t * 32) : Math.round(52 + t * 22);
        return { bg: `hsl(145, ${s}%, ${l}%)`, fg: (dark || l < 60) ? "#ffffff" : "#0e3b20" };
      }
    }

    // Pure vanilla JS Squarified Treemap layout (returns [{...item, x, y, w, h}])
    function computeTreemap(items, x, y, w, h) {
      if (!items.length || w <= 0 || h <= 0) return [];
      const total = items.reduce((acc, it) => acc + Math.max(0.5, Number(it.weight || 1)), 0);
      const scaled = items.map(it => ({ ...it, area: (Math.max(0.5, Number(it.weight || 1)) / total) * w * h }));
      const out = [];

      function worstAspect(row, side) {
        if (!row.length || side <= 0) return Infinity;
        const sum = row.reduce((a, b) => a + b.area, 0);
        let mn = Infinity, mx = 0;
        for (const r of row) { if (r.area < mn) mn = r.area; if (r.area > mx) mx = r.area; }
        const s2 = side * side;
        return Math.max((s2 * mx) / (sum * sum), (sum * sum) / (s2 * mn));
      }

      let rx = x, ry = y, rw = w, rh = h;
      let idx = 0;
      while (idx < scaled.length) {
        const shortSide = Math.min(rw, rh);
        const row = [scaled[idx++]];
        while (idx < scaled.length) {
          const next = scaled[idx];
          if (worstAspect(row.concat([next]), shortSide) <= worstAspect(row, shortSide)) {
            row.push(next);
            idx++;
          } else {
            break;
          }
        }
        const rowArea = row.reduce((a, b) => a + b.area, 0);
        if (rw >= rh) {
          const colW = rowArea / Math.max(1, rh);
          let cy = ry;
          for (const it of row) {
            const ch = it.area / Math.max(1, colW);
            out.push({ ...it, x: rx, y: cy, w: colW, h: ch });
            cy += ch;
          }
          rx += colW;
          rw = Math.max(0, rw - colW);
        } else {
          const rowH = rowArea / Math.max(1, rw);
          let cx = rx;
          for (const it of row) {
            const cw = it.area / Math.max(1, rowH);
            out.push({ ...it, x: cx, y: ry, w: cw, h: rowH });
            cx += cw;
          }
          ry += rowH;
          rh = Math.max(0, rh - rowH);
        }
      }
      return out;
    }

    function onCloudTab(tab) {
      STATE.cloudTab = tab;
      document.querySelectorAll("#cloud-tab-seg button").forEach(b => b.classList.toggle("active", b.getAttribute("data-tab") === tab));
      renderCloudSection();
    }
    function onHmMarket(mkt) {
      STATE.hmMarket = mkt;
      STATE.selectedCloudId = null;
      document.querySelectorAll("#hm-market-seg button").forEach(b => b.classList.toggle("active", b.getAttribute("data-mkt") === mkt));
      renderCloudSection();
    }
    function onHmMetric(met) {
      STATE.hmMetric = met;
      document.querySelectorAll("#hm-metric-seg button").forEach(b => b.classList.toggle("active", b.getAttribute("data-met") === met));
      renderCloudSection();
    }
    function selectCloudTile(id) {
      STATE.selectedCloudId = (STATE.selectedCloudId === id) ? null : id;
      renderCloudSection();
    }
    function selectWord(word) {
      STATE.selectedWord = (STATE.selectedWord === word) ? null : word;
      renderCloudSection();
    }

    function renderCloudSection() {
      const cloud = currentCloud();
      const isHm = STATE.cloudTab === "heatmap";
      document.getElementById("heatmap-wrap").style.display = isHm ? "block" : "none";
      document.getElementById("wordcloud-stage").style.display = isHm ? "none" : "flex";
      document.getElementById("hm-market-seg").style.display = isHm ? "inline-flex" : "none";
      document.getElementById("hm-metric-seg").style.display = isHm ? "inline-flex" : "none";

      document.getElementById("lg-left").textContent = STATE.hmMetric === "price" ? "跌" : "偏冷";
      document.getElementById("lg-right").textContent = STATE.hmMetric === "price" ? "涨" : "偏暖";

      const insp = document.getElementById("cloud-inspector");

      if (isHm) {
        const items = STATE.hmMarket === "us" ? (cloud.us || []) : (cloud.cn || []);
        const stage = document.getElementById("treemap-stage");
        const mGrid = document.getElementById("tm-mobile-grid");
        if (!items.length) {
          stage.innerHTML = `<div class="empty" style="margin:24px;">当前窗口暂无活跃行业云图数据</div>`;
          mGrid.innerHTML = `<div class="empty">暂无数据</div>`;
          insp.style.display = "none";
          return;
        }
        const W = Math.max(640, stage.clientWidth || 1080);
        const H = stage.clientHeight || 410;
        const rects = computeTreemap(items, 3, 3, W - 6, H - 6);
        const isPrice = STATE.hmMetric === "price";

        stage.innerHTML = rects.map(r => {
          const val = isPrice ? r.chg_1d : r.idx;
          const col = heatColors(val, isPrice);
          const valStr = isPrice ? fmtPct(r.chg_1d) : ((r.idx > 0 ? "+" : "") + Number(r.idx || 0).toFixed(0));
          const subVal = isPrice ? `消息 ${(r.idx > 0 ? "+" : "") + Number(r.idx || 0).toFixed(0)}` : `实盘 ${fmtPct(r.chg_1d)}`;
          const tiny = r.h < 50;
          const showPlain = !tiny && STATE.mode === "simple" && r.plain && r.w >= 115 && r.h >= 76;
          const showSub = !tiny && r.w >= 84 && r.h >= 56;
          const subTxt = r.w >= 112 ? `${subVal} · ${r.total}条` : subVal;
          const nameSz = r.w >= 150 && r.h >= 90 ? 15 : (r.w >= 95 && r.h >= 56 ? 13 : 11);
          const valSz = r.w >= 140 && r.h >= 82 ? 15 : (tiny ? 11 : 12);
          const sel = STATE.selectedCloudId === r.id ? " selected" : "";
          const tip = `${r.name}${r.plain ? "（" + r.plain + "）" : ""} | 实盘 ${fmtPct(r.chg_1d)} | 消息温度 ${r.idx} | ${r.total}条`;
          if (tiny) {
            return `
              <div class="tm-tile${sel}" onclick="selectCloudTile('${esc(r.id)}')" title="${esc(tip)}"
                   style="left:${r.x.toFixed(1)}px;top:${r.y.toFixed(1)}px;width:${Math.max(0, r.w - 3).toFixed(1)}px;height:${Math.max(0, r.h - 3).toFixed(1)}px;background:${col.bg};color:${col.fg};flex-direction:row;align-items:center;padding:2px 6px;gap:4px;">
                <span class="tm-name" style="font-size:${nameSz}px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${esc(r.name)}</span>
                <span class="tm-val" style="font-size:${valSz}px;white-space:nowrap;">${esc(valStr)}</span>
              </div>`;
          }
          return `
            <div class="tm-tile${sel}" onclick="selectCloudTile('${esc(r.id)}')" title="${esc(tip)}"
                 style="left:${r.x.toFixed(1)}px;top:${r.y.toFixed(1)}px;width:${Math.max(0, r.w - 3).toFixed(1)}px;height:${Math.max(0, r.h - 3).toFixed(1)}px;background:${col.bg};color:${col.fg};">
              <div style="min-width:0;">
                <div class="tm-name" style="font-size:${nameSz}px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${esc(r.icon ? r.icon + " " : "")}${esc(r.name)}</div>
                ${showPlain ? `<div class="tm-plain">${esc(r.plain)}</div>` : ""}
              </div>
              <div style="min-width:0;">
                <div class="tm-val" style="font-size:${valSz}px;">${esc(valStr)}</div>
                ${showSub ? `<div class="tm-meta" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${esc(subTxt)}</div>` : ""}
              </div>
            </div>`;
        }).join("");

        mGrid.innerHTML = items.slice(0, 18).map(r => {
          const val = isPrice ? r.chg_1d : r.idx;
          const col = heatColors(val, isPrice);
          const valStr = isPrice ? fmtPct(r.chg_1d) : ((r.idx > 0 ? "+" : "") + Number(r.idx || 0).toFixed(0));
          const sel = STATE.selectedCloudId === r.id ? " selected" : "";
          return `
            <div class="tm-m-tile${sel}" onclick="selectCloudTile('${esc(r.id)}')" style="background:${col.bg};color:${col.fg};">
              <div class="row" style="gap:4px;">
                <strong style="font-size:13px;">${esc(r.name)}</strong>
                <span class="mono" style="font-weight:800;font-size:12.5px;">${esc(valStr)}</span>
              </div>
              ${STATE.mode === "simple" && r.plain ? `<div style="font-size:10.5px;opacity:0.88;">${esc(r.plain)}</div>` : ""}
              <div style="font-size:10.5px;opacity:0.82;">消息 ${r.idx > 0 ? "+" : ""}${r.idx} · ${r.total}条</div>
            </div>`;
        }).join("");

        const selItem = items.find(x => x.id === STATE.selectedCloudId);
        if (selItem) {
          const chainsHtml = (selItem.chains || []).map(c =>
            `<a class="chain-chip" href="./chains/${esc(c.id)}.html">${esc(c.icon)} ${esc(c.short_name)} ↗</a>`
          ).join("");
          insp.style.display = "flex";
          insp.innerHTML = `
            <div class="row">
              <div>
                <div style="font-size:14.5px;font-weight:800;">
                  ${esc(selItem.icon || "📌")} ${esc(selItem.name)}
                  ${selItem.plain ? `<span class="muted" style="font-size:12px;font-weight:600;">（${esc(selItem.plain)}）</span>` : ""}
                </div>
                <div class="muted" style="font-size:12px;margin-top:2px;">
                  基准：<strong>${esc(selItem.etf_name || "-")}</strong> · 今日 <strong class="${pctCls(selItem.chg_1d)}">${esc(fmtPct(selItem.chg_1d))}</strong>
                  · 5日 <strong class="${pctCls(selItem.chg_5d)}">${esc(fmtPct(selItem.chg_5d))}</strong>
                  · 消息温度 <strong>${selItem.idx > 0 ? "+" : ""}${selItem.idx}</strong>（${esc(selItem.regime)} · 多${selItem.pos}/空${selItem.neg}）
                </div>
              </div>
              <div class="grp">
                ${chainsHtml}
                <button type="button" class="nav-btn sm" onclick="selectCloudTile('${esc(selItem.id)}')">关闭 ✕</button>
              </div>
            </div>
            ${renderEventList(selItem.eids, "该板块本窗口暂无精选明细")}`;
        } else {
          insp.style.display = "none";
        }
      } else {
        const words = cloud.words || [];
        const wcStage = document.getElementById("wordcloud-stage");
        if (!words.length) {
          wcStage.innerHTML = `<div class="empty">当前窗口暂无足够热词数据</div>`;
          insp.style.display = "none";
          return;
        }
        const maxScore = Math.max(1, ...words.map(w => Number(w.score || w.count || 1)));
        const minScore = Math.min(...words.map(w => Number(w.score || w.count || 1)));
        wcStage.innerHTML = words.map(w => {
          const ratio = maxScore > minScore ? (Number(w.score || w.count) - minScore) / (maxScore - minScore) : 0.5;
          const sz = Math.round(13 + ratio * 15);
          const sel = STATE.selectedWord === w.word ? " selected" : "";
          const tip = `#${w.word} · 提及 ${w.count} 次（利多${w.pos}/利空${w.neg}）${w.sectors && w.sectors.length ? " · 相关行业：" + w.sectors.join("/") : ""}`;
          return `
            <span class="wc-word ${esc(w.polarity || "neutral")}${sel}" style="font-size:${sz}px;"
                  onclick="selectWord('${esc(w.word)}')" title="${esc(tip)}">
              <span>${esc(w.word)}</span>
              <span class="wc-cnt">${w.count}</span>
            </span>`;
        }).join("");

        const selW = words.find(w => w.word === STATE.selectedWord);
        if (selW) {
          insp.style.display = "flex";
          insp.innerHTML = `
            <div class="row">
              <div>
                <strong style="font-size:14.5px;">☁️ 热词「#${esc(selW.word)}」关联事实（提及 ${selW.count} 次）</strong>
                ${selW.sectors && selW.sectors.length ? `<span class="badge info" style="margin-left:6px;">相关行业：${esc(selW.sectors.join(" / "))}</span>` : ""}
              </div>
              <button type="button" class="nav-btn sm" onclick="selectWord('${esc(selW.word)}')">关闭 ✕</button>
            </div>
            ${renderEventList(selW.eids, "暂无关联事件")}`;
        } else {
          insp.style.display = "none";
        }
      }
    }

    /* ---------------- STRUCTURED SIGNALS PANEL ---------------- */
    function onStructTab(tid) {
      STATE.structTab = tid;
      renderStructured();
    }

    function renderStructured() {
      const st = DATA.structured || { total: 0, tabs: [] };
      const sec = document.getElementById("struct-section");
      if (!st.total) {
        sec.style.display = "none";
        return;
      }
      sec.style.display = "flex";
      const tabs = st.tabs || [];
      if (!tabs.some(t => t.id === STATE.structTab && t.items && t.items.length)) {
        const firstNonEmpty = tabs.find(t => t.items && t.items.length);
        if (firstNonEmpty) STATE.structTab = firstNonEmpty.id;
      }
      document.getElementById("struct-tabs").innerHTML = tabs.map(t =>
        `<button type="button" class="${t.id === STATE.structTab ? "active" : ""}" onclick="onStructTab('${esc(t.id)}')">${esc(t.icon)} ${esc(t.label)} (${(t.items || []).length})</button>`
      ).join("");
      const active = tabs.find(t => t.id === STATE.structTab) || { items: [] };
      const body = document.getElementById("struct-body");
      if (!active.items || !active.items.length) {
        body.innerHTML = `<div class="empty" style="grid-column:1/-1;">该分类近期暂无新披露结构化数据</div>`;
        return;
      }
      body.innerHTML = active.items.map(it => {
        const pol = it.polarity || "neutral";
        const ts = String(it.captured_at || "").slice(5, 16).replace("T", " ");
        const nums = (it.key_numbers || []).length
          ? `<span class="mono" style="color:var(--accent-2);">${esc(it.key_numbers.join(" · "))}</span>` : "";
        return `
          <div class="ev-item ${esc(pol)}">
            <a href="${esc(it.url || "#")}" target="_blank" rel="noopener noreferrer">${it.is_unexpected ? "⚡ " : ""}${esc(it.summary)}</a>
            <div class="ev-foot">
              <span class="badge" style="padding:1px 6px;font-size:10.5px;">${esc(it.source)}</span>
              ${(it.sectors || []).map(s => `<span>${esc(s)}</span>`).join("")}
              <span class="mono">${esc(ts)}</span>
              ${nums}
            </div>
          </div>`;
      }).join("");
    }

    /* ---------------- GLOBAL MACRO & DUAL MARKET COLUMNS ---------------- */
    function toggleDrawer(key) {
      if (STATE.openDrawers.has(key)) STATE.openDrawers.delete(key);
      else STATE.openDrawers.add(key);
      renderAll();
    }
    function onDateChange(val) {
      STATE.date = val;
      STATE.selectedCloudId = null;
      STATE.selectedWord = null;
      renderAll();
    }
    function onWinChange(win) {
      STATE.win = win;
      STATE.selectedCloudId = null;
      STATE.selectedWord = null;
      document.querySelectorAll("#win-seg button").forEach(b => b.classList.toggle("active", b.getAttribute("data-win") === win));
      renderAll();
    }
    function onCnGroup(gid) { STATE.cnGroup = gid; STATE.cnExpanded = false; renderDualColumns(); }
    function toggleCnExpand() { STATE.cnExpanded = !STATE.cnExpanded; renderDualColumns(); }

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

      const lead = resolveEvent((gm.eids || gm.events || [])[0]);
      const leadEl = document.getElementById("gm-lead");
      if (lead) {
        leadEl.innerHTML = `
          <span class="badge warm">首要动态</span>
          <a class="lead-link" href="${esc(lead.url || "#")}" target="_blank" rel="noopener noreferrer">${esc(lead.summary || lead.title)}</a>
          <span class="mono muted" style="font-size:11.5px;">${esc(String(lead.captured_at || ""))}</span>`;
      } else {
        leadEl.innerHTML = `<span class="muted">当前时段暂无新增全球宏观首要事件</span>`;
      }

      const open = STATE.openDrawers.has("global_macro");
      const dr = document.getElementById("gm-drawer");
      dr.style.display = open ? "flex" : "none";
      document.getElementById("gm-toggle-btn").textContent = open ? "收起全球快讯 ▴" : "展开全球快讯 ▾";
      if (open) dr.innerHTML = renderEventList(gm.eids || gm.events, "暂无全球宏观快讯");
    }

    function renderSubMacroBox(containerId, drawerKey, title, macroObj, btnText, btnCls) {
      const m = macroObj || {};
      const open = STATE.openDrawers.has(drawerKey);
      const lead = resolveEvent((m.eids || m.events || [])[0]);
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
        ${open ? `<div class="ev-drawer" style="margin-top:4px;border-radius:10px;border:1px solid var(--border);">${renderEventList(m.eids || m.events, "暂无本市场宏观快讯")}</div>` : ""}`;
    }

    function renderDualColumns() {
      const dm = currentDual();
      if (!dm) return;

      renderSubMacroBox("cn-macro-box", "cn_macro", "🧭 A 股专属宏观情绪", dm.cn_macro, "细究中国宏观 ↗", "accent");
      const cnM = dm.cn_market || {};
      document.getElementById("cn-benchmarks").innerHTML =
        (cnM.benchmarks || []).map(q => renderQuoteTile(q, "macro_topic_cn_policy")).join("");

      const groups = cnM.groups || [];
      document.getElementById("cn-group-pills").innerHTML =
        [`<button type="button" class="pill-btn ${STATE.cnGroup === "all" ? "active" : ""}" onclick="onCnGroup('all')">全部分组</button>`]
          .concat(groups.map(g =>
            `<button type="button" class="pill-btn ${STATE.cnGroup === g.id ? "active" : ""}" onclick="onCnGroup('${esc(g.id)}')">${esc(g.icon)} ${esc(g.name)} (${g.total_count})</button>`
          )).join("");

      const showQuiet = document.getElementById("cn-show-quiet").checked;
      let cnSectors = [];
      groups.forEach(g => {
        if (STATE.cnGroup !== "all" && g.id !== STATE.cnGroup) return;
        (g.sectors || []).forEach(s => {
          if (!showQuiet && (s.total_count || 0) === 0) return;
          cnSectors.push({ ...s, group_name: g.name });
        });
      });
      cnSectors.sort((a, b) => Math.abs(b.sentiment_index || 0) - Math.abs(a.sentiment_index || 0) || (b.total_count || 0) - (a.total_count || 0));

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
          const plain = SEC_PLAIN[s.sector] || "";
          const chains = (s.chains || []).map(c =>
            `<a class="chain-chip" href="./chains/${esc(c.id)}.html" onclick="event.stopPropagation()">${esc(c.icon)} ${esc(c.short_name)} ↗</a>`
          ).join("");
          return `
            <div class="sec-card ${open ? "open" : ""}">
              <div class="sec-head" onclick="toggleDrawer('${esc(dKey)}')">
                <div class="sec-top">
                  <div class="sec-name">
                    <span>${esc(s.sector)}</span>
                    ${plain ? `<span class="gloss-hint gloss-only-simple">(${esc(plain)})</span>` : ""}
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
                    <div class="grp">${chains}<a class="nav-btn sm" href="./tracker.html?view=sw_industries">在行业星图查看 ↗</a></div>
                  </div>
                  ${renderEventList(s.eids || s.events, "该行业本窗口暂无新增明细")}
                </div>` : ""}
            </div>`;
        }).join("");
        const moreBtn = (STATE.cnGroup === "all" && cnSectors.length > defaultLimit)
          ? `<button type="button" class="nav-btn" style="width:100%;justify-content:center;margin-top:4px;" onclick="toggleCnExpand()">${
              STATE.cnExpanded ? "收起至前 8 个最活跃申万行业 ▴" : `展开全部 ${cnSectors.length} 个申万行业（还有 ${cnSectors.length - defaultLimit} 个） ▾`
            }</button>` : "";
        cnListEl.innerHTML = cardsHtml + moreBtn;
      }

      renderSubMacroBox("us-macro-box", "us_macro", "🧭 美股专属宏观情绪", dm.us_macro, "细究美国宏观 ↗", "blue");
      const usM = dm.us_market || {};
      document.getElementById("us-benchmarks").innerHTML =
        (usM.benchmarks || []).map(q => renderQuoteTile(q, "macro_topic_us_liquidity")).join("");

      const usSectors = usM.sectors || [];
      document.getElementById("us-sector-list").innerHTML = usSectors.map(s => {
        const dKey = "us_sec_" + s.id;
        const open = STATE.openDrawers.has(dKey);
        const tickers = (s.tickers || []).slice(0, 5).map(t =>
          `<span class="ticker-chip">${esc(t.label)} <span class="${pctCls(t.change_pct)}">${esc(fmtPct(t.change_pct))}</span></span>`
        ).join("");
        const chains = (s.chains || []).map(c =>
          `<a class="chain-chip" href="./chains/${esc(c.id)}.html" onclick="event.stopPropagation()">${esc(c.icon)} ${esc(c.short_name)} ↗</a>`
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
                  <div class="sec-sub">${esc(STATE.mode === "simple" && US_PLAIN[s.id] ? US_PLAIN[s.id] : (s.subtitle || ""))}</div>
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
                  <div class="grp">${chains}<a class="nav-btn sm blue" href="./tracker.html?view=macro_global&node=${encodeURIComponent(s.macro_node || "")}">在宏观星图定位 ↗</a></div>
                </div>
                ${renderEventList(s.eids || s.events, "该美股板块本窗口暂无新增快讯")}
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
        shockSec.style.display = "flex";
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
          严格使用 <code>L0.captured_at</code> 映射到次一交易日 A 股行业 ETF 涨跌幅，杜绝未来函数；每日收盘后自动增量回填实证样本。
        </div>`;
    }

    function renderAll() {
      const dm = currentDual();
      renderHero();
      renderCloudSection();
      renderStructured();
      if (dm) {
        renderGlobalMacro(dm);
        renderDualColumns();
      }
      renderShocksAndPit();
    }

    let resizeTimer = null;
    window.addEventListener("resize", () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => { if (STATE.cloudTab === "heatmap") renderCloudSection(); }, 120);
    });

    (function boot() {
      const sel = document.getElementById("date-select");
      const dates = DATA.dates || [];
      sel.innerHTML = dates.length
        ? dates.map(d => `<option value="${esc(d)}">${esc(d)}</option>`).join("")
        : `<option value="">暂无归档</option>`;
      if (STATE.date) sel.value = STATE.date;
      document.querySelectorAll("#win-seg button").forEach(b => b.classList.toggle("active", b.getAttribute("data-win") === STATE.win));
      document.getElementById("snap-ts").textContent = String(DATA.generated_at || "").slice(5, 16).replace("T", " ");
      updateClocks();
      setInterval(updateClocks, 1000);
      renderAll();
    })();
  </script>
</body>
</html>
"""

_POL_CODE = {"positive": "p", "negative": "n", "mixed": "m", "neutral": "u"}


def _pool_add_event(pool: dict[str, dict[str, Any]], ev_dict: dict[str, Any]) -> str:
    """Intern a compact event entry into the shared events_pool and return its event_id."""
    eid = str(ev_dict.get("event_id") or "")
    if not eid:
        return ""
    if eid not in pool:
        cap = str(ev_dict.get("captured_at") or "")
        compact: dict[str, Any] = {
            "s": str(ev_dict.get("summary") or ev_dict.get("title") or "")[:110],
            "u": str(ev_dict.get("url") or "#"),
            "p": _POL_CODE.get(str(ev_dict.get("fact_polarity") or "neutral"), "u"),
            "t": cap[5:16].replace("T", " ") if len(cap) >= 16 else cap,
            "r": str(ev_dict.get("source_tier_label") or ev_dict.get("source") or ""),
        }
        if ev_dict.get("is_unexpected"):
            compact["x"] = 1
        knums = ev_dict.get("key_numbers") or []
        if knums:
            compact["k"] = [str(x) for x in knums[:2]]
        pub = str(ev_dict.get("origin_publisher") or "").strip()
        if pub:
            compact["o"] = pub[:24]
        scnt = int(ev_dict.get("source_count") or 1)
        if scnt > 1:
            compact["c"] = scnt
        pool[eid] = compact
    return eid


def _compact_dual_market_payload(
    dm: dict[str, Any],
    pool: dict[str, dict[str, Any]],
    max_events: int = 8,
) -> dict[str, Any]:
    """Replace repeated nested event dicts inside dual_market with compact event_id lists."""
    def _shrink_box(box: dict[str, Any]) -> dict[str, Any]:
        eids = [
            eid
            for ev in (box.get("events") or [])[:max_events]
            if (eid := _pool_add_event(pool, ev))
        ]
        out = {k: v for k, v in box.items() if k != "events"}
        out["eids"] = eids
        return out

    res: dict[str, Any] = {
        "global_macro": _shrink_box(dm.get("global_macro") or {}),
        "cn_macro": _shrink_box(dm.get("cn_macro") or {}),
        "us_macro": _shrink_box(dm.get("us_macro") or {}),
    }

    cn_m = dm.get("cn_market") or {}
    groups_out = []
    for g in cn_m.get("groups") or []:
        secs_out = [_shrink_box(s) for s in (g.get("sectors") or [])]
        groups_out.append({**g, "sectors": secs_out})
    res["cn_market"] = {**cn_m, "groups": groups_out}

    us_m = dm.get("us_market") or {}
    res["us_market"] = {**us_m, "sectors": [_shrink_box(s) for s in (us_m.get("sectors") or [])]}
    return res


def _intern_pair_into_pool(pool: dict[str, dict[str, Any]], ev: L0Event, fact: L1Fact) -> None:
    if ev.event_id in pool:
        return
    from event_radar.provenance import (
        classify_source_tier,
        extract_origin_publisher,
        source_tier_label,
    )

    cap = str(ev.captured_at or "")
    compact: dict[str, Any] = {
        "s": (fact.fact_summary or ev.title).strip()[:110],
        "u": ev.url,
        "p": _POL_CODE.get(fact.fact_polarity or "neutral", "u"),
        "t": cap[5:16].replace("T", " ") if len(cap) >= 16 else cap,
        "r": source_tier_label(classify_source_tier(ev.source)),
    }
    if fact.is_unexpected:
        compact["x"] = 1
    if fact.key_numbers:
        compact["k"] = [str(x) for x in fact.key_numbers[:2]]
    pub = extract_origin_publisher(ev.source, ev.title)
    if pub:
        compact["o"] = pub[:24]
    pool[ev.event_id] = compact


def build_html_dashboard(
    store: JsonlArchiveStore,
    sector_map: SectorMap | None = None,
    rules_path: Path | None = None,
    max_days: int = 7,
    max_events_per_sector: int = 10,
) -> dict[str, Any]:
    """Generate standalone zero-CDN Dual-Market Cockpit (`docs/index.html`) + lightweight redirect stubs."""
    smap = sector_map or SectorMap.load()
    rules = load_sentiment_rules(rules_path)
    lookback_days = int(rules.get("freshness", {}).get("rolling_lookback_days", 7))
    # Only process up to max_days (default 7) instead of computing unused 30-day snapshots
    display_days = max(1, min(int(max_days), 14))
    all_dates = sorted(store.list_dates("l0"), reverse=True)[:display_days]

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

    rules_version = str(rules.get("version", "sentiment-v2"))
    latest_rolling_snap = None
    etf_lookup: dict[str, dict[str, Any]] = {}
    win_cache: dict[tuple[str, str], tuple[Any, Any, list[tuple[L0Event, L1Fact | None]]]] = {}

    # Compute sentiment strictly for the rendered dates (latest date all 4 windows; older dates rolling only for speed!)
    for date_idx, date_str in enumerate(all_dates):
        windows_to_build = ("rolling", "pre_open", "session_day", "post_close") if date_idx < 2 else ("rolling",)
        for win in windows_to_build:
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
            win_cache[(date_str, win)] = (spec, snap, win_pairs)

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
            "top_shocks": impact_full.get("top_shocks", [])[:8],
            "pit_impact_stats": {
                k: v for k, v in (impact_full.get("pit_impact_stats") or {}).items() if k != "cases"
            },
        }

    events_pool: dict[str, dict[str, Any]] = {}
    l0_lookup = {ev.event_id: ev for ev in l0_all}
    dual_market_by_date: dict[str, dict[str, Any]] = {}
    briefing_by_date: dict[str, dict[str, Any]] = {}
    clouds_by_date: dict[str, dict[str, Any]] = {}

    for date_idx, date_str in enumerate(all_dates):
        dm_win_map: dict[str, Any] = {}
        br_win_map: dict[str, Any] = {}
        cl_win_map: dict[str, Any] = {}
        cached_polish = load_cached_daily_brief(store, date_str)
        windows_to_build = ("rolling", "pre_open", "session_day", "post_close") if date_idx < 2 else ("rolling",)
        for win in windows_to_build:
            cached = win_cache.get((date_str, win))
            if cached is None:
                continue
            spec, snap, win_pairs = cached
            dm_full = build_dual_market_summary(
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
            word_cloud = build_topic_word_cloud(win_pairs, target_date=date_str, max_words=36)
            for w_item in word_cloud:
                for eid in w_item.get("eids") or []:
                    ev_obj = l0_lookup.get(eid)
                    f_obj = l1_by_id.get(eid)
                    if ev_obj is not None and f_obj is not None:
                        _intern_pair_into_pool(events_pool, ev_obj, f_obj)

            cloud_obj = build_sector_cloud_data(dm_full)
            cloud_obj["words"] = word_cloud
            cl_win_map[win] = cloud_obj

            br_win_map[win] = build_plain_briefing(
                dual_market=dm_full,
                snapshot=snap,
                quotes=raw_quotes,
                impact_report=impact_full if date_idx == 0 else None,
                date_str=date_str,
                window=win,
                word_cloud=word_cloud,
                cached_polish=cached_polish,
            )
            dm_win_map[win] = _compact_dual_market_payload(
                dm_full,
                events_pool,
                max_events=min(8, max_events_per_sector),
            )
        dual_market_by_date[date_str] = dm_win_map
        briefing_by_date[date_str] = br_win_map
        clouds_by_date[date_str] = cl_win_map

    # Empty-archive graceful fallback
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
        empty_dm = build_dual_market_summary(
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
        dual_market_by_date[today_str] = {"rolling": _compact_dual_market_payload(empty_dm, events_pool)}
        clouds_by_date[today_str] = {"rolling": {**build_sector_cloud_data(empty_dm), "words": []}}
        briefing_by_date[today_str] = {
            "rolling": build_plain_briefing(
                dual_market=empty_dm,
                snapshot=empty_snap,
                quotes=raw_quotes,
                impact_report=None,
                date_str=today_str,
                window="rolling",
            )
        }

    # Structured signals panel from recent 4 days
    recent_pairs_struct = [
        (ev, fact)
        for ev, fact in all_pairs
        if not all_dates or ev.date_shard() >= (date.fromisoformat(all_dates[0]) - timedelta(days=4)).isoformat()
    ]
    structured_panel = build_structured_signals_panel(recent_pairs_struct)

    generated_at = now_utc8_iso()
    payload = {
        "generated_at": generated_at,
        "rules_version": rules_version,
        "dates": all_dates,
        "pool": events_pool,
        "briefing": briefing_by_date,
        "clouds": clouds_by_date,
        "structured": structured_panel,
        "dual_market": dual_market_by_date,
        "impact": impact_payload,
        "glossary": PLAIN_GLOSSARY,
        "sector_plain": SECTOR_PLAIN_NAMES,
        "us_plain": US_SECTOR_PLAIN_NAMES,
        "sector_chains": sector_chains,
        "featured_chains": featured_chains,
    }
    json_blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html_content = _DASHBOARD_HTML_TEMPLATE.replace("__EVENT_RADAR_DATA__", json_blob)
    meta_content = (
        json.dumps(
            {
                "generated_at": generated_at,
                "rules_version": rules_version,
                "latest_date": all_dates[0] if all_dates else "",
                "dates_included": len(all_dates),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )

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

    # Write full slimmed cockpit to index.html and lightweight ~450B redirect stubs to dashboard.html
    for target in (views_index_path, docs_index_path):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(html_content, encoding="utf-8")
    for stub_target in (views_html_path, docs_html_path):
        stub_target.parent.mkdir(parents=True, exist_ok=True)
        stub_target.write_text(_REDIRECT_STUB_HTML, encoding="utf-8")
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
        "views_html": str(views_index_path),
        "views_dashboard": str(views_html_path),
        "pages_index": str(docs_index_path),
        "pages_html": str(docs_index_path),
        "pages_dashboard": str(docs_html_path),
        "views_meta": str(views_meta_path),
        "pages_meta": str(docs_meta_path),
        "dates_included": len(all_dates),
        "latest_date": all_dates[0] if all_dates else "",
        "rules_version": rules_version,
        "pit_aligned_count": aligned_cnt,
        "impact_aligned_count": aligned_cnt,
        "top_shocks_count": len(impact_full.get("top_shocks", [])),
        "pool_events": len(events_pool),
        "html_bytes": len(html_content.encode("utf-8")),
    }
