"""The session door: continue the run in this directory, and never start a second one.

`autodiscovery` means two different acts — *start a game* and *keep the one being built here* — and
each wrong answer costs something real: a second concurrent run breaks `max_concurrent_sessions == 1`
and puts two loops on one GPU seat, while a silent restart throws away a plan somebody typed.

So these tests are mostly about refusing. Liveness is checked against `/proc`, not against what the
record claims, because a record that is trusted after its process died is exactly how a directory
stays "busy" forever — and how a stale claim gets a second build instead of a resume.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gamebuilder.autodiscovery import plan_session                  # noqa: E402
from gamebuilder.core.runs import RunStore                          # noqa: E402


def _ws() -> Path:
    return Path(tempfile.mkdtemp(prefix="gb-run-")).resolve()


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        self.ws = _ws()
        self.store = RunStore(self.ws)

    def test_an_empty_directory_starts_only_when_told_what_to_build(self):
        d = plan_session(self.store, "")
        self.assertEqual((d.action, d.code), ("refuse", 2))
        self.assertIn("say what to build", d.hint)

    def test_a_finished_session_is_continued_from_its_own_brief(self):
        self.store.begin("a newsroom sim", model="m")
        self.store.close("finished", done=2, failed=1)
        d = plan_session(self.store, "")
        self.assertEqual(d.action, "continue")
        self.assertEqual(d.description, "a newsroom sim",
                         "continuing must keep the brief the plan was made from")

    def test_a_closed_record_counts_attempts_as_well_as_verdicts(self):
        """`done 0 failed 0` describes a run that shipped nothing *and* a run that attempted two
        features and proved nothing about either — the second is the one that cost an hour.
        `Workspace/snake_03122026` closed exactly that way after losing both features."""
        self.store.begin("a neon snake", model="m")
        self.store.close("finished", done=0, failed=1, attempted=2)
        rec = self.store.load()
        self.assertEqual((rec.done, rec.failed, rec.attempted), (0, 1, 2))

    def test_typing_a_different_idea_at_a_existing_session_is_refused_not_dropped(self):
        """The dangerous one: the human typed a sentence, and the worst answer is to ignore it."""
        self.store.begin("a newsroom sim", model="m")
        self.store.close("finished")
        d = plan_session(self.store, "a roguelike about bees")
        self.assertEqual((d.action, d.code), ("refuse", 2))
        self.assertIn("--new", d.hint, "the refusal must name the door that would work")

    def test_new_is_the_only_way_to_start_fresh_and_it_needs_a_description(self):
        self.store.begin("a newsroom sim", model="m")
        self.store.close("finished")
        self.assertEqual(plan_session(self.store, "", new=True).action, "refuse")
        d = plan_session(self.store, "a roguelike about bees", new=True)
        self.assertEqual(d.action, "archive-and-start")

    def test_resume_of_a_directory_that_never_ran_says_so(self):
        d = plan_session(RunStore(_ws()), "", resume_flag=True)
        self.assertEqual((d.action, d.code), ("refuse", 2))
        self.assertIn("no session to continue", d.reason)


class LivenessTests(unittest.TestCase):
    def setUp(self):
        self.ws = _ws()
        self.store = RunStore(self.ws)

    def test_a_live_process_owns_the_directory_even_against_new(self):
        self.store.begin("a neon snake", model="m")                  # pid = this process: alive
        self.assertEqual(self.store.state(), "running")
        for kwargs in ({}, {"new": True}, {"resume_flag": True}):
            d = plan_session(self.store, "anything at all", **kwargs)
            self.assertEqual(d.action, "refuse", f"--{list(kwargs) or 'plain'} must not start a "
                                                 f"second run beside a live one")
        self.assertEqual(d.code, 1)
        self.assertIn("already building", d.reason)
        self.assertIn(str(os.getpid()), d.reason, "name the process that owns it")

    def test_a_dead_process_is_stale_and_is_never_reported_as_running(self):
        rec = self.store.begin("a neon snake", model="m")
        rec.pid = 999_999                                            # a pid that cannot exist
        self.store._save(rec)
        self.assertEqual(self.store.state(), "stale")
        d = plan_session(self.store, "")
        self.assertEqual(d.action, "continue",
                         "a run whose process is gone is resumed, never restarted from scratch")
        self.assertIn("process", self.store.summary().get("warning", "").lower())

    def test_closing_a_record_clears_the_pid_so_the_directory_frees_itself(self):
        self.store.begin("a neon snake", model="m")
        self.store.close("stopped", reason="operator stopped")
        rec = self.store.load()
        self.assertEqual(rec.pid, 0)
        self.assertEqual(self.store.state(), "stopped")

    def test_heartbeat_moves_the_beat_but_may_not_revive_a_closed_run(self):
        self.store.begin("a neon snake", model="m")
        self.store.close("finished")
        self.store.heartbeat(done=7)
        self.assertEqual(self.store.state(), "finished",
                         "a counter update must not put a dead run back to running")
        self.assertEqual(self.store.load().done, 7)

    def test_an_unreadable_beat_falls_back_to_age_not_to_trust(self):
        """Where /proc cannot answer, an old claim is stale. 'Unbounded trust' would lock a box."""
        store = RunStore(self.ws, stale_s=1.0, clock=lambda: 5_000.0)
        store.begin("a neon snake", model="m")
        rec = store.load()
        rec.pid = -1                                                 # unusable pid: no /proc answer
        rec.updated = 1.0
        store._save(rec)
        self.assertEqual(store.state(), "stale")


class RecordHygieneTests(unittest.TestCase):
    def setUp(self):
        self.ws = _ws()
        self.store = RunStore(self.ws)

    def test_a_torn_record_is_kept_as_corrupt_rather_than_overwritten(self):
        """The last thing the run claimed is evidence. Same rule the lessons store follows."""
        self.store.path.parent.mkdir(parents=True, exist_ok=True)
        self.store.path.write_text('{"id": "old", "description": "half written', encoding="utf-8")
        self.assertIsNone(self.store.load())
        kept = self.store.path.with_suffix(".json.corrupt")
        self.assertTrue(kept.is_file(), "the torn record vanished — that was the run's own claim")
        self.assertIn("half written", kept.read_text(encoding="utf-8"))

    def test_new_archives_the_previous_session_and_bounds_the_archive(self):
        for i in range(5):
            self.store.begin(f"game number {i}", model="m")
            self.store.close("finished")
            self.store.archive()
            self.store.path.unlink()
        archived = self.store.archived()
        self.assertLessEqual(len(archived), 12)
        self.assertTrue(archived, "nothing was archived")
        self.assertEqual(archived[0]["description"], "game number 4", "newest first")

    def test_the_record_is_replaced_atomically(self):
        """A reader (the bare-`gamebuilder` door) must never see half a JSON object."""
        self.store.begin("a neon snake", model="m")
        for i in range(50):
            self.store.heartbeat(done=i)
            json.loads(self.store.path.read_text(encoding="utf-8"))      # would raise on a torn read
        self.assertEqual(self.store.load().done, 49)
        self.assertEqual(list((self.ws / ".gamebuilder").glob("*.tmp")), [],
                         "a leftover .tmp means the rename never happened")

    def test_a_missing_directory_is_reported_as_absent_not_as_zero(self):
        store = RunStore(_ws())
        info = store.summary()
        self.assertEqual(info["state"], "absent")
        self.assertIsNone(info["record"])
        self.assertIn("run.json", info["reason"], "say which file it looked for")


class ResumeAccountingTests(unittest.TestCase):
    def test_resuming_keeps_the_identity_and_counts_itself(self):
        ws = _ws()
        store = RunStore(ws)
        first = store.begin("a newsroom sim", model="m")
        store.close("stopped")
        again = store.resume()
        self.assertEqual(again.id, first.id, "a resume is the same session, not a new one")
        self.assertEqual(again.description, "a newsroom sim")
        self.assertEqual(again.pid, os.getpid())
        self.assertEqual(again.history.get("resumes"), 1)
        self.assertEqual(store.state(), "running")


if __name__ == "__main__":                                              # pragma: no cover
    unittest.main(verbosity=2)
