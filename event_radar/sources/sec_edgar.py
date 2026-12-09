"""Pure-stdlib SEC EDGAR official Atom feed adapter for key US tech & crypto-linked issuers."""

from __future__ import annotations

import time
from urllib.parse import urlencode

from event_radar.models import RawFeedItem
from event_radar.sources.base import BaseSourceAdapter, SourceSkippedError
from event_radar.sources.rss import parse_rss_or_atom

DEFAULT_SEC_USER_AGENT = "event-radar/0.3 (https://github.com/aeolira-dev/event-radar)"


class SecEdgarAdapter(BaseSourceAdapter):
    """Fetches latest SEC EDGAR 8-K / 6-K filings for curated global tech/supply-chain leaders."""

    def fetch(self) -> list[RawFeedItem]:
        companies = self.config.extra.get("companies") or []
        if not companies:
            raise SourceSkippedError("No SEC EDGAR companies configured")

        base_url = self.config.url.split("?", 1)[0].strip()
        count_per_company = max(1, min(10, int(self.config.extra.get("count_per_company", 3))))
        delay_sec = max(0.0, float(self.config.extra.get("delay_sec", 0.15)))
        sec_ua = str(self.config.extra.get("sec_user_agent") or self.config.user_agent or DEFAULT_SEC_USER_AGENT)

        collected: list[RawFeedItem] = []
        seen_urls: set[str] = set()
        last_exc: Exception | None = None

        for idx, entry in enumerate(companies):
            if not isinstance(entry, dict):
                continue
            cik = str(entry.get("cik") or "").strip().zfill(10)
            name = str(entry.get("name") or "").strip()
            ticker = str(entry.get("ticker") or "").strip().upper()
            form_type = str(entry.get("form") or "8-K").strip().upper()
            if not cik or not cik.isdigit():
                continue

            if idx > 0 and delay_sec > 0:
                time.sleep(delay_sec)

            query = urlencode(
                {
                    "action": "getcompany",
                    "CIK": cik,
                    "type": form_type,
                    "dateb": "",
                    "owner": "exclude",
                    "count": str(count_per_company),
                    "output": "atom",
                }
            )
            feed_url = f"{base_url}?{query}"

            try:
                raw_bytes = self.http_fetch(
                    feed_url,
                    {
                        "User-Agent": sec_ua,
                        "Accept": "application/atom+xml, application/xml, text/xml",
                    },
                    None,
                    self.config.timeout_sec,
                )
                batch = parse_rss_or_atom(
                    xml_bytes=raw_bytes,
                    source_id=self.config.id,
                    origin_market=self.config.origin_market,
                    lang=self.config.lang,
                )
                label = f"{name} ({ticker})" if (name and ticker) else (name or ticker or cik)
                for item in batch:
                    if label.lower() not in item.title.lower():
                        item.title = f"SEC Filing · {label}: {item.title}"
                    item.metadata.update(
                        {
                            "sec_cik": cik,
                            "sec_ticker": ticker,
                            "sec_company": name,
                            "sec_form": form_type,
                        }
                    )
                    if item.url not in seen_urls:
                        seen_urls.add(item.url)
                        collected.append(item)
            except Exception as exc:  # noqa: BLE001 — isolate per-company failures
                last_exc = exc

        if not collected and last_exc is not None:
            raise last_exc
        return collected
