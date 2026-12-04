"""The experiment allocator (§3.3): which measurement gets the next boot, and who is refused one.

`core/agenda.py` exists because three lanes each held their own boot budget and **nothing compared
them**. A run could spend its one permitted probe on a fresh abductive question while a falsified rule
that blocks the commit bar at both levels sat unmeasured, and a causal claim the model card believed on
one seed was never re-asked — so the gate that refuses to believe it (rule 26) could only fire when two
seeds happened to collide by accident.

The tests below are mostly about *refusals*, because that is where an allocator does its damage: a
spend that is not bounded is a GPU burned on a rumour, and a skip that is not said is a claim silently
left believed.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gamebuilder.core.agenda import BASE_GAIN, Agenda, Item  # noqa: E402
from gamebuilder.core.counterexamples import CounterexampleStore  # noqa: E402

TICK = [1_000_000.0]


def _clock() -> float:
    return TICK[0]


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-agenda-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / ".gamebuilder").mkdir(parents=True, exist_ok=True)
        TICK[0] = 1_000_000.0

    def capture(self, *, cid="speed-moves-score", state="held", seed=7, frames=180,
                scene="res://scenes/main.tscn", protocol="p1", subject_fp="fp1",
                observable="score", name=None, detail_args=None) -> Path:
        """A capture in the shape the engine lane really writes — the agenda reads bytes, never a stub API."""
        d = self.tmp / ".gamebuilder" / "perturb"
        d.mkdir(parents=True, exist_ok=True)
        doc = {"kind": "perturb", "scene": scene, "frames": frames, "seed": seed,
               "protocol": protocol, "subject_fp": subject_fp,
               "claims": [{"id": cid, "kind": "property_effect", "node": "Arena/Snake",
                           "property": "speed", "value": 4, "observable": observable,
                           "predict": "increase"}],
               "verdicts": [dict({"id": cid, "state": state, "kind": "property_effect",
                                  "text": "raising speed raises the score",
                                  "observable": observable},
                                 **({"detail": {"args": dict(detail_args)}} if detail_args else {}))],
               "summary": {"total": 1}}
        f = d / (name or f"main-{protocol}-s{seed}.json")
        f.write_text(json.dumps(doc), encoding="utf-8")
        return f

    def counterexample(self, rule="score-never-falls", scene="res://scenes/main.tscn", seed=7):
        from gamebuilder.core.counterexamples import CounterexampleStore
        store = CounterexampleStore(self.tmp, clock=_clock)
        store.record([{"id": rule, "kind": "monotonic", "state": "fail",
                       "text": "score never falls", "evidence": "sample 4: 10 → 9",
                       "counterexample": {"sequence": [{"action": "jump", "frame": 4}]}}],
                     scene=scene, seed=seed, feature="f1", artefact=".gamebuilder/spec/x.json")
        return store


# ------------------------------------------------------------------ proposals


class ProposeTests(_Case):
    def test_nothing_on_disk_proposes_nothing_rather_than_a_wish(self):
        # The generator that invents work to look busy is the failure this repo already names. An empty
        # artefact directory must produce *no item and a sentence*, not a measurement to pay for.
        items = Agenda(self.tmp, clock=_clock).propose()
        self.assertEqual([], items)

    def test_a_held_claim_with_one_sample_is_offered_a_second_seed(self):
        self.capture()
        items = Agenda(self.tmp, clock=_clock).propose()
        kinds = [i.kind for i in items]
        self.assertIn("reask-cause", kinds, items)
        item = next(i for i in items if i.kind == "reask-cause")
        self.assertEqual("speed-moves-score", item.target)
        self.assertTrue(item.args["claims"], "a re-ask without the original claim args is a new question")
        self.assertEqual("res://scenes/main.tscn", item.args["scene"])
        self.assertEqual(180, item.args["frames"])

    def test_a_claim_that_already_repeated_is_not_asked_a_third_time(self):
        self.capture(name="a.json", seed=7)
        self.capture(name="b.json", seed=8)                 # same protocol, different seed, same answer
        ag = Agenda(self.tmp, clock=_clock)
        items = [i for i in ag.propose() if i.kind == "reask-cause"]
        self.assertEqual([], items, "it already repeated; a third sample is an invoice, not information")

    def test_a_question_asked_twice_without_an_answer_is_a_persisted_reason_not_a_third_boot(self):
        """CrashLoopBackOff's lesson: bounded repetition *and* a persisted, readable reason.

        The reason used to name `.gamebuilder/NEEDS_OPERATOR.md`, which made the loop's own budget
        decision into a human errand; it is now a record the next session and the operator's console
        both read, and the assertion refuses the old wording so the file cannot creep back.
        """
        self.capture()
        ag = Agenda(self.tmp, clock=_clock)
        item = next(i for i in ag.propose() if i.kind == "reask-cause")
        ag.note_spend(item, feature="f1")
        ag.note_spend(item, feature="f2")
        again = Agenda(self.tmp, clock=_clock)
        items = [i for i in again.propose() if i.kind == "reask-cause"]
        self.assertEqual([], items)
        self.assertTrue(any("would not answer it twice" in n for n in again.notes), again.notes)
        self.assertFalse([n for n in again.notes if "NEEDS_OPERATOR" in n],
                         "a budget refusal is a record, not an errand for a person: "
                         + repr(again.notes))
        self.assertFalse((self.tmp / ".gamebuilder" / "NEEDS_OPERATOR.md").exists())

    def test_an_answer_that_was_never_held_buys_no_boot(self):
        # Nothing is believed, so nothing is at risk: re-running a game that never reported the fact is
        # the author's job (wire a reporter), not the allocator's.
        self.capture(state="unevidenced")
        self.assertEqual([], [i for i in Agenda(self.tmp, clock=_clock).propose()
                              if i.kind == "reask-cause"])

    def test_an_open_refutation_outranks_a_new_question_because_it_blocks_the_bar(self):
        self.counterexample()
        from gamebuilder.core.abduction import Candidate, HypothesisLedger
        from gamebuilder.core import counterfactual as cf
        args = {"kind": "property_effect", "node": "Arena/Hat", "property": "spin", "value": 3,
                "observable": "score", "predict": "increase"}
        cand = Candidate(id="spin-moves-score", kind="property_effect",
                         text="raising Arena/Hat.spin raises score", args=args, observable="score",
                         why="score moved and nothing answers to it", origin="unexplained-fact",
                         gain=2.0, complexity=11, cost_boots=1, posterior=None, score=0.9,
                         fp=cf.question_fp("property_effect", args))
        HypothesisLedger(self.tmp).record([cand])
        items = Agenda(self.tmp, clock=_clock).propose()
        self.assertGreaterEqual(len(items), 2, items)
        self.assertEqual("close-counterexample", items[0].kind,
                         "the measurement that unblocks a commit gate must not queue behind a curiosity")
        self.assertGreater(items[0].gain, items[-1].gain)

    def test_identical_bytes_are_not_a_second_opinion(self):
        # The up-to-date check, aimed at epistemics: a rerun whose inputs did not move is the same
        # experiment, and paying twice for it is exactly the livelock the loop already refuses.
        store = self.counterexample()
        ag = Agenda(self.tmp, clock=_clock)
        item = next(i for i in ag.propose() if i.kind == "close-counterexample")
        ag.note_spend(item, feature="f1")
        again = Agenda(self.tmp, clock=_clock)
        self.assertEqual([], [i for i in again.propose() if i.kind == "close-counterexample"])
        self.assertTrue(any("unchanged" in n for n in again.notes), again.notes)
        # …and the moment somebody edits the project, the measurement is worth buying again.
        (self.tmp / "player.gd").write_text("func _ready(): pass\n", encoding="utf-8")
        moved = Agenda(self.tmp, clock=_clock)
        self.assertIn("close-counterexample", [i.kind for i in moved.propose()],
                      "a fix was written and the instrument that can settle it stayed unafforded")
        self.assertEqual(1, len(store.open()))

    def test_unknown_bytes_never_refuse_a_measurement(self):
        # Absence of a fingerprint is unknown, not "unchanged": refusing on unknown is how a gate
        # quietly stops measuring anything at all.
        self.counterexample()
        ag = Agenda(self.tmp, clock=_clock)
        ag._fp = lambda: ""                                    # the probe could not see the tree
        item = next((i for i in ag.propose() if i.kind == "close-counterexample"), None)
        self.assertIsNotNone(item)


# ------------------------------------------------------------------ yields: the feedback edge


class YieldTests(_Case):
    """The allocator's own receipts must be able to overturn the allocator.

    §3.3 asks for resources allocated by expected gain; the previous commit shipped hand-set priors, which
    is a taste with a float on it. These tests make the priors falsifiable: a kind that keeps buying
    silence must sink below a kind that keeps moving a belief, and neither may flatter itself by crediting
    something it did not buy.
    """

    def spend(self, kind, target, *, at=None):
        ag = Agenda(self.tmp, clock=(lambda: float(at)) if at is not None else _clock)
        ag.note_spend(Item(kind=kind, target=target, gain=1.0), feature="f1")
        return ag

    def test_the_second_seed_arrived_and_the_boot_is_credited(self):
        self.capture(name="a.json", seed=7)                 # the sample the design already had
        ag = self.spend("reask-cause", "speed-moves-score")
        self.capture(name="b.json", seed=9)                 # the one the supervisor paid for
        made = ag.reconcile()
        self.assertEqual(1, len(made))
        self.assertEqual("repeated", made[0]["yield"])
        self.assertEqual({"spends": 1, "observed": 1, "wins": 1, "pending": 0, "rate": 1.0},
                         ag.yield_stats()["reask-cause"])

    def test_a_flaky_answer_is_credited_because_it_stopped_a_false_belief(self):
        # `contradicted` is a win on purpose: buying "do not believe this cause" is a result.
        self.capture(name="a.json", seed=7, state="held")
        ag = self.spend("reask-cause", "speed-moves-score")
        self.capture(name="b.json", seed=9, state="refuted")
        made = ag.reconcile()
        self.assertEqual("contradicted", made[0]["yield"])
        self.assertEqual(1, ag.yield_stats()["reask-cause"]["wins"])

    def test_an_ok_engine_pass_that_settled_nothing_is_not_a_win(self):
        # The tool's own verdict never enters here: this reads the artefacts, so a pass that reported
        # success while the second sample never reached disk cannot book itself a result.
        self.capture(name="a.json", seed=7)
        ag = self.spend("reask-cause", "speed-moves-score")
        made = ag.reconcile()
        self.assertEqual("no-sample", made[0]["yield"])
        self.assertEqual(0, ag.yield_stats()["reask-cause"]["wins"])
        self.assertTrue(any("bought nothing" in n for n in ag.notes), ag.notes)

    def test_a_sample_that_predated_the_boot_buys_no_credit(self):
        # Attribution, not vibes: if the box already answered twice before we paid, the win belongs to
        # whoever asked, and our spend is a wasted boot.
        self.capture(name="a.json", seed=7)
        self.capture(name="b.json", seed=9)
        future = time.time() + 10_000.0                     # the spend "happened" after both files
        made = self.spend("reask-cause", "speed-moves-score", at=future).reconcile()
        self.assertEqual("no-sample", made[0]["yield"])

    def test_a_rerun_that_arrived_after_the_rule_closed_buys_nothing(self):
        store = self.counterexample()
        ag = self.spend("close-counterexample", "score-never-falls")
        store.record([{"id": "score-never-falls", "kind": "monotonic", "state": "pass"}],
                     artefact=".gamebuilder/spec/later.json")
        made = ag.reconcile()
        self.assertEqual("settled", made[0]["yield"])
        # …and the same spend, checked against a rule that was closed **before** we paid, is wasted.
        tmp2 = Path(tempfile.mkdtemp(prefix="gb-agenda-before-"))
        self.addCleanup(shutil.rmtree, tmp2, ignore_errors=True)
        (tmp2 / ".gamebuilder").mkdir(parents=True)
        s2 = CounterexampleStore(tmp2, clock=_clock)
        s2.record([{"id": "r", "kind": "monotonic", "state": "fail", "evidence": "10 → 9"}],
                  artefact=".gamebuilder/spec/a.json")
        s2.record([{"id": "r", "kind": "monotonic", "state": "pass"}],
                  artefact=".gamebuilder/spec/b.json")          # closed at _clock's frozen ts
        late = Agenda(tmp2, clock=lambda: time.time() + 10_000.0)
        late.note_spend(Item(kind="close-counterexample", target="r", gain=1.0), feature="f1")
        got = late.reconcile()
        self.assertEqual("settled-before", got[0]["yield"], "we were credited for somebody else's fix")
        self.assertEqual(0, late.yield_stats()["close-counterexample"]["wins"])

    def test_a_reproduced_failure_is_not_credited_as_a_win(self):
        # The rerun confirmed the bug; the bar still breaches and the feature still cannot ship. Crediting
        # it would teach the allocator to keep measuring a defect nobody has fixed.
        self.counterexample()
        ag = self.spend("close-counterexample", "score-never-falls")
        made = ag.reconcile()
        self.assertEqual("reproduced", made[0]["yield"])
        self.assertEqual(0, ag.yield_stats()["close-counterexample"]["wins"])

    def test_reconcile_is_idempotent_and_never_double_counts(self):
        self.capture(name="a.json", seed=7)
        self.capture(name="b.json", seed=9)
        ag = self.spend("reask-cause", "speed-moves-score")
        ag.reconcile()
        ag.reconcile()
        again = Agenda(self.tmp, clock=_clock)
        again.reconcile()
        self.assertEqual(1, again.yield_stats()["reask-cause"]["observed"])

    def test_an_unanswered_probe_reads_as_silence_not_as_an_answer(self):
        from gamebuilder.core.abduction import Candidate, HypothesisLedger
        from gamebuilder.core import counterfactual as cf
        args = {"kind": "property_effect", "node": "Arena/Hat", "property": "spin", "value": 3,
                "observable": "score", "predict": "increase"}
        cand = Candidate(id="spin", kind="property_effect", text="spin raises score", args=args,
                         observable="score", why="unexplained", origin="unexplained-fact", gain=1.0,
                         complexity=9, cost_boots=1, posterior=None, score=0.8,
                         fp=cf.question_fp("property_effect", args))
        HypothesisLedger(self.tmp).record([cand])
        ag = self.spend("probe-hypothesis", cand.fp)
        self.assertEqual("silence", ag.reconcile()[0]["yield"])
        # …and the same probe, once a capture has actually answered it, is credited — same identity both
        # ways, which is the part that would silently rot if the two sides ever flattened a claim apart.
        d = self.tmp / ".gamebuilder" / "perturb"
        d.mkdir(parents=True, exist_ok=True)
        (d / "probe.json").write_text(json.dumps({
            "scene": "res://scenes/main.tscn", "frames": 180, "seed": 3, "protocol": "p",
            "subject_fp": "f",
            "claims": [dict(args, id="spin-moves-score")],
            "verdicts": [{"id": "spin-moves-score", "state": "refuted"}],
            "summary": {"total": 1}}), encoding="utf-8")
        fresh = Agenda(self.tmp, clock=_clock)
        made = [r for r in fresh.reconcile() if r["kind"] == "probe-hypothesis"]
        self.assertEqual(1, len(made), made)
        self.assertEqual("answered", made[0]["yield"])
        self.assertIn("refuted", made[0]["detail"])

    def test_one_lucky_boot_does_not_rewire_the_ranking(self):
        # Under YIELD_MIN outcomes the prior stands, and the item says so — the alternative is a ranking
        # that one accident can rewire.
        self.counterexample()
        self.capture(name="a.json", seed=7)
        self.capture(name="b.json", seed=9)
        ag = Agenda(self.tmp, clock=_clock)
        ag.reconcile()                                   # one outcome for reask-cause only
        items = {i.kind: i for i in ag.propose()}
        self.assertAlmostEqual(BASE_GAIN["close-counterexample"], items["close-counterexample"].gain)
        self.assertIn("below the 3 needed", items["close-counterexample"].why)

    def _plan_that_promised_causes(self) -> None:
        """The design promised causal claims — the condition under which a re-ask is load-bearing.

        Without it the re-ask is honestly worth half as much (nothing in the bar leans on the cause), and
        the ranking comparison below would be measuring that rule instead of the learning one.
        """
        from gamebuilder.core import production as P
        raw = P.defaults("a snake")
        raw["causal_claims"] = [{"kind": "property_effect", "text": "raising speed raises the score",
                                 "node": "Arena/Snake", "property": "speed", "value": "4",
                                 "observable": "score", "predict": "increase", "expect": "",
                                 "tolerance": "0.5", "hold_frames": "", "baseline": "", "setting": "",
                                 "action": ""}]
        P.PlanStore(self.tmp).save(P.validate(raw, description="a snake", source="test"))

    def _past(self, *, reruns_that_paid_off: bool) -> None:
        """A measured history: two rules whose reruns were bought twice each, and two claims whose
        re-asks were bought twice each. Two spends per target is the ceiling (`_spent >= 2` refuses a
        third), which is exactly why the history has to come from several targets and not from hammering
        one question — the bound and the sample size have to be designed together.
        """
        store = CounterexampleStore(self.tmp, clock=_clock)
        for rule in ("r-old-1", "r-old-2"):
            store.record([{"id": rule, "kind": "monotonic", "state": "fail",
                           "evidence": "10 → 9"}], artefact=".gamebuilder/spec/a.json")
            for _ in range(2):
                Agenda(self.tmp, clock=_clock).note_spend(
                    Item(kind="close-counterexample", target=rule, gain=1.0), feature="f1")
        for cid in ("c-old-1", "c-old-2"):
            self.capture(name=f"{cid}-a.json", cid=cid, seed=7)
            self.capture(name=f"{cid}-b.json", cid=cid, seed=9)
            for _ in range(2):
                Agenda(self.tmp, clock=_clock).note_spend(
                    Item(kind="reask-cause", target=cid, gain=1.0), feature="f1")
        if reruns_that_paid_off:
            for rule in ("r-old-1", "r-old-2"):
                store.record([{"id": rule, "kind": "monotonic", "state": "pass"}],
                             artefact=".gamebuilder/spec/later.json")
        # Something in the project moved, or a rerun would be refused as "same bytes" and the ranking
        # question would never be asked at all.
        (self.tmp / "player.gd").write_text("func _ready(): pass\n", encoding="utf-8")

    def _present(self) -> None:
        """What is on offer right now: one open refutation and one believed-but-unrepeated cause."""
        CounterexampleStore(self.tmp, clock=_clock).record(
            [{"id": "r-new", "kind": "monotonic", "state": "fail", "evidence": "10 → 9"}],
            artefact=".gamebuilder/spec/b.json")
        self.capture(name="c-new.json", cid="c-new", seed=21)

    def test_the_allocator_learns_which_measurements_actually_pay_off(self):
        # The mutation check, both directions. A hard-coded prior would rank the refutation first forever
        # and nothing else in the repo would ever notice; this fails the moment the weighting is neutered.
        self._plan_that_promised_causes()
        self._past(reruns_that_paid_off=False)
        self._present()
        items = {i.kind: i for i in Agenda(self.tmp, clock=_clock).propose()}
        self.assertIn("close-counterexample", items)
        self.assertIn("reask-cause", items)
        self.assertGreater(items["reask-cause"].gain, items["close-counterexample"].gain,
                           f"the reruns closed nothing and still rank first: {items}")
        self.assertIn("0/4 of the boots bought for close-counterexample moved a belief",
                      items["close-counterexample"].why)

        fresh = Path(tempfile.mkdtemp(prefix="gb-agenda-learn-"))
        self.addCleanup(shutil.rmtree, fresh, ignore_errors=True)
        self.tmp = fresh
        (fresh / ".gamebuilder").mkdir(parents=True)
        self._plan_that_promised_causes()
        self._past(reruns_that_paid_off=True)
        self._present()
        ranked = Agenda._sort(Agenda(fresh, clock=_clock).propose())
        self.assertEqual("close-counterexample", ranked[0].kind,
                         f"closing refutations pays and still queues second: {ranked}")

    def test_the_why_line_carries_the_evidence_for_its_own_number(self):
        # An operator has to be able to disagree with a gain, which means the number must arrive with the
        # count behind it rather than as a bare float.
        self._plan_that_promised_causes()
        self._past(reruns_that_paid_off=False)
        self._present()
        row = Agenda(self.tmp, clock=_clock).yield_stats()["reask-cause"]
        self.assertEqual({"spends": 4, "observed": 4, "wins": 4, "pending": 0, "rate": 1.0}, row)
        item = next(i for i in Agenda(self.tmp, clock=_clock).propose() if i.kind == "reask-cause")
        self.assertIn("4/4 of the boots bought for reask-cause moved a belief", item.why)

    def test_the_summary_says_how_many_boots_bought_silence(self):
        from gamebuilder.core.agenda import summary
        self.capture(name="a.json", seed=7)
        self.spend("reask-cause", "speed-moves-score")
        self.spend("reask-cause", "speed-moves-score")
        out = summary(self.tmp)
        self.assertEqual(2, out["total"])
        self.assertEqual({"reask-cause": 2}, out["spends"])
        self.assertEqual(2, out["wasted"], "two boots bought nothing and the block said nothing about it")


# ------------------------------------------------------------------ the decision


class DecideTests(_Case):
    def _items(self):
        return [Item(kind="probe-hypothesis", target="q1", gain=0.5, tier="engine",
                     budget="agenda_probe_per_feature"),
                Item(kind="reask-cause", target="c1", gain=2.0, tier="engine",
                     budget="agenda_reask_per_feature"),
                Item(kind="close-counterexample", target="r1", gain=3.0, tier="engine",
                     budget="agenda_rerun_per_feature")]

    def test_the_tier_is_the_constraint_and_gain_only_breaks_ties(self):
        items = self._items() + [Item(kind="triage", target="t", gain=0.1, tier="light")]
        got = Agenda(self.tmp).decide(items, limits={"agenda_spends_per_feature": 4,
                                                     "agenda_reask_per_feature": 2,
                                                     "agenda_rerun_per_feature": 2,
                                                     "agenda_probe_per_feature": 2})
        self.assertEqual("run", got[0].action)
        self.assertEqual("light", got[0].item.tier, "free work lost to heavy work")

    def test_a_refusal_names_the_probe_rather_than_saying_no(self):
        # A bare "no" sends the loop to retry the same call; the number is the instruction.
        got = Agenda(self.tmp).decide(self._items(),
                                      afford=lambda t: (False, "MemAvailable 8.2 GiB < 10.0 GiB floor"),
                                      limits={"agenda_spends_per_feature": 2,
                                              "agenda_reask_per_feature": 1,
                                              "agenda_rerun_per_feature": 1,
                                              "agenda_probe_per_feature": 1})
        self.assertTrue(all(d.action == "refuse" for d in got))
        self.assertIn("MemAvailable 8.2 GiB", got[0].reason)

    def test_the_ceiling_is_a_bound_and_it_says_its_number(self):
        got = Agenda(self.tmp).decide(self._items(),
                                      limits={"__total__": 1, "agenda_spends_per_feature": 1,
                                              "agenda_reask_per_feature": 1,
                                              "agenda_rerun_per_feature": 1,
                                              "agenda_probe_per_feature": 1})
        self.assertEqual(1, sum(1 for d in got if d.action == "run"))
        self.assertIn("agenda ceiling spent (1 of 1 boots this feature)",
              " ".join(d.reason for d in got))

    def test_a_switch_at_zero_refuses_and_names_the_switch(self):
        got = Agenda(self.tmp).decide(self._items(),
                                      limits={"agenda_spends_per_feature": 2,
                                              "agenda_reask_per_feature": 0,
                                              "agenda_rerun_per_feature": 2,
                                              "agenda_probe_per_feature": 2})
        refused = [d for d in got if d.action == "refuse" and d.item.kind == "reask-cause"]
        self.assertEqual(1, len(refused))
        self.assertIn("agenda_reask_per_feature", refused[0].reason)

    def test_nothing_worth_a_boot_says_so_instead_of_returning_silence(self):
        got = Agenda(self.tmp).decide([], )
        self.assertEqual(1, len(got))
        self.assertEqual("refuse", got[0].action)
        self.assertTrue(got[0].reason)


# ------------------------------------------------------------------ the gauge quarantine


class QuarantineTests(_Case):
    def test_a_gauge_that_contradicts_itself_buys_no_boots_until_the_window_closes(self):
        ag = Agenda(self.tmp, clock=_clock)
        self.assertEqual("", ag.gauge_quarantined(max_s=600.0))
        ag.note_gauge_fault(reason="held then refuted on identical bytes and seed 7")
        why = ag.gauge_quarantined(max_s=600.0)
        self.assertIn("instrument fault", why)
        self.assertIn("parked for 600s", why)
        # An unbounded gate is the failure this box already refuses everywhere; expiry lifts the refusal…
        TICK[0] += 601.0
        self.assertEqual("", Agenda(self.tmp, clock=_clock).gauge_quarantined(max_s=600.0))
        # …and expiry erases nothing: the fault stays on disk for a person to read.
        self.assertTrue((self.tmp / ".gamebuilder" / "causal_gauge.json").is_file())
        self.assertIn("seed 7", (self.tmp / ".gamebuilder" / "causal_gauge.json").read_text())

    def test_a_torn_quarantine_file_does_not_bench_the_engine(self):
        p = self.tmp / ".gamebuilder" / "causal_gauge.json"
        p.write_text("{not json", encoding="utf-8")
        ag = Agenda(self.tmp, clock=_clock)
        self.assertEqual("", ag.gauge_quarantined(max_s=600.0))
        self.assertTrue(any("unreadable" in n for n in ag.notes), ag.notes)

    def test_a_fault_free_project_still_gets_its_re_ask(self):
        # Both directions, or the quarantine is just a switch that tends to be on.
        self.capture()
        ag = Agenda(self.tmp, clock=_clock)
        self.assertIn("reask-cause", [i.kind for i in ag.propose()])


# ------------------------------------------------------------------ it may spend, never decide


class NeverGatesTests(unittest.TestCase):
    GATED = ["quality.py", "evidence.py", "acceptance.py", "chips.py", "counterfactual.py",
             "invariants.py", "counterexamples.py", "roadmap.py", "circuit.py", "livelock.py",
             "protocol.py", "insights.py", "lessons.py"]

    def test_no_gate_or_ledger_reads_the_allocator(self):
        # If a ranking function could make a feature pass, the loop's honesty would depend on a float
        # somebody tuned to make a demo look good.
        root = Path(__file__).resolve().parent.parent / "gamebuilder"
        found = 0
        for name in sorted(set(self.GATED)):
            hits = list(root.rglob(name))
            self.assertTrue(hits, f"{name} is not a shipped module any more — this list is stale")
            for path in hits:
                found += 1
                src = path.read_text(encoding="utf-8")
                self.assertNotIn("import agenda", src, f"{name} consults the allocator")
                self.assertNotIn("from .agenda", src, f"{name} consults the allocator")
                self.assertNotIn("from ..core.agenda", src, f"{name} consults the allocator")
        self.assertGreater(found, 8, "the scan read nothing and therefore proved nothing")

    def test_the_allocator_imports_no_gate_itself(self):
        src = (Path(__file__).resolve().parent.parent / "gamebuilder" / "core" / "agenda.py") \
            .read_text(encoding="utf-8")
        for banned in ("quality", "evidence", "acceptance", "registry", "tools.", "agent"):
            self.assertNotIn(f"from .{banned}", src, f"the allocator reaches for {banned}")
            self.assertNotIn(f"import {banned}", src, f"the allocator reaches for {banned}")


# ------------------------------------------------------------------ the lane, in the factory


class _LaneCase(unittest.TestCase):
    def setUp(self) -> None:
        from gamebuilder.config import load_config
        from gamebuilder.core import factory as F
        from gamebuilder.core.roadmap import Roadmap
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-agenda-lane-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cfg = load_config(workspace=self.tmp)
        cfg.autopilot.idle_sleep_s = 0.0
        cfg.autopilot.minutes_per_feature = 0.0
        cfg.autopilot.causal_probe_per_run = 0
        cfg.autopilot.abduction_probe_per_run = 0
        self.ledger = Roadmap(self.tmp / ".gamebuilder" / "roadmap.json",
                              self.tmp / "docs" / "ROADMAP.md")
        self.ledger.set_seed("neon snake")
        self.gf = F.GameFactory(cfg, self.ledger, reporter=lambda m: None, sleep=lambda s: None)
        self.F = F
        self.calls: list = []

    def feature(self):
        return self.ledger.add("playable core", detail="move and score", priority=1)

    def out(self, f):
        return self.F.FeatureOutcome(seq=1, feature_id=f.id, title=f.title)

    def stub(self, ok=True, summary=None):
        from gamebuilder.tools.base import ToolResult

        def call(name, args):
            self.calls.append((name, args))
            return ToolResult(ok, "ran", data={"summary": summary or {"total": 1, "held": 1},
                                               "seed": args.get("seed")}, kind="ok")
        self.gf._tool_call = call

    def capture(self, **over):
        d = self.tmp / ".gamebuilder" / "perturb"
        d.mkdir(parents=True, exist_ok=True)
        doc = {"kind": "perturb", "scene": "res://scenes/main.tscn", "frames": 180, "seed": 7,
               "protocol": "p1", "subject_fp": "fp1",
               "claims": [{"id": "speed-moves-score", "kind": "property_effect",
                           "node": "Arena/Snake", "property": "speed", "value": 4,
                           "observable": "score", "predict": "increase"}],
               "verdicts": [{"id": "speed-moves-score", "state": "held", "kind": "property_effect",
                             "observable": "score"}], "summary": {"total": 1}}
        doc.update(over)
        (d / "main-s7.json").write_text(json.dumps(doc), encoding="utf-8")


class FactoryAgendaLaneTests(_LaneCase):
    def test_the_allocator_buys_the_second_seed_under_a_different_seed_and_bills_it(self):
        self.capture()
        self.stub()
        f = self.feature()
        lines = self.gf._agenda_lane(f, self.out(f))
        self.assertTrue(any("re-ask" in l for l in lines), lines)
        self.assertEqual(1, len(self.calls), self.calls)
        name, args = self.calls[0]
        self.assertEqual("godot_cli_perturb", name)
        self.assertEqual(4242 + 7919, args["seed"], "a re-ask under the same seed is the same sample")
        self.assertEqual("supervisor:agenda", args["role"], "the team did not run this; the supervisor did")
        rows = self.ledger_rows()
        agenda = [r for r in rows if r.get("role") == "supervisor:agenda"]
        self.assertTrue(agenda, rows)
        row = agenda[0]
        self.assertEqual(1, row["tool_calls"])
        self.assertEqual(0, row["reads"], "an engine pass is not a read")
        self.assertIn("reask-cause", row["note"])
        self.assertIn("speed-moves-score", row["note"])
        self.assertIsInstance(row["engine_passes"], int,
                             "the seat was sampled around the call, so the boot count is a measurement")
        self.assertEqual(0, row["engine_passes"], "the stub booted nothing; the honest figure is 0")

    def ledger_rows(self):
        p = self.tmp / ".gamebuilder" / "run_metrics.jsonl"
        return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()] \
            if p.is_file() else []

    def test_an_unreadable_seat_counter_bills_unknown_and_never_a_confident_zero(self):
        # AGENTS.md rule 15: the boot count is sampled from `safety/gpu.py` around the call, and when
        # the gate cannot answer the figure is *unknown*. A zero here would tell an operator that today's
        # agenda cost the box nothing, which is the flattering-number bug this file has been burned by
        # twice already.
        self.capture()
        from gamebuilder.tools.base import ToolResult
        from gamebuilder.safety import gpu

        def call(name, args):
            return ToolResult(True, "ran", data={"summary": {"total": 1, "held": 1}}, kind="ok")
        self.gf._tool_call = call
        real = gpu.GATE.acquisitions
        gpu.GATE.acquisitions = lambda: (_ for _ in ()).throw(RuntimeError("gate wedged"))
        self.addCleanup(setattr, gpu.GATE, "acquisitions", real)
        f = self.feature()
        self.gf._agenda_lane(f, self.out(f))
        row = [r for r in self.ledger_rows() if r.get("role") == "supervisor:agenda"][0]
        self.assertIsNone(row["engine_passes"], row)

    def test_the_receipt_survives_a_boot_that_raises(self):
        # The receipt is written **before** the pass: a spend that was never billed is a spend nobody
        # can bound, and the second attempt on the same target is what the bound exists to stop.
        self.capture()

        def boom(name, args):
            raise RuntimeError("engine wedged")
        self.gf._tool_call = boom
        f = self.feature()
        lines = self.gf._agenda_lane(f, self.out(f))
        self.assertTrue(any("agenda spend failed" in l for l in lines), lines)
        text = (self.tmp / ".gamebuilder" / "agenda.jsonl").read_text(encoding="utf-8")
        self.assertIn("reask-cause", text)

    def test_the_allocator_cannot_widen_a_role_and_cannot_veto_a_feature(self):
        self.capture()
        self.stub()
        f = self.feature()
        role = self.gf.roles["engineer"]
        before = set(role.allow)
        out = self.out(f)
        self.gf._agenda_lane(f, out)
        self.assertEqual(set(role.allow), before, "a spending decision widened what a role may call")
        self.assertNotEqual("unverified", out.status, "the allocator vetoed a feature")
        self.assertFalse([x for x in out.flags if x.startswith("structural gate")])

    def test_a_run_that_must_ask_a_human_spends_nothing(self):
        # The lane does not answer an approval question on somebody's behalf.
        self.capture()
        self.stub()

        class _S:
            auto_approve = False
        self.gf._release_harness = type("H", (), {"cfg": type("C", (), {"safety": _S()})()})()
        f = self.feature()
        lines = self.gf._agenda_lane(f, self.out(f))
        self.assertEqual([], self.calls, "a heavy pass was launched that a human had to approve")
        self.assertTrue(any("approval" in l for l in lines), lines)

    def test_the_lane_is_a_switch_and_the_old_behaviour_survives_it(self):
        # `--no-agenda` must be a real off: no calls, and the abductive lane keeps the probe budget it
        # had before the allocator existed.
        self.capture()
        self.stub()
        self.gf.cfg.autopilot.agenda_lane = False
        self.assertEqual([], self.gf._agenda_lane(self.feature(), self.out(self.feature())))
        self.assertEqual([], self.calls)
        self.assertFalse(self.gf._agenda_owns_probe())

    def test_a_gauge_at_fault_buys_no_causal_boot(self):
        self.capture()
        self.stub()
        Agenda(self.tmp).note_gauge_fault(reason="identical bytes and seed answered twice")
        f = self.feature()
        out = self.out(f)
        lines = self.gf._agenda_lane(f, out)
        self.assertEqual([], self.calls, "the allocator paid a boot to a gauge that contradicts itself")
        said = " | ".join(list(lines) + list(out.flags))
        self.assertIn("instrument fault", said, said)


    def test_the_feed_says_what_the_boots_achieved_not_only_what_they_bought(self):
        # One voice for one fact: the same measured tally has to reach the terminal, not only the JSONL.
        self.capture()
        self.stub()
        f = self.feature()
        out = self.out(f)
        self.gf._agenda_lane(f, out)
        flags = " | ".join(out.flags)
        self.assertIn("agenda gains:", flags, flags)
        self.assertIn("reask-cause", flags)
        self.assertIn("measured from the captures", flags)

    def test_the_cost_block_reports_the_boots_that_bought_silence(self):
        # An operator reading `gamebuilder` afterwards must be able to see that five boots moved one
        # belief, rather than being shown five measurements.
        from gamebuilder import report
        from gamebuilder.core.agenda import Agenda
        from gamebuilder.core.agenda import Item as _Item
        ag = Agenda(self.tmp)
        for target in ("a", "b", "c"):
            ag.note_spend(_Item(kind="reask-cause", target=target, gain=2.0), feature="f1")
        ag.reconcile()                                       # nothing on disk to answer them
        # The block reads the team's own ledger and stays silent when nothing ran, so the run has to have
        # cost something before it will talk about what it cost.
        self.gf.metrics.role(feature="f1", role="qa", tool_calls=1, calls=["godot_cli_test"])
        lines = "\n".join(report.cost_lines(self.gf))
        self.assertIn("measurement(s) bought by the supervisor", lines)
        self.assertIn("agenda gains", lines)
        self.assertIn("bought silence", lines, lines)


if __name__ == "__main__":
    unittest.main()


class RevisitTests(_Case):
    """§3.5's larger loop: a rejected hypothesis acquiring relevance again, *on measurement*.

    The paper's own wording is "identify contexts in which rejected or marginal hypotheses acquire new
    explanatory relevance". The cheap reading of that is a loop that re-runs its favourites; the honest
    reading needs two facts from disk — the observable still has **no** explanation, and the bytes the
    rejection was earned against are gone. Both are asserted here, plus the bound: one revisit per
    hypothesis per set of bytes, and its target carries those bytes so an unrelated earlier revisit can
    never satisfy the cap.
    """

    ARGS = {"node": "Arena/Snake", "property": "speed", "value": 4, "predict": "increase"}

    def setUp(self):
        super().setUp()
        (self.tmp / "project.godot").write_text("[application]\n", encoding="utf-8")

    def proposed(self, **over):
        return {i.kind: i for i in Agenda(self.tmp, clock=_clock).propose(**over)}

    def test_a_rejection_whose_bytes_are_gone_buys_one_question(self):
        self.capture(state="refuted", subject_fp="oldbytes-1234567890", detail_args=self.ARGS)
        item = self.proposed().get("revisit-refuted")
        self.assertIsNotNone(item, "a rejected hypothesis about an unexplained fact was left buried")
        self.assertEqual("engine", item.tier, "it is a boot, and boots are budgeted")
        self.assertEqual("agenda_revisit_per_feature", item.budget)
        self.assertIn("no explanation anyone has measured", item.why)
        self.assertIn("bytes that no longer exist", item.why)
        # the question re-asked is the *registered* one, byte for byte — not a new experiment invented
        # by the allocator to look busy
        claim = item.args["claims"][0]
        self.assertEqual("Arena/Snake", claim["node"])
        self.assertEqual(4, claim["value"])
        self.assertEqual("increase", claim["predict"])

    def test_the_same_bytes_make_it_a_recalibration_and_it_is_not_bought(self):
        from gamebuilder.core.counterfactual import subject_fingerprint
        cur = subject_fingerprint(self.tmp)
        self.capture(state="refuted", subject_fp=cur, detail_args=self.ARGS)
        ag = Agenda(self.tmp, clock=_clock)
        items = ag.propose()
        self.assertNotIn("revisit-refuted", {i.kind for i in items})
        self.assertTrue(any("these very bytes" in n for n in ag.notes),
                        f"the refusal must be said, not silently swallowed: {ag.notes}")

    def test_a_fact_that_already_has_a_cause_is_not_reopened(self):
        # The held claim may be about the same observable from a *different* experiment; that is the
        # point of reading all captures rather than the newest one.
        self.capture(name="old.json", state="refuted", subject_fp="olddb", detail_args=self.ARGS)
        self.capture(name="new.json", state="held", subject_fp="newbytes")
        self.assertNotIn("revisit-refuted", self.proposed(),
                         "an explained fact does not need a second hypothesis dug up for it")

    def test_a_rejection_at_bytes_we_cannot_read_about_is_unknown_not_revival(self):
        self.capture(state="refuted", subject_fp="", detail_args=self.ARGS)
        ag = Agenda(self.tmp, clock=_clock)
        ag.propose()
        self.assertNotIn("revisit-refuted", {i.kind for i in ag.propose()})
        self.assertTrue(any("unknown" in n for n in ag.notes), ag.notes)

    def test_a_question_the_capture_cannot_reproduce_is_refused_rather_than_invented(self):
        self.capture(state="refuted", subject_fp="olddb")        # no detail.args on the verdict
        ag = Agenda(self.tmp, clock=_clock)
        ag.propose()
        self.assertNotIn("revisit-refuted", {i.kind for i in ag.propose()})
        self.assertTrue(any("cannot reproduce" in n for n in ag.notes), ag.notes)

    def test_one_revisit_per_hypothesis_per_bytes_and_the_bound_is_said(self):
        self.capture(state="refuted", subject_fp="olddb", detail_args=self.ARGS)
        ag = Agenda(self.tmp, clock=_clock)
        item = next(i for i in ag.propose() if i.kind == "revisit-refuted")
        ag.note_spend(item, feature="f1")
        again = Agenda(self.tmp, clock=_clock)
        self.assertNotIn("revisit-refuted", {i.kind for i in again.propose()})
        self.assertTrue(any("already re-asked once" in n for n in again.notes), again.notes)

    def test_a_quarantined_gauge_buys_no_revival(self):
        self.capture(state="refuted", subject_fp="olddb", detail_args=self.ARGS)
        ag = Agenda(self.tmp, clock=_clock)
        ag.note_gauge_fault(reason="answered two ways at one seed")
        self.assertNotIn("revisit-refuted", {i.kind for i in ag.propose()},
                         "the instrument cannot be trusted and the boot was spent anyway")

    def test_the_boot_is_judged_by_whether_the_rejection_survived(self):
        self.capture(name="a.json", state="refuted", subject_fp="olddb", detail_args=self.ARGS)
        ag = Agenda(self.tmp, clock=_clock)
        item = next(i for i in ag.propose() if i.kind == "revisit-refuted")
        ag.note_spend(item, feature="f1")
        self.capture(name="b.json", state="held", subject_fp="newbytes")   # the new bytes agree
        made = ag.reconcile()
        self.assertEqual("re-explained", made[0]["yield"], made)
        self.assertEqual(1, ag.yield_stats()["revisit-refuted"]["wins"])

    def test_a_rejection_that_survives_is_recorded_as_no_win(self):
        self.capture(name="a.json", state="refuted", subject_fp="olddb", detail_args=self.ARGS)
        ag = Agenda(self.tmp, clock=_clock)
        item = next(i for i in ag.propose() if i.kind == "revisit-refuted")
        ag.note_spend(item, feature="f1")
        self.capture(name="b.json", state="refuted", subject_fp="newbytes")
        made = ag.reconcile()
        self.assertEqual("still-refuted", made[0]["yield"], made)
        self.assertEqual(0, ag.yield_stats()["revisit-refuted"]["wins"],
                         "a rejection that survived the new bytes bought nothing; the allocator must "
                         "learn that, not be told it won")


class RevisitCannotAdjudicateTests(_Case):
    """The allocator's powers did not grow with the new kind: it may pay to ask, and nothing else.

    A lane that can re-ask a rejected hypothesis is one boot away from a lane that can *un-reject* it by
    fiat — which is exactly how a closed loop launders its own earlier verdicts. So the assertions are
    about what stays untouched while the lane runs.
    """

    ARGS = {"node": "Arena/Snake", "property": "speed", "value": 4, "predict": "increase"}

    def setUp(self):
        super().setUp()
        (self.tmp / "project.godot").write_text("[application]\\n", encoding="utf-8")

    def test_proposing_and_spending_changes_no_belief_and_opens_no_work(self):
        from gamebuilder.core import counterfactual as cf
        from gamebuilder.core.model import ModelStore
        self.capture(state="refuted", subject_fp="olddb", detail_args=self.ARGS)
        before = ModelStore(self.tmp / "GodotProject").build(subject_fp="newbytes")
        open_before = [c.id for c in cf.CausalLedger(self.tmp).open("f1")]
        ag = Agenda(self.tmp, clock=_clock)
        items = [i for i in ag.propose() if i.kind == "revisit-refuted"]
        self.assertEqual(1, len(items))
        ag.note_spend(items[0], feature="f1")
        after = ModelStore(self.tmp / "GodotProject").build(subject_fp="newbytes")
        self.assertEqual([b.observable for b in before.beliefs], [b.observable for b in after.beliefs])
        self.assertEqual([b.held for b in before.beliefs], [b.held for b in after.beliefs],
                         "the card started believing a claim nobody measured")
        self.assertEqual(open_before, [c.id for c in cf.CausalLedger(self.tmp).open("f1")])

    def test_the_kind_is_named_where_a_maintainer_will_look_for_it(self):
        # `KINDS` is the single list the CLI, the feed and the tests read; a kind that is not in it is a
        # capability that exists in one file and nowhere else.
        from gamebuilder.core.agenda import BASE_GAIN, KINDS
        self.assertIn("revisit-refuted", KINDS)
        self.assertIn("revisit-refuted", BASE_GAIN)
        self.assertEqual(sorted(KINDS), sorted(BASE_GAIN),
                         "a kind without a prior is a kind nobody ranked")
