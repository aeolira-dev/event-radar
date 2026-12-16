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
2. **可选大模型配置（不配则自动走内置 `rule-fallback-v2` 规则引擎，0 成本照常运行；支持最多 3 级自动故障切换 `LLM_PRIORITY_*` → `LLM_*` → `LLM_FALLBACK_*`）**：
   - 第 1 优先级（可选最高顺位，如 Google Gemini）：`LLM_PRIORITY_BASE_URL`（如 `https://generativelanguage.googleapis.com/v1beta/openai`）、`LLM_PRIORITY_API_KEY`（Secret）、`LLM_PRIORITY_MODEL`（如 `gemini-3.5-flash-lite` 或 `gemini-4-hydrogen`）、`LLM_PRIORITY_REASONING_EFFORT`（默认 `low`）
   - 第 2 优先级（默认主通道，如 DeepSeek）：`LLM_BASE_URL`（默认 `https://api.deepseek.com/v1`）、`LLM_API_KEY`（Secret）、`LLM_MODEL`（默认 `deepseek-flash`）
   - 第 3 优先级（可选备用兜底通道）：`LLM_FALLBACK_BASE_URL`、`LLM_FALLBACK_API_KEY`（Secret）、`LLM_FALLBACK_MODEL`（支持 `auto`）
   - **定时 AI 深度研判（每日 08:28 盘前 / 20:28 盘后 / 周日复盘）**：默认直接复用 `LLM_PRIORITY_*` 的 Gemini 端点与密钥，并固定调用 `AI_JUDGMENT_MODEL`（默认 **`gemini-4-hydrogen`**，思考强度 `AI_JUDGMENT_REASONING_EFFORT=medium`）；如需单独指定接口或密钥，可额外配置 `AI_JUDGMENT_BASE_URL` 与 `AI_JUDGMENT_API_KEY`（Secret）。提示词全部外置于 `prompts/*.toml`，可通过 `python3 -m event_radar prompts --list` 查看或定制。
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
5. **推荐 · 解决 GitHub 免费 Cron 延迟/冷启动漏跑（Cloudflare Workers 0 元 100% 准点）**：
   - `collect.yml` 已原生支持 `repository_dispatch`（事件类型 `collect` / `digest` / `both`，并支持 `client_payload.dry_run` 静默联调）；
   - 仓库已内置生产级 **Cloudflare Worker 定时调度器**（`scripts/cf_worker_cron.js` + `workers/cron-dispatcher/wrangler.toml`），默认 `CADENCE_MODE = "smart"` 自动对齐 A 股盘中 15 分钟、16:00–17:59 错峰 1 小时、晚间/美股半价 15 分钟、周末 30 分钟，并在每日 `08:30` / `20:30`（UTC+8）固定触发 `both` 早晚简报；同时暴露零密钥泄漏的 `GET /health` 健康检查与可选鉴权 `POST /trigger` 手动联调接口。
   - **一键部署（Wrangler CLI 或 Cloudflare MCP）**：
     ```bash
     # 1. 部署 Worker 并绑定你的代码仓（不要写数据仓）
     npx wrangler deploy \
       --config workers/cron-dispatcher/wrangler.toml \
       --var GITHUB_REPO:<your-github-owner>/event-radar

     # 2. 写入最小权限 GitHub PAT（仅授权代码仓 Contents: Read and write）
     npx wrangler secret put GITHUB_PAT --config workers/cron-dispatcher/wrangler.toml

     # 3. （可选）写入手动触发口令，启用 POST /trigger 做 dry_run 联调
     npx wrangler secret put TRIGGER_SECRET --config workers/cron-dispatcher/wrangler.toml
     ```
   - 也可以在 Cloudflare Dashboard 直接新建 Worker，粘贴 `scripts/cf_worker_cron.js`，添加 `GITHUB_REPO`（Variable）与 `GITHUB_PAT`（Secret）并绑定 `*/15 * * * *` Cron Trigger。部署后访问 `https://<your-worker>.workers.dev/health` 确认 `configured.github_repo` 与 `configured.github_pat` 均为 `true` 即可全年 0 元、误差 < 3 秒精准触发。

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

## 四、作为 Antigravity 原生插件安装（或任意 MCP 客户端接入）

### 方式 1：Antigravity 原生插件一键安装（推荐，免 `pip install`）

本仓库已按 Google Antigravity 原生插件规范封装 `plugin.json`、`mcp_config.json`、`scripts/run_mcp.py`、`skills/event-radar/`、`rules/event-radar.md`、`agents/event-radar-analyst.md` 与 `assets/logo.svg`：

```bash
# 1. 从 GitHub 仓库或本地目录直接安装为原生插件
agy plugin install https://github.com/aeolira-dev/event-radar
# 或本地开发校验与安装：
agy plugin validate ./event-radar
agy plugin install ./event-radar
```

安装后由于插件声明了数据源变量 `EVENT_RADAR_DATA_SOURCE`，默认处于待配置状态（插件默认使用跨平台 `uv run --no-project python` 启动 `scripts/run_mcp.py`，Windows / macOS / Linux 三端一致且无需 `pip install`）：
1. 在 **Antigravity App** 左侧 **Customizations > Installed**（或 CLI `/plugin` 的 Installed 标签按空格）开启 `Event Radar`；
2. 在弹窗中填入唯一的 **`EVENT_RADAR_DATA_SOURCE`**（二选一，支持自动识别模式）：
   - **免克隆只读模式（推荐日常对话）**：填入你的公开静态站 `api/v1` 地址（如 `https://<your-owner>.github.io/<your-data-repo>/api/v1` 或自有镜像域名），自动暴露 **9 个**标准化只读 `radar_*` 工具（含 3–6 KB 极速盘前汇总 `radar_get_pre_open_brief`、盘前量化预测与定时 AI 研判）；
   - **本地全量研究模式**：填入本地克隆的数据仓绝对路径（如 `~/event-radar-data`），自动开放全部 **19 个**只读与量化回测工具（`radar_*` + `score_replay` / `export_quant_factors` / `list_events` 等），并默认禁用写入类操作（`--no-write`）。
3. 启用后即可在对话中直接提问、输入 `/event-radar` 调用技能，或在 Agents 列表中选用专属 `event-radar-analyst`（CLI：`agy --agent event-radar-analyst`）。

### 方式 2：在任意 AI 客户端手动配置 STDIO MCP（Claude Code / Codex / Cursor 等）

如不使用原生插件加载器，可参考 [mcp_config.example.json](../mcp_config.example.json)，在客户端 MCP 配置中添加（将路径替换为本机真实路径）。

**推荐（三端一致，需已安装 `uv`）**：

```json
{
  "mcpServers": {
    "event-radar": {
      "command": "uv",
      "args": ["run", "--no-project", "python", "/path/to/event-radar/scripts/run_mcp.py", "--auto-source", "--no-write"],
      "env": {
        "EVENT_RADAR_DATA_SOURCE": "https://<your-owner>.github.io/<your-data-repo>/api/v1"
      }
    }
  }
}
```

**无 `uv` 环境的纯 Python 替代写法（零第三方依赖）**：
- **macOS / Linux**：将 `"command"` 改为 `"python3"`，`"args"` 改为 `["/path/to/event-radar/scripts/run_mcp.py", "--auto-source", "--no-write"]`；
- **Windows（无 `python3` 别名时）**：将 `"command"` 改为 `"python"`，`"args"` 改为 `["C:\\path\\to\\event-radar\\scripts\\run_mcp.py", "--auto-source", "--no-write"]`：

```json
{
  "mcpServers": {
    "event-radar": {
      "command": "python",
      "args": ["C:\\path\\to\\event-radar\\scripts\\run_mcp.py", "--auto-source", "--no-write"],
      "env": {
        "EVENT_RADAR_DATA_SOURCE": "https://<your-owner>.github.io/<your-data-repo>/api/v1"
      }
    }
  }
}
```


---

## 五、解决国内访问 GitHub Pages 不稳定：Cloudflare 自定义域名镜像 / Vercel 托管

由于国内直连 `*.github.io` 或默认的 `*.pages.dev` / `*.workers.dev` 偶发丢包或超时，推荐用以下任一 **0 元方案**挂载自有域名或备用镜像（且不受 Cloudflare Pages 每月 500 次构建上限限制）：

### 方案 1：Cloudflare Worker 边缘镜像（推荐 · 零构建额度限制 · 3 分钟自动同步）
仓库内置了通用镜像 Worker（`scripts/cf_worker_mirror.js` + `workers/site-mirror/wrangler.jsonc`），从 Cloudflare 全球边缘节点拉取你的公开数据仓 Pages（并在主源抖动时自动回退至 `raw.githubusercontent.com`），配合 **Custom Domain** 即可在手机和桌面端秒开：

```bash
npx wrangler deploy \
  --config workers/site-mirror/wrangler.jsonc \
  --var UPSTREAM_PAGES_BASE:https://<your-owner>.github.io/<your-data-repo> \
  --var UPSTREAM_RAW_BASE:https://raw.githubusercontent.com/<your-owner>/<your-data-repo>/main/docs
```

随后在 Cloudflare Dashboard 中为该 Worker 绑定自有子域名（如 `radar.<your-domain>`），即可直接通过：
- `https://radar.<your-domain>/outlook.html`（《宏观经济导读与趋势前瞻》移动端优先专页）
- `https://radar.<your-domain>/`（《双市场总览》首页）

### 方案 2：Vercel 静态托管备用
登录 Vercel，选择导入你的公开数据仓 `event-radar-data`：
- **Framework Preset**：`Other`
- **Root Directory**：`docs`（或直接保留仓库根目录并放置 `vercel.json` 将根路径映射至 `docs`）
- 绑定自定义域名后即可作为第二条稳定访问线路（建议对高频采集仓开启 Vercel Ignored Build Step 或按小时构建，以节省免费部署额度）。

