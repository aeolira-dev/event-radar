"""Source provenance classification, publisher extraction, and publish-vs-capture lag helpers."""

from __future__ import annotations

import re

from event_radar.models import parse_iso_utc8

TIER1_OFFICIAL = "tier1_official"
TIER2_WIRE = "tier2_wire"
TIER3_AGGREGATOR = "tier3_aggregator"

SOURCE_TIER_LABELS: dict[str, str] = {
    TIER1_OFFICIAL: "一手官方",
    TIER2_WIRE: "财经专线",
    TIER3_AGGREGATOR: "第三方聚合",
}

SOURCE_TIER_ORDER: dict[str, int] = {
    TIER1_OFFICIAL: 0,
    TIER2_WIRE: 1,
    TIER3_AGGREGATOR: 2,
}

_TIER1_EXACT = {
    "rss:fed_monetary",
    "rss:fed_all",
    "rss:ecb_press",
    "rss:boj_whatsnew",
    "rss:boe_news",
    "rss:bis_speeches",
    "rss:eia_press",
    "rss:eia_today",
    "rss:sec_press",
    "rss:hkex_news",
    "rss:nvidia",
    "rss:openai",
    "rss:google_deepmind",
    "rss:google_blog",
    "rss:apple",
}

_TIER1_PREFIXES = ("gov_cn:", "cninfo:", "sec_edgar:")

_TIER2_EXACT = {
    "rss:bloomberg_markets",
    "rss:bloomberg_tech",
    "rss:cnbc_tech",
    "rss:cnbc_world",
    "rss:wsj_markets",
    "rss:wsj_world",
    "rss:ft_markets",
    "tushare:news",
}

_TIER2_PREFIXES = ("flash:",)

_PUBLISHER_SUFFIX_RE = re.compile(r"\s+[-–—]\s+([^\-–—]{2,36})$")

# Non-financial local security/IT/crime/skirmish incidents that occasionally appear on general news wires
# and should never outrank central-bank or financial market macro catalysts.
_LOCAL_NON_FIN_RE = re.compile(
    r"警察|绑架|枪击|谋杀|武装分子袭击|检查站|主网站|电子报税|国税厅|政府部门.{0,8}黑客|服务下线|车祸|火灾致|地震致|暴雨致|洪水致|刑事|警方通报"
    r"|袭击.{0,24}(?:人死亡|人受伤|寻求医疗救助)|发射拦截弹|捕获.{0,12}(?:无人水下航行器|无人机)|打掉犯罪团伙|个人信息保护|净网行动",
    re.IGNORECASE,
)
_FIN_MARKET_ANCHOR_RE = re.compile(
    r"美联储|央行|利率|美债|国债|股票|股市|A股|港股|美股|ETF|期货|原油|布伦特|黄金|铜|铝|锂|芯片|半导体|英伟达|算力|关税|制裁|霍尔木兹|油轮|航运|港口|炼厂|通胀|CPI|PCE|GDP|外汇|汇率|人民币汇率|离岸人民币|美元|银行|券商|基金|上市公司|财报|营收|利润|订单|产能|涨价|停产",
    re.IGNORECASE,
)
_NON_MARKET_ENTERTAINMENT_RE = re.compile(
    r"\bgta\s*(?:6|vi)\b|\bgrand theft auto\b|\brockstar games\b|游戏封禁|封禁《|电影票房|娱乐明星|影视明星|明星绯闻|娱乐八卦|体育赛事|\b英超\b|\bnba\b|\bnfl\b",
    re.IGNORECASE,
)


def classify_source_tier(source_id: str) -> str:
    """Classify a source_id into `tier1_official`, `tier2_wire`, or `tier3_aggregator`."""
    sid = str(source_id or "").strip().lower()
    if sid in _TIER1_EXACT or sid.startswith(_TIER1_PREFIXES):
        return TIER1_OFFICIAL
    if sid in _TIER2_EXACT or sid.startswith(_TIER2_PREFIXES):
        return TIER2_WIRE
    return TIER3_AGGREGATOR


def source_tier_label(source_id: str) -> str:
    return SOURCE_TIER_LABELS[classify_source_tier(source_id)]


def source_tier_rank(source_id: str) -> int:
    return SOURCE_TIER_ORDER[classify_source_tier(source_id)]


def extract_origin_publisher(source_id: str, title: str) -> str:
    """Extract underlying publisher suffix from aggregator titles like `Title - Bloomberg`."""
    if classify_source_tier(source_id) != TIER3_AGGREGATOR:
        return ""
    m = _PUBLISHER_SUFFIX_RE.search(str(title or "").strip())
    if not m:
        return ""
    pub = m.group(1).strip()
    if len(pub) < 2 or pub.isdigit():
        return ""
    return pub


def compute_publish_lag_minutes(published_at: str, captured_at: str) -> int:
    """Compute non-negative propagation lag in minutes between published_at and captured_at."""
    try:
        pub_dt = parse_iso_utc8(published_at)
        cap_dt = parse_iso_utc8(captured_at)
        diff = int(round((cap_dt - pub_dt).total_seconds() / 60.0))
        return max(0, diff)
    except Exception:
        return 0


def is_non_financial_local_incident(text: str) -> bool:
    """Detect local non-financial security/IT/civic/skirmish incidents lacking any financial/commodity anchor."""
    raw = str(text or "")
    if not raw:
        return False
    return bool(_LOCAL_NON_FIN_RE.search(raw)) and not bool(_FIN_MARKET_ANCHOR_RE.search(raw))


def is_non_market_entertainment_noise(text: str) -> bool:
    """Detect pure overseas gaming/entertainment/sports trivia without capital-market relevance."""
    raw = str(text or "")
    if not raw:
        return False
    return bool(_NON_MARKET_ENTERTAINMENT_RE.search(raw))
