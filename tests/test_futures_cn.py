"""Offline unit tests for China commodity futures registry and SHFE/Tushare daily move adapters."""

from __future__ import annotations

import json
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

from event_radar.config import SectorMap
from event_radar.models import now_utc8
from event_radar.sources.base import SourceConfig
from event_radar.sources.futures_cn import (
    ShfeFuturesAdapter,
    TushareFuturesAdapter,
    load_futures_registry,
)


def _jb(obj: object) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _ts_resp(fields: list[str], items: list[list[object]]) -> bytes:
    return _jb({"code": 0, "data": {"fields": fields, "items": items}})


class TestChinaFuturesAdapters(unittest.TestCase):
    def test_registry_sectors_match_sw2021(self) -> None:
        reg = load_futures_registry()
        self.assertGreaterEqual(len(reg), 45)
        smap = SectorMap.load()
        for code, spec in reg.items():
            self.assertIn(spec["exchange"], ("SHFE", "INE", "GFEX", "DCE", "CZCE"), msg=code)
            for sec in spec["sectors"]:
                self.assertIn(sec, smap.by_name, msg=f"Unknown SW2021 sector {sec!r} on futures {code}")

    def test_shfe_and_tushare_dominant_contract_and_url_dedupe(self) -> None:
        # Use latest weekday so ShfeFuturesAdapter hits it on first attempt
        d = now_utc8().date()
        while d.isoweekday() >= 6:
            d -= timedelta(days=1)
        ymd = d.strftime("%Y%m%d")

        def fake_shfe(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            return _jb(
                {
                    "o_curinstrument": [
                        # Small OI contract (should NOT be chosen)
                        {
                            "PRODUCTID": "cu_f",
                            "DELIVERYMONTH": "2612",
                            "PRESETTLEMENTPRICE": 80000,
                            "CLOSEPRICE": 80100,
                            "SETTLEMENTPRICE": 80050,
                            "OPENINTEREST": 5000,
                        },
                        # Dominant OI contract (+3.5% >= 2.5% threshold -> emitted)
                        {
                            "PRODUCTID": "cu_f",
                            "DELIVERYMONTH": "2702",
                            "PRESETTLEMENTPRICE": 80000,
                            "CLOSEPRICE": 82800,
                            "SETTLEMENTPRICE": 82500,
                            "OPENINTEREST": 180000,
                        },
                        # Below-threshold contract (should be filtered out)
                        {
                            "PRODUCTID": "al_f",
                            "DELIVERYMONTH": "2702",
                            "PRESETTLEMENTPRICE": 20000,
                            "CLOSEPRICE": 20100,
                            "SETTLEMENTPRICE": 20050,
                            "OPENINTEREST": 150000,
                        },
                        # Subtotal row (must be ignored)
                        {
                            "PRODUCTID": "cu_f",
                            "DELIVERYMONTH": "小计",
                            "PRESETTLEMENTPRICE": 80000,
                            "CLOSEPRICE": 99999,
                            "OPENINTEREST": 999999,
                        },
                    ]
                }
            )

        shfe_items = ShfeFuturesAdapter(
            SourceConfig(id="shfe:futures_daily", type="shfe_futures"),
            http_fetch=fake_shfe,
        ).fetch()
        self.assertEqual(len(shfe_items), 1)
        self.assertIn("cu2702", shfe_items[0].title)
        self.assertIn("SHFE%3ACU%3A", shfe_items[0].url)

        def fake_ts(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            req = json.loads((body or b"{}").decode())
            api = req.get("api_name")
            params = req.get("params") or {}
            if api == "trade_cal":
                return _ts_resp(["cal_date"], [[ymd]])
            if api == "fut_daily" and params.get("exchange") == "SHFE":
                return _ts_resp(
                    ["ts_code", "trade_date", "pre_settle", "close", "settle", "vol", "oi"],
                    [
                        ["CUL.SHF", ymd, 80000.0, 99999.0, 99999.0, 100.0, 999999.0],  # synthetic -> skipped
                        ["CU2702.SHF", ymd, 80000.0, 82800.0, 82500.0, 50000.0, 180000.0],
                    ],
                )
            if api == "fut_daily" and params.get("exchange") == "GFEX":
                return _ts_resp(
                    ["ts_code", "trade_date", "pre_settle", "close", "settle", "vol", "oi"],
                    [
                        ["LCL.GFE", ymd, 85000.0, 95000.0, 95000.0, 100.0, 999999.0],  # synthetic -> skipped
                        ["LC2705.GFE", ymd, 85000.0, 80500.0, 81000.0, 80000.0, 220000.0],  # -5.29% >= 4.5%
                    ],
                )
            return _ts_resp(["ts_code", "trade_date", "pre_settle", "close", "settle", "vol", "oi"], [])

        with patch.dict(os.environ, {"TUSHARE_RAW_TOKEN": "dummy"}, clear=False):
            ts_items = TushareFuturesAdapter(
                SourceConfig(id="tushare:futures_daily", type="tushare_futures", extra={"exchanges": ["SHFE", "GFEX"]}),
                http_fetch=fake_ts,
            ).fetch()
        self.assertEqual(len(ts_items), 2)
        ts_cu = next(it for it in ts_items if "SHFE%3ACU%3A" in it.url)
        # Same exchange + product + date -> exact same canonical URL as SHFE primary!
        self.assertEqual(shfe_items[0].url, ts_cu.url)
        ts_lc = next(it for it in ts_items if "GFEX%3ALC%3A" in it.url)
        self.assertIn("碳酸锂", ts_lc.title)


if __name__ == "__main__":
    unittest.main()
