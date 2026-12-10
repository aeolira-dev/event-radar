"""Offline unit tests for the multi-source zero-dependency quotes engine."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from event_radar.quotes import (
    _build_etf_specs,
    load_macro_quotes_snapshot,
    parse_sina_quote_fields,
    write_macro_quotes_snapshot,
)
from event_radar.storage import JsonlArchiveStore


class TestQuotesEngine(unittest.TestCase):
    def test_parse_sina_quote_fields_all_formats(self) -> None:
        # A-share ETF / index: name, open, prev_close, price, ...
        p, pct = parse_sina_quote_fields("半导体ETF国联安,0.835,0.827,0.860,0.894,0.822", "ashare")
        self.assertAlmostEqual(p or 0.0, 0.860, places=3)
        self.assertAlmostEqual(pct or 0.0, (0.860 - 0.827) / 0.827 * 100.0, places=2)

        # US equity (gb): name, price, pct, ...
        p, pct = parse_sina_quote_fields("英伟达,132.8200,2.28,2026-12-10 13:04:34,2.9600", "gb")
        self.assertAlmostEqual(p or 0.0, 132.82, places=2)
        self.assertAlmostEqual(pct or 0.0, 2.28, places=2)

        # Overseas futures (hf): price, "", bid, ask, high, low, time, prev_settle, open
        p, pct = parse_sina_quote_fields(
            "89.870,,89.840,89.860,90.050,88.950,13:04:34,89.700,89.890,0,4,4,2026-12-10,布伦特原油",
            "hf",
        )
        self.assertAlmostEqual(p or 0.0, 89.87, places=2)
        self.assertAlmostEqual(pct or 0.0, (89.87 - 89.70) / 89.70 * 100.0, places=2)

        # Domestic CN futures (nf): name, time, open, high, low, prev_close, bid, ask, latest, settle, prev_settle
        p, pct = parse_sina_quote_fields(
            "聚丙烯连续,113000,9156.000,9304.000,9141.000,0.000,9238.000,9239.000,9238.000,0.000,9191.000,7",
            "nf",
        )
        self.assertAlmostEqual(p or 0.0, 9238.0, places=1)
        self.assertAlmostEqual(pct or 0.0, (9238.0 - 9191.0) / 9191.0 * 100.0, places=2)

        # FX: time, bid, ask, prev_close, ?, open, high, low, price, name
        p, pct = parse_sina_quote_fields(
            "13:04:27,6.672400,6.672500,6.673400,58,6.674300,6.675500,6.669700,6.672400,离岸人民币",
            "fx",
        )
        self.assertAlmostEqual(p or 0.0, 6.6724, places=4)
        self.assertLess(pct or 0.0, 0.0)

        # HK index
        p, pct = parse_sina_quote_fields(
            "HSI,恒生指数,22348.380,22443.289,22550.900,22309.830,22439.600,-3.689,-0.016",
            "hk",
        )
        self.assertAlmostEqual(p or 0.0, 22439.6, places=1)
        self.assertAlmostEqual(pct or 0.0, -0.016, places=3)

    def test_build_etf_specs_covers_all_sw2021_etfs(self) -> None:
        specs = _build_etf_specs()
        keys = {s[0] for s in specs}
        self.assertGreaterEqual(len(specs), 25)
        self.assertIn("ETF_512480.SH", keys)
        self.assertIn("ETF_515880.SH", keys)
        self.assertIn("ETF_159870.SZ", keys)
        self.assertIn("ETF_512400.SH", keys)

    def test_write_quotes_snapshot_merges_existing_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(data_dir=Path(tmp) / "data_repo")
            write_macro_quotes_snapshot(
                store=store,
                quotes={
                    "BRENT": {"key": "BRENT", "label": "布伦特原油", "price": 89.5, "change_pct": 0.4, "unit": "美元/桶"},
                    "NVDA": {"key": "NVDA", "label": "NVIDIA", "price": 130.0, "change_pct": 1.2, "unit": "美元"},
                },
            )
            # Subsequent partial refresh should update NVDA without wiping BRENT
            write_macro_quotes_snapshot(
                store=store,
                quotes={
                    "NVDA": {"key": "NVDA", "label": "NVIDIA", "price": 132.8, "change_pct": 2.3, "unit": "美元"},
                },
                merge_existing=True,
            )
            loaded = load_macro_quotes_snapshot(store)
            self.assertIn("BRENT", loaded)
            self.assertEqual(loaded["BRENT"]["price"], 89.5)
            self.assertEqual(loaded["NVDA"]["price"], 132.8)


if __name__ == "__main__":
    unittest.main()
