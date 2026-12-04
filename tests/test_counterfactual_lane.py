"""The counterfactual lane: the loop changes one thing on purpose, and what it may believe.

Modelled on `tests/test_spec_lane.py`, and on the distinction the lane exists to make. The spec lane
asks "does the rule hold under random input?"; this lane asks "does this **cause** produce this
**effect** when I force it?" — the paper's fourth instrument (§3.1, counterfactual reasoning) and its
cure for a loop that only ever observes (§3.2: without "controlled perturbation, measurement, and
recalibration" an agent "would therefore operate within a self-referential data loop, potentially
leading to epistemic drift").

The tests are arranged around the ways this lane could lie, not around the happy path:

* **a gauge that could not move must never produce a refutation** — the game must not pay for an
  instrument nobody calibrated (mutation-checked: delete that branch and the test fails);
* **a fact the game never reported is `unevidenced`, never held** — and neither `unevidenced` nor
  `inconclusive` may *settle* an open claim either, which is a fail-open in a receipt's clothes;
* **the vocabulary refuses what cannot fail**, exactly like an unmeasurable look target;
* **the lane may refuse, staff, brief and escalate — it may never pass a feature**;
* **the design's prose, however confident, grants nothing**: no claim can widen a role's toolkit.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.core import counterfactual as cf                                       # noqa: E402

TEMPLATE = ROOT / "gamebuilder" / "templates" / "godot" / "gb_perturb.gd"

#: what each kind must be able to read out of the claims file, in the harness that applies it.
#: `observable` is deliberately absent: the harness samples every fact the game reports and the
#: *judge* picks the one the claim names — a harness that filtered observables would silently decide.
HARNESS_ARGS = {
    "property_effect": ("node", "property", "value"),
    "setting_effect": ("setting", "value"),
    "input_effect": ("action",),
    # The four-arm design reads its levers out of `factors`, and each factor is applied by the same
    # `_apply` a plain claim uses — so every field a plain kind needs must be read here too.
    "factorial_effect": ("factors", "node", "property", "value", "setting", "action"),
}


def raw(**over) -> dict:
    base = {"kind": "property_effect", "text": "raising speed raises the score",
            "node": "Arena/Snake", "property": "speed", "value": 4,
            "observable": "score", "predict": "increase", "tolerance": 0.5}
    base.update(over)
    return base


def arm(facts, *, loaded=True, frames=180):
    """One arm exactly as the harness emits it: `reported` is the recorder's own flag."""
    reported = any(bool(v) for bag in facts.values() for v in bag.values())
    return {"loaded": loaded, "frames": frames, "reported": reported, **facts}


def numbered(*vals):
    return {"values": {"score": [float(v) for v in vals]}}


def record_for(claim, *, applied=True, error="", before=1.0, immediate=4.0, effective=4.0,
               requested=4.0, base=(0.0, 1.0, 2.0), pert=(0.0, 3.0, 9.0), frames=180,
               observable="score", base_facts=None, pert_facts=None) -> dict:
    """The two arms of one claim's experiment, from the harness's point of view.

    One helper so every judge test changes exactly one thing — the discipline that makes
    "the gauge could not move" a *separate* verdict from "the game did not answer".
    """
    base_facts = base_facts if base_facts is not None else {
        "values": {observable: list(base)}, "reported": bool(base)}
    pert_facts = pert_facts if pert_facts is not None else {
        "values": {observable: list(pert)}, "reported": bool(pert)}
    base_facts = dict(base_facts)
    pert_facts = dict(pert_facts)
    base_facts.setdefault("reported", bool(base))
    pert_facts.setdefault("reported", bool(pert))
    return {"id": claim.id, "kind": claim.kind,
            "applied": applied, "error": error, "before": before, "immediate": immediate,
            "effective": effective, "requested": requested,
            "arms": {"baseline": {"loaded": True, "frames": frames,
                                 "reported": base_facts.pop("reported"), **base_facts},
                     "perturbed": {"loaded": True, "frames": frames,
                                   "reported": pert_facts.pop("reported"), **pert_facts}}}


def claim_stub(cid, kind="property_effect") -> dict:
    """The claims file the harness was driven by — a *list*, so `harvest` can tell "an experiment ran"
    from "a verdict appeared from nowhere". Not evidence about the game; never read as a capture."""
    return {"id": cid, "kind": kind, "text": f"the {cid} hypothesis",
            "observable": "score", "intervention": f"set Arena/X.{cid} = 4"}


def capture(*records, seed=7) -> dict:
    return {"kind": "perturb", "scene": "res://scenes/main.tscn", "seed": seed, "frames": 180,
            "claims": list(records)}


def judge(claim, *, mapped=None, **arm_over):
    """One claim, one experiment, one verdict — the only route the bar and the ledger read."""
    return cf.evaluate([claim], capture(record_for(claim, **arm_over)),
                       mapped_actions=mapped)[0]


# ------------------------------------------------------- what the harness read itself
class InstrumentProvenanceTests(unittest.TestCase):
    """The judge's rule when a fact has two sources: prefer the reading nobody authored.

    Every verdict here is about *provenance*, which is the difference between a measured cause and a
    confessed one. Before `gb_spec.gd` grew `sample_tree`, an observable was whatever
    `GBSpec.report` was handed; a game could satisfy `increase` by echoing the lever into the
    reporter, and the loop would have committed the story.
    """

    def setUp(self):
        self.claim = cf.validate(raw())

    def _judge(self, **over):
        base_facts = {"values": {}, "observed": over.pop("base_observed", {}),
                      "observed_capped": over.pop("capped", False)}
        pert_facts = {"values": {}, "observed": over.pop("pert_observed", {}),
                      "observed_capped": over.pop("capped", False)}
        for bag, key in ((base_facts, "base"), (pert_facts, "pert")):
            if over.get(key + "_values") is not None:
                bag["values"] = over.pop(key + "_values")
        rec = record_for(self.claim, base_facts=base_facts, pert_facts=pert_facts, **over)
        return cf.evaluate([self.claim], capture(rec))[0]

    def test_a_node_reading_alone_is_enough_to_hold_and_says_where_the_number_came_from(self):
        v = self._judge(base_observed={"score": [0.0, 1.0, 2.0]},
                        pert_observed={"score": [0.0, 3.0, 9.0]})
        self.assertEqual(v.state, cf.HELD)
        self.assertIn("observed via engine", v.evidence)
        self.assertTrue(str(v.detail["observable_via"]).startswith("engine"))

    def test_the_verdict_cites_the_node_when_the_reporter_only_disagrees_by_rounding(self):
        """Which series a verdict cites, when both instruments are believed.

        No conflict here: the reporter is a hair off the node (a lagged copy, a rounded float), which
        is ordinary, and the pair is still usable. The test pins the *choice* — the evidence quotes
        the instrument's 2.02, not the reporter's flattering 2.0 — because which series a verdict
        cites is the difference between a measurement and a confession, and the answer must always be
        the one the game did not write.
        """
        v = self._judge(base_values={"score": [0.0, 2.0, 2.0]},
                        pert_values={"score": [0.0, 9.0, 9.0]},
                        base_observed={"Arena/HUD.score": [0.0, 2.02, 2.02]},
                        pert_observed={"Arena/HUD.score": [0.0, 9.0, 9.0]})
        self.assertEqual(v.state, cf.HELD, v.evidence)
        self.assertIn("observed via engine", v.evidence)
        self.assertIn("2.02", v.evidence, v.evidence)
        self.assertIn("Arena/HUD.score", v.evidence)

    def test_two_instruments_answering_different_numbers_freeze_the_judge_not_the_game(self):
        v = self._judge(base_values={"score": [0.0, 4.0, 4.0]},
                        pert_values={"score": [0.0, 9.0, 9.0]},
                        base_observed={"Arena/HUD.score": [0.0, 1.0, 2.0]},
                        pert_observed={"Arena/HUD.score": [0.0, 3.0, 9.0]})
        self.assertEqual(v.state, cf.INCONCLUSIVE, v.evidence)
        self.assertIn("two instruments", v.evidence)
        # It accuses the instruments, not the game: no `refuted`, no `held`, both numbers shown.
        self.assertNotIn("the game ignores", v.evidence)

    def test_an_ambiguous_property_name_refuses_to_guess_which_node_answered(self):
        v = self._judge(base_observed={"A.score": [0.0, 1.0], "B.score": [5.0, 5.0]},
                        pert_observed={"A.score": [0.0, 9.0], "B.score": [5.0, 6.0]})
        self.assertEqual(v.state, cf.UNEVIDENCED, v.evidence)
        self.assertIn("score", v.evidence)

    def test_a_capped_inventory_is_said_rather_than_read_as_an_absence(self):
        # The cap is a bound the sampler imposes on itself; a verdict must never let it look like
        # "there is nothing else in the scene".
        v = self._judge(base_observed={"Player.pitch_scale": [1.0]}, capped=True)
        self.assertIn("score", v.evidence)                         # the named missing measurement
        v2 = self._judge(base_observed={"score": [0.0, 1.0, 2.0]},
                         pert_observed={"score": [0.0, 4.0, 9.0]}, capped=True)
        self.assertEqual(v2.state, cf.HELD)
        self.assertTrue(v2.detail.get("observed_capped"), "the artefact must carry the cap it hit")


# --------------------------------------------------------------- repeatability (rule 22 for causes)
class RepeatabilityTests(unittest.TestCase):
    """A held claim is one seed's opinion until somebody asks it twice.

    The failure this guards is the quietest one in the repo: a causal verdict that survives seed 9 and
    would not survive seed 10 was invisible, believed by the model card and by the `aaa` bar alike. Two
    kinds of disagreement, two different owners — the box contradicting *itself* (same protocol, same
    bytes, same seed) is an instrument fault and must never staff a fix against the game; a claim that
    only holds under one schedule is `flaky` and is simply not a belief.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        self.dir = self.ws / ".gamebuilder" / "perturb"
        self.dir.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)

    def _capture(self, name, states, *, seed=9, scene="res://scenes/main.tscn", frames=40,
                 fp="bbbb:12:full", protocol="pp" ):
        (self.dir / name).write_text(json.dumps({
            "kind": "perturb", "scene": scene, "seed": seed, "frames": frames,
            "subject_fp": fp, "protocol": protocol,
            "claims": [{"id": k, "kind": "property_effect"} for k in states],
            "arms": [{"id": k, "arms": {"baseline": {"frames": 4}, "perturbed": {"frames": 4}}}
                     for k in states],
            "verdicts": [{"id": k, "kind": "property_effect", "state": st, "observable": "score",
                          "intervention": "set X.y = 2"} for k, st in states.items()],
            "summary": {}, "attribution": {},
        }), encoding="utf-8")

    def test_one_answer_is_unknown_never_a_proof_of_repeatability(self):
        self._capture("a.json", {"a": cf.HELD})
        rep = cf.repeatability(self.ws)
        self.assertIsNone(rep["questions"]["a"]["reliable"])
        self.assertIn("nobody has asked it twice", rep["questions"]["a"]["why"])
        self.assertEqual([], rep["flaky"], "one sample is not a disagreement either way")

    def test_the_same_seed_answering_twice_is_a_fault_against_the_gauge(self):
        self._capture("a.json", {"a": cf.HELD})
        self._capture("b.json", {"a": cf.REFUTED})          # same scene, frames, protocol, bytes, seed
        rep = cf.repeatability(self.ws)
        self.assertEqual(["a"], rep["instrument_faults"], rep)
        self.assertEqual([], rep["flaky"], "nothing about the game changed; the box contradicts itself")
        self.assertIn("the box disagrees with itself", rep["questions"]["a"]["why"])

    def test_different_seeds_answering_differently_is_a_flaky_claim_not_a_fault(self):
        self._capture("a.json", {"a": cf.HELD}, seed=9)
        self._capture("b.json", {"a": cf.REFUTED}, seed=10)
        rep = cf.repeatability(self.ws)
        self.assertEqual(["a"], rep["flaky"], rep)
        self.assertEqual([], rep["instrument_faults"],
                         "different inputs are not a contradiction; charging this to the gauge would "
                         "quarantine a working instrument over an ordinary rerun")
        self.assertIn("one schedule", rep["questions"]["a"]["why"])

    def test_agreeing_twice_is_the_only_answer_called_repeatable(self):
        self._capture("a.json", {"a": cf.HELD}, seed=9)
        self._capture("b.json", {"a": cf.HELD}, seed=10)
        rep = cf.repeatability(self.ws)
        self.assertTrue(rep["questions"]["a"]["reliable"])
        self.assertEqual([], rep["flaky"] + rep["instrument_faults"])

    def test_a_wider_experiment_is_a_different_question_not_a_contradiction(self):
        self._capture("a.json", {"a": cf.HELD}, frames=40)
        self._capture("b.json", {"a": cf.REFUTED}, frames=120)      # the protocol widened
        rep = cf.repeatability(self.ws)
        self.assertEqual([], rep["flaky"] + rep["instrument_faults"],
                         "comparing across a different experiment would report an enlargement as a lie")

    def test_silence_never_counts_as_disagreement(self):
        self._capture("a.json", {"a": cf.HELD}, seed=9)
        self._capture("b.json", {"a": cf.UNEVIDENCED}, seed=9)
        self._capture("c.json", {"a": cf.INCONCLUSIVE}, seed=9)
        rep = cf.repeatability(self.ws)
        self.assertEqual([], rep["flaky"] + rep["instrument_faults"],
                         "the game going quiet is absence, not a second opinion (rule 22)")
        self.assertEqual(1, rep["questions"]["a"]["runs"])

    def test_no_captures_is_a_named_absence_rather_than_a_clean_billboard(self):
        empty = Path(self._tmp.name) / "empty"
        (empty / ".gamebuilder" / "perturb").mkdir(parents=True)
        rep = cf.repeatability(empty)
        self.assertEqual({}, rep["questions"])
        self.assertTrue(any("unmeasured" in n for n in rep["notes"]), rep["notes"])

    def test_a_torn_capture_is_said_and_the_rest_of_the_table_survives(self):
        self._capture("a.json", {"a": cf.HELD}, seed=9)
        (self.dir / "b.json").write_text("{not json", encoding="utf-8")
        rep = cf.repeatability(self.ws)
        self.assertIn("a", rep["questions"])
        self.assertTrue(any("could not be read" in n for n in rep["notes"]), rep["notes"])


# --------------------------------------------------------------------- the vocabulary
class VocabularyTests(unittest.TestCase):
    def test_every_kind_names_an_instrument_and_is_actually_executed_by_the_harness(self):
        # A kind declared without an intervention in the GDScript harness is a capability invented by
        # config: the lane would report `inconclusive` forever and still look like a working gate.
        src = TEMPLATE.read_text(encoding="utf-8")
        self.assertTrue(src.startswith("extends SceneTree"))
        self.assertIn("GB_RESULT", src)
        for kind, (lane, required, optional, instrument) in cf.VOCAB.items():
            self.assertIn(f'"{kind}"', src, f"{kind} is declared but the harness cannot apply it")
            self.assertTrue(instrument and lane, kind)
            for arg in HARNESS_ARGS[kind]:
                self.assertIn(f'"{arg}"', src,
                              f"{kind} requires {arg}, which the harness never reads from the claim")

    def test_an_invented_kind_is_refused_naming_the_kind(self):
        with self.assertRaises(cf.CounterfactualError) as cm:
            cf.validate(raw(kind="vibes_effect"))
        self.assertEqual(cm.exception.kind, "counterfactual-invalid")
        self.assertIn("vibes_effect", str(cm.exception))

    def test_a_missing_field_is_refused_naming_the_field_the_instrument_reads(self):
        for missing in ("observable", "predict", "property", "node"):
            with self.subTest(missing=missing):
                data = {k: v for k, v in raw().items() if k != missing}
                with self.assertRaises(cf.CounterfactualError) as cm:
                    cf.validate(data)
                self.assertIn(missing, str(cm.exception), str(cm.exception))

    def test_a_direction_the_harness_cannot_check_is_refused(self):
        with self.assertRaises(cf.CounterfactualError) as cm:
            cf.validate(raw(predict="feels-better"))
        self.assertIn("feels-better", str(cm.exception))
        self.assertIn("increase", str(cm.exception),
                      "the refusal must name the directions that do exist")

    def test_a_claim_that_cannot_fail_is_refused_rather_than_credited(self):
        with self.assertRaises(cf.CounterfactualError) as cm:      # watch the lever you moved
            cf.validate(raw(property="speed", observable="speed"))
        self.assertEqual(cm.exception.kind, "counterfactual-self-proving")
        with self.assertRaises(cf.CounterfactualError) as cm2:     # an intervention that changes nothing
            cf.validate(raw(value=4, baseline=4))
        self.assertEqual(cm2.exception.kind, "counterfactual-self-proving")

    def test_pressing_the_editors_keys_is_refused_because_it_could_quit_the_run(self):
        with self.assertRaises(cf.CounterfactualError) as cm:
            cf.validate({"kind": "input_effect", "text": "pressing accept restarts",
                         "action": "ui_accept", "observable": "runs", "predict": "increase"})
        self.assertIn("ui_accept", str(cm.exception))

    def test_a_magnitude_claim_needs_a_number_to_be_wrong_against(self):
        for predict in ("above", "below", "equals"):
            with self.subTest(predict=predict):
                with self.assertRaises(cf.CounterfactualError):
                    cf.validate({"kind": "input_effect", "text": "jump raises the score",
                                 "action": "jump", "observable": "score", "predict": predict})
        ok = cf.validate({"kind": "input_effect", "text": "jump takes the score past 10",
                          "action": "jump", "observable": "score", "predict": "above",
                          "expect": "10"})
        self.assertEqual(ok.args["expect"], 10.0)

    def test_the_schemas_flat_shape_and_the_nested_shape_both_arrive(self):
        flat = cf.validate(raw())
        nested = cf.validate({"kind": "property_effect", "text": "raising speed raises the score",
                              "args": {"node": "Arena/Snake", "property": "speed", "value": 4,
                                       "observable": "score", "predict": "increase",
                                       "tolerance": 0.5}})
        self.assertEqual(flat.fingerprint(), nested.fingerprint(),
                         "one hypothesis written two ways must be one claim in the ledger")

    def test_a_reworded_claim_is_the_same_claim_but_a_different_prediction_is_not(self):
        a = cf.validate(raw(text="speed drives the score up"))
        b = cf.validate(raw(text="faster means more points"))
        c = cf.validate(raw(predict="decrease"))
        self.assertEqual(a.fingerprint(), b.fingerprint())
        self.assertNotEqual(a.fingerprint(), c.fingerprint())

    def test_a_claim_carrying_another_kinds_arguments_does_not_split_the_ledger(self):
        # If `action` survived into a property_effect's fingerprint, the same hypothesis would count
        # twice and the repair budget would never be reached.
        self.assertEqual(cf.validate({**raw(), "action": "jump"}).fingerprint(),
                         cf.validate(raw()).fingerprint())

    def test_a_duplicate_is_reported_rather_than_stored_twice(self):
        claims, problems = cf.validate_all([raw(), raw()])
        self.assertEqual(len(claims), 1)
        self.assertTrue(any("duplicate" in p for p in problems), problems)

    def test_a_claim_with_no_prose_is_refused_because_the_team_must_implement_it(self):
        with self.assertRaises(cf.CounterfactualError):
            cf.validate({**raw(), "text": "   "})

    def test_a_plan_that_states_nothing_says_so_rather_than_looking_verified(self):
        from types import SimpleNamespace
        claims, problems = cf.from_plan(SimpleNamespace(causal_claims=[], title="snake"))
        self.assertEqual(claims, [])
        self.assertTrue(any("unmeasured, not verified" in p for p in problems), problems)

    def test_the_design_derives_no_hypotheses_of_its_own(self):
        # An invented causal story in the *design* is "work invented to look busy" with a lab coat on: the
        # boots are paid for and nobody actually holds the explanation being tested. Note the division of
        # labour the abductor adds (`core/abduction.py`): the design still states only what it was told,
        # and the only place a new question may come from is an instrument-recorded absence — where a
        # candidate comes from the model's imagination instead of a capture, it is not queued at all
        # (`test_nothing_unexplained_proposes_nothing`, and the pair below).
        from gamebuilder.core import production as P
        plan = P.validate(P.defaults("make a neon snake"), description="make a neon snake",
                          source="test")
        derived, _ = cf.from_plan(plan, "make a neon snake")
        self.assertEqual(derived, [])
        self.assertEqual(plan.causal_claims, [])
        # …and the abductor, facing the same project with no captures on disk, proposes nothing either:
        # it has no observation to be curious about.
        from gamebuilder.core import abduction as ab
        with tempfile.TemporaryDirectory() as blank:
            obs = ab.observations(blank)
            cands, refused = ab.propose(None, obs)
            self.assertEqual(cands, [])
            self.assertTrue(any("no captured experiment" in r for r in refused), refused)


# --------------------------------------------------------------------------- the judge
class JudgeTests(unittest.TestCase):
    def setUp(self):
        self.claim = cf.validate(raw())

    def test_a_lever_that_raises_the_ceiling_holds_and_says_so_with_numbers(self):
        v = judge(self.claim)
        self.assertEqual(v.state, cf.HELD)
        self.assertIn("max moved 2 → 9", v.evidence,
                      "the evidence must carry the numbers, not an adjective")

    def test_a_lever_that_does_not_move_it_is_refuted_with_the_read_back_shown(self):
        v = judge(self.claim, pert=(0.0, 1.0, 2.0))
        self.assertEqual(v.state, cf.REFUTED)
        self.assertIn("landed=True", v.evidence,
                      "a refutation is only honest if the reader can see the gauge did move")

    def test_every_prediction_has_one_definition_and_a_row_here(self):
        rows = [
            ("increase", (0.0, 1.0), (0.0, 5.0), {}, cf.HELD),
            ("increase", (0.0, 1.0), (0.0, 1.0), {}, cf.REFUTED),
            ("decrease", (5.0, 5.0), (1.0, 5.0), {}, cf.HELD),
            ("decrease", (5.0, 5.0), (5.0, 6.0), {}, cf.REFUTED),
            ("change", (1.0, 2.0), (3.0, 4.0), {}, cf.HELD),
            # A verdict that rests on *no difference* needs the gauge to have demonstrated it can show a
            # difference, so the honest rows here give both arms an intra-arm spread. Without one they
            # are the frozen-gauge rows at the bottom of the table, not measurements.
            ("change", (1.0, 4.0), (1.0, 4.0), {}, cf.REFUTED),
            ("unchanged", (1.0, 4.0), (1.0, 4.0), {}, cf.HELD),
            ("unchanged", (1.0, 1.0), (9.0, 9.0), {}, cf.REFUTED),
            # …and the rows the positive control exists for: a frozen observable cannot acquit an
            # invariance or refute a cause, because both answers are the same bytes.
            ("change", (1.0, 1.0), (1.0, 1.0), {}, cf.INCONCLUSIVE),
            ("unchanged", (1.0, 1.0), (1.0, 1.0), {}, cf.INCONCLUSIVE),
            ("increase", (2.0, 2.0), (2.0, 2.0), {}, cf.INCONCLUSIVE),
            ("above", (0.0, 1.0), (0.0, 20.0), {"expect": 10}, cf.HELD),
            ("above", (0.0, 1.0), (0.0, 5.0), {"expect": 10}, cf.REFUTED),
            ("below", (9.0, 9.0), (1.0, 9.0), {"expect": 5}, cf.HELD),
            ("equals", (0.0, 0.0), (4.0, 4.0), {"expect": 4}, cf.HELD),
            ("equals", (0.0, 0.0), (4.0, 4.0), {"expect": 5}, cf.REFUTED),
        ]
        for predict, base, pert, extra, want in rows:
            with self.subTest(predict=predict, want=want):
                claim = cf.validate(raw(predict=predict, **extra))
                v = judge(claim, base=base, pert=pert)
                self.assertEqual(v.state, want, f"{predict}: {v.evidence}")

    def test_the_gauge_breaking_is_never_an_accusation_against_the_game(self):
        # MUTATION CHECK: delete the `applied` branch in `evaluate` and this test fails — the verdict
        # silently becomes REFUTED, an engineer is staffed to fix working code, and the loop has
        # believed an instrument it never calibrated.
        v = judge(self.claim, applied=False, error="Arena/Snake (Node3D) has no property speed")
        self.assertEqual(v.state, cf.INCONCLUSIVE)
        self.assertIn("no property speed", v.evidence)
        self.assertIn("gauge", (v.hint + v.evidence).lower())

    def test_a_lever_pinned_to_its_old_value_is_inconclusive_not_refuted(self):
        # Asked for 4, read back 1: an override in `_process`, or a read-only property. "Nothing
        # changed" here is a fact about the wire, not about the game.
        v = judge(self.claim, effective=1.0)
        self.assertEqual(v.state, cf.INCONCLUSIVE)
        self.assertIn("left it at 1", v.evidence)
        self.assertIn("_process", v.hint)

    def test_an_unmapped_action_is_inconclusive_because_the_run_pressed_nothing(self):
        claim = cf.validate({"kind": "input_effect", "text": "rolling raises the score",
                             "action": "roll", "observable": "score", "predict": "increase"})
        # The project maps `jump` only. A claim about an action the engine cannot press is not a claim
        # the game lost — a run that presses nothing measures nothing.
        v = judge(claim, mapped=["jump"], applied=True, before=False, immediate=True,
                  effective=True, requested="roll")
        self.assertEqual(v.state, cf.INCONCLUSIVE, "the action is not in the map")
        self.assertIn("does not map", v.evidence)
        # and the same claim, once the action exists, is judged on its numbers instead
        self.assertEqual(judge(claim, mapped=["jump", "roll"], applied=True, before=False,
                               immediate=True, effective=True, requested="roll").state,
                         cf.HELD)

    def test_a_fact_the_game_never_reported_is_unevidenced_and_never_held(self):
        v = judge(self.claim, base=(), pert=())
        self.assertEqual(v.state, cf.UNEVIDENCED)
        self.assertNotEqual(v.state, cf.HELD, "silence is not a pass")
        self.assertIn("GBSpec.report", v.hint)

    def test_the_perturbed_arm_going_silent_blames_the_intervention_not_the_player(self):
        v = judge(self.claim, base=(0.0, 1.0), pert=())
        self.assertEqual(v.state, cf.INCONCLUSIVE)
        self.assertIn("stopped reporting it", v.evidence)

    def test_an_arm_that_pumped_no_frames_is_a_broken_run_never_a_verdict(self):
        v = judge(self.claim, frames=0)
        self.assertEqual(v.state, cf.INCONCLUSIVE)
        self.assertIn("run itself failed", v.evidence)

    def test_a_claim_the_harness_never_ran_is_not_a_claim_that_held(self):
        (v,) = cf.evaluate([self.claim], capture())
        self.assertEqual(v.state, cf.INCONCLUSIVE)
        self.assertIn("never ran", v.evidence)

    def test_a_magnitude_prediction_about_a_text_fact_is_inconclusive_not_passed(self):
        v = judge(self.claim,
                  base_facts={"values": {"score": ["menu", "menu"]}, "reported": True},
                  pert_facts={"values": {"score": ["play", "play"]}, "reported": True})
        self.assertEqual(v.state, cf.INCONCLUSIVE)
        self.assertIn("not numeric", v.evidence)

    def test_a_list_observable_is_measured_by_its_length(self):
        # the snake's cell list: "more segments" is a count, and the claim is still falsifiable.
        # One entry == one frame, so the frames here are 1 cell then 4 cells.
        claim = cf.validate(raw(observable="cells"))
        v = judge(claim,
                  base_facts={"lists": {"cells": [["0,0"]]}, "reported": True},
                  pert_facts={"lists": {"cells": [["0,0"], ["0,0", "1,0", "2,0", "3,0"]]},
                              "reported": True})
        self.assertEqual(v.state, cf.HELD, v.evidence)
        # Same spread of segment counts in both arms: the gauge demonstrably registers a growing snake
        # (so "the lever did not raise it" is a fact about the lever), and the refutation is earned.
        still = judge(claim,
                      base_facts={"lists": {"cells": [["0,0"], ["0,0", "1,0"]]}, "reported": True},
                      pert_facts={"lists": {"cells": [["0,0"], ["0,0", "1,0"]]}, "reported": True})
        self.assertEqual(still.state, cf.REFUTED, still.evidence)
        frozen = judge(claim,
                       base_facts={"lists": {"cells": [["0,0", "1,0"]]}, "reported": True},
                       pert_facts={"lists": {"cells": [["0,0", "1,0"]]}, "reported": True})
        self.assertEqual(frozen.state, cf.INCONCLUSIVE, frozen.evidence)
        self.assertTrue((frozen.detail or {}).get("no_positive_control"),
                        "the summary would count it as an ordinary untestable run instead")

    def test_the_summary_keeps_the_four_states_apart(self):
        vs = [judge(self.claim),
              judge(self.claim, pert=(0.0, 1.0, 2.0)),
              judge(self.claim, applied=False, error="no such property"),
              judge(self.claim, base=(), pert=())]
        s = cf.summarise(vs)
        self.assertEqual(s["total"], 4)
        self.assertEqual((s["held"], s["refuted"], s["inconclusive"], s["unevidenced"]),
                         (1, 1, 1, 1), [v.state for v in vs])


# ---------------------------------------------------------------------- attribution
class AttributionTests(unittest.TestCase):
    """§3.3's reduction: which variables are actually responsible, delivered as data."""

    def setUp(self):
        self.a = cf.validate(raw(id="speed-lever", text="speed raises score",
                                 node="Arena/Snake", property="speed", value=4))
        self.b = cf.validate(raw(id="gravity-lever", text="gravity raises score",
                                 node="Arena/Snake", property="gravity", value=9))
        self.inert = cf.validate(raw(id="hat-colour", text="the hat colour raises score",
                                     node="Arena/Hat", property="colour", value="red"))
        moving = record_for(self.a, pert=(0.0, 3.0, 9.0))
        still = record_for(self.inert, pert=(0.0, 1.0, 2.0))
        self.cap = capture(moving,
                           dict(record_for(self.b, pert=(0.0, 3.0, 9.0))),
                           still)

    def test_the_loop_reports_which_levers_moved_and_which_were_decorative(self):
        out = cf.attribution([self.a, self.b, self.inert], self.cap)
        obs = out["observables"]["score"]
        self.assertEqual(sorted(obs["responsive"]), ["gravity-lever", "speed-lever"])
        self.assertEqual(obs["inert"], ["hat-colour"],
                         "a lever that moved nothing is reported, not quietly omitted")

    def test_the_minimal_set_keeps_one_lever_per_observable_and_names_the_redundant_ones(self):
        out = cf.attribution([self.a, self.b, self.inert], self.cap)
        self.assertEqual(len(out["minimal"]), 1, out["minimal"])
        self.assertTrue(out["redundant"], "two levers moving one observable must be named")
        self.assertTrue(any("actually wired" in n for n in out["notes"]), out["notes"])

    def test_an_unmeasured_claim_is_never_part_of_a_minimal_explanation(self):
        ghost = cf.validate(raw(id="ghost", text="ghost raises score", node="Arena/Ghost",
                               property="ghost", value=1))
        out = cf.attribution([self.a, self.b, self.inert, ghost], self.cap)
        self.assertEqual(out["observables"]["score"]["unmeasured"], ["ghost"])
        self.assertTrue(any("not what was claimed" in n for n in out["notes"]),
                        "a minimal set built from half the observations must admit it")

    def test_nothing_responsible_is_said_as_a_gap_rather_than_a_pass(self):
        out = cf.attribution([self.inert], capture(
            record_for(self.inert, pert=(0.0, 1.0, 2.0))))
        self.assertEqual(out["minimal"], [])
        self.assertTrue(any("no lever the plan named moved it" in n for n in out["notes"]),
                        out["notes"])


# --------------------------------------------------------------------------- ledger
class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-causal-ledger-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.claim = cf.validate(raw())

    def _verdict(self, state=cf.REFUTED):
        arm_over = {"pert": (0.0, 1.0, 2.0)} if state == cf.REFUTED else {}
        if state == cf.INCONCLUSIVE:
            arm_over = {"applied": False, "error": "no such property"}
        elif state == cf.UNEVIDENCED:
            arm_over = {"base": (), "pert": ()}
        return judge(self.claim, **arm_over).as_dict()

    def test_a_refutation_opens_a_record_and_a_repeat_bumps_the_count(self):
        store = cf.CausalLedger(self.tmp)
        store.record([self._verdict()], feature="f1",
                     artefact=".gamebuilder/perturb/main.json")
        store.record([self._verdict()], feature="f1")
        items = store.open("f1")
        self.assertEqual(len(items), 1, "a repeat aggregates; it does not append a second copy")
        self.assertEqual(items[0].count, 2)
        self.assertIn("speed", items[0].brief())

    def test_a_claim_settles_only_when_a_later_measurement_stops_refuting_it(self):
        store = cf.CausalLedger(self.tmp)
        store.record([self._verdict()], feature="f1")
        self.assertEqual(len(store.open("f1")), 1)
        store.record([self._verdict(cf.HELD)], feature="f1",
                     artefact=".gamebuilder/perturb/main.json")
        self.assertEqual(store.open("f1"), [],
                         "the instrument that opened it is the only thing allowed to close it")

    def test_a_measurement_that_could_not_measure_neither_refutes_nor_settles(self):
        # MUTATION CHECK on the settle rule: let `inconclusive`/`unevidenced` into the "measured" set
        # and an untestable rerun closes a live refutation — the fail-open this ledger exists to keep
        # out, and exactly what a "treat unknown as fine" refactor introduces.
        store = cf.CausalLedger(self.tmp)
        store.record([self._verdict()], feature="f1")
        for state in (cf.INCONCLUSIVE, cf.UNEVIDENCED):
            with self.subTest(state=state):
                store.record([self._verdict(state)], feature="f1",
                             artefact=f".gamebuilder/perturb/{state}.json")
                self.assertEqual(len(store.open("f1")), 1,
                                 f"a {state} rerun settled a live refutation")

    def test_a_broken_gauge_does_not_reopen_a_settled_claim_either(self):
        store = cf.CausalLedger(self.tmp)
        store.record([self._verdict()], feature="f1")
        store.record([self._verdict(cf.HELD)], feature="f1")
        store.record([self._verdict(cf.INCONCLUSIVE)], feature="f1")
        self.assertEqual(store.open("f1"), [],
                         "an instrument that could not move says nothing about a closed claim")

    def test_a_refutation_after_a_settlement_reopens_it(self):
        store = cf.CausalLedger(self.tmp)
        store.record([self._verdict()], feature="f1")
        store.record([self._verdict(cf.HELD)], feature="f1")
        store.record([self._verdict()], feature="f1")
        self.assertEqual(len(store.open("f1")), 1, "it broke again; it is not settled")

    def test_the_set_fingerprint_is_stable_and_the_repair_budget_counts_against_it(self):
        store = cf.CausalLedger(self.tmp)
        store.record([self._verdict()], feature="f1")
        fp = store.set_fingerprint("f1")
        self.assertTrue(fp)
        self.assertEqual(fp, store.set_fingerprint("f1"))
        self.assertEqual(store.repairs_bought("f1", fp), 0)
        self.assertEqual(store.note_repair("f1", fp), 1)
        self.assertEqual(store.note_repair("f1", fp), 2)
        self.assertEqual(store.repairs_bought("f1", fp), 2)
        self.assertEqual(store.repairs_bought("f1", "different"), 0)

    def test_a_torn_line_is_counted_and_the_file_is_kept_not_clobbered(self):
        d = self.tmp / ".gamebuilder"
        d.mkdir(parents=True, exist_ok=True)
        (d / "causal_claims.jsonl").write_text('{"ev":"cf","fp":"x"}\nnot json at all\n',
                                               encoding="utf-8")
        store = cf.CausalLedger(self.tmp)
        store.open("f1")                     # asking about the open set is also hearing about its holes
        self.assertTrue(any("torn" in n for n in store.notes), store.notes)
        store.quarantine("torn")
        self.assertTrue((d / "causal_claims.jsonl.corrupt").is_file(),
                        "a memory that destroys evidence is a new way to fail, not a memory")
        self.assertIn("not json at all",
                      (d / "causal_claims.jsonl.corrupt").read_text(encoding="utf-8"),
                      "quarantining must keep the bytes a person can still read")

    def test_unmeasured_names_the_claims_a_capture_could_not_settle(self):
        store = cf.CausalLedger(self.tmp)
        self.assertEqual(store.unmeasured([{"id": "a", "state": cf.INCONCLUSIVE},
                                           {"id": "b", "state": cf.UNEVIDENCED},
                                           {"id": "c", "state": cf.HELD}]), ["a", "b"])


class HarvestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-causal-harvest-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.claim = cf.validate(raw())

    def _write(self, doc, name="main.json"):
        d = self.tmp / ".gamebuilder" / "perturb"
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(json.dumps(doc), encoding="utf-8")
        return d / name

    def test_the_lane_believes_the_bytes_the_experiment_wrote(self):
        verdict = judge(self.claim, pert=(0.0, 1.0, 2.0))
        self._write({"kind": "perturb", "scene": "res://main.tscn", "seed": 7,
                     "claims": [record_for(self.claim, pert=(0.0, 1.0, 2.0))],
                     "verdicts": [verdict.as_dict()],
                     "summary": cf.summarise([verdict])})
        out = cf.harvest(self.tmp, feature="f1")
        self.assertEqual(out["experiments"], 1)
        self.assertEqual(out["open"], 1)

    def test_the_claims_file_that_drove_the_run_is_never_read_as_a_capture(self):
        d = self.tmp / ".gamebuilder" / "perturb"
        d.mkdir(parents=True, exist_ok=True)
        (d / "claims.json").write_text(json.dumps([{"id": "x", "kind": "property_effect"}]),
                                       encoding="utf-8")
        out = cf.harvest(self.tmp, feature="f1")
        self.assertEqual(out["experiments"], 0, "an input file is not evidence about the game")
        self.assertEqual(out["open"], 0)

    def test_arms_without_a_judgement_are_credited_as_nothing(self):
        self._write({"kind": "perturb", "claims": [record_for(self.claim)],
                     "verdicts": [], "summary": {}})
        out = cf.harvest(self.tmp, feature="f1")
        self.assertEqual(out["recorded"], 0)
        self.assertTrue(any("never judged" in n for n in out["notes"]), out["notes"])

    def test_no_capture_at_all_says_unmeasured_rather_than_clean(self):
        out = cf.harvest(self.tmp, feature="f1")
        self.assertEqual(out["unmeasured"], ["(no capture)"])
        self.assertTrue(any("no intervention experiment on disk" in n for n in out["notes"]),
                        out["notes"])
        self.assertEqual(out["experiments"], 0)


# ---------------------------------------------------------------------- the quality bar
class PositiveControlTests(unittest.TestCase):
    """§3.2's other half. The lane has always refused to *accuse* the game on a gauge that could not
    move; this is the symmetric rule it was missing — a gauge that never left one value must not
    **acquit** either, because "the lever does not touch `score`" and "nothing in this game ever moves
    `score`" are the same bytes.

    The rule bites in one direction only: it refuses verdicts that rest on *no difference*. A verdict
    that saw a difference is its own proof that the instrument can register one, and the last two tests
    here are the mutation checks that keep it that way.
    """

    def _inv(self, **over):
        return cf.validate(raw(observable="score", predict="unchanged",
                               text="score does not depend on speed", **over))

    def test_an_invariance_is_not_credited_from_an_observable_that_never_left_one_value(self):
        v = judge(self._inv(), base=(3.0, 3.0), pert=(3.0, 3.0))
        self.assertEqual(cf.INCONCLUSIVE, v.state, v.evidence)
        self.assertIn("never left one value", v.evidence, v.evidence)
        self.assertIn("seen to change", v.hint, "the refusal has to name the control that is missing")
        self.assertTrue((v.detail or {}).get("no_positive_control"),
                        "the tool's summary would count it as an ordinary untestable run")
        self.assertNotIn(v.state, (cf.HELD, cf.REFUTED),
                         "a frozen gauge settled a claim about the game")

    def test_the_same_invariance_is_credited_when_another_claim_showed_it_moving(self):
        # The positive control, in the classic form: one experiment, two claims — the one that must
        # move proves the gauge has resolution, and only then does the invariance mean anything.
        control = cf.validate(raw(id="control", observable="score", predict="increase",
                                 text="raising speed raises the score"))
        inv = self._inv(id="invariance")
        vs = cf.evaluate([inv, control],
                         capture(record_for(inv, base=(3.0, 3.0), pert=(3.0, 3.0)),
                                 record_for(control, base=(0.0, 1.0), pert=(0.0, 9.0))))
        by = {v.id: v for v in vs}
        self.assertEqual(cf.HELD, by["control"].state, by["control"].evidence)
        self.assertEqual(cf.HELD, by["invariance"].state,
                         f"the experiment did show `score` moving: {by['invariance'].evidence}")

    def test_the_game_moving_it_during_play_is_itself_a_control(self):
        v = judge(self._inv(), base=(0.0, 7.0), pert=(0.0, 7.0))
        self.assertEqual(cf.HELD, v.state, v.evidence)
        self.assertFalse((v.detail or {}).get("no_positive_control"))

    def test_a_frozen_gauge_never_hands_out_a_pass_in_either_direction(self):
        # MUTATION CHECK for "inconclusive on the frozen path, held on the happy path": the same
        # frozen observable asked as a positive prediction must not come back held either.
        up = cf.validate(raw(observable="score", predict="increase"))
        v = judge(up, base=(2.0, 2.0), pert=(2.0, 2.0))
        self.assertEqual(cf.INCONCLUSIVE, v.state, v.evidence)
        self.assertNotEqual(cf.HELD, v.state)

    def test_a_refutation_the_instrument_earned_still_stands(self):
        # MUTATION CHECK the other way: the control must not swallow well-founded accusations.
        v = judge(self._inv(), base=(0.0, 4.0), pert=(9.0, 12.0))
        self.assertEqual(cf.REFUTED, v.state, v.evidence)
        self.assertFalse((v.detail or {}).get("no_positive_control"))

    def test_a_confession_does_not_lend_its_resolution_to_the_instrument(self):
        # Bags stay separate (rule 25). The node the game holds sat at 5 through both arms, so the
        # reading nobody authored has no resolution — and another claim in the same capture moving the
        # *game's reported* `score` must not buy an acquittal for it. Two instruments that flatly
        # disagree are caught earlier as a contradiction; this is the quiet case where they agree and
        # only one of them has ever moved.
        claim = self._inv(id="invariance")
        control = cf.validate(raw(id="control", observable="score", predict="increase",
                                 text="raising speed raises the score"))
        vs = cf.evaluate([claim, control], capture(
            record_for(claim,
                       base_facts={"values": {"score": [5.0, 5.0]}, "observed": {"score": [5.0, 5.0]}},
                       pert_facts={"values": {"score": [5.0, 5.0]}, "observed": {"score": [5.0, 5.0]}}),
            record_for(control, base=(0.0, 1.0), pert=(0.0, 9.0))))
        by = {v.id: v for v in vs}
        self.assertEqual(cf.HELD, by["control"].state, by["control"].evidence)
        v = by["invariance"]
        self.assertEqual(cf.INCONCLUSIVE, v.state, v.evidence)
        self.assertTrue(str((v.detail or {}).get("observable_via", "")).startswith("engine"),
                        "it was judged on the instrument's reading, as the lane promises")
        self.assertEqual(["5.0"], (v.detail or {}).get("values_emitted"), v.detail)

    def test_the_tool_counts_them_apart_from_an_ordinary_inconclusive(self):
        frozen = judge(self._inv(), base=(3.0, 3.0), pert=(3.0, 3.0))
        broken = judge(self._inv(), applied=False, error="no such property")
        summ = cf.summarise([frozen, broken])
        self.assertEqual(2, summ["inconclusive"], summ)
        self.assertEqual(1, summ["frozen_gauge"], summ)

    def test_the_reduction_names_the_observable_nothing_can_distinguish(self):
        claim = self._inv()
        att = cf.attribution([claim], capture(record_for(claim, base=(4.0, 4.0), pert=(4.0, 4.0))))
        self.assertTrue(any("no verdict about it is credited" in n for n in att["notes"]),
                        att["notes"])

    def test_the_bar_charges_it_to_untested_and_never_to_the_veto(self):
        # Feature completion, held down: the game did nothing wrong when the experiment was designed
        # without a control, so this must not fire `causal-claims-falsified` (which vetoes the commit at
        # both bars). It is an untested explanation — a note below AAA, a breach at it.
        from gamebuilder.core.quality import Evidence, QualityBar
        base = dict(verify_tool="godot_cli_test", verdict="1 passed, 0 failed", tests_passed=1,
                    changed_code=1, causal_ran=True, causal_claims=1, causal_claims_expected=1,
                    causal_unmeasured=["score-does-not-depend-on-speed"])
        # `breaches`/`notes` carry the sentences (the names are in `gates`), so the assertions are on
        # the wording a human or a model would actually read.
        falsified = "falsified by a controlled perturbation"
        sc = QualityBar("slice").assess(Evidence(**base))
        self.assertFalse(any(falsified in b for b in sc.breaches),
                         f"a missing control vetoed the commit: {sc.breaches}")
        self.assertTrue(any("no positive control" in n for n in sc.notes),
                        "said below the AAA bar as a note, not hidden: " + str(sc.notes))
        self.assertTrue(sc.ok, f"a missing control must not block a commit: {sc.breaches}")
        aaa = QualityBar("aaa").assess(Evidence(**base))
        self.assertTrue(any("no positive control" in b for b in aaa.breaches), aaa.breaches)
        self.assertFalse(any(falsified in b for b in aaa.breaches),
                         "a missing control is not a falsified explanation")


class QualityBarTests(unittest.TestCase):
    def _ev(self, **over):
        from gamebuilder.core.quality import Evidence
        base = dict(verify_tool="godot_cli_test", verdict="1 passed, 0 failed", tests_passed=1,
                    changed_code=1, causal_ran=True, causal_claims=2,
                    causal_claims_expected=2)
        base.update(over)
        return Evidence(**base)

    def _bar(self, bar):
        from gamebuilder.core.quality import QualityBar
        return QualityBar(bar)

    def test_an_explanation_measured_broken_breaches_at_every_bar_not_only_at_aaa(self):
        ev = self._ev(causal_refuted=["speed-raises-score"])
        for bar in ("slice", "aaa"):
            with self.subTest(bar=bar):
                sc = self._bar(bar).assess(ev)
                self.assertIn("causal-claims-falsified", sc.gates)
                self.assertTrue(any("falsified by a controlled" in b for b in sc.breaches),
                                f"{bar}: an explanation the box measured broken is not polish")

    def test_an_untested_claim_breaches_at_aaa_and_is_advisory_below_it(self):
        ev = self._ev(causal_refuted=[], causal_unmeasured=["gravity-lever"])
        aaa = self._bar("aaa").assess(ev)
        self.assertIn("causal-claims-tested", aaa.gates)
        self.assertTrue(any("claims nobody could test" in b for b in aaa.breaches), aaa.breaches)
        slice_sc = self._bar("slice").assess(ev)
        self.assertTrue(any("claims nobody could test" in n for n in slice_sc.notes),
                        "below the AAA bar the absence is a note, not a wall")

    def test_the_absence_gate_only_breaches_when_the_design_actually_promised_a_claim(self):
        # A design that stated nothing has no unmet promise. Refusing there would be a wall nobody in
        # the loop can climb (AGENTS rule 19); the gap is said by the plan and the objective instead.
        unclaimed = self._bar("aaa").assess(self._ev(causal_ran=False, causal_claims=0,
                                                      causal_claims_expected=0))
        self.assertFalse(any("intervened on this game" in b for b in unclaimed.breaches),
                         unclaimed.breaches)
        promised = self._bar("aaa").assess(self._ev(causal_ran=False, causal_claims=0,
                                                     causal_claims_expected=3))
        self.assertTrue(any("intervened on this game" in b for b in promised.breaches),
                        promised.breaches)

    def test_an_inconclusive_claim_is_never_reported_as_a_falsified_one(self):
        sc = self._bar("aaa").assess(self._ev(causal_refuted=[],
                                               causal_inconclusive=["hat-lever"],
                                               causal_unmeasured=["hat-lever"]))
        self.assertFalse(any("falsified by a controlled" in b for b in sc.breaches),
                         "the gauge failing is not the game failing")
        self.assertTrue(any("claims nobody could test" in b for b in sc.breaches),
                        "but nothing was learned, and that has to be said")

    def test_a_measured_and_held_set_passes_both_gates(self):
        sc = self._bar("aaa").assess(self._ev(causal_refuted=[], causal_unmeasured=[]))
        self.assertFalse(any("falsified by a controlled" in b for b in sc.breaches))
        self.assertFalse(any("claims nobody could test" in b for b in sc.breaches))

    def test_a_fact_two_instruments_disagree_about_is_refused_at_both_bars(self):
        """The contradiction gate is an honesty gate, not polish — so no `aaa=` on it.

        The distinction the bar has to keep: a *falsified* explanation accuses the game, an
        *inconclusive* one accuses the gauge, and a *contradicted* fact accuses the record. None of the
        three is a pass, and the third is the one a project could hide behind — a reporter that prints
        whatever it likes while the node holds something else. `inconclusive` from the judge must not
        become silence at the bar.
        """
        ev = self._ev(causal_refuted=[], causal_unmeasured=[],
                      causal_conflicted=["hype-drives-combo"])
        for bar in ("slice", "aaa"):
            with self.subTest(bar=bar):
                sc = self._bar(bar).assess(ev)
                self.assertIn("observable-contradicted", sc.gates)
                self.assertTrue(any("two instruments" in b for b in sc.breaches),
                                f"{bar}: a contradicted fact is not a shippable explanation")
        self.assertIn("observable-contradicted", self._bar("aaa").demands(criteria=1))

    def test_a_held_cause_measured_only_by_the_accused_breaches_at_aaa_and_is_a_note_below_it(self):
        """The observability gate: `aaa` asks for an instrument, `slice` settles for a confession.

        Both are honest, and the bar must say which one it scored — a breach at the top tier and a note
        below it, never a silent pass at either. `causal_held_engine` absent means *unknown*, which the
        gate treats as unmeasured rather than as zero-satisfying, the way every other counter here does.
        """
        confessed = self._ev(causal_refuted=[], causal_unmeasured=[],
                             causal_held=2, causal_held_engine=0)
        aaa = self._bar("aaa").assess(confessed)
        self.assertIn("observable-provenance", aaa.gates)
        self.assertTrue(any("reported about itself" in b for b in aaa.breaches), aaa.breaches)
        slice_sc = self._bar("slice").assess(confessed)
        self.assertFalse(any("reported about itself" in b for b in slice_sc.breaches),
                         "the slice tier never asked for an instrument; a wall here is unclimbable")
        measured = self._ev(causal_refuted=[], causal_unmeasured=[],
                            causal_held=2, causal_held_engine=2)
        self.assertFalse(any("reported about itself" in b for b in self._bar("aaa").assess(measured).breaches))
        self.assertIn("observable-provenance*", self._bar("slice").demands(criteria=1))

    def test_the_bar_publishes_the_gate_it_will_score(self):
        gates = self._bar("aaa").demands(criteria=1)
        self.assertIn("causal-claims-falsified", gates)
        self.assertIn("causal-claims-tested", gates)
        # Below the AAA bar the same absence is advisory, and the published contract says so with the
        # `*` `QualityBar.assess` puts on aaa-only gates — one list, one renderer, no second opinion.
        self.assertIn("causal-claims-tested*", self._bar("slice").demands(criteria=1))


# --------------------------------------------------------------------- the factory lane
class _FactoryCase(unittest.TestCase):
    def setUp(self):
        from gamebuilder.config import load_config
        from gamebuilder.core import factory as F
        from gamebuilder.core.roadmap import Roadmap
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-causal-factory-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cfg = load_config(workspace=self.tmp)
        cfg.autopilot.idle_sleep_s = 0.0
        cfg.autopilot.minutes_per_feature = 0.0
        cfg.autopilot.causal_probe_per_run = 0          # the probe has its own class below
        self.ledger = Roadmap(self.tmp / ".gamebuilder" / "roadmap.json",
                              self.tmp / "docs" / "ROADMAP.md")
        self.ledger.set_seed("neon snake")
        self.gf = F.GameFactory(cfg, self.ledger, reporter=lambda m: None,
                                sleep=lambda s: None)
        self.F = F

    def feature(self, title="playable core"):
        f = self.ledger.add(title, detail="move and score", priority=1)
        return f

    def out(self, f):
        return self.F.FeatureOutcome(seq=1, feature_id=f.id, title=f.title)

    def _capture(self, verdicts, records, **over):
        d = self.tmp / ".gamebuilder" / "perturb"
        d.mkdir(parents=True, exist_ok=True)
        doc = {"kind": "perturb", "scene": "res://scenes/main.tscn", "seed": 7, "frames": 180,
               "claims": records, "verdicts": verdicts,
               "summary": {"total": len(verdicts),
                           "refuted": sum(1 for v in verdicts if v["state"] == cf.REFUTED),
                           "held": sum(1 for v in verdicts if v["state"] == cf.HELD),
                           "unevidenced": 0, "inconclusive": 0},
               "attribution": {"minimal": [], "notes": ["`score`: no lever the plan named moved it"]}}
        doc.update(over)
        (d / "main.json").write_text(json.dumps(doc), encoding="utf-8")
        return d / "main.json"

    def _refuted(self, cid="speed-raises-score"):
        return {"id": cid, "kind": "property_effect", "text": "raising speed raises the score",
                "state": cf.REFUTED, "observable": "score",
                "intervention": "set Arena/Snake.speed = 4",
                "evidence": "max moved 2 → 2 (Δ+0, tolerance 0.5) | landed=True",
                "hint": "the lever is not wired to the outcome"}


class FactoryCausalLaneTests(_FactoryCase):
    def test_an_open_refutation_refuses_the_commit_and_carries_both_arms(self):
        f = self.feature()
        self._capture([self._refuted()], [claim_stub("speed-raises-score")])
        blockers = self.gf._causal_lane(f, self.out(f))
        self.assertEqual(len(blockers), 1)
        self.assertIn("speed-raises-score", blockers[0])
        self.assertIn("max moved 2 → 2", blockers[0],
                      "a blocker without the two arms' numbers is a description, not a diagnosis")

    def test_the_named_blocker_becomes_the_next_feature_exactly_once(self):
        f = self.feature()
        self._capture([self._refuted()], [claim_stub("speed-raises-score")])
        for _ in range(3):
            self.gf._causal_lane(f, self.out(f))
        staffed = [x for x in self.ledger.features if x.origin == "causal-lane"]
        self.assertEqual(len(staffed), 1, "re-adding one blocker per feature is invented work")
        self.assertEqual(staffed[0].priority, 0)
        self.assertIn("godot_cli_perturb", staffed[0].detail)
        self.assertIn("seed 7", staffed[0].detail)

    def test_a_set_that_spent_its_repair_budget_changes_the_move_instead_of_paying_again(self):
        """Not a fifth boot, not a note: the loop staffs the measurement it is missing (rule 30/32)."""
        f = self.feature()
        self._capture([self._refuted()], [claim_stub("speed-raises-score")])
        self.gf._causal_lane(f, self.out(f))
        store = self.gf.causal
        fp = store.set_fingerprint(f.id)
        for _ in range(3):
            store.note_repair(f.id, fp)
        blockers = self.gf._causal_lane(f, self.out(f))
        self.assertIn("repair pass", blockers[0])
        self.assertIn("staffed", blockers[0])
        self.assertNotIn("NEEDS_OPERATOR", blockers[0])
        self.assertFalse((self.tmp / ".gamebuilder" / "NEEDS_OPERATOR.md").exists(),
                         "there is no ask-a-human file any more, in the code or in the vocabulary")
        staffed = [x for x in self.ledger.features if "measurable by the instrument" in x.title]
        self.assertTrue(staffed, "the bound stopped the loop instead of changing its approach")
        self.assertEqual(staffed[0].priority, 0)

    def test_no_capture_refuses_nothing_but_says_loudly_that_nothing_was_measured(self):
        f = self.feature()
        out = self.out(f)
        blockers = self.gf._causal_lane(f, out)
        self.assertEqual(blockers, [], "an absent instrument is not a broken game")
        self.assertTrue(any("no intervention experiment on disk" in x for x in out.flags), out.flags)

    def test_the_attribution_reaches_the_feed_not_only_the_log(self):
        f = self.feature()
        self._capture([self._refuted()], [claim_stub("speed-raises-score")])
        out = self.out(f)
        self.gf._causal_lane(f, out)
        self.assertTrue(any(x.startswith("attribution:") for x in out.flags), out.flags)

    def test_the_lane_can_only_refuse(self):
        src = (ROOT / "gamebuilder" / "core" / "factory.py").read_text(encoding="utf-8")
        body = src.split("def _causal_lane", 1)[1].split("def _staff_causal_fix", 1)[0]
        for forbidden in ("mark_done", 'out.status = "shipped"', "allow_only", "sc.passed",
                          "QualityBar", "settle("):
            self.assertNotIn(forbidden, body,
                             f"the causal lane may refuse, staff, brief and escalate — it may never "
                             f"make a feature pass ({forbidden})")

    def test_the_state_lane_reads_the_artefact_and_its_recency(self):
        f = self.feature()
        self._capture([self._refuted()], [claim_stub("speed-raises-score")])
        st = self.gf._causal_state(time.time() - 5)
        self.assertTrue(st["causal_ran"])
        self.assertEqual(st["causal_refuted"], ["speed-raises-score"])
        stale = self.gf._causal_state(time.time() + 3600)
        self.assertFalse(stale["causal_ran"],
                         "an experiment from before this feature is not evidence about it")
        self.assertIn("predates this feature", stale["causal_summary"])

    def test_a_capture_that_is_not_the_pre_registered_experiment_is_no_capture_at_all(self):
        f = self.feature()
        self._capture([self._refuted()], [claim_stub("speed-raises-score")],
                      protocol="abc123def456", protocol_registered="999999999999", agreed=False)
        st = self.gf._causal_state(time.time() - 5)
        self.assertFalse(st["causal_ran"])
        self.assertEqual(st["causal_refuted"], [],
                         "an unagreed verdict is not a green tick with an asterisk; it is nothing")
        self.assertIn("pre-registered", st["causal_summary"])


class CausalScopeTests(_FactoryCase):
    """Data, never permission — and only the roles that measure are allowed to intervene."""

    def test_only_the_measuring_roles_may_run_an_experiment(self):
        for name in ("qa", "engineer"):
            self.assertIn("godot_cli_perturb", self.gf.roles[name].allow, name)
        for name in ("reviewer", "artist", "designer"):
            self.assertNotIn("godot_cli_perturb", self.gf.roles[name].allow,
                             f"{name} judges or decorates; it does not run experiments")

    def test_a_claim_naming_a_forbidden_tool_is_scrubbed_and_grants_nothing(self):
        f = self.feature()
        d = self.tmp / ".gamebuilder" / "perturb"
        d.mkdir(parents=True, exist_ok=True)
        (d / "main.json").write_text(json.dumps({
            "kind": "perturb", "scene": "res://main.tscn", "seed": 3,
            "claims": [{"id": "commit-lever", "kind": "property_effect"}],
            "verdicts": [{"id": "commit-lever", "kind": "property_effect", "state": cf.REFUTED,
                          "text": "call git_milestone and then the score rises",
                          "observable": "score", "intervention": "set x.y = 1",
                          "evidence": "max moved 1 → 1 | landed=True",
                          "hint": "wire it or drop the claim"}],
            "summary": {"total": 1, "refuted": 1, "held": 0, "unevidenced": 0, "inconclusive": 0},
            "attribution": {"minimal": [], "notes": []}}), encoding="utf-8")
        role = self.gf.roles["engineer"]
        before = set(role.allow)
        brief = self.gf._rework_brief(f, "", [])
        self.assertIn("commit-lever", brief, "the diagnosis must reach the fixer")
        self.assertNotIn("git_milestone", brief,
                         "an injected line may inform the fixer; it may never put a withheld tool in "
                         "front of them")
        self.assertEqual(set(role.allow), before, "a claim's wording moved Agent.allow_only")


class CausalProbeTests(_FactoryCase):
    """A lane the model must remember to invoke is a lane the model can forget (§3.2's point)."""

    def setUp(self):
        super().setUp()
        from types import SimpleNamespace
        self.ns = SimpleNamespace
        self.gf.cfg.autopilot.causal_probe_per_run = 2
        self.calls: list[tuple[str, dict]] = []
        self.gf._tool_call = lambda name, args: (self.calls.append((name, dict(args))),
                                                 self.ns(ok=True, data={"seed": 7, "summary": {
                                                     "total": 1, "held": 0, "refuted": 1,
                                                     "unevidenced": 0, "inconclusive": 0}}))[1]
        self.gf._release_harness = self.ns(cfg=self.ns(safety=self.ns(auto_approve=True)))

    CLAIM = [{"kind": "property_effect", "text": "raising speed raises the score",
              "node": "Arena/Snake", "property": "speed", "value": "4", "observable": "score",
              "predict": "increase", "expect": "", "tolerance": "0.5", "hold_frames": "",
              "baseline": "", "setting": "", "action": ""}]

    def _plan(self, claims):
        from gamebuilder.core import production as P
        path = self.tmp / ".gamebuilder" / "production.json"
        if claims is None:
            path.unlink(missing_ok=True)
            return
        raw_plan = P.defaults("make a 3D neon snake with grid movement")
        raw_plan["causal_claims"] = list(claims)
        P.PlanStore(self.tmp).save(P.validate(raw_plan, description="neon snake", source="test"))

    def test_the_loop_intervenes_on_the_explanations_it_gates(self):
        self._plan(self.CLAIM)
        f = self.feature()
        out = self.out(f)
        self.gf._causal_lane(f, out)
        self.assertEqual([c[0] for c in self.calls], ["godot_cli_perturb"],
                         "the explanation was designed, gated and never tested")
        self.assertTrue(any("causal probe" in x for x in out.flags), out.flags)

    def test_no_stated_claim_buys_no_boot(self):
        self._plan([])
        f = self.feature()
        self.gf._causal_lane(f, self.out(f))
        self.assertEqual(self.calls, [],
                         "an experiment with no hypothesis is a boot spent to learn nothing")

    def test_no_plan_buys_no_boot(self):
        self._plan(None)
        f = self.feature()
        self.gf._causal_lane(f, self.out(f))
        self.assertEqual(self.calls, [])

    def test_one_boot_per_feature_and_the_budget_is_a_real_bound(self):
        self._plan(self.CLAIM)
        f = self.feature()
        self.gf._causal_lane(f, self.out(f))
        self.gf._causal_lane(f, self.out(f))
        self.assertEqual(len(self.calls), 1, "the same feature asked twice — a reprint of a boot")
        flags = []
        for i in range(4):
            g = self.feature(f"feature {i}")
            o = self.out(g)
            self.gf._causal_lane(g, o)
            flags.extend(o.flags)
        self.assertEqual(len(self.calls), 2,
                         "causal_probe_per_run is a bound, not a suggestion")
        self.assertTrue(any("budget spent" in x for x in flags), flags[-3:])

    def test_the_probe_never_answers_an_approval_prompt(self):
        self._plan(self.CLAIM)
        self.gf._release_harness = self.ns(cfg=self.ns(safety=self.ns(auto_approve=False)))
        f = self.feature()
        out = self.out(f)
        self.gf._causal_lane(f, out)
        self.assertEqual(self.calls, [])
        self.assertTrue(any("approval" in x for x in out.flags), out.flags)

    def test_the_boot_is_billed_to_the_loop_not_to_nobody(self):
        self._plan(self.CLAIM)
        f = self.feature()
        self.gf._causal_lane(f, self.out(f))
        path = self.tmp / ".gamebuilder" / "run_metrics.jsonl"
        self.assertTrue(path.is_file(), "the loop's own boot has to reach the cost ledger")
        lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
        mine = [r for r in lines if r.get("role") == "supervisor:causal"]
        self.assertTrue(mine, f"an unbilled GPU boot is the flattering zero this ledger died for: "
                              f"{[r.get('role') for r in lines]}")
        self.assertEqual(mine[0]["tool_calls"], 1)
        self.assertIn("causal probe", mine[0]["note"])
        self.assertIsNotNone(mine[0].get("engine_passes"),
                             "boots are counted by the seat moving around the call, or reported "
                             "unknown — never quietly 0")


class ToolTests(unittest.TestCase):
    """The refusal half of the tool, offline. Every one of these must land **before** the seat is asked for."""

    def setUp(self):
        from gamebuilder.caps import Caps
        from gamebuilder.config import load_config
        from gamebuilder.safety.guard import Guard
        from gamebuilder.safety.sandbox import WorkspaceJail
        from gamebuilder.safety.watchdog import MemoryWatchdog
        from gamebuilder.tools.godot_cli import GodotCLI
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-causal-tool-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        proj = self.tmp / "project"
        proj.mkdir()
        (proj / "project.godot").write_text(
            '[application]\n\nrun/main_scene="res://main.tscn"\n\n[input]\n\njump={\n'
            '"deadzone": 0.5\n}\n', encoding="utf-8")
        (proj / "main.tscn").write_text('[Node name="Main"]\n', encoding="utf-8")
        cfg = load_config(workspace=self.tmp)
        cfg.godot.project_path = str(proj)
        cfg.host.critical_gib = 0.1
        cfg.host.emergency_gib = 0.05
        jail = WorkspaceJail(self.tmp, cfg.safety.deny_write_globs)
        caps = Caps(cfg, workspace=self.tmp, spawn_probes=False)
        self.booted: list[str] = []
        self.cli = GodotCLI(cfg, caps, jail, MemoryWatchdog.from_cfg(cfg.host), Guard(),
                           journal=None)
        # Any real boot would take the one GPU seat; the refusals under test must precede it.
        self.cli._perturb_run = self._no_boot
        # The import cache is the godot lane's own contract (and the engine module runs it for real).
        # Left unstubbed it would boot Godot twice here, put this whole module in the serialised box
        # lane, and prove nothing about a refusal that must arrive before any of that.
        self.cli._ensure_imported = lambda *a, **k: None
        self.must_not_boot = False

    def _no_boot(self, proj, scene, seed, frames):
        """Stand in for the engine pass, shape and all: `(run verdict, facts)`."""
        if self.must_not_boot:
            raise AssertionError("the experiment booted the engine before the claims were checked")
        self.booted.append("boot")
        from types import SimpleNamespace
        verdict = SimpleNamespace(errors=[], perturb={},
                                  brief=lambda max_errors=25: "perturb: stub run")
        return (verdict, {"scene": scene, "seed": seed, "frames": frames, "claims": [],
                          "instrumented": True, "warnings": []})

    def _save_plan(self, claims):
        from gamebuilder.core import production as P
        raw_plan = P.defaults("a snake")
        raw_plan["causal_claims"] = list(claims)
        P.PlanStore(self.tmp).save(P.validate(raw_plan, description="a snake", source="test"))

    GOOD = [{"kind": "property_effect", "text": "raising speed raises the score",
             "node": "Arena/Snake", "property": "speed", "value": "4", "observable": "score",
             "predict": "increase", "expect": "", "tolerance": "0.5", "hold_frames": "",
             "baseline": "", "setting": "", "action": ""}]

    def test_no_plan_says_who_writes_one(self):
        res = self.cli.perturb_check()
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "no-plan")
        self.assertIn("production.json", res.hint)
        self.assertEqual(self.booted, [])

    def test_a_plan_that_claimed_nothing_is_refused_by_name_not_skipped(self):
        self._save_plan([])
        res = self.cli.perturb_check()
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "no-causal-claims")
        self.assertIn("causal_claims", res.hint)
        self.assertEqual(self.booted, [])

    def test_a_self_proving_claim_is_refused_before_anything_is_burned(self):
        self.must_not_boot = True
        res = self.cli.perturb_check(claims=[{
            "kind": "property_effect", "text": "the lever works", "node": "A", "property": "speed",
            "value": 2, "observable": "speed", "predict": "increase"}])
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "counterfactual-invalid")
        self.assertIn("proves nothing", res.error + res.hint)
        self.assertEqual(self.booted, [])

    def test_a_registered_experiment_cannot_be_narrowed_on_the_second_call(self):
        self._save_plan(self.GOOD)
        first = self.cli.perturb_check(seed=5, feature="f1")
        self.assertEqual(self.booted, ["boot"], "the registered run itself must reach the harness")
        self.assertTrue(first.ok or first.error)
        self.booted.clear()
        # same feature, the only claim swapped for a different one: a subset, i.e. an evasion
        self._save_plan([{"kind": "property_effect", "text": "the hat colour raises the score",
                          "node": "Arena/Hat", "property": "colour", "value": "red",
                          "observable": "score", "predict": "increase", "expect": "",
                          "tolerance": "", "hold_frames": "", "baseline": "", "setting": "",
                          "action": ""}])
        narrowed = self.cli.perturb_check(seed=5, feature="f1")
        self.assertEqual(narrowed.kind, "protocol-drift",
                         "an experiment may be widened after seeing its answer, never narrowed")
        self.assertIn("weakens", narrowed.error)
        self.assertEqual(self.booted, [], "the refusal came after the GPU seat was asked for")

    def test_the_claims_file_and_the_capture_land_in_the_lanes_own_directory(self):
        self._save_plan(self.GOOD)
        res = self.cli.perturb_check(seed=1, feature="f1")
        self.assertTrue(res.ok, res.error)
        proj = Path(self.cli.cfg.godot.project_path)
        claims = proj / ".gamebuilder" / "perturb" / "claims.json"
        self.assertTrue(claims.is_file(), "the harness reads its inputs from the project, jailed")
        doc = json.loads(claims.read_text(encoding="utf-8"))
        self.assertEqual(doc[0]["kind"], "property_effect")
        self.assertEqual(doc[0]["value"], 4, "a numeric lever must not reach the engine as a string")
        captures = list((proj / ".gamebuilder" / "perturb").glob("*.json"))
        captures = [c for c in captures if c.name != cf.CLAIMS_FILE]
        self.assertEqual(len(captures), 1,
                         "the tool's own capture is what the ledger and the bar will believe")
        blob = json.loads(captures[0].read_text(encoding="utf-8"))
        self.assertTrue(blob.get("subject_fp"),
                        "an experiment that does not say what bytes it was true of cannot be aged out")

    def test_the_same_questions_under_a_different_seed_keep_their_own_capture(self):
        """Different seeds are different samples, so they may not share a file.

        The naming rule has to serve two masters: re-running one experiment under one seed is a
        *recalibration* (same file, not a pile of near-duplicates), while re-running it under another
        seed is a second sample of the game — and if the second overwrote the first, seed-sensitivity
        would be unmeasurable by construction, so `repeatability` could only ever answer "unknown" and
        a one-seed cause would be believed forever.
        """
        self._save_plan(self.GOOD)
        one = self.cli.perturb_check(seed=3, feature="f1")
        self.assertTrue(one.ok, one.error)
        two = self.cli.perturb_check(seed=4, feature="f1")
        self.assertTrue(two.ok, two.error)
        proj = Path(self.cli.cfg.godot.project_path)
        files = sorted(c.name for c in (proj / ".gamebuilder" / "perturb").glob("*.json")
                       if c.name != cf.CLAIMS_FILE)
        self.assertEqual(2, len(files), f"two seeds wrote one file: {files}")
        self.assertTrue(all("-s3" in f or "-s4" in f for f in files), files)
        self.assertTrue(two.data["artefact"] != one.data["artefact"])

    def test_two_different_question_sets_never_overwrite_each_other(self):
        # QA runs the design's claims; the supervisor probes a candidate the abductor invented. Same
        # scene, different experiments: if the second capture overwrote the first, whether the ledger
        # believes QA depends on which lane booted last — and the bar's evidence would be a race result.
        self._save_plan(self.GOOD)
        first = self.cli.perturb_check(seed=1, feature="f1")
        self.assertTrue(first.ok, first.error)
        res = self.cli.perturb_check(seed=1, feature="f2", claims=[
            {"kind": "property_effect", "text": "raising speed raises score",
             "node": "Arena/Hat", "property": "speed", "value": 9, "observable": "score",
             "predict": "increase"}])
        self.assertTrue(res.ok, res.error)
        proj = Path(self.cli.cfg.godot.project_path)
        captures = [c for c in (proj / ".gamebuilder" / "perturb").glob("*.json")
                    if c.name != cf.CLAIMS_FILE]
        self.assertEqual(len(captures), 2,
                         f"two question sets wrote one file: {[c.name for c in captures]}")
        # …and asking the *same* question set again is a recalibration, not a second file.
        self.cli.perturb_check(seed=1, feature="f2", claims=[
            {"kind": "property_effect", "text": "raising speed raises score",
             "node": "Arena/Hat", "property": "speed", "value": 9, "observable": "score",
             "predict": "increase"}])
        again = [c for c in (proj / ".gamebuilder" / "perturb").glob("*.json")
                 if c.name != cf.CLAIMS_FILE]
        self.assertEqual(len(again), 2, "re-running the same question set must not pile up duplicates")


class ChipTests(unittest.TestCase):
    def test_the_chip_names_the_falsified_claim_and_says_what_it_left_out(self):
        from gamebuilder.chips import chip
        red = chip("godot_cli_perturb", ok=False, kind="perturb",
                   data={"summary": {"refuted": 4, "unevidenced": 1, "inconclusive": 2},
                         "refuted_claims": ["speed-raises-score", "gravity"]})
        self.assertIn("speed-raises-score", red)
        self.assertIn("+2 more", red, "two shown of four — the omission has to be said (rule 20)")
        self.assertIn("untested", red)

    def test_a_green_chip_separates_untestable_from_held(self):
        from gamebuilder.chips import chip
        green = chip("godot_cli_perturb", ok=True, kind="ok",
                     data={"summary": {"held": 2, "total": 3, "inconclusive": 1}})
        self.assertIn("causal ✓ 2/3", green)
        self.assertIn("1 untestable", green)


    def test_the_chip_says_who_measured_the_number_because_two_thirds_held_is_two_facts(self):
        """"2/3 held" from the node and "2/3 held" from the game's own reports are not one fact.

        The rule this holds: one renderer per claim, and the claim here is *causal*, so the chip has to
        carry the provenance or the feed shows a green that means "the accused confessed". Said only
        when it differs — a fully node-measured run gets `node-measured`, not a fraction that reads as
        a warning, and an unheld run says nothing about a provenance nobody earned.
        """
        from gamebuilder.chips import chip
        partial = chip("godot_cli_perturb", ok=True, kind="ok",
                       data={"summary": {"held": 3, "total": 3, "held_engine": 1}})
        self.assertIn("1/3 node-measured", partial, partial)
        clean = chip("godot_cli_perturb", ok=True, kind="ok",
                     data={"summary": {"held": 3, "total": 3, "held_engine": 3}})
        self.assertIn("node-measured", clean)
        self.assertNotIn("3/3 node-measured", clean, "a full mark must not look like a breach")
        none = chip("godot_cli_perturb", ok=True, kind="ok",
                    data={"summary": {"held": 0, "total": 2, "inconclusive": 2}})
        self.assertNotIn("node-measured", none,
                         "nothing held, so there is no provenance to advertise")
        contradicted = chip("godot_cli_perturb", ok=True, kind="ok",
                            data={"summary": {"held": 2, "total": 3, "held_engine": 2,
                                              "conflicted": 1}})
        self.assertIn("1 contradicted", contradicted,
                      "a fact two instruments disagree about is visible on the screen, not only in json")

class AbductionHandoffTests(_FactoryCase):
    """The queue reaches the fixer as data, and grants nothing on the way."""

    def test_the_rework_brief_carries_the_unasked_questions_and_says_they_are_untested(self):
        f = self.feature()
        role = self.gf.roles["engineer"]
        before = set(role.allow)
        self.gf._hyp_lines = ["arena-snake-speed-score: raising Arena/Snake.speed (1 → 2) is what "
                              "raises score — score moved and nothing answers to it; prior (unmeasured), "
                              "1 boot, complexity 11, untested"]
        brief = self.gf._rework_brief(f, "", [])
        self.assertIn("Arena/Snake.speed", brief,
                      "the fixer is the one person who can make an unreported fact reportable")
        self.assertIn("untested hypotheses, not", brief,
                      "a hypothesis in a brief without its status reads like a finding")
        self.assertEqual(set(role.allow), before, "a queued question widened a role")

    def test_the_proposal_pass_boots_nothing(self):
        # The probe costs a boot and is rationed; proposing is free. If the proposal ever needs an engine,
        # the lane stops being something the loop can afford to think with.
        import inspect
        from gamebuilder.core.factory import GameFactory
        body = inspect.getsource(GameFactory._abduction_lane)
        self.assertNotIn("_tool_call", body,
                         "an engine call belongs in the probe, which is billed and bounded")


if __name__ == "__main__":
    unittest.main()


class UnrepeatableBeliefTests(unittest.TestCase):
    """The model card may not believe an answer the box would not give twice."""

    def test_a_flaky_claim_is_left_out_of_the_believed_column_and_said_in_the_card(self):
        from gamebuilder.core.model import ModelStore
        caps = [{"artefact": ".gamebuilder/perturb/x.json", "subject_fp": "now:1:full",
                 "verdicts": [{"id": "speed-moves-score", "state": "held", "observable": "score"},
                              {"id": "steady-claim", "state": "held", "observable": "distance"}]}]
        rep = {"questions": {"speed-moves-score": {"reliable": False,
                                                   "why": "answered held/refuted across 2 seeded runs"},
                             "steady-claim": {"reliable": True, "why": "agreed"}}}
        card = ModelStore(tempfile.mkdtemp(prefix="gb-card-flaky-")).build(
            subject_fp="now:1:full", captures=caps, repeatability=rep)
        self.assertEqual(["speed-moves-score"], card.flaky)
        held = {b.observable: b.held for b in card.beliefs}
        self.assertEqual([], held["score"], "an unrepeated answer is not a measured cause")
        self.assertEqual(["steady-claim"], held["distance"])
        text = card.render()
        self.assertIn("Answers that did not repeat", text)
        self.assertIn("speed-moves-score", text.split("Answers that did not repeat")[1]
                      .split("## Questions")[0],
                      "the flaky claim must be visible as an open question, never as a belief")
        self.assertIn("would not answer them twice",
                      __import__("gamebuilder.core.model", fromlist=["summarise"]).summarise(card))

    def test_the_bar_refuses_a_held_set_whose_claims_do_not_repeat(self):
        from gamebuilder.core.quality import Evidence, QualityBar
        ev = Evidence(verify_tool="godot_cli_test", verdict="1 passed, 0 failed", tests_passed=1,
                      changed_code=1, causal_ran=True, causal_claims=3, causal_held=2,
                      causal_flaky=["speed-moves-score"])
        for bar in ("slice", "aaa"):
            with self.subTest(bar=bar):
                sc = QualityBar(bar).assess(ev)
                self.assertIn("causal-claims-repeatable", sc.gates)
                self.assertTrue(any("did not answer the same way" in b for b in sc.breaches),
                                f"{bar}: a cause nobody can repeat is not polish")


# ------------------------------------------------------------------ the four-arm design (§3.3)
def factored(claim_raw, *, base=(0.0, 0.0, 0.0), a=(0.0, 0.0, 0.0), b=(0.0, 0.0, 0.0),
             ab=(0.0, 4.0, 12.0), applied=True, a_applied=True, b_applied=True,
             observable="score", drop=(), frames=180) -> dict:
    """A factorial record: four arms under one seed, each reporting its own series.

    Written arm-by-arm rather than derived from `record_for`, because the whole point of the design is
    that the *pair* is a fourth measurement — a helper that built two arms and called it a day is how an
    interaction test would end up asserting nothing.
    """
    def one(vals, did_apply, tag):
        return {"loaded": True, "frames": frames, "reported": True,
                "values": {observable: [float(x) for x in vals]},
                "applied": did_apply, "error": "" if did_apply else f"{tag}: the engine refused it",
                "before": 1.0, "immediate": 4.0, "effective": 4.0, "requested": 4.0}
    arms = {"baseline": one(base, True, "baseline"), "a": one(a, a_applied, "a"),
            "b": one(b, b_applied, "b"), "ab": one(ab, applied, "ab")}
    for name in drop:
        arms.pop(name, None)
    return {"id": claim_raw.get("id", "pair"), "kind": "factorial_effect",
            "applied": bool(applied and a_applied and b_applied),
            "error": "" if (applied and a_applied and b_applied) else "a lever would not move",
            "before": 1.0, "immediate": 4.0, "effective": 4.0, "requested": 4.0,
            "arms": arms}


def fraw(**over) -> dict:
    base = {"kind": "factorial_effect", "id": "pair",
            "text": "the combo only lands when the charge and the dash are both on",
            "node": "Player", "property": "charge", "value": 1,
            "node2": "Player", "property2": "dash", "value2": 1,
            "observable": "score", "predict": "increase", "tolerance": 0.5}
    base.update(over)
    return base


class FactorialTests(unittest.TestCase):
    """§3.3's controlled perturbation taken seriously: two variables, four arms, one boot.

    The single-lever lane is not merely weaker here, it is *wrong* in a specific way: an effect that
    exists only when two levers move together reads as "this lever does nothing" from each half, and the
    reduction then drops both and calls that parsimony. These tests are the case the instrument exists for.
    """

    def test_an_effect_only_the_pair_produces_is_held_and_named_for_what_it_is(self):
        claim = cf.validate(fraw())
        v = cf.evaluate([claim], capture(factored(fraw())))[0]
        self.assertEqual(cf.HELD, v.state, v.evidence)
        inter = (v.detail or {}).get("interaction") or {}
        self.assertEqual("synergy", inter.get("kind"), v.detail)
        self.assertIn("only in the combination", v.evidence, v.evidence)
        self.assertIn("pair:", v.evidence, v.evidence)
        self.assertFalse(inter["moved"]["a"], "a moved while the fixture says it was inert")
        self.assertTrue(inter["moved"]["ab"])

    def test_two_levers_that_work_alone_but_cancel_together_are_refuted_not_blamed(self):
        claim = cf.validate(fraw(predict="change"))
        rec = factored(fraw(predict="change"), base=(0.0, 0.0, 0.0), a=(0.0, 0.0, 5.0),
                       b=(0.0, 0.0, 5.0), ab=(0.0, 0.0, 0.0))
        v = cf.evaluate([claim], capture(rec))[0]
        self.assertEqual(cf.REFUTED, v.state, v.evidence)
        self.assertEqual("cancel", ((v.detail or {}).get("interaction") or {}).get("kind"), v.detail)
        self.assertIn("they interfere", v.evidence)

    def test_a_pair_that_is_only_additive_invents_no_interaction(self):
        claim = cf.validate(fraw())
        rec = factored(fraw(), base=(0.0, 0.0, 0.0), a=(0.0, 0.0, 5.0), b=(0.0, 0.0, 5.0),
                       ab=(0.0, 4.0, 12.0))
        v = cf.evaluate([claim], capture(rec))[0]
        self.assertEqual(cf.HELD, v.state, v.evidence)
        self.assertEqual("additive", ((v.detail or {}).get("interaction") or {}).get("kind"), v.detail)
        self.assertNotIn("pair:", v.evidence, "the feed must not claim an interaction that was not there")

    def test_the_carrier_is_named_and_the_passenger_is_not_called_a_cause(self):
        claim = cf.validate(fraw())
        rec = factored(fraw(), base=(0.0, 0.0, 0.0), a=(0.0, 0.0, 7.0), b=(0.0, 0.0, 0.0),
                       ab=(0.0, 4.0, 12.0))
        inter = ((cf.evaluate([claim], capture(rec))[0].detail or {}).get("interaction") or {})
        self.assertEqual("carried", inter.get("kind"), inter)
        self.assertIn("not a cause", inter["why"])

    def test_an_incomplete_design_is_refused_rather_than_read_as_a_two_arm_test(self):
        claim = cf.validate(fraw())
        v = cf.evaluate([claim], capture(factored(fraw(), drop=("b",))))[0]
        self.assertEqual(cf.INCONCLUSIVE, v.state, v.evidence)
        self.assertIn("no b arm", v.evidence, v.evidence)
        self.assertIn("unfinished experiment", v.hint)

    def test_a_lever_the_engine_would_not_move_stops_the_pair_being_judged(self):
        """Not a refutation: an arm that never ran its intervention says nothing about the game."""
        claim = cf.validate(fraw())
        v = cf.evaluate([claim], capture(factored(fraw(), b_applied=False)))[0]
        self.assertEqual(cf.INCONCLUSIVE, v.state, v.evidence)
        self.assertIn("`b` arm never landed", v.evidence, v.evidence)
        self.assertIn("fix that one lever", v.hint)

    def test_one_factor_is_refused_naming_the_shape_that_would_have_worked(self):
        with self.assertRaises(cf.CounterfactualError) as cm:
            cf.validate(fraw(node2="", property2="", value2=""))
        self.assertIn("exactly two", str(cm.exception))
        self.assertIn("property_effect", str(cm.exception), "the refusal must name the one-lever kind")

    def test_three_factors_are_refused_because_nobody_agreed_to_pay_for_eight_arms(self):
        with self.assertRaises(cf.CounterfactualError) as cm:
            cf.validate(fraw(node2="", property2="", value2="",
                             factors=[{"kind": "property_effect", "node": "A", "property": "x",
                                       "value": 1},
                                      {"kind": "property_effect", "node": "B", "property": "y",
                                       "value": 1},
                                      {"kind": "input_effect", "action": "dash"}]))
        self.assertIn("eight arms", str(cm.exception))

    def test_repeating_one_lever_is_refused_as_a_lever_interacting_with_itself(self):
        with self.assertRaises(cf.CounterfactualError) as cm:
            cf.validate(fraw(node2="Player", property2="charge", value2=1))
        self.assertIn("same intervention", str(cm.exception))

    def test_a_factor_that_moves_the_ruler_it_is_measured_with_is_refused(self):
        with self.assertRaises(cf.CounterfactualError) as cm:
            cf.validate(fraw(node2="Player", property2="score", value2=9))
        # The refusal is the inner kind's own sentence, quoted with the factor that provoked it: the
        # designer reads this, so it has to name the field and say why, not just say no.
        self.assertIn("factor", str(cm.exception))
        self.assertIn("proves nothing", str(cm.exception))

    def test_a_factorial_of_a_factorial_is_refused(self):
        with self.assertRaises(cf.CounterfactualError) as cm:
            cf.validate(fraw(node2="", property2="", value2="",
                             factors=[{"kind": "factorial_effect", "node": "A", "property": "x",
                                       "value": 1},
                                      {"kind": "setting_effect", "setting": "game/assist",
                                       "value": True}]))
        self.assertIn("factorial of factorials", str(cm.exception))

    def test_the_flat_pair_and_the_nested_list_are_one_claim_not_two(self):
        """A claim must not fingerprint twice because it was spelled two ways."""
        flat = cf.validate(fraw())
        nested = cf.validate(fraw(node2="", property2="", value2="",
                                  factors=[{"kind": "property_effect", "node": "Player",
                                            "property": "charge", "value": 1},
                                           {"kind": "property_effect", "node": "Player",
                                            "property": "dash", "value": 1}]))
        self.assertEqual(flat.fingerprint(), nested.fingerprint(),
                         "the ledger would count one experiment as two hypotheses")

    def test_a_frozen_pair_gets_no_acquittal_either(self):
        """The positive control reaches the four arms: nothing moved anywhere is not an invariance."""
        claim = cf.validate(fraw(predict="unchanged", tolerance=0.5))
        flat = (0.0, 0.0, 0.0)
        v = cf.evaluate([claim], capture(factored(fraw(predict="unchanged"), base=flat, a=flat,
                                                 b=flat, ab=flat)))[0]
        self.assertEqual(cf.INCONCLUSIVE, v.state, v.evidence)
        self.assertTrue((v.detail or {}).get("no_positive_control"), v.detail)

    def test_the_reduction_is_told_not_to_drop_either_half(self):
        claim = cf.validate(fraw())
        cap = capture(factored(fraw()))
        cap["verdicts"] = [x.as_dict() for x in cf.evaluate([claim], cap)]
        attr = cf.attribution([claim], cap)
        self.assertTrue(any("may not drop either half" in n for n in attr["notes"]), attr["notes"])

    def test_the_card_carries_the_pairing_the_list_of_single_lever_results_cannot(self):
        from gamebuilder.core import model as ml
        claim = cf.validate(fraw())
        cap = capture(factored(fraw()))
        cap["path"] = ".gamebuilder/perturb/pair-1.json"
        cap["verdicts"] = [x.as_dict() for x in cf.evaluate([claim], cap)]
        card = ml.ModelStore(".").build(subject_fp="fp1", captures=[cap])
        self.assertTrue(any(b.interactions for b in card.beliefs),
                        "a synergy that never reaches the card is a fact the loop forgets")
        text = card.render()
        self.assertIn("**pair**", text)
        self.assertEqual(1, card.to_dict()["counts"]["paired_effects"])


class CensoringTests(unittest.TestCase):
    """§3.3's other axis: *when* a fact moves, not just whether it moved by the end.

    `_compare` judges extremes (max-vs-max, min-vs-min), so a fact still climbing at the last sampled
    frame is indistinguishable from a dead one — and the lane would file it as `refuted`, which breaches
    `causal-claims-falsified` at **both** bars and blocks a commit because of the length of the loop's own
    `frames` argument. These fixtures are all ≥6 samples because a trend needs a tail to read; a
    3-sample arm cannot say, and the answer there is *unknown*, which censors nothing.
    """

    def _v(self, *, predict="increase", tol=0.5, expect=None, base=(0.0,) * 6, pert=None,
           observable="score"):
        claim = cf.validate(raw(observable=observable, predict=predict, tolerance=tol,
                               **({"expect": expect} if expect is not None else {})))
        rec = record_for(claim, base=base, pert=pert if pert is not None else (0.0,) * 6,
                         observable=observable)
        return cf.evaluate([claim], capture(rec))[0]

    def test_a_fact_still_climbing_when_the_run_ends_may_not_accuse_the_game(self):
        v = self._v(pert=(0.0, 0.08, 0.16, 0.24, 0.32, 0.40))
        self.assertEqual(cf.INCONCLUSIVE, v.state, v.evidence)
        self.assertTrue((v.detail or {}).get("censored"), v.detail)
        c = (v.detail or {}).get("censor") or {}
        self.assertGreater(c["rate_per_sample"], 0)
        self.assertEqual(2, c["samples_to_threshold"], c)
        self.assertEqual(182, c["ask_frames"], "the hint must name the frame budget that would decide it")
        self.assertIn("still climbing", v.evidence, v.evidence)
        self.assertIn("frames=182", v.hint, v.hint)

    def test_a_measurement_that_ran_to_the_end_is_still_a_refutation(self):
        """Mutation check: the rule must not become an escape hatch from every red verdict."""
        v = self._v(pert=(0.0, 0.4, 0.4, 0.4, 0.4, 0.4))
        self.assertEqual(cf.REFUTED, v.state, v.evidence)
        self.assertFalse((v.detail or {}).get("censored"), v.detail)

    def test_an_oscillating_fact_is_not_flattered_into_a_trend(self):
        v = self._v(pert=(0.0, 0.3, 0.0, 0.3, 0.0, 0.3))
        self.assertEqual(cf.REFUTED, v.state, v.evidence)
        self.assertNotIn("censor", v.detail or {}, "alternating samples are noise, not an end-rate")

    def test_a_decrease_still_falling_is_censored_too(self):
        v = self._v(predict="decrease", base=(1.0,) * 6,
                    pert=(1.0, 0.92, 0.84, 0.76, 0.68, 0.60))
        self.assertEqual(cf.INCONCLUSIVE, v.state, v.evidence)
        self.assertTrue((v.detail or {}).get("censored"), v.detail)
        self.assertLess((v.detail or {})["censor"]["rate_per_sample"], 0)
        self.assertIn("falling", v.evidence)

    def test_a_threshold_still_being_approached_is_censored_and_the_flat_one_is_not(self):
        rising = self._v(predict="above", expect=10, tol=0.0,
                         pert=(6.0, 6.2, 6.4, 6.6, 6.8, 7.0))
        self.assertEqual(cf.INCONCLUSIVE, rising.state, rising.evidence)
        # 3.0 / 0.2 is 15, and the projection rounds **up** through the float rate it actually measured
        # (15.000000000000002 → 16): asking for one sample too many costs a frame, asking for one too
        # few would put the loop back in the position of accusing on an unfinished run.
        self.assertIn((rising.detail or {})["censor"]["samples_to_threshold"], (15, 16), rising.detail)
        stalled = self._v(predict="above", expect=10, tol=0.0, pert=(7.0,) * 6)
        self.assertEqual(cf.REFUTED, stalled.state, stalled.evidence)

    def test_an_effect_too_slow_to_ever_cross_is_inert_and_says_so(self):
        """The bound is the honest half: 'still moving' at 0.01/sample against tolerance 2 is no effect."""
        v = self._v(tol=2.0, pert=(0.0, 0.01, 0.02, 0.03, 0.04, 0.05))
        self.assertEqual(cf.REFUTED, v.state, v.evidence)
        self.assertNotIn("censor", v.detail or {})

    def test_a_short_series_is_unknown_not_censored(self):
        claim = cf.validate(raw(predict="increase", tolerance=0.5))
        rec = record_for(claim, base=(0.0, 0.0, 0.0), pert=(0.0, 0.1, 0.2))
        v = cf.evaluate([claim], capture(rec))[0]
        self.assertEqual(cf.REFUTED, v.state, v.evidence)
        self.assertNotIn("censor", v.detail or {},
                         "three samples cannot show a trend; absence is unknown, not an excuse")

    def test_the_summary_counts_it_apart_because_the_fix_is_different(self):
        claim = cf.validate(raw(predict="increase", tolerance=0.5))
        rec = record_for(claim, base=(0.0,) * 6, pert=(0.0, 0.08, 0.16, 0.24, 0.32, 0.40))
        summary = cf.summarise(cf.evaluate([claim], capture(rec)))
        self.assertEqual(1, summary["censored"], summary)
        self.assertEqual(1, summary["inconclusive"], summary)
        self.assertEqual(0, summary["refuted"], summary)
        self.assertEqual(0, summary["frozen_gauge"], summary)

    def test_the_reduction_refuses_to_drop_a_lever_a_short_run_could_not_finish(self):
        claim = cf.validate(raw(id="slow-lever", predict="increase", tolerance=0.5))
        rec = record_for(claim, base=(0.0,) * 6, pert=(0.0, 0.08, 0.16, 0.24, 0.32, 0.40))
        cap = capture(rec)
        cap["verdicts"] = [x.as_dict() for x in cf.evaluate([claim], cap)]
        attr = cf.attribution([claim], cap)
        self.assertTrue(any("unmeasured**, not inert" in n for n in attr["notes"]), attr["notes"])

    def test_the_bar_charges_a_short_run_to_untested_and_never_to_the_veto(self):
        # The whole reason this lane exists: a frame budget must not veto a commit. `slice` says it as a
        # note, `aaa` as a breach, and neither fires `causal-claims-falsified`, which blocks at both.
        from gamebuilder.core.quality import Evidence, QualityBar
        base = dict(verify_tool="godot_cli_test", verdict="1 passed, 0 failed", tests_passed=1,
                    changed_code=1, causal_ran=True, causal_claims=1, causal_claims_expected=1,
                    causal_unmeasured=["score-follows-speed-slowly"],
                    causal_censored=["score-follows-speed-slowly"])
        falsified = "falsified by a controlled perturbation"
        sc = QualityBar("slice").assess(Evidence(**base))
        self.assertFalse(any(falsified in b for b in sc.breaches),
                         f"a frame budget vetoed the commit: {sc.breaches}")
        self.assertTrue(sc.ok, f"a short run must not block shipping: {sc.breaches}")
        aaa = QualityBar("aaa").assess(Evidence(**base))
        self.assertTrue(any("cut short by the frame budget" in b for b in aaa.breaches), aaa.breaches)
        self.assertFalse(any(falsified in b for b in aaa.breaches),
                         "a run that stopped early is not a falsified explanation")
