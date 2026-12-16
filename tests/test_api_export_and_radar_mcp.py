"""Offline tests for Phase 1 standardized `api/v1/` static export & Phase 2 read-only dual-mode MCP."""

from __future__ import annotations

import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path

from event_radar.api_export import (
    API_SCHEMA_VERSION,
    assert_safe_public_export,
    export_static_api_v1,
    normalize_security_symbol,
)
from event_radar.cli import main as cli_main
from event_radar.mcp_server import EventRadarMcpServer, resolve_mcp_runtime_config, run_mcp_stdio
from event_radar.models import UTC_PLUS_8, L0Event, L1Fact, L2ImpulseRecord, RawFeedItem
from event_radar.security import SecretLeakGuard
from event_radar.storage import JsonlArchiveStore
from event_radar.views import build_archive_views


def _mk_pair(
    *,
    source: str,
    url: str,
    title: str,
    snippet: str,
    published_at: str | None,
    captured_at: str,
    event_type: str,
    fact_polarity: str,
    sectors: list[str],
    linked_targets: list[str],
    confirmation_level: str = "official",
    is_unexpected: bool = True,
    is_noise: bool = False,
    model_version: str = "struct-v1",
) -> tuple[L0Event, L1Fact]:
    raw = RawFeedItem(
        source=source,
        url=url,
        title=title,
        snippet=snippet,
        published_at=published_at,
        lang="zh",
    )
    ev = raw.to_l0_event(captured_at=captured_at)
    fact = L1Fact(
        event_id=ev.event_id,
        extracted_at=captured_at,
        model_version=model_version,
        schema_version="1.0",
        event_type=event_type,
        origin_market="A_share",
        a_share_link_level="direct_company" if any(t[:6].isdigit() for t in linked_targets) else "core_supply_chain",
        linked_targets=linked_targets,
        entities=[],
        key_numbers=[],
        fact_summary=title,
        is_unexpected=is_unexpected,
        is_noise=is_noise,
        fact_polarity=fact_polarity,
        confirmation_level=confirmation_level,
        impact_scope="company" if any(t[:6].isdigit() for t in linked_targets) else "industry",
        sectors=sectors,
    )
    return ev, fact


def _seed_sample_store(data_dir: Path) -> JsonlArchiveStore:
    store = JsonlArchiveStore(data_dir=data_dir)
    pairs = [
        # 1) Pre-open positive AI server event on 2026-12-10 09:20
        _mk_pair(
            source="em:earnings_preannounce",
            url="https://example.com/p1",
            title="工业富联(601138.SH)AI服务器订单放量，预计净利同比增长95%",
            snippet="英伟达GB300机柜量产带动营收大幅增长",
            published_at="2026-12-10T09:10:00+08:00",
            captured_at="2026-12-10T09:20:00+08:00",
            event_type="earnings_surprise",
            fact_polarity="positive",
            sectors=["电子"],
            linked_targets=["601138.SH", "电子"],
        ),
        # 2) Intraday official negative risk on 300308.SZ at 2026-12-10 10:00 (must be hidden if cutoff=09:25!)
        _mk_pair(
            source="cninfo:announcements",
            url="https://example.com/p2",
            title="中际旭创(300308.SZ)收到监管警示函及大股东减持计划公告",
            snippet="官方公告披露监管关注与减持风险",
            published_at="2026-12-10T09:58:00+08:00",
            captured_at="2026-12-10T10:00:00+08:00",
            event_type="risk_negative",
            fact_polarity="negative",
            sectors=["通信"],
            linked_targets=["300308.SZ", "通信"],
        ),
        # 3) Noise item (MUST be excluded from events_pit/*.jsonl)
        _mk_pair(
            source="rss:random_seo",
            url="https://example.com/p3",
            title="2030年市场展望报告推广广告",
            snippet="广告噪音",
            published_at="2026-12-10T11:00:00+08:00",
            captured_at="2026-12-10T11:05:00+08:00",
            event_type="other",
            fact_polarity="neutral",
            sectors=[],
            linked_targets=[],
            is_noise=True,
            is_unexpected=False,
            model_version="rule-fallback-v2",
        ),
        # 4) Upcoming 7-day high-importance macro calendar item (struct-v1)
        _mk_pair(
            source="tushare:eco_calendar",
            url="https://tushare.pro/?er_fact=macro_calendar%3AUS_CPI%3A2026-12-15",
            title="宏观日历：2026-12-15 21:30 美国11月CPI同比数据公布",
            snippet="重磅通胀数据预期2.7%",
            published_at="2026-12-10T08:00:00+08:00",
            captured_at="2026-12-10T08:05:00+08:00",
            event_type="policy_macro",
            fact_polarity="neutral",
            sectors=["宏观与全市场"],
            linked_targets=["宏观与全市场"],
            is_unexpected=True,
            model_version="struct-v1",
        ),
        # 5) Second day 2026-12-11 event
        _mk_pair(
            source="flash:cls",
            url="https://example.com/p5",
            title="英维克(002837.SZ)液冷机柜订单落地",
            snippet="算力液冷散热出货加速",
            published_at="2026-12-11T08:30:00+08:00",
            captured_at="2026-12-11T08:35:00+08:00",
            event_type="major_order",
            fact_polarity="positive",
            sectors=["机械设备"],
            linked_targets=["002837.SZ", "机械设备"],
            confirmation_level="media_reported",
            model_version="rule-fallback-v2",
        ),
    ]
    l0s = [p[0] for p in pairs]
    l1s = [p[1] for p in pairs]
    store.append_l0(l0s)
    store.append_l1(l1s, event_dates={e.event_id: e.date_shard() for e in l0s})

    # Seed 1 L2 record for pit_eval.json
    store.append_l2(
        [
            L2ImpulseRecord(
                event_id=l0s[0].event_id,
                captured_at=l0s[0].captured_at,
                target_raw="电子",
                sector="电子",
                target_symbol="159997.SZ",
                t1_date="2026-12-10",
                t3_date="2026-12-14",
                t5_date=None,
                horizon_days=3,
                next_open_gap_pct=0.9,
                open_to_close_t1_pct=2.4,
                max_impulse_3d_pct=3.5,
                close_t3_pct=3.1,
                max_impulse_5d_pct=None,
                close_t5_pct=None,
                labeled_at="2026-12-14T20:00:00+08:00",
                market="A_share",
                benchmark_symbol="CSI300",
                pre_5d_ret_pct=1.2,
                excess_t1_intraday_pct=2.1,
                excess_t3_pct=2.6,
            )
        ]
    )

    # Seed partial quotes.json (intentionally omitting some overseas indicators & most SW ETFs
    # to prove explicit null + missing_reason rather than silent 0.0)
    quotes_path = data_dir / "views" / "quotes.json"
    quotes_path.parent.mkdir(parents=True, exist_ok=True)
    quotes_path.write_text(
        json.dumps(
            {
                "updated_at": "2026-12-11T15:10:00+08:00",
                "quotes": {
                    "NDX": {"price": 21500.0, "change_pct": -1.8, "unit": "点", "as_of": "2026-12-11T05:00:00+08:00", "trade_date": "2026-12-10"},
                    "SPX": {"price": 6020.0, "change_pct": -1.3, "unit": "点", "as_of": "2026-12-11T05:00:00+08:00", "trade_date": "2026-12-10"},
                    "VIX": {"price": 23.5, "change_pct": 11.2, "unit": "", "as_of": "2026-12-11T05:00:00+08:00", "trade_date": "2026-12-10"},
                    "CSI300": {"price": 3950.0, "change_pct": -0.4, "unit": "点", "as_of": "2026-12-11T15:00:00+08:00", "trade_date": "2026-12-11"},
                    "ETF_159997.SZ": {"price": 1.25, "change_pct": -1.2, "unit": "元", "as_of": "2026-12-11T15:00:00+08:00", "trade_date": "2026-12-11"},
                    "ETF_515880.SH": {"price": 1.40, "change_pct": 1.6, "unit": "元", "as_of": "2026-12-11T15:00:00+08:00", "trade_date": "2026-12-11"},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return store


class TestApiExportAndRadarMcp(unittest.TestCase):
    def test_symbol_standardization_and_sanitization_guard(self) -> None:
        self.assertEqual(normalize_security_symbol("600000"), ("600000.SH", "CN"))
        self.assertEqual(normalize_security_symbol("sh600000"), ("600000.SH", "CN"))
        self.assertEqual(normalize_security_symbol("000001"), ("000001.SZ", "CN"))
        self.assertEqual(normalize_security_symbol("300308.sz"), ("300308.SZ", "CN"))
        self.assertEqual(normalize_security_symbol("920547"), ("920547.BJ", "CN"))
        self.assertEqual(normalize_security_symbol("601138.SH 工业富联"), ("601138.SH", "CN"))
        self.assertEqual(normalize_security_symbol("700.hk"), ("0700.HK", "HK"))
        self.assertEqual(normalize_security_symbol("nvda"), ("NVDA", "US"))

        guard = SecretLeakGuard()
        # Clean relative paths & public URLs pass
        assert_safe_public_export('{"path":"daily/2026-12-11.json","url":"https://example.com/a"}', guard=guard, context="ok")
        # Local filesystem paths & secrets are rejected
        for bad in (
            '{"debug": "/home/alice/event-radar/data"}',
            '{"debug": "/Users/bob/Desktop/file.json"}',
            '{"debug": "/tmp/er_test/manifest.json"}',
            '{"debug": "C:\\Users\\bob\\secret.txt"}',
            '{"token": "ghp_1234567890abcdefghijklmnopqrstuvwxyz12"}',
        ):
            with self.assertRaises(ValueError):
                assert_safe_public_export(bad, guard=guard, context="leak_test")

    def test_phase1_export_and_build_views_non_destructive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            mirror_dir = Path(tmp) / "shared_mirror"
            store = _seed_sample_store(data_dir)

            # build_archive_views generates BOTH existing HTML pages AND api/v1/ + mirror cleanly
            summary = build_archive_views(store=store, api_mirror_dir=mirror_dir)
            self.assertIn("api_v1", summary)
            self.assertEqual(summary["api_v1"]["schema_version"], API_SCHEMA_VERSION)

            # Existing HTML pages untouched and present
            for html_rel in ("views/index.html", "docs/index.html", "docs/tracker.html", "docs/chains.html"):
                self.assertTrue((data_dir / html_rel).is_file(), f"Missing HTML: {html_rel}")

            # api/v1 written to canonical static publish dir docs/api/v1 AND optional mirror_dir/api/v1
            for api_root in (data_dir / "docs" / "api" / "v1", mirror_dir / "api" / "v1"):
                self.assertTrue((api_root / "manifest.json").is_file())
                self.assertTrue((api_root / "latest.json").is_file())
                self.assertTrue((api_root / "daily" / "2026-12-10.json").is_file())
                self.assertTrue((api_root / "daily" / "2026-12-11.json").is_file())
                self.assertTrue((api_root / "chains.json").is_file())
                self.assertTrue((api_root / "pit_eval.json").is_file())
                self.assertTrue((api_root / "events_pit" / "2026-12.jsonl").is_file())

            api_root = data_dir / "docs" / "api" / "v1"
            manifest = json.loads((api_root / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema_version"], 1)
            self.assertEqual(manifest["latest_date"], "2026-12-11")
            self.assertEqual(manifest["available_dates"], ["2026-12-10", "2026-12-11"])
            self.assertIn("latest.json", manifest["files"])
            self.assertIn("chains.json", manifest["files"])
            self.assertIn("events_pit/2026-12.jsonl", manifest["files"])
            # Zero absolute path leaks anywhere in manifest or exported files
            guard = SecretLeakGuard()
            for p in api_root.rglob("*"):
                if p.is_file():
                    assert_safe_public_export(p.read_text(encoding="utf-8"), guard=guard, context=str(p.name))

            # Validate latest.json == daily/2026-12-11.json & explicit null on missing quotes
            latest = json.loads((api_root / "latest.json").read_text(encoding="utf-8"))
            daily_11 = json.loads((api_root / "daily" / "2026-12-11.json").read_text(encoding="utf-8"))
            self.assertEqual(latest, daily_11)
            self.assertEqual(latest["schema_version"], 1)
            self.assertEqual(len(latest["overseas_risk_gate"]["indicators"]), 10)
            self.assertEqual(latest["overseas_risk_gate"]["indicators"]["ndx"]["pct_chg"], -1.8)
            # Missing indicator MUST be explicit null + missing_reason
            self.assertIsNone(latest["overseas_risk_gate"]["indicators"]["copper"]["price"])
            self.assertEqual(latest["overseas_risk_gate"]["indicators"]["copper"]["missing_reason"], "quote_unavailable")
            self.assertEqual(len(latest["macro_sectors"]), 7)
            self.assertEqual(len(latest["sw_industries"]), 31)
            by_sw = {r["sw_name"]: r for r in latest["sw_industries"]}
            self.assertEqual(by_sw["电子"]["etf_pct_chg"], -1.2)
            self.assertIsNotNone(by_sw["电子"]["divergence_score"])
            # Unquoted SW industry MUST have null etf_pct_chg & null divergence_score + missing_reason
            self.assertIsNone(by_sw["煤炭"]["etf_pct_chg"])
            self.assertIsNone(by_sw["煤炭"]["divergence_score"])
            self.assertEqual(by_sw["煤炭"]["missing_reason"], "no_etf_quote")
            # Upcoming 7d calendar captured
            self.assertTrue(any("CPI" in c["title"] for c in latest["upcoming_calendar_7d"]))

            # Validate chains.json covers all 6 chains + O(1) symbol_to_chains across CN/US
            chains = json.loads((api_root / "chains.json").read_text(encoding="utf-8"))
            self.assertEqual(chains["schema_version"], 1)
            self.assertEqual(chains["chain_count"], 6)
            s2c = chains["symbol_to_chains"]
            for sym in ("601138.SH", "300308.SZ", "601899.SH", "300750.SZ", "600989.SH", "NVDA"):
                self.assertIn(sym, s2c, f"Missing symbol {sym} in symbol_to_chains")

            # Validate events_pit excludes noise & keeps dual timestamps
            pit_lines = [
                json.loads(line)
                for line in (api_root / "events_pit" / "2026-12.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(pit_lines), 4)  # 5 seeded - 1 noise = 4
            for row in pit_lines:
                self.assertIn("published_at", row)
                self.assertIn("captured_at", row)
                self.assertNotIn("推广广告", row["title"])

            # Validate standalone export-api CLI
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["export-api", "--data-dir", str(data_dir), "--out-dir", str(Path(tmp) / "cli_api")])
            self.assertEqual(rc, 0)
            cli_res = json.loads(buf.getvalue())
            self.assertEqual(cli_res["schema_version"], 1)
            self.assertTrue((Path(tmp) / "cli_api" / "manifest.json").is_file())

    def test_phase2_readonly_mcp_local_and_remote_url_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            state_dir = Path(tmp) / "state"
            store = _seed_sample_store(data_dir)
            export_static_api_v1(
                store=store,
                now_dt=datetime(2026, 12, 11, 15, 20, 0, tzinfo=UTC_PLUS_8),
            )
            exported_root = data_dir / "docs" / "api" / "v1"

            # 1) Read-only MCP server over local api_dir
            srv_local = EventRadarMcpServer(
                data_dir=Path(tmp) / "nonexistent_data",
                state_dir=state_dir,
                api_dir=exported_root,
                read_only=True,
            )
            list_resp = srv_local.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert list_resp is not None
            tool_names = [t["name"] for t in list_resp["result"]["tools"]]
            self.assertEqual(
                set(tool_names),
                {
                    "radar_get_pre_open_brief",
                    "radar_get_snapshot",
                    "radar_get_industry_heat",
                    "radar_query_chains",
                    "radar_screen_portfolio_risk",
                    "radar_query_events_pit",
                    "radar_get_pit_stats",
                    "radar_get_ai_judgment",
                    "radar_get_pre_open_forecast",
                },
            )
            # Calling write tool `collect_now` in read-only mode MUST return error
            deny_resp = srv_local.handle_request(
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "collect_now", "arguments": {}}}
            )
            assert deny_resp is not None
            self.assertIn("error", deny_resp)
            self.assertIn("PermissionError", deny_resp["error"]["message"])

            # 2) Pure remote static URL fallback (NO local data_dir, NO local api_dir!)
            fetch_calls: list[str] = []

            def fake_remote_fetch(url: str, timeout: int) -> bytes:
                fetch_calls.append(url)
                prefix = "https://static.example.org/radar/api/v1/"
                self.assertTrue(url.startswith(prefix), f"Unexpected URL: {url}")
                rel = url[len(prefix) :]
                p = exported_root / rel
                if not p.is_file():
                    raise FileNotFoundError(rel)
                return p.read_bytes()

            srv_remote = EventRadarMcpServer(
                data_dir=Path(tmp) / "no_local_repo",
                state_dir=state_dir,
                api_base_url="https://static.example.org/radar",
                read_only=True,
                remote_fetch=fake_remote_fetch,
            )

            def _call(srv: EventRadarMcpServer, req_id: int, tool: str, args: dict) -> dict:
                resp = srv.handle_request(
                    {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": tool, "arguments": args}}
                )
                assert resp is not None
                self.assertNotIn("error", resp, f"Tool {tool} failed: {resp}")
                return json.loads(resp["result"]["content"][0]["text"])

            # Tool 1: radar_get_snapshot (via remote fallback)
            snap = _call(srv_remote, 10, "radar_get_snapshot", {"include_calendar": True})
            self.assertEqual(snap["data_source"], "remote_static_url")
            self.assertEqual(snap["as_of_date"], "2026-12-11")
            self.assertEqual(len(snap["macro_sectors"]), 7)
            self.assertTrue(any("CPI" in c["title"] for c in snap["upcoming_calendar_7d"]))

            # Tool 2: radar_get_industry_heat (served from remote TTL cache; default compact top 10 + legacy full compat)
            prev_fetches = len(fetch_calls)
            heat = _call(srv_remote, 11, "radar_get_industry_heat", {"sort_by": "divergence_abs"})
            self.assertEqual(len(fetch_calls), prev_fetches)  # TTL cache hit!
            self.assertTrue(heat["compact"])
            self.assertEqual(heat["industry_count"], 10)
            self.assertEqual(heat["total_industry_count"], 31)
            self.assertIsNotNone(heat["industries"][0]["divergence"])

            heat_full = _call(
                srv_remote,
                111,
                "radar_get_industry_heat",
                {"sort_by": "divergence_abs", "top_n": 31, "compact": False},
            )
            self.assertFalse(heat_full["compact"])
            self.assertEqual(heat_full["industry_count"], 31)
            self.assertIsNotNone(heat_full["industries"][0]["divergence_score"])

            # Tool 3: radar_query_chains (symbol normalization & chain_id lookup)
            ch_sym = _call(srv_remote, 12, "radar_query_chains", {"symbol": "601138"})
            self.assertEqual(ch_sym["normalized_symbol"], "601138.SH")
            self.assertGreaterEqual(ch_sym["matched_count"], 1)
            ch_full = _call(srv_remote, 13, "radar_query_chains", {"chain_id": "nvidia_ai_chain"})
            self.assertEqual(ch_full["chain"]["chain_id"], "nvidia_ai_chain")
            self.assertGreaterEqual(len(ch_full["chain"]["stages"]), 5)

            # Tool 4: radar_screen_portfolio_risk — hidden cross-SW crowding + direct risk + macro gate
            screen = _call(
                srv_remote,
                14,
                "radar_screen_portfolio_risk",
                {"symbols": ["601138", "300308.SZ", "002837.SZ"], "lookback_days": 7},
            )
            self.assertEqual(screen["normalized_symbols"], ["601138.SH", "300308.SZ", "002837.SZ"])
            # 电子 + 通信 + 机械设备 -> 3 distinct SW industries, ALL concentrated in nvidia_ai_chain!
            self.assertGreaterEqual(len(screen["sw_industry_distribution"]), 3)
            warnings = screen["chain_concentration"]["hidden_crowding_warnings"]
            self.assertTrue(
                any(w["chain_id"] == "nvidia_ai_chain" and len(w["distinct_sw_industries"]) >= 2 for w in warnings),
                f"Expected hidden crowding warning on nvidia_ai_chain, got {warnings}",
            )
            # Direct negative risk alert on 300308.SZ caught
            self.assertGreaterEqual(screen["risk_screening"]["direct_risk_count"], 1)
            self.assertTrue(
                any("300308.SZ" in e.get("matched_symbols", []) for e in screen["risk_screening"]["direct_risk_events"])
            )
            self.assertEqual(screen["overseas_risk_gate"]["indicators"]["ndx"]["pct_chg"], -1.8)
            self.assertTrue(len(screen["upcoming_high_importance_calendar_7d"]) >= 1)

            # Tool 5: radar_query_events_pit — strict PIT cutoff eliminates future 10:00 event!
            pit_res = _call(
                srv_remote,
                15,
                "radar_query_events_pit",
                {
                    "start_date": "2026-12-10",
                    "end_date": "2026-12-14",
                    "as_of_cutoff": "2026-12-10T09:25:00+08:00",
                },
            )
            self.assertTrue(pit_res["pit_clamped"])
            returned_titles = [e["title"] for e in pit_res["events"]]
            self.assertTrue(any("601138.SH" in t for t in returned_titles))
            self.assertFalse(any("300308.SZ" in t for t in returned_titles))
            self.assertFalse(any("002837.SZ" in t for t in returned_titles))

            # Tool 6: radar_get_pit_stats
            stats = _call(srv_remote, 16, "radar_get_pit_stats", {})
            self.assertEqual(stats["schema_version"], 1)
            self.assertIn("anti_misuse_warning", stats)
            self.assertEqual(stats["l2_replay_v2"]["total_samples"], 1)

            # Tool 8: radar_get_pre_open_forecast (via remote api/v1/pre_open_forecast.json)
            fc_res = _call(srv_remote, 17, "radar_get_pre_open_forecast", {"include_all_sw": False})
            self.assertEqual(fc_res["schema_version"], 1)
            self.assertEqual(fc_res["data_source"], "remote_static_url")
            self.assertIn("available", fc_res)

            # Tool 9: radar_get_pre_open_brief (via remote api/v1/pre_open_brief.json)
            brief_res = _call(srv_remote, 18, "radar_get_pre_open_brief", {})
            self.assertTrue(brief_res["available"])
            self.assertEqual(brief_res["data_source"], "remote_static_url")
            self.assertEqual(brief_res["meta"]["as_of_date"], "2026-12-11")
            self.assertFalse(brief_res["meta"]["forecast_ready"])
            self.assertFalse(brief_res["meta"]["ai_judgment_ready"])

            # 3) Verify STDIO loop works end-to-end in read-only mode
            in_buf = io.BytesIO(
                (json.dumps({"jsonrpc": "2.0", "id": 77, "method": "tools/list"}) + "\n").encode("utf-8")
            )
            out_buf = io.BytesIO()
            run_mcp_stdio(
                data_dir=data_dir,
                state_dir=state_dir,
                in_stream=in_buf,
                out_stream=out_buf,
                api_dir=exported_root,
                read_only=True,
            )
            stdio_resp = json.loads(out_buf.getvalue().decode("utf-8").strip())
            self.assertEqual(len(stdio_resp["result"]["tools"]), 9)

            # 4) Verify no-write mode hides & blocks collect_now and factor out_dir writes
            srv_nowrite = EventRadarMcpServer(
                data_dir=data_dir,
                state_dir=state_dir,
                read_only=False,
                allow_write=False,
            )
            nw_list = srv_nowrite.handle_request({"jsonrpc": "2.0", "id": 80, "method": "tools/list"})
            assert nw_list is not None
            nw_names = [t["name"] for t in nw_list["result"]["tools"]]
            self.assertNotIn("collect_now", nw_names)
            self.assertIn("score_replay", nw_names)
            self.assertIn("radar_get_pre_open_forecast", nw_names)
            self.assertIn("radar_get_pre_open_brief", nw_names)
            nw_deny = srv_nowrite.handle_request(
                {"jsonrpc": "2.0", "id": 81, "method": "tools/call", "params": {"name": "collect_now", "arguments": {}}}
            )
            assert nw_deny is not None
            self.assertIn("PermissionError", nw_deny["error"]["message"])
            nw_factor_deny = srv_nowrite.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 82,
                    "method": "tools/call",
                    "params": {"name": "export_quant_factors", "arguments": {"out_dir": str(Path(tmp) / "blocked_out")}},
                }
            )
            assert nw_factor_deny is not None
            self.assertIn("PermissionError", nw_factor_deny["error"]["message"])

    def test_pre_open_brief_export_and_compact_readonly_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            state_dir = Path(tmp) / "state"
            store = _seed_sample_store(data_dir)

            # Add an official 24h disruption risk on 2026-12-11 (within 24h of 2026-12-11T08:35+08:00)
            ev_disrupt, fact_disrupt = _mk_pair(
                source="cninfo:announcements",
                url="https://example.com/disrupt",
                title="某头部上游化工企业(601138.SH)公告：核心装置突发事故临时停产检修",
                snippet="因主装置事故临时停产导致短期断供风险，官方公告披露复产时间待定。",
                published_at="2026-12-11T07:50:00+08:00",
                captured_at="2026-12-11T07:55:00+08:00",
                event_type="risk_negative",
                fact_polarity="negative",
                sectors=["基础化工"],
                linked_targets=["601138.SH", "基础化工"],
                confirmation_level="official",
                is_unexpected=True,
            )
            store.append_l0([ev_disrupt])
            store.append_l1([fact_disrupt], event_dates={ev_disrupt.event_id: ev_disrupt.date_shard()})

            # 1) Missing forecast & AI judgment -> explicit ready=false without error
            export_static_api_v1(
                store=store,
                now_dt=datetime(2026, 12, 11, 8, 25, 0, tzinfo=UTC_PLUS_8),
            )
            api_root = data_dir / "docs" / "api" / "v1"
            brief_missing_path = api_root / "pre_open_brief.json"
            self.assertTrue(brief_missing_path.is_file())
            brief_missing = json.loads(brief_missing_path.read_text(encoding="utf-8"))
            self.assertEqual(
                set(brief_missing.keys()),
                {"meta", "overseas_gate", "forecast_summary", "ai_pre_open_summary", "risk_and_divergence"},
            )
            self.assertFalse(brief_missing["meta"]["forecast_ready"])
            self.assertFalse(brief_missing["meta"]["ai_judgment_ready"])
            self.assertIsNone(brief_missing["meta"]["forecast_generated_at"])
            self.assertIsNone(brief_missing["meta"]["ai_judgment_generated_at"])
            self.assertTrue(brief_missing["meta"]["us_market_closed"])
            self.assertFalse(brief_missing["forecast_summary"]["available"])
            self.assertFalse(brief_missing["ai_pre_open_summary"]["available"])

            # 2) Seed rich pre_open_forecast.json (large 128-day OOS + 27 SW + ledger rows) & matching ai_judgment.json
            rich_fc = {
                "schema_version": "pre_open_forecast.v1",
                "rules_version": "pre_open_forecast_v1",
                "generated_at": "2026-12-11T08:28:10+08:00",
                "as_of_utc8": "2026-12-11T08:28:10+08:00",
                "target_trade_date": "2026-12-11",
                "session_phase": "pre_open_morning",
                "session_badge": "盘前定稿",
                "calibration_mode": "walk_forward_ridge",
                "china_adr_enabled": True,
                "train_days_available": 180,
                "overnight_us_date": "2026-12-10",
                "cn_prev_date": "2026-12-10",
                "summary_zh": "沪深300受隔夜美股回调影响预计小幅低开，盘中关注低开承接修复。",
                "a50_barometer": {"price": 12680.0, "change_pct": 0.35, "trade_date": "2026-12-11"},
                "broad_market": {
                    "primary_key": "CSI300",
                    "primary": {
                        "key": "CSI300",
                        "name": "沪深300",
                        "stance_label": "震荡分化",
                        "gap": {"pred_pct": -0.35, "prob_up_pct": 26.0, "direction": "down", "confidence": "high"},
                        "c2c": {"pred_pct": -0.05, "prob_up_pct": 48.0, "direction": "down", "confidence": "low"},
                        "o2c": {"pred_pct": 0.22, "prob_up_pct": 58.0},
                        "intraday_scenario": {"code": "gap_down_rebound", "label": "低开看承接修复", "hint": "观察开盘前30分钟量能与承接"},
                    },
                    "indices": [
                        {
                            "key": k,
                            "name": nm,
                            "stance_label": "震荡分化",
                            "gap": {"pred_pct": -0.35, "prob_up_pct": 26.0 + i, "direction": "down", "confidence": "high"},
                            "c2c": {"pred_pct": -0.05, "prob_up_pct": 46.0 + i, "direction": "down", "confidence": "low"},
                            "o2c": {"pred_pct": 0.20, "prob_up_pct": 56.0},
                            "intraday_scenario": {"code": "gap_down_rebound", "label": "低开看承接修复", "hint": "低开后观察承接"},
                        }
                        for i, (k, nm) in enumerate(
                            (("CSI300", "沪深300"), ("SHCOMP", "上证指数"), ("CYB", "创业板指"), ("CSI1000", "中证1000"), ("STAR50", "科创50"))
                        )
                    ],
                    "style_preference": {"code": "large_value", "label": "大盘蓝筹/红利防御占优"},
                    "drivers": [
                        {"key": f"drv_{i}", "label": f"量化归因因子{i}", "hint": "详细因子说明" * 8, "raw_pct": -0.5, "contrib_pct": -0.08}
                        for i in range(12)
                    ],
                },
                "sectors": {
                    "super_sectors": [
                        {
                            "id": f"sup_{i}",
                            "name": f"宏观大板块{i}",
                            "style": "defensive" if i < 3 else "growth",
                            "etf_symbol": f"51200{i}.SH",
                            "etf_name": f"板块ETF{i}",
                            "rank": i + 1,
                            "gap_excess_pct": round(0.3 - 0.1 * i, 2),
                            "o2c_excess_pct": round(0.28 - 0.09 * i, 2),
                            "c2c_excess_pct": round(0.45 - 0.14 * i, 2),
                            "fwd3_excess_pct": round(0.60 - 0.16 * i, 2),
                            "sentiment_index": 35.0 - 10.0 * i,
                            "pre_5d_ret_pct": -1.2 + 0.5 * i,
                            "pos_60d_pct": 45.0 + 5.0 * i,
                            "crowded_5d": False,
                            "gap_fade_warning": False,
                            "signal_label": "偏强" if i < 3 else "谨慎",
                            "resonance_label": "外盘与消息共振",
                            "drivers": [{"key": f"d{j}", "label": f"因子{j}", "raw_pct": 0.5, "contrib_pct": 0.05} for j in range(6)],
                            "lead_event": "这是一条用于验证压缩后被剥离的冗长板块领衔新闻描述。" * 5,
                            "lead_url": "https://example.com/lead",
                        }
                        for i in range(7)
                    ],
                    "sw_sectors": [
                        {
                            "id": f"申万行业{i}",
                            "name": f"申万行业{i}",
                            "etf_symbol": f"5150{i:02d}.SH",
                            "rank": i + 1,
                            "gap_excess_pct": round(0.5 - 0.04 * i, 2),
                            "o2c_excess_pct": round(0.4 - 0.03 * i, 2),
                            "c2c_excess_pct": round(0.6 - 0.05 * i, 2),
                            "fwd3_excess_pct": round(0.7 - 0.05 * i, 2),
                            "signal_label": "偏强" if i < 5 else "中性",
                            "resonance_label": "共振",
                            "drivers": [{"key": f"d{j}", "label": f"细分子因子{j}", "raw_pct": 0.2, "contrib_pct": 0.02} for j in range(5)],
                            "lead_event": "申万细分行业冗长背景材料文本。" * 6,
                        }
                        for i in range(27)
                    ],
                    "top_bullish_sw": [
                        {
                            "name": f"申万行业{i}",
                            "etf_symbol": f"5150{i:02d}.SH",
                            "rank": i + 1,
                            "gap_excess_pct": 0.4,
                            "o2c_excess_pct": 0.3,
                            "c2c_excess_pct": 0.5,
                            "fwd3_excess_pct": 0.6,
                            "signal_label": "重点看强",
                            "resonance_label": "共振",
                            "drivers": [{"key": "d", "label": "长归因", "raw_pct": 1.0, "contrib_pct": 0.1}] * 6,
                            "lead_event": "冗余新闻" * 10,
                        }
                        for i in range(5)
                    ],
                    "top_caution_sw": [
                        {
                            "name": f"申万行业{26 - i}",
                            "etf_symbol": f"5150{26 - i:02d}.SH",
                            "rank": 27 - i,
                            "gap_excess_pct": -0.3,
                            "o2c_excess_pct": -0.25,
                            "c2c_excess_pct": -0.4,
                            "fwd3_excess_pct": -0.5,
                            "signal_label": "短期谨慎",
                            "resonance_label": "背离",
                            "drivers": [{"key": "d", "label": "长归因", "raw_pct": -1.0, "contrib_pct": -0.1}] * 6,
                            "lead_event": "冗余新闻" * 10,
                        }
                        for i in range(5)
                    ],
                },
                "oos_scorecard": {
                    "broad_market": {
                        k: {
                            "gap": {"n": 128, "all_hit_pct": 70.3, "high_conf_hit_pct": 81.7, "daily_curve": [{"d": f"2026-07-{j:02d}", "ret": 0.1} for j in range(1, 30)]},
                            "c2c": {"n": 128, "all_hit_pct": 66.4, "high_conf_hit_pct": 70.4, "daily_curve": [{"d": f"2026-07-{j:02d}", "ret": 0.1} for j in range(1, 30)]},
                            "o2c": {"n": 128, "all_hit_pct": 58.1},
                        }
                        for k in ("CSI300", "SHCOMP", "CYB", "CSI1000", "STAR50")
                    },
                    "intraday_path": {"gap_down_rebound_n": 29, "gap_down_rebound_hit_pct": 62.1},
                    "super_sectors": {"gap": {"n_days": 128, "rank_ic": 0.392, "top_beats_bot_pct": 78.9}, "o2c": {"rank_ic": 0.164, "ls_spread_pct": 0.41}, "c2c": {"rank_ic": 0.211}},
                    "sw_sectors": {"gap": {"n_days": 128, "rank_ic": 0.308}, "o2c": {"rank_ic": 0.074, "ls_spread_pct": 0.25}, "c2c": {"rank_ic": 0.12}, "fwd3": {"rank_ic": 0.088}},
                },
                "live_ledger": {
                    "total_recorded": 40,
                    "graded_count": 39,
                    "gap_hit_pct": 71.8,
                    "c2c_hit_pct": 64.1,
                    "sector_ls_mean_pct": 0.36,
                    "sector_win_pct": 61.5,
                    "rows": [{"date": f"2026-11-{d:02d}", "status": "graded", "pred_gap_pct": -0.2, "actual_gap_pct": -0.3, "gap_hit": True} for d in range(1, 31)],
                },
                "disclaimer": "客观量化参考，不构成买卖建议。",
            }
            (data_dir / "views" / "pre_open_forecast.json").write_text(json.dumps(rich_fc, ensure_ascii=False), encoding="utf-8")

            rich_aj = {
                "schema_version": "ai_judgment.v2",
                "date": "2026-12-11",
                "window": "morning",
                "window_label": "盘前研判与白话解读",
                "generated_at": "2026-12-11T08:29:15+08:00",
                "model": "gemini-4-hydrogen",
                "plain_tldr": {
                    "mood_in_one_line": "隔夜美股回调拖累开盘气氛，模型与消息均指向先抑后扬、结构轮动，切忌开盘盲目追高。",
                    "what_matters_most": "算力液冷与高分红板块既有政策及订单催化，也与模型防御轮动一致。",
                    "beginner_reminder": "高开较多的题材先看前半小时承接再判断节奏。",
                },
                "jargon_translator": [
                    {"term": "VIX恐慌指数", "plain_meaning": "衡量美股短期波动预期的温度计。", "why_it_matters": "读数抬升意味着外盘情绪偏谨慎。"},
                ],
                "stance": {
                    "label": "低开分化 · 关注承接",
                    "tone": "warn",
                    "overseas_impact": "隔夜纳指与标普回调且VIX抬升，但A50小幅翻红缓解部分开盘压力。",
                    "confidence_note": "模型与消息在红利防御方向一致，但科技成长短期存在外盘压制与国内订单利好的分歧。",
                },
                "executive_summary": "今日盘前受外盘走弱影响预计小幅低开，但国内订单催化与A50企稳提供承接支撑，结构上留意红利与低位算力。",
                "core_themes": [
                    {
                        "title": "算力液冷与核心硬件",
                        "direction": "重点关注",
                        "horizon": "1~2周中期",
                        "sectors": ["电子", "机械设备"],
                        "plain_takeaway": "液冷机柜订单落地提供独立催化，留意低开承接。",
                        "logic": "算力硬件订单持续落地，与外盘情绪扰动形成预期差。",
                        "risk_note": "若外盘半导体续跌需防冲高回落。",
                    },
                    {
                        "title": "高股息与稳健红利底仓",
                        "direction": "稳健防守",
                        "horizon": "1~2周中期",
                        "sectors": ["银行", "公用事业"],
                        "plain_takeaway": "与量化风格偏向大盘防御一致，波动较小。",
                        "logic": "外盘避险升温时防御风格相对占优。",
                        "risk_note": "成长风格放量反攻时弹性偏弱。",
                    },
                    {
                        "title": "高位题材与受损化工链",
                        "direction": "谨慎留意",
                        "horizon": "1~3天短线",
                        "sectors": ["基础化工"],
                        "plain_takeaway": "核心装置突发停产带来短期供应与情绪扰动。",
                        "logic": "突发停产公告增加短期波动风险，先观察影响范围。",
                        "risk_note": "复产时间尚未明确前不宜贸然博弈。",
                    },
                ],
                "policy_and_catalysts": [
                    {
                        "event": "国内液冷机柜大单落地与AI基建推进",
                        "source_hint": "公开快讯",
                        "plain_impact": "支撑算力基础设施中游环节景气度。",
                        "transmission": "上游散热与机柜部件订单能见度提升，中游交付节奏加快。",
                        "pace": "1~2周持续观察",
                    }
                ],
                "divergence_watch": [
                    {
                        "target": "电子（芯片与算力硬件）",
                        "signal": "消息热但没涨动",
                        "interpretation": "订单消息密集但受外盘回调拖累ETF收跌，需看盘中承接。",
                    }
                ],
                "risk_checklist": [
                    {
                        "level": "high",
                        "title": "美国CPI数据与美股波动",
                        "detail": "未来一周美国CPI即将公布且VIX已升至23.5，外盘风险尚未出清。",
                    }
                ],
                "watchpoints": [
                    {
                        "trigger": "开盘前30分钟沪深300与A50承接",
                        "confirm": "低开后快速收窄跌幅且成交温和放大说明承接有力。",
                        "invalidate": "跌破开盘低点且北向或权重持续走弱则偏谨慎。",
                    }
                ],
            }
            (data_dir / "views" / "ai_judgment.json").write_text(json.dumps(rich_aj, ensure_ascii=False), encoding="utf-8")

            # Re-export api/v1 with full forecast & AI judgment ready
            exp_res = export_static_api_v1(
                store=store,
                now_dt=datetime(2026, 12, 11, 8, 30, 0, tzinfo=UTC_PLUS_8),
            )
            brief_bytes = (api_root / "pre_open_brief.json").read_bytes()
            self.assertLessEqual(len(brief_bytes), 6144, f"pre_open_brief.json exceeded 6 KB: {len(brief_bytes)} bytes")
            self.assertEqual(exp_res["pre_open_brief_bytes"], len(brief_bytes))

            manifest = json.loads((api_root / "manifest.json").read_text(encoding="utf-8"))
            self.assertIn("pre_open_brief.json", manifest["files"])
            self.assertEqual(manifest["files"]["pre_open_brief.json"]["bytes"], len(brief_bytes))

            brief = json.loads(brief_bytes.decode("utf-8"))
            self.assertEqual(
                set(brief.keys()),
                {"meta", "overseas_gate", "forecast_summary", "ai_pre_open_summary", "risk_and_divergence"},
            )
            self.assertTrue(brief["meta"]["forecast_ready"])
            self.assertTrue(brief["meta"]["ai_judgment_ready"])
            self.assertEqual(brief["meta"]["forecast_generated_at"], "2026-12-11T08:28:10+08:00")
            self.assertEqual(brief["meta"]["ai_judgment_generated_at"], "2026-12-11T08:29:15+08:00")
            self.assertEqual(len(brief["forecast_summary"]["indices"]), 5)
            self.assertEqual(len(brief["forecast_summary"]["macro_top3"]), 3)
            self.assertEqual(len(brief["forecast_summary"]["macro_bottom3"]), 3)
            self.assertEqual(len(brief["forecast_summary"]["sw_top5"]), 5)
            self.assertEqual(len(brief["forecast_summary"]["sw_bottom5"]), 5)
            self.assertIsInstance(brief["forecast_summary"]["oos_summary"], str)
            self.assertNotIn("daily_curve", json.dumps(brief["forecast_summary"], ensure_ascii=False))
            self.assertNotIn("rows", brief["forecast_summary"])
            self.assertTrue(brief["ai_pre_open_summary"]["available"])
            self.assertTrue(brief["ai_pre_open_summary"]["tldr"])
            self.assertTrue(len(brief["ai_pre_open_summary"]["intraday_checklist"]) >= 1)

            rad = brief["risk_and_divergence"]
            self.assertTrue(len(rad["top_divergent_industries"]) >= 1)
            self.assertEqual(
                set(rad["top_divergent_industries"][0].keys()),
                {"sw_name", "etf_pct_chg", "heat_multiplier", "divergence"},
            )
            self.assertTrue(any("停产" in r["title"] for r in rad["recent_24h_risks"]))
            for r in rad["recent_24h_risks"]:
                self.assertIn("published_at", r)
                self.assertIn("captured_at", r)
            self.assertTrue(any("CPI" in c["title"] for c in rad["high_importance_calendar_7d"]))

            # 3) Test MCP read-only tools: radar_get_pre_open_brief, compact vs full industry_heat, forecast, portfolio_risk
            srv = EventRadarMcpServer(
                data_dir=Path(tmp) / "nonexistent",
                state_dir=state_dir,
                api_dir=api_root,
                read_only=True,
            )

            def _call_raw(tool: str, args: dict) -> tuple[str, dict]:
                resp = srv.handle_request(
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
                )
                assert resp is not None
                self.assertNotIn("error", resp, f"{tool} failed: {resp}")
                txt = resp["result"]["content"][0]["text"]
                return txt, json.loads(txt)

            # 3a. radar_get_pre_open_brief (available & graceful missing fallback)
            brief_txt, brief_mcp = _call_raw("radar_get_pre_open_brief", {})
            self.assertTrue(brief_mcp["available"])
            self.assertLessEqual(len(brief_txt.encode("utf-8")), 6400)

            srv_missing = EventRadarMcpServer(
                data_dir=Path(tmp) / "empty_data",
                state_dir=state_dir,
                api_dir=Path(tmp) / "empty_api",
                read_only=True,
            )
            miss_resp = srv_missing.handle_request(
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "radar_get_pre_open_brief", "arguments": {}}}
            )
            assert miss_resp is not None
            self.assertNotIn("error", miss_resp)
            miss_obj = json.loads(miss_resp["result"]["content"][0]["text"])
            self.assertFalse(miss_obj["available"])
            self.assertTrue(miss_obj["missing_reason"])

            # 3b. radar_get_industry_heat(top_n=5, compact=True) vs full (top_n=31, compact=False)
            heat_c_txt, heat_c = _call_raw("radar_get_industry_heat", {"top_n": 5, "compact": True})
            heat_f_txt, heat_f = _call_raw("radar_get_industry_heat", {"top_n": 31, "compact": False})
            self.assertEqual(heat_c["industry_count"], 5)
            self.assertEqual(heat_c["total_industry_count"], 31)
            self.assertEqual(heat_f["industry_count"], 31)
            self.assertLess(len(heat_c_txt.encode("utf-8")), 12 * 1024)
            self.assertLess(len(heat_c_txt.encode("utf-8")), len(heat_f_txt.encode("utf-8")) // 3)
            c_row0 = heat_c["industries"][0]
            for req_k in ("sw_name", "sw_code", "etf_symbol", "etf_name", "etf_pct_chg", "heat_multiplier", "sentiment", "divergence", "event_count", "top_titles"):
                self.assertIn(req_k, c_row0)
            self.assertLessEqual(len(c_row0["top_titles"]), 2)
            self.assertIn("top_events", heat_f["industries"][0])
            self.assertIn("divergence_score", heat_f["industries"][0])

            # 3c. radar_get_pre_open_forecast(compact=True) vs compact=False
            fc_c_txt, fc_c = _call_raw("radar_get_pre_open_forecast", {"compact": True})
            fc_f_txt, fc_f = _call_raw("radar_get_pre_open_forecast", {"compact": False})
            self.assertLess(len(fc_c_txt.encode("utf-8")), 15 * 1024)
            self.assertLess(len(fc_c_txt.encode("utf-8")), len(fc_f_txt.encode("utf-8")) // 2)
            self.assertEqual(len(fc_c["forecast"]["broad_market"]["indices"]), 5)
            self.assertEqual(len(fc_c["forecast"]["sectors"]["super_sectors"]), 7)
            self.assertNotIn("sw_sectors", fc_c["forecast"]["sectors"])
            self.assertNotIn("rows", fc_c["forecast"]["live_ledger"])
            self.assertNotIn("daily_curve", fc_c_txt)
            # compact=False preserves complete original object including sw_sectors & ledger rows
            self.assertEqual(len(fc_f["forecast"]["sectors"]["sw_sectors"]), 27)
            self.assertEqual(len(fc_f["forecast"]["live_ledger"]["rows"]), 30)

            # 3d. radar_screen_portfolio_risk(compact=True) vs compact=False
            pr_c_txt, pr_c = _call_raw(
                "radar_screen_portfolio_risk",
                {"symbols": ["601138.SH", "300308.SZ", "002837.SZ"], "lookback_days": 7, "compact": True},
            )
            pr_f_txt, pr_f = _call_raw(
                "radar_screen_portfolio_risk",
                {"symbols": ["601138.SH", "300308.SZ", "002837.SZ"], "lookback_days": 7, "compact": False},
            )
            self.assertTrue(pr_c["compact"])
            self.assertFalse(pr_f["compact"])
            self.assertLess(len(pr_c_txt.encode("utf-8")), len(pr_f_txt.encode("utf-8")))
            self.assertGreaterEqual(len(pr_c["risk_screening"]["direct_risk_events"]), 1)
            self.assertEqual(
                set(pr_c["risk_screening"]["direct_risk_events"][0].keys()),
                {"event_id", "title", "event_type", "confirmation_level", "published_at", "captured_at", "matched_symbols"},
            )
            self.assertIn("summary", pr_f["risk_screening"]["direct_risk_events"][0])

    def test_resolve_mcp_runtime_config_and_native_launcher(self) -> None:
        import shutil

        root = Path(__file__).resolve().parents[1]
        launcher = root / "scripts" / "run_mcp.py"
        self.assertTrue(launcher.is_file())
        self.assertTrue(bool(launcher.stat().st_mode & stat.S_IXUSR), "scripts/run_mcp.py must be executable (0755)")

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            state_dir = Path(tmp) / "state"
            plugin_data = Path(tmp) / "plugin_data"
            store = JsonlArchiveStore(data_dir=data_dir)
            ev, fact = _mk_pair(
                source="cninfo:announcements",
                url="https://static.cninfo.com.cn/finalpage/2026-12-10/601138.PDF",
                title="工业富联(601138.SH)公告：AI服务器订单落地",
                snippet="工业富联宣布新增AI服务器订单。",
                published_at="2026-12-10T08:10:00+08:00",
                captured_at="2026-12-10T08:12:00+08:00",
                event_type="major_order",
                fact_polarity="positive",
                sectors=["电子"],
                linked_targets=["601138.SH", "电子"],
            )
            store.append_l0([ev])
            store.append_l1([fact], event_dates={ev.event_id: ev.captured_at[:10]})
            export_static_api_v1(store=store, now_dt=datetime(2026, 12, 11, 10, 0, tzinfo=UTC_PLUS_8))
            api_dir = data_dir / "docs" / "api" / "v1"

            # Case 1: HTTPS URL auto-switches to read_only (9 radar_* tools)
            cfg_url = resolve_mcp_runtime_config(
                data_source="https://example.github.io/radar-data/api/v1",
                auto_source=True,
                allow_write=False,
                plugin_data_dir=plugin_data,
            )
            self.assertTrue(cfg_url["read_only"])
            self.assertFalse(cfg_url["allow_write"])
            self.assertEqual(cfg_url["api_base_url"], "https://example.github.io/radar-data/api/v1")
            self.assertEqual(cfg_url["state_dir"], plugin_data / "state")

            # Case 2: Standalone api/v1 directory auto-switches to read_only
            cfg_api = resolve_mcp_runtime_config(
                data_source=str(api_dir),
                auto_source=True,
                allow_write=False,
            )
            self.assertTrue(cfg_api["read_only"])
            self.assertEqual(cfg_api["api_dir"], api_dir)

            # Case 3: Full local data repo enables all non-write archive + radar_* tools
            cfg_local = resolve_mcp_runtime_config(
                data_source=str(data_dir),
                auto_source=True,
                allow_write=False,
            )
            self.assertFalse(cfg_local["read_only"])
            self.assertFalse(cfg_local["allow_write"])
            self.assertEqual(cfg_local["data_dir"], data_dir)

            # Case 4: Unexpanded ${VAR} placeholder safely ignored -> read_only fallback
            cfg_unexpanded = resolve_mcp_runtime_config(
                data_source="${EVENT_RADAR_DATA_SOURCE}",
                state_dir="${PLUGIN_DATA}/state",
                auto_source=True,
                allow_write=False,
                plugin_data_dir=plugin_data,
            )
            self.assertTrue(cfg_unexpanded["read_only"])
            self.assertEqual(cfg_unexpanded["state_dir"], plugin_data / "state")

            # Case 5: Subprocess launch from an unrelated working directory WITHOUT PYTHONPATH
            clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            clean_env["EVENT_RADAR_DATA_SOURCE"] = str(api_dir)
            clean_env["EVENT_RADAR_STATE_DIR"] = str(state_dir)
            req_payload = (
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                + "\n"
                + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                + "\n"
                + json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "radar_get_pre_open_brief", "arguments": {}},
                    }
                )
                + "\n"
            )
            launch_cmds = [[sys.executable, str(launcher), "--auto-source", "--no-write"]]
            uv_bin = shutil.which("uv")
            if uv_bin:
                launch_cmds.append([uv_bin, "run", "--no-project", "python", str(launcher), "--auto-source", "--no-write"])
            for cmd in launch_cmds:
                proc = subprocess.run(
                    cmd,
                    input=req_payload,
                    text=True,
                    capture_output=True,
                    cwd=tmp,
                    env=clean_env,
                    timeout=20,
                    check=True,
                )
                lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
                self.assertEqual(len(lines), 3)
                self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "event-radar")
                self.assertEqual(len(lines[1]["result"]["tools"]), 9)
                brief_payload = json.loads(lines[2]["result"]["content"][0]["text"])
                self.assertTrue(brief_payload["available"])
                self.assertEqual(brief_payload["meta"]["schema_version"], 1)

    def test_plugin_manifests_valid_and_sanitized(self) -> None:
        root = Path(__file__).resolve().parents[1]
        guard = SecretLeakGuard()

        # 1) Official Antigravity native plugin.json schema checks (`additionalProperties: false`)
        plugin_txt = (root / "plugin.json").read_text(encoding="utf-8")
        assert_safe_public_export(plugin_txt, guard=guard, context="plugin.json")
        plugin = json.loads(plugin_txt)
        allowed_plugin_keys = {
            "$schema",
            "name",
            "displayName",
            "description",
            "version",
            "disabled",
            "logo",
            "suggestedPrompts",
            "skills",
            "author",
            "homepage",
            "repository",
            "license",
            "keywords",
            "extensions",
        }
        self.assertTrue(set(plugin.keys()).issubset(allowed_plugin_keys), f"Disallowed keys: {set(plugin) - allowed_plugin_keys}")
        self.assertEqual(plugin.get("$schema"), "https://antigravity.google/schemas/v1/plugin.json")
        self.assertRegex(plugin["name"], r"^[a-z0-9]+(-[a-z0-9]+)*$")
        self.assertTrue(plugin.get("displayName"))
        self.assertTrue(plugin.get("version"))
        self.assertLessEqual(len(plugin.get("suggestedPrompts") or []), 3)
        logo_path = root / plugin["logo"]
        self.assertTrue(logo_path.is_file(), f"Missing plugin logo: {logo_path}")
        self.assertTrue(logo_path.read_text(encoding="utf-8").lstrip().startswith("<svg"))

        # 2) Native mcp_config.json checks (cross-platform uv launcher, PLUGIN_ROOT, server-scoped variables)
        mcp_txt = (root / "mcp_config.json").read_text(encoding="utf-8")
        assert_safe_public_export(mcp_txt, guard=guard, context="mcp_config.json")
        mcp_cfg = json.loads(mcp_txt)
        self.assertIn("mcpServers", mcp_cfg)
        self.assertNotIn("variables", mcp_cfg)  # variables MUST live inside server entry
        srv_cfg = mcp_cfg["mcpServers"]["event-radar"]
        self.assertEqual(srv_cfg["command"], "uv")
        self.assertEqual(
            srv_cfg["args"],
            [
                "run",
                "--no-project",
                "python",
                "${PLUGIN_ROOT}/scripts/run_mcp.py",
                "--auto-source",
                "--no-write",
            ],
        )
        self.assertNotIn("PLUGIN_ROOT", srv_cfg.get("env", {}))
        self.assertNotIn("PLUGIN_DATA", srv_cfg.get("env", {}))
        self.assertTrue(any(v.get("name") == "EVENT_RADAR_DATA_SOURCE" for v in srv_cfg.get("variables", [])))

        # 3) Standalone manual mcp_config.example.json preserves uv + python3 + Windows python alternatives
        ex_txt = (root / "mcp_config.example.json").read_text(encoding="utf-8")
        assert_safe_public_export(ex_txt, guard=guard, context="mcp_config.example.json")
        ex_cfg = json.loads(ex_txt)
        self.assertIn("mcpServers", ex_cfg)
        cmds = {v.get("command") for v in ex_cfg["mcpServers"].values()}
        self.assertTrue({"uv", "python3", "python"}.issubset(cmds))

        # 4) Native Antigravity skill, reference, rule, and agent components
        skill_txt = (root / "skills" / "event-radar" / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(re.search(r"(?m)^name:\s*event-radar\s*$", skill_txt))
        self.assertTrue((root / "skills" / "event-radar" / "references" / "workflows.md").is_file())

        rule_txt = (root / "rules" / "event-radar.md").read_text(encoding="utf-8")
        self.assertTrue(re.search(r"(?m)^trigger:\s*model_decision\s*$", rule_txt))

        agent_txt = (root / "agents" / "event-radar-analyst.md").read_text(encoding="utf-8")
        self.assertTrue(re.search(r"(?m)^name:\s*event-radar-analyst\s*$", agent_txt))
        self.assertTrue(re.search(r"(?m)^inheritMcp:\s*true\s*$", agent_txt))


if __name__ == "__main__":
    unittest.main()
