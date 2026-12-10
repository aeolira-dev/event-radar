"""Zero-LLM Everyday Product Price & Reverse-Traceable Micro Supply-Chain Pages Generator.

Discovers declarative product specs under `rules/products/*.toml` and derives:
- Overview cards metadata for the top section of `docs/prices.html` (showing ONLY
  product total name + reference price range + sub-item preview tags, keeping the wall clean)
- Standalone interactive three-layer product detail pages (`views/prices/<id>.html` &
  `docs/prices/<id>.html`) with:
  1) Level-2 classification navigation (by vendor / brand / cut — e.g. DeepSeek / OpenAI / Google,
     Apple / Huawei / Xiaomi, Brisket / Shank / Ribeye / Fatty Beef)
  2) Honest reference price tiers, visual cost breakdown bars, official pricing history milestones,
     and live upstream raw-material trend anchor chart (strictly zero fabricated daily curves)
  3) Interactive reverse-traceable micro supply-chain graph unique to EACH brand/cut, allowing
     ordinary readers to trace step-by-step from retail price all the way back to upstream raw
     material price pages and macro industry chain encyclopedias.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from event_radar.config import load_toml, project_root
from event_radar.models import L0Event, L1Fact, now_utc8_iso
from event_radar.product_prices import (
    compute_staleness_status,
    extract_moa_agri_wholesale_from_archive,
    load_product_prices_snapshot,
)
from event_radar.provenance import (
    classify_source_tier,
    compute_publish_lag_minutes,
    extract_origin_publisher,
    is_non_financial_local_incident,
    source_tier_label,
    source_tier_rank,
)
from event_radar.sessions import publish_lag_hours
from event_radar.storage import JsonlArchiveStore

_ASCII_SHORT_RE = re.compile(r"^[a-z0-9_+.-]{1,5}$")
_SHINGLE_CLEAN_RE = re.compile(r"[^\w\u4e00-\u9fff]+", re.UNICODE)
_CONF_ORDER = {"official": 0, "media_reported": 1, "rumor_or_commentary": 2}
_PRICE_ALERT_RE = re.compile(
    r"(?:涨价|降价|调价|上调|下调|起售|定价|报价|克价|油价|均价|新低|新高|发布|开售|破万|补贴|token|pricing)",
    re.IGNORECASE,
)


def discover_product_rule_files(products_dir: Path | None = None) -> list[Path]:
    """Return all declarative product TOML files under `rules/products/` sorted by order then id."""
    root = products_dir or (project_root() / "rules" / "products")
    if not root.is_dir():
        return []
    files = sorted(root.glob("*.toml"))
    ranked: list[tuple[int, str, Path]] = []
    for p in files:
        try:
            cfg = load_toml(p)
            order = int(cfg.get("order", 99))
            pid = str(cfg.get("id", p.stem))
        except Exception:
            order = 99
            pid = p.stem
        ranked.append((order, pid, p))
    ranked.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in ranked]


def load_product_rules(path: Path) -> dict[str, Any]:
    return load_toml(path)


def _compile_kw_patterns(keywords: list[str]) -> list[re.Pattern[str]]:
    out: list[re.Pattern[str]] = []
    for raw in keywords:
        kw = str(raw).strip().lower()
        if not kw:
            continue
        esc = re.escape(kw)
        if _ASCII_SHORT_RE.match(kw):
            out.append(re.compile(rf"(?<![a-z0-9]){esc}(?![a-z0-9])", re.IGNORECASE))
        else:
            out.append(re.compile(esc, re.IGNORECASE))
    return out


def _shingles(text: str) -> set[str]:
    cleaned = _SHINGLE_CLEAN_RE.sub("", text.lower())
    if not cleaned:
        return set()
    if len(cleaned) <= 3:
        return {cleaned}
    return {cleaned[i : i + 3] for i in range(len(cleaned) - 2)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return (inter / float(len(a | b))) if inter else 0.0


def _match_events_for_keywords(
    pairs: list[tuple[L0Event, L1Fact]],
    keywords: list[str],
    exclude_keywords: list[str],
    max_events: int = 30,
) -> list[dict[str, Any]]:
    inc_pats = _compile_kw_patterns(keywords)
    exc_pats = _compile_kw_patterns(exclude_keywords)
    if not inc_pats:
        return []

    raw_matched: list[dict[str, Any]] = []
    for ev, fact in pairs:
        if fact.is_noise:
            continue
        lag_h = publish_lag_hours(ev)
        if lag_h > 72.0:
            continue
        summary = (fact.fact_summary or ev.title or "").strip()
        if not summary:
            continue
        if is_non_financial_local_incident(f"{ev.title} {summary}"):
            continue
        blob = f"{ev.title} {summary} {ev.snippet} {' '.join(fact.tags)} {' '.join(fact.entities)}"
        if exc_pats and any(p.search(blob) for p in exc_pats):
            continue
        if not any(p.search(blob) for p in inc_pats):
            continue

        tier = classify_source_tier(ev.source)
        origin = extract_origin_publisher(ev.source, ev.title)
        lag_min = compute_publish_lag_minutes(ev.published_at, ev.captured_at)
        raw_matched.append(
            {
                "event_id": ev.event_id,
                "date": ev.date_shard(),
                "captured_at": ev.captured_at,
                "published_at": ev.published_at,
                "publish_lag_min": lag_min,
                "source": ev.source,
                "source_tier": tier,
                "source_tier_label": source_tier_label(tier),
                "origin_publisher": origin,
                "url": ev.url,
                "summary": summary,
                "polarity": fact.fact_polarity,
                "confirmation": fact.confirmation_level,
                "is_unexpected": bool(fact.is_unexpected),
                "key_numbers": list(fact.key_numbers[:3]),
                "_shingles": _shingles(summary),
            }
        )

    raw_matched.sort(
        key=lambda e: (
            e["captured_at"],
            source_tier_rank(e["source_tier"]),
            _CONF_ORDER.get(e["confirmation"], 1),
        )
    )
    clusters: list[dict[str, Any]] = []
    for item in raw_matched:
        placed = False
        for cl in clusters:
            if _jaccard(item["_shingles"], cl["_shingles"]) >= 0.45:
                cl["dup_count"] += 1
                if item["published_at"] and (not cl["published_at"] or item["published_at"] < cl["published_at"]):
                    cl["published_at"] = item["published_at"]
                if item["captured_at"] < cl["captured_at"]:
                    cl["captured_at"] = item["captured_at"]
                new_rank = (
                    source_tier_rank(item["source_tier"]),
                    _CONF_ORDER.get(item["confirmation"], 1),
                    0 if item["is_unexpected"] else 1,
                )
                cur_rank = (
                    source_tier_rank(cl["source_tier"]),
                    _CONF_ORDER.get(cl["confirmation"], 1),
                    0 if cl["is_unexpected"] else 1,
                )
                if new_rank < cur_rank:
                    for field in ("source", "source_tier", "source_tier_label", "origin_publisher", "url", "summary", "confirmation"):
                        cl[field] = item[field]
                placed = True
                break
        if not placed:
            cl_copy = dict(item)
            cl_copy["dup_count"] = 1
            clusters.append(cl_copy)

    for cl in clusters:
        cl.pop("_shingles", None)
        cl["publish_lag_min"] = compute_publish_lag_minutes(cl["published_at"], cl["captured_at"])

    clusters.sort(
        key=lambda e: (
            e["captured_at"],
            -source_tier_rank(e["source_tier"]),
            1 if e["is_unexpected"] else 0,
        ),
        reverse=True,
    )
    return clusters[:max_events]


def _round_px(val: float) -> float:
    decimals = 4 if val < 10 else (2 if val < 10000 else 1)
    return round(val, decimals)


def _summarize_upstream_anchor(
    quote_key: str,
    quotes_map: dict[str, dict[str, Any]],
    history_map: dict[str, list[dict[str, Any]]],
    raw_items_by_qkey: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    if not quote_key:
        return None
    q = quotes_map.get(quote_key)
    bars = history_map.get(quote_key, [])
    raw_meta = raw_items_by_qkey.get(quote_key, {})
    cur_price = None
    change_pct = None
    as_of = ""
    if isinstance(q, dict) and q.get("price") is not None:
        try:
            cur_price = _round_px(float(q["price"]))
        except (TypeError, ValueError):
            cur_price = None
        if q.get("change_pct") is not None:
            try:
                change_pct = round(float(q["change_pct"]), 2)
            except (TypeError, ValueError):
                change_pct = None
        as_of = str(q.get("as_of") or "")
    if cur_price is None and bars:
        cur_price = _round_px(float(bars[-1]["c"]))

    sliced = bars[-90:] if len(bars) > 90 else bars
    lo = min((float(b["l"]) for b in sliced), default=None)
    hi = max((float(b["h"]) for b in sliced), default=None)
    pct = None
    if lo is not None and hi is not None and cur_price is not None:
        lo = min(lo, cur_price)
        hi = max(hi, cur_price)
        pct = 50.0 if hi <= lo else round(max(0.0, min(100.0, (cur_price - lo) / (hi - lo) * 100.0)), 1)

    return {
        "quote_key": quote_key,
        "item_id": str(raw_meta.get("id") or ""),
        "name": str(raw_meta.get("name") or (q.get("label") if isinstance(q, dict) else quote_key) or quote_key),
        "unit": str(raw_meta.get("unit") or (q.get("unit") if isinstance(q, dict) else "") or ""),
        "price": cur_price,
        "change_pct": change_pct,
        "as_of": as_of,
        "low_90d": _round_px(lo) if lo is not None else None,
        "high_90d": _round_px(hi) if hi is not None else None,
        "percentile_90d": pct,
        "bars": sliced[-90:],
    }


def collect_products_dataset(
    pairs: list[tuple[L0Event, L1Fact]],
    quotes_map: dict[str, dict[str, Any]],
    history_map: dict[str, list[dict[str, Any]]],
    raw_items_by_qkey: dict[str, dict[str, Any]] | None = None,
    products_dir: Path | None = None,
    store: JsonlArchiveStore | None = None,
    product_prices_snapshot: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Load declarative product TOMLs and merge live synced prices, L0 MOA bulletins & PIT news."""
    raw_lookup = raw_items_by_qkey or {}
    rule_files = discover_product_rule_files(products_dir)

    snap = product_prices_snapshot
    if snap is None and store is not None:
        snap = load_product_prices_snapshot(store)
    live_products_map: dict[str, Any] = dict((snap or {}).get("products") or {})

    # Always derive live MOA pork/beef wholesale averages directly from local L0 archive (zero network!)
    if store is not None:
        lh_q = quotes_map.get("LH_FUT") if isinstance(quotes_map, dict) else None
        lh_px = float(lh_q["price"]) if isinstance(lh_q, dict) and lh_q.get("price") is not None else None
        moa_live = extract_moa_agri_wholesale_from_archive(store, lh_fut_price=lh_px)
        for mpid, mdata in moa_live.items():
            prev = live_products_map.get(mpid)
            if not isinstance(prev, dict) or str(mdata.get("data_date", "")) >= str(prev.get("data_date", "")):
                live_products_map[mpid] = mdata

    products: list[dict[str, Any]] = []

    for pfile in rule_files:
        cfg = load_product_rules(pfile)
        pid = str(cfg.get("id") or pfile.stem)
        verified_at = str(cfg.get("data_verified_at") or "")
        max_stale_days = int(cfg.get("max_stale_days") or 30)
        official_source_url = str(cfg.get("official_source_url") or "")
        live_p = live_products_map.get(pid) if isinstance(live_products_map.get(pid), dict) else {}
        live_variants_map = live_p.get("variants") if isinstance(live_p.get("variants"), dict) else {}

        variants_out: list[dict[str, Any]] = []
        product_events_seen: set[str] = set()
        product_events: list[dict[str, Any]] = []

        for raw_v in cfg.get("variants", []):
            vid = str(raw_v["id"])
            v_kws = [str(k) for k in raw_v.get("keywords", [])]
            v_exc = [str(k) for k in raw_v.get("exclude_keywords", [])]
            v_events = _match_events_for_keywords(pairs, v_kws, v_exc, max_events=28)

            for ev in v_events:
                if ev["event_id"] not in product_events_seen:
                    product_events_seen.add(ev["event_id"])
                    product_events.append(ev)

            price_alerts = [
                {
                    "summary": ev["summary"],
                    "captured_at": ev["captured_at"],
                    "url": ev["url"],
                    "source_tier_label": ev["source_tier_label"],
                }
                for ev in v_events
                if _PRICE_ALERT_RE.search(ev["summary"])
            ][:2]

            # Build micro supply-chain nodes & match node-level live events
            nodes_out: list[dict[str, Any]] = []
            for raw_n in raw_v.get("supply_chain", []):
                n_kws = [str(k) for k in raw_n.get("keywords", [])]
                n_events = _match_events_for_keywords(pairs, n_kws, v_exc, max_events=8) if n_kws else []
                link_pid = str(raw_n.get("link_price_id") or "")
                link_cid = str(raw_n.get("link_chain_id") or "")
                node_quote = None
                if link_pid:
                    for qk, rmeta in raw_lookup.items():
                        if str(rmeta.get("id")) == link_pid:
                            q = quotes_map.get(qk)
                            if isinstance(q, dict) and q.get("price") is not None:
                                node_quote = {
                                    "price": q.get("price"),
                                    "change_pct": q.get("change_pct"),
                                    "unit": str(rmeta.get("unit") or q.get("unit") or ""),
                                    "label": str(rmeta.get("short_name") or rmeta.get("name") or qk),
                                }
                            break

                nodes_out.append(
                    {
                        "id": str(raw_n["id"]),
                        "stage": int(raw_n.get("stage", 0)),
                        "stage_label": str(raw_n.get("stage_label", "")),
                        "name": str(raw_n.get("name", raw_n["id"])),
                        "short_name": str(raw_n.get("short_name", raw_n.get("name", raw_n["id"]))),
                        "icon": str(raw_n.get("icon", "🔹")),
                        "cost_share": str(raw_n.get("cost_share", "")),
                        "role": str(raw_n.get("role", "")),
                        "key_players": [str(x) for x in raw_n.get("key_players", [])],
                        "upstream_ids": [str(x) for x in raw_n.get("upstream_ids", [])],
                        "link_price_id": link_pid,
                        "link_chain_id": link_cid,
                        "live_quote": node_quote,
                        "events": n_events[:5],
                        "events_count": len(n_events),
                    }
                )

            up_qkey = str(raw_v.get("upstream_quote_key") or "")
            up_anchor = _summarize_upstream_anchor(up_qkey, quotes_map, history_map, raw_lookup)

            # Merge real-time variant override when available
            live_v = live_variants_map.get(vid) if isinstance(live_variants_map.get(vid), dict) else {}
            v_is_live = bool(live_v.get("is_live"))
            v_price_range = str(live_v.get("price_range") or raw_v.get("price_range", ""))
            v_price_min = float(live_v["price_min"]) if live_v.get("price_min") is not None else float(raw_v.get("price_min", 0.0))
            v_price_max = float(live_v["price_max"]) if live_v.get("price_max") is not None else float(raw_v.get("price_max", 0.0))
            v_typical = float(live_v["typical_price"]) if live_v.get("typical_price") is not None else float(raw_v.get("typical_price", 0.0))
            v_tiers = [dict(t) for t in (live_v.get("tiers") or raw_v.get("tiers", []))]
            v_live_source = str(live_v.get("source_name") or "")
            v_live_url = str(live_v.get("source_url") or official_source_url)
            v_live_at = str(live_v.get("fetched_at") or "")
            v_live_date = str(live_v.get("data_date") or "")
            v_freshness = compute_staleness_status(
                verified_at=verified_at,
                max_stale_days=max_stale_days,
                is_live=v_is_live,
                live_date=v_live_date or (str(live_p.get("data_date") or "") if live_p.get("is_live") else ""),
            )

            variants_out.append(
                {
                    "id": vid,
                    "name": str(raw_v.get("name", vid)),
                    "short_name": str(raw_v.get("short_name", raw_v.get("name", vid))),
                    "badge": str(raw_v.get("badge", "")),
                    "icon": str(raw_v.get("icon", cfg.get("icon", "🏷️"))),
                    "accent": str(raw_v.get("accent", cfg.get("accent", "#c95628"))),
                    "price_range": v_price_range,
                    "price_min": v_price_min,
                    "price_max": v_price_max,
                    "typical_price": v_typical,
                    "unit": str(raw_v.get("unit", "")),
                    "tagline": str(raw_v.get("tagline", "")),
                    "summary": str(raw_v.get("summary", "")),
                    "why_this_price": str(raw_v.get("why_this_price", "")),
                    "upstream_quote_key": up_qkey,
                    "upstream_quote_note": str(raw_v.get("upstream_quote_note", "")),
                    "upstream_anchor": up_anchor,
                    "tiers": v_tiers,
                    "cost_parts": [dict(cp) for cp in raw_v.get("cost_parts", [])],
                    "price_history": [dict(ph) for ph in raw_v.get("price_history", [])],
                    "supply_chain": nodes_out,
                    "events": v_events,
                    "events_count": len(v_events),
                    "price_alerts": price_alerts,
                    "is_live": v_is_live,
                    "live_source_name": v_live_source,
                    "live_source_url": v_live_url,
                    "live_fetched_at": v_live_at,
                    "live_data_date": v_live_date,
                    "freshness": v_freshness,
                }
            )

        product_events.sort(key=lambda e: e["captured_at"], reverse=True)
        upstream_live: list[dict[str, Any]] = []
        for uqk in cfg.get("upstream_quote_keys", []):
            anc = _summarize_upstream_anchor(str(uqk), quotes_map, history_map, raw_lookup)
            if anc is not None:
                upstream_live.append(
                    {
                        "quote_key": anc["quote_key"],
                        "item_id": anc["item_id"],
                        "name": anc["name"],
                        "unit": anc["unit"],
                        "price": anc["price"],
                        "change_pct": anc["change_pct"],
                    }
                )

        p_is_live = bool(live_p.get("is_live")) or any(v["is_live"] for v in variants_out)
        p_live_date = str(live_p.get("data_date") or "")
        p_live_at = str(live_p.get("fetched_at") or "")
        p_live_source = str(live_p.get("source_name") or "")
        p_live_url = str(live_p.get("source_url") or official_source_url)
        p_price_range = str(live_p.get("product_price_range") or cfg.get("price_range_label", ""))
        p_headline_badges = [str(b) for b in (live_p.get("headline_badges") or [])]
        p_freshness = compute_staleness_status(
            verified_at=verified_at,
            max_stale_days=max_stale_days,
            is_live=p_is_live,
            live_date=p_live_date,
        )

        products.append(
            {
                "id": pid,
                "name": str(cfg.get("name", pid)),
                "short_name": str(cfg.get("short_name", cfg.get("name", pid))),
                "icon": str(cfg.get("icon", "🏷️")),
                "category_id": str(cfg.get("category_id", "daily_life")),
                "category": str(cfg.get("category", "生活日常")),
                "order": int(cfg.get("order", 99)),
                "accent": str(cfg.get("accent", "#c95628")),
                "data_verified_at": verified_at,
                "max_stale_days": max_stale_days,
                "official_source_url": official_source_url,
                "price_range_label": p_price_range,
                "sub_price_note": str(cfg.get("sub_price_note", "")),
                "unit_label": str(cfg.get("unit_label", "")),
                "variant_dimension": str(cfg.get("variant_dimension", "按品牌/品类")),
                "tagline": str(cfg.get("tagline", "")),
                "overview_summary": str(cfg.get("overview_summary", "")),
                "honesty_note": str(cfg.get("honesty_note", "")),
                "search_keywords": [str(x) for x in cfg.get("search_keywords", [])],
                "linked_macro_nodes": [str(x) for x in cfg.get("linked_macro_nodes", [])],
                "linked_chains": [str(x) for x in cfg.get("linked_chains", [])],
                "upstream_live": upstream_live,
                "is_live": p_is_live,
                "live_source_name": p_live_source,
                "live_source_url": p_live_url,
                "live_fetched_at": p_live_at,
                "live_data_date": p_live_date,
                "live_headline_badges": p_headline_badges,
                "freshness": p_freshness,
                "variants": variants_out,
                "events": product_events[:36],
                "events_count": len(product_events),
                "latest_event": product_events[0] if product_events else None,
            }
        )

    return products


def build_product_catalog_meta(products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return lightweight metadata cards for the Price Wall overview & Macro Star-Map cross-links."""
    out: list[dict[str, Any]] = []
    for p in products:
        out.append(
            {
                "id": p["id"],
                "name": p["name"],
                "short_name": p["short_name"],
                "icon": p["icon"],
                "category_id": p["category_id"],
                "category": p["category"],
                "order": p["order"],
                "accent": p["accent"],
                "price_range_label": p["price_range_label"],
                "sub_price_note": p["sub_price_note"],
                "unit_label": p["unit_label"],
                "variant_dimension": p["variant_dimension"],
                "tagline": p["tagline"],
                "search_keywords": p["search_keywords"],
                "linked_macro_nodes": p["linked_macro_nodes"],
                "upstream_live": p["upstream_live"][:3],
                "is_live": bool(p.get("is_live")),
                "live_source_name": p.get("live_source_name", ""),
                "live_data_date": p.get("live_data_date", ""),
                "live_headline_badges": (p.get("live_headline_badges") or [])[:3],
                "freshness": p.get("freshness") or {},
                "variants_preview": [
                    {
                        "id": v["id"],
                        "short_name": v["short_name"],
                        "icon": v["icon"],
                        "price_range": v["price_range"],
                    }
                    for v in p["variants"]
                ],
                "events_count": p["events_count"],
                "latest_event": (
                    {
                        "summary": p["latest_event"]["summary"],
                        "captured_at": p["latest_event"]["captured_at"],
                        "polarity": p["latest_event"]["polarity"],
                    }
                    if p.get("latest_event")
                    else None
                ),
                "page_href": f"./prices/{p['id']}.html",
            }
        )
    return out


_PRODUCT_DETAIL_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>__PAGE_TITLE__</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><text y='24' font-size='24'>__PAGE_ICON__</text></svg>" />
  <style>
    :root, :root[data-theme="light"] {
      --bg: #f6f4ef;
      --paper: #efeae1;
      --card: #ffffff;
      --border: rgba(28, 25, 20, 0.09);
      --border-strong: rgba(28, 25, 20, 0.17);
      --text: #1c1914;
      --text-2: #575249;
      --muted: #8a8377;
      --accent: #c95628;
      --accent-soft: rgba(201, 86, 40, 0.11);
      --accent-2: #1d5b96;
      --blue-soft: rgba(29, 91, 150, 0.11);
      --bull: #15803d;
      --bull-soft: rgba(21, 128, 61, 0.11);
      --bear: #c2392d;
      --bear-soft: rgba(194, 57, 45, 0.11);
      --warn: #b4690e;
      --warn-soft: rgba(180, 105, 14, 0.12);
      --shadow-sm: 0 2px 8px rgba(28, 25, 20, 0.045);
      --shadow-md: 0 14px 32px rgba(28, 25, 20, 0.09);
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      --sans: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Segoe UI", "Microsoft YaHei", sans-serif;
    }
    :root[data-theme="dark"] {
      --bg: #121417;
      --paper: #191d22;
      --card: #1f242b;
      --border: rgba(244, 240, 232, 0.09);
      --border-strong: rgba(244, 240, 232, 0.19);
      --text: #f1ede6;
      --text-2: #b9b2a7;
      --muted: #827c72;
      --accent: #e0764a;
      --accent-soft: rgba(224, 118, 74, 0.16);
      --accent-2: #62a5e8;
      --blue-soft: rgba(98, 165, 232, 0.15);
      --bull: #34d399;
      --bull-soft: rgba(52, 211, 153, 0.16);
      --bear: #f87171;
      --bear-soft: rgba(248, 113, 113, 0.16);
      --warn: #fbbf24;
      --warn-soft: rgba(251, 191, 36, 0.16);
      --shadow-sm: 0 2px 10px rgba(0, 0, 0, 0.28);
      --shadow-md: 0 18px 40px rgba(0, 0, 0, 0.48);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; background: var(--bg); color: var(--text);
      font-family: var(--sans); font-size: 14px; line-height: 1.55;
      -webkit-font-smoothing: antialiased; padding-bottom: 56px;
    }
    .page { max-width: 1320px; margin: 0 auto; padding: 14px 18px 0; display: flex; flex-direction: column; gap: 15px; }
    .mono { font-family: var(--mono); font-variant-numeric: tabular-nums; }
    .muted { color: var(--muted); }
    .row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
    .grp { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }

    /* Topbar */
    .topbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 2px; }
    .brand { display: flex; align-items: center; gap: 9px; font-weight: 700; font-size: 15px; }
    .brand-mark {
      width: 28px; height: 28px; border-radius: 9px; background: var(--card);
      border: 1px solid var(--border); box-shadow: var(--shadow-sm);
      display: inline-flex; align-items: center; justify-content: center; font-size: 15px;
    }
    .nav-btn {
      display: inline-flex; align-items: center; gap: 6px; padding: 6px 13px; border-radius: 999px;
      border: 1px solid var(--border); background: var(--card); color: var(--text-2);
      font-size: 12.5px; font-weight: 600; text-decoration: none; cursor: pointer;
      box-shadow: var(--shadow-sm); transition: all 0.14s ease;
    }
    .nav-btn:hover { border-color: var(--border-strong); color: var(--text); transform: translateY(-1px); }
    .nav-btn.primary { background: var(--text); color: var(--bg); border-color: var(--text); }
    .nav-btn.accent { background: var(--accent); color: #fff; border-color: var(--accent); }
    .badge {
      display: inline-flex; align-items: center; gap: 4px; padding: 3px 9px; border-radius: 999px;
      font-size: 11.5px; font-weight: 700; background: var(--paper); color: var(--text-2);
    }
    .badge.warm { background: var(--accent-soft); color: var(--accent); }
    .badge.info { background: var(--blue-soft); color: var(--accent-2); }
    .badge.bull { background: var(--bull-soft); color: var(--bull); }
    .badge.bear { background: var(--bear-soft); color: var(--bear); }
    .badge.t1 { background: var(--blue-soft); color: var(--accent-2); }
    .badge.t2 { background: var(--bull-soft); color: var(--bull); }
    .badge.t3 { background: transparent; color: var(--muted); border: 1px dashed var(--border-strong); }

    /* Hero */
    .card {
      background: var(--card); border: 1px solid var(--border); border-radius: 18px;
      padding: 18px 20px; box-shadow: var(--shadow-sm);
    }
    .hero-card { position: relative; overflow: hidden; display: flex; flex-direction: column; gap: 12px; }
    .hero-card::before {
      content: ""; position: absolute; top: 0; left: 0; right: 0; height: 4px;
      background: var(--prod-accent, var(--accent));
    }
    .hero-title-row { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 14px; }
    .hero-left { display: flex; align-items: flex-start; gap: 13px; max-width: 780px; }
    .hero-icon {
      width: 52px; height: 52px; border-radius: 16px; flex-shrink: 0;
      background: var(--paper); border: 1px solid var(--border);
      display: inline-flex; align-items: center; justify-content: center; font-size: 27px;
    }
    .hero-left h1 { margin: 0; font-size: clamp(21px, 2.5vw, 28px); font-weight: 800; letter-spacing: -0.02em; line-height: 1.25; }
    .hero-tagline { font-size: 13.5px; color: var(--text-2); margin-top: 4px; }
    .hero-range-box {
      background: var(--paper); border: 1px solid var(--border); border-radius: 14px;
      padding: 10px 15px; text-align: right; min-width: 220px;
    }
    .hero-range-val { font-size: 20px; font-weight: 800; color: var(--prod-accent, var(--accent)); line-height: 1.25; }
    .honesty-strip {
      background: var(--paper); border-left: 3px solid var(--warn); border-radius: 10px;
      padding: 8px 12px; font-size: 12px; color: var(--text-2); line-height: 1.5;
    }

    /* Sticky Variant Switcher (Level-2 Classification Nav) */
    .vnav-bar {
      position: sticky; top: 8px; z-index: 20;
      background: var(--card); border: 1px solid var(--border-strong); border-radius: 16px;
      padding: 10px 14px; box-shadow: var(--shadow-md);
      display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
    }
    .vnav-label { font-size: 12px; font-weight: 700; color: var(--muted); padding-right: 4px; }
    .vtab {
      display: inline-flex; align-items: center; gap: 6px; padding: 7px 14px; border-radius: 999px;
      border: 1px solid var(--border); background: var(--paper); color: var(--text-2);
      font-size: 13px; font-weight: 700; cursor: pointer; transition: all 0.14s ease;
    }
    .vtab:hover { border-color: var(--accent); color: var(--text); }
    .vtab.active { background: var(--text); color: var(--bg); border-color: var(--text); }

    /* Overview Compare Mode */
    .cmp-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(310px, 1fr)); gap: 14px; }
    .cmp-card {
      background: var(--card); border: 1px solid var(--border); border-radius: 16px;
      padding: 16px; box-shadow: var(--shadow-sm); cursor: pointer;
      display: flex; flex-direction: column; gap: 10px; position: relative; overflow: hidden;
      transition: transform 0.15s ease, border-color 0.15s ease, box-shadow 0.15s ease;
    }
    .cmp-card::before { content: ""; position: absolute; top: 0; left: 0; right: 0; height: 3px; background: var(--v-accent, var(--accent)); }
    .cmp-card:hover { transform: translateY(-3px); border-color: var(--v-accent, var(--accent)); box-shadow: var(--shadow-md); }
    .cmp-bar-list { display: flex; flex-direction: column; gap: 10px; margin-top: 10px; }
    .cmp-bar-row { display: grid; grid-template-columns: 150px 1fr 165px; align-items: center; gap: 12px; }
    @media (max-width: 720px) { .cmp-bar-row { grid-template-columns: 1fr; gap: 4px; } }
    .cmp-track { position: relative; height: 14px; border-radius: 999px; background: var(--paper); border: 1px solid var(--border); overflow: hidden; }
    .cmp-fill { position: absolute; top: 1px; bottom: 1px; border-radius: 999px; opacity: 0.85; min-width: 10px; }

    /* Variant Detail Layout */
    .two-col { display: grid; grid-template-columns: 1.15fr 1fr; gap: 14px; }
    @media (max-width: 920px) { .two-col { grid-template-columns: 1fr; } }
    .tier-list { display: flex; flex-direction: column; gap: 8px; margin-top: 10px; }
    .tier-item {
      background: var(--paper); border: 1px solid var(--border); border-radius: 12px;
      padding: 10px 13px; display: flex; flex-direction: column; gap: 3px;
    }
    .tier-head { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 8px; }
    .tier-price { font-family: var(--mono); font-weight: 800; color: var(--accent); font-size: 14px; }

    /* Cost Breakdown Stacked Bar */
    .cost-bar {
      display: flex; height: 18px; border-radius: 999px; overflow: hidden;
      border: 1px solid var(--border); background: var(--paper); margin: 12px 0;
    }
    .cost-seg { height: 100%; transition: opacity 0.15s; }
    .cost-seg:hover { opacity: 0.8; }
    .cost-legend { display: flex; flex-direction: column; gap: 8px; }
    .cost-row {
      display: flex; align-items: flex-start; gap: 9px; padding: 8px 10px;
      background: var(--paper); border-radius: 10px; border: 1px solid var(--border);
    }
    .cost-dot { width: 11px; height: 11px; border-radius: 3px; margin-top: 4px; flex-shrink: 0; }

    /* Interactive Reverse-Traceable Supply Chain Flow */
    .sc-shell { display: grid; grid-template-columns: 1.55fr 1fr; gap: 14px; align-items: start; }
    @media (max-width: 980px) { .sc-shell { grid-template-columns: 1fr; } }
    .sc-canvas-wrap {
      background: var(--paper); border: 1px solid var(--border); border-radius: 15px;
      padding: 12px; overflow-x: auto; position: relative;
    }
    .sc-svg { width: 100%; min-width: 720px; height: auto; display: block; }
    .sc-node { cursor: pointer; transition: opacity 0.16s ease; }
    .sc-node rect.node-box { transition: stroke 0.15s ease, stroke-width 0.15s ease, fill 0.15s ease; }
    .sc-node:hover rect.node-box { stroke: var(--accent); stroke-width: 2.2; }
    .sc-node.active rect.node-box { stroke: var(--accent); stroke-width: 2.6; }
    .sc-node.dimmed { opacity: 0.36; }
    .sc-edge { fill: none; stroke: var(--border-strong); stroke-width: 1.6; stroke-dasharray: 5 4; transition: stroke 0.15s, opacity 0.15s; }
    .sc-edge.hi { stroke: var(--accent); stroke-width: 2.5; stroke-dasharray: none; opacity: 1; }
    .sc-edge.dim { opacity: 0.2; }

    .sc-inspector {
      background: var(--paper); border: 1px solid var(--border); border-radius: 15px;
      padding: 15px; display: flex; flex-direction: column; gap: 10px;
    }
    .player-chip {
      display: inline-flex; padding: 3px 9px; border-radius: 999px; font-size: 11.5px; font-weight: 600;
      background: var(--card); border: 1px solid var(--border); color: var(--text-2);
    }

    /* Charts */
    .chart-wrap { position: relative; width: 100%; margin-top: 8px; }
    .chart-svg { width: 100%; height: auto; display: block; }
    .ms-list { display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 8px; margin-top: 10px; }
    .ms-card {
      background: var(--paper); border: 1px solid var(--border); border-radius: 11px; padding: 9px 11px;
      display: flex; flex-direction: column; gap: 3px;
    }

    /* News stream */
    .news-list { display: flex; flex-direction: column; gap: 9px; margin-top: 10px; }
    .news-item {
      background: var(--paper); border: 1px solid var(--border); border-radius: 12px;
      padding: 10px 13px; display: flex; flex-direction: column; gap: 4px;
    }
    .news-item a { color: var(--text); text-decoration: none; font-weight: 700; font-size: 13.5px; }
    .news-item a:hover { color: var(--accent); text-decoration: underline; }
    .other-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: 9px; margin-top: 10px; }
    .other-chip {
      background: var(--paper); border: 1px solid var(--border); border-radius: 12px;
      padding: 10px 12px; text-decoration: none; color: inherit;
      display: flex; flex-direction: column; gap: 3px; transition: border-color 0.14s;
    }
    .other-chip:hover { border-color: var(--accent); }
    .footer { text-align: center; font-size: 12px; color: var(--muted); padding-top: 6px; }
  </style>
</head>
<body>
  <div class="page">
    <header class="topbar">
      <div class="brand">
        <span class="brand-mark">🏷️</span>
        <span>Event Radar</span>
        <a class="nav-btn" href="../prices.html" style="padding:4px 11px;font-size:12px;">← 返回万物价格墙</a>
      </div>
      <div class="grp">
        <a class="nav-btn" href="../index.html">🌐 全景星图</a>
        <a class="nav-btn primary" href="../prices.html">🏷️ 万物价格墙</a>
        <a class="nav-btn" href="../chains.html">🧬 产业链手册</a>
        <a class="nav-btn" href="../dashboard.html">🌡️ 每日冷暖榜</a>
        <button class="nav-btn" type="button" onclick="toggleTheme()" title="切换浅色/深色">🌓</button>
      </div>
    </header>

    <section class="card hero-card" id="hero-card"></section>
    <nav class="vnav-bar" id="vnav-bar" aria-label="品牌与品类分类导航"></nav>
    <main id="main-root" style="display:flex;flex-direction:column;gap:15px;"></main>

    <section class="card" id="other-products-card" style="display:none;">
      <div class="row">
        <strong style="font-size:15px;">🛒 继续逛其他生活商品的价格与供应链拆解</strong>
        <a class="nav-btn" href="../prices.html" style="padding:4px 11px;font-size:12px;">回到价格墙总览 →</a>
      </div>
      <div id="other-products-grid" class="other-grid"></div>
    </section>

    <div id="footer-meta" class="footer"></div>
  </div>

  <script>
    const DETAIL = __PRODUCT_DETAIL_DATA__;
    const PROD = DETAIL.product;
    const state = { tab: "overview", selectedNodeId: null };

    try {
      const saved = localStorage.getItem("er_tracker_theme");
      if (saved === "light" || saved === "dark") document.documentElement.setAttribute("data-theme", saved);
    } catch (_e) {}
    function toggleTheme() {
      const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("er_tracker_theme", next); } catch (_e) {}
    }

    const esc = s => String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;");
    const fmtRich = s => esc(s).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
    function fitLabel(s, maxUnits) {
      const str = String(s == null ? "" : s);
      let used = 0, out = "";
      for (const ch of str) {
        const w = /[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]/.test(ch) ? 1.0 : 0.56;
        if (used + w > maxUnits) return out + "…";
        out += ch;
        used += w;
      }
      return out;
    }
    function fmtNum(v) {
      if (v == null || Number.isNaN(Number(v))) return "—";
      const n = Number(v);
      if (Math.abs(n) >= 10000) return n.toLocaleString("en-US", { maximumFractionDigits: 1 });
      if (Math.abs(n) >= 100) return n.toLocaleString("en-US", { maximumFractionDigits: 2 });
      if (Math.abs(n) >= 10) return n.toFixed(2).replace(/\.00$/, "");
      return n.toFixed(4).replace(/0+$/, "").replace(/\.$/, "");
    }

    function selectTab(tabId, pushUrl) {
      state.tab = tabId || "overview";
      state.selectedNodeId = null;
      if (pushUrl) {
        try {
          const u = new URL(window.location.href);
          if (state.tab === "overview") u.searchParams.delete("item");
          else u.searchParams.set("item", state.tab);
          window.history.replaceState({}, "", u.toString());
        } catch (_e) {}
      }
      renderNav();
      renderMain();
    }

    function renderFreshnessPill(obj) {
      const f = obj.freshness || {};
      const srcUrl = obj.live_source_url || obj.official_source_url || "";
      if (obj.is_live) {
        const dtStr = (obj.live_fetched_at || obj.live_data_date || f.ref_date || "").slice(0, 16).replace("T", " ");
        const srcTxt = obj.live_source_name ? ` · 源：${obj.live_source_name}` : "";
        const label = `🟢 实时同步 ${dtStr}${srcTxt}`;
        return srcUrl
          ? `<a class="badge bull" href="${esc(srcUrl)}" target="_blank" rel="noopener" style="text-decoration:none;">${esc(label)} ↗</a>`
          : `<span class="badge bull">${esc(label)}</span>`;
      }
      const ver = f.verified_at || obj.data_verified_at || "";
      if (f.is_stale) {
        return `<span class="badge bear">⚠️ 基准标价已超 ${f.age_days} 天未核验（核验日 ${esc(ver)}）· 请以实时快讯/官网为准</span>`;
      }
      if (ver) {
        return srcUrl
          ? `<a class="badge info" href="${esc(srcUrl)}" target="_blank" rel="noopener" style="text-decoration:none;">📅 官网核验 ${esc(ver)} ↗</a>`
          : `<span class="badge info">📅 官网核验 ${esc(ver)}</span>`;
      }
      return "";
    }

    function renderHero() {
      const el = document.getElementById("hero-card");
      el.style.setProperty("--prod-accent", PROD.accent || "var(--accent)");
      const liveChips = (PROD.upstream_live || []).filter(u => u.price != null).map(u => {
        const chg = u.change_pct;
        const chgTxt = chg == null ? "" : ` (${chg >= 0 ? "+" : ""}${chg}%)`;
        const href = u.item_id ? `./${encodeURIComponent(u.item_id)}.html` : "../prices.html";
        return `<a class="nav-btn" href="${href}" style="padding:3px 10px;font-size:11.5px;">📡 上游 ${esc(u.name)} <span class="mono">${esc(fmtNum(u.price))} ${esc(u.unit)}${esc(chgTxt)}</span> →</a>`;
      }).join("");
      const headlineBadges = (PROD.live_headline_badges || []).map(b =>
        `<span class="badge bull" style="font-size:12px;">${esc(b)}</span>`
      ).join("");
      const freshPill = renderFreshnessPill(PROD);

      el.innerHTML = `
        <div class="hero-title-row">
          <div class="hero-left">
            <span class="hero-icon">${esc(PROD.icon)}</span>
            <div>
              <div class="grp" style="gap:6px;margin-bottom:4px;">
                <span class="badge warm">${esc(PROD.category)}</span>
                <span class="badge">${esc(PROD.variant_dimension)} · 共 ${(PROD.variants || []).length} 个细项</span>
                ${freshPill}
              </div>
              <h1>${esc(PROD.name)}</h1>
              <div class="hero-tagline">${esc(PROD.tagline)}</div>
            </div>
          </div>
          <div class="hero-range-box">
            <div class="muted" style="font-size:11.5px;">${PROD.is_live ? "🟢 当日实时参考价格带" : "常见公开参考价格区间"}</div>
            <div class="hero-range-val">${esc(PROD.price_range_label)}</div>
            <div class="muted" style="font-size:11.5px;margin-top:3px;">${esc(PROD.sub_price_note || PROD.unit_label)}</div>
          </div>
        </div>
        ${headlineBadges ? `<div class="grp" style="gap:7px;"><span class="muted" style="font-size:12px;font-weight:700;">📡 今日实时标尺：</span>${headlineBadges}</div>` : ""}
        ${liveChips ? `<div class="grp" style="gap:7px;"><span class="muted" style="font-size:12px;">实时上游锚点：</span>${liveChips}</div>` : ""}
        <div class="honesty-strip">⚠️ <strong>透明口径声明：</strong>${esc(PROD.honesty_note)}</div>
      `;
    }

    function renderNav() {
      const bar = document.getElementById("vnav-bar");
      const btns = [
        `<span class="vnav-label">📂 ${esc(PROD.variant_dimension)}：</span>`,
        `<button type="button" class="vtab ${state.tab === "overview" ? "active" : ""}" onclick="selectTab('overview', true)">📊 全部横向对比 (${(PROD.variants || []).length})</button>`,
      ];
      for (const v of (PROD.variants || [])) {
        btns.push(`<button type="button" class="vtab ${state.tab === v.id ? "active" : ""}" onclick="selectTab('${esc(v.id)}', true)">${esc(v.icon)} ${esc(v.short_name)}</button>`);
      }
      bar.innerHTML = btns.join("");
    }

    function renderMilestoneChart(milestones, accent) {
      if (!milestones || milestones.length < 2) {
        return `<div class="muted" style="padding:14px 0;">暂无足够历代定价节点。</div>`;
      }
      const vals = milestones.map(m => Number(m.price_val) || 0);
      const minV = Math.min(...vals), maxV = Math.max(...vals);
      const span = (maxV - minV) || Math.max(1, maxV * 0.2);
      const padLo = Math.max(0, minV - span * 0.12);
      const padHi = maxV + span * 0.14;
      const W = 560, H = 190, L = 44, R = 24, T = 24, B = 34;
      const plotW = W - L - R, plotH = H - T - B;
      const pts = milestones.map((m, i) => {
        const x = L + (i / (milestones.length - 1)) * plotW;
        const y = T + (1 - ((Number(m.price_val) || 0) - padLo) / Math.max(0.001, padHi - padLo)) * plotH;
        return { x, y, m };
      });
      // Stepped path + smooth connector for honest milestone evolution
      let d = `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)}`;
      for (let i = 1; i < pts.length; i++) {
        d += ` L ${pts[i].x.toFixed(1)} ${pts[i].y.toFixed(1)}`;
      }
      const areaD = `${d} L ${pts[pts.length - 1].x.toFixed(1)} ${(H - B).toFixed(1)} L ${pts[0].x.toFixed(1)} ${(H - B).toFixed(1)} Z`;
      const circles = pts.map(p => `
        <g>
          <circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="5" fill="${esc(accent)}" stroke="var(--card)" stroke-width="2" />
          <text x="${p.x.toFixed(1)}" y="${(p.y - 10).toFixed(1)}" text-anchor="middle" font-size="10.5" font-weight="700" fill="var(--text)">${esc(fmtNum(p.m.price_val))}</text>
          <text x="${p.x.toFixed(1)}" y="${(H - 12).toFixed(1)}" text-anchor="middle" font-size="10.5" font-family="var(--mono)" fill="var(--muted)">${esc(p.m.date)}</text>
        </g>
      `).join("");

      return `
        <div class="chart-wrap">
          <svg class="chart-svg" viewBox="0 0 ${W} ${H}">
            <line x1="${L}" y1="${T}" x2="${W - R}" y2="${T}" stroke="var(--border)" stroke-dasharray="3 4" />
            <line x1="${L}" y1="${T + plotH / 2}" x2="${W - R}" y2="${T + plotH / 2}" stroke="var(--border)" stroke-dasharray="3 4" />
            <line x1="${L}" y1="${H - B}" x2="${W - R}" y2="${H - B}" stroke="var(--border-strong)" />
            <path d="${areaD}" fill="${esc(accent)}" opacity="0.12" />
            <path d="${d}" fill="none" stroke="${esc(accent)}" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" />
            ${circles}
          </svg>
        </div>
        <div class="ms-list">
          ${milestones.map(m => `
            <div class="ms-card">
              <div class="row" style="gap:4px;"><span class="badge mono">${esc(m.date)}</span><strong style="font-size:12px;color:${esc(accent)};">${esc(m.price_display)}</strong></div>
              <div style="font-size:12.5px;font-weight:700;">${esc(m.label)}</div>
              <div class="muted" style="font-size:11.5px;">${esc(m.note)}</div>
            </div>
          `).join("")}
        </div>
      `;
    }

    function renderUpstreamChart(anchor, note) {
      if (!anchor) return "";
      const bars = anchor.bars || [];
      const href = anchor.item_id ? `./${encodeURIComponent(anchor.item_id)}.html` : "../prices.html";
      const chg = anchor.change_pct;
      const chgCls = chg == null ? "" : (chg > 0 ? "bull" : (chg < 0 ? "bear" : ""));
      const chgTxt = chg == null ? "—" : `${chg >= 0 ? "+" : ""}${chg}%`;
      let svgHtml = `<div class="muted" style="padding:20px 0;font-size:12.5px;">暂无上游日度历史 K 线，待下次行情同步后自动补齐真实曲线。</div>`;
      if (bars.length >= 2) {
        const closes = bars.map(b => Number(b.c));
        const lo = Math.min(...closes), hi = Math.max(...closes);
        const span = (hi - lo) || 1;
        const W = 560, H = 178, L = 52, R = 18, T = 16, B = 28;
        const pw = W - L - R, ph = H - T - B;
        const pts = bars.map((b, i) => {
          const x = L + (i / (bars.length - 1)) * pw;
          const y = T + (1 - (Number(b.c) - lo) / span) * ph;
          return `${x.toFixed(1)},${y.toFixed(1)}`;
        }).join(" ");
        const firstX = L.toFixed(1), lastX = (L + pw).toFixed(1), baseY = (H - B).toFixed(1);
        const area = `${firstX},${baseY} ${pts} ${lastX},${baseY}`;
        svgHtml = `<div class="chart-wrap"><svg class="chart-svg" viewBox="0 0 ${W} ${H}">
          <line x1="${L}" y1="${T}" x2="${W - R}" y2="${T}" stroke="var(--border)" stroke-dasharray="3 4" />
          <line x1="${L}" y1="${H - B}" x2="${W - R}" y2="${H - B}" stroke="var(--border-strong)" />
          <text x="${L - 6}" y="${T + 4}" text-anchor="end" font-size="10" font-family="var(--mono)" fill="var(--muted)">${esc(fmtNum(hi))}</text>
          <text x="${L - 6}" y="${H - B}" text-anchor="end" font-size="10" font-family="var(--mono)" fill="var(--muted)">${esc(fmtNum(lo))}</text>
          <polygon points="${area}" fill="var(--accent-2)" opacity="0.13" />
          <polyline points="${pts}" fill="none" stroke="var(--accent-2)" stroke-width="2" stroke-linejoin="round" />
          <text x="${L}" y="${H - 8}" font-size="10" font-family="var(--mono)" fill="var(--muted)">${esc(bars[0].d)}</text>
          <text x="${W - R}" y="${H - 8}" text-anchor="end" font-size="10" font-family="var(--mono)" fill="var(--muted)">${esc(bars[bars.length - 1].d)}</text>
        </svg></div>`;
      }
      return `
        <div class="card">
          <div class="row">
            <div>
              <strong style="font-size:15px;">📡 上游真实成本锚点：${esc(anchor.name)}</strong>
              <div class="muted" style="font-size:12px;">${esc(note || "上游公开大宗/硬件基准实时走势")}</div>
            </div>
            <a class="nav-btn" href="${href}" style="padding:4px 11px;font-size:12px;">查看完整 K 线页 →</a>
          </div>
          <div class="grp" style="margin-top:10px;">
            <span class="mono" style="font-size:22px;font-weight:800;">${esc(fmtNum(anchor.price))}</span>
            <span class="muted" style="font-size:12px;">${esc(anchor.unit)}</span>
            <span class="badge ${chgCls}">${esc(chgTxt)}</span>
            ${anchor.percentile_90d != null ? `<span class="badge info">90日位置 ${anchor.percentile_90d}%（低 ${esc(fmtNum(anchor.low_90d))} / 高 ${esc(fmtNum(anchor.high_90d))}）</span>` : ""}
          </div>
          ${svgHtml}
        </div>
      `;
    }

    function renderSupplyChainSection(variant) {
      const nodes = variant.supply_chain || [];
      if (!nodes.length) return "";
      if (!state.selectedNodeId || !nodes.some(n => n.id === state.selectedNodeId)) {
        state.selectedNodeId = nodes[0].id;
      }

      // Group nodes by stage (0 = retail -> N = deepest upstream)
      const stagesMap = new Map();
      for (const n of nodes) {
        if (!stagesMap.has(n.stage)) stagesMap.set(n.stage, []);
        stagesMap.get(n.stage).push(n);
      }
      const stageKeys = Array.from(stagesMap.keys()).sort((a, b) => a - b);
      const colW = 216, gapX = 28, padX = 16, padY = 42, nodeH = 82, gapY = 18;
      const maxRows = Math.max(...stageKeys.map(k => stagesMap.get(k).length));
      const svgW = padX * 2 + stageKeys.length * colW + Math.max(0, stageKeys.length - 1) * gapX;
      const svgH = Math.max(240, padY + maxRows * nodeH + Math.max(0, maxRows - 1) * gapY + 26);

      const pos = {};
      stageKeys.forEach((sk, ci) => {
        const list = stagesMap.get(sk);
        const totalH = list.length * nodeH + Math.max(0, list.length - 1) * gapY;
        const startY = padY + (svgH - padY - 18 - totalH) / 2;
        const x = padX + ci * (colW + gapX);
        list.forEach((n, ri) => {
          pos[n.id] = { x, y: startY + ri * (nodeH + gapY), w: colW, h: nodeH, node: n };
        });
      });

      const activeId = state.selectedNodeId;
      const activeNode = nodes.find(n => n.id === activeId) || nodes[0];
      const relatedSet = new Set([activeId]);
      for (const uid of (activeNode.upstream_ids || [])) relatedSet.add(uid);
      for (const n of nodes) {
        if ((n.upstream_ids || []).includes(activeId)) relatedSet.add(n.id);
      }

      // Column headers
      const colHeaders = stageKeys.map((sk, ci) => {
        const x = padX + ci * (colW + gapX);
        const label = stagesMap.get(sk)[0].stage_label || `环节 ${sk + 1}`;
        return `<text x="${x + colW / 2}" y="24" text-anchor="middle" font-size="11.5" font-weight="800" fill="var(--muted)">${esc(label)}</text>`;
      }).join("");

      // Edges (tracing backwards: from node -> upstream_ids)
      let edgesSvg = "";
      for (const n of nodes) {
        const p1 = pos[n.id];
        if (!p1) continue;
        for (const uid of (n.upstream_ids || [])) {
          const p2 = pos[uid];
          if (!p2) continue;
          const x1 = p1.x + p1.w, y1 = p1.y + p1.h / 2;
          const x2 = p2.x, y2 = p2.y + p2.h / 2;
          const dx = Math.max(24, (x2 - x1) * 0.5);
          const isHi = (n.id === activeId || uid === activeId);
          const cls = isHi ? "sc-edge hi" : "sc-edge dim";
          const marker = isHi ? "url(#sc-arr-hi)" : "url(#sc-arr)";
          edgesSvg += `<path class="${cls}" d="M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2 - 4} ${y2}" marker-end="${marker}" />`;
        }
      }

      // Nodes
      const nodesSvg = nodes.map(n => {
        const p = pos[n.id];
        const isAct = n.id === activeId;
        const isDim = !relatedSet.has(n.id);
        const hasDeepLink = !!(n.link_price_id || n.link_chain_id);
        const subLine = n.live_quote && n.live_quote.price != null
          ? `实时 ${fmtNum(n.live_quote.price)} ${n.live_quote.unit}`
          : (n.cost_share || (hasDeepLink ? "可继续往回深挖 →" : "点击看拆解"));
        return `<g class="sc-node ${isAct ? "active" : ""} ${isDim ? "dimmed" : ""}" onclick="selectSupplyNode('${esc(n.id)}')">
          <rect class="node-box" x="${p.x}" y="${p.y}" width="${p.w}" height="${p.h}" rx="13"
            fill="var(--card)" stroke="${isAct ? esc(variant.accent) : "var(--border-strong)"}" stroke-width="${isAct ? "2.4" : "1.2"}" />
          <text x="${p.x + 12}" y="${p.y + 25}" font-size="16">${esc(n.icon)}</text>
          <text x="${p.x + 34}" y="${p.y + 24}" font-size="12.5" font-weight="800" fill="var(--text)">${esc(fitLabel(n.short_name, 12.5))}</text>
          <text x="${p.x + 12}" y="${p.y + 46}" font-size="11" fill="${isAct ? esc(variant.accent) : "var(--text-2)"}" font-weight="600">${esc(fitLabel(subLine, 16.5))}</text>
          <text x="${p.x + 12}" y="${p.y + 66}" font-size="10.5" fill="var(--muted)">${hasDeepLink ? "🔗 可直连上游行情/链" : (n.events_count ? `📰 ${n.events_count} 条近期动态` : "点开看谁在赚钱")}</text>
        </g>`;
      }).join("");

      // Inspector content for activeNode
      const playersHtml = (activeNode.key_players || []).map(pl => `<span class="player-chip">${esc(pl)}</span>`).join("");
      const deepBtns = [];
      if (activeNode.link_price_id) {
        deepBtns.push(`<a class="nav-btn accent" href="./${encodeURIComponent(activeNode.link_price_id)}.html">🔍 继续往回找：查上游实时原料价 →</a>`);
      }
      if (activeNode.link_chain_id) {
        deepBtns.push(`<a class="nav-btn" href="../chains/${encodeURIComponent(activeNode.link_chain_id)}.html">🧬 进入宏观产业链全景手册 →</a>`);
      }
      const nextStepBtns = (activeNode.upstream_ids || []).map(uid => {
        const un = nodes.find(x => x.id === uid);
        return un ? `<button type="button" class="nav-btn" style="padding:4px 10px;font-size:11.5px;" onclick="selectSupplyNode('${esc(un.id)}')">◀ 再往回找：${esc(un.icon)} ${esc(un.short_name)}</button>` : "";
      }).join("");

      const nodeEvsHtml = (activeNode.events || []).length
        ? activeNode.events.map(ev => `<div style="font-size:12px;padding:6px 9px;background:var(--card);border:1px solid var(--border);border-radius:9px;">
            <a href="${esc(ev.url)}" target="_blank" rel="noopener" style="color:var(--text);text-decoration:none;font-weight:600;">${esc(ev.summary)}</a>
            <div class="muted" style="font-size:11px;margin-top:2px;">${esc(ev.captured_at.slice(5, 16).replace("T", " "))} · ${esc(ev.source_tier_label)}</div>
          </div>`).join("")
        : `<div class="muted" style="font-size:12px;">该细分环节近两天暂无直接异动新闻。</div>`;

      return `
        <section class="card">
          <div class="row" style="margin-bottom:10px;">
            <div>
              <strong style="font-size:16px;">🧭 「一路往回找」专属微观供应链图（${esc(variant.short_name)}）</strong>
              <div class="muted" style="font-size:12.5px;">从最左边「你付的钱」开始，逐级向右点击往回溯源——每个品牌/品类对应的真实上下游都不同</div>
            </div>
            <span class="badge warm">共 ${nodes.length} 个环节 · 点击任意卡片拆解</span>
          </div>
          <div class="sc-shell">
            <div class="sc-canvas-wrap">
              <svg class="sc-svg" viewBox="0 0 ${svgW} ${svgH}">
                <defs>
                  <marker id="sc-arr" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
                    <path d="M 1 2 L 8 5 L 1 8 z" fill="var(--border-strong)" />
                  </marker>
                  <marker id="sc-arr-hi" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto">
                    <path d="M 1 2 L 8 5 L 1 8 z" fill="var(--accent)" />
                  </marker>
                </defs>
                ${colHeaders}
                ${edgesSvg}
                ${nodesSvg}
              </svg>
            </div>
            <div class="sc-inspector">
              <div class="grp" style="gap:6px;">
                <span class="badge warm">${esc(activeNode.stage_label)}</span>
                ${activeNode.cost_share ? `<span class="badge info">${esc(activeNode.cost_share)}</span>` : ""}
              </div>
              <div style="font-size:17px;font-weight:800;">${esc(activeNode.icon)} ${esc(activeNode.name)}</div>
              <div style="font-size:13px;color:var(--text-2);line-height:1.6;">${fmtRich(activeNode.role)}</div>
              ${activeNode.live_quote && activeNode.live_quote.price != null ? `<div class="badge bull" style="align-self:flex-start;">📡 关联上游实时价：${esc(activeNode.live_quote.label)} ${esc(fmtNum(activeNode.live_quote.price))} ${esc(activeNode.live_quote.unit)}</div>` : ""}
              ${playersHtml ? `<div><div class="muted" style="font-size:11.5px;margin-bottom:5px;">这一环的代表企业 / 主产区（客观百科）：</div><div class="grp" style="gap:5px;">${playersHtml}</div></div>` : ""}
              ${nextStepBtns ? `<div><div class="muted" style="font-size:11.5px;margin-bottom:5px;">顺着链路继续往回找：</div><div class="grp" style="gap:6px;">${nextStepBtns}</div></div>` : ""}
              ${deepBtns.length ? `<div class="grp" style="gap:7px;padding-top:4px;">${deepBtns.join("")}</div>` : ""}
              <div style="border-top:1px dashed var(--border);padding-top:8px;display:flex;flex-direction:column;gap:6px;">
                <div class="muted" style="font-size:11.5px;font-weight:700;">📰 该环节近期相关动态</div>
                ${nodeEvsHtml}
              </div>
            </div>
          </div>
        </section>
      `;
    }

    function selectSupplyNode(nid) {
      state.selectedNodeId = nid;
      renderMain();
    }

    function renderNewsList(events, title) {
      const list = events || [];
      return `
        <section class="card">
          <div class="row">
            <strong style="font-size:15px;">📰 ${esc(title)}</strong>
            <span class="badge">最新 ${list.length} 条 · 按时间倒序</span>
          </div>
          <div class="news-list">
            ${list.length ? list.slice(0, 18).map(ev => {
              const tCls = ev.source_tier === "tier1_official" ? "t1" : (ev.source_tier === "tier2_wire" ? "t2" : "t3");
              const pol = ev.polarity === "positive" ? "🟢" : (ev.polarity === "negative" ? "🔴" : "⚪");
              return `<div class="news-item">
                <div class="grp" style="gap:6px;">
                  <span class="badge ${tCls}">${esc(ev.source_tier_label)}</span>
                  <span class="mono muted" style="font-size:11.5px;">${esc(ev.captured_at.slice(5, 16).replace("T", " "))}</span>
                  ${ev.origin_publisher ? `<span class="badge">源：${esc(ev.origin_publisher)}</span>` : ""}
                </div>
                <a href="${esc(ev.url)}" target="_blank" rel="noopener">${pol} ${esc(ev.summary)}</a>
              </div>`;
            }).join("") : `<div class="muted" style="padding:16px 0;font-size:13px;">近两日暂无直接命中该细项的公开快讯，持续 7×24 自动归档中。</div>`}
          </div>
        </section>
      `;
    }

    function renderOverview() {
      const variants = PROD.variants || [];
      const maxPrice = Math.max(...variants.map(v => Math.max(v.price_max || 0, v.typical_price || 0)), 1);

      const barsHtml = variants.map(v => {
        const leftPct = Math.max(0, Math.min(92, ((v.price_min || 0) / maxPrice) * 100));
        const widthPct = Math.max(6, Math.min(100 - leftPct, (((v.price_max || v.typical_price || 0) - (v.price_min || 0)) / maxPrice) * 100));
        return `
          <div class="cmp-bar-row" style="cursor:pointer;" onclick="selectTab('${esc(v.id)}', true)">
            <div style="font-weight:700;font-size:13px;">${esc(v.icon)} ${esc(v.short_name)}</div>
            <div class="cmp-track">
              <div class="cmp-fill" style="left:${leftPct.toFixed(1)}%;width:${widthPct.toFixed(1)}%;background:${esc(v.accent)};"></div>
            </div>
            <div class="mono" style="font-size:12px;font-weight:700;color:${esc(v.accent)};text-align:right;">${esc(v.price_range)}</div>
          </div>
        `;
      }).join("");

      const cardsHtml = variants.map(v => {
        const flowPreview = (v.supply_chain || []).slice(0, 4).map(n => n.short_name).join(" ◀ ");
        return `
          <div class="cmp-card" style="--v-accent:${esc(v.accent)};" onclick="selectTab('${esc(v.id)}', true)">
            <div class="row" style="gap:6px;">
              <strong style="font-size:16px;">${esc(v.icon)} ${esc(v.name)}</strong>
              <span class="badge">${esc(v.badge)}</span>
            </div>
            <div class="mono" style="font-size:16px;font-weight:800;color:${esc(v.accent)};">${esc(v.price_range)}</div>
            <div style="font-size:13px;color:var(--text-2);line-height:1.55;">${esc(v.tagline)}</div>
            <div style="font-size:11.5px;background:var(--paper);padding:7px 10px;border-radius:10px;color:var(--text-2);">
              <strong>链路预览：</strong>${esc(flowPreview)}
            </div>
            <div class="row" style="margin-top:auto;padding-top:6px;border-top:1px dashed var(--border);font-size:12px;">
              <span class="muted">🧭 ${(v.supply_chain || []).length} 个供应链节点 · 📰 ${v.events_count} 条动态</span>
              <span style="color:${esc(v.accent)};font-weight:800;">点进拆解 →</span>
            </div>
          </div>
        `;
      }).join("");

      return `
        <section class="card">
          <strong style="font-size:16px;">💡 一句话看懂：为什么「${esc(PROD.name)}」价差这么大？</strong>
          <p style="margin:8px 0 0;color:var(--text-2);font-size:13.5px;line-height:1.68;">${fmtRich(PROD.overview_summary)}</p>
          <div class="cmp-bar-list">${barsHtml}</div>
        </section>
        <section>
          <div class="row" style="margin-bottom:10px;">
            <strong style="font-size:16px;">👇 点选下方任意一个具体${esc(PROD.variant_dimension.replace(/^按/, ""))}，看各自不同的价格与供应链</strong>
          </div>
          <div class="cmp-grid">${cardsHtml}</div>
        </section>
        ${renderNewsList(PROD.events, `${PROD.name}全品类近期真实动态`)}
      `;
    }

    function renderVariant(v) {
      const tiersHtml = (v.tiers || []).map(t => `
        <div class="tier-item">
          <div class="tier-head">
            <strong style="font-size:13.5px;">${esc(t.label)}</strong>
            <span class="tier-price">${esc(t.price)}</span>
          </div>
          <div style="font-size:12.5px;color:var(--text-2);">${fmtRich(t.spec)}</div>
          ${t.note ? `<div class="muted" style="font-size:11.5px;">💡 ${fmtRich(t.note)}</div>` : ""}
        </div>
      `).join("");

      const alertHtml = (v.price_alerts || []).length
        ? `<div style="background:var(--warn-soft);border:1px solid rgba(180,105,14,0.25);border-radius:11px;padding:9px 12px;margin-top:8px;display:flex;flex-direction:column;gap:5px;">
            <strong style="font-size:12px;color:var(--warn);">⚡ 近期实时调价 / 发布快讯（7×24 自动捕获）</strong>
            ${v.price_alerts.map(a => `<div style="font-size:12px;line-height:1.45;">
              <span class="mono muted" style="font-size:11px;margin-right:5px;">${esc(String(a.captured_at || "").slice(5, 16).replace("T", " "))}</span>
              <a href="${esc(a.url)}" target="_blank" rel="noopener" style="color:var(--text);font-weight:700;text-decoration:none;">${esc(a.summary)}</a>
            </div>`).join("")}
          </div>`
        : "";

      const totalPct = (v.cost_parts || []).reduce((acc, c) => acc + (Number(c.pct_num) || 0), 0) || 100;
      const costBarSegs = (v.cost_parts || []).map(c => {
        const w = ((Number(c.pct_num) || 0) / totalPct * 100).toFixed(1);
        return `<div class="cost-seg" style="width:${w}%;background:${esc(c.color)};" title="${esc(c.label)} ${esc(c.pct_label)}"></div>`;
      }).join("");
      const costLegend = (v.cost_parts || []).map(c => `
        <div class="cost-row">
          <span class="cost-dot" style="background:${esc(c.color)};"></span>
          <div style="flex:1;">
            <div class="row" style="gap:6px;"><strong style="font-size:13px;">${esc(c.label)}</strong><span class="mono" style="font-size:12px;font-weight:800;color:${esc(c.color)};">${esc(c.pct_label)}</span></div>
            <div class="muted" style="font-size:12px;">${fmtRich(c.note)}</div>
          </div>
        </div>
      `).join("");

      return `
        <section class="two-col">
          <div class="card">
            <div class="grp" style="gap:7px;margin-bottom:6px;">
              <span class="badge warm">${esc(v.badge)}</span>
              <span class="badge">${esc(v.unit)}</span>
              ${renderFreshnessPill(v)}
            </div>
            <div style="font-size:20px;font-weight:800;">${esc(v.icon)} ${esc(v.name)}</div>
            <div class="mono" style="font-size:20px;font-weight:800;color:${esc(v.accent)};margin:6px 0;">${esc(v.price_range)}</div>
            <p style="margin:6px 0;font-size:13.5px;color:var(--text-2);line-height:1.65;">${fmtRich(v.summary)}</p>
            <div style="background:var(--paper);border-radius:11px;padding:10px 12px;font-size:12.5px;margin-top:8px;">
              <strong>🔍 为什么定这个价？</strong> ${fmtRich(v.why_this_price)}
            </div>
            ${alertHtml}
            <div class="tier-list">${tiersHtml}</div>
          </div>
          <div class="card">
            <strong style="font-size:15.5px;">🥧 每一块钱大概分给了谁？（公开行业估算）</strong>
            <div class="muted" style="font-size:12px;margin-top:3px;">不同渠道与配置会有浮动，帮你建立直观的成本比例体感</div>
            <div class="cost-bar">${costBarSegs}</div>
            <div class="cost-legend">${costLegend}</div>
          </div>
        </section>

        ${renderSupplyChainSection(v)}

        <section class="two-col">
          <div class="card">
            <strong style="font-size:15px;">📈 公开定价与市场区间历史演变</strong>
            <div class="muted" style="font-size:12px;margin-top:2px;">基于官方历代公开发售价或行业主流市场区间节点（绝不编造虚假日线）</div>
            ${renderMilestoneChart(v.price_history, v.accent)}
          </div>
          ${renderUpstreamChart(v.upstream_anchor, v.upstream_quote_note)}
        </section>

        ${renderNewsList(v.events, `${v.short_name} 及上下游近期真实动态`)}
      `;
    }

    function renderMain() {
      const root = document.getElementById("main-root");
      if (state.tab === "overview") {
        root.innerHTML = renderOverview();
        return;
      }
      const v = (PROD.variants || []).find(x => x.id === state.tab);
      root.innerHTML = v ? renderVariant(v) : renderOverview();
    }

    function init() {
      renderHero();
      try {
        const sp = new URLSearchParams(window.location.search);
        const item = sp.get("item");
        if (item && (PROD.variants || []).some(v => v.id === item)) {
          state.tab = item;
        }
      } catch (_e) {}
      renderNav();
      renderMain();

      const others = (DETAIL.other_products || []).filter(p => p.id !== PROD.id);
      if (others.length) {
        document.getElementById("other-products-card").style.display = "block";
        document.getElementById("other-products-grid").innerHTML = others.map(o => `
          <a class="other-chip" href="./${encodeURIComponent(o.id)}.html">
            <strong style="font-size:13.5px;">${esc(o.icon)} ${esc(o.name)}</strong>
            <span class="mono" style="font-size:12px;font-weight:700;color:${esc(o.accent)};">${esc(o.price_range_label)}</span>
            <span class="muted" style="font-size:11.5px;">${(o.variants_preview || []).map(x => esc(x.short_name)).join(" · ")}</span>
          </a>
        `).join("");
      }
      document.getElementById("footer-meta").textContent =
        `Event Radar · 生活单品价格与供应链拆解手册 · 更新于 ${String(DETAIL.generated_at || "").slice(0, 16).replace("T", " ")} (UTC+8) · 纯本地确定性派生，零主观投资建议`;
    }
    init();
  </script>
</body>
</html>
"""


def write_product_detail_pages(
    store: JsonlArchiveStore,
    products: list[dict[str, Any]],
    products_meta: list[dict[str, Any]],
    generated_at: str | None = None,
) -> list[str]:
    """Render standalone HTML detail pages for every everyday product under views/prices/ and docs/prices/."""
    ts = generated_at or now_utc8_iso()
    written_ids: list[str] = []
    for prod in products:
        pid = prod["id"]
        payload = {
            "generated_at": ts,
            "product": prod,
            "other_products": products_meta,
        }
        blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        html = (
            _PRODUCT_DETAIL_TEMPLATE.replace("__PAGE_TITLE__", f"{prod['name']} · 价格拆解与供应链溯源 · Event Radar")
            .replace("__PAGE_ICON__", prod.get("icon", "🏷️"))
            .replace("__PRODUCT_DETAIL_DATA__", blob)
        )
        store.guard.assert_clean(html, context=f"product_detail:{pid}")
        for base in (store.data_dir / "views" / "prices", store.data_dir / "docs" / "prices"):
            base.mkdir(parents=True, exist_ok=True)
            (base / f"{pid}.html").write_text(html, encoding="utf-8")
        written_ids.append(pid)
    return written_ids
