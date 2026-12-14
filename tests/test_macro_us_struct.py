"""Offline unit tests for China/US official macro, global economic calendar, SEC Form 4 & US earnings adapters."""

from __future__ import annotations

import json
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

from event_radar.models import now_utc8
from event_radar.sources.base import SourceConfig, SourceSkippedError
from event_radar.sources.eco_calendar import EcoCalendarAdapter, parse_eco_number
from event_radar.sources.macro_cn import NbsMacroAdapter, TushareCnMacroAdapter
from event_radar.sources.macro_us import BlsMacroAdapter, TreasuryAuctionAdapter
from event_radar.sources.sec_form4 import SecForm4Adapter, parse_form4_xml
from event_radar.sources.us_earnings import NasdaqEarningsAdapter, UsEarningsEastmoneyAdapter


def _d(offset: int = 0) -> str:
    return (now_utc8().date() + timedelta(days=offset)).strftime("%Y-%m-%d")


def _d_compact(offset: int = 0) -> str:
    return (now_utc8().date() + timedelta(days=offset)).strftime("%Y%m%d")


def _jb(obj: object) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _ts_resp(fields: list[str], items: list[list[object]]) -> bytes:
    return _jb({"code": 0, "data": {"fields": fields, "items": items}})


class TestMacroAndUsAdapters(unittest.TestCase):
    def test_nbs_and_eco_calendar_dedupe_same_url(self) -> None:
        today = _d(0)
        ymd = _d_compact(0)
        fut2 = _d_compact(2)

        def fake_nbs(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            if url.endswith("/sj/zxfb/"):
                return (
                    f'<a href="./{ymd[:6]}/t{ymd}_1001.html">2026年11月份居民消费价格同比上涨0.6%</a>'
                ).encode()
            return (
                "<html><body>2026年11月份，全国居民消费价格同比上涨0.6%，全国居民消费价格环比下降0.1%。</body></html>"
            ).encode()

        nbs_items = NbsMacroAdapter(
            SourceConfig(id="nbs:macro", type="nbs_macro", url="https://www.stats.gov.cn/sj/zxfb/"),
            http_fetch=fake_nbs,
        ).fetch()
        self.assertGreaterEqual(len(nbs_items), 2)
        nbs_cpi = next(it for it in nbs_items if "CN_CPI_YOY" in it.url)
        self.assertIn("0.6%", nbs_cpi.title)

        def fake_eco(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            return _ts_resp(
                ["date", "time", "country", "event", "value", "pre_value", "fore_value"],
                [
                    [ymd, "09:30", "中国", "中国CPI年率(十一月)", "0.6%", "0.3%", "0.2%"],
                    [fut2, "21:30", "美国", "美联储利率决议", None, "4.50%", "4.25%"],
                ],
            )

        with patch.dict(os.environ, {"TUSHARE_RAW_TOKEN": "dummy"}, clear=False):
            eco_items = EcoCalendarAdapter(
                SourceConfig(id="ts:eco", type="eco_calendar"),
                http_fetch=fake_eco,
            ).fetch()
        eco_cpi = next(it for it in eco_items if "CN_CPI_YOY" in it.url)
        # Same indicator + same period -> identical canonical URL across NBS & eco_cal!
        self.assertEqual(nbs_cpi.url, eco_cpi.url)
        self.assertTrue(eco_cpi.metadata["structured_l1"]["is_unexpected"])
        self.assertTrue(any("macro_calendar" in it.url for it in eco_items))
        self.assertEqual(parse_eco_number("250K", scale=0.0001), 25.0)
        self.assertEqual(parse_eco_number("-0.2%"), -0.2)
        self.assertEqual(today[:4], ymd[:4])

    def test_tushare_cn_macro(self) -> None:
        today = now_utc8().date()
        ym = f"{today.year}{today.month:02d}"

        def fake_ts(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            api = json.loads((body or b"{}").decode()).get("api_name")
            if api == "cn_m":
                return _ts_resp(["month", "m2_yoy", "m1_yoy"], [[ym, 7.5, -1.2]])
            if api == "sf_month":
                return _ts_resp(["month", "inc_month", "stk_endval"], [[ym, 23400.0, 4050000.0]])
            if api == "cn_pmi":
                return _ts_resp(["month", "pmi010000", "pmi020100"], [[ym, 50.3, 50.1]])
            return _ts_resp([], [])

        with patch.dict(os.environ, {"TUSHARE_RAW_TOKEN": "dummy"}, clear=False):
            items = TushareCnMacroAdapter(SourceConfig(id="ts:cn_macro", type="tushare_cn_macro"), http_fetch=fake_ts).fetch()
        self.assertGreaterEqual(len(items), 3)

    def test_treasury_auction_and_bls(self) -> None:
        today = _d(0)
        old1 = _d(-30)
        old2 = _d(-60)

        def fake_td(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            if "type=Bond" in url:
                return _jb([])
            return _jb(
                [
                    {
                        "cusip": "91282CRX1",
                        "securityType": "Note",
                        "originalSecurityTerm": "10-Year",
                        "competitiveAuctionCloseDate": f"{today}T00:00:00",
                        "highYield": "4.950",
                        "bidToCoverRatio": "2.15",  # weak vs avg 2.65 -> unexpected
                        "indirectBiddersCompetitiveParAwarded": "22000000000",
                        "subtotalCompetitiveParAwardedInsideOfOfferingAmount": "39000000000",
                    },
                    {
                        "cusip": "91282CRW3",
                        "securityType": "Note",
                        "originalSecurityTerm": "10-Year",
                        "competitiveAuctionCloseDate": f"{old1}T00:00:00",
                        "highYield": "4.600",
                        "bidToCoverRatio": "2.65",
                        "indirectBiddersCompetitiveParAwarded": "28000000000",
                        "subtotalCompetitiveParAwardedInsideOfOfferingAmount": "39000000000",
                    },
                    {
                        "cusip": "91282CRV5",
                        "securityType": "Note",
                        "originalSecurityTerm": "10-Year",
                        "competitiveAuctionCloseDate": f"{old2}T00:00:00",
                        "highYield": "4.550",
                        "bidToCoverRatio": "2.65",
                        "indirectBiddersCompetitiveParAwarded": "28000000000",
                        "subtotalCompetitiveParAwardedInsideOfOfferingAmount": "39000000000",
                    },
                ]
            )

        td_items = TreasuryAuctionAdapter(SourceConfig(id="us_treasury:auctions", type="us_treasury"), http_fetch=fake_td).fetch()
        self.assertEqual(len(td_items), 1)
        self.assertIn("10-Year", td_items[0].title)
        self.assertTrue(td_items[0].metadata["structured_l1"]["is_unexpected"])

        # BLS success + quota-skip
        today_dt = now_utc8().date()
        yr, mo = today_dt.year, today_dt.month
        prev_y, prev_m = (yr - 1, 12) if mo == 1 else (yr, mo - 1)

        def fake_bls_ok(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            return _jb(
                {
                    "status": "REQUEST_SUCCEEDED",
                    "Results": {
                        "series": [
                            {
                                "seriesID": "CUUR0000SA0",
                                "data": [
                                    {"year": str(yr), "period": f"M{mo:02d}", "value": "315.0"},
                                    {"year": str(yr - 1), "period": f"M{mo:02d}", "value": "305.0"},
                                ],
                            },
                            {
                                "seriesID": "CES0000000001",
                                "data": [
                                    {"year": str(yr), "period": f"M{mo:02d}", "value": "159200"},
                                    {"year": str(prev_y), "period": f"M{prev_m:02d}", "value": "159000"},
                                ],
                            },
                        ]
                    },
                }
            )

        bls_items = BlsMacroAdapter(SourceConfig(id="bls:macro", type="bls_macro"), http_fetch=fake_bls_ok).fetch()
        self.assertGreaterEqual(len(bls_items), 2)
        nfp = next(it for it in bls_items if "US_NFP" in it.url)
        self.assertIn("20", nfp.title)  # (159200-159000)*0.1 = 20.0万人

        def fake_bls_limit(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            return _jb({"status": "REQUEST_NOT_PROCESSED", "message": ["daily threshold reached"]})

        with self.assertRaises(SourceSkippedError):
            BlsMacroAdapter(SourceConfig(id="bls:macro", type="bls_macro"), http_fetch=fake_bls_limit).fetch()

    def test_sec_form4_and_us_earnings(self) -> None:
        today = _d(0)
        fut2 = _d(2)
        xml_sample = f"""<?xml version="1.0"?>
        <ownershipDocument>
          <reportingOwner>
            <reportingOwnerId><rptOwnerName>HUANG JEN HSUN</rptOwnerName></reportingOwnerId>
            <reportingOwnerRelationship><officerTitle>CEO</officerTitle></reportingOwnerRelationship>
          </reportingOwner>
          <nonDerivativeTable>
            <nonDerivativeTransaction>
              <transactionDate><value>{today}</value></transactionDate>
              <transactionCoding><transactionCode>F</transactionCode></transactionCoding>
              <transactionAmounts><transactionShares><value>50000</value></transactionShares><transactionPricePerShare><value>130</value></transactionPricePerShare></transactionAmounts>
            </nonDerivativeTransaction>
            <nonDerivativeTransaction>
              <transactionDate><value>{today}</value></transactionDate>
              <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
              <transactionAmounts><transactionShares><value>10000</value></transactionShares><transactionPricePerShare><value>130</value></transactionPricePerShare></transactionAmounts>
            </nonDerivativeTransaction>
          </nonDerivativeTable>
        </ownershipDocument>""".encode()

        txs = parse_form4_xml(xml_sample)
        self.assertEqual(len(txs), 1)  # F tax withholding filtered out, only P remains
        self.assertEqual(txs[0]["tx_code"], "P")

        def fake_sec(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            if "submissions" in url:
                return _jb(
                    {
                        "filings": {
                            "recent": {
                                "form": ["4"],
                                "filingDate": [today],
                                "accessionNumber": ["0001045810-26-000123"],
                                "primaryDocument": ["xslF345X05/form4.xml"],
                            }
                        }
                    }
                )
            return xml_sample

        f4_items = SecForm4Adapter(
            SourceConfig(
                id="sec:form4",
                type="sec_form4",
                extra={"delay_sec": 0, "companies": [{"ticker": "NVDA", "name": "英伟达", "cik": "0001045810", "sectors": ["电子"]}]},
            ),
            http_fetch=fake_sec,
        ).fetch()
        self.assertEqual(len(f4_items), 1)
        self.assertIn("NVDA", f4_items[0].title)

        # Eastmoney US earnings (keeps newest report_date only)
        def fake_em_us(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            return _jb(
                {
                    "result": {
                        "data": [
                            {
                                "SECURITY_CODE": "NVDA",
                                "SECURITY_NAME_ABBR": "英伟达",
                                "NOTICE_DATE": f"{today} 00:00:00",
                                "REPORT_DATE": "2026-10-31 00:00:00",
                                "REPORT_TYPE": "2027/Q3",
                                "BASIC_EPS": 2.71,
                                "BASIC_EPS_YOY": 106.87,
                                "OPERATE_INCOME": 55_000_000_000.0,
                                "OPERATE_INCOME_YOY": 103.21,
                            },
                            {
                                "SECURITY_CODE": "NVDA",
                                "SECURITY_NAME_ABBR": "英伟达",
                                "NOTICE_DATE": f"{today} 00:00:00",
                                "REPORT_DATE": "2025-10-31 00:00:00",
                                "REPORT_TYPE": "2026/Q3",
                                "BASIC_EPS": 1.31,
                                "BASIC_EPS_YOY": 65.82,
                            },
                        ]
                    }
                }
            )

        em_us_items = UsEarningsEastmoneyAdapter(SourceConfig(id="em:us_earn", type="em_us"), http_fetch=fake_em_us).fetch()
        self.assertEqual(len(em_us_items), 1)
        self.assertIn("2027/Q3", em_us_items[0].title)

        # Nasdaq earnings surprise + calendar
        def fake_nasdaq(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            if f"date={today}" in url:
                return _jb(
                    {
                        "data": {
                            "rows": [
                                {
                                    "symbol": "AVGO",
                                    "name": "Broadcom",
                                    "eps": "$1.80",
                                    "epsForecast": "$1.50",
                                    "fiscalQuarterEnding": "Oct/2026",
                                    "marketCap": "$1,000,000,000,000",
                                }
                            ]
                        }
                    }
                )
            if f"date={fut2}" in url:
                return _jb(
                    {
                        "data": {
                            "rows": [
                                {"symbol": "MU", "name": "Micron", "eps": "", "epsForecast": "$2.10", "marketCap": "$150,000,000,000"}
                            ]
                        }
                    }
                )
            return _jb({"data": {"rows": []}})

        nas_items = NasdaqEarningsAdapter(
            SourceConfig(id="nasdaq:earn", type="nasdaq_earn", extra={"horizon_days": 3}),
            http_fetch=fake_nasdaq,
        ).fetch()
        self.assertEqual(len(nas_items), 2)  # surprise + calendar
        self.assertTrue(any("earnings_calendar_us" in it.url for it in nas_items))


if __name__ == "__main__":
    unittest.main()
