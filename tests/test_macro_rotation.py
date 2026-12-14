"""Offline unit tests for top-down A-share Macro Super-Sector rotation & dual-horizon signals."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from event_radar.cli import main as cli_main
from event_radar.config import SectorMap
from event_radar.dashboard import build_html_dashboard
from event_radar.macro_rotation import (
    build_macro_sector_signals,
    evaluate_us_risk_gate,
    load_macro_rotation_rules,
    render_macro_signals_markdown,
)
from event_radar.mcp_server import EventRadarMcpServer
from event_radar.models import (
    L0Event,
    L1Fact,
    L2ImpulseRecord,
    compute_content_sha256,
    compute_event_id,
    parse_iso_utc8,
)
from event_radar.sentiment import compute_market_sentiment
from event_radar.storage import JsonlArchiveStore


def _make_pair(
    *,
    title: str,
    summary: str,
    captured_at: str,
    sector: str,
    polarity: str = "positive",
    event_type: str = "policy_macro",
    impact_scope: str = "industry",
    confirmation_level: str = "official",
    is_unexpected: bool = True,
    source: str = "flash:cls",
    url: str = "",
) -> tuple[L0Event, L1Fact]:
    u = url or f"https://example.com/{compute_content_sha256(title, captured_at)[:10]}"
    eid = compute_event_id(source, u, title)
    ev = L0Event(
        event_id=eid,
        source=source,
        url=u,
        title=title,
        snippet=summary[:200],
        published_at=captured_at,
        captured_at=captured_at,
        content_sha256=compute_content_sha256(title, summary),
        lang="zh",
    )
    fact = L1Fact(
        event_id=eid,
        extracted_at=captured_at,
        model_version="rule-fallback-v2",
        schema_version="l1.v2",
        is_noise=False,
        event_type=event_type,
        is_unexpected=is_unexpected,
        origin_market="A_share",
        fact_summary=summary,
        sectors=[sector],
        tags=[sector],
        fact_polarity=polarity,
        confirmation_level=confirmation_level,
        impact_scope=impact_scope,
        entities=[sector],
        a_share_link_level="core_supply_chain",
        linked_targets=[sector],
        key_numbers=[],
    )
    return ev, fact


def _make_series(closes: list[float], start_day: int = 1) -> list[dict[str, float | str]]:
    out: list[dict[str, float | str]] = []
    # Generate sequential weekday dates starting 2026-08-03
    from datetime import date, timedelta

    cur = date(2026, 8, 3) + timedelta(days=start_day - 1)
    for c in closes:
        while cur.weekday() >= 5:
            cur += timedelta(days=1)
        out.append({"d": cur.isoformat(), "o": c, "h": round(c * 1.01, 4), "l": round(c * 0.99, 4), "c": c})
        cur += timedelta(days=1)
    return out


class TestMacroRotation(unittest.TestCase):
    def test_rules_cleanly_partition_all_31_sw_sectors(self) -> None:
        rules = load_macro_rotation_rules()
        smap = SectorMap.load()
        expected_sw = set(smap.by_name.keys())
        self.assertEqual(len(expected_sw), 31)

        seen: list[str] = []
        super_sectors = rules.get("super_sectors") or []
        self.assertEqual(len(super_sectors), 7)
        valid_etfs = {sd.etf_symbol for sd in smap.by_name.values() if sd.etf_symbol}

        for spec in super_sectors:
            sws = spec.get("sw_sectors") or []
            self.assertTrue(sws, f"super-sector {spec['id']} has no sw_sectors")
            seen.extend(sws)
            self.assertIn(
                spec["primary_etf"],
                valid_etfs,
                f"primary_etf {spec['primary_etf']} for {spec['id']} must match sector_etf_map.toml",
            )

        self.assertEqual(len(seen), len(set(seen)), "Duplicate SW sectors across super_sectors")
        self.assertEqual(set(seen), expected_sw, "Super-sectors must cover all 31 SW industries cleanly")

    def test_us_risk_gate_penalizes_offensive_and_lifts_defensive_on_us_selloff(self) -> None:
        rules = load_macro_rotation_rules()
        selloff_quotes = {
            "SPX": {"price": 6800.0, "change_pct": -2.6},
            "NDX": {"price": 22100.0, "change_pct": -3.4},
            "VIX": {"price": 28.5, "change_pct": 18.0},
            "US10Y": {"price": 4.95, "change_pct": 1.8},
            "US_SMH": {"price": 400.0, "change_pct": -4.2},
            "US_XLK": {"price": 150.0, "change_pct": -3.0},
            "US_XLF": {"price": 53.0, "change_pct": -0.4},
            "CN10Y_ETF": {"price": 137.0, "change_pct": 0.2},
        }
        tailwind_quotes = {
            "SPX": {"price": 7100.0, "change_pct": 1.1},
            "NDX": {"price": 23800.0, "change_pct": 1.8},
            "VIX": {"price": 15.0, "change_pct": -8.0},
            "US10Y": {"price": 4.20, "change_pct": -1.2},
            "US_SMH": {"price": 440.0, "change_pct": 2.9},
            "US_XLK": {"price": 160.0, "change_pct": 1.9},
            "US_XLF": {"price": 55.0, "change_pct": 0.4},
            "CN10Y_ETF": {"price": 136.5, "change_pct": 0.0},
        }
        dm_base = {
            "us_macro": {"sentiment_index": -35.0},
            "global_macro": {"sentiment_index": -20.0},
            "cn_market": {
                "groups": [
                    {
                        "sectors": [
                            {
                                "sector": "电子",
                                "sentiment_index": 30.0,
                                "bull_score": 40.0,
                                "bear_score": 10.0,
                                "total_count": 5,
                                "etf_change_1d_pct": 0.2,
                                "etf_change_5d_pct": 0.5,
                                "events": [],
                            },
                            {
                                "sector": "银行",
                                "sentiment_index": 15.0,
                                "bull_score": 20.0,
                                "bear_score": 5.0,
                                "total_count": 3,
                                "etf_change_1d_pct": 0.4,
                                "etf_change_5d_pct": 0.3,
                                "events": [],
                            },
                        ]
                    }
                ]
            },
            "us_market": {"sectors": []},
        }

        gate_off = evaluate_us_risk_gate(selloff_quotes, dm_base, rules)
        self.assertEqual(gate_off["level"], "risk_off")
        self.assertGreater(gate_off["offensive_penalty"], 0.0)
        self.assertGreater(gate_off["defensive_lift"], 0.0)

        gate_on = evaluate_us_risk_gate(tailwind_quotes, {"us_macro": {"sentiment_index": 25.0}}, rules)
        self.assertEqual(gate_on["level"], "tailwind")
        self.assertEqual(gate_on["offensive_penalty"], 0.0)

        sig_off = build_macro_sector_signals(dual_market=dm_base, quotes=selloff_quotes, date_str="2026-12-14")
        sig_on = build_macro_sector_signals(dual_market=dm_base, quotes=tailwind_quotes, date_str="2026-12-14")
        off_map = {r["id"]: r for r in sig_off["super_sectors"]}
        on_map = {r["id"]: r for r in sig_on["super_sectors"]}

        # US crash sharply pulls down offensive cn_tech_ai pulse and boosts defensive cn_fin_dividend_infra
        self.assertLess(off_map["cn_tech_ai"]["pulse_score"], on_map["cn_tech_ai"]["pulse_score"] - 25.0)
        self.assertGreater(
            off_map["cn_fin_dividend_infra"]["pulse_score"],
            on_map["cn_fin_dividend_infra"]["pulse_score"],
        )

    def test_dual_horizon_position_odds_crowding_and_burst(self) -> None:
        # Low 60d position ETF (near bottom of 60d range, mild 5d rebound) vs high crowded ETF (+9% in 5d)
        csi = _make_series([4000.0] * 60)
        low_closes = [2.00 - i * 0.015 for i in range(54)] + [1.19, 1.20, 1.21, 1.22, 1.23, 1.24]
        crowded_closes = [1.00 + i * 0.004 for i in range(54)] + [1.22, 1.25, 1.29, 1.32, 1.35, 1.38]
        ph = {
            "CSI300": csi,
            "ETF_516160.SH": _make_series(low_closes),
            "ETF_515170.SH": _make_series(crowded_closes),
        }
        quotes = {
            "SPX": {"price": 7000.0, "change_pct": 0.2},
            "NDX": {"price": 23000.0, "change_pct": 0.3},
            "VIX": {"price": 17.0, "change_pct": -1.0},
            "ETF_516160.SH": {"price": 1.24, "change_pct": 1.2},
            "ETF_515170.SH": {"price": 1.38, "change_pct": 2.1},
        }
        dm = {
            "us_macro": {"sentiment_index": 5.0},
            "global_macro": {"sentiment_index": 5.0},
            "cn_market": {
                "groups": [
                    {
                        "sectors": [
                            {
                                "sector": "电力设备",
                                "sentiment_index": 42.0,
                                "bull_score": 55.0,
                                "bear_score": 8.0,
                                "total_count": 10,
                                "etf_change_1d_pct": 1.2,
                                "etf_change_5d_pct": 4.2,
                                "events": [
                                    {
                                        "event_id": "ev_low_1",
                                        "summary": "国家电网加快特高压与新型储能投资规划",
                                        "url": "https://example.com/1",
                                        "fact_polarity": "positive",
                                        "event_type": "policy_macro",
                                        "confirmation_level": "official",
                                        "captured_at": "2026-12-14T10:00:00+08:00",
                                        "sessions_elapsed": 0,
                                        "bull_delta": 35.0,
                                        "bear_delta": 0.0,
                                    }
                                ],
                            },
                            {
                                "sector": "食品饮料",
                                "sentiment_index": 42.0,
                                "bull_score": 55.0,
                                "bear_score": 8.0,
                                "total_count": 10,
                                "etf_change_1d_pct": 2.1,
                                "etf_change_5d_pct": 13.1,
                                "events": [
                                    {
                                        "event_id": "ev_hi_1",
                                        "summary": "促消费政策持续落地",
                                        "url": "https://example.com/2",
                                        "fact_polarity": "positive",
                                        "event_type": "policy_macro",
                                        "confirmation_level": "official",
                                        "captured_at": "2026-12-14T10:05:00+08:00",
                                        "sessions_elapsed": 0,
                                        "bull_delta": 35.0,
                                        "bear_delta": 0.0,
                                    }
                                ],
                            },
                        ]
                    }
                ]
            },
            "us_market": {"sectors": []},
        }
        hb = {"cn": {"电力设备": {"ratio": 2.6, "status": "burst", "label": "🔥 热度激增"}}}
        l2_recs = [
            L2ImpulseRecord(
                event_id=f"ev_hist_{i}",
                captured_at="2026-12-01T08:30:00+08:00",
                target_raw="电力设备",
                sector="电力设备",
                target_symbol="516160.SH",
                t1_date="2026-12-01",
                t3_date="2026-12-03",
                t5_date=None,
                horizon_days=3,
                next_open_gap_pct=0.5,
                open_to_close_t1_pct=1.2,
                max_impulse_3d_pct=2.8,
                close_t3_pct=1.9,
                max_impulse_5d_pct=None,
                close_t5_pct=None,
                labeled_at="2026-12-04T16:00:00+08:00",
                excess_t1_close_pct=1.1 if i < 4 else -0.4,
                excess_t3_pct=1.6,
            )
            for i in range(5)
        ]

        rep = build_macro_sector_signals(
            dual_market=dm,
            quotes=quotes,
            price_history=ph,
            heat_baselines=hb,
            l2_records=l2_recs,
            date_str="2026-12-14",
        )
        by_id = {r["id"]: r for r in rep["super_sectors"]}
        ne = by_id["cn_new_energy_auto"]
        cons = by_id["cn_consumer_domestic"]

        self.assertTrue(cons["crowded"])
        self.assertGreater(cons["pulse_factors"]["crowding_penalty"], 0.0)
        self.assertFalse(ne["crowded"])
        self.assertGreater(ne["pulse_factors"]["burst"], 0.0)
        # Low-position positive catalyst beats already-extended top-of-range ETF on swing rotation odds
        self.assertGreater(ne["swing_score"], cons["swing_score"] + 15.0)
        self.assertGreater(ne["swing_factors"]["position_odds"], 0.0)
        self.assertLess(cons["swing_factors"]["position_odds"], 0.0)
        # L2 PIT verification stats aggregated cleanly
        self.assertEqual(ne["l2_stats"]["sample_count"], 5)
        self.assertEqual(ne["l2_stats"]["t1_excess_hit_pct"], 80.0)

        md = render_macro_signals_markdown(rep, sector_filter="汽车")
        self.assertIn("新能源、电力与汽车", md)
        self.assertNotIn("医药与生物创新", md)

    def test_blockbuster_subsidy_catalyst_promoted_and_fresh_ranked_first(self) -> None:
        old_neg = _make_pair(
            title="某海外法案拟限制网联汽车进口",
            summary="某海外机构提出拟限制网联汽车进口的法案草案。",
            captured_at="2026-12-11T10:30:00+08:00",
            sector="汽车",
            polarity="negative",
            event_type="policy_macro",
            impact_scope="macro",
            confirmation_level="official",
        )
        fresh_gwm_ev, fresh_gwm_fact = _make_pair(
            title="长城汽车公告收到41.74亿元海外税收补贴",
            summary="长城汽车公告收到海外税收政策补贴约41.74亿元，占最近一期经审计净利润42.31%。",
            captured_at="2026-12-14T09:47:00+08:00",
            sector="汽车",
            polarity="positive",
            event_type="other",
            impact_scope="company",
            confirmation_level="official",
        )
        fresh_gwm_fact.key_numbers = ["41.74亿元", "42.31%"]
        snap = compute_market_sentiment(
            pairs=[old_neg, (fresh_gwm_ev, fresh_gwm_fact)],
            date_str="2026-12-14",
            window="rolling",
            as_of_utc8=parse_iso_utc8("2026-12-14T23:59:59+08:00"),
        )
        auto_row = next(r for r in snap.sectors if r.sector == "汽车")
        gwm_ev = next(e for e in auto_row.events if "41.74" in e.summary)
        # Promoted blockbuster subsidy has meaningful sector-moving bull_delta and ranks #1 on target date
        self.assertGreater(gwm_ev.bull_delta, 20.0)
        self.assertEqual(auto_row.events[0].event_id, gwm_ev.event_id)

    def test_dashboard_cli_and_mcp_macro_signals_offline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            state_dir = Path(td) / "state"
            store = JsonlArchiveStore(data_dir=data_dir)

            ev1, f1 = _make_pair(
                title="国产算力与光模块订单超预期",
                summary="国内头部云厂商上调算力资本开支，高速光模块排产创新高。",
                captured_at="2026-12-14T09:30:00+08:00",
                sector="通信",
                polarity="positive",
                event_type="industry_supply",
                impact_scope="industry",
            )
            store.append_l0([ev1])
            store.append_l1([f1], event_dates={ev1.event_id: "2026-12-14"})

            # 1. Dashboard HTML embeds macro_signals cleanly
            res = build_html_dashboard(store=store)
            html = Path(res["pages_index"]).read_text(encoding="utf-8")
            self.assertIn("macro-rotation-section", html)
            self.assertIn('"macro_signals":{', html)
            self.assertIn("cn_tech_ai", html)

            # 2. CLI macro-signals (json & md + sector filter)
            out_json = Path(td) / "signals.json"
            rc = cli_main(
                [
                    "macro-signals",
                    "--data-dir",
                    str(data_dir),
                    "--date",
                    "2026-12-14",
                    "--sector",
                    "通信",
                    "--format",
                    "json",
                    "--out",
                    str(out_json),
                ]
            )
            self.assertEqual(rc, 0)
            parsed = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(len(parsed["super_sectors"]), 1)
            self.assertEqual(parsed["super_sectors"][0]["id"], "cn_tech_ai")

            # 3. MCP get_macro_sector_signals
            srv = EventRadarMcpServer(data_dir=data_dir, state_dir=state_dir)
            tools_resp = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
            self.assertIn("get_macro_sector_signals", tool_names)

            call_resp = srv.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "get_macro_sector_signals",
                        "arguments": {"date": "2026-12-14", "sector": "cn_tech_ai", "format": "md"},
                    },
                }
            )
            txt = call_resp["result"]["content"][0]["text"]
            self.assertIn("硬科技与 AI 算力", txt)
            self.assertIn("海外风险总闸门", txt)


if __name__ == "__main__":
    unittest.main()
