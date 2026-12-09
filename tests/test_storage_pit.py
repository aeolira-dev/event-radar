"""Tests for L0/L1 append-only immutability, dual timestamps, dedup, snippet cap, and fulltext guard."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from event_radar.models import SNIPPET_MAX_LEN, L0Event, L1Fact, RawFeedItem
from event_radar.security import SecretLeakError, SecretLeakGuard
from event_radar.storage import JsonlArchiveStore


class TestStorageAndPit(unittest.TestCase):
    def test_l0_snippet_hard_cap_and_dual_timestamps(self) -> None:
        long_body = "客观事实正文" * 200  # 1200 chars -> must be truncated <= 240
        raw = RawFeedItem(
            source="rss:nvidia",
            url="https://nvidianews.nvidia.com/post/1?utm_source=x&spm=123",
            title="NVIDIA Launch",
            snippet=long_body,
            published_at="2026-12-09T01:00:00Z",
            lang="en",
            raw_fulltext=long_body,
        )
        ev = raw.to_l0_event(captured_at="2026-12-09T09:15:30+08:00")
        self.assertLessEqual(len(ev.snippet), SNIPPET_MAX_LEN)
        self.assertEqual(ev.url, "https://nvidianews.nvidia.com/post/1")
        self.assertEqual(ev.captured_at, "2026-12-09T09:15:30+08:00")
        self.assertEqual(ev.published_at, "2026-12-09T09:00:00+08:00")

    def test_overseas_timestamps_unified_to_utc8(self) -> None:
        from event_radar.models import normalize_timestamp_iso

        fb = "2026-12-09T00:00:00+08:00"
        # ISO-8601 US Eastern (-05:00) -> UTC+8 (+13h)
        self.assertEqual(
            normalize_timestamp_iso("2026-12-08T16:30:00-05:00", fb),
            "2026-12-09T05:30:00+08:00",
        )
        # RFC 2822 EST / PST / GMT -> UTC+8
        self.assertEqual(
            normalize_timestamp_iso("Tue, 08 Dec 2026 16:00:00 EST", fb),
            "2026-12-09T05:00:00+08:00",
        )
        self.assertEqual(
            normalize_timestamp_iso("Tue, 08 Dec 2026 13:00:00 PST", fb),
            "2026-12-09T05:00:00+08:00",
        )
        self.assertEqual(
            normalize_timestamp_iso("Tue, 08 Dec 2026 21:00:00 GMT", fb),
            "2026-12-09T05:00:00+08:00",
        )
        # Naive English timestamp defaults to UTC -> UTC+8; naive Chinese defaults to UTC+8
        ev_en = RawFeedItem(
            source="rss:bloomberg_tech",
            url="https://example.com/tz/en",
            title="US Tech Update",
            snippet="Sample",
            published_at="2026-12-09 01:00:00",
            lang="en",
        ).to_l0_event(captured_at="2026-12-09T10:00:00+08:00")
        ev_zh = RawFeedItem(
            source="flash:cls",
            url="https://example.com/tz/zh",
            title="A股快讯",
            snippet="示例",
            published_at="2026-12-09 09:00:00",
            lang="zh",
        ).to_l0_event(captured_at="2026-12-09T10:00:00+08:00")
        self.assertEqual(ev_en.published_at, "2026-12-09T09:00:00+08:00")
        self.assertEqual(ev_zh.published_at, "2026-12-09T09:00:00+08:00")

    def test_l0_append_only_immutability_and_triple_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            store = JsonlArchiveStore(data_dir=data_dir)

            ev1 = RawFeedItem(
                source="rss:nvidia",
                url="https://nvidianews.nvidia.com/post/1?utm_source=a",
                title="NVIDIA Unveils GB300",
                snippet="Throughput up 50%.",
                published_at="2026-12-09T08:00:00+08:00",
            ).to_l0_event(captured_at="2026-12-09T09:00:00+08:00")

            written1, skipped1 = store.append_l0([ev1])
            self.assertEqual(len(written1), 1)
            self.assertEqual(skipped1, 0)

            shard = store.layer_path("l0", "2026-12-09")
            bytes_after_first = shard.read_bytes()

            # Same URL with different tracking param + same content hash -> must be skipped
            ev1_dup = RawFeedItem(
                source="rss:nvidia",
                url="https://nvidianews.nvidia.com/post/1?ref=different",
                title="NVIDIA Unveils GB300",
                snippet="Throughput up 50%.",
                published_at="2026-12-09T08:00:00+08:00",
            ).to_l0_event(captured_at="2026-12-09T09:15:00+08:00")

            ev2 = RawFeedItem(
                source="rss:openai",
                url="https://openai.com/news/new-release",
                title="OpenAI Launches Reasoning Model",
                snippet="Cost cut by 40%.",
                published_at="2026-12-09T09:10:00+08:00",
            ).to_l0_event(captured_at="2026-12-09T09:15:00+08:00")

            written2, skipped2 = store.append_l0([ev1_dup, ev2])
            self.assertEqual(len(written2), 1)
            self.assertEqual(skipped2, 1)

            # Verify first line bytes were NEVER modified (strict append-only)
            bytes_after_second = shard.read_bytes()
            self.assertTrue(bytes_after_second.startswith(bytes_after_first))
            self.assertEqual(len(list(store.iter_l0())), 2)

    def test_fulltext_dir_must_be_outside_data_dir_and_secret_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "public_data"
            local_ft = Path(tmp) / "local_raw_fulltext"

            # Putting fulltext inside public data_dir must raise ValueError
            with self.assertRaises(ValueError):
                JsonlArchiveStore(data_dir=data_dir, local_fulltext_dir=data_dir / "fulltext")

            guard = SecretLeakGuard(env={"LLM_API_KEY": "sk-secret1234567890abcdef"})
            store = JsonlArchiveStore(data_dir=data_dir, guard=guard, local_fulltext_dir=local_ft)

            ev_clean = RawFeedItem(
                source="rss:apple",
                url="https://apple.com/newsroom/1",
                title="Apple News",
                snippet="Short summary",
                raw_fulltext="Very long article fulltext kept only locally.",
            ).to_l0_event(captured_at="2026-12-09T10:00:00+08:00")

            store.append_l0([ev_clean], raw_fulltexts={ev_clean.event_id: "Very long article fulltext kept only locally."})
            # Verify fulltext exists only in local_ft, NOT in public data_dir
            self.assertTrue((local_ft / "2026-12-09" / f"{ev_clean.event_id}.txt").is_file())
            self.assertNotIn("Very long article fulltext", store.layer_path("l0", "2026-12-09").read_text(encoding="utf-8"))

            # Secret inside L0 event must be rejected before disk write
            ev_leaky = L0Event(
                event_id="ev_1234567890abcdef",
                source="rss:bad",
                url="https://example.com/leaky",
                title="Leaky sk-secret1234567890abcdef",
                snippet="leak",
                published_at="2026-12-09T10:00:00+08:00",
                captured_at="2026-12-09T10:00:00+08:00",
                content_sha256="a" * 64,
                lang="en",
            )
            with self.assertRaises(SecretLeakError):
                store.append_l0([ev_leaky])

    def test_l1_append_dedup_by_event_and_model_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonlArchiveStore(data_dir=Path(tmp) / "data")
            f1 = L1Fact(
                event_id="ev_aaaaaaaaaaaaaaaa",
                extracted_at="2026-12-09T10:01:00+08:00",
                model_version="rule-fallback-v1",
                schema_version="l1.v1",
                is_noise=False,
                event_type="major_order",
                is_unexpected=True,
                origin_market="A_share",
                entities=["中芯国际"],
                a_share_link_level="direct_company",
                linked_targets=["688981.SH", "半导体"],
                key_numbers=["18.5亿元"],
            )
            w1, s1 = store.append_l1([f1], {"ev_aaaaaaaaaaaaaaaa": "2026-12-09"})
            w2, s2 = store.append_l1([f1], {"ev_aaaaaaaaaaaaaaaa": "2026-12-09"})
            self.assertEqual((len(w1), s1), (1, 0))
            self.assertEqual((len(w2), s2), (0, 1))


if __name__ == "__main__":
    unittest.main()
