# AGENTS.md — `event-radar` 仓库协作与开发守则

本文件是面向所有人类贡献者与 AI 编程助手（Antigravity、Claude Code、Codex、Cursor 等）的仓库最高优先级行为约束。修改任何代码、规则或工作流前，必须先确认不违反以下铁律。

---

## 1. 项目定位与核心使命

- **纯粹、平台无关的通用开源工具**：`event-radar` 是独立的 7×24 财经/科技事件采集、不可篡改双时间戳归档（L0/L1/L2）、确定性规则降级、门禁被动推送与行业优先脉冲验证引擎。
- **零私人信息硬编码**：本代码仓与关联的数据仓均可公开托管。**严禁**在仓库中提交任何个人持仓清单、真实自选股、私有 Webhook、API Key 或硬编码特定个人仓库地址。所有部署目标（`DATA_REPO`）、凭据与可选个人关注列表均通过运行时参数 / 环境变量 / GitHub Secrets / `.gitignore` 本地文件注入。
- **零量化代码耦合**：与用户的量化回测引擎（如 `quant-local`）保持 100% 物理与代码解耦，仅在 `label-impulse` 阶段通过标准外部日线行情文件（CSV / JSONL / 可选 Parquet）交互。

---

## 2. 不可违背的工程红线

1. **双仓物理分离（禁止代码仓写数据）**：
   - 本仓库只存放代码、规则配置、文档、测试与工作流；**严禁**在本仓库产生每日自动采集数据 commit。
   - 所有 L0/L1/L2 归档数据必须写入独立的 `--data-dir`（在自动化任务中对应独立的 `DATA_REPO`，如 `aeolira-dev/event-radar-data`）。
   - 推送幂等去重状态（`notified.jsonl`）属于运行时私有/临时状态，必须写入独立的 `--state-dir`（本地 `.cache/` 或 GitHub Actions Cache），**严禁写入公开数据仓**。
2. **只追加纯文本 JSONL 与公开仓合规红线**：
   - 底层事实存储统一使用按天分片的纯文本 `.jsonl`（`data/l0/YYYY/YYYY-MM-DD.jsonl`、`data/l1/YYYY/YYYY-MM-DD.jsonl`、`data/l2/YYYY/YYYY-MM-DD.jsonl`），每行一条独立 JSON，**只追加、绝不覆盖或修改历史行**。
   - 数据仓中的 `views/` 目录（`views/README.md`、`views/daily/`、`views/by_sector/`、`views/by_type/`）属于**零大模型消耗的纯规则派生展示层**，由 `build-views` 从 `data/l0 + data/l1` 确定性重生成，绝不作为机器回测底稿，也绝不修改历史 `.jsonl`。
   - **严禁**提交 `.sqlite` / `.db` 二进制数据库、图片/视频/PDF 二进制文件到 Git 仓库。
   - **严禁**将第三方媒体的整篇长文原文提交进公开数据仓；L0 `snippet` 强制清洗并截断至 `<= 240` 字符。若本地调试需留存全文，仅允许在显式传参时落入 `.gitignore` 忽略的 `local_raw_fulltext/`。
   - 巨潮公告 PDF 如需提取关键数字，仅允许在内存中轻量读取前 1~2 页文本摘句后立即释放，**零临时文件落盘、零 PDF 入 Git**。
3. **绝对无未来函数（Strict Point-in-Time）**：
   - L0 必须同时记录 `published_at`（源站声明时间）与 `captured_at`（采集程序实际抓到的精确秒级 `UTC+08:00` 时间）。**L2 行情对齐必须且只能使用 `captured_at`**，严禁使用 `published_at`。
   - L1 必须在抓到新闻当天实时冻存客观事实，并强制记录 `extracted_at`、`model_version`、`schema_version`；严禁拿未来新模型原地覆盖历史 L1 文件。
4. **严禁 L1 输出主观涨跌打分**：
   - 现阶段绝不允许让大模型输出“利好 90 分 / 利空 20 分”或涨跌方向预测。L1 只产出固定 8 个客观结构化事实字段；策略打分逻辑必须全部外置于 `rules/scoring_*.toml`，通过 `score-replay` 零重算重放迭代。
5. **纯 Python 3.11+ 标准库核心 & 平台无关**：
   - 核心采集、存储、规则降级、OpenAI 兼容 HTTP 调用、企微/飞书/Telegram 推送、CSV/JSONL 行情对齐、规则重放、Markdown 日报与 STDIO MCP 服务**必须零强制第三方运行时依赖**（全部使用 Python 3.11+ 标准库）。
   - Parquet（`pyarrow`）与 PDF 增强解析（`pypdf`）仅作为可选依赖，缺失时必须优雅降级或给出清晰提示。
6. **零密钥泄漏守门**：
   - 任何落盘 JSONL 与任何对外推送文本必须经过 `SecretLeakGuard` 检查，拦截环境变量敏感值及常见凭据模式（`ghp_`、`github_pat_`、`sk-`、Bearer Token、Webhook Key 等）。
7. **强时效信息零写死拍脑袋（Live-First & Anti-Staleness）**：
   - `event-radar` 是强时效投研项目。**严禁**凭记忆往规则表或页面模板里写死过时的行情价格、利率数值或未经核验的静态指标；所有全球宏观/股指/ETF/期货报价与历史 K 线必须通过 `event_radar/quotes.py` 实时采集至 `views/quotes.json` 与 `views/price_history.json`。
   - 早期“万物价格墙与生活单品”已完整归档于 Git Tag `archive/price-wall-v1`，主仓库 100% 聚焦全球宏观星图（总览 + 多专题子图）、双市场（A股/美股）投研总览与可扩展跨市场产业链。

---

## 3. 仓库目录结构

- `docs/`：`requirements.md`（需求与场景）、`architecture.md`（架构与数据契约）、`freshness_and_live_data.md`（强时效数据规范）、`setup_guide.md`（公开仓 0 元启用与 VPS Cron 迁移指南）
- `event_radar/`：纯标准库核心包（`models.py`、`security.py`、`config.py`、`storage.py`、`sources/`、`extractor.py`、`notifier.py`、`digest.py`、`labeling.py`、`scoring.py`、`quotes.py`、`dual_market.py`、`dashboard.py`、`impact.py`、`supply_chain.py`、`path_tracker.py`、`chain_pages.py`、`cli.py`、`mcp_server.py`）
- `config/`：`sources.toml`（数据源注册表）、`watchlist.example.toml`（脱敏示例模板）
- `rules/`：`sector_etf_map.toml`（31 申万行业 ETF 映射）、`supply_chain_entities.toml`（产业链角色穿透与冲击图谱）、`l1_fallback_rules.toml`（外置确定性 L1 规则引擎）、`scoring_v1.toml`（确定性打分表）、`macro_map.toml`（4 层 20 节点世界宏观全景总览骨架）、`macro_topic_*.toml`（可扩展宏观深度专题子图：美国流动性 / 中国政策信用 / 地缘关税大宗）、`tracker_*.toml`（插件化可扩展跨市场深度产业链）
- `scripts/`：`vps_cron.sh`（个人低配云服务器 Cron 一键运行脚本）
- `.github/workflows/`：`collect.yml`（每 15 分钟采集 + 早晚简报同步至 `DATA_REPO`）、`ci.yml`（PR/Push 离线测试与 Lint）
- `tests/`：全量离线单元测试（不依赖外网）
- `plugin.json`、`mcp_config.json`、`assets/logo.svg`、`scripts/run_mcp.py`、`skills/event-radar/`、`rules/event-radar.md`、`agents/event-radar-analyst.md` & `SKILL.md`：Google Antigravity 原生插件包与跨 AI 客户端（Claude Code / Codex / Cursor）MCP 接入清单

---

## 4. 常用开发与验证命令

```bash
# 运行全量离线单元测试（pytest 与标准库 unittest 均应通过）
pytest -v
python3 -m unittest discover -s tests -v

# 代码规范检查
ruff check event_radar tests

# 配置与环境自检（绝不打印任何密钥明文）
python3 -m event_radar doctor

# 本地隔离目录冒烟运行（不污染代码仓）
python3 -m event_radar collect --data-dir /tmp/er_data --state-dir /tmp/er_state --dry-run --offline-fixture
python3 -m event_radar digest --data-dir /tmp/er_data
```

变更任何 Schema、规则表格式或 CLI 接口时，必须同步更新 `docs/architecture.md` 与对应离线单元测试。

---

## 5. 交付与自动上线规范

- **验证通过后直接上线（无需再次询问）**：在本仓库完成开发且全量校验通过（`ruff check`、`pytest` / `unittest`、`doctor` 及必要的隔离冒烟测试全部通过，且确认数据仓无误污染）后，AI 助手应**直接执行 `git commit` + `git push origin main`**，并在涉及网页展示、行情指标、预测模型或工作流变更时，主动通过 `gh workflow run collect.yml -f mode=collect -f dry_run=true` 触发一次线上同步刷新（避免打扰实时推送），确保改动直接上线生效。

