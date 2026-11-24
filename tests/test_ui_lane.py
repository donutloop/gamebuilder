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
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from gamebuilder.caps import Caps
from gamebuilder.config import load_config
from gamebuilder.core.agent import Agent
from gamebuilder.harness import Harness
from gamebuilder.llm.models import ChatResult, Message, StreamEvent, ToolCall, Usage
from gamebuilder.ui.status import Renderer, StatusBar
from gamebuilder.ui.repl import REPL
from gamebuilder.util.term import Theme, term_width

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


class ChatLaneTests(unittest.TestCase):
    """The exact failure mode: a prompt in the shell that never reached the model."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_fixture(Path(self._tmp.name))
        self.h = Harness.build(workspace=self.root, brief="ui lane test", mcp_enabled=False)
        self.h.theme = Theme(enabled=False)          # plain text: assertions stay readable
        self.agent = self.h.agent

    def tearDown(self):
        self.h.shutdown()
        self._tmp.cleanup()

    def _drive(self, text: str, turns, *, status_enabled: bool = False):
        """Construct the REPL and run one chat turn, with stdout captured."""
        fake = StreamingClient(turns)
        self.h.agent.client = fake
        self.h.ctx.client = fake
        self.h.client = fake
        buf = io.StringIO()
        with redirect_stdout(buf):
            repl = REPL(self.h)
            repl.status.enabled = status_enabled
            repl._chat(text)
        return fake, buf.getvalue()

    def test_prompt_streams_tokens_and_does_not_crash(self):
        fake, out = self._drive("make the snake move", [{"text": "working on milestone 1"}])
        self.assertNotIn("fatal:", out)
        # tokens must have reached the screen as they arrived, not only in the final result
        self.assertIn("gb ▸", out)
        self.assertIn("working on milestone 1", out)
        self.assertIn("planning the milestone", out)           # reasoning rendered live
        self.assertEqual("".join(e.text for e in fake.events if e.kind == "delta").strip(),
                         "working on milestone 1")

    def test_repl_installs_itself_as_the_agent_event_sink(self):
        """The wiring contract that replaced the bogus `run(on_event=...)` kwarg."""
        repl = REPL(self.h)
        self.assertEqual(self.h.agent.on_event, repl._on_event)
        self.assertEqual(getattr(self.h.agent.on_event, "__func__", None), REPL._on_event)
        self.assertNotIn("on_event", inspect.signature(Agent.run).parameters)

    def test_chained_sink_still_receives_events(self):
        seen: list[StreamEvent] = []
        self.h.agent.on_event = seen.append                    # what Harness.build(...) would set
        self._drive("hi", [{"text": "ok"}])
        self.assertTrue([e for e in seen if e.kind == "delta"])

    def test_reinstalling_the_sink_does_not_double_render(self):
        """Two REPLs on one harness must not render twice through a dead renderer.

        The first REPL's bound method is the agent's current sink when the second one is
        built; chaining that would write the same tokens into a discarded stream.
        """
        REPL(self.h)
        second = REPL(self.h)
        self.assertIs(second._outer_event, None)
        self.assertEqual(self.h.agent.on_event.__func__, REPL._on_event)
        self.assertIs(self.h.agent.on_event.__self__, second)

        seen: list[str] = []
        self.h.agent.on_event = seen.append          # a genuine non-REPL handler is kept
        third = REPL(self.h)
        self.assertEqual(third._outer_event, seen.append)
        self._drive("hi", [{"text": "once only"}])
        self.assertTrue([e for e in seen if e.kind == "delta"], seen)

    def test_repl_renderer_receives_each_delta_once(self):
        """Same guarantee on the screen side: no duplicated tokens after a re-install."""
        REPL(self.h)                                        # a stale REPL is still installed
        fake, out = self._drive("hi", [{"text": "once only"}])
        self.assertEqual(out.count("once only"), 1)
        self.assertEqual(len([e for e in fake.events if e.kind == "delta"]), 2)

    def test_tool_activity_is_rendered(self):
        fake, out = self._drive("read the project file",
                                [{"tools": [("fs_read", {"path": "project.godot"})]},
                                 {"text": "read it"}])
        self.assertNotIn("fatal:", out)
        self.assertEqual(len(fake.calls), 2)
        # The verdict now lands on the same row as the announcement (`⚙ fs_read ✓ 0.0s …`), because
        # narrating live replaced the post-turn replay that used to repeat the name on its own line.
        # One row per call, name and mark both on it, is what an operator scans.
        rows = [l for l in out.splitlines() if "fs_read" in l]
        self.assertEqual(len(rows), 1, out)
        self.assertIn("⚙ fs_read", rows[0])                    # announced before the call
        self.assertIn("✓", rows[0])                            # verdict on that same row
        self.assertIn("lines 1-1", rows[0])                    # real tool output, not prose

    def test_status_live_line_advances_while_streaming(self):
        _, out = self._drive("hi", [{"text": "streaming"}], status_enabled=True)
        self.assertIn("requesting the model", out)
        self.assertIn("thinking…", out)

    def test_unexpected_crash_names_the_frame_that_raised_it(self):
        """One-line `fatal: TypeError` sent an operator off with nothing to act on."""
        fake = StreamingClient([{"text": "x"}])
        fake.raise_exc = TypeError("boom from the model lane")
        self.h.agent.client = fake
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertLogs("gamebuilder.repl", "ERROR") as logs:
            repl = REPL(self.h)
            repl._chat("hi again")
        out = buf.getvalue()
        self.assertIn("fatal:", out)
        self.assertIn("TypeError: boom from the model lane", out)
        self.assertIn("test_ui_lane.py", out)                 # file of the raise site
        self.assertIn("in chat", out)                         # and the function name
        self.assertIn("/retry", out)                          # plus the next action
        # and the screen is not the only record — the journal/log keeps the real traceback
        self.assertTrue(any("chat lane crashed" in line for line in logs.output), logs.output)

    def test_status_line_survives_a_piped_stdout(self):
        """`term_width(self.stream)` once meant `int(sys.stdout)` the moment output was a pipe:
        the live line is enabled, there is no TTY to measure, and COLUMNS is absent."""
        import os
        os.environ.pop("COLUMNS", None)
        _, out = self._drive("hi", [{"text": "streaming"}], status_enabled=True)
        self.assertNotIn("Traceback", out)
        self.assertIn("thinking…", out)

    def test_brief_seeds_gdd_then_chats(self):
        fake = StreamingClient([{"text": "designed"}])
        self.h.agent.client = fake
        self.h.ctx.client = fake
        buf = io.StringIO()
        with redirect_stdout(buf):
            repl = REPL(self.h)
            repl._handle_brief("a neon snake with power-ups")
        self.assertTrue((self.root / "docs" / "GDD.md").is_file())
        self.assertIn("New brief", json.dumps([c["messages"][-1] for c in fake.calls]))


# --------------------------------------------------------------------------- #
# static net: the composition seam must match the real signatures
# --------------------------------------------------------------------------- #
SHELL_LANE = ("ui/repl.py", "ui/status.py", "cli.py")
# Receiver tail -> the class it is always an instance of. Narrow on purpose: guessing types
# from an AST turns a net into a false-positive machine, so each entry is a name whose meaning
# in the listed files is not in question. `h` is deliberately absent — `cli.py` also uses
# `h = hashlib.sha256()`, and the agent/UI seam is where the drift actually happened.
AGENT_RECEIVERS: dict[str, type] = {"agent": Agent}          # package-wide: always an Agent
UI_RECEIVERS: dict[str, type] = {"status": StatusBar, "renderer": Renderer}  # ui lane only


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
    def test_shell_lane_calls_match_signatures(self):
        bad: list[str] = []
        checked = 0
        for f in sorted(PKG.rglob("*.py")):
            rel = str(f.relative_to(PKG.parent))
            receivers = dict(AGENT_RECEIVERS)
            if str(f.relative_to(PKG)).replace("\\", "/") in SHELL_LANE:
                receivers.update(UI_RECEIVERS)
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
        self.assertGreater(checked, 12, "the scanner stopped working — it should see real usage")

    def test_repl_is_constructed_by_the_shell_command(self):
        """Guards the other half of the bug: the net above only helps if the REPL is wired in
        from the CLI rather than handed a half-built agent."""
        src = (PKG / "cli.py").read_text(encoding="utf-8")
        self.assertIn("REPL(h)", src)
        self.assertIn("agent.approve_fn = repl.approve", src)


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
    """Minimal OpenAI-compatible SSE server: streams a two-token answer, then stops."""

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
        self.wfile.write(sse([
            chunk({"reasoning": "planning m1"}),
            chunk({"content": "Milestone 1: the snake mesh. "}),
            chunk({"content": "Core loop first."}),
            chunk({}, finish="stop"),
            chunk(usage={"prompt_tokens": 210, "completion_tokens": 12,
                         "total_tokens": 222}),
        ]))


class ShellEndToEndTests(unittest.TestCase):
    """The operator's actual command line, checked on a machine and not in a mock.

    Everything above can pass while the shipped binary is broken (the installed copy is a
    separate tree — `make install` copies it). This spawns `python -m gamebuilder shell` with a
    piped stdin against a stub endpoint, which is exactly the invocation that printed
    `fatal: TypeError: Agent.run() got an unexpected keyword argument 'on_event'`.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_fixture(Path(self._tmp.name))
        PAYLOADS.clear()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _StubVLM)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self._tmp.cleanup)

    def _shell(self, *lines: str) -> subprocess.CompletedProcess:
        env = dict(os.environ, **LANE_HEADROOM)
        env.update({"GB_BASE_URL": f"http://127.0.0.1:{self.srv.server_address[1]}/v1",
                    "GB_MODEL": "qwen3.8-flash-next",
                    "GB_STATE_DIR": str(Path(self._tmp.name) / "state"),
                    "GB_ENABLE_THINKING": "1",
                    "NO_COLOR": "1", "COLUMNS": "120"})
        # GAMEBUILDER_BIN runs the *installed* console script instead of the checkout —
        # `make install` copies a second tree, and that copy is what the operator typed into.
        # It must import from site-packages, so PYTHONPATH stays out of the way.
        forced = os.environ.get("GAMEBUILDER_BIN")
        if forced:
            cmd = forced.split()
            env.pop("PYTHONPATH", None)
        else:
            cmd = [sys.executable, "-m", "gamebuilder"]
            env["PYTHONPATH"] = str(ROOT)
        return subprocess.run([*cmd, "shell", "--dir", str(self.root), "--no-mcp"],
                              input="\n".join(lines) + "\n", capture_output=True,
                              text=True, timeout=180, env=env, cwd=str(self.root))

    def test_prompt_in_the_shell_streams_an_answer_and_exits_clean(self):
        r = self._shell("make the snake move, then tell me the plan", "/quit")
        self.assertEqual(r.returncode, 0, f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}")
        self.assertNotIn("fatal:", r.stdout)
        self.assertNotIn("Traceback", r.stdout)
        self.assertIn("full-permission session", r.stdout)      # permission mode stated at start
        self.assertIn("Milestone 1: the snake mesh.", r.stdout)     # streamed to the screen
        self.assertIn("gb ▸", r.stdout)                             # with the agent's prompt
        self.assertTrue(PAYLOADS, "the prompt never reached the model")
        self.assertIn("make the snake move", json.dumps(PAYLOADS[0]))
        self.assertIn("tools", PAYLOADS[0], "tool schemas must go on the wire")
        session_dir = Path(self._tmp.name) / "state" / "sessions"
        self.assertTrue(list(session_dir.glob("*.jsonl")), "the turn was not journalled")


class UnattendedLaneEndToEndTests(unittest.TestCase):
    """The unattended lanes as an operator types them, against the stub endpoint.

    Every other autopilot/factory test builds the loop object in-process, so the shipped command
    line — argparse surface, the feed injection, the banner — was executed by nobody. That is how
    `gamebuilder autopilot "<seed>"` could die on a `NameError` in its own banner line while the
    whole suite stayed green. This is the invocation from the README, run for real.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_fixture(Path(self._tmp.name))
        PAYLOADS.clear()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _StubVLM)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self._tmp.cleanup)

    def _run(self, *argv: str) -> subprocess.CompletedProcess:
        env = dict(os.environ, **LANE_HEADROOM)
        env.update({"GB_BASE_URL": f"http://127.0.0.1:{self.srv.server_address[1]}/v1",
                    "GB_MODEL": "qwen3.8-flash-next",
                    "GB_STATE_DIR": str(Path(self._tmp.name) / "state"),
                    "AUTOPILOT_IDLE_S": "1",
                    "NO_COLOR": "1", "COLUMNS": "140"})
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

    def test_factory_narrates_each_role_and_reports_the_verdict_it_earned(self):
        r = self._run("factory", "a neon snake with mesh enemies", "--dir", str(self.root),
                      "--no-planner", "--features", "1", "--review-rounds", "0", "--turns", "2")
        out = r.stdout
        self.assertNotIn("Traceback", out + r.stderr)
        self.assertIn("gamebuilder factory", out)
        self.assertRegex(out, r"\[\d{2}:\d{2}:\d{2}\] ◆ feature 1")   # one glyph per event kind
        self.assertIn("▶ designer", out)                                # who is up
        self.assertIn("▶ qa", out)                                      # who is up
        self.assertIn("0 feature(s) shipped", out)                      # the stub verifies nothing
        self.assertNotIn("\x1b", out)                                   # NO_COLOR really respected
        self.assertEqual(r.returncode, 1, f"nothing was verified; the code must say so:\n{out}")

    def test_autopilot_starts_narrates_and_exits_with_the_honest_code(self):
        r = self._run("autopilot", "a neon snake", "--dir", str(self.root),
                      "--no-planner", "--features", "1", "--turns", "2")
        out = r.stdout
        self.assertNotIn("Traceback", out + r.stderr)
        self.assertIn("gamebuilder autopilot", out)
        self.assertRegex(out, r"\[\d{2}:\d{2}:\d{2}\] ◆ feature 1")   # one glyph per event kind
        self.assertIn("▶ session", out)              # the single disposable session, by name
        self.assertEqual(r.returncode, 1)
        self.assertTrue(PAYLOADS, "the loop never reached the model")


class VisionCliTests(unittest.TestCase):
    """`gamebuilder vision` as typed, against a stub VLM — plus the routing bug it could hide.

    A command missing from `main`'s zero-config whitelist is silently re-routed to
    `gamebuilder shell <that-word>`, which is how a whole subcommand can exist, be documented, and
    never run. The whitelist is checked against the real parser here rather than by eye.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "proj"
        (self.root / ".gamebuilder" / "frames").mkdir(parents=True)
        from .test_vision import make_png
        self.frame = make_png(self.root / ".gamebuilder" / "frames" / "last.png")
        self.addCleanup(self._tmp.cleanup)

    def _serve(self, reply: str):
        from .test_vision import serve
        return serve({"reply": reply})

    def _run(self, *argv: str, base_url: str = "") -> subprocess.CompletedProcess:
        env = dict(os.environ, **LANE_HEADROOM)
        env.update({"GB_BASE_URL": base_url or self.url,
                    "GB_MODEL": "stub-vlm",
                    "GB_STATE_DIR": str(Path(self._tmp.name) / "state"),
                    "NO_COLOR": "1", "COLUMNS": "140"})
        forced = os.environ.get("GAMEBUILDER_BIN")
        if forced:
            cmd = forced.split()
        else:
            cmd = [sys.executable, "-m", "gamebuilder"]
            env["PYTHONPATH"] = str(ROOT)
        return subprocess.run([*cmd, *argv], capture_output=True, text=True,
                              timeout=120, env=env, cwd=str(self.root))

    @property
    def url(self) -> str:
        return getattr(self, "_url", "http://127.0.0.1:1/v1")

    def test_every_subcommand_is_reachable_without_becoming_a_shell_brief(self):
        from gamebuilder.cli import build_parser
        p = build_parser()
        action = next(a for a in p._actions if isinstance(a, argparse._SubParsersAction))
        env = dict(os.environ, NO_COLOR="1", **LANE_HEADROOM)
        env.setdefault("PYTHONPATH", str(ROOT))
        for name in action.choices:
            if name.startswith("-"):
                continue
            r = subprocess.run([sys.executable, "-m", "gamebuilder", name, "--help"],
                               capture_output=True, text=True, timeout=60, env=env)
            self.assertIn(f"gamebuilder {name}", r.stdout,
                          f"`gamebuilder {name} --help` did not reach its own parser: "
                          f"add it to main()'s known-command whitelist\n{r.stdout[:200]}")

    def test_the_command_reviews_a_frame_and_leaves_the_artefact_behind(self):
        from .test_vision import CRITIQUE
        srv = self._serve(json.dumps(CRITIQUE))
        self.addCleanup(srv.shutdown)
        self._url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
        r = self._run("vision", "--dir", str(self.root), "--json")
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = json.loads(r.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["severity"], "minor")
        self.assertEqual(data["observed"], "a red square on a dark field")
        review = self.frame.with_name(self.frame.name + ".review.json")
        self.assertTrue(review.is_file(), "the critique must be evidence on disk, not a terminal flash")
        self.assertEqual(json.loads(review.read_text())["frame_sha256"], data["sha256"])

    def test_a_black_frame_exits_nonzero_however_green_the_tests_are(self):
        from .test_vision import CRITIQUE
        srv = self._serve(json.dumps(dict(CRITIQUE, blank=True, severity="blocking",
                                          observed="solid black")))
        self.addCleanup(srv.shutdown)
        self._url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
        r = self._run("vision", str(self.frame.relative_to(self.root)), "--dir", str(self.root))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("BLOCKING", r.stdout)
        self.assertNotIn("\x1b", r.stdout)                     # piped: no escapes

    def test_a_placeholder_png_is_refused_before_the_endpoint_is_billed(self):
        from .test_vision import make_png, serve
        tiny = make_png(self.root / ".gamebuilder" / "frames" / "fake.png", 1, 1, noise=False)
        srv = serve({"reply": "{}"})
        self.addCleanup(srv.shutdown)
        r = self._run("vision", str(tiny.relative_to(self.root)), "--dir", str(self.root),
                      base_url=f"http://127.0.0.1:{srv.server_address[1]}/v1")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("too small", r.stdout)
        from .test_vision import _Handler
        self.assertEqual(_Handler.calls, [], "a frame that is not a frame must never be sent")

    def test_a_dead_endpoint_is_a_named_failure_not_a_crash_or_a_pass(self):
        r = self._run("vision", "--dir", str(self.root),
                      base_url="http://127.0.0.1:1/v1")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertIn("✗", r.stdout)

    def test_probe_admits_that_nobody_has_looked_at_the_frames(self):
        r = self._run("vision", "--probe", "--dir", str(self.root))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("NEVER REVIEWED", r.stdout)
        self.assertIn("unchecked", r.stdout)


class EvidenceCliTests(unittest.TestCase):
    """`gamebuilder evidence` as CI would run it: the claims screen, and the drift gate.

    The command is only worth having if `--verify` can fail a build — a claims screen that always
    exits 0 is decoration next to a model that is already fluent at saying "tests pass".
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "proj"
        self.root.mkdir(parents=True, exist_ok=True)
        self.addCleanup(self._tmp.cleanup)

    def _run(self, *argv: str) -> subprocess.CompletedProcess:
        env = dict(os.environ, **LANE_HEADROOM)
        env.update({"GB_STATE_DIR": str(Path(self._tmp.name) / "state"),
                    "NO_COLOR": "1", "COLUMNS": "140", "PYTHONPATH": str(ROOT)})
        return subprocess.run([sys.executable, "-m", "gamebuilder", *argv],
                              capture_output=True, text=True, timeout=120, env=env,
                              cwd=str(self.root))

    def _ledger(self):
        from gamebuilder.core.evidence import LEDGER_FILE
        cfg = load_config(workspace=self.root)
        return cfg.paths.artifacts_dir / LEDGER_FILE

    def _record(self, missing: bool = False):
        from gamebuilder.core.evidence import Artefact, EvidenceLedger, Record
        log = self.root / ".gamebuilder" / "logs" / "validate.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("godot_cli_validate: PASS exit=0\n", encoding="utf-8")
        ledger = EvidenceLedger(self._ledger())
        rec = Record(tool="godot_cli_validate", exit_code=0, ts=1.0, role="qa",
                     feature="Player can jump",
                     artefacts=[Artefact.capture("verify-log", self.root / "gone.log" if missing
                                                 else log)])
        return ledger, ledger.append(rec), log

    def test_an_unverified_project_says_so_instead_of_looking_clean(self):
        r = self._run("evidence", "--dir", str(self.root))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("no claims recorded", r.stdout)

    def test_a_recorded_claim_renders_its_artefacts(self):
        ledger, rec, _ = self._record()
        r = self._run("evidence", "--dir", str(self.root))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn(rec.id, r.stdout)
        self.assertIn("verify-log", r.stdout)
        self.assertIn("every artefact is present", r.stdout)
        self.assertNotIn("\x1b", r.stdout)

    def test_verify_catches_a_log_that_disappeared_after_the_claim(self):
        ledger, rec, log = self._record()
        log.unlink()
        r = self._run("evidence", "--dir", str(self.root), "--verify")
        self.assertEqual(r.returncode, 1, "a claim whose receipt is gone must fail the gate")
        self.assertIn("is gone", r.stdout)
        self.assertIn("NOT PROVABLE", r.stdout)
        self.assertIn("not provable", r.stdout)

    def test_an_unsourced_claim_fails_even_without_rehashing(self):
        self._record(missing=True)
        r = self._run("evidence", "--dir", str(self.root))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("never existed", r.stdout)

    def test_json_is_machine_readable_for_a_supervising_agent(self):
        self._record()
        r = self._run("evidence", "--dir", str(self.root), "--json")
        self.assertEqual(r.returncode, 0, r.stdout)
        rows = json.loads(r.stdout)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tool"], "godot_cli_validate")
        self.assertEqual(rows[0]["artefacts"][0]["kind"], "verify-log")


class AcceptanceCliTests(unittest.TestCase):
    """`gamebuilder acceptance` as an operator types it — the exit code is the claim.

    The screen exists so "did anybody check the criteria" is answerable without reading the source
    or trusting a transcript. So the assertions are about the code it exits with: 0 answered with
    evidence, 1 something unchecked, 2 there is nothing here to ask about.
    """

    CRITERIA = "coins increment score; sound plays on pickup"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "proj"
        (self.root / ".gamebuilder").mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)

    def _run(self, *argv: str) -> subprocess.CompletedProcess:
        env = dict(os.environ, **LANE_HEADROOM)
        env.update({"GB_STATE_DIR": str(Path(self._tmp.name) / "state"),
                    "NO_COLOR": "1", "COLUMNS": "140", "PYTHONPATH": str(ROOT)})
        return subprocess.run([sys.executable, "-m", "gamebuilder", *argv],
                              capture_output=True, text=True, timeout=120, env=env,
                              cwd=str(self.root))

    def _feature(self, acceptance=CRITERIA, title="Coin pickup"):
        from gamebuilder.core.roadmap import Roadmap
        led = Roadmap(self.root / ".gamebuilder" / "roadmap.json",
                      self.root / "docs" / "ROADMAP.md")
        led.set_seed("neon snake")
        f = led.add(title, acceptance=acceptance)
        led.save()
        return f

    def _report(self, f, met=(True, True), evidence=("test_coins.gd:score",
                                                     "test_coins.gd:sound"), defects=None):
        from gamebuilder.core import acceptance as A
        expected = A.criteria_from(f)
        rep = A.Report(feature_id=f.id, title=f.title,
                       criteria=[A.Criterion(t, m, e) for t, m, e in zip(expected, met, evidence)],
                       defects=defects or [], summary="judged against the verify log",
                       expected=expected, expected_fp=A.fingerprint(expected),
                       model="qwen3.8-flash-next", tokens=483, wall_s=4.4, ts=time.time())
        A.write_report(self.root, rep)
        return rep

    def test_a_project_with_no_plan_says_there_is_nothing_to_check(self):
        r = self._run("acceptance", "--dir", str(self.root))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("no roadmap", r.stdout)

    def test_criteria_nobody_answered_exit_nonzero_and_say_so(self):
        self._feature()
        r = self._run("acceptance", "--dir", str(self.root))
        self.assertEqual(r.returncode, 1, "unchecked criteria must not read as done\n" + r.stdout)
        self.assertIn("coins increment score", r.stdout)
        self.assertIn("UNREVIEWED", r.stdout)
        self.assertNotIn("\x1b", r.stdout)                       # piped: no escapes

    def test_a_fully_answered_feature_exits_zero(self):
        f = self._feature()
        self._report(f)
        r = self._run("acceptance", "--dir", str(self.root))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("answered with evidence", r.stdout)
        self.assertIn("test_coins.gd:score", r.stdout, "the evidence is shown, not just the tick")

    def test_a_tick_with_no_evidence_exits_one_and_names_the_problem(self):
        f = self._feature()
        self._report(f, evidence=("test_coins.gd:score", "  "))
        r = self._run("acceptance", "--dir", str(self.root))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("ticked with no evidence", r.stdout)

    def test_a_blocking_defect_is_printed_with_its_severity(self):
        from gamebuilder.core import acceptance as A
        f = self._feature()
        self._report(f, defects=[A.Defect("pickup sound never plays", "blocking",
                                          "collect a coin with sound on")])
        r = self._run("acceptance", "--dir", str(self.root))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("defect[blocking]", r.stdout)
        self.assertIn("pickup sound never plays", r.stdout)

    def test_a_feature_with_no_criteria_is_reported_rather_than_hidden(self):
        self._feature(acceptance="")
        r = self._run("acceptance", "--dir", str(self.root))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("none agreed", r.stdout)
        self.assertIn("roadmap", r.stdout, "it must name where to fix the plan")

    def test_an_unknown_feature_is_a_named_miss_not_an_empty_screen(self):
        self._feature()
        r = self._run("acceptance", "definitely-not-here", "--dir", str(self.root))
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("no such feature", r.stdout)

    def test_json_is_machine_readable_for_a_supervising_agent(self):
        f = self._feature()
        self._report(f, met=(True, False))
        r = self._run("acceptance", "--dir", str(self.root), "--json")
        self.assertEqual(r.returncode, 1, r.stdout)
        rows = json.loads(r.stdout)
        self.assertEqual(rows[0]["feature"], f.id)
        self.assertEqual(rows[0]["criteria"], ["coins increment score", "sound plays on pickup"])
        self.assertTrue(rows[0]["breaches"])
        self.assertEqual(rows[0]["report"]["model"], "qwen3.8-flash-next")


class EvidenceStatusRowTests(unittest.TestCase):
    """The one-screen status row about evidence must not read 'all clear' when nothing was proven."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "proj"
        self.root.mkdir(parents=True, exist_ok=True)
        self.addCleanup(self._tmp.cleanup)

    def _row(self):
        from gamebuilder.cli import _evidence_row
        return _evidence_row(self.root)[1]

    def _record(self, **kw):
        from gamebuilder.core.evidence import Artefact, EvidenceLedger, Record
        log = self.root / ".gamebuilder" / "logs" / "v.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("PASS", encoding="utf-8")
        led = EvidenceLedger(self.root / ".gamebuilder" / "evidence.jsonl")
        return led.append(Record(tool="godot_cli_test", exit_code=0,
                                 artefacts=[Artefact.capture("verify-log", log)], **kw))

    def test_an_unproven_project_says_none_recorded(self):
        self.assertIn("none recorded", self._row())

    def test_a_bound_claim_reads_as_provable_and_names_the_id(self):
        rec = self._record(sha="a1b2c3d4e5")
        row = self._row()
        self.assertIn(rec.id, row)
        self.assertIn("provable", row)
        self.assertIn("--verify", row, "the deep check must be one command away, not buried")

    def test_an_unbound_claim_is_visible_as_unbound_not_as_a_sha(self):
        self._record(sha="")
        self.assertIn("unbound", self._row())

    def test_a_long_artefact_path_may_not_eat_the_diagnosis(self):
        """The row clipped at 60 characters, and `core/evidence.py` puts the reason at the *end* of
        `verify-log <path> never existed` — so with a long temp root the screen said a claim had one
        problem and not what it was. The path is the half that may be shortened."""
        from gamebuilder.cli import _brief_problem
        deep = "/home/operator/.cache/gb-worker-tests.test_ui_lane-abcdef/project/" \
               ".gamebuilder/logs/validate-20261124-112130.out.log"
        brief = _brief_problem(f"verify-log {deep} never existed")
        self.assertIn("never existed", brief)
        self.assertIn("validate-20261124-112130.out.log", brief, "the file must still be nameable")
        self.assertLess(len(brief), 100)

    def test_a_claim_missing_its_artefact_shows_the_problem_on_the_screen(self):
        from gamebuilder.core.evidence import Artefact, EvidenceLedger, Record
        led = EvidenceLedger(self.root / ".gamebuilder" / "evidence.jsonl")
        led.append(Record(tool="godot_cli_validate", exit_code=0,
                          artefacts=[Artefact.capture("verify-log", self.root / "nope.log")]))
        row = self._row()
        self.assertIn("1 problem(s)", row)
        self.assertIn("never existed", row)


@unittest.skipUnless(shutil.which("git"), "no git binary on this host")
class SnapshotCliTests(unittest.TestCase):
    """`gamebuilder snapshot` is the operator's way back; its exit codes are the contract.

    Run as a subprocess against a real repo, because the point of the command is that a human types it
    *after* the agent has already broken something — the last moment at which a mock could have caught
    a bug. `--json` is parsed rather than eyeballed: scripts read it.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-snap-cli-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self._git("init", "-q")
        self._git("config", "user.email", "gb@test")
        self._git("config", "user.name", "gb")
        (self.tmp / "scripts").mkdir()
        (self.tmp / "scripts" / "player.gd").write_text("func jump(): pass\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-qm", "init")

    def _git(self, *args):
        return subprocess.run(["git", *args], cwd=str(self.tmp), capture_output=True,
                              text=True, check=True).stdout.strip()

    def _cli(self, *args):
        env = {**os.environ, "NO_COLOR": "1", **LANE_HEADROOM, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
        return subprocess.run([sys.executable, "-m", "gamebuilder", "snapshot", *args],
                              cwd=str(self.tmp), capture_output=True, text=True,
                              env=env, timeout=180)

    def test_the_default_takes_one_and_the_number_is_reusable(self):
        proc = self._cli()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("checkpoint cp-", proc.stdout)
        self.assertIn("roll back with: gamebuilder snapshot --rollback", proc.stdout)
        cid = re.search(r"cp-\d{6}", proc.stdout).group(0)
        listing = self._cli("--list")
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertIn(cid, listing.stdout)

    def test_rolling_back_an_id_nobody_recorded_exits_one_and_names_the_route(self):
        self._cli()
        proc = self._cli("--rollback", "deadbeef", "--reason", "curiosity")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("no recorded checkpoint", proc.stdout)
        self.assertIn("snapshot --list", proc.stdout)

    def test_a_broken_feature_can_be_unmade_and_the_undo_is_printed(self):
        self._cli()                                        # the loop's pre-feature checkpoint
        (self.tmp / "scripts" / "player.gd").write_text("garbage\n", encoding="utf-8")
        proc = self._cli("--rollback", "cp-000001", "--reason", "feature broke the build")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual((self.tmp / "scripts" / "player.gd").read_text(encoding="utf-8"),
                         "func jump(): pass\n")
        self.assertIn("cp-000002", proc.stdout, "the state before the revert must be restorable")
        # and the undo genuinely holds the broken state, so a wrong revert is not a dead end
        back = self._cli("--rollback", "cp-000002", "--reason", "oops, put it back")
        self.assertEqual(back.returncode, 0, back.stdout + back.stderr)
        self.assertEqual((self.tmp / "scripts" / "player.gd").read_text(encoding="utf-8"),
                         "garbage\n")

    def test_json_mode_is_parseable_because_a_script_reads_it(self):
        self._cli()
        proc = self._cli("--list", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["count"], 1)
        self.assertEqual(doc["checkpoints"][0]["id"], "cp-000001")
        self.assertEqual(doc["checkpoints"][0]["usable"], True)
        self.assertIn("ts", doc["checkpoints"][0], "a snapshot with no timestamp cannot be audited")


class SessionsCommandTests(unittest.TestCase):
    """`gamebuilder sessions` — the receipts of a run, from the operator's own command line.

    The end of a factory run names a directory of discarded role sessions. Reading one meant
    opening a JSONL file by hand, and the command the header advertised did not exist at all:
    `gamebuilder sessions` fell through the zero-config whitelist into `gamebuilder shell sessions`
    and died on a `FileNotFoundError`. The receipts have to be one command away, and an id nobody
    recorded must exit non-zero rather than print an empty table and call it success.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_fixture(Path(self._tmp.name))
        self.state = Path(self._tmp.name) / "state"
        self.state.mkdir(parents=True, exist_ok=True)
        self.addCleanup(self._tmp.cleanup)

    def _run(self, *argv: str) -> subprocess.CompletedProcess:
        env = dict(os.environ, **LANE_HEADROOM)
        env.update({"GB_STATE_DIR": str(self.state), "NO_COLOR": "1", "COLUMNS": "140"})
        env.pop("GB_WORKSPACE", None)                      # the argument must decide the project
        env["PYTHONPATH"] = str(ROOT)
        return subprocess.run([sys.executable, "-m", "gamebuilder", *argv,
                               "--dir", str(self.root)],
                              capture_output=True, text=True, timeout=180, env=env,
                              cwd=str(self.root))

    def _write_a_session(self) -> str:
        """Journal one session with the real writer, so the reader is tested against real bytes."""
        from gamebuilder.core.session import Session
        from gamebuilder.llm.models import Message, ToolCall, Usage
        sid = "20261109-120000-reviewer-abc1"
        s = Session(self.state / "sessions" / f"{sid}.jsonl", session_id=sid)
        s.header("review the diff", "qwen3.8-flash-next", "a neon snake", "godot")
        s.add_message(Message.user("review feature 1"))
        s.add_message(Message(role="assistant", content="looking",
                              tool_calls=[ToolCall("t1", "godot_cli_test", {})],
                              usage=Usage(100, 20)))
        s.add_milestone("feature 1 verified", "deadbeef", "godot_cli_test: 12 passed")
        return sid

    def test_the_table_shows_what_each_session_cost(self):
        sid = self._write_a_session()
        r = self._run("sessions")
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("msgs", r.stdout)
        row = [ln for ln in r.stdout.splitlines() if sid[-4:] in ln]
        self.assertTrue(row, f"the session is not in the table:\n{r.stdout}")
        # 2 messages, 1 assistant turn carrying a tool call, 1 milestone — billed, not mentioned
        self.assertIn("1", row[0].split(sid)[-1], row[0])
        self.assertRegex(row[0], r"\b2\b.*\b1\b", f"messages/tools not counted: {row[0]}")

    def test_a_transcript_is_readable_and_names_the_raw_file(self):
        sid = self._write_a_session()
        r = self._run("sessions", "--show", "abc1", "--tail", "20")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("review the diff", r.stdout)
        self.assertIn("user", r.stdout)
        self.assertIn("review feature 1", r.stdout)
        self.assertIn(".jsonl", r.stdout, "the raw path is the next thing the operator wants")

    def test_the_json_is_the_machine_view_of_the_same_facts(self):
        sid = self._write_a_session()
        r = self._run("sessions", "--json")
        data = json.loads(r.stdout)
        self.assertEqual(data["dir"], str(self.state / "sessions"))
        self.assertEqual(data["sessions"][0]["session"], sid)
        self.assertEqual(data["sessions"][0]["tool_calls"], 1)

    def test_an_id_nobody_recorded_exits_one_and_names_the_next_step(self):
        self._write_a_session()
        r = self._run("sessions", "--show", "nosuchid")
        self.assertEqual(r.returncode, 1, f"a typo must not look like an empty-but-fine run:\n"
                                          f"{r.stdout}{r.stderr}")
        self.assertIn("no session", r.stderr + r.stdout)
        self.assertIn("gamebuilder sessions", r.stderr + r.stdout)


class BriefDisplayTests(unittest.TestCase):
    """A status line may not be the thing that crashes the shell.

    `/brief` printed `docs/GDD.md seeded (N bytes)` by calling `.stat()` on a path the jail had
    not written — the write had gone to a different tree, and the shell died with a bare traceback
    in front of a human. Whether the file exists is the fact; the byte count was decoration.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_fixture(Path(self._tmp.name))
        self.addCleanup(self._tmp.cleanup)
        from gamebuilder.harness import Harness
        self.h = Harness.build(workspace=self.root, mcp_enabled=False)
        self.addCleanup(self.h.shutdown)

    def _no_model(self, repl) -> list[str]:
        """`/brief` ends by handing the design pass to the model; this test is about the display."""
        asked: list[str] = []
        repl._chat = lambda text, *a, **kw: asked.append(text)
        return asked

    def test_a_brief_that_failed_to_seed_says_so_instead_of_raising(self):
        from gamebuilder.ui.repl import REPL
        repl = REPL(self.h)
        asked = self._no_model(repl)
        with mock.patch.object(type(self.h.journal), "ensure_gdd", lambda self, b, t="": None):
            buf = io.StringIO()
            with redirect_stdout(buf):
                try:
                    repl._handle_brief("a neon snake with coins")
                except Exception as exc:                          # noqa: BLE001 - that was the bug
                    self.fail(f"/brief raised on its own display line: {exc!r}")
        out = buf.getvalue()
        self.assertIn("brief set", out)
        self.assertIn("not written", out, f"the failure was hidden: {out}")
        self.assertIn(str(self.root), out, "the message must name where to look")
        self.assertTrue(asked, "the design pass is still queued — the operator asked for a run")

    def test_a_seeded_brief_reports_the_file_it_really_wrote(self):
        from gamebuilder.ui.repl import REPL
        repl = REPL(self.h)
        self._no_model(repl)
        buf = io.StringIO()
        with redirect_stdout(buf):
            repl._handle_brief("a neon snake with coins")
        out = buf.getvalue()
        self.assertIn("brief set", out)
        self.assertIn("bytes", out)
        self.assertTrue((self.root / "docs" / "GDD.md").is_file())


class SchedulerCliTests(unittest.TestCase):
    """`gamebuilder gaps|objective|host` — the scheduler's instruments, on the operator's own line.

    Three claims, all of them the kind that only fails in front of a human:

    * a **read-only command may not manufacture the thing it reports on** (AGENTS.md rule 8). `status`
      used to write a GDD and then print `GDD ok` about it, so these three are asserted to leave the
      project byte-identical — no queue file, no objective file, no docs;
    * **an unmeasured number is printed as unmeasured.** `objective` on a fresh project must not show
      `structural_errors=0`, which is the difference between "clean" and "nobody looked";
    * **the host screen refuses in sentences.** A `no` has to carry the probe that produced it, or the
      operator reads "the box said no" and retries the same thing.

    They are spawned as real processes, because that is how they get used, and with an endpoint that
    is not listening, because none of them is allowed to need one.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_fixture(Path(self._tmp.name))
        self.art = self.root / ".gamebuilder"
        self.addCleanup(self._tmp.cleanup)

    def _run(self, *argv: str) -> subprocess.CompletedProcess:
        env = dict(os.environ, **LANE_HEADROOM)
        env.update({"NO_COLOR": "1", "COLUMNS": "140",
                    "GB_BASE_URL": "http://127.0.0.1:1/v1",      # nothing is listening on purpose
                    "GB_STATE_DIR": str(Path(self._tmp.name) / "state")})
        env.pop("GB_WORKSPACE", None)
        env["PYTHONPATH"] = str(ROOT)
        return subprocess.run([sys.executable, "-m", "gamebuilder", *argv, "--dir", str(self.root)],
                              capture_output=True, text=True, timeout=180, env=env,
                              cwd=str(self.root))

    def _snapshot_tree(self) -> dict:
        return {str(p.relative_to(self.root)): p.stat().st_mtime_ns
                for p in sorted(self.root.rglob("*")) if p.is_file()}

    # ------------------------------------------------------------------ gaps
    def test_gaps_on_a_fresh_project_reports_nothing_and_writes_nothing(self):
        before = self._snapshot_tree()
        r = self._run("gaps")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertIn("nothing queued yet", r.stdout)
        self.assertFalse((self.art / "gaps.json").exists(),
                         "the diagnostic invented the queue it was asked to report on")
        self.assertFalse((self.root / "docs" / "GDD.md").exists())
        self.assertEqual(self._snapshot_tree(), before, "a read-only command touched the project")

    def test_gaps_prints_the_queue_cheapest_first(self):
        from gamebuilder.core.gaps import Attempt, GapLedger

        led = GapLedger(self.art)
        led.open("feature", "player-movement", oracle="author", priority=1)
        g = led.open("structural", "scenes/levels.tscn missing res://hero.png", oracle="offline-scan")
        led.record(g.id, Attempt(oracle="offline-scan", note="named it"))
        led.retire(led.open("asset", "pbr", oracle="asset-audit").id, "no blender on this box")
        r = self._run("gaps")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = r.stdout.splitlines()
        queue = [ln for ln in lines if ln.strip().startswith("[")]
        self.assertTrue(queue, r.stdout)
        self.assertIn("offline", queue[0], "free work must be the next thing the loop can do")
        self.assertIn("no blender", r.stdout, "a quarantined feature has to say why it was given up on")
        self.assertIn("named it", r.stdout, "the receipts plane is what makes 'we tried that' checkable")

    def test_gaps_json_is_machine_readable(self):
        from gamebuilder.core.gaps import GapLedger

        GapLedger(self.art).open("verify", "boot-is-green", oracle="engine-verify", feature="f1")
        r = self._run("gaps", "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["stats"]["open"], 1)
        self.assertEqual(data["open"][0]["oracle"], "engine-verify")

    # ------------------------------------------------------------ objective
    def test_objective_reports_the_ladder_without_inventing_numbers(self):
        before = self._snapshot_tree()
        r = self._run("objective")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertIn("spine", r.stdout)
        self.assertIn("boots", r.stdout)
        self.assertIn("unmeasured", r.stdout,
                      "an absent measurement was printed as a number — that is how a broken game looks done")
        self.assertFalse((self.art / "objective.json").exists(),
                         "showing the targets may not create targets")
        self.assertEqual(self._snapshot_tree(), before)

    def test_a_project_that_was_never_scanned_is_not_a_project_with_nothing_wrong(self):
        """`structural_errors=0` means two different things, and the screen must not confuse them.

        With a `project.godot` present the offline scan runs (free, no engine) and a 0 is a result.
        With nothing to parse, 0 would be a verdict handed out by nobody — the exact reading that
        lets a run polish a tree it has never looked at.
        """
        bare = Path(self._tmp.name) / "bare"
        bare.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, **LANE_HEADROOM)
        env.update({"NO_COLOR": "1", "GB_BASE_URL": "http://127.0.0.1:1/v1",
                    "GB_STATE_DIR": str(Path(self._tmp.name) / "state")})
        env.pop("GB_WORKSPACE", None)
        env["PYTHONPATH"] = str(ROOT)
        r = subprocess.run([sys.executable, "-m", "gamebuilder", "objective", "--json",
                            "--dir", str(bare)], capture_output=True, text=True,
                           timeout=180, env=env, cwd=str(bare))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = json.loads(r.stdout)
        self.assertIsNone(data["index"]["structural_errors"],
                          "no scan ran, so nothing may claim the tree is clean")
        self.assertIn("structural_errors", data["unmeasured"])
        self.assertEqual(data["spine"][0]["holds"], None,
                         "the ladder starts unheld, not 'passed because nobody looked'")

    def test_objective_raise_puts_the_next_tier_in_force_and_names_it(self):
        r = self._run("objective", "--raise")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("target", r.stdout)
        self.assertTrue((self.art / "objective.json").is_file(),
                        "a raised target that is not on disk is a target the next run never sees")
        again = self._run("objective")
        self.assertIn("in force", again.stdout)
        self.assertIn("verify_exit", again.stdout, "while the spine is open, the spine owns the target list")

    def test_objective_json_carries_the_spine_and_the_scorecard_apart(self):
        r = self._run("objective", "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["spine"][0]["key"], "boots")
        self.assertIn("unmeasured", data["scorecard"])
        self.assertIsInstance(data["unmeasured"], list)

    # ----------------------------------------------------------------- host
    def test_host_answers_with_no_endpoint_and_no_engine(self):
        r = self._run("host")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertIn("free work is never gated", r.stdout)

    def test_host_json_states_every_decision_and_names_the_probe_behind_a_refusal(self):
        r = self._run("host", "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(set(data["decisions"]), {"offline", "engine", "session"})
        self.assertTrue(data["decisions"]["offline"]["allowed"],
                        "free work is the property that keeps a busy box converging")
        for kind, d in data["decisions"].items():
            self.assertTrue(d["reason"], f"{kind} decided without saying why")
            if not d["allowed"]:
                self.assertTrue(d["probe"], f"{kind} refused without naming the measurement")
        self.assertGreaterEqual(data["max_seqs"], 1)

    def test_host_does_not_wait_for_a_seat_it_cannot_get(self):
        started = time.time()
        self._run("host", "--json")
        self.assertLess(time.time() - started, 60.0,
                        "the diagnostics screen must never block on the device it is describing")


class LiveTypingTests(unittest.TestCase):
    """Type while it works: the keystrokes are an instruction, not a pending accident.

    During a turn the shell used to read nothing, so a correction typed mid-run sat in the
    terminal's line buffer and collided with the next prompt — the operator watched the agent
    decide something they had already answered. `Agent.run(steering=…)` is the seam, and these
    tests are the difference between "the seam exists" and "the shell hands someone a callable".
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_fixture(Path(self._tmp.name))
        self.addCleanup(self._tmp.cleanup)
        from gamebuilder.harness import Harness
        self.h = Harness.build(workspace=self.root, mcp_enabled=False)
        self.addCleanup(self.h.shutdown)

    def _repl(self):
        from gamebuilder.ui.repl import REPL
        r = REPL(self.h)
        r.listen_stdin = False                       # the test's stdin belongs to unittest
        return r

    def _run_with(self, repl, **kw):
        """Replace the agent's turn with a recorder, then run one `_chat` past it."""
        from gamebuilder.core.agent import TurnResult
        seen: dict = {}

        def fake_run(text, max_turns=0, abort=None, steering=None, **kwargs):
            seen["text"], seen["steering"] = text, steering
            return TurnResult(text="ok", turns=1, **kw)

        self.h.agent.run = fake_run
        buf = io.StringIO()
        with redirect_stdout(buf):
            repl._chat("build the coin pickup")
        return seen, buf.getvalue()

    def test_the_shell_hands_the_agent_a_live_note_seam(self):
        repl = self._repl()
        seen, _ = self._run_with(repl)
        self.assertTrue(callable(seen["steering"]),
                        "no steering seam: anything typed during a turn is lost again")
        self.assertIsNone(seen["steering"](), "nothing was typed, so nothing may be injected")

    def test_a_note_typed_mid_turn_reaches_the_next_model_call(self):
        repl = self._repl()
        typed = "the coin should bounce, not stick"

        got: dict = {}

        def fake_run(text, max_turns=0, abort=None, steering=None, **kwargs):
            from gamebuilder.core.agent import TurnResult
            repl._pending.append(typed)                 # what the reader thread would have done
            got["note"] = steering()
            return TurnResult(text="ok", turns=1)

        self.h.agent.run = fake_run
        buf = io.StringIO()
        with redirect_stdout(buf):
            repl._chat("build the coin pickup")
        self.assertIn(typed, got["note"])
        self.assertIn("no tools", got["note"].lower(),
                      "guidance that does not name its own limits is an escalation attempt")
        self.assertEqual(list(repl._pending), [], "an injected note must be consumed, not parked")

    def test_a_note_the_turn_never_asked_for_surfaces_as_the_next_instruction(self):
        repl = self._repl()
        repl._pending.append("use the crisp jump variant")
        buf = io.StringIO()
        with redirect_stdout(buf):
            got = repl._next_input()
        self.assertEqual(got, "use the crisp jump variant")
        self.assertIn("while it was working", buf.getvalue(),
                      "the operator must see where this came from, not think they typed it twice")

    def test_the_reader_thread_reports_the_note_and_exits_at_eof(self):
        """The real reader, a real pipe: reads what arrives, says it heard it, then gets out."""
        import os
        repl = self._repl()
        rfd, wfd = os.pipe()
        real_stdin = sys.stdin
        try:
            with os.fdopen(rfd, "r") as rh, os.fdopen(wfd, "w") as wh:
                wh.write("lower the volume of the jump sound\n")
                wh.close()
                sys.stdin = rh
                buf = io.StringIO()
                with redirect_stdout(buf):
                    repl._note_reader()                       # returns at EOF; must not hang
        finally:
            sys.stdin = real_stdin
        self.assertEqual(list(repl._pending), ["lower the volume of the jump sound"])
        self.assertIn("heard", buf.getvalue())

    def test_a_piped_run_starts_no_reader_at_all(self):
        """`gamebuilder run "…" | tee` must not have a thread eating stdin next to the pipeline."""
        repl = self._repl()
        names: list[list[str]] = []

        def fake_run(text, max_turns=0, abort=None, steering=None, **kwargs):
            from gamebuilder.core.agent import TurnResult
            names.append([th.name for th in threading.enumerate()])
            return TurnResult(text="ok", turns=1)

        self.h.agent.run = fake_run
        with redirect_stdout(io.StringIO()):
            repl._chat("go")
        self.assertTrue(names)
        self.assertFalse([n for n in names[0] if n == "gb-stdin"],
                         f"a stdin reader ran on a non-tty: {names[0]}")


if __name__ == "__main__":
    unittest.main(verbosity=2)