"""Scheduled AI deep research & judgment engine (pure stdlib, strict PIT, zero trading advice).

Runs on scheduled checkpoints (morning 08:30 pre-open, evening 20:30 post-close, and Sunday weekly
review) or via ``python3 -m event_radar ai-judge``. By default targets ``gemini-4-hydrogen`` on the
configured Gemini OpenAI-compatible priority endpoint (overridable via ``AI_JUDGMENT_*`` env vars),
with automatic failover to configured primary/fallback LLM endpoints.

Outputs (all validated by guardrails & ``SecretLeakGuard``, never mutating L0/L1/L2 JSONL):
- ``views/ai_judgment.json`` — latest validated judgment snapshot consumed by static pages & API v1
- ``views/ai_judgments/YYYY/YYYY-MM-DD_{window}.json`` — per-slot historical archive for review
- ``views/ai_judgment.md`` — human-readable Markdown version of the latest judgment
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import urllib.error
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from event_radar.briefing import (
    _FORBIDDEN_ADVICE_RE,
    SECTOR_PLAIN_NAMES,
    _extract_json_dict,
    build_plain_briefing,
    build_topic_word_cloud,
)
from event_radar.config import SectorMap
from event_radar.dual_market import build_dual_market_summary
from event_radar.extractor import (
    LlmConfig,
    LlmEndpoint,
    LlmHttpPostFn,
    _default_llm_post,
    is_provider_error_banner,
    resolve_auto_model,
)
from event_radar.impact import build_market_impact_report
from event_radar.macro_rotation import build_macro_sector_signals
from event_radar.magnitude import is_frontier_tech_milestone
from event_radar.models import L0Event, L1Fact, now_utc8, now_utc8_iso
from event_radar.prompts import PromptSpec, load_prompt
from event_radar.provenance import is_official_policy_source
from event_radar.quotes import load_macro_quotes_snapshot, load_price_history_snapshot
from event_radar.sentiment import (
    compute_market_sentiment,
    compute_sector_heat_baselines,
    dedupe_story_pairs,
    load_sentiment_rules,
)
from event_radar.sessions import (
    build_session_window_spec,
    filter_pairs_for_window,
    resolve_continuous_lookback_days,
)
from event_radar.storage import JsonlArchiveStore

logger = logging.getLogger(__name__)

AI_JUDGMENT_SCHEMA_VERSION = "ai_judgment.v2"
DEFAULT_JUDGMENT_MODEL = "gemini-4-hydrogen"
DEFAULT_GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"

_LATEST_JSON_REL = Path("views") / "ai_judgment.json"
_LATEST_MD_REL = Path("views") / "ai_judgment.md"
_ARCHIVE_DIR_REL = Path("views") / "ai_judgments"

_WINDOW_LABELS: dict[str, str] = {
    "morning": "盘前研判与白话解读",
    "evening": "盘后复盘与明天看点",
    "weekly": "周末白话复盘与下周看点",
}

_EXTRA_FORBIDDEN_RE = re.compile(
    r"(?:推荐个股|推荐买入|逢低吸纳买入|抄底良机|闭眼冲|无脑买|直接满仓|强烈建议买入|强烈建议卖出)",
    re.IGNORECASE,
)

_VALID_TONES = frozenset({"up", "warn", "down"})
_VALID_RISK_LEVELS = frozenset({"high", "medium"})
_ALLOWED_EFFORTS = frozenset({"none", "low", "medium", "high", "max"})

_DISCLAIMER = (
    "本模块由定时 AI 研判系统基于公开实时行情与归档新闻自动生成，兼顾白话导读与深度拆解，"
    "仅供学习与风险观察参考，不构成任何投资买卖建议。"
)


_PATRONIZING_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"给不懂(?:金融|投资|理财|股市|经济)?(?:的)?(?:人|读者|朋友)"), "面向大众读者"),
    (re.compile(r"(?:新手|金融|股市|投资)?小白"), "大众读者"),
    (re.compile(r"呆瓜"), "普通读者"),
    (re.compile(r"扫盲"), "科普"),
    (re.compile(r"防骗口诀"), "避坑提醒"),
)


def _find_forbidden_advice(text: str) -> str | None:
    s = str(text or "")
    for pat in (_FORBIDDEN_ADVICE_RE, _EXTRA_FORBIDDEN_RE):
        m = pat.search(s)
        if m:
            return m.group(0)
    return None


def _contains_forbidden_advice(text: str) -> bool:
    return _find_forbidden_advice(text) is not None


def _clean_text_field(val: Any, max_len: int = 320) -> str:
    s = re.sub(r"\s+", " ", str(val or "")).strip()
    for pat, repl in _PATRONIZING_PATTERNS:
        s = pat.sub(repl, s)
    if len(s) > max_len:
        s = s[:max_len].rstrip("，、,;；:： ") + "…"
    return s


def _effective_max_tokens(ep: LlmEndpoint, requested_max_tokens: int) -> int:
    """Return a provider-safe max_tokens budget (reasoning models like Gemini need headroom for thought + JSON)."""
    req = max(2048, int(requested_max_tokens))
    low_url = ep.base_url.lower()
    low_model = ep.model.lower()
    if ("deepseek.com" in low_url or low_model.startswith("deepseek-")) and "reasoner" not in low_model:
        return min(req, 8192)
    return req


def resolve_judgment_window(window: str = "auto", now_dt: datetime | None = None) -> str:
    """Normalize judgment window to ``morning``, ``evening``, or ``weekly``."""
    raw = str(window or "auto").strip().lower()
    if raw in ("morning", "pre_open", "session_day"):
        return "morning"
    if raw in ("evening", "post_close", "full"):
        return "evening"
    if raw == "weekly":
        return "weekly"
    dt = now_dt or now_utc8()
    if dt.weekday() == 6 and dt.hour >= 17:
        return "weekly"
    if dt.hour < 15:
        return "morning"
    return "evening"


@dataclass(slots=True)
class AiJudgmentLlmConfig:
    """Dedicated LLM routing config for scheduled deep AI judgment (defaults to gemini-4-hydrogen)."""

    base_url: str = ""
    api_key: str = ""
    model: str = DEFAULT_JUDGMENT_MODEL
    reasoning_effort: str = "medium"
    timeout_sec: int = 110
    max_tokens: int = 16384
    temperature: float = 0.25
    fallback_llm: LlmConfig | None = None

    @property
    def has_dedicated(self) -> bool:
        return bool(self.base_url.strip() and self.api_key.strip() and self.model.strip())

    @property
    def is_enabled(self) -> bool:
        if self.has_dedicated:
            return True
        return bool(self.fallback_llm and self.fallback_llm.is_enabled)

    @property
    def active_model(self) -> str:
        if self.has_dedicated:
            return self.model.strip()
        if self.fallback_llm and self.fallback_llm.is_enabled:
            return self.fallback_llm.active_model
        return "disabled"

    def iter_endpoints(self) -> Iterator[LlmEndpoint]:
        """Yield ordered unique endpoints: dedicated judgment model -> standard LLM failover chain."""
        seen: set[tuple[str, str]] = set()
        if self.has_dedicated:
            burl = self.base_url.strip().rstrip("/")
            mdl = self.model.strip()
            if mdl.lower() == "auto":
                mdl = resolve_auto_model(burl, self.api_key.strip())
            if mdl:
                key = (burl, mdl)
                seen.add(key)
                yield LlmEndpoint(
                    name="ai_judgment",
                    base_url=burl,
                    api_key=self.api_key.strip(),
                    model=mdl,
                    reasoning_effort=self.reasoning_effort.strip().lower(),
                    timeout_sec=self.timeout_sec,
                )

        if self.fallback_llm is not None:
            for ep in self.fallback_llm.iter_endpoints():
                key = (ep.base_url.strip().rstrip("/"), ep.model.strip())
                if key in seen:
                    continue
                seen.add(key)
                yield LlmEndpoint(
                    name=ep.name,
                    base_url=ep.base_url,
                    api_key=ep.api_key,
                    model=ep.model,
                    reasoning_effort=ep.reasoning_effort,
                    timeout_sec=max(ep.timeout_sec, self.timeout_sec),
                )

    @classmethod
    def from_env(cls) -> AiJudgmentLlmConfig:
        base_llm = LlmConfig.from_env()
        explicit_url = os.environ.get("AI_JUDGMENT_BASE_URL", "").strip()
        explicit_key = os.environ.get("AI_JUDGMENT_API_KEY", "").strip()
        explicit_model = os.environ.get("AI_JUDGMENT_MODEL", "").strip()
        effort = os.environ.get("AI_JUDGMENT_REASONING_EFFORT", "medium").strip().lower()
        timeout_sec = max(30, min(240, int(os.environ.get("AI_JUDGMENT_TIMEOUT_SEC", "110"))))
        max_tokens = max(2048, min(32768, int(os.environ.get("AI_JUDGMENT_MAX_TOKENS", "16384"))))
        try:
            temperature = max(0.0, min(0.7, float(os.environ.get("AI_JUDGMENT_TEMPERATURE", "0.25"))))
        except ValueError:
            temperature = 0.25

        if explicit_key:
            resolved_url = explicit_url or base_llm.priority_base_url or DEFAULT_GEMINI_OPENAI_BASE_URL
            resolved_key = explicit_key
            resolved_model = explicit_model or DEFAULT_JUDGMENT_MODEL
        elif base_llm.priority_base_url.strip() and base_llm.priority_api_key.strip():
            resolved_url = explicit_url or base_llm.priority_base_url.strip()
            resolved_key = base_llm.priority_api_key.strip()
            resolved_model = explicit_model or DEFAULT_JUDGMENT_MODEL
        else:
            resolved_url = explicit_url
            resolved_key = ""
            resolved_model = explicit_model or DEFAULT_JUDGMENT_MODEL

        return cls(
            base_url=resolved_url,
            api_key=resolved_key,
            model=resolved_model,
            reasoning_effort=effort,
            timeout_sec=timeout_sec,
            max_tokens=max_tokens,
            temperature=temperature,
            fallback_llm=base_llm,
        )


def _compute_chg_and_pos(
    key: str,
    quotes: dict[str, dict[str, Any]],
    price_history: dict[str, list[dict[str, Any]]],
) -> dict[str, Any] | None:
    qv = quotes.get(key) or {}
    bars = price_history.get(key) or []
    price = qv.get("price")
    chg_1d = qv.get("change_pct")
    if price is None and bars:
        price = bars[-1].get("c")
    if chg_1d is None and len(bars) >= 2 and bars[-2].get("c") and bars[-1].get("c"):
        prev_c = float(bars[-2]["c"])
        if prev_c > 0:
            chg_1d = round((float(bars[-1]["c"]) - prev_c) / prev_c * 100.0, 2)
    chg_5d = None
    if len(bars) >= 6 and bars[-6].get("c") and bars[-1].get("c"):
        c5 = float(bars[-6]["c"])
        if c5 > 0:
            chg_5d = round((float(bars[-1]["c"]) - c5) / c5 * 100.0, 2)
    pos_60d = None
    if len(bars) >= 10:
        closes = [float(b["c"]) for b in bars[-60:] if b.get("c") is not None]
        if len(closes) >= 5:
            lo, hi, cur = min(closes), max(closes), closes[-1]
            if hi > lo:
                pos_60d = round((cur - lo) / (hi - lo) * 100.0, 1)
    if price is None and chg_1d is None:
        return None
    out: dict[str, Any] = {"key": key}
    if price is not None:
        out["price"] = round(float(price), 3) if float(price) < 10 else round(float(price), 2)
    if chg_1d is not None:
        out["chg_1d_pct"] = round(float(chg_1d), 2)
    if chg_5d is not None:
        out["chg_5d_pct"] = chg_5d
    if pos_60d is not None:
        out["pos_60d_pct"] = pos_60d
    return out


def _flatten_cn_sectors(dual_market: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cn = dual_market.get("cn_market") or {}
    for grp in cn.get("groups") or []:
        for sec in grp.get("sectors") or []:
            if isinstance(sec, dict):
                rows.append(sec)
    return rows


def build_judgment_context(
    store: JsonlArchiveStore,
    *,
    date_str: str | None = None,
    window: str = "auto",
    sector_map: SectorMap | None = None,
    as_of_utc8: datetime | None = None,
) -> tuple[dict[str, Any], dict[str, int], str, str]:
    """Assemble a compact, strictly PIT objective context packet for scheduled AI judgment.

    Returns ``(context_dict, context_stats, resolved_date, resolved_window)``.
    """
    from event_radar.outlook_page import parse_upcoming_calendar_entries
    from event_radar.path_tracker import discover_tracker_rule_files, load_tracker_rules

    now_dt = as_of_utc8 or now_utc8()
    resolved_window = resolve_judgment_window(window, now_dt=now_dt)
    all_dates = store.list_dates("l0")
    target_date = date_str or (all_dates[-1] if all_dates else now_dt.strftime("%Y-%m-%d"))

    smap = sector_map or SectorMap.load()
    rules = load_sentiment_rules()
    lookback_days = resolve_continuous_lookback_days(rules)
    if resolved_window == "weekly":
        lookback_days = max(lookback_days, 7)

    session_win = "pre_open" if resolved_window == "morning" else "rolling"
    spec = build_session_window_spec(
        date_str=target_date,
        window=session_win,
        lookback_days=lookback_days,
    )

    td = date.fromisoformat(target_date)
    base_from = (td - timedelta(days=35)).isoformat()
    win_from = min(spec.start_utc8.date(), td - timedelta(days=7 if resolved_window == "weekly" else 2)).isoformat()

    l0_all = list(store.iter_l0(date_from=base_from, date_to=target_date))
    l1_map = {f.event_id: f for f in store.iter_l1(date_from=base_from, date_to=target_date)}
    base_pairs: list[tuple[L0Event, L1Fact | None]] = [(ev, l1_map.get(ev.event_id)) for ev in l0_all]
    recent_pairs = [(ev, f) for ev, f in base_pairs if ev.date_shard() >= win_from]
    win_pairs = filter_pairs_for_window(recent_pairs, spec)

    raw_quotes = load_macro_quotes_snapshot(store)
    price_history = load_price_history_snapshot(store)
    l2_all = list(store.iter_l2())

    try:
        chain_cfgs = [load_tracker_rules(p) for p in discover_tracker_rule_files()]
    except Exception:  # noqa: BLE001
        chain_cfgs = []

    snap = compute_market_sentiment(
        pairs=win_pairs,
        date_str=target_date,
        window=session_win,
        sector_map=smap,
        as_of_utc8=spec.as_of_utc8,
        apply_decay=spec.apply_decay,
        target_session_label=spec.target_session_label,
        price_history=price_history,
        quotes=raw_quotes,
    )
    impact = build_market_impact_report(
        store=store,
        snapshot=snap,
        quotes=raw_quotes,
        price_history=price_history,
        sector_map=smap,
        l0_events=[ev for ev, _ in recent_pairs],
        l1_facts=l1_map,
        max_shocks=8,
        max_cases=0,
    )
    etf_lookup = {
        str(r["sector"]): {
            "symbol": r.get("etf_symbol", ""),
            "name": r.get("etf_name", ""),
            "is_proxy": bool(r.get("etf_is_proxy", False)),
            "price": r.get("etf_price"),
            "change_1d_pct": r.get("etf_change_1d_pct"),
            "change_5d_pct": r.get("etf_change_5d_pct"),
        }
        for r in impact.get("sector_alignment", [])
    }
    dm = build_dual_market_summary(
        pairs=win_pairs,
        cn_snapshot=snap,
        quotes=raw_quotes,
        price_history=price_history,
        etf_lookup=etf_lookup,
        chain_cfgs=chain_cfgs,
        as_of_utc8=spec.as_of_utc8,
        apply_decay=spec.apply_decay,
    )
    baselines = compute_sector_heat_baselines(
        base_pairs,
        target_date=target_date,
        sector_map=smap,
        as_of_utc8=spec.as_of_utc8,
    )
    macro_signals = build_macro_sector_signals(
        dual_market=dm,
        quotes=raw_quotes,
        price_history=price_history,
        heat_baselines=baselines,
        l2_records=l2_all,
        chain_cfgs=chain_cfgs,
        sector_map=smap,
        date_str=target_date,
    )
    cal_info = parse_upcoming_calendar_entries(recent_pairs, max_items=6)
    word_cloud = build_topic_word_cloud(win_pairs, target_date=target_date, as_of_utc8=spec.as_of_utc8, max_words=12)
    briefing = build_plain_briefing(
        dual_market=dm,
        snapshot=snap,
        quotes=raw_quotes,
        impact_report=impact,
        date_str=target_date,
        window=session_win,
        word_cloud=word_cloud,
        macro_signals=macro_signals,
        calendar_entries=cal_info.get("items") or [],
        as_of_utc8=now_dt,
    )

    # 1. Global & CN pricing anchors (including China overnight pricing proxies)
    global_keys = ("SPX", "NDX", "SOX", "VIX", "US10Y", "DXY", "USDCNH", "BRENT", "XAU", "LME_CU", "US_ASHR", "US_FXI", "A50_FUT")
    cn_keys = ("CSI300", "CSI500", "CSI1000", "CYB", "STAR50", "HSTECH", "CN10Y_ETF")
    global_anchors = [x for k in global_keys if (x := _compute_chg_and_pos(k, raw_quotes, price_history))]
    cn_benchmarks = [x for k in cn_keys if (x := _compute_chg_and_pos(k, raw_quotes, price_history))]

    # 2. Macro super-sectors
    super_sectors_out: list[dict[str, Any]] = []
    for row in macro_signals.get("super_sectors") or []:
        super_sectors_out.append(
            {
                "name": str(row.get("name") or ""),
                "style": str(row.get("style") or ""),
                "pulse_regime": str(row.get("pulse_label") or row.get("regime") or ""),
                "etf_1d_pct": row.get("etf_1d"),
                "etf_5d_pct": row.get("etf_5d"),
                "pos_60d_pct": row.get("pos_60d"),
                "crowded": bool(row.get("crowded")),
                "us_spillover": round(float(row.get("us_spillover") or 0.0), 1),
                "reasons": [str(x)[:70] for x in (row.get("reasons") or [])[:2]],
            }
        )

    # 3. 31 SW industries: leaders, laggards, and biggest news-vs-ETF divergences
    cn_rows = _flatten_cn_sectors(dm)
    active_cn = [r for r in cn_rows if int(r.get("total_count") or 0) > 0 or r.get("etf_change_1d_pct") is not None]

    def _pack_sector(r: dict[str, Any]) -> dict[str, Any]:
        sec_name = str(r.get("sector") or "")
        return {
            "sector": sec_name,
            "plain_name": SECTOR_PLAIN_NAMES.get(sec_name, ""),
            "sentiment": round(float(r.get("sentiment_index") or 0.0), 1),
            "events": int(r.get("total_count") or 0),
            "etf_1d_pct": r.get("etf_change_1d_pct"),
            "etf_5d_pct": r.get("etf_change_5d_pct"),
            "lead": str(r.get("lead_summary") or "")[:64],
        }

    leaders = sorted(
        [r for r in active_cn if r.get("etf_change_1d_pct") is not None or float(r.get("sentiment_index") or 0) > 0],
        key=lambda r: (float(r.get("etf_change_1d_pct") or 0.0) * 10.0 + float(r.get("sentiment_index") or 0.0) * 0.4),
        reverse=True,
    )[:5]
    laggards = sorted(
        active_cn,
        key=lambda r: (float(r.get("etf_change_1d_pct") or 0.0) * 10.0 + float(r.get("sentiment_index") or 0.0) * 0.4),
    )[:4]

    divergences: list[tuple[float, dict[str, Any]]] = []
    for r in active_cn:
        ret = r.get("etf_change_1d_pct")
        sent = float(r.get("sentiment_index") or 0.0)
        if ret is None:
            continue
        ret_f = float(ret)
        if sent >= 15.0 and ret_f <= -0.3:
            gap = abs(sent) + abs(ret_f) * 18.0
            divergences.append((gap, {**_pack_sector(r), "divergence_type": "消息暖但ETF跌"}))
        elif sent <= -15.0 and ret_f >= 0.4:
            gap = abs(sent) + abs(ret_f) * 18.0
            divergences.append((gap, {**_pack_sector(r), "divergence_type": "消息冷但ETF涨"}))
    divergences.sort(key=lambda x: x[0], reverse=True)

    # 4. Curated official policies & high-signal catalysts (deduplicated, newest-first!)
    valid_l1: list[tuple[L0Event, L1Fact]] = sorted(
        [(ev, f) for ev, f in win_pairs if f is not None and not f.is_noise],
        key=lambda pf: pf[0].captured_at,
        reverse=True,
    )
    clustered = dedupe_story_pairs(valid_l1)

    _routine_struct_prefixes = ("em:holder_trade", "em:top_list_inst", "em:block_trade", "sse:margin", "em:margin")
    fresh_cutoff_str = (now_dt - timedelta(hours=36)).isoformat(timespec="seconds")

    def _pack_event(ev: L0Event, fact: L1Fact, dup_cnt: int) -> dict[str, Any]:
        return {
            "summary": (fact.fact_summary or ev.title).strip()[:96],
            "source": ev.source,
            "captured_at": ev.captured_at[5:16].replace("T", " "),
            "event_type": fact.event_type,
            "polarity": fact.fact_polarity,
            "origin_market": fact.origin_market,
            "link_level": fact.a_share_link_level,
            "sectors": fact.sectors[:3],
            "key_numbers": fact.key_numbers[:3],
            "sources_count": dup_cnt,
        }

    policy_cands = [
        item
        for item in clustered
        if is_official_policy_source(item[0].source) or item[1].event_type == "policy_macro"
    ]
    policy_cands.sort(
        key=lambda item: (
            1 if is_official_policy_source(item[0].source) else 0,
            1 if item[0].captured_at >= fresh_cutoff_str else 0,
            item[0].captured_at,
        ),
        reverse=True,
    )
    policies = [_pack_event(ev, f, cnt) for ev, f, cnt in policy_cands[:6]]
    policy_ids = {ev.event_id for ev, _f, _c in policy_cands[:6]}

    def _is_frontier_ms(ev: L0Event, fact: L1Fact) -> bool:
        return is_frontier_tech_milestone(
            f"{fact.fact_summary} {ev.title} {ev.snippet}",
            event_type=fact.event_type,
            confirmation_level=fact.confirmation_level,
        )

    catalyst_cands = [
        item
        for item in clustered
        if item[0].event_id not in policy_ids
        and not item[0].source.startswith(_routine_struct_prefixes)
        and (
            item[1].is_unexpected
            or _is_frontier_ms(item[0], item[1])
            or item[1].a_share_link_level != "theme_only"
            or item[2] >= 2
        )
    ]
    catalyst_cands.sort(
        key=lambda item: (
            1 if item[0].captured_at >= fresh_cutoff_str else 0,
            1 if item[1].model_version != "struct-v1" else 0,
            1 if (item[1].is_unexpected or _is_frontier_ms(item[0], item[1])) else 0,
            min(item[2], 6),
            item[0].captured_at,
        ),
        reverse=True,
    )
    selected_cands = list(catalyst_cands[:10])
    selected_ids = {ev.event_id for ev, _f, _c in selected_cands}
    # Ensure up to 2 fresh frontier AI/chip milestone launches are always visible to AI judgment
    fresh_ft_cands = [
        item
        for item in catalyst_cands
        if item[0].captured_at >= fresh_cutoff_str and _is_frontier_ms(item[0], item[1])
    ]
    existing_ft = sum(1 for ev, f, _c in selected_cands if _is_frontier_ms(ev, f))
    for item in fresh_ft_cands:
        if existing_ft >= 2 or len(selected_cands) >= 12:
            break
        if item[0].event_id in selected_ids:
            continue
        selected_cands.append(item)
        selected_ids.add(item[0].event_id)
        existing_ft += 1
    catalysts = [_pack_event(ev, f, cnt) for ev, f, cnt in selected_cands]

    # 5. Risk alerts & supply chain shocks
    risk_alerts: list[dict[str, Any]] = []
    for sh in (impact.get("top_shocks") or [])[:5]:
        stocks_raw = sh.get("a_share_stocks") or []
        stock_labels = [
            f"{s.get('code', '')}({s.get('name', '')})" if isinstance(s, dict) else str(s)
            for s in stocks_raw[:3]
        ]
        risk_alerts.append(
            {
                "label": str(sh.get("shock_label") or sh.get("sector") or "突发冲击"),
                "sector": str(sh.get("sector") or ""),
                "polarity": str(sh.get("fact_polarity") or "negative"),
                "stocks": stock_labels,
                "summary": str(sh.get("summary") or sh.get("title") or "")[:96],
            }
        )

    # 6. Active industry chains summary (newest 240 valid events)
    chain_pulse: list[dict[str, Any]] = []
    recent_text_items = [
        (f"{ev.title} {f.fact_summary}", f.fact_polarity)
        for ev, f in valid_l1[:240]
    ]
    for cfg in chain_cfgs:
        cid = str(cfg.get("id") or "")
        cname = str(cfg.get("short_name") or cfg.get("name") or cid)
        pos_c = neg_c = total_c = 0
        hot_nodes: list[str] = []
        for node in cfg.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            kws = [str(k).lower() for k in (node.get("keywords") or []) if str(k).strip()]
            if not kws:
                continue
            node_hits = 0
            for txt, pol in recent_text_items:
                low = txt.lower()
                if any(kw in low for kw in kws[:6]):
                    node_hits += 1
                    total_c += 1
                    if pol == "positive":
                        pos_c += 1
                    elif pol == "negative":
                        neg_c += 1
            if node_hits >= 2 and len(hot_nodes) < 3:
                hot_nodes.append(str(node.get("name") or node.get("id") or ""))
        if total_c > 0:
            chain_pulse.append(
                {
                    "chain": cname,
                    "mentions": total_c,
                    "pos": pos_c,
                    "neg": neg_c,
                    "hot_nodes": hot_nodes,
                }
            )
    chain_pulse.sort(key=lambda x: x["mentions"], reverse=True)

    # 7. Upcoming 7-day calendar (exclude past MM-DD)
    now_mmdd = now_dt.strftime("%m-%d")
    upcoming_cal: list[dict[str, str]] = []
    for item in (cal_info.get("items") or []):
        dt_lbl = str(item.get("date_label") or "").strip()
        m_dt = re.match(r"^(\d{2}-\d{2})", dt_lbl)
        if m_dt and m_dt.group(1) < now_mmdd:
            continue
        upcoming_cal.append(
            {
                "date": dt_lbl,
                "country": str(item.get("country") or ""),
                "title": str(item.get("title") or "")[:72],
                "importance": str(item.get("importance") or ""),
            }
        )
        if len(upcoming_cal) >= 6:
            break

    # 8. Objective PIT L2 reference
    pit_stats = impact.get("pit_impact_stats") or {}
    pit_ov = pit_stats.get("overall") if isinstance(pit_stats.get("overall"), dict) else {}
    pit_ref: dict[str, Any] = {
        "total_samples": int(pit_stats.get("aligned_count") or len(l2_all)),
        "hit_rate_pct": pit_ov.get("hit_rate_pct"),
        "mean_pos_t1_pct": pit_ov.get("mean_pos_t1_pct"),
        "mean_neg_t1_pct": pit_ov.get("mean_neg_t1_pct"),
        "high_open_fade_rate_pct": pit_ov.get("high_open_fade_rate_pct"),
    }

    # 9. Strictly PIT calibrated pre-open broad-market & sector forecast summary (zero LLM).
    # In morning/pre_open window, prefer the frozen same-day `views/pre_open_forecast.json`
    # written by `forecast --record --write-views` so AI judgment interprets the exact live forecast
    # without redundant recomputation or drift.
    pre_open_fc_summary: dict[str, Any] | None = None
    try:
        from event_radar.pre_open_forecast import (
            build_pre_open_forecast,
            compact_forecast_summary,
        )

        fc_raw: dict[str, Any] | None = None
        if resolved_window == "morning":
            cached_fc_path = store.data_dir / "views" / "pre_open_forecast.json"
            if cached_fc_path.is_file():
                try:
                    loaded_fc = json.loads(cached_fc_path.read_text(encoding="utf-8"))
                    if isinstance(loaded_fc, dict):
                        fc_td = str(loaded_fc.get("target_trade_date") or "").strip()
                        if fc_td == target_date:
                            fc_raw = loaded_fc
                except (OSError, ValueError):
                    fc_raw = None

        if fc_raw is None and price_history and "CSI300" in price_history:
            fc_date = target_date if resolved_window == "morning" else None
            fc_raw = build_pre_open_forecast(
                store=store,
                target_date=fc_date,
                as_of_utc8=now_dt,
                price_history=price_history,
                quotes=raw_quotes,
                sector_map=smap,
                precomputed_pairs=recent_pairs,
                include_oos_backtest=True,
            )

        if isinstance(fc_raw, dict):
            pre_open_fc_summary = compact_forecast_summary(fc_raw)
    except Exception:  # noqa: BLE001
        pre_open_fc_summary = None

    rep = briefing.get("report") or {}
    risk_gate = macro_signals.get("risk_gate") or {}

    context: dict[str, Any] = {
        "meta": {
            "date": target_date,
            "window": resolved_window,
            "window_label": _WINDOW_LABELS.get(resolved_window, resolved_window),
            "as_of_utc8": now_dt.isoformat(timespec="seconds"),
            "us_session_status": str(rep.get("us_session_status") or ""),
            "us_status_label": str(rep.get("us_status_label") or ""),
            "cn_weather": str((briefing.get("cn_weather") or {}).get("label") or ""),
            "us_weather": str((briefing.get("us_weather") or {}).get("label") or ""),
            "rule_stance": str(rep.get("stance_label") or ""),
            "rule_headline": str(rep.get("rule_headline") or briefing.get("rule_one_liner") or ""),
            "hot_words": list(briefing.get("top_hot_words") or [])[:8],
        },
        "overseas_risk_gate": {
            "status": str(risk_gate.get("status") or ""),
            "label": str(risk_gate.get("label") or ""),
            "summary": str(risk_gate.get("summary") or "")[:140],
            "anchors": global_anchors,
        },
        "pre_open_forecast": pre_open_fc_summary,
        "cn_benchmarks": cn_benchmarks,
        "macro_super_sectors": super_sectors_out,
        "industry_leaders": [_pack_sector(r) for r in leaders],
        "industry_laggards": [_pack_sector(r) for r in laggards],
        "industry_divergences": [d for _, d in divergences[:4]],
        "official_policies": policies,
        "key_catalysts": catalysts,
        "risk_alerts": risk_alerts,
        "chain_pulse": chain_pulse[:6],
        "upcoming_calendar": upcoming_cal,
        "pit_l2_reference": pit_ref,
    }

    stats = {
        "events_considered": len(valid_l1),
        "policies_count": len(policies),
        "catalysts_count": len(catalysts),
        "risks_count": len(risk_alerts),
        "quotes_available": len(global_anchors) + len(cn_benchmarks),
        "l2_samples": int(pit_ref["total_samples"]),
        "pre_open_forecast_ready": 1 if pre_open_fc_summary is not None else 0,
    }
    return context, stats, target_date, resolved_window


def validate_ai_judgment_payload(
    raw: Any,
    *,
    require_v2: bool = False,
) -> dict[str, Any] | None:
    """Strictly validate and normalize LLM JSON output against ai_judgment.v2 (v1 compatible) & guardrails."""
    if not isinstance(raw, dict):
        return None

    # Stance block
    raw_stance = raw.get("stance")
    if not isinstance(raw_stance, dict):
        return None
    stance_label = _clean_text_field(raw_stance.get("label"), 32)
    stance_tone = str(raw_stance.get("tone") or "warn").strip().lower()
    if stance_tone not in _VALID_TONES:
        stance_tone = "warn"
    overseas_impact = _clean_text_field(raw_stance.get("overseas_impact"), 180)
    confidence_note = _clean_text_field(raw_stance.get("confidence_note"), 180)
    if not stance_label or len(overseas_impact) < 12 or len(confidence_note) < 10:
        return None

    executive_summary = _clean_text_field(raw.get("executive_summary"), 260)
    if len(executive_summary) < 25:
        return None

    # Beginner-first plain_tldr block (required for fresh v2 outputs; graceful synthesis for v1 archives)
    raw_tldr = raw.get("plain_tldr")
    plain_tldr: dict[str, str] = {}
    if isinstance(raw_tldr, dict):
        mood = _clean_text_field(raw_tldr.get("mood_in_one_line"), 140)
        matters = _clean_text_field(raw_tldr.get("what_matters_most"), 160)
        reminder = _clean_text_field(raw_tldr.get("beginner_reminder"), 140)
        if mood and matters and reminder:
            plain_tldr = {
                "mood_in_one_line": mood,
                "what_matters_most": matters,
                "beginner_reminder": reminder,
            }
    if not plain_tldr:
        if require_v2:
            return None
        plain_tldr = {
            "mood_in_one_line": f"{stance_label}：{executive_summary[:72]}",
            "what_matters_most": overseas_impact,
            "beginner_reminder": confidence_note,
        }

    # Jargon translator (2..4 everyday explanations of today's unfamiliar finance/macro terms)
    raw_jargon = raw.get("jargon_translator")
    jargon_translator: list[dict[str, str]] = []
    if isinstance(raw_jargon, list):
        for item in raw_jargon[:5]:
            if not isinstance(item, dict):
                continue
            term = _clean_text_field(item.get("term"), 28)
            meaning = _clean_text_field(item.get("plain_meaning"), 110)
            why = _clean_text_field(item.get("why_it_matters"), 120)
            if term and len(meaning) >= 8 and len(why) >= 8:
                jargon_translator.append(
                    {"term": term, "plain_meaning": meaning, "why_it_matters": why}
                )
    if require_v2 and not jargon_translator:
        return None

    # Core themes (1..5)
    raw_themes = raw.get("core_themes")
    if not isinstance(raw_themes, list) or not raw_themes:
        return None
    core_themes: list[dict[str, Any]] = []
    for item in raw_themes[:5]:
        if not isinstance(item, dict):
            continue
        title = _clean_text_field(item.get("title"), 36)
        direction = _clean_text_field(item.get("direction") or "重点关注", 16)
        horizon = _clean_text_field(item.get("horizon") or "1~3天短线", 16)
        logic = _clean_text_field(item.get("logic"), 240)
        risk_note = _clean_text_field(item.get("risk_note"), 160)
        sectors_raw = item.get("sectors")
        sectors = [
            _clean_text_field(s, 20)
            for s in (sectors_raw if isinstance(sectors_raw, list) else [])
            if _clean_text_field(s, 20)
        ][:4]
        plain_sectors = _clean_text_field(item.get("plain_sectors"), 48)
        if not plain_sectors and sectors:
            plain_bits = [SECTOR_PLAIN_NAMES.get(s, "").split("、")[0] for s in sectors if SECTOR_PLAIN_NAMES.get(s)]
            plain_sectors = (
                f"{'、'.join(plain_bits[:2])}（{'/'.join(sectors[:2])}）" if plain_bits else " / ".join(sectors[:3])
            )
        plain_takeaway = _clean_text_field(item.get("plain_takeaway"), 120) or _clean_text_field(logic, 80)
        if title and len(logic) >= 15:
            core_themes.append(
                {
                    "title": title,
                    "direction": direction,
                    "horizon": horizon,
                    "sectors": sectors,
                    "plain_sectors": plain_sectors,
                    "plain_takeaway": plain_takeaway,
                    "logic": logic,
                    "risk_note": risk_note,
                }
            )
    if not core_themes:
        return None

    # Policy & catalysts (1..5)
    raw_pol = raw.get("policy_and_catalysts")
    policy_and_catalysts: list[dict[str, str]] = []
    if isinstance(raw_pol, list):
        for item in raw_pol[:5]:
            if not isinstance(item, dict):
                continue
            ev_txt = _clean_text_field(item.get("event"), 60)
            src_hint = _clean_text_field(item.get("source_hint"), 28)
            trans = _clean_text_field(item.get("transmission"), 220)
            plain_impact = _clean_text_field(item.get("plain_impact"), 120) or _clean_text_field(trans, 80)
            pace = _clean_text_field(item.get("pace") or "1~3天情绪波动", 24)
            if ev_txt and len(trans) >= 15:
                policy_and_catalysts.append(
                    {
                        "event": ev_txt,
                        "source_hint": src_hint,
                        "plain_impact": plain_impact,
                        "transmission": trans,
                        "pace": pace,
                    }
                )
    if not policy_and_catalysts:
        return None

    # Divergence watch (0..4)
    raw_div = raw.get("divergence_watch")
    divergence_watch: list[dict[str, str]] = []
    if isinstance(raw_div, list):
        for item in raw_div[:4]:
            if not isinstance(item, dict):
                continue
            tgt = _clean_text_field(item.get("target"), 36)
            sig = _clean_text_field(item.get("signal"), 28)
            interp = _clean_text_field(item.get("interpretation"), 180)
            if tgt and len(interp) >= 12:
                divergence_watch.append(
                    {"target": tgt, "signal": sig, "interpretation": interp}
                )

    # Risk checklist (1..5)
    raw_risk = raw.get("risk_checklist")
    risk_checklist: list[dict[str, str]] = []
    if isinstance(raw_risk, list):
        for item in raw_risk[:5]:
            if not isinstance(item, dict):
                continue
            lvl = str(item.get("level") or "medium").strip().lower()
            if lvl not in _VALID_RISK_LEVELS:
                lvl = "medium"
            r_title = _clean_text_field(item.get("title"), 40)
            detail = _clean_text_field(item.get("detail"), 180)
            if r_title and len(detail) >= 12:
                risk_checklist.append({"level": lvl, "title": r_title, "detail": detail})
    if not risk_checklist:
        return None

    # Watchpoints (1..5)
    raw_wp = raw.get("watchpoints")
    watchpoints: list[dict[str, str]] = []
    if isinstance(raw_wp, list):
        for item in raw_wp[:5]:
            if not isinstance(item, dict):
                continue
            trig = _clean_text_field(item.get("trigger"), 56)
            conf = _clean_text_field(item.get("confirm"), 140)
            inv = _clean_text_field(item.get("invalidate"), 140)
            if trig and (conf or inv):
                watchpoints.append({"trigger": trig, "confirm": conf, "invalidate": inv})
    if not watchpoints:
        return None

    normalized = {
        "plain_tldr": plain_tldr,
        "jargon_translator": jargon_translator,
        "stance": {
            "label": stance_label,
            "tone": stance_tone,
            "overseas_impact": overseas_impact,
            "confidence_note": confidence_note,
        },
        "executive_summary": executive_summary,
        "core_themes": core_themes,
        "policy_and_catalysts": policy_and_catalysts,
        "divergence_watch": divergence_watch,
        "risk_checklist": risk_checklist,
        "watchpoints": watchpoints,
    }

    # Hard compliance guardrail scan across entire serialized JSON text
    blob = json.dumps(normalized, ensure_ascii=False)
    hit = _find_forbidden_advice(blob)
    if hit is not None:
        logger.warning("AI judgment output rejected by forbidden-advice guardrail (matched=%r)", hit)
        return None

    return normalized


def render_ai_judgment_markdown(record: dict[str, Any]) -> str:
    """Render a validated AI judgment record into beginner-first + deep-dive Markdown."""
    stance = record.get("stance") or {}
    tldr = record.get("plain_tldr") or {}
    lines = [
        f"# Event Radar · {record.get('window_label', '定时 AI 深度研判')}（{record.get('date', '')}）",
        "",
        (
            f"> 模型: `{record.get('model', '')}` | 提示词: `{record.get('prompt_id', '')}@{record.get('prompt_version', '')}` "
            f"| 生成时间: `{record.get('generated_at', '')}`"
        ),
        "",
    ]

    if tldr:
        lines.extend(
            [
                "## 🌱 30 秒大白话速读（零基础先看这里）",
                "",
                f"- **🌤️ 今天什么天气**：{tldr.get('mood_in_one_line', '')}",
                f"- **💡 最该知道的 1 件事**：{tldr.get('what_matters_most', '')}",
                f"- **🧭 给普通人的实在提醒**：{tldr.get('beginner_reminder', '')}",
                "",
            ]
        )

    jargons = record.get("jargon_translator") or []
    if jargons:
        lines.extend(["## 📖 今日生僻词白话翻译", ""])
        for jg in jargons:
            lines.append(
                f"- **{jg.get('term', '')}**：{jg.get('plain_meaning', '')} —— *为何重要*：{jg.get('why_it_matters', '')}"
            )
        lines.append("")

    lines.extend(
        [
            f"## 一、今日定调：{stance.get('label', '震荡分化')}",
            "",
            f"{record.get('executive_summary', '')}",
            "",
            f"- **外盘与大环境**：{stance.get('overseas_impact', '')}",
            f"- **确定与分歧**：{stance.get('confidence_note', '')}",
            "",
            "## 二、重点方向拆解",
            "",
        ]
    )
    for idx, th in enumerate(record.get("core_themes") or [], start=1):
        sec_str = f"（{th.get('plain_sectors')}）" if th.get("plain_sectors") else (
            f"（{' / '.join(th.get('sectors') or [])}）" if th.get("sectors") else ""
        )
        lines.append(f"### {idx}. {th.get('title', '')} · `[{th.get('direction', '')} · {th.get('horizon', '')}]`{sec_str}")
        if th.get("plain_takeaway"):
            lines.append(f"- **一句话白话**：{th.get('plain_takeaway', '')}")
        lines.append(f"- **详细逻辑**：{th.get('logic', '')}")
        if th.get("risk_note"):
            lines.append(f"- **避坑提醒**：{th.get('risk_note', '')}")
        lines.append("")

    lines.append("## 三、政策与大事件影响拆解")
    lines.append("")
    for pc in record.get("policy_and_catalysts") or []:
        src = f"（{pc['source_hint']}）" if pc.get("source_hint") else ""
        lines.append(f"- **{pc.get('event', '')}**{src} · `{pc.get('pace', '')}`")
        if pc.get("plain_impact"):
            lines.append(f"  - 白话影响：{pc.get('plain_impact', '')}")
        lines.append(f"  - 传导路径：{pc.get('transmission', '')}")
    lines.append("")

    if record.get("divergence_watch"):
        lines.append("## 四、消息与涨跌反差雷达")
        lines.append("")
        for dv in record.get("divergence_watch") or []:
            lines.append(f"- **{dv.get('target', '')}** · `[{dv.get('signal', '')}]`：{dv.get('interpretation', '')}")
        lines.append("")

    lines.append("## 五、避坑与风险清单")
    lines.append("")
    for rk in record.get("risk_checklist") or []:
        lvl_icon = "🔴" if rk.get("level") == "high" else "🟡"
        lines.append(f"- {lvl_icon} **{rk.get('title', '')}**：{rk.get('detail', '')}")
    lines.append("")

    lines.append("## 六、今天怎么看盘验证（简单观察清单）")
    lines.append("")
    for wp in record.get("watchpoints") or []:
        lines.append(f"- **盯什么：{wp.get('trigger', '')}**")
        if wp.get("confirm"):
            lines.append(f"  - ✅ 如果看到这样（说明稳住）：{wp.get('confirm', '')}")
        if wp.get("invalidate"):
            lines.append(f"  - ⚠️ 如果出现这样（先观望别追）：{wp.get('invalidate', '')}")
    lines.append("")
    lines.append(f"> _{record.get('disclaimer', _DISCLAIMER)}_")
    return "\n".join(lines).strip() + "\n"


def render_ai_judgment_telegram_block(record: dict[str, Any] | None) -> str:
    """Render a compact beginner-friendly Telegram HTML block (<= 560 chars) for digest inclusion."""
    if not isinstance(record, dict) or not record.get("executive_summary"):
        return ""
    stance = record.get("stance") or {}
    tldr = record.get("plain_tldr") or {}
    model = str(record.get("model") or "")
    w_lbl = str(record.get("window_label") or "AI 研判")
    lead_line = str(tldr.get("mood_in_one_line") or record.get("executive_summary") or "")[:130]
    lines = [
        f"<b>🤖 {html.escape(w_lbl)}</b> <i>({html.escape(model)})</i>",
        f"• <b>大白话</b>：{html.escape(str(stance.get('label') or ''))} — {html.escape(lead_line)}",
    ]
    if tldr.get("beginner_reminder"):
        lines.append(f"• <b>提醒</b>：{html.escape(str(tldr['beginner_reminder'])[:110])}")
    themes = record.get("core_themes") or []
    if themes:
        t_bits = [
            f"{th.get('title', '')}({th.get('direction', '')}/{th.get('horizon', '')})"
            for th in themes[:2]
            if isinstance(th, dict)
        ]
        if t_bits:
            lines.append(f"• <b>看点</b>：{html.escape('；'.join(t_bits))}")
    wps = record.get("watchpoints") or []
    if wps and isinstance(wps[0], dict) and wps[0].get("trigger"):
        lines.append(f"• <b>盯盘</b>：{html.escape(str(wps[0]['trigger'])[:70])}")
    block = "\n".join(lines)
    if len(block) > 560:
        block = block[:557] + "…"
    return block


def load_cached_ai_judgment(
    store: JsonlArchiveStore,
    date_str: str | None = None,
    *,
    max_age_days: int = 3,
) -> dict[str, Any] | None:
    """Load the latest validated scheduled AI judgment snapshot if present and reasonably fresh."""
    candidates: list[Path] = []
    if date_str:
        year = date_str[:4]
        arch_dir = store.data_dir / _ARCHIVE_DIR_REL / year
        for win in ("weekly", "evening", "morning"):
            candidates.append(arch_dir / f"{date_str}_{win}.json")
    candidates.append(store.data_dir / _LATEST_JSON_REL)

    ref_date: date | None = None
    if date_str:
        try:
            ref_date = date.fromisoformat(date_str)
        except ValueError:
            ref_date = None

    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        validated = validate_ai_judgment_payload(raw)
        if validated is None:
            continue
        rec_date_s = str(raw.get("date") or "")
        if ref_date is not None and rec_date_s:
            try:
                rec_d = date.fromisoformat(rec_date_s)
                if rec_d > ref_date or (ref_date - rec_d).days > max_age_days:
                    continue
            except ValueError:
                pass
        # Preserve metadata alongside validated fields
        return {
            "schema_version": str(raw.get("schema_version") or AI_JUDGMENT_SCHEMA_VERSION),
            "date": rec_date_s,
            "window": str(raw.get("window") or "morning"),
            "window_label": str(raw.get("window_label") or _WINDOW_LABELS.get(str(raw.get("window") or ""), "定时 AI 研判")),
            "generated_at": str(raw.get("generated_at") or ""),
            "model": str(raw.get("model") or ""),
            "endpoint": str(raw.get("endpoint") or ""),
            "prompt_id": str(raw.get("prompt_id") or "ai_research_judgment"),
            "prompt_version": str(raw.get("prompt_version") or ""),
            "context_stats": raw.get("context_stats") if isinstance(raw.get("context_stats"), dict) else {},
            **validated,
            "disclaimer": str(raw.get("disclaimer") or _DISCLAIMER),
        }
    return None


def _build_effort_variants(
    payload_plain: dict[str, Any],
    effort: str,
) -> list[dict[str, Any]]:
    eff = effort.strip().lower()
    variants: list[dict[str, Any]] = []
    seen_efforts: set[str] = set()
    order: list[str] = []
    if eff in _ALLOWED_EFFORTS:
        order.append(eff)
        if eff in ("max", "high", "medium"):
            order.append("low")
        if eff != "none":
            order.append("none")
    for cand_eff in order:
        if cand_eff in seen_efforts:
            continue
        seen_efforts.add(cand_eff)
        v = dict(payload_plain)
        v["reasoning_effort"] = cand_eff
        variants.append(v)
    variants.append(dict(payload_plain))
    if int(payload_plain.get("max_tokens") or 0) > 8192:
        v_cap = dict(payload_plain)
        v_cap["max_tokens"] = 8192
        variants.append(v_cap)
    return variants


def _summarize_usage(data: dict[str, Any]) -> str:
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return ""
    bits: list[str] = []
    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
        if usage.get(k) is not None:
            bits.append(f"{k}={usage[k]}")
    comp_det = usage.get("completion_tokens_details")
    if isinstance(comp_det, dict) and comp_det.get("reasoning_tokens") is not None:
        bits.append(f"reasoning_tokens={comp_det['reasoning_tokens']}")
    return ", ".join(bits)


def run_ai_judgment(
    *,
    store: JsonlArchiveStore,
    date_str: str | None = None,
    window: str = "auto",
    llm_config: AiJudgmentLlmConfig | None = None,
    prompt_spec: PromptSpec | None = None,
    prompts_dir: Path | None = None,
    http_post: LlmHttpPostFn | None = None,
    write_files: bool = True,
    as_of_utc8: datetime | None = None,
) -> dict[str, Any] | None:
    """Execute one scheduled deep AI judgment call with multi-tier failover and strict guardrails.

    Writes ``views/ai_judgment.json``, ``views/ai_judgments/YYYY/YYYY-MM-DD_{window}.json``, and
    ``views/ai_judgment.md`` when ``write_files=True``. Returns ``None`` cleanly when LLM is not
    configured or all endpoints fail/violate guardrails.
    """
    cfg = llm_config or AiJudgmentLlmConfig.from_env()
    if not cfg.is_enabled:
        logger.info("AI judgment skipped: no active LLM endpoint configured")
        return None

    spec = prompt_spec or load_prompt("ai_research_judgment", prompts_dir=prompts_dir)
    context, ctx_stats, target_date, resolved_window = build_judgment_context(
        store=store,
        date_str=date_str,
        window=window,
        as_of_utc8=as_of_utc8,
    )
    as_of_iso = str(context["meta"]["as_of_utc8"])
    context_json = json.dumps(context, ensure_ascii=False, separators=(",", ":"))

    system_prompt = spec.render_system()
    user_prompt = spec.render_user(
        {
            "date": target_date,
            "window": resolved_window,
            "as_of_utc8": as_of_iso,
            "context_json": context_json,
        },
        scenario=resolved_window,
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    post_fn = http_post or _default_llm_post
    validated: dict[str, Any] | None = None
    used_model = ""
    used_endpoint = ""

    for ep in cfg.iter_endpoints():
        url = f"{ep.base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {ep.api_key}",
            "Content-Type": "application/json",
        }
        eff_max_tokens = _effective_max_tokens(ep, cfg.max_tokens)
        payload_plain: dict[str, Any] = {
            "model": ep.model,
            "messages": messages,
            "temperature": cfg.temperature,
            "max_tokens": eff_max_tokens,
            "response_format": {"type": "json_object"},
        }
        variants = _build_effort_variants(payload_plain, ep.reasoning_effort)

        for vi, req_payload in enumerate(variants):
            req_eff = str(req_payload.get("reasoning_effort") or "default")
            try:
                raw_resp = post_fn(
                    url,
                    headers,
                    json.dumps(req_payload, ensure_ascii=False).encode("utf-8"),
                    ep.timeout_sec,
                )
                data = json.loads(raw_resp.decode("utf-8"))
                choice0 = data["choices"][0]
                usage_s = _summarize_usage(data)
                finish_reason = str(choice0.get("finish_reason") or "").lower()
                raw_content = str(choice0["message"].get("content") or "").strip()
                if finish_reason == "length":
                    has_lower_effort = any(
                        str(v.get("reasoning_effort") or "") in ("low", "none")
                        and str(v.get("reasoning_effort") or "") != req_eff
                        for v in variants[vi + 1 :]
                    )
                    logger.warning(
                        "AI judgment %s (%s, effort=%s, max_tokens=%d) truncated (finish_reason=length, content_chars=%d%s)%s",
                        ep.name,
                        ep.model,
                        req_eff,
                        int(req_payload.get("max_tokens") or 0),
                        len(raw_content),
                        f", {usage_s}" if usage_s else "",
                        "; retrying lower reasoning_effort on same model" if has_lower_effort else "",
                    )
                    if has_lower_effort:
                        continue
                    break
                if is_provider_error_banner(raw_content):
                    logger.warning("AI judgment %s (%s) returned provider error banner", ep.name, ep.model)
                    break
                parsed_obj = _extract_json_dict(raw_content)
                if parsed_obj is None:
                    logger.warning(
                        "AI judgment %s (%s, effort=%s) returned non-JSON content (chars=%d)",
                        ep.name,
                        ep.model,
                        req_eff,
                        len(raw_content),
                    )
                    break
                require_v2 = str(spec.guardrails.get("schema_version") or "") == AI_JUDGMENT_SCHEMA_VERSION
                cand = validate_ai_judgment_payload(parsed_obj, require_v2=require_v2)
                if cand is None:
                    logger.warning(
                        "AI judgment %s (%s, effort=%s) failed schema/guardrail validation (keys=%s)",
                        ep.name,
                        ep.model,
                        req_eff,
                        sorted(parsed_obj.keys()),
                    )
                    break
                validated = cand
                used_model = ep.model
                used_endpoint = ep.name
                logger.info(
                    "AI judgment succeeded via %s (%s, effort=%s, content_chars=%d%s)",
                    ep.name,
                    ep.model,
                    req_eff,
                    len(raw_content),
                    f", {usage_s}" if usage_s else "",
                )
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 400 and vi + 1 < len(variants):
                    logger.info(
                        "AI judgment %s (%s) HTTP 400 on variant %d (effort=%s, max_tokens=%d); retrying next variant",
                        ep.name,
                        ep.model,
                        vi,
                        req_eff,
                        int(req_payload.get("max_tokens") or 0),
                    )
                    continue
                logger.warning("AI judgment %s (%s) HTTP %s; trying fallback if configured", ep.name, ep.model, exc.code)
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning("AI judgment %s (%s) failed (%s); trying fallback if configured", ep.name, ep.model, type(exc).__name__)
                break

        if validated is not None:
            break

    if validated is None:
        return None

    record: dict[str, Any] = {
        "schema_version": AI_JUDGMENT_SCHEMA_VERSION,
        "date": target_date,
        "window": resolved_window,
        "window_label": _WINDOW_LABELS.get(resolved_window, resolved_window),
        "generated_at": now_utc8_iso(),
        "model": used_model,
        "endpoint": used_endpoint,
        "prompt_id": spec.id,
        "prompt_version": spec.version,
        "context_stats": ctx_stats,
        **validated,
        "disclaimer": _DISCLAIMER,
    }

    serialized_json = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
    store.guard.assert_clean(serialized_json, context="ai_judgment_json")
    rendered_md = render_ai_judgment_markdown(record)
    store.guard.assert_clean(rendered_md, context="ai_judgment_md")

    if write_files:
        latest_json_path = store.data_dir / _LATEST_JSON_REL
        latest_md_path = store.data_dir / _LATEST_MD_REL
        archive_path = store.data_dir / _ARCHIVE_DIR_REL / target_date[:4] / f"{target_date}_{resolved_window}.json"
        for p, content in (
            (latest_json_path, serialized_json),
            (archive_path, serialized_json),
            (latest_md_path, rendered_md),
        ):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")

    return record
