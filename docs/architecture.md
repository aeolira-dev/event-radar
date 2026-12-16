# 系统架构与数据契约（Architecture & Data Contract）

## 1. 双仓拓扑与数据流

```mermaid
flowchart LR
    subgraph CodeRepo["代码仓 (event-radar · 公开)"]
        CLI["event_radar CLI<br/>Python 3.11+ 纯标准库"]
        CFG["config/sources.toml<br/>rules/l1_fallback_rules.toml<br/>rules/sector_etf_map.toml<br/>rules/scoring_v1.toml"]
        WF[".github/workflows/collect.yml<br/>每15分钟采集 + 08:30/20:30简报"]
        MCP["event_radar/mcp_server.py<br/>STDIO JSON-RPC 2.0"]
    end

    subgraph Runtime["运行时私密与缓存 (永不入公开仓)"]
        SEC["Env / GitHub Secrets<br/>DATA_REPO_TOKEN / LLM_API_KEY<br/>Webhook / 可选 WATCHLIST_CODES"]
        CACHE["--state-dir / Actions Cache<br/>notified.jsonl 幂等防重状态"]
        FULL["local_raw_fulltext/ (可选本地调试)<br/>.gitignore 强忽略"]
    end

    subgraph DataRepo["独立数据仓 (如 event-radar-data · 公开只追加)"]
        L0["data/l0/YYYY/YYYY-MM-DD.jsonl<br/>不可变原始索引"]
        L1["data/l1/YYYY/YYYY-MM-DD.jsonl<br/>实时冻存客观事实标签"]
        L2["data/l2/YYYY/YYYY-MM-DD.jsonl<br/>事后行业ETF/个股脉冲对照"]
    end

    subgraph External["外部输入与通知目标"]
        SRC["RSS / 巨潮 CNINFO / 7x24快讯 / 可选Tushare"]
        LLM["OpenAI 兼容 HTTP API<br/>(无 Key 自动降级规则引擎)"]
        PUSH["企微 / 飞书 / Telegram"]
        MKT["外部标准日线行情<br/>CSV / JSONL / 可选 Parquet"]
    end

    WF --> CLI
    CFG --> CLI
    SEC --> CLI
    SRC --> CLI
    CLI <--> CACHE
    CLI -.可选本地.-> FULL
    CLI --> L0
    L0 --> CLI
    CLI <--> LLM
    CLI --> L1
    L1 --> PUSH
    L0 & L1 & MKT --> CLI --> L2
    L0 & L1 & L2 --> MCP
```

---

## 2. 三层只追加数据契约（JSONL Schema）

所有归档文件均为 UTF-8 编码的换行分隔 JSON（`.jsonl`），每行一条合法 JSON 对象，按 `captured_at` 的 `UTC+08:00` 自然日分片，**严格只追加、绝不原地改写**。

### 2.1 L0 不可变原始索引层

- **路径**：`<data-dir>/data/l0/YYYY/YYYY-MM-DD.jsonl`
- **字段契约**：

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `event_id` | `str` | 是 | 确定性主键：`ev_` + SHA-256(`source + "\|" + canonical_url + "\|" + normalized_title`) 前 16 位十六进制 |
| `source` | `str` | 是 | 数据源 ID（如 `rss:nvidia`、`cninfo:announcements`、`flash:eastmoney`、`tushare:news`） |
| `url` | `str` | 是 | 经 `canonicalize_url()` 清洗掉 `utm_*`、`spm`、`ref`、`fbclid`、`gclid`、`from`、`isappinstalled`、`share_token` 等追踪参数后的规范 URL |
| `title` | `str` | 是 | 清洗多余空白后的新闻/公告标题 |
| `snippet` | `str` | 是 | 清洗 HTML 标签后的客观事实摘录，**硬截断 `<= 240` 字符**，严禁写入整篇长文 |
| `published_at` | `str` | 是 | 源站声明发布时间，入库时统一换算为 **`UTC+08:00`** ISO 8601（含海外 ISO `Z`/`-05:00` 及 RFC 2822 `EST`/`PST`/`GMT` 等缩写自动换算）；源站缺失时回退为 `captured_at` |
| `captured_at` | `str` | 是 | 采集程序实际捕获的**精确秒级 `UTC+08:00` 时间**（如 `2026-12-09T09:12:05+08:00`），**未来回测唯一采信时间锚** |
| `content_sha256` | `str` | 是 | `SHA-256(normalized_title + "\n" + snippet)`，用于跨源内容指纹去重与完整性校验 |
| `lang` | `str` | 是 | 语言标签，如 `zh` / `en` |
| `media_urls` | `list[str]` | 否 | 媒体/公告 PDF 的规范 HTTP(S) 引用链接列表，缺省为空列表；**严禁下载或内嵌任何二进制内容** |

- **去重规则**：追加前扫描近期滑动窗口（默认近 7 天 + 当天）已有 L0 记录，若 `event_id`、规范 `url` 或 `content_sha256` 任意命中即跳过，确保采集幂等。

### 2.2 L1 实时冻存客观事实层

- **路径**：`<data-dir>/data/l1/YYYY/YYYY-MM-DD.jsonl`（与对应 L0 事件处于同一 `captured_at` 日期分片）
- **绝对禁止**：严禁包含任何主观涨跌打分、情绪分、买卖建议字段（如 `score`、`sentiment_score`、`bullish_score`、`prediction` 等），Schema 校验器在落盘前会直接拒绝此类非法键。
- **版本向后兼容**：当前契约版本为 **`l1.v2`**；读取早期 `l1.v1` 历史归档行时自动补齐缺省值，无需破坏性改写历史文件。
- **字段契约**：

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `event_id` | `str` | 是 | 外键关联对应 L0 记录的 `event_id` |
| `extracted_at` | `str` | 是 | 抽取完成时刻，精确秒级 `UTC+08:00` ISO 8601 |
| `model_version` | `str` | 是 | 冻存模型/引擎标识（如 `deepseek-flash`、`gemini-2.5-flash`、`rule-fallback-v2`、`struct-v1`） |
| `schema_version` | `str` | 是 | 契约版本，当前为 `l1.v2` |
| `is_noise` | `bool` | 是 | 是否广告、早晚评/收评汇总、纯行情播报或无实质信息水文 |
| `event_type` | `enum` | 是 | LLM/新闻 8 选 1：`earnings_surprise` \| `major_order` \| `product_launch` \| `exec_change` \| `policy_macro` \| `risk_negative` \| `industry_supply` \| `other`；另有 3 个专供结构化确定性源（`struct-v1`）使用的类型：`capital_action`（大宗/增减持/回购/解禁/内幕/机构龙虎榜）\| `fund_flow`（北向/两融/ETF 申赎/行业资金流/涨跌停情绪）\| `expectation_shift`（一致预期修正/机构密集调研） |
| `is_unexpected` | `bool` | 是 | 是否突发无预告（区分突发黑天鹅/白鹅与早有预告的日程/发布会倒计时） |
| `origin_market` | `enum` | 是 | 严格 3 选 1：`A_share` \| `US_tech` \| `Global_macro` |
| `fact_summary` | `str` | 是 | `<= 120` 字纯客观中文一句话事实概括（无涨跌判断，英文新闻自动译为中文客观概括） |
| `sectors` | `list[str]` | 是 | 归属的标准大行业标签列表（来自 `rules/sector_etf_map.toml`，与个股代码解耦，直接服务行业优先研究） |
| `tags` | `list[str]` | 是 | 2~5 个客观细分概念/催化标签（如 `订单落地`、`光模块`、`产品涨价`、`出口管制`） |
| `fact_polarity` | `enum` | 是 | 严格 4 选 1：`positive` \| `negative` \| `mixed` \| `neutral`（仅描述事件本身对行业/经营的客观方向，非股价预测） |
| `confirmation_level` | `enum` | 是 | 严格 3 选 1：`official`（官宣/公告）\| `media_reported`（主流媒体）\| `rumor_or_commentary`（传闻/评论） |
| `impact_scope` | `enum` | 是 | 严格 3 选 1：`company` \| `industry` \| `macro` |
| `entities` | `list[str]` | 是 | 原文明确提及的公司、核心人物、产品名（去重保序） |
| `a_share_link_level` | `enum` | 是 | 严格 3 选 1：`direct_company`（A 股公司本体公告/直连）\| `core_supply_chain`（明确核心营收供应链/核心行业主线）\| `theme_only`（纯海外事件或无直接业绩关联的情绪映射） |
| `linked_targets` | `list[str]` | 是 | 客观关联的 A 股代码（如 `688981.SH`）及行业标签（无法确认必须留空 `[]`，严禁硬凑） |
| `key_numbers` | `list[str]` | 是 | 原文明确出现的带单位客观数值（如 `12.5亿元`、`同比增长45%`、`$50B`）；严禁推测或脑补 |

### 2.3 L2 事后脉冲行情对照层

- **路径**：`<data-dir>/data/l2/YYYY/YYYY-MM-DD.jsonl`（按对应事件 `captured_at` 日期分片）
- **PIT 对齐铁律**：
  - 仅采信 `L0.captured_at`（转为 `UTC+08:00`）；
  - 设 A 股早盘开盘集合竞价截止线为 `09:25:00+08:00`：
    - 若 `captured_at` 落在某交易日 `D` 且时间 `< 09:25:00`，则 `T1 = D`（当日开盘可介入）；
    - 若 `captured_at` 落在某交易日 `D` 且时间 `>= 09:25:00`（盘中或盘后），则 `T1` 为严格晚于 `D` 的首个交易日；
    - 若 `captured_at` 落在非交易日（周末/节假日），则 `T1` 为之后的首个交易日。
  - 参考基准价为 `T1` 的 `pre_close`（若外部表缺少 `pre_close` 列，则回退为 `T1` 前一交易日的 `close`）。
- **字段契约**：

| 字段 | 类型 | 说明 |
|---|---|---|
| `event_id` | `str` | 关联 L0/L1 主键 |
| `captured_at` | `str` | 冗余记录 PIT 时间锚便于审计 |
| `target_raw` | `str` | 来自 `L1.linked_targets` 的原始标的或行业标签 |
| `sector` | `str` | 解析归属的行业方向名（个股直连时为 `""` 或行业名） |
| `target_symbol` | `str` | 实际对齐的行情代码（如行业 ETF `512480.SH` 或个股 `600519.SH`） |
| `t1_date` | `str` | 首个可交易日 `YYYY-MM-DD` |
| `t3_date` | `str \| null` | T+3 交易日（未满 3 日时为 `null`） |
| `t5_date` | `str \| null` | T+5 交易日（未满 5 日时为 `null`） |
| `horizon_days` | `int` | 当前已满的交易日窗口（`1` / `3` / `5`） |
| `next_open_gap_pct` | `float` | `(open[T1] / pre_close[T1] - 1) * 100` |
| `open_to_close_t1_pct` | `float` | `(close[T1] / open[T1] - 1) * 100` |
| `max_impulse_3d_pct` | `float \| null` | `(max(high[T1..T3]) / open[T1] - 1) * 100` |
| `close_t3_pct` | `float \| null` | `(close[T3] / open[T1] - 1) * 100` |
| `max_impulse_5d_pct` | `float \| null` | `(max(high[T1..T5]) / open[T1] - 1) * 100` |
| `close_t5_pct` | `float \| null` | `(close[T5] / open[T1] - 1) * 100` |
| `labeled_at` | `str` | 生成该条 L2 对照记录的时间（`UTC+08:00`） |

---

## 3. 核心模块设计

### 3.1 多源采集与单源容错隔离（`event_radar/sources/`）
- 所有采集源均在 `config/sources.toml` 中声明并独立开关（`enabled`、`timeout_sec`、`origin_market`、`lang`、`user_agent`）；
- `collect_all_sources()` 对每个数据源独立 `try/except`，单源超时、403/500、网络受限或格式变化仅记录诊断摘要，绝不阻断其余数据源；
- **全市场与跨资产源覆盖**：
  - A 股核心：`cninfo`（沪/深/北三市公告 + 内存 PDF 轻量摘句）、`flash_cls`（财联社 v1 官方接口 + 纯本地 `md5(sha1(sorted_query))` 零密钥签名）、`flash_wallstreetcn`（华尔街见闻 A 股/全球 7×24 频道）、`flash_eastmoney`、`flash_sina`；
  - 全球央行/监管/科技/加密：`rss`（美联储、SEC 声明、港交所、NVIDIA/OpenAI/Google DeepMind/Apple、Bloomberg、CNBC、Google News 定向搜索；Odaily/PANews/CoinDesk/Cointelegraph/The Block/Decrypt 加密源保留配置但默认 `enabled = false`，本项目不覆盖加密交易）与 `sec_edgar`（美股核心科技与加密龙头 8-K/6-K 官方 Atom，使用符合 SEC 规范的联系邮箱 `User-Agent`）；
  - 定向补盲：`deepseek_search`（支持 `schedule_hours_utc8` 按北京时间关键整点窗口门控触发，窗外自动 `SourceSkippedError` 跳过以严控搜索成本）。
- **巨潮 PDF 内存轻量摘句**：`cninfo.py` 在可选启用 `fetch_pdf_preview = true` 时，仅在内存中下载小体积公告 PDF 并提取前 1~2 页纯文本关键句（优先 `pypdf`，无该可选包时使用纯标准库流解析并静默降级），抽取客观数字/摘要片段供 L1 使用后立刻丢弃字节流，绝不写磁盘、绝不入 Git。

### 3.2 L1 双轨抽取（OpenAI 兼容 API + 外置确定性规则引擎）
- **优先轨（LLM）**：配置 `LLM_API_KEY` 后，通过标准 `POST {LLM_BASE_URL}/chat/completions` 调用任意 OpenAI 兼容模型（默认先过滤明显水文，并受 `LLM_MAX_ITEMS_PER_RUN` 保护预算）；
- **确定性降级轨（`rule-fallback-v2`）**：未配置 Key、达到单轮预算上限或 API 异常时，无缝由 `RuleFallbackExtractor` 驱动 `rules/l1_fallback_rules.toml` + `rules/sector_etf_map.toml` + `rules/sw_l1_stock_map.json` 完成全部客观字段抽取：
  - `is_noise`：过滤广告、早/午/晚评、纯涨跌停快报；
  - `event_type`：按优先级词典判定（`risk_negative` 最高优先确保排雷不漏报）；
  - `is_unexpected`：预告/日程/倒计时词典判 `False`，突发/首次/立案/留置/停产等判 `True`；
  - `a_share_link_level`、`sectors` & `linked_targets`：采用全市场统一的 **申万 2021 版 31 个一级行业（SW2021 L1）** 标准；对公告主体代码优先查 `rules/sw_l1_stock_map.json`（覆盖全市场 5,900+ 在市 A 股代码精确映射），避免券商承销商/保荐机构名称误标为 `非银金融`；命中核心供应链锚点（如 NVIDIA Blackwell/GB200 → `电子`/`通信`，ASML/光刻机/晶圆代工 → `电子`，Brent/WTI/炼化 → `石油石化`，PP/PE/ABS/PVC/煤制烯烃 → `基础化工`）判 `core_supply_chain`；纯海外文娱/非供应链事件（如 GTA 6 发售）显式归为 `theme_only`；
  - `key_numbers`：正则精准抽取原文金额、同比/环比百分比、产能/销量数字。

### 3.3 门禁推送、密钥防泄漏与隐私隔离（`notifier.py` & `security.py`）
- **推送门禁**：
  1. 实时突发线索：`not is_noise and is_unexpected and a_share_link_level != "theme_only"`；
  2. 可选 Watchlist 硬排雷：`not is_noise and event_type == "risk_negative"` 且匹配运行时 Watchlist（未配置则跳过）；
- **幂等防重**：按 `event_id` 与规范化标题指纹双重去重，状态记录在 `--state-dir/notified.jsonl`（GitHub Actions 中走 `actions/cache`，绝不写入公开数据仓）；
- **密钥防泄漏守门（`SecretLeakGuard`）**：所有待落盘 JSONL 与待推送文本必须通过扫描，一旦检测到当前环境变量中的敏感值或常见 Token/Webhook 模式立即拦截。

### 3.4 申万一级行业（SW2021 L1）优先的 L2 对齐与规则重放（`labeling.py` & `scoring.py`）
- **外部行情读取**：原生零依赖支持 CSV 与 JSONL，检测已安装 `pyarrow` 时自动支持 Parquet；自动识别常见列名别名（`ts_code`/`symbol`/`code`，`trade_date`/`date`，`open`/`high`/`low`/`close`/`pre_close`，以及可选 `adj_open`/`adj_high`/`adj_close`）；
- **申万一级行业（SW2021 L1）与历史只读兼容**：读取 `rules/sector_etf_map.toml`（31 个官方申万 2021 一级行业 + `宏观与全市场` + `[legacy_aliases]`，每项均附已核对交易所真实简称 `etf_name` 与代理标记 `etf_is_proxy`）与 `rules/sw_l1_stock_map.json`（A 股全市场代码查表），在不改写历史不可变 L1 JSONL 的前提下，自动将旧版 12 行业名称（如 `能源化工`、`AI算力`、`半导体`、`金融券商`）只读归一到官方申万一级行业，并映射到精准基准行业 ETF（如 `电子 -> 电子ETF 159997.SZ`、`电力设备 -> 新能源ETF 516160.SH`、`机械设备 -> 机械ETF 159886.SZ`、`交通运输 -> 交通运输ETF 159666.SZ`、`非银金融 -> 证券保险ETF 512070.SH`、`石油石化 -> 石油ETF 561360.SH`、`基础化工 -> 化工ETF 159870.SZ`，暂无单一行业 ETF 的细分行业显式标注 `(代理)`），同时直接兼容个股/ETF 代码与 `--sector` 单行业聚焦验证；
- **零重算重放**：`score-replay` 读取外部 `rules/scoring_*.toml` 权重表与 `fade_gap_threshold_pct`（默认 `2.0%`），支持按 `event_type`、`sector`、`a_share_link_level`、`origin_market`、`score_bucket` 分组输出样本数、胜率、收益均值/中位数及高开见光死率。

### 3.5 薄层 STDIO MCP 服务（`mcp_server.py`）
- 纯标准库实现的 JSON-RPC 2.0 STDIO 服务（逐行 JSON 通信，支持 Content-Length 帧与换行帧双兼容），暴露 9 个工具：
  - `list_events`：按日期/行业/事件类型/关联级别查询 L0+L1 归档；
  - `render_digest`：渲染指定日期 Markdown 日报；
  - `score_replay`：传入任意 `rules/scoring_*.toml` 路径即时重放 L1+L2 统计；
  - `collect_now`：触发单次采集（支持 `dry_run=true`）；
  - `impact_report`：输出 31 申万行业情绪 × 实盘 ETF 涨跌对照、突发供应链冲击雷达及严格 PIT 实证统计；
  - `source_scorecard`、`daily_brief`、`live_quotes`：数据源记分卡、白话简报与公开实时行情快照；
  - `get_macro_sector_signals`：自上而下输出海外风险总闸门 + A 股 7 大宏观板块双周期轮动信号（支持按单板块过滤）。

### 3.6 零大模型分类视图、重宏观轻个股的 Sentiment v2 与交互式实时面板（`sessions.py`、`sentiment.py`、`chart_card.py`、`dashboard.py`、`views.py`、`digest.py`）
- **统一 `UTC+08:00` 与 A 股交易时段对齐（`event_radar/sessions.py`）**：
  - 所有海外新闻（美东 `-05:00`、`EST`/`PST`/`GMT`/`UTC` 等）在 L0 入库与内存读取时统一换算为 `UTC+08:00`；
  - 严格对齐 A 股开盘集合竞价截止线（`09:25:00+08:00`）与收盘线（`15:00:00+08:00`），提供 4 个标准交易视图窗口：`rolling`（综合存续，含衰减与反转覆盖）、`pre_open`（上一交易日 15:00 ~ 今日 09:25，作用于今开）、`session_day`（上一交易日 15:00 ~ 今日 15:00，严格对齐当日收盘 ETF，绝不混入盘后）、`post_close`（今日 15:00 后新增，作用于下一交易日开盘），并向下兼容 `morning`/`evening`/`full`；
  - **48 小时冷启动旧闻过滤**：若 `(captured_at - published_at) > 48h`（如首次接入 RSS 拉到的多日历史文章），自动排除出当日情绪打分与日报精选，但保持 L0/L1 不可变底稿完整；巨潮晚间次日披露日公告（负时差）完整保留。
- **Sentiment v2（申万 31 一级行业 · 宏观置顶 · 轻个股权重 · 交易日衰减与反转覆盖）**：
  - 严格零 L1 主观打分：先做**跨源同事件聚类去重**（保留最早 PIT 捕获时刻防止延迟转载重置衰减），再按 `rules/sentiment_v1.toml` 确定性聚合，并将 `宏观与全市场` 固定置顶且独立缩放；
  - **重宏观/行业、轻个股权重**：外置 `impact_scope_multiplier` 将 `macro`（`1.40`）与 `industry`（`1.25`）设为高权重主轴，将单一公司级公告 `company` 大幅降权（`0.22`），避免单只个股的常规公告（理财/董事会/人事/减持）淹没宏观与全行业大势；交互面板默认启用 `🏛️ 宏观/行业` 筛选（一键可切回 `全部(含个股)`）；
  - **按已完成的 A 股 `15:00` 收盘次数 `k` 阶梯衰减（`gamma^k`）**：周末及隔夜休市期间 `k = 0`（权重保持 `100%` 冻结不衰减）；不同事件类型与权威度采用差异化留存系数，有效权重 `< 0.10` 自动淘汰；
  - **同主题政策/宏观反转覆盖**：在同主题锚点（如美关税贸易、美联储利率、芯片出口管制、国内货币财政、地缘冲突能源、加密监管 ETF）或同实体叙事内，若后续出现极性反转或含辟谣/豁免/暂缓/澄清信号且权威度不低于旧消息（传闻绝不覆盖官宣），自动将旧事件折减（权威覆盖 `0.10` / 同级口径分歧 `0.50`）并标记 `superseded`。
- **零大模型派生视图与实时 HTML 面板**：`event-radar build-views` 纯本地读 `data/l0 + data/l1`（**0 次大模型 API 调用**），在数据仓派生：
  - Markdown 分类导航：`views/README.md`、`views/daily/YYYY/YYYY-MM-DD.md`（含分行业多空催化表）、`views/by_sector/<申万一级行业>.md`、`views/by_type/<类型>.md`（自动清理旧自定义行业残留及已下线的历史视图文件）；
  - 零外部 CDN 依赖的单文件交互式情绪看板：`views/dashboard.html` 与 GitHub Pages 页面 `docs/dashboard.html`（配套轻量 `docs/meta.json` 与 `docs/.nojekyll`），采用与星图完全统一的暖纸/暖炭编辑风设计系统，顶置「宏观大环境风向 × 全球核心行情」（六大宏观板块 + 8 路可点击直达价格详情的全球实时行情），再下钻通俗易懂的「各行业好坏消息冷暖榜」（31 个主要行业均附括号通俗说明）与默认按源头发布时间倒序的新闻明细流（支持一键切换 `按发布时间` / `按捕获时间` / `按影响权重` 与 `全部信源` / `一手+专线`，并显式标注信源层级与 `发布→捕获` 延迟分钟数）；提供实时跳动北京时间（UTC+8）、4 个交易对齐窗口、可折叠 7×24 采集推送时间表与 180 秒无闪烁智能自动刷新；绝不改动 `data/` 不可篡改底稿；
- **Telegram 双形态高清简报**：
  - 存在可选 `Pillow` 环境时（如 Actions 简报任务），`event_radar/chart_card.py` 在**纯内存中渲染 2x 高清深色双向柱状图卡片 PNG（零落盘、零入 Git）**，由纯标准库 `multipart/form-data` 通过 `sendPhoto` 推送并附 `📊 打开交互情绪面板` 按钮，紧随一条静音（`disable_notification=true`）无代码框精选简报 + 日报/行业按钮；
  - 无 `Pillow` 依赖时自动优雅降级为单条原生 `<blockquote>` 清爽文字卡片简报（≤ 3800 字符），保持核心零强制第三方依赖。

### 3.7 官方政策、一手财经直连与信源分层治理（`sources/gov_cn.py`、`sources/rss.py`、`provenance.py`）
- **中外权威政策与一手直连扩展**：纯标准库 `GovCnPolicyAdapter`（直连中国政府网官方 `ZUIXINZHENGCE.json` 与经济要闻 JSON），并覆盖美联储（`<div id="article">` 精准正文摘句 `enrich_stub_snippet` 且跨月重复标题不再被去重误杀）、欧洲央行（ECB）、日本央行（BOJ）、英国央行（BoE）、国际清算银行（BIS）、美国能源信息署（EIA）、WSJ Markets、FT Markets、Bloomberg、CNBC、东方财富与华尔街见闻 7×24 专线；同时对 Google News 等第三方聚合源配置 `max_age_hours` 强制时效截断，显著减少陈旧二手转载延迟。
- **部委官网 HTML 列表直连（`sources/html_list.py`，`type = "html_list"`）**：对无 RSS/JSON 的官方站（央行、发改委、财政部、商务部、证监会，source id 统一 `gov_cn:*` 归入 `tier1_official`）通用解析列表页 `<a>` 行；可配 `link_pattern`、`include/exclude_keywords`、`max_age_days`。日期严格取自同一行（含 URL 内 `tYYYYMMDD_`），设置 `max_age_days` 时无日期行一律丢弃以守 PIT；单站改版仅该源失败，不影响其余源。
- **工信部检索接口直连（`sources/miit_search.py`，`type = "miit_search"`）**：工信部文件发布页由 JS 渲染，适配器直连其公开 JSON 检索接口（`search-front-server/api/search/info`，`cateid`/`page_size` 可配），时间戳取 `publishtime` 毫秒转 UTC+8；接口返回 `success=false` 时抛错，由单源隔离机制记录为 error，不影响其余源。`html_list` 另支持从 URL 提取日期（`tYYYYMMDD_`、`/YYYY/M/D/`、`/YYYY/MMDD/`），已接入外汇局、国家医保局、科技部、发改委规划文件栏目。
- **信源三级分类、时差透明与非金融杂讯降权（`event_radar/provenance.py`）**：
  - 将所有来源确定性分为 `tier1_official`（🏛️ 一手官方）、`tier2_wire`（📡 财经专线）、`tier3_aggregator`（🔗 第三方聚合，并自动提取原文媒体的 `origin_publisher`）；
  - 跨源聚类去重时严格优先保留 `tier1_official > tier2_wire > tier3_aggregator`，并同时保留最早源头 `published_at` 与最早 PIT `captured_at`；当 `captured_at - published_at >= 30 分钟` 时在 UI 显式显示 `⏱ 延迟 XhYm` 徽章；
  - 对缺乏任何金融/宏观/大宗锚点的纯地方治安或政务网站故障新闻（`is_non_financial_local_incident`）施加 `0.28×` 降权，杜绝无关事件排在央行决议之前。
- （注：早期试验性静态 Canvas 全景页面已正式下线移除，产业链追踪能力统一升级并收敛至下方 `3.8` 节的时间线 + 节点星图引擎。）

### 3.8 双市场（A股 / 美股）投研总览、世界宏观多专题星图与跨市场产业链引擎（`dual_market.py`、`dashboard.py`、`path_tracker.py`、`chain_pages.py`、`quotes.py`）
- **统一三栏投研导航与渐进披露架构（`docs/index.html` + `docs/tracker.html` + `docs/chains.html`）**：
  1. **GitHub Pages 默认首页 · 双市场投研总览（`docs/index.html`，兼容 `docs/dashboard.html`）**：
     - **双时区交易状态锚栏**：实时显示北京时间（UTC+8 · A股盘前/盘中/盘后）与美东时间（ET · 美股盘前/盘中/盘后/昨夜已收）及快照时间，杜绝跨市场时差误判；
     - **顶部全球宏观总情绪条**：零 LLM 确定性规则汇总全球跨市场宏观冷暖，并并排展示 7 大全球定价基准（10Y 美债、DXY 美元、离岸人民币、VIX、布伦特原油、COMEX 黄金、LME 伦铜），点击任意项一键钻入世界宏观星图对应节点；
     - **左右双栏分市场架构**：左栏 **🇨🇳 A 股 & 中资市场**（中国专属宏观情绪条 + 6 核心指数 + 5 大主题分组覆盖全部 31 申万行业与场内 ETF 涨跌共振），右栏 **🇺🇸 美股 & 全球科技/大宗**（美股专属宏观情绪条 + 6 核心基准 + 6 大美股核心板块 ETF/龙头锚）；双方细分板块自动挂载关联的跨市场深度产业链入口；
  2. **世界宏观全景星图 & 可扩展宏观专题子图（`docs/tracker.html` · `tracker-bundle-v5`）**：
     - **世界宏观总骨架（`rules/macro_map.toml` v3）**：严格遵循 4 层 20 节点纯投资因果结构（`Layer 1 政策与地缘总闸` → `Layer 2 全球金融定价齿轮箱` → `Layer 3 全球大宗与要素` → `Layer 4 全球资产与产业入口`），内置 4 大宏观剧本透镜（`💧 美元流动性` / `🔥 地缘通胀资源` / `🇨🇳 中国政策外需` / `🤖 全球科技电气化`）；
     - **插件化可扩展宏观专题子图（`rules/macro_topic_*.toml`）**：首批内置 **🇺🇸 美国宏观与美元流动性**、**🇨🇳 中国政策与信用周期**、**🌐 全球地缘关税与大宗供给** 3 大深度专题，支持后续按 TOML 无限扩充；
     - **正/反向传导极性边与白话因果说明书**：每条连线显式声明 `effect`（`positive` 绿色实线 ↗ 同向推升 / `negative` 红色虚线 ↘ 反向压制 / `mixed` 琥珀色 ⇄ 结构分化）、画布简明公式 `relation_label`（如 `美债利率↗ ⇒ 纳指估值↘`）及完整白话解释 `mechanism_zh`；悬停连线或点击节点即可查看完整上下游因果机制与内嵌 60 日价格走势图（Sparkline），并支持 `?view=<id>&node=<node_id>` 精准直链；
  3. **插件化跨市场深度产业链库（`docs/chains.html` & `docs/chains/<chain_id>.html`）**：
     - 每份 `rules/tracker_*.toml` 声明 `markets`、`parent_sectors`、`us_sectors`、`parent_macro_nodes` 与 `macro_topics`，新增产业链 TOML 即可自动挂接首页左右分栏、星图底部 Dock 与产业链百科库，零硬编码改动。
- **多源零依赖全景实时 + 历史行情引擎（`event_radar/quotes.py`）**：
  - 纯标准库 `urllib` 组合 **Sina Finance + Yahoo Finance v8 + Eastmoney 兜底**，覆盖全球宏观指标（美债/美元/VIX/汇率）、国际与国内能源/金属/化工/航运期货、美股核心行业 ETF（`QQQ`/`SMH`/`XLK`/`XLE`/`XLF`/`XLI`/`XLV`/`XLY`/`TLT`/`XBI`）与科技龙头、A股宽基（沪深300/上证/创业板/科创50/恒生科技）及全部 31 个申万行业 ETF，写入派生 `views/quotes.json` 与 `views/price_history.json`。

### 3.9 零成本 Cloudflare Workers 精准定时调度器（`scripts/cf_worker_cron.js` & `workers/cron-dispatcher/wrangler.toml`）
- **职责定位**：为规避 GitHub Actions 免费仓库原生 `schedule:` 延迟/丢包，提供零第三方依赖的 Cloudflare Workers 定时调度器，以 `*/15 * * * *` Cron Trigger 精准调用代码仓 `POST /repos/{owner}/{repo}/dispatches`（`repository_dispatch`）。
- **智能时段节拍（`CADENCE_MODE = "smart"`，默认）**：在 Worker 内部按 `UTC+08:00` 判定：每日 `08:25–08:35` 与 `20:25–20:35` 固定触发 `both`（`morning`/`evening` 简报）；工作日 A 股盘中与晚间/美股时段每 15 分钟触发 `collect`；工作日 `16:00–17:59` 错峰每小时 1 次；周末每 30 分钟 1 次；可随时切换为全天 15 分钟。
- **零密钥泄漏与安全联调**：`wrangler.toml` 严禁硬编码个人仓库或密钥；Worker 暴露只读 `GET /health` 及可选鉴权 `POST /trigger`（常量时间比对）。

### 3.10 历史归档说明：万物价格墙与生活单品专题
- 早期面向消费者的“万物价格墙与生活单品（猪肉/牛肉/汽油/金饰/手机/AI 订阅）”已完整打标归档于 Git Tag **`archive/price-wall-v1`**，以便未来随时独立拆出新项目；当前主仓与数据仓构建流已自动清理旧 `prices.html` / `prices/` 派生文件，100% 聚焦全球宏观与跨市场投资研究（原价格墙中有投资价值的大宗与宏观期货基准已保留在 `quotes.py` 并直接嵌入宏观星图节点走势图）。

### 3.11 投研主线指挥台：海外供应链角色穿透、31 行业 ETF 共振对照与零大模型 PIT 实证台（`supply_chain.py`、`impact.py`、`rules/supply_chain_entities.toml`）
- **全球/台系供应链实体角色穿透（`event_radar/supply_chain.py` & `rules/supply_chain_entities.toml`）**：
  - 外置声明式产业链枢纽图谱（覆盖鸿海精密/富士康、广达、纬颖、台积电、ASML、SK 海力士、美光、长鑫/长存、中芯国际、英伟达、立讯、维谛、安费诺、中际旭创/新易盛等 19 个关键节点）与 6 类重大冲击模式（网络攻击/数据泄露、停产断供/项目暂停、出口管制/制裁、涨价紧缺、监管合规风险、大单扩产）；
  - 当突发新闻提及「鸿海精密系统遭网络攻击」而未写明 A 股代码或代工身份时，自动穿透标注 **`英伟达最大 AI 服务器代工厂 (ODM) -> 601138.SH 工业富联`**（`core_supply_chain`），同步评估「局部可控/未伤财务」与「实质停摆」的严重度系数，并列出反向对冲方向（如网络安全 -> 计算机 ETF 512720.SH）；
  - 针对**历史已冻存的只读 L1 JSONL**，在 `sentiment.py` 与 `impact.py` 读取阶段无侵入地执行只读实体穿透修正，绝不覆盖历史 `.jsonl`；同时在 `notifier.py` 增加 `supply_chain_shock` 门禁，对具备全球核心供应链外溢效应的突发中断（`alert_on_shock = true`）开放被动预警，并保留单家公司常规负面必须命中自选池的严格防打扰策略；
  - 信源覆盖层在 `sources/rss.py` 新增 `include_keywords` / `exclude_keywords` 过滤机制，并通过 `rss:ithome_supply`、`rss:36kr_tech`、`rss:gnews_supply_odm`、`rss:gnews_supply_shock`、`rss:gnews_en_supply_shock` 精准补齐 ODM 代工与运维安全盲区。
- **情绪引擎去噪、通稿防刷榜与非线性校准（`sentiment.py`、`provenance.py`、`config.py`、`rules/sentiment_v1.toml`）**：
  - 修复英文词边界误杀（如 `iNFLows`/`iNFLation` 误命中体育词 `nfl`），封堵海外游戏娱乐（GTA 6 等，含「人民币」金额字样）、非金融军事摩擦及不含中国锚点的海外财政/央行误匹配 `cn_policy`；
  - 引入无关键数字常规会议/工作方案的 `[boilerplate]` 降权与跨多行业泛化通稿扩散系数（`multi_sector_spray_exponent`），叠加 `[saturation]` 单侧边际递减排序加权（`1 / (1 + slope * k)`）与双曲正切归一情绪指数 `sentiment_index ∈ (-100, +100)`；
  - 利用主题/实体倒排索引将跨源聚类与反转覆盖优化至线性时间复杂度，并借助 `config.py` `_keyword_match` 子串短路使大规模全归档重算提速超过 10 倍。
- **31 行业 ETF + 链上核心股 180 日行情与严格 PIT 实证台（`quotes.py`、`impact.py`、`dashboard.py`）**：
  - `quotes.py` 扩展 `_A_SHARE_CHAIN_STOCK_SPECS`（工业富联 `601138.SH`、中芯国际 `688981.SH`、中际旭创 `300308.SZ` 等）及 `_sina_history_spec_map()` 全量 31 申万行业 ETF，同时从新浪盘口同步 `open`/`high`/`low` 实现真实开盘跳空 `gap_pct` 与 5 日累涨追踪；
  - `impact.py` 暴露 `build_market_impact_report`、CLI `event-radar impact-report` 与 MCP `impact_report` 工具，产出 `market_pulse`（12 路中/港/美/宏观实时与 5 日脉搏）、`sector_alignment`（31 申万行业情绪指数 vs 实盘 ETF 的共振/背离矩阵）、`top_shocks`（按故事聚类去重的突发冲击雷达）及 `pit_impact_stats`（严格基于 `L0.captured_at` 对齐 T+1 跳空、盘中、T+1 收盘、命中率与个案对照表），并内嵌于 `dashboard.html` 与 `views/impact.json`。

### 3.12 一手结构化数值源、快讯跨源去重、数据源记分卡与产业链 Schema v2
- **结构化事实框架与跨源自动去重（`sources/structured.py`、`sources/fact_builders.py`、`sources/base.py`）**：
  - `load_source_configs()` 自动加载 `config/sources.d/*.toml` 分片注册表（重名 id 忽略）并支持 `adapter = "<module>:<Class>"` 懒加载、`active_hours_utc8` / `active_weekdays`（UTC+8 交易/发布时间窗门禁，窗外自动 `SourceSkippedError` 省配额）；
  - 所有结构化适配器将原始接口数据归一化后交给共享 `fact_builders.py` 构造 `StructuredFact`，生成与提供商无关的规范去重 URL（`…?er_fact=<fact_kind>:<fact_key>`）：同一真实事实被多个源（如上交所官网 vs 东财 vs Tushare，或国家统计局 vs 经济日历，或上期所 vs Tushare 期货）先后抓到时，L0 URL 去重保证**最快一手源胜出**；
  - `L1Extractor.extract_one()` 检测到 `metadata["structured_l1"]` 直接走零大模型短路 `build_structured_l1()`（`model_version = "struct-v1"`），按股票/ETF 代码自动补齐申万 2021 一级行业与 `a_share_link_level`，彻底不消耗 LLM 额度；
  - **门禁与日报分离**：`evaluate_alert_gate()` 对 `struct-v1` 严格防刷屏——仅在命中运行时自选（`watchlist_struct`）或宏观实际 vs 一致预期超阈值（`macro_surprise`）时实时推送，其余沉淀至 Markdown/Telegram 日报的 `## 0. 结构化数据信号` 分组面板（预期差 / 资金流向 / 股东与资本动作 / 日历前瞻 / 商品期货）。
- **三大一手结构化源家族（一手爬虫优先 + Tushare 独家因子/兜底）**：
  1. **A 股（`config/sources.d/ashare_struct.toml`）**：上交所官网 `sse_data.py`（大宗交易、ETF 日度份额变动）、东方财富数据中心 `eastmoney_data.py`（沪深北全市场业绩预告/快报、含收盘价折溢价大宗交易、重要股东增减持、股份回购、未来 14 日解禁与 7 日解禁日历、龙虎榜机构专用席位净买、两市两融余额、机构密集调研、北向成交额），以及 Tushare `tushare_struct.py`（独家卖方一致预期修正 `report_rc`、涨跌停/炸板/连板情绪 `limit_list_d`、同花顺行业资金流 `moneyflow_ind_ths`、沪深宽基与 31 行业 ETF 申赎 `fund_share` 及跨源兜底）。
  2. **中美宏观与美股（`config/sources.d/macro_us.toml`、`rules/macro_indicators.toml`）**：国家统计局 `macro_cn.py`（直爬 `stats.gov.cn/sj/zxfb/` 公报提取 CPI/PPI/PMI/社零/工增/固投 + Tushare M2/社融补齐）、美国财政部 `macro_us.py`（TreasuryDirect 2Y~30Y 美债拍卖收益率/投标倍数/海外间接获配对比近 6 次均值）、美国劳工统计局 BLS API（可选 `BLS_API_KEY` 走 v2）、全球宏观预期差与 7 日日历 `eco_calendar.py`（驱动 47 个中美欧日规范指标）、SEC EDGAR `sec_form4.py`（16 家核心美股 AI/科技龙头 Form 4 XML，只保留公开市场 `P`/`S` 过滤扣税/行权噪音）及美股重点科技/中概财报 `us_earnings.py`（东财美股财报实绩 + 可选 Nasdaq 一致预期/日历）。
  3. **国内商品期货（`config/sources.d/futures_cn.toml`、`rules/futures_products.toml`）**：覆盖 5 大交易所 46 个实盘核验主力品种（含多晶硅 `PS`、碳酸锂 `LC`、工业硅 `SI`、欧线集运 `EC` 等），上期所/INE 一手直爬 `kxYYYYMMDD.dat`（自动跳过盘中未收盘空值），Tushare `fut_daily` 无缝兜底广期所/大商所/郑商所（海外 GitHub Actions Runner 对深交所、大商所、郑商所、广期所、海关总署官网及 Nasdaq API 存在地域限流或 403，自建国内 VPS 运行 `scripts/vps_cron.sh` 可直连全部国内站）。
- **快讯跨源近重复过滤与数据源价值记分卡（`dedupe.py`、`scorecard.py`）**：
  - `collect` 在 L0 写入前执行 `filter_flash_near_duplicates()`（针对 `flash:*` 源在 6 小时窗口内按 CJK 2-gram + 词元 Jaccard `>= 0.60` 且标题数字一致去重，最快快讯源胜出、同源跟进与非快讯官方源绝不误删；可通过 `EVENT_RADAR_FLASH_DEDUPE=0` 关闭），实测削减约 20% 快讯冗余；停用与 `rss:fed_all` 重复的 `rss:fed_press_all` 及零关联度 `rss:bis_speeches`；
  - 新增 `event-radar source-scorecard --data-dir ... --days 7` 零大模型命令，输出各数据源 L0/L1 占比、噪声率、有效关联率、突发率、结构化占比及（有 L2 时的）T+1 开盘缺口方向一致率。
- **产业链 Schema v2 与中国 AI 公司上下游图谱（`path_tracker.py`、`chain_pages.py`、`rules/tracker_cn_ai.toml`）**：
  - 向后兼容 `tracker-v2`：节点新增 `companies = [{name, code, note}]` 与 `cn_codes` / `hk_codes` / `us_tickers` / `futures_products`，匹配引擎优先按精确股票/ETF 代码与期货 `er_fact` 归集结构化事实（不被 `exclude_keywords` 否决、不折为常规公司噪点、并在子页卡片展示结构化数值与代码表）；连线保留 v1 传导枚举 `relation`，扩展商业关系 `biz_relation`、公开来源依据 `evidence` 与置信度徽章 `confidence`（`official` / `media_reported` / `inferred`）；
  - 新增 `rules/tracker_cn_ai.toml`（24 节点、12 条公司级路由、66 条带证据上下游边、143 个实盘核验 A/H/美股代码，涵盖 DeepSeek、阿里通义、字节豆包、腾讯混元、华为昇腾/盘古、百度文心、Kimi、智谱 `2513.HK`、MiniMax `0100.HK`、阶跃星辰、科大讯飞 `002230.SZ`、商汤 `0020.HK` 的国产芯片/光铜/服务器/AIDC/液冷供电上游与 Agent/多模态/端侧/政企/智驾下游），并同步将 `tracker_ai_tech.toml` 与 `tracker_nvidia_ai.toml` 升级至 v2。

### 3.13 信源并发治理、零外部文件自动 L2 回填、白话一眼看懂与双云图轻量化（`briefing.py`、`labeling.py`、`dashboard.py`、`digest.py`、`chart_card.py`）
- **按域名分桶并发采集、XML 容错与信源净化（`sources/base.py`、`sources/rss.py`、`sources/eastmoney_data.py`、`config/sources.toml`）**：
  - `collect_all_sources()` 升级为按 `host` 分桶的 `ThreadPoolExecutor` 并发（默认 `6` 线程，支持 `EVENT_RADAR_COLLECT_WORKERS`），不同域名并行拉取、同域名串行并自动礼貌节流（`news.google.com` 间隔 `1.1s` 消除 `HTTP 429`，`sec.gov` 间隔 `0.25s`），同时严格保持返回顺序确定性与单源隔离；
  - `parse_rss_or_atom()` 内置 `_sanitize_xml_bytes()` 兜底（清洗非法控制字符并转义裸 `&`），修复国内科技源（如 `rss:36kr_tech`）XML 解析中断；`RssSourceAdapter` 新增 `exclude_regex` 支持；
  - 新增港股通南向资金成交额（`em:southbound`，走东方财富 `RPT_MUTUAL_DEAL_HISTORY` `MUTUAL_TYPE=002/004/006`，归入 `struct-v1` 资金流向面板）、美联储高官演讲（`rss:fed_speeches`）与港股核心科技动态（`rss:gnews_hk_tech`）；停用已归档生活单品源、401 失效源及 17 条高重叠 Google News 重复查询，并将 `sec_edgar:bigtech` 中与股票主线无关的 `COIN` 替换为 `ORCL` 与 `ANET`，`deepseek_search:focus` 聚焦 7 路高价值盲区查询。
- **零外部文件自动 L2 PIT 回填（`labeling.py` & `cli.py` & `collect.yml`）**：
  - 新增 `load_bars_from_price_history()` 与 CLI 参数 `event-radar label-impulse --from-price-history --write-l2`，纯标准库直接读取数据仓 `views/price_history.json` 中已持续采集的 31 申万行业 ETF 与核心链上股 180 日 OHLC 日线，按严格 PIT（`L0.captured_at` 09:25 截断）自动落盘 `data/l2/`，彻底打通 `source-scorecard` 命中率与 `score-replay` 实证闭环；
  - `.github/workflows/collect.yml` 在每日早晚 `digest` / `both` 任务自动执行 `--from-price-history --write-l2`，并在常规 15 分钟 `collect` 后跳过 `build-views --refresh-quotes` 重复拉行情（节省约 45 秒/次）。
- **情绪刻度防饱和校准、同事件故事聚类与产业链匹配提速（`sentiment.py`、`dual_market.py`、`supply_chain.py`、`rules/sentiment_v1.toml`、`rules/supply_chain_entities.toml`）**：
  - `rules/sentiment_v1.toml` 引入动态均衡分母 `balance_scale = 0.42`（`denom = max(1.0, index_scale + balance_scale * (bull + bear))`）与校准后的 `bear_bias = 1.08`，彻底解决活跃窗口大量板块情绪指数锁死 `-100` / `+100` 的量程饱和问题；
  - 跨源聚类增加高频停用 2-gram 剪枝（防倒排桶爆炸）及「同实体 + 同事件/同股票代码（24~36h）」故事折叠，导出公共 `dedupe_story_pairs()` 供 `digest.py` 折叠同条新闻并标注 `🔥 N家报道`；
  - `supply_chain.py` 以 C 级小写子串短路过滤前置替代全量正则循环（全量情绪计算提速 >2×），并将 `DeepSeek` 拆分为独立节点 `domestic_ai_labs`、收紧 `coherent_lumentum` 别名消除机器人融资误匹配。
- **「一眼看懂」白话结论、双交互云图与轻量化首页（`briefing.py`、`dashboard.py`、`chart_card.py`、`views.py`）**：
  - **纯规则实时层（0 LLM，每 15 分钟随 `build-views` 更新）**：`event_radar/briefing.py` 提供 31 申万行业与美股板块日常白话词典（`SECTOR_PLAIN_NAMES` / `US_SECTOR_PLAIN_NAMES`）、16 项宏观术语白话提示（`PLAIN_GLOSSARY`）、5 档市场天气（`☀️ 暖风偏多` / `⛅ 结构分化` / `☁️ 震荡观望` / `🌧️ 偏冷承压` / `⛈️ 风险偏多`）、一句话大白话总评、3 张速览胶囊（`🔥 最热主线` / `🛡️ 避雷焦点` / `🔀 最大反差`）、双市场板块热力云图数据（`build_sector_cloud_data`）、今日热词云图（`build_topic_word_cloud`）及结构化数据 4-Tab 面板（`build_structured_signals_panel`）；
  - **早晚 1 次可选轻量润色（`digest` 专属，可通过 `--no-polish` 关闭）**：当配置 `LLM_API_KEY` 时，早晚 `digest` 额外触发至多 1 次轻量调用将当日规则摘要润色为更自然的白话总评，强制校验禁止买卖建议/预测正则与 `SecretLeakGuard` 后缓存至 `views/daily_brief.json`；无 Key 或异常时静默回退至规则白话总评，绝不修改历史 L1 JSONL；
  - **首页视觉重构与 >85% 体积瘦身（`dashboard.py` & `views.py`）**：首页默认采用 **🎓 小白白话模式** + **🔴 红涨绿跌（A股惯例，一键可切 🟢 绿涨红跌与 🧠 专业投研）**，首屏内嵌零 CDN 纯原生 JS **Squarified Treemap 板块热力云图**（支持按今日涨跌 / 按消息冷暖切换，点击板块弹出明细抽屉）与 **互动热词云图**（点击热词筛选相关事实）；通过共享 `events_pool` 消除重复事件对象、精简历史多窗口矩阵及将 `docs/dashboard.html` / `views/dashboard.html` 改为 ~450B 自动跳转桩，将单次构建产出从 ~40 MB 压缩至 ~2 MB，且 `build-views` 默认增量仅重绘最近 2 天每日 Markdown（传 `--rebuild-all` 可全量重生成）；
  - **Telegram 高清卡片升级（`chart_card.py`）**：默认采用 A 股红多绿空配色（`color_scheme="cn"`，可选 `"intl"`），顶部新增白话总评横幅与 `#热词` 标签栏，便于忙碌投资者 3 秒掌握大势。

### 3.14 生产数据自愈、L2 闭市门禁、产业链子页瘦身、告警防刷屏与 L1 批处理（`quotes.py`、`labeling.py`、`chain_pages.py`、`notifier.py`、`extractor.py`、`mcp_server.py`、`templates/`）
- **行情真实交易日与周末/节假日/盘前假 K 线自愈（`quotes.py`、`labeling.py`、`scorecard.py`、`scoring.py`）**：
  - `parse_sina_quote_trade_date()` 从新浪盘口原生字段提取交易所真实交易日 `trade_date` 写入 `views/quotes.json`（保留 `as_of` 记录采集时间）；`merge_live_quotes_into_history()` 与 `_normalize_ohlc_bars(drop_weekends=True)` 严格禁止写入周六/周日假 K 线，并拦截节假日或开盘前与上一交易日 OHLC 完全一致的克隆 bar，盘中直接采用交易所权威 OHLC 杜绝前日低点污染当日 K 线；
  - `should_refresh_price_history()` 将全量 149 标的 180 日 K 线同步按需节流至每日关键闭市窗/过期时刷新，常规 15 分钟盘中 `collect` 仅做 1 次轻量实时行情批量拉取并合并当日 bar；
  - `load_bars_from_price_history()` 默认剔除周末 bar 及 A 股 15:05 UTC+8 收盘前未收盘当日 bar，杜绝盘中快照价冻死只追加 L2 JSONL；`scorecard.py` 与 `scoring.py` 在读侧统一按 `(event_id, target_symbol)` 取最高 `horizon_days` 去重并过滤历史周末脏行，绝不篡改历史 JSONL。
- **产业链子页瘦身与分类视图滚动窗口（`chain_pages.py`、`path_tracker.py`、`views.py`）**：
  - `build_chain_pages()` 引入节点配额均衡裁剪 `_slim_chain_for_subpage(max_non_routine=260, max_routine=40)`，并在 `tracker.html` 与 `chains/*.html` 序列化时剔除前端未消费的原始 `l2` 数组与冗余重复 `title`，将单张产业链子页体积由 3.4 MB 压降至 <350 KB；
  - `build_archive_views()` 的 `by_sector` / `by_type` 扫描默认限定滚动窗口（`max_category_days=45`），保持长期运行 O(window) 常数级构建耗时。
- **实时告警门禁收紧、防刷屏聚合与简报幂等（`notifier.py`、`storage.py`、`cli.py`）**：
  - `evaluate_alert_gate()` 对非自选实时推送强制拦截 `rumor_or_commentary` 与 `event_type == "other"`；`NotificationDispatcher.dispatch_events()` 支持优先级排序与单轮上限防刷屏聚合（`NOTIFY_MAX_SINGLE_PER_RUN`，默认 5 条单卡，溢出自动合并为 1 条汇总卡片）；
  - `NotificationStateStore` 新增 14 天自动 TTL 裁剪与早晚简报槽位幂等（`is_digest_sent` / `mark_digest_sent`），防止 GitHub `schedule` 与 Cloudflare Worker `repository_dispatch` 偶发重叠双发简报。
- **L1 申万行业强制归一化、公告代码保真、微批处理与信源容错（`extractor.py`、`dedupe.py`、`sources/rss.py`、`sources/base.py`）**：
  - `L1Extractor._postprocess_llm_payload()` 强制将 LLM 返回的行业经 `SectorMap.normalize_sector_name()` 映射为标准申万 2021 一级行业，并保留 `cninfo:` / 显式股票代码经 `sw_l1_stock_map.json` 查得的官方代码与行业；新增 `extract_batch()` 微批并发抽取（`LLM_BATCH_SIZE=6`，异常自动单条/规则降级），大幅减少重复 System Prompt 消耗；
  - `dedupe.py` 扩展 `DEFAULT_AGGREGATOR_PREFIXES = ("flash:", "rss:gnews_")`，对 Google News 剥离末尾媒体后缀并执行跨站/站内多源近重复折叠；`rules/l1_fallback_rules.toml` 增补英文博彩/优惠码广告噪声前置拦截；
  - `parse_rss_or_atom()` 增补纯标准库宽松正则兜底解析器 `_parse_rss_lenient()` 修复不规范 XML 源；`sources/base.py` 针对 HTTP 429/503 增加单次礼貌退避重试与同域名自适应拉长间隔（`news.google.com` 默认 1.8s）。
- **Workflow 单遍构建、MCP 工具升级与模板模块化（`.github/workflows/collect.yml`、`mcp_server.py`、`event_radar/templates/`）**：
  - `digest` 子命令新增 `--polish-only` / `--refresh-quotes` / `--state-dir` / `--force-notify`，`collect.yml` 在 `build-views` 之前先完成可选白话润色，彻底消除重复 `build-views` 与二次 commit，并按状态文件 SHA-256 仅在变更时回写 Actions Cache；
  - MCP `list_events` 修正为按时间倒序返回最新事件、`impact_report` 收窄至 7 日窗口，并新增 `source_scorecard`、`daily_brief`、`live_quotes` 三个只读工具；
  - 将 `dashboard.py`、`path_tracker.py`、`chain_pages.py` 中内嵌的 4 份大型 HTML/CSS/JS 模板抽离至纯标准库加载的 `event_radar/templates/*.html`。

### 3.15 中美双市场 L2 多基准超额收益、事前 5 日涨跌幅与美股严格 PIT 对齐（`quotes.py`、`models.py`、`storage.py`、`labeling.py`、`scoring.py`、`scorecard.py`）
- **宽基与大小盘风格基准补齐（`quotes.py` & `briefing.py`）**：
  - A 股新增 **中证500（`CSI500` / `sh000905`）**、**中证1000（`CSI1000` / `sh000852`）**、**中证2000 ETF（`CSI2000` / `sh563300`）**，与既有的 `CSI300`、`CYB`、`STAR50` 共同构成覆盖大/中/小/微盘与双创风格的 6 路基准；
  - 美股新增 **标普500 ETF（`US_SPY` / `gb_spy`）**、**罗素2000 小盘 ETF（`US_IWM` / `gb_iwm`，美股版中证1000）** 及重点科技标的 `AMZN`、`ORCL`、`ANET`，与既有的 `US_QQQ`、`SPX`、`NDX`、9 只美股行业 ETF（`US_SMH`/`US_XLK`/`US_XLE`/`US_XLF`/`US_XLI`/`US_XLV`/`US_XLY`/`US_TLT`/`US_XBI`）及核心科技龙头同步采集 180 日 OHLC 历史。
- **L2 向后兼容 Schema 扩展与单调只追加富化（`models.py` & `storage.py`）**：
  - `L2ImpulseRecord` 新增全默认值可选字段：`market`（`"A_share"` | `"US"`）、`benchmark_symbol`、`t1_close_pct`、`pre_5d_ret_pct`、`pre_5d_excess_pct`、`excess_gap_pct`、`excess_t1_intraday_pct`、`excess_t1_close_pct`、`excess_t3_pct`、`excess_t5_pct` 与 `excess_by_benchmark`（一次标注同时保存所有可用基准的 `gap` / `t1_intraday` / `t1_close` / `t3` / `t5` / `pre_5d` 超额）；
  - `storage.append_l2()` 按 `(event_id, target_symbol, horizon_days, benchmark_symbol)` + `excess_by_benchmark` 覆盖集单调子集判重：允许在不改动任何历史 JSONL 行的前提下平滑追加多基准富化行，且重复执行 100% 幂等；读侧（`scoring.py`、`scorecard.py`、`path_tracker.py`）按 `(horizon_days, has_benchmark, benchmark_count)` 自动择优。
- **中美双市场严格 PIT 与事前 5 日透支特征（`labeling.py`）**：
  - A 股延续 `UTC+08:00` 09:25 开盘截断与 15:05 收盘门禁；美股使用标准库 `zoneinfo.ZoneInfo("America/New_York")`（自动切换 EST/EDT 夏令时），执行 `09:30 ET` 开盘 PIT 截断与 `16:05 ET` 未收盘防冻门禁；
  - `pre_5d_ret_pct` 严格只取 `bars[t1_idx - 1].close / bars[t1_idx - 6].close - 1`（绝不接触 `t1_idx` 当日），用于识别「利好落地前已大涨透支」；
  - `resolve_us_targets()` 基于精确美股代码/龙头词边界 + `US_SECTOR_SPECS` 自动映射美股标的（并屏蔽「苹果期货」等中文大宗误匹配），外部 CSV/JSONL/Parquet 也支持直接提供中证/美股基准列。
- **零重算多基准超额重放与数据源超额记分卡（`scoring.py`、`scorecard.py`、`cli.py`、`mcp_server.py`）**：
  - `label-impulse` 新增 `--benchmark`（默认 `CSI300`）、`--us-benchmark`（默认 `US_SPY`）与 `--no-us`；
  - `score-replay`（及 MCP `score_replay`）新增 `--benchmark`（如 `CSI1000`/`CSI500`/`CSI2000`/`US_QQQ`/`US_IWM` 一键切换超额基准）、`--market`（`A_share`/`US`）、`--max-pre-5d`（过滤事前已透支样本）及 `--group-by market` / `pre_5d_bucket`，Markdown 报表同步输出 `T1超额%`、`T1超额胜率%`、`T3超额%` 与 `事前5日%`；`source-scorecard` 同步增加 `avg_excess_t1_pct` 与 `excess_hit_rate_pct`。
- **多空情绪再平衡、非金融噪声清洗与小白热力图共振/温差提示（`sentiment_v1.toml`、`provenance.py`、`sentiment.py`、`dual_market.py`、`briefing.py`、`dashboard.html`）**：
  - 将 `rules/sentiment_v1.toml` 调整为多空对称基准（`risk_negative = industry_supply = major_order = policy_macro = 24.0`、`bear_bias = 1.0`、收敛 `unexpected_true/false = 1.22/0.92`、限制负面供应链冲击叠加倍率上限），彻底消除系统性偏空失衡；
  - `provenance.py` 扩展 `_HARD_NON_MARKET_RE` 与 `is_routine_it_patch_or_recovery()`，过滤无金融锚点的战报/气象预警/地震救灾/局部疫情/非洲小国银行接管，并对常规 CVE 软件补丁与云服务「已恢复」通知大幅降权；`dual_market.py` 增加词边界与地名防撞词（屏蔽「甘肃白银市」误命中白银、「黄金周」误命中黄金、「苹果期货」误命中苹果）、要求 `A_share` 文本具备显式美股/全球锚点才进入美股板块，并将美股/宏观去重升级为 2-gram 重合率折叠；
  - `sentiment.py` 跨源故事聚类新增选择性 2-gram 重合率（`overlap >= 0.48`）与显著英文专名提取，折叠同事件长短改写稿；`dashboard.html` 小白热力图图例明确区分「今日实盘涨跌」与「近 1~3 日存续消息温度」，并在板块色块及点击抽屉标注 `🔥 共振` / `⚡温差`（背离）提示。
- **60 日事件打点 K 线（含相对基准超额与区间分位）、节点方向/热度分离与自身历史异动倍数（`path_tracker.py`、`sentiment.py`、`dashboard.py`、`briefing.py`、`tracker.html`、`chain_subpage.html`、`dashboard.html`）**：
  - `path_tracker.build_sparkline_with_meta()` 为宏观星图、31 个申万行业节点、专题产业链节点与首页小白热力图板块统一生成 60 日收盘走势、60 日区间分位（`低位区间`~`高位区间`）及严格 PIT 对齐的相对基准超额曲线（A股对 `CSI300`、美股对 `US_SPY`/`SPX`、恒科对 `HSI`）；前端纯 SVG 叠加当日/次日交易日事件圆点（按 `captured_at` 严格映射），悬停或点击圆点直接复盘当日催化、收盘涨跌与次日反应；
  - `sentiment.compute_sector_heat_baselines()` 基于贝叶斯平滑收缩（最少 3 个前置交易日冷启动保护 + 噪声底噪下限），计算各板块当日催化强度相对自身过去 30 日日均值的异动倍数（`🔥 罕见爆发 >= 3.0×`、`⚡ 热度异动 >= 1.8×`），在小白热力图方块与点击抽屉中醒目标记冷门板块突发异动；
  - 星图（`tracker.html`）与产业链专页（`chain_subpage.html`）将节点打分拆分为**多空净方向分（`tanh` `-100..+100`）**、**对数热度分（`log1p` `1..99`）**与**相对平时异动倍数**，避免高成交/高新闻量但多空接近五五开的节点被误标为强单边方向。

### 3.16 自上而下 A 股宏观大板块双周期轮动罗盘、龙头重磅催化提权与向下穿透（`rules/macro_rotation_v1.toml`、`macro_rotation.py`、`sentiment.py`、`dashboard.py`、`dashboard.html`、`cli.py`、`mcp_server.py`）
- **外置纯规则双周期模型（`rules/macro_rotation_v1.toml` & `event_radar/macro_rotation.py`）**：
  - 严格坚守零大模型主观打分、100% 确定性与 PIT 铁律，将全部 31 个申万一级行业无遗漏、无重叠地聚合为 **7 个 A 股宏观大板块**（💻 硬科技与 AI 算力、⚡ 新能源电力与汽车、⛏️ 资源周期与黄金大宗、🤖 高端制造机器人与军工、💊 医药与生物创新、🛍️ 内需消费与出行、🏦 金融地产与红利底仓）；
  - **Layer 0 海外风险总闸门（`evaluate_us_risk_gate`）**：综合隔夜标普/纳指/VIX/10Y 美债及美股宏观新闻温度，划分为顺风/分化/承压/风险警报四档；当美股大幅下挫或 VIX 飙升时自动对 A 股进攻成长板块施加短线扣分闸门，同时对红利银行/黄金防御板块给予切换加权；
  - **Layer 1 双周期预测信号（`build_macro_sector_signals`）**：
    - **⚡ 短线脉冲（1~3 交易日）**：综合当日新鲜与存续催化温度、隔夜美股/期货外溢映射、当日实盘 ETF 盘面共振与冷门热度异动倍数，并对近 5 日已暴涨透支板块触发防追高扣分与提醒；
    - **🧭 波段轮动（3~10 交易日）**：综合持续性宏观/供需/业绩催化、主 ETF 近 60 日价格区间赔率（低位催化加分 / 高位拥挤扣分）、海外主线趋势及相对沪深 300 超额动量拐点；
  - **Layer 2 & 3 向下穿透**：每个宏观大板块透明展开因子拆解、白话归因、主 ETF 60 日事件打点与相对沪深 300 超额 K 线、L2 PIT 历史超额验证统计、下属申万行业 ETF 矩阵（点击联动热力云图），以及由 `rules/supply_chain_entities.toml` 与 `rules/tracker_*.toml` 自动汇聚的客观供应链映射 A 股标的（非个股推荐）；
- **重磅单公司催化提权与当日新鲜展示置顶（`sentiment.py`）**：
  - 对明确披露占净利润 `>= 20%` 或金额 `>= 10 亿元` 的正面补贴/退税/大单/业绩催化（`_MAJOR_PROFIT_CATALYST_RE`），在 `compute_market_sentiment()` 中将其从常规单公司 `0.24×` 折扣提权至 `earnings_surprise` 基准与 `0.85×` 范围系数，避免龙头超预期事件被常规噪音淹没；展示排序对当日新鲜催化给予 `1.55×` 排序置顶（不改变底层 `tanh` 聚合数学口径）；
- **交互罗盘、CLI 与 MCP 统一暴露**：
  - 首页 `dashboard.html` 首屏内嵌「🧭 A股宏观大板块轮动预测罗盘」，支持双周期切换（综合 / 短线脉冲 / 波段轮动）与**单板块聚焦模式**（下拉锁定任意 1 个大板块或通过 `?macro=<id>` 直达）；
  - 新增 `python3 -m event_radar macro-signals [--date] [--window] [--sector] [--format md|json]` 命令、`doctor` 校验 `rules/macro_rotation_v1.toml` 以及 MCP `get_macro_sector_signals` 工具。

### 3.17 量化投研核心升级：交易日历连续衰减引擎、量级分档与打分 v2、高价值量化源、严格 PIT 日度因子导出与历史回填（`trading_calendar.toml`、`sessions.py`、`magnitude.py`、`scoring_v2.toml`、`scoring.py`、`factors.py`、`backfill.py`、`sources/market_regime.py`、`sources/eastmoney_reports.py`、`sources/interactive_qa.py`）
- **法定节假日日历与零断崖连续交易时间衰减引擎（`rules/trading_calendar.toml`、`sessions.py`、`sentiment.py`、`dual_market.py`、`rules/sentiment_v1.toml`）**：
  - 外置 2024–2027 年中国 A 股与美国 NYSE/NASDAQ 法定休市日历（`MarketCalendar`），替换简单周末判断，提供 `is_trading_day()`、`prev_trading_day()`、`next_trading_day()`、`iter_trading_days()` 与 `count_completed_closes(..., market=...)`；
  - 引入严格可加、零断崖的连续交易时间时钟 `elapsed_trading_sessions(start_dt, end_dt, market=..., open_auction_digestion=0.25)`：盘前信息过集合竞价即吸收 `0.25` 个交易日等价衰减、盘中按交易分钟线性流逝至收盘满 `1.00`，午休/隔夜/周末/法定节假日流逝严格为 `0.0`，彻底消除 14:55→15:01 跨收盘断崖跳变；美股事件独立按 `America/New_York` 交易时钟衰减；
  - 引入混合双锚点陈旧度 `effective_info_timestamp()`（`published_lag_weight = 0.45`，既抑制延迟抓取旧闻污染，又避免过度折损跨市场次日发酵催化）、自动回看窗口 `recommended_lookback_calendar_days()`（`rolling_lookback_days = 14` + `rolling_lookback_auto = true`，杜绝长尾政策因子被提前截断）、以及严格 PIT 市场消化率 `compute_priced_in_factor()`（仅用已收盘交易日行情动态折减已大涨/大跌兑现的事件权重）；
  - 板块与市场情绪新增多周期快/慢指数（`fast_index` 半衰期 `0.5` 交易日 / `slow_index` 半衰期 `8.0` 交易日）与横截面标准化 `cs_zscore`。
- **客观量级分档、确定性打分 v2、纯标准库 RankIC 与实证衰减曲线（`magnitude.py`、`rules/scoring_v2.toml`、`scoring.py`）**：
  - `assess_event_magnitude()` 基于纯正则从标题、摘要与 `key_numbers` 提取客观同比百分比、亿元级金额、持股比例与重大监管/停产关键词，映射至 4 档量级（`minor` / `normal` / `significant` / `blockbuster`），供情绪加权与打分重放共用；
  - 新增 `rules/scoring_v2.toml`，在 `scoring_v1` 基础上引入 `impact_scope`、`source_tier`、`magnitude_tier`、`is_structured_v1` 与严格 PIT 事前 5 日拥挤度防追高扣分/超跌赔率加分（`[weights.pre_5d_crowding]`）；
  - `scoring.py` 新增纯标准库 `compute_ic_stats()`（自动输出 Pearson IC、Spearman RankIC 与 t 统计量）、`--group-by magnitude_tier|source_tier` 以及 `compute_empirical_decay_curves()`（CLI `score-replay --decay-curve` / MCP `score_replay(decay_curve=true)`），基于 PIT L2 实证 T+1→T+3→T+5 同向延续度自动建议各事件类型最优衰减参数 `γ`。
- **量化数据源修复、3 路新结构化源与 L1 噪声压降（`sources/tushare_struct.py`、`sources/sse_data.py`、`sources/eastmoney_data.py`、`sources/market_regime.py`、`sources/eastmoney_reports.py`、`sources/interactive_qa.py`、`provenance.py`、`rules/l1_fallback_rules.toml`、`extractor.py`）**：
  - 修复 `tushare:consensus_revision`（由 22 次/轮改为单次全市场批量 `report_rc` 并优雅跳过 `40203` 频控，定时 `active_hours_utc8 = [8, 20]`）、`sse:etf_share`（覆盖全部沪市申万行业 ETF 并增补 1 亿份变动兜底）、`em:margin_market`（每日连续产出含两融占比 `RZYEZB`）及 `em:earnings_preannounce`（回看扩至 7 天）；
  - 新增 3 路零依赖高价值量化源：`sina:index_futures_basis`（IF/IC/IM/IH 升贴水基差与中小盘风格差）、`em:research_rating`（东方财富卖方评级上调/下调与多券商密集覆盖）、`cninfo:interactive_qa`（深市/北交所互动易官方实质确认，严格过滤套话否认）；
  - 修正 `provenance.py` 结构化信源分层（`sse:`/`nbs:`/`us_treasury:`/`bls:`/`shfe:`/`sec:`/`backfill:cninfo:` 归入 `tier1_official`，`em:`/`tushare:`/`sina:`/`nasdaq:` 归入 `tier2_wire`），同步收紧 `rules/l1_fallback_rules.toml` 与 LLM System Prompt，拦截自媒体/SEO 市场报告/常规 IPO 中签号与外事礼节噪音并细化 `capital_action` / `expectation_shift` 识别。
- **严格 PIT 日度量化因子面板导出与可验证时间戳历史回填（`factors.py`、`backfill.py`、`cli.py`、`mcp_server.py`）**：
  - 新增 `event-radar export-factors` CLI 与 MCP `export_quant_factors` 工具：支持 `pre_open`（严格 `< D 09:25+08:00`，可直接用于 D 日开盘竞价交易）与 `post_close`（`<= D 15:00+08:00`）双 PIT 截断口径，导出 CSV / JSONL / 可选 Parquet 两张宽表：
    - **行业因子表（`sector_factors.*`，28 列）**：平衡覆盖全量 31 个申万行业 + 宏观大盘，含多周期 `sent_fast`/`sent_med`/`sent_slow`、日变动 `sent_delta_1d`、动量 `sent_momentum`、横截面 `sent_cs_z`/`sent_cs_rank`、时序 `sent_ts_z`、`heat_ratio`、资金流/业绩惊喜/风险子因子、`priced_in_avg` 与严格 PIT `pre_5d_etf_ret_pct`；
    - **个股因子表（`stock_factors.*`，21 列）**：个股直属事件恢复 `1.0×` 满权（消除行业聚合下的 0.24× 折扣），并拆出 `supply_chain_spillover`（标准 `ts_code` 归一化）、结构化业绩/预期/资本动作子因子与官方风控一票否决因子 `risk_veto_score` / `has_official_risk`；
  - 新增 `event-radar backfill-history`（12 路可验证披露日东财/Tushare/巨潮源）：零 LLM 消耗，无精确披露时点的历史表统一保守打戳 `20:00:00+08:00`（两融 `21:00:00+08:00`），确保 T+1 严格对齐次一交易日、零未来函数，所有回填行携带 `backfill:` 前缀且重复执行 100% 幂等（通过规范 `er_fact` URL 自动与实盘采集去重），可立即构建数周至数月结构化事件因子研究样本。

### 3.18 标准化只读 PIT 静态出口（`api/v1/`）与双模只读 MCP 插件层（`api_export.py`、`radar_api.py`、`views.py`、`mcp_server.py`、`plugin.json`、`mcp_config.example.json`、`skills/event-radar/SKILL.md`）
- **Phase 1：版本号固定（`schema_version: 1`）的只读静态数据出口（`event_radar/api_export.py`）**：
  - 在 `build_archive_views()` 收尾阶段自动增量写入静态发布目录 `<data_dir>/docs/api/v1/`（GitHub Pages 直接静态托管，单份写入不重复膨胀 Git 体积，零破坏现有全部 HTML 页面与视觉），并支持 `--api-mirror-dir` / 环境变量 `EVENT_RADAR_API_MIRROR_DIR` 可选镜像至本地共享目录，亦提供独立子命令 `event-radar export-api [--rebuild-all]`；
  - 导出 5 类标准契约文件：
    1. `api/v1/manifest.json`：`schema_version`、`generated_at`、`latest_date`、`available_dates`、`available_event_months` 与各文件纯相对路径、字节数、记录数（严禁任何本机绝对路径）；
    2. `api/v1/daily/{YYYY-MM-DD}.json` 及同内容镜像 `api/v1/latest.json`：含 `session_phase`、`market_weather`、`summary_text`、`overseas_risk_gate`（10 项海外核心指标现值与涨跌幅，缺数显式 `null` + `missing_reason`）、`macro_sectors`（7 大宏观板块）、`sw_industries`（全量 31 申万一级行业热度倍数、情绪、快/慢多周期、`sent_cs_z`、ETF 涨跌幅与标准化消息-盘面温差 `divergence_score`）、`risk_alerts`（双时间戳、标准化代码、行业与产业链标签）及 `upcoming_calendar_7d`（复用 `struct-v1` 四类前瞻日历）；
    3. `api/v1/chains.json`：全量 6 条跨市场产业链（`stages` / `nodes` / `etfs` / `bottleneck_note`）与标准化 $O(1)$ 反向索引 `symbol_to_chains`（A 股统一 `600000.SH`/`000001.SZ`/`920001.BJ`、港股 `0981.HK`、美股 Ticker）；
    4. `api/v1/events_pit/{YYYY-MM}.jsonl`：按月分片的非噪音严格 PIT 事件流水（保留 `published_at`/`captured_at`、`source_tier`、`fact_polarity`、基于 `rules/sentiment_v1.toml` 派生的 `rule_weight`/`impact_weight`、`industries`/`chains`/`symbols`）；
    5. `api/v1/pit_eval.json`：客观 PIT 实证台核心指标、`scoring-v2` 重放 RankIC 与实证衰减曲线（附带防误用免责声明）；
  - **脱敏防泄漏守门（`assert_safe_public_export`）**：所有出口文件落盘前必须同时通过 `SecretLeakGuard` 与本机绝对路径正则拦截（阻断 `/home/`、`/Users/`、`/tmp/`、`C:\Users\` 等泄漏）。
- **Phase 2：纯标准库双模只读 MCP 与 Antigravity 原生插件封装（`radar_api.py`、`mcp_server.py`、`scripts/run_mcp.py`、`plugin.json`、`mcp_config.json`、`assets/logo.svg`、`skills/event-radar/`、`rules/event-radar.md`、`agents/event-radar-analyst.md`）**：
  - `RadarApiReader` 支持**本地导出目录（`--api-dir` / `<data_dir>/views|docs/api/v1`）优先、公开静态基址 URL（`--api-base-url` / `EVENT_RADAR_API_BASE_URL`）纯标准库只读兜底**（内置短 TTL 内存缓存与路径穿越校验）；
  - `event-radar mcp` 与零安装启动器 `scripts/run_mcp.py` 新增统一数据源解析器 `resolve_mcp_runtime_config()`（`--data-source` / `EVENT_RADAR_DATA_SOURCE` + `--auto-source` + `--no-write`）：HTTPS URL 或独立 `api/v1` 目录自动切至 `--read-only`（仅暴露 **8 个标准化只读工具**：`radar_get_snapshot`、`radar_get_pre_open_forecast`、`radar_get_ai_judgment`、`radar_get_industry_heat`、`radar_query_chains`、`radar_screen_portfolio_risk`、`radar_query_events_pit`、`radar_get_pit_stats`），本地完整数据仓自动开放全部 18 个只读与研究工具并禁用 `collect_now` / `out_dir` 落盘写入；
  - 严格对齐 Google Antigravity 原生插件规范（`plugin.json` 遵循 `https://antigravity.google/schemas/v1/plugin.json`、`mcp_config.json` 使用 `${PLUGIN_ROOT}` / `${PLUGIN_DATA}` 与 `variables` 弹窗配置、条件规则 `rules/event-radar.md` 与只读投研代理 `agents/event-radar-analyst.md`），支持 `agy plugin install https://github.com/aeolira-dev/event-radar` 免 `pip install` 开箱即用。

### 3.19 宏观经济导读与趋势前瞻专页、统一新闻式头条早报与 Cloudflare 国内访问镜像（`outlook_page.py`、`templates/outlook.html`、`templates/dashboard.html`、`briefing.py`、`quotes.py`、`sources/fact_builders.py`、`scripts/cf_worker_mirror.js`、`workers/site-mirror/`）
- **独立移动端优先专页（`views/outlook.html` & `docs/outlook.html`，`outlook-v2`）**：
  - 严格零 LLM、零外部 CDN、零硬编码过时价格与观点，随 `build-views` 共享 `dashboard.py` 当日预计算上下文自动派生，并在全站顶栏（`index.html` / `tracker.html` / `chains.html` / `chains/*.html`）与 `views/README.md` 统一挂载 `🔭 宏观导读` 入口；
  - 提供舒适阅读字号一键切换（`标准字号 / A+ 舒适大字`）、中国红涨绿跌/国际配色切换、浅深主题同步、手机端单行横滑顶栏与底部 5 键快捷停靠栏；
  - 包含 5 大边看实盘边学宏观的确定性模块：① 顶部新闻式头条早报（多空定调、相对关注/短期谨慎方向与 3 段通俗新闻解读）；② 宏观四支柱观察框架（货币与利率 / 汇率与全球资金 / 实体需求与通胀 / 风险偏好与避险情绪，每柱同步规律与今日实盘读数）；③ 四条核心因果传导链（附当日实时对照与专题星图直达）+ 经济周期四阶段（复苏/过热/滞胀/衰退投资时钟）；④ 近（1~3天）/ 中（1~2周）/ 周期（1~3个月）三步推演、全球与中国核心大类资产近三月区间分位与 45 日走势曲线、常驻未来 7 日宏观日程看点；⑤ 近期去重精选宏观要闻、全站使用地图、信息坐标与 12 个分类宏观核心词条速查。
- **双页统一新闻式头条早报与 08:30 盘前自动更新（`briefing.py`、`dashboard.py`、`digest.py`、`quotes.py`、`.github/workflows/collect.yml`）**：
  - 新增 `detect_market_edition()`（基于 `America/New_York` 自动适配冬夏令时识别美股盘中/已收盘与 A 股盘前/盘中/盘后/周末状态）与 `build_market_report()`：由确定性多因子规则综合隔夜美股风险闸门、A 股情绪与 7 大宏观板块轮动信号，在 `outlook.html` 与 `index.html`（情绪总览页）首屏统一渲染 5 档倾向定调（偏多看待 / 震荡偏多 / 中性震荡 / 震荡偏空 / 偏空防守）、相对关注 vs 短期谨慎方向及 3 段通俗新闻解读（绝不污染不可变 L1 事实层，严禁买卖操作建议）；
  - `polish_briefing_with_llm()` 升级为结构化 JSON 润色（显式 `response_format={"type":"json_object"}`、`max_tokens=2048`、优先 `reasoning_effort="none"` 且遇 HTTP 400 自动剔除重试，兼容纯文本回退与逐段句末完整度/禁词守卫）；`quotes.should_refresh_price_history()` 覆盖美股收盘后 `06:00–08:59` UTC+8 窗口，配合 Cloudflare Cron 每日 **08:30 / 20:30 UTC+8** 准点调度，确保美股收盘后、A 股开盘前自动刷新完整盘前早报；`fact_builders.build_macro_calendar()` 修复重复国家前缀拼接。
- **隔夜交易时段新鲜度、前沿科技重磅突破提权、跨国新闻防错配与主备 LLM 故障转移（`sessions.py`、`magnitude.py`、`sentiment.py`、`macro_rotation.py`、`outlook_page.py`、`briefing.py`、`extractor.py`、`rules/sentiment_v1.toml`）**：
  - `sessions.is_fresh_for_trading_day()` 按前一交易日收盘线（`prev_trading_day 15:00+08:00`）判定「本交易日新鲜催化」，彻底修复晚间/周末重磅发布在次日 00:00 后因自然日截断丢失新鲜置顶的问题；
  - `magnitude.assess_event_magnitude()` 新增前沿 AI 大模型与国产算力/半导体里程碑确定性分级（`product_launch` / `industry_supply` 自动识别 `blockbuster` / `significant`），同步调优 `rules/sentiment_v1.toml` 中 `product_launch` 基准强度（`23.0`）、留存系数（`0.45`）与多源印证上限（`corroboration_max_extra = 0.48`）；
  - `outlook_page.curate_macro_news()`、`sentiment.py`、`macro_rotation.py` 与 `briefing.build_market_report()` 协同阻断海外财政部/央行误路由入中国宏观、剔除弱关联海外纠纷并新增 `report["spotlight"]`（隔夜重磅产业催化专栏提示），确保外盘科技承压时国内/前沿科技重大突破依然在晨报与要闻流中醒目呈现；
  - `extractor.LlmConfig` 与 `L1Extractor` / `briefing.polish_briefing_with_llm()` 支持可选 `LLM_FALLBACK_*` 备用 OpenAI 兼容端点（含 `model="auto"` 懒加载 `/v1/models` 探测与代理商 HTTP 200 错误横幅拦截），主节点不可用时自动无缝切换并如实记录实际执行模型 `model_version`。
- **通用无状态 Cloudflare Worker 静态镜像模板（`scripts/cf_worker_mirror.js`、`workers/site-mirror/wrangler.jsonc`）**：
  - 面向国内直连 GitHub Pages 不稳定的部署场景，支持通过自有域名绑定零构建上限的 Cloudflare Edge 镜像代理：双源自动容灾（GitHub Pages 主源 + `raw.githubusercontent.com` 备源）、3 分钟边缘缓存（`caches.default`）、路径白名单校验与 `/health` 健康检查，零私有域名硬编码。

### 3.20 连续时间流无硬截断改造、国家部委一手政策源补全与全站视觉排版重构（`sessions.py`、`sentiment.py`、`briefing.py`、`outlook_page.py`、`impact.py`、`dashboard.py`、`digest.py`、`path_tracker.py`、`sources/nfra.py`、`sources/html_list.py`、`config/sources.toml`、`templates/*.html`）
- **消除全链路硬时间截断，全面切换连续时间流（Continuous Time Flow）**：
  - **实时观测锚与零断流复盘点（`sessions.py`、`dashboard.py`、`outlook_page.py`、`path_tracker.py`、`rules/sentiment_v1.toml`）**：新增 `build_continuous_checkpoint_spec()` 与 `resolve_continuous_lookback_days()`（基础回看扩至 `21` 天、自动延伸至 `35` 天，`min_effective_weight` 下调至 `0.02`）。当日实时运行自动将衰减时钟钳制至真实当前 `UTC+8` 时刻（并保护已捕获最新时间戳），彻底杜绝盘中运行拿未来 `23:59:59` 提前过度衰减当日新闻；首页 4 个时段切签（`⏳ 连续实时` / `盘前 09:25` / `收盘 15:00` / `晚间 23:59`，保留 `rolling`/`pre_open`/`session_day`/`post_close` 协议键）全部改为以对应时刻为严格 PIT 观测锚的连续多周衰减流，不再在 `00:00` 或 `15:00` 硬清零；
  - **连续 24 小时滚动异动基线与 36h 指数衰减**：`compute_sector_heat_baselines(as_of_utc8=...)` 升级为连续滚动 24 小时桶 `(as_of - 24h*(k+1), as_of - 24h*k]`，消除跨午夜热度倍数断崖；`build_topic_word_cloud()`、`curate_macro_news()` 与星图/产业链页（`tracker.html` / `chain_subpage.html` 默认新增 `⏳ 连续衰减` 模式）全面采用 `36h` 半衰期平滑指数衰减与连续 24 小时异动基线，并移除日历与结构化面板的 4 天硬截断；
  - **官方政策发布时滞容忍（`provenance.py`、`sentiment.py`、`dual_market.py`、`digest.py`、`path_tracker.py`）**：部委公文落款日期常早于官网上网公示 3~5 日，现对 `is_official_policy_source()` 放宽发布时滞阈值至 `official_policy_max_publish_lag_hours = 168.0`（7 天），同时保留普通专线/RSS 的 48 小时旧闻拦截，防止部委重磅新政被冷启动旧闻过滤误杀。
- **国家部委与核心监管一手政策源补全（`sources/nfra.py`、`sources/html_list.py`、`sources/base.py`、`config/sources.toml`）**：
  - 新增纯标准库 `NfraPolicyAdapter`（`type = "nfra_json"`），直连国家金融监督管理总局公开 JSON 接口（`SelectDocByItemIdAndChild`），自动清洗 `docTitle` 换行符并支持关键词/时间窗过滤；
  - 增强 `HtmlListAdapter`：支持动态 `{year}` URL 模板（1 月初自动 404 回退上一年份目录）、按需启用 `allow_mmdd_date = true` 解析无年份 `MM-DD` 列表日期，并扩充国家数据局/央行公开市场业务公告时间戳 URL 日期正则；
  - 在 `config/sources.toml` 中增补 15 路已实测验证的官方政策与权威补充源：央行公开市场操作公告（`gov_cn:pbc_omo`）、金融监管总局政策/要闻（`gov_cn:nfra_policy` / `gov_cn:nfra_news`）、证监会要闻（`gov_cn:csrc_news`）、发改委新闻（`gov_cn:ndrc_news`）、财政部财税要闻（`gov_cn:mof_news`）、科技部工作动态（`gov_cn:most_news`，同步将 `gov_cn:most` 升级为 `gfxwj{year}/index.html`）、国资委政策（`gov_cn:sasac`）、国家数据局政策/动态（`gov_cn:nda_policy` / `gov_cn:nda_news`）、生态环境部政策（`gov_cn:mee_policy`）、农业农村部要闻（`gov_cn:moa_news`）、国家统计局最新数据发布（`gov_cn:nbs_releases`）、国务院政策解读（`gov_cn:zhengce_jiedu`）及面向反爬拦截部委的聚合补盲（`rss:gnews_cn_ministries_extra`），严守不绕过任何 WAF/验证码红线。
- **全站统一排版导航、去重去噪与语义视觉打磨（`briefing.py`、`outlook_page.py`、`impact.py`、`dual_market.py`、`templates/*.html`）**：
  - 全站 5 套模板（`dashboard.html`、`outlook.html`、`tracker.html`、`chains_index.html`、`chain_subpage.html`）统一采用 4 页段式胶囊顶栏（`🧭 总览` / `🔭 宏观导读` / `🌍 宏观星图` / `🧬 产业链`）与分隔线；首屏三段早报详情默认收起按需展开，大幅降低首屏垂直冗余；短期谨慎提示卡片统一采用琥珀警示色，避免与 A 股红涨绿跌方向色冲突；
  - 修复各类孤儿网格与信息重复：首页 7 大宏观板块采用 3+4 平衡两行布局并隐藏重复指数文字行、宏观导读锚点表收敛为精准 9 宏观（3×3）+ 6 股指（3×2）且新增 2 列日程/要闻与 3 列词条网格、因果传导链箭头防断行孤立；词云增加中英同义合并与动态图例切换，结构化面板与日历按快照类型去重并展示中文信源名，突发冲击雷达按供应链实体上限 2 条保证题材多样性，`HSTECH` ETF 代理自动标注 `HSTECH ETF`。

### 3.21 独立政策与新闻中心（`news.html`）、全站 5 栏视觉统一减负与 3 级 LLM 优先级故障切换（`news_page.py`、`templates/news.html`、`templates/*.html`、`briefing.py`、`chain_pages.py`、`provenance.py`、`extractor.py`、`security.py`、`scripts/cf_worker_mirror.js`）
- **独立政策与新闻中心专页（`views/news.html` & `docs/news.html`，`news-v1`）**：
  - 随 `build-views` 零 LLM 确定性派生，提供 6 大可一键切换分类（`🏛️ 国家政策` 默认、`🔥 全部精选`、`⚡ 重要突发`、`🇨🇳 国内财经`、`🌍 海外与央行`、`📅 未来日程`）、动态部委快捷筛选胶囊、关键字搜索、`🏛️ 仅看官方一手` 开关与极性筛选；政策留存 14 天且配独立配额不被海量财经快讯挤出，支持 `?tab=` 与 `?ministry=` 深链直达，并同步加入 `scripts/cf_worker_mirror.js` 白名单（`/news` → `/news.html`）。
  - 首页 `index.html` 首屏 Hero 下方新增双列 **「🏛️ 国家部委最新政策 & ⚡ 市场重磅快讯」** 速览卡（`build_homepage_news_preview()`），一眼直达国家部委政策与快讯中心。
- **全站 6 套模板像素级统一顶栏与去冗减负**：
  - 全站 6 套页面（`dashboard.html`、`news.html`、`outlook.html`、`tracker.html`、`chains_index.html`、`chain_subpage.html`）统一 `max-width: 1360px`、`.nav-btn` 固定 `height: 31px`、统一样式 5 栏 `.nav-capsule`（`🧭 总览` | `📰 政策新闻` | `🔭 宏观导读` | `🌍 宏观星图` | `🧬 产业链`）与胶囊分段器 `.seg`，彻底消除跨页切换抖动；
  - `briefing.py:build_market_report()` 强化方向极性校验（严格禁止 `polarity == "negative"` 或同比下降/亏损等负面措辞混入「相对看好」理由），精简头条定调（消除重复叠词）与单行卡片理由；`outlook.html` 将四支柱原理、因果传导说明、经济周期四阶段时钟、推演心法、大类资产解读及 12 项核心术语统一折叠为按需展开的 `<details>`，实现「先看指标/图表/结论、按需展开细读」；全站 `chains.html` / `chains/*.html` / `tracker.html` 全面采用 `human_source_label()` 中文信源名替代原始 ID。
- **3 级 LLM 优先级故障切换与 Google 密钥防泄漏守门（`extractor.py`、`briefing.py`、`security.py`、`cli.py`、`.github/workflows/collect.yml`）**：
  - `LlmConfig` 新增可选最高顺位 `LLM_PRIORITY_*`（支持 Google Gemini OpenAI 兼容接口 `https://generativelanguage.googleapis.com/v1beta/openai` + `gemini-3.5-flash-lite`），严格按 `priority` → `primary` → `fallback` 3 级自动容灾；`polish_briefing_with_llm()` 针对 Gemini 3/4 模型自动使用 `reasoning_effort="low"` 避免无效 400 重试；`SecretLeakGuard` 新增 `LLM_PRIORITY_API_KEY` 与 Google `AIza...` / `AQ....` 密钥正则拦截。

### 3.22 外置提示词系统（`prompts/`）与定时 AI 深度研判模块（`prompts.py`、`ai_judgment.py`、`outlook_page.py`、`dashboard.py`、`digest.py`、`api_export.py`、`radar_api.py`、`mcp_server.py`、`cli.py`、`.github/workflows/collect.yml`）
- **外置版本化提示词系统（`prompts/*.toml` + `event_radar/prompts.py`）**：
  - 纯标准库加载与 `{{var}}` 占位符安全渲染（绝不冲突 JSON 大括号），集中管理 `prompts/l1_extract.toml`（L1 客观事实抽取）、`prompts/daily_brief.toml`（头版早晚报润色）、`prompts/ai_research_judgment.toml`（定时 AI 深度研判，内置 `morning` 盘前 / `evening` 盘后 / `weekly` 周度三场景指令）与 `prompts/mcp_analyst_guide.toml`（外部 MCP 客户端复用提示词包）；
  - `L1Extractor` 与 `polish_briefing_with_llm()` 优先加载外置 TOML 并记录 `prompt_version`（缺失时平滑回退内置提示词），`event-radar prompts [--list|--show|--validate]` 与 `event-radar doctor` 提供提示词列表查看、场景预览与完整性校验。
- **定时 AI 深度研判引擎（`event_radar/ai_judgment.py`，默认 `gemini-4-hydrogen`）**：
  - `AiJudgmentLlmConfig` 默认优先复用 Gemini 端点（`AI_JUDGMENT_BASE_URL` / `AI_JUDGMENT_API_KEY` 留空时自动继承 `LLM_PRIORITY_*`）并调用 **`gemini-4-hydrogen`**（支持 `AI_JUDGMENT_MODEL` / `AI_JUDGMENT_REASONING_EFFORT` 覆盖，HTTP 400 自动降级 `reasoning_effort` 重试，异常时依次故障切换至 `LLM_*` → `LLM_FALLBACK_*`）；
  - `build_judgment_context()` 严格从本地 PIT 归档与实时快照拼装紧凑数据包（海外风险闸门与 10 项宏观定价锚、A 股 7 指数、7 大宏观超级板块、31 申万行业领涨/承压/消息-ETF 预期差、国家部委政策、去重突发催化、供应链冲击、6 大产业链热度、未来 7 日日程与 L2 历史实证参考），绝不触碰不可篡改 `data/l0|l1|l2`；
  - `validate_ai_judgment_payload()` 强制校验 `ai_judgment.v2`（向下兼容 `v1`）JSON 契约：面向零基础普通人的 `plain_tldr`（30 秒三卡白话速读：今天天气 / 最该知道的 1 件事 / 避坑提醒）+ `jargon_translator`（当天生僻金融/政策热词白话翻译），叠加完整结构化研判（`stance`、`executive_summary`、`core_themes` 含通俗行业翻译、`policy_and_catalysts` 含白话影响、`divergence_watch`、`risk_checklist`、`watchpoints` 简单看盘验证），全量执行禁词守门与 `SecretLeakGuard` 扫描，落盘 `views/ai_judgment.json`、`views/ai_judgments/YYYY/YYYY-MM-DD_{window}.json` 与 `views/ai_judgment.md`；
  - **纯静态无悬浮双视角集成**：`outlook.html` 首屏下方默认展示「🌱 通俗白话版」（30 秒三卡速读 + 生僻词翻译 + 通俗关注方向与避坑清单），支持一键切换「🧠 完整深度拆解」；`index.html` Hero 下方展示 3 张大白话速览卡与今日生僻词预览（无数据自动隐藏，绝无悬浮聊天按钮）；同步接入 Markdown/Telegram 早晚简报、静态契约 `api/v1/ai_judgment.json`（及 Cloudflare 边缘镜像白名单）与只读 MCP 工具 `radar_get_ai_judgment`；GitHub Actions 在每日 `08:28` / `20:28`（周日晚自动切换 `weekly`）与手动 `mode = ai_judge` 时定时运行。

### 3.23 严格 PIT 盘前大盘与行业量化预测引擎、美股交易日自愈与复盘账本（`pre_open_forecast.py`、`rules/pre_open_forecast_v1.toml`、`quotes.py`、`macro_rotation_v1.toml`、`scoring.py`、`dashboard.py`、`templates/dashboard.html`、`digest.py`、`ai_judgment.py`、`api_export.py`、`cli.py`、`mcp_server.py`、`collect.yml`）
- **美股真实交易日 PIT 修复与中国资产隔夜定价锚补齐（`quotes.py`、`briefing.py`）**：
  - 修复新浪 `gb_*` 美股行情在盘前/亚太时段将 `parts[3]`（北京时间刷新戳）误写为美股当日交易日、以及 Yahoo Finance 行情缺省 `trade_date` 导致 `price_history.json` 尾部出现克隆假 K 线的隐患：新增 `_parse_sina_gb_us_trade_date()` 优先解析权威美股收盘戳 `parts[25]`（如 `Dec 14 04:00PM EST`）+ `parts[29]`（年份），新增 `_fetch_yahoo_quote_with_date()` 基于 `meta.regularMarketTime` 与 `exchangeTimezoneName` 提取真实交易日，并在 `merge_live_quotes_into_history()` 加入 1bp 容差克隆 bar 拦截（`_is_cloned_ohlc_bar()`）；
  - 免费零密钥新增 5 路中国资产隔夜定价基准：`A50_FUT`（富时中国 A50 期货 `hf_CHA50CFD`）、`US_ASHR`（沪深 300 海外 ETF）、`US_FXI`（中国大盘 ETF）、`US_KWEB`（中概互联 ETF）与 `US_MCHI`（MSCI 中国 ETF），并纳入 `price_history.json` 180 日自动回填与白话词典。
- **纯标准库严格 PIT 盘前大盘与行业预测引擎（`event_radar/pre_open_forecast.py` & `rules/pre_open_forecast_v1.toml`）**：
  - **绝对零未来函数（Strict PIT）**：预测交易日 `T` 严格仅使用 `bar_date < T` 的历史行情（读侧自动剥离历史遗留克隆 bar）与 `captured_at < T 09:25:00+08:00` 的归档事件；所有滚动标准化、L2 Ridge 回归系数、残差标准差、概率校准与高置信门槛均仅基于 `T` 日前历史样本估计；多日目标 `fwd3` 实行精确实现日隔离（`realized_date < current_date`），杜绝标签窗口泄露；
  - **隔夜纯新增信息解耦**：对海外中国 ETF（`US_ASHR`/`US_FXI`）采用美股盘中 `open-to-close` 收益剥离前一日已收盘 A 股重复定价，历史满 45 日自动激活，不足时自动回退至 `SPX` 兜底与经济符号冷启动先验；通过共享设计矩阵批量求逆（`_walk_forward_expanding_ridge_batch()`）将 5 宽基 + 3 风格差 + 7 大宏观板块 + 27 申万细分行业的 120+ 日完整 Walk-Forward 回测压缩至 `< 1s`；
  - **盘中形态识别与有界事件叠层**：输出 5 宽基（`CSI300`/`SHCOMP`/`CYB`/`CSI1000`/`STAR50`）开盘缺口与全天涨跌预期、概率与置信度、大小盘风格偏向、盘中形态预警（`低开看承接修复` / `警惕高开回落` / `顺势偏强延续` / `顺势偏弱承压` / `窄幅震荡分化`），以及 7 大宏观板块与 27 申万行业相对 `CSI300` 的开盘/可交易盘中 `O2C`/全天 `C2C`/3 日波段超额预期，并叠加受严格上下限约束的 `09:25` 盘前 PIT 宏观/行业事件情绪与共振/背离标记；
  - **逐日盘前冻存与收盘自动验真账本**：支持 `record_pre_open_forecast()` 按交易日幂等追加冻存至 `views/forecast_history.jsonl`，并由 `evaluate_forecast_ledger()` 在收盘行情入库后自动核验沪深 300 开盘/全天命中率与行业 Top-Bot 超额价差。
- **规则校准、全链路集成与 CLI/MCP 入口**：
  - 修正 `rules/macro_rotation_v1.toml` 中 `cn_fin_dividend_infra`（银行红利）对 `US10Y` 的实证方向符号（`-1.0 → +1.0`）并接入 `US_ASHR`/`US_FXI`；在 `scoring.py` 的 `score-replay` 报表同步暴露 `t1_gap_excess`（T1 跳空超额）与 `t1_close_excess`（T1 收盘超额）RankIC；
  - 新增 CLI `event-radar forecast [--date] [--record] [--write-views] [--format md|json] [--no-backtest]`、MCP 工具 `get_pre_open_forecast` 与 `doctor` 规则校验；GitHub Actions `collect.yml` 在每日 `morning`/`pre_open` 早报流自动冻存盘前账本并生成 `views/pre_open_forecast.{json,md}`；首页 `dashboard.html` 首屏内嵌紧凑可展开预测卡（含因子归因、7 板块全表与实时 OOS 记分卡），同步接入 Markdown/Telegram 早报、`ai_judgment.py`（+ `prompts/ai_research_judgment.toml` 盘前场景）与 `api/v1/pre_open_forecast.json`（含 Cloudflare 边缘镜像白名单）。

### 3.24 跨平台原生插件兼容、盘前极简契约 `api/v1/pre_open_brief.json`、只读工具瘦身与边缘镜像白名单泛化（`mcp_config.json`、`ai_judgment.py`、`api_export.py`、`radar_api.py`、`mcp_server.py`、`scripts/cf_worker_mirror.js`）
- **Windows / macOS / Linux 三端一致零依赖插件启动（`mcp_config.json`、`mcp_config.example.json`、`docs/setup_guide.md`）**：
  - 将 `mcp_config.json` 中 `mcpServers["event-radar"]` 启动方式切换为 `uv run --no-project python ${PLUGIN_ROOT}/scripts/run_mcp.py --auto-source --no-write`，解决 Windows 默认缺少 `python3` 别名导致的原生插件启动失败，同时保持零 `pip install` 零第三方依赖；在 `mcp_config.example.json` 与 `docs/setup_guide.md` 中完整保留无 `uv` 环境的 `python`（Windows）/ `python3`（macOS/Linux）替代配置。
- **盘前预测融入 08:28 AI 研判与 3–6 KB 盘前预汇总契约（`pre_open_forecast.py`、`ai_judgment.py`、`prompts/ai_research_judgment.toml`、`api_export.py`）**：
  - `build_judgment_context()` 在盘前窗口（`morning` / `pre_open`）优先读取当日同日冻存的 `views/pre_open_forecast.json` 并通过增强版 `compact_forecast_summary()` 注入 5 大宽基概率、风格偏向、7 大宏观板块前 3 / 后 3、A50/中概校准信号与 OOS 胜率摘要，让盘前 AI 总结一次调用同步输出量化预测解读、一致点与分歧/风险提醒（不增加额外 LLM 调用次数）；
  - `export_static_api_v1()` 新增确定性聚合静态契约 `docs/api/v1/pre_open_brief.json`（登记至 `api/v1/manifest.json`，内建确定性体积预算守卫严格控制在 **<= 6 KB**），包含 5 个固定顶层区块：`meta`（含 `us_market_closed`、`forecast_ready`、`ai_judgment_ready` 及生成时间门禁字段）、`overseas_gate`、`forecast_summary`（绝不含逐日 OOS 曲线或历史账本明细）、`ai_pre_open_summary` 与 `risk_and_divergence`（Top 5 背离行业 4 标量、24 小时双时间戳突发利空 Top 5、未来 7 日高重要性宏观日程 Top 5）。
- **第 9 个只读工具 `radar_get_pre_open_brief` 与大体积工具瘦身（`radar_api.py`、`mcp_server.py`）**：
  - 标准化只读工具集 `RADAR_READONLY_TOOLS_SCHEMA` 增至 **9 个**，新增 `radar_get_pre_open_brief` 直读 `api/v1/pre_open_brief.json`（远端缺失时优雅回退 `available: false` 与明确 `missing_reason`，零异常）；
  - `radar_get_industry_heat` 新增 `top_n: int = 10`（`1..31`）与 `compact: bool = True`（默认压缩至 `< 12 KB`，`compact=False` 完整兼容旧结构）；
  - `radar_get_pre_open_forecast` 新增 `compact: bool = True` 且将 `include_all_sw` 默认改为 `False`（默认剥离长因子归因、逐日 OOS 细节与历史账本行，压缩至 `< 15 KB`，`compact=False` 返回完整原始对象）；
  - `radar_screen_portfolio_risk` 新增可选 `compact: bool = False`（开启时单条直接/溢出风险事件仅保留核心元数据、双时间戳与匹配代码/产业链）。
- **Cloudflare 边缘镜像白名单泛化（`scripts/cf_worker_mirror.js`、`tests/test_cf_worker_mirror.mjs`）**：
  - `ALLOWED_PATH_RE` 将 `api/v1/*.json` 静态文件名枚举泛化为 `api\/v1\/[A-Za-z0-9_-]+\.json`，自动放行 `pre_open_brief.json` 及未来同级标准 JSON 契约，同时严格禁止路径穿越与任意子目录。




