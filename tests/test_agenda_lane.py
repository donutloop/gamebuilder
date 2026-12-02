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

from gamebuilder.core.agenda import Agenda, Item  # noqa: E402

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
                observable="score", name=None) -> Path:
        """A capture in the shape the engine lane really writes — the agenda reads bytes, never a stub API."""
        d = self.tmp / ".gamebuilder" / "perturb"
        d.mkdir(parents=True, exist_ok=True)
        doc = {"kind": "perturb", "scene": scene, "frames": frames, "seed": seed,
               "protocol": protocol, "subject_fp": subject_fp,
               "claims": [{"id": cid, "kind": "property_effect", "node": "Arena/Snake",
                           "property": "speed", "value": 4, "observable": observable,
                           "predict": "increase"}],
               "verdicts": [{"id": cid, "state": state, "kind": "property_effect",
                             "observable": observable}],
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

    def test_a_question_asked_twice_without_an_answer_is_a_note_for_a_person_not_a_third_boot(self):
        # CrashLoopBackOff's lesson: bounded repetition *and* a persisted, human-readable reason.
        self.capture()
        ag = Agenda(self.tmp, clock=_clock)
        item = next(i for i in ag.propose() if i.kind == "reask-cause")
        ag.note_spend(item, feature="f1")
        ag.note_spend(item, feature="f2")
        again = Agenda(self.tmp, clock=_clock)
        items = [i for i in again.propose() if i.kind == "reask-cause"]
        self.assertEqual([], items)
        self.assertTrue(any("NEEDS_OPERATOR" in n or "would not answer it twice" in n
                            for n in again.notes), again.notes)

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


if __name__ == "__main__":
    unittest.main()
