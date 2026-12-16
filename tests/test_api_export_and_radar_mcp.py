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

            # Tool 2: radar_get_industry_heat (served from remote TTL cache!)
            prev_fetches = len(fetch_calls)
            heat = _call(srv_remote, 11, "radar_get_industry_heat", {"sort_by": "divergence_abs"})
            self.assertEqual(len(fetch_calls), prev_fetches)  # TTL cache hit!
            self.assertEqual(heat["industry_count"], 31)
            self.assertIsNotNone(heat["industries"][0]["divergence_score"])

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
            self.assertEqual(len(stdio_resp["result"]["tools"]), 8)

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

    def test_resolve_mcp_runtime_config_and_native_launcher(self) -> None:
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

            # Case 1: HTTPS URL auto-switches to read_only (8 radar_* tools)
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
                        "params": {"name": "radar_get_pre_open_forecast", "arguments": {}},
                    }
                )
                + "\n"
            )
            proc = subprocess.run(
                [sys.executable, str(launcher), "--auto-source", "--no-write"],
                input=req_payload,
                text=True,
                capture_output=True,
                cwd=tmp,
                env=clean_env,
                timeout=15,
                check=True,
            )
            lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "event-radar")
            self.assertEqual(len(lines[1]["result"]["tools"]), 8)
            fc_payload = json.loads(lines[2]["result"]["content"][0]["text"])
            self.assertEqual(fc_payload["schema_version"], 1)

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

        # 2) Native mcp_config.json checks (PLUGIN_ROOT, PLUGIN_DATA, server-scoped variables)
        mcp_txt = (root / "mcp_config.json").read_text(encoding="utf-8")
        assert_safe_public_export(mcp_txt, guard=guard, context="mcp_config.json")
        mcp_cfg = json.loads(mcp_txt)
        self.assertIn("mcpServers", mcp_cfg)
        self.assertNotIn("variables", mcp_cfg)  # variables MUST live inside server entry
        srv_cfg = mcp_cfg["mcpServers"]["event-radar"]
        self.assertEqual(srv_cfg["command"], "python3")
        self.assertTrue(any("${PLUGIN_ROOT}/scripts/run_mcp.py" in a for a in srv_cfg["args"]))
        self.assertNotIn("PLUGIN_ROOT", srv_cfg.get("env", {}))
        self.assertNotIn("PLUGIN_DATA", srv_cfg.get("env", {}))
        self.assertTrue(any(v.get("name") == "EVENT_RADAR_DATA_SOURCE" for v in srv_cfg.get("variables", [])))

        # 3) Standalone manual mcp_config.example.json remains valid & sanitized
        ex_txt = (root / "mcp_config.example.json").read_text(encoding="utf-8")
        assert_safe_public_export(ex_txt, guard=guard, context="mcp_config.example.json")
        self.assertIn("mcpServers", json.loads(ex_txt))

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
