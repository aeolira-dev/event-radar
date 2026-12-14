"""Offline unit tests for Macro & Trend Outlook page, MOA wholesale parser, agri quotes, and brief guards."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

from event_radar.briefing import load_cached_daily_brief, polish_briefing_with_llm
from event_radar.extractor import LlmConfig
from event_radar.models import L1Fact, RawFeedItem
from event_radar.outlook_page import (
    build_commodity_cycle_board,
    build_outlook_page,
    curate_practical_news,
    extract_moa_wholesale_from_text,
    parse_upcoming_calendar_entries,
)
from event_radar.quotes import (
    _SINA_CORE_SPECS,
    _sina_history_spec_map,
    write_macro_quotes_snapshot,
    write_price_history_snapshot,
)
from event_radar.sources.fact_builders import build_macro_calendar
from event_radar.storage import JsonlArchiveStore
from event_radar.templates import load_template
from event_radar.views import build_archive_views


class TestOutlookPageAndAgriQuotes(unittest.TestCase):
    def test_agri_and_urea_futures_registered_in_quotes_and_history(self) -> None:
        core_keys = {spec[0] for spec in _SINA_CORE_SPECS}
        hist_map = _sina_history_spec_map()
        for key in (
            "LH_FUT",
            "JD_FUT",
            "C_FUT",
            "M_FUT",
            "Y_FUT",
            "P_FUT",
            "SR_FUT",
            "CF_FUT",
            "AP_FUT",
            "UR_FUT",
        ):
            self.assertIn(key, core_keys, f"{key} missing from _SINA_CORE_SPECS")
            self.assertIn(key, hist_map, f"{key} missing from history spec map")
            self.assertEqual(hist_map[key][0], "sina_nf")

    def test_moa_wholesale_parser_converts_kg_to_jin(self) -> None:
        sample = (
            "【12月14日全国农产品批发市场猪肉平均价格为15.36元/公斤 比上周五上升2.3%】"
            "据农业农村部监测，12月14日“农产品批发价格200指数”为116.01，比上周五上升1.20个点，"
            "“菜篮子”产品批发价格指数为116.40，比上周五上升1.39个点。截至今日14:00时，"
            "全国农产品批发市场猪肉平均价格为15.36元/公斤，比上周五上升2.3%；"
            "牛肉75.78元/公斤，比上周五上升0.2%；羊肉67.91元/公斤，比上周五上升0.3%；"
            "鸡蛋9.05元/公斤，比上周五下降0.1%。"
        )
        parsed = extract_moa_wholesale_from_text(
            sample,
            captured_at="2026-12-14T14:32:23+08:00",
            url="https://example.com/moa",
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["data_date"], "2026-12-14")
        self.assertAlmostEqual(parsed["pork_kg"], 15.36)
        self.assertAlmostEqual(parsed["pork_jin"], 7.68)
        self.assertIn("上升2.3%", parsed["pork_chg"])
        self.assertAlmostEqual(parsed["beef_jin"], 37.89)
        self.assertAlmostEqual(parsed["egg_jin"], 4.53)
        self.assertAlmostEqual(parsed["index_200"], 116.01)
        self.assertAlmostEqual(parsed["basket_index"], 116.40)

    def test_brief_completeness_guard_rejects_truncated_text_and_calendar_dedupes_country(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(Path(tmp) / "data")
            brief_path = store.data_dir / "views" / "daily_brief.json"
            brief_path.parent.mkdir(parents=True, exist_ok=True)
            # Truncated mid-sentence (no ending punctuation) must be rejected
            brief_path.write_text(
                json.dumps(
                    {
                        "date": "2026-12-14",
                        "polished_text": "今天A股整体偏冷，沪深300只涨0.25%，但新能源车涨3.2%，螺纹钢涨",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            self.assertIsNone(load_cached_daily_brief(store, "2026-12-14"))

            # Complete sentence accepted
            brief_path.write_text(
                json.dumps(
                    {
                        "date": "2026-12-14",
                        "polished_text": "今天A股整体偏冷，沪深300小幅上行0.25%，新能源车与钢铁表现相对活跃。",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            loaded = load_cached_daily_brief(store, "2026-12-14")
            self.assertIsNotNone(loaded)

            # LLM response with finish_reason="length" is rejected even if text looks long
            cfg = LlmConfig(base_url="https://api.example.com/v1", api_key="test-key", model="test-m")

            def _fake_truncated_post(_url, _headers, _body, _timeout):
                return json.dumps(
                    {
                        "choices": [
                            {
                                "finish_reason": "length",
                                "message": {"content": "今天A股整体温和，新能源和有色表现较好。"},
                            }
                        ]
                    }
                ).encode("utf-8")

            res = polish_briefing_with_llm(
                briefing={"cn_weather": {"label": "震荡"}, "us_weather": {"label": "震荡"}, "rule_one_liner": "基准"},
                store=store,
                date_str="2026-12-14",
                llm_config=cfg,
                http_post=_fake_truncated_post,
                write_cache=False,
            )
            self.assertIsNone(res)

        # build_macro_calendar should not produce "中国中国央行"
        cal_fact = build_macro_calendar(
            source="em:eco_calendar",
            as_of="2026-12-14",
            horizon_days=7,
            items=[
                ("12-15 10:00", "中国", "中国国家统计局国民经济运行情况新闻发布会"),
                ("12-21 09:15", "中国", "央行贷款市场报价利率(LPR)"),
            ],
        )
        self.assertIsNotNone(cal_fact)
        assert cal_fact is not None
        self.assertNotIn("中国中国", cal_fact.snippet)
        self.assertIn("12-15 10:00 中国国家统计局国民经济运行情况新闻发布会", cal_fact.snippet)
        self.assertIn("12-21 09:15 中国央行贷款市场报价利率(LPR)", cal_fact.snippet)

    def test_commodity_board_calendar_and_news_curation_filters_apple_tech(self) -> None:
        quotes = {
            "LH_FUT": {"key": "LH_FUT", "price": 9000.0, "change_pct": 1.2, "unit": "元/吨", "trade_date": "2026-12-14"},
            "C_FUT": {"key": "C_FUT", "price": 2140.0, "change_pct": -0.3, "unit": "元/吨", "trade_date": "2026-12-14"},
            "BRENT": {"key": "BRENT", "price": 85.0, "change_pct": 0.9, "unit": "美元/桶", "trade_date": "2026-12-14"},
            "SH_AU": {"key": "SH_AU", "price": 800.0, "change_pct": 0.4, "unit": "元/克", "trade_date": "2026-12-14"},
        }
        bars_lh = [{"d": f"2026-10-{i:02d}", "o": 9500, "h": 9600, "l": 8800, "c": 9800 - i * 35} for i in range(1, 28)]
        board = build_commodity_cycle_board(quotes, {"LH_FUT": bars_lh}, ref_date="2026-12-14")
        agri = {x["key"]: x for x in board["agri"]}
        self.assertIn("LH_FUT", agri)
        self.assertAlmostEqual(agri["LH_FUT"]["jin_price"], 4.5)
        self.assertFalse(agri["LH_FUT"]["is_stale"])
        self.assertLessEqual(agri["LH_FUT"]["pos_60d"], 35.0)

        # News curation should keep agri policy and keep Apple iPhone news out of agri bucket
        ev_agri = RawFeedItem(
            source="flash:cls",
            url="https://example.com/agri1",
            title="中央财政安排5.23亿元助力畜牧业生产平稳越冬",
            snippet="财政部会同农业农村部下达中央财政农业生产防灾救灾资金5.23亿元",
        ).to_l0_event(captured_at="2026-12-14T15:30:00+08:00")
        f_agri = L1Fact(
            event_id=ev_agri.event_id,
            extracted_at="2026-12-14T15:30:05+08:00",
            model_version="rule-fallback-v2",
            schema_version="l1.v2",
            is_noise=False,
            event_type="policy_macro",
            is_unexpected=True,
            origin_market="A_share",
            entities=["农业农村部"],
            a_share_link_level="core_supply_chain",
            linked_targets=["农林牧渔"],
            key_numbers=["5.23亿元"],
            fact_summary="中央财政安排5.23亿元助力畜牧业生产平稳越冬",
            sectors=["农林牧渔"],
            tags=["畜牧业", "财政补贴"],
            fact_polarity="positive",
            confirmation_level="official",
            impact_scope="industry",
        )

        ev_iphone = RawFeedItem(
            source="flash:cls",
            url="https://example.com/iphone",
            title="消息称苹果暂无iPhone Air 3计划",
            snippet="苹果公司或调整iPhone产品线",
        ).to_l0_event(captured_at="2026-12-14T16:00:00+08:00")
        f_iphone = L1Fact(
            event_id=ev_iphone.event_id,
            extracted_at="2026-12-14T16:00:05+08:00",
            model_version="rule-fallback-v2",
            schema_version="l1.v2",
            is_noise=False,
            event_type="product_launch",
            is_unexpected=True,
            origin_market="US_tech",
            entities=["苹果"],
            a_share_link_level="core_supply_chain",
            linked_targets=["电子"],
            key_numbers=[],
            fact_summary="消息称苹果暂无iPhone Air 3计划",
            sectors=["农林牧渔", "电子"],
            tags=["iPhone"],
            fact_polarity="negative",
            confirmation_level="media_reported",
            impact_scope="industry",
        )

        ev_cal = RawFeedItem(
            source="em:eco_calendar",
            url="https://www.stats.gov.cn/sj/fbrc/?er_fact=macro_calendar:2026-12-14",
            title="未来7日重要宏观日历（2项，2026-12-14起）",
            snippet="12-15 10:00 中国中国国家统计局国民经济运行情况新闻发布会；12-21 09:15 中国央行贷款市场报价利率(LPR)",
        ).to_l0_event(captured_at="2026-12-14T08:00:00+08:00")
        f_cal = L1Fact(
            event_id=ev_cal.event_id,
            extracted_at="2026-12-14T08:00:05+08:00",
            model_version="struct-v1",
            schema_version="l1.v2",
            is_noise=False,
            event_type="policy_macro",
            is_unexpected=False,
            origin_market="Global_macro",
            entities=[],
            a_share_link_level="macro",
            linked_targets=["宏观与全市场"],
            key_numbers=[],
            fact_summary="未来7日重要宏观日历（2项，2026-12-14起）",
            sectors=["宏观与全市场"],
            tags=["宏观日历"],
            fact_polarity="neutral",
            confirmation_level="official",
            impact_scope="macro",
        )

        cal_parsed = parse_upcoming_calendar_entries([(ev_cal, f_cal)])
        self.assertTrue(cal_parsed["is_live"])
        self.assertEqual(len(cal_parsed["items"]), 2)
        self.assertNotIn("中国中国", cal_parsed["items"][0]["title"])
        self.assertEqual(cal_parsed["items"][1]["category"], "央行利率")

        curated = curate_practical_news([(ev_agri, f_agri), (ev_iphone, f_iphone), (ev_cal, f_cal)], target_date="2026-12-14")
        self.assertEqual(len(curated["agri"]), 1)
        self.assertIn("畜牧业", curated["agri"][0]["summary"])
        # Apple iPhone news must NOT be in agri bucket
        self.assertTrue(all("iPhone" not in x["summary"] for x in curated["agri"]))

    def test_build_archive_views_generates_dignified_outlook_page_and_cross_links(self) -> None:
        self.assertIn("<!DOCTYPE html>", load_template("outlook.html"))
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            store = JsonlArchiveStore(data_dir)

            # Seed realistic L0/L1 including MOA bulletin + macro calendar + agri news
            ev_moa = RawFeedItem(
                source="flash:cls",
                url="https://example.com/moa-20261214",
                title="12月14日全国农产品批发市场猪肉平均价格为15.36元/公斤 比上周五上升2.3%",
                snippet=(
                    "据农业农村部监测，12月14日“农产品批发价格200指数”为116.01，比上周五上升1.20个点，"
                    "全国农产品批发市场猪肉平均价格为15.36元/公斤，比上周五上升2.3%；牛肉75.78元/公斤，比上周五上升0.2%；鸡蛋9.05元/公斤，比上周五下降0.1%。"
                ),
            ).to_l0_event(captured_at="2026-12-14T14:32:00+08:00")
            f_moa = L1Fact(
                event_id=ev_moa.event_id,
                extracted_at="2026-12-14T14:32:05+08:00",
                model_version="rule-fallback-v2",
                schema_version="l1.v2",
                is_noise=False,
                event_type="industry_supply",
                is_unexpected=False,
                origin_market="A_share",
                entities=["农业农村部"],
                a_share_link_level="core_supply_chain",
                linked_targets=["农林牧渔"],
                key_numbers=["15.36元/公斤", "+2.3%"],
                fact_summary="12月14日全国农产品批发市场猪肉均价15.36元/公斤，环比上升2.3%",
                sectors=["农林牧渔"],
                tags=["猪价", "菜篮子"],
                fact_polarity="positive",
                confirmation_level="official",
                impact_scope="industry",
            )
            store.append_l0([ev_moa])
            store.append_l1([f_moa], {ev_moa.event_id: "2026-12-14"})

            write_macro_quotes_snapshot(
                store=store,
                quotes={
                    "LH_FUT": {"key": "LH_FUT", "label": "生猪期货连续", "price": 8950.0, "change_pct": 0.4, "unit": "元/吨", "trade_date": "2026-12-14"},
                    "C_FUT": {"key": "C_FUT", "label": "玉米期货连续", "price": 2140.0, "change_pct": -0.2, "unit": "元/吨", "trade_date": "2026-12-14"},
                    "UR_FUT": {"key": "UR_FUT", "label": "尿素期货连续", "price": 1780.0, "change_pct": 0.6, "unit": "元/吨", "trade_date": "2026-12-14"},
                    "BRENT": {"key": "BRENT", "label": "布伦特原油", "price": 85.5, "change_pct": 0.8, "unit": "美元/桶", "trade_date": "2026-12-14"},
                    "SH_AU": {"key": "SH_AU", "label": "沪金连续", "price": 799.2, "change_pct": -0.1, "unit": "元/克", "trade_date": "2026-12-14"},
                    "CN10Y_ETF": {"key": "CN10Y_ETF", "label": "十年国债 ETF", "price": 136.95, "change_pct": 0.12, "unit": "元", "trade_date": "2026-12-14"},
                    "US10Y": {"key": "US10Y", "label": "10Y 美债收益率", "price": 4.88, "change_pct": -0.04, "unit": "%", "trade_date": "2026-12-14"},
                    "CSI300": {"key": "CSI300", "label": "沪深300", "price": 3998.0, "change_pct": 0.25, "unit": "点", "trade_date": "2026-12-14"},
                    "NDX": {"key": "NDX", "label": "纳斯达克综合", "price": 23588.0, "change_pct": 1.09, "unit": "点", "trade_date": "2026-12-14"},
                },
            )
            write_price_history_snapshot(
                store=store,
                history_map={
                    "LH_FUT": [{"d": f"2026-11-{i:02d}", "o": 9000, "h": 9200, "l": 8800, "c": 8900 + (i % 5) * 30} for i in range(1, 22)],
                    "BRENT": [{"d": f"2026-11-{i:02d}", "o": 82, "h": 86, "l": 80, "c": 81 + i * 0.2} for i in range(1, 22)],
                },
            )

            summary = build_archive_views(store=store, export_api=False)
            self.assertIn("outlook", summary)
            self.assertTrue(summary["outlook"]["moa_has_live"])

            views_outlook = data_dir / "views" / "outlook.html"
            docs_outlook = data_dir / "docs" / "outlook.html"
            self.assertTrue(views_outlook.is_file())
            self.assertTrue(docs_outlook.is_file())

            html = docs_outlook.read_text(encoding="utf-8")
            self.assertNotIn("https://cdn.", html)
            self.assertIn('data-color="cn"', html)
            self.assertIn("font-toggle", html)
            self.assertIn("mobile-dock", html)

            # Respectful & dignified tone check: zero patronizing wording
            for forbidden in ("给不懂", "防骗口诀", "扫盲", "小白", "老人版", "农民版"):
                self.assertNotIn(forbidden, html, f"Found patronizing wording {forbidden!r} in outlook.html")

            m = re.search(r"const DATA = (\{.*?\});\n", html, re.S)
            self.assertIsNotNone(m)
            assert m is not None
            payload = json.loads(m.group(1).replace("<\\/", "</"))
            self.assertEqual(payload["schema_version"], "outlook-v1")
            self.assertEqual(len(payload["pillars"]), 4)
            self.assertIsNotNone(payload["moa"])
            self.assertAlmostEqual(payload["moa"]["pork_jin"], 7.68)
            self.assertGreaterEqual(len(payload["commodities"]["agri"]), 3)
            self.assertIn("short_term", payload["horizons"])
            self.assertIn("medium_term", payload["horizons"])
            self.assertIn("long_cycle", payload["horizons"])

            # Cross-page navigation links wired everywhere
            self.assertIn("./outlook.html", (data_dir / "docs" / "index.html").read_text(encoding="utf-8"))
            self.assertIn("./outlook.html", (data_dir / "docs" / "tracker.html").read_text(encoding="utf-8"))
            self.assertIn("./outlook.html", (data_dir / "docs" / "chains.html").read_text(encoding="utf-8"))
            self.assertIn("views/outlook.html", (data_dir / "views" / "README.md").read_text(encoding="utf-8"))
            chain_pages = list((data_dir / "docs" / "chains").glob("*.html"))
            self.assertTrue(chain_pages)
            self.assertIn("../outlook.html", chain_pages[0].read_text(encoding="utf-8"))

            # Standalone build_outlook_page also works without precomputed context
            standalone = build_outlook_page(store=store)
            self.assertEqual(standalone["latest_date"], "2026-12-14")
            self.assertGreater(standalone["html_bytes"], 10000)


if __name__ == "__main__":
    unittest.main()
