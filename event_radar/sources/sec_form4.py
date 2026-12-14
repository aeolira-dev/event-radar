"""Primary-source SEC EDGAR Form 4 open-market insider purchase/sale adapter.

Directly polls ``data.sec.gov/submissions/CIK{cik}.json`` and parses Form 4 XML filings,
strictly filtering to genuine open-market purchases (``P``) and sales (``S``) — ignoring
tax withholdings (``F``), option awards (``A``), gifts (``G``), and derivative conversions.
"""

from __future__ import annotations

import json
import logging
import time
import xml.etree.ElementTree as ET
from typing import Any

from event_radar.models import RawFeedItem
from event_radar.sources.fact_builders import build_insider_trade
from event_radar.sources.structured import StructuredSourceAdapter, norm_date, to_float, within_days

logger = logging.getLogger(__name__)

DEFAULT_FORM4_COMPANIES: tuple[dict[str, Any], ...] = (
    {"ticker": "NVDA", "name": "英伟达", "cik": "0001045810", "sectors": ["电子", "通信"]},
    {"ticker": "AAPL", "name": "苹果", "cik": "0000320193", "sectors": ["电子"]},
    {"ticker": "MSFT", "name": "微软", "cik": "0000789019", "sectors": ["计算机"]},
    {"ticker": "GOOGL", "name": "Alphabet", "cik": "0001652044", "sectors": ["计算机", "传媒"]},
    {"ticker": "AMZN", "name": "亚马逊", "cik": "0001018724", "sectors": ["计算机", "商贸零售"]},
    {"ticker": "META", "name": "Meta", "cik": "0001326801", "sectors": ["传媒", "计算机"]},
    {"ticker": "TSLA", "name": "特斯拉", "cik": "0001318605", "sectors": ["汽车", "机械设备"]},
    {"ticker": "AVGO", "name": "博通", "cik": "0001730168", "sectors": ["电子", "通信"]},
    {"ticker": "AMD", "name": "AMD", "cik": "0000002488", "sectors": ["电子"]},
    {"ticker": "MU", "name": "美光科技", "cik": "0000723125", "sectors": ["电子"]},
    {"ticker": "ORCL", "name": "甲骨文", "cik": "0001341439", "sectors": ["计算机"]},
    {"ticker": "PLTR", "name": "Palantir", "cik": "0001321655", "sectors": ["计算机"]},
    {"ticker": "ANET", "name": "Arista", "cik": "0001596532", "sectors": ["通信"]},
    {"ticker": "VRT", "name": "维谛技术", "cik": "0001674101", "sectors": ["电力设备", "机械设备"]},
    {"ticker": "SMCI", "name": "超微电脑", "cik": "0001375365", "sectors": ["计算机", "电子"]},
    {"ticker": "DELL", "name": "戴尔科技", "cik": "0001571996", "sectors": ["计算机"]},
)


def parse_form4_xml(xml_bytes: bytes) -> list[dict[str, Any]]:
    """Extract aggregated open-market P/S transactions from one SEC Form 4 XML document."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return []

    owner = (root.findtext(".//reportingOwner/reportingOwnerId/rptOwnerName") or "").strip()
    title = (root.findtext(".//reportingOwner/reportingOwnerRelationship/officerTitle") or "").strip()
    if not title:
        if (root.findtext(".//reportingOwner/reportingOwnerRelationship/isTenPercentOwner") or "").strip() in ("1", "true"):
            title = "10%+大股东"
        elif (root.findtext(".//reportingOwner/reportingOwnerRelationship/isDirector") or "").strip() in ("1", "true"):
            title = "董事"

    agg: dict[str, dict[str, Any]] = {}
    for tx in root.findall(".//nonDerivativeTable/nonDerivativeTransaction"):
        code = (tx.findtext(".//transactionCoding/transactionCode") or "").strip().upper()
        if code not in ("P", "S"):
            continue
        shares = to_float(tx.findtext(".//transactionAmounts/transactionShares/value"))
        price = to_float(tx.findtext(".//transactionAmounts/transactionPricePerShare/value"))
        tdate = norm_date(tx.findtext(".//transactionDate/value"))
        if not shares or shares <= 0 or not price or price <= 0:
            continue
        b = agg.setdefault(code, {"tx_code": code, "shares": 0.0, "amount": 0.0, "date": tdate})
        b["shares"] += shares
        b["amount"] += shares * price
        if tdate and (not b["date"] or tdate > b["date"]):
            b["date"] = tdate

    out = []
    for b in agg.values():
        out.append(
            {
                "insider": owner,
                "insider_title": title,
                "tx_code": b["tx_code"],
                "shares": b["shares"],
                "price": b["amount"] / b["shares"],
                "trade_date": b["date"],
            }
        )
    return out


class SecForm4Adapter(StructuredSourceAdapter):
    """Fetch large open-market insider buys/sells from SEC EDGAR Form 4 XML filings."""

    def fetch(self) -> list[RawFeedItem]:
        th = self.thresholds()
        companies = list(self.config.extra.get("companies") or DEFAULT_FORM4_COMPANIES)
        lookback = max(2, int(self.config.extra.get("lookback_days", 5)))
        max_filings_per_co = int(self.config.extra.get("max_filings_per_company", 4))
        delay_sec = float(self.config.extra.get("delay_sec", 0.12))
        ua = str(self.config.extra.get("sec_user_agent") or "EventRadar Research contact@eventradar.org")
        hdrs = {"User-Agent": ua, "Accept": "application/json, application/xml, */*"}

        facts = []
        for idx, co in enumerate(companies):
            ticker = str(co.get("ticker") or "").upper().strip()
            name = str(co.get("name") or ticker).strip()
            cik_raw = str(co.get("cik") or "").strip()
            sectors = list(co.get("sectors") or [])
            if not ticker or not cik_raw:
                continue
            cik_pad = cik_raw.zfill(10)
            cik_num = str(int(cik_pad))
            sub_url = f"https://data.sec.gov/submissions/CIK{cik_pad}.json"
            if idx > 0 and delay_sec > 0:
                time.sleep(delay_sec)
            try:
                raw = self.http_fetch(sub_url, hdrs, None, self.config.timeout_sec)
                sub = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception as exc:  # noqa: BLE001
                logger.debug("SEC submissions fetch failed for %s: %s", ticker, exc)
                continue

            recent = (sub.get("filings") or {}).get("recent") or {}
            forms = recent.get("form") or []
            fdates = recent.get("filingDate") or []
            accs = recent.get("accessionNumber") or []
            docs = recent.get("primaryDocument") or []

            checked = 0
            for form, fdate, acc, doc in zip(forms, fdates, accs, docs, strict=False):
                if form != "4":
                    continue
                fdate_iso = norm_date(fdate)
                if not fdate_iso or not within_days(fdate_iso, lookback):
                    continue
                checked += 1
                if checked > max_filings_per_co:
                    break
                acc_clean = str(acc).replace("-", "")
                xml_name = str(doc).split("/")[-1]
                if not xml_name.lower().endswith(".xml"):
                    continue
                xml_url = f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{acc_clean}/{xml_name}"
                if delay_sec > 0:
                    time.sleep(delay_sec)
                try:
                    xbytes = self.http_fetch(xml_url, hdrs, None, self.config.timeout_sec)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("SEC Form 4 XML fetch failed %s %s: %s", ticker, acc, exc)
                    continue
                for tx in parse_form4_xml(xbytes):
                    f = build_insider_trade(
                        source=self.source_id,
                        ticker=ticker,
                        company=name,
                        insider=tx["insider"],
                        insider_title=tx["insider_title"],
                        trade_date=tx["trade_date"] or fdate_iso,
                        tx_code=tx["tx_code"],
                        shares=tx["shares"],
                        price=tx["price"],
                        accession=str(acc),
                        filing_url=xml_url,
                        sectors=sectors,
                        th=th,
                    )
                    if f is not None:
                        facts.append(f)

        return self.emit(facts)
