"""Can an operator watch the unattended lanes? This file is the machine's answer.

The bug these tests exist for: `gamebuilder factory` printed one `team:` line per feature and then
said nothing until the feature's result row. A role session is minutes long — a Godot import, a
Blender batch, an 18-turn engineer — so "running the engine" and "wedged forever" produced the same
terminal, and nobody could answer "what is it doing *right now*".

What is asserted, in the order it hurts:

1. **While a role holds the box** the stream already names the role and the tool executing. The
   snapshot is taken from inside the fake session, before `Agent.run()` returns, so a feed that
   only narrates after the fact fails here.
2. **The beat keeps moving when nothing else does** — elapsed against budget, turns, tokens, RAM —
   by repaint on a TTY and by throttled plain lines on a pipe.
3. **Every committed line carries the clock**, so `… | tee run.log` is a timeline afterwards.
4. **A pipe sees no escapes at all**: a repaint into `tee` is garbage.
5. **A terminal that breaks cannot break the run**, and a role that dies cannot leak its spinner.
6. **`Agent` really emits `tool_end`** — without that event the UI is blind for exactly the longest
   part of a turn, and no amount of rendering downstream fixes it.

All sessions are fakes on an injected clock; nothing here sleeps and nothing needs an endpoint.
"""

from __future__ import annotations

import io
import json
import re
import logging
import shutil
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.core.agent import TurnResult                                # noqa: E402
from gamebuilder.core.factory import GameFactory                             # noqa: E402
from gamebuilder.harness import Harness                                      # noqa: E402
from gamebuilder.llm.models import StreamEvent                               # noqa: E402
from gamebuilder.feed import FactoryFeed                          # noqa: E402
from gamebuilder.util.term import Theme                                      # noqa: E402

from .test_core import make_fixture                                          # noqa: E402
from .test_factory import GOOD_QA, FakeGit, RoleAgent, RoleHarness, TeamFactory, make  # noqa: E402
from .test_cli_lane import StreamingClient                                    # noqa: E402

STAMP = re.compile(r"\[\d{2}:\d{2}:\d{2}\]")
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
NOW = [1_700_000_000.0]


def strip(s: str) -> str:
    return ANSI.sub("", s)


def last_paint(raw: str) -> str:
    """The volatile line as it stood after everything else was written (split before stripping)."""
    return strip(raw.rsplit("\r\x1b[2K", 1)[-1])


def committed(out: str) -> list[str]:
    """The lines the operator can still read after everything settled — the print history."""
    return [l for l in strip(out.replace("\r\x1b[2K", "\n")).splitlines() if l.strip()]


def beats(out: str) -> list[str]:
    """Heartbeat lines committed to a pipe — the proof-of-life channel."""
    return [l for l in out.splitlines() if l.lstrip().startswith(".. ")]


def make_feed(stream, *, enabled: bool = True, quiet: bool = False,
              width: int = 160) -> FactoryFeed:
    """A feed on a buffer with a hand-driven clock and a heartbeat that beats only when told."""
    return FactoryFeed(theme=Theme(enabled=enabled), stream=stream, enabled=enabled,
                       clock=lambda: NOW[0], heartbeat_s=3600.0,        # never race the assertions
                       quiet_s=0.0 if quiet else 25.0, tool_lines=not quiet,
                       width=width, mem_probe=lambda: 96.5)


# ------------------------------------------------------------------ fakes ---
class LiveAgent(RoleAgent):
    """A role session that emits what a real `Agent` emits — and records what the operator could
    see at the moment a tool was still in flight."""

    def __init__(self, session, behaviour, harness, stream):
        super().__init__(session, behaviour, harness)
        self.stream = stream
        self.stats = {"turns": 0, "tool_calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
        self.seen_in_flight: list[str] = []

    def run(self, brief: str = "", max_turns: int = 60, abort=None,
            steering=None) -> TurnResult:
        emit = getattr(self, "on_event", None) or (lambda ev: None)
        self.stats.update({"turns": 3, "prompt_tokens": 9100, "completion_tokens": 420})
        emit(StreamEvent("delta", text="writing the pickup spawner "))
        emit(StreamEvent("tool_start", tool_name="godot_cli_test"))
        self.seen_in_flight.append(self.stream.getvalue())        # ← the point of this whole file
        emit(StreamEvent("tool_end", tool_name="godot_cli_test", ok=True, dur=12.5,
                         text="godot_cli_test: 12 passed, 0 failed"))
        return super().run(brief, max_turns=max_turns, abort=abort)


class LiveHarness(RoleHarness):
    def __init__(self, *a, stream=None, **kw):
        super().__init__(*a, **kw)
        self.agent = LiveAgent(self.session, kw.get("behaviour") or {}, self, stream)


class LiveTeam(TeamFactory):
    def __init__(self, *a, stream=None, **kw):
        super().__init__(*a, **kw)
        self.stream = stream

    def __call__(self, **kwargs):
        h = LiveHarness(stream=self.stream, behaviour=self.behaviour, verdicts=self.verdicts,
                        git=self.git, shared=self.shared, **kwargs)
        self.built.append(h)
        return h


def team_run(tmp: Path, feed=None, *, stream=None, enabled=True, quiet=False, behaviour=None,
             git=None, title="Player can jump", harness_factory=None, clock=None):
    """One feature through the whole team, narrated by a feed the caller can inspect."""
    stream = stream if stream is not None else io.StringIO()
    cfg, ledger, gf = make(tmp)
    cfg.autopilot.minutes_per_feature = 2.0            # 2 min/feature ÷ 5 roles = 24 s per role
    ledger.add(title)
    gf.harness_factory = harness_factory or LiveTeam(
        stream=stream, behaviour=behaviour or {"qa": GOOD_QA}, verdicts=["approve"],
        git=git or FakeGit({}))
    feed = feed or make_feed(stream, enabled=enabled, quiet=quiet)
    gf.progress = feed
    gf.reporter = lambda m: feed.line(m)
    if clock is not None:
        gf.clock = clock                    # drive the feature's bill instead of waiting on it
    try:
        rep = gf.run("neon snake", max_features=1)
    finally:
        feed.stop_role()
    return rep, feed, stream, gf


class NarrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-feed-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        NOW[0] = 1_700_000_000.0

    # ---- 1. visible *while* it runs: the regression this file exists for ----
    def test_the_running_role_and_its_in_flight_tool_are_on_screen(self):
        rep, feed, stream, gf = team_run(self.tmp)
        # `built[0]` is the feature's git lane (it takes the checkpoint before anybody edits), so the
        # role session is looked up by role rather than by position.
        designer = next(h for h in gf.harness_factory.built if h.role == "designer")
        in_flight = strip(designer.agent.seen_in_flight[0])
        self.assertIn("feature 1", in_flight)
        self.assertIn("designer", in_flight)
        self.assertIn("⚙ godot_cli_test", in_flight)      # the tool holding the box, right now
        self.assertIn("9,520 tok", in_flight)             # and what it has cost so far
        self.assertEqual(rep.done, 1, "narration must not change the verdict")

    def test_the_live_line_carries_elapsed_time_turns_tokens_and_the_host(self):
        stream = io.StringIO()
        feed = make_feed(stream, enabled=True)
        feed.role_start("engineer", "implements the feature", turns=18, limit_s=120.0,
                        stats={"turns": 4, "prompt_tokens": 9000, "completion_tokens": 800})
        NOW[0] += 47.0
        feed.beat()
        raw = stream.getvalue()
        out = last_paint(raw)
        self.assertIn("engineer", out)
        self.assertIn("implements the feature", out)
        self.assertIn("turn 4/18", out)
        self.assertIn("9,800 tok", out)
        self.assertIn("47s/2m00s", out)                   # elapsed against the role's budget
        self.assertIn("waiting on the model", out)
        self.assertIn("\r\x1b[2K", raw)                   # it really is a repaint, not a reprint

    def test_the_turn_count_is_the_present_not_a_snapshot_of_the_opening(self):
        """`turn 0/18` for a role that had run eleven turns was a snapshot, not a reading.

        Lanes hand the feed a callable now; the number is read when the line is painted. This
        asserts it actually moves, because a counter that only ever prints what the session had
        done before it started is worse than no counter — it answers "is it making progress?"
        with a lie.
        """
        stream = io.StringIO()
        feed = make_feed(stream, enabled=True)
        live = {"turns": 0, "prompt_tokens": 500, "completion_tokens": 40}
        feed.role_start("engineer", "implements the feature", turns=0, limit_s=120.0,
                        stats=lambda: dict(live))
        feed.beat()
        self.assertNotIn("turn ", last_paint(stream.getvalue()),
                         "nothing has run yet, so no turn segment may be on the line")
        NOW[0] += 30.0
        live["turns"] = 11
        feed.beat()
        out = last_paint(stream.getvalue())
        self.assertIn("turn 11", out, f"the counter never advanced: {out}")
        self.assertNotIn("turn 11/", out,
                         "no one asked for a ceiling, so no ceiling may be printed")

    def test_a_cap_someone_asked_for_is_still_shown_as_a_ceiling(self):
        stream = io.StringIO()
        feed = make_feed(stream, enabled=True)
        feed.role_start("qa", "runs the engine's own checks", turns=18, limit_s=120.0,
                        stats=lambda: {"turns": 6})
        feed.beat()
        self.assertIn("turn 6/18", last_paint(stream.getvalue()))

    def test_free_memory_shows_up_when_it_is_news_and_not_otherwise(self):
        """The RAM segment used to be permanent wallpaper, and permanence is why nobody read it.

        A number that never changes trains the operator to skip the whole line — including the
        part that changes, which is the tool holding the box. So it appears at the AGENTS.md host
        floor (10-12 GiB) and disappears above it. Both states are asserted here, because "the
        host fact is on the line when it matters" is the property; "it is always on the line" was
        never the property, just the implementation.
        """
        def paint(ram):
            stream = io.StringIO()
            feed = make_feed(stream, enabled=True)
            feed.ram_warn_gib = 12.0
            feed.mem_probe = lambda: ram
            feed.role_start("engineer", "implements the feature")
            feed.beat()
            return last_paint(stream.getvalue())

        self.assertIn("ram 9.4Gi", paint(9.4), "below the floor the operator must see it")
        self.assertNotIn("ram ", paint(96.5), "a healthy host must not occupy the live line")

    def test_a_retry_reason_expires_instead_of_becoming_wallpaper(self):
        """`retry 4/4` painted for two minutes is a fact about thirty seconds ago.

        The segment exists to answer "is it hung?" — so it has to say *now*, or it answers the
        wrong question with a confident number. Once the retries are spent the request is simply in
        flight again, and the line goes back to saying that.
        """
        stream = io.StringIO()
        feed = make_feed(stream, enabled=True)
        feed.attach()
        try:
            feed.role_start("engineer", "implements the feature")
            feed.waiting("empty · retry 4/4 in 7s")
            self.assertIn("↻", strip(stream.getvalue()))
            NOW[0] += 6.0                             # the back-off is over; the wait is not
            feed._paint()
            after = strip(stream.getvalue()).rstrip().splitlines()[-1]
            self.assertNotIn("↻", after, "a stale retry reason is still on screen")
            self.assertIn("waiting on the model", after)
        finally:
            feed.detach()

    def test_a_beat_moves_the_spinner_and_a_repeated_line_writes_nothing(self):
        """Two writes, two different jobs: the frame says the box is alive, dedup says quiet.

        The frame advances on the heartbeat rather than on every repaint, because the heartbeat is
        the thing whose liveness it advertises. A repaint that rewrites identical bytes is flicker
        the operator cannot distinguish from the last line, so it is dropped.
        """
        stream = io.StringIO()
        feed = make_feed(stream, enabled=True)
        feed.attach()
        try:
            feed.role_start("engineer", "implements the feature")
            first = stream.getvalue()
            feed._paint()                                   # nothing changed: not one more byte
            self.assertEqual(stream.getvalue(), first)
            feed.beat()                                     # the heartbeat: alive, still same text
            self.assertNotEqual(stream.getvalue(), first, "the spinner never turned")
            feed._tool = "godot_cli_validate"               # a real change reaches the line
            feed._paint()
            self.assertIn("godot_cli_validate", strip(stream.getvalue()).splitlines()[-1])
        finally:
            feed.detach()

    def test_silence_still_produces_a_beat(self):
        stream = io.StringIO()
        feed = make_feed(stream, enabled=True)
        feed.role_start("qa", "runs the engine's own checks")
        before = stream.getvalue()
        NOW[0] += 30.0
        feed.beat()
        self.assertNotEqual(before, stream.getvalue(), "the beat must move on its own")
        self.assertIn("30s", strip(stream.getvalue()))

    def test_tool_durations_are_billed_to_the_role_that_ran_them(self):
        rep, feed, stream, gf = team_run(self.tmp)
        lines = strip(stream.getvalue()).splitlines()
        qa = [l for l in lines if "✓ qa" in l or "✗ qa" in l]
        self.assertTrue(qa, "the QA role never closed its line")
        bill = qa[-1]
        self.assertIn("godot_cli_test", bill)
        self.assertIn("12s", bill)                       # the 12.5 s pass, billed to the role
        self.assertIn("3t 4c", bill)

    def test_every_committed_line_carries_the_clock(self):
        rep, feed, stream, gf = team_run(self.tmp)
        lines = [l for l in strip(stream.getvalue()).splitlines() if l.strip()]
        stamped = [l for l in lines if STAMP.search(l)]
        self.assertGreaterEqual(len(stamped), 6, f"too little narration: {lines}")
        unstamped = [l for l in lines if not STAMP.search(l)]
        self.assertTrue(all("team:" in l for l in unstamped),
                        f"only the roster under a feature header may be unstamped: {unstamped}")

    def test_a_role_that_dies_closes_the_live_region_and_says_why(self):
        class BoomAgent(LiveAgent):
            def run(self, brief="", max_turns=60, abort=None, steering=None):
                raise RuntimeError("blender exploded")

        class BoomHarness(RoleHarness):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self.agent = BoomAgent(self.session, kw.get("behaviour") or {}, self, None)

        class BoomTeam(TeamFactory):
            def __call__(self, **kwargs):
                h = BoomHarness(behaviour=self.behaviour, verdicts=self.verdicts, git=self.git,
                                shared=self.shared, **kwargs)
                self.built.append(h)
                return h

        with self.assertLogs("gamebuilder.factory", "ERROR") as logs:
            rep, feed, stream, gf = team_run(
                self.tmp, harness_factory=BoomTeam(behaviour={"qa": GOOD_QA}, git=FakeGit({})))
        self.assertTrue(any("blender exploded" in m for m in logs.output),
                        "the crash must also be a logged diagnostic, not just a screen line")
        out = strip(stream.getvalue())
        self.assertIn("blender exploded", out)
        self.assertIn("✗", out)
        self.assertFalse(feed._live, "the volatile region outlived its role")
        self.assertIsNone(feed._thread, "the heartbeat thread outlived its role")

    def test_a_narrow_terminal_loses_the_prose_not_the_tool(self):
        stream = io.StringIO()
        feed = make_feed(stream, enabled=True, width=64)
        feed.role_start("engineer", "implements the feature exactly as designed",
                        turns=18, limit_s=120.0,
                        stats={"turns": 4, "prompt_tokens": 9000, "completion_tokens": 800})
        feed.event(StreamEvent("tool_start", tool_name="godot_cli_validate"))
        NOW[0] += 47.0
        feed.beat()
        out = last_paint(stream.getvalue())
        self.assertIn("engineer", out)
        self.assertIn("⚙ godot_cli_validate", out)          # the fact that matters stays
        self.assertIn("47s/2m00s", out)
        self.assertNotIn("implements the feature", out)      # the prose is what gives way

    def test_the_heartbeat_thread_is_gone_when_the_role_ends(self):
        stream = io.StringIO()
        feed = make_feed(stream, enabled=True)
        feed.role_start("artist", "produces the meshes")
        th = feed._thread
        self.assertIsNotNone(th)
        feed.stop_role()
        self.assertIsNone(feed._thread)
        self.assertFalse(th.is_alive(), "a heartbeat thread outlived its role")
        feed.stop_role()                                   # idempotent: the loop calls it from finally

    def test_a_broken_terminal_degrades_instead_of_killing_the_feature(self):
        class Exploding:
            """A pipe that dies mid-run — `less`, a closed ssh, a full tmpfs on `tee`."""

            def __init__(self, limit=8):
                self.limit, self.n, self.buf = limit, 0, io.StringIO()

            def write(self, s):
                self.n += 1
                if self.n > self.limit:
                    raise OSError("stream closed")
                self.buf.write(s)

            def flush(self):
                pass

            def isatty(self):
                return True

            def getvalue(self):
                return self.buf.getvalue()

        stream = Exploding()
        feed = make_feed(stream, enabled=True)
        err = io.StringIO()
        with redirect_stderr(err):
            rep, feed, _s, gf = team_run(self.tmp, feed=feed, stream=stream)
        self.assertEqual(rep.outcomes[0].status, "done",
                         "a broken feed must never change what the loop shipped")
        self.assertTrue(feed._broken)
        self.assertFalse(feed._live)
        self.assertIn("narration off", err.getvalue(),
                      "losing the terminal must be said out loud, not silently swallowed")
    def test_a_role_with_a_missing_toolchain_is_skipped_by_name_and_reason(self):
        cfg, ledger, gf = make(self.tmp)
        ledger.add("Add a mesh-based enemy with material variants")   # art keywords → artist joins
        stream = io.StringIO()
        feed = make_feed(stream, enabled=True)
        gf.harness_factory = LiveTeam(stream=stream, behaviour={"qa": GOOD_QA},
                                      verdicts=["approve"], git=FakeGit({}))
        gf.progress = feed
        gf.reporter = lambda m: feed.line(m)
        gf._caps_present = lambda needs: False          # this box has no Blender, say so
        gf.run("neon snake", max_features=1)
        out = strip(stream.getvalue())
        # the role column and the reason, not the old "name: reason" prose — a skipped role
        # must be identifiable by name and by why, which is what this lane is for
        self.assertIn("artist", out)
        self.assertIn("skipped — no blender on this box", out)
        self.assertNotIn("▶ artist", out, "a skipped role must not open a session")


class PipedOutputTests(unittest.TestCase):
    """`gamebuilder factory … | tee run.log`: no escapes, and still enough to read afterwards."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-feed-pipe-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        NOW[0] = 1_700_000_000.0

    def test_a_pipe_sees_no_escapes_and_no_carriage_returns(self):
        rep, feed, stream, gf = team_run(self.tmp, enabled=False)
        raw = stream.getvalue()
        self.assertNotIn("\x1b", raw)
        self.assertNotIn("\r", raw)
        self.assertIn("feature 1", raw)
        self.assertIn("qa", raw)
        self.assertIn("godot_cli_test", raw)              # the tool bill survives without a TTY

    def test_quiet_keeps_the_timeline_and_drops_the_chatter(self):
        rep, feed, stream, gf = team_run(self.tmp, enabled=False, quiet=True)
        out = stream.getvalue()
        self.assertNotIn("\x1b", out)
        self.assertIn("feature 1", out)
        self.assertNotIn("⚙", out)
        feed.role_start("engineer", "implements the feature")
        NOW[0] += 600.0
        feed.beat()
        self.assertEqual(beats(feed.stream.getvalue()), [],
                         "--quiet must not emit heartbeat lines")

    def test_a_long_role_reports_for_itself_on_a_pipe(self):
        stream = io.StringIO()
        feed = make_feed(stream, enabled=False)
        feed.quiet_s = 30.0
        feed.role_start("engineer", "implements the feature", turns=18,
                        stats={"turns": 2, "completion_tokens": 300})
        feed.beat()                                       # too soon: stay quiet
        NOW[0] += 31.0
        feed.beat()                                       # 31 s of silence: say something
        NOW[0] += 5.0
        feed.beat()                                       # too soon again: stay quiet
        out = stream.getvalue()
        self.assertEqual(len(beats(out)), 1, out)
        self.assertIn("turn 2/18", out)
        self.assertNotIn("\x1b", out)

    def test_an_engine_pass_announces_itself_the_moment_it_starts(self):
        stream = io.StringIO()
        feed = make_feed(stream, enabled=False)
        feed.quiet_s = 30.0
        feed.role_start("engineer", "implements the feature")
        feed.event(StreamEvent("tool_start", tool_name="godot_cli_import"))
        self.assertIn("⚙ starting godot_cli_import", stream.getvalue())
        feed.event(StreamEvent("tool_start", tool_name="fs_read"))
        self.assertNotIn("fs_read", stream.getvalue(), "cheap tools are not worth a line")


class DefaultProgressTests(unittest.TestCase):
    """Injecting nothing keeps the pre-feed contract — or the tests above prove nothing."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-feed-default-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def test_the_feed_implements_the_whole_narration_contract(self):
        """The loops call `Progress`; the CLI hands them a `FactoryFeed`. Drift between the two is
        an `AttributeError` deep inside a role session — the same class of bug the shell lane
        shipped once, so it is checked here rather than discovered at 4 a.m. mid-feature."""
        from gamebuilder.core.autopilot import Progress
        missing = [n for n in dir(Progress)
                   if not n.startswith("_") and not hasattr(FactoryFeed, n)]
        self.assertEqual(missing, [], f"FactoryFeed does not implement the Progress contract: {missing}")

    def test_the_loop_still_prints_the_team_and_the_quality_verdict(self):
        lines: list[str] = []
        cfg, ledger, _ = make(self.tmp)
        ledger.add("Player can jump")
        gf = GameFactory(cfg, ledger, harness_factory=TeamFactory(
            behaviour={"qa": GOOD_QA}, verdicts=["approve"], git=FakeGit({})),
            reporter=lines.append, sleep=lambda s: None, workspace=self.tmp)
        gf.run("neon snake", max_features=1)
        self.assertTrue(any(l.strip().startswith("team: designer → engineer") for l in lines),
                        lines)
        self.assertTrue(any("quality" in l.lower() or "bar" in l.lower() for l in lines), lines)
        self.assertFalse(any("\x1b" in l for l in lines), "the silent default emits no escapes")


# ------------------------------------------------ the Agent side of the fix ---
class RoleCloseLineTallyTests(unittest.TestCase):
    """The role's closing line may be short, but it may not hide whether anything was written.

    Measured on the eight-hour `snake` run: `✓ engineer 13t 21c 7m00s` was followed by
    `roadmap_status · fs_ls · fs_read×10 · docs_read×2 · shell_run×3 · fs_edit` — and the session had
    called `fs_write` three times. The tally showed the first **six distinct tools in first-seen
    order**, so a session that reads before it writes had its writes cut off the one line the
    operator reads to answer "what did it change?". Six rows is a fair budget; being the wrong six is
    not.
    """

    def _close(self, tools):
        from tests.test_factory_feed import make_feed
        stream = io.StringIO()
        feed = make_feed(stream, enabled=False)
        feed.role_start("engineer", "implements the feature", limit_s=420.0)
        for name in tools:
            feed.event(StreamEvent("tool_start", tool_name=name, args={}))
            feed.event(StreamEvent("tool_end", tool_name=name, ok=True, dur=0.1,
                                   reason="", text="ok", data={}))
        feed.role_end("engineer", turns=13, tool_calls=len(tools))
        return strip(stream.getvalue())

    def test_writes_survive_the_six_tool_budget(self):
        tools = (["roadmap_status", "fs_ls"] + ["fs_read"] * 10 + ["docs_read"] * 2
                 + ["shell_run"] * 3 + ["fs_edit"] + ["fs_write"] * 3)
        out = self._close(tools)
        self.assertIn("fs_write×3", out,
                      "the engineer wrote three files and the close line could not say so")
        self.assertIn("fs_read×10", out, "the reads are still worth showing — reads are the cost")

    def test_a_session_that_only_read_still_looks_like_one(self):
        """The other direction: the line must not be edited into looking productive."""
        out = self._close(["fs_read"] * 14 + ["fs_ls", "art_status", "roadmap_status", "docs_read"])
        self.assertNotIn("fs_write", out)
        self.assertIn("fs_read×14", out)

    def test_the_display_and_the_supervisor_share_one_writing_vocabulary(self):
        """`feed` decides what to show, `factory` decides what counts as a change: one list, not two."""
        from gamebuilder import chips
        from gamebuilder.core import factory as F
        self.assertIs(F.MUTATING_TOOLS, chips.WRITE_TOOLS,
                      "two lists named the same thing is how the screen and the ledger start "
                      "disagreeing about whether a session wrote anything")


class RoleCloseLineHonestyTests(unittest.TestCase):
    """The role's close line may be cut. It may not cut off the part that was the point.

    Two silences the 2026-12-04 `snake_03122026` terminal proved, both on the same line:

        ✗ engineer 16t 26c 11m40s godot_cli_new_project ✓ 0s · … · fs_ls×2 ✓ 0s · ran out of its
          700s budget mid-session at 16 turns / 26 calls (24 reads, 2 writ…

    * The note was taken with `truncate_to(note, 80)`, so the sentence ended in a bare `…` and the
      clause that decides the feature — `nothing was written, so this feature is NOT implemented`
      (rule 9's whole truncation fix) — never reached the operator. AGENTS rule 20: a diagnostic may
      be shortened, never silenced, and `…` is not an accounting.
    * The tally lists six distinct tools and dropped the rest without a word: 26 calls were billed
      above it and nine were accounted for, `fs_read×14` among the missing — the one number that
      says the session read instead of building.
    """

    LONG = ("ran out of its 700s budget mid-session at 16 turns / 26 calls (14 reads, 2 writes, "
            "10 neither) — nothing was written, so this feature is NOT implemented")

    def _close(self, tools, note=""):
        stream = io.StringIO()
        feed = make_feed(stream, enabled=False)
        feed.role_start("engineer", "implements the feature", limit_s=700.0)
        for name in tools:
            feed.event(StreamEvent("tool_start", tool_name=name, args={}))
            feed.event(StreamEvent("tool_end", tool_name=name, ok=True, dur=0.1,
                                   reason="", text="ok", data={}))
        feed.role_end("engineer", turns=16, tool_calls=len(tools), note=note, ok=False)
        return stream.getvalue()

    def test_the_verdict_clause_survives_the_budget(self):
        out = strip(self._close(["fs_read"] * 8 + ["fs_write"] * 2, note=self.LONG))
        self.assertIn("NOT implemented", out,
                      "the clause that says whether the feature exists was the one the cut took")
        self.assertIn("ran out of its 700s budget", out, "and so is the fact that it was a cut")

    def test_a_cut_note_says_how_much_it_dropped(self):
        plain = strip(self._close(["fs_read"], note=self.LONG * 4))
        self.assertNotIn("writ…", plain, "a bare ellipsis asking the reader to guess")
        self.assertRegex(plain, r"\[\+\d+", f"no drop accounting anywhere: {plain[-160:]!r}")

    def test_the_tally_counts_what_it_did_not_show(self):
        """Six tools is a budget; the other twenty calls are still the session's.

        Eight distinct tools, fourteen calls: the six shown are the two writes and the first four
        reads, and the line has to say what fell off the end rather than leave the operator adding up
        `14c` against a tally that accounts for ten.
        """
        shown = {"fs_write": 2, "fs_edit": 1, "godot_cli_status": 1, "docs_read": 3,
                 "fs_ls": 2, "roadmap_status": 1}
        hidden = {"shell_run": 3, "godot_cli_inspect": 1}
        tools = [n for n, k in list(shown.items()) + list(hidden.items()) for _ in range(k)]
        out = strip(self._close(tools))
        m = re.search(r"\[\+(\d+) tools?, (\d+) calls? not shown\]", out)
        self.assertIsNotNone(m, f"the tally dropped two tools in silence: {out!r}")
        self.assertEqual((int(m.group(1)), int(m.group(2))), (len(hidden), sum(hidden.values())))
        shown_calls = sum(k for n, k in shown.items() if n in out)
        self.assertEqual(shown_calls + int(m.group(2)), len(tools),
                         f"shown {shown_calls} + hidden {m.group(2)} != {len(tools)} calls: {out!r}")

    def test_one_hidden_tool_says_tool_not_tools(self):
        """The accounting is a sentence an operator reads; `+1 tools` is not one."""
        tools = (["fs_write"] + ["fs_read"] * 3 + ["fs_ls", "docs_read", "art_status",
                                                  "roadmap_status", "godot_cli_inspect"])
        out = strip(self._close(tools))
        self.assertIn("[+1 tool,", out)
        self.assertNotIn("[+1 tools,", out)

    def test_a_session_that_fits_gets_no_accounting(self):
        """The other direction: a small session stays a small line — noise reads as wallpaper."""
        out = strip(self._close(["fs_read", "fs_write"]))
        self.assertNotIn("not shown", out)
        self.assertIn("fs_write", out)

    def test_the_machine_plane_notes_are_clipped_not_sliced(self):
        """`note[:200]` on the JSON plane was the same lie with a bigger budget."""
        stream = io.StringIO()
        feed = make_feed(stream, enabled=False)      # no colour, no repaint: the rows are whole lines
        feed.machine = True                           # the JSON plane is a separate door
        feed.role_start("engineer", "implements the feature", limit_s=700.0)
        feed.role_end("engineer", turns=16, tool_calls=26, note=self.LONG * 4, ok=False)
        rows = [json.loads(l) for l in stream.getvalue().splitlines() if l.strip().startswith("{")]
        end = [r for r in rows if r.get("ev") == "role_end"][0]
        self.assertRegex(end["note"], r"\[\+\d+",
                         "a record that hides that it is an excerpt is what rule 20 is for")


class ToolEndEventTests(unittest.TestCase):
    """`tool_end` is the root cause of the silence.

    Before it existed, the UI learned a tool had run only when the whole turn came back — so for
    the minutes an engine pass takes, the terminal could not distinguish "importing" from "wedged".
    These run a real `Harness` and a real `Agent`, not a mock of them.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_fixture(Path(self._tmp.name))
        self.h = Harness.build(workspace=self.root, brief="narration test", mcp_enabled=False)
        self.addCleanup(self.h.shutdown)
        self.addCleanup(self._tmp.cleanup)

    def _run(self, turns, events):
        client = StreamingClient(turns)
        self.h.agent.client = client
        self.h.ctx.client = client
        self.h.client = client
        self.h.agent.on_event = events.append
        self.h.agent.run("do the thing", max_turns=4)
        return client

    def test_tool_completion_reaches_the_ui_with_its_result_and_duration(self):
        events: list[StreamEvent] = []
        self._run([{"tools": [("fs_read", {"path": "project.godot"})], "text": ""},
                   {"text": "done"}], events)
        kinds = [e.kind for e in events]
        self.assertIn("tool_start", kinds, "the agent stopped announcing the start of a tool")
        self.assertIn("tool_end", kinds, "the agent stopped announcing the end of a tool")
        self.assertLess(kinds.index("tool_start"), kinds.index("tool_end"))
        end = [e for e in events if e.kind == "tool_end"][0]
        self.assertEqual(end.tool_name, "fs_read")
        self.assertTrue(end.ok)
        self.assertIn("[application]", end.text)
        self.assertGreaterEqual(end.dur, 0.0)

    def test_a_failing_tool_is_announced_as_a_failure_with_its_kind(self):
        events: list[StreamEvent] = []
        self._run([{"tools": [("fs_read", {"path": "/etc/passwd"})], "text": ""},
                   {"text": "done"}], events)
        end = [e for e in events if e.kind == "tool_end"][-1]
        self.assertFalse(end.ok, "a jail refusal must not arrive as a success")
        self.assertEqual(end.reason, "sandbox")
        self.assertIn("passwd", end.text)

    def test_the_feed_renders_a_failing_tool_without_being_told_to(self):
        stream = io.StringIO()
        feed = make_feed(stream, enabled=True)
        events: list[StreamEvent] = []
        client = StreamingClient([{"tools": [("fs_read", {"path": "/etc/passwd"})], "text": ""},
                                  {"text": "done"}])
        self.h.agent.client = client
        self.h.ctx.client = client
        self.h.client = client
        self.h.agent.on_event = feed.sink(events.append)
        feed.role_start("qa", "runs the engine's own checks")
        self.h.agent.run("do the thing", max_turns=4)
        feed.stop_role()
        out = strip(stream.getvalue())
        self.assertIn("✗", out)
        self.assertIn("fs_read", out)
        self.assertIn("sandbox", out)
        # the chained sink still fires: the REPL relies on chaining surviving a re-install
        self.assertTrue([e for e in events if e.kind == "tool_end"])

    def test_twelve_refusals_of_one_tool_are_one_line_not_twelve(self):
        """A refusal the model keeps re-issuing is one diagnosis, billed honestly.

        A scoped role is no longer even shown the tools it may not call, so a `role-scope` line
        means the model invented a call: useful the first time, wallpaper after that — and the
        circuit breaker stops the session on the second one anyway. The count is not hidden (it is
        in the role's own close line) and the machine plane keeps every event.
        """
        stream = io.StringIO()
        machine = io.StringIO()
        feed = make_feed(stream, enabled=True)
        feed._emit_json = lambda rec: machine.write(json.dumps(rec) + "\n")
        feed.role_start("qa", "runs the engine's own checks")
        for _ in range(3):
            feed.event(StreamEvent("tool_end", tool_name="git_commit", ok=False, dur=0.0,
                                   reason="role-scope", text="git_commit is outside the scope"))
        feed.event(StreamEvent("tool_end", tool_name="fs_write", ok=False, dur=0.0,
                               reason="sandbox", text="outside the jail"))
        feed.role_end("qa", turns=1, tool_calls=4)
        out = strip(stream.getvalue())
        self.assertEqual(out.count("[role-scope]"), 1,
                         "a repeated refusal printed a line every time it was attempted")
        self.assertIn("[sandbox]", out)                     # a different fault is still its own line
        self.assertIn("git_commit×3", out)                  # ...and the repeats are still counted
        recs = [json.loads(l) for l in machine.getvalue().splitlines() if l.strip()]
        self.assertEqual(len([r for r in recs if r.get("ev") == "tool"]), 4,
                         "the machine plane collapsed the record too")

    def test_a_gate_refusal_is_collapsed_too_and_the_two_lists_cannot_drift_apart(self):
        """`read-first` is a decision like every other refusal.

        The breaker and the feed answer one question — *is this the harness deciding, or the box
        breaking?* — so they must not keep two lists with the same name. When the read-before-edit gate
        was added to the breaker and not to the feed, a session repeatedly editing a file it had never
        read painted the same red line up to eight times: exactly the wallpaper this collapsing exists
        to prevent, and the same two-voices-one-fact bug the ledger keeps being bitten by.
        """
        from gamebuilder import feed as feed_mod
        from gamebuilder.core import circuit
        drift = set(circuit.REFUSAL_KINDS) - set(feed_mod.REFUSAL_KINDS)
        self.assertFalse(drift,
                         "the loop treats these as decisions while the operator's screen paints them "
                         f"as failures: {sorted(drift)}")

        stream = io.StringIO()
        machine = io.StringIO()
        feed = make_feed(stream, enabled=True)
        feed._emit_json = lambda rec: machine.write(json.dumps(rec) + "\n")
        feed.role_start("engineer", "writes the code")
        for _ in range(4):
            feed.event(StreamEvent("tool_end", tool_name="fs_edit", ok=False, dur=0.0,
                                   reason="read-first", text="this session has not read player.gd"))
        feed.role_end("engineer", turns=2, tool_calls=4)
        out = strip(stream.getvalue())
        self.assertEqual(out.count("[read-first]"), 1,
                         "a refusal the guard repeats is one diagnosis, not four")
        self.assertIn("fs_edit×4", out, "collapsed on the screen, still counted in the close line")
        recs = [json.loads(l) for l in machine.getvalue().splitlines() if l.strip()]
        self.assertEqual(len([r for r in recs if r.get("ev") == "tool"]), 4,
                         "the record keeps all four attempts")


# ------------------------------------------------ the CLI lane that runs it ---
class _Rep:
    """A finished run: one feature, no verified commit, honest exit code."""

    def __init__(self, done=0):
        from gamebuilder.core.autopilot import FeatureOutcome
        self.seed = "neon snake"
        self.stop_reason = "feature budget reached (1)"
        self.wall_s = 61.5
        # a real FeatureOutcome, because `--json` serialises `o.__dict__`
        self.outcomes = [FeatureOutcome(
            seq=1, feature_id="player-can-jump", title="Player can jump",
            status="done" if done else "unverified", sha="deadbeef" if done else "",
            verify_tool="godot_cli_test", turns=21, tool_calls=28,
            error="" if done else "QA produced no verdict")]
        self._done = done

    @property
    def done(self):
        return self._done

    @property
    def failed(self):
        return len(self.outcomes) - self._done

    def exit_code(self):
        return 0 if self._done else 1


class CliNarrationTests(unittest.TestCase):
    """The one shipped command as typed, with the endpoint and the loop replaced.

    The lane above `GameFactory` had no test at all, and that is where an `NameError: ws` in a
    banner once lived — every factory test constructs the loop object directly, so the one function
    an operator actually runs was never executed.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-feed-cli-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        NOW[0] = 1_700_000_000.0
        from gamebuilder import cli, report
        self.cli = cli
        self.cfg, self.ledger, _ = make(self.tmp)
        self.ledger.add("Player can jump")
        # The seam is the lane's setup, not a CLI private: below `GameFactory` everything is real,
        # and above it the endpoint/caps/planner are stubbed so this stays a narration test.
        self._setup = report.autopilot_setup
        # `say` is the boot announcer (A-3): the seam grew it so the run can narrate its own startup,
        # and a double that silently drops it is the same API drift the feed lane exists to catch — so
        # it is taken explicitly, and *used*, rather than absorbed by `**kw`.
        def _fake_setup(args, t, *, workspace, seed, say=None):
            if say is not None:
                say("backlog: fake ledger, no disk read (test setup)")
            return {
                "seed": seed, "ws": self.tmp, "cfg": self.cfg, "ledger": self.ledger,
                "client": None, "caps": None, "planner": None if getattr(args, "no_planner", False)
                else (lambda s, l: []),
                "endpoint_ok": True, "endpoint_msg": "fake"}

        report.autopilot_setup = _fake_setup
        self.addCleanup(lambda: setattr(report, "autopilot_setup", self._setup))

    def _args(self, argv):
        return self.cli.build_parser().parse_args(argv)

    def _run_factory(self, argv, done=0):
        from gamebuilder import autodiscovery, cli
        captured = {}
        feature = self.ledger.features[0]

        class FakeGameFactory:
            def __init__(self, cfg, ledger, **kw):
                captured["kw"] = kw
                self.autopilot = None

            def run(self, seed, max_features=0, max_minutes=0.0, push=None):
                p = captured["kw"]["progress"]
                self.autopilot = type("AP", (), {"abort": threading.Event()})()
                p.feature(1, feature, ["designer", "engineer", "qa", "reviewer"])
                p.role_start("qa", "runs the engine's own checks", turns=8, limit_s=24.0)
                p.event(StreamEvent("tool_start", tool_name="godot_cli_test"))
                p.event(StreamEvent("tool_end", tool_name="godot_cli_test", ok=False, dur=9.0,
                                    reason="test-failed", text="3 tests failed"))
                p.role_end("qa", turns=3, tool_calls=4)
                p.refused("unverified", "QA produced no machine-captured verdict")
                captured["kw"]["reporter"]("[   1] FAIL Player can jump")
                return _Rep(done=done)

        import gamebuilder.core.factory as F
        real = F.GameFactory
        F.GameFactory = FakeGameFactory
        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                rc = autodiscovery.run(self._args(argv))
        finally:
            F.GameFactory = real
        return rc, buf.getvalue(), captured

    def test_the_command_narrates_the_team_and_stays_honest_about_the_result(self):
        rc, out, captured = self._run_factory(["autodiscovery", "neon", "snake", "--dir", str(self.tmp),
                                               "--no-planner", "--features", "1"])
        self.assertIsNone(captured["kw"]["planner"])      # --no-planner reached the loop
        self.assertIsInstance(captured["kw"]["progress"], FactoryFeed)
        self.assertIn("autodiscovery", out)
        self.assertIn("feature 1", out)
        self.assertIn("qa", out)
        self.assertIn("godot_cli_test", out)
        self.assertIn("test-failed", out)
        self.assertIn("0 feature(s) shipped", out)
        self.assertIn("62s", out)                         # the wall clock, not "0.0 min"
        self.assertNotIn("0.0 min", out)
        self.assertEqual(rc, 1, "nothing verified: the exit code must say so")

    def test_the_command_says_what_it_is_doing_before_it_asks_anybody_anything(self):
        # A-3. The operator's complaint was a silent terminal while the run booted — a config merge, an
        # endpoint round trip and a godot version pass, all invisible. The ordering proof across two
        # processes lives in `tests/test_cli_lane.py::BootNarrationTests`; this one pins the plane that
        # must not be allowed to split: the setup seam announces through the *run's own feed*, so the
        # boot steps land on the terminal, the live journal and the run log alike (rule 16).
        rc, out, captured = self._run_factory(["autodiscovery", "neon", "snake", "--dir", str(self.tmp),
                                               "--no-planner", "--features", "1", "--quiet"])
        lines = [l for l in out.splitlines() if l.strip()]
        self.assertTrue(any("boot   session:" in l for l in lines),
                        f"the run decided the session in silence:\n{out}")
        self.assertTrue(any("boot   backlog: fake ledger" in l for l in lines),
                        "the setup seam announced into a different voice than the run's feed")
        stamped = [l for l in lines if STAMP.search(l)]
        self.assertTrue(stamped and "boot" in stamped[0],
                        f"the first stamped line must be the run saying hello: {stamped[:3]}")

    def test_quiet_still_prints_a_stamped_timeline(self):
        rc, out, captured = self._run_factory(["autodiscovery", "neon", "snake", "--dir", str(self.tmp),
                                               "--no-planner", "--features", "1", "--quiet"])
        self.assertFalse(captured["kw"]["progress"].enabled)
        self.assertFalse(captured["kw"]["progress"].tool_lines)
        self.assertNotIn("\x1b", out)
        self.assertTrue(STAMP.search(out), f"--quiet must keep the timeline:\n{out}")
        self.assertIn("feature 1", out)

    def test_the_machine_plane_is_still_parseable_after_the_narration(self):
        rc, out, captured = self._run_factory(["autodiscovery", "neon", "snake", "--dir", str(self.tmp),
                                               "--no-planner", "--features", "1", "--json-lines",
                                               "--no-input"])
        rows = [json.loads(l) for l in out.splitlines() if l.strip().startswith("{")]
        report_row = next(r for r in rows if r.get("ev") == "report")
        self.assertEqual(report_row["stop_reason"], "feature budget reached (1)")
        self.assertIn("session", report_row, "the machine plane must name the session it describes")
        self.assertIn("log", report_row, "a supervisor needs to know where the readable log is")




class ScreenOwnershipTests(unittest.TestCase):
    """One writer per line, one voice per fact — the two ways this screen used to lie.

    Both properties came from the same capture: a retry warning printed *between* repaints, so it
    arrived glued to the tail of the live line with no column and no clock; and the same retry was
    then reported again as state, in a second wording. Neither is a rendering preference. Two
    writers on one line is unreadable, and a fact said twice makes the reader check whether the two
    copies disagree.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-feed-own-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        NOW[0] = 1_700_000_000.0

    def test_a_warning_clears_the_live_line_and_repaints_after_itself(self):
        stream = io.StringIO()
        feed = make_feed(stream, enabled=True)
        feed.attach()
        try:
            feed.role_start("engineer", "implements the feature")
            logging.getLogger("gamebuilder.llm.client").warning("llm empty (attempt 1/4)")
            feed.beat()
        finally:
            feed.detach()
        raw = stream.getvalue()
        # a committed line always begins with a clear + the stamp, wherever it comes from
        written = raw.split("\r\x1b[2K")
        warning = [c for c in written if "llm empty" in strip(c)]
        self.assertTrue(warning, f"the warning never reached the screen: {raw!r}")
        self.assertNotIn("\n", strip(warning[0]).split("llm empty")[0],
                         "the warning began midway through another line")
        after = raw[raw.index("llm empty"):]
        self.assertIn("\r\x1b[2K", after, "the volatile line was not repainted after the warning")
        # ...and it is a committed line, so it carries the clock like every other fact
        self.assertRegex(strip(raw), r"\[\d{2}:\d{2}:\d{2}\] ! llm empty \(attempt 1/4\)")

    def test_a_warning_never_lands_midway_through_the_volatile_line(self):
        stream = io.StringIO()
        feed = make_feed(stream, enabled=True)
        feed.attach()
        try:
            feed.role_start("qa", "runs the checks")
            logging.getLogger("gamebuilder").warning("interloper")
        finally:
            feed.detach()
        for chunk in stream.getvalue().split("\n"):
            tail = chunk.rsplit("\r\x1b[2K", 1)[-1]
            self.assertNotIn("interloper", tail.split("interloper")[0] + "x"
                             if "interloper" in tail else "",
                             "text appeared before the volatile line's own start")

    def test_the_client_says_a_retry_once_not_twice(self):
        """With a feed listening, the back-off is live state; the log keeps it at debug."""
        from gamebuilder.config import LLMConfig
        from gamebuilder.llm.client import LLMClient

        from gamebuilder.llm.models import Message
        seen = []
        client = LLMClient(LLMConfig(base_url="http://127.0.0.1:1/v1", max_retries=1,
                                     retry_base_delay_s=0.01, retry_max_delay_s=0.01))
        with self.assertLogs("gamebuilder.llm", "DEBUG") as logs:
            def boom(*a, **kw):
                from gamebuilder.llm.client import LLMError
                raise LLMError("nope", kind="empty", retryable=True)
            client._stream_once = boom
            msgs = [Message.user("hi")]
            from gamebuilder.llm.client import attach_wait_hook, detach_wait_hook
            attach_wait_hook(seen.append)
            try:
                self.assertRaises(Exception, client.chat, msgs)
            finally:
                detach_wait_hook(seen.append)
        self.assertTrue(seen, "the feed never got the retry reason")
        self.assertIn("empty", seen[0])
        warned = [r for r in logs.records if r.levelno >= logging.WARNING
                  and "retrying" in r.getMessage()]
        self.assertEqual(warned, [], "the operator already reads that on the live line")

    def test_the_timeline_row_and_the_summary_row_are_the_same_row(self):
        from gamebuilder.feed import outcome_row

        class O:
            ok, seq, sha, title, turns, tool_calls, wall_s = False, 3, "", "Add coins", 9, 21, 88.4

        row = strip(outcome_row(O(), Theme(True)))
        self.assertIn("✗  3", row)
        self.assertIn("—", row, "a missing sha is an em dash, not eight dashes")
        self.assertIn("  9t  21c    88s", row, "costs are right-aligned so they can be compared")
        self.assertIn("Add coins", row)


class TeamCostTests(unittest.TestCase):
    """What a feature cost is a fact about the team, not about the last role that ran."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-feed-cost-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        NOW[0] = 1_700_000_000.0

    def test_the_feature_row_bills_the_whole_team_not_just_qa(self):
        """QA-only billing used to print `0t 0c 0s` for a feature that burned four role sessions.

        A zero that is not true on a screen whose whole job is to be true is worse than no number:
        the operator reads "the team did nothing and still failed", and draws the wrong conclusion
        about a run they cannot watch in full.
        """
        calls = [0.0]

        def clock():                            # t0 at the checkpoint, then "an hour later"
            calls[0] += 1
            return 0.0 if calls[0] == 1 else 61.0

        rep, feed, stream, gf = team_run(
            self.tmp, behaviour={"qa": {**GOOD_QA, "verdict": "changes"}}, clock=clock)
        out = rep.outcomes[0]
        line = strip(stream.getvalue())
        self.assertGreater(out.turns + out.tool_calls, 0,
                           f"the team worked; the row says otherwise:\n{line}")
        self.assertEqual(out.wall_s, 61.0,
                         "the feature's wall clock is billed in the pipeline, not on the success "
                         "path — a failed feature still cost the box its time")
        row = [l for l in line.splitlines() if "✗  1" in l or "✓  1" in l]
        self.assertTrue(row, f"no outcome row was printed:\n{line}")
        self.assertRegex(row[0], r"\d+t\s*\d+c\s+\d+s",
                         "the row bills turns, calls and seconds in fixed columns")


class BeatIsAPulseNotATranscript(unittest.TestCase):
    """The heartbeat is a repaint; the run log has no use for one row every half second.

    `Workspace/snake_03122026`'s log was 4761 lines, of which **4191 were `stats`** — 88% of the
    file saying *still here*, while the two hundred tool calls that explain the feature were pushed
    off the page and the bytes went to a disk on a box that has no room for them.
    """

    class Journal:
        def __init__(self):
            self.rows: list[dict] = []

        def __getattr__(self, name):
            def rec(**kw):
                self.rows.append({"ev": name, **kw})
            return rec

        def stats_rows(self):
            return [r for r in self.rows if r["ev"] == "stats"]

    def _feed(self, journal):
        stream = io.StringIO()
        return FactoryFeed(theme=Theme(enabled=False), stream=stream, enabled=False,
                           clock=lambda: NOW[0], heartbeat_s=3600.0, mem_probe=lambda: 96.5,
                           journal=journal)

    def test_a_still_session_beats_once_per_pulse_not_once_per_repaint(self):
        NOW[0] = 1000.0
        jr = self.Journal()
        feed = self._feed(jr)
        feed.role_start("engineer", "implements", turns=20, limit_s=700.0,
                        stats={"turns": 4, "prompt_tokens": 9000, "completion_tokens": 800})
        for _ in range(40):                       # 40 repaints across 40 seconds of streaming
            NOW[0] += 1.0
            feed.beat()
        rows = jr.stats_rows()
        self.assertGreater(len(rows), 0, "a run that is quiet must still prove it is alive")
        self.assertLess(len(rows), 12,
                        f"40 repaints wrote {len(rows)} identical rows — the pulse is a rate, not a "
                        f"repaint")

    def test_real_progress_is_recorded_even_between_pulses(self):
        NOW[0] = 1000.0
        jr = self.Journal()
        feed = self._feed(jr)
        stats = {"turns": 1, "prompt_tokens": 100, "completion_tokens": 10}
        feed.role_start("engineer", "implements", turns=20, limit_s=700.0, stats=stats)
        feed.beat()
        first = len(jr.stats_rows())
        stats["turns"] = 7                                   # a turn boundary, two seconds later
        NOW[0] += 2.0
        feed.beat()
        self.assertEqual(len(jr.stats_rows()), first + 1,
                         "a turn moved and the journal did not hear about it")
        self.assertEqual(jr.stats_rows()[-1]["turns"], 7)




class SessionBillingTests(unittest.TestCase):
    """A close line bills the session that opened, or says there was none.

    The 2026-12-06 run crashed every role session of seven features while composing their briefs, and
    the screen read::

        ✓ engineer  19t 27c 8m10s  godot_cli_new_project ✓ 0s · godot_cli_validate ✓ 0s · …
        ✗ qa         0t  0c 8m10s  godot_cli_new_project ✓ 0s · godot_cli_validate ✓ 0s · …
        ✗ reviewer   0t  0c 8m10s  godot_cli_new_project ✓ 0s · godot_cli_validate ✓ 0s · …

    Those walls and tallies were the engineer's. `role_end` read the feed's open-session state
    unconditionally, so a role that never reached `role_start` was billed the previous session's clock
    and tools — and the ledger on the same screen said `wall_s: 0.01` for those very rows, so the two
    planes answered "did QA run?" differently (AGENTS rule 15: an un-run measurement is not a
    measurement that found nothing, and it is certainly not somebody else's measurement).
    """

    def test_a_session_that_never_opened_is_not_billed_the_last_ones_clock(self):
        stream = io.StringIO()
        feed = make_feed(stream, width=120)
        feed.role_start("engineer", "implements", turns=20, limit_s=600.0)
        NOW[0] += 480.0                       # eight minutes of real engineer work
        feed.event(StreamEvent("tool_start", tool_name="godot_cli_validate"))
        feed.event(StreamEvent("tool_end", tool_name="godot_cli_validate", ok=True, dur=0.04,
                               text="Validated: 0 issues"))
        feed.role_end("engineer", turns=19, tool_calls=27, ok=True)
        stream.truncate(0); stream.seek(0)

        feed.role_end("qa", ok=False, note="KeyError: slice(None, 4, None) at art_direction.py:258")
        line = committed(stream.getvalue())[-1]
        self.assertNotIn("8m", line, "a role that never started cannot be billed eight minutes")
        self.assertNotIn("godot_cli_validate", line,
                         "nor the previous role's tool tally — those calls were not made by QA")
        self.assertIn("session never opened", line,
                      "and the row says so, rather than reading as a session that did nothing")

    def test_the_machine_plane_says_whether_a_session_was_opened(self):
        stream = io.StringIO()
        feed = FactoryFeed(theme=Theme(enabled=False), stream=stream, enabled=False,
                           clock=lambda: NOW[0], heartbeat_s=3600.0, tool_lines=False,
                           width=120, machine=True, mem_probe=lambda: 96.5)
        feed.role_end("qa", ok=False, note="crashed")
        rows = [json.loads(l) for l in stream.getvalue().splitlines() if l.startswith("{")]
        row = [r for r in rows if r.get("ev") == "role_end"][-1]
        self.assertFalse(row["opened"], "the ledger and the screen must agree on whether it ran")
        self.assertEqual(row["wall_s"], 0.0, "no session, no wall clock")

    def test_a_role_that_did_open_is_billed_its_own_wall_as_usual(self):
        stream = io.StringIO()
        feed = make_feed(stream, width=120)
        feed.role_start("qa", "verifies", turns=6)
        NOW[0] += 42.0
        feed.role_end("qa", turns=5, tool_calls=3, ok=True)
        line = committed(stream.getvalue())[-1]
        self.assertIn("42s", line)
        self.assertNotIn("session never opened", line)


class VolatileRegionTests(unittest.TestCase):
    """One row, two writers — and an erase that only ever cleared one row.

    The 2026-12-05 `snake_03122026` run left this sitting in the operator's terminal, printed by no
    lane that anybody could name::

        [19:07 the table does not know: designer) — said, not folded in

    It is the tail of an older volatile write. `_clear_volatile_locked` emitted `\\r\\x1b[2K` —
    which erases **one** row — whatever the last paint had actually taken, and a heartbeat or a
    prompt that wrapped takes more than one. The first row stayed glued above the next committed
    line, so the screen kept showing a fragment of a run that had already moved on. A status line
    that cannot be trusted to be current is worse than no status line (AGENTS rule 15, on the
    terminal plane).
    """

    def test_a_painted_row_never_costs_more_rows_than_the_terminal_has(self):
        stream = io.StringIO()
        feed = make_feed(stream, width=40)
        feed.role_start("engineer", "implements the player controller and the enemy spawn table "
                                   "for the whole feature, with an extremely long clause",
                        turns=18, limit_s=120.0,
                        stats={"turns": 9, "prompt_tokens": 9000, "completion_tokens": 800})
        NOW[0] += 31.0
        feed.beat()
        from gamebuilder.util.term import display_width
        painted = last_paint(stream.getvalue())
        self.assertLessEqual(display_width(painted), 40,
                             f"a heartbeat that wraps leaves a row nothing can clear: {painted!r}")
        self.assertEqual(1, feed._volatile_rows)

    def test_a_region_that_took_three_rows_is_cleared_in_all_three(self):
        """The clear is written for the region the painter actually made, not for the common case."""
        stream = io.StringIO()
        feed = make_feed(stream, width=40)
        feed._live = True
        feed._note_volatile_locked("x" * 100)                       # 40 columns → three rows
        self.assertEqual(3, feed._volatile_rows)
        feed._clear_volatile_locked()
        raw = stream.getvalue()
        self.assertEqual(2, raw.count("\x1b[1A\x1b[2K"),
                         "rows two and three erased")
        self.assertIn("\x1b[2B", raw, "and the cursor walked back down before anything was written")
        self.assertIn("\x1b[J", raw, "nothing below the cursor may survive a clear")
        self.assertEqual(1, feed._volatile_rows, "the region is one row again")

    def test_a_committed_line_does_not_inherit_the_row_above_it(self):
        stream = io.StringIO()
        feed = make_feed(stream, width=40)
        feed.role_start("qa", "judging the acceptance criteria")
        NOW[0] += 3.0
        feed.beat()
        stream.truncate(0); stream.seek(0)
        feed.line("feature 1 done — commit verified")
        raw = stream.getvalue()
        self.assertIn("\x1b[J", raw.split("feature 1 done")[0],
                      "the whole volatile region is erased before the committed line is written")

    def test_a_quiet_screen_is_not_spattered_with_escapes_for_a_row_that_was_never_painted(self):
        """The clear is for the region that exists. Emitting it when nothing was painted would put
        control bytes in front of an ordinary log line — which is what `tee` and the run log read."""
        stream = io.StringIO()
        feed = make_feed(stream, width=40)
        feed.line("design: agreed 6 acceptance criteria")
        self.assertNotIn("\x1b[2K", stream.getvalue(), "no volatile row was ever painted here")
        self.assertIn("agreed 6 acceptance criteria", strip(stream.getvalue()))



if __name__ == "__main__":
    unittest.main(verbosity=2)
