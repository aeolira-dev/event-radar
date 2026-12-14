"""Offline tests for tracker schema v2 (company codes, futures products, edge evidence/confidence & rendering)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from event_radar.chain_pages import build_chain_pages
from event_radar.models import L1Fact, RawFeedItem
from event_radar.path_tracker import (
    classify_identifier,
    collect_tracker_dataset,
    compile_node_matcher,
    futures_product_from_fact,
    node_identifiers,
    normalize_edge_cfg,
    normalize_identifier,
    parse_fact_ref,
)
from event_radar.storage import JsonlArchiveStore


class TestTrackerSchemaV2(unittest.TestCase):
    def test_identifier_normalization_and_node_ids(self) -> None:
        self.assertEqual(normalize_identifier("700.hk"), "0700.HK")
        self.assertEqual(normalize_identifier("300308.sz"), "300308.SZ")
        self.assertEqual(normalize_identifier("nvda"), "NVDA")
        self.assertEqual(classify_identifier("300308.SZ"), "cn")
        self.assertEqual(classify_identifier("0700.HK"), "hk")
        self.assertEqual(classify_identifier("NVDA"), "us")
        self.assertEqual(classify_identifier("invalid_123456"), "")

        ids = node_identifiers(
            {
                "companies": [
                    {"name": "中际旭创", "code": "300308.SZ", "note": "800G光模块"},
                    {"name": "腾讯控股", "code": "700.HK"},
                    {"name": "英伟达", "code": "NVDA"},
                ],
                "cn_codes": ["300308.SZ", "300502.SZ"],
                "futures_products": ["cu", "SC"],
            }
        )
        self.assertEqual(ids["cn_codes"], ["300308.SZ", "300502.SZ"])
        self.assertEqual(ids["hk_codes"], ["0700.HK"])
        self.assertEqual(ids["us_tickers"], ["NVDA"])
        self.assertEqual(ids["futures_products"], ["CU", "SC"])
        self.assertEqual(len(ids["companies"]), 4)

    def test_fact_ref_and_edge_normalization(self) -> None:
        kind, key = parse_fact_ref("https://www.shfe.com.cn/?er_fact=futures_move%3ASHFE%3ACU%3A2026-12-10")
        self.assertEqual(kind, "futures_move")
        self.assertEqual(key, "SHFE:CU:2026-12-10")
        self.assertEqual(futures_product_from_fact(kind, key), "CU")
        self.assertEqual(futures_product_from_fact("block_trade", "600519.SH:2026-12-10"), "")

        e_v2 = normalize_edge_cfg(
            {
                "relation": "demand_pull",
                "biz_relation": "算力供货",
                "evidence": "公司年报披露",
                "confidence": "official",
            }
        )
        self.assertEqual(e_v2["relation"], "demand_pull")
        self.assertEqual(e_v2["biz_relation"], "算力供货")
        self.assertEqual(e_v2["confidence"], "official")

        e_custom = normalize_edge_cfg({"relation": "代工", "confidence": "weird"})
        self.assertEqual(e_custom["relation"], "cost_push")
        self.assertEqual(e_custom["biz_relation"], "代工")
        self.assertEqual(e_custom["confidence"], "inferred")

    def test_matcher_exact_id_overrides_exclude_keywords(self) -> None:
        matcher = compile_node_matcher(
            {
                "id": "optical_module",
                "keywords": ["光模块"],
                "exclude_keywords": ["减持"],
                "etf_symbol": "515880.SH",
                "companies": [{"name": "中际旭创", "code": "300308.SZ"}],
                "futures_products": ["CU"],
            }
        )
        via = matcher.match_event("某股东减持公告", linked_codes={"300308.SZ"})
        self.assertEqual(via, ["code"])
        self.assertEqual(matcher.match_event("通信ETF净流入", linked_codes={"515880.SH"}), ["etf"])
        self.assertEqual(matcher.match_event("沪铜大涨", futures_product="CU"), ["futures"])

    def test_end_to_end_collect_and_subpage_render(self) -> None:
        rules = {
            "version": "tracker-v2",
            "id": "demo_v2",
            "name": "Demo v2 产业链",
            "short_name": "Demo v2",
            "subtitle": "测试代码匹配与结构化渲染",
            "stages": [
                {"id": "up", "index": 0, "name": "上游"},
                {"id": "down", "index": 1, "name": "下游"},
            ],
            "nodes": [
                {
                    "id": "opt",
                    "name": "光模块",
                    "short_name": "光模块",
                    "stage": 0,
                    "order": 1,
                    "keywords": ["光模块"],
                    "companies": [{"name": "中际旭创", "code": "300308.SZ", "note": "800G龙头"}],
                },
                {
                    "id": "cloud",
                    "name": "云厂商",
                    "short_name": "云厂商",
                    "stage": 1,
                    "order": 1,
                    "keywords": ["阿里云"],
                    "companies": [{"name": "阿里巴巴", "code": "9988.HK", "note": "云基建"}],
                },
            ],
            "edges": [
                {
                    "source": "opt",
                    "target": "cloud",
                    "relation": "demand_pull",
                    "biz_relation": "数通光模块供货",
                    "evidence": "年报客户披露",
                    "confidence": "official",
                    "coupling": 0.85,
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(Path(tmp))
            ev = RawFeedItem(
                source="sse:block_trade",
                url="https://www.cninfo.com.cn/new/disclosure/stock?stockCode=300308&er_fact=block_trade%3A300308.SZ%3A2026-12-10",
                title="中际旭创大宗交易 2.00亿元",
                snippet="成交2.00亿元，折价5%",
                published_at="2026-12-10T16:30:00+08:00",
            ).to_l0_event(captured_at="2026-12-10T16:31:00+08:00")
            fact = L1Fact(
                event_id=ev.event_id,
                extracted_at="2026-12-10T16:31:00+08:00",
                model_version="struct-v1",
                schema_version="l1.v2",
                is_noise=False,
                event_type="capital_action",
                is_unexpected=True,
                origin_market="A_share",
                entities=["中际旭创"],
                a_share_link_level="direct_company",
                linked_targets=["300308.SZ", "通信"],
                key_numbers=["2.00亿元", "-5.0%"],
                fact_summary="中际旭创大宗交易2.00亿元（折价5%）",
                sectors=["通信"],
                tags=["大宗交易"],
                fact_polarity="negative",
                confirmation_level="official",
                impact_scope="company",
            )
            store.append_l0([ev])
            store.append_l1([fact], event_dates={ev.event_id: "2026-12-10"})

            ds = collect_tracker_dataset(store, tracker_cfg=rules, max_days=7)
            self.assertEqual(len(ds["events"]), 1)
            e0 = ds["events"][0]
            self.assertEqual(e0["matched_nodes"], ["opt"])
            self.assertIn("code", e0["match_via"])
            self.assertTrue(e0["is_structured"])
            self.assertFalse(e0["is_company_routine"])
            self.assertIn("2.00亿元", e0["key_numbers"])

            opt_node = next(n for n in ds["nodes"] if n["id"] == "opt")
            self.assertEqual(opt_node["cn_codes"], ["300308.SZ"])
            self.assertEqual(len(opt_node["neighbors"]["downstream"]), 1)
            self.assertEqual(opt_node["neighbors"]["downstream"][0]["confidence"], "official")

            res = build_chain_pages(store, [ds])
            self.assertIn("demo_v2", res["subpage_ids"])
            html_doc = (Path(tmp) / "views" / "chains" / "demo_v2.html").read_text(encoding="utf-8")
            self.assertIn("300308.SZ", html_doc)
            self.assertIn("数通光模块供货", html_doc)


if __name__ == "__main__":
    unittest.main()
