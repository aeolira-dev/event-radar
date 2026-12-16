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
        "plain_tldr": {
            "mood_in_one_line": "今天就像多云微风天：海外股市刚跌了一小波，A股大概率先晃一晃，不是普涨行情，别急着一开盘就冲。",
            "what_matters_most": "工信部推进算力基础设施与行业标准落地，芯片和光模块这些 AI 硬件方向有实打实的新消息支撑。",
            "beginner_reminder": "震荡天里最容易踩坑的就是看到新闻大热、开盘大涨时追进去，耐心等开盘半小时看稳不稳更踏实。",
        },
        "jargon_translator": [
            {
                "term": "10年期美债利率",
                "plain_meaning": "可以理解成全球大资金借钱的基准利息，就像房贷基准利率一样。",
                "why_it_matters": "利率平稳时科技股压力不大；一旦突然冲高，高估值成长股往往容易跟着晃。",
            },
            {
                "term": "红利资产",
                "plain_meaning": "指银行、水电这类每年稳稳分红、平时涨得慢但跌得也相对少的稳健方向。",
                "why_it_matters": "当海外市场偏冷、大家偏谨慎时，资金常常喜欢先躲进这类稳健板块里避风。",
            },
        ],
        "stance": {
            "label": "震荡分化 · 耐心观望",
            "tone": "warn",
            "overseas_impact": "隔夜美股小幅调整，但全球借钱利率大体平稳，对 A 股开盘气氛略有牵制，未见系统性恐慌。",
            "confidence_note": "稳健防守方向确定性较高，主要分歧在科技细分催化能否走出放量持续性。",
        },
        "executive_summary": (
            "今日盘前整体维持震荡分化基调，外盘科技小幅偏弱限制普涨空间，"
            "资金更可能围绕有新催化的芯片算力细分和银行水电等稳健方向轮动，同时注意连续上涨方向别盲目追高。"
        ),
        "core_themes": [
            {
                "title": "国产算力与光通信催化",
                "direction": "重点关注",
                "horizon": "1~3天短线",
                "sectors": ["电子", "通信"],
                "plain_sectors": "芯片手机与算力光模块（电子/通信）",
                "plain_takeaway": "国内算力有实打实的新消息撑腰，但外盘芯片刚跌过，先看早盘能不能低开走稳。",
                "logic": "国内算力订单落地与核心供应链景气度抬升，在海外芯片小幅回调背景下具备相对独立催化逻辑。",
                "risk_note": "如果开盘高开太多且成交跟不上，容易冲高回落，切忌头脑发热追高。",
            },
            {
                "title": "银行水电等稳健分红方向",
                "direction": "稳健防守",
                "horizon": "1~2周中期",
                "sectors": ["银行", "公用事业"],
                "plain_sectors": "大型银行与水电燃气（银行/公用事业）",
                "plain_takeaway": "外盘偏谨慎时，这类分红稳、波动小的方向常起到压舱石作用。",
                "logic": "海外风险情绪偏谨慎且长端利率平稳时，具备稳定现金流的防守资产容易承担波动缓冲角色。",
                "risk_note": "如果科技成长主线迅速放量走强，这类稳健方向弹性会相对偏小。",
            },
        ],
        "policy_and_catalysts": [
            {
                "event": "部委推动算力基础设施与先进制造专项落地",
                "source_hint": "国家部委官方",
                "plain_impact": "属于偏暖的产业支持信号，利好算力硬件和相关配套企业，但通常需要一两周慢慢观察落地节奏。",
                "transmission": "上游光模块、服务器代工与国产算力芯片率先受益于订单预期，中下游政企应用节奏偏中期验证。",
                "pace": "1~2周持续观察",
            }
        ],
        "divergence_watch": [
            {
                "target": "电子（芯片与消费硬件）",
                "signal": "消息热但没涨动",
                "interpretation": "国内细分好消息密集，但受昨晚海外芯片股下跌拖累暂时没涨开，要看盘中承接力确认资金态度。",
            }
        ],
        "risk_checklist": [
            {
                "level": "high",
                "title": "海外科技股波动压制情绪",
                "detail": "如果美股科技指数继续下跌且恐慌指数走高，会影响 A 股高弹性成长板块的短线气氛。",
            },
            {
                "level": "medium",
                "title": "连涨热门方向防冲高回落",
                "detail": "前几天已经涨得比较多的板块在好消息刷屏后，容易出现短线获利盘兑现。",
            },
        ],
        "watchpoints": [
            {
                "trigger": "上午 9:30-10:00 芯片和算力 ETF 能不能走稳",
                "confirm": "开盘回踩不破分时均线且成交放大，说明资金真的认可这条新催化。",
                "invalidate": "高开低走且放量跌破开盘价，说明大家趁热闹获利了结，先观望别凑热闹。",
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
        self.assertIn("盘前研判", user_msg)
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
        ok = validate_ai_judgment_payload(valid, require_v2=True)
        self.assertIsNotNone(ok)
        assert ok is not None
        self.assertIn("plain_tldr", ok)
        self.assertEqual(len(ok["jargon_translator"]), 2)

        # Legacy v1 payload without plain_tldr still loads cleanly when require_v2=False, but rejected when require_v2=True
        v1_legacy = json.loads(json.dumps(valid, ensure_ascii=False))
        v1_legacy.pop("plain_tldr")
        v1_legacy.pop("jargon_translator")
        self.assertIsNotNone(validate_ai_judgment_payload(v1_legacy, require_v2=False))
        self.assertIsNone(validate_ai_judgment_payload(v1_legacy, require_v2=True))

        # Forbidden trading advice must be rejected (including inside plain_tldr)
        bad = json.loads(json.dumps(valid, ensure_ascii=False))
        bad["plain_tldr"]["beginner_reminder"] = "今日行情偏强，建议买入科技龙头，目标价120元稳赚不赔。"
        self.assertIsNone(validate_ai_judgment_payload(bad, require_v2=True))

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
            self.assertEqual(record["schema_version"], "ai_judgment.v2")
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
            self.assertIn("30 秒大白话速读", md_text)
            self.assertIn("今日生僻词白话翻译", md_text)
            self.assertIn("10年期美债利率", md_text)
            tg_block = render_ai_judgment_telegram_block(record)
            self.assertIn("gemini-4-hydrogen", tg_block)
            self.assertIn("大白话", tg_block)

            # 2) Build static views & verify outlook.html, index.html, digest, api/v1, and read-only MCP
            build_archive_views(store=store)
            outlook_html = (data_dir / "docs" / "outlook.html").read_text(encoding="utf-8")
            index_html = (data_dir / "docs" / "index.html").read_text(encoding="utf-8")
            self.assertIn("sec-ai-judgment", outlook_html)
            self.assertIn("通俗白话版", outlook_html)
            self.assertIn("10年期美债利率", outlook_html)
            self.assertIn("ai-judgment-strip", index_html)
            self.assertIn("今天大白话定调", index_html)

            # Markdown & Telegram digests include AI judgment summary
            digest_md, _ = render_daily_digest(store, date_str=latest_date, window="morning")
            self.assertIn("盘前研判与白话解读", digest_md)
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

    def test_length_truncation_retries_lower_effort_and_sanitizes_tone(self) -> None:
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
            latest_date = store.list_dates("l0")[-1]

            calls: list[dict[str, object]] = []

            def fake_post_truncated(url: str, headers: dict[str, str], body: bytes, timeout: int) -> bytes:
                req = json.loads(body.decode("utf-8"))
                calls.append(
                    {
                        "model": req.get("model"),
                        "effort": req.get("reasoning_effort"),
                        "max_tokens": req.get("max_tokens"),
                    }
                )
                if req.get("reasoning_effort") == "medium":
                    return json.dumps(
                        {
                            "choices": [{"finish_reason": "length", "message": {"content": '{"plain_tldr":{'}}],
                            "usage": {
                                "prompt_tokens": 5000,
                                "completion_tokens": 16384,
                                "completion_tokens_details": {"reasoning_tokens": 14000},
                            },
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                payload = _sample_valid_judgment_json()
                payload["plain_tldr"]["beginner_reminder"] = "新手小白做财经扫盲时，别一看到热闹消息就冲动追高。"
                return json.dumps(
                    {
                        "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload, ensure_ascii=False)}}],
                        "usage": {"prompt_tokens": 5000, "completion_tokens": 2800},
                    },
                    ensure_ascii=False,
                ).encode("utf-8")

            llm_cfg = AiJudgmentLlmConfig(
                base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                api_key="unit-test-gemini-key-placeholder",
                model="gemini-4-hydrogen",
                reasoning_effort="medium",
                max_tokens=16384,
                fallback_llm=LlmConfig(
                    base_url="https://api.deepseek.com/v1",
                    api_key="unit-test-ds-key-placeholder",
                    model="deepseek-flash",
                ),
            )
            rec = run_ai_judgment(
                store=store,
                date_str=latest_date,
                window="morning",
                llm_config=llm_cfg,
                http_post=fake_post_truncated,
                write_files=False,
            )
            self.assertIsNotNone(rec)
            assert rec is not None
            # Must stay on gemini-4-hydrogen and step down medium -> low without failing over to deepseek
            self.assertEqual(rec["model"], "gemini-4-hydrogen")
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0]["effort"], "medium")
            self.assertEqual(calls[0]["max_tokens"], 16384)
            self.assertEqual(calls[1]["effort"], "low")
            self.assertEqual(calls[1]["max_tokens"], 16384)
            # Patronizing wording sanitized politely
            reminder = rec["plain_tldr"]["beginner_reminder"]
            self.assertNotIn("小白", reminder)
            self.assertNotIn("扫盲", reminder)
            self.assertIn("大众读者", reminder)

            # Verify DeepSeek non-reasoner endpoint is capped at 8192 while Gemini gets full 16384
            from event_radar.ai_judgment import _effective_max_tokens

            eps = list(llm_cfg.iter_endpoints())
            self.assertEqual(_effective_max_tokens(eps[0], 16384), 16384)
            self.assertEqual(_effective_max_tokens(eps[1], 16384), 8192)

    def test_morning_ai_judgment_consumes_matching_pre_open_forecast_view(self) -> None:
        from event_radar.ai_judgment import build_judgment_context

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
            target_date = store.list_dates("l0")[-1]

            # Seed frozen views/pre_open_forecast.json matching target_date (NO price_history.json needed!)
            sample_fc = {
                "schema_version": "pre_open_forecast.v1",
                "target_trade_date": target_date,
                "generated_at": f"{target_date}T08:28:05+08:00",
                "session_phase": "pre_open_morning",
                "session_badge": "盘前定稿",
                "calibration_mode": "walk_forward_ridge",
                "china_adr_enabled": True,
                "a50_barometer": {"price": 12720.5, "change_pct": 0.45, "trade_date": target_date},
                "summary_zh": "沪深300偏低开看承接，大盘蓝筹占优。",
                "broad_market": {
                    "primary_key": "CSI300",
                    "primary": {
                        "key": "CSI300",
                        "name": "沪深300",
                        "stance_label": "震荡分化",
                        "gap": {"pred_pct": -0.32, "prob_up_pct": 28.5},
                        "c2c": {"pred_pct": 0.12, "prob_up_pct": 54.0, "confidence": "medium"},
                        "o2c": {"pred_pct": 0.44, "prob_up_pct": 62.0},
                        "intraday_scenario": {"label": "低开看承接修复", "hint": "关注前30分钟承接"},
                    },
                    "indices": [
                        {
                            "key": k,
                            "name": nm,
                            "gap": {"pred_pct": -0.3, "prob_up_pct": 30.0},
                            "c2c": {"pred_pct": 0.1, "prob_up_pct": 53.0, "confidence": "medium"},
                            "intraday_scenario": {"label": "低开看承接修复"},
                        }
                        for k, nm in (
                            ("CSI300", "沪深300"),
                            ("SHCOMP", "上证指数"),
                            ("CYB", "创业板指"),
                            ("CSI1000", "中证1000"),
                            ("STAR50", "科创50"),
                        )
                    ],
                    "style_preference": {"code": "large_value", "label": "大盘蓝筹/红利防御占优"},
                    "drivers": [
                        {"key": "china_overnight", "label": "中概/海外A股隔夜盘中", "raw_pct": -0.55, "contrib_pct": -0.13},
                        {"key": "a50_fut", "label": "富时A50期货", "raw_pct": 0.45, "contrib_pct": 0.11},
                    ],
                },
                "sectors": {
                    "super_sectors": [
                        {
                            "id": f"sec_{i}",
                            "name": f"宏观板块{i}",
                            "etf_symbol": f"51000{i}.SH",
                            "gap_excess_pct": round(0.4 - 0.12 * i, 2),
                            "o2c_excess_pct": round(0.35 - 0.11 * i, 2),
                            "c2c_excess_pct": round(0.5 - 0.15 * i, 2),
                            "fwd3_excess_pct": round(0.6 - 0.18 * i, 2),
                            "signal_label": "偏强" if i < 3 else "谨慎",
                            "resonance_label": "共振",
                        }
                        for i in range(7)
                    ],
                },
                "oos_scorecard": {
                    "broad_market": {
                        "CSI300": {
                            "gap": {"n": 128, "all_hit_pct": 70.3, "high_conf_hit_pct": 81.7},
                            "c2c": {"n": 128, "all_hit_pct": 66.4, "high_conf_hit_pct": 70.4, "base_up_pct": 51.0},
                        }
                    },
                    "super_sectors": {"gap": {"rank_ic": 0.392}, "o2c": {"rank_ic": 0.164, "ls_spread_pct": 0.42}},
                    "sw_sectors": {"gap": {"rank_ic": 0.308}, "o2c": {"rank_ic": 0.074}, "fwd3": {"rank_ic": 0.088}},
                },
                "live_ledger": {"total_recorded": 5, "graded_count": 4, "gap_hit_pct": 75.0, "c2c_hit_pct": 50.0, "rows": [{"date": "2026-12-01"}]},
            }
            fc_path = data_dir / "views" / "pre_open_forecast.json"
            fc_path.parent.mkdir(parents=True, exist_ok=True)
            fc_path.write_text(json.dumps(sample_fc, ensure_ascii=False), encoding="utf-8")

            # 1) Morning / pre_open window loads matching frozen views/pre_open_forecast.json cleanly
            ctx, ctx_stats, r_date, r_win = build_judgment_context(
                store=store,
                date_str=target_date,
                window="pre_open",
            )
            self.assertEqual(r_date, target_date)
            self.assertEqual(r_win, "morning")
            self.assertEqual(ctx_stats["pre_open_forecast_ready"], 1)
            fc_ctx = ctx["pre_open_forecast"]
            self.assertIsNotNone(fc_ctx)
            self.assertEqual(len(fc_ctx["indices"]), 5)
            self.assertEqual(fc_ctx["style_preference"], "大盘蓝筹/红利防御占优")
            self.assertEqual(len(fc_ctx["top_bullish_super"]), 3)
            self.assertEqual(len(fc_ctx["top_caution_super"]), 3)
            self.assertEqual(fc_ctx["top_caution_super"][0]["name"], "宏观板块6")
            self.assertEqual(fc_ctx["a50_barometer"]["change_pct"], 0.45)
            self.assertTrue(len(fc_ctx["china_adr_signals"]) >= 1)
            self.assertEqual(fc_ctx["oos_highlights"]["csi300_gap_hit_pct"], 70.3)
            self.assertNotIn("rows", fc_ctx["live_ledger"])

            # 2) Stale views/pre_open_forecast.json (wrong date) is NOT silently fed into morning AI judgment
            stale_fc = dict(sample_fc, target_trade_date="2020-01-02")
            fc_path.write_text(json.dumps(stale_fc, ensure_ascii=False), encoding="utf-8")
            ctx_stale, stats_stale, _, _ = build_judgment_context(
                store=store,
                date_str=target_date,
                window="morning",
            )
            self.assertIsNone(ctx_stale["pre_open_forecast"])
            self.assertEqual(stats_stale["pre_open_forecast_ready"], 0)


if __name__ == "__main__":
    unittest.main()
