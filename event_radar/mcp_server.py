"""Ultra-thin zero-dependency JSON-RPC 2.0 STDIO MCP server for event-radar."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, BinaryIO

from event_radar import __version__
from event_radar.cli import run_collect_pipeline
from event_radar.digest import render_daily_digest
from event_radar.scoring import format_replay_markdown, run_score_replay
from event_radar.storage import JsonlArchiveStore

PROTOCOL_VERSION = "2024-11-05"

TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "list_events",
        "description": "Query archived L0+L1 events by date range, sector/target, event_type, or a_share_link_level.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date_from": {"type": "string", "description": "Start date YYYY-MM-DD (UTC+8)"},
                "date_to": {"type": "string", "description": "End date YYYY-MM-DD (UTC+8)"},
                "sector": {"type": "string", "description": "Filter by linked target / sector name"},
                "event_type": {"type": "string", "description": "Filter by L1 event_type enum"},
                "a_share_link_level": {"type": "string", "description": "direct_company | core_supply_chain | theme_only"},
                "exclude_noise": {"type": "boolean", "default": True},
                "limit": {"type": "integer", "default": 30},
            },
        },
    },
    {
        "name": "render_digest",
        "description": "Render a human-readable Markdown daily/morning/evening digest from archived JSONL.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Target date YYYY-MM-DD (UTC+8, defaults to today)"},
                "window": {"type": "string", "enum": ["full", "morning", "evening"], "default": "full"},
            },
        },
    },
    {
        "name": "score_replay",
        "description": "Zero-LLM deterministic rule replay over L1+L2 archives using an external scoring TOML file.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rules_path": {"type": "string", "description": "Optional path to rules/scoring_*.toml"},
                "group_by": {
                    "type": "string",
                    "enum": [
                        "event_type",
                        "a_share_link_level",
                        "sector",
                        "origin_market",
                        "score_bucket",
                        "fact_polarity",
                        "confirmation_level",
                        "impact_scope",
                    ],
                    "default": "event_type",
                },
                "sector": {"type": "string", "description": "Optional sector filter (e.g. 半导体)"},
                "model_version": {"type": "string", "description": "Optional L1 model_version filter"},
                "format": {"type": "string", "enum": ["md", "json"], "default": "md"},
            },
        },
    },
    {
        "name": "collect_now",
        "description": "Run one collection cycle (fetch -> L0 append -> L1 freeze -> optional dry-run notify).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run": {"type": "boolean", "default": True},
                "offline_fixture": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "impact_report",
        "description": (
            "Zero-LLM investment impact report: 31-sector sentiment vs live ETF returns, "
            "supply-chain shock radar, and strict L0.captured_at PIT empirical verification."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Target date YYYY-MM-DD (UTC+8, defaults to latest)"},
                "window": {
                    "type": "string",
                    "enum": ["rolling", "pre_open", "session_day", "post_close", "full", "morning", "evening"],
                    "default": "rolling",
                },
            },
        },
    },
]


class EventRadarMcpServer:
    """Stateless JSON-RPC 2.0 handler exposing event-radar CLI capabilities as MCP tools."""

    def __init__(self, data_dir: Path, state_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.state_dir = Path(state_dir)

    def handle_request(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = message.get("method")
        req_id = message.get("id")
        params = message.get("params") or {}

        # Notifications have no id and expect no response
        if req_id is None:
            return None

        try:
            if method == "initialize":
                return _ok(
                    req_id,
                    {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "event-radar", "version": __version__},
                    },
                )
            if method == "ping":
                return _ok(req_id, {})
            if method == "tools/list":
                return _ok(req_id, {"tools": TOOLS_SCHEMA})
            if method == "tools/call":
                tool_name = str(params.get("name", ""))
                arguments = params.get("arguments") or {}
                text_output = self._call_tool(tool_name, arguments)
                return _ok(
                    req_id,
                    {"content": [{"type": "text", "text": text_output}], "isError": False},
                )
            return _error(req_id, -32601, f"Method not found: {method}")
        except Exception as exc:  # noqa: BLE001
            return _error(req_id, -32000, f"{type(exc).__name__}: {exc}")

    def _call_tool(self, name: str, args: dict[str, Any]) -> str:
        if name == "list_events":
            store = JsonlArchiveStore(data_dir=self.data_dir)
            date_from = args.get("date_from")
            date_to = args.get("date_to")
            sector = args.get("sector")
            event_type = args.get("event_type")
            link_level = args.get("a_share_link_level")
            exclude_noise = bool(args.get("exclude_noise", True))
            limit = int(args.get("limit", 30))

            l1_by_id = {
                f.event_id: f for f in store.iter_l1(date_from=date_from, date_to=date_to)
            }
            results: list[dict[str, Any]] = []
            for ev in store.iter_l0(date_from=date_from, date_to=date_to):
                fact = l1_by_id.get(ev.event_id)
                if exclude_noise and fact is not None and fact.is_noise:
                    continue
                if event_type and (fact is None or fact.event_type != event_type):
                    continue
                if link_level and (fact is None or fact.a_share_link_level != link_level):
                    continue
                if sector and (
                    fact is None
                    or (sector not in fact.sectors and sector not in fact.linked_targets)
                ):
                    continue
                results.append(
                    {
                        "l0": ev.to_dict(),
                        "l1": fact.to_dict() if fact else None,
                    }
                )
                if len(results) >= limit:
                    break
            return json.dumps({"count": len(results), "events": results}, ensure_ascii=False, indent=2)

        if name == "render_digest":
            store = JsonlArchiveStore(data_dir=self.data_dir)
            md, _stats = render_daily_digest(
                store=store,
                date_str=args.get("date"),
                window=str(args.get("window", "full")),
            )
            return md

        if name == "score_replay":
            store = JsonlArchiveStore(data_dir=self.data_dir)
            rules_path = Path(args["rules_path"]) if args.get("rules_path") else None
            report = run_score_replay(
                store=store,
                rules_path=rules_path,
                group_by=str(args.get("group_by", "event_type")),
                sector_filter=args.get("sector"),
                model_version_filter=args.get("model_version"),
            )
            if args.get("format") == "json":
                return json.dumps(report, ensure_ascii=False, indent=2)
            return format_replay_markdown(report)

        if name == "collect_now":
            summary = run_collect_pipeline(
                data_dir=self.data_dir,
                state_dir=self.state_dir,
                dry_run=bool(args.get("dry_run", True)),
                offline_fixture=bool(args.get("offline_fixture", False)),
            )
            return json.dumps(summary, ensure_ascii=False, indent=2)

        if name == "impact_report":
            from event_radar.impact import build_market_impact_report
            from event_radar.models import now_utc8_iso
            from event_radar.sentiment import compute_market_sentiment

            store = JsonlArchiveStore(data_dir=self.data_dir)
            dates = store.list_dates("l0")
            target_date = args.get("date") or (dates[-1] if dates else now_utc8_iso()[:10])
            l0_events = list(store.iter_l0())
            l1_facts = {f.event_id: f for f in store.iter_l1()}
            pairs = [(ev, l1_facts.get(ev.event_id)) for ev in l0_events]
            snap = compute_market_sentiment(
                pairs=pairs,
                date_str=str(target_date),
                window=str(args.get("window", "rolling")),
            )
            report = build_market_impact_report(
                store=store,
                snapshot=snap,
                l0_events=l0_events,
                l1_facts=l1_facts,
            )
            return json.dumps(report, ensure_ascii=False, indent=2)

        raise ValueError(f"Unknown MCP tool: {name!r}")


def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _read_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, str]:
    """Read either newline-delimited JSON or Content-Length framed JSON-RPC message."""
    first_line = stream.readline()
    if not first_line:
        return None, "line"

    stripped = first_line.strip()
    if not stripped:
        return _read_message(stream)

    if stripped.lower().startswith(b"content-length:"):
        length = int(stripped.split(b":", 1)[1].strip())
        # Consume headers until empty line
        while True:
            hdr = stream.readline()
            if not hdr or hdr in (b"\r\n", b"\n"):
                break
        body = stream.read(length)
        return json.loads(body.decode("utf-8")), "framed"

    return json.loads(stripped.decode("utf-8")), "line"


def _write_message(stream: BinaryIO, payload: dict[str, Any], framing: str) -> None:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "framed":
        header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
        stream.write(header + raw)
    else:
        stream.write(raw + b"\n")
    stream.flush()


def run_mcp_stdio(
    data_dir: Path,
    state_dir: Path,
    in_stream: BinaryIO | None = None,
    out_stream: BinaryIO | None = None,
) -> None:
    """Serve MCP JSON-RPC 2.0 loop over STDIO."""
    server = EventRadarMcpServer(data_dir=data_dir, state_dir=state_dir)
    stdin_bin = in_stream or sys.stdin.buffer
    stdout_bin = out_stream or sys.stdout.buffer

    while True:
        msg, framing = _read_message(stdin_bin)
        if msg is None:
            break
        response = server.handle_request(msg)
        if response is not None:
            _write_message(stdout_bin, response, framing=framing)


def main() -> int:
    import argparse
    import os

    parser = argparse.ArgumentParser(prog="event-radar-mcp")
    parser.add_argument("--data-dir", default=os.environ.get("EVENT_RADAR_DATA_DIR", "./_data_repo"))
    parser.add_argument("--state-dir", default=os.environ.get("EVENT_RADAR_STATE_DIR", "./.cache/event-radar-state"))
    args = parser.parse_args()
    run_mcp_stdio(data_dir=Path(args.data_dir), state_dir=Path(args.state_dir))
    return 0
