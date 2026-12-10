"""Zero-LLM declarative commodity production-path timeline & master summary table engine.

Reads one or more external TOML production-path specs (e.g. `rules/tracker_crude_oil.toml`),
strictly reads immutable L0 + L1 (and optional L2) JSONL archives without modifying them,
deduplicates cross-source stories with strict Point-in-Time (`captured_at`) alignment,
deterministically classifies operational supply-chain signals (price, supply, inventory,
margin, policy/geopolitics, risk), and emits a standalone zero-CDN interactive HTML tracker
(`views/tracker.html` & `docs/tracker.html`).
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from event_radar.config import load_toml, project_root
from event_radar.models import L0Event, L1Fact, L2ImpulseRecord, now_utc8_iso, parse_iso_utc8
from event_radar.sessions import publish_lag_hours
from event_radar.storage import JsonlArchiveStore

_ASCII_SHORT_RE = re.compile(r"^[a-z0-9_+.-]{1,5}$")
_SHINGLE_CLEAN_RE = re.compile(r"[^\w\u4e00-\u9fff]+", re.UNICODE)
_METRIC_RE = re.compile(
    r"(?:"
    r"[+-]?\d+(?:\.\d+)?\s*(?:%|个百分点|美元/桶|元/吨|万元/吨|万桶|亿吨|万吨|亿元|亿(?!人|次)|万美元|亿美元|吉瓦|GW|套|美元|港元)"
    r"|(?:指数为|指数报)\s*\d+(?:\.\d+)?"
    r"|\$\s*\d+(?:\.\d+)?(?:\s*[BMK])?"
    r")",
    re.IGNORECASE,
)

_CONF_ORDER = {"official": 0, "media_reported": 1, "rumor_or_commentary": 2}


def _compile_keyword_pattern(raw_kw: str) -> re.Pattern[str] | None:
    kw = str(raw_kw).strip().lower()
    if not kw:
        return None
    escaped = re.escape(kw)
    if _ASCII_SHORT_RE.match(kw):
        return re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", re.IGNORECASE)
    return re.compile(escaped, re.IGNORECASE)


def _compile_pattern_list(keywords: list[str]) -> list[re.Pattern[str]]:
    out: list[re.Pattern[str]] = []
    for raw in keywords:
        pat = _compile_keyword_pattern(raw)
        if pat is not None:
            out.append(pat)
    return out


@dataclass(slots=True)
class NodeMatcher:
    node_id: str
    direct_patterns: list[re.Pattern[str]]
    context_patterns: list[re.Pattern[str]]
    required_context_patterns: list[re.Pattern[str]]
    exclude_patterns: list[re.Pattern[str]]

    def matches(self, text: str) -> bool:
        if any(p.search(text) for p in self.exclude_patterns):
            return False
        if any(p.search(text) for p in self.direct_patterns):
            return True
        if self.context_patterns and any(p.search(text) for p in self.context_patterns):
            if not self.required_context_patterns:
                return True
            return any(p.search(text) for p in self.required_context_patterns)
        return False


def compile_node_matcher(node_cfg: dict[str, Any]) -> NodeMatcher:
    return NodeMatcher(
        node_id=str(node_cfg["id"]),
        direct_patterns=_compile_pattern_list(list(node_cfg.get("keywords", []))),
        context_patterns=_compile_pattern_list(list(node_cfg.get("context_keywords", []))),
        required_context_patterns=_compile_pattern_list(list(node_cfg.get("context_required", []))),
        exclude_patterns=_compile_pattern_list(list(node_cfg.get("exclude_keywords", []))),
    )


def discover_tracker_rule_files(rules_dir: Path | None = None) -> list[Path]:
    base = rules_dir or (project_root() / "rules")
    if not base.is_dir():
        return []
    files = sorted(base.glob("tracker_*.toml"))
    # Keep crude oil first as primary flagship sample if present
    crude = [p for p in files if p.name == "tracker_crude_oil.toml"]
    others = [p for p in files if p.name != "tracker_crude_oil.toml"]
    return crude + others


def load_tracker_rules(path: Path | None = None) -> dict[str, Any]:
    target = path or (project_root() / "rules" / "tracker_crude_oil.toml")
    return load_toml(target)


def _text_shingles(text: str) -> set[str]:
    cleaned = _SHINGLE_CLEAN_RE.sub("", text.lower())
    if not cleaned:
        return set()
    if len(cleaned) <= 3:
        return {cleaned}
    return {cleaned[i : i + 3] for i in range(len(cleaned) - 2)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return inter / len(a | b) if inter else 0.0


def _compile_signal_rules(signal_rules: dict[str, Any]) -> dict[str, list[re.Pattern[str]]]:
    compiled: dict[str, list[re.Pattern[str]]] = {}
    for key, terms in signal_rules.items():
        if isinstance(terms, list):
            compiled[str(key)] = _compile_pattern_list([str(t) for t in terms])
    return compiled


def classify_event_signals(
    text: str,
    fact: L1Fact | None,
    compiled_signals: dict[str, list[re.Pattern[str]]],
) -> dict[str, Any]:
    """Deterministically extract operational supply-chain signal tags & concrete numbers."""
    tags: list[str] = []
    for sig_key in (
        "price_up",
        "price_down",
        "price_quote",
        "supply_tight",
        "supply_loose",
        "inventory_draw",
        "inventory_build",
        "margin",
        "policy_geo",
    ):
        pats = compiled_signals.get(sig_key, [])
        if pats and any(p.search(text) for p in pats):
            tags.append(sig_key)

    if fact is not None:
        if fact.event_type == "policy_macro" and "policy_geo" not in tags:
            tags.append("policy_geo")
        if fact.event_type == "risk_negative":
            tags.append("risk")

    # Merge L1 key_numbers + regex extracted concrete figures (dedup preserving order)
    metrics: list[str] = []
    seen_m: set[str] = set()

    def _add_metric(raw: str) -> None:
        val = re.sub(r"\s+", "", raw.strip())
        val = re.sub(r"^(?:指数为|指数报)", "", val)
        if not val or len(val) > 22:
            return
        # Skip plain calendar dates like 12月9日
        if re.fullmatch(r"\d{1,2}月\d{1,2}日", val):
            return
        low = val.lower()
        if low not in seen_m:
            seen_m.add(low)
            metrics.append(val)

    if fact is not None:
        for num in fact.key_numbers:
            _add_metric(num)
    for m in _METRIC_RE.finditer(text):
        _add_metric(m.group(0))
        if len(metrics) >= 5:
            break

    conf = fact.confirmation_level if fact else "media_reported"
    conf_w = 1.25 if conf == "official" else (0.7 if conf == "rumor_or_commentary" else 1.0)
    unexp_w = 1.25 if (fact and fact.is_unexpected) else 1.0
    ops_bonus = 1.0 + 0.12 * min(4, len(tags))
    importance = round(10.0 * conf_w * unexp_w * ops_bonus, 1)

    return {
        "signal_tags": tags,
        "metrics": metrics[:4],
        "importance": importance,
    }


def _session_bucket_for_dt(dt_utc8: datetime) -> tuple[str, str, str, str]:
    """Map a UTC+8 datetime into an A-share-aligned intraday timeline bucket.

    Returns (bucket_id, label, short_label, end_iso).
    """
    d_str = dt_utc8.strftime("%Y-%m-%d")
    md_str = dt_utc8.strftime("%m-%d")
    hh = dt_utc8.hour
    if hh < 8:
        return (
            f"{d_str}#01_overnight",
            f"{d_str} 00:00–08:00 凌晨外盘",
            f"{md_str} 凌晨",
            f"{d_str}T07:59:59+08:00",
        )
    if hh < 12:
        return (
            f"{d_str}#02_morning",
            f"{d_str} 08:00–12:00 盘前早盘",
            f"{md_str} 早盘",
            f"{d_str}T11:59:59+08:00",
        )
    if hh < 15:
        return (
            f"{d_str}#03_afternoon",
            f"{d_str} 12:00–15:00 午后盘面",
            f"{md_str} 午后",
            f"{d_str}T14:59:59+08:00",
        )
    return (
        f"{d_str}#04_postclose",
        f"{d_str} 15:00–24:00 盘后晚间",
        f"{md_str} 盘后",
        f"{d_str}T23:59:59+08:00",
    )


def _dedup_matched_events(
    candidates: list[dict[str, Any]],
    jaccard_threshold: float = 0.42,
    window_hours: float = 36.0,
) -> tuple[list[dict[str, Any]], int]:
    """Cross-source deduplication preserving earliest PIT `captured_at` & highest confirmation."""
    ordered = sorted(
        candidates,
        key=lambda c: (
            _CONF_ORDER.get(c["confirmation_level"], 9),
            0 if c["metrics"] else 1,
            -len(c["summary"]),
            c["captured_at"],
        ),
    )

    clusters: list[dict[str, Any]] = []
    merged_count = 0

    for item in ordered:
        shingles = _text_shingles(item["summary"])
        item_dt = parse_iso_utc8(item["captured_at"])
        item_nodes = set(item["matched_nodes"])
        item_nums = {m.lower() for m in item["metrics"]}

        matched: dict[str, Any] | None = None
        for cl in clusters:
            cl_dt = cl["_cap_dt"]
            if abs((item_dt - cl_dt).total_seconds()) > window_hours * 3600:
                continue
            if cl["polarity"] != item["polarity"]:
                continue
            sim = _jaccard(shingles, cl["_shingles"])
            node_overlap = bool(item_nodes & cl["_node_set"])
            if sim >= jaccard_threshold and node_overlap:
                matched = cl
                break
            if item_nums and cl["_num_set"] and (item_nums & cl["_num_set"]) and node_overlap and sim >= 0.22:
                matched = cl
                break

        if matched is not None:
            matched["_sources"].add(item["source"])
            matched["_node_set"].update(item_nodes)
            for tag in item["signal_tags"]:
                if tag not in matched["signal_tags"]:
                    matched["signal_tags"].append(tag)
            for met in item["metrics"]:
                if met.lower() not in matched["_num_set"] and len(matched["metrics"]) < 4:
                    matched["metrics"].append(met)
                    matched["_num_set"].add(met.lower())
            # Strict PIT: retain earliest captured_at across duplicate copies
            if item_dt < matched["_cap_dt"]:
                matched["_cap_dt"] = item_dt
                matched["captured_at"] = item["captured_at"]
                matched["date"] = item["date"]
                matched["bucket_id"] = item["bucket_id"]
                matched["bucket_label"] = item["bucket_label"]
                matched["bucket_short"] = item["bucket_short"]
                matched["bucket_end"] = item["bucket_end"]
            merged_count += 1
        else:
            cl = dict(item)
            cl["_shingles"] = shingles
            cl["_cap_dt"] = item_dt
            cl["_node_set"] = set(item_nodes)
            cl["_num_set"] = set(item_nums)
            cl["_sources"] = {item["source"]}
            clusters.append(cl)

    result: list[dict[str, Any]] = []
    for cl in clusters:
        cl["matched_nodes"] = sorted(cl["_node_set"])
        cl["source_count"] = len(cl["_sources"])
        cl["sources"] = sorted(cl["_sources"])
        for k in ("_shingles", "_cap_dt", "_node_set", "_num_set", "_sources"):
            cl.pop(k, None)
        result.append(cl)

    result.sort(key=lambda x: x["captured_at"])
    return result, merged_count


def collect_tracker_dataset(
    store: JsonlArchiveStore,
    tracker_cfg: dict[str, Any],
    max_days: int = 30,
    max_publish_lag_hours: float = 48.0,
) -> dict[str, Any]:
    """Build a strict-PIT, cross-source deduplicated production-path dataset from L0+L1(+L2)."""
    all_dates = sorted(store.list_dates("l0"))
    nodes_cfg = sorted(
        list(tracker_cfg.get("nodes", [])),
        key=lambda n: (int(n.get("stage", 0)), int(n.get("order", 999)), str(n.get("id", ""))),
    )
    stages_cfg = sorted(list(tracker_cfg.get("stages", [])), key=lambda s: int(s.get("index", 0)))
    routes_cfg = list(tracker_cfg.get("routes", []))
    process_routes_cfg = list(tracker_cfg.get("process_routes", []))
    edges_cfg = list(tracker_cfg.get("edges", []))

    node_order_idx = {str(n["id"]): idx for idx, n in enumerate(nodes_cfg)}
    matchers = [compile_node_matcher(n) for n in nodes_cfg]
    compiled_signals = _compile_signal_rules(dict(tracker_cfg.get("signal_rules", {})))

    base_schema = {
        "id": str(tracker_cfg.get("id", "crude_oil_plastics")),
        "version": str(tracker_cfg.get("version", "tracker-v1")),
        "name": str(tracker_cfg.get("name", "")),
        "short_name": str(tracker_cfg.get("short_name", "")),
        "commodity_group": str(tracker_cfg.get("commodity_group", "")),
        "subtitle": str(tracker_cfg.get("subtitle", "")),
        "reference_market": str(tracker_cfg.get("reference_market", "")),
        "default_route": str(tracker_cfg.get("default_route", "all")),
        "stages": stages_cfg,
        "routes": routes_cfg,
        "process_routes": process_routes_cfg,
        "nodes": [
            {
                "id": str(n["id"]),
                "order": int(n.get("order", 0)),
                "name": str(n["name"]),
                "short_name": str(n.get("short_name") or n["name"]),
                "stage": int(n.get("stage", 0)),
                "kind": str(n.get("kind", "process")),
                "routes": list(n.get("routes", ["all"])),
                "symbol": str(n.get("symbol", "")),
                "etf_symbol": str(n.get("etf_symbol", "")),
                "spot_ref": str(n.get("spot_ref", "")),
                "unit": str(n.get("unit", "")),
                "pricing_power": float(n.get("pricing_power", 0.5)),
                "lead_time_note": str(n.get("lead_time_note", "")),
                "inventory_cycle": str(n.get("inventory_cycle", "")),
                "role": str(n.get("role", "")),
                "watch_points": list(n.get("watch_points", [])),
                "regime_notes": dict(n.get("regime_notes", {})),
            }
            for n in nodes_cfg
        ],
        "edges": [
            {
                "source": str(e["source"]),
                "target": str(e["target"]),
                "coupling": float(e.get("coupling", 0.5)),
                "relation": str(e.get("relation", "cost_push")),
                "lag_days": str(e.get("lag_days", "")),
                "lag_days_min": int(e.get("lag_days_min", 0)),
                "lag_days_max": int(e.get("lag_days_max", 0)),
                "mechanism": str(e.get("mechanism", "")),
            }
            for e in edges_cfg
        ],
    }

    if not all_dates:
        return {
            **base_schema,
            "stats": {
                "latest_date": "",
                "date_count": 0,
                "scanned_events": 0,
                "stale_skipped": 0,
                "raw_matched_events": 0,
                "dedup_merged": 0,
                "events_count": 0,
                "l2_records": 0,
            },
            "daily_frames": [],
            "session_frames": [],
            "events": [],
        }

    selected_dates = all_dates[-max_days:]
    date_from = selected_dates[0]
    date_to = selected_dates[-1]

    l0_list: list[L0Event] = list(store.iter_l0(date_from=date_from, date_to=date_to))
    l1_by_id: dict[str, L1Fact] = {
        f.event_id: f for f in store.iter_l1(date_from=date_from, date_to=date_to)
    }
    l2_by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in store.iter_l2(date_from=date_from, date_to=date_to):
        l2_by_id[rec.event_id].append(_serialize_l2(rec))

    scanned = 0
    stale_skipped = 0
    candidates: list[dict[str, Any]] = []
    # Also track all archive dates / session checkpoints even if a specific date had 0 chain matches
    daily_meta_dates = set(selected_dates)

    for ev in l0_list:
        fact = l1_by_id.get(ev.event_id)
        if fact is not None and fact.is_noise:
            continue
        if max_publish_lag_hours > 0 and publish_lag_hours(ev) > max_publish_lag_hours:
            stale_skipped += 1
            continue
        scanned += 1

        summary = (fact.fact_summary.strip() if fact else "") or ev.title
        # Match strictly against factual headline/summary/entities (never umbrella sector tags like "原油石化链").
        # Only consult snippet when summary didn't expand beyond a short headline.
        use_snippet = (not fact or not fact.fact_summary.strip() or summary == ev.title) and len(ev.title) < 40
        match_haystack = " ".join(
            part
            for part in (
                ev.title,
                summary if summary != ev.title else "",
                ev.snippet if use_snippet else "",
                " ".join(fact.entities) if fact else "",
            )
            if part
        )
        matched_nodes = [m.node_id for m in matchers if m.matches(match_haystack)]
        if not matched_nodes:
            continue

        cap_dt = parse_iso_utc8(ev.captured_at)
        pub_dt = parse_iso_utc8(ev.published_at)
        d_str = cap_dt.strftime("%Y-%m-%d")
        daily_meta_dates.add(d_str)
        b_id, b_label, b_short, b_end = _session_bucket_for_dt(cap_dt)

        sig_info = classify_event_signals(
            text=f"{ev.title} {summary} {ev.snippet}",
            fact=fact,
            compiled_signals=compiled_signals,
        )

        candidates.append(
            {
                "event_id": ev.event_id,
                "date": d_str,
                "bucket_id": b_id,
                "bucket_label": b_label,
                "bucket_short": b_short,
                "bucket_end": b_end,
                "captured_at": cap_dt.replace(microsecond=0).isoformat(),
                "published_at": pub_dt.replace(microsecond=0).isoformat(),
                "source": ev.source,
                "url": ev.url,
                "title": ev.title,
                "summary": summary,
                "polarity": fact.fact_polarity if fact else "neutral",
                "confirmation_level": fact.confirmation_level if fact else "media_reported",
                "event_type": fact.event_type if fact else "other",
                "is_unexpected": bool(fact.is_unexpected) if fact else False,
                "a_share_link_level": fact.a_share_link_level if fact else "theme_only",
                "tags": list(fact.tags[:4]) if fact else [],
                "matched_nodes": sorted(matched_nodes, key=lambda nid: node_order_idx.get(nid, 999)),
                "signal_tags": sig_info["signal_tags"],
                "metrics": sig_info["metrics"],
                "importance": sig_info["importance"],
                "l2": l2_by_id.get(ev.event_id, []),
            }
        )

    deduped, dedup_merged = _dedup_matched_events(candidates)

    # Sort each event's matched_nodes cleanly by production-path order
    for item in deduped:
        item["matched_nodes"] = sorted(
            item["matched_nodes"], key=lambda nid: node_order_idx.get(nid, 999)
        )

    # Build strict-PIT daily timeline frames
    daily_frames: list[dict[str, Any]] = []
    events_by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in deduped:
        events_by_day[item["date"]].append(item)

    for d_str in sorted(daily_meta_dates):
        day_evs = events_by_day.get(d_str, [])
        ops_cnt = sum(
            1
            for e in day_evs
            if any(
                t in ("price_up", "price_down", "price_quote", "supply_tight", "supply_loose", "inventory_draw", "inventory_build")
                for t in e["signal_tags"]
            )
        )
        risk_cnt = sum(1 for e in day_evs if "risk" in e["signal_tags"] or e["polarity"] == "negative")
        pos_cnt = sum(1 for e in day_evs if e["polarity"] == "positive")
        daily_frames.append(
            {
                "id": d_str,
                "label": f"{d_str}（全天 UTC+8）",
                "short_label": d_str[5:],
                "date": d_str,
                "end_at": f"{d_str}T23:59:59+08:00",
                "count": len(day_evs),
                "ops_count": ops_cnt,
                "risk_count": risk_cnt,
                "pos_count": pos_cnt,
            }
        )

    # Build strict-PIT intraday session timeline frames (only non-empty buckets, capped to latest 48)
    buckets_map: dict[str, dict[str, Any]] = {}
    for item in deduped:
        bid = item["bucket_id"]
        if bid not in buckets_map:
            buckets_map[bid] = {
                "id": bid,
                "label": item["bucket_label"],
                "short_label": item["bucket_short"],
                "date": item["date"],
                "end_at": item["bucket_end"],
                "count": 0,
                "ops_count": 0,
                "risk_count": 0,
                "pos_count": 0,
            }
        b = buckets_map[bid]
        b["count"] += 1
        if any(
            t in ("price_up", "price_down", "price_quote", "supply_tight", "supply_loose", "inventory_draw", "inventory_build")
            for t in item["signal_tags"]
        ):
            b["ops_count"] += 1
        if "risk" in item["signal_tags"] or item["polarity"] == "negative":
            b["risk_count"] += 1
        if item["polarity"] == "positive":
            b["pos_count"] += 1

    session_frames = [buckets_map[k] for k in sorted(buckets_map.keys())][-48:]

    # Strip internal bucket helper strings on events to keep JSON slim
    for item in deduped:
        item.pop("bucket_label", None)
        item.pop("bucket_short", None)
        item.pop("bucket_end", None)

    l2_attached = sum(len(item["l2"]) for item in deduped)
    return {
        **base_schema,
        "stats": {
            "latest_date": date_to,
            "date_count": len(daily_frames),
            "scanned_events": scanned,
            "stale_skipped": stale_skipped,
            "raw_matched_events": len(candidates),
            "dedup_merged": dedup_merged,
            "events_count": len(deduped),
            "l2_records": l2_attached,
        },
        "daily_frames": daily_frames,
        "session_frames": session_frames,
        "events": deduped,
    }


def _serialize_l2(rec: L2ImpulseRecord) -> dict[str, Any]:
    return {
        "target_symbol": rec.target_symbol,
        "sector": rec.sector,
        "t1_date": rec.t1_date,
        "horizon_days": rec.horizon_days,
        "next_open_gap_pct": rec.next_open_gap_pct,
        "open_to_close_t1_pct": rec.open_to_close_t1_pct,
        "max_impulse_3d_pct": rec.max_impulse_3d_pct,
        "close_t3_pct": rec.close_t3_pct,
        "max_impulse_5d_pct": rec.max_impulse_5d_pct,
        "close_t5_pct": rec.close_t5_pct,
    }


_TRACKER_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>Event Radar · 物品生产路径时间线大表</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><text y='24' font-size='24'>📋</text></svg>" />
  <style>
    :root {
      --bg: #080e1a;
      --surface: #0f172a;
      --surface-2: #162137;
      --surface-3: #1d2b45;
      --border: #24344f;
      --border-strong: #344a6e;
      --text: #f1f5f9;
      --text-2: #cbd5e1;
      --muted: #94a3b8;
      --accent: #3b82f6;
      --accent-soft: rgba(59, 130, 246, 0.16);
      --bull: #22c55e;
      --bull-soft: rgba(34, 197, 94, 0.15);
      --bear: #f87171;
      --bear-soft: rgba(248, 113, 113, 0.15);
      --warn: #fbbf24;
      --warn-soft: rgba(251, 191, 36, 0.16);
      --cyan: #38bdf8;
      --cyan-soft: rgba(56, 189, 248, 0.15);
      --purple: #a78bfa;
      --purple-soft: rgba(167, 139, 250, 0.16);
      --shadow: 0 6px 24px rgba(0, 0, 0, 0.42);
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }
    :root[data-theme="light"] {
      --bg: #f1f5f9;
      --surface: #ffffff;
      --surface-2: #f8fafc;
      --surface-3: #e2e8f0;
      --border: #cbd5e1;
      --border-strong: #94a3b8;
      --text: #0f172a;
      --text-2: #334155;
      --muted: #64748b;
      --accent: #2563eb;
      --accent-soft: rgba(37, 99, 235, 0.11);
      --bull: #16a34a;
      --bull-soft: rgba(22, 163, 74, 0.12);
      --bear: #dc2626;
      --bear-soft: rgba(220, 38, 38, 0.12);
      --warn: #d97706;
      --warn-soft: rgba(217, 119, 6, 0.13);
      --cyan: #0284c7;
      --cyan-soft: rgba(2, 132, 199, 0.12);
      --purple: #7c3aed;
      --purple-soft: rgba(124, 58, 237, 0.12);
      --shadow: 0 2px 12px rgba(15, 23, 42, 0.07);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 14px 14px 48px;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      font-size: 13.5px;
      line-height: 1.5;
      -webkit-font-smoothing: antialiased;
    }
    .wrap { max-width: 1440px; margin: 0 auto; display: flex; flex-direction: column; gap: 12px; }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 14px 16px;
      box-shadow: var(--shadow);
    }

    /* Header & Nav */
    .topbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .brand-col { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
    .brand-row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    .brand-row h1 { margin: 0; font-size: 18px; font-weight: 700; letter-spacing: -0.01em; }
    .subtitle { font-size: 12px; color: var(--muted); }
    .nav-group, .ctrl-row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
    .btn, a.btn, select.sel {
      display: inline-flex; align-items: center; gap: 5px;
      padding: 6px 11px; border-radius: 8px; font-size: 12px; font-weight: 600;
      border: 1px solid var(--border); background: var(--surface-2); color: var(--text);
      text-decoration: none; cursor: pointer; transition: all 0.14s ease;
    }
    .btn:hover, a.btn:hover, select.sel:hover { border-color: var(--accent); }
    .btn.active, a.btn.active { background: var(--accent); color: #fff; border-color: var(--accent); }
    .btn.soft-on { background: var(--accent-soft); color: var(--accent); border-color: var(--accent); }
    .btn.sm { padding: 4px 9px; font-size: 11.5px; border-radius: 7px; }
    .btn.ghost { background: transparent; color: var(--muted); }
    .btn.ghost:hover { color: var(--text); background: var(--surface-2); }
    .seg {
      display: inline-flex; flex-wrap: wrap; align-items: center;
      padding: 2px; border-radius: 9px; background: var(--surface-2); border: 1px solid var(--border); gap: 2px;
    }
    .seg button {
      border: 0; background: transparent; color: var(--muted);
      padding: 4px 10px; border-radius: 7px; font-size: 12px; font-weight: 600; cursor: pointer;
    }
    .seg button.active { background: var(--accent); color: #fff; }

    /* Pills & Badges */
    .pill {
      display: inline-flex; align-items: center; gap: 3px;
      padding: 2px 7px; border-radius: 999px; font-size: 11px; font-weight: 600;
      border: 1px solid var(--border); background: var(--surface-2); color: var(--text-2);
      white-space: nowrap;
    }
    .pill.bull { background: var(--bull-soft); color: var(--bull); border-color: transparent; }
    .pill.bear { background: var(--bear-soft); color: var(--bear); border-color: transparent; }
    .pill.warn { background: var(--warn-soft); color: var(--warn); border-color: transparent; }
    .pill.info { background: var(--accent-soft); color: var(--accent); border-color: transparent; }
    .pill.cyan { background: var(--cyan-soft); color: var(--cyan); border-color: transparent; }
    .pill.purple { background: var(--purple-soft); color: var(--purple); border-color: transparent; }
    .mono { font-family: var(--mono); font-variant-numeric: tabular-nums; }

    /* Zone 1: Top Timeline Card */
    .tl-header {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 10px; margin-bottom: 10px;
    }
    .tl-title { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    .tl-title h2 { margin: 0; font-size: 15px; font-weight: 700; }
    .tl-bars-wrap {
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 11px;
      padding: 10px 12px 8px;
    }
    .tl-bars {
      display: flex; align-items: flex-end; gap: 6px;
      min-height: 94px; overflow-x: auto; padding: 6px 2px 4px;
    }
    .tl-col {
      flex: 1 0 38px; max-width: 96px; min-width: 34px;
      display: flex; flex-direction: column; align-items: center; gap: 4px;
      cursor: pointer; padding: 3px 4px; border-radius: 7px;
      border: 1px solid transparent; transition: background 0.12s, border-color 0.12s;
    }
    .tl-col:hover { background: var(--surface-3); }
    .tl-col.active { background: var(--accent-soft); border-color: var(--accent); }
    .tl-col.in-win:not(.active) { background: rgba(59, 130, 246, 0.06); }
    .tl-bar-track {
      width: 100%; height: 42px; display: flex; align-items: flex-end; justify-content: center;
    }
    .tl-bar {
      width: 68%; min-width: 10px; max-width: 28px;
      border-radius: 5px 5px 2px 2px;
      background: var(--border-strong);
      position: relative; overflow: hidden;
      transition: height 0.18s ease, background 0.15s ease;
    }
    .tl-col.active .tl-bar { background: var(--accent); box-shadow: 0 0 12px rgba(59, 130, 246, 0.45); }
    .tl-col.in-win:not(.active) .tl-bar { background: var(--cyan); opacity: 0.78; }
    .tl-bar-cnt { font-size: 10.5px; font-family: var(--mono); color: var(--muted); line-height: 1; }
    .tl-col.active .tl-bar-cnt { color: var(--accent); font-weight: 700; }
    .tl-bar-lbl { font-size: 10.5px; color: var(--muted); white-space: nowrap; }
    .tl-col.active .tl-bar-lbl { color: var(--text); font-weight: 700; }
    .tl-scrubber-row {
      display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-top: 8px;
      padding-top: 8px; border-top: 1px dashed var(--border);
    }
    .tl-scrubber-row input[type="range"] { flex: 1; min-width: 180px; accent-color: var(--accent); cursor: pointer; }
    .kpi-grid {
      display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 8px; margin-top: 10px;
    }
    @media (max-width: 980px) { .kpi-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
    @media (max-width: 580px) { .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .kpi {
      background: var(--surface-2); border: 1px solid var(--border); border-radius: 10px;
      padding: 8px 11px; min-width: 0;
    }
    .kpi-lbl { font-size: 11px; color: var(--muted); }
    .kpi-val { font-size: 16px; font-weight: 700; margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .kpi-sub { font-size: 11px; color: var(--muted); margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

    /* Zone 2: Master Table Controls & Table */
    .toolbar-stack { display: flex; flex-direction: column; gap: 9px; margin-bottom: 10px; }
    .route-strip {
      display: flex; align-items: center; gap: 6px;
      overflow-x: auto; padding-bottom: 2px;
    }
    .route-pill {
      display: inline-flex; align-items: center; gap: 5px;
      padding: 5px 11px; border-radius: 999px; font-size: 12px; font-weight: 600;
      border: 1px solid var(--border); background: var(--surface-2); color: var(--text-2);
      cursor: pointer; white-space: nowrap; transition: all 0.14s ease;
    }
    .route-pill:hover { border-color: var(--accent); color: var(--text); }
    .route-pill.active { background: var(--accent); color: #fff; border-color: var(--accent); }
    .route-desc { font-size: 12px; color: var(--cyan); }
    .filter-bar {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;
    }
    .search-wrap {
      position: relative; display: flex; align-items: center; flex: 1 1 240px; max-width: 380px;
    }
    .search-wrap input {
      width: 100%; padding: 7px 30px 7px 30px; border-radius: 9px;
      border: 1px solid var(--border); background: var(--surface-2); color: var(--text);
      font-size: 12.5px; outline: none;
    }
    .search-wrap input:focus { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent-soft); }
    .search-ico { position: absolute; left: 9px; font-size: 13px; color: var(--muted); pointer-events: none; }
    .search-clr {
      position: absolute; right: 7px; border: 0; background: transparent; color: var(--muted);
      cursor: pointer; font-size: 14px; display: none; padding: 2px 4px;
    }
    .search-clr.show { display: inline-block; }

    .table-wrap {
      width: 100%; overflow-x: auto; border: 1px solid var(--border); border-radius: 11px;
      background: var(--surface);
    }
    table.master-tbl {
      width: 100%; border-collapse: separate; border-spacing: 0; min-width: 1040px;
    }
    table.master-tbl thead th {
      position: sticky; top: 0; z-index: 3;
      background: var(--surface-2); color: var(--muted);
      font-size: 11.5px; font-weight: 700; text-align: left;
      padding: 9px 10px; border-bottom: 1px solid var(--border);
      white-space: nowrap;
    }
    table.master-tbl tbody tr.stage-row td {
      background: var(--surface-2);
      border-bottom: 1px solid var(--border);
      border-top: 1px solid var(--border);
      padding: 7px 12px;
      cursor: pointer;
    }
    table.master-tbl tbody tr.stage-row:hover td { background: var(--surface-3); }
    .stage-head {
      display: flex; align-items: center; justify-content: space-between; gap: 10px;
    }
    .stage-left { display: flex; align-items: center; gap: 8px; font-weight: 700; font-size: 12.5px; }
    .stage-dot { width: 9px; height: 9px; border-radius: 50%; display: inline-block; flex-shrink: 0; }
    .stage-right { display: flex; align-items: center; gap: 8px; font-size: 11.5px; color: var(--muted); }

    table.master-tbl tbody tr.node-row {
      cursor: pointer; transition: background 0.1s ease;
    }
    table.master-tbl tbody tr.node-row td {
      padding: 10px 10px;
      border-bottom: 1px solid var(--border);
      vertical-align: middle;
    }
    table.master-tbl.compact tbody tr.node-row td { padding: 6px 8px; }
    table.master-tbl tbody tr.node-row:hover td { background: var(--surface-2); }
    table.master-tbl tbody tr.node-row.selected td { background: var(--accent-soft); }
    table.master-tbl tbody tr.node-row.quiet td { opacity: 0.72; }
    table.master-tbl tbody tr.node-row.quiet:hover td { opacity: 1; }

    .node-cell { display: flex; align-items: flex-start; gap: 8px; }
    .node-rail { width: 3px; align-self: stretch; border-radius: 3px; flex-shrink: 0; min-height: 28px; }
    .node-name { font-weight: 700; font-size: 13px; color: var(--text); line-height: 1.3; }
    .node-sub { font-size: 11.5px; color: var(--muted); margin-top: 2px; display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }
    .tag-mini {
      display: inline-block; padding: 0 5px; border-radius: 4px; font-size: 10.5px;
      background: var(--surface-2); border: 1px solid var(--border); color: var(--muted);
    }
    .pp-bar { width: 52px; height: 5px; border-radius: 99px; background: var(--surface-3); overflow: hidden; display: inline-block; vertical-align: middle; }
    .pp-fill { height: 100%; border-radius: 99px; background: var(--cyan); }
    .sig-stack { display: flex; flex-wrap: wrap; gap: 4px; max-width: 210px; }
    .pol-bar { width: 72px; height: 6px; border-radius: 99px; background: var(--surface-3); overflow: hidden; display: flex; margin-top: 4px; }
    .pol-pos { background: var(--bull); height: 100%; }
    .pol-neu { background: var(--muted); opacity: 0.45; height: 100%; }
    .pol-neg { background: var(--bear); height: 100%; }
    .flow-hint { font-size: 11px; color: var(--muted); margin-top: 3px; line-height: 1.35; }
    .latest-fact {
      max-width: 310px; font-size: 12px; color: var(--text-2);
      display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
    }
    table.master-tbl.compact .latest-fact { -webkit-line-clamp: 1; }
    .metric-row { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 4px; }
    .metric-chip {
      font-family: var(--mono); font-size: 10.5px; font-weight: 700;
      padding: 1px 6px; border-radius: 5px;
      background: var(--warn-soft); color: var(--warn);
    }

    /* Zone 3: Bottom Detail Tabs */
    .tab-bar {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;
      border-bottom: 1px solid var(--border); padding-bottom: 10px; margin-bottom: 12px;
    }
    .stream-list { display: flex; flex-direction: column; gap: 8px; }
    .stream-item {
      border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px;
      background: var(--surface-2); display: flex; flex-direction: column; gap: 6px;
    }
    .stream-top { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
    .stream-headline { font-weight: 600; font-size: 13px; color: var(--text); text-decoration: none; }
    .stream-headline:hover { color: var(--accent); text-decoration: underline; }
    .stream-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 11.5px; color: var(--muted); }
    .node-jump {
      display: inline-flex; align-items: center; gap: 3px;
      padding: 2px 7px; border-radius: 6px; font-size: 11px; font-weight: 600;
      background: var(--accent-soft); color: var(--accent); border: 0; cursor: pointer;
    }
    .node-jump:hover { filter: brightness(1.15); }

    .route-compare-grid {
      display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px;
    }
    @media (max-width: 1080px) { .route-compare-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    @media (max-width: 600px) { .route-compare-grid { grid-template-columns: 1fr; } }
    .rc-card {
      background: var(--surface-2); border: 1px solid var(--border); border-radius: 11px;
      padding: 12px; display: flex; flex-direction: column; gap: 8px;
    }
    .rc-head { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
    .rc-head h3 { margin: 0; font-size: 14px; }
    .rc-kv { font-size: 12px; color: var(--text-2); }
    .rc-kv b { color: var(--text); }

    table.edge-tbl { width: 100%; border-collapse: collapse; min-width: 760px; font-size: 12.5px; }
    table.edge-tbl th, table.edge-tbl td { padding: 8px 10px; border-bottom: 1px solid var(--border); text-align: left; }
    table.edge-tbl th { background: var(--surface-2); color: var(--muted); font-size: 11.5px; }

    /* Slide-over Node Detail Drawer */
    .drawer-backdrop {
      position: fixed; inset: 0; background: rgba(2, 6, 23, 0.58); z-index: 40;
      opacity: 0; pointer-events: none; transition: opacity 0.18s ease;
    }
    .drawer-backdrop.open { opacity: 1; pointer-events: auto; }
    .drawer {
      position: fixed; top: 0; right: 0; bottom: 0; width: min(560px, 96vw); z-index: 50;
      background: var(--surface); border-left: 1px solid var(--border-strong);
      box-shadow: -12px 0 36px rgba(0, 0, 0, 0.5);
      transform: translateX(102%); transition: transform 0.2s ease;
      display: flex; flex-direction: column;
    }
    .drawer.open { transform: translateX(0); }
    .drawer-head {
      padding: 14px 16px; border-bottom: 1px solid var(--border);
      display: flex; align-items: flex-start; justify-content: space-between; gap: 10px;
      background: var(--surface-2);
    }
    .drawer-body {
      flex: 1; overflow-y: auto; padding: 14px 16px 28px;
      display: flex; flex-direction: column; gap: 14px;
    }
    .d-sec-title {
      font-size: 12px; font-weight: 700; color: var(--muted); text-transform: uppercase;
      letter-spacing: 0.03em; margin-bottom: 6px;
    }
    .d-box {
      background: var(--surface-2); border: 1px solid var(--border); border-radius: 10px;
      padding: 10px 12px; font-size: 12.5px;
    }
    .d-grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
    @media (max-width: 520px) { .d-grid-2 { grid-template-columns: 1fr; } }
    .neighbor-card {
      display: flex; flex-direction: column; gap: 3px; width: 100%; text-align: left;
      padding: 8px 10px; border-radius: 8px; border: 1px solid var(--border);
      background: var(--surface); color: var(--text); cursor: pointer; font-size: 12px;
    }
    .neighbor-card:hover { border-color: var(--accent); }
    .empty { padding: 26px 14px; text-align: center; color: var(--muted); font-size: 13px; }
    .footer { text-align: center; font-size: 11.5px; color: var(--muted); padding-top: 4px; }
  </style>
</head>
<body>
  <div class="wrap">
    <!-- Header & Navigation -->
    <div class="card">
      <div class="topbar">
        <div class="brand-col">
          <div class="brand-row">
            <h1>📋 Event Radar · 物品生产路径时间线大表</h1>
            <span id="chain-badge" class="pill info"></span>
            <span id="sync-badge" class="pill" style="display:none;"></span>
          </div>
          <div class="subtitle" id="header-sub"></div>
        </div>
        <div class="nav-group">
          <select id="chain-select" class="sel" aria-label="切换追踪物品路径" onchange="onChainChange()"></select>
          <a class="btn" href="./index.html" title="分行业多空情绪与交易时段面板">📊 情绪面板</a>
          <span class="btn active" aria-current="page">📋 生产路径大表</span>
          <a class="btn ghost" href="./chain.html" title="旧版 2D 图谱滑块情景推演 Demo">🕸️ 图谱Demo</a>
          <button class="btn" type="button" onclick="toggleTheme()" title="切换深浅主题">🌓</button>
        </div>
      </div>
    </div>

    <!-- Zone 1: Top Interactive Timeline Scrubber -->
    <div class="card">
      <div class="tl-header">
        <div class="tl-title">
          <h2>🕒 生产路径时间线回放（严格 PIT · UTC+8）</h2>
          <span id="pit-anchor-pill" class="pill cyan mono"></span>
        </div>
        <div class="ctrl-row">
          <div class="seg" role="tablist" aria-label="时间轴颗粒度">
            <button id="gran-daily" type="button" onclick="setGranularity('daily')">📅 按日</button>
            <button id="gran-session" type="button" onclick="setGranularity('session')">🕒 按时段</button>
          </div>
          <div class="seg" role="tablist" aria-label="统计窗口">
            <button id="win-frame" type="button" onclick="setWindowMode('frame')">当期</button>
            <button id="win-3d" type="button" onclick="setWindowMode('3d')">近3日</button>
            <button id="win-7d" type="button" onclick="setWindowMode('7d')">近7日</button>
            <button id="win-all" type="button" onclick="setWindowMode('all')">累计至当期</button>
          </div>
          <button id="play-btn" class="btn sm" type="button" onclick="togglePlay()">▶ 回放</button>
          <button class="btn sm" type="button" onclick="stepFrame(-1)" title="上一帧">◀</button>
          <button class="btn sm" type="button" onclick="stepFrame(1)" title="下一帧">▶</button>
          <button class="btn sm" type="button" onclick="jumpLatest()">最新</button>
        </div>
      </div>

      <div class="tl-bars-wrap">
        <div id="tl-bars" class="tl-bars"></div>
        <div class="tl-scrubber-row">
          <span id="tl-start-lbl" class="mono" style="font-size:11px;color:var(--muted);"></span>
          <input id="tl-slider" type="range" min="0" max="0" step="1" value="0" oninput="onSliderInput()" />
          <span id="tl-end-lbl" class="mono" style="font-size:11px;color:var(--muted);"></span>
        </div>
      </div>

      <div id="kpi-grid" class="kpi-grid"></div>
    </div>

    <!-- Zone 2: Master Production Path Summary Table -->
    <div class="card">
      <div class="toolbar-stack">
        <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;">
          <div>
            <h2 style="margin:0;font-size:15.5px;">📊 生产路径跟踪统计总表（源头原料 → 工艺路线 → 塑胶现货 → 加工 → 终端）</h2>
            <div id="route-desc" class="route-desc" style="margin-top:2px;"></div>
          </div>
          <div class="ctrl-row">
            <span id="table-count-pill" class="pill mono"></span>
            <button id="collapse-all-btn" class="btn sm" type="button" onclick="toggleCollapseAll()">📂 折叠/展开阶段</button>
            <button id="density-btn" class="btn sm" type="button" onclick="toggleDensity()">📐 紧凑模式</button>
            <button class="btn sm" type="button" onclick="exportCsv()" title="导出当前时间点筛选后的统计总表为 CSV">⬇ 导出 CSV</button>
          </div>
        </div>

        <div id="route-strip" class="route-strip"></div>

        <div class="filter-bar">
          <div class="search-wrap">
            <span class="search-ico">🔍</span>
            <input id="search-input" type="text" placeholder="搜索节点 / 树脂牌号 / 股票代码 / 关键新闻... (按 / 快速聚焦)" oninput="onSearchInput()" />
            <button id="search-clr" class="search-clr" type="button" onclick="clearSearch()" title="清空">×</button>
          </div>
          <div class="ctrl-row">
            <select id="stage-filter" class="sel" onchange="onStageFilterChange()">
              <option value="all">全部生产阶段</option>
            </select>
            <select id="sort-select" class="sel" onchange="onSortChange()">
              <option value="path">排序：生产路径顺序</option>
              <option value="heat">排序：事件热度优先</option>
              <option value="ops">排序：价/供/库异动优先</option>
              <option value="latest">排序：最新触发时间</option>
            </select>
            <button id="f-active" class="btn sm" type="button" onclick="toggleQuickFilter('onlyActive')">仅看直接命中</button>
            <button id="f-ops" class="btn sm" type="button" onclick="toggleQuickFilter('onlyOps')">价/供/库异动</button>
            <button id="f-flow" class="btn sm" type="button" onclick="toggleQuickFilter('onlyFlow')">上游待传导</button>
          </div>
        </div>
      </div>

      <div class="table-wrap">
        <table id="master-tbl" class="master-tbl">
          <thead>
            <tr>
              <th style="width:225px;">生产环节 / 节点</th>
              <th style="width:170px;">现货/成本锚 & 定价权</th>
              <th style="width:105px;">时间线脉搏</th>
              <th style="width:185px;">运营信号 (价/供/库/利/政)</th>
              <th style="width:105px;">事件与极性</th>
              <th style="width:155px;">链路传导态势</th>
              <th>当期最新事实与提取数字（点击行看完整细则）</th>
            </tr>
          </thead>
          <tbody id="master-tbody"></tbody>
        </table>
      </div>
    </div>

    <!-- Zone 3: Bottom Details (Stream / Process Routes / Transmission / L2) -->
    <div class="card" id="bottom-details">
      <div class="tab-bar">
        <div class="seg" role="tablist">
          <button id="tab-stream" type="button" onclick="setBottomTab('stream')">🌊 全链时间流水</button>
          <button id="tab-routes" type="button" onclick="setBottomTab('routes')">⚔️ 四大工艺路线对比</button>
          <button id="tab-flow" type="button" onclick="setBottomTab('flow')">🔗 跨环节传导监测</button>
          <button id="tab-l2" type="button" onclick="setBottomTab('l2')">📈 L2 行情脉冲对照</button>
        </div>
        <div id="bottom-toolbar" class="ctrl-row"></div>
      </div>
      <div id="bottom-content"></div>
    </div>

    <div class="footer" id="footer-meta"></div>
  </div>

  <!-- Slide-over Node Detail Drawer -->
  <div id="drawer-backdrop" class="drawer-backdrop" onclick="closeDrawer()"></div>
  <aside id="node-drawer" class="drawer" aria-hidden="true">
    <div class="drawer-head">
      <div id="drawer-head-info" style="min-width:0;"></div>
      <div class="ctrl-row" style="flex-shrink:0;">
        <button class="btn sm" type="button" onclick="stepDrawerNode(-1)" title="上一节点">↑</button>
        <button class="btn sm" type="button" onclick="stepDrawerNode(1)" title="下一节点">↓</button>
        <button class="btn sm" type="button" onclick="closeDrawer()" title="关闭 (ESC)">✕</button>
      </div>
    </div>
    <div id="drawer-body" class="drawer-body"></div>
  </aside>

  <script>
    const BUNDLE = __TRACKER_BUNDLE_DATA__;

    const SIGNAL_META = {
      price_up:        { label: "💰 涨价/反弹", cls: "bull",   group: "price" },
      price_down:      { label: "💰 下跌/承压", cls: "bear",   group: "price" },
      price_quote:     { label: "🏷️ 现货/报价", cls: "cyan",   group: "price" },
      supply_tight:    { label: "🏭 检修/收紧", cls: "warn",   group: "supply" },
      supply_loose:    { label: "🏭 扩产/宽松", cls: "info",   group: "supply" },
      inventory_draw:  { label: "📦 去库/降库", cls: "bull",   group: "inventory" },
      inventory_build: { label: "📦 累库/过剩", cls: "bear",   group: "inventory" },
      margin:          { label: "📊 价差/成本", cls: "purple", group: "margin" },
      policy_geo:      { label: "🏛️ 政策/地缘", cls: "info",   group: "policy" },
      risk:            { label: "⚠️ 风险警示",  cls: "bear",   group: "risk" }
    };

    const REL_ZH = {
      cost_push: "成本推动",
      substitute_benefit: "路线替代",
      profit_lift: "盈利直连",
      demand_pull: "需求拉动",
      logistics: "航运物流"
    };

    const CONF_ZH = {
      official: "官宣",
      media_reported: "媒体",
      rumor_or_commentary: "传闻"
    };

    const state = {
      chainIdx: 0,
      granularity: "daily",
      windowMode: "all",
      frameIdx: 0,
      playing: false,
      playTimer: null,
      routeId: "all",
      stageFilter: "all",
      sortMode: "path",
      search: "",
      onlyActive: false,
      onlyOps: false,
      onlyFlow: false,
      compact: false,
      collapsedStages: new Set(),
      selectedNodeId: null,
      bottomTab: "stream",
      streamFilter: "all",
      streamNodeId: null,
      streamAsc: false,
      visibleNodeIds: [],
      computed: null
    };

    function esc(s) {
      return String(s == null ? "" : s)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }
    function safeUrl(u) {
      const s = String(u || "").trim();
      return /^https?:\/\//i.test(s) ? s : "#";
    }
    function curChain() { return BUNDLE.chains[state.chainIdx] || BUNDLE.chains[0]; }
    function curFrames() {
      const c = curChain();
      if (state.granularity === "session" && c.session_frames && c.session_frames.length > 0) {
        return c.session_frames;
      }
      return c.daily_frames || [];
    }

    function initChainDefaults() {
      const c = curChain();
      const dailyLen = (c.daily_frames || []).length;
      const sessLen = (c.session_frames || []).length;
      state.granularity = (dailyLen <= 3 && sessLen >= 2) ? "session" : "daily";
      state.windowMode = (state.granularity === "session") ? "all" : (dailyLen <= 1 ? "all" : "7d");
      const frames = curFrames();
      state.frameIdx = Math.max(0, frames.length - 1);
      state.routeId = c.default_route || "all";
      state.stageFilter = "all";
      state.selectedNodeId = null;
      state.streamNodeId = null;
      state.collapsedStages = new Set();

      // Populate stage selector
      const sel = document.getElementById("stage-filter");
      sel.innerHTML = `<option value="all">全部生产阶段</option>` +
        c.stages.map(s => `<option value="${s.index}">${esc(s.name)}</option>`).join("");
    }

    function getWindowBounds() {
      const frames = curFrames();
      if (!frames.length) return { frame: null, startDate: "", endAt: "", inFrameIds: new Set() };
      const idx = Math.max(0, Math.min(state.frameIdx, frames.length - 1));
      const frame = frames[idx];
      const endAt = frame.end_at;
      const inFrameIds = new Set();

      if (state.windowMode === "frame") {
        inFrameIds.add(frame.id);
        return { frame, startDate: frame.date, onlyBucketId: state.granularity === "session" ? frame.id : null, endAt, inFrameIds };
      }
      if (state.windowMode === "all") {
        for (let i = 0; i <= idx; i++) inFrameIds.add(frames[i].id);
        return { frame, startDate: "", onlyBucketId: null, endAt, inFrameIds };
      }
      const daysBack = state.windowMode === "3d" ? 2 : 6;
      const dt = new Date(frame.date + "T00:00:00Z");
      dt.setUTCDate(dt.getUTCDate() - daysBack);
      const startDate = dt.toISOString().slice(0, 10);
      for (let i = 0; i <= idx; i++) {
        if (frames[i].date >= startDate) inFrameIds.add(frames[i].id);
      }
      return { frame, startDate, onlyBucketId: null, endAt, inFrameIds };
    }

    function computeState() {
      const c = curChain();
      const frames = curFrames();
      const bounds = getWindowBounds();
      const stageMap = {};
      for (const s of c.stages) stageMap[s.index] = s;
      const nodeMap = {};
      for (const n of c.nodes) nodeMap[n.id] = n;

      // Build per-node sparkline counts across ALL frames (for temporal context)
      const frameIdxMap = {};
      frames.forEach((f, i) => { frameIdxMap[f.id] = i; });
      const sparkCounts = {};
      for (const n of c.nodes) sparkCounts[n.id] = new Array(frames.length).fill(0);

      for (const ev of c.events) {
        const key = state.granularity === "session" ? ev.bucket_id : ev.date;
        const fi = frameIdxMap[key];
        if (fi === undefined) continue;
        for (const nid of ev.matched_nodes) {
          if (sparkCounts[nid]) sparkCounts[nid][fi] += 1;
        }
      }

      // Strict-PIT filter: NEVER include events with captured_at > bounds.endAt
      const windowEvents = [];
      for (const ev of c.events) {
        if (bounds.endAt && ev.captured_at > bounds.endAt) continue;
        if (bounds.onlyBucketId) {
          if (ev.bucket_id !== bounds.onlyBucketId) continue;
        } else if (bounds.startDate) {
          if (ev.date < bounds.startDate) continue;
        }
        windowEvents.push(ev);
      }

      // Aggregate per-node direct stats
      const statsByNode = {};
      for (const n of c.nodes) {
        statsByNode[n.id] = {
          node: n,
          stageObj: stageMap[n.stage] || { name: "", short_name: "", color: "#64748b" },
          events: [],
          pos: 0, neg: 0, mix: 0, neu: 0,
          officialCount: 0, unexpectedCount: 0,
          signalCounts: {},
          opsCount: 0,
          heat: 0,
          metrics: [],
          latestCapturedAt: "",
          latestEvent: null,
          upstreamFlows: [],
          downstreamActive: [],
          spark: sparkCounts[n.id] || []
        };
      }

      // Sort windowEvents newest first for easy latest lookup
      const sortedDesc = [...windowEvents].sort((a, b) => b.captured_at.localeCompare(a.captured_at));

      for (const ev of sortedDesc) {
        const hasOps = ev.signal_tags.some(t =>
          t === "price_up" || t === "price_down" || t === "price_quote" ||
          t === "supply_tight" || t === "supply_loose" || t === "inventory_draw" || t === "inventory_build"
        );
        for (const nid of ev.matched_nodes) {
          const st = statsByNode[nid];
          if (!st) continue;
          st.events.push(ev);
          if (ev.polarity === "positive") st.pos += 1;
          else if (ev.polarity === "negative") st.neg += 1;
          else if (ev.polarity === "mixed") st.mix += 1;
          else st.neu += 1;
          if (ev.confirmation_level === "official") st.officialCount += 1;
          if (ev.is_unexpected) st.unexpectedCount += 1;
          if (hasOps) st.opsCount += 1;
          st.heat += ev.importance || 10;
          for (const t of ev.signal_tags) {
            st.signalCounts[t] = (st.signalCounts[t] || 0) + 1;
          }
          for (const m of ev.metrics) {
            if (st.metrics.length < 4 && !st.metrics.includes(m)) st.metrics.push(m);
          }
          if (!st.latestCapturedAt || ev.captured_at > st.latestCapturedAt) {
            st.latestCapturedAt = ev.captured_at;
            st.latestEvent = ev;
          }
        }
      }

      // Compute upstream-to-downstream transmission edges
      const activeEdges = [];
      for (const edge of c.edges) {
        const srcSt = statsByNode[edge.source];
        const tgtSt = statsByNode[edge.target];
        if (!srcSt || !tgtSt) continue;
        if (srcSt.events.length > 0) {
          const flowItem = {
            edge,
            sourceNode: srcSt.node,
            targetNode: tgtSt.node,
            sourceEvents: srcSt.events.length,
            sourceOps: srcSt.opsCount,
            sourceHeat: srcSt.heat,
            sourceTopSignals: Object.keys(srcSt.signalCounts).slice(0, 3),
            targetEvents: tgtSt.events.length,
            targetResponded: tgtSt.events.length > 0
          };
          tgtSt.upstreamFlows.push(flowItem);
          srcSt.downstreamActive.push(flowItem);
          activeEdges.push(flowItem);
        }
      }
      activeEdges.sort((a, b) => (b.sourceHeat * b.edge.coupling) - (a.sourceHeat * a.edge.coupling));

      // Compute status badge per node
      for (const nid of Object.keys(statsByNode)) {
        const st = statsByNode[nid];
        st.upstreamFlows.sort((a, b) => (b.sourceHeat * b.edge.coupling) - (a.sourceHeat * a.edge.coupling));
        const sc = st.signalCounts;
        if (st.events.length === 0) {
          if (st.upstreamFlows.length > 0) {
            st.statusLabel = "🟡 上游待传导";
            st.statusCls = "warn";
          } else {
            st.statusLabel = "⚪ 平稳静默";
            st.statusCls = "";
          }
        } else if (sc.risk || (st.neg > st.pos && st.neg >= 2)) {
          st.statusLabel = "🔴 风险 / 承压";
          st.statusCls = "bear";
        } else if (sc.supply_tight || sc.price_up || sc.inventory_draw) {
          st.statusLabel = "🟠 供给/价格异动";
          st.statusCls = "warn";
        } else if (st.pos > st.neg) {
          st.statusLabel = "🟢 催化活跃";
          st.statusCls = "bull";
        } else {
          st.statusLabel = "🔵 信息跟踪";
          st.statusCls = "info";
        }
      }

      state.computed = {
        chain: c,
        frames,
        bounds,
        stageMap,
        nodeMap,
        windowEvents: sortedDesc,
        statsByNode,
        activeEdges
      };
    }

    function renderHeader() {
      const c = curChain();
      document.getElementById("chain-badge").textContent = `${c.commodity_group} · ${c.nodes.length}环节`;
      document.getElementById("header-sub").textContent =
        `${c.subtitle} ｜ 参考体系：${c.reference_market} · 已扫描 ${c.stats.scanned_events} 条有效新闻（命中去重后 ${c.stats.events_count} 条，合并跨源重复 ${c.stats.dedup_merged} 条）`;
      const cSel = document.getElementById("chain-select");
      if (cSel.options.length !== BUNDLE.chains.length) {
        cSel.innerHTML = BUNDLE.chains.map((ch, i) =>
          `<option value="${i}" ${i === state.chainIdx ? "selected" : ""}>${esc(ch.short_name || ch.name)}</option>`
        ).join("");
      } else {
        cSel.value = String(state.chainIdx);
      }
      document.getElementById("footer-meta").textContent =
        `Event Radar Production Path Tracker (${c.version}) · 生成于 ${BUNDLE.generated_at} · 纯规则零大模型派生（严格 PIT captured_at 对齐，不修改底稿 JSONL）`;
    }

    function renderTimeline() {
      const { frames, bounds, windowEvents, statsByNode, activeEdges } = state.computed;
      document.getElementById("gran-daily").classList.toggle("active", state.granularity === "daily");
      document.getElementById("gran-session").classList.toggle("active", state.granularity === "session");
      for (const m of ["frame", "3d", "7d", "all"]) {
        document.getElementById(`win-${m}`).classList.toggle("active", state.windowMode === m);
      }
      document.getElementById("play-btn").textContent = state.playing ? "⏸ 暂停" : "▶ 回放";

      const pitEl = document.getElementById("pit-anchor-pill");
      if (!frames.length) {
        pitEl.textContent = "暂无归档时间帧";
        document.getElementById("tl-bars").innerHTML = `<div class="empty">暂无归档数据，运行 collect 后即可自动生成时间轴</div>`;
        document.getElementById("kpi-grid").innerHTML = "";
        return;
      }

      const activeFrame = bounds.frame;
      pitEl.textContent = `截至 ${activeFrame.label}`;

      const maxCnt = Math.max(1, ...frames.map(f => f.count));
      document.getElementById("tl-bars").innerHTML = frames.map((f, i) => {
        const h = f.count > 0 ? Math.max(16, Math.round((f.count / maxCnt) * 100)) : 8;
        const cls = i === state.frameIdx ? "tl-col active" : (bounds.inFrameIds.has(f.id) ? "tl-col in-win" : "tl-col");
        return `<div class="${cls}" onclick="jumpFrame(${i})" title="${esc(f.label)} · 命中 ${f.count} 条（价/供/库异动 ${f.ops_count}）">
          <div class="tl-bar-cnt">${f.count}</div>
          <div class="tl-bar-track"><div class="tl-bar" style="height:${h}%;"></div></div>
          <div class="tl-bar-lbl">${esc(f.short_label)}</div>
        </div>`;
      }).join("");

      const slider = document.getElementById("tl-slider");
      slider.max = String(Math.max(0, frames.length - 1));
      slider.value = String(state.frameIdx);
      document.getElementById("tl-start-lbl").textContent = frames[0].short_label;
      document.getElementById("tl-end-lbl").textContent = frames[frames.length - 1].short_label;

      // KPIs
      const nodesArr = Object.values(statsByNode);
      const directActive = nodesArr.filter(s => s.events.length > 0);
      const flowWaiting = nodesArr.filter(s => s.events.length === 0 && s.upstreamFlows.length > 0);
      const opsEvs = windowEvents.filter(e =>
        e.signal_tags.some(t => ["price_up","price_down","price_quote","supply_tight","supply_loose","inventory_draw","inventory_build"].includes(t))
      );
      const riskEvs = windowEvents.filter(e => e.signal_tags.includes("risk") || e.polarity === "negative");
      const hottest = [...directActive].sort((a, b) => b.heat - a.heat)[0];
      const pendingEdges = activeEdges.filter(e => !e.targetResponded);

      document.getElementById("kpi-grid").innerHTML = `
        <div class="kpi">
          <div class="kpi-lbl">当前窗口有效事件</div>
          <div class="kpi-val mono">${windowEvents.length} <span style="font-size:12px;color:var(--muted);font-weight:500;">条</span></div>
          <div class="kpi-sub">风险/负向 ${riskEvs.length} 条 · 严格 PIT 截止</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">路径节点覆盖</div>
          <div class="kpi-val mono">${directActive.length} / ${nodesArr.length}</div>
          <div class="kpi-sub">另有 ${flowWaiting.length} 个下游节点处上游待传导</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">价 / 供 / 库运营异动</div>
          <div class="kpi-val mono" style="color:var(--warn);">${opsEvs.length} <span style="font-size:12px;color:var(--muted);font-weight:500;">条</span></div>
          <div class="kpi-sub">自动识别报价、检修停产与库存变化</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">当期最热环节</div>
          <div class="kpi-val">${hottest ? esc(hottest.node.short_name) : "平稳"}</div>
          <div class="kpi-sub">${hottest ? `命中 ${hottest.events.length} 条 · 热度 ${Math.round(hottest.heat)}` : "当前窗口暂无直接催化"}</div>
        </div>
        <div class="kpi">
          <div class="kpi-lbl">上游触发传导链</div>
          <div class="kpi-val mono" style="color:var(--cyan);">${activeEdges.length} <span style="font-size:12px;color:var(--muted);font-weight:500;">条边</span></div>
          <div class="kpi-sub">下游尚未响应待观察：${pendingEdges.length} 条</div>
        </div>
      `;
    }

    function renderSparklineSvg(counts, activeIdx) {
      if (!counts || !counts.length) return `<span style="color:var(--muted);font-size:11px;">-</span>`;
      const w = 88, h = 24, pad = 2;
      const maxV = Math.max(1, ...counts);
      const step = counts.length > 1 ? (w - pad * 2) / (counts.length - 1) : 0;
      const pts = counts.map((v, i) => {
        const x = counts.length > 1 ? pad + i * step : w / 2;
        const y = h - pad - (v / maxV) * (h - pad * 2 - 2);
        return [x, y, v];
      });
      const poly = pts.map(p => `${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(" ");
      const ax = pts[Math.min(activeIdx, pts.length - 1)];
      const bars = pts.map((p, i) => {
        const bh = Math.max(1.5, h - pad - p[1]);
        const col = i === activeIdx ? "var(--accent)" : (p[2] > 0 ? "var(--cyan)" : "var(--border-strong)");
        const op = i === activeIdx ? "1" : (p[2] > 0 ? "0.55" : "0.28");
        const bw = Math.max(3, Math.min(10, (w - 8) / Math.max(counts.length, 3) - 1.5));
        return `<rect x="${(p[0] - bw / 2).toFixed(1)}" y="${p[1].toFixed(1)}" width="${bw.toFixed(1)}" height="${bh.toFixed(1)}" rx="1.5" fill="${col}" opacity="${op}"/>`;
      }).join("");
      const line = counts.length > 1
        ? `<polyline points="${poly}" fill="none" stroke="var(--accent)" stroke-width="1.3" opacity="0.65"/>`
        : "";
      const dot = ax ? `<circle cx="${ax[0].toFixed(1)}" cy="${ax[1].toFixed(1)}" r="2.7" fill="var(--accent)"/>` : "";
      return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" aria-hidden="true">${bars}${line}${dot}</svg>`;
    }

    function renderMasterTable() {
      const { chain, statsByNode } = state.computed;

      // Render route pills
      const rObj = chain.routes.find(r => r.id === state.routeId) || chain.routes[0];
      document.getElementById("route-desc").textContent = rObj ? `当前追踪路径：${rObj.desc}` : "";
      document.getElementById("route-strip").innerHTML = chain.routes.map(r => {
        const cnt = chain.nodes.filter(n => r.id === "all" || (n.routes || []).includes(r.id)).length;
        return `<button class="route-pill ${r.id === state.routeId ? "active" : ""}" type="button" onclick="setRoute('${esc(r.id)}')">
          <span>${esc(r.short_name || r.name)}</span>
          <span class="mono" style="opacity:0.75;font-size:10.5px;">${cnt}</span>
        </button>`;
      }).join("");

      document.getElementById("f-active").classList.toggle("soft-on", state.onlyActive);
      document.getElementById("f-ops").classList.toggle("soft-on", state.onlyOps);
      document.getElementById("f-flow").classList.toggle("soft-on", state.onlyFlow);
      document.getElementById("density-btn").classList.toggle("soft-on", state.compact);
      document.getElementById("master-tbl").classList.toggle("compact", state.compact);

      const q = state.search.trim().toLowerCase();
      document.getElementById("search-clr").classList.toggle("show", q.length > 0);

      let rows = chain.nodes.map(n => statsByNode[n.id]);

      // Apply filters
      rows = rows.filter(st => {
        const n = st.node;
        if (state.routeId !== "all" && !(n.routes || []).includes(state.routeId)) return false;
        if (state.stageFilter !== "all" && String(n.stage) !== String(state.stageFilter)) return false;
        if (state.onlyActive && st.events.length === 0) return false;
        if (state.onlyOps && st.opsCount === 0) return false;
        if (state.onlyFlow && !(st.events.length === 0 && st.upstreamFlows.length > 0)) return false;
        if (q) {
          const hay = [
            n.name, n.short_name, n.symbol, n.etf_symbol, n.spot_ref, n.role,
            ...(st.events.slice(0, 6).map(e => `${e.summary} ${e.title} ${(e.metrics || []).join(" ")}`))
          ].join(" ").toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });

      // Apply sort
      if (state.sortMode === "heat") {
        rows.sort((a, b) => (b.heat - a.heat) || (a.node.stage - b.node.stage) || (a.node.order - b.node.order));
      } else if (state.sortMode === "ops") {
        rows.sort((a, b) => (b.opsCount - a.opsCount) || (b.heat - a.heat) || (a.node.order - b.node.order));
      } else if (state.sortMode === "latest") {
        rows.sort((a, b) => (b.latestCapturedAt || "").localeCompare(a.latestCapturedAt || "") || (b.heat - a.heat));
      } else {
        rows.sort((a, b) => (a.node.stage - b.node.stage) || (a.node.order - b.node.order));
      }

      state.visibleNodeIds = rows.map(r => r.node.id);
      document.getElementById("table-count-pill").textContent = `显示 ${rows.length} / ${chain.nodes.length} 环节`;

      const tbody = document.getElementById("master-tbody");
      if (!rows.length) {
        tbody.innerHTML = `<tr><td colspan="7"><div class="empty">当前筛选条件下无匹配生产环节，可尝试清空搜索或关闭快筛开关。</div></td></tr>`;
        return;
      }

      const renderNodeRow = (st) => {
        const n = st.node;
        const isSel = state.selectedNodeId === n.id;
        const isQuiet = st.events.length === 0 && st.upstreamFlows.length === 0;
        const ppPct = Math.round((n.pricing_power || 0.5) * 100);
        const ppTxt = ppPct >= 75 ? "强" : (ppPct >= 50 ? "中" : "弱");

        const sigKeys = Object.keys(st.signalCounts);
        const sigHtml = sigKeys.length
          ? `<div class="sig-stack">${sigKeys.slice(0, 4).map(k => {
              const sm = SIGNAL_META[k] || { label: k, cls: "" };
              const cnt = st.signalCounts[k];
              return `<span class="pill ${sm.cls}">${esc(sm.label)}${cnt > 1 ? `×${cnt}` : ""}</span>`;
            }).join("")}</div>`
          : `<span style="color:var(--muted);font-size:11.5px;">暂无运营异动</span>`;

        const totalEv = st.events.length;
        const posW = totalEv ? (st.pos / totalEv) * 100 : 0;
        const negW = totalEv ? (st.neg / totalEv) * 100 : 0;
        const neuW = totalEv ? Math.max(0, 100 - posW - negW) : 0;

        const evCell = totalEv > 0
          ? `<div>
              <span class="mono" style="font-weight:700;font-size:14px;">${totalEv}</span>
              <span style="font-size:11px;color:var(--muted);"> 条</span>
              ${st.officialCount ? `<span class="tag-mini" style="margin-left:3px;color:var(--cyan);">官${st.officialCount}</span>` : ""}
              <div class="pol-bar" title="正${st.pos} / 中${st.neu + st.mix} / 负${st.neg}">
                <div class="pol-pos" style="width:${posW}%;"></div>
                <div class="pol-neu" style="width:${neuW}%;"></div>
                <div class="pol-neg" style="width:${negW}%;"></div>
              </div>
            </div>`
          : `<span class="mono" style="color:var(--muted);">0</span>`;

        const topFlow = st.upstreamFlows[0];
        const flowHint = topFlow
          ? `<div class="flow-hint">← ${esc(topFlow.sourceNode.short_name)}(${topFlow.sourceEvents}) · ${esc(topFlow.edge.lag_days || "滞后传导")}</div>`
          : (st.downstreamActive.length
            ? `<div class="flow-hint">→ 影响下游 ${st.downstreamActive.length} 环节</div>`
            : `<div class="flow-hint">${esc(n.lead_time_note)}</div>`);

        const latestHtml = st.latestEvent
          ? `<div class="latest-fact" title="${esc(st.latestEvent.summary)}">
              <span class="mono" style="color:var(--muted);font-size:11px;margin-right:4px;">${esc(st.latestEvent.captured_at.slice(5, 16).replace("T", " "))}</span>
              ${esc(st.latestEvent.summary)}
            </div>
            ${st.metrics.length ? `<div class="metric-row">${st.metrics.map(m => `<span class="metric-chip">${esc(m)}</span>`).join("")}</div>` : ""}`
          : `<div style="font-size:11.5px;color:var(--muted);">${esc(n.role.slice(0, 52))}…</div>`;

        const routeTags = (n.routes || []).filter(r => r !== "all" && r !== "routes_compare").slice(0, 3)
          .map(r => `<span class="tag-mini">${esc(r.toUpperCase())}</span>`).join("");

        return `<tr class="node-row ${isSel ? "selected" : ""} ${isQuiet ? "quiet" : ""}" onclick="openDrawer('${esc(n.id)}')">
          <td>
            <div class="node-cell">
              <div class="node-rail" style="background:${esc(st.stageObj.color)};"></div>
              <div style="min-width:0;">
                <div class="node-name">${esc(n.short_name)}</div>
                <div class="node-sub">
                  <span class="mono">${esc(n.symbol || n.etf_symbol)}</span>
                  ${routeTags}
                </div>
              </div>
            </div>
          </td>
          <td>
            <div style="font-size:12px;font-weight:600;">${esc(n.spot_ref)}</div>
            <div class="node-sub">
              <span>定价权 ${ppTxt}</span>
              <span class="pp-bar"><span class="pp-fill" style="width:${ppPct}%;"></span></span>
              ${n.etf_symbol ? `<span class="mono">${esc(n.etf_symbol)}</span>` : ""}
            </div>
          </td>
          <td>${renderSparklineSvg(st.spark, state.frameIdx)}</td>
          <td>${sigHtml}</td>
          <td>${evCell}</td>
          <td>
            <span class="pill ${st.statusCls}">${esc(st.statusLabel)}</span>
            ${flowHint}
          </td>
          <td>${latestHtml}</td>
        </tr>`;
      };

      // Group by stage when in default path order; flat list when custom-sorted
      if (state.sortMode === "path") {
        const grouped = new Map();
        for (const st of rows) {
          const sIdx = st.node.stage;
          if (!grouped.has(sIdx)) grouped.set(sIdx, []);
          grouped.get(sIdx).push(st);
        }
        let html = "";
        for (const [sIdx, list] of grouped.entries()) {
          const sObj = state.computed.stageMap[sIdx] || { name: `阶段 ${sIdx}`, color: "#64748b", description: "" };
          const collapsed = state.collapsedStages.has(sIdx);
          const hitNodes = list.filter(x => x.events.length > 0).length;
          const totalEv = list.reduce((acc, x) => acc + x.events.length, 0);
          const totalOps = list.reduce((acc, x) => acc + x.opsCount, 0);
          html += `<tr class="stage-row" onclick="toggleStage(${sIdx})">
            <td colspan="7">
              <div class="stage-head">
                <div class="stage-left">
                  <span style="font-size:11px;color:var(--muted);width:12px;">${collapsed ? "▶" : "▼"}</span>
                  <span class="stage-dot" style="background:${esc(sObj.color)};"></span>
                  <span>${esc(sObj.name)}</span>
                  <span style="font-weight:400;color:var(--muted);font-size:11.5px;">${esc(sObj.description || "")}</span>
                </div>
                <div class="stage-right mono">
                  <span>活跃 ${hitNodes}/${list.length}</span>
                  <span>·</span>
                  <span>命中 ${totalEv} 次</span>
                  ${totalOps ? `<span>·</span><span style="color:var(--warn);">异动 ${totalOps}</span>` : ""}
                </div>
              </div>
            </td>
          </tr>`;
          if (!collapsed) {
            html += list.map(renderNodeRow).join("");
          }
        }
        tbody.innerHTML = html;
      } else {
        tbody.innerHTML = rows.map(renderNodeRow).join("");
      }
    }

    function renderBottomSection() {
      for (const t of ["stream", "routes", "flow", "l2"]) {
        document.getElementById(`tab-${t}`).classList.toggle("active", state.bottomTab === t);
      }
      const tb = document.getElementById("bottom-toolbar");
      const content = document.getElementById("bottom-content");
      const { chain, windowEvents, statsByNode, nodeMap, activeEdges } = state.computed;

      if (state.bottomTab === "stream") {
        const filters = [
          ["all", "全部流水"],
          ["price", "💰 价格报价"],
          ["supply", "🏭 供给检修"],
          ["inventory", "📦 库存"],
          ["margin", "📊 价差"],
          ["policy", "🏛️ 政策地缘"],
          ["risk", "⚠️ 风险"]
        ];
        const focusChip = state.streamNodeId && nodeMap[state.streamNodeId]
          ? `<button class="btn sm soft-on" type="button" onclick="clearStreamNode()">节点聚焦：${esc(nodeMap[state.streamNodeId].short_name)} ×</button>`
          : "";
        tb.innerHTML = filters.map(([k, lbl]) =>
          `<button class="btn sm ${state.streamFilter === k ? "soft-on" : ""}" type="button" onclick="setStreamFilter('${k}')">${lbl}</button>`
        ).join("") + focusChip +
          `<button class="btn sm" type="button" onclick="toggleStreamOrder()">${state.streamAsc ? "↑ 最早优先" : "↓ 最新优先"}</button>`;

        const q = state.search.trim().toLowerCase();
        let evs = windowEvents.filter(ev => {
          if (state.streamNodeId && !ev.matched_nodes.includes(state.streamNodeId)) return false;
          if (state.routeId !== "all") {
            const inRoute = ev.matched_nodes.some(nid => ((nodeMap[nid] || {}).routes || []).includes(state.routeId));
            if (!inRoute) return false;
          }
          if (state.streamFilter !== "all") {
            const matchGrp = ev.signal_tags.some(t => (SIGNAL_META[t] || {}).group === state.streamFilter);
            if (!matchGrp) return false;
          }
          if (q) {
            const hay = `${ev.summary} ${ev.title} ${ev.source} ${(ev.metrics || []).join(" ")} ${ev.matched_nodes.map(id => (nodeMap[id] || {}).short_name || "").join(" ")}`.toLowerCase();
            if (!hay.includes(q)) return false;
          }
          return true;
        });
        if (state.streamAsc) evs = [...evs].reverse();

        if (!evs.length) {
          content.innerHTML = `<div class="empty">当前时间窗口与筛选条件下暂无流水记录。</div>`;
          return;
        }
        const shown = evs.slice(0, 80);
        content.innerHTML = `<div class="stream-list">${shown.map(ev => {
          const polCls = ev.polarity === "positive" ? "bull" : (ev.polarity === "negative" ? "bear" : (ev.polarity === "mixed" ? "warn" : ""));
          const polTxt = ev.polarity === "positive" ? "正向" : (ev.polarity === "negative" ? "负向" : (ev.polarity === "mixed" ? "多空分化" : "中性"));
          const nodeBtns = ev.matched_nodes.map(nid => {
            const n = nodeMap[nid];
            return n ? `<button class="node-jump" type="button" onclick="openDrawer('${esc(nid)}')">${esc(n.short_name)}</button>` : "";
          }).join("");
          const sigPills = ev.signal_tags.map(t => {
            const sm = SIGNAL_META[t];
            return sm ? `<span class="pill ${sm.cls}">${esc(sm.label)}</span>` : "";
          }).join("");
          const metricsHtml = (ev.metrics || []).map(m => `<span class="metric-chip">${esc(m)}</span>`).join("");

          // Find immediate downstream targets of matched nodes
          const dsNames = [];
          for (const e of chain.edges) {
            if (ev.matched_nodes.includes(e.source) && !ev.matched_nodes.includes(e.target) && nodeMap[e.target]) {
              const label = `${nodeMap[e.target].short_name}(${e.lag_days || "滞后"})`;
              if (!dsNames.includes(label) && dsNames.length < 3) dsNames.push(label);
            }
          }

          return `<div class="stream-item">
            <div class="stream-top">
              <div class="ctrl-row">
                <span class="mono" style="font-size:11.5px;color:var(--cyan);font-weight:700;">${esc(ev.captured_at.slice(0, 16).replace("T", " "))}</span>
                <span class="pill ${polCls}">${polTxt}</span>
                <span class="pill">${esc(CONF_ZH[ev.confirmation_level] || "媒体")}</span>
                ${ev.is_unexpected ? `<span class="pill warn">⚡突发</span>` : ""}
                ${ev.source_count > 1 ? `<span class="pill info">跨源×${ev.source_count}</span>` : ""}
                ${sigPills}
              </div>
              <div class="ctrl-row">${nodeBtns}</div>
            </div>
            <div>
              <a class="stream-headline" href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${esc(ev.summary)}</a>
              ${metricsHtml ? `<span style="margin-left:6px;">${metricsHtml}</span>` : ""}
            </div>
            <div class="stream-meta">
              <span>来源：<code>${esc(ev.source)}</code></span>
              <span>·</span>
              <span>发布(UTC+8)：${esc(ev.published_at.slice(0, 16).replace("T", " "))}</span>
              ${dsNames.length ? `<span>·</span><span style="color:var(--warn);">潜在传导 → ${esc(dsNames.join(" / "))}</span>` : ""}
            </div>
          </div>`;
        }).join("")}</div>` +
        (evs.length > shown.length ? `<div class="empty">已展示前 ${shown.length} 条（共 ${evs.length} 条，可用上方搜索/节点聚焦进一步收敛）</div>` : "");
        return;
      }

      if (state.bottomTab === "routes") {
        tb.innerHTML = `<span class="pill info">对比原油 / 煤化工 / 轻烃 / PDH 四大工艺路线当期实时催化</span>`;
        const prs = chain.process_routes || [];
        if (!prs.length) {
          content.innerHTML = `<div class="empty">当前物品配置未定义工艺路线对比卡片。</div>`;
          return;
        }
        content.innerHTML = `<div class="route-compare-grid">${prs.map(pr => {
          const fSt = statsByNode[pr.feedstock_node];
          const pSt = statsByNode[pr.process_node];
          const outs = (pr.output_nodes || []).map(id => statsByNode[id]).filter(Boolean);
          return `<div class="rc-card">
            <div class="rc-head">
              <h3>${esc(pr.name)}</h3>
              <span class="pill info">${esc(pr.badge)}</span>
            </div>
            <div class="rc-kv"><b>成本公式：</b>${esc(pr.cost_formula_note)}</div>
            <div class="rc-kv"><b>盈亏节点：</b>${esc(pr.breakeven_note)}</div>
            <div class="d-box" style="padding:8px 10px;display:flex;flex-direction:column;gap:5px;">
              ${fSt ? `<div style="display:flex;justify-content:space-between;align-items:center;">
                <button class="node-jump" type="button" onclick="openDrawer('${esc(fSt.node.id)}')">原料：${esc(fSt.node.short_name)}</button>
                <span class="pill ${fSt.statusCls}">${fSt.events.length}条 · ${esc(fSt.statusLabel)}</span>
              </div>` : ""}
              ${pSt ? `<div style="display:flex;justify-content:space-between;align-items:center;">
                <button class="node-jump" type="button" onclick="openDrawer('${esc(pSt.node.id)}')">装置：${esc(pSt.node.short_name)}</button>
                <span class="pill ${pSt.statusCls}">${pSt.events.length}条 · ${esc(pSt.statusLabel)}</span>
              </div>` : ""}
              <div style="display:flex;flex-wrap:wrap;gap:4px;margin-top:2px;">
                <span style="font-size:11px;color:var(--muted);">产出树脂：</span>
                ${outs.map(o => `<button class="node-jump" type="button" onclick="openDrawer('${esc(o.node.id)}')">${esc(o.node.short_name)}(${o.events.length})</button>`).join("")}
              </div>
            </div>
            <div class="rc-kv" style="color:var(--bull);"><b>核心优势：</b>${esc(pr.strength)}</div>
            <div class="rc-kv" style="color:var(--bear);"><b>主要命门：</b>${esc(pr.vulnerability)}</div>
          </div>`;
        }).join("")}</div>`;
        return;
      }

      if (state.bottomTab === "flow") {
        tb.innerHTML = `<span class="pill cyan">活跃上游传导边：${activeEdges.length} 条（按上游催化强度 × 耦合度排序）</span>`;
        if (!activeEdges.length) {
          content.innerHTML = `<div class="empty">当前时间窗口尚无上游节点触发传导信号。</div>`;
          return;
        }
        content.innerHTML = `<div class="table-wrap"><table class="edge-tbl">
          <thead>
            <tr>
              <th>上游触发环节</th>
              <th>传导机制 & 耦合度</th>
              <th>经验滞后期</th>
              <th>下游承接环节</th>
              <th>下游当期响应状态</th>
            </tr>
          </thead>
          <tbody>
            ${activeEdges.slice(0, 40).map(item => {
              const rel = REL_ZH[item.edge.relation] || item.edge.relation;
              const respBadge = item.targetResponded
                ? `<span class="pill bull">✓ 下游已有 ${item.targetEvents} 条催化</span>`
                : `<span class="pill warn">⏳ 暂未出现直接新闻（待观察）</span>`;
              return `<tr>
                <td>
                  <button class="node-jump" type="button" onclick="openDrawer('${esc(item.sourceNode.id)}')">${esc(item.sourceNode.short_name)}</button>
                  <span class="mono" style="font-size:11px;color:var(--muted);margin-left:5px;">${item.sourceEvents}条 / 异动${item.sourceOps}</span>
                </td>
                <td>
                  <span class="pill">${esc(rel)}</span>
                  <span style="margin-left:6px;">${esc(item.edge.mechanism)}</span>
                  <span class="mono" style="color:var(--muted);margin-left:5px;">(${Math.round(item.edge.coupling * 100)}%)</span>
                </td>
                <td class="mono">${esc(item.edge.lag_days || "-")}</td>
                <td>
                  <button class="node-jump" type="button" onclick="openDrawer('${esc(item.targetNode.id)}')">${esc(item.targetNode.short_name)}</button>
                </td>
                <td>${respBadge}</td>
              </tr>`;
            }).join("")}
          </tbody>
        </table></div>`;
        return;
      }

      // Tab 4: L2 impulse verification
      const l2Rows = [];
      for (const ev of windowEvents) {
        for (const rec of (ev.l2 || [])) {
          l2Rows.push({ ev, rec });
        }
      }
      tb.innerHTML = `<span class="pill mono">当期命中 L2 脉冲样本：${l2Rows.length} 条</span>`;
      if (!l2Rows.length) {
        content.innerHTML = `<div class="empty">
          当前归档的 <code>data/l2/</code> 暂无与本生产路径对齐的行情脉冲记录。<br/>
          当接入外部日线行情并运行 <code>python3 -m event_radar label-impulse --market-data &lt;行情文件&gt; --write-l2</code> 后，此处将自动展示每条上游/塑胶催化对应的 T+1 / T+3 / T+5 基准 ETF 与个股脉冲收益。
        </div>`;
        return;
      }
      const fmtPct = (v) => v == null ? "-" : `${v >= 0 ? "+" : ""}${Number(v).toFixed(2)}%`;
      content.innerHTML = `<div class="table-wrap"><table class="edge-tbl">
        <thead>
          <tr><th>捕获时间</th><th>命中节点</th><th>客观摘要</th><th>对齐标的</th><th>T1 日期</th><th>次日开盘跳空</th><th>T+1 日内</th><th>3日最大脉冲</th><th>T+3 收盘</th></tr>
        </thead>
        <tbody>
          ${l2Rows.slice(0, 60).map(({ ev, rec }) => `<tr>
            <td class="mono">${esc(ev.captured_at.slice(5, 16).replace("T", " "))}</td>
            <td>${ev.matched_nodes.map(id => `<button class="node-jump" type="button" onclick="openDrawer('${esc(id)}')">${esc((nodeMap[id] || {}).short_name || id)}</button>`).join(" ")}</td>
            <td><a class="stream-headline" href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${esc(ev.summary)}</a></td>
            <td class="mono">${esc(rec.target_symbol)}</td>
            <td class="mono">${esc(rec.t1_date)}</td>
            <td class="mono">${fmtPct(rec.next_open_gap_pct)}</td>
            <td class="mono">${fmtPct(rec.open_to_close_t1_pct)}</td>
            <td class="mono">${fmtPct(rec.max_impulse_3d_pct)}</td>
            <td class="mono">${fmtPct(rec.close_t3_pct)}</td>
          </tr>`).join("")}
        </tbody>
      </table></div>`;
    }

    function renderDrawer() {
      const drawer = document.getElementById("node-drawer");
      const backdrop = document.getElementById("drawer-backdrop");
      const nid = state.selectedNodeId;
      if (!nid || !state.computed.statsByNode[nid]) {
        drawer.classList.remove("open");
        backdrop.classList.remove("open");
        drawer.setAttribute("aria-hidden", "true");
        return;
      }
      const st = state.computed.statsByNode[nid];
      const n = st.node;
      const { chain, frames, statsByNode } = state.computed;

      document.getElementById("drawer-head-info").innerHTML = `
        <div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px;">
          <span class="stage-dot" style="background:${esc(st.stageObj.color)};"></span>
          <strong style="font-size:16px;">${esc(n.name)}</strong>
          <span class="pill ${st.statusCls}">${esc(st.statusLabel)}</span>
        </div>
        <div style="font-size:12px;color:var(--muted);margin-top:4px;display:flex;flex-wrap:wrap;gap:8px;">
          <span>${esc(st.stageObj.name)}</span>
          <span class="mono">${esc(n.symbol)}</span>
          ${n.etf_symbol ? `<span class="mono">ETF: ${esc(n.etf_symbol)}</span>` : ""}
        </div>
      `;

      const upEdges = chain.edges.filter(e => e.target === nid);
      const downEdges = chain.edges.filter(e => e.source === nid);

      const maxSpark = Math.max(1, ...(st.spark || [0]));
      const miniBars = (frames || []).map((f, i) => {
        const v = (st.spark || [])[i] || 0;
        const h = v > 0 ? Math.max(18, Math.round((v / maxSpark) * 100)) : 8;
        return `<div style="flex:1;min-width:22px;display:flex;flex-direction:column;align-items:center;gap:2px;cursor:pointer;" onclick="jumpFrame(${i})" title="${esc(f.label)}：${v} 条">
          <span class="mono" style="font-size:10px;color:${i === state.frameIdx ? "var(--accent)" : "var(--muted)"};">${v}</span>
          <div style="width:100%;height:34px;display:flex;align-items:flex-end;justify-content:center;">
            <div style="width:65%;max-width:18px;height:${h}%;border-radius:4px 4px 1px 1px;background:${i === state.frameIdx ? "var(--accent)" : (v > 0 ? "var(--cyan)" : "var(--border)")};"></div>
          </div>
          <span style="font-size:9.5px;color:var(--muted);white-space:nowrap;">${esc(f.short_label)}</span>
        </div>`;
      }).join("");

      const rn = n.regime_notes || {};
      const watchHtml = (n.watch_points || []).map(w => `<li>${esc(w)}</li>`).join("");

      document.getElementById("drawer-body").innerHTML = `
        <div style="display:flex;flex-wrap:wrap;gap:6px;">
          <button class="btn sm soft-on" type="button" onclick="focusStreamOnNode('${esc(nid)}')">🌊 在下方流水中聚焦此节点</button>
          <span class="pill">锚点：${esc(n.spot_ref)}</span>
          <span class="pill">库存节奏：${esc(n.inventory_cycle)}</span>
          <span class="pill">传导周期：${esc(n.lead_time_note)}</span>
        </div>

        <div>
          <div class="d-sec-title">节点定位与产业规律</div>
          <div class="d-box">
            <div>${esc(n.role)}</div>
            ${watchHtml ? `<ul style="margin:8px 0 0 18px;padding:0;color:var(--text-2);">${watchHtml}</ul>` : ""}
            <div style="margin-top:8px;padding-top:8px;border-top:1px dashed var(--border);display:flex;flex-direction:column;gap:4px;font-size:12px;">
              ${rn.tight_or_up ? `<div><span class="pill warn">紧缺/走强</span> ${esc(rn.tight_or_up)}</div>` : ""}
              ${rn.loose_or_down ? `<div><span class="pill bull">宽松/回落</span> ${esc(rn.loose_or_down)}</div>` : ""}
              ${rn.watch ? `<div><span class="pill">常态观察</span> ${esc(rn.watch)}</div>` : ""}
            </div>
          </div>
        </div>

        <div>
          <div class="d-sec-title">本节点时间轴活跃分布（点击柱子切换时间帧）</div>
          <div class="d-box" style="display:flex;gap:5px;overflow-x:auto;">${miniBars || "<span style='color:var(--muted);'>暂无数据</span>"}</div>
        </div>

        <div class="d-grid-2">
          <div>
            <div class="d-sec-title">上游输入来源 (${upEdges.length})</div>
            <div style="display:flex;flex-direction:column;gap:6px;">
              ${upEdges.length ? upEdges.map(e => {
                const sSt = statsByNode[e.source];
                if (!sSt) return "";
                return `<button class="neighbor-card" type="button" onclick="openDrawer('${esc(e.source)}')">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:4px;">
                    <b>← ${esc(sSt.node.short_name)}</b>
                    <span class="pill ${sSt.statusCls}">${sSt.events.length}条</span>
                  </div>
                  <div style="font-size:11px;color:var(--muted);">${esc(REL_ZH[e.relation] || e.relation)} · 滞后 ${esc(e.lag_days)} · 耦合 ${Math.round(e.coupling * 100)}%</div>
                  <div style="font-size:11.5px;color:var(--text-2);">${esc(e.mechanism)}</div>
                </button>`;
              }).join("") : `<div class="d-box" style="color:var(--muted);">源头起点节点</div>`}
            </div>
          </div>
          <div>
            <div class="d-sec-title">下游传导目标 (${downEdges.length})</div>
            <div style="display:flex;flex-direction:column;gap:6px;">
              ${downEdges.length ? downEdges.map(e => {
                const tSt = statsByNode[e.target];
                if (!tSt) return "";
                return `<button class="neighbor-card" type="button" onclick="openDrawer('${esc(e.target)}')">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:4px;">
                    <b>→ ${esc(tSt.node.short_name)}</b>
                    <span class="pill ${tSt.statusCls}">${tSt.events.length}条</span>
                  </div>
                  <div style="font-size:11px;color:var(--muted);">${esc(REL_ZH[e.relation] || e.relation)} · 滞后 ${esc(e.lag_days)} · 耦合 ${Math.round(e.coupling * 100)}%</div>
                  <div style="font-size:11.5px;color:var(--text-2);">${esc(e.mechanism)}</div>
                </button>`;
              }).join("") : `<div class="d-box" style="color:var(--muted);">终端消费节点</div>`}
            </div>
          </div>
        </div>

        <div>
          <div class="d-sec-title">当前窗口命中事件明细（共 ${st.events.length} 条 · 严格 PIT）</div>
          ${st.metrics.length ? `<div class="metric-row" style="margin-bottom:8px;">${st.metrics.map(m => `<span class="metric-chip">${esc(m)}</span>`).join("")}</div>` : ""}
          <div style="display:flex;flex-direction:column;gap:7px;">
            ${st.events.length ? st.events.slice(0, 30).map(ev => {
              const sigs = ev.signal_tags.map(t => SIGNAL_META[t] ? `<span class="pill ${SIGNAL_META[t].cls}">${esc(SIGNAL_META[t].label)}</span>` : "").join("");
              return `<div class="d-box" style="padding:8px 10px;">
                <div style="display:flex;flex-wrap:wrap;align-items:center;gap:5px;margin-bottom:4px;">
                  <span class="mono" style="font-size:11px;color:var(--cyan);">${esc(ev.captured_at.slice(0, 16).replace("T", " "))}</span>
                  <span class="pill">${esc(CONF_ZH[ev.confirmation_level] || "媒体")}</span>
                  ${ev.source_count > 1 ? `<span class="pill info">跨源×${ev.source_count}</span>` : ""}
                  ${sigs}
                </div>
                <a class="stream-headline" style="font-size:12.5px;" href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${esc(ev.summary)}</a>
                <div style="font-size:11px;color:var(--muted);margin-top:3px;">${esc(ev.source)}${ev.metrics.length ? ` · 数字：${esc(ev.metrics.join(" / "))}` : ""}</div>
              </div>`;
            }).join("") : `<div class="d-box" style="color:var(--muted);">当前时间窗口内本节点暂无直接命中新闻。可查看上方「上游输入来源」提前跟踪传导滞后期。</div>`}
          </div>
        </div>
      `;

      drawer.classList.add("open");
      backdrop.classList.add("open");
      drawer.setAttribute("aria-hidden", "false");
    }

    function renderAll() {
      computeState();
      renderHeader();
      renderTimeline();
      renderMasterTable();
      renderBottomSection();
      renderDrawer();
    }

    // ---- Event Handlers ----
    function onChainChange() {
      stopPlay();
      state.chainIdx = Number(document.getElementById("chain-select").value) || 0;
      initChainDefaults();
      renderAll();
    }
    function setGranularity(g) {
      stopPlay();
      state.granularity = g;
      const frames = curFrames();
      state.frameIdx = Math.max(0, frames.length - 1);
      renderAll();
    }
    function setWindowMode(m) {
      state.windowMode = m;
      renderAll();
    }
    function jumpFrame(i) {
      const frames = curFrames();
      if (!frames.length) return;
      state.frameIdx = Math.max(0, Math.min(i, frames.length - 1));
      renderAll();
    }
    function onSliderInput() {
      stopPlay();
      jumpFrame(Number(document.getElementById("tl-slider").value) || 0);
    }
    function stepFrame(delta) {
      stopPlay();
      jumpFrame(state.frameIdx + delta);
    }
    function jumpLatest() {
      stopPlay();
      jumpFrame(Math.max(0, curFrames().length - 1));
    }
    function stopPlay() {
      state.playing = false;
      if (state.playTimer) { clearInterval(state.playTimer); state.playTimer = null; }
    }
    function togglePlay() {
      const frames = curFrames();
      if (frames.length <= 1) return;
      if (state.playing) {
        stopPlay();
        renderTimeline();
        return;
      }
      state.playing = true;
      if (state.frameIdx >= frames.length - 1) state.frameIdx = 0;
      renderAll();
      state.playTimer = setInterval(() => {
        const fs = curFrames();
        if (state.frameIdx >= fs.length - 1) {
          stopPlay();
          renderTimeline();
          return;
        }
        state.frameIdx += 1;
        renderAll();
      }, 1100);
    }

    function setRoute(rid) { state.routeId = rid; renderAll(); }
    function onStageFilterChange() { state.stageFilter = document.getElementById("stage-filter").value; renderMasterTable(); }
    function onSortChange() { state.sortMode = document.getElementById("sort-select").value; renderMasterTable(); }
    function onSearchInput() { state.search = document.getElementById("search-input").value; renderMasterTable(); renderBottomSection(); }
    function clearSearch() { document.getElementById("search-input").value = ""; state.search = ""; renderMasterTable(); renderBottomSection(); }
    function toggleQuickFilter(key) { state[key] = !state[key]; renderMasterTable(); }
    function toggleDensity() { state.compact = !state.compact; renderMasterTable(); }
    function toggleStage(sIdx) {
      if (state.collapsedStages.has(sIdx)) state.collapsedStages.delete(sIdx);
      else state.collapsedStages.add(sIdx);
      renderMasterTable();
    }
    function toggleCollapseAll() {
      const stages = curChain().stages.map(s => s.index);
      if (state.collapsedStages.size < stages.length) state.collapsedStages = new Set(stages);
      else state.collapsedStages = new Set();
      renderMasterTable();
    }
    function exportCsv() {
      const { bounds, statsByNode } = state.computed;
      const csvEsc = (v) => `"${String(v == null ? "" : v).replace(/"/g, '""')}"`;
      const headers = ["时间锚点", "阶段", "节点", "代码/牌号", "参考锚", "状态", "事件数", "正向", "负向", "运营信号", "关键数字", "上游传导", "最新事实"];
      const lines = [headers.map(csvEsc).join(",")];
      const anchor = bounds.frame ? bounds.frame.label : "";
      for (const nid of state.visibleNodeIds) {
        const st = statsByNode[nid];
        if (!st) continue;
        const n = st.node;
        const sigs = Object.keys(st.signalCounts).map(k => (SIGNAL_META[k] || {}).label || k).join(" / ");
        const up = st.upstreamFlows.slice(0, 2).map(f => `${f.sourceNode.short_name}(${f.edge.lag_days})`).join("; ");
        lines.push([
          anchor, st.stageObj.name, n.name, n.symbol || n.etf_symbol, n.spot_ref,
          st.statusLabel, st.events.length, st.pos, st.neg, sigs,
          st.metrics.join(" / "), up, st.latestEvent ? st.latestEvent.summary : ""
        ].map(csvEsc).join(","));
      }
      const blob = new Blob(["\uFEFF" + lines.join("\n")], { type: "text/csv;charset=utf-8;" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `event-radar-${curChain().id}-${(bounds.frame ? bounds.frame.date : "snapshot")}.csv`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }

    function openDrawer(nid) { state.selectedNodeId = nid; renderMasterTable(); renderDrawer(); }
    function closeDrawer() { state.selectedNodeId = null; renderMasterTable(); renderDrawer(); }
    function stepDrawerNode(delta) {
      const ids = state.visibleNodeIds;
      if (!ids.length) return;
      const idx = ids.indexOf(state.selectedNodeId);
      const next = idx < 0 ? 0 : (idx + delta + ids.length) % ids.length;
      openDrawer(ids[next]);
    }
    function focusStreamOnNode(nid) {
      state.streamNodeId = nid;
      state.bottomTab = "stream";
      closeDrawer();
      renderBottomSection();
      document.getElementById("bottom-details").scrollIntoView({ behavior: "smooth", block: "start" });
    }
    function clearStreamNode() { state.streamNodeId = null; renderBottomSection(); }
    function setBottomTab(t) { state.bottomTab = t; renderBottomSection(); }
    function setStreamFilter(f) { state.streamFilter = f; renderBottomSection(); }
    function toggleStreamOrder() { state.streamAsc = !state.streamAsc; renderBottomSection(); }

    function toggleTheme() {
      const cur = document.documentElement.getAttribute("data-theme");
      const next = cur === "light" ? "dark" : "light";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("er_tracker_theme", next); } catch (_) {}
    }

    // Keyboard shortcuts: '/' focuses search, 'Escape' closes drawer
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && state.selectedNodeId) {
        closeDrawer();
      } else if (e.key === "/" && document.activeElement.tagName !== "INPUT" && document.activeElement.tagName !== "TEXTAREA") {
        e.preventDefault();
        document.getElementById("search-input").focus();
      }
    });

    // Optional live update detector on hosted GitHub Pages / Cloudflare Pages (silently ignored offline/file://)
    async function pollMeta() {
      if (location.protocol === "file:" || location.protocol === "about:") return;
      try {
        const res = await fetch("./meta.json?t=" + Date.now(), { cache: "no-store" });
        if (!res.ok) return;
        const meta = await res.json();
        const badge = document.getElementById("sync-badge");
        if (meta && meta.generated_at && meta.generated_at !== BUNDLE.generated_at) {
          badge.style.display = "inline-flex";
          badge.className = "pill warn";
          badge.textContent = "有新数据 · 点击刷新";
          badge.style.cursor = "pointer";
          badge.onclick = () => location.reload();
        }
      } catch (_) {}
    }

    try {
      const savedTheme = localStorage.getItem("er_tracker_theme");
      if (savedTheme === "light" || savedTheme === "dark") {
        document.documentElement.setAttribute("data-theme", savedTheme);
      }
    } catch (_) {}

    initChainDefaults();
    renderAll();
    setInterval(pollMeta, 180000);
  </script>
</body>
</html>
"""


def build_path_tracker(
    store: JsonlArchiveStore,
    rules_path: Path | None = None,
    max_days: int = 30,
    max_publish_lag_hours: float = 48.0,
) -> dict[str, Any]:
    """Generate standalone zero-CDN production-path timeline & summary table HTML.

    Writes `views/tracker.html` and `docs/tracker.html` (plus `docs/.nojekyll`) strictly
    from immutable L0+L1(+L2) archives without ever mutating `data/`.
    """
    rule_files = [rules_path] if rules_path else discover_tracker_rule_files()
    if not rule_files:
        rule_files = [project_root() / "rules" / "tracker_crude_oil.toml"]

    chains_payload: list[dict[str, Any]] = []
    for rpath in rule_files:
        cfg = load_tracker_rules(rpath)
        ds = collect_tracker_dataset(
            store=store,
            tracker_cfg=cfg,
            max_days=max_days,
            max_publish_lag_hours=max_publish_lag_hours,
        )
        chains_payload.append(ds)

    generated_at = now_utc8_iso()
    bundle = {
        "schema_version": "tracker-bundle-v1",
        "generated_at": generated_at,
        "chains": chains_payload,
    }

    json_blob = json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html_content = _TRACKER_HTML_TEMPLATE.replace("__TRACKER_BUNDLE_DATA__", json_blob)
    store.guard.assert_clean(html_content, context="path_tracker_html")

    views_path = store.data_dir / "views" / "tracker.html"
    docs_path = store.data_dir / "docs" / "tracker.html"
    nojekyll_path = store.data_dir / "docs" / ".nojekyll"

    for target in (views_path, docs_path):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(html_content, encoding="utf-8")
    nojekyll_path.parent.mkdir(parents=True, exist_ok=True)
    if not nojekyll_path.exists():
        nojekyll_path.write_text("", encoding="utf-8")

    primary = chains_payload[0]
    return {
        "chains_count": len(chains_payload),
        "primary_chain_id": primary["id"],
        "version": primary["version"],
        "nodes": len(primary["nodes"]),
        "edges": len(primary["edges"]),
        "events_count": primary["stats"]["events_count"],
        "dedup_merged": primary["stats"]["dedup_merged"],
        "daily_frames": len(primary["daily_frames"]),
        "session_frames": len(primary["session_frames"]),
        "views_tracker": str(views_path),
        "pages_tracker": str(docs_path),
        "bytes": len(html_content.encode("utf-8")),
    }
