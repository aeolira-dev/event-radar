"""Zero-LLM declarative commodity production-path timeline & master summary table engine (v2).

Reads one or more external TOML production-path specs (e.g. `rules/tracker_crude_oil.toml`),
strictly reads immutable L0 + L1 (and optional L2) JSONL archives without modifying them,
deduplicates cross-source stories with strict Point-in-Time (`captured_at`) alignment,
prioritizes macro & industry-wide signals (auto-folding routine single-company chatter),
and emits a calm, visual-first zero-CDN interactive HTML tracker (`views/tracker.html` &
`docs/tracker.html`) featuring a top timeline scrubber, horizontal 5-stage pipeline view,
clean 5-column inline-expandable master table (no cramped sidebar), and bottom stream.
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
_OPS_TAGS = frozenset(
    {
        "price_up",
        "price_down",
        "price_quote",
        "supply_tight",
        "supply_loose",
        "inventory_draw",
        "inventory_build",
        "margin",
        "policy_geo",
    }
)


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


def _compile_company_noise(cfg: dict[str, Any]) -> list[re.Pattern[str]]:
    raw_pats = list((cfg.get("company_noise") or {}).get("patterns", []))
    return [re.compile(str(p), re.IGNORECASE) for p in raw_pats if str(p).strip()]


def classify_event_signals(
    text: str,
    fact: L1Fact | None,
    compiled_signals: dict[str, list[re.Pattern[str]]],
    company_noise_patterns: list[re.Pattern[str]] | None = None,
) -> dict[str, Any]:
    """Deterministically extract operational signals, concrete numbers, and macro/industry vs company scope."""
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

    metrics: list[str] = []
    seen_m: set[str] = set()

    def _add_metric(raw: str) -> None:
        val = re.sub(r"\s+", "", raw.strip())
        val = re.sub(r"^(?:指数为|指数报)", "", val)
        if not val or len(val) > 22:
            return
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
        if len(metrics) >= 4:
            break

    # Distinguish macro & industry-wide signals from routine single-company chatter
    noise_hit = bool(company_noise_patterns and any(p.search(text) for p in company_noise_patterns))
    raw_scope = fact.impact_scope if fact else "industry"
    has_industry_ops = any(t in _OPS_TAGS for t in tags)
    if noise_hit:
        is_company_routine = True
        eff_scope = "company"
    elif raw_scope == "company" and not has_industry_ops and (fact is None or fact.event_type not in ("policy_macro", "industry_supply")):
        is_company_routine = True
        eff_scope = "company"
    else:
        is_company_routine = False
        eff_scope = raw_scope if raw_scope in ("macro", "industry") else ("industry" if has_industry_ops else "company")

    conf = fact.confirmation_level if fact else "media_reported"
    conf_w = 1.25 if conf == "official" else (0.7 if conf == "rumor_or_commentary" else 1.0)
    scope_w = 1.40 if eff_scope == "macro" else (1.25 if eff_scope == "industry" else 0.25)
    unexp_w = 1.25 if (fact and fact.is_unexpected) else 1.0
    ops_bonus = 1.0 + 0.12 * min(4, len(tags))
    importance = round(10.0 * conf_w * scope_w * unexp_w * ops_bonus, 1)

    return {
        "signal_tags": tags,
        "metrics": metrics[:3],
        "importance": importance,
        "impact_scope": eff_scope,
        "is_company_routine": is_company_routine,
    }


def _session_bucket_for_dt(dt_utc8: datetime) -> tuple[str, str, str, str]:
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
            matched["is_company_routine"] = matched["is_company_routine"] and item["is_company_routine"]
            for tag in item["signal_tags"]:
                if tag not in matched["signal_tags"]:
                    matched["signal_tags"].append(tag)
            for met in item["metrics"]:
                if met.lower() not in matched["_num_set"] and len(matched["metrics"]) < 3:
                    matched["metrics"].append(met)
                    matched["_num_set"].add(met.lower())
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
    company_noise_pats = _compile_company_noise(tracker_cfg)

    base_schema = {
        "id": str(tracker_cfg.get("id", "crude_oil_plastics")),
        "version": str(tracker_cfg.get("version", "tracker-v2")),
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
                "sw_sector": str(n.get("sw_sector", "")),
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
                "macro_industry_count": 0,
                "company_routine_count": 0,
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
            company_noise_patterns=company_noise_pats,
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
                "impact_scope": sig_info["impact_scope"],
                "is_company_routine": sig_info["is_company_routine"],
                "matched_nodes": sorted(matched_nodes, key=lambda nid: node_order_idx.get(nid, 999)),
                "signal_tags": sig_info["signal_tags"],
                "metrics": sig_info["metrics"],
                "importance": sig_info["importance"],
                "l2": l2_by_id.get(ev.event_id, []),
            }
        )

    deduped, dedup_merged = _dedup_matched_events(candidates)
    for item in deduped:
        item["matched_nodes"] = sorted(
            item["matched_nodes"], key=lambda nid: node_order_idx.get(nid, 999)
        )

    daily_frames: list[dict[str, Any]] = []
    events_by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in deduped:
        events_by_day[item["date"]].append(item)

    for d_str in sorted(daily_meta_dates):
        day_evs = events_by_day.get(d_str, [])
        macro_evs = [e for e in day_evs if not e["is_company_routine"]]
        daily_frames.append(
            {
                "id": d_str,
                "label": f"{d_str}（全天 UTC+8）",
                "short_label": d_str[5:],
                "date": d_str,
                "end_at": f"{d_str}T23:59:59+08:00",
                "count": len(day_evs),
                "core_count": len(macro_evs),
            }
        )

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
                "core_count": 0,
            }
        buckets_map[bid]["count"] += 1
        if not item["is_company_routine"]:
            buckets_map[bid]["core_count"] += 1

    session_frames = [buckets_map[k] for k in sorted(buckets_map.keys())][-48:]

    for item in deduped:
        item.pop("bucket_label", None)
        item.pop("bucket_short", None)
        item.pop("bucket_end", None)

    macro_cnt = sum(1 for e in deduped if not e["is_company_routine"])
    routine_cnt = len(deduped) - macro_cnt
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
            "macro_industry_count": macro_cnt,
            "company_routine_count": routine_cnt,
            "l2_records": l2_attached,
        },
        "daily_frames": daily_frames,
        "session_frames": session_frames,
        "events": deduped,
    }


_TRACKER_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>Event Radar · 生产路径节点地图与时间线大表</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><text y='24' font-size='24'>🧭</text></svg>" />
  <style>
    :root {
      --bg: #faf8f3;
      --paper: #f3efe6;
      --card: #ffffff;
      --card-glass: rgba(255, 255, 255, 0.94);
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
      --orb-quiet: #b5afa4;
      --orb-ring: #ffffff;
      --dot-color: rgba(168, 154, 134, 0.34);
      --island-stroke: rgba(168, 154, 134, 0.28);
      --edge-idle: rgba(140, 131, 118, 0.17);
      --edge-active: rgba(42, 157, 86, 0.52);
      --edge-up: #d97706;
      --edge-down: #2a9d56;
      --pill-bg: #ffffff;
      --pill-border: rgba(26, 29, 33, 0.08);
      --shadow-sm: 0 2px 8px rgba(32, 26, 18, 0.05);
      --shadow-md: 0 10px 30px rgba(32, 26, 18, 0.09);
      --serif: "Songti SC", "Noto Serif SC", Georgia, "Times New Roman", serif;
      --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }
    :root[data-theme="dark"] {
      --bg: #0e1218;
      --paper: #141a23;
      --card: #18202c;
      --card-glass: rgba(24, 32, 44, 0.94);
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
      --dot-color: rgba(148, 163, 184, 0.17);
      --island-stroke: rgba(148, 163, 184, 0.18);
      --edge-idle: rgba(148, 163, 184, 0.16);
      --edge-active: rgba(74, 222, 128, 0.48);
      --edge-up: #fbbf24;
      --edge-down: #4ade80;
      --pill-bg: #1c2533;
      --pill-border: rgba(148, 163, 184, 0.18);
      --shadow-sm: 0 2px 10px rgba(0, 0, 0, 0.28);
      --shadow-md: 0 14px 36px rgba(0, 0, 0, 0.45);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: var(--sans);
      font-size: 14px;
      line-height: 1.55;
      -webkit-font-smoothing: antialiased;
    }
    .page { max-width: 1400px; margin: 0 auto; padding: 14px 18px 64px; display: flex; flex-direction: column; gap: 18px; }
    .row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .grp { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    .mono { font-family: var(--mono); font-variant-numeric: tabular-nums; }
    .muted { color: var(--muted); }

    /* Minimal Editorial Top Nav */
    .topbar {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
      padding: 4px 2px;
    }
    .brand { display: flex; align-items: center; gap: 9px; font-weight: 800; font-size: 16px; letter-spacing: -0.01em; }
    .brand-mark {
      width: 28px; height: 28px; border-radius: 9px; display: inline-flex; align-items: center; justify-content: center;
      background: var(--text); color: var(--bg); font-size: 14px;
    }
    .nav-btn, a.nav-btn, select.sel {
      display: inline-flex; align-items: center; gap: 5px;
      padding: 6px 13px; border-radius: 999px; font-size: 12.5px; font-weight: 600;
      border: 1px solid var(--border); background: var(--card); color: var(--text-2);
      text-decoration: none; cursor: pointer; transition: all 0.14s ease; box-shadow: var(--shadow-sm);
    }
    .nav-btn:hover, a.nav-btn:hover { border-color: var(--accent); color: var(--text); }
    .nav-btn.primary, span.nav-btn.primary { background: var(--text); color: var(--bg); border-color: var(--text); }
    .nav-btn.on { background: var(--accent-soft); color: var(--accent); border-color: var(--accent); }

    /* Editorial Hero Title */
    .hero-head {
      text-align: center; padding: 2px 10px 0; display: flex; flex-direction: column; align-items: center; gap: 6px;
    }
    .hero-title {
      margin: 0; font-family: var(--serif); font-size: clamp(22px, 3vw, 34px); font-weight: 800;
      letter-spacing: -0.02em; line-height: 1.22;
    }
    .hero-title .accent { color: var(--accent); }
    .hero-sub {
      font-size: 13px; color: var(--muted); display: flex; flex-wrap: wrap; align-items: center;
      justify-content: center; gap: 8px; max-width: 960px;
    }
    .hero-chip {
      display: inline-flex; align-items: center; gap: 5px;
      padding: 3px 11px; border-radius: 999px; font-size: 12px; font-weight: 600;
      background: var(--accent-2); color: #fff;
    }

    /* Compact Timeline Bar */
    .tl-bar {
      background: var(--card); border: 1px solid var(--border); border-radius: 16px;
      padding: 11px 16px; box-shadow: var(--shadow-sm);
      display: flex; flex-direction: column; gap: 9px;
    }
    .seg {
      display: inline-flex; padding: 3px; border-radius: 999px;
      background: var(--paper); border: 1px solid var(--border); gap: 2px;
    }
    .seg button {
      border: 0; background: transparent; color: var(--muted);
      padding: 4px 11px; border-radius: 999px; font-size: 12px; font-weight: 600; cursor: pointer;
    }
    .seg button.active { background: var(--card); color: var(--text); box-shadow: 0 1px 3px rgba(0,0,0,0.08); }
    .tl-dots { display: flex; align-items: center; gap: 6px; overflow-x: auto; flex: 1 1 320px; }
    .tl-pill {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 5px 11px; border-radius: 999px; border: 1px solid var(--border);
      background: var(--paper); color: var(--text-2); font-size: 12px; font-weight: 600;
      cursor: pointer; white-space: nowrap; transition: all 0.14s;
    }
    .tl-pill:hover { border-color: var(--accent); }
    .tl-pill.in-win { background: var(--accent-soft); border-color: transparent; color: var(--accent); }
    .tl-pill.active { background: var(--text); color: var(--bg); border-color: var(--text); }
    .tl-pill .cnt { font-family: var(--mono); font-weight: 800; opacity: 0.9; }
    .tl-slider-wrap { display: flex; align-items: center; gap: 10px; }
    .tl-slider-wrap input[type="range"] { flex: 1; accent-color: var(--accent); cursor: pointer; height: 4px; }

    /* Centerpiece Interactive Node Map (OpenTheRank x Obsidian Graph++) */
    .map-shell {
      position: relative;
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 22px;
      box-shadow: var(--shadow-md);
      overflow: hidden;
      height: clamp(500px, 68vh, 670px);
      user-select: none;
      touch-action: none;
    }
    #node-map { width: 100%; height: 100%; display: block; cursor: grab; }
    #node-map.panning { cursor: grabbing; }

    /* Floating Map HUD */
    .hud-tl {
      position: absolute; top: 14px; left: 16px; z-index: 5;
      display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
      pointer-events: none;
    }
    .hud-pill {
      pointer-events: auto;
      display: inline-flex; align-items: center; gap: 8px;
      padding: 6px 12px; border-radius: 999px;
      background: var(--card-glass); border: 1px solid var(--border);
      backdrop-filter: blur(8px); box-shadow: var(--shadow-sm);
      font-size: 12px; color: var(--text-2);
    }
    .legend-dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
    .hud-tr {
      position: absolute; top: 14px; right: 16px; z-index: 6;
      display: flex; align-items: center; gap: 7px;
    }
    .map-search {
      width: 210px; padding: 7px 13px; border-radius: 999px;
      border: 1px solid var(--border); background: var(--card-glass);
      backdrop-filter: blur(8px); color: var(--text); font-size: 12.5px;
      outline: none; box-shadow: var(--shadow-sm); transition: width 0.18s, border-color 0.15s;
    }
    .map-search:focus { width: 255px; border-color: var(--accent); }
    .zoom-grp {
      display: inline-flex; align-items: center; padding: 3px; border-radius: 999px;
      background: var(--card-glass); border: 1px solid var(--border);
      backdrop-filter: blur(8px); box-shadow: var(--shadow-sm); gap: 2px;
    }
    .zoom-btn {
      width: 28px; height: 28px; border-radius: 50%; border: 0; background: transparent;
      color: var(--text-2); font-size: 14px; font-weight: 700; cursor: pointer;
      display: inline-flex; align-items: center; justify-content: center;
    }
    .zoom-btn:hover { background: var(--paper); color: var(--text); }

    /* Signature Floating Bottom Route Dock */
    .route-dock-wrap {
      position: absolute; bottom: 16px; left: 16px; right: 16px; z-index: 5;
      display: flex; justify-content: center; pointer-events: none;
    }
    .route-dock {
      pointer-events: auto;
      display: flex; align-items: center; gap: 6px;
      padding: 6px 8px; border-radius: 999px;
      background: var(--card-glass); border: 1px solid var(--border);
      backdrop-filter: blur(10px); box-shadow: var(--shadow-md);
      overflow-x: auto; max-width: 100%;
    }
    .dock-item {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 6px 13px; border-radius: 999px; border: 1px solid transparent;
      background: transparent; color: var(--text-2); font-size: 12.5px; font-weight: 600;
      cursor: pointer; white-space: nowrap; transition: all 0.15s ease;
    }
    .dock-item:hover { background: var(--paper); color: var(--text); }
    .dock-item.active {
      background: var(--card); color: var(--text); border-color: var(--border-strong);
      box-shadow: 0 2px 8px rgba(0, 0, 0, 0.08);
    }
    .dock-delta {
      font-family: var(--mono); font-size: 11px; font-weight: 700; color: var(--accent);
      padding-left: 5px; border-left: 1px solid var(--border);
    }

    /* SVG Graph Animations & States */
    @keyframes dashflow { to { stroke-dashoffset: -28; } }
    @keyframes orbPulse {
      0%, 100% { transform: scale(1); opacity: 0.28; }
      50% { transform: scale(1.42); opacity: 0.07; }
    }
    .edge-path {
      fill: none; stroke-linecap: round;
      transition: opacity 0.2s ease, stroke-width 0.2s ease, stroke 0.2s ease;
    }
    .edge-path.animated { animation: dashflow 1.8s linear infinite; }
    .edge-path.dimmed { opacity: 0.05 !important; }
    .edge-lag-g { pointer-events: none; transition: opacity 0.18s ease; }
    .node-g { cursor: pointer; transition: opacity 0.2s ease; }
    .node-g.dragging { cursor: grabbing; }
    .node-g.dimmed { opacity: 0.18; }
    .node-g.ghost { opacity: 0.16; }
    .node-g.search-hit .pill-rect { stroke: var(--accent); stroke-width: 2; }
    .node-g .pulse-ring { transform-box: fill-box; transform-origin: center; animation: orbPulse 2.8s ease-in-out infinite; }
    .node-g:hover .orb-rim { stroke: var(--accent); stroke-width: 2; }
    .node-g.selected .orb-rim { stroke: var(--text); stroke-width: 2.2; }
    .stage-caption {
      font-size: 11.5px; font-weight: 700; letter-spacing: 0.08em;
      fill: var(--muted); opacity: 0.82; pointer-events: none;
    }

    /* Floating Editorial Inspector Overlay */
    .inspector {
      position: absolute; top: 58px; right: 16px; bottom: 72px; width: 390px; max-width: calc(100% - 32px);
      z-index: 12;
      background: var(--card-glass); border: 1px solid var(--border-strong);
      border-radius: 18px; backdrop-filter: blur(12px); box-shadow: var(--shadow-md);
      display: flex; flex-direction: column; overflow: hidden;
      transform: translateX(430px); opacity: 0; pointer-events: none;
      transition: transform 0.22s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.18s ease;
    }
    .inspector.open { transform: translateX(0); opacity: 1; pointer-events: auto; }
    .insp-head {
      padding: 14px 16px 12px; border-bottom: 1px solid var(--border);
      display: flex; align-items: flex-start; justify-content: space-between; gap: 10px;
    }
    .insp-body {
      flex: 1; overflow-y: auto; padding: 14px 16px 18px;
      display: flex; flex-direction: column; gap: 14px;
    }
    .insp-close {
      width: 28px; height: 28px; border-radius: 50%; border: 1px solid var(--border);
      background: var(--paper); color: var(--text-2); cursor: pointer; flex-shrink: 0;
      display: inline-flex; align-items: center; justify-content: center; font-size: 13px;
    }
    .insp-close:hover { border-color: var(--accent); color: var(--text); }
    .insp-sec-title {
      font-size: 11.5px; font-weight: 700; color: var(--muted);
      letter-spacing: 0.04em; margin-bottom: 6px;
    }
    .jump-chips { display: flex; flex-wrap: wrap; gap: 6px; }
    .jump-chip {
      display: inline-flex; align-items: center; gap: 5px;
      padding: 5px 10px; border-radius: 999px; border: 1px solid var(--border);
      background: var(--paper); color: var(--text); font-size: 12px; font-weight: 600;
      cursor: pointer; transition: all 0.14s;
    }
    .jump-chip:hover { border-color: var(--accent); background: var(--accent-soft); }
    .ev-timeline { display: flex; flex-direction: column; gap: 9px; }
    .ev-card {
      padding: 10px 12px; border-radius: 12px; background: var(--paper);
      border: 1px solid var(--border); display: flex; flex-direction: column; gap: 5px;
    }
    .ev-card a { color: var(--text); text-decoration: none; font-weight: 600; font-size: 13px; line-height: 1.45; }
    .ev-card a:hover { color: var(--accent); text-decoration: underline; }
    .ev-meta { font-size: 11.5px; color: var(--muted); display: flex; flex-wrap: wrap; align-items: center; gap: 7px; }

    /* Badges */
    .badge {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 3px 9px; border-radius: 999px; font-size: 12px; font-weight: 600;
      background: var(--paper); color: var(--text-2); white-space: nowrap;
    }
    .badge.bull { background: var(--bull-soft); color: var(--bull); }
    .badge.bear { background: var(--bear-soft); color: var(--bear); }
    .badge.warn { background: var(--warn-soft); color: var(--warn); }
    .badge.info { background: var(--blue-soft); color: var(--accent-2); }
    .badge.warm { background: var(--accent-soft); color: var(--accent); }

    /* Calm Editorial Cards Below Map */
    .section-card {
      background: var(--card); border: 1px solid var(--border); border-radius: 18px;
      padding: 18px 20px; box-shadow: var(--shadow-sm);
    }
    h2 { margin: 0; font-size: 16px; font-weight: 700; }
    .sub { font-size: 12.5px; color: var(--muted); margin-top: 2px; }
    .tbl-wrap { margin-top: 12px; overflow-x: auto; border: 1px solid var(--border); border-radius: 13px; }
    table.tbl { width: 100%; border-collapse: collapse; min-width: 780px; }
    table.tbl th {
      background: var(--paper); color: var(--muted); font-size: 12px; font-weight: 700;
      text-align: left; padding: 11px 14px; border-bottom: 1px solid var(--border); white-space: nowrap;
    }
    table.tbl tr.n-row { cursor: pointer; transition: background 0.1s; }
    table.tbl tr.n-row td { padding: 12px 14px; border-bottom: 1px solid var(--border); vertical-align: middle; }
    table.tbl tr.n-row:hover td { background: var(--paper); }
    table.tbl tr.n-row.open td { background: var(--accent-soft); }
    table.tbl tr.n-row.quiet td { opacity: 0.65; }
    table.tbl tr.n-row.quiet:hover td { opacity: 1; }
    .n-title { font-weight: 700; font-size: 13.5px; }
    .n-meta { font-size: 12px; color: var(--muted); margin-top: 2px; }
    .big-num { font-family: var(--mono); font-weight: 800; font-size: 13.5px; color: var(--accent); }
    .fact-line {
      font-size: 13px; color: var(--text-2);
      display: -webkit-box; -webkit-line-clamp: 1; -webkit-box-orient: vertical; overflow: hidden;
    }
    table.tbl tr.exp-row td { padding: 12px 14px 16px; background: var(--paper); border-bottom: 1.5px solid var(--accent); }
    .exp-grid { display: grid; grid-template-columns: 320px 1fr; gap: 14px; }
    @media (max-width: 900px) { .exp-grid { grid-template-columns: 1fr; } }
    .exp-box { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 12px 14px; display: flex; flex-direction: column; gap: 9px; }

    /* Bottom Stream & Route Compare */
    .stream-item {
      padding: 12px 14px; border-radius: 12px; background: var(--paper); border: 1px solid var(--border);
      display: flex; flex-direction: column; gap: 5px;
    }
    .stream-item a { color: var(--text); text-decoration: none; font-weight: 600; font-size: 13.5px; }
    .stream-item a:hover { color: var(--accent); text-decoration: underline; }
    .node-chip {
      border: 0; padding: 3px 9px; border-radius: 999px; font-size: 12px; font-weight: 600;
      background: var(--accent-soft); color: var(--accent); cursor: pointer;
    }
    .rc-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
    @media (max-width: 1024px) { .rc-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    @media (max-width: 600px) { .rc-grid { grid-template-columns: 1fr; } }
    .rc-card {
      background: var(--paper); border: 1px solid var(--border); border-radius: 13px;
      padding: 14px; display: flex; flex-direction: column; gap: 8px; font-size: 12.5px;
    }
    .empty { padding: 26px 14px; text-align: center; color: var(--muted); font-size: 13px; }
    .footer { text-align: center; font-size: 12px; color: var(--muted); }

    @media (max-width: 760px) {
      .hud-tl { display: none; }
      .map-search { width: 155px; }
      .map-search:focus { width: 185px; }
      .inspector { top: auto; left: 10px; right: 10px; bottom: 68px; width: auto; max-width: none; height: 55%; transform: translateY(110%); }
      .inspector.open { transform: translateY(0); }
    }
  </style>
</head>
<body>
  <div class="page">
    <!-- Minimal Editorial Top Bar -->
    <header class="topbar">
      <div class="brand">
        <span class="brand-mark">🧭</span>
        <span>Event Radar</span>
        <span id="sync-badge" class="badge warn" style="display:none;cursor:pointer;"></span>
      </div>
      <div class="grp">
        <select id="chain-select" class="sel" style="display:none;" onchange="onChainChange()"></select>
        <a class="nav-btn" href="./index.html">📊 情绪看板</a>
        <span class="nav-btn primary">🧭 生产路径节点图</span>
        <button class="nav-btn" type="button" onclick="toggleTheme()" title="切换浅色纸面 / 深色星图">🌓</button>
      </div>
    </header>

    <!-- Editorial Hero Headline -->
    <section class="hero-head">
      <h1 class="hero-title">同一源头，不同工艺。<span class="accent">价格与冲击从未同步。</span></h1>
      <div class="hero-sub">
        <span id="header-sub"></span>
        <span class="hero-chip">🧭 申万2021一级行业 · 严格 PIT</span>
      </div>
    </section>

    <!-- Compact Integrated Timeline Scrubber -->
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
          <button id="company-btn" class="nav-btn" type="button" onclick="toggleCompanyNoise()">含个股公告</button>
        </div>
      </div>
      <div class="tl-slider-wrap">
        <span id="tl-start" class="mono muted" style="font-size:11.5px;"></span>
        <input id="tl-slider" type="range" min="0" max="0" value="0" oninput="onSlider()" />
        <span id="tl-end" class="mono muted" style="font-size:11.5px;"></span>
      </div>
    </section>

    <!-- Centerpiece Interactive Node Map -->
    <section class="map-shell" id="map-shell">
      <div class="hud-tl">
        <div class="hud-pill">
          <span><span class="legend-dot" style="background:var(--bear);"></span> 供给冲击/风险</span>
          <span><span class="legend-dot" style="background:var(--bull);"></span> 走强/政策利好</span>
          <span><span class="legend-dot" style="background:var(--warn);"></span> 累库/分歧</span>
          <span><span class="legend-dot" style="background:var(--orb-anchor);"></span> 宏观锚</span>
        </div>
        <div class="hud-pill muted">可拖拽任意节点 · 滚轮缩放 · 点击节点看明细</div>
      </div>

      <div class="hud-tr">
        <input id="search-box" class="map-search" type="search" placeholder="🔍 搜索节点、树脂或新闻..." oninput="onSearch()" />
        <div class="zoom-grp">
          <button class="zoom-btn" type="button" onclick="zoomBy(1.18)" title="放大">+</button>
          <button class="zoom-btn" type="button" onclick="zoomBy(0.85)" title="缩小">−</button>
          <button class="zoom-btn" type="button" onclick="resetView()" title="视野复位">⌖</button>
          <button class="zoom-btn" type="button" onclick="resetPositions()" title="重置拖拽排版">↺</button>
        </div>
      </div>

      <svg id="node-map" viewBox="0 -48 1360 778" preserveAspectRatio="xMidYMid meet">
        <defs>
          <pattern id="topo-dots" width="8" height="8" patternUnits="userSpaceOnUse">
            <circle cx="3" cy="3" r="1.2" fill="var(--dot-color)" />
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
        <g id="viewport">
          <g id="islands-layer"></g>
          <g id="edges-layer"></g>
          <g id="lags-layer"></g>
          <g id="nodes-layer"></g>
        </g>
      </svg>

      <!-- Floating Editorial Inspector Panel -->
      <aside id="inspector-panel" class="inspector" aria-label="节点细则">
        <div class="insp-head">
          <div>
            <div class="grp" style="gap:6px;">
              <h2 id="insp-title" style="font-size:16px;"></h2>
              <span id="insp-status" class="badge"></span>
            </div>
            <div id="insp-sub" class="sub"></div>
          </div>
          <button class="insp-close" type="button" onclick="selectNode(null)" title="关闭 (Esc)">✕</button>
        </div>
        <div id="insp-body" class="insp-body"></div>
      </aside>

      <!-- Floating Bottom Route Switcher Dock -->
      <div class="route-dock-wrap">
        <div id="route-dock" class="route-dock"></div>
      </div>
    </section>

    <!-- Synchronized Editorial Master Table -->
    <section class="section-card" id="master-card">
      <div class="row">
        <div>
          <h2>📊 生产路径统计总表</h2>
          <div id="route-desc" class="sub"></div>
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
              <th style="width:205px;">生产环节 / 申万行业</th>
              <th style="width:138px;">当前信号</th>
              <th style="width:135px;">关键数字</th>
              <th style="width:155px;">行业动态 / 上游传导</th>
              <th>最新宏观与行业一句话（点击行联动节点图）</th>
            </tr>
          </thead>
          <tbody id="master-tbody"></tbody>
        </table>
      </div>
    </section>

    <!-- Bottom Stream & 4-Route Comparison -->
    <section class="section-card">
      <div class="row" style="margin-bottom:12px;">
        <div class="seg">
          <button id="tab-stream" type="button" onclick="setTab('stream')">🌊 宏观与行业时间流水</button>
          <button id="tab-routes" type="button" onclick="setTab('routes')">⚔️ 四大工艺路线对比（油头/煤头/乙烷/PDH）</button>
        </div>
        <div id="bottom-meta" class="muted" style="font-size:12.5px;"></div>
      </div>
      <div id="bottom-body"></div>
    </section>

    <div class="footer">Event Radar · 零外部 CDN · 严格 PIT 不可变 JSONL 派生 · 重宏观与申万一级行业</div>
  </div>

  <script>
    const BUNDLE = __TRACKER_BUNDLE_DATA__;
    const SCOPE_ZH = { macro: "宏观", industry: "行业", company: "个股" };
    const CONF_ZH = { official: "官宣", media_reported: "媒体", rumor_or_commentary: "传闻" };
    const ROUTE_ICONS = { all: "🌐", pp: "🧪", pe: "🛍️", abs_pc: "🧊", pvc: "🏗️", eva_pta: "☀️", routes_compare: "⚔️" };

    const PRESET_POS = {
      brent_crude: [145, 162], vlcc_shipping: [210, 295], us_ngl_ethane: [140, 428], thermal_coal: [200, 550],
      cnooc: [392, 108], oil_refining: [452, 210], pdh_propane: [368, 308], ethane_cracker: [456, 405], cto_coal_chem: [374, 502], shenhua: [446, 588],
      spot_pta: [678, 112], spot_abs: [766, 188], spot_pp: [646, 276], spot_pe: [762, 362], spot_eva: [648, 452], spot_pc_mdi: [768, 530], spot_pvc: [656, 596],
      tongkun: [974, 148], kingfa: [946, 286], dongguan_molding: [1018, 414], first_eva: [956, 548],
      packaging_textile: [1208, 155], appliances: [1242, 294], auto_ev: [1192, 428], solar_install: [1234, 556]
    };

    const STAGE_ISLANDS = [
      { stage: 0, x: 165, y: 66, d: "M 55 112 C 62 72, 175 68, 244 102 C 282 128, 284 265, 272 385 C 266 495, 270 595, 198 614 C 115 628, 52 575, 48 475 C 44 360, 46 215, 55 112 Z" },
      { stage: 1, x: 410, y: 54, d: "M 308 88 C 335 52, 475 55, 514 96 C 538 145, 532 295, 524 445 C 520 555, 502 628, 412 630 C 330 632, 298 565, 298 460 C 296 320, 290 150, 308 88 Z" },
      { stage: 2, x: 705, y: 48, d: "M 575 74 C 618 46, 792 48, 836 92 C 862 155, 858 310, 846 472 C 838 585, 804 642, 696 644 C 602 646, 566 588, 566 476 C 566 320, 554 132, 575 74 Z" },
      { stage: 3, x: 978, y: 74, d: "M 885 118 C 912 76, 1044 78, 1078 122 C 1102 182, 1098 335, 1084 475 C 1076 565, 1046 616, 972 614 C 902 612, 872 548, 874 442 C 876 312, 868 176, 885 118 Z" },
      { stage: 4, x: 1218, y: 80, d: "M 1130 122 C 1162 82, 1286 86, 1316 135 C 1336 205, 1330 365, 1318 492 C 1310 578, 1278 622, 1208 618 C 1142 614, 1114 552, 1118 446 C 1122 315, 1112 185, 1130 122 Z" }
    ];

    const state = {
      chainIdx: 0,
      gran: "session",
      win: "all",
      frameIdx: 0,
      routeId: "all",
      search: "",
      onlyActive: false,
      includeCompany: false,
      selectedId: null,
      hoverId: null,
      tab: "stream",
      playing: false,
      timer: null,
      comp: null,
      pos: {},
      view: { x: 0, y: 0, k: 1 },
      drag: null,
    };

    const esc = s => String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;");
    const safeUrl = u => { const s = String(u || "").trim(); return (s.startsWith("http://") || s.startsWith("https://")) ? s : "#"; };
    const curChain = () => BUNDLE.chains[state.chainIdx] || BUNDLE.chains[0];
    const curFrames = () => {
      const c = curChain();
      return (state.gran === "session" && c.session_frames && c.session_frames.length) ? c.session_frames : (c.daily_frames || []);
    };

    function visualWidth(str) {
      let w = 0;
      for (const ch of String(str || "")) w += /[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]/.test(ch) ? 12.2 : 7.0;
      return w;
    }

    function pickCleanPillMetric(metrics) {
      for (const raw of (metrics || [])) {
        const m = String(raw || "").trim();
        if (!m || m.length > 9) continue;
        if (/(死亡|受伤|袭击|类|日|艘|条|省|处)/.test(m)) continue;
        if (/[%桶吨亿万元套\d\.]/.test(m)) return m;
      }
      return "";
    }

    function computeDefaultPositions(chain) {
      const pos = {};
      const byStage = {};
      for (const n of chain.nodes) {
        if (PRESET_POS[n.id]) {
          pos[n.id] = { x: PRESET_POS[n.id][0], y: PRESET_POS[n.id][1] };
        } else {
          (byStage[n.stage] = byStage[n.stage] || []).push(n);
        }
      }
      const stageXs = [165, 412, 706, 976, 1218];
      for (const [sIdx, list] of Object.entries(byStage)) {
        const bx = stageXs[Number(sIdx)] || (160 + Number(sIdx) * 260);
        const step = Math.max(82, Math.min(130, 500 / Math.max(1, list.length)));
        const startY = 340 - ((list.length - 1) * step) / 2;
        list.forEach((n, i) => {
          pos[n.id] = { x: bx + (i % 2 === 0 ? -36 : 36), y: startY + i * step };
        });
      }
      return pos;
    }

    function initChain() {
      const c = curChain();
      const sel = document.getElementById("chain-select");
      if (BUNDLE.chains.length > 1) {
        sel.style.display = "inline-flex";
        sel.innerHTML = BUNDLE.chains.map((x, i) => `<option value="${i}">${esc(x.name)}</option>`).join("");
        sel.value = String(state.chainIdx);
      } else {
        sel.style.display = "none";
      }
      const dLen = (c.daily_frames || []).length;
      const sLen = (c.session_frames || []).length;
      state.gran = (dLen <= 3 && sLen >= 2) ? "session" : "daily";
      state.frameIdx = Math.max(0, curFrames().length - 1);
      state.routeId = "all";
      state.selectedId = null;
      state.hoverId = null;
      state.pos = computeDefaultPositions(c);
      state.view = { x: 0, y: 0, k: 1 };
    }

    function pickStatus(evs, upFlows) {
      if (!evs.length) {
        if (upFlows.length) {
          return { label: `待传导 · ${upFlows[0].edge.lag_days || "滞后"}`, shortTag: `待传导 ${upFlows[0].edge.lag_days || ""}`, cls: "info", orb: "var(--orb-quiet)", ring: "wait" };
        }
        return { label: "平稳无异动", shortTag: "", cls: "", orb: "var(--orb-quiet)", ring: "none" };
      }
      const c = {};
      for (const e of evs) for (const t of e.signal_tags) c[t] = (c[t] || 0) + 1;
      if (c.risk) return { label: "风险 / 中断", shortTag: "风险冲击", cls: "bear", orb: "var(--bear)", ring: "pulse" };
      if (c.price_up && c.price_down) return { label: "现货博弈波动", shortTag: "现货波动", cls: "warn", orb: "var(--warn)", ring: "pulse" };
      if ((c.price_up || 0) > (c.price_down || 0)) return { label: "价格走强", shortTag: "走强", cls: "bull", orb: "var(--bull)", ring: "pulse" };
      if ((c.price_down || 0) > (c.price_up || 0)) return { label: "价格承压", shortTag: "承压", cls: "bear", orb: "var(--bear)", ring: "pulse" };
      if (c.supply_tight) return { label: "供给冲击", shortTag: "供给收紧", cls: "bear", orb: "var(--bear)", ring: "pulse" };
      if (c.supply_loose) return { label: "供给宽松", shortTag: "宽松", cls: "bull", orb: "var(--bull)", ring: "soft" };
      if (c.inventory_draw) return { label: "持续去库", shortTag: "去库", cls: "bull", orb: "var(--bull)", ring: "soft" };
      if (c.inventory_build) return { label: "库存累积", shortTag: "累库", cls: "warn", orb: "var(--warn)", ring: "soft" };
      if (c.policy_geo) return { label: "政策 / 地缘", shortTag: "政策催化", cls: "bull", orb: "var(--bull)", ring: "soft" };
      return { label: `行业动态 (${evs.length})`, shortTag: "行业动态", cls: "info", orb: "var(--orb-anchor)", ring: "soft" };
    }

    function computeState() {
      const chain = curChain();
      const frames = curFrames();
      const idx = Math.max(0, Math.min(state.frameIdx, frames.length - 1));
      const frame = frames[idx] || null;
      const inRange = chain.events.filter(ev => {
        if (!frame) return true;
        if (state.win === "frame") return state.gran === "session" ? ev.bucket_id === frame.id : ev.date === frame.date;
        return ev.captured_at <= frame.end_at;
      });
      const routineHidden = inRange.filter(ev => ev.is_company_routine && !state.includeCompany).length;
      const events = inRange.filter(ev => state.includeCompany || !ev.is_company_routine).sort((a, b) => b.captured_at.localeCompare(a.captured_at));

      const stageMap = Object.fromEntries(chain.stages.map(s => [s.index, s]));
      const nodeMap = Object.fromEntries(chain.nodes.map(n => [n.id, n]));
      const byNode = {};
      for (const n of chain.nodes) byNode[n.id] = { node: n, stage: stageMap[n.stage], events: [], metrics: [], heat: 0, upFlows: [] };

      for (const ev of events) {
        const w = ev.impact_scope === "macro" ? 1.4 : (ev.impact_scope === "industry" ? 1.25 : 0.25);
        for (const nid of ev.matched_nodes) {
          if (!byNode[nid]) continue;
          byNode[nid].events.push(ev);
          byNode[nid].heat += w;
          for (const m of ev.metrics) {
            if (!byNode[nid].metrics.includes(m) && byNode[nid].metrics.length < 2) byNode[nid].metrics.push(m);
          }
        }
      }
      for (const edge of chain.edges) {
        const src = byNode[edge.source], dst = byNode[edge.target];
        if (src && dst && src.events.length > 0) dst.upFlows.push({ edge, src });
      }
      const sortedHeat = Object.values(byNode).filter(x => x.events.length > 0).sort((a, b) => b.heat - a.heat);
      const topHeatIds = new Set(sortedHeat.slice(0, 3).map(x => x.node.id));
      for (const st of Object.values(byNode)) {
        st.upFlows.sort((a, b) => b.src.heat - a.src.heat);
        st.status = pickStatus(st.events, st.upFlows);
        st.isHot = topHeatIds.has(st.node.id);
      }
      return { chain, frames, idx, frame, events, routineHidden, nodeMap, byNode, topNode: sortedHeat[0] || null };
    }

    function applyViewportTransform() {
      const vp = document.getElementById("viewport");
      vp.setAttribute("transform", `translate(${state.view.x.toFixed(1)}, ${state.view.y.toFixed(1)}) scale(${state.view.k.toFixed(3)})`);
    }

    function edgeCurve(p1, p2) {
      const dx = p2.x - p1.x, dy = p2.y - p1.y;
      const mx = (p1.x + p2.x) / 2, my = (p1.y + p2.y) / 2;
      const dist = Math.hypot(dx, dy) || 1;
      const arch = Math.min(54, dist * 0.14) * (dy >= 0 ? -1 : 1);
      const cx = mx - (dy / dist) * arch * 0.32;
      const cy = my + (dx / dist) * arch * 0.45 - Math.min(26, dist * 0.06);
      const lx = 0.25 * p1.x + 0.5 * cx + 0.25 * p2.x;
      const ly = 0.25 * p1.y + 0.5 * cy + 0.25 * p2.y;
      return { d: `M ${p1.x.toFixed(1)} ${p1.y.toFixed(1)} Q ${cx.toFixed(1)} ${cy.toFixed(1)} ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`, lx, ly };
    }

    function updateEdgeGeometry() {
      const { chain } = state.comp;
      for (let i = 0; i < chain.edges.length; i++) {
        const e = chain.edges[i];
        const p1 = state.pos[e.source], p2 = state.pos[e.target];
        if (!p1 || !p2) continue;
        const c = edgeCurve(p1, p2);
        const pel = document.getElementById("edge-" + i);
        if (pel) pel.setAttribute("d", c.d);
        const lel = document.getElementById("lag-" + i);
        if (lel) lel.setAttribute("transform", `translate(${c.lx.toFixed(1)}, ${c.ly.toFixed(1)})`);
      }
    }

    function applyGraphHighlight() {
      const { chain, byNode } = state.comp;
      const focusId = state.hoverId || state.selectedId;
      const q = state.search.trim().toLowerCase();
      const inRoute = new Set(chain.nodes.filter(n => state.routeId === "all" || n.routes.includes(state.routeId)).map(n => n.id));
      const upSet = new Set(), downSet = new Set();
      if (focusId) {
        for (const e of chain.edges) {
          if (e.target === focusId) upSet.add(e.source);
          if (e.source === focusId) downSet.add(e.target);
        }
      }
      const searchHits = new Set();
      if (q) {
        for (const n of chain.nodes) {
          const st = byNode[n.id];
          const hay = `${n.name} ${n.short_name} ${n.sw_sector} ${n.symbol} ${st.events.slice(0,5).map(e=>e.summary+" "+e.metrics.join(" ")).join(" ")}`.toLowerCase();
          if (hay.includes(q)) searchHits.add(n.id);
        }
      }

      for (const el of document.querySelectorAll("#nodes-layer .node-g")) {
        const id = el.getAttribute("data-nid");
        const onRoute = inRoute.has(id);
        const isSel = state.selectedId === id;
        const isFocus = focusId === id;
        const isRel = upSet.has(id) || downSet.has(id);
        const isSearchHit = searchHits.has(id);
        const isGhost = !onRoute && !isFocus && !isRel;
        let isDim = false;
        if (focusId) isDim = !isFocus && !isRel;
        else if (q) isDim = !isSearchHit;
        el.classList.toggle("selected", isSel);
        el.classList.toggle("ghost", isGhost);
        el.classList.toggle("dimmed", !isGhost && isDim);
        el.classList.toggle("search-hit", isSearchHit);
      }

      for (let i = 0; i < chain.edges.length; i++) {
        const e = chain.edges[i];
        const pel = document.getElementById("edge-" + i);
        const lel = document.getElementById("lag-" + i);
        if (!pel) continue;
        const bothOnRoute = inRoute.has(e.source) && inRoute.has(e.target);
        const srcActive = (byNode[e.source] && byNode[e.source].events.length > 0);
        const isUp = focusId && e.target === focusId;
        const isDown = focusId && e.source === focusId;

        pel.classList.remove("animated", "dimmed");
        if (isUp) {
          pel.setAttribute("stroke", "var(--edge-up)");
          pel.setAttribute("stroke-width", "2.6");
          pel.setAttribute("stroke-dasharray", "6 5");
          pel.setAttribute("opacity", "0.95");
          pel.setAttribute("marker-end", "url(#arr-up)");
          pel.classList.add("animated");
          if (lel) lel.setAttribute("opacity", "1");
        } else if (isDown) {
          pel.setAttribute("stroke", "var(--edge-down)");
          pel.setAttribute("stroke-width", "2.6");
          pel.setAttribute("stroke-dasharray", "6 5");
          pel.setAttribute("opacity", "0.95");
          pel.setAttribute("marker-end", "url(#arr-down)");
          pel.classList.add("animated");
          if (lel) lel.setAttribute("opacity", "1");
        } else if (focusId) {
          pel.setAttribute("stroke", "var(--edge-idle)");
          pel.setAttribute("stroke-width", "1");
          pel.setAttribute("stroke-dasharray", "3 5");
          pel.removeAttribute("marker-end");
          pel.classList.add("dimmed");
          if (lel) lel.setAttribute("opacity", "0");
        } else if (state.routeId !== "all" && bothOnRoute) {
          pel.setAttribute("stroke", srcActive ? "var(--edge-down)" : "var(--edge-active)");
          pel.setAttribute("stroke-width", srcActive ? "2.3" : "1.7");
          pel.setAttribute("stroke-dasharray", "6 5");
          pel.setAttribute("opacity", srcActive ? "0.88" : "0.52");
          pel.setAttribute("marker-end", srcActive ? "url(#arr-down)" : "url(#arr-active)");
          if (srcActive) pel.classList.add("animated");
          if (lel) lel.setAttribute("opacity", srcActive ? "0.92" : "0");
        } else if (state.routeId === "all" && srcActive) {
          pel.setAttribute("stroke", "var(--edge-active)");
          pel.setAttribute("stroke-width", "1.8");
          pel.setAttribute("stroke-dasharray", "5 5");
          pel.setAttribute("opacity", "0.46");
          pel.setAttribute("marker-end", "url(#arr-active)");
          pel.classList.add("animated");
          if (lel) lel.setAttribute("opacity", "0");
        } else {
          pel.setAttribute("stroke", "var(--edge-idle)");
          pel.setAttribute("stroke-width", "1.1");
          pel.setAttribute("stroke-dasharray", "3 5");
          pel.setAttribute("opacity", state.routeId !== "all" ? "0.06" : "0.24");
          pel.removeAttribute("marker-end");
          if (lel) lel.setAttribute("opacity", "0");
        }
      }
    }

    function renderGraph() {
      const { chain, byNode } = state.comp;

      const isl = document.getElementById("islands-layer");
      isl.innerHTML = chain.stages.map((s, idx) => {
        const geo = STAGE_ISLANDS[idx] || STAGE_ISLANDS[STAGE_ISLANDS.length - 1];
        return `<g>
          <path d="${geo.d}" fill="url(#topo-dots)" stroke="var(--island-stroke)" stroke-width="1" />
          <text x="${geo.x}" y="${geo.y}" text-anchor="middle" class="stage-caption">0${idx + 1} · ${esc(s.short_name || s.name)}</text>
        </g>`;
      }).join("");

      const edgesEl = document.getElementById("edges-layer");
      const lagsEl = document.getElementById("lags-layer");
      let eHtml = "", lHtml = "";
      for (let i = 0; i < chain.edges.length; i++) {
        const e = chain.edges[i];
        const p1 = state.pos[e.source], p2 = state.pos[e.target];
        if (!p1 || !p2) continue;
        const c = edgeCurve(p1, p2);
        eHtml += `<path id="edge-${i}" class="edge-path" d="${c.d}" />`;
        const lagText = e.lag_days || "";
        const lw = Math.max(46, visualWidth(lagText) + 14);
        lHtml += `<g id="lag-${i}" class="edge-lag-g" opacity="0" transform="translate(${c.lx.toFixed(1)}, ${c.ly.toFixed(1)})">
          <rect x="${(-lw / 2).toFixed(1)}" y="-10" width="${lw.toFixed(1)}" height="20" rx="10" fill="var(--pill-bg)" stroke="var(--border-strong)" stroke-width="1" />
          <text x="0" y="3.5" text-anchor="middle" font-size="10.5" font-weight="700" fill="var(--text-2)">${esc(lagText)}</text>
        </g>`;
      }
      edgesEl.innerHTML = eHtml;
      lagsEl.innerHTML = lHtml;

      const nodesEl = document.getElementById("nodes-layer");
      nodesEl.innerHTML = chain.nodes.map(n => {
        const p = state.pos[n.id] || { x: 680, y: 340 };
        const st = byNode[n.id];
        const orbR = st.isHot ? 14 : (st.events.length > 0 ? 11.5 : 8.5);
        const metricStr = pickCleanPillMetric(st.metrics) || (st.events.length > 0 ? `${st.events.length}条` : "");
        const nameW = visualWidth(n.short_name);
        const metW = metricStr ? visualWidth(metricStr) + 10 : 0;
        const pillW = Math.max(76, 22 + nameW + metW + 10);
        const pillY = -(orbR + 36);
        const metColor = st.status.cls === "bear" ? "var(--bear)" : (st.status.cls === "bull" ? "var(--bull)" : "var(--accent)");
        const showMicro = st.isHot || st.events.length >= 2 || (st.events.length === 0 && st.upFlows.length > 0 && st.node.stage === 3);
        const microTxt = st.isHot
          ? `${st.status.shortTag || "热点"} · ${st.events.length}条`
          : (st.events.length >= 2 ? `${st.status.shortTag || "动态"} · ${st.events.length}条` : (st.status.shortTag || ""));

        return `<g class="node-g" data-nid="${esc(n.id)}" transform="translate(${p.x.toFixed(1)}, ${p.y.toFixed(1)})"
          onmouseenter="setHover('${esc(n.id)}')" onmouseleave="setHover(null)">
          ${st.status.ring === "pulse" || st.isHot ? `
            <circle class="pulse-ring" cx="0" cy="0" r="${orbR + 10}" fill="${st.status.orb}" />
            <circle cx="0" cy="0" r="${orbR + 6}" fill="${st.status.orb}" opacity="0.16" />
          ` : (st.events.length > 0 ? `<circle cx="0" cy="0" r="${orbR + 5}" fill="${st.status.orb}" opacity="0.13" />` : "")}
          ${st.isHot ? `<circle cx="0" cy="0" r="${orbR + 8.5}" fill="none" stroke="${st.status.orb}" stroke-width="1.2" stroke-dasharray="3 3" opacity="0.65" />` : ""}
          <circle class="orb-rim" cx="0" cy="0" r="${orbR + 3.5}" fill="var(--orb-ring)" filter="url(#pill-shadow)" />
          <circle cx="0" cy="0" r="${orbR}" fill="${st.status.orb}" />
          ${st.events.length > 0 ? `<text x="0" y="3.5" text-anchor="middle" font-size="9.5" font-weight="800" font-family="var(--mono)" fill="#ffffff" pointer-events="none">${st.events.length}</text>` : ""}

          <g transform="translate(0, ${pillY})">
            <rect class="pill-rect" x="${(-pillW / 2).toFixed(1)}" y="0" width="${pillW.toFixed(1)}" height="26" rx="13"
              fill="var(--pill-bg)" stroke="var(--pill-border)" stroke-width="1" filter="url(#pill-shadow)" />
            <circle cx="${(-pillW / 2 + 11).toFixed(1)}" cy="13" r="3.6" fill="${st.status.orb}" />
            <text x="${(-pillW / 2 + 20).toFixed(1)}" y="17" font-size="12" font-weight="700" fill="var(--text)">${esc(n.short_name)}</text>
            ${metricStr ? `<text x="${(pillW / 2 - 9).toFixed(1)}" y="17" text-anchor="end" font-size="11.5" font-weight="800" font-family="var(--mono)" fill="${metColor}">${esc(metricStr)}</text>` : ""}
          </g>

          ${showMicro && microTxt ? `<text x="0" y="${orbR + 17}" text-anchor="middle" font-size="10.5" font-weight="700" letter-spacing="0.03em" fill="${st.status.orb === "var(--orb-quiet)" ? "var(--muted)" : st.status.orb}">${esc(microTxt)}</text>` : ""}
        </g>`;
      }).join("");

      applyViewportTransform();
      applyGraphHighlight();
      renderRouteDock();
    }

    function renderRouteDock() {
      const { chain, byNode } = state.comp;
      document.getElementById("route-dock").innerHTML = chain.routes.map(r => {
        const nodes = chain.nodes.filter(n => r.id === "all" || n.routes.includes(r.id));
        const seenEv = new Set();
        for (const n of nodes) {
          for (const ev of (byNode[n.id] ? byNode[n.id].events : [])) seenEv.add(ev.event_id);
        }
        const activeEvents = seenEv.size;
        const topMetric = r.id === "pp" && byNode.spot_pp ? pickCleanPillMetric(byNode.spot_pp.metrics) : (activeEvents > 0 ? `${activeEvents}条` : "");
        const isAct = r.id === state.routeId;
        return `<button type="button" class="dock-item ${isAct ? "active" : ""}" onclick="setRoute('${esc(r.id)}')">
          <span>${ROUTE_ICONS[r.id] || "•"}</span>
          <span>${esc(r.short_name || r.name)}</span>
          ${topMetric ? `<span class="dock-delta">${esc(topMetric)}</span>` : ""}
        </button>`;
      }).join("");
    }

    function renderInspector() {
      const panel = document.getElementById("inspector-panel");
      if (!state.selectedId || !state.comp.byNode[state.selectedId]) {
        panel.classList.remove("open");
        return;
      }
      const { chain, byNode } = state.comp;
      const st = byNode[state.selectedId];
      const n = st.node;
      const ups = chain.edges.filter(e => e.target === n.id);
      const downs = chain.edges.filter(e => e.source === n.id);

      document.getElementById("insp-title").textContent = n.name;
      const stEl = document.getElementById("insp-status");
      stEl.className = `badge ${st.status.cls}`;
      stEl.textContent = st.status.label;
      document.getElementById("insp-sub").textContent = `${st.stage.short_name} · 申万${n.sw_sector || "行业"} · ${n.spot_ref} · ETF ${n.etf_symbol || "-"}`;

      document.getElementById("insp-body").innerHTML = `
        <div style="font-size:12.5px;color:var(--text-2);line-height:1.55;">${esc(n.role)}</div>
        ${st.metrics.length ? `<div class="grp"><span class="muted" style="font-size:12px;">关键数字：</span>${st.metrics.map(m => `<span class="badge warm mono">${esc(m)}</span>`).join("")}</div>` : ""}
        <div>
          <div class="insp-sec-title">上游输入来源（点击跳转节点）</div>
          <div class="jump-chips">
            ${ups.length ? ups.map(e => {
              const sSt = byNode[e.source];
              return sSt ? `<button type="button" class="jump-chip" onclick="selectNode('${esc(e.source)}')">← ${esc(sSt.node.short_name)} <span class="muted">${esc(e.lag_days)}</span></button>` : "";
            }).join("") : `<span class="muted" style="font-size:12px;">本环节为全链起点锚</span>`}
          </div>
        </div>
        <div>
          <div class="insp-sec-title">下游传导去向（点击跳转节点）</div>
          <div class="jump-chips">
            ${downs.length ? downs.map(e => {
              const tSt = byNode[e.target];
              return tSt ? `<button type="button" class="jump-chip" onclick="selectNode('${esc(e.target)}')">→ ${esc(tSt.node.short_name)} <span class="muted">${esc(e.lag_days)}</span></button>` : "";
            }).join("") : `<span class="muted" style="font-size:12px;">本环节为终端需求出口</span>`}
          </div>
        </div>
        <div>
          <div class="row" style="margin-bottom:6px;">
            <div class="insp-sec-title" style="margin:0;">本环节当期宏观与行业明细（${st.events.length} 条 · 严格 PIT）</div>
            <span class="muted" style="font-size:11.5px;">${esc(n.inventory_cycle)}</span>
          </div>
          <div class="ev-timeline">
            ${st.events.length ? st.events.slice(0, 20).map(ev => `
              <div class="ev-card">
                <a href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${esc(ev.summary)}</a>
                <div class="ev-meta">
                  <span class="mono">${esc(ev.captured_at.slice(0, 16).replace("T"," "))}</span>
                  <span>${esc(SCOPE_ZH[ev.impact_scope] || "行业")}</span>
                  <span>${esc(CONF_ZH[ev.confirmation_level] || "媒体")}</span>
                  ${ev.source_count > 1 ? `<span style="color:var(--accent-2);font-weight:700;">跨源×${ev.source_count}</span>` : ""}
                  ${ev.metrics.length ? `<span class="mono" style="color:var(--accent);font-weight:700;">${esc(ev.metrics.join(" / "))}</span>` : ""}
                  <span>${esc(ev.source)}</span>
                </div>
              </div>
            `).join("") : `<div class="empty" style="padding:16px 8px;">当前时间窗暂无直接命中事件；可点击上方「上游输入」查看即将传导的源头催化。</div>`}
          </div>
        </div>
      `;
      panel.classList.add("open");
    }

    function renderTable() {
      const { chain, byNode } = state.comp;
      const rObj = chain.routes.find(r => r.id === state.routeId) || chain.routes[0];
      document.getElementById("route-desc").textContent = rObj ? rObj.desc : "";
      document.getElementById("only-active-btn").classList.toggle("on", state.onlyActive);
      document.getElementById("company-btn").classList.toggle("on", state.includeCompany);
      document.getElementById("company-btn").textContent = state.includeCompany ? "已含个股公告 ✓" : "含个股公告";

      const q = state.search.trim().toLowerCase();
      const rows = chain.nodes.map(n => byNode[n.id]).filter(st => {
        const n = st.node;
        if (state.routeId !== "all" && !n.routes.includes(state.routeId)) return false;
        if (state.onlyActive && st.events.length === 0) return false;
        if (q) {
          const hay = `${n.name} ${n.short_name} ${n.sw_sector} ${n.symbol} ${n.spot_ref} ${st.events.slice(0,5).map(e=>e.summary+" "+e.metrics.join(" ")).join(" ")}`.toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });

      const tbody = document.getElementById("master-tbody");
      if (!rows.length) {
        tbody.innerHTML = `<tr><td colspan="5"><div class="empty">当前筛选条件下暂无环节。</div></td></tr>`;
        return;
      }

      let html = "";
      for (const st of rows) {
        const n = st.node;
        const isOpen = state.selectedId === n.id;
        const isQuiet = st.events.length === 0 && st.upFlows.length === 0;
        const numHtml = st.metrics.length
          ? st.metrics.map(m => `<span class="big-num">${esc(m)}</span>`).join(" <span class='muted'>/</span> ")
          : `<span class="muted">-</span>`;
        const flowHtml = st.events.length > 0
          ? `<span class="mono" style="font-weight:700;">${st.events.length} 条</span><div class="n-meta">${st.upFlows[0] ? `← ${esc(st.upFlows[0].src.node.short_name)}` : esc(n.lead_time_note)}</div>`
          : (st.upFlows[0]
            ? `<span style="color:var(--warn);font-weight:600;">← ${esc(st.upFlows[0].src.node.short_name)}</span><div class="n-meta">滞后 ${esc(st.upFlows[0].edge.lag_days || "待传导")}</div>`
            : `<span class="muted">暂无动态</span>`);
        const factText = st.events[0]
          ? `<div class="fact-line"><span class="mono muted" style="margin-right:6px;font-size:12px;">${esc(st.events[0].captured_at.slice(5, 16).replace("T"," "))}</span>${esc(st.events[0].summary)}</div>`
          : `<div class="fact-line muted">${esc(n.spot_ref)} · ${esc(n.role)}</div>`;

        html += `<tr id="row-${esc(n.id)}" class="n-row ${isOpen ? "open" : ""} ${isQuiet ? "quiet" : ""}" onclick="toggleRow('${esc(n.id)}')">
          <td>
            <div class="n-title">${esc(n.short_name)}</div>
            <div class="n-meta">${esc(st.stage.short_name)}${n.sw_sector ? ` · 申万${esc(n.sw_sector)}` : ""}</div>
          </td>
          <td><span class="badge ${st.status.cls}">${esc(st.status.label)}</span></td>
          <td>${numHtml}</td>
          <td>${flowHtml}</td>
          <td>
            <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;">
              <div style="min-width:0;flex:1;">${factText}</div>
              <span class="muted" style="font-size:12px;flex-shrink:0;">${isOpen ? "收起 ▴" : "细则 ▾"}</span>
            </div>
          </td>
        </tr>`;

        if (isOpen) {
          html += `<tr class="exp-row"><td colspan="5">
            <div class="exp-grid">
              <div class="exp-box">
                <div class="row">
                  <strong style="font-size:13.5px;">${esc(n.name)}</strong>
                  <button type="button" class="nav-btn" style="padding:4px 10px;font-size:11.5px;" onclick="event.stopPropagation();focusOnMap('${esc(n.id)}')">🧭 在节点图定位</button>
                </div>
                <div class="sub">${esc(n.spot_ref)} · ${esc(n.symbol)} · ETF ${esc(n.etf_symbol || "-")}</div>
                <div style="font-size:12.5px;color:var(--text-2);">${esc(n.role)}</div>
              </div>
              <div class="exp-box">
                <div class="muted" style="font-size:12px;font-weight:700;">当期宏观与行业明细（${st.events.length} 条）</div>
                ${st.events.length ? st.events.slice(0, 8).map(ev => `
                  <div class="ev-card">
                    <a href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${esc(ev.summary)}</a>
                    <div class="ev-meta"><span class="mono">${esc(ev.captured_at.slice(0, 16).replace("T"," "))}</span><span>${esc(SCOPE_ZH[ev.impact_scope] || "行业")}</span><span>${esc(ev.source)}</span></div>
                  </div>
                `).join("") : `<div class="muted" style="font-size:12.5px;">当前窗口暂无直接命中动态。</div>`}
              </div>
            </div>
          </td></tr>`;
        }
      }
      tbody.innerHTML = html;
    }

    function renderBottom() {
      const { chain, events, byNode, nodeMap } = state.comp;
      document.getElementById("tab-stream").classList.toggle("active", state.tab === "stream");
      document.getElementById("tab-routes").classList.toggle("active", state.tab === "routes");
      const metaEl = document.getElementById("bottom-meta");
      const body = document.getElementById("bottom-body");

      if (state.tab === "routes") {
        metaEl.textContent = "横向对比四大工艺路线当期成本锚与产出树脂动态";
        body.innerHTML = `<div class="rc-grid">${(chain.process_routes || []).map(pr => {
          const f = byNode[pr.feedstock_node], p = byNode[pr.process_node];
          const outs = (pr.output_nodes || []).map(id => byNode[id]).filter(Boolean);
          return `<div class="rc-card">
            <div class="row"><strong>${esc(pr.name)}</strong><span class="badge warm">${esc(pr.badge)}</span></div>
            <div class="muted">${esc(pr.cost_formula_note)}</div>
            <div><b>盈亏节点：</b>${esc(pr.breakeven_note)}</div>
            <div class="jump-chips" style="padding-top:2px;">
              ${f ? `<button type="button" class="jump-chip" onclick="focusOnMap('${esc(f.node.id)}')">原料：${esc(f.node.short_name)} (${f.events.length})</button>` : ""}
              ${p ? `<button type="button" class="jump-chip" onclick="focusOnMap('${esc(p.node.id)}')">工艺：${esc(p.node.short_name)} (${p.events.length})</button>` : ""}
              ${outs.map(o => `<button type="button" class="node-chip" onclick="focusOnMap('${esc(o.node.id)}')">${esc(o.node.short_name)}(${o.events.length})</button>`).join("")}
            </div>
            <div style="color:var(--bull);"><b>优势：</b>${esc(pr.strength)}</div>
            <div style="color:var(--bear);"><b>风险：</b>${esc(pr.vulnerability)}</div>
          </div>`;
        }).join("")}</div>`;
        return;
      }

      const q = state.search.trim().toLowerCase();
      const filtered = events.filter(ev => {
        if (state.routeId !== "all" && !ev.matched_nodes.some(id => ((nodeMap[id] || {}).routes || []).includes(state.routeId))) return false;
        if (q && !`${ev.summary} ${ev.source} ${ev.metrics.join(" ")}`.toLowerCase().includes(q)) return false;
        return true;
      });
      metaEl.textContent = `共 ${filtered.length} 条（点击橙色节点标签立即在地图定位）`;
      if (!filtered.length) {
        body.innerHTML = `<div class="empty">当前窗口暂无宏观/行业流水记录。</div>`;
        return;
      }
      body.innerHTML = `<div style="display:flex;flex-direction:column;gap:8px;">${filtered.slice(0, 60).map(ev => `
        <div class="stream-item">
          <div class="row">
            <div class="grp" style="gap:6px;">
              <span class="mono" style="font-size:12px;font-weight:700;color:var(--accent);">${esc(ev.captured_at.slice(0, 16).replace("T"," "))}</span>
              <span class="badge">${esc(SCOPE_ZH[ev.impact_scope] || "行业")}</span>
              <span class="badge">${esc(CONF_ZH[ev.confirmation_level] || "媒体")}</span>
              ${ev.source_count > 1 ? `<span class="badge info">跨源×${ev.source_count}</span>` : ""}
              ${ev.metrics.map(m => `<span class="big-num" style="font-size:12px;">${esc(m)}</span>`).join("")}
            </div>
            <div class="grp" style="gap:5px;">
              ${ev.matched_nodes.map(id => nodeMap[id] ? `<button type="button" class="node-chip" onclick="focusOnMap('${esc(id)}')">${esc(nodeMap[id].short_name)}</button>` : "").join("")}
            </div>
          </div>
          <a href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${esc(ev.summary)}</a>
          <div class="muted" style="font-size:12px;">来源：${esc(ev.source)}</div>
        </div>
      `).join("")}</div>`;
    }

    function renderAll() {
      state.comp = computeState();
      const { chain, frames, idx, frame, events, routineHidden, byNode } = state.comp;
      document.getElementById("header-sub").textContent = `${chain.name} · ${chain.nodes.length} 个生产环节 · ${chain.edges.length} 条含滞后期传导边 · 生成于 ${BUNDLE.generated_at.slice(0, 16).replace("T"," ")}`;
      document.getElementById("gran-daily").classList.toggle("active", state.gran === "daily");
      document.getElementById("gran-session").classList.toggle("active", state.gran === "session");
      document.getElementById("win-frame").classList.toggle("active", state.win === "frame");
      document.getElementById("win-all").classList.toggle("active", state.win === "all");
      document.getElementById("play-btn").textContent = state.playing ? "⏸ 暂停" : "▶ 回放";

      if (frame) {
        const activeN = Object.values(byNode).filter(x => x.events.length > 0).length;
        document.getElementById("pit-summary").textContent = `${events.length} 条动态 · 活跃 ${activeN}/${chain.nodes.length}${routineHidden > 0 ? ` · 已折叠 ${routineHidden} 条个股公告` : ""}`;
        document.getElementById("tl-dots").innerHTML = frames.map((f, i) => {
          const isCur = i === idx, inWin = state.win === "all" && i < idx;
          const cnt = state.includeCompany ? f.count : f.core_count;
          return `<button type="button" class="tl-pill ${isCur ? "active" : (inWin ? "in-win" : "")}" onclick="jumpFrame(${i})">
            <span>${esc(f.short_label)}</span><span class="cnt">${cnt}</span>
          </button>`;
        }).join("");
        const sl = document.getElementById("tl-slider");
        sl.max = String(Math.max(0, frames.length - 1));
        sl.value = String(idx);
        document.getElementById("tl-start").textContent = frames[0].short_label;
        document.getElementById("tl-end").textContent = frames[frames.length - 1].short_label;
      } else {
        document.getElementById("pit-summary").textContent = "暂无归档时间切片";
        document.getElementById("tl-dots").innerHTML = "";
      }

      renderGraph();
      renderInspector();
      renderTable();
      renderBottom();
    }

    function clientToSvg(clientX, clientY) {
      const svg = document.getElementById("node-map");
      let sx = 0, sy = 0;
      const ctm = svg.getScreenCTM();
      if (ctm && typeof DOMPoint !== "undefined") {
        const pt = new DOMPoint(clientX, clientY).matrixTransform(ctm.inverse());
        sx = pt.x; sy = pt.y;
      } else {
        const rect = svg.getBoundingClientRect();
        sx = ((clientX - rect.left) / Math.max(1, rect.width)) * 1360;
        sy = -48 + ((clientY - rect.top) / Math.max(1, rect.height)) * 778;
      }
      return { sx, sy, wx: (sx - state.view.x) / state.view.k, wy: (sy - state.view.y) / state.view.k };
    }

    function bindMapInteractions() {
      const svg = document.getElementById("node-map");
      svg.addEventListener("pointerdown", e => {
        if (e.button !== 0) return;
        const nodeG = e.target.closest(".node-g");
        const pt = clientToSvg(e.clientX, e.clientY);
        if (nodeG) {
          const nid = nodeG.getAttribute("data-nid");
          const p = state.pos[nid];
          state.drag = { type: "node", nid, nodeG, startClientX: e.clientX, startClientY: e.clientY, offX: p.x - pt.wx, offY: p.y - pt.wy, moved: false };
          nodeG.classList.add("dragging");
          svg.setPointerCapture(e.pointerId);
        } else {
          state.drag = { type: "pan", startClientX: e.clientX, startClientY: e.clientY, startVx: state.view.x, startVy: state.view.y, startSx: pt.sx, startSy: pt.sy, moved: false };
          svg.classList.add("panning");
          svg.setPointerCapture(e.pointerId);
        }
      });

      svg.addEventListener("pointermove", e => {
        if (!state.drag) return;
        const dist = Math.hypot(e.clientX - state.drag.startClientX, e.clientY - state.drag.startClientY);
        if (dist > 5) state.drag.moved = true;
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

      const finishDrag = e => {
        if (!state.drag) return;
        const d = state.drag;
        state.drag = null;
        svg.classList.remove("panning");
        if (d.nodeG) d.nodeG.classList.remove("dragging");
        try { svg.releasePointerCapture(e.pointerId); } catch (_) {}
        if (!d.moved) {
          if (d.type === "node") selectNode(state.selectedId === d.nid ? null : d.nid);
          else if (d.type === "pan" && state.selectedId) selectNode(null);
        }
      };
      svg.addEventListener("pointerup", finishDrag);
      svg.addEventListener("pointercancel", finishDrag);

      svg.addEventListener("wheel", e => {
        e.preventDefault();
        const factor = e.deltaY < 0 ? 1.1 : 0.91;
        const pt = clientToSvg(e.clientX, e.clientY);
        const nk = Math.max(0.55, Math.min(2.4, state.view.k * factor));
        state.view.x = pt.sx - pt.wx * nk;
        state.view.y = pt.sy - pt.wy * nk;
        state.view.k = nk;
        applyViewportTransform();
      }, { passive: false });

      svg.addEventListener("dblclick", e => {
        if (!e.target.closest(".node-g")) resetView();
      });

      document.addEventListener("keydown", e => {
        if (e.key === "Escape" && state.selectedId) selectNode(null);
      });
    }

    function stopPlay() { state.playing = false; if (state.timer) { clearInterval(state.timer); state.timer = null; } }
    function onChainChange() { stopPlay(); state.chainIdx = Number(document.getElementById("chain-select").value) || 0; initChain(); renderAll(); }
    function setGran(g) { stopPlay(); state.gran = g; state.frameIdx = Math.max(0, curFrames().length - 1); renderAll(); }
    function setWin(w) { state.win = w; renderAll(); }
    function jumpFrame(i) { const fs = curFrames(); if (!fs.length) return; state.frameIdx = Math.max(0, Math.min(i, fs.length - 1)); renderAll(); }
    function onSlider() { stopPlay(); jumpFrame(Number(document.getElementById("tl-slider").value) || 0); }
    function togglePlay() {
      const fs = curFrames();
      if (fs.length <= 1) return;
      if (state.playing) { stopPlay(); renderAll(); return; }
      state.playing = true;
      if (state.frameIdx >= fs.length - 1) state.frameIdx = 0;
      renderAll();
      state.timer = setInterval(() => {
        if (state.frameIdx >= curFrames().length - 1) { stopPlay(); renderAll(); return; }
        state.frameIdx += 1; renderAll();
      }, 1150);
    }
    function setRoute(rid) { state.routeId = rid; renderRouteDock(); applyGraphHighlight(); renderTable(); renderBottom(); }
    function onSearch() { state.search = document.getElementById("search-box").value; applyGraphHighlight(); renderTable(); renderBottom(); }
    function toggleOnlyActive() { state.onlyActive = !state.onlyActive; renderTable(); }
    function toggleCompanyNoise() { state.includeCompany = !state.includeCompany; renderAll(); }
    function setHover(nid) { if (state.drag) return; state.hoverId = nid; applyGraphHighlight(); }
    function selectNode(nid) {
      state.selectedId = nid;
      if (nid && state.onlyActive && state.comp.byNode[nid] && state.comp.byNode[nid].events.length === 0) state.onlyActive = false;
      applyGraphHighlight();
      renderInspector();
      renderTable();
    }
    function toggleRow(nid) { selectNode(state.selectedId === nid ? null : nid); }
    function focusOnMap(nid) {
      selectNode(nid);
      document.getElementById("map-shell").scrollIntoView({ behavior: "smooth", block: "center" });
    }
    function zoomBy(factor) {
      const cx = 680, cy = 340;
      const wx = (cx - state.view.x) / state.view.k, wy = (cy - state.view.y) / state.view.k;
      const nk = Math.max(0.55, Math.min(2.4, state.view.k * factor));
      state.view.x = cx - wx * nk;
      state.view.y = cy - wy * nk;
      state.view.k = nk;
      applyViewportTransform();
    }
    function resetView() { state.view = { x: 0, y: 0, k: 1 }; applyViewportTransform(); }
    function resetPositions() { state.pos = computeDefaultPositions(curChain()); resetView(); renderGraph(); }
    function setTab(t) { state.tab = t; renderBottom(); }
    function toggleTheme() {
      const cur = document.documentElement.getAttribute("data-theme");
      const next = cur === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("er_tracker_theme", next); } catch (_) {}
    }
    function exportCsv() {
      const { chain, frame, byNode } = state.comp;
      const escCsv = v => `"${String(v == null ? "" : v).replace(/"/g, '""')}"`;
      const lines = [["时间锚点","阶段","申万一级行业","环节","状态","关键数字","行业动态数","最新事实"].map(escCsv).join(",")];
      for (const n of chain.nodes) {
        const st = byNode[n.id];
        if (!st || (state.routeId !== "all" && !n.routes.includes(state.routeId))) continue;
        lines.push([frame ? frame.label : "", st.stage.short_name, n.sw_sector, n.name, st.status.label, st.metrics.join(" / "), st.events.length, st.events[0] ? st.events[0].summary : ""].map(escCsv).join(","));
      }
      const blob = new Blob(["\uFEFF" + lines.join("\n")], { type: "text/csv;charset=utf-8;" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a"); a.href = url; a.download = `event-radar-${chain.id}-${frame ? frame.date : "snapshot"}.csv`;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }

    async function pollMeta() {
      if (location.protocol === "file:" || location.protocol === "about:") return;
      try {
        const res = await fetch("./meta.json?t=" + Date.now(), { cache: "no-store" });
        if (!res.ok) return;
        const meta = await res.json();
        if (meta && meta.generated_at && meta.generated_at !== BUNDLE.generated_at) {
          const b = document.getElementById("sync-badge");
          b.style.display = "inline-flex"; b.textContent = "有新数据 · 点击刷新"; b.onclick = () => location.reload();
        }
      } catch (_) {}
    }
    try {
      const saved = localStorage.getItem("er_tracker_theme");
      if (saved === "light" || saved === "dark") document.documentElement.setAttribute("data-theme", saved);
    } catch (_) {}

    initChain();
    bindMapInteractions();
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
    """Generate standalone zero-CDN production-path timeline & summary table HTML."""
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
        "schema_version": "tracker-bundle-v2",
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
        "macro_industry_count": primary["stats"]["macro_industry_count"],
        "company_routine_count": primary["stats"]["company_routine_count"],
        "dedup_merged": primary["stats"]["dedup_merged"],
        "daily_frames": len(primary["daily_frames"]),
        "session_frames": len(primary["session_frames"]),
        "views_tracker": str(views_path),
        "pages_tracker": str(docs_path),
        "bytes": len(html_content.encode("utf-8")),
    }
