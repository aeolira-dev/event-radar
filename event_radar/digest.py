"""Read-only Markdown daily digest and Telegram rich HTML briefing renderer."""

from __future__ import annotations

import html
import os
from collections import defaultdict
from datetime import time
from typing import Any

from event_radar.models import UTC_PLUS_8, L0Event, L1Fact, now_utc8, parse_iso_datetime
from event_radar.sentiment import (
    compute_market_sentiment,
    render_sentiment_markdown_table,
    render_telegram_sentiment_bar_html,
)
from event_radar.storage import JsonlArchiveStore

_POLARITY_ICON = {
    "positive": "🟢",
    "negative": "🔴",
    "mixed": "🟡",
    "neutral": "⚪",
}

_CONFIRM_ZH = {
    "official": "官宣",
    "media_reported": "媒体",
    "rumor_or_commentary": "传闻",
}

_LINK_PRIORITY = {
    "direct_company": 0,
    "core_supply_chain": 1,
    "theme_only": 2,
}

_CONFIRM_PRIORITY = {
    "official": 0,
    "media_reported": 1,
    "rumor_or_commentary": 2,
}


def _load_window_pairs(
    store: JsonlArchiveStore,
    date_str: str | None = None,
    window: str = "full",
) -> tuple[str, list[tuple[L0Event, L1Fact | None]]]:
    target_date = date_str or now_utc8().strftime("%Y-%m-%d")
    l0_events = list(store.iter_l0(date_from=target_date, date_to=target_date))
    l1_by_id: dict[str, L1Fact] = {}
    for fact in store.iter_l1(date_from=target_date, date_to=target_date):
        l1_by_id[fact.event_id] = fact

    filtered_pairs: list[tuple[L0Event, L1Fact | None]] = []
    for ev in l0_events:
        dt = parse_iso_datetime(ev.captured_at).astimezone(UTC_PLUS_8)
        t = dt.time()
        if window == "morning" and t >= time(12, 0, 0):
            continue
        if window == "evening" and t < time(12, 0, 0):
            continue
        filtered_pairs.append((ev, l1_by_id.get(ev.event_id)))
    return target_date, filtered_pairs


def _headline_for_display(ev: L0Event, fact: L1Fact | None) -> str:
    if fact is not None and fact.fact_summary.strip():
        return fact.fact_summary.strip()
    return ev.title


def _sector_keys(fact: L1Fact) -> list[str]:
    if fact.sectors:
        return list(fact.sectors)
    return list(fact.linked_targets)


def _rank_pair(pair: tuple[L0Event, L1Fact]) -> tuple[int, int, int, str]:
    ev, fact = pair
    return (
        _LINK_PRIORITY.get(fact.a_share_link_level, 9),
        _CONFIRM_PRIORITY.get(fact.confirmation_level, 9),
        0 if fact.key_numbers else 1,
        ev.captured_at,
    )


def render_daily_digest(
    store: JsonlArchiveStore,
    date_str: str | None = None,
    window: str = "full",
    max_items_per_section: int = 20,
) -> tuple[str, dict[str, int]]:
    """Render a clean human-readable Markdown digest for CLI/file reading."""
    target_date, filtered_pairs = _load_window_pairs(store, date_str=date_str, window=window)

    total = len(filtered_pairs)
    noise_count = sum(1 for _ev, f in filtered_pairs if f is not None and f.is_noise)
    valid_pairs = [(ev, f) for ev, f in filtered_pairs if f is None or not f.is_noise]

    high_signal: list[tuple[L0Event, L1Fact]] = []
    risk_items: list[tuple[L0Event, L1Fact]] = []
    by_sector: dict[str, list[tuple[L0Event, L1Fact]]] = defaultdict(list)
    other_items: list[tuple[L0Event, L1Fact | None]] = []

    for ev, fact in valid_pairs:
        if fact is None:
            other_items.append((ev, None))
            continue
        if fact.event_type == "risk_negative":
            risk_items.append((ev, fact))
        elif fact.is_unexpected and fact.a_share_link_level != "theme_only":
            high_signal.append((ev, fact))
        keys = _sector_keys(fact)
        if keys:
            for k in keys:
                by_sector[k].append((ev, fact))
        else:
            other_items.append((ev, fact))

    high_signal.sort(key=_rank_pair)
    risk_items.sort(key=_rank_pair)

    sentiment = compute_market_sentiment(filtered_pairs, date_str=target_date, window=window)
    sentiment_table = render_sentiment_markdown_table(sentiment)

    window_label = {"full": "全天日报", "morning": "早间简报", "evening": "晚间简报"}.get(
        window, window
    )
    lines: list[str] = [
        f"# Event Radar · {target_date}（{window_label}）",
        "",
        f"> 归档总数: **{total}** | 有效事件: **{len(valid_pairs)}** | 噪点过滤: **{noise_count}** | 突发线索: **{len(high_signal)}** | 风险排雷: **{len(risk_items)}**",
        "",
    ]
    if sentiment_table:
        lines.append(sentiment_table)

    lines.append("## 1. 突发高关联线索")
    if not high_signal:
        lines.append("- 今日暂无触发突发高关联门禁的事件。")
    else:
        for ev, fact in high_signal[:max_items_per_section]:
            icon = _POLARITY_ICON.get(fact.fact_polarity, "⚪")
            conf = _CONFIRM_ZH.get(fact.confirmation_level, "媒体")
            targets = ", ".join(fact.linked_targets) if fact.linked_targets else "-"
            tags = " ".join(f"#{t}" for t in fact.tags) if fact.tags else ""
            nums = f" | 数值: {', '.join(fact.key_numbers)}" if fact.key_numbers else ""
            headline = _headline_for_display(ev, fact)
            lines.append(
                f"- {icon} **[{fact.event_type} · {conf}]** [{headline}]({ev.url}) "
                f"（行业/标的: {targets}{nums} {tags} · `{ev.captured_at[11:19]}`）"
            )
    lines.append("")

    lines.append("## 2. 风险与排雷事件（risk_negative）")
    if not risk_items:
        lines.append("- 今日暂无风险类事件。")
    else:
        for ev, fact in risk_items[:max_items_per_section]:
            targets = ", ".join(fact.linked_targets) if fact.linked_targets else "-"
            headline = _headline_for_display(ev, fact)
            lines.append(
                f"- ⚠️ [{headline}]({ev.url})（标的/行业: {targets} · `{ev.source}` · `{ev.captured_at[11:19]}`）"
            )
    lines.append("")

    lines.append("## 3. 按行业 / 标的分组摘要")
    if not by_sector:
        lines.append("- 暂无明确映射到行业或个股的事件。")
    else:
        for sector_key in sorted(by_sector.keys()):
            bucket = by_sector[sector_key]
            lines.append(f"### {sector_key}（{len(bucket)}）")
            for ev, fact in bucket[:max_items_per_section]:
                flag = "⚡突发" if fact.is_unexpected else "常规"
                icon = _POLARITY_ICON.get(fact.fact_polarity, "⚪")
                headline = _headline_for_display(ev, fact)
                tags = (" " + " ".join(f"#{t}" for t in fact.tags)) if fact.tags else ""
                lines.append(f"- {icon} [{flag}·{fact.event_type}] [{headline}]({ev.url}){tags}")
            lines.append("")

    if other_items:
        lines.append("## 4. 其他未映射 / 宏观观察")
        for ev, fact in other_items[:max_items_per_section]:
            tag = f"{fact.origin_market}/{fact.event_type}" if fact else "L0-only"
            headline = _headline_for_display(ev, fact)
            lines.append(f"- `[{tag}]` [{headline}]({ev.url})（`{ev.captured_at[11:19]}`）")
        lines.append("")

    stats = {
        "total": total,
        "valid": len(valid_pairs),
        "noise": noise_count,
        "high_signal": len(high_signal),
        "risk": len(risk_items),
    }
    return "\n".join(lines).strip() + "\n", stats


def split_telegram_html_blocks(blocks: list[str], max_chars: int = 3800) -> list[str]:
    """Pack logical HTML blocks into <= max_chars Telegram pages without breaking HTML tags."""
    cleaned = [b.strip() for b in blocks if b and b.strip()]
    if not cleaned:
        return []

    pages: list[str] = []
    current_parts: list[str] = []
    current_len = 0

    for block in cleaned:
        # Reserve room for pagination footer/header if needed
        if len(block) > max_chars:
            # Trim oversized single expandable block safely line-by-line
            block = _trim_oversized_block(block, max_chars)

        sep_len = 2 if current_parts else 0
        if current_parts and current_len + sep_len + len(block) > max_chars:
            pages.append("\n\n".join(current_parts))
            current_parts = [block]
            current_len = len(block)
        else:
            current_parts.append(block)
            current_len += sep_len + len(block)

    if current_parts:
        pages.append("\n\n".join(current_parts))

    if len(pages) > 1:
        total_pages = len(pages)
        pages = [
            f"<i>📄 第 {idx}/{total_pages} 页</i>\n\n{page}"
            for idx, page in enumerate(pages, start=1)
        ]
    return pages


def _trim_oversized_block(block: str, max_chars: int) -> str:
    is_quote = block.startswith("<blockquote expandable>") and block.endswith("</blockquote>")
    inner = block
    prefix = ""
    suffix = ""
    if is_quote:
        prefix = "<blockquote expandable>"
        suffix = "\n…（更多请点下方完整档案）</blockquote>"
        inner = block[len("<blockquote expandable>") : -len("</blockquote>")]
    else:
        suffix = "\n…（已精简）"

    budget = max(200, max_chars - len(prefix) - len(suffix))
    kept_lines: list[str] = []
    used = 0
    for line in inner.splitlines():
        add_len = len(line) + (1 if kept_lines else 0)
        if used + add_len > budget:
            break
        kept_lines.append(line)
        used += add_len
    return prefix + "\n".join(kept_lines) + suffix


def _resolve_dashboard_url(
    repo: str,
    explicit_url: str | None,
    target_date: str,
    window: str,
) -> str:
    base = (
        explicit_url
        if explicit_url is not None
        else os.environ.get("DASHBOARD_URL", "")
    ).strip()
    if not base and repo and "/" in repo:
        owner, name = repo.split("/", 1)
        if owner and name:
            base = f"https://{owner}.github.io/{name}/"
    if not base:
        return ""
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}date={target_date}&window={window}"


def render_telegram_digest_html(
    store: JsonlArchiveStore,
    date_str: str | None = None,
    window: str = "full",
    max_high_signal: int = 6,
    max_risk: int = 4,
    max_sectors: int = 5,
    max_per_sector: int = 3,
    max_sentiment_bars: int = 6,
    include_sentiment_block: bool = True,
    data_repo: str | None = None,
    dashboard_url: str | None = None,
    use_webapp: bool | None = None,
    max_chars: int = 3800,
) -> tuple[list[str], dict[str, int], dict[str, Any] | None]:
    """Render a strictly single-message curated Telegram HTML briefing with clean native card & buttons."""
    target_date, filtered_pairs = _load_window_pairs(store, date_str=date_str, window=window)

    total = len(filtered_pairs)
    noise_count = sum(1 for _ev, f in filtered_pairs if f is not None and f.is_noise)
    valid_pairs = [(ev, f) for ev, f in filtered_pairs if f is None or not f.is_noise]

    high_signal: list[tuple[L0Event, L1Fact]] = []
    risk_items: list[tuple[L0Event, L1Fact]] = []
    by_sector: dict[str, list[tuple[L0Event, L1Fact]]] = defaultdict(list)

    for ev, fact in valid_pairs:
        if fact is None:
            continue
        if fact.event_type == "risk_negative":
            risk_items.append((ev, fact))
        elif fact.is_unexpected and fact.a_share_link_level != "theme_only":
            high_signal.append((ev, fact))
        for sec in _sector_keys(fact):
            by_sector[sec].append((ev, fact))

    high_signal.sort(key=_rank_pair)
    risk_items.sort(key=_rank_pair)

    sentiment = compute_market_sentiment(filtered_pairs, date_str=target_date, window=window)

    window_label = {"full": "全天日报", "morning": "早间简报", "evening": "晚间简报"}.get(
        window, window
    )
    ranked_sectors = sorted(by_sector.items(), key=lambda kv: (-len(kv[1]), kv[0]))

    def _compose(
        lim_high: int,
        lim_risk: int,
        lim_sec: int,
        lim_per_sec: int,
        lim_sent_bars: int,
    ) -> str:
        blocks: list[str] = [
            (
                f"<b>📡 Event Radar · {html.escape(target_date)}（{html.escape(window_label)}）</b>\n"
                f"📊 归档 <b>{total}</b> 条 · 有效 <b>{len(valid_pairs)}</b> · "
                f"突发 <b>{len(high_signal)}</b> · 风险 <b>{len(risk_items)}</b> · 滤噪 {noise_count}"
            )
        ]

        if include_sentiment_block and lim_sent_bars > 0:
            bar_block = render_telegram_sentiment_bar_html(sentiment, max_sectors=lim_sent_bars)
            if bar_block:
                blocks.append(bar_block)

        if high_signal:
            lead_lines = [
                f"<b>⚡ 核心突发线索（精选 {min(len(high_signal), lim_high)}/{len(high_signal)}）</b>"
            ]
            for ev, fact in high_signal[:lim_high]:
                icon = _POLARITY_ICON.get(fact.fact_polarity, "⚪")
                conf = _CONFIRM_ZH.get(fact.confirmation_level, "媒体")
                summary = html.escape(_headline_for_display(ev, fact)[:68])
                url_esc = html.escape(ev.url, quote=True)
                sec_str = html.escape(" / ".join(fact.sectors or fact.linked_targets[:2]) or "综合")
                tag_str = " ".join(f"#{html.escape(t)}" for t in fact.tags[:2])
                num_str = (
                    f" · <code>{html.escape(', '.join(fact.key_numbers[:2]))}</code>"
                    if fact.key_numbers
                    else ""
                )
                meta = f"└ [{sec_str}·{conf}]{num_str} {tag_str} · <a href=\"{url_esc}\">原文</a>"
                lead_lines.append(f"{icon} <b>{summary}</b>\n{meta.strip()}")
            blocks.append("\n".join(lead_lines))
        else:
            blocks.append("<b>⚡ 核心突发线索</b>\n今日该时段暂无触发高关联突发门禁的事件。")

        if risk_items and lim_risk > 0:
            risk_lines = [
                f"<b>⚠️ 风险与排雷（精选 {min(len(risk_items), lim_risk)}/{len(risk_items)}）</b>"
            ]
            for ev, fact in risk_items[:lim_risk]:
                summary = html.escape(_headline_for_display(ev, fact)[:60])
                url_esc = html.escape(ev.url, quote=True)
                tgt = html.escape(", ".join(fact.linked_targets[:2]) or "-")
                risk_lines.append(f"🔴 {summary}（<code>{tgt}</code> · <a href=\"{url_esc}\">原文</a>）")
            blocks.append("\n".join(risk_lines))

        chosen_sectors = ranked_sectors[:lim_sec]
        if chosen_sectors and lim_per_sec > 0:
            q_lines = ["<b>📂 热门行业快览（点击展开）</b>"]
            for sec_name, items in chosen_sectors:
                items_sorted = sorted(items, key=_rank_pair)
                q_lines.append(f"<b>【{html.escape(sec_name)} · {len(items)}条】</b>")
                for ev, fact in items_sorted[:lim_per_sec]:
                    icon = _POLARITY_ICON.get(fact.fact_polarity, "⚪")
                    summary = html.escape(_headline_for_display(ev, fact)[:56])
                    url_esc = html.escape(ev.url, quote=True)
                    q_lines.append(f"{icon} {summary} · <a href=\"{url_esc}\">原文</a>")
            omitted_sectors = len(ranked_sectors) - len(chosen_sectors)
            if omitted_sectors > 0:
                q_lines.append(f"<i>…其余 {omitted_sectors} 个行业请点下方「行业分类日报」</i>")
            blocks.append("<blockquote expandable>" + "\n".join(q_lines) + "</blockquote>")

        return "\n\n".join(blocks)

    # Progressively tighten counts if an unusually busy day exceeds max_chars -> ALWAYS 1 single message!
    single_message = ""
    tiers = [
        (max_high_signal, max_risk, max_sectors, max_per_sector, max_sentiment_bars),
        (
            min(max_high_signal, 5),
            min(max_risk, 3),
            min(max_sectors, 4),
            min(max_per_sector, 2),
            min(max_sentiment_bars, 5),
        ),
        (
            min(max_high_signal, 4),
            min(max_risk, 2),
            min(max_sectors, 3),
            2,
            min(max_sentiment_bars, 4),
        ),
        (
            min(max_high_signal, 3),
            min(max_risk, 2),
            min(max_sectors, 2),
            1,
            min(max_sentiment_bars, 3),
        ),
        (min(max_high_signal, 3), 1, 0, 0, min(max_sentiment_bars, 3)),
        (min(max_high_signal, 2), 1, 0, 0, 0),
    ]
    for lim_h, lim_r, lim_s, lim_ps, lim_sb in tiers:
        candidate = _compose(lim_h, lim_r, lim_s, lim_ps, lim_sb)
        single_message = candidate
        if len(candidate) <= max_chars:
            break

    if len(single_message) > max_chars:
        single_message = _trim_oversized_block(single_message, max_chars)

    repo = (data_repo if data_repo is not None else os.environ.get("DATA_REPO", "")).strip()
    resolved_dashboard_url = _resolve_dashboard_url(
        repo=repo,
        explicit_url=dashboard_url,
        target_date=target_date,
        window=window,
    )
    webapp_flag = (
        use_webapp
        if use_webapp is not None
        else os.environ.get("TELEGRAM_USE_WEBAPP", "").strip().lower() in ("1", "true", "yes")
    )

    keyboard_rows: list[list[dict[str, Any]]] = []
    if resolved_dashboard_url:
        if webapp_flag:
            keyboard_rows.append(
                [{"text": "📊 打开交互情绪面板", "web_app": {"url": resolved_dashboard_url}}]
            )
        else:
            keyboard_rows.append(
                [{"text": "📊 打开交互情绪面板", "url": resolved_dashboard_url}]
            )
    if repo:
        year = target_date[:4]
        daily_view_url = f"https://github.com/{repo}/blob/main/views/daily/{year}/{target_date}.md"
        sector_view_url = f"https://github.com/{repo}/blob/main/views/README.md"
        keyboard_rows.append(
            [
                {"text": "📰 今日完整日报", "url": daily_view_url},
                {"text": "📂 行业分类日报", "url": sector_view_url},
            ]
        )

    reply_markup: dict[str, Any] | None = (
        {"inline_keyboard": keyboard_rows} if keyboard_rows else None
    )

    stats = {
        "total": total,
        "valid": len(valid_pairs),
        "noise": noise_count,
        "high_signal": len(high_signal),
        "risk": len(risk_items),
        "telegram_pages": 1,
        "telegram_chars": len(single_message),
    }
    return [single_message], stats, reply_markup


def render_telegram_sentiment_photo(
    store: JsonlArchiveStore,
    date_str: str | None = None,
    window: str = "full",
    data_repo: str | None = None,
    dashboard_url: str | None = None,
    use_webapp: bool | None = None,
) -> tuple[bytes | None, str, dict[str, Any] | None]:
    """Render optional in-memory HD diverging bar card PNG + concise caption + dashboard button."""
    from event_radar.chart_card import render_sentiment_card_png

    target_date, filtered_pairs = _load_window_pairs(store, date_str=date_str, window=window)
    sentiment = compute_market_sentiment(filtered_pairs, date_str=target_date, window=window)
    png_bytes = render_sentiment_card_png(sentiment)
    if not png_bytes:
        return None, "", None

    window_label = {"full": "全天简报", "morning": "早间简报", "evening": "晚间简报"}.get(
        window, window
    )
    caption = (
        f"<b>📊 Event Radar · {html.escape(target_date)}（{html.escape(window_label)}）</b>\n"
        f"全市场状态：<b>{html.escape(sentiment.market_regime)}</b> · "
        f"🟢 利多 {sentiment.pos_total} · 🔴 利空 {sentiment.neg_total} · 🟡 混合 {sentiment.mixed_total}"
    )

    repo = (data_repo if data_repo is not None else os.environ.get("DATA_REPO", "")).strip()
    resolved_url = _resolve_dashboard_url(
        repo=repo,
        explicit_url=dashboard_url,
        target_date=target_date,
        window=window,
    )
    webapp_flag = (
        use_webapp
        if use_webapp is not None
        else os.environ.get("TELEGRAM_USE_WEBAPP", "").strip().lower() in ("1", "true", "yes")
    )
    markup: dict[str, Any] | None = None
    if resolved_url:
        btn = (
            {"text": "📊 打开交互情绪面板（点击行业下钻明细）", "web_app": {"url": resolved_url}}
            if webapp_flag
            else {"text": "📊 打开交互情绪面板（点击行业下钻明细）", "url": resolved_url}
        )
        markup = {"inline_keyboard": [[btn]]}
    return png_bytes, caption, markup
