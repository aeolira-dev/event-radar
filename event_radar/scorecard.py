"""Zero-LLM per-source value scorecard (which sources actually produce investable, linked, verified signals).

Reads only the append-only L0/L1/(optional) L2 archives. For every source id it reports:

- ``l0``: archived events in the window; ``l1``: events with a frozen L1 fact (latest extraction per event)
- ``noise_pct``: share of L1 flagged ``is_noise``
- ``linked_pct``: share of non-noise L1 whose ``a_share_link_level`` is ``direct_company`` / ``core_supply_chain``
- ``unexpected_pct``: share of non-noise L1 with ``is_unexpected``
- ``struct_pct``: share produced by deterministic structured sources (``model_version == "struct-v1"``)
- ``top_types``: most frequent event types
- L2 (only when ``label-impulse --write-l2`` has been run): ``l2_n`` labelled records, ``avg_abs_gap_pct``
  (mean |next-open gap|) and ``hit_rate_pct`` (share of directional facts whose T+1 open gap sign matched
  ``fact_polarity``). These are descriptive statistics, not trading signals.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from event_radar.models import now_utc8
from event_radar.storage import JsonlArchiveStore

_LINKED_LEVELS = {"direct_company", "core_supply_chain"}


@dataclass(slots=True)
class SourceScore:
    source: str
    l0: int = 0
    l1: int = 0
    noise: int = 0
    linked: int = 0
    unexpected: int = 0
    struct: int = 0
    types: Counter = field(default_factory=Counter)
    l2_n: int = 0
    abs_gap_sum: float = 0.0
    directional_n: int = 0
    directional_hits: int = 0
    excess_t1_n: int = 0
    excess_t1_sum: float = 0.0
    excess_dir_n: int = 0
    excess_dir_hits: int = 0

    def to_row(self) -> dict[str, Any]:
        signal = max(self.l1 - self.noise, 0)

        def pct(num: int, den: int) -> float | None:
            return round(100.0 * num / den, 1) if den else None

        return {
            "source": self.source,
            "l0": self.l0,
            "l1": self.l1,
            "noise_pct": pct(self.noise, self.l1),
            "linked_pct": pct(self.linked, signal),
            "unexpected_pct": pct(self.unexpected, signal),
            "struct_pct": pct(self.struct, self.l1),
            "top_types": [t for t, _ in self.types.most_common(3)],
            "l2_n": self.l2_n,
            "avg_abs_gap_pct": round(self.abs_gap_sum / self.l2_n, 2) if self.l2_n else None,
            "hit_rate_pct": pct(self.directional_hits, self.directional_n),
            "avg_excess_t1_pct": round(self.excess_t1_sum / self.excess_t1_n, 2) if self.excess_t1_n else None,
            "excess_hit_rate_pct": pct(self.excess_dir_hits, self.excess_dir_n),
        }


def build_source_scorecard(
    store: JsonlArchiveStore,
    days: int = 7,
    date_to: str | None = None,
) -> dict[str, Any]:
    """Aggregate per-source quality statistics over the last ``days`` UTC+8 calendar days."""
    end = date_to or now_utc8().strftime("%Y-%m-%d")
    start = (date.fromisoformat(end) - timedelta(days=max(days, 1) - 1)).isoformat()

    scores: dict[str, SourceScore] = {}
    source_of: dict[str, str] = {}
    for ev in store.iter_l0(date_from=start, date_to=end):
        source_of[ev.event_id] = ev.source
        scores.setdefault(ev.source, SourceScore(source=ev.source)).l0 += 1

    # Latest frozen extraction per event (L1 is append-only; re-extractions append new versions).
    latest: dict[str, Any] = {}
    for fact in store.iter_l1(date_from=start, date_to=end):
        if fact.event_id not in source_of:
            continue
        prev = latest.get(fact.event_id)
        if prev is None or str(fact.extracted_at) >= str(prev.extracted_at):
            latest[fact.event_id] = fact

    for event_id, fact in latest.items():
        sc = scores[source_of[event_id]]
        sc.l1 += 1
        sc.types[fact.event_type] += 1
        if fact.model_version == "struct-v1":
            sc.struct += 1
        if fact.is_noise:
            sc.noise += 1
            continue
        if fact.a_share_link_level in _LINKED_LEVELS:
            sc.linked += 1
        if fact.is_unexpected:
            sc.unexpected += 1

    # Keep clean non-weekend dates + highest completed horizon + richest benchmark coverage per (event_id, target_symbol)
    best_l2: dict[tuple[str, str], Any] = {}
    for rec in store.iter_l2(date_from=start, date_to=end):
        if rec.has_weekend_t1():
            continue
        key = (rec.event_id, rec.target_symbol)
        prev = best_l2.get(key)
        if prev is None or rec.dedup_rank() > prev.dedup_rank():
            best_l2[key] = rec

    l2_by_event: dict[str, list[Any]] = defaultdict(list)
    for rec in best_l2.values():
        l2_by_event[rec.event_id].append(rec)
    for event_id, recs in l2_by_event.items():
        src = source_of.get(event_id)
        if src is None:
            continue
        sc = scores[src]
        fact = latest.get(event_id)
        for rec in recs:
            gap = float(rec.next_open_gap_pct)
            sc.l2_n += 1
            sc.abs_gap_sum += abs(gap)
            if rec.excess_t1_intraday_pct is not None:
                sc.excess_t1_n += 1
                sc.excess_t1_sum += float(rec.excess_t1_intraday_pct)
            if fact is None or fact.is_noise or fact.fact_polarity not in ("positive", "negative"):
                continue
            sc.directional_n += 1
            if (fact.fact_polarity == "positive" and gap > 0) or (fact.fact_polarity == "negative" and gap < 0):
                sc.directional_hits += 1
            ex_dir_val = rec.excess_t1_close_pct
            if ex_dir_val is not None:
                sc.excess_dir_n += 1
                if (fact.fact_polarity == "positive" and ex_dir_val > 0) or (
                    fact.fact_polarity == "negative" and ex_dir_val < 0
                ):
                    sc.excess_dir_hits += 1

    rows = sorted((s.to_row() for s in scores.values()), key=lambda r: (-r["l0"], r["source"]))
    total_l0 = sum(r["l0"] for r in rows)
    return {
        "date_from": start,
        "date_to": end,
        "sources": len(rows),
        "total_l0": total_l0,
        "rows": rows,
    }


def format_scorecard_markdown(report: dict[str, Any], limit: int = 200) -> str:
    def fmt(v: Any) -> str:
        if v is None:
            return "-"
        if isinstance(v, list):
            return ", ".join(v) or "-"
        return str(v)

    lines = [
        f"# 数据源价值记分卡（{report['date_from']} ~ {report['date_to']}）",
        "",
        f"- 源数量：{report['sources']} | L0 总量：{report['total_l0']}",
        "- 口径：noise%=L1 噪声占比；linked%=非噪声中 direct_company/core_supply_chain 占比；"
        "struct%=确定性结构化事实占比；hit%=T+1 开盘缺口方向与事实极性一致率；T1超额%=相对基准盘中超额均值（描述统计，非交易信号）",
        "",
        "| 源 | L0 | 占比% | L1 | noise% | linked% | unexpected% | struct% | 主要类型 | L2 | 平均缺口% | hit% | T1超额% | 超额一致% |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|",
    ]
    total = max(report["total_l0"], 1)
    for r in report["rows"][:limit]:
        share = round(100.0 * r["l0"] / total, 1)
        lines.append(
            f"| `{r['source']}` | {r['l0']} | {share} | {r['l1']} | {fmt(r['noise_pct'])} | {fmt(r['linked_pct'])} | "
            f"{fmt(r['unexpected_pct'])} | {fmt(r['struct_pct'])} | {fmt(r['top_types'])} | {r['l2_n']} | "
            f"{fmt(r['avg_abs_gap_pct'])} | {fmt(r['hit_rate_pct'])} | {fmt(r.get('avg_excess_t1_pct'))} | "
            f"{fmt(r.get('excess_hit_rate_pct'))} |"
        )
    return "\n".join(lines) + "\n"


__all__ = ["SourceScore", "build_source_scorecard", "format_scorecard_markdown"]
