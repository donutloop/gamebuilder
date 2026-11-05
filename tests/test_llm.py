"""Streaming client verification.

Deterministic SSE fixtures stand in for vLLM so the reassembly logic is tested
offline and instantly; a separate live test (skipped when the endpoint is down)
proves the same code path works against the real `qwen3.8-flash-next`.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.config import LLMConfig  # noqa: E402
from gamebuilder.llm import LLMClient, LLMError  # noqa: E402
from gamebuilder.llm.client import ContextOverflow  # noqa: E402
from gamebuilder.llm.models import Message, StreamEvent  # noqa: E402
from gamebuilder.llm.tokens import TokenEstimator  # noqa: E402


def sse(objs: list[dict], done: bool = True) -> bytes:
    out = b": ok\n\n"                                  # keep-alive comment
    for o in objs:
        out += b"data: " + json.dumps(o).encode() + b"\n\n"
    if done:
        out += b"data: [DONE]\n\n"
    return out


def chunk(delta=None, finish=None, usage=None, model="qwen3.8-flash-next"):
    m: dict = {"model": model}
    if delta is not None or finish is not None:
        m["choices"] = [{"index": 0, "delta": delta or {}, "finish_reason": finish}]
    if usage is not None:
        m["usage"] = usage
    return m


class _Handler(BaseHTTPRequestHandler):
    behaviour: dict = {"mode": "text"}
    calls: list = []

    def log_message(self, *a):
        pass

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n) or b"{}")
        _Handler.calls.append(body)
        mode = _Handler.behaviour.get("mode", "text")

        if mode == "unreachable":
            self.close_connection = True
            self.send_error(503, "gone")
            return
        if mode == "flaky":
            _Handler.behaviour["flaky_left"] = _Handler.behaviour.get("flaky_left", 1) - 1
            if _Handler.behaviour["flaky_left"] >= 0:
                self.send_response(429)
                self.send_header("Retry-After", "0")
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"rate limit"}}')
                return
            mode = "text"                    # recovered — serve a real completion
        if mode == "overflow":
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"This model\'s maximum context length is 262144 tokens. '
                             b'Your prompt has 300000 tokens."}}')
            return
        if mode == "http500":
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"bootstrap error"}}')
            return
        if mode == "badrequest":
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"unknown parameter: nonsense"}}')
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        usage = {"prompt_tokens": 313, "completion_tokens": 73, "total_tokens": 386,
                 "prompt_tokens_details": {"cached_tokens": 0},
                 "completion_tokens_details": {"reasoning_tokens": 45}}
        if mode == "text":
            payload = sse([
                chunk({"reasoning": "The user wants "}),
                chunk({"reasoning": "a plan."}),
                chunk({"content": "Design "}),
                chunk({"content": "a runner."}),
                chunk({}, finish="stop"),
                chunk(usage=usage),
            ])
        elif mode == "tools":
            # Tool arguments arrive in ragged fragments, ids may repeat — this is the
            # shape that breaks naive clients.
            payload = sse([
                chunk({"reasoning": "I should call spawn_unity."}),
                chunk({"tool_calls": [{"index": 0, "id": "call_a", "type": "function",
                                       "function": {"name": "unity_", "arguments": ""}}]}),
                chunk({"tool_calls": [{"index": 0, "function": {"name": "compile",
                                                                "arguments": '{"project"'}}]}),
                chunk({"tool_calls": [{"index": 0, "function": {"arguments": ': "Assets", '}}]}),
                chunk({"tool_calls": [{"index": 0, "function": {"arguments": '"mode": "tests"}'}}]}),
                chunk({"tool_calls": [{"index": 1, "id": "call_b", "function":
                                       {"name": "git_commit", "arguments": '{"milestone": "M0"}'}}]}),
                chunk({}, finish="tool_calls"),
                chunk(usage=usage),
            ])
        elif mode == "empty":
            payload = sse([chunk({"content": ""})], done=True)
        elif mode == "slow-finish":
            self.wfile.write(sse([chunk({"content": "partial"})]))
            self.wfile.flush()
            return                                     # never sends [DONE]
        else:  # pragma: no cover
            payload = b"data: [DONE]\n\n"
        self.wfile.write(payload)

    def do_GET(self):  # noqa: N802
        if self.path.endswith("/models"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": [{
                "id": "qwen3.8-flash-next", "root": "Mia-AiLab/Qwen3.8-Flash-Next-NVFP4",
                "permission": [{"max_model_len": 262144}]}]}).encode())
            return
        self.send_error(404)


def make_client(**over) -> tuple[LLMClient, ThreadingHTTPServer]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    model = over.pop("model", "qwen3.8-flash-next")
    cfg = LLMConfig(base_url=f"http://127.0.0.1:{srv.server_address[1]}/v1",
                    model=model, max_retries=2, retry_base_delay_s=0.05,
                    retry_max_delay_s=0.2, request_timeout_s=8.0, **over)
    return LLMClient(cfg, TokenEstimator()), srv


class StreamingTest(unittest.TestCase):
    def setUp(self):
        _Handler.calls.clear()
        _Handler.behaviour = {"mode": "text"}
        self.client, self.srv = make_client()
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(self.srv.server_close)

    def test_text_stream_and_events(self):
        seen: list[StreamEvent] = []
        res = self.client.chat([Message.user("hi")], on_event=seen.append)
        self.assertEqual(res.text, "Design a runner.")
        self.assertEqual(res.finish_reason, "stop")
        self.assertEqual("".join(e.text for e in seen if e.kind == "delta"),
                         "Design a runner.")
        self.assertEqual("".join(e.text for e in seen if e.kind == "reasoning"),
                         "The user wants a plan.")
        self.assertGreater(res.ttft_s, 0.0)
        self.assertLess(res.ttft_s, res.wall_s + 1.0)

    def test_reasoning_is_not_replayed_to_the_model(self):
        res = self.client.chat([Message.user("hi")])
        self.assertEqual(res.message.reasoning, "The user wants a plan.")
        self.assertNotIn("reasoning", res.message.to_wire())
        self.assertNotIn("The user wants", json.dumps(res.message.to_wire()))

    def test_usage_is_reported_and_calibrates(self):
        est = TokenEstimator()
        self.client.est = est
        est._ratio = 3.0                                  # deliberately wrong
        res = self.client.chat([Message.user("x" * 400)])
        self.assertEqual(res.usage.prompt_tokens, 313)
        self.assertEqual(res.usage.reasoning_tokens, 45)
        self.assertNotEqual(est.ratio, 3.0)               # moved toward truth
        self.assertEqual(est.last_prompt_tokens, 313)
        self.assertAlmostEqual(est.context_pct(262144), 313 / 262144 * 100, places=3)

    def test_streaming_sends_include_usage(self):
        self.client.chat([Message.user("hi")])
        self.assertEqual(_Handler.calls[-1]["stream_options"], {"include_usage": True})

    def test_thinking_toggle(self):
        self.client.chat([Message.user("hi")], thinking=False)
        p = _Handler.calls[-1]
        self.assertFalse(p["chat_template_kwargs"]["enable_thinking"])
        self.assertFalse(p["enable_thinking"])
        self.client.chat([Message.user("hi")], thinking=True)
        p = _Handler.calls[-1]
        self.assertTrue(p["chat_template_kwargs"]["enable_thinking"])

    def test_thinking_style_none_omits_both(self):
        self.client.cfg.thinking_style = "none"
        self.client.chat([Message.user("hi")], thinking=False)
        p = _Handler.calls[-1]
        self.assertNotIn("enable_thinking", p)
        self.assertNotIn("chat_template_kwargs", p)

    def test_tools_and_temperature_forwarded(self):
        tools = [{"type": "function", "function": {"name": "fs_read", "parameters": {}}}]
        self.client.chat([Message.user("hi")], tools=tools, tool_choice="required")
        p = _Handler.calls[-1]
        self.assertEqual(p["tool_choice"], "required")
        self.assertTrue(p["parallel_tool_calls"])
        self.assertEqual(p["tools"][0]["function"]["name"], "fs_read")


class ToolCallReassemblyTest(unittest.TestCase):
    def setUp(self):
        _Handler.behaviour = {"mode": "tools"}
        _Handler.calls.clear()
        self.client, self.srv = make_client()
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(self.srv.server_close)

    def test_fragmented_arguments_reassembled(self):
        res = self.client.chat([Message.user("go")], tools=[{"type": "function"}])
        self.assertEqual(res.finish_reason, "tool_calls")
        self.assertEqual(len(res.tool_calls), 2)
        first, second = res.tool_calls
        self.assertEqual(first.name, "unity_compile")
        self.assertEqual(first.id, "call_a")
        self.assertEqual(first.args_dict(), {"project": "Assets", "mode": "tests"})
        self.assertEqual(second.name, "git_commit")
        self.assertEqual(second.args_dict(), {"milestone": "M0"})

    def test_malformed_arguments_do_not_crash(self):
        res = self.client.chat([Message.user("go")], tools=[{"type": "function"}])
        res.tool_calls[0].arguments = "{not json"
        self.assertIn("__malformed_arguments__", res.tool_calls[0].args_dict())

    def test_tool_delta_events_emitted(self):
        seen: list[StreamEvent] = []
        self.client.chat([Message.user("go")], tools=[{"type": "function"}],
                         on_event=seen.append)
        names = {e.tool_name for e in seen if e.kind == "tool_delta"}
        self.assertIn("unity_compile", names)
        self.assertIn("git_commit", names)


class FailurePathTest(unittest.TestCase):
    def setUp(self):
        _Handler.calls.clear()

    def _client(self, mode, **over):
        _Handler.behaviour = {"mode": mode}
        return make_client(**over)

    def test_context_overflow_is_typed(self):
        c, srv = self._client("overflow")
        self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
        with self.assertRaises(ContextOverflow) as cm:
            c.chat([Message.user("x")])
        self.assertEqual(cm.exception.kind, "context-overflow")
        self.assertFalse(cm.exception.retryable)

    def test_429_is_retried_then_succeeds(self):
        c, srv = self._client("flaky")
        self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
        res = c.chat([Message.user("hi")])
        self.assertEqual(res.text, "Design a runner.")
        self.assertEqual(res.attempts, 2)

    def test_non_retryable_4xx_fails_fast(self):
        c, srv = self._client("badrequest")
        self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
        with self.assertRaises(LLMError) as cm:
            c.chat([Message.user("x")])
        self.assertFalse(cm.exception.retryable)
        self.assertEqual(cm.exception.status, 400)
        self.assertEqual(len(_Handler.calls), 1, "must not hammer a 400")

    def test_5xx_is_retryable_and_gives_up_cleanly(self):
        c, srv = self._client("http500")
        self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
        with self.assertRaises(LLMError) as cm:
            c.chat([Message.user("x")])
        self.assertTrue(cm.exception.retryable)
        self.assertEqual(len(_Handler.calls), 3)          # 1 + 2 retries

    def test_unreachable_reports_endpoint(self):
        c, srv = self._client("text")
        c.cfg.base_url = "http://127.0.0.1:9/v1"
        self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
        with self.assertRaises(LLMError) as cm:
            c.chat([Message.user("x")])
        self.assertEqual(cm.exception.kind, "unreachable")
        self.assertIn("127.0.0.1:9", str(cm.exception))

    def test_abort_returns_immediately(self):
        ev = threading.Event()
        ev.set()
        c, srv = make_client()
        self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
        res = c.chat([Message.user("hi")], abort=ev)
        self.assertTrue(res.aborted)

    def test_empty_response_is_an_error(self):
        c, srv = self._client("empty")
        self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
        with self.assertRaises(LLMError) as cm:
            c.chat([Message.user("x")])
        self.assertEqual(cm.exception.kind, "empty")

    def test_concurrency_is_capped_at_max_num_seqs(self):
        """MAX_NUM_SEQS=4: never present more than 4 requests to the server."""
        c, srv = make_client(max_concurrency=2)
        self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
        peak = {"now": 0, "max": 0}
        lock = threading.Lock()
        orig = _Handler.do_POST
        def wrapped(self, *a, **k):
            with lock:
                peak["now"] += 1
                peak["max"] = max(peak["max"], peak["now"])
            import time as _t
            _t.sleep(0.12)
            try:
                return orig(self, *a, **k)
            finally:
                with lock:
                    peak["now"] -= 1
        _Handler.do_POST = wrapped
        _Handler.behaviour = {"mode": "text"}
        try:
            threads = [threading.Thread(target=c.chat, args=([Message.user("hi")],))
                       for _ in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            self.assertLessEqual(peak["max"], 2,
                                 f"max_concurrency breached: {peak['max']} concurrent")
        finally:
            _Handler.do_POST = orig

    def test_host_memory_gate_blocks_request(self):
        class DenyGate:
            def admission(self, need, tier="critical"):
                class V:
                    allowed = False
                    reason = "CRITICAL: 4.0 GiB available"
                return V()
        c, srv = make_client()
        self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
        c.gate = DenyGate()
        with self.assertRaises(LLMError) as cm:
            c.chat([Message.user("x")])
        self.assertEqual(cm.exception.kind, "host-memory")


class HealthTest(unittest.TestCase):
    def test_health_and_model_info(self):
        _Handler.behaviour = {"mode": "text"}
        c, srv = make_client()
        self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
        ok, msg = c.health()
        self.assertTrue(ok, msg)
        self.assertIn("qwen3.8-flash-next", msg)
        info = c.model_info()
        self.assertEqual(info.get("max_model_len"), 262144)

    def test_model_missing_from_list_is_surfaced(self):
        _Handler.behaviour = {"mode": "text"}
        c, srv = make_client(model="some-other-model")
        self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
        ok, msg = c.health()
        self.assertTrue(ok)
        self.assertIn("not listed", msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
