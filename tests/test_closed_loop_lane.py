"""The closed-loop paper's four extra demands, asserted.

`tests/test_spec_lane.py` covers the invariant vocabulary and the counterexample ledger. This file
covers the four mechanisms Zenil et al. (2026) asks for that the harness did not have before, each
one aimed at a way a self-grading loop drifts:

* **pre-registration** (§3.2, "a unified formal language that machines can interpret and execute
  deterministically"): the experiment is written down *before* the box runs it, so a rerun cannot ask
  a weaker question after learning the answer — `core/protocol.py`;
* **`irreproducible` and `inconsistent` as knowledge states** (Figure 3 sorts background knowledge
  into positive/negative/inconsistent/irreproducible): when the same protocol, bytes and seed give two
  answers, the *instrument* is the suspect and gets quarantined — the loop must not staff a fix for a
  bug the box invented, `core/counterexamples.py`;
* **recalibration** (§3.2, an un-instrumented loop "operates within a self-referential data loop,
  potentially leading to epistemic drift"; what prevents it is "measurement, and recalibration"): a
  claim settled against different bytes goes back in the queue rather than being remembered,
  `GapLedger.recalibrate` + `Broker._recalibrate`;
* **algorithmic experiment selection** (§3.3, "allocate experimental resources such that expected
  epistemic gain is maximized", and the empirical claim that algorithmic selection beats human
  intuition): inside a cost tier — never across one — the most informative claim goes first,
  `Broker.gain`.

Nothing here can make a feature pass. The pre-registration lane refuses, the quarantine refuses, the
recalibration re-asks. The bar still decides, and only from captures.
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

from gamebuilder.core import counterexamples                                    # noqa: E402
from gamebuilder.core.broker import ExecResult                                   # noqa: E402
from gamebuilder.core.counterexamples import CounterexampleStore            # noqa: E402
from gamebuilder.core.gaps import OPEN, SETTLED, GapLedger                  # noqa: E402
from gamebuilder.core.protocol import (Protocol, ProtocolStore,              # noqa: E402
                                       capture_stamp, rule_fingerprint)
from tests.test_broker_lane import StubPlan, _Case                      # noqa: E402


def rule(kind="monotonic", rid="score-never-falls", **args):
    """A rule the vocabulary accepts — `monotonic` needs a subject, and an invalid rule would be
    refused before the protocol lane was ever consulted, testing nothing."""
    args.setdefault("subject", "score")
    return {"kind": kind, "text": f"{rid} holds", "id": rid, **args}


class ProtocolRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-protocol-"))
        self.store = ProtocolStore(self.tmp)

    def _proto(self, rules=("a", "b"), trials=4, frames=180, scene="res://scenes/main.tscn",
               shrink=False, project="bytes-1"):
        return Protocol(scene=scene, rules=list(rules), trials=trials, frames=frames, seed=7,
                        deep_shrink=shrink, project=project)

    def test_the_same_experiment_about_different_bytes_is_the_same_experiment(self):
        """Otherwise every edit would licence a fresh, unrestricted protocol — the loophole that
        makes the whole lane decorative."""
        a = self._proto(project="bytes-1").fingerprint()
        b = self._proto(project="bytes-2").fingerprint()
        self.assertEqual(a, b)

    def test_dropping_a_rule_after_the_answer_is_known_is_refused_by_name(self):
        self.store.register(self._proto(), feature="f1")
        ok, kind, why = self.store.drift(self._proto(rules=("a",)), feature="f1")
        self.assertFalse(ok)
        self.assertEqual(kind, "rules-dropped")
        self.assertIn("pre-registered with 2 rule", why)
        self.assertIn("never removed", why)

    def test_adding_a_rule_is_a_wider_experiment_and_is_allowed(self):
        self.store.register(self._proto(rules=("a",)), feature="f1")
        ok, kind, why = self.store.drift(self._proto(rules=("a", "b")), feature="f1")
        self.assertTrue(ok, why)

    def test_the_sampling_may_not_shrink_after_the_answer_is_known(self):
        self.store.register(self._proto(trials=6, frames=200), feature="f1")
        for weaker in (self._proto(trials=1), self._proto(frames=20)):
            ok, kind, why = self.store.drift(weaker, feature="f1")
            self.assertFalse(ok, "a rerun with less sampling settled the question")
            self.assertIn("may not shrink", why)

    def test_turning_the_shrinker_off_is_refused_because_a_repro_must_stay_minimal(self):
        self.store.register(self._proto(shrink=True), feature="f1")
        ok, kind, why = self.store.drift(self._proto(shrink=False), feature="f1")
        self.assertFalse(ok)
        self.assertEqual(kind, "shrink-dropped")

    def test_another_scene_is_a_new_registration_not_an_amendment(self):
        self.store.register(self._proto(), feature="f1")
        ok, kind, why = self.store.drift(self._proto(scene="res://scenes/menu.tscn"), feature="f1")
        self.assertTrue(ok, "a new scene is legitimate work")
        self.assertEqual(kind, "new-scene")
        self.assertIn("new registration", why)

    def test_registering_the_identical_plan_twice_is_one_line_not_a_flood(self):
        self.store.register(self._proto(), feature="f1")
        second = self.store.register(self._proto(), feature="f1")
        self.assertTrue(second.get("reprint"))
        lines = [json.loads(x) for x in
                 (self.tmp / ".gamebuilder" / "protocols.jsonl").read_text().splitlines() if x.strip()]
        self.assertEqual(len(lines), 1, "the register is an audit trail, not a log")

    def test_a_torn_register_is_kept_not_overwritten(self):
        p = self.tmp / ".gamebuilder" / "protocols.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"ev": "protocol", "fp": "x"}\nnot json\n', encoding="utf-8")
        _recs, notes = self.store._read()
        self.assertTrue(any("torn" in n for n in notes), notes)
        self.store.quarantine("torn")
        self.assertTrue(p.with_suffix(".jsonl.corrupt").is_file(),
                        "the bytes that prove what was agreed must survive")

    def test_a_capture_that_is_not_the_agreed_experiment_says_so(self):
        proto = self._proto()
        stale = {"fp": "something-else"}
        stamp = capture_stamp(proto, stale)
        self.assertFalse(stamp["agreed"])
        self.assertEqual(stamp["protocol"], proto.fingerprint())
        self.assertTrue(capture_stamp(proto, {"fp": proto.fingerprint()})["agreed"])
        # Nothing registered yet (a first measurement) is not a contradiction.
        self.assertTrue(capture_stamp(proto, None)["agreed"])

    def test_rule_fingerprints_are_spelled_one_way(self):
        a = rule_fingerprint("monotonic", "score", {"subject": "score"})
        b = rule_fingerprint("monotonic", "score", {"subject": "score"})
        self.assertEqual(a, b, "two spellings of a rule id would be two judges")
        self.assertNotEqual(a, rule_fingerprint("monotonic", "score", {"subject": "hi_score"}))


class WeakenedExperimentRefusalTests(unittest.TestCase):
    """The refusal must arrive before the GPU seat, or the refusal cost something."""

    def setUp(self):
        from gamebuilder.caps import Caps
        from gamebuilder.config import load_config
        from gamebuilder.safety.guard import Guard
        from gamebuilder.safety.sandbox import WorkspaceJail
        from gamebuilder.safety.watchdog import MemoryWatchdog
        from gamebuilder.tools.godot_cli import GodotCLI
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-protocol-cli-"))
        proj = self.tmp / "GodotProject"
        proj.mkdir(parents=True)
        (proj / "project.godot").write_text(
            '[application]\n\nrun/main_scene="res://scenes/main.tscn"\n'
            '[input]\n\nmove_up={\n"events": [Object(InputEventKey,"pressed":true)]\n}\n',
            encoding="utf-8")
        (proj / "scenes").mkdir()
        (proj / "scenes" / "main.tscn").write_text("[gd_scene format=3]\n", encoding="utf-8")
        self.cfg = load_config(workspace=self.tmp)
        self.cfg.host.emergency_gib = 0.5
        self.cfg.host.critical_gib = 1.0
        jail = WorkspaceJail(self.tmp, self.cfg.safety.deny_write_globs)
        caps = Caps(self.cfg, self.tmp, spawn_probes=False)
        self.cli = GodotCLI(self.cfg, caps, jail, MemoryWatchdog.from_cfg(self.cfg.host),
                            Guard(), journal=None)
        self.booted = []

        def spy(name):
            # Records that the engine lane was entered. Raising here would test the stub, not the gate.
            def fn(*a, **k):
                self.booted.append(name)
                if name != "_spec_run":
                    return None
                from gamebuilder.tools.godot_log import GodotVerdict
                spec = {"kind": "spec", "scene": "res://scenes/main.tscn", "seed": 1,
                        "trials": [{"index": 0, "seed": 1, "frames": 10, "recorder": True,
                                   "values": {}, "lists": {}, "states": {}, "events": [],
                                   "schedule": [], "nodes": []}]}
                v = GodotVerdict(kind="spec", ok=True, exit_code=0, spec=spec)
                return v, dict(spec)
            return fn

        for name in ("_ensure_script", "_ensure_imported", "_spec_run"):
            setattr(self.cli, name, spy(name))

    def _call(self, rules, **kw):
        return self.cli.spec_check(invariants=rules, feature="f1", **kw)

    def test_a_first_measurement_is_registered_and_attempted(self):
        res = self._call([rule()])
        self.assertNotEqual(getattr(res, "kind", ""), "protocol-drift")
        self.assertIn("_spec_run", self.booted, "the gate refuses; it must not also block the work")
        lines = self._registered_lines()
        self.assertEqual(len(lines), 1, "the experiment was run without being written down first")
        self.assertEqual(lines[0]["ev"], "protocol")
        self.assertEqual(len(lines[0]["rules"]), 1)
        self.assertRegex(lines[0]["rules"][0], r"^[0-9a-f]{12}$",
                         "the register carries rule identities the drift check can recompute")

    def _registered_lines(self):
        f = self.tmp / ".gamebuilder" / "protocols.jsonl"
        return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]

    def test_the_rerun_that_drops_the_awkward_rule_never_reaches_the_engine(self):
        first = self._call([rule(rid="score"), rule(rid="cells")])
        self.booted.clear()
        self.assertNotEqual(getattr(first, "kind", ""), "protocol-drift")
        res = self._call([rule(rid="score")])                     # "cells" quietly gone
        self.assertEqual(getattr(res, "kind", ""), "protocol-drift")
        self.assertFalse(res.ok)
        self.assertIn("pre-registered", res.error or "")
        self.assertEqual(self.booted, [], "a weakened experiment must not cost a GPU seat")

    def test_the_rerun_that_halves_the_trials_is_refused_too(self):
        self._call([rule()], trials=6, frames=240)
        self.booted.clear()
        res = self._call([rule()], trials=1, frames=240)
        self.assertEqual(getattr(res, "kind", ""), "protocol-drift")
        self.assertIn("trials", (res.error or "").lower())
        self.assertEqual(self.booted, [])


class UnattributedCaptureTests(unittest.TestCase):
    """A capture from an experiment nobody agreed to is not a green tick — it is no capture."""

    def setUp(self):
        from gamebuilder.config import load_config
        from gamebuilder.core import factory as F
        from gamebuilder.core.roadmap import Roadmap
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-protocol-factory-"))
        cfg = load_config(workspace=self.tmp)
        self.ledger = Roadmap(self.tmp / ".gamebuilder" / "roadmap.json",
                              self.tmp / "docs" / "ROADMAP.md")
        self.ledger.set_seed("neon snake")
        self.gf = F.GameFactory(cfg, self.ledger, reporter=lambda m: None, sleep=lambda s: None)

    def _write(self, doc):
        d = self.tmp / ".gamebuilder" / "spec"
        d.mkdir(parents=True, exist_ok=True)
        (d / "main.json").write_text(json.dumps(doc), encoding="utf-8")

    def test_a_drifted_capture_reports_nothing_measured(self):
        good = {"scene": "res://scenes/main.tscn", "trials": 3, "seed": 1,
                "summary": {"total": 2, "passed": 2, "failed": 0, "unevidenced": 0},
                "verdicts": [{"id": "a", "kind": "nodes_exist", "state": "pass"},
                             {"id": "b", "kind": "input_mapped", "state": "pass"}],
                "protocol": "fp-ran", "protocol_registered": "fp-registered", "agreed": False}
        self._write(good)
        state = self.gf._spec_state(0.0)
        self.assertFalse(state["spec_ran"], "an unagreed capture was credited as a measurement")
        self.assertIn("pre-registered", state["spec_summary"])
        self.assertEqual(state["spec_failed"], [])

    def test_an_agreed_capture_still_counts(self):
        good = {"scene": "res://scenes/main.tscn", "trials": 3, "seed": 1,
                "summary": {"total": 2, "passed": 2, "failed": 0, "unevidenced": 0},
                "verdicts": [{"id": "a", "kind": "nodes_exist", "state": "pass"},
                             {"id": "b", "kind": "input_mapped", "state": "pass"}],
                "protocol": "fp-x", "protocol_registered": "fp-x", "agreed": True}
        self._write(good)
        state = self.gf._spec_state(0.0)
        self.assertTrue(state["spec_ran"])
        self.assertEqual(state["spec_rules"], 2)
        self.assertEqual(state["spec_protocol"], "fp-x")


class IrreproducibilityTests(unittest.TestCase):
    """Two answers to one question, asked the same way: the box is the suspect."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-repro-"))
        self.store = CounterexampleStore(self.tmp)

    def _v(self, state, rid="score-never-falls"):
        return {"id": rid, "kind": "monotonic", "state": state, "evidence": "x", "text": "t"}

    def test_agreeing_observations_are_quiet(self):
        for _ in range(3):
            self.store.note_observations([self._v("pass")], protocol="p1", project="b1", seed=3)
        self.assertEqual(self.store.faults(), [])
        self.assertEqual(self.store.quarantined(), {})

    def test_a_contradiction_is_a_fault_not_a_bug_report(self):
        self.store.note_observations([self._v("pass")], protocol="p1", project="b1", seed=3)
        self.store.note_observations([self._v("fail")], protocol="p1", project="b1", seed=3)
        faults = self.store.faults()
        self.assertEqual(len(faults), 1, "the instrument contradicted itself and nothing was recorded")
        self.assertIn("same protocol/project/seed", faults[0]["why"])
        self.assertEqual(self.store.quarantined().get("engine"),
                         "it contradicted itself on `score-never-falls` with identical inputs")

    def test_different_bytes_or_a_different_seed_is_not_a_contradiction(self):
        self.store.note_observations([self._v("pass")], protocol="p1", project="b1", seed=3)
        self.store.note_observations([self._v("fail")], protocol="p1", project="b2", seed=3)
        self.store.note_observations([self._v("pass")], protocol="p1", project="b1", seed=3)
        self.store.note_observations([self._v("fail")], protocol="p1", project="b1", seed=4)
        self.assertEqual(self.store.faults(), [],
                         "the loop would have quarantined a working instrument over a real code change")

    def test_an_unreported_rule_is_absence_and_never_an_observation(self):
        self.store.note_observations([self._v("pass")], protocol="p1", project="b1", seed=1)
        self.store.note_observations([self._v("unevidenced")], protocol="p1", project="b1", seed=1)
        self.assertEqual(self.store.faults(), [],
                         "the game going quiet is not a contradiction; it is unevidenced")

    def test_a_faulted_rule_stays_open_and_the_quarantine_can_lift(self):
        self.store.record([self._v("fail")], scene="s", seed=3, feature="f1")
        self.store.note_observations([self._v("fail")], protocol="p1", project="b1", seed=3)
        self.store.note_observations([self._v("pass")], protocol="p1", project="b1", seed=3)
        open_items = self.store.open("f1")
        self.assertEqual(len(open_items), 1,
                         "an untrustworthy judge settles nothing: the counterexample stays open")
        self.assertEqual(open_items[0].status, "open")
        self.store.clear_quarantine("engine")
        self.assertEqual(self.store.quarantined(), {})

    def test_inconsistency_is_recorded_as_a_fact_about_the_loop(self):
        self.store.note_inconsistency(proposition="structural-errors", a_oracle="offline-scan",
                                      b_oracle="engine-verify", a_says="0 errors", b_says="boot failed")
        rows = self.store.inconsistencies()
        self.assertEqual(len(rows), 1)
        self.assertEqual({rows[0]["a"], rows[0]["b"]}, {"offline-scan", "engine-verify"})
        self.assertIn("neither", " ".join(getattr(self.store, "notes", [])))


class RecalibrationTests(unittest.TestCase):
    """A claim is about a build. When the build moves, the claim is re-measured, not remembered."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-recal-"))
        self.root = self.tmp / ".gamebuilder"
        self.root.mkdir(parents=True)
        self.t = [100.0]
        self.led = GapLedger(self.root, clock=lambda: self.t[0])

    def _settle(self, gap, fp):
        gap.oracle = "offline-scan"
        self.led.settle(gap.id, by_oracle="offline-scan", subject_fp=fp, note="scanned")
        return self.led.gaps[gap.id]

    def test_a_claim_earned_on_other_bytes_is_reopened(self):
        g = self.led.open("structural", "no structural errors", oracle="offline-scan")
        self.assertEqual(self._settle(g, "bytes-1").status, SETTLED)
        reopened, notes = self.led.recalibrate("bytes-2")
        self.assertEqual(reopened, [g.id])
        self.assertEqual(self.led.gaps[g.id].status, OPEN)
        self.assertIn("recalibration", self.led.gaps[g.id].note)
        self.assertIn("bytes-1", self.led.gaps[g.id].note)
        self.assertEqual(notes, [])

    def test_a_claim_with_no_recorded_bytes_is_untouched(self):
        """Absence of a measurement is unknown, never drift — a vendor receipt or a human decision is
        not a byte-dependent claim, and re-opening it would be the loop inventing work."""
        g = self.led.open("licence", "cc0 receipt", oracle="offline-scan")
        self._settle(g, "")
        reopened, _notes = self.led.recalibrate("bytes-2")
        self.assertEqual(reopened, [])
        self.assertEqual(self.led.gaps[g.id].status, SETTLED)

    def test_the_reopening_is_bounded_and_says_what_is_still_owing(self):
        for i in range(5):
            g = self.led.open("structural", f"claim {i}", oracle="offline-scan")
            self._settle(g, "old")
        reopened, notes = self.led.recalibrate("new", limit=2)
        self.assertEqual(len(reopened), 2)
        self.assertTrue(any("still stale" in n for n in notes), notes)

    def test_the_broker_recalibrates_once_per_build_and_reports_it(self):
        from tests.test_broker_lane import StubPlan
        g = self.led.open("structural", "no structural errors", oracle="offline-scan")
        self._settle(g, "bytes-1")
        fp = ["bytes-1", "bytes-2", "bytes-2"]
        seen = []
        reports = []
        seen.append(1)                                    # the bytes have moved since the settlement
        b = self._broker(StubPlan(), game_fp=lambda: fp[min(len(seen), len(fp) - 1)],
                         reporter=reports.append)
        b.pick()
        self.assertEqual(self.led.gaps[g.id].status, OPEN, "the stale claim stayed closed")
        self.assertTrue(any("recalibrated" in r for r in reports), reports)
        before = list(reports)
        b.pick()                                             # same bytes: no second churn
        self.assertEqual([r for r in reports if "recalibrated" in r],
                         [r for r in before if "recalibrated" in r],
                         "the same build was recalibrated twice — churn, not measurement")

    def _broker(self, plan, **kw):
        from gamebuilder.core.broker import Broker
        from gamebuilder.core.objective import GameIndex, ObjectiveBook
        return Broker(ledger=self.led, book=ObjectiveBook(self.root, clock=lambda: self.t[0]),
                      plan=plan, executors={}, index=lambda: GameIndex(),
                      sleep=lambda s: None, clock=lambda: self.t[0], **kw)


class InformativeSelectionTests(_Case):
    """Same cost ⇒ the claim that teaches the most goes first (never across cost tiers)."""

    def test_a_free_claim_that_unblocks_three_is_asked_before_a_leaf(self):
        parent = self.led.open("structural", "does the project boot", oracle="offline-scan")
        for i in range(3):
            child = self.led.open("verify", f"child {i}", oracle="offline-scan")
            child.parent = parent.id
            self.led._mutated()
        self.led.open("verify", "an unrelated leaf", oracle="offline-scan")
        ran = []
        b = self.broker(self.spy_set(["offline-scan"], ran, ok=True, note="clean", artefact=True),
                        plan=self._stub_plan(afford=("offline",)), max_steps=1)
        b.run()
        self.assertEqual(len(ran), 1, "one step, one claim")
        self.assertIn("boot", ran and self.led.gaps.values().__iter__().__next__().subject or "",
                      "") if False else None
        # the claim that was asked must be the parent: it unblocks three children
        asked = [g for g in self.led.gaps.values() if g.attempts]
        self.assertEqual([g.subject for g in asked], ["does the project boot"],
                         "the leaf was asked before the claim that unblocks three")

    def test_gain_never_buys_across_a_cost_tier(self):
        """The expensive-but-brilliant claim waits: the box decides what may run now, not the ranking."""
        cheap = self.led.open("structural", "cheap and dull", oracle="offline-scan")
        self.led.gaps[cheap.id].children = []
        rich = self.led.open("verify", "expensive and vital", oracle="engine-verify")
        for i in range(4):
            self.led.open("verify", f"dependent {i}", oracle="offline-scan", parent=rich.id)
        self.assertGreater(self.broker({}).gain(rich), self.broker({}).gain(cheap))
        ran = []
        b = self.broker(self.spy_set(["offline-scan", "engine-verify"], ran, ok=True,
                                     note="clean", artefact=True),
                        plan=self._stub_plan(afford=("offline",)), max_steps=2)
        b.run()
        self.assertIn("offline-scan", ran)
        self.assertNotIn("engine-verify", ran, "an unaffordable engine claim must not be chosen by gain")

    def _stub_plan(self, afford=()):
        return StubPlan(afford=tuple(afford))


class QuarantineHonouredTests(_Case):
    def test_a_quarantined_instrument_is_not_used_and_the_claim_stays_open(self):
        g = self.led.open("verify", "green verify pass", oracle="engine-verify")
        ran = []
        ex = {"engine-verify": self.spy_exec("engine-verify", ran, ok=True, artefact=True),
              "offline-scan": self.spy_exec("offline-scan", ran, ok=True, note="clean",
                                            artefact=True)}
        b = self.broker(ex, plan=StubPlan(afford=("offline", "engine")), max_steps=1,
                        quarantine=lambda: {"engine-verify": "it contradicted itself on `score`"})
        b.run()
        self.assertNotIn("engine-verify", ran, "a quarantined instrument was used to settle a claim")
        self.assertEqual(self.led.gaps[g.id].status, OPEN,
                         "a quarantine is a receipt, not a bench: the claim stays open")

    def test_every_candidate_quarantined_waits_and_says_which_instrument_is_the_suspect(self):
        g = self.led.open("verify", "green verify pass", oracle="engine-verify")
        ran = []
        ex = {name: self.spy_exec(name, ran, ok=True, artefact=True)
              for name in ("engine-verify", "offline-scan", "measure", "author", "respec")}
        b = self.broker(ex, plan=StubPlan(afford=("offline", "engine")), max_steps=1)
        suspects = {o: "it contradicted itself on `score`" for o in b.untried(g)}
        self.assertTrue(suspects)
        b._quarantine = lambda: suspects
        act = b.pick()
        self.assertEqual(act.kind, "wait")
        self.assertIn("quarantined", act.reason or "")
        self.assertIn("contradicted itself", act.reason or "")
        self.assertEqual(ran, [], "the loop ran a suspect instrument anyway")

    def test_no_quarantine_means_the_oracle_is_used_normally(self):
        self.led.open("verify", "green verify pass", oracle="engine-verify")
        ran = []
        ex = {"engine-verify": self.spy_exec("engine-verify", ran, ok=True, artefact=True)}
        b = self.broker(ex, plan=StubPlan(afford=("engine",)), max_steps=1)
        b.run()
        self.assertIn("engine-verify", ran)


class SchemaCallerAgreementTests(unittest.TestCase):
    """`additionalProperties: false` makes the schema a contract, and the supervisor is a caller.

    The design phase once shipped `LLMClient.complete(model=…)`, an argument that never existed, and it
    took a real run to find it (AGENTS.md, `ClientCallSignatureDriftTests`). The rules probe is the same
    shape of bug waiting to happen: it posts a dict through the registry, and a key the schema does not
    name is a `bad-arguments` refusal at runtime — on the one path that also has to take the GPU seat.
    """

    def _spec_tool(self):
        from gamebuilder.caps import Caps
        from gamebuilder.config import load_config
        from gamebuilder.safety.guard import Guard
        from gamebuilder.safety.sandbox import WorkspaceJail
        from gamebuilder.safety.watchdog import MemoryWatchdog
        from gamebuilder.tools import godot_cli as gc
        ws = Path(tempfile.mkdtemp(prefix="gb-schema-"))
        cfg = load_config(workspace=ws)
        cfg.host.emergency_gib, cfg.host.critical_gib = 0.5, 1.0
        cli = gc.GodotCLI(cfg, Caps(cfg, ws, spawn_probes=False),
                          WorkspaceJail(ws, cfg.safety.deny_write_globs),
                          MemoryWatchdog.from_cfg(cfg.host), Guard(), journal=None)
        return next(s for s in gc.specs(cli) if s.name == "godot_cli_spec")

    def test_the_probe_only_sends_what_the_schema_declares(self):
        import inspect
        spec = self._spec_tool()
        props = set(spec.parameters["properties"])
        probe = _factory_src()                               # the args literal in _spec_probe
        sent = {k for k in ("scene", "invariants", "trials", "seed", "frames", "steps",
                            "deep_shrink", "max_replays", "feature", "role")
                if f'"{k}"' in probe}
        self.assertTrue(sent, "the probe sends nothing — the test would be vacuous")
        undeclared = sent - props
        self.assertEqual(undeclared, set(),
                         f"the probe sends {sorted(undeclared)}, the schema refuses them")

    def test_every_declared_argument_is_one_the_handler_accepts(self):
        """A property the handler ignores is a knob that silently does nothing."""
        import inspect
        from gamebuilder.tools.godot_cli import GodotCLI
        spec = self._spec_tool()
        allowed = set(inspect.signature(GodotCLI.spec_check).parameters) | {"self"}
        missing = set(spec.parameters["properties"]) - allowed
        self.assertEqual(missing, set(), f"the schema offers {sorted(missing)} the handler cannot read")


def _factory_src():
    """The supervisor's own source, so the argument list it posts is the one under test."""
    import inspect
    from gamebuilder.core import factory
    return inspect.getsource(factory.GameFactory._spec_probe)


class BoundedQuarantineTests(unittest.TestCase):
    """An instrument that contradicted itself once must not be benched for the week.

    The quarantine is a gate, and every gate on this box is bounded (`safety/gpu.py`, `stuck_*_caps`).
    Without an exit it is the unbounded wait that turns a wedged sibling into a hung factory — here,
    the wedged sibling is the judge.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-quarantine-"))
        self.t = [1_000.0]
        self.store = CounterexampleStore(self.tmp, clock=lambda: self.t[0])

    def _v(self, state, rid="score-never-falls"):
        return {"id": rid, "kind": "monotonic", "state": state, "evidence": "x", "text": "t"}

    def _contradict(self):
        self.store.note_observations([self._v("pass")], protocol="p", project="b", seed=1)
        self.store.note_observations([self._v("fail")], protocol="p", project="b", seed=1)

    def test_a_fresh_contradiction_does_quarantine(self):
        self._contradict()
        self.assertIn("engine", self.store.quarantined())

    def test_the_quarantine_expires_and_the_box_gets_another_look(self):
        self._contradict()
        self.t[0] += counterexamples.QUARANTINE_MAX_S + 1.0
        self.assertEqual(self.store.quarantined(), {},
                         "one bad hour benched the only engine on the box, permanently")
        self.assertEqual(len(self.store.faults()), 1,
                         "expiry must lift the ban, not erase the evidence that the gauge lied")

    def test_good_behaviour_lifts_it_too(self):
        self._contradict()
        for i in range(counterexamples.QUARANTINE_HEALSEC):
            # A different protocol each time, so agreeing answers are not themselves contradictions.
            self.store.note_observations([self._v("pass")], protocol=f"p{i}", project="b", seed=i)
        self.assertEqual(self.store.quarantined(), {})

    def test_one_quiet_rule_does_not_lift_a_suspect_gauge(self):
        """Behaviour on *other* rules is not evidence about the one that contradicted itself."""
        self._contradict()
        for i in range(counterexamples.QUARANTINE_HEALSEC * 2):
            self.store.note_observations([self._v("pass", rid="some-other-rule")],
                                         protocol=f"p{i}", project="b", seed=i)
        self.assertIn("engine", self.store.quarantined())


class SettlementProvenanceTests(_Case):
    """A claim is only re-openable if the settle path recorded what it was earned against.

    `recalibrate()` is dead code unless `settled_fp` is ever filled in — and dead code whose unit test
    hand-feeds the missing field is the exact shape of bug this repository has been bitten by three
    times (`budget.spend`, `metrics.role`, the oracle billing).
    """

    def test_the_executor_fingerprint_reaches_the_settled_claim(self):
        g = self.led.open("structural", "no structural errors", oracle="offline-scan")

        def exec_offline(gap):
            return ExecResult(ok=True, note="scan clean", evidence=str(self.artefact("scan")),
                              subject_fp="bytes-abc")

        self.broker({"offline-scan": exec_offline}, plan=StubPlan(afford=("offline",)),
                    max_steps=1).run()
        self.assertEqual(self.led.gaps[g.id].status, SETTLED)
        self.assertEqual(self.led.gaps[g.id].settled_fp, "bytes-abc")

    def test_a_claim_settled_this_loop_is_not_reopened_by_the_next_pick(self):
        """Anti-churn: recalibration that disagrees with its own settlement is the loop eating its tail."""
        self.led.open("structural", "no structural errors", oracle="offline-scan")

        def exec_offline(gap):
            return ExecResult(ok=True, note="scan clean", evidence=str(self.artefact("scan")),
                              subject_fp="bytes-stable")

        b = self.broker({"offline-scan": exec_offline}, plan=StubPlan(afford=("offline",)),
                        max_steps=2, game_fp=lambda: "bytes-stable")
        b.run()
        self.assertEqual(self.led.open_gaps(), [], "the claim was re-opened against identical bytes")

    def test_moving_the_bytes_reopens_it(self):
        self.led.open("structural", "no structural errors", oracle="offline-scan")
        fp = ["bytes-old"]

        def exec_offline(gap):
            return ExecResult(ok=True, note="scan clean", evidence=str(self.artefact("scan")),
                              subject_fp=fp[0])

        b = self.broker({"offline-scan": exec_offline}, plan=StubPlan(afford=("offline",)),
                        max_steps=1, game_fp=lambda: fp[0])
        b.run()
        self.assertEqual(self.led.open_gaps(), [])
        fp[0] = "bytes-new"
        b.pick()
        self.assertEqual(len(self.led.open_gaps()), 1,
                         "the project changed and the claim about the old project stayed closed")


class ProjectFingerprintTests(unittest.TestCase):
    def setUp(self):
        from gamebuilder.core.broker_lanes import project_fingerprint
        self.fn = project_fingerprint
        self.ws = Path(tempfile.mkdtemp(prefix="gb-fp-"))

    def test_no_project_is_unknown_not_clean(self):
        self.assertEqual(self.fn(self.ws), "")

    def test_the_fingerprint_follows_the_bytes_and_survives_an_engine_cache(self):
        proj = self.ws / "GodotProject"
        (proj / "scripts").mkdir(parents=True)
        (proj / "project.godot").write_text("[application]\n", encoding="utf-8")
        (proj / "scripts" / "main.gd").write_text("extends Node\n", encoding="utf-8")
        first = self.fn(self.ws)
        self.assertRegex(first, r"^[0-9a-f]{6,}$")
        self.assertEqual(self.fn(self.ws), first, "touching nothing must not cost a re-measurement")
        # What an engine pass actually leaves behind must not read as a changed game.
        (proj / ".godot" / "imported").mkdir(parents=True)
        (proj / ".godot" / "imported" / "a.ctex").write_bytes(b"\x00cache")
        (proj / ".godot" / "global_script_class_cache.cfg").write_text("[]\n", encoding="utf-8")
        self.assertEqual(self.fn(self.ws), first, "an import pass would re-open every claim it proved")
        (proj / "scripts" / "main.gd").write_text("extends Node\nvar x = 1\n", encoding="utf-8")
        self.assertNotEqual(self.fn(self.ws), first)


class InstrumentDisagreementTests(unittest.TestCase):
    """The `inconsistent` box, filled by the only two instruments that can contradict each other —
    and proven unable to decide anything.

    The pair is the offline scanner ("every `res://` in this tree resolves") against this feature's
    captured engine pass (`Cannot open res://scenes/food.tscn`). The direction that must **not** fire is
    the one everyone gets wrong: `scan broken + engine green` is documented normal behaviour (an
    unreferenced `.tscn` with a missing `[ext_resource]` exits 0 and prints nothing — AGENTS.md), so
    calling it a contradiction would teach the loop to distrust a working instrument.
    """

    def setUp(self):
        from types import SimpleNamespace
        from gamebuilder.config import load_config
        from gamebuilder.core import factory as F
        from gamebuilder.core.roadmap import Roadmap
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-inconsistent-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cfg = load_config(workspace=self.tmp)
        cfg.autopilot.idle_sleep_s = 0.0
        self.ledger = Roadmap(self.tmp / ".gamebuilder" / "roadmap.json",
                              self.tmp / "docs" / "ROADMAP.md")
        self.ledger.set_seed("neon snake")
        self.gf = F.GameFactory(cfg, self.ledger, reporter=lambda m: None, sleep=lambda s: None)
        self.ns = SimpleNamespace
        self.feature = self.ns(id="f-01", title="food spawns", criteria=[], brief="food")
        self.out = F.FeatureOutcome(feature_id="f-01", title="food spawns", seq=1)
        # The scanner's answer, on tap: the gate's own lane is not what these tests are about.
        self.scan = [True, []]
        # `board` is a lazy property; the seam is its backing attribute (the scan lane itself
        # is tested in test_process_lane — these tests are about the pair of answers).
        self.gf._board = self.ns(blocking_problems=lambda: tuple(self.scan))
        self.log = self.tmp / ".gamebuilder" / "godot" / "logs" / "verify.log"
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.records = []
        self.gf._ledger = self.ns(records=lambda: list(self.records))

    def _capture(self, *, feature="f-01", exit_code=3, text=None, artefact=None):
        if text is not None:
            self.log.write_text(text, encoding="utf-8")
        self.records.append(self.ns(feature=feature, exit_code=exit_code,
                                    artefacts=[str(artefact or self.log)]))

    BROKEN_REF = ("ERROR: Cannot open file 'res://scenes/food.tscn' for loading.\n"
                  "  at: load (scene resources/resource_loader.cpp:294)\n")

    def _note(self):
        self.gf._note_instrument_disagreement(self.feature, self.out)
        return self.gf.counterexamples.inconsistencies()

    def test_scanner_clean_against_an_engine_that_cannot_open_is_a_record(self):
        self._capture(text="Booting\n" + self.BROKEN_REF)
        rows = self._note()
        self.assertEqual(len(rows), 1, "the loop kept trusting whichever instrument ran last")
        self.assertEqual({rows[0]["a"], rows[0]["b"]}, {"offline-scan", "engine-capture"})
        self.assertIn("res://scenes/food.tscn", rows[0]["b_says"])
        self.assertTrue(any("disagree" in f for f in self.out.flags), self.out.flags)

    def test_it_decides_nothing(self):
        """A record about the instruments may not become a breach, a refusal or an approval."""
        self._capture(text="Booting\n" + self.BROKEN_REF)
        before = self.gf._structural_blockers()
        status_before = self.out.status
        self.assertEqual(before, [], "the fixture already had a blocker: the test would prove nothing")
        self._note()
        self.assertEqual(self.gf._structural_blockers(), before,
                         "the disagreement note changed the commit veto")
        # The bar reads captures, not this register: an inconsistency may not move a scorecard either.
        self.assertNotIn("rules-falsified", str(self.out.flags).lower())
        self.assertEqual(self.out.status, status_before,
                         "a note about the instruments changed the feature's outcome")

    def test_scan_broken_and_engine_green_is_the_documented_normal(self):
        self.scan[1] = ["scenes/main.tscn:4 [ext_resource] target res://x.png is missing"]
        self._capture(text="Booting\n" + self.BROKEN_REF)
        self.assertEqual(self._note(), [],
                         "an exit-0 engine pass over a broken tree is expected, not a contradiction")

    def test_a_green_capture_names_nothing(self):
        self._capture(text="Booting\n" + self.BROKEN_REF, exit_code=0)
        self.assertEqual(self._note(), [])

    def test_another_features_capture_is_not_evidence_about_this_one(self):
        self._capture(feature="f-99", text="Booting\n" + self.BROKEN_REF)
        self.assertEqual(self._note(), [], "currency: yesterday's red log is not today's disagreement")

    def test_a_vanished_artefact_yields_nothing(self):
        gone = self.tmp / ".gamebuilder" / "godot" / "logs" / "gone.log"
        gone.write_text(self.BROKEN_REF, encoding="utf-8")
        self._capture(text="nothing here", artefact=gone)
        gone.unlink()
        self.assertEqual(self._note(), [])

    def test_no_project_to_scan_means_no_gate_exists(self):
        self.scan[0] = False
        self._capture(text="Booting\n" + self.BROKEN_REF)
        self.assertEqual(self._note(), [])

    def test_a_broken_scanner_lane_is_not_an_agreement(self):
        """If the scan cannot be read, "clean" was never claimed — no pair, no contradiction."""
        def boom():
            raise RuntimeError("the scan lane is hurt")
        self.gf._board = self.ns(blocking_problems=boom)
        self._capture(text="Booting\n" + self.BROKEN_REF)
        self.assertEqual(self._note(), [])


class ExecutorProvenanceTests(unittest.TestCase):
    """Every wired oracle must say what its answer was about, or recalibration is a story.

    The claim in the README is "the four wired oracles carry the fingerprint". A claim of that shape is
    worth nothing unless a test counts them — `subject_fp` shipped once with *no producer at all*, and a
    unit test that set the field by hand was happy about it.
    """

    def setUp(self):
        from gamebuilder.config import load_config
        from gamebuilder.core.broker_lanes import build_executors, project_fingerprint
        from gamebuilder.core.gaps import Gap
        self.build = build_executors
        self.fp = project_fingerprint
        self.Gap = Gap
        self.ws = Path(tempfile.mkdtemp(prefix="gb-prov-"))
        proj = self.ws / "GodotProject"
        (proj / "scripts").mkdir(parents=True)
        (proj / "scenes").mkdir()
        (proj / "project.godot").write_text(
            '[application]\n\nrun/main_scene="res://scenes/main.tscn"\n'
            '[input]\n\nmove_left={\n"events": [Object(InputEventKey,"pressed":true)]\n}\n',
            encoding="utf-8")
        (proj / "scenes" / "main.tscn").write_text("[gd_scene format=3]\n", encoding="utf-8")
        (proj / "scripts" / "main.gd").write_text("extends Node\n", encoding="utf-8")
        self.cfg = load_config(workspace=self.ws)
        self.want = self.fp(self.ws)
        self.assertTrue(self.want, "the fixture has a project: the fingerprint must not be unknown")

    class _FakeEngine:
        """Stands in for the CLI object only. The engine oracle's own truth is in test_broker_executors."""
        def __init__(self):
            self.calls = 0

        def validate(self, force=False):
            self.calls += 1
            from gamebuilder.tools.base import ToolResult
            return ToolResult(ok=True, content="validated", data={})

    def _gap(self, kind, oracle):
        return self.Gap(id=f"{kind}:x", kind=kind, subject="s", oracle=oracle)

    def test_all_four_wired_oracles_record_the_bytes_they_answered_about(self):
        engine = self._FakeEngine()
        ex = self.build(self.ws, cfg=self.cfg, godot=engine)
        for oracle in ("offline-scan", "measure", "asset-audit", "engine-verify"):
            self.assertIn(oracle, ex, f"{oracle} is no longer wired: the claim needs rewording")
            res = ex[oracle](self._gap("structural", oracle))
            self.assertEqual(res.subject_fp, self.want,
                             f"{oracle} settled claims about bytes it never fingerprinted — those claims "
                             f"can never be recalibrated")
        self.assertEqual(engine.calls, 1, "the engine oracle must go through the injected lane")

    def test_an_unwired_engine_leaves_the_answer_unknown_not_clean(self):
        ex = self.build(self.ws, cfg=self.cfg, godot=None)
        res = ex["engine-verify"](self._gap("verify", "engine-verify"))
        self.assertTrue(res.unknown)
        self.assertEqual(res.subject_fp, "", "no pass ran, so nothing may be claimed about any bytes")


if __name__ == "__main__":
    unittest.main()
