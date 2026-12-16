"""Standardized read-only Point-in-Time static data exporter (`api/v1/`, schema_version=1).

Exports machine-readable JSON & JSONL contracts alongside the existing static HTML pages so
external AI clients and local quantitative engines (`quant-local`) can safely consume:
- `api/v1/manifest.json`: schema metadata, ascending date/month indices, file sizes & record counts
- `api/v1/daily/{YYYY-MM-DD}.json` + identical mirror `api/v1/latest.json`: overseas risk gate,
  7 macro super-sectors, all 31 Shenwan Level-1 industries (heat, sentiment, ETF divergence),
  risk alerts (with dual timestamps), and 7-day forward calendar
- `api/v1/chains.json`: all 6 industry chains (stages/nodes/ETFs/bottlenecks) + O(1) `symbol_to_chains`
- `api/v1/events_pit/{YYYY-MM}.jsonl`: strict PIT monthly event stream (non-noise, dual timestamps)
- `api/v1/pit_eval.json`: objective PIT L2 verification summary & empirical decay curves
- `api/v1/pre_open_brief.json`: ultra-compact (<= 6 KB) pre-open trading brief aggregating readiness
  gate, overseas quotes, 5-index & sector forecast summary, AI pre-open summary, and top risks/calendar

Hard Guarantees:
- Zero L1 subjective buy/sell recommendations; pure Python 3.11+ stdlib only.
- Strict dual timestamps (`published_at` / `captured_at`, UTC+08:00 ISO-8601).
- Explicit `null` + `missing_reason` for missing data (never silently fills 0.0 for missing quotes).
- SecretLeakGuard + absolute-path sanitization guard before writing any public static file.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from event_radar.briefing import (
    build_plain_briefing,
    build_structured_signals_panel,
    detect_market_edition,
)
from event_radar.chain_pages import _CATEGORY_ORDER, _CHAIN_DISPLAY_ORDER
from event_radar.config import SectorMap, normalize_ashare_code, project_root
from event_radar.dual_market import build_dual_market_summary
from event_radar.impact import build_market_impact_report
from event_radar.macro_rotation import build_macro_sector_signals
from event_radar.magnitude import assess_event_magnitude
from event_radar.models import UTC_PLUS_8, L0Event, L1Fact, now_utc8, now_utc8_iso, parse_iso_utc8
from event_radar.path_tracker import (
    classify_identifier,
    discover_tracker_rule_files,
    load_tracker_rules,
    normalize_identifier,
)
from event_radar.provenance import classify_source_tier
from event_radar.quotes import load_macro_quotes_snapshot, load_price_history_snapshot
from event_radar.scoring import compute_empirical_decay_curves, run_score_replay
from event_radar.security import SecretLeakGuard
from event_radar.sentiment import (
    MACRO_FALLBACK_SECTOR,
    compute_market_sentiment,
    compute_sector_heat_baselines,
    load_sentiment_rules,
)
from event_radar.sessions import (
    build_session_window_spec,
    filter_pairs_for_window,
    recommended_lookback_calendar_days,
)
from event_radar.storage import JsonlArchiveStore
from event_radar.supply_chain import analyze_supply_chain_context, load_supply_chain_registry

API_SCHEMA_VERSION = 1
PRE_OPEN_BRIEF_MAX_BYTES = 6144

# Reject leaked local filesystem paths (Unix home/tmp/root or Windows drive paths) in static exports.
_ABS_PATH_LEAK_RE = re.compile(
    r'(?:^|["\'\s:=(\[])(?:/home/[^/\s"\']+/|/Users/[^/\s"\']+/|/root/[^/\s"\']+|/tmp/[^/\s"\']+|/var/folders/[^/\s"\']+|[A-Za-z]:\\(?:Users|Windows|Program Files|tmp)\\)',
    re.IGNORECASE,
)

_ASHARE_CODE_RE = re.compile(r"\b(\d{6}\.(?:SH|SZ|BJ))\b", re.IGNORECASE)
_HK_CODE_RE = re.compile(r"\b(\d{4,5}\.HK)\b", re.IGNORECASE)
_DATE_IN_TEXT_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})")
_TIME_IN_TEXT_RE = re.compile(r"\b(\d{2}:\d{2})\b")

# Exchange-verified official ticker mapping for public flagship companies already named in
# `cn_players` / `global_players` of `tracker_metals_gold.toml`, `tracker_new_energy_ev.toml`,
# and `tracker_crude_oil.toml` (zero personal holdings, zero guesswork).
_VERIFIED_PLAYER_TICKERS: dict[str, tuple[str, str]] = {
    # Metals & Gold
    "紫金矿业": ("601899.SH", "CN"),
    "山东黄金": ("600547.SH", "CN"),
    "中金黄金": ("600489.SH", "CN"),
    "山金国际": ("000975.SZ", "CN"),
    "赤峰黄金": ("600988.SH", "CN"),
    "兴业银锡": ("000426.SZ", "CN"),
    "盛达资源": ("000603.SZ", "CN"),
    "白银有色": ("601212.SH", "CN"),
    "洛阳钼业": ("603993.SH", "CN"),
    "江西铜业": ("600362.SH", "CN"),
    "铜陵有色": ("000630.SZ", "CN"),
    "西部矿业": ("601168.SH", "CN"),
    "金诚信": ("603979.SH", "CN"),
    "中国铝业": ("601600.SH", "CN"),
    "中国宏桥": ("1378.HK", "HK"),
    "云铝股份": ("000807.SZ", "CN"),
    "神火股份": ("000933.SZ", "CN"),
    "天山铝业": ("002532.SZ", "CN"),
    "南山铝业": ("600219.SH", "CN"),
    "锡业股份": ("000960.SZ", "CN"),
    "华友钴业": ("603799.SH", "CN"),
    "宝钢股份": ("600019.SH", "CN"),
    "中信特钢": ("000708.SZ", "CN"),
    "驰宏锌锗": ("600497.SH", "CN"),
    "天齐锂业": ("002466.SZ", "CN"),
    "赣锋锂业": ("002460.SZ", "CN"),
    "盐湖股份": ("000792.SZ", "CN"),
    "藏格矿业": ("000408.SZ", "CN"),
    "永兴材料": ("002756.SZ", "CN"),
    "中矿资源": ("002738.SZ", "CN"),
    "北方稀土": ("600111.SH", "CN"),
    "中国稀土": ("000831.SZ", "CN"),
    "金力永磁": ("300748.SZ", "CN"),
    "中科三环": ("000970.SZ", "CN"),
    "厦门钨业": ("600549.SH", "CN"),
    "湖南黄金": ("002155.SZ", "CN"),
    "云南锗业": ("002428.SZ", "CN"),
    "国电南瑞": ("600406.SH", "CN"),
    "特变电工": ("600089.SH", "CN"),
    "思源电气": ("002028.SZ", "CN"),
    "海兴电力": ("603556.SH", "CN"),
    "老凤祥": ("600612.SH", "CN"),
    "老铺黄金": ("6181.HK", "HK"),
    "周大福": ("1929.HK", "HK"),
    # New Energy & EV
    "宁德时代": ("300750.SZ", "CN"),
    "比亚迪": ("002594.SZ", "CN"),
    "阳光电源": ("300274.SZ", "CN"),
    "湖南裕能": ("301358.SZ", "CN"),
    "尚太科技": ("001301.SZ", "CN"),
    "天赐材料": ("002709.SZ", "CN"),
    "恩捷股份": ("002812.SZ", "CN"),
    "通威股份": ("600438.SH", "CN"),
    "协鑫科技": ("3800.HK", "HK"),
    "大全能源": ("688303.SH", "CN"),
    "合盛硅业": ("603260.SH", "CN"),
    "隆基绿能": ("601012.SH", "CN"),
    "晶科能源": ("688223.SH", "CN"),
    "晶澳科技": ("002459.SZ", "CN"),
    "天合光能": ("688599.SH", "CN"),
    "福斯特": ("603806.SH", "CN"),
    "福莱特": ("601865.SH", "CN"),
    "东方电缆": ("603606.SH", "CN"),
    "明阳智能": ("601615.SH", "CN"),
    "金风科技": ("002202.SZ", "CN"),
    "海力风电": ("301155.SZ", "CN"),
    "亿纬锂能": ("300014.SZ", "CN"),
    "国轩高科": ("002074.SZ", "CN"),
    "欣旺达": ("300207.SZ", "CN"),
    "中创新航": ("3931.HK", "HK"),
    "德业股份": ("605117.SH", "CN"),
    "锦浪科技": ("300763.SZ", "CN"),
    "固德威": ("688390.SH", "CN"),
    "上能电气": ("300827.SZ", "CN"),
    "海博思创": ("688411.SH", "CN"),
    "阿特斯": ("688472.SH", "CN"),
    "赛力斯": ("601127.SH", "CN"),
    "理想汽车": ("2015.HK", "HK"),
    "小米汽车": ("1810.HK", "HK"),
    "小鹏汽车": ("9868.HK", "HK"),
    "长安汽车": ("000625.SZ", "CN"),
    "德赛西威": ("002920.SZ", "CN"),
    "伯特利": ("603596.SH", "CN"),
    "三峡能源": ("600905.SH", "CN"),
    "龙源电力": ("001289.SZ", "CN"),
    "中国核电": ("601985.SH", "CN"),
    "华能国际": ("600011.SH", "CN"),
    # Crude Oil & Chemicals
    "中国海油": ("600938.SH", "CN"),
    "中国石油": ("601857.SH", "CN"),
    "中国石化": ("600028.SH", "CN"),
    "中国神华": ("601088.SH", "CN"),
    "陕西煤业": ("601225.SH", "CN"),
    "荣盛石化": ("002493.SZ", "CN"),
    "恒力石化": ("600346.SH", "CN"),
    "宝丰能源": ("600989.SH", "CN"),
    "华鲁恒升": ("600426.SH", "CN"),
    "卫星化学": ("002648.SZ", "CN"),
    "东华能源": ("002221.SZ", "CN"),
    "万华化学": ("600309.SH", "CN"),
    "联泓新科": ("003022.SZ", "CN"),
    "金发科技": ("600143.SH", "CN"),
    "普利特": ("002324.SZ", "CN"),
    "桐昆股份": ("601233.SH", "CN"),
    "新凤鸣": ("603225.SH", "CN"),
    "美的集团": ("000333.SZ", "CN"),
    "海尔智家": ("600690.SH", "CN"),
    "赛轮轮胎": ("601058.SH", "CN"),
    "中远海能": ("600026.SH", "CN"),
    # Global US anchors named in global_players
    "纽蒙特 Newmont": ("NEM", "US"),
    "巴里克 Barrick": ("GOLD", "US"),
    "必和必拓 BHP": ("BHP", "US"),
    "力拓 Rio Tinto": ("RIO", "US"),
    "自由港 FCX": ("FCX", "US"),
    "南方铜业 SCCO": ("SCCO", "US"),
    "雅保 Albemarle": ("ALB", "US"),
    "SQM": ("SQM", "US"),
    "MP Materials": ("MP", "US"),
    "伊顿 Eaton": ("ETN", "US"),
    "特斯拉 Tesla": ("TSLA", "US"),
    "First Solar": ("FSLR", "US"),
    "Enphase": ("ENPH", "US"),
    "Fluence": ("FLNC", "US"),
    "Mobileye": ("MBLY", "US"),
    "QuantumScape": ("QS", "US"),
    "GE Vernova": ("GEV", "US"),
}

_OVERSEAS_INDICATOR_SPECS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("ndx", "纳斯达克综合", ("NDX", "US_QQQ")),
    ("spx", "标普500", ("SPX", "US_SPY")),
    ("sox", "美股半导体", ("SOX", "SEMI", "US_SMH")),
    ("vix", "VIX恐慌指数", ("VIX",)),
    ("us10y", "10Y美债收益率", ("US10Y",)),
    ("dxy", "美元指数", ("DXY",)),
    ("usdcnh", "离岸人民币", ("USDCNH",)),
    ("brent", "布伦特原油", ("BRENT", "WTI")),
    ("gold", "国际黄金", ("XAU", "SH_AU")),
    ("copper", "伦铜", ("LME_CU", "SH_CU")),
)


def normalize_security_symbol(raw: str) -> tuple[str, str]:
    """Standardize a stock/ETF/ticker string to `(symbol, market)` (`CN` | `HK` | `US` | ``).

    A-share codes are strictly normalized to `600000.SH` / `000001.SZ` / `920001.BJ`.
    """
    s = str(raw or "").strip()
    if not s:
        return "", ""
    # Strip trailing Chinese company name if space-separated (e.g. "601138.SH 工业富联")
    tok = s.split()[0].strip()
    upper = tok.upper()

    # Prefix forms like sh600000 / sz000001 / bj430047
    m_pref = re.fullmatch(r"(SH|SZ|BJ)(\d{6})", upper)
    if m_pref:
        return f"{m_pref.group(2)}.{m_pref.group(1)}", "CN"

    # Bare 6-digit A-share code
    if len(upper) == 6 and upper.isdigit():
        return normalize_ashare_code(upper), "CN"

    # Standard A-share code with exchange suffix
    if re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", upper):
        return upper, "CN"

    # HK code
    m_hk = re.fullmatch(r"(\d{1,5})\.HK", upper)
    if m_hk:
        return f"{m_hk.group(1).zfill(4)}.HK", "HK"

    # US ticker (strip optional gb_ prefix)
    if upper.startswith("GB_") and len(upper) > 3:
        upper = upper[3:]
    norm = normalize_identifier(upper)
    kind = classify_identifier(norm)
    if kind == "cn":
        return norm, "CN"
    if kind == "hk":
        return norm, "HK"
    if kind == "us":
        return norm, "US"
    return "", ""


def assert_safe_public_export(text: str, *, guard: SecretLeakGuard, context: str) -> None:
    """Verify public static export contains zero secrets and zero leaked local absolute paths."""
    guard.assert_clean(text, context=context)
    m = _ABS_PATH_LEAK_RE.search(text)
    if m:
        raise ValueError(f"Potential local filesystem path leak detected in {context}: {m.group(0)!r}")


def _write_public_text(path: Path, text: str, *, guard: SecretLeakGuard, context: str) -> int:
    assert_safe_public_export(text, guard=guard, context=context)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return len(text.encode("utf-8"))


def _determine_session_phase(as_of_date: str, now_dt: datetime) -> str:
    """Return `pre_open | intraday | post_close | overnight` strictly from UTC+8 clock."""
    today_str = now_dt.strftime("%Y-%m-%d")
    if as_of_date < today_str:
        return "post_close"
    t = now_dt.time()
    if time(7, 0) <= t < time(9, 25):
        return "pre_open"
    if time(9, 25) <= t <= time(15, 0):
        return "intraday"
    if time(15, 0) < t < time(20, 0):
        return "post_close"
    return "overnight"


def _direction_from_score(score: float | None, *, pos_thr: float = 10.0, neg_thr: float = -10.0) -> str:
    if score is None:
        return "neutral"
    if score >= pos_thr:
        return "bullish"
    if score <= neg_thr:
        return "bearish"
    return "neutral"


def build_chains_api_payload(
    *,
    sector_map: SectorMap | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Build `api/v1/chains.json` with all 6 chains and O(1) standardized `symbol_to_chains` index."""
    smap = sector_map or SectorMap.load()
    gen_ts = generated_at or now_utc8_iso()

    cfgs = [load_tracker_rules(p) for p in discover_tracker_rule_files()]
    cfgs.sort(
        key=lambda c: (
            _CATEGORY_ORDER.get(str(c.get("category_id", "")), 99),
            _CHAIN_DISPLAY_ORDER.get(str(c.get("id", "")), 99),
            str(c.get("id", "")),
        )
    )

    chains_out: list[dict[str, Any]] = []
    symbol_to_chains: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_sym_links: set[tuple[str, str, str]] = set()

    def _register_symbol(
        *,
        sym: str,
        market: str,
        company_name: str,
        chain_id: str,
        chain_name: str,
        stage_index: int,
        stage_name: str,
        node_id: str,
        node_name: str,
        role: str,
        bottleneck_note: str | None,
        sw_sector: str,
    ) -> None:
        if not sym:
            return
        dedup_k = (sym, chain_id, node_id)
        if dedup_k in seen_sym_links:
            return
        seen_sym_links.add(dedup_k)
        symbol_to_chains[sym].append(
            {
                "chain_id": chain_id,
                "chain_name": chain_name,
                "stage_index": stage_index,
                "stage_name": stage_name,
                "node_id": node_id,
                "node_name": node_name,
                "market": market or "CN",
                "company_name": company_name,
                "role": role,
                "bottleneck_note": bottleneck_note,
                "sw_sector": sw_sector or None,
            }
        )

    for cfg in cfgs:
        chain_id = str(cfg.get("id") or "").strip()
        if not chain_id:
            continue
        chain_name = str(cfg.get("short_name") or cfg.get("name") or chain_id).strip()
        full_name = str(cfg.get("name") or chain_name).strip()
        intro = cfg.get("intro") if isinstance(cfg.get("intro"), dict) else {}
        parent_sectors = [str(s).strip() for s in (cfg.get("parent_sectors") or []) if str(s).strip()]

        # Collect chain ETFs (explicit node etf_symbols + parent SW sector ETFs)
        etfs: list[str] = []
        etf_seen: set[str] = set()

        def _append_etf(raw_etf: str, target_etfs: list[str] = etfs, target_seen: set[str] = etf_seen) -> None:
            sym, _mkt = normalize_security_symbol(raw_etf)
            if sym and sym not in target_seen:
                target_seen.add(sym)
                target_etfs.append(sym)

        for sec_nm in parent_sectors:
            sec_def = smap.by_name.get(sec_nm)
            if sec_def and sec_def.etf_symbol:
                _append_etf(sec_def.etf_symbol)

        stage_defs: dict[int, dict[str, Any]] = {}
        for idx, st in enumerate(cfg.get("stages") or []):
            if not isinstance(st, dict):
                continue
            s_idx = int(st.get("index", idx))
            stage_defs[s_idx] = {
                "stage_index": s_idx,
                "stage_id": str(st.get("id") or f"stage_{s_idx}"),
                "stage_name": str(st.get("name") or st.get("short_name") or f"Stage {s_idx}"),
                "short_name": str(st.get("short_name") or st.get("name") or ""),
                "description": str(st.get("description") or "").strip() or None,
                "nodes": [],
            }

        for node in cfg.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            nid = str(node.get("id") or "").strip()
            nname = str(node.get("name") or node.get("short_name") or nid).strip()
            s_idx = int(node.get("stage", 0))
            if s_idx not in stage_defs:
                stage_defs[s_idx] = {
                    "stage_index": s_idx,
                    "stage_id": f"stage_{s_idx}",
                    "stage_name": f"Stage {s_idx}",
                    "short_name": f"Stage {s_idx}",
                    "description": None,
                    "nodes": [],
                }
            stage_obj = stage_defs[s_idx]
            sw_sec = str(node.get("sw_sector") or "").strip()
            node_etf_raw = str(node.get("etf_symbol") or "").strip()
            node_etf, _ = normalize_security_symbol(node_etf_raw)
            if node_etf:
                _append_etf(node_etf)

            role_txt = str(node.get("role") or "").strip()
            bottleneck_raw = str(node.get("bottleneck") or node.get("pricing_power") or "").strip()
            bottleneck_note = bottleneck_raw or None

            # Extract standardized constituent entities from `companies`, `symbol`, `cn_players`, `global_players`
            node_entities: list[dict[str, Any]] = []
            ent_seen: set[str] = set()

            def _add_entity(
                cname: str,
                sym: str,
                mkt: str,
                crole: str,
                *,
                _ent_seen: set[str] = ent_seen,
                _node_entities: list[dict[str, Any]] = node_entities,
                _role_txt: str = role_txt,
                _bn: str | None = bottleneck_note,
                _cid: str = chain_id,
                _cname: str = chain_name,
                _sidx: int = s_idx,
                _sname: str = stage_obj["stage_name"],
                _nid: str = nid,
                _nname: str = nname,
                _sw: str = sw_sec,
            ) -> None:
                if not sym or sym in _ent_seen:
                    return
                _ent_seen.add(sym)
                _node_entities.append(
                    {
                        "name": cname,
                        "market": mkt or "CN",
                        "symbol": sym,
                        "role": crole or _role_txt[:80],
                        "bottleneck_note": _bn,
                    }
                )
                _register_symbol(
                    sym=sym,
                    market=mkt or "CN",
                    company_name=cname,
                    chain_id=_cid,
                    chain_name=_cname,
                    stage_index=_sidx,
                    stage_name=_sname,
                    node_id=_nid,
                    node_name=_nname,
                    role=crole or _role_txt[:80],
                    bottleneck_note=_bn,
                    sw_sector=_sw,
                )

            # 1) Explicit `companies` table
            for comp in node.get("companies") or []:
                if not isinstance(comp, dict):
                    continue
                raw_code = str(comp.get("code") or comp.get("symbol") or "").strip()
                sym, mkt = normalize_security_symbol(raw_code)
                if not sym:
                    continue
                explicit_mkt = str(comp.get("market") or "").strip().upper()
                if explicit_mkt in ("CN", "US", "HK"):
                    mkt = explicit_mkt
                cname = str(comp.get("name") or sym).strip()
                cnote = str(comp.get("note") or role_txt[:60]).strip()
                _add_entity(cname, sym, mkt, cnote)

            # 2) Inline codes inside `node["symbol"]` (e.g. tracker_crude_oil.toml)
            sym_field = str(node.get("symbol") or "")
            for m in _ASHARE_CODE_RE.finditer(sym_field):
                s_norm, m_norm = normalize_security_symbol(m.group(1))
                _add_entity(nname, s_norm, m_norm, role_txt[:60])
            for m in _HK_CODE_RE.finditer(sym_field):
                s_norm, m_norm = normalize_security_symbol(m.group(1))
                _add_entity(nname, s_norm, m_norm, role_txt[:60])

            # 3) Verified player names in `cn_players` & `global_players` (covers metals_gold & new_energy_ev)
            for p_raw in (*(node.get("cn_players") or []), *(node.get("global_players") or [])):
                p_str = str(p_raw or "").strip()
                if not p_str:
                    continue
                # Extract any explicit code inside parentheses e.g. "黄金 ETF (518880.SH)"
                found_explicit = False
                for m in _ASHARE_CODE_RE.finditer(p_str):
                    s_norm, m_norm = normalize_security_symbol(m.group(1))
                    if s_norm:
                        _append_etf(s_norm)
                        found_explicit = True
                if found_explicit:
                    continue
                # Match verified public company names
                base_name = p_str.split("(")[0].split("（")[0].strip()
                hit = _VERIFIED_PLAYER_TICKERS.get(p_str) or _VERIFIED_PLAYER_TICKERS.get(base_name)
                if hit is None:
                    for vname, pair in _VERIFIED_PLAYER_TICKERS.items():
                        if vname in p_str:
                            hit = pair
                            base_name = vname
                            break
                if hit is not None:
                    _add_entity(base_name, hit[0], hit[1], role_txt[:60])

            # Also check node keywords for verified crude_oil A-share companies
            if not node_entities and chain_id == "crude_oil_plastics":
                for kw in node.get("keywords") or []:
                    kw_s = str(kw or "").strip()
                    if kw_s in _VERIFIED_PLAYER_TICKERS:
                        s_norm, m_norm = _VERIFIED_PLAYER_TICKERS[kw_s]
                        _add_entity(kw_s, s_norm, m_norm, role_txt[:60])

            # Choose representative primary symbol/market for the node itself
            rep_sym: str | None = None
            rep_mkt = "GLOBAL"
            if node_entities:
                rep_sym = node_entities[0]["symbol"]
                rep_mkt = node_entities[0]["market"]
            elif node_etf:
                rep_sym = node_etf
                rep_mkt = "CN"
            elif node.get("quote_key"):
                q_sym, q_mkt = normalize_security_symbol(str(node["quote_key"]))
                rep_sym = q_sym or str(node["quote_key"]).strip()
                rep_mkt = q_mkt or "GLOBAL"

            stage_obj["nodes"].append(
                {
                    "node_id": nid,
                    "name": nname,
                    "short_name": str(node.get("short_name") or nname),
                    "market": rep_mkt,
                    "symbol": rep_sym,
                    "etf_symbol": node_etf or None,
                    "sw_sector": sw_sec or None,
                    "role": role_txt,
                    "bottleneck_note": bottleneck_note,
                    "track_metrics": list(node.get("track_metrics") or [])[:5],
                    "entities": node_entities,
                }
            )

        stages_list = [stage_defs[k] for k in sorted(stage_defs.keys())]
        chains_out.append(
            {
                "chain_id": chain_id,
                "name": full_name,
                "short_name": chain_name,
                "category": str(cfg.get("category") or cfg.get("commodity_group") or ""),
                "icon": str(cfg.get("icon") or "🧬"),
                "tagline": str(intro.get("tagline") or cfg.get("subtitle") or "").strip(),
                "parent_sectors": parent_sectors,
                "etfs": etfs,
                "core_bottlenecks": list(intro.get("core_bottlenecks") or []),
                "stages": stages_list,
            }
        )

    # Also enrich symbol_to_chains from `rules/supply_chain_entities.toml` for any A-share leader not yet mapped
    try:
        sc_reg = load_supply_chain_registry()
        for ent in sc_reg.entities:
            target_chain_id = "nvidia_ai_chain" if (set(ent.sectors) & {"电子", "通信", "计算机"}) else "new_energy_ev_chain"
            target_chain_name = "英伟达 AI 算力链" if target_chain_id == "nvidia_ai_chain" else "新能源与智驾链"
            for raw_s in ent.a_share_stocks:
                parts = raw_s.strip().split(None, 1)
                sym, mkt = normalize_security_symbol(parts[0] if parts else raw_s)
                if not sym:
                    continue
                cname = parts[1].strip() if len(parts) > 1 else sym
                _register_symbol(
                    sym=sym,
                    market=mkt or "CN",
                    company_name=cname,
                    chain_id=target_chain_id,
                    chain_name=target_chain_name,
                    stage_index=2,
                    stage_name="供应链映射节点",
                    node_id=f"sc_{ent.id}",
                    node_name=ent.name,
                    role=ent.role,
                    bottleneck_note=None,
                    sw_sector=ent.sectors[0] if ent.sectors else "",
                )
    except Exception:  # noqa: BLE001
        pass

    sorted_index = {
        sym: sorted(links, key=lambda x: (x["chain_id"], x["stage_index"], x["node_id"]))
        for sym, links in sorted(symbol_to_chains.items())
    }

    return {
        "schema_version": API_SCHEMA_VERSION,
        "generated_at": gen_ts,
        "chain_count": len(chains_out),
        "symbol_count": len(sorted_index),
        "chains": chains_out,
        "symbol_to_chains": sorted_index,
    }


def _extract_event_symbols(ev: L0Event, fact: L1Fact) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        sym, _ = normalize_security_symbol(raw)
        if sym and sym not in seen:
            seen.add(sym)
            out.append(sym)

    for t in fact.linked_targets:
        _add(t)
    for m in _ASHARE_CODE_RE.finditer(f"{ev.title} {fact.fact_summary} {ev.url}"):
        _add(m.group(1))
    return out


def _infer_event_chains(
    symbols: list[str],
    industries: list[str],
    symbol_to_chains: dict[str, list[dict[str, Any]]],
    blob: str,
    event_type: str,
    is_unexpected: bool,
) -> list[str]:
    chains: list[str] = []
    seen: set[str] = set()
    for sym in symbols:
        for link in symbol_to_chains.get(sym, []):
            cid = str(link.get("chain_id") or "")
            if cid and cid not in seen:
                seen.add(cid)
                chains.append(cid)
    if not chains:
        sc = analyze_supply_chain_context(blob, is_unexpected=is_unexpected, event_type=event_type)
        for raw_s in sc.inferred_stocks:
            sym, _ = normalize_security_symbol(raw_s)
            for link in symbol_to_chains.get(sym, []):
                cid = str(link.get("chain_id") or "")
                if cid and cid not in seen:
                    seen.add(cid)
                    chains.append(cid)
    return chains[:4]


def _extract_upcoming_calendar_7d(
    pairs: list[tuple[L0Event, L1Fact | None]],
    *,
    as_of_date: str,
) -> list[dict[str, Any]]:
    """Extract upcoming 7-day macro / earnings / auction / unlock events cleanly from archived struct-v1 facts."""
    panel = build_structured_signals_panel(pairs, max_per_tab=30)
    cal_tab = next((t for t in panel.get("tabs", []) if t.get("id") == "calendar"), None)
    if not cal_tab:
        return []

    try:
        start_d = date.fromisoformat(as_of_date)
        end_d_str = (start_d + timedelta(days=7)).isoformat()
    except ValueError:
        end_d_str = "9999-12-31"

    out: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    for item in cal_tab.get("items") or []:
        summary = str(item.get("summary") or "").strip()
        if not summary or summary in seen_titles:
            continue
        seen_titles.add(summary)
        kind = str(item.get("kind") or "macro_calendar")
        m_d = _DATE_IN_TEXT_RE.search(summary)
        ev_date = m_d.group(1) if m_d else str(item.get("captured_at") or "")[:10]
        if ev_date and (ev_date < as_of_date or ev_date > end_d_str):
            # Keep items dated today..+7d; skip expired calendar rows
            if ev_date < as_of_date:
                continue
        m_t = _TIME_IN_TEXT_RE.search(summary)
        ev_time = m_t.group(1) if m_t else None

        if kind == "earnings_calendar_us":
            cat, country = "earnings", "US"
        elif kind == "treasury_auction":
            cat, country = "treasury_auction", "US"
        elif kind == "unlock_calendar":
            cat, country = "unlock", "CN"
        else:
            cat = "macro"
            if any(k in summary for k in ("中国", "社融", "LPR", "MLF", "统计局", "央行")):
                country = "CN"
            elif any(k in summary for k in ("欧元区", "欧洲央行", "德国", "英国")):
                country = "EU"
            elif any(k in summary for k in ("日本", "日央行")):
                country = "JP"
            else:
                country = "US"

        imp = "high" if (item.get("is_unexpected") or any(k in summary for k in ("FOMC", "CPI", "非农", "PCE", "GDP", "利率", "英伟达", "苹果", "LPR"))) else "medium"
        out.append(
            {
                "date": ev_date or None,
                "time": ev_time,
                "country": country,
                "importance": imp,
                "title": summary,
                "category": cat,
                "source": str(item.get("source") or ""),
                "captured_at": str(item.get("captured_at") or ""),
                "url": str(item.get("url") or ""),
            }
        )

    out.sort(key=lambda x: (str(x.get("date") or "9999-99-99"), 0 if x["importance"] == "high" else 1, x["title"]))
    return out[:25]


def _build_overseas_risk_gate_v1(
    macro_report: dict[str, Any],
    quotes: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    raw_gate = macro_report.get("us_risk_gate") or {}
    indicators: dict[str, dict[str, Any]] = {}
    latest_as_of: str | None = None
    available_count = 0

    for ind_id, ind_name, candidates in _OVERSEAS_INDICATOR_SPECS:
        matched_q: dict[str, Any] | None = None
        matched_key = candidates[0]
        for cand in candidates:
            q = quotes.get(cand)
            if isinstance(q, dict) and (q.get("price") is not None or q.get("change_pct") is not None):
                matched_q = q
                matched_key = cand
                break
        if matched_q is not None:
            available_count += 1
            as_of = str(matched_q.get("as_of") or "").strip() or None
            if as_of and (latest_as_of is None or as_of > latest_as_of):
                latest_as_of = as_of
            px = matched_q.get("price")
            chg = matched_q.get("change_pct")
            indicators[ind_id] = {
                "key": matched_key,
                "name": ind_name,
                "price": None if px is None else round(float(px), 4),
                "pct_chg": None if chg is None else round(float(chg), 3),
                "unit": str(matched_q.get("unit") or ""),
                "as_of": as_of,
                "trade_date": str(matched_q.get("trade_date") or "").strip() or None,
                "missing_reason": None if chg is not None else "change_pct_unavailable",
            }
        else:
            indicators[ind_id] = {
                "key": matched_key,
                "name": ind_name,
                "price": None,
                "pct_chg": None,
                "unit": "",
                "as_of": None,
                "trade_date": None,
                "missing_reason": "quote_unavailable",
            }

    return {
        "score": None if available_count == 0 else raw_gate.get("risk_score"),
        "regime": str(raw_gate.get("level") or "neutral"),
        "label": str(raw_gate.get("label") or ""),
        "advice": str(raw_gate.get("advice") or ""),
        "updated_at": latest_as_of,
        "missing_reason": None if available_count > 0 else "no_overseas_quotes",
        "indicators": indicators,
    }


def _quotes_for_historical_date(
    price_history: dict[str, list[dict[str, Any]]],
    date_str: str,
) -> dict[str, dict[str, Any]]:
    """Derive strict PIT quote snapshot for historical `date_str` using ONLY bars with `d <= date_str`."""
    out: dict[str, dict[str, Any]] = {}
    for key, bars in price_history.items():
        if not isinstance(bars, list) or len(bars) < 2:
            continue
        prior = [b for b in bars if isinstance(b, dict) and str(b.get("d") or "")[:10] <= date_str and b.get("c") is not None]
        if len(prior) < 2:
            continue
        b_last = prior[-1]
        b_prev = prior[-2]
        last_d = str(b_last.get("d") or "")[:10]
        # Avoid stale quotes older than 5 calendar days from target date
        try:
            if (date.fromisoformat(date_str) - date.fromisoformat(last_d)).days > 5:
                continue
        except ValueError:
            continue
        c1 = float(b_last["c"])
        c0 = float(b_prev["c"])
        if c0 <= 0:
            continue
        out[key] = {
            "price": round(c1, 4),
            "change_pct": round((c1 / c0 - 1.0) * 100.0, 3),
            "trade_date": last_d,
            "as_of": f"{last_d}T16:00:00+08:00",
            "unit": "",
        }
    return out


def _build_daily_v1_payload(
    *,
    date_str: str,
    win_pairs: list[tuple[L0Event, L1Fact | None]],
    baseline_pairs: list[tuple[L0Event, L1Fact | None]],
    store: JsonlArchiveStore,
    sector_map: SectorMap,
    quotes: dict[str, dict[str, Any]],
    price_history: dict[str, list[dict[str, Any]]],
    l2_all: list[Any],
    chain_cfgs: list[dict[str, Any]],
    symbol_to_chains: dict[str, list[dict[str, Any]]],
    rules_path: Path | None,
    generated_at: str,
    now_dt: datetime,
    is_latest_day: bool,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Compute one day's standardized `api/v1/daily/{date}.json` payload."""
    rules = load_sentiment_rules(rules_path)
    fresh_cfg = rules.get("freshness") or {}
    ret_cfg = rules.get("session_retention") or {}
    lookback_days = int(fresh_cfg.get("rolling_lookback_days", 14))
    if bool(fresh_cfg.get("rolling_lookback_auto", True)):
        gammas = [
            float(v)
            for k, v in ret_cfg.items()
            if k not in ("rumor_multiplier", "min_effective_weight") and isinstance(v, (int, float))
        ]
        if gammas:
            lookback_days = max(
                lookback_days,
                recommended_lookback_calendar_days(max(gammas), float(ret_cfg.get("min_effective_weight", 0.10))),
            )

    day_quotes = quotes if is_latest_day else _quotes_for_historical_date(price_history, date_str)
    spec = build_session_window_spec(
        date_str=date_str,
        window="rolling",
        lookback_days=lookback_days,
    )
    filtered_pairs = filter_pairs_for_window(win_pairs, spec)
    snap = compute_market_sentiment(
        pairs=filtered_pairs,
        date_str=date_str,
        window="rolling",
        rules_path=rules_path,
        sector_map=sector_map,
        as_of_utc8=spec.as_of_utc8,
        apply_decay=spec.apply_decay,
        target_session_label=spec.target_session_label,
        price_history=price_history,
        quotes=day_quotes if day_quotes else None,
    )

    l0_slice = [ev for ev, _ in filtered_pairs] if is_latest_day else []
    l1_slice = {ev.event_id: f for ev, f in filtered_pairs if f is not None} if is_latest_day else {}
    impact_full = build_market_impact_report(
        store=store,
        snapshot=snap,
        quotes=day_quotes,
        price_history=price_history,
        sector_map=sector_map,
        l0_events=l0_slice,
        l1_facts=l1_slice,
        max_shocks=16,
        max_cases=20 if is_latest_day else 0,
    )
    l1_lookup = {ev.event_id: f for ev, f in filtered_pairs if f is not None}

    etf_lookup: dict[str, dict[str, Any]] = {}
    for r in impact_full.get("sector_alignment", []):
        etf_lookup[str(r["sector"])] = {
            "symbol": r.get("etf_symbol", ""),
            "name": r.get("etf_name", ""),
            "is_proxy": bool(r.get("etf_is_proxy", False)),
            "price": r.get("etf_price"),
            "change_1d_pct": r.get("etf_change_1d_pct"),
            "change_5d_pct": r.get("etf_change_5d_pct"),
        }

    dm_full = build_dual_market_summary(
        pairs=filtered_pairs,
        cn_snapshot=snap,
        quotes=day_quotes,
        price_history=price_history,
        etf_lookup=etf_lookup,
        chain_cfgs=chain_cfgs,
        as_of_utc8=spec.as_of_utc8,
        apply_decay=spec.apply_decay,
        rules_path=rules_path,
    )
    heat_baselines = compute_sector_heat_baselines(
        baseline_pairs,
        target_date=date_str,
        sector_map=sector_map,
    )
    cn_heat = (heat_baselines or {}).get("cn") or {}

    plain_brief = build_plain_briefing(
        dual_market=dm_full,
        snapshot=snap,
        quotes=day_quotes,
        impact_report=impact_full if is_latest_day else None,
        date_str=date_str,
        window="rolling",
    )
    macro_report = build_macro_sector_signals(
        dual_market=dm_full,
        quotes=day_quotes,
        price_history=price_history,
        heat_baselines=heat_baselines,
        l2_records=l2_all,
        chain_cfgs=chain_cfgs,
        sector_map=sector_map,
        date_str=date_str,
    )

    l0_by_id = {ev.event_id: ev for ev, _ in filtered_pairs}
    row_by_sec = {r.sector: r for r in snap.sectors}

    # --- 1) Macro Super-Sectors (7) ---
    macro_sectors_out: list[dict[str, Any]] = []
    for mrow in macro_report.get("super_sectors") or []:
        etf_chg = mrow.get("etf_1d")
        pulse_sc = float(mrow.get("pulse_score") or 0.0)
        swing_sc = float(mrow.get("swing_score") or 0.0)
        comb = 0.5 * pulse_sc + 0.5 * swing_sc
        cats: list[dict[str, Any]] = []
        for tev in (mrow.get("top_events") or [])[:5]:
            eid = str(tev.get("event_id") or "")
            ev_obj = l0_by_id.get(eid)
            cats.append(
                {
                    "event_id": eid,
                    "published_at": ev_obj.published_at if ev_obj else None,
                    "captured_at": str(tev.get("captured_at") or (ev_obj.captured_at if ev_obj else "")),
                    "summary": str(tev.get("summary") or ""),
                    "polarity": str(tev.get("polarity") or "neutral"),
                    "sector": str(tev.get("sector") or ""),
                    "url": str(tev.get("url") or ""),
                }
            )
        macro_sectors_out.append(
            {
                "id": str(mrow.get("id") or ""),
                "name": str(mrow.get("name") or ""),
                "style": str(mrow.get("style") or ""),
                "pulse_1_3d_score": round(pulse_sc, 2),
                "swing_3_10d_score": round(swing_sc, 2),
                "pulse_label": str(mrow.get("pulse_label") or ""),
                "swing_label": str(mrow.get("swing_label") or ""),
                "direction": _direction_from_score(comb, pos_thr=12.0, neg_thr=-12.0),
                "etf_symbol": str(mrow.get("primary_etf") or "") or None,
                "etf_name": str(mrow.get("primary_etf_name") or "") or None,
                "etf_pct_chg": None if etf_chg is None else round(float(etf_chg), 3),
                "pos_60d_pct": mrow.get("pos_60d"),
                "crowded": bool(mrow.get("crowded", False)),
                "missing_reason": None if etf_chg is not None else "no_etf_quote",
                "catalysts": cats,
            }
        )

    # --- 2) All 31 Shenwan Level-1 Industries ---
    sw_defs = [s for s in sector_map.sectors if s.name != MACRO_FALLBACK_SECTOR]
    # Cross-sectional Z-scores for both sentiment_index and available ETF 1d returns
    sec_sent_vals = [float(row_by_sec[s.name].sentiment_index) if s.name in row_by_sec else 0.0 for s in sw_defs]
    s_mu = sum(sec_sent_vals) / len(sec_sent_vals) if sec_sent_vals else 0.0
    s_sd = math.sqrt(sum((v - s_mu) ** 2 for v in sec_sent_vals) / len(sec_sent_vals)) if sec_sent_vals else 0.0

    etf_chgs_avail = [
        float(etf_lookup[s.name]["change_1d_pct"])
        for s in sw_defs
        if s.name in etf_lookup and etf_lookup[s.name].get("change_1d_pct") is not None
    ]
    e_mu = sum(etf_chgs_avail) / len(etf_chgs_avail) if etf_chgs_avail else 0.0
    e_sd = (
        math.sqrt(sum((v - e_mu) ** 2 for v in etf_chgs_avail) / len(etf_chgs_avail))
        if len(etf_chgs_avail) >= 3
        else 0.0
    )

    sw_industries_out: list[dict[str, Any]] = []
    for s_def in sw_defs:
        sname = s_def.name
        srow = row_by_sec.get(sname)
        s_idx = round(float(srow.sentiment_index), 2) if srow else 0.0
        s_fast = round(float(srow.fast_index), 2) if srow else 0.0
        s_slow = round(float(srow.slow_index), 2) if srow else 0.0
        s_cs_z = round((s_idx - s_mu) / s_sd, 3) if s_sd > 1e-6 else 0.0

        etf_info = etf_lookup.get(sname) or {}
        etf_chg = etf_info.get("change_1d_pct")
        etf_chg_f = None if etf_chg is None else round(float(etf_chg), 3)

        h_entry = cn_heat.get(sname) or {}
        heat_mult = round(float(h_entry["ratio"]), 2) if h_entry.get("ratio") is not None else None

        div_score: float | None = None
        div_label: str | None = None
        missing_reason: str | None = None
        if etf_chg_f is None:
            missing_reason = "no_etf_quote"
        else:
            if e_sd > 1e-6 and s_sd > 1e-6:
                etf_z = (etf_chg_f - e_mu) / e_sd
                div_score = round(s_cs_z - etf_z, 3)
            else:
                # Fallback normalized gap when cross-sectional variance is degenerate
                div_score = round((s_idx / 100.0) - max(-1.0, min(1.0, etf_chg_f / 3.0)), 3)
            if s_idx >= 12.0 and etf_chg_f <= -0.5:
                div_label = "消息偏暖·盘面偏弱"
            elif s_idx <= -12.0 and etf_chg_f >= 0.5:
                div_label = "消息偏冷·盘面走强"
            elif s_idx >= 12.0 and etf_chg_f >= 0.5:
                div_label = "多头共振"
            elif s_idx <= -12.0 and etf_chg_f <= -0.5:
                div_label = "空头共振"
            else:
                div_label = "均衡"

        pi_vals = [c.priced_in_factor for c in srow.events] if srow and srow.events else []
        top_evs: list[dict[str, Any]] = []
        if srow:
            for c in srow.events[:5]:
                ev_obj = l0_by_id.get(c.event_id)
                top_evs.append(
                    {
                        "event_id": c.event_id,
                        "published_at": (ev_obj.published_at if ev_obj else c.published_at) or None,
                        "captured_at": c.captured_at,
                        "title": ev_obj.title if ev_obj else (c.title or c.summary),
                        "summary": c.summary or c.title,
                        "fact_polarity": c.fact_polarity,
                        "event_type": c.event_type,
                        "url": c.url,
                    }
                )

        sw_industries_out.append(
            {
                "sw_name": sname,
                "sw_code": s_def.sw_code or None,
                "etf_symbol": s_def.etf_symbol or None,
                "etf_name": s_def.etf_name or None,
                "etf_pct_chg": etf_chg_f,
                "news_heat_mult": heat_mult,
                "sentiment_score": s_idx,
                "sent_fast": s_fast,
                "sent_slow": s_slow,
                "sent_cs_z": s_cs_z,
                "priced_in_avg": round(sum(pi_vals) / len(pi_vals), 3) if pi_vals else None,
                "divergence_score": div_score,
                "divergence_label": div_label,
                "missing_reason": missing_reason,
                "direction": _direction_from_score(s_idx),
                "event_count": srow.total_count if srow else 0,
                "top_events": top_evs,
            }
        )

    # --- 3) Risk & Breaking Shock Alerts (dual timestamps + standardized symbols + chains) ---
    risk_alerts_out: list[dict[str, Any]] = []
    seen_alert_ids: set[str] = set()

    for sh in impact_full.get("top_shocks") or []:
        eid = str(sh.get("event_id") or "")
        if not eid or eid in seen_alert_ids:
            continue
        seen_alert_ids.add(eid)
        ev_obj = l0_by_id.get(eid)
        fact_obj = l1_lookup.get(eid)
        syms = _extract_event_symbols(ev_obj, fact_obj) if (ev_obj and fact_obj) else []
        for s_item in sh.get("a_share_stocks") or []:
            sym, _ = normalize_security_symbol(str(s_item.get("code") or ""))
            if sym and sym not in syms:
                syms.append(sym)
        inds = list(fact_obj.sectors) if fact_obj and fact_obj.sectors else ([str(sh.get("sector"))] if sh.get("sector") else [])
        blob = f"{sh.get('title', '')} {sh.get('summary', '')}"
        chains = _infer_event_chains(syms, inds, symbol_to_chains, blob, str(sh.get("event_type") or ""), bool(sh.get("is_unexpected", True)))
        sc_val = float(sh.get("shock_score") or 0.0)
        sev = "critical" if (sc_val >= 35.0 or (sh.get("event_type") == "risk_negative" and sh.get("confirmation_level") == "official")) else ("high" if sc_val >= 20.0 else "medium")
        risk_alerts_out.append(
            {
                "event_id": eid,
                "published_at": sh.get("published_at") or (ev_obj.published_at if ev_obj else None),
                "captured_at": str(sh.get("captured_at") or (ev_obj.captured_at if ev_obj else "")),
                "source": str(sh.get("source") or (ev_obj.source if ev_obj else "")),
                "source_tier": classify_source_tier(str(sh.get("source") or "")),
                "severity": sev,
                "event_type": str(sh.get("event_type") or ""),
                "fact_polarity": str(sh.get("fact_polarity") or "negative"),
                "confirmation_level": str(sh.get("confirmation_level") or "media_reported"),
                "symbols": syms,
                "industries": inds,
                "chains": chains,
                "title": str(sh.get("title") or ""),
                "summary": str(sh.get("summary") or sh.get("title") or ""),
                "url": str(sh.get("url") or ""),
            }
        )

    # Supplement with direct same-day official risk_negative or blockbuster unexpected events
    day_risk_cands = [
        (ev, f)
        for ev, f in filtered_pairs
        if f is not None
        and not f.is_noise
        and ev.date_shard() == date_str
        and ev.event_id not in seen_alert_ids
        and (f.event_type == "risk_negative" or (f.is_unexpected and f.confirmation_level == "official"))
    ]
    day_risk_cands.sort(
        key=lambda pf: (
            1 if pf[1].event_type == "risk_negative" else 0,
            1 if pf[1].confirmation_level == "official" else 0,
            1 if pf[1].is_unexpected else 0,
            pf[0].captured_at,
        ),
        reverse=True,
    )
    for ev, f in day_risk_cands[: max(0, 30 - len(risk_alerts_out))]:
        seen_alert_ids.add(ev.event_id)
        syms = _extract_event_symbols(ev, f)
        inds = [s for s in f.sectors if s and s != MACRO_FALLBACK_SECTOR]
        blob = f"{ev.title} {f.fact_summary} {ev.snippet}"
        chains = _infer_event_chains(syms, inds, symbol_to_chains, blob, f.event_type, f.is_unexpected)
        mag = assess_event_magnitude(f, title=ev.title, snippet=ev.snippet)
        sev = (
            "critical"
            if (f.event_type == "risk_negative" and f.confirmation_level == "official" and mag.tier in ("blockbuster", "significant"))
            else ("high" if (f.event_type == "risk_negative" or mag.tier == "blockbuster") else "medium")
        )
        risk_alerts_out.append(
            {
                "event_id": ev.event_id,
                "published_at": ev.published_at,
                "captured_at": ev.captured_at,
                "source": ev.source,
                "source_tier": classify_source_tier(ev.source),
                "severity": sev,
                "event_type": f.event_type,
                "fact_polarity": f.fact_polarity,
                "confirmation_level": f.confirmation_level,
                "symbols": syms,
                "industries": inds,
                "chains": chains,
                "title": ev.title,
                "summary": f.fact_summary or ev.title,
                "url": ev.url,
            }
        )

    # --- 4) Upcoming 7-day Calendar ---
    upcoming_cal = _extract_upcoming_calendar_7d(filtered_pairs, as_of_date=date_str)

    # --- 5) Weather & Summary ---
    cn_weather = plain_brief.get("cn_weather") or {}
    overseas_gate = _build_overseas_risk_gate_v1(macro_report, day_quotes)
    data_notes: list[str] = []
    if overseas_gate["missing_reason"]:
        data_notes.append(f"overseas_risk_gate: {overseas_gate['missing_reason']}")
    missing_etf_cnt = sum(1 for s in sw_industries_out if s["missing_reason"] == "no_etf_quote")
    if missing_etf_cnt:
        data_notes.append(f"sw_industries: {missing_etf_cnt}/31 missing ETF quote")

    daily_payload = {
        "schema_version": API_SCHEMA_VERSION,
        "as_of_date": date_str,
        "generated_at": generated_at,
        "session_phase": _determine_session_phase(date_str, now_dt),
        "market_weather": {
            "code": str(cn_weather.get("code") or "neutral"),
            "icon": str(cn_weather.get("icon") or "⛅"),
            "label": str(cn_weather.get("label") or snap.market_regime),
            "regime": snap.market_regime,
            "sentiment_index": round(snap.market_sentiment_index, 2),
        },
        "summary_text": str(plain_brief.get("one_liner") or ""),
        "data_notes": data_notes,
        "overseas_risk_gate": overseas_gate,
        "macro_sectors": macro_sectors_out,
        "sw_industries": sw_industries_out,
        "risk_alerts": risk_alerts_out,
        "upcoming_calendar_7d": upcoming_cal,
    }
    return daily_payload, impact_full if is_latest_day else None


def _build_pit_eval_payload(
    *,
    store: JsonlArchiveStore,
    latest_impact: dict[str, Any] | None,
    generated_at: str,
) -> dict[str, Any]:
    """Build objective `api/v1/pit_eval.json` combining impact PIT verification & scoring v2 replay."""
    pit_stats = (latest_impact or {}).get("pit_impact_stats") or {}
    overall = pit_stats.get("overall") or {}
    aligned_cnt = int(pit_stats.get("aligned_count") or 0)

    v2_path = project_root() / "rules" / "scoring_v2.toml"
    replay_v2 = run_score_replay(
        store=store,
        rules_path=v2_path if v2_path.is_file() else None,
        group_by="score_bucket",
    )
    decay_curves = compute_empirical_decay_curves(store=store)

    return {
        "schema_version": API_SCHEMA_VERSION,
        "generated_at": generated_at,
        "pit_timestamp_field": "L0.captured_at",
        "disclaimer": (
            "客观 PIT 实证验证统计：所有事件严格按 L0.captured_at 截断并与次一交易日行情对齐；"
            "原始规则情绪与新闻标签仅供事件研究、拥挤度监控与排雷参考，不构成直接追涨或买卖建议。"
        ),
        "impact_summary": {
            "aligned_count": aligned_cnt,
            "pending_or_unaligned_count": int(pit_stats.get("pending_or_unaligned_count") or 0),
            "sample_count": int(overall.get("sample_count") or 0),
            "hit_rate_pct": overall.get("hit_rate_pct"),
            "mean_gap_pct": overall.get("mean_gap_pct"),
            "mean_intraday_pct": overall.get("mean_intraday_pct"),
            "mean_t1_close_pct": overall.get("mean_t1_close_pct"),
            "mean_pos_t1_pct": overall.get("mean_pos_t1_pct"),
            "mean_neg_t1_pct": overall.get("mean_neg_t1_pct"),
            "mean_t3_pct": overall.get("mean_t3_pct"),
            "high_open_fade_rate_pct": overall.get("high_open_fade_rate_pct"),
            "missing_reason": None if aligned_cnt > 0 else "insufficient_l2_samples",
        },
        "by_event_type": pit_stats.get("by_event_type") or [],
        "by_confirmation": pit_stats.get("by_confirmation") or [],
        "by_shock_category": pit_stats.get("by_shock_category") or [],
        "l2_replay_v2": {
            "rules_version": replay_v2.get("rules_version"),
            "benchmark": replay_v2.get("benchmark"),
            "total_samples": replay_v2.get("total_samples", 0),
            "ic_summary": replay_v2.get("ic_summary") or {},
            "score_buckets": replay_v2.get("groups") or [],
            "missing_reason": None if replay_v2.get("total_samples", 0) > 0 else "insufficient_l2_samples",
        },
        "decay_curves": decay_curves,
    }


def _build_events_pit_months(
    *,
    store: JsonlArchiveStore,
    sector_map: SectorMap,
    symbol_to_chains: dict[str, list[dict[str, Any]]],
    rules_path: Path | None,
    max_event_months: int = 6,
) -> dict[str, list[dict[str, Any]]]:
    """Build monthly strict PIT non-noise event streams for `api/v1/events_pit/{YYYY-MM}.jsonl`."""
    rules = load_sentiment_rules(rules_path)
    et_weights = rules.get("event_type_strength") or {}
    conf_mults = rules.get("confirmation_multiplier") or {}
    unexp_cfg = rules.get("unexpected_multiplier") or {}
    mag_cfg = rules.get("magnitude_multiplier") or {}

    all_dates = store.list_dates("l0")
    if not all_dates:
        return {}
    months_all = sorted({d[:7] for d in all_dates})
    selected_months = months_all[-max_event_months:] if max_event_months > 0 else months_all
    month_set = set(selected_months)
    date_from = f"{selected_months[0]}-01"
    date_to = all_dates[-1]

    l0_events = list(store.iter_l0(date_from=date_from, date_to=date_to))
    l1_map = {f.event_id: f for f in store.iter_l1(date_from=date_from, date_to=date_to)}

    by_month: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ev in sorted(l0_events, key=lambda e: (e.captured_at, e.event_id)):
        ym = ev.date_shard()[:7]
        if ym not in month_set:
            continue
        fact = l1_map.get(ev.event_id)
        if fact is None or fact.is_noise:
            continue

        symbols = _extract_event_symbols(ev, fact)
        industries: list[str] = []
        ind_seen: set[str] = set()
        for sec in fact.sectors:
            for norm in sector_map.normalize_sector_name(sec, text_hint=f"{ev.title} {fact.fact_summary}"):
                if norm and norm != MACRO_FALLBACK_SECTOR and norm not in ind_seen:
                    ind_seen.add(norm)
                    industries.append(norm)
        for sym in symbols:
            mapped_sec = sector_map.lookup_stock_sector(sym)
            if mapped_sec and mapped_sec not in ind_seen:
                ind_seen.add(mapped_sec)
                industries.append(mapped_sec)

        blob = f"{ev.title} {fact.fact_summary} {ev.snippet}"
        chains = _infer_event_chains(symbols, industries, symbol_to_chains, blob, fact.event_type, fact.is_unexpected)
        # Drop pure unlinked routine 'other' filler to keep monthly PIT JSONL lean for GitHub Pages
        if fact.event_type == "other" and not symbols and not industries and not chains:
            continue
        mag = assess_event_magnitude(fact, title=ev.title, snippet=ev.snippet, tier_multipliers=mag_cfg or None)
        base_w = float(et_weights.get(fact.event_type, 10.0))
        c_mul = float(conf_mults.get(fact.confirmation_level, 1.0))
        u_mul = float(
            unexp_cfg.get("unexpected_true", 1.22)
            if fact.is_unexpected
            else unexp_cfg.get("unexpected_false", 0.92)
        )
        rule_w = round(base_w * c_mul * u_mul * mag.multiplier, 2)

        by_month[ym].append(
            {
                "schema_version": API_SCHEMA_VERSION,
                "event_id": ev.event_id,
                "published_at": ev.published_at,
                "captured_at": ev.captured_at,
                "source": ev.source,
                "source_tier": classify_source_tier(ev.source),
                "event_type": fact.event_type,
                "confirmation_level": fact.confirmation_level,
                "is_unexpected": fact.is_unexpected,
                "fact_polarity": fact.fact_polarity,
                "sentiment": fact.fact_polarity,
                "rule_weight": rule_w,
                "impact_weight": rule_w,
                "magnitude_tier": mag.tier,
                "industries": industries,
                "chains": chains,
                "symbols": symbols,
                "title": ev.title[:160],
            }
        )

    return dict(by_month)


_BRIEF_DISRUPTION_KEYWORDS: tuple[str, ...] = (
    "停产",
    "断供",
    "停工",
    "减产",
    "事故",
    "爆炸",
    "火灾",
    "制裁",
    "出口管制",
    "禁令",
    "立案",
    "调查",
    "警示函",
    "处罚",
    "违约",
    "暴雷",
    "退市",
    "下修",
    "预亏",
    "亏损",
    "减持",
    "召回",
)

_BRIEF_EXTRA_QUOTES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("a50", ("A50_FUT",)),
    ("ashr", ("US_ASHR",)),
    ("fxi", ("US_FXI",)),
    ("kweb", ("US_KWEB",)),
)


def _trim_brief_text(val: Any, max_len: int) -> str:
    s = re.sub(r"\s+", " ", str(val or "")).strip()
    if max_len <= 1:
        return s[:max_len]
    if len(s) > max_len:
        return s[: max_len - 1].rstrip("，、,;；:： ") + "…"
    return s


def _brief_quote_entry(q: dict[str, Any] | None) -> dict[str, float | None]:
    if not isinstance(q, dict):
        return {"price": None, "pct_chg": None}
    px = q.get("price")
    chg = q.get("pct_chg") if "pct_chg" in q else q.get("change_pct")
    return {
        "price": None if px is None else round(float(px), 4 if abs(float(px)) < 10 else 2),
        "pct_chg": None if chg is None else round(float(chg), 2),
    }


def _format_oos_one_liner(fc_obj: dict[str, Any]) -> str | None:
    oos = fc_obj.get("oos_scorecard")
    if not isinstance(oos, dict) or not oos:
        return None
    bm = (oos.get("broad_market") or {}).get("CSI300") or {}
    gap_o = bm.get("gap") or {}
    c2c_o = bm.get("c2c") or {}
    sup_o = oos.get("super_sectors") or {}
    sw_o = oos.get("sw_sectors") or {}

    parts: list[str] = []
    n_days = c2c_o.get("n") or gap_o.get("n")
    if n_days:
        parts.append(f"OOS {int(n_days)}日")
    csi_bits: list[str] = []
    if gap_o.get("all_hit_pct") is not None:
        hc = f"(高置信{gap_o['high_conf_hit_pct']}%)" if gap_o.get("high_conf_hit_pct") is not None else ""
        csi_bits.append(f"开盘{gap_o['all_hit_pct']}%{hc}")
    if c2c_o.get("all_hit_pct") is not None:
        hc = f"(高置信{c2c_o['high_conf_hit_pct']}%)" if c2c_o.get("high_conf_hit_pct") is not None else ""
        csi_bits.append(f"全天{c2c_o['all_hit_pct']}%{hc}")
    if csi_bits:
        parts.append("沪深300" + "/".join(csi_bits))

    sup_gap_ic = (sup_o.get("gap") or {}).get("rank_ic")
    sup_o2c_ic = (sup_o.get("o2c") or {}).get("rank_ic")
    if sup_gap_ic is not None or sup_o2c_ic is not None:
        ic_bits = []
        if sup_gap_ic is not None:
            ic_bits.append(f"开盘IC={sup_gap_ic}")
        if sup_o2c_ic is not None:
            ic_bits.append(f"盘中IC={sup_o2c_ic}")
        parts.append("7板块" + "/".join(ic_bits))

    sw_o2c_ic = (sw_o.get("o2c") or {}).get("rank_ic")
    if sw_o2c_ic is not None:
        parts.append(f"申万盘中IC={sw_o2c_ic}")

    return " | ".join(parts) if parts else None


def _select_recent_24h_risks(
    *,
    daily_risk_alerts: list[dict[str, Any]],
    pit_events: list[dict[str, Any]],
    as_of_date: str,
    cur_dt: datetime,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Select Top N disruption/outage/official breaking negative alerts strictly within 24h."""
    today_s = cur_dt.strftime("%Y-%m-%d")
    if as_of_date == today_s:
        anchor_dt = cur_dt
    else:
        try:
            d = date.fromisoformat(as_of_date)
            anchor_dt = datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=UTC_PLUS_8)
        except ValueError:
            anchor_dt = cur_dt
    cutoff_dt = anchor_dt - timedelta(hours=24)

    scored: list[tuple[int, str, dict[str, Any]]] = []
    seen_ids: set[str] = set()
    seen_title_keys: set[str] = set()

    for item in (*daily_risk_alerts, *pit_events):
        if not isinstance(item, dict):
            continue
        eid = str(item.get("event_id") or "")
        if eid and eid in seen_ids:
            continue
        cap_s = str(item.get("captured_at") or "").strip()
        if not cap_s:
            continue
        try:
            cap_dt = parse_iso_utc8(cap_s)
        except ValueError:
            continue
        if cap_dt < cutoff_dt or cap_dt > anchor_dt:
            continue

        title = _trim_brief_text(item.get("title") or item.get("summary"), 58)
        if not title:
            continue
        tkey = re.sub(r"\W+", "", title)[:24]
        if tkey and tkey in seen_title_keys:
            continue

        et = str(item.get("event_type") or "")
        pol = str(item.get("fact_polarity") or "")
        conf = str(item.get("confirmation_level") or "")
        sev = str(item.get("severity") or "")
        blob = f"{title} {item.get('summary') or ''}"
        disruption_hit = any(kw in blob for kw in _BRIEF_DISRUPTION_KEYWORDS)

        eligible = (
            et == "risk_negative"
            or (conf == "official" and pol == "negative")
            or (disruption_hit and pol in ("negative", "mixed", ""))
        )
        if not eligible:
            continue

        prio = 0
        if disruption_hit:
            prio += 5
        if et == "risk_negative" and conf == "official":
            prio += 4
        elif et == "risk_negative":
            prio += 2
        if conf == "official":
            prio += 2
        if sev == "critical":
            prio += 3
        elif sev == "high":
            prio += 1
        if item.get("is_unexpected"):
            prio += 1

        if eid:
            seen_ids.add(eid)
        if tkey:
            seen_title_keys.add(tkey)
        scored.append(
            (
                prio,
                cap_s,
                {
                    "title": title,
                    "event_type": et,
                    "confirmation_level": conf,
                    "published_at": item.get("published_at"),
                    "captured_at": cap_s,
                },
            )
        )

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [row for _, _, row in scored[:limit]]


def _enforce_pre_open_brief_budget(payload: dict[str, Any], *, max_bytes: int = 6000) -> dict[str, Any]:
    """Deterministically trim optional text lengths/counts so serialized UTF-8 is strictly <= `max_bytes`."""

    def _size() -> int:
        return len((json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))

    if _size() <= max_bytes:
        return payload

    # Stage 1: tighten verbose text fields in AI summary & overseas advice
    ai = payload.get("ai_pre_open_summary")
    if isinstance(ai, dict) and ai.get("available"):
        ai["tldr"] = _trim_brief_text(ai.get("tldr"), 52)
        if ai.get("confidence_note"):
            ai["confidence_note"] = _trim_brief_text(ai.get("confidence_note"), 38)
        for item in ai.get("bullish_directions") or []:
            if isinstance(item, dict):
                item["title"] = _trim_brief_text(item.get("title"), 16)
                item["takeaway"] = _trim_brief_text(item.get("takeaway"), 26)
        for item in ai.get("caution_directions") or []:
            if isinstance(item, dict):
                item["title"] = _trim_brief_text(item.get("title"), 16)
                item["note"] = _trim_brief_text(item.get("note"), 26)
        for item in ai.get("divergence_hints") or []:
            if isinstance(item, dict):
                item["target"] = _trim_brief_text(item.get("target"), 12)
                item["note"] = _trim_brief_text(item.get("note"), 26)
        for item in ai.get("intraday_checklist") or []:
            if isinstance(item, dict):
                item["trigger"] = _trim_brief_text(item.get("trigger"), 16)
                item["confirm"] = _trim_brief_text(item.get("confirm"), 22)
                item["invalidate"] = _trim_brief_text(item.get("invalidate"), 22)

    og = payload.get("overseas_gate")
    if isinstance(og, dict) and og.get("advice"):
        og["advice"] = _trim_brief_text(og["advice"], 32)

    if _size() <= max_bytes:
        return payload

    # Stage 2: tighten risk titles, calendar titles, and forecast labels
    rad = payload.get("risk_and_divergence")
    if isinstance(rad, dict):
        for r in rad.get("recent_24h_risks") or []:
            if isinstance(r, dict):
                r["title"] = _trim_brief_text(r.get("title"), 32)
        for c in rad.get("high_importance_calendar_7d") or []:
            if isinstance(c, dict):
                c["title"] = _trim_brief_text(c.get("title"), 28)

    fc = payload.get("forecast_summary")
    if isinstance(fc, dict):
        for sec_k in ("macro_top3", "macro_bottom3"):
            for srow in fc.get(sec_k) or []:
                if isinstance(srow, dict):
                    srow.pop("signal", None)
        if isinstance(fc.get("oos_summary"), str):
            fc["oos_summary"] = _trim_brief_text(fc["oos_summary"], 68)

    if _size() <= max_bytes:
        return payload

    # Stage 3: cap AI sub-lists to 2 items and drop optional confidence_note
    if isinstance(ai, dict) and ai.get("available"):
        for k in ("bullish_directions", "caution_directions", "divergence_hints", "intraday_checklist"):
            if isinstance(ai.get(k), list) and len(ai[k]) > 2:
                ai[k] = ai[k][:2]
        ai.pop("confidence_note", None)
        ai["tldr"] = _trim_brief_text(ai.get("tldr"), 40)

    if _size() <= max_bytes:
        return payload

    # Stage 4: progressive hard-cap safeguard to guarantee strict <= max_bytes under all inputs
    if isinstance(ai, dict) and ai.get("available"):
        for item in ai.get("bullish_directions") or []:
            if isinstance(item, dict):
                item["takeaway"] = _trim_brief_text(item.get("takeaway"), 18)
        for item in ai.get("caution_directions") or []:
            if isinstance(item, dict):
                item["note"] = _trim_brief_text(item.get("note"), 18)
        for item in ai.get("divergence_hints") or []:
            if isinstance(item, dict):
                item["note"] = _trim_brief_text(item.get("note"), 18)
        for item in ai.get("intraday_checklist") or []:
            if isinstance(item, dict):
                item["confirm"] = _trim_brief_text(item.get("confirm"), 16)
                item["invalidate"] = _trim_brief_text(item.get("invalidate"), 16)

    if _size() <= max_bytes:
        return payload

    if isinstance(rad, dict):
        for r in rad.get("recent_24h_risks") or []:
            if isinstance(r, dict):
                r["title"] = _trim_brief_text(r.get("title"), 22)
        for c in rad.get("high_importance_calendar_7d") or []:
            if isinstance(c, dict):
                c["title"] = _trim_brief_text(c.get("title"), 20)
        while _size() > max_bytes and len(rad.get("recent_24h_risks") or []) > 3:
            rad["recent_24h_risks"].pop()
        while _size() > max_bytes and len(rad.get("high_importance_calendar_7d") or []) > 3:
            rad["high_importance_calendar_7d"].pop()

    if isinstance(ai, dict) and ai.get("available"):
        for k in ("divergence_hints", "intraday_checklist", "caution_directions", "bullish_directions"):
            while _size() > max_bytes and isinstance(ai.get(k), list) and len(ai[k]) > 1:
                ai[k].pop()

    return payload


def build_pre_open_brief_payload(
    *,
    as_of_date: str,
    generated_at: str,
    cur_dt: datetime,
    latest_payload: dict[str, Any],
    quotes: dict[str, dict[str, Any]],
    forecast_obj: dict[str, Any] | None,
    ai_judgment_obj: dict[str, Any] | None,
    pit_events_recent: list[dict[str, Any]] | None = None,
    max_bytes: int = 5900,
) -> dict[str, Any]:
    """Aggregate ultra-compact (<= 6 KB) `api/v1/pre_open_brief.json` with 5 fixed top-level blocks."""
    edition = detect_market_edition(as_of_utc8=cur_dt, quotes=quotes)
    us_market_closed = edition.get("us_session_status") != "open_live"

    fc_td = str(forecast_obj.get("target_trade_date") or "").strip() if isinstance(forecast_obj, dict) else ""
    fc_gen = str(forecast_obj.get("generated_at") or "").strip() or None if isinstance(forecast_obj, dict) else None
    forecast_ready = bool(
        isinstance(forecast_obj, dict)
        and fc_td
        and fc_td >= str(as_of_date)
        and isinstance(forecast_obj.get("broad_market"), dict)
    )

    aj_date = str(ai_judgment_obj.get("date") or "").strip() if isinstance(ai_judgment_obj, dict) else ""
    aj_gen = str(ai_judgment_obj.get("generated_at") or "").strip() or None if isinstance(ai_judgment_obj, dict) else None
    aj_win = str(ai_judgment_obj.get("window") or "").strip() or None if isinstance(ai_judgment_obj, dict) else None
    ai_judgment_ready = bool(isinstance(ai_judgment_obj, dict) and aj_date == str(as_of_date))

    # 1. meta (explicit readiness gate for downstream consumers)
    meta_block: dict[str, Any] = {
        "schema_version": API_SCHEMA_VERSION,
        "as_of_date": as_of_date,
        "generated_at": generated_at,
        "us_market_closed": us_market_closed,
        "forecast_ready": forecast_ready,
        "ai_judgment_ready": ai_judgment_ready,
        "forecast_generated_at": fc_gen,
        "ai_judgment_generated_at": aj_gen,
        "forecast_target_date": fc_td or None,
        "ai_judgment_window": aj_win,
    }

    # 2. overseas_gate (master regime + concise overnight quotes)
    raw_og = latest_payload.get("overseas_risk_gate") or {}
    raw_inds = raw_og.get("indicators") if isinstance(raw_og.get("indicators"), dict) else {}
    og_quotes: dict[str, dict[str, float | None]] = {}
    for ind_key in ("spx", "ndx", "sox", "vix", "us10y", "dxy", "usdcnh", "brent", "gold", "copper"):
        og_quotes[ind_key] = _brief_quote_entry(raw_inds.get(ind_key))
    for short_key, candidates in _BRIEF_EXTRA_QUOTES:
        matched_q: dict[str, Any] | None = None
        for cand in candidates:
            q = quotes.get(cand)
            if isinstance(q, dict) and (q.get("price") is not None or q.get("change_pct") is not None):
                matched_q = q
                break
        og_quotes[short_key] = _brief_quote_entry(matched_q)

    overseas_gate_block: dict[str, Any] = {
        "regime": str(raw_og.get("regime") or "neutral"),
        "label": str(raw_og.get("label") or ""),
        "score": raw_og.get("score"),
        "advice": _trim_brief_text(raw_og.get("advice"), 42),
        "updated_at": raw_og.get("updated_at"),
        "missing_reason": raw_og.get("missing_reason"),
        "quotes": og_quotes,
    }

    # 3. forecast_summary (5 indices, style, 7 macro top3/bottom3, SW top5/bottom5 names, 1-line OOS)
    if forecast_ready and isinstance(forecast_obj, dict):
        bm = forecast_obj.get("broad_market") or {}
        secs = forecast_obj.get("sectors") or {}
        all_super = [r for r in (secs.get("super_sectors") or []) if isinstance(r, dict)]
        top3_super = all_super[:3] if all_super else [r for r in (secs.get("top_bullish_super") or []) if isinstance(r, dict)][:3]
        bot3_super = (
            list(reversed(all_super[-3:]))
            if len(all_super) >= 3
            else [r for r in (secs.get("top_caution_super") or []) if isinstance(r, dict)][:3]
        )

        def _pack_super(r: dict[str, Any]) -> dict[str, Any]:
            return {
                "name": str(r.get("name") or ""),
                "etf": str(r.get("etf_symbol") or "") or None,
                "o2c_pct": r.get("o2c_excess_pct"),
                "c2c_pct": r.get("c2c_excess_pct"),
            }

        sw_all = [r for r in (secs.get("sw_sectors") or []) if isinstance(r, dict)]
        sw_top5 = [
            str(r.get("name") or "")
            for r in ((secs.get("top_bullish_sw") or sw_all)[:5])
            if isinstance(r, dict) and r.get("name")
        ]
        sw_bot_src = secs.get("top_caution_sw") or (list(reversed(sw_all[-5:])) if sw_all else [])
        sw_bottom5 = [
            str(r.get("name") or "")
            for r in sw_bot_src[:5]
            if isinstance(r, dict) and r.get("name")
        ]

        forecast_summary_block: dict[str, Any] = {
            "available": True,
            "missing_reason": None,
            "target_trade_date": fc_td,
            "indices": [
                {
                    "key": str(r.get("key") or ""),
                    "name": str(r.get("name") or ""),
                    "gap_pct": (r.get("gap") or {}).get("pred_pct"),
                    "gap_up_pct": (r.get("gap") or {}).get("prob_up_pct"),
                    "c2c_pct": (r.get("c2c") or {}).get("pred_pct"),
                    "c2c_up_pct": (r.get("c2c") or {}).get("prob_up_pct"),
                    "conf": (r.get("c2c") or {}).get("confidence"),
                    "path": _trim_brief_text((r.get("intraday_scenario") or {}).get("label"), 10),
                }
                for r in (bm.get("indices") or [])[:5]
                if isinstance(r, dict)
            ],
            "style_preference": str((bm.get("style_preference") or {}).get("label") or "") or None,
            "macro_top3": [_pack_super(r) for r in top3_super],
            "macro_bottom3": [_pack_super(r) for r in bot3_super],
            "sw_top5": sw_top5,
            "sw_bottom5": sw_bottom5,
            "oos_summary": _format_oos_one_liner(forecast_obj),
        }
    else:
        forecast_summary_block = {
            "available": False,
            "missing_reason": "pre_open_forecast_stale" if isinstance(forecast_obj, dict) else "pre_open_forecast_unavailable",
            "target_trade_date": fc_td or None,
            "indices": [],
            "style_preference": None,
            "macro_top3": [],
            "macro_bottom3": [],
            "sw_top5": [],
            "sw_bottom5": [],
            "oos_summary": None,
        }

    # 4. ai_pre_open_summary (concise 30s stance, bullish, caution, divergence, intraday checklist)
    if ai_judgment_ready and isinstance(ai_judgment_obj, dict):
        stance = ai_judgment_obj.get("stance") or {}
        tldr_d = ai_judgment_obj.get("plain_tldr") or {}
        tldr_line = tldr_d.get("mood_in_one_line") or ai_judgment_obj.get("executive_summary") or ""
        themes = [t for t in (ai_judgment_obj.get("core_themes") or []) if isinstance(t, dict)]
        bullish_dirs = [
            {
                "title": _trim_brief_text(t.get("title"), 18),
                "sectors": [str(s) for s in (t.get("sectors") or [])[:2]],
                "takeaway": _trim_brief_text(t.get("plain_takeaway") or t.get("logic"), 32),
            }
            for t in themes
            if str(t.get("direction") or "") != "谨慎留意"
        ][:3]
        caution_dirs: list[dict[str, str]] = [
            {
                "title": _trim_brief_text(t.get("title"), 18),
                "note": _trim_brief_text(t.get("plain_takeaway") or t.get("risk_note") or t.get("logic"), 32),
            }
            for t in themes
            if str(t.get("direction") or "") == "谨慎留意"
        ]
        for rk in (ai_judgment_obj.get("risk_checklist") or []):
            if len(caution_dirs) >= 3:
                break
            if not isinstance(rk, dict):
                continue
            caution_dirs.append(
                {
                    "title": _trim_brief_text(rk.get("title"), 18),
                    "note": _trim_brief_text(rk.get("detail"), 32),
                }
            )
        div_hints = [
            {
                "target": _trim_brief_text(d.get("target"), 14),
                "signal": _trim_brief_text(d.get("signal"), 10),
                "note": _trim_brief_text(d.get("interpretation"), 32),
            }
            for d in (ai_judgment_obj.get("divergence_watch") or [])[:2]
            if isinstance(d, dict)
        ]
        checklist = [
            {
                "trigger": _trim_brief_text(w.get("trigger"), 18),
                "confirm": _trim_brief_text(w.get("confirm"), 26),
                "invalidate": _trim_brief_text(w.get("invalidate"), 26),
            }
            for w in (ai_judgment_obj.get("watchpoints") or [])[:2]
            if isinstance(w, dict)
        ]
        ai_summary_block: dict[str, Any] = {
            "available": True,
            "missing_reason": None,
            "window": aj_win,
            "model": str(ai_judgment_obj.get("model") or "") or None,
            "stance_label": str(stance.get("label") or "") or None,
            "stance_tone": str(stance.get("tone") or "") or None,
            "tldr": _trim_brief_text(tldr_line, 64),
            "confidence_note": _trim_brief_text(stance.get("confidence_note"), 48),
            "bullish_directions": bullish_dirs,
            "caution_directions": caution_dirs[:3],
            "divergence_hints": div_hints,
            "intraday_checklist": checklist,
        }
    else:
        ai_summary_block = {
            "available": False,
            "missing_reason": "ai_judgment_stale_for_date" if isinstance(ai_judgment_obj, dict) else "no_scheduled_ai_judgment_yet",
            "window": None,
            "model": None,
            "stance_label": None,
            "stance_tone": None,
            "tldr": None,
            "confidence_note": None,
            "bullish_directions": [],
            "caution_directions": [],
            "divergence_hints": [],
            "intraday_checklist": [],
        }

    # 5. risk_and_divergence (Top 5 divergent industries, Top 5 24h risks w/ dual timestamps, Top 5 high-imp calendar)
    sw_rows = [
        r
        for r in (latest_payload.get("sw_industries") or [])
        if isinstance(r, dict) and r.get("divergence_score") is not None
    ]
    sw_rows.sort(key=lambda r: (-abs(float(r["divergence_score"])), str(r.get("sw_name") or "")))
    top_divergent = [
        {
            "sw_name": str(r.get("sw_name") or ""),
            "etf_pct_chg": r.get("etf_pct_chg"),
            "heat_multiplier": r.get("news_heat_mult"),
            "divergence": r.get("divergence_score"),
        }
        for r in sw_rows[:5]
    ]

    recent_risks = _select_recent_24h_risks(
        daily_risk_alerts=list(latest_payload.get("risk_alerts") or []),
        pit_events=list(pit_events_recent or []),
        as_of_date=as_of_date,
        cur_dt=cur_dt,
        limit=5,
    )
    for rk_item in recent_risks:
        rk_item["title"] = _trim_brief_text(rk_item.get("title"), 38)

    high_cal = [
        {
            "date": c.get("date"),
            "time": c.get("time"),
            "country": str(c.get("country") or ""),
            "title": _trim_brief_text(c.get("title"), 36),
        }
        for c in (latest_payload.get("upcoming_calendar_7d") or [])
        if isinstance(c, dict) and c.get("importance") == "high"
    ][:5]

    payload: dict[str, Any] = {
        "meta": meta_block,
        "overseas_gate": overseas_gate_block,
        "forecast_summary": forecast_summary_block,
        "ai_pre_open_summary": ai_summary_block,
        "risk_and_divergence": {
            "top_divergent_industries": top_divergent,
            "recent_24h_risks": recent_risks,
            "high_importance_calendar_7d": high_cal,
        },
    }
    return _enforce_pre_open_brief_budget(payload, max_bytes=min(max_bytes, PRE_OPEN_BRIEF_MAX_BYTES))


def export_static_api_v1(
    store: JsonlArchiveStore,
    *,
    sector_map: SectorMap | None = None,
    rules_path: Path | None = None,
    max_daily_days: int = 14,
    max_event_months: int = 6,
    incremental_days: int = 2,
    rebuild_all: bool = False,
    out_roots: list[Path] | None = None,
    mirror_dir: Path | None = None,
    now_dt: datetime | None = None,
    precomputed_forecast: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Export standardized read-only `api/v1/` files to `docs/api/v1` (GitHub Pages root) and optional mirror.

    Returns a compact summary dict (never leaking secrets or writing absolute paths into exported files).
    """
    smap = sector_map or SectorMap.load()
    guard = store.guard or SecretLeakGuard()
    cur_dt = now_dt or now_utc8()
    gen_ts = cur_dt.replace(microsecond=0).isoformat()

    # Single canonical static publish directory (`docs/api/v1`) to avoid duplicating blobs in git,
    # plus optional local shared mirror via `--mirror-dir` or `EVENT_RADAR_API_MIRROR_DIR`.
    targets: list[Path] = []
    if out_roots is not None:
        targets.extend(Path(p) for p in out_roots)
    else:
        targets.append(store.data_dir / "docs" / "api" / "v1")

    env_mirror = os.environ.get("EVENT_RADAR_API_MIRROR_DIR", "").strip()
    effective_mirror = mirror_dir or (Path(env_mirror) if env_mirror else None)
    if effective_mirror is not None:
        m_path = (
            effective_mirror
            if effective_mirror.name == "v1" and effective_mirror.parent.name == "api"
            else (effective_mirror / "api" / "v1")
        )
        if m_path not in targets:
            targets.append(m_path)

    primary_root = targets[0]

    # 1) Chains & symbol_to_chains (always generated even on empty archive)
    chains_payload = build_chains_api_payload(sector_map=smap, generated_at=gen_ts)
    symbol_to_chains = chains_payload["symbol_to_chains"]
    chain_cfgs = [load_tracker_rules(p) for p in discover_tracker_rule_files()]

    # 2) Daily snapshots (up to max_daily_days newest archive dates; incremental reuse for older dates)
    all_dates = store.list_dates("l0")
    selected_dates = all_dates[-max_daily_days:] if (all_dates and max_daily_days > 0) else list(all_dates)
    quotes = load_macro_quotes_snapshot(store)
    price_history = load_price_history_snapshot(store)
    l2_all = list(store.iter_l2())

    daily_payloads: dict[str, dict[str, Any]] = {}
    daily_reused = 0
    latest_impact: dict[str, Any] | None = None

    if selected_dates:
        # Single archive scan covering baseline lookback (35d before oldest date that needs recomputation)
        latest_date_str = selected_dates[-1]
        hot_dates = set(selected_dates[-max(1, incremental_days) :])
        dates_to_compute: list[str] = []
        for d_str in selected_dates:
            existing_file = primary_root / "daily" / f"{d_str}.json"
            if not rebuild_all and d_str not in hot_dates and existing_file.is_file():
                try:
                    cached_obj = json.loads(existing_file.read_text(encoding="utf-8"))
                    if isinstance(cached_obj, dict) and cached_obj.get("schema_version") == API_SCHEMA_VERSION:
                        daily_payloads[d_str] = cached_obj
                        daily_reused += 1
                        continue
                except (OSError, ValueError):
                    pass
            dates_to_compute.append(d_str)

        if dates_to_compute:
            scan_from = (date.fromisoformat(dates_to_compute[0]) - timedelta(days=36)).isoformat()
            scan_to = dates_to_compute[-1]
            l0_all = list(store.iter_l0(date_from=scan_from, date_to=scan_to))
            l1_map = {f.event_id: f for f in store.iter_l1(date_from=scan_from, date_to=scan_to)}
            all_pairs = [(ev, l1_map.get(ev.event_id)) for ev in l0_all]

            rules = load_sentiment_rules(rules_path)
            lookback_days = max(14, int((rules.get("freshness") or {}).get("rolling_lookback_days", 14)))

            for d_str in dates_to_compute:
                td = date.fromisoformat(d_str)
                win_start = (td - timedelta(days=lookback_days + 2)).isoformat()
                base_start = (td - timedelta(days=35)).isoformat()
                day_win_pairs = [(ev, f) for ev, f in all_pairs if win_start <= ev.date_shard() <= d_str]
                day_base_pairs = [(ev, f) for ev, f in all_pairs if base_start <= ev.date_shard() <= d_str]
                payload, imp = _build_daily_v1_payload(
                    date_str=d_str,
                    win_pairs=day_win_pairs,
                    baseline_pairs=day_base_pairs,
                    store=store,
                    sector_map=smap,
                    quotes=quotes,
                    price_history=price_history,
                    l2_all=l2_all,
                    chain_cfgs=chain_cfgs,
                    symbol_to_chains=symbol_to_chains,
                    rules_path=rules_path,
                    generated_at=gen_ts,
                    now_dt=cur_dt,
                    is_latest_day=(d_str == latest_date_str),
                )
                daily_payloads[d_str] = payload
                if d_str == latest_date_str:
                    latest_impact = imp
    else:
        today_str = cur_dt.strftime("%Y-%m-%d")
        payload, imp = _build_daily_v1_payload(
            date_str=today_str,
            win_pairs=[],
            baseline_pairs=[],
            store=store,
            sector_map=smap,
            quotes=quotes,
            price_history=price_history,
            l2_all=l2_all,
            chain_cfgs=chain_cfgs,
            symbol_to_chains=symbol_to_chains,
            rules_path=rules_path,
            generated_at=gen_ts,
            now_dt=cur_dt,
            is_latest_day=True,
        )
        daily_payloads[today_str] = payload
        latest_impact = imp
        selected_dates = [today_str]

    latest_date = selected_dates[-1] if selected_dates else None
    latest_payload = daily_payloads[latest_date] if latest_date else {}

    # 3) Monthly PIT event streams
    events_by_month = _build_events_pit_months(
        store=store,
        sector_map=smap,
        symbol_to_chains=symbol_to_chains,
        rules_path=rules_path,
        max_event_months=max_event_months,
    )

    # 4) PIT empirical evaluation table & latest scheduled AI judgment snapshot
    pit_eval_payload = _build_pit_eval_payload(
        store=store,
        latest_impact=latest_impact,
        generated_at=gen_ts,
    )

    from event_radar.ai_judgment import load_cached_ai_judgment

    cached_aj = load_cached_ai_judgment(store, latest_date)
    ai_judgment_api_payload: dict[str, Any] = (
        {
            "schema_version": API_SCHEMA_VERSION,
            "generated_at": gen_ts,
            "available": True,
            "missing_reason": None,
            "judgment": cached_aj,
        }
        if cached_aj is not None
        else {
            "schema_version": API_SCHEMA_VERSION,
            "generated_at": gen_ts,
            "available": False,
            "missing_reason": "no_scheduled_ai_judgment_yet",
            "judgment": None,
        }
    )
    if latest_payload:
        latest_payload["ai_judgment"] = (
            {
                "date": cached_aj.get("date"),
                "window": cached_aj.get("window"),
                "window_label": cached_aj.get("window_label"),
                "generated_at": cached_aj.get("generated_at"),
                "model": cached_aj.get("model"),
                "prompt_version": cached_aj.get("prompt_version"),
                "stance": cached_aj.get("stance"),
                "plain_tldr": cached_aj.get("plain_tldr"),
                "executive_summary": cached_aj.get("executive_summary"),
            }
            if cached_aj is not None
            else None
        )

    # 5) Serialize all files deterministically (compact JSON for large data blobs, pretty for manifest/pit_eval)
    rendered_files: dict[str, tuple[str, int]] = {}
    chains_txt = json.dumps(chains_payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    rendered_files["chains.json"] = (chains_txt, len(chains_payload["chains"]))

    pit_eval_txt = json.dumps(pit_eval_payload, ensure_ascii=False, indent=2) + "\n"
    rendered_files["pit_eval.json"] = (pit_eval_txt, int(pit_eval_payload["l2_replay_v2"]["total_samples"]))

    ai_judgment_txt = json.dumps(ai_judgment_api_payload, ensure_ascii=False, indent=2) + "\n"
    rendered_files["ai_judgment.json"] = (ai_judgment_txt, 1 if cached_aj is not None else 0)

    fc_obj: dict[str, Any] | None = precomputed_forecast
    if fc_obj is None:
        cached_fc_path = store.data_dir / "views" / "pre_open_forecast.json"
        if cached_fc_path.is_file():
            try:
                loaded_fc = json.loads(cached_fc_path.read_text(encoding="utf-8"))
                if isinstance(loaded_fc, dict) and loaded_fc.get("target_trade_date"):
                    fc_obj = loaded_fc
            except (OSError, ValueError):
                fc_obj = None
    if fc_obj is None and price_history and "CSI300" in price_history:
        try:
            from event_radar.pre_open_forecast import build_pre_open_forecast

            fc_obj = build_pre_open_forecast(
                store=store,
                as_of_utc8=cur_dt,
                price_history=price_history,
                quotes=quotes,
                sector_map=smap,
                include_oos_backtest=True,
            )
        except Exception:  # noqa: BLE001
            fc_obj = None
    if fc_obj is not None:
        fc_clean = {k: v for k, v in fc_obj.items() if k not in ("record_status", "written_views")}
        pre_open_fc_api_payload: dict[str, Any] = {
            "schema_version": API_SCHEMA_VERSION,
            "generated_at": gen_ts,
            "available": True,
            "missing_reason": None,
            "forecast": fc_clean,
        }
    else:
        pre_open_fc_api_payload = {
            "schema_version": API_SCHEMA_VERSION,
            "generated_at": gen_ts,
            "available": False,
            "missing_reason": "price_history_unavailable",
            "forecast": None,
        }
    fc_txt = json.dumps(pre_open_fc_api_payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    rendered_files["pre_open_forecast.json"] = (fc_txt, 1 if fc_obj is not None else 0)

    # 5b) Ultra-compact pre-open trading brief (`api/v1/pre_open_brief.json`, strictly <= 6 KB)
    recent_pit_months = sorted(events_by_month.keys())[-2:]
    pit_events_recent: list[dict[str, Any]] = []
    for ym_k in recent_pit_months:
        pit_events_recent.extend(events_by_month[ym_k])
    pre_open_brief_payload = build_pre_open_brief_payload(
        as_of_date=str(latest_date or cur_dt.strftime("%Y-%m-%d")),
        generated_at=gen_ts,
        cur_dt=cur_dt,
        latest_payload=latest_payload,
        quotes=quotes,
        forecast_obj=fc_obj,
        ai_judgment_obj=cached_aj,
        pit_events_recent=pit_events_recent,
    )
    brief_txt = json.dumps(pre_open_brief_payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    rendered_files["pre_open_brief.json"] = (brief_txt, 1)

    for d_str in sorted(daily_payloads.keys()):
        d_txt = json.dumps(daily_payloads[d_str], ensure_ascii=False, separators=(",", ":")) + "\n"
        rendered_files[f"daily/{d_str}.json"] = (d_txt, len(daily_payloads[d_str]["sw_industries"]))

    latest_txt = json.dumps(latest_payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    rendered_files["latest.json"] = (latest_txt, len(latest_payload.get("sw_industries") or []))

    for ym in sorted(events_by_month.keys()):
        rows = events_by_month[ym]
        jsonl_txt = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows)
        rendered_files[f"events_pit/{ym}.jsonl"] = (jsonl_txt, len(rows))

    # Build manifest with exact byte sizes & record counts (strictly relative paths)
    files_manifest: dict[str, dict[str, Any]] = {}
    for rel_path in sorted(rendered_files.keys()):
        txt, rec_cnt = rendered_files[rel_path]
        files_manifest[rel_path] = {
            "path": rel_path,
            "bytes": len(txt.encode("utf-8")),
            "records": rec_cnt,
        }

    manifest_payload = {
        "schema_version": API_SCHEMA_VERSION,
        "generated_at": gen_ts,
        "latest_date": latest_date,
        "available_dates": sorted(daily_payloads.keys()),
        "available_event_months": sorted(events_by_month.keys()),
        "weight_semantics": (
            "events_pit.impact_weight / rule_weight are deterministically derived from rules/sentiment_v1.toml; "
            "L1 contains zero subjective LLM scores."
        ),
        "files": files_manifest,
    }
    manifest_txt = json.dumps(manifest_payload, ensure_ascii=False, indent=2) + "\n"
    rendered_files["manifest.json"] = (manifest_txt, len(files_manifest))

    # Write cleanly to every target directory after strict SecretLeakGuard + abs-path checks
    total_bytes = 0
    for root in targets:
        root_bytes = 0
        for rel_path, (txt, _cnt) in rendered_files.items():
            root_bytes += _write_public_text(
                root / rel_path,
                txt,
                guard=guard,
                context=f"api_v1:{rel_path}",
            )
        total_bytes = root_bytes

    return {
        "schema_version": API_SCHEMA_VERSION,
        "generated_at": gen_ts,
        "latest_date": latest_date,
        "daily_files": len(daily_payloads),
        "daily_reused": daily_reused,
        "event_month_files": len(events_by_month),
        "events_pit_total": sum(len(v) for v in events_by_month.values()),
        "chains_count": len(chains_payload["chains"]),
        "symbols_indexed": len(symbol_to_chains),
        "pre_open_brief_bytes": files_manifest["pre_open_brief.json"]["bytes"],
        "total_bytes_per_target": total_bytes,
        "targets_written": len(targets),
    }
