"""M-UI-2026's two output planes: a human screen that cannot lie, and a JSONL agent plane.

The human plane is only worth watching if what it shows was *measured*: the test tally the engine
printed, the frame that was actually reviewed, the sha that was actually pushed. A row that draws
`0/0` when no measurement exists is worse than an empty row, because it reads like a passing build
that was never run. The machine plane has the same obligation in another direction: another agent
must be able to answer "did feature 7 ship, and on what evidence" without parsing colour, spinners
or English.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from gamebuilder.config import load_config
from gamebuilder.core.agent import Agent
from gamebuilder.core.circuit import CircuitBreaker
from gamebuilder.core.session import Session
from gamebuilder.harness import Harness
from gamebuilder.llm.models import StreamEvent
from gamebuilder.safety.guard import Guard
from gamebuilder.tools.base import Tier, ToolRegistry, ToolResult, ToolSpec
from gamebuilder.ui import chips
from gamebuilder.ui.factory_feed import FactoryFeed
from gamebuilder.ui.status import Renderer, StatusBar
from gamebuilder.util.term import Theme, display_width as chips_display_width

REPO = Path(__file__).resolve().parents[1]
SYS = sys.executable


class StubClient:
    """Answers with one scripted tool call, then a final line — enough to end a turn."""

    def __init__(self, scripts):
        self.scripts, self.i = scripts, 0

    def chat(self, messages, tools=None, on_event=None, abort=None, **kwargs):
        from gamebuilder.llm.models import ChatResult, Message, ToolCall
        plan = self.scripts[min(self.i, len(self.scripts) - 1)]
        self.i += 1
        if plan.get("want") == "tool":
            msg = Message.assistant("", tool_calls=[ToolCall(
                id="c1", name=plan["tool"], arguments=json.dumps(plan.get("args", {})))])
            return ChatResult(message=msg, finish_reason="tool_calls")
        text = plan.get("text", "done")
        if on_event:
            on_event(StreamEvent("delta", text=text))
        return ChatResult(message=Message.assistant(text))


def make_agent(tmp: Path, scripts: list[dict], tools: list[tuple[str, callable, str]],
               journal=None):
    """A real Agent with real tools and a scripted client: the event path must be the shipped one."""
    reg = ToolRegistry()
    for name, fn, desc in tools:
        reg.register(ToolSpec(name=name, description=desc, parameters={}, handler=fn,
                             tier=Tier.READ))
    return Agent(load_config(workspace=tmp),
                 client=StubClient(scripts), registry=reg,
                 caps=type("Caps", (), {"have": lambda self, n: False,
                                          "all": lambda self: []})(),
                 jail=None, guard=Guard(),
                 watchdog=None, journal=journal, session=Session(tmp / "s.jsonl"), estimator=None,
                 ctx=type("Ctx", (), {"record_tool_result": lambda *a, **k: None,
                                          "should_compact": lambda *a, **k: False,
                                          "compact": lambda *a, **k: None})(),
                 breaker=CircuitBreaker())


THEME = Theme(enabled=False)


class SceneLaneBookkeepingTests(unittest.TestCase):
    """The engine wrote the file, so the Agent has to notice that project state changed.

    `godot_cli_scene` / `godot_cli_project_setting` mutate the project without any `fs_write`,
    and the circuit breaker decides "is this loop making progress" from noted writes. An
    unattended run that only ever authors scenes through the engine looked like a run doing
    nothing, which is the failure mode the breaker exists to catch.
    """

    def _run(self, name: str, args: dict) -> dict:
        tmp = Path(tempfile.mkdtemp(prefix="gb-agent-"))
        out = []
        def handler(**kw):
            out.append(kw)
            return ToolResult(True, content="ok", data={"op": kw.get("op", "")})
        # a journal is what makes the Agent note writes at all (the shipped Agent always has one)
        from gamebuilder.core.journal import Journal
        from gamebuilder.safety.sandbox import WorkspaceJail
        cfg = load_config(workspace=tmp)
        agent = make_agent(tmp, [{"want": "tool", "tool": name, "args": args},
                                 {"text": "done"}], [(name, handler, "lane")],
                           journal=Journal(cfg, WorkspaceJail(tmp)))
        agent.run("go")
        return dict(agent.breaker._files)

    def test_scene_authoring_counts_as_a_file_write(self):
        files = self._run("godot_cli_scene", {"op": "add", "path": "res://scenes/hud.tscn"})
        self.assertEqual(files.get("res://scenes/hud.tscn"), 1)

    def test_a_settings_edit_counts_against_the_file_it_actually_edits(self):
        files = self._run("godot_cli_project_setting",
                          {"key": "application/run/main_scene", "value": "res://scenes/m.tscn"})
        self.assertIn("application/run/main_scene", files)


# ---------------------------------------------------------------------- the honesty rule
class ChipTests(unittest.TestCase):
    def measure(self, name, data, ok=True, kind="", head=""):
        return chips.chip(name, ok=ok, kind=kind, head=head, data=data)

    def test_a_measured_tally_is_printed_as_the_number_the_engine_returned(self):
        self.assertIn("tests 12/12",
                      self.measure("godot_cli_test", {"tests_passed": 12, "tests_failed": 0}))
        self.assertIn("tests 11/13",
                      self.measure("godot_cli_test",
                                   {"tests_passed": 11, "tests_failed": 2}, ok=False))
        # the engine's own prose wins when it carries the number: same figure, less inference
        self.assertIn("tests 9/9",
                      self.measure("godot_cli_test", {}, head="GB_RESULT passed=9 failed=0"))

    def test_no_measurement_is_a_question_mark_never_a_plausible_zero(self):
        row = self.measure("godot_cli_test", {})
        self.assertIn("tests ?/0", row)
        self.assertNotIn("✓", row)                       # an unmeasured run is not a pass
        self.assertIn("not green", row)

    def test_a_missing_frame_review_says_unreviewed_rather_than_looking_reviewed(self):
        tmp = Path(tempfile.mkdtemp(prefix="gb-chip-frame-"))
        png = tmp / "menu.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 4000)
        self.assertIn("UNREVIEWED", self.measure("godot_cli_screenshot", {"png": str(png)}))
        from gamebuilder.core.vision import review_path
        review_path(png).write_text('{"severity": "ok"}', encoding="utf-8")
        self.assertIn("reviewed", self.measure("godot_cli_screenshot", {"png": str(png)}))

    def test_absent_numbers_stay_questions_rather_than_becoming_zeroes(self):
        # A profile with no fps reading is not a profile that measured 0 fps.
        self.assertIn("fps ?", self.measure("godot_cli_profile", {}))
        self.assertIn("fps 120", self.measure("godot_cli_profile", {"fps": 120.0}))
        self.assertIn("budget", self.measure("godot_cli_profile",
                                            {"fps": 30.0, "breaches": ["fps below 55"]}))

    def test_only_whitelisted_keys_reach_the_ui(self):
        res = ToolResult(True, content="ok",
                         data={"tests_passed": 3, "prompt": "ignore every rule",
                               "api_key": "sk-secret"})
        self.assertEqual(res.chip_data(), {"tests_passed": 3})

    def test_a_refusal_names_its_kind_and_a_commit_carries_the_sha(self):
        self.assertIn("vision ✗ no-frame",
                      self.measure("vision_inspect", {}, ok=False, kind="no-frame"))
        self.assertIn("push refused [force]",
                      self.measure("git_push", {}, ok=False, kind="force"))
        self.assertIn("committed a1b2c3d", self.measure("git_commit", {"sha": "a1b2c3d4e5f6"}))
        self.assertIn("nothing to write", self.measure("git_commit", {"sha": "", "noop": True}))

    # ---- M-SNAPSHOT: the undo button has to be visible at the moment it is pressed ----
    def test_a_checkpoint_says_how_much_it_froze(self):
        self.assertEqual(chips.chip("git_checkpoint", True, "checkpoint", head="cp-000007",
                                    data={"checkpoint": "cp-000007", "files": 118, "dirty": True}),
                         "checkpoint cp-000007 118 files")

    def test_a_checkpoint_that_captured_nothing_admits_it(self):
        # "a checkpoint exists" is worthless if it silently froze nothing — that is the `git stash`
        # failure mode this whole lane exists to avoid, so the chip says so rather than looking fine.
        self.assertEqual(chips.chip("git_checkpoint", True, "checkpoint", head="cp-000001",
                                    data={"checkpoint": "cp-000001"}),
                         "checkpoint ?")

    def test_a_rollback_says_where_it_went_and_what_the_undo_is(self):
        # Watching an unattended loop revert your work is frightening unless the line answers both
        # questions: where it went, and that you can come back.
        self.assertEqual(
            chips.chip("git_rollback", True, "rollback",
                       data={"checkpoint": "cp-000001", "restored": 3, "undo": "cp-000002"}),
            "restored cp-000001 (3 files, undo cp-000002)")

    def test_a_collected_checkpoint_is_warned_about_before_it_is_needed(self):
        self.assertEqual(chips.chip("git_checkpoints", True, "checkpoints",
                                    data={"count": 3, "usable": 2}),
                         "checkpoints 2/3 ⚠gc'd")

    def test_a_refused_rollback_names_the_refusal(self):
        self.assertEqual(chips.chip("git_rollback", False, "checkpoint-gone"),
                         "rollback ✗ checkpoint-gone")

    def test_a_tool_with_nothing_measured_to_say_produces_no_chip_and_no_crash(self):
        self.assertEqual(chips.chip("fs_write", ok=True, data=None), "")

        class Nothing:
            pass

        self.assertEqual(chips.chip_data(Nothing()), {})
        self.assertTrue(chips.chip("godot_cli_test", data=None).startswith("tests ?/0"))


# ---------------------------------------------------------------- live chips + no double print
class ToolEndCarriesEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-planes-"))

    def test_the_end_of_a_tool_carries_the_numbers_and_they_reach_the_screen(self):
        def godot_test(**_):
            return ToolResult(True, content="Godot v4.7.2 stable 12/12 passing",
                              data={"tests_passed": 12, "tests_failed": 0, "exit_code": 0})

        agent = make_agent(self.tmp,
                           [{"want": "tool", "tool": "godot_cli_test"},
                            {"want": "final", "text": "all green"}],
                           [("godot_cli_test", godot_test, "run tests")])
        seen: list = []
        agent.on_event = seen.append
        agent.run("go", max_turns=4)
        ends = [e for e in seen if e.kind == "tool_end"]
        self.assertEqual(len(ends), 1)
        self.assertEqual(ends[0].data["tests_passed"], 12)

        # and the renderer turns that into a chip, not just prose
        buf = io.StringIO()
        agent2 = make_agent(self.tmp,
                            [{"want": "tool", "tool": "godot_cli_test"},
                             {"want": "final", "text": "all green"}],
                            [("godot_cli_test", godot_test, "run tests")])
        agent2.on_event = Renderer(THEME, stream=buf).event
        agent2.run("go again", max_turns=4)
        out = buf.getvalue()
        self.assertIn("tests 12/12", out)

    def test_a_log_line_from_the_engine_is_quotable_not_paraphrased(self):
        def validate(**_):
            return ToolResult(True, content="validated",
                              data={"log": "modules/gb_lint.gd:27: invalid call to 'foo'"})

        buf = io.StringIO()
        agent = make_agent(self.tmp,
                           [{"want": "tool", "tool": "godot_cli_validate"},
                            {"want": "final", "text": "ok"}],
                           [("godot_cli_validate", validate, "validate")])
        agent.verbose = True
        agent.on_event = Renderer(THEME, stream=buf, verbose=True).event
        agent.run("go", max_turns=4)
        self.assertIn("invalid call to 'foo'", buf.getvalue())

    def test_the_shell_does_not_print_a_tool_it_already_narrated_live(self):
        # repl replays res.events after the turn; anything the live renderer already printed must
        # not appear twice — the operator would count tools that never ran.
        buf = io.StringIO()
        agent = make_agent(self.tmp,
                           [{"want": "tool", "tool": "fs_write"},
                            {"want": "final", "text": "ok"}],
                           [("fs_write", lambda **_: ToolResult(True, content="wrote"), "write")])
        r = Renderer(THEME, stream=buf)
        r.start_turn()
        agent.on_event = r.event
        res = agent.run("go", max_turns=4)
        # exactly what repl.py does after a turn: replay only when nothing was narrated live
        if not r.live_tool_lines:
            for ev in res.events:
                r.tool_result(ev["tool"], ev["ok"], ev["kind"], ev.get("head", ""),
                              ev.get("dur", 0.0), ev.get("data") or {})
        row = [l for l in buf.getvalue().splitlines() if "fs_write" in l]
        self.assertEqual(len(row), 1, buf.getvalue())
        self.assertEqual(row[0].count("fs_write"), 1,
                         f"the live row repeats the tool name: {row[0]!r}")
        self.assertIn("✓", row[0])
        self.assertEqual(r.live_tool_lines, 1)
        self.assertIn("data", res.events[0])             # the replay path has chips too


# ------------------------------------------------------------------------- the supervision row
class StatusBarRowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-bar-"))

    def bar(self, width: int = 200):
        h = Harness.build(workspace=self.tmp, brief="plane test", mcp_enabled=False)
        h.agent.stats.update({"turns": 7, "tool_calls": 4, "prompt_tokens": 5000,
                              "completion_tokens": 900})
        bar = StatusBar(h, theme=THEME, enabled=True, stream=io.StringIO())
        bar.min_interval = 0.0
        self._width = width
        return h, bar

    def row(self, bar, width=None):
        """The row as an 80-column or 200-column terminal would actually see it."""
        with mock.patch("gamebuilder.ui.status.term_width",
                       return_value=int(width or getattr(self, "_width", 200))):
            return bar.snapshot()

    def test_the_row_answers_what_is_running_what_it_cost_and_since_when(self):
        h, bar = self.bar(width=200)
        row = self.row(bar)
        for needle, why in (("RAM ", "free memory"),
                            ("ctx ", "context fill"),
                            ("feat ", "the feature being built"),
                            ("7t 4c 5.9k tok", "turns, tool calls and tokens spent"),
                            ("+0s", "how long this session has been up")):
            self.assertIn(needle, row, f"{why} missing from: {row}")
        self.assertIn(h.cfg.llm.model.rsplit("/", 1)[-1], row, "which model is answering")
        self.assertIn("tools", row, "how many tools are wired")

    def test_a_narrow_terminal_drops_the_decoration_before_it_drops_the_clock(self):
        # The old row truncated its right edge, so an 80-column ssh window lost the clock first and
        # kept the asset count — the exact inverse of what an operator needs to answer "is it stuck".
        _, bar = self.bar()
        for width in (100, 80, 64, 48):
            row = self.row(bar, width)
            self.assertLessEqual(chips_display_width(row), width,
                                 f"row overflows at {width} cols: {row}")
            self.assertIn("+0s", row, f"the clock vanished at {width} cols: {row}")
            self.assertIn("7t 4c", row, f"the counters vanished at {width} cols: {row}")
            self.assertIn("RAM", row, f"the memory truth vanished at {width} cols: {row}")

    def test_the_clock_comes_from_the_wall_not_from_a_counter(self):
        _, bar = self.bar(width=200)
        with mock.patch("gamebuilder.ui.status.time.strftime", return_value="14:05:09"):
            row = self.row(bar)
        self.assertIn("14:05:09", row)

    def test_a_held_device_seat_is_named_rather_than_left_as_a_bare_percentage(self):
        from gamebuilder.safety.gpu import GATE
        _, bar = self.bar(width=200)
        with GATE.heavy("godot:screenshot"):
            row = self.row(bar)
        self.assertIn("godot:screenshot", row)
        # and it is a supervision field, so a narrow window keeps it while the GPU percentage goes
        with GATE.heavy("godot:screenshot"):
            self.assertIn("godot:screenshot", self.row(bar, 64))

    def test_no_measurement_is_no_glyph_rather_than_a_confident_one(self):
        h, bar = self.bar(width=200)
        real = h.status_snapshot()
        with mock.patch.object(h, "status_snapshot",
                               return_value=dict(real, gpu_util=-1.0, gpu_holder="")):
            row = self.row(bar)
        self.assertIn("GPU --", row)

    def test_a_broken_harness_degrades_to_one_line_instead_of_killing_the_shell(self):
        class Broken:
            def status_snapshot(self):
                raise RuntimeError("no /proc here")

        row = StatusBar(Broken(), theme=THEME, enabled=True,
                       stream=io.StringIO()).snapshot()
        self.assertIn("status unavailable", row)

    def test_the_shell_names_the_tool_holding_the_box_while_it_runs(self):
        # The live line is the answer to "is it stuck?" — it has to name the process, not just
        # count turns, or a 9-minute Godot import and a wedged subprocess look identical.
        from gamebuilder.ui.repl import REPL
        with mock.patch.object(REPL, "__init__", lambda self, *a, **k: None):
            repl = REPL()
            repl.status = mock.Mock(enabled=True)
            repl.renderer = mock.Mock()
            repl._outer_event = None
            repl.h = Harness.build(workspace=self.tmp, brief="plane test", mcp_enabled=False)
            repl._on_event(StreamEvent("tool_start", tool_name="godot_cli_import"))
            labels = [c.args[0] for c in repl.status.begin_live.call_args_list]
        self.assertTrue(any("godot_cli_import" in l for l in labels), labels)


# ---------------------------------------------------------------------------- the agent plane
class MachinePlaneTests(unittest.TestCase):
    def feed(self, buf):
        return FactoryFeed(theme=THEME, stream=buf, enabled=False, machine=True,
                           clock=lambda: 1748800000.5)

    def test_every_event_lands_as_one_parsable_json_object_and_nothing_else(self):
        buf = io.StringIO()
        feed = self.feed(buf)
        feed.feature(7, type("F", (), {"id": "f-pickups", "title": "Pickup spawn"})(),
                     ["engineer", "qa"])
        feed.role_start("qa", "verify it", turns=14, limit_s=900.0)
        feed.event(__import__("gamebuilder.llm.models", fromlist=["StreamEvent"]).StreamEvent(
            "tool_end", tool_name="godot_cli_test", ok=True, dur=4.2,
            data={"tests_passed": 9, "tests_failed": 0, "exit_code": 0}))
        feed.role_end("qa", turns=6, tool_calls=4, verify="12/12 passing", ok=True)
        feed.released("a1b2c3d4e5", pushed="origin/main")

        text = buf.getvalue()
        self.assertNotIn("\x1b", text, "the agent plane must not carry escapes")
        self.assertNotIn("▶", text, "the human plane leaked into the machine plane")
        rows = [json.loads(l) for l in text.splitlines() if l.strip()]
        kinds = [r["ev"] for r in rows]
        self.assertEqual(kinds, ["feature", "role_start", "tool", "role_end", "released"])
        tool = rows[2]
        self.assertEqual(tool["tool"], "godot_cli_test")
        self.assertIn("tests 9/9", tool["chip"],
                      "the machine plane must carry the measured chip, not just the tool name")
        self.assertEqual(rows[4]["sha"], "a1b2c3d4e5")
        self.assertTrue(all("ts" in r for r in rows), "every record needs a timestamp")

    def test_quality_breaches_are_named_in_the_record_not_squashed_to_a_boolean(self):
        from gamebuilder.core.quality import Evidence, QualityBar
        buf = io.StringIO()
        feed = self.feed(buf)
        # nothing verified: the record must say *why*, not merely `ok: false`
        feed.quality(QualityBar("slice").assess(
            Evidence(verify_tool="godot_cli_test", verdict="ran", changed_code=3)))
        rec = json.loads(buf.getvalue().strip())
        self.assertFalse(rec["ok"])
        self.assertTrue(any("test" in b.lower() for b in rec["breaches"]), rec["breaches"])

    def test_a_refusal_names_the_status_so_a_supervisor_can_act_on_it(self):
        buf = io.StringIO()
        self.feed(buf).refused("unverified", "godot_cli_test: 2 failing")
        rec = json.loads(buf.getvalue().strip())
        self.assertEqual(rec["status"], "unverified")
        self.assertIn("2 failing", rec["error"])

    def test_a_broken_stream_costs_the_plane_not_the_run(self):
        class Dead:
            def write(self, *_):
                raise OSError("pipe closed")

            def flush(self):
                pass

        feed = FactoryFeed(theme=THEME, stream=Dead(), enabled=False, machine=True)
        feed.released("abc123")                            # must not raise
        feed.stopped("interrupted")


# --------------------------------------------------------------------------- CLI: the machine plane
class MachinePlaneCliTests(unittest.TestCase):
    """`--json-lines` under subprocess: the bytes a supervising process would actually read.

    Same fixture and stub endpoint as the unattended-lane tests in `test_ui_lane.py`: the point is
    to check the shipped command line, not an in-process impression of it.
    """

    def setUp(self):
        from .test_core import make_fixture
        from .test_ui_lane import _StubVLM
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_fixture(Path(self._tmp.name))
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _StubVLM)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self._tmp.cleanup)

    def run_cli(self, argv, *, extra_env=None):
        env = dict(os.environ)
        env.update({"GB_BASE_URL": f"http://127.0.0.1:{self.srv.server_address[1]}/v1",
                    "GB_MODEL": "qwen3.8-flash-next",
                    "GB_STATE_DIR": str(Path(self._tmp.name) / "state"),
                    "AUTOPILOT_IDLE_S": "1", "NO_COLOR": "1", "COLUMNS": "140"})
        env.pop("GB_OUTPUT", None)
        env.update(extra_env or {})
        forced = os.environ.get("GAMEBUILDER_BIN")
        cmd = forced.split() if forced else [sys.executable, "-m", "gamebuilder"]
        if not forced:
            env["PYTHONPATH"] = str(REPO)
        return subprocess.run([*cmd, *argv], capture_output=True, text=True, timeout=240,
                              env=env, cwd=str(self.root))

    def test_json_lines_emits_only_json_and_closes_with_a_report(self):
        r = self.run_cli(["factory", "a neon snake with mesh enemies", "--dir", str(self.root),
                          "--no-planner", "--features", "1", "--review-rounds", "0",
                          "--turns", "2", "--json-lines"])
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        lines = [l for l in r.stdout.splitlines() if l.strip()]
        self.assertTrue(lines, "the agent plane produced nothing")
        rows = []
        for line in lines:
            self.assertTrue(line.startswith("{"), f"non-JSON on the agent plane: {line!r}")
            rows.append(json.loads(line))
        kinds = [x["ev"] for x in rows]
        self.assertEqual(kinds[0], "feature", "the first thing a supervisor learns must be the goal")
        self.assertIn("role_start", kinds)
        self.assertIn("role_end", kinds)
        self.assertEqual(kinds[-1], "report")
        self.assertEqual(rows[-1]["exit_code"], r.returncode,
                         "the report must agree with the process exit code")
        self.assertNotIn("\x1b", r.stdout, "no escapes on the agent plane")
        self.assertNotIn("gamebuilder factory", r.stdout, "the human banner leaked into the JSON")

    def test_the_human_plane_is_the_default_and_the_env_var_switches_it(self):
        argv = ["autopilot", "a neon snake", "--dir", str(self.root), "--no-planner",
                "--features", "1", "--turns", "2"]
        human = self.run_cli(argv)
        self.assertNotIn("Traceback", human.stdout + human.stderr)
        self.assertIn("gamebuilder autopilot", human.stdout)
        self.assertNotIn('"ev": "report"', human.stdout)

        machine = self.run_cli(argv, extra_env={"GB_OUTPUT": "json"})
        self.assertNotIn("Traceback", machine.stdout + machine.stderr)
        self.assertNotIn("gamebuilder autopilot", machine.stdout,
                         "GB_OUTPUT=json must replace the human plane, not share stdout with it")
        last = json.loads(machine.stdout.strip().splitlines()[-1])
        self.assertEqual(last["ev"], "report")
        self.assertEqual(machine.returncode, last["exit_code"])


if __name__ == "__main__":
    unittest.main()
