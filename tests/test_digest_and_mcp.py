"""Tests for Markdown digest rendering, JSON-RPC 2.0 STDIO MCP server, and offline CLI smoke."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path

from event_radar.cli import main as cli_main
from event_radar.cli import run_collect_pipeline
from event_radar.digest import render_daily_digest
from event_radar.mcp_server import run_mcp_stdio
from event_radar.storage import JsonlArchiveStore


class TestDigestMcpAndCli(unittest.TestCase):
    def test_offline_collect_digest_and_mcp_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            state_dir = Path(tmp) / "state"

            # 1. End-to-end offline collect cycle
            summary = run_collect_pipeline(
                data_dir=data_dir,
                state_dir=state_dir,
                dry_run=True,
                offline_fixture=True,
            )
            self.assertEqual(summary["l0_written"], 5)
            self.assertEqual(summary["l1_written"], 5)
            # Only NVIDIA (core_supply_chain) and SMIC (direct_company major_order) trigger impulse alerts;
            # GTA 6 (theme_only), morning wrap (noise), and non-watchlist risk_negative stay quiet!
            self.assertEqual(summary["notifications"]["triggered"], 2)

            # Second identical run must deduplicate 100% of L0 items
            summary2 = run_collect_pipeline(
                data_dir=data_dir,
                state_dir=state_dir,
                dry_run=True,
                offline_fixture=True,
            )
            self.assertEqual(summary2["l0_written"], 0)
            self.assertEqual(summary2["l0_dedup_skipped"], 5)

            # 2. Markdown daily digest rendering
            store = JsonlArchiveStore(data_dir=data_dir)
            md, stats = render_daily_digest(store=store)
            self.assertEqual(stats["total"], 5)
            self.assertEqual(stats["noise"], 1)
            self.assertIn("# Event Radar", md)
            self.assertIn("分行业多空催化温度", md)
            self.assertIn("突发高关联线索", md)
            self.assertIn("中芯国际", md)

            # 3. MCP JSON-RPC 2.0 STDIO roundtrip (initialize + tools/list + list_events + render_digest)
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "list_events", "arguments": {"sector": "AI算力"}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "render_digest", "arguments": {"window": "full"}},
                },
            ]
            in_buf = io.BytesIO(
                "".join(json.dumps(req, ensure_ascii=False) + "\n" for req in requests).encode("utf-8")
            )
            out_buf = io.BytesIO()
            run_mcp_stdio(data_dir=data_dir, state_dir=state_dir, in_stream=in_buf, out_stream=out_buf)

            responses = [
                json.loads(line)
                for line in out_buf.getvalue().decode("utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(responses), 4)  # notification returns nothing
            self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "event-radar")
            tool_names = [t["name"] for t in responses[1]["result"]["tools"]]
            self.assertIn("score_replay", tool_names)
            list_payload = json.loads(responses[2]["result"]["content"][0]["text"])
            self.assertEqual(list_payload["count"], 1)
            self.assertIn("NVIDIA", list_payload["events"][0]["l0"]["title"])
            self.assertIn("# Event Radar", responses[3]["result"]["content"][0]["text"])

    def test_telegram_html_digest_single_message_bar_and_buttons(self) -> None:
        from event_radar.digest import render_telegram_digest_html, split_telegram_html_blocks
        from event_radar.models import L1Fact, RawFeedItem

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            state_dir = Path(tmp) / "state"
            run_collect_pipeline(
                data_dir=data_dir,
                state_dir=state_dir,
                dry_run=True,
                offline_fixture=True,
            )
            store = JsonlArchiveStore(data_dir=data_dir)
            pages, stats, markup = render_telegram_digest_html(
                store=store,
                data_repo="aeolira-dev/event-radar-data",
            )
            self.assertEqual(len(pages), 1)
            self.assertEqual(stats["telegram_pages"], 1)
            self.assertLessEqual(len(pages[0]), 3800)
            self.assertNotIn("<pre>", pages[0])
            self.assertIn("<blockquote>", pages[0])
            self.assertIn("分行业多空催化", pages[0])
            self.assertIn("<blockquote expandable>", pages[0])
            self.assertIn("<a href=", pages[0])
            self.assertIsNotNone(markup)
            rows = markup["inline_keyboard"]
            self.assertEqual(len(rows), 2)
            # Row 0: Interactive HTML sentiment dashboard button
            self.assertEqual(len(rows[0]), 1)
            self.assertEqual(rows[0][0]["text"], "📊 打开交互情绪面板")
            self.assertTrue(
                rows[0][0]["url"].startswith("https://aeolira-dev.github.io/event-radar-data/?date=")
            )
            self.assertIn("&window=rolling", rows[0][0]["url"])
            # Row 1: GitHub Markdown views
            self.assertEqual(len(rows[1]), 2)
            self.assertEqual(rows[1][0]["text"], "📰 今日完整日报")
            self.assertIn("/views/daily/", rows[1][0]["url"])
            self.assertEqual(rows[1][1]["text"], "📂 行业分类日报")
            self.assertTrue(rows[1][1]["url"].endswith("/views/README.md"))

            # Optional Telegram native WebApp Mini App button mode
            _, _, webapp_markup = render_telegram_digest_html(
                store=store,
                data_repo="aeolira-dev/event-radar-data",
                use_webapp=True,
            )
            self.assertIsNotNone(webapp_markup)
            self.assertIn("web_app", webapp_markup["inline_keyboard"][0][0])
            self.assertTrue(
                webapp_markup["inline_keyboard"][0][0]["web_app"]["url"].startswith(
                    "https://aeolira-dev.github.io/event-radar-data/?date="
                )
            )

            # Stress test: 50 dense high-signal items must STILL collapse into 1 single Telegram message <= 3800 chars
            l0_bulk = []
            l1_bulk = []
            date_map = {}
            sectors = ["半导体", "AI算力", "机器人", "消费电子", "新能源储能", "医药生物"]
            for i in range(50):
                sec = sectors[i % len(sectors)]
                is_risk = i % 7 == 0
                ev = RawFeedItem(
                    source="flash:eastmoney",
                    url=f"https://example.com/bulk/{i}",
                    title=f"{sec}重大突发催化事件编号{i}，合同金额{i + 1}亿元",
                    snippet=f"详细事实描述编号{i}",
                ).to_l0_event(captured_at="2026-12-09T14:00:00+08:00")
                l0_bulk.append(ev)
                l1_bulk.append(
                    L1Fact(
                        event_id=ev.event_id,
                        extracted_at="2026-12-09T14:00:05+08:00",
                        model_version="deepseek-flash",
                        schema_version="l1.v2",
                        is_noise=False,
                        event_type="risk_negative" if is_risk else "major_order",
                        is_unexpected=True,
                        origin_market="A_share",
                        entities=[f"公司{i}"],
                        a_share_link_level="core_supply_chain",
                        linked_targets=[sec],
                        key_numbers=[f"{i + 1}亿元"],
                        fact_summary=f"{sec}产业链核心企业{'遭遇监管问询' if is_risk else f'签订{i + 1}亿元重大供货协议'}。",
                        sectors=[sec],
                        tags=["风险警示" if is_risk else "订单落地", sec],
                        fact_polarity="negative" if is_risk else "positive",
                        confirmation_level="official",
                        impact_scope="industry",
                    )
                )
                date_map[ev.event_id] = "2026-12-09"
            store.append_l0(l0_bulk)
            store.append_l1(l1_bulk, date_map)

            heavy_pages, heavy_stats, _ = render_telegram_digest_html(
                store=store,
                date_str="2026-12-09",
                data_repo="aeolira-dev/event-radar-data",
            )
            self.assertEqual(len(heavy_pages), 1)
            self.assertEqual(heavy_stats["telegram_pages"], 1)
            self.assertLessEqual(len(heavy_pages[0]), 3800)
            self.assertIn("🟢", heavy_pages[0])
            self.assertIn("🔴", heavy_pages[0])

        # Verify split helper still splits cleanly when invoked directly
        big_blocks = [f"<b>区块 {i}</b>\n" + ("客观内容" * 300) for i in range(4)]
        split_pages = split_telegram_html_blocks(big_blocks, max_chars=2000)
        self.assertGreater(len(split_pages), 1)

    def test_build_archive_views_and_html_dashboard_preserves_jsonl(self) -> None:
        from event_radar.views import build_archive_views

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            state_dir = Path(tmp) / "state"
            run_collect_pipeline(
                data_dir=data_dir,
                state_dir=state_dir,
                dry_run=True,
                offline_fixture=True,
            )
            store = JsonlArchiveStore(data_dir=data_dir)
            dates = store.list_dates("l0")
            self.assertEqual(len(dates), 1)
            l0_before = store.layer_path("l0", dates[0]).read_bytes()
            l1_before = store.layer_path("l1", dates[0]).read_bytes()

            summary = build_archive_views(store=store)
            self.assertEqual(summary["daily_files"], 1)
            self.assertGreaterEqual(summary["sector_files"], 2)
            self.assertGreaterEqual(summary["type_files"], 2)
            self.assertEqual(summary["dashboard"]["dates_included"], 1)

            # Immutable L0/L1 files MUST remain untouched byte-for-byte
            self.assertEqual(store.layer_path("l0", dates[0]).read_bytes(), l0_before)
            self.assertEqual(store.layer_path("l1", dates[0]).read_bytes(), l1_before)

            readme = (data_dir / "views" / "README.md").read_text(encoding="utf-8")
            self.assertIn("Event Radar 分类浏览总导航", readme)
            self.assertIn("views/dashboard.html", readme)
            self.assertIn("by_sector/", readme)
            self.assertIn(f"daily/{dates[0][:4]}/{dates[0]}.md", readme)
            self.assertTrue((data_dir / "views" / "by_sector" / "半导体.md").is_file())
            self.assertTrue((data_dir / "views" / "by_sector" / "AI算力.md").is_file())
            self.assertTrue((data_dir / "views" / "daily" / dates[0][:4] / f"{dates[0]}.md").is_file())

            # Zero-CDN standalone HTML dashboard + GitHub Pages mirror + meta.json + .nojekyll
            views_html = data_dir / "views" / "dashboard.html"
            views_meta = data_dir / "views" / "meta.json"
            pages_html = data_dir / "docs" / "index.html"
            pages_meta = data_dir / "docs" / "meta.json"
            nojekyll = data_dir / "docs" / ".nojekyll"
            self.assertTrue(views_html.is_file())
            self.assertTrue(views_meta.is_file())
            self.assertTrue(pages_html.is_file())
            self.assertTrue(pages_meta.is_file())
            self.assertTrue(nojekyll.is_file())
            html_text = pages_html.read_text(encoding="utf-8")
            self.assertEqual(views_html.read_text(encoding="utf-8"), html_text)
            meta_obj = json.loads(pages_meta.read_text(encoding="utf-8"))
            self.assertEqual(meta_obj["rules_version"], "sentiment-v2")
            self.assertEqual(meta_obj["latest_date"], dates[0])
            self.assertIn("+08:00", meta_obj["generated_at"])
            self.assertNotIn("__EVENT_RADAR_DATA__", html_text)
            self.assertIn("Event Radar · 分行业情绪面板", html_text)
            self.assertIn("live-clock", html_text)
            self.assertIn("sched-panel", html_text)
            for tab_id in ("win-rolling", "win-pre_open", "win-session_day", "win-post_close"):
                self.assertIn(tab_id, html_text)
            self.assertIn("meta.json", html_text)
            self.assertIn(dates[0], html_text)
            self.assertNotIn("https://cdn.", html_text)

    def test_sentiment_engine_deterministic_scoring_and_bars(self) -> None:
        from event_radar.chart_card import render_sentiment_card_png
        from event_radar.models import L1Fact, RawFeedItem
        from event_radar.sentiment import (
            compute_market_sentiment,
            render_sentiment_markdown_table,
            render_telegram_sentiment_bar_html,
        )

        ev_bull = RawFeedItem(
            source="cninfo:announcements",
            url="https://example.com/sent/1",
            title="某半导体龙头签订 50 亿元大单",
            snippet="公司签订 50 亿元供货协议",
        ).to_l0_event(captured_at="2026-12-09T09:00:00+08:00")
        f_bull = L1Fact(
            event_id=ev_bull.event_id,
            extracted_at="2026-12-09T09:01:00+08:00",
            model_version="rule-fallback-v2",
            schema_version="l1.v2",
            is_noise=False,
            event_type="major_order",
            is_unexpected=True,
            origin_market="A_share",
            entities=["中芯国际"],
            a_share_link_level="direct_company",
            linked_targets=["688981.SH", "半导体"],
            key_numbers=["50亿元"],
            fact_summary="半导体龙头签订50亿元重大供货协议",
            sectors=["半导体"],
            tags=["订单落地"],
            fact_polarity="positive",
            confirmation_level="official",
            impact_scope="industry",
        )

        # Cross-source duplicate of the exact same semiconductor order must merge instead of 2x double-counting
        ev_bull_dup = RawFeedItem(
            source="flash:cls",
            url="https://example.com/sent/1-repost",
            title="快讯：某半导体龙头签订50亿元供货大单",
            snippet="财联社电：某半导体龙头签订50亿元重大供货协议",
        ).to_l0_event(captured_at="2026-12-09T09:02:00+08:00")
        f_bull_dup = L1Fact(
            event_id=ev_bull_dup.event_id,
            extracted_at="2026-12-09T09:02:05+08:00",
            model_version="rule-fallback-v2",
            schema_version="l1.v2",
            is_noise=False,
            event_type="major_order",
            is_unexpected=True,
            origin_market="A_share",
            entities=["中芯国际"],
            a_share_link_level="direct_company",
            linked_targets=["688981.SH", "半导体"],
            key_numbers=["50亿元"],
            fact_summary="半导体龙头签订50亿元重大供货协议",
            sectors=["半导体"],
            tags=["订单落地"],
            fact_polarity="positive",
            confirmation_level="media_reported",
            impact_scope="industry",
        )

        ev_bear = RawFeedItem(
            source="flash:cls",
            url="https://example.com/sent/2",
            title="某金融公司遭证监会立案调查",
            snippet="因涉嫌信息披露违法违规被立案",
        ).to_l0_event(captured_at="2026-12-09T10:00:00+08:00")
        f_bear = L1Fact(
            event_id=ev_bear.event_id,
            extracted_at="2026-12-09T10:01:00+08:00",
            model_version="rule-fallback-v2",
            schema_version="l1.v2",
            is_noise=False,
            event_type="risk_negative",
            is_unexpected=True,
            origin_market="A_share",
            entities=["测试券商"],
            a_share_link_level="direct_company",
            linked_targets=["金融券商"],
            key_numbers=[],
            fact_summary="某券商因信披违规遭证监会立案调查",
            sectors=["金融券商"],
            tags=["监管立案"],
            fact_polarity="negative",
            confirmation_level="official",
            impact_scope="company",
        )

        ev_mix = RawFeedItem(
            source="rss:coindesk",
            url="https://example.com/sent/3",
            title="BTC ETF sees mixed institutional flows",
            snippet="Inflows in US offset outflows in Europe",
        ).to_l0_event(captured_at="2026-12-09T11:00:00+08:00")
        f_mix = L1Fact(
            event_id=ev_mix.event_id,
            extracted_at="2026-12-09T11:01:00+08:00",
            model_version="rule-fallback-v2",
            schema_version="l1.v2",
            is_noise=False,
            event_type="policy_macro",
            is_unexpected=False,
            origin_market="Global_macro",
            entities=["Bitcoin ETF"],
            a_share_link_level="core_supply_chain",
            linked_targets=["加密与流动性"],
            key_numbers=[],
            fact_summary="比特币ETF资金流出现多空分化",
            sectors=["加密与流动性"],
            tags=["流动性"],
            fact_polarity="mixed",
            confirmation_level="media_reported",
            impact_scope="industry",
        )

        ev_macro = RawFeedItem(
            source="rss:fed_monetary",
            url="https://example.com/sent/4",
            title="Fed signals cautious stance on rate path",
            snippet="Federal Reserve keeps policy rate steady amid inflation watch",
        ).to_l0_event(captured_at="2026-12-09T11:30:00+08:00")
        f_macro = L1Fact(
            event_id=ev_macro.event_id,
            extracted_at="2026-12-09T11:31:00+08:00",
            model_version="rule-fallback-v2",
            schema_version="l1.v2",
            is_noise=False,
            event_type="policy_macro",
            is_unexpected=False,
            origin_market="Global_macro",
            entities=["Federal Reserve"],
            a_share_link_level="theme_only",
            linked_targets=[],
            key_numbers=[],
            fact_summary="美联储释放谨慎利率路径信号",
            sectors=[],
            tags=["宏观政策"],
            fact_polarity="mixed",
            confirmation_level="official",
            impact_scope="macro",
        )

        snap = compute_market_sentiment(
            [(ev_bull, f_bull), (ev_bull_dup, f_bull_dup), (ev_bear, f_bear), (ev_mix, f_mix), (ev_macro, f_macro)],
            date_str="2026-12-09",
            window="morning",
        )
        self.assertEqual(snap.dedup_merged, 1)
        self.assertEqual(snap.pos_total, 1)
        self.assertEqual(snap.neg_total, 1)
        self.assertEqual(snap.mixed_total, 2)
        # 宏观与全市场 must always be pinned at index 0 regardless of net_score
        self.assertEqual(snap.sectors[0].sector, "宏观与全市场")
        by_sec = {r.sector: r for r in snap.sectors}
        self.assertEqual(by_sec["半导体"].pos_count, 1)
        self.assertEqual(by_sec["半导体"].events[0].source_count, 2)
        self.assertGreater(by_sec["半导体"].net_score, 45.0)
        self.assertEqual(by_sec["半导体"].regime, "多头主线")
        self.assertLess(by_sec["金融券商"].net_score, -45.0)
        self.assertEqual(by_sec["金融券商"].regime, "风险密集")
        self.assertGreater(by_sec["加密与流动性"].bull_score, 0.0)
        self.assertGreater(by_sec["加密与流动性"].bear_score, 0.0)

        bar_html = render_telegram_sentiment_bar_html(snap)
        self.assertIn("<blockquote>", bar_html)
        self.assertNotIn("<pre>", bar_html)
        self.assertIn("宏观全盘", bar_html)
        self.assertIn("┄┄┄┄┄", bar_html)
        self.assertLess(bar_html.index("宏观全盘"), bar_html.index("半导体"))
        self.assertIn("金融券商", bar_html)

        md_table = render_sentiment_markdown_table(snap)
        self.assertLess(md_table.index("| 宏观与全市场 |"), md_table.index("| 半导体 |"))
        self.assertIn("| 半导体 | `512480.SH` |", md_table)
        self.assertIn("跨源合并 **1**", md_table)

        # Optional Pillow HD PNG card: returns valid PNG magic bytes when Pillow is installed, or None cleanly
        png_bytes = render_sentiment_card_png(snap)
        if png_bytes is not None:
            self.assertTrue(png_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertGreater(len(png_bytes), 5000)

    def test_sentiment_v2_sessions_decay_stale_and_policy_reversal(self) -> None:
        from datetime import datetime

        from event_radar.models import UTC_PLUS_8, L1Fact, RawFeedItem
        from event_radar.sentiment import compute_market_sentiment
        from event_radar.sessions import (
            build_session_window_spec,
            count_completed_closes,
            filter_pairs_for_window,
        )

        # 1. Weekend freeze & A-share 15:00 close-bell counting (2026-12-11 Fri -> 2026-12-14 Mon)
        fri_eve = datetime(2026, 12, 11, 20, 0, 0, tzinfo=UTC_PLUS_8)
        mon_pre = datetime(2026, 12, 14, 8, 30, 0, tzinfo=UTC_PLUS_8)
        mon_mid = datetime(2026, 12, 14, 10, 30, 0, tzinfo=UTC_PLUS_8)
        mon_close = datetime(2026, 12, 14, 15, 0, 0, tzinfo=UTC_PLUS_8)
        mon_eve = datetime(2026, 12, 14, 20, 30, 0, tzinfo=UTC_PLUS_8)
        mon_post = datetime(2026, 12, 14, 16, 30, 0, tzinfo=UTC_PLUS_8)
        tue_pre = datetime(2026, 12, 15, 8, 30, 0, tzinfo=UTC_PLUS_8)

        self.assertEqual(count_completed_closes(fri_eve, mon_pre), 0)
        self.assertEqual(count_completed_closes(mon_mid, mon_close), 0)
        self.assertEqual(count_completed_closes(mon_mid, mon_eve), 1)
        self.assertEqual(count_completed_closes(mon_post, tue_pre), 0)

        def _mk(
            idx: int,
            *,
            source: str,
            title: str,
            summary: str,
            captured_at: str,
            published_at: str | None = None,
            event_type: str = "policy_macro",
            polarity: str = "positive",
            confirm: str = "official",
            scope: str = "macro",
            sectors: list[str] | None = None,
            entities: list[str] | None = None,
        ) -> tuple:
            ev = RawFeedItem(
                source=source,
                url=f"https://example.com/v2/{idx}",
                title=title,
                snippet=summary,
                published_at=published_at or captured_at,
            ).to_l0_event(captured_at=captured_at)
            fact = L1Fact(
                event_id=ev.event_id,
                extracted_at=captured_at,
                model_version="deepseek-flash",
                schema_version="l1.v2",
                is_noise=False,
                event_type=event_type,
                is_unexpected=True,
                origin_market="Global_macro" if scope == "macro" else "A_share",
                entities=entities or [],
                a_share_link_level="core_supply_chain",
                linked_targets=sectors or [],
                key_numbers=[],
                fact_summary=summary,
                sectors=sectors or [],
                tags=["测试"],
                fact_polarity=polarity,
                confirmation_level=confirm,
                impact_scope=scope,
            )
            return ev, fact

        # 2. Strict trading-session slicing: pre_open vs session_day vs post_close on Wed 2026-12-09
        p_prev_eve = _mk(
            1,
            source="flash:cls",
            title="昨夜外盘大涨",
            summary="昨夜隔夜科技股走强",
            captured_at="2026-12-08T20:00:00+08:00",
            sectors=["AI算力"],
            scope="industry",
        )
        p_intra = _mk(
            2,
            source="flash:cls",
            title="盘中晶圆代工涨价",
            summary="盘中晶圆代工宣布提价",
            captured_at="2026-12-09T10:30:00+08:00",
            event_type="industry_supply",
            sectors=["半导体"],
            scope="industry",
        )
        p_post = _mk(
            3,
            source="cninfo:announcements",
            title="盘后公告明日披露大单",
            summary="盘后半导体龙头公告新增订单",
            captured_at="2026-12-09T16:30:00+08:00",
            published_at="2026-12-10T00:00:00+08:00",  # CNINFO negative lag (-7.5h) must be KEPT!
            event_type="major_order",
            sectors=["半导体"],
            scope="industry",
        )
        all_3 = [p_prev_eve, p_intra, p_post]

        pre_ids = {ev.event_id for ev, _ in filter_pairs_for_window(all_3, build_session_window_spec("2026-12-09", "pre_open"))}
        day_ids = {ev.event_id for ev, _ in filter_pairs_for_window(all_3, build_session_window_spec("2026-12-09", "session_day"))}
        post_ids = {ev.event_id for ev, _ in filter_pairs_for_window(all_3, build_session_window_spec("2026-12-09", "post_close"))}

        self.assertEqual(pre_ids, {p_prev_eve[0].event_id})
        self.assertEqual(day_ids, {p_prev_eve[0].event_id, p_intra[0].event_id})
        self.assertNotIn(p_post[0].event_id, day_ids)  # Zero post-close bleed into today's session_day!
        self.assertEqual(post_ids, {p_post[0].event_id})

        # 3. Session-step decay + 48h stale cold-start guard + CNINFO negative-lag retention
        p_stale = _mk(
            4,
            source="rss:openai",
            title="Old cold-start blog post from last week",
            summary="五天前旧文章不应参与今日情绪打分",
            captured_at="2026-12-09T10:00:00+08:00",
            published_at="2026-12-01T00:00:00Z",  # > 48h lag -> stale!
            sectors=["AI算力"],
            scope="industry",
        )
        p_pol_off = _mk(
            5,
            source="rss:sec_press",
            title="央行官宣降准50bp",
            summary="央行官宣全面降准释放长期流动性",
            captured_at="2026-12-09T10:00:00+08:00",
            event_type="policy_macro",
            confirm="official",
            sectors=["金融券商"],
            scope="macro",
        )
        p_pol_med = _mk(
            6,
            source="flash:eastmoney",
            title="媒体评论称流动性有望改善",
            summary="财经媒体分析流动性边际改善",
            captured_at="2026-12-09T10:15:00+08:00",
            event_type="policy_macro",
            confirm="media_reported",
            sectors=["消费电子"],
            scope="industry",
        )
        p_other = _mk(
            7,
            source="flash:sina",
            title="行业协会常规交流活动",
            summary="行业论坛常规交流分享",
            captured_at="2026-12-09T10:20:00+08:00",
            event_type="other",
            confirm="media_reported",
            sectors=["医药生物"],
            scope="industry",
        )

        snap_decay = compute_market_sentiment(
            [p_stale, p_pol_off, p_pol_med, p_other, p_post],
            date_str="2026-12-09",
            window="rolling",
        )
        self.assertEqual(snap_decay.stale_skipped, 1)
        self.assertEqual(snap_decay.fresh_events, 1)  # p_post after 15:00 -> k=0
        self.assertEqual(snap_decay.carried_events, 3)  # p_pol_off, p_pol_med, p_other -> k=1
        by_sec_decay = {r.sector: r for r in snap_decay.sectors}
        self.assertAlmostEqual(by_sec_decay["金融券商"].events[0].decay_factor, 0.75, places=2)
        self.assertAlmostEqual(by_sec_decay["消费电子"].events[0].decay_factor, 0.35, places=2)
        self.assertAlmostEqual(by_sec_decay["医药生物"].events[0].decay_factor, 0.20, places=2)
        self.assertAlmostEqual(by_sec_decay["半导体"].events[0].decay_factor, 1.0, places=2)
        self.assertTrue(by_sec_decay["半导体"].events[0].is_fresh)

        # 4. Policy/macro topic reversal override & rumor-cannot-override-official guard
        p_tariff_old = _mk(
            8,
            source="rss:bloomberg_markets",
            title="US announces sweeping new tariffs on electronics imports",
            summary="美国白宫威胁对进口电子产品加征新关税",
            captured_at="2026-12-08T20:00:00+08:00",
            event_type="policy_macro",
            polarity="negative",
            confirm="official",
            scope="macro",
        )
        p_tariff_new = _mk(
            9,
            source="rss:bloomberg_markets",
            title="White House exempts key semiconductors and electronics from tariff hike",
            summary="美国白宫官宣对关键半导体与电子产品关税给予豁免暂缓",
            captured_at="2026-12-09T09:00:00+08:00",
            event_type="policy_macro",
            polarity="positive",
            confirm="official",
            scope="macro",
        )
        snap_rev = compute_market_sentiment(
            [p_tariff_old, p_tariff_new],
            date_str="2026-12-09",
            window="rolling",
        )
        self.assertEqual(snap_rev.superseded_count, 1)
        rev_events = {e.event_id: e for r in snap_rev.sectors for e in r.events}
        self.assertTrue(rev_events[p_tariff_old[0].event_id].superseded)
        self.assertFalse(rev_events[p_tariff_new[0].event_id].superseded)
        # Superseded old tariff bear score must be strongly discounted (<= 25% of new bull score)
        self.assertLess(
            rev_events[p_tariff_old[0].event_id].bear_delta,
            rev_events[p_tariff_new[0].event_id].bull_delta * 0.25,
        )

        # Rumor must NEVER override an official policy announcement
        p_fed_off = _mk(
            10,
            source="rss:fed_monetary",
            title="Federal Reserve signals rates higher for longer",
            summary="美联储官方声明维持利率高位偏鹰",
            captured_at="2026-12-08T21:00:00+08:00",
            event_type="policy_macro",
            polarity="negative",
            confirm="official",
            scope="macro",
        )
        p_fed_rumor = _mk(
            11,
            source="flash:sina",
            title="市场传闻称美联储或将紧急降息豁免紧缩",
            summary="小作文传闻称美联储将意外紧急降息澄清鹰派立场",
            captured_at="2026-12-09T11:00:00+08:00",
            event_type="policy_macro",
            polarity="positive",
            confirm="rumor_or_commentary",
            scope="macro",
        )
        snap_rumor = compute_market_sentiment(
            [p_fed_off, p_fed_rumor],
            date_str="2026-12-09",
            window="rolling",
        )
        self.assertEqual(snap_rumor.superseded_count, 0)
        fed_events = {e.event_id: e for r in snap_rumor.sectors for e in r.events}
        self.assertFalse(fed_events[p_fed_off[0].event_id].superseded)

    def test_chain_panorama_crude_oil_physics_and_html(self) -> None:
        from event_radar.chain_graph import (
            build_chain_panorama,
            evaluate_chain_scenario,
            load_chain_rules,
        )
        from event_radar.models import L1Fact, RawFeedItem

        cfg = load_chain_rules()
        self.assertEqual(cfg["id"], "crude_oil_plastics")
        self.assertGreaterEqual(len(cfg["nodes"]), 20)
        self.assertGreaterEqual(len(cfg["edges"]), 30)

        # Verify real industrial physics: sharp oil spike (+18%) while coal stays flat (+2%)
        # must boost CTO coal-to-olefins (宝丰能源) willingness & regime while squeezing Dongguan molding & oil refining
        spike = evaluate_chain_scenario(
            cfg,
            live_signals={},
            shocks={"oil": 18.0, "coal": 2.0, "ngl": 6.0, "spot": 7.0, "demand": -2.0},
        )
        by_id = {n["id"]: n for n in spike["nodes"]}
        self.assertEqual(by_id["cto_coal_chem"]["quadrant"], "can_and_willing")
        self.assertEqual(by_id["cto_coal_chem"]["regime"], "扩张受益")
        self.assertGreater(by_id["cto_coal_chem"]["willingness"], 85.0)
        self.assertGreater(by_id["cnooc"]["willingness"], 90.0)
        self.assertLess(by_id["dongguan_molding"]["willingness"], 40.0)
        self.assertEqual(by_id["dongguan_molding"]["regime"], "成本挤压")

        # Verify reverse physics: oil crash (-18%) + steady/rising demand expands Kingfa & Dongguan molding willingness
        crash = evaluate_chain_scenario(
            cfg,
            live_signals={},
            shocks={"oil": -18.0, "coal": -4.0, "ngl": -8.0, "spot": -9.0, "demand": 4.0},
        )
        by_id_crash = {n["id"]: n for n in crash["nodes"]}
        self.assertEqual(by_id_crash["kingfa"]["quadrant"], "can_and_willing")
        self.assertGreater(by_id_crash["kingfa"]["willingness"], by_id["kingfa"]["willingness"])
        self.assertGreater(by_id_crash["dongguan_molding"]["willingness"], by_id["dongguan_molding"]["willingness"])

        # End-to-end HTML panorama build with live event matching & word-boundary guard (no false 'pp' match on 'Apple')
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(data_dir=Path(tmp) / "data_repo")
            ev_oil = RawFeedItem(
                source="rss:eia_press",
                url="https://example.com/oil/1",
                title="EIA reports crude oil stocks drop sharply as OPEC+ extends cuts",
                snippet="Brent crude surges above $85 while coal-to-olefins margins widen.",
            ).to_l0_event()
            ev_apple = RawFeedItem(
                source="rss:apple",
                url="https://example.com/apple/1",
                title="Apple unveils new MacBook display",
                snippet="Apple releases consumer laptop update.",
            ).to_l0_event()
            f_oil = L1Fact(
                event_id=ev_oil.event_id,
                extracted_at=ev_oil.captured_at,
                model_version="rule-fallback-v2",
                schema_version="l1.v2",
                is_noise=False,
                event_type="industry_supply",
                is_unexpected=True,
                origin_market="Global_macro",
                entities=["OPEC", "EIA"],
                a_share_link_level="core_supply_chain",
                linked_targets=["能源化工"],
                key_numbers=["$85"],
                fact_summary="EIA 原油库存大降叠加 OPEC+ 延长减产推升布伦特原油",
                sectors=["能源化工"],
                tags=["原油石化链"],
                fact_polarity="positive",
                confirmation_level="official",
                impact_scope="macro",
            )
            store.append_l0([ev_oil, ev_apple])
            store.append_l1([f_oil], {ev_oil.event_id: ev_oil.date_shard()})

            info = build_chain_panorama(store=store)
            self.assertEqual(info["chain_id"], "crude_oil_plastics")
            self.assertGreaterEqual(info["matched_links"], 1)
            docs_chain = store.data_dir / "docs" / "chain.html"
            views_chain = store.data_dir / "views" / "chain.html"
            self.assertTrue(docs_chain.is_file())
            self.assertTrue(views_chain.is_file())
            html_txt = docs_chain.read_text(encoding="utf-8")
            self.assertNotIn("__CHAIN_GRAPH_DATA__", html_txt)
            self.assertNotIn("https://cdn.", html_txt)
            self.assertIn("chain-canvas", html_txt)
            self.assertIn("普拉司", html_txt)
            self.assertIn("宝丰能源", html_txt)

    def test_cli_doctor_and_extract_pit_guard(self) -> None:
        self.assertEqual(cli_main(["doctor"]), 0)
        with tempfile.TemporaryDirectory() as tmp:
            # Historical date without --allow-historical must exit 2 to protect PIT integrity
            rc = cli_main(["extract", "--data-dir", tmp, "--date", "2020-01-01"])
            self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
