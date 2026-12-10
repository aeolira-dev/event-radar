"""Offline unit tests for provenance tiers, chronological sorting, OHLC history parsers, and Full-Item Price Wall."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from event_radar.models import L0Event, L1Fact
from event_radar.price_wall import build_price_wall, load_price_wall_rules
from event_radar.provenance import (
    TIER1_OFFICIAL,
    TIER2_WIRE,
    TIER3_AGGREGATOR,
    classify_source_tier,
    compute_publish_lag_minutes,
    extract_origin_publisher,
    is_non_financial_local_incident,
)
from event_radar.quotes import (
    _SINA_CORE_SPECS,
    _YAHOO_HISTORY_SPECS,
    load_price_history_snapshot,
    merge_live_quotes_into_history,
    parse_sina_cn_kline,
    parse_sina_fx_kline,
    parse_sina_global_futures_kline,
    parse_sina_inner_futures_kline,
    parse_sina_us_kline,
    parse_yahoo_chart_kline,
    write_macro_quotes_snapshot,
    write_price_history_snapshot,
)
from event_radar.sentiment import compute_market_sentiment
from event_radar.sources.rss import RssSourceAdapter, _extract_official_stub_excerpt
from event_radar.storage import JsonlArchiveStore


class ProvenanceAndRssTests(unittest.TestCase):
    def test_source_tier_classification_and_origin_publisher(self) -> None:
        self.assertEqual(classify_source_tier("rss:fed_monetary"), TIER1_OFFICIAL)
        self.assertEqual(classify_source_tier("rss:boe_news"), TIER1_OFFICIAL)
        self.assertEqual(classify_source_tier("gov_cn:policy"), TIER1_OFFICIAL)
        self.assertEqual(classify_source_tier("cninfo:cninfo_ann"), TIER1_OFFICIAL)

        self.assertEqual(classify_source_tier("flash:cls_telegraph"), TIER2_WIRE)
        self.assertEqual(classify_source_tier("rss:wsj_markets"), TIER2_WIRE)
        self.assertEqual(classify_source_tier("rss:ft_markets"), TIER2_WIRE)

        self.assertEqual(classify_source_tier("rss:gnews_global_macro"), TIER3_AGGREGATOR)
        self.assertEqual(
            extract_origin_publisher("rss:gnews_global_macro", "Oil rallies on supply cut - Reuters"),
            "Reuters",
        )
        self.assertEqual(extract_origin_publisher("rss:fed_monetary", "FOMC statement - Fed"), "")

    def test_publish_lag_and_non_financial_incident_detection(self) -> None:
        self.assertEqual(
            compute_publish_lag_minutes("2026-12-09T10:00:00+08:00", "2026-12-09T12:25:00+08:00"),
            145,
        )
        self.assertEqual(
            compute_publish_lag_minutes("2026-12-10T00:00:00+08:00", "2026-12-09T20:00:00+08:00"),
            0,
        )
        self.assertTrue(
            is_non_financial_local_incident("巴基斯坦发生武装分子袭击检查站并绑架警察事件")
        )
        self.assertTrue(
            is_non_financial_local_incident("日本国税厅主网站遭攻击导致电子报税服务下线")
        )
        # Must NEVER dampen real financial/commodity/central bank catalysts
        self.assertFalse(
            is_non_financial_local_incident("美联储宣布维持联邦基金利率目标区间不变，美债收益率走低")
        )
        self.assertFalse(
            is_non_financial_local_incident("中东油轮遇袭引发布伦特原油大涨 4%")
        )

    def test_fed_article_scoping_ignores_navbar(self) -> None:
        html_doc = """
        <html><body>
          <nav><p>Review of Monetary Policy Strategy, Tools, and Communications</p></nav>
          <div id="article">
            <p>The Federal Reserve decided to lower the target range for the federal funds rate by 25 basis points to 4.25 percent.</p>
          </div>
        </body></html>
        """
        excerpt = _extract_official_stub_excerpt(html_doc)
        self.assertIn("lower the target range", excerpt)
        self.assertNotIn("Review of Monetary Policy Strategy", excerpt)

    def test_sentiment_prefers_tier1_preserves_earliest_published_and_dampens_local_incident(self) -> None:
        t1_ev = L0Event(
            event_id="ev_t1",
            source="rss:fed_monetary",
            url="https://www.federalreserve.gov/newsevents/pressreleases/monetary20261209a.htm",
            title="Federal Reserve issues FOMC statement",
            snippet="Federal Reserve cuts target range by 25 bps.",
            published_at="2026-12-09T03:00:00+08:00",
            captured_at="2026-12-09T03:15:00+08:00",
            content_sha256="sha_t1",
            lang="en",
        )
        t3_dup = L0Event(
            event_id="ev_t3",
            source="rss:gnews_global_macro",
            url="https://news.google.com/articles/fomc-repost",
            title="Federal Reserve issues FOMC statement - Reuters",
            snippet="Federal Reserve cuts target range by 25 bps.",
            published_at="2026-12-09T02:58:00+08:00",
            captured_at="2026-12-09T05:30:00+08:00",
            content_sha256="sha_t3",
            lang="en",
        )
        local_ev = L0Event(
            event_id="ev_local",
            source="flash:eastmoney_global",
            url="https://finance.eastmoney.com/a/local1.html",
            title="某国警察检查站遇袭发生绑架事件",
            snippet="当地警方通报称武装分子袭击检查站并绑架警察。",
            published_at="2026-12-09T09:00:00+08:00",
            captured_at="2026-12-09T09:05:00+08:00",
            content_sha256="sha_local",
            lang="zh",
        )
        f_t1 = L1Fact(
            event_id="ev_t1",
            extracted_at="2026-12-09T03:15:05+08:00",
            model_version="rule-fallback-v2",
            schema_version="l1.v2",
            event_type="policy_macro",
            fact_polarity="positive",
            confirmation_level="official",
            is_unexpected=True,
            a_share_link_level="theme_only",
            impact_scope="macro",
            origin_market="Global_macro",
            entities=["Federal Reserve"],
            linked_targets=[],
            fact_summary="美联储 FOMC 宣布降息 25 个基点",
            key_numbers=["25bps"],
            sectors=["宏观与全市场"],
            is_noise=False,
        )
        f_t3 = L1Fact(
            event_id="ev_t3",
            extracted_at="2026-12-09T05:30:05+08:00",
            model_version="rule-fallback-v2",
            schema_version="l1.v2",
            event_type="policy_macro",
            fact_polarity="positive",
            confirmation_level="official",
            is_unexpected=True,
            a_share_link_level="theme_only",
            impact_scope="macro",
            origin_market="Global_macro",
            entities=["Federal Reserve"],
            linked_targets=[],
            fact_summary="美联储 FOMC 宣布降息 25 个基点",
            key_numbers=["25bps"],
            sectors=["宏观与全市场"],
            is_noise=False,
        )
        f_local = L1Fact(
            event_id="ev_local",
            extracted_at="2026-12-09T09:05:05+08:00",
            model_version="rule-fallback-v2",
            schema_version="l1.v2",
            event_type="risk_negative",
            fact_polarity="negative",
            confirmation_level="official",
            is_unexpected=True,
            a_share_link_level="indirect_sector",
            impact_scope="macro",
            origin_market="Global_macro",
            entities=[],
            linked_targets=[],
            key_numbers=[],
            fact_summary="武装分子袭击检查站并绑架警察",
            sectors=["宏观与全市场"],
            is_noise=False,
        )

        snap = compute_market_sentiment(
            pairs=[(t3_dup, f_t3), (t1_ev, f_t1), (local_ev, f_local)],
            date_str="2026-12-09",
            window="rolling",
        )
        macro_row = next(s for s in snap.sectors if s.sector == "宏观与全市场")
        self.assertEqual(len(macro_row.events), 2)
        fomc_c = next(c for c in macro_row.events if "美联储" in c.summary)
        local_c = next(c for c in macro_row.events if "绑架警察" in c.summary)
        # Tier-1 official wins over tier-3 aggregator, preserves earliest published_at (02:58) & captured_at (03:15)
        self.assertEqual(fomc_c.source, "rss:fed_monetary")
        self.assertEqual(fomc_c.source_tier, TIER1_OFFICIAL)
        self.assertEqual(fomc_c.published_at, "2026-12-09T02:58:00+08:00")
        self.assertEqual(fomc_c.captured_at, "2026-12-09T03:15:00+08:00")
        self.assertEqual(fomc_c.publish_lag_min, 17)
        # Central bank decision strictly outweighs dampened local non-financial security incident
        self.assertGreater(fomc_c.bull_delta, local_c.bear_delta * 2.0)

    def test_rss_max_age_hours_filters_stale_items(self) -> None:
        from event_radar.models import RawFeedItem, now_utc8_iso
        from event_radar.sources.base import SourceConfig

        adapter = RssSourceAdapter(
            SourceConfig(
                id="rss:gnews_test",
                type="rss",
                enabled=True,
                url="https://example.com/rss",
                extra={"max_age_hours": 24.0},
            )
        )
        fresh = RawFeedItem(
            source="rss:gnews_test",
            url="https://example.com/1",
            title="Fresh headline",
            snippet="Fresh",
            published_at=now_utc8_iso(),
        )
        stale = RawFeedItem(
            source="rss:gnews_test",
            url="https://example.com/2",
            title="Old headline",
            snippet="Old",
            published_at="2026-12-01T10:00:00+08:00",
        )
        kept = adapter._filter_max_age_hours([fresh, stale])
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].title, "Fresh headline")


class HistoricalOhlcAndPriceWallTests(unittest.TestCase):
    def test_all_six_daily_ohlc_parsers(self) -> None:
        hf_raw = '/*<script></script>*/\nvar _k=([{"date":"2026-12-08","open":"70.1","high":"71.5","low":"69.8","close":"71.2"},{"date":"2026-12-09","open":"71.2","high":"72.4","low":"70.9","close":"72.0"}]);'
        hf = parse_sina_global_futures_kline(hf_raw)
        self.assertEqual(len(hf), 2)
        self.assertEqual(hf[-1]["c"], 72.0)

        nf_raw = 'var _k=([{"d":"2026-12-09","o":"7400","h":"7520","l":"7380","c":"7490","v":"1234"}]);'
        nf = parse_sina_inner_futures_kline(nf_raw)
        self.assertEqual(nf[0]["d"], "2026-12-09")
        self.assertEqual(nf[0]["h"], 7520.0)

        us_raw = 'var _k=([{"d":"2026-12-09","o":"135.2","h":"138.9","l":"134.5","c":"138.1","v":"50000"}]);'
        us = parse_sina_us_kline(us_raw)
        self.assertEqual(us[0]["c"], 138.1)

        # Sina Forex format: date, open, low, high, close
        fx_raw = 'var _k=("2026-12-08,104.20,103.90,104.80,104.50|2026-12-09,104.7323,104.5516,105.2441,104.5666");'
        fx = parse_sina_fx_kline(fx_raw)
        self.assertEqual(len(fx), 2)
        self.assertAlmostEqual(fx[-1]["l"], 104.5516, places=2)
        self.assertAlmostEqual(fx[-1]["h"], 105.2441, places=2)
        self.assertLessEqual(fx[-1]["l"], fx[-1]["c"])
        self.assertGreaterEqual(fx[-1]["h"], fx[-1]["c"])

        cn_raw = 'var _k=([{"day":"2026-12-09","open":"3950.1","high":"3985.2","low":"3940.0","close":"3978.4","volume":"100"}]);'
        cn = parse_sina_cn_kline(cn_raw)
        self.assertEqual(cn[0]["c"], 3978.4)

        yf_payload = {
            "chart": {
                "result": [
                    {
                        "timestamp": [1765204200, 1765290600],
                        "indicators": {
                            "quote": [
                                {
                                    "open": [4.20, 4.25],
                                    "high": [4.28, 4.31],
                                    "low": [4.18, 4.22],
                                    "close": [4.24, 4.29],
                                }
                            ]
                        },
                    }
                ]
            }
        }
        yf = parse_yahoo_chart_kline(yf_payload)
        self.assertEqual(len(yf), 2)
        self.assertEqual(yf[-1]["c"], 4.29)

    def test_merge_live_quote_into_history_tip(self) -> None:
        hist = {
            "BRENT": [
                {"d": "2026-12-08", "o": 70.0, "h": 71.0, "l": 69.5, "c": 70.5},
                {"d": "2026-12-09", "o": 70.5, "h": 71.5, "l": 70.2, "c": 71.0},
            ]
        }
        live = {
            "BRENT": {"price": 73.2, "as_of": "2026-12-10T09:15:00+08:00"},
        }
        merged = merge_live_quotes_into_history(hist, live)
        self.assertEqual(len(merged["BRENT"]), 3)
        self.assertEqual(merged["BRENT"][-1]["d"], "2026-12-10")
        self.assertEqual(merged["BRENT"][-1]["c"], 73.2)

    def test_price_wall_catalog_integrity(self) -> None:
        cfg = load_price_wall_rules()
        cats = {c["id"] for c in cfg.get("categories", [])}
        items = cfg.get("items", [])
        self.assertGreaterEqual(len(cats), 6)
        self.assertGreaterEqual(len(items), 35)

        known_quote_keys = {spec[0] for spec in _SINA_CORE_SPECS} | set(_YAHOO_HISTORY_SPECS.keys())
        seen_ids: set[str] = set()
        for it in items:
            iid = it["id"]
            self.assertNotIn(iid, seen_ids, f"Duplicate item id: {iid}")
            seen_ids.add(iid)
            self.assertIn(it["category_id"], cats)
            self.assertIn(it["quote_key"], known_quote_keys, f"Unknown quote_key {it['quote_key']} on {iid}")
            self.assertTrue(it.get("intro"))
            self.assertTrue(it.get("pricing_drivers"))
            self.assertTrue(it.get("keywords"))

        # Validate all related_items point to valid item IDs
        for it in items:
            for rid in it.get("related_items", []):
                self.assertIn(rid, seen_ids, f"Broken related_items ref {rid} in {it['id']}")

    def test_build_price_wall_end_to_end_and_empty_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(data_dir=Path(tmp))
            # 1. Graceful build on empty archive (no L0/L1, no quotes, no history)
            empty_info = build_price_wall(store=store)
            self.assertGreaterEqual(empty_info["items_count"], 35)
            self.assertTrue((Path(tmp) / "docs" / "prices.html").is_file())
            self.assertTrue((Path(tmp) / "docs" / "prices" / "brent.html").is_file())

            # Create a stale HTML file to confirm automatic pruning
            stale_file = Path(tmp) / "docs" / "prices" / "retired_item.html"
            stale_file.write_text("<html>stale</html>", encoding="utf-8")

            # 2. Populated build with live quotes, 30-day history, and matched L0/L1 event
            write_macro_quotes_snapshot(
                store=store,
                quotes={
                    "BRENT": {
                        "key": "BRENT",
                        "label": "布伦特原油",
                        "price": 75.5,
                        "change_pct": 2.15,
                        "unit": "美元/桶",
                        "as_of": "2026-12-09T14:00:00+08:00",
                    },
                    "NVDA": {
                        "key": "NVDA",
                        "label": "NVIDIA (NVDA)",
                        "price": 142.3,
                        "change_pct": 1.45,
                        "unit": "美元",
                        "as_of": "2026-12-09T14:00:00+08:00",
                    },
                },
            )
            sample_bars = [
                {"d": f"2026-11-{d:02d}", "o": 70.0 + d * 0.2, "h": 71.0 + d * 0.2, "l": 69.0 + d * 0.2, "c": 70.5 + d * 0.2}
                for d in range(1, 25)
            ]
            write_price_history_snapshot(
                store=store,
                history_map={"BRENT": sample_bars},
                live_quotes={"BRENT": {"price": 75.5, "as_of": "2026-12-09T14:00:00+08:00"}},
            )
            loaded_hist = load_price_history_snapshot(store)
            self.assertEqual(loaded_hist["BRENT"][-1]["c"], 75.5)

            ev = L0Event(
                event_id="ev_oil_1",
                source="rss:eia_press",
                url="https://www.eia.gov/pressreleases/releases/2026/oil.php",
                title="OPEC+ extends voluntary crude oil output cuts",
                snippet="Brent crude jumps above 75 USD/bbl after OPEC+ decision.",
                published_at="2026-12-09T11:00:00+08:00",
                captured_at="2026-12-09T11:10:00+08:00",
                content_sha256="a" * 64,
                lang="en",
            )
            fact = L1Fact(
                event_id="ev_oil_1",
                extracted_at="2026-12-09T11:10:05+08:00",
                model_version="rule-fallback-v2",
                schema_version="l1.v2",
                event_type="industry_supply",
                fact_polarity="positive",
                confirmation_level="official",
                is_unexpected=True,
                a_share_link_level="core_supply_chain",
                impact_scope="industry",
                origin_market="Global_macro",
                entities=["OPEC+"],
                linked_targets=["石油石化"],
                fact_summary="OPEC+ 延长自愿减产协议，布伦特原油突破 75 美元/桶",
                key_numbers=["75美元/桶"],
                sectors=["石油石化"],
                is_noise=False,
            )
            store.append_l0([ev])
            store.append_l1([fact], event_dates={"ev_oil_1": "2026-12-09"})

            info = build_price_wall(store=store)
            self.assertFalse(stale_file.exists())
            self.assertGreaterEqual(info["live_quotes_count"], 2)
            self.assertGreaterEqual(info["history_series_count"], 1)

            wall_html = (Path(tmp) / "docs" / "prices.html").read_text(encoding="utf-8")
            self.assertIn("全物品价格墙", wall_html)
            self.assertIn('"id":"brent"', wall_html)
            self.assertIn("./prices/${encodeURIComponent(it.id)}.html", wall_html)
            self.assertNotIn("https://cdn.", wall_html)

            brent_html = (Path(tmp) / "docs" / "prices" / "brent.html").read_text(encoding="utf-8")
            self.assertIn("OPEC+ 延长自愿减产协议", brent_html)
            self.assertIn("历史价格走势与事件催化叠加图", brent_html)
            self.assertIn("tier1_official", brent_html)
            self.assertIn("加油站", brent_html)
            # Ensure JSON payload inside detail page parses cleanly
            marker = "const DETAIL = "
            start = brent_html.index(marker) + len(marker)
            end = brent_html.index(";\n    const ITEM =", start)
            parsed = json.loads(brent_html[start:end])
            self.assertEqual(parsed["item"]["id"], "brent")
            self.assertEqual(parsed["item"]["analytics"]["price"], 75.5)
            self.assertEqual(parsed["item"]["events_count"], 1)

            # Verify Everyday Products three-layer pages are built & survive stale pruning
            self.assertGreaterEqual(info["products_count"], 6)
            for pid in ("ai_pricing", "smartphone", "beef", "pork", "gasoline_mobility", "gold_jewelry"):
                p_html_path = Path(tmp) / "docs" / "prices" / f"{pid}.html"
                self.assertTrue(p_html_path.is_file(), f"Missing everyday product page {pid}.html")
                p_html = p_html_path.read_text(encoding="utf-8")
                self.assertIn("一路往回找", p_html)
                self.assertNotIn("https://cdn.", p_html)

            ai_html = (Path(tmp) / "docs" / "prices" / "ai_pricing.html").read_text(encoding="utf-8")
            self.assertIn("DeepSeek", ai_html)
            self.assertIn("OpenAI", ai_html)
            self.assertIn("Google Gemini", ai_html)
            phone_html = (Path(tmp) / "docs" / "prices" / "smartphone.html").read_text(encoding="utf-8")
            self.assertIn("Apple iPhone", phone_html)
            self.assertIn("华为", phone_html)
            self.assertIn("小米", phone_html)
            beef_html = (Path(tmp) / "docs" / "prices" / "beef.html").read_text(encoding="utf-8")
            self.assertIn("牛腩", beef_html)
            self.assertIn("牛腱子", beef_html)
            self.assertIn("眼肉/西冷牛排", beef_html)
            self.assertIn("肥牛卷", beef_html)

    def test_everyday_products_catalog_cross_reference_integrity(self) -> None:
        from event_radar.path_tracker import (
            discover_tracker_rule_files,
            load_macro_map_rules,
            load_tracker_rules,
        )
        from event_radar.product_pages import discover_product_rule_files, load_product_rules

        pw_cfg = load_price_wall_rules()
        raw_item_ids = {str(it["id"]) for it in pw_cfg.get("items", [])}
        # Confirm 11 domestic livelihood futures are present
        for liv_id in ("lh_fut", "jd_fut", "c_fut", "m_fut", "y_fut", "p_fut", "sr_fut", "cf_fut", "ap_fut", "ru_fut", "rb_fut"):
            self.assertIn(liv_id, raw_item_ids)

        macro_ids = {str(n["id"]) for n in load_macro_map_rules().get("nodes", [])}
        chain_ids = {str(load_tracker_rules(p)["id"]) for p in discover_tracker_rule_files()}
        known_quote_keys = {spec[0] for spec in _SINA_CORE_SPECS} | set(_YAHOO_HISTORY_SPECS.keys())

        product_files = discover_product_rule_files()
        self.assertGreaterEqual(len(product_files), 6)
        seen_pids: set[str] = set()
        for pf in product_files:
            cfg = load_product_rules(pf)
            pid = str(cfg["id"])
            self.assertNotIn(pid, seen_pids)
            self.assertNotIn(pid, raw_item_ids, f"Product id {pid} collides with raw price_wall item")
            seen_pids.add(pid)
            self.assertTrue(str(cfg.get("price_range_label", "")).strip())
            self.assertTrue(str(cfg.get("honesty_note", "")).strip())
            for mn in cfg.get("linked_macro_nodes", []):
                self.assertIn(str(mn), macro_ids, f"Broken linked_macro_nodes {mn} in {pid}")
            variants = cfg.get("variants", [])
            self.assertGreaterEqual(len(variants), 3, f"Expected >=3 variants in {pid}")
            seen_vids: set[str] = set()
            for v in variants:
                vid = str(v["id"])
                self.assertNotIn(vid, seen_vids)
                seen_vids.add(vid)
                uqk = str(v.get("upstream_quote_key") or "")
                if uqk:
                    self.assertIn(uqk, known_quote_keys, f"Unknown upstream_quote_key {uqk} in {pid}/{vid}")
                sc_nodes = v.get("supply_chain", [])
                self.assertGreaterEqual(len(sc_nodes), 3, f"Expected >=3 supply_chain nodes in {pid}/{vid}")
                sc_ids = {str(n["id"]) for n in sc_nodes}
                for n in sc_nodes:
                    for uid in n.get("upstream_ids", []):
                        self.assertIn(str(uid), sc_ids, f"Broken upstream_id {uid} in {pid}/{vid}")
                    lpid = str(n.get("link_price_id") or "")
                    if lpid:
                        self.assertIn(lpid, raw_item_ids, f"Broken link_price_id {lpid} in {pid}/{vid}")
                    lcid = str(n.get("link_chain_id") or "")
                    if lcid:
                        self.assertIn(lcid, chain_ids, f"Broken link_chain_id {lcid} in {pid}/{vid}")


if __name__ == "__main__":
    unittest.main()
