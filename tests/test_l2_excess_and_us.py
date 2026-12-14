"""Offline unit tests for A-share & US multi-benchmark L2 excess returns, pre-5d run-up, and US PIT alignment."""

from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from event_radar.briefing import PLAIN_GLOSSARY
from event_radar.cli import main as cli_main
from event_radar.labeling import (
    DailyBar,
    find_t1_index,
    label_impulse_dataset,
    load_price_history_bundle,
    resolve_us_targets,
)
from event_radar.mcp_server import run_mcp_stdio
from event_radar.models import UTC_PLUS_8, L1Fact, L2ImpulseRecord, RawFeedItem
from event_radar.quotes import _SINA_CORE_SPECS, _default_history_quote_keys, _sina_history_spec_map
from event_radar.scorecard import build_source_scorecard, format_scorecard_markdown
from event_radar.scoring import format_replay_markdown, run_score_replay
from event_radar.storage import JsonlArchiveStore


def _make_series(dates: list[str], closes: list[float], opens: list[float] | None = None) -> list[dict[str, float | str]]:
    out: list[dict[str, float | str]] = []
    for i, (d, c) in enumerate(zip(dates, closes, strict=True)):
        o = opens[i] if opens is not None else c
        h = max(o, c) * 1.01
        lo = min(o, c) * 0.99
        out.append({"d": d, "o": round(o, 4), "h": round(h, 4), "l": round(lo, 4), "c": round(c, 4)})
    return out


class TestL2ExcessAndUS(unittest.TestCase):
    def test_quotes_include_ashare_and_us_size_benchmarks(self) -> None:
        core_keys = {spec[0] for spec in _SINA_CORE_SPECS}
        hist_specs = _sina_history_spec_map()
        hist_keys = set(_default_history_quote_keys())

        for key in (
            "CSI300",
            "CSI500",
            "CSI1000",
            "CSI2000",
            "CYB",
            "STAR50",
            "US_SPY",
            "US_QQQ",
            "US_IWM",
            "SPX",
            "NDX",
            "AMZN",
            "ORCL",
            "ANET",
        ):
            self.assertIn(key, core_keys, f"missing {key} in _SINA_CORE_SPECS")
            self.assertIn(key, hist_specs, f"missing {key} in _sina_history_spec_map")
            self.assertIn(key, hist_keys, f"missing {key} in _default_history_quote_keys")

        for gkey in ("CSI500", "CSI1000", "CSI2000", "US_SPY", "US_IWM"):
            self.assertIn(gkey, PLAIN_GLOSSARY)

    def test_us_pit_alignment_est_edt_and_close_cutoff(self) -> None:
        # Winter EST (UTC-5): 21:00 UTC+8 == 08:00 EST (<09:30 -> same day); 22:45 UTC+8 == 09:45 EST (>=09:30 -> next day)
        bars_winter = [
            DailyBar(symbol="NVDA", trade_date="2026-12-08", open=100, high=102, low=99, close=101, pre_close=100),
            DailyBar(symbol="NVDA", trade_date="2026-12-09", open=102, high=105, low=101, close=104, pre_close=101),
        ]
        self.assertEqual(find_t1_index(bars_winter, "2026-12-08T21:00:00+08:00", market="US"), 0)
        self.assertEqual(find_t1_index(bars_winter, "2026-12-08T22:45:00+08:00", market="US"), 1)

        # Summer EDT (UTC-4): 21:00 UTC+8 == 09:00 EDT (<09:30 -> same day); 21:45 UTC+8 == 09:45 EDT (>=09:30 -> next day)
        bars_summer = [
            DailyBar(symbol="NVDA", trade_date="2026-07-08", open=100, high=102, low=99, close=101, pre_close=100),
            DailyBar(symbol="NVDA", trade_date="2026-07-09", open=102, high=105, low=101, close=104, pre_close=101),
        ]
        self.assertEqual(find_t1_index(bars_summer, "2026-07-08T21:00:00+08:00", market="US"), 0)
        self.assertEqual(find_t1_index(bars_summer, "2026-07-08T21:45:00+08:00", market="US"), 1)

        # Market-specific EOD close guard in load_price_history_bundle:
        # At 2026-12-14 23:00 UTC+8 (= 2026-12-14 10:00 EST), A-share IS closed (>15:05) while US is intraday (<16:05 ET)
        with tempfile.TemporaryDirectory() as tmp:
            ph = Path(tmp) / "price_history.json"
            payload = {
                "updated_at": "2026-12-14T23:00:00+08:00",
                "series": {
                    "ETF_159997.SZ": _make_series(["2026-12-11", "2026-12-14"], [1.00, 1.05]),
                    "CSI1000": _make_series(["2026-12-11", "2026-12-14"], [6000.0, 6100.0]),
                    "NVDA": _make_series(["2026-12-11", "2026-12-14"], [130.0, 136.0]),
                    "US_SPY": _make_series(["2026-12-11", "2026-12-14"], [600.0, 603.0]),
                },
            }
            ph.write_text(json.dumps(payload), encoding="utf-8")

            b_mid_us = load_price_history_bundle(
                ph,
                now_dt=datetime(2026, 12, 14, 23, 0, 0, tzinfo=UTC_PLUS_8),
            )
            self.assertEqual([b.trade_date for b in b_mid_us.ashare_bars["159997.SZ"]], ["2026-12-11", "2026-12-14"])
            self.assertEqual([b.trade_date for b in b_mid_us.ashare_benchmarks["CSI1000"]], ["2026-12-11", "2026-12-14"])
            # US 2026-12-14 bar MUST be excluded before 16:05 ET!
            self.assertEqual([b.trade_date for b in b_mid_us.us_bars["NVDA"]], ["2026-12-11"])
            self.assertEqual([b.trade_date for b in b_mid_us.us_benchmarks["US_SPY"]], ["2026-12-11"])

            # After US close (2026-12-15 06:00 UTC+8 == 2026-12-14 17:00 EST > 16:05 ET)
            payload["updated_at"] = "2026-12-15T06:00:00+08:00"
            ph.write_text(json.dumps(payload), encoding="utf-8")
            b_after_us = load_price_history_bundle(
                ph,
                now_dt=datetime(2026, 12, 15, 6, 0, 0, tzinfo=UTC_PLUS_8),
            )
            self.assertEqual([b.trade_date for b in b_after_us.us_bars["NVDA"]], ["2026-12-11", "2026-12-14"])
            self.assertEqual([b.trade_date for b in b_after_us.us_benchmarks["US_SPY"]], ["2026-12-11", "2026-12-14"])

    def test_us_target_resolver_guards_apple_commodity_and_a_share_noise(self) -> None:
        avail = frozenset({"AAPL", "NVDA", "META", "US_SMH", "US_XLK"})
        ev_fruit = RawFeedItem(
            source="futures:czce",
            url="https://example.com/apple-fut",
            title="苹果期货主力合约大涨4%",
            snippet="红富士产区霜冻推升苹果期货",
        ).to_l0_event(captured_at="2026-12-09T10:00:00+08:00")
        f_fruit = L1Fact(
            event_id=ev_fruit.event_id,
            extracted_at=ev_fruit.captured_at,
            model_version="struct-v1",
            schema_version="l1.v2",
            is_noise=False,
            event_type="commodity_price",
            is_unexpected=True,
            origin_market="A_share",
            entities=["苹果期货"],
            a_share_link_level="theme_only",
            linked_targets=["农林牧渔"],
            key_numbers=["4%"],
            fact_summary="苹果期货主力上涨4%",
            sectors=["农林牧渔"],
        )
        self.assertEqual(resolve_us_targets(ev_fruit, f_fruit, avail), [])

        ev_meta = RawFeedItem(
            source="rss:tech",
            url="https://example.com/meta-capex",
            title="Meta raises 2026 AI capex guidance on NVIDIA Blackwell ramp",
            snippet="Data center spend raised to $70B",
        ).to_l0_event(captured_at="2026-12-09T20:00:00+08:00")
        f_meta = L1Fact(
            event_id=ev_meta.event_id,
            extracted_at=ev_meta.captured_at,
            model_version="rule-fallback-v2",
            schema_version="l1.v2",
            is_noise=False,
            event_type="earnings_surprise",
            is_unexpected=True,
            origin_market="US_tech",
            entities=["Meta", "NVIDIA"],
            a_share_link_level="core_supply_chain",
            linked_targets=["电子"],
            key_numbers=["$70B"],
            fact_summary="Meta raises AI capex on NVIDIA Blackwell",
            sectors=["电子"],
        )
        resolved_syms = {sym for _, sym, _ in resolve_us_targets(ev_meta, f_meta, avail)}
        self.assertIn("META", resolved_syms)
        self.assertIn("NVDA", resolved_syms)
        self.assertIn("US_SMH", resolved_syms)

    def test_multi_benchmark_excess_pre5d_replay_scorecard_and_mcp(self) -> None:
        # 10 weekday sessions: indices 0..5 are pre-event (pre_5d = idx5/idx0 - 1), idx6 = T1 (2026-12-09), idx8 = T3
        dates = [
            "2026-12-01",  # 0 (base for pre_5d of idx6)
            "2026-12-02",  # 1
            "2026-12-03",  # 2
            "2026-12-04",  # 3
            "2026-12-07",  # 4
            "2026-12-08",  # 5 (prev close right before T1)
            "2026-12-09",  # 6 -> T1
            "2026-12-10",  # 7 -> T2
            "2026-12-11",  # 8 -> T3
            "2026-12-14",  # 9 -> T4
        ]
        # A-share 电子ETF (159997.SZ): flat pre-5d (+1.0%), T1 open 1.02 (+0.99% gap), close 1.071 (+5.0% intraday), T3 close 1.122 (+10.0% vs T1 open)
        etf_closes = [1.00, 1.00, 1.005, 1.005, 1.008, 1.01, 1.071, 1.09, 1.122, 1.13]
        etf_opens = [1.00, 1.00, 1.00, 1.005, 1.005, 1.008, 1.02, 1.071, 1.09, 1.122]

        # A-share 通信ETF (515880.SH): already ran up +10% pre-5d (runup >=3%), then faded on T1 (-2.0% intraday)
        comm_closes = [2.00, 2.04, 2.08, 2.12, 2.16, 2.20, 2.205, 2.18, 2.16, 2.15]
        comm_opens = [2.00, 2.02, 2.06, 2.10, 2.14, 2.18, 2.25, 2.205, 2.18, 2.16]

        # A-share benchmarks with distinct T1 intraday returns:
        # CSI300: pre_5d 0%, T1 open 4000 -> close 4040 (+1.0% intraday), T3 close 4080 (+2.0% vs T1 open)
        csi300_c = [4000, 4000, 4000, 4000, 4000, 4000, 4040, 4060, 4080, 4090]
        csi300_o = [4000, 4000, 4000, 4000, 4000, 4000, 4000, 4040, 4060, 4080]
        # CSI500: T1 intraday +2.0%, T3 +4.0%
        csi500_c = [5000, 5000, 5000, 5000, 5000, 5000, 5100, 5150, 5200, 5210]
        csi500_o = [5000, 5000, 5000, 5000, 5000, 5000, 5000, 5100, 5150, 5200]
        # CSI1000: T1 intraday +3.0%, T3 +6.0% (small-cap surge -> smaller excess for 电子ETF than vs CSI300!)
        csi1000_c = [6000, 6000, 6000, 6000, 6000, 6000, 6180, 6240, 6360, 6400]
        csi1000_o = [6000, 6000, 6000, 6000, 6000, 6000, 6000, 6180, 6240, 6360]
        # CSI2000: T1 intraday +4.0%, T3 +7.0%
        csi2000_c = [1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.04, 1.05, 1.07, 1.08]
        csi2000_o = [1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.04, 1.05, 1.07]

        # US NVDA: oversold pre-5d (-5.0%), T1 open 100 -> close 106 (+6.0% intraday), T3 close 110 (+10.0%)
        nvda_c = [100.0, 99.0, 98.0, 97.0, 96.0, 95.0, 106.0, 108.0, 110.0, 111.0]
        nvda_o = [100.0, 99.5, 98.5, 97.5, 96.5, 95.5, 100.0, 106.0, 108.0, 110.0]
        # US_SPY: T1 intraday +1.0%, T3 +2.0%
        spy_c = [600, 600, 600, 600, 600, 600, 606, 609, 612, 615]
        spy_o = [600, 600, 600, 600, 600, 600, 600, 606, 609, 612]
        # US_QQQ: T1 intraday +2.0%, T3 +3.0%
        qqq_c = [500, 500, 500, 500, 500, 500, 510, 512, 515, 518]
        qqq_o = [500, 500, 500, 500, 500, 500, 500, 510, 512, 515]
        # US_IWM (Russell 2000 small cap): T1 intraday -1.0%, T3 -2.0%
        iwm_c = [200, 200, 200, 200, 200, 200, 198, 197, 196, 196]
        iwm_o = [200, 200, 200, 200, 200, 200, 200, 198, 197, 196]

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            store = JsonlArchiveStore(data_dir)
            ph_path = data_dir / "views" / "price_history.json"
            ph_path.parent.mkdir(parents=True, exist_ok=True)
            ph_path.write_text(
                json.dumps(
                    {
                        "updated_at": "2026-12-15T18:00:00+08:00",
                        "series": {
                            "ETF_159997.SZ": _make_series(dates, etf_closes, etf_opens),
                            "ETF_515880.SH": _make_series(dates, comm_closes, comm_opens),
                            "CSI300": _make_series(dates, csi300_c, csi300_o),
                            "CSI500": _make_series(dates, csi500_c, csi500_o),
                            "CSI1000": _make_series(dates, csi1000_c, csi1000_o),
                            "CSI2000": _make_series(dates, csi2000_c, csi2000_o),
                            "NVDA": _make_series(dates, nvda_c, nvda_o),
                            "US_SPY": _make_series(dates, spy_c, spy_o),
                            "US_QQQ": _make_series(dates, qqq_c, qqq_o),
                            "US_IWM": _make_series(dates, iwm_c, iwm_o),
                        },
                    }
                ),
                encoding="utf-8",
            )

            # Event 1: A-share 电子 pre-open 2026-12-09 08:30+08:00 (flat pre-5d)
            ev_cn1 = RawFeedItem(
                source="flash:cls",
                url="https://example.com/cn-elec",
                title="半导体封测订单大幅超预期",
                snippet="新增大额订单",
            ).to_l0_event(captured_at="2026-12-09T08:30:00+08:00")
            f_cn1 = L1Fact(
                event_id=ev_cn1.event_id,
                extracted_at=ev_cn1.captured_at,
                model_version="deepseek-flash",
                schema_version="l1.v2",
                is_noise=False,
                event_type="major_order",
                is_unexpected=True,
                origin_market="A_share",
                entities=["封测龙头"],
                a_share_link_level="core_supply_chain",
                linked_targets=["电子"],
                key_numbers=["30亿元"],
                fact_summary="封测订单超预期",
                sectors=["电子"],
                fact_polarity="positive",
                confirmation_level="official",
                impact_scope="industry",
            )

            # Event 2: A-share 通信 pre-open 2026-12-09 08:35+08:00 (already ran up +10% pre-5d -> high-open fade)
            ev_cn2 = RawFeedItem(
                source="flash:cls",
                url="https://example.com/cn-comm",
                title="光模块行业再迎招标落地",
                snippet="招标落地",
            ).to_l0_event(captured_at="2026-12-09T08:35:00+08:00")
            f_cn2 = L1Fact(
                event_id=ev_cn2.event_id,
                extracted_at=ev_cn2.captured_at,
                model_version="deepseek-flash",
                schema_version="l1.v2",
                is_noise=False,
                event_type="major_order",
                is_unexpected=True,
                origin_market="A_share",
                entities=["光模块"],
                a_share_link_level="core_supply_chain",
                linked_targets=["通信"],
                key_numbers=["10亿元"],
                fact_summary="光模块招标落地",
                sectors=["通信"],
                fact_polarity="positive",
                confirmation_level="official",
                impact_scope="industry",
            )

            # Event 3: US NVIDIA pre-open 2026-12-09 20:30+08:00 (= 07:30 EST < 09:30 -> US T1 = 2026-12-09)
            ev_us = RawFeedItem(
                source="rss:tech",
                url="https://example.com/us-nvda",
                title="NVIDIA unveils next-gen Rubin rack with 2x efficiency",
                snippet="Hyperscaler orders accelerate",
            ).to_l0_event(captured_at="2026-12-09T20:30:00+08:00")
            f_us = L1Fact(
                event_id=ev_us.event_id,
                extracted_at=ev_us.captured_at,
                model_version="deepseek-flash",
                schema_version="l1.v2",
                is_noise=False,
                event_type="product_launch",
                is_unexpected=True,
                origin_market="US_tech",
                entities=["NVIDIA"],
                a_share_link_level="core_supply_chain",
                linked_targets=[],
                key_numbers=["2x"],
                fact_summary="NVIDIA unveils Rubin rack",
                sectors=[],
                fact_polarity="positive",
                confirmation_level="official",
                impact_scope="industry",
            )

            store.append_l0([ev_cn1, ev_cn2, ev_us])
            store.append_l1(
                [f_cn1, f_cn2, f_us],
                {ev_cn1.event_id: "2026-12-09", ev_cn2.event_id: "2026-12-09", ev_us.event_id: "2026-12-09"},
            )

            # Seed legacy L2 rows:
            # 1) clean legacy row (same horizon=3, no benchmark)
            # 2) corrupted weekend-t3 legacy row (horizon=5 with Sat t3_date -> must lose to clean enriched row!)
            legacy_l2 = L2ImpulseRecord(
                event_id=ev_cn1.event_id,
                captured_at=ev_cn1.captured_at,
                target_raw="电子",
                sector="电子",
                target_symbol="159997.SZ",
                t1_date="2026-12-09",
                t3_date="2026-12-11",
                t5_date=None,
                horizon_days=3,
                next_open_gap_pct=0.99,
                open_to_close_t1_pct=5.0,
                max_impulse_3d_pct=11.1,
                close_t3_pct=10.0,
                max_impulse_5d_pct=None,
                close_t5_pct=None,
                labeled_at="2026-12-12T16:00:00+08:00",
            )
            corrupt_weekend_l2 = L2ImpulseRecord(
                event_id=ev_cn2.event_id,
                captured_at=ev_cn2.captured_at,
                target_raw="通信",
                sector="通信",
                target_symbol="515880.SH",
                t1_date="2026-12-09",
                t3_date="2026-12-12",  # Saturday synthetic bar -> inflated horizon=5 must be demoted!
                t5_date="2026-12-14",
                horizon_days=5,
                next_open_gap_pct=2.27,
                open_to_close_t1_pct=-2.0,
                max_impulse_3d_pct=0.5,
                close_t3_pct=-99.0,
                max_impulse_5d_pct=0.5,
                close_t5_pct=-99.0,
                labeled_at="2026-12-14T12:00:00+08:00",
            )
            store.append_l2([legacy_l2, corrupt_weekend_l2])
            l2_file = store.layer_path("l2", "2026-12-09")
            legacy_first_line = l2_file.read_text(encoding="utf-8").splitlines()[0]

            # Run CLI label-impulse --from-price-history --write-l2
            rc = cli_main(["label-impulse", "--data-dir", str(data_dir), "--from-price-history", "--write-l2"])
            self.assertEqual(rc, 0)

            # Verify historical line is 100% untouched (strictly append-only)
            all_lines = l2_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(all_lines[0], legacy_first_line)
            self.assertEqual(len(all_lines), 5)  # 2 legacy + 3 enriched (2 A-share + 1 US NVDA)

            # Repeat run must be 100% idempotent
            _recs2, st2 = label_impulse_dataset(store=store, from_price_history=True, write_l2=True)
            self.assertEqual(st2["written_l2"], 0)
            self.assertEqual(st2["a_share_records"], 2)
            self.assertEqual(st2["us_records"], 1)
            self.assertEqual(st2["a_share_benchmarks_loaded"], 4)
            self.assertEqual(st2["us_benchmarks_loaded"], 3)

            # Verify exact math on enriched records
            by_key = {(r.event_id, r.target_symbol): r for r in _recs2}
            r_elec = by_key[(ev_cn1.event_id, "159997.SZ")]
            self.assertEqual(r_elec.market, "A_share")
            self.assertEqual(r_elec.benchmark_symbol, "CSI300")
            self.assertAlmostEqual(r_elec.pre_5d_ret_pct or 0.0, 1.0, places=3)  # 1.01/1.00 - 1
            self.assertAlmostEqual(r_elec.excess_t1_intraday_pct or 0.0, 4.0, places=3)  # 5.0% - 1.0% (CSI300)
            self.assertAlmostEqual(r_elec.excess_by_benchmark["CSI500"]["t1_intraday"], 3.0, places=3)  # 5% - 2%
            self.assertAlmostEqual(r_elec.excess_by_benchmark["CSI1000"]["t1_intraday"], 2.0, places=3)  # 5% - 3%
            self.assertAlmostEqual(r_elec.excess_by_benchmark["CSI2000"]["t1_intraday"], 1.0, places=3)  # 5% - 4%
            self.assertAlmostEqual(r_elec.excess_by_benchmark["CSI1000"]["t3"], 4.0, places=3)  # 10% - 6%

            r_comm = by_key[(ev_cn2.event_id, "515880.SH")]
            self.assertAlmostEqual(r_comm.pre_5d_ret_pct or 0.0, 10.0, places=3)  # 2.20/2.00 - 1

            r_nvda = by_key[(ev_us.event_id, "NVDA")]
            self.assertEqual(r_nvda.market, "US")
            self.assertEqual(r_nvda.benchmark_symbol, "US_SPY")
            self.assertEqual(r_nvda.t1_date, "2026-12-09")
            self.assertAlmostEqual(r_nvda.pre_5d_ret_pct or 0.0, -5.0, places=3)  # 95/100 - 1
            self.assertAlmostEqual(r_nvda.excess_by_benchmark["US_SPY"]["t1_intraday"], 5.0, places=3)  # 6% - 1%
            self.assertAlmostEqual(r_nvda.excess_by_benchmark["US_QQQ"]["t1_intraday"], 4.0, places=3)  # 6% - 2%
            self.assertAlmostEqual(r_nvda.excess_by_benchmark["US_IWM"]["t1_intraday"], 7.0, places=3)  # 6% - (-1%)
            self.assertAlmostEqual(r_nvda.excess_by_benchmark["US_IWM"]["t3"], 12.0, places=3)  # 10% - (-2%)

            # Zero-recompute score-replay switching benchmarks: CSI1000 vs CSI2000 vs US_IWM
            rep_1000 = run_score_replay(
                store=store,
                group_by="sector",
                benchmark="CSI1000",
                market_filter="A_share",
            )
            self.assertEqual(rep_1000["total_samples"], 2)  # Deduplicated legacy + enriched cleanly!
            g_1000 = {g["group_key"]: g for g in rep_1000["groups"]}
            self.assertAlmostEqual(g_1000["电子"]["mean_excess_t1_pct"], 2.0, places=2)
            self.assertAlmostEqual(g_1000["电子"]["mean_excess_t3_pct"], 4.0, places=2)
            self.assertEqual(g_1000["电子"]["excess_t1_win_rate_pct"], 100.0)

            rep_2000 = run_score_replay(
                store=store,
                group_by="sector",
                benchmark="CSI2000",
                market_filter="A_share",
            )
            g_2000 = {g["group_key"]: g for g in rep_2000["groups"]}
            self.assertAlmostEqual(g_2000["电子"]["mean_excess_t1_pct"], 1.0, places=2)

            # Filter out overextended pre_5d > 3.0% -> drops 通信 (+10% pre_5d), keeps 电子 (+1%) & NVDA (-5%)
            rep_filtered = run_score_replay(
                store=store,
                group_by="pre_5d_bucket",
                max_pre_5d_pct=3.0,
            )
            self.assertEqual(rep_filtered["total_samples"], 2)
            bkeys = {g["group_key"] for g in rep_filtered["groups"]}
            self.assertEqual(bkeys, {"flat (-3%~3%)", "oversold (<-3%)"})

            # Group by market (A_share vs US)
            rep_mkt = run_score_replay(store=store, group_by="market")
            mkeys = {g["group_key"]: g for g in rep_mkt["groups"]}
            self.assertEqual(mkeys["A_share"]["sample_count"], 2)
            self.assertEqual(mkeys["US"]["sample_count"], 1)

            # US excess vs Russell 2000 (US_IWM) + Markdown formatting
            rep_iwm = run_score_replay(store=store, group_by="market", benchmark="IWM", market_filter="US")
            self.assertEqual(rep_iwm["benchmark"], "US_IWM")
            self.assertAlmostEqual(rep_iwm["groups"][0]["mean_excess_t1_pct"], 7.0, places=2)
            md = format_replay_markdown(rep_iwm)
            self.assertIn("US_IWM", md)
            self.assertIn("T1超额%", md)
            self.assertIn("事前5日%", md)

            # Scorecard picks up excess stats cleanly without double-counting legacy row
            card = build_source_scorecard(store, days=7, date_to="2026-12-14")
            by_src = {r["source"]: r for r in card["rows"]}
            self.assertEqual(by_src["flash:cls"]["l2_n"], 2)
            self.assertIsNotNone(by_src["flash:cls"]["avg_excess_t1_pct"])
            self.assertEqual(by_src["rss:tech"]["l2_n"], 1)
            self.assertAlmostEqual(by_src["rss:tech"]["avg_excess_t1_pct"], 5.0, places=2)
            card_md = format_scorecard_markdown(card)
            self.assertIn("T1超额%", card_md)

            # MCP score_replay tool supports benchmark/market/max_pre_5d_pct
            req = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 42,
                    "method": "tools/call",
                    "params": {
                        "name": "score_replay",
                        "arguments": {
                            "group_by": "market",
                            "benchmark": "US_QQQ",
                            "market": "US",
                            "max_pre_5d_pct": 0.0,
                            "format": "json",
                        },
                    },
                }
            ) + "\n"
            out_buf = io.BytesIO()
            run_mcp_stdio(
                data_dir=data_dir,
                state_dir=Path(tmp) / "state",
                in_stream=io.BytesIO(req.encode("utf-8")),
                out_stream=out_buf,
            )
            resp = json.loads(out_buf.getvalue().decode("utf-8").strip())
            tool_payload = json.loads(resp["result"]["content"][0]["text"])
            self.assertEqual(tool_payload["benchmark"], "US_QQQ")
            self.assertEqual(tool_payload["market_filter"], "US")
            self.assertEqual(tool_payload["total_samples"], 1)
            self.assertAlmostEqual(tool_payload["groups"][0]["mean_excess_t1_pct"], 4.0, places=2)

    def test_external_csv_with_csi1000_and_us_benchmarks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            csv_path = Path(tmp) / "bars.csv"
            rows = [
                # 159997.SZ (+4% T1 intraday) & 000852.SH (CSI1000, +1% T1 intraday) -> +3% excess vs CSI1000
                {"ts_code": "159997.SZ", "trade_date": "20261208", "open": 1.00, "high": 1.01, "low": 0.99, "close": 1.00, "pre_close": 1.00},
                {"ts_code": "159997.SZ", "trade_date": "20261209", "open": 1.00, "high": 1.05, "low": 0.99, "close": 1.04, "pre_close": 1.00},
                {"ts_code": "000852.SH", "trade_date": "20261208", "open": 6000, "high": 6010, "low": 5990, "close": 6000, "pre_close": 6000},
                {"ts_code": "000852.SH", "trade_date": "20261209", "open": 6000, "high": 6070, "low": 5990, "close": 6060, "pre_close": 6000},
                # NVDA (+5% T1 intraday) & IWM (-1% T1 intraday) -> +6% excess vs US_IWM
                {"ts_code": "NVDA", "trade_date": "20261208", "open": 100, "high": 101, "low": 99, "close": 100, "pre_close": 100},
                {"ts_code": "NVDA", "trade_date": "20261209", "open": 100, "high": 106, "low": 99, "close": 105, "pre_close": 100},
                {"ts_code": "IWM", "trade_date": "20261208", "open": 200, "high": 201, "low": 199, "close": 200, "pre_close": 200},
                {"ts_code": "IWM", "trade_date": "20261209", "open": 200, "high": 201, "low": 197, "close": 198, "pre_close": 200},
            ]
            with csv_path.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
                writer.writeheader()
                writer.writerows(rows)

            store = JsonlArchiveStore(data_dir)
            ev = RawFeedItem(
                source="rss:test",
                url="https://example.com/cross-mkt",
                title="NVIDIA GPU demand boosts electronics supply chain",
                snippet="Strong demand",
            ).to_l0_event(captured_at="2026-12-09T08:00:00+08:00")
            fact = L1Fact(
                event_id=ev.event_id,
                extracted_at=ev.captured_at,
                model_version="rule-fallback-v2",
                schema_version="l1.v2",
                is_noise=False,
                event_type="industry_supply",
                is_unexpected=True,
                origin_market="US_tech",
                entities=["NVIDIA"],
                a_share_link_level="core_supply_chain",
                linked_targets=["电子"],
                key_numbers=[],
                sectors=["电子"],
            )
            store.append_l0([ev])
            store.append_l1([fact], {ev.event_id: "2026-12-09"})

            recs, stats = label_impulse_dataset(
                store=store,
                market_path=csv_path,
                benchmark="CSI1000",
                us_benchmark="US_IWM",
                write_l2=False,
            )
            self.assertEqual(stats["a_share_records"], 1)
            self.assertEqual(stats["us_records"], 1)
            by_sym = {r.target_symbol: r for r in recs}
            self.assertEqual(by_sym["159997.SZ"].benchmark_symbol, "CSI1000")
            self.assertAlmostEqual(by_sym["159997.SZ"].excess_t1_intraday_pct or 0.0, 3.0, places=3)
            self.assertEqual(by_sym["NVDA"].benchmark_symbol, "US_IWM")
            self.assertAlmostEqual(by_sym["NVDA"].excess_t1_intraday_pct or 0.0, 6.0, places=3)


if __name__ == "__main__":
    unittest.main()
