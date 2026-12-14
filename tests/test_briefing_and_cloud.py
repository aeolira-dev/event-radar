"""Offline unit tests for plain-language briefing, weather badges, dual clouds, and guarded LLM polish."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from event_radar.briefing import (
    PLAIN_GLOSSARY,
    SECTOR_PLAIN_NAMES,
    US_SECTOR_PLAIN_NAMES,
    build_plain_briefing,
    build_sector_cloud_data,
    build_structured_signals_panel,
    build_topic_word_cloud,
    classify_weather,
    load_cached_daily_brief,
    polish_briefing_with_llm,
)
from event_radar.extractor import LlmConfig
from event_radar.models import L1Fact, RawFeedItem
from event_radar.security import SecretLeakError, SecretLeakGuard
from event_radar.sources.structured import STRUCT_MODEL_VERSION
from event_radar.storage import JsonlArchiveStore


def _sample_dual_market() -> dict[str, Any]:
    return {
        "cn_macro": {"sentiment_index": -24.0, "regime": "偏空承压", "events": []},
        "us_macro": {"sentiment_index": 18.0, "regime": "偏多催化", "events": []},
        "global_macro": {
            "sentiment_index": 12.0,
            "regime": "多空分歧",
            "events": [{"summary": "美联储会议纪要释放温和信号，美债收益率小幅回落"}],
        },
        "cn_market": {
            "benchmarks": [{"key": "CSI300", "short_label": "沪深300", "change_pct": -0.65}],
            "groups": [
                {
                    "name": "科技与AI",
                    "sectors": [
                        {
                            "sector": "电子",
                            "etf_symbol": "159997.SZ",
                            "etf_name": "电子ETF",
                            "etf_change_1d_pct": 2.35,
                            "etf_change_5d_pct": 4.10,
                            "sentiment_index": -22.0,
                            "net_score": -18.0,
                            "regime": "偏空承压",
                            "total_count": 12,
                            "pos_count": 4,
                            "neg_count": 8,
                            "lead_summary": "头部半导体厂扩大封测资本开支",
                            "chains": [],
                            "events": [{"event_id": "ev_elec_1"}],
                        },
                        {
                            "sector": "汽车",
                            "etf_symbol": "516110.SH",
                            "etf_name": "汽车ETF",
                            "etf_change_1d_pct": -1.45,
                            "etf_change_5d_pct": -2.20,
                            "sentiment_index": -38.0,
                            "net_score": -32.0,
                            "regime": "偏空承压",
                            "total_count": 9,
                            "pos_count": 1,
                            "neg_count": 8,
                            "lead_summary": "部分车企披露月度销量环比回落",
                            "chains": [],
                            "events": [{"event_id": "ev_auto_1"}],
                        },
                    ],
                }
            ],
        },
        "us_market": {
            "benchmarks": [{"key": "NDX", "short_label": "纳指100", "change_pct": 1.15}],
            "sectors": [
                {
                    "id": "us_ai_semi",
                    "icon": "🖥️",
                    "name": "AI 芯片与算力",
                    "subtitle": "NVDA / TSM",
                    "etf_label": "SMH",
                    "etf_change_1d_pct": 2.1,
                    "etf_change_5d_pct": 3.5,
                    "sentiment_index": 32.0,
                    "net_score": 28.0,
                    "regime": "多头主线",
                    "total_count": 8,
                    "pos_count": 7,
                    "neg_count": 1,
                    "chains": [],
                    "events": [{"event_id": "ev_us_1", "summary": "英伟达新一代数据中心出货加速"}],
                }
            ],
        },
    }


class TestBriefingAndCloud(unittest.TestCase):
    def test_glossary_and_plain_names_completeness(self) -> None:
        self.assertGreaterEqual(len(SECTOR_PLAIN_NAMES), 31)
        self.assertGreaterEqual(len(US_SECTOR_PLAIN_NAMES), 6)
        for anchor in ("US10Y", "DXY", "VIX", "CSI300", "NDX", "SOX"):
            self.assertIn(anchor, PLAIN_GLOSSARY)

    def test_classify_weather_five_tiers(self) -> None:
        self.assertEqual(classify_weather(30.0, 1.1)["label"], "暖风偏多")
        self.assertEqual(classify_weather(-48.0, -1.8)["label"], "风险偏多")
        self.assertEqual(classify_weather(-25.0, 0.9)["label"], "结构分化")
        self.assertEqual(classify_weather(-25.0, -0.8)["label"], "偏冷承压")
        self.assertEqual(classify_weather(2.0, 0.1)["label"], "震荡观望")

    def test_plain_briefing_dual_cloud_and_structured_panel(self) -> None:
        dm = _sample_dual_market()
        quotes = {"XAU": {"change_pct": 1.4}, "BRENT": {"change_pct": -1.2}}
        ev1 = RawFeedItem(
            source="flash:cls",
            url="https://example.com/w1",
            title="光模块需求大增",
            snippet="800G光模块订单排产至明年",
        ).to_l0_event(captured_at="2026-12-13T10:00:00+08:00")
        f1 = L1Fact(
            event_id=ev1.event_id,
            extracted_at="2026-12-13T10:00:01+08:00",
            model_version="rule-fallback-v2",
            schema_version="l1.v2",
            is_noise=False,
            event_type="major_order",
            is_unexpected=True,
            origin_market="A_share",
            entities=["中际旭创"],
            a_share_link_level="core_supply_chain",
            linked_targets=["通信"],
            key_numbers=["800G"],
            fact_summary="光模块龙头订单饱满",
            sectors=["通信"],
            tags=["光模块", "AI算力"],
            fact_polarity="positive",
            confirmation_level="media_reported",
            impact_scope="industry",
        )
        ev2 = RawFeedItem(
            source="em:southbound",
            url="https://data.eastmoney.com/hsgt/index.html?er_fact=southbound:2026-12-13",
            title="港股通南向资金成交1200亿元，净买入58亿元",
            snippet="南向资金净流入港股科技",
        ).to_l0_event(captured_at="2026-12-13T16:30:00+08:00")
        f2 = L1Fact(
            event_id=ev2.event_id,
            extracted_at="2026-12-13T16:30:01+08:00",
            model_version=STRUCT_MODEL_VERSION,
            schema_version="l1.v2",
            is_noise=False,
            event_type="fund_flow",
            is_unexpected=True,
            origin_market="A_share",
            entities=["港股通"],
            a_share_link_level="core_supply_chain",
            linked_targets=["宏观与全市场"],
            key_numbers=["1200亿元", "净买入+58亿元"],
            fact_summary="港股通南向资金净买入58亿元",
            sectors=["宏观与全市场"],
            tags=["南向资金", "港股通"],
            fact_polarity="positive",
            confirmation_level="official",
            impact_scope="macro",
        )
        pairs = [(ev1, f1), (ev2, f2)]

        words = build_topic_word_cloud(pairs, target_date="2026-12-13")
        self.assertTrue(any(w["word"] == "光模块" for w in words))

        clouds = build_sector_cloud_data(dm)
        self.assertEqual(len(clouds["cn"]), 2)
        self.assertEqual(len(clouds["us"]), 1)
        self.assertIn("芯片", clouds["cn"][0]["plain"] + clouds["cn"][1]["plain"])

        struct_panel = build_structured_signals_panel(pairs)
        self.assertEqual(struct_panel["total"], 1)
        flows_tab = next(t for t in struct_panel["tabs"] if t["id"] == "flows")
        self.assertEqual(len(flows_tab["items"]), 1)

        brief = build_plain_briefing(
            dual_market=dm,
            snapshot=None,
            quotes=quotes,
            impact_report=None,
            date_str="2026-12-13",
            window="rolling",
            word_cloud=words,
        )
        self.assertIn("今天 A 股整体偏", brief["rule_one_liner"])
        self.assertEqual(len(brief["takeaways"]), 3)
        # 电子 has bearish news (-22) yet +2.35% real ETF move -> triggers divergence pill!
        self.assertEqual(brief["takeaways"][2]["kind"], "divergence")
        self.assertIn("最大反差", brief["takeaways"][2]["title"])

    def test_llm_polish_disabled_valid_forbidden_and_secret_guard(self) -> None:
        dm = _sample_dual_market()
        brief = build_plain_briefing(
            dual_market=dm,
            snapshot=None,
            quotes={},
            impact_report=None,
            date_str="2026-12-13",
            window="evening",
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(Path(tmp) / "data", guard=SecretLeakGuard())

            # 1. Disabled LLM -> returns None with 0 network calls
            called = {"n": 0}

            def _should_not_call(*_a: Any, **_kw: Any) -> bytes:
                called["n"] += 1
                return b"{}"

            res_off = polish_briefing_with_llm(
                briefing=brief,
                store=store,
                date_str="2026-12-13",
                llm_config=LlmConfig(api_key="", base_url="https://api.example.com/v1", model="test"),
                http_post=_should_not_call,
            )
            self.assertIsNone(res_off)
            self.assertEqual(called["n"], 0)

            cfg_on = LlmConfig(api_key="dummy-key-for-unit-test", base_url="https://api.example.com/v1", model="test-flash")

            # 2. Forbidden investment advice must be rejected and NOT cached
            def _post_advice(*_a: Any, **_kw: Any) -> bytes:
                body = {"choices": [{"message": {"content": "今天科技板块非常强势，建议买入电子ETF并逢低加仓持有。"}}]}
                return json.dumps(body, ensure_ascii=False).encode("utf-8")

            res_bad = polish_briefing_with_llm(
                briefing=brief,
                store=store,
                date_str="2026-12-13",
                llm_config=cfg_on,
                http_post=_post_advice,
            )
            self.assertIsNone(res_bad)
            self.assertIsNone(load_cached_daily_brief(store, "2026-12-13"))

            # 3. Secret leak in response must be blocked by SecretLeakGuard
            def _post_leak(*_a: Any, **_kw: Any) -> bytes:
                body = {
                    "choices": [
                        {
                            "message": {
                                "content": "今天市场震荡整理，芯片和海外科技相对活跃，密钥 sk-1234567890abcdefghijklmnop 泄露测试。"
                            }
                        }
                    ]
                }
                return json.dumps(body, ensure_ascii=False).encode("utf-8")

            with self.assertRaises(SecretLeakError):
                polish_briefing_with_llm(
                    briefing=brief,
                    store=store,
                    date_str="2026-12-13",
                    llm_config=cfg_on,
                    http_post=_post_leak,
                )

            # 4. Clean objective plain-language summary succeeds & persists to views/daily_brief.json
            clean_text = (
                "今天A股整体偏冷整理，沪深300小幅回调，但电子芯片板块实盘表现明显强于消息面温度；"
                "汽车方向受销量回落影响偏承压，海外纳指走强且美债收益率小幅回落。"
            )

            def _post_ok(*_a: Any, **_kw: Any) -> bytes:
                body = {"choices": [{"message": {"content": clean_text}}]}
                return json.dumps(body, ensure_ascii=False).encode("utf-8")

            res_ok = polish_briefing_with_llm(
                briefing=brief,
                store=store,
                date_str="2026-12-13",
                window="evening",
                llm_config=cfg_on,
                http_post=_post_ok,
            )
            self.assertIsNotNone(res_ok)
            cached = load_cached_daily_brief(store, "2026-12-13")
            self.assertIsNotNone(cached)
            assert cached is not None
            self.assertEqual(cached["polished_text"], clean_text)

            # Build plain briefing picks up cached polish automatically
            brief2 = build_plain_briefing(
                dual_market=dm,
                snapshot=None,
                quotes={},
                impact_report=None,
                date_str="2026-12-13",
                cached_polish=cached,
            )
            self.assertTrue(brief2["is_polished"])
            self.assertEqual(brief2["active_summary"], clean_text)


if __name__ == "__main__":
    unittest.main()
