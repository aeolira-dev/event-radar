"""Offline tests for PIT quant factor panels, verifiable-timestamp backfill, scoring v2 RankIC & decay curves."""

from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from event_radar.backfill import run_historical_backfill
from event_radar.cli import main as cli_main
from event_radar.factors import (
    SECTOR_FACTOR_COLUMNS,
    STOCK_FACTOR_COLUMNS,
    build_quant_factor_panels,
    write_factor_table,
)
from event_radar.mcp_server import EventRadarMcpServer
from event_radar.models import L0Event, L1Fact, L2ImpulseRecord, RawFeedItem
from event_radar.scoring import (
    compute_empirical_decay_curves,
    compute_ic_stats,
    format_decay_curve_markdown,
    run_score_replay,
)
from event_radar.storage import JsonlArchiveStore


def _make_event_and_fact(
    *,
    source: str,
    url: str,
    title: str,
    snippet: str,
    published_at: str,
    captured_at: str,
    event_type: str,
    fact_polarity: str,
    sectors: list[str],
    linked_targets: list[str],
    confirmation_level: str = "official",
    is_unexpected: bool = True,
    a_share_link_level: str = "direct_company",
    impact_scope: str = "company",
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
        a_share_link_level=a_share_link_level,
        linked_targets=linked_targets,
        entities=[],
        key_numbers=[],
        fact_summary=title,
        is_unexpected=is_unexpected,
        is_noise=False,
        fact_polarity=fact_polarity,
        confirmation_level=confirmation_level,
        impact_scope=impact_scope,
        sectors=sectors,
    )
    return ev, fact


class TestQuantFactorsAndBackfill(unittest.TestCase):
    def test_strict_pit_cutoff_and_sector_stock_panels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            store = JsonlArchiveStore(data_dir=data_dir)

            # Event 1: visible before 2026-12-10 09:25 pre_open cutoff (earnings blockbuster for 688981.SH)
            ev1, f1 = _make_event_and_fact(
                source="em:earnings_preannounce",
                url="https://example.com/e1",
                title="中芯国际(688981.SH)预计2026年净利润同比增长120%，超预期大幅预增",
                snippet="净利润预计同比大增120%，晶圆产能满载",
                published_at="2026-12-09T20:00:00+08:00",
                captured_at="2026-12-09T20:05:00+08:00",
                event_type="earnings_surprise",
                fact_polarity="positive",
                sectors=["电子"],
                linked_targets=["688981.SH", "电子"],
            )
            # Event 2: captured at 2026-12-10 09:26:00 -> MUST NOT be visible in 2026-12-10 pre_open,
            # MUST be visible in 2026-12-10 post_close and 2026-12-11 pre_open!
            ev2, f2 = _make_event_and_fact(
                source="cninfo:announcements",
                url="https://example.com/e2",
                title="示例公司(300308.SZ)收到证监会立案调查告知书",
                snippet="因涉嫌信息披露违法违规被证监会立案调查",
                published_at="2026-12-10T09:26:00+08:00",
                captured_at="2026-12-10T09:26:00+08:00",
                event_type="risk_negative",
                fact_polarity="negative",
                sectors=["通信"],
                linked_targets=["300308.SZ", "通信"],
                confirmation_level="official",
            )
            # Event 3: captured at 2026-12-10 15:01:00 -> MUST NOT be visible in 2026-12-10 post_close!
            ev3, f3 = _make_event_and_fact(
                source="flash:cls",
                url="https://example.com/e3",
                title="英伟达GB300服务器AI机柜订单大幅上修，富士康产能满载",
                snippet="AI服务器算力机柜需求大增",
                published_at="2026-12-10T15:01:00+08:00",
                captured_at="2026-12-10T15:01:00+08:00",
                event_type="major_order",
                fact_polarity="positive",
                sectors=["通信"],
                linked_targets=["通信"],
                confirmation_level="media_reported",
                a_share_link_level="core_supply_chain",
                impact_scope="industry",
                model_version="rule-fallback-v2",
            )
            # Event 4: backfill event on 2026-12-08 to verify include_backfill toggle
            ev4, f4 = _make_event_and_fact(
                source="backfill:em:buyback",
                url="https://example.com/e4",
                title="宁德时代(300750.SZ)拟回购30亿元股份",
                snippet="实施大额回购",
                published_at="2026-12-08T20:00:00+08:00",
                captured_at="2026-12-08T20:00:00+08:00",
                event_type="capital_action",
                fact_polarity="positive",
                sectors=["电力设备"],
                linked_targets=["300750.SZ", "电力设备"],
            )

            store.append_l0([ev1, ev2, ev3, ev4])
            store.append_l1(
                [f1, f2, f3, f4],
                event_dates={
                    ev1.event_id: ev1.date_shard(),
                    ev2.event_id: ev2.date_shard(),
                    ev3.event_id: ev3.date_shard(),
                    ev4.event_id: ev4.date_shard(),
                },
            )

            # Provide strict PIT price_history bars for ETF_159997.SZ (电子) & CSI300
            price_history = {
                "ETF_159997.SZ": [
                    {"d": "2026-12-02", "c": 1.00},
                    {"d": "2026-12-03", "c": 1.01},
                    {"d": "2026-12-04", "c": 1.02},
                    {"d": "2026-12-07", "c": 1.03},
                    {"d": "2026-12-08", "c": 1.04},
                    {"d": "2026-12-09", "c": 1.05},  # pre_5d for 2026-12-10 = 1.05/1.00 - 1 = +5.0%
                    {"d": "2026-12-10", "c": 1.20},  # future close MUST NOT leak into 2026-12-10 pre_5d!
                ],
                "CSI300": [
                    {"d": "2026-12-02", "c": 4000.0},
                    {"d": "2026-12-03", "c": 4010.0},
                    {"d": "2026-12-04", "c": 4020.0},
                    {"d": "2026-12-07", "c": 4030.0},
                    {"d": "2026-12-08", "c": 4040.0},
                    {"d": "2026-12-09", "c": 4080.0},
                    {"d": "2026-12-10", "c": 4500.0},
                ],
            }

            # 1) Pre-open panel on 2026-12-10..2026-12-11
            pre = build_quant_factor_panels(
                store,
                date_from="2026-12-10",
                date_to="2026-12-11",
                cutoff="pre_open",
                price_history=price_history,
            )
            self.assertEqual(pre["trade_dates"], ["2026-12-10", "2026-12-11"])

            sec_10 = {r["sector"]: r for r in pre["sector_rows"] if r["trade_date"] == "2026-12-10"}
            # Balanced panel: 31 SW sectors + 宏观大盘 = 32 rows/day
            self.assertGreaterEqual(len(sec_10), 32)
            # Cross-sectional Z-score across SW sectors has mean ~ 0
            sw_z = [r["sent_cs_z"] for k, r in sec_10.items() if k != "宏观大盘"]
            self.assertAlmostEqual(sum(sw_z) / len(sw_z), 0.0, places=2)
            # 电子 saw ev1 -> positive sentiment and strict PIT pre_5d = +5.0% (NOT using 12-10 close 1.20!)
            self.assertGreater(sec_10["电子"]["sent_index"], 0.0)
            self.assertGreater(sec_10["电子"]["sent_cs_z"], 1.0)
            self.assertAlmostEqual(sec_10["电子"]["pre_5d_etf_ret_pct"], 5.0, places=2)
            # 通信 MUST NOT have seen ev2 (09:26) yet at 2026-12-10 09:25 pre_open!
            self.assertEqual(sec_10["通信"]["event_count"], 0)

            stk_10 = {r["ts_code"]: r for r in pre["stock_rows"] if r["trade_date"] == "2026-12-10"}
            self.assertIn("688981.SH", stk_10)
            self.assertGreater(stk_10["688981.SH"]["direct_event_score"], 0.0)
            self.assertGreater(stk_10["688981.SH"]["struct_earnings_score"], 0.0)
            self.assertNotIn("300308.SZ", stk_10)  # ev2 not visible yet!

            # On 2026-12-11 pre_open, BOTH ev2 (risk_veto) and ev3 (supply-chain spillover to 601138.SH) are visible!
            stk_11 = {r["ts_code"]: r for r in pre["stock_rows"] if r["trade_date"] == "2026-12-11"}
            self.assertIn("300308.SZ", stk_11)
            self.assertEqual(stk_11["300308.SZ"]["has_official_risk"], 1)
            self.assertGreater(stk_11["300308.SZ"]["risk_veto_score"], 0.0)
            self.assertIn("601138.SH", stk_11)
            self.assertGreater(stk_11["601138.SH"]["supply_chain_spillover"], 0.0)

            # 2) Post-close panel on 2026-12-10: sees ev2 (09:26), MUST NOT see ev3 (15:01)!
            post = build_quant_factor_panels(
                store,
                date_from="2026-12-10",
                date_to="2026-12-10",
                cutoff="post_close",
                price_history=price_history,
            )
            stk_10_post = {r["ts_code"]: r for r in post["stock_rows"] if r["trade_date"] == "2026-12-10"}
            self.assertIn("300308.SZ", stk_10_post)
            self.assertNotIn("601138.SH", stk_10_post)  # ev3 was at 15:01 > 15:00!

            # 3) include_backfill=False excludes 300750.SZ (from backfill:em:buyback)
            no_bf = build_quant_factor_panels(
                store,
                date_from="2026-12-10",
                date_to="2026-12-10",
                cutoff="pre_open",
                include_backfill=False,
            )
            stk_no_bf = {r["ts_code"] for r in no_bf["stock_rows"]}
            self.assertNotIn("300750.SZ", stk_no_bf)
            self.assertIn("300750.SZ", stk_10)

            # 4) CSV & JSONL writers + CLI export-factors + MCP export_quant_factors
            out_dir = Path(tmp) / "factors_out"
            sec_csv = write_factor_table(pre["sector_rows"], SECTOR_FACTOR_COLUMNS, out_dir / "sec.csv", fmt="csv")
            with sec_csv.open("r", encoding="utf-8") as fh:
                reader = csv.DictReader(fh)
                self.assertEqual(tuple(reader.fieldnames or ()), SECTOR_FACTOR_COLUMNS)
                rows_read = list(reader)
                self.assertEqual(len(rows_read), len(pre["sector_rows"]))

            stk_jsonl = write_factor_table(pre["stock_rows"], STOCK_FACTOR_COLUMNS, out_dir / "stk.jsonl", fmt="jsonl")
            lines = [json.loads(line) for line in stk_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(lines), len(pre["stock_rows"]))

            cli_out = io.StringIO()
            with redirect_stdout(cli_out):
                rc = cli_main(
                    [
                        "export-factors",
                        "--data-dir",
                        str(data_dir),
                        "--out-dir",
                        str(out_dir / "cli"),
                        "--date-from",
                        "2026-12-10",
                        "--date-to",
                        "2026-12-11",
                        "--cutoff",
                        "pre_open",
                    ]
                )
            self.assertEqual(rc, 0)
            cli_payload = json.loads(cli_out.getvalue())
            self.assertTrue(Path(cli_payload["files"]["sector"]).is_file())
            self.assertTrue(Path(cli_payload["files"]["stock"]).is_file())

            # MCP export_quant_factors
            srv = EventRadarMcpServer(data_dir=data_dir, state_dir=Path(tmp) / "state")
            resp = srv.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 42,
                    "method": "tools/call",
                    "params": {
                        "name": "export_quant_factors",
                        "arguments": {
                            "date_from": "2026-12-10",
                            "date_to": "2026-12-11",
                            "cutoff": "pre_open",
                            "out_dir": str(out_dir / "mcp"),
                            "format": "jsonl",
                        },
                    },
                }
            )
            assert resp is not None
            mcp_data = json.loads(resp["result"]["content"][0]["text"])
            self.assertEqual(mcp_data["latest_trade_date"], "2026-12-11")
            self.assertTrue(any(s["ts_code"] == "300308.SZ" for s in mcp_data["latest_risk_vetoed_stocks"]))
            self.assertTrue(Path(mcp_data["written_files"]["sector"]).is_file())

    def test_verifiable_historical_backfill_pit_and_idempotent(self) -> None:
        def fake_http(url: str, headers: dict[str, str], data: bytes | None, timeout: int) -> bytes:
            if "RPT_PUBLIC_OP_NEWPREDICT" in url:
                return json.dumps(
                    {
                        "result": {
                            "data": [
                                {
                                    "SECUCODE": "688981.SH",
                                    "SECURITY_NAME_ABBR": "中芯国际",
                                    "NOTICE_DATE": "2026-12-03 00:00:00",
                                    "REPORT_DATE": "2026-12-31 00:00:00",
                                    "PREDICT_TYPE": "预增",
                                    "ADD_AMP_LOWER": 80.0,
                                    "ADD_AMP_UPPER": 120.0,
                                    "PREDICT_AMT_LOWER": 5e9,
                                    "PREDICT_AMT_UPPER": 6e9,
                                }
                            ]
                        }
                    }
                ).encode("utf-8")
            if "RPTA_RZRQ_LSHJ" in url:
                return json.dumps(
                    {
                        "result": {
                            "data": [
                                {"DIM_DATE": "2026-12-02 00:00:00", "RZYE": 1.80e12, "RZYEZB": 2.45},
                                {"DIM_DATE": "2026-12-03 00:00:00", "RZYE": 1.815e12, "RZYEZB": 2.50},
                            ]
                        }
                    }
                ).encode("utf-8")
            if "reportapi.eastmoney.com" in url:
                if "ratingChange=0" in url:
                    return json.dumps(
                        {
                            "data": [
                                {
                                    "stockCode": "300308",
                                    "stockName": "中际旭创",
                                    "publishDate": "2026-12-03 00:00:00",
                                    "ratingChange": 0,
                                    "orgSName": "中信证券",
                                    "emRatingName": "买入",
                                    "predictThisYearEps": 5.2,
                                    "predictNextYearEps": 7.1,
                                    "title": "800G光模块放量上调评级",
                                },
                                {
                                    "stockCode": "300308",
                                    "stockName": "中际旭创",
                                    "publishDate": "2026-12-03 00:00:00",
                                    "ratingChange": 0,
                                    "orgSName": "中金公司",
                                    "emRatingName": "买入",
                                    "predictThisYearEps": 5.3,
                                    "predictNextYearEps": 7.2,
                                    "title": "AI算力拉动光模块景气",
                                },
                            ]
                        }
                    ).encode("utf-8")
                return json.dumps({"data": []}).encode("utf-8")
            if "cninfo.com.cn" in url:
                # 2026-12-03 00:00:00+08:00 in epoch ms = 1796227200000 -> must stamp conservatively at 20:00:00+08:00!
                return json.dumps(
                    {
                        "announcements": [
                            {
                                "secCode": "002475",
                                "secName": "立讯精密",
                                "announcementId": "12345678",
                                "announcementTitle": "关于签订重大战略合作订单合同的公告",
                                "announcementTime": 1796227200000,
                            }
                        ]
                    }
                ).encode("utf-8")
            return json.dumps({}).encode("utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(data_dir=Path(tmp) / "data")
            res1 = run_historical_backfill(
                store,
                date_from="2026-12-01",
                date_to="2026-12-05",
                sources=["em_earnings", "em_margin", "em_research", "cninfo"],
                http_fetch=fake_http,
                max_pages=2,
            )
            # 1 earnings + 1 margin + 1 aggregated research (2 brokers merged!) + 1 cninfo (deduped across szse/sse)
            self.assertEqual(res1["l0_written"], 4)
            self.assertEqual(res1["l1_written"], 4)

            l0s = list(store.iter_l0())
            self.assertEqual(len(l0s), 4)
            for ev in l0s:
                self.assertTrue(ev.source.startswith("backfill:"))
                # Conservative PIT timestamp >= 20:00:00+08:00 so T1 is strictly next trading day
                self.assertGreaterEqual(ev.captured_at[11:16], "20:00")

            # Verify 2-broker research aggregation
            res_ev = [e for e in l0s if e.source == "backfill:em:research_rating"][0]
            self.assertIn("中信证券", res_ev.snippet)
            self.assertIn("中金公司", res_ev.snippet)
            res_l1 = [f for f in store.iter_l1() if f.event_id == res_ev.event_id][0]
            self.assertIn("2家券商", res_l1.key_numbers)

            # Second run MUST be 100% idempotent
            res2 = run_historical_backfill(
                store,
                date_from="2026-12-01",
                date_to="2026-12-05",
                sources=["em_earnings", "em_margin", "em_research", "cninfo"],
                http_fetch=fake_http,
                max_pages=2,
            )
            self.assertEqual(res2["l0_written"], 0)
            self.assertGreaterEqual(res2["l0_skipped"], 4)
            self.assertEqual(res2["l1_written"], 0)

    def test_scoring_v2_rank_ic_and_empirical_decay_curves(self) -> None:
        # Pure-stdlib Spearman RankIC & Pearson IC check
        ic = compute_ic_stats([10.0, 20.0, 30.0, 40.0, 50.0, 60.0], [-1.0, 0.2, 0.5, 1.1, 2.0, 3.5])
        self.assertEqual(ic["n"], 6)
        self.assertAlmostEqual(ic["rank_ic"], 1.0, places=4)
        self.assertGreater(ic["ic"], 0.95)
        ic_noisy = compute_ic_stats([10.0, 20.0, 30.0, 40.0, 50.0, 60.0], [-1.0, 0.5, 0.2, 1.1, 2.0, 3.5])
        self.assertGreater(ic_noisy["rank_ic"], 0.85)
        self.assertGreater(ic_noisy["t_stat"], 3.0)

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            store = JsonlArchiveStore(data_dir=data_dir)
            l0s: list[L0Event] = []
            l1s: list[L1Fact] = []
            l2s: list[L2ImpulseRecord] = []

            # Build 6 clean weekday samples (3 positive blockbuster official -> strong continuation; 3 negative -> negative)
            for idx in range(6):
                is_pos = idx < 3
                ev, fact = _make_event_and_fact(
                    source="cninfo:announcements" if is_pos else "rss:random_blog",
                    url=f"https://example.com/s{idx}",
                    title=(
                        f"龙头公司{idx}净利润预计同比增长150%"
                        if is_pos
                        else f"公司{idx}公告拟减持3%股份"
                    ),
                    snippet="测试样本",
                    published_at=f"2026-12-0{idx + 1}T20:00:00+08:00",
                    captured_at=f"2026-12-0{idx + 1}T20:05:00+08:00",
                    event_type="earnings_surprise" if is_pos else "risk_negative",
                    fact_polarity="positive" if is_pos else "negative",
                    sectors=["电子"],
                    linked_targets=["电子"],
                    confirmation_level="official" if is_pos else "rumor_or_commentary",
                    is_unexpected=is_pos,
                )
                l0s.append(ev)
                l1s.append(fact)
                ret_t1 = 2.0 + 0.5 * idx if is_pos else -1.5 - 0.3 * idx
                ret_t3 = 3.2 + 0.6 * idx if is_pos else -2.4 - 0.3 * idx
                ret_t5 = 3.8 + 0.5 * idx if is_pos else -2.8 - 0.3 * idx
                l2s.append(
                    L2ImpulseRecord(
                        event_id=ev.event_id,
                        captured_at=ev.captured_at,
                        target_raw="电子",
                        sector="电子",
                        target_symbol="512480.SH",
                        t1_date="2026-12-08",
                        t3_date="2026-12-10",
                        t5_date="2026-12-14",
                        horizon_days=5,
                        next_open_gap_pct=0.8 if is_pos else -0.6,
                        open_to_close_t1_pct=ret_t1,
                        max_impulse_3d_pct=ret_t3 + 0.5,
                        close_t3_pct=ret_t3,
                        max_impulse_5d_pct=ret_t5 + 0.6,
                        close_t5_pct=ret_t5,
                        labeled_at="2026-12-14T20:00:00+08:00",
                        market="A_share",
                        benchmark_symbol="CSI300",
                        pre_5d_ret_pct=1.0 if is_pos else 12.0,
                        excess_t1_intraday_pct=ret_t1 - 0.2,
                        excess_t3_pct=ret_t3 - 0.4,
                        excess_t5_pct=ret_t5 - 0.5,
                    )
                )

            store.append_l0(l0s)
            store.append_l1(l1s, event_dates={e.event_id: e.date_shard() for e in l0s})
            store.append_l2(l2s)

            v2_path = Path(__file__).resolve().parents[1] / "rules" / "scoring_v2.toml"
            rep = run_score_replay(store, rules_path=v2_path, group_by="magnitude_tier")
            self.assertEqual(rep["total_samples"], 6)
            self.assertGreater(rep["ic_summary"]["t1_excess"]["rank_ic"], 0.7)

            curves = compute_empirical_decay_curves(store, min_samples=3)
            by_et = {c["event_type"]: c for c in curves["curves"]}
            self.assertIn("earnings_surprise", by_et)
            self.assertGreater(by_et["earnings_surprise"]["drift_t1_to_t3_pct"], 0.0)
            self.assertGreaterEqual(by_et["earnings_surprise"]["suggested_gamma"], 0.58)
            md = format_decay_curve_markdown(curves)
            self.assertIn("T1→T3", md)

            # Verify CLI score-replay --decay-curve JSON & MCP score_replay decay_curve=True
            cli_out = io.StringIO()
            with redirect_stdout(cli_out):
                rc = cli_main(
                    [
                        "score-replay",
                        "--data-dir",
                        str(data_dir),
                        "--rules",
                        str(v2_path),
                        "--decay-curve",
                        "--format",
                        "json",
                    ]
                )
            self.assertEqual(rc, 0)
            parsed = json.loads(cli_out.getvalue())
            self.assertIn("decay_curves", parsed)
            self.assertIn("ic_summary", parsed)

            srv = EventRadarMcpServer(data_dir=data_dir, state_dir=Path(tmp) / "state")
            mcp_resp = srv.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {
                        "name": "score_replay",
                        "arguments": {
                            "rules_path": str(v2_path),
                            "group_by": "source_tier",
                            "decay_curve": True,
                            "format": "md",
                        },
                    },
                }
            )
            assert mcp_resp is not None
            txt = mcp_resp["result"]["content"][0]["text"]
            self.assertIn("RankIC", txt)
            self.assertIn("Empirical Directional Impulse Decay Curves", txt)


if __name__ == "__main__":
    unittest.main()
