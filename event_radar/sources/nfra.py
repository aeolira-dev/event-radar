"""Official NFRA (国家金融监督管理总局) JSON policy & regulatory news adapter (pure stdlib)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from event_radar.models import RawFeedItem
from event_radar.sources.base import BaseSourceAdapter

_BJT = timezone(timedelta(hours=8))
_DEFAULT_API = "https://www.nfra.gov.cn/cbircweb/DocInfo/SelectDocByItemIdAndChild"
_DETAIL_BASE = "https://www.nfra.gov.cn/cn/view/pages/ItemDetail.html"
_DT_FULL_RE = re.compile(r"(20\d{2})-(\d{2})-(\d{2})(?:\s+(\d{2}):(\d{2})(?::(\d{2}))?)?")


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _parse_nfra_pub(raw_date: str) -> tuple[datetime | None, str | None]:
    m = _DT_FULL_RE.search(str(raw_date or "").strip())
    if not m:
        return None, None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    hh = int(m.group(4)) if m.group(4) else 9
    mm = int(m.group(5)) if m.group(5) else 0
    ss = int(m.group(6)) if m.group(6) else 0
    try:
        dt = datetime(y, mo, d, hh, mm, ss, tzinfo=_BJT)
    except ValueError:
        return None, None
    return dt, dt.isoformat(timespec="seconds")


class NfraPolicyAdapter(BaseSourceAdapter):
    """Fetch official policy / regulatory items from NFRA's public JSON endpoint.

    Extra config:
    - `item_id`: numeric NFRA channel ID (e.g. `925` for 政策法规, `915` for 监管要闻).
    - `page_size`: rows requested per fetch (default `20`).
    - `author`: display authority name (default `"国家金融监督管理总局"`).
    - `max_age_days`: optional staleness cutoff in Beijing calendar days.
    - `include_keywords` / `exclude_keywords`: optional keyword filters on normalized title.
    """

    def fetch(self) -> list[RawFeedItem]:
        extra = self.config.extra
        item_id = str(extra.get("item_id") or "925").strip()
        page_size = max(1, min(50, int(extra.get("page_size", 20) or 20)))
        author = str(extra.get("author") or "国家金融监督管理总局").strip()
        include_kws = [str(k) for k in extra.get("include_keywords", []) if str(k).strip()]
        exclude_kws = [str(k) for k in extra.get("exclude_keywords", []) if str(k).strip()]
        max_age = int(extra.get("max_age_days", 0) or 0)
        cutoff = datetime.now(_BJT).date() - timedelta(days=max_age) if max_age else None

        base_url = (self.config.url or _DEFAULT_API).strip()
        sep = "&" if "?" in base_url else "?"
        query = urlencode({"itemId": item_id, "pageSize": page_size, "pageIndex": 1})
        url = f"{base_url}{sep}{query}"

        headers = self._headers({"Accept": "application/json,text/plain,*/*"})
        raw = self.http_fetch(url, headers, None, self.config.timeout_sec)
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        rows = ((payload.get("data") or {}).get("rows") or []) if isinstance(payload, dict) else []

        items: list[RawFeedItem] = []
        seen_urls: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = _clean_text(row.get("docTitle") or row.get("docSubtitle") or "")
            if len(title) < 6:
                continue
            if exclude_kws and any(k in title for k in exclude_kws):
                continue
            if include_kws and not any(k in title for k in include_kws):
                continue

            pub_dt, pub_iso = _parse_nfra_pub(str(row.get("publishDate") or row.get("builddate") or ""))
            if cutoff and (pub_dt is None or pub_dt.date() < cutoff):
                continue

            title_link = _clean_text(row.get("titleLink") or "")
            if title_link.startswith(("http://", "https://")):
                doc_url = title_link
            else:
                doc_id = str(row.get("docId") or "").strip()
                row_item_id = str(row.get("itemId") or item_id).strip()
                if not doc_id:
                    continue
                doc_url = f"{_DETAIL_BASE}?docId={doc_id}&itemId={row_item_id}"

            if doc_url in seen_urls:
                continue
            seen_urls.add(doc_url)

            summary = _clean_text(row.get("docSummary") or "")
            snippet = f"{author}官方发布：{summary or title}"[:220]
            items.append(
                RawFeedItem(
                    source=self.config.id,
                    url=doc_url,
                    title=title,
                    snippet=snippet,
                    published_at=pub_iso,
                    lang=self.config.lang,
                    origin_market_hint=self.config.origin_market,
                    metadata={"author": author, "item_id": str(row.get("itemId") or item_id)},
                )
            )
            if len(items) >= self.config.max_items:
                break
        return items
