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
| `model_version` | `str` | 是 | 冻存模型/引擎标识（如 `deepseek-flash`、`gemini-2.5-flash`、`rule-fallback-v2`） |
| `schema_version` | `str` | 是 | 契约版本，当前为 `l1.v2` |
| `is_noise` | `bool` | 是 | 是否广告、早晚评/收评汇总、纯行情播报或无实质信息水文 |
| `event_type` | `enum` | 是 | 严格 8 选 1：`earnings_surprise` \| `major_order` \| `product_launch` \| `exec_change` \| `policy_macro` \| `risk_negative` \| `industry_supply` \| `other` |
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
  - 全球央行/监管/科技/加密：`rss`（美联储、SEC 声明、港交所、NVIDIA/OpenAI/Google DeepMind/Apple、Bloomberg、CNBC、Google News 定向搜索、Odaily/PANews/CoinDesk/Cointelegraph/The Block/Decrypt）与 `sec_edgar`（美股核心科技与加密龙头 8-K/6-K 官方 Atom，使用符合 SEC 规范的联系邮箱 `User-Agent`）；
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
- 纯标准库实现的 JSON-RPC 2.0 STDIO 服务（逐行 JSON 通信，支持 Content-Length 帧与换行帧双兼容），暴露 4 个工具：
  - `list_events`：按日期/行业/事件类型/关联级别查询 L0+L1 归档；
  - `render_digest`：渲染指定日期 Markdown 日报；
  - `score_replay`：传入任意 `rules/scoring_*.toml` 路径即时重放 L1+L2 统计；
  - `collect_now`：触发单次采集（支持 `dry_run=true`）。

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
- **信源三级分类、时差透明与非金融杂讯降权（`event_radar/provenance.py`）**：
  - 将所有来源确定性分为 `tier1_official`（🏛️ 一手官方）、`tier2_wire`（📡 财经专线）、`tier3_aggregator`（🔗 第三方聚合，并自动提取原文媒体的 `origin_publisher`）；
  - 跨源聚类去重时严格优先保留 `tier1_official > tier2_wire > tier3_aggregator`，并同时保留最早源头 `published_at` 与最早 PIT `captured_at`；当 `captured_at - published_at >= 30 分钟` 时在 UI 显式显示 `⏱ 延迟 XhYm` 徽章；
  - 对缺乏任何金融/宏观/大宗锚点的纯地方治安或政务网站故障新闻（`is_non_financial_local_incident`）施加 `0.28×` 降权，杜绝无关事件排在央行决议之前。
- （注：早期试验性静态 Canvas 全景页面已正式下线移除，产业链追踪能力统一升级并收敛至下方 `3.8` 节的时间线 + 节点星图引擎。）

### 3.8 宏观全景首页、行业节点星图与特定产业链深度介绍专页引擎（`path_tracker.py`、`chain_pages.py`、`quotes.py`、`rules/macro_map.toml`、`rules/tracker_*.toml`）
- **首页默认星图 + 两级分类产业链架构（`tracker-bundle-v3` + `chains-catalog-v1` + `chain-subpage-v1`）**：
  1. **GitHub Pages 首页 · `docs/index.html`（并保留 `docs/tracker.html` 完全兼容别名）**：顶部提供可折叠「⚡ 隔夜与今日核心宏观焦点」导读条（优先置顶央行决议与重磅政策落地），主体默认进入 `🌐 宏观全景`（`rules/macro_map.toml` 16 个宏观枢纽），画布采用通用极细编辑风点阵 + 双层同心参考轨（**零硬编码特定行业背景块**）；宏观边显式标注精准金融关系类型 `relation_type`（如 `外部制约`、`利率定价`、`政策驱动`、`供给冲击`、`资金联动`、`估值映射`），右侧抽屉按视图类型精准展示「外部制约/驱动输入」与「传导影响/映射领域」，绝不将跨国宏观约束误称为“上下游”；底部流水默认按源头 `published_at` 倒序并支持切换排序与信源层级过滤；
  2. **可扩展两级底部 Dock（`宏观全景` | `行业版图` | `产业链图谱 ▾`）**：彻底告别平铺按钮，所有细分产业链在底部弹出层中按行业大类（`💻 科技与 AI 算力`、`🛢️ 能源与大宗周期`、`⚡ 新能源与高端制造`）分组折叠并支持大类筛选与关键词检索，选中某链后 Dock 自动以面包屑展示（如 `💻 科技与 AI 算力 › 🟢 英伟达 AI 算力链 ▾` + `📖 百科专页 ↗`），支持无限扩展至数十条产业链；
  3. **切换视图 · `🏭 行业版图`（31 个一级行业 · 与情绪看板 1:1 同步）**：以 `宏观与全市场` 为中心向全市场 31 个一级行业辐射，实时挂载 31 个基准行业 ETF 行情，直接复用 `event_radar/sentiment.py` 的行业解析与 `compute_market_sentiment(..., window="rolling")` 情绪快照，同时每个关联行业节点一键直达对应特定产业链深度介绍专页；
  4. **特定行业产业链专题库与独立深度介绍子页面（`views/chains.html` & `docs/chains.html` + `views/chains/<chain_id>.html` & `docs/chains/<chain_id>.html`）**：按行业大类自动组织全部声明式 `rules/tracker_*.toml`：
     - `🟢 英伟达 AI 算力产业链`（`rules/tracker_nvidia_ai.toml`）：14 节点深度拆解台积电 CoWoS / HBM3E·HBM4 / 光刻封测设备 → NVIDIA GPU/NVLink → 光模块 CPO / 高速铜缆 / 高速 PCB / 液冷散热 / 服务器电源 / ODM 整机 → 北美云厂 Capex 与前沿大模型 → 出口管制与 ASIC 竞品；
     - `💻 科技与 AI 全景链`（`rules/tracker_ai_tech.toml`）；
     - `🛢️ 原油—大炼化—塑胶化工链`（`rules/tracker_crude_oil.toml`）；
     - `🥇 黄金与有色金属资源链`（`rules/tracker_metals_gold.toml`）；
     - `🔋 新能源与智能汽车链`（`rules/tracker_new_energy_ev.toml`）。
     每条专页包含：同大类子链切换面包屑、产业链简介与价值链路流向、全链实时行情条、核心卡脖子瓶颈与四大跟踪驱动卡、交互式 PIT 传导星图、分阶段上中下游百科手册（定位、壁垒、价值量、全球/国内代表环节与追踪指标，纯客观百科非荐股）、汇总大表与催化流水；
  5. **全站统一顶栏与双向联动**：`docs/index.html`（星图首页）、`docs/dashboard.html`（宏观风向×行业冷暖榜）、`docs/prices.html`（全物品价格墙）、`docs/chains.html`（产业链专题库）及全部子页共用同一套暖纸/暖炭主题（`er_tracker_theme`）与导航栏，`views/README.md` 同步维护 Markdown 目录表。
- **与情绪看板共享同一套确定性打分标准（`rules/sentiment_v1.toml`）与知识诚实约束**：
  - 节点圆点与胶囊展示由 `rules/sentiment_v1.toml` 统一参数确定的归一化 **影响权重（`0..99`，附 `+`/`-`/`±` 方向符号）**，宏观官宣政策不受个股级 `theme_only=0.40` 惩罚，**绝不使用大模型输出主观涨跌预测分**；
  - 节点连线仅在悬停/选中时展示真实的**客观机制标签与关系类型**，**严禁在边上硬编码虚构的“几天传导”静态猜测数字**；
  - **多源零依赖全景实时 + 历史行情引擎（`event_radar/quotes.py`）**：纯标准库 `urllib` 组合 **Sina Finance 实时批量接口**（覆盖全球大宗期货、国内能化/金属/建材/航运期货连续合约、外汇汇率、美股科技链风向标及全部 31 个申万行业 ETF）+ **Sina 180 日日线 OHLC 历史 K 线接口**（GlobalFutures / InnerFutures / US_MinK / NewForex / CN_MarketData）+ **Yahoo Finance v8**（`^TNX` 10Y 美债、`^VIX` 及全球备份）+ **Eastmoney 兜底**，分别写入派生 `views/quotes.json` 与 `views/price_history.json` 并采用**合并保活 + 当日实时报价同步写入最新 K 线**策略（绝不触碰不可篡改 `data/l0|l1|l2`），任意接口异常静默降级。
- **精准匹配 + 重宏观轻个股自动折叠 + 跨源去重 + 严格 PIT 回放**：
  - 支持短英文词边界保护、`context_keywords + context_required` 上下文消歧与 `exclude_keywords` 排噪；自动识别个股常规杂讯公告（`is_company_routine`）并默认折叠；36 小时窗多源转载自动合并且严格保留最早 `published_at` 与最早 PIT `captured_at`；若存在 `data/l2` 则自动挂载 `T+1/T+3/T+5` 脉冲收益。
- **零 CDN 单文件交互式页面群**：由 `event-radar build-views [--refresh-quotes]` 或 `event-radar build-tracker [--refresh-quotes]` 统一派生 `index.html`（星图首页）、`tracker.html`（兼容别名）、`dashboard.html`（宏观风向×行业冷暖榜）、`prices.html` + `prices/<id>.html`（全物品价格墙与详情页）、`chains.html` + `chains/<chain_id>.html` 至 `views/` 与 `docs/`。

### 3.9 零成本 Cloudflare Workers 精准定时调度器（`scripts/cf_worker_cron.js` & `workers/cron-dispatcher/wrangler.toml`）
- **职责定位**：为规避 GitHub Actions 免费仓库原生 `schedule:` 延迟/丢包，提供零第三方依赖的 Cloudflare Workers 定时调度器，以 `*/15 * * * *` Cron Trigger 精准调用代码仓 `POST /repos/{owner}/{repo}/dispatches`（`repository_dispatch`）。
- **智能时段节拍（`CADENCE_MODE = "smart"`，默认）**：在 Worker 内部按 `UTC+08:00` 判定：每日 `08:25–08:35` 与 `20:25–20:35` 固定触发 `both`（`morning`/`evening` 简报）；工作日 A 股盘中与晚间/美股半价时段每 15 分钟触发 `collect`；工作日 `16:00–17:59` 错峰每小时 1 次；周末每 30 分钟 1 次；可随时通过变量 `CADENCE_MODE = "every15m"` 切换为全天 15 分钟。
- **零密钥泄漏与安全联调**：`wrangler.toml` 严禁硬编码个人仓库或密钥；Worker 暴露只读 `GET /health`（仅返回布尔配置状态与当前时段判定，绝不回显 `GITHUB_REPO`/`GITHUB_PAT`）及可选鉴权 `POST /trigger`（需设置 `TRIGGER_SECRET` 并使用常量时间比对，支持传 `dry_run: true` 联动 `collect.yml` 的 `client_payload.dry_run` 做静默端到端验证）。

### 3.10 全物品价格墙与单品历史走势详情页（`price_wall.py` & `rules/price_wall.toml`）
- **声明式全物品目录（`rules/price_wall.toml`）**：覆盖 6 大类 38 个核心物品与市场锚点（`能源与油气航运`、`化工塑胶与建材`、`贵金属与有色金属`、`新能源核心材料`、`宏观利率与汇率`、`AI 算力锚点与全球指数`），每个条目声明交易所/计价单位、定价驱动因子、客观观察框架、关联产业链、上下游相关物品与精准资讯匹配词表；海报墙底部附可折叠「申万 31 行业 ETF 实时参考墙」。
- **海报墙总览（`views/prices.html` & `docs/prices.html`）**：按大类平铺（并支持按涨跌幅、90 日分位高低、资讯热度重排及搜索），每张海报卡展示实时报价与涨跌幅、60 日内联 SVG 迷你走势图、**客观 90 日参考价格区间仪表条（低/中/高 + 精确分位%）** 以及最新关联资讯预览，点击直达对应详情子页。
- **单品价格详情子页（`views/prices/<item_id>.html` & `docs/prices/<item_id>.html`）**：
  - **零 CDN 交互式 SVG 历史价格走势图**：支持 `近30日` / `近90日` / `近180日` 切换、`MA20` 均线开关、区间高低参考线、悬停十字准星（展示每日 OHLC、单日涨跌与当日命中资讯）以及在 K 线对应交易日叠加的资讯事件圆点标记；
  - **客观价格位置与基本面校验（四卡区）**：30/90/180 日多周期参考区间对比、价格结构×资讯催化客观校验、核心定价驱动因子，以及一键跳转关联产业链百科与上下游相关物品对比卡；
  - **专属关联资讯流**：默认按源头发布时间倒序，支持切换捕获时间/影响权重、信源层级筛选（一手+专线）及利好/利空极性筛选。严格坚持**零主观价格预测、零荐股**原则。



