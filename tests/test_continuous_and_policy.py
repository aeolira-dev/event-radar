"""Offline unit tests for continuous time-flow, national policy adapters, and layout/curation polish."""

from __future__ import annotations

import json
import unittest
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path

from event_radar.briefing import (
    build_market_report,
    build_structured_signals_panel,
    build_topic_word_cloud,
)
from event_radar.impact import _build_top_shocks
from event_radar.models import UTC_PLUS_8, L0Event, L1Fact
from event_radar.outlook_page import (
    _MACRO_ANCHOR_SPECS,
    SITE_GUIDE_CARDS,
    curate_macro_news,
    parse_upcoming_calendar_entries,
)
from event_radar.provenance import human_source_label, is_official_policy_source
from event_radar.sentiment import compute_market_sentiment, compute_sector_heat_baselines
from event_radar.sessions import build_continuous_checkpoint_spec, resolve_continuous_lookback_days
from event_radar.sources import load_source_configs
from event_radar.sources.base import ADAPTER_REGISTRY, SourceConfig
from event_radar.sources.html_list import HtmlListAdapter
from event_radar.sources.nfra import NfraPolicyAdapter


def _mk_pair(
    eid: str,
    *,
    source: str = "flash:cls",
    title: str = "测试新闻标题",
    summary: str | None = None,
    published_at: str = "2026-12-14T10:00:00+08:00",
    captured_at: str = "2026-12-14T10:05:00+08:00",
    url: str | None = None,
    event_type: str = "policy_macro",
    origin_market: str = "A_share",
    sectors: list[str] | None = None,
    tags: list[str] | None = None,
    polarity: str = "positive",
    confirmation_level: str = "official",
    impact_scope: str = "macro",
    is_unexpected: bool = False,
    entities: list[str] | None = None,
    key_numbers: list[str] | None = None,
) -> tuple[L0Event, L1Fact]:
    ev = L0Event(
        event_id=eid,
        source=source,
        url=url or f"https://example.com/{eid}",
        title=title,
        snippet=summary or title,
        published_at=published_at,
        captured_at=captured_at,
        content_sha256=f"sha_{eid}",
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
        origin_market=origin_market,
        fact_summary=summary or title,
        sectors=sectors if sectors is not None else ["宏观与全市场"],
        tags=tags if tags is not None else [],
        fact_polarity=polarity,
        confirmation_level=confirmation_level,
        impact_scope=impact_scope,
        entities=entities if entities is not None else [],
        a_share_link_level="core_supply_chain",
        linked_targets=[],
        key_numbers=key_numbers if key_numbers is not None else [],
    )
    return ev, fact


class TestContinuousTimeFlow(unittest.TestCase):
    def test_continuous_checkpoint_clamps_live_clock_and_keeps_multi_day_history(self) -> None:
        live_now = datetime(2026, 12, 14, 10, 15, 0, tzinfo=UTC_PLUS_8)
        spec_roll = build_continuous_checkpoint_spec(
            "2026-12-14",
            "rolling",
            lookback_days=21,
            live_now_utc8=live_now,
        )
        self.assertTrue(spec_roll.apply_decay)
        # Clamped to live intraday clock instead of future 23:59:59
        self.assertEqual(spec_roll.as_of_utc8, live_now)
        self.assertEqual(spec_roll.start_utc8.strftime("%Y-%m-%d"), "2026-11-23")

        # Synthetic future event on today pushes clamp up to latest_captured_utc8 so no event is dropped
        latest_cap = datetime(2026, 12, 14, 14, 30, 0, tzinfo=UTC_PLUS_8)
        spec_roll2 = build_continuous_checkpoint_spec(
            "2026-12-14",
            "rolling",
            lookback_days=21,
            live_now_utc8=live_now,
            latest_captured_utc8=latest_cap,
        )
        self.assertEqual(spec_roll2.as_of_utc8, latest_cap)

        # All intraday checkpoints retain multi-week continuous lookback (zero midnight/session cutoff)
        for ckpt, expected_end in (
            ("pre_open", "2026-12-14T09:25:00+08:00"),
            ("session_day", "2026-12-14T15:00:00+08:00"),
            ("post_close", "2026-12-14T23:59:59+08:00"),
        ):
            spec = build_continuous_checkpoint_spec("2026-12-14", ckpt, lookback_days=21)
            self.assertTrue(spec.apply_decay)
            self.assertEqual(spec.start_utc8.strftime("%Y-%m-%d"), "2026-11-23")
            self.assertEqual(spec.end_utc8.isoformat(), expected_end)

        # Auto lookback respects continuous minimum >= 21 days
        self.assertGreaterEqual(resolve_continuous_lookback_days(None), 21)

    def test_official_policy_lag_tolerance_168h_vs_wire_48h(self) -> None:
        # Official ministry notice dated 4 days earlier (96h) must NOT be skipped as stale
        official_pair = _mk_pair(
            "ev_gov_policy",
            source="gov_cn:mof_news",
            title="财政部印发支持科技创新设备更新专项贴息政策通知",
            published_at="2026-12-10T09:00:00+08:00",
            captured_at="2026-12-14T10:00:00+08:00",
            sectors=["电子"],
        )
        # Non-official RSS wire dated 4 days earlier (96h) MUST still be skipped (>48h)
        stale_rss_pair = _mk_pair(
            "ev_rss_stale",
            source="rss:openai",
            title="Stale third-party wire article",
            published_at="2026-12-10T09:00:00+08:00",
            captured_at="2026-12-14T10:00:00+08:00",
            sectors=["电子"],
            confirmation_level="media_reported",
        )
        spec = build_continuous_checkpoint_spec("2026-12-14", "rolling", lookback_days=21)
        snap = compute_market_sentiment(
            [official_pair, stale_rss_pair],
            "2026-12-14",
            window="rolling",
            as_of_utc8=spec.as_of_utc8,
        )
        self.assertEqual(snap.stale_skipped, 1)
        elec = next((s for s in snap.sectors if s.sector == "电子"), None)
        self.assertIsNotNone(elec)
        assert elec is not None
        self.assertEqual(elec.total_count, 1)
        self.assertEqual(elec.events[0].event_id, "ev_gov_policy")

    def test_continuous_24h_heat_baseline_has_no_midnight_cliff(self) -> None:
        # Build 4 prior 24h buckets + strong recent activity at 23:30 previous night, evaluated at 00:30 next morning
        pairs: list[tuple[L0Event, L1Fact]] = []
        base_dt = datetime(2026, 12, 14, 0, 30, 0, tzinfo=UTC_PLUS_8)
        for day_back in range(1, 5):
            ts = (base_dt - timedelta(hours=24 * day_back + 6)).isoformat(timespec="seconds")
            pairs.append(
                _mk_pair(
                    f"ev_prior_{day_back}",
                    title=f"常规半导体行业动态第{day_back}日",
                    published_at=ts,
                    captured_at=ts,
                    sectors=["电子"],
                    impact_scope="industry",
                    confirmation_level="media_reported",
                )
            )
        # 3 fresh events at 23:30 previous calendar day (1 hour before as_of=00:30!)
        for j in range(3):
            ts = (base_dt - timedelta(minutes=60 - j * 10)).isoformat(timespec="seconds")
            pairs.append(
                _mk_pair(
                    f"ev_late_night_{j}",
                    title=f"深夜重磅芯片设备突破事件{j}号",
                    published_at=ts,
                    captured_at=ts,
                    sectors=["电子"],
                    impact_scope="industry",
                    is_unexpected=True,
                )
            )
        # Continuous mode (as_of_utc8 supplied): late-night events belong to active trailing 24h bucket
        cont = compute_sector_heat_baselines(pairs, target_date="2026-12-14", as_of_utc8=base_dt)
        self.assertIn("电子", cont["cn"])
        self.assertGreater(cont["cn"]["电子"]["cur_w"], 0.0)
        self.assertGreaterEqual(cont["cn"]["电子"]["prior_days"], 4)
        self.assertGreater(cont["cn"]["电子"]["ratio"], 1.8)

        # Legacy calendar-day mode (as_of_utc8=None): resets to 0 right after midnight
        legacy = compute_sector_heat_baselines(pairs, target_date="2026-12-14")
        self.assertEqual(legacy["cn"]["电子"]["cur_w"], 0.0)

    def test_word_cloud_continuous_decay_and_bilingual_alias_merge(self) -> None:
        as_of = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC_PLUS_8)
        p1 = _mk_pair(
            "ev_wc_1",
            title="Apple expands AI chip packaging supply chain",
            published_at="2026-12-14T11:00:00+08:00",
            captured_at="2026-12-14T11:00:00+08:00",
            entities=["Apple", "NVIDIA"],
            tags=["加征关税"],
            sectors=["电子"],
        )
        p2 = _mk_pair(
            "ev_wc_2",
            title="苹果新品供应链备货提速，英伟达算力需求延续",
            published_at="2026-12-14T10:30:00+08:00",
            captured_at="2026-12-14T10:30:00+08:00",
            entities=["苹果", "英伟达"],
            tags=["关税"],
            sectors=["电子"],
        )
        p_old = _mk_pair(
            "ev_wc_old",
            title="老旧话题在五天前发生",
            published_at="2026-12-09T10:00:00+08:00",
            captured_at="2026-12-09T10:00:00+08:00",
            entities=["旧主题"],
            sectors=["煤炭"],
        )
        words = build_topic_word_cloud([p1, p2, p_old], target_date="2026-12-14", as_of_utc8=as_of)
        by_word = {w["word"]: w for w in words}
        self.assertIn("苹果", by_word)
        self.assertNotIn("Apple", by_word)
        self.assertEqual(by_word["苹果"]["count"], 2)
        self.assertIn("英伟达", by_word)
        self.assertNotIn("NVIDIA", by_word)
        self.assertIn("关税", by_word)
        self.assertNotIn("加征关税", by_word)
        # Fresh word outranks 5-day-old decayed word
        self.assertGreater(by_word["苹果"]["score"], by_word["旧主题"]["score"])


class TestNationalPolicyCrawlers(unittest.TestCase):
    def test_nfra_json_adapter_parses_normalizes_and_filters(self) -> None:
        today_str = datetime.now(UTC_PLUS_8).strftime("%Y-%m-%d")
        payload = {
            "data": {
                "rows": [
                    {
                        "docId": "1001",
                        "itemId": "925",
                        "docTitle": "国家金融监督管理总局关于印发\r\n《银行业保险业科技金融高质量发展方案》的通知",
                        "docSummary": "推动科技金融增量扩面。",
                        "publishDate": f"{today_str} 10:30:00",
                    },
                    {
                        "docId": "1002",
                        "itemId": "925",
                        "docTitle": "金融监管总局某分局行政处罚信息公示表",
                        "publishDate": f"{today_str} 09:00:00",
                    },
                    {
                        "docId": "1003",
                        "itemId": "925",
                        "docTitle": "十年前的陈旧通知文档标题测试",
                        "publishDate": "2018-01-01 09:00:00",
                    },
                ]
            }
        }
        cfg = SourceConfig(
            id="gov_cn:nfra_policy",
            type="nfra_json",
            enabled=True,
            url="https://www.nfra.gov.cn/cbircweb/DocInfo/SelectDocByItemIdAndChild",
            extra={
                "item_id": "925",
                "author": "金融监管总局",
                "max_age_days": 30,
                "exclude_keywords": ["行政处罚"],
            },
        )
        self.assertIn("nfra_json", ADAPTER_REGISTRY)
        items = NfraPolicyAdapter(cfg, http_fetch=lambda *_: json.dumps(payload).encode("utf-8")).fetch()
        self.assertEqual(len(items), 1)
        self.assertNotIn("\r", items[0].title)
        self.assertNotIn("\n", items[0].title)
        self.assertIn("科技金融高质量发展方案", items[0].title)
        self.assertEqual(
            items[0].url,
            "https://www.nfra.gov.cn/cn/view/pages/ItemDetail.html?docId=1001&itemId=925",
        )
        self.assertEqual(items[0].published_at, f"{today_str}T10:30:00+08:00")

    def test_html_list_year_fallback_mmdd_and_nda_pbc_url_dates(self) -> None:
        today_bjt = datetime.now(UTC_PLUS_8).date()
        mmdd = today_bjt.strftime("%m-%d")
        yyyymmdd = today_bjt.strftime("%Y%m%d")
        fetched_urls: list[str] = []

        sample_html = (
            f'<li><a href="./{yyyymmdd}092000123456_pc.html">国家数据局印发数据要素市场化配置改革意见</a></li>'
            f'<li><a href="./{yyyymmdd}092000999888/index.html">公开市场业务交易公告 [{today_bjt.year}]第100号</a></li>'
            f'<li><a href="/csrc/c100028/c999999/content.shtml">证监会发布资本市场服务科技企业新举措</a><span>{mmdd}</span></li>'
        )

        def fake_fetch(url: str, *_args):
            fetched_urls.append(url)
            if f"gfxwj{today_bjt.year}" in url:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
            return sample_html.encode("utf-8")

        cfg = SourceConfig(
            id="gov_cn:most",
            type="html_list",
            enabled=True,
            url="https://www.most.gov.cn/xxgk/xinxifenlei/fdzdgknr/fgzc/gfxwj/gfxwj{year}/index.html",
            extra={"max_age_days": 30, "allow_mmdd_date": True, "author": "科技部"},
        )
        items = HtmlListAdapter(cfg, http_fetch=fake_fetch).fetch()
        self.assertEqual(len(fetched_urls), 2)
        self.assertIn(f"gfxwj{today_bjt.year}", fetched_urls[0])
        self.assertIn(f"gfxwj{today_bjt.year - 1}", fetched_urls[1])
        self.assertEqual(len(items), 3)
        self.assertEqual([it.published_at[:10] for it in items], [today_bjt.isoformat()] * 3)

    def test_production_sources_include_verified_national_ministries(self) -> None:
        root = Path(__file__).resolve().parents[1]
        cfgs = load_source_configs(root / "config" / "sources.toml")
        by_id = {c.id: c for c in cfgs}
        expected_national = (
            "gov_cn:zhengce_jiedu",
            "gov_cn:pbc_omo",
            "gov_cn:nfra_policy",
            "gov_cn:nfra_news",
            "gov_cn:csrc_news",
            "gov_cn:ndrc_news",
            "gov_cn:mof_news",
            "gov_cn:most_news",
            "gov_cn:sasac",
            "gov_cn:nda_policy",
            "gov_cn:nda_news",
            "gov_cn:mee_policy",
            "gov_cn:moa_news",
            "gov_cn:nbs_releases",
            "rss:gnews_cn_ministries_extra",
        )
        for sid in expected_national:
            self.assertIn(sid, by_id, f"missing source {sid}")
            self.assertTrue(by_id[sid].enabled, f"source {sid} should be enabled")
            if sid.startswith("gov_cn:"):
                self.assertTrue(is_official_policy_source(sid), sid)
                self.assertNotEqual(human_source_label(sid), sid)
        self.assertIn("{year}", by_id["gov_cn:most"].url)


class TestCurationAndLayoutPolish(unittest.TestCase):
    def test_curation_dedupe_number_cleaning_calendar_and_shock_diversity(self) -> None:
        # 1) Macro anchors exact 9 (3x3) and site guide copy fixed to 4 chains
        self.assertEqual(len(_MACRO_ANCHOR_SPECS), 9)
        outlook_guide = next(c for c in SITE_GUIDE_CARDS if c["id"] == "outlook")
        self.assertIn("四条必懂因果传导链", outlook_guide["gets"])

        # 2) Macro news curation strips bare `%` pills, excludes treasury_auction, collapses near-duplicates
        as_of = datetime(2026, 12, 14, 15, 0, 0, tzinfo=UTC_PLUS_8)
        n1 = _mk_pair(
            "ev_cur_1",
            source="gov_cn:pbc_omo",
            title="央行开展1500亿元7天期逆回购操作利率维持1.4%",
            summary="央行开展1500亿元7天期逆回购操作，中标利率维持1.4%稳定流动性",
            captured_at="2026-12-14T09:20:00+08:00",
            published_at="2026-12-14T09:15:00+08:00",
            key_numbers=["5%", "1500亿元", "1.4%", "2026年"],
        )
        n2_dup = _mk_pair(
            "ev_cur_2",
            source="flash:cls",
            title="央行今日开展1500亿元7天期逆回购操作中标利率1.4%维持不变",
            summary="央行今日开展1500亿元7天期逆回购操作，中标利率维持1.4%稳定流动性",
            captured_at="2026-12-14T09:22:00+08:00",
            published_at="2026-12-14T09:20:00+08:00",
            confirmation_level="media_reported",
        )
        n3_auc = _mk_pair(
            "ev_cur_3",
            source="us_treasury:auctions",
            url="https://treasurydirect.gov/a?er_fact=treasury_auction:10Y_2026-12-14",
            title="美债10Y拍卖中标利率4.25%",
            captured_at="2026-12-14T08:00:00+08:00",
            published_at="2026-12-14T08:00:00+08:00",
            origin_market="Global_macro",
        )
        n3_auc[1].model_version = "struct-v1"
        curated = curate_macro_news([n1, n2_dup, n3_auc], target_date="2026-12-14", as_of_utc8=as_of)
        self.assertEqual(len(curated["all"]), 1)
        self.assertNotIn("5%", curated["all"][0]["key_numbers"])
        self.assertNotIn("1500亿元", curated["all"][0]["key_numbers"])  # already in summary text

        # 3) Calendar snapshot dedupe & structured panel snapshot dedupe + source_label
        cal_old = _mk_pair(
            "ev_cal_old",
            source="em:unlock_calendar",
            url="https://em.com/x?er_fact=unlock_calendar:2026-12-12",
            title="未来7日解禁日历：合计市值约280亿元",
            captured_at="2026-12-12T18:00:00+08:00",
            published_at="2026-12-12T18:00:00+08:00",
            event_type="capital_action",
        )
        cal_new = _mk_pair(
            "ev_cal_new",
            source="em:unlock_calendar",
            url="https://em.com/x?er_fact=unlock_calendar:2026-12-14",
            title="未来7日解禁日历：合计市值约310亿元",
            captured_at="2026-12-14T18:00:00+08:00",
            published_at="2026-12-14T18:00:00+08:00",
            event_type="capital_action",
        )
        cal_old[1].model_version = "struct-v1"
        cal_new[1].model_version = "struct-v1"
        cal_res = parse_upcoming_calendar_entries([cal_old, cal_new])
        self.assertEqual(len(cal_res["items"]), 1)
        self.assertIn("310亿元", cal_res["items"][0]["title"])

        panel = build_structured_signals_panel([cal_old, cal_new])
        cal_tab = next(t for t in panel["tabs"] if t["id"] == "calendar")
        self.assertEqual(len(cal_tab["items"]), 1)
        self.assertIn("source_label", cal_tab["items"][0])
        self.assertTrue(cal_tab["items"][0]["source_label"])

        # 4) Shock diversity caps max 2 shocks per supply_chain_entity
        shock_pairs = [
            _mk_pair(
                f"ev_nvda_{i}",
                title=f"NVIDIA GB300 server rack supply chain breakthrough phase {i} with distinct details {100 + i}",
                captured_at=f"2026-12-14T10:0{i}:00+08:00",
                published_at=f"2026-12-14T10:0{i}:00+08:00",
                origin_market="US_tech",
                event_type="industry_supply",
                sectors=["电子"],
                entities=["NVIDIA"],
                is_unexpected=True,
            )
            for i in range(4)
        ]
        spec = build_continuous_checkpoint_spec("2026-12-14", "rolling", lookback_days=21)
        snap = compute_market_sentiment(
            shock_pairs,
            "2026-12-14",
            window="rolling",
            as_of_utc8=spec.as_of_utc8,
        )
        shocks = _build_top_shocks(snap, {}, [], max_shocks=6)
        nvda_shocks = [s for s in shocks if s.get("supply_chain_entity") == "nvidia"]
        self.assertLessEqual(len(nvda_shocks), 2)

        # 5) Report paragraph 2 synthesizes structure rather than copying favored/caution bullets verbatim
        rep = build_market_report(
            date_str="2026-12-14",
            snapshot=snap,
            quotes={},
            impact_report=None,
            cn_weather={"label": "震荡观望", "tone": "neutral"},
            us_weather={"label": "震荡观望", "tone": "neutral"},
            macro_signals={
                "us_risk_gate": {"label": "外盘偏弱", "tone": "warn", "risk_score": -10.0, "anchors": []},
                "super_sectors": [
                    {
                        "id": "hard_tech",
                        "name": "硬科技与AI算力",
                        "icon": "💻",
                        "style": "offensive",
                        "pulse_score": 18.0,
                        "swing_score": 15.0,
                        "pulse_label": "偏多关注",
                        "swing_label": "波段走强",
                        "etf_1d": 1.2,
                        "etf_5d": 2.4,
                        "pos_60d": 48.0,
                        "reasons": ["算力硬件订单放量"],
                    }
                ],
                "top_pulse_focus": [{"id": "hard_tech", "name": "硬科技与AI算力", "icon": "💻", "score": 18.0}],
                "top_swing_focus": [{"id": "hard_tech", "name": "硬科技与AI算力", "icon": "💻", "score": 15.0}],
                "top_avoid": [],
            },
            dual_market={"cn_macro": {"total_count": 3, "regime": "偏暖"}, "us_macro": {"total_count": 2, "regime": "中性"}},
        )
        self.assertEqual(len(rep["sections"]), 3)
        self.assertNotIn("重点看好的方向主要是", rep["sections"][1]["body"])


if __name__ == "__main__":
    unittest.main()
