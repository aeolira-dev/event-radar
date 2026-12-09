"""Tests for alert gates, idempotent dedup, WeCom/Feishu/Telegram channels, and leak blocking."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from event_radar.config import WatchlistConfig
from event_radar.models import L1Fact, RawFeedItem
from event_radar.notifier import NotificationDispatcher, NotifierConfig, evaluate_alert_gate
from event_radar.security import SecretLeakError, SecretLeakGuard
from event_radar.storage import NotificationStateStore


def _make_pair(
    url: str,
    title: str,
    *,
    is_noise: bool = False,
    event_type: str = "product_launch",
    is_unexpected: bool = True,
    link_level: str = "core_supply_chain",
    targets: list[str] | None = None,
):
    ev = RawFeedItem(
        source="rss:test",
        url=url,
        title=title,
        snippet="Objective snippet.",
    ).to_l0_event(captured_at="2026-12-09T09:10:00+08:00")
    fact = L1Fact(
        event_id=ev.event_id,
        extracted_at="2026-12-09T09:10:01+08:00",
        model_version="rule-fallback-v1",
        schema_version="l1.v1",
        is_noise=is_noise,
        event_type=event_type,
        is_unexpected=is_unexpected,
        origin_market="A_share",
        entities=[],
        a_share_link_level=link_level,
        linked_targets=targets or [],
        key_numbers=[],
    )
    return ev, fact


class TestNotifier(unittest.TestCase):
    def test_alert_gate_matrix(self) -> None:
        wl = WatchlistConfig(codes={"600519.SH"}, names={"示例公司"})

        # 1. Unexpected + core_supply_chain -> impulse allowed
        ev1, f1 = _make_pair("https://a.com/1", "NVIDIA GB300 Surprise", is_unexpected=True, link_level="core_supply_chain")
        d1 = evaluate_alert_gate(ev1, f1, watchlist=wl)
        self.assertTrue(d1.should_notify)
        self.assertEqual(d1.reason, "impulse")

        # 2. theme_only -> blocked even if unexpected
        ev2, f2 = _make_pair("https://a.com/2", "GTA 6 Surprise", is_unexpected=True, link_level="theme_only")
        self.assertFalse(evaluate_alert_gate(ev2, f2, watchlist=wl).should_notify)

        # 3. Scheduled non-risk -> blocked
        ev3, f3 = _make_pair("https://a.com/3", "Scheduled Launch", is_unexpected=False, link_level="direct_company")
        self.assertFalse(evaluate_alert_gate(ev3, f3, watchlist=wl).should_notify)

        # 4. Watchlist risk_negative -> allowed ONLY when watchlist matches (even if unexpected)
        ev4, f4 = _make_pair(
            "https://a.com/4",
            "示例公司收到监管警示函",
            event_type="risk_negative",
            is_unexpected=True,
            link_level="direct_company",
            targets=["600519.SH"],
        )
        d4 = evaluate_alert_gate(ev4, f4, watchlist=wl)
        self.assertTrue(d4.should_notify)
        self.assertEqual(d4.reason, "watchlist_risk")
        self.assertFalse(evaluate_alert_gate(ev4, f4, watchlist=WatchlistConfig()).should_notify)

        # 5. Noise -> always blocked
        ev5, f5 = _make_pair("https://a.com/5", "早报", is_noise=True, is_unexpected=True, link_level="direct_company")
        self.assertFalse(evaluate_alert_gate(ev5, f5, watchlist=wl).should_notify)

    def test_idempotent_dedup_and_three_channels_dispatch(self) -> None:
        calls: list[tuple[str, dict]] = []

        def fake_post(url: str, _headers: dict, body: bytes, _timeout: int) -> bytes:
            calls.append((url, json.loads(body.decode("utf-8"))))
            return b'{"ok":true}'

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            cfg = NotifierConfig(
                wecom_webhook_url="https://wecom.mock/send",
                feishu_webhook_url="https://feishu.mock/send",
                feishu_webhook_secret="mock_feishu_sig_secret",
                telegram_bot_token="123456:mock_tg_token",
                telegram_chat_id="-10012345",
            )
            dispatcher = NotificationDispatcher(
                config=cfg,
                state_store=NotificationStateStore(state_dir),
                guard=SecretLeakGuard(env={}),
                http_post=fake_post,
            )

            pair1 = _make_pair("https://a.com/1", "中芯国际签署18.5亿元供货合同", link_level="direct_company", targets=["688981.SH"])
            # Near-duplicate title from another URL must also be suppressed by title_fingerprint!
            pair1_same_title = _make_pair(
                "https://b.com/repost",
                "中芯国际签署18.5亿元供货合同！",
                link_level="direct_company",
                targets=["688981.SH"],
            )

            res1 = dispatcher.dispatch_events([pair1])
            self.assertEqual(res1["sent"], 1)
            self.assertEqual(len(calls), 3)  # wecom + feishu + telegram
            # Verify Feishu HMAC signature attached
            feishu_payload = next(p for u, p in calls if "feishu" in u)
            self.assertIn("sign", feishu_payload)

            # Second run with fresh NotificationStateStore instance must deduplicate both same id and same title!
            dispatcher2 = NotificationDispatcher(
                config=cfg,
                state_store=NotificationStateStore(state_dir),
                guard=SecretLeakGuard(env={}),
                http_post=fake_post,
            )
            res2 = dispatcher2.dispatch_events([pair1, pair1_same_title])
            self.assertEqual(res2["sent"], 0)
            self.assertEqual(res2["dedup_skipped"], 2)

    def test_notifier_blocks_secret_leak_before_sending(self) -> None:
        dispatcher = NotificationDispatcher(
            config=NotifierConfig(wecom_webhook_url="https://wecom.mock/send"),
            guard=SecretLeakGuard(env={"LLM_API_KEY": "sk-secret1234567890abcdef"}),
            http_post=lambda *_: b"{}",
        )
        with self.assertRaises(SecretLeakError):
            dispatcher.send_text("Alert", "Oops key sk-secret1234567890abcdef")

    def test_telegram_photo_multipart_and_silent_followup(self) -> None:
        calls: list[tuple[str, dict[str, str], bytes]] = []

        def fake_post(url: str, headers: dict[str, str], body: bytes, _timeout: int) -> bytes:
            calls.append((url, headers, body))
            return b'{"ok":true}'

        dispatcher = NotificationDispatcher(
            config=NotifierConfig(
                telegram_bot_token="123456:mock_tg_token",
                telegram_chat_id="-10012345",
            ),
            guard=SecretLeakGuard(env={}),
            http_post=fake_post,
        )
        fake_png = b"\x89PNG\r\n\x1a\nFAKE_PNG_PAYLOAD"
        res = dispatcher.send_text(
            title="Digest",
            text="Plain fallback",
            telegram_html_pages=["<b>Briefing</b>"],
            telegram_reply_markup={"inline_keyboard": [[{"text": "Daily", "url": "https://example.com"}]]},
            telegram_photo_png=fake_png,
            telegram_photo_caption="<b>Chart Card</b>",
            telegram_photo_reply_markup={"inline_keyboard": [[{"text": "Panel", "url": "https://example.com/panel"}]]},
        )
        self.assertTrue(res["sent"])
        self.assertTrue(res["photo_included"])
        self.assertEqual(len(calls), 2)
        # 1st call: sendPhoto multipart with PNG bytes & caption
        self.assertTrue(calls[0][0].endswith("/sendPhoto"))
        self.assertIn("multipart/form-data; boundary=", calls[0][1]["Content-Type"])
        self.assertIn(fake_png, calls[0][2])
        self.assertIn(b"<b>Chart Card</b>", calls[0][2])
        # 2nd call: sendMessage with disable_notification=True so user receives only 1 ping
        self.assertTrue(calls[1][0].endswith("/sendMessage"))
        msg_payload = json.loads(calls[1][2].decode("utf-8"))
        self.assertTrue(msg_payload["disable_notification"])


if __name__ == "__main__":
    unittest.main()
