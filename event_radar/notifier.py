"""Strict alert gating, idempotent deduplication, and pure-stdlib WeCom/Feishu/Telegram notifiers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from event_radar.config import WatchlistConfig
from event_radar.models import L0Event, L1Fact, compute_title_fingerprint
from event_radar.security import SecretLeakGuard
from event_radar.storage import NotificationStateStore

logger = logging.getLogger(__name__)

NotifyHttpPostFn = Callable[[str, dict[str, str], bytes, int], bytes]


def _default_notify_post(url: str, headers: dict[str, str], body: bytes, timeout_sec: int) -> bytes:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return resp.read()


@dataclass(slots=True)
class AlertDecision:
    should_notify: bool
    reason: str  # "impulse" | "watchlist_risk" | "blocked"
    watchlist_hits: list[str] = field(default_factory=list)


def evaluate_alert_gate(
    event: L0Event,
    fact: L1Fact,
    watchlist: WatchlistConfig | None = None,
) -> AlertDecision:
    """Apply strict notification gate to avoid alert spam.

    Allowed triggers:
    1. Watchlist hard risk: not is_noise AND event_type == 'risk_negative' AND hits runtime watchlist
    2. Unexpected high-signal impulse: not is_noise AND is_unexpected AND a_share_link_level != 'theme_only'
    """
    if fact.is_noise:
        return AlertDecision(should_notify=False, reason="blocked")

    if fact.event_type == "risk_negative":
        if watchlist is not None and watchlist.is_configured:
            hits = watchlist.matches(fact.linked_targets, fact.entities, event.title)
            if hits:
                return AlertDecision(should_notify=True, reason="watchlist_risk", watchlist_hits=hits)
        return AlertDecision(should_notify=False, reason="blocked")

    if fact.is_unexpected and fact.a_share_link_level != "theme_only":
        return AlertDecision(should_notify=True, reason="impulse")

    return AlertDecision(should_notify=False, reason="blocked")


def format_alert_message(event: L0Event, fact: L1Fact, decision: AlertDecision) -> str:
    """Format concise, scannable Markdown alert text without exposing any secrets."""
    if decision.reason == "watchlist_risk":
        header = f"🚨 [自选硬排雷] {event.title}"
    else:
        header = f"⚡ [突发线索·{fact.event_type}] {event.title}"

    targets = ", ".join(fact.linked_targets) if fact.linked_targets else "暂无明确映射"
    nums = ", ".join(fact.key_numbers) if fact.key_numbers else "无"
    lines = [
        header,
        f"- 关联级别: `{fact.a_share_link_level}` | 市场: `{fact.origin_market}` | 标的/行业: {targets}",
        f"- 客观数值: {nums}",
        f"- 摘要: {event.snippet}",
        f"- 捕获时间: {event.captured_at} | 来源: {event.source}",
        f"- 原链: {event.url}",
    ]
    return "\n".join(lines)


@dataclass(slots=True)
class NotifierConfig:
    wecom_webhook_url: str = ""
    feishu_webhook_url: str = ""
    feishu_webhook_secret: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    timeout_sec: int = 10

    @property
    def active_channels(self) -> list[str]:
        channels: list[str] = []
        if self.wecom_webhook_url:
            channels.append("wecom")
        if self.feishu_webhook_url:
            channels.append("feishu")
        if self.telegram_bot_token and self.telegram_chat_id:
            channels.append("telegram")
        return channels

    @classmethod
    def from_env(cls) -> NotifierConfig:
        return cls(
            wecom_webhook_url=os.environ.get("WECOM_WEBHOOK_URL", "").strip(),
            feishu_webhook_url=os.environ.get("FEISHU_WEBHOOK_URL", "").strip(),
            feishu_webhook_secret=os.environ.get("FEISHU_WEBHOOK_SECRET", "").strip(),
            telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
            timeout_sec=int(os.environ.get("NOTIFY_TIMEOUT_SEC", "10")),
        )


class NotificationDispatcher:
    """Dispatches gated notifications to WeCom, Feishu, and Telegram with leak guard & dedup."""

    def __init__(
        self,
        config: NotifierConfig | None = None,
        state_store: NotificationStateStore | None = None,
        guard: SecretLeakGuard | None = None,
        http_post: NotifyHttpPostFn | None = None,
    ) -> None:
        self.config = config or NotifierConfig.from_env()
        self.state_store = state_store
        self.guard = guard or SecretLeakGuard()
        self.http_post = http_post or _default_notify_post

    def send_text(self, title: str, text: str, dry_run: bool = False) -> dict[str, Any]:
        """Scan outgoing text for secret leaks, then push to all configured channels."""
        self.guard.assert_clean(title, context="notification_title")
        self.guard.assert_clean(text, context="notification_body")

        channels = self.config.active_channels
        if dry_run or not channels:
            return {
                "sent": False,
                "dry_run": dry_run,
                "channels_attempted": channels,
                "channels_ok": [],
                "errors": {},
            }

        ok_channels: list[str] = []
        errors: dict[str, str] = {}

        if "wecom" in channels:
            try:
                self._send_wecom(text)
                ok_channels.append("wecom")
            except Exception as exc:  # noqa: BLE001
                errors["wecom"] = self.guard.redact(f"{type(exc).__name__}: {exc}")

        if "feishu" in channels:
            try:
                self._send_feishu(title, text)
                ok_channels.append("feishu")
            except Exception as exc:  # noqa: BLE001
                errors["feishu"] = self.guard.redact(f"{type(exc).__name__}: {exc}")

        if "telegram" in channels:
            try:
                self._send_telegram(text)
                ok_channels.append("telegram")
            except Exception as exc:  # noqa: BLE001
                errors["telegram"] = self.guard.redact(f"{type(exc).__name__}: {exc}")

        return {
            "sent": bool(ok_channels),
            "dry_run": False,
            "channels_attempted": channels,
            "channels_ok": ok_channels,
            "errors": errors,
        }

    def dispatch_events(
        self,
        pairs: list[tuple[L0Event, L1Fact]],
        watchlist: WatchlistConfig | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Evaluate alert gate + idempotent dedup for a batch of (L0Event, L1Fact) pairs."""
        triggered = 0
        sent = 0
        dedup_skipped = 0
        preview_messages: list[str] = []

        for event, fact in pairs:
            decision = evaluate_alert_gate(event, fact, watchlist=watchlist)
            if not decision.should_notify:
                continue

            triggered += 1
            title_fp = compute_title_fingerprint(event.title)
            if self.state_store is not None and self.state_store.is_notified(event.event_id, title_fp):
                dedup_skipped += 1
                continue

            msg = format_alert_message(event, fact, decision)
            result = self.send_text(title=event.title, text=msg, dry_run=dry_run)
            if dry_run:
                preview_messages.append(msg)
            if result["sent"]:
                sent += 1
                if self.state_store is not None:
                    self.state_store.mark_notified(event.event_id, title_fp, mode="realtime")

        return {
            "triggered": triggered,
            "sent": sent,
            "dedup_skipped": dedup_skipped,
            "dry_run": dry_run,
            "active_channels": self.config.active_channels,
            "preview_count": len(preview_messages),
            "previews": preview_messages,
        }

    def _send_wecom(self, markdown_text: str) -> None:
        payload = json.dumps(
            {"msgtype": "markdown", "markdown": {"content": markdown_text}},
            ensure_ascii=False,
        ).encode("utf-8")
        self.http_post(
            self.config.wecom_webhook_url,
            {"Content-Type": "application/json"},
            payload,
            self.config.timeout_sec,
        )

    def _send_feishu(self, title: str, text: str) -> None:
        body: dict[str, Any] = {
            "msg_type": "text",
            "content": {"text": f"{title}\n\n{text}"},
        }
        if self.config.feishu_webhook_secret:
            ts = str(int(time.time()))
            string_to_sign = f"{ts}\n{self.config.feishu_webhook_secret}".encode()
            hmac_code = hmac.new(string_to_sign, digestmod=hashlib.sha256).digest()
            body["timestamp"] = ts
            body["sign"] = base64.b64encode(hmac_code).decode("utf-8")

        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.http_post(
            self.config.feishu_webhook_url,
            {"Content-Type": "application/json"},
            payload,
            self.config.timeout_sec,
        )

    def _send_telegram(self, text: str) -> None:
        url = f"https://api.telegram.org/bot{self.config.telegram_bot_token}/sendMessage"
        payload = json.dumps(
            {
                "chat_id": self.config.telegram_chat_id,
                "text": text,
                "disable_web_page_preview": True,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        self.http_post(
            url,
            {"Content-Type": "application/json"},
            payload,
            self.config.timeout_sec,
        )
