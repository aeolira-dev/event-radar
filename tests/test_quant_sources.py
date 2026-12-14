"""Offline unit tests for new & repaired quant sources (futures basis, research rating, interactive Q&A, single-call consensus)."""

from __future__ import annotations

import json
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

from event_radar.models import now_utc8
from event_radar.provenance import TIER1_OFFICIAL, TIER2_WIRE, classify_source_tier
from event_radar.sources.base import SourceConfig, SourceSkippedError
from event_radar.sources.eastmoney_reports import EastmoneyResearchAdapter
from event_radar.sources.interactive_qa import CninfoInteractiveQaAdapter, match_high_signal_qa
from event_radar.sources.market_regime import IndexFuturesBasisAdapter, parse_sina_basis_payload
from event_radar.sources.tushare_struct import TushareConsensusAdapter


class TestQuantSources(unittest.TestCase):
    def test_index_futures_basis_parser_and_adapter(self) -> None:
        sample = (
            'var hq_str_CFF_RE_IF0="4000,4020,3980,3970.0,50000,2e8,100000,' + "0," * 29 + '2026-12-14";\n'
            'var hq_str_CFF_RE_IC0="6500,6600,6450,6430.0,80000,5e8,100000,' + "0," * 29 + '2026-12-14";\n'
            'var hq_str_CFF_RE_IM0="6200,6250,6100,6100.0,150000,1e9,180000,' + "0," * 29 + '2026-12-14";\n'
            'var hq_str_CFF_RE_IH0="2800,2810,2780,2790.0,25000,7e7,40000,' + "0," * 29 + '2026-12-14";\n'
            'var hq_str_s_sh000300="沪深300,4000.0,10.0,0.25,1800000,40000000";\n'
            'var hq_str_s_sh000905="中证500,6500.0,30.0,0.46,1500000,25000000";\n'
            'var hq_str_s_sh000852="中证1000,6180.0,45.0,0.73,2000000,28000000";\n'
            'var hq_str_s_sh000016="上证50,2795.0,-3.0,-0.11,400000,11000000";\n'
        ).encode("gbk")
        parsed = parse_sina_basis_payload(sample)
        self.assertEqual(parsed["trade_date"], "2026-12-14")
        self.assertLess(parsed["basis_map"]["IM"]["basis_pct"], -1.0)
        self.assertAlmostEqual(parsed["small_minus_large_pct"], 0.84, places=2)

        adapter = IndexFuturesBasisAdapter(
            SourceConfig(id="sina:index_futures_basis", type="index_futures_basis"),
            http_fetch=lambda *_args: sample,
        )
        items = adapter.fetch()
        self.assertEqual(len(items), 1)
        self.assertIn("股指期货基差", items[0].title)
        self.assertIn("er_fact=futures_basis%3A2026-12-14", items[0].url)
        self.assertEqual(items[0].metadata["structured_l1"]["fact_polarity"], "negative")

    def test_eastmoney_research_rating_upgrades_and_dense_coverage(self) -> None:
        today = now_utc8().strftime("%Y-%m-%d")
        payload = json.dumps(
            {
                "data": [
                    {
                        "stockCode": "300308",
                        "stockName": "中际旭创",
                        "publishDate": f"{today} 00:00:00.000",
                        "orgSName": "中信证券",
                        "emRatingName": "买入",
                        "ratingChange": "上调",
                        "predictThisYearEps": "8.5",
                        "predictNextYearEps": "12.2",
                        "title": "800G/1.6T放量超预期",
                    },
                    {
                        "stockCode": "601633",
                        "stockName": "长城汽车",
                        "publishDate": f"{today} 00:00:00.000",
                        "orgSName": "国金证券",
                        "emRatingName": "买入",
                        "ratingChange": "维持",
                        "predictThisYearEps": "1.2",
                        "predictNextYearEps": "1.6",
                        "title": "新品周期开启",
                    },
                    {
                        "stockCode": "601633",
                        "stockName": "长城汽车",
                        "publishDate": f"{today} 00:00:00.000",
                        "orgSName": "华泰证券",
                        "emRatingName": "买入",
                        "ratingChange": "维持",
                        "predictThisYearEps": "1.3",
                        "predictNextYearEps": "1.7",
                        "title": "出口利润超预期",
                    },
                    {
                        "stockCode": "601633",
                        "stockName": "长城汽车",
                        "publishDate": f"{today} 00:00:00.000",
                        "orgSName": "中金公司",
                        "emRatingName": "跑赢行业",
                        "ratingChange": "维持",
                        "predictThisYearEps": "1.25",
                        "predictNextYearEps": "1.65",
                        "title": "高端化提速",
                    },
                ]
            },
            ensure_ascii=False,
        ).encode("utf-8")

        adapter = EastmoneyResearchAdapter(
            SourceConfig(id="em:research_rating", type="em_research_rating", extra={"max_pages": 1}),
            http_fetch=lambda *_args: payload,
        )
        items = adapter.fetch()
        self.assertEqual(len(items), 2)
        titles = " | ".join(it.title for it in items)
        self.assertIn("上调评级", titles)
        self.assertIn("3家券商密集覆盖", titles)

    def test_interactive_qa_filters_denials_and_keeps_concrete_confirmations(self) -> None:
        self.assertEqual(match_high_signal_qa("您好，公司目前暂不涉及该业务，暂无相关合作，请以公告为准。"), [])
        hits = match_high_signal_qa("您好！公司液冷散热模块已通过北美大客户认证并开始批量供货，目前产能满载。")
        self.assertTrue(any("量产" in h or "认证" in h or "产能" in h for h in hits))

        now_ms = str(int(now_utc8().timestamp() * 1000))
        payload = json.dumps(
            {
                "results": [
                    {
                        "indexId": "qa_noise_1",
                        "stockCode": "301162",
                        "companyShortName": "国能日新",
                        "updateDate": now_ms,
                        "mainContent": "是否涉及新业务？",
                        "attachedContent": "尊敬的投资者您好，截至目前暂不涉及该业务调整，感谢关注。",
                    },
                    {
                        "indexId": "qa_hit_2",
                        "stockCode": "002837",
                        "companyShortName": "英维克",
                        "updateDate": now_ms,
                        "mainContent": "液冷产品是否已批量出货？",
                        "attachedContent": "您好！公司算力液冷产品已成为头部客户核心供应商并实现批量供货，目前在手订单充足。",
                    },
                ]
            },
            ensure_ascii=False,
        ).encode("utf-8")

        adapter = CninfoInteractiveQaAdapter(
            SourceConfig(id="cninfo:interactive_qa", type="interactive_qa", extra={"max_pages": 1}),
            http_fetch=lambda *_args: payload,
        )
        items = adapter.fetch()
        self.assertEqual(len(items), 1)
        self.assertIn("002837.SZ", items[0].title)
        self.assertIn("互动易确认", items[0].title)

    def test_tushare_consensus_single_bulk_call_and_rate_limit_skip(self) -> None:
        today = now_utc8().date()
        d_new = today.strftime("%Y%m%d")
        d_old = (today - timedelta(days=20)).strftime("%Y%m%d")
        calls = 0

        def fake_bulk(_url: str, _hdrs: dict, _body: bytes | None, _timeout: int) -> bytes:
            nonlocal calls
            calls += 1
            return json.dumps(
                {
                    "code": 0,
                    "data": {
                        "fields": ["ts_code", "name", "report_date", "quarter", "eps", "np", "org_name"],
                        "items": [
                            ["300308.SZ", "中际旭创", d_new, "2026Q4", 9.0, 950000, "中信证券"],
                            ["300308.SZ", "中际旭创", d_new, "2026Q4", 9.2, 970000, "中金公司"],
                            ["300308.SZ", "中际旭创", d_old, "2026Q4", 7.5, 800000, "华泰证券"],
                        ],
                    },
                }
            ).encode("utf-8")

        with patch.dict(os.environ, {"TUSHARE_RAW_TOKEN": "dummy_tok"}, clear=False):
            items = TushareConsensusAdapter(
                SourceConfig(id="tushare:consensus_revision", type="tushare_consensus"),
                http_fetch=fake_bulk,
            ).fetch()
            self.assertEqual(calls, 1)  # Strictly ONE API call!
            self.assertEqual(len(items), 1)
            self.assertIn("上修", items[0].title)

            # 40203 rate limit raises clean SourceSkippedError
            def fake_40203(*_args) -> bytes:
                return json.dumps({"code": 40203, "msg": "抱歉，您访问接口(report_rc)频率超限"}).encode("utf-8")

            with self.assertRaises(SourceSkippedError):
                TushareConsensusAdapter(
                    SourceConfig(id="tushare:consensus_revision", type="tushare_consensus"),
                    http_fetch=fake_40203,
                ).fetch()

    def test_provenance_tiers_for_structured_sources(self) -> None:
        self.assertEqual(classify_source_tier("sse:block_trade"), TIER1_OFFICIAL)
        self.assertEqual(classify_source_tier("nbs:macro_releases"), TIER1_OFFICIAL)
        self.assertEqual(classify_source_tier("bls:macro_releases"), TIER1_OFFICIAL)
        self.assertEqual(classify_source_tier("cninfo:interactive_qa"), TIER1_OFFICIAL)
        self.assertEqual(classify_source_tier("em:research_rating"), TIER2_WIRE)
        self.assertEqual(classify_source_tier("sina:index_futures_basis"), TIER2_WIRE)
        self.assertEqual(classify_source_tier("tushare:market_sentiment"), TIER2_WIRE)


if __name__ == "__main__":
    unittest.main()
