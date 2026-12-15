"""Zero-LLM deterministic Markdown category views derived strictly from immutable L0 + L1 JSONL."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import quote

from event_radar.config import SectorMap
from event_radar.digest import render_daily_digest
from event_radar.models import L0Event, L1Fact, now_utc8_iso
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

_EVENT_TYPE_ZH = {
    "earnings_surprise": "业绩超预期",
    "major_order": "重大订单",
    "product_launch": "新品发布",
    "policy_macro": "政策宏观",
    "industry_supply": "行业供需",
    "exec_change": "高管变动",
    "risk_negative": "风险排雷",
    "capital_action": "资本动作",
    "fund_flow": "资金流向",
    "expectation_shift": "预期变化",
}


def _resolve_event_sectors(ev: L0Event, fact: L1Fact, sector_map: SectorMap) -> list[str]:
    """Deterministically resolve official SW2021 L1 sectors (with stock lookup & legacy alias compatibility)."""
    from event_radar.sentiment import _CODE_IN_TEXT_RE

    sectors: list[str] = []
    seen: set[str] = set()
    text_hint = f"{ev.title} {fact.fact_summary} {ev.snippet}"

    def _add(name: str) -> None:
        cleaned = name.strip()
        if cleaned and cleaned != "宏观与全市场" and cleaned not in seen:
            seen.add(cleaned)
            sectors.append(cleaned)

    if ev.source.startswith("cninfo:") or fact.a_share_link_level == "direct_company":
        for tgt in fact.linked_targets:
            mapped = sector_map.lookup_stock_sector(tgt)
            if mapped:
                _add(mapped)
        if not sectors:
            for m in _CODE_IN_TEXT_RE.finditer(f"{ev.url} {ev.title}"):
                mapped = sector_map.lookup_stock_sector(m.group(1))
                if mapped:
                    _add(mapped)
                    break

    if not sectors:
        for sec in fact.sectors:
            for norm in sector_map.normalize_sector_name(sec, text_hint=text_hint):
                _add(norm)
        for tgt in fact.linked_targets:
            mapped = sector_map.lookup_stock_sector(tgt)
            if mapped:
                _add(mapped)
            else:
                for norm in sector_map.normalize_sector_name(tgt, text_hint=text_hint):
                    _add(norm)

    if not sectors:
        direct, supply, excluded = sector_map.match_text(text_hint)
        if fact.a_share_link_level != "theme_only":
            for sec in (*direct, *supply):
                _add(sec)
        elif not excluded:
            for sec in direct:
                _add(sec)
    return sectors


def _display_headline(ev: L0Event, fact: L1Fact) -> str:
    return fact.fact_summary.strip() or ev.title


def _write_clean_file(store: JsonlArchiveStore, path: Path, content: str) -> None:
    store.guard.assert_clean(content, context=f"view:{path.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _render_category_markdown(
    title: str,
    subtitle: str,
    items: list[tuple[L0Event, L1Fact]],
    max_items: int = 200,
) -> str:
    # Sort newest captured_at first
    sorted_items = sorted(items, key=lambda pair: pair[0].captured_at, reverse=True)
    shown = sorted_items[:max_items]
    by_date: dict[str, list[tuple[L0Event, L1Fact]]] = defaultdict(list)
    for ev, fact in shown:
        by_date[ev.date_shard()].append((ev, fact))

    lines = [
        f"# {title}",
        "",
        f"> {subtitle} · 累计有效事件 **{len(sorted_items)}** 条（本页展示最近 **{len(shown)}** 条，0 大模型消耗纯规则派生）",
        "",
        "[⬅️ 返回分类总导航](../README.md)",
        "",
    ]

    if not shown:
        lines.append("- 暂无归档记录。")
        return "\n".join(lines) + "\n"

    for date_str in sorted(by_date.keys(), reverse=True):
        lines.append(f"## {date_str}")
        for ev, fact in by_date[date_str]:
            icon = _POLARITY_ICON.get(fact.fact_polarity, "⚪")
            conf = _CONFIRM_ZH.get(fact.confirmation_level, "媒体")
            flag = "⚡突发·" if fact.is_unexpected else ""
            et_zh = _EVENT_TYPE_ZH.get(fact.event_type, fact.event_type)
            headline = _display_headline(ev, fact)
            tags = (" " + " ".join(f"`#{t}`" for t in fact.tags[:5])) if fact.tags else ""
            nums = f" | 数值: `{', '.join(fact.key_numbers[:3])}`" if fact.key_numbers else ""
            lines.append(
                f"- {icon} **[{flag}{et_zh}·{conf}]** [{headline}]({ev.url}){nums}{tags} "
                f"（`{ev.source}` · `{ev.captured_at[11:19]}`）"
            )
        lines.append("")

    return "\n".join(lines).strip() + "\n"


_DAILY_HEADER_STATS_RE = (
    r"当期归档:\s*\*\*(\d+)\*\*\s*\|\s*新鲜有效:\s*\*\*(\d+)\*\*"
    r".*?突发线索:\s*\*\*(\d+)\*\*\s*\|\s*风险排雷:\s*\*\*(\d+)\*\*"
)


def _parse_existing_daily_stats(path: Path) -> dict[str, int] | None:
    import re

    try:
        head = path.read_text(encoding="utf-8")[:1200]
    except OSError:
        return None
    m = re.search(_DAILY_HEADER_STATS_RE, head, flags=re.S)
    if not m:
        return None
    return {
        "total": int(m.group(1)),
        "valid": int(m.group(2)),
        "high_signal": int(m.group(3)),
        "risk": int(m.group(4)),
    }


def build_archive_views(
    store: JsonlArchiveStore,
    sector_map: SectorMap | None = None,
    max_items_per_category: int = 200,
    max_daily_index: int = 60,
    incremental_days: int = 2,
    rebuild_all: bool = False,
    max_category_days: int = 45,
    export_api: bool = True,
    api_mirror_dir: Path | None = None,
) -> dict[str, Any]:
    """Generate read-only Markdown views under `<data_dir>/views/` strictly from L0+L1 JSONL.

    - Zero LLM API calls, zero network calls.
    - Never touches or mutates immutable `data/l0/`, `data/l1/`, or `data/l2/` files.
    - By default rebuilds only the latest `incremental_days` daily Markdown files (unless an older
      file is missing or `rebuild_all=True`) and scans at most the latest `max_category_days`
      shards for `by_sector` / `by_type` views so 15-min runs stay fast even at 365+ archived days.
    """
    from event_radar.storage import ReadOnlyCachedStore

    store = ReadOnlyCachedStore.wrap(store)
    smap = sector_map or SectorMap.load()
    views_root = store.data_dir / "views"

    all_dates = store.list_dates("l0")
    recent_dates = set(sorted(all_dates, reverse=True)[: max(1, incremental_days)])
    cat_date_from: str | None = None
    if not rebuild_all and max_category_days > 0 and len(all_dates) > max_category_days:
        cat_date_from = all_dates[-max_category_days]

    l0_by_id = {ev.event_id: ev for ev in store.iter_l0(date_from=cat_date_from)}
    l1_by_id: dict[str, L1Fact] = {}
    for fact in store.iter_l1(date_from=cat_date_from):
        l1_by_id[fact.event_id] = fact

    by_sector: dict[str, list[tuple[L0Event, L1Fact]]] = defaultdict(list)
    by_type: dict[str, list[tuple[L0Event, L1Fact]]] = defaultdict(list)
    daily_counts: dict[str, dict[str, int]] = {}

    # 1. Generate daily Markdown digests under views/daily/YYYY/YYYY-MM-DD.md
    daily_files_written = 0
    daily_files_skipped = 0
    for date_str in all_dates:
        year = date_str[:4]
        out_path = views_root / "daily" / year / f"{date_str}.md"
        if not rebuild_all and date_str not in recent_dates and out_path.is_file():
            parsed = _parse_existing_daily_stats(out_path)
            if parsed is not None:
                daily_counts[date_str] = parsed
                daily_files_skipped += 1
                continue
        md, stats = render_daily_digest(store=store, date_str=date_str, window="full")
        daily_counts[date_str] = stats
        nav_header = "[⬅️ 返回分类总导航](../../README.md)\n\n"
        _write_clean_file(store, out_path, nav_header + md)
        daily_files_written += 1

    # 2. Bucket valid events in rolling window by sector & event_type
    valid_total = 0
    for event_id, ev in l0_by_id.items():
        fact = l1_by_id.get(event_id)
        if fact is None or fact.is_noise:
            continue
        valid_total += 1
        sectors = _resolve_event_sectors(ev, fact, smap)
        for sec in sectors:
            by_sector[sec].append((ev, fact))
        if fact.event_type in _EVENT_TYPE_ZH:
            by_type[fact.event_type].append((ev, fact))

    # 3. Generate sector views under views/by_sector/<sector>.md
    sector_order = list(smap.by_name.keys()) + sorted(
        k for k in by_sector.keys() if k not in smap.by_name
    )
    sector_summary: list[tuple[str, str, int, str]] = []
    written_sector_filenames: set[str] = set()
    by_sector_dir = views_root / "by_sector"
    for sec_name in sector_order:
        items = by_sector.get(sec_name, [])
        if not items:
            continue
        sec_def = smap.by_name.get(sec_name)
        etf_label = sec_def.etf_display if sec_def and sec_def.etf_symbol else "-"
        md = _render_category_markdown(
            title=f"行业分类日报 · {sec_name}",
            subtitle=f"对应场内 ETF: `{etf_label}`",
            items=items,
            max_items=max_items_per_category,
        )
        fname = f"{sec_name}.md"
        _write_clean_file(store, by_sector_dir / fname, md)
        written_sector_filenames.add(fname)
        latest_ts = max(ev.captured_at for ev, _ in items)
        sector_summary.append((sec_name, etf_label, len(items), latest_ts[:16].replace("T", " ")))

    # Remove stale derived sector views (e.g. pre-SW2021 custom sector names)
    if by_sector_dir.exists():
        for old_md in by_sector_dir.glob("*.md"):
            if old_md.name not in written_sector_filenames:
                old_md.unlink(missing_ok=True)

    # Remove retired legacy derived files (old single-chain & archived everyday price wall)
    import shutil

    for retired_file in (
        views_root / "chain.html",
        store.data_dir / "docs" / "chain.html",
        views_root / "prices.html",
        store.data_dir / "docs" / "prices.html",
        views_root / "product_prices.json",
        views_root / "product_price_history.json",
    ):
        if retired_file.exists():
            retired_file.unlink(missing_ok=True)
    for retired_dir in (views_root / "prices", store.data_dir / "docs" / "prices"):
        if retired_dir.is_dir():
            shutil.rmtree(retired_dir, ignore_errors=True)

    # 4. Generate event-type views under views/by_type/<type_zh>.md
    type_summary: list[tuple[str, str, int]] = []
    for et_key, et_zh in _EVENT_TYPE_ZH.items():
        items = by_type.get(et_key, [])
        if not items:
            continue
        md = _render_category_markdown(
            title=f"事件类型归档 · {et_zh}（{et_key}）",
            subtitle=f"事件大类: `{et_key}`",
            items=items,
            max_items=max_items_per_category,
        )
        _write_clean_file(store, views_root / "by_type" / f"{et_zh}.md", md)
        type_summary.append((et_zh, et_key, len(items)))

    from event_radar.dashboard import build_html_dashboard
    from event_radar.news_page import build_news_page
    from event_radar.outlook_page import build_outlook_page
    from event_radar.path_tracker import build_path_tracker

    outlook_ctx: dict[str, Any] = {}
    dashboard_info = build_html_dashboard(store=store, sector_map=smap, outlook_context_out=outlook_ctx)
    news_info = build_news_page(
        store=store,
        sector_map=smap,
        precomputed_pairs=outlook_ctx.get("policy_pairs") if outlook_ctx else None,
    )
    outlook_info = build_outlook_page(
        store=store,
        sector_map=smap,
        precomputed=outlook_ctx if outlook_ctx else None,
    )
    tracker_info = build_path_tracker(store=store)

    from event_radar.pre_open_forecast import write_pre_open_forecast_views

    pre_open_fc = outlook_ctx.get("pre_open_forecast") if outlook_ctx else None
    forecast_views_info: dict[str, str] | None = None
    if isinstance(pre_open_fc, dict) and pre_open_fc.get("target_trade_date"):
        forecast_views_info = write_pre_open_forecast_views(store=store, forecast=pre_open_fc)

    # 5. Generate master navigation README under views/README.md
    from event_radar.chain_pages import _CATEGORY_ORDER, _CHAIN_DISPLAY_ORDER
    from event_radar.path_tracker import (
        discover_macro_topic_rule_files,
        discover_tracker_rule_files,
        load_macro_topic_rules,
        load_tracker_rules,
    )

    macro_topic_cfgs = [load_macro_topic_rules(p) for p in discover_macro_topic_rule_files()]
    chain_cfgs = [load_tracker_rules(p) for p in discover_tracker_rule_files()]
    chain_cfgs.sort(
        key=lambda c: (
            _CATEGORY_ORDER.get(str(c.get("category_id", "")), 99),
            _CHAIN_DISPLAY_ORDER.get(str(c.get("id", "")), 99),
            str(c.get("id", "")),
        )
    )

    updated_at = now_utc8_iso()
    nav_lines = [
        "# Event Radar 全球宏观与双市场投研导航",
        "",
        f"> 更新时间: `{updated_at}` | 归档总天数: **{len(all_dates)}** | 有效事件总数: **{valid_total}**",
        "> 本目录全部由纯本地规则从不可篡改底稿 `data/l0 + data/l1` 自动派生，**0 大模型调用、随时可重生成**。",
        "> 🧭 双市场投研总览（GitHub Pages 首页 `docs/index.html` / 兼容 `docs/dashboard.html`）：本地打开 [`views/index.html`](index.html)。",
        "> 📰 国家政策与市场新闻中心（部委官方政策 + 连续时间流快讯，`docs/news.html`）：本地打开 [`views/news.html`](news.html)。",
        "> 🔭 宏观经济导读与趋势前瞻（四支柱 + 四条传导链 + 经济周期时钟 + 趋势推演，`docs/outlook.html`）：本地打开 [`views/outlook.html`](outlook.html)。",
        "> 🌍 世界宏观全景星图 & 多专题子图（`docs/tracker.html`）：本地打开 [`views/tracker.html`](tracker.html)。",
        "> 🧬 跨市场深度产业链手册库（`docs/chains.html` & `docs/chains/<id>.html`）：本地打开 [`views/chains.html`](chains.html)。",
        *(
            ["> 🎯 盘前大盘与行业量化预测（严格 PIT · 附 Walk-Forward 样本外实证与复盘账本）：本地打开 [`views/pre_open_forecast.md`](pre_open_forecast.md)。"]
            if (views_root / "pre_open_forecast.md").is_file()
            else []
        ),
        *(
            ["> 🤖 定时 AI 深度研判简报（`views/ai_judgment.json` / `views/ai_judgment.md`）：本地打开 [`views/ai_judgment.md`](ai_judgment.md)。"]
            if (views_root / "ai_judgment.md").is_file()
            else []
        ),
        "",
        "## 0. 世界宏观专题子图（总览骨架 + 可扩展专题拆解）",
        "",
        "| 专题 | 定位 | 星图直达 |",
        "|---|---|---|",
        "| 🌐 世界宏观全景总览 | 4 层全球宏观因果传导主骨架（政策地缘 → 金融定价中枢 → 大宗商品 → 全球资产产业） | [打开总览星图](tracker.html?view=macro_global) |",
    ]
    for mcfg in macro_topic_cfgs:
        mmeta = mcfg.get("meta") if isinstance(mcfg.get("meta"), dict) else mcfg
        mid = str(mmeta.get("id", ""))
        if not mid:
            continue
        micon = str(mmeta.get("icon", "🧭"))
        mname = str(mmeta.get("short_name") or mmeta.get("name") or mid)
        mdesc = str(mmeta.get("description") or mmeta.get("subtitle") or "")
        nav_lines.append(f"| {micon} {mname} | {mdesc} | [下钻专题星图](tracker.html?view={mid}) |")

    nav_lines.extend(
        [
            "",
            "## 1. 跨市场深度产业链专题（独立百科专页 & 星图画布）",
            "",
            "| 所属大类 | 产业链专页 | 关联申万行业 | 核心简介 |",
            "|---|---|---|---|",
        ]
    )
    for cfg in chain_cfgs:
        cid = str(cfg.get("id", ""))
        if not cid:
            continue
        cat = str(cfg.get("category", cfg.get("commodity_group", "专题产业链")))
        icon = str(cfg.get("icon", "🧬"))
        sname = str(cfg.get("short_name", cid))
        secs = " / ".join(str(x) for x in cfg.get("parent_sectors", [])) or "-"
        tagline = str((cfg.get("intro") or {}).get("tagline") or cfg.get("subtitle") or "")
        nav_lines.append(
            f"| {cat} | [{icon} {sname}](chains/{cid}.html) | `{secs}` | {tagline} |"
        )

    nav_lines.extend(
        [
            "",
            "## 2. 按申万一级行业分类浏览（SW 2021 · 31 行业）",
            "",
            "| 申万一级行业 | 基准 ETF | 累计有效事件 | 最新捕获时间 |",
            "|---|---|---:|---|",
        ]
    )
    if sector_summary:
        for sec_name, etf_label, cnt, latest_str in sorted(
            sector_summary, key=lambda x: (-x[2], x[0])
        ):
            encoded = quote(f"{sec_name}.md")
            nav_lines.append(
                f"| [{sec_name}](by_sector/{encoded}) | `{etf_label}` | {cnt} | `{latest_str}` |"
            )
    else:
        nav_lines.append("| (暂无已归类行业事件) | - | 0 | - |")

    nav_lines.extend(
        [
            "",
            "## 3. 按事件类型浏览",
            "",
            "| 事件类型 | 英文枚举 | 累计条数 |",
            "|---|---|---:|",
        ]
    )
    if type_summary:
        for et_zh, et_key, cnt in sorted(type_summary, key=lambda x: (-x[2], x[0])):
            encoded = quote(f"{et_zh}.md")
            nav_lines.append(f"| [{et_zh}](by_type/{encoded}) | `{et_key}` | {cnt} |")
    else:
        nav_lines.append("| (暂无记录) | - | 0 |")

    nav_lines.extend(
        [
            "",
            "## 4. 每日完整中文日报（最近 60 天）",
            "",
            "| 日期 | 归档总数 | 有效事件 | 突发线索 | 风险排雷 |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for date_str in sorted(all_dates, reverse=True)[:max_daily_index]:
        st = daily_counts[date_str]
        year = date_str[:4]
        nav_lines.append(
            f"| [{date_str}](daily/{year}/{date_str}.md) | {st['total']} | {st['valid']} | {st['high_signal']} | {st['risk']} |"
        )

    _write_clean_file(store, views_root / "README.md", "\n".join(nav_lines).strip() + "\n")

    api_v1_info: dict[str, Any] | None = None
    if export_api:
        from event_radar.api_export import export_static_api_v1

        api_v1_info = export_static_api_v1(
            store=store,
            sector_map=smap,
            rebuild_all=rebuild_all,
            mirror_dir=api_mirror_dir,
            precomputed_forecast=pre_open_fc,
        )

    out: dict[str, Any] = {
        "updated_at": updated_at,
        "daily_files": daily_files_written,
        "daily_files_skipped": daily_files_skipped,
        "sector_files": len(sector_summary),
        "type_files": len(type_summary),
        "valid_events": valid_total,
        "dashboard": dashboard_info,
        "news": news_info,
        "outlook": outlook_info,
        "tracker": tracker_info,
    }
    if forecast_views_info is not None:
        out["pre_open_forecast"] = forecast_views_info
    if api_v1_info is not None:
        out["api_v1"] = api_v1_info
    return out
