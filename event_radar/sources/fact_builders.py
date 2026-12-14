"""Shared, provider-independent fact builders with deterministic trigger thresholds.

Every provider (primary exchange crawler, Eastmoney datacenter, Tushare backfill …) normalizes
its rows into the keyword arguments below and calls the *same* builder. Because title, snippet,
``fact_kind`` and ``fact_key`` are rendered here, the same real-world fact always yields the same
canonical L0 URL no matter which provider saw it first, and the L0 store de-duplicates it.

Builders return ``None`` when a row does not cross its trigger threshold (noise suppression).
All thresholds are overridable per source in ``config/sources.toml`` (keys of ``DEFAULTS``).
"""

from __future__ import annotations

from typing import Any

from event_radar.config import normalize_ashare_code
from event_radar.sources.structured import (
    MARKET_WIDE_SECTOR,
    StructuredFact,
    fmt_cny,
    fmt_pct,
    fmt_shares,
    fmt_usd,
    to_float,
)

DEFAULTS: dict[str, dict[str, float]] = {
    "block_trade": {
        "min_amount_yuan": 5e7,
        "discount_pct": 8.0,
        "premium_pct": 3.0,
        "huge_amount_yuan": 5e8,
    },
    "holder_trade": {
        "increase_min_ratio_pct": 0.1,
        "increase_min_amount_yuan": 2e7,
        "decrease_min_ratio_pct": 0.5,
        "decrease_min_amount_yuan": 1e8,
    },
    "buyback": {"min_amount_yuan": 1e8},
    "unlock": {"min_ratio_pct": 5.0, "min_mv_yuan": 1e9, "lookahead_days": 30},
    "earnings_preannounce": {"min_abs_change_pct": 50.0, "surprise_pct": 10.0},
    "top_list": {"min_inst_net_yuan": 5e7},
    "survey": {"min_org_count": 30},
    "consensus_revision": {"min_change_pct": 5.0, "min_reports": 2},
    "margin_market": {"min_change_pct": 1.0, "min_change_yuan": 1e10},
    "etf_share_change": {"min_change_pct": 5.0, "min_amount_yuan": 2e8, "huge_amount_yuan": 2e9, "min_abs_shares": 1e8},
    "etf_flow_summary": {"min_abs_net_yuan": 5e9},
    "futures_move": {"min_abs_pct": 3.0},
    "futures_basis": {"deep_discount_pct": -0.8, "premium_pct": 0.35},
    "research_rating": {"min_brokers": 3},
    "treasury_auction": {"btc_dev_pct": 10.0, "indirect_dev_pp": 5.0},
    "insider_trade": {"min_buy_usd": 5e5, "min_sell_usd": 1e7},
    "earnings_surprise_us": {"surprise_pct": 5.0},
}


def merged(kind: str, th: dict[str, float] | None) -> dict[str, float]:
    out = dict(DEFAULTS.get(kind, {}))
    if th:
        out.update({k: float(v) for k, v in th.items() if k in out and v is not None})
    return out


def _label(name: str, code: str) -> str:
    code_n = normalize_ashare_code(code) if code else ""
    if name and code_n:
        return f"{name}({code_n})"
    return name or code_n


# ======================================================================================
# A-share company / capital actions
# ======================================================================================


def build_block_trade(
    source: str,
    code: str,
    name: str,
    trade_date: str,
    trades: list[dict[str, Any]],
    close_price: float | None = None,
    th: dict[str, float] | None = None,
) -> StructuredFact | None:
    """Aggregate one stock-day of block trades. ``trades``: [{price, volume, amount, buyer, seller}]."""
    t = merged("block_trade", th)
    total_amt = 0.0
    total_vol = 0.0
    inst_buy = 0
    inst_sell = 0
    for tr in trades:
        price = to_float(tr.get("price"))
        vol = to_float(tr.get("volume"))
        amt = to_float(tr.get("amount"))
        if amt is None and price is not None and vol is not None:
            amt = price * vol
        if vol is None and price and amt is not None:
            vol = amt / price
        if not amt or not vol:
            continue
        total_amt += amt
        total_vol += vol
        if "机构专用" in str(tr.get("buyer") or ""):
            inst_buy += 1
        if "机构专用" in str(tr.get("seller") or ""):
            inst_sell += 1
    if total_amt <= 0 or total_vol <= 0:
        return None
    vwap = total_amt / total_vol
    close = to_float(close_price)
    prem = (vwap / close - 1.0) * 100.0 if close else None

    big_discount = prem is not None and prem <= -t["discount_pct"]
    big_premium = prem is not None and prem >= t["premium_pct"]
    if total_amt < t["min_amount_yuan"]:
        return None
    if not (big_discount or big_premium or total_amt >= t["huge_amount_yuan"]):
        return None

    polarity = "negative" if big_discount else ("positive" if big_premium else "neutral")
    prem_txt = "" if prem is None else (f"，折价{abs(prem):.2f}%" if prem < 0 else f"，溢价{prem:.2f}%")
    label = _label(name, code)
    title = f"{label} {trade_date} 大宗交易成交{fmt_cny(total_amt)}{prem_txt}"
    inst_txt = ""
    if inst_buy or inst_sell:
        inst_txt = f"；机构专用席位买入{inst_buy}笔/卖出{inst_sell}笔"
    snippet = (
        f"{label}于{trade_date}发生{len(trades)}笔大宗交易，合计成交{fmt_cny(total_amt)}、{fmt_shares(total_vol)}，"
        f"成交均价{vwap:.2f}元" + (f"，当日收盘{close:.2f}元" if close else "") + f"{prem_txt}{inst_txt}。"
    )
    tags = ["大宗交易", "大宗折价" if big_discount else ("大宗溢价" if big_premium else "大额大宗")]
    if inst_buy:
        tags.append("机构买入")
    return StructuredFact(
        source=source,
        fact_kind="block_trade",
        fact_key=f"{normalize_ashare_code(code)}:{trade_date}",
        title=title,
        snippet=snippet,
        event_type="capital_action",
        published_at=f"{trade_date} 17:00:00",
        fact_polarity=polarity,
        is_unexpected=big_discount or big_premium,
        impact_scope="company",
        stock_codes=[code],
        tags=tags,
        entities=[name] if name else [],
        key_numbers=[fmt_cny(total_amt), f"均价{vwap:.2f}元"] + ([fmt_pct(prem)] if prem is not None else []),
        numbers={"amount_yuan": round(total_amt, 2), "vwap": round(vwap, 4), "premium_pct": None if prem is None else round(prem, 3)},
    )


def build_holder_trade(
    source: str,
    code: str,
    name: str,
    ann_date: str,
    holder_name: str,
    direction: str,
    change_shares: float | None = None,
    change_ratio_pct: float | None = None,
    avg_price: float | None = None,
    holder_type: str = "",
    is_plan: bool = False,
    th: dict[str, float] | None = None,
) -> StructuredFact | None:
    """Shareholder / executive increase or decrease (implemented or planned)."""
    t = merged("holder_trade", th)
    d = str(direction)
    is_inc = any(k in d for k in ("增持", "IN", "增加", "买入")) or d.upper() == "IN"
    is_dec = any(k in d for k in ("减持", "DE", "减少", "卖出")) or d.upper() == "DE"
    if not (is_inc or is_dec):
        return None
    shares = abs(to_float(change_shares) or 0.0) or None
    ratio = to_float(change_ratio_pct)
    ratio = abs(ratio) if ratio is not None else None
    price = to_float(avg_price)
    amount = shares * price if (shares and price) else None

    if is_inc:
        ok = (ratio is not None and ratio >= t["increase_min_ratio_pct"]) or (
            amount is not None and amount >= t["increase_min_amount_yuan"]
        )
    else:
        ok = (ratio is not None and ratio >= t["decrease_min_ratio_pct"]) or (
            amount is not None and amount >= t["decrease_min_amount_yuan"]
        )
    if not ok:
        return None

    verb = "增持" if is_inc else "减持"
    stage = "计划" if is_plan else ""
    label = _label(name, code)
    holder_disp = holder_name or "股东"
    ratio_txt = f"{ratio:.2f}%" if ratio is not None else "-"
    title = f"{label} {holder_disp}{stage}{verb}{fmt_shares(shares) if shares else ''}（占总股本{ratio_txt}）"
    snippet = (
        f"{ann_date}公告：{holder_type + ' ' if holder_type else ''}{holder_disp}{'拟' if is_plan else ''}{verb}"
        f"{label}{fmt_shares(shares) if shares else ''}，占总股本{ratio_txt}"
        + (f"，均价{price:.2f}元，约{fmt_cny(amount)}" if amount else "")
        + "。"
    )
    tags = ["股东增持" if is_inc else "股东减持"]
    if is_plan:
        tags.append(f"{verb}计划")
    if holder_type:
        tags.append(holder_type[:8])
    return StructuredFact(
        source=source,
        fact_kind="holder_trade",
        fact_key=f"{normalize_ashare_code(code)}:{ann_date}:{holder_disp[:24]}:{verb}{stage}:{ratio_txt}",
        title=title,
        snippet=snippet,
        event_type="capital_action",
        published_at=f"{ann_date} 20:00:00",
        fact_polarity="positive" if is_inc else "negative",
        is_unexpected=not is_plan,
        stock_codes=[code],
        tags=tags,
        entities=[e for e in (name, holder_name) if e],
        key_numbers=[x for x in (ratio_txt if ratio is not None else "", fmt_shares(shares) if shares else "", fmt_cny(amount) if amount else "") if x],
        numbers={"ratio_pct": ratio, "shares": shares, "amount_yuan": amount},
    )


def build_buyback(
    source: str,
    code: str,
    name: str,
    ann_date: str,
    stage: str,
    amount_max_yuan: float | None = None,
    amount_min_yuan: float | None = None,
    price_cap: float | None = None,
    executed_amount_yuan: float | None = None,
    th: dict[str, float] | None = None,
) -> StructuredFact | None:
    """Share repurchase plan / execution. Triggers on plan size or executed size."""
    t = merged("buyback", th)
    amax = to_float(amount_max_yuan)
    amin = to_float(amount_min_yuan)
    executed = to_float(executed_amount_yuan)
    size = max(x for x in (amax, amin, executed, 0.0) if x is not None)
    if size < t["min_amount_yuan"]:
        return None
    label = _label(name, code)
    stage_s = str(stage or "回购").strip()[:12]
    if amin and amax and amin != amax:
        range_txt = f"{fmt_cny(amin)}~{fmt_cny(amax)}"
    else:
        range_txt = fmt_cny(size)
    title = f"{label} 回购{stage_s}：{range_txt}" + (f"，回购价上限{price_cap:.2f}元" if to_float(price_cap) else "")
    snippet = f"{ann_date}公告：{label}股份回购（{stage_s}），金额{range_txt}" + (
        f"，已累计回购{fmt_cny(executed)}" if executed else ""
    ) + "。"
    return StructuredFact(
        source=source,
        fact_kind="buyback",
        fact_key=f"{normalize_ashare_code(code)}:{ann_date}:{stage_s}",
        title=title,
        snippet=snippet,
        event_type="capital_action",
        published_at=f"{ann_date} 20:00:00",
        fact_polarity="positive",
        is_unexpected=False,
        stock_codes=[code],
        tags=["股份回购", stage_s],
        entities=[name] if name else [],
        key_numbers=[range_txt],
        numbers={"amount_max_yuan": amax, "amount_min_yuan": amin, "executed_yuan": executed},
    )


def build_unlock(
    source: str,
    code: str,
    name: str,
    float_date: str,
    float_shares: float | None,
    float_ratio_pct: float | None,
    float_mv_yuan: float | None = None,
    holder_type: str = "",
    th: dict[str, float] | None = None,
) -> StructuredFact | None:
    """Forward-looking restricted-share unlock (one aggregated fact per stock + unlock date)."""
    t = merged("unlock", th)
    ratio = to_float(float_ratio_pct)
    mv = to_float(float_mv_yuan)
    if not ((ratio is not None and ratio >= t["min_ratio_pct"]) or (mv is not None and mv >= t["min_mv_yuan"])):
        return None
    label = _label(name, code)
    shares = to_float(float_shares)
    title = f"{label} 将于{float_date}解禁{fmt_shares(shares)}（占总股本{fmt_pct(ratio, signed=False)}）" + (
        f"，市值约{fmt_cny(mv)}" if mv else ""
    )
    snippet = (
        f"限售股解禁提示：{label}计划于{float_date}上市流通{fmt_shares(shares)}，占总股本{fmt_pct(ratio, signed=False)}"
        + (f"，按最新价测算约{fmt_cny(mv)}" if mv else "")
        + (f"，类型：{holder_type}" if holder_type else "")
        + "。"
    )
    return StructuredFact(
        source=source,
        fact_kind="unlock",
        fact_key=f"{normalize_ashare_code(code)}:{float_date}",
        title=title,
        snippet=snippet,
        event_type="capital_action",
        published_at=None,
        fact_polarity="negative",
        is_unexpected=False,
        stock_codes=[code],
        tags=["限售解禁", "解禁前瞻"],
        entities=[name] if name else [],
        key_numbers=[x for x in (fmt_shares(shares) if shares else "", fmt_pct(ratio, signed=False) if ratio is not None else "", fmt_cny(mv) if mv else "") if x],
        numbers={"float_date": float_date, "ratio_pct": ratio, "mv_yuan": mv},
    )


_NEG_PREANN = ("首亏", "续亏", "预减", "略减", "增亏", "预亏")
_POS_PREANN = ("预增", "扭亏", "略增", "续盈", "大幅上升")


def build_earnings_preannounce(
    source: str,
    code: str,
    name: str,
    ann_date: str,
    period: str,
    pre_type: str,
    change_min_pct: float | None = None,
    change_max_pct: float | None = None,
    np_min_yuan: float | None = None,
    np_max_yuan: float | None = None,
    consensus_np_yuan: float | None = None,
    is_express: bool = False,
    th: dict[str, float] | None = None,
) -> StructuredFact | None:
    """Earnings pre-announcement / express report; is_unexpected only when vs consensus."""
    t = merged("earnings_preannounce", th)
    cmin = to_float(change_min_pct)
    cmax = to_float(change_max_pct)
    mids = [x for x in (cmin, cmax) if x is not None]
    chg_mid = sum(mids) / len(mids) if mids else None
    npmin = to_float(np_min_yuan)
    npmax = to_float(np_max_yuan)
    np_vals = [x for x in (npmin, npmax) if x is not None]
    np_mid = sum(np_vals) / len(np_vals) if np_vals else None
    cons = to_float(consensus_np_yuan)
    surprise = None
    if cons and np_mid is not None and abs(cons) > 0:
        surprise = (np_mid - cons) / abs(cons) * 100.0

    ptype = str(pre_type or "").strip()
    is_neg = any(k in ptype for k in _NEG_PREANN) or (chg_mid is not None and chg_mid < 0)
    is_turn = any(k in ptype for k in ("扭亏", "首亏"))
    big_change = chg_mid is not None and abs(chg_mid) >= t["min_abs_change_pct"]
    big_surprise = surprise is not None and abs(surprise) >= t["surprise_pct"]
    if not (big_change or is_turn or big_surprise):
        return None

    label = _label(name, code)
    kind_txt = "业绩快报" if is_express else "业绩预告"
    rng = ""
    if cmin is not None and cmax is not None and cmin != cmax:
        rng = f"净利润同比{fmt_pct(cmin)}~{fmt_pct(cmax)}"
    elif chg_mid is not None:
        rng = f"净利润同比{fmt_pct(chg_mid)}"
    np_txt = ""
    if npmin is not None and npmax is not None and npmin != npmax:
        np_txt = f"，归母净利{fmt_cny(npmin)}~{fmt_cny(npmax)}"
    elif np_mid is not None:
        np_txt = f"，归母净利{fmt_cny(np_mid)}"
    sur_txt = ""
    if surprise is not None:
        sur_txt = f"，较一致预期{fmt_pct(surprise)}" + ("（超预期）" if surprise >= t["surprise_pct"] else ("（不及预期）" if surprise <= -t["surprise_pct"] else ""))
    title = f"{label} {period}{kind_txt}{('：' + ptype) if ptype else ''}，{rng}{np_txt}".rstrip("，")
    snippet = f"{ann_date}公告{period}{kind_txt}（{ptype or '-'}）：{rng}{np_txt}{sur_txt}。"
    tags = [kind_txt]
    if ptype:
        tags.append(ptype[:6])
    if surprise is not None:
        tags.append("超预期" if surprise > 0 else "不及预期")
    return StructuredFact(
        source=source,
        fact_kind="earnings_preannounce",
        fact_key=f"{normalize_ashare_code(code)}:{period}:{'express' if is_express else 'forecast'}",
        title=title,
        snippet=snippet,
        event_type="risk_negative" if is_neg else "earnings_surprise",
        published_at=f"{ann_date} 20:00:00",
        fact_polarity="negative" if is_neg else "positive",
        is_unexpected=bool(big_surprise),
        stock_codes=[code],
        tags=tags,
        entities=[name] if name else [],
        key_numbers=[x for x in (rng, np_txt.lstrip("，"), sur_txt.lstrip("，")) if x],
        numbers={"change_mid_pct": chg_mid, "np_mid_yuan": np_mid, "surprise_pct": surprise},
    )


def build_top_list_inst(
    source: str,
    code: str,
    name: str,
    trade_date: str,
    inst_buy_yuan: float | None,
    inst_sell_yuan: float | None,
    reason: str = "",
    pct_chg: float | None = None,
    th: dict[str, float] | None = None,
) -> StructuredFact | None:
    """Dragon-tiger list: institution-seat net buy/sell for a stock-day."""
    t = merged("top_list", th)
    buy = to_float(inst_buy_yuan) or 0.0
    sell = to_float(inst_sell_yuan) or 0.0
    net = buy - sell
    if abs(net) < t["min_inst_net_yuan"]:
        return None
    label = _label(name, code)
    side = "净买入" if net > 0 else "净卖出"
    title = f"{label} 龙虎榜机构专用席位{side}{fmt_cny(abs(net))}（{trade_date}）"
    snippet = (
        f"{trade_date}龙虎榜：{label}" + (f"当日涨跌{fmt_pct(to_float(pct_chg))}，" if to_float(pct_chg) is not None else "")
        + f"机构专用席位买入{fmt_cny(buy)}、卖出{fmt_cny(sell)}，{side}{fmt_cny(abs(net))}"
        + (f"；上榜原因：{reason[:40]}" if reason else "") + "。"
    )
    return StructuredFact(
        source=source,
        fact_kind="top_list_inst",
        fact_key=f"{normalize_ashare_code(code)}:{trade_date}",
        title=title,
        snippet=snippet,
        event_type="capital_action",
        published_at=f"{trade_date} 18:00:00",
        fact_polarity="positive" if net > 0 else "negative",
        is_unexpected=True,
        stock_codes=[code],
        tags=["龙虎榜", f"机构{side}"],
        entities=[name] if name else [],
        key_numbers=[f"机构{side}{fmt_cny(abs(net))}"],
        numbers={"inst_net_yuan": net},
    )


def build_survey(
    source: str,
    code: str,
    name: str,
    survey_date: str,
    org_count: int | float | None,
    th: dict[str, float] | None = None,
) -> StructuredFact | None:
    t = merged("survey", th)
    cnt = int(to_float(org_count) or 0)
    if cnt < t["min_org_count"]:
        return None
    label = _label(name, code)
    return StructuredFact(
        source=source,
        fact_kind="survey",
        fact_key=f"{normalize_ashare_code(code)}:{survey_date}",
        title=f"{label} {survey_date} 获{cnt}家机构集中调研",
        snippet=f"{label}于{survey_date}接待{cnt}家机构调研（投资者关系活动记录），机构关注度显著抬升。",
        event_type="expectation_shift",
        published_at=f"{survey_date} 20:00:00",
        fact_polarity="neutral",
        is_unexpected=False,
        stock_codes=[code],
        tags=["机构调研", "关注度抬升"],
        entities=[name] if name else [],
        key_numbers=[f"{cnt}家机构"],
        numbers={"org_count": cnt},
    )


def build_consensus_revision(
    source: str,
    code: str,
    name: str,
    as_of: str,
    period: str,
    metric: str,
    new_avg: float | None,
    old_avg: float | None,
    n_reports: int,
    th: dict[str, float] | None = None,
) -> StructuredFact | None:
    """Sell-side consensus (e.g. EPS / net profit) revision over a lookback window."""
    t = merged("consensus_revision", th)
    new_v = to_float(new_avg)
    old_v = to_float(old_avg)
    if new_v is None or not old_v or n_reports < t["min_reports"]:
        return None
    chg = (new_v - old_v) / abs(old_v) * 100.0
    if abs(chg) < t["min_change_pct"]:
        return None
    label = _label(name, code)
    word = "上修" if chg > 0 else "下修"
    return StructuredFact(
        source=source,
        fact_kind="consensus_revision",
        fact_key=f"{normalize_ashare_code(code)}:{period}:{metric}:{as_of}",
        title=f"{label} {period}{metric}一致预期{word}{fmt_pct(chg)}（{n_reports}份研报）",
        snippet=f"截至{as_of}，{n_reports}份卖方研报对{label}{period}{metric}的平均预测由{old_v:.4g}调整为{new_v:.4g}，{word}{fmt_pct(chg)}。",
        event_type="expectation_shift",
        published_at=f"{as_of} 20:00:00",
        fact_polarity="positive" if chg > 0 else "negative",
        is_unexpected=False,
        confirmation_level="media_reported",
        stock_codes=[code],
        tags=["一致预期", f"预期{word}"],
        entities=[name] if name else [],
        key_numbers=[fmt_pct(chg), f"{n_reports}份研报"],
        numbers={"change_pct": chg, "new": new_v, "old": old_v},
    )


# ======================================================================================
# Market-wide flows
# ======================================================================================


def build_margin_market(
    source: str,
    trade_date: str,
    balance_yuan: float | None,
    prev_balance_yuan: float | None,
    scope: str = "两市",
    th: dict[str, float] | None = None,
    always_emit_daily: bool = False,
    margin_ratio_pct: float | None = None,
) -> StructuredFact | None:
    """Financing balance (融资余额) daily change; ``scope`` e.g. 两市 / 沪市 / 深市."""
    t = merged("margin_market", th)
    bal = to_float(balance_yuan)
    prev = to_float(prev_balance_yuan)
    if not bal or not prev:
        return None
    delta = bal - prev
    pct = delta / prev * 100.0
    is_surge = abs(pct) >= t["min_change_pct"] or abs(delta) >= t["min_change_yuan"]
    if not is_surge and not always_emit_daily:
        return None
    word = "增加" if delta >= 0 else "减少"
    ratio_val = to_float(margin_ratio_pct)
    ratio_txt = f"，占流通市值{ratio_val:.2f}%" if ratio_val is not None else ""
    pol = ("positive" if delta > 0 else "negative") if is_surge else "neutral"
    return StructuredFact(
        source=source,
        fact_kind="margin_market",
        fact_key=f"{scope}:{trade_date}",
        title=f"{trade_date} {scope}融资余额{word}{fmt_cny(abs(delta))}（{fmt_pct(pct)}）至{fmt_cny(bal)}",
        snippet=f"{trade_date}{scope}融资余额{fmt_cny(bal)}{ratio_txt}，较前一交易日{word}{fmt_cny(abs(delta))}（{fmt_pct(pct)}），杠杆资金{'加仓' if delta > 0 else '撤离' if delta < 0 else '平稳'}。",
        event_type="fund_flow",
        origin_market="A_share",
        published_at=f"{trade_date} 21:00:00",
        fact_polarity=pol,
        is_unexpected=is_surge,
        impact_scope="macro",
        sectors=[MARKET_WIDE_SECTOR],
        tags=["两融", "杠杆资金", "融资加仓" if delta > 0 else "融资撤离"],
        key_numbers=[fmt_cny(bal), fmt_cny(delta), fmt_pct(pct)] + ([f"占比{ratio_val:.2f}%"] if ratio_val is not None else []),
        numbers={"balance_yuan": bal, "delta_yuan": delta, "pct": pct, "margin_ratio_pct": ratio_val},
    )


def build_etf_share_change(
    source: str,
    code: str,
    name: str,
    trade_date: str,
    shares_today: float | None,
    shares_prev: float | None,
    price: float | None = None,
    th: dict[str, float] | None = None,
) -> StructuredFact | None:
    """ETF creation/redemption detected from fund share change (份额 in shares/units)."""
    t = merged("etf_share_change", th)
    cur = to_float(shares_today)
    prev = to_float(shares_prev)
    if not cur or not prev:
        return None
    delta = cur - prev
    pct = delta / prev * 100.0
    px = to_float(price)
    amount = delta * px if px else None
    big = amount is not None and abs(amount) >= t["huge_amount_yuan"]
    big_shares = amount is None and abs(delta) >= t["min_abs_shares"] and abs(pct) >= 1.0
    if not (big or big_shares):
        if abs(pct) < t["min_change_pct"]:
            return None
        if amount is not None and abs(amount) < t["min_amount_yuan"]:
            return None
    word = "净申购" if delta > 0 else "净赎回"
    label = _label(name, code)
    amt_txt = f"，约{fmt_cny(abs(amount))}" if amount is not None else ""
    return StructuredFact(
        source=source,
        fact_kind="etf_share_change",
        fact_key=f"{normalize_ashare_code(code)}:{trade_date}",
        title=f"{label} {trade_date} 份额{word}{fmt_shares(abs(delta)).replace('股', '份')}（{fmt_pct(pct)}）{amt_txt}",
        snippet=f"{trade_date}{label}基金份额由{fmt_shares(prev).replace('股', '份')}变为{fmt_shares(cur).replace('股', '份')}，{word}{fmt_pct(pct)}{amt_txt}。",
        event_type="fund_flow",
        published_at=f"{trade_date} 20:00:00",
        fact_polarity="positive" if delta > 0 else "negative",
        is_unexpected=True,
        impact_scope="industry",
        stock_codes=[code],
        tags=["ETF申赎", f"ETF{word}"],
        entities=[name] if name else [],
        key_numbers=[x for x in (fmt_pct(pct), fmt_cny(amount) if amount is not None else fmt_shares(abs(delta)).replace("股", "份")) if x],
        numbers={"delta_shares": delta, "pct": pct, "amount_yuan": amount},
    )


def build_etf_flow_summary(
    source: str,
    trade_date: str,
    group_name: str,
    net_amount_yuan: float,
    top_items: list[tuple[str, float]],
    th: dict[str, float] | None = None,
) -> StructuredFact | None:
    """Daily aggregate creation/redemption for an ETF group (e.g. 宽基ETF)."""
    t = merged("etf_flow_summary", th)
    net = to_float(net_amount_yuan) or 0.0
    if abs(net) < t["min_abs_net_yuan"]:
        return None
    word = "净申购" if net > 0 else "净赎回"
    tops = "、".join(f"{n}{fmt_cny(v)}" for n, v in top_items[:4])
    return StructuredFact(
        source=source,
        fact_kind="etf_flow_summary",
        fact_key=f"{group_name}:{trade_date}",
        title=f"{trade_date} {group_name}合计{word}约{fmt_cny(abs(net))}",
        snippet=f"{trade_date}{group_name}按份额变动×价格估算合计{word}约{fmt_cny(abs(net))}；主要贡献：{tops or '-'}。",
        event_type="fund_flow",
        published_at=f"{trade_date} 20:00:00",
        fact_polarity="positive" if net > 0 else "negative",
        is_unexpected=True,
        impact_scope="macro",
        sectors=[MARKET_WIDE_SECTOR],
        tags=["ETF申赎", group_name[:8], f"ETF{word}"],
        key_numbers=[fmt_cny(net)],
        numbers={"net_yuan": net},
    )


def build_market_sentiment(
    source: str,
    trade_date: str,
    limit_up: int,
    limit_down: int,
    broken: int | None = None,
    max_streak: int | None = None,
) -> StructuredFact | None:
    """Daily limit-up/limit-down breadth summary (always emitted once per trading day)."""
    up = int(limit_up or 0)
    down = int(limit_down or 0)
    if up + down == 0:
        return None
    broken_rate = None
    if broken is not None and (up + int(broken)) > 0:
        broken_rate = int(broken) / (up + int(broken)) * 100.0
    polarity = "positive" if up >= 3 * max(down, 1) else ("negative" if down >= up else "mixed")
    extra = ""
    if broken_rate is not None:
        extra += f"，炸板率{broken_rate:.1f}%"
    if max_streak:
        extra += f"，最高{int(max_streak)}连板"
    return StructuredFact(
        source=source,
        fact_kind="market_sentiment",
        fact_key=trade_date,
        title=f"{trade_date} A股涨停{up}家/跌停{down}家{extra}",
        snippet=f"{trade_date}收盘：涨停{up}家、跌停{down}家{extra}（不含ST与新股口径以数据源为准）。",
        event_type="fund_flow",
        published_at=f"{trade_date} 15:30:00",
        fact_polarity=polarity,
        is_unexpected=False,
        impact_scope="macro",
        sectors=[MARKET_WIDE_SECTOR],
        tags=["市场情绪", "涨跌停"],
        key_numbers=[f"涨停{up}家", f"跌停{down}家"] + ([f"炸板率{broken_rate:.1f}%"] if broken_rate is not None else []),
        numbers={"limit_up": up, "limit_down": down, "broken_rate": broken_rate},
    )


def build_sector_flow(
    source: str,
    trade_date: str,
    top_in: list[tuple[str, float]],
    top_out: list[tuple[str, float]],
    sectors: list[str] | None = None,
) -> StructuredFact | None:
    """Daily industry net money-flow summary (top inflow/outflow industries)."""
    if not top_in and not top_out:
        return None
    ins = "、".join(f"{n}{fmt_cny(v)}" for n, v in top_in[:3])
    outs = "、".join(f"{n}{fmt_cny(abs(v))}" for n, v in top_out[:3])
    return StructuredFact(
        source=source,
        fact_kind="sector_flow",
        fact_key=trade_date,
        title=f"{trade_date} 行业资金：净流入前列 {ins or '-'}；净流出前列 {outs or '-'}",
        snippet=f"{trade_date}行业主力资金净流入居前：{ins or '-'}；净流出居前：{outs or '-'}。",
        event_type="fund_flow",
        published_at=f"{trade_date} 16:00:00",
        fact_polarity="mixed",
        is_unexpected=False,
        impact_scope="industry",
        confirmation_level="media_reported",
        sectors=list(sectors or []),
        tags=["行业资金流"],
        key_numbers=[f"{n}{fmt_cny(v)}" for n, v in (top_in[:2] + top_out[:2])],
    )


def build_northbound(
    source: str,
    trade_date: str,
    net_buy_yuan: float | None = None,
    turnover_yuan: float | None = None,
    turnover_share_pct: float | None = None,
) -> StructuredFact | None:
    """Northbound (沪深股通) daily summary: net buy if published, else turnover & market share."""
    net = to_float(net_buy_yuan)
    tov = to_float(turnover_yuan)
    share = to_float(turnover_share_pct)
    if net is None and tov is None:
        return None
    parts = []
    if net is not None:
        parts.append(f"净买入{fmt_cny(net)}" if net >= 0 else f"净卖出{fmt_cny(abs(net))}")
    if tov is not None:
        parts.append(f"成交{fmt_cny(tov)}")
    if share is not None:
        parts.append(f"占A股成交{share:.1f}%")
    body = "，".join(parts)
    return StructuredFact(
        source=source,
        fact_kind="northbound",
        fact_key=trade_date,
        title=f"{trade_date} 北向资金{body}",
        snippet=f"{trade_date}沪深股通（北向）{body}。",
        event_type="fund_flow",
        published_at=f"{trade_date} 16:30:00",
        fact_polarity="neutral" if net is None else ("positive" if net > 0 else "negative"),
        is_unexpected=False,
        impact_scope="macro",
        sectors=[MARKET_WIDE_SECTOR],
        tags=["北向资金", "外资"],
        key_numbers=parts,
        numbers={"net_yuan": net, "turnover_yuan": tov, "share_pct": share},
    )


def build_southbound(
    source: str,
    trade_date: str,
    net_buy_hkd: float | None = None,
    turnover_hkd: float | None = None,
) -> StructuredFact | None:
    """Southbound (港股通南向资金) daily summary: net buy & turnover in HKD."""
    net = to_float(net_buy_hkd)
    tov = to_float(turnover_hkd)
    if net is None and tov is None:
        return None

    def _fmt_hkd(val: float) -> str:
        sign = "-" if val < 0 else ""
        a = abs(val)
        if a >= 1e8:
            return f"{sign}{a / 1e8:.2f}亿港元"
        if a >= 1e4:
            return f"{sign}{a / 1e4:.0f}万港元"
        return f"{sign}{a:.0f}港元"

    parts: list[str] = []
    if net is not None:
        parts.append(f"净买入{_fmt_hkd(net)}" if net >= 0 else f"净卖出{_fmt_hkd(abs(net))}")
    if tov is not None:
        parts.append(f"成交{_fmt_hkd(tov)}")
    body = "，".join(parts)
    is_big = net is not None and abs(net) >= 1e10  # >= 100亿港元视为显著单日异动
    return StructuredFact(
        source=source,
        fact_kind="southbound",
        fact_key=trade_date,
        title=f"{trade_date} 南向资金（港股通）{body}",
        snippet=f"{trade_date}港股通（南向资金）{body}，反映内地资金布局港股科技与红利资产动向。",
        event_type="fund_flow",
        origin_market="A_share",
        published_at=f"{trade_date} 16:30:00",
        fact_polarity="neutral" if net is None else ("positive" if net > 0 else "negative"),
        is_unexpected=is_big,
        impact_scope="macro",
        sectors=[MARKET_WIDE_SECTOR],
        tags=["南向资金", "港股通", "港股科技"],
        key_numbers=parts,
        numbers={"net_hkd": net, "turnover_hkd": tov},
    )


# ======================================================================================
# Macro
# ======================================================================================


def build_macro_release(
    source: str,
    indicator_id: str,
    indicator_name: str,
    country: str,
    period: str,
    actual: float | None,
    unit: str = "",
    previous: float | None = None,
    consensus: float | None = None,
    surprise_threshold: float | None = None,
    release_time: str | None = None,
    sectors: list[str] | None = None,
    base_url: str = "",
    origin_market: str = "Global_macro",
) -> StructuredFact | None:
    """Scheduled macro data release with deterministic actual-vs-consensus surprise."""
    act = to_float(actual)
    if act is None:
        return None
    prev = to_float(previous)
    cons = to_float(consensus)
    surprise = act - cons if cons is not None else None
    thr = to_float(surprise_threshold)
    unexpected = bool(surprise is not None and thr is not None and abs(surprise) >= thr)

    def _f(v: float | None) -> str:
        if v is None:
            return "-"
        return f"{v:,.2f}".rstrip("0").rstrip(".") + unit

    parts = [f"公布{_f(act)}"]
    if cons is not None:
        parts.append(f"预期{_f(cons)}")
    if prev is not None:
        parts.append(f"前值{_f(prev)}")
    verdict = ""
    if surprise is not None:
        if unexpected:
            verdict = "高于预期" if surprise > 0 else "低于预期"
        else:
            verdict = "符合预期"
    title = f"{country}{period}{indicator_name}{' ' + verdict if verdict else ''}：" + "，".join(parts)
    snippet = (
        f"{release_time or ''} {country}公布{period}{indicator_name}：" + "，".join(parts)
        + (f"；实际−预期 = {surprise:+,.2f}{unit}" if surprise is not None else "；暂无一致预期")
        + "。"
    ).strip()
    tags = ["宏观数据", indicator_name[:10]]
    if verdict and verdict != "符合预期":
        tags.append("宏观预期差")
    nums = [f"{indicator_name}{_f(act)}"]
    if cons is not None:
        nums.append(f"预期{_f(cons)}")
    if prev is not None:
        nums.append(f"前值{_f(prev)}")
    return StructuredFact(
        source=source,
        fact_kind="macro_release",
        fact_key=f"{indicator_id}:{period}",
        title=title,
        snippet=snippet,
        event_type="policy_macro",
        origin_market=origin_market,
        published_at=release_time,
        fact_polarity="neutral",
        is_unexpected=unexpected,
        impact_scope="macro",
        sectors=list(sectors or [MARKET_WIDE_SECTOR]),
        tags=tags,
        entities=[country],
        key_numbers=nums,
        base_url=base_url,
        numbers={"actual": act, "consensus": cons, "previous": prev, "surprise": surprise},
    )


def build_macro_calendar(
    source: str,
    as_of: str,
    horizon_days: int,
    items: list[tuple[str, str, str]],
) -> StructuredFact | None:
    """Forward macro calendar: items = [(date 'MM-DD HH:MM', country, event)]. One fact per day."""
    if not items:
        return None
    lines = [
        f"{d} {e if (c and str(e).startswith(str(c))) else f'{c}{e}'}"
        for d, c, e in items
    ]
    body = "；".join(lines)
    return StructuredFact(
        source=source,
        fact_kind="macro_calendar",
        fact_key=as_of,
        title=f"未来{horizon_days}日重要宏观日历（{len(items)}项，{as_of}起）",
        snippet=body,
        event_type="policy_macro",
        origin_market="Global_macro",
        published_at=f"{as_of} 07:00:00",
        fact_polarity="neutral",
        is_unexpected=False,
        impact_scope="macro",
        sectors=[MARKET_WIDE_SECTOR],
        tags=["宏观日历", "前瞻"],
        key_numbers=[],
    )


def build_unlock_calendar(
    source: str,
    as_of: str,
    horizon_days: int,
    items: list[tuple[str, str, float | None]],
) -> StructuredFact | None:
    """Forward unlock calendar: items = [(date, '名称(代码)', mv_yuan)] sorted by size."""
    if not items:
        return None
    total = sum(v for _, _, v in items if v)
    body = "；".join(f"{d} {n} {fmt_cny(v)}" for d, n, v in items[:12])
    return StructuredFact(
        source=source,
        fact_kind="unlock_calendar",
        fact_key=as_of,
        title=f"未来{horizon_days}日大额解禁日历：{len(items)}只，合计约{fmt_cny(total)}",
        snippet=body,
        event_type="capital_action",
        published_at=f"{as_of} 07:00:00",
        fact_polarity="negative",
        is_unexpected=False,
        impact_scope="macro",
        sectors=[MARKET_WIDE_SECTOR],
        tags=["限售解禁", "解禁前瞻"],
        key_numbers=[fmt_cny(total)],
    )


def build_futures_move(
    source: str,
    exchange: str,
    product: str,
    product_name: str,
    contract: str,
    trade_date: str,
    close: float | None,
    pct_chg: float | None,
    settle: float | None = None,
    open_interest: float | None = None,
    sectors: list[str] | None = None,
    tags: list[str] | None = None,
    min_abs_pct: float | None = None,
    th: dict[str, float] | None = None,
) -> StructuredFact | None:
    """Dominant futures contract daily move crossing a (per-product) threshold."""
    t = merged("futures_move", th)
    pct = to_float(pct_chg)
    if pct is None:
        return None
    thr = to_float(min_abs_pct) or t["min_abs_pct"]
    if abs(pct) < thr:
        return None
    word = "大涨" if pct > 0 else "大跌"
    c = to_float(close)
    title = f"{product_name}期货主力{contract} {trade_date} {word}{fmt_pct(pct)}" + (f"，收{c:g}" if c is not None else "")
    snippet = (
        f"{exchange}{product_name}主力合约{contract}于{trade_date}收盘{c if c is not None else '-'}"
        + (f"、结算{to_float(settle):g}" if to_float(settle) is not None else "")
        + f"，较前结算{fmt_pct(pct)}" + (f"，持仓{int(to_float(open_interest) or 0)}手" if to_float(open_interest) else "") + "。"
    )
    return StructuredFact(
        source=source,
        fact_kind="futures_move",
        fact_key=f"{exchange}:{product}:{trade_date}",
        title=title,
        snippet=snippet,
        event_type="industry_supply",
        published_at=f"{trade_date} 15:30:00",
        fact_polarity="neutral",
        is_unexpected=True,
        impact_scope="industry",
        sectors=list(sectors or []),
        tags=["商品期货", f"{product_name}{'涨价' if pct > 0 else '跌价'}"] + list(tags or []),
        entities=[product_name],
        key_numbers=[fmt_pct(pct)] + ([f"收{c:g}"] if c is not None else []),
        numbers={"pct": pct, "close": c},
    )


def build_treasury_auction(
    source: str,
    security_term: str,
    security_type: str,
    auction_date: str,
    cusip: str,
    high_yield: float | None,
    bid_to_cover: float | None,
    btc_avg: float | None = None,
    indirect_pct: float | None = None,
    indirect_avg: float | None = None,
    offering_usd: float | None = None,
    th: dict[str, float] | None = None,
) -> StructuredFact | None:
    """US Treasury auction demand vs the trailing average of the same tenor."""
    t = merged("treasury_auction", th)
    btc = to_float(bid_to_cover)
    avg = to_float(btc_avg)
    ind = to_float(indirect_pct)
    ind_avg = to_float(indirect_avg)
    btc_dev = (btc / avg - 1.0) * 100.0 if (btc and avg) else None
    ind_dev = ind - ind_avg if (ind is not None and ind_avg is not None) else None
    hit = (btc_dev is not None and abs(btc_dev) >= t["btc_dev_pct"]) or (
        ind_dev is not None and abs(ind_dev) >= t["indirect_dev_pp"]
    )
    if not hit:
        return None
    strong = (btc_dev or 0) > 0 or (ind_dev or 0) > 0
    weak = (btc_dev or 0) < 0 or (ind_dev or 0) < 0
    verdict = "需求强劲" if strong and not weak else ("需求疲弱" if weak and not strong else "需求分化")
    hy = to_float(high_yield)
    parts = []
    if hy is not None:
        parts.append(f"中标利率{hy:.3f}%")
    if btc is not None:
        parts.append(f"投标倍数{btc:.2f}" + (f"（近期均值{avg:.2f}）" if avg else ""))
    if ind is not None:
        parts.append(f"间接投标{ind:.1f}%" + (f"（均值{ind_avg:.1f}%）" if ind_avg is not None else ""))
    term = f"{security_term} {security_type}".strip()
    return StructuredFact(
        source=source,
        fact_kind="treasury_auction",
        fact_key=f"{cusip}:{auction_date}",
        title=f"美国{term}国债拍卖{verdict}：" + "，".join(parts),
        snippet=f"{auction_date}美国财政部拍卖{term}" + (f"{fmt_usd(to_float(offering_usd))}" if to_float(offering_usd) else "") + "：" + "，".join(parts) + "。",
        event_type="policy_macro",
        origin_market="Global_macro",
        published_at=f"{auction_date} 13:00:00",
        lang="en",
        fact_polarity="neutral",
        is_unexpected=True,
        impact_scope="macro",
        sectors=[MARKET_WIDE_SECTOR],
        tags=["美债拍卖", verdict, "美国流动性"],
        entities=["US Treasury"],
        key_numbers=parts,
        numbers={"btc": btc, "btc_dev_pct": btc_dev, "indirect_dev_pp": ind_dev, "high_yield": hy},
    )


# ======================================================================================
# US equities
# ======================================================================================


def build_insider_trade(
    source: str,
    ticker: str,
    company: str,
    insider: str,
    insider_title: str,
    trade_date: str,
    tx_code: str,
    shares: float | None,
    price: float | None,
    accession: str,
    filing_url: str = "",
    sectors: list[str] | None = None,
    th: dict[str, float] | None = None,
) -> StructuredFact | None:
    """SEC Form 4 open-market purchase (P) / sale (S) aggregated per filing."""
    t = merged("insider_trade", th)
    code = str(tx_code or "").upper()[:1]
    if code not in ("P", "S"):
        return None
    sh = abs(to_float(shares) or 0.0)
    px = to_float(price) or 0.0
    value = sh * px
    if code == "P" and value < t["min_buy_usd"]:
        return None
    if code == "S" and value < t["min_sell_usd"]:
        return None
    verb = "买入" if code == "P" else "卖出"
    who = f"{insider}（{insider_title}）" if insider_title else insider
    return StructuredFact(
        source=source,
        fact_kind="insider_trade",
        fact_key=accession,
        title=f"{company}({ticker}) 内部人{who}公开市场{verb}{fmt_usd(value)}",
        snippet=f"SEC Form 4：{who}于{trade_date}在公开市场{verb}{company}({ticker}) {sh:,.0f}股，均价${px:.2f}，合计约{fmt_usd(value)}。",
        event_type="capital_action",
        origin_market="US_tech",
        published_at=f"{trade_date} 16:00:00",
        lang="en",
        fact_polarity="positive" if code == "P" else "negative",
        is_unexpected=True,
        impact_scope="company",
        sectors=list(sectors or []),
        tags=["内部人交易", f"内部人{verb}", ticker],
        entities=[e for e in (company, insider) if e],
        key_numbers=[fmt_usd(value), f"{sh:,.0f}股"],
        base_url=filing_url or "https://www.sec.gov/cgi-bin/browse-edgar",
        numbers={"value_usd": value, "shares": sh, "price": px},
    )


def build_earnings_surprise_us(
    source: str,
    ticker: str,
    company: str,
    period: str,
    report_date: str,
    eps_actual: float | None,
    eps_consensus: float | None,
    sectors: list[str] | None = None,
    th: dict[str, float] | None = None,
) -> StructuredFact | None:
    t = merged("earnings_surprise_us", th)
    act = to_float(eps_actual)
    cons = to_float(eps_consensus)
    if act is None or cons is None or cons == 0:
        return None
    sur = (act - cons) / abs(cons) * 100.0
    beat = sur >= 0
    unexpected = abs(sur) >= t["surprise_pct"]
    verdict = ("超预期" if beat else "不及预期") if unexpected else "符合预期"
    return StructuredFact(
        source=source,
        fact_kind="earnings_surprise_us",
        fact_key=f"{ticker}:{period}",
        title=f"{company}({ticker}) {period} EPS {act:.2f} vs 预期{cons:.2f}（{fmt_pct(sur)}，{verdict}）",
        snippet=f"{report_date} {company}({ticker})公布{period}业绩：EPS {act:.2f}美元，一致预期{cons:.2f}美元，差异{fmt_pct(sur)}。",
        event_type="earnings_surprise" if beat or not unexpected else "risk_negative",
        origin_market="US_tech",
        published_at=f"{report_date} 16:30:00",
        lang="en",
        fact_polarity="positive" if beat else "negative",
        is_unexpected=unexpected,
        impact_scope="company",
        sectors=list(sectors or []),
        tags=["美股财报", verdict, ticker],
        entities=[company],
        key_numbers=[f"EPS {act:.2f}", f"预期{cons:.2f}", fmt_pct(sur)],
        numbers={"eps": act, "consensus": cons, "surprise_pct": sur},
    )


def build_earnings_calendar_us(
    source: str,
    as_of: str,
    horizon_days: int,
    items: list[tuple[str, str, float | None]],
) -> StructuredFact | None:
    """Forward US earnings calendar for tracked tickers: items = [(date, ticker, eps_forecast)]."""
    if not items:
        return None
    body = "；".join(f"{d} {tk}" + (f"(预期EPS {e:.2f})" if e is not None else "") for d, tk, e in items[:20])
    return StructuredFact(
        source=source,
        fact_kind="earnings_calendar_us",
        fact_key=as_of,
        title=f"未来{horizon_days}日美股重点财报日历（{len(items)}家）",
        snippet=body,
        event_type="other",
        origin_market="US_tech",
        published_at=f"{as_of} 07:00:00",
        fact_polarity="neutral",
        is_unexpected=False,
        impact_scope="industry",
        tags=["美股财报", "财报日历", "前瞻"],
        key_numbers=[],
    )


# ======================================================================================
# A-share derivatives basis, broker rating shifts & official interactive Q&A
# ======================================================================================


def build_futures_basis(
    source: str,
    trade_date: str,
    basis_map: dict[str, dict[str, float]],
    *,
    small_minus_large_pct: float | None = None,
    total_index_turnover_yuan: float | None = None,
    th: dict[str, float] | None = None,
) -> StructuredFact | None:
    """Daily A-share index futures basis (IF/IC/IM/IH) & size-style spread summary."""
    if not basis_map:
        return None
    t = merged("futures_basis", th)
    parts: list[str] = []
    nums: list[str] = []
    num_dict: dict[str, Any] = {}
    for sym in ("IF", "IC", "IM", "IH"):
        entry = basis_map.get(sym)
        if not entry or entry.get("basis_pct") is None:
            continue
        bp = float(entry["basis_pct"])
        parts.append(f"{sym}{bp:+.2f}%")
        nums.append(f"{sym}基差{bp:+.2f}%")
        num_dict[f"{sym.lower()}_basis_pct"] = round(bp, 3)
    if not parts:
        return None

    ic_im_vals = [float(basis_map[k]["basis_pct"]) for k in ("IC", "IM") if k in basis_map and basis_map[k].get("basis_pct") is not None]
    avg_small_basis = (sum(ic_im_vals) / len(ic_im_vals)) if ic_im_vals else float(next(iter(basis_map.values()))["basis_pct"])
    is_deep_disc = avg_small_basis <= t["deep_discount_pct"]
    is_prem = avg_small_basis >= t["premium_pct"]
    pol = "negative" if is_deep_disc else ("positive" if is_prem else "neutral")
    regime = "深度贴水(对冲承压)" if is_deep_disc else ("升水偏强(风险偏好回暖)" if is_prem else "基差平稳")

    spread_txt = ""
    if small_minus_large_pct is not None:
        spread_txt = f"，中小盘-大盘剪刀差{small_minus_large_pct:+.2f}%"
        nums.append(f"IM-IH {small_minus_large_pct:+.2f}%")
        num_dict["small_minus_large_pct"] = round(small_minus_large_pct, 3)
    tov_txt = ""
    if total_index_turnover_yuan is not None and total_index_turnover_yuan > 0:
        tov_txt = f"，核心宽基成交{fmt_cny(total_index_turnover_yuan)}"
        num_dict["core_index_turnover_yuan"] = round(total_index_turnover_yuan, 2)

    title = f"{trade_date} 股指期货基差({regime})：{' / '.join(parts)}"
    snippet = f"{trade_date}中金所主力股指期货升贴水：{'、'.join(parts)}{spread_txt}{tov_txt}。"
    return StructuredFact(
        source=source,
        fact_kind="futures_basis",
        fact_key=trade_date,
        title=title,
        snippet=snippet,
        event_type="fund_flow",
        origin_market="A_share",
        published_at=f"{trade_date} 15:15:00",
        fact_polarity=pol,
        is_unexpected=is_deep_disc or is_prem,
        impact_scope="macro",
        sectors=[MARKET_WIDE_SECTOR],
        tags=["股指期货", "升贴水基差", "中小盘风格" if (small_minus_large_pct or 0) > 0.5 else "期指情绪"],
        key_numbers=nums[:6],
        numbers=num_dict,
    )


def build_research_rating(
    source: str,
    code: str,
    name: str,
    as_of: str,
    *,
    action: str,  # "upgrade" | "downgrade" | "dense_buy"
    broker_count: int,
    brokers: list[str],
    rating_label: str = "买入",
    eps_this_year: float | None = None,
    eps_next_year: float | None = None,
    sample_title: str = "",
    th: dict[str, float] | None = None,
) -> StructuredFact | None:
    """Broker rating upgrade/downgrade or dense multi-broker positive coverage."""
    t = merged("research_rating", th)
    if action == "dense_buy" and broker_count < int(t["min_brokers"]):
        return None
    label = _label(name, code)
    org_txt = "、".join(brokers[:4])
    eps_bits: list[str] = []
    nums: list[str] = [f"{broker_count}家券商"]
    if eps_this_year is not None:
        eps_bits.append(f"今年预期EPS {eps_this_year:.2f}")
        nums.append(f"EPS {eps_this_year:.2f}")
    if eps_next_year is not None:
        eps_bits.append(f"明年预期EPS {eps_next_year:.2f}")
        nums.append(f"次年EPS {eps_next_year:.2f}")
    eps_str = f"（{'，'.join(eps_bits)}）" if eps_bits else ""

    if action == "upgrade":
        verb = f"获券商上调评级至{rating_label}"
        pol = "positive"
        unexp = True
        tags = ["卖方评级", "评级上调", "预期修正"]
    elif action == "downgrade":
        verb = f"遭券商下调评级至{rating_label}"
        pol = "negative"
        unexp = True
        tags = ["卖方评级", "评级下调", "预期修正"]
    else:
        verb = f"近5日获{broker_count}家券商密集覆盖({rating_label})"
        pol = "positive"
        unexp = broker_count >= 5
        tags = ["卖方研报", "机构密集覆盖", "一致预期"]

    title = f"{label} {verb}{eps_str}"
    snippet = f"{as_of}：{label}{verb}，覆盖机构包括{org_txt}{eps_str}" + (f"；代表报告《{sample_title[:36]}》" if sample_title else "") + "。"
    return StructuredFact(
        source=source,
        fact_kind="research_rating",
        fact_key=f"{normalize_ashare_code(code)}:{as_of}:{action}",
        title=title,
        snippet=snippet,
        event_type="expectation_shift",
        origin_market="A_share",
        published_at=f"{as_of} 08:30:00",
        fact_polarity=pol,
        is_unexpected=unexp,
        impact_scope="company",
        stock_codes=[code],
        tags=tags,
        entities=[e for e in (name, *brokers[:2]) if e],
        key_numbers=nums[:4],
        numbers={
            "broker_count": broker_count,
            "eps_this_year": eps_this_year,
            "eps_next_year": eps_next_year,
            "action": action,
        },
    )


def build_interactive_qa(
    source: str,
    code: str,
    name: str,
    reply_time: str,
    qa_id: str,
    matched_signals: list[str],
    reply_excerpt: str,
    question_excerpt: str = "",
) -> StructuredFact | None:
    """High-signal official company confirmation from SZSE 互动易 / SSE e互动."""
    if not code or not matched_signals or not reply_excerpt:
        return None
    label = _label(name, code)
    sig_txt = "、".join(matched_signals[:3])
    clean_reply = " ".join(reply_excerpt.split())[:160]
    is_order = any(k in sig_txt for k in ("订单", "中标", "供货", "供应商", "交付"))
    is_supply = any(k in sig_txt for k in ("产能", "满产", "涨价", "量产", "扩产"))
    ev_type = "major_order" if is_order else ("industry_supply" if is_supply else "product_launch")
    title = f"{label} 互动易确认【{sig_txt}】：{clean_reply[:48]}"
    snippet = f"{label}在官方互动易回复（{sig_txt}）：{clean_reply}" + (f"（问：{question_excerpt[:40]}）" if question_excerpt else "")
    return StructuredFact(
        source=source,
        fact_kind="interactive_qa",
        fact_key=f"{normalize_ashare_code(code)}:{qa_id}",
        title=title,
        snippet=snippet,
        event_type=ev_type,
        origin_market="A_share",
        published_at=reply_time,
        fact_polarity="positive",
        is_unexpected=True,
        impact_scope="company",
        stock_codes=[code],
        tags=["互动易确认", *matched_signals[:3]],
        entities=[name] if name else [],
        key_numbers=[],
        numbers={"signals": matched_signals[:4]},
    )

