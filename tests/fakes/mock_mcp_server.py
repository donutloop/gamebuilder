#!/usr/bin/env python3
"""Mock MCP server standing in for the Blender / Unity MCP bridges.

Neither Blender nor the Unity Editor is installed on this node, so the MCP wiring is
verified against this fixture instead: it speaks newline-delimited JSON-RPC 2.0,
performs the real `initialize` / `tools/list` / `tools/call` handshake, and can be
made to misbehave (hang, error, exit) so the client's failure paths are exercised too.

Usage:
    python3 mock_mcp_server.py [--domain unity] [--fail-call] [--hang] [--die]
"""

from __future__ import annotations

import argparse
import json
import sys
import time

TOOLS = {
    "unity": [
        {"name": "recompile_scripts",
         "description": "Force a script recompile in the open Editor and return compiler diagnostics",
         "inputSchema": {"type": "object", "properties": {}, "required": []}},
        {"name": "run_tests",
         "description": "Run EditMode or PlayMode tests in the live Editor",
         "inputSchema": {"type": "object", "properties": {
             "mode": {"type": "string", "enum": ["EditMode", "PlayMode"]},
             "filter": {"type": "string"}}, "required": ["mode"]}},
        {"name": "read_console",
         "description": "Read recent Editor console lines",
         "inputSchema": {"type": "object", "properties": {
             "count": {"type": "integer"}}, "required": []}},
        {"name": "create_script",
         "description": "Write a C# file into the live project",
         "inputSchema": {"type": "object", "properties": {
             "path": {"type": "string"}, "contents": {"type": "string"}},
             "required": ["path", "contents"]}},
    ],
    "blender": [
        {"name": "get_scene_info",
         "description": "Return the live scene graph",
         "inputSchema": {"type": "object", "properties": {}, "required": []}},
        {"name": "get_object_info",
         "description": "Describe one object",
         "inputSchema": {"type": "object", "properties": {
             "name": {"type": "string"}}, "required": ["name"]}},
        {"name": "execute_blender_code",
         "description": "Execute arbitrary Python inside the running Blender",
         "inputSchema": {"type": "object", "properties": {
             "code": {"type": "string"}}, "required": ["code"]}},
    ],
}


def result(tool: str, args: dict) -> dict:
    if tool == "recompile_scripts":
        return {"content": [{"type": "text",
                             "text": "Compilation succeeded - 0 error(s), 0 warning(s)"}],
                "structuredContent": {"errors": 0, "warnings": 0}, "isError": False}
    if tool == "run_tests":
        mode = args.get("mode", "EditMode")
        return {"content": [{"type": "text",
                             "text": f"Passed!  - Failed: 0, Passed: 7, Skipped: 0 [mock {mode}]"}],
                "structuredContent": {"passed": 7, "failed": 0}, "isError": False}
    if tool == "read_console":
        return {"content": [{"type": "text", "text": "[mock] Info: Awake () on PlayerController"}],
                "isError": False}
    if tool == "create_script":
        return {"content": [{"type": "text", "text": f"wrote {args.get('path')}"}], "isError": False}
    if tool == "get_scene_info":
        return {"content": [{"type": "text",
                             "text": json.dumps({"name": "Scene", "objects": ["Cube", "Light", "Camera"]})}],
                "isError": False}
    if tool == "get_object_info":
        return {"content": [{"type": "text",
                             "text": json.dumps({"name": args.get("name"), "verts": 8, "tris": 12})}],
                "isError": False}
    if tool == "execute_blender_code":
        return {"content": [{"type": "text", "text": "executed"}], "isError": False}
    return {"content": [{"type": "text", "text": f"unknown tool {tool}"}], "isError": True}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--domain", default="blender", choices=["blender", "unity"])
    ap.add_argument("--fail-init", action="store_true")
    ap.add_argument("--fail-call", action="store_true")
    ap.add_argument("--hang", action="store_true")
    ap.add_argument("--die", action="store_true")
    ap.add_argument("--junk", action="store_true", help="emit non-JSON noise first")
    a = ap.parse_args()

    def send(msg: dict) -> None:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()

    if a.junk:
        sys.stdout.write("Blender MCP bridge starting, listening on port 9876\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            if a.fail_init:
                send({"jsonrpc": "2.0", "id": mid,
                      "error": {"code": -32603, "message": "addon not enabled"}})
                continue
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": "2025-06-18",
                "serverInfo": {"name": f"mock-{a.domain}-mcp", "version": "0.0.1"},
                "capabilities": {"tools": {"listChanged": False}},
                "instructions": f"mock {a.domain} bridge"}})
            continue
        if method == "notifications/initialized":
            if a.die:
                sys.exit(3)
            continue
        if method == "ping":
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
            continue
        if method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS[a.domain]}})
            continue
        if method == "tools/call":
            if a.hang:
                time.sleep(600)
            if a.fail_call:
                send({"jsonrpc": "2.0", "id": mid,
                      "error": {"code": -32603, "message": "no live Editor session"}})
                continue
            p = msg.get("params") or {}
            r = result(p.get("name", ""), p.get("arguments") or {})
            r["jsonrpc"], r["id"] = "2.0", mid
            # strip keys we stuffed in for readability
            payload = {"jsonrpc": "2.0", "id": mid,
                       "result": {k: v for k, v in r.items() if k not in ("jsonrpc", "id")}}
            send(payload)
            continue
        if mid is not None:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32601, "message": f"method not found: {method}"}})
    return 0


if __name__ == "__main__":
    sys.exit(main())
