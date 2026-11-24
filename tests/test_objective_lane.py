"""The objective: is "better" a number, and does the instrument refuse to flatter the run?

Two claims live here and both are the sort that are easy to write and hard to keep honest.

**The index measures, or says it does not know.** Every probe is tested in both directions, and the
direction that matters is the absent one: a metric nobody captured must read `unknown`, never `0.0`.
The two that were wrong in the first draft are pinned here — `structural_errors` read 0 (so "the tree
is clean" was believed about a project nobody had ever scanned) and the spine's "the player can play"
rung was measured by the *script count*, so one `main.gd` and no `[input]` section climbed it. Both
are spine gates, which is to say both were a way for a broken game to look finished.

**The ratchet raises a target rather than declaring victory.** When everything currently demanded is
met, the loop has to want something new, and every candidate for "new" has to be measurable. So: the
spine goes first and nothing on the polish ladder outranks an open spine stage; a metric climbs one
tier at a time past a number somebody measured; a rung with nothing left above it returns nothing
instead of inventing a number; an unmeasurable metric is refused with `[target-invalid]` naming it —
the same law `core/art_direction.py` applies to a look target, because a target no probe can settle
is a mood wearing a gate.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.core.objective import (PROBES, RUNGS, SPINE, GameIndex, ObjectiveBook,   # noqa: E402
                                        Pace, Rung, Spine, Stage, Target, measure, scan_dict)


class Rec:
    """A captured evidence record, duck-typed the way `core/evidence.Record` is read here."""

    def __init__(self, *, green=False, sha="", tests_passed=0, tests_failed=0,
                 exit_code=None, metrics=None, id="ev1"):
        self.green, self.sha, self.tests_passed = green, sha, tests_passed
        self.tests_failed, self.exit_code, self.metrics, self.id = tests_failed, exit_code, metrics or {}, id


def planted(root: Path, kind: str, name: str, payload: dict) -> Path:
    p = root / kind / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


class _Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / ".gamebuilder"
        self.root.mkdir(parents=True, exist_ok=True)
        self.t = [1_000.0]
        self.clock = lambda: self.t[0]

    def index(self, **kw):
        return measure(self.root, **kw)

    def closed_spine(self) -> GameIndex:
        """An artefact set that holds every spine stage, so the polish ladder is the only thing left."""
        planted(self.root, "playtest", "main.json", {"frames_sampled": 40, "fps": 45.0,
                                                     "p95_frame_ms": 14.0})
        planted(self.root, "acceptance", "f1.json",
                {"criteria": [{"met": True, "evidence": "tests say the coin is eaten"}]})
        return self.index(records=[Rec(green=True, sha="a" * 40, tests_passed=6, exit_code=0,
                                       metrics={"fps": 45.0, "draw_calls": 210.0})],
                          scan={"available": True, "scenes": 3, "scripts": 9,
                                "input_actions": 4, "errors": []})


class MeasureTests(_Case):
    def test_an_empty_box_measures_nothing_and_invents_no_zeroes(self):
        idx = self.index()
        for metric in ("verify_exit", "structural_errors", "tests_passing", "fps_measured",
                       "frames_reviewed", "playtests", "acceptance_met", "input_actions"):
            self.assertIsNone(idx.value(metric), f"{metric} read as a number nobody measured")
        self.assertIn("verify_exit", idx.unknown)

    def test_structural_errors_is_unknown_without_a_scan_and_zero_with_a_clean_one(self):
        """The pair that makes this an instrument: no scan is not the same fact as a clean scan."""
        self.assertIsNone(self.index().value("structural_errors"))
        self.assertEqual(self.index(scan={"available": True, "errors": []}).value("structural_errors"), 0.0)
        bad = self.index(scan={"available": True, "errors": ["a.tscn:3", "b.gd:1", "c.tres:9"]})
        self.assertEqual(bad.value("structural_errors"), 3.0)

    def test_the_input_rung_needs_a_real_input_map_not_a_script_count(self):
        """A project with one script and no `[input]` section may not claim the player can play."""
        scripts_only = self.index(scan={"available": True, "scripts": 1, "input_actions": 0,
                                        "errors": [], "scenes": 1})
        self.assertEqual(scripts_only.value("input_actions"), 0.0)
        self.assertIs(Spine(scripts_only).stages[2].holds(scripts_only), False)
        mapped = self.index(scan={"available": True, "scripts": 1, "input_actions": 2, "errors": []})
        self.assertTrue(Spine(mapped).stages[2].holds(mapped))

    def test_a_failing_tally_never_reads_as_a_passing_one(self):
        idx = self.index(records=[Rec(tests_passed=0, tests_failed=4, exit_code=1)])
        self.assertIsNone(idx.value("tests_passing"), "zero tests passing is not green")
        self.assertEqual(idx.value("tests_failing"), 4.0)

    def test_the_best_captured_run_is_the_one_quoted(self):
        idx = self.index(records=[Rec(tests_passed=3, exit_code=0), Rec(tests_passed=11, exit_code=0)])
        self.assertEqual(idx.value("tests_passing"), 11.0)

    def test_frame_and_playtest_numbers_come_from_captured_artefacts_only(self):
        self.assertIsNone(self.index().value("frames_reviewed"))
        planted(self.root, "frames", "r1.json", {"frame_sha256": "a" * 8, "blank": False})
        self.assertEqual(self.index().value("frames_reviewed"), 1.0)
        self.assertIsNone(self.index().value("frames_sampled"))
        planted(self.root, "playtest", "p.json", {"frames_sampled": 24, "fps": 51})
        idx = self.index()
        self.assertEqual(idx.value("frames_sampled"), 24.0)
        self.assertEqual(idx.value("fps_measured"), 51.0)

    def test_a_blank_frame_is_a_fact_and_an_unevidenced_claim_is_counted(self):
        planted(self.root, "frames", "r2.json", {"frame_sha256": "b" * 8, "blank": True})
        planted(self.root, "playtest", "feel.json", {"checks": [{"status": "unevidenced"},
                                                                {"status": "pass"}]})
        idx = self.index()
        self.assertEqual(idx.value("frames_blank"), 1.0)
        self.assertEqual(idx.value("unevidenced_claims"), 1.0)

    def test_a_probe_that_explodes_blinds_only_itself(self):
        """One broken needle must not take the panel down: a run that cannot see at all stops trying."""
        from gamebuilder.core import objective as O

        def angry(root, ctx):
            raise RuntimeError("disk on fire")

        PROBES["needle_in_a_haystack"] = (angry, "")
        self.addCleanup(PROBES.pop, "needle_in_a_haystack")
        idx = measure(self.root, scan={"available": True, "scenes": 2, "errors": []})
        self.assertIsNone(idx.value("needle_in_a_haystack"))
        self.assertIn("probe failed", idx.fact("needle_in_a_haystack").note)
        self.assertEqual(idx.value("scenes"), 2.0, "the other needles still work")

    def test_scan_dict_accepts_the_scanner_object_and_the_dict_twin(self):
        class FakeScan:
            has_project = True
            scenes = {"a": 1, "b": 2}
            scripts = {"m": 1}
            assets = []
            input_actions = {"jump": ["space"]}
            problems = []

        d = scan_dict(FakeScan())
        self.assertEqual((d["scenes"], d["scripts"], d["input_actions"]), (2, 1, 1))
        self.assertTrue(d["available"])
        self.assertFalse(scan_dict({})["available"])
        self.assertEqual(scan_dict(None), {})

    def test_every_probe_survives_being_run_on_an_empty_tree(self):
        """A probe that raises on missing data is worse than a missing probe: it silently blinds the run."""
        idx = self.index()
        for metric in PROBES:
            self.assertIsInstance(idx.fact(metric).known, bool, metric)


class SpineTests(_Case):
    def test_the_stages_are_in_dependency_order_not_a_wish_list(self):
        keys = [s.key for s in SPINE]
        self.assertEqual(keys[:3], ["boots", "structural", "input"],
                         "polishing a build that does not boot is the failure this ordering exists to stop")
        self.assertLess(keys.index("goal"), keys.index("stable"))

    def test_the_first_open_stage_is_the_earliest_unheld_one_however_good_the_polish_looks(self):
        idx = self.index(records=[Rec(green=True, sha="f" * 8, tests_passed=20, exit_code=None,
                                      metrics={"fps": 60.0})],
                         scan={"available": True, "scripts": 12, "input_actions": 4, "errors": [],
                               "scenes": 4})
        self.assertEqual(Spine(idx).first_open.key, "boots",
                         "verify_exit was never captured, so the pretty numbers buy nothing")

    def test_unknown_stages_count_as_unheld_because_pessimism_is_the_point(self):
        idx = self.index(scan={"available": True, "errors": [], "scripts": 3,
                               "input_actions": 2, "scenes": 1})
        spine = Spine(idx)
        self.assertLess(spine.score, 1.0)
        self.assertEqual(spine.first_open.key, "boots")

    def test_a_held_ladder_is_recognised_and_scores_full(self):
        spine = Spine(self.closed_spine())
        self.assertTrue(spine.complete, [s.key for s, ok in spine.status() if ok is not True])
        self.assertEqual(spine.score, 1.0)

    def test_a_stage_that_cannot_be_measured_never_counts_as_held(self):
        stage = Stage("who-knows", "it is nice", "vibes", 1, ">=", "judge", "nobody can measure it")
        self.assertIsNone(stage.holds(self.index()), "unknown is neither true nor false")

    def test_render_names_the_metric_and_the_oracle_that_owes_it(self):
        lines = Spine(self.index()).render()
        self.assertIn("boots", lines[0])
        self.assertIn("unmeasured", lines[0])
        self.assertIn("→", lines[0])


class TargetTests(_Case):
    def setUp(self):
        super().setUp()
        self.book = ObjectiveBook(self.root, clock=self.clock)

    def test_an_unmeasurable_target_is_refused_naming_the_metric(self):
        t, why = self.book.add("vibes", ">=", 9)
        self.assertIsNone(t)
        self.assertIn("[target-invalid]", why)
        self.assertIn("vibes", why)
        self.assertIn("structural_errors", why, "the refusal must name what *can* be measured")

    def test_an_uncomparable_operator_is_refused(self):
        _t, why = self.book.add("fps_measured", "~=", 60)
        self.assertIn("[target-invalid]", why)

    def test_verdict_distinguishes_missed_from_never_measured(self):
        t, _ = self.book.add("tests_passing", ">=", 10)
        idx = self.index()
        kind, sentence = t.verdict(idx)
        self.assertEqual(kind, "unmeasured")
        self.assertIn("unmeasured", sentence)
        idx = self.index(records=[Rec(tests_passed=3, exit_code=0)])
        self.assertEqual(t.verdict(idx)[0], "missed")
        idx = self.index(records=[Rec(tests_passed=12, exit_code=0)])
        self.assertEqual(t.verdict(idx)[0], "met")

    def test_an_empty_book_is_not_an_achieved_book(self):
        self.assertFalse(self.book.met(self.closed_spine()),
                         "having demanded nothing is not the same as having met everything")

    def test_targets_roundtrip_through_the_file(self):
        self.book.add("fps_measured", ">=", 60, tier=2, source="ratchet")
        self.book.save()
        fresh = ObjectiveBook(self.root, clock=self.clock)
        self.assertTrue(fresh.load())
        self.assertEqual([t.id for t in fresh.targets.values()], ["t2:fps_measured:>=60"])

    def test_a_torn_book_file_costs_nothing_and_stops_nothing(self):
        (self.root / "objective.json").write_text("{oops", encoding="utf-8")
        self.assertFalse(ObjectiveBook(self.root, clock=self.clock).load())


class RatchetTests(_Case):
    def setUp(self):
        super().setUp()
        self.book = ObjectiveBook(self.root, clock=self.clock)

    def test_while_the_spine_is_open_the_next_target_is_the_spine_s_own(self):
        idx = self.index()
        added, refused = self.book.next_tier(idx)
        self.assertEqual([t.metric for t in added], ["verify_exit"])
        self.assertEqual(added[0].tier, 0, "no polish target may outrank an open spine stage")
        self.assertEqual(added[0].origin, "spine:boots")
        self.assertEqual(refused, [])

    def test_an_unmeasurable_spine_metric_is_refused_rather_than_queued(self):
        original = Spine.stages
        try:
            Spine.stages = (Stage("shine", "it sparkles", "vibes", 3, ">=", "judge", "no probe"),)
            added, refused = self.book.next_tier(GameIndex())
        finally:
            Spine.stages = original
        self.assertEqual(added, [], "an unmeasurable demand is not queued work")
        self.assertIn("[target-invalid]", refused[0])
        self.assertIn("vibes", refused[0])

    def test_a_closed_spine_climbs_the_worst_measured_dimension_first(self):
        idx = self.closed_spine()
        added, _refused = self.book.next_tier(idx)
        self.assertTrue(added, "meeting every target must produce work, not an exit")
        self.assertEqual(added[0].metric, "assets_textured_pbr",
                         f"the loop chases its weakest measured number, got {[t.metric for t in added]}")
        self.assertTrue(all(t.source == "ratchet" for t in added))

    def test_a_metric_climbs_one_tier_at_a_time(self):
        idx = self.closed_spine()
        # tests_passing is 6 and the rungs are (1, 4, 10, 18, 30): the next ask is 10, never 30.
        want = RUNGS["tests_passing"].next_after(6)
        self.assertEqual(want, 10)
        added, _ = self.book.next_tier(idx)
        for t in added:
            rung = RUNGS.get(t.metric)
            if rung and t.op == ">=":
                self.assertIn(t.value, rung.tiers, f"{t.metric} jumped to an unlisted tier")

    def test_a_rung_with_nothing_above_it_offers_nothing(self):
        idx = GameIndex()
        for metric, rung in RUNGS.items():
            self.assertIsNone(rung.next_after(max(rung.tiers)), f"{metric} invented a tier above its ceiling")

    def test_the_art_bible_s_frame_target_outranks_the_default_tier(self):
        idx = self.closed_spine()
        book = ObjectiveBook(self.root, clock=self.clock, frame_target_fps=90)
        added, _ = book.next_tier(idx)
        fps = [t for t in added if t.metric == "fps_measured"]
        self.assertTrue(fps, "fps is the weakest measured dimension and must be on the list")
        self.assertGreaterEqual(fps[0].value, 90.0,
                                "the number the designer chose is the number the loop chases")

    def test_raising_twice_does_not_bill_the_same_target_twice(self):
        idx = self.closed_spine()
        n, _ = self.book.raise_targets(idx, feature="f1")
        again, _ = self.book.raise_targets(idx, feature="f1")
        self.assertEqual(again, 0)
        self.assertEqual(len(self.book.log), n)
        self.assertTrue((self.root / "objective.json").is_file(), "the raised target is on disk")

    def test_a_target_is_serialisable_and_back(self):
        t, _ = self.book.add("structural_errors", "==", 0, source="spine")
        back = Target.from_dict(t.to_dict())
        self.assertEqual((back.metric, back.op, back.value, back.id),
                         (t.metric, t.op, t.value, t.id))


class PaceTests(_Case):
    def test_a_day_of_budget_with_little_left_behind_is_reported_as_behind(self):
        idx = self.index()
        pace = Pace(started=self.t[0] - (23 * 3600.0), now=self.clock, budget_s=24 * 3600.0,
                    estimate=lambda kind: 900.0)
        why = pace.behind(Spine(idx))
        self.assertIn("behind the 24 h plan", why)
        self.assertIn("min", why)

    def test_ample_budget_is_not_commented_on(self):
        pace = Pace(started=self.t[0], now=self.clock, estimate=lambda kind: 30.0)
        self.assertEqual(pace.behind(Spine(self.index())), "")

    def test_an_unmeasured_box_assumes_a_minute_rather_than_nothing(self):
        """A plan built on zero-second estimates is always on schedule — which is not an answer."""
        pace = Pace(started=self.t[0], now=self.clock, budget_s=120.0)
        stages = [s for s in SPINE if s.key in ("boots", "structural")]
        self.assertGreaterEqual(pace.projected_s(stages), 120.0)

    def test_a_finished_spine_is_never_reported_behind(self):
        pace = Pace(started=self.t[0] - 86_000.0, now=self.clock, estimate=lambda kind: 900.0)
        self.assertEqual(pace.behind(Spine(self.closed_spine())), "")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
