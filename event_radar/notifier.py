"""Strict alert gating, idempotent deduplication, and pure-stdlib WeCom/Feishu/Telegram notifiers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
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
from event_radar.provenance import is_non_financial_local_incident
from event_radar.security import SecretLeakGuard
from event_radar.storage import NotificationStateStore
from event_radar.supply_chain import SupplyChainContext, analyze_supply_chain_context

logger = logging.getLogger(__name__)

NotifyHttpPostFn = Callable[[str, dict[str, str], bytes, int], bytes]

_POLARITY_ZH = {
    "positive": "🟢 正面事实",
    "negative": "🔴 负面事实",
    "mixed": "🟡 喜忧参半",
    "neutral": "⚪ 中性",
}

_CONFIRM_ZH = {
    "official": "官宣",
    "media_reported": "媒体报道",
    "rumor_or_commentary": "传闻/评论",
}


def _default_notify_post(url: str, headers: dict[str, str], body: bytes, timeout_sec: int) -> bytes:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return resp.read()


@dataclass(slots=True)
class AlertDecision:
    should_notify: bool
    # "impulse" | "watchlist_risk" | "supply_chain_shock" | "watchlist_struct" | "macro_surprise" | "blocked"
    reason: str
    watchlist_hits: list[str] = field(default_factory=list)
    supply_chain_context: SupplyChainContext | None = None


def evaluate_alert_gate(
    event: L0Event,
    fact: L1Fact,
    watchlist: WatchlistConfig | None = None,
) -> AlertDecision:
    """Apply strict orthogonal notification gates to avoid alert spam.

    1. Watchlist hard risk: not is_noise AND event_type == 'risk_negative' AND hits runtime watchlist
    2. Supply-chain core node shock: not is_noise AND unexpected core_supply_chain shock
       (e.g. Hon Hai/Foxconn cyberattack, TSMC/ASML disruption, chip export controls)
    3. Unexpected high-signal impulse: not is_noise AND event_type != 'risk_negative'
       AND is_unexpected AND a_share_link_level != 'theme_only'
    """
    if fact.is_noise:
        return AlertDecision(should_notify=False, reason="blocked")

    if fact.model_version == "struct-v1":
        # Deterministic numeric facts: push only watchlist hits and macro actual-vs-consensus surprises;
        # the rest (block trades, ETF flows, unlocks...) go to digests/views to avoid alert spam.
        if watchlist is not None and watchlist.is_configured:
            hits = watchlist.matches(fact.linked_targets, fact.entities, event.title)
            if hits:
                return AlertDecision(should_notify=True, reason="watchlist_struct", watchlist_hits=hits)
        if fact.event_type == "policy_macro" and fact.is_unexpected:
            return AlertDecision(should_notify=True, reason="macro_surprise")
        return AlertDecision(should_notify=False, reason="blocked")

    full_text = f"{event.title} {fact.fact_summary} {event.snippet}"
    sc_ctx = analyze_supply_chain_context(
        full_text,
        is_unexpected=fact.is_unexpected,
        event_type=fact.event_type,
    )

    if fact.event_type == "risk_negative":
        if watchlist is not None and watchlist.is_configured:
            hits = watchlist.matches(fact.linked_targets, fact.entities, event.title)
            if hits:
                return AlertDecision(
                    should_notify=True,
                    reason="watchlist_risk",
                    watchlist_hits=hits,
                    supply_chain_context=sc_ctx,
                )
        if (
            fact.is_unexpected
            and fact.confirmation_level != "rumor_or_commentary"
            and fact.a_share_link_level == "core_supply_chain"
            and sc_ctx.is_major_supply_chain_shock
            and not is_non_financial_local_incident(full_text)
        ):
            return AlertDecision(
                should_notify=True,
                reason="supply_chain_shock",
                supply_chain_context=sc_ctx,
            )
        return AlertDecision(should_notify=False, reason="blocked")

    # Non-watchlist realtime impulse gate: require confirmed/reported real catalyst (block rumors & 'other' chatter)
    if (
        fact.is_unexpected
        and fact.a_share_link_level != "theme_only"
        and fact.confirmation_level != "rumor_or_commentary"
        and fact.event_type != "other"
    ):
        return AlertDecision(
            should_notify=True,
            reason="impulse",
            supply_chain_context=sc_ctx,
        )

    return AlertDecision(should_notify=False, reason="blocked")


def format_alert_message(event: L0Event, fact: L1Fact, decision: AlertDecision) -> str:
    """Format concise Markdown alert text (for WeCom / Feishu / CLI preview)."""
    headline = fact.fact_summary.strip() or event.title
    sc_ctx = decision.supply_chain_context
    if decision.reason == "watchlist_risk":
        header = f"🚨 [自选硬排雷] {headline}"
    elif decision.reason == "supply_chain_shock":
        shock_lbl = sc_ctx.shock_label if sc_ctx and sc_ctx.shock_label else "供应链突发冲击"
        header = f"⚠️ [供应链冲击·{shock_lbl}] {headline}"
    elif decision.reason == "watchlist_struct":
        header = f"📊 [自选数据异动·{fact.event_type}] {headline}"
    elif decision.reason == "macro_surprise":
        header = f"📈 [宏观预期差] {headline}"
    else:
        header = f"⚡ [突发线索·{fact.event_type}] {headline}"

    sectors_or_targets = ", ".join(fact.sectors or fact.linked_targets) or "暂无明确映射"
    tags = " ".join(f"#{t}" for t in fact.tags) if fact.tags else "无"
    nums = ", ".join(fact.key_numbers) if fact.key_numbers else "无"
    pol = _POLARITY_ZH.get(fact.fact_polarity, fact.fact_polarity)
    conf = _CONFIRM_ZH.get(fact.confirmation_level, fact.confirmation_level)
    lines = [
        header,
        f"- 行业/标的: {sectors_or_targets} | 关联: `{fact.a_share_link_level}` | 性质: {pol}（{conf}）",
        f"- 标签: {tags} | 客观数值: {nums}",
    ]
    if sc_ctx and sc_ctx.primary_entity is not None:
        ent = sc_ctx.primary_entity
        lines.append(f"- 链上角色: {ent.name}（{ent.role_zh}）")
        if sc_ctx.inferred_stocks or sc_ctx.us_anchors:
            mapped_bits: list[str] = []
            if sc_ctx.inferred_stocks:
                mapped_bits.append("A股: " + "、".join(sc_ctx.inferred_stocks[:4]))
            if sc_ctx.us_anchors:
                mapped_bits.append("外盘: " + ", ".join(sc_ctx.us_anchors[:4]))
            lines.append(f"- 映射标的: {' | '.join(mapped_bits)}")
    if sc_ctx and sc_ctx.materiality_label:
        lines.append(f"- 财务研判: {sc_ctx.materiality_label}")
    if sc_ctx and sc_ctx.reverse_sectors:
        rev_s = "、".join(sc_ctx.reverse_sectors)
        rev_k = ("（" + "、".join(sc_ctx.reverse_stocks[:3]) + "）") if sc_ctx.reverse_stocks else ""
        lines.append(f"- 对冲关注: {rev_s}{rev_k}")
    lines.extend(
        [
            f"- 原标题: {event.title}",
            f"- 捕获: {event.captured_at} | 来源: {event.source}",
            f"- 原链: {event.url}",
        ]
    )
    return "\n".join(lines)


def format_alert_telegram_html(
    event: L0Event,
    fact: L1Fact,
    decision: AlertDecision,
) -> tuple[str, dict[str, Any]]:
    """Format rich Telegram HTML alert card with clickable link button."""
    headline = html.escape(fact.fact_summary.strip() or event.title)
    orig_title = html.escape(event.title)
    url_esc = html.escape(event.url, quote=True)
    pol = _POLARITY_ZH.get(fact.fact_polarity, fact.fact_polarity)
    conf = _CONFIRM_ZH.get(fact.confirmation_level, fact.confirmation_level)
    sc_ctx = decision.supply_chain_context

    if decision.reason == "watchlist_risk":
        badge = "🚨 <b>自选硬排雷</b>"
    elif decision.reason == "supply_chain_shock":
        shock_lbl = html.escape(sc_ctx.shock_label if sc_ctx and sc_ctx.shock_label else "供应链冲击")
        badge = f"⚠️ <b>供应链冲击 · {shock_lbl}</b>"
    elif decision.reason == "watchlist_struct":
        badge = f"📊 <b>自选数据异动 · {html.escape(fact.event_type)}</b>"
    elif decision.reason == "macro_surprise":
        badge = "📈 <b>宏观预期差</b>"
    else:
        badge = f"⚡ <b>突发线索 · {html.escape(fact.event_type)}</b>"

    sectors_str = html.escape(" / ".join(fact.sectors or fact.linked_targets) or "综合")
    tags_str = " ".join(f"#{html.escape(t)}" for t in fact.tags[:5]) or "-"
    nums_str = html.escape(", ".join(fact.key_numbers[:4])) if fact.key_numbers else "无"

    lines = [
        f"{badge}  |  {pol}（{conf}）",
        f"<b>{headline}</b>",
        "",
        f"📂 行业/标的：<code>{sectors_str}</code>（<code>{html.escape(fact.a_share_link_level)}</code>）",
        f"🏷️ 标签：{tags_str}",
        f"🔢 客观数字：<code>{nums_str}</code>",
    ]
    if sc_ctx and sc_ctx.primary_entity is not None:
        ent = sc_ctx.primary_entity
        lines.append(f"🏭 链上角色：<b>{html.escape(ent.name)}</b> · {html.escape(ent.role_zh)}")
        if sc_ctx.inferred_stocks:
            lines.append(f"📌 A股映射：<code>{html.escape(' · '.join(sc_ctx.inferred_stocks[:4]))}</code>")
    if sc_ctx and sc_ctx.materiality_label:
        lines.append(f"⚖️ 财务实质：<code>{html.escape(sc_ctx.materiality_label)}</code>")
    if sc_ctx and sc_ctx.reverse_sectors:
        rev_txt = "、".join(sc_ctx.reverse_sectors)
        if sc_ctx.reverse_stocks:
            rev_txt += "（" + "、".join(sc_ctx.reverse_stocks[:3]) + "）"
        lines.append(f"🔄 对冲方向：{html.escape(rev_txt)}")
    lines.extend(
        [
            f"📰 原标题：<a href=\"{url_esc}\">{orig_title}</a>",
            f"🕒 捕获：<code>{html.escape(event.captured_at)}</code> · 来源：<code>{html.escape(event.source)}</code>",
        ]
    )
    reply_markup = {
        "inline_keyboard": [[{"text": "🔗 打开原文链接", "url": event.url}]]
    }
    return "\n".join(lines), reply_markup


def split_plain_chunks(text: str, max_chars: int = 3800) -> list[str]:
    """Safely split plain text along line boundaries to stay under Telegram's 4096 char limit."""
    if len(text) <= max_chars:
        return [text]
    pages: list[str] = []
    buf: list[str] = []
    used = 0
    for line in text.splitlines():
        if len(line) > max_chars:
            line = line[: max_chars - 1] + "…"
        add = len(line) + (1 if buf else 0)
        if buf and used + add > max_chars:
            pages.append("\n".join(buf))
            buf = [line]
            used = len(line)
        else:
            buf.append(line)
            used += add
    if buf:
        pages.append("\n".join(buf))
    if len(pages) > 1:
        total = len(pages)
        pages = [f"[第 {i}/{total} 页]\n{p}" for i, p in enumerate(pages, start=1)]
    return pages


@dataclass(slots=True)
class NotifierConfig:
    wecom_webhook_url: str = ""
    feishu_webhook_url: str = ""
    feishu_webhook_secret: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    timeout_sec: int = 10
    max_single_alerts_per_run: int = 5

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
        raw_max = os.environ.get("NOTIFY_MAX_SINGLE_PER_RUN", "5").strip()
        try:
            max_single = max(0, int(raw_max))
        except ValueError:
            max_single = 5
        return cls(
            wecom_webhook_url=os.environ.get("WECOM_WEBHOOK_URL", "").strip(),
            feishu_webhook_url=os.environ.get("FEISHU_WEBHOOK_URL", "").strip(),
            feishu_webhook_secret=os.environ.get("FEISHU_WEBHOOK_SECRET", "").strip(),
            telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
            timeout_sec=int(os.environ.get("NOTIFY_TIMEOUT_SEC", "10")),
            max_single_alerts_per_run=max_single,
        )


_ALERT_REASON_PRIORITY = {
    "watchlist_risk": 0,
    "watchlist_struct": 1,
    "macro_surprise": 2,
    "supply_chain_shock": 3,
    "impulse": 4,
}


def _format_coalesced_alerts(
    items: list[tuple[L0Event, L1Fact, AlertDecision, str]],
) -> tuple[str, str]:
    """Render overflow realtime alerts as one concise Markdown + Telegram HTML summary card."""
    n = len(items)
    md_lines = [f"📌 [突发线索聚合 · 其余 {n} 条]（防刷屏自动合并，完整内容见看板/简报）"]
    tg_lines = [f"📌 <b>突发线索聚合 · 其余 {n} 条</b>（防刷屏自动合并）"]
    for idx, (ev, fact, _dec, _fp) in enumerate(items[:15], start=1):
        headline = (fact.fact_summary or ev.title).strip()
        sec = "/".join((fact.sectors or fact.linked_targets)[:2]) or "综合"
        pol = {"positive": "🟢", "negative": "🔴", "mixed": "🟡"}.get(fact.fact_polarity, "⚪")
        md_lines.append(f"{idx}. {pol} [{sec}] {headline} ({ev.url})")
        tg_lines.append(
            f"{idx}. {pol} <code>{html.escape(sec)}</code> "
            f"<a href=\"{html.escape(ev.url, quote=True)}\">{html.escape(headline)}</a>"
        )
    if n > 15:
        md_lines.append(f"… 另有 {n - 15} 条高关联突发线索已归档，请查看交互看板。")
        tg_lines.append(f"<i>… 另有 {n - 15} 条高关联突发线索已归档，请查看交互看板。</i>")
    return "\n".join(md_lines), "\n".join(tg_lines)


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

    def send_text(
        self,
        title: str,
        text: str,
        dry_run: bool = False,
        telegram_html_pages: list[str] | None = None,
        telegram_reply_markup: dict[str, Any] | None = None,
        telegram_photo_png: bytes | None = None,
        telegram_photo_caption: str | None = None,
        telegram_photo_reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Scan outgoing text for secret leaks, then push to all configured channels."""
        self.guard.assert_clean(title, context="notification_title")
        self.guard.assert_clean(text, context="notification_body")
        if telegram_html_pages:
            for idx, page in enumerate(telegram_html_pages):
                self.guard.assert_clean(page, context=f"telegram_html_page_{idx}")
        if telegram_reply_markup:
            self.guard.assert_clean(
                json.dumps(telegram_reply_markup, ensure_ascii=False),
                context="telegram_reply_markup",
            )
        if telegram_photo_caption:
            self.guard.assert_clean(telegram_photo_caption, context="telegram_photo_caption")
        if telegram_photo_reply_markup:
            self.guard.assert_clean(
                json.dumps(telegram_photo_reply_markup, ensure_ascii=False),
                context="telegram_photo_reply_markup",
            )

        channels = self.config.active_channels
        if dry_run or not channels:
            return {
                "sent": False,
                "dry_run": dry_run,
                "channels_attempted": channels,
                "channels_ok": [],
                "photo_included": bool(telegram_photo_png),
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
                sent_photo = False
                if telegram_photo_png:
                    self._send_telegram_photo(
                        photo_png=telegram_photo_png,
                        caption=telegram_photo_caption,
                        parse_mode="HTML" if telegram_photo_caption else None,
                        reply_markup=telegram_photo_reply_markup,
                    )
                    sent_photo = True

                if telegram_html_pages:
                    for idx, page in enumerate(telegram_html_pages):
                        is_last = idx == len(telegram_html_pages) - 1
                        self._send_telegram(
                            page,
                            parse_mode="HTML",
                            reply_markup=telegram_reply_markup if is_last else None,
                            disable_notification=sent_photo,
                        )
                else:
                    chunks = split_plain_chunks(text, max_chars=3800)
                    for idx, chunk in enumerate(chunks):
                        is_last = idx == len(chunks) - 1
                        self._send_telegram(
                            chunk,
                            parse_mode=None,
                            reply_markup=telegram_reply_markup if is_last else None,
                            disable_notification=sent_photo,
                        )
                ok_channels.append("telegram")
            except Exception as exc:  # noqa: BLE001
                errors["telegram"] = self.guard.redact(f"{type(exc).__name__}: {exc}")

        return {
            "sent": bool(ok_channels),
            "dry_run": False,
            "channels_attempted": channels,
            "channels_ok": ok_channels,
            "photo_included": bool(telegram_photo_png),
            "errors": errors,
        }

    def dispatch_events(
        self,
        pairs: list[tuple[L0Event, L1Fact]],
        watchlist: WatchlistConfig | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Evaluate alert gate + idempotent dedup + burst coalescing for a batch of (L0Event, L1Fact) pairs."""
        triggered = 0
        sent = 0
        dedup_skipped = 0
        coalesced = 0
        preview_messages: list[str] = []
        pending: list[tuple[L0Event, L1Fact, AlertDecision, str]] = []
        seen_in_batch_fps: set[str] = set()

        for event, fact in pairs:
            decision = evaluate_alert_gate(event, fact, watchlist=watchlist)
            if not decision.should_notify:
                continue

            triggered += 1
            title_fp = compute_title_fingerprint(event.title)
            if (
                (self.state_store is not None and self.state_store.is_notified(event.event_id, title_fp))
                or title_fp in seen_in_batch_fps
            ):
                dedup_skipped += 1
                continue
            seen_in_batch_fps.add(title_fp)
            pending.append((event, fact, decision, title_fp))

        pending.sort(
            key=lambda item: (
                _ALERT_REASON_PRIORITY.get(item[2].reason, 9),
                0 if item[1].confirmation_level == "official" else 1,
                0 if item[1].impact_scope in ("macro", "industry") else 1,
            )
        )

        max_single = self.config.max_single_alerts_per_run
        singles = pending if (max_single <= 0 or len(pending) <= max_single) else pending[:max_single]
        overflow = [] if (max_single <= 0 or len(pending) <= max_single) else pending[max_single:]

        for event, fact, decision, title_fp in singles:
            msg = format_alert_message(event, fact, decision)
            tg_html, tg_markup = format_alert_telegram_html(event, fact, decision)
            result = self.send_text(
                title=event.title,
                text=msg,
                dry_run=dry_run,
                telegram_html_pages=[tg_html],
                telegram_reply_markup=tg_markup,
            )
            if dry_run:
                preview_messages.append(msg)
            if result["sent"]:
                sent += 1
                if self.state_store is not None:
                    self.state_store.mark_notified(event.event_id, title_fp, mode="realtime")

        if overflow:
            coalesced = len(overflow)
            md_sum, tg_sum = _format_coalesced_alerts(overflow)
            result = self.send_text(
                title=f"Event Radar 突发线索聚合（其余 {coalesced} 条）",
                text=md_sum,
                dry_run=dry_run,
                telegram_html_pages=[tg_sum],
            )
            if dry_run:
                preview_messages.append(md_sum)
            if result["sent"]:
                sent += 1
                if self.state_store is not None:
                    for ev, _fact, _dec, fp in overflow:
                        self.state_store.mark_notified(ev.event_id, fp, mode="realtime_coalesced")

        return {
            "triggered": triggered,
            "sent": sent,
            "dedup_skipped": dedup_skipped,
            "coalesced": coalesced,
            "dry_run": dry_run,
            "active_channels": self.config.active_channels,
            "preview_count": len(preview_messages),
            "previews": preview_messages,
        }

    def _send_wecom(self, markdown_text: str) -> None:
        # WeCom markdown limit is 4096 bytes; truncate safely if needed
        trimmed = markdown_text[:3500]
        payload = json.dumps(
            {"msgtype": "markdown", "markdown": {"content": trimmed}},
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

    def _send_telegram(
        self,
        text: str,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        disable_notification: bool = False,
    ) -> None:
        url = f"https://api.telegram.org/bot{self.config.telegram_bot_token}/sendMessage"
        body: dict[str, Any] = {
            "chat_id": self.config.telegram_chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            body["parse_mode"] = parse_mode
        if reply_markup:
            body["reply_markup"] = reply_markup
        if disable_notification:
            body["disable_notification"] = True
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.http_post(
            url,
            {"Content-Type": "application/json"},
            payload,
            self.config.timeout_sec,
        )

    def _send_telegram_photo(
        self,
        photo_png: bytes,
        caption: str | None = None,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        url = f"https://api.telegram.org/bot{self.config.telegram_bot_token}/sendPhoto"
        fields: dict[str, str] = {"chat_id": self.config.telegram_chat_id}
        if caption:
            fields["caption"] = caption[:1024]
        if parse_mode:
            fields["parse_mode"] = parse_mode
        if reply_markup:
            fields["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)

        body, content_type = build_multipart_form_data(
            fields=fields,
            files=[("photo", "sentiment_card.png", "image/png", photo_png)],
        )
        self.http_post(
            url,
            {"Content-Type": content_type},
            body,
            max(self.config.timeout_sec, 20),
        )


def build_multipart_form_data(
    fields: dict[str, str],
    files: list[tuple[str, str, str, bytes]],
) -> tuple[bytes, str]:
    """Pure-stdlib multipart/form-data encoder for Telegram sendPhoto."""
    boundary = f"----EventRadarBoundary{int(time.time() * 1000)}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(value.encode("utf-8"))
        chunks.append(b"\r\n")
    for field_name, filename, mime_type, content in files:
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode()
        )
        chunks.append(f"Content-Type: {mime_type}\r\n\r\n".encode())
        chunks.append(content)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"
