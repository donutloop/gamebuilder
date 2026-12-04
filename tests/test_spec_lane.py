"""The invariant lane: rules as data, falsified by playing the game, kept as work items.

Each test here exists because the behaviour it asserts is the one that silently rots:

* refusals — an unmeasurable rule must come back naming the field, or the loop enforces a mood;
* **`unevidenced` is not a pass** — the honesty property of the whole lane;
* repros — a falsification that does not reproduce is an anecdote, and the shrinking must be bounded;
* the ledger — a counterexample settles only when a later *capture* stops reporting it, never because
  somebody said it was fixed;
* the gates — a falsified rule refuses the commit at every bar, an unmeasured one at `aaa`, and
  nothing here may manufacture a pass.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.core import invariants as I                                   # noqa: E402
from gamebuilder.core import production as pr                                    # noqa: E402
from gamebuilder.core.counterexamples import CounterexampleStore                 # noqa: E402
from gamebuilder.core.counterexamples import harvest                             # noqa: E402
from gamebuilder.core.quality import Evidence, QualityBar                        # noqa: E402


def rule(kind, text="a rule for the tests", **args):
    return I.validate({"kind": kind, "text": text, "args": args})


# ------------------------------------------------------------------ the vocabulary --
class VocabularyTests(unittest.TestCase):
    """Every kind must have an evaluator, and every unmeasurable claim must be refused."""

    def test_every_kind_names_an_instrument_and_has_an_evaluator(self):
        # A kind in the table with no branch in `evaluate` is a capability invented by config: the
        # plan would carry it, the brief would advertise it, and nothing would ever check it.
        src = (ROOT / "gamebuilder" / "core" / "invariants.py").read_text(encoding="utf-8")
        for kind, (lane, req, opt, instrument) in I.VOCAB.items():
            self.assertTrue(instrument, f"{kind} names no instrument")
            self.assertIn(f'kind == "{kind}"', src,
                          f"{kind} is in the vocabulary but nothing evaluates it")
            self.assertTrue(lane in ("playtest", "offline"), f"{kind} has a bogus lane")

    def test_an_unmeasurable_rule_is_refused_naming_the_kind(self):
        with self.assertRaises(I.InvariantError) as ctx:
            I.validate({"kind": "fair", "text": "the game feels fair"})
        self.assertEqual(ctx.exception.kind, "invariant-invalid")
        self.assertIn("no instrument", str(ctx.exception))
        for k in I.VOCAB:
            self.assertIn(k, str(ctx.exception), "a refusal must list what *is* checkable")

    def test_a_missing_subject_is_refused_naming_the_field(self):
        # Every required field, then exactly one removed: `validate` checks in order, so a test that
        # omits two of them only ever proves the first check works.
        full = {"monotonic": {"subject": "score"},
                "conservation": {"lhs": "score", "rhs": "segments"},
                "forbidden_value": {"subject": "cell", "forbidden": ["wall"]},
                "distinct_members": {"subject": "cells"},
                "guarded_transition": {"subject": "phase", "from_state": "alive",
                                 "to_state": "dead", "guard": "hit"},
                "event_after_input": {"event": "ate", "actions": ["move_up"]},
                "reachable": {"event": "died", "within_frames": 60},
                "input_mapped": {"actions": ["jump"]},
                "nodes_exist": {"nodes": ["Arena"]}}
        for kind, field in (("monotonic", "subject"), ("conservation", "lhs"),
                            ("forbidden_value", "forbidden"), ("distinct_members", "subject"),
                            ("guarded_transition", "guard"), ("event_after_input", "event"),
                            ("reachable", "event"), ("input_mapped", "actions"),
                            ("nodes_exist", "nodes")):
            args = dict(full[kind])
            del args[field]
            with self.assertRaises(I.InvariantError) as ctx:
                I.validate({"kind": kind, "text": "x", "args": args})
            self.assertIn(f"`{field}` is required", str(ctx.exception),
                          f"{kind} refused without naming `{field}`")

    def test_a_rule_that_cannot_fail_is_refused_rather_than_credited(self):
        # These pass by construction. Accepting them is worse than having no rule: it puts a green
        # claim in the scorecard that no build could ever contradict.
        cases = [
            {"kind": "conservation", "text": "x", "args": {"lhs": "score", "rhs": "score"}},
            {"kind": "forbidden_value", "text": "x", "args": {"subject": "cell", "forbidden": []}},
            {"kind": "reachable", "text": "x", "args": {"event": "win", "within_frames": 0}},
            {"kind": "monotonic", "text": "x", "args": {"subject": "score"}},   # no text at all
        ]
        cases[-1] = {"kind": "monotonic", "args": {"subject": "score"}}
        for raw in cases:
            with self.assertRaises(I.InvariantError, msg=str(raw)):
                I.validate(raw)

    def test_a_rule_without_prose_is_refused_because_the_team_must_implement_it(self):
        with self.assertRaises(I.InvariantError) as ctx:
            I.validate({"kind": "monotonic", "args": {"subject": "score"}})
        self.assertIn("`text` is required", str(ctx.exception))

    def test_the_schemas_flat_shape_and_the_nested_shape_both_arrive(self):
        # The strict json_schema cannot express "fields depend on kind", so the model answers flat and
        # files/hand-authored rules answer with `args`. Both are the same rule.
        flat = I.validate({"kind": "monotonic", "text": "score never falls", "subject": "score",
                           "forbidden": "", "actions": "", "min": ""})
        nested = I.validate({"kind": "monotonic", "text": "score never falls",
                             "args": {"subject": "score"}})
        self.assertEqual(flat.fingerprint(), nested.fingerprint())

    def test_a_duplicate_rule_is_reported_not_stored_twice(self):
        invs, problems = I.validate_all([
            {"kind": "monotonic", "text": "a", "args": {"subject": "score"}},
            {"kind": "monotonic", "text": "b", "args": {"subject": "score"}}])
        self.assertEqual(len(invs), 1)
        self.assertTrue(any("invariant-duplicate" in p for p in problems))


# ------------------------------------------------------------------------ judgement --
class EvaluateTests(unittest.TestCase):
    def test_a_counter_that_falls_is_falsified_with_the_sample_named(self):
        v = I.evaluate([rule("monotonic", "score never falls", subject="score")],
                       {"values": {"score": [0, 1, 2, 1]}}, frames_seen=4)[0]
        self.assertEqual(v.state, I.FAIL)
        self.assertIn("2.0 → 1.0", v.evidence)
        self.assertEqual(v.counterexample["actual"], 1.0)

    def test_an_unreported_fact_is_unevidenced_and_never_passes(self):
        # THE property of this lane. Nothing contradicted the rule, and that must not be a tick.
        invs = [rule("monotonic", "score never falls", subject="score"),
                rule("distinct_members", "no self-overlap", subject="cells")]
        out = I.evaluate(invs, {"values": {}}, frames_seen=180)
        self.assertEqual([v.state for v in out], [I.UNEVIDENCED, I.UNEVIDENCED])
        for v in out:
            self.assertIn("GBSpec", v.hint)
        s = I.summarise(out)
        self.assertEqual(s["passed"], 0)
        self.assertFalse(s["green"])

    def test_the_sampler_overrules_a_report_that_says_the_counter_never_fell(self):
        """A rule is judged on what the node did, not on what the game said it did.

        The reported series is monotone (`0,1,2`) — the transcript the author wrote — while the
        harness's own reading of the same name falls (`0,1,2,1`). Passing on the report is the exact
        theatre this lane existed to close: the falsification must come from the instrument, and the
        evidence has to say which witness convicted the game.
        """
        v = I.evaluate([rule("monotonic", "score never falls", subject="score")],
                       {"values": {"score": [0, 1, 2]},
                        "observed": {"Arena/Score.score": [0, 1, 2, 1]}}, frames_seen=4)[0]
        self.assertEqual(v.state, I.FAIL, v.evidence)
        self.assertIn("2.0 → 1.0", v.evidence)
        self.assertIn("measured by the harness", v.evidence)
        self.assertEqual(v.via, "engine")

    def test_a_rule_the_sampler_could_not_read_is_a_statement_and_says_which(self):
        """`via` is the verdict's provenance, and it is rendered into the evidence line.

        Two witnesses, two sentences: a node-read pass must not read like a reported one, because at
        the `aaa` bar only the first is evidence (`rules-observed`). The list-valued half of the test
        is the honest remainder — the sampler stores scalars, so `distinct_members` keeps an empty
        `via`: **unknown**, which the bar neither credits as measured nor accuses of being a
        confession (an old capture must not be breached for a feature that never had the instrument).
        """
        node_read = I.evaluate([rule("monotonic", "score never falls", subject="score")],
                               {"values": {},                    # no transcript at all: the node is the only witness
                                "observed": {"Arena/Score.score": [0, 1, 2]}}, frames_seen=3)[0]
        reported = I.evaluate([rule("monotonic", "score never falls", subject="score")],
                              {"values": {"score": [0, 1, 2]}}, frames_seen=3)[0]
        self.assertEqual((node_read.via, reported.via), ("engine", "game"))
        self.assertIn("measured by the harness", node_read.evidence)
        self.assertIn("Arena/Score.score", node_read.evidence)
        self.assertIn("reported by the game only", reported.evidence)
        listed = I.evaluate([rule("distinct_members", "no self-overlap", subject="cells")],
                            {"lists": {"cells": [["0,0"], ["1,0"]]},
                             "observed": {"Arena/Score.score": [0, 1]}}, frames_seen=2)[0]
        self.assertEqual(listed.state, I.PASS)
        self.assertEqual(listed.via, "", "a list fact is outside the sampler's reach — unknown, not judged")
        self.assertEqual(I.summarise([node_read, reported, listed])["passed_engine"], 1)

    def test_a_report_the_node_contradicts_refuses_the_rule_rather_than_choosing(self):
        """Two instruments, two answers: the rule is unverifiable, and the game is not on trial.

        Not a falsification (the node might be the liar), not a pass (the report might be). The verdict
        is `unevidenced` — never a tick — naming both readings and the fix: make the reported value the
        field the node holds. This is the spec lane's copy of the counterfactual lane's
        `inconclusive`, and it is the same judge's rule, reached through one shared matcher.
        """
        v = I.evaluate([rule("monotonic", "score never falls", subject="score")],
                       {"values": {"score": [0, 500, 500]},
                        "observed": {"Arena/Score.score": [0, 1, 2]}}, frames_seen=3)[0]
        self.assertEqual(v.state, I.UNEVIDENCED, v.evidence)
        self.assertIn("two instruments", v.evidence)
        self.assertIn("Arena/Score.score", v.evidence)
        self.assertIn("the same field the node holds", v.hint)
        # …and it never buys a pass at the bar: an unevidenced rule is what `rules-measured` breaches on.
        from gamebuilder.core.quality import Evidence, QualityBar
        sc = QualityBar("aaa").assess(Evidence(
            verify_tool="t", verdict="1 passed, 0 failed", tests_passed=1, changed_code=1,
            spec_ran=True, spec_rules=1, spec_unevidenced=["score-never-falls"]))
        self.assertTrue(any("rules nobody could measure" in b for b in sc.breaches), sc.breaches)

    def test_a_conservation_law_is_falsified_on_the_readings_a_report_cannot_rescue(self):
        """The law is checked between two instruments, and a transcript cannot vote.

        The game *reported* a consistent pair (`distance == travelled`, both 2) and the node says the
        two diverged (2 vs 9). One side contradicting its own report is a contradiction — refused, not
        decided — so this fixture reports one side faithfully and stays silent about the other: what
        remains is the instrument's own pair, and the instrument says the law broke. Passing on the
        report would ship a game whose conservation law is fiction, which is the whole reason the
        sampler exists.
        """
        inv = rule("conservation", "distance is speed times time", lhs="distance", rhs="travelled")
        v = I.evaluate([inv], {"values": {"distance": [2.0, 2.0]},                    # never lied about
                               "observed": {"Main.A.distance": [2.0, 2.0],
                                            "Main.A.travelled": [2.0, 9.0]}}, frames_seen=2)[0]
        self.assertEqual(v.state, I.FAIL, v.evidence)
        self.assertIn("travelled", v.evidence)
        self.assertEqual(v.via, "engine")

    def test_a_conservation_law_about_a_contradicted_side_is_refused_not_decided(self):
        """If one side of the law is a fact two instruments disagree about, the law is unverifiable.

        Not a falsification: the disagreement may be a stale reporter, and the game must not be
        convicted of breaking a law on evidence the box contradicts itself about. `unevidenced`, both
        numbers named, the fix stated — and never a pass.
        """
        inv = rule("conservation", "distance is speed times time", lhs="distance", rhs="travelled")
        v = I.evaluate([inv], {"values": {"distance": [2.0, 2.0], "travelled": [2.0, 2.0]},
                               "observed": {"Main.A.distance": [2.0, 2.0],
                                            "Main.A.travelled": [5.0, 9.0]}}, frames_seen=2)[0]
        self.assertEqual(v.state, I.UNEVIDENCED, v.evidence)
        self.assertIn("two instruments", v.evidence)
        self.assertIn("Main.A.travelled", v.evidence)

    def test_a_list_that_duplicates_itself_is_the_snake_eating_itself(self):
        v = I.evaluate([rule("distinct_members", "no self-overlap", subject="cells")],
                       {"lists": {"cells": [["0,0", "1,0"], ["0,0", "0,0"]]}}, frames_seen=2)[0]
        self.assertEqual(v.state, I.FAIL)
        self.assertIn("0,0", v.counterexample["duplicates"])

    def test_a_transition_without_its_guard_is_falsified(self):
        inv = rule("guarded_transition", "dying requires a hit", subject="phase",
                   from_state="alive", to_state="dead", guard="hit")
        bad = I.evaluate([inv], {"states": {"phase": ["alive", "dead"]},
                                 "values": {"hit": [0, 0]}, "reported": True}, frames_seen=2)[0]
        good = I.evaluate([inv], {"states": {"phase": ["alive", "dead"]},
                                  "values": {"hit": [1, 1]}, "reported": True}, frames_seen=2)[0]
        blind = I.evaluate([inv], {"states": {}, "values": {}}, frames_seen=2)[0]
        self.assertEqual(bad.state, I.FAIL)
        self.assertEqual(good.state, I.PASS)
        self.assertEqual(blind.state, I.UNEVIDENCED, "no state reported at all proves nothing")

    def test_an_event_that_never_fired_is_unmeasured_rather_than_obeyed(self):
        # "Whenever X happens, Y preceded it" cannot be falsified by a game where X never happens.
        inv = rule("event_after_input", "eating needs a move", event="ate", actions=["move_up"])
        v = I.evaluate([inv], {"values": {"score": [1]}, "events": [], "reported": True},
                       frames_seen=30)[0]
        self.assertEqual(v.state, I.UNEVIDENCED)
        self.assertIn("never fired", v.evidence)

    def test_an_event_with_no_input_behind_it_is_falsified(self):
        inv = rule("event_after_input", "eating needs a move", event="ate", actions=["move_up"])
        fired = I.evaluate([inv], {"values": {}, "reported": True,
                                   "events": [{"name": "ate", "frame": 9}]},
                           sequence=[{"action": "move_left", "frame": 4, "press": True}],
                           frames_seen=20)[0]
        allowed = I.evaluate([inv], {"values": {}, "reported": True,
                                     "events": [{"name": "ate", "frame": 9}]},
                             sequence=[{"action": "move_up", "frame": 4, "press": True}],
                             frames_seen=20)[0]
        self.assertEqual(fired.state, I.FAIL)
        self.assertEqual(allowed.state, I.PASS)

    def test_a_liveness_rule_that_never_fires_fails_only_when_it_could_have(self):
        inv = rule("reachable", "the lose state is reachable", event="died", within_frames=10)
        # The game reported plenty and the event still never happened: that is a broken promise.
        never = I.evaluate([inv], {"values": {"score": [0, 1, 2]}, "events": [],
                                   "reported": True}, frames_seen=40)[0]
        early = I.evaluate([inv], {"values": {}, "events": [{"name": "died", "frame": 6}]},
                           frames_seen=40)[0]
        blind = I.evaluate([inv], {"values": {}, "events": []}, frames_seen=2)[0]
        self.assertEqual(never.state, I.FAIL)        # it had the frames and never fired
        self.assertEqual(early.state, I.PASS)
        self.assertEqual(blind.state, I.UNEVIDENCED)  # it barely sampled: absence is unknown

    def test_offline_rules_read_the_scan_not_a_model(self):
        inv = rule("input_mapped", "actions must be mapped", actions=["move_left", "fly"])
        v = I.evaluate([inv], {}, mapped_actions=["move_left", "crouch"], frames_seen=1)[0]
        self.assertEqual(v.state, I.FAIL)
        self.assertIn("fly", v.evidence)
        blind = I.evaluate([inv], {}, mapped_actions=None, frames_seen=1)[0]
        self.assertEqual(blind.state, I.UNEVIDENCED,
                         "a scan that could not read [input] proves nothing, in either direction")

    def test_engine_errors_are_a_rule_about_the_run(self):
        inv = rule("no_project_errors", "no errors in the log")
        self.assertEqual(I.evaluate([inv], {}, engine_errors=["main.gd:12 boom"])[0].state, I.FAIL)
        self.assertEqual(I.evaluate([inv], {}, engine_errors=[])[0].state, I.PASS)


# ------------------------------------------------------------------------- repros --
class ReproTests(unittest.TestCase):
    def test_prefix_trim_keeps_everything_up_to_the_break_and_nothing_after(self):
        seq = [{"action": a, "frame": f, "press": True}
               for a, f in (("up", 2), ("down", 6), ("left", 10), ("right", 14))]
        self.assertEqual([s["action"] for s in I.prefix_trim(seq, 6)], ["up", "down"])

    def test_shrinking_finds_the_one_step_that_still_breaks_it(self):
        seq = [{"action": a, "frame": i * 3, "press": True}
               for i, a in enumerate(["up", "down", "left", "right", "up", "down"])]
        small, tried = I.shrink(seq, lambda s: any(x["action"] == "left" for x in s))
        self.assertEqual([s["action"] for s in small], ["left"])
        self.assertGreater(tried, 0)

    def test_shrinking_is_bounded_and_never_touches_a_passing_schedule(self):
        seq = [{"action": a, "frame": i * 3, "press": True} for i, a in enumerate("abcdef")]
        same, tried = I.shrink(seq, lambda s: False)
        self.assertEqual(len(same), 6)
        self.assertEqual(tried, 0)
        big = [{"action": a, "frame": i, "press": True} for i, a in enumerate("x" * 40)]
        _small, tried = I.shrink(big, lambda s: len(s) > 1, max_steps=3)
        self.assertLessEqual(tried, 3, "a shrink that runs away is a wedge in a debug coat")


# --------------------------------------------------------------- plan integration --
class PlanInvariantTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-spec-plan-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _raw(self, invariants):
        good = json.loads(json.dumps(pr.defaults("a neon snake")))
        good["invariants"] = invariants
        return good

    def test_the_design_keeps_the_rules_it_asked_for_and_the_ones_it_implies(self):
        plan = pr.validate(self._raw([
            {"kind": "monotonic", "text": "the score never falls", "subject": "score",
             "forbidden": "", "actions": "", "nodes": "", "lhs": "", "rhs": "", "offset": "",
             "from_state": "", "to_state": "", "guard": "", "event": "", "within_frames": "",
             "min": ""}]), description="a neon snake")
        kinds = {r["kind"] for r in plan.invariants}
        self.assertIn("monotonic", kinds)
        self.assertIn("input_mapped", kinds,
                      "a plan that names actions must be held to them being mapped")

    def test_a_design_whose_rules_are_all_unmeasurable_is_refused(self):
        with self.assertRaises(pr.PlanError) as ctx:
            pr.validate(self._raw([{"kind": "vibes", "text": "fun"}]), description="x")
        self.assertEqual(ctx.exception.kind, "plan-invalid")
        self.assertIn("every rule was refused", str(ctx.exception))

    def test_a_refused_rule_is_kept_as_a_problem_rather_than_vanishing(self):
        plan = pr.validate(self._raw([
            {"kind": "monotonic", "text": "ok", "subject": "score", "forbidden": "", "actions": "",
             "nodes": "", "lhs": "", "rhs": "", "offset": "", "from_state": "", "to_state": "",
             "guard": "", "event": "", "within_frames": "", "min": ""},
            {"kind": "conservation", "text": "self-proving", "lhs": "score", "rhs": "score",
             "subject": "", "forbidden": "", "actions": "", "nodes": "", "offset": "",
             "from_state": "", "to_state": "", "guard": "", "event": "", "within_frames": "",
             "min": ""}]), description="x")
        self.assertTrue(any("invariant-invalid" in p for p in plan.problems),
                        "a rule the loop refused must be visible, not swallowed")

    def test_the_generated_document_states_the_rules_and_the_fingerprint_moves_with_them(self):
        # docs/PRODUCTION.md is generated from the data, and a review stamped with the old
        # fingerprint must go stale when the rules move — the same currency rule as the art bible.
        plan = pr.validate(self._raw([]), description="a neon snake")
        store = pr.PlanStore(self.tmp)
        path = store.save(plan)
        doc = (self.tmp / pr.DOC).read_text(encoding="utf-8")
        self.assertIn("Rules the engine can falsify", doc)
        before = plan.fingerprint()
        plan.invariants.append({"id": "x", "kind": "monotonic", "text": "t",
                               "args": {"subject": "score"}, "source": "author", "feature": ""})
        self.assertNotEqual(before, plan.fingerprint())
        store.save(plan)
        self.assertIn("monotonic", (self.tmp / pr.DOC).read_text(encoding="utf-8"))
        self.assertTrue(path.is_file())

    def test_the_default_plan_ships_rules_that_are_themselves_enforceable(self):
        plan = pr.validate(pr.defaults("a neon snake with a score"), description="a neon snake",
                           source="default")
        self.assertTrue(plan.invariants)
        for r in plan.invariants:
            self.assertIn(r["kind"], I.VOCAB)


# --------------------------------------------------------------------- the ledger --
class CounterexampleLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-spec-ledger-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.store = CounterexampleStore(self.tmp)

    def _fail(self, evidence="`score` went 2 → 1 at sample 3"):
        return [{"id": "score-never-falls", "kind": "monotonic", "state": "fail",
                 "evidence": evidence, "hint": "reset path",
                 "counterexample": {"sequence": [{"action": "up", "frame": 2, "press": True}],
                                    "shrunk_by": "prefix-trim"}}]

    def test_a_repeat_bumps_the_count_instead_of_appending_a_second_copy(self):
        self.store.record(self._fail(), feature="f1", artefact=".gamebuilder/spec/main.json")
        self.store.record(self._fail(), feature="f1", artefact=".gamebuilder/spec/main.json")
        items = self.store.open()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].count, 2)

    def test_a_counterexample_settles_only_when_a_later_capture_stops_reporting_it(self):
        self.store.record(self._fail(), feature="f1")
        self.assertEqual(len(self.store.open()), 1)
        self.store.record([{"id": "score-never-falls", "kind": "monotonic", "state": "pass",
                            "evidence": "held across 180 samples"}], feature="f1",
                          artefact=".gamebuilder/spec/main.json")
        self.assertEqual(self.store.open(), [],
                         "the fix is believed when the instrument says so, in a later capture")

    def test_the_set_fingerprint_is_stable_and_the_repair_budget_counts_against_it(self):
        self.store.record(self._fail(), feature="f1")
        fp = self.store.set_fingerprint("f1")
        self.assertTrue(fp)
        self.assertEqual(self.store.set_fingerprint("f1"), fp)
        self.assertEqual(self.store.note_repair("f1", fp), 1)
        self.assertEqual(self.store.note_repair("f1", fp), 2)
        self.assertEqual(self.store.repairs_bought("f1", fp), 2)
        self.assertEqual(self.store.repairs_bought("other", fp), 0)

    def test_the_brief_carries_the_repro_because_that_is_the_work_item(self):
        self.store.record(self._fail(), feature="f1", seed=7)
        line = self.store.brief("f1")[0]
        self.assertIn("up@2", line)
        self.assertIn("seed 7", line)

    def test_a_torn_line_is_counted_and_the_file_is_kept_not_clobbered(self):
        self.store.record(self._fail(), feature="f1")
        path = self.tmp / ".gamebuilder" / "counterexamples.jsonl"
        path.write_text(path.read_text() + "{torn\n", encoding="utf-8")
        _rows, notes = CounterexampleStore(self.tmp)._read()
        self.assertTrue(any("torn" in n for n in notes), notes)
        self.assertIn("{torn", path.read_text(encoding="utf-8"))

    def test_harvest_reads_the_lane_s_own_artefact_and_credits_nothing_else(self):
        d = self.tmp / ".gamebuilder" / "spec"
        d.mkdir(parents=True, exist_ok=True)
        (d / "main.json").write_text(json.dumps({"scene": "res://m.tscn", "seed": 7,
                                                 "verdicts": self._fail()}), encoding="utf-8")
        out = harvest(self.tmp, feature="f1")
        self.assertEqual(out["specs"], 1)
        self.assertEqual(out["recorded"], 1)
        self.assertEqual(len(self.store.open("f1")), 1)

    def test_an_empty_record_is_a_named_absence_not_a_green_run(self):
        d = self.tmp / ".gamebuilder" / "spec"
        d.mkdir(parents=True, exist_ok=True)
        (d / "empty.json").write_text(json.dumps({"scene": "res://m.tscn", "verdicts": []}),
                                      encoding="utf-8")
        out = harvest(self.tmp, feature="f1")
        self.assertEqual(out["recorded"], 0)
        self.assertTrue(any("holds no verdicts" in n for n in out["notes"]), out["notes"])

    def test_no_capture_at_all_says_unmeasured_rather_than_clean(self):
        out = harvest(self.tmp / "nothing-here", feature="f1")
        self.assertEqual(out["unmeasured"], ["(no capture)"])
        self.assertTrue(any("never been falsified" in n for n in out["notes"]))


# ---------------------------------------------------------------------- the gates --
class QualityBarTests(unittest.TestCase):
    def _ev(self, **kw):
        base = dict(verify_tool="godot_cli_test", verdict="12 passed, 0 failed", tests_passed=12,
                    tests_failed=0, changed_code=1)
        base.update(kw)
        return Evidence(**base)

    def test_a_falsified_rule_breaches_at_every_bar_not_only_at_aaa(self):
        # A measured-broken rule is an honesty fact, not a polish fact, so `slice` refuses it too.
        ev = self._ev(spec_ran=True, spec_rules=2, spec_failed=["score-never-falls"], spec_seed=7)
        for bar in ("slice", "aaa"):
            sc = QualityBar(bar=bar).assess(ev)
            self.assertIn("rules-falsified", sc.gates, bar)
            self.assertNotIn("rules-falsified", sc.passed, bar)
            self.assertFalse(sc.ok, bar)
        self.assertIn("seed 7", " ".join(sc.breaches), "the breach must name how to reproduce it")

    def test_an_unevidenced_rule_breaches_and_names_the_silence(self):
        ev = self._ev(spec_ran=True, spec_rules=2, spec_unevidenced=["cells-distinct"])
        sc = QualityBar(bar="aaa").assess(ev)
        self.assertNotIn("rules-measured", sc.passed)
        self.assertIn("cells-distinct", " ".join(sc.breaches))

    def test_no_capture_never_fails_a_slice_feature_but_fails_the_aaa_one(self):
        # The bar moved on purpose: at `aaa`, an unpoliced game is a breach (absence of a measurement
        # is never a pass); at `slice`, a feature that was never spec-checked cannot be failed by an
        # empty list, because that would refuse for the absence of a tool call rather than a fact.
        sc_slice = QualityBar(bar="slice").assess(self._ev())
        # An unrun lane is not a red run: neither gate may appear at all when nothing was captured,
        # or the bar would refuse a feature for the absence of a tool call rather than a fact.
        self.assertNotIn("rules-falsified", sc_slice.gates)
        self.assertNotIn("rules-measured", sc_slice.gates)
        sc_aaa = QualityBar(bar="aaa").assess(self._ev())
        self.assertNotIn("rules-measured", sc_aaa.passed)
        self.assertIn("godot_cli_spec", " ".join(sc_aaa.breaches))

    def test_a_green_capture_earns_the_gate_rather_than_defaulting_to_it(self):
        sc = QualityBar(bar="aaa").assess(self._ev(spec_ran=True, spec_rules=2,
                                                    spec_summary="2/2 held"))
        self.assertIn("rules-falsified", sc.passed)
        self.assertIn("rules-measured", sc.passed)


class ChipTests(unittest.TestCase):
    def test_the_chip_names_the_broken_rule_and_the_unmeasured_count(self):
        from gamebuilder.chips import chip
        # Two ids shown, three falsified: the chip must say how many it left out (AGENTS.md rule 20 —
        # a shortened diagnostic names the omission, or the operator reads a short line as a small bug).
        red = chip("godot_cli_spec", ok=False, kind="spec",
                   data={"summary": {"failed": 5, "unevidenced": 1},
                         "failed_rules": ["score-never-falls", "cells", "death-needs-a-hit"]})
        self.assertIn("score-never-falls", red)
        self.assertIn("+3 more", red)
        self.assertIn("1 unmeasured", red)
        self.assertIn("rules ✓ 2/2", chip("godot_cli_spec", ok=True, kind="ok",
                                          data={"summary": {"passed": 2, "total": 2}}))


class FactorySpecLaneTests(unittest.TestCase):
    """The loop's half: a falsified rule refuses the commit, staffs its own fix, and can never be
    talked into a pass. Built against the real `GameFactory`, because the veto is the thing that
    must not be fake."""

    def setUp(self):
        from gamebuilder.config import load_config
        from gamebuilder.core import factory as F
        from gamebuilder.core.roadmap import Roadmap
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-spec-factory-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cfg = load_config(workspace=self.tmp)
        cfg.autopilot.idle_sleep_s = 0.0
        cfg.autopilot.minutes_per_feature = 0.0
        self.ledger = Roadmap(self.tmp / ".gamebuilder" / "roadmap.json",
                              self.tmp / "docs" / "ROADMAP.md")
        self.ledger.set_seed("neon snake")
        self.gf = F.GameFactory(cfg, self.ledger, reporter=lambda m: None,
                                sleep=lambda s: None)
        self.feature = self.ledger.add("playable core", detail="move and score", priority=1)
        self.out = F.FeatureOutcome(seq=1, feature_id=self.feature.id,
                                    title=self.feature.title)

    def _capture(self, verdicts, **over):
        d = self.tmp / ".gamebuilder" / "spec"
        d.mkdir(parents=True, exist_ok=True)
        doc = {"scene": "res://scenes/main.tscn", "seed": 7, "trials": 3, "frames": 120,
               "rules": [], "verdicts": verdicts, "summary": {}, "instrumented": True}
        doc.update(over)
        (d / "main.json").write_text(json.dumps(doc), encoding="utf-8")
        return d / "main.json"

    def _fail(self, rule="score-never-falls"):
        return {"id": rule, "kind": "monotonic", "state": "fail",
                "text": "the score never falls",
                "evidence": "`score` went 2 → 0 at sample 21", "hint": "reset path",
                "counterexample": {"sequence": [{"action": "jump", "frame": 6, "press": True},
                                                {"action": "jump", "frame": 9, "press": True}],
                                   "shrunk_by": "prefix-trim", "seed": 7}}

    def test_an_open_counterexample_refuses_the_commit_and_carries_the_repro(self):
        self._capture([self._fail()])
        blockers = self.gf._spec_lane(self.feature, self.out)
        self.assertEqual(len(blockers), 1)
        self.assertIn("score-never-falls", blockers[0])
        self.assertIn("jump@6", blockers[0], "a blocker without a repro is a description, not a fix")

    def test_the_named_blocker_becomes_the_next_feature_exactly_once(self):
        self._capture([self._fail()])
        self.gf._spec_lane(self.feature, self.out)
        self.gf._spec_lane(self.feature, self.out)
        self.gf._spec_lane(self.feature, self.out)
        staffed = [f for f in self.ledger.features if "fix score-never-falls" in f.title]
        self.assertEqual(len(staffed), 1,
                         "a named blocker is staffed once; re-adding it every feature is the loop "
                         "inventing work to look busy")
        self.assertEqual(staffed[0].priority, 0, "a known-broken rule outranks new features")
        self.assertIn("seed 7", staffed[0].detail)

    def test_a_set_that_spent_its_repair_budget_changes_the_move_instead_of_paying_again(self):
        """The bound stops a *reprint*, never the work: the loop staffs what it cannot yet measure.

        A falsified rule that survives N repair passes is almost always an experiment that cannot see
        the fact it is judging, so the next move is the missing instrumentation, not a fifth pass and
        emphatically not a note for a human to open tomorrow (`NEEDS_OPERATOR.md` is deleted).
        """
        self._capture([self._fail()])
        self.gf._spec_lane(self.feature, self.out)
        store = self.gf.counterexamples
        fp = store.set_fingerprint(self.feature.id)
        for _ in range(3):
            store.note_repair(self.feature.id, fp)
        blockers = self.gf._spec_lane(self.feature, self.out)
        self.assertIn("repair pass", blockers[0])
        self.assertIn("staffed", blockers[0])
        self.assertNotIn("NEEDS_OPERATOR", blockers[0])
        self.assertFalse((self.tmp / ".gamebuilder" / "NEEDS_OPERATOR.md").exists(),
                         "an unresolved refusal is a record the loop acts on, not a request for help")
        staffed = [f for f in self.ledger.features if "measurable by the instrument" in f.title]
        self.assertTrue(staffed, "the bound bought nothing at all — the loop stopped instead of "
                                 "changing the approach: %s" % [f.title for f in self.ledger.features])
        self.assertEqual(staffed[0].priority, 0)
        self.assertIn("GBSpec", staffed[0].detail,
                      "the task names the recorder call that makes the fact visible")

    def test_no_capture_refuses_nothing_but_says_loudly_that_nothing_was_measured(self):
        blockers = self.gf._spec_lane(self.feature, self.out)
        self.assertEqual(blockers, [], "an absent instrument is not a broken game")
        self.assertTrue(any("never been falsified" in f for f in self.out.flags),
                        f"absence must be named: {self.out.flags}")

    def test_the_lane_can_only_refuse(self):
        # The AGENTS.md limit on every supervisor instrument. `_spec_lane` returns blockers (a veto
        # channel) and nothing else: no status, no score, no `ok`. If somebody later hands it a way to
        # mark a feature green, this test is where they are stopped.
        src = (ROOT / "gamebuilder" / "core" / "factory.py").read_text(encoding="utf-8")
        body = src.split("def _spec_lane", 1)[1].split("def _staff_counterexample_fix", 1)[0]
        for forbidden in ("mark_done", "out.status = \"shipped\"", "allow_only", "sc.passed",
                         "QualityBar"):
            self.assertNotIn(forbidden, body,
                             f"the spec lane may refuse, staff work and talk to the operator — it may "
                             f"not do anything that makes a feature pass ({forbidden})")

    def test_a_green_capture_closes_the_blocker_because_the_instrument_said_so(self):
        self._capture([self._fail()])
        self.gf._spec_lane(self.feature, self.out)
        self.assertTrue(self.gf._spec_lane(self.feature, self.out))
        self._capture([dict(self._fail(), state="pass", evidence="held across 120 samples")])
        # a fresh mtime so the harvest treats it as the newest word about this rule
        art = self.tmp / ".gamebuilder" / "spec" / "main.json"
        import os as _os, time as _t
        _os.utime(art, (_t.time() + 2, _t.time() + 2))
        self.assertEqual(self.gf._spec_lane(self.feature, self.out), [],
                         "the same instrument that falsified the rule is the only thing allowed to "
                         "believe it fixed")


class UnfalsifiableRuleTests(unittest.TestCase):
    """A rule that could not have fired is not a rule that held (rule 30, one lane over).

    `godot_cli_spec` will happily run a thousand trials of "the score is never `__never__`" against a
    score that only ever reports numbers, and hand back a `pass` that buys a quality-gate tick. The
    two sides were never comparable; the honest answer is `unevidenced` with the fix in its hand, and
    an argument the instrument does not read is refused before the boot rather than silently dropped
    (a `direction: decreasing` ignored leaves a rule meaning the opposite of what was promised).
    """

    def _eval(self, raws, report):
        rules, problems = I.validate_all(raws, source="test")
        self.assertEqual(problems, [], "the fixture must be a set the validator accepts")
        return {v.kind: v for v in I.evaluate(rules, report, sequence=[])}, rules

    def test_a_prohibition_the_observable_could_never_satisfy_is_not_a_pass(self):
        rows, _ = self._eval(
            [{"kind": "forbidden_value", "subject": "score", "forbidden": ["__never__"],
              "text": "the score is never __never__"}],
            {"values": {"score": [float(i) for i in range(12)]}})
        v = rows["forbidden_value"]
        self.assertEqual(v.state, I.UNEVIDENCED,
                         "an unfired prohibition was being credited as a kept promise")
        self.assertIn("could not have fired", v.evidence)
        self.assertIn("forbid a value", v.hint, "the refusal must name the fix")

    def test_a_prohibition_that_could_have_fired_still_passes(self):
        rows, _ = self._eval(
            [{"kind": "forbidden_value", "subject": "score", "forbidden": ["-1"],
              "text": "the score is never negative"},
             {"kind": "forbidden_value", "subject": "state_name", "forbidden": ["dead"],
              "text": "the player is never dead"}],
            {"values": {"score": [0.0, 1.0, 2.0], "state_name": ["idle", "walk"]}})
        self.assertEqual(rows["forbidden_value"].state, I.PASS,
                         "a numeric observable forbidding a number is a real check")

    def test_a_state_rule_over_strings_is_never_accused_of_being_unrunnable(self):
        # The other direction, and the one that would be rule 19's unclimbable wall if it were wrong:
        # a string-valued subject forbidding a word is the normal shape of this rule.
        rules, problems = I.validate_all(
            [{"kind": "forbidden_value", "subject": "phase", "forbidden": ["winning"],
              "text": "the game never enters winning"}], source="test")
        self.assertEqual(problems, [])
        rows = {v.kind: v for v in I.evaluate(rules, {"values": {"phase": ["play", "play"]}},
                                               sequence=[])}
        self.assertEqual(rows["forbidden_value"].state, I.PASS)

    def test_an_argument_the_instrument_does_not_read_is_refused_not_dropped(self):
        _, problems = I.validate_all(
            [{"kind": "monotonic", "subject": "score", "text": "score never falls",
              "args": {"direction": "decreasing"}}], source="test")
        self.assertEqual(len(problems), 1)
        self.assertIn("direction", problems[0])
        self.assertIn("is not something this instrument reads", problems[0])

    def test_the_flat_schema_form_is_not_executed_for_irrelevant_fields(self):
        # The strict json_schema carries every field beside `kind`; empty ones are dropped, and a
        # filled-but-unused one must not kill a good rule — only what the author *named in args* is
        # held to the vocabulary.
        _, problems = I.validate_all(
            [{"kind": "monotonic", "subject": "score", "text": "score never falls",
              "event": "", "lhs": "", "rhs": "", "forbidden": ""}], source="test")
        self.assertEqual(problems, [])

    def test_a_floor_that_is_not_a_number_is_refused(self):
        _, problems = I.validate_all(
            [{"kind": "monotonic", "subject": "score", "text": "score never falls",
              "args": {"min": "deep"}}], source="test")
        self.assertEqual(len(problems), 1)
        self.assertIn("min", problems[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)


class SupervisorProbeTests(unittest.TestCase):
    """A gate the model has to remember to invoke is a gate the model can forget.

    `rules-measured` breaches at the aaa bar on absence — and "absence" is exactly what a busy team
    produces by never calling `godot_cli_spec`. So the loop boots the instrument on its own account,
    through the registry (`_tool_call`, the camera's door), under bounds that a test can count.
    """

    def setUp(self):
        from types import SimpleNamespace
        from gamebuilder.config import load_config
        from gamebuilder.core import factory as F
        from gamebuilder.core.roadmap import Roadmap
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-spec-probe-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cfg = load_config(workspace=self.tmp)
        cfg.autopilot.idle_sleep_s = 0.0
        cfg.autopilot.spec_probe_per_run = 3
        self.ns = SimpleNamespace
        self.ledger = Roadmap(self.tmp / ".gamebuilder" / "roadmap.json",
                              self.tmp / "docs" / "ROADMAP.md")
        self.ledger.set_seed("neon snake")
        self.gf = F.GameFactory(cfg, self.ledger, reporter=lambda m: None,
                                sleep=lambda s: None)
        self.calls: list[tuple[str, dict]] = []
        self.gf._tool_call = lambda name, args: (self.calls.append((name, dict(args))),
                                                 self.ns(ok=True, data={"summary": {
                                                     "total": 2, "passed": 1, "failed": 1,
                                                     "unevidenced": 0}}))[1]
        self.gf._release_harness = self.ns(cfg=self.ns(safety=self.ns(auto_approve=True)))
        self._plan(None)

    def _plan(self, rules):
        """The design's rules on disk, written by the real store.

        Not a hand-written JSON blob: `PlanStore.load()` re-validates everything it reads and returns
        None for a plan it cannot believe — so a stub file would have made the probe decline to boot
        for the wrong reason and the test would have passed without measuring anything.
        """
        from gamebuilder.core import production as P
        path = self.tmp / ".gamebuilder" / "production.json"
        if rules is None:
            path.unlink(missing_ok=True)
            return
        raw = P.defaults("make a 3D neon snake with grid movement and a game-over screen")
        raw["invariants"] = list(rules)
        P.PlanStore(self.tmp).save(P.validate(raw, description="neon snake", source="test"))

    def _feature(self, title):
        return self.ledger.add(title, detail="move and score", priority=1)

    def _out(self, feature):
        from gamebuilder.core import factory as F
        return F.FeatureOutcome(seq=1, feature_id=feature.id, title=feature.title)

    RULE = [{"kind": "monotonic", "text": "the score never falls", "subject": "score"}]

    def test_the_loop_measures_the_rules_it_gates(self):
        self._plan(self.RULE)
        f = self._feature("playable core")
        out = self._out(f)
        self.gf._spec_lane(f, out)
        self.assertEqual([c[0] for c in self.calls], ["godot_cli_spec"],
                         "the rules were designed, gated and never measured")
        self.assertTrue(any("rules probe" in x for x in out.flags), out.flags)

    def test_one_boot_per_feature_and_the_budget_is_a_real_bound(self):
        self._plan(self.RULE)
        f = self._feature("playable core")
        self.gf._spec_lane(f, self._out(f))
        self.gf._spec_lane(f, self._out(f))
        self.assertEqual(len(self.calls), 1, "the same feature asked twice — a reprint of a boot")
        for i in range(6):                                          # well past spec_probe_per_run
            g = self._feature(f"feature {i}")
            self.gf._spec_lane(g, self._out(g))
        self.assertEqual(len(self.calls), 3, f"spent {len(self.calls)} boots, budget was 3")
        last = self._feature("one more")
        out = self._out(last)
        self.gf._spec_lane(last, out)
        self.assertTrue(any("budget spent" in x for x in out.flags),
                        "a spent budget must be said, not silently skipped")

    def test_an_empty_authored_list_still_states_rules_because_the_plan_derives_them(self):
        """`invariants: []` is not "nothing to check": the plan implies rules from its own design
        (mapped inputs, a score that must not fall), so the loop still owes a measurement."""
        self._plan([])
        from gamebuilder.core.production import PlanStore
        plan = PlanStore(self.tmp).load()
        self.assertTrue(plan is not None and plan.invariants,
                        "the derivation went missing; the probe below would then be untested")
        f = self._feature("playable core")
        self.gf._spec_lane(f, self._out(f))
        self.assertEqual(len(self.calls), 1)

    def test_no_designed_rules_buys_no_boot(self):
        """A game with nothing falsifiable must not pay for a boot to falsify nothing."""
        from unittest import mock
        from types import SimpleNamespace
        with mock.patch("gamebuilder.core.production.PlanStore",
                       lambda *a, **k: SimpleNamespace(load=lambda: SimpleNamespace(invariants=[]))):
            f = self._feature("playable core")
            self.gf._spec_lane(f, self._out(f))
        self.assertEqual(self.calls, [], "a boot to falsify nothing is waste")

    def test_an_unreadable_plan_buys_no_boot(self):
        """No design (or a torn one) is not a reason to spend the one GPU seat."""
        from unittest import mock
        from types import SimpleNamespace
        with mock.patch("gamebuilder.core.production.PlanStore",
                       lambda *a, **k: SimpleNamespace(load=lambda: None)):
            f = self._feature("playable core")
            self.gf._spec_lane(f, self._out(f))
        self.assertEqual(self.calls, [])

    def test_the_probe_never_answers_an_approval_prompt(self):
        self._plan(self.RULE)
        self.gf._release_harness = self.ns(
            cfg=self.ns(safety=self.ns(auto_approve=False)))
        f = self._feature("playable core")
        out = self._out(f)
        self.gf._spec_lane(f, out)
        self.assertEqual(self.calls, [], "the lane asked a heavy question on a human's behalf")
        self.assertTrue(any("approval" in x for x in out.flags),
                        "it must say the measurement did not happen, and why")

    def test_a_capture_written_this_run_is_not_measured_twice(self):
        self._plan(self.RULE)
        d = self.tmp / ".gamebuilder" / "spec"
        d.mkdir(parents=True, exist_ok=True)
        (d / "main.json").write_text(json.dumps({"scene": "res://scenes/main.tscn", "seed": 1,
                                                 "verdicts": [], "summary": {}}), encoding="utf-8")
        f = self._feature("playable core")
        self.gf._spec_lane(f, self._out(f))
        self.assertEqual(self.calls, [],
                         "the team measured this run; the supervisor may not pay for the same boot")

    def test_the_probe_goes_through_the_registry_with_the_configured_budget(self):
        from gamebuilder.config import load_config
        self._plan(self.RULE)
        self.gf.cfg.autopilot.spec_trials = 6
        self.gf.cfg.autopilot.spec_frames = 90
        f = self._feature("playable core")
        self.gf._spec_lane(f, self._out(f))
        self.assertEqual(self.calls[0][1]["trials"], 6)
        self.assertEqual(self.calls[0][1]["frames"], 90)
        self.assertIs(self.calls[0][1]["deep_shrink"], False,
                      "deep shrinking costs boots; the supervisor never asks for it")

    def test_a_probe_that_raises_costs_the_feature_nothing(self):
        self._plan(self.RULE)
        def boom(name, args):
            raise RuntimeError("engine on fire")
        self.gf._tool_call = boom
        f = self._feature("playable core")
        out = self._out(f)
        blockers = self.gf._spec_lane(f, out)
        self.assertEqual(blockers, [], "a broken probe may not refuse a healthy feature")
        self.assertTrue(any("unpoliced" in x for x in out.flags), out.flags)


class ProbeBillingTests(unittest.TestCase):
    """A boot that belongs to no role session is still a boot (AGENTS.md rule 15).

    Engine passes are billed by *taking the one GPU seat* — never by a tool's name — and the
    supervisor's probe takes it, so the cost ledger has to carry the line or "how many boots did today
    cost" is wrong by exactly the passes the loop paid for itself.
    """

    def setUp(self):
        from types import SimpleNamespace
        from gamebuilder.config import load_config
        from gamebuilder.core import factory as F
        from gamebuilder.core import production as P
        from gamebuilder.core.roadmap import Roadmap
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-spec-bill-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cfg = load_config(workspace=self.tmp)
        cfg.autopilot.idle_sleep_s = 0.0
        cfg.autopilot.spec_probe_per_run = 3
        ns = SimpleNamespace
        self.ledger = Roadmap(self.tmp / ".gamebuilder" / "roadmap.json",
                              self.tmp / "docs" / "ROADMAP.md")
        self.ledger.set_seed("neon snake")
        self.gf = F.GameFactory(cfg, self.ledger, reporter=lambda m: None,
                                sleep=lambda s: None)
        self.gf._release_harness = ns(cfg=ns(safety=ns(auto_approve=True)))
        raw = P.defaults("make a 3D neon snake with grid movement and a game-over screen")
        raw["invariants"] = [{"kind": "monotonic", "text": "the score never falls",
                              "subject": "score"}]
        P.PlanStore(self.tmp).save(P.validate(raw, description="neon snake", source="test"))
        self.F = F

    def _run(self, tool):
        from gamebuilder.safety.gpu import GATE
        self.gf._tool_call = tool
        f = self.ledger.add("playable core", detail="move", priority=1)
        out = self.F.FeatureOutcome(seq=1, feature_id=f.id, title=f.title)
        self.gf._spec_lane(f, out)
        return GATE

    def _lane_run(self) -> str:
        """Run the lane and hand back the probe's own feed line, for assertions about its words."""
        probe = self.gf._spec_probe(self.ledger.add("probe wording", detail="x", priority=1))
        return probe

    def _rows(self):
        path = self.gf._state_dir() / "run_metrics.jsonl"
        if not path.is_file():
            return []
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]

    def test_a_boot_is_billed_because_the_seat_moved_not_because_of_the_name(self):
        def tool(name, args):
            from gamebuilder.safety.gpu import GATE
            GATE.acquire("probe-under-test").release()      # the seat is the measurement
            return _ok()
        self._run(tool)
        rows = [r for r in self._rows() if r.get("role") == "supervisor:spec"]
        self.assertEqual(len(rows), 1, "the loop spent a GPU seat and billed nobody")
        self.assertEqual(rows[0]["engine_passes"], 1)
        self.assertEqual(rows[0]["heavy"], {"godot_cli_spec": 1})
        self.assertEqual(rows[0]["tokens"], 0,
                         "no completion was asked: a measured zero, not an unknown")

    def test_a_probe_that_never_took_the_seat_is_a_measured_zero(self):
        # e.g. no godot binary: the tool answered before booting, and that is 0 boots *observed*.
        self._run(lambda name, args: _ok())
        rows = [r for r in self._rows() if r.get("role") == "supervisor:spec"]
        self.assertEqual(rows[0]["engine_passes"], 0)

    def test_a_seat_that_will_not_answer_leaves_the_figure_unknown(self):
        from gamebuilder.safety import gpu
        real = gpu.GATE.acquisitions

        def blind():
            raise OSError("nvidia-smi went away")

        gpu.GATE.acquisitions = blind
        try:
            self._run(lambda name, args: _ok())
        finally:
            gpu.GATE.acquisitions = real
        rows = [r for r in self._rows() if r.get("role") == "supervisor:spec"]
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["engine_passes"],
                          "we could not observe the seat; 0 would be a flattering guess")

    def test_a_ledger_that_cannot_be_written_costs_the_feature_nothing(self):
        from types import SimpleNamespace as NS

        def explode(*a, **k):
            raise OSError("disk gone")

        self.gf.__dict__["_metrics"] = NS(role=explode)
        self.gf._tool_call = lambda name, args: _ok()
        # The probe still measures and the lane still returns: an unwritable ledger is a debug line,
        # not a wedge (rule 15's last clause: instrumentation, never a gate).
        self.assertEqual(self._lane_run(), "rules probe: 1/1 held (1/3 boots used)")


def _ok():
    from types import SimpleNamespace
    return SimpleNamespace(ok=True, data={"summary": {
        "total": 1, "passed": 1, "failed": 0, "unevidenced": 0}})


class HarnessNotesAreNotProjectErrorsTests(unittest.TestCase):
    """The judge's own diary is not evidence about the game (AGENTS.md rule 6).

    Found on the real snake project: the recorder-less game made `gb_specrun.gd` print "the game
    reported nothing to GBSpec…", the parser filed that as a project error, and `no_project_errors`
    was falsified by the harness talking about itself — a rule broken because the measurement said it
    could not be taken.
    """

    LOG = ('ERROR: Attempt to call function on a null instance.\n'
           'GB_RESULT {"kind": "spec", "ok": true, "scene": "res://scenes/main.tscn", '
           '"seed": 3, "trials": [], "instrumented": false, "warnings": '
           '["trial 0: the game reported nothing to GBSpec, so every rule about its state is '
           'unevidenced, not passed"]}\n')

    def _rules(self, *kinds):
        from gamebuilder.core import invariants as inv
        raw = [{"kind": k, "text": f"rule {k}"} for k in kinds]
        rules, problems = inv.validate_all(raw)
        self.assertEqual(problems, [], problems)
        return rules

    def test_the_parser_keeps_a_spec_note_as_a_warning_not_an_error(self):
        from gamebuilder.tools.godot_log import parse, project_error_messages
        v = parse(self.LOG, kind="spec", exit_code=0, wall_s=0.4)
        self.assertEqual(project_error_messages(v.errors), [],
                         "the lane's own note reached the rule as a project error")
        notes = [e for e in v.errors if str(e.message).startswith("spec:")]
        self.assertTrue(notes, "the lane's own note was dropped instead of kept")
        self.assertTrue(all(e.severity == "warning" for e in notes),
                        "a harness note counted among project errors falsifies a rule by accident")

    def test_a_real_engine_error_still_counts(self):
        from gamebuilder.tools.godot_log import parse, project_error_messages
        # Godot reports a script problem as a pair — the message, then `at: fn (res://…:line)` — and
        # the parser only believes a line it can attribute to the project (rule 6), so the fixture is
        # shaped like real 4.7.2 output rather than a bare word.
        v = parse(self.LOG + "SCRIPT ERROR: Invalid call. Nonexistent function 'tick' in base 'Node'.\n"
                             "\tat: _process (res://scripts/snake.gd:44)\n",
                  kind="spec", exit_code=0, wall_s=0.4)
        kept = project_error_messages(v.errors)
        self.assertTrue(any("Invalid call" in m for m in kept),
                        "the filter must not become a mute button: a real engine error still counts")
        self.assertFalse(any(m.startswith("spec:") for m in kept), kept)

    def test_no_project_errors_holds_when_only_notes_were_printed(self):
        from gamebuilder.core import invariants as inv
        rules = self._rules("no_project_errors")
        # The severity filter (`project_error_messages`) is what keeps a note out of here; the
        # evaluator's job is only to believe the errors it is handed.
        v = inv.evaluate(rules, {}, engine_errors=[])[0]
        self.assertEqual(v.state, inv.PASS, f"an empty log should hold the rule: {v.evidence}")
        real = inv.evaluate(rules, {}, engine_errors=["SCRIPT ERROR: Invalid call"])[0]
        self.assertEqual(real.state, inv.FAIL)
        self.assertIn("SCRIPT ERROR", real.evidence)
        self.assertEqual(inv.summarise([v])["failed"], 0)
