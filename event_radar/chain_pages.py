"""Zero-LLM Industry Chain Directory & Dedicated Chain Explainer Sub-Pages Generator.

Derives standalone zero-CDN HTML pages strictly from immutable L0/L1/L2 archives
and declarative `rules/tracker_*.toml` chain definitions:
- `views/chains.html` & `docs/chains.html`: Category-grouped industry chain catalog
- `views/chains/<chain_id>.html` & `docs/chains/<chain_id>.html`: Dedicated deep-dive
  sub-page introducing a specific industry chain (overview, value-chain flow, live
  benchmark strip, core bottlenecks & drivers, interactive PIT node map, stage-by-stage
  encyclopedia cards, master impact table, and event stream).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from event_radar.models import now_utc8_iso
from event_radar.storage import JsonlArchiveStore

# Preferred display order inside the Chain Catalog & drill-down panels
_CATEGORY_ORDER = {"tech_ai": 0, "energy_materials": 1, "new_energy_mfg": 2}
_CHAIN_DISPLAY_ORDER = {
    "nvidia_ai_chain": 0,
    "ai_tech_chain": 1,
    "crude_oil_plastics": 2,
    "metals_gold_chain": 3,
    "new_energy_ev_chain": 4,
}


def build_chain_catalog_meta(chains: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build lightweight serializable summary metadata for all chains (used for cross-page links)."""
    ordered = sorted(
        chains,
        key=lambda c: (
            _CATEGORY_ORDER.get(str(c.get("category_id", "")), 99),
            _CHAIN_DISPLAY_ORDER.get(str(c.get("id", "")), 99),
            str(c.get("id", "")),
        ),
    )
    items: list[dict[str, Any]] = []
    for c in ordered:
        cid = str(c["id"])
        nodes = list(c.get("nodes", []))
        events = list(c.get("events", []))
        macro_events = [e for e in events if not e.get("is_company_routine")]

        active_node_ids: set[str] = set()
        for ev in macro_events:
            active_node_ids.update(ev.get("matched_nodes", []))

        # Deduplicated live quotes across nodes for card strip
        quotes_strip: list[dict[str, Any]] = []
        seen_qkeys: set[str] = set()
        for n in nodes:
            lq = n.get("live_quote")
            if isinstance(lq, dict) and lq.get("price") is not None:
                qk = str(lq.get("key") or lq.get("label") or "")
                if qk and qk not in seen_qkeys:
                    seen_qkeys.add(qk)
                    quotes_strip.append(lq)

        top_events = sorted(
            macro_events,
            key=lambda e: (-float(e.get("impact_weight", 0.0)), e.get("captured_at", "")),
        )[:3]
        intro = c.get("intro") if isinstance(c.get("intro"), dict) else {}

        items.append(
            {
                "id": cid,
                "icon": str(c.get("icon", "🧬")),
                "name": str(c.get("name", cid)),
                "short_name": str(c.get("short_name", cid)),
                "category_id": str(c.get("category_id", "general")),
                "category": str(c.get("category", c.get("commodity_group", "专题产业链"))),
                "category_icon": str(c.get("category_icon", "🧬")),
                "featured_anchor": str(c.get("featured_anchor", "")),
                "parent_macro_nodes": list(c.get("parent_macro_nodes", [])),
                "parent_sectors": list(c.get("parent_sectors", [])),
                "subtitle": str(c.get("subtitle", "")),
                "tagline": str(intro.get("tagline", "")),
                "summary": str(intro.get("summary", c.get("subtitle", ""))),
                "value_chain_flow": str(intro.get("value_chain_flow", "")),
                "nodes_count": len(nodes),
                "active_nodes_count": len(active_node_ids),
                "macro_events_count": len(macro_events),
                "total_events_count": len(events),
                "page_href": f"./chains/{cid}.html",
                "tracker_href": f"./tracker.html?view={cid}",
                "quotes": quotes_strip[:6],
                "top_events": [
                    {
                        "summary": str(e.get("summary", "")),
                        "captured_at": str(e.get("captured_at", "")),
                        "polarity": str(e.get("polarity", "neutral")),
                        "source": str(e.get("source", "")),
                        "url": str(e.get("url", "")),
                    }
                    for e in top_events
                ],
            }
        )
    return items


_CHAINS_INDEX_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>Event Radar · 行业产业链专题库</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><text y='24' font-size='24'>🧬</text></svg>" />
  <style>
    :root {
      --bg: #faf8f3;
      --paper: #f3efe6;
      --card: #ffffff;
      --border: #e6dfd3;
      --border-strong: #d4cab9;
      --text: #1a1d21;
      --text-2: #474d56;
      --muted: #7c7a74;
      --accent: #b85d3b;
      --accent-2: #2563eb;
      --accent-soft: rgba(184, 93, 59, 0.11);
      --blue-soft: rgba(37, 99, 235, 0.10);
      --bull: #2a9d56;
      --bull-soft: rgba(42, 157, 86, 0.13);
      --bear: #d6453d;
      --bear-soft: rgba(214, 69, 61, 0.13);
      --warn: #c98a1c;
      --warn-soft: rgba(201, 138, 28, 0.14);
      --shadow-sm: 0 2px 8px rgba(32, 26, 18, 0.05);
      --shadow-md: 0 12px 32px rgba(32, 26, 18, 0.09);
      --serif: "Songti SC", "Noto Serif SC", Georgia, "Times New Roman", serif;
      --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }
    :root[data-theme="dark"] {
      --bg: #0e1218;
      --paper: #141a23;
      --card: #18202c;
      --border: #263143;
      --border-strong: #374761;
      --text: #f3f5f8;
      --text-2: #c5cedb;
      --muted: #8b96a8;
      --accent: #e07a52;
      --accent-2: #60a5fa;
      --accent-soft: rgba(224, 122, 82, 0.16);
      --blue-soft: rgba(96, 165, 250, 0.16);
      --bull: #4ade80;
      --bull-soft: rgba(74, 222, 128, 0.15);
      --bear: #f87171;
      --bear-soft: rgba(248, 113, 113, 0.15);
      --warn: #fbbf24;
      --warn-soft: rgba(251, 191, 36, 0.16);
      --shadow-sm: 0 2px 10px rgba(0, 0, 0, 0.28);
      --shadow-md: 0 14px 36px rgba(0, 0, 0, 0.48);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; background: var(--bg); color: var(--text);
      font-family: var(--sans); font-size: 14px; line-height: 1.55;
      -webkit-font-smoothing: antialiased;
    }
    .page { max-width: 1320px; margin: 0 auto; padding: 16px 18px 68px; display: flex; flex-direction: column; gap: 20px; }
    .topbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .brand { display: flex; align-items: center; gap: 9px; font-weight: 800; font-size: 16px; }
    .brand-mark {
      width: 28px; height: 28px; border-radius: 9px; display: inline-flex; align-items: center; justify-content: center;
      background: var(--text); color: var(--bg); font-size: 14px;
    }
    .grp { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    .nav-btn, a.nav-btn {
      display: inline-flex; align-items: center; gap: 5px;
      padding: 6px 13px; border-radius: 999px; font-size: 12.5px; font-weight: 600;
      border: 1px solid var(--border); background: var(--card); color: var(--text-2);
      text-decoration: none; cursor: pointer; transition: all 0.14s ease; box-shadow: var(--shadow-sm);
    }
    .nav-btn:hover, a.nav-btn:hover { border-color: var(--accent); color: var(--text); }
    .nav-btn.primary, span.nav-btn.primary { background: var(--text); color: var(--bg); border-color: var(--text); }
    .mono { font-family: var(--mono); font-variant-numeric: tabular-nums; }
    .muted { color: var(--muted); }

    .hero { text-align: center; display: flex; flex-direction: column; align-items: center; gap: 8px; padding: 8px 0 4px; }
    .hero h1 { margin: 0; font-family: var(--serif); font-size: clamp(24px, 3.2vw, 35px); font-weight: 800; letter-spacing: -0.02em; }
    .hero h1 .accent { color: var(--accent); }
    .hero p { margin: 0; max-width: 760px; color: var(--text-2); font-size: 13.5px; }

    .filter-bar {
      background: var(--card); border: 1px solid var(--border); border-radius: 16px;
      padding: 12px 16px; box-shadow: var(--shadow-sm);
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
    }
    .cat-pills { display: flex; flex-wrap: wrap; gap: 7px; }
    .cat-pill {
      padding: 6px 14px; border-radius: 999px; border: 1px solid var(--border);
      background: var(--paper); color: var(--text-2); font-size: 12.5px; font-weight: 600; cursor: pointer;
    }
    .cat-pill:hover { border-color: var(--accent); color: var(--text); }
    .cat-pill.active { background: var(--text); color: var(--bg); border-color: var(--text); }
    .search-in {
      width: 260px; max-width: 100%; padding: 7px 14px; border-radius: 999px;
      border: 1px solid var(--border); background: var(--paper); color: var(--text); font-size: 13px; outline: none;
    }
    .search-in:focus { border-color: var(--accent); background: var(--card); }

    .cat-section { display: flex; flex-direction: column; gap: 12px; }
    .cat-head { display: flex; align-items: baseline; justify-content: space-between; gap: 10px; padding-bottom: 6px; border-bottom: 1px solid var(--border); }
    .cat-head h2 { margin: 0; font-size: 17px; font-weight: 800; display: flex; align-items: center; gap: 8px; }
    .cards-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }
    @media (max-width: 900px) { .cards-grid { grid-template-columns: 1fr; } }

    .chain-card {
      background: var(--card); border: 1px solid var(--border); border-radius: 18px;
      padding: 18px 20px; box-shadow: var(--shadow-sm);
      display: flex; flex-direction: column; gap: 12px;
      transition: transform 0.16s ease, border-color 0.16s ease, box-shadow 0.16s ease;
    }
    .chain-card:hover { transform: translateY(-2px); border-color: var(--accent); box-shadow: var(--shadow-md); }
    .cc-top { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
    .cc-title { margin: 0; font-size: 17px; font-weight: 800; display: flex; align-items: center; gap: 7px; }
    .cc-tagline { font-size: 13px; font-weight: 600; color: var(--accent); margin-top: 3px; }
    .cc-summary { font-size: 13px; color: var(--text-2); line-height: 1.6; }
    .cc-flow {
      padding: 8px 11px; border-radius: 10px; background: var(--paper); border: 1px solid var(--border);
      font-size: 12px; color: var(--text-2); line-height: 1.5;
    }
    .badge {
      display: inline-flex; align-items: center; gap: 4px; padding: 3px 9px; border-radius: 999px;
      font-size: 11.5px; font-weight: 600; background: var(--paper); color: var(--text-2); border: 1px solid var(--border);
    }
    .badge.warm { background: var(--accent-soft); color: var(--accent); border-color: transparent; }
    .badge.bull { background: var(--bull-soft); color: var(--bull); border-color: transparent; }
    .badge.bear { background: var(--bear-soft); color: var(--bear); border-color: transparent; }

    .quotes-row { display: flex; flex-wrap: wrap; gap: 6px; }
    .q-chip {
      display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; border-radius: 9px;
      background: var(--paper); border: 1px solid var(--border); font-size: 11.5px;
    }
    .q-up { color: var(--bull); font-weight: 700; }
    .q-dn { color: var(--bear); font-weight: 700; }

    .ev-mini {
      padding: 7px 10px; border-radius: 10px; background: var(--paper); border-left: 3px solid var(--border-strong);
      font-size: 12.5px; color: var(--text-2); display: flex; flex-direction: column; gap: 2px;
    }
    .ev-mini a { color: var(--text); text-decoration: none; font-weight: 600; }
    .ev-mini a:hover { color: var(--accent); text-decoration: underline; }
    .cc-actions { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding-top: 8px; border-top: 1px solid var(--border); margin-top: auto; }
    .cta-btn {
      display: inline-flex; align-items: center; gap: 6px; padding: 8px 16px; border-radius: 999px;
      background: var(--text); color: var(--bg); text-decoration: none; font-size: 12.5px; font-weight: 700;
      transition: opacity 0.14s ease;
    }
    .cta-btn:hover { opacity: 0.88; }
    .footer { text-align: center; font-size: 12px; color: var(--muted); padding-top: 12px; }
  </style>
</head>
<body>
  <div class="page">
    <header class="topbar">
      <div class="brand">
        <span class="brand-mark">🧬</span>
        <span>Event Radar · 产业链手册</span>
      </div>
      <div class="grp">
        <a class="nav-btn" href="./index.html">🧭 双市场总览</a>
        <a class="nav-btn" href="./tracker.html">🌍 世界宏观星图</a>
        <span class="nav-btn primary">🧬 深度产业链库</span>
        <button class="nav-btn" type="button" onclick="toggleTheme()" title="切换浅色 / 深色">🌓</button>
      </div>
    </header>

    <section class="hero">
      <h1>按行业大类，<span class="accent">拆解每一条核心产业链。</span></h1>
      <p>每条特定产业链拥有独立深度介绍专页：完整呈现上中下游价值链、核心瓶颈与跟踪驱动、海内外与 A 股映射百科、实时基准行情，以及基于严格 PIT 不可变归档的交互式传导星图。</p>
      <div id="hero-meta" class="muted mono" style="font-size:12px;"></div>
    </section>

    <section class="filter-bar">
      <div id="cat-pills" class="cat-pills"></div>
      <input id="q-search" class="search-in" type="search" placeholder="🔍 搜索产业链（如 英伟达 / 黄金 / 塑胶 / 固态电池）..." oninput="renderCatalog()" />
    </section>

    <div id="catalog-root" style="display:flex;flex-direction:column;gap:24px;"></div>

    <div class="footer">Event Radar · 零外部 CDN · 纯规则声明式 `rules/tracker_*.toml` 自动派生 · 行业百科参考不构成个股投资建议</div>
  </div>

  <script>
    const CATALOG = __CHAINS_CATALOG_DATA__;
    let activeCat = "all";

    const esc = s => String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;");
    const safeUrl = u => { const s = String(u || "").trim(); return (s.startsWith("http://") || s.startsWith("https://")) ? s : "#"; };

    function fmtQuoteChip(q) {
      const pct = q.change_pct;
      const pctHtml = pct != null
        ? `<span class="mono ${pct >= 0 ? "q-up" : "q-dn"}">${pct >= 0 ? "+" : ""}${pct}%</span>`
        : "";
      return `<span class="q-chip"><span>${esc(q.label)}</span><strong class="mono">${esc(q.price)}</strong>${pctHtml}</span>`;
    }

    function renderPills() {
      const cats = [];
      const seen = new Set();
      for (const c of CATALOG.chains) {
        if (!seen.has(c.category_id)) {
          seen.add(c.category_id);
          cats.push({ id: c.category_id, name: c.category, icon: c.category_icon });
        }
      }
      const el = document.getElementById("cat-pills");
      el.innerHTML = [
        `<button type="button" class="cat-pill ${activeCat === "all" ? "active" : ""}" onclick="setCat('all')">全部专题 (${CATALOG.chains.length})</button>`,
        ...cats.map(cat => {
          const cnt = CATALOG.chains.filter(x => x.category_id === cat.id).length;
          return `<button type="button" class="cat-pill ${activeCat === cat.id ? "active" : ""}" onclick="setCat('${esc(cat.id)}')">${esc(cat.icon)} ${esc(cat.name)} (${cnt})</button>`;
        })
      ].join("");
    }

    function setCat(cid) {
      activeCat = cid;
      renderPills();
      renderCatalog();
    }

    function renderCatalog() {
      const q = (document.getElementById("q-search").value || "").trim().toLowerCase();
      const filtered = CATALOG.chains.filter(c => {
        if (activeCat !== "all" && c.category_id !== activeCat) return false;
        if (!q) return true;
        const hay = `${c.name} ${c.short_name} ${c.category} ${c.featured_anchor} ${c.tagline} ${c.summary} ${c.value_chain_flow} ${(c.parent_sectors || []).join(" ")}`.toLowerCase();
        return hay.includes(q);
      });

      const root = document.getElementById("catalog-root");
      if (!filtered.length) {
        root.innerHTML = `<div style="text-align:center;padding:40px;color:var(--muted);">未找到匹配的特定产业链，请更换关键词。</div>`;
        return;
      }

      const groups = [];
      const byCat = {};
      for (const c of filtered) {
        if (!byCat[c.category_id]) {
          byCat[c.category_id] = { id: c.category_id, name: c.category, icon: c.category_icon, items: [] };
          groups.push(byCat[c.category_id]);
        }
        byCat[c.category_id].items.push(c);
      }

      root.innerHTML = groups.map(g => `
        <section class="cat-section">
          <div class="cat-head">
            <h2><span>${esc(g.icon)}</span><span>${esc(g.name)}</span></h2>
            <span class="muted" style="font-size:12.5px;">共 ${g.items.length} 条专属产业链子页面</span>
          </div>
          <div class="cards-grid">
            ${g.items.map(c => `
              <article class="chain-card">
                <div class="cc-top">
                  <div>
                    <h3 class="cc-title"><span>${esc(c.icon)}</span><span>${esc(c.short_name)}</span></h3>
                    ${c.tagline ? `<div class="cc-tagline">${esc(c.tagline)}</div>` : ""}
                  </div>
                  ${c.featured_anchor ? `<span class="badge warm">${esc(c.featured_anchor)}</span>` : ""}
                </div>
                <div class="cc-summary">${esc(c.summary)}</div>
                ${c.value_chain_flow ? `<div class="cc-flow"><strong>价值链路：</strong>${esc(c.value_chain_flow)}</div>` : ""}
                <div class="grp" style="gap:6px;">
                  ${(c.parent_sectors || []).map(s => `<span class="badge">${esc(s)}</span>`).join("")}
                  <span class="badge bull">活跃环节 ${c.active_nodes_count}/${c.nodes_count}</span>
                  <span class="badge">核心催化 ${c.macro_events_count} 条</span>
                </div>
                ${c.quotes && c.quotes.length ? `<div class="quotes-row">${c.quotes.slice(0, 4).map(fmtQuoteChip).join("")}</div>` : ""}
                ${c.top_events && c.top_events.length ? `
                  <div style="display:flex;flex-direction:column;gap:6px;">
                    ${c.top_events.slice(0, 2).map(ev => `
                      <div class="ev-mini">
                        <a href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${esc(ev.summary)}</a>
                        <span class="muted mono" style="font-size:11px;">${esc(ev.captured_at.slice(5, 16).replace("T"," "))} · ${esc(ev.source)}</span>
                      </div>
                    `).join("")}
                  </div>
                ` : ""}
                <div class="cc-actions">
                  <a class="cta-btn" href="${esc(c.page_href)}">📖 进入产业链深度介绍页 →</a>
                  <a class="nav-btn" href="${esc(c.tracker_href)}" style="padding:5px 11px;font-size:12px;">🧭 宏观星图视图</a>
                </div>
              </article>
            `).join("")}
          </div>
        </section>
      `).join("");
    }

    function toggleTheme() {
      const cur = document.documentElement.getAttribute("data-theme");
      const next = cur === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("er_tracker_theme", next); localStorage.setItem("event_radar_theme", next); } catch (_) {}
    }

    try {
      const saved = localStorage.getItem("event_radar_theme") || localStorage.getItem("er_tracker_theme");
      if (saved === "light" || saved === "dark") document.documentElement.setAttribute("data-theme", saved);
    } catch (_) {}

    document.getElementById("hero-meta").textContent = `已内置 ${CATALOG.chains.length} 条细分产业链专题页 · 实时行情 ${CATALOG.quotes_count || 0} 项 · 更新于 ${CATALOG.generated_at.slice(0, 16).replace("T"," ")} (UTC+8)`;
    renderPills();
    renderCatalog();
  </script>
</body>
</html>
"""


_CHAIN_SUBPAGE_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>Event Radar · __CHAIN_PAGE_TITLE__</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><text y='24' font-size='24'>🧬</text></svg>" />
  <style>
    :root {
      --bg: #faf8f3;
      --paper: #f3efe6;
      --card: #ffffff;
      --card-glass: rgba(255, 255, 255, 0.96);
      --border: #e6dfd3;
      --border-strong: #d4cab9;
      --text: #1a1d21;
      --text-2: #474d56;
      --muted: #7c7a74;
      --accent: #b85d3b;
      --accent-2: #2563eb;
      --accent-soft: rgba(184, 93, 59, 0.11);
      --blue-soft: rgba(37, 99, 235, 0.10);
      --bull: #2a9d56;
      --bull-soft: rgba(42, 157, 86, 0.13);
      --bear: #d6453d;
      --bear-soft: rgba(214, 69, 61, 0.13);
      --warn: #c98a1c;
      --warn-soft: rgba(201, 138, 28, 0.14);
      --orb-anchor: #1f2937;
      --orb-quiet: #c0b9ad;
      --orb-ring: #ffffff;
      --dot-color: rgba(168, 154, 134, 0.28);
      --edge-idle: rgba(140, 131, 118, 0.20);
      --edge-active: rgba(42, 157, 86, 0.45);
      --edge-up: #d97706;
      --edge-down: #2a9d56;
      --pill-bg: #ffffff;
      --pill-border: rgba(26, 29, 33, 0.08);
      --shadow-sm: 0 2px 8px rgba(32, 26, 18, 0.05);
      --shadow-md: 0 12px 32px rgba(32, 26, 18, 0.10);
      --serif: "Songti SC", "Noto Serif SC", Georgia, "Times New Roman", serif;
      --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }
    :root[data-theme="dark"] {
      --bg: #0e1218;
      --paper: #141a23;
      --card: #18202c;
      --card-glass: rgba(24, 32, 44, 0.96);
      --border: #263143;
      --border-strong: #374761;
      --text: #f3f5f8;
      --text-2: #c5cedb;
      --muted: #8b96a8;
      --accent: #e07a52;
      --accent-2: #60a5fa;
      --accent-soft: rgba(224, 122, 82, 0.16);
      --blue-soft: rgba(96, 165, 250, 0.16);
      --bull: #4ade80;
      --bull-soft: rgba(74, 222, 128, 0.15);
      --bear: #f87171;
      --bear-soft: rgba(248, 113, 113, 0.15);
      --warn: #fbbf24;
      --warn-soft: rgba(251, 191, 36, 0.16);
      --orb-anchor: #3b82f6;
      --orb-quiet: #4e5d73;
      --orb-ring: #18202c;
      --dot-color: rgba(148, 163, 184, 0.16);
      --edge-idle: rgba(148, 163, 184, 0.16);
      --edge-active: rgba(74, 222, 128, 0.44);
      --edge-up: #fbbf24;
      --edge-down: #4ade80;
      --pill-bg: #1c2533;
      --pill-border: rgba(148, 163, 184, 0.18);
      --shadow-sm: 0 2px 10px rgba(0, 0, 0, 0.28);
      --shadow-md: 0 14px 36px rgba(0, 0, 0, 0.48);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; background: var(--bg); color: var(--text);
      font-family: var(--sans); font-size: 14px; line-height: 1.55;
      -webkit-font-smoothing: antialiased;
    }
    .page { max-width: 1400px; margin: 0 auto; padding: 14px 18px 68px; display: flex; flex-direction: column; gap: 18px; }
    .row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .grp { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    .mono { font-family: var(--mono); font-variant-numeric: tabular-nums; }
    .muted { color: var(--muted); }

    .topbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .brand { display: flex; align-items: center; gap: 9px; font-weight: 800; font-size: 15.5px; }
    .brand-mark {
      width: 28px; height: 28px; border-radius: 9px; display: inline-flex; align-items: center; justify-content: center;
      background: var(--text); color: var(--bg); font-size: 14px;
    }
    .nav-btn, a.nav-btn {
      display: inline-flex; align-items: center; gap: 5px;
      padding: 6px 13px; border-radius: 999px; font-size: 12.5px; font-weight: 600;
      border: 1px solid var(--border); background: var(--card); color: var(--text-2);
      text-decoration: none; cursor: pointer; transition: all 0.14s ease; box-shadow: var(--shadow-sm);
    }
    .nav-btn:hover, a.nav-btn:hover { border-color: var(--accent); color: var(--text); }
    .nav-btn.primary, span.nav-btn.primary { background: var(--text); color: var(--bg); border-color: var(--text); }
    .nav-btn.on { background: var(--accent-soft); color: var(--accent); border-color: var(--accent); }

    .subnav {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
      padding: 8px 14px; border-radius: 13px; background: var(--card); border: 1px solid var(--border); font-size: 12.5px;
    }
    .crumb a { color: var(--accent); text-decoration: none; font-weight: 600; }
    .crumb a:hover { text-decoration: underline; }
    .sib-pill {
      display: inline-flex; align-items: center; gap: 5px; padding: 4px 11px; border-radius: 999px;
      border: 1px solid var(--border); background: var(--paper); color: var(--text-2);
      text-decoration: none; font-size: 12px; font-weight: 600;
    }
    .sib-pill:hover { border-color: var(--accent); color: var(--text); }
    .sib-pill.active { background: var(--text); color: var(--bg); border-color: var(--text); }

    .section-card {
      background: var(--card); border: 1px solid var(--border); border-radius: 18px;
      padding: 18px 20px; box-shadow: var(--shadow-sm);
    }
    h1.chain-h1 { margin: 0; font-family: var(--serif); font-size: clamp(22px, 2.8vw, 31px); font-weight: 800; line-height: 1.25; }
    h2 { margin: 0; font-size: 16px; font-weight: 800; }
    .sub { font-size: 12.5px; color: var(--muted); margin-top: 2px; }
    .badge {
      display: inline-flex; align-items: center; gap: 4px; padding: 3px 9px; border-radius: 999px;
      font-size: 11.5px; font-weight: 600; background: var(--paper); color: var(--text-2); white-space: nowrap;
    }
    .badge.bull { background: var(--bull-soft); color: var(--bull); }
    .badge.bear { background: var(--bear-soft); color: var(--bear); }
    .badge.warn { background: var(--warn-soft); color: var(--warn); }
    .badge.info { background: var(--blue-soft); color: var(--accent-2); }
    .badge.warm { background: var(--accent-soft); color: var(--accent); }

    /* Intro Guide & Live Market Strip */
    .flow-steps { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 12px; }
    .flow-step {
      padding: 6px 12px; border-radius: 10px; background: var(--paper); border: 1px solid var(--border);
      font-size: 12.5px; font-weight: 600; color: var(--text);
    }
    .flow-arrow { color: var(--accent); font-weight: 800; font-size: 13px; }
    .quotes-strip {
      display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; padding-top: 14px; border-top: 1px solid var(--border);
    }
    .q-tile {
      display: flex; flex-direction: column; gap: 2px; min-width: 138px;
      padding: 8px 12px; border-radius: 12px; background: var(--paper); border: 1px solid var(--border);
    }
    .q-tile-name { font-size: 11.5px; color: var(--muted); font-weight: 600; }
    .q-tile-val { font-size: 14.5px; font-weight: 800; display: flex; align-items: baseline; gap: 6px; }
    .q-up { color: var(--bull); }
    .q-dn { color: var(--bear); }

    .guide-grid { display: grid; grid-template-columns: 1fr 1.15fr; gap: 16px; margin-top: 16px; }
    @media (max-width: 900px) { .guide-grid { grid-template-columns: 1fr; } }
    .guide-box {
      background: var(--paper); border: 1px solid var(--border); border-radius: 14px;
      padding: 14px 16px; display: flex; flex-direction: column; gap: 9px;
    }
    .guide-list { margin: 0; padding-left: 18px; display: flex; flex-direction: column; gap: 7px; font-size: 13px; color: var(--text-2); }
    .driver-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
    @media (max-width: 640px) { .driver-grid { grid-template-columns: 1fr; } }
    .driver-card {
      background: var(--card); border: 1px solid var(--border); border-radius: 11px;
      padding: 10px 12px; display: flex; flex-direction: column; gap: 4px;
    }
    .driver-card strong { font-size: 13px; }
    .driver-card p { margin: 0; font-size: 12px; color: var(--text-2); line-height: 1.5; }
    .driver-watch { font-size: 11.5px; color: var(--accent); font-weight: 600; margin-top: auto; padding-top: 3px; }

    /* Process Routes Compare (if present, e.g., Crude Oil 4 routes) */
    .pr-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; margin-top: 12px; }
    @media (max-width: 1050px) { .pr-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    @media (max-width: 620px) { .pr-grid { grid-template-columns: 1fr; } }
    .pr-card { background: var(--paper); border: 1px solid var(--border); border-radius: 12px; padding: 12px; display: flex; flex-direction: column; gap: 5px; font-size: 12px; color: var(--text-2); }

    /* Timeline & Interactive SVG Map */
    .tl-bar {
      background: var(--card); border: 1px solid var(--border); border-radius: 16px;
      padding: 10px 16px; box-shadow: var(--shadow-sm); display: flex; flex-direction: column; gap: 8px;
    }
    .seg { display: inline-flex; padding: 3px; border-radius: 999px; background: var(--paper); border: 1px solid var(--border); gap: 2px; }
    .seg button { border: 0; background: transparent; color: var(--muted); padding: 4px 11px; border-radius: 999px; font-size: 12px; font-weight: 600; cursor: pointer; }
    .seg button.active { background: var(--card); color: var(--text); box-shadow: 0 1px 3px rgba(0,0,0,0.08); }
    .tl-dots { display: flex; align-items: center; gap: 6px; overflow-x: auto; flex: 1 1 240px; }
    .tl-pill { padding: 4px 11px; border-radius: 999px; border: 1px solid var(--border); background: var(--paper); color: var(--text-2); font-size: 12px; font-weight: 600; cursor: pointer; white-space: nowrap; }
    .tl-pill.in-win { background: var(--accent-soft); border-color: transparent; color: var(--accent); }
    .tl-pill.active { background: var(--text); color: var(--bg); border-color: var(--text); }
    .tl-slider-wrap { display: flex; align-items: center; gap: 10px; }
    .tl-slider-wrap input[type="range"] { flex: 1; accent-color: var(--accent); cursor: pointer; height: 4px; }

    .map-shell {
      position: relative; background: var(--bg); border: 1px solid var(--border); border-radius: 20px;
      box-shadow: var(--shadow-md); overflow: hidden; height: clamp(500px, 66vh, 660px);
      user-select: none; touch-action: none;
    }
    #node-map { width: 100%; height: 100%; display: block; cursor: grab; }
    #node-map.panning { cursor: grabbing; }
    .hud-tl { position: absolute; top: 12px; left: 14px; z-index: 5; display: flex; flex-wrap: wrap; gap: 6px; pointer-events: none; }
    .hud-pill { pointer-events: auto; display: inline-flex; align-items: center; gap: 7px; padding: 5px 11px; border-radius: 999px; background: var(--card-glass); border: 1px solid var(--border); font-size: 12px; color: var(--text-2); box-shadow: var(--shadow-sm); }
    .legend-dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
    .hud-tr { position: absolute; top: 12px; right: 14px; z-index: 6; display: flex; align-items: center; gap: 7px; }
    .map-search { width: 195px; padding: 6px 12px; border-radius: 999px; border: 1px solid var(--border); background: var(--card-glass); color: var(--text); font-size: 12.5px; outline: none; }
    .zoom-grp { display: inline-flex; padding: 3px; border-radius: 999px; background: var(--card-glass); border: 1px solid var(--border); gap: 2px; }
    .zoom-btn { width: 27px; height: 27px; border-radius: 50%; border: 0; background: transparent; color: var(--text-2); font-size: 14px; font-weight: 700; cursor: pointer; }
    .zoom-btn:hover { background: var(--paper); color: var(--text); }
    .route-dock-wrap { position: absolute; bottom: 14px; left: 14px; right: 14px; z-index: 6; display: flex; justify-content: center; pointer-events: none; }
    .route-dock { pointer-events: auto; display: flex; align-items: center; gap: 6px; padding: 5px 8px; border-radius: 999px; background: var(--card-glass); border: 1px solid var(--border); box-shadow: var(--shadow-md); overflow-x: auto; max-width: 100%; }
    .r-pill { padding: 5px 12px; border-radius: 999px; font-size: 12px; font-weight: 600; border: 1px solid transparent; background: transparent; color: var(--text-2); cursor: pointer; white-space: nowrap; }
    .r-pill:hover { background: var(--paper); color: var(--text); }
    .r-pill.active { background: var(--text); color: var(--bg); }

    .hover-card {
      position: absolute; z-index: 40; width: 332px; max-width: calc(100% - 28px);
      background: var(--card); border: 1px solid var(--border-strong); border-radius: 14px;
      padding: 12px 14px; box-shadow: 0 18px 42px rgba(26, 22, 16, 0.16); pointer-events: none;
      display: flex; flex-direction: column; gap: 7px; visibility: hidden; opacity: 0;
    }
    .hover-card.show { visibility: visible; opacity: 1; }
    .hc-price { padding: 6px 9px; border-radius: 9px; background: var(--paper); border: 1px solid var(--border); font-size: 12px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px; }
    .hc-ev { font-size: 12px; color: var(--text-2); line-height: 1.45; padding-left: 8px; border-left: 2px solid var(--border-strong); }

    @keyframes dashflow { to { stroke-dashoffset: -28; } }
    @keyframes orbPulse { 0%, 100% { transform: scale(1); opacity: 0.28; } 50% { transform: scale(1.42); opacity: 0.07; } }
    .edge-path { fill: none; stroke-linecap: round; transition: opacity 0.2s ease, stroke-width 0.2s ease; }
    .edge-path.animated { animation: dashflow 1.8s linear infinite; }
    .edge-path.dimmed { opacity: 0.05 !important; }
    .edge-rel-g { pointer-events: none; transition: opacity 0.16s ease; }
    .node-g { cursor: pointer; transition: opacity 0.2s ease; }
    .node-g.dimmed { opacity: 0.18; }
    .node-g.ghost { opacity: 0.14; }
    .node-g.hidden-quiet { display: none; }
    .node-g .pulse-ring { transform-box: fill-box; transform-origin: center; animation: orbPulse 2.8s ease-in-out infinite; }
    .node-g:hover .orb-rim { stroke: var(--accent); stroke-width: 2; }
    .node-g.selected .orb-rim { stroke: var(--text); stroke-width: 2.2; }

    .inspector {
      position: absolute; top: 54px; right: 14px; bottom: 64px; width: 400px; max-width: calc(100% - 28px);
      z-index: 16; background: var(--card-glass); border: 1px solid var(--border-strong); border-radius: 16px;
      box-shadow: var(--shadow-md); display: flex; flex-direction: column; overflow: hidden;
      transform: translateX(440px); opacity: 0; pointer-events: none; transition: transform 0.22s ease, opacity 0.18s ease;
    }
    .inspector.open { transform: translateX(0); opacity: 1; pointer-events: auto; }
    .insp-head { padding: 13px 15px 10px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; gap: 8px; }
    .insp-body { flex: 1; overflow-y: auto; padding: 13px 15px 16px; display: flex; flex-direction: column; gap: 12px; }
    .insp-close { width: 27px; height: 27px; border-radius: 50%; border: 1px solid var(--border); background: var(--paper); color: var(--text-2); cursor: pointer; }
    .insp-sec-title { font-size: 11.5px; font-weight: 700; color: var(--muted); margin-bottom: 5px; }
    .jump-chips { display: flex; flex-wrap: wrap; gap: 5px; }
    .jump-chip { padding: 4px 10px; border-radius: 999px; border: 1px solid var(--border); background: var(--paper); color: var(--text); font-size: 11.5px; font-weight: 600; cursor: pointer; }
    .jump-chip:hover { border-color: var(--accent); background: var(--accent-soft); }

    /* Stage-by-Stage Encyclopedia Handbook */
    .stage-tabs { display: flex; flex-wrap: wrap; gap: 7px; margin-top: 12px; }
    .stage-tab {
      display: inline-flex; align-items: center; gap: 6px; padding: 5px 13px; border-radius: 999px;
      border: 1px solid var(--border); background: var(--paper); color: var(--text-2); font-size: 12px; font-weight: 600; cursor: pointer;
    }
    .stage-tab.active { background: var(--text); color: var(--bg); border-color: var(--text); }
    .stage-block { margin-top: 16px; display: flex; flex-direction: column; gap: 10px; }
    .stage-block-head { display: flex; align-items: center; gap: 9px; padding-bottom: 6px; border-bottom: 1px dashed var(--border-strong); }
    .stage-dot { width: 10px; height: 10px; border-radius: 50%; flex-shrink: 0; }
    .ency-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
    @media (max-width: 900px) { .ency-grid { grid-template-columns: 1fr; } }
    .ency-card {
      background: var(--paper); border: 1px solid var(--border); border-radius: 14px;
      padding: 14px 16px; display: flex; flex-direction: column; gap: 9px;
      transition: border-color 0.14s ease;
    }
    .ency-card:hover { border-color: var(--accent); }
    .ency-kv { font-size: 12.5px; color: var(--text-2); line-height: 1.5; }
    .ency-kv strong { color: var(--text); }
    .player-chips { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 3px; }
    .p-chip { padding: 2px 8px; border-radius: 6px; background: var(--card); border: 1px solid var(--border); font-size: 11.5px; color: var(--text-2); }
    .co-table { width: 100%; border-collapse: collapse; font-size: 12px; }
    .co-table td { padding: 3px 6px; border-bottom: 1px dashed var(--border); vertical-align: top; }
    .co-table td.code { font-family: var(--mono); color: var(--accent); white-space: nowrap; }
    .conf-tag { font-size: 10.5px; padding: 0 5px; border-radius: 4px; border: 1px solid var(--border); margin-left: 3px; }
    .conf-tag.official { color: var(--bull); border-color: var(--bull); }
    .conf-tag.media_reported { color: var(--warn); border-color: var(--warn); }
    .conf-tag.inferred { color: var(--muted); }
    .num-chips { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 3px; }
    .num-chip { font-family: var(--mono); font-size: 11.5px; padding: 1px 6px; border-radius: 5px; background: var(--accent-soft); color: var(--accent); font-weight: 700; }

    /* Master Table & Stream */
    .tbl-wrap { margin-top: 12px; overflow-x: auto; border: 1px solid var(--border); border-radius: 12px; }
    table.tbl { width: 100%; border-collapse: collapse; min-width: 760px; }
    table.tbl th { background: var(--paper); color: var(--muted); font-size: 12px; font-weight: 700; text-align: left; padding: 10px 13px; border-bottom: 1px solid var(--border); }
    table.tbl tr.n-row { cursor: pointer; }
    table.tbl tr.n-row td { padding: 11px 13px; border-bottom: 1px solid var(--border); vertical-align: middle; }
    table.tbl tr.n-row:hover td { background: var(--paper); }
    table.tbl tr.n-row.open td { background: var(--accent-soft); }
    .ev-card { padding: 9px 11px; border-radius: 10px; background: var(--card); border: 1px solid var(--border); display: flex; flex-direction: column; gap: 4px; }
    .ev-card a { color: var(--text); text-decoration: none; font-weight: 600; font-size: 12.5px; line-height: 1.45; }
    .ev-card a:hover { color: var(--accent); text-decoration: underline; }
    .ev-meta { font-size: 11.5px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 7px; }
    .node-chip { border: 0; padding: 3px 9px; border-radius: 999px; font-size: 11.5px; font-weight: 600; background: var(--accent-soft); color: var(--accent); cursor: pointer; }
    .empty { padding: 20px; text-align: center; color: var(--muted); font-size: 13px; }
    .footer { text-align: center; font-size: 12px; color: var(--muted); }
    @media (max-width: 760px) {
      .hud-tl { display: none; }
      .hover-card { display: none !important; }
      .inspector { top: auto; left: 10px; right: 10px; bottom: 58px; width: auto; max-width: none; height: 55%; transform: translateY(115%); }
      .inspector.open { transform: translateY(0); }
    }
  </style>
</head>
<body>
  <div class="page">
    <header class="topbar">
      <div class="brand">
        <span class="brand-mark">🧬</span>
        <span>Event Radar</span>
      </div>
      <div class="grp">
        <a class="nav-btn" href="../index.html">🧭 双市场总览</a>
        <a class="nav-btn" href="../tracker.html">🌍 世界宏观星图</a>
        <a class="nav-btn primary" href="../chains.html">🧬 深度产业链库</a>
        <button class="nav-btn" type="button" onclick="toggleTheme()" title="切换浅色 / 深色">🌓</button>
      </div>
    </header>

    <!-- Breadcrumb + Same-Category Sub-Chain Switcher -->
    <nav class="subnav" aria-label="产业链分类导航">
      <div id="crumb-box" class="crumb"></div>
      <div id="siblings-box" class="grp" style="gap:6px;"></div>
    </nav>

    <!-- Section 1: Dedicated Chain Introduction & Live Market Strip -->
    <section class="section-card" id="intro-section"></section>

    <!-- Section 2: Timeline + Interactive Chain Constellation Map -->
    <section class="tl-bar">
      <div class="row">
        <div class="grp">
          <div class="seg">
            <button id="gran-daily" type="button" onclick="setGran('daily')">按日</button>
            <button id="gran-session" type="button" onclick="setGran('session')">按时段</button>
          </div>
          <div class="seg">
            <button id="win-frame" type="button" onclick="setWin('frame')">仅看当期</button>
            <button id="win-all" type="button" onclick="setWin('all')">累计至当期</button>
          </div>
          <button id="play-btn" class="nav-btn" type="button" onclick="togglePlay()">▶ 回放</button>
        </div>
        <div id="tl-dots" class="tl-dots"></div>
        <div class="grp">
          <span id="pit-summary" class="badge warm"></span>
          <button id="quiet-btn" class="nav-btn" type="button" onclick="toggleQuiet()">隐藏静默节点</button>
          <button id="company-btn" class="nav-btn" type="button" onclick="toggleCompanyNoise()">含个股公告</button>
        </div>
      </div>
      <div class="tl-slider-wrap">
        <span id="tl-start" class="mono muted" style="font-size:11.5px;"></span>
        <input id="tl-slider" type="range" min="0" max="0" value="0" oninput="onSlider()" />
        <span id="tl-end" class="mono muted" style="font-size:11.5px;"></span>
      </div>
    </section>

    <section class="map-shell" id="map-shell">
      <div class="hud-tl">
        <div class="hud-pill">
          <span><span class="legend-dot" style="background:var(--bull);"></span> 偏多 (+)</span>
          <span><span class="legend-dot" style="background:var(--bear);"></span> 风险 (−)</span>
          <span><span class="legend-dot" style="background:var(--warn);"></span> 分歧 (±)</span>
          <span><span class="legend-dot" style="background:var(--orb-anchor);"></span> 中性</span>
        </div>
        <div class="hud-pill muted">左→右按上中下游传导 · 悬停看行情与要闻 · 点击查看环节百科</div>
      </div>
      <div class="hud-tr">
        <input id="search-box" class="map-search" type="search" placeholder="🔍 搜本链节点/厂商/新闻..." oninput="onSearch()" />
        <div class="zoom-grp">
          <button class="zoom-btn" type="button" onclick="zoomBy(1.18)">+</button>
          <button class="zoom-btn" type="button" onclick="zoomBy(0.85)">−</button>
          <button class="zoom-btn" type="button" onclick="resetView()">⌖</button>
          <button class="zoom-btn" type="button" onclick="resetPositions()">↺</button>
        </div>
      </div>
      <svg id="node-map" viewBox="0 -38 1360 740" preserveAspectRatio="xMidYMid meet">
        <defs>
          <pattern id="canvas-dots" width="16" height="16" patternUnits="userSpaceOnUse">
            <circle cx="2" cy="2" r="1.05" fill="var(--dot-color)" />
          </pattern>
          <filter id="pill-shadow" x="-18%" y="-25%" width="136%" height="165%">
            <feDropShadow dx="0" dy="2.5" stdDeviation="3.5" flood-color="#1a1814" flood-opacity="0.10" />
          </filter>
          <marker id="arr-up" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
            <path d="M 1 2 L 8 5 L 1 8 z" fill="var(--edge-up)" />
          </marker>
          <marker id="arr-down" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
            <path d="M 1 2 L 8 5 L 1 8 z" fill="var(--edge-down)" />
          </marker>
          <marker id="arr-active" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto">
            <path d="M 1 2 L 8 5 L 1 8 z" fill="var(--edge-active)" />
          </marker>
        </defs>
        <rect x="-600" y="-400" width="2600" height="1600" fill="url(#canvas-dots)" />
        <g id="viewport">
          <g id="stage-headers-layer"></g>
          <g id="edges-layer"></g>
          <g id="rels-layer"></g>
          <g id="nodes-layer"></g>
        </g>
      </svg>
      <div id="hover-card" class="hover-card" aria-hidden="true"></div>
      <aside id="inspector-panel" class="inspector" aria-label="环节百科与事件溯源">
        <div class="insp-head">
          <div>
            <div class="grp" style="gap:6px;"><h2 id="insp-title"></h2><span id="insp-status" class="badge"></span></div>
            <div id="insp-sub" class="sub"></div>
          </div>
          <button class="insp-close" type="button" onclick="selectNode(null)">✕</button>
        </div>
        <div id="insp-body" class="insp-body"></div>
      </aside>
      <div class="route-dock-wrap"><div id="route-dock" class="route-dock"></div></div>
    </section>

    <!-- Section 3: Stage-by-Stage Industry Chain Encyclopedia Handbook -->
    <section class="section-card">
      <div class="row">
        <div>
          <h2>📚 产业链上中下游深度拆解手册</h2>
          <div class="sub">逐环介绍核心壁垒/瓶颈、价值量定位、海内外代表环节、关键跟踪指标与当期实时催化（纯客观行业百科，不构成个股投资建议）</div>
        </div>
      </div>
      <div id="stage-tabs" class="stage-tabs"></div>
      <div id="ency-root"></div>
    </section>

    <!-- Section 4: Master Impact Summary Table -->
    <section class="section-card">
      <div class="row">
        <div>
          <h2>📊 本链各环节影响权重汇总表</h2>
          <div class="sub">按当期确定性影响权重排序；点击任意行可在上方星图定位</div>
        </div>
        <div class="grp">
          <button id="only-active-btn" class="nav-btn" type="button" onclick="toggleOnlyActive()">仅看有动态</button>
          <button class="nav-btn" type="button" onclick="exportCsv()">⬇ 导出 CSV</button>
        </div>
      </div>
      <div class="tbl-wrap">
        <table class="tbl">
          <thead>
            <tr>
              <th style="width:190px;">环节 / 阶段</th>
              <th style="width:110px;">影响权重</th>
              <th style="width:195px;">实时参考行情 / 指标</th>
              <th style="width:120px;">方向状态</th>
              <th>最新高权重动态</th>
            </tr>
          </thead>
          <tbody id="master-tbody"></tbody>
        </table>
      </div>
    </section>

    <!-- Section 5: Event Stream -->
    <section class="section-card">
      <div class="row" style="margin-bottom:10px;">
        <h2>🌊 本产业链高权重催化流水</h2>
        <div id="bottom-meta" class="muted" style="font-size:12.5px;"></div>
      </div>
      <div id="bottom-body"></div>
    </section>

    <div class="footer">Event Radar · 零外部 CDN · 严格 PIT 不可变 JSONL 派生 · 所有代表环节均为通用公开行业百科参考</div>
  </div>

  <script>
    const PAGE = __CHAIN_PAGE_DATA__;
    const CHAIN = PAGE.chain;
    const SCOPE_ZH = { macro: "宏观", industry: "行业", company: "个股" };
    const CONF_ZH = { official: "官宣", media_reported: "媒体", rumor_or_commentary: "传闻" };

    const state = {
      gran: "session",
      win: "all",
      frameIdx: 0,
      routeId: "all",
      stageFilter: "all",
      search: "",
      onlyActive: false,
      hideQuiet: false,
      includeCompany: false,
      selectedId: null,
      hoverId: null,
      playing: false,
      timer: null,
      comp: null,
      pos: {},
      view: { x: 0, y: 0, k: 1 },
      drag: null,
    };

    const esc = s => String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;");
    const safeUrl = u => { const s = String(u || "").trim(); return (s.startsWith("http://") || s.startsWith("https://")) ? s : "#"; };
    const curFrames = () => (state.gran === "session" && CHAIN.session_frames && CHAIN.session_frames.length) ? CHAIN.session_frames : (CHAIN.daily_frames || []);

    function visualWidth(str) {
      let w = 0;
      for (const ch of String(str || "")) w += /[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]/.test(ch) ? 12.2 : 7.0;
      return w;
    }

    function computeDefaultPositions() {
      const pos = {};
      const byStage = {};
      for (const n of CHAIN.nodes) {
        if (typeof n.x === "number" && typeof n.y === "number") {
          pos[n.id] = { x: n.x, y: n.y };
        } else {
          const stIdx = typeof n.stage === "number" ? n.stage : 2;
          (byStage[stIdx] = byStage[stIdx] || []).push(n);
        }
      }
      const stageXs = [155, 435, 715, 995, 1235];
      for (const [sIdx, list] of Object.entries(byStage)) {
        const bx = stageXs[Number(sIdx)] || (155 + Number(sIdx) * 265);
        const step = Math.max(82, Math.min(130, 500 / Math.max(1, list.length)));
        const startY = 340 - ((list.length - 1) * step) / 2;
        list.forEach((n, i) => { pos[n.id] = { x: bx + (i % 2 === 0 ? -24 : 24), y: startY + i * step }; });
      }
      return pos;
    }

    function summarizeNodeImpact(st) {
      if (st.rawTotal <= 0 || st.events.length === 0) {
        return { score: 0, signedLabel: "", orbText: "", regime: "静默", shortTag: "", cls: "", orb: "var(--orb-quiet)", ring: "none" };
      }
      const score = Math.min(99, Math.max(1, Math.round(21.5 * Math.log1p(st.rawTotal / 26))));
      const bull = st.bullW, bear = st.bearW;
      if (bull >= 18 && bull > bear * 1.25) return { score, signedLabel: `+${score}`, orbText: `${score}`, regime: "偏多催化", shortTag: "偏多催化", cls: "bull", orb: "var(--bull)", ring: score >= 55 ? "pulse" : "soft" };
      if (bear >= 18 && bear > bull * 1.25) return { score, signedLabel: `-${score}`, orbText: `${score}`, regime: "风险 / 承压", shortTag: "风险承压", cls: "bear", orb: "var(--bear)", ring: score >= 55 ? "pulse" : "soft" };
      if (bull >= 18 && bear >= 18) return { score, signedLabel: `±${score}`, orbText: `${score}`, regime: "多空分歧", shortTag: "多空博弈", cls: "warn", orb: "var(--warn)", ring: score >= 55 ? "pulse" : "soft" };
      return { score, signedLabel: `${score}`, orbText: `${score}`, regime: "中性关注", shortTag: "中性关注", cls: "info", orb: "var(--orb-anchor)", ring: score >= 55 ? "soft" : "none" };
    }

    function computeState() {
      const frames = curFrames();
      const idx = Math.max(0, Math.min(state.frameIdx, frames.length - 1));
      const frame = frames[idx] || null;
      const inRange = CHAIN.events.filter(ev => {
        if (!frame) return true;
        if (state.win === "frame") return state.gran === "session" ? ev.bucket_id === frame.id : ev.date === frame.date;
        return ev.captured_at <= frame.end_at;
      });
      const routineHidden = inRange.filter(ev => ev.is_company_routine && !state.includeCompany).length;
      const events = inRange.filter(ev => state.includeCompany || !ev.is_company_routine).sort((a, b) =>
        (b.impact_weight - a.impact_weight) || b.captured_at.localeCompare(a.captured_at)
      );
      const nodeMap = Object.fromEntries(CHAIN.nodes.map(n => [n.id, n]));
      const byNode = {};
      for (const n of CHAIN.nodes) {
        byNode[n.id] = { node: n, events: [], priceHints: [], rawTotal: 0, bullW: 0, bearW: 0 };
      }
      for (const ev of events) {
        const w = Number(ev.impact_weight) || 10;
        const perNode = (ev.price_hints_by_node && Object.keys(ev.price_hints_by_node).length > 0) ? ev.price_hints_by_node : null;
        for (const nid of ev.matched_nodes) {
          const st = byNode[nid];
          if (!st) continue;
          st.events.push(ev);
          st.rawTotal += w;
          if (ev.polarity === "positive") st.bullW += w;
          else if (ev.polarity === "negative") st.bearW += w;
          else if (ev.polarity === "mixed") { st.bullW += w * 0.45; st.bearW += w * 0.45; }
          const hints = perNode ? (perNode[nid] || []) : (ev.price_hints || []);
          for (const ph of hints) {
            if (!st.priceHints.includes(ph) && st.priceHints.length < 3) st.priceHints.push(ph);
          }
        }
      }
      for (const st of Object.values(byNode)) {
        st.events.sort((a, b) => (b.impact_weight - a.impact_weight) || b.captured_at.localeCompare(a.captured_at));
        st.impact = summarizeNodeImpact(st);
        const lq = st.node.live_quote;
        if (lq && lq.price != null) {
          const pctStr = lq.change_pct != null ? ` (${lq.change_pct >= 0 ? "+" : ""}${lq.change_pct}%)` : "";
          st.priceDisplay = `${lq.label} ${lq.price}${lq.unit ? " " + lq.unit : ""}${pctStr}`;
          st.priceSource = "公开参考行情";
        } else if (st.priceHints.length > 0) {
          st.priceDisplay = st.priceHints.slice(0, 2).join(" · ");
          st.priceSource = "当期新闻提及";
        } else if (st.node.l0_quote_hint) {
          st.priceDisplay = st.node.l0_quote_hint;
          st.priceSource = "快讯现货参考";
        } else {
          st.priceDisplay = "";
          st.priceSource = "";
        }
      }
      const ranked = Object.values(byNode).filter(x => x.impact.score > 0).sort((a, b) => b.impact.score - a.impact.score);
      const topIds = new Set(ranked.slice(0, 3).map(x => x.node.id));
      for (const st of Object.values(byNode)) st.isHot = topIds.has(st.node.id);
      return { frames, idx, frame, events, routineHidden, nodeMap, byNode, ranked };
    }

    function renderStaticChrome() {
      const cat = CHAIN.category || CHAIN.commodity_group || "行业专题";
      document.getElementById("crumb-box").innerHTML = `<a href="../chains.html">🧬 产业链专题库</a> &rsaquo; <span>${esc(CHAIN.category_icon || "")} ${esc(cat)}</span> &rsaquo; <strong>${esc(CHAIN.icon || "")} ${esc(CHAIN.short_name)}</strong>`;

      const siblings = (PAGE.siblings || []);
      document.getElementById("siblings-box").innerHTML = siblings.map(s =>
        `<a class="sib-pill ${s.id === CHAIN.id ? "active" : ""}" href="./${esc(s.id)}.html">${esc(s.icon)} ${esc(s.short_name)}</a>`
      ).join("") + `<a class="sib-pill" href="../chains.html">全部专题 →</a>`;

      const intro = CHAIN.intro || {};
      const flowParts = String(intro.value_chain_flow || "").split("→").map(x => x.trim()).filter(Boolean);
      const quotesSeen = new Set();
      const liveQuotes = [];
      for (const n of CHAIN.nodes) {
        const lq = n.live_quote;
        if (lq && lq.price != null) {
          const k = lq.key || lq.label;
          if (!quotesSeen.has(k)) { quotesSeen.add(k); liveQuotes.push(lq); }
        }
      }

      const prHtml = (CHAIN.process_routes && CHAIN.process_routes.length) ? `
        <div style="margin-top:16px;padding-top:14px;border-top:1px solid var(--border);">
          <strong style="font-size:13.5px;">⚗️ 核心工艺路线横向成本博弈对比</strong>
          <div class="pr-grid">
            ${CHAIN.process_routes.map(pr => `
              <div class="pr-card">
                <div class="row" style="gap:5px;"><strong style="color:var(--text);font-size:13px;">${esc(pr.name)}</strong><span class="badge warm">${esc(pr.badge || "")}</span></div>
                <div><strong>成本公式：</strong>${esc(pr.cost_formula_note || "")}</div>
                <div><strong>优势：</strong>${esc(pr.strength || "")}</div>
                <div><strong>风险点：</strong>${esc(pr.vulnerability || "")}</div>
              </div>
            `).join("")}
          </div>
        </div>
      ` : "";

      document.getElementById("intro-section").innerHTML = `
        <div class="row" style="align-items:flex-start;">
          <div style="flex:1;min-width:260px;">
            <div class="grp" style="margin-bottom:6px;">
              <span class="badge warm">${esc(CHAIN.category_icon || "🧬")} ${esc(cat)}</span>
              ${CHAIN.featured_anchor ? `<span class="badge info">${esc(CHAIN.featured_anchor)}</span>` : ""}
              ${(CHAIN.parent_sectors || []).map(s => `<span class="badge">${esc(s)}</span>`).join("")}
            </div>
            <h1 class="chain-h1">${esc(CHAIN.icon || "🧬")} ${esc(CHAIN.name)}</h1>
            ${intro.tagline ? `<div style="font-size:14px;font-weight:700;color:var(--accent);margin-top:5px;">${esc(intro.tagline)}</div>` : ""}
          </div>
          <div class="grp" style="flex-shrink:0;">
            <a class="nav-btn" href="../tracker.html?view=${esc(CHAIN.id)}">🧭 在星图总览打开</a>
          </div>
        </div>
        <p style="margin:10px 0 0;color:var(--text-2);font-size:13.5px;line-height:1.68;">${esc(intro.summary || CHAIN.subtitle || "")}</p>
        ${flowParts.length ? `
          <div class="flow-steps">
            ${flowParts.map((part, idx) => `${idx > 0 ? `<span class="flow-arrow">→</span>` : ""}<span class="flow-step">${esc(part)}</span>`).join("")}
          </div>
        ` : ""}
        ${liveQuotes.length ? `
          <div class="quotes-strip">
            ${liveQuotes.map(q => {
              const pct = q.change_pct;
              const pctHtml = pct != null ? `<span class="mono ${pct >= 0 ? "q-up" : "q-dn"}" style="font-size:12px;font-weight:700;">${pct >= 0 ? "+" : ""}${pct}%</span>` : "";
              return `<div class="q-tile"><span class="q-tile-name">${esc(q.label)}</span><div class="q-tile-val"><span class="mono">${esc(q.price)}</span><span class="muted" style="font-size:11px;">${esc(q.unit || "")}</span>${pctHtml}</div></div>`;
            }).join("")}
          </div>
        ` : ""}
        ${((intro.core_bottlenecks && intro.core_bottlenecks.length) || (intro.key_drivers && intro.key_drivers.length)) ? `
          <div class="guide-grid">
            ${intro.core_bottlenecks && intro.core_bottlenecks.length ? `
              <div class="guide-box">
                <strong style="font-size:13.5px;">🔒 产业链核心卡脖子瓶颈与价值传导逻辑</strong>
                <ul class="guide-list">${intro.core_bottlenecks.map(b => `<li>${esc(b)}</li>`).join("")}</ul>
              </div>
            ` : ""}
            ${intro.key_drivers && intro.key_drivers.length ? `
              <div class="guide-box">
                <strong style="font-size:13.5px;">🎯 核心跟踪驱动与观察指标</strong>
                <div class="driver-grid">
                  ${intro.key_drivers.map(d => `
                    <div class="driver-card">
                      <strong>${esc(d.title)}</strong>
                      <p>${esc(d.desc)}</p>
                      ${d.watch_signal ? `<div class="driver-watch">盯盘锚点：${esc(d.watch_signal)}</div>` : ""}
                    </div>
                  `).join("")}
                </div>
              </div>
            ` : ""}
          </div>
        ` : ""}
        ${prHtml}
      `;
    }

    function applyViewportTransform() {
      document.getElementById("viewport").setAttribute("transform", `translate(${state.view.x.toFixed(1)}, ${state.view.y.toFixed(1)}) scale(${state.view.k.toFixed(3)})`);
    }

    function edgeCurve(p1, p2) {
      const dx = p2.x - p1.x, dy = p2.y - p1.y;
      const mx = (p1.x + p2.x) / 2, my = (p1.y + p2.y) / 2;
      const dist = Math.hypot(dx, dy) || 1;
      const arch = Math.min(44, dist * 0.12) * (dy >= 0 ? -1 : 1);
      const cx = mx - (dy / dist) * arch * 0.28;
      const cy = my + (dx / dist) * arch * 0.36 - Math.min(18, dist * 0.04);
      const lx = 0.25 * p1.x + 0.5 * cx + 0.25 * p2.x;
      const ly = 0.25 * p1.y + 0.5 * cy + 0.25 * p2.y;
      return { d: `M ${p1.x.toFixed(1)} ${p1.y.toFixed(1)} Q ${cx.toFixed(1)} ${cy.toFixed(1)} ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`, lx, ly };
    }

    function updateEdgeGeometry() {
      for (let i = 0; i < CHAIN.edges.length; i++) {
        const e = CHAIN.edges[i];
        const p1 = state.pos[e.source], p2 = state.pos[e.target];
        if (!p1 || !p2) continue;
        const c = edgeCurve(p1, p2);
        const pel = document.getElementById("edge-" + i);
        if (pel) pel.setAttribute("d", c.d);
        const rel = document.getElementById("rel-" + i);
        if (rel) rel.setAttribute("transform", `translate(${c.lx.toFixed(1)}, ${c.ly.toFixed(1)})`);
      }
    }

    function applyGraphHighlight() {
      const { byNode } = state.comp;
      const focusId = state.hoverId || state.selectedId;
      const q = state.search.trim().toLowerCase();
      const inRoute = new Set(CHAIN.nodes.filter(n => state.routeId === "all" || (n.routes || ["all"]).includes(state.routeId)).map(n => n.id));
      const upSet = new Set(), downSet = new Set();
      if (focusId) {
        for (const e of CHAIN.edges) {
          if (e.target === focusId) upSet.add(e.source);
          if (e.source === focusId) downSet.add(e.target);
        }
      }
      const searchHits = new Set();
      if (q) {
        for (const n of CHAIN.nodes) {
          const st = byNode[n.id];
          const hay = `${n.name} ${n.short_name} ${n.role} ${(n.global_players||[]).join(" ")} ${(n.cn_players||[]).join(" ")} ${(n.companies||[]).map(c => `${c.name} ${c.code}`).join(" ")} ${st.priceDisplay} ${st.events.slice(0,5).map(e=>e.summary).join(" ")}`.toLowerCase();
          if (hay.includes(q)) searchHits.add(n.id);
        }
      }
      const hiddenNodes = new Set();
      for (const el of document.querySelectorAll("#nodes-layer .node-g")) {
        const id = el.getAttribute("data-nid");
        const st = byNode[id];
        const hideThis = state.hideQuiet && st && st.impact.score === 0 && state.selectedId !== id && !searchHits.has(id);
        if (hideThis) hiddenNodes.add(id);
        el.classList.toggle("hidden-quiet", hideThis);
        const onRoute = inRoute.has(id);
        const isSel = state.selectedId === id;
        const isFocus = focusId === id;
        const isRel = upSet.has(id) || downSet.has(id);
        const isGhost = !onRoute && !isFocus && !isRel;
        const isDim = focusId ? (!isFocus && !isRel) : (q ? !searchHits.has(id) : false);
        el.classList.toggle("selected", isSel);
        el.classList.toggle("ghost", isGhost);
        el.classList.toggle("dimmed", !isGhost && isDim);
      }
      for (let i = 0; i < CHAIN.edges.length; i++) {
        const e = CHAIN.edges[i];
        const pel = document.getElementById("edge-" + i);
        const rel = document.getElementById("rel-" + i);
        if (!pel) continue;
        if (hiddenNodes.has(e.source) || hiddenNodes.has(e.target)) {
          pel.setAttribute("opacity", "0");
          if (rel) rel.setAttribute("opacity", "0");
          continue;
        }
        const bothOnRoute = inRoute.has(e.source) && inRoute.has(e.target);
        const srcActive = byNode[e.source] && byNode[e.source].impact.score >= 30;
        const dstActive = byNode[e.target] && byNode[e.target].impact.score > 0;
        const isUp = focusId && e.target === focusId;
        const isDown = focusId && e.source === focusId;
        pel.classList.remove("animated", "dimmed");
        if (isUp) {
          pel.setAttribute("stroke", "var(--edge-up)"); pel.setAttribute("stroke-width", "2.5"); pel.setAttribute("stroke-dasharray", "6 5"); pel.setAttribute("opacity", "0.95"); pel.setAttribute("marker-end", "url(#arr-up)"); pel.classList.add("animated");
          if (rel) rel.setAttribute("opacity", "1");
        } else if (isDown) {
          pel.setAttribute("stroke", "var(--edge-down)"); pel.setAttribute("stroke-width", "2.5"); pel.setAttribute("stroke-dasharray", "6 5"); pel.setAttribute("opacity", "0.95"); pel.setAttribute("marker-end", "url(#arr-down)"); pel.classList.add("animated");
          if (rel) rel.setAttribute("opacity", "1");
        } else if (focusId) {
          pel.setAttribute("stroke", "var(--edge-idle)"); pel.setAttribute("stroke-width", "1"); pel.setAttribute("stroke-dasharray", "3 5"); pel.removeAttribute("marker-end"); pel.classList.add("dimmed");
          if (rel) rel.setAttribute("opacity", "0");
        } else if (state.routeId !== "all" && bothOnRoute) {
          pel.setAttribute("stroke", srcActive ? "var(--edge-down)" : "var(--edge-active)"); pel.setAttribute("stroke-width", srcActive ? "2.2" : "1.5"); pel.setAttribute("stroke-dasharray", "6 5"); pel.setAttribute("opacity", srcActive ? "0.84" : "0.42"); pel.setAttribute("marker-end", srcActive ? "url(#arr-down)" : "url(#arr-active)");
          if (srcActive) pel.classList.add("animated");
          if (rel) rel.setAttribute("opacity", "0");
        } else if (srcActive && dstActive) {
          pel.setAttribute("stroke", "var(--edge-active)"); pel.setAttribute("stroke-width", "1.7"); pel.setAttribute("stroke-dasharray", "5 5"); pel.setAttribute("opacity", "0.40"); pel.setAttribute("marker-end", "url(#arr-active)"); pel.classList.add("animated");
          if (rel) rel.setAttribute("opacity", "0");
        } else {
          pel.setAttribute("stroke", "var(--edge-idle)"); pel.setAttribute("stroke-width", "1.1"); pel.setAttribute("stroke-dasharray", "3 5"); pel.setAttribute("opacity", state.routeId !== "all" ? "0.05" : "0.24"); pel.removeAttribute("marker-end");
          if (rel) rel.setAttribute("opacity", "0");
        }
      }
    }

    function renderGraph() {
      const { byNode } = state.comp;
      // Subtle stage column labels at top of SVG canvas
      const stageXs = {};
      for (const n of CHAIN.nodes) {
        const p = state.pos[n.id];
        if (!p) continue;
        (stageXs[n.stage] = stageXs[n.stage] || []).push(p.x);
      }
      document.getElementById("stage-headers-layer").innerHTML = (CHAIN.stages || []).map(st => {
        const xs = stageXs[st.index] || [];
        if (!xs.length) return "";
        const avgX = xs.reduce((a, b) => a + b, 0) / xs.length;
        return `<g transform="translate(${avgX.toFixed(1)}, 22)">
          <rect x="-78" y="-12" width="156" height="22" rx="11" fill="var(--pill-bg)" stroke="var(--border)" stroke-width="1" opacity="0.92" />
          <circle cx="-64" cy="-1" r="4" fill="${esc(st.color || "#64748b")}" />
          <text x="4" y="3" text-anchor="middle" font-size="11" font-weight="700" fill="var(--text-2)">${esc(st.short_name || st.name)}</text>
        </g>`;
      }).join("");

      let eHtml = "", rHtml = "";
      for (let i = 0; i < CHAIN.edges.length; i++) {
        const e = CHAIN.edges[i];
        const p1 = state.pos[e.source], p2 = state.pos[e.target];
        if (!p1 || !p2) continue;
        const c = edgeCurve(p1, p2);
        eHtml += `<path id="edge-${i}" class="edge-path" d="${c.d}" />`;
        const relText = e.relation_label || "传导关联";
        const rw = Math.max(54, visualWidth(relText) + 14);
        rHtml += `<g id="rel-${i}" class="edge-rel-g" opacity="0" transform="translate(${c.lx.toFixed(1)}, ${c.ly.toFixed(1)})">
          <rect x="${(-rw / 2).toFixed(1)}" y="-10" width="${rw.toFixed(1)}" height="20" rx="10" fill="var(--pill-bg)" stroke="var(--border-strong)" stroke-width="1" />
          <text x="0" y="3.5" text-anchor="middle" font-size="10.5" font-weight="700" fill="var(--text-2)">${esc(relText)}</text>
        </g>`;
      }
      document.getElementById("edges-layer").innerHTML = eHtml;
      document.getElementById("rels-layer").innerHTML = rHtml;

      document.getElementById("nodes-layer").innerHTML = CHAIN.nodes.map(n => {
        const p = state.pos[n.id] || { x: 680, y: 340 };
        const st = byNode[n.id];
        const sc = st.impact.score;
        const orbR = sc >= 70 ? 15 : (sc >= 35 ? 12.5 : (sc > 0 ? 10 : 7.5));
        const rightStr = st.impact.signedLabel;
        const nameW = visualWidth(n.short_name);
        const rightW = rightStr ? visualWidth(rightStr) + 10 : 0;
        const pillW = Math.max(76, 22 + nameW + rightW + 10);
        const pillY = -(orbR + 34);
        const rightColor = st.impact.cls === "bear" ? "var(--bear)" : (st.impact.cls === "bull" ? "var(--bull)" : (st.impact.cls === "warn" ? "var(--warn)" : "var(--accent)"));

        return `<g class="node-g" data-nid="${esc(n.id)}" transform="translate(${p.x.toFixed(1)}, ${p.y.toFixed(1)})"
          onmouseenter="onNodeHover('${esc(n.id)}', event)" onmousemove="moveHoverCard(event)" onmouseleave="onNodeLeave()">
          ${st.impact.ring === "pulse" || st.isHot ? `<circle class="pulse-ring" cx="0" cy="0" r="${orbR + 9.5}" fill="${st.impact.orb}" />` : ""}
          <circle class="orb-rim" cx="0" cy="0" r="${orbR + 3.2}" fill="var(--orb-ring)" filter="url(#pill-shadow)" />
          <circle cx="0" cy="0" r="${orbR}" fill="${st.impact.orb}" />
          ${sc > 0 ? `<text x="0" y="3.5" text-anchor="middle" font-size="9.5" font-weight="800" font-family="var(--mono)" fill="#ffffff" pointer-events="none">${esc(st.impact.orbText)}</text>` : ""}
          <g transform="translate(0, ${pillY})">
            <rect class="pill-rect" x="${(-pillW / 2).toFixed(1)}" y="0" width="${pillW.toFixed(1)}" height="25" rx="12.5" fill="var(--pill-bg)" stroke="var(--pill-border)" stroke-width="1" filter="url(#pill-shadow)" />
            <circle cx="${(-pillW / 2 + 11).toFixed(1)}" cy="12.5" r="3.5" fill="${st.impact.orb}" />
            <text x="${(-pillW / 2 + 20).toFixed(1)}" y="16.5" font-size="11.8" font-weight="700" fill="var(--text)">${esc(n.short_name)}</text>
            ${rightStr ? `<text x="${(pillW / 2 - 9).toFixed(1)}" y="16.5" text-anchor="end" font-size="11.2" font-weight="800" font-family="var(--mono)" fill="${rightColor}">${esc(rightStr)}</text>` : ""}
          </g>
        </g>`;
      }).join("");

      document.getElementById("route-dock").innerHTML = (CHAIN.routes || []).map(r =>
        `<button type="button" class="r-pill ${r.id === state.routeId ? "active" : ""}" onclick="setRoute('${esc(r.id)}')">${esc(r.short_name || r.name)}</button>`
      ).join("");

      applyViewportTransform();
      applyGraphHighlight();
    }

    function positionHoverCard(clientX, clientY) {
      const card = document.getElementById("hover-card");
      const shell = document.getElementById("map-shell");
      const rect = shell.getBoundingClientRect();
      const cw = 332, ch = card.offsetHeight || 225;
      let left = (clientX - rect.left) + 26;
      let top = (clientY - rect.top) - 22;
      if (left + cw > rect.width - 12) left = (clientX - rect.left) - cw - 26;
      if (left < 12) left = 12;
      if (top + ch > rect.height - 62) top = rect.height - ch - 66;
      if (top < 50) top = 50;
      card.style.left = left.toFixed(0) + "px";
      card.style.top = top.toFixed(0) + "px";
    }

    function onNodeHover(nid, ev) {
      if (state.drag) return;
      state.hoverId = nid;
      applyGraphHighlight();
      const st = state.comp.byNode[nid];
      if (!st || state.selectedId === nid) return;
      const card = document.getElementById("hover-card");
      const priceHtml = st.priceDisplay ? `<div class="hc-price"><span class="muted">${esc(st.priceSource)}</span><strong class="mono" style="color:var(--accent);">${esc(st.priceDisplay)}</strong></div>` : "";
      const topEvs = st.events.slice(0, 3);
      const evHtml = topEvs.length
        ? topEvs.map(e => `<div class="hc-ev"><span class="mono muted" style="font-size:11px;margin-right:5px;">${esc(e.captured_at.slice(5, 16).replace("T"," "))}</span>${esc(e.summary)}</div>`).join("")
        : `<div class="muted" style="font-size:12px;">当前时间窗暂无直接命中事件。</div>`;
      card.innerHTML = `
        <div class="row" style="gap:6px;"><strong style="font-size:13.5px;">${esc(st.node.name)}</strong><span class="badge ${st.impact.cls}">${st.impact.score > 0 ? `权重 ${esc(st.impact.signedLabel)}` : "静默"}</span></div>
        ${priceHtml}
        <div style="font-size:12px;color:var(--text-2);">${esc(st.node.bottleneck || st.node.role)}</div>
        <div style="display:flex;flex-direction:column;gap:5px;">${evHtml}</div>
      `;
      card.classList.add("show");
      if (ev) positionHoverCard(ev.clientX, ev.clientY);
    }
    function moveHoverCard(ev) { const c = document.getElementById("hover-card"); if (c.classList.contains("show")) positionHoverCard(ev.clientX, ev.clientY); }
    function onNodeLeave() { if (state.drag) return; state.hoverId = null; applyGraphHighlight(); document.getElementById("hover-card").classList.remove("show"); }

    const CONF_EDGE_ZH = { official: "官方披露", media_reported: "媒体报道", inferred: "推断" };
    const MARKET_ZH = { cn: "A股", hk: "港股", us: "美股" };
    function companiesHtml(n, title) {
      const cos = n.companies || [];
      if (!cos.length) return "";
      return `<div><div class="insp-sec-title">${esc(title)}</div><table class="co-table">${cos.map(c => `
        <tr><td>${esc(c.name)}</td><td class="code">${esc(c.code || "未上市")}</td><td class="muted">${esc(MARKET_ZH[c.market] || "")}${c.note ? ` · ${esc(c.note)}` : ""}</td></tr>`).join("")}</table></div>`;
    }
    function edgeExtraHtml(e) {
      const parts = [];
      if (e.biz_relation && e.biz_relation !== e.relation_label) parts.push(`<span class="muted">${esc(e.biz_relation)}</span>`);
      if (e.confidence) parts.push(`<span class="conf-tag ${esc(e.confidence)}" title="${esc(e.evidence || "")}">${esc(CONF_EDGE_ZH[e.confidence] || e.confidence)}</span>`);
      return parts.join(" ");
    }
    function evNumsHtml(ev) {
      const nums = (ev.key_numbers && ev.key_numbers.length) ? ev.key_numbers : (ev.is_structured ? (ev.metrics || []) : []);
      if (!ev.is_structured && !nums.length) return "";
      return `<div class="num-chips">${ev.is_structured ? `<span class="badge info">结构化数据</span>` : ""}${nums.slice(0, 5).map(x => `<span class="num-chip">${esc(x)}</span>`).join("")}${(ev.linked_targets || []).slice(0, 3).map(c => `<span class="p-chip mono">${esc(c)}</span>`).join("")}</div>`;
    }

    function renderInspector() {
      const panel = document.getElementById("inspector-panel");
      if (!state.selectedId || !state.comp.byNode[state.selectedId]) { panel.classList.remove("open"); return; }
      document.getElementById("hover-card").classList.remove("show");
      const { byNode } = state.comp;
      const st = byNode[state.selectedId];
      const n = st.node;
      const ups = CHAIN.edges.filter(e => e.target === n.id);
      const downs = CHAIN.edges.filter(e => e.source === n.id);
      document.getElementById("insp-title").textContent = n.name;
      const stEl = document.getElementById("insp-status");
      stEl.className = `badge ${st.impact.cls}`;
      stEl.textContent = st.impact.score > 0 ? `影响权重 ${st.impact.signedLabel} · ${st.impact.regime}` : "静默";
      const etfDisp = n.etf_symbol ? `${n.etf_name ? `${n.etf_name}${n.etf_is_proxy ? "(代理)" : ""} ` : ""}${n.etf_symbol}` : "";
      document.getElementById("insp-sub").textContent = `${n.sw_sector || ""}${etfDisp ? ` · 参考 ${etfDisp}` : ""}`;

      document.getElementById("insp-body").innerHTML = `
        ${st.priceDisplay ? `<div class="hc-price"><span class="muted">${esc(st.priceSource)}</span><strong class="mono" style="color:var(--accent);">${esc(st.priceDisplay)}</strong></div>` : ""}
        <div style="font-size:12.5px;color:var(--text-2);line-height:1.55;">${esc(n.role)}</div>
        ${n.bottleneck ? `<div class="ency-kv"><strong>🔒 核心壁垒/瓶颈：</strong>${esc(n.bottleneck)}</div>` : ""}
        ${n.cost_share ? `<div class="ency-kv"><strong>⚖️ 价值量定位：</strong>${esc(n.cost_share)}</div>` : ""}
        ${(n.global_players && n.global_players.length) ? `<div><div class="insp-sec-title">🌍 全球代表环节（行业百科参考）</div><div class="player-chips">${n.global_players.map(p => `<span class="p-chip">${esc(p)}</span>`).join("")}</div></div>` : ""}
        ${(n.cn_players && n.cn_players.length) ? `<div><div class="insp-sec-title">🇨🇳 国内 / A股映射环节（非个股推荐）</div><div class="player-chips">${n.cn_players.map(p => `<span class="p-chip">${esc(p)}</span>`).join("")}</div></div>` : ""}
        ${companiesHtml(n, "🏷️ 代表上市公司与代码（结构化数据按代码精确归集，非个股推荐）")}
        <div>
          <div class="insp-sec-title">上游传导来源</div>
          <div class="jump-chips">${ups.length ? ups.map(e => byNode[e.source] ? `<button type="button" class="jump-chip" onclick="selectNode('${esc(e.source)}')">← ${esc(byNode[e.source].node.short_name)} <span class="muted">${esc(e.relation_label)}</span> ${edgeExtraHtml(e)}</button>` : "").join("") : `<span class="muted" style="font-size:12px;">本环节为产业链上游起点</span>`}</div>
        </div>
        <div>
          <div class="insp-sec-title">下游传导去向</div>
          <div class="jump-chips">${downs.length ? downs.map(e => byNode[e.target] ? `<button type="button" class="jump-chip" onclick="selectNode('${esc(e.target)}')">→ ${esc(byNode[e.target].node.short_name)} <span class="muted">${esc(e.relation_label)}</span> ${edgeExtraHtml(e)}</button>` : "").join("") : `<span class="muted" style="font-size:12px;">本环节为终端应用/政策层</span>`}</div>
        </div>
        <div>
          <div class="insp-sec-title">当期相关催化（共 ${st.events.length} 条）</div>
          <div style="display:flex;flex-direction:column;gap:7px;">
            ${st.events.length ? st.events.slice(0, 18).map(ev => `
              <div class="ev-card">
                <a href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${esc(ev.summary)}</a>
                ${evNumsHtml(ev)}
                <div class="ev-meta"><span class="mono">${esc(ev.captured_at.slice(0, 16).replace("T"," "))}</span><span>${esc(SCOPE_ZH[ev.impact_scope] || "行业")}</span><span>${esc(CONF_ZH[ev.confirmation_level] || "媒体")}</span><span>${esc(ev.source)}</span></div>
              </div>
            `).join("") : `<div class="empty" style="padding:12px;">当前时间窗暂无直接命中事件。</div>`}
          </div>
        </div>
      `;
      panel.classList.add("open");
    }

    function renderEncyclopedia() {
      const { byNode } = state.comp;
      const stages = CHAIN.stages || [];
      document.getElementById("stage-tabs").innerHTML = [
        `<button type="button" class="stage-tab ${state.stageFilter === "all" ? "active" : ""}" onclick="setStageFilter('all')">全部阶段 (${CHAIN.nodes.length} 环节)</button>`,
        ...stages.map(s => {
          const cnt = CHAIN.nodes.filter(n => n.stage === s.index).length;
          return `<button type="button" class="stage-tab ${state.stageFilter === String(s.index) ? "active" : ""}" onclick="setStageFilter('${s.index}')"><span class="stage-dot" style="background:${esc(s.color || "#64748b")};"></span>${esc(s.name)} (${cnt})</button>`;
        })
      ].join("");

      const visibleStages = stages.filter(s => state.stageFilter === "all" || String(s.index) === state.stageFilter);
      document.getElementById("ency-root").innerHTML = visibleStages.map(s => {
        const nodes = CHAIN.nodes.filter(n => n.stage === s.index);
        return `
          <div class="stage-block">
            <div class="stage-block-head">
              <span class="stage-dot" style="background:${esc(s.color || "#64748b")};"></span>
              <strong style="font-size:14.5px;">${esc(s.name)}</strong>
              <span class="muted" style="font-size:12.5px;">${esc(s.description || "")}</span>
            </div>
            <div class="ency-grid">
              ${nodes.map(n => {
                const st = byNode[n.id];
                const topEv = st.events[0];
                return `
                  <article class="ency-card">
                    <div class="row" style="gap:6px;">
                      <div class="grp" style="gap:6px;">
                        <strong style="font-size:14.5px;">${esc(n.name)}</strong>
                        ${n.sw_sector ? `<span class="badge">${esc(n.sw_sector)}</span>` : ""}
                      </div>
                      <span class="badge ${st.impact.cls}">${st.impact.score > 0 ? `影响权重 ${esc(st.impact.signedLabel)}` : "静默"}</span>
                    </div>
                    ${st.priceDisplay ? `<div class="hc-price"><span class="muted">${esc(st.priceSource)}</span><strong class="mono" style="color:var(--accent);">${esc(st.priceDisplay)}</strong></div>` : ""}
                    <div class="ency-kv">${esc(n.role)}</div>
                    ${n.bottleneck ? `<div class="ency-kv"><strong>🔒 核心壁垒：</strong>${esc(n.bottleneck)}</div>` : ""}
                    ${n.cost_share ? `<div class="ency-kv"><strong>⚖️ 价值量/传导：</strong>${esc(n.cost_share)}</div>` : ""}
                    ${(n.global_players && n.global_players.length) ? `<div class="ency-kv"><strong>🌍 全球代表：</strong><div class="player-chips">${n.global_players.map(p => `<span class="p-chip">${esc(p)}</span>`).join("")}</div></div>` : ""}
                    ${(n.cn_players && n.cn_players.length) ? `<div class="ency-kv"><strong>🇨🇳 国内映射：</strong><div class="player-chips">${n.cn_players.map(p => `<span class="p-chip">${esc(p)}</span>`).join("")}</div></div>` : ""}
                    ${(n.companies && n.companies.length) ? `<div class="ency-kv"><strong>🏷️ 上市公司代码：</strong><div class="player-chips">${n.companies.map(c => `<span class="p-chip">${esc(c.name)}${c.code && c.code !== c.name ? ` <span class="mono" style="color:var(--accent);">${esc(c.code)}</span>` : ""}</span>`).join("")}</div></div>` : ""}
                    ${(n.track_metrics && n.track_metrics.length) ? `<div class="ency-kv"><strong>📏 追踪指标：</strong>${esc(n.track_metrics.join(" · "))}</div>` : ""}
                    ${topEv ? `
                      <div class="ev-card">
                        <a href="${esc(safeUrl(topEv.url))}" target="_blank" rel="noopener noreferrer">${esc(topEv.summary)}</a>
                        <div class="ev-meta"><span class="mono">${esc(topEv.captured_at.slice(5, 16).replace("T"," "))}</span><span>${esc(topEv.source)}</span><span>共 ${st.events.length} 条相关动态</span></div>
                      </div>
                    ` : ""}
                    <div style="display:flex;justify-content:flex-end;margin-top:auto;">
                      <button type="button" class="nav-btn" style="padding:4px 11px;font-size:11.5px;" onclick="focusOnMap('${esc(n.id)}')">🧭 在星图定位与看全部动态</button>
                    </div>
                  </article>
                `;
              }).join("")}
            </div>
          </div>
        `;
      }).join("");
    }

    function renderTable() {
      const { byNode } = state.comp;
      document.getElementById("only-active-btn").classList.toggle("on", state.onlyActive);
      document.getElementById("quiet-btn").classList.toggle("on", state.hideQuiet);
      document.getElementById("quiet-btn").textContent = state.hideQuiet ? "已隐藏静默节点 ✓" : "隐藏静默节点";
      document.getElementById("company-btn").classList.toggle("on", state.includeCompany);
      document.getElementById("company-btn").textContent = state.includeCompany ? "已含个股公告 ✓" : "含个股公告";

      const stageNameMap = Object.fromEntries((CHAIN.stages || []).map(s => [s.index, s.short_name || s.name]));
      const q = state.search.trim().toLowerCase();
      const rows = CHAIN.nodes.map(n => byNode[n.id]).filter(st => {
        const n = st.node;
        if (state.routeId !== "all" && !(n.routes || ["all"]).includes(state.routeId)) return false;
        if ((state.onlyActive || state.hideQuiet) && st.impact.score === 0) return false;
        if (q) {
          const hay = `${n.name} ${n.short_name} ${n.role} ${(n.global_players||[]).join(" ")} ${(n.cn_players||[]).join(" ")} ${(n.companies||[]).map(c => `${c.name} ${c.code}`).join(" ")} ${st.priceDisplay} ${st.events.slice(0,5).map(e=>e.summary).join(" ")}`.toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      }).sort((a, b) => b.impact.score - a.impact.score);

      const tbody = document.getElementById("master-tbody");
      if (!rows.length) {
        tbody.innerHTML = `<tr><td colspan="5"><div class="empty">当前筛选条件下暂无节点。</div></td></tr>`;
        return;
      }
      tbody.innerHTML = rows.map(st => {
        const n = st.node;
        const wColor = st.impact.cls === "bear" ? "var(--bear)" : (st.impact.cls === "bull" ? "var(--bull)" : (st.impact.cls === "warn" ? "var(--warn)" : "var(--text)"));
        const fact = st.events[0] ? `<span class="mono muted" style="margin-right:6px;font-size:11.5px;">${esc(st.events[0].captured_at.slice(5, 16).replace("T"," "))}</span>${esc(st.events[0].summary)}` : `<span class="muted">${esc(n.role)}</span>`;
        return `<tr class="n-row ${state.selectedId === n.id ? "open" : ""}" onclick="focusOnMap('${esc(n.id)}')">
          <td><div style="font-weight:700;">${esc(n.short_name)}</div><div class="muted" style="font-size:11.5px;">${esc(stageNameMap[n.stage] || "")} · ${esc(n.sw_sector || "")}</div></td>
          <td><strong class="mono" style="color:${wColor};font-size:14px;">${st.impact.score > 0 ? esc(st.impact.signedLabel) : "—"}</strong></td>
          <td>${st.priceDisplay ? `<span class="mono" style="font-size:12px;font-weight:700;color:var(--accent);">${esc(st.priceDisplay)}</span>` : `<span class="muted">—</span>`}</td>
          <td><span class="badge ${st.impact.cls}">${esc(st.impact.regime)}</span></td>
          <td style="font-size:12.5px;color:var(--text-2);">${fact}</td>
        </tr>`;
      }).join("");
    }

    function renderBottom() {
      const { events, nodeMap } = state.comp;
      const q = state.search.trim().toLowerCase();
      const filtered = events.filter(ev => {
        if (state.routeId !== "all" && !ev.matched_nodes.some(id => ((nodeMap[id] || {}).routes || ["all"]).includes(state.routeId))) return false;
        if (q && !`${ev.summary} ${ev.source}`.toLowerCase().includes(q)) return false;
        return true;
      });
      document.getElementById("bottom-meta").textContent = `按影响权重排序 · 共 ${filtered.length} 条`;
      const body = document.getElementById("bottom-body");
      if (!filtered.length) { body.innerHTML = `<div class="empty">当前时间窗暂无命中催化动态。</div>`; return; }
      body.innerHTML = `<div style="display:flex;flex-direction:column;gap:8px;">${filtered.slice(0, 45).map(ev => `
        <div class="ev-card" style="background:var(--paper);">
          <div class="row">
            <div class="grp" style="gap:6px;">
              <span class="mono" style="font-size:12px;font-weight:700;color:var(--accent);">${esc(ev.captured_at.slice(0, 16).replace("T"," "))}</span>
              <span class="badge">${esc(SCOPE_ZH[ev.impact_scope] || "行业")}</span>
              <span class="badge">${esc(CONF_ZH[ev.confirmation_level] || "媒体")}</span>
              ${ev.source_count > 1 ? `<span class="badge info">跨源×${ev.source_count}</span>` : ""}
            </div>
            <div class="grp" style="gap:5px;">
              ${ev.matched_nodes.map(id => nodeMap[id] ? `<button type="button" class="node-chip" onclick="focusOnMap('${esc(id)}')">${esc(nodeMap[id].short_name)}</button>` : "").join("")}
            </div>
          </div>
          <a href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer" style="font-size:13.5px;">${esc(ev.summary)}</a>
          ${evNumsHtml(ev)}
          <div class="muted" style="font-size:11.5px;">来源：${esc(ev.source)}</div>
        </div>
      `).join("")}</div>`;
    }

    function renderAll() {
      state.comp = computeState();
      const { frames, idx, frame, events, routineHidden, ranked } = state.comp;
      document.getElementById("gran-daily").classList.toggle("active", state.gran === "daily");
      document.getElementById("gran-session").classList.toggle("active", state.gran === "session");
      document.getElementById("win-frame").classList.toggle("active", state.win === "frame");
      document.getElementById("win-all").classList.toggle("active", state.win === "all");
      document.getElementById("play-btn").textContent = state.playing ? "⏸ 暂停" : "▶ 回放";
      if (frame) {
        document.getElementById("pit-summary").textContent = `活跃 ${ranked.length}/${CHAIN.nodes.length} 环节 · ${events.length} 条催化${routineHidden > 0 ? ` · 折叠 ${routineHidden} 条个股公告` : ""}`;
        document.getElementById("tl-dots").innerHTML = frames.map((f, i) => `<button type="button" class="tl-pill ${i === idx ? "active" : (state.win === "all" && i < idx ? "in-win" : "")}" onclick="jumpFrame(${i})">${esc(f.short_label)}</button>`).join("");
        const sl = document.getElementById("tl-slider");
        sl.max = String(Math.max(0, frames.length - 1));
        sl.value = String(idx);
        document.getElementById("tl-start").textContent = frames[0].short_label;
        document.getElementById("tl-end").textContent = frames[frames.length - 1].short_label;
      } else {
        document.getElementById("pit-summary").textContent = "暂无归档时间切片";
      }
      renderGraph();
      renderInspector();
      renderEncyclopedia();
      renderTable();
      renderBottom();
    }

    function clientToSvg(clientX, clientY) {
      const svg = document.getElementById("node-map");
      const ctm = svg.getScreenCTM();
      let sx = 0, sy = 0;
      if (ctm && typeof DOMPoint !== "undefined") {
        const pt = new DOMPoint(clientX, clientY).matrixTransform(ctm.inverse());
        sx = pt.x; sy = pt.y;
      } else {
        const rect = svg.getBoundingClientRect();
        sx = ((clientX - rect.left) / Math.max(1, rect.width)) * 1360;
        sy = -38 + ((clientY - rect.top) / Math.max(1, rect.height)) * 740;
      }
      return { sx, sy, wx: (sx - state.view.x) / state.view.k, wy: (sy - state.view.y) / state.view.k };
    }

    function bindMapInteractions() {
      const svg = document.getElementById("node-map");
      svg.addEventListener("pointerdown", e => {
        if (e.button !== 0) return;
        const nodeG = e.target.closest(".node-g");
        const pt = clientToSvg(e.clientX, e.clientY);
        document.getElementById("hover-card").classList.remove("show");
        if (nodeG) {
          const nid = nodeG.getAttribute("data-nid");
          const p = state.pos[nid];
          state.drag = { type: "node", nid, nodeG, startClientX: e.clientX, startClientY: e.clientY, offX: p.x - pt.wx, offY: p.y - pt.wy, moved: false };
          svg.setPointerCapture(e.pointerId);
        } else {
          state.drag = { type: "pan", startClientX: e.clientX, startClientY: e.clientY, startVx: state.view.x, startVy: state.view.y, startSx: pt.sx, startSy: pt.sy, moved: false };
          svg.classList.add("panning");
          svg.setPointerCapture(e.pointerId);
        }
      });
      svg.addEventListener("pointermove", e => {
        if (!state.drag) return;
        if (Math.hypot(e.clientX - state.drag.startClientX, e.clientY - state.drag.startClientY) > 5) state.drag.moved = true;
        const pt = clientToSvg(e.clientX, e.clientY);
        if (state.drag.type === "node" && state.drag.moved) {
          const nx = Math.max(40, Math.min(1320, pt.wx + state.drag.offX));
          const ny = Math.max(52, Math.min(648, pt.wy + state.drag.offY));
          state.pos[state.drag.nid] = { x: nx, y: ny };
          state.drag.nodeG.setAttribute("transform", `translate(${nx.toFixed(1)}, ${ny.toFixed(1)})`);
          updateEdgeGeometry();
        } else if (state.drag.type === "pan" && state.drag.moved) {
          state.view.x = state.drag.startVx + (pt.sx - state.drag.startSx);
          state.view.y = state.drag.startVy + (pt.sy - state.drag.startSy);
          applyViewportTransform();
        }
      });
      const finish = e => {
        if (!state.drag) return;
        const d = state.drag; state.drag = null; svg.classList.remove("panning");
        try { svg.releasePointerCapture(e.pointerId); } catch (_) {}
        if (!d.moved) {
          if (d.type === "node") selectNode(state.selectedId === d.nid ? null : d.nid);
          else if (d.type === "pan" && state.selectedId) selectNode(null);
        }
      };
      svg.addEventListener("pointerup", finish);
      svg.addEventListener("pointercancel", finish);
      svg.addEventListener("wheel", e => {
        e.preventDefault();
        const factor = e.deltaY < 0 ? 1.1 : 0.91;
        const pt = clientToSvg(e.clientX, e.clientY);
        const nk = Math.max(0.55, Math.min(2.4, state.view.k * factor));
        state.view.x = pt.sx - pt.wx * nk; state.view.y = pt.sy - pt.wy * nk; state.view.k = nk;
        applyViewportTransform();
      }, { passive: false });
      document.addEventListener("keydown", e => { if (e.key === "Escape" && state.selectedId) selectNode(null); });
    }

    function stopPlay() { state.playing = false; if (state.timer) { clearInterval(state.timer); state.timer = null; } }
    function setGran(g) { stopPlay(); state.gran = g; state.frameIdx = Math.max(0, curFrames().length - 1); renderAll(); }
    function setWin(w) { state.win = w; renderAll(); }
    function jumpFrame(i) { const fs = curFrames(); if (!fs.length) return; state.frameIdx = Math.max(0, Math.min(i, fs.length - 1)); renderAll(); }
    function onSlider() { stopPlay(); jumpFrame(Number(document.getElementById("tl-slider").value) || 0); }
    function togglePlay() {
      const fs = curFrames(); if (fs.length <= 1) return;
      if (state.playing) { stopPlay(); renderAll(); return; }
      state.playing = true; if (state.frameIdx >= fs.length - 1) state.frameIdx = 0;
      renderAll();
      state.timer = setInterval(() => {
        if (state.frameIdx >= curFrames().length - 1) { stopPlay(); renderAll(); return; }
        state.frameIdx += 1; renderAll();
      }, 1150);
    }
    function setRoute(rid) { state.routeId = rid; renderGraph(); renderTable(); renderBottom(); }
    function setStageFilter(sf) { state.stageFilter = sf; renderEncyclopedia(); }
    function onSearch() { state.search = document.getElementById("search-box").value; applyGraphHighlight(); renderTable(); renderBottom(); }
    function toggleOnlyActive() { state.onlyActive = !state.onlyActive; renderTable(); }
    function toggleQuiet() { state.hideQuiet = !state.hideQuiet; applyGraphHighlight(); renderTable(); }
    function toggleCompanyNoise() { state.includeCompany = !state.includeCompany; renderAll(); }
    function selectNode(nid) { state.selectedId = nid; applyGraphHighlight(); renderInspector(); renderTable(); }
    function focusOnMap(nid) { selectNode(nid); document.getElementById("map-shell").scrollIntoView({ behavior: "smooth", block: "center" }); }
    function zoomBy(f) { const cx = 680, cy = 340, wx = (cx - state.view.x) / state.view.k, wy = (cy - state.view.y) / state.view.k, nk = Math.max(0.55, Math.min(2.4, state.view.k * f)); state.view.x = cx - wx * nk; state.view.y = cy - wy * nk; state.view.k = nk; applyViewportTransform(); }
    function resetView() { state.view = { x: 0, y: 0, k: 1 }; applyViewportTransform(); }
    function resetPositions() { state.pos = computeDefaultPositions(); resetView(); renderGraph(); }
    function toggleTheme() { const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark"; document.documentElement.setAttribute("data-theme", next); try { localStorage.setItem("er_tracker_theme", next); localStorage.setItem("event_radar_theme", next); } catch (_) {} }
    function exportCsv() {
      const { frame, byNode } = state.comp;
      const q = v => `"${String(v == null ? "" : v).replace(/"/g, '""')}"`;
      const lines = [["时间锚点","环节","申万行业","影响权重","方向状态","实时参考行情","核心瓶颈","最新动态"].map(q).join(",")];
      for (const n of CHAIN.nodes) {
        const st = byNode[n.id];
        if (!st) continue;
        lines.push([frame ? frame.label : "", n.name, n.sw_sector, st.impact.signedLabel || "0", st.impact.regime, st.priceDisplay, n.bottleneck || "", st.events[0] ? st.events[0].summary : ""].map(q).join(","));
      }
      const blob = new Blob(["\uFEFF" + lines.join("\n")], { type: "text/csv;charset=utf-8;" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a"); a.href = url; a.download = `event-radar-chain-${CHAIN.id}-${frame ? frame.date : "snapshot"}.csv`;
      document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000);
    }

    try {
      const saved = localStorage.getItem("event_radar_theme") || localStorage.getItem("er_tracker_theme");
      if (saved === "light" || saved === "dark") document.documentElement.setAttribute("data-theme", saved);
    } catch (_) {}

    const dLen = (CHAIN.daily_frames || []).length, sLen = (CHAIN.session_frames || []).length;
    state.gran = (dLen <= 3 && sLen >= 2) ? "session" : "daily";
    state.frameIdx = Math.max(0, curFrames().length - 1);
    state.pos = computeDefaultPositions();
    renderStaticChrome();
    bindMapInteractions();
    renderAll();
  </script>
</body>
</html>
"""


def _write_clean(store: JsonlArchiveStore, path: Path, content: str, ctx: str) -> None:
    store.guard.assert_clean(content, context=ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def build_chain_pages(
    store: JsonlArchiveStore,
    chains_payload: list[dict[str, Any]],
    quotes_count: int = 0,
) -> dict[str, Any]:
    """Generate `chains.html` directory and per-chain deep explainer sub-pages under `chains/`."""
    generated_at = now_utc8_iso()
    catalog_items = build_chain_catalog_meta(chains_payload)

    catalog_bundle = {
        "schema_version": "chains-catalog-v1",
        "generated_at": generated_at,
        "quotes_count": quotes_count,
        "chains": catalog_items,
    }
    cat_blob = json.dumps(catalog_bundle, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    index_html = _CHAINS_INDEX_TEMPLATE.replace("__CHAINS_CATALOG_DATA__", cat_blob)

    for target in (store.data_dir / "views" / "chains.html", store.data_dir / "docs" / "chains.html"):
        _write_clean(store, target, index_html, ctx="chains_catalog_html")

    # Group siblings by category_id
    by_cat: dict[str, list[dict[str, str]]] = {}
    for item in catalog_items:
        by_cat.setdefault(item["category_id"], []).append(
            {
                "id": item["id"],
                "icon": item["icon"],
                "short_name": item["short_name"],
            }
        )

    written_ids: list[str] = []
    for chain_ds in chains_payload:
        cid = str(chain_ds["id"])
        cat_id = str(chain_ds.get("category_id", "general"))
        page_payload = {
            "schema_version": "chain-subpage-v1",
            "generated_at": generated_at,
            "siblings": by_cat.get(cat_id, []),
            "chain": chain_ds,
        }
        page_blob = json.dumps(page_payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        title = str(chain_ds.get("short_name") or chain_ds.get("name") or cid)
        sub_html = (
            _CHAIN_SUBPAGE_TEMPLATE.replace("__CHAIN_PAGE_TITLE__", title)
            .replace("__CHAIN_PAGE_DATA__", page_blob)
        )
        for root_dir in (store.data_dir / "views" / "chains", store.data_dir / "docs" / "chains"):
            _write_clean(store, root_dir / f"{cid}.html", sub_html, ctx=f"chain_subpage:{cid}")
        written_ids.append(cid)

    # Prune stale removed chain sub-pages
    valid_names = {f"{cid}.html" for cid in written_ids}
    for root_dir in (store.data_dir / "views" / "chains", store.data_dir / "docs" / "chains"):
        if root_dir.is_dir():
            for old_f in root_dir.glob("*.html"):
                if old_f.name not in valid_names:
                    old_f.unlink(missing_ok=True)

    return {
        "chains_index": str(store.data_dir / "docs" / "chains.html"),
        "subpages_count": len(written_ids),
        "subpage_ids": written_ids,
        "catalog_items": catalog_items,
    }
