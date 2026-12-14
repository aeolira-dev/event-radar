"""Zero-LLM Macro Trend & Forward Outlook Page Generator (`views/outlook.html` & `docs/outlook.html`).

Derives a calm, mobile-first, jargon-free macro & cycle briefing strictly from immutable
`data/l0 + data/l1` JSONL archives and live `views/quotes.json` / `views/price_history.json`:
- 100% deterministic, zero LLM calls, zero third-party runtime dependencies, zero external CDN.
- Strictly Point-in-Time & Live-First: zero hardcoded static prices, rates, or stale market views.
- Strictly non-advisory: presents objective market structure, cycle positions, causal linkages,
  and upcoming macro schedules without buy/sell instructions.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from event_radar.briefing import (
    build_plain_briefing,
    load_cached_daily_brief,
)
from event_radar.config import SectorMap
from event_radar.dual_market import build_dual_market_summary
from event_radar.impact import build_market_impact_report
from event_radar.macro_rotation import build_macro_sector_signals
from event_radar.models import L0Event, L1Fact, now_utc8, now_utc8_iso
from event_radar.provenance import (
    is_non_financial_local_incident,
    is_non_market_entertainment_noise,
    is_routine_it_patch_or_recovery,
    source_tier_label,
    source_tier_rank,
)
from event_radar.quotes import load_macro_quotes_snapshot, load_price_history_snapshot
from event_radar.sentiment import (
    compute_market_sentiment,
    compute_sector_heat_baselines,
    load_sentiment_rules,
)
from event_radar.sessions import build_session_window_spec, filter_pairs_for_window
from event_radar.sources.structured import STRUCT_MODEL_VERSION, fact_kind_from_url
from event_radar.storage import JsonlArchiveStore, ReadOnlyCachedStore
from event_radar.templates import load_template as _load_template

_OUTLOOK_SCHEMA_VERSION = "outlook-v1"

# ---------------------------------------------------------------------------
# Curated live commodity & household-relevant asset anchor definitions
# (NO hardcoded prices — every price/change/60d range comes strictly from live
# views/quotes.json & views/price_history.json.)
# ---------------------------------------------------------------------------

_AGRI_BOARD_SPECS: tuple[dict[str, Any], ...] = (
    {
        "key": "LH_FUT",
        "name": "生猪期货",
        "icon": "🐷",
        "role": "生猪出栏与猪周期风向",
        "logic": "期货提前数周反映大厂与市场对猪价供需的预期，适合用来观察出栏与补栏节奏。",
        "per_jin_div": 2000.0,
        "jin_label": "约合活猪",
    },
    {
        "key": "C_FUT",
        "name": "玉米期货",
        "icon": "🌽",
        "role": "主粮产销与饲料主底座",
        "logic": "既关系主粮售粮行情，也是养殖饲料最核心的成本来源。",
        "per_jin_div": 2000.0,
        "jin_label": "约合",
    },
    {
        "key": "M_FUT",
        "name": "豆粕期货",
        "icon": "🫘",
        "role": "蛋白饲料成本风向",
        "logic": "受南美与北美大豆产区天气及进口节奏牵引，直接影响猪鸡牛饲料价。",
    },
    {
        "key": "UR_FUT",
        "name": "尿素期货",
        "icon": "🌱",
        "role": "化肥农资成本锚",
        "logic": "受煤炭与天然气原料及春耕秋肥需求驱动，提前映照氮肥农资价格方向。",
    },
    {
        "key": "JD_FUT",
        "name": "鸡蛋期货",
        "icon": "🥚",
        "role": "蛋鸡存栏与消费季节风向",
        "logic": "紧贴终端菜篮子与节日备货周期，对产销盈亏反应敏捷。",
        "per_jin_div": 1000.0,
        "jin_label": "约合",
    },
    {
        "key": "Y_FUT",
        "name": "豆油期货",
        "icon": "🫒",
        "role": "食用油与油料压榨风向",
        "logic": "与国际大豆供给和国内餐饮消费直接联动。",
    },
    {
        "key": "P_FUT",
        "name": "棕榈油期货",
        "icon": "🌴",
        "role": "国际植物油先行锚",
        "logic": "受东南亚主产区产量和出口政策影响，常带动国内油脂板块同步波动。",
    },
    {
        "key": "AP_FUT",
        "name": "苹果期货",
        "icon": "🍎",
        "role": "果品产销与冷库出货",
        "logic": "反映主产区天气、入库库存与节假日走货强弱。",
        "per_jin_div": 2000.0,
        "jin_label": "约合",
    },
    {
        "key": "CF_FUT",
        "name": "棉花期货",
        "icon": "☁️",
        "role": "经济作物与纺织上游",
        "logic": "综合反映产区单产预期、国储节奏及国内外纺织订单冷暖。",
    },
    {
        "key": "SR_FUT",
        "name": "白糖期货",
        "icon": "🍬",
        "role": "食糖榨季与外盘联动",
        "logic": "受国内产糖节奏与巴西、印度外盘糖价共同牵引。",
    },
    {
        "key": "ETF_159825.SZ",
        "fallback_keys": ("AGRI_ETF",),
        "name": "农业板块 ETF",
        "icon": "🌾",
        "role": "A股种业与养殖龙头温度",
        "logic": "汇集种业、饲料与大型养殖上市公司，反映资本市场对农业景气的整体定价。",
    },
)

_MACRO_LIFE_BOARD_SPECS: tuple[dict[str, Any], ...] = (
    {
        "key": "BRENT",
        "name": "国际布伦特原油",
        "icon": "⛽",
        "role": "全球能源与通胀总开关",
        "logic": "油价趋势直接牵动国内成品油、农机柴油、物流运费与化工原料成本。",
    },
    {
        "key": "SC_CRUDE",
        "name": "上海原油期货",
        "icon": "🛢️",
        "role": "国内能源化工定价中枢",
        "logic": "叠加国际油价与汇率变化，传导至国内炼化与成品油调价窗口。",
    },
    {
        "key": "PE_FUT",
        "fallback_keys": ("PP_FUT",),
        "name": "塑料 PE 期货",
        "icon": "🧪",
        "role": "农膜与包装塑料上游",
        "logic": "原油下游核心石化品，关系大棚膜、灌溉管材与日用塑料成本。",
    },
    {
        "key": "SH_AU",
        "fallback_keys": ("ETF_518880.SH", "XAU"),
        "name": "国内沪金",
        "icon": "🥇",
        "role": "避险保值与抗通胀锚",
        "logic": "地缘波动加大或降息周期临近时往往走强，是观察全球避险情绪的直观标尺。",
    },
    {
        "key": "CN10Y_ETF",
        "fallback_keys": ("ETF_511260.SH",),
        "name": "十年国债 ETF",
        "icon": "🏛️",
        "role": "国内无风险利率风向",
        "logic": "国债走强通常意味着市场利率下行、资金面偏宽松，稳健资产受青睐。",
    },
    {
        "key": "BANK_ETF",
        "fallback_keys": ("ETF_512800.SH",),
        "name": "银行红利 ETF",
        "icon": "🏦",
        "role": "高股息稳健底仓温度",
        "logic": "波动相对温和，常在市场震荡或防守阶段成为资金避风港。",
    },
    {
        "key": "RB_FUT",
        "name": "螺纹钢期货",
        "icon": "🏗️",
        "role": "基建与工地开工温度计",
        "logic": "反映国内基建与施工项目活跃度，也能侧面印证用工与实体需求。",
    },
    {
        "key": "SH_CU",
        "fallback_keys": ("LME_CU",),
        "name": "沪铜期货",
        "icon": "⚡",
        "role": "全球制造业景气晴雨表",
        "logic": "电网、家电、新能源与工业制造都离不开铜，常领先反映经济冷暖。",
    },
)

# Concise, dignified site navigation map ("去哪里看什么")
SITE_GUIDE_CARDS: tuple[dict[str, str], ...] = (
    {
        "id": "outlook",
        "icon": "🔭",
        "name": "宏观与趋势前瞻（当前页）",
        "href": "./outlook.html",
        "badge": "每日 2 分钟",
        "gets": "看清四根宏观支柱（利率、能源、农牧民生、避险情绪）、未来 1 天到 3 个月的趋势推演、农副与大宗周期位置及未来 7 日大事日程。",
        "best_for": "每天晨间或晚间浏览一次，把握大势方向与周期冷暖。",
    },
    {
        "id": "index",
        "icon": "🧭",
        "name": "双市场实时总览",
        "href": "./index.html",
        "badge": "盘面全景",
        "gets": "一眼看懂 A 股与美股当天天气、7 大宏观板块双周期罗盘、31 个行业冷暖色块与热点词云。",
        "best_for": "想查看具体行业今天涨跌、资金流向与消息面共振情况。",
    },
    {
        "id": "tracker",
        "icon": "🌍",
        "name": "世界宏观因果星图",
        "href": "./tracker.html",
        "badge": "因果传导",
        "gets": "用连线图把全球央行利率、汇率、地缘局势、油金大宗到股市行业的传导路径一次看清，支持按时间轴回放。",
        "best_for": "想知道“某条国际大新闻会一步步影响到哪个行业”。",
    },
    {
        "id": "chains",
        "icon": "🧬",
        "name": "深度产业链手册",
        "href": "./chains.html",
        "badge": "上下游拆解",
        "gets": "按上中下游拆解原油化工、黄金金属、新能源车、算力科技等核心产业链，看清谁掌握定价权、谁受成本影响。",
        "best_for": "想深入了解某条实体生意与上下游龙头的赚钱逻辑。",
    },
)

# Dignified, practical real-world channels & financial coordinates ("现实中从哪获取什么")
PRACTICAL_CHANNELS: tuple[dict[str, str], ...] = (
    {
        "group": "一手信息来源",
        "icon": "🏛️",
        "title": "官方政策与权威统计",
        "where": "中国政府网、中国人民银行、国家统计局、农业农村部、巨潮资讯网（本站已每日自动同步汇总）",
        "what": "第一时间核实降息降准、财政补贴、全国农产品批发监测价、物价 CPI 及上市公司正式公告，过滤转述失真。",
        "watch": "只以官方全文与实际落地数字为准，避免被剪辑标题带偏节奏。",
    },
    {
        "group": "实体经营先行锚",
        "icon": "🌾",
        "title": "大宗商品与农副期货价格",
        "where": "大连商品交易所（生猪/玉米/豆粕/豆油）、郑州商品交易所（尿素/棉花/白糖/苹果）、上海期货交易所（原油/金属）——本页已实时汇集",
        "what": "期货汇聚了全国贸易商、加工厂与大户对未来供需的集体定价，往往比现货集市提前数周反映涨跌拐点，是极佳的产销与备货参考标尺。",
        "watch": "把期货价格当作免费的“供需晴雨表”参考产销即可；期货交易自带高杠杆，实业参考与杠杆投机应严格分开。",
    },
    {
        "group": "实体稳健保障",
        "icon": "🛡️",
        "title": "政策性农业保险与正规涉农信贷",
        "where": "当地村委/合作社对接的政策性农险机构、国有银行及本地农商行官方网点（如惠农贴息周转工具、部分地区的“保险+期货”价格险）",
        "what": "用来对冲极端天气减产风险或主产农产品大幅跌价风险，以及在春耕、扩产周转时获取低成本合规资金。",
        "watch": "办理业务只走银行与持牌机构正规柜台或官方 App，核清条款与利率。",
    },
    {
        "group": "大类资产坐标",
        "icon": "💰",
        "title": "四大常见金融配置渠道对比",
        "where": "① 储蓄国债/银行定期（四大行、邮储、农商行，50万内受存款保险保障）；② 货币基金/活期现金管理；③ 银行积存金/标准投资金条/黄金ETF；④ 持牌券商宽基与行业指数ETF",
        "what": "四类渠道分别对应“保本吃息、灵活备用、避险抗通胀、分享产业成长”四种功能，收益潜力与价格波动同向匹配。",
        "watch": "先明确资金的使用期限与能承受的回撤，再选择匹配工具；只用长期闲余资金参与波动型资产。",
    },
)

# Concise, respectful glossary of 8 core macro terms (for optional quick reference)
CORE_MACRO_TERMS: tuple[dict[str, str], ...] = (
    {
        "term": "降息 / 降准（LPR）",
        "plain": "降低借钱利息或释放银行可贷资金。水放宽了，企业融资与居民借贷更轻松，通常对经济与股市偏暖。",
    },
    {
        "term": "CPI 与 PPI",
        "plain": "CPI 是居民日常消费物价（菜肉粮油衣食住行），PPI 是工厂出厂品价格。两者温和回升代表经济有活力，持续低迷说明需求偏弱。",
    },
    {
        "term": "社融与 M2",
        "plain": "衡量全社会新流向实体的资金总量。社融增速回升往往领先经济开工和股市回暖一到两个季度。",
    },
    {
        "term": "期货（先行价格）",
        "plain": "约定未来几个月交割的商品价格。它反映大资金与产业链对未来供需的预期，常比当下现货更早出现拐点。",
    },
    {
        "term": "ETF（指数基金）",
        "plain": "把一整个行业或大盘几十上百家公司打包成一只基金。相比单押一家公司，能大幅分散个股突发意外风险。",
    },
    {
        "term": "60 日位置分位",
        "plain": "看当前价格处在过去约三个月最高价与最低价之间的什么位置：低于 30% 属于相对低位区间，高于 75% 属于相对高位区间。",
    },
    {
        "term": "十年期美债收益率",
        "plain": "全球资金定价的“总锚”。它走高时全球资金成本变贵，对高估值科技股形成压制；回落时成长板块更容易舒展。",
    },
    {
        "term": "离岸人民币汇率",
        "plain": "1 美元能换多少人民币。数字变小代表人民币升值、外资更愿意流入中国资产；数字变大代表人民币偏弱。",
    },
)

# Calendar watch-point rules: map macro release keywords to concise trend guidance
_CALENDAR_WATCH_RULES: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(r"LPR|贷款市场报价|降息|降准|MLF|逆回购|央行利率", re.IGNORECASE),
        "央行利率",
        "关注利率是否下调：若下调则实体借贷成本减轻，对内需、红利及股市整体偏暖。",
    ),
    (
        re.compile(r"社融|社会融资|M2|新增人民币贷款|信贷", re.IGNORECASE),
        "资金松紧",
        "观察实体融资“活水”是否回暖：高于预期说明企业与居民借钱扩张意愿增强。",
    ),
    (
        re.compile(r"国民经济运行|GDP|工业增加值|社会消费品零售|社零|固定资产投资|PMI", re.IGNORECASE),
        "经济成色",
        "检验工业开工、消费与投资的真实成色：偏强利好顺周期，偏弱则强化后续稳增长政策预期。",
    ),
    (
        re.compile(r"CPI|PPI|通胀|PCE|物价", re.IGNORECASE),
        "物价通胀",
        "看物价是温和回升还是继续承压：直接关系民生消费感受、企业利润与货币宽松空间。",
    ),
    (
        re.compile(r"美联储|FOMC|联邦基金|鲍威尔|非农|初请失业|失业率|美债|Note|Bond", re.IGNORECASE),
        "海外利率",
        "牵动美元强弱与美债利率方向，进而影响黄金、大宗商品与隔夜科技股风险偏好。",
    ),
    (
        re.compile(r"解禁|减持", re.IGNORECASE),
        "筹码供给",
        "大额限售股解禁集中窗口，相关个股短期容易面临阶段性筹码消化压力。",
    ),
    (
        re.compile(r"财报|业绩", re.IGNORECASE),
        "龙头业绩",
        "科技与行业龙头财报常成为产业链上下游短期景气度的重要验金石。",
    ),
)

_REGULAR_CALENDAR_FALLBACK: tuple[dict[str, str], ...] = (
    {
        "date_label": "每月 9–10 日",
        "title": "中国 CPI / PPI 物价数据发布",
        "category": "物价通胀",
        "watch_point": "观察居民菜篮子消费物价与工业出厂价是温和回暖还是承压。",
    },
    {
        "date_label": "每月中旬",
        "title": "社融、M2 及国民经济运行数据",
        "category": "经济成色",
        "watch_point": "衡量实体资金是否充裕，以及消费、工业开工的真实强度。",
    },
    {
        "date_label": "每月 20 日",
        "title": "中国央行 LPR 贷款市场报价利率",
        "category": "央行利率",
        "watch_point": "直接关系企业贷款与房贷基准成本，决定国内流动性基调。",
    },
    {
        "date_label": "每 6 周一次",
        "title": "美联储 FOMC 议息会议与美国通胀就业数据",
        "category": "海外利率",
        "watch_point": "影响美元、国际黄金、原油定价以及全球股市风险偏好。",
    },
)

# News curation patterns (strictly filtering Apple tech from agri apples)
_APPLE_TECH_RE = re.compile(
    r"iPhone|iPad|MacBook|Apple|库克|苹果公司|苹果芯片|苹果手机|苹果手表|AirPods|Vision\s*Pro|iOS|macOS",
    re.IGNORECASE,
)
_AGRI_NEWS_RE = re.compile(
    r"农业农村部|农产品批发|菜篮子|生猪|猪价|猪肉|能繁母猪|玉米|大豆|豆粕|小麦|稻谷|粮食|春耕|秋粮|"
    r"化肥|尿素|钾肥|磷肥|农药|农资|饲料|畜牧|养殖|棉花|白糖|种业|高标准农田|农业保险|农机|三农|粮油",
    re.IGNORECASE,
)
_MACRO_NEWS_RE = re.compile(
    r"国务院|国常会|发改委|财政部|人民银行|中国央行|央行|LPR|降准|降息|社融|M2|GDP|CPI|PPI|PMI|"
    r"美联储|FOMC|美债|关税|汇率|人民币|以旧换新|促消费|国债|稳增长|补贴|补助",
    re.IGNORECASE,
)
_COMMODITY_NEWS_RE = re.compile(
    r"原油|布伦特|WTI|成品油|柴油|汽油|OPEC|黄金|金价|白银|铜价|沪铜|伦铜|煤炭|焦煤|螺纹钢|铁矿石|"
    r"塑料|聚丙烯|甲醇|纯碱|碳酸锂|大宗商品|期货主力",
    re.IGNORECASE,
)

# Plain-language rewrite hints for opaque macro_rotation reason labels
_SWING_PLAIN_LABEL: dict[str, str] = {
    "primary": "顺势留意",
    "watch": "温和向好",
    "neutral": "震荡观察",
    "avoid": "暂偏承压",
}

_PULSE_PLAIN_LABEL: dict[str, str] = {
    "strong": "热度居前",
    "watch": "温和活跃",
    "neutral": "平稳整理",
    "avoid": "短线承压",
}


def extract_moa_wholesale_from_text(
    text: str,
    *,
    captured_at: str = "",
    url: str = "",
) -> dict[str, Any] | None:
    """Deterministically parse official MOA daily 14:00 wholesale price notices from L0 text."""
    if not text or "农产品批发市场" not in text:
        return None
    m_pork = re.search(
        r"猪肉平均价格为\s*(\d+(?:\.\d+)?)\s*元/公斤(?:[，,]?\s*(比[^；;。\n【\]]{2,16}?(?:%|个点|持平)))?",
        text,
    )
    m_beef = re.search(
        r"牛肉\s*(\d+(?:\.\d+)?)\s*元/公斤(?:[，,]?\s*(比[^；;。\n【\]]{2,16}?(?:%|个点|持平)))?",
        text,
    )
    if not m_pork and not m_beef:
        return None

    m_idx = re.search(
        r"农产品批发价格200指数[”\"]?为\s*(\d+(?:\.\d+)?)(?:[，,]?\s*(比[^；;。\n【\]]{2,16}?(?:%|个点|持平)))?",
        text,
    )
    m_basket = re.search(
        r"菜篮子[”\"]?产品批发价格指数为\s*(\d+(?:\.\d+)?)(?:[，,]?\s*(比[^；;。\n【\]]{2,16}?(?:%|个点|持平)))?",
        text,
    )
    m_lamb = re.search(
        r"羊肉\s*(\d+(?:\.\d+)?)\s*元/公斤(?:[，,]?\s*(比[^；;。\n【\]]{2,16}?(?:%|个点|持平)))?",
        text,
    )
    m_egg = re.search(
        r"鸡蛋\s*(\d+(?:\.\d+)?)\s*元/公斤(?:[，,]?\s*(比[^；;。\n【\]]{2,16}?(?:%|个点|持平)))?",
        text,
    )

    data_date = captured_at[:10] if len(captured_at) >= 10 else now_utc8().strftime("%Y-%m-%d")

    def _kg_jin(m: re.Match[str] | None) -> tuple[float | None, float | None, str]:
        if not m:
            return None, None, ""
        kg = float(m.group(1))
        return round(kg, 2), round(kg / 2.0, 2), (m.group(2) or "").strip()

    pork_kg, pork_jin, pork_chg = _kg_jin(m_pork)
    beef_kg, beef_jin, beef_chg = _kg_jin(m_beef)
    lamb_kg, lamb_jin, lamb_chg = _kg_jin(m_lamb)
    egg_kg, egg_jin, egg_chg = _kg_jin(m_egg)

    return {
        "data_date": data_date,
        "captured_at": captured_at or now_utc8_iso(),
        "source_url": url or "https://scs.moa.gov.cn/scxxfb/",
        "source_name": "农业农村部每日14时全国批发监测",
        "index_200": round(float(m_idx.group(1)), 2) if m_idx else None,
        "index_200_chg": (m_idx.group(2) or "").strip() if m_idx else "",
        "basket_index": round(float(m_basket.group(1)), 2) if m_basket else None,
        "basket_chg": (m_basket.group(2) or "").strip() if m_basket else "",
        "pork_kg": pork_kg,
        "pork_jin": pork_jin,
        "pork_chg": pork_chg,
        "beef_kg": beef_kg,
        "beef_jin": beef_jin,
        "beef_chg": beef_chg,
        "lamb_kg": lamb_kg,
        "lamb_jin": lamb_jin,
        "lamb_chg": lamb_chg,
        "egg_kg": egg_kg,
        "egg_jin": egg_jin,
        "egg_chg": egg_chg,
    }


def extract_moa_wholesale_snapshot(
    store: JsonlArchiveStore,
    *,
    lh_fut_price: float | None = None,
    ref_date: str = "",
    lookback_days: int = 14,
) -> dict[str, Any] | None:
    """Scan local L0 archive for the latest official MOA daily wholesale price bulletin."""
    try:
        anchor = date.fromisoformat(ref_date[:10]) if len(ref_date) >= 10 else now_utc8().date()
    except ValueError:
        anchor = now_utc8().date()
    date_from = (anchor - timedelta(days=lookback_days)).isoformat()
    date_to = anchor.isoformat()

    events = sorted(
        store.iter_l0(date_from=date_from, date_to=date_to),
        key=lambda e: e.captured_at,
        reverse=True,
    )
    best: dict[str, Any] | None = None
    best_richness = -1
    for ev in events:
        blob = f"{ev.title} {ev.snippet}"
        parsed = extract_moa_wholesale_from_text(blob, captured_at=ev.captured_at, url=ev.url)
        if not parsed:
            continue
        richness = sum(
            1 for k in ("pork_kg", "beef_kg", "lamb_kg", "egg_kg", "index_200", "basket_index") if parsed.get(k) is not None
        )
        # Prefer the newest date; within the same date pick the most complete wire copy
        if best is None:
            best = parsed
            best_richness = richness
        elif parsed["data_date"] == best["data_date"] and richness > best_richness:
            best = parsed
            best_richness = richness
        elif parsed["data_date"] < best["data_date"]:
            break

    if best is None:
        return None

    if lh_fut_price is not None and lh_fut_price > 0:
        best["live_hog_jin"] = round(float(lh_fut_price) / 2000.0, 2)
    return best


def _resolve_quote_and_bars(
    quotes: dict[str, dict[str, Any]],
    price_history: dict[str, list[dict[str, Any]]],
    primary_key: str,
    fallback_keys: tuple[str, ...] = (),
) -> tuple[str, dict[str, Any] | None, list[dict[str, Any]]]:
    for key in (primary_key, *fallback_keys):
        q = quotes.get(key)
        bars = price_history.get(key) or []
        if isinstance(q, dict) and q.get("price") is not None:
            return key, q, bars
        if bars:
            last = bars[-1]
            prev = bars[-2] if len(bars) >= 2 else None
            c = last.get("c")
            if c is not None:
                pct = None
                if prev and prev.get("c"):
                    pct = round((float(c) - float(prev["c"])) / float(prev["c"]) * 100.0, 2)
                synth_q = {
                    "key": key,
                    "price": c,
                    "change_pct": pct,
                    "unit": "",
                    "trade_date": str(last.get("d") or ""),
                }
                return key, synth_q, bars
    return primary_key, None, []


def _compute_series_stats(
    bars: list[dict[str, Any]],
    live_price: float | None = None,
) -> dict[str, Any]:
    closes = [float(b["c"]) for b in bars if isinstance(b, dict) and b.get("c") is not None and float(b["c"]) > 0]
    if not closes and live_price is not None and live_price > 0:
        closes = [float(live_price)]
    if not closes:
        return {
            "chg_5d": None,
            "chg_20d": None,
            "pos_60d": None,
            "low_60d": None,
            "high_60d": None,
            "spark": [],
            "last_bar_date": "",
        }
    last_px = float(live_price) if (live_price is not None and live_price > 0) else closes[-1]

    def _ret(n: int) -> float | None:
        if len(closes) < n + 1:
            return None
        base = closes[-(n + 1)]
        if base <= 0:
            return None
        return round((last_px - base) / base * 100.0, 2)

    win60 = closes[-60:]
    lo = min(win60)
    hi = max(win60)
    pos60: float | None = None
    if len(win60) >= 5 and hi > lo:
        pos60 = round(max(0.0, min(100.0, (last_px - lo) / (hi - lo) * 100.0)), 1)
    elif len(win60) >= 5:
        pos60 = 50.0

    # Compact 36-point sparkline for crisp lightweight SVG
    spark_src = closes[-45:]
    decimals = 3 if last_px < 10 else (2 if last_px < 1000 else 1)
    spark = [round(x, decimals) for x in spark_src]
    last_bar_date = str(bars[-1].get("d") or "")[:10] if bars else ""
    return {
        "chg_5d": _ret(5),
        "chg_20d": _ret(20),
        "pos_60d": pos60,
        "low_60d": round(lo, decimals),
        "high_60d": round(hi, decimals),
        "spark": spark,
        "last_bar_date": last_bar_date,
    }


def _classify_cycle_state(
    pos_60d: float | None,
    chg_5d: float | None,
    chg_20d: float | None,
) -> tuple[str, str, str]:
    """Deterministically translate 60-day range percentile + 5d/20d trend into plain cycle status."""
    if pos_60d is None:
        if chg_5d is not None and chg_5d >= 1.5:
            return "短线走强", "up", "近期价格上行，建议结合上下游供需持续观察。"
        if chg_5d is not None and chg_5d <= -1.5:
            return "短线回落", "down", "近期价格有所回落，关注是否出现企稳迹象。"
        return "平稳运行", "neutral", "近期波动温和，整体保持区间整理。"

    c5 = float(chg_5d) if chg_5d is not None else 0.0
    c20 = float(chg_20d) if chg_20d is not None else 0.0

    if pos_60d <= 25.0:
        if c5 >= 1.0:
            return "低位企稳", "up", "处于近三个月偏低区间，近期出现止跌回暖信号。"
        return "低位磨底", "down", "处于近三个月偏低区间，向下空间相对受成本制约，仍在筑底阶段。"
    if pos_60d <= 40.0:
        if c5 >= 1.2 or c20 >= 2.0:
            return "偏低转暖", "up", "价格重心仍在三个月中下沿，短期动量有所回升。"
        return "偏低震荡", "neutral", "价格处在近三个月中下沿，整体偏温和整理。"
    if pos_60d >= 80.0:
        if c5 >= 1.5:
            return "高位强势", "warn", "已处在近三个月高位区间且短期涨幅较快，需防高位波动与获利回吐。"
        return "高位震荡", "warn", "价格位于近三个月高位区，高位换手常见，留意供需边际变化。"
    if pos_60d >= 65.0:
        if c20 >= 3.0 or c5 >= 1.0:
            return "中位偏强", "up", "价格运行在近三个月中上沿，趋势延续性较好。"
        return "中位整固", "neutral", "位于近三个月中上沿，短期进入横盘消化阶段。"

    if c5 >= 1.5 and c20 >= 0.0:
        return "中位偏强", "up", "处在近三个月中间位置，近期走强态势清晰。"
    if c5 <= -1.5 and c20 <= 0.0:
        return "中位偏弱", "down", "处在近三个月中间位置，近期略偏弱整理。"
    return "中位震荡", "neutral", "处在近三个月均衡中轴，涨跌节奏相对温和。"


def _is_date_stale(quote_date: str, ref_date: str, max_gap_days: int = 5) -> bool:
    if not quote_date or not ref_date:
        return False
    try:
        qd = date.fromisoformat(quote_date[:10])
        rd = date.fromisoformat(ref_date[:10])
        return (rd - qd).days > max_gap_days
    except ValueError:
        return False


def build_commodity_cycle_board(
    quotes: dict[str, dict[str, Any]],
    price_history: dict[str, list[dict[str, Any]]],
    *,
    ref_date: str = "",
) -> dict[str, Any]:
    """Build live agricultural & macro-life commodity cycle cards with 60-day range positions."""
    anchor_date = ref_date[:10] if len(ref_date) >= 10 else now_utc8().strftime("%Y-%m-%d")

    def _build_group(specs: tuple[dict[str, Any], ...]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for spec in specs:
            key, q, bars = _resolve_quote_and_bars(
                quotes,
                price_history,
                str(spec["key"]),
                tuple(spec.get("fallback_keys") or ()),
            )
            if q is None or q.get("price") is None:
                continue
            px = float(q["price"])
            chg_1d = round(float(q["change_pct"]), 2) if q.get("change_pct") is not None else None
            unit = str(q.get("unit") or "")
            q_date = str(q.get("trade_date") or str(q.get("as_of") or "")[:10])[:10]
            stats = _compute_series_stats(bars, live_price=px)
            if not q_date:
                q_date = stats["last_bar_date"]
            state_lbl, state_tone, state_note = _classify_cycle_state(
                stats["pos_60d"],
                stats["chg_5d"],
                stats["chg_20d"],
            )
            jin_price: float | None = None
            jin_text = ""
            per_jin_div = spec.get("per_jin_div")
            if per_jin_div and px > 0:
                jin_price = round(px / float(per_jin_div), 2)
                jin_text = f"{spec.get('jin_label', '约合')} {jin_price:.2f} 元/斤"

            rows.append(
                {
                    "key": key,
                    "icon": spec["icon"],
                    "name": spec["name"],
                    "role": spec["role"],
                    "logic": spec["logic"],
                    "price": px,
                    "unit": unit,
                    "jin_price": jin_price,
                    "jin_text": jin_text,
                    "chg_1d": chg_1d,
                    "chg_5d": stats["chg_5d"],
                    "chg_20d": stats["chg_20d"],
                    "pos_60d": stats["pos_60d"],
                    "low_60d": stats["low_60d"],
                    "high_60d": stats["high_60d"],
                    "spark": stats["spark"],
                    "as_of_date": q_date,
                    "is_stale": _is_date_stale(q_date, anchor_date, max_gap_days=5),
                    "cycle_state": state_lbl,
                    "cycle_tone": state_tone,
                    "cycle_note": state_note,
                }
            )
        return rows

    agri_items = _build_group(_AGRI_BOARD_SPECS)
    macro_items = _build_group(_MACRO_LIFE_BOARD_SPECS)
    return {
        "agri": agri_items,
        "macro_life": macro_items,
    }


def _fmt_signed(val: float | None, suffix: str = "%") -> str:
    if val is None:
        return "--"
    return f"{val:+.2f}{suffix}"


def _metric_chip(
    label: str,
    quotes: dict[str, dict[str, Any]],
    price_history: dict[str, list[dict[str, Any]]],
    primary_key: str,
    fallback_keys: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    key, q, bars = _resolve_quote_and_bars(quotes, price_history, primary_key, fallback_keys)
    if q is None or q.get("price") is None:
        return None
    px = float(q["price"])
    stats = _compute_series_stats(bars, live_price=px)
    return {
        "key": key,
        "label": label,
        "price": px,
        "unit": str(q.get("unit") or ""),
        "chg_1d": round(float(q["change_pct"]), 2) if q.get("change_pct") is not None else None,
        "chg_20d": stats["chg_20d"],
        "pos_60d": stats["pos_60d"],
    }


def build_four_macro_pillars(
    *,
    quotes: dict[str, dict[str, Any]],
    price_history: dict[str, list[dict[str, Any]]],
    macro_signals: dict[str, Any],
    moa_snapshot: dict[str, Any] | None,
    commodity_board: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build the 4 live Macro Trend Pillars: liquidity, energy/cost, real economy/agri, risk/gold."""
    # Pillar 1: Liquidity & Rates
    cn10y = _metric_chip("中国十年国债", quotes, price_history, "CN10Y_ETF", ("ETF_511260.SH",))
    us10y = _metric_chip("10Y美债利率", quotes, price_history, "US10Y")
    dxy = _metric_chip("美元指数", quotes, price_history, "DXY")
    cnh = _metric_chip("离岸人民币", quotes, price_history, "USDCNH")
    p1_metrics = [m for m in (cn10y, us10y, dxy, cnh) if m is not None]

    cn10y_20 = cn10y["chg_20d"] if cn10y else None
    us10y_px = us10y["price"] if us10y else None
    us10y_20 = us10y["chg_20d"] if us10y else None
    if us10y_px is not None and us10y_px >= 4.5 and (us10y_20 is None or us10y_20 >= 0):
        p1_status, p1_tone = "内松外紧", "warn"
        p1_verdict = (
            f"海外基准利率仍处 {us10y_px:.2f}% 偏高区间，压制全球高估值资产；"
            f"国内十年国债走势{'偏强' if (cn10y_20 or 0) >= 0 else '平稳'}，国内流动性环境相对友好。"
        )
    elif us10y_20 is not None and us10y_20 <= -2.0:
        p1_status, p1_tone = "资金趋松", "up"
        p1_verdict = "海外利率出现回落苗头，叠加国内平稳偏松的利率环境，整体资金面对股市与实业更为友好。"
    elif cn10y_20 is not None and cn10y_20 >= 0.5:
        p1_status, p1_tone = "国内偏松", "up"
        p1_verdict = "国内国债走强说明资金成本趋于下行，稳健红利与内需修复具备相对温和的货币土壤。"
    else:
        p1_status, p1_tone = "总体平稳", "neutral"
        p1_verdict = "中外利率与汇率整体保持区间拉锯，暂未出现急剧收紧，关注央行 LPR 与海外议息窗口。"

    # Pillar 2: Energy & Upstream Costs
    brent = _metric_chip("布伦特原油", quotes, price_history, "BRENT", ("WTI",))
    sc = _metric_chip("国内原油", quotes, price_history, "SC_CRUDE")
    pe = _metric_chip("塑料PE", quotes, price_history, "PE_FUT", ("PP_FUT",))
    ur = _metric_chip("尿素化肥", quotes, price_history, "UR_FUT")
    cu = _metric_chip("沪铜", quotes, price_history, "SH_CU", ("LME_CU",))
    p2_metrics = [m for m in (brent, sc, pe, ur or cu) if m is not None]

    brent_pos = brent["pos_60d"] if brent else None
    brent_20 = brent["chg_20d"] if brent else None
    if brent_pos is not None and brent_pos >= 72.0:
        p2_status, p2_tone = "成本偏高", "warn"
        p2_verdict = (
            f"国际原油处于近三个月偏高位（{brent_pos:.0f}%分位），"
            "成品油柴油、物流运费及塑料化工成本存在上行压力，利好上游油气资源而需留意中下游成本。"
        )
    elif brent_pos is not None and brent_pos <= 32.0:
        p2_status, p2_tone = "成本温和", "up"
        p2_verdict = (
            f"国际原油处在近三个月偏低位置（{brent_pos:.0f}%分位），"
            "燃油、农膜塑料及化工原料成本压力相对较轻，有利于实体制造与农业生产控本。"
        )
    elif brent_20 is not None and brent_20 >= 4.0:
        p2_status, p2_tone = "成本抬升", "warn"
        p2_verdict = f"近一个月原油上涨 {brent_20:+.1f}%，上游能源与石化原料趋于走强，需跟踪是否继续向终端物价传导。"
    else:
        p2_status, p2_tone = "成本可控", "neutral"
        p2_verdict = "原油与主要化工原料处在近三个月中轴震荡，尚未引发明显的输入性涨价压力。"

    # Pillar 3: Real Economy, Agriculture & Livelihood
    lh = _metric_chip("生猪期货", quotes, price_history, "LH_FUT")
    corn = _metric_chip("玉米期货", quotes, price_history, "C_FUT")
    meal = _metric_chip("豆粕饲料", quotes, price_history, "M_FUT")
    rb = _metric_chip("螺纹钢", quotes, price_history, "RB_FUT")
    p3_metrics = [m for m in (lh, corn, meal, rb) if m is not None]

    agri_list = commodity_board.get("agri") or []
    agri_positions = [float(x["pos_60d"]) for x in agri_list if x.get("pos_60d") is not None]
    avg_agri_pos = sum(agri_positions) / len(agri_positions) if agri_positions else None

    moa_bit = ""
    if moa_snapshot and moa_snapshot.get("pork_jin"):
        moa_bit = (
            f"农业农村部最新监测猪肉批发均价 {moa_snapshot['pork_jin']:.2f} 元/斤"
            f"（{moa_snapshot['pork_chg'] or '平稳'}）；"
        )
    if avg_agri_pos is not None and avg_agri_pos <= 38.0:
        p3_status, p3_tone = "农牧低位磨底", "neutral"
        p3_verdict = (
            f"{moa_bit}主要粮油畜牧期货整体位于近三个月偏低区间（均值 {avg_agri_pos:.0f}% 分位），"
            "下游物价温和，养殖与主粮更适合盯紧去产能与季节备货拐点。"
        )
    elif avg_agri_pos is not None and avg_agri_pos >= 68.0:
        p3_status, p3_tone = "农牧偏强景气", "up"
        p3_verdict = (
            f"{moa_bit}农副期货重心处于近三个月中上沿（均值 {avg_agri_pos:.0f}% 分位），"
            "景气度相对偏暖，顺势关注产销走货与库存变化。"
        )
    else:
        p3_status, p3_tone = "民生温和分化", "neutral"
        p3_verdict = (
            f"{moa_bit}粮油畜牧与基建钢材各自按供需节奏分化运行，整体物价与实体开工平稳。"
        )

    # Pillar 4: Risk Appetite & Safe Haven
    gold = _metric_chip("国内沪金", quotes, price_history, "SH_AU", ("XAU",))
    vix = _metric_chip("VIX恐慌度", quotes, price_history, "VIX")
    csi = _metric_chip("沪深300", quotes, price_history, "CSI300", ("SHCOMP",))
    ndx = _metric_chip("纳斯达克", quotes, price_history, "NDX", ("US_QQQ",))
    p4_metrics = [m for m in (gold, vix, csi, ndx) if m is not None]

    gate = macro_signals.get("us_risk_gate") or {}
    gate_level = str(gate.get("level") or "neutral")
    vix_px = vix["price"] if vix else None
    if gate_level == "risk_off" or (vix_px is not None and vix_px >= 26.0):
        p4_status, p4_tone = "避险升温", "down"
        p4_verdict = "海外波动率走高、避险情绪抬头，高弹性成长方向易受牵连，稳健红利与黄金的防守价值上升。"
    elif gate_level == "caution" or (vix_px is not None and vix_px >= 21.0):
        p4_status, p4_tone = "谨慎拉锯", "warn"
        p4_verdict = "海外波动有所放大，市场更看重低位安全边际与国内政策主线，不宜在情绪冲动时盲目追高。"
    elif gate_level == "tailwind":
        p4_status, p4_tone = "外盘顺风", "up"
        p4_verdict = "海外股市稳健偏暖、恐慌情绪可控，对国内权益市场与成长板块形成较好外部配合。"
    else:
        p4_status, p4_tone = "均衡观望", "neutral"
        p4_verdict = "海外波动与避险情绪均处常态区间，国内行情主要沿着自身政策与行业景气节奏展开。"

    return [
        {
            "id": "liquidity",
            "num": "01",
            "icon": "💧",
            "title": "资金与利率",
            "question": "先看“水”是变松还是变紧",
            "rule_method": "利率下行、国债走强意味着资金更充裕，实体与股市更有支撑；美债利率与美元走强则容易抽紧全球流动性。",
            "status": p1_status,
            "tone": p1_tone,
            "verdict": p1_verdict,
            "metrics": p1_metrics,
        },
        {
            "id": "cost",
            "num": "02",
            "icon": "⛽",
            "title": "能源与上游成本",
            "question": "再看柴油、农资与工业原料贵不贵",
            "rule_method": "原油与石化原料是百业成本底座：低位温和利于减负，连续冲高会抬升农机柴油、大棚膜与物流费用。",
            "status": p2_status,
            "tone": p2_tone,
            "verdict": p2_verdict,
            "metrics": p2_metrics,
        },
        {
            "id": "livelihood",
            "num": "03",
            "icon": "🌾",
            "title": "实体、农牧与民生",
            "question": "三看菜篮子、粮猪与工地开工",
            "rule_method": "农副期货常提前数周反映供需拐点，螺纹钢与铜反映基建工厂订单——它们最贴近真实生活与经营温度。",
            "status": p3_status,
            "tone": p3_tone,
            "verdict": p3_verdict,
            "metrics": p3_metrics,
        },
        {
            "id": "sentiment",
            "num": "04",
            "icon": "⚖️",
            "title": "避险与风险偏好",
            "question": "四看资金是在求稳还是敢进攻",
            "rule_method": "黄金走强、恐慌指数(VIX)升高说明市场偏向避险防守；外盘与大盘平稳共振则代表风险偏好回升。",
            "status": p4_status,
            "tone": p4_tone,
            "verdict": p4_verdict,
            "metrics": p4_metrics,
        },
    ]


def parse_upcoming_calendar_entries(
    pairs: list[tuple[L0Event, L1Fact | None]],
    *,
    max_items: int = 8,
) -> dict[str, Any]:
    """Parse structured upcoming 7-day macro calendar items into plain watch-point entries."""
    entries: list[dict[str, str]] = []
    seen_titles: set[str] = set()

    # Sort newest captured first so latest daily snapshot wins
    struct_pairs = sorted(
        (
            (ev, f)
            for ev, f in pairs
            if f is not None and not f.is_noise and f.model_version == STRUCT_MODEL_VERSION
        ),
        key=lambda p: p[0].captured_at,
        reverse=True,
    )

    def _match_watch(text: str) -> tuple[str, str]:
        for pat, cat, tip in _CALENDAR_WATCH_RULES:
            if pat.search(text):
                return cat, tip
        return "宏观日程", "关注公布值与市场预期之间的差异，预期差越大对相关资产影响越明显。"

    def _clean_dup_country(txt: str) -> str:
        return re.sub(r"^(中国|美国|欧元区|日本|英国)\1+", r"\1", txt.strip())

    def _trim_clean(txt: str, limit: int = 96) -> str:
        s = txt.strip()
        if len(s) <= limit:
            return s
        cut = s[:limit]
        for sep in ("；", "。", "，", ";", ","):
            pos = cut.rfind(sep)
            if pos >= int(limit * 0.55):
                return cut[:pos].rstrip("，,；;：:")
        return cut.rstrip("，,；;：:（(") + "…"

    primary_entries: list[dict[str, str]] = []
    secondary_entries: list[dict[str, str]] = []
    cal_parsed = False
    for ev, fact in struct_pairs:
        kind = fact_kind_from_url(ev.url)
        if kind == "macro_calendar" and not cal_parsed:
            cal_parsed = True
            raw_parts = [p.strip() for p in re.split(r"[；;]+", ev.snippet or "") if p.strip()]
            for part in raw_parts:
                m = re.match(r"^(\d{2}-\d{2}(?:\s+\d{2}:\d{2})?)\s+(.+)$", part)
                if m:
                    dt_lbl = m.group(1).strip()
                    title = _clean_dup_country(m.group(2))
                else:
                    dt_lbl = ev.captured_at[5:10]
                    title = _clean_dup_country(part)
                if not title or title in seen_titles:
                    continue
                seen_titles.add(title)
                cat, tip = _match_watch(title)
                primary_entries.append(
                    {
                        "date_label": dt_lbl,
                        "title": _trim_clean(title, 96),
                        "category": cat,
                        "watch_point": tip,
                        "url": ev.url,
                    }
                )
        elif kind in ("treasury_auction", "unlock_calendar") and len(secondary_entries) < 3:
            title = (fact.fact_summary or ev.title).strip()
            if not title or title in seen_titles:
                continue
            seen_titles.add(title)
            cat, tip = _match_watch(title)
            secondary_entries.append(
                {
                    "date_label": ev.captured_at[5:10],
                    "title": _trim_clean(title, 96),
                    "category": cat,
                    "watch_point": tip,
                    "url": ev.url,
                }
            )

    entries = [*primary_entries, *secondary_entries]
    if entries:
        return {
            "is_live": True,
            "items": entries[:max_items],
        }
    return {
        "is_live": False,
        "items": list(_REGULAR_CALENDAR_FALLBACK),
    }


def _clean_reason_text(reason: str) -> str:
    """Make macro_rotation attribution lines concise and intuitive without raw formula scores."""
    s = str(reason or "").strip()
    s = re.sub(r"\([^)]*(?:分|z=|idx=)[^)]*\)", "", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s[:90]


def build_three_horizon_outlook(
    *,
    briefing: dict[str, Any],
    macro_signals: dict[str, Any],
    commodity_board: dict[str, Any],
    calendar_info: dict[str, Any],
) -> dict[str, Any]:
    """Build deterministic Short (1-3d), Medium (1-2w), and Cycle (1-3m) trend deduction views."""
    gate = macro_signals.get("us_risk_gate") or {}
    rows = list(macro_signals.get("super_sectors") or [])

    # 1. Short-term (1-3 days)
    pulse_sorted = sorted(rows, key=lambda r: -float(r.get("pulse_score") or 0.0))
    focus_short: list[dict[str, Any]] = []
    for r in pulse_sorted[:3]:
        if float(r.get("pulse_score") or 0.0) < 6.0 and len(focus_short) >= 2:
            break
        ev0 = (r.get("top_events") or [{}])[0]
        focus_short.append(
            {
                "id": r["id"],
                "icon": r["icon"],
                "name": r["name"],
                "plain": r["plain"],
                "etf_name": r.get("primary_etf_name") or "",
                "etf_1d": r.get("etf_1d"),
                "etf_5d": r.get("etf_5d"),
                "pos_60d": r.get("pos_60d"),
                "crowded": bool(r.get("crowded")),
                "tier_label": _PULSE_PLAIN_LABEL.get(str(r.get("pulse_tier") or "neutral"), "平稳整理"),
                "tone": str(r.get("pulse_tone") or "neutral"),
                "lead": str(ev0.get("summary") or "")[:64],
            }
        )

    caution_short: list[dict[str, Any]] = []
    for r in rows:
        p_score = float(r.get("pulse_score") or 0.0)
        if p_score <= -10.0 or bool(r.get("crowded")):
            reason = (
                f"近 5 日已涨 {r['etf_5d']:+.1f}%，短期节奏偏快，追高容错率降低。"
                if r.get("crowded") and r.get("etf_5d") is not None
                else "近期消息面偏冷或受外盘压制，宜保持耐心等待企稳信号。"
            )
            caution_short.append(
                {
                    "id": r["id"],
                    "icon": r["icon"],
                    "name": r["name"],
                    "tag": "短期涨幅偏快" if r.get("crowded") else "消息偏冷承压",
                    "reason": reason,
                }
            )

    gate_level = str(gate.get("level") or "neutral")
    gate_plain_map = {
        "tailwind": "外盘顺风配合，国内主线更容易延续。",
        "neutral": "外盘总体平稳分化，国内行情主要按自身节奏走。",
        "caution": "外盘略显逆风，高弹性方向易有反复，宜重低位轻追高。",
        "risk_off": "海外避险警报亮起，短线宜重防守、严控追高冲动。",
    }
    short_verdict = (
        f"{gate_plain_map.get(gate_level, gate_plain_map['neutral'])}"
        + (
            f" 眼下关注度相对靠前的方向在{'与'.join('「' + x['name'] + '」' for x in focus_short[:2])}。"
            if focus_short
            else " 当前各方向热度接近，盘面偏向温和轮动。"
        )
    )

    # 2. Medium-term (1-2 weeks)
    swing_sorted = sorted(rows, key=lambda r: (-float(r.get("swing_score") or 0.0), -float(r.get("combined_score") or 0.0)))
    medium_sectors: list[dict[str, Any]] = []
    for r in swing_sorted:
        stier = str(r.get("swing_tier") or "neutral")
        pos60 = r.get("pos_60d")
        if stier in ("primary", "watch") and pos60 is not None and float(pos60) <= 42.0:
            plain_tag = "低位转暖"
        elif bool(r.get("crowded")) or (pos60 is not None and float(pos60) >= 82.0):
            plain_tag = "高位防波动"
        else:
            plain_tag = _SWING_PLAIN_LABEL.get(stier, "震荡观察")
        ev0 = (r.get("top_events") or [{}])[0]
        medium_sectors.append(
            {
                "id": r["id"],
                "icon": r["icon"],
                "name": r["name"],
                "plain": r["plain"],
                "etf_name": r.get("primary_etf_name") or "",
                "primary_etf": r.get("primary_etf") or "",
                "etf_1d": r.get("etf_1d"),
                "etf_5d": r.get("etf_5d"),
                "pos_60d": pos60,
                "pos_label": str(r.get("pos_label") or ""),
                "swing_tier": stier,
                "swing_tone": str(r.get("swing_tone") or "neutral"),
                "plain_tag": plain_tag,
                "reasons": [_clean_reason_text(x) for x in (r.get("reasons") or [])[:2] if _clean_reason_text(x)],
                "top_event": str(ev0.get("summary") or "")[:68],
                "chains": list((r.get("chains") or [])[:2]),
            }
        )

    top_med_names = [
        s["name"]
        for s in medium_sectors
        if s["swing_tier"] in ("primary", "watch")
    ][:2]
    low_pos_names = [
        s["name"]
        for s in medium_sectors
        if s["pos_60d"] is not None and float(s["pos_60d"]) <= 40.0
    ][:2]
    if top_med_names:
        med_joined = "与".join(f"「{n}」" for n in top_med_names)
        med_verdict = f"未来一两周维度，趋势与位置配合相对占优的方向在{med_joined}"
        if low_pos_names and set(low_pos_names) == set(top_med_names):
            med_verdict += "，且均处在近三个月相对偏低区间，赔率更具缓冲。"
        elif low_pos_names:
            low_joined = "与".join(f"「{n}」" for n in low_pos_names)
            med_verdict += f"；其中{low_joined}处在近三个月相对偏低区间，赔率更具缓冲。"
        else:
            med_verdict += "，可重点跟踪后续政策与实盘量价是否持续印证。"
    else:
        med_verdict = "未来一两周各主要大类暂未形成一边倒主线，整体偏向箱体轮动，宜盯紧位置偏低且消息逐步回暖的方向。"

    # 3. Cycle horizon (1-3 months)
    all_commodities = [*(commodity_board.get("agri") or []), *(commodity_board.get("macro_life") or [])]
    low_zone = sorted(
        [c for c in all_commodities if c.get("pos_60d") is not None and float(c["pos_60d"]) <= 35.0],
        key=lambda c: float(c["pos_60d"]),
    )[:5]
    high_zone = sorted(
        [c for c in all_commodities if c.get("pos_60d") is not None and float(c["pos_60d"]) >= 70.0],
        key=lambda c: -float(c["pos_60d"]),
    )[:5]

    cycle_bits: list[str] = []
    if low_zone:
        cycle_bits.append(
            "近三个月处于相对低位区间的品种包括："
            + "、".join(f"{c['name']}({c['pos_60d']:.0f}%分位)" for c in low_zone[:4])
            + "——低位往往接近成本线支撑，重点跟踪去库存与供需回暖拐点。"
        )
    if high_zone:
        cycle_bits.append(
            "处于相对高位区间的品种包括："
            + "、".join(f"{c['name']}({c['pos_60d']:.0f}%分位)" for c in high_zone[:4])
            + "——高位弹性放大的同时回撤风险同步增加，宜顺势分批评估。"
        )
    if not cycle_bits:
        cycle_bits.append("主要大宗与农副商品目前大多位于近三个月中轴附近，可结合下方未来日程窗口观察下一波供需驱动。")

    return {
        "short_term": {
            "title": "近期 1～3 天 · 看催化与外盘节奏",
            "method": "短线波动主要看三件事：① 隔夜海外市场是顺风还是逆风；② 当天有没有真金白银的政策、涨价或业绩催化；③ 过去 5 天是否已经涨得太急——连涨之后往往容易震荡消化。",
            "gate_label": str(gate.get("label") or "海外平稳分化"),
            "gate_tone": str(gate.get("tone") or "info"),
            "gate_tape": str(gate.get("tape_line") or ""),
            "verdict": short_verdict,
            "focus_list": focus_short,
            "caution_list": caution_short[:3],
        },
        "medium_term": {
            "title": "中期 1～2 周 · 看位置高低与板块轮动",
            "method": "单日消息消化之后，决定一两周走势的核心是“位置赔率”：处在近三个月低位且利好持续累积的方向，向上空间更从容；高位反复放消息却滞涨的方向，需要留一份警惕。",
            "verdict": med_verdict,
            "sectors": medium_sectors,
        },
        "long_cycle": {
            "title": "周期 1～3 个月 · 看供需拐点与关键日程",
            "method": "判断更长一段时间的走向，重在把握三个慢变量：① 价格处于历史周期的底部还是顶部；② 利率与财政政策是否转向发力；③ 重要统计数据与议息会议前后往往是趋势切换窗口。",
            "verdict": " ".join(cycle_bits),
            "low_zone": [
                {"name": c["name"], "icon": c["icon"], "pos_60d": c["pos_60d"], "cycle_state": c["cycle_state"], "price": c["price"], "unit": c["unit"], "jin_text": c["jin_text"]}
                for c in low_zone
            ],
            "high_zone": [
                {"name": c["name"], "icon": c["icon"], "pos_60d": c["pos_60d"], "cycle_state": c["cycle_state"], "price": c["price"], "unit": c["unit"], "jin_text": c["jin_text"]}
                for c in high_zone
            ],
            "calendar": calendar_info,
        },
        "cn_weather": briefing.get("cn_weather") or {},
        "us_weather": briefing.get("us_weather") or {},
    }


def _normalize_news_key(text: str) -> str:
    cleaned = re.sub(r"[\s\W_]+", "", str(text or "").lower())
    return cleaned[:24]


def _char_bigrams(text: str) -> set[str]:
    s = re.sub(r"[\s\W_]+", "", str(text or "").lower())
    if len(s) < 2:
        return {s} if s else set()
    return {s[i : i + 2] for i in range(len(s) - 1)}


def curate_practical_news(
    pairs: list[tuple[L0Event, L1Fact | None]],
    *,
    target_date: str,
    lookback_days: int = 4,
    max_per_bucket: int = 8,
) -> dict[str, Any]:
    """Curate deduplicated, high-signal practical news across agri, macro, commodity, and market."""
    try:
        anchor = date.fromisoformat(target_date[:10])
        min_date = (anchor - timedelta(days=lookback_days)).isoformat()
    except ValueError:
        min_date = ""

    candidates: list[tuple[float, str, L0Event, L1Fact]] = []
    seen_ids: set[str] = set()

    for ev, fact in pairs:
        if fact is None or fact.is_noise or ev.event_id in seen_ids:
            continue
        seen_ids.add(ev.event_id)
        d_str = ev.date_shard()
        if min_date and d_str < min_date:
            continue
        # Skip internal structured calendar summaries (rendered in calendar section instead)
        if fact.model_version == STRUCT_MODEL_VERSION:
            kind = fact_kind_from_url(ev.url)
            if kind in ("macro_calendar", "unlock_calendar", "earnings_calendar_us"):
                continue
        summary = (fact.fact_summary or ev.title).strip()
        if len(summary) < 8:
            continue
        blob = f"{summary} {ev.title} {ev.snippet}"
        if (
            is_non_financial_local_incident(blob)
            or is_non_market_entertainment_noise(blob)
            or is_routine_it_patch_or_recovery(blob)
        ):
            continue

        secs = set(fact.sectors or [])
        bucket = ""
        is_apple_tech = bool(_APPLE_TECH_RE.search(blob))
        is_agri_text = bool(_AGRI_NEWS_RE.search(blob)) and not is_apple_tech
        if is_agri_text or ("农林牧渔" in secs and not is_apple_tech and fact.impact_scope != "company"):
            bucket = "agri"
        elif _COMMODITY_NEWS_RE.search(blob) and (
            fact.impact_scope in ("macro", "industry") or fact.model_version == STRUCT_MODEL_VERSION
        ):
            bucket = "commodity"
        elif _MACRO_NEWS_RE.search(blob) and fact.impact_scope in ("macro", "industry"):
            bucket = "macro"
        elif fact.is_unexpected and fact.impact_scope in ("macro", "industry") and fact.confirmation_level in ("official", "media_reported"):
            bucket = "market"
        else:
            continue

        score = 10.0
        if d_str == target_date[:10]:
            score += 8.0
        if fact.confirmation_level == "official":
            score += 6.0
        if fact.is_unexpected:
            score += 5.0
        if fact.impact_scope == "macro":
            score += 5.0
        elif fact.impact_scope == "industry":
            score += 3.5
        elif fact.impact_scope == "company":
            score -= 7.0
        # Penalize routine individual-stock shareholder reduction/freeze notices on macro outlook page
        if re.search(r"减持|轮候冻结|质押|大宗交易|解禁", summary):
            score -= 8.0
        # Boost official domestic agricultural policy / wholesale bulletins in agri bucket
        if bucket == "agri" and re.search(r"农业农村部|财政部|中央财政|农产品批发|菜篮子|粮食|春耕|畜牧|生猪|玉米|化肥", summary):
            score += 7.0
        # Boost CN/US core macro over minor foreign country sub-releases
        if bucket == "macro" and re.search(r"中国|国务院|财政部|央行|统计局|美联储|美国|人民币|LPR|社融|消费税", summary):
            score += 5.0
        if fact.key_numbers:
            score += 2.0
        tier_rank = source_tier_rank(ev.source)
        score += (2 - tier_rank) * 2.5
        # Slightly prefer Chinese summaries for readability
        if re.search(r"[\u4e00-\u9fff]", summary):
            score += 3.0
        candidates.append((score, bucket, ev, fact))

    candidates.sort(key=lambda item: (item[0], item[2].captured_at), reverse=True)

    buckets: dict[str, list[dict[str, Any]]] = {"agri": [], "macro": [], "commodity": [], "market": []}
    seen_prefixes: set[str] = set()
    seen_bigrams: list[set[str]] = []

    pol_zh = {"positive": "偏暖", "negative": "承压", "mixed": "多空交织", "neutral": "中性"}

    for _score, bucket, ev, fact in candidates:
        if all(len(v) >= max_per_bucket for v in buckets.values()):
            break
        if len(buckets[bucket]) >= max_per_bucket:
            continue
        summary = (fact.fact_summary or ev.title).strip()
        prefix = _normalize_news_key(summary)
        if not prefix or prefix in seen_prefixes:
            continue
        bg = _char_bigrams(summary)
        is_dup = False
        for prev_bg in seen_bigrams:
            if bg and prev_bg:
                overlap = len(bg & prev_bg) / max(1, min(len(bg), len(prev_bg)))
                if overlap >= 0.45:
                    is_dup = True
                    break
        if is_dup:
            continue
        seen_prefixes.add(prefix)
        seen_bigrams.append(bg)

        cap = str(ev.captured_at or "")
        buckets[bucket].append(
            {
                "event_id": ev.event_id,
                "bucket": bucket,
                "summary": summary[:110],
                "url": ev.url,
                "source_tier": source_tier_label(ev.source),
                "polarity": fact.fact_polarity or "neutral",
                "polarity_zh": pol_zh.get(fact.fact_polarity or "neutral", "中性"),
                "is_unexpected": bool(fact.is_unexpected),
                "key_numbers": list((fact.key_numbers or [])[:3]),
                "time": cap[5:16].replace("T", " ") if len(cap) >= 16 else cap[:10],
            }
        )

    # Merged "all" view balanced across the 4 buckets
    merged: list[dict[str, Any]] = []
    for i in range(max_per_bucket):
        for bk in ("agri", "macro", "commodity", "market"):
            if i < len(buckets[bk]):
                merged.append(buckets[bk][i])
    return {
        "all": merged[:14],
        "agri": buckets["agri"],
        "macro": buckets["macro"],
        "commodity": buckets["commodity"],
        "market": buckets["market"],
    }


def build_outlook_page(
    store: JsonlArchiveStore,
    *,
    sector_map: SectorMap | None = None,
    rules_path: Path | None = None,
    precomputed: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate standalone zero-CDN Macro & Trend Outlook page (`views/outlook.html` & `docs/outlook.html`)."""
    store = ReadOnlyCachedStore.wrap(store)
    smap = sector_map or SectorMap.load()
    generated_at = now_utc8_iso()

    if precomputed is not None:
        latest_date = str(precomputed.get("latest_date") or generated_at[:10])
        raw_quotes = precomputed.get("quotes") or {}
        price_history = precomputed.get("price_history") or {}
        briefing = precomputed.get("briefing") or {}
        macro_signals = precomputed.get("macro_signals") or {}
        recent_pairs = list(precomputed.get("recent_pairs") or [])
    else:
        rules = load_sentiment_rules(rules_path)
        lookback_days = int(rules.get("freshness", {}).get("rolling_lookback_days", 14))
        all_dates = sorted(store.list_dates("l0"), reverse=True)
        latest_date = all_dates[0] if all_dates else generated_at[:10]

        earliest_win = (date.fromisoformat(latest_date) - timedelta(days=lookback_days + 2)).isoformat()
        earliest_base = (date.fromisoformat(latest_date) - timedelta(days=34)).isoformat()
        l0_base = list(store.iter_l0(date_from=earliest_base, date_to=latest_date))
        l1_base = {f.event_id: f for f in store.iter_l1(date_from=earliest_base, date_to=latest_date)}
        base_pairs = [(ev, l1_base.get(ev.event_id)) for ev in l0_base]
        recent_pairs = [(ev, f) for ev, f in base_pairs if ev.date_shard() >= earliest_win]

        raw_quotes = load_macro_quotes_snapshot(store)
        price_history = load_price_history_snapshot(store)

        spec = build_session_window_spec(
            date_str=latest_date,
            window="rolling",
            lookback_days=lookback_days,
        )
        win_pairs = filter_pairs_for_window(recent_pairs, spec)
        snap = compute_market_sentiment(
            pairs=win_pairs,
            date_str=latest_date,
            window="rolling",
            rules_path=rules_path,
            sector_map=smap,
            as_of_utc8=spec.as_of_utc8,
            apply_decay=spec.apply_decay,
            target_session_label=spec.target_session_label,
            price_history=price_history,
            quotes=raw_quotes,
        )
        imp = build_market_impact_report(
            store=store,
            snapshot=snap,
            quotes=raw_quotes,
            price_history=price_history,
            sector_map=smap,
            l0_events=[ev for ev, _ in recent_pairs],
            l1_facts=l1_base,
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
            for r in imp.get("sector_alignment", [])
        }
        try:
            from event_radar.path_tracker import discover_tracker_rule_files, load_tracker_rules

            chain_cfgs = [load_tracker_rules(p) for p in discover_tracker_rule_files()]
        except Exception:
            chain_cfgs = []

        dm_full = build_dual_market_summary(
            pairs=win_pairs,
            cn_snapshot=snap,
            quotes=raw_quotes,
            price_history=price_history,
            etf_lookup=etf_lookup,
            chain_cfgs=chain_cfgs,
            as_of_utc8=spec.as_of_utc8,
            apply_decay=spec.apply_decay,
            rules_path=rules_path,
        )
        cached_polish = load_cached_daily_brief(store, latest_date)
        briefing = build_plain_briefing(
            dual_market=dm_full,
            snapshot=snap,
            quotes=raw_quotes,
            impact_report=imp,
            date_str=latest_date,
            window="rolling",
            cached_polish=cached_polish,
        )
        day_baselines = compute_sector_heat_baselines(base_pairs, target_date=latest_date, sector_map=smap)
        l2_all = list(store.iter_l2())
        macro_signals = build_macro_sector_signals(
            dual_market=dm_full,
            quotes=raw_quotes,
            price_history=price_history,
            heat_baselines=day_baselines,
            l2_records=l2_all,
            chain_cfgs=chain_cfgs,
            sector_map=smap,
            date_str=latest_date,
        )

    lh_q = raw_quotes.get("LH_FUT") if isinstance(raw_quotes, dict) else None
    lh_px = float(lh_q["price"]) if isinstance(lh_q, dict) and lh_q.get("price") is not None else None
    moa_snapshot = extract_moa_wholesale_snapshot(
        store,
        lh_fut_price=lh_px,
        ref_date=latest_date,
    )
    commodity_board = build_commodity_cycle_board(
        raw_quotes,
        price_history,
        ref_date=latest_date,
    )
    pillars = build_four_macro_pillars(
        quotes=raw_quotes,
        price_history=price_history,
        macro_signals=macro_signals,
        moa_snapshot=moa_snapshot,
        commodity_board=commodity_board,
    )
    calendar_info = parse_upcoming_calendar_entries(recent_pairs, max_items=8)
    horizons = build_three_horizon_outlook(
        briefing=briefing,
        macro_signals=macro_signals,
        commodity_board=commodity_board,
        calendar_info=calendar_info,
    )
    news_feed = curate_practical_news(recent_pairs, target_date=latest_date, lookback_days=4)

    payload: dict[str, Any] = {
        "schema_version": _OUTLOOK_SCHEMA_VERSION,
        "generated_at": generated_at,
        "date": latest_date,
        "briefing": {
            "cn_weather": briefing.get("cn_weather") or {},
            "us_weather": briefing.get("us_weather") or {},
            "summary": briefing.get("active_summary") or briefing.get("rule_one_liner") or "",
            "rule_summary": briefing.get("rule_one_liner") or "",
            "takeaways": list((briefing.get("takeaways") or [])[:3]),
            "disclaimer": "本页基于公开实时行情、官方统计公报与确定性规则自动整理，供观察宏观趋势参考，不构成任何具体买卖建议。",
        },
        "pillars": pillars,
        "horizons": horizons,
        "moa": moa_snapshot,
        "commodities": commodity_board,
        "news": news_feed,
        "site_guide": list(SITE_GUIDE_CARDS),
        "channels": list(PRACTICAL_CHANNELS),
        "terms": list(CORE_MACRO_TERMS),
    }

    template = _load_template("outlook.html")
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html_content = template.replace("__OUTLOOK_DATA__", blob)

    store.guard.assert_clean(html_content, context="outlook_html")

    views_path = store.data_dir / "views" / "outlook.html"
    docs_path = store.data_dir / "docs" / "outlook.html"
    for target in (views_path, docs_path):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(html_content, encoding="utf-8")

    return {
        "views_html": str(views_path),
        "pages_html": str(docs_path),
        "latest_date": latest_date,
        "moa_has_live": moa_snapshot is not None,
        "agri_items": len(commodity_board.get("agri") or []),
        "macro_items": len(commodity_board.get("macro_life") or []),
        "calendar_is_live": bool(calendar_info.get("is_live")),
        "calendar_count": len(calendar_info.get("items") or []),
        "news_count": len(news_feed.get("all") or []),
        "html_bytes": len(html_content.encode("utf-8")),
    }
