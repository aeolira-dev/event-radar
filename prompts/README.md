# Event Radar 提示词系统（`prompts/`）

本目录集中管理 `event-radar` 全部大模型提示词模板，使提示词**版本化、外置可维护、与业务代码解耦**，修改分析口吻、投研框架或输出重点时无需改动 Python 源码。

## 目录清单

| 文件 | Prompt ID | 作用 | 默认调用时机 / 模型策略 |
| :--- | :--- | :--- | :--- |
| `l1_extract.toml` | `l1_extract` | L1 实时客观事实抽取（14 字段 `l1.v2`） | 每 15 分钟 `collect`；走 3 级通道 `LLM_PRIORITY_* → LLM_* → LLM_FALLBACK_* → rule-fallback-v2` |
| `daily_brief.toml` | `daily_brief` | 头版 4 段白话早晚报专栏润色 | 每日早晚 `digest`（1 次轻量调用） |
| `ai_research_judgment.toml` | `ai_research_judgment` | **定时 AI 研判（通俗白话 + 深度拆解双层版）**（30 秒白话速读、生僻词解释、主线拆解、政策传导、反差雷达、避坑清单与简单观察法） | 每日 08:28 盘前 / 20:28 盘后 / 周日复盘 `ai-judge`；默认优先使用 **`gemini-4-hydrogen`**（可通过 `AI_JUDGMENT_MODEL` 覆盖，异常自动故障切换） |
| `mcp_analyst_guide.toml` | `mcp_analyst_guide` | 外部 AI 客户端（Antigravity / Claude Code / Cursor）调用 MCP 时的标准投研提示词包 | 手动按需对话研究 |

## 常用 CLI 命令

```bash
# 查看所有已注册提示词、版本与场景
python3 -m event_radar prompts --list

# 查看单个提示词的完整渲染内容（支持指定 scenario）
python3 -m event_radar prompts --show ai_research_judgment --scenario morning

# 校验全部 prompts/*.toml 格式与必需场景完整性（也会自动运行在 doctor 中）
python3 -m event_radar prompts --validate
python3 -m event_radar doctor
```

## 定制提示词的 4 条规范

1. **占位符语法**：统一使用 `{{var_name}}`（例如 `{{sectors}}`、`{{context_json}}`），不会与 JSON Schema 里的 `{}` 冲突。
2. **保留输出 JSON 契约**：`l1_extract.toml`、`daily_brief.toml` 与 `ai_research_judgment.toml` 对应的下游解析器会严格校验 JSON 键名与类型；调整分析视角、语气或重点时请保持 JSON 键名不变。
3. **严守客观合规红线**：运行时护栏（`_FORBIDDEN_ADVICE_RE` + `SecretLeakGuard`）会自动拦截任何具体买卖推荐、仓位建议、目标价或密钥泄漏；请勿在提示词中要求模型给出买卖点位或主观涨跌分数。
4. **版本号递增**：每次实质性修改提示词后，请同步递增对应文件顶部的 `version` 字段（例如 `ai-judgment-v1.0` → `ai-judgment-v1.1`），以便在归档文件 `views/ai_judgments/` 中回溯不同提示词版本的研判质量。
