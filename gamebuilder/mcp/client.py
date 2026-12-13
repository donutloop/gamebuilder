"""MCP client — stdlib only (no `mcp` package on this host).

Why a second lane exists
------------------------
Some MCP servers are *addons inside a running app* (the Godot Editor's bridge, say):
they need the app's event loop — which `-b` / `-batchmode` do not give you. So
`gamebuilder` keeps two lanes and uses each for what it is good at:

  lane A — **batch CLI** (`godot_cli`, `sculta_cli`)
      `forma eval --strict --out x.glb script.forma`, `godot --headless --script …`
      The autonomous, unattended path. Needs nothing running, survives crashes, and is
      the only lane that may run unattended on this box.

  lane B — **live MCP session** (this module)
      Attach to an Editor the operator already started (typically under
      `xvfb-run`, still no desktop) for scene-graph surgery, asset import, live
      test runs — things that are absurd to express as a CLI flag.

(The asset lane's engine, sculta, has no running-app mode to query — its MCP server
is a separate process this repo does not wire — so lane B serves the engine only.)

Lane A is the default and the fallback: if an MCP server is absent, dead, or slow the
agent gets a structured `[mcp-unavailable]` and falls back to lane A instead of
stalling. Treating a DCC app as a network service you may lose mid-task is the whole
point of keeping both.

Transport notes
---------------
stdio transport is newline-delimited JSON-RPC 2.0 (one message per line, no
Content-Length framing). Streamable HTTP is POST to the endpoint, accepting either
`application/json` or an SSE stream that terminates with the response.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("gamebuilder.mcp")

PROTOCOL_VERSION = "2025-06-18"
_NAME_SAFE = re.compile(r"[^A-Za-z0-9_]")

MCP_FILE_USER = Path.home() / ".config" / "gamebuilder" / "mcp.json"
MCP_FILE_PROJECT = ".gamebuilder/mcp.json"


class MCPError(Exception):
    def __init__(self, message: str, code: int | None = None, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data


def safe_tool_name(server: str, tool: str) -> str:
    """Mirror pi's convention so power users see familiar names: mcp__<server>__<tool>."""
    s = _NAME_SAFE.sub("_", server)
    t = _NAME_SAFE.sub("_", tool)
    return f"mcp__{s}__{t}"


def _expand(value: Any) -> Any:
    """Expand ${VAR} and a leading ~/ ; `!cmd` expands only when it is the whole value."""
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v) for v in value]
    if not isinstance(value, str):
        return value
    if value.startswith("!"):
        try:
            r = subprocess.run(value[1:], shell=True, capture_output=True, text=True, timeout=15)
            return r.stdout.strip()
        except Exception:
            return ""
    out = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", lambda m: os.environ.get(m.group(1), ""), value)
    if out.startswith("~/"):
        out = str(Path.home() / out[2:])
    return out


# --------------------------------------------------------------------------- #
@dataclass
class MCPServerSpec:
    name: str
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    timeout_s: float = 60.0
    enabled: bool = True
    description: str = ""
    # Which lane this server belongs to; drives safety tier + fallback messaging.
    domain: str = "generic"          # godot | sculta | generic
    autostart: bool = True
    source: str = ""

    @property
    def transport(self) -> str:
        if self.command:
            return "stdio"
        if self.url:
            return "http"
        return "invalid"


@dataclass
class MCPTool:
    server: str
    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)

    @property
    def agent_name(self) -> str:
        return safe_tool_name(self.server, self.name)


# --------------------------------------------------------------------------- #
class _MCPServerBase:
    """Shared handshake/tool bookkeeping."""

    def __init__(self, spec: MCPServerSpec):
        self.spec = spec
        self.tools: list[MCPTool] = []
        self.server_info: dict[str, Any] = {}
        self.instructions: str = ""
        self.connected = False
        self.last_error: str = ""
        self.started_at: float = 0.0

    def _tool_from_raw(self, raw: dict[str, Any]) -> MCPTool | None:
        name = raw.get("name") or raw.get("id")
        if not name:
            return None
        return MCPTool(server=self.spec.name, name=str(name),
                       description=str(raw.get("description") or ""),
                       input_schema=raw.get("inputSchema") or raw.get("input_schema")
                       or {"type": "object", "properties": {}})

    def reset(self) -> None:
        self.tools = []
        self.connected = False


class StdioMCPClient(_MCPServerBase):
    """Newline-delimited JSON-RPC 2.0 over a child process's stdin/stdout.

    The child is spawned in its own session so a wedged MCP server can be killed in
    one shot and can never outlive the shell that asked for it.
    """

    def __init__(self, spec: MCPServerSpec):
        super().__init__(spec)
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._pending: dict[int, dict[str, Any]] = {}
        self._cv = threading.Condition()
        self._next_id = 1
        self._reader: threading.Thread | None = None
        self._buf: list[str] = []          # stderr tail, for diagnostics

    # ------------------------------------------------------------ lifecycle
    def start(self) -> bool:
        if not self.spec.command:
            self.last_error = "stdio server without command"
            return False
        cmd = [_expand(self.spec.command), *[_expand(a) for a in self.spec.args]]
        env = dict(os.environ)
        env.update({k: str(_expand(v)) for k, v in self.spec.env.items()})
        # Headless mandate: an MCP-attached app must own its display (Xvfb), never
        # borrow the operator's.
        env.pop("DISPLAY", None)
        try:
            self._proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=str(_expand(self.spec.cwd)) if self.spec.cwd else None,
                env=env, bufsize=0, start_new_session=True, close_fds=True)
        except (FileNotFoundError, OSError) as exc:
            self.last_error = f"spawn failed: {exc}"
            return False

        self._reader = threading.Thread(target=self._read_loop, daemon=True,
                                        name=f"mcp-{self.spec.name}")
        self._reader.start()
        threading.Thread(target=self._drain_stderr, daemon=True,
                         name=f"mcp-{self.spec.name}-err").start()

        try:
            res = self._request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "clientInfo": {"name": "gamebuilder", "version": "0.1.0"},
            }, timeout=min(self.spec.timeout_s, 30.0))
            self.server_info = res.get("serverInfo") or {}
            self.instructions = str(res.get("instructions") or "")
            self._notify("notifications/initialized", {})
            self.connected = True
            self.started_at = time.time()
            self.list_tools()
            return True
        except MCPError as exc:
            self.last_error = f"initialize failed: {exc}"
            self.stop()
            return False

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if not proc:
            self.connected = False
            return
        try:
            os.killpg(os.getpgid(proc.pid), 15)   # SIGTERM the whole group
            proc.wait(timeout=5)
        except Exception:
            try:
                os.killpg(os.getpgid(proc.pid), 9)
            except Exception:
                pass
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except Exception:
                pass
        try:
            proc.wait(timeout=2)
        except Exception:
            pass
        self.connected = False
        self.reset()

    def alive(self) -> bool:
        return bool(self._proc and self._proc.poll() is None and self.connected)

    def stderr_tail(self, n: int = 20) -> str:
        return "\n".join(self._buf[-n:])

    # ------------------------------------------------------------- transport
    def _read_loop(self) -> None:
        proc = self._proc
        if not proc or not proc.stdout:
            return
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue                      # tolerate chatty servers
            with self._cv:
                if "id" in msg and msg["id"] in self._pending:
                    self._pending[msg["id"]] = msg
                    self._cv.notify_all()
                    continue
            # notification (tools/list_changed etc.) — logged, not fatal
            if msg.get("method") == "notifications/message":
                log.debug("mcp[%s] log: %s", self.spec.name, msg.get("params"))

    def _drain_stderr(self) -> None:
        proc = self._proc
        if not proc or not proc.stderr:
            return
        for raw in iter(proc.stderr.readline, b""):
            self._buf.append(raw.decode("utf-8", "replace").rstrip())
            del self._buf[:-200]

    def _send(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if not proc or not proc.stdin:
            raise MCPError("server not running")
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        with self._lock:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                self.connected = False
                raise MCPError(f"server pipe closed: {exc}") from exc

    def _request(self, method: str, params: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        with self._cv:
            mid = self._next_id
            self._next_id += 1
            self._pending[mid] = {}
        self._send({"jsonrpc": "2.0", "id": mid, "method": method, "params": params})
        deadline = time.time() + (timeout or self.spec.timeout_s)
        with self._cv:
            while True:
                got = self._pending.get(mid)
                if got:
                    self._pending.pop(mid, None)
                    break
                left = deadline - time.time()
                if left <= 0:
                    self._pending.pop(mid, None)
                    raise MCPError(f"timeout after {timeout or self.spec.timeout_s:.0f}s: {method}")
                self._cv.wait(min(left, 1.0))
        if "error" in got:
            err = got["error"] or {}
            raise MCPError(str(err.get("message") or "mcp error"),
                           err.get("code"), err.get("data"))
        return got.get("result") or {}

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    # -------------------------------------------------------------- surface
    def list_tools(self) -> list[MCPTool]:
        try:
            res = self._request("tools/list", {}, timeout=min(self.spec.timeout_s, 30.0))
        except MCPError as exc:
            self.last_error = f"tools/list: {exc}"
            return self.tools
        tools = []
        for raw in res.get("tools") or []:
            t = self._tool_from_raw(raw)
            if t:
                tools.append(t)
        self.tools = tools
        return tools

    def call_tool(self, name: str, arguments: dict[str, Any],
                  timeout: float | None = None) -> dict[str, Any]:
        res = self._request("tools/call", {"name": name, "arguments": arguments},
                            timeout=timeout or self.spec.timeout_s)
        texts: list[str] = []
        for part in res.get("content") or []:
            if part.get("type") == "text":
                texts.append(str(part.get("text") or ""))
            elif part.get("type") == "image":
                texts.append(f"[image {part.get('mimeType','?')} {len(part.get('data') or '')}b64]")
            elif part.get("type") == "resource":
                texts.append(json.dumps(part.get("resource") or {})[:2000])
        structured = res.get("structuredContent")
        if structured is not None:
            texts.append(json.dumps(structured)[:4000])
        return {"ok": not res.get("isError"), "text": "\n".join(texts),
                "is_error": bool(res.get("isError")), "raw": res}


class HttpMCPClient(_MCPServerBase):
    """Streamable-HTTP transport: POST JSON, parse json or SSE-wrapped response."""

    def __init__(self, spec: MCPServerSpec):
        super().__init__(spec)
        self._session_id = ""

    def _post(self, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        assert self.spec.url
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
            **{k: str(_expand(v)) for k, v in self.spec.headers.items()},
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        req = urllib.request.Request(
            self.spec.url, data=json.dumps(payload).encode("utf-8"),
            headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                if sid:
                    self._session_id = sid
                body = resp.read().decode("utf-8", "replace")
                ctype = (resp.headers.get("Content-Type") or "").lower()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:400]
            except Exception:
                pass
            raise MCPError(f"HTTP {exc.code}: {detail or exc.reason}", exc.code) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise MCPError(f"unreachable: {exc}") from exc

        if "text/event-stream" in ctype:
            for line in body.splitlines():
                line = line.strip()
                if line.startswith("data:"):
                    chunk = line[5:].strip()
                    if not chunk:
                        continue
                    try:
                        msg = json.loads(chunk)
                    except json.JSONDecodeError:
                        continue
                    if "result" in msg or "error" in msg:
                        return msg
            raise MCPError("SSE stream ended without a response")
        if not body.strip():
            return {}
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise MCPError(f"bad JSON from server: {exc}") from exc

    def start(self) -> bool:
        try:
            res = self._post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                              "params": {"protocolVersion": PROTOCOL_VERSION,
                                         "capabilities": {"tools": {}},
                                         "clientInfo": {"name": "gamebuilder",
                                                        "version": "0.1.0"}}},
                             timeout=min(self.spec.timeout_s, 20.0))
        except MCPError as exc:
            self.last_error = str(exc)
            return False
        if "error" in res:
            self.last_error = str((res.get("error") or {}).get("message"))
            return False
        self.server_info = (res.get("result") or {}).get("serverInfo") or {}
        self.instructions = str((res.get("result") or {}).get("instructions") or "")
        try:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
                       timeout=10.0)
        except MCPError:
            pass
        self.connected = True
        self.started_at = time.time()
        self.list_tools()
        return True

    def stop(self) -> None:
        self.connected = False
        self._session_id = ""
        self.reset()

    def alive(self) -> bool:
        return self.connected

    def stderr_tail(self, n: int = 20) -> str:
        return self.last_error

    def _rpc(self, method: str, params: dict[str, Any],
             timeout: float | None = None) -> dict[str, Any]:
        msg = self._post({"jsonrpc": "2.0", "id": int(time.time() * 1000) % 10**9,
                          "method": method, "params": params},
                         timeout=timeout or self.spec.timeout_s)
        if "error" in msg:
            err = msg["error"] or {}
            raise MCPError(str(err.get("message") or "mcp error"), err.get("code"))
        return msg.get("result") or {}

    def list_tools(self) -> list[MCPTool]:
        try:
            res = self._rpc("tools/list", {}, timeout=min(self.spec.timeout_s, 20.0))
        except MCPError as exc:
            self.last_error = f"tools/list: {exc}"
            return self.tools
        out = []
        for raw in res.get("tools") or []:
            t = self._tool_from_raw(raw)
            if t:
                out.append(t)
        self.tools = out
        return out

    def call_tool(self, name: str, arguments: dict[str, Any],
                  timeout: float | None = None) -> dict[str, Any]:
        res = self._rpc("tools/call", {"name": name, "arguments": arguments}, timeout)
        texts = [str(p.get("text") or "") for p in (res.get("content") or [])
                 if p.get("type") == "text"]
        return {"ok": not res.get("isError"), "text": "\n".join(texts),
                "is_error": bool(res.get("isError")), "raw": res}


# --------------------------------------------------------------------------- #
def load_server_specs(workspace: Path, trusted: bool = False) -> list[MCPServerSpec]:
    """Read `mcpServers` from user config and (when trusted) the project file.

    A project-supplied MCP command is arbitrary code execution on a box that is also
    serving an LLM, so the project file is ignored unless trust was granted.
    """
    specs: dict[str, MCPServerSpec] = {}

    for path, trust_required in ((MCP_FILE_USER, False),
                                 (Path(workspace) / MCP_FILE_PROJECT, True)):
        if trust_required and not trusted:
            continue
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8") or "{}")
        except Exception as exc:
            log.warning("ignoring %s: %s", path, exc)
            continue
        servers = data.get("mcpServers") or data.get("servers") or {}
        for name, raw in servers.items():
            if not isinstance(raw, dict):
                continue
            if not re.fullmatch(r"[A-Za-z0-9_-]+", str(name)):
                log.warning("skipping invalid server name %r in %s", name, path)
                continue
            specs[str(name)] = MCPServerSpec(
                name=str(name),
                command=raw.get("command"),
                args=list(raw.get("args") or []),
                env=dict(raw.get("env") or {}),
                cwd=raw.get("cwd"),
                url=raw.get("url"),
                headers=dict(raw.get("headers") or {}),
                timeout_s=float(raw.get("timeout", 60.0)),
                enabled=bool(raw.get("enabled", True)),
                description=str(raw.get("description") or ""),
                domain=str(raw.get("domain") or (
                    "godot" if "godot" in str(name).lower() else
                    "sculta" if "sculta" in str(name).lower() else "generic")),
                autostart=bool(raw.get("autostart", True)),
                source=str(path))
    return list(specs.values())


class MCPManager:
    """Owns connections; presents them to the agent as ordinary (heavy) tools."""

    def __init__(self, specs: list[MCPServerSpec] | None = None):
        self.specs = specs or []
        self.clients: dict[str, _MCPServerBase] = {}
        self._lock = threading.Lock()

    def connect_all(self, only: str | None = None) -> dict[str, str]:
        report: dict[str, str] = {}
        for spec in self.specs:
            if only and spec.name != only:
                continue
            if not spec.enabled or not spec.autostart:
                report[spec.name] = "disabled"
                continue
            report[spec.name] = "ok" if self.connect(spec.name) else (
                self.clients.get(spec.name).last_error if spec.name in self.clients else "failed")
        return report

    def connect(self, name: str) -> bool:
        spec = next((s for s in self.specs if s.name == name), None)
        if spec is None:
            return False
        with self._lock:
            old = self.clients.pop(name, None)
            if old:
                try:
                    old.stop()
                except Exception:
                    pass
            client = (StdioMCPClient(spec) if spec.transport == "stdio"
                      else HttpMCPClient(spec) if spec.transport == "http" else None)
            if client is None:
                return False
            ok = client.start()
            if ok:
                self.clients[name] = client
            else:
                self.clients[name] = client      # keep for diagnostics/last_error
                client.stop()
            return ok

    def shutdown(self) -> None:
        with self._lock:
            for c in self.clients.values():
                try:
                    c.stop()
                except Exception:
                    pass
            self.clients.clear()

    def all_tools(self) -> list[tuple[MCPTool, _MCPServerBase]]:
        out: list[tuple[MCPTool, _MCPServerBase]] = []
        for name, client in list(self.clients.items()):
            if not client.alive():
                continue
            for tool in client.tools:
                out.append((tool, client))
        return out

    def call(self, server: str, tool: str, arguments: dict[str, Any],
             timeout: float | None = None) -> dict[str, Any]:
        client = self.clients.get(server)
        if client is None:
            raise MCPError(f"server '{server}' is not configured")
        if not client.alive():
            raise MCPError(f"server '{server}' is not running — falling back to the "
                           f"batch CLI lane is recommended")
        return client.call_tool(tool, arguments, timeout=timeout)

    def status(self) -> list[dict[str, Any]]:
        rows = []
        for spec in self.specs:
            client = self.clients.get(spec.name)
            rows.append({
                "name": spec.name, "domain": spec.domain, "transport": spec.transport,
                "enabled": spec.enabled, "connected": bool(client and client.alive()),
                "tools": len(client.tools) if client else 0,
                "error": (client.last_error if client else "") or "",
                "description": spec.description, "source": spec.source,
            })
        return rows
