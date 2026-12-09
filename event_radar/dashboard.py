"""Zero-LLM standalone interactive HTML sentiment dashboard generator (GitHub Pages & Telegram WebView ready)."""

from __future__ import annotations

import json
from datetime import time
from pathlib import Path
from typing import Any

from event_radar.config import SectorMap
from event_radar.models import UTC_PLUS_8, L0Event, L1Fact, now_utc8_iso, parse_iso_datetime
from event_radar.sentiment import compute_market_sentiment
from event_radar.storage import JsonlArchiveStore

_DASHBOARD_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>Event Radar · 分行业多空情绪面板</title>
  <style>
    :root {
      --bg: #f6f8fa;
      --card: #ffffff;
      --card-2: #f1f5f9;
      --border: #e2e8f0;
      --text: #0f172a;
      --muted: #64748b;
      --bull: #16a34a;
      --bull-soft: rgba(22, 163, 74, 0.14);
      --bear: #dc2626;
      --bear-soft: rgba(220, 38, 38, 0.14);
      --warn: #d97706;
      --warn-soft: rgba(217, 119, 6, 0.14);
      --accent: #2563eb;
      --accent-fg: #ffffff;
      --shadow: 0 1px 3px rgba(15, 23, 42, 0.06);
    }
    @media (prefers-color-scheme: dark) {
      :root:not([data-theme="light"]) {
        --bg: #0b1120;
        --card: #111827;
        --card-2: #1e293b;
        --border: #26334a;
        --text: #f1f5f9;
        --muted: #94a3b8;
        --bull: #22c55e;
        --bull-soft: rgba(34, 197, 94, 0.16);
        --bear: #f87171;
        --bear-soft: rgba(248, 113, 113, 0.16);
        --warn: #fbbf24;
        --warn-soft: rgba(251, 191, 36, 0.16);
        --accent: #3b82f6;
        --accent-fg: #ffffff;
        --shadow: 0 1px 4px rgba(0, 0, 0, 0.35);
      }
    }
    :root[data-theme="dark"] {
      --bg: #0b1120;
      --card: #111827;
      --card-2: #1e293b;
      --border: #26334a;
      --text: #f1f5f9;
      --muted: #94a3b8;
      --bull: #22c55e;
      --bull-soft: rgba(34, 197, 94, 0.16);
      --bear: #f87171;
      --bear-soft: rgba(248, 113, 113, 0.16);
      --warn: #fbbf24;
      --warn-soft: rgba(251, 191, 36, 0.16);
      --accent: #3b82f6;
      --accent-fg: #ffffff;
      --shadow: 0 1px 4px rgba(0, 0, 0, 0.35);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 12px 12px 36px;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      font-size: 14px;
      line-height: 1.5;
      -webkit-font-smoothing: antialiased;
    }
    .wrap { max-width: 960px; margin: 0 auto; display: flex; flex-direction: column; gap: 12px; }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 14px;
      box-shadow: var(--shadow);
    }
    .topbar {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
    }
    .brand { display: flex; align-items: center; gap: 8px; }
    .brand h1 { margin: 0; font-size: 17px; font-weight: 700; letter-spacing: -0.01em; }
    .badge {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600;
      border: 1px solid var(--border); background: var(--card-2); color: var(--text);
    }
    .badge.bull { background: var(--bull-soft); color: var(--bull); border-color: transparent; }
    .badge.bear { background: var(--bear-soft); color: var(--bear); border-color: transparent; }
    .badge.warn { background: var(--warn-soft); color: var(--warn); border-color: transparent; }
    .controls { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    select, button.ctrl {
      appearance: none;
      background: var(--card-2); color: var(--text);
      border: 1px solid var(--border); border-radius: 8px;
      padding: 6px 10px; font-size: 12px; font-weight: 600; cursor: pointer;
    }
    .seg {
      display: inline-flex; background: var(--card-2); border: 1px solid var(--border);
      border-radius: 8px; padding: 2px; gap: 2px;
    }
    .seg button {
      border: 0; background: transparent; color: var(--muted);
      padding: 4px 10px; border-radius: 6px; font-size: 12px; font-weight: 600; cursor: pointer;
    }
    .seg button.active { background: var(--accent); color: var(--accent-fg); }
    .kpis {
      display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; margin-top: 12px;
    }
    @media (max-width: 600px) {
      .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    .kpi {
      background: var(--card-2); border: 1px solid var(--border); border-radius: 10px;
      padding: 10px 12px;
    }
    .kpi-label { font-size: 12px; color: var(--muted); }
    .kpi-val { font-size: 20px; font-weight: 700; font-variant-numeric: tabular-nums; margin-top: 2px; }
    .kpi-sub { font-size: 12px; color: var(--muted); margin-top: 2px; }
    .section-head {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 8px; margin-bottom: 10px;
    }
    .section-head h2 { margin: 0; font-size: 15px; font-weight: 700; }
    .hint { font-size: 12px; color: var(--muted); }
    .bar-head, .bar-row {
      display: grid;
      grid-template-columns: 112px 1fr 68px 72px;
      align-items: center;
      gap: 10px;
    }
    @media (max-width: 560px) {
      .bar-head, .bar-row {
        grid-template-columns: 84px 1fr 52px;
        gap: 6px;
      }
      .hide-sm { display: none !important; }
    }
    .bar-head { font-size: 12px; color: var(--muted); padding: 0 8px 6px; }
    .bar-head-mid { display: flex; justify-content: space-between; padding: 0 4px; }
    .bar-row {
      width: 100%; border: 1px solid transparent; background: transparent; color: inherit;
      text-align: left; padding: 8px; border-radius: 9px; cursor: pointer;
      transition: background 0.12s ease, border-color 0.12s ease;
    }
    .bar-row:hover { background: var(--card-2); }
    .bar-row.selected { background: var(--card-2); border-color: var(--accent); }
    .bar-row.pinned { background: var(--card-2); border-color: var(--border); }
    .bar-row.pinned.selected { border-color: var(--accent); }
    .pin-tag {
      display: inline-block; font-size: 10px; font-weight: 700; padding: 0 5px;
      border-radius: 4px; background: var(--accent); color: var(--accent-fg);
      margin-right: 4px; vertical-align: 1px;
    }
    .macro-divider { height: 1px; background: var(--border); margin: 6px 8px 8px; }
    .sec-name { font-weight: 600; font-size: 13px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .sec-etf { font-size: 11px; color: var(--muted); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    .dual-track { display: grid; grid-template-columns: 1fr 1px 1fr; align-items: center; gap: 2px; }
    .track-left, .track-right {
      height: 18px; background: var(--card-2); border: 1px solid var(--border); overflow: hidden; display: flex;
    }
    .track-left { justify-content: flex-end; border-radius: 5px 0 0 5px; border-right: 0; }
    .track-right { justify-content: flex-start; border-radius: 0 5px 5px 0; border-left: 0; }
    .axis-mid { width: 1px; height: 22px; background: var(--muted); opacity: 0.45; }
    .fill-bear { height: 100%; background: var(--bear); opacity: 0.88; transition: width 0.25s ease; }
    .fill-bull { height: 100%; background: var(--bull); opacity: 0.88; transition: width 0.25s ease; }
    .num { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-variant-numeric: tabular-nums; font-weight: 700; text-align: right; font-size: 13px; }
    .c-bull { color: var(--bull); }
    .c-bear { color: var(--bear); }
    .c-warn { color: var(--warn); }
    .donut-grid {
      display: grid; grid-template-columns: 200px 1fr; gap: 16px; align-items: center;
    }
    @media (max-width: 620px) {
      .donut-grid { grid-template-columns: 1fr; }
    }
    .donut-wrap { display: flex; flex-direction: column; align-items: center; gap: 8px; }
    .legend { display: flex; flex-wrap: wrap; justify-content: center; gap: 10px; font-size: 12px; color: var(--muted); }
    .events-toolbar {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px;
    }
    .search-box {
      background: var(--card-2); border: 1px solid var(--border); color: var(--text);
      border-radius: 8px; padding: 6px 10px; font-size: 12px; min-width: 180px; flex: 1; max-width: 280px;
    }
    .ev-list { display: flex; flex-direction: column; gap: 8px; }
    .ev-item {
      border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px;
      background: var(--card-2); display: flex; flex-direction: column; gap: 5px;
    }
    .ev-top { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
    .ev-title { font-weight: 600; font-size: 13px; color: var(--text); text-decoration: none; }
    .ev-title:hover { color: var(--accent); text-decoration: underline; }
    .ev-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 12px; color: var(--muted); }
    .pill {
      padding: 1px 6px; border-radius: 6px; background: var(--card); border: 1px solid var(--border);
      font-size: 11px; color: var(--muted);
    }
    .empty { padding: 24px 12px; text-align: center; color: var(--muted); font-size: 13px; }
    .footer { text-align: center; font-size: 12px; color: var(--muted); padding: 4px 0 8px; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <div class="topbar">
        <div class="brand">
          <h1>📡 Event Radar · 分行业情绪面板</h1>
          <span id="regime-badge" class="badge">加载中</span>
        </div>
        <div class="controls">
          <select id="date-select" aria-label="选择日期"></select>
          <div class="seg" role="tablist">
            <button id="win-full" type="button" onclick="setWindow('full')">全天</button>
            <button id="win-morning" type="button" onclick="setWindow('morning')">早间</button>
            <button id="win-evening" type="button" onclick="setWindow('evening')">晚间</button>
          </div>
          <button id="theme-btn" type="button" class="ctrl" onclick="toggleTheme()">🌓 主题</button>
        </div>
      </div>

      <div class="kpis">
        <div class="kpi">
          <div class="kpi-label">有效事件 / 归档</div>
          <div id="kpi-valid" class="kpi-val">-</div>
          <div id="kpi-noise" class="kpi-sub">-</div>
        </div>
        <div class="kpi">
          <div class="kpi-label">全市场极性分布</div>
          <div id="kpi-pol" class="kpi-val">-</div>
          <div id="kpi-pol-sub" class="kpi-sub">-</div>
        </div>
        <div class="kpi">
          <div class="kpi-label">全市场净催化值</div>
          <div id="kpi-net" class="kpi-val">-</div>
          <div id="kpi-net-sub" class="kpi-sub">-</div>
        </div>
        <div class="kpi">
          <div class="kpi-label">最热主线 / 最弱板块</div>
          <div id="kpi-leaders" class="kpi-val" style="font-size:15px; margin-top:5px;">-</div>
          <div id="kpi-leaders-sub" class="kpi-sub">-</div>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="section-head">
        <div>
          <h2>📊 分行业多空催化分布</h2>
          <div class="hint">点击任意行业行，下方即刻展开该行业的每一条利多催化与利空风险拆解</div>
        </div>
        <div class="seg">
          <button id="chart-bar" type="button" onclick="setChartMode('bar')">双向柱状图</button>
          <button id="chart-donut" type="button" onclick="setChartMode('donut')">全市场环形图</button>
        </div>
      </div>
      <div id="chart-stage"></div>
    </div>

    <div class="card">
      <div class="events-toolbar">
        <div>
          <h2 id="detail-title" style="margin:0; font-size:15px; font-weight:700;">行业事件拆解</h2>
          <div id="detail-sub" class="hint"></div>
        </div>
        <div class="controls">
          <div class="seg">
            <button id="flt-all" type="button" onclick="setPolFilter('all')">全部</button>
            <button id="flt-pos" type="button" onclick="setPolFilter('positive')">🟢利多</button>
            <button id="flt-neg" type="button" onclick="setPolFilter('negative')">🔴利空</button>
            <button id="flt-unexp" type="button" onclick="setPolFilter('unexpected')">⚡突发</button>
          </div>
          <input id="search-input" class="search-box" type="search" placeholder="筛选关键词 / 标签 / 来源..." oninput="renderEvents()" />
        </div>
      </div>
      <div id="events-stage" class="ev-list"></div>
    </div>

    <div id="footer-meta" class="footer"></div>
  </div>

  <script>
    const DATA = __EVENT_RADAR_DATA__;
    const CONFIRM_ZH = { official: "官宣", media_reported: "媒体", rumor_or_commentary: "传闻" };
    const POL_ICON = { positive: "🟢", negative: "🔴", mixed: "🟡", neutral: "⚪" };
    const TYPE_ZH = {
      earnings_surprise: "业绩超预期", major_order: "重大订单", product_launch: "新品发布",
      policy_macro: "政策宏观", industry_supply: "行业供需", exec_change: "高管变动",
      risk_negative: "风险排雷", other: "综合"
    };

    const params = new URLSearchParams(window.location.search);
    const paramDate = params.get("date") || "";
    const paramWin = params.get("window") || "";
    const state = {
      date: (paramDate && DATA.dates.includes(paramDate)) ? paramDate : (DATA.dates[0] || ""),
      window: ["full", "morning", "evening"].includes(paramWin) ? paramWin : "full",
      chartMode: "bar",
      selectedSector: null,
      polFilter: "all"
    };

    // Optional Telegram WebApp native theme sync when opened inside Telegram Mini App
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

    function esc(str) {
      return String(str || "")
        .replace(/&/g, "&amp;").replace(/</g, "&lt;")
        .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    }

    function safeUrl(raw) {
      const s = String(raw || "").trim();
      return /^https?:\/\//i.test(s) ? s : "#";
    }

    function toggleTheme() {
      const cur = document.documentElement.getAttribute("data-theme");
      const sysDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
      const isDark = cur ? cur === "dark" : sysDark;
      document.documentElement.setAttribute("data-theme", isDark ? "light" : "dark");
    }

    function currentSnapshot() {
      const dayBucket = DATA.snapshots[state.date] || {};
      return dayBucket[state.window] || dayBucket.full || null;
    }

    function setWindow(win) {
      state.window = win;
      state.selectedSector = null;
      renderAll();
    }

    function setChartMode(m) {
      state.chartMode = m;
      renderChart();
      updateSegActive();
    }

    function setPolFilter(f) {
      state.polFilter = f;
      renderEvents();
      updateSegActive();
    }

    function selectSector(name) {
      state.selectedSector = (state.selectedSector === name) ? null : name;
      renderChart();
      renderEvents();
    }

    function updateSegActive() {
      ["full", "morning", "evening"].forEach(w => {
        document.getElementById("win-" + w).classList.toggle("active", state.window === w);
      });
      ["bar", "donut"].forEach(m => {
        document.getElementById("chart-" + m).classList.toggle("active", state.chartMode === m);
      });
      [["all", "flt-all"], ["positive", "flt-pos"], ["negative", "flt-neg"], ["unexpected", "flt-unexp"]].forEach(([k, id]) => {
        document.getElementById(id).classList.toggle("active", state.polFilter === k);
      });
    }

    function initDateSelect() {
      const sel = document.getElementById("date-select");
      sel.innerHTML = DATA.dates.map(d => `<option value="${esc(d)}">${esc(d)}</option>`).join("");
      sel.value = state.date;
      sel.onchange = () => {
        state.date = sel.value;
        state.selectedSector = null;
        renderAll();
      };
    }

    function regimeClass(net, bull, bear) {
      if (bull >= 20 && bear >= 20 && Math.abs(net) < Math.max(bull, bear) * 0.35) return "warn";
      if (net >= 15) return "bull";
      if (net <= -15) return "bear";
      return "";
    }

    function renderKpis(snap) {
      const rb = document.getElementById("regime-badge");
      rb.textContent = snap.market_regime;
      rb.className = "badge " + regimeClass(snap.net_total, snap.bull_total, snap.bear_total);

      document.getElementById("kpi-valid").textContent = `${snap.valid_events} / ${snap.total_events}`;
      document.getElementById("kpi-noise").textContent = `滤噪 ${snap.noise_events} 条 · 规则 ${snap.rules_version}`;

      document.getElementById("kpi-pol").textContent = `🟢${snap.pos_total} 🔴${snap.neg_total}`;
      document.getElementById("kpi-pol-sub").textContent = `混合 🟡${snap.mixed_total} · 中性 ⚪${snap.neu_total}`;

      const netEl = document.getElementById("kpi-net");
      const sign = snap.net_total > 0 ? "+" : "";
      netEl.textContent = `${sign}${Math.round(snap.net_total)}`;
      netEl.className = "kpi-val " + (snap.net_total > 10 ? "c-bull" : (snap.net_total < -10 ? "c-bear" : "c-warn"));
      document.getElementById("kpi-net-sub").textContent = `多头 +${Math.round(snap.bull_total)} ｜ 空头 -${Math.round(snap.bear_total)}`;

      const active = snap.sectors.filter(s => s.bull_score > 0 || s.bear_score > 0);
      const industryActive = active.filter(s => s.sector !== "宏观与全市场");
      const leaderPool = industryActive.length ? industryActive : active;
      if (leaderPool.length) {
        const topBull = [...leaderPool].sort((a, b) => b.net_score - a.net_score)[0];
        const topBear = [...leaderPool].sort((a, b) => a.net_score - b.net_score)[0];
        document.getElementById("kpi-leaders").innerHTML =
          `<span class="c-bull">${esc(topBull.sector)}</span>` +
          (topBear.sector !== topBull.sector ? ` / <span class="c-bear">${esc(topBear.sector)}</span>` : "");
        document.getElementById("kpi-leaders-sub").textContent =
          `${topBull.net_score >= 0 ? "+" : ""}${Math.round(topBull.net_score)} vs ${topBear.net_score >= 0 ? "+" : ""}${Math.round(topBear.net_score)}`;
      } else {
        document.getElementById("kpi-leaders").textContent = "暂无明显分歧";
        document.getElementById("kpi-leaders-sub").textContent = "等待更多非中性催化";
      }
    }

    function renderChart() {
      const snap = currentSnapshot();
      const stage = document.getElementById("chart-stage");
      if (!snap || !snap.sectors.length) {
        stage.innerHTML = `<div class="empty">当前日期与时段暂无有效行业催化事件。</div>`;
        return;
      }

      const active = snap.sectors.filter(s => s.bull_score > 0 || s.bear_score > 0);
      const baseRows = active.length ? active : snap.sectors;
      const macroRow = baseRows.find(s => s.sector === "宏观与全市场") || null;
      const industryRows = baseRows.filter(s => s.sector !== "宏观与全市场");
      const rowsData = macroRow ? [macroRow, ...industryRows] : industryRows;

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
          const sign = s.net_score > 0 ? "+" : "";
          const cls = s.net_score > 10 ? "c-bull" : (s.net_score < -10 ? "c-bear" : "c-warn");
          const pinBadge = isMacro ? `<span class="pin-tag">置顶</span>` : "";
          const divider = (isMacro && idx === 0 && industryRows.length) ? `<div class="macro-divider"></div>` : "";
          return `<button type="button" class="bar-row ${isMacro ? "pinned" : ""} ${isSel ? "selected" : ""}" style="grid-template-columns:1fr auto auto;" onclick="selectSector(${esc(JSON.stringify(s.sector))})">
            <span class="sec-name">${pinBadge}${esc(s.sector)} <span class="sec-etf">${esc(s.etf_symbol)}</span></span>
            <span class="badge ${regimeClass(s.net_score, s.bull_score, s.bear_score)}">${esc(s.regime)}</span>
            <span class="num ${cls}">${sign}${Math.round(s.net_score)}</span>
          </button>${divider}`;
        }).join("");

        stage.innerHTML = `<div class="donut-grid">
          <div class="donut-wrap">
            <svg width="164" height="164" viewBox="0 0 164 164">
              <circle cx="82" cy="82" r="${r}" fill="none" stroke="var(--card-2)" stroke-width="20"/>
              <circle cx="82" cy="82" r="${r}" fill="none" stroke="var(--bull)" stroke-width="20" stroke-dasharray="${lPos} ${c}" transform="rotate(-90 82 82)"/>
              <circle cx="82" cy="82" r="${r}" fill="none" stroke="var(--bear)" stroke-width="20" stroke-dasharray="${lNeg} ${c}" stroke-dashoffset="${-lPos}" transform="rotate(-90 82 82)"/>
              <circle cx="82" cy="82" r="${r}" fill="none" stroke="var(--warn)" stroke-width="20" stroke-dasharray="${lMix} ${c}" stroke-dashoffset="${-(lPos + lNeg)}" transform="rotate(-90 82 82)"/>
              <circle cx="82" cy="82" r="${r}" fill="none" stroke="var(--muted)" opacity="0.35" stroke-width="20" stroke-dasharray="${lNeu} ${c}" stroke-dashoffset="${-(lPos + lNeg + lMix)}" transform="rotate(-90 82 82)"/>
              <text x="82" y="78" text-anchor="middle" fill="var(--text)" font-size="22" font-weight="700">${posPct}%</text>
              <text x="82" y="98" text-anchor="middle" fill="var(--muted)" font-size="12">利多占比</text>
            </svg>
            <div class="legend">
              <span>🟢 利多 ${posPct}%</span>
              <span>🔴 利空 ${negPct}%</span>
              <span>🟡 混合 ${mixPct}%</span>
              <span>⚪ 中性 ${neuPct}%</span>
            </div>
          </div>
          <div>${listHtml}</div>
        </div>`;
        return;
      }

      const scalePool = industryRows.length ? industryRows : rowsData;
      const industryMaxScale = Math.max(40, ...scalePool.map(s => Math.max(s.bull_score, s.bear_score)));
      const rowsHtml = rowsData.map((s, idx) => {
        const isMacro = s.sector === "宏观与全市场";
        const isSel = state.selectedSector === s.sector;
        const rowScale = isMacro ? Math.max(40, s.bull_score, s.bear_score) : industryMaxScale;
        const leftPct = Math.min(100, Math.round((s.bear_score / rowScale) * 100));
        const rightPct = Math.min(100, Math.round((s.bull_score / rowScale) * 100));
        const sign = s.net_score > 0 ? "+" : "";
        const cls = s.net_score > 10 ? "c-bull" : (s.net_score < -10 ? "c-bear" : "c-warn");
        const pinBadge = isMacro ? `<span class="pin-tag">置顶</span>` : "";
        const subMeta = isMacro ? `全市场大盘 · ${s.pos_count}多/${s.neg_count}空` : `${esc(s.etf_symbol)} · ${s.pos_count}多/${s.neg_count}空`;
        const divider = (isMacro && idx === 0 && industryRows.length) ? `<div class="macro-divider"></div>` : "";
        return `<button type="button" class="bar-row ${isMacro ? "pinned" : ""} ${isSel ? "selected" : ""}" onclick="selectSector(${esc(JSON.stringify(s.sector))})">
          <div>
            <div class="sec-name">${pinBadge}${esc(s.sector)}</div>
            <div class="sec-etf">${subMeta}</div>
          </div>
          <div class="dual-track">
            <div class="track-left"><div class="fill-bear" style="width:${leftPct}%"></div></div>
            <div class="axis-mid"></div>
            <div class="track-right"><div class="fill-bull" style="width:${rightPct}%"></div></div>
          </div>
          <div class="num ${cls}">${sign}${Math.round(s.net_score)}</div>
          <div class="hide-sm" style="text-align:right;"><span class="badge ${regimeClass(s.net_score, s.bull_score, s.bear_score)}">${esc(s.regime)}</span></div>
        </button>${divider}`;
      }).join("");

      stage.innerHTML = `
        <div class="bar-head">
          <span>行业 / ETF</span>
          <div class="bar-head-mid"><span>◀ 利空风险</span><span>利多催化 ▶</span></div>
          <span style="text-align:right;">净值</span>
          <span class="hide-sm" style="text-align:right;">状态</span>
        </div>
        ${rowsHtml}
      `;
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

      let targetRows = snap.sectors;
      if (state.selectedSector) {
        targetRows = snap.sectors.filter(s => s.sector === state.selectedSector);
        const row = targetRows[0];
        titleEl.textContent = `📂 ${state.selectedSector} · 事件拆解（点击该行业可取消筛选）`;
        subEl.textContent = row
          ? `多头 +${Math.round(row.bull_score)} ｜ 空头 -${Math.round(row.bear_score)} ｜ 净值 ${row.net_score >= 0 ? "+" : ""}${Math.round(row.net_score)} ｜ 基准 ${row.etf_symbol}`
          : "";
      } else {
        titleEl.textContent = "📰 全市场事件拆解（按影响权重排序）";
        subEl.textContent = "点击上方任意行业柱状条可聚焦单行业";
      }

      const seen = new Set();
      let events = [];
      for (const row of targetRows) {
        for (const ev of row.events) {
          const key = ev.event_id + "|" + row.sector;
          if (!state.selectedSector && seen.has(ev.event_id)) continue;
          seen.add(ev.event_id);
          events.push({ ...ev, _sector: row.sector });
        }
      }

      const q = (document.getElementById("search-input").value || "").trim().toLowerCase();
      events = events.filter(ev => {
        if (state.polFilter === "positive" && ev.fact_polarity !== "positive") return false;
        if (state.polFilter === "negative" && ev.fact_polarity !== "negative") return false;
        if (state.polFilter === "unexpected" && !ev.is_unexpected) return false;
        if (q) {
          const hay = `${ev.summary} ${ev.title} ${ev._sector} ${ev.source} ${(ev.tags || []).join(" ")}`.toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });

      events.sort((a, b) => ((b.bull_delta + b.bear_delta) - (a.bull_delta + a.bear_delta)) || b.captured_at.localeCompare(a.captured_at));

      if (!events.length) {
        stage.innerHTML = `<div class="empty">当前筛选条件下暂无匹配事件。</div>`;
        return;
      }

      stage.innerHTML = events.slice(0, 80).map(ev => {
        const icon = POL_ICON[ev.fact_polarity] || "⚪";
        const delta = ev.bull_delta - ev.bear_delta;
        const deltaStr = delta > 0 ? `+${delta.toFixed(1)}` : (delta < 0 ? `${delta.toFixed(1)}` : "0.0");
        const deltaCls = delta > 0 ? "c-bull" : (delta < 0 ? "c-bear" : "");
        const nums = (ev.key_numbers || []).slice(0, 3).map(n => `<span class="pill">🔢 ${esc(n)}</span>`).join("");
        const tags = (ev.tags || []).slice(0, 3).map(t => `<span class="pill">#${esc(t)}</span>`).join("");
        const srcBadge = (ev.source_count && ev.source_count > 1) ? `<span class="pill">${ev.source_count}源报道</span>` : "";
        const unexp = ev.is_unexpected ? `<span class="badge warn">⚡突发</span>` : "";
        return `<div class="ev-item">
          <div class="ev-top">
            <a class="ev-title" href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${icon} ${esc(ev.summary || ev.title)}</a>
            <span class="num ${deltaCls}" style="flex-shrink:0;">${deltaStr}</span>
          </div>
          <div class="ev-meta">
            <span class="pill">${esc(ev._sector)}</span>
            <span class="pill">${esc(TYPE_ZH[ev.event_type] || ev.event_type)}</span>
            <span class="pill">${esc(CONFIRM_ZH[ev.confirmation_level] || ev.confirmation_level)}</span>
            ${srcBadge}
            ${unexp}
            ${nums}
            ${tags}
            <span>🕒 ${esc((ev.captured_at || "").slice(11, 19))} · ${esc(ev.source)}</span>
          </div>
        </div>`;
      }).join("");
    }

    function renderAll() {
      updateSegActive();
      const snap = currentSnapshot();
      if (snap) {
        renderKpis(snap);
      } else {
        const rb = document.getElementById("regime-badge");
        rb.textContent = "暂无数据";
        rb.className = "badge";
      }
      renderChart();
      renderEvents();
      document.getElementById("footer-meta").textContent =
        `Event Radar · 零大模型确定性聚合（${DATA.rules_version}）· 数据生成于 ${DATA.generated_at} · 仅供客观事实复盘，非投资建议`;
    }

    initDateSelect();
    renderAll();
  </script>
</body>
</html>
"""


def _filter_pairs_by_window(
    pairs: list[tuple[L0Event, L1Fact | None]],
    window: str,
) -> list[tuple[L0Event, L1Fact | None]]:
    if window == "full":
        return pairs
    out: list[tuple[L0Event, L1Fact | None]] = []
    for ev, fact in pairs:
        t = parse_iso_datetime(ev.captured_at).astimezone(UTC_PLUS_8).time()
        if window == "morning" and t >= time(12, 0, 0):
            continue
        if window == "evening" and t < time(12, 0, 0):
            continue
        out.append((ev, fact))
    return out


def build_html_dashboard(
    store: JsonlArchiveStore,
    sector_map: SectorMap | None = None,
    rules_path: Path | None = None,
    max_days: int = 30,
    max_events_per_sector: int = 40,
) -> dict[str, Any]:
    """Generate standalone zero-CDN interactive HTML sentiment dashboard in views/ and docs/."""
    smap = sector_map or SectorMap.load()
    all_dates = sorted(store.list_dates("l0"), reverse=True)[:max_days]

    snapshots_by_date: dict[str, dict[str, Any]] = {}
    rules_version = "sentiment-v1"

    for date_str in all_dates:
        l0_events = list(store.iter_l0(date_from=date_str, date_to=date_str))
        l1_by_id: dict[str, L1Fact] = {
            f.event_id: f for f in store.iter_l1(date_from=date_str, date_to=date_str)
        }
        day_pairs = [(ev, l1_by_id.get(ev.event_id)) for ev in l0_events]
        win_map: dict[str, Any] = {}
        for win in ("full", "morning", "evening"):
            win_pairs = _filter_pairs_by_window(day_pairs, win)
            snap = compute_market_sentiment(
                pairs=win_pairs,
                date_str=date_str,
                window=win,
                rules_path=rules_path,
                sector_map=smap,
            )
            rules_version = snap.rules_version
            win_map[win] = snap.to_dict(max_events_per_sector=max_events_per_sector)
        snapshots_by_date[date_str] = win_map

    generated_at = now_utc8_iso()
    payload = {
        "generated_at": generated_at,
        "rules_version": rules_version,
        "dates": all_dates,
        "snapshots": snapshots_by_date,
    }
    json_blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html_content = _DASHBOARD_HTML_TEMPLATE.replace("__EVENT_RADAR_DATA__", json_blob)

    store.guard.assert_clean(html_content, context="dashboard_html")

    views_html_path = store.data_dir / "views" / "dashboard.html"
    docs_html_path = store.data_dir / "docs" / "index.html"
    nojekyll_path = store.data_dir / "docs" / ".nojekyll"

    for target in (views_html_path, docs_html_path):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(html_content, encoding="utf-8")
    nojekyll_path.write_text("", encoding="utf-8")

    return {
        "dates_included": len(all_dates),
        "views_dashboard": str(views_html_path),
        "pages_index": str(docs_html_path),
        "bytes": len(html_content.encode("utf-8")),
    }
