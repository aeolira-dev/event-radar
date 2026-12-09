"""Public 7x24 A-share financial flash news adapters (Eastmoney, Sina, CLS — toggleable & isolated)."""

from __future__ import annotations

import json

from event_radar.models import RawFeedItem, clean_text
from event_radar.sources.base import BaseSourceAdapter


def parse_eastmoney_flash(payload_bytes: bytes, source_id: str, lang: str = "zh") -> list[RawFeedItem]:
    """Parse Eastmoney 7x24 fast news JSON payload."""
    data = json.loads(payload_bytes.decode("utf-8"))
    rows = (data.get("data") or {}).get("fastNewsList") or []
    items: list[RawFeedItem] = []

    for row in rows:
        if not isinstance(row, dict):
            continue
        code = str(row.get("code") or "").strip()
        title = clean_text(str(row.get("title") or ""))
        summary = clean_text(str(row.get("summary") or ""))
        if not title and summary:
            title = summary[:80]
        if not title:
            continue
        url = str(row.get("url") or "").strip()
        if not url and code:
            url = f"https://finance.eastmoney.com/a/{code}.html"
        if not url:
            continue

        items.append(
            RawFeedItem(
                source=source_id,
                url=url,
                title=title,
                snippet=summary or title,
                published_at=row.get("showTime"),
                lang=lang,
                origin_market_hint="A_share",
                raw_fulltext=summary,
            )
        )
    return items


def parse_sina_flash(payload_bytes: bytes, source_id: str, lang: str = "zh") -> list[RawFeedItem]:
    """Parse Sina Finance 7x24 zhibo JSON payload."""
    data = json.loads(payload_bytes.decode("utf-8"))
    rows = (((data.get("result") or {}).get("data") or {}).get("feed") or {}).get("list") or []
    items: list[RawFeedItem] = []

    for row in rows:
        if not isinstance(row, dict):
            continue
        item_id = str(row.get("id") or "").strip()
        rich_text = clean_text(str(row.get("rich_text") or ""))
        if not rich_text:
            continue
        # Extract bracketed headline if present like 【标题】正文...
        title = rich_text[:80]
        if rich_text.startswith("【") and "】" in rich_text:
            end_idx = rich_text.find("】")
            candidate = rich_text[1:end_idx].strip()
            if len(candidate) >= 4:
                title = candidate

        docurl = str(row.get("docurl") or "").strip()
        if not docurl and item_id:
            docurl = f"https://finance.sina.com.cn/7x24/{item_id}.shtml"
        if not docurl:
            continue

        items.append(
            RawFeedItem(
                source=source_id,
                url=docurl,
                title=title,
                snippet=rich_text,
                published_at=row.get("create_time"),
                lang=lang,
                origin_market_hint="A_share",
                raw_fulltext=rich_text,
            )
        )
    return items


def parse_cls_telegraph(payload_bytes: bytes, source_id: str, lang: str = "zh") -> list[RawFeedItem]:
    """Parse Cailianpress (财联社) public telegraph JSON payload."""
    data = json.loads(payload_bytes.decode("utf-8"))
    rows = (data.get("data") or {}).get("roll_data") or []
    items: list[RawFeedItem] = []

    for row in rows:
        if not isinstance(row, dict):
            continue
        item_id = str(row.get("id") or "").strip()
        title = clean_text(str(row.get("title") or ""))
        content = clean_text(str(row.get("content") or row.get("brief") or ""))
        if not title and content:
            title = content[:80]
        if not title:
            continue
        share_url = str(row.get("shareurl") or "").strip()
        if not share_url and item_id:
            share_url = f"https://www.cls.cn/detail/{item_id}"
        if not share_url:
            continue

        items.append(
            RawFeedItem(
                source=source_id,
                url=share_url,
                title=title,
                snippet=content or title,
                published_at=row.get("ctime"),
                lang=lang,
                origin_market_hint="A_share",
                raw_fulltext=content,
            )
        )
    return items


class EastmoneyFlashAdapter(BaseSourceAdapter):
    """Fetches Eastmoney 7x24 public financial flash stream."""

    def fetch(self) -> list[RawFeedItem]:
        raw_bytes = self.http_fetch(
            self.config.url,
            self._headers({"Accept": "application/json"}),
            None,
            self.config.timeout_sec,
        )
        return parse_eastmoney_flash(raw_bytes, source_id=self.config.id, lang=self.config.lang)


class SinaFlashAdapter(BaseSourceAdapter):
    """Fetches Sina Finance 7x24 public live stream."""

    def fetch(self) -> list[RawFeedItem]:
        raw_bytes = self.http_fetch(
            self.config.url,
            self._headers({"Accept": "application/json", "Referer": "https://finance.sina.com.cn/7x24/"}),
            None,
            self.config.timeout_sec,
        )
        return parse_sina_flash(raw_bytes, source_id=self.config.id, lang=self.config.lang)


class ClsFlashAdapter(BaseSourceAdapter):
    """Fetches Cailianpress (财联社) 7x24 public telegraph stream."""

    def fetch(self) -> list[RawFeedItem]:
        raw_bytes = self.http_fetch(
            self.config.url,
            self._headers({"Accept": "application/json", "Referer": "https://www.cls.cn/telegraph"}),
            None,
            self.config.timeout_sec,
        )
        return parse_cls_telegraph(raw_bytes, source_id=self.config.id, lang=self.config.lang)
