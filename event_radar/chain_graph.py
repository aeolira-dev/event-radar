"""Zero-LLM declarative industry value-chain panorama graph & behavioral inference engine.

Reads an external TOML industry topology (e.g. `rules/chain_crude_oil.toml`), binds live
UTC+8 Event Radar L0+L1 signals, runs deterministic causal propagation to estimate every
node's dynamic weight, capability ("能否做"), willingness ("愿不愿意做"), and inferred next
move, and emits a standalone zero-CDN interactive HTML5 Canvas panorama (`views/chain.html`
and `docs/chain.html`).
"""

from __future__ import annotations

import json
import math
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from event_radar.config import load_toml, project_root
from event_radar.models import L0Event, L1Fact, now_utc8, now_utc8_iso, parse_iso_utc8
from event_radar.sessions import count_completed_closes, publish_lag_hours
from event_radar.storage import JsonlArchiveStore

_ASCII_SHORT_RE = re.compile(r"^[a-z0-9_+.-]{1,5}$")


def load_chain_rules(path: Path | None = None) -> dict[str, Any]:
    target = path or (project_root() / "rules" / "chain_crude_oil.toml")
    return load_toml(target)


def _compile_node_matchers(keywords: list[str]) -> list[re.Pattern[str]]:
    patterns: list[re.Pattern[str]] = []
    for raw_kw in keywords:
        kw = str(raw_kw).strip().lower()
        if not kw:
            continue
        escaped = re.escape(kw)
        if _ASCII_SHORT_RE.match(kw):
            # Guard short ASCII tickers/resins (pp, pe, pc, abs, eva, pta, c2) against substring false positives
            patterns.append(re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", re.IGNORECASE))
        else:
            patterns.append(re.compile(escaped, re.IGNORECASE))
    return patterns


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def evaluate_chain_scenario(
    chain_cfg: dict[str, Any],
    live_signals: dict[str, dict[str, Any]],
    shocks: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Deterministically propagate shocks + live signals across nodes and infer capability & willingness."""
    sh = {
        "oil": float((shocks or {}).get("oil", 0.0)),
        "coal": float((shocks or {}).get("coal", 0.0)),
        "ngl": float((shocks or {}).get("ngl", 0.0)),
        "spot": float((shocks or {}).get("spot", 0.0)),
        "demand": float((shocks or {}).get("demand", 0.0)),
    }

    nodes_out: list[dict[str, Any]] = []
    node_map: dict[str, dict[str, Any]] = {}

    for raw in chain_cfg.get("nodes", []):
        nid = str(raw["id"])
        sens = raw.get("sensitivity", {})
        sig = live_signals.get(nid, {"news_score": 0.0, "news_heat": 0.0, "news_count": 0, "events": []})

        direct_shock = (
            sh["oil"] * float(sens.get("oil", 0.0))
            + sh["coal"] * float(sens.get("coal", 0.0))
            + sh["ngl"] * float(sens.get("ngl", 0.0))
            + sh["spot"] * float(sens.get("spot", 0.0))
            + sh["demand"] * float(sens.get("demand", 0.0))
        )
        # Mildly blend live Event Radar directional catalyst (-10..+10 scale)
        news_bias = _clamp(float(sig.get("news_score", 0.0)) * 0.12, -12.0, 12.0)
        net_impulse = direct_shock + news_bias

        base_w = float(raw.get("base_weight", 60.0))
        news_heat = min(22.0, float(sig.get("news_heat", 0.0)) * 0.35)
        shock_energy = min(26.0, abs(direct_shock) * 1.15)
        dynamic_weight = round(_clamp(base_w * 0.72 + news_heat + shock_energy, 24.0, 100.0), 1)

        pricing_power = float(raw.get("pricing_power", 0.5))
        base_cap = float(raw.get("base_capability", 75.0))
        base_will = float(raw.get("base_willingness", 65.0))

        # Capability ("能否做"): physical capacity/raw-material feasibility moves slower than profit margin
        cap_delta = net_impulse * (0.45 + 0.35 * pricing_power)
        if raw.get("kind") == "company" and direct_shock < -8.0:
            cap_delta -= abs(direct_shock + 8.0) * (0.65 - 0.35 * pricing_power)
        capability = round(_clamp(base_cap + cap_delta, 15.0, 98.0), 1)

        # Willingness ("愿不愿意做"): margin/spread incentive reacts sharply to cost vs demand
        will_delta = net_impulse * (1.55 - 0.35 * pricing_power)
        willingness = round(_clamp(base_will + will_delta, 8.0, 98.0), 1)

        # Determine behavioral quadrant & regime
        if capability >= 60.0 and willingness >= 65.0:
            quadrant = "can_and_willing"
            quadrant_zh = "能做且愿做"
        elif capability >= 60.0 and willingness < 65.0:
            quadrant = "can_not_willing"
            quadrant_zh = "能做但不愿做"
        elif capability < 60.0 and willingness >= 60.0:
            quadrant = "willing_but_constrained"
            quadrant_zh = "想做但受限"
        else:
            quadrant = "constrained_and_cautious"
            quadrant_zh = "承压收缩"

        actions_cfg = raw.get("actions", {})
        if net_impulse >= 5.5:
            regime = "扩张受益"
            inferred_action = str(actions_cfg.get("expand") or "")
        elif net_impulse <= -5.5:
            regime = "成本挤压"
            inferred_action = str(actions_cfg.get("squeeze") or "")
        elif (sh["oil"] - sh["coal"] >= 8.0) and nid in ("cto_coal_chem", "ethane_cracker", "spot_pp", "spot_pe"):
            regime = "替代红利"
            inferred_action = str(actions_cfg.get("substitute") or actions_cfg.get("expand") or "")
        else:
            regime = "均衡观望"
            inferred_action = str(actions_cfg.get("watch") or "")

        item = {
            "id": nid,
            "name": str(raw["name"]),
            "short_name": str(raw.get("short_name") or raw["name"]),
            "tier": int(raw["tier"]),
            "y_ratio": float(raw.get("y_ratio", 0.5)),
            "kind": str(raw.get("kind", "company")),
            "symbol": str(raw.get("symbol", "")),
            "etf_symbol": str(raw.get("etf_symbol", "")),
            "base_weight": base_w,
            "dynamic_weight": dynamic_weight,
            "spot_ref": str(raw.get("spot_ref", "")),
            "pricing_power": pricing_power,
            "base_capability": base_cap,
            "base_willingness": base_will,
            "capability": capability,
            "willingness": willingness,
            "quadrant": quadrant,
            "quadrant_zh": quadrant_zh,
            "net_impulse": round(net_impulse, 1),
            "regime": regime,
            "role": str(raw.get("role", "")),
            "inferred_action": inferred_action,
            "sensitivity": dict(sens),
            "actions": dict(actions_cfg),
            "news_count": int(sig.get("news_count", 0)),
            "news_score": round(float(sig.get("news_score", 0.0)), 1),
            "news_heat": round(float(sig.get("news_heat", 0.0)), 1),
            "events": list(sig.get("events", [])),
        }
        nodes_out.append(item)
        node_map[nid] = item

    edges_out: list[dict[str, Any]] = []
    for raw_e in chain_cfg.get("edges", []):
        src = str(raw_e["source"])
        tgt = str(raw_e["target"])
        coupling = float(raw_e.get("coupling", 0.5))
        src_n = node_map.get(src)
        tgt_n = node_map.get(tgt)
        flow_energy = 0.0
        if src_n and tgt_n:
            flow_energy = min(1.0, (abs(src_n["net_impulse"]) + abs(tgt_n["net_impulse"])) / 28.0)
        edges_out.append(
            {
                "source": src,
                "target": tgt,
                "coupling": coupling,
                "effective_thickness": round(coupling * (0.75 + 0.65 * flow_energy), 3),
                "relation": str(raw_e.get("relation", "cost_push")),
                "lag_days": str(raw_e.get("lag_days", "")),
                "label": str(raw_e.get("label", "")),
            }
        )

    return {
        "shocks": sh,
        "nodes": nodes_out,
        "edges": edges_out,
    }


def collect_live_chain_signals(
    store: JsonlArchiveStore,
    chain_cfg: dict[str, Any],
    lookback_days: int = 7,
    max_publish_lag_hours: float = 48.0,
    max_events_per_node: int = 8,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Bind real L0+L1 Event Radar archive records onto chain nodes using UTC+8 freshness rules."""
    all_dates = sorted(store.list_dates("l0"))
    if not all_dates:
        return {}, {"latest_date": "", "scanned_events": 0, "matched_links": 0}

    latest_date = all_dates[-1]
    start_date = (date.fromisoformat(latest_date) - timedelta(days=lookback_days)).isoformat()
    l0_list: list[L0Event] = list(store.iter_l0(date_from=start_date, date_to=latest_date))
    l1_by_id: dict[str, L1Fact] = {
        f.event_id: f for f in store.iter_l1(date_from=start_date, date_to=latest_date)
    }

    matchers = {
        str(node["id"]): _compile_node_matchers(list(node.get("keywords", [])))
        for node in chain_cfg.get("nodes", [])
    }
    signals: dict[str, dict[str, Any]] = {
        nid: {"news_score": 0.0, "news_heat": 0.0, "news_count": 0, "events": []}
        for nid in matchers
    }

    now_ref = now_utc8()
    scanned = 0
    matched_links = 0

    # Sort newest first so node event lists show freshest catalysts on top
    l0_sorted = sorted(l0_list, key=lambda e: parse_iso_utc8(e.captured_at), reverse=True)
    for ev in l0_sorted:
        fact = l1_by_id.get(ev.event_id)
        if fact is not None and fact.is_noise:
            continue
        if max_publish_lag_hours > 0 and publish_lag_hours(ev) > max_publish_lag_hours:
            continue
        scanned += 1

        summary = (fact.fact_summary.strip() if fact else "") or ev.title
        haystack = " ".join(
            [
                ev.title,
                ev.snippet,
                summary,
                " ".join(fact.entities) if fact else "",
                " ".join(fact.tags) if fact else "",
                " ".join(fact.sectors) if fact else "",
            ]
        )

        cap_dt = parse_iso_utc8(ev.captured_at)
        pub_dt = parse_iso_utc8(ev.published_at)
        sessions_k = count_completed_closes(cap_dt, now_ref)
        decay = math.pow(0.68, sessions_k)
        if decay < 0.15:
            continue

        pol = fact.fact_polarity if fact else "neutral"
        conf = fact.confirmation_level if fact else "media_reported"
        conf_w = 1.25 if conf == "official" else (0.65 if conf == "rumor_or_commentary" else 1.0)
        unexp_w = 1.3 if (fact and fact.is_unexpected) else 0.9
        base_mag = 12.0 * conf_w * unexp_w * decay

        signed_delta = 0.0
        if pol == "positive":
            signed_delta = base_mag
        elif pol == "negative":
            signed_delta = -base_mag * 1.15
        elif pol == "mixed":
            signed_delta = -base_mag * 0.15

        ev_record = {
            "event_id": ev.event_id,
            "summary": summary,
            "title": ev.title,
            "url": ev.url,
            "source": ev.source,
            "published_at": pub_dt.replace(microsecond=0).isoformat(),
            "captured_at": cap_dt.replace(microsecond=0).isoformat(),
            "polarity": pol,
            "confirmation_level": conf,
            "event_type": fact.event_type if fact else "other",
            "sessions_elapsed": sessions_k,
        }

        for nid, pats in matchers.items():
            if any(p.search(haystack) for p in pats):
                bucket = signals[nid]
                bucket["news_count"] += 1
                bucket["news_heat"] += base_mag
                bucket["news_score"] += signed_delta
                matched_links += 1
                if len(bucket["events"]) < max_events_per_node:
                    bucket["events"].append(ev_record)

    meta = {
        "latest_date": latest_date,
        "scanned_events": scanned,
        "matched_links": matched_links,
    }
    return signals, meta


_CHAIN_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>Event Radar · 产业链全景推演 Demo（原油 → 普拉司塑胶 → 下游制造）</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><text y='24' font-size='24'>🕸️</text></svg>" />
  <style>
    :root {
      --bg: #070d19;
      --card: #0f172a;
      --card-2: #162138;
      --border: #243350;
      --text: #f1f5f9;
      --muted: #94a3b8;
      --bull: #22c55e;
      --bull-soft: rgba(34, 197, 94, 0.16);
      --bear: #f87171;
      --bear-soft: rgba(248, 113, 113, 0.16);
      --warn: #fbbf24;
      --warn-soft: rgba(251, 191, 36, 0.16);
      --accent: #3b82f6;
      --accent-soft: rgba(59, 130, 246, 0.18);
      --cyan: #38bdf8;
      --purple: #a78bfa;
      --shadow: 0 4px 20px rgba(0, 0, 0, 0.45);
    }
    :root[data-theme="light"] {
      --bg: #f1f5f9;
      --card: #ffffff;
      --card-2: #f8fafc;
      --border: #cbd5e1;
      --text: #0f172a;
      --muted: #475569;
      --bull: #16a34a;
      --bull-soft: rgba(22, 163, 74, 0.13);
      --bear: #dc2626;
      --bear-soft: rgba(220, 38, 38, 0.13);
      --warn: #d97706;
      --warn-soft: rgba(217, 119, 6, 0.14);
      --accent: #2563eb;
      --accent-soft: rgba(37, 99, 235, 0.12);
      --cyan: #0284c7;
      --purple: #7c3aed;
      --shadow: 0 2px 10px rgba(15, 23, 42, 0.08);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 12px 14px 40px;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      font-size: 13.5px;
      line-height: 1.5;
      -webkit-font-smoothing: antialiased;
    }
    .wrap { max-width: 1360px; margin: 0 auto; display: flex; flex-direction: column; gap: 12px; }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 14px 16px;
      box-shadow: var(--shadow);
    }
    .topbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .brand h1 { margin: 0; font-size: 18px; font-weight: 700; letter-spacing: -0.01em; }
    .subtitle { font-size: 12px; color: var(--muted); margin-top: 3px; }
    .controls { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
    .btn, a.btn {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 6px 11px; border-radius: 8px; font-size: 12px; font-weight: 600;
      border: 1px solid var(--border); background: var(--card-2); color: var(--text);
      text-decoration: none; cursor: pointer; transition: all 0.14s ease;
    }
    .btn:hover { border-color: var(--accent); }
    .btn.active { background: var(--accent); color: #fff; border-color: var(--accent); }
    .pill {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 2px 8px; border-radius: 999px; font-size: 11.5px; font-weight: 600;
      border: 1px solid var(--border); background: var(--card-2); color: var(--text);
    }
    .pill.bull { background: var(--bull-soft); color: var(--bull); border-color: transparent; }
    .pill.bear { background: var(--bear-soft); color: var(--bear); border-color: transparent; }
    .pill.warn { background: var(--warn-soft); color: var(--warn); border-color: transparent; }
    .pill.info { background: var(--accent-soft); color: var(--accent); border-color: transparent; }
    .scenario-bar {
      display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 10px;
      padding-top: 10px; border-top: 1px solid var(--border);
    }
    .scenario-desc { font-size: 12px; color: var(--cyan); margin-top: 6px; }
    .sliders {
      display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 10px;
      margin-top: 10px; padding: 10px 12px; border-radius: 10px;
      background: var(--card-2); border: 1px solid var(--border);
    }
    @media (max-width: 960px) { .sliders { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    @media (max-width: 560px) { .sliders { grid-template-columns: 1fr; } }
    .sl-box { display: flex; flex-direction: column; gap: 4px; }
    .sl-head { display: flex; justify-content: space-between; font-size: 12px; font-weight: 600; }
    .sl-val { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    input[type="range"] { width: 100%; accent-color: var(--accent); cursor: pointer; }
    .workspace {
      display: grid; grid-template-columns: minmax(0, 1fr) 370px; gap: 12px; align-items: stretch;
    }
    @media (max-width: 1024px) { .workspace { grid-template-columns: 1fr; } }
    .canvas-card { padding: 12px; display: flex; flex-direction: column; gap: 8px; }
    .canvas-toolbar {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;
    }
    .legend { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; font-size: 11.5px; color: var(--muted); }
    .dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 4px; vertical-align: -1px; }
    .canvas-stage {
      position: relative; width: 100%; height: 720px;
      border-radius: 11px; overflow: hidden;
      border: 1px solid var(--border);
      background: radial-gradient(circle at 50% 45%, rgba(59,130,246,0.06), transparent 72%), var(--bg);
    }
    canvas#chain-canvas { width: 100%; height: 100%; display: block; cursor: grab; }
    canvas#chain-canvas:active { cursor: grabbing; }
    .tooltip {
      position: absolute; pointer-events: none; display: none; z-index: 10;
      max-width: 280px; padding: 9px 11px; border-radius: 9px;
      background: rgba(15, 23, 42, 0.95); color: #f8fafc;
      border: 1px solid #3b82f6; box-shadow: 0 8px 24px rgba(0,0,0,0.45);
      font-size: 12px; line-height: 1.45;
    }
    .inspector { display: flex; flex-direction: column; gap: 10px; max-height: 788px; overflow-y: auto; }
    .ins-head { border-bottom: 1px solid var(--border); padding-bottom: 10px; }
    .ins-title { font-size: 16px; font-weight: 700; display: flex; align-items: center; justify-content: space-between; gap: 6px; }
    .ins-sub { font-size: 12px; color: var(--muted); margin-top: 3px; }
    .meter-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
    .meter {
      background: var(--card-2); border: 1px solid var(--border); border-radius: 10px; padding: 9px 10px;
    }
    .meter-label { font-size: 11.5px; color: var(--muted); display: flex; justify-content: space-between; }
    .meter-num { font-size: 19px; font-weight: 700; font-variant-numeric: tabular-nums; margin: 2px 0 4px; }
    .bar-bg { height: 7px; border-radius: 999px; background: rgba(148,163,184,0.2); overflow: hidden; }
    .bar-fill { height: 100%; border-radius: 999px; transition: width 0.2s ease; }
    .action-box {
      padding: 10px 12px; border-radius: 10px;
      border-left: 3px solid var(--accent); background: var(--accent-soft);
      font-size: 12.5px;
    }
    .neighbor-list { display: flex; flex-direction: column; gap: 5px; }
    .neighbor-btn {
      display: flex; align-items: center; justify-content: space-between; gap: 8px;
      width: 100%; text-align: left; padding: 6px 9px; border-radius: 8px;
      border: 1px solid var(--border); background: var(--card-2); color: var(--text);
      font-size: 12px; cursor: pointer;
    }
    .neighbor-btn:hover { border-color: var(--accent); }
    .ev-mini {
      padding: 7px 9px; border-radius: 8px; background: var(--card-2); border: 1px solid var(--border);
      font-size: 12px;
    }
    .ev-mini a { color: var(--text); text-decoration: none; font-weight: 600; }
    .ev-mini a:hover { color: var(--accent); }
    .quad-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; margin-top: 10px; }
    @media (max-width: 960px) { .quad-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    @media (max-width: 560px) { .quad-grid { grid-template-columns: 1fr; } }
    .quad-col {
      background: var(--card-2); border: 1px solid var(--border); border-radius: 10px; padding: 10px;
      display: flex; flex-direction: column; gap: 6px;
    }
    .quad-head { font-weight: 700; font-size: 13px; display: flex; justify-content: space-between; align-items: center; }
    .quad-item {
      padding: 6px 8px; border-radius: 7px; border: 1px solid var(--border); background: var(--card);
      cursor: pointer; font-size: 12px; transition: border-color 0.12s;
    }
    .quad-item:hover { border-color: var(--accent); }
    .blueprint {
      display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; margin-top: 10px;
    }
    @media (max-width: 820px) { .blueprint { grid-template-columns: 1fr; } }
    .bp-box { background: var(--card-2); border: 1px solid var(--border); border-radius: 10px; padding: 11px 12px; font-size: 12.5px; }
    .bp-box h3 { margin: 0 0 6px; font-size: 13.5px; }
    .c-bull { color: var(--bull); }
    .c-bear { color: var(--bear); }
    .c-warn { color: var(--warn); }
    .c-muted { color: var(--muted); }
    .footer { text-align: center; font-size: 12px; color: var(--muted); padding-top: 4px; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <div class="topbar">
        <div class="brand">
          <h1>🕸️ 产业链全景推演 Demo · 原油 → 炼化/煤化工 → 普拉司塑胶 → 下游制造</h1>
          <div class="subtitle" id="header-sub"></div>
        </div>
        <div class="controls">
          <a class="btn" href="./index.html">📊 分行业情绪面板</a>
          <a class="btn" href="./tracker.html">📋 生产路径大表</a>
          <button class="btn" type="button" onclick="resetShocks()">↺ 恢复实时态</button>
          <button class="btn" type="button" onclick="toggleTheme()">🌓 明暗切换</button>
        </div>
      </div>

      <div class="scenario-bar" id="scenario-bar"></div>
      <div class="scenario-desc" id="scenario-desc"></div>

      <div class="sliders">
        <div class="sl-box">
          <div class="sl-head"><span>🛢️ 布伦特原油 Δ%</span><span id="val-oil" class="sl-val">0%</span></div>
          <input id="sl-oil" type="range" min="-25" max="25" step="1" value="0" oninput="onSlider()" />
        </div>
        <div class="sl-box">
          <div class="sl-head"><span>🪨 国内动力煤 Δ%</span><span id="val-coal" class="sl-val">0%</span></div>
          <input id="sl-coal" type="range" min="-20" max="20" step="1" value="0" oninput="onSlider()" />
        </div>
        <div class="sl-box">
          <div class="sl-head"><span>⛽ 美乙烷/丙烷 Δ%</span><span id="val-ngl" class="sl-val">0%</span></div>
          <input id="sl-ngl" type="range" min="-20" max="20" step="1" value="0" oninput="onSlider()" />
        </div>
        <div class="sl-box">
          <div class="sl-head"><span>📦 普拉司塑胶现货 Δ%</span><span id="val-spot" class="sl-val">0%</span></div>
          <input id="sl-spot" type="range" min="-15" max="15" step="1" value="0" oninput="onSlider()" />
        </div>
        <div class="sl-box">
          <div class="sl-head"><span>🏭 下游终端需求 Δ%</span><span id="val-demand" class="sl-val">0%</span></div>
          <input id="sl-demand" type="range" min="-20" max="20" step="1" value="0" oninput="onSlider()" />
        </div>
      </div>
    </div>

    <div class="workspace">
      <div class="card canvas-card">
        <div class="canvas-toolbar">
          <div class="controls" id="focus-bar">
            <button class="btn active" id="foc-all" type="button" onclick="setFocus('all')">全景 24 节点</button>
            <button class="btn" id="foc-oil_coal" type="button" onclick="setFocus('oil_coal')">油煤替代博弈</button>
            <button class="btn" id="foc-plasway" type="button" onclick="setFocus('plasway')">普拉司塑胶主线</button>
            <button class="btn" id="foc-heavy" type="button" onclick="setFocus('heavy')">高权重核心</button>
          </div>
          <div class="controls">
            <button class="btn" type="button" onclick="zoomBy(1.15)">＋</button>
            <button class="btn" type="button" onclick="zoomBy(0.87)">－</button>
            <button class="btn" type="button" onclick="resetCamera()">复位视图</button>
          </div>
        </div>
        <div class="legend">
          <span><b>点越大</b> = 当前权重越高</span>
          <span><b>线越粗</b> = 上下游耦合越密</span>
          <span><i class="dot" style="background:#22c55e;"></i>扩张受益 / 能做且愿做</span>
          <span><i class="dot" style="background:#f87171;"></i>成本挤压 / 承压收缩</span>
          <span><i class="dot" style="background:#fbbf24;"></i>替代红利 / 博弈观望</span>
          <span>💡 悬停高亮传导链 · 点击节点拆解「能否做/愿不愿意做」· 可拖拽节点</span>
        </div>
        <div class="canvas-stage" id="canvas-stage">
          <canvas id="chain-canvas"></canvas>
          <div id="tooltip" class="tooltip"></div>
        </div>
      </div>

      <div class="card inspector" id="inspector"></div>
    </div>

    <div class="card">
      <div class="topbar">
        <div>
          <h2 style="margin:0;font-size:15.5px;">🧭 全链「能否做 × 愿不愿意做」四象限实时推演矩阵</h2>
          <div class="subtitle">拖动上方冲击滑块或切换情景，即时观察全产业链各节点行动意图切换（点击任意卡片可在图谱中定位）</div>
        </div>
        <div id="summary-badges" class="controls"></div>
      </div>
      <div class="quad-grid" id="quad-grid"></div>
    </div>

    <div class="card">
      <h2 style="margin:0;font-size:15px;">🧩 从原油 Demo 到实战：接入普拉司报价 & 一键复制到任意行业</h2>
      <div class="blueprint">
        <div class="bp-box">
          <h3>1. 价格与库存层（如普拉司东莞报价）</h3>
          <div class="c-muted">每日自动采集或导入 PP / PE / ABS / PC / EVA 现货挂牌价、石化出厂价与库存周转天数，替代手动滑块，自动计算「油头 vs 煤头 vs PDH」真实单吨价差。</div>
        </div>
        <div class="bp-box">
          <h3>2. 企业能力与意愿层（财报 + 装置负荷）</h3>
          <div class="c-muted">用现金流/负债率/在建产能刻画「能否做」，用当前毛利分位/行业开工率/订单能见度刻画「愿不愿意做」，提前识别检修挺价、拒买去库与扩产抢份额拐点。</div>
        </div>
        <div class="bp-box">
          <h3>3. 声明式 TOML 零代码跨行业复用</h3>
          <div class="c-muted">本全景引擎全部拓扑外置于 <code>rules/chain_crude_oil.toml</code>，已直连 Event Radar 实时新闻催化。克隆一份 TOML 即可扩展到「AI算力光模块」「半导体晶圆」「锂电储能」全景图。</div>
        </div>
      </div>
    </div>

    <div class="footer" id="footer-meta"></div>
  </div>

  <script>
    const CHAIN = __CHAIN_GRAPH_DATA__;
    const FOCUS_GROUPS = {
      oil_coal: new Set(["brent_crude", "thermal_coal", "us_ngl_ethane", "cnooc", "shenhua", "oil_refining", "cto_coal_chem", "ethane_cracker", "pdh_propane", "spot_pp", "spot_pe"]),
      plasway: new Set(["brent_crude", "oil_refining", "cto_coal_chem", "pdh_propane", "spot_pp", "spot_pe", "spot_abs", "spot_pc_mdi", "kingfa", "dongguan_molding", "appliances", "auto_ev", "packaging_textile"])
    };

    const state = {
      scenarioId: "live",
      shocks: { oil: 0, coal: 0, ngl: 0, spot: 0, demand: 0 },
      focus: "all",
      selectedId: "cto_coal_chem",
      hoverId: null,
      cam: { x: 0, y: 0, scale: 1 },
      pos: {},
      evalNodes: [],
      evalEdges: [],
      nodeMap: {}
    };

    function esc(s) {
      return String(s || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    }
    function safeUrl(u) {
      const s = String(u || "").trim();
      return /^https?:\/\//i.test(s) ? s : "#";
    }
    function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

    function evalGraph() {
      const sh = state.shocks;
      const nodes = [];
      const nmap = {};
      for (const raw of CHAIN.nodes) {
        const s = raw.sensitivity || {};
        const direct = sh.oil * (s.oil || 0) + sh.coal * (s.coal || 0) + sh.ngl * (s.ngl || 0) + sh.spot * (s.spot || 0) + sh.demand * (s.demand || 0);
        const newsBias = clamp((raw.news_score || 0) * 0.12, -12, 12);
        const net = direct + newsBias;
        const newsHeat = Math.min(22, (raw.news_heat || 0) * 0.35);
        const shockEnergy = Math.min(26, Math.abs(direct) * 1.15);
        const dynW = Math.round(clamp((raw.base_weight || 60) * 0.72 + newsHeat + shockEnergy, 24, 100) * 10) / 10;

        const pp = raw.pricing_power || 0.5;
        let capDelta = net * (0.45 + 0.35 * pp);
        if (raw.kind === "company" && direct < -8) capDelta -= Math.abs(direct + 8) * (0.65 - 0.35 * pp);
        const capability = Math.round(clamp((raw.base_capability || 75) + capDelta, 15, 98) * 10) / 10;
        const willDelta = net * (1.55 - 0.35 * pp);
        const willingness = Math.round(clamp((raw.base_willingness || 65) + willDelta, 8, 98) * 10) / 10;

        let quadrant = "constrained_and_cautious", quadrant_zh = "承压收缩";
        if (capability >= 60 && willingness >= 65) { quadrant = "can_and_willing"; quadrant_zh = "能做且愿做"; }
        else if (capability >= 60 && willingness < 65) { quadrant = "can_not_willing"; quadrant_zh = "能做但不愿做"; }
        else if (capability < 60 && willingness >= 60) { quadrant = "willing_but_constrained"; quadrant_zh = "想做但受限"; }

        const act = raw.actions || {};
        let regime = "均衡观望", inferred = act.watch || "";
        if (net >= 5.5) { regime = "扩张受益"; inferred = act.expand || ""; }
        else if (net <= -5.5) { regime = "成本挤压"; inferred = act.squeeze || ""; }
        else if ((sh.oil - sh.coal >= 8) && ["cto_coal_chem", "ethane_cracker", "spot_pp", "spot_pe"].includes(raw.id)) {
          regime = "替代红利"; inferred = act.substitute || act.expand || "";
        }

        const n = {
          ...raw,
          dynamic_weight: dynW,
          capability,
          willingness,
          quadrant,
          quadrant_zh,
          net_impulse: Math.round(net * 10) / 10,
          regime,
          inferred_action: inferred,
          radius: 14 + ((dynW - 24) / 76) * 17
        };
        nodes.push(n);
        nmap[n.id] = n;
      }

      const edges = CHAIN.edges.map(e => {
        const sn = nmap[e.source], tn = nmap[e.target];
        const flow = (sn && tn) ? Math.min(1, (Math.abs(sn.net_impulse) + Math.abs(tn.net_impulse)) / 28) : 0;
        return {
          ...e,
          flow_energy: flow,
          line_width: 1.2 + e.coupling * (3.2 + 3.4 * flow)
        };
      });

      state.evalNodes = nodes;
      state.evalEdges = edges;
      state.nodeMap = nmap;
    }

    function initLayout(w, h) {
      const padX = 72, padY = 58;
      const tierX = {};
      for (const t of CHAIN.tiers) tierX[t.index] = padX + t.x_ratio * (w - padX * 2);
      for (const n of CHAIN.nodes) {
        if (!state.pos[n.id]) {
          state.pos[n.id] = {
            x: tierX[n.tier] || w * 0.5,
            y: padY + (n.y_ratio || 0.5) * (h - padY * 2)
          };
        }
      }
    }

    function nodeColor(n) {
      if (n.regime === "扩张受益" || n.quadrant === "can_and_willing") return "#22c55e";
      if (n.regime === "成本挤压" || n.quadrant === "constrained_and_cautious") return "#f87171";
      if (n.regime === "替代红利" || n.quadrant === "can_not_willing") return "#fbbf24";
      return "#38bdf8";
    }

    function edgeColor(e) {
      if (e.relation === "substitute_benefit" || e.relation === "profit_lift") return "#22c55e";
      if (e.relation === "demand_pull") return "#38bdf8";
      if (e.relation === "logistics") return "#a78bfa";
      return state.shocks.oil > 4 || state.shocks.spot > 4 ? "#f87171" : "#fbbf24";
    }

    function isNodeVisible(n) {
      if (state.focus === "all") return true;
      if (state.focus === "heavy") return n.dynamic_weight >= 62 || n.id === state.selectedId;
      const grp = FOCUS_GROUPS[state.focus];
      return grp ? grp.has(n.id) : true;
    }

    function connectedSet(targetId) {
      if (!targetId) return null;
      const set = new Set([targetId]);
      for (const e of state.evalEdges) {
        if (e.source === targetId) set.add(e.target);
        if (e.target === targetId) set.add(e.source);
      }
      return set;
    }

    // ---- High-DPI Canvas Renderer with Animated Signal Flow ----
    const canvas = document.getElementById("chain-canvas");
    const ctx = canvas.getContext("2d");
    const stage = document.getElementById("canvas-stage");
    let animPhase = 0;

    function resizeCanvas() {
      const rect = stage.getBoundingClientRect();
      const dpr = Math.min(2, window.devicePixelRatio || 1);
      canvas.width = Math.max(320, Math.floor(rect.width * dpr));
      canvas.height = Math.max(420, Math.floor(rect.height * dpr));
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      initLayout(rect.width, rect.height);
    }

    function toWorld(sx, sy) {
      return {
        x: (sx - state.cam.x) / state.cam.scale,
        y: (sy - state.cam.y) / state.cam.scale
      };
    }

    function drawFrame() {
      const rect = stage.getBoundingClientRect();
      const w = rect.width, h = rect.height;
      const isLight = document.documentElement.getAttribute("data-theme") === "light";
      ctx.clearRect(0, 0, w, h);

      ctx.save();
      ctx.translate(state.cam.x, state.cam.y);
      ctx.scale(state.cam.scale, state.cam.scale);

      // Subtle tier backdrop columns & top labels
      const padX = 72;
      for (const t of CHAIN.tiers) {
        const tx = padX + t.x_ratio * (w - padX * 2);
        ctx.strokeStyle = isLight ? "rgba(15,23,42,0.08)" : "rgba(148,163,184,0.10)";
        ctx.lineWidth = 1;
        ctx.setLineDash([4, 6]);
        ctx.beginPath();
        ctx.moveTo(tx, 34);
        ctx.lineTo(tx, h - 18);
        ctx.stroke();
        ctx.setLineDash([]);

        ctx.fillStyle = isLight ? "#475569" : "#94a3b8";
        ctx.font = "600 11.5px -apple-system, BlinkMacSystemFont, 'PingFang SC', sans-serif";
        ctx.textAlign = "center";
        ctx.fillText(t.name, tx, 22);
      }

      const activeId = state.hoverId || state.selectedId;
      const hlSet = connectedSet(activeId);

      // Draw weighted curved edges + animated transmission pulses
      for (const e of state.evalEdges) {
        const sn = state.nodeMap[e.source], tn = state.nodeMap[e.target];
        if (!sn || !tn || !isNodeVisible(sn) || !isNodeVisible(tn)) continue;
        const p1 = state.pos[e.source], p2 = state.pos[e.target];
        if (!p1 || !p2) continue;

        const isHl = !hlSet || (e.source === activeId || e.target === activeId);
        const col = edgeColor(e);
        const mx = (p1.x + p2.x) * 0.5;
        const cp1x = mx, cp1y = p1.y;
        const cp2x = mx, cp2y = p2.y;

        ctx.save();
        ctx.globalAlpha = isHl ? (0.42 + 0.45 * e.coupling) : 0.10;
        ctx.strokeStyle = col;
        ctx.lineWidth = e.line_width;
        ctx.beginPath();
        ctx.moveTo(p1.x, p1.y);
        ctx.bezierCurveTo(cp1x, cp1y, cp2x, cp2y, p2.x, p2.y);
        ctx.stroke();

        // Animated flow dot along highlighted or high-energy edges
        if (isHl && (e.flow_energy > 0.12 || e.source === activeId || e.target === activeId)) {
          const t = (animPhase * (0.45 + e.coupling * 0.45) + (e.coupling * 3.7)) % 1;
          const u = 1 - t;
          const bx = u*u*u*p1.x + 3*u*u*t*cp1x + 3*u*t*t*cp2x + t*t*t*p2.x;
          const by = u*u*u*p1.y + 3*u*u*t*cp1y + 3*u*t*t*cp2y + t*t*t*p2.y;
          ctx.globalAlpha = 0.95;
          ctx.fillStyle = col;
          ctx.beginPath();
          ctx.arc(bx, by, 2.2 + e.coupling * 2.2, 0, Math.PI * 2);
          ctx.fill();
        }
        ctx.restore();
      }

      // Draw weighted nodes
      for (const n of state.evalNodes) {
        if (!isNodeVisible(n)) continue;
        const p = state.pos[n.id];
        if (!p) continue;
        const isSel = n.id === state.selectedId;
        const isHov = n.id === state.hoverId;
        const dimmed = hlSet && !hlSet.has(n.id);
        const col = nodeColor(n);

        ctx.save();
        ctx.globalAlpha = dimmed ? 0.22 : 1.0;

        // Outer pulse halo for selected or high-impulse nodes
        if (isSel || isHov || Math.abs(n.net_impulse) >= 6 || n.news_count > 0) {
          const pulse = 4 + Math.sin(animPhase * 4) * 2;
          ctx.beginPath();
          ctx.arc(p.x, p.y, n.radius + (isSel ? 8 : pulse), 0, Math.PI * 2);
          ctx.fillStyle = col;
          ctx.globalAlpha = dimmed ? 0.05 : (isSel ? 0.24 : 0.13);
          ctx.fill();
          ctx.globalAlpha = dimmed ? 0.22 : 1.0;
        }

        // Main node disc
        ctx.beginPath();
        ctx.arc(p.x, p.y, n.radius, 0, Math.PI * 2);
        ctx.fillStyle = isLight ? "#ffffff" : "#111b30";
        ctx.fill();
        ctx.lineWidth = isSel ? 3.5 : (isHov ? 2.8 : 2.2);
        ctx.strokeStyle = col;
        ctx.stroke();

        // Inner weight fill ring
        ctx.beginPath();
        ctx.arc(p.x, p.y, Math.max(4, n.radius - 5), -Math.PI / 2, -Math.PI / 2 + (Math.PI * 2 * (n.willingness / 100)));
        ctx.strokeStyle = col;
        ctx.globalAlpha = dimmed ? 0.15 : 0.45;
        ctx.lineWidth = 3;
        ctx.stroke();
        ctx.globalAlpha = dimmed ? 0.22 : 1.0;

        // Weight / impulse number inside circle
        ctx.fillStyle = isLight ? "#0f172a" : "#f8fafc";
        ctx.font = `700 ${n.radius >= 26 ? 12 : 10.5}px ui-monospace, SFMono-Regular, Menlo, monospace`;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        const centerTxt = Math.abs(n.net_impulse) >= 0.5
          ? `${n.net_impulse > 0 ? "+" : ""}${Math.round(n.net_impulse)}`
          : `${Math.round(n.dynamic_weight)}`;
        ctx.fillText(centerTxt, p.x, p.y);

        // Live news count badge dot
        if (n.news_count > 0) {
          const bx = p.x + n.radius * 0.72, by = p.y - n.radius * 0.72;
          ctx.beginPath();
          ctx.arc(bx, by, 8, 0, Math.PI * 2);
          ctx.fillStyle = "#3b82f6";
          ctx.fill();
          ctx.fillStyle = "#ffffff";
          ctx.font = "700 9.5px sans-serif";
          ctx.fillText(n.news_count > 9 ? "9+" : String(n.news_count), bx, by + 0.5);
        }

        // Crisp label below circle
        ctx.fillStyle = isLight ? "#0f172a" : "#f1f5f9";
        ctx.font = `${isSel ? "700" : "600"} 11.5px -apple-system, BlinkMacSystemFont, 'PingFang SC', sans-serif`;
        ctx.textBaseline = "top";
        ctx.fillText(n.short_name, p.x, p.y + n.radius + 5);

        ctx.restore();
      }

      ctx.restore();
      animPhase += 0.008;
      requestAnimationFrame(drawFrame);
    }

    // ---- Pointer Interaction (Hit-test, Drag Node, Pan, Zoom) ----
    let dragNodeId = null, isPanning = false, dragMoved = false, lastPx = 0, lastPy = 0;

    function hitNode(sx, sy) {
      const pt = toWorld(sx, sy);
      for (let i = state.evalNodes.length - 1; i >= 0; i--) {
        const n = state.evalNodes[i];
        if (!isNodeVisible(n)) continue;
        const p = state.pos[n.id];
        if (!p) continue;
        const dx = pt.x - p.x, dy = pt.y - p.y;
        if (dx * dx + dy * dy <= (n.radius + 5) * (n.radius + 5)) return n;
      }
      return null;
    }

    canvas.addEventListener("mousedown", e => {
      const rect = canvas.getBoundingClientRect();
      const sx = e.clientX - rect.left, sy = e.clientY - rect.top;
      lastPx = sx; lastPy = sy; dragMoved = false;
      const hit = hitNode(sx, sy);
      if (hit) dragNodeId = hit.id;
      else isPanning = true;
    });

    window.addEventListener("mousemove", e => {
      const rect = canvas.getBoundingClientRect();
      const sx = e.clientX - rect.left, sy = e.clientY - rect.top;
      if (dragNodeId) {
        dragMoved = true;
        const pt = toWorld(sx, sy);
        state.pos[dragNodeId] = { x: pt.x, y: pt.y };
        return;
      }
      if (isPanning) {
        dragMoved = true;
        state.cam.x += (sx - lastPx);
        state.cam.y += (sy - lastPy);
        lastPx = sx; lastPy = sy;
        return;
      }
      if (sx >= 0 && sy >= 0 && sx <= rect.width && sy <= rect.height) {
        const hit = hitNode(sx, sy);
        state.hoverId = hit ? hit.id : null;
        canvas.style.cursor = hit ? "pointer" : "grab";
        const tip = document.getElementById("tooltip");
        if (hit) {
          tip.style.display = "block";
          tip.style.left = Math.min(rect.width - 286, sx + 14) + "px";
          tip.style.top = Math.max(10, Math.min(rect.height - 120, sy - 10)) + "px";
          tip.innerHTML = `
            <div style="font-weight:700;margin-bottom:3px;">${esc(hit.name)}</div>
            <div style="color:#94a3b8;font-size:11px;">${esc(hit.symbol)} · ${esc(hit.spot_ref)}</div>
            <div style="margin-top:4px;">权重 <b>${hit.dynamic_weight}</b> · 能否做 <b>${hit.capability}</b> · 愿做 <b>${hit.willingness}</b></div>
            <div style="margin-top:3px;color:#38bdf8;">${esc(hit.quadrant_zh)}（${esc(hit.regime)}）</div>
          `;
        } else {
          tip.style.display = "none";
        }
      }
    });

    window.addEventListener("mouseup", e => {
      if (dragNodeId && !dragMoved) {
        selectNode(dragNodeId);
      } else if (!dragNodeId && !dragMoved) {
        const rect = canvas.getBoundingClientRect();
        const sx = e.clientX - rect.left, sy = e.clientY - rect.top;
        if (sx >= 0 && sy >= 0 && sx <= rect.width && sy <= rect.height) {
          const hit = hitNode(sx, sy);
          if (hit) selectNode(hit.id);
        }
      }
      dragNodeId = null;
      isPanning = false;
    });

    canvas.addEventListener("wheel", e => {
      e.preventDefault();
      zoomBy(e.deltaY < 0 ? 1.09 : 0.92);
    }, { passive: false });

    function zoomBy(factor) {
      const rect = stage.getBoundingClientRect();
      const cx = rect.width / 2, cy = rect.height / 2;
      const next = clamp(state.cam.scale * factor, 0.55, 2.2);
      const ratio = next / state.cam.scale;
      state.cam.x = cx - (cx - state.cam.x) * ratio;
      state.cam.y = cy - (cy - state.cam.y) * ratio;
      state.cam.scale = next;
    }

    function resetCamera() {
      state.cam = { x: 0, y: 0, scale: 1 };
      state.pos = {};
      resizeCanvas();
    }

    // ---- UI Renderers ----
    function renderScenarios() {
      const bar = document.getElementById("scenario-bar");
      bar.innerHTML = `<span style="font-size:12px;font-weight:700;color:var(--muted);">⚡ 一键推演情景：</span>` +
        CHAIN.scenarios.map(sc =>
          `<button type="button" class="btn ${state.scenarioId === sc.id ? "active" : ""}" onclick="applyScenario('${esc(sc.id)}')">${esc(sc.name)}</button>`
        ).join("");
      const activeSc = CHAIN.scenarios.find(s => s.id === state.scenarioId);
      document.getElementById("scenario-desc").textContent = activeSc
        ? `当前情景：${activeSc.desc}`
        : `当前情景：自定义滑块推演（原油 ${state.shocks.oil >= 0 ? "+" : ""}${state.shocks.oil}% · 煤炭 ${state.shocks.coal >= 0 ? "+" : ""}${state.shocks.coal}% · 轻烃 ${state.shocks.ngl >= 0 ? "+" : ""}${state.shocks.ngl}% · 现货 ${state.shocks.spot >= 0 ? "+" : ""}${state.shocks.spot}% · 需求 ${state.shocks.demand >= 0 ? "+" : ""}${state.shocks.demand}%）`;
    }

    function syncSliders() {
      for (const k of ["oil", "coal", "ngl", "spot", "demand"]) {
        const v = state.shocks[k];
        document.getElementById("sl-" + k).value = String(v);
        const el = document.getElementById("val-" + k);
        el.textContent = `${v > 0 ? "+" : ""}${v}%`;
        el.className = "sl-val " + (v > 0 ? "c-bull" : (v < 0 ? "c-bear" : "c-muted"));
      }
    }

    function applyScenario(id) {
      const sc = CHAIN.scenarios.find(s => s.id === id);
      if (!sc) return;
      state.scenarioId = id;
      state.shocks = { ...sc.shocks };
      syncSliders();
      recomputeAll();
    }

    function resetShocks() {
      applyScenario("live");
    }

    function onSlider() {
      state.scenarioId = "custom";
      for (const k of ["oil", "coal", "ngl", "spot", "demand"]) {
        state.shocks[k] = Number(document.getElementById("sl-" + k).value || 0);
      }
      syncSliders();
      recomputeAll();
    }

    function setFocus(foc) {
      state.focus = foc;
      for (const k of ["all", "oil_coal", "plasway", "heavy"]) {
        document.getElementById("foc-" + k).classList.toggle("active", k === foc);
      }
    }

    function selectNode(id, scrollToGraph) {
      state.selectedId = id;
      renderInspector();
      if (scrollToGraph) {
        const ws = document.getElementById("canvas-stage");
        if (ws) ws.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    }

    function renderInspector() {
      const box = document.getElementById("inspector");
      const n = state.nodeMap[state.selectedId] || state.evalNodes[0];
      if (!n) { box.innerHTML = "<div class='c-muted'>暂无节点数据</div>"; return; }

      const pillCls = n.quadrant === "can_and_willing" ? "bull"
        : (n.quadrant === "constrained_and_cautious" ? "bear" : "warn");
      const upstream = state.evalEdges.filter(e => e.target === n.id).sort((a, b) => b.coupling - a.coupling);
      const downstream = state.evalEdges.filter(e => e.source === n.id).sort((a, b) => b.coupling - a.coupling);

      const upHtml = upstream.length ? upstream.map(e => {
        const sn = state.nodeMap[e.source];
        return `<button type="button" class="neighbor-btn" onclick="selectNode('${esc(e.source)}')">
          <span>⬅️ <b>${esc(sn ? sn.short_name : e.source)}</b> <span class="c-muted">(${esc(e.label)})</span></span>
          <span class="pill">耦合 ${Math.round(e.coupling * 100)}% · ${esc(e.lag_days)}</span>
        </button>`;
      }).join("") : `<div class="c-muted" style="font-size:12px;">源头定价节点（受全球宏观/供需直接驱动）</div>`;

      const downHtml = downstream.length ? downstream.map(e => {
        const tn = state.nodeMap[e.target];
        return `<button type="button" class="neighbor-btn" onclick="selectNode('${esc(e.target)}')">
          <span>➡️ <b>${esc(tn ? tn.short_name : e.target)}</b> <span class="c-muted">(${esc(e.label)})</span></span>
          <span class="pill">耦合 ${Math.round(e.coupling * 100)}% · ${esc(e.lag_days)}</span>
        </button>`;
      }).join("") : `<div class="c-muted" style="font-size:12px;">终端消费引擎（直连社零/政策/出口需求）</div>`;

      const evHtml = (n.events && n.events.length) ? n.events.slice(0, 5).map(ev => {
        const icon = ev.polarity === "positive" ? "🟢" : (ev.polarity === "negative" ? "🔴" : (ev.polarity === "mixed" ? "🟡" : "⚪"));
        const ts = String(ev.captured_at || "").slice(5, 16).replace("T", " ");
        return `<div class="ev-mini">
          <a href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${icon} ${esc(ev.summary || ev.title)}</a>
          <div class="c-muted" style="font-size:11px;margin-top:2px;">🕒 ${esc(ts)} UTC+8 · ${esc(ev.source)}</div>
        </div>`;
      }).join("") : `<div class="c-muted" style="font-size:12px;">近 7 日归档暂未直接命中该节点关键词（随每日采集持续自动挂载）</div>`;

      box.innerHTML = `
        <div class="ins-head">
          <div class="ins-title">
            <span>${esc(n.name)}</span>
            <span class="pill ${pillCls}">${esc(n.quadrant_zh)}</span>
          </div>
          <div class="ins-sub">
            代码/标尺：<code>${esc(n.symbol)}</code> · ${esc(n.spot_ref)} · 权重 <b>${n.dynamic_weight}</b>（冲击 ${n.net_impulse >= 0 ? "+" : ""}${n.net_impulse}）
          </div>
          <div class="ins-sub" style="margin-top:5px;">${esc(n.role)}</div>
        </div>

        <div class="meter-grid">
          <div class="meter">
            <div class="meter-label"><span>能否做（产能/原料/现金流）</span><span>定价权 ${Math.round(n.pricing_power * 100)}%</span></div>
            <div class="meter-num ${n.capability >= 60 ? "c-bull" : "c-bear"}">${n.capability} <span style="font-size:12px;font-weight:500;">/ 100</span></div>
            <div class="bar-bg"><div class="bar-fill" style="width:${n.capability}%;background:${n.capability >= 60 ? "var(--bull)" : "var(--bear)"};"></div></div>
          </div>
          <div class="meter">
            <div class="meter-label"><span>愿不愿意做（利润/开工意愿）</span><span>${esc(n.regime)}</span></div>
            <div class="meter-num ${n.willingness >= 65 ? "c-bull" : (n.willingness < 45 ? "c-bear" : "c-warn")}">${n.willingness} <span style="font-size:12px;font-weight:500;">/ 100</span></div>
            <div class="bar-bg"><div class="bar-fill" style="width:${n.willingness}%;background:${n.willingness >= 65 ? "var(--bull)" : (n.willingness < 45 ? "var(--bear)" : "var(--warn)")};"></div></div>
          </div>
        </div>

        <div class="action-box">
          <div style="font-weight:700;margin-bottom:3px;">💡 系统推导最可能动作</div>
          <div>${esc(n.inferred_action)}</div>
        </div>

        <div>
          <div style="font-weight:700;font-size:12.5px;margin-bottom:5px;">⬆️ 上游传导来源（谁卡我脖子 · ${upstream.length}）</div>
          <div class="neighbor-list">${upHtml}</div>
        </div>

        <div>
          <div style="font-weight:700;font-size:12.5px;margin-bottom:5px;">⬇️ 下游传导去向（谁接我报价 · ${downstream.length}）</div>
          <div class="neighbor-list">${downHtml}</div>
        </div>

        <div>
          <div style="font-weight:700;font-size:12.5px;margin-bottom:5px;">📰 关联 Event Radar 实时新闻（${n.news_count} 条）</div>
          <div class="neighbor-list">${evHtml}</div>
        </div>
      `;
    }

    function renderQuadrantMatrix() {
      const defs = [
        { key: "can_and_willing", title: "🟢 能做且愿做", sub: "利润走阔 · 满产/扩产/主动补库", cls: "bull" },
        { key: "can_not_willing", title: "🟡 能做但不愿做", sub: "有产能但微利 · 降负/检修/拒追高货", cls: "warn" },
        { key: "willing_but_constrained", title: "🟠 想做但受限", sub: "有需求但原料/关税/产能瓶颈", cls: "info" },
        { key: "constrained_and_cautious", title: "🔴 承压收缩", sub: "成本倒挂或订单弱 · 去库/停车观望", cls: "bear" }
      ];
      const grid = document.getElementById("quad-grid");
      const badges = [];
      grid.innerHTML = defs.map(d => {
        const list = state.evalNodes
          .filter(n => n.quadrant === d.key)
          .sort((a, b) => b.dynamic_weight - a.dynamic_weight);
        badges.push(`<span class="pill ${d.cls}">${esc(d.title)} ${list.length}</span>`);
        const itemsHtml = list.length ? list.map(n => `
          <div class="quad-item" onclick="selectNode('${esc(n.id)}', true)">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:4px;">
              <b>${esc(n.short_name)}</b>
              <span class="c-muted" style="font-family:monospace;font-size:11px;">能${Math.round(n.capability)}/愿${Math.round(n.willingness)}</span>
            </div>
            <div class="c-muted" style="font-size:11px;margin-top:2px;">${esc(n.inferred_action.slice(0, 42))}${n.inferred_action.length > 42 ? "…" : ""}</div>
          </div>
        `).join("") : `<div class="c-muted" style="font-size:12px;">当前情景暂无落入此象限节点</div>`;

        return `<div class="quad-col">
          <div class="quad-head"><span>${esc(d.title)}</span><span class="pill ${d.cls}">${list.length}</span></div>
          <div class="c-muted" style="font-size:11px;margin-bottom:2px;">${esc(d.sub)}</div>
          ${itemsHtml}
        </div>`;
      }).join("");
      document.getElementById("summary-badges").innerHTML = badges.join("");
    }

    function recomputeAll() {
      evalGraph();
      renderScenarios();
      renderInspector();
      renderQuadrantMatrix();
    }

    function toggleTheme() {
      const cur = document.documentElement.getAttribute("data-theme");
      document.documentElement.setAttribute("data-theme", cur === "light" ? "dark" : "light");
    }

    document.getElementById("header-sub").textContent =
      `${CHAIN.subtitle} ｜ 已绑定近 7 日 Event Radar 有效新闻 ${CHAIN.live_meta.scanned_events} 条（命中链上节点 ${CHAIN.live_meta.matched_links} 次 · 生成于 ${CHAIN.generated_at}）`;
    document.getElementById("footer-meta").textContent =
      `Event Radar Chain Panorama (${CHAIN.version}) · 纯规则声明式图谱（零大模型主观打分）· 参考体系：${CHAIN.reference_market} · 仅供产业研究与推演演示，非投资建议`;

    window.addEventListener("resize", resizeCanvas);
    resizeCanvas();
    syncSliders();
    recomputeAll();
    requestAnimationFrame(drawFrame);
  </script>
</body>
</html>
"""


def build_chain_panorama(
    store: JsonlArchiveStore,
    rules_path: Path | None = None,
    lookback_days: int = 7,
) -> dict[str, Any]:
    """Generate standalone zero-CDN industry value-chain panorama HTML in views/chain.html and docs/chain.html."""
    chain_cfg = load_chain_rules(rules_path)
    signals, live_meta = collect_live_chain_signals(
        store=store,
        chain_cfg=chain_cfg,
        lookback_days=lookback_days,
    )
    baseline = evaluate_chain_scenario(chain_cfg=chain_cfg, live_signals=signals, shocks={})
    generated_at = now_utc8_iso()

    payload = {
        "id": str(chain_cfg.get("id", "crude_oil_plastics")),
        "version": str(chain_cfg.get("version", "chain-v1")),
        "name": str(chain_cfg.get("name", "")),
        "subtitle": str(chain_cfg.get("subtitle", "")),
        "reference_market": str(chain_cfg.get("reference_market", "")),
        "generated_at": generated_at,
        "live_meta": live_meta,
        "tiers": list(chain_cfg.get("tiers", [])),
        "scenarios": list(chain_cfg.get("scenarios", [])),
        "nodes": baseline["nodes"],
        "edges": baseline["edges"],
    }

    json_blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html_content = _CHAIN_HTML_TEMPLATE.replace("__CHAIN_GRAPH_DATA__", json_blob)
    store.guard.assert_clean(html_content, context="chain_panorama_html")

    views_path = store.data_dir / "views" / "chain.html"
    docs_path = store.data_dir / "docs" / "chain.html"
    for target in (views_path, docs_path):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(html_content, encoding="utf-8")

    return {
        "chain_id": payload["id"],
        "version": payload["version"],
        "nodes": len(baseline["nodes"]),
        "edges": len(baseline["edges"]),
        "matched_links": live_meta["matched_links"],
        "views_chain": str(views_path),
        "pages_chain": str(docs_path),
        "bytes": len(html_content.encode("utf-8")),
    }
