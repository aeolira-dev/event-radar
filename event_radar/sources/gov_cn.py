"""Official China State Council (gov.cn) JSON policy feed adapter (pure stdlib)."""

from __future__ import annotations

import json

from event_radar.models import RawFeedItem
from event_radar.sources.base import BaseSourceAdapter


class GovCnPolicyAdapter(BaseSourceAdapter):
    """Fetch official China State Council policy JSON feeds (e.g. ZUIXINZHENGCE.json / pushinfo.json)."""

    def fetch(self) -> list[RawFeedItem]:
        headers = self._headers(
            {
                "Accept": "application/json, text/plain, */*",
                "Referer": "https://www.gov.cn/zhengce/",
            }
        )
        raw_bytes = self.http_fetch(self.config.url, headers, None, self.config.timeout_sec)
        payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        records = payload if isinstance(payload, list) else payload.get("data", [])
        if not isinstance(records, list):
            return []

        include_kws = [str(k).strip() for k in self.config.extra.get("include_keywords", []) if str(k).strip()]
        exclude_kws = [str(k).strip() for k in self.config.extra.get("exclude_keywords", []) if str(k).strip()]

        items: list[RawFeedItem] = []
        for entry in records:
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("TITLE") or entry.get("title") or "").strip()
            url = str(entry.get("URL") or entry.get("link") or entry.get("url") or "").strip()
            if not title or not url:
                continue
            if url.startswith("//"):
                url = "https:" + url
            elif url.startswith("/"):
                url = "https://www.gov.cn" + url

            subtitle = str(entry.get("SUB_TITLE") or entry.get("description") or "").strip()
            combined = f"{title} {subtitle}"
            if exclude_kws and any(kw in combined for kw in exclude_kws):
                continue
            if include_kws and not any(kw in combined for kw in include_kws):
                continue

            pub_raw = str(entry.get("DOCRELPUBTIME") or entry.get("pubDate") or "").strip()
            # Date-only strings like '2026-12-09' become midday Beijing time (preserving PIT date)
            if len(pub_raw) == 10 and pub_raw[4] == "-" and pub_raw[7] == "-":
                pub_raw = f"{pub_raw}T09:00:00+08:00"

            snippet = subtitle if (subtitle and subtitle != title) else f"中国政府网官方政策文件：{title}"
            items.append(
                RawFeedItem(
                    source=self.config.id,
                    url=url,
                    title=title,
                    snippet=snippet,
                    published_at=pub_raw or None,
                    lang=self.config.lang,
                    origin_market_hint=self.config.origin_market,
                    metadata={"author": str(entry.get("author") or "中国政府网")},
                )
            )
            if len(items) >= self.config.max_items:
                break

        return items
