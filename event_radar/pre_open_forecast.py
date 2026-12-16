"""Strict Point-in-Time (PIT) Pre-Open Broad-Market & Industry Forecast Engine.

Provides an empirically calibrated, 100% deterministic, zero-LLM-subjective-scoring pre-open
forecast for A-share broad indices (CSI300 / SHCOMP / CYB / CSI1000 / STAR50), market style
(Large-Cap Value vs Small/Growth), 7 macro super-sectors, and all 31 Shenwan L1 industries.

Core Guarantees (aligned with AGENTS.md):
1. Zero mandatory third-party dependencies: pure Python 3.11+ standard library.
2. Strict Point-in-Time (zero look-ahead):
   - Predicting A-share trading day ``T`` ONLY uses historical bars with ``bar_date < T``
     (e.g. US regular session closed on ``T-1`` evening / ``T 04:00~05:00 CST`` and A-share
     closes up to ``T-1 15:00 CST``) and L0/L1 events with ``captured_at < T 09:25:00+08:00``.
   - Expanding standardized Ridge weights, residual standard deviations, and high-confidence
     magnitude cutoffs are all estimated strictly on days prior to ``T``.
3. Honest Walk-Forward Out-of-Sample (OOS) Validation & Closed-Loop Ledger:
   - Embeds live-computed 100+ day Walk-Forward OOS accuracy (broad-market hit rate vs base
     rate, intraday path detector hit rate, and sector Top-vs-Bottom excess spread / RankIC).
   - Supports freezing daily pre-open forecasts into append-only ``views/forecast_history.jsonl``
     and automatically grading past frozen forecasts once trading days close.
"""

from __future__ import annotations

import bisect
import json
import math
import tomllib
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from event_radar.config import SectorMap, project_root
from event_radar.macro_rotation import load_macro_rotation_rules
from event_radar.models import UTC_PLUS_8, L0Event, L1Fact, now_utc8, now_utc8_iso
from event_radar.quotes import (
    _is_cloned_ohlc_bar,
    load_macro_quotes_snapshot,
    load_price_history_snapshot,
    merge_live_quotes_into_history,
)
from event_radar.sentiment import (
    MACRO_FALLBACK_SECTOR,
    MarketSentimentSnapshot,
    compute_market_sentiment,
    load_sentiment_rules,
)
from event_radar.sessions import (
    OPEN_AUCTION_CUTOFF,
    build_session_window_spec,
    filter_pairs_for_window,
    get_market_calendar,
    next_trading_day,
    resolve_continuous_lookback_days,
)
from event_radar.storage import JsonlArchiveStore

DEFAULT_FORECAST_RULES = project_root() / "rules" / "pre_open_forecast_v1.toml"
FORECAST_SCHEMA_VERSION = "pre_open_forecast.v1"

_MARKET_FACTOR_META: tuple[tuple[str, str, str], ...] = (
    ("china_overnight", "中概/海外A股隔夜盘中", "美股时段海外中国ETF(ASHR+FXI)盘中纯增量"),
    ("us_tech_growth", "美股科技芯片隔夜", "费半SMH与纳指QQQ隔夜表现"),
    ("us_rates", "10Y美债利率变动", "全球无风险利率变动（上行偏压制估值）"),
    ("fx_dollar", "美元与离岸汇率", "美元指数DXY与离岸人民币变动（走强偏压制外资）"),
    ("cn_bond", "中国十年国债", "前一交易日国内债市与流动性冷暖"),
    ("cn_mom_1d", "A股前日涨跌", "沪深300前一交易日短线惯性/回吐"),
    ("cn_mom_5d", "A股近5日位置", "沪深300近5日累涨透支或超跌修复"),
)

_SECTOR_FACTOR_META: tuple[tuple[str, str], ...] = (
    ("us_tech_semi", "美股半导体/科技(SMH+XLK)"),
    ("us_broad", "标普500大盘(SPX)"),
    ("china_overnight", "海外中国隔夜(ASHR+FXI盘中)"),
    ("us_rates", "10Y美债利率"),
    ("fx_dollar", "美元/离岸人民币"),
    ("gold", "国际黄金(XAU)"),
    ("crude_oil", "布伦特原油(BRENT)"),
    ("copper", "国际伦铜(LME_CU)"),
)

_STYLE_PLAIN: dict[str, str] = {
    "offensive": "进攻成长",
    "cyclical": "周期资源",
    "defensive": "稳健防御",
}


def load_pre_open_forecast_rules(path: Path | None = None) -> dict[str, Any]:
    target = path or DEFAULT_FORECAST_RULES
    with target.open("rb") as fh:
        return tomllib.load(fh)


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


def _normal_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _dedupe_cloned_bars(raw_bars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop stale trailing cloned bars (e.g. legacy US pre-open duplicate dates) without mutating source."""
    cleaned: list[dict[str, Any]] = []
    for row in sorted((b for b in raw_bars if isinstance(b, dict) and b.get("d")), key=lambda x: str(x["d"])):
        if cleaned and _is_cloned_ohlc_bar(cleaned[-1], row):
            continue
        cleaned.append(row)
    return cleaned


def _prepare_price_series(
    price_history: dict[str, list[dict[str, Any]]],
    *,
    live_quotes: dict[str, dict[str, Any]] | None = None,
    strict_before_date: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Build clean daily return tables (gap, o2c, c2c, r5, fwd3) with strict PIT filtering."""
    merged: dict[str, list[dict[str, Any]]] = {}
    for k, v in (price_history or {}).items():
        if not isinstance(v, list) or not v:
            continue
        deduped = _dedupe_cloned_bars(v)
        if strict_before_date:
            deduped = [b for b in deduped if str(b.get("d") or "")[:10] < strict_before_date]
        if deduped:
            merged[k] = deduped
    if live_quotes:
        # Only merge live quotes whose authoritative trade_date is strictly < strict_before_date (when specified)
        filtered_live: dict[str, dict[str, Any]] = {}
        for k, q in live_quotes.items():
            if not isinstance(q, dict):
                continue
            td = str(q.get("trade_date") or "").strip()[:10]
            if strict_before_date and (not td or td >= strict_before_date):
                continue
            filtered_live[k] = q
        if filtered_live:
            merged = merge_live_quotes_into_history(merged, filtered_live, max_days=240)
            merged = {
                k: [
                    b
                    for b in _dedupe_cloned_bars(v)
                    if not strict_before_date or str(b.get("d") or "")[:10] < strict_before_date
                ]
                for k, v in merged.items()
            }

    out: dict[str, dict[str, Any]] = {}
    for k, bars in merged.items():
        by_d: dict[str, dict[str, Any]] = {}
        ds: list[str] = []
        for b in bars:
            d_s = str(b.get("d") or "")[:10]
            if len(d_s) != 10:
                continue
            try:
                c = float(b["c"])
                o = float(b.get("o", c))
                h = float(b.get("h", max(o, c)))
                lo = float(b.get("l", min(o, c)))
            except (TypeError, ValueError, KeyError):
                continue
            if c <= 0 or o <= 0:
                continue
            by_d[d_s] = {"d": d_s, "o": o, "h": h, "l": lo, "c": c}
            ds.append(d_s)
        c2c: dict[str, float] = {}
        gap: dict[str, float] = {}
        o2c: dict[str, float] = {}
        r5: dict[str, float] = {}
        pos60: dict[str, float] = {}
        fwd3: dict[str, float] = {}
        fwd3_end: dict[str, str] = {}
        for i, d_s in enumerate(ds):
            cur = by_d[d_s]
            if i >= 1:
                pc = by_d[ds[i - 1]]["c"]
                if pc > 0:
                    c2c[d_s] = (cur["c"] / pc - 1.0) * 100.0
                    gap[d_s] = (cur["o"] / pc - 1.0) * 100.0
                    o2c[d_s] = (cur["c"] / cur["o"] - 1.0) * 100.0
            if i >= 5:
                c5 = by_d[ds[i - 5]]["c"]
                if c5 > 0:
                    r5[d_s] = (cur["c"] / c5 - 1.0) * 100.0
            if i >= 15:
                win = [by_d[ds[j]]["c"] for j in range(max(0, i - 59), i + 1)]
                lo_v, hi_v = min(win), max(win)
                pos60[d_s] = ((cur["c"] - lo_v) / (hi_v - lo_v) * 100.0) if hi_v > lo_v else 50.0
            if i >= 1 and i + 2 < len(ds):
                pc = by_d[ds[i - 1]]["c"]
                if pc > 0:
                    fwd3[d_s] = (by_d[ds[i + 2]]["c"] / pc - 1.0) * 100.0
                    fwd3_end[d_s] = ds[i + 2]
        out[k] = {
            "ds": ds,
            "by_d": by_d,
            "c2c": c2c,
            "gap": gap,
            "o2c": o2c,
            "r5": r5,
            "pos60": pos60,
            "fwd3": fwd3,
            "fwd3_end": fwd3_end,
        }
    return out


def _latest_date_before(prepared: dict[str, dict[str, Any]], key: str, target_d: str) -> str | None:
    entry = prepared.get(key)
    if not entry:
        return None
    ds: list[str] = entry["ds"]
    idx = bisect.bisect_left(ds, target_d) - 1
    return ds[idx] if idx >= 0 else None


def resolve_forecast_target_date(
    *,
    target_date: str | None = None,
    as_of_utc8: datetime | None = None,
) -> tuple[str, str, str]:
    """Resolve target A-share trading date and session status for pre-open forecasting.

    Returns ``(target_trade_date, session_phase, session_badge_zh)``.
    - Before 09:30 CST on a trading day: targets today (``pre_open_live``).
    - During 09:30~15:05 CST on a trading day: still targets today using strictly ``< today``
      pre-open inputs (``intraday_tracking``, zero look-ahead self-leakage).
    - After 15:05 CST or on weekends/holidays: targets the next A-share trading day
      (``next_session_preview``).
    """
    now_dt = as_of_utc8 or now_utc8()
    cal = get_market_calendar("A_share")

    if target_date:
        td = date.fromisoformat(str(target_date).strip()[:10])
        if td == now_dt.date():
            if now_dt.time() < time(9, 30):
                return td.isoformat(), "pre_open_live", "🌅 今日开盘前定稿（09:25 严格 PIT）"
            if now_dt.time() <= time(15, 5):
                return td.isoformat(), "intraday_tracking", "☀️ 今日盘前定稿（盘中对照验证，严守开盘前数据）"
            return td.isoformat(), "post_close_audit", "🌇 当日盘前预测回溯（已收盘可对照验证）"
        if td < now_dt.date():
            return td.isoformat(), "historical_replay", "📚 历史盘前严格 PIT 回放"
        return td.isoformat(), "next_session_preview", "🌙 下一交易日盘前前瞻（待次日 08:30 美股定稿刷新）"

    today = now_dt.date()
    if cal.is_trading_day(today):
        if now_dt.time() < time(9, 30):
            return today.isoformat(), "pre_open_live", "🌅 今日开盘前定稿（09:25 严格 PIT）"
        if now_dt.time() <= time(15, 5):
            return today.isoformat(), "intraday_tracking", "☀️ 今日盘前定稿（盘中对照验证，严守开盘前数据）"
        nxt = next_trading_day(today, market="A_share")
        return nxt.isoformat(), "next_session_preview", "🌙 下一交易日盘前前瞻（待明早 08:30 美股收盘后定稿）"

    nxt = next_trading_day(today, market="A_share")
    return nxt.isoformat(), "next_session_preview", "🗓️ 休市前瞻 · 下一交易日盘前初稿（待开盘前 08:30 刷新）"


# ============================================================================
# Pure-Stdlib Exact Expanding Standardized Ridge (O(T * p^2))
# ============================================================================


def _invert_matrix(A: list[list[float]]) -> list[list[float]] | None:
    """Gauss-Jordan inverse of a small positive-definite symmetric p x p matrix (p <= 12)."""
    n = len(A)
    if n == 0:
        return []
    M = [row[:] + [1.0 if i == j else 0.0 for j in range(n)] for i, row in enumerate(A)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            return None
        M[col], M[piv] = M[piv], M[col]
        div = M[col][col]
        row_c = M[col]
        for j in range(col, 2 * n):
            row_c[j] /= div
        for r in range(n):
            if r != col:
                fac = M[r][col]
                if fac != 0.0:
                    row_r = M[r]
                    for j in range(col, 2 * n):
                        row_r[j] -= fac * row_c[j]
    return [row[n:] for row in M]


def _solve_linear(A: list[list[float]], b: list[float]) -> list[float]:
    inv = _invert_matrix(A)
    if inv is None:
        return [0.0] * len(b)
    return [sum(inv[i][j] * b[j] for j in range(len(b))) for i in range(len(b))]


def _prepare_ridge_x_system(
    n: int,
    sx: list[float],
    sxx: list[list[float]],
    lam: float,
) -> tuple[list[float], list[float], list[list[float]] | None]:
    p = len(sx)
    inv_n = 1.0 / max(1, n)
    mx = [v * inv_n for v in sx]
    sd: list[float] = []
    for j in range(p):
        var = max(0.0, sxx[j][j] * inv_n - mx[j] * mx[j])
        sd.append(math.sqrt(var) if var > 1e-10 else 1.0)
    XtX = [
        [
            (sxx[a][b] - n * mx[a] * mx[b]) / (sd[a] * sd[b]) + (lam if a == b else 0.0)
            for b in range(p)
        ]
        for a in range(p)
    ]
    return mx, sd, _invert_matrix(XtX)


def _fit_ridge_from_stats(
    n: int,
    sx: list[float],
    sxx: list[list[float]],
    sxy: list[float],
    sy: float,
    lam: float,
) -> tuple[list[float], list[float], float, list[float]]:
    mx, sd, inv = _prepare_ridge_x_system(n, sx, sxx, lam)
    my = sy / max(1, n)
    p = len(sx)
    if inv is None:
        return mx, sd, my, [0.0] * p
    Xty = [(sxy[a] - n * mx[a] * my) / sd[a] for a in range(p)]
    w = [sum(inv[a][b] * Xty[b] for b in range(p)) for a in range(p)]
    return mx, sd, my, w


def _predict_with_attrib(
    model: tuple[list[float], list[float], float, list[float]],
    x: list[float],
) -> tuple[float, list[float]]:
    mx, sd, my, w = model
    contribs = [w[j] * ((x[j] - mx[j]) / sd[j]) for j in range(len(w))]
    return my + sum(contribs), contribs


def _walk_forward_expanding_ridge_batch(
    dates: list[str],
    x_rows: list[list[float]],
    realized_dates: list[str],
    y_by_key: dict[str, list[float]],
    *,
    lam: float,
    min_train: int,
    final_before_date: str | None = None,
) -> tuple[dict[str, list[tuple[str, float, float]]], dict[str, tuple[list[float], list[float], float, list[float]] | None]]:
    """Exact shared-X expanding standardized Ridge with strict realization-date embargo.

    Inverts ``(X_std^T X_std + lam * I)`` ONCE per step across all targets sharing the same
    ``(dates, realized_dates)`` schedule, guaranteeing zero label-horizon lookahead (critical
    for multi-day ``fwd3`` targets) while running ~30x faster in pure stdlib Python.
    """
    keys = list(y_by_key.keys())
    oos_out: dict[str, list[tuple[str, float, float]]] = {k: [] for k in keys}
    models_out: dict[str, tuple[list[float], list[float], float, list[float]] | None] = {k: None for k in keys}
    if not dates or not keys:
        return oos_out, models_out

    p = len(x_rows[0])
    sx = [0.0] * p
    sxx = [[0.0] * p for _ in range(p)]
    sy: dict[str, float] = {k: 0.0 for k in keys}
    sxy: dict[str, list[float]] = {k: [0.0] * p for k in keys}
    n = 0
    pending: list[int] = []

    def _absorb(step_i: int) -> None:
        nonlocal n
        x_i = x_rows[step_i]
        n += 1
        for a in range(p):
            xa = x_i[a]
            sx[a] += xa
            row_a = sxx[a]
            for b in range(a, p):
                val = xa * x_i[b]
                row_a[b] += val
                if a != b:
                    sxx[b][a] += val
        for k in keys:
            yk = y_by_key[k][step_i]
            sy[k] += yk
            sxy_k = sxy[k]
            for a in range(p):
                sxy_k[a] += x_i[a] * yk

    for idx, d_s in enumerate(dates):
        # Strictly absorb ONLY prior samples whose outcome realization date < current d_s
        if pending:
            still_pending: list[int] = []
            for j in pending:
                if realized_dates[j] < d_s:
                    _absorb(j)
                else:
                    still_pending.append(j)
            pending = still_pending

        if n >= min_train:
            mx, sd, inv = _prepare_ridge_x_system(n, sx, sxx, lam)
            if inv is not None:
                x_cur = x_rows[idx]
                zx = [(x_cur[a] - mx[a]) / sd[a] for a in range(p)]
                # Symmetric inverse: zx^T @ (inv @ Xty) == (inv @ zx)^T @ Xty
                alpha_div_sd = [
                    sum(inv[a][b] * zx[b] for b in range(p)) / sd[a]
                    for a in range(p)
                ]
                inv_n = 1.0 / n
                for k in keys:
                    my_k = sy[k] * inv_n
                    sxy_k = sxy[k]
                    pred_k = my_k + sum(
                        alpha_div_sd[a] * (sxy_k[a] - n * mx[a] * my_k)
                        for a in range(p)
                    )
                    oos_out[k].append((d_s, pred_k, y_by_key[k][idx]))

        pending.append(idx)

    # Flush remaining samples strictly realized before target forecast date
    for j in pending:
        if final_before_date is None or realized_dates[j] < final_before_date:
            _absorb(j)

    if n >= min_train:
        mx, sd, inv = _prepare_ridge_x_system(n, sx, sxx, lam)
        inv_n = 1.0 / n
        if inv is not None:
            for k in keys:
                my_k = sy[k] * inv_n
                sxy_k = sxy[k]
                xty_k = [(sxy_k[a] - n * mx[a] * my_k) / sd[a] for a in range(p)]
                w_k = [sum(inv[a][b] * xty_k[b] for b in range(p)) for a in range(p)]
                models_out[k] = (mx, sd, my_k, w_k)

    return oos_out, models_out


def _walk_forward_expanding_ridge(
    rows: list[tuple[str, list[float], float]] | list[tuple[str, list[float], float, str]],
    *,
    lam: float,
    min_train: int,
    final_before_date: str | None = None,
) -> tuple[list[tuple[str, float, float]], tuple[list[float], list[float], float, list[float]] | None]:
    """Single-target convenience wrapper around exact embargo-aware expanding Ridge."""
    if not rows:
        return [], None
    dates = [r[0] for r in rows]
    x_rows = [r[1] for r in rows]
    ys = [r[2] for r in rows]
    r_dates = [r[3] if len(r) >= 4 else r[0] for r in rows]
    oos_map, mdl_map = _walk_forward_expanding_ridge_batch(
        dates,
        x_rows,
        r_dates,
        {"y": ys},
        lam=lam,
        min_train=min_train,
        final_before_date=final_before_date,
    )
    return oos_map["y"], mdl_map["y"]


def _average_ranks(vals: list[float]) -> list[float]:
    n = len(vals)
    idx = sorted(range(n), key=lambda i: vals[i])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and vals[idx[j + 1]] == vals[idx[i]]:
            j += 1
        avg_r = 0.5 * (i + j) + 1.0
        for k in range(i, j + 1):
            ranks[idx[k]] = avg_r
        i = j + 1
    return ranks


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 5 or n != len(ys):
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    vx = sum((a - mx) ** 2 for a in xs)
    vy = sum((b - my) ** 2 for b in ys)
    if vx <= 1e-12 or vy <= 1e-12:
        return None
    return sum((a - mx) * (b - my) for a, b in zip(xs, ys, strict=True)) / math.sqrt(vx * vy)


def _spearman(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 4 or len(xs) != len(ys):
        return None
    return _pearson(_average_ranks(xs), _average_ranks(ys))


# ============================================================================
# Feature Extractors (Strict PIT: bar_date < target_date)
# ============================================================================


def _has_china_adr_history(prepared: dict[str, dict[str, Any]], target_d: str, min_bars: int = 45) -> bool:
    for k in ("US_ASHR", "US_FXI"):
        ent = prepared.get(k)
        if not ent:
            return False
        cnt = bisect.bisect_left(ent["ds"], target_d)
        if cnt < min_bars:
            return False
    return True


def _extract_market_features(
    prepared: dict[str, dict[str, Any]],
    target_d: str,
    *,
    use_china_adr: bool,
) -> tuple[list[float] | None, dict[str, str]]:
    """Build 7 orthogonal PIT broad-market features strictly from bars with date < target_d."""
    du_spx = _latest_date_before(prepared, "SPX", target_d) or _latest_date_before(prepared, "US_SPY", target_d)
    du_dxy = _latest_date_before(prepared, "DXY", target_d)
    du_fx = _latest_date_before(prepared, "USDCNH", target_d)
    du_10y = _latest_date_before(prepared, "US10Y", target_d)
    dc = _latest_date_before(prepared, "CSI300", target_d)
    if not (du_spx and dc):
        return None, {}

    smh = prepared.get("US_SMH", {}).get("c2c", {}).get(du_spx)
    qqq = prepared.get("US_QQQ", {}).get("c2c", {}).get(du_spx) or prepared.get("NDX", {}).get("c2c", {}).get(du_spx)
    spx = prepared.get("SPX", {}).get("c2c", {}).get(du_spx) or prepared.get("US_SPY", {}).get("c2c", {}).get(du_spx)
    if spx is None:
        return None, {}
    if smh is None and qqq is None:
        us_tech = spx
    elif smh is None:
        us_tech = float(qqq)
    elif qqq is None:
        us_tech = float(smh)
    else:
        us_tech = 0.5 * float(smh) + 0.5 * float(qqq)

    du_adr = _latest_date_before(prepared, "US_ASHR", target_d) if use_china_adr else None
    if use_china_adr and du_adr:
        ashr_o = prepared.get("US_ASHR", {}).get("o2c", {}).get(du_adr)
        fxi_o = prepared.get("US_FXI", {}).get("o2c", {}).get(du_adr)
        if ashr_o is None or fxi_o is None:
            return None, {}
        china_ov = 0.5 * float(ashr_o) + 0.5 * float(fxi_o)
    else:
        china_ov = float(spx)

    u10y = float(prepared.get("US10Y", {}).get("c2c", {}).get(du_10y, 0.0)) if du_10y else 0.0
    dxy = prepared.get("DXY", {}).get("c2c", {}).get(du_dxy) if du_dxy else None
    cnh = prepared.get("USDCNH", {}).get("c2c", {}).get(du_fx) if du_fx else None
    if dxy is not None and cnh is not None:
        fx_val = 0.5 * float(dxy) + 0.5 * float(cnh)
    elif dxy is not None:
        fx_val = float(dxy)
    elif cnh is not None:
        fx_val = float(cnh)
    else:
        fx_val = 0.0

    cn10y = float(prepared.get("CN10Y_ETF", {}).get("c2c", {}).get(dc, 0.0))
    c1 = prepared.get("CSI300", {}).get("c2c", {}).get(dc)
    c5 = prepared.get("CSI300", {}).get("r5", {}).get(dc)
    if c1 is None or c5 is None:
        return None, {}

    meta = {
        "us_date": du_adr or du_spx,
        "cn_prev_date": dc,
    }
    return [china_ov, us_tech, u10y, fx_val, cn10y, float(c1), float(c5)], meta


def _extract_sector_macro_basis(
    prepared: dict[str, dict[str, Any]],
    target_d: str,
    *,
    use_china_adr: bool,
) -> list[float] | None:
    """Build 8 orthogonal PIT cross-market macro factors strictly from bars with date < target_d."""
    du_spx = _latest_date_before(prepared, "SPX", target_d) or _latest_date_before(prepared, "US_SPY", target_d)
    du_fx = _latest_date_before(prepared, "USDCNH", target_d)
    du_dxy = _latest_date_before(prepared, "DXY", target_d)
    du_xau = _latest_date_before(prepared, "XAU", target_d)
    du_brent = _latest_date_before(prepared, "BRENT", target_d)
    du_cu = _latest_date_before(prepared, "LME_CU", target_d)
    du_10y = _latest_date_before(prepared, "US10Y", target_d)
    if not du_spx:
        return None

    spx = prepared.get("SPX", {}).get("c2c", {}).get(du_spx) or prepared.get("US_SPY", {}).get("c2c", {}).get(du_spx)
    if spx is None:
        return None
    smh = prepared.get("US_SMH", {}).get("c2c", {}).get(du_spx)
    xlk = prepared.get("US_XLK", {}).get("c2c", {}).get(du_spx) or prepared.get("NDX", {}).get("c2c", {}).get(du_spx)
    if smh is not None and xlk is not None:
        tech_semi = 0.5 * float(smh) + 0.5 * float(xlk)
    else:
        tech_semi = float(smh if smh is not None else (xlk if xlk is not None else spx))

    china_ov = 0.0
    if use_china_adr:
        du_adr = _latest_date_before(prepared, "US_ASHR", target_d)
        if du_adr:
            ao = prepared.get("US_ASHR", {}).get("o2c", {}).get(du_adr)
            fo = prepared.get("US_FXI", {}).get("o2c", {}).get(du_adr)
            if ao is not None and fo is not None:
                china_ov = 0.5 * float(ao) + 0.5 * float(fo)
            elif ao is not None:
                china_ov = float(ao)
            else:
                china_ov = float(spx)
    else:
        china_ov = float(spx)

    u10y = float(prepared.get("US10Y", {}).get("c2c", {}).get(du_10y, 0.0)) if du_10y else 0.0
    dxy = prepared.get("DXY", {}).get("c2c", {}).get(du_dxy) if du_dxy else None
    cnh = prepared.get("USDCNH", {}).get("c2c", {}).get(du_fx) if du_fx else None
    fx_val = (
        0.5 * float(dxy) + 0.5 * float(cnh)
        if (dxy is not None and cnh is not None)
        else float(dxy if dxy is not None else (cnh if cnh is not None else 0.0))
    )
    xau = float(prepared.get("XAU", {}).get("c2c", {}).get(du_xau, 0.0)) if du_xau else 0.0
    brent = float(prepared.get("BRENT", {}).get("c2c", {}).get(du_brent, 0.0)) if du_brent else 0.0
    cu = float(prepared.get("LME_CU", {}).get("c2c", {}).get(du_cu, 0.0)) if du_cu else 0.0

    return [tech_semi, float(spx), china_ov, u10y, fx_val, xau, brent, cu]


# ============================================================================
# OOS Evaluation Helpers (Zero Look-Ahead)
# ============================================================================


def _summarize_scalar_oos(
    oos: list[tuple[str, float, float]],
    *,
    min_hc_hist: int = 15,
    hc_quantile: float = 0.50,
) -> dict[str, Any]:
    n = len(oos)
    if n < 5:
        return {
            "n": n,
            "r": None,
            "all_hit_pct": None,
            "all_ls_pct": None,
            "base_up_pct": None,
            "high_conf_n": 0,
            "high_conf_hit_pct": None,
            "high_conf_ls_pct": None,
            "resid_std": 0.85,
            "hc_threshold": 0.18,
            "h1_hit_pct": None,
            "h2_hit_pct": None,
        }

    preds = [p for _, p, _ in oos]
    trues = [y for _, _, y in oos]
    r_val = _pearson(preds, trues)
    hits = sum(1 for p, y in zip(preds, trues, strict=True) if p * y > 0)
    nonzero = sum(1 for p, y in zip(preds, trues, strict=True) if p != 0 and y != 0)
    all_hit = round(100.0 * hits / max(1, nonzero), 1)
    all_ls = round(sum((y if p > 0 else -y) for p, y in zip(preds, trues, strict=True)) / n, 3)
    base_up = round(100.0 * sum(1 for y in trues if y > 0) / n, 1)

    resids = [y - p for p, y in zip(preds, trues, strict=True)]
    rm = sum(resids) / n
    resid_std = max(0.18, math.sqrt(sum((e - rm) ** 2 for e in resids) / n))

    # Strict PIT expanding high-confidence filter
    hc_n = hc_hits = 0
    hc_ls_sum = 0.0
    past_abs: list[float] = []
    for _, p, y in oos:
        if len(past_abs) >= min_hc_hist:
            s_abs = sorted(past_abs)
            thr = s_abs[min(len(s_abs) - 1, int(len(s_abs) * hc_quantile))]
            if abs(p) >= thr and abs(p) > 1e-6:
                hc_n += 1
                hc_ls_sum += y if p > 0 else -y
                if p * y > 0:
                    hc_hits += 1
        past_abs.append(abs(p))

    final_sorted = sorted(past_abs)
    final_thr = final_sorted[min(len(final_sorted) - 1, int(len(final_sorted) * hc_quantile))] if final_sorted else 0.15

    mid = n // 2
    h1_hit = (
        round(100.0 * sum(1 for _, p, y in oos[:mid] if p * y > 0) / max(1, mid), 1)
        if mid >= 10
        else None
    )
    h2_hit = (
        round(100.0 * sum(1 for _, p, y in oos[mid:] if p * y > 0) / max(1, n - mid), 1)
        if (n - mid) >= 10
        else None
    )

    return {
        "n": n,
        "date_from": oos[0][0],
        "date_to": oos[-1][0],
        "r": None if r_val is None else round(r_val, 3),
        "all_hit_pct": all_hit,
        "all_ls_pct": all_ls,
        "base_up_pct": base_up,
        "high_conf_n": hc_n,
        "high_conf_hit_pct": round(100.0 * hc_hits / hc_n, 1) if hc_n >= 5 else None,
        "high_conf_ls_pct": round(hc_ls_sum / hc_n, 3) if hc_n >= 5 else None,
        "resid_std": round(resid_std, 4),
        "hc_threshold": round(max(0.05, final_thr), 4),
        "h1_hit_pct": h1_hit,
        "h2_hit_pct": h2_hit,
    }


def _summarize_sector_oos(
    day_preds: dict[str, list[tuple[float, float, str]]],
    *,
    top_k: int,
    min_hc_hist: int = 15,
) -> dict[str, Any]:
    dates = sorted(day_preds.keys())
    rics: list[float] = []
    spreads: list[float] = []
    top_vals: list[float] = []
    bot_vals: list[float] = []
    top_beats_bot = 0
    top_beats_bm = 0
    hc_spreads: list[float] = []
    hc_pos = 0
    past_disp: list[float] = []

    for d_s in dates:
        items = day_preds[d_s]
        if len(items) < max(5, 2 * top_k):
            continue
        ric = _spearman([a for a, _, _ in items], [b for _, b, _ in items])
        if ric is not None:
            rics.append(ric)
        ordered = sorted(items, key=lambda t: t[0], reverse=True)
        t_m = sum(x[1] for x in ordered[:top_k]) / top_k
        b_m = sum(x[1] for x in ordered[-top_k:]) / top_k
        sp = t_m - b_m
        top_vals.append(t_m)
        bot_vals.append(b_m)
        spreads.append(sp)
        if sp > 0:
            top_beats_bot += 1
        if t_m > 0:
            top_beats_bm += 1
        pred_disp = (sum(x[0] for x in ordered[:top_k]) / top_k) - (sum(x[0] for x in ordered[-top_k:]) / top_k)
        if len(past_disp) >= min_hc_hist:
            thr = sorted(past_disp)[len(past_disp) // 2]
            if pred_disp >= thr:
                hc_spreads.append(sp)
                if sp > 0:
                    hc_pos += 1
        past_disp.append(pred_disp)

    n = len(spreads)
    if n < 5:
        return {"n_days": n, "rank_ic": None, "t_stat": None, "ls_spread_pct": None}

    m_ric = sum(rics) / len(rics) if rics else 0.0
    sd_ric = math.sqrt(sum((x - m_ric) ** 2 for x in rics) / len(rics)) if rics else 0.0
    t_ric = (m_ric / (sd_ric / math.sqrt(len(rics)))) if (sd_ric > 1e-9 and rics) else 0.0

    mid = len(rics) // 2
    h1_ric = round(sum(rics[:mid]) / mid, 3) if mid >= 10 else None
    h2_ric = round(sum(rics[mid:]) / (len(rics) - mid), 3) if (len(rics) - mid) >= 10 else None

    return {
        "n_days": n,
        "top_k": top_k,
        "rank_ic": round(m_ric, 3),
        "t_stat": round(t_ric, 2),
        "top_excess_pct": round(sum(top_vals) / n, 3),
        "bot_excess_pct": round(sum(bot_vals) / n, 3),
        "ls_spread_pct": round(sum(spreads) / n, 3),
        "top_beats_bot_pct": round(100.0 * top_beats_bot / n, 1),
        "top_beats_bm_pct": round(100.0 * top_beats_bm / n, 1),
        "high_conf_n": len(hc_spreads),
        "high_conf_ls_pct": round(sum(hc_spreads) / len(hc_spreads), 3) if hc_spreads else None,
        "high_conf_win_pct": round(100.0 * hc_pos / len(hc_spreads), 1) if hc_spreads else None,
        "h1_rank_ic": h1_ric,
        "h2_rank_ic": h2_ric,
    }


def _classify_market_stance(
    pred_c2c: float,
    confidence: str,
    rules: dict[str, Any],
) -> tuple[str, str, str, str]:
    st_cfg = rules.get("stance_thresholds") or {}
    sb = float(st_cfg.get("strong_bull_pct", 0.35))
    mb = float(st_cfg.get("mild_bull_pct", 0.12))
    md = float(st_cfg.get("mild_bear_pct", -0.12))
    sd = float(st_cfg.get("strong_bear_pct", -0.35))

    if pred_c2c >= sb and confidence == "high":
        return "strong_bull", "偏多看待", "📈", "up"
    if pred_c2c >= mb:
        return "mild_bull", "震荡偏多", "🌤️", "up"
    if pred_c2c <= sd and confidence == "high":
        return "strong_bear", "偏空防守", "🛡️", "down"
    if pred_c2c <= md:
        return "mild_bear", "震荡偏空", "🌧️", "down"
    return "neutral_chop", "震荡分化（低确定性）", "⚖️", "warn"


def _classify_intraday_scenario(
    pred_gap: float,
    pred_o2c: float,
    pred_c2c: float,
    rules: dict[str, Any],
) -> dict[str, str]:
    sc = rules.get("intraday_scenarios") or {}
    gu = float(sc.get("gap_up_min_pct", 0.20))
    gf = float(sc.get("gap_up_fade_o2c_max_pct", -0.05))
    gd = float(sc.get("gap_down_max_pct", -0.20))
    gr = float(sc.get("gap_down_rebound_o2c_min_pct", 0.05))
    tr = float(sc.get("trend_c2c_min_pct", 0.20))

    if pred_gap >= gu and pred_o2c <= gf:
        return {
            "code": "gap_up_fade_risk",
            "icon": "⚠️",
            "label": "警惕高开回落",
            "tone": "warn",
            "hint": "预计早盘受外盘/消息刺激偏高开，但盘中存在获利回吐压力，开盘冲高切忌盲目追涨。",
        }
    if pred_gap <= gd and pred_o2c >= gr:
        return {
            "code": "gap_down_rebound",
            "icon": "🔄",
            "label": "低开看承接修复",
            "tone": "info",
            "hint": "预计早盘受外盘情绪拖累偏低开，但模型显示盘中有一定承接修复概率，关注前 30 分钟企稳信号。",
        }
    if pred_c2c >= tr and pred_o2c >= 0.0:
        return {
            "code": "trend_up",
            "icon": "📈",
            "label": "顺势偏强延续",
            "tone": "up",
            "hint": "隔夜与内盘因子同向偏暖，关注开盘后成交量配合与强势主线延续度。",
        }
    if pred_c2c <= -tr and pred_o2c <= 0.0:
        return {
            "code": "trend_down",
            "icon": "📉",
            "label": "顺势偏弱承压",
            "tone": "down",
            "hint": "外盘与利率/汇率因子共同承压，早盘宜多看少动、等待防御板块与盘面企稳。",
        }
    return {
        "code": "chop_range",
        "icon": "⚖️",
        "label": "窄幅震荡分化",
        "tone": "warn",
        "hint": "多空因子力量接近，大盘指数波动空间有限，重心偏向行业结构轮动。",
    }


def _extract_sentiment_from_snapshot(snap: MarketSentimentSnapshot) -> tuple[float, dict[str, dict[str, Any]]]:
    macro_idx = float(snap.market_sentiment_index or 0.0)
    sec_info: dict[str, dict[str, Any]] = {}
    for row in snap.sectors:
        if row.sector == MACRO_FALLBACK_SECTOR:
            continue
        fresh_bull = sum(e.bull_delta for e in row.events if e.is_fresh)
        fresh_bear = sum(e.bear_delta for e in row.events if e.is_fresh)
        fresh_cnt = sum(1 for e in row.events if e.is_fresh)
        official_cnt = sum(1 for e in row.events if e.confirmation_level == "official")
        top_ev = row.events[0] if row.events else None
        sec_info[row.sector] = {
            "sentiment_index": round(float(row.sentiment_index), 1),
            "fast_index": round(float(row.fast_index), 1),
            "fresh_net": round(fresh_bull - fresh_bear, 1),
            "fresh_count": fresh_cnt,
            "official_count": official_cnt,
            "total_count": row.total_count,
            "regime": row.regime,
            "lead_summary": (top_ev.summary if top_ev else "")[:72],
            "lead_polarity": (top_ev.fact_polarity if top_ev else "neutral"),
            "lead_url": (top_ev.url if top_ev else ""),
        }
    return macro_idx, sec_info


def _load_pit_pre_open_sentiment(
    store: JsonlArchiveStore | None,
    *,
    target_trade_date: str,
    sector_map: SectorMap,
    price_history: dict[str, list[dict[str, Any]]],
    live_quotes: dict[str, dict[str, Any]] | None = None,
    precomputed_pairs: list[tuple[L0Event, L1Fact | None]] | None = None,
    precomputed_sentiment: MarketSentimentSnapshot | None = None,
) -> tuple[float, dict[str, dict[str, Any]]]:
    """Compute strictly PIT (captured_at < target_trade_date 09:25 CST) macro & sector event signals."""
    if (
        precomputed_sentiment is not None
        and getattr(precomputed_sentiment, "date", "") == target_trade_date
        and getattr(precomputed_sentiment, "window", "") == "pre_open"
    ):
        return _extract_sentiment_from_snapshot(precomputed_sentiment)

    if store is None and not precomputed_pairs:
        return 0.0, {}

    rules = load_sentiment_rules()
    lookback_days = resolve_continuous_lookback_days(rules)
    td = date.fromisoformat(target_trade_date)
    cutoff_dt = datetime.combine(td, OPEN_AUCTION_CUTOFF, tzinfo=UTC_PLUS_8)
    spec = build_session_window_spec(
        date_str=target_trade_date,
        window="pre_open",
        lookback_days=lookback_days,
    )

    if precomputed_pairs is not None:
        raw_pairs = precomputed_pairs
    elif store is not None:
        start_d = (td - timedelta(days=max(lookback_days, 14))).isoformat()
        l0_list = list(store.iter_l0(date_from=start_d, date_to=target_trade_date))
        l1_map = {f.event_id: f for f in store.iter_l1(date_from=start_d, date_to=target_trade_date)}
        raw_pairs = [(ev, l1_map.get(ev.event_id)) for ev in l0_list]
    else:
        raw_pairs = []

    if not raw_pairs:
        return 0.0, {}

    win_pairs = filter_pairs_for_window(raw_pairs, spec)
    if not win_pairs:
        return 0.0, {}

    # Strictly filter price_history to bars < target_trade_date so priced_in_factor has ZERO look-ahead
    pit_ph = {
        k: [b for b in bars if isinstance(b, dict) and str(b.get("d") or "")[:10] < target_trade_date]
        for k, bars in (price_history or {}).items()
    }
    snap = compute_market_sentiment(
        pairs=win_pairs,
        date_str=target_trade_date,
        window="pre_open",
        sector_map=sector_map,
        as_of_utc8=cutoff_dt,
        apply_decay=True,
        price_history=pit_ph,
        quotes=None,  # Never leak intraday quotes into pre-open sentiment priced-in calculation
    )
    return _extract_sentiment_from_snapshot(snap)


# ============================================================================
# Core Public Forecast & Walk-Forward Backtest API
# ============================================================================


def build_pre_open_forecast(
    store: JsonlArchiveStore | None = None,
    *,
    target_date: str | None = None,
    as_of_utc8: datetime | None = None,
    price_history: dict[str, list[dict[str, Any]]] | None = None,
    quotes: dict[str, dict[str, Any]] | None = None,
    sector_map: SectorMap | None = None,
    rules_path: Path | None = None,
    precomputed_pairs: list[tuple[L0Event, L1Fact | None]] | None = None,
    precomputed_sentiment: MarketSentimentSnapshot | None = None,
    include_oos_backtest: bool = True,
) -> dict[str, Any]:
    """Generate a strictly PIT pre-open broad-market & industry forecast with live OOS scorecard."""
    rules = load_pre_open_forecast_rules(rules_path)
    mr_rules = load_macro_rotation_rules()
    smap = sector_map or SectorMap.load()
    mdl_cfg = rules.get("model") or {}
    bm_cfg = rules.get("broad_market") or {}
    sc_cfg = rules.get("sector_composite") or {}
    ov_cfg = rules.get("event_overlay") or {}

    min_train = int(mdl_cfg.get("min_train_days", 45))
    mkt_lam = float(mdl_cfg.get("market_ridge_lambda", 60.0))
    sec_lam = float(mdl_cfg.get("sector_ridge_lambda", 80.0))
    min_hc_hist = int(mdl_cfg.get("oos_min_history_for_hc", 15))
    hc_q = float(mdl_cfg.get("high_conf_quantile", 0.50))
    p_lo = float(mdl_cfg.get("prob_clamp_min", 0.15))
    p_hi = float(mdl_cfg.get("prob_clamp_max", 0.85))

    now_dt = as_of_utc8 or now_utc8()
    resolved_date, session_phase, session_badge = resolve_forecast_target_date(
        target_date=target_date,
        as_of_utc8=now_dt,
    )

    raw_ph = price_history if price_history is not None else (load_price_history_snapshot(store) if store else {})
    raw_quotes = quotes if quotes is not None else (load_macro_quotes_snapshot(store) if store else {})

    # Prepare strict PIT bar tables (strictly bar_date < resolved_date and live quote trade_date < resolved_date)
    prepared = _prepare_price_series(
        raw_ph,
        live_quotes=raw_quotes,
        strict_before_date=resolved_date,
    )
    csi_ds = prepared.get("CSI300", {}).get("ds", [])
    hist_dates_before_t = [d for d in csi_ds if d < resolved_date]
    use_adr = _has_china_adr_history(prepared, resolved_date, min_bars=min_train)

    # Load strictly PIT pre-open L0/L1 event overlay
    macro_sent_idx, sector_event_map = (0.0, {})
    if bool(ov_cfg.get("enabled", True)):
        macro_sent_idx, sector_event_map = _load_pit_pre_open_sentiment(
            store,
            target_trade_date=resolved_date,
            sector_map=smap,
            price_history=raw_ph,
            live_quotes=raw_quotes,
            precomputed_pairs=precomputed_pairs,
            precomputed_sentiment=precomputed_sentiment,
        )

    # ------------------------------------------------------------------
    # 1. Broad Market Pre-Open Forecast (CSI300 / SHCOMP / CYB / CSI1000 / STAR50)
    # ------------------------------------------------------------------
    cur_mkt_x, cur_mkt_meta = _extract_market_features(prepared, resolved_date, use_china_adr=use_adr)
    mkt_feats_by_d: dict[str, list[float]] = {}
    for d_s in hist_dates_before_t:
        fx, _ = _extract_market_features(prepared, d_s, use_china_adr=use_adr)
        if fx is not None:
            mkt_feats_by_d[d_s] = fx

    calibration_mode = "calibrated_wf_ridge" if len(mkt_feats_by_d) >= min_train else "prior_cold_start"
    prior_w = list((rules.get("cold_start_priors") or {}).get("market_weights") or [0.35, 0.22, -0.10, -0.14, 0.08, -0.04, -0.04])

    index_specs = bm_cfg.get("indices") or [{"key": "CSI300", "name": "沪深300", "role": "大盘核心总锚"}]
    style_specs = bm_cfg.get("style_spreads") or []

    # Batch all broad-market index & style-spread targets sharing identical aligned dates
    mkt_sorted_dates = sorted(mkt_feats_by_d.keys())
    mkt_groups: dict[tuple[str, ...], dict[str, list[float]]] = defaultdict(dict)
    for spec in index_specs:
        ikey = str(spec["key"])
        if ikey not in prepared:
            continue
        for tgt in ("gap", "c2c", "o2c"):
            tmap = prepared[ikey][tgt]
            ds_t = tuple(d_s for d_s in mkt_sorted_dates if d_s in tmap)
            if ds_t:
                mkt_groups[ds_t][f"idx:{ikey}:{tgt}"] = [tmap[d_s] for d_s in ds_t]
    for sp_spec in style_specs:
        skey = str(sp_spec["key"])
        if skey not in prepared or "CSI300" not in prepared:
            continue
        for tgt in ("gap", "c2c"):
            smap_t = prepared[skey][tgt]
            bmap_t = prepared["CSI300"][tgt]
            ds_t = tuple(d_s for d_s in mkt_sorted_dates if d_s in smap_t and d_s in bmap_t)
            if ds_t:
                mkt_groups[ds_t][f"style:{skey}:{tgt}"] = [smap_t[d_s] - bmap_t[d_s] for d_s in ds_t]

    mkt_oos_all: dict[str, list[tuple[str, float, float]]] = {}
    mkt_mdl_all: dict[str, tuple[list[float], list[float], float, list[float]] | None] = {}
    for ds_t, y_map in mkt_groups.items():
        d_list = list(ds_t)
        x_list = [mkt_feats_by_d[d_s] for d_s in d_list]
        o_m, m_m = _walk_forward_expanding_ridge_batch(
            d_list,
            x_list,
            d_list,
            y_map,
            lam=mkt_lam,
            min_train=min_train,
            final_before_date=resolved_date,
        )
        mkt_oos_all.update(o_m)
        mkt_mdl_all.update(m_m)

    indices_out: dict[str, dict[str, Any]] = {}
    oos_market_stats: dict[str, dict[str, Any]] = {}
    csi_oos_by_tgt: dict[str, dict[str, tuple[float, float]]] = {}
    primary_drivers: list[dict[str, Any]] = []

    for spec in index_specs:
        ikey = str(spec["key"])
        iname = str(spec.get("name") or ikey)
        irole = str(spec.get("role") or "")
        if ikey not in prepared:
            continue

        horizons_out: dict[str, dict[str, Any]] = {}
        oos_idx_stats: dict[str, Any] = {}
        for tgt in ("gap", "c2c", "o2c"):
            k_id = f"idx:{ikey}:{tgt}"
            oos_rows = mkt_oos_all.get(k_id) or []
            final_mdl = mkt_mdl_all.get(k_id)
            oos_sum = _summarize_scalar_oos(oos_rows, min_hc_hist=min_hc_hist, hc_quantile=hc_q)
            oos_idx_stats[tgt] = oos_sum
            if ikey == "CSI300":
                csi_oos_by_tgt[tgt] = {d_s: (p, y) for d_s, p, y in oos_rows}

            if cur_mkt_x is None:
                pred_val = 0.0
                contribs = [0.0] * len(_MARKET_FACTOR_META)
            elif final_mdl is not None:
                pred_val, contribs = _predict_with_attrib(final_mdl, cur_mkt_x)
            else:
                # Cold-start economic-sign prior fallback
                scale = 0.28 if tgt == "gap" else (0.22 if tgt == "c2c" else 0.12)
                contribs = [prior_w[j] * cur_mkt_x[j] * scale for j in range(min(len(prior_w), len(cur_mkt_x)))]
                pred_val = sum(contribs)

            # Bounded PIT macro event overlay on full-day c2c (strictly capped)
            ev_shift = 0.0
            if tgt == "c2c" and macro_sent_idx != 0.0 and bool(ov_cfg.get("enabled", True)):
                max_m = float(ov_cfg.get("max_market_shift_pct", 0.18))
                ev_shift = _clamp(macro_sent_idx * float(ov_cfg.get("market_sent_scale", 0.0025)), -max_m, max_m)
                pred_val += ev_shift

            resid_std = float(oos_sum.get("resid_std") or 0.85)
            hc_thr = float(oos_sum.get("hc_threshold") or 0.18)
            prob_up = _clamp(_normal_cdf(pred_val / max(0.18, resid_std)), p_lo, p_hi)
            if abs(pred_val) >= hc_thr:
                conf = "high"
            elif abs(pred_val) >= hc_thr * 0.50:
                conf = "medium"
            else:
                conf = "low"
            direction = "up" if pred_val > 0.06 else ("down" if pred_val < -0.06 else "flat")
            dir_zh = "偏高开" if (tgt == "gap" and direction == "up") else (
                "偏低开" if (tgt == "gap" and direction == "down") else (
                    "平开附近" if tgt == "gap" else (
                        "偏涨" if direction == "up" else ("偏跌" if direction == "down" else "震荡走平")
                    )
                )
            )
            horizons_out[tgt] = {
                "pred_pct": round(pred_val, 2),
                "quant_pred_pct": round(pred_val - ev_shift, 2),
                "event_overlay_pct": round(ev_shift, 2),
                "prob_up_pct": round(prob_up * 100.0, 1),
                "direction": direction,
                "dir_zh": dir_zh,
                "confidence": conf,
                "range_low_pct": round(pred_val - resid_std, 2),
                "range_high_pct": round(pred_val + resid_std, 2),
            }

            if ikey == "CSI300" and tgt == "c2c" and cur_mkt_x is not None:
                drv_rows: list[dict[str, Any]] = []
                for idx_f, (fkey, flbl, fhint) in enumerate(_MARKET_FACTOR_META):
                    if idx_f >= len(cur_mkt_x) or idx_f >= len(contribs):
                        continue
                    lbl = flbl
                    if fkey == "china_overnight" and not use_adr:
                        lbl = "标普500隔夜大盘(SPX)"
                    drv_rows.append(
                        {
                            "key": fkey,
                            "label": lbl,
                            "hint": fhint,
                            "raw_pct": round(cur_mkt_x[idx_f], 2),
                            "contrib_pct": round(contribs[idx_f], 3),
                        }
                    )
                if abs(ev_shift) >= 0.01:
                    drv_rows.append(
                        {
                            "key": "pit_macro_events",
                            "label": "隔夜宏观/政策消息面",
                            "hint": "09:25 前归档官方与权威财经事件情绪合成",
                            "raw_pct": round(macro_sent_idx, 1),
                            "contrib_pct": round(ev_shift, 3),
                        }
                    )
                drv_rows.sort(key=lambda r: abs(r["contrib_pct"]), reverse=True)
                primary_drivers = drv_rows

        c2c_h = horizons_out["c2c"]
        gap_h = horizons_out["gap"]
        o2c_h = horizons_out["o2c"]
        st_code, st_label, st_icon, st_tone = _classify_market_stance(
            float(c2c_h["pred_pct"]),
            str(c2c_h["confidence"]),
            rules,
        )
        scenario = _classify_intraday_scenario(
            float(gap_h["pred_pct"]),
            float(o2c_h["pred_pct"]),
            float(c2c_h["pred_pct"]),
            rules,
        )
        indices_out[ikey] = {
            "key": ikey,
            "name": iname,
            "role": irole,
            "gap": gap_h,
            "c2c": c2c_h,
            "o2c": o2c_h,
            "stance_code": st_code,
            "stance_label": st_label,
            "stance_icon": st_icon,
            "stance_tone": st_tone,
            "intraday_scenario": scenario,
        }
        oos_market_stats[ikey] = oos_idx_stats

    # Evaluate intraday path detector OOS hit rates on CSI300
    path_oos = {"gap_down_rebound_n": 0, "gap_down_rebound_hit_pct": None, "gap_up_fade_n": 0, "gap_up_fade_hit_pct": None}
    g_oos = csi_oos_by_tgt.get("gap") or {}
    o_oos = csi_oos_by_tgt.get("o2c") or {}
    sc_cfg_path = rules.get("intraday_scenarios") or {}
    gu_t = float(sc_cfg_path.get("gap_up_min_pct", 0.20))
    gf_t = float(sc_cfg_path.get("gap_up_fade_o2c_max_pct", -0.05))
    gd_t = float(sc_cfg_path.get("gap_down_max_pct", -0.20))
    gr_t = float(sc_cfg_path.get("gap_down_rebound_o2c_min_pct", 0.05))
    fn = fh_c = rn = rh_c = 0
    for d_s, (pg, _yg) in g_oos.items():
        if d_s not in o_oos:
            continue
        po, yo = o_oos[d_s]
        if pg >= gu_t and po <= gf_t:
            fn += 1
            if yo < 0:
                fh_c += 1
        if pg <= gd_t and po >= gr_t:
            rn += 1
            if yo > 0:
                rh_c += 1
    path_oos = {
        "gap_down_rebound_n": rn,
        "gap_down_rebound_hit_pct": round(100.0 * rh_c / rn, 1) if rn >= 3 else None,
        "gap_up_fade_n": fn,
        "gap_up_fade_hit_pct": round(100.0 * fh_c / fn, 1) if fn >= 3 else None,
    }

    # Market Style Spreads (STAR50 / CYB / CSI1000 vs CSI300)
    style_rows: list[dict[str, Any]] = []
    style_oos: dict[str, Any] = {}
    for sp_spec in style_specs:
        skey = str(sp_spec["key"])
        slbl = str(sp_spec.get("label") or f"{skey} vs CSI300")
        if skey not in prepared or "CSI300" not in prepared:
            continue
        sp_entry: dict[str, Any] = {"key": skey, "label": slbl}
        sp_oos_entry: dict[str, Any] = {}
        for tgt in ("gap", "c2c"):
            k_id = f"style:{skey}:{tgt}"
            oos_r = mkt_oos_all.get(k_id) or []
            mdl = mkt_mdl_all.get(k_id)
            sp_oos_entry[tgt] = _summarize_scalar_oos(oos_r, min_hc_hist=min_hc_hist, hc_quantile=hc_q)
            pred_sp = _predict_with_attrib(mdl, cur_mkt_x)[0] if (mdl is not None and cur_mkt_x is not None) else 0.0
            sp_entry[f"{tgt}_spread_pct"] = round(pred_sp, 2)
        style_rows.append(sp_entry)
        style_oos[skey] = sp_oos_entry

    # Determine concise style preference summary
    star_gap_sp = next((r.get("gap_spread_pct", 0.0) for r in style_rows if r["key"] == "STAR50"), 0.0)
    cyb_gap_sp = next((r.get("gap_spread_pct", 0.0) for r in style_rows if r["key"] == "CYB"), 0.0)
    avg_growth_sp = 0.5 * (float(star_gap_sp) + float(cyb_gap_sp))
    if avg_growth_sp >= 0.18:
        style_pref = {"code": "growth_small", "label": "科创/中小成长弹性占优", "icon": "🚀", "tone": "up"}
    elif avg_growth_sp <= -0.18:
        style_pref = {"code": "large_value", "label": "大盘蓝筹/红利防御占优", "icon": "🛡️", "tone": "info"}
    else:
        style_pref = {"code": "balanced", "label": "大小盘风格均衡分化", "icon": "⚖️", "tone": "warn"}

    # Live A50 overnight pulse (display barometer only — never leaked into historical backtest!)
    a50_q = raw_quotes.get("A50_FUT") or {}
    a50_barometer = (
        {
            "price": a50_q.get("price"),
            "change_pct": a50_q.get("change_pct"),
            "trade_date": a50_q.get("trade_date", ""),
            "as_of": a50_q.get("as_of", ""),
        }
        if isinstance(a50_q, dict)
        and a50_q.get("price") is not None
        and (
            session_phase != "historical_replay"
            or (str(a50_q.get("trade_date") or "")[:10] and str(a50_q.get("trade_date") or "")[:10] < resolved_date)
        )
        else None
    )

    # ------------------------------------------------------------------
    # 2. Industry / Sector Rotation Forecast (7 Super-Sectors + 27 Unique-ETF / 31 SW Sectors)
    # ------------------------------------------------------------------
    sec_basis_cur = _extract_sector_macro_basis(prepared, resolved_date, use_china_adr=use_adr)
    sec_basis_by_d: dict[str, list[float]] = {}
    for d_s in hist_dates_before_t:
        sb = _extract_sector_macro_basis(prepared, d_s, use_china_adr=use_adr)
        if sb is not None:
            sec_basis_by_d[d_s] = sb
    sec_sorted_dates = sorted(sec_basis_by_d.keys())

    w_o2c = float(sc_cfg.get("weight_o2c", 0.40))
    w_c2c = float(sc_cfg.get("weight_c2c", 0.30))
    w_fwd3 = float(sc_cfg.get("weight_fwd3_daily", 0.20))
    w_gap = float(sc_cfg.get("weight_gap", 0.10))
    crowd_5d_thr = float(sc_cfg.get("crowding_5d_pct", 5.5))
    gap_chase_thr = float(sc_cfg.get("gap_chase_min_pct", 0.40))
    gap_chase_o2c = float(sc_cfg.get("gap_chase_o2c_max_pct", -0.10))
    max_sec_ov = float(ov_cfg.get("max_sector_shift_pct", 0.30))
    sec_sent_scale = float(ov_cfg.get("sector_sent_scale", 0.0032))
    sec_fresh_scale = float(ov_cfg.get("sector_fresh_bonus_scale", 0.0020))
    res_q_min = float(ov_cfg.get("resonance_quant_min_pct", 0.08))
    res_s_min = float(ov_cfg.get("resonance_sent_min", 15.0))
    div_s_min = float(ov_cfg.get("divergence_sent_min", 18.0))
    div_q_max = float(ov_cfg.get("divergence_quant_max_pct", -0.08))

    def _forecast_sector_universe(
        items_spec: list[dict[str, Any]],
        top_k: int,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        oos_by_tgt: dict[str, dict[str, list[tuple[float, float, str]]]] = {
            t: defaultdict(list) for t in ("gap", "o2c", "c2c", "fwd3")
        }
        rows_out: list[dict[str, Any]] = []
        dc_prev = _latest_date_before(prepared, "CSI300", resolved_date)

        # Group all (sector, horizon) targets by exact (aligned_dates, realized_dates) for 30x shared-X batching
        sec_groups: dict[tuple[tuple[str, ...], tuple[str, ...]], dict[str, list[float]]] = defaultdict(dict)
        valid_items: list[dict[str, Any]] = []
        for item in items_spec:
            etf_sym = str(item["etf_symbol"])
            ek = f"ETF_{etf_sym}"
            if ek not in prepared or "CSI300" not in prepared:
                continue
            valid_items.append(item)
            name = str(item["name"])
            for tgt in ("gap", "o2c", "c2c", "fwd3"):
                bm_map = prepared["CSI300"][tgt]
                sec_map_t = prepared[ek][tgt]
                if tgt == "fwd3":
                    bm_end = prepared["CSI300"]["fwd3_end"]
                    sec_end = prepared[ek]["fwd3_end"]
                    aligned = [
                        (d_s, max(bm_end[d_s], sec_end[d_s]), sec_map_t[d_s] - bm_map[d_s])
                        for d_s in sec_sorted_dates
                        if d_s in bm_map and d_s in sec_map_t and d_s in bm_end and d_s in sec_end
                    ]
                else:
                    aligned = [
                        (d_s, d_s, sec_map_t[d_s] - bm_map[d_s])
                        for d_s in sec_sorted_dates
                        if d_s in bm_map and d_s in sec_map_t
                    ]
                if not aligned:
                    continue
                ds_key = tuple(a[0] for a in aligned)
                rd_key = tuple(a[1] for a in aligned)
                sec_groups[(ds_key, rd_key)][f"{name}::{tgt}"] = [a[2] for a in aligned]

        sec_oos_all: dict[str, list[tuple[str, float, float]]] = {}
        sec_mdl_all: dict[str, tuple[list[float], list[float], float, list[float]] | None] = {}
        for (ds_key, rd_key), y_map in sec_groups.items():
            d_list = list(ds_key)
            r_list = list(rd_key)
            x_list = [sec_basis_by_d[d_s] for d_s in d_list]
            o_m, m_m = _walk_forward_expanding_ridge_batch(
                d_list,
                x_list,
                r_list,
                y_map,
                lam=sec_lam,
                min_train=min_train,
                final_before_date=resolved_date,
            )
            sec_oos_all.update(o_m)
            sec_mdl_all.update(m_m)

        for item in valid_items:
            name = str(item["name"])
            etf_sym = str(item["etf_symbol"])
            ek = f"ETF_{etf_sym}"

            preds: dict[str, float] = {}
            top_drivers: list[dict[str, Any]] = []
            for tgt in ("gap", "o2c", "c2c", "fwd3"):
                k_id = f"{name}::{tgt}"
                for d_s, p_val, y_val in sec_oos_all.get(k_id) or []:
                    oos_by_tgt[tgt][d_s].append((p_val, y_val, name))
                mdl = sec_mdl_all.get(k_id)
                if mdl is not None and sec_basis_cur is not None:
                    p_cur, contribs = _predict_with_attrib(mdl, sec_basis_cur)
                    preds[tgt] = p_cur
                    if tgt == "o2c":
                        drvs = [
                            {
                                "key": _SECTOR_FACTOR_META[j][0],
                                "label": _SECTOR_FACTOR_META[j][1],
                                "raw_pct": round(sec_basis_cur[j], 2),
                                "contrib_pct": round(contribs[j], 3),
                            }
                            for j in range(min(len(contribs), len(_SECTOR_FACTOR_META)))
                        ]
                        drvs.sort(key=lambda r: abs(r["contrib_pct"]), reverse=True)
                        top_drivers = drvs[:3]
                else:
                    preds[tgt] = 0.0

            quant_score = (
                w_o2c * preds["o2c"]
                + w_c2c * preds["c2c"]
                + w_fwd3 * (preds["fwd3"] / 3.0)
                + w_gap * preds["gap"]
            )

            # Aggregate PIT pre-open event sentiment across constituent SW sectors
            sw_members = item.get("sw_sectors") or [name]
            ev_s_vals: list[float] = []
            ev_fresh_sum = 0.0
            ev_fresh_cnt = 0
            ev_lead = ""
            ev_lead_pol = "neutral"
            ev_lead_url = ""
            best_ev_rank = -1.0
            for sw_nm in sw_members:
                ei = sector_event_map.get(sw_nm)
                if not ei:
                    continue
                ev_s_vals.append(float(ei["sentiment_index"]))
                ev_fresh_sum += float(ei["fresh_net"])
                ev_fresh_cnt += int(ei["fresh_count"])
                rank_v = abs(float(ei["sentiment_index"])) + float(ei["fresh_count"]) * 6.0
                if ei.get("lead_summary") and rank_v > best_ev_rank:
                    best_ev_rank = rank_v
                    ev_lead = str(ei["lead_summary"])
                    ev_lead_pol = str(ei.get("lead_polarity") or "neutral")
                    ev_lead_url = str(ei.get("lead_url") or "")

            sent_idx = round(sum(ev_s_vals) / len(ev_s_vals), 1) if ev_s_vals else 0.0
            event_ov = 0.0
            if bool(ov_cfg.get("enabled", True)) and (sent_idx != 0.0 or ev_fresh_sum != 0.0):
                raw_ov = sent_idx * sec_sent_scale + _clamp(ev_fresh_sum, -60.0, 60.0) * sec_fresh_scale
                event_ov = _clamp(raw_ov, -max_sec_ov, max_sec_ov)

            final_score = quant_score + event_ov

            pre_5d = prepared[ek]["r5"].get(dc_prev) if dc_prev else None
            pos_60d = prepared[ek]["pos60"].get(dc_prev) if dc_prev else None
            crowded_5d = pre_5d is not None and float(pre_5d) >= crowd_5d_thr
            gap_fade_warn = preds["gap"] >= gap_chase_thr and preds["o2c"] <= gap_chase_o2c

            # Resonance / Divergence Tagging
            if quant_score >= res_q_min and sent_idx >= res_s_min:
                res_code, res_label = "resonant_bull", "🔥 外盘与消息共振偏强"
            elif quant_score <= -res_q_min and sent_idx <= -res_s_min:
                res_code, res_label = "resonant_bear", "❄️ 外盘与消息共振承压"
            elif sent_idx >= div_s_min and quant_score <= div_q_max:
                res_code, res_label = "news_vs_quant_div", "⚡ 消息暖但外盘逆风（看早盘承接）"
            elif sent_idx <= -div_s_min and quant_score >= abs(div_q_max):
                res_code, res_label = "stealth_quant", "👀 消息偏冷但跨市场模型偏强"
            elif quant_score >= 0.14:
                res_code, res_label = "quant_tailwind", "🌐 跨市场传导顺风"
            elif quant_score <= -0.14:
                res_code, res_label = "quant_headwind", "🌬️ 跨市场传导承压"
            else:
                res_code, res_label = "neutral", "⚖️ 因子均衡分化"

            # Actionable plain-Chinese signal badge (strictly non-advisory)
            if gap_fade_warn:
                sig_code, sig_label, sig_tone = "gap_fade", "⚠️ 高开防兑现", "warn"
            elif final_score >= 0.22 and not crowded_5d:
                sig_code, sig_label, sig_tone = "strong_bull", "🟢 重点看强", "up"
            elif final_score >= 0.22 and crowded_5d:
                sig_code, sig_label, sig_tone = "crowded_bull", "🟡 偏强但防追高", "warn"
            elif final_score >= 0.08:
                sig_code, sig_label, sig_tone = "mild_bull", "🌤️ 温和占优", "up"
            elif final_score <= -0.22:
                sig_code, sig_label, sig_tone = "strong_bear", "🔴 短期承压", "down"
            elif final_score <= -0.08:
                sig_code, sig_label, sig_tone = "mild_bear", "🌧️ 偏弱观察", "down"
            else:
                sig_code, sig_label, sig_tone = "neutral", "⚪ 中性轮动", "info"

            rows_out.append(
                {
                    "id": str(item.get("id") or name),
                    "icon": str(item.get("icon") or "📊"),
                    "name": name,
                    "plain": str(item.get("plain") or ""),
                    "style": str(item.get("style") or ""),
                    "style_zh": _STYLE_PLAIN.get(str(item.get("style") or ""), ""),
                    "etf_symbol": etf_sym,
                    "etf_name": str(item.get("etf_name") or ""),
                    "etf_is_proxy": bool(item.get("etf_is_proxy", False)),
                    "gap_excess_pct": round(preds["gap"], 2),
                    "o2c_excess_pct": round(preds["o2c"], 2),
                    "c2c_excess_pct": round(preds["c2c"], 2),
                    "fwd3_excess_pct": round(preds["fwd3"], 2),
                    "quant_score_pct": round(quant_score, 3),
                    "event_overlay_pct": round(event_ov, 3),
                    "final_score_pct": round(final_score, 3),
                    "sentiment_index": sent_idx,
                    "fresh_event_count": ev_fresh_cnt,
                    "pre_5d_ret_pct": None if pre_5d is None else round(float(pre_5d), 2),
                    "pos_60d_pct": None if pos_60d is None else round(float(pos_60d), 1),
                    "crowded_5d": crowded_5d,
                    "gap_fade_warning": gap_fade_warn,
                    "resonance_code": res_code,
                    "resonance_label": res_label,
                    "signal_code": sig_code,
                    "signal_label": sig_label,
                    "signal_tone": sig_tone,
                    "drivers": top_drivers,
                    "lead_event": ev_lead,
                    "lead_polarity": ev_lead_pol,
                    "lead_url": ev_lead_url,
                    "sw_sectors": list(sw_members),
                }
            )

        rows_out.sort(key=lambda r: (-r["final_score_pct"], -r["o2c_excess_pct"], r["name"]))
        for idx_r, r in enumerate(rows_out, start=1):
            r["rank"] = idx_r

        oos_stats: dict[str, Any] = {}
        if include_oos_backtest:
            for tgt in ("gap", "o2c", "c2c", "fwd3"):
                oos_stats[tgt] = _summarize_sector_oos(oos_by_tgt[tgt], top_k=top_k, min_hc_hist=min_hc_hist)
        return rows_out, oos_stats

    super_specs = [
        {
            "id": str(s["id"]),
            "icon": str(s.get("icon") or "🧭"),
            "name": str(s["name"]),
            "plain": str(s.get("plain") or ""),
            "style": str(s.get("style") or "offensive"),
            "etf_symbol": str(s["primary_etf"]),
            "etf_name": str(s.get("primary_etf_name") or ""),
            "sw_sectors": [str(x) for x in (s.get("sw_sectors") or [])],
        }
        for s in (mr_rules.get("super_sectors") or [])
        if s.get("primary_etf")
    ]

    unique_sw_specs: list[dict[str, Any]] = []
    seen_etfs: set[str] = set()
    for sec in smap.sectors:
        if not sec.etf_symbol or sec.name == "综合":
            continue
        if sec.etf_symbol in seen_etfs:
            continue
        seen_etfs.add(sec.etf_symbol)
        unique_sw_specs.append(
            {
                "id": sec.name,
                "icon": "📊",
                "name": sec.name,
                "plain": sec.etf_name,
                "etf_symbol": sec.etf_symbol,
                "etf_name": sec.etf_name,
                "etf_is_proxy": bool(sec.etf_is_proxy),
                "sw_sectors": [sec.name],
            }
        )

    super_rows, super_oos = _forecast_sector_universe(super_specs, top_k=2)
    sw_rows, sw_oos = _forecast_sector_universe(unique_sw_specs, top_k=5)

    top_super_n = int(sc_cfg.get("top_super_count", 3))
    bot_super_n = int(sc_cfg.get("bottom_super_count", 2))
    top_sw_n = int(sc_cfg.get("top_sw_count", 5))
    bot_sw_n = int(sc_cfg.get("bottom_sw_count", 5))

    # Avoid promoting high-open-fade-warning sectors as headline bullish leaders unless no clean candidate exists
    top_bullish_super = (
        [r for r in super_rows if r["final_score_pct"] > 0 and not r["gap_fade_warning"]][:top_super_n]
        or [r for r in super_rows if not r["gap_fade_warning"]][:top_super_n]
        or super_rows[:top_super_n]
    )
    top_caution_super = list(reversed(super_rows[-bot_super_n:])) if len(super_rows) >= bot_super_n else []
    intraday_best_super = sorted(super_rows, key=lambda r: -r["o2c_excess_pct"])[:top_super_n]
    intraday_best_sw = sorted(sw_rows, key=lambda r: -r["o2c_excess_pct"])[:top_sw_n]
    divergence_sectors = [
        r for r in super_rows if r["resonance_code"] in ("news_vs_quant_div", "stealth_quant")
    ] + [r for r in sw_rows if r["resonance_code"] == "news_vs_quant_div"]

    # Build crisp plain-Chinese 1-line executive takeaway (strictly non-advisory!)
    csi_fc = indices_out.get("CSI300") or next(iter(indices_out.values()), None)
    headline_parts: list[str] = []
    if csi_fc:
        g = csi_fc["gap"]
        c = csi_fc["c2c"]
        scn = csi_fc["intraday_scenario"]
        headline_parts.append(
            f"{resolved_date} 盘前大盘定调【{csi_fc['stance_label']}】："
            f"沪深300 预计{g['dir_zh']}（{g['pred_pct']:+.2f}%，高开概率 {g['prob_up_pct']:.0f}%），"
            f"全天预期 {c['pred_pct']:+.2f}%（收涨概率 {c['prob_up_pct']:.0f}%），"
            f"盘中形态指向「{scn['label']}」，风格偏向「{style_pref['label']}」。"
        )
    if top_bullish_super:
        b_names = "、".join(r["name"] for r in top_bullish_super[:2])
        headline_parts.append(f"行业强弱：相对占优方向为「{b_names}」")
    if top_caution_super:
        c_names = "、".join(r["name"] for r in top_caution_super[:2])
        headline_parts.append(f"，短期承压方向为「{c_names}」。")
    summary_zh = "".join(headline_parts) or "历史行情样本积累中，待同步 45 个以上交易日行情后启用全量盘前校准。"

    # Check live frozen forecast ledger accuracy if store provided (PIT-filtered when replaying past dates)
    ledger_cutoff = resolved_date if session_phase in ("historical_replay", "post_close_audit") else None
    ledger_eval = (
        evaluate_forecast_ledger(store, raw_ph, strict_before_date=ledger_cutoff)
        if store is not None
        else {"total_recorded": 0, "graded_count": 0, "rows": []}
    )

    return {
        "schema_version": FORECAST_SCHEMA_VERSION,
        "rules_version": str(rules.get("version", "pre-open-forecast-v1")),
        "generated_at": now_utc8_iso(),
        "as_of_utc8": now_dt.isoformat(timespec="seconds"),
        "target_trade_date": resolved_date,
        "session_phase": session_phase,
        "session_badge": session_badge,
        "calibration_mode": calibration_mode,
        "china_adr_enabled": use_adr,
        "train_days_available": len(mkt_feats_by_d),
        "overnight_us_date": cur_mkt_meta.get("us_date", ""),
        "cn_prev_date": cur_mkt_meta.get("cn_prev_date", ""),
        "summary_zh": summary_zh,
        "a50_barometer": a50_barometer,
        "broad_market": {
            "primary_key": "CSI300",
            "primary": csi_fc,
            "indices": list(indices_out.values()),
            "style_preference": style_pref,
            "style_spreads": style_rows,
            "drivers": primary_drivers,
            "macro_sentiment_index": round(macro_sent_idx, 1),
        },
        "sectors": {
            "super_sectors": super_rows,
            "top_bullish_super": top_bullish_super,
            "top_caution_super": top_caution_super,
            "intraday_best_super": intraday_best_super,
            "sw_sectors": sw_rows,
            "top_bullish_sw": sw_rows[:top_sw_n],
            "top_caution_sw": list(reversed(sw_rows[-bot_sw_n:])) if len(sw_rows) >= bot_sw_n else [],
            "intraday_best_sw": intraday_best_sw,
            "divergences": divergence_sectors[:4],
        },
        "oos_scorecard": {
            "broad_market": oos_market_stats if include_oos_backtest else {},
            "intraday_path": path_oos if include_oos_backtest else {},
            "style_spreads": style_oos if include_oos_backtest else {},
            "super_sectors": super_oos if include_oos_backtest else {},
            "sw_sectors": sw_oos if include_oos_backtest else {},
        },
        "live_ledger": ledger_eval,
        "disclaimer": "本模块基于 100% 确定性严格 PIT 跨市场量化校准与归档客观事件合成，附真实样本外回测与逐日复盘账本，仅供投研参考，不构成买卖建议。",
    }


# ============================================================================
# Append-Only Pre-Open Forecast Ledger & Automatic Post-Close Grading
# ============================================================================

_LEDGER_REL = Path("views") / "forecast_history.jsonl"
_LATEST_JSON_REL = Path("views") / "pre_open_forecast.json"
_LATEST_MD_REL = Path("views") / "pre_open_forecast.md"


def record_pre_open_forecast(
    store: JsonlArchiveStore,
    forecast: dict[str, Any],
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Freeze one compact pre-open forecast record per target_trade_date in views/forecast_history.jsonl."""
    tdate = str(forecast.get("target_trade_date") or "").strip()
    if not tdate:
        return {"recorded": False, "reason": "missing_target_date"}

    ledger_path = store.data_dir / _LEDGER_REL
    existing_dates: set[str] = set()
    if ledger_path.is_file():
        for line in ledger_path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                d_val = str(obj.get("target_trade_date") or "")
                if d_val:
                    existing_dates.add(d_val)
            except ValueError:
                continue

    if tdate in existing_dates and not force:
        return {"recorded": False, "reason": "already_recorded", "target_trade_date": tdate, "path": str(ledger_path)}

    bm = forecast.get("broad_market") or {}
    pri = bm.get("primary") or {}
    secs = forecast.get("sectors") or {}
    record = {
        "schema_version": FORECAST_SCHEMA_VERSION,
        "target_trade_date": tdate,
        "recorded_at": now_utc8_iso(),
        "session_phase": str(forecast.get("session_phase") or ""),
        "calibration_mode": str(forecast.get("calibration_mode") or ""),
        "china_adr_enabled": bool(forecast.get("china_adr_enabled", False)),
        "csi300_gap_pred_pct": (pri.get("gap") or {}).get("pred_pct"),
        "csi300_gap_prob_up_pct": (pri.get("gap") or {}).get("prob_up_pct"),
        "csi300_c2c_pred_pct": (pri.get("c2c") or {}).get("pred_pct"),
        "csi300_c2c_prob_up_pct": (pri.get("c2c") or {}).get("prob_up_pct"),
        "csi300_c2c_confidence": (pri.get("c2c") or {}).get("confidence"),
        "csi300_o2c_pred_pct": (pri.get("o2c") or {}).get("pred_pct"),
        "stance_label": str(pri.get("stance_label") or ""),
        "intraday_scenario": str((pri.get("intraday_scenario") or {}).get("code") or ""),
        "top_super_etfs": [
            {"name": r["name"], "etf_symbol": r["etf_symbol"], "score": r["final_score_pct"]}
            for r in (secs.get("top_bullish_super") or [])[:3]
        ],
        "bot_super_etfs": [
            {"name": r["name"], "etf_symbol": r["etf_symbol"], "score": r["final_score_pct"]}
            for r in (secs.get("top_caution_super") or [])[:2]
        ],
        "top_sw_etfs": [
            {"name": r["name"], "etf_symbol": r["etf_symbol"], "score": r["final_score_pct"]}
            for r in (secs.get("top_bullish_sw") or [])[:5]
        ],
        "bot_sw_etfs": [
            {"name": r["name"], "etf_symbol": r["etf_symbol"], "score": r["final_score_pct"]}
            for r in (secs.get("top_caution_sw") or [])[:5]
        ],
    }
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    store.guard.assert_clean(line, context="forecast_ledger_append")
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(line)
    return {"recorded": True, "target_trade_date": tdate, "path": str(ledger_path)}


def evaluate_forecast_ledger(
    store: JsonlArchiveStore,
    price_history: dict[str, list[dict[str, Any]]] | None = None,
    *,
    max_recent_rows: int = 20,
    strict_before_date: str | None = None,
) -> dict[str, Any]:
    """Automatically grade past frozen pre-open forecasts against closed bars in price_history.json."""
    ledger_path = store.data_dir / _LEDGER_REL
    if not ledger_path.is_file():
        return {"total_recorded": 0, "graded_count": 0, "rows": []}

    by_date: dict[str, dict[str, Any]] = {}
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        td = str(obj.get("target_trade_date") or "").strip()
        if strict_before_date and td >= strict_before_date:
            continue
        if td and td not in by_date:
            # Keep the EARLIEST pre-open frozen forecast for each trade date (strictly immutable audit!)
            by_date[td] = obj

    if not by_date:
        return {"total_recorded": 0, "graded_count": 0, "rows": []}

    raw_ph = price_history if price_history is not None else load_price_history_snapshot(store)
    prepared = _prepare_price_series(raw_ph, strict_before_date=strict_before_date)
    csi = prepared.get("CSI300") or {}
    csi_gap_map = csi.get("gap") or {}
    csi_c2c_map = csi.get("c2c") or {}
    csi_o2c_map = csi.get("o2c") or {}

    graded_rows: list[dict[str, Any]] = []
    gap_hits = gap_n = c2c_hits = c2c_n = sec_hits = sec_n = 0
    sec_ls_sum = 0.0

    for td in sorted(by_date.keys()):
        rec = by_date[td]
        act_gap = csi_gap_map.get(td)
        act_c2c = csi_c2c_map.get(td)
        act_o2c = csi_o2c_map.get(td)
        if act_gap is None or act_c2c is None:
            graded_rows.append(
                {
                    "date": td,
                    "status": "pending",
                    "stance_label": rec.get("stance_label", ""),
                    "pred_gap_pct": rec.get("csi300_gap_pred_pct"),
                    "pred_c2c_pct": rec.get("csi300_c2c_pred_pct"),
                }
            )
            continue

        pg = rec.get("csi300_gap_pred_pct")
        pc = rec.get("csi300_c2c_pred_pct")
        g_hit = bool(pg is not None and float(pg) * act_gap > 0)
        c_hit = bool(pc is not None and float(pc) * act_c2c > 0)
        if pg is not None and float(pg) != 0 and act_gap != 0:
            gap_n += 1
            if g_hit:
                gap_hits += 1
        if pc is not None and float(pc) != 0 and act_c2c != 0:
            c2c_n += 1
            if c_hit:
                c2c_hits += 1

        # Grade Top vs Bottom Super-Sector excess return (close-to-close)
        top_ex: list[float] = []
        bot_ex: list[float] = []
        for x in rec.get("top_super_etfs") or []:
            ek = f"ETF_{x.get('etf_symbol', '')}"
            if ek in prepared and td in prepared[ek]["c2c"]:
                top_ex.append(prepared[ek]["c2c"][td] - act_c2c)
        for x in rec.get("bot_super_etfs") or []:
            ek = f"ETF_{x.get('etf_symbol', '')}"
            if ek in prepared and td in prepared[ek]["c2c"]:
                bot_ex.append(prepared[ek]["c2c"][td] - act_c2c)
        sec_spread: float | None = None
        if top_ex and bot_ex:
            sec_spread = round((sum(top_ex) / len(top_ex)) - (sum(bot_ex) / len(bot_ex)), 2)
            sec_n += 1
            sec_ls_sum += sec_spread
            if sec_spread > 0:
                sec_hits += 1

        graded_rows.append(
            {
                "date": td,
                "status": "graded",
                "stance_label": rec.get("stance_label", ""),
                "pred_gap_pct": pg,
                "actual_gap_pct": round(act_gap, 2),
                "gap_hit": g_hit,
                "pred_c2c_pct": pc,
                "actual_c2c_pct": round(act_c2c, 2),
                "actual_o2c_pct": None if act_o2c is None else round(act_o2c, 2),
                "c2c_hit": c_hit,
                "sector_ls_pct": sec_spread,
            }
        )

    graded_only = [r for r in graded_rows if r["status"] == "graded"]
    return {
        "total_recorded": len(by_date),
        "graded_count": len(graded_only),
        "gap_hit_pct": round(100.0 * gap_hits / gap_n, 1) if gap_n else None,
        "c2c_hit_pct": round(100.0 * c2c_hits / c2c_n, 1) if c2c_n else None,
        "sector_ls_mean_pct": round(sec_ls_sum / sec_n, 2) if sec_n else None,
        "sector_win_pct": round(100.0 * sec_hits / sec_n, 1) if sec_n else None,
        "rows": list(reversed(graded_rows[-max_recent_rows:])),
    }


def write_pre_open_forecast_views(
    store: JsonlArchiveStore,
    forecast: dict[str, Any],
) -> dict[str, str]:
    """Write derived views/pre_open_forecast.json & views/pre_open_forecast.md (0 LLM, SecretLeakGuard checked)."""
    json_path = store.data_dir / _LATEST_JSON_REL
    md_path = store.data_dir / _LATEST_MD_REL
    json_text = json.dumps(forecast, ensure_ascii=False, indent=2) + "\n"
    md_text = render_pre_open_forecast_markdown(forecast, include_backtest=True)
    store.guard.assert_clean(json_text, context="pre_open_forecast_json")
    store.guard.assert_clean(md_text, context="pre_open_forecast_md")
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json_text, encoding="utf-8")
    md_path.write_text(md_text, encoding="utf-8")
    return {"json": str(json_path), "md": str(md_path)}


# ============================================================================
# Human-Readable Markdown Renderer
# ============================================================================


def _fmt_pct(v: float | None, digits: int = 2) -> str:
    if v is None:
        return "--"
    return f"{v:+.{digits}f}%"


def render_pre_open_forecast_markdown(
    forecast: dict[str, Any],
    *,
    include_backtest: bool = True,
) -> str:
    """Render a crisp, transparent Markdown pre-open market & sector forecast with OOS verification."""
    tdate = str(forecast.get("target_trade_date") or "")
    bm = forecast.get("broad_market") or {}
    pri = bm.get("primary") or {}
    secs = forecast.get("sectors") or {}
    oos = forecast.get("oos_scorecard") or {}
    style_pref = bm.get("style_preference") or {}

    lines = [
        f"# 🎯 Event Radar 盘前大盘与行业量化预测（{tdate}）",
        "",
        f"> {forecast.get('session_badge', '')} | 模式: `{forecast.get('calibration_mode', '')}` | "
        f"海外中国ETF校准: `{'已启用(ASHR+FXI)' if forecast.get('china_adr_enabled') else '兜底模式(SPX)'}` | "
        f"隔夜锚日: `{forecast.get('overnight_us_date') or '-'}` | A股前收日: `{forecast.get('cn_prev_date') or '-'}`",
        f"> **核心结论**：{forecast.get('summary_zh', '')}",
        "",
        "## 1. 大盘开盘前预测（严格 PIT · 零未来函数）",
        "",
        "| 宽基指数 | 定位 | 预计开盘缺口 | 高开概率 | 预计全天涨跌 | 收涨概率 | 置信度 | 预计盘中形态 |",
        "|---|---|---:|---:|---:|---:|---|---|",
    ]
    conf_zh = {"high": "🔥 高置信", "medium": "🟡 中等", "low": "⚪ 震荡低置信"}
    for row in bm.get("indices") or []:
        g = row["gap"]
        c = row["c2c"]
        scn = row["intraday_scenario"]
        lines.append(
            f"| **{row['name']}** (`{row['key']}`) | {row['role']} | {_fmt_pct(g['pred_pct'])} | {g['prob_up_pct']:.0f}% | "
            f"{_fmt_pct(c['pred_pct'])} | {c['prob_up_pct']:.0f}% | {conf_zh.get(c['confidence'], c['confidence'])} | "
            f"{scn['icon']} {scn['label']} |"
        )

    if pri:
        scn = pri.get("intraday_scenario") or {}
        lines.extend(
            [
                "",
                f"- **风格偏向**：{style_pref.get('icon', '⚖️')} **{style_pref.get('label', '')}**"
                + (
                    "（"
                    + " · ".join(
                        f"{s['label']} 开盘 {_fmt_pct(s.get('gap_spread_pct'))} / 全天 {_fmt_pct(s.get('c2c_spread_pct'))}"
                        for s in (bm.get("style_spreads") or [])
                    )
                    + "）"
                    if bm.get("style_spreads")
                    else ""
                ),
                f"- **盘中节奏提醒**：{scn.get('icon', '')} **{scn.get('label', '')}** — {scn.get('hint', '')}",
            ]
        )

    drivers = bm.get("drivers") or []
    if drivers:
        lines.extend(["", "### 🔍 沪深300 全天预测因子归因（完全透明）", ""])
        for d_row in drivers[:6]:
            sign_word = "支撑" if d_row["contrib_pct"] >= 0 else "拖累"
            lines.append(
                f"- **{d_row['label']}**：隔夜/前值 `{d_row['raw_pct']:+.2f}` → 对沪深300预期{sign_word} **`{d_row['contrib_pct']:+.3f}%`**"
            )

    lines.extend(
        [
            "",
            "## 2. 七大宏观行业强弱预测（相对沪深300 超额预期）",
            "",
            "| 排名 | 宏观大板块 | 主ETF | 开盘超额 | 盘中承接(O2C) | 全天超额 | 3日波段 | 事件叠层 | 综合研判 | 信号共振/提醒 |",
            "|---:|---|---|---:|---:|---:|---:|---:|---|---|",
        ]
    )
    for r in secs.get("super_sectors") or []:
        flags = r["resonance_label"]
        if r.get("crowded_5d"):
            flags += f" · 近5日已涨{r['pre_5d_ret_pct']:+.1f}%"
        lines.append(
            f"| #{r['rank']} | {r['icon']} **{r['name']}** | `{r['etf_symbol']}` | "
            f"{_fmt_pct(r['gap_excess_pct'])} | **{_fmt_pct(r['o2c_excess_pct'])}** | "
            f"{_fmt_pct(r['c2c_excess_pct'])} | {_fmt_pct(r['fwd3_excess_pct'])} | "
            f"{_fmt_pct(r['event_overlay_pct'])} | {r['signal_label']} | {flags} |"
        )

    top_sw = secs.get("top_bullish_sw") or []
    bot_sw = secs.get("top_caution_sw") or []
    if top_sw or bot_sw:
        lines.extend(["", "### 📊 申万细分行业精选（Top 5 看强 vs Bottom 5 承压，按可交易盘中+波段超额排序）", ""])
        if top_sw:
            lines.append(
                "- **相对看强 Top 5**："
                + " · ".join(
                    f"**{r['name']}**(`{r['etf_symbol']}` 开盘{_fmt_pct(r['gap_excess_pct'])} / 盘中{_fmt_pct(r['o2c_excess_pct'])} / 3日{_fmt_pct(r['fwd3_excess_pct'])})"
                    for r in top_sw
                )
            )
        if bot_sw:
            lines.append(
                "- **短期承压 Bottom 5**："
                + " · ".join(
                    f"**{r['name']}**(`{r['etf_symbol']}` 开盘{_fmt_pct(r['gap_excess_pct'])} / 盘中{_fmt_pct(r['o2c_excess_pct'])})"
                    for r in bot_sw
                )
            )

    if include_backtest and oos.get("broad_market"):
        lines.extend(
            [
                "",
                "## 3. 严格 Walk-Forward 样本外历史实证（零未来函数，实时重算）",
                "",
                "| 预测目标 | 样本外天数 | 全样本胜率 | 高置信胜率 | 基准上涨率 | 全样本多空/日 | 前后半段稳定性 |",
                "|---|---:|---:|---:|---:|---:|---|",
            ]
        )
        bm_oos = oos.get("broad_market") or {}
        for ikey, label in (("CSI300", "沪深300"), ("SHCOMP", "上证指数"), ("CYB", "创业板指"), ("STAR50", "科创50")):
            if ikey not in bm_oos:
                continue
            for tgt, tlbl in (("gap", "开盘缺口"), ("c2c", "全天涨跌"), ("o2c", "盘中O2C")):
                st = bm_oos[ikey].get(tgt) or {}
                if not st.get("n"):
                    continue
                if ikey != "CSI300" and tgt == "o2c":
                    continue
                hc_s = f"**{st['high_conf_hit_pct']}%** (n={st['high_conf_n']})" if st.get("high_conf_hit_pct") is not None else "--"
                stab = f"H1 {st['h1_hit_pct']}% / H2 {st['h2_hit_pct']}%" if st.get("h1_hit_pct") is not None else "--"
                lines.append(
                    f"| {label} · {tlbl} | {st['n']} | **{st['all_hit_pct']}%** | {hc_s} | "
                    f"{st['base_up_pct']}% | {_fmt_pct(st['all_ls_pct'], 3)} | {stab} |"
                )

        ip_oos = oos.get("intraday_path") or {}
        if ip_oos.get("gap_down_rebound_hit_pct") is not None:
            lines.append(
                f"\n- **低开高走修复预警（OOS）**：触发 **{ip_oos['gap_down_rebound_n']}** 次，实盘盘中收红修复命中率 **{ip_oos['gap_down_rebound_hit_pct']}%**。"
            )

        lines.extend(
            [
                "",
                "| 行业轮动维度 | 样本外天数 | 日均 RankIC | t 统计量 | 多头Top超额 | 空头Bot超额 | Top-Bot 价差 | Top>Bot胜率 |",
                "|---|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for ukey, ulbl in (("super_sectors", "7大宏观板块"), ("sw_sectors", "27个独立申万行业")):
            u_oos = oos.get(ukey) or {}
            for tgt, tlbl in (("gap", "开盘缺口超额"), ("o2c", "盘中O2C超额"), ("c2c", "全天C2C超额"), ("fwd3", "3日波段超额")):
                st = u_oos.get(tgt) or {}
                if st.get("rank_ic") is None:
                    continue
                lines.append(
                    f"| {ulbl} · {tlbl} | {st['n_days']} | **{st['rank_ic']:+.3f}** | {st['t_stat']:+.2f} | "
                    f"{_fmt_pct(st['top_excess_pct'], 3)} | {_fmt_pct(st['bot_excess_pct'], 3)} | "
                    f"**{_fmt_pct(st['ls_spread_pct'], 3)}** | {st['top_beats_bot_pct']}% |"
                )

    ledger = forecast.get("live_ledger") or {}
    if int(ledger.get("total_recorded") or 0) > 0:
        lines.extend(
            [
                "",
                "## 4. 盘前冻存实盘复盘账本 (`views/forecast_history.jsonl`)",
                "",
                f"- 累计冻存盘前预测 **{ledger['total_recorded']}** 天，已收盘验真 **{ledger['graded_count']}** 天"
                + (
                    f"（沪深300 开盘命中率 **{ledger['gap_hit_pct']}%** · 全天命中率 **{ledger['c2c_hit_pct']}%** · "
                    f"行业 Top-Bot 均值 **{_fmt_pct(ledger.get('sector_ls_mean_pct'))}**）"
                    if ledger.get("graded_count", 0) > 0
                    else "（等待收盘行情入库后自动核验）"
                ),
            ]
        )

    lines.extend(["", f"> _{forecast.get('disclaimer', '')}_", ""])
    return "\n".join(lines)


def compact_forecast_summary(forecast: dict[str, Any]) -> dict[str, Any]:
    """Return a compact, token-efficient summary suitable for AI judgment, static API, and dashboard."""
    bm = forecast.get("broad_market") or {}
    pri = bm.get("primary") or {}
    secs = forecast.get("sectors") or {}
    oos = forecast.get("oos_scorecard") or {}
    csi_oos = (oos.get("broad_market") or {}).get("CSI300") or {}
    sup_oos = oos.get("super_sectors") or {}
    sw_oos = oos.get("sw_sectors") or {}
    all_super = [r for r in (secs.get("super_sectors") or []) if isinstance(r, dict)]

    # Top 3 and Bottom 3 macro super-sectors (weakest-first for bottom 3)
    top_bull_super = [r for r in (secs.get("top_bullish_super") or []) if isinstance(r, dict)][:3]
    if len(top_bull_super) < 3 and all_super:
        top_bull_super = all_super[:3]

    if len(all_super) >= 3:
        bottom_super = list(reversed(all_super[-3:]))
    else:
        bottom_super = [r for r in (secs.get("top_caution_super") or []) if isinstance(r, dict)][:3]

    drivers = [d for d in (bm.get("drivers") or []) if isinstance(d, dict)]
    china_adr_drivers = [
        {
            "key": d.get("key", ""),
            "label": d.get("label", ""),
            "raw_pct": d.get("raw_pct"),
            "contrib_pct": d.get("contrib_pct"),
        }
        for d in drivers
        if str(d.get("key") or "") in ("china_overnight", "a50_fut", "us_ashr", "us_fxi")
        or any(tok in str(d.get("label") or "") for tok in ("A50", "中概", "ASHR", "FXI", "海外中国"))
    ]
    a50 = forecast.get("a50_barometer")
    a50_compact = (
        {
            "price": a50.get("price"),
            "change_pct": a50.get("change_pct"),
            "trade_date": a50.get("trade_date"),
        }
        if isinstance(a50, dict)
        else None
    )

    return {
        "target_trade_date": forecast.get("target_trade_date", ""),
        "generated_at": forecast.get("generated_at", ""),
        "session_phase": forecast.get("session_phase", ""),
        "session_badge": forecast.get("session_badge", ""),
        "calibration_mode": forecast.get("calibration_mode", ""),
        "china_adr_enabled": bool(forecast.get("china_adr_enabled", False)),
        "overnight_us_date": forecast.get("overnight_us_date", ""),
        "cn_prev_date": forecast.get("cn_prev_date", ""),
        "summary_zh": forecast.get("summary_zh", ""),
        "a50_barometer": a50_compact,
        "china_adr_signals": china_adr_drivers,
        "primary_index": {
            "key": pri.get("key", "CSI300"),
            "name": pri.get("name", "沪深300"),
            "stance_label": pri.get("stance_label", ""),
            "gap_pred_pct": (pri.get("gap") or {}).get("pred_pct"),
            "gap_prob_up_pct": (pri.get("gap") or {}).get("prob_up_pct"),
            "c2c_pred_pct": (pri.get("c2c") or {}).get("pred_pct"),
            "c2c_prob_up_pct": (pri.get("c2c") or {}).get("prob_up_pct"),
            "c2c_confidence": (pri.get("c2c") or {}).get("confidence"),
            "o2c_pred_pct": (pri.get("o2c") or {}).get("pred_pct"),
            "intraday_scenario": (pri.get("intraday_scenario") or {}).get("label", ""),
            "intraday_hint": (pri.get("intraday_scenario") or {}).get("hint", ""),
        },
        "indices": [
            {
                "key": r.get("key", ""),
                "name": r.get("name", ""),
                "gap_pred_pct": (r.get("gap") or {}).get("pred_pct"),
                "gap_prob_up_pct": (r.get("gap") or {}).get("prob_up_pct"),
                "c2c_pred_pct": (r.get("c2c") or {}).get("pred_pct"),
                "c2c_prob_up_pct": (r.get("c2c") or {}).get("prob_up_pct"),
                "confidence": (r.get("c2c") or {}).get("confidence"),
                "scenario": (r.get("intraday_scenario") or {}).get("label", ""),
            }
            for r in (bm.get("indices") or [])
            if isinstance(r, dict)
        ],
        "style_preference": (bm.get("style_preference") or {}).get("label", ""),
        "top_drivers": [
            {
                "label": d.get("label", ""),
                "raw_pct": d.get("raw_pct"),
                "contrib_pct": d.get("contrib_pct"),
            }
            for d in drivers[:4]
        ],
        "top_bullish_super": [
            {
                "name": r.get("name", ""),
                "etf_symbol": r.get("etf_symbol", ""),
                "gap_excess_pct": r.get("gap_excess_pct"),
                "o2c_excess_pct": r.get("o2c_excess_pct"),
                "c2c_excess_pct": r.get("c2c_excess_pct"),
                "fwd3_excess_pct": r.get("fwd3_excess_pct"),
                "signal_label": r.get("signal_label", ""),
                "resonance_label": r.get("resonance_label", ""),
            }
            for r in top_bull_super
        ],
        "top_caution_super": [
            {
                "name": r.get("name", ""),
                "etf_symbol": r.get("etf_symbol", ""),
                "gap_excess_pct": r.get("gap_excess_pct"),
                "o2c_excess_pct": r.get("o2c_excess_pct"),
                "c2c_excess_pct": r.get("c2c_excess_pct"),
                "signal_label": r.get("signal_label", ""),
            }
            for r in bottom_super
        ],
        "intraday_best_super": [
            {
                "name": r.get("name", ""),
                "etf_symbol": r.get("etf_symbol", ""),
                "o2c_excess_pct": r.get("o2c_excess_pct"),
            }
            for r in (secs.get("intraday_best_super") or [])[:3]
            if isinstance(r, dict)
        ],
        "top_bullish_sw": [
            {
                "name": r.get("name", ""),
                "etf_symbol": r.get("etf_symbol", ""),
                "o2c_excess_pct": r.get("o2c_excess_pct"),
                "fwd3_excess_pct": r.get("fwd3_excess_pct"),
                "signal_label": r.get("signal_label", ""),
            }
            for r in (secs.get("top_bullish_sw") or [])[:5]
            if isinstance(r, dict)
        ],
        "top_caution_sw": [
            {
                "name": r.get("name", ""),
                "etf_symbol": r.get("etf_symbol", ""),
                "o2c_excess_pct": r.get("o2c_excess_pct"),
            }
            for r in (secs.get("top_caution_sw") or [])[:5]
            if isinstance(r, dict)
        ],
        "oos_highlights": {
            "csi300_gap_hit_pct": (csi_oos.get("gap") or {}).get("all_hit_pct"),
            "csi300_gap_hc_hit_pct": (csi_oos.get("gap") or {}).get("high_conf_hit_pct"),
            "csi300_c2c_hit_pct": (csi_oos.get("c2c") or {}).get("all_hit_pct"),
            "csi300_c2c_hc_hit_pct": (csi_oos.get("c2c") or {}).get("high_conf_hit_pct"),
            "csi300_base_up_pct": (csi_oos.get("c2c") or {}).get("base_up_pct"),
            "oos_days": (csi_oos.get("c2c") or {}).get("n"),
            "super_gap_ic": (sup_oos.get("gap") or {}).get("rank_ic"),
            "super_o2c_ic": (sup_oos.get("o2c") or {}).get("rank_ic"),
            "super_o2c_ls_pct": (sup_oos.get("o2c") or {}).get("ls_spread_pct"),
            "sw_gap_ic": (sw_oos.get("gap") or {}).get("rank_ic"),
            "sw_o2c_ic": (sw_oos.get("o2c") or {}).get("rank_ic"),
            "sw_fwd3_ic": (sw_oos.get("fwd3") or {}).get("rank_ic"),
        },
        "live_ledger": {
            "total_recorded": (forecast.get("live_ledger") or {}).get("total_recorded", 0),
            "graded_count": (forecast.get("live_ledger") or {}).get("graded_count", 0),
            "c2c_hit_pct": (forecast.get("live_ledger") or {}).get("c2c_hit_pct"),
            "gap_hit_pct": (forecast.get("live_ledger") or {}).get("gap_hit_pct"),
            "sector_ls_mean_pct": (forecast.get("live_ledger") or {}).get("sector_ls_mean_pct"),
        },
    }


__all__ = [
    "DEFAULT_FORECAST_RULES",
    "FORECAST_SCHEMA_VERSION",
    "build_pre_open_forecast",
    "compact_forecast_summary",
    "evaluate_forecast_ledger",
    "load_pre_open_forecast_rules",
    "record_pre_open_forecast",
    "render_pre_open_forecast_markdown",
    "resolve_forecast_target_date",
    "write_pre_open_forecast_views",
]
