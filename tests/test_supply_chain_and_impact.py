"""Offline unit tests for supply-chain role penetration, shock gating, sentiment calibration, ETF history, and PIT verification."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from event_radar.cli import main as cli_main
from event_radar.dashboard import build_html_dashboard
from event_radar.digest import render_daily_digest, render_telegram_digest_html
from event_radar.extractor import RuleFallbackExtractor
from event_radar.impact import _classify_alignment, build_market_impact_report
from event_radar.mcp_server import EventRadarMcpServer
from event_radar.models import L1Fact, RawFeedItem
from event_radar.notifier import (
    WatchlistConfig,
    evaluate_alert_gate,
    format_alert_message,
    format_alert_telegram_html,
)
from event_radar.quotes import (
    _default_history_quote_keys,
    _sina_history_spec_map,
    merge_live_quotes_into_history,
    parse_sina_quote_ohlc,
    write_macro_quotes_snapshot,
    write_price_history_snapshot,
)
from event_radar.sentiment import compute_market_sentiment, render_sentiment_markdown_table
from event_radar.sources.base import SourceConfig
from event_radar.sources.rss import RssSourceAdapter
from event_radar.storage import JsonlArchiveStore
from event_radar.supply_chain import analyze_supply_chain_context


class TestSupplyChainAndImpactEngine(unittest.TestCase):
    def test_rss_source_keyword_filtering_offline(self) -> None:
        sample_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>Tech Feed</title>
          <item>
            <title>\xe9\xb8\xbf\xe6\xb5\xb7\xe7\xb2\xbe\xe5\xaf\x86\xe7\xb3\xbb\xe7\xbb\x9f\xe9\x81\xad\xe7\xbd\x91\xe7\xbb\x9c\xe6\x94\xbb\xe5\x87\xbb\xef\xbc\x8c\xe5\xba\x94\xe6\x80\xa5\xe9\x9a\x94\xe7\xa6\xbb\xe9\x83\xa8\xe5\x88\x86\xe6\x9c\x8d\xe5\x8a\xa1\xe5\x99\xa8</title>
            <link>https://example.com/foxconn-hack</link>
            <description>\xe8\x8b\xb1\xe4\xbc\x9f\xe8\xbe\xbeAI\xe6\x9c\x8d\xe5\x8a\xa1\xe5\x99\xa8\xe4\xbb\xa3\xe5\xb7\xa5\xe5\x8e\x82\xe9\x80\x9a\xe6\x8a\xa5\xe5\xae\x89\xe5\x85\xa8\xe4\xba\x8b\xe4\xbb\xb6</description>
            <pubDate>Thu, 03 Dec 2026 08:30:00 +0800</pubDate>
          </item>
          <item>
            <title>GTA 6 \xe6\x9c\x80\xe6\x96\xb0\xe9\xa2\x84\xe5\x91\x8a\xe7\x89\x87\xe6\x92\xad\xe6\x94\xbe\xe9\x87\x8f\xe7\xa0\xb4\xe7\xba\xaa\xe5\xbd\x95</title>
            <link>https://example.com/gta6</link>
            <description>\xe6\xb8\xb8\xe6\x88\x8f\xe7\x8e\xa9\xe5\xae\xb6\xe7\x83\xad\xe8\xae\xae</description>
            <pubDate>Thu, 03 Dec 2026 09:00:00 +0800</pubDate>
          </item>
        </channel></rss>
        """
        cfg = SourceConfig(
            id="rss:ithome_supply",
            type="rss",
            enabled=True,
            url="https://example.com/rss",
            origin_market="US_tech",
            extra={
                "include_keywords": ["鸿海", "英伟达", "代工", "网络攻击"],
                "exclude_keywords": ["GTA", "游戏", "八卦"],
            },
        )
        adapter = RssSourceAdapter(
            config=cfg,
            http_fetch=lambda _u, _h, _b, _t: sample_xml,
        )
        items = adapter.fetch()
        self.assertEqual(len(items), 1)
        self.assertIn("鸿海精密", items[0].title)

    def test_foxconn_supply_chain_penetration_and_rule_fallback(self) -> None:
        text = (
            "鸿海精密公告部分信息系统遭暗网组织White Armor网络攻击窃取55GB数据，"
            "团队已隔离受影响服务器并修补漏洞，目前运营正常，未对财务状况及业务造成重大影响。"
        )
        ctx = analyze_supply_chain_context(text, is_unexpected=True, event_type="risk_negative")
        self.assertIsNotNone(ctx.primary_entity)
        assert ctx.primary_entity is not None
        self.assertEqual(ctx.primary_entity.id, "foxconn")
        self.assertEqual(ctx.shock_category, "cyberattack")
        self.assertEqual(ctx.materiality_status, "contained_or_immaterial")
        self.assertLess(ctx.shock_severity_mult, 1.0)
        self.assertTrue(any("601138.SH" in s for s in ctx.inferred_stocks))
        self.assertIn("计算机", ctx.reverse_sectors)
        self.assertTrue(ctx.is_major_supply_chain_shock)

        extractor = RuleFallbackExtractor()
        ev = RawFeedItem(
            source="rss:ithome_supply",
            url="https://example.com/foxconn-cyber",
            title="快科技：英伟达AI服务器代工龙头鸿海精密系统突遭网络攻击",
            snippet=text,
        ).to_l0_event(captured_at="2026-12-03T10:15:00+08:00")
        fact = extractor.extract(ev, origin_market_hint="US_tech")
        self.assertFalse(fact.is_noise)
        self.assertEqual(fact.a_share_link_level, "core_supply_chain")
        self.assertEqual(fact.impact_scope, "industry")
        self.assertIn("601138.SH", fact.linked_targets)
        self.assertIn("电子", fact.sectors)

    def test_supply_chain_shock_alert_gate_and_formatting(self) -> None:
        ev = RawFeedItem(
            source="rss:gnews_supply_odm",
            url="https://example.com/foxconn-halt",
            title="鸿海精密核心AI服务器信息系统遭网络攻击，网络安全团队隔离处置",
            snippet="暗网组织声称窃取55GB敏感数据，团队称已隔离受影响服务器并修补漏洞，未对财务造成重大影响",
        ).to_l0_event(captured_at="2026-12-03T10:20:00+08:00")
        fact = L1Fact(
            event_id=ev.event_id,
            extracted_at="2026-12-03T10:21:00+08:00",
            model_version="deepseek-flash",
            schema_version="l1.v2",
            is_noise=False,
            event_type="risk_negative",
            is_unexpected=True,
            origin_market="US_tech",
            entities=["鸿海精密"],
            a_share_link_level="core_supply_chain",
            linked_targets=["601138.SH", "电子"],
            key_numbers=["55GB"],
            fact_summary="鸿海精密部分系统遭网络攻击，已隔离并称未对财务造成重大影响",
            sectors=["电子"],
            tags=["服务器代工", "网络安全"],
            fact_polarity="negative",
            confirmation_level="media_reported",
            impact_scope="industry",
        )
        wl = WatchlistConfig()
        gate = evaluate_alert_gate(ev, fact, wl)
        self.assertTrue(gate.should_notify)
        self.assertEqual(gate.reason, "supply_chain_shock")

        md_msg = format_alert_message(ev, fact, gate)
        tg_msg, _tg_kb = format_alert_telegram_html(ev, fact, gate)
        self.assertIn("601138.SH", md_msg)
        self.assertIn("英伟达最大 AI 服务器代工厂", md_msg)
        self.assertIn("对冲", md_msg)
        self.assertIn("601138.SH", tg_msg)

    def test_sentiment_anti_noise_and_diminishing_saturation(self) -> None:
        base_ts = "2026-12-10T10:00:00+08:00"
        # 1. GTA 6 gaming ban + Iranian military drone + Dutch ministry should NOT pollute 计算机 or 电子
        ev_gta = RawFeedItem(
            source="rss:gnews_cn_macro",
            url="https://example.com/gta-noise",
            title="GTA 6 遭伊拉克游戏封禁，黑市售卖光盘被罚约14万元人民币",
            snippet="文化监管部门查处违禁游戏",
        ).to_l0_event(captured_at=base_ts)
        f_gta = L1Fact(
            event_id=ev_gta.event_id,
            extracted_at=base_ts,
            model_version="test",
            schema_version="l1.v2",
            is_noise=False,
            event_type="risk_negative",
            is_unexpected=True,
            origin_market="Global_macro",
            entities=["Rockstar Games"],
            a_share_link_level="theme_only",
            linked_targets=[],
            key_numbers=["14万元"],
            fact_summary="伊拉克封禁《GTA 6》违禁销售罚款约14万元人民币",
            sectors=[],
            tags=["风险提示"],
            fact_polarity="negative",
            confirmation_level="media_reported",
            impact_scope="macro",
        )

        # 2. Valid macro inflation + ETF inflows news containing "nfl" substring MUST NOT be dropped!
        ev_fed = RawFeedItem(
            source="rss:fed_monetary",
            url="https://example.com/fed-inflows",
            title="US inflation data cools as Treasury ETF inflows rebound",
            snippet="Federal Reserve officials note easing inflation pressure and steady ETF inflows",
        ).to_l0_event(captured_at="2026-12-10T10:05:00+08:00")
        f_fed = L1Fact(
            event_id=ev_fed.event_id,
            extracted_at="2026-12-10T10:06:00+08:00",
            model_version="test",
            schema_version="l1.v2",
            is_noise=False,
            event_type="policy_macro",
            is_unexpected=False,
            origin_market="Global_macro",
            entities=["Federal Reserve"],
            a_share_link_level="theme_only",
            linked_targets=[],
            key_numbers=[],
            fact_summary="美国通胀降温且ETF资金流入回升",
            sectors=[],
            tags=["通胀", "美联储"],
            fact_polarity="positive",
            confirmation_level="official",
            impact_scope="macro",
        )

        # 3. Historical frozen theme_only Hon Hai event should penetrate read-only to 电子 & 601138.SH
        ev_hh = RawFeedItem(
            source="flash:cls",
            url="https://example.com/honhai-cap",
            title="鸿海向利亿国际增资228亿新台币",
            snippet="全球最大AI服务器代工厂鸿海精密扩充算力产线投资",
        ).to_l0_event(captured_at="2026-12-10T10:10:00+08:00")
        f_hh = L1Fact(
            event_id=ev_hh.event_id,
            extracted_at="2026-12-10T10:11:00+08:00",
            model_version="test",
            schema_version="l1.v2",
            is_noise=False,
            event_type="major_order",
            is_unexpected=True,
            origin_market="US_tech",
            entities=["鸿海精密"],
            a_share_link_level="theme_only",
            linked_targets=[],
            key_numbers=["228亿新台币"],
            fact_summary="鸿海精密增资228亿新台币扩充AI服务器相关投资",
            sectors=[],
            tags=["算力基础设施"],
            fact_polarity="positive",
            confirmation_level="media_reported",
            impact_scope="company",
        )

        # 4. Boilerplate multi-sector spray without concrete numbers
        ev_spray = RawFeedItem(
            source="gov_cn:policy",
            url="https://example.com/gov-plan",
            title="印发推进人工智能赋能新型工业化若干措施推动高质量发展工作方案",
            snippet="组织召开会议加快培育发展新质生产力建立健全长效机制",
        ).to_l0_event(captured_at="2026-12-10T10:20:00+08:00")
        f_spray = L1Fact(
            event_id=ev_spray.event_id,
            extracted_at="2026-12-10T10:21:00+08:00",
            model_version="test",
            schema_version="l1.v2",
            is_noise=False,
            event_type="policy_macro",
            is_unexpected=False,
            origin_market="A_share",
            entities=["工信部"],
            a_share_link_level="core_supply_chain",
            linked_targets=["电力设备", "机械设备", "汽车", "计算机"],
            key_numbers=[],
            fact_summary="发布推进人工智能赋能高质量发展工作方案，召开工作会议加快培育新质生产力",
            sectors=["电力设备", "机械设备", "汽车", "计算机"],
            tags=["产业政策"],
            fact_polarity="positive",
            confirmation_level="official",
            impact_scope="macro",
        )

        snap = compute_market_sentiment(
            [(ev_gta, f_gta), (ev_fed, f_fed), (ev_hh, f_hh), (ev_spray, f_spray)],
            date_str="2026-12-10",
            window="rolling",
        )
        # GTA skipped -> 3 valid non-entertainment events counted
        self.assertGreaterEqual(snap.pos_total, 2)
        self.assertEqual(snap.neg_total, 0)
        self.assertTrue(-100.0 <= snap.market_sentiment_index <= 100.0)
        elec_row = next((r for r in snap.sectors if r.sector == "电子"), None)
        self.assertIsNotNone(elec_row)
        assert elec_row is not None
        self.assertTrue(-100.0 <= elec_row.sentiment_index <= 100.0)
        self.assertEqual(elec_row.events[0].a_share_link_level, "core_supply_chain")
        self.assertTrue(any("601138.SH" in s for s in elec_row.events[0].a_share_stocks))
        # Boilerplate multi-sector spray in 电力设备 is strongly dampened (< 18 pts per sprayed sector)
        pwr_row = next((r for r in snap.sectors if r.sector == "电力设备"), None)
        self.assertIsNotNone(pwr_row)
        assert pwr_row is not None
        self.assertLess(pwr_row.bull_score, 18.0)

    def test_quotes_etf_and_chain_stock_history_and_open_merge(self) -> None:
        spec_map = _sina_history_spec_map()
        keys = _default_history_quote_keys()
        self.assertEqual(spec_map.get("ETF_159997.SZ"), ("sina_cn", "sz159997"))
        self.assertEqual(spec_map.get("ETF_512480.SH"), ("sina_cn", "sh512480"))
        self.assertEqual(spec_map.get("STK_601138.SH"), ("sina_cn", "sh601138"))
        self.assertIn("ETF_159997.SZ", keys)
        self.assertIn("STK_601138.SH", keys)

        raw_sina = "工业富联,36.00,37.53,35.89,36.23,35.60,0,0,0,0"
        ohlc = parse_sina_quote_ohlc(raw_sina, "ashare")
        self.assertEqual(ohlc["open"], 36.0)
        self.assertEqual(ohlc["high"], 36.23)
        self.assertEqual(ohlc["low"], 35.60)

        merged = merge_live_quotes_into_history(
            {"STK_601138.SH": [{"d": "2026-12-10", "o": 38.0, "h": 38.54, "l": 37.11, "c": 37.53}]},
            {
                "STK_601138.SH": {
                    "key": "STK_601138.SH",
                    "price": 35.89,
                    "open": 36.0,
                    "high": 36.23,
                    "low": 35.60,
                    "as_of": "2026-12-11T11:15:00+08:00",
                }
            },
        )
        bar = merged["STK_601138.SH"][-1]
        self.assertEqual(bar["d"], "2026-12-11")
        self.assertEqual(bar["o"], 36.0)
        self.assertEqual(bar["c"], 35.89)

    def test_impact_report_pit_alignment_and_dashboard_upgrade(self) -> None:
        self.assertEqual(_classify_alignment(40.0, 40.0, 1.5), ("bull_resonance", "🔥 利好共振"))
        self.assertEqual(_classify_alignment(-45.0, -45.0, -2.5), ("bear_confirm", "⚡ 利空兑现"))
        self.assertEqual(_classify_alignment(40.0, 40.0, -1.8), ("div_bull_drop", "⚠️ 情绪背离·承压"))
        self.assertEqual(_classify_alignment(-40.0, -40.0, 1.2), ("div_bear_rally", "🛡️ 利空抗跌"))

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            store = JsonlArchiveStore(data_dir)

            # Event published on 2026-12-09 (lag <= 48h), but captured_at AFTER 09:25 on 2026-12-10 -> strict PIT T1 MUST be 2026-12-11!
            ev = RawFeedItem(
                source="rss:gnews_supply_odm",
                url="https://example.com/foxconn-pit",
                title="英伟达最大服务器代工厂鸿海精密遭网络攻击，部分系统受波及",
                snippet="工业富联母公司鸿海精密通报安全事件，网络安全团队介入隔离处置",
                published_at="2026-12-09T10:00:00+08:00",
            ).to_l0_event(captured_at="2026-12-10T14:30:00+08:00")
            fact = RuleFallbackExtractor().extract(ev, origin_market_hint="US_tech")
            store.append_l0([ev])
            store.append_l1([fact], event_dates={ev.event_id: "2026-12-10"})

            quotes = {
                "CSI300": {"key": "CSI300", "label": "沪深300", "price": 4500.0, "change_pct": -1.4, "unit": "点", "as_of": "2026-12-11T11:00:00+08:00"},
                "ETF_159997.SZ": {"key": "ETF_159997.SZ", "label": "电子ETF (159997.SZ)", "price": 1.528, "change_pct": -4.07, "unit": "元", "as_of": "2026-12-11T11:00:00+08:00", "open": 1.57, "high": 1.58, "low": 1.52},
                "STK_601138.SH": {"key": "STK_601138.SH", "label": "工业富联 (601138.SH)", "price": 35.89, "change_pct": -4.37, "unit": "元", "as_of": "2026-12-11T11:00:00+08:00", "open": 36.0, "high": 36.23, "low": 35.60},
            }
            history = {
                "CSI300": [
                    {"d": "2026-12-08", "o": 4580.0, "h": 4590.0, "l": 4550.0, "c": 4560.0},
                    {"d": "2026-12-09", "o": 4560.0, "h": 4570.0, "l": 4530.0, "c": 4550.0},
                    {"d": "2026-12-10", "o": 4555.0, "h": 4575.0, "l": 4545.0, "c": 4564.0},
                    {"d": "2026-12-11", "o": 4540.0, "h": 4545.0, "l": 4490.0, "c": 4500.0},
                ],
                "ETF_159997.SZ": [
                    {"d": "2026-12-08", "o": 1.60, "h": 1.62, "l": 1.59, "c": 1.61},
                    {"d": "2026-12-09", "o": 1.61, "h": 1.62, "l": 1.58, "c": 1.60},
                    {"d": "2026-12-10", "o": 1.60, "h": 1.61, "l": 1.58, "c": 1.593},
                    {"d": "2026-12-11", "o": 1.57, "h": 1.58, "l": 1.52, "c": 1.528},
                ],
                "STK_601138.SH": [
                    {"d": "2026-12-09", "o": 38.0, "h": 38.3, "l": 37.0, "c": 37.28},
                    {"d": "2026-12-10", "o": 38.0, "h": 38.54, "l": 37.11, "c": 37.53},
                    {"d": "2026-12-11", "o": 36.0, "h": 36.23, "l": 35.60, "c": 35.89},
                ],
            }
            write_macro_quotes_snapshot(store, quotes, merge_existing=False)
            write_price_history_snapshot(store, history, live_quotes=quotes, merge_existing=False)

            snap = compute_market_sentiment([(ev, fact)], date_str="2026-12-10", window="rolling")
            report = build_market_impact_report(store=store, snapshot=snap)
            self.assertEqual(len(report["sector_alignment"]), 31)
            elec_align = next(r for r in report["sector_alignment"] if r["sector"] == "电子")
            self.assertEqual(elec_align["etf_change_1d_pct"], -4.07)
            self.assertEqual(elec_align["alignment_status"], "bear_confirm")

            pit = report["pit_impact_stats"]
            self.assertEqual(pit["pit_timestamp_field"], "L0.captured_at")
            self.assertEqual(pit["aligned_count"], 1)
            case = pit["verified_cases"][0]
            # Strictly aligned to 2026-12-11 (next trading bar after captured_at 2026-12-10T14:30), NOT published_at!
            self.assertEqual(case["t1_date"], "2026-12-11")
            self.assertLess(case["gap_pct"], 0.0)
            self.assertAlmostEqual(case["t1_close_pct"], -4.08, delta=0.1)
            self.assertTrue(case["hit"])
            self.assertIsNotNone(case["stock_bench"])
            self.assertEqual(case["stock_bench"]["code"], "601138.SH")

            # Verify dual-market cockpit homepage builds cleanly with embedded impact + contract strings intact
            dash_info = build_html_dashboard(store=store)
            self.assertEqual(dash_info["pit_aligned_count"], 1)
            html_txt = Path(dash_info["views_index"]).read_text(encoding="utf-8")
            stub_txt = Path(dash_info["views_dashboard"]).read_text(encoding="utf-8")
            self.assertLess(len(stub_txt), 1024)
            self.assertIn("./index.html", stub_txt)
            for required in (
                "clock-cn",
                "clock-us",
                "global-macro-section",
                "cn-macro-box",
                "us-macro-box",
                "shock-section",
                "pit-details",
                "captured_at",
                "./tracker.html",
                "./chains.html",
                "./index.html",
            ):
                self.assertIn(required, html_txt)
            self.assertNotIn("./prices.html", html_txt)
            self.assertNotIn("https://cdn.", html_txt)
            self.assertNotIn("__EVENT_RADAR_DATA__", html_txt)

            # Verify Markdown & Telegram digests annotate supply-chain + live ETF quotes cleanly
            md_tbl = render_sentiment_markdown_table(snap, quotes=quotes)
            self.assertIn("-4.07%", md_tbl)
            digest_md, _st = render_daily_digest(store, date_str="2026-12-10", window="full")
            self.assertIn("601138.SH", digest_md)
            tg_msgs, _tg_stats, _tg_kb = render_telegram_digest_html(store, date_str="2026-12-10", window="full")
            self.assertEqual(len(tg_msgs), 1)
            self.assertLessEqual(len(tg_msgs[0]), 3800)
            self.assertIn("601138.SH", tg_msgs[0])

            # Verify CLI & MCP impact_report integration
            self.assertEqual(cli_main(["impact-report", "--data-dir", str(data_dir), "--date", "2026-12-10", "--format", "json"]), 0)
            mcp = EventRadarMcpServer(data_dir=data_dir, state_dir=Path(tmp) / "state")
            mcp_res = mcp.handle_request({
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "impact_report", "arguments": {"date": "2026-12-10"}},
            })
            assert mcp_res is not None
            parsed_mcp = json.loads(mcp_res["result"]["content"][0]["text"])
            self.assertEqual(parsed_mcp["pit_impact_stats"]["aligned_count"], 1)


if __name__ == "__main__":
    unittest.main()
