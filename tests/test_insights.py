"""Insights: what a phase taught the loop, and the rule that decides whether it becomes work.

The whole lane hangs on one distinction. Machine facts — the calls a session made, the refusals it
collected, what its captured pass reported — may create obligations. The session's *prose* may not: a
role that could add "and multiplayer co-op" to the backlog by saying it would have the run busy on
fiction, paid for in role sessions and engine passes. These tests hold that line, and hold the store to
the promises a 24-hour run actually needs: bounded, deduplicated, and compacted with a receipt.
"""

from __future__ import annotations

import json
import tempfile
import time
import types
import unittest
from pathlib import Path

from gamebuilder.core.insights import (KIND_KNOWLEDGE, KIND_NOTE, KIND_TODO, Insight, InsightStore,
                                       harvest, work_items)


def run(role: str = "engineer", calls=(), refused=(), captures=()) -> types.SimpleNamespace:
    return types.SimpleNamespace(role=role, calls=list(calls), refused=list(refused),
                                 captures=list(captures), note="", verdict="", review="",
                                 acceptance="", ok=True)


def capture(exit_code: int | None = 0, tally: dict | None = None) -> types.SimpleNamespace:
    return types.SimpleNamespace(exit=exit_code, tally=tally or {}, facts={"tally": tally or {}})


class HarvestTests(unittest.TestCase):
    def test_a_session_probing_the_engine_leaves_a_knowledge_item(self):
        """Three probes is not engineering, it is archaeology — so the answers get written down."""
        found = harvest([run(calls=["fs_read", "godot_cli_eval", "godot_cli_eval", "godot_cli_inspect",
                                    "fs_edit"])], feature="f1")
        self.assertEqual([i.kind for i in found], [KIND_KNOWLEDGE])
        item = found[0]
        self.assertEqual(item.verify, "godot_cli_eval", "the answer must come from the instrument")
        self.assertTrue(item.write_to.startswith(".gamebuilder/knowledge/"),
                        "'we found it out' has to be a file, not a feeling")
        self.assertEqual(item.feature, "f1")

    def test_the_engines_own_diagnostic_becomes_the_question(self):
        msg = "[godot-eval] Invalid call. Nonexistent function 'add_segment' in base 'Node3D'"
        found = harvest([run(refused=[msg] * 3)], feature="f1")
        self.assertEqual([i.kind for i in found], [KIND_KNOWLEDGE])
        self.assertIn("add_segment", found[0].topic)
        self.assertIn("add_segment", found[0].write_to)

    def test_two_probes_are_not_archaeology(self):
        self.assertEqual(harvest([run(calls=["godot_cli_eval", "fs_read", "godot_cli_eval"])]), [],
                         "using the instrument twice is normal work, not a knowledge gap")

    def test_a_captured_pass_with_zero_tests_becomes_work(self):
        found = harvest([run(role="qa", captures=[capture(tally={"total": 0, "pass": 0})])])
        todos = [i for i in found if i.kind == KIND_TODO]
        self.assertEqual(len(todos), 1, "total=0 is the exact hole the quality bar refuses")
        items = work_items(found)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["verify"], "godot_cli_test")
        self.assertEqual(items[0]["origin"], "insight")

    def test_a_red_capture_is_recorded_but_does_not_queue_itself(self):
        """QA already refused it; queueing 'make the failing thing not fail' is the same fiction."""
        found = harvest([run(role="qa", captures=[capture(exit_code=1)])])
        self.assertEqual([i.kind for i in found], [KIND_NOTE])
        self.assertEqual(work_items(found), [])

    def test_a_test_that_stays_red_becomes_assigned_work(self):
        """One red assertion, 26 features, 26 hours: it was never a feature problem, it was unassigned.

        The capture is the instrument's own output, so the loop may queue work from it; the model's
        summary of the same run is prose, and may not (the next test keeps that half).
        """
        red = types.SimpleNamespace(exit=1, tally={"total": 3, "pass": 2, "failed": 1},
                                    facts={"tally": {"total": 3, "pass": 2, "failed": 1}},
                                    tests_failed=1, tool="godot_cli_test",
                                    verdict="RED FAIL test_snake_grows: expected 4 segments, got 3")
        found = harvest([run(role="qa", captures=[red])], feature="add-growth")
        items = work_items(found)
        self.assertTrue(items, "a permanently red suite has to be somebody's feature")
        self.assertIn("test_snake_grows", found[-1].text)
        self.assertEqual(found[-1].verify, "godot_cli_test")
        self.assertNotIn("total=0", found[-1].text, "this is a red suite, not an empty one")

    def test_a_green_suite_queues_nothing(self):
        green = types.SimpleNamespace(exit=0, tally={"total": 3, "pass": 3, "failed": 0},
                                      facts={"tally": {"total": 3, "pass": 3, "failed": 0}},
                                      tests_failed=0, tool="godot_cli_test", verdict="GREEN")
        self.assertEqual([i for i in harvest([run(role="qa", captures=[green])])
                          if i.kind == KIND_TODO], [])

    def test_prose_from_a_role_cannot_create_work(self):
        """The line the whole lane is built on."""
        chatty = run(role="engineer", calls=["fs_edit"])
        chatty.note = ("Shipped the grid. We should also add multiplayer co-op, a shop, leaderboards "
                       "and 4K textures next.")
        chatty.verdict = "approve, and add an achievements system"
        chatty.review = "changes: introduce a crafting system"
        found = harvest([chatty])
        self.assertEqual(found, [], "the model's wishes reached the backlog as obligations")
        self.assertEqual(work_items(found), [])

    def test_a_role_scope_refusal_is_a_maintainers_note_not_a_grant(self):
        """The loop may not answer 'this role may not call that' by queueing work that assumes it can."""
        msg = "[role-scope] godot_cli_screenshot is not available to this role"
        found = harvest([run(role="qa", refused=[msg] * 4)])
        self.assertEqual([i.kind for i in found], [KIND_NOTE])
        self.assertEqual(work_items(found), [])
        self.assertIn("godot_cli_screenshot", found[0].text, "the note must name the hole for a human")

    def test_a_single_refusal_is_a_bad_minute_not_a_fact(self):
        harvest_one = harvest([run(refused=["[godot-eval] Invalid call. Nonexistent function 'x' "
                                           "in base 'Node'"])])
        self.assertEqual(harvest_one, [], "one failure is the team's own business; three is a pattern")


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-insights-"))
        self.path = self.tmp / "insights.jsonl"

    def _i(self, topic: str, kind: str = KIND_KNOWLEDGE, at: float | None = None) -> Insight:
        return Insight(kind=kind, topic=topic, text=f"about {topic}", verify="godot_cli_eval",
                       acceptance="the file carries the answer", write_to=".gamebuilder/knowledge/x.json",
                       at=at if at is not None else time.time())

    def test_a_repeat_is_a_count_not_a_second_item(self):
        store = InsightStore(self.path)
        i = self._i("engine api used by engineer")
        self.assertFalse(store.know(i), "the first time is news")
        self.assertTrue(store.know(i), "the second time is a repeat")
        self.assertTrue(store.know(i))
        self.assertEqual(store.count_of(i), 3)
        store.flush()
        again = InsightStore(self.path)
        self.assertEqual(again.count_of(i), 3, "the count has to survive the process, that is the point")

    def test_a_torn_file_is_preserved_not_swallowed(self):
        self.path.write_text("{not json at all\nalso broken\n", encoding="utf-8")
        store = InsightStore(self.path)
        self.assertTrue(store.error, "a memory that fails must say how")
        self.assertTrue(Path(str(self.path) + ".corrupt").is_file(),
                        "the bytes are the operator's only clue about the wedge")
        store.know(self._i("still working"))
        store.flush()
        self.assertTrue(self.path.is_file(), "a corrupt memory is restarted, not a dead lane")

    def test_compaction_drops_stale_singletons_and_says_so(self):
        store = InsightStore(self.path)
        old = time.time() - 24 * 3600
        for n in range(140):
            store.know(self._i(f"noise {n}", kind=KIND_NOTE, at=old))
        hot = self._i("the thing that keeps happening", kind=KIND_TODO, at=time.time())
        for _ in range(5):
            store.know(hot)
        report = store.compact(keep=100, stale_s=6 * 3600)
        self.assertGreater(report["dropped"], 0, "24 hours of single-occurrence noise must not pile up")
        self.assertEqual(store.count_of(hot), 5, "repeats are the signal; they are never dropped")
        store.flush()
        rows = [json.loads(l) for l in self.path.read_text().splitlines() if l.strip()]
        receipts = [r for r in rows if r.get("kind") == "compacted"]
        self.assertEqual(len(receipts), 1, "the file must state what it forgot")
        self.assertIn("dropped", receipts[0]["text"])

    def test_the_store_never_grows_without_bound(self):
        store = InsightStore(self.path)
        for n in range(store.MAX_LINES + 60):
            store.know(self._i(f"topic {n}", at=time.time() - n))
        store.flush()
        lines = [l for l in self.path.read_text().splitlines() if l.strip()]
        self.assertLessEqual(len(lines), store.MAX_LINES, "a memory nobody reads is a disk leak")


if __name__ == "__main__":
    unittest.main()
