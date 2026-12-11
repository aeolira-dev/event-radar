"""Offline unit tests for Dual-Market Cockpit, Macro Topic Sub-Maps, and Edge Polarity."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from event_radar.dual_market import build_dual_market_summary
from event_radar.models import L1Fact, RawFeedItem, parse_iso_utc8
from event_radar.path_tracker import (
    collect_macro_map_dataset,
    discover_macro_topic_rule_files,
    discover_tracker_rule_files,
    load_macro_topic_rules,
    load_tracker_rules,
)
from event_radar.quotes import write_macro_quotes_snapshot, write_price_history_snapshot
from event_radar.sentiment import compute_market_sentiment
from event_radar.storage import JsonlArchiveStore
from event_radar.views import build_archive_views


def _pair(
    idx: int,
    *,
    source: str,
    title: str,
    summary: str,
    origin_market: str,
    event_type: str,
    polarity: str,
    impact_scope: str,
    sectors: list[str],
    unexpected: bool = True,
    captured_at: str = "2026-12-10T10:30:00+08:00",
) -> tuple:
    ev = RawFeedItem(
        source=source,
        url=f"https://example.com/dm-{idx}",
        title=title,
        snippet=summary,
        published_at=captured_at,
    ).to_l0_event(captured_at=captured_at)
    fact = L1Fact(
        event_id=ev.event_id,
        extracted_at=captured_at,
        model_version="rule-fallback-v2",
        schema_version="l1.v2",
        is_noise=False,
        event_type=event_type,
        is_unexpected=unexpected,
        origin_market=origin_market,
        entities=[],
        a_share_link_level="direct_company" if origin_market == "A_share" else "core_supply_chain",
        linked_targets=[],
        key_numbers=[],
        fact_summary=summary,
        sectors=sectors,
        tags=[],
        fact_polarity=polarity,
        confirmation_level="official",
        impact_scope=impact_scope,
    )
    return ev, fact


class TestDualMarketAndMacroTopics(unittest.TestCase):
    def test_all_macro_topic_submaps_schema_and_edge_polarity(self) -> None:
        files = discover_macro_topic_rule_files()
        names = [f.name for f in files]
        self.assertEqual(
            names[:3],
            [
                "macro_topic_us_liquidity.toml",
                "macro_topic_cn_policy.toml",
                "macro_topic_geopolitics.toml",
            ],
        )
        for path in files:
            cfg = load_macro_topic_rules(path)
            meta = cfg.get("meta", {})
            self.assertTrue(str(meta.get("id", "")).startswith("macro_topic_"))
            nodes = cfg.get("nodes", [])
            edges = cfg.get("edges", [])
            zones = cfg.get("zones", [])
            self.assertEqual(len(zones), 4, path.name)
            self.assertGreaterEqual(len(nodes), 10, path.name)
            self.assertGreaterEqual(len(edges), 10, path.name)
            node_ids = {str(n["id"]) for n in nodes}
            self.assertEqual(len(node_ids), len(nodes), path.name)
            for e in edges:
                self.assertIn(e["source"], node_ids, path.name)
                self.assertIn(e["target"], node_ids, path.name)
                self.assertIn(e.get("effect"), {"positive", "negative", "mixed"}, path.name)
                self.assertTrue(str(e.get("relation_label", "")).strip(), path.name)
                self.assertTrue(str(e.get("mechanism_zh", "")).strip(), path.name)
                self.assertNotIn("lag_days", e, path.name)

    def test_dual_market_separation_and_plugin_chain_wiring(self) -> None:
        p_fed = _pair(
            1,
            source="rss:fed_monetary",
            title="美联储释放鹰派信号，核心PCE高于预期推高10年期美债收益率",
            summary="美联储鹰派表态推高10年期美债收益率与美元指数",
            origin_market="Global_macro",
            event_type="policy_macro",
            polarity="negative",
            impact_scope="macro",
            sectors=["宏观与全市场"],
        )
        p_cn = _pair(
            2,
            source="gov_cn:policy",
            title="中国人民银行宣布降准0.5个百分点，财政部加大特别国债发行稳增长",
            summary="央行降准叠加财政部特别国债发力，提振国内社融与稳增长预期",
            origin_market="A_share",
            event_type="policy_macro",
            polarity="positive",
            impact_scope="macro",
            sectors=["宏观与全市场", "银行"],
        )
        p_nvda = _pair(
            3,
            source="rss:nvidia",
            title="NVIDIA Blackwell GPU 出货超预期，台积电 CoWoS 产能满载",
            summary="英伟达 Blackwell GPU 与台积电 CoWoS 产能超预期，北美云厂上修 Capex",
            origin_market="US_tech",
            event_type="industry_supply",
            polarity="positive",
            impact_scope="industry",
            sectors=["电子", "通信"],
        )
        pairs = [p_fed, p_cn, p_nvda]

        snap = compute_market_sentiment(pairs=pairs, date_str="2026-12-10", window="rolling")
        chain_cfgs = [load_tracker_rules(p) for p in discover_tracker_rule_files()]
        quotes = {
            "US10Y": {"price": 4.25, "change_pct": 1.2, "unit": "%"},
            "DXY": {"price": 104.2, "change_pct": 0.4, "unit": "点"},
            "CSI300": {"price": 4020.0, "change_pct": 0.8, "unit": "点"},
            "NDX": {"price": 19500.0, "change_pct": -0.6, "unit": "点"},
            "US_SMH": {"price": 255.0, "change_pct": 2.4, "unit": "美元"},
            "NVDA": {"price": 140.5, "change_pct": 3.1, "unit": "美元"},
        }
        etf_lookup = {
            "电子": {"symbol": "159997.SZ", "name": "电子ETF", "price": 1.61, "change_1d_pct": 2.2, "change_5d_pct": 4.5},
        }
        dm = build_dual_market_summary(
            pairs=pairs,
            cn_snapshot=snap,
            quotes=quotes,
            price_history={},
            etf_lookup=etf_lookup,
            chain_cfgs=chain_cfgs,
            as_of_utc8=parse_iso_utc8("2026-12-10T15:00:00+08:00"),
            apply_decay=False,
        )

        # CN macro should be positive (PBOC/MOF) while US macro is negative (Fed hawkish)
        self.assertGreater(dm["cn_macro"]["net_score"], 0.0)
        self.assertLess(dm["us_macro"]["net_score"], 0.0)
        self.assertEqual(dm["cn_macro"]["drilldown_url"], "./tracker.html?view=macro_topic_cn_policy")
        self.assertEqual(dm["us_macro"]["drilldown_url"], "./tracker.html?view=macro_topic_us_liquidity")
        self.assertEqual(dm["global_macro"]["drilldown_url"], "./tracker.html?view=macro_global")

        # Left column CN market has 5 groups covering all 31 SW sectors
        self.assertEqual(len(dm["cn_market"]["groups"]), 5)
        all_cn_secs = [s for g in dm["cn_market"]["groups"] for s in g["sectors"]]
        self.assertEqual(len(all_cn_secs), 31)
        elec_row = next(s for s in all_cn_secs if s["sector"] == "电子")
        self.assertTrue(any(c["id"] == "nvidia_ai_chain" for c in elec_row["chains"]))

        # Right column US market has 8 core sectors with auto-wired plugin chains
        self.assertEqual(len(dm["us_market"]["sectors"]), 8)
        us_ai = next(s for s in dm["us_market"]["sectors"] if s["id"] == "us_ai_semi")
        self.assertGreater(us_ai["total_count"], 0)
        self.assertEqual(us_ai["etf_change_1d_pct"], 2.4)
        self.assertTrue(any(c["id"] == "nvidia_ai_chain" for c in us_ai["chains"]))

    def test_sparklines_and_retired_price_wall_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            store = JsonlArchiveStore(data_dir)
            # Simulate legacy retired price wall files that must be auto-cleaned on rebuild
            (data_dir / "docs" / "prices").mkdir(parents=True, exist_ok=True)
            (data_dir / "docs" / "prices.html").write_text("legacy", encoding="utf-8")
            (data_dir / "docs" / "prices" / "beef.html").write_text("legacy", encoding="utf-8")
            (data_dir / "views").mkdir(parents=True, exist_ok=True)
            (data_dir / "views" / "product_prices.json").write_text("{}", encoding="utf-8")

            write_macro_quotes_snapshot(
                store,
                {"US10Y": {"key": "US10Y", "label": "10Y 美债", "price": 4.32, "change_pct": 0.5, "unit": "%"}},
            )
            write_price_history_snapshot(
                store,
                {
                    "US10Y": [
                        {"d": "2026-12-08", "o": 4.20, "h": 4.25, "l": 4.18, "c": 4.22},
                        {"d": "2026-12-09", "o": 4.22, "h": 4.30, "l": 4.21, "c": 4.28},
                        {"d": "2026-12-10", "o": 4.28, "h": 4.35, "l": 4.26, "c": 4.32},
                    ]
                },
            )
            macro_ds = collect_macro_map_dataset(store=store)
            rates_node = next(n for n in macro_ds["nodes"] if n["id"] == "global_rates_bonds")
            self.assertEqual(len(rates_node["sparkline"]), 3)

            build_archive_views(store=store)
            self.assertFalse((data_dir / "docs" / "prices.html").exists())
            self.assertFalse((data_dir / "docs" / "prices").exists())
            self.assertFalse((data_dir / "views" / "product_prices.json").exists())
            self.assertTrue((data_dir / "docs" / "index.html").is_file())
            self.assertTrue((data_dir / "docs" / "tracker.html").is_file())
            self.assertTrue((data_dir / "docs" / "chains.html").is_file())

    def test_dual_market_gauge_sensitivity_under_high_volume(self) -> None:
        pairs = []
        for i in range(12):
            pairs.append(
                _pair(
                    100 + i,
                    source="rss:fed_monetary",
                    title=f"美联储官宣第{i}号鹰派紧缩表态，核心PCE黏性推升美债收益率至4.{i}%",
                    summary=f"美国第{i}项通胀与关税压力超预期，美联储鹰派表态令美债收益率大幅上行",
                    origin_market="Global_macro",
                    event_type="policy_macro",
                    polarity="negative",
                    impact_scope="macro",
                    sectors=["宏观与全市场"],
                )
            )
        for j in range(2):
            pairs.append(
                _pair(
                    200 + j,
                    source="rss:fed_all",
                    title=f"美国第{j}项工业生产数据温和改善，美联储官员称通胀有望回落",
                    summary=f"美国第{j}项软着陆数据温和改善，美联储释放小幅鸽派信号",
                    origin_market="Global_macro",
                    event_type="policy_macro",
                    polarity="positive",
                    impact_scope="macro",
                    sectors=["宏观与全市场"],
                )
            )
        snap = compute_market_sentiment(pairs=pairs, date_str="2026-12-10", window="rolling")
        dm = build_dual_market_summary(
            pairs=pairs,
            cn_snapshot=snap,
            quotes={},
            price_history={},
            etf_lookup={},
            chain_cfgs=[],
            as_of_utc8=parse_iso_utc8("2026-12-10T15:00:00+08:00"),
            apply_decay=False,
        )
        us_m = dm["us_macro"]
        self.assertGreater(us_m["bear_score"], us_m["bull_score"] * 2.0)
        self.assertLessEqual(us_m["sentiment_index"], -25.0)
        self.assertIn(us_m["regime"], {"宏观承压", "宏观逆风"})


if __name__ == "__main__":
    unittest.main()

