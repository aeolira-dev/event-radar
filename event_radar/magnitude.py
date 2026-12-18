"""Deterministic zero-LLM objective magnitude parser for L1 facts & structured numeric events.

Turns objective numbers already frozen in `L1Fact.key_numbers`, `title`, and `fact_summary` into
a bounded `MagnitudeAssessment(tier, multiplier, reason, ...)` so a +300% earnings surge or a
20-billion CNY contract receives higher weight than a +2% routine update, without any LLM call.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from event_radar.models import L1Fact

DEFAULT_TIER_MULTIPLIERS: dict[str, float] = {
    "minor": 0.85,
    "normal": 1.00,
    "significant": 1.25,
    "blockbuster": 1.55,
}

# Patterns for objective monetary amounts (CNY & USD -> converted to approximate CNY 亿元 scale for tiering)
_CNY_WANYI_RE = re.compile(r"(\d+(?:\.\d+)?)\s*万亿(?:元|人民币)?")
_CNY_YI_RE = re.compile(r"(\d+(?:\.\d+)?)\s*亿(?:元|港元|港币|人民币)?")
_CNY_WAN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*万(?:元|人民币)")
_USD_YI_RE = re.compile(r"(\d+(?:\.\d+)?)\s*亿美元")
_USD_SHORT_RE = re.compile(r"(?:\$|USD\s*)(\d+(?:\.\d+)?)\s*(trillion|billion|million|T|B|M)\b", re.IGNORECASE)

# Patterns for objective percentage changes & financial ratios
_GROWTH_PCT_RE = re.compile(
    r"(?:预增|预降|预减|同比(?:增长|上升|上涨|下降|下滑|减少|增幅|跌幅|扩)?|环比(?:增长|下降|下滑)?|"
    r"净利(?:润)?(?:同比)?(?:增长|预增|下降|下滑)|上调|下调|折价|溢价|beat|miss|surge[sd]?|jump[sd]?|drop[ps]?|fall[s]?)"
    r"[^\d+-]{0,6}([+-]?\d+(?:\.\d+)?)\s*%",
    re.IGNORECASE,
)
_FIN_RATIO_RE = re.compile(
    r"(?:占|相当于|达到).{0,14}(?:归母净利润|净利润|净利|营业收入|营收|总股本|流通股本)[^\d]{0,6}(\d+(?:\.\d+)?)\s*%"
)
_BP_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:bp|bps|个基点)", re.IGNORECASE)
_SURVEY_ORG_RE = re.compile(r"获\s*(\d+)\s*家机构")
_STREAK_RE = re.compile(r"最高\s*(\d+)\s*连板")
_TURNAROUND_RE = re.compile(r"(扭亏为盈|实现扭亏|首亏|由盈转亏|净利润翻倍|业绩翻倍)")
_ROUTINE_SMALL_PCT_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*%")

# Objective frontier AI / semiconductor / strategic tech leader + flagship milestone patterns
_FRONTIER_TECH_LEADER_RE = re.compile(
    r"(?:deepseek|深度求索|openai|\bgpt\b|anthropic|claude|google|谷歌|gemini|deepmind|gemma|alphafold|"
    r"\bmeta\b|llama|\bxai\b|grok|mistral|英伟达|nvidia|微软|microsoft|苹果|apple|亚马逊|\baws\b|"
    r"\bamd\b|博通|broadcom|台积电|tsmc|asml|美光|micron|海力士|sk\s*hynix|英特尔|intel|"
    r"华为|昇腾|ascend|寒武纪|海光|中芯国际|沐曦|摩尔线程|宇树|特斯拉|tesla|"
    r"阿里|通义千问|通义|qwen|happywan|腾讯|混元|字节|豆包|火山引擎|seedance|智谱|kimi|月之暗面|minimax|可灵|百度|文心)",
    re.IGNORECASE,
)
_FRONTIER_TECH_MILESTONE_RE = re.compile(
    r"(?:大模型|基础模型|旗舰模型|推理模型|多模态模型|语音大模型|语音模型|视频生成模型|视频模型|"
    r"图像生成模型|网络安全模型|安全模型|决策模型|科学模型|生物医学.{0,8}模型|开源模型|世界模型|全双工|AI模型|"
    r"\bV[3-9](?:\.\d+)?\b|\bR[1-9]\b|GPT-[4-9](?:\.\d+)?|"
    r"Claude\s*(?:[3-9]|Opus|Sonnet|Haiku|Conjectures)|"
    r"Gemini\s*(?:[2-9]|Live|Titanium|Decision|Pro|Flash|Ultra|Duplex|Embedding)|"
    r"EmbeddingGemma|Gemma\s*[2-9]|AlphaFold|Genie\s*[2-9]|Veo\s*[2-9]|Lyria\s*[2-9]|"
    r"Llama\s*[3-9]|Muse\s*(?:Video|Image|Realtime)|Grok\s*[2-9]|Mistral\s*[3-9]|Qwen\s*[2-9]|"
    r"Hy\s*Image|HappyWan|Seedance|HBM[3-9]|"
    r"联合训练|开源发布|新一代|量产|昇腾\s*9\d{2}|blackwell|rubin|vera\s*rubin|"
    r"agent|智能体|操控电脑|操作电脑|具身智能|人形机器人|光刻机|2纳米|\b2nm\b|全栈国产|万亿参数|端侧推理|LiteRT)",
    re.IGNORECASE,
)
_FRONTIER_TECH_NOISE_GUARD_RE = re.compile(
    r"(?:OrcaRouter|渲染图|曝光|停产产品列表|该发布哪一个|该选哪个|隐藏的预处理成本|究竟是模型还是|"
    r"对比.{0,12}(?:[:：]|折扣|成本|速度)|强推.{0,8}儿童|隐私.{0,8}质询|被罚|罚款|传唤|起诉|诉讼|"
    r"舞台剧|脱口秀|小品|复刻)",
    re.IGNORECASE,
)
_FRONTIER_TECH_TOPIC_RE = re.compile(
    r"(?:DeepSeek|深度求索|昇腾|大模型|AI模型|语音模型|视频模型|网络安全模型|OpenAI|Anthropic|Claude|"
    r"Google|谷歌|Gemini|DeepMind|Gemma|AlphaFold|\bMeta\b|Llama|Muse\s*(?:Video|Image|Realtime)|"
    r"\bxAI\b|Grok|Mistral|英伟达|NVIDIA|台积电|TSMC|ASML|美光|Micron|HBM\d*|国产算力|半导体|芯片|光刻机|"
    r"人形机器人|具身智能|华为云|通义千问|Qwen|HappyWan|混元|豆包|火山引擎|Seedance|智谱|Kimi|MiniMax|可灵)",
    re.IGNORECASE,
)
_MAJOR_LAUNCH_SIGNAL_RE = re.compile(
    r"(?:正式发布|首发|量产下线|新一代|开源|大模型|旗舰芯片|正式上线|重大突破)",
    re.IGNORECASE,
)


def is_frontier_tech_topic(text: str) -> bool:
    """True when text mentions major frontier AI, semiconductor, or compute leaders/topics."""
    raw = str(text or "")
    if not raw or _FRONTIER_TECH_NOISE_GUARD_RE.search(raw):
        return False
    return bool(_FRONTIER_TECH_TOPIC_RE.search(raw))


def is_frontier_tech_milestone(
    text: str,
    *,
    event_type: str = "",
    confirmation_level: str = "",
) -> bool:
    """True when text describes an objective frontier AI / chip / compute milestone release."""
    raw = str(text or "")
    if not raw or _FRONTIER_TECH_NOISE_GUARD_RE.search(raw):
        return False
    if confirmation_level == "rumor_or_commentary":
        return False
    if event_type and event_type not in (
        "product_launch",
        "industry_supply",
        "major_order",
        "policy_macro",
        "earnings_surprise",
    ):
        return False
    return bool(_FRONTIER_TECH_LEADER_RE.search(raw) and _FRONTIER_TECH_MILESTONE_RE.search(raw))



@dataclass(frozen=True, slots=True)
class MagnitudeAssessment:
    tier: str  # "minor" | "normal" | "significant" | "blockbuster"
    multiplier: float
    reason: str = ""
    max_pct: float | None = None
    max_cny_yi: float | None = None
    ratio_of_financials_pct: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "multiplier": round(self.multiplier, 3),
            "reason": self.reason,
            "max_pct": None if self.max_pct is None else round(self.max_pct, 2),
            "max_cny_yi": None if self.max_cny_yi is None else round(self.max_cny_yi, 2),
            "ratio_of_financials_pct": None
            if self.ratio_of_financials_pct is None
            else round(self.ratio_of_financials_pct, 2),
        }


def _extract_max_cny_yi(text: str) -> float | None:
    """Extract the largest monetary figure normalized to approximate 亿元 CNY (for tiering only)."""
    vals: list[float] = []
    for m in _CNY_WANYI_RE.finditer(text):
        vals.append(float(m.group(1)) * 10000.0)
    for m in _USD_YI_RE.finditer(text):
        vals.append(float(m.group(1)) * 7.2)
    for m in _CNY_YI_RE.finditer(text):
        # Avoid double-counting '万亿' or '亿美元'
        start = m.start()
        prefix = text[max(0, start - 1) : start]
        suffix = text[m.end() : m.end() + 2]
        if prefix == "万" or suffix.startswith("美元"):
            continue
        vals.append(float(m.group(1)))
    for m in _CNY_WAN_RE.finditer(text):
        vals.append(float(m.group(1)) / 10000.0)
    for m in _USD_SHORT_RE.finditer(text):
        num = float(m.group(1))
        unit = m.group(2).lower()
        if unit in ("t", "trillion"):
            vals.append(num * 72000.0)
        elif unit in ("b", "billion"):
            vals.append(num * 72.0)
        elif unit in ("m", "million"):
            vals.append(num * 0.072)
    return max(vals) if vals else None


def _extract_max_abs_pct(text: str, key_numbers: list[str]) -> float | None:
    vals: list[float] = []
    for m in _GROWTH_PCT_RE.finditer(text):
        vals.append(abs(float(m.group(1))))
    for num in key_numbers:
        for m in _ROUTINE_SMALL_PCT_RE.finditer(num):
            v = abs(float(m.group(1)))
            # Guard against dates or noisy >10000% parsing glitches
            if v <= 5000.0:
                vals.append(v)
    return max(vals) if vals else None


def assess_event_magnitude(
    fact: L1Fact,
    *,
    title: str = "",
    snippet: str = "",
    tier_multipliers: dict[str, float] | None = None,
) -> MagnitudeAssessment:
    """Deterministically assess objective event magnitude tier & multiplier from L1 fields + text."""
    mults = dict(DEFAULT_TIER_MULTIPLIERS)
    if tier_multipliers:
        for k, v in tier_multipliers.items():
            if k in mults and v is not None:
                mults[k] = float(v)

    text = " ".join(p for p in (title, fact.fact_summary, snippet, " ".join(fact.key_numbers)) if p)
    et = fact.event_type

    max_yi = _extract_max_cny_yi(text)
    max_pct = _extract_max_abs_pct(text, fact.key_numbers)
    fin_ratios = [float(m.group(1)) for m in _FIN_RATIO_RE.finditer(text)]
    max_fin_ratio = max(fin_ratios) if fin_ratios else None
    bps = [float(m.group(1)) for m in _BP_RE.finditer(text)]
    max_bp = max(bps) if bps else None
    surveys = [int(m.group(1)) for m in _SURVEY_ORG_RE.finditer(text)]
    max_survey = max(surveys) if surveys else None
    has_turnaround = bool(_TURNAROUND_RE.search(text))

    tier = "normal"
    reason = ""

    # 1. Explicit high financial ratio (e.g., >= 30% of net profit/revenue -> blockbuster; >= 15% -> significant)
    if max_fin_ratio is not None:
        if max_fin_ratio >= 30.0:
            tier, reason = "blockbuster", f"占比{max_fin_ratio:.0f}%"
        elif max_fin_ratio >= 15.0:
            tier, reason = "significant", f"占比{max_fin_ratio:.0f}%"

    # 2. Event-type specific objective thresholds
    if et == "earnings_surprise":
        if (max_pct is not None and max_pct >= 100.0) or (has_turnaround and (max_pct is None or max_pct >= 50.0)):
            tier, reason = "blockbuster", (f"业绩变动{max_pct:.0f}%" if max_pct is not None else "业绩拐点/翻倍")
        elif (max_pct is not None and max_pct >= 40.0) or has_turnaround:
            if tier != "blockbuster":
                tier, reason = "significant", (f"业绩变动{max_pct:.0f}%" if max_pct is not None else "业绩拐点")
        elif max_pct is not None and max_pct < 10.0 and not has_turnaround:
            if tier == "normal":
                tier, reason = "minor", f"小幅变动{max_pct:.1f}%"

    elif et == "expectation_shift":
        if max_pct is not None and max_pct >= 15.0:
            tier, reason = "blockbuster", f"预期修正{max_pct:.1f}%"
        elif (max_pct is not None and max_pct >= 8.0) or (max_survey is not None and max_survey >= 60):
            if tier != "blockbuster":
                tier, reason = "significant", (
                    f"预期修正{max_pct:.1f}%" if max_pct is not None else f"{max_survey}家机构调研"
                )

    elif et == "major_order":
        if max_yi is not None and max_yi >= 20.0:
            tier, reason = "blockbuster", f"大单{max_yi:.1f}亿"
        elif max_yi is not None and max_yi >= 5.0:
            if tier != "blockbuster":
                tier, reason = "significant", f"订单{max_yi:.1f}亿"
        elif max_yi is not None and max_yi < 0.5 and tier == "normal":
            tier, reason = "minor", f"小额{max_yi * 10000:.0f}万"

    elif et == "capital_action":
        # Block trade, holder trade, buyback, unlock, institutional top list
        if (max_yi is not None and max_yi >= 10.0) or (max_pct is not None and max_pct >= 10.0):
            tier, reason = "blockbuster", (
                f"资本动作{max_yi:.1f}亿" if (max_yi is not None and max_yi >= 10.0) else f"幅度{max_pct:.1f}%"
            )
        elif (max_yi is not None and max_yi >= 2.0) or (max_pct is not None and max_pct >= 5.0):
            if tier != "blockbuster":
                tier, reason = "significant", (
                    f"资本动作{max_yi:.1f}亿" if (max_yi is not None and max_yi >= 2.0) else f"幅度{max_pct:.1f}%"
                )

    elif et == "fund_flow":
        # Market-wide flows are naturally larger (tens/hundreds of billions CNY)
        if max_yi is not None and max_yi >= 100.0:
            tier, reason = "blockbuster", f"大额资金{max_yi:.0f}亿"
        elif (max_yi is not None and max_yi >= 20.0) or (max_pct is not None and max_pct >= 5.0):
            if tier != "blockbuster":
                tier, reason = "significant", (
                    f"资金流{max_yi:.1f}亿" if (max_yi is not None and max_yi >= 20.0) else f"异动{max_pct:.1f}%"
                )

    elif et == "policy_macro":
        if max_bp is not None and max_bp >= 50.0:
            tier, reason = "blockbuster", f"政策{max_bp:.0f}bp"
        elif max_yi is not None and max_yi >= 5000.0:
            tier, reason = "blockbuster", f"宏观规模{max_yi:.0f}亿"
        elif (max_bp is not None and max_bp >= 25.0) or (max_yi is not None and max_yi >= 500.0):
            if tier != "blockbuster":
                tier, reason = "significant", (f"政策{max_bp:.0f}bp" if max_bp else f"政策{max_yi:.0f}亿")

    elif et == "industry_supply":
        if (max_pct is not None and max_pct >= 15.0) or (max_yi is not None and max_yi >= 50.0):
            tier, reason = "blockbuster", (
                f"供需幅度{max_pct:.1f}%" if (max_pct is not None and max_pct >= 15.0) else f"扩产/规模{max_yi:.0f}亿"
            )
        elif is_frontier_tech_milestone(text, confirmation_level=fact.confirmation_level):
            tier, reason = "blockbuster", "头部科技/算力突破"
        elif (max_pct is not None and max_pct >= 5.0) or (max_yi is not None and max_yi >= 10.0):
            if tier != "blockbuster":
                tier, reason = "significant", (
                    f"供需幅度{max_pct:.1f}%" if (max_pct is not None and max_pct >= 5.0) else f"规模{max_yi:.1f}亿"
                )

    elif et == "product_launch":
        if is_frontier_tech_milestone(text, confirmation_level=fact.confirmation_level):
            tier, reason = "blockbuster", "头部AI/算力里程碑"
        elif (
            (max_yi is not None and max_yi >= 10.0)
            or (max_pct is not None and max_pct >= 30.0)
            or (
                fact.impact_scope in ("industry", "macro")
                and bool(_MAJOR_LAUNCH_SIGNAL_RE.search(text))
            )
        ):
            if tier != "blockbuster":
                tier, reason = "significant", "重磅新品/技术发布"

    elif et == "risk_negative":
        if (
            (max_pct is not None and max_pct >= 50.0)
            or (max_yi is not None and max_yi >= 10.0)
            or any(k in text for k in ("立案调查", "留置", "退市", "债务违约", "停产", "出口管制", "实体清单"))
        ):
            tier, reason = "blockbuster", "重大风险冲击"
        elif (max_pct is not None and max_pct >= 20.0) or (max_yi is not None and max_yi >= 2.0):
            if tier != "blockbuster":
                tier, reason = "significant", "显著风险事件"

    elif et == "other":
        if not fact.key_numbers and tier == "normal":
            tier, reason = "minor", "无量化数值"

    return MagnitudeAssessment(
        tier=tier,
        multiplier=mults[tier],
        reason=reason,
        max_pct=max_pct,
        max_cny_yi=max_yi,
        ratio_of_financials_pct=max_fin_ratio,
    )
