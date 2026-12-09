# 公开仓 0 元启用与 VPS 迁移指南

`event-radar` 是一个完全通用、不含私人信息的开源工具。任何人都可以 Fork 或克隆本仓库，5 分钟内借助 **GitHub 公开仓库 + 免费 GitHub Actions** 启动 7×24 无人值守采集，或一键迁移至个人低配 Linux 云服务器 Cron。

---

## 一、方案 A：GitHub Actions 0 元 7×24 运行（推荐起步）

> 公开仓库使用 GitHub Actions 标准 Linux Runner **完全免费**，且本工作流严格采用双仓分离：代码留在 `event-radar`，每日只追加数据单独写入你的数据仓（例如 `your-name/event-radar-data`）。

### 第 1 步：准备独立公开数据仓
1. 在 GitHub 新建一个公开仓库（例如 `your-name/event-radar-data`，初始化 `main` 分支）。
2. 为该数据仓生成最小权限 Fine-grained Personal Access Token（PAT）：
   - 入口：`GitHub Settings -> Developer settings -> Personal access tokens -> Fine-grained tokens`；
   - **Repository access**：仅选择 `Only select repositories` → 勾选你的数据仓 `event-radar-data`；
   - **Repository permissions**：仅开启 `Contents: Read and write`。
   - 复制生成的 Token（切勿提交进任何仓库）。

### 第 2 步：在代码仓配置 Variables 与 Secrets
进入你的 `event-radar` 仓库：`Settings -> Secrets and variables -> Actions`。

1. **必填配置**：
   - 在 **Variables** 或 **Secrets** 中添加 `DATA_REPO`：填写数据仓全名，例如 `aeolira-dev/event-radar-data`；
   - 在 **Secrets** 中添加 `DATA_REPO_TOKEN`：粘贴第 1 步生成的 Fine-grained PAT。
2. **可选大模型配置（不配则自动走内置 `rule-fallback-v1` 规则引擎，0 成本照常运行）**：
   - `LLM_BASE_URL`（如 DeepSeek: `https://api.deepseek.com/v1`，或任意 OpenAI 兼容网关）
   - `LLM_API_KEY`
   - `LLM_MODEL`（如 `deepseek-chat`）
3. **可选推送通道（按需配 1 个或多个，全不配则静默入库不推送）**：
   - 企业微信机器人：`WECOM_WEBHOOK_URL`
   - 飞书机器人：`FEISHU_WEBHOOK_URL`（可选加签密钥 `FEISHU_WEBHOOK_SECRET`）
   - Telegram Bot：`TELEGRAM_BOT_TOKEN` 与 `TELEGRAM_CHAT_ID`
4. **可选私有配置（绝不会写入公开数据仓）**：
   - `WATCHLIST_CODES`：逗号分隔的个人关注代码/名称（如 `600519.SH,000001.SZ`），仅用于 `risk_negative` 硬排雷；
   - `TUSHARE_TOKEN`：如你自备 Tushare Token，可自动启用 Tushare 新闻源。

### 第 3 步：手动验证首次运行
1. 打开代码仓 `Actions -> Event Radar Collect & Digest -> Run workflow`；
2. 选择 `mode = collect` 点击运行；
3. 运行完成后检查你的 `event-radar-data` 仓库，应自动出现 `data/l0/YYYY/YYYY-MM-DD.jsonl` 与 `data/l1/YYYY/YYYY-MM-DD.jsonl`；
4. 此后 Actions 将自动按以下节奏无人值守运行（全部错开 `:00/:15/:30/:45` 高峰分钟降低丢包）：
   - **每 15 分钟**（`:07 / :22 / :37 / :52`）采集一次并自动刷新 `views/` 与 `docs/` 面板；
   - **每日 08:28 与 20:28（UTC+8）**触发早晚简报推送。
5. **可选 · 解决 GitHub 免费 Cron 延迟/冷启动漏跑（0 元 100% 准点）**：
   - `collect.yml` 已原生支持 `repository_dispatch`（事件类型 `collect` / `digest` / `both`）；
   - 将仓库内置的 `scripts/cf_worker_cron.js` 粘贴到 **Cloudflare Workers 免费版**，配置环境变量 `GITHUB_REPO` 与 `GITHUB_PAT`（仅需代码仓 `Contents: Read and write`），再添加一个 `*/15 * * * *` Cron Trigger，即可实现全年 0 元、误差 < 3 秒的精准触发。

---

## 二、方案 B：一键迁移至个人低配云服务器（VPS Cron）

如果部分国内 7×24 财经源在境外 GitHub Actions 节点受限，可在任意 1C1G 低配 Linux 云服务器（Ubuntu/Debian/CentOS，Python 3.11+）无缝接管，数据依然持续推回同一个 `DATA_REPO`：

```bash
# 1. 克隆代码仓
git clone https://github.com/aeolira-dev/event-radar.git ~/event-radar
cd ~/event-radar

# 2. 复制并填写本地环境变量（.env 已被 .gitignore 忽略）
cp .env.example .env
chmod 600 .env
# 编辑 .env，填入 DATA_REPO、DATA_REPO_TOKEN 及可选的 LLM / Webhook / WATCHLIST_CODES

# 3. 首次本地冒烟验证
python3 -m event_radar doctor
./scripts/vps_cron.sh collect

# 4. 写入 Crontab（每 15 分钟采集 + 08:30 / 20:30 早晚简报，假设服务器为 UTC+8 时区）
crontab -e
```

在 `crontab` 中追加：
```cron
*/15 * * * * /home/youruser/event-radar/scripts/vps_cron.sh collect >> /home/youruser/event-radar/.cache/cron.log 2>&1
30 8,20 * * * /home/youruser/event-radar/scripts/vps_cron.sh digest >> /home/youruser/event-radar/.cache/cron.log 2>&1
```

---

## 三、本地研究日常用法（零耦合对齐行情 & 迭代打分表）

将你的公开数据仓克隆到本地后，即可离线完成日报查阅、行业脉冲验证与规则打分重放：

```bash
# 1. 同步最新归档数据
git -C ~/event-radar-data pull --ff-only

# 2. 按需渲染某天 Markdown 日报
python3 -m event_radar digest --data-dir ~/event-radar-data --date 2026-12-09

# 3. 先聚焦单个行业（如“半导体”）对齐外部日线行情（CSV / JSONL / Parquet）
python3 -m event_radar label-impulse \
  --data-dir ~/event-radar-data \
  --market-data ~/quant-data/etf_daily.csv \
  --sector 半导体 \
  --write-l2

# 4. 零重抓、零调大模型重跑历史统计，迭代 rules/scoring_v1.toml
python3 -m event_radar score-replay \
  --data-dir ~/event-radar-data \
  --rules rules/scoring_v1.toml \
  --group-by event_type \
  --sector 半导体
```

---

## 四、在任意 AI 客户端中 1 分钟接入 MCP

本仓库内置零依赖 STDIO MCP 服务，可在 Antigravity、Claude Code、Codex、Cursor 等客户端的 MCP 配置中添加：

```json
{
  "mcpServers": {
    "event-radar": {
      "command": "python3",
      "args": ["-m", "event_radar", "mcp", "--data-dir", "/path/to/event-radar-data"]
    }
  }
}
```
