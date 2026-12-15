"""Zero-LLM Policy & News Center page generator (`views/news.html` & `docs/news.html`) + homepage quick feed."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from event_radar.config import SectorMap
from event_radar.models import L0Event, L1Fact, now_utc8, now_utc8_iso, parse_iso_utc8
from event_radar.outlook_page import parse_upcoming_calendar_entries
from event_radar.provenance import (
    TIER1_OFFICIAL,
    classify_source_tier,
    human_source_label,
    is_non_financial_local_incident,
    is_non_market_entertainment_noise,
    is_official_policy_source,
    is_routine_it_patch_or_recovery,
)
from event_radar.sources.structured import STRUCT_MODEL_VERSION, fact_kind_from_url
from event_radar.storage import JsonlArchiveStore, ReadOnlyCachedStore
from event_radar.templates import load_template as _load_template

_NEWS_TEMPLATE = _load_template("news.html")

_MINISTRY_GROUP_MAP: dict[str, str] = {
    "gov_cn:policy": "国务院",
    "gov_cn:yaowen_policy": "国务院",
    "gov_cn:zhengce_jiedu": "国务院",
    "gov_cn:pbc": "央行",
    "gov_cn:pbc_omo": "央行",
    "gov_cn:mof": "财政部",
    "gov_cn:mof_news": "财政部",
    "gov_cn:ndrc": "发改委",
    "gov_cn:ndrc_gh": "发改委",
    "gov_cn:ndrc_news": "发改委",
    "gov_cn:csrc": "证监会",
    "gov_cn:csrc_news": "证监会",
    "gov_cn:nfra_policy": "金融监管",
    "gov_cn:nfra_news": "金融监管",
    "gov_cn:miit": "工信部",
    "gov_cn:most": "科技部",
    "gov_cn:most_news": "科技部",
    "gov_cn:mofcom": "商务部",
    "gov_cn:sasac": "国资委",
    "gov_cn:nda_policy": "国家数据局",
    "gov_cn:nda_news": "国家数据局",
    "gov_cn:nbs_releases": "统计局",
    "nbs:macro_releases": "统计局",
    "gov_cn:safe": "外汇局",
    "gov_cn:nhsa": "医保局",
    "gov_cn:mee_policy": "生态环境",
    "gov_cn:moa_news": "农业农村",
    "rss:gnews_cn_ministries_extra": "部委动态",
}

_CN_MINISTRY_TEXT_RE = re.compile(
    r"国务院|国常会|政治局|央行|中国人民银行|财政部|发改委|证监会|金融监管总局|工信部|商务部|科技部|国资委|国家数据局|统计局|外汇局|医保局|海关总署|能源局|市场监管总局"
)
_BARE_PCT_RE = re.compile(r"^\d+(?:\.\d+)?%$")
_YEAR_NUM_RE = re.compile(r"^20\d{2}年?$")
_SIM_CLEAN_RE = re.compile(r"[\s\W_]+")
_SKIP_STRUCT_KINDS = frozenset(
    {
        "macro_calendar",
        "unlock_calendar",
        "earnings_calendar_us",
        "treasury_auction",
        "block_trade",
        "holder_trade",
        "buyback",
        "survey",
        "top_list_inst",
        "etf_share",
        "etf_flow",
        "margin_market",
        "limit_sentiment",
    }
)


def _infer_ministry_group(source_id: str, text: str) -> str:
    sid = str(source_id or "").strip().lower()
    if sid in _MINISTRY_GROUP_MAP:
        return _MINISTRY_GROUP_MAP[sid]
    if sid.startswith("gov_cn:"):
        return "其他部委"
    if sid in ("rss:fed_monetary", "rss:fed_all", "rss:fed_speeches"):
        return "美联储"
    if sid in ("rss:ecb_press", "rss:boj_whatsnew", "rss:boe_news"):
        return "海外央行"
    if sid in ("rss:whitehouse_actions", "rss:sec_press", "rss:eia_press", "us_treasury:auctions", "bls:macro_releases"):
        return "美国官方"
    for key, grp in (
        ("国务院", "国务院"),
        ("国常会", "国务院"),
        ("中国人民银行", "央行"),
        ("央行", "央行"),
        ("财政部", "财政部"),
        ("发改委", "发改委"),
        ("证监会", "证监会"),
        ("金融监管总局", "金融监管"),
        ("工信部", "工信部"),
        ("商务部", "商务部"),
        ("科技部", "科技部"),
        ("国资委", "国资委"),
        ("国家数据局", "国家数据局"),
        ("统计局", "统计局"),
    ):
        if key in text:
            return grp
    return ""


def _clean_nums(raw_nums: list[str], summary: str) -> list[str]:
    out: list[str] = []
    for n in raw_nums or []:
        s = str(n or "").strip()
        if not s or len(s) > 16 or _BARE_PCT_RE.match(s) or _YEAR_NUM_RE.match(s):
            continue
        if s in summary:
            continue
        out.append(s)
        if len(out) >= 1:
            break
    return out


def _is_policy_item(ev: L0Event, fact: L1Fact) -> bool:
    sid = ev.source.lower()
    if is_official_policy_source(sid) or sid == "rss:gnews_cn_ministries_extra":
        return True
    if fact.event_type == "policy_macro" and fact.confirmation_level == "official":
        return True
    if fact.event_type == "policy_macro" and _CN_MINISTRY_TEXT_RE.search(f"{fact.fact_summary} {ev.title}"):
        return True
    return False


def _collect_news_items(
    pairs: list[tuple[L0Event, L1Fact | None]],
    *,
    as_of_utc8: datetime,
    max_items: int = 380,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build clean deduplicated chronological news & national policy items (continuous, zero midnight cutoff)."""
    candidates: list[tuple[str, int, L0Event, L1Fact, bool, str]] = []
    seen_ids: set[str] = set()
    max_age_general_h = 168.0  # 7 days continuous wire stream
    max_age_policy_h = 336.0   # 14 days continuous ministry policy retention

    for ev, fact in pairs:
        if fact is None or fact.is_noise:
            continue
        if ev.event_id in seen_ids:
            continue
        seen_ids.add(ev.event_id)
        if fact.model_version == STRUCT_MODEL_VERSION:
            if fact_kind_from_url(ev.url) in _SKIP_STRUCT_KINDS:
                continue
        # Exclude routine single-company filing noise from the Policy & News wire
        if ev.source.startswith("cninfo:") and fact.impact_scope == "company" and not fact.is_unexpected:
            continue

        cap_dt = parse_iso_utc8(ev.captured_at)
        age_h = (as_of_utc8 - cap_dt).total_seconds() / 3600.0
        is_pol = _is_policy_item(ev, fact)
        if age_h < -0.5:
            continue
        if age_h > (max_age_policy_h if is_pol else max_age_general_h):
            continue

        # Respect publish lag (168h for official policies, 48h for wires)
        pub_dt = parse_iso_utc8(ev.published_at)
        lag_h = (cap_dt - pub_dt).total_seconds() / 3600.0
        if lag_h > (168.0 if is_pol else 48.0):
            continue

        summary = re.sub(r"\s+", " ", (fact.fact_summary or ev.title).strip())
        if len(summary) < 8:
            continue
        blob = f"{summary} {ev.title} {ev.snippet}"
        if (
            is_non_financial_local_incident(blob)
            or is_non_market_entertainment_noise(blob)
            or is_routine_it_patch_or_recovery(blob)
        ):
            continue

        # Keep clean high-signal wire items (all policy items + macro/industry/unexpected wires)
        if not is_pol and fact.impact_scope == "company" and not fact.is_unexpected:
            continue

        ministry = _infer_ministry_group(ev.source, f"{ev.title} {summary}") if is_pol else ""
        tier = classify_source_tier(ev.source)
        tier_prio = 0 if tier == TIER1_OFFICIAL else (1 if tier == "tier2_wire" else 2)
        candidates.append((cap_dt.isoformat(), tier_prio, ev, fact, is_pol, ministry))

    # Newest first; prefer higher authority when timestamps tie
    candidates.sort(key=lambda x: (x[0], -x[1]), reverse=True)

    # Fast lightweight dedupe by normalized prefix + selective bigram overlap within recent 120 items
    deduped: list[dict[str, Any]] = []
    seen_prefix: dict[str, int] = {}
    recent_grams: list[tuple[int, set[str]]] = []
    policy_cap = max(80, min(180, max_items // 2))
    wire_cap = max(80, max_items - policy_cap)
    pol_kept = 0
    wire_kept = 0

    for _cap_iso, _tp, ev, fact, is_pol, ministry in candidates:
        if is_pol and pol_kept >= policy_cap:
            continue
        if not is_pol and wire_kept >= wire_cap:
            continue
        summary = re.sub(r"\s+", " ", (fact.fact_summary or ev.title).strip())[:105]
        clean = _SIM_CLEAN_RE.sub("", summary.lower())
        pref = clean[:22]
        if pref and pref in seen_prefix:
            deduped[seen_prefix[pref]]["cnt"] += 1
            if is_pol and not deduped[seen_prefix[pref]]["is_policy"]:
                deduped[seen_prefix[pref]]["is_policy"] = True
                if ministry and not deduped[seen_prefix[pref]]["ministry"]:
                    deduped[seen_prefix[pref]]["ministry"] = ministry
            continue
        grams = {clean[i : i + 2] for i in range(max(0, len(clean) - 1))} if len(clean) >= 8 else set()
        dup_idx: int | None = None
        if len(grams) >= 6:
            for prev_idx, prev_g in recent_grams[-120:]:
                inter = len(grams & prev_g)
                if inter >= 5 and (inter / max(1, min(len(grams), len(prev_g)))) >= 0.45:
                    dup_idx = prev_idx
                    break
        if dup_idx is not None:
            deduped[dup_idx]["cnt"] += 1
            if is_pol and not deduped[dup_idx]["is_policy"]:
                deduped[dup_idx]["is_policy"] = True
                if ministry and not deduped[dup_idx]["ministry"]:
                    deduped[dup_idx]["ministry"] = ministry
            continue

        cap_dt = parse_iso_utc8(ev.captured_at)
        tier = classify_source_tier(ev.source)
        mkt = "global" if (fact.origin_market in ("US_tech", "Global_macro") and not ev.source.startswith("gov_cn:")) else "cn"
        secs = [s for s in fact.sectors if s and s != "宏观与全市场"][:1]
        if not secs and is_pol:
            secs = ["宏观政策"]

        idx_new = len(deduped)
        if pref:
            seen_prefix[pref] = idx_new
        if grams:
            recent_grams.append((idx_new, grams))

        deduped.append(
            {
                "id": ev.event_id,
                "s": summary,
                "u": ev.url,
                "ts": cap_dt.strftime("%m-%d %H:%M"),
                "day": cap_dt.strftime("%Y-%m-%d"),
                "pol": fact.fact_polarity or "neutral",
                "unexp": bool(fact.is_unexpected),
                "is_policy": bool(is_pol),
                "ministry": ministry,
                "tier": tier,
                "src_lbl": human_source_label(ev.source),
                "mkt": mkt,
                "secs": secs,
                "nums": _clean_nums(fact.key_numbers, summary),
                "cnt": 1,
            }
        )
        if is_pol:
            pol_kept += 1
        else:
            wire_kept += 1
        if pol_kept >= policy_cap and wire_kept >= wire_cap:
            break

    policy_counts = Counter(it["ministry"] for it in deduped if it["is_policy"] and it["ministry"])
    ministries = [
        {"name": name, "count": cnt}
        for name, cnt in sorted(policy_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return deduped, ministries


def build_homepage_news_preview(
    pairs: list[tuple[L0Event, L1Fact | None]],
    *,
    as_of_utc8: datetime | None = None,
    max_policy: int = 5,
    max_wire: int = 5,
) -> dict[str, Any]:
    """Return a compact, scannable policy + breaking news preview for the homepage (`index.html`)."""
    clock = as_of_utc8 or now_utc8()
    items, ministries = _collect_news_items(pairs, as_of_utc8=clock, max_items=240)
    policy_all = [it for it in items if it["is_policy"]]
    # Prefer Chinese national ministries first on homepage policy column
    policy_sorted = sorted(
        policy_all,
        key=lambda it: (
            1 if it["mkt"] == "cn" else 0,
            1 if it["tier"] == TIER1_OFFICIAL else 0,
            it["day"],
            it["ts"],
        ),
        reverse=True,
    )
    wire_all = [it for it in items if not it["is_policy"]]
    wire_sorted = sorted(
        wire_all,
        key=lambda it: (
            it["day"],
            1 if it["unexp"] else 0,
            min(3, int(it["cnt"])),
            it["ts"],
        ),
        reverse=True,
    )
    return {
        "policy": policy_sorted[:max_policy],
        "wire": wire_sorted[:max_wire],
        "policy_total": len(policy_all),
        "wire_total": len(wire_all),
        "ministries_count": len(ministries),
    }


def build_news_page(
    store: JsonlArchiveStore,
    *,
    sector_map: SectorMap | None = None,
    precomputed_pairs: list[tuple[L0Event, L1Fact | None]] | None = None,
    lookback_days: int = 14,
) -> dict[str, Any]:
    """Build standalone zero-CDN `views/news.html` and `docs/news.html` Policy & News Center."""
    _ = sector_map
    store = ReadOnlyCachedStore.wrap(store)
    dates = store.list_dates("l0")
    latest_date = dates[-1] if dates else now_utc8().strftime("%Y-%m-%d")
    live_now = now_utc8()

    if precomputed_pairs is not None:
        pairs = precomputed_pairs
    else:
        earliest = (datetime.strptime(latest_date, "%Y-%m-%d").date() - timedelta(days=lookback_days)).isoformat()
        l0_list = list(store.iter_l0(date_from=earliest, date_to=latest_date))
        l1_map = {f.event_id: f for f in store.iter_l1(date_from=earliest, date_to=latest_date)}
        pairs = [(ev, l1_map.get(ev.event_id)) for ev in l0_list]

    latest_cap = live_now
    for ev, _ in pairs:
        dt = parse_iso_utc8(ev.captured_at)
        if dt > latest_cap and dt.strftime("%Y-%m-%d") == latest_date:
            latest_cap = dt
    if latest_date != live_now.strftime("%Y-%m-%d"):
        latest_cap = parse_iso_utc8(f"{latest_date}T23:59:59+08:00")

    items, ministries = _collect_news_items(pairs, as_of_utc8=latest_cap, max_items=380)
    cal = parse_upcoming_calendar_entries(pairs, max_items=12)

    payload = {
        "schema_version": "news-v1",
        "date": latest_date,
        "generated_at": now_utc8_iso(),
        "items": items,
        "ministries": ministries,
        "calendar": cal.get("items") or [],
    }
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html_out = _NEWS_TEMPLATE.replace("__NEWS_PAGE_DATA__", blob)
    store.guard.assert_clean(html_out, context="news_page_html")

    views_path = store.data_dir / "views" / "news.html"
    docs_path = store.data_dir / "docs" / "news.html"
    for p in (views_path, docs_path):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(html_out, encoding="utf-8")

    return {
        "date": latest_date,
        "items_count": len(items),
        "policy_count": sum(1 for x in items if x["is_policy"]),
        "ministries_count": len(ministries),
        "views_news": str(views_path),
        "pages_news": str(docs_path),
    }
