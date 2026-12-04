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
from gamebuilder.feed import FactoryFeed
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




# ------------------------------------------------------------------ the journal (the writer)

class DevicePassIsMeasuredOrAbsentTests(unittest.TestCase):
    """"Did this call hold the one GPU?" has exactly two honest answers: the gate's, and silence.

    The feed answered it with `name.startswith("godot_cli_")` on both the pre-start row and the
    completion row, so the live run's journal says `godot_cli_status` was a heavy pass — a tool that
    reads files and takes no seat, no engine and no token. A record that guesses is worse than a
    record that says nothing, because the next reader (a human at 04:00, or the stuck ladder) has no
    way to tell the guess from the measurement.
    """

    def setUp(self):
        self._tmp = TemporaryDirectory(prefix="gb-activity-box-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.j = ActivityJournal(self.tmp, clock=lambda: 1000.0)
        self.j.run_opened(mode="factory", seed="s")
        self.j.role_started("qa", "verify")

    def _rows(self):
        path = Path(self.tmp) / ".gamebuilder" / "live" / "events.jsonl"
        return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]

    def test_a_pre_start_row_says_what_is_expected_and_calls_it_that(self):
        self.j.tool_started("godot_cli_validate", {}, expect_device_pass=True)
        row = [r for r in self._rows() if r["kind"] == "tool_start"][-1]
        self.assertTrue(row.get("expect_device_pass"),
                        "the row that earns a timeline entry is a claim about the next few minutes")
        self.assertNotIn("heavy", row, "one name for a claim and another for a fact")

    def test_the_measured_answer_arrives_on_the_completion_row(self):
        self.j.tool_started("godot_cli_status", {}, expect_device_pass=True)
        self.j.tool_finished("godot_cli_status", ok=True, dur_s=0.1, box_pass=False)
        row = [r for r in self._rows() if r["kind"] == "tool"][-1]
        self.assertIs(row["box_pass"], False,
                      "the gate said it never entered the seat; that is the record's answer")

    def test_a_call_nobody_could_measure_leaves_the_field_absent(self):
        self.j.tool_started("fs_read", {}, expect_device_pass=False)
        self.j.tool_finished("fs_read", ok=True, dur_s=0.1, box_pass=None)
        row = [r for r in self._rows() if r["kind"] == "tool"][-1]
        self.assertNotIn("box_pass", row,
                         "absence is unknown: written as False it exonerates, as True it accuses")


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
        from gamebuilder.feed import FactoryFeed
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
        from gamebuilder.feed import FactoryFeed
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
        self.assertLessEqual(len(long["path"]), ARG_MAX_CHARS + 64)
        # the point was never the ellipsis, it was "not stored verbatim, and you can tell"
        self.assertIn("dropped", long["path"], "an unbounded value was stored unaccounted")
        many = brief_args({k: "v" for k in ("path", "target", "scene", "script", "name", "title",
                                           "query", "feature", "id", "kind")})
        self.assertLessEqual(len(many), ARG_MAX_KEYS, "the summary grew without a ceiling")

    def test_a_list_of_names_is_the_call_not_a_payload(self):
        """The journal must be able to say *what was asked*, not merely that something was asked.

        On the 2026-12-04 run the two engine-seat calls of the feature were journalled as

            godot_cli_api            tool_started  args={}
            godot_cli_project_setting tool_started  args={"op": "input_bind"}

        — because `brief_args` dropped every list, and the thing that identified each call was in a
        list: which class the build was asked about, which action was being bound. An operator asking
        "why did that boot cost what it cost?" could not reconstruct the call from the file that
        exists to answer that question (rule 16: facts are stored, sentences are rendered — and a
        fact that never arrives is not rendered at all).
        """
        asked = brief_args({"classes": ["Camera3D", "SceneTree", "Timer", "Node2D", "Label",
                                        "Camera3D", "Sprite2D"], "deep": True})
        self.assertIn("classes", asked, "the identity of the call was dropped: the log says `{}`")
        self.assertIn("Camera3D", asked["classes"])
        self.assertIn("(+1 more)", asked["classes"],
                      "the cut may be bounded but it has to say it was bounded")
        self.assertNotIn("Sprite2D", asked["classes"], "the bound is real")
        self.assertIs(asked["deep"], True)

        bound = brief_args({"op": "input_bind", "action": "move_up", "keys": ["up", "arrowup"]})
        self.assertEqual(bound.get("action"), "move_up")
        self.assertEqual(bound.get("keys"), "up, arrowup",
                         f"which action, bound to which keys? {bound!r}")

    def test_a_list_of_structures_is_still_a_payload_and_stays_out(self):
        """The other direction: the fix may not smuggle the project's data into a log line.

        `godot_cli_spec(invariants=[{…}, {…}])` and `arch_amend(adds=[{…}])` carry documents, not
        names. The rule is "names are identity, structures are payload", and a structure in the list
        means the whole key is a payload.
        """
        deep = brief_args({"invariants": [{"kind": "monotonic", "subject": "score"}],
                          "claims": [{"kind": "input_effect", "node": "Player"}],
                          "cases": [{"title": "x", "then": "y"}],
                          "path": "GodotProject"})
        self.assertEqual(deep, {"path": "GodotProject"},
                         f"a structured payload reached the journal: {deep!r}")
        mixed = brief_args({"classes": ["Camera3D", {"nested": 1}]})
        self.assertEqual(mixed, {}, "one dict in the list and the key is a payload, not a name list")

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
        act = read_journal(self.ws)
        self.assertFalse(act.available,
                         "another project's beat was believed as this project's activity")
        self.assertEqual(act.foreign, str(other), "the refusal must name whose run it actually was")
        self.assertIn(str(other), act.why)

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



# ------------------------------------------------------ "can I test it yet?" (measured or nothing)



def _record(*, green: bool, tests: int = 0, failed: int = 0) -> Record:
    arts = [] if not green else [
        Artefact(kind="log", path=".gamebuilder/godot/logs/t.log", sha256="a" * 64, bytes=420)]
    return Record(id="ev-1", ts=time.time(), tool="godot_cli_test", feature="F-1", role="qa",
                  sha="deadbeefcafe" if green else "", exit_code=0 if green else 1,
                  tests_passed=tests, tests_failed=failed, artefacts=arts)


GREEN = dict(scripts=6, scenes=3, input_actions=4, verify_exit=0.0, tests_passing=12,
             structural_errors=0.0, fps_measured=58)




# ------------------------------------------------------------------------ the panel (the reader)



# --------------------------------------------------------------- the front end as actually shipped





# ------------------------------------------------------- the run's own words, in the browser


# ------------------------------------------------------- "nothing is running" next door


if __name__ == "__main__":
    unittest.main()
