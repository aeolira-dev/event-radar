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
