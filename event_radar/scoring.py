"""Read-only zero-recompute deterministic scoring replay over frozen L1 + L2 JSONL archives."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import mean, median
from typing import Any

from event_radar.config import load_toml, project_root
from event_radar.models import L1Fact, L2ImpulseRecord
from event_radar.storage import JsonlArchiveStore

VALID_GROUP_BY = frozenset(
    {
        "event_type",
        "a_share_link_level",
        "sector",
        "origin_market",
        "score_bucket",
        "fact_polarity",
        "confirmation_level",
        "impact_scope",
    }
)


@dataclass(slots=True)
class ReplayGroupStats:
    group_key: str
    sample_count: int
    t1_win_rate_pct: float
    t3_win_rate_pct: float | None
    mean_gap_pct: float
    mean_t1_pct: float
    median_t1_pct: float
    mean_t3_pct: float | None
    median_t3_pct: float | None
    mean_max_3d_pct: float | None
    high_open_count: int
    high_open_fade_rate_pct: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_key": self.group_key,
            "sample_count": self.sample_count,
            "t1_win_rate_pct": round(self.t1_win_rate_pct, 2),
            "t3_win_rate_pct": None if self.t3_win_rate_pct is None else round(self.t3_win_rate_pct, 2),
            "mean_gap_pct": round(self.mean_gap_pct, 3),
            "mean_t1_pct": round(self.mean_t1_pct, 3),
            "median_t1_pct": round(self.median_t1_pct, 3),
            "mean_t3_pct": None if self.mean_t3_pct is None else round(self.mean_t3_pct, 3),
            "median_t3_pct": None if self.median_t3_pct is None else round(self.median_t3_pct, 3),
            "mean_max_3d_pct": None if self.mean_max_3d_pct is None else round(self.mean_max_3d_pct, 3),
            "high_open_count": self.high_open_count,
            "high_open_fade_rate_pct": None
            if self.high_open_fade_rate_pct is None
            else round(self.high_open_fade_rate_pct, 2),
        }


def score_fact(fact: L1Fact, sector: str, rules: dict[str, Any]) -> float:
    """Compute deterministic rule score for an objective L1Fact without invoking any LLM."""
    weights = rules.get("weights", {})
    score = 0.0
    score += float(weights.get("event_type", {}).get(fact.event_type, 0))
    score += float(weights.get("a_share_link_level", {}).get(fact.a_share_link_level, 0))
    score += float(weights.get("origin_market", {}).get(fact.origin_market, 0))
    score += float(weights.get("fact_polarity", {}).get(fact.fact_polarity, 0))
    score += float(weights.get("confirmation_level", {}).get(fact.confirmation_level, 0))

    bonuses = weights.get("bonuses", {})
    if fact.is_unexpected:
        score += float(bonuses.get("is_unexpected_true", 0))
    else:
        score += float(bonuses.get("is_unexpected_false", 0))
    if fact.key_numbers:
        score += float(bonuses.get("has_key_numbers", 0))

    if sector:
        score += float(weights.get("sector_bonus", {}).get(sector, 0))
    return score


def assign_score_bucket(score: float, rules: dict[str, Any]) -> str:
    for bucket in rules.get("score_buckets", []):
        low = float(bucket.get("min", -1e9))
        high = float(bucket.get("max", 1e9))
        if low <= score < high:
            return str(bucket["name"])
    return "unbucketed"


def run_score_replay(
    store: JsonlArchiveStore,
    rules_path: Path | None = None,
    group_by: str = "event_type",
    sector_filter: str | None = None,
    model_version_filter: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    min_score: float | None = None,
) -> dict[str, Any]:
    """Zero-recompute, zero-LLM rule replay over historical L1 + L2 records."""
    if group_by not in VALID_GROUP_BY:
        raise ValueError(f"Unsupported group_by={group_by!r}; choose from {sorted(VALID_GROUP_BY)}")

    rpath = rules_path or (project_root() / "rules" / "scoring_v1.toml")
    rules = load_toml(rpath)
    exclude_noise = bool(rules.get("exclude_noise", True))
    fade_gap_threshold = float(rules.get("fade_gap_threshold_pct", 2.0))

    # Load L1 facts (optionally filtered by model_version)
    l1_by_id: dict[str, L1Fact] = {}
    for fact in store.iter_l1(date_from=date_from, date_to=date_to):
        if model_version_filter and fact.model_version != model_version_filter:
            continue
        l1_by_id[fact.event_id] = fact

    # Load L2 records, keeping highest completed horizon_days per (event_id, target_symbol)
    # and excluding legacy synthetic weekend t1_date rows
    from datetime import date as _date

    best_l2: dict[tuple[str, str], L2ImpulseRecord] = {}
    for rec in store.iter_l2(date_from=date_from, date_to=date_to):
        try:
            if _date.fromisoformat(str(rec.t1_date)[:10]).weekday() >= 5:
                continue
        except ValueError:
            continue
        key = (rec.event_id, rec.target_symbol)
        existing = best_l2.get(key)
        if existing is None or rec.horizon_days > existing.horizon_days:
            best_l2[key] = rec

    grouped: dict[str, list[tuple[float, L1Fact, L2ImpulseRecord]]] = defaultdict(list)
    total_matched = 0

    for rec in best_l2.values():
        fact = l1_by_id.get(rec.event_id)
        if fact is None:
            continue
        if exclude_noise and fact.is_noise:
            continue
        if sector_filter and rec.sector != sector_filter:
            continue

        sc = score_fact(fact, rec.sector, rules)
        if min_score is not None and sc < min_score:
            continue

        if group_by == "event_type":
            gkey = fact.event_type
        elif group_by == "a_share_link_level":
            gkey = fact.a_share_link_level
        elif group_by == "sector":
            gkey = rec.sector or "(direct_stock)"
        elif group_by == "origin_market":
            gkey = fact.origin_market
        elif group_by == "fact_polarity":
            gkey = fact.fact_polarity
        elif group_by == "confirmation_level":
            gkey = fact.confirmation_level
        elif group_by == "impact_scope":
            gkey = fact.impact_scope
        else:
            gkey = assign_score_bucket(sc, rules)

        grouped[gkey].append((sc, fact, rec))
        total_matched += 1

    group_stats: list[ReplayGroupStats] = []
    for gkey in sorted(grouped.keys()):
        rows = grouped[gkey]
        gaps = [r.next_open_gap_pct for _, _, r in rows]
        t1s = [r.open_to_close_t1_pct for _, _, r in rows]
        t3s = [r.close_t3_pct for _, _, r in rows if r.close_t3_pct is not None]
        max3s = [r.max_impulse_3d_pct for _, _, r in rows if r.max_impulse_3d_pct is not None]

        t1_win_rate = (sum(1 for x in t1s if x > 0) / len(t1s)) * 100.0
        t3_win_rate = None if not t3s else (sum(1 for x in t3s if x > 0) / len(t3s)) * 100.0

        high_opens = [r for _, _, r in rows if r.next_open_gap_pct >= fade_gap_threshold]
        fade_rate: float | None = None
        if high_opens:
            fades = sum(1 for r in high_opens if r.open_to_close_t1_pct < 0)
            fade_rate = (fades / len(high_opens)) * 100.0

        group_stats.append(
            ReplayGroupStats(
                group_key=gkey,
                sample_count=len(rows),
                t1_win_rate_pct=t1_win_rate,
                t3_win_rate_pct=t3_win_rate,
                mean_gap_pct=mean(gaps),
                mean_t1_pct=mean(t1s),
                median_t1_pct=median(t1s),
                mean_t3_pct=None if not t3s else mean(t3s),
                median_t3_pct=None if not t3s else median(t3s),
                mean_max_3d_pct=None if not max3s else mean(max3s),
                high_open_count=len(high_opens),
                high_open_fade_rate_pct=fade_rate,
            )
        )

    return {
        "rules_version": str(rules.get("version", rpath.stem)),
        "rules_path": str(rpath),
        "group_by": group_by,
        "sector_filter": sector_filter,
        "model_version_filter": model_version_filter,
        "fade_gap_threshold_pct": fade_gap_threshold,
        "total_samples": total_matched,
        "groups": [g.to_dict() for g in group_stats],
    }


def format_replay_markdown(report: dict[str, Any]) -> str:
    """Format score-replay output as a concise Markdown table."""
    lines = [
        f"# Event Radar Score Replay (`{report['rules_version']}`)",
        "",
        f"- 分组维度: `{report['group_by']}` | 总样本数: **{report['total_samples']}** | 高开见光死门槛: `gap >= {report['fade_gap_threshold_pct']}%`",
        "",
        "| 分组 | 样本数 | T1胜率% | T1均值% | T1中位数% | 高开均值% | T3均值% | T3中位数% | 3日最大脉冲% | 高开见光死率% |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for g in report["groups"]:
        lines.append(
            "| {group_key} | {sample_count} | {t1_win} | {mean_t1} | {med_t1} | {gap} | {mean_t3} | {med_t3} | {max3} | {fade} |".format(
                group_key=g["group_key"],
                sample_count=g["sample_count"],
                t1_win=_fmt(g["t1_win_rate_pct"]),
                mean_t1=_fmt(g["mean_t1_pct"]),
                med_t1=_fmt(g["median_t1_pct"]),
                gap=_fmt(g["mean_gap_pct"]),
                mean_t3=_fmt(g["mean_t3_pct"]),
                med_t3=_fmt(g["median_t3_pct"]),
                max3=_fmt(g["mean_max_3d_pct"]),
                fade=_fmt(g["high_open_fade_rate_pct"]),
            )
        )
    if not report["groups"]:
        lines.append("| (无匹配样本) | 0 | - | - | - | - | - | - | - | - |")
    return "\n".join(lines) + "\n"


def _fmt(val: float | None) -> str:
    return "-" if val is None else f"{val:.2f}"
