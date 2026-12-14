"""High-signal SZSE 互动易 (irm.cninfo.com.cn) official company supply-chain/order confirmation adapter."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from event_radar.models import UTC_PLUS_8, RawFeedItem
from event_radar.sources.fact_builders import build_interactive_qa
from event_radar.sources.structured import StructuredSourceAdapter, norm_date, within_days

CNINFO_IRM_SEARCH_URL = "https://irm.cninfo.com.cn/newircs/index/search"

# Strict positive business confirmations (label, regex)
_CONFIRMATION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("已量产供货", re.compile(r"(?:已(?:实现|进入|开始))?(?:批量供货|量产供货|批量交付|规模化量产|正式量产)")),
    ("核心供应商", re.compile(r"(?:已(?:成为|进入|切入)|系).{0,16}(?:核心供应商|合格供应商|一级供应商|供应链体系)")),
    ("在手订单充足", re.compile(r"(?:在手订单(?:充足|饱满|充裕|创历史新高)|已(?:签署|获得|中标).{0,12}(?:订单|合同|定点))")),
    ("产能满载", re.compile(r"(?:产能(?:满载|满产|利用率(?:达到|超|接近)(?:9\d|100)%)|产线满负荷)")),
    ("产品涨价", re.compile(r"(?:已(?:对|将).{0,12}(?:产品|售价|价格).{0,6}(?:上调|提价|涨价)|产品价格(?:有所)?上涨)")),
    ("通过客户认证", re.compile(r"(?:已通过.{0,18}(?:认证|验证|测试|审厂)|获得.{0,12}定点通知)")),
)

# Boilerplate denials / evasions that invalidate a match
_DENIAL_RE = re.compile(
    r"(?:暂不涉及|不涉及|尚无|暂无(?:相关)?|未开展|未向.{0,10}供货|没有合作|尚未(?:形成|产生)(?:销售)?收入|"
    r"尚处于(?:早期|研发|验证|送样)阶段|暂未(?:实现|达到|形成)|不构成|敬请注意投资风险.{0,8}目前无)",
    re.IGNORECASE,
)


def match_high_signal_qa(reply_text: str) -> list[str]:
    """Return concrete confirmation tags iff official company reply confirms real orders/supply/capacity."""
    text = " ".join(str(reply_text or "").split())
    if len(text) < 18 or _DENIAL_RE.search(text):
        return []
    hits: list[str] = []
    for label, rx in _CONFIRMATION_PATTERNS:
        if rx.search(text):
            hits.append(label)
    return hits


def _ms_to_utc8_iso(raw: Any) -> tuple[str, str]:
    """Convert epoch milliseconds (or string) to ('YYYY-MM-DD HH:MM:SS', 'YYYY-MM-DD')."""
    try:
        ms = float(str(raw).strip())
        if ms > 1e11:
            dt = datetime.fromtimestamp(ms / 1000.0, tz=UTC_PLUS_8)
            return dt.strftime("%Y-%m-%d %H:%M:%S"), dt.strftime("%Y-%m-%d")
    except (ValueError, TypeError, OSError):
        pass
    d = norm_date(raw)
    return (f"{d} 18:00:00" if d else ""), d


class CninfoInteractiveQaAdapter(StructuredSourceAdapter):
    """Fetch high-signal official company replies from CNINFO 互动易 (SZSE/BSE investor Q&A)."""

    def fetch(self) -> list[RawFeedItem]:
        url = self.config.url or CNINFO_IRM_SEARCH_URL
        page_size = int(self.config.extra.get("page_size", 40))
        max_pages = int(self.config.extra.get("max_pages", 3))
        headers = {
            "Referer": "https://irm.cninfo.com.cn/",
            "User-Agent": self.config.user_agent
            or "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json, text/plain, */*",
        }

        facts = []
        seen_qa: set[str] = set()
        for page_no in range(1, max_pages + 1):
            body = urlencode(
                {
                    "pageNum": page_no,
                    "pageSize": page_size,
                    "searchTypes": "11,",
                    "market": "",
                    "industry": "",
                }
            ).encode("utf-8")
            raw = self.http_fetch(url, headers, body, self.config.timeout_sec)
            payload = json.loads(raw.decode("utf-8", errors="replace"))
            rows = payload.get("results") or []
            if not isinstance(rows, list) or not rows:
                break

            reached_old = False
            for r in rows:
                if not isinstance(r, dict):
                    continue
                reply = str(r.get("attachedContent") or "").strip()
                if not reply:
                    continue
                reply_ts, reply_day = _ms_to_utc8_iso(r.get("updateDate") or r.get("pubDate"))
                if not reply_day or not within_days(reply_day, self.lookback_days):
                    reached_old = True
                    continue
                signals = match_high_signal_qa(reply)
                if not signals:
                    continue
                code = str(r.get("stockCode") or "").strip()
                name = str(r.get("companyShortName") or "").strip()
                qa_id = str(r.get("indexId") or r.get("esId") or f"{reply_day}_{abs(hash(reply)) % 100000}").strip()
                if not code or qa_id in seen_qa:
                    continue
                seen_qa.add(qa_id)
                f = build_interactive_qa(
                    source=self.source_id,
                    code=code,
                    name=name,
                    reply_time=reply_ts,
                    qa_id=qa_id,
                    matched_signals=signals,
                    reply_excerpt=reply,
                    question_excerpt=str(r.get("mainContent") or "").strip(),
                )
                if f is not None:
                    facts.append(f)
            if reached_old or len(rows) < page_size:
                break

        return self.emit(facts)
