"""Optional Tushare news adapter using pure stdlib urllib.request (skips cleanly if token unset)."""

from __future__ import annotations

import json
import os
from datetime import timedelta

from event_radar.models import RawFeedItem, clean_text, now_utc8
from event_radar.sources.base import BaseSourceAdapter, SourceSkippedError


def parse_tushare_news_payload(
    payload_bytes: bytes,
    source_id: str,
    src_name: str = "cls",
    lang: str = "zh",
) -> list[RawFeedItem]:
    """Parse Tushare HTTP API tabular response (`fields` + `items`) into RawFeedItems."""
    data = json.loads(payload_bytes.decode("utf-8"))
    if data.get("code") not in (0, None):
        raise RuntimeError(f"Tushare API error code={data.get('code')}: {data.get('msg')}")

    table = data.get("data") or {}
    fields = table.get("fields") or []
    rows = table.get("items") or []
    idx = {name: i for i, name in enumerate(fields)}

    items: list[RawFeedItem] = []
    for row in rows:
        dt_val = str(row[idx["datetime"]]) if "datetime" in idx and row[idx["datetime"]] else ""
        title_val = clean_text(str(row[idx["title"]] or "")) if "title" in idx else ""
        content_val = clean_text(str(row[idx["content"]] or "")) if "content" in idx else ""
        if not title_val and content_val:
            title_val = content_val[:80]
        if not title_val:
            continue

        # Tushare news does not always include a canonical web URL; create deterministic reference URL
        url_val = f"https://tushare.pro/news/{src_name}/{dt_val.replace(' ', 'T')}"
        items.append(
            RawFeedItem(
                source=source_id,
                url=url_val,
                title=title_val,
                snippet=content_val or title_val,
                published_at=dt_val or None,
                lang=lang,
                origin_market_hint="A_share",
                raw_fulltext=content_val,
            )
        )
    return items


class TushareNewsAdapter(BaseSourceAdapter):
    """Optional adapter activated only when TUSHARE_RAW_TOKEN or TUSHARE_TOKEN is present."""

    def fetch(self) -> list[RawFeedItem]:
        token = (
            os.environ.get("TUSHARE_RAW_TOKEN", "").strip()
            or os.environ.get("TUSHARE_TOKEN", "").strip()
        )
        if not token:
            raise SourceSkippedError("TUSHARE_TOKEN not configured; skipping optional tushare_news")

        src_name = str(self.config.extra.get("tushare_src", "cls"))
        end_dt = now_utc8()
        start_dt = end_dt - timedelta(hours=2)
        payload = json.dumps(
            {
                "api_name": "news",
                "token": token,
                "params": {
                    "src": src_name,
                    "start_date": start_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "end_date": end_dt.strftime("%Y-%m-%d %H:%M:%S"),
                },
                "fields": "datetime,content,title,channels",
            }
        ).encode("utf-8")

        raw_bytes = self.http_fetch(
            self.config.url,
            self._headers({"Content-Type": "application/json"}),
            payload,
            self.config.timeout_sec,
        )
        return parse_tushare_news_payload(
            raw_bytes,
            source_id=self.config.id,
            src_name=src_name,
            lang=self.config.lang,
        )
