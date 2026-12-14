"""Offline tests for the structured-fact framework, sources.d, active windows, dedupe, scorecard & digest panels."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from event_radar.config import SectorMap, WatchlistConfig
from event_radar.dedupe import filter_flash_near_duplicates
from event_radar.digest import render_daily_digest, render_telegram_digest_html
from event_radar.extractor import L1Extractor, LlmConfig, RuleFallbackExtractor
from event_radar.models import L0Event, L1Fact, L2ImpulseRecord, RawFeedItem
from event_radar.notifier import (
    evaluate_alert_gate,
    format_alert_message,
    format_alert_telegram_html,
)
from event_radar.scorecard import build_source_scorecard, format_scorecard_markdown
from event_radar.sources.base import (
    BaseSourceAdapter,
    SourceConfig,
    build_source_adapter,
    load_source_configs,
    outside_active_window,
)
from event_radar.sources.fact_builders import (
    build_block_trade,
    build_earnings_preannounce,
    build_futures_move,
    build_macro_release,
)
from event_radar.sources.structured import (
    STRUCT_MODEL_VERSION,
    StructuredFact,
    build_structured_l1,
    fact_kind_from_url,
    fact_url,
    struct_panel_for_kind,
)
from event_radar.storage import JsonlArchiveStore

UTC8 = timezone(timedelta(hours=8))


def _mk_l0(src: str, url: str, title: str, snippet: str, cap: str) -> L0Event:
    return RawFeedItem(
        source=src,
        url=url,
        title=title,
        snippet=snippet,
        published_at=cap,
    ).to_l0_event(captured_at=cap)


class TestStructuredFramework(unittest.TestCase):
    def test_canonical_url_dedupe_across_providers(self) -> None:
        trades = [{"price": 1350.0, "amount": 150_000_000.0}]
        f_primary = build_block_trade(
            source="sse:block_trade",
            code="600519.SH",
            name="贵州茅台",
            trade_date="2026-12-10",
            trades=trades,
            close_price=1500.0,
        )
        f_backfill = build_block_trade(
            source="tushare:block_trade",
            code="600519",
            name="贵州茅台",
            trade_date="2026-12-10",
            trades=trades,
            close_price=1500.0,
        )
        assert f_primary is not None and f_backfill is not None
        r1 = f_primary.to_raw_item()
        r2 = f_backfill.to_raw_item()
        self.assertEqual(r1.url, r2.url)
        self.assertEqual(fact_kind_from_url(r1.url), "block_trade")
        self.assertEqual(struct_panel_for_kind("block_trade"), "股东与资本动作")
        self.assertEqual(struct_panel_for_kind("futures_move"), "商品期货")
        self.assertEqual(struct_panel_for_kind("unknown_kind"), "其他结构化")

        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(Path(tmp))
            ev1 = r1.to_l0_event(captured_at="2026-12-10T16:30:00+08:00")
            ev2 = r2.to_l0_event(captured_at="2026-12-10T17:05:00+08:00")
            written, skipped = store.append_l0([ev1, ev2])
            self.assertEqual(len(written), 1)
            self.assertEqual(skipped, 1)
            self.assertEqual(written[0].source, "sse:block_trade")

    def test_builder_thresholds(self) -> None:
        # Below threshold -> None
        self.assertIsNone(
            build_block_trade(
                source="sse:block_trade",
                code="600519.SH",
                name="贵州茅台",
                trade_date="2026-12-10",
                trades=[{"price": 1490.0, "amount": 10_000_000.0}],  # 0.1亿 < 0.5亿 default
                close_price=1500.0,
            )
        )
        self.assertIsNone(
            build_futures_move(
                source="shfe:daily",
                exchange="SHFE",
                product="CU",
                product_name="沪铜",
                contract="cu2702",
                trade_date="2026-12-10",
                close=78000,
                pct_chg=1.2,
                min_abs_pct=3.0,
            )
        )
        fut = build_futures_move(
            source="shfe:daily",
            exchange="SHFE",
            product="CU",
            product_name="沪铜",
            contract="cu2702",
            trade_date="2026-12-10",
            close=80500,
            pct_chg=3.8,
            min_abs_pct=3.0,
            sectors=["有色金属"],
        )
        assert fut is not None
        self.assertIn("SHFE:CU:2026-12-10", fut.fact_key)

        macro = build_macro_release(
            source="bls:cpi",
            indicator_id="us_cpi_yoy",
            indicator_name="美国CPI同比",
            country="US",
            period="2026-11",
            actual=3.2,
            consensus=2.8,
            previous=2.9,
            unit="%",
            surprise_threshold=0.2,
            release_time="2026-12-10 21:30:00",
        )
        assert macro is not None
        self.assertTrue(macro.is_unexpected)
        self.assertEqual(macro.event_type, "policy_macro")

        pre_neg = build_earnings_preannounce(
            source="cninfo:pre",
            code="300308.SZ",
            name="中际旭创",
            ann_date="2026-12-10",
            period="2026Q4",
            pre_type="首亏",
            change_min_pct=-120.0,
            change_max_pct=-100.0,
        )
        assert pre_neg is not None
        self.assertEqual(pre_neg.event_type, "risk_negative")

    def test_extractor_short_circuit_struct_v1(self) -> None:
        fact_obj = StructuredFact(
            source="sse:block_trade",
            fact_kind="block_trade",
            fact_key="600519.SH:2026-12-10",
            title="贵州茅台大宗交易 1.50亿",
            snippet="折价6.5%",
            event_type="capital_action",
            published_at="2026-12-10 16:30:00",
            stock_codes=["600519.SH"],
            entities=["贵州茅台"],
            key_numbers=["1.50亿元", "-6.5%"],
            fact_polarity="negative",
        )
        raw = fact_obj.to_raw_item()
        ev = raw.to_l0_event(captured_at="2026-12-10T16:31:00+08:00")
        # Even if LLM config pretends to be enabled, structured_l1 must never invoke HTTP LLM
        fake_llm = LlmConfig(api_key="dummy", base_url="http://127.0.0.1:9/v1", model="dummy")
        extractor = L1Extractor(llm_config=fake_llm, fallback=RuleFallbackExtractor(sector_map=SectorMap.load()))
        l1 = extractor.extract_one(ev, metadata=raw.metadata)
        self.assertEqual(l1.model_version, STRUCT_MODEL_VERSION)
        self.assertEqual(l1.event_type, "capital_action")
        self.assertEqual(l1.a_share_link_level, "direct_company")
        self.assertIn("600519.SH", l1.linked_targets)
        self.assertIn("食品饮料", l1.sectors)
        self.assertFalse(l1.is_noise)

    def test_notifier_struct_gate_and_formatting(self) -> None:
        sector_map = SectorMap.load()
        bt = build_block_trade(
            source="sse:block_trade",
            code="600519.SH",
            name="贵州茅台",
            trade_date="2026-12-10",
            trades=[{"price": 1350.0, "amount": 150_000_000.0}],
            close_price=1500.0,
        )
        assert bt is not None
        raw = bt.to_raw_item()
        ev = raw.to_l0_event(captured_at="2026-12-10T16:31:00+08:00")
        l1 = build_structured_l1(ev, raw.metadata["structured_l1"], sector_map=sector_map)

        dec_no_wl = evaluate_alert_gate(ev, l1, watchlist=WatchlistConfig())
        self.assertFalse(dec_no_wl.should_notify)

        wl = WatchlistConfig(codes={"600519.SH"}, names=set())
        dec_wl = evaluate_alert_gate(ev, l1, watchlist=wl)
        self.assertTrue(dec_wl.should_notify)
        self.assertEqual(dec_wl.reason, "watchlist_struct")
        self.assertIn("自选数据异动", format_alert_message(ev, l1, dec_wl))
        tg_text, _ = format_alert_telegram_html(ev, l1, dec_wl)
        self.assertIn("自选数据异动", tg_text)

        macro = build_macro_release(
            source="bls:cpi",
            indicator_id="us_cpi_yoy",
            indicator_name="美国CPI同比",
            country="US",
            period="2026-11",
            actual=3.2,
            consensus=2.8,
            previous=2.9,
            unit="%",
            surprise_threshold=0.2,
            release_time="2026-12-10 21:30:00",
        )
        assert macro is not None
        m_raw = macro.to_raw_item()
        m_ev = m_raw.to_l0_event(captured_at="2026-12-10T21:30:00+08:00")
        m_l1 = build_structured_l1(m_ev, m_raw.metadata["structured_l1"], sector_map=sector_map)
        dec_macro = evaluate_alert_gate(m_ev, m_l1, watchlist=WatchlistConfig())
        self.assertTrue(dec_macro.should_notify)
        self.assertEqual(dec_macro.reason, "macro_surprise")
        self.assertIn("宏观预期差", format_alert_message(m_ev, m_l1, dec_macro))

    def test_sources_d_fragments_and_active_windows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main_toml = root / "sources.toml"
            main_toml.write_text(
                '[[sources]]\nid = "s:one"\ntype = "rss"\nenabled = true\nurl = "https://example.com/a"\n',
                encoding="utf-8",
            )
            frag_dir = root / "sources.d"
            frag_dir.mkdir()
            (frag_dir / "extra.toml").write_text(
                '[[sources]]\nid = "s:one"\ntype = "rss"\nenabled = true\nurl = "https://example.com/dup"\n\n'
                '[[sources]]\nid = "s:two"\ntype = "custom"\nenabled = true\n'
                'adapter = "rss:RssSourceAdapter"\nactive_hours_utc8 = [16, 17]\nactive_weekdays = [1, 2, 3, 4, 5]\n',
                encoding="utf-8",
            )
            cfgs = load_source_configs(main_toml)
            self.assertEqual([c.id for c in cfgs], ["s:one", "s:two"])
            self.assertEqual(cfgs[0].url, "https://example.com/a")
            self.assertEqual(cfgs[1].url, "")
            adapter = build_source_adapter(cfgs[1])
            self.assertIsInstance(adapter, BaseSourceAdapter)

            thu_16 = datetime(2026, 12, 10, 16, 30, tzinfo=UTC8)
            thu_10 = datetime(2026, 12, 10, 10, 30, tzinfo=UTC8)
            sat_16 = datetime(2026, 12, 12, 16, 30, tzinfo=UTC8)
            self.assertEqual(outside_active_window(cfgs[1], now_dt=thu_16), "")
            self.assertTrue(bool(outside_active_window(cfgs[1], now_dt=thu_10)))
            self.assertTrue(bool(outside_active_window(cfgs[1], now_dt=sat_16)))

    def test_flash_cross_source_near_dedupe(self) -> None:
        e1 = _mk_l0(
            "flash:cls",
            "https://cls.cn/1",
            "土耳其央行维持基准回购利率在36.00%不变",
            "财联社12月10日电，土耳其央行维持基准回购利率在36.00%不变。",
            "2026-12-10T19:00:00+08:00",
        )
        e2 = _mk_l0(
            "flash:sina",
            "https://sina.com.cn/2",
            "土耳其央行维持基准回购利率在36.00%不变",
            "土耳其央行维持基准回购利率在36.00%不变。",
            "2026-12-10T19:02:00+08:00",
        )
        e3 = _mk_l0(
            "flash:eastmoney",
            "https://eastmoney.com/3",
            "土耳其央行维持基准回购利率在35.00%不变",
            "土耳其央行维持基准回购利率在35.00%不变。",
            "2026-12-10T19:05:00+08:00",
        )
        e4 = _mk_l0(
            "flash:cls",
            "https://cls.cn/4",
            "土耳其央行维持基准回购利率在36.00%不变",
            "财联社12月10日电，土耳其央行维持基准回购利率在36.00%不变。",
            "2026-12-10T19:10:00+08:00",
        )
        e5 = _mk_l0(
            "rss:reuters",
            "https://reuters.com/5",
            "土耳其央行维持基准回购利率在36.00%不变",
            "土耳其央行维持基准回购利率在36.00%不变。",
            "2026-12-10T19:03:00+08:00",
        )
        kept, dropped = filter_flash_near_duplicates([e1, e2, e3, e4, e5])
        self.assertEqual(len(dropped), 1)
        self.assertEqual(dropped[0][0].source, "flash:sina")
        self.assertEqual(len(kept), 4)

    def test_scorecard_and_digest_struct_panel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(Path(tmp))
            fut = build_futures_move(
                source="shfe:daily",
                exchange="SHFE",
                product="CU",
                product_name="沪铜",
                contract="cu2702",
                trade_date="2026-12-10",
                close=80500,
                pct_chg=4.2,
                min_abs_pct=3.0,
                sectors=["有色金属"],
            )
            assert fut is not None
            raw = fut.to_raw_item()
            ev_struct = raw.to_l0_event(captured_at="2026-12-10T16:00:00+08:00")
            l1_struct = build_structured_l1(ev_struct, raw.metadata["structured_l1"], sector_map=SectorMap.load())

            ev_news = _mk_l0(
                "flash:cls",
                "https://cls.cn/news-1",
                "中际旭创签订800G光模块大单",
                "金额超10亿元",
                "2026-12-10T14:01:00+08:00",
            )
            l1_news = L1Fact(
                event_id=ev_news.event_id,
                extracted_at="2026-12-10T14:02:00+08:00",
                model_version="rule-fallback-v2",
                schema_version="l1.v2",
                is_noise=False,
                event_type="major_order",
                is_unexpected=True,
                origin_market="A_share",
                entities=["中际旭创"],
                a_share_link_level="direct_company",
                linked_targets=["300308.SZ", "通信"],
                key_numbers=["10亿元"],
                fact_summary="中际旭创签订10亿元800G光模块订单",
                sectors=["通信"],
                tags=["光模块"],
                fact_polarity="positive",
                confirmation_level="official",
                impact_scope="company",
            )
            l2 = L2ImpulseRecord(
                event_id=ev_news.event_id,
                captured_at=ev_news.captured_at,
                target_raw="通信",
                sector="通信",
                target_symbol="515880.SH",
                t1_date="2026-12-11",
                t3_date="2026-12-15",
                t5_date=None,
                horizon_days=3,
                next_open_gap_pct=2.1,
                open_to_close_t1_pct=0.8,
                max_impulse_3d_pct=3.5,
                close_t3_pct=2.4,
                max_impulse_5d_pct=None,
                close_t5_pct=None,
                labeled_at="2026-12-16T18:00:00+08:00",
            )
            store.append_l0([ev_struct, ev_news])
            store.append_l1(
                [l1_struct, l1_news],
                event_dates={ev_struct.event_id: "2026-12-10", ev_news.event_id: "2026-12-10"},
            )
            store.append_l2([l2])

            report = build_source_scorecard(store, days=7, date_to="2026-12-10")
            self.assertEqual(report["total_l0"], 2)
            by_src = {r["source"]: r for r in report["rows"]}
            self.assertEqual(by_src["shfe:daily"]["struct_pct"], 100.0)
            self.assertEqual(by_src["flash:cls"]["hit_rate_pct"], 100.0)
            md_card = format_scorecard_markdown(report)
            self.assertIn("shfe:daily", md_card)

            md, stats = render_daily_digest(store, date_str="2026-12-10", window="full")
            self.assertEqual(stats["structured"], 1)
            self.assertEqual(stats["high_signal"], 1)
            self.assertIn("## 0. 结构化数据信号", md)
            self.assertIn("### 商品期货（1）", md)
            pages, _, _ = render_telegram_digest_html(store, date_str="2026-12-10", window="full")
            self.assertTrue(any("结构化数据信号" in p for p in pages))

            self.assertIn("er_fact=macro_release", fact_url("macro_release", "US:CPI"))
            self.assertIsInstance(SourceConfig(id="x", type="rss"), SourceConfig)


if __name__ == "__main__":
    unittest.main()
