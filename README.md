# event-radar

独立、平台无关的 7×24 财经与科技突发事件采集、不可篡改双时间戳归档（L0/L1/L2）与被动推送引擎。

- **物理分仓**：完全独立于量化回测引擎，支持公开 Git 仓库 + 免费 GitHub Actions 定时运行，亦可一键部署至个人低配云服务器。
- **核心设计**：
  - `L0`：只追加不可变原始索引（标题、简短摘要、原链、`published_at` + `captured_at` 双时间戳与原文指纹，规避长文版权风险与二进制膨胀）；
  - `L1`：实时冻结的客观结构化事实标签（事件类型、是否突发、A 股直接业绩/供应链关联度与客观数值，避免未来模型泄露）；
  - `L2`：事后行情脉冲对照表（按 T+1 / T+3 / T+5 自动验证真实市场反应，反推有效打分规则）。
- **协议无关**：核心纯 Python 3.11+ 标准库 CLI（零强制第三方运行时依赖），通过标准 OpenAI 兼容接口调用模型（无 Key 自动降级至外置规则引擎），按需暴露标准 STDIO MCP 供任意 AI 客户端复用。

## 文档索引

- 仓库协作守则与工程红线：[AGENTS.md](AGENTS.md)
- 需求背景与四大场景：[docs/requirements.md](docs/requirements.md)
- 系统架构与 L0/L1/L2 数据契约：[docs/architecture.md](docs/architecture.md)
- 强时效数据接入与防过时开发硬规范：[docs/freshness_and_live_data.md](docs/freshness_and_live_data.md)
- 公开仓 0 元启用与 VPS 迁移指南：[docs/setup_guide.md](docs/setup_guide.md)

## 快速体验（离线冒烟）

```bash
# 1. 环境与配置自检（绝不打印密钥明文）
python3 -m event_radar doctor

# 2. 离线样例采集与规则降级抽取（写入隔离目录，不污染代码仓）
python3 -m event_radar collect --data-dir /tmp/er_data --state-dir /tmp/er_state --dry-run --offline-fixture

# 3. 渲染当日可读 Markdown 日报
python3 -m event_radar digest --data-dir /tmp/er_data
```

## 量化投研闭环（零未来函数 PIT）

```bash
# 1. 可验证时间戳历史结构化回填（保守 20:00+08:00 截断，打破冷启动等待）
python3 -m event_radar backfill-history --data-dir /path/to/event-radar-data --date-from 2026-11-01

# 2. 中美多基准严格 PIT 行情脉冲对齐（CSI300/500/1000/2000 & US_SPY/QQQ/IWM + 事前5日涨跌）
python3 -m event_radar label-impulse --data-dir /path/to/event-radar-data --from-price-history --write-l2

# 3. 零重算打分 v2 重放 + Spearman RankIC + 实证 T+1→T+3→T+5 衰减曲线
python3 -m event_radar score-replay --data-dir /path/to/event-radar-data --rules rules/scoring_v2.toml --group-by score_bucket --decay-curve

# 4. 导出严格 PIT 日度因子宽表（31 申万行业 + 个股 ts_code，支持 pre_open/post_close 与 CSV/JSONL/Parquet）
python3 -m event_radar export-factors --data-dir /path/to/event-radar-data --out-dir /tmp/er_factors --cutoff pre_open

# 5. 导出标准化只读静态契约 api/v1/（build-views 收尾也会自动增量写入 docs/api/v1）
python3 -m event_radar export-api --data-dir /path/to/event-radar-data --mirror-dir /path/to/shared

# 6. 启动零依赖只读 STDIO MCP（本地目录优先 + 公开静态站 URL 兜底，参见 mcp_config.json / mcp_config.example.json）
python3 scripts/run_mcp.py --auto-source --no-write --data-source https://<owner>.github.io/<data-repo>/api/v1
```

## Antigravity 原生插件一键安装

本仓库已按 Google Antigravity 原生插件规范打包（`plugin.json` + `mcp_config.json` + `skills/event-radar/` + `rules/event-radar.md` + `agents/event-radar-analyst.md`），无需 `pip install` 即可直接安装使用：

```bash
agy plugin install https://github.com/aeolira-dev/event-radar
```

在 Antigravity 的 **Customizations > Installed**（或 CLI `/plugin`）开启 `Event Radar` 后，填入 `EVENT_RADAR_DATA_SOURCE`（公开静态 `api/v1` HTTPS URL 或本地 `event-radar-data` 目录路径）即可启用全部只读投研工具、`/event-radar` 技能与 `event-radar-analyst` 专属代理。详见 [docs/setup_guide.md](docs/setup_guide.md)。



