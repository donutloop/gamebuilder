"""The diagnostic-shorting lane: excerpts may exist, silent ones may not.

Every test here is a shape the 26-hour `snake` run actually hit. The run's own line::

    ✗ ⚙ godot_cli_test 0.2s [godot-tests] FAIL exit=1 wall=0.2s log=9l
      tests: total=3 passed=2 failed=1 RED FAI…

is the whole indictment: a Godot verdict prints its tally first and `FAIL
tests/test_boot.gd::test_scene_has_content: expected true: blockout food present` further down, so
one 110-character head cut — feeding the screen, the JSON plane *and* the journal at once — hid the
only fact that explained the run. Debugging outranks typography; these tests keep it that way.
"""
from __future__ import annotations

import contextlib
import io
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "gamebuilder"))

from gamebuilder.runlog import RunLog                                      # noqa: E402
from gamebuilder.util import diag                                          # noqa: E402
from gamebuilder.tools.godot_log import (GodotError, GodotTestTally,        # noqa: E402
                                        GodotVerdict)

#: The verdict text exactly as the tool produced it on 2026-12-01 (whitespace already flattened
#: by the feed). The failing assertion is the point of the whole fixture.
# The tool's own newlines are part of the fixture: a Godot verdict is a small report, and the
# feed used to flatten it into one paragraph *before* cutting, which is how the cut landed
# wherever it landed rather than on the lines that mattered.
INCIDENT = ("GODOT TEST: FAIL  exit=1 wall=0.2s log=9l\n"
            "tests: total=3 passed=2 failed=1 RED\n"
            "  FAIL tests/test_boot.gd::test_scene_has_content: expected true: blockout food present\n"
            "  | GB_ASSERT: expected true: blockout food present\n"
            "full log: /home/x/.gamebuilder/godot/logs/tests-20261201-045001.err.log")
#: what the old cut produced — kept so the regression states its own evidence
INCIDENT_FLAT = " ".join(INCIDENT.split())
NEEDLE = "expected true: blockout food present"


class ClipTests(unittest.TestCase):
    def test_a_cut_keeps_both_ends_when_it_can_afford_to(self):
        text = "start " + ("noise " * 200) + "THE ACTUAL EXCEPTION"
        out = diag.clip(text, 120)
        self.assertTrue(out.startswith("start"), out)
        self.assertIn("THE ACTUAL EXCEPTION", out)

    def test_when_only_one_end_fits_it_is_the_front_because_that_names_the_subject(self):
        """Head-weighted on purpose: `tests/test_boot.gd::test_scene_has_content:` is the part you
        can act on, and the multi-line case is handled line-by-line by summarize() anyway."""
        text = "start " + ("noise " * 200) + "THE ACTUAL EXCEPTION"
        self.assertTrue(diag.clip(text, 40).startswith("start"))

    def test_a_cut_always_names_how_much_is_missing(self):
        for limit in (24, 40, 80, 110, 200, 600):
            out = diag.clip("x" * 900, limit)
            self.assertIn("dropped", out, (limit, out))
            self.assertRegex(out, r"\[\+\d", (limit, out))
            self.assertNotIn("…", out, "an ellipsis is not an accounting")

    def test_the_budget_is_a_request_and_the_accounting_is_not(self):
        # Below a couple of dozen characters there is no room for both an excerpt and the sentence
        # admitting it. The sentence wins: a truncated admission is a lie, not a preview.
        self.assertIn("dropped", diag.clip("y" * 300, 8))

    def test_the_budget_is_honoured_once_there_is_room_for_both(self):
        for limit in (30, 60, 110, 240):
            out = diag.clip("log line one\n" * 40, limit)
            self.assertLessEqual(len(out), limit, (limit, out))

    def test_a_clip_points_at_the_whole_bytes_when_a_file_holds_them(self):
        out = diag.clip("z" * 800, 140, full="/tmp/.gamebuilder/godot/logs/x.log")
        self.assertIn("/tmp/.gamebuilder/godot/logs/x.log", out)

    def test_short_text_is_handed_back_untouched(self):
        for text in ("", "ok", "12 passed", "no project.godot under GodotProject/"):
            self.assertEqual(diag.clip(text, 100), text)
            self.assertEqual(diag.summarize(text, 100), text)

    def test_a_cut_lands_on_a_word_where_it_can(self):
        out = diag.clip("the quick brown fox jumps over the lazy dog " * 8, 120)
        head = out.split(" · ")[0]
        self.assertNotIn("lazz", head)
        self.assertTrue(head.endswith("the") or head.endswith("dog") or " " in head[-6:], head)


class SummarizeTests(unittest.TestCase):
    def test_the_line_naming_the_failure_survives_the_feed_budget(self):
        """THE regression. The old `text[:110]` kept the scoreboard and lost the assertion, so
        neither the model, the terminal nor the journal ever saw which test was red."""
        self.assertNotIn(NEEDLE, INCIDENT[:110])                    # the old cut really did lose it
        self.assertIn(NEEDLE, diag.summarize(INCIDENT, 110))
        self.assertIn("test_scene_has_content", diag.summarize(INCIDENT, 110))

    def test_a_scoreboard_line_never_buys_its_way_over_a_diagnosis(self):
        """`tests: … RED` matches the failure vocabulary but names nothing; the line carrying a
        file and a message has to win at every budget."""
        self.assertIn("test_boot.gd", diag.summarize(INCIDENT, 60))

    def test_the_kept_lines_stay_in_the_order_the_tool_printed_them(self):
        text = ("SCRIPT ERROR: parse failed\n"
                "res://scripts/player.gd:42 - Invalid call to score()\n"
                "note: everything else in the run was fine")
        out = diag.summarize(text, 200)
        self.assertLess(out.index("SCRIPT ERROR"), out.index("Invalid call"))

    def test_everything_dropped_is_counted_not_hidden(self):
        out = diag.summarize("noise line to skip\n" * 30 + "FAIL: the real thing", 60)
        self.assertIn("dropped", out)
        self.assertIn("FAIL: the real thing", out)

    def test_nothing_is_claimed_as_dropped_when_nothing_was(self):
        out = diag.summarize("FAIL thing: boom\nfull log: /tmp/x.log", 400)
        self.assertNotIn("dropped", out)
        self.assertIn("boom", out)

    def test_the_worst_budget_shows_the_front_of_the_best_line_not_the_tally(self):
        out = diag.summarize(INCIDENT, 40)
        self.assertTrue(out.startswith("FAIL tests/"), out)   # the subject, clipped, not the scoreboard
        self.assertIn("dropped", out)

    def test_a_one_line_input_is_clipped_rather_than_summarized_into_nothing(self):
        out = diag.summarize("x" * 400, 80)
        self.assertLessEqual(len(out), 80)
        self.assertIn("dropped", out)


class DebugSwitchTests(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in diag.DEBUG_ENV}

    def tearDown(self):
        for key, val in self._saved.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val

    def test_gb_diag_lifts_every_budget_at_once(self):
        os.environ["GB_DIAG"] = "1"
        self.assertEqual(diag.clip("q" * 5000, 30), "q" * 5000)
        self.assertEqual(diag.summarize(INCIDENT, 20), INCIDENT)

    def test_gb_debug_is_the_same_switch_because_operators_type_both(self):
        os.environ["GB_DEBUG"] = "1"
        self.assertTrue(diag.verbose())
        self.assertEqual(diag.clip("w" * 900, 40), "w" * 900)

    def test_zero_means_off_rather_than_a_truthy_string(self):
        os.environ["GB_DIAG"] = "0"
        self.assertFalse(diag.verbose())
        self.assertIn("dropped", diag.clip("e" * 900, 60))


class MakeTheBoxDebuggableTests(unittest.TestCase):
    """`log.debug("why we dropped it", exc_info=True)` appears all over this package and had no
    handler to reach: Python's last-resort printer shows WARNING and throws the rest away. These are
    the tests for the switch that changed that."""

    def setUp(self):
        import logging
        self.logging = logging
        self.root = logging.getLogger("gamebuilder")
        self._saved = {k: os.environ.get(k) for k in list(diag.DEBUG_ENV) + [diag.LOG_LEVEL_ENV]}
        self._handlers = list(self.root.handlers)
        self._level = self.root.level
        for k in list(diag.DEBUG_ENV) + [diag.LOG_LEVEL_ENV]:
            os.environ.pop(k, None)

    def tearDown(self):
        self.root.handlers[:] = self._handlers
        self.root.setLevel(self._level)
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_the_default_stays_quiet_because_the_feed_owns_the_terminal(self):
        self.assertEqual(diag.configure_logging(), self.logging.WARNING)

    def test_debug_on_makes_the_invisible_reasons_arrive(self):
        os.environ["GB_DEBUG"] = "1"
        self.assertEqual(diag.configure_logging(), self.logging.DEBUG)
        probe = self.logging.getLogger("gamebuilder.probe")
        with self.assertLogs("gamebuilder.probe", level="DEBUG") as caught:
            probe.debug("the ledger stayed empty because %s", "a TypeError")
        self.assertIn("a TypeError", "".join(caught.output))

    def test_the_flag_the_operator_can_type_is_wired_into_the_one_command(self):
        """`--log-level` used to be a floor for the run-log file only, so the flag that says
        "explain yourself" explained nothing on stderr."""
        src = (ROOT / "gamebuilder" / "cli.py").read_text(encoding="utf-8")
        calls = [i for i in range(len(src)) if src.startswith("diag.configure_logging(", i)]
        self.assertTrue(calls, "the one command stopped configuring logging at all")
        self.assertTrue(any("log_level" in src[i:i + 400] for i in calls),
                        "no call honours --log-level, so the flag that says "
                        "\"explain yourself\" explains nothing")
        self.assertTrue(any("configure_logging()" in src[i:i + 24] for i in calls),
                        "GB_DEBUG=1 must work on the paths that never reach an argument")

    def test_a_quieter_first_call_does_not_lock_the_louder_one_out(self):
        """The idempotency guard used to apply only the *first* level, so `GB_DEBUG=1` read at
        import time silently swallowed a later `--log-level debug` — the flag reported success and
        printed nothing. Both calls must retune the handler they already installed."""
        diag.configure_logging()                                  # default: warning
        diag.configure_logging(force_level="debug")                # the flag, applied afterwards
        probe = self.logging.getLogger("gamebuilder.after-the-flag")
        with self.assertLogs("gamebuilder.after-the-flag", level="DEBUG") as caught:
            probe.debug("the flag took")
        self.assertIn("the flag took", "".join(caught.output))
        stderr_handler = [h for h in self.root.handlers if getattr(h, "_gb_handler", False)]
        self.assertTrue(stderr_handler and stderr_handler[0].level == self.logging.DEBUG,
                        "the terminal handler kept the first call's level")

    def test_configuring_twice_does_not_print_every_line_twice(self):
        diag.configure_logging()
        before = len(self.root.handlers)
        diag.configure_logging()
        diag.configure_logging(force_level="debug")
        self.assertEqual(len(self.root.handlers), before, "logging setup is not idempotent")

    def test_a_swallowed_exception_lands_in_the_run_log_with_its_traceback(self):
        import tempfile
        from gamebuilder.runlog import RunLog
        with tempfile.TemporaryDirectory() as tmp:
            log = RunLog(Path(tmp), session="debug-test", min_level="debug")
            self.assertEqual(diag.install_log_bridge(log), len(diag.BRIDGE_LEVELS))
            probe = self.logging.getLogger("gamebuilder.evidence")
            try:
                raise KeyError("sha256:deadbeef")
            except KeyError:
                probe.debug("artefact missing from the ledger", exc_info=True)
            log.close(reason="test over")
            body = chr(10).join(p.read_text(encoding="utf-8") for p in
                           sorted((Path(tmp) / ".gamebuilder").rglob("*.jsonl")) if p.is_file())
            self.assertIn("artefact missing from the ledger", body)
            self.assertIn("KeyError", body, "a bridged record without its traceback is a shrug")
            self.assertIn("sha256:deadbeef", body)

    def test_the_bridge_stays_out_of_the_megaphones_way(self):
        """WARNING and above already have an owner (the feed's red line, the client's one retry
        sentence). A second voice for one fact is the bug this project keeps re-documenting."""
        import tempfile
        from gamebuilder.runlog import RunLog
        with tempfile.TemporaryDirectory() as tmp:
            log = RunLog(Path(tmp), session="quiet-test", min_level="debug")
            diag.install_log_bridge(log)
            self.logging.getLogger("gamebuilder.client").warning("retrying the completion")
            log.close(reason="test over")
            files = [p for p in (Path(tmp) / ".gamebuilder").rglob("*.jsonl")]
            body = chr(10).join(p.read_text(encoding="utf-8") for p in files)
            self.assertNotIn("retrying the completion", body)


class EngineBriefTests(unittest.TestCase):
    """The engine lane's own report — what the model reads for every boot on the box."""

    def _verdict(self, **over):
        kw = dict(kind="test", ok=False, exit_code=1, wall_s=0.2,
                  tests=GodotTestTally(total=3, passed=2, failed=1, failures=[
                      {"name": "tests/test_boot.gd::test_scene_has_content", "message": NEEDLE}]),
                  log_path="/tmp/logs/tests.log", log_lines=9)
        kw.update(over)
        return GodotVerdict(**kw)

    def test_a_failing_assertion_reaches_the_brief_whole(self):
        self.assertIn(NEEDLE, self._verdict().brief())

    def test_an_overlong_message_is_cut_with_an_accounting_and_a_pointer(self):
        v = self._verdict(tests=GodotTestTally(
            total=1, passed=0, failed=1,
            failures=[{"name": "t::long", "message": "expected " + ("very " * 400) + "true"}]))
        brief = v.brief()
        self.assertIn("dropped", brief)
        self.assertIn("/tmp/logs/tests.log", brief)

    def test_a_dropped_warning_says_it_was_dropped(self):
        v = self._verdict(warnings=[GodotError(file=f"f{i}.gd", line=i, severity="warning",
                                               message=f"noise {i}") for i in range(9)])
        brief = v.brief()
        self.assertIn("warnings: 9", brief)
        self.assertIn("not listed", brief)

    def test_a_truncated_failure_list_says_so(self):
        v = self._verdict(tests=GodotTestTally(
            total=20, passed=0, failed=20,
            failures=[{"name": f"t::f{i}", "message": "boom"} for i in range(20)]))
        self.assertIn("failing test(s) not listed", v.brief())


class ThreeAudiencesTests(unittest.TestCase):
    """One tool report, three consumers: the terminal line, the machine plane and the journal. They
    used to share a single 110-character cut, which is how a diagnosis vanished from all of them at
    once. Now the screen gets the *diagnosis* and the records get the *bytes*."""

    def setUp(self):
        import tempfile
        from gamebuilder.feed import FactoryFeed
        from gamebuilder.llm.models import StreamEvent
        from gamebuilder.core.activity import ActivityJournal
        from gamebuilder.util.term import Theme
        self._tmp = tempfile.TemporaryDirectory()
        self.StreamEvent = StreamEvent
        self.buf = io.StringIO()
        self.ws = Path(self._tmp.name)
        self.j = ActivityJournal(self.ws, clock=lambda: 1000.0)
        self.j.run_opened(mode="factory", seed="3d neon snake")
        self.j.role_started("qa", "verify the feature")
        self.feed = FactoryFeed(theme=Theme(enabled=True), stream=self.buf, enabled=True,
                                tool_lines=True, width=200, heartbeat_s=3600.0,
                                clock=lambda: 1000.0, journal=self.j)
        # a feed only narrates a role that has opened: `event()` returns early until then, which is
        # how this test quietly asserted nothing at all the first time it ran
        self.feed.role_start("qa", "verify the feature")
        self.feed.event(StreamEvent("tool_start", tool_name="godot_cli_test"))

    def tearDown(self):
        self._tmp.cleanup()

    def _finish(self, text):
        self.feed.event(self.StreamEvent("tool_end", tool_name="godot_cli_test", ok=False,
                                         dur=0.2, text=text, reason="godot-tests"))
        return self.buf.getvalue()

    def _journal_tool_rows(self):
        import json
        p = self.ws / ".gamebuilder" / "live" / "events.jsonl"
        rows = [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
        return [r for r in rows if r.get("kind") == "tool"]

    def test_the_screen_shows_the_line_that_names_the_failure(self):
        screen = self._finish(INCIDENT)
        self.assertIn("test_scene_has_content", screen)
        self.assertIn(NEEDLE, screen)
        # and the scoreboard it used to show is still there for the tools that only have one
        self.assertIn("godot_cli_test", screen)

    def test_the_journal_holds_the_whole_report_not_the_screen_line(self):
        self._finish(INCIDENT + "\n" + ("extra engine noise " * 400 + "\n") * 12)
        rows = self._journal_tool_rows()
        self.assertTrue(rows, "the feed stopped journalling tool completions")
        stored = rows[-1]["text"]
        self.assertIn(NEEDLE, stored)
        self.assertIn("dropped", stored, "a shortened record must say it was shortened")
        self.assertGreater(len(stored), 3000, "the journal is not a 200-char note")

    def test_the_machine_plane_carries_the_text_a_script_can_grep(self):
        """A supervisor parses this plane instead of the screen; if it carries only the screen's
        110 characters, the process watching the run is deader than the terminal."""
        import json
        from gamebuilder.feed import FactoryFeed
        from gamebuilder.util.term import Theme
        buf = io.StringIO()
        feed = FactoryFeed(theme=Theme(enabled=False), stream=buf, enabled=False, tool_lines=True,
                           width=200, heartbeat_s=3600.0, clock=lambda: 1000.0,
                           journal=self.j, machine=True)
        feed.role_start("qa", "verify the feature")
        feed.event(self.StreamEvent("tool_start", tool_name="godot_cli_test"))
        feed.event(self.StreamEvent("tool_end", tool_name="godot_cli_test", ok=False, dur=0.2,
                                    text=INCIDENT, reason="godot-tests"))
        plane = [json.loads(l) for l in buf.getvalue().splitlines() if l.startswith("{")]
        tool = [r for r in plane if r.get("ev") == "tool"]
        self.assertTrue(tool, "no tool row on the machine plane")
        self.assertIn(NEEDLE, tool[-1]["text"])
        self.assertIn("test_scene_has_content", tool[-1]["head"])

    def test_the_cut_may_eat_the_prose_but_never_the_words_saying_it_was_cut(self):
        """`[+203 chars, 4 lines dropped]` is not a decoration that may be sliced away.

        The live run's tool line ended `[+203 chars, 4 lines dro…`: the display cut spent its columns
        on the accounting and cut *it*, so the one sentence that told the operator how much of the
        engine's verdict they were not being shown was itself missing. The body gives way and the
        accounting survives; a line that hides that it is an excerpt is the lie this lane exists to
        remove, and the mutation is a one-character one: `ell` back on the accounting and this fails.
        """
        from gamebuilder.util.term import truncate_to, display_width

        body = "FAIL tests/test_boot.gd::test_scene_has_content: " + ("x" * 200)
        acct = "  [+203 chars, 4 lines dropped]"
        cut = truncate_to(body + acct, 110)
        self.assertTrue(cut.endswith(acct.strip()), f"the accounting did not survive: {cut!r}")
        self.assertLessEqual(display_width(cut), 110, "the line still has to fit the terminal")
        self.assertIn("FAIL tests/test_boot.gd", cut, "and it still has to name the subject")

    def test_a_red_pass_gets_enough_line_to_hold_the_verdict_and_the_accounting(self):
        """The screen budget and the display budget are one number, or the accounting wins and the
        diagnosis loses — which is exactly the trade the live run made at 110 columns."""
        from gamebuilder.feed import _TOOL_LINE
        from gamebuilder.util import diag

        self.assertGreaterEqual(_TOOL_LINE, 140,
                                "a red tool line narrower than this cannot hold a verdict and its "
                                "drop accounting, and the accounting is not optional")
        head = diag.summarize(INCIDENT, _TOOL_LINE)
        self.assertIn(NEEDLE, head, "the line that names the failure must survive the screen budget")
        self.assertIn("dropped", head, "and so must the words saying there is more elsewhere")

    def _finish_with_metrics(self, tool, metrics, *, ok=True):
        self.feed.event(self.StreamEvent("tool_start", tool_name=tool))
        self.feed.event(self.StreamEvent("tool_end", tool_name=tool, ok=ok, dur=0.2,
                                         text="done", metrics=dict(metrics)))
        return self._journal_tool_rows()[-1]

    def test_the_journal_records_what_the_seat_said_not_what_the_filename_suggests(self):
        """`heavy=` on a row used to come from `name.startswith("godot_cli_")`, and the live run's
        journal reads `godot_cli_status … tool_started args={} heavy=true` — for a tool that answered
        in 0.0 s without taking the seat, the engine or a completion. The gate now answers the
        question, `False` included; only when the gate could not be read may the field be absent, and
        absence must never be rendered as either of the two answers it could have been."""
        row = self._finish_with_metrics("godot_cli_status", {"box_pass": False})
        self.assertIs(row.get("box_pass"), False,
                      "an offline read journalled as a device pass blames the wrong thing")
        row = self._finish_with_metrics("godot_cli_validate", {"box_pass": True, "box_tools": 1})
        self.assertIs(row.get("box_pass"), True)
        row = self._finish_with_metrics("godot_cli_screenshot", {})
        self.assertNotIn("box_pass", row,
                         "no measurement is unknown, and unknown is not written as `False`")

    def test_a_tool_that_said_little_is_recorded_exactly_as_it_said_it(self):
        self._finish("ok")
        self.assertEqual(self._journal_tool_rows()[-1]["text"], "ok")


class JournalTests(unittest.TestCase):
    """The behavioural half of the last test: not "the source mentions text=", but the bytes a
    human reads back at 04:00 actually contain the diagnosis."""

    def setUp(self):
        import tempfile
        from gamebuilder.core.activity import ActivityJournal
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        self.j = ActivityJournal(self.ws)
        self.j.run_opened(mode="factory", seed="3d neon snake")
        self.j.role_started("qa", "verify the feature")

    def tearDown(self):
        self._tmp.cleanup()

    def _last(self):
        import json
        lines = (self.ws / ".gamebuilder" / "live" / "events.jsonl").read_text(
            encoding="utf-8").splitlines()
        return [json.loads(l) for l in lines if l.strip()][-1]

    def test_a_tools_whole_report_lands_in_the_journal(self):
        long_text = "GODOT TEST: FAIL exit=1  tests: total=3 passed=2 failed=1 RED   " + (
            "FAIL tests/test_boot.gd::test_scene_has_content: " + NEEDLE + "\n") * 40
        self.j.tool_finished("godot_cli_test", ok=False, dur_s=0.2, kind="godot-tests",
                             head="tests: total=3 RED", chip="chip", args={}, text=long_text)
        rec = self._last()
        self.assertIn(NEEDLE, rec["text"])             # the diagnosis is in the record
        self.assertNotIn(NEEDLE, rec["head"])          # the screen line stays a screen line

    def test_a_report_that_fits_is_stored_verbatim(self):
        self.j.tool_finished("fs_read", ok=True, dur_s=0.1, head="ok", chip="", args={},
                             text="read 42 lines")
        self.assertEqual(self._last()["text"], "read 42 lines")

    def test_the_budget_is_generous_but_it_is_a_budget(self):
        self.j.tool_finished("godot_cli_eval", ok=False, dur_s=1.0, head="x", chip="", args={},
                             text="r" * 20000)
        stored = self._last()["text"]
        self.assertLess(len(stored), 5000)
        self.assertIn("dropped", stored)

    def test_the_journal_still_never_raises_into_the_loop(self):
        # the lane's standing rule, re-asserted now that it accepts arbitrary model-shaped text
        for weird in (None, object(), 17, b"bytes", ["a", "b"], {"k": "v"}):
            self.j.tool_finished("x", text=weird)      # must not raise into the loop
        self.j.run_closed(reason="done")


class LaneIntegrityTests(unittest.TestCase):
    def test_nothing_that_decides_anything_reads_an_excerpt(self):
        """diag renders; it decides. A gate scoring a *shortened* diagnostic is a gate that can be
        fooled by the shortening, so the wall `core/runlog.py` holds applies here too."""
        # The list is the *scorers*: the modules whose output decides whether a claim stands. The
        # renderers (blackboard's shared brief, activity's journal, prompts) are allowed to shorten
        # what they show — shortening is exactly their job, once the shortening admits itself.
        base = ROOT / "gamebuilder" / "core"
        for name in ("quality.py", "acceptance.py", "guard.py", "circuit.py", "livelock.py",
                     "evidence.py", "insights.py", "lessons.py", "steer.py", "quality_bar.py",
                     "art_direction.py", "feel.py"):
            f = base / name
            if not f.exists():
                continue
            src = f.read_text(encoding="utf-8")
            self.assertNotIn("import diag", src, f"{name} may not read an excerpt to decide")
            self.assertNotIn("util.diag", src, f"{name} may not read an excerpt to decide")

def _rows(path):
    import json
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


class SingleTerminalVoiceTests(unittest.TestCase):
    """One fact, one voice — including *who* is allowed to say it out loud.

    The live run printed the same planner refusal twice in the same second, two column widths, one
    with a clock and one without, both in red, straight over the `steer› ` prompt (07:33:02). The
    client already learned this lesson (`llm/client.py` logs its retry at WARNING **only when no UI
    is listening**); the module-wide fallback stderr handler had not, so every `log.warning` this
    package owns — the planner's drops, the missing contract, the unreadable queue — reached the
    terminal twice while the feed was doing its job.
    """

    def _record(self, level: int = logging.WARNING):
        return logging.LogRecord("gamebuilder.planner", level, __file__, 1,
                                 "planner refused: %s", ("x",), None)

    def test_the_fallback_handler_is_the_voice_only_while_no_ui_is_listening(self):
        h = logging.StreamHandler(io.StringIO())
        h.addFilter(diag.ui_voice_filter)
        before = diag.ui_listening()
        try:
            diag.ui_listening(True)                    # a feed owns the terminal
            self.assertFalse(h.filter(self._record()),
                             "the screen printed the sentence and the fallback printed it again")
            diag.ui_listening(False)
            self.assertTrue(h.filter(self._record()),
                            "with no feed attached, the fallback is the only voice and must speak")
        finally:
            while diag.ui_listening():
                diag.ui_listening(-1)

    def test_the_attaching_is_counted_not_booleaned(self):
        # A feed that detaches inside another feed must not hand the terminal back to stderr while
        # the outer one is still painting.
        before = diag.ui_listening()
        try:
            while diag.ui_listening():
                diag.ui_listening(-1)
            diag.ui_listening(True)
            diag.ui_listening(True)
            diag.ui_listening(-1)
            self.assertTrue(diag.ui_listening(), "one feed left standing, and the fallback went quiet")
            diag.ui_listening(-1)
            self.assertFalse(diag.ui_listening())
            diag.ui_listening(-1)                      # cannot go negative and un-silence forever
            self.assertFalse(diag.ui_listening())
        finally:
            while diag.ui_listening():
                diag.ui_listening(-1)
            diag.ui_listening(before if before else None)

    def test_a_run_that_reconfigures_logging_twice_still_has_exactly_one_stderr_voice(self):
        # The CLI configures logging, and a nested/resumed run configures it again. Without the
        # per-handler guard the second call stacks a second voice and every warning doubles — the
        # bug this class exists to keep shut, in its original shape.
        root = logging.getLogger()
        n0 = sum(1 for h in root.handlers
                 if type(h).__name__ == "StreamHandler"
                 and getattr(h, "_gb_diag_stderr", None) is True)
        diag.configure_logging(force_level="warning")
        diag.configure_logging(force_level="warning")
        n1 = sum(1 for h in root.handlers
                 if type(h).__name__ == "StreamHandler"
                 and getattr(h, "_gb_diag_stderr", None) is True)
        self.assertEqual(n0, n1, "configure_logging stacked a second fallback handler")
        for h in root.handlers:
            if getattr(h, "_gb_diag_stderr", None) is True:
                self.assertEqual(sum(1 for f in h.filters
                                     if getattr(f, "_ui_voice_filter", None) is diag.ui_voice_filter),
                                 1, "the same handler got the voice filter twice")

    def test_the_bridge_names_the_line_it_captured_not_the_verb(self):
        tmp = Path(tempfile.mkdtemp(prefix="gb-diag-bridge-"))
        # The bridge carries the records below the feed's own stream (DEBUG); the log must be open
        # at that floor or the row is swallowed on the way in, which is the other half of rule 44.
        rl = RunLog(tmp, session="bridge", enabled=True, min_level="debug")
        handlers = logging.getLogger("gamebuilder").handlers
        added = [h for h in handlers if getattr(h, "_gb_bridge", False)]
        try:
            diag.install_log_bridge(rl)
            logging.getLogger("gamebuilder.autopilot").debug("planner refused: %s", "an item")
            events = _rows(rl.paths.machine)
        finally:
            for h in [h for h in logging.getLogger("gamebuilder").handlers
                      if getattr(h, "_gb_bridge", False) and h not in added]:
                logging.getLogger("gamebuilder").removeHandler(h)
            rl.close()
        row = [e for e in events if str(e.get("text", "")).startswith("gamebuilder.autopilot")]
        self.assertTrue(row, f"the bridge wrote nothing: {events}")
        # `event` is an identity (which module spoke), not the sentence and not the literal "log":
        # the closing block quotes the first row the floor hid, and every bridged line used to be
        # named `log`, which told a reader nothing.
        self.assertEqual(row[0]["event"], "log.autopilot", row[0])
        self.assertIn("planner refused: an item", row[0]["text"])
        self.assertEqual(row[0]["level"], "debug", row[0])

    def test_the_module_needs_nothing_beyond_the_standard_library(self):
        src = (ROOT / "gamebuilder" / "util" / "diag.py").read_text(encoding="utf-8")
        for line in src.splitlines():
            if line.startswith(("import ", "from ")) and "__future__" not in line:
                root = line.split()[1].split(".")[0]
                self.assertIn(root, ("os", "re", "sys", "time", "json", "logging", "dataclasses",
                              "typing"),
                              f"diag grew a dependency: {line}")




if __name__ == "__main__":
    unittest.main(verbosity=2)
