"""Offline unit tests for source hygiene, domain-bucketed concurrency, XML sanitizer, and Southbound flow."""

from __future__ import annotations

import json
import time
import unittest
from pathlib import Path
from typing import Any

from event_radar.models import RawFeedItem, now_utc8
from event_radar.sources import load_source_configs
from event_radar.sources.base import BaseSourceAdapter, SourceConfig, collect_all_sources
from event_radar.sources.eastmoney_data import EastmoneySouthboundAdapter
from event_radar.sources.fact_builders import build_southbound
from event_radar.sources.rss import RssSourceAdapter, parse_rss_or_atom


class _StubAdapter(BaseSourceAdapter):
    def __init__(
        self,
        source_id: str,
        url: str,
        delay_sec: float = 0.0,
        fail: bool = False,
        timestamps: list[tuple[str, float]] | None = None,
    ) -> None:
        super().__init__(
            SourceConfig(
                id=source_id,
                type="rss",
                url=url,
                enabled=True,
            )
        )
        self.delay_sec = delay_sec
        self.fail = fail
        self.timestamps = timestamps

    def fetch(self) -> list[RawFeedItem]:
        if self.timestamps is not None:
            self.timestamps.append((self.config.id, time.monotonic()))
        if self.delay_sec > 0:
            time.sleep(self.delay_sec)
        if self.fail:
            raise RuntimeError("simulated source failure")
        return [
            RawFeedItem(
                source=self.config.id,
                url=f"{self.config.url}/item",
                title=f"Title from {self.config.id}",
                snippet="Objective snippet",
            )
        ]


class TestSourcesHygiene(unittest.TestCase):
    def test_domain_bucketed_concurrency_order_isolation_and_same_host_serialization(self) -> None:
        events_log: list[tuple[str, float]] = []
        # Two adapters on host A (must run serially on same host) + others on distinct hosts (parallel)
        adapters = [
            _StubAdapter("a1", "https://host-a.example/feed1", delay_sec=0.05, timestamps=events_log),
            _StubAdapter("b1", "https://host-b.example/feed1", delay_sec=0.05, timestamps=events_log),
            _StubAdapter("a2", "https://host-a.example/feed2", delay_sec=0.02, timestamps=events_log),
            _StubAdapter("c_bad", "https://host-c.example/feed1", fail=True, timestamps=events_log),
            _StubAdapter("d1", "https://host-d.example/feed1", delay_sec=0.02, timestamps=events_log),
        ]
        items, diags = collect_all_sources(
            adapters,
            max_workers=4,
            host_delays={"host-a.example": 0.04},
        )

        # Deterministic ordering matching input adapter order
        self.assertEqual([d.source_id for d in diags], ["a1", "b1", "a2", "c_bad", "d1"])
        self.assertEqual([d.status for d in diags], ["ok", "ok", "ok", "error", "ok"])
        self.assertEqual([it.source for it in items], ["a1", "b1", "a2", "d1"])

        # Verify a2 started strictly after a1 completed + host delay (>= 0.075s gap)
        ts_by_id = dict(events_log)
        self.assertGreaterEqual(ts_by_id["a2"] - ts_by_id["a1"], 0.075)

    def test_rss_xml_sanitizer_recovers_bare_ampersand_and_control_chars(self) -> None:
        malformed_rss = (
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b'<rss version="2.0"><channel><title>36Kr & Tech</title>\n'
            b"<item>\n"
            b"<title>AI & Chip Supply\x0b Chain Update</title>\n"
            b"<link>https://36kr.com/p/123456?a=1&b=2</link>\n"
            b"<description>R&D investment jumps 35%\x07 in Q4.</description>\n"
            b"<pubDate>Mon, 14 Dec 2026 08:00:00 +0800</pubDate>\n"
            b"</item></channel></rss>"
        )
        entries = parse_rss_or_atom(malformed_rss, source_id="rss:36kr_tech")
        self.assertEqual(len(entries), 1)
        self.assertIn("AI & Chip Supply", entries[0].title)
        self.assertEqual(entries[0].url, "https://36kr.com/p/123456?a=1&b=2")
        self.assertIn("R&D investment jumps 35%", entries[0].snippet)

    def test_rss_exclude_regex_filters_pollution(self) -> None:
        rss_bytes = (
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b'<rss version="2.0"><channel><title>Test</title>\n'
            b"<item><title>\xe7\x99\xbd\xe9\x93\xb6\xe5\xb8\x82\xe4\xbc\x9a\xe5\xae\x81\xe5\x8e\xbf\xe5\x8f\x91\xe7\x94\x9f\xe5\x9c\xb0\xe9\x9c\x87</title>"
            b"<link>https://example.com/baiyin-city</link><description>\xe7\x94\x98\xe8\x82\x83\xe7\x99\xbd\xe9\x93\xb6\xe5\xb8\x82</description></item>\n"
            b"<item><title>COMEX\xe7\x99\xbd\xe9\x93\xb6\xe6\x9c\x9f\xe8\xb4\xa7\xe5\xa4\xa7\xe6\xb6\xa84.2%</title>"
            b"<link>https://example.com/comex-silver</link><description>\xe7\x8e\xb0\xe8\xb4\xa7\xe9\xbb\x84\xe9\x87\x91\xe7\x99\xbd\xe9\x93\xb6\xe8\xb5\xb0\xe5\xbc\xba</description></item>\n"
            b"</channel></rss>"
        )
        cfg = SourceConfig(
            id="rss:test_silver",
            type="rss",
            url="https://example.com/rss",
            extra={
                "exclude_keywords": ["白银市", "地震"],
                "exclude_regex": [r"会宁|公测"],
            },
        )
        adapter = RssSourceAdapter(
            cfg,
            http_fetch=lambda _u, _h, _b, _t: rss_bytes,
        )
        items = adapter.fetch()
        self.assertEqual(len(items), 1)
        self.assertIn("COMEX白银期货", items[0].title)

    def test_eastmoney_southbound_adapter_builds_structured_fact(self) -> None:
        from event_radar.sources.structured import fact_kind_from_url

        today = now_utc8().strftime("%Y-%m-%d")
        sample_resp: dict[str, Any] = {
            "result": {
                "data": [
                    {
                        "TRADE_DATE": f"{today} 00:00:00",
                        "MUTUAL_TYPE": "002",
                        "DEAL_AMT": 68420.5,  # 百万元 -> 684.21 亿港元
                        "NET_DEAL_AMT": 3850.0,
                    },
                    {
                        "TRADE_DATE": f"{today} 00:00:00",
                        "MUTUAL_TYPE": "004",
                        "DEAL_AMT": 51200.0,
                        "NET_DEAL_AMT": 2450.0,
                    },
                ]
            }
        }
        payload_bytes = json.dumps(sample_resp).encode("utf-8")
        cfg = SourceConfig(
            id="em:southbound",
            type="structured",
            url="https://datacenter-web.eastmoney.com/api/data/v1/get",
            extra={"lookback_days": 5},
        )
        adapter = EastmoneySouthboundAdapter(
            cfg,
            http_fetch=lambda _u, _h, _b, _t: payload_bytes,
        )
        items = adapter.fetch()
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(fact_kind_from_url(it.url), "southbound")
        self.assertIn(today, it.url)
        self.assertIn("南向资金", it.title)
        self.assertIn("structured_l1", it.metadata)
        sl1 = it.metadata["structured_l1"]
        self.assertEqual(sl1["event_type"], "fund_flow")
        self.assertEqual(sl1["fact_polarity"], "positive")
        self.assertIn("南向资金", sl1["tags"])

        # Direct builder check for large net outflow (>=100亿港元 triggers is_unexpected)
        sf = build_southbound(
            source="em:southbound",
            trade_date=today,
            net_buy_hkd=-120.4e8,
            turnover_hkd=1196.2e8,
        )
        self.assertIsNotNone(sf)
        assert sf is not None
        self.assertEqual(sf.fact_polarity, "negative")
        self.assertTrue(sf.is_unexpected)

    def test_production_sources_config_hygiene(self) -> None:
        root = Path(__file__).resolve().parents[1]
        cfgs = load_source_configs(root / "config" / "sources.toml")
        by_id = {c.id: c for c in cfgs}
        # Zero duplicate IDs
        self.assertEqual(len(by_id), len(cfgs))
        # Newly added high-value sources must be active
        for must_enable in ("em:southbound", "rss:fed_speeches", "rss:gnews_hk_tech"):
            self.assertIn(must_enable, by_id)
            self.assertTrue(by_id[must_enable].enabled, must_enable)
        # Retired / broken / 100%-noise sources must stay disabled
        for must_disable in (
            "rss:fda_press",
            "rss:doe_news",
            "rss:gnews_livelihood_agri",
            "rss:gnews_household_services",
        ):
            if must_disable in by_id:
                self.assertFalse(by_id[must_disable].enabled, must_disable)
        # Consolidated Google News count stays well under rate-limit danger zone
        enabled_gnews = [
            c.id
            for c in cfgs
            if c.enabled and "news.google.com" in str(c.url)
        ]
        self.assertLessEqual(len(enabled_gnews), 18)
        # SEC EDGAR bigtech replaced COIN with ORCL & ANET
        sec_tickers = {c["ticker"] for c in by_id["sec_edgar:bigtech"].extra["companies"]}
        self.assertNotIn("COIN", sec_tickers)
        self.assertIn("ORCL", sec_tickers)
        self.assertIn("ANET", sec_tickers)
        # Silver pollution guards present
        gold_excl = set(by_id["rss:gnews_metals_gold"].extra.get("exclude_keywords", []))
        self.assertIn("白银市", gold_excl)
        self.assertIn("白银之城", gold_excl)


if __name__ == "__main__":
    unittest.main()
