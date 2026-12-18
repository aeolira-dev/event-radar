"""Zero-LLM Macroeconomics Study Guide & Live Trend Outlook Generator (`views/outlook.html` & `docs/outlook.html`).

Derives a calm, mobile-first, jargon-free macroeconomics learning & live trend-deduction page
strictly from immutable `data/l0 + data/l1` JSONL archives and live `views/quotes.json` /
`views/price_history.json`:
- 100% deterministic, zero LLM calls, zero third-party runtime dependencies, zero external CDN.
- Strictly Point-in-Time & Live-First: zero hardcoded static prices, rates, or stale market views.
- Strictly non-advisory: pairs timeless macroeconomic principles (4 macro pillars, 5 transmission
  chains, 4-stage macro cycle clock, 3-horizon forecasting methodology, 12 core concepts) with
  today's live global & China market readings.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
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
from event_radar.magnitude import is_frontier_tech_milestone, is_frontier_tech_topic
from event_radar.models import L0Event, L1Fact, now_utc8, now_utc8_iso, parse_iso_utc8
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
from event_radar.sessions import (
    build_continuous_checkpoint_spec,
    filter_pairs_for_window,
    is_fresh_for_trading_day,
    resolve_continuous_lookback_days,
)
from event_radar.sources.structured import STRUCT_MODEL_VERSION, fact_kind_from_url
from event_radar.storage import JsonlArchiveStore, ReadOnlyCachedStore
from event_radar.templates import load_template as _load_template

_OUTLOOK_SCHEMA_VERSION = "outlook-v2"

# ---------------------------------------------------------------------------
# Curated Global & China Macro Asset Anchors (NO hardcoded prices — all live)
# ---------------------------------------------------------------------------

_EQUITY_ASSET_SPECS: tuple[dict[str, Any], ...] = (
    {
        "key": "CSI300",
        "fallback_keys": ("ETF_510300.SH",),
        "name": "沪深300",
        "icon": "🇨🇳",
        "role": "A股核心大盘总温度计",
        "logic": "代表沪深两市规模最大、最具代表性的 300 家核心企业，直接反映国内大盘与机构资金方向。",
    },
    {
        "key": "CSI1000",
        "fallback_keys": ("CSI500",),
        "name": "中证1000",
        "icon": "📈",
        "role": "A股中小盘与风险偏好风向",
        "logic": "相对沪深300弹性更大：中证1000跑赢说明市场活跃、资金敢进攻；走弱说明资金偏保守。",
    },
    {
        "key": "HSTECH",
        "fallback_keys": ("ETF_513180.SH", "HSI"),
        "name": "恒生科技",
        "icon": "🇭🇰",
        "role": "外资看中国资产的灵敏窗口",
        "logic": "汇聚中国互联网与科技龙头，同时受国内基本面与海外美元流动性双重影响。",
    },
    {
        "key": "SPX",
        "fallback_keys": ("US_SPY",),
        "name": "标普500",
        "icon": "🇺🇸",
        "role": "全球股市总风向标",
        "logic": "代表美国 500 家核心大企业，是全球资金风险偏好最核心的参照基准。",
    },
    {
        "key": "NDX",
        "fallback_keys": ("US_QQQ",),
        "name": "纳斯达克综合",
        "icon": "💻",
        "role": "全球科技成长与估值锚",
        "logic": "对美债利率与 AI 产业景气高度敏感，隔夜波动常直接传导至 A 股科技板块。",
    },
    {
        "key": "SOX",
        "fallback_keys": ("US_SMH",),
        "name": "费城半导体",
        "icon": "🔬",
        "role": "全球硬件与算力景气先行指标",
        "logic": "芯片是现代工业与科技上游，半导体周期常领先反映全球电子与科技投资冷暖。",
    },
)

_MACRO_ANCHOR_SPECS: tuple[dict[str, Any], ...] = (
    {
        "key": "CN10Y_ETF",
        "fallback_keys": ("ETF_511260.SH",),
        "name": "中国十年国债 ETF",
        "icon": "🏛️",
        "role": "国内利率与资金松紧标尺",
        "logic": "国债价格上涨对应市场利率下行，代表国内资金面偏宽松或资金偏向稳健防守。",
    },
    {
        "key": "US10Y",
        "name": "10Y 美债收益率",
        "icon": "💵",
        "role": "全球资产定价之锚",
        "logic": "全球借钱基准成本：收益率走高会压制全球科技股与黄金，回落则利好风险资产舒展。",
    },
    {
        "key": "DXY",
        "name": "美元指数 DXY",
        "icon": "🌐",
        "role": "美元相对全球货币强弱",
        "logic": "美元走强往往吸引资金回流美国、压制黄金大宗与新兴市场；美元走弱则相反。",
    },
    {
        "key": "USDCNH",
        "name": "离岸人民币汇率",
        "icon": "💱",
        "role": "外资流向与跨境资金晴雨表",
        "logic": "数值变小代表人民币升值、外资更愿意配置中国资产；数值变大代表人民币偏弱。",
    },
    {
        "key": "SH_AU",
        "fallback_keys": ("XAU", "ETF_518880.SH"),
        "name": "国内沪金",
        "icon": "🥇",
        "role": "全球避险与抗通胀锚",
        "logic": "当地缘局势紧张、美元走弱或降息预期升温时，黄金往往走强，反映市场防守情绪。",
    },
    {
        "key": "BRENT",
        "fallback_keys": ("WTI", "SC_CRUDE"),
        "name": "国际布伦特原油",
        "icon": "⛽",
        "role": "全球通胀与能源成本总开关",
        "logic": "油价上涨会推高全球通胀(CPI)与实体物流成本，进而限制央行降息空间。",
    },
    {
        "key": "SH_CU",
        "fallback_keys": ("LME_CU",),
        "name": "沪铜（铜博士）",
        "icon": "⚡",
        "role": "全球制造业景气晴雨表",
        "logic": "电力、新能源、家电与工业制造都离不开铜，铜价走势常领先反映全球实体需求强弱。",
    },
    {
        "key": "RB_FUT",
        "name": "螺纹钢",
        "icon": "🏗️",
        "role": "国内基建与地产开工温度计",
        "logic": "直观反映国内工程施工、基建投资与内需链条的真实活跃程度。",
    },
    {
        "key": "VIX",
        "name": "VIX 恐慌指数",
        "icon": "📉",
        "role": "华尔街情绪波动表",
        "logic": "低于 15 代表市场平静，超过 20 说明波动加剧，突破 30 通常意味市场进入明显恐慌。",
    },
)

# 4-stage Classic Macro Economic Clock (explained in crisp everyday Chinese)
MACRO_CYCLE_CLOCK: tuple[dict[str, str], ...] = (
    {
        "stage": "第一阶段 · 复苏期",
        "tag": "经济回暖 + 物价温和",
        "tone": "up",
        "features": "政策见效、工厂订单和消费开始回升，物价还很温和，央行不急于收紧资金。",
        "asset_order": "股市（成长与制造业）通常占优 → 其次是信用债与商品",
        "how_to_spot": "社融与 PMI 连续回升、CPI 温和低位、铜价与大盘同步转强。",
    },
    {
        "stage": "第二阶段 · 过热期",
        "tag": "经济火热 + 物价抬升",
        "tone": "warn",
        "features": "需求旺盛到供不应求，能源与原材料全面涨价，通胀抬头，央行开始考虑收水防过热。",
        "asset_order": "大宗商品（原油、有色、资源周期）最占优 → 股市分化",
        "how_to_spot": "CPI/PPI 同步走高、原油与铜价站上高位、市场开始讨论加息或收紧。",
    },
    {
        "stage": "第三阶段 · 滞胀期",
        "tag": "增长放缓 + 物价偏高",
        "tone": "down",
        "features": "成本高企而需求开始走弱，企业利润两头受挤，央行因物价偏高又不敢轻易大放水。",
        "asset_order": "现金、黄金与高股息红利最抗跌 → 高估值成长股承压",
        "how_to_spot": "经济增速放慢但油价/物价仍高、美债利率居高不下、黄金强势。",
    },
    {
        "stage": "第四阶段 · 衰退期",
        "tag": "需求偏弱 + 物价回落",
        "tone": "info",
        "features": "消费投资降温、物价下行，央行开始降息降准托底，市场资金成本逐步走低。",
        "asset_order": "国债（债券）率先走牛 → 随后股市在低位等待政策拐点",
        "how_to_spot": "国债上涨（利率下行）、商品普跌、央行密集释放降息降准与财政托底信号。",
    },
)

# Concise, dignified site navigation map ("去哪里看什么")
SITE_GUIDE_CARDS: tuple[dict[str, str], ...] = (
    {
        "id": "outlook",
        "icon": "🔭",
        "name": "宏观导读与趋势前瞻（当前页）",
        "href": "./outlook.html",
        "badge": "每日导读",
        "gets": "边看实盘边学宏观：四根核心支柱、四条必懂因果传导链、经济周期时钟、未来近中远三步推演与 7 日宏观日程。",
        "best_for": "建立完整的宏观思考框架，每天花 2 分钟定调当下与未来方向。",
    },
    {
        "id": "index",
        "icon": "🧭",
        "name": "双市场实时总览",
        "href": "./index.html",
        "badge": "盘面全景",
        "gets": "一眼看懂 A 股与美股当天天气、7 大宏观板块双周期罗盘、31 个行业涨跌热力云图与今日热点词云。",
        "best_for": "想看今天具体哪个行业领涨、资金流向哪里、消息面和实盘有没有温差。",
    },
    {
        "id": "tracker",
        "icon": "🌍",
        "name": "世界宏观因果星图",
        "href": "./tracker.html",
        "badge": "因果连线",
        "gets": "把全球 20 个宏观核心节点（美国流动性、中国政策信用、地缘大宗、全球股市）连成一张交互式星图，支持按日期回放。",
        "best_for": "想知道“某条重磅新闻会沿着哪条路径一步步传到各行业”。",
    },
    {
        "id": "chains",
        "icon": "🧬",
        "name": "深度产业链手册",
        "href": "./chains.html",
        "badge": "行业拆解",
        "gets": "按上中下游系统拆解 AI 算力、原油化工、黄金金属、新能源车等核心产业链，看清核心瓶颈与龙头映射。",
        "best_for": "想把宏观趋势落到具体行业生意，搞懂上下游谁受益、谁承压。",
    },
)

# Dignified real-world learning & information coordinates ("从哪里获取什么")
PRACTICAL_CHANNELS: tuple[dict[str, str], ...] = (
    {
        "group": "一手宏观信源",
        "icon": "🏛️",
        "title": "央行、部委与统计局原始发布",
        "where": "中国人民银行、国家统计局、中国政府网、美联储(Fed)、美国劳工统计局(BLS)、巨潮资讯网（本站已每日自动同步核心公报）",
        "what": "直接核实利率决议、社融信贷、GDP/CPI/PMI 数据与上市公司官方公告，避免被二手自媒体夸大或曲解。",
        "watch": "先看客观数字与“预期差”（比市场预期好还是差），再判断对资产的影响。",
    },
    {
        "group": "全球定价标尺",
        "icon": "🌐",
        "title": "跨市场先行价格指标",
        "where": "10年期美债收益率、中国十年国债、美元指数、离岸人民币、布伦特原油、黄金、铜与 VIX 波动率（本页与宏观星图实时跟踪）",
        "what": "这些核心指标汇聚了全球机构真金白银的预期，往往比新闻标题和宏观统计数据更早一步反映趋势变化。",
        "watch": "不要孤立看某一天涨跌，要结合近一个月趋势与近三个月高低位置交叉印证。",
    },
    {
        "group": "大类资产坐标",
        "icon": "⚖️",
        "title": "四大常见资产的角色与观察点",
        "where": "① 存款与国债（银行/国债渠道）；② 黄金（银行积存金/投资金条/黄金ETF）；③ 宽基与行业指数 ETF（持牌券商/公募基金）；④ 大宗商品价格指标",
        "what": "四类资产分别承担“稳健底仓、避险抗通胀、分享经济增长与行业轮动、把握实体周期”四种功能，风险波动与长期收益匹配。",
        "watch": "先看清当前处于经济周期的哪个阶段，再评估各类资产所处的位置高低与风险收益比。",
    },
    {
        "group": "行业与企业研究",
        "icon": "📊",
        "title": "自上而下的分析顺序",
        "where": "本页（定宏观大势）→ 首页双周期罗盘（选行业主线）→ 产业链手册（看上下游格局）→ 官方公告与财报（验业绩兑现）",
        "what": "先看大环境顺不顺风、再看行业有没有催化且位置低不低、最后看行业龙头和资金印证，逻辑环环相扣。",
        "watch": "把“单日情绪波动”和“中长期供需趋势”区分开，不因一条突发新闻推翻大周期判断。",
    },
)

# 12 Core Macroeconomics & Market Terms grouped clearly for learning
CORE_MACRO_TERMS: tuple[dict[str, str], ...] = (
    # Group 1: Monetary & Rates
    {
        "group": "货币与利率",
        "term": "降息 / 降准（LPR）",
        "plain": "降息是降低借钱利息（如 LPR 下调），降准是让银行多放出一部分可贷资金。两者都代表“放水”托底经济，通常利好股市与实体融资。",
    },
    {
        "group": "货币与利率",
        "term": "社融与 M2",
        "plain": "M2 衡量全社会总货币量，社融衡量真正流进实体经济的融资增量。社融增速回升往往领先经济开工和股市回暖 1～2 个季度。",
    },
    {
        "group": "货币与利率",
        "term": "十年期美债收益率",
        "plain": "全球资金成本的“总锚”。它上升说明全球借钱变贵、压制高估值科技股和黄金；它下行则释放全球流动性压力。",
    },
    {
        "group": "货币与利率",
        "term": "美元指数与人民币汇率",
        "plain": "美元指数衡量美元强弱；离岸人民币(USD/CNH)数值变小表示人民币升值，通常伴随外资回流中国资产；数值变大表示人民币偏弱。",
    },
    # Group 2: Real Economy & Inflation
    {
        "group": "经济与物价",
        "term": "GDP 与 PMI",
        "plain": "GDP 是季度经济总成绩单（较滞后）；PMI 是每月发布的采购经理景气指数（很及时），高于 50 代表经济在扩张，低于 50 代表收缩。",
    },
    {
        "group": "经济与物价",
        "term": "CPI 与 PPI（通胀）",
        "plain": "CPI 是老百姓日常消费物价，PPI 是工厂工业品出厂价。温和回升代表经济有活力；过高会逼迫央行加息，过低则说明需求不足。",
    },
    {
        "group": "经济与物价",
        "term": "财政政策与国债",
        "plain": "货币政策管“钱松不松”，财政政策管“政府怎么花钱”（减税、补贴、发国债搞基建和促消费）。两者合力时对经济拉动最明显。",
    },
    {
        "group": "经济与物价",
        "term": "供需与库存周期",
        "plain": "任何商品和行业都遵循“低价去产能 → 供给紧张涨价 → 扩产过剩 → 高位回落”的循环。价格跌到成本线附近往往孕育下一轮周期底部。",
    },
    # Group 3: Market & Positioning
    {
        "group": "市场与工具",
        "term": "沪深300 与 中证1000",
        "plain": "沪深300 代表中国最大最稳的 300 家核心大盘股；中证1000 代表中小盘成长股。对比两者强弱，能看出资金当下更偏稳健还是偏进攻。",
    },
    {
        "group": "市场与工具",
        "term": "ETF（指数基金）",
        "plain": "把一整个大盘或行业几十上百家公司打包成一只基金。相比单押一家公司，能够直接跟踪宏观行业趋势，同时大幅分散单家公司暴雷风险。",
    },
    {
        "group": "市场与工具",
        "term": "VIX 恐慌指数",
        "plain": "衡量美股未来 30 天预期波动幅度。低于 15 代表市场平静，超过 20 说明分歧加大，突破 30 往往意味全球避险情绪明显升温。",
    },
    {
        "group": "市场与工具",
        "term": "60 日位置分位（赔率）",
        "plain": "看当前价格处在近三个月最低价到最高价之间的位置：低于 30% 属于相对低位区间（安全边际更厚），高于 75% 属于相对高位区间（需防回撤）。",
    },
)

# Calendar watch-point rules
_CALENDAR_WATCH_RULES: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(r"LPR|贷款市场报价|降息|降准|MLF|逆回购|央行利率", re.IGNORECASE),
        "央行利率",
        "看利率是否下调：若下调则实体融资成本下降，对内需修复与股市估值整体偏暖；若按兵不动则符合稳健基调。",
    ),
    (
        re.compile(r"社融|社会融资|M2|新增人民币贷款|信贷", re.IGNORECASE),
        "资金松紧",
        "看流向实体的融资“活水”是否回暖：高于预期说明企业和居民扩张意愿增强，低于预期则显示需求仍偏谨慎。",
    ),
    (
        re.compile(r"国民经济运行|GDP|工业增加值|社会消费品零售|社零|固定资产投资|PMI", re.IGNORECASE),
        "经济成色",
        "检验工业开工、消费与投资的真实强度：数据偏强利好顺周期与消费，偏弱则市场会预期后续政策加力。",
    ),
    (
        re.compile(r"CPI|PPI|通胀|PCE|物价", re.IGNORECASE),
        "物价通胀",
        "判断物价温和回升还是偏弱：国内温和回升利好盈利修复；美国通胀超预期则会压制降息预期、推高美债利率。",
    ),
    (
        re.compile(r"美联储|FOMC|联邦基金|鲍威尔|非农|初请失业|失业率|美债|Note|Bond", re.IGNORECASE),
        "海外利率",
        "牵动美元强弱与美债利率方向，进而影响黄金、原油大宗以及全球科技股的风险偏好。",
    ),
    (
        re.compile(r"解禁|减持", re.IGNORECASE),
        "市场筹码",
        "大额限售股解禁集中窗口，相关标的短期可能面临阶段性筹码供给压力。",
    ),
    (
        re.compile(r"财报|业绩", re.IGNORECASE),
        "龙头业绩",
        "全球或行业龙头财报往往是检验上下游景气度与资本开支真实性的重要风向标。",
    ),
)

_REGULAR_CALENDAR_FALLBACK: tuple[dict[str, str], ...] = (
    {
        "date_label": "每月 9–10 日",
        "title": "中国 CPI / PPI 物价数据发布",
        "category": "物价通胀",
        "watch_point": "观察消费物价与工业出厂价是温和回升还是继续承压，决定盈利与宽松空间。",
    },
    {
        "date_label": "每月中旬",
        "title": "中国社融、M2 及国民经济运行数据",
        "category": "经济成色",
        "watch_point": "衡量实体资金是否充裕，以及工业、消费、投资三大引擎的实际冷暖。",
    },
    {
        "date_label": "每月 20 日",
        "title": "中国央行 LPR 贷款市场报价利率",
        "category": "央行利率",
        "watch_point": "直接关系企业贷款与房贷基准利率，决定国内货币政策宽松节奏。",
    },
    {
        "date_label": "每 6 周一次",
        "title": "美联储 FOMC 议息会议与美国通胀/非农数据",
        "category": "海外利率",
        "watch_point": "决定全球“资金总锚”美债利率与美元方向，深刻影响黄金、大宗与科技股。",
    },
)

# Macro-focused news curation patterns
_CN_POLICY_NEWS_RE = re.compile(
    r"国务院|国常会|发改委|财政部|人民银行|中国央行|央行|证监会|工信部|商务部|统计局|外汇局|海关总署|税务总局|卫健委|医保局|"
    r"LPR|降准|降息|社融|M2|逆回购|MLF|消费税|以旧换新|促消费|国债|稳增长|中国.*(?:CPI|PPI|GDP|PMI)|中央财政",
    re.IGNORECASE,
)
_CN_EXPLICIT_RE = re.compile(
    r"中国|我国|国内|A股|沪深|国务院|国常会|发改委|人民银行|中国央行|证监会|工信部|商务部|国家统计局|国家卫健委|国家医保局|"
    r"外汇局|海关总署|税务总局|中央财政|财政部.*(?:海关总署|税务总局)|逆回购|LPR|社融|以旧换新|国产|昇腾|DeepSeek|深度求索|华为",
    re.IGNORECASE,
)
_FOREIGN_GOV_OR_CB_RE = re.compile(
    r"美国财政部|美财政部|美联储|FOMC|鲍威尔|欧央行|欧洲央行|日央行|日本央行|英国央行|英格兰银行|"
    r"津巴布韦|肯尼亚|印度|越南|墨西哥|加拿大|伊朗|伊拉克|俄罗斯|乌克兰|欧盟|澳大利亚|新西兰|土耳其|阿根廷|巴西|新加坡|BancFirst|Treasury|Fed\b",
    re.IGNORECASE,
)
_GLOBAL_CB_NEWS_RE = re.compile(
    r"美联储|FOMC|鲍威尔|欧央行|欧洲央行|日央行|日本央行|英国央行|美债|美国财政部|美国.*(?:CPI|PCE|非农|失业|GDP|关税)|"
    r"美元|汇率|关税|制裁|国债拍卖|贸易协议|Treasury|Fed",
    re.IGNORECASE,
)
_COMMODITY_NEWS_RE = re.compile(
    r"原油|布伦特|WTI|OPEC|黄金|金价|白银|铜价|沪铜|伦铜|煤炭|焦煤|螺纹钢|铁矿石|"
    r"碳酸锂|多晶硅|大宗商品|天然气|航运|集运",
    re.IGNORECASE,
)
_FRONTIER_TECH_NEWS_RE = re.compile(
    r"DeepSeek|深度求索|昇腾|大模型|AI模型|语音模型|视频模型|网络安全模型|OpenAI|Anthropic|Claude|"
    r"Google|谷歌|Gemini|DeepMind|Gemma|AlphaFold|\bMeta\b|Llama|Muse\s*(?:Video|Image|Realtime)|"
    r"\bxAI\b|Grok|Mistral|英伟达|NVIDIA|台积电|TSMC|ASML|美光|Micron|HBM\d*|国产算力|半导体|芯片|光刻机|"
    r"人形机器人|具身智能|华为云|通义千问|Qwen|HappyWan|混元|豆包|火山引擎|Seedance|智谱|Kimi|MiniMax|可灵",
    re.IGNORECASE,
)
_MINOR_NOISE_NEWS_RE = re.compile(
    r"津巴布韦|肯尼亚央行|BancFirst|前员工采取执法行动|机动帆船|Shopping\s*Centers",
    re.IGNORECASE,
)

_SWING_PLAIN_LABEL: dict[str, str] = {
    "primary": "顺势关注",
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

    spark_src = closes[-45:]
    decimals = 4 if last_px < 10 else (2 if last_px < 1000 else 1)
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
    """Deterministically translate 60-day range percentile + 5d/20d trend into concrete plain cycle status."""
    if pos_60d is None:
        if chg_5d is not None and chg_5d >= 1.5:
            return "短线走强", "up", f"近 5 日走强 {chg_5d:+.1f}%，结合宏观催化持续观察。"
        if chg_5d is not None and chg_5d <= -1.5:
            return "短线回落", "down", f"近 5 日回落 {chg_5d:+.1f}%，关注是否逐步企稳。"
        return "平稳运行", "neutral", "近期波动温和，整体保持区间整理。"

    c5 = float(chg_5d) if chg_5d is not None else 0.0
    c20 = float(chg_20d) if chg_20d is not None else 0.0
    pos_int = int(round(pos_60d))
    m20_txt = f"近 20 日 {c20:+.1f}%" if chg_20d is not None else f"近 5 日 {c5:+.1f}%"

    if pos_60d <= 25.0:
        if c5 >= 1.0:
            return "低位企稳", "up", f"位于近 60 日 {pos_int}% 低位区，近 5 日企稳反弹 {c5:+.1f}%。"
        return "低位磨底", "down", f"位于近 60 日 {pos_int}% 低位区（{m20_txt}），向下缓冲较厚，仍在筑底。"
    if pos_60d <= 40.0:
        if c5 >= 1.2 or c20 >= 2.0:
            return "偏低转暖", "up", f"重心处于 {pos_int}% 中下沿（{m20_txt}），短期动量转暖。"
        return "偏低震荡", "neutral", f"位于近 60 日 {pos_int}% 中下沿（{m20_txt}），温和蓄势整理。"
    if pos_60d >= 80.0:
        if c5 >= 1.5:
            return "高位强势", "warn", f"已达近 60 日 {pos_int}% 高位区且近 5 日涨 {c5:+.1f}%，留意高位换手波动。"
        return "高位震荡", "warn", f"处于近 60 日 {pos_int}% 高位区（{m20_txt}），高位分歧与消化常见。"
    if pos_60d >= 65.0:
        if c20 >= 3.0 or c5 >= 1.0:
            return "中位偏强", "up", f"运行于近 60 日 {pos_int}% 中上沿（{m20_txt}），趋势延续性较好。"
        return "中位整固", "neutral", f"位于近 60 日 {pos_int}% 中上沿（{m20_txt}），高位下方横盘整固。"

    if c5 >= 1.5 and c20 >= 0.0:
        return "中位偏强", "up", f"处于近 60 日 {pos_int}% 中轴附近，近 5 日上行 {c5:+.1f}%。"
    if c5 <= -1.5 and c20 <= 0.0:
        return "中位偏弱", "down", f"处于近 60 日 {pos_int}% 中轴附近，近 5 日走弱 {c5:+.1f}%。"
    return "中位震荡", "neutral", f"位于近 60 日 {pos_int}% 均衡中轴（{m20_txt}），波动节奏相对温和。"


def _is_date_stale(quote_date: str, ref_date: str, max_gap_days: int = 5) -> bool:
    if not quote_date or not ref_date:
        return False
    try:
        qd = date.fromisoformat(quote_date[:10])
        rd = date.fromisoformat(ref_date[:10])
        return (rd - qd).days > max_gap_days
    except ValueError:
        return False


def build_macro_asset_board(
    quotes: dict[str, dict[str, Any]],
    price_history: dict[str, list[dict[str, Any]]],
    *,
    ref_date: str = "",
) -> dict[str, Any]:
    """Build live global & China macro asset cycle cards (equities + rates/FX/commodities/risk)."""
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
            disp_name = str(spec["name"])
            if str(spec["key"]) == "HSTECH" and px < 50.0 and "ETF" not in disp_name.upper():
                disp_name = f"{disp_name} ETF"
            rows.append(
                {
                    "key": key,
                    "icon": spec["icon"],
                    "name": disp_name,
                    "role": spec["role"],
                    "logic": spec["logic"],
                    "price": px,
                    "unit": unit,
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

    return {
        "macro_anchors": _build_group(_MACRO_ANCHOR_SPECS),
        "equities": _build_group(_EQUITY_ASSET_SPECS),
    }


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
    disp_label = label
    if primary_key == "HSTECH" and px < 50.0 and "ETF" not in disp_label.upper():
        disp_label = f"{disp_label}ETF"
    return {
        "key": key,
        "label": disp_label,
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
) -> list[dict[str, Any]]:
    """Build the 4 classic Macroeconomics Pillars: Monetary/Rates, FX/Global Flows, Real Economy/Commodities, Risk/Sentiment."""
    # Pillar 1: Monetary Policy & Interest Rates
    cn10y = _metric_chip("中国十年国债", quotes, price_history, "CN10Y_ETF", ("ETF_511260.SH",))
    us10y = _metric_chip("10Y美债利率", quotes, price_history, "US10Y")
    us_tlt = _metric_chip("美债长债TLT", quotes, price_history, "US_TLT")
    bank = _metric_chip("银行红利ETF", quotes, price_history, "BANK_ETF", ("ETF_512800.SH",))
    p1_metrics = [m for m in (cn10y, us10y, us_tlt, bank) if m is not None]

    cn10y_20 = cn10y["chg_20d"] if cn10y else None
    us10y_px = us10y["price"] if us10y else None
    us10y_20 = us10y["chg_20d"] if us10y else None
    if us10y_px is not None and us10y_px >= 4.5 and (us10y_20 is None or us10y_20 >= 0):
        p1_status, p1_tone = "内松外紧", "warn"
        p1_verdict = (
            f"10Y 美债利率仍在 {us10y_px:.2f}% 偏高区间，海外无风险资金成本偏贵；"
            f"国内十年国债近一月走势{'偏强（利率下行）' if (cn10y_20 or 0) >= 0 else '平稳'}，国内流动性土壤相对友好。"
        )
    elif us10y_20 is not None and us10y_20 <= -2.0:
        p1_status, p1_tone = "利率趋松", "up"
        p1_verdict = "海外美债利率出现回落，叠加国内偏松平稳的利率环境，整体资金成本对股市与实业较为友好。"
    elif cn10y_20 is not None and cn10y_20 >= 0.5:
        p1_status, p1_tone = "国内偏松", "up"
        p1_verdict = "国内国债走强代表市场利率趋于下行，稳健红利与实体融资环境偏向宽松。"
    else:
        p1_status, p1_tone = "平稳拉锯", "neutral"
        p1_verdict = "中外基准利率整体处在区间整理，尚未出现剧烈收紧，继续盯紧国内 LPR 与美联储议息动向。"

    # Pillar 2: FX & Cross-Border Capital Flows
    dxy = _metric_chip("美元指数", quotes, price_history, "DXY")
    cnh = _metric_chip("离岸人民币", quotes, price_history, "USDCNH")
    hstech = _metric_chip("恒生科技", quotes, price_history, "HSTECH", ("ETF_513180.SH",))
    hsi = _metric_chip("恒生指数", quotes, price_history, "HSI")
    p2_metrics = [m for m in (dxy, cnh, hstech, hsi) if m is not None]

    dxy_20 = dxy["chg_20d"] if dxy else None
    cnh_20 = cnh["chg_20d"] if cnh else None
    if dxy_20 is not None and dxy_20 >= 1.5:
        p2_status, p2_tone = "美元偏强", "warn"
        p2_verdict = (
            f"美元指数近一月上行 {dxy_20:+.1f}%，全球资金相对偏好美元资产，对新兴市场、港股及以美元计价的大宗商品略有压制。"
        )
    elif (dxy_20 is not None and dxy_20 <= -1.2) or (cnh_20 is not None and cnh_20 <= -0.8):
        p2_status, p2_tone = "资金回流友好", "up"
        p2_verdict = "美元偏弱或人民币走强，往往降低外资配置中国资产与大宗商品的汇率阻力，港股与大宗容易获得顺风。"
    else:
        p2_status, p2_tone = "汇率平稳", "neutral"
        p2_verdict = "美元指数与离岸人民币整体保持窄幅波动，跨国汇率层面暂未对股市造成单边冲击。"

    # Pillar 3: Real Economy, Inflation & Industrial Commodities
    brent = _metric_chip("布伦特原油", quotes, price_history, "BRENT", ("WTI",))
    cu = _metric_chip("沪铜（铜博士）", quotes, price_history, "SH_CU", ("LME_CU",))
    rb = _metric_chip("螺纹钢", quotes, price_history, "RB_FUT")
    sc = _metric_chip("国内原油", quotes, price_history, "SC_CRUDE")
    p3_metrics = [m for m in (brent, cu, rb, sc) if m is not None]

    brent_pos = brent["pos_60d"] if brent else None
    cu_20 = cu["chg_20d"] if cu else None
    if brent_pos is not None and brent_pos >= 72.0:
        p3_status, p3_tone = "通胀成本偏高", "warn"
        p3_verdict = (
            f"国际原油处于近三个月高位（{brent_pos:.0f}%分位），能源与工业上游成本压力上升，"
            "利好资源板块的同时需防通胀掣肘央行宽松。"
        )
    elif brent_pos is not None and brent_pos <= 32.0:
        p3_status, p3_tone = "通胀温和低位", "up"
        p3_verdict = (
            f"国际原油处在近三个月偏低位置（{brent_pos:.0f}%分位），全球输入性通胀压力较轻，"
            "为货币政策与实体企业利润留出较宽松空间；铜与螺纹钢走势则用于检验工业需求修复强度。"
        )
    elif cu_20 is not None and cu_20 >= 3.0:
        p3_status, p3_tone = "工业景气回暖", "up"
        p3_verdict = f"“铜博士”近一月走强 {cu_20:+.1f}%，反映全球电力、制造与基建需求预期升温。"
    else:
        p3_status, p3_tone = "供需温和分化", "neutral"
        p3_verdict = "能源与工业金属各自按供需节奏震荡，尚未出现全面通胀过热或断崖式需求收缩信号。"

    # Pillar 4: Market Sentiment & Safe-Haven Demand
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
        p4_verdict = "恐慌指数走高、避险情绪明显抬头，高弹性科技成长板块易受外盘拖累，黄金与高股息的防御属性上升。"
    elif gate_level == "caution" or (vix_px is not None and vix_px >= 21.0):
        p4_status, p4_tone = "波动偏高·重位置", "warn"
        p4_verdict = "海外波动率略偏高（VIX 在 20 上方），市场对利空更敏感，宜重视低位安全边际而非追高。"
    elif gate_level == "tailwind":
        p4_status, p4_tone = "风险偏好向暖", "up"
        p4_verdict = "海外科技与大盘表现稳健、恐慌情绪可控，为国内权益市场提供良好的外部风险偏好配合。"
    else:
        p4_status, p4_tone = "均衡分化", "neutral"
        p4_verdict = "全球避险情绪与股市波动均在常态区间，资金围绕各行业自身景气度展开结构轮动。"

    return [
        {
            "id": "monetary",
            "num": "01",
            "icon": "💧",
            "title": "货币与利率（水的松紧）",
            "question": "先看央行放水还是收水、借钱贵不贵",
            "rule_method": "利率是所有资产定价的地基：利率下行（国债走强、美债回落）时，市场“活水”充裕，利好股市与企业扩产；利率飙升则抽紧估值。",
            "status": p1_status,
            "tone": p1_tone,
            "verdict": p1_verdict,
            "metrics": p1_metrics,
        },
        {
            "id": "fx",
            "num": "02",
            "icon": "🌐",
            "title": "汇率与全球资金流向",
            "question": "再看美元强弱、钱往哪边流",
            "rule_method": "全球资金逐利流动：美元走弱、人民币走强时，外资更愿意配置港股、A股与大宗商品；美元走强则资金倾向回流美国。",
            "status": p2_status,
            "tone": p2_tone,
            "verdict": p2_verdict,
            "metrics": p2_metrics,
        },
        {
            "id": "economy",
            "num": "03",
            "icon": "🏭",
            "title": "实体需求与通胀温度",
            "question": "三看经济冷不冷、上游物价涨没涨",
            "rule_method": "原油决定全球能源通胀成本，铜价反映全球制造业景气，螺纹钢反映国内基建施工——三者合看就能摸清实体经济的真实温度。",
            "status": p3_status,
            "tone": p3_tone,
            "verdict": p3_verdict,
            "metrics": p3_metrics,
        },
        {
            "id": "sentiment",
            "num": "04",
            "icon": "⚖️",
            "title": "风险偏好与避险情绪",
            "question": "四看资金在追求弹性还是躲进避风港",
            "rule_method": "黄金走强、VIX 恐慌指数飙升往往说明资金在防守避险；大盘与科技股平稳共振则代表市场信心回暖、敢于布局成长。",
            "status": p4_status,
            "tone": p4_tone,
            "verdict": p4_verdict,
            "metrics": p4_metrics,
        },
    ]


def build_transmission_chains(
    quotes: dict[str, dict[str, Any]],
    price_history: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Build 4 core macro-to-market causal transmission chains paired with live readings."""

    def _chip_str(key: str, label: str, fallback: tuple[str, ...] = ()) -> str:
        _, q, _ = _resolve_quote_and_bars(quotes, price_history, key, fallback)
        if not q or q.get("price") is None:
            return ""
        chg = q.get("change_pct")
        chg_s = f" ({float(chg):+.2f}%)" if chg is not None else ""
        return f"{label} {q['price']}{chg_s}"

    def _join_live(*items: str) -> str:
        valid = [x for x in items if x]
        return " · ".join(valid) if valid else "实时行情同步中"

    return [
        {
            "num": "链条 01",
            "title": "美债利率 ↔ 全球科技股与成长估值",
            "steps": ["10Y美债利率变动", "全球资金折现成本变化", "美股科技/半导体估值重估", "次日传导至 A股科技与创新药"],
            "explanation": "科技成长公司赚的是未来的钱。当美债利率走低，未来利润折算到今天更值钱，成长股更容易上涨；利率走高则会压制高估值板块。",
            "live_strip": _join_live(
                _chip_str("US10Y", "10Y美债"),
                _chip_str("NDX", "纳指"),
                _chip_str("SOX", "费半", ("US_SMH",)),
            ),
            "href": "./tracker.html?view=macro_topic_us_liquidity",
        },
        {
            "num": "链条 02",
            "title": "美元周期 ↔ 黄金、有色金属与港股 A 股",
            "steps": ["美元指数强弱切换", "全球流动性松紧与汇率变化", "国际黄金/铜价波动", "港股与 A股资源/外资重仓板块联动"],
            "explanation": "国际黄金与铜都以美元标价。美元走弱就像“跷跷板另一头抬起”，既推升黄金与工业金属价格，也减轻人民币与新兴市场资金外流压力。",
            "live_strip": _join_live(
                _chip_str("DXY", "美元"),
                _chip_str("USDCNH", "人民币"),
                _chip_str("SH_AU", "沪金", ("XAU",)),
                _chip_str("SH_CU", "沪铜", ("LME_CU",)),
            ),
            "href": "./tracker.html?view=macro_global",
        },
        {
            "num": "链条 03",
            "title": "国内货币与财政 ↔ 社融信贷 → 内需与股市盈利",
            "steps": ["央行降息降准 + 财政补贴/发债", "社融与 M2 增速企稳回升", "实体开工与居民消费逐步修复", "大盘盈利预期改善、红利向顺周期扩散"],
            "explanation": "观察中国宏观的经典顺序是“先看政策表态，再看社融有没有真放出来，最后看消费、地产与工业数据兑现”。社融通常领先股市和经济一到两个季度。",
            "live_strip": _join_live(
                _chip_str("CN10Y_ETF", "十年国债"),
                _chip_str("CSI300", "沪深300"),
                _chip_str("BANK_ETF", "银行红利"),
            ),
            "href": "./tracker.html?view=macro_topic_cn_policy",
        },
        {
            "num": "链条 04",
            "title": "国际油价与地缘 ↔ 通胀预期 → 央行政策空间",
            "steps": ["产油国限产或地缘摩擦", "原油及航运价格跳升", "推高全球物价(CPI)与化工成本", "利好上游资源，同时制约央行降息节奏"],
            "explanation": "原油是现代经济的血液。油价温和低位时，各国央行有底气降息稳经济；一旦油价暴涨引发二次通胀担忧，全球利率就会被迫维持高位。",
            "live_strip": _join_live(
                _chip_str("BRENT", "布油", ("WTI",)),
                _chip_str("SC_CRUDE", "国内原油"),
                _chip_str("VIX", "VIX恐慌"),
            ),
            "href": "./tracker.html?view=macro_topic_geopolitics",
        },
    ]


def parse_upcoming_calendar_entries(
    pairs: list[tuple[L0Event, L1Fact | None]],
    *,
    max_items: int = 8,
) -> dict[str, Any]:
    """Parse structured upcoming 7-day macro calendar items into plain watch-point entries."""
    seen_titles: set[str] = set()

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
        return "宏观日程", "重点比较公布值与市场一致预期之间的差异，预期差越大对市场影响越直接。"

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
    seen_singleton_kinds: set[str] = set()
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
        elif kind in ("treasury_auction", "unlock_calendar", "earnings_calendar_us") and len(secondary_entries) < 3:
            if kind in ("unlock_calendar", "earnings_calendar_us"):
                if kind in seen_singleton_kinds:
                    continue
                seen_singleton_kinds.add(kind)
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
    asset_board: dict[str, Any],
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

    top_med_names = [s["name"] for s in medium_sectors if s["swing_tier"] in ("primary", "watch")][:2]
    low_pos_names = [
        s["name"] for s in medium_sectors if s["pos_60d"] is not None and float(s["pos_60d"]) <= 40.0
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

    # 3. Cycle horizon (1-3 months) across global & China macro assets
    all_assets = [*(asset_board.get("equities") or []), *(asset_board.get("macro_anchors") or [])]
    low_zone = sorted(
        [a for a in all_assets if a.get("pos_60d") is not None and float(a["pos_60d"]) <= 35.0 and a["key"] != "VIX"],
        key=lambda a: float(a["pos_60d"]),
    )[:5]
    high_zone = sorted(
        [a for a in all_assets if a.get("pos_60d") is not None and float(a["pos_60d"]) >= 70.0 and a["key"] != "VIX"],
        key=lambda a: -float(a["pos_60d"]),
    )[:5]

    cycle_bits: list[str] = []
    if low_zone:
        cycle_bits.append(
            "近三个月处于相对低位区间的主要资产包括："
            + "、".join(f"{a['name']}({a['pos_60d']:.0f}%分位)" for a in low_zone[:4])
            + "——低位往往意味着风险已提前消化，重点跟踪基本面或政策拐点。"
        )
    if high_zone:
        cycle_bits.append(
            "处于相对高位区间的主要资产包括："
            + "、".join(f"{a['name']}({a['pos_60d']:.0f}%分位)" for a in high_zone[:4])
            + "——趋势偏强的同时高位波动加大，更需盯紧宏观预期差。"
        )
    if not cycle_bits:
        cycle_bits.append("主要大类资产目前大多运行在近三个月中轴区间，等待下方重要宏观数据与议息会议指明下一阶段方向。")

    return {
        "short_term": {
            "title": "短期 1～3 天 · 看催化与外盘节奏",
            "method": "短线走势看三步：① 隔夜美股与美债是顺风还是逆风；② 当天有没有超预期的政策、数据或行业催化；③ 过去 5 天是否涨得过急——短期连涨后往往容易震荡消化。",
            "gate_label": str(gate.get("label") or "海外平稳分化"),
            "gate_tone": str(gate.get("tone") or "info"),
            "gate_tape": str(gate.get("tape_line") or ""),
            "verdict": short_verdict,
            "focus_list": focus_short,
            "caution_list": caution_short[:3],
        },
        "medium_term": {
            "title": "中期 1～2 周 · 看位置赔率与行业轮动",
            "method": "单日消息消化之后，决定一两周走势的核心是“位置高低 + 持续主线”：处在近三个月低位且利好持续累积的板块，空间更从容；高位反复放消息却滞涨的方向需要多留一份冷静。",
            "verdict": med_verdict,
            "sectors": medium_sectors,
        },
        "long_cycle": {
            "title": "周期 1～3 个月 · 看利率周期、资产位置与关键日程",
            "method": "判断更长周期的大方向，重点抓三个“慢变量”：① 中美利率与财政政策是否转向发力；② 股市、债券、黄金、商品分别处在低位还是高位；③ 每月 CPI、社融、PMI 与央行议息前后的趋势验证。",
            "verdict": " ".join(cycle_bits),
            "low_zone": [
                {"name": a["name"], "icon": a["icon"], "pos_60d": a["pos_60d"], "cycle_state": a["cycle_state"], "price": a["price"], "unit": a["unit"]}
                for a in low_zone
            ],
            "high_zone": [
                {"name": a["name"], "icon": a["icon"], "pos_60d": a["pos_60d"], "cycle_state": a["cycle_state"], "price": a["price"], "unit": a["unit"]}
                for a in high_zone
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


_BARE_PCT_RE = re.compile(r"^\d{1,2}(?:\.\d+)?%$")


def _clean_news_key_numbers(raw_nums: list[str] | tuple[str, ...] | None, summary: str) -> list[str]:
    """Keep informative quantitative chips while dropping bare meaningless % or verbatim repeats."""
    if not raw_nums:
        return []
    out: list[str] = []
    seen: set[str] = set()
    sum_norm = summary.replace(" ", "")
    for raw in raw_nums:
        val = str(raw or "").strip()
        if not val or val in seen:
            continue
        if _BARE_PCT_RE.match(val):
            continue
        if val.replace(" ", "") in sum_norm:
            continue
        seen.add(val)
        out.append(val)
        if len(out) >= 2:
            break
    return out


def curate_macro_news(
    pairs: list[tuple[L0Event, L1Fact | None]],
    *,
    target_date: str,
    lookback_days: int = 21,
    max_per_bucket: int = 8,
    as_of_utc8: datetime | None = None,
    half_life_hours: float = 36.0,
) -> dict[str, Any]:
    """Curate deduplicated, high-signal macro & market news with continuous exponential recency decay."""
    anchor_dt = as_of_utc8
    if anchor_dt is None and target_date:
        try:
            anchor_dt = parse_iso_utc8(f"{target_date[:10]}T23:59:59+08:00")
        except ValueError:
            anchor_dt = None

    max_age_hours = float(max(4, int(lookback_days)) * 24)
    hl = max(6.0, float(half_life_hours))

    candidates: list[tuple[float, str, L0Event, L1Fact]] = []
    seen_ids: set[str] = set()

    for ev, fact in pairs:
        if fact is None or fact.is_noise or ev.event_id in seen_ids:
            continue
        seen_ids.add(ev.event_id)
        d_str = ev.date_shard()
        age_hours = 0.0
        if anchor_dt is not None:
            cap_dt = parse_iso_utc8(ev.captured_at)
            age_hours = (anchor_dt - cap_dt).total_seconds() / 3600.0
            if age_hours < -0.25 or age_hours > max_age_hours:
                continue
        if fact.model_version == STRUCT_MODEL_VERSION:
            kind = fact_kind_from_url(ev.url)
            if kind in ("macro_calendar", "unlock_calendar", "earnings_calendar_us", "treasury_auction"):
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

        is_foreign_gov = bool(_FOREIGN_GOV_OR_CB_RE.search(blob)) and not bool(_CN_EXPLICIT_RE.search(blob))
        is_frontier_tech = bool(_FRONTIER_TECH_NEWS_RE.search(blob)) and is_frontier_tech_topic(blob)
        is_tech_milestone = is_frontier_tech_milestone(
            blob,
            event_type=fact.event_type,
            confirmation_level=fact.confirmation_level,
        )

        bucket = ""
        if _CN_POLICY_NEWS_RE.search(blob) and not is_foreign_gov and fact.impact_scope in ("macro", "industry"):
            bucket = "cn_macro"
        elif _GLOBAL_CB_NEWS_RE.search(blob) and fact.impact_scope in ("macro", "industry"):
            bucket = "global_macro"
        elif _COMMODITY_NEWS_RE.search(blob) and (
            fact.impact_scope in ("macro", "industry") or fact.model_version == STRUCT_MODEL_VERSION
        ):
            bucket = "commodity"
        elif (
            (is_frontier_tech or is_tech_milestone)
            and (
                fact.impact_scope in ("macro", "industry")
                or (is_tech_milestone and fact.confirmation_level == "official" and fact.event_type == "product_launch")
            )
            and fact.confirmation_level in ("official", "media_reported")
            and fact.event_type in ("product_launch", "industry_supply", "policy_macro", "major_order", "earnings_surprise")
        ):
            bucket = "market"
        elif (
            fact.is_unexpected
            and fact.impact_scope in ("macro", "industry")
            and fact.confirmation_level in ("official", "media_reported")
        ):
            bucket = "market"
        else:
            continue

        # Smooth continuous exponential recency weighting (zero midnight/4-day hard cliff)
        recency_bonus = 10.0 * (0.5 ** (max(0.0, age_hours) / hl))
        score = 8.0 + recency_bonus
        if d_str == target_date[:10] or is_fresh_for_trading_day(ev.captured_at, target_date, market="A_share"):
            score += 2.0
        if fact.confirmation_level == "official":
            score += 6.0
        if fact.is_unexpected:
            score += 5.0
        if fact.impact_scope == "macro":
            score += 5.0
        elif fact.impact_scope == "industry":
            score += 3.0
        elif is_tech_milestone and fact.confirmation_level == "official":
            score += 2.0
        else:
            score -= 6.0
        if re.search(r"减持|轮候冻结|质押|大宗交易|解禁|份额净赎回|份额净申购", summary):
            score -= 8.0
        if _MINOR_NOISE_NEWS_RE.search(blob):
            score -= 14.0
        if bucket == "cn_macro" and re.search(r"国务院|财政部|人民银行|央行|统计局|LPR|社融|逆回购|消费税|CPI|GDP|金融监管总局|发改委|证监会", summary):
            score += 6.0
        if bucket == "global_macro" and re.search(r"美联储|FOMC|美债|美国.*(?:CPI|非农|GDP)|欧央行|日央行|关税", summary):
            score += 6.0
        if bucket == "market" and (is_frontier_tech or is_tech_milestone) and fact.event_type in ("product_launch", "industry_supply"):
            score += 7.5
            if is_tech_milestone:
                score += 4.5
        if fact.key_numbers:
            score += 2.0
        tier_rank = source_tier_rank(ev.source)
        score += (2 - tier_rank) * 2.5
        if re.search(r"[\u4e00-\u9fff]", summary):
            score += 3.0
        candidates.append((score, bucket, ev, fact))

    candidates.sort(key=lambda item: (item[0], item[2].captured_at), reverse=True)

    buckets: dict[str, list[dict[str, Any]]] = {
        "cn_macro": [],
        "global_macro": [],
        "commodity": [],
        "market": [],
    }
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
                if overlap >= 0.38:
                    is_dup = True
                    break
        if is_dup:
            continue
        seen_prefixes.add(prefix)
        seen_bigrams.append(bg)

        cap = str(ev.captured_at or "")
        trimmed_sum = summary[:110]
        buckets[bucket].append(
            {
                "event_id": ev.event_id,
                "bucket": bucket,
                "summary": trimmed_sum,
                "url": ev.url,
                "source_tier": source_tier_label(ev.source),
                "polarity": fact.fact_polarity or "neutral",
                "polarity_zh": pol_zh.get(fact.fact_polarity or "neutral", "中性"),
                "is_unexpected": bool(fact.is_unexpected),
                "key_numbers": _clean_news_key_numbers(fact.key_numbers, trimmed_sum),
                "time": cap[5:16].replace("T", " ") if len(cap) >= 16 else cap[:10],
            }
        )

    merged: list[dict[str, Any]] = []
    for i in range(max_per_bucket):
        for bk in ("cn_macro", "global_macro", "commodity", "market"):
            if i < len(buckets[bk]):
                merged.append(buckets[bk][i])
    return {
        "all": merged[:14],
        "cn_macro": buckets["cn_macro"],
        "global_macro": buckets["global_macro"],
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
    """Generate standalone zero-CDN Macroeconomics Study & Trend Outlook page (`views/outlook.html` & `docs/outlook.html`)."""
    store = ReadOnlyCachedStore.wrap(store)
    smap = sector_map or SectorMap.load()
    generated_at = now_utc8_iso()
    live_now = now_utc8()
    resolved_as_of: datetime | None = None

    if precomputed is not None:
        latest_date = str(precomputed.get("latest_date") or generated_at[:10])
        resolved_as_of = precomputed.get("as_of_utc8")
        raw_quotes = precomputed.get("quotes") or {}
        price_history = precomputed.get("price_history") or {}
        briefing = precomputed.get("briefing") or {}
        macro_signals = precomputed.get("macro_signals") or {}
        recent_pairs = list(precomputed.get("recent_pairs") or [])
    else:
        rules = load_sentiment_rules(rules_path)
        lookback_days = resolve_continuous_lookback_days(rules)
        all_dates = sorted(store.list_dates("l0"), reverse=True)
        latest_date = all_dates[0] if all_dates else generated_at[:10]

        earliest_win = (date.fromisoformat(latest_date) - timedelta(days=lookback_days + 2)).isoformat()
        earliest_base = min(earliest_win, (date.fromisoformat(latest_date) - timedelta(days=34)).isoformat())
        l0_base = list(store.iter_l0(date_from=earliest_base, date_to=latest_date))
        l1_base = {f.event_id: f for f in store.iter_l1(date_from=earliest_base, date_to=latest_date)}
        base_pairs = [(ev, l1_base.get(ev.event_id)) for ev in l0_base]
        recent_pairs = [(ev, f) for ev, f in base_pairs if ev.date_shard() >= earliest_win]

        raw_quotes = load_macro_quotes_snapshot(store)
        price_history = load_price_history_snapshot(store)

        latest_cap_dt = max((parse_iso_utc8(ev.captured_at) for ev, _ in recent_pairs), default=None)
        spec = build_continuous_checkpoint_spec(
            date_str=latest_date,
            checkpoint="rolling",
            lookback_days=lookback_days,
            live_now_utc8=live_now,
            latest_captured_utc8=latest_cap_dt,
        )
        resolved_as_of = spec.as_of_utc8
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
        day_baselines = compute_sector_heat_baselines(
            base_pairs,
            target_date=latest_date,
            sector_map=smap,
            as_of_utc8=spec.as_of_utc8,
        )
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
        cal_preview = parse_upcoming_calendar_entries(recent_pairs, max_items=8)
        briefing = build_plain_briefing(
            dual_market=dm_full,
            snapshot=snap,
            quotes=raw_quotes,
            impact_report=imp,
            date_str=latest_date,
            window="rolling",
            cached_polish=cached_polish,
            macro_signals=macro_signals,
            calendar_entries=cal_preview.get("items") or [],
            as_of_utc8=spec.as_of_utc8,
        )

    asset_board = build_macro_asset_board(
        raw_quotes,
        price_history,
        ref_date=latest_date,
    )
    pillars = build_four_macro_pillars(
        quotes=raw_quotes,
        price_history=price_history,
        macro_signals=macro_signals,
    )
    chains = build_transmission_chains(raw_quotes, price_history)
    calendar_info = parse_upcoming_calendar_entries(recent_pairs, max_items=8)
    horizons = build_three_horizon_outlook(
        briefing=briefing,
        macro_signals=macro_signals,
        asset_board=asset_board,
        calendar_info=calendar_info,
    )
    news_feed = curate_macro_news(
        recent_pairs,
        target_date=latest_date,
        as_of_utc8=resolved_as_of,
    )

    from event_radar.ai_judgment import load_cached_ai_judgment

    cached_ai_judgment = load_cached_ai_judgment(store, latest_date)

    payload: dict[str, Any] = {
        "schema_version": _OUTLOOK_SCHEMA_VERSION,
        "generated_at": generated_at,
        "date": latest_date,
        "ai_judgment": cached_ai_judgment,
        "briefing": {
            "cn_weather": briefing.get("cn_weather") or {},
            "us_weather": briefing.get("us_weather") or {},
            "summary": briefing.get("active_summary") or briefing.get("rule_one_liner") or "",
            "rule_summary": briefing.get("rule_one_liner") or "",
            "is_polished": bool(briefing.get("is_polished")),
            "polished_meta": str(briefing.get("polished_meta") or ""),
            "report": briefing.get("report") or {},
            "takeaways": list((briefing.get("takeaways") or [])[:3]),
            "disclaimer": "本页基于公开实时行情、官方统计公报与确定性规则自动整理，供宏观学习与趋势观察参考，不构成任何具体买卖建议。",
        },
        "pillars": pillars,
        "chains": chains,
        "cycle_clock": list(MACRO_CYCLE_CLOCK),
        "horizons": horizons,
        "assets": asset_board,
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
        "macro_anchors_count": len(asset_board.get("macro_anchors") or []),
        "equities_count": len(asset_board.get("equities") or []),
        "calendar_is_live": bool(calendar_info.get("is_live")),
        "calendar_count": len(calendar_info.get("items") or []),
        "news_count": len(news_feed.get("all") or []),
        "html_bytes": len(html_content.encode("utf-8")),
    }
