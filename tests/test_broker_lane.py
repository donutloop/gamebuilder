"""The broker: does a queue that never runs out of things to try also never do the same thing twice?

The scheduler's whole case rests on four sentences, and each is asserted here in the direction that
would hurt — the case where the loop *could* have cheated and did not:

* **the oracle that owns a claim is the only one that closes it.** The broker is free to work a stuck
  feature through cheaper instruments, and every one of those is tested for trying to sign a verdict
  it cannot prove (`wrong-oracle`), including the free ones that are always available;
* **an oracle that reports failure settles nothing.** A godot pass that prints `FAILED` still leaves a
  log on disk; closing on the file's existence is the fail-open this file replaced, so the failing
  oracle is asserted to leave the gap open, the receipt written, and the ladder escalated;
* **waiting is bounded and named.** A box whose seat is held by something wedged must keep doing free
  work, must defer the starved gap rather than let it freeze the queue, and must eventually stop with a
  reason — a permanently-waiting loop is a hung factory wearing a scheduler;
* **the budgets are real.** `--steps` must end a run that has nothing to do (the first draft spun
  forever, because the step counter only counted work), and a refused token ration must actually keep
  the billed session from starting — plus the reverse, that tokens really are deducted, since a
  `spend()` call whose kwargs did not match was swallowed by its own bare `except` and the day's
  inference budget was therefore a story told by a counter that never moved.

Everything runs with fakes: no engine, no GPU seat, no endpoint. If these behaviours need a GB10, they
are not testable and, per AGENTS.md, not finished.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.core.broker import (LADDERS, Action, Broker, ExecResult,   # noqa: E402
                                     DEFAULT_LADDER)
from gamebuilder.core.gaps import (OPEN, RETIRED, SETTLED, Attempt, GapLedger, ORACLES)
from gamebuilder.core.objective import GameIndex, ObjectiveBook, Spine
from gamebuilder.host.dgx import KIND_ENGINE, KIND_SESSION, HostState, SparkPlan
from gamebuilder.safety.guard import Decision


class StubPlan:
    """The box, on tap: which kinds it affords, and what it says when it does not."""

    def __init__(self, *, afford=(("offline", "engine", "session")), seat_s=15.0,
                 refusals=None):
        self.afford = set(afford)
        self.seat_s = seat_s
        self.refusals = refusals or {}
        self.asked: list[str] = []

    def allow(self, kind, *, force=False):
        self.asked.append(kind)
        if kind not in self.afford:
            return Decision(False, reason=self.refusals.get(
                kind, f"{kind} work cannot start: the seat is held and the wait is bounded"))
        return Decision(True, reason="afforded")

    def wait_s(self, kind):
        return self.seat_s


class FakeBudget:
    """A ration that remembers how it was billed — the kwargs are the point."""

    def __init__(self, allowance=100_000):
        self.allowance, self.spent_total = allowance, 0
        self.spents: list[dict] = []
        self.asked_for: list[int] = []
        self.deniable = False

    def allow(self, estimate, *, feature=""):
        self.asked_for.append(estimate)
        if self.deniable:
            return False, f"{estimate:,} tokens would exceed the day's ration"
        return True, ""

    def spend(self, tokens, *, oracle="", feature=""):
        self.spents.append({"tokens": tokens, "oracle": oracle, "feature": feature})
        self.spent_total += tokens
        return self.spent_total

    @property
    def tight(self):
        return False


class FakeMetrics:
    def __init__(self):
        self.rows = []

    def role(self, **kw):
        self.rows.append(kw)


class FakeLessons:
    def __init__(self):
        self.notes = []

    def note(self, **kw):
        self.notes.append(kw)


def index_with(**values):
    """An index that reports exactly the numbers named, everything else unknown."""
    from gamebuilder.core.objective import Fact
    idx = GameIndex()
    for metric, value in values.items():
        idx.set(Fact(metric, value))
    return idx


class _Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / ".gamebuilder"
        self.root.mkdir(parents=True, exist_ok=True)
        self.t = [1_000.0]
        self.clock = lambda: self.t[0]
        self.led = GapLedger(self.root, clock=self.clock)
        self.book = ObjectiveBook(self.root, clock=self.clock)

    def broker(self, executors, **kw):
        kw.setdefault("plan", StubPlan())
        kw.setdefault("index", lambda: GameIndex())
        kw.setdefault("sleep", lambda s: None)
        kw.setdefault("clock", self.clock)
        return Broker(ledger=self.led, book=self.book, executors=executors, **kw)

    def artefact(self, name: str) -> Path:
        p = self.root / f"{name}.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"ok": true}', encoding="utf-8")
        return p

    def ok_exec(self, name, **kw):
        """An executor that succeeds and produces a real artefact for the ledger to hash."""
        def fn(gap):
            p = self.artefact(f"{name}-{gap.id.split(':')[-1]}")
            return ExecResult(ok=True, note=f"{name}: fine", evidence=str(p), **kw)
        return fn

    def no_exec(self, name):
        def fn(gap):
            return ExecResult(ok=False, note=f"{name}: it is broken — scenes/levels.tscn:3 no res://hero.png")
        return fn

    def spy_exec(self, name, sink, *, ok=False, note="no", artefact=False, tokens=0):
        """A named executor that records that it ran. (No clever lambdas: they misparse quietly.)"""
        def fn(gap):
            sink.append(name)
            ev = str(self.artefact(f"{name}-{gap.id.split(':')[-1]}")) if artefact else ""
            return ExecResult(ok=ok, note=note, evidence=ev, tokens=tokens)
        return fn

    def spy_set(self, names, sink, **kw):
        return {n: self.spy_exec(n, sink, **kw) for n in names}

    def stopper(self, flag):
        """An executor that raises the operator's stop flag / event while it runs."""
        def fn(gap):
            if isinstance(flag, dict):
                flag["stop"] = True
            else:
                flag.set()
            return ExecResult(ok=False, note="no")
        return fn


class ProverTests(_Case):
    def test_the_prover_is_asked_before_any_cheaper_instrument(self):
        seen = []
        ex = self.spy_set(("engine-verify", "offline-scan", "author", "respec", "measure"), seen)
        self.led.open("verify", "boot-is-green", oracle="engine-verify")
        self.broker(ex, max_steps=4).run()
        self.assertEqual(seen[0], "engine-verify",
                         f"the free scan answered first and the engine never got asked: {seen}")

    def test_a_free_oracle_may_report_on_an_engine_claim_but_never_certify_it(self):
        self.led.open("verify", "boot-is-green", oracle="engine-verify")
        seen, steps = [], []
        ex = {"offline-scan": self.ok_exec("offline-scan"), "engine-verify": self.no_exec("engine-verify")}
        b = self.broker(ex, max_steps=2)
        gap = list(self.led.gaps.values())[0]
        b.step()
        # escalation eventually reaches offline-scan; whichever order, the ledger decides.
        b.run()
        self.assertEqual(gap.status, OPEN, "a file read certified an engine pass")

    def test_an_oracle_that_reports_failure_leaves_the_gap_open(self):
        g = self.led.open("verify", "green", oracle="engine-verify")
        b = self.broker({"engine-verify": self.no_exec("engine-verify")}, max_steps=1)
        res = b.step()
        self.assertFalse(res.ok)
        self.assertEqual(g.status, OPEN)
        self.assertIn("res://hero.png", g.attempts[-1].note, "what it learned is kept, even though it lost")
        self.assertEqual(g.status, OPEN, "a failing pass that left a log behind closed the claim")

    def test_an_oracle_that_throws_is_a_receipt_and_not_a_crash(self):
        g = self.led.open("verify", "green", oracle="engine-verify")

        def explode(_gap):
            raise RuntimeError("godot binary vanished")

        with self.assertLogs("gamebuilder.broker", level="ERROR") as captured:
            res = self.broker({"engine-verify": explode}, max_steps=1).step()
        self.assertTrue(any("godot binary vanished" in line for line in captured.output),
                        "an oracle dying silently is how a run spends the night doing nothing")
        self.assertFalse(res.ok)
        self.assertIn("RuntimeError", res.note)
        self.assertEqual(g.status, OPEN)
        self.assertEqual(g.attempts[-1].oracle, "engine-verify")

    def test_an_oracle_with_no_executor_blocks_the_gap_naming_itself(self):
        g = self.led.open("asset", "pbr", oracle="asset-audit")
        res = self.broker({}, max_steps=1).step()
        self.assertEqual(res.kind, "unwired")
        self.assertIn("asset-audit", res.note)
        self.assertEqual(g.status, OPEN, "an unwired oracle must not bench the whole gap")
        self.assertIn("asset-audit", g.attempts[-1].note)
        self.assertEqual(g.attempts[-1].oracle, "asset-audit",
                         "the unwired ask is a receipt, so it is never retried")


class NoSpinTests(_Case):
    def test_the_same_question_asked_twice_is_refused_with_its_receipt(self):
        g = self.led.open("verify", "green", oracle="engine-verify")
        self.led.record(g.id, Attempt(oracle="engine-verify", note="exit 1"))
        act = self.broker({"engine-verify": self.ok_exec("engine-verify")}).pick(GameIndex())
        # engine-verify was asked, so the broker must escalate rather than re-run it.
        self.assertNotEqual(act.oracle, "engine-verify")
        self.assertNotIn("engine-verify", [a.oracle for a in g.attempts[1:]],
                         "the same instrument was convened twice for the same question")

    def test_escalation_walks_the_ladder_and_never_repeats_an_oracle(self):
        seen = []
        ex = self.spy_set(set(LADDERS["verify"]) | {"measure"}, seen)
        self.led.open("verify", "green", oracle="engine-verify")
        self.broker(ex, max_steps=12).run()
        self.assertEqual(len(seen), len(set(seen)), f"an oracle ran twice: {seen}")

    def test_a_feature_is_retired_only_after_every_oracle_has_answered(self):
        seen = []
        ex = self.spy_set(set(LADDERS["feature"]) | {"measure", "offline-scan"}, seen)
        g = self.led.open("feature", "player-movement", oracle="author")
        rep = self.broker(ex, max_steps=20).run()
        gap = self.led.gaps[g.id]
        self.assertEqual(gap.status, RETIRED)
        self.assertIn("asked once", gap.note)
        self.assertEqual(len(seen), len(set(seen)), f"an oracle was convened twice: {seen}")
        self.assertTrue(rep.stopped.startswith("step budget"),
                        f"the ladder exhausting must end a feature, not the night: {rep.stopped}")

    def test_a_host_refusal_does_not_quarantine_a_feature_that_was_never_investigated(self):
        """The endpoint is down for twenty minutes; the night's roadmap must survive it."""
        g = self.led.open("feature", "player-movement", oracle="author")
        b = self.broker({"author": self.ok_exec("author")},
                        plan=StubPlan(afford=("offline",), refusals={KIND_SESSION: "no inference resident"}),
                        max_steps=6)
        rep = b.run()
        self.assertEqual(self.led.gaps[g.id].status, OPEN,
                         "the gap was written off as investigated when the box simply could not pay for it")
        self.assertGreater(rep.waited, 0)

    def test_the_default_ladder_cannot_contain_quarantine_as_a_step(self):
        for kind, ladder in LADDERS.items():
            self.assertNotIn("retire", ladder, f"{kind} could retire a feature without asking anyone")
        self.assertNotIn("retire", DEFAULT_LADDER)


class CostTests(_Case):
    def test_free_work_runs_while_the_device_and_the_endpoint_are_both_busy(self):
        """The property that keeps a contended box converging instead of looking dead."""
        ran = []
        ex = {"offline-scan": self.spy_exec("offline-scan", ran, ok=True, note="clean", artefact=True),
              "engine-verify": self.spy_exec("engine-verify", ran, ok=True)}
        self.led.open("verify", "green", oracle="engine-verify")
        rep = self.broker(ex, plan=StubPlan(afford=("offline",)), max_steps=3).run()
        self.assertIn("offline-scan", ran)
        self.assertNotIn("engine-verify", ran)
        self.assertGreaterEqual(rep.waits_total, 0)

    def test_a_starved_gap_is_deferred_rather_than_left_to_freeze_the_queue(self):
        starved = self.led.open("verify", "green", oracle="engine-verify")
        self.led.open("structural", "broken scene", oracle="offline-scan")
        ex = {"engine-verify": self.ok_exec("engine-verify"), "offline-scan": self.ok_exec("offline-scan"),
              "author": self.ok_exec("author"), "respec": self.ok_exec("respec"),
              "measure": self.ok_exec("measure")}
        b = self.broker(ex, plan=StubPlan(afford=("offline",)), max_waits=2, max_steps=8)
        rep = b.run()
        self.assertGreater(starved.priority, 100, "the wedged gap never moved to the back of the queue")
        self.assertGreater(rep.steps, 2, "the run starved on one gap instead of doing the free work")

    def test_waits_are_bounded_and_the_run_stops_with_a_named_reason(self):
        """A box that never affords the seat must end the run with a sentence, not a spin."""
        self.led.open("verify", "green", oracle="engine-verify")
        rep = self.broker({"engine-verify": self.ok_exec("engine-verify")},
                          plan=StubPlan(afford=()), max_waits=99, max_total_waits=3,
                          clock=ticker(1.0), max_steps=0, max_minutes=10).run()
        self.assertIn("gave up after", rep.stopped)
        self.assertLessEqual(rep.waits_total, 5)

    def test_a_refused_token_ration_stops_the_session_from_starting(self):
        """The billed oracle is the gap's prover and the ladder is spent: the ration must be the last word."""
        ran = []
        ex = {"author": self.spy_exec("author", ran, ok=True, artefact=True)}
        g = self.led.open("feature", "movement", oracle="author")
        for o in LADDERS["feature"] + ["measure", "offline-scan"]:
            if o != "author":
                self.led.record(g.id, Attempt(oracle=o, note="already asked"))
        bud = FakeBudget()
        bud.deniable = True
        act = self.broker(ex, budget=bud).pick(GameIndex())
        self.assertEqual(act.kind, "refused")
        self.assertIn("token ration", act.reason)
        self.assertEqual(ran, [], "a session the ration refused still ran and still billed")
        self.assertIn("exceed the day", act.reason, "the refusal has to name the number it refused on")

    def test_tokens_are_actually_billed_against_the_oracle_and_the_feature(self):
        """The regression: `spend(kind=…)` raised TypeError into a bare except, so the ration never moved."""
        ex = {"engine-verify": lambda g: ExecResult(ok=True, note="green", tokens=1_200,
                                                    evidence=str(self.artefact("v")))}
        g = self.led.open("verify", "green", oracle="engine-verify", feature="f3")
        bud = FakeBudget()
        self.broker(ex, budget=bud, max_steps=1).run()
        self.assertEqual(bud.spents, [{"tokens": 1_200, "oracle": "engine-verify", "feature": "f3"}])
        self.assertEqual(rep_tokens(bud), 1_200)

    def test_the_instrumentation_never_stops_a_step_even_when_it_is_wrong(self):
        ex = {"engine-verify": lambda g: ExecResult(ok=True, note="green", tokens=5,
                                                    evidence=str(self.artefact("v")))}
        self.led.open("verify", "green", oracle="engine-verify")

        class Exploding:
            def role(self, **kw):
                raise RuntimeError("metrics disk full")

        rep = self.broker(ex, metrics=Exploding(), max_steps=1).run()
        self.assertEqual(rep.steps, 1, "an unwritable ledger is a debug line, not a stopped run")


class EmissionTests(_Case):
    def test_a_settled_gap_opens_the_children_it_promised_before_the_next_pick(self):
        ex = {"engine-verify": lambda g: ExecResult(
            ok=True, note="green", evidence=str(self.artefact("v")),
            emits=[("structural", "scenes/levels.tscn", "offline-scan", "missing res://hero.png"),
                   ("visual", "frame-is-blank", "frame-review", "vision said blank")])}
        g = self.led.open("verify", "green", oracle="engine-verify")
        res = self.broker(ex, max_steps=1).step()
        self.assertEqual(res.emitted, 2)
        kids = [k for k in self.led.gaps.values() if k.parent == g.id]
        self.assertEqual(len(kids), 2)
        self.assertEqual({k.oracle for k in kids}, {"offline-scan", "frame-review"})
        self.assertEqual(self.led.gaps[g.id].status, SETTLED)
        self.assertEqual(self.led.open_gaps()[0].cost, "offline",
                         "the queue is now the children, cheapest first")

    def test_a_report_that_emits_work_still_keeps_the_parent_open(self):
        ex = {"engine-verify": lambda g: ExecResult(
            ok=False, note="failed", emits=[("structural", "a.tscn", "offline-scan", "missing x")])}
        g = self.led.open("verify", "green", oracle="engine-verify")
        self.broker(ex, max_steps=1).step()
        self.assertEqual(g.status, OPEN)
        self.assertEqual(len(self.led.gaps), 2, "what it learned is queued even though it proved nothing")


class SpineTests(_Case):
    def test_a_spine_gap_outranks_a_cheaper_polish_gap(self):
        """Cheapest-first is the tie-breaker; the playable ladder is the ordering that beats it."""
        order = []
        ex = self.spy_set(("engine-verify", "asset-audit"), order, ok=True, note="x", artefact=True)
        self.led.open("asset", "pbr", oracle="asset-audit", priority=1)          # cheap, urgent-looking
        self.led.open("spine:boots", "boots", oracle="engine-verify", feature="spine:boots",
                      priority=900)                                              # expensive, the actual game
        idx = index_with(verify_exit=None)
        self.broker(ex, index=lambda: idx, max_steps=1).run()
        self.assertEqual(order, ["engine-verify"],
                         "the queue polished a material while the project still did not boot")


class ParkTests(_Case):
    def test_an_empty_queue_raises_the_next_tier_instead_of_exiting(self):
        """'Everything currently demanded is met' must produce work, not an exit code."""
        ex = {"playtest": lambda g: ExecResult(ok=True, note="measured",
                                               evidence=str(self.artefact("p")))}
        idx = index_with(verify_exit=0.0, structural_errors=0.0, input_actions=4.0,
                         frames_sampled=40.0, tests_passing=8.0, acceptance_met=2.0,
                         fps_measured=45.0, scenes=3.0, scripts=9.0)
        b = self.broker(ex, index=lambda: idx, max_steps=4)
        rep = b.run()
        self.assertGreater(rep.raised, 0, "the loop met its targets and had nothing to say for itself")
        self.assertTrue(self.book.targets, "the raised target must be in force, on disk")

    def test_a_run_with_neither_work_nor_targets_parks_and_still_respects_its_step_budget(self):
        """The measured hang: `--steps` counted only work, so a parked loop ignored it entirely."""
        b = self.broker({}, index=lambda: GameIndex(), max_steps=5, max_park_wakes=0)
        # Empty index → the spine has an open stage, so clear it: no gaps, nothing to raise.
        idx = index_with(verify_exit=0.0, structural_errors=0.0, input_actions=4.0,
                         frames_sampled=40.0, tests_passing=8.0, acceptance_met=2.0,
                         fps_measured=45.0, scenes=3.0, scripts=9.0, assets_textured_pbr=99.0,
                         vendor_receipts=99.0, frames_reviewed=99.0, lighting_readback=99.0,
                         playtests=99.0, draw_calls=1.0, p95_frame_ms=1.0, verified_commits=99.0,
                         features_done=99.0, unevidenced_claims=0.0, tests_failing=0.0,
                         acceptance_met_unevidenced=0.0)
        b._index = lambda: idx
        rep = b.run()
        self.assertTrue(rep.parked)
        self.assertIn("step budget reached", rep.stopped)
        self.assertLessEqual(rep.loops, 6)

    def test_an_abort_between_steps_ends_the_run_by_name(self):
        ev = threading.Event()
        ex = {"engine-verify": self.stopper(ev)}
        self.led.open("verify", "green", oracle="engine-verify")
        b = self.broker(ex, max_steps=0, max_minutes=0)
        b.abort.set()
        rep = b.run()
        self.assertEqual(rep.stopped, "operator stop")
        self.assertEqual(rep.steps, 0, "an aborted run may still start work")

    def test_the_autostop_file_winds_the_loop_down(self):
        flag = {"stop": False}
        ex = {"engine-verify": self.stopper(flag)}
        self.led.open("verify", "green", oracle="engine-verify")
        rep = self.broker(ex, stop_file=lambda: flag["stop"], max_steps=0,
                          max_minutes=0, clock=ticker(1.0)).run()
        self.assertEqual(rep.stopped, "operator stop")


class WatchabilityTests(_Case):
    def test_a_wait_says_so_on_the_feed_because_a_waiting_run_must_not_look_hung(self):
        lines = []
        self.led.open("verify", "green", oracle="engine-verify")
        rep = self.broker({"engine-verify": self.ok_exec("engine-verify")},
                          plan=StubPlan(afford=()), reporter=lines.append,
                          max_total_waits=2, max_minutes=1).run()
        self.assertTrue(any("waiting, bounded" in ln for ln in lines), lines)

    def test_the_park_is_announced_rather_than_silently_entered(self):
        lines = []
        idx = index_with(verify_exit=0.0, structural_errors=0.0, input_actions=4.0,
                         frames_sampled=40.0, tests_passing=8.0, acceptance_met=2.0, fps_measured=99.0,
                         scenes=3.0, scripts=9.0, assets_textured_pbr=99.0, vendor_receipts=99.0,
                         frames_reviewed=99.0, lighting_readback=99.0, playtests=99.0, draw_calls=1.0,
                         p95_frame_ms=1.0, verified_commits=99.0, features_done=99.0,
                         unevidenced_claims=0.0, tests_failing=0.0)
        b = self.broker({}, index=lambda: idx, reporter=lines.append, max_steps=2)
        b.run()
        self.assertTrue(any("parked" in ln for ln in lines), lines)

    def test_the_report_counts_the_things_the_operator_asks_about(self):
        ex = {"engine-verify": self.ok_exec("engine-verify")}
        self.led.open("verify", "green", oracle="engine-verify")
        rep = self.broker(ex, max_steps=1).run()
        s = rep.summary()
        for frag in ("steps", "settled", "tokens", "waits"):
            self.assertIn(frag, s)


def ticker(step):
    """A clock that moves: a frozen one makes a wall-clock budget inert, which is not a test."""
    t = [1_000.0]

    def now():
        t[0] += step
        return t[0]
    return now


def rep_tokens(budget):
    return sum(s["tokens"] for s in budget.spents)


class SeatIntegrationTests(_Case):
    """The real `SparkPlan`, because a stub plan cannot prove the broker asks the box."""

    def plan(self, **kw):
        base = dict(board="NVIDIA GB10", mem_available_gib=14.0, psi_some_avg10=2.0,
                    gpu_temp_c=55.0, inference_resident=True, inference_resident_gib=92.0)
        base.update(kw)

        class P:
            def state(self_inner, force=False):
                return HostState(**base)
        return SparkPlan(P())

    def test_an_engine_pass_is_not_started_while_a_completion_is_streaming(self):
        """The one GPU, three claimants: an llvmpipe pass may not steal cores mid-inference."""
        b = self.broker({}, plan=self.plan(completions_inflight=2))
        ok, why, wait = b.affordable(KIND_ENGINE)
        self.assertFalse(ok)
        self.assertIn("streaming", why)
        self.assertGreater(wait, 0, "the wait has to be a number, not a hope")
        self.led.open("verify", "green", oracle="engine-verify")
        act = self.broker({"engine-verify": self.ok_exec("engine-verify"),
                          "offline-scan": self.ok_exec("offline-scan")},
                         plan=self.plan(completions_inflight=2), max_steps=2).pick(index_with())
        self.assertNotEqual(act.oracle, "engine-verify",
                            "the broker scheduled an engine pass against a streaming completion")

    def test_a_hot_box_refuses_the_engine_pass_by_name(self):
        self.led.open("verify", "green", oracle="engine-verify")
        b = self.broker({}, plan=self.plan(gpu_temp_c=93.0))
        ok, why, _wait = b.affordable(KIND_ENGINE)
        self.assertFalse(ok)
        self.assertIn("\u00b0C", why, "a thermal refusal has to say it was thermal")

    def test_a_session_without_resident_weights_is_refused_rather_than_queued(self):
        b = self.broker({}, plan=self.plan(inference_resident=False, inference_resident_gib=0.0))
        ok, why, _wait = b.affordable(KIND_SESSION)
        self.assertFalse(ok)
        self.assertIn("not resident", why,
                      "a session that cannot complete burns its feature's wall clock waiting")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
