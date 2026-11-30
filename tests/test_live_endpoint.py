"""Live endpoint verification against the real co-tenant vLLM deployment.

Skips automatically when http://127.0.0.1:8888/v1 is not answering, so the offline
suite stays hermetic while this file remains the proof that production works.
Run deliberately:  GAMERBUILDER_LIVE=1 python3 -m unittest tests.test_live_endpoint
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.config import LLMConfig  # noqa: E402
from gamebuilder.llm import LLMClient, Message  # noqa: E402
from gamebuilder.llm.tokens import TokenEstimator  # noqa: E402

BASE = os.environ.get("GAMERBUILDER_BASE_URL", "http://127.0.0.1:8888/v1")
MODEL = os.environ.get("GAMERBUILDER_MODEL", "qwen3.8-flash-next")

TOOLS = [{
    "type": "function",
    "function": {
        # A tool the product actually ships: an offline schema test would pass on any name, and
        # the point of this lane is that the resident model can address *this* harness's toolbox.
        "name": "godot_cli_test",
        "description": "Run the project's GDScript test lane and return the machine tally",
        "parameters": {"type": "object", "properties": {
            "only": {"type": "string", "description": "res:// path of one test file to run"},
            "full": {"type": "boolean", "description": "run the whole lane unfiltered"}},
            "required": ["only"]},
    },
}]


def _endpoint_up() -> bool:
    import json
    import urllib.request
    try:
        with urllib.request.urlopen(f"{BASE}/models", timeout=4) as r:
            return bool(json.loads(r.read().decode()).get("data"))
    except Exception:
        return False


@unittest.skipUnless(_endpoint_up(), "local vLLM endpoint is not answering")
class LiveEndpointTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cfg = LLMConfig(base_url=BASE, model=MODEL, max_retries=1,
                        request_timeout_s=180.0, max_completion_tokens=256)
        cls.client = LLMClient(cfg, TokenEstimator())

    @classmethod
    def tearDownClass(cls):
        cls.client.close()

    def test_a_health(self):
        ok, msg = self.client.health()
        self.assertTrue(ok, msg)

    def test_b_streaming_reasoning_toggle_off(self):
        res = self.client.chat([Message.user("Reply with exactly: READY")],
                               thinking=False, max_tokens=64)
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.usage.reasoning_tokens, 0,
                         "enable_thinking=False must produce zero reasoning tokens")
        self.assertGreater(res.wall_s, 0)

    def test_c_streaming_reasoning_toggle_on(self):
        got = {"delta": 0, "reasoning": 0}
        res = self.client.chat([Message.user("Which is faster: four `godot --headless --quit` "
                                            "boots or one lint pass that force-loads every script? "
                                            "Answer in one short line.")],
                               thinking=True, max_tokens=512,
                               on_event=lambda e: got.__setitem__(
                                   e.kind, got.get(e.kind, 0) + len(e.text)))
        self.assertTrue(res.ok, res.error)
        if got["delta"] == 0 and res.finish_reason == "length":
            # Real behaviour of a reasoning model on a small budget, not a client bug: it spent every
            # token on thinking and never reached the answer. Say so instead of failing a healthy
            # client — but only for that shape; an empty stream that finished `stop` is the bug this
            # assertion exists for.
            self.skipTest("the whole budget went to reasoning; content deltas were never reached")
        self.assertGreater(got["delta"], 0, "content must stream")
        self.assertGreater(res.usage.reasoning_tokens, 0,
                           "enable_thinking=True must produce reasoning tokens")
        self.assertGreater(got["reasoning"], 0, "reasoning deltas must reach the UI")

    def test_d_native_tool_calling(self):
        res = self.client.chat(
            [Message.user("Call godot_cli_test now with only=res://tests/test_score.gd. "
                          "Do not just describe it.")],
            tools=TOOLS, thinking=False, max_tokens=256)
        self.assertEqual(res.finish_reason, "tool_calls", f"no tool call: {res.text[:200]}")
        self.assertTrue(res.tool_calls)
        call = res.tool_calls[0]
        self.assertEqual(call.name, "godot_cli_test")
        self.assertEqual(call.args_dict().get("only"), "res://tests/test_score.gd")

    def test_e_usage_is_authoritative_for_context_pct(self):
        res = self.client.chat([Message.user("Say OK")], thinking=False, max_tokens=16)
        self.assertGreater(res.usage.prompt_tokens, 0)
        pct = self.client.est.context_pct(262144)
        self.assertGreater(pct, 0.0)
        self.assertLess(pct, 1.0, "a one-line prompt must not look like a full context")

    def test_f_parallel_tool_calls(self):
        res = self.client.chat(
            [Message.user("Call godot_cli_test twice in parallel: once with "
                          "only=res://tests/test_score.gd and once with "
                          "only=res://tests/test_food.gd. Make both calls in one turn.")],
            tools=TOOLS, thinking=False, max_tokens=400)
        if len(res.tool_calls) < 2:
            self.skipTest(f"model issued {len(res.tool_calls)} call(s); parallelism not asserted")
        paths = {c.args_dict().get("only") for c in res.tool_calls}
        self.assertIn("res://tests/test_score.gd", paths)
        self.assertIn("res://tests/test_food.gd", paths)

    def test_g_abort_mid_stream(self):
        ev = threading.Event()
        ev.set()
        res = self.client.chat([Message.user("Write a very long essay about game loops.")],
                               abort=ev, thinking=False, max_tokens=512)
        self.assertTrue(res.aborted)

    def test_h_sustained_sequence_respects_concurrency(self):
        """Four in-flight requests is the server's MAX_NUM_SEQS; the client must hold."""
        results = []
        threads = [threading.Thread(
            target=lambda: results.append(
                self.client.chat([Message.user(f"Say the number {i}")],
                                 thinking=False, max_tokens=24)),
            ) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(200)
        self.assertEqual(len(results), 4)
        self.assertTrue(all(r.ok for r in results), [r.error for r in results])

    def test_i_the_served_model_actually_describes_a_frame(self):
        """M-VISION is only real if *this* endpoint takes image parts and reads them — the offline
        suite proves the payload shape, this proves the served model. Captured verdict on this
        host: it described a 160×160 pseudo-random noise card as "random multicolored static
        noise … no discernible shapes", so a black or missing-texture frame cannot pass for art."""
        import struct
        import zlib
        from gamebuilder.core.vision import VisionReviewer

        w = h = 160

        def chunk(t, d):
            return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

        rows = [b"\x00" + b"".join(hashlib.md5(f"{y}:{x}".encode()).digest()[:3] for x in range(w))
                for y in range(h)]
        png = (b"\x89PNG\r\n\x1a\n"
               + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
               + chunk(b"IDAT", zlib.compress(b"".join(rows)))
               + chunk(b"IEND", b""))
        import tempfile
        from gamebuilder.config import load_config
        tmp = Path(tempfile.mkdtemp(prefix="gb-live-vision-"))
        frame = tmp / "frames" / "probe.png"
        frame.parent.mkdir(parents=True, exist_ok=True)
        frame.write_bytes(png)

        cfg = load_config(workspace=tmp)
        cfg.llm = LLMConfig(base_url=BASE, model=MODEL, max_retries=1, request_timeout_s=180.0,
                            max_completion_tokens=320)
        res = VisionReviewer(cfg, self.client).review(frame, brief="a colour test card",
                                                     question="what colours and shapes are visible?")
        self.assertTrue(res.ok, f"{res.kind}: {res.error} | hint: {res.hint}")
        self.assertGreater(len(res.critique.get("observed", "")), 20,
                           "a verdict with nothing observed is not a look")
        self.assertIn(res.critique.get("severity"), ("ok", "minor", "blocking"))
        self.assertTrue((tmp / "frames" / "probe.png.review.json").is_file())


    def test_j_the_served_model_answers_acceptance_criteria_as_schema_data(self):
        """M-STRUCTURED is only real if *this* endpoint honours strict json_schema for the acceptance
        lane — the offline suite proves the payload shape and the refusal paths, this proves the
        served model returns rows we can gate a commit on. Nothing here is asserted about the model's
        *taste*: only that it answers each criterion with an evidence string or a `met: false`.
        """
        from gamebuilder.config import load_config
        from gamebuilder.core import acceptance as A

        tmp = Path(tempfile.mkdtemp(prefix="gb-live-accept-"))
        cfg = load_config(workspace=tmp)
        cfg.llm = LLMConfig(base_url=BASE, model=MODEL, max_retries=1, request_timeout_s=180.0,
                            max_completion_tokens=512)

        class Feat:
            id, title = "f-snake-jump", "Snake can jump"
            acceptance = "space makes the snake jump; the snake cannot jump twice in midair"

        feat = Feat()
        expected = A.criteria_from(feat)
        self.assertEqual(len(expected), 2, "the splitter must feed the real endpoint real criteria")

        rep = A.ask(self.client, feature=feat, expected=expected,
                    verdict="godot_cli_test: 4 passed, 0 failed\n"  # the capture QA would hand it
                            "test_jump.gd:test_space_jumps PASS\n"
                            "test_jump.gd:test_double_jump_blocked FAIL",
                    diff="+func _unhandled_input(e):\n+    if e.is_action_pressed('jump'): jump()\n")
        self.assertIsNotNone(rep, "the endpoint gave no schema answer — the gate would refuse")
        self.assertEqual(len(rep.criteria), 2, "one row per criterion, or the review is not an answer")
        for c in rep.criteria:
            if c.met:
                self.assertTrue(" ".join(c.evidence.split()),
                                f"`{c.text}` was ticked with nothing to point at")
        self.assertTrue(rep.expected_fp)
        A.write_report(tmp, rep)
        back = A.load_report(tmp, feat.id)
        self.assertEqual(back.expected_fp, rep.expected_fp, "the file is the verdict, not the terminal")
        self.assertGreater(rep.tokens, 0, "a review that cost nothing was not asked")


if __name__ == "__main__":
    unittest.main(verbosity=2)
