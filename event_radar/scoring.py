"""Read-only zero-recompute deterministic scoring replay, RankIC & empirical decay curve engine."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import mean, median
from typing import Any

from event_radar.config import load_toml, project_root
from event_radar.labeling import normalize_benchmark_key
from event_radar.magnitude import assess_event_magnitude
from event_radar.models import L0Event, L1Fact, L2ImpulseRecord
from event_radar.provenance import classify_source_tier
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
        "market",
        "pre_5d_bucket",
        "magnitude_tier",
        "source_tier",
    }
)


def _normalize_market_filter(raw: str | None) -> str | None:
    if not raw:
        return None
    low = str(raw).strip().lower()
    if low in ("a_share", "ashare", "cn", "a"):
        return "A_share"
    if low in ("us", "usa", "us_stock"):
        return "US"
    raise ValueError(f"Unsupported market filter {raw!r}; choose from 'A_share' or 'US'")


def _pre_5d_bucket(pre_5d: float | None) -> str:
    if pre_5d is None:
        return "unknown"
    if pre_5d < -3.0:
        return "oversold (<-3%)"
    if pre_5d < 3.0:
        return "flat (-3%~3%)"
    return "runup (>=3%)"


def _average_ranks(vals: list[float]) -> list[float]:
    """Compute average tie-aware ranks (1-indexed) in pure stdlib for Spearman RankIC."""
    n = len(vals)
    indexed = sorted(range(n), key=lambda i: vals[i])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and vals[indexed[j + 1]] == vals[indexed[i]]:
            j += 1
        avg_r = 0.5 * (i + j) + 1.0
        for k in range(i, j + 1):
            ranks[indexed[k]] = avg_r
        i = j + 1
    return ranks


def _pearson_corr(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 3 or n != len(ys):
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    dx = [x - mx for x in xs]
    dy = [y - my for y in ys]
    vx = sum(a * a for a in dx)
    vy = sum(b * b for b in dy)
    if vx <= 1e-12 or vy <= 1e-12:
        return None
    return sum(a * b for a, b in zip(dx, dy, strict=True)) / math.sqrt(vx * vy)


def compute_ic_stats(scores: list[float], returns: list[float]) -> dict[str, Any]:
    """Compute pure-stdlib Pearson IC, Spearman RankIC, and t-statistic."""
    n = len(scores)
    if n < 5 or n != len(returns):
        return {"n": n, "ic": None, "rank_ic": None, "t_stat": None}
    ic = _pearson_corr(scores, returns)
    rank_ic = _pearson_corr(_average_ranks(scores), _average_ranks(returns))
    t_stat: float | None = None
    if rank_ic is not None and abs(rank_ic) < 0.999999 and n > 2:
        t_stat = rank_ic * math.sqrt((n - 2) / max(1e-12, 1.0 - rank_ic * rank_ic))
    return {
        "n": n,
        "ic": None if ic is None else round(ic, 4),
        "rank_ic": None if rank_ic is None else round(rank_ic, 4),
        "t_stat": None if t_stat is None else round(t_stat, 2),
    }


def _resolve_excess_for_record(
    rec: L2ImpulseRecord,
    benchmark_key: str,
) -> dict[str, float]:
    """Resolve excess-return metrics for one L2 record under the requested benchmark (or its primary)."""
    if benchmark_key:
        if benchmark_key in rec.excess_by_benchmark:
            return rec.excess_by_benchmark[benchmark_key]
        if normalize_benchmark_key(rec.benchmark_symbol) == benchmark_key:
            out: dict[str, float] = {}
            if rec.excess_gap_pct is not None:
                out["gap"] = rec.excess_gap_pct
            if rec.excess_t1_intraday_pct is not None:
                out["t1_intraday"] = rec.excess_t1_intraday_pct
            if rec.excess_t1_close_pct is not None:
                out["t1_close"] = rec.excess_t1_close_pct
            if rec.excess_t3_pct is not None:
                out["t3"] = rec.excess_t3_pct
            if rec.excess_t5_pct is not None:
                out["t5"] = rec.excess_t5_pct
            if rec.pre_5d_excess_pct is not None:
                out["pre_5d"] = rec.pre_5d_excess_pct
            return out
        return {}

    primary_key = normalize_benchmark_key(rec.benchmark_symbol)
    out = dict(rec.excess_by_benchmark.get(primary_key, {})) if primary_key else {}
    if "gap" not in out and rec.excess_gap_pct is not None:
        out["gap"] = rec.excess_gap_pct
    if "t1_intraday" not in out and rec.excess_t1_intraday_pct is not None:
        out["t1_intraday"] = rec.excess_t1_intraday_pct
    if "t1_close" not in out and rec.excess_t1_close_pct is not None:
        out["t1_close"] = rec.excess_t1_close_pct
    if "t3" not in out and rec.excess_t3_pct is not None:
        out["t3"] = rec.excess_t3_pct
    if "t5" not in out and rec.excess_t5_pct is not None:
        out["t5"] = rec.excess_t5_pct
    if "pre_5d" not in out and rec.pre_5d_excess_pct is not None:
        out["pre_5d"] = rec.pre_5d_excess_pct
    return out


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
    # Excess-return & pre-event run-up metrics (None when legacy L2 rows lack benchmark/history)
    excess_sample_count: int = 0
    mean_excess_t1_pct: float | None = None
    excess_t1_win_rate_pct: float | None = None
    mean_excess_t1_close_pct: float | None = None
    mean_excess_t3_pct: float | None = None
    mean_excess_t5_pct: float | None = None
    mean_pre_5d_pct: float | None = None
    mean_pre_5d_excess_pct: float | None = None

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
            "excess_sample_count": self.excess_sample_count,
            "mean_excess_t1_pct": None if self.mean_excess_t1_pct is None else round(self.mean_excess_t1_pct, 3),
            "excess_t1_win_rate_pct": None
            if self.excess_t1_win_rate_pct is None
            else round(self.excess_t1_win_rate_pct, 2),
            "mean_excess_t1_close_pct": None
            if self.mean_excess_t1_close_pct is None
            else round(self.mean_excess_t1_close_pct, 3),
            "mean_excess_t3_pct": None if self.mean_excess_t3_pct is None else round(self.mean_excess_t3_pct, 3),
            "mean_excess_t5_pct": None if self.mean_excess_t5_pct is None else round(self.mean_excess_t5_pct, 3),
            "mean_pre_5d_pct": None if self.mean_pre_5d_pct is None else round(self.mean_pre_5d_pct, 3),
            "mean_pre_5d_excess_pct": None
            if self.mean_pre_5d_excess_pct is None
            else round(self.mean_pre_5d_excess_pct, 3),
        }


def score_fact(
    fact: L1Fact,
    sector: str,
    rules: dict[str, Any],
    *,
    source: str = "",
    title: str = "",
    snippet: str = "",
    pre_5d_ret_pct: float | None = None,
    magnitude_tier: str | None = None,
) -> float:
    """Compute deterministic rule score for an objective L1Fact without invoking any LLM."""
    weights = rules.get("weights", {})
    score = 0.0
    score += float(weights.get("event_type", {}).get(fact.event_type, 0))
    score += float(weights.get("a_share_link_level", {}).get(fact.a_share_link_level, 0))
    score += float(weights.get("origin_market", {}).get(fact.origin_market, 0))
    score += float(weights.get("fact_polarity", {}).get(fact.fact_polarity, 0))
    score += float(weights.get("confirmation_level", {}).get(fact.confirmation_level, 0))
    score += float(weights.get("impact_scope", {}).get(fact.impact_scope, 0))

    if source and weights.get("source_tier"):
        s_tier = classify_source_tier(source)
        score += float(weights["source_tier"].get(s_tier, 0))

    if weights.get("magnitude_tier"):
        m_tier = magnitude_tier or assess_event_magnitude(fact, title=title, snippet=snippet).tier
        score += float(weights["magnitude_tier"].get(m_tier, 0))

    bonuses = weights.get("bonuses", {})
    if fact.is_unexpected:
        score += float(bonuses.get("is_unexpected_true", 0))
    else:
        score += float(bonuses.get("is_unexpected_false", 0))
    if fact.key_numbers:
        score += float(bonuses.get("has_key_numbers", 0))
    if fact.model_version == "struct-v1":
        score += float(bonuses.get("is_structured_v1", 0))

    if sector:
        score += float(weights.get("sector_bonus", {}).get(sector, 0))

    # Strict PIT pre-5d crowding penalty / oversold odds bonus (uses ONLY pre-T1 5-day return)
    crowd_cfg = weights.get("pre_5d_crowding")
    if isinstance(crowd_cfg, dict) and crowd_cfg.get("enabled") and pre_5d_ret_pct is not None:
        runup_start = float(crowd_cfg.get("runup_start_pct", 5.0))
        pen_per = float(crowd_cfg.get("penalty_per_pct", 2.5))
        max_pen = float(crowd_cfg.get("max_penalty", 25.0))
        if pre_5d_ret_pct > runup_start and fact.fact_polarity != "negative":
            score -= min(max_pen, (pre_5d_ret_pct - runup_start) * pen_per)
        oversold_th = float(crowd_cfg.get("oversold_bonus_below_pct", -4.0))
        oversold_bonus = float(crowd_cfg.get("oversold_bonus", 8.0))
        if pre_5d_ret_pct < oversold_th and fact.fact_polarity == "positive":
            score += oversold_bonus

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
    benchmark: str | None = None,
    market_filter: str | None = None,
    max_pre_5d_pct: float | None = None,
) -> dict[str, Any]:
    """Zero-recompute, zero-LLM rule replay over historical L1 + L2 records with multi-benchmark excess & RankIC."""
    if group_by not in VALID_GROUP_BY:
        raise ValueError(f"Unsupported group_by={group_by!r}; choose from {sorted(VALID_GROUP_BY)}")

    norm_market = _normalize_market_filter(market_filter)
    norm_bm = normalize_benchmark_key(benchmark)

    rpath = rules_path or (project_root() / "rules" / "scoring_v1.toml")
    rules = load_toml(rpath)
    exclude_noise = bool(rules.get("exclude_noise", True))
    fade_gap_threshold = float(rules.get("fade_gap_threshold_pct", 2.0))

    # Load L0 (for source_tier and title/snippet magnitude assessment) & L1 facts
    l0_by_id: dict[str, L0Event] = {}
    need_l0 = (
        group_by in ("source_tier", "magnitude_tier")
        or bool((rules.get("weights") or {}).get("source_tier"))
        or bool((rules.get("weights") or {}).get("magnitude_tier"))
    )
    if need_l0:
        for ev in store.iter_l0(date_from=date_from, date_to=date_to):
            l0_by_id[ev.event_id] = ev

    l1_by_id: dict[str, L1Fact] = {}
    for fact in store.iter_l1(date_from=date_from, date_to=date_to):
        if model_version_filter and fact.model_version != model_version_filter:
            continue
        l1_by_id[fact.event_id] = fact

    # Load L2 records, preferring clean non-weekend dates + highest horizon + richest benchmark coverage
    best_l2: dict[tuple[str, str], L2ImpulseRecord] = {}
    for rec in store.iter_l2(date_from=date_from, date_to=date_to):
        if rec.has_weekend_t1():
            continue
        key = (rec.event_id, rec.target_symbol)
        existing = best_l2.get(key)
        if existing is None or rec.dedup_rank() > existing.dedup_rank():
            best_l2[key] = rec

    grouped: dict[str, list[tuple[float, L1Fact, L2ImpulseRecord, dict[str, float]]]] = defaultdict(list)
    total_matched = 0

    ic_t1_scores: list[float] = []
    ic_t1_rets: list[float] = []
    ic_gap_ex_scores: list[float] = []
    ic_gap_ex_rets: list[float] = []
    ic_t1_ex_scores: list[float] = []
    ic_t1_ex_rets: list[float] = []
    ic_t1_close_ex_scores: list[float] = []
    ic_t1_close_ex_rets: list[float] = []
    ic_t3_scores: list[float] = []
    ic_t3_rets: list[float] = []
    ic_t3_ex_scores: list[float] = []
    ic_t3_ex_rets: list[float] = []

    for rec in best_l2.values():
        fact = l1_by_id.get(rec.event_id)
        if fact is None:
            continue
        if exclude_noise and fact.is_noise:
            continue
        if sector_filter and rec.sector != sector_filter:
            continue
        rec_market = rec.market or "A_share"
        if norm_market and rec_market != norm_market:
            continue
        if max_pre_5d_pct is not None and (rec.pre_5d_ret_pct is None or rec.pre_5d_ret_pct > max_pre_5d_pct):
            continue

        ev = l0_by_id.get(rec.event_id)
        ev_source = ev.source if ev else ""
        ev_title = ev.title if ev else ""
        ev_snippet = ev.snippet if ev else ""
        mag_tier = (
            assess_event_magnitude(fact, title=ev_title, snippet=ev_snippet).tier
            if (group_by == "magnitude_tier" or bool((rules.get("weights") or {}).get("magnitude_tier")))
            else "normal"
        )

        sc = score_fact(
            fact,
            rec.sector,
            rules,
            source=ev_source,
            title=ev_title,
            snippet=ev_snippet,
            pre_5d_ret_pct=rec.pre_5d_ret_pct,
            magnitude_tier=mag_tier,
        )
        if min_score is not None and sc < min_score:
            continue

        ex = _resolve_excess_for_record(rec, norm_bm)

        ic_t1_scores.append(sc)
        ic_t1_rets.append(rec.open_to_close_t1_pct)
        if "gap" in ex:
            ic_gap_ex_scores.append(sc)
            ic_gap_ex_rets.append(ex["gap"])
        if "t1_intraday" in ex:
            ic_t1_ex_scores.append(sc)
            ic_t1_ex_rets.append(ex["t1_intraday"])
        if "t1_close" in ex:
            ic_t1_close_ex_scores.append(sc)
            ic_t1_close_ex_rets.append(ex["t1_close"])
        if rec.close_t3_pct is not None and not rec.has_weekend_t3():
            ic_t3_scores.append(sc)
            ic_t3_rets.append(rec.close_t3_pct)
        if "t3" in ex and not rec.has_weekend_t3():
            ic_t3_ex_scores.append(sc)
            ic_t3_ex_rets.append(ex["t3"])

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
        elif group_by == "market":
            gkey = rec_market
        elif group_by == "pre_5d_bucket":
            gkey = _pre_5d_bucket(rec.pre_5d_ret_pct)
        elif group_by == "magnitude_tier":
            gkey = mag_tier
        elif group_by == "source_tier":
            gkey = classify_source_tier(ev_source) if ev_source else "unknown"
        else:
            gkey = assign_score_bucket(sc, rules)

        grouped[gkey].append((sc, fact, rec, ex))
        total_matched += 1

    group_stats: list[ReplayGroupStats] = []
    for gkey in sorted(grouped.keys()):
        rows = grouped[gkey]
        gaps = [r.next_open_gap_pct for _, _, r, _ in rows]
        t1s = [r.open_to_close_t1_pct for _, _, r, _ in rows]
        t3s = [r.close_t3_pct for _, _, r, _ in rows if r.close_t3_pct is not None and not r.has_weekend_t3()]
        max3s = [
            r.max_impulse_3d_pct for _, _, r, _ in rows if r.max_impulse_3d_pct is not None and not r.has_weekend_t3()
        ]

        t1_win_rate = (sum(1 for x in t1s if x > 0) / len(t1s)) * 100.0
        t3_win_rate = None if not t3s else (sum(1 for x in t3s if x > 0) / len(t3s)) * 100.0

        high_opens = [r for _, _, r, _ in rows if r.next_open_gap_pct >= fade_gap_threshold]
        fade_rate: float | None = None
        if high_opens:
            fades = sum(1 for r in high_opens if r.open_to_close_t1_pct < 0)
            fade_rate = (fades / len(high_opens)) * 100.0

        ex_t1 = [ex["t1_intraday"] for _, _, _, ex in rows if "t1_intraday" in ex]
        ex_t1_close = [ex["t1_close"] for _, _, _, ex in rows if "t1_close" in ex]
        ex_t3 = [ex["t3"] for _, _, r, ex in rows if "t3" in ex and not r.has_weekend_t3()]
        ex_t5 = [ex["t5"] for _, _, r, ex in rows if "t5" in ex and not r.has_weekend_t5()]
        pre_5ds = [r.pre_5d_ret_pct for _, _, r, _ in rows if r.pre_5d_ret_pct is not None]
        pre_5d_ex = [ex["pre_5d"] for _, _, _, ex in rows if "pre_5d" in ex]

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
                excess_sample_count=len(ex_t1),
                mean_excess_t1_pct=None if not ex_t1 else mean(ex_t1),
                excess_t1_win_rate_pct=None if not ex_t1 else (sum(1 for x in ex_t1 if x > 0) / len(ex_t1)) * 100.0,
                mean_excess_t1_close_pct=None if not ex_t1_close else mean(ex_t1_close),
                mean_excess_t3_pct=None if not ex_t3 else mean(ex_t3),
                mean_excess_t5_pct=None if not ex_t5 else mean(ex_t5),
                mean_pre_5d_pct=None if not pre_5ds else mean(pre_5ds),
                mean_pre_5d_excess_pct=None if not pre_5d_ex else mean(pre_5d_ex),
            )
        )

    return {
        "rules_version": str(rules.get("version", rpath.stem)),
        "rules_path": str(rpath),
        "group_by": group_by,
        "sector_filter": sector_filter,
        "model_version_filter": model_version_filter,
        "benchmark": norm_bm or "primary(CSI300/US_SPY)",
        "market_filter": norm_market,
        "max_pre_5d_pct": max_pre_5d_pct,
        "fade_gap_threshold_pct": fade_gap_threshold,
        "total_samples": total_matched,
        "ic_summary": {
            "t1_raw": compute_ic_stats(ic_t1_scores, ic_t1_rets),
            "t1_gap_excess": compute_ic_stats(ic_gap_ex_scores, ic_gap_ex_rets),
            "t1_excess": compute_ic_stats(ic_t1_ex_scores, ic_t1_ex_rets),
            "t1_close_excess": compute_ic_stats(ic_t1_close_ex_scores, ic_t1_close_ex_rets),
            "t3_raw": compute_ic_stats(ic_t3_scores, ic_t3_rets),
            "t3_excess": compute_ic_stats(ic_t3_ex_scores, ic_t3_ex_rets),
        },
        "groups": [g.to_dict() for g in group_stats],
    }


def compute_empirical_decay_curves(
    store: JsonlArchiveStore,
    *,
    benchmark: str | None = None,
    market_filter: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    min_samples: int = 5,
) -> dict[str, Any]:
    """Estimate empirical directional impulse decay (T1 -> T3 -> T5) & suggested gamma per event_type.

    Signed directional excess return = (+1 if positive, -1 if negative) * excess_return (or raw if excess missing).
    Helps calibrate `rules/sentiment_v1.toml` [session_retention] gammas strictly from observed PIT L2 outcomes.
    """
    norm_market = _normalize_market_filter(market_filter)
    norm_bm = normalize_benchmark_key(benchmark)

    l1_by_id: dict[str, L1Fact] = {
        f.event_id: f for f in store.iter_l1(date_from=date_from, date_to=date_to) if not f.is_noise
    }
    best_l2: dict[tuple[str, str], L2ImpulseRecord] = {}
    for rec in store.iter_l2(date_from=date_from, date_to=date_to):
        if rec.has_weekend_t1():
            continue
        key = (rec.event_id, rec.target_symbol)
        existing = best_l2.get(key)
        if existing is None or rec.dedup_rank() > existing.dedup_rank():
            best_l2[key] = rec

    by_type: dict[str, list[dict[str, float | None]]] = defaultdict(list)
    for rec in best_l2.values():
        fact = l1_by_id.get(rec.event_id)
        if fact is None:
            continue
        pol = fact.fact_polarity
        if pol not in ("positive", "negative"):
            continue
        rec_market = rec.market or "A_share"
        if norm_market and rec_market != norm_market:
            continue
        sign = 1.0 if pol == "positive" else -1.0
        ex = _resolve_excess_for_record(rec, norm_bm)

        gap = ex.get("gap", rec.next_open_gap_pct)
        t1 = ex.get("t1_intraday", rec.open_to_close_t1_pct)
        t3 = None if rec.has_weekend_t3() else ex.get("t3", rec.close_t3_pct)
        t5 = None if rec.has_weekend_t5() else ex.get("t5", rec.close_t5_pct)
        by_type[fact.event_type].append(
            {
                "gap": sign * gap,
                "t1": sign * t1,
                "t3": None if t3 is None else sign * t3,
                "t5": None if t5 is None else sign * t5,
                "drift_1_to_3": None if t3 is None else sign * (t3 - t1),
                "drift_3_to_5": None if (t3 is None or t5 is None) else sign * (t5 - t3),
            }
        )

    rows_out: list[dict[str, Any]] = []
    for et in sorted(by_type.keys()):
        items = by_type[et]
        if len(items) < min_samples:
            continue
        gaps = [x["gap"] for x in items if x["gap"] is not None]
        t1s = [x["t1"] for x in items if x["t1"] is not None]
        t3s = [x["t3"] for x in items if x["t3"] is not None]
        t5s = [x["t5"] for x in items if x["t5"] is not None]
        d13 = [x["drift_1_to_3"] for x in items if x["drift_1_to_3"] is not None]
        d35 = [x["drift_3_to_5"] for x in items if x["drift_3_to_5"] is not None]

        m_gap = mean(gaps) if gaps else None
        m_t1 = mean(t1s) if t1s else None
        m_t3 = mean(t3s) if t3s else None
        m_t5 = mean(t5s) if t5s else None
        m_d13 = mean(d13) if d13 else None
        m_d35 = mean(d35) if d35 else None

        # Heuristic empirical retention suggestion based on post-T1 continuation vs fade
        suggested_gamma: float | None = None
        persistence_note = "样本待积累(缺T+3)"
        if m_t1 is not None and m_d13 is not None and len(d13) >= min_samples:
            if m_d13 > 0.15:
                suggested_gamma = 0.72 if (m_d35 is not None and m_d35 > 0.05) else 0.58
                persistence_note = "T+1后仍有正向延续，宜保留中长衰减"
            elif m_d13 >= -0.05:
                suggested_gamma = 0.45
                persistence_note = "T+1基本定价完毕，宜中等衰减"
            else:
                suggested_gamma = 0.25
                persistence_note = "T+1后均值回归/见光死明显，宜快速衰减"

        rows_out.append(
            {
                "event_type": et,
                "n_t1": len(t1s),
                "n_t3": len(t3s),
                "n_t5": len(t5s),
                "dir_gap_pct": None if m_gap is None else round(m_gap, 3),
                "dir_t1_pct": None if m_t1 is None else round(m_t1, 3),
                "dir_t3_pct": None if m_t3 is None else round(m_t3, 3),
                "dir_t5_pct": None if m_t5 is None else round(m_t5, 3),
                "drift_t1_to_t3_pct": None if m_d13 is None else round(m_d13, 3),
                "drift_t3_to_t5_pct": None if m_d35 is None else round(m_d35, 3),
                "suggested_gamma": suggested_gamma,
                "note": persistence_note,
            }
        )

    return {
        "benchmark": norm_bm or "primary(CSI300/US_SPY)",
        "market_filter": norm_market,
        "curves": rows_out,
    }


def format_decay_curve_markdown(curve_report: dict[str, Any]) -> str:
    """Format empirical directional decay curves as a concise Markdown table."""
    lines = [
        "# Empirical Directional Impulse Decay Curves (PIT L2)",
        "",
        f"- 基准: `{curve_report.get('benchmark')}` | 市场: `{curve_report.get('market_filter') or 'ALL'}`",
        "",
        "| 事件类型 | N(T1/T3/T5) | 同向跳空% | 同向T1% | 同向T3% | T1→T3延续% | T3→T5延续% | 建议γ | 实证特征 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in curve_report.get("curves", []):
        lines.append(
            f"| {r['event_type']} | {r['n_t1']}/{r['n_t3']}/{r['n_t5']} | "
            f"{_fmt(r['dir_gap_pct'])} | {_fmt(r['dir_t1_pct'])} | {_fmt(r['dir_t3_pct'])} | "
            f"{_fmt(r['drift_t1_to_t3_pct'])} | {_fmt(r['drift_t3_to_t5_pct'])} | "
            f"{_fmt(r['suggested_gamma'])} | {r['note']} |"
        )
    if not curve_report.get("curves"):
        lines.append("| (样本不足) | 0/0/0 | - | - | - | - | - | - | 等待更多 PIT L2 样本 |")
    return "\n".join(lines) + "\n"


def format_replay_markdown(report: dict[str, Any]) -> str:
    """Format score-replay output as a concise Markdown table including excess returns, RankIC & pre-5d run-up."""
    meta_parts = [
        f"分组维度: `{report['group_by']}`",
        f"总样本数: **{report['total_samples']}**",
        f"超额基准: `{report.get('benchmark') or 'primary'}`",
    ]
    if report.get("market_filter"):
        meta_parts.append(f"市场: `{report['market_filter']}`")
    if report.get("max_pre_5d_pct") is not None:
        meta_parts.append(f"事前5日上限: `<= {report['max_pre_5d_pct']}%`")
    meta_parts.append(f"高开见光死门槛: `gap >= {report['fade_gap_threshold_pct']}%`")

    ic_sum = report.get("ic_summary") or {}
    ic_bits: list[str] = []
    for label, key in (
        ("T1跳空超额", "t1_gap_excess"),
        ("T1盘中超额", "t1_excess"),
        ("T1收盘超额", "t1_close_excess"),
        ("T3超额", "t3_excess"),
        ("T1原始", "t1_raw"),
        ("T3原始", "t3_raw"),
    ):
        st = ic_sum.get(key) or {}
        if st.get("rank_ic") is not None:
            ic_bits.append(f"{label} RankIC=`{st['rank_ic']:+.4f}` (t={st['t_stat']:+.2f}, n={st['n']})")
    ic_line = f"- 因子预测力: {' | '.join(ic_bits)}" if ic_bits else ""

    lines = [
        f"# Event Radar Score Replay (`{report['rules_version']}`)",
        "",
        "- " + " | ".join(meta_parts),
    ]
    if ic_line:
        lines.append(ic_line)
    lines.extend(
        [
            "",
            "| 分组 | 样本数 | T1胜率% | T1均值% | T1超额% | T1超额胜率% | 高开均值% | T3均值% | T3超额% | 3日最大脉冲% | 事前5日% | 高开见光死率% |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for g in report["groups"]:
        lines.append(
            "| {group_key} | {sample_count} | {t1_win} | {mean_t1} | {ex_t1} | {ex_win} | {gap} | {mean_t3} | {ex_t3} | {max3} | {pre5} | {fade} |".format(
                group_key=g["group_key"],
                sample_count=g["sample_count"],
                t1_win=_fmt(g["t1_win_rate_pct"]),
                mean_t1=_fmt(g["mean_t1_pct"]),
                ex_t1=_fmt(g.get("mean_excess_t1_pct")),
                ex_win=_fmt(g.get("excess_t1_win_rate_pct")),
                gap=_fmt(g["mean_gap_pct"]),
                mean_t3=_fmt(g["mean_t3_pct"]),
                ex_t3=_fmt(g.get("mean_excess_t3_pct")),
                max3=_fmt(g["mean_max_3d_pct"]),
                pre5=_fmt(g.get("mean_pre_5d_pct")),
                fade=_fmt(g["high_open_fade_rate_pct"]),
            )
        )
    if not report["groups"]:
        lines.append("| (无匹配样本) | 0 | - | - | - | - | - | - | - | - | - | - |")
    return "\n".join(lines) + "\n"


def _fmt(val: float | None) -> str:
    return "-" if val is None else f"{val:.2f}"
