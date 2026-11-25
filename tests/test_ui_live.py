"""The live tail's contract: the loop writes what it is doing, the screens read it, and nothing
believes it more than that.

`QUEUE.md` task 4 was the last honest gap in the cockpit — it could say *who holds the device seat*
but not *what the team is doing right now*. The fix has three parts, and each has a failure mode
this file attacks:

* **the journal** (`core/activity.py`), written by the lane that runs. It must never raise into the
  loop, must stay bounded, must drop a torn line instead of wedging, and must stop claiming "still
  working" when the process that wrote it is gone.
* **the sentences** (`ui/live.py`). "building a feature" is not a sentence; *writing
  `script/player.gd`* is. Every tool in the shipped registry needs a plain-English form, a tool with
  no form must stay flagged technical instead of passing as friendly, and nothing the tail says may
  speak the developer's words on the operator's screen — or invent a verdict the engine never gave.
* **the panel** (`ui/web.py`, `panel.js`, `panel.css`). It may not write what it shows, it may not
  animate without a fact saying a role session is open, the two screens must show the same sentence,
  and the live tail must stay instrumentation: a fabricated journal must not be able to make a
  feature pass, widen a role, or buy a commit.
"""

from __future__ import annotations

import contextlib
import inspect
import io
import json
import re
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

from gamebuilder.core.activity import MAX_KEPT, ActivityJournal, brief_args, read_journal
from gamebuilder.core.evidence import Artefact, Record
from gamebuilder.llm.models import StreamEvent
from gamebuilder.ui import web
from gamebuilder.ui.factory_feed import FactoryFeed
from gamebuilder.ui.guide import JARGON
from gamebuilder.ui.live import (STREAM_ROWS, TOOL_SAY, activity_of, live_view, role_say,
                                 testable_verdict)
from gamebuilder.util.term import Theme


# --------------------------------------------------------------------------- fixtures

def _project(root: Path, *, name: str = "game") -> Path:
    ws = root / name
    (ws / "docs").mkdir(parents=True, exist_ok=True)
    (ws / "docs" / "GDD.md").write_text("# Hollow Signal\n\nA signal hunt on a dead relay.\n",
                                        encoding="utf-8")
    (ws / ".gamebuilder").mkdir(exist_ok=True)
    return ws


def _running_journal(ws: Path) -> ActivityJournal:
    """A journal in the middle of real work: a feature, a role up, a heavy pass in flight."""
    j = ActivityJournal(ws)
    j.run_opened(mode="factory", seed="a newsroom sim", workspace=ws, features=2, minutes=45)
    j.feature(seq=1, feature_id="F-1", title="The player lands with weight",
              team=["designer", "engineer", "artist", "qa", "reviewer"])
    j.role_started("engineer", "implement the landing feel")
    j.tool_started("fs_write", {"path": "script/player.gd", "content": "x" * 5000})
    j.tool_finished("fs_write", ok=True, dur_s=0.41, head="wrote 84 lines",
                    args={"path": "script/player.gd"})
    j.tool_started("godot_cli_validate", {}, heavy=True)
    return j


def _beat(ws: Path) -> dict:
    return json.loads((ws / ".gamebuilder" / "live" / "beat.json").read_text(encoding="utf-8"))


def _set_beat(ws: Path, **changes) -> None:
    path = ws / ".gamebuilder" / "live" / "beat.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(changes)
    path.write_text(json.dumps(data), encoding="utf-8")


class _Served(unittest.TestCase):
    """A real panel on a real loopback port, over HTTP, as the operator's browser sees it."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = _project(Path(self._tmp.name))
        self.calls: list[list[str]] = []

        def runner(argv: list[str]) -> int:
            self.calls.append(list(argv))
            return 0

        self.httpd, self.cockpit = web.serve(self.ws, port=0, once=True, runner=runner,
                                             seat=lambda: {"holder": "", "held_s": 0.0,
                                                           "completions_inflight": 0})
        self.addCleanup(self.httpd.server_close)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.tok = self.cockpit.token
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05},
                         daemon=True).start()
        self.addCleanup(self.httpd.shutdown)

    def get_json(self, path: str):
        url = f"{self.base}{path}?token={self.tok}"
        try:
            with urllib.request.urlopen(urllib.request.Request(url), timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            blob = exc.read()
            exc.close()                                        # an unclosed error fp is a leaked socket
            return exc.code, json.loads(blob.decode("utf-8", "replace") or "{}")

    def post(self, path: str, body: dict):
        req = urllib.request.Request(f"{self.base}{path}?token={self.tok}",
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json",
                                              "X-GB-Token": self.tok})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            exc.close()
            return exc.code, json.loads(raw or "{}")


# ------------------------------------------------------------------ the journal (the writer)

class JournalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = _project(Path(self._tmp.name))

    def test_the_journal_never_raises_into_the_run(self):
        """A panel is not allowed to be a fault line: an unwritable journal must cost nothing."""
        (self.ws / ".gamebuilder" / "live").write_text("not a directory")   # the classic collision
        j = ActivityJournal(self.ws)
        for call in (
            lambda: j.run_opened(mode="factory", seed="s", workspace=self.ws),
            lambda: j.feature(seq=1, feature_id="F", title="t", team=["engineer"]),
            lambda: j.role_started("engineer", "task"),
            lambda: j.tool_started("fs_write", {"path": "a.gd"}),
            lambda: j.tool_finished("fs_write", ok=False, dur_s=1.0, kind="refused"),
            lambda: j.quality(bar="slice", score=1, possible=8, breaches=["x"], ok=False),
            lambda: j.result(ok=False, status="failed"),
            lambda: j.stopped("interrupted"),
            lambda: j.run_closed(reason="done"),
        ):
            call()                                                    # nothing above may raise
        self.assertFalse(read_journal(self.ws).available,
                         "a journal that could not be written reported a run")

    def test_a_feed_keeps_narrating_when_the_journal_is_broken(self):
        """The feed's own failure path disables the *terminal* line; a dead journal must not reach it."""
        from gamebuilder.ui.factory_feed import FactoryFeed
        (self.ws / ".gamebuilder" / "live").write_text("not a directory")
        buf = io.StringIO()
        feed = FactoryFeed(stream=buf, enabled=False, quiet_s=0.0, tool_lines=False,
                           workspace=self.ws)
        feed.role_start("engineer", "task")

        class Ev:
            kind = "tool_start"
            tool_name = "fs_write"
            text = ""
            args = {"path": "script/player.gd"}
            ok = True
            dur = 0.0
            reason = ""
            data: dict = {}

        feed.event(Ev())
        feed.role_end("engineer", turns=3, tool_calls=1)
        self.assertEqual(feed._broken, "", "a broken live journal took the terminal narration down")
        self.assertIn("engineer", buf.getvalue())

    def test_the_journal_row_survives_a_malformed_feature_object(self):
        """The cockpit's whole idea of what is running comes from this record. A bad feature object
        may cost the coloured line; it may not cost the truth, mid-sentence, on the screen."""
        from gamebuilder.ui.factory_feed import FactoryFeed
        buf = io.StringIO()
        feed = FactoryFeed(stream=buf, enabled=True, quiet_s=0.0, workspace=self.ws)
        feed.feature(1, {"id": "F-9", "title": "made of a dict by mistake"}, ["engineer", "qa"])
        self.assertEqual(feed._broken, "", "one bad object took the narration down")
        rows = [r for r in read_journal(self.ws).events if r.get("kind") == "feature"]
        self.assertEqual(len(rows), 1, "the feature row never reached the journal")
        self.assertEqual(rows[0]["title"], "made of a dict by mistake")

    def test_the_completion_row_keeps_its_failure_kind(self):
        """`kind` was written twice into one dict literal, so the *failure* kind won and the reader —
        which dispatches on `kind == "tool"` — silently dropped every completion row."""
        j = ActivityJournal(self.ws)
        j.run_opened(mode="factory", seed="s", workspace=self.ws)
        j.role_started("engineer", "task")
        j.tool_started("fs_edit", {"path": "script/enemy.gd"})
        j.tool_finished("fs_edit", ok=False, dur_s=1.2, kind="needs-approval", head="needs you")
        rows = [r for r in read_journal(self.ws).events if r.get("tool") == "fs_edit"]
        self.assertEqual(len(rows), 1, "the completion row vanished from the journal")
        self.assertEqual(rows[0]["kind"], "tool")
        self.assertEqual(rows[0]["fail_kind"], "needs-approval")

    def test_arguments_are_pruned_to_what_identifies_the_call(self):
        """The screen wants `script/player.gd`, not the 4 KB of GDScript being written into it."""
        from gamebuilder.core.activity import ARG_MAX_CHARS, ARG_MAX_KEYS
        brief = brief_args({"path": "script/player.gd", "content": "x" * 9000,
                            "code": "func _p() -> void:\n\tpass", "text": "a whole document",
                            "scene": "main.tscn", "lines": 84, "surprise": "no"})
        self.assertEqual(brief, {"path": "script/player.gd", "scene": "main.tscn"},
                         "a payload field reached the journal, or an identifying field was dropped")
        long = brief_args({"path": "y" * 500})
        self.assertLessEqual(len(long["path"]), ARG_MAX_CHARS + 1)
        self.assertTrue(long["path"].endswith("…"), "an unbounded value was stored verbatim")
        many = brief_args({k: "v" for k in ("path", "target", "scene", "script", "name", "title",
                                           "query", "feature", "id", "kind")})
        self.assertLessEqual(len(many), ARG_MAX_KEYS, "the summary grew without a ceiling")

    def test_the_journal_stays_bounded(self):
        """An autopilot that runs for a week must not grow a hundred-megabyte live log."""
        j = ActivityJournal(self.ws)
        j.run_opened(mode="factory", seed="s", workspace=self.ws)
        j.role_started("engineer", "task")
        for i in range(MAX_KEPT * 3):
            j.tool_started("fs_read", {"path": f"script/s{i}.gd"})
            j.tool_finished("fs_read", ok=True, dur_s=0.01, head="read")
        path = self.ws / ".gamebuilder" / "live" / "events.jsonl"
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertLessEqual(len(lines), MAX_KEPT + 40, "the journal grew without bound")
        self.assertLess(path.stat().st_size, 2_000_000)
        self.assertEqual(len(read_journal(self.ws, limit=10).events), 10,
                         "the newest records stopped being readable")

    def test_a_run_that_was_killed_reads_as_stopped_and_not_as_working(self):
        """The whole reason a beat is a claim rather than a fact: check it, or it becomes a lie."""
        j = ActivityJournal(self.ws)
        j.run_opened(mode="factory", seed="s", workspace=self.ws)
        j.role_started("engineer", "task")
        j.tool_started("godot_cli_validate", {})
        self.assertTrue(read_journal(self.ws).running, "a live run was not reported as running")
        _set_beat(self.ws, pid=4_000_001)                    # a pid that is not this process
        act = read_journal(self.ws)
        self.assertIs(act.pid_alive, False)
        self.assertFalse(act.running, "a dead process was still reported as working")
        _set_beat(self.ws, ts=time.time() - 600)
        self.assertTrue(read_journal(self.ws).stale, "ten minutes of silence read as a beat")

    def test_a_clean_close_leaves_a_finished_beat(self):
        j = ActivityJournal(self.ws)
        j.run_opened(mode="factory", seed="s", workspace=self.ws)
        j.role_started("engineer", "task")
        j.run_closed(reason="plan built", done=2, failed=0)
        act = read_journal(self.ws)
        self.assertTrue(act.finished)
        self.assertFalse(act.running, "a run that ended kept claiming a role session was open")

    def test_a_journal_from_another_project_is_not_believed(self):
        """Two projects in one tree: A's beat must never be shown as B's activity."""
        other = _project(Path(self._tmp.name), name="other")
        j = ActivityJournal(other)
        j.run_opened(mode="factory", seed="someone else's game", workspace=other)
        j.role_started("engineer", "someone else's task")
        # the beat names `other`; hand the *reader* a copy of it in this tree and it must still refuse
        dst = self.ws / ".gamebuilder" / "live"
        dst.mkdir(parents=True, exist_ok=True)
        (dst / "beat.json").write_text((other / ".gamebuilder" / "live" / "beat.json")
                                       .read_text(encoding="utf-8"), encoding="utf-8")
        view = live_view(self.ws)
        self.assertFalse(view["available"], "the panel showed another project's run as this one's")
        self.assertEqual(view["phase"], "foreign")
        self.assertIn(str(other), view["why"])

    def test_a_torn_line_is_dropped_and_counted_not_fatal(self):
        d = self.ws / ".gamebuilder" / "live"
        d.mkdir(parents=True)
        (d / "events.jsonl").write_text(
            json.dumps({"ts": time.time(), "kind": "note", "text": "one"}) + "\n"
            + '{"ts": 1, "kind": "no', encoding="utf-8")
        act = read_journal(self.ws)
        self.assertEqual(len(act.events), 1)
        self.assertEqual(act.beat.get("_torn_lines"), 1)


# --------------------------------------------------------------- the sentences (what it says)

class SentencesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = _project(Path(self._tmp.name))
        (self.ws / "script").mkdir()
        (self.ws / "script" / "player.gd").write_text("extends CharacterBody2D\n", encoding="utf-8")
        self.j = _running_journal(self.ws)

    def test_a_sentence_names_the_thing_and_not_the_tool(self):
        """`fs_edit` is not an experience. The builder wants the file, the scene, the name."""
        rows = {r["tool"]: r for r in live_view(self.ws)["tail"] if r.get("tool")}
        row = rows["fs_write"]
        self.assertIn("script/player.gd", row["say"])
        self.assertNotIn("fs_write", row["say"], "the sentence was the tool's own name")
        self.assertFalse(row["technical"])

    def test_every_shipped_tool_has_a_plain_sentence(self):
        """Coverage against the real registry, not a list someone keeps by eye: a tool with no plain
        form silently degrades into jargon on the operator's screen."""
        from gamebuilder.harness import Harness
        h = Harness.build(workspace=self.ws, mcp_enabled=False, read_only=True)
        try:
            names = set(h.registry.names())
        finally:
            h.shutdown()
        missing = sorted(n for n in names if n not in TOOL_SAY)
        self.assertEqual(missing, [],
                         f"{len(missing)} tool(s) have no plain-English activity sentence: {missing}")
        # …and a sentence is only as concrete as the arguments the tool actually receives: a
        # placeholder the tool never sends leaves the row flagged technical forever
        props: dict[str, set[str]] = {}
        for spec in h.registry.schemas():
            fn = spec.get("function", {})
            props[fn.get("name", "")] = set((fn.get("parameters") or {}).get("properties") or {})
        stale = []
        for name, template in TOOL_SAY.items():
            if name not in props:
                continue
            for ph in re.findall(r"\{(\w+)\}", template):
                if ph not in props[name] and ph not in ("path", "about"):
                    stale.append(f"{name} says {{{ph}}} but the tool never receives {ph}")
        self.assertEqual(stale, [], "some sentences can never be filled in: " + "; ".join(stale))
        for name, template in TOOL_SAY.items():
            self.assertTrue(template.strip(), f"{name} has an empty sentence")
            self.assertNotIn("...", template, f"{name}'s sentence trails off into a placeholder")
            doing, technical = activity_of(name, {})
            self.assertFalse(technical,
                             f"{name} reads as jargon when called with no arguments: {doing!r}")

    def test_an_unnamed_tool_stays_technical_and_says_its_own_name(self):
        """Better the real verb than a friendly lie: an unmapped tool must not be dressed up."""
        before = live_view(self.ws)["headline"]
        self.j.tool_started("mystery_pass", {"path": "script/player.gd"})
        view = live_view(self.ws)
        self.assertNotEqual(view["headline"], before)
        self.assertTrue(view["technical"], "an unmapped tool was presented as a friendly sentence")
        self.assertIn("mystery_pass", view["headline"])

    def test_the_tail_never_speaks_the_developer_s_language(self):
        """The banned words stay in the developer fold — including in sentences we generate."""
        self.j.tool_finished("godot_cli_validate", ok=False, dur_s=31.2, kind="role-scope",
                             head="SCRIPT ERROR: enemy.gd:14", chip="validate ✗ 3 errors")
        self.j.quality(bar="slice", score=6, possible=8,
                       breaches=["asset provenance missing"], ok=False)
        self.j.role_skipped("artist", "the feature adds no art")
        self.j.result(ok=True, status="done", sha="a" * 12, title="The player lands with weight")
        v = live_view(self.ws)
        for text in [v["headline"], v["subline"]] + [r["say"] for r in v["tail"]]:
            for word in JARGON:
                self.assertIsNone(re.search(rf"\b{word}\b", text or "", re.I),
                                  f"the live tail says {word!r} to a person: {text!r}")

    def test_elapsed_time_comes_from_the_record_and_not_from_a_guess(self):
        """`tool_age_s` is `now - the moment it started`, so the panel can tick locally between polls
        and still be telling the truth when it disagrees with the browser."""
        _set_beat(self.ws, tool_since=time.time() - 40.0)
        self.assertAlmostEqual(live_view(self.ws)["tool_age_s"], 40.0, delta=2.0)
        self.j.tool_finished("godot_cli_validate", ok=True, dur_s=41.0, chip="validate ✓ 0 errors")
        self.assertEqual(live_view(self.ws)["tool_age_s"], 0.0, "a finished pass was still being timed")

    def test_a_failing_pass_is_a_red_row_carrying_the_engine_s_own_number(self):
        self.j.tool_finished("godot_cli_test", ok=False, dur_s=9.4, kind="",
                             head="2 failed", chip="tests 10/12 ✗")
        row = next(r for r in live_view(self.ws)["tail"] if r["tool"] == "godot_cli_test")
        self.assertEqual(row["mark"], "bad")
        self.assertIn("10/12", row["say"], "the chip's measurement never reached the sentence")
        self.assertEqual(row["dur_s"], 9.4)

    def test_absence_is_a_state_and_not_a_spinner(self):
        """An idle panel is inert. A panel that pulses while nothing runs is decoration, and
        decoration about liveness is the lie this lane exists to remove."""
        v = live_view(_project(Path(self._tmp.name), name="never-run"))
        self.assertFalse(v["available"])
        self.assertEqual(v["phase"], "idle")
        self.assertFalse(v["animate"], "an idle panel asked to be animated")
        self.assertEqual(v["headline"], "Nothing is running")
        self.assertTrue(v["why"], "absence with no reason is wallpaper")

    def test_a_quiet_loop_is_named_quiet_rather_than_busy(self):
        _set_beat(self.ws, pid=4_000_002)
        v = live_view(self.ws)
        self.assertEqual(v["phase"], "quiet")
        self.assertFalse(v["animate"])
        self.assertIn("gone", v["subline"])

    def test_the_roster_shows_who_is_up_and_who_was_not_needed(self):
        self.j.role_closed("engineer", ok=True, turns=11, tool_calls=18, wall_s=120.0)
        self.j.role_skipped("artist", "the feature adds no art")
        self.j.role_started("qa", "play it and capture the verdict")
        states = {t["role"]: t["state"] for t in live_view(self.ws)["team"]}
        self.assertEqual(states["engineer"], "done")
        self.assertEqual(states["artist"], "skipped")
        self.assertEqual(states["qa"], "now")
        self.assertEqual(states["reviewer"], "next")
        skipped = next(t for t in live_view(self.ws)["team"] if t["role"] == "artist")
        self.assertIn("the feature adds no art", skipped["note"],
                      "a skip with no reason looks like a failure")

    def test_the_headline_says_what_is_being_built_not_that_something_is(self):
        """The requirement in the user's own words: never 'it is building a feature'."""
        v = live_view(self.ws)
        self.assertIn("The player lands with weight", v["subline"])
        self.assertIn("the engineer", v["headline"])
        self.assertNotIn(v["headline"].lower(), {"building a feature", "working", "running"})
        self.assertIn("the engineer", role_say("engineer"))

    def test_the_mission_names_the_driver_and_the_way_out(self):
        """The agent drives; the human navigates. The panel has to say who is driving, what the
        objective is, and what stops the run — or the operator has no idea how to intervene."""
        v = live_view(self.ws)
        m = v["mission"]
        self.assertEqual(m["driver"], "the engineer", "the screen could not say who is driving")
        self.assertEqual(m["objective"], "The player lands with weight")
        self.assertIn("newsroom sim", m["seed"])
        self.assertIn("2 feature(s)", m["will_stop_when"])
        self.assertEqual(m["next_up"], ["the artist", "the tester", "the reviewer"])
        self.assertEqual(m["features_asked"], 2)
        self.assertEqual(v["progress"]["shipped"], 0)
        self.assertEqual(v["progress"]["remaining"], 2, "nothing has shipped, so nothing is 'left'")
        # an idle screen must not name a driver that is not there
        idle = live_view(_project(Path(self._tmp.name), name="nobody-here"))["mission"]
        self.assertEqual(idle["driver"], "nobody")

    def test_a_refusal_that_needs_a_human_reaches_the_screen_with_a_command(self):
        """RISK-tier work is never automatic, so the honest UI is a line to type — not a button, and
        not silence while the loop waits on a `y` nobody can see."""
        self.j.tool_started("git_rollback", {"to": "abc123"})
        self.j.tool_finished("git_rollback", ok=False, dur_s=0.2, kind="needs-approval")
        n = live_view(self.ws)["needs_you"]
        self.assertEqual(n["tool"], "git_rollback")
        self.assertEqual(n["kind"], "needs-approval")
        self.assertIn("your approval", n["what"])
        self.assertIn("gamebuilder shell", n["command"])
        row = next(r for r in live_view(self.ws)["tail"] if r["tool"] == "git_rollback")
        self.assertEqual(row["mark"], "bad")
        self.assertIn("your approval", row["say"])
        # …and a stale refusal is history, not a prompt: the wait has to be recent
        old = _project(Path(self._tmp.name), name="waited-too-long")
        aged = ActivityJournal(old, clock=lambda: time.time() - 100_000)
        aged.run_opened(mode="factory", seed="s", workspace=old)
        aged.role_started("engineer", "task")
        aged.tool_started("git_rollback", {"to": "abc123"})
        aged.tool_finished("git_rollback", ok=False, dur_s=0.2, kind="needs-approval")
        self.assertEqual(live_view(old)["needs_you"], {},
                         "an old refusal was still being shown as a wait state")

    def test_a_file_the_loop_touched_is_offered_open_not_guessed(self):
        files = live_view(self.ws)["files"]
        self.assertIn("script/player.gd", files)
        self.assertNotIn("script/never_written.gd", files,
                         "the panel offered to open a file that does not exist")


# ------------------------------------------------------ "can I test it yet?" (measured or nothing)

class _Idx:
    """A measured index stand-in: exactly the numbers a verdict is allowed to read."""

    def __init__(self, **vals: float | None):
        self.vals = vals

    def value(self, metric: str):
        return self.vals.get(metric)


def _record(*, green: bool, tests: int = 0, failed: int = 0) -> Record:
    arts = [] if not green else [
        Artefact(kind="log", path=".gamebuilder/godot/logs/t.log", sha256="a" * 64, bytes=420)]
    return Record(id="ev-1", ts=time.time(), tool="godot_cli_test", feature="F-1", role="qa",
                  sha="deadbeefcafe" if green else "", exit_code=0 if green else 1,
                  tests_passed=tests, tests_failed=failed, artefacts=arts)


GREEN = dict(scripts=6, scenes=3, input_actions=4, verify_exit=0.0, tests_passing=12,
             structural_errors=0.0, fps_measured=58)


class TestableTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = _project(Path(self._tmp.name))
        (self.ws / "project.godot").write_text("[application]\n", encoding="utf-8")
        (self.ws / "main.tscn").write_text("[node name=Main]\n", encoding="utf-8")
        (self.ws / "scenes").mkdir()
        (self.ws / "scenes" / "menu.tscn").write_text("[node name=Menu]\n", encoding="utf-8")

    def test_reached_only_when_the_engine_s_own_pass_says_so(self):
        out = testable_verdict(self.ws, index=_Idx(**GREEN), records=[_record(green=True, tests=12)])
        self.assertTrue(out["reached"])
        self.assertEqual(out["level"], "you can test it")
        self.assertIn("12 passed", out["tests"])
        self.assertEqual(out["sha"], "deadbeefca")
        self.assertTrue(out["playable"])
        self.assertEqual(out["unknown"], [], "a metric nobody probed must be listed as unknown")
        self.assertEqual(out["level"], "you can test it")

    def test_a_red_capture_is_not_a_green_screen(self):
        """The evidence rule applied to the dashboard: an exit code of 1 is not 'close enough'."""
        idx = _Idx(**{**GREEN, "verify_exit": 1.0, "tests_passing": 0, "fps_measured": None})
        out = testable_verdict(self.ws, index=idx, records=[_record(green=False)])
        self.assertFalse(out["reached"])
        self.assertTrue(out["why"], "a refusal with no reason is a shrug")

    def test_nobody_measuring_it_is_never_testable(self):
        out = testable_verdict(self.ws, index=_Idx(), records=[])     # every probe unknown
        self.assertFalse(out["reached"])
        self.assertNotEqual(out["level"], "you can test it")
        self.assertTrue(out["unknown"], "unprobed metrics must be reported as unprobed")

    def test_a_game_the_loop_cannot_walk_says_so(self):
        """A captured green pass does not mean anybody can *play* it: the key map is its own fact."""
        idx = _Idx(**{**GREEN, "input_actions": 0})
        out = testable_verdict(self.ws, index=idx, records=[_record(green=True, tests=12)])
        self.assertTrue(out["reached"], "the captured pass is still the pass")
        self.assertFalse(out["playable"])
        self.assertIn("key map", out["play_note"])
        unmeasured = testable_verdict(self.ws, index=_Idx(**{**GREEN, "input_actions": None}),
                                     records=[_record(green=True, tests=12)])
        self.assertFalse(unmeasured["playable"])
        self.assertIn("nobody has read", unmeasured["play_note"],
                      "an unprobed key map must not read as an empty one")

    def test_the_commands_it_hands_over_parse_under_the_real_parser(self):
        """The parity rule for the one line the panel tells a human to type: a flag argparse has
        never heard of is how a 'run the tests' line becomes an exit-2 shrug."""
        from gamebuilder.cli import build_parser
        out = testable_verdict(self.ws, index=_Idx(**GREEN), records=[_record(green=True, tests=12)])
        self.assertTrue(out["commands"], "it reached a build and offered no way to check it")
        parser = build_parser()
        joined = " ".join(c["argv"] for c in out["commands"])
        self.assertIn("godot test", joined)
        self.assertIn("godot validate", joined)
        self.assertIn("godot playtest", joined)
        self.assertIn("evidence", joined)
        for cmd in out["commands"]:
            argv = cmd["argv"].split()
            self.assertEqual(argv[0], "gamebuilder")
            self.assertNotIn("{", joined, f"{cmd['argv']} ships an unfilled placeholder")
            try:
                ns = parser.parse_args(argv[1:])
            except SystemExit as exc:
                self.fail(f"the panel tells you to type {cmd['argv']!r}, which the CLI rejects "
                          f"(exit {exc.code})")
            self.assertIn(str(self.ws), cmd["argv"], "the command does not name this project")

    def test_the_panel_offers_no_button_for_an_engine_pass(self):
        """Engine passes stay typed: `godot`, `snapshot`, push and rollback are CLI_ONLY in the
        action table, so the only honest control is a line to copy."""
        from gamebuilder.ui.console import CLI_ONLY
        for name in ("godot", "snapshot", "steer"):
            self.assertIn(name, CLI_ONLY, f"{name} became a button")


# ------------------------------------------------------------------------ the panel (the reader)

class PanelTests(_Served):
    def test_the_panel_names_the_role_the_step_and_the_elapsed_seconds(self):
        """The acceptance line for this feature, literally: the role and tool the feed last committed,
        with the seconds that call has been running."""
        _running_journal(self.ws)
        status, payload = self.get_json("/api/live")
        self.assertEqual(status, 200)
        live = payload["live"]
        self.assertEqual(live["role"], "engineer")
        self.assertEqual(live["tool"], "godot_cli_validate")
        self.assertIn("asking the engine to check every script", live["tool_say"])
        self.assertGreaterEqual(live["tool_age_s"], 0.0)
        self.assertTrue(live["animate"])
        self.assertIn("The player lands with weight", live["subline"])
        self.assertTrue(live["sources"], "the numbers arrived with no file behind them")

    def test_polling_the_live_route_changes_not_one_byte(self):
        """The read-only rule, one route further: a screen may not manufacture its subject, and the
        journal is written by the run — never by the thing watching it."""
        _running_journal(self.ws)
        self.get_json("/api/live")

        def tree() -> list[tuple[str, int, int, int]]:
            return [(p.relative_to(self.ws).as_posix(), st.st_mode, st.st_size, st.st_mtime_ns)
                    for p in sorted(self.ws.rglob("*")) for st in [p.stat()]]

        before = tree()
        for _ in range(4):
            self.assertEqual(self.get_json("/api/live")[0], 200)
            self.assertEqual(self.get_json("/api/state")[0], 200)
        self.assertEqual(tree(), before, "watching the loop changed the loop's own files")
        from gamebuilder.safety.gpu import GATE
        self.assertEqual(GATE.holder(), "", "drawing the live band took the device seat")

    def test_the_run_transcript_arrives_over_http_and_painting_it_writes_nothing(self):
        """The browser asks a socket for this, not a function call: one round trip must carry the
        run's own lines, escape-free, and drawing them may not touch the project."""
        feed = FactoryFeed(theme=Theme(enabled=True), stream=io.StringIO(), enabled=True,
                           workspace=self.ws)
        feed.journal.run_opened(mode="factory", seed="a newsroom sim", workspace=self.ws)
        feed.role_start("engineer", "implement the landing feel")
        feed.event(StreamEvent(kind="tool_start", tool_name="fs_read",
                               text="", args={"path": "script/player.gd"}))
        feed.event(StreamEvent(kind="tool_end", tool_name="fs_read", text="24 lines", ok=True,
                               dur=0.2, reason="", data={}))
        feed.warning("same file rewritten 12× — circuit breaker suggests a new approach")

        status, payload = self.get_json("/api/live")
        self.assertEqual(status, 200)
        self.assertNotIn("\x1b", json.dumps(payload), "the served payload was handed a colour escape")
        stream = payload["live"]["stream"]
        self.assertTrue(any("circuit breaker" in r["text"] for r in stream),
                        "the line that explains a stalled feature never reached the browser")
        self.assertTrue(any(r["tone"] == "bad" for r in stream))

        def tree() -> list[tuple[str, int, int]]:
            return [(p.relative_to(self.ws).as_posix(), st.st_size, st.st_mtime_ns)
                    for p in sorted(self.ws.rglob("*")) for st in [p.stat()]]

        before = tree()
        for _ in range(5):
            self.assertEqual(self.get_json("/api/live")[0], 200)
        self.assertEqual(tree(), before, "streaming the run changed the run's own files")

    def test_the_live_band_works_with_nothing_running(self):
        bare = _project(Path(self._tmp.name), name="empty-project")
        cockpit = web.Cockpit(bare, runner=lambda argv: 0,
                              seat=lambda: {"holder": "", "held_s": 0.0, "completions_inflight": 0})
        live = cockpit.live()
        self.assertFalse(live["available"])
        self.assertFalse(live["animate"])
        self.assertEqual(live["headline"], "Nothing is running")
        self.assertEqual(live["mission"]["driver"], "nobody")

    def test_a_wedged_run_is_reported_as_quiet_not_busy(self):
        _running_journal(self.ws)
        _set_beat(self.ws, pid=4_000_003)
        live = self.get_json("/api/live")[1]["live"]
        self.assertEqual(live["phase"], "quiet")
        self.assertFalse(live["animate"], "a wedged run was still being drawn as working")

    def test_the_two_screens_show_the_same_sentence(self):
        """One read model, two front ends: the terminal board and the cockpit must not keep two
        opinions about what the loop is doing."""
        from gamebuilder.ui.viewmodel import RunModel
        _running_journal(self.ws)
        model = RunModel.build(self.ws, include=("live",))
        self.assertTrue(model.sections["live"].ok)
        self.assertEqual(dict(model.sections["live"].rows)["right now"],
                         self.get_json("/api/live")[1]["live"]["headline"])

    def test_the_two_screens_say_the_same_thing_about_the_pictures(self):
        """The terminal board and the cockpit must not keep two opinions about the game's faces."""
        from gamebuilder.ui.viewmodel import RunModel
        from tests.test_progress_shots import _Lane, _camera
        _running_journal(self.ws)
        _camera(self.ws, _Lane(self.ws), min_gap_s=0.0).shoot(feature="Player can jump", role="qa")
        live = self.get_json("/api/live")[1]["live"]
        self.assertEqual(live["shot_count"], 1)
        rows = dict(RunModel.build(self.ws, include=("live",)).sections["live"].rows)
        self.assertIn(live["shots"][0]["caption"], rows["pictures"])
        self.assertIn("nobody has looked yet", rows["pictures"],
                      "an unreviewed picture must not be reported as reviewed on either screen")

    def test_the_tail_is_instrumentation_and_never_a_gate(self):
        """A fabricated live record must buy nothing: no pass, no commit, no widened role."""
        from gamebuilder.core.quality import Evidence, QualityBar
        from gamebuilder.harness import Harness

        def bar_and_scope() -> tuple[int, list[str]]:
            h = Harness.build(workspace=self.ws, mcp_enabled=False, read_only=True)
            try:
                return (len(QualityBar("aaa").assess(Evidence()).breaches),
                        sorted(h.agent.allow_only or []))
            finally:
                h.shutdown()

        _running_journal(self.ws)
        before = bar_and_scope()
        j = ActivityJournal(self.ws)
        j.quality(bar="aaa", score=99, possible=99, ok=True)
        j.result(ok=True, status="done", sha="f" * 12, title="Everything works")
        j.released("f" * 12)
        self.assertEqual(before, bar_and_scope(),
                         "what the loop wrote to its own live log was consulted by a gate")
        # and no gate even reads it: the journal is not an input to any judgement in the loop. The
        # one thing the loop may take from that module is `brief_args`, a pure pruning helper — the
        # agent uses it to bound what it *emits*, and it reads nothing back.
        root = HERE.parent
        reader = re.compile(r"ActivityJournal|read_journal|ui\.live")
        for rel in ("core/quality.py", "core/evidence.py", "core/acceptance.py", "core/agent.py",
                    "core/factory.py", "core/autopilot.py", "core/circuit.py"):
            hit = reader.search((root / rel).read_text(encoding="utf-8"))
            self.assertIsNone(hit,
                              f"{rel} reaches for the live journal ({hit and hit.group(0)}) — that "
                              f"file is output for a screen, not evidence for a gate")
        agent_src = (root / "core" / "agent.py").read_text(encoding="utf-8")
        taken = [m.group(1) for m in re.finditer(r"from \.activity import ([a-z_]+)", agent_src)]
        self.assertEqual(taken, ["brief_args"],
                         "the agent started taking something else from the journal")

    def test_the_steer_box_is_the_navigator_s_only_move_and_it_is_data(self):
        """The agent drives; the operator corrects the path. One input, one existing key, and the
        body carries a sentence, never a command."""
        from gamebuilder import cli
        _running_journal(self.ws)
        status, res = self.post("/api/action", {"key": "2", "note": "make the dash feel heavier"})
        self.assertEqual(status, 200, res)
        self.assertTrue(self.calls and self.calls[0][0] == "steer",
                        f"the panel ran {self.calls[:1]} instead of the steer command")
        self.assertIn("make the dash feel heavier", " ".join(self.calls[0]))
        # the panel says "heard" — so the argv it sent has to be the one that really writes the inbox
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["steer", "--dir", str(self.ws),
                                       "make the dash feel heavier"]), 0)
        inbox = self.ws / ".gamebuilder" / "steer.jsonl"
        self.assertTrue(inbox.is_file(), "the note never reached the loop's inbox")
        self.assertIn("make the dash feel heavier", inbox.read_text(encoding="utf-8"))

    def test_the_steer_box_rejects_a_command_dressed_as_guidance(self):
        _running_journal(self.ws)
        for body in ({"key": "2", "note": "x", "argv": ["shell", "rm", "-rf", "/"]},
                     {"key": "2", "command": "git push --force"}):
            status, res = self.post("/api/action", body)
            self.assertEqual(status, 400, f"{body} was accepted: {res}")


# --------------------------------------------------------------- the front end as actually shipped

HERE = Path(web.__file__).parent


class PanelAssetTests(unittest.TestCase):
    def test_the_front_end_is_two_files_the_wheel_carries(self):
        css, js = HERE / "panel.css", HERE / "panel.js"
        self.assertTrue(css.is_file() and js.is_file(), "the cockpit's front end left the package")
        py = (HERE.parent.parent / "pyproject.toml").read_text(encoding="utf-8")
        for asset in ("panel.css", "panel.js"):
            self.assertIn(asset, py,
                          f"{asset} is not declared as package data — an installed wheel would ship "
                          f"a panel with no styles or no behaviour")

    def test_the_served_page_is_assembled_from_those_files_not_a_copy(self):
        self.assertIn((HERE / "panel.js").read_text(encoding="utf-8").strip()[:400], web._PAGE)
        self.assertIn((HERE / "panel.css").read_text(encoding="utf-8").strip()[:200], web._PAGE)

    def test_the_panel_ships_nothing_the_box_has_to_download(self):
        page = web._PAGE.replace("http://127.0.0.1", "").replace("http://www.w3.org/2000/svg", "")
        for scheme in ("http://", "https://"):
            self.assertNotIn(scheme, page, f"{scheme} appears in the served page")
        for needle in ("<script src", "cdn.", "unpkg", "jsdelivr", "googleapis"):
            self.assertNotIn(needle, page, f"the page reaches for {needle}")

    def test_the_page_script_parses(self):
        import shutil
        node = shutil.which("node")
        if not node:
            self.skipTest("no js engine on this box")
        src = re.search(r"<script>(.*)</script>", web._PAGE, re.S).group(1)
        path = Path(tempfile.mkdtemp()) / "panel.js"
        path.write_text(src, encoding="utf-8")
        proc = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, f"the panel's script does not parse:\n{proc.stderr[:800]}")

    def test_the_components_have_one_source_of_truth(self):
        """One poller per route: a component that fetches for itself becomes a second answer to the
        same question, which is the failure this project keeps paying for."""
        js = (HERE / "panel.js").read_text(encoding="utf-8")
        self.assertEqual(js.count('get("/api/state")'), 1)
        self.assertEqual(js.count('get("/api/live")'), 1)
        self.assertEqual(js.count("async function pollState"), 1)
        self.assertEqual(js.count("async function pollLive"), 1)
        for forbidden in ("XMLHttpRequest", "EventSource", "WebSocket", "import(", "require("):
            self.assertNotIn(forbidden, js, f"the front end reaches for {forbidden}")

    def test_an_idle_panel_has_nothing_to_anim(self):
        """The CSS, not just the payload: motion must be gated on the run's own beat, and a machine
        that says 'reduce motion' must be believed."""
        css = (HERE / "panel.css").read_text(encoding="utf-8")
        self.assertIn("[data-phase=running]", css,
                      "the live band animates without a running fact behind it")
        self.assertIn("prefers-reduced-motion", css)

    def test_the_live_band_is_wired_into_both_pages(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws = _project(Path(tmp.name), name="wired")
        self.assertIn("<gb-band", web._PAGE)
        self.assertIn('customElements.define("gb-band"', (HERE / "panel.js").read_text("utf-8"))
        for anchor in ("lvnow", "lvsub", "lvroster", "lvtail", "lvneed", "lvcheck"):
            self.assertIn(f'id="{anchor}"', web._PAGE, f"the live band lost #{anchor}")
        from gamebuilder.ui.viewmodel import SECTIONS, RunModel
        self.assertEqual(SECTIONS[0], "live", "the terminal board no longer leads with the loop")
        _running_journal(ws)
        model = RunModel.build(ws, include=("live", "status"))
        self.assertEqual(list(model.sections)[0], "live", "the board buried the live row")


# ------------------------------------------------------- the run's own words, in the browser
class TranscriptTests(unittest.TestCase):
    """The cockpit was asked for the terminal's stream: the tool chatter, the circuit breaker's
    warning, a role's bill of calls. Those lines exist because `FactoryFeed` prints them; the journal
    mirrors them, and the panel prints the same bytes. Four ways this goes wrong, each asserted:
    the volatile heartbeat becoming history, escapes reaching a browser, `--json-lines` leaving the
    panel with nothing human to say, and a run of identical calls pushing every real event off screen.
    """

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = _project(Path(self._tmp.name), name="transcript")

    def _feed(self, *, machine: bool = False, enabled: bool = False,
              stream=None) -> FactoryFeed:
        feed = FactoryFeed(theme=Theme(enabled=enabled), stream=stream or io.StringIO(),
                           enabled=enabled, machine=machine, workspace=self.ws)
        feed.journal.run_opened(mode="factory", seed="a newsroom sim", workspace=self.ws,
                                features=2, minutes=45)
        return feed

    def _engineer_session(self, feed: FactoryFeed, *, calls: int = 12) -> FactoryFeed:
        """One role session, driven the way `Agent.run` drives it: starts, ends, and a warning between."""
        feed.feature(1, {"id": "F-1", "title": "The player lands with weight"},
                     ["designer", "engineer", "qa"])
        feed.role_start("engineer", "implement the landing feel", turns=0, limit_s=600.0)
        for _ in range(calls):
            feed.event(StreamEvent(kind="tool_start", tool_name="fs_ls", text="", args={"path": "."}))
            feed.event(StreamEvent(kind="tool_end", tool_name="fs_ls", text="6 entries", ok=True,
                                   dur=0.04, reason="", data={}))
        feed.warning("same file rewritten 12× — circuit breaker suggests a new approach")
        feed.role_end("engineer", turns=1, tool_calls=calls, note="12 passed",
                      verify="fs_ls×12 ✓", ok=True)
        return feed

    # ------------------------------------------------------------------ what is recorded
    def test_the_panel_shows_the_lines_the_terminal_printed(self):
        self._engineer_session(self._feed())
        stream = live_view(self.ws)["stream"]
        text = "\n".join(r["text"] for r in stream)
        self.assertIn("circuit breaker suggests a new approach", text,
                      "the one line that explains a stalled feature was terminal-only")
        self.assertIn("The player lands with weight", text)
        self.assertIn("fs_ls×12", text,
                      "a role's bill of calls — what it spent its turns on — never reached the panel")
        self.assertGreater(len(stream), 3, "the stream arrived empty")
        self.assertEqual([r["ts"] for r in stream], sorted([r["ts"] for r in stream], reverse=True),
                         "the stream must arrive newest first, like the tail")

    def test_no_escape_sequence_reaches_the_record(self):
        """The terminal paints with colour; the browser must never see the paint."""
        self._engineer_session(self._feed(enabled=True))
        raw = (self.ws / ".gamebuilder" / "live" / "events.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("\x1b", raw, "the journal stored a colour escape, so the panel prints paint")
        for row in live_view(self.ws)["stream"]:
            self.assertNotIn("\x1b", row["text"])

    def test_the_machine_plane_leaves_the_panel_nothing_human(self):
        """`--json-lines` keeps stdout machine-clean. The cockpit is the only screen then, so the
        transcript has to survive the switch — a panel that goes blank under `| tee` is worse than the
        bug this started as."""
        out = io.StringIO()
        self._engineer_session(self._feed(machine=True, stream=out))
        printed = out.getvalue()
        self.assertNotIn("circuit breaker", printed,
                         "--json-lines leaked a human line onto the machine plane")
        for line in [ln for ln in printed.splitlines() if ln.strip()][:6]:
            self.assertIsInstance(json.loads(line), dict)
        self.assertIn("circuit breaker", "\n".join(r["text"] for r in live_view(self.ws)["stream"]))

    def test_the_heartbeat_never_becomes_history(self):
        """The volatile line is a repaint. Recording it would turn a live view into a log that says
        nothing but *still here*, and would push the circuit breaker's warning off the screen."""
        feed = self._feed()
        feed.role_start("engineer", "implement the landing feel")
        before = len(live_view(self.ws)["stream"])
        for tick in range(20):
            feed.beat(now=time.time() + tick * 0.2)
        self.assertEqual(len(live_view(self.ws)["stream"]), before,
                         "a heartbeat repaint was journalled as something that happened")

    def test_the_record_stays_bounded_however_long_the_run_is(self):
        feed = self._feed()
        for i in range(400):
            feed.warning(f"warning {i}")
        raw = (self.ws / ".gamebuilder" / "live" / "events.jsonl").read_text(encoding="utf-8")
        self.assertLessEqual(len(raw.splitlines()), MAX_KEPT,
                             "a week-long autopilot grew the live log past its ceiling")
        self.assertLessEqual(len(live_view(self.ws)["stream"]), STREAM_ROWS)

    # ------------------------------------------------------------------ how it reads
    def test_a_tool_called_twelve_times_is_one_line_with_a_count(self):
        """The terminal says `fs_ls ×12`; the tail said it twelve times, which is how the interesting
        rows fell off the bottom of the panel during exactly the session that needed reading."""
        self._engineer_session(self._feed())
        rows = live_view(self.ws)["tail"]
        listed = [r for r in rows if r["tool"] == "fs_ls"]
        self.assertEqual(len(listed), 1, "twelve identical calls drew twelve rows")
        self.assertEqual(listed[0]["n"], 12)
        self.assertAlmostEqual(listed[0]["dur_s"], 0.48, places=2,
                               msg="a folded row must bill the whole run, not its last call")

    def test_an_interleaved_read_edit_read_is_still_three_acts(self):
        feed = self._feed()
        feed.role_start("engineer", "implement the landing feel")
        for tool, args, ok in (("fs_read", {"path": "script/player.gd"}, True),
                               ("fs_edit", {"path": "script/player.gd"}, True),
                               ("fs_read", {"path": "script/player.gd"}, True)):
            feed.event(StreamEvent(kind="tool_start", tool_name=tool, text="", args=args))
            feed.event(StreamEvent(kind="tool_end", tool_name=tool, text="", ok=ok, dur=0.1,
                                   reason="", data={}))
        rows = [r for r in live_view(self.ws)["tail"] if r["kind"] == "tool"]
        self.assertEqual(len(rows), 3, "folding merged acts that a reader needs to see apart")
        self.assertTrue(all(r.get("n", 1) == 1 for r in rows))

    def test_the_warning_that_explains_a_stalled_feature_is_toned_not_wallpaper(self):
        self._engineer_session(self._feed())
        rows = {r["text"]: r["tone"] for r in live_view(self.ws)["stream"]}
        breaker = next(t for t in rows if "circuit breaker" in t)
        self.assertEqual(rows[breaker], "bad", "the run's own diagnosis rendered as scenery")
        self._engineer_session(self._feed(), calls=1)

    def test_the_clock_is_stated_once(self):
        """`_commit` stamps the line for the terminal; the row already carries the clock, so the panel
        would otherwise print the same time twice per row."""
        self._engineer_session(self._feed())
        for row in live_view(self.ws)["stream"]:
            self.assertNotRegex(row["text"], r"^\[\d\d:\d\d:\d\d\]", "the stamp doubled on the row")
            self.assertRegex(row["at"], r"^\d\d:\d\d:\d\d$")

    # ------------------------------------------------------------------ the page
    def test_the_page_carries_the_stream_and_polling_it_writes_nothing(self):
        from gamebuilder.safety.gpu import GATE
        self._engineer_session(self._feed())
        cockpit = web.Cockpit(self.ws, runner=lambda argv: 0,
                              seat=lambda: {"holder": "", "held_s": 0.0, "completions_inflight": 0})
        self.assertIn("<gb-log", web._PAGE)
        self.assertIn('customElements.define("gb-log"', (HERE / "panel.js").read_text("utf-8"))
        self.assertIn("gb-log", (HERE / "panel.css").read_text("utf-8"),
                      "the log element has no display rule, so it renders as nothing")
        stream = cockpit.live()["stream"]
        self.assertTrue(any("circuit breaker" in r["text"] for r in stream))

        def tree() -> list[tuple[str, int, int, int]]:
            return [(p.relative_to(self.ws).as_posix(), st.st_mode, st.st_size, st.st_mtime_ns)
                    for p in sorted(self.ws.rglob("*")) for st in [p.stat()]]

        before = tree()
        for _ in range(6):
            cockpit.live()
        self.assertEqual(tree(), before, "watching the stream changed the run's own files")
        self.assertEqual(GATE.holder(), "", "drawing the stream took the device seat")

    def test_an_idle_panel_names_the_directory_it_is_reading(self):
        """"Nothing is running" is worthless when the real reason is that the panel was pointed at a
        different directory than the run — so the read names the file it looked for."""
        bare = _project(Path(self._tmp.name), name="elsewhere")
        live = live_view(bare)
        self.assertFalse(live["available"])
        self.assertEqual(live["watching"], str(bare / ".gamebuilder" / "live"))
        self.assertIn(str(bare), live["why"])
        self.assertIn("--dir", live["why"],
                      "the panel said 'nothing is running' without saying which project it asked")
        self.assertEqual(web.Cockpit(bare, runner=lambda argv: 0).live()["watching"],
                         str(bare / ".gamebuilder" / "live"))

    def test_a_stream_line_is_not_a_fact_about_the_game(self):
        """The transcript is prose the model wrote about itself. It may be shown and billed; it may
        not be believed. A journal claiming a green build changes no gate and no role's scope."""
        from gamebuilder.core.quality import Evidence, QualityBar
        from gamebuilder.harness import Harness
        feed = self._feed()
        feed.role_start("engineer", "implement the landing feel")
        feed.journal.result(ok=True, status="committed", sha="", title="The player lands with weight")
        feed.released("deadbeef")
        h = Harness.build(workspace=self.ws, mcp_enabled=False, read_only=True)
        try:
            self.assertTrue(QualityBar("aaa").assess(Evidence()).breaches,
                            "the transcript talked the quality bar into believing it")
            scope = set(h.agent.allow_only or ())
            self.assertFalse({"git_milestone", "git_push"} & scope)
        finally:
            h.shutdown()


# ------------------------------------------------------- "nothing is running" next door
class NeighbourTests(unittest.TestCase):
    """A cockpit pointed at the wrong directory has one true sentence — "nothing is running" — and it
    is a useless one. The terminal that starts the panel may therefore look wider (a bounded,
    read-only scan of siblings) and name the project that is actually busy. The page may not: it reads
    one directory, so these tests assert both halves — the hint exists, and it never leaks into the
    panel's own facts.
    """

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ws = _project(self.root, name="quiet-project")
        self.busy = _project(self.root, name="busy-project")

    def _beat(self, ws: Path, **over) -> None:
        j = ActivityJournal(ws)
        j.run_opened(mode="factory", seed="a newsroom sim", workspace=ws)
        j.feature(seq=1, feature_id="F-1", title="The player lands with weight", team=["engineer"])
        j.role_started("engineer", "implement the landing feel")
        j.tool_started("godot_cli_validate", {}, heavy=True)
        path = ws / ".gamebuilder" / "live" / "beat.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data.update(over)
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_the_busy_project_next_door_is_named_with_the_command_to_open_it(self):
        from gamebuilder.cli import _cockpit_banner
        self._beat(self.busy)
        banner = _cockpit_banner(self.ws, "http://127.0.0.1:8765/?token=x")
        self.assertIn("busy-project", banner)
        self.assertIn("godot_cli_validate", banner, "the hint named the project but not the work")
        self.assertIn(f"--dir {self.busy}", banner,
                      "it told me something is running without telling me how to look at it")

    def test_the_panel_never_borrows_a_neighbours_facts(self):
        """The hint belongs to the terminal. The page stays jailed: another project's beat may not
        become this project's live band, however useful that would be."""
        self._beat(self.busy)
        live = web.Cockpit(self.ws, runner=lambda argv: 0).live()
        self.assertFalse(live["available"])
        self.assertEqual(live["headline"], "Nothing is running")
        self.assertEqual(live["stream"], [], "the panel reached into the project next door")
        self.assertNotIn("busy-project", json.dumps(live["tail"]))

    def test_a_finished_or_wedged_neighbour_is_not_advertised(self):
        from gamebuilder.cli import _cockpit_banner
        self._beat(self.busy, phase="finished")
        self.assertNotIn("busy-project", _cockpit_banner(self.ws, "u"))
        self._beat(self.busy, pid=4_000_011)                          # a process that is not here
        self.assertNotIn("busy-project", _cockpit_banner(self.ws, "u"))

    def test_a_running_panel_is_not_lectured(self):
        from gamebuilder.cli import _cockpit_banner
        self._beat(self.busy)
        self._beat(self.ws)
        banner = _cockpit_banner(self.ws, "http://127.0.0.1:8765/?token=x")
        self.assertNotIn("busy-project", banner,
                         "a panel watching its own run was told to go and look elsewhere")
        self.assertIn("http://127.0.0.1:8765/?token=x", banner)

    def test_the_scan_writes_nothing_and_boots_nothing(self):
        from gamebuilder.cli import _cockpit_banner
        from gamebuilder.safety.gpu import GATE

        def tree() -> list[tuple[str, int, int]]:
            return [(p.relative_to(self.root).as_posix(), st.st_size, st.st_mtime_ns)
                    for p in sorted(self.root.rglob("*")) for st in [p.stat()]]

        before = tree()
        for _ in range(5):
            _cockpit_banner(self.ws, "u")
        self.assertEqual(tree(), before, "looking for a live run wrote into the projects")
        self.assertEqual(GATE.holder(), "", "a hint took the device seat")

    def test_the_serve_banner_is_the_ones_ready_callback(self):
        """Wiring, not just content: the hint must be on the line the operator actually reads."""
        from gamebuilder import cli
        src = inspect.getsource(cli._serve_cockpit)
        self.assertIn("_cockpit_banner", src)


if __name__ == "__main__":
    unittest.main()
