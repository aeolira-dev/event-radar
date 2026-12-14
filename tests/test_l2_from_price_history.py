"""Offline unit tests for zero-external-file L2 PIT backfill from views/price_history.json."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from event_radar.cli import main as cli_main
from event_radar.labeling import label_impulse_dataset, load_bars_from_price_history
from event_radar.models import L1Fact, RawFeedItem
from event_radar.scorecard import build_source_scorecard
from event_radar.storage import JsonlArchiveStore


class TestL2FromPriceHistory(unittest.TestCase):
    def test_load_bars_from_price_history_and_strict_pit_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            store = JsonlArchiveStore(data_dir)

            # Seed views/price_history.json with ETF_159997.SZ (电子ETF) & STK_601138.SH
            ph_path = data_dir / "views" / "price_history.json"
            ph_path.parent.mkdir(parents=True, exist_ok=True)
            ph_payload = {
                "updated_at": "2026-12-13T16:00:00+08:00",
                "count": 2,
                "series": {
                    "ETF_159997.SZ": [
                        {"d": "2026-12-08", "o": 1.00, "h": 1.02, "l": 0.99, "c": 1.00},
                        {"d": "2026-12-09", "o": 1.04, "h": 1.08, "l": 1.03, "c": 1.06},
                        {"d": "2026-12-10", "o": 1.05, "h": 1.12, "l": 1.04, "c": 1.10},
                        {"d": "2026-12-11", "o": 1.11, "h": 1.15, "l": 1.09, "c": 1.12},
                        {"d": "2026-12-12", "o": 1.12, "h": 1.16, "l": 1.10, "c": 1.14},
                    ],
                    "STK_601138.SH": [
                        {"d": "2026-12-08", "o": 30.0, "h": 31.0, "l": 29.5, "c": 30.0},
                        {"d": "2026-12-09", "o": 31.5, "h": 32.5, "l": 31.0, "c": 32.0},
                        {"d": "2026-12-10", "o": 31.0, "h": 31.2, "l": 29.8, "c": 30.0},
                    ],
                },
            }
            ph_path.write_text(json.dumps(ph_payload, ensure_ascii=False), encoding="utf-8")

            bars_by_sym = load_bars_from_price_history(ph_path)
            self.assertIn("159997.SZ", bars_by_sym)
            self.assertIn("601138.SH", bars_by_sym)
            # Second bar must carry pre_close synthesized from first bar close
            self.assertEqual(bars_by_sym["159997.SZ"][1].pre_close, 1.00)

            # Event A: captured BEFORE 09:25 on 2026-12-09 -> strict PIT T1 = 2026-12-09 (+4% gap)
            ev_pre = RawFeedItem(
                source="flash:cls",
                url="https://example.com/pit-pre",
                title="电子芯片龙头发布超预期订单公告",
                snippet="新增大额芯片封测订单",
                published_at="2026-12-08T22:00:00+08:00",
            ).to_l0_event(captured_at="2026-12-09T08:40:00+08:00")
            f_pre = L1Fact(
                event_id=ev_pre.event_id,
                extracted_at="2026-12-09T08:40:05+08:00",
                model_version="deepseek-flash",
                schema_version="l1.v2",
                is_noise=False,
                event_type="major_order",
                is_unexpected=True,
                origin_market="A_share",
                entities=["电子龙头"],
                a_share_link_level="core_supply_chain",
                linked_targets=["电子"],
                key_numbers=["30亿元"],
                fact_summary="电子行业龙头签订30亿元封测大单",
                sectors=["电子"],
                tags=["订单落地"],
                fact_polarity="positive",
                confirmation_level="official",
                impact_scope="industry",
            )

            # Event B: published earlier, but captured AFTER 09:25 on 2026-12-09 -> strict PIT T1 MUST be 2026-12-10!
            ev_post = RawFeedItem(
                source="flash:eastmoney",
                url="https://example.com/pit-post",
                title="工业富联受外部供应链扰动影响",
                snippet="601138.SH 下游短期交付承压",
                published_at="2026-12-09T08:00:00+08:00",
            ).to_l0_event(captured_at="2026-12-09T10:15:00+08:00")
            f_post = L1Fact(
                event_id=ev_post.event_id,
                extracted_at="2026-12-09T10:15:05+08:00",
                model_version="deepseek-flash",
                schema_version="l1.v2",
                is_noise=False,
                event_type="risk_negative",
                is_unexpected=True,
                origin_market="A_share",
                entities=["工业富联"],
                a_share_link_level="direct_company",
                linked_targets=["601138.SH"],
                key_numbers=[],
                fact_summary="工业富联交付出现短期扰动",
                sectors=["电子"],
                tags=["供应链风险"],
                fact_polarity="negative",
                confirmation_level="media_reported",
                impact_scope="company",
            )

            store.append_l0([ev_pre, ev_post])
            store.append_l1([f_pre, f_post], {ev_pre.event_id: "2026-12-09", ev_post.event_id: "2026-12-09"})

            # Run via CLI --from-price-history --write-l2 (zero --market-data required!)
            rc = cli_main(["label-impulse", "--data-dir", str(data_dir), "--from-price-history", "--write-l2"])
            self.assertEqual(rc, 0)

            l2_records = list(store.iter_l2())
            by_eid = {r.event_id: r for r in l2_records}
            self.assertIn(ev_pre.event_id, by_eid)
            self.assertIn(ev_post.event_id, by_eid)

            # Check strict PIT dates & gaps
            rec_pre = by_eid[ev_pre.event_id]
            self.assertEqual(rec_pre.target_symbol, "159997.SZ")
            self.assertEqual(rec_pre.t1_date, "2026-12-09")
            self.assertAlmostEqual(rec_pre.next_open_gap_pct, 4.0, delta=0.05)

            rec_post = by_eid[ev_post.event_id]
            self.assertEqual(rec_post.target_symbol, "601138.SH")
            self.assertEqual(rec_post.t1_date, "2026-12-10")
            self.assertLess(rec_post.next_open_gap_pct, 0.0)

            # Scorecard immediately picks up L2 hit rates
            card = build_source_scorecard(store, days=7, date_to="2026-12-13")
            by_src = {r["source"]: r for r in card["rows"]}
            self.assertGreaterEqual(by_src["flash:cls"]["l2_n"], 1)
            self.assertEqual(by_src["flash:cls"]["hit_rate_pct"], 100.0)

            # Re-running label_impulse_dataset is 100% idempotent
            _recs2, st2 = label_impulse_dataset(store=store, from_price_history=True, write_l2=True)
            self.assertEqual(st2["written_l2"], 0)


if __name__ == "__main__":
    unittest.main()
