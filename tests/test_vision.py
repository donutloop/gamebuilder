"""The vision lane: does the model actually get handed the frame, and can it lie about it?

M-VISION's failure mode is not a crash, it is a confident green tick on a black screen. Every test
here aims at a way that happens:

* a 1×1 or 200-byte "screenshot" must be refused **before** anything is sent (the classic fake
  artefact — valid PNG, tiny, and any VLM will happily describe it);
* the payload must carry OpenAI `image_url` parts, because a text-only payload still returns a
  fluent description of a picture that never left the disk;
* an unparseable or failed reply must produce **no verdict**, never a default "looks fine";
* a review must belong to the bytes on disk: re-capture the frame and the old critique stops
  counting, which is the second-cheapest way to fool a visual gate;
* the quality bar must refuse a visual claim that nobody looked at, and refuse a *blank* frame at
  any bar, because that is the case where we looked and the honest answer was "nothing renders".
"""

from __future__ import annotations

import json
import hashlib
import os
import struct
import sys
import tempfile
import unittest
from unittest import mock
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tests.net_stub import serve_forever_in_thread                    # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

#: The heavy passes below ask `MemoryWatchdog.admission` for permission. This box idles near its
#: 10 GiB floor while the inference endpoint is resident, so an honest watchdog turned these tests
#: into a report on the weather: `vision pass refused: would drop to 9.9 GiB, below the 10.0 GiB
#: floor`. The tests run with headroom; the refusal itself is asserted below by stubbing
#: `admission` — which is where a *product* floor belongs, not in a fixture's environment.
HEADROOM = {"GB_CRITICAL_GIB": "1", "GB_WARN_GIB": "0"}


class LaneHeadroom(unittest.TestCase):
    """Base for tests that let a real watchdog judge a real heavy pass.

    Subclasses call `self._headroom()` at the top of their own `setUp` — deliberately not `setUp`
    itself, because these fixtures each define one and an overridden hook that never runs is exactly
    how this file went on silently depending on the box's free RAM.
    """

    def _headroom(self) -> None:
        patcher = mock.patch.dict(os.environ, HEADROOM)
        patcher.start()
        self.addCleanup(patcher.stop)
sys.path.insert(0, str(ROOT))

from gamebuilder.caps import Caps                                             # noqa: E402
from gamebuilder.config import LLMConfig, load_config                          # noqa: E402
from gamebuilder.core.quality import Evidence, QualityBar                      # noqa: E402
from gamebuilder.core.vision import (Frame, VisionReviewer, art_direction_from, image_dims,      # noqa: E402
                                     load_review, read_frame, review_path, review_is_current)
from gamebuilder.llm.client import LLMClient, LLMError                         # noqa: E402
from gamebuilder.llm.models import Message                                     # noqa: E402
from gamebuilder.llm.tokens import TokenEstimator                              # noqa: E402
from gamebuilder.safety.sandbox import WorkspaceJail                           # noqa: E402
from gamebuilder.safety.watchdog import MemoryWatchdog                         # noqa: E402
from gamebuilder.tools import vision as vision_tools                           # noqa: E402
from gamebuilder.tools.base import ToolRegistry                                # noqa: E402


# ---------------------------------------------------------------- fixtures --
def make_png(path: Path, w: int = 128, h: int = 128, noise: bool = True) -> Path:
    """A real PNG written by hand: valid chunks, real dimensions, no Pillow, no network."""
    def chunk(typ: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + typ + data
                + struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF))

    if noise:                                             # incompressible, so byte gates are honest
        rows = [b"\x00" + b"".join(hashlib.md5(f"{y}:{x}".encode()).digest()[:3]
                                   for x in range(w)) for y in range(h)]
    else:
        rows = [b"\x00" + bytes([200, 30, 30]) * w for _ in range(h)]
    raw = b"".join(rows)
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 0))
           + chunk(b"IEND", b""))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)
    return path


CRITIQUE = {"blank": False, "readable": True, "observed": "a red square on a dark field",
            "matches_brief": True, "missing": ["no HUD"], "severity": "minor",
            "fix": "add the score label"}


def sse_content(text: str, finish: str = "stop") -> bytes:
    out = b": ok\n\n"
    for part in (text[:40], text[40:]) if len(text) > 40 else (text,):
        out += b"data: " + json.dumps(
            {"model": "stub-vlm", "choices": [{"index": 0, "delta": {"content": part},
                                               "finish_reason": None}]}).encode() + b"\n\n"
    out += b"data: " + json.dumps({"model": "stub-vlm",
                                   "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                                   "usage": {"prompt_tokens": 40, "completion_tokens": 30}}).encode() \
        + b"\n\n"
    return out + b"data: [DONE]\n\n"


class _Handler(BaseHTTPRequestHandler):
    behaviour: dict = {"reply": json.dumps(CRITIQUE)}
    calls: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):  # noqa: N802 - the capability probe asks /v1/models before anything else
        body = json.dumps({"data": [{"id": "stub-vlm"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n) or b"{}")
        _Handler.calls.append(body)
        mode = _Handler.behaviour.get("mode", "ok")
        if mode == "boom":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b'{"error":"model does not accept images"}')
            return
        # `script` walks one answer per call (the last repeats) so a retry lane can be told what
        # the first answer was and what the second one is; `finish` sets the SSE finish_reason.
        script = _Handler.behaviour.get("script")
        if script:
            step = script[min(len(_Handler.calls) - 1, len(script) - 1)]
            reply = step.get("reply", "{}")
            finish = step.get("finish", "stop")
        else:
            reply = _Handler.behaviour.get("reply", "{}")
            finish = _Handler.behaviour.get("finish", "stop")
        payload = sse_content(reply, finish)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def serve(behaviour: dict | None = None):
    _Handler.calls = []
    _Handler.behaviour = dict(behaviour or {})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    serve_forever_in_thread(srv, name="gb-stub-vision")
    return srv


def llm(srv) -> LLMClient:
    cfg = LLMConfig(base_url=f"http://127.0.0.1:{srv.server_address[1]}/v1", model="stub-vlm",
                    max_retries=1, retry_base_delay_s=0.02, retry_max_delay_s=0.05,
                    request_timeout_s=8.0)
    return LLMClient(cfg, TokenEstimator())


class _Journal:
    def __init__(self, gdd: str = ""):
        self.gdd = gdd

    def read(self, kind: str) -> str:
        return self.gdd if kind == "gdd" else ""


class _Caps:
    def __init__(self, inference: bool = True):
        self.inference = inference

    def have(self, name: str) -> bool:
        return self.inference if name == "inference" else True

    def install_hint(self, name: str) -> str:
        return f"start the endpoint ({name})"


# ------------------------------------------------------------------- wire ---
class WireTests(unittest.TestCase):
    def test_a_frame_travels_as_multimodal_parts_not_as_a_promise(self):
        w = Message.user("look at this", images=["data:image/png;base64,AAAA"]).to_wire()
        self.assertIsInstance(w["content"], list)
        self.assertEqual(w["content"][0]["type"], "text")
        self.assertEqual(w["content"][1], {"type": "image_url",
                                           "image_url": {"url": "data:image/png;base64,AAAA"}})

    def test_a_turn_without_images_keeps_the_old_shape(self):
        """Regression guard: everything else in the system sends plain strings; if this drifts,
        every text turn becomes a parts array and the endpoint starts answering something else."""
        self.assertEqual(Message.user("plain").to_wire(), {"role": "user", "content": "plain"})

    def test_complete_puts_the_image_on_the_wire(self):
        srv = serve({"reply": json.dumps(CRITIQUE)})
        try:
            llm(srv).complete("describe it", images=["data:image/png;base64,AAAA"])
            body = _Handler.calls[-1]
            parts = body["messages"][-1]["content"]
            self.assertIsInstance(parts, list)
            self.assertTrue(any(p.get("image_url", {}).get("url", "").startswith("data:image/png")
                                for p in parts), parts)
        finally:
            srv.shutdown()


# -------------------------------------------------------------- frame gate --
class FrameValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-vision-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_image_dims_reads_the_header_not_the_filename(self):
        p = make_png(self.tmp / "a.png", 320, 240)
        self.assertEqual(image_dims(p.read_bytes()), (320, 240, "png"))
        self.assertIsNone(image_dims(b"not an image at all"))

    def test_a_one_pixel_screenshot_is_refused_before_anything_is_sent(self):
        """The classic fake artefact: a valid PNG of nothing. It must never reach the model, which
        would answer 'white' with total confidence and hand us a green visual gate."""
        calls_before = len(_Handler.calls)
        tiny = make_png(self.tmp / "tiny.png", 1, 1, noise=False)
        frame, refusal = read_frame(tiny)
        self.assertIsNone(frame)
        self.assertEqual(refusal.kind, "degenerate-frame")
        self.assertIn("1×1", refusal.error)
        self.assertIn("godot_cli_screenshot", refusal.hint)
        self.assertEqual(len(_Handler.calls), calls_before)

    def test_a_small_file_named_png_is_not_a_frame(self):
        p = self.tmp / "log.png"
        p.write_bytes(b"error: shader failed to compile" * 40)
        frame, refusal = read_frame(p)
        self.assertIsNone(frame)
        self.assertEqual(refusal.kind, "not-an-image")

    def test_a_missing_frame_names_the_capture_command(self):
        frame, refusal = read_frame(self.tmp / "nope.png")
        self.assertIsNone(frame)
        self.assertEqual(refusal.kind, "no-frame")
        self.assertIn("godot_cli_screenshot", refusal.hint)


# -------------------------------------------------------------- the reviewer
class ReviewerTests(LaneHeadroom):
    def setUp(self):
        self._headroom()
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-vision-"))
        self.frame = make_png(self.tmp / "frames" / "last.png")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _review(self, behaviour=None, **kw) -> tuple:
        srv = serve(behaviour if behaviour is not None else {"reply": json.dumps(CRITIQUE)})
        try:
            cfg = load_config(workspace=self.tmp)
            res = VisionReviewer(cfg, llm(srv)).review(self.frame, **kw)
            return res, list(_Handler.calls)
        finally:
            srv.shutdown()

    def test_the_frame_and_a_strict_schema_travel_together(self):
        res, calls = self._review(brief="player ship dodges",
                                 art_direction="## Art Direction\nneon magenta hull, no fog")
        self.assertTrue(res.ok, res.error)
        body = calls[-1]
        parts = body["messages"][-1]["content"]
        self.assertTrue(any(p.get("image_url", {}).get("url", "").startswith("data:image/png;base64,")
                            for p in parts), "the model was never handed the frame")
        self.assertEqual(body["response_format"]["type"], "json_schema")
        self.assertTrue(body["response_format"]["json_schema"]["strict"])
        self.assertFalse(body.get("chat_template_kwargs", {}).get("enable_thinking", False),
                        "a vision pass must not pay for a reasoning trace")
        joined = json.dumps(body)
        self.assertIn("neon magenta hull", joined, "the GDD's own words must be the yardstick")
        self.assertEqual(res.critique["severity"], "minor")
        self.assertEqual(res.critique["missing"], ["no HUD"])

    def test_an_unparseable_reply_is_no_verdict_at_all(self):
        res, _ = self._review({"reply": "it looks great, ship it!"})
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "vision-unparseable")
        self.assertEqual(res.critique, {}, "a prose reply must not be coerced into a verdict")
        self.assertFalse(review_path(self.frame).exists(), "no artefact for a verdict we do not have")

    def test_a_review_cut_by_the_token_cap_is_asked_again_wider_not_called_prose(self):
        """`snake_03122026` (2026-12-08): a long `observed` description hit the 320-token default,
        the reply was cut mid-JSON, and the lane reported "vision reply was not JSON" — then asked
        again under the SAME cap, truncating identically. A review cut by the cap is not prose (rule
        35's lesson): it gets one wider, bounded ask, and the truncation names itself if it survives.
        """
        truncated = ('{"blank": false, "readable": true, '
                     '"observed": "The screenshot displays a single glowing cyan sphere pos')
        res, calls = self._review({"script": [
            {"reply": truncated, "finish": "length"},
            {"reply": json.dumps(CRITIQUE), "finish": "stop"}]})
        self.assertTrue(res.ok, res.error)
        self.assertEqual(len(calls), 2, "a truncated review must be re-asked, not filed as prose")
        self.assertGreater(calls[-1]["max_tokens"], calls[-2]["max_tokens"],
                           "the retry was asked under the same cap that truncated it")

    def test_a_truncation_that_survives_the_wider_ask_names_itself(self):
        truncated = ('{"blank": false, "readable": true, '
                     '"observed": "The screenshot displays a single glowing cyan sphere pos')
        res, calls = self._review({"script": [{"reply": truncated, "finish": "length"}]})
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "vision-truncated",
                         "a capped reply reported as 'not JSON' sends the model to fix what is not "
                         "broken — the cap must name itself (rule 20)")
        self.assertIn("token cap", res.error)
        self.assertEqual(res.critique, {}, "no verdict may be coerced from a cut reply")

    def test_a_server_that_refuses_images_fails_closed(self):
        res, _ = self._review({"mode": "boom"})
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "llm-error")
        self.assertIn("multimodal", res.hint)

    def test_a_dead_endpoint_is_refused_with_the_url_in_the_hint(self):
        cfg = load_config(workspace=self.tmp)
        cfg.llm = LLMConfig(base_url="http://127.0.0.1:1/v1", model="stub-vlm", max_retries=1,
                            retry_base_delay_s=0.01, retry_max_delay_s=0.02, request_timeout_s=2.0)
        res = VisionReviewer(cfg, LLMClient(cfg.llm, TokenEstimator())).review(self.frame)
        self.assertFalse(res.ok)
        self.assertIn(res.kind, ("llm-error", "unavailable"))

    def test_a_blank_frame_is_blocking_and_is_written_down(self):
        res, _ = self._review({"reply": json.dumps(dict(CRITIQUE, blank=True, severity="blocking",
                                                        observed="solid black"))})
        self.assertTrue(res.ok, res.error)                  # the review happened...
        self.assertTrue(res.blocking)                        # ...and its answer was 'do not ship'
        art = Path(res.artefact)
        self.assertTrue(art.is_file())
        data = json.loads(art.read_text(encoding="utf-8"))
        self.assertEqual(data["ev"], "vision_review")
        self.assertEqual(data["frame_sha256"], res.frame.sha256)
        self.assertEqual(data["width"], 128)
        self.assertTrue(review_is_current(self.frame))

    def test_a_blank_frame_that_claims_to_match_the_brief_is_not_credited_with_it(self):
        """A blank frame shows nothing of the design, so `matches_brief` cannot be true.

        On snake_13122026 the reviewer answered `blank=true, severity=blocking` *and*
        `matches_brief=true` about a uniform dark-grey frame. A verdict that contradicts itself is
        worse than one that is merely strict: a gate reading "matches" from a frame with no content
        is being lied to by the instrument. `blank` is the measurement; `matches_brief` is a claim
        about content, and there is no content to match — one judge, one consistent answer.
        """
        res, _ = self._review({"reply": json.dumps(dict(CRITIQUE, blank=True, severity="blocking",
                                                        matches_brief=True, observed="solid grey"))})
        self.assertTrue(res.ok, res.error)
        self.assertTrue(res.critique["blank"])
        self.assertFalse(res.critique["matches_brief"],
                         "a blank frame cannot match a brief it shows nothing of")
        self.assertTrue(res.blocking)

    def test_a_recaptured_frame_invalidates_the_previous_review(self):
        """Otherwise one honest critique buys a permanent pass while the frame underneath it
        changes to anything at all."""
        res, _ = self._review()
        self.assertTrue(res.ok and review_is_current(self.frame))
        make_png(self.tmp / "frames" / "last.png", 129, 130)          # new pixels, same path
        self.assertFalse(review_is_current(self.frame))

    def test_a_review_file_that_does_not_match_the_bytes_is_not_evidence(self):
        res, _ = self._review()
        art = review_path(self.frame)
        data = json.loads(art.read_text(encoding="utf-8"))
        data["frame_sha256"] = "0" * 64
        art.write_text(json.dumps(data), encoding="utf-8")
        self.assertFalse(review_is_current(self.frame))

    def test_a_review_the_reviewer_could_not_write_is_reported_as_such(self):
        res, _ = self._review()
        self.assertTrue(res.ok)
        review_path(self.frame).unlink()
        self.assertFalse(review_is_current(self.frame))

    def test_corrupt_review_json_reads_as_absent_rather_than_as_a_pass(self):
        self._review()
        review_path(self.frame).write_text("{not json", encoding="utf-8")
        self.assertIsNone(load_review(self.frame))
        self.assertFalse(review_is_current(self.frame))

    def test_no_client_means_no_verdict_and_an_endpoint_shaped_hint(self):
        cfg = load_config(workspace=self.tmp)
        res = VisionReviewer(cfg, None).review(self.frame)
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "unavailable")
        self.assertIn("127.0.0.1", res.hint + res.error)

    def test_the_watchdog_can_refuse_the_pass_before_the_call(self):
        srv = serve({"reply": json.dumps(CRITIQUE)})
        try:
            wd = MemoryWatchdog.from_cfg(load_config(workspace=self.tmp).host)
            wd.admission = lambda need, tier="normal": type(
                "V", (), {"allowed": False, "reason": "CRITICAL: 9.1 GiB", "level": type(
                    "L", (), {"name": "CRITICAL"})(), "available_gib": 9.1})()
            res = VisionReviewer(load_config(workspace=self.tmp), llm(srv), gate=wd).review(self.frame)
            self.assertFalse(res.ok)
            self.assertEqual(res.kind, "memory")
            self.assertEqual(_Handler.calls, [], "refused before spending an inference slot")
        finally:
            srv.shutdown()


# ---------------------------------------------------------------- the tool --
class ToolLaneTests(LaneHeadroom):
    def setUp(self):
        self._headroom()
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-vision-tool-"))
        self.frames = self.tmp / ".gamebuilder" / "frames"
        self.frame = make_png(self.frames / "last.png")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _tools(self, srv=None, inference=True, gdd="", client=None):
        cfg = load_config(workspace=self.tmp)
        wd = MemoryWatchdog.from_cfg(cfg.host)
        jail = WorkspaceJail(self.tmp, cfg.safety.deny_write_globs)
        client = client or (llm(srv) if srv else None)
        vt = vision_tools.VisionTools(cfg, _Caps(inference), jail, wd, journal=_Journal(gdd),
                                      client=client)
        return vt, cfg

    def test_no_endpoint_is_a_refusal_naming_the_fix(self):
        vt, _ = self._tools(inference=False)
        res = vt.inspect(path=str(self.frame))
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "unavailable")
        self.assertIn("endpoint", res.content + res.error + res.hint)

    def test_a_frame_outside_the_jail_is_refused_however_valid_it_looks(self):
        srv = serve({"reply": json.dumps(CRITIQUE)})
        try:
            outside = Path(tempfile.mkdtemp(prefix="gb-vision-outside-")) / "leak.png"
            make_png(outside)
            vt, _ = self._tools(srv=srv)
            res = vt.inspect(path=str(outside))
            self.assertFalse(res.ok)
            self.assertEqual(res.kind, "outside-jail")
            self.assertEqual(_Handler.calls, [], "a refused frame must never reach the endpoint")
        finally:
            srv.shutdown()

    def test_the_default_path_picks_the_newest_real_frame(self):
        srv = serve({"reply": json.dumps(CRITIQUE)})
        try:
            import time
            old = make_png(self.frames / "old.png", 128, 128)
            new = make_png(self.frames / "new.png", 128, 128)
            import os as _os
            stamp = _os.stat(old).st_mtime - 120
            _os.utime(old, (stamp, stamp))            # identical bytes; only the clock decides
            vt, _ = self._tools(srv=srv)
            res = vt.inspect()
            self.assertTrue(res.ok, res.error)
            self.assertEqual(Path(res.data["frame"]).name, "new.png")
        finally:
            srv.shutdown()

    def test_a_hand_written_placeholder_png_cannot_buy_a_pass(self):
        srv = serve({"reply": json.dumps(CRITIQUE)})
        try:
            fake = make_png(self.frames / "tiny.png", 1, 1, noise=False)
            vt, _ = self._tools(srv=srv)
            res = vt.inspect(path=str(fake))
            self.assertFalse(res.ok)
            self.assertEqual(res.kind, "degenerate-frame")
            self.assertEqual(_Handler.calls, [])
        finally:
            srv.shutdown()

    def test_a_blank_frame_comes_back_as_a_failed_call_not_a_green_one(self):
        srv = serve({"reply": json.dumps(dict(CRITIQUE, blank=True, severity="blocking"))})
        try:
            vt, _ = self._tools(srv=srv)
            res = vt.inspect(path=str(self.frame), brief="neon ship")
            self.assertFalse(res.ok)
            self.assertEqual(res.kind, "vision-blocking")
            self.assertIn("BLOCKING", res.content)
            self.assertTrue(res.data["blank"])
        finally:
            srv.shutdown()

    def test_status_admits_out_loud_when_no_frame_was_ever_reviewed(self):
        vt, _ = self._tools(inference=True)
        res = vt.status()
        self.assertTrue(res.ok)
        self.assertIn("NEVER REVIEWED", res.content)
        self.assertIn("unchecked", res.content)

    def test_the_lane_is_registered_and_gated_on_the_inference_capability(self):
        vt = vision_tools.VisionTools(load_config(workspace=self.tmp), _Caps(), None, None,
                                      journal=_Journal())
        reg = ToolRegistry()
        reg.extend(vision_tools.specs(vt))
        spec = reg.get("vision_inspect")
        self.assertIsNotNone(spec)
        self.assertEqual(spec.requires, ("inference",))
        self.assertEqual(spec.category, "vision")
        self.assertIn("vision_status", reg.names())
        # the registry itself must refuse the lane when the capability probe says no
        res = reg.call("vision_inspect", {"path": str(self.frame)}, caps=_Caps(inference=False))
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "unavailable")


# ------------------------------------------------------------- quality gate --
class QualityGateTests(unittest.TestCase):
    GREEN = Evidence(verify_tool="godot_cli_test",
                     verdict="godot_cli_test: 12 passed, 0 failed", tests_passed=12,
                     tests_failed=0, changed_code=2,
                     frame_path=".gamebuilder/frames/last.png", frame_bytes=118_000,
                     diff_text="+++ b/shaders/neon.gdshader\n+vec3 col = vec3(1.0, 0.0, 1.0)")
    #: what a real AAA feature carries besides a reviewed frame: the engine's own answer about the
    #: scene's lighting (`godot_cli_environment` read-back). Absence is a breach, so the tests that
    #: claim an AAA pass have to say they measured it.
    LIT = dict(env_report_ran=True, env_ok=True, env_report_path=".gamebuilder/env/main.json",
               env_summary="tonemap=ACES, glow=on, ssao=on, 3 light(s), key:fill 4.0:1")
    # the feel half of an AAA feature: `godot_cli_playtest` measured the contract for this build
    # the logic half: the plan's rules falsified on seeded play (`godot_cli_spec`). At `aaa` an
    # unpoliced game is a breach, so a fixture claiming that bar has to say the lane ran.
    RULES = dict(spec_ran=True, spec_rules=3, spec_failed=0, spec_unevidenced=0,
                 spec_path=".gamebuilder/spec/main.json", spec_seed=20261201,
                 spec_summary="3/3 held on 12 seeded trial(s)")
    PLAY = dict(playtest_ran=True, playtest_ok=True,
                playtest_path=".gamebuilder/playtest/main.json",
                playtest_summary="60 frames, hit-stop 66ms, shake peak 0.32, 1 sfx")

    def test_an_unreviewed_frame_blocks_the_aaa_bar_and_is_a_note_at_slice(self):
        sc = QualityBar("aaa").assess(self.GREEN)
        self.assertFalse(sc.ok)
        self.assertTrue(any("never been reviewed" in b for b in sc.breaches), sc.breaches)
        sc2 = QualityBar("slice").assess(self.GREEN, feature_visual=True)
        self.assertTrue(sc2.ok, sc2.breaches)
        self.assertTrue(any("never been reviewed" in n for n in sc2.notes), sc2.notes)

    def test_a_review_that_saw_a_black_frame_blocks_at_every_bar(self):
        """The one case where looking produced an answer we must obey — at slice too."""
        for bar in ("slice", "aaa"):
            sc = QualityBar(bar).assess(replace_ev(self.GREEN, frame_reviewed=True,
                                                   frame_blank=True, frame_severity="blocking"))
            self.assertFalse(sc.ok, f"{bar} accepted a frame nobody could see")
            self.assertTrue(any("blank/black" in b for b in sc.breaches), sc.breaches)

    def test_a_reviewed_clean_frame_clears_the_visual_gates_at_aaa(self):
        # The AAA facts a real feature carries: an audit that ran, and materials that are authored
        # rather than flat-coloured. Before `core/assets.py` existed this bar passed without either.
        ev = replace_ev(self.GREEN, frame_reviewed=True, frame_severity="ok", fps=60.0,
                        frame_ms=16.0, draw_calls=1200.0,
                        asset_audit_ran=True, asset_audit_ok=True, materials=3, pbr_materials=3,
                        tris_total=48_000, tris_max=12_000, texture_mp_total=4.0,
                        **QualityGateTests.LIT, **QualityGateTests.PLAY, **QualityGateTests.RULES)
        sc = QualityBar("aaa").assess(ev)
        self.assertTrue(sc.ok, sc.breaches)
        self.assertIn("frame-reviewed", sc.passed)
        self.assertIn("asset-budget", sc.passed)
        self.assertIn("asset-hygiene", sc.passed)

    def test_the_aaa_bar_no_longer_passes_a_feature_nobody_measured_the_art_budget_of(self):
        """The vacuous pass this gate exists to close: fps/frame/draw-calls were all satisfied while
        nothing had ever counted a triangle or a texture, so a 2M-tri prop shipped green."""
        ev = replace_ev(self.GREEN, frame_reviewed=True, frame_severity="ok", fps=60.0,
                        frame_ms=16.0, draw_calls=1200.0)
        sc = QualityBar("aaa").assess(ev)
        self.assertFalse(sc.ok)
        self.assertTrue(any("asset budget was never measured" in b for b in sc.breaches), sc.breaches)

    def test_untextured_materials_are_placeholder_art_not_a_look(self):
        ev = replace_ev(self.GREEN, frame_reviewed=True, frame_severity="ok", fps=60.0,
                        frame_ms=16.0, draw_calls=1200.0, asset_audit_ran=True,
                        asset_audit_ok=False, asset_breaches=["res/models/hero.glb: no textured PBR"],
                        materials=4, pbr_materials=1)
        sc = QualityBar("aaa").assess(ev)
        self.assertTrue(any("ship untextured" in b for b in sc.breaches), sc.breaches)

    def test_a_verdict_against_the_old_look_target_is_not_a_verdict_about_this_one(self):
        """Same discipline as the frame's sha256: the review must belong to the thing it gates."""
        base = dict(frame_reviewed=True, frame_severity="ok", fps=60.0, frame_ms=16.0,
                    draw_calls=1200.0, asset_audit_ran=True, asset_audit_ok=True,
                    materials=2, pbr_materials=2, target_expected="abc123abc123",
                    palette_ok=True, lighting_ok=True, readability_ok=True, polish=4,
                    **QualityGateTests.LIT, **QualityGateTests.PLAY, **QualityGateTests.RULES)
        stale = QualityBar("aaa").assess(replace_ev(self.GREEN, target_stamp="zzz000zzz000", **base))
        self.assertTrue(any("different look target" in b for b in stale.breaches), stale.breaches)
        current = QualityBar("aaa").assess(replace_ev(self.GREEN, target_stamp="abc123abc123", **base))
        self.assertTrue(current.ok, current.breaches)

    def test_a_frame_that_misses_the_target_fails_even_with_every_test_green(self):
        base = dict(frame_reviewed=True, frame_severity="ok", fps=60.0, frame_ms=16.0,
                    draw_calls=1200.0, asset_audit_ran=True, asset_audit_ok=True, materials=2,
                    pbr_materials=2, target_expected="abc123abc123", target_stamp="abc123abc123",
                    palette_ok=True, lighting_ok=True, readability_ok=True, polish=4,
                    **QualityGateTests.LIT, **QualityGateTests.PLAY)
        flat = QualityBar("aaa").assess(replace_ev(self.GREEN, **dict(base, lighting_ok=False)))
        self.assertTrue(any("flat-lit" in b for b in flat.breaches), flat.breaches)
        rough = QualityBar("aaa").assess(replace_ev(self.GREEN, **dict(base, polish=1)))
        self.assertTrue(any("polish 1/5" in b for b in rough.breaches), rough.breaches)
        unread = QualityBar("aaa").assess(replace_ev(self.GREEN, **dict(base, polish=None)))
        self.assertTrue(any("polish was never scored" in b for b in unread.breaches), unread.breaches)

    def test_a_feature_with_no_frame_owes_no_review(self):
        """No frame ⇒ the frame gate speaks; the review gate must not pile on for a frame that was
        never required (and would make a non-visual feature unshippable)."""
        sc = QualityBar("aaa").assess(replace_ev(self.GREEN, frame_path="", frame_bytes=0))
        self.assertIn("visual feature with no captured frame", sc.breaches)
        self.assertNotIn("frame-reviewed", [b.split(" ")[0] for b in sc.breaches])


def replace_ev(ev: Evidence, **kw) -> Evidence:
    from dataclasses import replace
    return replace(ev, **kw)


# ------------------------------------------------------------------ prompts -
class ArtDirectionTests(unittest.TestCase):
    def test_only_the_art_direction_section_is_quoted(self):
        gdd = ("# GDD\n\n## Core Loop\njump\n\n## Art Direction\nneon magenta, no fog\n\n"
               "## Audio\nchiptune\n")
        self.assertEqual(art_direction_from(gdd), "neon magenta, no fog")
        self.assertEqual(art_direction_from(""), "")
        self.assertEqual(art_direction_from("## Core Loop\njump\n"), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
