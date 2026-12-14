"""The escape ladder: a stuck unattended run changes the question, it does not go home.

These tests are written against the two ways this idea can fail:

* **it quits anyway** — a rung that answers `stop`, or an exception on a signal shape nobody
  predicted, is the bug that cost 88 minutes of one GPU and shipped nothing;
* **it fakes creativity** — a ladder that invents a repair job for a blocker nobody measured, or that
  stays "creative" after the project started shipping, is a loop that looks busy while it burns the
  box. So absence of a blocker must skip the repair rung, and one success must reset the ladder.

The signals are the real strings from `Workspace/snake`'s failed run (the missing main scene that
vetoed every feature, the empty test lane that made certification impossible), not a vocabulary
invented for the test.
"""

from __future__ import annotations

import itertools
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.core.stuck import (BREAKOUT, DECOMPOSE, LADDER, REPAIR, REST, RETRY, ROTATE,  # noqa: E402
                                    Move, StuckCabinet, StuckSignal, parse_blockers, repair_plan)

# Verbatim from the 2026-11-28 snake run's feed, three features deep.
MISSING_MAIN = ("structural gate: project.godot: [error] missing-main-scene: "
                "application/run/main_scene = res://scenes/main.tscn does not exist")
NO_TESTS = "unverified QA produced no machine-captured verdict | [godot-tests] FAIL exit=3 tests: total=0"
REVIEWER = "reviewer requested changes; snake_grid.gd lacks a grow() method"


def sig(**kw) -> StuckSignal:
    base = dict(feature_id="implement-grid-food-spawning", title="Implement Grid Food Spawning",
                error=MISSING_MAIN, failures=3, queue_open=13, wall_s=5277.0)
    base.update(kw)
    s = StuckSignal(**base)
    if not s.blockers:
        s.blockers = parse_blockers(s.error)
    return s


class NoPolicyStopTests(unittest.TestCase):
    """`decide()` has no stop. It is not a policy this code honours optionally."""

    def test_every_signal_shape_returns_a_ladder_move(self):
        shapes = []
        for err, fails, queue, host, same in itertools.product(
                [MISSING_MAIN, NO_TESTS, REVIEWER, "", "boom"], [0, 1, 3, 9], [0, 1, 14], ["", "MemAvailable 8.1 GiB"], [False, True]):
            shapes.append(sig(error=err, failures=fails, queue_open=queue, host=host, same_failure=same))
        cab = StuckCabinet(reporter=lambda s: None)
        for i, s in enumerate(shapes):
            mv = cab.decide(s)
            self.assertIsInstance(mv, Move)
            self.assertIn(mv.name, LADDER, f"rung {mv.name!r} is not on the ladder")
            self.assertNotIn("stop", mv.name, "the ladder may not answer 'stop'")
            self.assertTrue(mv.why.strip(), f"move {i} changed tack without saying why")

    def test_a_host_refusal_sleeps_and_stays_alive(self):
        """The old loop stopped after 3 host-gate waits. A memory dip on a box shared with the
        inference server is weather, not a human decision to end the run."""
        cab = StuckCabinet(reporter=lambda s: None, rest_s=30.0, rest_cap_s=120.0)
        mv = cab.decide(sig(error="", blockers=[], host="MemAvailable 8.1 GiB available, floor is 9.0"))
        self.assertEqual(mv.name, REST)
        self.assertGreater(mv.sleep_s, 0.0, "a rest that sleeps 0s is a hot spin, not a wait")
        self.assertLessEqual(mv.sleep_s, 120.0, "and a wait is still bounded")

    def test_a_feature_whose_ladder_is_exhausted_is_parked_not_fatal(self):
        cab = StuckCabinet(reporter=lambda s: None, rest_s=10.0, rest_cap_s=40.0)
        names = [cab.decide(sig()).name for _ in range(10)]
        self.assertIn(REST, names, f"the ladder ran out without a bounded wait: {names}")
        self.assertNotIn("stop", names)


class RepairRungTests(unittest.TestCase):
    """The bug that stopped the run was a named fact nobody was assigned to act on."""

    def test_the_missing_main_scene_becomes_a_feature_that_closes_it(self):
        cab = StuckCabinet(reporter=lambda s: None)
        mv = cab.decide(sig())
        self.assertEqual(mv.name, REPAIR, f"expected the blocker to become work, got {mv.name}")
        self.assertTrue(mv.new_features, "a repair move with no feature on the queue is a shrug")
        f = mv.new_features[0]
        self.assertIn("main scene", f["title"].lower())
        self.assertIn("godot_cli_smoke", f["verify"],
                      "the repair must be checkable by the instrument that boots the game")
        self.assertIn("main_scene", f["detail"] + f["acceptance"],
                      "the repair brief carries the machine's diagnosis, not 'fix the project'")
        self.assertEqual(f["priority"], "0", "the cheapest way out of a stuck run goes first")
        self.assertEqual(f["origin"], "stuck", "the ledger can tell loop-authored work from planned work")

    def test_an_empty_test_lane_is_a_repair_job_not_a_mystery(self):
        """`total=0` is a breach and not a pass (AGENTS rule 5), and it is also fixable work."""
        mv = StuckCabinet(reporter=lambda s: None).decide(sig(error=NO_TESTS))
        self.assertEqual(mv.name, REPAIR)
        self.assertIn("godot_cli_test", mv.new_features[0]["verify"])

    def test_no_blocker_no_invented_busywork(self):
        """Absence is unknown, not a plan: the repair rung is skipped rather than guessing at a cause."""
        cab = StuckCabinet(reporter=lambda s: None)
        mv = cab.decide(sig(error=REVIEWER))
        self.assertNotEqual(mv.name, REPAIR, "the loop invented a blocker nobody measured")
        self.assertEqual(mv.name, DECOMPOSE, f"a reviewer's objection should shrink the work, got {mv.name}")

    def test_repair_is_bounded_per_blocker_then_the_ladder_moves_on(self):
        cab = StuckCabinet(reporter=lambda s: None, caps={REPAIR: 2})
        names = [cab.decide(sig()).name for _ in range(6)]
        self.assertLessEqual(names.count(REPAIR), 2, f"the same repair retried forever: {names}")
        self.assertGreater(len(set(names)), 1, "and the ladder never advanced")

    def test_parse_blockers_reads_the_scanner_its_own_vocabulary(self):
        self.assertIn("missing-main-scene", parse_blockers(MISSING_MAIN))
        self.assertEqual(parse_blockers(""), [])
        self.assertEqual(parse_blockers("reviewer asked for a nicer jump arc"), [])

    def test_a_test_that_will_not_go_green_gets_somebody_assigned(self):
        """`failed=1` in a captured tally is a machine fact and staffs work; `failed=0` must not."""
        self.assertIn("failing-test", parse_blockers(
            "[godot-tests] FAIL exit=1 tests: total=3 passed=2 failed=1 RED FAIL test_snake_grows"))
        self.assertIn("failing-test", parse_blockers("1 failing test(s) captured"))
        self.assertNotIn("failing-test", parse_blockers("tests: total=3 passed=3 failed=0 GREEN"),
                         "staffing a repair job for a green suite is work invented to look busy")
        self.assertNotIn("failing-test", parse_blockers("0 failing test(s) captured"),
                         "the phrase alone is not a fact; the number in it is")
        plan = repair_plan(["failing-test"], feature="add-growth")
        self.assertTrue(plan[0]["verify"].startswith("godot_cli_test"), plan[0])

    def test_repair_plan_dedupes_the_same_fact(self):
        plan = repair_plan(["missing-main-scene", "missing-main-scene", "no-project"])
        self.assertEqual(len(plan), 2)

    def test_a_repair_never_names_another_generated_repair(self):
        """The ladder hands the repair planner the failed feature's *id* (`feature=fid`), and a
        generated repair's id is the slug of its own "Fix: …" title. When the guard only refused
        the "Fix:"/"Fix " title forms, that slug slipped through and the next repair titled itself
        `Fix: no captured verdict (blocking fix-no-captured-verdict-blocking-p)` — the exact
        nesting this guard exists to prevent, one generation deeper than the 2026-12-06 run it was
        written for (snake_14122026_A: three `Fix: no captured verdict` features, each naming the
        previous one's id)."""
        plan = repair_plan(["produced no machine-captured verdict"],
                           title="Fix: no captured verdict (blocking Player snake head movement)",
                           feature="fix-no-captured-verdict-blocking-p")
        self.assertEqual(plan[0]["title"], "Fix: no captured verdict",
                         "a repair titled itself after another generated repair's id-slug")
        # The other direction: a real feature is still named, so the guard is not just "never name".
        plan2 = repair_plan(["missing-main-scene"], feature="Player snake head movement")
        self.assertIn("(blocking Player snake head movement)", plan2[0]["title"], plan2[0]["title"])


class RotationTests(unittest.TestCase):
    def test_a_stuck_feature_is_never_the_very_next_thing(self):
        """Rotating is not retrying. If the loop parks a feature and immediately runs it again, the
        rung is a retry wearing a costume and the GPU pays for the same session twice."""
        cab = StuckCabinet(reporter=lambda s: None,
                           caps={RETRY: 0, REPAIR: 0, DECOMPOSE: 0, BREAKOUT: 0})
        s = sig(error=REVIEWER)
        self.assertEqual(cab.decide(s).name, ROTATE)
        self.assertEqual(cab.decide(s).name, REST,
                         "rotate twice on one feature is a retry in costume")

    def test_rotation_is_refused_when_the_queue_is_empty(self):
        """Rotating to nothing is how a loop pretends to have options."""
        cab = StuckCabinet(reporter=lambda s: None, caps={RETRY: 0, REPAIR: 0, DECOMPOSE: 0, BREAKOUT: 0})
        mv = cab.decide(sig(queue_open=0, error=REVIEWER))
        self.assertEqual(mv.name, REST)


class ProgressionTests(unittest.TestCase):
    def test_the_same_failure_twelve_times_walks_the_ladder(self):
        """The old loop asked the same question three times and quit; this one must keep moving."""
        cab = StuckCabinet(reporter=lambda s: None, rest_s=5.0, rest_cap_s=20.0)
        names = [cab.decide(sig(error=REVIEWER)).name for _ in range(12)]
        self.assertGreaterEqual(len(set(names)), 3, f"it never changed tack: {names}")
        self.assertIn(BREAKOUT, names)
        self.assertNotIn("stop", names)

    def test_each_rung_is_tried_a_bounded_number_of_times(self):
        cab = StuckCabinet(reporter=lambda s: None, caps={RETRY: 1, REPAIR: 2, DECOMPOSE: 2, BREAKOUT: 2})
        for _ in range(20):
            cab.decide(sig())
        for (fid, move), n in cab._tries.items():
            cap = int(cab.caps.get(move, 0))
            if cap > 0:
                self.assertLessEqual(n, cap, f"{move} ran {n}× on {fid} past its cap of {cap}")

    def test_one_success_brings_the_ladder_down(self):
        """Otherwise a healthy project gets 'creative' sessions it never asked for."""
        cab = StuckCabinet(reporter=lambda s: None)
        cab.decide(sig())
        self.assertGreater(cab.state()["level"], 0)
        cab.note_progress()
        self.assertEqual(cab.state()["level"], 0)
        self.assertEqual(cab.decide(sig(failures=0)).name, RETRY)

    def test_the_loop_reports_every_change_of_tack(self):
        lines: list[str] = []
        cab = StuckCabinet(reporter=lines.append)
        cab.decide(sig())
        self.assertTrue([l for l in lines if "stuck" in l],
                        "a run that silently rewrites its own plan is indistinguishable from a stuck one")

    def test_state_is_records_not_prose(self):
        cab = StuckCabinet(reporter=lambda s: None)
        cab.decide(sig())
        st = cab.state()
        self.assertIsInstance(st["tries"], dict)
        self.assertEqual(st["decisions"], 1)


class BreakoutTests(unittest.TestCase):
    def test_the_breakout_brief_names_the_failure_and_forbids_its_shape(self):
        cab = StuckCabinet(reporter=lambda s: None,
                           caps={RETRY: 0, REPAIR: 0, DECOMPOSE: 0, ROTATE: 0})
        mv = cab.decide(sig(error=REVIEWER))
        self.assertEqual(mv.name, BREAKOUT)
        self.assertIn("snake_grid.gd", mv.hint, "the session is handed the diagnosis, not a mood")
        self.assertIn("materially different", mv.hint)

    def test_the_breakout_hint_names_no_tool_a_role_may_not_hold(self):
        """A tool name in front of a model is an option in front of a model (AGENTS rule 2), and the
        ladder grants nothing — the commit lane stays the supervisor's."""
        cab = StuckCabinet(reporter=lambda s: None,
                           caps={RETRY: 0, REPAIR: 0, DECOMPOSE: 0, ROTATE: 0})
        mv = cab.decide(sig(error=REVIEWER))
        for banned in ("git_commit", "git_milestone", "git_push", "allow_only"):
            self.assertNotIn(banned, mv.hint, f"{banned} must not appear in injected guidance")

    def test_no_diagnosis_is_said_as_no_diagnosis(self):
        cab = StuckCabinet(reporter=lambda s: None,
                           caps={RETRY: 0, REPAIR: 0, DECOMPOSE: 0, ROTATE: 0})
        mv = cab.decide(sig(error="", blockers=[]))
        self.assertIn("no diagnosis recorded", mv.hint, "an unknown cause must read as unknown")


class DecomposeInstrumentTests(unittest.TestCase):
    """The decomposer's proposals go through the same instrument check as every other door.

    On `snake_13122026_A` the model-driven split queued "Commit restart_test evidence to repo"
    with `verify: git log --oneline -1` and siblings naming no shipped tool — work no role can do
    (the commit is the factory's act) and no machine can decide — and the ladder spent attempts on
    it until the feature burned out. A proposal that cannot be verified is not a smaller piece of
    work; it is the same wish in a smaller box.
    """

    def _cab(self, proposals):
        return StuckCabinet(reporter=lambda s: None,
                            decomposer=lambda sig: list(proposals))

    def test_a_proposal_naming_no_instrument_is_dropped_and_the_rest_survive(self):
        cab = self._cab([
            {"title": "Commit restart_test evidence to repo", "verify": "git log --oneline -1"},
            {"title": "Run the restart test", "verify": "godot_cli_test"},
        ])
        out = cab._split(sig())
        titles = [o["title"] for o in out]
        self.assertIn("Run the restart test", titles)
        self.assertNotIn("Commit restart_test evidence to repo", titles,
                         "a verify no role's toolkit can run is not a piece of work")

    def test_an_all_wish_split_falls_back_to_the_deterministic_pieces(self):
        """The fallback names shipped instruments by construction — the split must still change
        the question, it just may not invent one nobody can decide."""
        cab = self._cab([{"title": "Think harder about it", "verify": ""},
                         {"title": "Ask the operator", "verify": "git log"}])
        out = cab._split(sig())
        self.assertTrue(out, "the ladder must still change tack")
        for o in out:
            head = str(o.get("verify", "")).split()[0]
            self.assertIn(head, ("godot_cli_lint", "godot_cli_validate", "godot_cli_test"),
                          "every deterministic piece names a shipped door")

    def test_a_raw_engine_command_is_carried_onto_the_audited_door(self):
        cab = self._cab([{"title": "Validate the scene", "verify": "godot --path . --quit"}])
        out = cab._split(sig())
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["verify"], "godot_cli_validate",
                         "the registry pass is the audited door; the raw command is carried, not refused")


if __name__ == "__main__":
    unittest.main(verbosity=2)
