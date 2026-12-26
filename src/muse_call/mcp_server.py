#!/usr/bin/env python3
"""Minimal zero-dependency MCP stdio server for muse-call.

Connects Claude Code, Cursor, OpenCode, or any MCP-compatible AI agent to
private two-way phone calling using line-delimited JSON-RPC 2.0 over stdio.

Environment variables:
  MUSE_CALL_URL   Base URL of your muse-call instance (default: http://127.0.0.1:8765)
  MUSE_CALL_TOKEN Bearer token matching API_BEARER_TOKEN in .env
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

import httpx

PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "call_owner",
        "description": "Ring the owner's phone natively, speak a message, and return their spoken reply transcript.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "Plain spoken update (no emojis/markdown)."},
                "urgency": {"type": "string", "enum": ["urgent", "normal"], "default": "urgent"},
                "conversation_id": {"type": "string", "default": ""},
                "idempotency_key": {"type": "string", "default": ""},
            },
            "required": ["message"],
        },
    },
    {
        "name": "get_pending_instructions",
        "description": "Fetch unexecuted inbound voice instructions spoken by the owner.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
        },
    },
    {
        "name": "ack_instruction",
        "description": "Mark an inbound spoken instruction as executed so it is never run twice.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "call_id": {"type": "string"},
                "acked_by": {"type": "string", "default": "mcp-agent"},
            },
            "required": ["call_id"],
        },
    },
    {
        "name": "update_voice_context",
        "description": "Push a compact context digest used by the 'brief me' inbound shortcut and edge voice loop.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "tasks": {"type": "array", "items": {"type": "string"}, "default": []},
                "persona": {"type": "string", "default": ""},
            },
            "required": ["summary"],
        },
    },
    {
        "name": "get_health",
        "description": "Check muse-call SIP registration, 24h stats, and kill-switch status.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _api_request(method: str, path: str, *, payload: dict[str, Any] | None = None, params: dict[str, Any] | None = None) -> dict[str, Any]:
    base_url = os.environ.get("MUSE_CALL_URL", "http://127.0.0.1:8765").rstrip("/")
    token = os.environ.get("MUSE_CALL_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(timeout=120.0) as client:
        resp = client.request(method, f"{base_url}{path}", headers=headers, json=payload, params=params)
        resp.raise_for_status()
        return resp.json()


def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "call_owner":
        return _api_request(
            "POST",
            "/call",
            payload={
                "message": str(args["message"]),
                "urgency": str(args.get("urgency", "urgent")),
                "conversation_id": str(args.get("conversation_id", "")),
                "idempotency_key": str(args.get("idempotency_key", "")),
            },
        )
    if name == "get_pending_instructions":
        return _api_request(
            "GET",
            "/calls",
            params={
                "direction": "inbound",
                "with_transcript": "true",
                "pending": "true",
                "limit": int(args.get("limit", 10)),
            },
        )
    if name == "ack_instruction":
        call_id = str(args["call_id"]).strip()
        return _api_request(
            "POST",
            f"/calls/{call_id}/ack",
            payload={"acked_by": str(args.get("acked_by", "mcp-agent"))},
        )
    if name == "update_voice_context":
        return _api_request(
            "POST",
            "/context",
            payload={
                "summary": str(args["summary"]),
                "tasks": list(args.get("tasks") or []),
                "persona": str(args.get("persona", "")),
            },
        )
    if name == "get_health":
        return _api_request("GET", "/health")
    raise ValueError(f"Unknown tool: {name!r}")


def handle_rpc_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method", "")
    req_id = msg.get("id")
    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "muse-call", "version": "1.3.0"},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params") or {}
        tool_name = str(params.get("name", ""))
        tool_args = dict(params.get("arguments") or {})
        try:
            data = call_tool(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                    "isError": False,
                },
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                },
            }
    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            continue
        response = handle_rpc_message(msg)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
