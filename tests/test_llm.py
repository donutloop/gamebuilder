"""Streaming client verification.

Deterministic SSE fixtures stand in for vLLM so the reassembly logic is tested
offline and instantly; a separate live test (skipped when the endpoint is down)
proves the same code path works against the real `qwen3.8-flash-next`.
"""

from __future__ import annotations

import json
import os
import sys
import time
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.net_stub import serve_forever_in_thread                    # noqa: E402

from gamebuilder.config import LLMConfig  # noqa: E402
from gamebuilder.llm import LLMClient, LLMError  # noqa: E402
from gamebuilder.llm.client import ContextOverflow  # noqa: E402
from gamebuilder.llm.models import Message, StreamEvent, ToolCall, repair_arguments  # noqa: E402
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
                chunk({"reasoning": "I should run the test lane."}),
                chunk({"tool_calls": [{"index": 0, "id": "call_a", "type": "function",
                                       "function": {"name": "godot_", "arguments": ""}}]}),
                chunk({"tool_calls": [{"index": 0, "function": {"name": "cli_test",
                                                                "arguments": '{"only"'}}]}),
                chunk({"tool_calls": [{"index": 0, "function": {"arguments": ': "res://tests", '}}]}),
                chunk({"tool_calls": [{"index": 0, "function": {"arguments": '"mode": "tests"}'}}]}),
                chunk({"tool_calls": [{"index": 1, "id": "call_b", "function":
                                       {"name": "git_commit", "arguments": '{"milestone": "M0"}'}}]}),
                chunk({}, finish="tool_calls"),
                chunk(usage=usage),
            ])
        elif mode == "empty":
            payload = sse([chunk({"content": ""})], done=True)
        elif mode == "heartbeat":
            # The wedge the live run actually hit: the connection stays warm — keep-alive comments
            # keep arriving, so the socket read never times out — and *no token ever lands*. Two
            # sessions on `snake_03122026` sat 742 s and 900 s in this state with the terminal
            # saying only `… waiting for first token`.
            for _ in range(int(_Handler.behaviour.get("beats", 40))):
                try:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(float(_Handler.behaviour.get("beat_s", 0.02)))
            return                                     # never finishes, never answers
        elif mode == "chatty":
            # The mutation pair: a slow stream that *is* producing is not a wedge, however long it
            # takes. A ceiling that accused an honest 20-second generation would be a new way to
            # lose a healthy run.
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for i in range(int(_Handler.behaviour.get("beats", 20))):
                self.wfile.write(sse([chunk({"content": f"w{i} "})], done=False))
                self.wfile.flush()
                time.sleep(float(_Handler.behaviour.get("beat_s", 0.02)))
            self.wfile.write(sse([chunk({}, finish="stop"), chunk(usage=usage)]))
            return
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
    serve_forever_in_thread(srv, name="gb-stub-llm")
    model = over.pop("model", "qwen3.8-flash-next")
    # Defaults the whole file relies on, applied *under* the caller's overrides: a test that asks
    # for its own `max_retries` or `request_timeout_s` means it, and used to die with
    # "multiple values for keyword argument" instead.
    kwargs = dict(max_retries=2, retry_base_delay_s=0.05, retry_max_delay_s=0.2,
                  request_timeout_s=8.0)
    kwargs.update(over)
    cfg = LLMConfig(base_url=f"http://127.0.0.1:{srv.server_address[1]}/v1",
                    model=model, **kwargs)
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
        self.assertEqual(first.name, "godot_cli_test")
        self.assertEqual(first.id, "call_a")
        self.assertEqual(first.args_dict(), {"only": "res://tests", "mode": "tests"})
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
        self.assertIn("godot_cli_test", names)
        self.assertIn("git_commit", names)


TRUNCATED = [
    '{"path": "scripts/main.gd", "content": "extends Node2D\\nfunc _ready():\\n  print("',   # cut in a string
    '{"path": "a.gd", "content": "var x = {\\"nested\\": 1} and }", "overwrite": tr',      # braces inside the body
    '{"path": "a.gd", "content": "tail\\',                                                   # dangling escape
    '{"path": "a.gd", "limit":',                                                             # cut before the value
    '{"path": "a.gd", "limit": 12,',                                                         # trailing comma
    '{"only_key": "',
    '{',
    '{"a": "unbalanced { and [ left open',                                                  # openers with no closers
    '',
    'total garbage',
    '[1, 2, 3',
]


class ToolArgumentRepairTest(unittest.TestCase):
    """A cut-off tool payload must be refusably *and* replayably broken.

    The payload is stored as the assistant's own turn and sent back to the endpoint on the next
    request. An unterminated string there is a `400`, which kills the session outright — so the
    harness has to keep a turn it can send while still refusing to execute the call.
    """

    def test_a_whole_payload_is_handed_back_untouched(self):
        raw = '{"path": "a.gd", "mode": "tests"}'
        out, repaired, keys = repair_arguments(raw)
        self.assertEqual(out, raw)
        self.assertFalse(repaired)
        self.assertEqual(keys, ["mode", "path"])

    def test_a_call_is_malformed_only_when_it_actually_is(self):
        self.assertFalse(ToolCall(id="1", name="t", arguments='{"a": 1}').malformed)
        self.assertFalse(ToolCall(id="1", name="t", arguments="").malformed)
        self.assertTrue(ToolCall(id="1", name="t", arguments='{"a": 1').malformed)
        self.assertTrue(ToolCall(id="1", name="t", arguments='{not json').malformed)

    def test_every_truncated_shape_replays_as_json_the_server_will_accept(self):
        for raw in TRUNCATED:
            with self.subTest(raw=raw[:48]):
                out, repaired, _keys = repair_arguments(raw)
                self.assertIsInstance(json.loads(out), dict, "the endpoint 400s on anything else")
                self.assertTrue(repaired)

    def test_a_brace_inside_a_string_does_not_close_the_object(self):
        # The naive closer pops on any `}`; the file body is full of them, so a payload that looks
        # closed and is not would be executed half-written instead of refused.
        raw = '{"path": "a.gd", "content": "print(1) } } and {", "overwrite": true}'
        out, repaired, keys = repair_arguments(raw)
        self.assertFalse(repaired, "the payload was complete; the braces were inside the string")
        self.assertEqual(json.loads(out)["content"].count("}"), 2)
        self.assertEqual(keys, ["content", "overwrite", "path"])

    def test_a_dangling_escape_does_not_swallow_the_closing_quote(self):
        out, _rep, _k = repair_arguments('{"path": "a.gd", "content": "ends with a backslash\\\\')
        self.assertEqual(json.loads(out)["path"], "a.gd")

    def test_a_key_cut_before_its_value_survives_as_null_rather_than_vanishing(self):
        out, _rep, keys = repair_arguments('{"path": "a.gd", "overwrite":')
        parsed = json.loads(out)
        self.assertIn("overwrite", parsed)
        self.assertIsNone(parsed["overwrite"])
        self.assertIn("overwrite", keys, "the refusal has to name what the model meant to set")

    def test_a_trailing_comma_is_closed_rather_than_left_illegal(self):
        out, _rep, _k = repair_arguments('{"a": 1, "b": 2,')
        self.assertEqual(json.loads(out), {"a": 1, "b": 2})

    def test_nothing_at_all_and_rubbish_both_come_back_empty_and_admit_it(self):
        for raw in ("", "   ", "total garbage", None):
            out, repaired, keys = repair_arguments(raw)  # type: ignore[arg-type]
            self.assertEqual(json.loads(out), {})
            self.assertTrue(repaired)
            self.assertEqual(keys, [])

    def test_a_non_object_payload_is_still_sendable_json(self):
        out, repaired, keys = repair_arguments('[1, 2, 3]')
        self.assertEqual(json.loads(out), [1, 2, 3])
        self.assertFalse(repaired)
        self.assertEqual(keys, [])

    def test_to_wire_repairs_and_only_to_wire(self):
        call = ToolCall(id="call_1", name="fs_write", arguments='{"path": "a.gd", "content": "long')
        wire = call.to_wire()
        self.assertTrue(call.malformed)
        self.assertEqual(json.loads(wire["function"]["arguments"])["path"], "a.gd")
        self.assertEqual(call.arguments, '{"path": "a.gd", "content": "long',
                         "the raw payload stays intact — the refusal quotes it back verbatim")

    def test_a_healthy_call_is_never_rewritten_on_the_wire(self):
        raw = '{"path": "project.godot"}'
        self.assertEqual(ToolCall(id="c", name="fs_read", arguments=raw).to_wire()["function"]["arguments"], raw)

    def test_salvaged_names_the_keys_the_model_was_reaching_for(self):
        call = ToolCall(id="c", name="godot_cli_scene", arguments='{"op": "add", "scene": "scenes/main.tscn", "node":')
        self.assertEqual(call.salvaged(), ["node", "op", "scene"])


class IdleStreamTest(unittest.TestCase):
    """A stream that answers nothing is a transport fault, not a reason to wait.

    `core/feed.py` may print a proof-of-life line, but a session that never receives a token is not
    iterating — it is *blocked*, and rule 18 says the loop must not hang on an unbounded wait. The
    socket timeout cannot catch this shape (bytes keep arriving), so the client measures the silence
    between *useful* events and hands the breach to the retry ladder it already has.
    """

    def _client(self, mode, **over):
        # `beats`/`beat_s` steer the stub; everything else is a real client config field.
        _Handler.behaviour = {"mode": mode}
        for k in ("beats", "beat_s"):
            if k in over:
                _Handler.behaviour[k] = over.pop(k)
        cfg = dict(idle_event_timeout_s=0.3, first_token_timeout_s=0.3,
                   max_retries=0, request_timeout_s=30.0)
        cfg.update(over)
        return make_client(**cfg)

    def test_a_warm_stream_that_never_answers_is_a_retryable_stall(self):
        c, srv = self._client("heartbeat", beats=400, beat_s=0.02)
        self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
        with self.assertRaises(LLMError) as cm:
            c.chat([Message.user("hi")])
        self.assertEqual(cm.exception.kind, "stalled", cm.exception)
        self.assertTrue(cm.exception.retryable,
                        "a stall the ladder may not retry is a run that stops on a grumpy server")
        self.assertIn("waiting for the first token", str(cm.exception),
                       "the sentence has to say which half of the run went quiet")

    def test_a_slow_stream_that_is_answering_is_never_accused(self):
        c, srv = self._client("chatty", beats=20, beat_s=0.05)   # ~1s > the 0.3s bound
        self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
        res = c.chat([Message.user("hi")])
        self.assertIn("w0", res.text)
        self.assertEqual(res.finish_reason, "stop")

    def test_the_bound_is_a_knob_and_zero_means_the_socket_timeout_is_the_only_governor(self):
        c, srv = self._client("heartbeat", beats=5, beat_s=0.02,
                              idle_event_timeout_s=0.0, first_token_timeout_s=0.0)
        self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
        # Five keep-alives then silence: with the ceiling off, the client returns what it has
        # (nothing) and the empty-response path is the one that speaks, not the stall path.
        try:
            c.chat([Message.user("hi")])
            self.fail("an unanswered stream must not be returned as an answer")
        except LLMError as exc:
            self.assertNotEqual(exc.kind, "stalled", exc)

    def test_the_config_reaches_the_client_by_name(self):
        # Rule 18's documented-override lesson: a field nobody reads is a switch that does not work.
        from gamebuilder.config import LLMConfig
        self.assertIn("idle_event_timeout_s", {f.name for f in __import__("dataclasses").fields(LLMConfig)})
        c, srv = make_client(idle_event_timeout_s=7.5)
        self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
        self.assertEqual(c.cfg.idle_event_timeout_s, 7.5)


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
