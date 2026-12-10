# 强时效数据接入与防过时开发硬规范（Live-First & Anti-Staleness Guide）

`event-radar` 是一个**强时效性**的实时财经、科技与日常物价追踪项目。任何过时的模型版本号、旧版 API 单价、陈旧油价/金价/肉价或已停售手机型号，都会直接破坏整个项目的可信度。

本文档规定面向所有人类贡献者与 AI 编程助手的**防偷懒、防过时硬限制与接入清单**。凡新增或修改价格墙、生活单品拆解页（`rules/products/*.toml`）、宏观行情锚点（`rules/price_wall.toml`）或任何含具体数值的页面前，**必须**逐条落实本规范。

---

## 1. 最高红线：严禁凭记忆写死强时效信息

1. **严禁拍脑袋编造或凭旧记忆填写价格与型号**：
   - **严禁**凭记忆往 `rules/products/*.toml`、`rules/price_wall.toml` 或 HTML 模板中写死未经当日核验的 AI 模型名/Token 单价、汽油标价、金店克价、猪牛羊肉价格或手机在售型号起售价。
   - **严禁**编造虚假历史日线曲线；真实历史曲线只能来自实采 OHLC（`views/price_history.json`）或每日实采沉淀（`views/product_price_history.json`）。
2. **严禁把静态兜底包装成实时报价**：
   - 前端页面必须对「实采同步数据」与「官网静态核验兜底」做清晰视觉区分，绝不允许过期静态文案冒充当日实时价格。

---

## 2. 三级强时效数据准入标准（Live-First 分级）

新增任何价格类或强时效产品卡片时，必须按 **`A 级 → B 级 → C 级`** 顺序优先采用自动化实时方案，**能自动实采的绝不静态写死**：

### A 级 · 官方/公开实时源自动实采（最高优先级）
凡存在免费、零密钥、可机读的公开实时页面或 API，**必须**接入 `event_radar/product_prices.py`（生活商品）或 `event_radar/quotes.py`（上游期货/大宗/ETF），在 `collect` 与 `build-views --refresh-quotes` 流程中随 GitHub Actions 自动刷新，并持久化至 `views/product_prices.json` 与 `views/product_price_history.json`：

| 领域 | 现有实时源（零 API Key · 纯标准库） | 自动同步内容 |
|---|---|---|
| **AI 大模型定价** | `https://api-docs.deepseek.com/zh-cn/quick_start/pricing/` | 动态解析最新 DeepSeek 模型 ID、版本号、1M 上下文、缓存命中/未命中、峰谷 RMB 单价 |
| **海外 AI API** | `https://openrouter.ai/api/v1/models` + 实时 `USDCNH` | 按发布时间自动发现 OpenAI / Google Gemini 最新主力与普惠型号及 USD 单价，按实时汇率折算 RMB |
| **全国每日油价** | `https://www.xiaoxiongyouhao.com/fprice/` + 实时 `BRENT` & `USDCNH` | 全国 31 省市每日 92#/95#/0# 油价、上次/下次调价窗口，并实时计算 `BRENT × USDCNH ÷ 159` 原油裸成本 |
| **黄金与金饰** | `https://cngoldprice.com/` + 新浪实物金价备份 + 实时 `SH_AU` | 上金所 Au9999 原料金价、深圳水贝批发与回收价、周大福/老凤祥/周生生/菜百/中国黄金零售及金条价、自动算品牌实时溢价 |
| **Apple 在售全系** | `https://www.apple.com.cn/iphone/` + `/shop/buy-iphone/<slug>` | 动态发现中国官网当前在售 iPhone 机型并直拉官方 RMB `fullPrice` 全配置区间 |
| **上游大宗与农副** | Sina Finance / Yahoo Finance / Eastmoney（`event_radar/quotes.py`） | 49 个上游基准（含 11 个国内民生农副期货）实时报价 + 180 天真实日线 OHLC |

### B 级 · 从本系统 7×24 `data/l0` 底稿确定性抽取（零外部脆弱性）
对每日固定时间通过财联社/华尔街见闻/东财/新浪快讯稳定播报的官方公报，优先直接从本仓库自己的 `data/l0` 不可变底稿中做纯确定性正则提取（完全不增加外部网络失败点，且离线单测可 100% 复现）：
- **农业农村部每日 14:00 监测公报**：`extract_moa_agri_wholesale_from_archive()` 自动扫描近 14 日 L0 底稿，提取全国农产品批发市场 **猪肉均价**、**牛肉均价**、**羊肉/鸡蛋均价** 与 **农产品批发价格 200 指数**（元/公斤自动折算元/斤），并结合实时生猪期货 `LH_FUT` 折算活猪斤价。
- **7×24 实时调价/发布快讯置顶**：`product_pages.py` 对每个品牌/部位自动筛选近两日命中涨降价、调价、发布、起售、补贴关键词的 L0/L1 新闻，生成 **`⚡ 近期实时调价 / 发布快讯`** 置顶条。

### C 级 · 静态兜底基准（仅允许在无直连公开接口时使用，且受四重硬约束）
仅对暂无稳定机读接口的字段（如部分厂商月订阅打包价、无公开价格 JSON 的手机品牌官网标价、行业公开估算成本占比），允许在 `rules/products/*.toml` 保留静态兜底值，但**必须同时满足以下 4 条硬约束**：
1. **先查后写**：写入或修订前必须先联网核验当日最新官方页面或权威发布，绝不凭旧记忆填数。
2. **必填防过时元数据**（CI 单测强制拦截缺失）：
   ```toml
   data_verified_at = "YYYY-MM-DD"   # 必填：本次人工/脚本核验官网的真实日期
   max_stale_days = 14               # 必填：静态兜底最大保质天数（金价<=7，油/肉/AI<=14，消费电子<=30）
   live_feed_key = "<product_id>"    # 必填：绑定的实时同步键
   official_source_url = "https://..." # 必填：可直接点击核验的官方来源 URL
   ```
3. **UI 透明角标 + 自动过期红牌预警**：
   - 实时同步生效时渲染绿色链接角标：**`🟢 实时同步 YYYY-MM-DD HH:MM · 源：<官方源名> ↗`**；
   - 仅走静态核验基准且未超期时渲染蓝色角标：**`📅 官网核验 YYYY-MM-DD ↗`**；
   - 一旦 `当前日期 - data_verified_at > max_stale_days`，前端自动亮出红色告警：**`⚠️ 基准标价已超 X 天未核验（核验日 YYYY-MM-DD）· 请以实时快讯/官网为准`**。
4. **自动挂载 7×24 调价快讯**：确保 `keywords` 覆盖当前最新旗舰型号与调价关键词，使任何突发涨降价能通过 `⚡ 近期实时调价 / 发布快讯` 第一时间透出。

---

## 3. 工程容错与持久化硬约束

开发或维护 `event_radar/product_prices.py` 中的抓取器时，必须严格遵守以下工程底线：

1. **纯 Python 3.11+ 标准库**：严禁引入 `requests`、`beautifulsoup4`、`playwright`、`selenium` 等第三方运行时依赖。
2. **单源严格隔离**：每个外部抓取函数必须独立 `try/except` 并设置合理超时（`8~12s`），任意单个站点超时、改版或返回 403/500 绝不能影响其他商品采集或主采集流程。
3. **合并保留（`merge_existing=True`）**：写入 `views/product_prices.json` 时必须按商品与细项增量合并旧快照，避免某次网络瞬断把前一次成功抓到的实时价格清空。
4. **滚动历史沉淀**：每日实采关键标尺同步追加写入 `views/product_price_history.json`（按 `YYYY-MM-DD` 去重、保留最近 180 天），逐步积累真实日度零售/批发走势曲线。
5. **双仓物理分离与防泄密**：实时价格快照只写入独立数据仓的 `views/` 目录，**严禁**写入代码仓、**严禁**触碰不可篡改 `data/l0|l1|l2`，且落盘前必须经过 `store.guard.assert_clean(...)`（`SecretLeakGuard`）检查。
6. **新模型自动适应（禁止写死旧版本号）**：如 OpenRouter 解析器需按 `created` 时间窗（近 45 天发布波次）动态选出当前最新旗舰与普惠档位，Apple 抓取器需从官网首页动态发现当前在售 `/buy_iphone/<slug>` 列表，确保未来迭代换代时无需手改代码即可自动跟进。

---

## 4. 新增 / 修改商品 PR 必过验收清单（Checklist）

任何新增或修改 `rules/products/*.toml`、`event_radar/product_prices.py`、`event_radar/product_pages.py` 的提交，合并前**必须全部通过以下 5 项验收**：

- [ ] **实时源优先**：已验证是否可接入免费公开实时源或 L0 公报抽取，并在 `product_prices.py` 实现独立 `parse_*`（纯函数便于离线测试）与 `fetch_*`。
- [ ] **元数据齐全**：每份 `rules/products/*.toml` 均包含有效 `data_verified_at`、`max_stale_days`、`live_feed_key`、`official_source_url`，且静态兜底经当日真实核验无过时型号/旧价。
- [ ] **离线单测覆盖**：在 `tests/test_product_prices.py` 为新增解析器补充 100% 离线测试样例（不依赖外网），通过：
  ```bash
  pytest -v
  python3 -m unittest discover -s tests -v
  ruff check event_radar tests
  ```
- [ ] **防过时巡检全绿**：运行 `python3 -m event_radar doctor`，确认 `product_freshness_audit` 中所有商品：
  - `live_feed_key != "MISSING"`
  - `data_verified_at != "MISSING"`
  - `baseline_stale == false`
- [ ] **真机实采验证**：在隔离目录或数据仓实测 `fetch_all_live_product_prices` + `build-views`，抽检生成的 `docs/prices/<id>.html` 确认页面实际嵌入当日实时价格与 `实时同步` 角标。
