"""Offline unit tests for the strict PIT Pre-Open Broad-Market & Industry Forecast Engine."""

from __future__ import annotations

import copy
import io
import json
import math
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from pathlib import Path

from event_radar.ai_judgment import build_judgment_context
from event_radar.api_export import assert_safe_public_export
from event_radar.briefing import _FORBIDDEN_ADVICE_RE
from event_radar.cli import main as cli_main
from event_radar.digest import render_daily_digest, render_telegram_digest_html
from event_radar.mcp_server import EventRadarMcpServer
from event_radar.models import (
    UTC_PLUS_8,
    L0Event,
    L1Fact,
    L2ImpulseRecord,
    compute_content_sha256,
    compute_event_id,
)
from event_radar.pre_open_forecast import (
    _classify_intraday_scenario,
    _walk_forward_expanding_ridge,
    build_pre_open_forecast,
    compact_forecast_summary,
    evaluate_forecast_ledger,
    load_pre_open_forecast_rules,
    record_pre_open_forecast,
    render_pre_open_forecast_markdown,
    resolve_forecast_target_date,
)
from event_radar.scoring import format_replay_markdown, run_score_replay
from event_radar.security import SecretLeakGuard
from event_radar.storage import JsonlArchiveStore
from event_radar.views import build_archive_views


def _trading_weekdays(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _build_synthetic_causal_price_history(
    n_days: int = 96,
    *,
    include_china_adr: bool = True,
) -> tuple[list[str], dict[str, list[dict[str, float | str]]]]:
    """Build deterministic synthetic multi-market OHLC bars with clear overnight -> A-share causal structure."""
    dates = _trading_weekdays(date(2026, 7, 1), n_days)
    ph: dict[str, list[dict[str, float | str]]] = {}

    def _gen_factor_series(freq: float, phase: float, amp: float) -> list[float]:
        return [
            amp * (0.7 * math.sin(i * freq + phase) + 0.3 * math.cos(i * (freq * 1.73) - phase))
            for i in range(n_days)
        ]

    # Overnight factors realized on US date d_{i-1} (strictly < d_i)
    ashr_o2c = _gen_factor_series(0.37, 0.2, 1.8)
    fxi_o2c = _gen_factor_series(0.41, 0.5, 1.7)
    smh_r = _gen_factor_series(0.53, 1.1, 2.2)
    spx_r = _gen_factor_series(0.29, 0.8, 1.1)
    us10y_r = _gen_factor_series(0.61, 2.0, 1.3)
    dxy_r = _gen_factor_series(0.47, 1.5, 0.7)
    xau_r = _gen_factor_series(0.31, 2.4, 1.4)
    brent_r = _gen_factor_series(0.43, 0.9, 1.8)
    cu_r = _gen_factor_series(0.39, 1.8, 1.3)
    cn10y_r = _gen_factor_series(0.23, 0.4, 0.25)

    def _build_ohlc_from_returns(
        gaps: list[float],
        o2cs: list[float],
        base: float = 100.0,
    ) -> list[dict[str, float | str]]:
        bars: list[dict[str, float | str]] = []
        px = base
        for idx, d_s in enumerate(dates):
            if idx == 0:
                o = px
                c = px
            else:
                o = px * (1.0 + gaps[idx] / 100.0)
                c = o * (1.0 + o2cs[idx] / 100.0)
            hi = max(o, c) * 1.004
            lo = min(o, c) * 0.996
            bars.append({"d": d_s, "o": round(o, 4), "h": round(hi, 4), "l": round(lo, 4), "c": round(c, 4)})
            px = c
        return bars

    # US & macro series
    ph["SPX"] = _build_ohlc_from_returns([0.0] * n_days, spx_r, base=6000.0)
    ph["NDX"] = _build_ohlc_from_returns([0.0] * n_days, [0.6 * s + 0.4 * m for s, m in zip(spx_r, smh_r, strict=True)], base=21000.0)
    ph["US_SMH"] = _build_ohlc_from_returns([0.0] * n_days, smh_r, base=250.0)
    ph["US_QQQ"] = _build_ohlc_from_returns([0.0] * n_days, [0.5 * s + 0.5 * m for s, m in zip(spx_r, smh_r, strict=True)], base=500.0)
    ph["US_XLK"] = _build_ohlc_from_returns([0.0] * n_days, [0.4 * s + 0.6 * m for s, m in zip(spx_r, smh_r, strict=True)], base=230.0)
    ph["US10Y"] = _build_ohlc_from_returns([0.0] * n_days, us10y_r, base=4.3)
    ph["DXY"] = _build_ohlc_from_returns([0.0] * n_days, dxy_r, base=104.0)
    ph["USDCNH"] = _build_ohlc_from_returns([0.0] * n_days, [0.6 * x for x in dxy_r], base=7.2)
    ph["XAU"] = _build_ohlc_from_returns([0.0] * n_days, xau_r, base=2700.0)
    ph["BRENT"] = _build_ohlc_from_returns([0.0] * n_days, brent_r, base=76.0)
    ph["LME_CU"] = _build_ohlc_from_returns([0.0] * n_days, cu_r, base=9500.0)
    ph["CN10Y_ETF"] = _build_ohlc_from_returns([0.0] * n_days, cn10y_r, base=135.0)
    if include_china_adr:
        ph["US_ASHR"] = _build_ohlc_from_returns([0.1 * math.sin(i) for i in range(n_days)], ashr_o2c, base=28.0)
        ph["US_FXI"] = _build_ohlc_from_returns([0.1 * math.cos(i) for i in range(n_days)], fxi_o2c, base=32.0)

    # A-share broad indices driven strictly by previous day's overnight factors (zero lookahead)
    csi_gap = [0.0]
    csi_o2c = [0.0]
    star_gap = [0.0]
    star_o2c = [0.0]
    for i in range(1, n_days):
        ov_cn = 0.5 * (ashr_o2c[i - 1] + fxi_o2c[i - 1]) if include_china_adr else spx_r[i - 1]
        noise = 0.12 * math.sin(i * 1.91)
        g_csi = 0.45 * ov_cn + 0.18 * smh_r[i - 1] - 0.12 * dxy_r[i - 1] + noise
        o_csi = 0.25 * ov_cn - 0.15 * us10y_r[i - 1] + 0.10 * smh_r[i - 1] - 0.08 * math.cos(i * 2.13)
        csi_gap.append(g_csi)
        csi_o2c.append(o_csi)
        star_gap.append(g_csi + 0.35 * smh_r[i - 1] - 0.10 * us10y_r[i - 1])
        star_o2c.append(o_csi + 0.20 * smh_r[i - 1])

    ph["CSI300"] = _build_ohlc_from_returns(csi_gap, csi_o2c, base=4000.0)
    ph["SHCOMP"] = _build_ohlc_from_returns([0.85 * g for g in csi_gap], [0.85 * o for o in csi_o2c], base=3400.0)
    ph["CYB"] = _build_ohlc_from_returns([1.15 * g for g in csi_gap], [1.10 * o for o in csi_o2c], base=2200.0)
    ph["CSI1000"] = _build_ohlc_from_returns([1.05 * g for g in csi_gap], [1.05 * o for o in csi_o2c], base=6100.0)
    ph["STAR50"] = _build_ohlc_from_returns(star_gap, star_o2c, base=1050.0)

    # 7 Macro Super-Sector primary ETFs with distinct, orthogonal cross-market sensitivities
    sector_betas = {
        "ETF_159997.SZ": (0.45, 0.35, -0.25, 0.0, 0.0, 0.0),    # Hard Tech / Electronics: +SMH, -US10Y
        "ETF_516160.SH": (0.25, 0.15, -0.10, 0.0, 0.15, 0.20),  # New Energy: +SMH, +Cu
        "ETF_512400.SH": (0.0, -0.05, 0.05, 0.45, 0.35, 0.40),  # Resources / Gold: +XAU, +BRENT, +Cu
        "ETF_159886.SZ": (0.15, 0.10, 0.0, 0.0, 0.0, 0.25),     # Manufacturing
        "ETF_512010.SH": (-0.05, 0.0, -0.35, 0.10, 0.0, 0.0),   # Healthcare: -US10Y
        "ETF_515170.SH": (-0.15, -0.10, 0.10, 0.0, -0.15, 0.0), # Consumer: -BRENT
        "ETF_512800.SH": (-0.30, -0.25, 0.35, 0.0, 0.0, -0.10), # Banks / Dividend: +US10Y, -SMH
    }
    for ek, (b_smh_g, b_smh_o, b_10y, b_xau, b_oil, b_cu) in sector_betas.items():
        sg = [0.0]
        so = [0.0]
        for i in range(1, n_days):
            sg.append(
                csi_gap[i]
                + b_smh_g * smh_r[i - 1]
                + b_10y * us10y_r[i - 1]
                + b_xau * xau_r[i - 1]
                + b_oil * brent_r[i - 1]
                + b_cu * cu_r[i - 1]
                + 0.08 * math.sin(i * 1.3 + hash(ek) % 7)
            )
            so.append(
                csi_o2c[i]
                + b_smh_o * smh_r[i - 1]
                + 0.8 * b_10y * us10y_r[i - 1]
                + 0.7 * b_xau * xau_r[i - 1]
                + 0.6 * b_oil * brent_r[i - 1]
                + 0.7 * b_cu * cu_r[i - 1]
                + 0.08 * math.cos(i * 1.7 + hash(ek) % 5)
            )
        ph[ek] = _build_ohlc_from_returns(sg, so, base=1.25)

    return dates, ph


def _make_event_pair(
    *,
    title: str,
    captured_at: str,
    sector: str,
    polarity: str = "positive",
    impact_scope: str = "industry",
) -> tuple[L0Event, L1Fact]:
    url = f"https://example.com/{compute_content_sha256(title, captured_at)[:12]}"
    eid = compute_event_id("flash:cls", url, title)
    ev = L0Event(
        event_id=eid,
        source="flash:cls",
        url=url,
        title=title,
        snippet=title,
        published_at=captured_at,
        captured_at=captured_at,
        content_sha256=compute_content_sha256(title, title),
        lang="zh",
    )
    fact = L1Fact(
        event_id=eid,
        extracted_at=captured_at,
        model_version="rule-fallback-v2",
        schema_version="l1.v2",
        is_noise=False,
        event_type="policy_macro" if impact_scope == "macro" else "industry_supply",
        is_unexpected=True,
        origin_market="A_share",
        fact_summary=title,
        sectors=[sector],
        tags=[sector],
        fact_polarity=polarity,
        confirmation_level="official",
        impact_scope=impact_scope,
        entities=[sector],
        a_share_link_level="core_supply_chain",
        linked_targets=[sector],
        key_numbers=[],
    )
    return ev, fact


class TestPreOpenForecast(unittest.TestCase):
    def test_strict_pit_invariance_bars_quotes_events_and_fwd3_embargo(self) -> None:
        dates, ph = _build_synthetic_causal_price_history(n_days=90, include_china_adr=True)
        target_d = dates[-3]  # Has 2 future bars after it in `ph`

        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(Path(tmp) / "data_repo")
            # Seed 1 pre-open event (< 09:25)
            pre_ev, pre_fact = _make_event_pair(
                title="工信部加快算力芯片与电子产业链专项支持",
                captured_at=f"{target_d}T08:40:00+08:00",
                sector="电子",
                polarity="positive",
            )
            store.append_l0([pre_ev])
            store.append_l1([pre_fact], {pre_ev.event_id: target_d})

            base = build_pre_open_forecast(
                store=store,
                target_date=target_d,
                as_of_utc8=datetime.fromisoformat(f"{target_d}T09:10:00+08:00"),
                price_history=ph,
                quotes={},
                include_oos_backtest=True,
            )

            # Now heavily corrupt ALL bars >= target_d, add a future bar, pass same-day live quote,
            # AND append an intraday negative shock at 10:00 (> 09:25 cutoff)
            ph_corrupt = copy.deepcopy(ph)
            for _k, bars in ph_corrupt.items():
                for b in bars:
                    if str(b["d"]) >= target_d:
                        b["o"] = float(b["o"]) * 1.45
                        b["h"] = float(b["h"]) * 1.55
                        b["l"] = float(b["l"]) * 0.65
                        b["c"] = float(b["c"]) * 1.40
                bars.append({"d": "2026-12-31", "o": 9999.0, "h": 9999.0, "l": 9999.0, "c": 9999.0})

            post_ev, post_fact = _make_event_pair(
                title="盘中突发重大监管风险冲击电子板块",
                captured_at=f"{target_d}T10:05:00+08:00",
                sector="电子",
                polarity="negative",
            )
            store.append_l0([post_ev])
            store.append_l1([post_fact], {post_ev.event_id: target_d})

            mutated = build_pre_open_forecast(
                store=store,
                target_date=target_d,
                as_of_utc8=datetime.fromisoformat(f"{target_d}T09:10:00+08:00"),
                price_history=ph_corrupt,
                quotes={
                    "CSI300": {"price": 9999.0, "open": 9999.0, "high": 9999.0, "low": 9999.0, "trade_date": target_d},
                    "A50_FUT": {"price": 15000.0, "change_pct": 5.0, "trade_date": target_d},
                },
                include_oos_backtest=True,
            )

            b_clean = {k: v for k, v in base.items() if k not in ("generated_at", "as_of_utc8", "a50_barometer")}
            m_clean = {k: v for k, v in mutated.items() if k not in ("generated_at", "as_of_utc8", "a50_barometer")}
            self.assertEqual(b_clean, m_clean, "Future bars/quotes/post-09:25 events leaked into PIT forecast!")

        # Direct realization-date embargo proof on _walk_forward_expanding_ridge (fwd3 horizon)
        row_dates = _trading_weekdays(date(2026, 7, 1), 65)
        rows_a = [
            (row_dates[i], [math.sin(i * 0.3), math.cos(i * 0.5)], math.sin(i * 0.3) * 0.8, row_dates[i + 2])
            for i in range(60)
        ]
        rows_b = [list(r) for r in rows_a]
        # Corrupt target y at idx=55 whose realization date is row_dates[57] (> row_dates[56] and == row_dates[57])
        rows_b[55][2] = 9999.0
        rows_b_t = [tuple(r) for r in rows_b]
        oos_a, _ = _walk_forward_expanding_ridge(rows_a, lam=10.0, min_train=45)
        oos_b, _ = _walk_forward_expanding_ridge(rows_b_t, lam=10.0, min_train=45)
        map_a = {d: p for d, p, _ in oos_a}
        map_b = {d: p for d, p, _ in oos_b}
        # Predictions on row_dates[56] and row_dates[57] MUST be identical because row 55 realizes at close of row_dates[57]
        self.assertAlmostEqual(map_a[row_dates[56]], map_b[row_dates[56]], places=10)
        self.assertAlmostEqual(map_a[row_dates[57]], map_b[row_dates[57]], places=10)
        # Prediction on row_dates[58] (> row_dates[57]) MAY see row 55
        self.assertNotAlmostEqual(map_a[row_dates[58]], map_b[row_dates[58]], places=3)

    def test_expanding_ridge_learns_causal_signal_and_fallback_modes(self) -> None:
        dates, ph_adr = _build_synthetic_causal_price_history(n_days=96, include_china_adr=True)
        target_d = dates[-1]
        fc = build_pre_open_forecast(None, target_date=target_d, price_history=ph_adr, quotes={}, include_oos_backtest=True)

        self.assertEqual(fc["calibration_mode"], "calibrated_wf_ridge")
        self.assertTrue(fc["china_adr_enabled"])
        csi_oos = fc["oos_scorecard"]["broad_market"]["CSI300"]
        self.assertGreaterEqual(csi_oos["gap"]["all_hit_pct"], 75.0)
        self.assertGreaterEqual(csi_oos["c2c"]["all_hit_pct"], 70.0)

        sup_oos = fc["oos_scorecard"]["super_sectors"]
        self.assertGreater(sup_oos["gap"]["rank_ic"], 0.35)
        self.assertGreater(sup_oos["o2c"]["rank_ic"], 0.25)

        # Without US_ASHR/US_FXI: gracefully falls back to SPX anchor
        _, ph_no_adr = _build_synthetic_causal_price_history(n_days=96, include_china_adr=False)
        fc_fb = build_pre_open_forecast(None, target_date=target_d, price_history=ph_no_adr, quotes={}, include_oos_backtest=True)
        self.assertEqual(fc_fb["calibration_mode"], "calibrated_wf_ridge")
        self.assertFalse(fc_fb["china_adr_enabled"])
        self.assertIsNotNone(fc_fb["broad_market"]["primary"])

        # Cold-start (< 45 bars): gracefully switches to prior_cold_start without crashing
        short_ph = {k: v[:20] for k, v in ph_adr.items()}
        fc_cold = build_pre_open_forecast(None, target_date=dates[19], price_history=short_ph, quotes={}, include_oos_backtest=True)
        self.assertEqual(fc_cold["calibration_mode"], "prior_cold_start")
        self.assertIsNotNone(fc_cold["broad_market"]["primary"])

    def test_intraday_scenarios_date_resolver_and_bounded_overlay(self) -> None:
        rules = load_pre_open_forecast_rules()
        self.assertEqual(_classify_intraday_scenario(-0.45, 0.25, -0.20, rules)["code"], "gap_down_rebound")
        self.assertEqual(_classify_intraday_scenario(0.45, -0.20, 0.25, rules)["code"], "gap_up_fade_risk")
        self.assertEqual(_classify_intraday_scenario(0.15, 0.20, 0.35, rules)["code"], "trend_up")
        self.assertEqual(_classify_intraday_scenario(-0.15, -0.20, -0.35, rules)["code"], "trend_down")
        self.assertEqual(_classify_intraday_scenario(0.05, -0.02, 0.03, rules)["code"], "chop_range")

        # Session phase & trading calendar resolution (pre-open, intraday, post-close, weekend)
        td1, ph1, _ = resolve_forecast_target_date(as_of_utc8=datetime(2026, 12, 15, 8, 30, tzinfo=UTC_PLUS_8))
        self.assertEqual((td1, ph1), ("2026-12-15", "pre_open_live"))
        td2, ph2, _ = resolve_forecast_target_date(as_of_utc8=datetime(2026, 12, 15, 11, 0, tzinfo=UTC_PLUS_8))
        self.assertEqual((td2, ph2), ("2026-12-15", "intraday_tracking"))
        td3, ph3, _ = resolve_forecast_target_date(as_of_utc8=datetime(2026, 12, 15, 16, 30, tzinfo=UTC_PLUS_8))
        self.assertEqual((td3, ph3), ("2026-12-16", "next_session_preview"))
        td4, ph4, _ = resolve_forecast_target_date(as_of_utc8=datetime(2026, 12, 19, 10, 0, tzinfo=UTC_PLUS_8))
        self.assertEqual((td4, ph4), ("2026-12-21", "next_session_preview"))

        # Bounded event overlay: flood extreme macro & sector events and verify strict cap compliance
        dates, ph = _build_synthetic_causal_price_history(n_days=70, include_china_adr=True)
        target_d = dates[-1]
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(Path(tmp) / "data_repo")
            l0s, l1s = [], []
            for i in range(12):
                ev, f = _make_event_pair(
                    title=f"重大央行降准财政发力支持经济超预期第{i}条",
                    captured_at=f"{target_d}T08:{10 + i:02d}:00+08:00",
                    sector="宏观与全市场",
                    polarity="positive",
                    impact_scope="macro",
                )
                l0s.append(ev)
                l1s.append(f)
                ev2, f2 = _make_event_pair(
                    title=f"电子半导体行业重大订单放量涨价第{i}条",
                    captured_at=f"{target_d}T08:{25 + i:02d}:00+08:00",
                    sector="电子",
                    polarity="positive",
                )
                l0s.append(ev2)
                l1s.append(f2)
            store.append_l0(l0s)
            store.append_l1(l1s, {e.event_id: target_d for e in l0s})

            fc = build_pre_open_forecast(store, target_date=target_d, price_history=ph, quotes={})
            csi_ov = abs(float(fc["broad_market"]["primary"]["c2c"]["event_overlay_pct"]))
            self.assertLessEqual(csi_ov, 0.18 + 1e-6)
            for row in fc["sectors"]["super_sectors"]:
                self.assertLessEqual(abs(float(row["event_overlay_pct"])), 0.30 + 1e-6)

            md = render_pre_open_forecast_markdown(fc, include_backtest=True)
            self.assertIsNone(_FORBIDDEN_ADVICE_RE.search(md), "Forecast Markdown must never emit forbidden trading advice!")

    def test_ledger_idempotency_grading_cli_mcp_views_digest_and_ai_integration(self) -> None:
        dates, ph = _build_synthetic_causal_price_history(n_days=80, include_china_adr=True)
        d_prev = dates[-2]  # Has closed bar in `ph` so ledger can auto-grade it
        d_last = dates[-1]

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            state_dir = Path(tmp) / "state"
            store = JsonlArchiveStore(data_dir)

            # Seed price_history.json + quotes.json + 1 event + 1 L2 record
            (data_dir / "views").mkdir(parents=True, exist_ok=True)
            (data_dir / "views" / "price_history.json").write_text(
                json.dumps({"updated_at": f"{d_last}T15:10:00+08:00", "series": ph}, ensure_ascii=False),
                encoding="utf-8",
            )
            (data_dir / "views" / "quotes.json").write_text(
                json.dumps(
                    {
                        "updated_at": f"{d_last}T08:30:00+08:00",
                        "quotes": {
                            "CSI300": {"price": 4000.0, "change_pct": 0.4, "trade_date": d_prev},
                            "SPX": {"price": 6000.0, "change_pct": 0.6, "trade_date": d_prev},
                            "A50_FUT": {"price": 13500.0, "change_pct": 0.5, "trade_date": d_prev},
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            ev, fact = _make_event_pair(
                title="半导体国产算力芯片重大突破订单落地",
                captured_at=f"{d_last}T08:30:00+08:00",
                sector="电子",
                polarity="positive",
            )
            store.append_l0([ev])
            store.append_l1([fact], {ev.event_id: d_last})
            store.append_l2(
                [
                    L2ImpulseRecord(
                        event_id=ev.event_id,
                        captured_at=ev.captured_at,
                        target_raw="电子",
                        sector="电子",
                        target_symbol="159997.SZ",
                        t1_date=d_last,
                        t3_date=None,
                        t5_date=None,
                        horizon_days=1,
                        next_open_gap_pct=0.8,
                        open_to_close_t1_pct=1.1,
                        max_impulse_3d_pct=None,
                        close_t3_pct=None,
                        max_impulse_5d_pct=None,
                        close_t5_pct=None,
                        labeled_at=f"{d_last}T16:00:00+08:00",
                        market="A_share",
                        benchmark_symbol="CSI300",
                        excess_gap_pct=0.6,
                        excess_t1_intraday_pct=0.9,
                        excess_t1_close_pct=1.5,
                    )
                ]
            )

            # 1. Record forecast for d_prev & verify idempotency + post-close auto-grading
            fc_prev = build_pre_open_forecast(store, target_date=d_prev, price_history=ph, quotes={})
            r1 = record_pre_open_forecast(store, fc_prev)
            r2 = record_pre_open_forecast(store, fc_prev)
            self.assertTrue(r1["recorded"])
            self.assertFalse(r2["recorded"])
            self.assertEqual(r2["reason"], "already_recorded")

            graded = evaluate_forecast_ledger(store, ph)
            self.assertEqual(graded["total_recorded"], 1)
            self.assertEqual(graded["graded_count"], 1)
            self.assertEqual(graded["rows"][0]["status"], "graded")
            self.assertIsNotNone(graded["rows"][0]["actual_c2c_pct"])

            # 2. CLI `forecast --record --write-views --format json`
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    ["forecast", "--data-dir", str(data_dir), "--date", d_last, "--record", "--write-views", "--format", "json"]
                )
            self.assertEqual(rc, 0)
            cli_fc = json.loads(buf.getvalue())
            self.assertEqual(cli_fc["target_trade_date"], d_last)
            self.assertTrue(cli_fc["record_status"]["recorded"])
            self.assertTrue((data_dir / "views" / "pre_open_forecast.json").is_file())
            self.assertTrue((data_dir / "views" / "pre_open_forecast.md").is_file())
            self.assertIn("primary_index", compact_forecast_summary(cli_fc))

            # 3. MCP `get_pre_open_forecast` tool
            srv = EventRadarMcpServer(data_dir=data_dir, state_dir=state_dir)
            mcp_resp = srv.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "get_pre_open_forecast", "arguments": {"date": d_last, "format": "json"}},
                }
            )
            assert mcp_resp is not None
            self.assertNotIn("error", mcp_resp)
            mcp_fc = json.loads(mcp_resp["result"]["content"][0]["text"])
            self.assertEqual(mcp_fc["target_trade_date"], d_last)

            # 4. build_archive_views embeds forecast into dashboard HTML, README, and sanitized api/v1/pre_open_forecast.json
            view_res = build_archive_views(store=store)
            self.assertIn("pre_open_forecast", view_res)
            idx_html = (data_dir / "docs" / "index.html").read_text(encoding="utf-8")
            self.assertIn("pre-open-forecast-section", idx_html)
            self.assertIn('"pre_open_forecast":', idx_html)
            readme_md = (data_dir / "views" / "README.md").read_text(encoding="utf-8")
            self.assertIn("pre_open_forecast.md", readme_md)

            api_fc_path = data_dir / "docs" / "api" / "v1" / "pre_open_forecast.json"
            self.assertTrue(api_fc_path.is_file())
            api_fc_txt = api_fc_path.read_text(encoding="utf-8")
            assert_safe_public_export(api_fc_txt, guard=SecretLeakGuard(), context="api_v1:pre_open_forecast.json")
            api_fc_obj = json.loads(api_fc_txt)
            self.assertTrue(api_fc_obj["available"])
            self.assertIsNotNone(api_fc_obj["forecast"]["broad_market"]["primary"])

            # 5. Digest (Markdown & Telegram morning HTML) includes forecast & stays within Telegram limit
            md_digest, _ = render_daily_digest(store=store, date_str=d_last, window="morning")
            self.assertIn("盘前大盘与行业量化预测", md_digest)
            tg_pages, _, _ = render_telegram_digest_html(store=store, date_str=d_last, window="morning")
            self.assertEqual(len(tg_pages), 1)
            self.assertLessEqual(len(tg_pages[0]), 3800)
            self.assertIn("盘前大盘与行业量化预测", tg_pages[0])

            # 6. AI judgment context includes compact pre_open_forecast summary
            ctx, _stats, _rd, _rw = build_judgment_context(store=store, date_str=d_last, window="morning")
            self.assertIsNotNone(ctx["pre_open_forecast"])
            self.assertEqual(ctx["pre_open_forecast"]["target_trade_date"], d_last)

            # 7. score-replay exposes t1_gap_excess & t1_close_excess in ic_summary
            replay = run_score_replay(store=store, group_by="sector")
            self.assertIn("t1_gap_excess", replay["ic_summary"])
            self.assertIn("t1_close_excess", replay["ic_summary"])
            self.assertIn("Event Radar Score Replay", format_replay_markdown(replay))


if __name__ == "__main__":
    unittest.main()
