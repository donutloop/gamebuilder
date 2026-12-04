"""The run log: a build that nobody watched must still leave something to read.

`runlog.RunLog` is instrumentation, so the interesting cases are all the ways instrumentation lies:
a counter that never moved because of a swallowed `TypeError`, a file that says a run happened when
it did not, escapes baked into a log by a coloured terminal, a heartbeat that fills the file with
"still here", and a full disk that takes the run down with the log.

None of these tests boot an engine or reach the endpoint — the log is a file writer, and it is a
`light` lane module precisely because of that.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gamebuilder.feed import FactoryFeed                          # noqa: E402
from gamebuilder.runlog import LEVELS, RunLog, normalise_level, level_for   # noqa: E402
from gamebuilder import runlog as RUNLOG                                  # noqa: E402
from gamebuilder.core import circuit                                      # noqa: E402


def _ws() -> Path:
    d = tempfile.mkdtemp(prefix="gb-runlog-")
    return Path(d).resolve()


def _machine(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


class WrittenBothPlanesTests(unittest.TestCase):
    def test_a_structured_event_lands_in_the_json_and_the_human_file(self):
        ws = _ws()
        rl = RunLog(ws, "sess")
        rl.event("tool_finished", tool="godot_cli_validate", ok=True, dur_s=2.4, head="0 errors",
                 role="engineer", feature="boot-is-green")
        recs = _machine(rl.paths.machine)
        self.assertEqual(len(recs), 1)
        rec = recs[0]
        for field in ("ts", "level", "event", "session", "role", "feature", "tool", "dur_s", "ok"):
            self.assertIn(field, rec, f"a 2026 log line needs a {field} field")
        self.assertEqual(rec["tool"], "godot_cli_validate")
        human = rl.paths.human.read_text(encoding="utf-8")
        self.assertRegex(human, r"^\[\d{2}:\d{2}:\d{2}\] ")
        self.assertIn("godot_cli_validate", human)
        self.assertIn("engineer", human)

    def test_a_failing_pass_is_error_and_a_refusal_is_warning_not_error(self):
        """A circuit breaker reads levels to decide what happened; a refusal is not an outage."""
        ws = _ws()
        rl = RunLog(ws, "sess")
        rl.event("tool_finished", tool="godot_cli_test", ok=False, kind="tests-failed")
        rl.event("tool_finished", tool="fs_write", ok=False, kind="refused")
        recs = _machine(rl.paths.machine)
        self.assertEqual([r["level"] for r in recs], ["error", "warning"],
                         "a red pass and a guard refusal must not land at the same level")
        self.assertEqual([r.get("kind") for r in recs], ["tests-failed", "refused"],
                         "the reason must survive: level=error alone does not say what happened")

    def test_min_level_filters_without_losing_the_counts_it_printed(self):
        ws = _ws()
        rl = RunLog(ws, "sess", min_level="warning")
        rl.event("line", level="info", text="chatter")
        rl.event("halted", level="error", text="breaker")
        events = [r["event"] for r in _machine(rl.paths.machine)]
        self.assertEqual(events, ["halted"], "the floor filters, it does not silence everything")
        human = rl.paths.human.read_text(encoding="utf-8")
        self.assertNotIn("chatter", human, "a filtered line must not reach the human file either")
        self.assertEqual(rl.counts()["error"], 1)
        self.assertEqual(rl.counts()["info"], 0, "a filtered line must not be counted as written")

    def test_no_escape_sequence_ever_reaches_the_file(self):
        ws = _ws()
        rl = RunLog(ws, "sess")
        rl.event("line", text="\x1b[32m✓ green\x1b[0m")
        blob = rl.paths.human.read_text(encoding="utf-8") + rl.paths.machine.read_text()
        self.assertNotIn("\x1b", blob)

    def test_normalise_level_maps_the_aliases_instead_of_dropping_the_line(self):
        for raw, want in (("warn", "warning"), ("err", "error"), ("TRACE", "debug"),
                          ("nonsense", "info"), ("", "info")):
            self.assertEqual(normalise_level(raw), want)


class DebugFloorTests(unittest.TestCase):
    """A filtered level is an absence, and an absence has to be counted and said.

    `log.debug("why we dropped it")` has lived in this package since the beginning and was
    unreachable twice over: first with no handler at all, then behind a floor that hid it without
    ever admitting how much it hid. `counts()` alone cannot tell "the loop had nothing to say at
    debug" apart from "you filtered it out" — and this repository has been bitten three times by a
    filtered zero printed as a measured one.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-runlog-floor-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def _log(self, min_level="info"):
        return RunLog(self.tmp, session=f"floor-{min_level}", min_level=min_level)

    def test_the_floor_counts_what_it_swallowed_and_names_the_first(self):
        log = self._log("info")
        for i in range(3):
            log.event("architecture draft refused", level="debug", text=f"reason {i}")
        log.event("role closed", level="info", text="qa done")
        st = log.status()
        self.assertEqual(st["counts"]["debug"], 0, "nothing at debug reached the file")
        self.assertEqual(st["suppressed"], 3, "but the log knows it turned three away")
        self.assertEqual(st["suppressed_first"], "architecture draft refused",
                         "a count with no example cannot be checked against the file")
        self.assertEqual(st["level"], "info", "and the reader has to see which floor was in force")

    def test_a_suppressed_bridged_line_is_named_by_its_module_and_its_words(self):
        r"""`the first was `log`` named nothing: every bridged record used to arrive as `log`.

        The closing block quotes the first row the floor hid so a reader knows what they are missing
        and where to look. An identity (`log.autopilot`, `log.godot_cli`) plus a clipped head is a
        pointer into the file; the literal verb "log" — and a bare count — were both the flattering
        zero in a different costume.
        """
        log = self._log("info")
        log.event("log.autopilot", level="debug", text="gamebuilder.autopilot: planner refused: x")
        st = log.status()
        self.assertEqual(st["suppressed"], 1)
        self.assertEqual(st["suppressed_first"], "log.autopilot", st)
        self.assertIn("planner refused", st.get("suppressed_head", ""),
                      "the reader has to see what the hidden line was about: " + str(st))

    def test_the_closing_block_tells_a_reader_where_the_records_are(self):
        """Debugging a run starts with opening its file, and the closing block never said where it was.

        One row carries the path, how much was written, and what the floor hid — one fact per clause,
        and nothing said when the log never opened (a `0 records` line about a log that was off is the
        flattering zero this repository refuses everywhere else).
        """
        from gamebuilder.report import summary_lines
        from gamebuilder.util.term import strip_ansi

        class R:
            seed, wall_s, stop_reason, outcomes, done, failed, turns, tool_calls = \
                "s", 10.0, "", [], 0, 0, 0, 0

        class L:
            def stats(self):
                return {"open": 0}

            def next(self):
                return None

        rows = [strip_ansi(l) for l in summary_lines(R(), L(), log_status={
            "state": "writing", "jsonl": "/p/.gamebuilder/runlog/s.jsonl",
            "counts": {"info": 90, "warning": 4}, "level": "info", "suppressed": 12,
            "suppressed_first": "agenda gains"})]
        row = [r for r in rows if r.startswith("  log")]
        self.assertEqual(len(row), 1, "one row for the log, not one per fact about it")
        self.assertIn("/p/.gamebuilder/runlog/s.jsonl", row[0], "the door has to be openable")
        self.assertIn("94 record(s)", row[0], "what was written, summed from the counts")
        self.assertIn("12 line(s)", row[0], "and what the floor hid, in the same sentence")
        off = [strip_ansi(l) for l in summary_lines(R(), L(), log_status={
            "state": "off", "reason": "PermissionError: denied", "suppressed": 90})]
        said = [r for r in off if r.startswith("  log")]
        self.assertEqual(len(said), 1)
        self.assertIn("PermissionError", said[0], "the writer's own reason, not a guess")
        self.assertNotIn("90", said[0], "a log that never opened has no counts to report")

    def test_the_same_run_at_debug_writes_them_and_reports_no_suppression(self):
        log = self._log("debug")
        log.event("architecture draft refused", level="debug", text="state_owners.score")
        st = log.status()
        self.assertEqual(st["counts"]["debug"], 1)
        self.assertEqual(st["suppressed"], 0,
                         "the knob working must not still claim the records were hidden")
        body = log.paths.human.read_text(encoding="utf-8")
        self.assertIn("state_owners.score", body, "debug lines have to be readable, not just counted")

    def test_the_closing_block_opens_the_door_it_names(self):
        """The hint is printed only when something was actually suppressed, and the flag it names is
        one `cli` accepts — a hint that sends a person to a flag which exits 2 is the door that is not
        a door (rule 43), and a line about hidden lines nobody hid is wallpaper."""
        from gamebuilder.report import summary_lines

        class R:
            seed, wall_s, stop_reason, outcomes, done, failed, turns, tool_calls =                 "s", 10.0, "", [], 0, 0, 0, 0

        class L:
            def stats(self):
                return {"open": 0}

            def next(self):
                return None

        hidden = summary_lines(R(), L(), log_status={"state": "writing", "level": "info",
                                                     "suppressed": 412,
                                                     "suppressed_first": "agenda gains"})
        said = "\n".join(hidden)
        self.assertIn("412", said)
        self.assertIn("--log-level debug", said)
        self.assertIn("agenda gains", said, "an example the reader can find in the file")
        import re
        from gamebuilder import cli
        src = Path(cli.__file__).read_text(encoding="utf-8")
        self.assertIn('"--log-level"', src, "the flag the line names must exist on the real parser")
        quiet = "\n".join(summary_lines(R(), L(), log_status={"state": "writing", "level": "debug",
                                                               "suppressed": 0}))
        self.assertNotIn("--log-level", quiet, "nothing hidden, nothing announced")
        off = "\n".join(summary_lines(R(), L(), log_status={"state": "off", "suppressed": 90}))
        self.assertNotIn("--log-level", off,
                         "a log that never opened is a different fact; do not sell a filter knob")


class FeedWritesTheLogTests(unittest.TestCase):
    """The feed is the writer. If these break, the log quietly stops and nobody notices for a week."""

    def _feed(self, ws: Path, *, runlog=None):
        rl = runlog if runlog is not None else RunLog(ws, "feed")
        f = FactoryFeed(stream=io.StringIO(), enabled=False, journal=False, runlog=rl)
        f._live = True
        return f, rl

    def test_every_committed_line_and_tool_event_reaches_the_log(self):
        ws = _ws()
        f, rl = self._feed(ws)
        f.role_start("engineer", "Engineer")
        f.line("team: designer → engineer")
        f.event(type("E", (), {"kind": "tool_end", "tool_name": "godot_cli_validate", "ok": True,
                               "dur": 1.5, "text": "0 errors", "reason": "", "data": None,
                               "args": {}})())
        events = [r["event"] for r in _machine(rl.paths.machine)]
        self.assertIn("role_started", events)
        self.assertIn("tool_finished", events)
        self.assertIn("line", events, "the transcript the operator read must survive the terminal")

    def test_the_volatile_heartbeat_is_never_recorded(self):
        """A repaint is not an event. Recording it turns the log into 'still here' ×10k."""
        ws = _ws()
        f, rl = self._feed(ws)
        f.role_start("qa", "QA")
        before = len(_machine(rl.paths.machine))
        f._live = True
        for _ in range(30):
            f._paint()
        self.assertEqual(len(_machine(rl.paths.machine)), before,
                         "repainting the live line must not append to the run log")

    def test_the_log_names_the_feature_and_role_without_being_told_each_time(self):
        ws = _ws()
        f, rl = self._feed(ws)
        f.feature(1, type("F", (), {"id": "boot-is-green", "title": "Boot"})(), ["engineer"])
        f.role_start("engineer", "Engineer")
        f.line("writing the player controller")
        recs = _machine(rl.paths.machine)
        # The feature announcement itself is a `line` written before anybody had a role; the honest
        # answer for that record is "no role yet", so select the line that was actually said by one.
        line = next(r for r in recs if r["event"] == "line" and "controller" in r.get("text", ""))
        self.assertEqual(line["feature"], "boot-is-green")
        self.assertEqual(line["role"], "engineer")

    def test_a_keyword_collision_is_counted_not_swallowed(self):
        """The bug this guard exists for: `got multiple values for 'role'` + a bare except = a log
        that quietly stops. A drop must be a number on the status line, never silence."""
        ws = _ws()
        f, rl = self._feed(ws)
        calls: list[dict] = []

        def boom(*a, **kw):
            calls.append(kw)
            raise TypeError("got multiple values for keyword argument 'role'")

        rl.event = boom                                             # the real bug's exact signature
        f._rl("tool_finished", tool="godot_cli_test", role="qa")
        self.assertEqual(len(calls), 1, "the feed never reached the writer at all")
        st = rl.status()
        self.assertEqual(st["dropped"], 1,
                         "a swallowed exception must show up as a number, not as silence")
        self.assertIn("multiple values", st["drop_reason"], "and it must name what went wrong")

    def test_a_run_that_cannot_write_its_log_still_runs(self):
        """A read-only project is a disk situation, not a build failure."""
        ws = _ws()
        ro = ws / "ro"
        ro.mkdir()
        rl = RunLog(ws, "sess", directory=ro)
        ro.chmod(0o500)
        try:
            rl.event("line", text="keep going")                       # must not raise
            rl.event("tool_finished", tool="godot_cli_validate")
        finally:
            ro.chmod(0o700)
        self.assertTrue(rl.enabled or rl.write_error,
                        "either it worked, or it said why it stopped")
        if rl.write_error:
            self.assertIn("off", rl.status()["state"])


class BoundedTests(unittest.TestCase):
    def test_the_file_rotates_instead_of_growing_forever(self):
        ws = _ws()
        rl = RunLog(ws, "sess", max_bytes=4096, keep_rotations=1)
        for i in range(400):
            rl.event("line", text=f"line {i} " + ("x" * 60))
        size = rl.paths.human.stat().st_size
        self.assertLess(size, 12000, f"rotation did not bound the file ({size} bytes)")
        self.assertGreaterEqual(rl._rotated, 1)
        self.assertTrue(rl.paths.human.with_suffix(".log.1").exists(), "the old log is kept, not lost")

    def test_status_reports_absence_as_a_named_absence(self):
        """`not written yet` and `0 events` are different claims; only one of them is a lie."""
        ws = _ws()
        rl = RunLog(ws, "never-wrote")
        self.assertFalse(rl.exists())
        st = rl.status()
        self.assertEqual(st["state"], "not written yet")
        self.assertEqual(st["bytes"], 0)
        off = RunLog(ws, "off", enabled=False)
        self.assertEqual(off.status()["state"], "off")


class LoggerOrWriterTests(unittest.TestCase):
    """`RunLog` is a writer (`.event/.close/.status`); `logging` is the logger. Not interchangeable.

    The bug this pins: `autodiscovery.run()` kept a local named `log` holding a **RunLog**, so a
    `log.debug(...)` idiom pasted into a module function found no binding at all (`NameError`, raised
    *inside* the except that was meant to keep instrumentation harmless, and it took the one shipped
    command down with a traceback), while the one at the diversity handler was calling `.debug` on a
    RunLog, which has no such method. If `RunLog` grew logging verbs, both mixups would be silently
    legal and the run log would quietly absorb reasons the log bridge is supposed to route. So the
    two roles stay distinguishable by their method names, and this test is the difference.
    """

    #: verbs that belong to `logging.Logger` and to nothing that writes a journal
    VERBS = ("debug", "info", "warning", "warn", "error", "exception", "critical", "log",
             "isEnabledFor", "addHandler", "setLevel")

    def test_the_run_log_exposes_no_logging_verbs(self):
        for verb in self.VERBS:
            with self.subTest(verb=verb):
                self.assertFalse(hasattr(RunLog, verb),
                                 f"RunLog.{verb} would make the writer and the logger "
                                 f"interchangeable, which is how `log.debug` came to be called on "
                                 f"a RunLog and on nothing at all")

    def test_the_run_log_still_has_its_own_words(self):
        """The test above must not be satisfiable by deleting the class's API."""
        for own in ("event", "close", "status", "record_drop", "exists"):
            self.assertTrue(callable(getattr(RunLog, own, None)), f"RunLog.{own} went missing")


class LevelOwnershipTests(unittest.TestCase):
    """`level_for` owns the level, and the vocabulary of refusals is *imported*, not restated.

    Two lies from one live run log (`Workspace/snake_03122026`, 2026-12-03, 4 761 lines):

    * the guard working correctly was filed as an **outage** — the jail refusing a whole-filesystem
      `find` and the deny rule refusing `rm -rf ~` were both logged `ERROR`, because this file listed
      `"guard"` while `core/circuit.py` (the authority) says `"guard-blocked"`. Every newer refusal
      kind would have joined the pile: `arch-missing`, `adr-missing`, `read-first`,
      `instrument-read-only`, `test-budget`, `bad-arguments`.
    * a fact the loop stated about itself was filed as **routine**: `feed.warning("the architecture
      lane produced nothing")` journalled `note kind=warning` and was stored at `info`, so the only
      record of "nobody designed the architecture" sat below the filter a reader would use.
    """

    def _feed(self, ws: Path):
        rl = RunLog(ws, "live")
        f = FactoryFeed(stream=io.StringIO(), enabled=False, journal=False, runlog=rl)
        f._live = True
        return f, rl

    def test_a_guard_refusal_is_a_decision_however_the_kind_is_spelled(self):
        for kind in ("guard", "guard-blocked", "jail", "role-scope", "memory", "seat-busy"):
            self.assertEqual(level_for("tool_finished", ok=False, kind=kind), "warning",
                             f"refusal kind {kind!r} was filed as an outage")

    def test_a_red_verification_is_still_an_error(self):
        # The other direction: softening refusals may not soften failures.
        self.assertEqual(level_for("tool_finished", ok=False, kind=""), "error")
        self.assertEqual(level_for("tool_finished", ok=False, kind="no-capture"), "error")

    def test_a_warning_the_feed_states_is_not_routine(self):
        ws = _ws()
        f, rl = self._feed(ws)
        f.warning("the architecture lane produced nothing to build against")
        rows = [r for r in _machine(rl.paths.machine) if r["event"] == "note"]
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["level"], "warning",
                         "the run log said `info` about the only record of a lane producing nothing")

    def test_the_refusal_vocabulary_is_imported_from_the_authority(self):
        # Drift here is what made the live log lie, so the parity itself is the assertion.
        self.assertTrue(set(circuit.REFUSAL_KINDS) <= set(RUNLOG.REFUSAL_KINDS),
                        f"runlog does not know: "
                        f"{set(circuit.REFUSAL_KINDS) - set(RUNLOG.REFUSAL_KINDS)}")
        for kind in circuit.REFUSAL_KINDS:
            self.assertEqual(level_for("tool_finished", ok=False, kind=kind), "warning",
                             f"{kind} is a decision in the breaker and an outage in the log")

    def test_an_absence_is_never_an_outage(self):
        # `[missing] docs/STATE.md is empty or missing` was logged at ERROR twice in the live run.
        self.assertEqual(level_for("tool_finished", ok=False, kind="missing"), "warning")


if __name__ == "__main__":                                              # pragma: no cover
    unittest.main(verbosity=2)
