"""Pure stdlib RSS 2.0 and Atom feed adapter."""

from __future__ import annotations

import xml.etree.ElementTree as ET

from event_radar.models import RawFeedItem, clean_text
from event_radar.sources.base import BaseSourceAdapter


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def parse_rss_or_atom(
    xml_bytes: bytes,
    source_id: str,
    origin_market: str = "US_tech",
    lang: str = "en",
) -> list[RawFeedItem]:
    """Parse RSS 2.0 or Atom XML bytes into RawFeedItems using pure stdlib ElementTree."""
    cleaned_xml = xml_bytes.lstrip(b"\xef\xbb\xbf").strip()
    root = ET.fromstring(cleaned_xml)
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
        return parse_rss_or_atom(
            xml_bytes=raw_bytes,
            source_id=self.config.id,
            origin_market=self.config.origin_market,
            lang=self.config.lang,
        )
