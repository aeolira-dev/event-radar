"""A-share CNINFO (巨潮资讯) public announcement adapter with smart in-memory PDF preview."""

from __future__ import annotations

import io
import json
import re
import zlib
from collections.abc import Callable, Sequence
from urllib.parse import urlencode

from event_radar.config import normalize_ashare_code
from event_radar.models import RawFeedItem, clean_text
from event_radar.sources.base import BaseSourceAdapter

_PDF_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
_PDF_TEXT_PAREN_RE = re.compile(rb"\(([^()\\]*(?:\\.[^()\\]*)*)\)")


def extract_pdf_preview_in_memory(
    pdf_bytes: bytes,
    max_pages: int = 2,
    max_chars: int = 1000,
) -> str:
    """Extract lightweight text snippet from first 1-2 PDF pages strictly in memory.

    - NEVER writes temporary files to disk.
    - Uses optional `pypdf` if installed, otherwise falls back to lightweight stdlib stream parsing.
    - Returns empty string gracefully if PDF is scanned/encrypted/unsupported.
    """
    if not pdf_bytes or not pdf_bytes.startswith(b"%PDF"):
        return ""

    # Path 1: Optional pypdf (strictly in-memory via BytesIO)
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]

        reader = PdfReader(io.BytesIO(pdf_bytes))
        chunks: list[str] = []
        for page in reader.pages[: max(1, max_pages)]:
            page_text = page.extract_text() or ""
            if page_text.strip():
                chunks.append(clean_text(page_text))
            if sum(len(c) for c in chunks) >= max_chars:
                break
        return " ".join(chunks)[:max_chars].strip()
    except Exception:  # noqa: BLE001 — fall through cleanly to pure stdlib parser
        pass

    # Path 2: Lightweight pure-stdlib PDF text stream extractor
    extracted: list[str] = []
    for match in _PDF_STREAM_RE.finditer(pdf_bytes):
        raw_stream = match.group(1)
        data = raw_stream
        try:
            data = zlib.decompress(raw_stream)
        except zlib.error:
            pass
        if b"Tj" not in data and b"TJ" not in data:
            continue
        for tmatch in _PDF_TEXT_PAREN_RE.finditer(data):
            raw_txt = tmatch.group(1)
            raw_txt = raw_txt.replace(rb"\(", b"(").replace(rb"\)", b")").replace(rb"\\", b"\\")
            decoded = raw_txt.decode("utf-8", errors="ignore").strip()
            if decoded:
                extracted.append(decoded)
        if sum(len(x) for x in extracted) >= max_chars:
            break

    return clean_text(" ".join(extracted))[:max_chars].strip()


def _should_fetch_pdf(title: str, trigger_keywords: Sequence[str] | None) -> bool:
    if not trigger_keywords:
        return True
    return any(kw in title for kw in trigger_keywords)


def parse_cninfo_payload(
    payload_bytes: bytes,
    source_id: str,
    lang: str = "zh",
    pdf_fetcher: Callable[[str], bytes] | None = None,
    pdf_max_pages: int = 2,
    pdf_max_bytes: int = 2_097_152,
    pdf_trigger_keywords: Sequence[str] | None = None,
    pdf_max_fetches: int = 8,
) -> list[RawFeedItem]:
    """Parse CNINFO hisAnnouncement JSON response into RawFeedItems."""
    data = json.loads(payload_bytes.decode("utf-8"))
    announcements = data.get("announcements") or []
    items: list[RawFeedItem] = []
    pdf_fetches_done = 0

    for row in announcements:
        if not isinstance(row, dict):
            continue
        sec_code_raw = str(row.get("secCode") or "").strip()
        sec_name = clean_text(str(row.get("secName") or ""))
        raw_title = clean_text(str(row.get("announcementTitle") or ""))
        if not raw_title:
            continue

        norm_code = normalize_ashare_code(sec_code_raw) if sec_code_raw else ""
        if sec_name and norm_code and norm_code not in raw_title:
            title = f"{sec_name}({norm_code})：{raw_title}"
        elif sec_name and sec_name not in raw_title:
            title = f"{sec_name}：{raw_title}"
        else:
            title = raw_title

        adjunct_url = str(row.get("adjunctUrl") or "").strip().lstrip("/")
        ann_id = str(row.get("announcementId") or "").strip()
        pdf_url = f"https://static.cninfo.com.cn/{adjunct_url}" if adjunct_url else ""

        if sec_code_raw and ann_id:
            detail_url = (
                f"https://www.cninfo.com.cn/new/disclosure/detail"
                f"?stockCode={sec_code_raw}&announcementId={ann_id}"
            )
        elif pdf_url:
            detail_url = pdf_url
        else:
            continue

        pub_time = row.get("announcementTime")
        media_urls = [pdf_url] if pdf_url else []

        pdf_preview = ""
        if (
            pdf_fetcher is not None
            and pdf_url.lower().endswith(".pdf")
            and pdf_fetches_done < pdf_max_fetches
            and _should_fetch_pdf(title, pdf_trigger_keywords)
        ):
            pdf_fetches_done += 1
            try:
                pdf_bytes = pdf_fetcher(pdf_url)
                if pdf_bytes and len(pdf_bytes) <= pdf_max_bytes:
                    pdf_preview = extract_pdf_preview_in_memory(
                        pdf_bytes, max_pages=pdf_max_pages
                    )
            except Exception:  # noqa: BLE001 — PDF preview is strictly best-effort
                pdf_preview = ""

        snippet = pdf_preview or title
        items.append(
            RawFeedItem(
                source=source_id,
                url=detail_url,
                title=title,
                snippet=snippet,
                published_at=pub_time,
                lang=lang,
                origin_market_hint="A_share",
                media_urls=media_urls,
                extra_text_for_l1=pdf_preview,
                metadata={
                    "stock_code": norm_code,
                    "stock_name": sec_name,
                    "announcement_id": ann_id,
                },
            )
        )

    return items


class CninfoAnnouncementAdapter(BaseSourceAdapter):
    """Fetches latest A-share corporate filings across Shanghai + Shenzhen from CNINFO."""

    def fetch(self) -> list[RawFeedItem]:
        columns = list(self.config.extra.get("columns") or ["szse", "sse"])
        per_col_size = max(10, min(30, (self.config.max_items + len(columns) - 1) // len(columns)))

        fetch_pdf = bool(self.config.extra.get("fetch_pdf_preview", False))
        pdf_max_pages = int(self.config.extra.get("pdf_max_pages", 2))
        pdf_max_bytes = int(self.config.extra.get("pdf_max_bytes", 2_097_152))
        pdf_max_fetches = int(self.config.extra.get("pdf_max_fetches_per_run", 8))
        raw_triggers = self.config.extra.get("pdf_trigger_keywords")
        pdf_triggers = [str(k) for k in raw_triggers] if raw_triggers else None

        def _fetch_pdf(url: str) -> bytes:
            return self.http_fetch(url, self._headers(), None, self.config.timeout_sec)

        collected: list[RawFeedItem] = []
        seen_urls: set[str] = set()
        remaining_pdf_budget = pdf_max_fetches
        last_exc: Exception | None = None

        for col in columns:
            form_data = urlencode(
                {
                    "pageNum": 1,
                    "pageSize": per_col_size,
                    "column": col,
                    "tabName": "fulltext",
                    "plate": "",
                    "stock": "",
                    "searchkey": "",
                    "secid": "",
                    "category": "",
                    "trade": "",
                    "seDate": "",
                    "sortName": "",
                    "sortType": "",
                    "isHLtitle": "false",
                }
            ).encode("utf-8")

            try:
                raw_bytes = self.http_fetch(
                    self.config.url,
                    self._headers(
                        {
                            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                            "Accept": "application/json, text/plain, */*",
                            "Referer": "http://www.cninfo.com.cn/new/commonUrl/pageOfSearch?url=disclosure/list/search",
                        }
                    ),
                    form_data,
                    self.config.timeout_sec,
                )
                batch = parse_cninfo_payload(
                    payload_bytes=raw_bytes,
                    source_id=self.config.id,
                    lang=self.config.lang,
                    pdf_fetcher=_fetch_pdf if (fetch_pdf and remaining_pdf_budget > 0) else None,
                    pdf_max_pages=pdf_max_pages,
                    pdf_max_bytes=pdf_max_bytes,
                    pdf_trigger_keywords=pdf_triggers,
                    pdf_max_fetches=remaining_pdf_budget,
                )
                for item in batch:
                    if item.extra_text_for_l1:
                        remaining_pdf_budget = max(0, remaining_pdf_budget - 1)
                    if item.url not in seen_urls:
                        seen_urls.add(item.url)
                        collected.append(item)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc

        if not collected and last_exc is not None:
            raise last_exc
        return collected
