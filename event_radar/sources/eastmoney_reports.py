"""Primary-source Eastmoney broker research rating shifts & dense coverage adapter (zero rate-limit)."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode

from event_radar.models import RawFeedItem, now_utc8
from event_radar.sources.eastmoney_data import _em_headers
from event_radar.sources.fact_builders import build_research_rating
from event_radar.sources.structured import StructuredSourceAdapter, norm_date, to_float

EM_REPORT_LIST_URL = "https://reportapi.eastmoney.com/report/list"


def _is_upgrade(rating_change: str) -> bool:
    s = str(rating_change or "").strip()
    return s == "0" or any(k in s for k in ("上调", "调高"))


def _is_downgrade(rating_change: str) -> bool:
    s = str(rating_change or "").strip()
    return s == "1" or any(k in s for k in ("下调", "调低"))


class EastmoneyResearchAdapter(StructuredSourceAdapter):
    """Detect broker rating upgrades/downgrades & dense multi-broker positive coverage via Eastmoney."""

    def fetch(self) -> list[RawFeedItem]:
        th = self.thresholds()
        today = now_utc8().date()
        lookback = max(2, int(self.config.extra.get("lookback_days", 5)))
        page_size = int(self.config.extra.get("page_size", 100))
        max_pages = int(self.config.extra.get("max_pages", 3))
        begin_s = (today - timedelta(days=lookback)).strftime("%Y-%m-%d")
        end_s = today.strftime("%Y-%m-%d")

        rows: list[dict[str, Any]] = []
        for page_no in range(1, max_pages + 1):
            params = {
                "industryCode": "*",
                "pageSize": page_size,
                "industry": "*",
                "rating": "",
                "ratingChange": "",
                "beginTime": begin_s,
                "endTime": end_s,
                "pageNo": page_no,
                "fields": "",
                "qType": 0,
                "orgCode": "",
                "code": "*",
                "rcode": "",
                "p": page_no,
                "pageNum": page_no,
            }
            url = f"{self.config.url or EM_REPORT_LIST_URL}?{urlencode(params)}"
            raw = self.http_fetch(url, _em_headers(self.config.user_agent), None, self.config.timeout_sec)
            payload = json.loads(raw.decode("utf-8", errors="replace"))
            part = payload.get("data") or []
            if not isinstance(part, list) or not part:
                break
            rows.extend(r for r in part if isinstance(r, dict))
            if len(part) < page_size:
                break

        if not rows:
            return []

        by_code: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "name": "",
                "latest_date": "",
                "brokers": [],
                "broker_set": set(),
                "upgrades": [],
                "downgrades": [],
                "eps_cur": [],
                "eps_nxt": [],
                "rating": "买入",
                "title": "",
            }
        )

        for r in rows:
            code = str(r.get("stockCode") or "").strip()
            if not code or not code.isdigit() or len(code) != 6:
                continue
            name = str(r.get("stockName") or "").strip()
            org = str(r.get("orgSName") or r.get("orgName") or "").strip()
            pdate = norm_date(r.get("publishDate")) or end_s
            rating = str(r.get("emRatingName") or r.get("sRatingName") or "买入").strip()
            raw_rc = r.get("ratingChange")
            if raw_rc is None or raw_rc == "":
                raw_rc = r.get("emRatingChange")
            rc_raw = "" if raw_rc is None else str(raw_rc).strip()
            title = str(r.get("title") or "").strip()
            eps0 = to_float(r.get("predictThisYearEps"))
            eps1 = to_float(r.get("predictNextYearEps"))

            b = by_code[code]
            if name and not b["name"]:
                b["name"] = name
            if pdate > b["latest_date"]:
                b["latest_date"] = pdate
                if title:
                    b["title"] = title
                if rating:
                    b["rating"] = rating
            if org and org not in b["broker_set"]:
                b["broker_set"].add(org)
                b["brokers"].append(org)
            if _is_upgrade(rc_raw):
                b["upgrades"].append(org or "券商")
            elif _is_downgrade(rc_raw):
                b["downgrades"].append(org or "券商")
            if eps0 is not None:
                b["eps_cur"].append(eps0)
            if eps1 is not None:
                b["eps_nxt"].append(eps1)

        facts = []
        for code, info in sorted(by_code.items(), key=lambda kv: (-len(kv[1]["upgrades"]) - len(kv[1]["downgrades"]), -len(kv[1]["brokers"]))):
            as_of = info["latest_date"] or end_s
            eps_c = (sum(info["eps_cur"]) / len(info["eps_cur"])) if info["eps_cur"] else None
            eps_n = (sum(info["eps_nxt"]) / len(info["eps_nxt"])) if info["eps_nxt"] else None
            if info["upgrades"]:
                action = "upgrade"
            elif info["downgrades"]:
                action = "downgrade"
            elif len(info["brokers"]) >= int(th.get("min_brokers", 3)):
                action = "dense_buy"
            else:
                continue
            f = build_research_rating(
                source=self.source_id,
                code=code,
                name=info["name"],
                as_of=as_of,
                action=action,
                broker_count=len(info["brokers"]),
                brokers=info["brokers"],
                rating_label=info["rating"],
                eps_this_year=eps_c,
                eps_next_year=eps_n,
                sample_title=info["title"],
                th=th,
            )
            if f is not None:
                facts.append(f)

        return self.emit(facts)
