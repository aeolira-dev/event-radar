"""Tests for L1 schema validation, OpenAI-compatible extraction, and deterministic rule fallback."""

from __future__ import annotations

import json
import unittest

from event_radar.extractor import L1Extractor, LlmConfig, RuleFallbackExtractor
from event_radar.models import L1Fact, RawFeedItem


class TestExtractorL1(unittest.TestCase):
    def setUp(self) -> None:
        self.rule_extractor = RuleFallbackExtractor()

    def test_l1_schema_rejects_subjective_score_keys(self) -> None:
        bad_payload = {
            "event_id": "ev_1111111111111111",
            "extracted_at": "2026-12-09T10:00:00+08:00",
            "model_version": "test-llm",
            "schema_version": "l1.v1",
            "is_noise": False,
            "event_type": "product_launch",
            "is_unexpected": True,
            "origin_market": "US_tech",
            "entities": ["NVIDIA"],
            "a_share_link_level": "core_supply_chain",
            "linked_targets": ["AI算力"],
            "key_numbers": ["50%"],
            "bullish_score": 95,  # FORBIDDEN!
        }
        with self.assertRaises(ValueError):
            L1Fact.from_dict(bad_payload)

    def test_rule_fallback_gta6_is_theme_only_and_not_unexpected(self) -> None:
        ev = RawFeedItem(
            source="rss:cnbc_tech",
            url="https://www.cnbc.com/2026/12/09/gta-6.html",
            title="Rockstar Games Set to Release Long-Awaited GTA 6 After 13 Years",
            snippet="GTA VI scheduled launch window confirmed after 13 years.",
            published_at="2026-12-09T09:00:00+08:00",
            lang="en",
            origin_market_hint="US_tech",
        ).to_l0_event(captured_at="2026-12-09T09:05:00+08:00")

        fact = self.rule_extractor.extract(ev, origin_market_hint="US_tech")
        self.assertEqual(fact.model_version, "rule-fallback-v2")
        self.assertEqual(fact.schema_version, "l1.v2")
        self.assertFalse(fact.is_noise)
        self.assertEqual(fact.a_share_link_level, "theme_only")
        self.assertEqual(fact.linked_targets, [])
        self.assertEqual(fact.sectors, [])
        self.assertFalse(fact.is_unexpected)
        self.assertIn("GTA 6", fact.entities)

    def test_rule_fallback_nvidia_surprise_maps_core_supply_chain(self) -> None:
        ev = RawFeedItem(
            source="rss:nvidia",
            url="https://nvidianews.nvidia.com/gb300",
            title="NVIDIA Unveils Unexpected Blackwell Ultra GB300 AI Rack Today",
            snippet="1.6T optical interconnect boosts cluster throughput by 50% with $12B initial orders.",
            published_at="2026-12-09T09:00:00+08:00",
            lang="en",
            origin_market_hint="US_tech",
        ).to_l0_event(captured_at="2026-12-09T09:05:00+08:00")

        fact = self.rule_extractor.extract(ev, origin_market_hint="US_tech")
        self.assertFalse(fact.is_noise)
        self.assertTrue(fact.is_unexpected)
        self.assertEqual(fact.event_type, "product_launch")
        self.assertEqual(fact.origin_market, "US_tech")
        self.assertEqual(fact.a_share_link_level, "core_supply_chain")
        self.assertIn("电子", fact.sectors)
        self.assertIn("通信", fact.sectors)
        self.assertIn("电子", fact.linked_targets)
        self.assertEqual(fact.confirmation_level, "official")
        self.assertEqual(fact.fact_polarity, "positive")
        self.assertEqual(fact.impact_scope, "industry")
        self.assertIn("AI算力硬件", fact.tags)
        self.assertTrue(any("50%" in n for n in fact.key_numbers))
        self.assertTrue(any("$12B" in n for n in fact.key_numbers))

    def test_rule_fallback_cninfo_risk_and_major_order_and_rumor(self) -> None:
        risk_ev = RawFeedItem(
            source="cninfo:announcements",
            url="https://www.cninfo.com.cn/new/disclosure/detail?stockCode=600519&announcementId=1",
            title="示例公司(600519.SH)：关于收到中国证监会立案告知书的公告",
            snippet="因涉嫌信息披露违法违规，证监会决定对公司立案调查。",
            lang="zh",
        ).to_l0_event(captured_at="2026-12-09T09:05:00+08:00")

        risk_fact = self.rule_extractor.extract(
            risk_ev, metadata={"stock_code": "600519.SH", "stock_name": "示例公司"}
        )
        self.assertEqual(risk_fact.event_type, "risk_negative")
        self.assertEqual(risk_fact.fact_polarity, "negative")
        self.assertEqual(risk_fact.confirmation_level, "official")
        self.assertIn("监管立案", risk_fact.tags)
        self.assertTrue(risk_fact.is_unexpected)
        self.assertEqual(risk_fact.a_share_link_level, "direct_company")
        self.assertIn("600519.SH", risk_fact.linked_targets)
        self.assertEqual(risk_fact.sectors, ["食品饮料"])

        # Underwriter name in CNINFO filing MUST NOT mislabel an environmental issuer as 非银金融
        env_ev = RawFeedItem(
            source="cninfo:announcements",
            url="https://www.cninfo.com.cn/new/disclosure/detail?stockCode=600323&announcementId=9",
            title="瀚蓝环境(600323.SH)：中信证券关于公司募集资金置换的核查意见",
            snippet="证券公司出具关于募集资金置换自筹资金的专项核查意见。",
            lang="zh",
        ).to_l0_event(captured_at="2026-12-09T09:05:00+08:00")
        env_fact = self.rule_extractor.extract(
            env_ev, metadata={"stock_code": "600323.SH", "stock_name": "瀚蓝环境"}
        )
        self.assertEqual(env_fact.sectors, ["环保"])
        self.assertNotIn("非银金融", env_fact.sectors)

        order_ev = RawFeedItem(
            source="cninfo:announcements",
            url="https://www.cninfo.com.cn/new/disclosure/detail?stockCode=688981&announcementId=2",
            title="中芯国际(688981.SH)：签署重大晶圆供货合同，预计金额12.5亿元",
            snippet="合同总金额约12.5亿元，占上年营收同比增长18.5%。",
            lang="zh",
        ).to_l0_event(captured_at="2026-12-09T09:05:00+08:00")
        order_fact = self.rule_extractor.extract(
            order_ev, metadata={"stock_code": "688981.SH", "stock_name": "中芯国际"}
        )
        self.assertEqual(order_fact.event_type, "major_order")
        self.assertEqual(order_fact.fact_polarity, "positive")
        self.assertIn("订单落地", order_fact.tags)
        self.assertIn("12.5亿元", order_fact.key_numbers)
        self.assertIn("688981.SH", order_fact.linked_targets)
        self.assertEqual(order_fact.sectors, ["电子"])

        # Rumor detection
        rumor_ev = RawFeedItem(
            source="rss:cnbc_tech",
            url="https://www.cnbc.com/rumor",
            title="Executives reportedly face export controls inquiry",
            snippet="Sources say prosecutors may review chip diversion.",
            lang="en",
        ).to_l0_event(captured_at="2026-12-09T09:05:00+08:00")
        rumor_fact = self.rule_extractor.extract(rumor_ev)
        self.assertEqual(rumor_fact.confirmation_level, "rumor_or_commentary")
        self.assertEqual(rumor_fact.fact_polarity, "negative")

    def test_l1_v1_backward_compatibility(self) -> None:
        legacy_v1_row = {
            "event_id": "ev_2222222222222222",
            "extracted_at": "2026-12-09T10:00:00+08:00",
            "model_version": "deepseek-chat",
            "schema_version": "l1.v1",
            "is_noise": False,
            "event_type": "product_launch",
            "is_unexpected": False,
            "origin_market": "US_tech",
            "entities": ["NVIDIA"],
            "a_share_link_level": "theme_only",
            "linked_targets": ["AI算力"],
            "key_numbers": [],
        }
        fact = L1Fact.from_dict(legacy_v1_row)
        self.assertEqual(fact.schema_version, "l1.v1")
        self.assertEqual(fact.fact_polarity, "neutral")
        self.assertEqual(fact.confirmation_level, "media_reported")
        self.assertEqual(fact.tags, [])

    def test_rule_fallback_noise_filtering(self) -> None:
        ev = RawFeedItem(
            source="flash:eastmoney",
            url="https://finance.eastmoney.com/a/noise.html",
            title="12月9日财经早报：券商晨会与盘前必读",
            snippet="每日财经早餐仅供参考。",
            lang="zh",
        ).to_l0_event(captured_at="2026-12-09T08:00:00+08:00")

        fact = self.rule_extractor.extract(ev)
        self.assertTrue(fact.is_noise)
        self.assertFalse(fact.is_unexpected)

    def test_llm_extractor_deepseek_flash_reasoning_effort_and_fallback(self) -> None:
        ev = RawFeedItem(
            source="rss:openai",
            url="https://openai.com/news/claude-rival",
            title="OpenAI Launches New Reasoning Model Today",
            snippet="Cuts inference cost by 40%.",
            lang="en",
        ).to_l0_event(captured_at="2026-12-09T09:05:00+08:00")

        llm_cfg = LlmConfig(
            base_url="https://api.deepseek.com/v1",
            api_key="mock-key",
            model="deepseek-flash",
            reasoning_effort="low",
        )
        captured_req: dict = {}

        def mock_ok_post(_url: str, _headers: dict, body: bytes, _timeout: int) -> bytes:
            captured_req.update(json.loads(body.decode("utf-8")))
            content = json.dumps(
                {
                    "is_noise": False,
                    "event_type": "product_launch",
                    "is_unexpected": True,
                    "origin_market": "US_tech",
                    "fact_summary": "OpenAI 正式发布新一代推理模型，推理成本降低 40%。",
                    "sectors": ["计算机"],
                    "tags": ["大模型发布", "AI算力硬件"],
                    "fact_polarity": "positive",
                    "confirmation_level": "official",
                    "impact_scope": "industry",
                    "entities": ["OpenAI"],
                    "a_share_link_level": "core_supply_chain",
                    "linked_targets": ["计算机"],
                    "key_numbers": ["40%"],
                },
                ensure_ascii=False,
            )
            return json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")

        ext_ok = L1Extractor(llm_config=llm_cfg, http_post=mock_ok_post)
        fact_ok = ext_ok.extract_one(ev, origin_market_hint="US_tech")
        self.assertEqual(captured_req.get("model"), "deepseek-flash")
        self.assertEqual(captured_req.get("reasoning_effort"), "low")
        self.assertEqual(fact_ok.model_version, "deepseek-flash")
        self.assertEqual(fact_ok.schema_version, "l1.v2")
        self.assertIn("OpenAI", fact_ok.fact_summary)
        self.assertEqual(fact_ok.sectors, ["计算机"])
        self.assertEqual(fact_ok.confirmation_level, "official")

        # If LLM tries to inject forbidden score key -> gracefully falls back to rule-fallback-v2
        def mock_bad_post(_url: str, _headers: dict, _body: bytes, _timeout: int) -> bytes:
            bad = json.dumps({"bullish_score": 99, "is_noise": False})
            return json.dumps({"choices": [{"message": {"content": bad}}]}).encode("utf-8")

        ext_fb = L1Extractor(llm_config=llm_cfg, http_post=mock_bad_post)
        fact_fb = ext_fb.extract_one(ev, origin_market_hint="US_tech")
        self.assertEqual(fact_fb.model_version, "rule-fallback-v2")

    def test_rule_fallback_crypto_liquidity_vs_meme_noise(self) -> None:
        macro_ev = RawFeedItem(
            source="rss:sec_press",
            url="https://www.sec.gov/news/press-release/2026-101",
            title="SEC Proposes Updated Rules for Spot Bitcoin ETF and Stablecoin Regulation",
            snippet="US SEC publishes regulatory framework covering IBIT custody and stablecoin reserve rules.",
            lang="en",
            origin_market_hint="Global_macro",
        ).to_l0_event(captured_at="2026-12-09T09:05:00+08:00")

        macro_fact = self.rule_extractor.extract(macro_ev, origin_market_hint="Global_macro")
        self.assertEqual(macro_fact.confirmation_level, "official")
        self.assertEqual(macro_fact.sectors, [])  # Global crypto/macro stays cleanly out of A-share 31 SW L1
        self.assertIn("加密与流动性", macro_fact.tags)

        meme_ev = RawFeedItem(
            source="rss:blockbeats",
            url="https://m.theblockbeats.info/flash/999999",
            title="某鲸鱼25倍做空ETH，某Solana链上Meme币24小时暴涨300%",
            snippet="链上巨鲸地址异动，Meme币短时剧烈波动。",
            lang="zh",
            origin_market_hint="Global_macro",
        ).to_l0_event(captured_at="2026-12-09T09:06:00+08:00")

        meme_fact = self.rule_extractor.extract(meme_ev, origin_market_hint="Global_macro")
        self.assertEqual(meme_fact.a_share_link_level, "theme_only")
        self.assertEqual(meme_fact.sectors, [])


if __name__ == "__main__":
    unittest.main()
