"""Zero-LLM Industry Chain Directory & Dedicated Chain Explainer Sub-Pages Generator.

Derives standalone zero-CDN HTML pages strictly from immutable L0/L1/L2 archives
and declarative `rules/tracker_*.toml` chain definitions:
- `views/chains.html` & `docs/chains.html`: Category-grouped industry chain catalog
- `views/chains/<chain_id>.html` & `docs/chains/<chain_id>.html`: Dedicated deep-dive
  sub-page introducing a specific industry chain (overview, value-chain flow, live
  benchmark strip, core bottlenecks & drivers, interactive PIT node map, stage-by-stage
  encyclopedia cards, master impact table, and event stream).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from event_radar.models import now_utc8_iso
from event_radar.provenance import human_source_label
from event_radar.storage import JsonlArchiveStore
from event_radar.templates import load_template as _load_template

# Preferred display order inside the Chain Catalog & drill-down panels
_CATEGORY_ORDER = {"tech_ai": 0, "energy_materials": 1, "new_energy_mfg": 2}
_CHAIN_DISPLAY_ORDER = {
    "nvidia_ai_chain": 0,
    "ai_tech_chain": 1,
    "crude_oil_plastics": 2,
    "metals_gold_chain": 3,
    "new_energy_ev_chain": 4,
}


def build_chain_catalog_meta(chains: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build lightweight serializable summary metadata for all chains (used for cross-page links)."""
    ordered = sorted(
        chains,
        key=lambda c: (
            _CATEGORY_ORDER.get(str(c.get("category_id", "")), 99),
            _CHAIN_DISPLAY_ORDER.get(str(c.get("id", "")), 99),
            str(c.get("id", "")),
        ),
    )
    items: list[dict[str, Any]] = []
    for c in ordered:
        cid = str(c["id"])
        nodes = list(c.get("nodes", []))
        events = list(c.get("events", []))
        macro_events = [e for e in events if not e.get("is_company_routine")]

        active_node_ids: set[str] = set()
        for ev in macro_events:
            active_node_ids.update(ev.get("matched_nodes", []))

        # Deduplicated live quotes across nodes for card strip
        quotes_strip: list[dict[str, Any]] = []
        seen_qkeys: set[str] = set()
        for n in nodes:
            lq = n.get("live_quote")
            if isinstance(lq, dict) and lq.get("price") is not None:
                qk = str(lq.get("key") or lq.get("label") or "")
                if qk and qk not in seen_qkeys:
                    seen_qkeys.add(qk)
                    quotes_strip.append(lq)

        top_events = sorted(
            macro_events,
            key=lambda e: (-float(e.get("impact_weight", 0.0)), e.get("captured_at", "")),
        )[:3]
        intro = c.get("intro") if isinstance(c.get("intro"), dict) else {}

        items.append(
            {
                "id": cid,
                "icon": str(c.get("icon", "🧬")),
                "name": str(c.get("name", cid)),
                "short_name": str(c.get("short_name", cid)),
                "category_id": str(c.get("category_id", "general")),
                "category": str(c.get("category", c.get("commodity_group", "专题产业链"))),
                "category_icon": str(c.get("category_icon", "🧬")),
                "featured_anchor": str(c.get("featured_anchor", "")),
                "parent_macro_nodes": list(c.get("parent_macro_nodes", [])),
                "parent_sectors": list(c.get("parent_sectors", [])),
                "subtitle": str(c.get("subtitle", "")),
                "tagline": str(intro.get("tagline", "")),
                "summary": str(intro.get("summary", c.get("subtitle", ""))),
                "value_chain_flow": str(intro.get("value_chain_flow", "")),
                "nodes_count": len(nodes),
                "active_nodes_count": len(active_node_ids),
                "macro_events_count": len(macro_events),
                "total_events_count": len(events),
                "page_href": f"./chains/{cid}.html",
                "tracker_href": f"./tracker.html?view={cid}",
                "quotes": quotes_strip[:6],
                "top_events": [
                    {
                        "summary": str(e.get("summary", "")),
                        "captured_at": str(e.get("captured_at", "")),
                        "polarity": str(e.get("polarity", "neutral")),
                        "source": str(e.get("source", "")),
                        "source_label": human_source_label(str(e.get("source", ""))),
                        "url": str(e.get("url", "")),
                    }
                    for e in top_events
                ],
            }
        )
    return items


_CHAINS_INDEX_TEMPLATE = _load_template("chains_index.html")


_CHAIN_SUBPAGE_TEMPLATE = _load_template("chain_subpage.html")


def _slim_chain_for_subpage(
    chain_ds: dict[str, Any],
    *,
    max_non_routine: int = 260,
    max_routine: int = 40,
    per_node_quota: int = 8,
) -> dict[str, Any]:
    """Keep dedicated chain subpages fast and bounded (<400KB) across months of archive while keeping every active node populated."""
    from collections import defaultdict

    raw_evs = list(chain_ds.get("events", []))
    if len(raw_evs) <= max_non_routine + max_routine:
        kept_evs = raw_evs
    else:
        non_routine = [e for e in raw_evs if not e.get("is_company_routine")]
        routine = [e for e in raw_evs if e.get("is_company_routine")]

        by_rank = sorted(
            non_routine,
            key=lambda e: (float(e.get("impact_weight", 0.0)), str(e.get("captured_at", ""))),
            reverse=True,
        )
        picked_ids: set[str] = set()
        picked: list[dict[str, Any]] = []
        node_quota: dict[str, int] = defaultdict(int)
        for ev in by_rank:
            eid = str(ev.get("event_id", ""))
            if eid in picked_ids:
                continue
            m_nodes = ev.get("matched_nodes") or []
            if any(node_quota[nid] < per_node_quota for nid in m_nodes):
                picked.append(ev)
                picked_ids.add(eid)
                for nid in m_nodes:
                    node_quota[nid] += 1
                if len(picked) >= max_non_routine:
                    break
        if len(picked) < max_non_routine:
            by_time = sorted(non_routine, key=lambda e: str(e.get("captured_at", "")), reverse=True)
            for ev in by_time:
                eid = str(ev.get("event_id", ""))
                if eid in picked_ids:
                    continue
                picked.append(ev)
                picked_ids.add(eid)
                if len(picked) >= max_non_routine:
                    break
        routine_kept = sorted(
            routine,
            key=lambda e: (float(e.get("impact_weight", 0.0)), str(e.get("captured_at", ""))),
            reverse=True,
        )[:max_routine]
        kept_evs = sorted(
            [*picked, *routine_kept],
            key=lambda e: str(e.get("captured_at", "")),
            reverse=True,
        )

    slim_evs: list[dict[str, Any]] = []
    for ev in kept_evs:
        se = dict(ev)
        # Chain subpage JS renders ev.summary and does not consume raw L2 arrays
        se.pop("l2", None)
        if se.get("title") and se.get("summary") and se["title"] == se["summary"]:
            se.pop("title", None)
        se["source_label"] = human_source_label(str(se.get("source", "")))
        slim_evs.append(se)

    slim_ds = dict(chain_ds)
    slim_ds["events"] = slim_evs
    return slim_ds


def _write_clean(store: JsonlArchiveStore, path: Path, content: str, ctx: str) -> None:
    store.guard.assert_clean(content, context=ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def build_chain_pages(
    store: JsonlArchiveStore,
    chains_payload: list[dict[str, Any]],
    quotes_count: int = 0,
    max_non_routine: int = 260,
    max_routine: int = 40,
) -> dict[str, Any]:
    """Generate `chains.html` directory and per-chain deep explainer sub-pages under `chains/`."""
    generated_at = now_utc8_iso()
    catalog_items = build_chain_catalog_meta(chains_payload)

    catalog_bundle = {
        "schema_version": "chains-catalog-v1",
        "generated_at": generated_at,
        "quotes_count": quotes_count,
        "chains": catalog_items,
    }
    cat_blob = json.dumps(catalog_bundle, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    index_html = _CHAINS_INDEX_TEMPLATE.replace("__CHAINS_CATALOG_DATA__", cat_blob)

    for target in (store.data_dir / "views" / "chains.html", store.data_dir / "docs" / "chains.html"):
        _write_clean(store, target, index_html, ctx="chains_catalog_html")

    # Group siblings by category_id
    by_cat: dict[str, list[dict[str, str]]] = {}
    for item in catalog_items:
        by_cat.setdefault(item["category_id"], []).append(
            {
                "id": item["id"],
                "icon": item["icon"],
                "short_name": item["short_name"],
            }
        )

    written_ids: list[str] = []
    for chain_ds in chains_payload:
        cid = str(chain_ds["id"])
        cat_id = str(chain_ds.get("category_id", "general"))
        slim_chain = _slim_chain_for_subpage(
            chain_ds,
            max_non_routine=max_non_routine,
            max_routine=max_routine,
        )
        page_payload = {
            "schema_version": "chain-subpage-v1",
            "generated_at": generated_at,
            "siblings": by_cat.get(cat_id, []),
            "chain": slim_chain,
        }
        page_blob = json.dumps(page_payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        title = str(chain_ds.get("short_name") or chain_ds.get("name") or cid)
        sub_html = (
            _CHAIN_SUBPAGE_TEMPLATE.replace("__CHAIN_PAGE_TITLE__", title)
            .replace("__CHAIN_PAGE_DATA__", page_blob)
        )
        for root_dir in (store.data_dir / "views" / "chains", store.data_dir / "docs" / "chains"):
            _write_clean(store, root_dir / f"{cid}.html", sub_html, ctx=f"chain_subpage:{cid}")
        written_ids.append(cid)

    # Prune stale removed chain sub-pages
    valid_names = {f"{cid}.html" for cid in written_ids}
    for root_dir in (store.data_dir / "views" / "chains", store.data_dir / "docs" / "chains"):
        if root_dir.is_dir():
            for old_f in root_dir.glob("*.html"):
                if old_f.name not in valid_names:
                    old_f.unlink(missing_ok=True)

    return {
        "chains_index": str(store.data_dir / "docs" / "chains.html"),
        "subpages_count": len(written_ids),
        "subpage_ids": written_ids,
        "catalog_items": catalog_items,
    }
