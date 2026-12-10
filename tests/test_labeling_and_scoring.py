"""Tests for PIT L2 market impulse alignment (sector-first ETF mapping) and zero-LLM score replay."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

from event_radar.labeling import label_impulse_dataset
from event_radar.models import L1Fact, RawFeedItem
from event_radar.scoring import format_replay_markdown, run_score_replay
from event_radar.storage import JsonlArchiveStore


class TestLabelingAndScoring(unittest.TestCase):
    def _write_sample_csv_bars(self, path: Path) -> None:
        # Electronics ETF 159997.SZ and Telecom ETF 515880.SH across 6 trading days (Mon-Fri + Mon)
        rows = [
            # 159997.SZ (电子): Monday 12-07..Monday 12-14
            {"ts_code": "159997.SZ", "trade_date": "20261207", "open": 1.02, "high": 1.06, "low": 1.01, "close": 1.05, "pre_close": 1.00},
            {"ts_code": "159997.SZ", "trade_date": "20261208", "open": 1.08, "high": 1.12, "low": 1.04, "close": 1.06, "pre_close": 1.05},
            {"ts_code": "159997.SZ", "trade_date": "20261209", "open": 1.06, "high": 1.15, "low": 1.05, "close": 1.10, "pre_close": 1.06},
            {"ts_code": "159997.SZ", "trade_date": "20261210", "open": 1.10, "high": 1.13, "low": 1.08, "close": 1.12, "pre_close": 1.10},
            {"ts_code": "159997.SZ", "trade_date": "20261211", "open": 1.12, "high": 1.18, "low": 1.11, "close": 1.16, "pre_close": 1.12},
            {"ts_code": "159997.SZ", "trade_date": "20261214", "open": 1.16, "high": 1.20, "low": 1.14, "close": 1.18, "pre_close": 1.16},
            # 515880.SH (通信): gap up +4% then fade negative on T1
            {"ts_code": "515880.SH", "trade_date": "20261207", "open": 2.00, "high": 2.04, "low": 1.98, "close": 2.00, "pre_close": 2.00},
            {"ts_code": "515880.SH", "trade_date": "20261208", "open": 2.08, "high": 2.10, "low": 2.01, "close": 2.02, "pre_close": 2.00},
            {"ts_code": "515880.SH", "trade_date": "20261209", "open": 2.02, "high": 2.05, "low": 1.97, "close": 1.98, "pre_close": 2.02},
            {"ts_code": "515880.SH", "trade_date": "20261210", "open": 1.98, "high": 2.00, "low": 1.95, "close": 1.96, "pre_close": 1.98},
        ]
        with path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)

    def test_pit_captured_at_alignment_and_zero_recompute_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            csv_path = Path(tmp) / "etf_daily.csv"
            self._write_sample_csv_bars(csv_path)

            store = JsonlArchiveStore(data_dir=data_dir)

            # Event A: Pre-open captured 2026-12-07 08:15+08:00 (even though published_at claims earlier!)
            # -> T1 MUST be 2026-12-07 (same day open 1.02 vs pre_close 1.00 -> gap +2.0%, T1 close 1.05 -> +2.9412%)
            ev_pre = RawFeedItem(
                source="rss:test",
                url="https://example.com/semi-pre",
                title="半导体设备国产替代加速",
                snippet="关键光刻设备突破",
                published_at="2026-12-05T10:00:00+08:00",
            ).to_l0_event(captured_at="2026-12-07T08:15:00+08:00")

            # Event B: Intraday captured 2026-12-07 10:30+08:00 (published_at claims 08:00 -> MUST IGNORE published_at!)
            # -> T1 MUST be 2026-12-08 (next trading day open 2.08 vs pre_close 2.00 -> gap +4.0%, close 2.02 -> fade!)
            ev_intra = RawFeedItem(
                source="rss:nvidia",
                url="https://example.com/ai-intra",
                title="NVIDIA GB300 Optical Interconnect Surprise",
                snippet="1.6T cluster speed +50%",
                published_at="2026-12-07T08:00:00+08:00",
            ).to_l0_event(captured_at="2026-12-07T10:30:00+08:00")

            store.append_l0([ev_pre, ev_intra])

            f_pre = L1Fact(
                event_id=ev_pre.event_id,
                extracted_at="2026-12-07T08:15:10+08:00",
                model_version="rule-fallback-v1",
                schema_version="l1.v1",
                is_noise=False,
                event_type="industry_supply",
                is_unexpected=True,
                origin_market="A_share",
                entities=["北方华创"],
                a_share_link_level="core_supply_chain",
                linked_targets=["电子"],
                key_numbers=["30%"],
            )
            f_intra = L1Fact(
                event_id=ev_intra.event_id,
                extracted_at="2026-12-07T10:30:10+08:00",
                model_version="rule-fallback-v1",
                schema_version="l1.v1",
                is_noise=False,
                event_type="product_launch",
                is_unexpected=True,
                origin_market="US_tech",
                entities=["NVIDIA"],
                a_share_link_level="core_supply_chain",
                linked_targets=["通信"],
                key_numbers=["50%"],
            )
            store.append_l1([f_pre, f_intra], {ev_pre.event_id: "2026-12-07", ev_intra.event_id: "2026-12-07"})

            # 1. Sector filter test: only 电子
            semi_recs, _ = label_impulse_dataset(
                store=store, market_path=csv_path, sector_filter="电子", write_l2=False
            )
            self.assertEqual(len(semi_recs), 1)
            self.assertEqual(semi_recs[0].target_symbol, "159997.SZ")
            self.assertEqual(semi_recs[0].t1_date, "2026-12-07")

            # 2. Full alignment and write L2
            recs, stats = label_impulse_dataset(store=store, market_path=csv_path, write_l2=True)
            self.assertEqual(stats["written_l2"], 2)
            by_sym = {r.target_symbol: r for r in recs}

            # Verify exact PIT math for pre-open Electronics event
            r_semi = by_sym["159997.SZ"]
            self.assertEqual(r_semi.t1_date, "2026-12-07")
            self.assertEqual(r_semi.t3_date, "2026-12-09")
            self.assertAlmostEqual(r_semi.next_open_gap_pct, 2.0, places=3)
            self.assertAlmostEqual(r_semi.open_to_close_t1_pct, (1.05 / 1.02 - 1) * 100, places=3)
            self.assertAlmostEqual(r_semi.max_impulse_3d_pct, (1.15 / 1.02 - 1) * 100, places=3)
            self.assertAlmostEqual(r_semi.close_t3_pct, (1.10 / 1.02 - 1) * 100, places=3)

            # Verify exact PIT math for intraday Telecom event (MUST NOT use 2026-12-07!)
            r_ai = by_sym["515880.SH"]
            self.assertEqual(r_ai.t1_date, "2026-12-08")
            self.assertAlmostEqual(r_ai.next_open_gap_pct, 4.0, places=3)
            self.assertLess(r_ai.open_to_close_t1_pct, 0.0)  # High-open fade!

            # 3. Replay with scoring_v1.toml (grouped by sector)
            rep_v1 = run_score_replay(store=store, group_by="sector")
            self.assertEqual(rep_v1["total_samples"], 2)
            g_by_key = {g["group_key"]: g for g in rep_v1["groups"]}
            self.assertEqual(g_by_key["电子"]["t1_win_rate_pct"], 100.0)
            self.assertEqual(g_by_key["电子"]["high_open_fade_rate_pct"], 0.0)
            self.assertEqual(g_by_key["通信"]["t1_win_rate_pct"], 0.0)
            self.assertEqual(g_by_key["通信"]["high_open_fade_rate_pct"], 100.0)

            # 4. Replay with modified scoring_v2.toml (zero re-fetch, zero LLM)
            v2_path = Path(tmp) / "scoring_v2.toml"
            v2_path.write_text(
                """
version = "scoring-v2"
exclude_noise = true
fade_gap_threshold_pct = 2.0
score_buckets = [
  { name = "low", min = -999, max = 50 },
  { name = "high", min = 50, max = 999 }
]
[weights.event_type]
industry_supply = 80
product_launch = 10
[weights.a_share_link_level]
core_supply_chain = 10
[weights.origin_market]
A_share = 0
US_tech = 0
[weights.bonuses]
is_unexpected_true = 0
is_unexpected_false = 0
has_key_numbers = 0
""",
                encoding="utf-8",
            )
            rep_v2 = run_score_replay(store=store, rules_path=v2_path, group_by="score_bucket")
            self.assertEqual(rep_v2["rules_version"], "scoring-v2")
            buckets = {g["group_key"]: g for g in rep_v2["groups"]}
            self.assertEqual(buckets["high"]["sample_count"], 1)
            self.assertEqual(buckets["high"]["t1_win_rate_pct"], 100.0)
            self.assertEqual(buckets["low"]["sample_count"], 1)
            self.assertEqual(buckets["low"]["t1_win_rate_pct"], 0.0)

            md_table = format_replay_markdown(rep_v2)
            self.assertIn("scoring-v2", md_table)
            self.assertIn("高开见光死率%", md_table)

    def test_post_close_weekend_pit_and_jsonl_bars(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            jsonl_bars = Path(tmp) / "bars.jsonl"
            bars = [
                {"symbol": "688981.SH", "date": "2026-12-11", "open": 50.0, "high": 52.0, "low": 49.5, "close": 51.0, "pre_close": 50.0},
                {"symbol": "688981.SH", "date": "2026-12-14", "open": 52.53, "high": 55.0, "low": 52.0, "close": 54.0},
                {"symbol": "688981.SH", "date": "2026-12-15", "open": 54.0, "high": 56.0, "low": 53.5, "close": 55.0},
                {"symbol": "688981.SH", "date": "2026-12-16", "open": 55.0, "high": 57.0, "low": 54.0, "close": 56.0},
            ]
            jsonl_bars.write_text(
                "\n".join(json.dumps(b) for b in bars) + "\n",
                encoding="utf-8",
            )
            store = JsonlArchiveStore(data_dir=data_dir)
            # Friday post-close (19:00) and Saturday weekend (14:00) -> BOTH must align to Monday 2026-12-14!
            ev_fri = RawFeedItem(
                source="cninfo:announcements",
                url="https://cninfo.com.cn/fri",
                title="中芯国际(688981.SH)重大合同",
                snippet="10亿元订单",
            ).to_l0_event(captured_at="2026-12-11T19:00:00+08:00")
            ev_sat = RawFeedItem(
                source="cninfo:announcements",
                url="https://cninfo.com.cn/sat",
                title="中芯国际(688981.SH)扩产公告",
                snippet="扩产50%",
            ).to_l0_event(captured_at="2026-12-12T14:00:00+08:00")
            store.append_l0([ev_fri, ev_sat])
            store.append_l1(
                [
                    L1Fact(
                        event_id=ev.event_id,
                        extracted_at=ev.captured_at,
                        model_version="rule-fallback-v1",
                        schema_version="l1.v1",
                        is_noise=False,
                        event_type="major_order",
                        is_unexpected=True,
                        origin_market="A_share",
                        entities=["中芯国际"],
                        a_share_link_level="direct_company",
                        linked_targets=["688981.SH"],
                        key_numbers=["10亿元"],
                    )
                    for ev in (ev_fri, ev_sat)
                ],
                {ev_fri.event_id: "2026-12-11", ev_sat.event_id: "2026-12-12"},
            )
            recs, _ = label_impulse_dataset(store=store, market_path=jsonl_bars, write_l2=False)
            self.assertEqual(len(recs), 2)
            for rec in recs:
                self.assertEqual(rec.t1_date, "2026-12-14")
                self.assertEqual(rec.t3_date, "2026-12-16")
                # Missing pre_close on 2026-12-14 auto-falls back to 2026-12-11 close (51.0)
                self.assertAlmostEqual(rec.next_open_gap_pct, (52.53 / 51.0 - 1) * 100, places=3)


if __name__ == "__main__":
    unittest.main()
