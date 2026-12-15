"""Offline unit tests for the externalized prompt system and scheduled AI deep judgment module."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from event_radar.ai_judgment import (
    DEFAULT_JUDGMENT_MODEL,
    AiJudgmentLlmConfig,
    load_cached_ai_judgment,
    render_ai_judgment_markdown,
    render_ai_judgment_telegram_block,
    resolve_judgment_window,
    run_ai_judgment,
    validate_ai_judgment_payload,
)
from event_radar.cli import main as cli_main
from event_radar.cli import run_collect_pipeline
from event_radar.digest import render_daily_digest, render_telegram_digest_html
from event_radar.extractor import L1Extractor, LlmConfig
from event_radar.mcp_server import EventRadarMcpServer
from event_radar.prompts import list_prompts, load_prompt, render_template, validate_prompts
from event_radar.security import SecretLeakGuard
from event_radar.storage import JsonlArchiveStore
from event_radar.views import build_archive_views

TZ_UTC8 = timezone(timedelta(hours=8))


def _sample_valid_judgment_json() -> dict:
    return {
        "stance": {
            "label": "中性震荡 · 结构分化",
            "tone": "warn",
            "overseas_impact": "隔夜美股小幅调整且美债利率平稳，对 A 股开盘风险偏好略有牵制但未见系统性冲击。",
            "confidence_note": "红利防守与外盘映射确定性较高，主要分歧在科技细分催化能否走出放量持续性。",
        },
        "executive_summary": (
            "今日盘前整体维持中性震荡与结构分化定调，外盘科技小幅承压限制高估值弹性，"
            "资金更可能围绕具备硬催化与低位赔率的硬科技细分和红利底仓展开轮动，同时警惕连续上涨方向兑现分歧。"
        ),
        "core_themes": [
            {
                "title": "国产算力与光通信硬催化",
                "direction": "重点关注",
                "horizon": "1~3日",
                "sectors": ["电子", "通信"],
                "logic": "国内算力订单落地与核心供应链景气度抬升，在海外芯片小幅回调背景下具备相对独立催化逻辑。",
                "risk_note": "若集合竞价高开幅度过大且开盘后成交未能放量，需防范短线兑现回落。",
            },
            {
                "title": "高股息红利与防守底仓",
                "direction": "防御观察",
                "horizon": "1~2周",
                "sectors": ["银行", "公用事业"],
                "logic": "海外风险偏好偏谨慎且长端利率平稳时，具备稳定现金流的防御资产容易承担波动缓冲角色。",
                "risk_note": "若成长主线迅速放量反攻，红利方向弹性相对有限。",
            },
        ],
        "policy_and_catalysts": [
            {
                "event": "部委推动算力基础设施与先进制造专项落地",
                "source_hint": "国家部委官方",
                "transmission": "上游光模块、服务器代工与国产算力芯片率先映射订单预期，中下游政企应用节奏偏中期验证。",
                "pace": "1~2周持续跟踪",
            }
        ],
        "divergence_watch": [
            {
                "target": "电子",
                "signal": "消息热但ETF滞跌",
                "interpretation": "国内细分催化密集但受隔夜费城半导体调整压制，需观察盘中 ETF 承接力确认资金态度。",
            }
        ],
        "risk_checklist": [
            {
                "level": "high",
                "title": "海外科技波动与风险闸门约束",
                "detail": "若纳指与费城半导体延续调整且 VIX 抬升，将压制 A 股高弹性成长板块的短线风险偏好。",
            },
            {
                "level": "medium",
                "title": "高位板块利好兑现分歧",
                "detail": "近 5 日累计涨幅较大的热门方向在消息密集落地后易出现冲高回落。",
            },
        ],
        "watchpoints": [
            {
                "trigger": "9:30-10:00 电子/通信 ETF 放量承接情况",
                "confirm": "开盘回踩不破均价线且成交明显放量，说明硬科技细分催化获资金认可。",
                "invalidate": "高开低走且放量跌破开盘价，说明短线以兑现分歧为主，宜回归防守观察。",
            }
        ],
    }


class TestPromptSystemAndAiJudgment(unittest.TestCase):
    def test_prompt_system_validation_and_template_rendering(self) -> None:
        status = validate_prompts()
        self.assertGreaterEqual(len(status), 4)
        for rel, val in status.items():
            self.assertEqual(val, "ok", f"{rel} failed: {val}")

        specs = list_prompts()
        ids = {s.id for s in specs}
        self.assertTrue({"l1_extract", "daily_brief", "ai_research_judgment", "mcp_analyst_guide"}.issubset(ids))

        # Curly JSON braces stay intact while {{var}} substitutes cleanly
        rendered = render_template('{"a": 1, "b": "{{val}}"}', {"val": "ok"})
        self.assertEqual(rendered, '{"a": 1, "b": "ok"}')

        aj_spec = load_prompt("ai_research_judgment")
        self.assertEqual(aj_spec.model_defaults.get("model"), DEFAULT_JUDGMENT_MODEL)
        self.assertIn("morning", aj_spec.scenarios)
        self.assertIn("evening", aj_spec.scenarios)
        self.assertIn("weekly", aj_spec.scenarios)
        user_msg = aj_spec.render_user(
            {"date": "2026-12-15", "window": "morning", "as_of_utc8": "2026-12-15T08:30:00+08:00", "context_json": "{}"},
            scenario="morning",
        )
        self.assertIn("盘前深度研判", user_msg)
        self.assertIn("2026-12-15", user_msg)

        # L1Extractor loads from prompts/l1_extract.toml cleanly
        extractor = L1Extractor()
        sys_p = extractor._build_system_prompt(batch_mode=False)
        self.assertIn("schema l1.v2", sys_p)
        self.assertIn("电子", sys_p)

    def test_ai_judgment_llm_routing_defaults_to_gemini4_hydrogen(self) -> None:
        env = {
            "LLM_PRIORITY_BASE_URL": "https://generativelanguage.googleapis.com/v1beta/openai",
            "LLM_PRIORITY_API_KEY": "unit-test-priority-key-placeholder",
            "LLM_PRIORITY_MODEL": "gemini-3.5-flash-lite",
            "LLM_BASE_URL": "https://api.deepseek.com/v1",
            "LLM_API_KEY": "unit-test-deepseek-key-placeholder",
            "LLM_MODEL": "deepseek-flash",
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = AiJudgmentLlmConfig.from_env()
            self.assertTrue(cfg.is_enabled)
            self.assertTrue(cfg.has_dedicated)
            self.assertEqual(cfg.active_model, "gemini-4-hydrogen")
            eps = list(cfg.iter_endpoints())
            self.assertEqual([e.model for e in eps], ["gemini-4-hydrogen", "gemini-3.5-flash-lite", "deepseek-flash"])
            self.assertEqual(eps[0].name, "ai_judgment")
            self.assertEqual(eps[0].base_url, "https://generativelanguage.googleapis.com/v1beta/openai")

        # When only DeepSeek is configured (no Gemini priority), do NOT send gemini-4-hydrogen to DeepSeek
        env_ds_only = {
            "LLM_BASE_URL": "https://api.deepseek.com/v1",
            "LLM_API_KEY": "unit-test-deepseek-key-placeholder",
            "LLM_MODEL": "deepseek-flash",
        }
        with patch.dict(os.environ, env_ds_only, clear=True):
            cfg2 = AiJudgmentLlmConfig.from_env()
            self.assertTrue(cfg2.is_enabled)
            self.assertFalse(cfg2.has_dedicated)
            self.assertEqual(cfg2.active_model, "deepseek-flash")
            self.assertEqual([e.model for e in cfg2.iter_endpoints()], ["deepseek-flash"])

        # SecretLeakGuard blocks AI_JUDGMENT_API_KEY literals
        guard = SecretLeakGuard(env={"AI_JUDGMENT_API_KEY": "secret-judgment-token-xyz-99999"})
        findings = guard.scan("leaked secret-judgment-token-xyz-99999 here")
        self.assertIn("env:AI_JUDGMENT_API_KEY", findings)

    def test_resolve_judgment_window_auto(self) -> None:
        self.assertEqual(resolve_judgment_window("auto", datetime(2026, 12, 15, 8, 28, tzinfo=TZ_UTC8)), "morning")
        self.assertEqual(resolve_judgment_window("auto", datetime(2026, 12, 15, 20, 28, tzinfo=TZ_UTC8)), "evening")
        # 2026-12-20 is Sunday -> weekly review in evening
        self.assertEqual(resolve_judgment_window("auto", datetime(2026, 12, 20, 20, 28, tzinfo=TZ_UTC8)), "weekly")
        self.assertEqual(resolve_judgment_window("pre_open"), "morning")
        self.assertEqual(resolve_judgment_window("weekly"), "weekly")

    def test_validate_ai_judgment_guardrails(self) -> None:
        valid = _sample_valid_judgment_json()
        ok = validate_ai_judgment_payload(valid)
        self.assertIsNotNone(ok)

        # Forbidden trading advice must be rejected
        bad = json.loads(json.dumps(valid, ensure_ascii=False))
        bad["executive_summary"] = "今日行情偏强，建议买入科技龙头，目标价120元稳赚不赔。"
        self.assertIsNone(validate_ai_judgment_payload(bad))

        # Missing required sections must be rejected
        incomplete = dict(valid)
        incomplete["watchpoints"] = []
        self.assertIsNone(validate_ai_judgment_payload(incomplete))

    def test_end_to_end_ai_judgment_retry_failover_views_digest_api_and_mcp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data_repo"
            state_dir = Path(tmp) / "state"
            run_collect_pipeline(
                data_dir=data_dir,
                state_dir=state_dir,
                dry_run=True,
                offline_fixture=True,
            )
            store = JsonlArchiveStore(data_dir=data_dir)
            dates = store.list_dates("l0")
            self.assertTrue(dates)
            latest_date = dates[-1]

            # 1) Simulate HTTP 400 on reasoning_effort='medium' -> automatic retry with 'low' -> success on gemini-4-hydrogen
            calls: list[dict] = []

            def fake_post_retry(url: str, headers: dict[str, str], body: bytes, timeout: int) -> bytes:
                req = json.loads(body.decode("utf-8"))
                calls.append({"url": url, "model": req.get("model"), "effort": req.get("reasoning_effort")})
                if req.get("reasoning_effort") == "medium":
                    raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(b"unsupported effort"))
                resp = {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(_sample_valid_judgment_json(), ensure_ascii=False),
                            },
                        }
                    ]
                }
                return json.dumps(resp, ensure_ascii=False).encode("utf-8")

            llm_cfg = AiJudgmentLlmConfig(
                base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                api_key="dummy-gemini-key-12345678",
                model="gemini-4-hydrogen",
                reasoning_effort="medium",
                fallback_llm=LlmConfig(
                    base_url="https://api.deepseek.com/v1",
                    api_key="dummy-ds-key-12345678",
                    model="deepseek-flash",
                ),
            )
            record = run_ai_judgment(
                store=store,
                date_str=latest_date,
                window="morning",
                llm_config=llm_cfg,
                http_post=fake_post_retry,
                write_files=True,
            )
            self.assertIsNotNone(record)
            assert record is not None
            self.assertEqual(record["model"], "gemini-4-hydrogen")
            self.assertEqual(record["endpoint"], "ai_judgment")
            self.assertEqual(record["prompt_id"], "ai_research_judgment")
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0]["effort"], "medium")
            self.assertEqual(calls[1]["effort"], "low")

            # Verify persisted files
            self.assertTrue((data_dir / "views" / "ai_judgment.json").is_file())
            self.assertTrue((data_dir / "views" / "ai_judgment.md").is_file())
            self.assertTrue(
                (data_dir / "views" / "ai_judgments" / latest_date[:4] / f"{latest_date}_morning.json").is_file()
            )
            loaded = load_cached_ai_judgment(store, latest_date)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["model"], "gemini-4-hydrogen")

            md_text = render_ai_judgment_markdown(record)
            self.assertIn("gemini-4-hydrogen", md_text)
            self.assertIn("可证伪观察清单", md_text)
            tg_block = render_ai_judgment_telegram_block(record)
            self.assertIn("gemini-4-hydrogen", tg_block)

            # 2) Build static views & verify outlook.html, index.html, digest, api/v1, and read-only MCP
            build_archive_views(store=store)
            outlook_html = (data_dir / "docs" / "outlook.html").read_text(encoding="utf-8")
            index_html = (data_dir / "docs" / "index.html").read_text(encoding="utf-8")
            self.assertIn("sec-ai-judgment", outlook_html)
            self.assertIn("gemini-4-hydrogen", outlook_html)
            self.assertIn("ai-judgment-strip", index_html)
            self.assertIn("gemini-4-hydrogen", index_html)

            # Markdown & Telegram digests include AI judgment summary
            digest_md, _ = render_daily_digest(store, date_str=latest_date, window="morning")
            self.assertIn("盘前深度研判", digest_md)
            self.assertIn("gemini-4-hydrogen", digest_md)
            tg_pages, _, _ = render_telegram_digest_html(store, date_str=latest_date, window="morning")
            self.assertIn("gemini-4-hydrogen", tg_pages[0])

            # Standardized api/v1/ai_judgment.json & latest.json
            api_aj_path = data_dir / "docs" / "api" / "v1" / "ai_judgment.json"
            self.assertTrue(api_aj_path.is_file())
            api_aj = json.loads(api_aj_path.read_text(encoding="utf-8"))
            self.assertTrue(api_aj["available"])
            self.assertEqual(api_aj["judgment"]["model"], "gemini-4-hydrogen")

            # Read-only MCP tool `radar_get_ai_judgment`
            srv = EventRadarMcpServer(
                data_dir=data_dir,
                state_dir=state_dir,
                api_dir=data_dir / "docs" / "api" / "v1",
                read_only=True,
            )
            resp = srv.handle_request(
                {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "radar_get_ai_judgment", "arguments": {}}}
            )
            assert resp is not None
            mcp_data = json.loads(resp["result"]["content"][0]["text"])
            self.assertTrue(mcp_data["available"])
            self.assertEqual(mcp_data["judgment"]["model"], "gemini-4-hydrogen")

            # 3) Test automatic failover from gemini-4-hydrogen (HTTP 503) -> deepseek-flash
            def fake_post_failover(url: str, headers: dict[str, str], body: bytes, timeout: int) -> bytes:
                req = json.loads(body.decode("utf-8"))
                if req.get("model") == "gemini-4-hydrogen":
                    raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, io.BytesIO(b"overloaded"))
                resp = {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": json.dumps(_sample_valid_judgment_json(), ensure_ascii=False)},
                        }
                    ]
                }
                return json.dumps(resp, ensure_ascii=False).encode("utf-8")

            rec_fb = run_ai_judgment(
                store=store,
                date_str=latest_date,
                window="evening",
                llm_config=llm_cfg,
                http_post=fake_post_failover,
                write_files=False,
            )
            self.assertIsNotNone(rec_fb)
            assert rec_fb is not None
            self.assertEqual(rec_fb["model"], "deepseek-flash")
            self.assertEqual(rec_fb["endpoint"], "primary")

    def test_cli_prompts_and_doctor(self) -> None:
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc_val = cli_main(["prompts", "--validate"])
        self.assertEqual(rc_val, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["prompts/ai_research_judgment.toml"], "ok")

        buf2 = io.StringIO()
        with patch("sys.stdout", buf2):
            rc_show = cli_main(["prompts", "--show", "ai_research_judgment", "--scenario", "morning", "--format", "json"])
        self.assertEqual(rc_show, 0)
        shown = json.loads(buf2.getvalue())
        self.assertEqual(shown["id"], "ai_research_judgment")
        self.assertIn("selected_scenario", shown)

        buf3 = io.StringIO()
        with patch("sys.stdout", buf3):
            rc_doc = cli_main(["doctor"])
        self.assertEqual(rc_doc, 0)
        doc = json.loads(buf3.getvalue())
        self.assertEqual(doc["configs"]["prompts/ai_research_judgment.toml"], "ok")
        self.assertIn("AI_JUDGMENT_model", doc["env_status"])


if __name__ == "__main__":
    unittest.main()
