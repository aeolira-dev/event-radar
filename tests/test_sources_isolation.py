"""Tests for source adapters, single-source failure isolation, CNINFO in-memory PDF preview, and optional Tushare."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import zlib
from datetime import UTC
from pathlib import Path
from unittest.mock import patch

from event_radar.sources.base import BaseSourceAdapter, SourceConfig, collect_all_sources
from event_radar.sources.cninfo import CninfoAnnouncementAdapter, extract_pdf_preview_in_memory
from event_radar.sources.flash_news import parse_cls_telegraph, parse_eastmoney_flash
from event_radar.sources.rss import RssSourceAdapter, parse_rss_or_atom
from event_radar.sources.tushare_news import TushareNewsAdapter, parse_tushare_news_payload


def _build_minimal_pdf(text: str) -> bytes:
    """Create a tiny valid in-memory PDF with FlateDecode text stream (no external libraries)."""
    stream_body = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    compressed = zlib.compress(stream_body)
    return (
        b"%PDF-1.4\n"
        b"1 0 obj << /Length "
        + str(len(compressed)).encode("ascii")
        + b" /Filter /FlateDecode >>\nstream\n"
        + compressed
        + b"\nendstream\nendobj\n%%EOF\n"
    )


class _BrokenAdapter(BaseSourceAdapter):
    def fetch(self):
        raise TimeoutError("simulated network timeout")


class TestSourcesIsolation(unittest.TestCase):
    def test_single_source_failure_never_breaks_healthy_sources(self) -> None:
        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>NVIDIA</title>
          <item>
            <title>NVIDIA Announces GB300 Rack</title>
            <link>https://nvidianews.nvidia.com/gb300?utm_source=rss&amp;ref=feed</link>
            <description>&lt;p&gt;Throughput rises 50%.&lt;/p&gt;</description>
            <pubDate>Tue, 09 Dec 2026 01:15:00 GMT</pubDate>
            <enclosure url="https://nvidianews.nvidia.com/img.png?utm_medium=rss" type="image/png"/>
          </item>
        </channel></rss>"""

        broken_cfg = SourceConfig(id="broken:timeout", type="rss", enabled=True, url="https://bad.local")
        healthy_cfg = SourceConfig(
            id="rss:nvidia", type="rss", enabled=True, url="https://nvidianews.nvidia.com/releases.xml",
            origin_market="US_tech", lang="en",
        )
        disabled_cfg = SourceConfig(id="rss:disabled", type="rss", enabled=False, url="https://skip.local")

        adapters = [
            _BrokenAdapter(broken_cfg),
            RssSourceAdapter(healthy_cfg, http_fetch=lambda *_: rss_xml),
            RssSourceAdapter(disabled_cfg, http_fetch=lambda *_: rss_xml),
        ]

        items, diags = collect_all_sources(adapters)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source, "rss:nvidia")
        self.assertEqual(items[0].media_urls, ["https://nvidianews.nvidia.com/img.png?utm_medium=rss"])
        by_id = {d.source_id: d for d in diags}
        self.assertEqual(by_id["broken:timeout"].status, "error")
        self.assertEqual(by_id["rss:nvidia"].status, "ok")
        self.assertEqual(by_id["rss:disabled"].status, "skipped")

    def test_atom_feed_parsing(self) -> None:
        atom_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>OpenAI News</title>
          <entry>
            <title>Introducing GPT-5 Turbo</title>
            <link rel="alternate" href="https://openai.com/news/gpt-5?ref=atom"/>
            <published>2026-12-09T02:00:00Z</published>
            <summary>Immediate API availability with 40% lower latency.</summary>
          </entry>
        </feed>"""
        items = parse_rss_or_atom(atom_xml, source_id="rss:openai", origin_market="US_tech", lang="en")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "Introducing GPT-5 Turbo")
        self.assertIn("40% lower latency", items[0].snippet)

    def test_cninfo_in_memory_pdf_preview_leaves_zero_files_on_disk(self) -> None:
        cninfo_resp = json.dumps(
            {
                "announcements": [
                    {
                        "secCode": "688981",
                        "secName": "中芯国际",
                        "announcementTitle": "关于签订重大晶圆供货合同的公告",
                        "adjunctUrl": "finalpage/2026-12-09/99901.PDF",
                        "announcementTime": 1796778000000,
                        "announcementId": "99901",
                    }
                ]
            }
        ).encode("utf-8")
        pdf_bytes = _build_minimal_pdf("Contract total value 18.5B RMB YoY +42%")

        def fake_fetch(url: str, _headers: dict, _body: bytes | None, _timeout: int) -> bytes:
            if url.endswith(".PDF"):
                return pdf_bytes
            return cninfo_resp

        with tempfile.TemporaryDirectory() as tmp:
            cwd_before = set(Path(tmp).iterdir())
            cfg = SourceConfig(
                id="cninfo:announcements",
                type="cninfo",
                enabled=True,
                url="http://www.cninfo.com.cn/new/hisAnnouncement/query",
                extra={"fetch_pdf_preview": True, "pdf_max_pages": 2, "pdf_max_bytes": 1_000_000},
            )
            adapter = CninfoAnnouncementAdapter(cfg, http_fetch=fake_fetch)
            items = adapter.fetch()
            cwd_after = set(Path(tmp).iterdir())

        self.assertEqual(cwd_before, cwd_after)
        self.assertEqual(len(items), 1)
        self.assertIn("688981.SH", items[0].title)
        self.assertEqual(items[0].media_urls, ["https://static.cninfo.com.cn/finalpage/2026-12-09/99901.PDF"])
        self.assertIn("18.5B RMB", items[0].extra_text_for_l1)
        # Non-PDF bytes return empty cleanly
        self.assertEqual(extract_pdf_preview_in_memory(b"not a pdf"), "")

    def test_flash_news_and_optional_tushare_graceful_skip(self) -> None:
        em_payload = json.dumps(
            {
                "data": {
                    "fastNewsList": [
                        {
                            "code": "2026120901",
                            "title": "工信部印发算力基础设施高质量发展行动计划",
                            "summary": "提出到2027年算力规模同比增长35%。",
                            "showTime": "2026-12-09 09:05:00",
                        }
                    ]
                }
            }
        ).encode("utf-8")
        em_items = parse_eastmoney_flash(em_payload, source_id="flash:eastmoney")
        self.assertEqual(len(em_items), 1)
        self.assertIn("算力", em_items[0].title)

        cls_payload = json.dumps(
            {
                "data": {
                    "roll_data": [
                        {
                            "id": 8888,
                            "title": "存储芯片合约价Q4环比上涨18%",
                            "content": "行业调研显示DRAM与NAND供给持续紧张。",
                            "ctime": 1796778300,
                        }
                    ]
                }
            }
        ).encode("utf-8")
        cls_items = parse_cls_telegraph(cls_payload, source_id="flash:cls")
        self.assertEqual(len(cls_items), 1)
        self.assertEqual(cls_items[0].url, "https://www.cls.cn/detail/8888")

        # Tushare gracefully skipped when token env absent
        ts_cfg = SourceConfig(id="tushare:news", type="tushare_news", enabled=True, url="https://api.tushare.pro")
        with patch.dict(os.environ, {"TUSHARE_TOKEN": "", "TUSHARE_RAW_TOKEN": ""}, clear=False):
            _, diags = collect_all_sources([TushareNewsAdapter(ts_cfg)])
        self.assertEqual(diags[0].status, "skipped")

        # Tushare payload parser works cleanly when mocked
        ts_resp = json.dumps(
            {
                "code": 0,
                "data": {
                    "fields": ["datetime", "content", "title"],
                    "items": [["2026-12-09 09:10:00", "某半导体设备商获5亿元订单", "半导体订单快讯"]],
                },
            }
        ).encode("utf-8")
        ts_items = parse_tushare_news_payload(ts_resp, source_id="tushare:news")
        self.assertEqual(len(ts_items), 1)
        self.assertIn("5亿元", ts_items[0].snippet)

    def test_sina_flash_and_deepseek_search_adapter(self) -> None:
        from event_radar.sources.deepseek_search import DeepSeekSearchAdapter
        from event_radar.sources.flash_news import parse_sina_flash

        sina_payload = json.dumps(
            {
                "result": {
                    "data": {
                        "feed": {
                            "list": [
                                {
                                    "id": "3999001",
                                    "rich_text": "【工信部发布半导体设备专项支持计划】加速推进先进光刻设备国产替代。",
                                    "create_time": "2026-12-09 14:20:00",
                                    "docurl": "https://finance.sina.com.cn/7x24/3999001.shtml",
                                }
                            ]
                        }
                    }
                }
            }
        ).encode("utf-8")
        sina_items = parse_sina_flash(sina_payload, source_id="flash:sina")
        self.assertEqual(len(sina_items), 1)
        self.assertEqual(sina_items[0].title, "工信部发布半导体设备专项支持计划")

        # DeepSeek Search filters out low authority / low rerank_score results
        ds_resp = json.dumps(
            {
                "results": [
                    {
                        "rerank_score": 2.4,
                        "authority": 3,
                        "title": "Anthropic Launches Claude 5 Sonnet",
                        "url": "https://www.anthropic.com/news/claude-5",
                        "snippet": "Immediate release with 60% faster coding speed.",
                        "summary": "Anthropic officially releases Claude 5 Sonnet.",
                        "site_name": "Anthropic",
                        "date": "2026-12-09T02:00:00+00:00",
                    },
                    {
                        "rerank_score": 0.8,
                        "authority": 0,
                        "title": "Low quality spam blog",
                        "url": "https://spam.example/post",
                        "snippet": "noise",
                        "summary": "noise",
                        "site_name": "Spam",
                        "date": None,
                    },
                ]
            }
        ).encode("utf-8")

        ds_cfg = SourceConfig(
            id="deepseek_search:focus",
            type="deepseek_search",
            enabled=True,
            url="https://api.deepseek.com/v1/tools/search",
            extra={
                "queries": ["Anthropic Claude after:{today}"],
                "min_authority": 2,
                "min_rerank_score": 1.5,
            },
        )
        with patch.dict(os.environ, {"LLM_API_KEY": "sk-mocktest1234567890"}, clear=False):
            adapter = DeepSeekSearchAdapter(ds_cfg, http_fetch=lambda *_: ds_resp)
            ds_items = adapter.fetch()
        self.assertEqual(len(ds_items), 1)
        self.assertEqual(ds_items[0].title, "Anthropic Launches Claude 5 Sonnet")

    def test_cls_v1_signing_and_wallstreetcn_adapter(self) -> None:
        from event_radar.sources.flash_news import (
            ClsFlashAdapter,
            WallstreetcnFlashAdapter,
            compute_cls_sign,
        )

        captured_urls: list[str] = []
        cls_resp = json.dumps(
            {
                "errno": 0,
                "data": {
                    "roll_data": [
                        {
                            "id": 223344,
                            "title": "工信部加快光芯片产线升级",
                            "content": "多地推进高速光模块及光芯片国产替代。",
                            "ctime": 1796780000,
                            "level": "A",
                        }
                    ]
                },
            }
        ).encode("utf-8")

        def fake_cls_fetch(url: str, _headers: dict, _body: bytes | None, _timeout: int) -> bytes:
            captured_urls.append(url)
            return cls_resp

        cls_cfg = SourceConfig(
            id="flash:cls",
            type="flash_cls",
            enabled=True,
            url="https://www.cls.cn/v1/roll/get_roll_list",
            extra={"rn": 30},
        )
        cls_items = ClsFlashAdapter(cls_cfg, http_fetch=fake_cls_fetch).fetch()
        self.assertEqual(len(cls_items), 1)
        self.assertEqual(cls_items[0].url, "https://www.cls.cn/detail/223344")
        expected_sign = compute_cls_sign(
            {
                "appName": "CailianpressWeb",
                "last_time": "",
                "os": "web",
                "refresh_type": "1",
                "rn": "30",
                "sv": "7.7.5",
            }
        )
        self.assertIn(f"sign={expected_sign}", captured_urls[0])

        # WallstreetCN adapter
        wscn_resp = json.dumps(
            {
                "code": 20000,
                "data": {
                    "items": [
                        {
                            "id": 998877,
                            "title": "美联储会议纪要释放鸽派信号",
                            "content_text": "多位官员支持在通胀回落背景下适度降息。",
                            "display_time": 1796781000,
                            "score": 2,
                            "channels": ["global-channel"],
                            "uri": "https://wallstreetcn.com/livenews/998877",
                        }
                    ]
                },
            }
        ).encode("utf-8")
        wscn_cfg = SourceConfig(
            id="flash:wallstreetcn_global",
            type="flash_wallstreetcn",
            enabled=True,
            url="https://api-one-wscn.awtmt.com/apiv1/content/lives",
            origin_market="Global_macro",
            extra={"channel": "global-channel", "limit": 20},
        )
        wscn_items = WallstreetcnFlashAdapter(wscn_cfg, http_fetch=lambda *_: wscn_resp).fetch()
        self.assertEqual(len(wscn_items), 1)
        self.assertEqual(wscn_items[0].origin_market_hint, "Global_macro")
        self.assertEqual(wscn_items[0].metadata["importance"], 2)

    def test_sec_edgar_adapter_and_deepseek_schedule_gate(self) -> None:
        from datetime import datetime

        from event_radar.models import UTC_PLUS_8
        from event_radar.sources.base import build_source_adapter, load_source_configs
        from event_radar.sources.deepseek_search import DeepSeekSearchAdapter
        from event_radar.sources.sec_edgar import SecEdgarAdapter

        atom_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>NVIDIA CORP (0001045810) (Filer)</title>
          <entry>
            <title>8-K - Current report</title>
            <link rel="alternate" href="https://www.sec.gov/Archives/edgar/data/1045810/000104581026000099-index.htm"/>
            <updated>2026-12-09T01:30:00-05:00</updated>
            <summary>Item 2.02 Results of Operations and Financial Condition.</summary>
          </entry>
        </feed>"""

        seen_headers: list[dict[str, str]] = []

        def fake_sec_fetch(url: str, headers: dict[str, str], _body: bytes | None, _timeout: int) -> bytes:
            seen_headers.append(headers)
            if "0001046179" in url:
                raise TimeoutError("simulated single issuer timeout")
            return atom_xml

        sec_cfg = SourceConfig(
            id="sec_edgar:bigtech",
            type="sec_edgar",
            enabled=True,
            url="https://www.sec.gov/cgi-bin/browse-edgar",
            origin_market="US_tech",
            lang="en",
            extra={
                "delay_sec": 0,
                "sec_user_agent": "event-radar/0.3 (contact@example.com)",
                "companies": [
                    {"name": "NVIDIA", "ticker": "NVDA", "cik": "0001045810", "form": "8-K"},
                    {"name": "TSMC", "ticker": "TSM", "cik": "0001046179", "form": "6-K"},
                ],
            },
        )
        sec_items = SecEdgarAdapter(sec_cfg, http_fetch=fake_sec_fetch).fetch()
        self.assertEqual(len(sec_items), 1)
        self.assertIn("NVIDIA (NVDA)", sec_items[0].title)
        self.assertEqual(seen_headers[0]["User-Agent"], "event-radar/0.3 (contact@example.com)")

        # Modern SEC data.sec.gov/submissions JSON API parsing (including 8-K item mapping)
        sec_json_payload = json.dumps(
            {
                "name": "NVIDIA CORP",
                "filings": {
                    "recent": {
                        "form": ["4", "8-K", "10-Q"],
                        "accessionNumber": [
                            "0001045810-26-000010",
                            "0001045810-26-000099",
                            "0001045810-26-000050",
                        ],
                        "filingDate": ["2026-12-08", "2026-12-09", "2026-11-20"],
                        "acceptanceDateTime": [
                            "2026-12-08T17:00:00.000Z",
                            "2026-12-09T01:30:00.000Z",
                            "2026-11-20T21:00:00.000Z",
                        ],
                        "primaryDocument": ["form4.xml", "nvda-20261209.htm", "nvda-10q.htm"],
                        "primaryDocDescription": ["FORM 4", "8-K", "10-Q"],
                        "items": [[], ["2.02", "9.01"], []],
                    }
                },
            }
        ).encode("utf-8")
        json_cfg = SourceConfig(
            id="sec_edgar:bigtech",
            type="sec_edgar",
            enabled=True,
            url="https://data.sec.gov/submissions",
            origin_market="US_tech",
            lang="en",
            extra={
                "delay_sec": 0,
                "sec_user_agent": "EventRadar Research contact@example.com",
                "companies": [
                    {"name": "NVIDIA", "ticker": "NVDA", "cik": "0001045810", "form": "8-K"},
                ],
            },
        )
        json_urls: list[str] = []

        def fake_json_fetch(url: str, _headers: dict[str, str], _body: bytes | None, _timeout: int) -> bytes:
            json_urls.append(url)
            return sec_json_payload

        json_items = SecEdgarAdapter(json_cfg, http_fetch=fake_json_fetch).fetch()
        self.assertEqual(json_urls[0], "https://data.sec.gov/submissions/CIK0001045810.json")
        self.assertEqual(len(json_items), 1)
        self.assertIn("SEC 8-K · NVIDIA (NVDA)", json_items[0].title)
        self.assertIn("Results of Operations", json_items[0].title)
        self.assertEqual(
            json_items[0].url,
            "https://www.sec.gov/Archives/edgar/data/1045810/000104581026000099/nvda-20261209.htm",
        )

        # DeepSeek schedule gate skips outside window without calling HTTP
        called = False

        def should_not_call(*_args: object) -> bytes:
            nonlocal called
            called = True
            return b"{}"

        ds_cfg = SourceConfig(
            id="deepseek_search:focus",
            type="deepseek_search",
            enabled=True,
            url="https://api.deepseek.com/v1/tools/search",
            extra={
                "queries": ["半导体 after:{today}"],
                "schedule_hours_utc8": [8, 12, 17],
                "schedule_max_minute": 20,
            },
        )
        off_window_dt = datetime(2026, 12, 9, 10, 30, 0, tzinfo=UTC_PLUS_8)
        with (
            patch.dict(os.environ, {"LLM_API_KEY": "sk-mocktest1234567890"}, clear=False),
            patch("event_radar.sources.deepseek_search.now_utc8", return_value=off_window_dt),
        ):
            _, diags = collect_all_sources([DeepSeekSearchAdapter(ds_cfg, http_fetch=should_not_call)])
        self.assertFalse(called)
        self.assertEqual(diags[0].status, "skipped")
        self.assertIn("outside scheduled UTC+8 window", diags[0].message)

        # Verify every configured source in config/sources.toml loads & builds cleanly
        configs = load_source_configs()
        self.assertGreaterEqual(len(configs), 20)
        for cfg in configs:
            adapter = build_source_adapter(cfg)
            self.assertEqual(adapter.config.id, cfg.id)

        # Verify migrated BSE 920xxx code normalizes to .BJ
        from event_radar.config import normalize_ashare_code

        self.assertEqual(normalize_ashare_code("920982"), "920982.BJ")
        self.assertEqual(normalize_ashare_code("688981"), "688981.SH")
        self.assertEqual(normalize_ashare_code("002594"), "002594.SZ")

    def test_gov_cn_policy_adapter_filtering(self) -> None:
        from event_radar.sources.gov_cn import GovCnPolicyAdapter

        raw_json = json.dumps(
            [
                {
                    "TITLE": "国务院办公厅关于加力扩围实施消费品以旧换新政策的通知",
                    "SUB_TITLE": "",
                    "URL": "https://www.gov.cn/zhengce/202612/content_9991.htm",
                    "DOCRELPUBTIME": "2026-12-09",
                },
                {
                    "TITLE": "某领导致电祝贺外宾当选",
                    "SUB_TITLE": "",
                    "URL": "https://www.gov.cn/yaowen/202612/content_9992.htm",
                    "DOCRELPUBTIME": "2026-12-09",
                },
            ],
            ensure_ascii=False,
        ).encode("utf-8")

        cfg = SourceConfig(
            id="gov_cn:yaowen_policy",
            type="gov_cn_json",
            enabled=True,
            url="https://www.gov.cn/yaowen/liebiao/YAOWENLIEBIAO.json",
            origin_market="A_share",
            lang="zh",
            extra={
                "include_keywords": ["国务院", "以旧换新", "经济"],
                "exclude_keywords": ["致电", "贺电"],
            },
        )
        items = GovCnPolicyAdapter(cfg, http_fetch=lambda *_: raw_json).fetch()
        self.assertEqual(len(items), 1)
        self.assertIn("以旧换新", items[0].title)
        self.assertEqual(items[0].published_at, "2026-12-09T09:00:00+08:00")

    def test_rss_official_stub_snippet_enrichment(self) -> None:
        from datetime import datetime
        from email.utils import format_datetime

        from event_radar.sources.rss import RssSourceAdapter

        pub_rfc2822 = format_datetime(datetime.now(UTC))
        rss_xml = f"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel><title>Federal Reserve</title>
  <item>
    <title>Federal Reserve issues FOMC statement</title>
    <link>https://www.federalreserve.gov/newsevents/pressreleases/monetary20261209a.htm</link>
    <description>Federal Reserve issues FOMC statement</description>
    <pubDate>{pub_rfc2822}</pubDate>
  </item>
</channel></rss>""".encode()

        fed_html = b"""<html><body><div id="article">
          <p>For release at 2:00 p.m. EST</p>
          <p>The Committee decided to raise the target range for the federal funds rate by 1/4 percentage point to 4 to 4-1/4 percent, in support of the Federal Reserve's dual mandate.</p>
          <p>For media inquiries, please email media@frb.gov.</p>
        </div></body></html>"""

        def fake_fetch(url: str, *_args):
            if url.endswith("press_monetary.xml"):
                return rss_xml
            if url.endswith("monetary20261209a.htm"):
                return fed_html
            raise AssertionError(f"Unexpected URL: {url}")

        cfg = SourceConfig(
            id="rss:fed_monetary",
            type="rss",
            enabled=True,
            url="https://www.federalreserve.gov/feeds/press_monetary.xml",
            origin_market="Global_macro",
            lang="en",
            extra={"enrich_stub_snippet": True},
        )
        items = RssSourceAdapter(cfg, http_fetch=fake_fetch).fetch()
        self.assertEqual(len(items), 1)
        self.assertIn("1/4 percentage point to 4 to 4-1/4 percent", items[0].snippet)
        self.assertLessEqual(len(items[0].snippet), 240)
        self.assertEqual(items[0].raw_fulltext, "")


if __name__ == "__main__":
    unittest.main()
