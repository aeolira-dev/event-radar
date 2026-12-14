"""Offline unit tests for slimmed dual-cloud dashboard, incremental views, digest dedupe, and CN chart card."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

from event_radar.chart_card import render_sentiment_card_png
from event_radar.cli import run_collect_pipeline
from event_radar.dashboard import build_html_dashboard
from event_radar.digest import render_daily_digest, render_telegram_digest_html
from event_radar.models import L1Fact, RawFeedItem
from event_radar.sentiment import compute_market_sentiment
from event_radar.storage import JsonlArchiveStore
from event_radar.views import build_archive_views


class TestDashboardSlimViewsAndDigest(unittest.TestCase):
    def test_slim_dashboard_defaults_dual_clouds_and_redirect_stub(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            state_dir = Path(tmp) / "state"
            run_collect_pipeline(
                data_dir=data_dir,
                state_dir=state_dir,
                dry_run=True,
                offline_fixture=True,
            )
            store = JsonlArchiveStore(data_dir)
            info = build_html_dashboard(store=store)

            index_html = Path(info["pages_index"]).read_text(encoding="utf-8")
            stub_html = Path(info["pages_dashboard"]).read_text(encoding="utf-8")

            # Defaults: CN red-up/green-down + beginner plain-language mode
            self.assertIn('data-color="cn"', index_html)
            self.assertIn('data-mode="simple"', index_html)
            self.assertIn("hero-briefing", index_html)
            self.assertIn("treemap-stage", index_html)
            self.assertIn("wordcloud-stage", index_html)
            self.assertIn("struct-body", index_html)
            self.assertIn("color-toggle", index_html)
            self.assertIn("mode-toggle", index_html)
            self.assertNotIn("https://cdn.", index_html)

            # Redirect stub stays tiny (<1KB) and forwards to ./index.html
            self.assertLess(len(stub_html), 1024)
            self.assertIn("./index.html", stub_html)

            # Embedded JSON payload uses shared events_pool + briefing + clouds + structured
            m = re.search(r"const DATA = (\{.*?\});\n", index_html, re.S)
            self.assertIsNotNone(m)
            assert m is not None
            payload = json.loads(m.group(1).replace("<\\/", "</"))
            for key in ("pool", "briefing", "clouds", "structured", "dual_market", "glossary", "sector_plain"):
                self.assertIn(key, payload)
            self.assertGreater(len(payload["pool"]), 0)

    def test_incremental_daily_views_skip_unchanged_older_dates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            store = JsonlArchiveStore(data_dir)

            # Seed 4 distinct dates
            for d_idx, d_str in enumerate(("2026-12-09", "2026-12-10", "2026-12-11", "2026-12-12")):
                ev = RawFeedItem(
                    source="flash:cls",
                    url=f"https://example.com/day/{d_idx}",
                    title=f"电子芯片厂扩产公告 {d_str}",
                    snippet="新增晶圆代工产线投产",
                ).to_l0_event(captured_at=f"{d_str}T10:00:00+08:00")
                fact = L1Fact(
                    event_id=ev.event_id,
                    extracted_at=f"{d_str}T10:00:05+08:00",
                    model_version="rule-fallback-v2",
                    schema_version="l1.v2",
                    is_noise=False,
                    event_type="major_order",
                    is_unexpected=True,
                    origin_market="A_share",
                    entities=["中芯国际"],
                    a_share_link_level="core_supply_chain",
                    linked_targets=["电子"],
                    key_numbers=["10亿元"],
                    fact_summary=f"{d_str} 电子行业扩产落地",
                    sectors=["电子"],
                    tags=["扩产"],
                    fact_polarity="positive",
                    confirmation_level="official",
                    impact_scope="industry",
                )
                store.append_l0([ev])
                store.append_l1([fact], {ev.event_id: d_str})

            # First build writes all 4 daily files
            s1 = build_archive_views(store=store, incremental_days=2, rebuild_all=False)
            self.assertEqual(s1["daily_files"], 4)
            self.assertEqual(s1["daily_files_skipped"], 0)

            # Second incremental build skips the 2 older dates and only rewrites latest 2
            s2 = build_archive_views(store=store, incremental_days=2, rebuild_all=False)
            self.assertEqual(s2["daily_files"], 2)
            self.assertEqual(s2["daily_files_skipped"], 2)

            # rebuild_all=True forces all 4 dates to be regenerated
            s3 = build_archive_views(store=store, incremental_days=2, rebuild_all=True)
            self.assertEqual(s3["daily_files"], 4)
            self.assertEqual(s3["daily_files_skipped"], 0)

    def test_digest_plain_briefing_story_dedupe_and_cn_chart_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(Path(tmp) / "data_repo")
            pairs = []
            for i, (src, title) in enumerate(
                (
                    ("cninfo:announcements", "中芯国际公告签订80亿元晶圆供货重大合同"),
                    ("flash:cls", "财联社电：中芯国际签订80亿元重大晶圆代工供货合同"),
                    ("flash:eastmoney", "快讯：中芯国际签署80亿元晶圆供货协议，产线满载"),
                )
            ):
                ev = RawFeedItem(
                    source=src,
                    url=f"https://example.com/smic/{i}",
                    title=title,
                    snippet="中芯国际80亿元供货合同落地",
                    published_at=f"2026-12-12T09:{10 + i}:00+08:00",
                ).to_l0_event(captured_at=f"2026-12-12T09:{10 + i}:00+08:00")
                fact = L1Fact(
                    event_id=ev.event_id,
                    extracted_at=f"2026-12-12T09:{10 + i}:05+08:00",
                    model_version="deepseek-flash",
                    schema_version="l1.v2",
                    is_noise=False,
                    event_type="major_order",
                    is_unexpected=True,
                    origin_market="A_share",
                    entities=["中芯国际"],
                    a_share_link_level="direct_company",
                    linked_targets=["688981.SH", "电子"],
                    key_numbers=["80亿元"],
                    fact_summary="中芯国际签订80亿元重大晶圆供货合同",
                    sectors=["电子"],
                    tags=["晶圆代工", "大单落地"],
                    fact_polarity="positive",
                    confirmation_level="official" if i == 0 else "media_reported",
                    impact_scope="industry",
                )
                store.append_l0([ev])
                store.append_l1([fact], {ev.event_id: "2026-12-12"})
                pairs.append((ev, fact))

            md, stats = render_daily_digest(store, date_str="2026-12-12", window="full")
            self.assertIn("一眼看懂今日市场", md)
            self.assertIn("一句话总评", md)
            # 3 duplicate media stories collapse into 1 lead high_signal item tagged 🔥 3家报道
            self.assertEqual(stats["high_signal"], 1)
            self.assertIn("🔥 3家报道", md)

            tg_pages, tg_stats, _markup = render_telegram_digest_html(store, date_str="2026-12-12", window="full")
            self.assertEqual(len(tg_pages), 1)
            self.assertIn("一眼看懂今日市场", tg_pages[0])
            self.assertIn("🔥3家", tg_pages[0])
            self.assertEqual(tg_stats["high_signal"], 1)

            # Optional Pillow PNG rendering check (CN palette + plain summary banner + hot words)
            snap = compute_market_sentiment(pairs, date_str="2026-12-12", window="rolling")
            png_cn = render_sentiment_card_png(
                snap,
                color_scheme="cn",
                one_liner="今天A股整体偏暖风偏多，半导体芯片大单落地带动科技主线走强。",
                weather_label="A股：暖风偏多 ｜ 美股与全球：震荡观望",
                hot_words=["晶圆代工", "大单落地", "中芯国际"],
            )
            png_intl = render_sentiment_card_png(snap, color_scheme="intl")
            if png_cn is not None:
                self.assertTrue(png_cn.startswith(b"\x89PNG"))
                self.assertIsNotNone(png_intl)
                assert png_intl is not None
                self.assertTrue(png_intl.startswith(b"\x89PNG"))
                self.assertNotEqual(png_cn, png_intl)


if __name__ == "__main__":
    unittest.main()
