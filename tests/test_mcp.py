"""MCP client verification — handshake, tool surfacing, and the failure paths."""

from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.net_stub import serve_forever_in_thread                    # noqa: E402

from gamebuilder.mcp import (  # noqa: E402
    MCPError, MCPManager, MCPServerSpec, load_server_specs, safe_tool_name,
)
from gamebuilder.mcp.client import HttpMCPClient, StdioMCPClient  # noqa: E402

FAKE = str(ROOT / "tests" / "fakes" / "mock_mcp_server.py")


def spec(domain: str, *extra: str, timeout: float = 6.0) -> MCPServerSpec:
    return MCPServerSpec(name=domain, command=sys.executable,
                         args=[FAKE, "--domain", domain, *extra],
                         timeout_s=timeout, domain=domain)


class StdioTest(unittest.TestCase):
    def _start(self, domain: str, *extra: str, timeout: float = 6.0) -> StdioMCPClient:
        c = StdioMCPClient(spec(domain, *extra, timeout=timeout))
        self.addCleanup(c.stop)
        self.assertTrue(c.start(), c.last_error)
        return c

    def test_handshake_and_tools(self):
        c = self._start("editor")
        self.assertTrue(c.connected)
        self.assertEqual(c.server_info["name"], "mock-editor-mcp")
        self.assertEqual(c.instructions, "mock editor bridge")
        names = {t.name for t in c.tools}
        self.assertIn("run_tests", names)
        self.assertIn("reimport_scripts", names)
        # pi-style namespaced tool naming
        self.assertEqual(safe_tool_name("editor", "run_tests"), "mcp__editor__run_tests")

    def test_generic_domain_tools(self):
        c = self._start("generic")
        names = {t.name for t in c.tools}
        self.assertEqual({"echo", "status"} - names, set())
        r = c.call_tool("echo", {"text": "hi"})
        self.assertTrue(r["ok"])
        self.assertIn("echo: hi", r["text"])

    def test_tool_call_text_and_structured(self):
        c = self._start("editor")
        r = c.call_tool("run_tests", {"mode": "EditMode"})
        self.assertTrue(r["ok"])
        self.assertIn("Failed: 0, Passed: 7", r["text"])

    def test_error_is_error_flag(self):
        c = self._start("editor")
        r = c.call_tool("no_such_tool", {})
        self.assertFalse(r["ok"])
        self.assertTrue(r["is_error"])

    def test_tolerates_non_json_stdout_noise(self):
        # Real bridges print "listening on port …" chatter before the first JSON-RPC frame.
        c = self._start("generic", "--junk")
        self.assertTrue(c.tools, "junk line must not desync the reader")

    def test_initialize_failure_is_reported_not_hung(self):
        c = StdioMCPClient(spec("editor", "--fail-init", timeout=6.0))
        self.addCleanup(c.stop)
        self.assertFalse(c.start())
        self.assertIn("addon not enabled", c.last_error)

    def test_tool_call_rpc_error_raises(self):
        c = self._start("editor", "--fail-call")
        with self.assertRaises(MCPError) as cm:
            c.call_tool("run_tests", {"mode": "EditMode"})
        self.assertIn("no live Editor session", str(cm.exception))

    def test_hang_times_out(self):
        c = self._start("editor", "--hang", timeout=1.5)
        with self.assertRaises(MCPError) as cm:
            c.call_tool("run_tests", {"mode": "EditMode"})
        self.assertIn("timeout", str(cm.exception).lower())

    def test_dead_server_marks_unavailable(self):
        c = self._start("editor", "--die")
        # server exits right after initialized
        deadline = __import__("time").time() + 5
        while c.alive() and __import__("time").time() < deadline:
            __import__("time").sleep(0.05)
        self.assertFalse(c.alive())
        with self.assertRaises(MCPError):
            c.call_tool("run_tests", {"mode": "EditMode"})


class ManagerTest(unittest.TestCase):
    def test_manager_connects_and_dispatches(self):
        mgr = MCPManager([spec("editor"), spec("generic")])
        self.addCleanup(mgr.shutdown)
        report = mgr.connect_all()
        self.assertEqual(report.get("editor"), "ok", report)
        self.assertEqual(report.get("generic"), "ok", report)
        tools = mgr.all_tools()
        self.assertIn("mcp__editor__run_tests", [t.agent_name for t, _ in tools])
        out = mgr.call("editor", "reimport_scripts", {})
        self.assertIn("Compilation succeeded", out["text"])

    def test_unconfigured_server_raises(self):
        mgr = MCPManager([spec("editor")])
        self.addCleanup(mgr.shutdown)
        with self.assertRaises(MCPError):
            mgr.call("nope", "x", {})

    def test_status_rows(self):
        mgr = MCPManager([spec("generic")])
        self.addCleanup(mgr.shutdown)
        mgr.connect_all()
        rows = mgr.status()
        self.assertEqual(rows[0]["name"], "generic")
        self.assertTrue(rows[0]["connected"])
        self.assertGreater(rows[0]["tools"], 0)

    def test_disabled_server_is_skipped(self):
        s = spec("editor")
        s.enabled = False
        mgr = MCPManager([s])
        self.addCleanup(mgr.shutdown)
        self.assertEqual(mgr.connect_all().get("editor"), "disabled")
        self.assertEqual(mgr.all_tools(), [])


class _HTTPHandler(BaseHTTPRequestHandler):
    state: dict = {"fail": False}

    def log_message(self, *a):  # silence
        pass

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length", "0"))
        msg = json.loads(self.rfile.read(n) or b"{}")
        if self.state["fail"]:
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"license server unreachable")
            return
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            res = {"protocolVersion": "2025-06-18",
                   "serverInfo": {"name": "mock-editor-http", "version": "1"},
                   "capabilities": {"tools": {}}}
        elif method == "tools/list":
            res = {"tools": TOOLS_HTTP}
        elif method == "tools/call":
            res = {"content": [{"type": "text", "text": "sse: Passed!  - Failed: 0, Passed: 3"}],
                   "isError": False}
        else:
            res = {}
        body = json.dumps({"jsonrpc": "2.0", "id": mid, "result": res})
        sse = msg.get("params", {}).get("name") == "sse_only_tool"
        self.send_response(200)
        if sse:
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b"data: {not json}\n\n")
            self.wfile.write((("data: " + body) + "\n\n").encode())
        else:
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body.encode())


TOOLS_HTTP = [{"name": "sse_only_tool", "description": "responds over SSE",
               "inputSchema": {"type": "object", "properties": {}}},
              {"name": "json_tool", "description": "responds as json",
               "inputSchema": {"type": "object", "properties": {}}}]


class HttpTransportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), _HTTPHandler)
        cls.thread = serve_forever_in_thread(cls.srv, name="gb-stub-mcp")
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}/mcp"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def _client(self) -> HttpMCPClient:
        c = HttpMCPClient(MCPServerSpec(name="editor", url=self.url, timeout_s=8.0,
                                        domain="editor"))
        self.addCleanup(c.stop)
        self.assertTrue(c.start(), c.last_error)
        return c

    def test_json_transport(self):
        c = self._client()
        self.assertEqual(c.server_info["name"], "mock-editor-http")
        self.assertEqual(len(c.tools), 2)
        out = c.call_tool("json_tool", {})
        self.assertIn("Passed: 3", out["text"])

    def test_sse_transport(self):
        c = self._client()
        out = c.call_tool("sse_only_tool", {})
        self.assertIn("Passed: 3", out["text"], "SSE frames must be unwrapped")

    def test_unreachable_is_clean_error(self):
        c = HttpMCPClient(MCPServerSpec(name="editor", url="http://127.0.0.1:1/mcp",
                                        timeout_s=3.0, domain="editor"))
        self.assertFalse(c.start())
        self.assertIn("unreachable", c.last_error)

    def test_http_500_is_clean_error(self):
        _HTTPHandler.state["fail"] = True
        try:
            c = HttpMCPClient(MCPServerSpec(name="editor", url=self.url, timeout_s=5.0,
                                            domain="editor"))
            self.addCleanup(c.stop)
            self.assertFalse(c.start())
            self.assertIn("HTTP 500", c.last_error)
        finally:
            _HTTPHandler.state["fail"] = False


class SpecLoadingTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-mcp-"))
        (self.tmp / ".gamebuilder").mkdir(parents=True, exist_ok=True)

    def _write_project(self):
        (self.tmp / ".gamebuilder" / "mcp.json").write_text(json.dumps({
            "mcpServers": {
                "godot-editor": {"command": "godot-mcp", "args": ["--stdio"],
                          "env": {"GODOT_HOME": "${GODOT_HOME}"},
                          "description": "live editor bridge"},
                "bad name!": {"command": "x"},
            }}))

    def test_project_file_requires_trust(self):
        self._write_project()
        self.assertEqual(load_server_specs(self.tmp, trusted=False), [],
                         "project-supplied MCP command is code execution; needs trust")
        specs = load_server_specs(self.tmp, trusted=True)
        self.assertEqual([s.name for s in specs], ["godot-editor"])
        self.assertEqual(specs[0].domain, "godot", "domain inferred from name")
        self.assertEqual(specs[0].transport, "stdio")

    def test_invalid_names_skipped(self):
        self._write_project()
        names = [s.name for s in load_server_specs(self.tmp, trusted=True)]
        self.assertNotIn("bad name!", names)

    def test_url_selects_http_transport_and_the_name_selects_the_domain(self):
        (self.tmp / ".gamebuilder" / "mcp.json").write_text(json.dumps({
            "mcpServers": {"sculta-mcp": {"url": "http://127.0.0.1:9876/mcp",
                                          "headers": {"X-Api-Key": "${K}"}}}}))
        s = load_server_specs(self.tmp, trusted=True)[0]
        self.assertEqual(s.transport, "http")
        self.assertEqual(s.domain, "sculta", "domain inferred from the server's name")

    def test_env_expansion_at_call_time(self):
        from gamebuilder.mcp.client import _expand
        os.environ["GB_TEST_TOKEN"] = "s3cret"
        self.assertEqual(_expand("${GB_TEST_TOKEN}"), "s3cret")
        self.assertEqual(_expand("~/x"), str(Path.home() / "x"))
        self.assertEqual(_expand("${GB_NOPE_MISSING}"), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
