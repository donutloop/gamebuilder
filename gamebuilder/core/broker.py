"""The broker: an unattended scheduler that never runs out of things to try, and never tries the same thing twice.

The pattern, and why it is the right one for this problem
---------------------------------------------------------
The team pipeline schedules *people* ("now it is QA's turn"), which on one GB10 with a resident Qwen
3.8 server is both the wrong grain and the wrong currency: a role convenes whether or not anything
new is knowable, and pays a session's worth of tokens to find out. A 24/7 build needs the queue to
be made of **questions about the game**, each with exactly one oracle that can answer it and a cost
to ask, and the scheduler needs one rule:

    settle the cheapest open question the box can afford right now — and never ask an
    already-asked question.

That single rule buys the three properties the previous loop lacked:

* **It runs forever without spinning.** Repetition is refused at the ledger (`Gap.refuse_repeat`),
  so continuing means escalating: a different oracle on the same subject, then a narrower feature,
  then quarantine-and-move-on. A stuck feature keeps *changing the question*, which is the only way
  "keep trying until you find a solution" is different from "burn the GPU until morning".
* **It is kind to a contended box.** Free work (parse, scan, measure, hash) always runs, so the loop
  converges while the device is streaming; engine passes wait for the seat with a bounded, named
  refusal; billed work only runs when the token ration allows. The box is never idle because the
  loop was waiting on the wrong resource.
* **It always has a next thing.** When the queue empties, the objective ratchet
  (:meth:`gamebuilder.core.objective.ObjectiveBook.raise_targets`) raises the next tier and each new
  target becomes a gap. Nothing-met-and-nothing-open is a state this scheduler parks in — no tokens,
  no engine passes, wake on operator input — rather than one it exits in with a shrug.

Sessions are not free here, so they are the last resort and the narrowest possible shape: `author`
is the only tool-dense oracle (it is the one that has to create bytes), and `judge`/`vendor-decide`
are single schema-bound calls with **no tool catalogue at all** — the reviewer that spent 21 tool
calls re-reading files to answer one question is the thing this file replaces.

Everything heavy is injected, so the scheduler itself is testable with fakes: `executors` maps an
oracle name to a callable, and `tests/test_broker_lane.py` asserts the ordering, the no-repeat rule,
the waits, the ratchet and the park, with no engine and no endpoint.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .gaps import (COST_ENGINE, COST_FREE, COST_RANK, COST_SESSION, Gap, GapLedger,
                   ORACLES, Attempt, RETIRED, SETTLED)
from .objective import ORACLE_COST, GameIndex, ObjectiveBook, Spine
from ..util import diag  # noqa: E402 - the sanctioned clipper (rule 20); broker is not a scorer of excerpts
from ..safety.gpu import GATE

log = logging.getLogger("gamebuilder.broker")


@dataclass
class ExecResult:
    """What an oracle reports back. `emits` is how a settled question opens the next ten."""

    ok: bool = False
    note: str = ""
    evidence: str = ""
    tokens: int = 0
    secs: float = 0.0
    #: new gaps this result created: (kind, subject, oracle, detail) — the "solving one thing shows
    #: me five more" channel, and the reason a 24/7 run never starves for ideas.
    emits: list[tuple[str, str, str, str]] = field(default_factory=list)
    #: the run may not conclude anything from an oracle that reports nothing
    unknown: bool = False
    #: the content fingerprint of the thing this answer is **about** (the project's bytes, for the
    #: scan/measure/engine lanes). A settlement without it is not stale and not fresh — it is
    #: unrecorded, and `GapLedger.recalibrate` leaves it alone: absence is unknown, never drift.
    subject_fp: str = ""


@dataclass
class Action:
    gap: Gap
    oracle: str = ""
    cost: str = COST_FREE
    kind: str = "run"                 # run | wait | idle | parked | refused
    reason: str = ""
    # cost in the two scarce currencies, so the feed can say what the last minute bought
    tokens_estimate: int = 0

    @property
    def runs(self) -> bool:
        return self.kind == "run"


@dataclass
class StepResult:
    gap: str = ""
    oracle: str = ""
    cost: str = COST_FREE
    ok: bool = False
    kind: str = ""
    note: str = ""
    secs: float = 0.0
    tokens: int = 0
    emitted: int = 0


@dataclass
class BrokerReport:
    steps: int = 0
    loops: int = 0
    settled: int = 0
    refused: int = 0
    emitted: int = 0
    waited: int = 0
    waits_total: int = 0
    raised: int = 0
    parked: bool = False
    stopped: str = ""
    wall_s: float = 0.0
    tokens: int = 0
    actions: list[StepResult] = field(default_factory=list)
    spine_score: float = 0.0
    spine_open: str = ""

    def summary(self) -> str:
        return (f"{self.steps} steps · {self.settled} settled · {self.emitted} gaps opened · "
                f"{self.raised} targets raised · {self.refused} refused · {self.waits_total} waits · "
                f"{self.tokens} tokens")


# What a gap kind may escalate to, in cost order. A kind with one oracle can only be closed or
# quarantined; every real kind here has at least a free probe and an expensive one, so a stuck
# feature always has somewhere to go except "halt".
#
# `retire` is deliberately **not** in these ladders. It used to be, and a run whose endpoint was
# briefly down walked past the oracles it could not afford, reached `retire`, and quarantined the
# feature as if it had been investigated — with `author` and `engine-verify` never asked. Quarantine
# is now only ever the *consequence* of every candidate having been asked and answered (the `pick`
# exhaustion branch), which is a claim the receipts can back up. It stays reachable as a gap's
# declared prover, which is how a missing binary earns a permanent, written-off diagnosis.
LADDERS: dict[str, list[str]] = {
    "spine": ["offline-scan", "engine-verify", "playtest", "author", "judge", "respec"],
    "verify": ["offline-scan", "engine-verify", "author", "respec"],
    "tests": ["offline-scan", "engine-verify", "author", "respec"],
    "structural": ["offline-scan", "engine-verify", "author"],
    "feature": ["author", "engine-verify", "respec", "vendor-decide"],
    "visual": ["offline-scan", "engine-verify", "frame-review", "lighting-readback", "author",
               "vendor-decide", "respec"],
    "asset": ["asset-audit", "author", "library-pull", "vendor-decide"],
    "feel": ["offline-scan", "playtest", "author", "respec"],
    "spec": ["respec", "judge", "author"],
    "measure": ["measure", "offline-scan", "engine-verify", "respec"],
}
DEFAULT_LADDER = ["offline-scan", "measure", "engine-verify", "author", "respec"]


class Broker:
    """The outer loop's brain. Give it gaps, an executor per oracle and a host plan; it keeps the
    game moving without ever repeating a question or outranking the box's own limits."""

    def __init__(self, *, ledger: GapLedger, book: ObjectiveBook, plan: Any,
                 executors: dict[str, Callable[[Gap], ExecResult]],
                 index: Callable[[], GameIndex] | None = None,
                 budget: Any = None, metrics: Any = None, lessons: Any = None,
                 reporter: Callable[[str], None] | None = None,
                 abort: threading.Event | None = None,
                 stop_file: Callable[[], bool] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 max_steps: int = 0, max_minutes: float = 0.0,
                 max_waits: int = 6, max_park_wakes: int = 0, max_total_waits: int = 120,
                 tokens_per_session: int = 12_000,
                 quarantine: Callable[[], dict[str, str]] | None = None,
                 game_fp: Callable[[], str] | None = None) -> None:
        self.ledger = ledger
        self.book = book
        self.plan = plan
        self.executors = executors
        self._index = index
        #: Which oracles the counterexample ledger has caught contradicting themselves. Injected, not
        #: imported: the broker does not get to decide what counts as a broken instrument, and a
        #: quarantined oracle must not quietly bench the gap it was supposed to prove (AGENTS.md:
        #: "an unwired oracle is a receipt, not a `blocked`").
        self._quarantine = quarantine
        #: Current content fingerprint of the project, for the recalibration pass in `pick()`.
        self._game_fp = game_fp
        self.budget = budget
        self.metrics = metrics
        self.lessons = lessons
        self.reporter = reporter or (lambda s: None)
        self.abort = abort or threading.Event()
        self.stop_file = stop_file or (lambda: False)
        self.clock = clock
        self.sleep = sleep
        self.max_steps = int(max_steps)
        self.max_minutes = float(max_minutes)
        self.max_waits = int(max_waits)
        self.max_park_wakes = int(max_park_wakes)
        #: A run that can never get the box must stop with a named reason, not spin against it. This
        #: counts *consecutive* waits, not total ones: a healthy 24-hour run waits for the seat all
        #: day between productive steps, and a ceiling on that would stop a working factory while it
        #: was working. What must not be unbounded is a stretch of waiting in which nothing at all
        #: runs (AGENTS.md: waits are bounded, with a named refusal).
        self.max_total_waits = int(max_total_waits)
        self.tokens_per_session = int(tokens_per_session)
        self.last_index: GameIndex | None = None
        self.stuck: dict[str, int] = {}          # gap id → waits, so one wedged sibling cannot starve the queue
        self.actions: list[Action] = []

    # ------------------------------------------------------------------ index
    def measure(self) -> GameIndex:
        """The instrument panel. Free, so we can afford to re-read it after every step — a stale
        index is how a loop keeps chasing a gap that closed while it was busy."""
        if self._index is None:
            idx = GameIndex()
        else:
            try:
                idx = self._index()
            except Exception as exc:                        # noqa: BLE001 - the panel may not kill the run
                log.debug("index probe failed: %s", exc)
                idx = GameIndex()
                idx.unknown.append("index-unreadable")
        self.last_index = idx
        return idx

    # ------------------------------------------------------------------ pick
    def ladder_for(self, g: Gap) -> list[str]:
        for prefix, ladder in LADDERS.items():
            if g.kind.startswith(prefix):
                return ladder
        return DEFAULT_LADDER

    def untried(self, g: Gap) -> list[str]:
        """Every oracle for this gap that has not been asked yet — prover first, then the ladder."""
        asked = {(a.oracle or "").lower() for a in g.attempts}
        order: list[str] = []
        # The gap's **declared prover goes first, always**: it is the one instrument that can close
        # the claim, and asking the cheap ones before it would let a free file read sign a certificate
        # belonging to the engine (`GapLedger.settle` refuses that, and the refusal is the proof that
        # the ordering is real). Because only *untried* oracles survive this filter, the loop cannot
        # re-run a losing plan: progress requires the question to change.
        if g.oracle and g.oracle in ORACLES:
            order.append(g.oracle)
        order.extend(o for o in self.ladder_for(g) if o not in order)
        return [o for o in order if o not in asked]

    def next_oracle(self, g: Gap) -> tuple[str, str]:
        cands = self.untried(g)
        if cands:
            return cands[0], ""
        asked = sorted({(a.oracle or "").lower() for a in g.attempts})
        return "", (f"every oracle for {g.kind} has been asked once "
                    f"({', '.join(asked)}) — nothing left to try on this question")

    def affordable(self, cost: str) -> tuple[bool, str, float]:
        """Ask the box, not a config file. Returns (ok, named refusal, seconds to wait)."""
        d = self.plan.allow(cost)
        if getattr(d, "allowed", False):
            return True, "", 0.0
        return False, (getattr(d, "reason", "") or "the host refused"), float(
            getattr(self.plan, "wait_s", lambda k: 5.0)(cost))

    # ------------------------------------------------------------- ordering, recalibration
    def gain(self, g: Gap) -> float:
        """Rough expected epistemic gain of settling this claim — an **estimate used only to break a
        tie inside one cost tier**, never a probability and never a reason to skip cheaper work.

        The paper asks for Bayesian experimental design ("allocate experimental resources such that
        expected epistemic gain is maximized under these constraints", and the empirical claim that
        algorithmic selection beats human intuition). Full Bayesian design needs a posterior over
        hypotheses and a utility model; what this box can compute honestly from what it already
        records is a monotone stand-in, and it is used where the old rule was arbitrary — the order
        of two claims that cost the same:

        * **unblocks work** — open children/dependents this claim emitted or gates; settling it is
          worth more than settling a leaf, because the children are otherwise stuck;
        * **asked least** — a claim nobody has probed yet is information; one that has been probed
          four times is mostly re-measuring the same thing;
        * **spine proximity** — a claim on the critical path is worth more than polish, and the
          objective book's spine already outranks polish structurally; this only nudges ties.

        Anything here that could reorder across tiers is deliberately absent: cost tiers stay
        load-bearing, because the box — not the ranking — decides what may run now.
        """
        opens = {x.id for x in self.ledger.open_gaps()}
        # A dependent is either a child this claim emitted, or a claim that names this one as its
        # parent: both are work that cannot proceed until this one is answered.
        unblocks = sum(1 for c in (g.children or []) if c in opens)
        unblocks += sum(1 for x in self.ledger.gaps.values()
                        if x.open and x.id != g.id and x.parent == g.id)
        tried = len(g.attempts or [])
        spine = 1.0 if str(g.parent or "").startswith("spine:") or str(g.feature or "").startswith("spine:") else 0.0
        return (3.0 * unblocks) + spine + 1.0 - 0.5 * min(tried, 4)

    def _informative_first(self, gaps: list[Gap]) -> list[Gap]:
        """Cheapest tier first (unchanged), and inside a tier the most informative claim first.

        The tier is taken from the cheapest oracle this gap has **not** already asked, so a claim
        whose free probes are exhausted sinks behind one that still has a free probe available —
        which is the property the old queue order did not have.
        """
        def key(g: Gap) -> tuple[int, float, float]:
            cands = self.untried(g) or [g.oracle]
            tier = min((COST_RANK.get(ORACLE_COST.get(o, COST_FREE), 5)) for o in cands)
            return (tier, -self.gain(g), float(g.opened_ts or 0.0))
        return sorted(gaps, key=key)

    def _recalibrate(self) -> None:
        """Re-open claims that were settled against a build that no longer exists.

        One pass per fingerprint: re-measuring the same bytes a second time in the same run is churn,
        and the ledger bounds how many claims re-open at once so a one-file edit cannot empty the
        queue of work. Called from `pick()` rather than once at start-up because a build changes
        *during* a long run — that is the whole point.
        """
        if self._game_fp is None:
            return
        try:
            cur = str(self._game_fp() or "")
        except Exception as exc:                                     # noqa: BLE001 - a blind probe is fine
            log.debug("game fingerprint unavailable: %s", type(exc).__name__)
            return
        if not cur or getattr(self, "_recalibrated_fp", "") == cur:
            return
        self._recalibrated_fp = cur
        try:
            reopened, notes = self.ledger.recalibrate(cur)
        except Exception as exc:                                     # noqa: BLE001 - never a wedge
            log.debug("recalibration unavailable: %s", type(exc).__name__)
            return
        for n in notes:
            self.reporter(f"  {n}")
        if reopened:
            self.reporter(f"  recalibrated: {len(reopened)} claim(s) re-opened — they were settled "
                          f"against different bytes")
            if self.metrics is not None:
                try:
                    self.metrics.stuck(feature="", move="recalibrate", why=f"{len(reopened)} re-opened",
                                       level=0, sleep_s=0.0, added=0)
                except Exception:                                    # noqa: BLE001 - a ledger is never a wedge
                    log.debug("could not bill the recalibration", exc_info=True)

    def pick(self, idx: GameIndex | None = None) -> Action:
        """Choose the next step: the spine's own next stage first, then cheapest-affordable.

        Three orderings and no other opinion. (1) The spine outranks polish, always — the first
        working version inside 24 hours is worth more than a beautiful build that cannot boot.
        (2) Cheapest first, because free work is available even when the device and the endpoint are
        both busy, and a loop that only ever waits looks hung from the outside. (3) Among the claims
        that cost the *same*, the most informative goes first — see `gain()`.

        Before choosing anything, the queue is recalibrated against the bytes it is supposed to be
        describing: a claim settled against a different build is re-opened rather than remembered.
        """
        idx = idx or self.measure()
        self._recalibrate()
        opens = self.ledger.open_gaps()
        if not opens:
            return Action(Gap("none", oracle="measure"), kind="idle", reason="queue empty")
        spine_stage = Spine(idx).first_open
        preferred: list[Gap] = []
        if spine_stage is not None:
            want = f"spine:{spine_stage.key}"
            preferred = [g for g in opens if g.parent == want or g.feature == want]
        for g in self._informative_first(preferred or opens):
            if g.kind == "none":
                continue
            cands = self.untried(g)
            if not cands:
                # Nothing left to ask about this one: quarantine it and keep going. The old loop
                # stopped the *run* here; the feature is the unit that gets retired, not the night.
                _, exhausted = self.next_oracle(g)
                return Action(g, oracle="retire", kind="run", cost=COST_FREE, reason=exhausted)
            blocked: Action | None = None
            rationed: Action | None = None
            for oracle in cands:
                cost = ORACLE_COST.get(oracle, COST_FREE)
                q = (self._quarantine() if self._quarantine else {}) or {}
                if oracle in q:
                    # A named refusal, not a bench: the gap stays open, other oracles are still
                    # askable, and the reason says the *instrument* is the suspect.
                    self.reporter(f"  {oracle} quarantined: {q[oracle]}")
                    blocked = blocked or Action(g, oracle=oracle, kind="wait", cost=cost,
                                                reason=f"{oracle} is quarantined — {q[oracle]}")
                    continue
                already = self.ledger.refuse_repeat(g, oracle)
                if already:
                    return Action(g, oracle=oracle, kind="refused", cost=cost, reason=already)
                if cost == COST_SESSION and self.budget is not None:
                    ok, why = self.budget.allow(self.tokens_per_session)
                    if not ok:
                        # Remember it, but keep looking: a paid oracle the ration cannot buy is not a
                        # reason to skip a free oracle that can settle the same subject's neighbour.
                        rationed = rationed or Action(g, oracle=oracle, kind="refused", cost=cost,
                                                      reason=f"token ration: {why}")
                        continue
                ok, why, wait = self.affordable(cost)
                if ok:
                    self.stuck.pop(g.id, None)
                    est = self.tokens_per_session if cost == COST_SESSION else 0
                    return Action(g, oracle=oracle, kind="run", cost=cost, tokens_estimate=est,
                                  reason=f"settle {g.kind} by {oracle}")
                blocked = blocked or Action(g, oracle=oracle, kind="wait", cost=cost, reason=why)
            # Nothing this gap can ask is affordable right now. Wait on the prover's refusal (the
            # named one, from the box), and after `max_waits` push the gap to the back of the queue
            # rather than letting one wedged engine pass freeze a 24/7 run.
            if blocked is not None:
                waits = self.stuck.get(g.id, 0)
                if waits >= self.max_waits:
                    g.priority += 50
                    self.stuck[g.id] = 0
                    return Action(g, oracle=blocked.oracle, kind="wait", cost=blocked.cost,
                                  reason=f"{blocked.reason} — deferred after {waits} waits, doing other work")
                self.stuck[g.id] = waits + 1
                return blocked
            if rationed is not None:
                return rationed
            return Action(g, oracle="measure", kind="idle", reason=f"nothing to ask about {g.id}")
        return Action(Gap("none", oracle="measure"), kind="idle", reason="no actionable gap")

    # ------------------------------------------------------------------ step
    def step(self) -> StepResult:
        idx = self.measure()
        act = self.pick(idx)
        self.actions.append(act)
        if len(self.actions) > 400:
            del self.actions[:-400]
        if act.kind == "idle":
            return StepResult(gap="", kind="idle")
        if act.kind in ("wait", "refused"):
            self.ledger.record(act.gap.id, Attempt(oracle=act.oracle, ok=False,
                                                   note=f"{act.kind}: {act.reason}"))
            return StepResult(gap=act.gap.id, oracle=act.oracle, cost=act.cost, ok=False,
                              kind=act.kind, note=act.reason)
        gap, oracle = act.gap, act.oracle
        if oracle == "retire":
            self.ledger.retire(gap.id, act.reason or "ladder exhausted")
            self._note_lesson(gap, oracle, act.reason)
            return StepResult(gap=gap.id, oracle=oracle, cost=COST_FREE, ok=True, kind="retired",
                              note=act.reason)
        fn = self.executors.get(oracle)
        if fn is None:
            why = f"no executor is wired for oracle {oracle!r}"
            # A receipt, not a block: `blocked` would take the gap out of the queue for the rest of
            # the night because one of its escalation oracles happens to be unwired on this build.
            # The attempt is recorded (so it is never retried), the ladder moves on, and a gap whose
            # every oracle is unwired retires with that sentence as its diagnosis.
            self.ledger.record(gap.id, Attempt(oracle=oracle, ok=False, note=why))
            return StepResult(gap=gap.id, oracle=oracle, cost=act.cost, ok=False,
                              kind="unwired", note=why)
        t0 = self.clock()
        # Sampled at the device, not inferred from the oracle's name: the scheduler's engine claims are
        # settled by real boots through the registry, and a lane that queues for the one GPU seat has to
        # show for it in the same ledger the role lane writes — otherwise "everything heavy waits for the
        # seat" is a claim no run record can check (`Agent._note_box_pass` does the same thing one door
        # over).
        seats0 = GATE.acquisitions()
        try:
            res = fn(gap)
        except Exception as exc:                            # noqa: BLE001 - an oracle dying is data
            log.exception("oracle %s raised", oracle)
            res = ExecResult(ok=False, note=f"{type(exc).__name__}: {exc}")
        secs = max(0.0, self.clock() - t0)
        try:
            box_passes = max(0, GATE.acquisitions() - seats0)
        except Exception:                                   # noqa: BLE001 - telemetry never wins
            box_passes = 0
        if getattr(res, "unknown", False):
            self.ledger.record(gap.id, Attempt(oracle=oracle, ok=False, secs=secs,
                                               tokens=res.tokens, note=f"unknown: {res.note}"))
            self.ledger.block(gap.id, res.note or "the oracle could not tell")
            return StepResult(gap=gap.id, oracle=oracle, cost=act.cost, ok=False, kind="unknown",
                              note=res.note, secs=secs, tokens=res.tokens)
        # Open the children *before* deciding the parent closed: a settled gap that emitted new
        # work is the normal case, and the queue must already hold it when the next pick runs.
        emitted = 0
        for (kind, subject, child_oracle, detail) in (res.emits or [])[:12]:
            self.ledger.open(kind, subject, detail=detail,
                             oracle=child_oracle or "measure", origin=f"emitted:{oracle}",
                             feature=gap.feature, parent=gap.id)
            emitted += 1
        settle = None
        if res.ok:
            # Only an oracle that came back saying *yes* may try to close the claim. A godot pass that
            # prints `FAILED` still leaves a log on disk, and the log's existence is not the verdict —
            # closing on it would be the old fail-open wearing a new shape (AGENTS.md rule 5).
            settle = self.ledger.settle(gap.id, evidence=res.evidence, note=res.note, by_oracle=oracle,
                                    subject_fp=(getattr(res, "subject_fp", "") or "").strip(),
                                        verify=self._verify)
        self.ledger.record(gap.id, Attempt(oracle=oracle, ok=bool(res.ok and settle and settle.ok),
                                          secs=secs, tokens=res.tokens,
                                          note=res.note or (settle.reason if settle else ""),
                                          evidence=res.evidence))
        if res.tokens:
            try:
                # The kwarg is `oracle`, and the feature is what the per-feature cap is measured
                # against. A typo here used to be invisible: the bare except below swallowed the
                # TypeError and the day's ration never moved, so the budget was a story told by a
                # counter that never incremented.
                if self.budget is not None:
                    self.budget.spend(res.tokens, oracle=oracle, feature=gap.feature)
            except Exception:                               # noqa: BLE001 - billing never wedges a run
                log.warning("budget spend failed", exc_info=True)
        if self.metrics is not None:
            try:
                # The kwargs here are the contract: this call used to pass `reads=`/`secs=` to a
                # method that accepted neither, raised TypeError, and was swallowed by the bare
                # `except` below — so the run's own cost ledger never held one oracle step, which is
                # exactly the "counter that never incremented" failure AGENTS.md names for the
                # ration. `tests/test_broker_executors.py` now reads the JSONL back.
                self.metrics.role(feature=gap.feature, role=f"oracle:{oracle}",
                                  ok=bool(settle and settle.ok),
                                  tool_calls=1, reads=0 if act.cost == COST_SESSION else 1,
                                  engine_passes=box_passes,
                                  turns=0, tokens=res.tokens, wall_s=secs)
            except Exception:                               # noqa: BLE001 - the ledger is instrumentation
                log.debug("metric line failed", exc_info=True)
        if settle is None:
            # It reported, it did not prove. The receipt and the children stay; the gap stays open;
            # the next pick escalates to a different instrument.
            self._note_lesson(gap, oracle, res.note or "the oracle said no")
            return StepResult(gap=gap.id, oracle=oracle, cost=act.cost, ok=False, kind="reported",
                              note=res.note or "the oracle said no", secs=secs, tokens=res.tokens,
                              emitted=emitted)
        if not settle.ok:
            # The oracle ran and the ledger would not close on it (missing artefact, drift). That is
            # a refusal *with* a reason to show the model, and escalation is what makes it actionable.
            # A non-prover reporting in is the ladder working, not a failure to remember: filing it as
            # a lesson would fill the memory with the scheduler's own bookkeeping.
            if settle.kind != "wrong-oracle":
                self._note_lesson(gap, oracle, settle.reason)
            return StepResult(gap=gap.id, oracle=oracle, cost=act.cost, ok=False,
                              kind=settle.kind, note=settle.reason, secs=secs, tokens=res.tokens,
                              emitted=emitted)
        if not res.ok:
            self._note_lesson(gap, oracle, res.note or "the oracle said no")
        return StepResult(gap=gap.id, oracle=oracle, cost=act.cost, ok=bool(res.ok),
                          kind=settle.kind, note=res.note or settle.reason, secs=secs,
                          tokens=res.tokens, emitted=emitted)

    def _verify(self, evidence: str) -> str:
        """The artefact currency rule, delegated to whoever owns artefacts (`core/evidence.py`)."""
        fn = getattr(self, "verify_artefact", None)
        return fn(evidence) if callable(fn) else ""

    def _note_lesson(self, g: Gap, oracle: str, why: str) -> None:
        if self.lessons is None:
            return
        try:
            # Bounded, and saying so. `[:240]` used to do the bounding, which cut an oracle's
            # sentence wherever the bound happened to fall — usually through the middle of the clause
            # that explains the refusal — and left nothing on the record to say a piece was missing
            # (AGENTS rule 20). `diag.clip` keeps both ends and names the gap; the store keeps what it
            # is given, whole, and the brief is shortened by whoever renders it.
            self.lessons.note(kind=f"gap-{oracle}", tool=oracle, role="broker",
                              summary=diag.clip(why or g.note or "no answer", 400),
                              feature=g.feature or g.kind)
        except Exception:                                   # noqa: BLE001 - memory is an optimisation
            log.debug("lesson note failed", exc_info=True)

    # ------------------------------------------------------------------- run
    def run(self, *, seed: str = "", on_step: Callable[[StepResult, Action], None] | None = None,
            refill: Callable[[GameIndex], int] | None = None) -> BrokerReport:
        """The 24/7 loop. `refill` is where the roadmap/objective state feeds new gaps in; the broker
        itself has no opinion about where work comes from, only about what to do with it next."""
        rep = BrokerReport()
        t0 = self.clock()
        parks = 0
        while True:
            # Every trip round the loop counts, including the rounds that start nothing. A `--steps`
            # bound that only counts *work* is not a bound: a run whose queue is empty (parked) or
            # whose seat never frees (waiting) would ignore it and run past the operator's ask —
            # measured, not theorised: the parked loop here spun until the harness killed it.
            rep.loops += 1
            if self.abort.is_set() or self.stop_file():
                rep.stopped = "operator stop"
                break
            if self.max_steps and rep.loops > self.max_steps:
                rep.stopped = f"step budget reached ({self.max_steps})"
                break
            if self.max_minutes and (self.clock() - t0) >= self.max_minutes * 60.0:
                rep.stopped = f"time budget reached ({self.max_minutes:.0f} min)"
                break
            if self.max_total_waits and rep.waited > self.max_total_waits:
                rep.stopped = (f"gave up after {rep.waited} waits in a row: the box never afforded a "
                               "seat for the work that needs one")
                break
            idx = self.measure()
            spine = Spine(idx)
            rep.spine_score, rep.spine_open = spine.score, (spine.first_open.key if spine.first_open else "")
            if refill is not None:
                try:
                    rep.emitted += refill(idx) or 0
                except Exception:                           # noqa: BLE001 - the producer never stops the consumer
                    log.debug("refill failed", exc_info=True)
            act = self.pick(idx)
            if act.kind == "idle":
                # Nothing open: the ratchet gets first refusal on what "better" means now. Only when
                # it also has nothing to say does the run park — idle, cheap, and listening.
                raised, refused = self.book.raise_targets(idx)
                rep.raised += raised
                if raised:
                    self.reporter(f"  targets met → raised {raised} new target(s); keep going")
                    continue
                parks += 1
                rep.parked = True
                self.reporter("  nothing open and nothing left to raise — parked, listening for input"
                              + (f" ({'; '.join(refused[:1])})" if refused else ""))
                if self.max_park_wakes and parks > self.max_park_wakes:
                    rep.stopped = "parked with no open work and no new targets"
                    break
                if self._interruptible_sleep(30.0):
                    rep.stopped = rep.stopped or "operator stop"
                    break
                continue
            if act.kind == "wait":
                rep.waited += 1
                rep.waits_total += 1
                self.reporter(f"  [{act.cost}] {act.reason} — waiting, bounded")
                if self._interruptible_sleep(self.affordable(act.cost)[2] or 5.0):
                    rep.stopped = rep.stopped or "operator stop"
                    break
                continue
            if act.kind == "refused":
                rep.refused += 1
                self.reporter(f"  refused: {act.reason[:120]}")
                # A refusal that changes nothing must not be spun on: back the gap off so the next
                # pick moves to something else, and let the sleep keep the loop's cadence.
                act.gap.priority += 5
                self._interruptible_sleep(0.0)
                rep.steps += 1
                continue
            res = self.step()
            rep.steps += 1
            rep.tokens += res.tokens
            rep.waited = 0                              # any progress resets the wedge streak
            if res.ok and res.kind in ("settled",):
                rep.settled += 1
            rep.emitted += res.emitted
            rep.actions.append(res)
            if len(rep.actions) > 200:
                del rep.actions[:-200]
            if on_step is not None:
                try:
                    on_step(res, act)
                except Exception:                           # noqa: BLE001 - a feed that raises is not a crash pass
                    log.debug("on_step failed", exc_info=True)
            self.sleep(0.0)

        rep.wall_s = self.clock() - t0
        return rep

    def _interruptible_sleep(self, seconds: float) -> bool:
        if seconds <= 0:
            return self.abort.is_set() or self.stop_file()
        waited = 0.0
        while waited < seconds:
            if self.abort.is_set() or self.stop_file():
                return True
            step = min(1.0, seconds - waited)
            self.sleep(step)
            waited += step
        return self.abort.is_set() or self.stop_file()
