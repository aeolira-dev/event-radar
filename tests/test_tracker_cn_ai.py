"""Offline integrity & matching tests for China AI chain and upgraded v2 AI/Nvidia trackers."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from event_radar.chain_pages import build_chain_pages
from event_radar.config import load_toml, project_root
from event_radar.models import L1Fact, RawFeedItem
from event_radar.path_tracker import (
    classify_identifier,
    collect_tracker_dataset,
    discover_tracker_rule_files,
    node_identifiers,
    normalize_identifier,
)
from event_radar.storage import JsonlArchiveStore


class TestAiTrackersV2(unittest.TestCase):
    def test_all_ai_trackers_schema_and_graph_integrity(self) -> None:
        files = [p.name for p in discover_tracker_rule_files()]
        self.assertIn("tracker_cn_ai.toml", files)
        self.assertIn("tracker_ai_tech.toml", files)
        self.assertIn("tracker_nvidia_ai.toml", files)

        for fname in ("tracker_cn_ai.toml", "tracker_ai_tech.toml", "tracker_nvidia_ai.toml"):
            cfg = load_toml(project_root() / "rules" / fname)
            self.assertEqual(cfg.get("version"), "tracker-v2", msg=fname)
            stage_indices = {int(s["index"]) for s in cfg["stages"]}
            route_ids = {str(r["id"]) for r in cfg["routes"]}
            self.assertIn("all", route_ids, msg=fname)

            node_ids: set[str] = set()
            for node in cfg["nodes"]:
                nid = str(node["id"])
                self.assertNotIn(nid, node_ids, msg=f"duplicate node {nid} in {fname}")
                node_ids.add(nid)
                self.assertIn(int(node["stage"]), stage_indices, msg=f"bad stage on {nid}")
                for r in node.get("routes", []):
                    self.assertIn(r, route_ids, msg=f"unknown route {r} on {nid} in {fname}")
                ids = node_identifiers(node)
                for c in ids["companies"]:
                    if c["code"]:
                        norm = normalize_identifier(c["code"])
                        self.assertTrue(
                            classify_identifier(norm) in ("cn", "hk", "us"),
                            msg=f"invalid code {c} on {nid} in {fname}",
                        )

            for edge in cfg["edges"]:
                self.assertIn(edge["source"], node_ids, msg=f"bad edge source {edge} in {fname}")
                self.assertIn(edge["target"], node_ids, msg=f"bad edge target {edge} in {fname}")

    def test_cn_ai_covers_all_core_companies_and_routes(self) -> None:
        cfg = load_toml(project_root() / "rules" / "tracker_cn_ai.toml")
        node_ids = {n["id"] for n in cfg["nodes"]}
        for required_company in (
            "co_deepseek",
            "co_alibaba",
            "co_bytedance",
            "co_tencent",
            "co_huawei",
            "co_baidu",
            "co_kimi",
            "co_zhipu",
            "co_minimax",
            "co_stepfun",
            "co_iflytek",
            "co_sensetime",
        ):
            self.assertIn(required_company, node_ids)
        # Every company node must participate in at least one upstream and one downstream edge
        edges = cfg["edges"]
        for cid in (
            "co_deepseek",
            "co_alibaba",
            "co_bytedance",
            "co_tencent",
            "co_huawei",
            "co_baidu",
            "co_kimi",
            "co_zhipu",
            "co_minimax",
            "co_stepfun",
            "co_iflytek",
            "co_sensetime",
        ):
            ups = [e for e in edges if e["target"] == cid]
            downs = [e for e in edges if e["source"] == cid]
            self.assertGreaterEqual(len(ups), 1, msg=f"{cid} missing upstream edge")
            self.assertGreaterEqual(len(downs), 1, msg=f"{cid} missing downstream edge")

    def test_cn_ai_code_matching_and_html_build(self) -> None:
        cfg = load_toml(project_root() / "rules" / "tracker_cn_ai.toml")
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(Path(tmp))
            samples = [
                ("zhipu_struct", "https://www.hkexnews.hk/?er_fact=holder_trade%3A2513.HK%3A2026-12-10", "智谱核心股东增持", ["2513.HK"], "co_zhipu"),
                ("gpu_struct", "https://www.cninfo.com.cn/new/disclosure/stock?stockCode=688795&er_fact=buyback%3A688795.SH%3A2026-12-10", "摩尔线程公告回购", ["688795.SH"], "cn_ascend_chip"),
                ("ds_news", "https://cls.cn/ds-1", "DeepSeek 发布新一代开源推理模型，昇腾与海光同步完成适配", [], "co_deepseek"),
            ]
            l0s, l1s, dates = [], [], {}
            for _tag, url, title, targets, _expected in samples:
                ev = RawFeedItem(
                    source="test:src",
                    url=url,
                    title=title,
                    snippet=title,
                    published_at="2026-12-10T16:30:00+08:00",
                ).to_l0_event(captured_at="2026-12-10T16:31:00+08:00")
                l0s.append(ev)
                dates[ev.event_id] = "2026-12-10"
                l1s.append(
                    L1Fact(
                        event_id=ev.event_id,
                        extracted_at="2026-12-10T16:31:00+08:00",
                        model_version="struct-v1" if "er_fact=" in url else "rule-fallback-v2",
                        schema_version="l1.v2",
                        is_noise=False,
                        event_type="capital_action" if "er_fact=" in url else "product_launch",
                        is_unexpected=True,
                        origin_market="A_share",
                        entities=[],
                        a_share_link_level="direct_company" if targets else "core_supply_chain",
                        linked_targets=targets,
                        key_numbers=["5亿元"] if targets else [],
                        fact_summary=title,
                        sectors=["计算机"],
                        tags=["AI"],
                        fact_polarity="positive",
                        confirmation_level="official",
                        impact_scope="company" if targets else "industry",
                    )
                )
            store.append_l0(l0s)
            store.append_l1(l1s, event_dates=dates)

            ds = collect_tracker_dataset(store, tracker_cfg=cfg, max_days=7)
            hits_by_title = {e["summary"]: set(e["matched_nodes"]) for e in ds["events"]}
            self.assertIn("co_zhipu", hits_by_title["智谱核心股东增持"])
            self.assertIn("cn_ascend_chip", hits_by_title["摩尔线程公告回购"])
            self.assertIn("co_deepseek", hits_by_title["DeepSeek 发布新一代开源推理模型，昇腾与海光同步完成适配"])
            self.assertIn("cn_ascend_chip", hits_by_title["DeepSeek 发布新一代开源推理模型，昇腾与海光同步完成适配"])

            res = build_chain_pages(store, [ds])
            self.assertIn("cn_ai_chain", res["subpage_ids"])
            html_out = (Path(tmp) / "views" / "chains" / "cn_ai_chain.html").read_text(encoding="utf-8")
            self.assertIn("DeepSeek", html_out)
            self.assertIn("2513.HK", html_out)
            self.assertIn("688795.SH", html_out)


if __name__ == "__main__":
    unittest.main()
