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

    def test_telegram_html_digest_collapsible_and_pagination(self) -> None:
        from event_radar.digest import render_telegram_digest_html, split_telegram_html_blocks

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
            self.assertIn("<blockquote expandable>", pages[0])
            self.assertIn("<a href=", pages[0])
            self.assertIsNotNone(markup)
            self.assertIn("inline_keyboard", markup)
            self.assertIn("aeolira-dev/event-radar-data", markup["inline_keyboard"][0][0]["url"])

        # Verify safe multi-page splitting without breaking HTML tags
        big_blocks = [f"<b>区块 {i}</b>\n" + ("客观内容" * 300) for i in range(4)]
        split_pages = split_telegram_html_blocks(big_blocks, max_chars=2000)
        self.assertGreater(len(split_pages), 1)
        self.assertIn("第 1/", split_pages[0])
        for p in split_pages:
            self.assertLessEqual(len(p), 2100)

    def test_cli_doctor_and_extract_pit_guard(self) -> None:
        self.assertEqual(cli_main(["doctor"]), 0)
        with tempfile.TemporaryDirectory() as tmp:
            # Historical date without --allow-historical must exit 2 to protect PIT integrity
            rc = cli_main(["extract", "--data-dir", tmp, "--date", "2020-01-01"])
            self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
