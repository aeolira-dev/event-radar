"""Offline unit tests for production hardening: price_history/L2 integrity, chain slimming, alert coalescing, L1 batching, dedupe, RSS/429 resilience, and MCP tools."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
from datetime import datetime
from email.message import Message
from pathlib import Path
from typing import Any

from event_radar.chain_pages import _slim_chain_for_subpage
from event_radar.cli import main as cli_main
from event_radar.dedupe import DEFAULT_AGGREGATOR_PREFIXES, filter_flash_near_duplicates
from event_radar.extractor import L1Extractor, LlmConfig, RuleFallbackExtractor
from event_radar.labeling import load_bars_from_price_history
from event_radar.mcp_server import run_mcp_stdio
from event_radar.models import UTC_PLUS_8, L1Fact, L2ImpulseRecord, RawFeedItem
from event_radar.notifier import NotificationDispatcher, NotifierConfig, evaluate_alert_gate
from event_radar.quotes import (
    merge_live_quotes_into_history,
    parse_sina_quote_trade_date,
    should_refresh_price_history,
    write_macro_quotes_snapshot,
    write_price_history_snapshot,
)
from event_radar.scorecard import build_source_scorecard
from event_radar.scoring import run_score_replay
from event_radar.security import SecretLeakGuard
from event_radar.sources.base import BaseSourceAdapter, SourceConfig, _run_single_adapter
from event_radar.sources.rss import parse_rss_or_atom
from event_radar.storage import JsonlArchiveStore, NotificationStateStore
from event_radar.templates import load_template


class _Flaky429Adapter(BaseSourceAdapter):
    def __init__(self) -> None:
        super().__init__(SourceConfig(id="rss:gnews_test", type="rss", url="https://news.google.com/rss/test"))
        self.calls = 0

    def fetch(self) -> list[RawFeedItem]:
        self.calls += 1
        if self.calls == 1:
            hdrs = Message()
            hdrs["Retry-After"] = "1"
            raise urllib.error.HTTPError(self.config.url, 429, "Too Many Requests", hdrs, None)
        return [
            RawFeedItem(
                source=self.config.id,
                url="https://example.com/recovered",
                title="Recovered after 429 backoff",
                snippet="Clean item",
            )
        ]


class TestProductionHardening(unittest.TestCase):
    def test_quotes_trade_date_weekend_pruning_and_holiday_clone_guard(self) -> None:
        # 1. Real exchange trade date extraction across Sina formats
        ashare_raw = ",".join(["沪深300", "3993.1", "3989.75", "3999.6", "4021.1", "3988.0"] + ["0"] * 24 + ["2026-12-14", "11:30:00"])
        self.assertEqual(parse_sina_quote_trade_date(ashare_raw, "ashare"), "2026-12-14")
        self.assertEqual(
            parse_sina_quote_trade_date("英伟达,132.8,2.28,2026-12-11 16:00:00,2.9", "gb"),
            "2026-12-11",
        )
        self.assertEqual(
            parse_sina_quote_trade_date("89.87,,89.8,89.9,90.1,88.9,13:00:00,89.7,89.9,0,4,4,2026-12-11,布伦特", "hf"),
            "2026-12-11",
        )

        # 2. Weekend bars are stripped, cloned holiday/pre-open bars are ignored, and authoritative intraday OHLC replaces stale lows
        history = {
            "CSI300": [
                {"d": "2026-12-11", "o": 3976.23, "h": 3995.91, "l": 3952.37, "c": 3989.75},
                {"d": "2026-12-12", "o": 3976.23, "h": 3995.91, "l": 3952.37, "c": 3989.75},  # Sat (synthetic)
                {"d": "2026-12-13", "o": 3976.23, "h": 3995.91, "l": 3952.37, "c": 3989.75},  # Sun (synthetic)
            ]
        }
        # Saturday live quote must NOT create a Saturday bar
        m_sat = merge_live_quotes_into_history(
            history,
            {
                "CSI300": {
                    "price": 3989.75,
                    "open": 3976.23,
                    "high": 3995.91,
                    "low": 3952.37,
                    "as_of": "2026-12-12T10:00:00+08:00",
                    "trade_date": "2026-12-11",
                }
            },
        )
        self.assertEqual([b["d"] for b in m_sat["CSI300"]], ["2026-12-11"])

        # Pre-open Monday quote cloning Friday OHLC identically without trade_date must NOT append fake Monday bar
        m_clone = merge_live_quotes_into_history(
            m_sat,
            {
                "CSI300": {
                    "price": 3989.75,
                    "open": 3976.23,
                    "high": 3995.91,
                    "low": 3952.37,
                    "as_of": "2026-12-14T08:00:00+08:00",
                }
            },
        )
        self.assertEqual([b["d"] for b in m_clone["CSI300"]], ["2026-12-11"])

        # Real Monday intraday bar with full OHLC replaces any stale low
        m_mon = merge_live_quotes_into_history(
            {"CSI300": [*m_sat["CSI300"], {"d": "2026-12-14", "o": 3993.1, "h": 4021.09, "l": 3952.37, "c": 3999.61}]},
            {
                "CSI300": {
                    "price": 4005.0,
                    "open": 3993.1,
                    "high": 4021.09,
                    "low": 3988.5,
                    "trade_date": "2026-12-14",
                    "as_of": "2026-12-14T11:30:00+08:00",
                }
            },
        )
        self.assertEqual(m_mon["CSI300"][-1]["l"], 3988.5)

        # 3. write_price_history_snapshot self-heals existing weekend bars & tracks history_synced_at
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(Path(tmp))
            write_price_history_snapshot(store, history_map=history, merge_existing=False)
            raw = json.loads((store.data_dir / "views" / "price_history.json").read_text(encoding="utf-8"))
            self.assertEqual([b["d"] for b in raw["series"]["CSI300"]], ["2026-12-11"])
            self.assertIn("history_synced_at", raw)
            # Only 1 symbol present (<80% expected) -> should_refresh_price_history returns True
            self.assertTrue(should_refresh_price_history(store))

    def test_l2_loader_blocks_weekend_and_incomplete_intraday_and_scorecard_dedupes_horizons(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(Path(tmp))
            ph_path = store.data_dir / "views" / "price_history.json"
            ph_path.parent.mkdir(parents=True, exist_ok=True)
            ph_payload = {
                "updated_at": "2026-12-14T12:30:00+08:00",  # Midday before 15:05 close!
                "count": 1,
                "series": {
                    "ETF_159997.SZ": [
                        {"d": "2026-12-10", "o": 1.00, "h": 1.02, "l": 0.99, "c": 1.01},
                        {"d": "2026-12-11", "o": 1.02, "h": 1.05, "l": 1.01, "c": 1.04},
                        {"d": "2026-12-12", "o": 1.02, "h": 1.05, "l": 1.01, "c": 1.04},  # Sat
                        {"d": "2026-12-13", "o": 1.02, "h": 1.05, "l": 1.01, "c": 1.04},  # Sun
                        {"d": "2026-12-14", "o": 1.05, "h": 1.06, "l": 1.04, "c": 1.05},  # Unfinished intraday Mon
                    ]
                },
            }
            ph_path.write_text(json.dumps(ph_payload), encoding="utf-8")

            bars = load_bars_from_price_history(
                ph_path,
                now_dt=datetime(2026, 12, 14, 12, 30, 0, tzinfo=UTC_PLUS_8),
            )
            self.assertEqual([b.trade_date for b in bars["159997.SZ"]], ["2026-12-10", "2026-12-11"])

            # After 15:05 close with a post-close snapshot, 2026-12-14 becomes eligible (weekends still excluded)
            ph_payload["updated_at"] = "2026-12-14T15:15:00+08:00"
            ph_path.write_text(json.dumps(ph_payload), encoding="utf-8")
            bars_eod = load_bars_from_price_history(
                ph_path,
                now_dt=datetime(2026, 12, 14, 15, 15, 0, tzinfo=UTC_PLUS_8),
            )
            self.assertEqual([b.trade_date for b in bars_eod["159997.SZ"]], ["2026-12-10", "2026-12-11", "2026-12-14"])

            # Scorecard & score_replay must deduplicate multi-horizon L2 rows and ignore weekend t1_date rows
            ev = RawFeedItem(
                source="flash:cls",
                url="https://example.com/e1",
                title="芯片大单落地",
                snippet="芯片大单",
            ).to_l0_event(captured_at="2026-12-10T08:30:00+08:00")
            fact = L1Fact(
                event_id=ev.event_id,
                extracted_at="2026-12-10T08:30:05+08:00",
                model_version="deepseek-flash",
                schema_version="l1.v2",
                is_noise=False,
                event_type="major_order",
                is_unexpected=True,
                origin_market="A_share",
                entities=["中芯国际"],
                a_share_link_level="core_supply_chain",
                linked_targets=["电子"],
                key_numbers=["10亿元"],
                fact_summary="芯片大单落地",
                sectors=["电子"],
                tags=["订单落地"],
                fact_polarity="positive",
                confirmation_level="official",
                impact_scope="industry",
            )
            store.append_l0([ev])
            store.append_l1([fact], {ev.event_id: "2026-12-10"})
            store.append_l2(
                [
                    L2ImpulseRecord(
                        event_id=ev.event_id,
                        captured_at=ev.captured_at,
                        target_raw="电子",
                        sector="电子",
                        target_symbol="159997.SZ",
                        t1_date="2026-12-10",
                        t3_date=None,
                        t5_date=None,
                        horizon_days=1,
                        next_open_gap_pct=2.0,
                        open_to_close_t1_pct=1.0,
                        max_impulse_3d_pct=None,
                        close_t3_pct=None,
                        max_impulse_5d_pct=None,
                        close_t5_pct=None,
                        labeled_at="2026-12-10T16:00:00+08:00",
                    ),
                    L2ImpulseRecord(
                        event_id=ev.event_id,
                        captured_at=ev.captured_at,
                        target_raw="电子",
                        sector="电子",
                        target_symbol="159997.SZ",
                        t1_date="2026-12-10",
                        t3_date="2026-12-14",
                        t5_date=None,
                        horizon_days=3,
                        next_open_gap_pct=2.0,
                        open_to_close_t1_pct=1.0,
                        max_impulse_3d_pct=4.0,
                        close_t3_pct=3.5,
                        max_impulse_5d_pct=None,
                        close_t5_pct=None,
                        labeled_at="2026-12-14T16:00:00+08:00",
                    ),
                    L2ImpulseRecord(
                        event_id=ev.event_id,
                        captured_at=ev.captured_at,
                        target_raw="电子",
                        sector="电子",
                        target_symbol="512480.SH",
                        t1_date="2026-12-12",  # Legacy Saturday row -> ignored
                        t3_date=None,
                        t5_date=None,
                        horizon_days=1,
                        next_open_gap_pct=-5.0,
                        open_to_close_t1_pct=-2.0,
                        max_impulse_3d_pct=None,
                        close_t3_pct=None,
                        max_impulse_5d_pct=None,
                        close_t5_pct=None,
                        labeled_at="2026-12-13T16:00:00+08:00",
                    ),
                ]
            )
            card = build_source_scorecard(store, days=7, date_to="2026-12-14")
            row = card["rows"][0]
            self.assertEqual(row["l2_n"], 1)
            self.assertEqual(row["hit_rate_pct"], 100.0)

            replay = run_score_replay(store, group_by="event_type")
            self.assertEqual(replay["total_samples"], 1)

    def test_chain_subpage_slimming_caps_events_and_strips_unused_l2(self) -> None:
        raw_events = [
            {
                "event_id": f"ev_{i:04d}",
                "captured_at": f"2026-12-14T{i % 24:02d}:00:00+08:00",
                "title": f"Same text {i}",
                "summary": f"Same text {i}",
                "impact_weight": float(i % 20),
                "is_company_routine": (i % 5 == 0),
                "matched_nodes": [f"node_{i % 6}"],
                "l2": [{"target_symbol": "159997.SZ", "next_open_gap_pct": 1.2}],
            }
            for i in range(600)
        ]
        slim = _slim_chain_for_subpage({"id": "ai_tech_chain", "events": raw_events}, max_non_routine=80, max_routine=10)
        self.assertLessEqual(len(slim["events"]), 90)
        for ev in slim["events"]:
            self.assertNotIn("l2", ev)
            self.assertNotIn("title", ev)

    def test_alert_gate_tightening_coalescing_and_digest_idempotency(self) -> None:
        ev_rumor = RawFeedItem(
            source="flash:sina",
            url="https://example.com/rumor",
            title="市场传闻某芯片大厂突然大涨价",
            snippet="传闻称晶圆代工涨价",
        ).to_l0_event(captured_at="2026-12-14T10:00:00+08:00")
        f_rumor = L1Fact(
            event_id=ev_rumor.event_id,
            extracted_at="2026-12-14T10:00:05+08:00",
            model_version="deepseek-flash",
            schema_version="l1.v2",
            is_noise=False,
            event_type="industry_supply",
            is_unexpected=True,
            origin_market="A_share",
            entities=["中芯国际"],
            a_share_link_level="core_supply_chain",
            linked_targets=["电子"],
            key_numbers=[],
            fact_summary="传闻晶圆代工涨价",
            sectors=["电子"],
            tags=["涨价"],
            fact_polarity="positive",
            confirmation_level="rumor_or_commentary",
            impact_scope="industry",
        )
        self.assertFalse(evaluate_alert_gate(ev_rumor, f_rumor).should_notify)

        f_other = L1Fact.from_dict({**f_rumor.to_dict(), "confirmation_level": "media_reported", "event_type": "other"})
        self.assertFalse(evaluate_alert_gate(ev_rumor, f_other).should_notify)

        # Burst coalescing: 5 distinct valid alerts with max_single=2 -> 2 individual + 1 coalesced summary (3 sends total)
        sent_bodies: list[dict[str, Any]] = []

        def fake_post(_url: str, _hdrs: dict[str, str], body: bytes, _t: int) -> bytes:
            sent_bodies.append(json.loads(body.decode("utf-8")))
            return b'{"ok":true}'

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            # Seed a stale 30-day-old entry to test TTL pruning
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "notified.jsonl").write_text(
                json.dumps(
                    {
                        "event_id": "ev_old_expired",
                        "title_fingerprint": "fp_old",
                        "mode": "realtime",
                        "notified_at": "2020-01-01T00:00:00+08:00",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            state_store = NotificationStateStore(state_dir, retention_days=14)
            self.assertFalse(state_store.is_notified("ev_old_expired", "fp_old"))

            pairs = []
            for i in range(5):
                ev = RawFeedItem(
                    source="cninfo:announcements",
                    url=f"https://example.com/order/{i}",
                    title=f"龙头公司{i}签订{10 + i}亿元重大晶圆代工供货合同",
                    snippet="重大合同落地",
                ).to_l0_event(captured_at="2026-12-14T10:00:00+08:00")
                fact = L1Fact.from_dict(
                    {
                        **f_rumor.to_dict(),
                        "event_id": ev.event_id,
                        "event_type": "major_order",
                        "confirmation_level": "official",
                        "fact_summary": f"龙头公司{i}签订{10 + i}亿元重大合同",
                    }
                )
                pairs.append((ev, fact))

            dispatcher = NotificationDispatcher(
                config=NotifierConfig(
                    telegram_bot_token="123:mock",
                    telegram_chat_id="-100",
                    max_single_alerts_per_run=2,
                ),
                state_store=state_store,
                guard=SecretLeakGuard(env={}),
                http_post=fake_post,
            )
            res = dispatcher.dispatch_events(pairs)
            self.assertEqual(res["triggered"], 5)
            self.assertEqual(res["sent"], 3)  # 2 singles + 1 coalesced summary
            self.assertEqual(res["coalesced"], 3)
            self.assertIn("突发线索聚合", sent_bodies[-1]["text"])

            # Digest slot idempotency
            self.assertFalse(state_store.is_digest_sent("2026-12-14", "morning"))
            state_store.mark_digest_sent("2026-12-14", "morning")
            reloaded = NotificationStateStore(state_dir)
            self.assertTrue(reloaded.is_digest_sent("2026-12-14", "morning"))
            self.assertFalse(reloaded.is_digest_sent("2026-12-14", "evening"))

    def test_extractor_sw2021_normalization_cninfo_preservation_and_micro_batch(self) -> None:
        ev_cninfo = RawFeedItem(
            source="cninfo:announcements",
            url="https://www.cninfo.com.cn/detail?stockCode=600519&id=1",
            title="贵州茅台(600519.SH)：关于披露重大经营数据的公告",
            snippet="公司披露年度经营数据。",
            lang="zh",
        ).to_l0_event(captured_at="2026-12-14T10:00:00+08:00")
        ev_ai = RawFeedItem(
            source="rss:nvidia",
            url="https://example.com/ai-cluster",
            title="NVIDIA expands AI data center cluster capacity",
            snippet="GPU shipments surge 45%.",
            lang="en",
        ).to_l0_event(captured_at="2026-12-14T10:01:00+08:00")

        http_calls = 0

        def mock_batch_post(_url: str, _hdrs: dict[str, str], body: bytes, _t: int) -> bytes:
            nonlocal http_calls
            http_calls += 1
            payload = {
                "items": [
                    {
                        "event_id": ev_cninfo.event_id,
                        "is_noise": False,
                        "event_type": "earnings_surprise",
                        "is_unexpected": False,
                        "origin_market": "A_share",
                        "fact_summary": "贵州茅台披露年度经营数据。",
                        "sectors": [],  # LLM omitted sector & stock code!
                        "tags": ["经营数据"],
                        "fact_polarity": "positive",
                        "confirmation_level": "official",
                        "impact_scope": "company",
                        "entities": ["贵州茅台"],
                        "a_share_link_level": "theme_only",
                        "linked_targets": [],
                        "key_numbers": [],
                    },
                    {
                        "event_id": ev_ai.event_id,
                        "is_noise": False,
                        "event_type": "industry_supply",
                        "is_unexpected": True,
                        "origin_market": "US_tech",
                        "fact_summary": "英伟达扩大AI算力集群产能，出货增长45%。",
                        "sectors": ["AI算力"],  # Non-SW2021 alias must normalize!
                        "tags": ["AI算力"],
                        "fact_polarity": "positive",
                        "confirmation_level": "official",
                        "impact_scope": "industry",
                        "entities": ["NVIDIA"],
                        "a_share_link_level": "core_supply_chain",
                        "linked_targets": ["AI算力"],
                        "key_numbers": ["45%"],
                    },
                ]
            }
            return json.dumps({"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]}).encode(
                "utf-8"
            )

        extractor = L1Extractor(
            llm_config=LlmConfig(
                base_url="https://api.deepseek.com/v1",
                api_key="mock",
                model="deepseek-flash",
                batch_size=6,
                concurrency=2,
            ),
            http_post=mock_batch_post,
        )
        facts = extractor.extract_batch(
            [
                (ev_cninfo, "", {"stock_code": "600519.SH", "stock_name": "贵州茅台"}, "A_share"),
                (ev_ai, "", {}, "US_tech"),
            ]
        )
        self.assertEqual(http_calls, 1)  # 2 events processed in 1 micro-batch HTTP call!
        self.assertEqual(len(facts), 2)
        # cninfo official stock code + SW2021 sector preserved despite empty LLM fields
        self.assertEqual(facts[0].a_share_link_level, "direct_company")
        self.assertIn("600519.SH", facts[0].linked_targets)
        self.assertEqual(facts[0].sectors, ["食品饮料"])
        # Non-SW2021 "AI算力" normalized to official SW2021 sectors
        self.assertNotIn("AI算力", facts[1].sectors)
        self.assertTrue(any(s in ("电子", "通信", "计算机") for s in facts[1].sectors))

    def test_gnews_dedupe_promo_noise_lenient_rss_and_429_retry(self) -> None:
        # Promo spam filtered by deterministic rules before LLM
        rf = RuleFallbackExtractor()
        spam = RawFeedItem(
            source="rss:gnews_consumer_tech",
            url="https://example.com/promo",
            title="Polymarket promo code CBS SPORTS unlocks $200 bonus",
            snippet="Claim sportsbook offer today",
            lang="en",
        ).to_l0_event(captured_at="2026-12-14T10:00:00+08:00")
        self.assertTrue(rf.extract(spam).is_noise)

        # Google News cross-outlet duplicate collapses cleanly
        g1 = RawFeedItem(
            source="rss:gnews_us_pol_tariff_trade",
            url="https://news.google.com/1",
            title="Canada and India conclude trade deal talks on energy - Reuters",
            snippet="Reuters coverage",
            published_at="2026-12-14T09:00:00+08:00",
        ).to_l0_event(captured_at="2026-12-14T09:05:00+08:00")
        g2 = RawFeedItem(
            source="rss:gnews_us_pol_tariff_trade",
            url="https://news.google.com/2",
            title="Canada and India conclude trade deal talks on energy - Bloomberg",
            snippet="Bloomberg coverage",
            published_at="2026-12-14T09:02:00+08:00",
        ).to_l0_event(captured_at="2026-12-14T09:06:00+08:00")
        kept, dropped = filter_flash_near_duplicates([g1, g2], prefixes=DEFAULT_AGGREGATOR_PREFIXES)
        self.assertEqual(len(kept), 1)
        self.assertEqual(len(dropped), 1)

        # Lenient RSS parser recovers malformed unclosed HTML tag inside XML description
        broken_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b"<rss><channel><item>\n"
            b"<title>36Kr Broken Tag Test</title>\n"
            b"<link>https://36kr.com/p/999</link>\n"
            b"<description>Bad <img src=x> unclosed tag & raw text</description>\n"
            b"<pubDate>Mon, 14 Dec 2026 09:00:00 +0800</pubDate>\n"
            b"</item></channel></rss>"
        )
        parsed = parse_rss_or_atom(broken_xml, source_id="rss:36kr_tech")
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].url, "https://36kr.com/p/999")

        # 429 retry recovers on second attempt
        adapter = _Flaky429Adapter()
        items, diag = _run_single_adapter(adapter, retry_on_429=True, retry_429_delay_sec=0.0)
        self.assertEqual(diag.status, "ok")
        self.assertEqual(len(items), 1)
        self.assertEqual(adapter.calls, 2)

    def test_mcp_newest_first_and_new_tools_plus_templates_loader(self) -> None:
        # Bundled HTML templates load cleanly
        for tpl in ("dashboard.html", "outlook.html", "tracker.html", "chains_index.html", "chain_subpage.html"):
            self.assertIn("<!DOCTYPE html>", load_template(tpl))

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            state_dir = Path(tmp) / "state"
            store = JsonlArchiveStore(data_dir)

            # Seed 2 dates to verify list_events returns newest first
            for d_str, title in (("2026-12-10", "Oldest event"), ("2026-12-14", "Newest event")):
                ev = RawFeedItem(
                    source="flash:cls",
                    url=f"https://example.com/{d_str}",
                    title=title,
                    snippet=title,
                ).to_l0_event(captured_at=f"{d_str}T10:00:00+08:00")
                fact = L1Fact(
                    event_id=ev.event_id,
                    extracted_at=f"{d_str}T10:00:05+08:00",
                    model_version="rule-fallback-v2",
                    schema_version="l1.v2",
                    is_noise=False,
                    event_type="major_order",
                    is_unexpected=True,
                    origin_market="A_share",
                    entities=["中芯国际"],
                    a_share_link_level="core_supply_chain",
                    linked_targets=["电子"],
                    key_numbers=[],
                    fact_summary=title,
                    sectors=["电子"],
                    tags=["测试"],
                    fact_polarity="positive",
                    confirmation_level="official",
                    impact_scope="industry",
                )
                store.append_l0([ev])
                store.append_l1([fact], {ev.event_id: d_str})

            write_macro_quotes_snapshot(
                store,
                {"CSI300": {"key": "CSI300", "label": "沪深300", "price": 4000.0, "change_pct": 0.5}},
            )

            # Verify CLI digest --polish-only works offline cleanly
            self.assertEqual(cli_main(["digest", "--data-dir", str(data_dir), "--polish-only", "--no-polish"]), 0)

            reqs = [
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_events", "arguments": {"limit": 1}}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "source_scorecard", "arguments": {"days": 7, "date_to": "2026-12-14", "format": "json"}}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "daily_brief", "arguments": {"date": "2026-12-14"}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "live_quotes", "arguments": {"keys": ["CSI300"]}}},
            ]
            in_buf = io.BytesIO("".join(json.dumps(r) + "\n" for r in reqs).encode("utf-8"))
            out_buf = io.BytesIO()
            run_mcp_stdio(data_dir=data_dir, state_dir=state_dir, in_stream=in_buf, out_stream=out_buf)
            resps = [json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines() if line.strip()]

            ev_list = json.loads(resps[0]["result"]["content"][0]["text"])
            self.assertEqual(ev_list["events"][0]["l0"]["title"], "Newest event")

            sc_json = json.loads(resps[1]["result"]["content"][0]["text"])
            self.assertEqual(sc_json["total_l0"], 2)

            brief_json = json.loads(resps[2]["result"]["content"][0]["text"])
            self.assertIn("active_summary", brief_json)
            self.assertIn("rule_one_liner", brief_json)

            quotes_json = json.loads(resps[3]["result"]["content"][0]["text"])
            self.assertEqual(quotes_json["count"], 1)
            self.assertIn("CSI300", quotes_json["quotes"])


if __name__ == "__main__":
    unittest.main()
