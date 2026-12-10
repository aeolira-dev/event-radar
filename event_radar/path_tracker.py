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
  <title>Event Radar · 物品生产路径时间线大表</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><text y='24' font-size='24'>📋</text></svg>" />
  <style>
    :root {
      --bg: #f8fafc;
      --card: #ffffff;
      --soft: #f1f5f9;
      --soft-2: #e2e8f0;
      --border: #e2e8f0;
      --border-strong: #cbd5e1;
      --text: #0f172a;
      --text-2: #334155;
      --muted: #64748b;
      --accent: #2563eb;
      --accent-soft: rgba(37, 99, 235, 0.10);
      --bull: #15803d;
      --bull-soft: rgba(22, 163, 74, 0.12);
      --bear: #b91c1c;
      --bear-soft: rgba(220, 38, 38, 0.11);
      --warn: #b45309;
      --warn-soft: rgba(217, 119, 6, 0.13);
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      --shadow: 0 1px 3px rgba(15, 23, 42, 0.05);
    }
    :root[data-theme="dark"] {
      --bg: #0b1120;
      --card: #111827;
      --soft: #1a2438;
      --soft-2: #24334d;
      --border: #24324a;
      --border-strong: #364a6c;
      --text: #f1f5f9;
      --text-2: #cbd5e1;
      --muted: #94a3b8;
      --accent: #3b82f6;
      --accent-soft: rgba(59, 130, 246, 0.16);
      --bull: #4ade80;
      --bull-soft: rgba(34, 197, 94, 0.15);
      --bear: #f87171;
      --bear-soft: rgba(248, 113, 113, 0.15);
      --warn: #fbbf24;
      --warn-soft: rgba(251, 191, 36, 0.16);
      --shadow: 0 2px 12px rgba(0, 0, 0, 0.35);
    }
    @media (prefers-color-scheme: dark) {
      :root:not([data-theme="light"]) {
        --bg: #0b1120;
        --card: #111827;
        --soft: #1a2438;
        --soft-2: #24334d;
        --border: #24324a;
        --border-strong: #364a6c;
        --text: #f1f5f9;
        --text-2: #cbd5e1;
        --muted: #94a3b8;
        --accent: #3b82f6;
        --accent-soft: rgba(59, 130, 246, 0.16);
        --bull: #4ade80;
        --bull-soft: rgba(34, 197, 94, 0.15);
        --bear: #f87171;
        --bear-soft: rgba(248, 113, 113, 0.15);
        --warn: #fbbf24;
        --warn-soft: rgba(251, 191, 36, 0.16);
        --shadow: 0 2px 12px rgba(0, 0, 0, 0.35);
      }
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 16px 16px 56px;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      font-size: 14px;
      line-height: 1.55;
      -webkit-font-smoothing: antialiased;
    }
    .wrap { max-width: 1320px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 16px 18px;
      box-shadow: var(--shadow);
    }
    .row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .grp { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    .mono { font-family: var(--mono); font-variant-numeric: tabular-nums; }
    .muted { color: var(--muted); }

    h1 { margin: 0; font-size: 19px; font-weight: 700; letter-spacing: -0.01em; }
    h2 { margin: 0; font-size: 15.5px; font-weight: 700; }
    .sub { font-size: 12.5px; color: var(--muted); margin-top: 3px; }

    /* Controls */
    .btn, a.btn, select.sel {
      display: inline-flex; align-items: center; gap: 5px;
      padding: 6px 12px; border-radius: 9px; font-size: 12.5px; font-weight: 600;
      border: 1px solid var(--border); background: var(--soft); color: var(--text);
      text-decoration: none; cursor: pointer; transition: border-color 0.14s, background 0.14s;
    }
    .btn:hover, a.btn:hover { border-color: var(--accent); }
    .btn.primary, span.btn.primary { background: var(--accent); color: #fff; border-color: var(--accent); }
    .btn.on { background: var(--accent-soft); color: var(--accent); border-color: var(--accent); }
    .seg {
      display: inline-flex; padding: 3px; border-radius: 9px;
      background: var(--soft); border: 1px solid var(--border); gap: 2px;
    }
    .seg button {
      border: 0; background: transparent; color: var(--muted);
      padding: 4px 11px; border-radius: 6px; font-size: 12.5px; font-weight: 600; cursor: pointer;
    }
    .seg button.active { background: var(--card); color: var(--text); box-shadow: 0 1px 2px rgba(0,0,0,0.08); }

    /* Badges - intentionally calm & minimal */
    .badge {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 3px 9px; border-radius: 999px; font-size: 12px; font-weight: 600;
      background: var(--soft); color: var(--text-2); white-space: nowrap;
    }
    .badge.bull { background: var(--bull-soft); color: var(--bull); }
    .badge.bear { background: var(--bear-soft); color: var(--bear); }
    .badge.warn { background: var(--warn-soft); color: var(--warn); }
    .badge.info { background: var(--accent-soft); color: var(--accent); }

    /* Zone 1: Clean Top Timeline */
    .tl-strip {
      display: flex; align-items: stretch; gap: 8px; overflow-x: auto;
      margin-top: 12px; padding-bottom: 4px;
    }
    .tl-node {
      flex: 1 0 92px; max-width: 170px;
      display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 3px;
      padding: 10px 10px; border-radius: 10px;
      border: 1.5px solid var(--border); background: var(--soft); color: var(--text);
      cursor: pointer; transition: all 0.14s ease;
    }
    .tl-node:hover { border-color: var(--accent); }
    .tl-node.in-win { background: var(--accent-soft); border-color: transparent; }
    .tl-node.active { background: var(--accent); color: #fff; border-color: var(--accent); }
    .tl-num { font-size: 18px; font-weight: 800; line-height: 1.1; font-family: var(--mono); }
    .tl-lbl { font-size: 12px; opacity: 0.88; white-space: nowrap; }
    .tl-slider-row {
      display: flex; align-items: center; gap: 12px; margin-top: 10px;
    }
    .tl-slider-row input[type="range"] { flex: 1; accent-color: var(--accent); cursor: pointer; }
    .summary-bar {
      margin-top: 10px; padding: 9px 12px; border-radius: 10px;
      background: var(--soft); font-size: 13px; color: var(--text-2);
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;
    }

    /* Zone 2: Horizontal 5-Stage Visual Production Pipeline */
    .pipeline-grid {
      display: grid;
      grid-template-columns: repeat(5, minmax(195px, 1fr));
      gap: 12px;
      overflow-x: auto;
      padding-bottom: 4px;
      margin-top: 12px;
    }
    .stage-col {
      background: var(--soft);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 10px;
      display: flex;
      flex-direction: column;
      gap: 8px;
      min-width: 0;
    }
    .stage-col-head {
      display: flex; align-items: center; justify-content: space-between; gap: 6px;
      padding-bottom: 6px; border-bottom: 1px solid var(--border);
      font-size: 12.5px; font-weight: 700;
    }
    .stage-dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }
    .p-card {
      width: 100%; text-align: left;
      padding: 9px 10px; border-radius: 9px;
      border: 1.5px solid var(--border); background: var(--card); color: var(--text);
      cursor: pointer; transition: all 0.14s ease;
      display: flex; flex-direction: column; gap: 4px;
    }
    .p-card:hover { border-color: var(--accent); transform: translateY(-1px); }
    .p-card.selected { border-color: var(--accent); background: var(--accent-soft); box-shadow: 0 0 0 2px var(--accent-soft); }
    .p-card.rel-up { border-color: var(--warn); background: var(--warn-soft); }
    .p-card.rel-down { border-color: var(--bull); background: var(--bull-soft); }
    .p-card.dimmed { opacity: 0.36; }
    .p-card.quiet:not(.selected):not(.rel-up):not(.rel-down) { opacity: 0.68; }
    .p-card-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
    .p-name { font-weight: 700; font-size: 13px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .p-stat { font-size: 11.5px; font-family: var(--mono); font-weight: 700; white-space: nowrap; }
    .p-gist { font-size: 11.5px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

    /* Zone 3: Calm 5-Column Inline-Expandable Master Table */
    .route-tabs { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 10px; }
    .r-pill {
      padding: 5px 12px; border-radius: 999px; font-size: 12.5px; font-weight: 600;
      border: 1px solid var(--border); background: var(--soft); color: var(--text-2);
      cursor: pointer; transition: all 0.14s;
    }
    .r-pill:hover { border-color: var(--accent); }
    .r-pill.active { background: var(--accent); color: #fff; border-color: var(--accent); }
    .search-box {
      padding: 6px 11px; border-radius: 9px; border: 1px solid var(--border);
      background: var(--soft); color: var(--text); font-size: 13px;
      width: 215px; max-width: 100%; outline: none;
    }
    .search-box:focus { border-color: var(--accent); }

    .tbl-wrap {
      margin-top: 12px; overflow-x: auto;
      border: 1px solid var(--border); border-radius: 12px;
    }
    table.tbl { width: 100%; border-collapse: collapse; min-width: 820px; }
    table.tbl th {
      background: var(--soft); color: var(--muted); font-size: 12px; font-weight: 700;
      text-align: left; padding: 11px 14px; border-bottom: 1px solid var(--border);
      white-space: nowrap;
    }
    table.tbl tr.n-row { cursor: pointer; transition: background 0.1s; }
    table.tbl tr.n-row td {
      padding: 13px 14px; border-bottom: 1px solid var(--border); vertical-align: middle;
    }
    table.tbl tr.n-row:hover td { background: var(--soft); }
    table.tbl tr.n-row.open td { background: var(--accent-soft); border-bottom-color: transparent; }
    table.tbl tr.n-row.quiet td { opacity: 0.65; }
    table.tbl tr.n-row.quiet:hover td { opacity: 1; }
    .n-title { font-weight: 700; font-size: 14px; }
    .n-meta { font-size: 12px; color: var(--muted); margin-top: 2px; }
    .big-num { font-family: var(--mono); font-weight: 800; font-size: 14px; color: var(--warn); }
    .fact-line {
      font-size: 13px; color: var(--text-2);
      display: -webkit-box; -webkit-line-clamp: 1; -webkit-box-orient: vertical; overflow: hidden;
    }

    /* Full-Width Inline Detail Expansion Row (NO Sidebar!) */
    table.tbl tr.exp-row td {
      padding: 0 14px 16px;
      background: var(--soft);
      border-bottom: 1.5px solid var(--accent);
    }
    .exp-grid {
      display: grid; grid-template-columns: 340px 1fr; gap: 16px;
      padding-top: 12px;
    }
    @media (max-width: 900px) { .exp-grid { grid-template-columns: 1fr; } }
    .exp-box {
      background: var(--card); border: 1px solid var(--border); border-radius: 11px;
      padding: 12px 14px; display: flex; flex-direction: column; gap: 10px;
    }
    .exp-title { font-size: 12px; font-weight: 700; color: var(--muted); }
    .link-btn {
      display: flex; align-items: center; justify-content: space-between; gap: 8px;
      width: 100%; text-align: left; padding: 7px 10px; border-radius: 8px;
      border: 1px solid var(--border); background: var(--soft); color: var(--text);
      font-size: 12.5px; cursor: pointer;
    }
    .link-btn:hover { border-color: var(--accent); }
    .ev-row {
      padding: 10px 12px; border-radius: 9px; background: var(--soft); border: 1px solid var(--border);
      display: flex; flex-direction: column; gap: 4px;
    }
    .ev-row a { color: var(--text); text-decoration: none; font-weight: 600; font-size: 13.5px; }
    .ev-row a:hover { color: var(--accent); text-decoration: underline; }
    .ev-sub { font-size: 12px; color: var(--muted); display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }

    /* Bottom Stream & Route Compare */
    .stream-item {
      padding: 12px 14px; border-radius: 10px; background: var(--soft); border: 1px solid var(--border);
      display: flex; flex-direction: column; gap: 5px;
    }
    .stream-item a { color: var(--text); text-decoration: none; font-weight: 600; font-size: 14px; }
    .stream-item a:hover { color: var(--accent); text-decoration: underline; }
    .node-chip {
      border: 0; padding: 2px 8px; border-radius: 6px; font-size: 12px; font-weight: 600;
      background: var(--accent-soft); color: var(--accent); cursor: pointer;
    }
    .rc-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
    @media (max-width: 1024px) { .rc-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    @media (max-width: 600px) { .rc-grid { grid-template-columns: 1fr; } }
    .rc-card {
      background: var(--soft); border: 1px solid var(--border); border-radius: 11px;
      padding: 14px; display: flex; flex-direction: column; gap: 8px; font-size: 13px;
    }
    .empty { padding: 28px 16px; text-align: center; color: var(--muted); font-size: 13.5px; }
    .footer { text-align: center; font-size: 12px; color: var(--muted); }
  </style>
</head>
<body>
  <div class="wrap">
    <!-- Clean 1-row Top Bar -->
    <div class="card">
      <div class="row">
        <div>
          <div class="grp">
            <h1>📋 生产路径时间线大表 · <span id="chain-name"></span></h1>
            <span id="sync-badge" class="badge warn" style="display:none;cursor:pointer;"></span>
          </div>
          <div class="sub" id="header-sub"></div>
        </div>
        <div class="grp">
          <select id="chain-select" class="sel" style="display:none;" onchange="onChainChange()"></select>
          <a class="btn" href="./index.html">📊 情绪看板</a>
          <span class="btn primary">📋 生产路径大表</span>
          <button class="btn" type="button" onclick="toggleTheme()">🌓</button>
        </div>
      </div>
    </div>

    <!-- Zone 1: Minimal Clean Top Timeline -->
    <div class="card">
      <div class="row">
        <div class="grp">
          <h2>🕒 时间轴回放（UTC+8）</h2>
          <span id="pit-label" class="badge info mono"></span>
        </div>
        <div class="grp">
          <div class="seg">
            <button id="gran-daily" type="button" onclick="setGran('daily')">按日</button>
            <button id="gran-session" type="button" onclick="setGran('session')">按时段</button>
          </div>
          <div class="seg">
            <button id="win-frame" type="button" onclick="setWin('frame')">仅看当期</button>
            <button id="win-all" type="button" onclick="setWin('all')">累计至当期</button>
          </div>
          <button id="play-btn" class="btn" type="button" onclick="togglePlay()">▶ 回放</button>
        </div>
      </div>
      <div id="tl-strip" class="tl-strip"></div>
      <div class="tl-slider-row">
        <span id="tl-start" class="mono muted" style="font-size:12px;"></span>
        <input id="tl-slider" type="range" min="0" max="0" value="0" oninput="onSlider()" />
        <span id="tl-end" class="mono muted" style="font-size:12px;"></span>
      </div>
      <div id="summary-bar" class="summary-bar"></div>
    </div>

    <!-- Zone 2: Horizontal 5-Stage Visual Production Path Flow -->
    <div class="card">
      <div class="row">
        <div>
          <h2>🧭 全链一眼总览（从左到右：源头 → 工艺路线 → 塑胶现货 → 加工 → 终端）</h2>
          <div class="sub">悬停或点击任意环节，立即高亮它的上游来源（橙色）与下游去向（绿色），并在下方大表直接展开细则</div>
        </div>
        <div class="grp" style="font-size:12px;color:var(--muted);">
          <span class="badge warn">橙框 = 上游来源</span>
          <span class="badge bull">绿框 = 下游传导</span>
          <button id="clear-sel-btn" class="btn" style="display:none;" type="button" onclick="selectNode(null)">清除选中</button>
        </div>
      </div>
      <div id="pipeline-grid" class="pipeline-grid" onmouseleave="setHover(null)"></div>
    </div>

    <!-- Zone 3: Calm 5-Column Master Summary Table (Inline Accordion Expansion, NO Sidebar!) -->
    <div class="card" id="master-card">
      <div class="row">
        <div>
          <h2>📊 生产路径统计总表</h2>
          <div id="route-desc" class="sub"></div>
        </div>
        <div class="grp">
          <input id="search-box" class="search-box" type="search" placeholder="🔍 搜索环节、树脂或关键词..." oninput="onSearch()" />
          <button id="only-active-btn" class="btn" type="button" onclick="toggleOnlyActive()">仅看有动态</button>
          <button id="company-btn" class="btn" type="button" onclick="toggleCompanyNoise()">含个股公告</button>
          <button class="btn" type="button" onclick="exportCsv()">⬇ 导出 CSV</button>
        </div>
      </div>
      <div id="route-tabs" class="route-tabs"></div>

      <div class="tbl-wrap">
        <table class="tbl">
          <thead>
            <tr>
              <th style="width:210px;">生产环节 / 申万行业</th>
              <th style="width:140px;">当前信号</th>
              <th style="width:130px;">关键数字</th>
              <th style="width:155px;">行业动态 / 上游传导</th>
              <th>最新宏观与行业一句话（点击行展开细则）</th>
            </tr>
          </thead>
          <tbody id="master-tbody"></tbody>
        </table>
      </div>
    </div>

    <!-- Zone 4: Bottom Clean Stream & 4-Route Comparison -->
    <div class="card">
      <div class="row" style="margin-bottom:12px;">
        <div class="seg">
          <button id="tab-stream" type="button" onclick="setTab('stream')">🌊 宏观与行业时间流水</button>
          <button id="tab-routes" type="button" onclick="setTab('routes')">⚔️ 四大工艺路线对比（油头/煤头/乙烷/PDH）</button>
        </div>
        <div id="bottom-meta" class="muted" style="font-size:12.5px;"></div>
      </div>
      <div id="bottom-body"></div>
    </div>

    <div class="footer" id="footer-meta"></div>
  </div>

  <script>
    const BUNDLE = __TRACKER_BUNDLE_DATA__;
    const REL_ZH = {
      cost_push: "成本推动", substitute_benefit: "路线替代",
      profit_lift: "盈利直连", demand_pull: "需求拉动", logistics: "航运物流"
    };
    const CONF_ZH = { official: "官宣", media_reported: "媒体", rumor_or_commentary: "传闻" };
    const SCOPE_ZH = { macro: "宏观", industry: "行业", company: "个股" };

    const state = {
      chainIdx: 0,
      gran: "session",
      win: "all",
      frameIdx: 0,
      playing: false,
      timer: null,
      routeId: "all",
      search: "",
      onlyActive: false,
      includeCompany: false,
      selectedId: null,
      hoverId: null,
      tab: "stream",
      comp: null
    };

    const esc = s => String(s == null ? "" : s)
      .replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;");
    const safeUrl = u => /^https?:\/\//i.test(String(u || "").trim()) ? String(u).trim() : "#";
    const curChain = () => BUNDLE.chains[state.chainIdx] || BUNDLE.chains[0];
    const curFrames = () => {
      const c = curChain();
      return (state.gran === "session" && c.session_frames && c.session_frames.length) ? c.session_frames : (c.daily_frames || []);
    };

    function initChain() {
      const c = curChain();
      const dLen = (c.daily_frames || []).length;
      const sLen = (c.session_frames || []).length;
      state.gran = (dLen <= 3 && sLen >= 2) ? "session" : "daily";
      state.win = "all";
      state.frameIdx = Math.max(0, curFrames().length - 1);
      state.routeId = c.default_route || "all";
      state.selectedId = null;
    }

    function pickMainStatus(st) {
      const sc = st.sigs;
      if (st.events.length === 0) {
        if (st.upFlows.length > 0) return { label: "⏳ 上游传导中", cls: "warn", short: "待传导" };
        return { label: "平稳", cls: "", short: "平稳" };
      }
      if (sc.supply_tight && sc.risk) return { label: "⚠️ 供给冲击", cls: "bear", short: "供给冲击" };
      if (sc.price_up && !sc.price_down) return { label: "📈 价格走强", cls: "bull", short: "价格走强" };
      if (sc.price_up && sc.price_down) return { label: "📊 现货波动", cls: "warn", short: "现货波动" };
      if (sc.price_down) return { label: "📉 价格承压", cls: "bear", short: "价格承压" };
      if (sc.supply_tight) return { label: "🏭 供给收紧", cls: "warn", short: "供给收紧" };
      if (sc.inventory_draw) return { label: "📦 库存去化", cls: "bull", short: "库存去化" };
      if (sc.inventory_build) return { label: "📦 库存累增", cls: "bear", short: "库存累增" };
      if (sc.supply_loose) return { label: "🏭 供应宽松", cls: "info", short: "供应宽松" };
      if (sc.policy_geo) return { label: "🏛️ 政策/地缘", cls: "info", short: "政策地缘" };
      if (sc.price_quote) return { label: "🏷️ 报价更新", cls: "info", short: "报价更新" };
      if (sc.risk) return { label: "⚠️ 风险提示", cls: "bear", short: "风险提示" };
      return { label: "● 行业跟踪", cls: "info", short: "有动态" };
    }

    function compute() {
      const c = curChain();
      const frames = curFrames();
      const idx = Math.max(0, Math.min(state.frameIdx, Math.max(0, frames.length - 1)));
      const frame = frames[idx] || null;
      const stageMap = Object.fromEntries(c.stages.map(s => [s.index, s]));
      const nodeMap = Object.fromEntries(c.nodes.map(n => [n.id, n]));

      const allWinEvents = [];
      let routineHidden = 0;
      for (const ev of c.events) {
        if (frame && ev.captured_at > frame.end_at) continue;
        if (frame && state.win === "frame") {
          const matchFrame = state.gran === "session" ? ev.bucket_id === frame.id : ev.date === frame.id;
          if (!matchFrame) continue;
        }
        if (!state.includeCompany && ev.is_company_routine) {
          routineHidden += 1;
          continue;
        }
        allWinEvents.push(ev);
      }
      allWinEvents.sort((a, b) => b.captured_at.localeCompare(a.captured_at));

      const byNode = {};
      for (const n of c.nodes) {
        byNode[n.id] = {
          node: n, stage: stageMap[n.stage] || { name: "", short_name: "", color: "#64748b" },
          events: [], sigs: {}, metrics: [], heat: 0, upFlows: [], downFlows: []
        };
      }
      for (const ev of allWinEvents) {
        for (const nid of ev.matched_nodes) {
          const st = byNode[nid];
          if (!st) continue;
          st.events.push(ev);
          st.heat += ev.importance || 10;
          for (const t of ev.signal_tags) st.sigs[t] = (st.sigs[t] || 0) + 1;
          for (const m of ev.metrics) {
            if (st.metrics.length < 2 && !st.metrics.includes(m)) st.metrics.push(m);
          }
        }
      }

      for (const e of c.edges) {
        const s = byNode[e.source], t = byNode[e.target];
        if (!s || !t) continue;
        if (s.events.length > 0) {
          t.upFlows.push({ edge: e, src: s, tgt: t });
          s.downFlows.push({ edge: e, src: s, tgt: t });
        }
      }
      for (const st of Object.values(byNode)) {
        st.upFlows.sort((a, b) => (b.src.heat * b.edge.coupling) - (a.src.heat * a.edge.coupling));
        st.status = pickMainStatus(st);
      }

      state.comp = { chain: c, frames, frame, idx, stageMap, nodeMap, events: allWinEvents, routineHidden, byNode };
    }

    function renderAll() {
      compute();
      const { chain, frames, frame, idx, events, routineHidden, byNode } = state.comp;

      // Header
      document.getElementById("chain-name").textContent = chain.short_name || chain.name;
      document.getElementById("header-sub").textContent =
        `聚焦宏观与全行业供需/价格/库存传导（单只个股日常杂讯默认降权折叠）｜ 参考：${chain.reference_market}`;
      const cSel = document.getElementById("chain-select");
      if (BUNDLE.chains.length > 1) {
        cSel.style.display = "inline-flex";
        cSel.innerHTML = BUNDLE.chains.map((ch, i) => `<option value="${i}" ${i===state.chainIdx?"selected":""}>${esc(ch.short_name || ch.name)}</option>`).join("");
      }
      document.getElementById("footer-meta").textContent =
        `Event Radar · 申万一级行业口径（SW 2021）· 零大模型纯规则派生 · 生成于 ${BUNDLE.generated_at}`;

      // Timeline
      document.getElementById("gran-daily").classList.toggle("active", state.gran === "daily");
      document.getElementById("gran-session").classList.toggle("active", state.gran === "session");
      document.getElementById("win-frame").classList.toggle("active", state.win === "frame");
      document.getElementById("win-all").classList.toggle("active", state.win === "all");
      document.getElementById("play-btn").textContent = state.playing ? "⏸ 暂停" : "▶ 回放";

      const tlStrip = document.getElementById("tl-strip");
      if (!frames.length) {
        document.getElementById("pit-label").textContent = "暂无归档";
        tlStrip.innerHTML = `<div class="empty">暂无归档数据</div>`;
        document.getElementById("summary-bar").innerHTML = "";
      } else {
        document.getElementById("pit-label").textContent = `截至 ${frame.label}`;
        tlStrip.innerHTML = frames.map((f, i) => {
          const cnt = state.includeCompany ? f.count : f.core_count;
          const isAct = i === idx;
          const inWin = state.win === "all" ? i <= idx : i === idx;
          return `<button type="button" class="tl-node ${isAct ? "active" : (inWin ? "in-win" : "")}" onclick="jumpFrame(${i})">
            <span class="tl-num">${cnt}</span>
            <span class="tl-lbl">${esc(f.short_label)}</span>
          </button>`;
        }).join("");
        const sl = document.getElementById("tl-slider");
        sl.max = String(Math.max(0, frames.length - 1));
        sl.value = String(idx);
        document.getElementById("tl-start").textContent = frames[0].short_label;
        document.getElementById("tl-end").textContent = frames[frames.length - 1].short_label;

        const allN = Object.values(byNode);
        const activeN = allN.filter(x => x.events.length > 0).length;
        const waitN = allN.filter(x => x.events.length === 0 && x.upFlows.length > 0).length;
        const topN = [...allN].filter(x => x.events.length > 0).sort((a, b) => b.heat - a.heat)[0];
        document.getElementById("summary-bar").innerHTML = `
          <span>当前窗口：<b>${events.length} 条</b>宏观/行业动态 · 活跃环节 <b>${activeN}/${allN.length}</b> · 上游待传导 <b>${waitN}</b> 环节${topN ? ` · 最热：<b>${esc(topN.node.short_name)}</b>` : ""}</span>
          ${routineHidden > 0 ? `<span class="muted">已静默折叠 <b>${routineHidden}</b> 条个股日常公告（如理财/董事会）</span>` : ""}
        `;
      }

      renderPipeline();
      renderTable();
      renderBottom();
    }

    function applyPipelineHighlight() {
      const { chain } = state.comp;
      const focusId = state.hoverId || state.selectedId;
      const upSet = new Set(), downSet = new Set();
      if (focusId) {
        for (const e of chain.edges) {
          if (e.target === focusId) upSet.add(e.source);
          if (e.source === focusId) downSet.add(e.target);
        }
      }
      document.getElementById("clear-sel-btn").style.display = state.selectedId ? "inline-flex" : "none";
      const cards = document.querySelectorAll("#pipeline-grid .p-card[data-nid]");
      for (const el of cards) {
        const id = el.getAttribute("data-nid");
        const isSel = state.selectedId === id;
        const isUp = upSet.has(id);
        const isDown = downSet.has(id);
        const isDim = Boolean(focusId && focusId !== id && !isUp && !isDown);
        el.classList.toggle("selected", isSel);
        el.classList.toggle("rel-up", isUp);
        el.classList.toggle("rel-down", isDown);
        el.classList.toggle("dimmed", isDim);
      }
    }

    function renderPipeline() {
      const { chain, byNode } = state.comp;
      const grid = document.getElementById("pipeline-grid");
      grid.innerHTML = chain.stages.map(s => {
        const nodes = chain.nodes.filter(n => n.stage === s.index && (state.routeId === "all" || n.routes.includes(state.routeId)));
        const cardsHtml = nodes.length ? nodes.map(n => {
          const st = byNode[n.id];
          const isQuiet = st.events.length === 0 && st.upFlows.length === 0;
          const statRight = st.metrics[0]
            ? `<span class="p-stat" style="color:var(--warn);">${esc(st.metrics[0])}</span>`
            : (st.events.length > 0
              ? `<span class="p-stat" style="color:var(--accent);">${st.events.length}条</span>`
              : `<span class="p-stat muted">${st.upFlows.length ? "⏳" : "·"}</span>`);
          const gist = st.events[0]
            ? st.events[0].summary
            : (st.upFlows[0] ? `← ${st.upFlows[0].src.node.short_name} · ${st.upFlows[0].edge.lag_days}` : st.node.spot_ref);
          return `<button type="button" data-nid="${esc(n.id)}"
            class="p-card ${isQuiet ? "quiet" : ""}"
            onmouseenter="setHover('${esc(n.id)}')" onmouseleave="setHover(null)"
            onclick="selectNode('${esc(n.id)}', true)">
            <div class="p-card-top">
              <span class="p-name">${esc(n.short_name)}</span>
              ${statRight}
            </div>
            <div class="p-gist">${esc(gist)}</div>
          </button>`;
        }).join("") : `<div class="muted" style="font-size:12px;padding:6px;">当前路线无此阶段环节</div>`;

        return `<div class="stage-col">
          <div class="stage-col-head">
            <span class="grp" style="gap:6px;"><span class="stage-dot" style="background:${esc(s.color)};"></span>${esc(s.short_name || s.name)}</span>
            <span class="muted mono" style="font-size:11px;">${nodes.length}</span>
          </div>
          ${cardsHtml}
        </div>`;
      }).join("");
      applyPipelineHighlight();
    }

    function renderTable() {
      const { chain, byNode } = state.comp;
      const rObj = chain.routes.find(r => r.id === state.routeId) || chain.routes[0];
      document.getElementById("route-desc").textContent = rObj ? rObj.desc : "";
      document.getElementById("route-tabs").innerHTML = chain.routes.map(r => {
        const cnt = chain.nodes.filter(n => r.id === "all" || n.routes.includes(r.id)).length;
        return `<button type="button" class="r-pill ${r.id === state.routeId ? "active" : ""}" onclick="setRoute('${esc(r.id)}')">${esc(r.short_name || r.name)} (${cnt})</button>`;
      }).join("");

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
        tbody.innerHTML = `<tr><td colspan="5"><div class="empty">当前筛选条件下暂无环节，试试清空搜索或关闭「仅看有动态」。</div></td></tr>`;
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
          const ups = chain.edges.filter(e => e.target === n.id);
          const downs = chain.edges.filter(e => e.source === n.id);
          html += `<tr class="exp-row"><td colspan="5">
            <div class="exp-grid">
              <div class="exp-box">
                <div>
                  <div class="exp-title">环节画像与成本/报价锚</div>
                  <div style="font-weight:700;margin-top:4px;">${esc(n.name)}</div>
                  <div class="sub">${esc(n.spot_ref)} · ${esc(n.symbol)}${n.etf_symbol ? ` · ETF ${esc(n.etf_symbol)}` : ""}</div>
                  <div style="font-size:12.5px;color:var(--text-2);margin-top:6px;">${esc(n.role)}</div>
                </div>
                <div>
                  <div class="exp-title" style="margin-bottom:5px;">上游输入（点击直达）</div>
                  <div style="display:flex;flex-direction:column;gap:5px;">
                    ${ups.length ? ups.map(e => {
                      const sSt = byNode[e.source];
                      return sSt ? `<button type="button" class="link-btn" onclick="event.stopPropagation();selectNode('${esc(e.source)}', true)">
                        <span><b>← ${esc(sSt.node.short_name)}</b> <span class="muted">(${esc(e.lag_days)})</span></span>
                        <span class="badge ${sSt.status.cls}">${sSt.events.length}条</span>
                      </button>` : "";
                    }).join("") : `<span class="muted" style="font-size:12px;">源头起点环节</span>`}
                  </div>
                </div>
                <div>
                  <div class="exp-title" style="margin-bottom:5px;">下游传导（点击直达）</div>
                  <div style="display:flex;flex-direction:column;gap:5px;">
                    ${downs.length ? downs.map(e => {
                      const tSt = byNode[e.target];
                      return tSt ? `<button type="button" class="link-btn" onclick="event.stopPropagation();selectNode('${esc(e.target)}', true)">
                        <span><b>→ ${esc(tSt.node.short_name)}</b> <span class="muted">(${esc(e.lag_days)})</span></span>
                        <span class="badge ${tSt.status.cls}">${tSt.events.length}条</span>
                      </button>` : "";
                    }).join("") : `<span class="muted" style="font-size:12px;">终端消费环节</span>`}
                  </div>
                </div>
              </div>

              <div class="exp-box">
                <div class="row">
                  <div class="exp-title">本环节当期宏观与行业明细（共 ${st.events.length} 条 · 严格 PIT）</div>
                  <span class="muted" style="font-size:12px;">库存节奏：${esc(n.inventory_cycle)}</span>
                </div>
                ${st.events.length ? st.events.slice(0, 20).map(ev => `
                  <div class="ev-row">
                    <a href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${esc(ev.summary)}</a>
                    <div class="ev-sub">
                      <span class="mono">${esc(ev.captured_at.slice(0, 16).replace("T"," "))}</span>
                      <span>${esc(SCOPE_ZH[ev.impact_scope] || "行业")}</span>
                      <span>${esc(CONF_ZH[ev.confirmation_level] || "媒体")}</span>
                      ${ev.source_count > 1 ? `<span>跨源×${ev.source_count}</span>` : ""}
                      ${ev.metrics.length ? `<span class="big-num" style="font-size:12px;">${esc(ev.metrics.join(" / "))}</span>` : ""}
                      <span>${esc(ev.source)}</span>
                    </div>
                  </div>
                `).join("") : `<div class="empty" style="padding:18px 8px;">当前时间窗口暂无直接命中新闻；可关注左侧「上游输入」与滞后期。</div>`}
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
            <div class="row"><strong>${esc(pr.name)}</strong><span class="badge info">${esc(pr.badge)}</span></div>
            <div class="muted" style="font-size:12px;">${esc(pr.cost_formula_note)}</div>
            <div style="font-size:12.5px;"><b>盈亏节点：</b>${esc(pr.breakeven_note)}</div>
            <div style="display:flex;flex-direction:column;gap:5px;padding:8px;border-radius:8px;background:var(--card);border:1px solid var(--border);">
              ${f ? `<button type="button" class="link-btn" onclick="selectNode('${esc(f.node.id)}', true)"><span>原料：${esc(f.node.short_name)}</span><span class="badge ${f.status.cls}">${f.events.length}条</span></button>` : ""}
              ${p ? `<button type="button" class="link-btn" onclick="selectNode('${esc(p.node.id)}', true)"><span>工艺：${esc(p.node.short_name)}</span><span class="badge ${p.status.cls}">${p.events.length}条</span></button>` : ""}
              <div class="grp" style="gap:4px;margin-top:2px;">
                ${outs.map(o => `<button type="button" class="node-chip" onclick="selectNode('${esc(o.node.id)}', true)">${esc(o.node.short_name)}(${o.events.length})</button>`).join("")}
              </div>
            </div>
            <div style="font-size:12px;color:var(--bull);"><b>优势：</b>${esc(pr.strength)}</div>
            <div style="font-size:12px;color:var(--bear);"><b>风险：</b>${esc(pr.vulnerability)}</div>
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
      metaEl.textContent = `共 ${filtered.length} 条（按捕获时间倒序，点击蓝色环节标签可在总表展开）`;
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
              ${ev.metrics.map(m => `<span class="big-num" style="font-size:12.5px;">${esc(m)}</span>`).join("")}
            </div>
            <div class="grp" style="gap:5px;">
              ${ev.matched_nodes.map(id => nodeMap[id] ? `<button type="button" class="node-chip" onclick="selectNode('${esc(id)}', true)">${esc(nodeMap[id].short_name)}</button>` : "").join("")}
            </div>
          </div>
          <a href="${esc(safeUrl(ev.url))}" target="_blank" rel="noopener noreferrer">${esc(ev.summary)}</a>
          <div class="muted" style="font-size:12px;">来源：${esc(ev.source)}</div>
        </div>
      `).join("")}</div>`;
    }

    // ---- Handlers ----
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
      }, 1100);
    }
    function setRoute(rid) { state.routeId = rid; renderAll(); }
    function onSearch() { state.search = document.getElementById("search-box").value; renderTable(); renderBottom(); }
    function toggleOnlyActive() { state.onlyActive = !state.onlyActive; renderTable(); }
    function toggleCompanyNoise() { state.includeCompany = !state.includeCompany; renderAll(); }
    function setHover(nid) { state.hoverId = nid; applyPipelineHighlight(); }
    function toggleRow(nid) { state.selectedId = (state.selectedId === nid ? null : nid); applyPipelineHighlight(); renderTable(); }
    function selectNode(nid, scrollToRow) {
      state.selectedId = nid;
      if (nid && state.onlyActive && state.comp.byNode[nid] && state.comp.byNode[nid].events.length === 0) {
        state.onlyActive = false;
      }
      applyPipelineHighlight();
      renderTable();
      if (nid && scrollToRow) {
        const el = document.getElementById("row-" + nid);
        if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    }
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
