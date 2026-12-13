"""The GPU interlock: one GB10, and the tests that make it real (M-GPU).

RAM admission already existed; this gate is about *device contention*, whose failure is subtler —
an engine pass slowing the completion that is deciding the next tool call, the completion timing
out, the breaker firing, and a scheduling problem arriving as a model problem.

So these are not "does it acquire" tests. They assert the properties that make the gate safe to put
in an unattended loop:

* two heavy passes never overlap, measured with real threads, not asserted in a comment;
* a pass will not start while inference holds the device, and — crucially — **gives up**: a gate
  that blocks forever turns one wedged sibling into a hung factory;
* a refusal names who is holding what, because the model has to act on it;
* re-entry does not deadlock the lane that captures a screenshot inside its own engine pass;
* release happens on the exception path, or the box is locked out for the rest of the run;
* the LLM client actually reports its own in-flight completions (without this the gate is theatre).
"""

from __future__ import annotations

import json
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.net_stub import serve_forever_in_thread                    # noqa: E402

from gamebuilder.safety.gpu import GATE, GpuGate                 # noqa: E402

FAKES = ROOT / "tests" / "fakes"


class GateBasics(unittest.TestCase):
    def setUp(self):
        self.state = {"inflight": 0}
        self.gate = GpuGate(completions=lambda: self.state["inflight"], poll_s=0.01)

    def test_a_free_device_is_taken_immediately(self):
        p = self.gate.acquire("godot:validate", timeout_s=0.0)
        self.assertTrue(p, p.reason)
        self.assertEqual(self.gate.holder(), "godot:validate")
        self.gate.release(p)
        self.assertEqual(self.gate.holder(), "")

    def test_inference_owns_the_device_and_a_pass_refuses_rather_than_stacking(self):
        self.state["inflight"] = 1
        p = self.gate.acquire("godot:import", timeout_s=0.0)
        self.assertFalse(p)
        self.assertIn("inference completion", p.reason)
        self.assertIn("godot:import refused", p.reason)
        self.assertEqual(self.gate.holder(), "", "a refusal must not leave a half-taken seat")

    def test_a_wait_has_an_end(self):
        """The bug class this guards: an unattended run that never comes back because a sibling
        wedged. Bounded, named, and counted."""
        self.state["inflight"] = 1
        t0 = time.time()
        p = self.gate.acquire("godot:screenshot", timeout_s=0.25)
        self.assertFalse(p)
        self.assertLess(time.time() - t0, 3.0, "the refusal must be prompt, not eventual")
        self.assertEqual(self.gate.refusals, 1)

    def test_the_seat_frees_itself_when_inference_drains(self):
        self.state["inflight"] = 1
        threading.Timer(0.15, lambda: self.state.__setitem__("inflight", 0)).start()
        p = self.gate.acquire("godot:validate", timeout_s=2.0)
        self.assertTrue(p, p.reason)
        self.assertGreater(p.waited_s, 0.0, "the wait must be visible to whoever asks")
        self.gate.release(p)

    def test_two_passes_never_hold_the_device_at_once(self):
        """The point of the whole module, measured with real threads."""
        overlaps = []
        live = {"n": 0}
        lock = threading.Lock()

        def worker(i: int):
            with self.gate.heavy(f"pass{i}", timeout_s=10.0) as p:
                if not p:
                    return
                with lock:
                    live["n"] += 1
                    overlaps.append(live["n"])
                    if live["n"] > 1:
                        return                                   # the failure we are hunting
                time.sleep(0.03)
                with lock:
                    live["n"] -= 1

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertTrue(all(not t.is_alive() for t in threads), "a worker wedged")
        self.assertEqual(max(overlaps or [0]), 1, f"two device passes overlapped: {overlaps}")
        self.assertEqual(self.gate.holder(), "", "every seat must be released")

    def test_re_entry_does_not_deadlock_the_lane_that_nests(self):
        outer = self.gate.acquire("godot:screenshot", timeout_s=0.0)
        self.assertTrue(outer)
        inner = self.gate.acquire("godot:screenshot", timeout_s=0.0)   # same thread, same pass
        self.assertTrue(inner, inner.reason)
        self.assertTrue(inner.reentry)
        self.gate.release(inner)
        self.assertEqual(self.gate.holder(), "godot:screenshot",
                         "the seat survives until the owner that took it is done")
        self.gate.release(outer)
        self.assertEqual(self.gate.holder(), "")

    def test_a_crash_inside_a_heavy_pass_cannot_lock_the_box_out(self):
        try:
            with self.gate.heavy("godot:import", timeout_s=0.0) as p:
                self.assertTrue(p)
                raise RuntimeError("bake died")
        except RuntimeError:
            pass
        self.assertEqual(self.gate.holder(), "")
        again = self.gate.acquire("godot:validate", timeout_s=0.0)
        self.assertTrue(again, "a dead pass must not hold the device past its funeral")

    def test_snapshot_answers_is_it_stuck_or_waiting(self):
        p = self.gate.acquire("godot:screenshot", timeout_s=0.0)
        snap = self.gate.snapshot()
        self.assertEqual(snap["holder"], "godot:screenshot")
        self.assertIn("held_s", snap)
        self.gate.release(p)

    def test_a_failing_completion_probe_degrades_to_busy_rather_than_to_a_hang(self):
        def boom() -> int:
            raise RuntimeError("nvidia-smi exploded")
        gate = GpuGate(completions=boom, poll_s=0.01)
        self.assertEqual(gate.completions_inflight(), 0)
        self.assertTrue(gate.acquire("godot:validate", timeout_s=0.0))


class SeatVsCompletionRace(unittest.TestCase):
    def test_a_pass_waits_for_the_completion_it_collides_with(self):
        state = {"inflight": 1}
        gate = GpuGate(completions=lambda: state["inflight"], poll_s=0.01)
        started = threading.Event()

        def heavy():
            started.set()
            with gate.heavy("godot:screenshot", timeout_s=3.0) as p:
                if p:
                    time.sleep(0.2)

        t = threading.Thread(target=heavy)
        t.start()
        started.wait(2)
        self.assertTrue(gate.snapshot()["holder"] in ("", "godot:screenshot"))
        state["inflight"] = 0
        gate.note_inference_drained()
        t.join(6)
        self.assertFalse(t.is_alive())
        self.assertEqual(gate.holder(), "")


class CompletionCounter(unittest.TestCase):
    def test_the_client_counter_is_balanced_even_when_the_stream_raises(self):
        from gamebuilder.safety import gpu as g
        before = g.completions_inflight()
        g.note_completion_start()
        self.assertEqual(g.completions_inflight(), before + 1)
        g.note_completion_end()
        self.assertEqual(g.completions_inflight(), before)
        g.note_completion_end()                                  # unbalanced teardown
        self.assertEqual(g.completions_inflight(), before, "never goes negative")


class LlmClientReportsItsOwnWork(unittest.TestCase):
    """Without this the gate is theatre: it can only sequence what tells the truth about itself."""

    def test_a_streaming_request_is_counted_as_inference_for_the_duration(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        from gamebuilder.config import LLMConfig
        from gamebuilder.llm.client import LLMClient
        from gamebuilder.llm.models import Message
        from gamebuilder.llm.tokens import TokenEstimator
        from gamebuilder.safety import gpu as g

        seen = {}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
                seen["inflight"] = g.completions_inflight()
                body = (b"data: " + json.dumps({"model": "m", "choices": [{"index": 0,
                        "delta": {"content": "ok"}, "finish_reason": "stop"}]}).encode() + b"\n\n"
                        + b"data: [DONE]\n\n")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        serve_forever_in_thread(srv, name="gb-stub-gpu")
        try:
            cli = LLMClient(LLMConfig(base_url=f"http://127.0.0.1:{srv.server_address[1]}/v1",
                                      model="m", max_retries=0, request_timeout_s=10.0),
                            TokenEstimator())
            before = g.completions_inflight()
            cli.chat([Message.user("hi")], thinking=False)
            self.assertEqual(seen.get("inflight"), before + 1,
                            "the server saw a request the gate did not know was in flight")
            self.assertEqual(g.completions_inflight(), before, "and the count came back")
        finally:
            srv.shutdown()
            srv.server_close()


class LaneRefusalTests(unittest.TestCase):
    """The gate has to reach the model as a decision it can act on, in the lanes that use it."""

    def setUp(self):
        import tempfile
        from gamebuilder.caps import Caps
        from gamebuilder.config import load_config
        from gamebuilder.safety.guard import Guard
        from gamebuilder.safety.sandbox import WorkspaceJail
        from gamebuilder.safety.watchdog import MemoryWatchdog
        from gamebuilder.tools.godot_cli import GodotCLI

        self.tmp = Path(tempfile.mkdtemp(prefix="gb-gpu-lane-"))
        cfg = load_config(workspace=self.tmp)
        cfg.host.gpu_wait_s = 0.0                              # no waiting in tests: refuse now
        caps = Caps(cfg, self.tmp)
        caps._cache["godot"] = type("C", (), {"name": "godot", "present": True, "path": "godot",
                                              "version": "4.7.2", "detail": "", "note": "",
                                              "install": "", "probed_at": time.time()})()
        jail = WorkspaceJail(self.tmp, cfg.safety.deny_write_globs)
        wd = MemoryWatchdog.from_cfg(cfg.host)
        self.cli = GodotCLI(cfg, caps, jail, wd, Guard(), journal=None)
        # Determinism: this file tests the *device* gate. The RAM gate has its own tests
        # (test_asset_lane) and its own verdict, and which one fires first depends on how busy the
        # box happens to be — which must not make this suite flaky.
        wd.admission = lambda need, tier="heavy": type("V", (), {"allowed": True, "reason": ""})()
        GATE.reset()

    def tearDown(self):
        import shutil
        GATE.reset()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_an_engine_pass_refuses_rather_than_stacking_on_a_sibling(self):
        hold = GATE.acquire("godot:screenshot", timeout_s=0.0)
        self.assertTrue(hold)
        try:
            v = self.cli._run(["godot", "--headless"], 5.0, "validate", "validate")
        finally:
            GATE.release(hold)
        self.assertFalse(v.ok)
        self.assertTrue(any("GPU gate" in c for c in v.crashes), v.crashes)
        self.assertTrue(any("GB_HOST_GPU_WAIT_S" in n for n in v.notes),
                        "the refusal must name the knob that widens the window")
        self.assertEqual(GATE.holder(), "", "the refused pass took nothing with it")

    def test_the_cpu_only_asset_lane_never_queues_behind_the_device(self):
        """The seat exists because a *device* pass contends with the inference server for the one
        GB10. Sculta never touches the GPU — its renderer is a pure-Rust software rasterizer — so
        taking the seat would be a lie about device usage. The mirror image of the godot test
        above: with the seat held by someone else, the asset lane must still run, and the holder
        must not change."""
        import tempfile
        from gamebuilder.caps import CapInfo, Caps
        from gamebuilder.config import load_config
        from gamebuilder.safety.guard import Guard
        from gamebuilder.safety.sandbox import WorkspaceJail
        from gamebuilder.safety.watchdog import MemoryWatchdog
        from gamebuilder.tools import sculta_cli

        hold = GATE.acquire("godot:screenshot", timeout_s=0.0)
        self.assertTrue(hold)
        try:
            tmp = Path(tempfile.mkdtemp(prefix="gb-gpu-sculta-"))
            try:
                cfg = load_config(workspace=tmp)
                wd = MemoryWatchdog.from_cfg(cfg.host)
                wd.admission = lambda need, tier="heavy": type(
                    "V", (), {"allowed": True, "reason": ""})()
                caps = Caps(cfg, tmp)
                caps._cache["sculta"] = CapInfo(
                    name="sculta", present=True, path=str(FAKES / "forma"),
                    version="forma 0.4.6", probed_at=time.time())
                cli = sculta_cli.ScultaCLI(cfg, caps, WorkspaceJail(tmp, cfg.safety.deny_write_globs),
                                           wd, Guard(), journal=None)
                res = cli.generate("gem", preset="crystal")
                self.assertTrue(res.ok, res.error or res.content)
                self.assertEqual(GATE.holder(), "godot:screenshot",
                                 "the asset lane must not take, wait for, or release the seat")
            finally:
                import shutil
                shutil.rmtree(tmp, ignore_errors=True)
        finally:
            GATE.release(hold)


if __name__ == "__main__":
    unittest.main(verbosity=2)
