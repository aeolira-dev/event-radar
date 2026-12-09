"""Read-only Markdown daily digest renderer from daily L0 + L1 JSONL shards."""

from __future__ import annotations

from collections import defaultdict
from datetime import time

from event_radar.models import UTC_PLUS_8, L0Event, L1Fact, now_utc8, parse_iso_datetime
from event_radar.storage import JsonlArchiveStore


def render_daily_digest(
    store: JsonlArchiveStore,
    date_str: str | None = None,
    window: str = "full",
    max_items_per_section: int = 20,
) -> tuple[str, dict[str, int]]:
    """Render a clean human-readable Markdown digest for a given UTC+8 date.

    Args:
        store: JsonlArchiveStore pointing to the archive directory.
        date_str: YYYY-MM-DD in UTC+8 (defaults to today UTC+8).
        window: "full" | "morning" (00:00-12:00) | "evening" (12:00-24:00).
    """
    target_date = date_str or now_utc8().strftime("%Y-%m-%d")
    l0_events = list(store.iter_l0(date_from=target_date, date_to=target_date))
    l1_by_id: dict[str, L1Fact] = {}
    for fact in store.iter_l1(date_from=target_date, date_to=target_date):
        # Keep the latest extracted L1 record for display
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
        if fact.linked_targets:
            for tgt in fact.linked_targets:
                by_sector[tgt].append((ev, fact))
        else:
            other_items.append((ev, fact))

    window_label = {"full": "全天日报", "morning": "早间简报", "evening": "晚间简报"}.get(
        window, window
    )
    lines: list[str] = [
        f"# Event Radar · {target_date}（{window_label}）",
        "",
        f"> 归档总数: **{total}** | 有效事件: **{len(valid_pairs)}** | 噪点过滤: **{noise_count}** | 突发线索: **{len(high_signal)}** | 风险排雷: **{len(risk_items)}**",
        "",
    ]

    lines.append("## 1. 突发高关联线索")
    if not high_signal:
        lines.append("- 今日暂无触发突发高关联门禁的事件。")
    else:
        for ev, fact in high_signal[:max_items_per_section]:
            targets = ", ".join(fact.linked_targets) if fact.linked_targets else "-"
            nums = f" | 数值: {', '.join(fact.key_numbers)}" if fact.key_numbers else ""
            lines.append(
                f"- **[{fact.event_type} / {fact.a_share_link_level}]** [{ev.title}]({ev.url}) "
                f"（标的/行业: {targets}{nums} · 捕获 `{ev.captured_at[11:19]}`）"
            )
    lines.append("")

    lines.append("## 2. 风险与排雷事件（risk_negative）")
    if not risk_items:
        lines.append("- 今日暂无风险类事件。")
    else:
        for ev, fact in risk_items[:max_items_per_section]:
            targets = ", ".join(fact.linked_targets) if fact.linked_targets else "-"
            lines.append(
                f"- ⚠️ [{ev.title}]({ev.url})（标的/行业: {targets} · `{ev.source}` · `{ev.captured_at[11:19]}`）"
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
                lines.append(
                    f"- [{flag}·{fact.event_type}] [{ev.title}]({ev.url}) — {ev.snippet}"
                )
            lines.append("")

    if other_items:
        lines.append("## 4. 其他未映射 / 宏观观察")
        for ev, fact in other_items[:max_items_per_section]:
            tag = f"{fact.origin_market}/{fact.event_type}" if fact else "L0-only"
            lines.append(f"- `[{tag}]` [{ev.title}]({ev.url})（`{ev.captured_at[11:19]}`）")
        lines.append("")

    stats = {
        "total": total,
        "valid": len(valid_pairs),
        "noise": noise_count,
        "high_signal": len(high_signal),
        "risk": len(risk_items),
    }
    return "\n".join(lines).strip() + "\n", stats
