"""Pure stdlib RSS 2.0 and Atom feed adapter."""

from __future__ import annotations

import html as html_lib
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from urllib.parse import urlparse

from event_radar.models import (
    UTC_PLUS_8,
    RawFeedItem,
    clean_text,
    normalize_timestamp_iso,
    parse_iso_utc8,
    truncate_snippet,
)
from event_radar.sources.base import BaseSourceAdapter

_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style|noscript)[^>]*>.*?</(?:script|style|noscript)>", re.S | re.I)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_P_TAG_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.S | re.I)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ALLOWED_STUB_HOSTS = {
    "www.federalreserve.gov",
    "federalreserve.gov",
    "www.ecb.europa.eu",
    "www.boj.or.jp",
}
_DECISION_PRIORITY_KWS = (
    "target range",
    "federal funds rate",
    "percentage point",
    "basis point",
    "decided to",
    "key ecb interest rate",
    "policy interest rate",
)
_ARTICLE_CONTAINER_RE = re.compile(
    r'(?:<div[^>]+id=["\']article["\'][^>]*>|<article[^>]*>|<main[^>]*>)(.*)',
    re.S | re.I,
)


def _extract_official_stub_excerpt(html_text: str) -> str:
    """Extract a concise (<=240 char) decision excerpt from an official central bank HTML release in memory."""
    raw = _COMMENT_RE.sub(" ", _SCRIPT_STYLE_RE.sub(" ", html_text or ""))
    m = _ARTICLE_CONTAINER_RE.search(raw)
    scoped = m.group(1) if m else raw
    candidates: list[str] = []
    for raw_p in _P_TAG_RE.findall(scoped):
        text = clean_text(html_lib.unescape(_HTML_TAG_RE.sub(" ", raw_p)))
        if len(text) < 45:
            continue
        low = text.lower()
        if low.startswith(("for media inquiries", "for release at", "last update:", "review of monetary policy")):
            continue
        if "share" in low[:20] and "federal open market committee" not in low:
            continue
        candidates.append(text)
    if not candidates:
        return ""
    for para in candidates[:12]:
        low = para.lower()
        if any(kw in low for kw in _DECISION_PRIORITY_KWS):
            return truncate_snippet(para)
    return truncate_snippet(candidates[0])


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


_XML_INVALID_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_XML_BARE_AMP_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")
_LENIENT_ITEM_RE = re.compile(r"<(?:item|entry)\b[^>]*>(.*?)</(?:item|entry)>", re.S | re.I)
_LENIENT_CDATA_RE = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.S)


def _strip_cdata_and_unescape(raw: str) -> str:
    text = _LENIENT_CDATA_RE.sub(lambda m: m.group(1), raw or "")
    return html_lib.unescape(text)


def _extract_tag_text(block: str, *tag_names: str) -> str:
    for name in tag_names:
        m = re.search(rf"<{name}\b[^>]*>(.*?)</{name}>", block, re.S | re.I)
        if m and m.group(1).strip():
            return _strip_cdata_and_unescape(m.group(1)).strip()
    return ""


def _parse_rss_lenient(
    xml_bytes: bytes,
    source_id: str,
    origin_market: str = "US_tech",
    lang: str = "en",
) -> list[RawFeedItem]:
    """Pure-stdlib regex fallback for malformed RSS/Atom feeds (e.g. unescaped HTML tags inside description)."""
    text = xml_bytes.lstrip(b"\xef\xbb\xbf").decode("utf-8", errors="replace")
    blocks = _LENIENT_ITEM_RE.findall(text)
    if not blocks:
        return []
    items: list[RawFeedItem] = []
    for block in blocks:
        title = clean_text(_extract_tag_text(block, "title"))
        url = _extract_tag_text(block, "link")
        if not url:
            m_href = re.search(r'<link\b[^>]*href=["\']([^"\']+)["\']', block, re.I)
            if m_href:
                url = html_lib.unescape(m_href.group(1)).strip()
        if not url:
            guid = _extract_tag_text(block, "guid")
            if guid.startswith(("http://", "https://")):
                url = guid
        desc = clean_text(_extract_tag_text(block, "description", "summary", "content:encoded", "content"))
        pub_date = _extract_tag_text(block, "pubDate", "published", "updated", "dc:date")
        if title and url:
            items.append(
                RawFeedItem(
                    source=source_id,
                    url=url,
                    title=title,
                    snippet=desc or title,
                    published_at=pub_date or None,
                    lang=lang,
                    origin_market_hint=origin_market,
                    media_urls=[],
                    raw_fulltext=desc,
                )
            )
    return items


def _sanitize_xml_bytes(xml_bytes: bytes) -> bytes:
    """Repair common RSS/Atom XML defects (control chars, bare `&`, BOM) using pure stdlib."""
    text = xml_bytes.lstrip(b"\xef\xbb\xbf").decode("utf-8", errors="replace").strip()
    text = _XML_INVALID_CTRL_RE.sub("", text)
    text = _XML_BARE_AMP_RE.sub("&amp;", text)
    return text.encode("utf-8")


def parse_rss_or_atom(
    xml_bytes: bytes,
    source_id: str,
    origin_market: str = "US_tech",
    lang: str = "en",
) -> list[RawFeedItem]:
    """Parse RSS 2.0 or Atom XML bytes into RawFeedItems using pure stdlib ElementTree with lenient fallback."""
    cleaned_xml = xml_bytes.lstrip(b"\xef\xbb\xbf").strip()
    try:
        root = ET.fromstring(cleaned_xml)
    except ET.ParseError:
        try:
            root = ET.fromstring(_sanitize_xml_bytes(cleaned_xml))
        except ET.ParseError:
            lenient = _parse_rss_lenient(
                cleaned_xml,
                source_id=source_id,
                origin_market=origin_market,
                lang=lang,
            )
            if lenient:
                return lenient
            raise
    root_name = _local_name(root.tag)
    items: list[RawFeedItem] = []

    if root_name == "feed":
        # Atom feed
        for entry in root:
            if _local_name(entry.tag) != "entry":
                continue
            title = ""
            url = ""
            summary = ""
            published = ""
            media_urls: list[str] = []

            for child in entry:
                cname = _local_name(child.tag)
                if cname == "title" and child.text:
                    title = clean_text(child.text)
                elif cname == "link":
                    href = child.attrib.get("href", "").strip()
                    rel = child.attrib.get("rel", "alternate").lower()
                    if rel == "enclosure" and href:
                        media_urls.append(href)
                    elif href and (not url or rel == "alternate"):
                        url = href
                elif cname in ("summary", "content") and child.text and not summary:
                    summary = clean_text(child.text)
                elif cname in ("published", "updated") and child.text and not published:
                    published = child.text.strip()
                elif cname in ("content", "thumbnail") and child.attrib.get("url"):
                    media_urls.append(child.attrib["url"].strip())

            if title and url:
                items.append(
                    RawFeedItem(
                        source=source_id,
                        url=url,
                        title=title,
                        snippet=summary or title,
                        published_at=published or None,
                        lang=lang,
                        origin_market_hint=origin_market,
                        media_urls=media_urls,
                        raw_fulltext=summary,
                    )
                )
        return items

    # RSS 2.0 / RDF
    for elem in root.iter():
        if _local_name(elem.tag) != "item":
            continue
        title = ""
        url = ""
        desc = ""
        pub_date = ""
        media_urls = []

        for child in elem:
            cname = _local_name(child.tag)
            if cname == "title" and child.text:
                title = clean_text(child.text)
            elif cname == "link" and child.text and not url:
                url = child.text.strip()
            elif cname == "guid" and child.text and not url and child.text.strip().startswith(("http://", "https://")):
                url = child.text.strip()
            elif cname in ("description", "encoded") and child.text:
                if cname == "description" or not desc:
                    desc = clean_text(child.text)
            elif cname in ("pubdate", "date", "published", "updated") and child.text and not pub_date:
                pub_date = child.text.strip()
            elif cname in ("enclosure", "content", "thumbnail"):
                m_url = child.attrib.get("url", "").strip()
                if m_url:
                    media_urls.append(m_url)

        if title and url:
            items.append(
                RawFeedItem(
                    source=source_id,
                    url=url,
                    title=title,
                    snippet=desc or title,
                    published_at=pub_date or None,
                    lang=lang,
                    origin_market_hint=origin_market,
                    media_urls=media_urls,
                    raw_fulltext=desc,
                )
            )
    return items


class RssSourceAdapter(BaseSourceAdapter):
    """Fetches and parses an RSS 2.0 or Atom feed."""

    def _maybe_enrich_official_stubs(self, items: list[RawFeedItem]) -> None:
        if not bool(self.config.extra.get("enrich_stub_snippet", False)):
            return
        max_fetch = int(self.config.extra.get("enrich_stub_max_items", 2))
        now_utc = datetime.now(UTC)
        now_iso = now_utc.isoformat()
        enriched = 0
        for item in items:
            if enriched >= max_fetch:
                break
            snip = clean_text(item.snippet or "")
            title = clean_text(item.title or "")
            if snip.lower() != title.lower() and len(snip) >= 75:
                continue
            host = (urlparse(item.url).hostname or "").lower()
            if host not in _ALLOWED_STUB_HOSTS:
                continue
            if item.published_at:
                try:
                    pub_dt = parse_iso_utc8(
                        normalize_timestamp_iso(
                            item.published_at,
                            now_iso,
                            default_tz=UTC if item.lang == "en" else UTC_PLUS_8,
                        )
                    )
                    if (now_utc - pub_dt.astimezone(UTC)).total_seconds() > 72 * 3600:
                        continue
                except Exception:
                    pass
            try:
                page_bytes = self.http_fetch(
                    item.url,
                    self._headers({"Accept": "text/html,application/xhtml+xml"}),
                    None,
                    min(6, self.config.timeout_sec),
                )
                excerpt = _extract_official_stub_excerpt(
                    page_bytes.decode("utf-8", errors="replace")
                )
                if excerpt:
                    item.snippet = excerpt
                    item.raw_fulltext = ""
                    enriched += 1
            except Exception:
                continue

    def _filter_max_age_hours(self, items: list[RawFeedItem]) -> list[RawFeedItem]:
        max_age = self.config.extra.get("max_age_hours")
        if not max_age:
            return items
        try:
            limit_sec = float(max_age) * 3600.0
        except (TypeError, ValueError):
            return items
        if limit_sec <= 0:
            return items
        now_utc = datetime.now(UTC)
        now_iso = now_utc.isoformat()
        kept: list[RawFeedItem] = []
        for item in items:
            if not item.published_at:
                kept.append(item)
                continue
            try:
                pub_dt = parse_iso_utc8(
                    normalize_timestamp_iso(
                        item.published_at,
                        now_iso,
                        default_tz=UTC if item.lang == "en" else UTC_PLUS_8,
                    )
                )
                age_sec = (now_utc - pub_dt.astimezone(UTC)).total_seconds()
                if age_sec <= limit_sec:
                    kept.append(item)
            except Exception:
                kept.append(item)
        return kept

    def _filter_keywords(self, items: list[RawFeedItem]) -> list[RawFeedItem]:
        include_kws = [
            str(k).strip().lower()
            for k in self.config.extra.get("include_keywords", [])
            if str(k).strip()
        ]
        exclude_kws = [
            str(k).strip().lower()
            for k in self.config.extra.get("exclude_keywords", [])
            if str(k).strip()
        ]
        exclude_res = [
            re.compile(str(pat), re.IGNORECASE)
            for pat in self.config.extra.get("exclude_regex", [])
            if str(pat).strip()
        ]
        if not include_kws and not exclude_kws and not exclude_res:
            return items
        kept: list[RawFeedItem] = []
        for item in items:
            raw_hay = f"{item.title} {item.snippet}"
            hay = raw_hay.lower()
            if exclude_kws and any(kw in hay for kw in exclude_kws):
                continue
            if exclude_res and any(rx.search(raw_hay) for rx in exclude_res):
                continue
            if include_kws and not any(kw in hay for kw in include_kws):
                continue
            kept.append(item)
        return kept

    def fetch(self) -> list[RawFeedItem]:
        extra_headers: dict[str, str] = {
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml"
        }
        custom_headers = self.config.extra.get("headers")
        if isinstance(custom_headers, dict):
            for k, v in custom_headers.items():
                extra_headers[str(k)] = str(v)

        raw_bytes = self.http_fetch(
            self.config.url,
            self._headers(extra_headers),
            None,
            self.config.timeout_sec,
        )
        items = parse_rss_or_atom(
            xml_bytes=raw_bytes,
            source_id=self.config.id,
            origin_market=self.config.origin_market,
            lang=self.config.lang,
        )
        items = self._filter_max_age_hours(items)
        items = self._filter_keywords(items)
        self._maybe_enrich_official_stubs(items)
        return items
