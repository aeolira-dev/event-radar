"""Generic official-site HTML list-page adapter (pure stdlib regex; for ministries without RSS/JSON)."""

from __future__ import annotations

import html
import re
import urllib.error
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin

from event_radar.models import RawFeedItem
from event_radar.sources.base import BaseSourceAdapter

_ANCHOR_RE = re.compile(r"<a\s+([^>]*?)>(.*?)</a>(?=(.{0,260}))", re.I | re.S)
_HREF_RE = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)
_TITLE_ATTR_RE = re.compile(r"""title\s*=\s*(?:"([^"]+)"|'([^']+)')""", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_DATE_RE = re.compile(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})")
_MMDD_DATE_RE = re.compile(r"(?<!\d)(0?[1-9]|1[0-2])[-/.](0?[1-9]|[12]\d|3[01])(?!\d)")
_URL_DATE_RES = (
    re.compile(r"t(20\d{2})(\d{2})(\d{2})_"),  # ndrc / mof / mee / stats style: t20261201_123.html
    re.compile(r"/(20\d{2})/(\d{1,2})/(\d{1,2})/"),  # nhsa style: /art/2026/11/14/
    re.compile(r"/(20\d{2})/(\d{2})(\d{2})/"),  # safe style: /safe/2026/0929/
    re.compile(r"/(20\d{2})(\d{2})(\d{2})\d{6,}(?:_pc\.html|/index\.html)"),  # nda & pbc_omo style
)
_BJT = timezone(timedelta(hours=8))


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(_TAG_RE.sub("", text))).strip()


def _resolve_mmdd_date(mo: int, d: int, today_bjt: date) -> date | None:
    """Resolve an MM-DD list timestamp to the latest valid Beijing date <= today (+2d tolerance)."""
    for yr in (today_bjt.year, today_bjt.year - 1):
        try:
            cand = date(yr, mo, d)
        except ValueError:
            continue
        if cand <= today_bjt + timedelta(days=2):
            return cand
    return None


class HtmlListAdapter(BaseSourceAdapter):
    """Scrape `<a href>title</a> ... date` rows from an official list page.

    Extra config: `link_pattern` (regex a href must match), `base_url`, `author`,
    `max_age_days` (drop older rows; rows without any date are dropped when set),
    `allow_mmdd_date` (opt-in MM-DD parsing for feeds like CSRC news that omit YYYY),
    `include_keywords` / `exclude_keywords`, `encoding`.
    Supports `{year}` placeholder in `url` / `base_url` with graceful prior-year fallback.
    """

    def fetch(self) -> list[RawFeedItem]:
        today_bjt = datetime.now(_BJT).date()
        headers = self._headers({"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
        raw_url = self.config.url
        resolved_year = today_bjt.year
        fetch_url = raw_url.replace("{year}", str(resolved_year))
        try:
            raw = self.http_fetch(fetch_url, headers, None, self.config.timeout_sec)
        except urllib.error.HTTPError as exc:
            if "{year}" in raw_url and exc.code == 404:
                resolved_year = today_bjt.year - 1
                fetch_url = raw_url.replace("{year}", str(resolved_year))
                raw = self.http_fetch(fetch_url, headers, None, self.config.timeout_sec)
            else:
                raise
        page = raw.decode(str(self.config.extra.get("encoding", "utf-8")), errors="replace")

        extra = self.config.extra
        link_re = re.compile(str(extra["link_pattern"])) if extra.get("link_pattern") else None
        base = str(extra.get("base_url") or fetch_url).replace("{year}", str(resolved_year))
        author = str(extra.get("author") or "官方网站")
        include_kws = [str(k) for k in extra.get("include_keywords", []) if str(k).strip()]
        exclude_kws = [str(k) for k in extra.get("exclude_keywords", []) if str(k).strip()]
        allow_mmdd = bool(extra.get("allow_mmdd_date", False))
        max_age = int(extra.get("max_age_days", 0) or 0)
        cutoff = today_bjt - timedelta(days=max_age) if max_age else None

        items: list[RawFeedItem] = []
        seen: set[str] = set()
        for m in _ANCHOR_RE.finditer(page):
            attrs, inner, tail = m.group(1), m.group(2), m.group(3)
            # A row's date must come from its own row: cut the lookahead at the next anchor / row start
            tail = re.split(r"<a\s|<li[\s>]|<tr[\s>]", tail, maxsplit=1, flags=re.I)[0]
            href_m = _HREF_RE.search(attrs)
            if not href_m:
                continue
            href = html.unescape(href_m.group(1)).strip()
            if href.startswith(("javascript:", "#", "mailto:")):
                continue
            url = urljoin(base, href)
            if link_re and not link_re.search(url):
                continue
            if url in seen:
                continue
            tm = _TITLE_ATTR_RE.search(attrs)
            title = _clean((tm.group(1) or tm.group(2)) if tm else inner)
            if len(title) < 6:
                continue
            if exclude_kws and any(k in title for k in exclude_kws):
                continue
            if include_kws and not any(k in title for k in include_kws):
                continue

            clean_tail = _clean(tail)
            dm = _DATE_RE.search(clean_tail)
            for url_re in _URL_DATE_RES:
                if dm:
                    break
                dm = url_re.search(url)
            day: date | None = None
            if dm:
                y, mo, d = (int(x) for x in dm.groups())
                try:
                    day = date(y, mo, d)
                except ValueError:
                    day = None
            elif allow_mmdd:
                mm = _MMDD_DATE_RE.search(clean_tail)
                if mm:
                    day = _resolve_mmdd_date(int(mm.group(1)), int(mm.group(2)), today_bjt)

            pub: str | None = None
            if day is not None:
                if cutoff and day < cutoff:
                    continue
                pub = f"{day.isoformat()}T09:00:00+08:00"

            if cutoff and pub is None:
                continue  # strict PIT: with an age window, undated rows are not trusted
            seen.add(url)
            items.append(
                RawFeedItem(
                    source=self.config.id,
                    url=url,
                    title=title,
                    snippet=f"{author}官方发布：{title}",
                    published_at=pub,
                    lang=self.config.lang,
                    origin_market_hint=self.config.origin_market,
                    metadata={"author": author},
                )
            )
            if len(items) >= self.config.max_items:
                break
        return items
