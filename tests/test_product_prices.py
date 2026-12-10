"""Offline unit tests for the real-time everyday product price sync & anti-staleness engine."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from event_radar.models import L1Fact, RawFeedItem
from event_radar.product_pages import (
    collect_products_dataset,
    discover_product_rule_files,
    load_product_rules,
)
from event_radar.product_prices import (
    compute_staleness_status,
    extract_moa_agri_wholesale_from_archive,
    extract_moa_agri_wholesale_from_text,
    load_product_price_history,
    load_product_prices_snapshot,
    parse_apple_buy_page_prices,
    parse_china_gasoline_html,
    parse_china_gold_prices_html,
    parse_deepseek_pricing_html,
    parse_openrouter_models_payload,
    write_product_prices_snapshot,
)
from event_radar.storage import JsonlArchiveStore

_TZ8 = timezone(timedelta(hours=8))


class TestProductPricesParsers(unittest.TestCase):
    def test_parse_deepseek_official_pricing_table(self) -> None:
        sample_html = """
        <article>
          <table>
            <tr><th>模型</th><th>deepseek-flash (1)</th><th>deepseek-v4-pro</th></tr>
            <tr><td>模型版本</td><td>DeepSeek-V4.1-Flash-1017</td><td>DeepSeek-V4-Pro-0813</td></tr>
            <tr><td>上下文长度</td><td colspan="2">1M</td></tr>
            <tr><td>输出长度</td><td colspan="2">最大 384K</td></tr>
            <tr><td rowspan="2">百万tokens输入（缓存命中）</td><td>空闲时段</td><td>0.02元</td><td>0.15元</td></tr>
            <tr><td>高峰时段</td><td>0.04元</td><td>0.30元</td></tr>
            <tr><td rowspan="2">百万tokens输入（缓存未命中）</td><td>空闲时段</td><td>1元</td><td>4.5元</td></tr>
            <tr><td>高峰时段</td><td>2元</td><td>9.0元</td></tr>
            <tr><td rowspan="2">百万tokens输出</td><td>空闲时段</td><td>4元</td><td>13.5元</td></tr>
            <tr><td>高峰时段</td><td>8元</td><td>27.0元</td></tr>
          </table>
          <p>北京时间周一至周五（不含中国法定节假日）9:00 - 12:00、14:00 - 18:00 为高峰时段；其余时段，包括周末及中国法定节假日全天均为空闲时段。</p>
        </article>
        """
        parsed = parse_deepseek_pricing_html(sample_html, fetched_at="2026-12-10T16:20:00+08:00")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertTrue(parsed["is_live"])
        self.assertEqual(len(parsed["models"]), 2)
        self.assertEqual(parsed["models"][0]["id"], "deepseek-flash")
        self.assertEqual(parsed["models"][0]["version"], "DeepSeek-V4.1-Flash-1017")
        self.assertEqual(parsed["models"][0]["output_offpeak"], 4.0)
        self.assertEqual(parsed["models"][0]["output_peak"], 8.0)
        self.assertEqual(parsed["models"][1]["output_peak"], 27.0)
        self.assertIn("¥4~27", parsed["price_range"])
        self.assertEqual(len(parsed["tiers"]), 3)

    def test_parse_openrouter_prefers_newest_flagship_and_converts_fx(self) -> None:
        payload = {
            "data": [
                {
                    "id": "openai/gpt-6.2-astra",
                    "name": "OpenAI: GPT-6.2 Astra",
                    "created": 1796000000,
                    "context_length": 1050000,
                    "pricing": {"prompt": "0.000008", "completion": "0.000040"},
                },
                {
                    "id": "openai/gpt-6.2-sol",
                    "name": "OpenAI: GPT-6.2 Sol",
                    "created": 1795900000,
                    "context_length": 1050000,
                    "pricing": {"prompt": "0.000002", "completion": "0.000010"},
                },
                {
                    "id": "openai/gpt-6-astra-old",
                    "name": "OpenAI: GPT-6 Astra",
                    "created": 1780000000,
                    "context_length": 400000,
                    "pricing": {"prompt": "0.000010", "completion": "0.000050"},
                },
                {
                    "id": "openai/gpt-6-luna",
                    "name": "OpenAI: GPT-6 Luna",
                    "created": 1790000000,
                    "context_length": 256000,
                    "pricing": {"prompt": "0.0000001", "completion": "0.0000005"},
                },
                {
                    "id": "google/gemini-4-carbon",
                    "name": "Google: Gemini 4 Carbon",
                    "created": 1796000000,
                    "context_length": 1048576,
                    "pricing": {"prompt": "0.000004", "completion": "0.000020"},
                },
                {
                    "id": "google/gemini-4-hydrogen",
                    "name": "Google: Gemini 4 Hydrogen",
                    "created": 1795900000,
                    "context_length": 1048576,
                    "pricing": {"prompt": "0.0000015", "completion": "0.0000075"},
                },
            ]
        }
        res = parse_openrouter_models_payload(payload, usdcnh=7.0, fetched_at="2026-12-10T16:20:00+08:00")
        self.assertIn("openai", res)
        self.assertIn("google_gemini", res)
        # Must pick newest flagship GPT-6.2 Astra ($40) rather than older $50 model
        self.assertEqual(res["openai"]["models"][0]["id"], "openai/gpt-6.2-astra")
        self.assertIn("¥140", res["openai"]["tiers"][0]["price"])
        self.assertEqual(res["google_gemini"]["models"][0]["id"], "google/gemini-4-carbon")

    def test_parse_china_gasoline_and_crude_math(self) -> None:
        html = """
        <div>上次调价：11-27 下次调价：12-11 今日油价（2026-12-10）</div>
        <table>
          <tr><td>北京市</td><td>8.02</td><td>8.54</td><td>7.74</td></tr>
          <tr><td>上海市</td><td>7.98</td><td>8.49</td><td>7.67</td></tr>
          <tr><td>广东省</td><td>8.05</td><td>8.60</td><td>7.70</td></tr>
          <tr><td>浙江省</td><td>7.99</td><td>8.49</td><td>7.67</td></tr>
          <tr><td>江苏省</td><td>7.99</td><td>8.49</td><td>7.65</td></tr>
        </table>
        """
        res = parse_china_gasoline_html(html, brent_usd=90.0, usdcnh=6.67, fetched_at="2026-12-10T16:20:00+08:00")
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["data_date"], "2026-12-10")
        self.assertEqual(res["next_adjustment"], "12-11")
        self.assertEqual(res["provinces_count"], 5)
        self.assertAlmostEqual(res["crude_rmb_per_liter"], round(90.0 * 6.67 / 158.987, 2))
        self.assertIn("gas_92", res["variants"])
        self.assertIn("gas_95", res["variants"])

    def test_parse_china_gold_prices_and_spread(self) -> None:
        html = """
        <div>国内金价 黄金9999 811.99 818 806</div>
        <div>深圳水贝珠宝市场实时批发金价 水贝国际 960 789 2026-12-10 水贝金展 961 789 2026-12-10</div>
        <div>周大福 1141 - 1006 元/克 2026-12-10 老凤祥 1139 550 988 元/克 2026-12-10 中国黄金 1126 516 828.2 元/克 2026-12-10</div>
        """
        res = parse_china_gold_prices_html(cngold_html=html, fetched_at="2026-12-10T16:20:00+08:00")
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["raw_au9999"], 811.99)
        self.assertEqual(res["brand_max"], 1141.0)
        self.assertEqual(res["shuibei_avg"], 960.5)
        self.assertIn("brand_jewelry", res["variants"])
        self.assertIn("shuibei_wholesale", res["variants"])
        self.assertIn("bank_gold_bar", res["variants"])
        self.assertTrue(any("+¥329/克" in b for b in res["headline_badges"]))

    def test_extract_moa_pork_and_beef_from_l0_archive(self) -> None:
        sample_txt = (
            "【12月10日全国农产品批发市场猪肉平均价格为15.18元/公斤 比昨天下降1.0%】"
            "据农业农村部监测，12月10日“农产品批发价格200指数”为114.63。"
            "截至今日14:00时，全国农产品批发市场猪肉平均价格为15.18元/公斤，比昨天下降1.0%；"
            "牛肉75.83元/公斤，比昨天上升0.4%；羊肉67.77元/公斤。"
        )
        parsed = extract_moa_agri_wholesale_from_text(sample_txt, captured_at="2026-12-10T14:20:00+08:00")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["pork_jin"], 7.59)
        self.assertEqual(parsed["pork_chg"], "比昨天下降1.0%")
        self.assertEqual(parsed["beef_jin"], 37.91)
        self.assertEqual(parsed["beef_chg"], "比昨天上升0.4%")

        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(Path(tmp))
            ev = RawFeedItem(
                source="flash:cls",
                url="https://www.cls.cn/detail/2558467",
                title="12月10日全国农产品批发市场猪肉平均价格为15.18元/公斤",
                snippet=sample_txt[:235],
                published_at="2026-12-10T14:15:00+08:00",
            ).to_l0_event(captured_at="2026-12-10T14:20:00+08:00")
            store.append_l0([ev])
            moa = extract_moa_agri_wholesale_from_archive(store, lh_fut_price=9020.0)
            self.assertIn("pork", moa)
            self.assertIn("beef", moa)
            self.assertEqual(moa["pork"]["wholesale_jin"], 7.59)
            self.assertEqual(moa["pork"]["live_hog_jin"], 4.51)
            self.assertEqual(moa["beef"]["wholesale_jin"], 37.91)

    def test_parse_apple_buy_page_prices_and_casing(self) -> None:
        html = '<title>购买 iPhone 17e</title><script>{"fullPrice":5299},{"fullPrice":7299}</script>'
        res = parse_apple_buy_page_prices("iphone-17e", html)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["name"], "iPhone 17e")
        self.assertEqual(res["min_price"], 5299)
        self.assertEqual(res["max_price"], 7299)

    def test_snapshot_merge_history_and_live_override_in_product_pages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(Path(tmp))
            snap1 = {
                "updated_at": "2026-12-10T16:20:00+08:00",
                "products": {
                    "ai_pricing": {
                        "is_live": True,
                        "fetched_at": "2026-12-10T16:20:00+08:00",
                        "data_date": "2026-12-10",
                        "source_name": "DeepSeek 官方定价文档",
                        "source_url": "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",
                        "product_price_range": "实时测试区间 ¥4~27",
                        "headline_badges": ["DeepSeek deepseek-flash 输出 ¥4~8/百万"],
                        "variants": {
                            "deepseek": {
                                "is_live": True,
                                "fetched_at": "2026-12-10T16:20:00+08:00",
                                "data_date": "2026-12-10",
                                "source_name": "DeepSeek 官方定价文档",
                                "source_url": "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",
                                "price_range": "实时直连 ¥4~27 / 百万输出",
                                "price_min": 0.0,
                                "price_max": 27.0,
                                "typical_price": 8.0,
                                "tiers": [
                                    {"label": "deepseek-flash LIVE", "price": "输出 ¥4~8", "spec": "1M", "note": "实采"}
                                ],
                            }
                        },
                    }
                },
                "history_points": {"deepseek_flash_out_peak": 8.0},
                "diagnostics": {"deepseek": "ok"},
            }
            res = write_product_prices_snapshot(store, snap1, merge_existing=True)
            self.assertEqual(res["products_synced"], 1)
            loaded = load_product_prices_snapshot(store)
            self.assertIn("ai_pricing", loaded["products"])
            hist = load_product_price_history(store)
            self.assertEqual(hist["deepseek_flash_out_peak"], [{"d": "2026-12-10", "v": 8.0}])

            # Verify collect_products_dataset picks up live snapshot override
            ev = RawFeedItem(
                source="flash:cls",
                url="https://www.cls.cn/detail/999999",
                title="DeepSeek 宣布 V4 峰谷调价通知",
                snippet="DeepSeek 宣布 V4 峰谷调价通知",
                published_at="2026-12-10T15:00:00+08:00",
            ).to_l0_event(captured_at="2026-12-10T15:02:00+08:00")
            fact = L1Fact(
                event_id=ev.event_id,
                extracted_at="2026-12-10T15:02:05+08:00",
                model_version="rule-fallback-v2",
                schema_version="l1.v2",
                is_noise=False,
                event_type="product_launch",
                is_unexpected=True,
                origin_market="A_share",
                fact_summary="DeepSeek 宣布 V4 峰谷调价通知",
                sectors=["计算机"],
                tags=["deepseek", "调价"],
                fact_polarity="neutral",
                confirmation_level="official",
                impact_scope="industry",
                entities=["DeepSeek"],
                a_share_link_level="core_supply_chain",
                linked_targets=[],
                key_numbers=[],
            )
            products = collect_products_dataset(
                pairs=[(ev, fact)],
                quotes_map={},
                history_map={},
                store=store,
            )
            ai_prod = next(p for p in products if p["id"] == "ai_pricing")
            self.assertTrue(ai_prod["is_live"])
            self.assertEqual(ai_prod["price_range_label"], "实时测试区间 ¥4~27")
            ds_var = next(v for v in ai_prod["variants"] if v["id"] == "deepseek")
            self.assertEqual(ds_var["tiers"][0]["label"], "deepseek-flash LIVE")
            self.assertTrue(len(ds_var["price_alerts"]) >= 1)

    def test_staleness_guard_and_all_product_tomls_declare_freshness_metadata(self) -> None:
        now = datetime(2026, 12, 10, 16, 0, tzinfo=_TZ8)
        fresh = compute_staleness_status(verified_at="2026-12-10", max_stale_days=14, now_dt=now)
        self.assertFalse(fresh["is_stale"])
        self.assertEqual(fresh["age_days"], 0)

        stale = compute_staleness_status(verified_at="2026-10-01", max_stale_days=30, now_dt=now)
        self.assertTrue(stale["is_stale"])
        self.assertGreater(stale["age_days"], 30)

        # Anti-staleness CI invariant: every rules/products/*.toml MUST declare live & verification metadata
        files = discover_product_rule_files()
        self.assertGreaterEqual(len(files), 6)
        for f in files:
            cfg = load_product_rules(f)
            pid = cfg.get("id", f.stem)
            self.assertTrue(cfg.get("data_verified_at"), f"{pid} missing data_verified_at")
            self.assertTrue(cfg.get("live_feed_key"), f"{pid} missing live_feed_key")
            self.assertTrue(cfg.get("official_source_url"), f"{pid} missing official_source_url")
            self.assertGreaterEqual(int(cfg.get("max_stale_days", 0)), 1, f"{pid} invalid max_stale_days")


if __name__ == "__main__":
    unittest.main()
