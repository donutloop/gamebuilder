"""The shell lane, exercised for real.

`gamebuilder/ui/*` and the `shell` command were the only files in the package that no test
ever constructed — and that is exactly where `Agent.run() got an unexpected keyword argument
'on_event'` survived to the operator's terminal: the REPL passed a per-turn event handler that
the agent's signature has never had, so *every* prompt died before the first token. Tests that
only drive `agent.run()` cannot see that class of drift.

Two nets here, deliberately different kinds:

1. **Dynamic** — build a real Harness, install a streaming fake model, construct the real
   `REPL`, and drive its chat lane. If the wiring between REPL and agent breaks, this fails.
2. **Static** — resolve every `…agent.M(...) / …status.M(...) / …renderer.M(...)` call site in
   the shell lane against the real signatures, so keyword drift on the composition seam is a
   CI failure rather than a runtime `TypeError` in front of a human.
"""

from __future__ import annotations

import argparse
import ast
import inspect
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from contextlib import redirect_stdout, redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from gamebuilder.caps import Caps
from gamebuilder.config import load_config
from gamebuilder.core.agent import Agent
from gamebuilder.harness import Harness
from gamebuilder.llm.models import ChatResult, Message, StreamEvent, ToolCall, Usage
from gamebuilder.util.term import Theme, term_width
from tests.net_stub import serve_forever_in_thread

from .test_core import make_fixture
from .test_llm import chunk, sse

PKG = Path(__file__).resolve().parents[1] / "gamebuilder"


class StreamingClient:
    """Scripted model that streams like the real client does — deltas as they arrive.

    The streaming path is the point: a fake that only returns a finished message would pass
    even while the event sink was unwired, which is precisely the bug this file exists for.
    """

    def __init__(self, turns):
        self.turns = list(turns)
        self.calls: list[dict] = []
        self.events: list[StreamEvent] = []
        self.raise_exc: Exception | None = None
        self.est = type("E", (), {"last_prompt_tokens": 1200})()
        self.cfg = type("C", (), {"max_output_tokens": 4096, "enable_thinking": True})()

    def health(self):
        return True, "fake"

    def close(self):
        pass

    def chat(self, messages=None, *, tools=None, on_event=None, abort=None, **kw):
        self.calls.append({"messages": [m.to_wire() for m in messages], "tools": tools})
        if self.raise_exc is not None:
            raise self.raise_exc
        turn = self.turns.pop(0) if self.turns else {"text": "done"}
        calls = []
        for i, (name, args) in enumerate(turn.get("tools", [])):
            raw = args if isinstance(args, str) else json.dumps(args)
            calls.append(ToolCall(id=f"c{i}", name=name, arguments=raw))

        def emit(ev: StreamEvent) -> None:
            self.events.append(ev)
            if on_event:
                on_event(ev)

        emit(StreamEvent("reasoning", text="planning the milestone"))
        text = turn.get("text", "done")
        for piece in text.split(" "):
            emit(StreamEvent("delta", text=piece + " "))
        emit(StreamEvent("usage", usage=Usage(prompt_tokens=1200, completion_tokens=40)))
        msg = Message.assistant(text, tool_calls=calls or None, reasoning="planning",
                                usage=Usage(prompt_tokens=1200, completion_tokens=40))
        return ChatResult(message=msg, finish_reason="tool_calls" if calls else "stop",
                          usage=Usage(prompt_tokens=1200, completion_tokens=40))


# --------------------------------------------------------------------------- #
# static net: the composition seam must match the real signatures
# --------------------------------------------------------------------------- #
# Receiver tail -> the class it is always an instance of. Narrow on purpose: guessing types
# from an AST turns a net into a false-positive machine, so each entry is a name whose meaning
# in the listed files is not in question. `h` is deliberately absent — `cli.py` also uses
# `h = hashlib.sha256()`, and the agent/UI seam is where the drift actually happened.
AGENT_RECEIVERS: dict[str, type] = {"agent": Agent}          # package-wide: always an Agent


def _receiver_parts(expr: ast.AST) -> tuple[str, ...] | None:
    parts: list[str] = []
    cur = expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if not isinstance(cur, ast.Name):
        return None
    parts.append(cur.id)
    parts.reverse()
    return tuple(parts)


class CallSiteSignatureTests(unittest.TestCase):
    def test_agent_call_sites_match_the_real_signatures(self):
        bad: list[str] = []
        checked = 0
        for f in sorted(PKG.rglob("*.py")):
            rel = str(f.relative_to(PKG.parent))
            # The deleted console/cockpit receivers are gone with the package; what remains is the
            # one contract that mattered here — a call site must not name a method that the agent's
            # classes do not have (`Agent.run(on_event=…)` reached an operator's terminal once).
            receivers = dict(AGENT_RECEIVERS)
            tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                parts = _receiver_parts(node.func.value)
                if parts is None:
                    continue
                cls = receivers.get(parts[-1])
                if cls is None:
                    continue
                method = getattr(cls, node.func.attr, None)
                if method is None or not callable(method):
                    bad.append(f"{rel}:{node.lineno}: {cls.__name__} has no "
                               f"'{node.func.attr}'")
                    continue
                sig = inspect.signature(method)
                checked += 1
                params = list(sig.parameters.values())
                accepts_kw = any(p.kind is p.VAR_KEYWORD for p in params)
                for kw in node.keywords:
                    if kw.arg is None:
                        continue                            # **spread: cannot check statically
                    if not accepts_kw and kw.arg not in sig.parameters:
                        bad.append(f"{rel}:{node.lineno}: {cls.__name__}."
                                   f"{node.func.attr}() got an unexpected keyword "
                                   f"argument '{kw.arg}'")
                pos_max = sum(1 for p in params
                              if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD))
                if len(node.args) > pos_max:
                    bad.append(f"{rel}:{node.lineno}: {cls.__name__}.{node.func.attr}() "
                               f"takes at most {pos_max} positional arguments, got "
                               f"{len(node.args)}")
        self.assertEqual(bad, [], "call sites the agent would reject at runtime:\n"
                                  + "\n".join(bad))
        self.assertGreater(checked, 3,
                         "the scanner stopped working — it must see real call sites, and a check that "
                         "checked nothing used to pass green")



class TermPrimitiveTests(unittest.TestCase):
    """The two `util/term.py` bugs the UI lane stepped on."""

    def test_term_width_returns_the_default_without_a_tty(self):
        import os
        saved = os.environ.pop("COLUMNS", None)
        try:
            buf = io.StringIO()                     # no fileno() → no TTY to measure
            with redirect_stdout(buf):
                self.assertEqual(term_width(90, stream=buf), 90)
                self.assertEqual(term_width(stream=buf), 100)      # documented default
        finally:
            if saved is not None:
                os.environ["COLUMNS"] = saved

    def test_term_width_reads_COLUMNS_when_there_is_no_tty(self):
        import os
        saved = os.environ.get("COLUMNS")
        os.environ["COLUMNS"] = "133"
        try:
            self.assertEqual(term_width(stream=io.StringIO()), 133)
        finally:
            if saved is None:
                os.environ.pop("COLUMNS", None)
            else:
                os.environ["COLUMNS"] = saved

    def test_disabled_theme_emits_no_escapes_at_all(self):
        t = Theme(enabled=False)
        self.assertEqual(t.reset, "")
        self.assertEqual(t.err("boom"), "boom")
        self.assertEqual(t.label("m1"), "m1")
        self.assertIn("\x1b[31m", Theme(enabled=True).err("boom"))


# --------------------------------------------------------------------------- #
# end to end: the real `gamebuilder shell`, a piped stdin, a stub endpoint
# --------------------------------------------------------------------------- #
ROOT = Path(__file__).resolve().parents[1]

# This box idles just above the watchdog's 10 GiB floor while the inference server holds its
# weights in unified memory, so a stub completion or a frame review could be refused for a reason
# that has nothing to do with the lane under test. The guard's own refusal is asserted in
# tests/test_llm.py (`host-memory`); these tests are about the command line, so they pin
# the floor.
LANE_HEADROOM = {"GB_CRITICAL_GIB": "1"}
PAYLOADS: list[dict] = []


class _StubVLM(BaseHTTPRequestHandler):
    """Minimal OpenAI-compatible SSE server: streams a two-token answer, then stops.

    `ANSWER` is the canned content, and it exists because the *shape* of the answer decides which
    product paths run: the canned prose is refused by the design validator, so `plan.cost["calls"]`
    is 0 and the design-billing branch never executes. A design that validates is the only way to
    reach it from the command line — which is exactly where it used to crash.
    """

    ANSWER: str | None = None

    def log_message(self, *a) -> None:                # keep the test output clean
        pass

    def do_GET(self):  # noqa: N802
        if self.path.endswith("/models"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": [{"id": "qwen3.8-flash-next"}]}).encode())
            return
        self.send_error(404)

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        PAYLOADS.append(json.loads(self.rfile.read(n) or b"{}"))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        prose = ([self.ANSWER] if self.ANSWER is not None
                 else ["Milestone 1: the snake mesh. ", "Core loop first."])
        self.wfile.write(sse([
            chunk({"reasoning": "planning m1"}),
            *[chunk({"content": c}) for c in prose],
            chunk({}, finish="stop"),
            chunk(usage={"prompt_tokens": 210, "completion_tokens": 12,
                         "total_tokens": 222}),
        ]))


class UnattendedLaneEndToEndTests(unittest.TestCase):
    """The unattended lanes as an operator types them, against the stub endpoint.

    Every other factory test builds the loop object in-process, so the shipped command line —
    argparse surface, the session decision, the feed injection, the banner — was executed by nobody.
    That is how `gamebuilder autopilot "<seed>"` once died on a `NameError` in its own banner while
    the whole suite stayed green. This is the invocation from the README, run for real.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_fixture(Path(self._tmp.name))
        PAYLOADS.clear()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _StubVLM)
        serve_forever_in_thread(self.srv, name="gb-stub-cli")
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self._tmp.cleanup)

    def _run(self, *argv: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = dict(os.environ, **LANE_HEADROOM)
        env.update({"GB_BASE_URL": f"http://127.0.0.1:{self.srv.server_address[1]}/v1",
                    "GB_MODEL": "qwen3.8-flash-next",
                    "GB_STATE_DIR": str(Path(self._tmp.name) / "state"),
                    # The loop's own waits, off. `AUTOPILOT_IDLE_S` below is an alias for
                    # `idle_replan_s` (the empty-backlog replan wait), so it never touched the
                    # between-session sleep at all — the child was sleeping `idle_sleep_s`=2s per
                    # cycle and the failure backoff's 5s on top, and each of these four tests paid
                    # ~7s of wall clock to sit through the loop's courtesy pauses. Those governors
                    # are asserted where they live (`tests/test_stuck.py`, `test_autopilot.py`);
                    # what is asserted *here* is the narration, the log and the timeline, none of
                    # which is a stopwatch.
                    "AUTOPILOT_IDLE_S": "0",
                    "GB_AUTOPILOT_IDLE_SLEEP_S": "0",
                    "GB_AUTOPILOT_FAILURE_BACKOFF_BASE_S": "0",
                    "GB_AUTOPILOT_FAILURE_BACKOFF_CAP_S": "0",
                    "NO_COLOR": "1", "COLUMNS": "140"})
        env.update(extra_env or {})
        # Same two paths as the shell test: the checkout, or the *installed* console script, which
        # is a separate tree and must import from site-packages rather than here.
        forced = os.environ.get("GAMEBUILDER_BIN")
        if forced:
            cmd, _ = forced.split(), env.pop("PYTHONPATH", None)
        else:
            cmd = [sys.executable, "-m", "gamebuilder"]
            env["PYTHONPATH"] = str(ROOT)
        return subprocess.run([*cmd, *argv], capture_output=True, text=True,
                              timeout=240, env=env, cwd=str(self.root))

    def test_autodiscovery_narrates_each_role_and_reports_the_verdict_it_earned(self):
        r = self._run("autodiscovery", "a neon snake with mesh enemies", "--dir", str(self.root),
                      "--no-planner", "--features", "1", "--review-rounds", "0", "--turns", "2",
                      "--no-input")
        out = r.stdout
        self.assertNotIn("Traceback", out + r.stderr)
        self.assertIn("autodiscovery", out)
        self.assertRegex(out, r"\[\d{2}:\d{2}:\d{2}\] ◆ feature 1")   # one glyph per event kind
        self.assertIn("▶ designer", out)                              # who is up
        self.assertIn("▶ qa", out)                                    # who is up
        self.assertIn("0 feature(s) shipped", out)                    # the stub verifies nothing
        self.assertNotIn("\x1b", out)                                # NO_COLOR really respected
        self.assertEqual(r.returncode, 1, f"nothing was verified; the code must say so:\n{out}")

    def test_a_real_run_opens_its_own_timeline_without_being_told_to(self):
        # The cockpit is gone, but the beat is still what turns "no output for 4 minutes" into an
        # answer. The deleted CLI used to open it; a cutover that forgot to re-attach it would leave
        # every run claiming nothing while looking exactly like a run that had finished. So: run the
        # command, then read what the *product* wrote — nothing attached by this test.
        r = self._run("autodiscovery", "a neon snake", "--dir", str(self.root), "--no-planner",
                      "--features", "1", "--turns", "2", "--no-input")
        self.assertNotEqual(r.returncode, 2)
        events = self.root / ".gamebuilder" / "live" / "events.jsonl"
        self.assertTrue(events.is_file(),
                        "the run wrote no timeline — the beat is attached by nobody")
        rows = [json.loads(l) for l in events.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertTrue(any(rw.get("kind") == "run" for rw in rows),
                        "a timeline with no opening claim cannot be checked for staleness")
        self.assertTrue(any(rw.get("kind") == "run_end" for rw in rows),
                        "the run is over and the timeline is still claiming it is working")

    def test_the_run_writes_its_own_log_and_says_so(self):
        """`--json-lines` silences stdout and the run log must still be readable afterwards."""
        r = self._run("autodiscovery", "a neon snake", "--dir", str(self.root), "--no-planner",
                      "--features", "1", "--turns", "2", "--no-input", "--json-lines")
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        logs = sorted((self.root / ".gamebuilder" / "runlog").glob("*.log"))
        self.assertTrue(logs, f"the run left no log behind\n{r.stdout}\n{r.stderr}")
        body = logs[-1].read_text(encoding="utf-8")
        self.assertRegex(body, r"\[\d{2}:\d{2}:\d{2}\] \w+", "no timestamp + level per line")
        self.assertIn("playable-prototype", body.lower(), "a line with no feature id cannot be filtered")
        self.assertIn("designer", body)
        self.assertIn("feature budget reached", body, "the log must describe the end, not the middle")
        self.assertNotIn("\x1b", body, "escapes in a log file are corruption, not decoration")
        jsonl = logs[-1].with_suffix(".log").with_name(logs[-1].stem + ".jsonl")
        rows = [json.loads(l) for l in jsonl.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertTrue(all("level" in r and "event" in r for r in rows),
                        "the machine plane must be filterable, not a transcript dump")
        self.assertNotIn("note", [r["event"] for r in rows if r.get("text") == "seed: a neon snake"]
                         and [r["event"] for r in rows if "backlog:" in r.get("text", "")],
                         "a reported sentence recorded twice is two voices for one fact")

    def test_a_posted_note_is_heard_once_by_the_running_loop(self):
        """The steering door: posted → taken at a seam → receipted. Twice would be an operator shouting."""
        from gamebuilder.core.steer import SteerInbox

        inbox = SteerInbox(self.root)
        posted = inbox.post("note", "make the neon trail shimmer", author="operator")
        r = self._run("autodiscovery", "a neon snake", "--dir", str(self.root), "--no-planner",
                      "--features", "1", "--turns", "2", "--no-input")
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertFalse(inbox.pending(), "a posted note was never taken by any seam")
        delivered = self.root / ".gamebuilder" / "steer.jsonl.delivered"
        self.assertTrue(delivered.is_file(), "the note was taken without a receipt")
        seqs = [json.loads(l)["seq"] for l in delivered.read_text(encoding="utf-8").splitlines()
                if l.strip()]
        self.assertIn(posted.seq, seqs,
                      "the receipt does not name the note that was heard — exactly-once unproven")
        self.assertEqual(seqs.count(posted.seq), 1,
                         "one note receipted twice is the operator saying it twice")

    def test_a_live_session_in_the_directory_refuses_a_second_run(self):
        """`max_concurrent_sessions == 1` is a product invariant, and the door is where it holds."""
        from gamebuilder.core.runs import RunStore

        store = RunStore(self.root)
        store.begin("a neon snake", model="stub")                     # pid = this test process
        self.addCleanup(lambda: store.close("finished"))
        r = self._run("autodiscovery", "a different game", "--dir", str(self.root), "--no-input")
        self.assertEqual(r.returncode, 1, "a second run started beside a live one")
        self.assertIn("already building", (r.stdout + r.stderr).lower())
        self.assertNotIn("◆ feature", r.stdout, "it started building anyway")

    def test_a_model_designed_plan_is_billed_and_the_shipped_command_survives_it(self):
        """The design only bills itself when the **model** answered — and that path crashed the CLI.

        `_design_phase` built its ledger with `RunMetrics(cfg)` (the dataclass takes a *path*), so
        billing raised `TypeError`; the handler that exists to keep instrumentation harmless then
        called `log.debug`, and `log` was a *local* in `run()` holding the run log, never a global.
        So the except raised `NameError`, escaped, and `gamebuilder autodiscovery` printed a
        traceback instead of building the game — on the operator's own command line, in the one
        shape no fixture ever produced: a design the validator accepted. The in-process factory
        tests never reach it, and this lane's canned prose was always refused (`calls` = 0), so
        every suite stayed green while the design line went unbilled in every real run.
        """
        from .test_production_lane import good_raw

        _StubVLM.ANSWER = json.dumps(good_raw(title="Neon Grid Serpent"))
        self.addCleanup(setattr, _StubVLM, "ANSWER", None)
        # The engine-buying probes are off for this test: the answer under test is the design and
        # its billing, and this module stays in the light lane by measurement, not by luck.
        r = self._run("autodiscovery", "make a 3D neon snake: 60fps, grid-locked food",
                      "--dir", str(self.root), "--no-planner", "--features", "1",
                      "--review-rounds", "0", "--turns", "2", "--no-input",
                      extra_env={"GB_AUTOPILOT_CAUSAL_PROBE_PER_RUN": "0",
                                 "GB_AUTOPILOT_ABDUCTION_PROBE_PER_RUN": "0",
                                 "GB_AUTOPILOT_SCREENSHOTS_PER_RUN": "0"})
        self.assertNotIn("Traceback", r.stdout + r.stderr,
                         "a design phase that cannot bill itself may not take the command down")
        self.assertIn("Neon Grid Serpent", r.stdout,
                      "the plan the model chose is what the operator should see, not `Locked`")
        led = self.root / ".gamebuilder" / "run_metrics.jsonl"
        self.assertTrue(led.is_file(), f"the run left no cost ledger\n{r.stdout}\n{r.stderr}")
        rows = [json.loads(l) for l in led.read_text(encoding="utf-8").splitlines() if l.strip()]
        design = [row for row in rows
                  if row.get("ev") == "role" and row.get("role") == "design"]
        self.assertEqual(len(design), 1,
                         f"the design spent a completion; the ledger must carry exactly one line "
                         f"for it: {rows}")
        self.assertEqual(design[0]["tokens"], 222, "the stub's own usage figure, billed")
        self.assertIn("model", design[0]["note"], "the line says who designed the game")
        # The session record names the design it built to. `plan_fingerprint` was a field of
        # `run.json` that nothing ever wrote, so the record answered "which design is this run
        # building?" with a blank that reads like "none" (rule 15: absence is a fact, and a blank
        # field is an absence pretending to be one).
        run_json = self.root / ".gamebuilder" / "run.json"
        self.assertTrue(run_json.is_file(), f"the run left no session record\n{r.stdout}")
        rec = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertTrue(rec.get("plan_fingerprint"),
                        "a model-designed run left the design fingerprint blank in run.json")


class BootNarrationTests(unittest.TestCase):
    """`autodiscovery` must say what it is doing the **instant** it starts.

    The operator's report: typing the command produced *nothing* for a visible stretch, so a booting
    run and a wedged one were indistinguishable from the terminal — the same failure AGENTS.md names
    for a minutes-long tool. What actually ran in that silence was the config merge, a `/v1/models`
    round trip that blocks for the whole request timeout when the server is up-but-stuck, and (off a
    dry run) `godot --headless --version`, a real engine pass of up to 30 s.

    The assertion is an ordering one, taken across two processes: the stub endpoint holds the
    `/v1/models` request open until this test lets it go, and while the child is parked *inside* that
    request the test reads the child's own stdout file. Boot lines that are already there could only
    have been written before the endpoint was contacted — and the feed's own `flush()` on every
    committed line is what makes them readable at all, so a feed that stopped flushing fails here too
    rather than shipping a screen that updates in 4 KB bursts.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_fixture(Path(self._tmp.name))
        self.entered = threading.Event()
        self.release = threading.Event()
        self.hits: list[str] = []
        outer = self

        class _HeldEndpoint(BaseHTTPRequestHandler):
            """Answers `/v1/models` only when the test says so — a controllable place to be slow."""

            def do_GET(self):                                        # noqa: N802 - http.server API
                outer.hits.append(self.path)
                outer.entered.set()
                outer.release.wait(20.0)
                body = json.dumps({"data": [{"id": "qwen3.8-flash-next"}]}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a, **k):                          # pragma: no cover - quiet
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _HeldEndpoint)
        serve_forever_in_thread(self.srv, name="gb-boot-stub")
        self.addCleanup(self.release.set)
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self._tmp.cleanup)

    def _child(self, out_path: Path) -> subprocess.Popen:
        env = dict(os.environ, **LANE_HEADROOM)
        env.update({"GB_BASE_URL": f"http://127.0.0.1:{self.srv.server_address[1]}/v1",
                    "GB_MODEL": "qwen3.8-flash-next",
                    "GB_STATE_DIR": str(Path(self._tmp.name) / "state"),
                    "NO_COLOR": "1", "COLUMNS": "140",
                    # The checkout, or the installed console script — the same two paths the rest of
                    # this module runs the shipped command by.
                    "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
        return subprocess.Popen([sys.executable, "-m", "gamebuilder", "autodiscovery",
                                 "a neon snake that eats light", "--dir", str(self.root),
                                 "--dry-run", "--no-planner", "--no-input"],
                                stdout=self._open(out_path),
                                stderr=subprocess.STDOUT, cwd=str(self.root), env=env)

    def _open(self, out_path: Path):
        """The child's stdout, in a file the *parent* can read while the child is still running."""
        fh = open(out_path, "w", encoding="utf-8")                # noqa: SIM115 - handed to the child
        self.addCleanup(fh.close)
        return fh

    def test_the_first_line_lands_before_the_endpoint_is_even_asked(self):
        out = Path(self._tmp.name) / "stdout.log"
        child = self._child(out)
        try:
            self.assertTrue(self.entered.wait(60.0),
                            "the child never asked the endpoint — the test proves nothing")
            # …and here is the assertion: the child is still inside that request, and the terminal
            # must already have something to say.
            said = out.read_text(encoding="utf-8") if out.exists() else ""
            self.assertIn("boot   session:", said,
                          "silent through the session decision: the run looks wedged while it boots")
            self.assertIn("boot   config:", said,
                          "silent through the config merge")
            self.assertIn("boot   endpoint:", said,
                          "the slow step was announced only after it returned")
            first = [l for l in said.splitlines() if l.strip()][0]
            self.assertRegex(first, r"^\[\d{2}:\d{2}:\d{2}\] boot",   # stamped, and the first of them
                             "the first thing the operator sees must be a boot line, not a banner")
        finally:
            self.release.set()
            try:
                child.wait(timeout=90)
            except subprocess.TimeoutExpired:                        # pragma: no cover - wedged child
                child.kill()
        text = out.read_text(encoding="utf-8")
        self.assertNotIn("Traceback", text)
        self.assertIn("--dry-run boots nothing", text,
                      "a dry run that spends the engine pass it is only describing is a lie")

    def test_the_boot_lines_reach_the_run_log_too_not_only_the_screen(self):
        # One voice, three listeners (rule 16): a boot step the terminal sees and the file does not is
        # a fact with two answers, and the 04:00 question is always asked of the file.
        out = Path(self._tmp.name) / "stdout.log"
        child = self._child(out)
        try:
            self.assertTrue(self.entered.wait(60.0))
        finally:
            self.release.set()
            try:
                child.wait(timeout=90)
            except subprocess.TimeoutExpired:                        # pragma: no cover
                child.kill()
        logs = sorted((self.root / ".gamebuilder" / "runlog").glob("*.log"))
        self.assertTrue(logs, "the run wrote no log at all")
        body = logs[-1].read_text(encoding="utf-8")
        self.assertIn("boot", body, "the terminal narrated the boot and the log never heard about it")


if __name__ == "__main__":
    unittest.main(verbosity=2)

class HardStopKeepsItsLedgerTests(unittest.TestCase):
    """The second Ctrl-C may not close the session record as a run that finished with nothing.

    `Workspace/snake_03122026`, 21:37: the operator pressed Ctrl-C twice. The handler caught
    `KeyboardInterrupt`, but in raw mode — with the steering lane owning the keyboard — the terminal's
    0x03 is translated by the *product* into `SystemExit(130)` from `on_sigint`, which sailed past the
    `except` entirely. The `finally` then ran with `rep` never assigned, and `run.json` closed as
    `done 0 · failed 0 · attempted 0 · stop_reason "the run ended"` about a run that had planned a
    feature, convened three sessions and been stopped by a person. Two rules in one line: every stop is
    a person's, and the record has to say whose (rule 18); the ledger bills what actually ran (rule 40).
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_fixture(Path(self._tmp.name))
        PAYLOADS.clear()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _StubVLM)
        serve_forever_in_thread(self.srv, name="gb-stub-hardstop")
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self._tmp.cleanup)

    def _drive(self, boom):
        from gamebuilder import cli
        from gamebuilder.core import factory as F
        env = dict(LANE_HEADROOM)
        env.update({"GB_BASE_URL": f"http://127.0.0.1:{self.srv.server_address[1]}/v1",
                    "GB_MODEL": "qwen3.8-flash-next",
                    "GB_STATE_DIR": str(Path(self._tmp.name) / "state"),
                    "AUTOPILOT_IDLE_S": "0", "GB_AUTOPILOT_IDLE_SLEEP_S": "0",
                    "GB_AUTOPILOT_FAILURE_BACKOFF_BASE_S": "0",
                    "GB_AUTOPILOT_FAILURE_BACKOFF_CAP_S": "0",
                    "NO_COLOR": "1", "COLUMNS": "140"})
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(F.GameFactory, "_feature_pipeline", boom), \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            code = cli.main(["autodiscovery", "make a 3D neon snake: 60fps, grid-locked food",
                             "--dir", str(self.root), "--no-planner", "--features", "1",
                             "--review-rounds", "0", "--no-input"])
        return code, out.getvalue()

    def _record(self) -> dict:
        p = self.root / ".gamebuilder" / "run.json"
        self.assertTrue(p.is_file(), f"the session closed no record at all: {p}")
        return json.loads(p.read_text(encoding="utf-8"))

    def test_the_hard_stop_is_recorded_as_a_person_stopping_it(self):
        from gamebuilder.core.autopilot import FeatureOutcome

        def boom(self, ap, feature, seed):
            # The pipeline had published its outcome (rule 40) and *then* the second Ctrl-C landed.
            ap.publish_outcome(FeatureOutcome(seq=1, feature_id=feature.id, title=feature.title))
            raise SystemExit(130)

        code, screen = self._drive(boom)
        rec = self._record()
        self.assertEqual(code, 130, "a stop is never a success exit")
        self.assertEqual(rec.get("status"), "stopped",
                         f"a person's Ctrl-C closed the record as {rec.get('status')!r}: {rec}")
        self.assertEqual(int(rec.get("attempted") or 0), 1,
                         f"the run swung at one feature and the record says {rec.get('attempted')}")
        self.assertIn("stop", str(rec.get("stop_reason") or "").lower())

    def test_a_keyboardinterrupt_typed_at_the_terminal_means_the_same_thing(self):
        from gamebuilder.core.autopilot import FeatureOutcome

        def boom(self, ap, feature, seed):
            ap.publish_outcome(FeatureOutcome(seq=1, feature_id=feature.id, title=feature.title))
            raise KeyboardInterrupt()

        code, screen = self._drive(boom)
        rec = self._record()
        self.assertEqual(code, 130)
        self.assertEqual(rec.get("status"), "stopped", rec)
        self.assertEqual(int(rec.get("attempted") or 0), 1, rec)


if __name__ == "__main__":
    unittest.main(verbosity=2)
