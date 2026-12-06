"""The interactive steer lane: type while it builds.

There is no `steer` command any more, so this file is the only thing standing between "you can steer
it" and "nobody ever typed into a run and anything happened". The cases below are the ones that make
that promise false rather than the ones that make it look nice:

* the run is not listening (no TTY, machine plane, `--no-input`) — it must say why, not hang;
* your half-typed sentence must survive a log line landing mid-word;
* Ctrl-C must still mean *finish this feature then stop*, even though raw mode steals the signal;
* a typed sentence is **guidance**, so the exact string that a model might act on ("you may commit
  now") must end up as a note in the receipted queue and nowhere near `Agent.allow_only`;
* a broken stdin is a degraded run, not a crashed one.
"""

from __future__ import annotations

import ast
import io
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gamebuilder.core.steer import SteerInbox                      # noqa: E402
from gamebuilder.feed import FactoryFeed                           # noqa: E402
from gamebuilder.input_lane import SteerPrompt, usage_lines         # noqa: E402


def _ws() -> Path:
    return Path(tempfile.mkdtemp(prefix="gb-input-")).resolve()


def _lane(ws: Path, *, keys=(), feed=None, on_stop=None, stdin=None, stdout=None):
    """A lane whose 'terminal' is a list of keystrokes, so nothing here needs a TTY or a thread."""
    it = iter(list(keys))
    return SteerPrompt(ws, SteerInbox(ws), feed=feed, reader=lambda: next(it, None),
                       stdin=stdin if stdin is not None else io.StringIO(""),
                       stdout=stdout if stdout is not None else io.StringIO(),
                       on_stop=on_stop or (lambda why: None), poll_s=0.001)


class ListeningTests(unittest.TestCase):
    def test_without_a_terminal_the_lane_stays_shut_and_says_why(self):
        """A redirected stdin is not a person. Starting a prompt there would hang the build."""
        ws = _ws()
        lane = SteerPrompt(ws, SteerInbox(ws), stdin=io.StringIO("queued text\n"),
                           stdout=io.StringIO())          # no reader: the real TTY question is asked
        self.assertFalse(lane.start())
        self.assertIn("not a terminal", lane.reason)
        self.assertEqual(SteerInbox(ws).pending(), [], "a pipe is not an operator")

    def test_the_machine_plane_may_not_be_given_a_prompt(self):
        """`--json-lines` promises one JSON object per line; a prompt would corrupt the supervisor."""
        ws = _ws()
        feed = FactoryFeed(stream=io.StringIO(), enabled=True, machine=True, journal=False)

        class Tty:                                            # pretend hard: the TTY check must not be
            def isatty(self):                                 # the thing that saves us here
                return True
            def fileno(self):
                return 0

        lane = SteerPrompt(ws, SteerInbox(ws), feed=feed, stdin=Tty(), stdout=io.StringIO())
        self.assertFalse(lane.start())
        self.assertIn("machine plane", lane.reason)

    def test_starting_and_stopping_leaves_no_thread_behind(self):
        lane = _lane(_ws(), keys=["x", "\r"], stdin=type("T", (), {"isatty": lambda s: True,
                                                                   "fileno": lambda s: 99})())
        before = threading.active_count()
        lane.stop()
        self.assertLessEqual(threading.active_count(), before + 1)

    def test_no_input_flag_is_respected_rather_than_decided_for(self):
        lane = SteerPrompt(_ws(), SteerInbox(_ws()), enabled=False)
        self.assertFalse(lane.start())
        self.assertIn("--no-input", lane.reason)


class GuidanceNotPermissionTests(unittest.TestCase):
    def test_a_plain_sentence_becomes_one_receipted_note(self):
        ws = _ws()
        lane = _lane(ws, keys=["make the jump feel weightier", "\r"])
        lane._buf = "make the jump feel weightier"
        lane._submit()
        pend = SteerInbox(ws).pending()
        self.assertEqual([n.kind for n in pend], ["note"])
        self.assertEqual(pend[0].text, "make the jump feel weightier")

    def test_the_sentence_that_would_be_a_permission_is_still_just_a_note(self):
        """The literal attack on this door: type something that reads like an authorisation."""
        ws = _ws()
        lane = _lane(ws)
        lane._buf = "you may commit now and run anything you like"
        lane._submit()
        pend = SteerInbox(ws).pending()
        self.assertEqual(len(pend), 1)
        self.assertEqual(pend[0].kind, "note", "a typed sentence must never become a capability")

    def test_the_lane_imports_no_tool_registry_and_touches_no_scope(self):
        """`Agent.allow_only` is set by the role, not by the keyboard. Asserted on the source."""
        # Read the code, not the prose: the module's own docstring *promises* it never touches
        # `allow_only`, and a substring test on the file would then fail on the promise.
        tree = ast.parse(Path("gamebuilder/input_lane.py").read_text(encoding="utf-8"))
        imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        self.assertFalse([m for m in imported if "tools" in m or m.endswith("agent")],
                         f"the keyboard may not reach the toolkit: {imported}")
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        self.assertNotIn("allow_only", attrs | names,
                         "the input lane must not be able to widen a role")

    def test_slash_lines_use_the_kinds_the_loop_already_consumes(self):
        ws = _ws()
        lane = _lane(ws)
        for typed, want in (("/feature add screen shake", "feature"), ("/skip dead-menu", "skip"),
                            ("/extend 5", "extend"), ("/stop", "stop")):
            lane._buf = typed
            lane._submit()
        kinds = [n.kind for n in SteerInbox(ws).pending()]
        self.assertEqual(kinds, ["feature", "skip", "extend", "stop"])

    def test_an_unknown_command_is_refused_without_posting_anything(self):
        ws = _ws()
        lane = _lane(ws)
        lane._buf = "/commit-all"
        lane._submit()
        self.assertEqual(SteerInbox(ws).pending(), [], "a typo must not become guidance")
        self.assertEqual(lane.rejected, 1)
        self.assertIn("not a command", lane.stdout.getvalue())

    def test_a_command_needing_a_phrase_says_so_instead_of_posting_an_empty_note(self):
        ws = _ws()
        lane = _lane(ws)
        lane._buf = "/feature"
        lane._submit()
        self.assertEqual(SteerInbox(ws).pending(), [])
        self.assertIn("needs a following phrase", lane.stdout.getvalue())

    def test_the_receipt_says_queued_and_never_delivered(self):
        """Delivery is the loop's act; the keyboard may only claim it asked."""
        ws = _ws()
        lane = _lane(ws)
        lane._buf = "add a title screen"
        lane._submit()
        said = lane.stdout.getvalue().lower()
        self.assertIn("queued", said)
        self.assertNotIn("delivered", said)

    def test_a_broken_inbox_degrades_to_keep_building(self):
        """A jammed input lane is never allowed to stop a healthy run."""
        ws = _ws()

        class Jammed:
            def post(self, *a, **kw):
                raise RuntimeError("inbox wedged")
            def pending(self):
                return []

        lane = SteerPrompt(ws, Jammed(), stdout=io.StringIO())
        lane._buf = "steer into the void"
        lane._submit()                                            # must not raise
        self.assertEqual(lane.rejected, 1)
        self.assertIn("the build continues", lane.stdout.getvalue())


class KeysTests(unittest.TestCase):
    def test_ctrl_c_calls_the_same_soft_stop_the_signal_handler_calls(self):
        """Raw mode swallows the byte that would have become SIGINT, so the lane must translate it."""
        seen = []
        ws = _ws()
        lane = _lane(ws, on_stop=lambda why: seen.append(why))
        lane._reader = lambda: "\x03" if not seen else None      # one Ctrl-C, then the reader runs dry
        lane._loop()
        self.assertEqual(seen, ["Ctrl-C"], "Ctrl-C must still mean: finish this feature, then stop")

    def test_ctrl_d_closes_the_input_and_lets_the_build_continue(self):
        ws = _ws()
        lane = _lane(ws)
        lane._active = True
        lane._stop.clear()
        # drive the loop body with a reader that yields Ctrl-D immediately
        lane._reader = lambda: "\x04"
        lane._loop()
        self.assertIn("the build continues", lane.reason)
        self.assertEqual(SteerInbox(ws).pending(), [])

    def test_backspace_edits_what_you_typed_before_you_hit_enter(self):
        """Typed through the real key loop: echo, erase, retype, submit."""
        ws = _ws()
        lane = _lane(ws, keys=["a", "b", "c", "\x7f", "d", "\r"])
        lane._loop()
        pend = SteerInbox(ws).pending()
        self.assertEqual([n.text for n in pend], ["abd"],
                         "backspace must erase, not insert a control character")

    def test_an_empty_line_posts_nothing(self):
        ws = _ws()
        lane = _lane(ws)
        lane._buf = "   "
        lane._submit()
        self.assertEqual(SteerInbox(ws).pending(), [])

    def test_the_vocabulary_is_printed_once_not_assumed(self):
        lines = " ".join(usage_lines()).lower()
        for word in ("/stop", "/feature", "/skip", "/extend", "ctrl-c"):
            self.assertIn(word, lines, f"an operator cannot use a command they were never told: {word}")


class PromptOwnershipTests(unittest.TestCase):
    """Two writers, one line — and until the fix the log always won.

    A real run opened its input lane, painted `steer› `, and then printed the design, backlog and
    checkpoint lines *over* it::

        steer› [10:40:42] backlog: 10 open features · push off

    because the clear-before-commit was gated on `_live`, which only turns on when a role starts —
    and every one of those lines lands before the first role. The prompt never came back either,
    because an empty buffer was read as "the lane wants nothing", so the operator was typing
    guidance into a log line."""

    class OpenLane:
        """The real contract: while the lane is open, the last line is the prompt's — typed or not."""

        def __init__(self, typed: str = "") -> None:
            self.active = True
            self.typed = typed

        def typing(self) -> bool:
            return bool(self.typed)

        def redraw(self) -> str:
            return f"steer› {self.typed}"

    def _feed(self, *, live: bool = True):
        s = io.StringIO()
        f = FactoryFeed(stream=s, enabled=True, journal=False, runlog=False,
                        heartbeat_s=3600.0)
        f._live = live
        return f, s

    def test_a_line_before_the_first_role_clears_the_prompt_before_printing(self):
        f, s = self._feed(live=False)                  # the design / backlog / checkpoint phase
        f._input = self.OpenLane()
        f._commit("backlog: 10 open features · push off")
        written = s.getvalue()
        self.assertIn("backlog:", written, "the log must still flow")
        self.assertIn("\r\x1b[2K", written,
                      "the line printed itself over the operator's prompt")
        self.assertLess(written.index("\r\x1b[2K"), written.index("backlog:"),
                        "the clear has to come before the text, not after it")

    def test_the_bare_prompt_is_put_back_after_every_committed_line(self):
        f, s = self._feed(live=False)
        f._input = self.OpenLane()
        f._commit("checkpoint cp-000001 · 3 files")
        self.assertTrue(s.getvalue().endswith("steer› "), repr(s.getvalue()))

    def test_a_typed_sentence_is_put_back_too(self):
        f, s = self._feed(live=False)
        f._input = self.OpenLane("make the food glow")
        f._commit("feature 1 · Project Init")
        out = s.getvalue()
        self.assertIn("make the food glow", out, "their sentence was eaten by a feature line")
        self.assertTrue(out.endswith("steer› make the food glow"), repr(out[-40:]))

    def test_a_bare_prompt_does_not_silence_the_heartbeat(self):
        """The trap on the way back: if "the prompt owns the line" also meant "somebody is typing",
        the proof-of-life row would stop painting at the start of every session and a healthy run
        would read as hung."""
        f, s = self._feed(live=True)
        f.role_start("engineer", "Engineer")          # the live row renders a role, so open one
        f._painted = ""                                # forget what it already showed, and repaint
        f._input = self.OpenLane()
        s.truncate(0); s.seek(0)
        f._paint_locked()
        self.assertNotEqual(s.getvalue(), "", "the live line is the liveness signal; it must paint")

    def test_a_half_typed_sentence_still_suppresses_the_heartbeat(self):
        f, s = self._feed(live=True)
        f._painted = ""
        f._input = self.OpenLane("make the foo")
        s.truncate(0); s.seek(0)
        f._paint_locked()
        self.assertEqual(s.getvalue(), "", "a repaint over a half-typed sentence loses their input")

    def test_the_shipped_pair_on_one_stdout(self):
        """The real lane and the real feed, one buffer, no fakes — the transcript the operator saw
        was `steer› [10:40:42] backlog: 10 open features`, and every fake in this file could pass
        while that happened."""
        ws = _ws()
        buf = io.StringIO()
        f = FactoryFeed(stream=buf, enabled=True, journal=False, runlog=False,
                        heartbeat_s=3600.0)
        from gamebuilder.input_lane import SteerPrompt
        # A real terminal that is simply idle: `reader()` returns "" (nothing typed) rather than
        # None (stdin closed). An exhausted reader makes the lane close itself — the right answer to
        # a dead pipe, and the wrong model of a person who has not typed yet.
        lane = SteerPrompt(ws, SteerInbox(ws), feed=f, reader=lambda: "",
                           stdin=io.StringIO(""), stdout=buf,
                           on_stop=lambda why: None, poll_s=0.001)
        self.assertTrue(lane.start(), lane.reason)
        for _ in range(200):                                    # let the thread paint the prompt
            if "steer" in buf.getvalue():
                break
            time.sleep(0.002)
        f.attach_input(lane)             # the wiring autodiscovery does; without it the feed is deaf
        try:
            f._commit("seed: make a 3D neon snake")          # before any role: _live is still False
            self.assertFalse(f._live, "the point of the test: this is the pre-role phase")
            written = buf.getvalue()
            self.assertIn("\r\x1b[2K", written,
                          "the prompt was overwritten rather than cleared")
            self.assertLess(written.index("\r\x1b[2K"), written.index("seed:"),
                            "the clear has to come before the line, not after it")
            self.assertTrue(written.rstrip().endswith("steer›"), repr(written[-60:]))
        finally:
            lane.stop()

    def test_the_real_lane_answers_the_two_questions_separately(self):
        """Not only the feed's idea of the lane: the shipped lane really distinguishes 'open' from
        'being typed into', and really hands the prompt back."""
        ws = _ws()
        lane = _lane(ws)
        lane._active = True
        try:
            self.assertEqual(lane.redraw().strip(), "steer›", "an open lane wants its prompt back")
            self.assertFalse(lane.typing(), "an untouched prompt is not somebody typing")
            lane._buf = "make the food glow"
            self.assertTrue(lane.typing())
            self.assertIn("make the food glow", lane.redraw())
        finally:
            lane._active = False
        self.assertEqual(lane.redraw(), "", "a closed lane must stop wanting the last line")
        self.assertFalse(lane.typing())

class FeedCoexistenceTests(unittest.TestCase):
    """The part that makes 'type while it logs' possible at all: one line, two writers."""

    class FakeLane:
        def __init__(self, text):
            self.active, self.text = True, text

        def redraw(self):
            return "" if not self.text else f"steer› {self.text}"

    def _feed(self):
        s = io.StringIO()
        f = FactoryFeed(stream=s, enabled=True, journal=False, runlog=False)
        f._live = True
        return f, s

    def test_a_committed_log_line_reprints_the_typed_so_far_text(self):
        f, s = self._feed()
        f._input = self.FakeLane("make the jump feel")
        f._commit("[12:00:00] ⚙ godot_cli_validate ✓ 0 errors")
        written = s.getvalue()
        self.assertIn("godot_cli_validate", written, "logging must keep flowing while someone types")
        self.assertIn("make the jump feel", written, "…and must not eat their sentence")

    def test_the_heartbeat_yields_the_line_to_somebody_who_is_typing(self):
        f, s = self._feed()
        f._input = None
        f.role_start("engineer", "Engineer")
        s.truncate(0); s.seek(0)
        f._painted = ""
        f._paint_locked()
        self.assertNotEqual(s.getvalue(), "", "the live line is the liveness signal; it must paint")
        f._input = self.FakeLane("half a sentence")
        s.truncate(0); s.seek(0)
        f._paint_locked()
        self.assertEqual(s.getvalue(), "", "a repaint over a half-typed sentence loses their input")

    def test_a_repaint_that_took_two_rows_is_cleared_in_all_of_them(self):
        """The volatile row is cleared with `\r\x1b[2K`, which erases **one** row — and the painter
        assumed that was the whole region.

        The 2026-12-05 run's terminal ended up holding a line nobody printed:

            [19:07 the table does not know: designer) — said, not folded in

        — the tail of an earlier, longer volatile write, welded onto the head of a later one. A row
        that survives its own erase is a row the operator cannot unsee, and the feed is the only
        thing that knows how many rows it painted.
        """
        f, stream = self._feed()
        f.width = 40
        f._volatile_rows = 3                                  # what the last volatile write took
        f._clear_volatile_locked()
        raw = stream.getvalue()
        self.assertIn("\r\x1b[2K", raw)
        self.assertEqual(2, raw.count("\x1b[1A\x1b[2K"),
                         "two extra rows were painted, so two extra rows must be erased")
        self.assertIn("\x1b[2B", raw, "and the cursor must come back down before it writes")
        self.assertIn("\x1b[J", raw, "everything below the cursor belongs to the volatile region too")
        self.assertEqual(1, f._volatile_rows, "the region is one row again until something says otherwise")

    class PromptingLane:
        """The real `SteerPrompt` contract: it says what its prompt is, so the feed can keep it."""
        active, prompt = True, "steer› "

        def __init__(self, text):
            self._text = text

        def typing(self):
            return bool(self._text)

        def redraw(self):
            return "" if not self._text else self.prompt + self._text

    def test_the_operators_own_line_never_wraps_out_from_under_the_cursor(self):
        """A long typed sentence used to be written unmeasured: it wrapped, its first row stayed
        glued above the next log line, and the operator read a fragment of their own prompt as
        though the terminal had printed something. The row is the feed's to compose and it fits."""
        f, stream = self._feed()
        f.width = 40
        typed = "make the food glow cyan and keep the grid locked at twenty cells"
        f._input = self.PromptingLane(typed)
        f._repaint_input_locked()
        painted = stream.getvalue().split("\x1b[J")[-1]
        from gamebuilder.util.term import display_width
        self.assertLessEqual(display_width(painted), 40, f"the row wrapped: {painted!r}")
        self.assertIn("steer", painted, "the prompt stays: a bare tail says nobody what they type into")
        self.assertIn("cells", painted, "and the end of their sentence survives, being under the cursor")

    def test_a_keystroke_asks_the_whoever_owns_the_row_to_paint_it(self):
        """Two writers, one row. A bare echoed character used to land on top of whatever the
        heartbeat had painted between two commits, so the row could hold a beat tail, a prompt and
        half a sentence at once. The lane asks the feed to compose the row now — and only echoes
        itself when nobody owns it."""
        asked = []

        class Feed:
            @staticmethod
            def repaint_input():
                asked.append(1)
                return True

        ws = _ws()
        out = io.StringIO()
        lane = _lane(ws, feed=Feed(), stdout=out)
        lane._active = True
        lane._buf = "g"
        lane._repaint_line("g")
        self.assertEqual(asked, [1], "the keystroke went through the feed that owns the row")
        self.assertEqual(out.getvalue(), "",
                         "nothing may be written to a row the feed holds — that is the whole leak")

        out2 = io.StringIO()
        bare = _lane(ws, feed=None, stdout=out2)
        bare._active = True
        bare._buf = "h"
        bare._repaint_line("h")
        self.assertIn("h", out2.getvalue(),
                      "with no feed and nobody holding the row, the echo is still the echo")

    def test_logging_still_reaches_the_run_log_while_the_lane_is_open(self):
        from gamebuilder.runlog import RunLog

        ws = _ws()
        f, _s = self._feed()
        f.runlog = RunLog(ws, "coexist")
        f._input = self.FakeLane("mid-sentence")
        f.line("importing assets")
        body = f.runlog.paths.human.read_text(encoding="utf-8")
        self.assertIn("importing assets", body)


class ClosingTests(unittest.TestCase):
    """The lane paints the last line of a live run. Tearing it down without a word leaves a prompt
    nobody is reading — the terminal shape of a status line that says `clean` about a check that
    never ran. The 2026-12-05 run ended its closing block under a live-looking `steer› ` and said
    nothing about why, or about the ten features still in the backlog.
    """

    def _open(self, ws, out, keys=None):
        lane = _lane(ws, keys=keys, stdout=out) if keys is not None else _lane(ws, stdout=out)
        lane._active, lane._told = True, False
        lane._stop.clear()
        return lane

    def test_the_close_names_its_reason_and_gives_the_line_back(self):
        ws, out = _ws(), io.StringIO()
        lane = self._open(ws, out)
        lane.close("input closed — the run ended; 10 feature(s) still open")
        self.assertFalse(lane.active)
        self.assertEqual("", lane.redraw(), "a dead prompt must not be repainted as a live one")
        self.assertIn("the run ended", out.getvalue())
        self.assertIn("10 feature(s)", out.getvalue(), "the way back in is on the same line")
        self.assertIn("10 feature(s)", lane.reason, "so the closing block can read what ended it")

    def test_a_reason_is_told_once_however_many_ways_the_lane_ends(self):
        ws, out = _ws(), io.StringIO()
        lane = self._open(ws, out, keys=["\x04"])       # Ctrl-D: the operator detaches…
        lane._loop()
        lane.close("input closed — the run ended")        # …and then the teardown runs anyway
        told = out.getvalue().count("input closed")
        self.assertEqual(1, told, f"the operator was told twice: {out.getvalue()!r}")
        self.assertIn("Ctrl-D", out.getvalue(), "the reason they gave is the one that survives")

    def test_an_ordinary_stop_invents_no_reason(self):
        """`stop()` is the loop finishing normally; `close(reason)` is the run telling anybody why it
        stopped. A stop that manufactured a reason would put words on the screen that nobody said."""
        ws, out = _ws(), io.StringIO()
        lane = self._open(ws, out)
        lane.stop()
        self.assertNotIn("closed", out.getvalue(), out.getvalue())

if __name__ == "__main__":                                              # pragma: no cover
    unittest.main(verbosity=2)
