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

    def test_telegram_html_digest_single_message_and_two_buttons(self) -> None:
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
            self.assertIn("<blockquote expandable>", pages[0])
            self.assertIn("<a href=", pages[0])
            self.assertIsNotNone(markup)
            buttons = markup["inline_keyboard"][0]
            self.assertEqual(len(buttons), 2)
            self.assertEqual(buttons[0]["text"], "📰 今日完整日报")
            self.assertIn("/views/daily/", buttons[0]["url"])
            self.assertEqual(buttons[1]["text"], "📂 行业分类日报")
            self.assertTrue(buttons[1]["url"].endswith("/views/README.md"))

            # Stress test: 50 dense high-signal items must STILL collapse into 1 single Telegram message <= 3800 chars
            l0_bulk = []
            l1_bulk = []
            date_map = {}
            sectors = ["半导体", "AI算力", "机器人", "消费电子", "新能源储能", "医药生物"]
            for i in range(50):
                sec = sectors[i % len(sectors)]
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
                        event_type="major_order",
                        is_unexpected=True,
                        origin_market="A_share",
                        entities=[f"公司{i}"],
                        a_share_link_level="core_supply_chain",
                        linked_targets=[sec],
                        key_numbers=[f"{i + 1}亿元"],
                        fact_summary=f"{sec}产业链核心企业签订{i + 1}亿元重大供货协议，产能全面拉满。",
                        sectors=[sec],
                        tags=["订单落地", sec],
                        fact_polarity="positive",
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

        # Verify split helper still splits cleanly when invoked directly
        big_blocks = [f"<b>区块 {i}</b>\n" + ("客观内容" * 300) for i in range(4)]
        split_pages = split_telegram_html_blocks(big_blocks, max_chars=2000)
        self.assertGreater(len(split_pages), 1)

    def test_build_archive_views_zero_llm_and_preserves_jsonl(self) -> None:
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

            # Immutable L0/L1 files MUST remain untouched byte-for-byte
            self.assertEqual(store.layer_path("l0", dates[0]).read_bytes(), l0_before)
            self.assertEqual(store.layer_path("l1", dates[0]).read_bytes(), l1_before)

            readme = (data_dir / "views" / "README.md").read_text(encoding="utf-8")
            self.assertIn("Event Radar 分类浏览总导航", readme)
            self.assertIn("by_sector/", readme)
            self.assertIn(f"daily/{dates[0][:4]}/{dates[0]}.md", readme)
            self.assertTrue((data_dir / "views" / "by_sector" / "半导体.md").is_file())
            self.assertTrue((data_dir / "views" / "by_sector" / "AI算力.md").is_file())
            self.assertTrue((data_dir / "views" / "daily" / dates[0][:4] / f"{dates[0]}.md").is_file())

    def test_cli_doctor_and_extract_pit_guard(self) -> None:
        self.assertEqual(cli_main(["doctor"]), 0)
        with tempfile.TemporaryDirectory() as tmp:
            # Historical date without --allow-historical must exit 2 to protect PIT integrity
            rc = cli_main(["extract", "--data-dir", tmp, "--date", "2020-01-01"])
            self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
