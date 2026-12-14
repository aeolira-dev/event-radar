"""Deterministic cross-source near-duplicate filter for high-volume flash (快讯) feeds.

The same headline is typically re-published by 3–4 flash wires within minutes. URL / content-hash dedupe cannot
catch these (different URLs, slightly different wording), so they inflated L0 volume, burned per-run LLM budget and
double-counted in views. This filter keeps the first-captured copy (fastest wire wins) and drops later near-identical
copies from *other* flash sources inside a short rolling window. Same-source items are never dropped here (a wire's own
follow-up/update is real information). Pure stdlib, zero LLM.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from event_radar.models import L0Event

_TOKEN_CLEAN_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_ALNUM_RE = re.compile(r"[a-z0-9][a-z0-9.\-]{1,}")
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_WIRE_PREFIX_RE = re.compile(r"^(?:[\u4e00-\u9fff]{2,6}\d{1,2}月\d{1,2}日电[，,]?)")
_GNEWS_OUTLET_SUFFIX_RE = re.compile(r"\s+[-–—|]\s+[^-–—|]{2,40}$")

DEFAULT_FLASH_PREFIXES: tuple[str, ...] = ("flash:",)
DEFAULT_AGGREGATOR_PREFIXES: tuple[str, ...] = ("flash:", "rss:gnews_")
SAME_SOURCE_AGGREGATOR_PREFIXES: tuple[str, ...] = ("rss:gnews_",)


def _shingles(text: str) -> set[str]:
    lowered = text.lower()
    cleaned = _TOKEN_CLEAN_RE.sub("", lowered)
    cjk = [ch for ch in cleaned if "\u4e00" <= ch <= "\u9fff"]
    out = {cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1)}
    out.update(_ALNUM_RE.findall(lowered))
    if not out and cleaned:
        out.add(cleaned)
    return out


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return inter / len(a | b) if inter else 0.0


def _clean_headline(ev: L0Event) -> str:
    title = (ev.title or "").strip()
    if ev.source.startswith("rss:gnews_"):
        title = _GNEWS_OUTLET_SUFFIX_RE.sub("", title).strip() or title
    return title


def _text_of(ev: L0Event) -> str:
    title = _clean_headline(ev)
    if ev.source.startswith("rss:gnews_"):
        # Google News RSS snippets often repeat outlet lists/HTML titles; headline is cleaner for cross-outlet matching
        return title
    body = _WIRE_PREFIX_RE.sub("", (ev.snippet or "").strip())
    return f"{title} {body[:120]}"


def _numbers(text: str) -> set[str]:
    return {n.rstrip("0").rstrip(".") if "." in n else n for n in _NUM_RE.findall(text)}


def _parse_ts(iso_str: str) -> datetime | None:
    try:
        return datetime.fromisoformat(iso_str)
    except (TypeError, ValueError):
        return None


@dataclass(slots=True)
class _Seen:
    source: str
    ts: datetime | None
    shingles: set[str]
    numbers: set[str]


def filter_flash_near_duplicates(
    candidates: Sequence[L0Event],
    recent: Iterable[L0Event] = (),
    *,
    threshold: float = 0.6,
    window_hours: float = 6.0,
    prefixes: tuple[str, ...] = DEFAULT_FLASH_PREFIXES,
    same_source_prefixes: tuple[str, ...] = SAME_SOURCE_AGGREGATOR_PREFIXES,
) -> tuple[list[L0Event], list[tuple[L0Event, str]]]:
    """Return (kept, dropped) where dropped items are ``(event, matched_source)`` pairs.

    A candidate matching ``prefixes`` is dropped when an already-archived (``recent``) or earlier in-batch item
    within ``window_hours`` has shingle Jaccard >= ``threshold`` AND every number in the candidate title also
    appears in the earlier item (guards template headlines that differ only by figures).
    Same-source items are preserved for wires (e.g. ``flash:cls`` own follow-ups), while multi-outlet aggregators
    matching ``same_source_prefixes`` (e.g. ``rss:gnews_*``) also collapse near-identical reprints across outlets.
    """
    window = timedelta(hours=window_hours)

    def is_managed(source: str) -> bool:
        return any(source.startswith(p) for p in prefixes)

    def allow_same_source(source: str) -> bool:
        return any(source.startswith(p) for p in same_source_prefixes)

    seen: list[_Seen] = []
    archived_ids: set[str] = set()
    for ev in recent:
        archived_ids.add(ev.event_id)
        if not is_managed(ev.source):
            continue
        text = _text_of(ev)
        seen.append(_Seen(ev.source, _parse_ts(ev.captured_at), _shingles(text), _numbers(text)))

    ordered = sorted(
        enumerate(candidates),
        key=lambda pair: (pair[1].published_at or pair[1].captured_at or "", pair[0]),
    )
    drop_idx: dict[int, str] = {}
    for idx, ev in ordered:
        if not is_managed(ev.source) or ev.event_id in archived_ids:
            continue  # already-archived ids are left to the exact L0 dedupe in append_l0
        text = _text_of(ev)
        sh = _shingles(text)
        title_nums = _numbers(_clean_headline(ev))
        ts = _parse_ts(ev.captured_at)
        same_ok = allow_same_source(ev.source)
        matched: str | None = None
        for prev in seen:
            if prev.source == ev.source and not same_ok:
                continue
            if ts is not None and prev.ts is not None and abs(ts - prev.ts) > window:
                continue
            if title_nums and not title_nums <= prev.numbers:
                continue
            if _jaccard(sh, prev.shingles) >= threshold:
                matched = prev.source
                break
        if matched is not None:
            drop_idx[idx] = matched
            continue
        seen.append(_Seen(ev.source, ts, sh, _numbers(text)))

    kept = [ev for i, ev in enumerate(candidates) if i not in drop_idx]
    dropped = [(candidates[i], src) for i, src in sorted(drop_idx.items())]
    return kept, dropped
