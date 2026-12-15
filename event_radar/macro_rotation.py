"""Deterministic A-Share Macro Super-Sector Rotation & Dual-Horizon Signal Engine.

Top-down investment workflow (strictly zero-LLM subjective scoring, 100% Point-in-Time):
1. Global / US Risk Gate (`us_risk_gate`): evaluates overnight US equity/rates/VIX spillover onto
   A-share risk appetite (e.g. penalizing aggressive tech longs when US markets sell off and
   lifting defensive high-dividend / gold sectors).
2. 7 A-Share Macro Super-Sectors (`rules/macro_rotation_v1.toml`): rolls up all 31 SW2021
   industries into 7 intuitive macro themes and computes BOTH:
   - Short-Term Event Pulse (1~3 trading days): fresh macro/industry catalysts + US overnight
     spillover + tape resonance + own-baseline heat burst - pre-5d crowding penalty.
   - Swing Macro Rotation (3~10 trading days): sustained macro/supply-chain theme + 60-day price
     range odds (low-position catalyst bonus vs high-position drag) + US/commodity macro trend +
     relative momentum inflection vs CSI300.
3. Downward Drill-Down: each super-sector links to its constituent SW sub-sectors, 60-day
   excess sparkline, historical L2 PIT verification stats, and objective A-share supply-chain
   leader mappings (reusing `rules/supply_chain_entities.toml` and `rules/tracker_*.toml`).
"""

from __future__ import annotations

import math
import re
import tomllib
from pathlib import Path
from typing import Any

from event_radar.config import SectorMap, project_root
from event_radar.models import L2ImpulseRecord, now_utc8_iso
from event_radar.path_tracker import build_sparkline_with_meta
from event_radar.sessions import is_fresh_for_trading_day
from event_radar.supply_chain import load_supply_chain_registry

DEFAULT_MACRO_ROTATION_RULES = project_root() / "rules" / "macro_rotation_v1.toml"

_MR_CN_RE = re.compile(
    r"中国|国产|A股|沪深|科创|央企|国务院|财政部|人民银行|发改委|工信部|卫健委|医保局|统计局|证监会|"
    r"华为|昇腾|DeepSeek|深度求索|比亚迪|宁德时代|中芯|寒武纪|海光|腾讯|阿里|字节|小米|中船|商飞",
    re.IGNORECASE,
)
_MR_WEAK_FOREIGN_RE = re.compile(
    r"美国最高法院.*苹果|Masimo|Apple\s*Watch|WhatsApp.*(?:SIM|Meta|印度)|美印签署贸易协议|津巴布韦|BancFirst|肯尼亚央行|香港学生宿位",
    re.IGNORECASE,
)


def _mr_ev_rank(e: dict[str, Any]) -> float:
    imp = float(e.get("bull_delta") or 0.0) + float(e.get("bear_delta") or 0.0)
    blob = f"{e.get('summary', '')} {e.get('title', '')}"
    mul = 1.0
    if _MR_WEAK_FOREIGN_RE.search(blob):
        mul = 0.42
    elif _MR_CN_RE.search(blob):
        mul = 1.25
    if str(e.get("magnitude_tier") or "") == "blockbuster":
        mul *= 1.22
    if int(e.get("source_count") or 1) >= 3:
        mul *= 1.15
    return imp * mul


def load_macro_rotation_rules(path: Path | None = None) -> dict[str, Any]:
    target = path or DEFAULT_MACRO_ROTATION_RULES
    with target.open("rb") as fh:
        return tomllib.load(fh)


def _clamp(v: float, lo: float = -100.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, float(v)))


def _quote_chg(quotes: dict[str, dict[str, Any]], *keys: str) -> tuple[float | None, float | None, str]:
    """Return (change_pct, price, matched_key) for the first available live quote key."""
    for k in keys:
        q = quotes.get(k)
        if isinstance(q, dict) and q.get("change_pct") is not None:
            try:
                chg = float(q["change_pct"])
                price = float(q["price"]) if q.get("price") is not None else None
                return chg, price, k
            except (TypeError, ValueError):
                continue
    return None, None, ""


def _compute_trailing_ret_pct(
    price_history: dict[str, list[dict[str, Any]]],
    series_key: str,
    lookback_bars: int,
) -> float | None:
    bars = price_history.get(series_key) or []
    closes = [float(b["c"]) for b in bars if b.get("c") is not None]
    if len(closes) < lookback_bars + 1:
        return None
    base = closes[-(lookback_bars + 1)]
    last = closes[-1]
    if base <= 0:
        return None
    return round(((last - base) / base) * 100.0, 2)


def evaluate_us_risk_gate(
    quotes: dict[str, dict[str, Any]],
    dual_market: dict[str, Any] | None,
    rules: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate overnight US / global macro risk gate affecting A-share risk appetite."""
    cfg = rules.get("us_risk_gate") or {}
    spx_chg, spx_px, _ = _quote_chg(quotes, "SPX", "US_SPY")
    ndx_chg, ndx_px, _ = _quote_chg(quotes, "NDX", "US_QQQ")
    vix_chg, vix_px, _ = _quote_chg(quotes, "VIX")
    us10y_chg, us10y_px, _ = _quote_chg(quotes, "US10Y")
    dxy_chg, dxy_px, _ = _quote_chg(quotes, "DXY")
    brent_chg, brent_px, _ = _quote_chg(quotes, "BRENT", "WTI")
    xau_chg, xau_px, _ = _quote_chg(quotes, "XAU")

    us_macro = (dual_market or {}).get("us_macro") or {}
    gl_macro = (dual_market or {}).get("global_macro") or {}
    us_macro_idx = float(us_macro.get("sentiment_index") or 0.0)
    gl_macro_idx = float(gl_macro.get("sentiment_index") or 0.0)

    # Composite risk-on / risk-off score (-100..+100)
    score_parts: list[tuple[float, float]] = []
    if spx_chg is not None:
        score_parts.append((_clamp(spx_chg * 26.0), 0.30))
    if ndx_chg is not None:
        score_parts.append((_clamp(ndx_chg * 22.0), 0.28))
    if vix_chg is not None:
        score_parts.append((_clamp(-vix_chg * 5.0), 0.14))
    if us10y_chg is not None:
        score_parts.append((_clamp(-us10y_chg * 14.0), 0.08))
    if us_macro_idx != 0.0 or gl_macro_idx != 0.0:
        score_parts.append((_clamp(0.6 * us_macro_idx + 0.4 * gl_macro_idx), 0.20))

    if score_parts:
        w_sum = sum(w for _, w in score_parts)
        risk_score = round(sum(s * w for s, w in score_parts) / max(0.01, w_sum), 1)
    else:
        risk_score = 0.0

    spx_caut = float(cfg.get("spx_caution_pct", -1.2))
    spx_off = float(cfg.get("spx_risk_off_pct", -2.2))
    ndx_caut = float(cfg.get("ndx_caution_pct", -1.6))
    ndx_off = float(cfg.get("ndx_risk_off_pct", -2.8))
    vix_caut = float(cfg.get("vix_caution_level", 22.0))
    vix_off = float(cfg.get("vix_risk_off_level", 26.0))
    vix_spike = float(cfg.get("vix_spike_pct", 8.0))
    us_caut = float(cfg.get("us_macro_caution_idx", -28.0))
    us_off = float(cfg.get("us_macro_risk_off_idx", -48.0))

    is_risk_off = (
        (spx_chg is not None and spx_chg <= spx_off)
        or (ndx_chg is not None and ndx_chg <= ndx_off)
        or (vix_px is not None and vix_px >= vix_off and (vix_chg or 0.0) >= 6.0)
        or (risk_score <= -38.0 and us_macro_idx <= us_off)
    )
    is_caution = (
        (spx_chg is not None and spx_chg <= spx_caut)
        or (ndx_chg is not None and ndx_chg <= ndx_caut)
        or (vix_px is not None and vix_px >= vix_caut and (vix_chg or 0.0) >= vix_spike)
        or (vix_chg is not None and vix_chg >= vix_spike * 1.4)
        or (risk_score <= -20.0)
        or (us_macro_idx <= us_caut and (spx_chg or 0.0) < 0.0)
    )
    is_tailwind = (
        not is_risk_off
        and not is_caution
        and (
            risk_score >= 16.0
            or ((spx_chg or 0.0) >= 0.45 and (ndx_chg or 0.0) >= 0.70)
        )
    )

    if is_risk_off:
        level, icon, label, tone = "risk_off", "🔴", "海外风险警报（美股大跌外溢）", "bear"
        off_pen = float(cfg.get("risk_off_offensive_penalty", 24.0))
        def_lift = float(cfg.get("risk_off_defensive_lift", 16.0))
        advice = "美股/波动率发出明显避险信号，A股进攻板块易受低开或外资流出拖累，短线切忌盲目追高，优先切换红利银行/黄金防御或控仓观望。"
    elif is_caution:
        level, icon, label, tone = "caution", "⚠️", "海外承压（防A股低开/高开回落）", "warn"
        off_pen = float(cfg.get("caution_offensive_penalty", 12.0))
        def_lift = float(cfg.get("caution_defensive_lift", 8.0))
        advice = "美股或宏观利率偏逆风，对 A 股高弹性科技/成长形成压制，优先盯有强国内政策/供需催化的低位板块，或搭配红利底仓。"
    elif is_tailwind:
        level, icon, label, tone = "tailwind", "🟢", "海外顺风（外盘配合进攻）", "bull"
        off_pen = 0.0
        def_lift = 0.0
        advice = "隔夜美股风险偏好向好，对 A 股科技/成长板块形成顺风助攻，可重点围绕国内强催化与低位超额启动主线展开。"
    else:
        level, icon, label, tone = "neutral", "⛅", "海外分化（以A股内生催化为主）", "info"
        off_pen = 0.0
        def_lift = 0.0
        advice = "海外股债商信号偏中性分化，无系统性外盘拖累，聚焦 A 股自身宏观政策、景气供需与低位轮动主线。"

    anchors: list[dict[str, Any]] = []
    for k, lbl in (
        ("NDX", "纳斯达克"),
        ("SPX", "标普500"),
        ("US_SMH", "美股半导体"),
        ("VIX", "VIX恐慌"),
        ("US10Y", "10Y美债"),
        ("DXY", "美元指数"),
        ("BRENT", "布伦特原油"),
        ("XAU", "国际黄金"),
    ):
        q = quotes.get(k)
        if isinstance(q, dict) and q.get("price") is not None:
            anchors.append(
                {
                    "key": k,
                    "label": lbl,
                    "price": q.get("price"),
                    "change_pct": q.get("change_pct"),
                    "unit": str(q.get("unit") or ""),
                }
            )

    bits: list[str] = []
    if ndx_chg is not None:
        bits.append(f"纳指 {ndx_chg:+.2f}%")
    if spx_chg is not None:
        bits.append(f"标普 {spx_chg:+.2f}%")
    if vix_px is not None:
        vix_s = f"VIX {vix_px:.1f}"
        if vix_chg is not None:
            vix_s += f"({vix_chg:+.1f}%)"
        bits.append(vix_s)
    if us10y_chg is not None:
        bits.append(f"10Y美债 {us10y_chg:+.2f}%")
    if brent_chg is not None:
        bits.append(f"布油 {brent_chg:+.1f}%")
    if xau_chg is not None:
        bits.append(f"黄金 {xau_chg:+.1f}%")
    tape_line = " · ".join(bits[:5]) if bits else "海外行情快照加载中"

    return {
        "level": level,
        "icon": icon,
        "label": label,
        "tone": tone,
        "risk_score": risk_score,
        "us_macro_idx": round(us_macro_idx, 1),
        "global_macro_idx": round(gl_macro_idx, 1),
        "offensive_penalty": off_pen,
        "defensive_lift": def_lift,
        "tape_line": tape_line,
        "advice": advice,
        "anchors": anchors,
    }


def _collect_mapped_stocks(
    sw_sectors: list[str],
    chain_ids: list[str],
    quotes: dict[str, dict[str, Any]],
    chain_cfgs: list[dict[str, Any]] | None = None,
    max_stocks: int = 10,
) -> list[dict[str, Any]]:
    """Collect objective A-share supply-chain & chain-tracker leader mappings for downward drill-down."""
    sw_set = set(sw_sectors)
    chain_set = set(chain_ids)
    by_code: dict[str, dict[str, Any]] = {}

    def _add(code: str, name: str, role: str, source_tag: str, priority: int) -> None:
        c = code.strip().upper()
        if not c or not name.strip():
            return
        q = quotes.get(f"STK_{c}") or {}
        has_q = isinstance(q, dict) and q.get("price") is not None
        prev = by_code.get(c)
        if prev is None or priority > prev["_pri"]:
            by_code[c] = {
                "code": c,
                "name": name.strip(),
                "role": role.strip()[:36],
                "source": source_tag,
                "price": q.get("price") if has_q else None,
                "change_pct": q.get("change_pct") if has_q else None,
                "_pri": priority + (2 if has_q else 0),
            }

    # 1. Supply-chain entity table (`rules/supply_chain_entities.toml`)
    try:
        sc_rules = load_supply_chain_registry()
        for ent in sc_rules.entities:
            if not (set(ent.sectors) & sw_set):
                continue
            role_short = ent.name.split("(")[0].strip()
            for raw_s in ent.a_share_stocks:
                parts = raw_s.strip().split(None, 1)
                if len(parts) == 2:
                    _add(parts[0], parts[1], f"{role_short}产业链", "供应链映射", 3)
    except Exception:
        pass

    # 2. Industry chain trackers (`rules/tracker_*.toml`)
    for cfg in chain_cfgs or []:
        cid = str(cfg.get("id", ""))
        cname = str(cfg.get("short_name") or cid)
        cid_match = cid in chain_set
        for node in cfg.get("nodes", []):
            node_sec = str(node.get("sw_sector", ""))
            if not (cid_match or (node_sec and node_sec in sw_set)):
                continue
            node_short = str(node.get("short_name") or node.get("name") or "")
            for comp in node.get("companies", []):
                if not isinstance(comp, dict):
                    continue
                if str(comp.get("market", "")).lower() != "cn":
                    continue
                code = str(comp.get("code", "")).strip()
                name = str(comp.get("name", "")).strip()
                if code and name and code.endswith((".SH", ".SZ", ".BJ")):
                    note = str(comp.get("note") or node_short)
                    _add(code, name, f"{cname}·{note}", "产业链图谱", 4 if cid_match else 2)

    ranked = sorted(
        by_code.values(),
        key=lambda x: (-x["_pri"], -(abs(float(x["change_pct"])) if x["change_pct"] is not None else -1.0), x["code"]),
    )[:max_stocks]
    for item in ranked:
        item.pop("_pri", None)
    return ranked


def _collect_l2_sector_stats(
    l2_records: list[L2ImpulseRecord] | None,
    sw_sectors: list[str],
) -> dict[str, Any]:
    """Compute strict PIT historical L2 excess return & hit-rate summary for a super-sector."""
    if not l2_records:
        return {
            "sample_count": 0,
            "t1_excess_hit_pct": None,
            "mean_excess_t1_pct": None,
            "mean_excess_t3_pct": None,
            "status_label": "样本积累中",
        }
    sw_set = set(sw_sectors)
    best_by_key: dict[tuple[str, str], L2ImpulseRecord] = {}
    for rec in l2_records:
        if rec.market != "A_share" or rec.sector not in sw_set:
            continue
        k = (rec.event_id, rec.target_symbol)
        prev = best_by_key.get(k)
        if prev is None or rec.dedup_rank() > prev.dedup_rank():
            best_by_key[k] = rec

    ex_t1: list[float] = []
    ex_t3: list[float] = []
    for rec in best_by_key.values():
        v1 = rec.excess_t1_close_pct if rec.excess_t1_close_pct is not None else rec.excess_t1_intraday_pct
        if v1 is None and rec.t1_close_pct is not None:
            v1 = rec.t1_close_pct
        if v1 is not None:
            ex_t1.append(float(v1))
        v3 = rec.excess_t3_pct if rec.excess_t3_pct is not None else rec.close_t3_pct
        if v3 is not None:
            ex_t3.append(float(v3))

    n = len(ex_t1)
    if n == 0:
        return {
            "sample_count": 0,
            "t1_excess_hit_pct": None,
            "mean_excess_t1_pct": None,
            "mean_excess_t3_pct": None,
            "status_label": "样本积累中",
        }
    pos_hits = sum(1 for v in ex_t1 if v > 0)
    return {
        "sample_count": n,
        "t1_excess_hit_pct": round(100.0 * pos_hits / n, 1),
        "mean_excess_t1_pct": round(sum(ex_t1) / n, 2),
        "mean_excess_t3_pct": round(sum(ex_t3) / len(ex_t3), 2) if ex_t3 else None,
        "status_label": f"PIT已验证 ({n}条)" if n >= 5 else f"样本积累中 ({n}条)",
    }


def _classify_pulse(score: float, *, crowded: bool, risk_off: bool, style: str, thr: dict[str, Any]) -> tuple[str, str, str]:
    strong = float(thr.get("pulse_strong", 28.0))
    watch = float(thr.get("pulse_watch", 12.0))
    avoid = float(thr.get("pulse_avoid", -14.0))
    if score >= strong:
        if crowded:
            return "watch", "🟡 强催化但防追高", "warn"
        return "strong", "🟢 强脉冲关注", "bull"
    if score >= watch:
        if crowded:
            return "watch", "⚠️ 偏强但防兑现", "warn"
        return "watch", "🟡 轻仓试探", "warn"
    if score <= avoid:
        return "avoid", "🔴 短线避雷", "bear"
    if risk_off and style == "defensive" and score >= 4.0:
        return "defense", "🛡️ 避险防御", "info"
    return "neutral", "⚪ 观望等待", "info"


def _classify_swing(
    score: float,
    *,
    pos_60d: float | None,
    risk_off: bool,
    style: str,
    thr: dict[str, Any],
) -> tuple[str, str, str]:
    primary = float(thr.get("swing_primary", 26.0))
    watch = float(thr.get("swing_watch", 10.0))
    avoid = float(thr.get("swing_avoid", -14.0))
    if score >= primary:
        return "primary", "🏆 优先轮动主线", "bull"
    if score >= watch:
        if pos_60d is not None and pos_60d <= 40.0:
            return "watch", "📈 低位潜伏关注", "bull"
        return "watch", "📈 波段趋势关注", "warn"
    if score <= avoid:
        return "avoid", "⛔ 宏观逆风回避", "bear"
    if risk_off and style == "defensive":
        return "defense", "🛡️ 避险红利底仓", "info"
    return "neutral", "⚖️ 震荡观望", "info"


def build_macro_sector_signals(
    *,
    dual_market: dict[str, Any],
    quotes: dict[str, dict[str, Any]],
    price_history: dict[str, list[dict[str, Any]]] | None = None,
    heat_baselines: dict[str, Any] | None = None,
    l2_records: list[L2ImpulseRecord] | None = None,
    chain_cfgs: list[dict[str, Any]] | None = None,
    sector_map: SectorMap | None = None,
    rules_path: Path | None = None,
    date_str: str = "",
) -> dict[str, Any]:
    """Compute top-down A-share macro super-sector dual-horizon signals (1~3d pulse + 3~10d swing)."""
    rules = load_macro_rotation_rules(rules_path)
    smap = sector_map or SectorMap.load()
    ph = price_history or {}
    pw = rules.get("pulse_weights") or {}
    sw_w = rules.get("swing_weights") or {}
    thr = rules.get("thresholds") or {}

    us_gate = evaluate_us_risk_gate(quotes, dual_market, rules)
    risk_off = us_gate["level"] in ("risk_off", "caution")

    # Flatten CN SW sectors & US sectors from dual_market
    cn_by_sec: dict[str, dict[str, Any]] = {}
    for g in (dual_market.get("cn_market") or {}).get("groups") or []:
        for s in g.get("sectors") or []:
            sec_nm = str(s.get("sector") or "")
            if sec_nm:
                cn_by_sec[sec_nm] = s

    us_by_id: dict[str, dict[str, Any]] = {}
    for s in (dual_market.get("us_market") or {}).get("sectors") or []:
        sid = str(s.get("id") or "")
        if sid:
            us_by_id[sid] = s

    cn_base_map = (heat_baselines or {}).get("cn") or {}
    csi_5d = _compute_trailing_ret_pct(ph, "CSI300", 5)
    csi_20d = _compute_trailing_ret_pct(ph, "CSI300", 20)

    chain_meta_by_id: dict[str, dict[str, str]] = {}
    for cfg in chain_cfgs or []:
        cid = str(cfg.get("id") or "")
        if cid:
            chain_meta_by_id[cid] = {
                "id": cid,
                "icon": str(cfg.get("icon") or "🧬"),
                "short_name": str(cfg.get("short_name") or cid),
            }

    super_rows: list[dict[str, Any]] = []
    for spec in rules.get("super_sectors") or []:
        sid = str(spec["id"])
        sw_list = [str(x) for x in spec.get("sw_sectors") or []]
        style = str(spec.get("style") or "offensive")
        pri_etf = str(spec.get("primary_etf") or "")
        pri_etf_name = str(spec.get("primary_etf_name") or "")
        chain_ids = [str(x) for x in spec.get("chain_ids") or []]

        # 1. Aggregate constituent SW sectors (activity-weighted so live catalysts don't get washed out)
        sub_sectors: list[dict[str, Any]] = []
        cat_num = 0.0
        cat_den = 0.0
        fresh_bull = 0.0
        fresh_bear = 0.0
        sustained_bull = 0.0
        sustained_bear = 0.0
        chg1_vals: list[float] = []
        chg5_vals: list[float] = []
        max_burst = 0.0
        burst_sec = ""
        burst_lbl = ""
        all_events: list[dict[str, Any]] = []
        seen_eids: set[str] = set()

        for sec_nm in sw_list:
            srow = cn_by_sec.get(sec_nm) or {}
            s_idx = float(srow.get("sentiment_index") or 0.0)
            s_bull = float(srow.get("bull_score") or 0.0)
            s_bear = float(srow.get("bear_score") or 0.0)
            tot = int(srow.get("total_count") or 0)
            c1 = srow.get("etf_change_1d_pct")
            c5 = srow.get("etf_change_5d_pct")
            if c1 is not None:
                chg1_vals.append(float(c1))
            if c5 is not None:
                chg5_vals.append(float(c5))

            act_w = math.sqrt(s_bull + s_bear + 4.0) if (s_bull + s_bear) > 0 else 0.4
            cat_num += s_idx * act_w
            cat_den += act_w

            b_info = cn_base_map.get(sec_nm) or {}
            b_ratio = float(b_info.get("ratio") or 0.0)
            b_st = str(b_info.get("status") or "normal")
            if b_st in ("surge", "burst") and b_ratio > max_burst:
                max_burst = b_ratio
                burst_sec = sec_nm
                burst_lbl = str(b_info.get("label") or "⚡ 热度异动")

            target_d = date_str or now_utc8_iso()[:10]
            for ev in srow.get("events") or []:
                eid = str(ev.get("event_id") or "")
                if eid and eid in seen_eids:
                    continue
                if eid:
                    seen_eids.add(eid)
                bd = float(ev.get("bull_delta") or 0.0)
                sd = float(ev.get("bear_delta") or 0.0)
                sess = int(ev.get("sessions_elapsed") or 0)
                cap_s = str(ev.get("captured_at") or "")
                is_fresh = sess == 0 or (
                    bool(target_d) and is_fresh_for_trading_day(cap_s, target_d, market="A_share")
                )
                if is_fresh:
                    fresh_bull += bd
                    fresh_bear += sd
                et = str(ev.get("event_type") or "")
                conf = str(ev.get("confirmation_level") or "")
                if et in ("policy_macro", "industry_supply", "earnings_surprise", "major_order", "risk_negative") and (
                    conf != "rumor_or_commentary" or (bd + sd) >= 12.0
                ):
                    sustained_bull += bd
                    sustained_bear += sd
                all_events.append(
                    {
                        **ev,
                        "sector": sec_nm,
                        "_is_fresh": is_fresh,
                    }
                )

            sec_def = smap.by_name.get(sec_nm)
            sub_sectors.append(
                {
                    "sector": sec_nm,
                    "etf_symbol": str(srow.get("etf_symbol") or (sec_def.etf_symbol if sec_def else "")),
                    "etf_name": str(srow.get("etf_name") or (sec_def.etf_name if sec_def else "")),
                    "chg_1d": c1,
                    "chg_5d": c5,
                    "idx": round(s_idx, 1),
                    "regime": str(srow.get("regime") or "中性观望"),
                    "align_lbl": str(srow.get("alignment_label") or ""),
                    "total": tot,
                    "burst": round(b_ratio, 2) if b_ratio > 0 else None,
                    "b_st": b_st,
                }
            )

        sub_sectors.sort(
            key=lambda x: (
                -(float(x["chg_1d"]) if x["chg_1d"] is not None else -99.0),
                -abs(float(x["idx"])),
            )
        )

        rolling_cat = round(cat_num / max(0.01, cat_den), 1) if cat_den > 0 else 0.0
        fresh_idx = (
            round(100.0 * math.tanh((fresh_bull - fresh_bear) / max(1.0, 28.0 + 0.55 * (fresh_bull + fresh_bear))), 1)
            if (fresh_bull + fresh_bear) > 0
            else 0.0
        )
        sustained_idx = (
            round(
                100.0
                * math.tanh((sustained_bull - sustained_bear) / max(1.0, 42.0 + 0.60 * (sustained_bull + sustained_bear))),
                1,
            )
            if (sustained_bull + sustained_bear) > 0
            else rolling_cat
        )

        # Primary ETF 60d sparkline + excess vs CSI300 + range percentile
        spark_bars, spark_meta = build_sparkline_with_meta(ph, etf_symbol=pri_etf, max_points=60)
        pri_key = f"ETF_{pri_etf.upper()}" if pri_etf else ""
        pri_q = quotes.get(pri_key) or {}
        etf_1d = float(pri_q["change_pct"]) if pri_q.get("change_pct") is not None else (
            round(sum(chg1_vals) / len(chg1_vals), 2) if chg1_vals else None
        )
        avg_1d = round(sum(chg1_vals) / len(chg1_vals), 2) if chg1_vals else etf_1d
        etf_5d = _compute_trailing_ret_pct(ph, pri_key, 5)
        if etf_5d is None and chg5_vals:
            etf_5d = round(sum(chg5_vals) / len(chg5_vals), 2)
        etf_20d = _compute_trailing_ret_pct(ph, pri_key, 20)
        ex_5d = round(etf_5d - csi_5d, 2) if (etf_5d is not None and csi_5d is not None) else None
        ex_20d = round(etf_20d - csi_20d, 2) if (etf_20d is not None and csi_20d is not None) else None
        ex_60d = spark_meta.get("excess_pct")
        pos_60d = spark_meta.get("pos_pct")
        pos_label = str(spark_meta.get("pos_label") or "")

        # 2. US / Overseas spillover score (-100..+100)
        us_parts: list[tuple[float, float]] = []
        us_quote_notes: list[str] = []
        for q_spec in spec.get("us_spillover_quotes") or []:
            qk = str(q_spec.get("key") or "")
            qsign = float(q_spec.get("sign", 1.0))
            qw = float(q_spec.get("weight", 0.25))
            qscale = float(q_spec.get("scale", 20.0))
            qchg, _, _ = _quote_chg(quotes, qk)
            if qchg is not None:
                us_parts.append((_clamp(qchg * qsign * qscale), qw * 0.7))
                us_quote_notes.append(f"{qk} {qchg:+.1f}%")
        for us_sid in spec.get("us_sector_ids") or []:
            us_sec = us_by_id.get(str(us_sid))
            if us_sec:
                us_s_idx = float(us_sec.get("sentiment_index") or 0.0)
                if us_s_idx != 0.0:
                    us_parts.append((us_s_idx, 0.25))
                us_e1 = us_sec.get("etf_change_1d_pct")
                if us_e1 is not None:
                    us_parts.append((_clamp(float(us_e1) * 20.0), 0.25))
        if us_parts:
            us_spillover = round(sum(s * w for s, w in us_parts) / max(0.01, sum(w for _, w in us_parts)), 1)
        else:
            us_spillover = 0.0

        # 3. Short-term Event Pulse (1~3 trading days)
        pulse_cat = round(0.55 * fresh_idx + 0.45 * rolling_cat, 1) if (fresh_bull + fresh_bear) > 0 else rolling_cat
        tape_ref = avg_1d if avg_1d is not None else 0.0
        tape_res = round(_clamp(tape_ref * 24.0), 1)
        # Signed burst bonus: amplifies the direction of today's catalyst or tape move when a quiet sector wakes up
        burst_dir = 1.0 if (pulse_cat > 4.0 or (abs(pulse_cat) <= 4.0 and tape_ref > 0.3)) else (
            -1.0 if (pulse_cat < -4.0 or (abs(pulse_cat) <= 4.0 and tape_ref < -0.3)) else 0.0
        )
        burst_score = round(burst_dir * min(100.0, max(0.0, (max_burst - 1.3) * 45.0)), 1) if max_burst >= 1.8 else 0.0

        crowd_thr = float(pw.get("crowding_start_5d_pct", 5.5))
        crowd_max = float(pw.get("crowding_max_penalty", 22.0))
        crowding_pen = 0.0
        crowded = False
        if etf_5d is not None and etf_5d >= crowd_thr:
            crowding_pen = round(min(crowd_max, (etf_5d - crowd_thr) * 3.5 + 6.0), 1)
            crowded = True
        elif ex_5d is not None and ex_5d >= crowd_thr - 1.0:
            crowding_pen = round(min(crowd_max * 0.8, (ex_5d - (crowd_thr - 1.0)) * 3.0 + 4.0), 1)
            crowded = True

        us_gate_adj = 0.0
        if style == "offensive":
            us_gate_adj = -float(us_gate["offensive_penalty"])
        elif style == "defensive":
            us_gate_adj = float(us_gate["defensive_lift"])

        raw_pulse = (
            float(pw.get("catalyst", 0.44)) * pulse_cat
            + float(pw.get("us_spillover", 0.22)) * us_spillover
            + float(pw.get("tape_resonance", 0.18)) * tape_res
            + float(pw.get("burst", 0.16)) * burst_score
            - crowding_pen
            + us_gate_adj
        )
        pulse_score = round(_clamp(raw_pulse), 1)
        pulse_tier, pulse_label, pulse_tone = _classify_pulse(
            pulse_score,
            crowded=crowded,
            risk_off=risk_off,
            style=style,
            thr=thr,
        )

        # 4. Swing Macro Rotation (3~10 trading days)
        swing_cat = round(0.65 * sustained_idx + 0.35 * rolling_cat, 1)
        # 60-day range position odds: low range + non-bearish catalyst = high odds; crowded top >=78% = negative drag
        if pos_60d is not None:
            if pos_60d <= 30.0:
                pos_odds = round((35.0 - pos_60d) * 1.9, 1) if swing_cat >= -10.0 else round((30.0 - pos_60d) * 0.4, 1)
            elif pos_60d >= 78.0:
                pos_odds = round(-min(65.0, (pos_60d - 70.0) * 2.1), 1)
            else:
                pos_odds = round((50.0 - pos_60d) * 0.55, 1)
        else:
            pos_odds = 0.0

        # Relative momentum inflection vs CSI300
        rel_mom = 0.0
        if ex_5d is not None:
            # Best rotation setup: positive 5d excess emerging from low/mid 60d range!
            low_boost = 1.35 if (pos_60d is not None and pos_60d <= 55.0 and ex_5d > 0) else 1.0
            rel_mom += _clamp(ex_5d * 10.0 * low_boost, -65.0, 65.0)
        if ex_20d is not None:
            rel_mom = round(_clamp(0.65 * rel_mom + 0.35 * _clamp(ex_20d * 4.5, -50.0, 50.0)), 1)
        else:
            rel_mom = round(_clamp(rel_mom), 1)

        us_swing_trend = round(_clamp(0.65 * us_spillover + 0.35 * float(us_gate["risk_score"]) * (
            1.0 if style == "offensive" else (-0.4 if style == "defensive" else 0.4)
        )), 1)

        raw_swing = (
            float(sw_w.get("catalyst", 0.38)) * swing_cat
            + float(sw_w.get("position_odds", 0.24)) * pos_odds
            + float(sw_w.get("us_macro_trend", 0.20)) * us_swing_trend
            + float(sw_w.get("relative_momentum", 0.18)) * rel_mom
            + (0.5 * us_gate_adj)
        )
        swing_score = round(_clamp(raw_swing), 1)
        swing_tier, swing_label, swing_tone = _classify_swing(
            swing_score,
            pos_60d=pos_60d,
            risk_off=risk_off,
            style=style,
            thr=thr,
        )

        # 5. Plain-Chinese transparent attribution bullets (zero black box!)
        reasons: list[str] = []
        if pulse_cat >= 14.0:
            reasons.append(f"催化偏暖：大板块综合催化 {pulse_cat:+.1f}（今日新鲜净分 {fresh_idx:+.1f}）")
        elif pulse_cat <= -14.0:
            reasons.append(f"催化承压：大板块综合催化 {pulse_cat:+.1f}，空头消息占优")
        else:
            reasons.append(f"催化中性分化：大板块消息温度 {pulse_cat:+.1f}")

        if max_burst >= 1.8 and burst_sec:
            reasons.append(f"冷门异动：{burst_sec}今日热度较过去均值放大 {max_burst:.1f}×（{burst_lbl}）")

        if pos_60d is not None:
            ex_txt = f"，近60日相对沪深300 {ex_60d:+.1f}%" if isinstance(ex_60d, (int, float)) else ""
            reasons.append(f"位置赔率：主ETF处于近60日 {pos_60d:.0f}% {pos_label}{ex_txt}")

        if us_quote_notes:
            dir_word = "偏顺风" if us_spillover >= 12.0 else ("偏逆风" if us_spillover <= -12.0 else "中性")
            reasons.append(f"海外映射{dir_word}（{' · '.join(us_quote_notes[:3])}）")

        if crowded and etf_5d is not None:
            reasons.append(f"⚠️ 防透支提醒：近5日已涨 {etf_5d:+.1f}%，短线警惕利好高开兑现")
        elif us_gate_adj < 0:
            reasons.append(f"⚠️ 美股风险闸门压制：外盘承压扣减进攻分 {abs(us_gate_adj):.0f} 分")
        elif us_gate_adj > 0:
            reasons.append(f"🛡️ 海外避险加权：外盘承压时防御底仓获 +{us_gate_adj:.0f} 分切换加权")

        # Sort top catalysts: overnight/today fresh catalysts prioritized, then highest A-share-relevant impact
        all_events.sort(
            key=lambda e: (
                0 if e.get("_is_fresh") else 1,
                -_mr_ev_rank(e),
                str(e.get("captured_at") or ""),
            )
        )
        top_events = [
            {
                "event_id": str(e.get("event_id") or ""),
                "summary": str(e.get("summary") or e.get("title") or "")[:96],
                "url": str(e.get("url") or "#"),
                "polarity": str(e.get("fact_polarity") or "neutral"),
                "sector": str(e.get("sector") or ""),
                "captured_at": str(e.get("captured_at") or ""),
                "fresh": bool(e.get("_is_fresh")),
                "impact": round(float(e.get("bull_delta") or 0.0) + float(e.get("bear_delta") or 0.0), 1),
                "magnitude_tier": str(e.get("magnitude_tier") or "normal"),
                "source_count": int(e.get("source_count") or 1),
            }
            for e in all_events[:6]
        ]

        # Pick best SW sector key in DATA.sparks matching primary_etf (fallback to first SW sector)
        spark_sector_key = sw_list[0] if sw_list else ""
        for sec_nm in sw_list:
            sd = smap.by_name.get(sec_nm)
            if sd and sd.etf_symbol == pri_etf:
                spark_sector_key = sec_nm
                break

        l2_stats = _collect_l2_sector_stats(l2_records, sw_list)
        mapped_stocks = _collect_mapped_stocks(sw_list, chain_ids, quotes, chain_cfgs=chain_cfgs, max_stocks=10)
        chains = [chain_meta_by_id[cid] for cid in chain_ids if cid in chain_meta_by_id]

        super_rows.append(
            {
                "id": sid,
                "icon": str(spec.get("icon") or "🧭"),
                "name": str(spec.get("name") or sid),
                "plain": str(spec.get("plain") or ""),
                "style": style,
                "macro_drivers": str(spec.get("macro_drivers") or ""),
                "primary_etf": pri_etf,
                "primary_etf_name": pri_etf_name,
                "spark_key": spark_sector_key,
                "has_spark": len(spark_bars) >= 2,
                "etf_1d": etf_1d,
                "avg_1d": avg_1d,
                "etf_5d": etf_5d,
                "ex_5d": ex_5d,
                "ex_20d": ex_20d,
                "ex_60d": ex_60d,
                "pos_60d": pos_60d,
                "pos_label": pos_label,
                "cat_mood": rolling_cat,
                "fresh_mood": fresh_idx,
                "us_spillover": us_spillover,
                "max_burst": round(max_burst, 2) if max_burst >= 1.8 else None,
                "burst_sector": burst_sec,
                "burst_label": burst_lbl,
                "crowded": crowded,
                "pulse_score": pulse_score,
                "pulse_tier": pulse_tier,
                "pulse_label": pulse_label,
                "pulse_tone": pulse_tone,
                "pulse_factors": {
                    "catalyst": pulse_cat,
                    "us_spillover": us_spillover,
                    "tape_resonance": tape_res,
                    "burst": burst_score,
                    "crowding_penalty": crowding_pen,
                    "us_gate_adj": us_gate_adj,
                },
                "swing_score": swing_score,
                "swing_tier": swing_tier,
                "swing_label": swing_label,
                "swing_tone": swing_tone,
                "swing_factors": {
                    "catalyst": swing_cat,
                    "position_odds": pos_odds,
                    "us_macro_trend": us_swing_trend,
                    "relative_momentum": rel_mom,
                },
                "combined_score": round(0.50 * pulse_score + 0.50 * swing_score, 1),
                "reasons": reasons,
                "sub_sectors": sub_sectors,
                "top_events": top_events,
                "mapped_stocks": mapped_stocks,
                "chains": chains,
                "l2_stats": l2_stats,
            }
        )

    super_rows.sort(key=lambda r: (-float(r["combined_score"]), -float(r["swing_score"]), r["id"]))

    top_pulse = [
        {"id": r["id"], "icon": r["icon"], "name": r["name"], "score": r["pulse_score"], "label": r["pulse_label"]}
        for r in sorted(super_rows, key=lambda x: -float(x["pulse_score"]))
        if float(r["pulse_score"]) >= float(thr.get("pulse_watch", 12.0))
    ][:3]
    top_swing = [
        {"id": r["id"], "icon": r["icon"], "name": r["name"], "score": r["swing_score"], "label": r["swing_label"]}
        for r in sorted(super_rows, key=lambda x: -float(x["swing_score"]))
        if float(r["swing_score"]) >= float(thr.get("swing_watch", 10.0))
    ][:3]
    top_avoid = [
        {
            "id": r["id"],
            "icon": r["icon"],
            "name": r["name"],
            "score": min(float(r["pulse_score"]), float(r["swing_score"])),
            "label": r["pulse_label"] if float(r["pulse_score"]) <= float(r["swing_score"]) else r["swing_label"],
        }
        for r in sorted(super_rows, key=lambda x: min(float(x["pulse_score"]), float(x["swing_score"])))
        if min(float(r["pulse_score"]), float(r["swing_score"])) <= float(thr.get("pulse_avoid", -14.0))
    ][:2]

    return {
        "schema_version": "macro-signals-v1",
        "rules_version": str(rules.get("version") or "macro-rotation-v1"),
        "date": date_str or now_utc8_iso()[:10],
        "generated_at": now_utc8_iso(),
        "us_risk_gate": us_gate,
        "top_pulse_focus": top_pulse,
        "top_swing_focus": top_swing,
        "top_avoid": top_avoid,
        "super_sectors": super_rows,
    }


def render_macro_signals_markdown(report: dict[str, Any], sector_filter: str = "") -> str:
    """Render concise Markdown summary of A-share Macro Super-Sector signals for CLI & MCP."""
    gate = report.get("us_risk_gate") or {}
    rows = list(report.get("super_sectors") or [])
    if sector_filter:
        q = sector_filter.strip().lower()
        rows = [
            r
            for r in rows
            if q in str(r.get("id", "")).lower()
            or q in str(r.get("name", "")).lower()
            or any(q in str(s.get("sector", "")).lower() for s in (r.get("sub_sectors") or []))
        ]

    lines = [
        f"# 🧭 A股宏观大板块双周期轮动信号（{report.get('date', '')} · `{report.get('rules_version', '')}`）",
        "",
        f"> **海外风险总闸门**：{gate.get('icon', '⛅')} **{gate.get('label', '')}**（外盘评分 `{gate.get('risk_score', 0):+.1f}` · {gate.get('tape_line', '')}）",
        f"> {gate.get('advice', '')}",
        "",
        "| 宏观大板块 | 主ETF | 今日% | 5日% | 60日位置 | ⚡短线脉冲(1~3日) | 🧭波段轮动(3~10日) | 美股映射 | L2历史验证 |",
        "|---|---|---:|---:|---:|---|---|---:|---|",
    ]
    for r in rows:
        c1 = f"{r['etf_1d']:+.2f}%" if r.get("etf_1d") is not None else "-"
        c5 = f"{r['etf_5d']:+.2f}%" if r.get("etf_5d") is not None else "-"
        pos = f"{r['pos_60d']:.0f}%({r.get('pos_label', '')})" if r.get("pos_60d") is not None else "-"
        l2 = r.get("l2_stats") or {}
        l2_txt = (
            f"胜率{l2['t1_excess_hit_pct']}%({l2['sample_count']}条)"
            if l2.get("sample_count", 0) >= 5 and l2.get("t1_excess_hit_pct") is not None
            else str(l2.get("status_label") or "样本积累中")
        )
        lines.append(
            f"| {r['icon']} {r['name']} | `{r['primary_etf']}` {r['primary_etf_name']} | {c1} | {c5} | {pos} | "
            f"`{r['pulse_score']:+.1f}` {r['pulse_label']} | `{r['swing_score']:+.1f}` {r['swing_label']} | "
            f"`{r['us_spillover']:+.1f}` | {l2_txt} |"
        )
    lines.append("")

    if rows:
        focus_rows = rows if sector_filter else rows[:3]
        lines.append("## 归因拆解与向下穿透（大板块 → 细分行业 → 产业链龙头）")
        lines.append("")
        for r in focus_rows:
            lines.append(f"### {r['icon']} {r['name']}（短线 `{r['pulse_score']:+.1f}` / 波段 `{r['swing_score']:+.1f}`）")
            for reason in r.get("reasons") or []:
                lines.append(f"- {reason}")
            subs = [
                f"{s['sector']}({s['chg_1d']:+.1f}%)" if s.get("chg_1d") is not None else s["sector"]
                for s in (r.get("sub_sectors") or [])[:5]
            ]
            if subs:
                lines.append(f"- **细分申万行业**：{' · '.join(subs)}")
            stks = [
                f"{s['name']}(`{s['code']}`" + (f" {s['change_pct']:+.1f}%)" if s.get("change_pct") is not None else ")")
                for s in (r.get("mapped_stocks") or [])[:6]
            ]
            if stks:
                lines.append(f"- **产业链映射标的（非个股推荐）**：{' · '.join(stks)}")
            evs = r.get("top_events") or []
            if evs:
                lines.append(f"- **最新催化**：{evs[0]['summary']}")
            lines.append("")
    return "\n".join(lines)


def compute_macro_signals_from_store(
    store: Any,
    *,
    date_str: str | None = None,
    window: str = "rolling",
    sector_map: SectorMap | None = None,
    rules_path: Path | None = None,
    sentiment_rules_path: Path | None = None,
) -> dict[str, Any]:
    """End-to-end helper computing A-share Macro Super-Sector signals directly from a JsonlArchiveStore."""
    from datetime import date, timedelta

    from event_radar.dual_market import build_dual_market_summary
    from event_radar.impact import build_market_impact_report
    from event_radar.path_tracker import discover_tracker_rule_files, load_tracker_rules
    from event_radar.quotes import load_macro_quotes_snapshot, load_price_history_snapshot
    from event_radar.sentiment import (
        compute_market_sentiment,
        compute_sector_heat_baselines,
        load_sentiment_rules,
    )
    from event_radar.sessions import (
        build_session_window_spec,
        filter_pairs_for_window,
        recommended_lookback_calendar_days,
    )

    smap = sector_map or SectorMap.load()
    sent_rules = load_sentiment_rules(sentiment_rules_path)
    fresh_cfg = sent_rules.get("freshness") or {}
    ret_cfg = sent_rules.get("session_retention") or {}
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

    dates = store.list_dates("l0")
    target_date = date_str or (dates[-1] if dates else now_utc8_iso()[:10])
    try:
        td = date.fromisoformat(target_date[:10])
        earliest_win = (td - timedelta(days=lookback_days + 2)).isoformat()
        earliest_base = (td - timedelta(days=34)).isoformat()
    except ValueError:
        earliest_win = None
        earliest_base = None

    l0_base = list(store.iter_l0(date_from=earliest_base, date_to=target_date))
    l1_base = {f.event_id: f for f in store.iter_l1(date_from=earliest_base, date_to=target_date)}
    base_pairs = [(ev, l1_base.get(ev.event_id)) for ev in l0_base]
    recent_pairs = [
        (ev, f) for ev, f in base_pairs if not earliest_win or ev.date_shard() >= earliest_win
    ]

    spec = build_session_window_spec(
        date_str=target_date,
        window=window or "rolling",
        lookback_days=lookback_days,
    )
    win_pairs = filter_pairs_for_window(recent_pairs, spec)
    quotes = load_macro_quotes_snapshot(store)
    price_history = load_price_history_snapshot(store)
    snap = compute_market_sentiment(
        pairs=win_pairs,
        date_str=target_date,
        window=spec.window,
        rules_path=sentiment_rules_path,
        sector_map=smap,
        as_of_utc8=spec.as_of_utc8,
        apply_decay=spec.apply_decay,
        target_session_label=spec.target_session_label,
        price_history=price_history,
        quotes=quotes,
    )

    imp = build_market_impact_report(
        store=store,
        snapshot=snap,
        quotes=quotes,
        price_history=price_history,
        sector_map=smap,
        l0_events=[ev for ev, _ in recent_pairs],
        l1_facts=l1_base,
        max_shocks=4,
        max_cases=0,
    )
    etf_lookup: dict[str, dict[str, Any]] = {}
    for r in imp.get("sector_alignment", []):
        etf_lookup[str(r["sector"])] = {
            "symbol": r.get("etf_symbol", ""),
            "name": r.get("etf_name", ""),
            "is_proxy": bool(r.get("etf_is_proxy", False)),
            "price": r.get("etf_price"),
            "change_1d_pct": r.get("etf_change_1d_pct"),
            "change_5d_pct": r.get("etf_change_5d_pct"),
        }

    try:
        chain_cfgs = [load_tracker_rules(p) for p in discover_tracker_rule_files()]
    except Exception:
        chain_cfgs = []

    dm = build_dual_market_summary(
        pairs=win_pairs,
        cn_snapshot=snap,
        quotes=quotes,
        price_history=price_history,
        etf_lookup=etf_lookup,
        chain_cfgs=chain_cfgs,
        as_of_utc8=spec.as_of_utc8,
        apply_decay=spec.apply_decay,
        rules_path=sentiment_rules_path,
    )
    hb = compute_sector_heat_baselines(base_pairs, target_date=target_date, sector_map=smap)
    l2_all = list(store.iter_l2())
    return build_macro_sector_signals(
        dual_market=dm,
        quotes=quotes,
        price_history=price_history,
        heat_baselines=hb,
        l2_records=l2_all,
        chain_cfgs=chain_cfgs,
        sector_map=smap,
        rules_path=rules_path,
        date_str=target_date,
    )
