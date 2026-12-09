"""Optional DeepSeek official Search API adapter (POST https://api.deepseek.com/v1/tools/search)."""

from __future__ import annotations

import json
import os

from event_radar.models import RawFeedItem, clean_text, now_utc8
from event_radar.sources.base import BaseSourceAdapter, SourceSkippedError


def parse_deepseek_search_payload(
    payload_bytes: bytes,
    source_id: str,
    origin_market: str = "A_share",
    lang: str = "zh",
    min_authority: int = 2,
    min_rerank_score: float = 1.5,
) -> list[RawFeedItem]:
    """Parse DeepSeek Search API JSON response into high-authority RawFeedItems."""
    data = json.loads(payload_bytes.decode("utf-8"))
    results = data.get("results") or []
    items: list[RawFeedItem] = []

    for row in results:
        if not isinstance(row, dict):
            continue
        authority = int(row.get("authority", -1))
        rerank_score = float(row.get("rerank_score", 0.0))
        if authority != -1 and authority < min_authority:
            continue
        if rerank_score < min_rerank_score:
            continue

        title = clean_text(str(row.get("title") or ""))
        url = str(row.get("url") or "").strip()
        if not title or not url:
            continue

        snippet = clean_text(str(row.get("snippet") or row.get("summary") or title))
        summary = clean_text(str(row.get("summary") or snippet))
        detected_lang = "en" if all(ord(ch) < 128 for ch in title[:40] if ch.isalpha()) and any(ch.isalpha() for ch in title[:40]) else lang

        items.append(
            RawFeedItem(
                source=source_id,
                url=url,
                title=title,
                snippet=snippet,
                published_at=row.get("date"),
                lang=detected_lang,
                origin_market_hint=origin_market,
                extra_text_for_l1=summary,
                raw_fulltext=summary,
                metadata={
                    "site_name": row.get("site_name") or "",
                    "authority": authority,
                    "rerank_score": rerank_score,
                },
            )
        )
    return items


class DeepSeekSearchAdapter(BaseSourceAdapter):
    """Fetches structured search results via DeepSeek's in-house Search API ($0.75 / 1k successful calls)."""

    def fetch(self) -> list[RawFeedItem]:
        api_key = (
            os.environ.get("DEEPSEEK_SEARCH_API_KEY", "").strip()
            or os.environ.get("LLM_API_KEY", "").strip()
        )
        if not api_key:
            raise SourceSkippedError(
                "DEEPSEEK_SEARCH_API_KEY / LLM_API_KEY not configured; skipping deepseek_search"
            )

        raw_queries = self.config.extra.get("queries") or []
        if not raw_queries:
            raise SourceSkippedError("No queries configured for deepseek_search")

        now_dt = now_utc8()
        schedule_hours = self.config.extra.get("schedule_hours_utc8")
        if schedule_hours:
            allowed_hours = {int(h) for h in schedule_hours}
            max_minute = int(self.config.extra.get("schedule_max_minute", 25))
            if now_dt.hour not in allowed_hours or now_dt.minute > max_minute:
                raise SourceSkippedError(
                    f"outside scheduled UTC+8 window ({now_dt.strftime('%H:%M')} not in {sorted(allowed_hours)} :00-:{max_minute:02d})"
                )

        today_str = now_dt.strftime("%Y-%m-%d")
        count_per_query = max(1, min(50, int(self.config.extra.get("count_per_query", 10))))
        min_authority = int(self.config.extra.get("min_authority", 2))
        min_rerank = float(self.config.extra.get("min_rerank_score", 1.5))

        collected: list[RawFeedItem] = []
        seen_urls: set[str] = set()
        last_exc: Exception | None = None

        for template in raw_queries:
            query = str(template).replace("{today}", today_str).strip()
            if not query:
                continue
            body = json.dumps(
                {
                    "query": query[:128],
                    "count": count_per_query,
                    "need_content": False,
                },
                ensure_ascii=False,
            ).encode("utf-8")

            try:
                raw_bytes = self.http_fetch(
                    self.config.url,
                    self._headers(
                        {
                            "Authorization": f"Bearer {api_key}",
                            "Content-Type": "application/json",
                            "Accept": "application/json",
                        }
                    ),
                    body,
                    self.config.timeout_sec,
                )
                batch = parse_deepseek_search_payload(
                    raw_bytes,
                    source_id=self.config.id,
                    origin_market=self.config.origin_market,
                    lang=self.config.lang,
                    min_authority=min_authority,
                    min_rerank_score=min_rerank,
                )
                for item in batch:
                    if item.url not in seen_urls:
                        seen_urls.add(item.url)
                        collected.append(item)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc

        if not collected and last_exc is not None:
            raise last_exc
        return collected
