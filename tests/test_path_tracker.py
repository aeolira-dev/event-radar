"""Offline tests for the production-path timeline & master summary table engine."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

from event_radar.cli import main as cli_main
from event_radar.models import L1Fact, L2ImpulseRecord, RawFeedItem
from event_radar.path_tracker import (
    build_path_tracker,
    collect_macro_map_dataset,
    collect_sw_industry_dataset,
    collect_tracker_dataset,
    compile_node_matcher,
    discover_tracker_rule_files,
    load_macro_map_rules,
    load_tracker_rules,
)
from event_radar.quotes import load_macro_quotes_snapshot, write_macro_quotes_snapshot
from event_radar.storage import JsonlArchiveStore
from event_radar.views import build_archive_views


def _mk_pair(
    idx: int,
    *,
    source: str,
    title: str,
    summary: str,
    captured_at: str,
    published_at: str | None = None,
    snippet: str | None = None,
    event_type: str = "industry_supply",
    polarity: str = "neutral",
    confirm: str = "media_reported",
    unexpected: bool = False,
    entities: list[str] | None = None,
    tags: list[str] | None = None,
    key_numbers: list[str] | None = None,
    impact_scope: str = "industry",
    sectors: list[str] | None = None,
) -> tuple:
    ev = RawFeedItem(
        source=source,
        url=f"https://example.com/tracker/{idx}",
        title=title,
        snippet=snippet if snippet is not None else summary,
        published_at=published_at or captured_at,
    ).to_l0_event(captured_at=captured_at)
    fact = L1Fact(
        event_id=ev.event_id,
        extracted_at=captured_at,
        model_version="rule-fallback-v2",
        schema_version="l1.v2",
        is_noise=False,
        event_type=event_type,
        is_unexpected=unexpected,
        origin_market="Global_macro",
        entities=entities or [],
        a_share_link_level="core_supply_chain",
        linked_targets=sectors or ["基础化工"],
        key_numbers=key_numbers or [],
        fact_summary=summary,
        sectors=sectors or ["基础化工"],
        tags=tags or ["原油石化链"],
        fact_polarity=polarity,
        confirmation_level=confirm,
        impact_scope=impact_scope,
    )
    return ev, fact


class TestPathTracker(unittest.TestCase):
    def test_macro_map_rules_schema_integrity(self) -> None:
        cfg = load_macro_map_rules()
        self.assertEqual(cfg["meta"]["id"], "macro_global")
        nodes = cfg["nodes"]
        edges = cfg["edges"]
        zones = cfg.get("zones", [])
        self.assertEqual(len(zones), 4)
        self.assertEqual(len(nodes), 20)
        node_ids = {str(n["id"]) for n in nodes}
        self.assertEqual(len(node_ids), 20)
        for required in (
            "us_fed_cycle",
            "cn_policy_cycle",
            "eu_jp_cb",
            "geopolitics_trade",
            "global_rates_bonds",
            "fx_usd_cnh",
            "global_risk_vix",
            "crude_oil_gas",
            "gold_precious",
            "industrial_metals",
            "us_global_equities",
            "cn_hk_equities",
            "sector_ai_semi",
        ):
            self.assertIn(required, node_ids)
        for n in nodes:
            self.assertGreater(float(n["x"]), 0)
            self.assertGreater(float(n["y"]), 0)
            self.assertTrue(str(n.get("zone", "")).strip())
            self.assertNotIn("菜篮子", str(n["name"]))
            self.assertNotIn("东莞", str(n["name"]))
            self.assertNotIn("普拉司", str(n["name"]))
        self.assertGreaterEqual(len(edges), 28)
        for e in edges:
            self.assertIn(e["source"], node_ids)
            self.assertIn(e["target"], node_ids)
            self.assertIn(e.get("effect"), {"positive", "negative", "mixed"})
            self.assertTrue(str(e.get("relation_label", "")).strip())
            self.assertTrue(str(e.get("mechanism_zh", "")).strip())
            # Intellectual honesty: macro edges must NEVER contain fabricated hardcoded lag_days
            self.assertNotIn("lag_days", e)

    def test_tracker_rules_schema_integrity(self) -> None:
        files = discover_tracker_rule_files()
        self.assertGreaterEqual(len(files), 1)
        self.assertEqual(files[0].name, "tracker_crude_oil.toml")

        cfg = load_tracker_rules(files[0])
        self.assertEqual(cfg["id"], "crude_oil_plastics")
        self.assertEqual(cfg["version"], "tracker-v1")

        stage_indices = {int(s["index"]) for s in cfg["stages"]}
        route_ids = {str(r["id"]) for r in cfg["routes"]}
        node_ids = {str(n["id"]) for n in cfg["nodes"]}

        self.assertEqual(stage_indices, {0, 1, 2, 3, 4})
        self.assertGreaterEqual(len(node_ids), 24)
        self.assertIn("spot_pp", node_ids)
        self.assertIn("spot_pe", node_ids)
        self.assertIn("spot_abs", node_ids)
        self.assertIn("spot_pvc", node_ids)
        self.assertIn("plastic_processing", node_ids)
        self.assertNotIn("dongguan_molding", node_ids)

        for n in cfg["nodes"]:
            self.assertIn(int(n["stage"]), stage_indices)
            self.assertNotIn("东莞", str(n["name"]))
            self.assertNotIn("普拉司", str(n["name"]))
            for rid in n["routes"]:
                self.assertIn(rid, route_ids)

        for e in cfg["edges"]:
            self.assertIn(e["source"], node_ids)
            self.assertIn(e["target"], node_ids)

        for pr in cfg["process_routes"]:
            self.assertIn(pr["feedstock_node"], node_ids)
            self.assertIn(pr["process_node"], node_ids)
            for out_id in pr["output_nodes"]:
                self.assertIn(out_id, node_ids)

    def test_precision_matching_blocks_common_false_positives(self) -> None:
        cfg = load_tracker_rules()
        matchers = {n["id"]: compile_node_matcher(n) for n in cfg["nodes"]}

        # False positives observed in real feeds must NEVER match
        self.assertFalse(matchers["brent_crude"].matches("富勒姆迎战布伦特福德前，三将伤情待定巴锡停赛_足球新闻"))
        self.assertFalse(matchers["spot_pc_mdi"].matches("LG Innotek宣布已开始向英特尔供应PC CPU用FC-BGA基板"))
        self.assertFalse(matchers["ethane_cracker"].matches("不同浓度乙烯利调控烟草上部叶酚类代谢的剂量效应及候选基因筛选"))
        self.assertFalse(matchers["spot_pe"].matches("不同浓度乙烯利调控烟草上部叶酚类代谢的剂量效应及候选基因筛选"))
        self.assertFalse(matchers["spot_pp"].matches("Apple unveils new MacBook display and App Store update"))
        self.assertFalse(matchers["us_ngl_ethane"].matches("Canadian car trips to U.S. fall after Trump paused tariffs"))
        self.assertFalse(matchers["auto_ev"].matches("硅宝科技称TIM1界面导热材料可用于芯片领域，尚处于验证阶段"))

        # True petrochemical signals MUST match cleanly
        self.assertTrue(matchers["spot_pp"].matches("聚丙烯：多方博弈加剧现货反弹6.76% 后市高位承压"))
        self.assertTrue(matchers["ethane_cracker"].matches("17套砍到12套！总投资284亿，这个乙烯项目大调整"))
        self.assertTrue(matchers["ethane_cracker"].matches("全球首艘搭载铝合金B型舱超大型乙烷/乙烯运输船交付"))
        self.assertTrue(matchers["us_ngl_ethane"].matches("全球首艘搭载铝合金B型舱超大型乙烷/乙烯运输船交付"))
        self.assertTrue(matchers["spot_pta"].matches("12月9日生意社PTA指数为67.09"))
        self.assertTrue(matchers["vlcc_shipping"].matches("伊朗革命卫队称两艘油轮在霍尔木兹海峡以东原油过驳时爆炸起火"))
        self.assertTrue(matchers["spot_pvc"].matches("电石法PVC现货社会库存下降，出口窗口打开"))

    def test_pit_dedup_signals_l2_and_html_build(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            store = JsonlArchiveStore(data_dir=data_dir)

            # 1. Cross-source duplicate of Hormuz tanker fire: earlier media + later official
            p_tanker_early = _mk_pair(
                1,
                source="flash:eastmoney",
                title="两艘油轮在霍尔木兹海峡以东原油过驳时起火爆炸",
                summary="两艘油轮在霍尔木兹海峡以东进行原油过驳时爆炸起火",
                captured_at="2026-12-09T22:10:00+08:00",
                event_type="risk_negative",
                polarity="negative",
                confirm="media_reported",
                unexpected=True,
                entities=["霍尔木兹海峡"],
            )
            p_tanker_official = _mk_pair(
                2,
                source="flash:cls",
                title="伊朗革命卫队证实两艘油轮在霍尔木兹海峡以东原油过驳时爆炸起火",
                summary="伊朗革命卫队称两艘油轮在霍尔木兹海峡以东进行船对船原油过驳时爆炸起火",
                captured_at="2026-12-10T02:14:00+08:00",
                event_type="risk_negative",
                polarity="negative",
                confirm="official",
                unexpected=True,
                entities=["伊朗革命卫队", "霍尔木兹海峡"],
            )

            # 2. Spot PP price rebound with metric
            p_pp = _mk_pair(
                3,
                source="rss:gnews_crude_petrochem",
                title="聚丙烯：多方博弈加剧现货反弹6.76% 后市高位承压",
                summary="聚丙烯现货反弹6.76%，多方博弈加剧后市高位承压",
                captured_at="2026-12-10T02:20:00+08:00",
                event_type="industry_supply",
                polarity="positive",
                confirm="media_reported",
                key_numbers=["6.76%"],
            )

            # 3. Ethylene project capex adjustment (supply_tight + 284亿)
            p_eth = _mk_pair(
                4,
                source="rss:gnews_crude_petrochem",
                title="17套砍到12套！总投资284亿，这个乙烯项目大调整",
                summary="总投资284亿元的大型乙烯项目由17套装置削减调整为12套",
                captured_at="2026-12-10T09:15:00+08:00",
                event_type="industry_supply",
                polarity="neutral",
            )

            # 4. Stale cold-start article (>48h publish lag) MUST be skipped
            p_stale = _mk_pair(
                5,
                source="rss:eia_press",
                title="Old crude oil report from last week",
                summary="五天前旧原油报告不应混入当日时间轴",
                captured_at="2026-12-10T09:16:00+08:00",
                published_at="2026-12-01T00:00:00Z",
                event_type="industry_supply",
            )

            # 5. CNINFO negative-lag pre-disclosure (published next day 00:00) MUST be kept
            p_cninfo = _mk_pair(
                6,
                source="cninfo:announcements",
                title="宝丰能源：煤制烯烃新项目装置顺利投产公告",
                summary="宝丰能源公告煤制烯烃新装置顺利投产并满产运行",
                captured_at="2026-12-10T17:30:00+08:00",
                published_at="2026-12-11T00:00:00+08:00",
                event_type="industry_supply",
                polarity="positive",
                confirm="official",
                entities=["宝丰能源"],
            )

            # 6. Umbrella tag noise that must NOT match oil_refining or brent_crude
            p_umbrella_noise = _mk_pair(
                7,
                source="rss:gnews_crude_petrochem",
                title="富勒姆迎战布伦特福德前，三将伤情待定巴锡停赛_足球新闻",
                summary="富勒姆迎战布伦特福德前，三将伤情待定巴锡停赛",
                captured_at="2026-12-10T09:17:00+08:00",
                tags=["原油石化链", "能源化工"],
            )

            # 7. Routine single-company treasury filing MUST be flagged is_company_routine=True
            p_routine = _mk_pair(
                8,
                source="cninfo:announcements",
                title="荣盛石化(002493.SZ)：拟使用不超过45亿元自有资金进行委托理财",
                summary="荣盛石化及子公司拟使用不超过45亿元自有资金进行委托理财与证券投资",
                captured_at="2026-12-10T09:18:00+08:00",
                event_type="other",
                polarity="neutral",
                confirm="official",
                entities=["荣盛石化"],
            )

            all_pairs = [p_tanker_early, p_tanker_official, p_pp, p_eth, p_stale, p_cninfo, p_umbrella_noise, p_routine]
            store.append_l0([p[0] for p in all_pairs])
            store.append_l1([p[1] for p in all_pairs], {p[0].event_id: p[0].date_shard() for p in all_pairs})

            # Attach an L2 record to the PP event to verify automatic L2 binding
            l2_rec = L2ImpulseRecord(
                event_id=p_pp[0].event_id,
                captured_at=p_pp[0].captured_at,
                target_raw="基础化工",
                sector="基础化工",
                target_symbol="159870.SZ",
                t1_date="2026-12-10",
                t3_date="2026-12-14",
                t5_date=None,
                horizon_days=3,
                next_open_gap_pct=0.85,
                open_to_close_t1_pct=1.42,
                max_impulse_3d_pct=3.10,
                close_t3_pct=2.25,
                max_impulse_5d_pct=None,
                close_t5_pct=None,
                labeled_at="2026-12-14T16:00:00+08:00",
            )
            store.append_l2([l2_rec])

            # Snapshot immutable bytes before building views & tracker
            l0_bytes = {d: store.layer_path("l0", d).read_bytes() for d in store.list_dates("l0")}
            l1_bytes = {d: store.layer_path("l1", d).read_bytes() for d in store.list_dates("l1")}

            ds = collect_tracker_dataset(store=store, tracker_cfg=load_tracker_rules())
            self.assertEqual(ds["stats"]["stale_skipped"], 1)
            self.assertEqual(ds["stats"]["dedup_merged"], 1)
            self.assertEqual(ds["stats"]["events_count"], 5)  # tanker(merged), pp, eth, cninfo, routine
            self.assertEqual(ds["stats"]["macro_industry_count"], 4)
            self.assertEqual(ds["stats"]["company_routine_count"], 1)
            self.assertEqual(ds["stats"]["l2_records"], 1)

            routine_ev = next(e for e in ds["events"] if "委托理财" in e["summary"])
            self.assertTrue(routine_ev["is_company_routine"])

            # Verify strict PIT on merged tanker event: keeps earliest captured_at (2026-12-09T22:10) & official confirm
            tanker_ev = next(e for e in ds["events"] if "霍尔木兹" in e["summary"])
            self.assertFalse(tanker_ev["is_company_routine"])
            self.assertEqual(tanker_ev["source_count"], 2)
            self.assertEqual(tanker_ev["confirmation_level"], "official")
            self.assertEqual(tanker_ev["captured_at"], "2026-12-09T22:10:00+08:00")
            self.assertIn("vlcc_shipping", tanker_ev["matched_nodes"])
            self.assertIn("supply_tight", tanker_ev["signal_tags"])
            self.assertIn("risk", tanker_ev["signal_tags"])

            # Verify PP metrics & signals & L2
            pp_ev = next(e for e in ds["events"] if "6.76%" in e["summary"])
            self.assertFalse(pp_ev["is_company_routine"])
            self.assertIn("spot_pp", pp_ev["matched_nodes"])
            self.assertIn("price_up", pp_ev["signal_tags"])
            self.assertIn("price_quote", pp_ev["signal_tags"])
            self.assertIn("6.76%", pp_ev["metrics"])
            self.assertEqual(len(pp_ev["l2"]), 1)
            self.assertEqual(pp_ev["l2"][0]["target_symbol"], "159870.SZ")

            # Verify ethylene adjustment signals & metric
            eth_ev = next(e for e in ds["events"] if "284亿" in e["summary"])
            self.assertIn("ethane_cracker", eth_ev["matched_nodes"])
            self.assertIn("supply_tight", eth_ev["signal_tags"])
            self.assertTrue(any("284亿" in m for m in eth_ev["metrics"]))

            # Verify CNINFO pre-disclosure retained
            cto_ev = next(e for e in ds["events"] if "宝丰能源" in e["summary"])
            self.assertIn("cto_coal_chem", cto_ev["matched_nodes"])
            self.assertIn("supply_loose", cto_ev["signal_tags"])

            # Pre-populate retired derived files to ensure build_archive_views prunes them cleanly
            (data_dir / "views" / "by_sector").mkdir(parents=True, exist_ok=True)
            (data_dir / "docs").mkdir(parents=True, exist_ok=True)
            stale_sec = data_dir / "views" / "by_sector" / "能源化工.md"
            stale_sec.write_text("legacy", encoding="utf-8")
            retired_views_chain = data_dir / "views" / "chain.html"
            retired_views_chain.write_text("legacy", encoding="utf-8")
            retired_docs_chain = data_dir / "docs" / "chain.html"
            retired_docs_chain.write_text("legacy", encoding="utf-8")

            # Build full archive views (includes tracker, NO retired chain.html) & verify immutable L0/L1 untouched
            views_summary = build_archive_views(store=store)
            self.assertEqual(views_summary["tracker"]["primary_chain_id"], "crude_oil_plastics")
            self.assertEqual(views_summary["tracker"]["events_count"], 5)
            self.assertNotIn("chain", views_summary)
            self.assertFalse(stale_sec.exists())
            self.assertFalse(retired_views_chain.exists())
            self.assertFalse(retired_docs_chain.exists())

            for d, raw in l0_bytes.items():
                self.assertEqual(store.layer_path("l0", d).read_bytes(), raw)
            for d, raw in l1_bytes.items():
                self.assertEqual(store.layer_path("l1", d).read_bytes(), raw)

            views_html = data_dir / "views" / "tracker.html"
            docs_html = data_dir / "docs" / "tracker.html"
            docs_index_html = data_dir / "docs" / "index.html"
            self.assertTrue(views_html.is_file())
            self.assertTrue(docs_html.is_file())
            self.assertTrue(docs_index_html.is_file())
            html = docs_html.read_text(encoding="utf-8")
            self.assertEqual(views_html.read_text(encoding="utf-8"), html)
            self.assertNotIn("__TRACKER_BUNDLE_DATA__", html)
            self.assertNotIn("https://cdn.", html)
            self.assertNotIn("./chain.html", html)
            self.assertNotIn("./prices.html", html)
            self.assertNotIn("node-drawer", html)
            self.assertIn("node-map", html)
            self.assertIn("view-dock", html)
            self.assertIn("chain-pop", html)
            self.assertIn("macro-briefing-bar", html)
            self.assertIn("上游谁在推动它", html)
            self.assertIn("edgePolarityMeta", html)
            self.assertIn("hover-card", html)
            self.assertIn("inspector-panel", html)
            self.assertIn("master-tbody", html)
            self.assertIn("tl-slider", html)
            self.assertNotIn("普拉司", html)
            self.assertNotIn("东莞注塑", html)
            self.assertIn("宝丰能源", html)

            # Verify Dual-Market homepage (`docs/index.html`) + lightweight redirect stub (`docs/dashboard.html`)
            index_html = docs_index_html.read_text(encoding="utf-8")
            dash_stub = (data_dir / "docs" / "dashboard.html").read_text(encoding="utf-8")
            self.assertLess(len(dash_stub), 1024)
            self.assertIn("./index.html", dash_stub)
            self.assertIn("./tracker.html", index_html)
            self.assertIn("global-macro-section", index_html)
            self.assertIn("cn-macro-box", index_html)
            self.assertIn("us-macro-box", index_html)
            self.assertNotIn("./prices.html", index_html)
            self.assertNotIn("./chain.html", index_html)
            readme_txt = (data_dir / "views" / "README.md").read_text(encoding="utf-8")
            self.assertIn("views/tracker.html", readme_txt)
            self.assertIn("macro_topic_us_liquidity", readme_txt)
            self.assertNotIn("views/prices.html", readme_txt)
            self.assertNotIn("views/chain.html", readme_txt)

            # Extract embedded JSON payload and ensure it parses cleanly
            m = re.search(r"const BUNDLE = (\{.*?\});\n", html, re.S)
            self.assertIsNotNone(m)
            bundle = json.loads(m.group(1).replace("<\\/", "</"))
            self.assertEqual(bundle["schema_version"], "tracker-bundle-v5")
            self.assertEqual(bundle["default_view"], "macro_global")
            self.assertNotIn("chains", bundle)
            view_ids = [v["id"] for v in bundle["views"]]
            self.assertEqual(
                view_ids[:6],
                [
                    "macro_global",
                    "macro_topic_us_liquidity",
                    "macro_topic_cn_policy",
                    "macro_topic_geopolitics",
                    "sw_industries",
                    "crude_oil_plastics",
                ],
            )
            crude_view = next(v for v in bundle["views"] if v["id"] == "crude_oil_plastics")
            self.assertEqual(crude_view["stats"]["events_count"], 5)
            macro_nodes_map = {n["id"]: n for n in bundle["views"][0]["nodes"]}
            self.assertEqual(macro_nodes_map["us_fed_cycle"]["topic_id"], "macro_topic_us_liquidity")
            self.assertEqual(macro_nodes_map["cn_policy_cycle"]["topic_id"], "macro_topic_cn_policy")
            self.assertEqual(macro_nodes_map["geopolitics_trade"]["topic_id"], "macro_topic_geopolitics")

            # Standalone CLI build-tracker & doctor
            self.assertEqual(cli_main(["build-tracker", "--data-dir", str(data_dir)]), 0)
            self.assertEqual(cli_main(["doctor"]), 0)

    def test_macro_map_sw_industries_and_quotes_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "macro_data"
            store = JsonlArchiveStore(data_dir=data_dir)

            # Persist derived macro quotes snapshot to views/quotes.json (never touching data/l0|l1|l2)
            sample_quotes = {
                "BRENT": {
                    "key": "BRENT",
                    "label": "布伦特原油",
                    "price": 73.42,
                    "change_pct": 1.85,
                    "unit": "美元/桶",
                    "as_of": "2026-12-10T09:15:00+08:00",
                    "source": "public_quote",
                }
            }
            q_path = write_macro_quotes_snapshot(store=store, quotes=sample_quotes)
            self.assertEqual(q_path, data_dir / "views" / "quotes.json")
            loaded_q = load_macro_quotes_snapshot(store)
            self.assertEqual(loaded_q["BRENT"]["price"], 73.42)

            p_fed = _mk_pair(
                101,
                source="flash:cls",
                title="美联储宣布加息25个基点，联邦基金利率目标区间升至4.00%-4.25%",
                summary="美联储加息25个基点至4.00%-4.25%，10年期美债收益率攀升至4.9513%",
                captured_at="2026-12-10T03:05:00+08:00",
                event_type="policy_macro",
                polarity="negative",
                confirm="official",
                unexpected=True,
                impact_scope="macro",
                sectors=["宏观与全市场"],
                tags=["美联储"],
            )
            p_cn = _mk_pair(
                102,
                source="gov:policy",
                title="央行公开市场操作带动DR007跌至1.2685%，创2020年以来新低",
                summary="银行间流动性充裕，DR007跌至1.2685%，财政与货币协同稳增长",
                captured_at="2026-12-10T09:10:00+08:00",
                event_type="policy_macro",
                polarity="positive",
                confirm="official",
                unexpected=False,
                impact_scope="macro",
                sectors=["宏观与全市场", "银行"],
                tags=["央行"],
            )
            p_oil = _mk_pair(
                103,
                source="flash:eastmoney",
                title="霍尔木兹海峡航运受阻，布伦特原油期货走强",
                summary="霍尔木兹海峡局势紧张，国际油价走强，EIA原油库存增加236.1万桶",
                captured_at="2026-12-10T09:20:00+08:00",
                event_type="risk_negative",
                polarity="negative",
                confirm="media_reported",
                unexpected=True,
                impact_scope="industry",
                sectors=["石油石化"],
                tags=["国际原油"],
            )
            p_ai = _mk_pair(
                104,
                source="flash:cls",
                title="英伟达 Blackwell 算力芯片出货量超预期，中际旭创 1.6T 光模块订单饱满",
                summary="英伟达 Blackwell GPU 与 1.6T 光模块需求强劲，推动全球 AI 算力资本开支扩张",
                captured_at="2026-12-10T09:25:00+08:00",
                event_type="industry_supply",
                polarity="positive",
                confirm="official",
                unexpected=True,
                impact_scope="industry",
                sectors=["电子", "通信"],
                tags=["AI算力"],
            )
            pairs = [p_fed, p_cn, p_oil, p_ai]
            store.append_l0([p[0] for p in pairs])
            store.append_l1([p[1] for p in pairs], {p[0].event_id: p[0].date_shard() for p in pairs})

            macro_ds = collect_macro_map_dataset(store=store)
            self.assertEqual(macro_ds["id"], "macro_global")
            self.assertEqual(macro_ds["stats"]["events_count"], 4)
            oil_node = next(n for n in macro_ds["nodes"] if n["id"] == "crude_oil_gas")
            self.assertIsNotNone(oil_node["live_quote"])
            self.assertEqual(oil_node["live_quote"]["price"], 73.42)
            fed_ev = next(e for e in macro_ds["events"] if "美联储" in e["summary"])
            self.assertIn("us_fed_cycle", fed_ev["matched_nodes"])
            self.assertGreater(fed_ev["impact_weight"], 50.0)
            self.assertTrue(any("4.9513%" in h or "4.00%" in h for h in fed_ev["price_hints"]))

            sw_ds = collect_sw_industry_dataset(store=store)
            self.assertEqual(sw_ds["id"], "sw_industries")
            self.assertTrue(sw_ds["default_hide_quiet"])
            self.assertEqual(len(sw_ds["nodes"]), 32)  # 1 Macro Hub + 31 industries
            self.assertGreaterEqual(sw_ds["stats"]["events_count"], 4)
            # Clean node naming: NO redundant "申万一级 · " prefix on any node
            for n in sw_ds["nodes"]:
                self.assertNotIn("申万一级", str(n["name"]))
            # 1:1 Sentiment v2 sync attached to active sectors
            elec_node = next(n for n in sw_ds["nodes"] if n["name"] == "电子")
            self.assertIsNotNone(elec_node["sentiment_sync"])
            self.assertGreater(elec_node["sentiment_sync"]["bull"], 0.0)
            oil_sw = next(n for n in sw_ds["nodes"] if n["name"] == "石油石化")
            self.assertIsNotNone(oil_sw["sentiment_sync"])
            self.assertGreater(oil_sw["sentiment_sync"]["bear"], 0.0)

            # Tech & AI Compute Chain rules & matching
            ai_files = [p for p in discover_tracker_rule_files() if p.name == "tracker_ai_tech.toml"]
            self.assertEqual(len(ai_files), 1)
            ai_ds = collect_tracker_dataset(store=store, tracker_cfg=load_tracker_rules(ai_files[0]))
            self.assertEqual(ai_ds["id"], "ai_tech_chain")
            self.assertEqual(ai_ds["icon"], "💻")
            self.assertEqual(len(ai_ds["nodes"]), 14)
            self.assertEqual(ai_ds["stats"]["events_count"], 1)
            ai_ev = ai_ds["events"][0]
            self.assertIn("gpu_ai_chips", ai_ev["matched_nodes"])
            self.assertIn("optical_cpo", ai_ev["matched_nodes"])

    def test_all_five_chains_nvidia_subpage_and_cross_page_links(self) -> None:
        files = discover_tracker_rule_files()
        file_names = [f.name for f in files]
        for expected in (
            "tracker_crude_oil.toml",
            "tracker_ai_tech.toml",
            "tracker_nvidia_ai.toml",
            "tracker_metals_gold.toml",
            "tracker_new_energy_ev.toml",
        ):
            self.assertIn(expected, file_names)

        # Verify every chain TOML has valid category, intro block, edges & zero fabricated lag_days
        for rpath in files:
            cfg = load_tracker_rules(rpath)
            self.assertTrue(str(cfg.get("category", "")).strip(), f"missing category in {rpath.name}")
            intro = cfg.get("intro")
            self.assertIsInstance(intro, dict, f"missing [intro] in {rpath.name}")
            self.assertTrue(str(intro.get("summary", "")).strip())
            self.assertTrue(str(intro.get("value_chain_flow", "")).strip())
            node_ids = {str(n["id"]) for n in cfg["nodes"]}
            for e in cfg["edges"]:
                self.assertIn(e["source"], node_ids)
                self.assertIn(e["target"], node_ids)
                if rpath.name != "tracker_crude_oil.toml":
                    self.assertNotIn("lag_days", e)

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "full_data"
            store = JsonlArchiveStore(data_dir=data_dir)
            write_macro_quotes_snapshot(
                store=store,
                quotes={
                    "NVDA": {"key": "NVDA", "label": "NVIDIA (NVDA)", "price": 132.82, "change_pct": 2.28, "unit": "美元"},
                    "TSM": {"key": "TSM", "label": "台积电 (TSM)", "price": 341.43, "change_pct": 1.12, "unit": "美元"},
                    "XAU": {"key": "XAU", "label": "COMEX 黄金", "price": 3816.4, "change_pct": 0.38, "unit": "美元/盎司"},
                    "ETF_159997.SZ": {"key": "ETF_159997.SZ", "label": "电子ETF (159997.SZ)", "price": 1.602, "change_pct": 3.51, "unit": "元"},
                    "ETF_512480.SH": {"key": "ETF_512480.SH", "label": "半导体ETF (512480.SH)", "price": 0.856, "change_pct": 3.51, "unit": "元"},
                },
            )

            p_nvda = _mk_pair(
                201,
                source="flash:cls",
                title="英伟达 GB200 NVL72 液冷机柜放量，台积电 CoWoS 扩产叠加中际旭创 1.6T 光模块与沃尔核材高速铜缆需求饱满",
                summary="英伟达 Blackwell 机柜交付加速，台积电 CoWoS 先进封装、1.6T 光模块、高速铜缆与液冷散热全面受益",
                captured_at="2026-12-10T10:15:00+08:00",
                event_type="industry_supply",
                polarity="positive",
                confirm="official",
                unexpected=True,
                impact_scope="industry",
                sectors=["电子", "通信"],
                tags=["AI算力"],
            )
            p_cu = _mk_pair(
                202,
                source="flash:cls",
                title="力拓投资29亿美元延长肯尼科特铜矿开采寿命，LME铜库存减少2400吨",
                summary="力拓投资29亿美元延长铜矿开采寿命，LME期铜库存减少2400吨",
                captured_at="2026-12-10T10:20:00+08:00",
                event_type="industry_supply",
                polarity="positive",
                confirm="media_reported",
                impact_scope="industry",
                sectors=["能源化工"],
                tags=["铜矿"],
            )
            p_gold_flash_ev = RawFeedItem(
                source="flash:wallstreetcn_astock",
                url="https://example.com/gold-flash",
                title="现货黄金日内涨幅达1.5%，报3815.59美元/盎司",
                snippet="现货黄金日内涨幅达1.5%，报3815.59美元/盎司",
                published_at="2026-12-10T10:25:00+08:00",
            ).to_l0_event(captured_at="2026-12-10T10:25:00+08:00")
            p_gold_flash_fact = L1Fact(
                event_id=p_gold_flash_ev.event_id,
                extracted_at="2026-12-10T10:25:00+08:00",
                model_version="deepseek-flash",
                schema_version="l1.v2",
                is_noise=True,
                event_type="other",
                is_unexpected=False,
                origin_market="Global_macro",
                entities=["现货黄金"],
                a_share_link_level="theme_only",
                linked_targets=[],
                key_numbers=["3815.59美元/盎司"],
                fact_summary="现货黄金日内涨幅达1.5%，报3815.59美元/盎司",
                sectors=[],
                tags=[],
                fact_polarity="positive",
                confirmation_level="media_reported",
                impact_scope="macro",
            )

            store.append_l0([p_nvda[0], p_cu[0], p_gold_flash_ev])
            store.append_l1(
                [p_nvda[1], p_cu[1], p_gold_flash_fact],
                {
                    p_nvda[0].event_id: p_nvda[0].date_shard(),
                    p_cu[0].event_id: p_cu[0].date_shard(),
                    p_gold_flash_ev.event_id: p_gold_flash_ev.date_shard(),
                },
            )

            views_res = build_archive_views(store=store)
            tracker_info = views_res["tracker"]
            expected_chains = len(discover_tracker_rule_files())
            self.assertEqual(tracker_info["chains_count"], expected_chains)
            self.assertEqual(tracker_info["chain_subpages"], expected_chains)
            self.assertEqual(tracker_info["macro_topics_count"], 3)
            self.assertIn("nvidia_ai_chain", tracker_info["chain_subpage_ids"])
            self.assertIn("cn_ai_chain", tracker_info["chain_subpage_ids"])

            # Verify chains directory and NVIDIA dedicated subpage exist in both views/ and docs/
            chains_dir_html = (data_dir / "docs" / "chains.html").read_text(encoding="utf-8")
            nv_subpage_html = (data_dir / "docs" / "chains" / "nvidia_ai_chain.html").read_text(encoding="utf-8")
            self.assertTrue((data_dir / "views" / "chains" / "nvidia_ai_chain.html").is_file())
            self.assertIn("英伟达 AI 算力链", chains_dir_html)
            self.assertIn("台积电 CoWoS", nv_subpage_html)
            self.assertIn("高速铜缆", nv_subpage_html)
            self.assertIn("液冷散热", nv_subpage_html)
            self.assertIn("132.82", nv_subpage_html)
            self.assertNotIn("https://cdn.", nv_subpage_html)

            # Verify tracker.html links sector_ai_semi and 电子 to nvidia_ai_chain subpage
            tracker_html = (data_dir / "docs" / "tracker.html").read_text(encoding="utf-8")
            m = re.search(r"const BUNDLE = (\{.*?\});\n", tracker_html, re.S)
            self.assertIsNotNone(m)
            bundle = json.loads(m.group(1).replace("<\\/", "</"))
            macro_view = bundle["views"][0]
            ai_hub = next(n for n in macro_view["nodes"] if n["id"] == "sector_ai_semi")
            self.assertTrue(any(c["id"] == "nvidia_ai_chain" for c in ai_hub["linked_chains"]))
            gold_hub = next(n for n in macro_view["nodes"] if n["id"] == "gold_precious")
            self.assertIn("3815.59", gold_hub["l0_quote_hint"])
            self.assertEqual(gold_hub["live_quote"]["price"], 3816.4)

            sw_view = next(v for v in bundle["views"] if v["id"] == "sw_industries")
            elec_sw = next(n for n in sw_view["nodes"] if n["name"] == "电子")
            self.assertEqual(elec_sw["etf_symbol"], "159997.SZ")
            self.assertEqual(elec_sw["etf_name"], "电子ETF")
            self.assertEqual(elec_sw["live_quote"]["price"], 1.602)
            self.assertTrue(any(c["id"] == "nvidia_ai_chain" for c in elec_sw["linked_chains"]))
            metal_sw = next(n for n in sw_view["nodes"] if n["name"] == "有色金属")
            self.assertIsNotNone(metal_sw["sentiment_sync"])
            self.assertGreater(metal_sw["sentiment_sync"]["total"], 0)

            # Verify macro edges carry explicit polarity effect & plain-Chinese causal mechanism
            rates_to_gold = next(
                e for e in macro_view["edges"] if e["source"] == "global_rates_bonds" and e["target"] == "gold_precious"
            )
            self.assertEqual(rates_to_gold["effect"], "negative")
            self.assertIn("黄金", rates_to_gold["mechanism_zh"])

            # Verify Dual-Market homepage (`docs/index.html`) + lightweight redirect stub (`docs/dashboard.html`)
            index_html = (data_dir / "docs" / "index.html").read_text(encoding="utf-8")
            dash_stub = (data_dir / "docs" / "dashboard.html").read_text(encoding="utf-8")
            self.assertLess(len(dash_stub), 1024)
            self.assertIn("./index.html", dash_stub)
            self.assertIn("./chains.html", index_html)
            self.assertIn("nvidia_ai_chain", index_html)
            self.assertIn("dual_market", index_html)
            self.assertIn("us_ai_semi", index_html)

            # Verify README lists macro topics & industry chain subpages
            readme_txt = (data_dir / "views" / "README.md").read_text(encoding="utf-8")
            self.assertIn("chains/nvidia_ai_chain.html", readme_txt)
            self.assertIn("macro_topic_us_liquidity", readme_txt)

    def test_build_path_tracker_handles_empty_archive_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(data_dir=Path(tmp) / "empty_data")
            info = build_path_tracker(store=store)
            self.assertEqual(info["default_view"], "macro_global")
            self.assertEqual(info["macro_nodes"], 20)
            self.assertEqual(info["macro_topics_count"], 3)
            self.assertEqual(info["events_count"], 0)
            self.assertEqual(info["daily_frames"], 0)
            self.assertTrue((store.data_dir / "docs" / "tracker.html").is_file())
            self.assertTrue((store.data_dir / "docs" / "chains.html").is_file())
            self.assertTrue((store.data_dir / "docs" / "chains" / "nvidia_ai_chain.html").is_file())


if __name__ == "__main__":
    unittest.main()

