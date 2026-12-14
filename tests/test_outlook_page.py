"""Offline unit tests for Macroeconomics Learning & Live Trend Outlook page (outlook-v2) and brief guards."""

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
    build_macro_asset_board,
    build_outlook_page,
    build_transmission_chains,
    curate_macro_news,
    parse_upcoming_calendar_entries,
)
from event_radar.quotes import write_macro_quotes_snapshot, write_price_history_snapshot
from event_radar.sources.fact_builders import build_macro_calendar
from event_radar.storage import JsonlArchiveStore
from event_radar.templates import load_template
from event_radar.views import build_archive_views


class TestOutlookMacroLearningPage(unittest.TestCase):
    def test_brief_completeness_guard_rejects_truncated_text_and_calendar_dedupes_country(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(Path(tmp) / "data")
            brief_path = store.data_dir / "views" / "daily_brief.json"
            brief_path.parent.mkdir(parents=True, exist_ok=True)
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

            brief_path.write_text(
                json.dumps(
                    {
                        "date": "2026-12-14",
                        "polished_text": "今天A股整体温和，沪深300小幅上行0.25%，新能源与制造板块表现相对活跃。",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            self.assertIsNotNone(load_cached_daily_brief(store, "2026-12-14"))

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

    def test_asset_board_chains_calendar_and_macro_news_curation(self) -> None:
        quotes = {
            "US10Y": {"key": "US10Y", "price": 4.45, "change_pct": -0.8, "unit": "%", "trade_date": "2026-12-14"},
            "CN10Y_ETF": {"key": "CN10Y_ETF", "price": 136.9, "change_pct": 0.15, "unit": "元", "trade_date": "2026-12-14"},
            "DXY": {"key": "DXY", "price": 105.5, "change_pct": -0.3, "unit": "点", "trade_date": "2026-12-14"},
            "USDCNH": {"key": "USDCNH", "price": 6.69, "change_pct": -0.1, "unit": "", "trade_date": "2026-12-14"},
            "BRENT": {"key": "BRENT", "price": 85.0, "change_pct": 0.9, "unit": "美元/桶", "trade_date": "2026-12-14"},
            "SH_AU": {"key": "SH_AU", "price": 800.0, "change_pct": 0.4, "unit": "元/克", "trade_date": "2026-12-14"},
            "CSI300": {"key": "CSI300", "price": 3998.0, "change_pct": 0.25, "unit": "点", "trade_date": "2026-12-14"},
            "NDX": {"key": "NDX", "price": 23588.0, "change_pct": 1.09, "unit": "点", "trade_date": "2026-12-14"},
        }
        bars_brent = [{"d": f"2026-10-{i:02d}", "o": 88, "h": 90, "l": 83, "c": 90 - i * 0.25} for i in range(1, 28)]
        board = build_macro_asset_board(quotes, {"BRENT": bars_brent}, ref_date="2026-12-14")
        anchors = {x["key"]: x for x in board["macro_anchors"]}
        equities = {x["key"]: x for x in board["equities"]}
        self.assertIn("BRENT", anchors)
        self.assertIn("US10Y", anchors)
        self.assertIn("CSI300", equities)
        self.assertIn("NDX", equities)
        self.assertFalse(anchors["BRENT"]["is_stale"])
        self.assertIsNotNone(anchors["BRENT"]["pos_60d"])

        chains = build_transmission_chains(quotes, {"BRENT": bars_brent})
        self.assertEqual(len(chains), 4)
        self.assertIn("10Y美债", chains[0]["live_strip"])
        self.assertIn("美元", chains[1]["live_strip"])

        ev_cn = RawFeedItem(
            source="flash:cls",
            url="https://example.com/cn-policy",
            title="央行宣布下调5年期以上LPR利率10个基点支持实体经济",
            snippet="中国人民银行公布最新贷款市场报价利率",
        ).to_l0_event(captured_at="2026-12-14T09:15:00+08:00")
        f_cn = L1Fact(
            event_id=ev_cn.event_id,
            extracted_at="2026-12-14T09:15:05+08:00",
            model_version="rule-fallback-v2",
            schema_version="l1.v2",
            is_noise=False,
            event_type="policy_macro",
            is_unexpected=True,
            origin_market="A_share",
            entities=["中国人民银行"],
            a_share_link_level="macro",
            linked_targets=["宏观与全市场"],
            key_numbers=["10个基点"],
            fact_summary="央行宣布下调5年期以上LPR利率10个基点支持实体经济",
            sectors=["宏观与全市场"],
            tags=["LPR", "降息"],
            fact_polarity="positive",
            confirmation_level="official",
            impact_scope="macro",
        )

        ev_fed = RawFeedItem(
            source="rss:fed_monetary",
            url="https://example.com/fed-fomc",
            title="美联储公布FOMC利率决议维持联邦基金利率区间不变",
            snippet="美联储官员称将继续观察通胀与就业数据",
        ).to_l0_event(captured_at="2026-12-14T03:00:00+08:00")
        f_fed = L1Fact(
            event_id=ev_fed.event_id,
            extracted_at="2026-12-14T03:00:05+08:00",
            model_version="rule-fallback-v2",
            schema_version="l1.v2",
            is_noise=False,
            event_type="policy_macro",
            is_unexpected=True,
            origin_market="Global_macro",
            entities=["美联储"],
            a_share_link_level="macro",
            linked_targets=["宏观与全市场"],
            key_numbers=[],
            fact_summary="美联储公布FOMC利率决议维持联邦基金利率区间不变",
            sectors=["宏观与全市场"],
            tags=["美联储", "FOMC"],
            fact_polarity="neutral",
            confirmation_level="official",
            impact_scope="macro",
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

        curated = curate_macro_news([(ev_cn, f_cn), (ev_fed, f_fed), (ev_cal, f_cal)], target_date="2026-12-14")
        self.assertEqual(len(curated["cn_macro"]), 1)
        self.assertEqual(len(curated["global_macro"]), 1)

    def test_build_archive_views_generates_macro_learning_outlook_page_and_cross_links(self) -> None:
        self.assertIn("<!DOCTYPE html>", load_template("outlook.html"))
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            store = JsonlArchiveStore(data_dir)

            ev_macro = RawFeedItem(
                source="flash:cls",
                url="https://example.com/macro-20261214",
                title="财政部等三部门公告优化消费税征收环节支持内需循环",
                snippet="财政部、海关总署、税务总局发布消费税政策调整公告",
            ).to_l0_event(captured_at="2026-12-14T16:30:00+08:00")
            f_macro = L1Fact(
                event_id=ev_macro.event_id,
                extracted_at="2026-12-14T16:30:05+08:00",
                model_version="rule-fallback-v2",
                schema_version="l1.v2",
                is_noise=False,
                event_type="policy_macro",
                is_unexpected=True,
                origin_market="A_share",
                entities=["财政部"],
                a_share_link_level="theme_only",
                linked_targets=["宏观与全市场"],
                key_numbers=[],
                fact_summary="财政部等三部门公告优化消费税征收环节支持内需循环",
                sectors=["宏观与全市场"],
                tags=["财政政策", "消费税"],
                fact_polarity="positive",
                confirmation_level="official",
                impact_scope="macro",
            )
            store.append_l0([ev_macro])
            store.append_l1([f_macro], {ev_macro.event_id: "2026-12-14"})

            write_macro_quotes_snapshot(
                store=store,
                quotes={
                    "BRENT": {"key": "BRENT", "label": "布伦特原油", "price": 85.5, "change_pct": 0.8, "unit": "美元/桶", "trade_date": "2026-12-14"},
                    "SH_AU": {"key": "SH_AU", "label": "沪金连续", "price": 799.2, "change_pct": -0.1, "unit": "元/克", "trade_date": "2026-12-14"},
                    "SH_CU": {"key": "SH_CU", "label": "沪铜连续", "price": 90370.0, "change_pct": -0.5, "unit": "元/吨", "trade_date": "2026-12-14"},
                    "CN10Y_ETF": {"key": "CN10Y_ETF", "label": "十年国债 ETF", "price": 136.95, "change_pct": 0.12, "unit": "元", "trade_date": "2026-12-14"},
                    "US10Y": {"key": "US10Y", "label": "10Y 美债收益率", "price": 4.88, "change_pct": -0.04, "unit": "%", "trade_date": "2026-12-14"},
                    "DXY": {"key": "DXY", "label": "美元指数 DXY", "price": 105.7, "change_pct": 0.2, "unit": "点", "trade_date": "2026-12-14"},
                    "USDCNH": {"key": "USDCNH", "label": "离岸人民币", "price": 6.69, "change_pct": 0.1, "unit": "", "trade_date": "2026-12-14"},
                    "CSI300": {"key": "CSI300", "label": "沪深300", "price": 3998.0, "change_pct": 0.25, "unit": "点", "trade_date": "2026-12-14"},
                    "NDX": {"key": "NDX", "label": "纳斯达克综合", "price": 23588.0, "change_pct": 1.09, "unit": "点", "trade_date": "2026-12-14"},
                },
            )
            write_price_history_snapshot(
                store=store,
                history_map={
                    "BRENT": [{"d": f"2026-11-{i:02d}", "o": 82, "h": 86, "l": 80, "c": 81 + i * 0.2} for i in range(1, 22)],
                    "CSI300": [{"d": f"2026-11-{i:02d}", "o": 3900, "h": 4020, "l": 3880, "c": 3900 + i * 4} for i in range(1, 22)],
                },
            )

            summary = build_archive_views(store=store, export_api=False)
            self.assertIn("outlook", summary)
            self.assertGreaterEqual(summary["outlook"]["macro_anchors_count"], 5)

            views_outlook = data_dir / "views" / "outlook.html"
            docs_outlook = data_dir / "docs" / "outlook.html"
            self.assertTrue(views_outlook.is_file())
            self.assertTrue(docs_outlook.is_file())

            html = docs_outlook.read_text(encoding="utf-8")
            self.assertNotIn("https://cdn.", html)
            self.assertIn('data-color="cn"', html)
            self.assertIn("font-toggle", html)
            self.assertIn("mobile-dock", html)

            # Dignified tone & no agricultural-specialized detours
            for forbidden in ("给不懂", "防骗口诀", "扫盲", "小白", "老人版", "农民版", "白条猪", "惠农贴息"):
                self.assertNotIn(forbidden, html, f"Unexpected wording {forbidden!r} in outlook.html")

            m = re.search(r"const DATA = (\{.*?\});\n", html, re.S)
            self.assertIsNotNone(m)
            assert m is not None
            payload = json.loads(m.group(1).replace("<\\/", "</"))
            self.assertEqual(payload["schema_version"], "outlook-v2")
            self.assertEqual(len(payload["pillars"]), 4)
            self.assertEqual(len(payload["chains"]), 4)
            self.assertEqual(len(payload["cycle_clock"]), 4)
            self.assertEqual(len(payload["terms"]), 12)
            self.assertIn("short_term", payload["horizons"])
            self.assertIn("medium_term", payload["horizons"])
            self.assertIn("long_cycle", payload["horizons"])
            rep = payload["briefing"]["report"]
            self.assertIn(rep["stance_code"], ("bullish", "mild_bull", "neutral", "mild_bear", "bearish"))
            self.assertTrue(rep["headline"])
            self.assertEqual(len(rep["sections"]), 3)
            self.assertIn("hero-stance-pill", html)
            self.assertIn("hero-paper-story", html)

            # Cross-page navigation links & unified front-page report wired on dashboard too
            dash_html = (data_dir / "docs" / "index.html").read_text(encoding="utf-8")
            self.assertIn("./outlook.html", dash_html)
            self.assertIn("hero-stance-pill", dash_html)
            self.assertIn("hero-story", dash_html)
            self.assertIn("./outlook.html", (data_dir / "docs" / "tracker.html").read_text(encoding="utf-8"))
            self.assertIn("./outlook.html", (data_dir / "docs" / "chains.html").read_text(encoding="utf-8"))
            self.assertIn("views/outlook.html", (data_dir / "views" / "README.md").read_text(encoding="utf-8"))
            chain_pages = list((data_dir / "docs" / "chains").glob("*.html"))
            self.assertTrue(chain_pages)
            self.assertIn("../outlook.html", chain_pages[0].read_text(encoding="utf-8"))

            standalone = build_outlook_page(store=store)
            self.assertEqual(standalone["latest_date"], "2026-12-14")
            self.assertGreater(standalone["html_bytes"], 10000)

    def test_market_edition_stance_and_structured_json_newspaper_polish(self) -> None:
        from datetime import datetime, timedelta, timezone

        from event_radar.briefing import build_market_report, detect_market_edition

        tz8 = timezone(timedelta(hours=8))
        # Tuesday 08:30 BJT (winter EST: 19:30 Monday ET -> US regular session already closed)
        ed_pre = detect_market_edition(
            as_of_utc8=datetime(2026, 12, 15, 8, 30, tzinfo=tz8),
            window="morning",
            quotes={"NDX": {"price": 23800, "change_pct": 1.2, "trade_date": "2026-12-14"}},
        )
        self.assertEqual(ed_pre["edition_code"], "pre_open_morning")
        self.assertIn("盘前早报", ed_pre["edition_badge"])
        self.assertIn("已收盘", ed_pre["us_status_label"])

        # Monday 23:45 BJT (winter EST: 10:45 Monday ET -> US market currently live)
        ed_live_us = detect_market_edition(
            as_of_utc8=datetime(2026, 12, 14, 23, 45, tzinfo=tz8),
            window="rolling",
        )
        self.assertEqual(ed_live_us["edition_code"], "us_live_evening")
        self.assertEqual(ed_live_us["us_session_status"], "open_live")
        self.assertIn("08:30", ed_live_us["session_note"])

        # Saturday 10:00 BJT -> weekend review
        ed_wk = detect_market_edition(
            as_of_utc8=datetime(2026, 12, 19, 10, 0, tzinfo=tz8),
            window="rolling",
        )
        self.assertEqual(ed_wk["edition_code"], "weekend_review")

        # Bullish morning vs overseas risk-off bearish cap
        dm_bull = {
            "cn_market": {"benchmarks": [{"key": "CSI300", "short_label": "沪深300", "change_pct": 1.15}], "groups": []},
            "us_market": {"benchmarks": [{"key": "NDX", "short_label": "纳斯达克", "change_pct": 1.85}]},
            "cn_macro": {"sentiment_index": 35.0, "regime": "偏暖"},
            "us_macro": {"sentiment_index": 28.0, "regime": "偏暖"},
            "global_macro": {"sentiment_index": 20.0, "events": []},
        }
        ms_bull = {
            "us_risk_gate": {"status": "risk_on", "score": 45.0, "label": "顺风"},
            "super_sectors": [
                {"name": "硬科技与AI算力", "plain": "芯片与光模块", "style": "growth", "pulse_score": 32.0, "swing_score": 25.0, "us_spillover": 28.0, "pos_60d": 42.0, "crowded": False, "reasons": ["隔夜美股科技走强带动AI链情绪升温"], "top_events": []},
                {"name": "周期资源", "plain": "煤炭与钢铁", "style": "cyclical", "pulse_score": -14.0, "swing_score": -5.0, "us_spillover": -8.0, "pos_60d": 80.0, "crowded": False, "reasons": ["需求预期偏弱"], "top_events": []},
            ],
        }
        rep_bull = build_market_report(
            dual_market=dm_bull,
            snapshot=None,
            quotes={"SPX": {"price": 6200, "change_pct": 1.2}, "NDX": {"price": 23800, "change_pct": 1.85}, "US10Y": {"price": 4.2, "change_pct": -1.1}},
            impact_report=None,
            macro_signals=ms_bull,
            date_str="2026-12-15",
            window="morning",
            as_of_utc8=datetime(2026, 12, 15, 8, 30, tzinfo=tz8),
            calendar_entries=[{"date_label": "12-16 03:00", "title": "美联储公布利率决议"}],
        )
        self.assertEqual(rep_bull["stance_code"], "bullish")
        self.assertIn("偏多看待", rep_bull["headline"])
        self.assertEqual(rep_bull["favored"][0]["name"], "硬科技与AI算力")
        self.assertEqual(rep_bull["caution"][0]["name"], "周期资源")
        self.assertIn("美联储公布利率决议", rep_bull["sections"][2]["body"])

        # Risk-off cap must prevent bullish stance even if A-share looks slightly positive
        ms_off = {
            "us_risk_gate": {"status": "risk_off", "score": -48.0, "label": "警报"},
            "super_sectors": [
                {"name": "金融与红利", "plain": "银行高股息", "style": "defensive", "pulse_score": 4.0, "swing_score": 6.0, "us_spillover": 0.0, "pos_60d": 45.0, "crowded": False, "reasons": ["防守配置占优"], "top_events": []},
            ],
        }
        rep_bear = build_market_report(
            dual_market=dm_bull,
            snapshot=None,
            quotes={"SPX": {"price": 5900, "change_pct": -2.6}},
            impact_report=None,
            macro_signals=ms_off,
            date_str="2026-12-15",
            window="morning",
            as_of_utc8=datetime(2026, 12, 15, 8, 30, tzinfo=tz8),
        )
        self.assertIn(rep_bear["stance_code"], ("mild_bear", "bearish"))

        # Structured JSON LLM polish passes reasoning_effort="none" and caches all 3 sections cleanly
        captured_payloads: list[dict] = []

        def _fake_json_llm(_url: str, _hdrs: dict, body: bytes, _timeout: int) -> bytes:
            captured_payloads.append(json.loads(body.decode("utf-8")))
            content = json.dumps(
                {
                    "headline": "今日盘前定调偏多：隔夜美股科技反弹，相对关注硬科技与AI算力，短期对周期资源保持谨慎。",
                    "overseas_para": "隔夜美股已收盘，纳斯达克与标普双双走强，同时十年期美债收益率小幅回落，对今天 A 股开盘情绪形成顺风支撑。",
                    "logic_para": "在外部科技走暖与国内政策托底配合下，芯片和算力方向资金关注度较高；而周期资源近期需求偏弱，短线宜多看少动等待企稳。",
                    "watch_para": "上午九点半开盘重点留意前半小时成交承接是否稳健，并提前盯紧明晚美联储利率决议的表态变化。",
                },
                ensure_ascii=False,
            )
            return json.dumps(
                {"choices": [{"finish_reason": "stop", "message": {"content": content}}]},
                ensure_ascii=False,
            ).encode("utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(Path(tmp) / "data")
            cfg = LlmConfig(api_key="test-key", base_url="https://api.example.com/v1", model="deepseek-flash")
            res = polish_briefing_with_llm(
                briefing={"cn_weather": {"label": "暖风偏多"}, "us_weather": {"label": "暖风偏多"}, "rule_one_liner": "基准。", "report": rep_bull},
                store=store,
                date_str="2026-12-15",
                window="morning",
                llm_config=cfg,
                http_post=_fake_json_llm,
            )
            self.assertIsNotNone(res)
            self.assertEqual(captured_payloads[0].get("reasoning_effort"), "none")
            self.assertGreaterEqual(int(captured_payloads[0].get("max_tokens", 0)), 1024)
            cached = load_cached_daily_brief(store, "2026-12-15")
            self.assertIsNotNone(cached)
            assert cached is not None
            self.assertIn("polished_report", cached)
            rep_merged = build_market_report(
                dual_market=dm_bull,
                snapshot=None,
                quotes={},
                impact_report=None,
                macro_signals=ms_bull,
                date_str="2026-12-15",
                window="morning",
                cached_polish=cached,
                as_of_utc8=datetime(2026, 12, 15, 8, 30, tzinfo=tz8),
            )
            self.assertTrue(rep_merged["is_llm_polished"])
            self.assertIn("今日盘前定调偏多", rep_merged["headline"])
            self.assertIn("美联储利率决议", rep_merged["sections"][2]["body"])


if __name__ == "__main__":
    unittest.main()
