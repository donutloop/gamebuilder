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
from gamebuilder import chips
from gamebuilder.feed import FactoryFeed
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

    def test_a_green_pass_whose_display_cut_dropped_the_tally_still_reads_the_data(self):
        """snake_14122026_A: a green `total=3 passed=3 failed=0 GREEN` run rendered
        `tests ?/0 (no tally — that is not green)`. The green-pass display cut (`diag.summarize`
        at the narrower budget) dropped the mid-line tally, so the chip's text parse found nothing;
        the flat `tests_passed`/`tests_failed` keys — the shape CHIP_KEYS declares and the test
        tool now populates — are the fallback that must survive the cut."""
        # The head exactly as the green-pass cut left it: `total=3` survives, `passed=`/`failed=`
        # were in the dropped middle.
        head = ("GODOT TEST: PASS exit=0 wall=0.3s log=12l tests: total=3 "
                "· ogs/tests-1.out.log [+297 chars dropped]")
        row = self.measure("godot_cli_test", {"tests_passed": 3, "tests_failed": 0}, head=head)
        self.assertIn("tests 3/3", row)
        self.assertIn("✓", row)

    def test_the_test_tool_carries_the_flat_tally_keys_the_chip_reads(self):
        """The other half of the same bug, pinned at the producer: `godot_cli_test` must put the
        tally under the flat keys CHIP_KEYS whitelists, not only under a nested `tests` dict that
        `chip_data()` filters away. Without this the chip's fallback is dead and a green pass whose
        display cut dropped the tally reads `?/0` (snake_14122026_A)."""
        import inspect
        from gamebuilder.tools.godot_cli import GodotCLI
        src = inspect.getsource(GodotCLI.run_tests)
        self.assertIn("tests_passed", src, "the test tool must populate the flat tally key")
        self.assertIn("tests_failed", src, "the test tool must populate the flat tally key")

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

    def test_the_shell_reports_the_exit_code_it_measured(self):
        # In the live run's log every one of the engineer's eleven commands rendered `exit=?` — green
        # and red alike. The chip regexed `exit=` out of the content, and the shell lane writes
        # `(exit 0, 0.0s)` with no `=`, so the pattern never matched anything. The tool had *measured*
        # the code and put it in `data`; the renderer was looking in the prose instead.
        red = chips.chip("shell_run", ok=False, data={"exit": 2, "timed_out": False})
        green = chips.chip("shell_run", ok=True, data={"exit": 0, "timed_out": False})
        self.assertEqual(red, "exit=2")
        self.assertEqual(green, "exit=0")
        self.assertNotEqual(red, green, "a red command may not render like a green one")
        self.assertEqual(chips.chip("shell_run", ok=False, data={"exit": None, "timed_out": True}),
                         "exit=timeout", "a killed command says it was killed, not that it returned")
        self.assertEqual(chips.chip("shell_run", ok=True, data=None), "exit=?",
                         "`?` is reserved for nobody measured it — the live run's only rendering")

    def test_the_exit_code_survives_the_chip_whitelist(self):
        # The renderer is only half of it. `chip_data` keeps the keys in `CHIP_KEYS`, and `exit` was
        # not one of them, so the machine plane and the journal never carried the measurement at all.
        from gamebuilder.tools.base import ToolResult

        res = ToolResult(ok=False, content="$ ls missing", data={
            "exit": 2, "timed_out": False, "stdout": "4 KB of build output"})
        self.assertEqual(chips.chip_data(res), {"exit": 2, "timed_out": False},
                         "the measured code has to be allowed to travel to the screen")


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

        # and the feed turns that into a chip, not just prose — the same measurement, one voice less
        from gamebuilder import chips

        chip = chips.chip("godot_cli_test", ok=True, head="",
                          data={"tests_passed": 12, "tests_failed": 0})
        self.assertIn("12", chip, "a tally that cannot be read is not evidence")
        self.assertIn("✓", chip)
        self.assertEqual(chips.chip("godot_cli_validate", ok=True, head="", data={}),
                         "validate ✓ ? errors",
                         "absence renders as unknown, never as a clean zero")




# ------------------------------------------------------------------------- the supervision row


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


if __name__ == "__main__":
    unittest.main()
