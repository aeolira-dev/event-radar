"""Strict Point-in-Time (PIT) daily quantitative factor panel exporter (sector & stock granularity).

Generates machine-ready cross-sectional & time-series factor panels directly consumable by external
quant backtest engines (CSV / JSONL / optional Parquet via pyarrow, zero mandatory third-party deps).

Strict PIT Cutoff Guarantees:
- ``cutoff="pre_open"`` (default): for trade_date D, ONLY events with ``captured_at < D 09:25:00+08:00``
  are visible -> directly tradable at D's open auction with zero lookahead.
- ``cutoff="post_close"``: for trade_date D, ONLY events with ``captured_at <= D 15:00:00+08:00``
  are visible -> tradable at next trading day's open.
- Trailing time-series Z-scores, own-baseline heat ratios, and pre-5d ETF returns strictly use
  history strictly prior to trade_date D.
"""

from __future__ import annotations

import csv
import json
import math
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from event_radar.config import SectorMap, normalize_ashare_code
from event_radar.magnitude import assess_event_magnitude
from event_radar.models import UTC_PLUS_8, L0Event, L1Fact, parse_iso_utc8
from event_radar.provenance import (
    is_non_financial_local_incident,
    is_non_market_entertainment_noise,
    is_routine_it_patch_or_recovery,
)
from event_radar.quotes import load_price_history_snapshot
from event_radar.sentiment import (
    MACRO_FALLBACK_SECTOR,
    _effective_polarity,
    _saturate_side_sum,
    compute_market_sentiment,
    compute_sector_heat_baselines,
    load_sentiment_rules,
)
from event_radar.sessions import (
    MARKET_CLOSE_TIME,
    OPEN_AUCTION_CUTOFF,
    effective_info_timestamp,
    elapsed_trading_sessions,
    iter_trading_days,
    publish_lag_hours,
    recommended_lookback_calendar_days,
)
from event_radar.storage import JsonlArchiveStore
from event_radar.supply_chain import analyze_supply_chain_context

_MAG_TIER_RANK = {"minor": 0, "normal": 1, "significant": 2, "blockbuster": 3}

SECTOR_FACTOR_COLUMNS: tuple[str, ...] = (
    "trade_date",
    "signal_cutoff",
    "sector",
    "etf_symbol",
    "sent_index",
    "sent_fast",
    "sent_med",
    "sent_slow",
    "sent_delta_1d",
    "sent_momentum",
    "sent_cs_z",
    "sent_cs_rank",
    "sent_ts_z",
    "heat_ratio",
    "bull_score",
    "bear_score",
    "net_score",
    "event_count",
    "fresh_count",
    "official_count",
    "unexpected_count",
    "blockbuster_count",
    "struct_flow_score",
    "struct_surprise_score",
    "risk_score",
    "priced_in_avg",
    "macro_sent_index",
    "pre_5d_etf_ret_pct",
)

STOCK_FACTOR_COLUMNS: tuple[str, ...] = (
    "trade_date",
    "signal_cutoff",
    "ts_code",
    "sector",
    "stock_sent_fast",
    "stock_sent_med",
    "stock_sent_slow",
    "stock_sent_delta_1d",
    "direct_event_score",
    "supply_chain_spillover",
    "struct_earnings_score",
    "struct_expectation_score",
    "struct_capital_score",
    "risk_veto_score",
    "has_official_risk",
    "max_magnitude_tier",
    "parent_sector_sent",
    "parent_sector_cs_z",
    "event_count",
    "fresh_count",
    "official_count",
)


def _cutoff_dt_for_trade_date(d: date, cutoff: str) -> datetime:
    if cutoff == "post_close":
        return datetime.combine(d, MARKET_CLOSE_TIME, tzinfo=UTC_PLUS_8)
    return datetime.combine(d, OPEN_AUCTION_CUTOFF, tzinfo=UTC_PLUS_8)


def _is_visible_before_cutoff(cap_dt: datetime, cutoff_dt: datetime, cutoff: str) -> bool:
    if cutoff == "post_close":
        return cap_dt <= cutoff_dt
    return cap_dt < cutoff_dt


def _pit_pre_5d_ret(bars: list[dict[str, Any]] | None, trade_date_str: str) -> float | None:
    """Strict PIT trailing 5-trading-day return using ONLY closes strictly before `trade_date_str`."""
    if not bars:
        return None
    prior_closes: list[float] = []
    for b in bars:
        d_s = str(b.get("d") or "")[:10]
        if len(d_s) == 10 and d_s < trade_date_str and b.get("c") is not None:
            try:
                c = float(b["c"])
                if c > 0:
                    prior_closes.append(c)
            except (TypeError, ValueError):
                continue
    if len(prior_closes) < 6:
        return None
    base = prior_closes[-6]
    last = prior_closes[-1]
    if base <= 0:
        return None
    return round((last / base - 1.0) * 100.0, 3)


def _signed_polarity(pol: str) -> float:
    if pol == "positive":
        return 1.0
    if pol == "negative":
        return -1.0
    return 0.0


def _compute_ts_zscore(val: float, history: list[float], *, min_obs: int = 3, floor_std: float = 8.0) -> float:
    """PIT time-series Z-score against strictly prior observations (with variance floor for cold start)."""
    if len(history) < min_obs:
        return 0.0
    mu = sum(history) / len(history)
    var = sum((x - mu) ** 2 for x in history) / len(history)
    sd = max(floor_std, math.sqrt(var))
    return round((val - mu) / sd, 3)


def _extract_stock_codes_from_fact(ev: L0Event, fact: L1Fact) -> list[str]:
    codes: list[str] = []
    seen: set[str] = set()
    for t in fact.linked_targets:
        s = str(t or "").strip().upper()
        if len(s) == 9 and s[:6].isdigit() and s.endswith((".SH", ".SZ", ".BJ")):
            if s not in seen:
                seen.add(s)
                codes.append(s)
        elif len(s) == 6 and s.isdigit():
            norm = normalize_ashare_code(s)
            if norm not in seen:
                seen.add(norm)
                codes.append(norm)
    return codes


def build_quant_factor_panels(
    store: JsonlArchiveStore,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    cutoff: str = "pre_open",
    rules_path: Path | None = None,
    sector_map: SectorMap | None = None,
    price_history: dict[str, list[dict[str, Any]]] | None = None,
    include_backfill: bool = True,
    ts_z_window: int = 20,
) -> dict[str, Any]:
    """Build strictly PIT daily sector & stock factor panels over [date_from, date_to]."""
    cutoff_norm = (cutoff or "pre_open").strip().lower()
    if cutoff_norm not in ("pre_open", "post_close"):
        raise ValueError(f"Unsupported cutoff={cutoff!r}; choose 'pre_open' or 'post_close'")

    smap = sector_map or SectorMap.load()
    rules = load_sentiment_rules(rules_path)
    fresh_cfg = rules.get("freshness") or {}
    ret_cfg = rules.get("session_retention") or {}
    decay_cfg = rules.get("decay") or {}
    mag_cfg = rules.get("magnitude_multiplier") or {}
    et_weights = rules.get("event_type_strength") or {}
    conf_mults = rules.get("confirmation_multiplier") or {}
    unexp_cfg = rules.get("unexpected_multiplier") or {}
    sat_cfg = rules.get("saturation") or {}

    max_lag_h = float(fresh_cfg.get("max_publish_lag_hours", 48.0))
    open_dig = float(decay_cfg.get("open_auction_digestion", 0.25))
    use_pub = bool(decay_cfg.get("use_published_anchor", True))
    pub_lag_w = max(0.0, min(1.0, float(decay_cfg.get("published_lag_weight", 0.45))))
    fast_hl = max(0.1, float(decay_cfg.get("fast_half_life_sessions", 0.5)))
    med_hl = max(0.5, float(decay_cfg.get("medium_half_life_sessions", 2.5)))
    slow_hl = max(1.0, float(decay_cfg.get("slow_half_life_sessions", 8.0)))
    min_eff_w = float(ret_cfg.get("min_effective_weight", 0.10))
    index_scale = float(sat_cfg.get("index_scale", 85.0))
    balance_scale = float(sat_cfg.get("balance_scale", 0.42))
    sector_slope = float(sat_cfg.get("sector_rank_slope", 0.16))

    gammas = [
        float(v)
        for k, v in ret_cfg.items()
        if k not in ("rumor_multiplier", "min_effective_weight") and isinstance(v, (int, float))
    ]
    lookback_days = max(
        int(fresh_cfg.get("rolling_lookback_days", 14)),
        recommended_lookback_calendar_days(max(gammas) if gammas else 0.75, min_eff_w),
        recommended_lookback_calendar_days(0.5 ** (1.0 / slow_hl), min_eff_w),
    )

    avail_dates = store.list_dates("l0")
    if not avail_dates:
        return {"sector_rows": [], "stock_rows": [], "trade_dates": [], "cutoff": cutoff_norm}

    start_d = date.fromisoformat(date_from) if date_from else date.fromisoformat(avail_dates[0])
    end_d = date.fromisoformat(date_to) if date_to else date.fromisoformat(avail_dates[-1])
    trade_dates = iter_trading_days(start_d, end_d, market="A_share")
    if not trade_dates:
        return {"sector_rows": [], "stock_rows": [], "trade_dates": [], "cutoff": cutoff_norm}

    # Load all needed L0 + L1 once (with extra lookback cushion for slow decay & heat baselines)
    scan_from = (start_d - timedelta(days=max(lookback_days + 5, 35))).isoformat()
    scan_to = end_d.isoformat()
    l0_list = [
        ev
        for ev in store.iter_l0(date_from=scan_from, date_to=scan_to)
        if include_backfill or not ev.source.startswith("backfill:")
    ]
    l1_map = {f.event_id: f for f in store.iter_l1(date_from=scan_from, date_to=scan_to)}

    # Pre-parse timestamps once for O(T * window) speed
    parsed_pairs: list[tuple[datetime, datetime, L0Event, L1Fact]] = []
    for ev in l0_list:
        fact = l1_map.get(ev.event_id)
        if fact is None or fact.is_noise:
            continue
        if max_lag_h > 0 and publish_lag_hours(ev) > max_lag_h:
            continue
        cap_dt = parse_iso_utc8(ev.captured_at)
        info_dt = effective_info_timestamp(ev, max_publish_lag_hours=max_lag_h) if use_pub else cap_dt
        parsed_pairs.append((cap_dt, info_dt, ev, fact))
    parsed_pairs.sort(key=lambda x: x[0])

    ph_map = price_history if price_history is not None else load_price_history_snapshot(store)
    sw_sectors = [s.name for s in smap.sectors if s.name != MACRO_FALLBACK_SECTOR]

    sector_rows_out: list[dict[str, Any]] = []
    stock_rows_out: list[dict[str, Any]] = []

    # Strictly PIT trailing state (updated AFTER computing each trade_date D)
    sec_sent_history: dict[str, list[float]] = defaultdict(list)
    prev_sec_sent: dict[str, float] = {}
    prev_stock_sent: dict[str, float] = {}

    for td in trade_dates:
        td_str = td.isoformat()
        cutoff_dt = _cutoff_dt_for_trade_date(td, cutoff_norm)
        win_start_dt = datetime.combine(td - timedelta(days=lookback_days), time(0, 0, 0), tzinfo=UTC_PLUS_8)
        base_start_dt = datetime.combine(td - timedelta(days=35), time(0, 0, 0), tzinfo=UTC_PLUS_8)

        # Strict PIT slice: ONLY events captured strictly before cutoff_dt
        win_items: list[tuple[datetime, datetime, L0Event, L1Fact]] = []
        heat_pairs: list[tuple[L0Event, L1Fact | None]] = []
        for cap_dt, info_dt, ev, fact in parsed_pairs:
            if not _is_visible_before_cutoff(cap_dt, cutoff_dt, cutoff_norm):
                break
            if cap_dt >= base_start_dt:
                heat_pairs.append((ev, fact))
            if cap_dt >= win_start_dt:
                win_items.append((cap_dt, info_dt, ev, fact))

        win_pairs = [(ev, fact) for _, _, ev, fact in win_items]
        snap = compute_market_sentiment(
            pairs=win_pairs,
            date_str=td_str,
            window="rolling",
            rules_path=rules_path,
            sector_map=smap,
            as_of_utc8=cutoff_dt,
            apply_decay=True,
            price_history=ph_map,
        )
        heat_info = compute_sector_heat_baselines(
            heat_pairs,
            target_date=td_str,
            sector_map=smap,
            min_prior_days=3,
            max_prior_days=30,
        )
        cn_heat = heat_info.get("cn") or {}

        row_by_sec = {r.sector: r for r in snap.sectors}
        macro_row = row_by_sec.get(MACRO_FALLBACK_SECTOR)
        macro_idx = round(macro_row.sentiment_index, 2) if macro_row else 0.0

        # Compute full 31-sector cross-sectional Z-score & rank (including 0-event sectors so panel is balanced!)
        all_sec_idx = {
            sec: (float(row_by_sec[sec].sentiment_index) if sec in row_by_sec else 0.0)
            for sec in sw_sectors
        }
        sec_vals = list(all_sec_idx.values())
        cs_mu = sum(sec_vals) / len(sec_vals) if sec_vals else 0.0
        cs_sd = math.sqrt(sum((v - cs_mu) ** 2 for v in sec_vals) / len(sec_vals)) if sec_vals else 0.0

        sec_cs_z_map: dict[str, float] = {}
        for sec in sw_sectors:
            v = all_sec_idx[sec]
            sec_cs_z_map[sec] = round((v - cs_mu) / cs_sd, 3) if cs_sd > 1e-6 else 0.0

        for sec in [*sw_sectors, MACRO_FALLBACK_SECTOR]:
            r = row_by_sec.get(sec)
            sec_def = smap.by_name.get(sec)
            etf_sym = sec_def.etf_symbol if (sec_def and sec_def.etf_symbol) else "-"
            s_idx = round(float(r.sentiment_index), 2) if r else 0.0
            s_fast = round(float(r.fast_index), 2) if r else 0.0
            s_slow = round(float(r.slow_index), 2) if r else 0.0

            # Medium-horizon index (half-life = med_hl) & decomposed sub-factors from sector contributions
            med_bull: list[float] = []
            med_bear: list[float] = []
            struct_flow = 0.0
            struct_surp = 0.0
            risk_sc = 0.0
            fresh_c = 0
            official_c = 0
            unexp_c = 0
            block_c = 0
            pi_vals: list[float] = []

            if r is not None:
                for c in r.events:
                    if c.is_fresh:
                        fresh_c += 1
                    if c.confirmation_level == "official":
                        official_c += 1
                    if c.is_unexpected:
                        unexp_c += 1
                    if c.magnitude_tier == "blockbuster":
                        block_c += 1
                    pi_vals.append(c.priced_in_factor)

                    w_med = 0.5 ** (c.trading_sessions_elapsed / med_hl)
                    base_b = c.bull_delta / max(1e-6, c.decay_factor)
                    base_r = c.bear_delta / max(1e-6, c.decay_factor)
                    if base_b > 0:
                        med_bull.append(base_b * w_med)
                    if base_r > 0:
                        med_bear.append(base_r * w_med)

                    signed = c.bull_delta - c.bear_delta
                    if c.event_type == "fund_flow":
                        struct_flow += signed
                    elif c.event_type in ("earnings_surprise", "expectation_shift"):
                        struct_surp += signed
                    if c.event_type == "risk_negative":
                        risk_sc += c.bear_delta

            mb = _saturate_side_sum(med_bull, sector_slope)
            mr = _saturate_side_sum(med_bear, sector_slope)
            s_med = round(100.0 * math.tanh((mb - mr) / max(1.0, index_scale + balance_scale * (mb + mr))), 2)

            delta_1d = round(s_idx - prev_sec_sent.get(sec, 0.0), 2) if sec in prev_sec_sent else 0.0
            ts_z = _compute_ts_zscore(s_idx, sec_sent_history[sec][-ts_z_window:])

            if sec == MACRO_FALLBACK_SECTOR:
                cs_z = 0.0
                cs_rank = 50.0
                pre5 = _pit_pre_5d_ret(ph_map.get("CSI300"), td_str)
            else:
                cs_z = sec_cs_z_map[sec]
                less = sum(1 for x in sec_vals if x < s_idx)
                eq = sum(1 for x in sec_vals if x == s_idx)
                cs_rank = round(((less + 0.5 * eq) / max(1, len(sec_vals))) * 100.0, 1)
                pre5 = _pit_pre_5d_ret(ph_map.get(f"ETF_{etf_sym}"), td_str) if etf_sym != "-" else None

            h_entry = cn_heat.get(sec) or {}
            heat_ratio = float(h_entry.get("ratio", 1.0)) if h_entry else 1.0

            sector_rows_out.append(
                {
                    "trade_date": td_str,
                    "signal_cutoff": cutoff_norm,
                    "sector": sec,
                    "etf_symbol": etf_sym,
                    "sent_index": s_idx,
                    "sent_fast": s_fast,
                    "sent_med": s_med,
                    "sent_slow": s_slow,
                    "sent_delta_1d": delta_1d,
                    "sent_momentum": round(s_fast - s_slow, 2),
                    "sent_cs_z": cs_z,
                    "sent_cs_rank": cs_rank,
                    "sent_ts_z": ts_z,
                    "heat_ratio": round(heat_ratio, 2),
                    "bull_score": round(r.bull_score, 2) if r else 0.0,
                    "bear_score": round(r.bear_score, 2) if r else 0.0,
                    "net_score": round(r.net_score, 2) if r else 0.0,
                    "event_count": r.total_count if r else 0,
                    "fresh_count": fresh_c,
                    "official_count": official_c,
                    "unexpected_count": unexp_c,
                    "blockbuster_count": block_c,
                    "struct_flow_score": round(struct_flow, 2),
                    "struct_surprise_score": round(struct_surp, 2),
                    "risk_score": round(risk_sc, 2),
                    "priced_in_avg": round(sum(pi_vals) / len(pi_vals), 3) if pi_vals else 1.0,
                    "macro_sent_index": macro_idx,
                    "pre_5d_etf_ret_pct": pre5,
                }
            )
            prev_sec_sent[sec] = s_idx
            sec_sent_history[sec].append(s_idx)

        # ---- Stock-level PIT factor aggregation (direct company = 1.0x full weight + supply-chain spillover) ----
        stock_acc: dict[str, dict[str, Any]] = {}
        for cap_dt, info_dt, ev, fact in win_items:
            blob = f"{ev.title} {fact.fact_summary} {ev.snippet}"
            if is_non_market_entertainment_noise(blob) or is_non_financial_local_incident(blob):
                continue
            if is_routine_it_patch_or_recovery(blob):
                continue

            post_cap = elapsed_trading_sessions(cap_dt, cutoff_dt, market="A_share", open_auction_digestion=open_dig)
            pre_cap = (
                elapsed_trading_sessions(info_dt, cap_dt, market="A_share", open_auction_digestion=open_dig)
                if (use_pub and info_dt < cap_dt and pub_lag_w > 0.0)
                else 0.0
            )
            tau = round(post_cap + pub_lag_w * pre_cap, 6)
            w_fast = 0.5 ** (tau / fast_hl)
            w_med = 0.5 ** (tau / med_hl)
            w_slow = 0.5 ** (tau / slow_hl)
            if w_slow < min_eff_w:
                continue

            direct_codes = _extract_stock_codes_from_fact(ev, fact)
            direct_set = set(direct_codes)
            sc_ctx = analyze_supply_chain_context(blob, is_unexpected=fact.is_unexpected, event_type=fact.event_type)
            spill_codes: list[str] = []
            spill_seen: set[str] = set()
            for raw_s in sc_ctx.inferred_stocks:
                tok = str(raw_s or "").strip().split()[0].upper() if str(raw_s or "").strip() else ""
                if not tok:
                    continue
                if len(tok) == 6 and tok.isdigit():
                    tok = normalize_ashare_code(tok)
                if len(tok) == 9 and tok[:6].isdigit() and tok.endswith((".SH", ".SZ", ".BJ")):
                    if tok not in direct_set and tok not in spill_seen:
                        spill_seen.add(tok)
                        spill_codes.append(tok)
            if not direct_codes and not spill_codes:
                continue

            pol = _effective_polarity(fact)
            sign = _signed_polarity(pol)
            base_w = float(et_weights.get(fact.event_type, 10.0))
            c_mul = float(conf_mults.get(fact.confirmation_level, 1.0))
            u_mul = float(
                unexp_cfg.get("unexpected_true", 1.22)
                if fact.is_unexpected
                else unexp_cfg.get("unexpected_false", 0.92)
            )
            mag = assess_event_magnitude(fact, title=ev.title, snippet=ev.snippet, tier_multipliers=mag_cfg or None)
            raw_strength = base_w * c_mul * u_mul * mag.multiplier

            def _get_stock_bucket(code: str, acc: dict[str, dict[str, Any]] = stock_acc) -> dict[str, Any]:
                b = acc.get(code)
                if b is None:
                    b = {
                        "sector": smap.lookup_stock_sector(code) or "",
                        "fast_signed": 0.0,
                        "med_signed": 0.0,
                        "slow_signed": 0.0,
                        "direct_score": 0.0,
                        "spillover": 0.0,
                        "struct_earn": 0.0,
                        "struct_exp": 0.0,
                        "struct_cap": 0.0,
                        "risk_veto": 0.0,
                        "has_official_risk": 0,
                        "max_mag": "minor",
                        "count": 0,
                        "fresh": 0,
                        "official": 0,
                    }
                    acc[code] = b
                return b

            for code in direct_codes:
                b = _get_stock_bucket(code)
                b["count"] += 1
                if tau < 0.05:
                    b["fresh"] += 1
                if fact.confirmation_level == "official":
                    b["official"] += 1
                if _MAG_TIER_RANK.get(mag.tier, 1) > _MAG_TIER_RANK.get(b["max_mag"], 0):
                    b["max_mag"] = mag.tier
                b["fast_signed"] += sign * raw_strength * w_fast
                b["med_signed"] += sign * raw_strength * w_med
                b["slow_signed"] += sign * raw_strength * w_slow
                b["direct_score"] += sign * raw_strength * w_med
                if fact.event_type == "earnings_surprise":
                    b["struct_earn"] += sign * raw_strength * w_med
                elif fact.event_type == "expectation_shift":
                    b["struct_exp"] += sign * raw_strength * w_med
                elif fact.event_type == "capital_action":
                    b["struct_cap"] += sign * raw_strength * w_med
                if fact.event_type == "risk_negative" or (pol == "negative" and fact.event_type == "earnings_surprise"):
                    b["risk_veto"] += raw_strength * w_med
                    if fact.confirmation_level == "official" and fact.event_type == "risk_negative":
                        b["has_official_risk"] = 1

            for code in spill_codes:
                b = _get_stock_bucket(code)
                spill_w = raw_strength * 0.45 * sc_ctx.shock_severity_mult
                b["count"] += 1
                if tau < 0.05:
                    b["fresh"] += 1
                if _MAG_TIER_RANK.get(mag.tier, 1) > _MAG_TIER_RANK.get(b["max_mag"], 0):
                    b["max_mag"] = mag.tier
                b["fast_signed"] += sign * spill_w * w_fast
                b["med_signed"] += sign * spill_w * w_med
                b["slow_signed"] += sign * spill_w * w_slow
                b["spillover"] += sign * spill_w * w_med

        for code in sorted(stock_acc.keys()):
            b = stock_acc[code]
            sf = round(100.0 * math.tanh(b["fast_signed"] / 65.0), 2)
            sm = round(100.0 * math.tanh(b["med_signed"] / 65.0), 2)
            ss = round(100.0 * math.tanh(b["slow_signed"] / 65.0), 2)
            sd_1d = round(sm - prev_stock_sent.get(code, 0.0), 2) if code in prev_stock_sent else 0.0
            p_sec = b["sector"]
            stock_rows_out.append(
                {
                    "trade_date": td_str,
                    "signal_cutoff": cutoff_norm,
                    "ts_code": code,
                    "sector": p_sec,
                    "stock_sent_fast": sf,
                    "stock_sent_med": sm,
                    "stock_sent_slow": ss,
                    "stock_sent_delta_1d": sd_1d,
                    "direct_event_score": round(b["direct_score"], 2),
                    "supply_chain_spillover": round(b["spillover"], 2),
                    "struct_earnings_score": round(b["struct_earn"], 2),
                    "struct_expectation_score": round(b["struct_exp"], 2),
                    "struct_capital_score": round(b["struct_cap"], 2),
                    "risk_veto_score": round(b["risk_veto"], 2),
                    "has_official_risk": b["has_official_risk"],
                    "max_magnitude_tier": b["max_mag"],
                    "parent_sector_sent": round(all_sec_idx.get(p_sec, 0.0), 2) if p_sec else 0.0,
                    "parent_sector_cs_z": sec_cs_z_map.get(p_sec, 0.0) if p_sec else 0.0,
                    "event_count": b["count"],
                    "fresh_count": b["fresh"],
                    "official_count": b["official"],
                }
            )
            prev_stock_sent[code] = sm

    return {
        "cutoff": cutoff_norm,
        "trade_dates": [d.isoformat() for d in trade_dates],
        "sector_rows": sector_rows_out,
        "stock_rows": stock_rows_out,
    }


def write_factor_table(
    rows: list[dict[str, Any]],
    columns: tuple[str, ...],
    out_path: Path,
    *,
    fmt: str = "csv",
) -> Path:
    """Write a factor panel to CSV, JSONL, or optional Parquet (via pyarrow when installed)."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    f_norm = (fmt or out_path.suffix.lstrip(".") or "csv").strip().lower()

    if f_norm == "jsonl":
        with out_path.open("w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return out_path

    if f_norm == "parquet":
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError as exc:
            raise RuntimeError("Parquet export requires optional 'pyarrow' package; use --format csv or jsonl") from exc
        cols_dict = {col: [r.get(col) for r in rows] for col in columns}
        table = pa.table(cols_dict)
        pq.write_table(table, out_path)
        return out_path

    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(columns), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({c: ("" if row.get(c) is None else row.get(c)) for c in columns})
    return out_path
