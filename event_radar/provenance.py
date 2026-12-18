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
    "rss:fed_speeches",
    "rss:ecb_press",
    "rss:boj_whatsnew",
    "rss:boe_news",
    "rss:bis_speeches",
    "rss:eia_press",
    "rss:eia_today",
    "rss:sec_press",
    "rss:whitehouse_actions",
    "rss:hkex_news",
    "rss:nvidia",
    "rss:openai",
    "rss:google_deepmind",
    "rss:google_blog",
    "rss:apple",
}

_OFFICIAL_POLICY_EXACT = {
    "rss:fed_monetary",
    "rss:fed_all",
    "rss:fed_speeches",
    "rss:ecb_press",
    "rss:boj_whatsnew",
    "rss:boe_news",
    "rss:whitehouse_actions",
    "rss:eia_press",
    "rss:sec_press",
}
_OFFICIAL_POLICY_PREFIXES = ("gov_cn:", "nbs:", "bls:", "us_treasury:")

_SOURCE_HUMAN_LABELS: dict[str, str] = {
    "us_treasury:auctions": "美国财政部",
    "tushare:eco_calendar": "全球宏观日历",
    "em:eco_calendar": "全球宏观日历",
    "em:unlock": "东财解禁日历",
    "nasdaq:earnings": "纳斯达克财报",
    "em:us_earnings": "美股财报数据",
    "em:northbound": "北向资金",
    "em:southbound": "港股通南向",
    "em:margin_market": "两融余额",
    "em:buyback": "上市公司回购",
    "em:holder_trade": "重要股东增减持",
    "em:block_trade": "大宗交易",
    "em:top_list_inst": "龙虎榜机构",
    "em:survey": "机构调研",
    "em:earnings_preannounce": "A股业绩预告",
    "em:research_rating": "券商研报评级",
    "sse:etf_share": "上交所ETF份额",
    "sse:block_trade": "上交所大宗",
    "shfe:futures_daily": "上期所期货",
    "tushare:futures_daily": "国内期货主力",
    "tushare:market_sentiment": "A股涨跌停情绪",
    "tushare:sector_flow": "申万行业资金流",
    "tushare:etf_flow": "全市场ETF申赎",
    "tushare:consensus_revision": "盈利预期调整",
    "tushare:cn_macro": "央行/统计局月报",
    "tushare:capital_backfill": "资本动作数据",
    "nbs:macro_releases": "国家统计局",
    "bls:macro_releases": "美国劳工统计局",
    "sec:form4_insiders": "SEC高管买卖",
    "sina:index_futures_basis": "股指期货基差",
    "cninfo:interactive_qa": "互动易/e互动",
    "cninfo:announcements": "巨潮官方公告",
    "gov_cn:policy": "中国政府网",
    "gov_cn:yaowen_policy": "国务院要闻",
    "gov_cn:zhengce_jiedu": "国务院政策解读",
    "gov_cn:pbc": "中国人民银行",
    "gov_cn:pbc_omo": "央行公开市场",
    "gov_cn:nfra_policy": "金融监管总局",
    "gov_cn:nfra_news": "金融监管总局",
    "gov_cn:csrc": "证监会",
    "gov_cn:csrc_news": "证监会要闻",
    "gov_cn:ndrc": "国家发改委",
    "gov_cn:ndrc_gh": "发改委规划",
    "gov_cn:ndrc_news": "发改委发布",
    "gov_cn:mof": "财政部",
    "gov_cn:mof_news": "财政部新闻",
    "gov_cn:mofcom": "商务部",
    "gov_cn:miit": "工信部",
    "gov_cn:safe": "外汇管理局",
    "gov_cn:nhsa": "国家医保局",
    "gov_cn:most": "科技部",
    "gov_cn:most_news": "科技部发布",
    "gov_cn:sasac": "国务院国资委",
    "gov_cn:nda_policy": "国家数据局",
    "gov_cn:nda_news": "国家数据局",
    "gov_cn:mee_policy": "生态环境部",
    "gov_cn:moa_news": "农业农村部",
    "gov_cn:nbs_releases": "国家统计局",
    "flash:cls": "财联社",
    "flash:wallstreetcn": "华尔街见闻",
    "flash:wallstreetcn_global": "华尔街见闻",
    "flash:wallstreetcn_ashare": "华尔街见闻",
    "flash:eastmoney": "东方财富",
    "flash:sina": "新浪财经",
    "rss:fed_monetary": "美联储",
    "rss:fed_all": "美联储",
    "rss:fed_speeches": "美联储",
    "rss:ecb_press": "欧央行",
    "rss:boj_whatsnew": "日央行",
    "rss:boe_news": "英国央行",
    "rss:whitehouse_actions": "美国白宫",
    "rss:eia_press": "美国EIA",
    "rss:eia_today": "美国EIA",
    "rss:sec_press": "美国SEC",
    "rss:hkex_news": "港交所",
    "rss:bloomberg_markets": "彭博",
    "rss:bloomberg_tech": "彭博科技",
    "rss:wsj_markets": "华尔街日报",
    "rss:wsj_world": "华尔街日报",
    "rss:ft_markets": "金融时报",
    "rss:cnbc_tech": "CNBC",
    "rss:cnbc_world": "CNBC",
    "rss:nvidia": "NVIDIA官方",
    "rss:openai": "OpenAI官方",
    "rss:google_deepmind": "DeepMind官方",
    "rss:google_blog": "Google官方",
    "rss:apple": "Apple官方",
    "rss:gnews_consumer_tech": "AI与科技",
    "rss:gnews_semiconductor_ai": "芯片与AI",
    "rss:gnews_nvidia_ai_chain": "AI算力链",
    "rss:gnews_cn_ministries_extra": "部委动态",
    "rss:36kr_tech": "36氪",
    "rss:ithome_supply": "IT之家",
    "tushare:news": "财经专线",
}

_OFFICIAL_TECH_EXACT = frozenset(
    {
        "rss:nvidia",
        "rss:openai",
        "rss:google_deepmind",
        "rss:google_blog",
        "rss:apple",
    }
)

_TIER1_PREFIXES = ("gov_cn:", "cninfo:", "sec_edgar:", "sec:", "sse:", "nbs:", "us_treasury:", "bls:", "shfe:", "backfill:cninfo:")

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

_TIER2_PREFIXES = ("flash:", "em:", "tushare:", "sina:", "nasdaq:", "backfill:em:", "backfill:tushare:")

_PUBLISHER_SUFFIX_RE = re.compile(r"\s+[-–—]\s+([^\-–—]{2,36})$")

# Non-financial local security/IT/crime/skirmish/weather/earthquake incidents that appear on general wires
# and should never distort equity sector sentiment or outrank central-bank/earnings catalysts.
_LOCAL_NON_FIN_RE = re.compile(
    r"警察|绑架|枪击|谋杀|武装分子袭击|检查站|主网站|电子报税|国税厅|政府部门.{0,8}黑客|服务下线|车祸|火灾致|地震致|暴雨致|洪水致|刑事|警方通报"
    r"|袭击.{0,24}(?:人死亡|人受伤|寻求医疗救助)|发射拦截弹|捕获.{0,12}(?:无人水下航行器|无人机)|打掉犯罪团伙|个人信息保护|净网行动"
    r"|原子能管理局.{0,18}(?:网络安全|IT服务)|失业保险门户|失业救济.{0,8}系统|马里兰州.{0,18}网络攻击",
    re.IGNORECASE,
)
# Battlefield dispatches, routine weather/earthquake civil alerts, localized public-health outbreaks,
# and small frontier-market bank receiverships (dropped unless explicitly tied to listed stocks/futures/G7+CN macro).
_HARD_NON_MARKET_RE = re.compile(
    r"俄(?:罗斯)?国防部通报|乌(?:军|克兰)无人机|拦截摧毁\d+架|用无人机打击乌|打击乌(?:交通|后勤|能源|军工)|俘获.{0,10}无人机|击落.{0,12}(?:美军)?(?:MQ-\d+|无人机)|防空部队.{0,12}(?:应对|击落|拦截)"
    r"|苏丹.{0,22}无人机袭击|塞尔维亚.{0,22}军工厂.{0,10}爆炸"
    r"|中国气象局启动|中央气象台.{0,16}(?:黄色|橙色|红色|蓝色)预警|重大气象灾害.{0,12}应急响应|冻雨量\d|发生\d+(?:\.\d+)?级地震|抗震(?:救灾|抢险)"
    r"|泛美卫生组织|黄热病疫情|埃博拉(?:诊断|疫苗)|累计报告\d+例确诊病例"
    r"|肯尼亚央行|非洲银行公司接管|尼日利亚央行|津巴布韦央行|加纳央行|乌干达央行",
    re.IGNORECASE,
)
_HARD_MARKET_OVERRIDE_RE = re.compile(
    r"A股|港股|美股|上市公司|股价|涨停|跌停|期货主力|原油期货|布伦特|WTI|国际油价|现货黄金|LME|COMEX|"
    r"美联储|FOMC|人民银行|欧央行|日央行|英国央行|纳斯达克|标普500|沪深300|财报|营收|净利润",
    re.IGNORECASE,
)
_FIN_MARKET_ANCHOR_RE = re.compile(
    r"美联储|人民银行|中国央行|欧央行|日央行|英国央行|利率|美债|国债|股票|股市|A股|港股|美股|ETF|期货|原油|布伦特|黄金|铜|铝|锂|芯片|半导体|英伟达|算力|关税|制裁|霍尔木兹|油轮|航运|港口|炼厂|通胀|CPI|PCE|GDP|外汇|汇率|人民币汇率|离岸人民币|美元|券商|基金|上市公司|财报|营收|利润|订单|产能|涨价|停产",
    re.IGNORECASE,
)
_NON_MARKET_ENTERTAINMENT_RE = re.compile(
    r"\bgta\s*(?:6|vi)\b|\bgrand theft auto\b|\brockstar games\b|游戏封禁|封禁《|电影票房|娱乐明星|影视明星|明星绯闻|娱乐八卦|体育赛事|\b英超\b|\bnba\b|\bnfl\b",
    re.IGNORECASE,
)
# Routine software CVE patch notices and cloud/IT outage recovery updates (not fresh negative market shocks)
_IT_RECOVERY_RE = re.compile(
    r"(?:故障|中断|存储问题|服务问题).{0,22}(?:明显恢复|恢复正常|基本恢复|全部恢复|已恢复|恢复工作推进|恢复推进)"
    r"|(?:99\.\d+%|几乎所有|约\d+%).{0,16}(?:已恢复|恢复正常|恢复运行)",
    re.IGNORECASE,
)
_ROUTINE_CVE_PATCH_RE = re.compile(
    r"(?:发布补丁|官方已发布修复|安全更新|安全补丁).{0,16}漏洞"
    r"|提醒.{0,32}(?:远程代码执行|安全)漏洞|PoC已公开|\bCVE-\d{4}-\d+\b",
    re.IGNORECASE,
)


def is_official_policy_source(source_id: str) -> bool:
    """True for primary government ministry, statistics bureau, or central-bank policy portals."""
    sid = str(source_id or "").strip().lower()
    return sid in _OFFICIAL_POLICY_EXACT or sid.startswith(_OFFICIAL_POLICY_PREFIXES)


def is_official_tech_source(source_id: str) -> bool:
    """True for primary frontier AI / semiconductor / big-tech official release feeds."""
    sid = str(source_id or "").strip().lower()
    return sid in _OFFICIAL_TECH_EXACT


def human_source_label(source_id: str) -> str:
    """Translate raw snake_case source IDs into crisp reader-friendly Chinese provenance names."""
    sid = str(source_id or "").strip()
    if sid in _SOURCE_HUMAN_LABELS:
        return _SOURCE_HUMAN_LABELS[sid]
    low = sid.lower()
    if low in _SOURCE_HUMAN_LABELS:
        return _SOURCE_HUMAN_LABELS[low]
    return source_tier_label(sid)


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
    """Detect non-financial security/IT/battlefield/weather/quake/frontier-bank incidents lacking market anchors."""
    raw = str(text or "")
    if not raw:
        return False
    if _HARD_NON_MARKET_RE.search(raw) and not _HARD_MARKET_OVERRIDE_RE.search(raw):
        return True
    return bool(_LOCAL_NON_FIN_RE.search(raw)) and not bool(_FIN_MARKET_ANCHOR_RE.search(raw))


def is_non_market_entertainment_noise(text: str) -> bool:
    """Detect pure overseas gaming/entertainment/sports trivia without capital-market relevance."""
    raw = str(text or "")
    if not raw:
        return False
    return bool(_NON_MARKET_ENTERTAINMENT_RE.search(raw))


def is_routine_it_patch_or_recovery(text: str) -> bool:
    """Detect routine software CVE patch advisories or cloud outage recovery updates."""
    raw = str(text or "")
    if not raw:
        return False
    return bool(_IT_RECOVERY_RE.search(raw) or _ROUTINE_CVE_PATCH_RE.search(raw))
