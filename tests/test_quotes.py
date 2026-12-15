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
        from event_radar.config import SectorMap, load_toml, project_root
        from event_radar.quotes import resolve_etf_info

        specs = _build_etf_specs()
        spec_by_key = {s[0]: s for s in specs}
        self.assertGreaterEqual(len(specs), 25)
        self.assertIn("ETF_159997.SZ", spec_by_key)
        self.assertIn("ETF_512480.SH", spec_by_key)
        self.assertIn("ETF_515880.SH", spec_by_key)
        self.assertIn("ETF_159870.SZ", spec_by_key)
        self.assertIn("ETF_512400.SH", spec_by_key)
        self.assertIn("ETF_159666.SZ", spec_by_key)
        self.assertIn("ETF_512070.SH", spec_by_key)
        self.assertIn("ETF_159936.SZ", spec_by_key)

        # Verify real exchange names are used instead of fabricated sector+ETF labels
        self.assertEqual(spec_by_key["ETF_159997.SZ"][1], "电子ETF (159997.SZ)")
        self.assertEqual(spec_by_key["ETF_516160.SH"][1], "新能源ETF (516160.SH)")
        self.assertEqual(spec_by_key["ETF_159886.SZ"][1], "机械ETF (159886.SZ)")
        self.assertEqual(spec_by_key["ETF_159666.SZ"][1], "交通运输ETF (159666.SZ)")
        self.assertEqual(spec_by_key["ETF_512070.SH"][1], "证券保险ETF (512070.SH)")
        self.assertEqual(spec_by_key["ETF_512480.SH"][1], "半导体ETF (512480.SH)")

        # Every single SW2021 sector in rules/sector_etf_map.toml must have valid 6-digit ETF + real etf_name
        smap = SectorMap.load()
        self.assertEqual(len(smap.sectors), 31)
        for sec in smap.sectors:
            self.assertRegex(sec.etf_symbol, r"^\d{6}\.(SH|SZ)$", f"invalid etf_symbol for {sec.name}")
            self.assertTrue(sec.etf_name.strip(), f"missing etf_name for {sec.name}")
            self.assertIn(f"ETF_{sec.etf_symbol}", spec_by_key)
            self.assertIn(sec.etf_name, sec.etf_display)

        # Verify proxy flag on sectors lacking dedicated single-industry ETF
        self.assertTrue(smap.by_name["纺织服饰"].etf_is_proxy)
        self.assertTrue(smap.by_name["轻工制造"].etf_is_proxy)
        self.assertIn("(代理)", smap.by_name["轻工制造"].etf_display)
        self.assertFalse(smap.by_name["电子"].etf_is_proxy)
        self.assertEqual(smap.by_name["电子"].etf_symbol, "159997.SZ")

        # Every etf_symbol across rules/macro_map.toml and rules/tracker_*.toml must resolve to a real name & quote spec
        rules_dir = project_root() / "rules"
        for toml_path in [rules_dir / "macro_map.toml", *sorted(rules_dir.glob("tracker_*.toml"))]:
            cfg = load_toml(toml_path)
            for node in cfg.get("nodes", []):
                sym = str(node.get("etf_symbol", "")).strip().upper()
                if not sym:
                    continue
                nm, _ = resolve_etf_info(sym, sector_map=smap)
                self.assertTrue(nm, f"unresolved etf_symbol {sym} in {toml_path.name}")
                self.assertIn(f"ETF_{sym}", spec_by_key, f"missing quote spec for {sym} in {toml_path.name}")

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

    def test_us_gb_trade_date_china_proxies_and_cloned_bar_guard(self) -> None:
        from event_radar.quotes import (
            _SINA_CORE_SPECS,
            merge_live_quotes_into_history,
            parse_sina_quote_trade_date,
        )

        # 1. China overnight proxy anchors registered in core specs
        core_keys = {s[0] for s in _SINA_CORE_SPECS}
        for key in ("A50_FUT", "US_ASHR", "US_FXI", "US_KWEB", "US_MCHI"):
            self.assertIn(key, core_keys, f"Missing China overnight anchor {key}")

        # 2. Full Sina gb_* payload polled on Tuesday afternoon Beijing time MUST extract Monday US close date from parts[25]+parts[29]
        parts = ["0"] * 30
        parts[0] = "标普500"
        parts[1] = "6796.86"
        parts[2] = "-1.15"
        parts[3] = "2026-12-15 15:48:24"  # Beijing Tuesday afternoon refresh timestamp
        parts[25] = "Dec 14 04:00PM EST"  # Authoritative US Monday close
        parts[29] = "2026"
        self.assertEqual(parse_sina_quote_trade_date(",".join(parts), "gb"), "2026-12-14")

        # Year boundary rollover: Jan 1 Beijing poll showing Dec 31 US close
        parts_ny = list(parts)
        parts_ny[3] = "2027-01-01 09:00:00"
        parts_ny[25] = "Dec 31 04:00PM EST"
        parts_ny[29] = "2027"
        self.assertEqual(parse_sina_quote_trade_date(",".join(parts_ny), "gb"), "2026-12-31")

        # Full-length gb_* payload without parts[25] converts Beijing pre-US-open timestamp to previous US session date
        parts_no25 = list(parts)
        parts_no25[25] = ""
        self.assertEqual(parse_sina_quote_trade_date(",".join(parts_no25), "gb"), "2026-12-14")

        # 3. Cloned bar guard rejects identical OHLC stamped with next trading date
        hist = {
            "SPX": [
                {"d": "2026-12-14", "o": 6840.0, "h": 6865.0, "l": 6790.0, "c": 6796.86},
            ]
        }
        merged = merge_live_quotes_into_history(
            hist,
            {
                "SPX": {
                    "price": 6796.86,
                    "open": 6840.0,
                    "high": 6865.0,
                    "low": 6790.0,
                    "trade_date": "2026-12-15",
                }
            },
        )
        self.assertEqual([b["d"] for b in merged["SPX"]], ["2026-12-14"])


if __name__ == "__main__":
    unittest.main()
