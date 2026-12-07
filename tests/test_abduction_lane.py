"""The abductive lane (`core/abduction.py`) and the surviving model (`core/model.py`).

What is being guarded, in one line each:

* a proposal exists only because an **instrument** recorded something moving that nothing answers to —
  with nothing unexplained the lane proposes **nothing** (the wish-machine guard `core/generate.py` obeys);
* an already-asked question is never re-asked, and the identity that decides it is **one function**
  (`counterfactual.question_fp`) shared by the design, the ledger and the abductor;
* a lever the box already measured inert for that fact is not offered again (CrashLoop: bounded
  repetition, with a reason a person can read);
* a refutation earned against **other bytes** comes back as a question (§3.5 revival), and only as one;
* the ranking figures are the paper's (§3.3): posterior from measurements (`None` when unmeasured, never
  a flattering 0), parsimony as description length, cost in boots, gain in unexplained facts covered;
* `docs/MODEL.md` is **generated** from the dataclass and says what it cannot explain; a stale belief is
  labelled, an untested candidate is never listed as a cause;
* and neither module may decide anything — asserted by an import scan, the same shape as the livelock,
  runlog and `diag` guards, because the tempting bug is always "the report starts voting".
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

from gamebuilder.core import abduction as ab                                    # noqa: E402
from gamebuilder.core import counterfactual as cf                                # noqa: E402
from gamebuilder.core import model as ml                                        # noqa: E402


class _Scan:
    """A stand-in for `godot_project.scan_project`'s result: what the offline scan can see."""

    def __init__(self, nodes=None, actions=()) -> None:
        from types import SimpleNamespace
        self.scenes = {"res://scenes/main.tscn": SimpleNamespace(
            nodes=[SimpleNamespace(path=p, props=dict(pr)) for p, pr in (nodes or [])])}
        self.input_actions = {a: {} for a in actions}
        self.name = "snake"


def _arm(cid: str, *, node: str = "", prop: str = "", action: str = "", value=9,
         observable: str = "score") -> dict:
    """One arm record as the harness echoes it: the claim's own fields, under an id."""
    rec = {"id": cid, "kind": "input_effect" if action else "property_effect",
           "observable": observable, "predict": "increase", "applied": True,
           "requested": value, "before": 1, "effective": value}
    if node:
        rec["node"], rec["property"] = node, prop
    if action:
        rec["action"] = action
    return rec


def _capture(workspace: str, *, moved=("score",), still=("fuel",), responsive=None,
             inert=None, subject_fp="aaaa:10:full", name="main.json", arms=None,
             read_arms=None, series=None, read=None, verdicts=None) -> None:
    """Write one artefact in the counterfactual lane's own shape — the bytes the ledger believes.

    `series`/`read` let a test name the frame-aligned samples exactly, which co-movement needs: the
    default three-point series is deliberately shorter than the sampler's minimum, so nothing can
    accidentally look coupled in the other tests.
    """
    d = Path(workspace) / ".gamebuilder" / "perturb"
    d.mkdir(parents=True, exist_ok=True)
    values = {}
    for n in moved:
        values[n] = [0, 1, 2]
    for n in still:
        values[n] = [7, 7, 7]
    values.update({str(k): list(v) for k, v in (series or {}).items()})
    bags = dict(read_arms or {})
    if read:
        bags["observed"] = {str(k): list(v) for k, v in read.items()}
    records = arms or [_arm("asked-before")]
    doc = {"kind": "perturb", "scene": "res://scenes/main.tscn", "seed": 3, "frames": 9,
           "subject_fp": subject_fp,
           "arms": [dict(r, arms={"baseline": dict({"values": values}, **bags),
                                  "perturbed": dict({"values": values}, **bags)})
                    for r in records],
           "verdicts": list(verdicts or []), "summary": {},
           "attribution": {"observables": {
               n: {"responsive": list((responsive or {}).get(n) or []),
                   "inert": list((inert or {}).get(n) or []), "unmeasured": []}
               for n in list(moved) + list(still)}}}
    (d / name).write_text(json.dumps(doc), encoding="utf-8")


# ------------------------------------------------------------------------------ observation
class ObservationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_no_captures_is_a_named_absence_not_a_zero(self):
        obs = ab.observations(self.ws)
        self.assertFalse(obs.has_any)
        self.assertTrue(any("nothing has been observed moving" in m for m in obs.missing), obs.missing)
        self.assertEqual(obs.moved, [])

    def test_a_fact_whose_series_never_changed_has_never_moved(self):
        _capture(self.ws, moved=("score",), still=("fuel",))
        obs = ab.observations(self.ws)
        self.assertEqual(obs.moved, ["score"])
        self.assertIn("fuel", list(obs.series))
        self.assertNotIn("fuel", obs.unexplained)

    def test_a_torn_capture_is_reported_and_not_believed(self):
        _capture(self.ws, moved=("score",))
        (Path(self.ws) / ".gamebuilder" / "perturb" / "broken.json").write_text("{nope", encoding="utf-8")
        obs = ab.observations(self.ws)
        self.assertTrue(any("could not be read" in m for m in obs.missing), obs.missing)

    def test_the_input_file_is_never_mistaken_for_an_observation(self):
        _capture(self.ws, moved=("score",))
        (Path(self.ws) / ".gamebuilder" / "perturb" / cf.CLAIMS_FILE).write_text(
            json.dumps([{"kind": "property_effect", "observable": "phantom"}]), encoding="utf-8")
        obs = ab.observations(self.ws)
        self.assertNotIn("phantom", obs.moved,
                         "the question written down is not an answer observed")


# ------------------------------------------------------------------------------- the guard
class ProposalGuardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_nothing_unexplained_proposes_nothing(self):
        # The wish-machine guard: every fact that moved already has a lever that answers to it, so the
        # honest answer is an empty queue — not a boot spent on a hypothesis nobody needed.
        _capture(self.ws, moved=("score",), responsive={"score": ["speed-drives-score"]})
        cands, refused = ab.propose(_Scan([("Main/Player", {"speed": 1.0})], ("jump",)),
                                    ab.observations(self.ws))
        self.assertEqual(cands, [])
        self.assertTrue(any("nothing is unexplained" in r for r in refused), refused)

    def test_an_unexplained_fact_opens_a_question_about_each_forceable_thing(self):
        _capture(self.ws, moved=("score", "distance"), still=("fuel",),
                 responsive={"distance": ["pitch-drives-distance"]})
        scan = _Scan([("Main/Player", {"speed": 1.0, "lives": 3}),
                      ("Main/Player/Sprite", {"modulate": "white"})], ("jump", "boost"))
        cands, _refused = ab.propose(scan, ab.observations(self.ws))
        self.assertTrue(cands)
        self.assertTrue(all(c.observable == "score" for c in cands),
                        "distance is explained; only score owes an explanation")
        labels = {c.args.get("property") or c.args.get("action") for c in cands}
        self.assertIn("speed", labels)
        self.assertIn("boost", labels)
        self.assertNotIn("modulate", labels, "a colour is not a lever this harness can set meaningfully")

    def test_a_lever_named_after_the_fact_itself_is_refused_as_self_proving(self):
        _capture(self.ws, moved=("score",))
        scan = _Scan([("Main/Hud", {"score": 10})])
        cands, refused = ab.propose(scan, ab.observations(self.ws))
        self.assertNotIn("score", {c.args.get("property") for c in cands})
        self.assertTrue(any("self-proving" in r for r in refused), refused)

    def test_a_lever_measured_inert_for_that_fact_is_not_offered_again(self):
        _capture(self.ws, moved=("score",),
                 inert={"score": ["speed-was-inert"]},
                 arms=[_arm("speed-was-inert", node="Main/Player", prop="speed", observable="score")])
        scan = _Scan([("Main/Player", {"speed": 1.0, "lives": 3})])
        cands, refused = ab.propose(scan, ab.observations(self.ws))
        self.assertNotIn("speed", {c.args.get("property") for c in cands},
                         "the box already paid for that answer; asking again is a reprint")
        self.assertTrue(any("inert" in r for r in refused), refused)
        self.assertIn("lives", {c.args.get("property") for c in cands},
                      "the refusal is about one lever, not about the whole game")

    def test_a_lever_inert_for_one_fact_is_still_fair_game_for_another(self):
        _capture(self.ws, moved=("score", "distance"),
                 inert={"score": ["speed-was-inert"]},
                 arms=[_arm("speed-was-inert", node="Main/Player", prop="speed", observable="score")])
        cands, _ = ab.propose(_Scan([("Main/Player", {"speed": 1.0})]), ab.observations(self.ws))
        self.assertIn("distance", {c.observable for c in cands if c.args.get("property") == "speed"},
                      """`speed` was inert for `score`; `distance` never had the question asked""")

    def test_a_candidate_never_proposes_setting_a_lever_to_what_it_already_is(self):
        # Both arms identical is not an experiment: `counterfactual.validate` refuses `increase` about a
        # value that cannot rise, so a candidate that repeated the file's own value would cost a turn,
        # a refusal and a lesson — and teach the loop that its curiosity produces errors.
        _capture(self.ws, moved=("score",))
        scan = _Scan([("Main/Player", {"speed": 2.0, "lives": 3, "shielded": False})])
        cands, _ = ab.propose(scan, ab.observations(self.ws))
        by = {c.args["property"]: c for c in cands}
        self.assertEqual(by["speed"].args["value"], 4.0)
        self.assertEqual(by["lives"].args["value"], 4)
        self.assertEqual(by["shielded"].args["value"], True)
        self.assertIn("2.0 → 4.0", by["speed"].text)
        self.assertEqual(ab.moved_value(0), 1, "zero is the case a `* 2` would silently no-op")
        parsed = cf.validate(dict(by["speed"].args, text="t"), source="harness")
        self.assertFalse(isinstance(parsed, str) and "self-proving" in parsed,
                         "the harness must not be able to refuse the lane's own candidates")

    def test_every_candidate_is_a_claim_the_experiment_lane_will_actually_accept(self):
        # The contract the real binary taught: a candidate the judge refuses is a wasted boot request,
        # and the refusals are invisible offline — `input_effect` without a `text` looked perfectly well
        # formed in a fixture and came back `counterfactual-invalid` against Godot. So the vocabulary is
        # run over every candidate here, on every fixture in this file.
        _capture(self.ws, moved=("score", "distance"), still=("fuel",))
        scan = _Scan([("Main/Player", {"speed": 1.5, "lives": 0, "shielded": False}),
                      ("Main/Player/Body", {"mass": 1.0})], ("jump", "boost"))
        cands, refused = ab.propose(scan, ab.observations(self.ws))
        self.assertTrue(cands, refused)
        parsed, problems = cf.validate_all([c.as_claim_raw() for c in cands], source="harness",
                                           feature="f1")
        self.assertEqual(problems, [], "the lane may not hand the experiment lane a claim it will refuse")
        self.assertEqual(len(parsed), len(cands))
        for cand, claim in zip(cands, parsed):
            self.assertTrue(claim.text.strip(), "a claim with no sentence cannot be implemented")
            self.assertEqual(claim.kind, cand.kind)
            if cand.kind == "property_effect":
                self.assertIsNotNone(cand.args.get("value"),
                                     "a property claim with no value cannot be intervened on")

    def test_a_zero_and_a_false_are_levers_too(self):
        # `raw or ""` once hid every `speed = 0` and `shielded = false` in the project: the falsy values
        # are the interesting ones, and a generator that cannot see them proposes around them in silence.
        _capture(self.ws, moved=("score",))
        cands, _ = ab.propose(_Scan([("Main/Player", {"speed": 0, "shielded": False})]),
                              ab.observations(self.ws))
        self.assertEqual({c.args["property"] for c in cands}, {"speed", "shielded"})
        by = {c.args["property"]: c for c in cands}
        self.assertEqual(by["speed"].args["value"], 1)
        self.assertEqual(by["shielded"].args["value"], True)

    def test_no_levers_at_all_is_said_rather_than_inventing_one(self):
        _capture(self.ws, moved=("score",))
        cands, refused = ab.propose(_Scan([]), ab.observations(self.ws))
        self.assertEqual(cands, [])
        self.assertTrue(any("nothing the loop could force" in r for r in refused), refused)

    def test_the_editor_keys_are_never_proposed_because_they_could_quit_the_run(self):
        _capture(self.ws, moved=("score",))
        cands, _ = ab.propose(_Scan([], ("quit", "ui_accept", "boost")), ab.observations(self.ws))
        self.assertEqual({c.args.get("action") for c in cands}, {"boost"})

    def test_the_dovetail_bound_is_a_real_bound_and_says_so(self):
        _capture(self.ws, moved=("score",))
        many = [("Main/N" + str(i), {"v" + str(i): i}) for i in range(30)]
        cands, refused = ab.propose(_Scan(many, ("a", "b")), ab.observations(self.ws), limit=4)
        self.assertEqual(len(cands), 4)
        self.assertTrue(any("dovetail bound" in r for r in refused), refused)

    def test_a_hypothesis_that_posits_too_much_is_refused_by_its_number(self):
        _capture(self.ws, moved=("score",))
        scan = _Scan([("Main/A/B/C/D/E/VeryLongNodeNameIndeed",
                       {"an_absurdly_long_property_name_beyond_any_taste": 1})])
        cands, refused = ab.propose(scan, ab.observations(self.ws), max_complexity=8)
        self.assertEqual(cands, [])
        self.assertTrue(any("posits too much" in r for r in refused), refused)


# ------------------------------------------------------------------------------- ranking
class RankingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = self._tmp.name
        _capture(self.ws, moved=("score",), responsive=None)

    def tearDown(self):
        self._tmp.cleanup()

    def test_the_cheapest_question_about_the_unexplained_fact_comes_first(self):
        scan = _Scan([("Main/A/B/C/D/E/F/G/H", {"an_over_named_lever_of_doubtful_taste": 2})],
                     ("boost",))
        cands, _ = ab.propose(scan, ab.observations(self.ws))
        self.assertEqual(cands[0].args.get("action"), "boost",
                         "parsimony is the paper's tie-break (§3.1), and it must actually bite")
        self.assertLess(cands[0].complexity, cands[-1].complexity)

    def test_a_lever_proposed_for_several_unexplained_facts_is_worth_more_boots_of_answer(self):
        scan = _Scan([("Main/Player", {"speed": 1.0})])
        obs = ab.observations(self.ws)
        obs.moved = ["score", "distance"]
        obs.explained = []
        cands, _ = ab.propose(scan, obs)
        self.assertEqual(len(cands), 2, "one candidate per unexplained fact about the same lever")
        self.assertTrue(all(c.gain >= 1.5 for c in cands),
                        "one boot speaking to two questions is the gain the broker ranks on")

    def test_a_never_measured_lever_is_a_prior_and_says_so_not_a_zero_or_a_half_lie(self):
        _capture(self.ws, moved=("score",))
        cands, _ = ab.propose(_Scan([("Main/Player", {"speed": 1.0})]), ab.observations(self.ws))
        self.assertIsNone(cands[0].posterior)
        self.assertIn("prior (unmeasured)", cands[0].brief())

    def test_a_lever_already_measured_responsive_gets_a_posterior_and_a_longer_lease(self):
        _capture(self.ws, moved=("score", "distance"),
                 responsive={"distance": ["speed-moves-distance"]},
                 arms=[_arm("speed-moves-distance", node="Main/Player", prop="speed",
                            observable="distance")])
        scan = _Scan([("Main/Player", {"speed": 1.0})])
        plain, _ = ab.propose(scan, ab.observations(self.ws))
        one = [c for c in plain if c.observable == "score"][0]
        self.assertIsNotNone(one.posterior)
        self.assertGreater(one.posterior, 0.5, "it moved something before; that is evidence, not proof")
        self.assertIn("already moves", one.why)

    def test_a_lever_the_instrument_already_read_outranks_one_only_the_scan_liked(self):
        """An instrument reading is worth more than a name.

        `speed` has been read off a live node by the harness's sampler (`Node/Path.property` in the
        capture's `observed` bag); `velocity` is only a plausible-looking property in the scan. The
        first is a lever an experiment can move — the second may be a typo the engine refuses to set,
        which buys an `inconclusive` and burns the boot. The ranking has to know the difference, and
        the reason has to be in the candidate's own `why` rather than in a comment.
        """
        _capture(self.ws, moved=("score",),
                 read_arms={"observed": {"Main/Player.speed": [0.0, 1.0, 2.0]}})
        scan = _Scan([("Main/Player", {"speed": 1.0, "velocity": 3.0})])
        cands, _ = ab.propose(scan, ab.observations(self.ws))
        by = {c.args.get("property"): c for c in cands}
        self.assertIn("speed", by)
        self.assertIn("velocity", by)
        self.assertGreater(by["speed"].score, by["velocity"].score,
                           [f"{c.args.get('property')}={c.score}" for c in cands])
        self.assertIn("read this lever off the node", by["speed"].why)
        self.assertNotIn("read this lever off the node", by["velocity"].why)

    def test_ranking_is_deterministic_over_identical_inputs(self):
        scan = _Scan([("Main/Player", {"speed": 1.0, "lives": 2})], ("jump", "boost"))
        a, _ = ab.propose(scan, ab.observations(self.ws), clock=lambda: 1.0)
        b, _ = ab.propose(scan, ab.observations(self.ws), clock=lambda: 2.0)
        self.assertEqual([c.id for c in a], [c.id for c in b])


# ------------------------------------------------------------------------ already-asked memory
class DedupeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = self._tmp.name
        _capture(self.ws, moved=("score",))

    def tearDown(self):
        self._tmp.cleanup()

    def test_a_question_the_design_already_states_is_not_a_new_one(self):
        scan = _Scan([("Main/Player", {"speed": 1.0})])
        raw = {"kind": "property_effect", "node": "Main/Player", "property": "speed", "value": 1,
               "observable": "score", "predict": "increase"}
        cands, _ = ab.propose(scan, ab.observations(self.ws), known_fps=[cf.question_fp("property_effect", raw)])
        self.assertEqual(cands, [], "the design asked it; the abductor may not ask it again")

    def test_the_ledger_the_plan_and_the_abductor_agree_on_one_identity(self):
        raw = {"kind": "property_effect", "node": "Main/Player", "property": "speed", "value": 1,
               "observable": "score", "predict": "increase", "tolerance": 0.0, "text": "one story"}
        other = dict(raw, text="another story", tolerance=0.4, id="whatever")
        self.assertEqual(cf.question_fp("property_effect", raw),
                         cf.question_fp("property_effect", other),
                         "prose and measurement slack are not the question")
        changed = dict(raw, predict="unchanged")
        self.assertNotEqual(cf.question_fp("property_effect", raw),
                            cf.question_fp("property_effect", changed),
                            "\"it rises\" and \"it does not move\" are different claims")
        # Three spellings of one lever: the scene file's `1.0`, the strict-JSON answer's `"1"`, the
        # tool's coerced `1`. A question identity that sees three buys three boots.
        self.assertEqual(cf.question_fp("property_effect", dict(raw, value=1.0)),
                         cf.question_fp("property_effect", dict(raw, value="1")))
        self.assertEqual(cf.question_fp("Property_Effect", raw), cf.question_fp("property_effect", raw))

    def test_a_question_the_box_already_answered_is_never_offered_again(self):
        # The distinction this pins down: a candidate that is merely *queued* may be re-proposed — the
        # repeat aggregates into a count, and that count is how a person sees which questions the loop
        # keeps coming back to. A candidate that was actually **put to the experiment** is closed to the
        # abductor: re-offering it would buy a second boot for an answer already in the ledger.
        scan = _Scan([("Main/Player", {"speed": 1.0})])
        store = ab.HypothesisLedger(self.ws, clock=lambda: 100.0)
        cands, _ = ab.propose(scan, ab.observations(self.ws))
        store.record(cands, feature="f1")
        again, _ = ab.propose(scan, ab.observations(self.ws), asked_fps=store.asked_fps())
        self.assertEqual([c.id for c in again], [c.id for c in cands],
                         "untested is not the same as asked: the queue aggregates, it does not forget")
        store.record(cands, feature="f2")
        self.assertEqual(len(store.queue()), 1, "the reprint bumped a count rather than duplicating")
        self.assertEqual(store.queue()[0].asks, 2)
        store.note_asked(cands[0].fp, capture=".gamebuilder/perturb/x.json")
        done, _ = ab.propose(scan, ab.observations(self.ws), asked_fps=store.asked_fps())
        self.assertEqual(done, [], "the answer is on disk; asking again is a second boot for nothing")

    def test_asked_is_a_receipt_that_survives_the_process(self):
        store = ab.HypothesisLedger(self.ws, clock=lambda: 1.0)
        cands, _ = ab.propose(_Scan([("Main/Player", {"speed": 1.0})]), ab.observations(self.ws))
        store.record(cands)
        store.note_asked(cands[0].fp, capture=".gamebuilder/perturb/x.json", state="asked")
        self.assertEqual(ab.HypothesisLedger(self.ws).asked_fps(), {cands[0].fp})
        self.assertEqual(store.queue(status="proposed"), [],
                         "an asked question is not a pending one")


    def test_the_identity_survives_the_validator_s_normalisation(self):
        # `validate` fills defaults (`setting: ""`, `hold_frames: 0`) and stores the arguments nested
        # under `args`. A capture therefore holds a different *shape* of the claim the abductor will
        # rebuild, and an identity that noticed the difference re-queues an answered question every
        # feature — which is not a bug that shows up in a fixture, it is a bug that shows up in the bill.
        cand = ab.Candidate(
            id="speed-raises-score", kind="property_effect", text="raising speed raises score",
            args={"kind": "property_effect", "node": "Main/Player", "property": "speed",
                  "value": 2, "observable": "score", "predict": "increase", "tolerance": 0.0},
            observable="score", why="measured", origin="unexplained-fact", gain=1.0,
            complexity=8, cost_boots=1, posterior=None, score=0.2, fp="")
        cand.fp = cf.question_fp(cand.kind, cand.args)
        claim = cf.validate(dict(cand.args, text=cand.text), source="harness", feature="f1")
        stored = claim.as_dict()
        flat = {k: v for k, v in stored.items() if k != "args"}
        flat.update(stored.get("args") or {})
        self.assertEqual(cand.fp, cf.question_fp(claim.kind, flat),
                         "the question in the capture and the candidate must be one identity")
        self.assertNotEqual(cand.fp, cf.question_fp(claim.kind, dict(flat, node="Main/Other")),
                            "…and it must still distinguish a different lever")

    def test_the_design_s_stated_claim_dedupes_a_candidate_the_tool_would_run(self):
        with tempfile.TemporaryDirectory() as ws:
            _capture(ws, moved=("score",))
            scan = _Scan([("Main/Player", {"speed": 1.0})])
            plan_claim = {"kind": "property_effect", "text": "speed drives the score",
                          "node": "Main/Player", "property": "speed", "value": 7,
                          "observable": "score", "predict": "increase", "tolerance": "0.5"}
            claim = cf.validate(plan_claim, source="plan", feature="f1")
            stored = claim.as_dict()
            flat = {k: v for k, v in stored.items() if k != "args"}
            flat.update(stored.get("args") or {})
            cands, _ = ab.propose(scan, ab.observations(ws), known_fps=[cf.question_fp(claim.kind, flat)])
            self.assertEqual(cands, [],
                             "the design paid for this boot; the abductor may not ask for it again")


# ------------------------------------------------------------------------------- revival
class RevivalTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = self._tmp.name
        _capture(self.ws, moved=("score",))

    def tearDown(self):
        self._tmp.cleanup()

    def _verdict(self, *, state="refuted", observable="score"):
        return {"id": "speed-drives-score", "kind": "property_effect", "text": "x",
                "state": state, "observable": observable, "evidence": "nothing moved",
                "hint": "", "intervention": "set Main/Player.speed = 9", "seed": 3,
                "detail": {"args": {"kind": "property_effect", "node": "Main/Player",
                                   "property": "speed", "value": 9, "observable": observable,
                                   "predict": "increase", "tolerance": 0.0}}}

    def test_a_refutation_earned_on_other_bytes_comes_back_as_a_question(self):
        store = cf.CausalLedger(self.ws, clock=lambda: 1.0)
        store.record([self._verdict()], subject_fp="old:1:full", artefact=".gamebuilder/perturb/a.json")
        stale = store.stale("new:2:full")
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]["args"]["property"], "speed",
                         "a revival that cannot rebuild the experiment is a paraphrase")
        cands, _ = ab.propose(_Scan([]), ab.observations(self.ws), stale=stale)
        rev = [c for c in cands if c.origin == "revisited"]
        self.assertEqual(len(rev), 1)
        self.assertIn("falsified against", rev[0].why)
        self.assertIn("old:1:full", rev[0].why)

    def test_the_same_bytes_are_not_a_revival(self):
        store = cf.CausalLedger(self.ws, clock=lambda: 1.0)
        store.record([self._verdict()], subject_fp="same:1:full")
        self.assertEqual(store.stale("same:1:full"), [],
                         "an ordinary code change is not a new configuration; a counter that fires on "
                         "every edit is a churn machine")

    def test_unknown_bytes_revive_nothing(self):
        store = cf.CausalLedger(self.ws, clock=lambda: 1.0)
        store.record([self._verdict()], subject_fp="whatever:1:full")
        self.assertEqual(store.stale(""), [])

    def test_a_held_claim_is_not_a_question_anybody_owes(self):
        store = cf.CausalLedger(self.ws, clock=lambda: 1.0)
        store.record([self._verdict(state="held")], subject_fp="old:1:full")
        self.assertEqual(store.stale("new:2:full"), [])

    def test_the_ledger_remembers_which_bytes_the_experiment_ran_against(self):
        store = cf.CausalLedger(self.ws, clock=lambda: 1.0)
        store.record([self._verdict()], subject_fp="bytes:7:full")
        item = store.open()[0]
        self.assertEqual(item.subject_fp, "bytes:7:full")
        self.assertEqual(item.args["property"], "speed")


# ---------------------------------------------------------------------- the hypothesis queue
class HypothesisLedgerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def _cands(self, *ids):
        return [ab.Candidate(id=i, kind="property_effect", text=i + " text",
                             args={"kind": "property_effect", "node": "N", "property": p,
                                   "value": 1, "observable": "score", "predict": "increase"},
                             observable="score", why="measured", origin="unexplained-fact",
                             gain=1.0, complexity=8, cost_boots=1, posterior=None, score=0.2,
                             fp=cf.question_fp("property_effect",
                                               {"kind": "property_effect", "node": "N",
                                                "property": p, "value": 1, "observable": "score",
                                                "predict": "increase"}))
                for i, p in zip(ids, ids)]

    def test_the_file_is_jsonl_one_entry_per_question(self):
        store = ab.HypothesisLedger(self.ws, clock=lambda: 5.0)
        self.assertEqual(store.record(self._cands("a", "b"), feature="f1"), 2)
        lines = [json.loads(x) for x in
                 (Path(self.ws) / ab.HYPOTHESES_FILE).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(x["ev"] == "hyp" for x in lines))

    def test_a_torn_line_is_counted_and_a_quarantine_keeps_the_file(self):
        store = ab.HypothesisLedger(self.ws, clock=lambda: 1.0)
        store.record(self._cands("a"))
        path = Path(self.ws) / ab.HYPOTHESES_FILE
        path.write_text(path.read_text(encoding="utf-8") + "not json\n", encoding="utf-8")
        store.queue()
        self.assertTrue(any("torn line" in n for n in store.notes), store.notes)
        store.quarantine("torn")
        self.assertTrue((Path(self.ws) / ".gamebuilder" / "hypotheses.jsonl.corrupt").is_file(),
                        "a quarantined queue is moved aside, never overwritten")
        self.assertTrue(any("quarantined" in n for n in store.notes), store.notes)

    def test_the_queue_is_bounded_and_says_what_it_forgot(self):
        store = ab.HypothesisLedger(self.ws, clock=lambda: 1.0)
        big = [self._cands(f"c{i}")[0] for i in range(ab.MAX_RECORDS + 40)]
        store.record(big)
        kept = store.queue()
        self.assertEqual(len(kept), ab.MAX_RECORDS)
        self.assertTrue(any("trimmed" in n for n in store.notes), store.notes)

    def test_a_refused_candidate_stays_refused(self):
        store = ab.HypothesisLedger(self.ws, clock=lambda: 1.0)
        cands = self._cands("a")
        store.record(cands)
        store.note_refused(cands[0].fp, why="the gauge could not move")
        self.assertEqual(store.queue(status="refused")[0].args["property"], "a")


# --------------------------------------------------------------------------- the model card
class ModelCardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = self._tmp.name
        self.store = ml.ModelStore(self.ws, clock=lambda: 1_700_000_000.0)

    def tearDown(self):
        self._tmp.cleanup()

    def _card(self, subject="now:1:full"):
        caps = [{"artefact": ".gamebuilder/perturb/new.json", "subject_fp": "now:1:full",
                 "verdicts": [{"id": "speed-moves-score", "state": "held", "observable": "score"},
                              {"id": "cull-moves-score", "state": "refuted", "observable": "score"},
                              {"id": "hi-moves-score", "state": "unevidenced", "observable": "hi_score"}]},
                {"artefact": ".gamebuilder/perturb/old.json", "subject_fp": "then:1:full",
                 "verdicts": [{"id": "gravity-moves-fall", "state": "held", "observable": "fall"}]}]
        return self.store.build(subject_fp=subject, captures=caps,
                                open_refutations=["cull-moves-score: nothing moved"],
                                candidates=["lives-moves-score: raising lives raises score — untested"])

    def test_the_document_is_generated_from_the_dataclass(self):
        card = self._card()
        self.store.save(card)
        text = (Path(self.ws) / ml.DOC).read_text(encoding="utf-8")
        self.assertEqual(text.strip(), card.render().strip(),
                         "docs/MODEL.md must be a render, never a hand-written twin of the data")
        self.assertIn("do not hand-edit", text)
        self.assertIn("Generated by `core/model.py`", text)

    def test_an_untested_candidate_is_never_listed_as_a_cause(self):
        text = self._card().render()
        under_explained, questions = text.split("## What this model does"), text.split("## Questions")
        self.assertIn("lives-moves-score", questions[1])
        self.assertNotIn("lives-moves-score", under_explained[1].split("## Questions")[0])
        self.assertIn("not** findings", text)

    def test_a_fact_the_game_never_reported_is_an_absence_not_a_row(self):
        card = self._card()
        self.assertIn("hi_score", card.unreported)
        self.assertIn("hi_score", card.render().split("## What this model does")[1])
        row = [b for b in card.beliefs if b.observable == "hi_score"][0]
        self.assertEqual(row.held, [])
        self.assertIn("never reported", card.render().split("## What this model does")[1])

    def test_a_belief_about_other_bytes_is_labelled_not_dropped_and_not_believed(self):
        card = self._card()
        row = [b for b in card.beliefs if b.observable == "fall"][0]
        self.assertTrue(row.stale)
        self.assertIn("stale", row.line())
        self.assertIn("stale", card.render())
        # …and the same card built when those bytes *are* current says nothing about staleness.
        fresh = self._card(subject="then:1:full")
        self.assertFalse([b for b in fresh.beliefs if b.observable == "fall"][0].stale)

    def test_the_card_says_which_instrument_answered_for_each_fact(self):
        """"measured" is two different claims, and the card must not blur them.

        `engine-sampled` is a value the harness read off the live node; `game-sampled` is a value a
        `GBSpec.report` call was handed — which the accused wrote. A reader deciding whether to trust a
        cause has to see which of the two it is, and the quality bar enforces the stronger one at the
        `aaa` bar, so the document has to state it too.
        """
        caps = [{"artefact": ".gamebuilder/perturb/n.json", "subject_fp": "now:1:full",
                 "verdicts": [
                     {"id": "pitch-moves-distance", "state": "held", "observable": "distance",
                      "detail": {"observable_via": "engine-harnessed"}},
                     {"id": "hype-moves-combo", "state": "held", "observable": "combo",
                      "detail": {"observable_via": "game"}}]},
                {"artefact": ".gamebuilder/perturb/m.json", "subject_fp": "now:1:full",
                 "verdicts": [{"id": "a", "state": "held", "observable": "distance",
                               "detail": {"observable_via": "game"}}]}]
        card = ml.ModelStore(self.ws).build(subject_fp="now:1:full", captures=caps)
        by = {b.observable: b for b in card.beliefs}
        self.assertEqual("mixed", by["distance"].via,
                         "an instrument and a confession answered for one name; the card says so")
        self.assertEqual("game", by["combo"].via)
        self.assertIn("mixed-sampled", by["distance"].line())
        pitch_only = ml.ModelStore(self.ws).build(subject_fp="now:1:full", captures=[caps[0]])
        self.assertEqual("engine", [b for b in pitch_only.beliefs
                                    if b.observable == "distance"][0].via)
        self.assertIn("game-sampled", by["combo"].line())
        self.assertIn("engine-sampled", pitch_only.render(),
                      "a card whose only witness is the instrument must say so in the document")
        # An unmeasured row claims no source, because there is no number to have come from anywhere.
        silent = ml.ModelStore(self.ws).build(
            subject_fp="x", captures=[{"artefact": "a.json", "subject_fp": "x", "verdicts": [
                {"id": "q", "state": "unevidenced", "observable": "hi_score"}]}])
        row = [b for b in silent.beliefs if b.observable == "hi_score"][0]
        self.assertEqual("", row.via)
        self.assertNotIn("sampled", row.line())

    def test_a_model_that_explains_everything_says_so_as_a_measurement(self):
        card = ml.ModelStore(self.ws).build(
            subject_fp="x", captures=[{"artefact": "a.json", "subject_fp": "x",
                                       "verdicts": [{"id": "a", "state": "held",
                                                     "observable": "score"}]}])
        self.assertIn("nothing is currently unexplained", card.render())

    def test_the_summary_names_the_unexplained_count_rather_than_the_flattering_one(self):
        with tempfile.TemporaryDirectory() as ws:
            _capture(ws, moved=("score", "distance", "fuel"), still=())
            obs = ab.observations(ws)
            card = self.store.build(subject_fp="x", captures=[], observations=obs,
                                    candidates=["a: untested", "b: untested"])
            line = ml.summarise(card)
            self.assertIn("question(s) queued for the next boot", line)
            self.assertIn("3 moved with no known cause", line,
                          "the actionable half of the sentence is the half that must be printed")
            self.assertIn("0/0 observable(s) have a measured cause", line,
                          "no capture means no measured cause, printed as a zero of that name")


# --------------------------------------------------------------------------- the lane's powers
class LanePowerTests(unittest.TestCase):
    """The lane may queue, brief, spend and escalate. It may never pass, veto or widen a role."""

    def test_neither_module_reaches_a_gate_a_bar_or_a_scope(self):
        # Code-shaped tokens only: prose may name the gates it refuses to touch, an import may not.
        forbidden = ("from ..tools", "from ..core.quality", "from ..core.evidence",
                     "from ..core.acceptance", "from ..core.chips", "from .quality",
                     "from .evidence", "from .acceptance", "QualityBar(", "EvidenceLedger(",
                     "QualityVerdict(", "ToolScope(", "allow_only =", ".allow_only", "ToolRegistry(")
        for name in ("abduction.py", "model.py"):
            src = (ROOT / "gamebuilder" / "core" / name).read_text(encoding="utf-8")
            for word in forbidden:
                self.assertNotIn(word, src, f"{name} must not reach {word}")
        # and neither may import the toolkit: the modules import stdlib + their two siblings.
        for name in ("abduction.py", "model.py"):
            lines = (ROOT / "gamebuilder" / "core" / name).read_text(encoding="utf-8").splitlines()
            for line in lines:
                if line.strip().startswith(("import ", "from ")):
                    self.assertNotIn("tools", line, f"{name} imports the toolkit: {line}")

    def test_the_factory_calls_the_lane_outside_the_veto_list(self):
        src = (ROOT / "gamebuilder" / "core" / "factory.py").read_text(encoding="utf-8")
        self.assertIn("self._abduction_lane(feature, out)", src)
        self.assertNotIn("+ self._abduction_lane", src,
                         "an open question is not a blocker; a veto list is built from measurements")
        # …and the call sits in the boundary-lane wrapper, which is itself outside `hard`: the
        # wrapper may not set a verdict, an error or a veto — a lane that could stop the build
        # would be a new way to stop shipping (the reason it is outside `hard` at all).
        start = src.index("def _boundary_lanes")
        body = src[start:start + src[start:].index("\n    def ")]
        self.assertIn("self._abduction_lane(feature, out)", body)
        for forbidden in ("out.status", "out.error", "hard.append", "allow_only"):
            self.assertNotIn(forbidden, body,
                             f"the boundary-lane wrapper decided nothing — {forbidden} in it")

    def test_the_probe_never_answers_an_approval_prompt(self):
        src = (ROOT / "gamebuilder" / "core" / "factory.py").read_text(encoding="utf-8")
        start = src.index("def _hypothesis_probe")
        body = src[start:start + 4000]
        self.assertIn("auto_approve", body)
        self.assertIn("does not answer an approval question", body)

    def test_the_probe_is_billed_to_the_loop_with_its_boot_count(self):
        from gamebuilder.core.factory import GameFactory
        self.assertTrue(hasattr(GameFactory, "_bill_hypothesis"))
        import inspect
        body = inspect.getsource(GameFactory._bill_hypothesis)
        self.assertIn("supervisor:hypothesis", body)
        self.assertIn("boots_from_names=False", body,
                      "engine passes are billed by sampling the seat, never by the tool's name")

    def test_a_candidate_the_vocabulary_refused_stays_refused(self):
        # The probe's two receipts, asserted at the lane that issues them: a claim the closed vocabulary
        # would not accept was never an experiment, and leaving it `proposed` means the loop keeps
        # noticing a question it is not allowed to ask.
        from gamebuilder.core.factory import GameFactory
        import inspect
        body = inspect.getsource(GameFactory._hypothesis_probe)
        self.assertIn('"counterfactual-invalid"', body)
        self.assertIn("note_refused", body)
        self.assertIn("note_asked", body)

    def test_the_probe_goes_through_the_registry_not_a_private_engine_handle(self):
        import inspect
        from gamebuilder.core.factory import GameFactory
        body = inspect.getsource(GameFactory._hypothesis_probe)
        self.assertIn("self._tool_call(\"godot_cli_perturb\"", body)
        self.assertNotIn("GodotCLI(", body)

    def test_a_probe_widens_the_registered_experiment_rather_than_replacing_it(self):
        import inspect
        from gamebuilder.core.factory import GameFactory
        body = inspect.getsource(GameFactory._widened_claims)
        self.assertIn("CLAIMS_FILE", body)
        self.assertIn("question_fp", body, "the widening must dedupe on the shared question identity")

    def test_a_candidate_naming_a_tool_it_does_not_hold_grants_nothing(self):
        # The candidate's prose is data. Its `why` is built from an artefact; a capture whose observable
        # is named `git_milestone` must not put that option in front of a role reading the brief.
        with tempfile.TemporaryDirectory() as ws:
            _capture(ws, moved=("git_milestone",))
            cands, _ = ab.propose(_Scan([("Main/Player", {"speed": 1.0})]), ab.observations(ws))
            from gamebuilder.core.prompts import scrub_names
            line = scrub_names(cands[0].brief(), set())
            self.assertNotIn("git_milestone(", line)
            self.assertNotIn("git_milestone", cands[0].as_claim_raw().get("node", ""),
                             "the intervention names a node, never a tool")


class ConfigSurfaceTests(unittest.TestCase):
    def test_every_new_knob_arrives_with_its_type(self):
        from gamebuilder import config as C
        ap = C.AutopilotConfig() if hasattr(C, "AutopilotConfig") else C.load_config().autopilot
        for field, kind in (("abduction_lane", bool), ("abduction_candidates", int),
                            ("abduction_max_complexity", int), ("abduction_probe_per_run", int),
                            ("model_card", bool)):
            self.assertIsInstance(getattr(ap, field), kind, field)

    def test_the_environment_can_turn_the_lane_off(self):
        import os
        from gamebuilder import config as C
        old = os.environ.get("GB_AUTOPILOT_ABDUCTION_LANE")
        os.environ["GB_AUTOPILOT_ABDUCTION_LANE"] = "0"
        try:
            cfg = C.load_config(workspace=tempfile.mkdtemp())
            self.assertIs(bool(cfg.autopilot.abduction_lane), False)
        finally:
            if old is None:
                del os.environ["GB_AUTOPILOT_ABDUCTION_LANE"]
            else:
                os.environ["GB_AUTOPILOT_ABDUCTION_LANE"] = old

    def test_the_knob_actually_stops_the_lane(self):
        from gamebuilder.core.factory import GameFactory
        import inspect
        body = inspect.getsource(GameFactory._abduction_lane)
        self.assertIn("abduction_lane", body)


class ReductionTests(unittest.TestCase):
    """§3.3's model selection: the card must *reduce*, and admit where it cannot.

    `counterfactual.attribution()` already answers "which levers are actually responsible" — it returns
    `minimal`, `redundant` and the per-observable responsive sets. Until now `core/model.py` never read it
    (verified by grep), so the surviving model was a list of everything believed rather than the smallest
    thing that reproduces what was measured. These tests are what makes the reduction falsifiable: a card
    that cannot be caught over-reducing cannot be trusted to reduce at all.
    """

    def _cap(self, *, minimal, responsive, redundant=None, notes=(), held, obs="fall"):
        return {"artefact": ".gamebuilder/perturb/a.json", "subject_fp": "now:1:full",
                "verdicts": [{"id": cid, "state": "held", "observable": obs} for cid in held],
                "attribution": {"observables": {obs: {"responsive": list(responsive), "inert": [],
                                                      "unmeasured": []}},
                                "minimal": list(minimal),
                                "redundant": [list(g) for g in (redundant or [])],
                                "notes": list(notes)}}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-model-reduce-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ws2 = tempfile.mkdtemp(prefix="gb-model-reduce-caps-")
        self.addCleanup(shutil.rmtree, self.ws2, ignore_errors=True)

    def build(self, *caps, **kw):
        return ml.ModelStore(self.tmp).build(subject_fp="now:1:full", captures=list(caps), **kw)

    def test_two_causes_that_both_moved_it_are_reduced_to_the_one_the_game_is_wired_to(self):
        cap = self._cap(held=("gravity-drives-fall", "wind-drives-fall"),
                        minimal=("gravity-drives-fall",),
                        responsive=("gravity-drives-fall", "wind-drives-fall"),
                        redundant=[("gravity-drives-fall", "wind-drives-fall")],
                        notes=("`fall`: wind-drives-fall moves it the way gravity-drives-fall does — "
                              "gravity-drives-fall is the one the game is actually wired to",))
        card = self.build(cap)
        b = [b for b in card.beliefs if b.observable == "fall"][0]
        self.assertEqual(["gravity-drives-fall"], b.necessary)
        self.assertEqual(["wind-drives-fall"], b.redundant)
        # Nothing is deleted: the redundant cause stays a belief, visibly un-needed. Dropping it would
        # throw away a measurement just because a cheaper one says the same thing.
        self.assertIn("wind-drives-fall", b.held)
        said = card.render()
        self.assertIn("needs `gravity-drives-fall`", said)
        self.assertIn("kept but **not needed**", said)
        self.assertIn("gravity-drives-fall is the one the game is actually wired to", said)

    def test_a_lone_cause_is_never_printed_as_minimal(self):
        # The mutation check for the tempting shortcut: `held == [x]` does not make x minimal. Nothing was
        # tested against it, so the honest statement is that the model is not reduced.
        cap = self._cap(held=("gravity-drives-fall",), minimal=("gravity-drives-fall",),
                        responsive=("gravity-drives-fall",))
        card = self.build(cap)
        b = [b for b in card.beliefs if b.observable == "fall"][0]
        self.assertEqual([], b.necessary, "a cause nobody compared against was labelled minimal")
        self.assertEqual(["fall"], card.uncompared)
        self.assertIn("not reduced", card.render())
        self.assertEqual(1, card.to_dict()["counts"]["uncompared"])

    def test_a_group_of_one_in_redundant_is_a_pick_not_a_comparison(self):
        cap = self._cap(held=("a-cause",), minimal=("a-cause",), responsive=("a-cause",),
                        redundant=[("a-cause",)])
        card = self.build(cap)
        b = [b for b in card.beliefs if b.observable == "fall"][0]
        self.assertEqual([], b.redundant)
        self.assertEqual(["fall"], card.uncompared)

    def test_when_rule_26_unmasks_the_whole_believed_set_the_fact_becomes_a_named_gap(self):
        # The interaction that matters: flaky-ness removes causes from `held`, and the reduced model can
        # therefore lose the only thing that reproduced a fact. Silence there is epistemic drift.
        cap = self._cap(held=("hot-pie", "cold-pie"), minimal=("hot-pie",),
                        responsive=("hot-pie", "cold-pie"),
                        redundant=[("hot-pie", "cold-pie")])
        card = self.build(cap, repeatability={"questions": {
            "hot-pie": {"reliable": False, "why": "answered held/refuted across 2 seeded runs"},
            "cold-pie": {"reliable": False, "why": "answered held/refuted across 2 seeded runs"}}})
        b = [b for b in card.beliefs if b.observable == "fall"][0]
        self.assertEqual([], b.held)
        self.assertEqual(["fall"], card.sufficiency,
                         "the card stopped explaining a fact it used to explain and said nothing")
        self.assertIn("gap", card.render())
        self.assertEqual(1, card.to_dict()["counts"]["sufficiency_gaps"])
        self.assertEqual({"hot-pie", "cold-pie"}, set(card.flaky))

    def test_a_malformed_notes_field_is_read_as_one_note_not_as_a_string_of_chars(self):
        # `attribution()` always emits a list; a torn or hand-edited artefact might not. Without the
        # coercion the document fills with one character per line and still looks "generated".
        cap = self._cap(held=("a", "b"), minimal=("a",), responsive=("a", "b"),
                        redundant=[("a", "b")])
        cap["attribution"]["notes"] = "the instrument said one thing"
        card = self.build(cap)
        self.assertEqual(["the instrument said one thing"], card.reduction_notes)
        self.assertIn("> the instrument said one thing", card.render())

    def test_no_attribution_makes_no_reduction_claims_at_all(self):
        # A capture from before attribution existed must not be read as "nothing is redundant".
        card = self.build({"artefact": "a.json", "subject_fp": "now:1:full",
                           "verdicts": [{"id": "x", "state": "held", "observable": "score"},
                                        {"id": "y", "state": "held", "observable": "score"}]})
        b = [b for b in card.beliefs if b.observable == "score"][0]
        self.assertEqual([], b.necessary)
        self.assertEqual([], b.redundant)
        self.assertEqual([], card.sufficiency)
        self.assertEqual(["score"], card.uncompared)

    def test_the_card_lists_pairs_the_captures_saw_moving_together(self):
        # Built through the real reader (`ab.observations`) rather than a hand-made row, because the chain
        # artefacts -> tallies -> classifier -> card is the thing that has to hold.
        _capture(self.ws2, moved=("score", "combo"), still=("fuel",),
                 responsive={"score": ["speed-moves-score"]},
                 series={"score": [0, 0, 1, 1, 2, 2, 3, 3], "combo": [0, 0, 5, 5, 9, 9, 12, 12],
                         "fuel": [7, 7, 7, 7, 7, 7, 7, 7]},
                 read={"score": [0, 0, 1, 1, 2, 2, 3, 3], "combo": [0, 0, 5, 5, 9, 9, 12, 12]},
                 arms=[_arm("speed-moves-score", node="Main/Player", prop="speed",
                            observable="score")],
                 verdicts=[{"id": "speed-moves-score", "state": "held", "observable": "score",
                            "detail": {"observable_via": "engine-harnessed"}},
                           {"id": "mystery-moves-combo", "state": "unevidenced",
                            "observable": "combo"}])
        card = ml.ModelStore(self.ws2).build(
            subject_fp="now:1:full", captures=cf.captures(self.ws2),
            observations=ab.observations(self.ws2))
        self.assertTrue(card.coupled, card.covary_notes)
        self.assertTrue(any("score" in c and "combo" in c for c in card.coupled), card.coupled)
        self.assertIn("(engine+game-sampled", card.render(),
                      "two instruments each saw the pair: that is one row naming both, not the same "
                      "fact printed twice — and saying both is a stronger claim than saying one")
        self.assertIn("treats these as **separate** facts", card.render())
        self.assertTrue(any("fuel" in n for n in card.covary_notes),
                        "the pair that could not be read must still be said: %s" % card.covary_notes)
        self.assertEqual(1, card.to_dict()["counts"]["coupled_pairs"])
        said = card.render()
        self.assertIn("only cause ever measured responsible", said,
                      "one responsive cause is `uncompared`, not minimal — see the other tests")
        self.assertIn("`combo` + `score`", said[said.index("The smallest set"):],
                      "the reduction rows and the coupling rows have to land in one document, so a "
                      "reader sees that the reduction treats as separate the two the capture ties")

    def test_the_counts_say_what_the_reduction_cost(self):
        cap = self._cap(held=("a", "b"), minimal=("a",), responsive=("a", "b"),
                        redundant=[("a", "b")])
        counts = self.build(cap).to_dict()["counts"]
        self.assertEqual(1, counts["necessary"])
        self.assertEqual(1, counts["redundant"])
        self.assertEqual(0, counts["sufficiency_gaps"])

    def test_the_document_is_rendered_from_the_dataclass_including_the_new_section(self):
        cap = self._cap(held=("a", "b"), minimal=("a",), responsive=("a", "b"),
                        redundant=[("a", "b")])
        store = ml.ModelStore(self.tmp)
        card = store.build(subject_fp="now:1:full", captures=[cap])
        wrote = store.save(card)
        self.assertEqual(card.render(), (self.tmp / wrote["doc"]).read_text(encoding="utf-8"),
                         "docs/MODEL.md drifted from the dataclass it is generated from")
        self.assertIn("## The smallest set that reproduces what we measured",
                      (self.tmp / wrote["doc"]).read_text(encoding="utf-8"))
        self.assertEqual(["a"], card.to_dict()["explained"][:1])


class CoMovementTests(unittest.TestCase):
    """§3.3's cheap structure learning: two facts that move together are one explanation, not two.

    The lane had no way to see a shared hidden variable — `attribution()` asks "does *this* lever move
    *this* fact", so a cause nobody named stays invisible even when two observables visibly rise together,
    and `TODO.md` recorded that same missing instrument as blocking interaction effects too. This is the
    instrument: it reads the frame series the captures already hold, and it is deliberately not a
    regression, because eight samples of one playtest do not support a coefficient.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    # ---------------------------------------------------------------- the classifier, once and alone
    def test_a_pair_that_steps_together_is_coupled_and_the_direction_is_reported(self):
        up = [0, 0, 1, 1, 2, 2, 3, 3]
        row = cf.covary(up, [0, 0, 5, 5, 9, 9, 12, 12])
        self.assertEqual("coupled", row["state"], row["why"])
        # Three pairings, not six: a shared change at frame 5 is one event, and "two pairings" is the
        # threshold that separates a coupling from a coincidence, so double-counting would cross it freely.
        self.assertEqual(3, row["together"])
        self.assertEqual(0, row["solo_a"] + row["solo_b"])
        self.assertEqual(3, row["same_direction"])
        against = cf.covary(up, [9, 9, 5, 5, 2, 2, 0, 0])
        self.assertEqual("coupled", against["state"],
                         "a pair moving opposite ways is just as much a shared variable")
        self.assertEqual(3, against["opposite"])

    def test_one_side_never_moving_is_named_and_is_not_called_independence(self):
        row = cf.covary([0, 0, 1, 1, 2, 2, 3, 3], [7, 7, 7, 7, 7, 7, 7, 7])
        self.assertEqual("one-flat", row["state"])
        self.assertIn("not** independence", row["why"],
                      "a lag, a sampling rate or a threshold all look like this; saying 'independent' "
                      "would promote an absence into a finding")

    def test_too_few_frames_refuses_to_conclude(self):
        row = cf.covary([0, 1, 2, 3], [0, 1, 2, 3])
        self.assertEqual("insufficient", row["state"])
        self.assertIn("aligned frame", row["why"])

    def test_a_flat_pair_and_an_uncorrelated_pair_are_different_absences(self):
        self.assertEqual("flat", cf.covary([1] * 8, [2] * 8)["state"])
        row = cf.covary([0] * 5 + [1] * 3, [5] + [6] * 7)      # changes at frame 5 vs frame 1
        self.assertEqual("independent", row["state"], row["why"])
        self.assertNotEqual(cf.covary([1] * 8, [2] * 8)["why"], row["why"],
                            "both of these are absences, but they are different absences")

    def test_one_coincidence_is_a_hint_not_a_coupling(self):
        row = cf.covary([0, 0, 0, 0, 0, 1, 1, 1], [4, 4, 4, 4, 4, 9, 9, 9])
        self.assertEqual("single-event", row["state"], row["why"])
        self.assertNotEqual("coupled", row["state"],
                            "one shared change is what noise looks like; it must not outrank a pattern")
        self.assertIn("hint", row["why"])
        solo = cf.covary([0, 0, 1, 1, 2, 2, 2, 2], [5, 5, 6, 6, 6, 6, 9, 9])
        self.assertEqual("mixed", solo["state"], "sometimes together and sometimes not is two mechanisms")

    # ---------------------------------------------------------------- the observation reads it
    def test_the_observation_reports_pairs_with_their_instrument_and_names_what_it_could_not_read(self):
        _capture(self.ws, moved=("score", "combo"), still=(),
                 responsive={"score": ["speed-moves-score"]},
                 series={"score": [0, 0, 1, 1, 2, 2, 3, 3], "combo": [0, 0, 5, 5, 9, 9, 12, 12],
                         "fuel": [7, 7, 7, 7, 7, 7, 7, 7]},
                 arms=[_arm("speed-moves-score", node="Main/Player", prop="speed",
                            observable="score")])
        obs = ab.observations(self.ws)
        pair = [r for r in obs.covary if {r["a"], r["b"]} == {"combo", "score"}]
        self.assertEqual(1, len(pair), obs.covary)
        self.assertEqual("coupled", pair[0]["state"])
        self.assertEqual("game", pair[0]["via"], "the game reported both, so that is the bag it came from")
        self.assertTrue(any("fuel" in n for n in obs.covary_notes),
                        "a pair that could not be read must be named, not dropped: %s" % obs.covary_notes)

    def test_the_two_bags_are_never_correlated_across_each_other(self):
        # A node reading and a confession are different instruments; pairing them would let a reporting
        # call look coupled to a harness reading and produce a "shared variable" out of two vocabularies.
        _capture(self.ws, moved=("score",), still=(),
                 series={"score": [0, 0, 1, 1, 2, 2, 3, 3]},
                 read={"score": [0, 0, 5, 5, 9, 9, 12, 12]},
                 arms=[_arm("speed-moves-score", node="Main/Player", prop="speed")])
        obs = ab.observations(self.ws)
        self.assertEqual([], [r for r in obs.covary if r["a"] == r["b"]],
                         "the same name was correlated with itself across bags")

    # ---------------------------------------------------------------- and the abductor uses it
    def propose(self, obs):
        scan = _Scan([("Main/Player", {"speed": 1.0, "shield": 4.0})], ("jump",))
        return ab.propose(scan, obs)

    def test_a_measured_cause_generalises_to_the_fact_moving_with_it(self):
        _capture(self.ws, moved=("score", "combo"), still=(),
                 responsive={"score": ["speed-moves-score"]},
                 series={"score": [0, 0, 1, 1, 2, 2, 3, 3], "combo": [0, 0, 5, 5, 9, 9, 12, 12]},
                 read={"score": [0, 0, 1, 1, 2, 2, 3, 3], "combo": [0, 0, 5, 5, 9, 9, 12, 12]},
                 arms=[_arm("speed-moves-score", node="Main/Player", prop="speed",
                            observable="score")])
        cands, _refused = self.propose(ab.observations(self.ws))
        shared = [c for c in cands if c.origin == "shared-lever" and c.observable == "combo"]
        self.assertTrue(shared, "the loop saw two facts rising together, a lever already measured to move "
                                "one of them, and still had no better idea than guessing from the scan")
        self.assertIn("moved with it", shared[0].why)
        self.assertIn("cheaper than two", shared[0].why)
        self.assertEqual("Main/Player.speed",
                         f"{shared[0].args.get('node')}.{shared[0].args.get('property')}")
        self.assertEqual("combo", shared[0].args.get("observable"),
                         "the claim must test the *unexplained* fact, not the one already explained")
        self.assertTrue(shared[0].fp, "a candidate without a fingerprint cannot be deduped")
        self.assertEqual(shared[0], cands[0], "the generalisation of a measured cause must outrank a guess")

    def test_an_unreadable_pair_produces_no_generalisation(self):
        # Mutation check for "any pair in the file is good enough": the short series are below the
        # sampler's minimum, so the same candidate must NOT appear.
        _capture(self.ws, moved=("score", "combo"), still=(),
                 responsive={"score": ["speed-moves-score"]},
                 series={"score": [0, 1, 2], "combo": [0, 5, 9]},
                 arms=[_arm("speed-moves-score", node="Main/Player", prop="speed",
                            observable="score")])
        cands, _ = self.propose(ab.observations(self.ws))
        self.assertEqual([], [c for c in cands if c.origin == "shared-lever"],
                         "an `insufficient` pair was read as a coupling")

    def test_the_idea_is_a_question_the_counterfactual_lane_can_actually_ask(self):
        # Rank is worthless if the resulting claim cannot be run: it must reach the closed vocabulary and
        # be a two-arm experiment on a real node property.
        _capture(self.ws, moved=("score", "combo"), still=(),
                 responsive={"score": ["speed-moves-score"]},
                 series={"score": [0, 0, 1, 1, 2, 2, 3, 3], "combo": [0, 0, 5, 5, 9, 9, 12, 12]},
                 arms=[_arm("speed-moves-score", node="Main/Player", prop="speed",
                            observable="score")])
        cands, _ = self.propose(ab.observations(self.ws))
        shared = [c for c in cands if c.origin == "shared-lever"][0]
        self.assertIn(shared.kind, ab.PROPOSABLE)
        _claims, problems = cf.validate_all([shared.as_claim_raw()])
        self.assertEqual([], [p for p in problems if shared.id in str(p)],
                         "the abductor queued a claim the counterfactual lane would refuse")


if __name__ == "__main__":
    unittest.main(verbosity=2)
