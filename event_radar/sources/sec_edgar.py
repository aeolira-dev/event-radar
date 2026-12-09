"""Pure-stdlib SEC EDGAR official Submissions JSON / Atom feed adapter for key US tech & crypto-linked issuers."""

from __future__ import annotations

import gzip
import json
import os
import time
from urllib.parse import urlencode

from event_radar.models import RawFeedItem
from event_radar.sources.base import BaseSourceAdapter, SourceSkippedError
from event_radar.sources.rss import parse_rss_or_atom

DEFAULT_SEC_USER_AGENT = "EventRadar Research contact@eventradar.org"

_SEC_8K_ITEM_LABELS = {
    "1.01": "Material Agreement",
    "1.02": "Termination of Material Agreement",
    "1.05": "Cybersecurity Incident",
    "2.01": "Acquisition or Disposition of Assets",
    "2.02": "Results of Operations & Financial Condition",
    "2.05": "Restructuring / Exit Costs",
    "2.06": "Material Impairments",
    "3.01": "Delisting / Listing Transfer",
    "4.01": "Changes in Certifying Accountant",
    "4.02": "Non-Reliance on Financial Statements",
    "5.02": "Departure/Election of Directors or Officers",
    "7.01": "Regulation FD Disclosure",
    "8.01": "Other Events",
}


def _maybe_gunzip(raw_bytes: bytes) -> bytes:
    if len(raw_bytes) >= 2 and raw_bytes[:2] == b"\x1f\x8b":
        return gzip.decompress(raw_bytes)
    return raw_bytes


def parse_sec_submissions_json(
    raw_bytes: bytes,
    source_id: str,
    cik: str,
    name: str,
    ticker: str,
    form_type: str,
    count_per_company: int = 2,
    origin_market: str = "US_tech",
    lang: str = "en",
) -> list[RawFeedItem]:
    """Parse SEC data.sec.gov/submissions/CIK##########.json recent filings for a target form."""
    payload = json.loads(_maybe_gunzip(raw_bytes).decode("utf-8", errors="replace"))
    recent = (payload.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    accessions = recent.get("accessionNumber") or []
    filing_dates = recent.get("filingDate") or []
    accept_times = recent.get("acceptanceDateTime") or []
    primary_docs = recent.get("primaryDocument") or []
    primary_descs = recent.get("primaryDocDescription") or []
    items_list = recent.get("items") or []

    issuer_name = name or str(payload.get("name") or "").strip()
    label = f"{issuer_name} ({ticker})" if (issuer_name and ticker) else (issuer_name or ticker or cik)
    cik_no_zeros = str(int(cik)) if cik.isdigit() else cik
    wanted_form = form_type.upper()

    out: list[RawFeedItem] = []
    for idx, raw_form in enumerate(forms):
        f_str = str(raw_form or "").strip().upper()
        if f_str != wanted_form and not f_str.startswith(f"{wanted_form}/"):
            continue
        acc = str(accessions[idx] if idx < len(accessions) else "").strip()
        if not acc:
            continue
        acc_nodash = acc.replace("-", "")
        pdoc = str(primary_docs[idx] if idx < len(primary_docs) else "").strip()
        if pdoc:
            filing_url = f"https://www.sec.gov/Archives/edgar/data/{cik_no_zeros}/{acc_nodash}/{pdoc}"
        else:
            filing_url = (
                f"https://www.sec.gov/Archives/edgar/data/{cik_no_zeros}/{acc_nodash}/{acc}-index.htm"
            )

        pdesc = str(primary_descs[idx] if idx < len(primary_descs) else "").strip()
        raw_items = items_list[idx] if idx < len(items_list) else []
        item_codes = [str(code).strip() for code in raw_items if str(code).strip()] if isinstance(raw_items, list) else []
        item_notes = [
            f"Item {code} ({_SEC_8K_ITEM_LABELS[code]})" if code in _SEC_8K_ITEM_LABELS else f"Item {code}"
            for code in item_codes
        ]

        fdate = str(filing_dates[idx] if idx < len(filing_dates) else "").strip()
        atime = str(accept_times[idx] if idx < len(accept_times) else "").strip()
        published_at = atime or (f"{fdate}T00:00:00Z" if fdate else None)

        detail_suffix = "; ".join(item_notes) if item_notes else (pdesc or f"Form {f_str}")
        title = f"SEC {f_str} · {label}: {detail_suffix}"
        snippet = (
            f"{label} filed Form {f_str} on {fdate or 'recent'} "
            f"(Accession {acc}). Topics: {detail_suffix}."
        )
        out.append(
            RawFeedItem(
                source=source_id,
                url=filing_url,
                title=title,
                snippet=snippet,
                published_at=published_at,
                lang=lang,
                origin_market_hint=origin_market,
                metadata={
                    "sec_cik": cik,
                    "sec_ticker": ticker,
                    "sec_company": issuer_name,
                    "sec_form": f_str,
                    "sec_accession": acc,
                    "sec_items": item_codes,
                },
            )
        )
        if len(out) >= count_per_company:
            break
    return out


class SecEdgarAdapter(BaseSourceAdapter):
    """Fetches latest SEC EDGAR 8-K / 6-K filings via data.sec.gov JSON API (with legacy Atom support)."""

    def fetch(self) -> list[RawFeedItem]:
        companies = self.config.extra.get("companies") or []
        if not companies:
            raise SourceSkippedError("No SEC EDGAR companies configured")

        base_url = self.config.url.split("?", 1)[0].strip().rstrip("/")
        use_json_api = "browse-edgar" not in base_url.lower()
        count_per_company = max(1, min(10, int(self.config.extra.get("count_per_company", 3))))
        delay_sec = max(0.0, float(self.config.extra.get("delay_sec", 0.15)))
        sec_ua = str(
            os.environ.get("SEC_USER_AGENT", "").strip()
            or self.config.extra.get("sec_user_agent")
            or self.config.user_agent
            or DEFAULT_SEC_USER_AGENT
        )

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

            try:
                if use_json_api:
                    sub_url = f"{base_url}/CIK{cik}.json"
                    raw_bytes = self.http_fetch(
                        sub_url,
                        {
                            "User-Agent": sec_ua,
                            "Accept": "application/json",
                            "Accept-Encoding": "gzip",
                        },
                        None,
                        self.config.timeout_sec,
                    )
                    batch = parse_sec_submissions_json(
                        raw_bytes=raw_bytes,
                        source_id=self.config.id,
                        cik=cik,
                        name=name,
                        ticker=ticker,
                        form_type=form_type,
                        count_per_company=count_per_company,
                        origin_market=self.config.origin_market,
                        lang=self.config.lang,
                    )
                else:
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
                        xml_bytes=_maybe_gunzip(raw_bytes),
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

                for item in batch:
                    if item.url not in seen_urls:
                        seen_urls.add(item.url)
                        collected.append(item)
            except Exception as exc:  # noqa: BLE001 — isolate per-company failures
                last_exc = exc

        if not collected and last_exc is not None:
            raise last_exc
        return collected
