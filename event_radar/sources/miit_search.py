"""MIIT (工信部) official policy-document search API adapter (pure stdlib).

The ministry's list pages are JS-rendered; their data comes from a public JSON
search endpoint (`search-front-server/api/search/info`). Extra config:
`website_id`, `cateid`, `page_size`, `base_url`, `author`, `max_age_days`,
`include_keywords`, `exclude_keywords`.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urljoin

from event_radar.models import RawFeedItem
from event_radar.sources.base import BaseSourceAdapter

_BJT = timezone(timedelta(hours=8))
_SELECT = "title,content,deploytime,url,cdate,publishtime,columnname,filenumbername,publishgroupname"
_SORT = '[{"name":"deploytime","type":"desc"}]'


class MiitSearchAdapter(BaseSourceAdapter):
    def fetch(self) -> list[RawFeedItem]:
        extra = self.config.extra
        base = str(extra.get("base_url") or "https://www.miit.gov.cn/")
        query = (
            f"websiteid={extra.get('website_id', '110000000000000')}&scope=basic&q=&pg={int(extra.get('page_size', 20))}"
            f"&cateid={extra.get('cateid', 51)}&pos=title_text,infocontent,webid&dateField=deploytime"
            f"&selectFields={_SELECT}&group=distinct&level=6&sortFields={quote(_SORT)}&p=1"
        )
        sep = "&" if "?" in self.config.url else "?"
        headers = self._headers({"Accept": "application/json, */*", "Referer": base})
        raw = self.http_fetch(f"{self.config.url}{sep}{query}", headers, None, self.config.timeout_sec)
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        if not payload.get("success"):
            raise RuntimeError(f"MIIT search API error: {payload.get('message')}")
        results = ((payload.get("data") or {}).get("searchResult") or {}).get("dataResults") or []

        author = str(extra.get("author") or "工业和信息化部")
        include_kws = [str(k) for k in extra.get("include_keywords", []) if str(k).strip()]
        exclude_kws = [str(k) for k in extra.get("exclude_keywords", []) if str(k).strip()]
        max_age = int(extra.get("max_age_days", 0) or 0)
        cutoff = datetime.now(_BJT) - timedelta(days=max_age) if max_age else None

        items: list[RawFeedItem] = []
        for group in results:
            for row in group.get("groupData") or []:
                d = row.get("data") or {}
                title = str(d.get("title") or "").strip()
                url = str(d.get("url") or "").strip()
                if not title or not url:
                    continue
                if exclude_kws and any(k in title for k in exclude_kws):
                    continue
                if include_kws and not any(k in title for k in include_kws):
                    continue
                pub = None
                for key in ("publishtime", "deploytime", "cdate"):
                    try:
                        pub_dt = datetime.fromtimestamp(int(d[key]) / 1000, _BJT)
                    except (KeyError, TypeError, ValueError, OSError):
                        continue
                    pub = pub_dt.isoformat(timespec="seconds")
                    break
                if cutoff and pub and datetime.fromisoformat(pub) < cutoff:
                    continue
                column = str(d.get("columnname") or "").strip()
                items.append(
                    RawFeedItem(
                        source=self.config.id,
                        url=urljoin(base, url),
                        title=title,
                        snippet=f"{author}官方发布{'（' + column + '）' if column else ''}：{title}",
                        published_at=pub,
                        lang=self.config.lang,
                        origin_market_hint=self.config.origin_market,
                        metadata={"author": author},
                    )
                )
                if len(items) >= self.config.max_items:
                    return items
        return items
