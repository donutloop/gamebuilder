"""The experiment allocator: which measurement should the box pay for next, and is it worth a boot?

§3.3 of the closed-loop paper states the requirement exactly — *each hypothesis can be assigned a
posterior probability of correctness together with an associated cost of validation … the aim is to
allocate experimental resources such that expected epistemic gain is maximized under these
constraints*. Until now this repo spent that way only by accident. `_causal_probe`, `_hypothesis_probe`
and the QA pass each held their own boot budget and their own `if limit <= 0: return ""`, and nothing
compared them: a run could burn its one permitted boot on a fresh hypothesis while a **falsified rule
that blocks the commit bar at both levels** sat unmeasured, and an unrepeatable held cause — the exact
thing rule 26 refuses to believe — was never re-asked, so the gate that names it could only ever fire
when two seeds happened to collide.

This module is the comparison. It is a *spending* decision and nothing else:

* **gain is measured, never asserted** — an item exists only because an artefact on disk says a
  measurement is missing (one sample of a claim the loop believes, an open refutation nobody has
  re-run since the bytes changed, a queued hypothesis nobody has asked). No artefact, no item: the
  generator that proposes work because work looks idle is the failure this repo already names
  ("inventing a repair job to look busy is the same failure wearing a productive costume");
* **the cheapest oracle that can settle the claim goes first** — a `light` (offline) item is never
  preempted by an `engine` item, and the box's own probe (`SparkPlan`) decides whether a heavy tier may
  start at all, so a refusal names the instrument that produced it (`MemAvailable`, `seat`, …) rather
  than a bare no;
* **bounded repetition, and a persisted reason** — two spends on one target is the CrashLoop shape:
  the third is refused and the reason is written where a person can read it. A re-run against
  **unchanged bytes** is refused outright (the up-to-date check): the same experiment is not a second
  opinion;
* **it may never make anything pass** — no gate, bar, ledger, chip or role scope imports this module
  (asserted by import scan in `tests/test_agenda_lane.py`), and it cannot widen `Agent.allow_only`.

Gains are **ordinal, not probabilities**: the numbers below are a ranking, deliberately derived from
how many open refusals an item would settle, and they are documented per item so a reader can disagree
with a specific value rather than with a float they cannot interpret.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

#: Where the agenda records what it paid for. Its own file, its own rules: the agenda is a spender, and
#: sharing a ledger with the evidence lane would let a spending bug reach an honesty gate.
PATH = ".gamebuilder/agenda.jsonl"
MAX_RECORDS = 400

#: The engine tiers, cheapest first. `light` costs a file read; `engine` costs the one GPU seat.
TIERS = ("light", "engine")

#: How long a self-contradicting gauge stays untrusted for *spending* purposes. Bounded for the same
#: reason `safety/gpu.py`'s wait and `stuck_*_caps` are: one bad hour must not bench the only engine,
#: and an unbounded gate reads as a hung factory to whoever is watching the run.
QUARANTINE_MAX_S = 1800.0

log = logging.getLogger(__name__)

KINDS = ("close-counterexample", "reask-cause", "probe-hypothesis", "revisit-refuted")

#: The prior each kind starts life with, and the reason for each number. These are **priors**, not
#: findings: `reconcile()` below replaces them with a measured rate once enough outcomes exist, because
#: an allocator whose ranking nobody can falsify is a taste, not an instrument.
#:   * an open refutation is worth most — it breaches the commit bar at both levels, so settling it is
#:     the only measurement that can unblock a feature;
#:   * a believed-but-unrepeated cause is second: the bar's causal gates and `docs/MODEL.md` lean on it,
#:     and rule 26 refuses to believe it unmeasured;
#:   * a fresh question is worth least, and is capped so curiosity can never outrank a belief.
#: Ordinal, documented, and *overridable by measurement* (`_weighted`): a kind that keeps buying silence
#: falls below a kind that keeps moving a belief. `revisit-refuted` sits between a re-ask and a probe —
#: recovering a currently-unexplained fact is real epistemic gain, and it is also the coin flip of the
#: lot, which is why it does not outrank making a believed cause repeatable.
BASE_GAIN = {"close-counterexample": 3.0, "reask-cause": 2.0, "probe-hypothesis": 1.2,
             "revisit-refuted": 1.6}

#: Outcomes that moved a belief. `contradicted` is a win on purpose: buying the answer "this cause is
#: flaky, do not believe it" is exactly as valuable as buying the answer "it repeats" — both change what
#: the loop may hold, which is the only thing a measurement is for.
WINS = ("settled", "repeated", "contradicted", "answered", "re-explained")

#: How many times one spend may be re-checked before its non-result is accepted. Bounded so an
#: unanswered probe cannot be reconciled forever, while still allowing the capture to land late.
YIELD_TRIES = 3

#: Below this many observed outcomes the measured rate is treated as **unknown**: one lucky boot is not
#: evidence, and a rate computed over it would let a single accident rewire the whole ranking.
YIELD_MIN = 3


@dataclass
class Item:
    """One measurement the box could pay for, and what paying for it would buy."""

    kind: str
    target: str                                  # claim id, rule id, or hypothesis question fp
    gain: float
    tier: str = "engine"
    why: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    budget: str = ""                             # which per-feature ceiling it draws on

    def key(self) -> str:
        return f"{self.kind}:{self.target}"

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "target": self.target, "gain": round(self.gain, 3),
                "tier": self.tier, "why": self.why, "budget": self.budget}


@dataclass
class Decision:
    """What the agenda answered for one item: run it, or say why not. A refusal always has a sentence."""

    item: Item | None
    action: str                                  # "run" | "refuse"
    reason: str
    spent_of: str = ""
    #: True when the diversity tie-break moved this item ahead of an equally valuable one that had
    #: already been probed to death. Recorded rather than silently applied, so a person can disagree
    #: with a specific ordering choice afterwards.
    diversified: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"item": self.item.to_dict() if self.item else None, "action": self.action,
                "reason": self.reason, "budget": self.spent_of, "diversified": self.diversified}


class Agenda:
    """Reads the artefacts, ranks the questions, and remembers what it already paid for."""

    def __init__(self, workspace: Path | str, *, clock: Callable[[], float] | None = None) -> None:
        self.root = Path(workspace).expanduser()
        self.path = self.root / PATH
        self._clock = clock or time.time
        self.notes: list[str] = []
        #: How many items the diversity tie-break moved, for the last `decide()` only.
        self._ties_broken = 0

    # ------------------------------------------------------------------ yields (§3.3's feedback edge)
    def reconcile(self) -> list[dict[str, Any]]:
        """Say what each bought measurement actually achieved — read from the artefacts, never from the tool.

        This is the edge that turns the ranking from a taste into an instrument: a spend is booked against
        what the bytes now say, so a kind that keeps buying silence stops outranking a kind that keeps
        moving a belief. Three deliberate refusals to flatter the loop:

        * an engine pass that returned `ok` but settled nothing is **not** a win — the tool's own verdict
          is a self-report, and this repo does not credit self-reports (rule 5);
        * a refutation that was already closed *before* the boot is `settled-before`, not a win: somebody
          else closed it and our boot bought nothing;
        * a rerun that reproduced the same failure is `reproduced`, not a win. The bar still breaches and
          the feature still cannot ship, so crediting it is how an allocator learns to keep measuring a bug
          nobody has fixed.

        Idempotent and offline: no engine, no seat, no completion. Called from `propose()`, so the yields
        converge even when a lane forgot (or crashed) between the boot and the bookkeeping.
        """
        records = self._records()
        last = self._latest_yields(records)
        spends = [r for r in records if r.get("ev") == "spend"]
        if not spends:
            return []
        made: list[dict[str, Any]] = []
        rep: dict[str, Any] | None = None
        answered: dict[str, str] | None = None
        sightings = None
        caps = None
        for sp in spends:
            key = str(sp.get("sid") or _spend_key(sp))   # sids from v2; the fallback reads older files
            prior = last.get(key)
            # A win is final. A non-win is **re-askable**, up to a small bound: reconciling a minute after
            # the boot, before the capture had landed, would otherwise stamp "silence" on a measurement
            # that answered an hour later — and absence recorded too early is a wrong answer, not an
            # honest one.
            if prior is not None and (str(prior.get("yield")) in WINS
                                      or int(prior.get("tries") or 1) >= YIELD_TRIES):
                continue
            kind = str(sp.get("kind") or "")
            target = str(sp.get("target") or "")
            when = float(sp.get("ts") or 0.0)
            outcome, detail = "unreadable", "no artefact to check the spend against"
            try:
                if kind == "reask-cause":
                    if rep is None:
                        from .counterfactual import repeatability
                        rep = repeatability(self.root)
                    row = (rep.get("questions") or {}).get(target) or {}
                    if not self._row_bought_by_this_boot(row, when):
                        # The claim may repeat perfectly well on samples that were already on disk when we
                        # paid. Crediting those would be the tool's self-report by another route: the boot
                        # is only credited with the sample it actually produced.
                        outcome, detail = "no-sample", ("the box never answered again after we paid — the "
                                                        "boot was billed and bought nothing")
                    elif row.get("reliable") is True:
                        outcome, detail = "repeated", "the box answered the same way twice"
                    elif row.get("reliable") is False:
                        outcome, detail = "contradicted", (str(row.get("why") or ""))[:160]
                    elif int(row.get("runs") or 0) <= 1:
                        outcome, detail = "no-sample", ("the second seed never reached disk — the boot "
                                                        "was billed and bought nothing")
                    else:
                        outcome, detail = "no-verdict", ("asked twice, still nothing measured: the game "
                                                         "never reported what the rule needed")
                elif kind == "revisit-refuted":
                    if caps is None:
                        from .counterfactual import captures as _captures
                        caps = _captures(self.root)
                    qid = target.split("@", 1)[0]
                    after = [str(v.get("state") or "") for cap in caps
                             if float(cap.get("ts") or 0.0) >= when
                             for v in (cap.get("verdicts") or [])
                             if str(v.get("id") or "") == qid]
                    if not after:
                        outcome, detail = "no-sample", ("the box never answered after we paid — the boot "
                                                        "was billed and bought nothing")
                    elif any(s_ != "refuted" for s_ in after):
                        outcome, detail = "re-explained", ("the rejection did not survive the new bytes: "
                                                           f"it now answers {sorted(set(after))[0]}")
                    else:
                        outcome, detail = "still-refuted", ("asked again under the new bytes and rejected "
                                                            "again — the hypothesis stays marginal")
                elif kind == "close-counterexample":
                    if sightings is None:
                        sightings = self._sightings()
                    seen = sightings.get(target) or {}
                    status = str(seen.get("status") or "")
                    if not seen:
                        outcome, detail = "unreadable", "the rule is not in the counterexample ledger"
                    elif status == "settled" and float(seen.get("last_ts") or 0.0) >= when:
                        outcome, detail = "settled", str(seen.get("settled_by") or "a later capture")
                    elif status == "settled":
                        outcome, detail = "settled-before", ("it was already closed when we paid; the boot "
                                                             "bought nothing")
                    else:
                        outcome, detail = "reproduced", ("still open — the rerun confirmed it, which the "
                                                         "author needed and the bar did not")
                else:
                    if answered is None:
                        from .counterfactual import answered_questions
                        answered = answered_questions(self.root)
                    state = (answered or {}).get(target)
                    if state:
                        outcome, detail = "answered", f"the engine said {state}"
                    elif self._hypothesis_refused(target):
                        outcome, detail = "refused", ("the closed vocabulary would not accept it; it was "
                                                      "never an experiment")
                    else:
                        outcome, detail = "silence", ("asked and nothing measurable came back — absence, "
                                                      "not an answer")
            except Exception as exc:                                 # noqa: BLE001 - yields never wedge a run
                log.debug("could not reconcile an agenda spend", exc_info=True)
                outcome, detail = "unreadable", f"{type(exc).__name__}"
            rec = {"ev": "yield", "of": key, "kind": kind, "target": target, "yield": outcome,
                   "detail": detail[:200], "ts": round(self._clock(), 2),
                   "tries": int((prior or {}).get("tries") or 0) + 1}
            self._append(rec)
            last[key] = rec
            made.append(rec)
        self._yields = None                                          # the next read must see the new lines
        for rec in made:
            if rec["yield"] not in WINS:
                self.notes.append(f"the boot bought for {rec['kind']} `{rec['target']}` achieved "
                                  f"{rec['yield']} — {rec['detail']}")
        return made

    def yield_stats(self) -> dict[str, dict[str, Any]]:
        """Per kind: what we paid for, and how often it moved a belief — or `unknown`, which is not 0."""
        if getattr(self, "_yields", None) is None:
            # Reconcile on read. A tally that only reflects the last time somebody *remembered* to
            # update it is the two-voices-one-fact bug waiting to happen: the artefacts are the truth, and
            # a getter that reads a stale counter is worse than one that computes.
            self.reconcile()
            recs = self._records()
            out: dict[str, dict[str, Any]] = {}
            latest = self._latest_yields(recs)
            for kind in KINDS:
                spends = [r for r in recs if r.get("ev") == "spend" and str(r.get("kind")) == kind]
                yields = [r for r in latest.values() if str(r.get("kind")) == kind]
                wins = sum(1 for r in yields if str(r.get("yield")) in WINS)
                out[kind] = {"spends": len(spends), "observed": len(yields), "wins": wins,
                             "pending": max(0, len(spends) - len(yields)),
                             "rate": (round(wins / len(yields), 3) if yields else None)}
            self._yields = out
        return self._yields

    def _weighted(self, kind: str, base: float) -> tuple[float, str]:
        """Prior gain × the measured rate. Under `YIELD_MIN` outcomes the prior stands — and says so.

        The weight is deliberately blunt (`0.5 + rate`, so a kind that has never paid off keeps half its
        claim and a kind that always does takes half again). It is an ordering, not a probability, and the
        sentence it writes into `why` is the auditable part: a person can read `3/4 of the boots bought
        for reask-cause moved a belief` and disagree with it.
        """
        stats = self.yield_stats().get(kind) or {}
        seen = int(stats.get("observed") or 0)
        if seen < YIELD_MIN:
            return base, (f"prior {base:.1f}; {seen} outcome(s) observed, below the {YIELD_MIN} needed to "
                          f"reweight")
        rate = float(stats.get("rate") or 0.0)
        weight = 0.5 + rate
        return round(base * weight, 3), (f"{stats.get('wins', 0)}/{seen} of the boots bought for {kind} "
                                         f"moved a belief (rate {rate:.2f} → ×{weight:.2f})")

    def _row_bought_by_this_boot(self, row: dict[str, Any], when: float) -> bool:
        """Did any capture behind this answer land *after* we paid for it?

        Mtime, not content, is the right instrument here: the question is "when did the box write this",
        and the content question is what `repeatability` itself answers.
        """
        for rel in row.get("artefacts") or []:
            try:
                if (self.root / str(rel)).stat().st_mtime >= when - 1.0:
                    return True
            except OSError:
                continue
        return False

    @staticmethod
    def _latest_yields(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """One verdict per spend — the last one written, so a revision replaces instead of double-counting."""
        out: dict[str, dict[str, Any]] = {}
        for rec in records:
            if rec.get("ev") == "yield":
                out[str(rec.get("of"))] = rec
        return out

    def _sightings(self) -> dict[str, dict[str, Any]]:
        try:
            from .counterexamples import CounterexampleStore
            return CounterexampleStore(self.root, clock=self._clock).sightings()
        except Exception:                                            # noqa: BLE001 - absence is unreadable
            return {}

    def _hypothesis_refused(self, fp: str) -> bool:
        try:
            from .abduction import HypothesisLedger
            for rec in HypothesisLedger(self.root)._records():
                if str(rec.get("fp") or "") == fp and str(rec.get("status") or "") == "refused":
                    return True
        except Exception:                                            # noqa: BLE001 - best effort
            log.debug("could not read the hypothesis queue for a probe outcome", exc_info=True)
        return False

    # ------------------------------------------------------------------ proposals (offline only)
    def propose(self, *, project: Path | str | None = None) -> list[Item]:
        """Every measurement that is missing *according to a file on disk*, ranked by gain per tier.

        Deliberately offline: no engine, no GPU seat, no completion. Proposing is free; asking is what
        costs, which is why the proposals live here and the spends live in the factory under a budget.
        """
        from . import counterfactual as cf
        items: list[Item] = []
        self.notes = []
        self._yields = None                                   # gains must be weighted by what just landed
        self.reconcile()                                      # the feedback edge, before any ranking
        proj = Path(project).expanduser() if project is not None else self.root
        rep = cf.repeatability(self.root)
        for note in rep.get("notes") or []:
            self.notes.append(str(note))

        quarantined = self.gauge_quarantined()
        for qid, row in sorted((rep.get("questions") or {}).items()):
            states = sorted({s for v in (row.get("answers") or {}).values() for s in v})
            believed = "held" in states
            if not believed:
                continue                          # nothing believed → nothing to make trustworthy
            if row.get("reliable") is True:
                continue                          # it already repeated: a third sample buys nothing here
            if quarantined:
                self.notes.append(f"re-ask of {qid} refused: {quarantined}")
                continue
            spent = self._spent("reask-cause", qid)
            if spent >= 2:
                self.notes.append(
                    f"re-ask of {qid} refused twice already at the same bytes — the box would not "
                    f"answer it twice, so no boot is bought for it; the gauge fault is booked in "
                    f".gamebuilder/causal_gauge.json and the question stays open for fresh bytes")
                continue
            answers = int(row.get("runs") or 0)
            # gain: converting "nobody has asked it twice" into a measured fact is worth one unit; the
            # claim being load-bearing for the bar's causal gates is worth another. Ordinal, documented.
            base = BASE_GAIN["reask-cause"]
            if believed and not self._bar_weights_causal():
                base = 1.0                    # nothing in the bar leans on this cause: half the value
            gain, weight_why = self._weighted("reask-cause", base)
            asked = self._question_capture(row)
            if not asked.get("claims"):
                self.notes.append(f"{qid}: believed but its capture is unreadable — refusing to "
                                  f"re-ask a question we cannot reproduce exactly")
                continue
            items.append(Item(kind="reask-cause", target=qid, gain=gain, tier="engine",
                              why=(f"{qid} is held on {answers} sample(s) — believed by the model card "
                                   f"and by the bar's causal gates without a second seed to check it"
                                   f" [{weight_why}]"),
                              # The *registered* experiment, byte-for-byte: same scene, same frame
                              # budget, same claim dicts. `core/protocol.py` rightly refuses a rerun
                              # that shrinks the experiment, so a re-ask must not be a new one.
                              args={"claims": asked["claims"], "scene": asked.get("scene") or "",
                                    "frames": asked.get("frames"), "seed_policy": "next"},
                              budget="agenda_reask_per_feature"))

        items.extend(self._open_counterexamples(proj))
        items.extend(self._queued_hypotheses())
        # ---- §3.5: a rejected hypothesis, under a model that no longer exists ------------------
        # "Identify contexts in which rejected or marginal hypotheses acquire new explanatory relevance"
        # is the paper's *larger* loop, and the failure mode it names is a loop that only ever staffs new
        # questions while its own rejected ideas sit unexamined. Two things must be measured for that to
        # be a measurement rather than another chance to browse: the fact the claim was about is **still
        # unexplained** (no held claim answers to that observable anywhere on disk), and the bytes it was
        # refuted against are **not the bytes the game is now made of**. Same bytes ⇒ a rerun is a
        # recalibration of an answer we have, and the lane says so instead of buying it.
        cur_fp = cf.subject_fingerprint(proj)
        caps = cf.captures(self.root)
        explained: set[str] = set()
        for cap in caps:
            for v in cap.get("verdicts") or []:
                if str(v.get("state") or "") == "held" and v.get("observable"):
                    explained.add(str(v["observable"]))
        noted_same_bytes: set[str] = set()
        for cap in caps:
            tested_fp = str(cap.get("subject_fp") or "")
            for v in cap.get("verdicts") or []:
                if str(v.get("state") or "") != "refuted":
                    continue
                obs = str(v.get("observable") or "")
                qid = str(v.get("id") or "?")
                if not obs or obs in explained:
                    continue                       # the fact already has a cause: nothing to recover
                if not tested_fp or not cur_fp:
                    self.notes.append(
                        f"{qid}: refuted, but the bytes it was tested against (or the current ones) are "
                        f"unknown — absence is not a changed ontology, so nothing is re-asked")
                    continue
                if tested_fp == cur_fp:
                    if qid not in noted_same_bytes:
                        noted_same_bytes.add(qid)
                        self.notes.append(
                            f"{qid}: refuted against these very bytes — re-asking it now would be a "
                            f"recalibration of an answer we already have, not a new experiment")
                    continue
                if quarantined:
                    self.notes.append(f"revisit of {qid} refused: {quarantined}")
                    continue
                det = v.get("detail") or {}
                args = dict(det.get("args") or {})
                if not args:
                    self.notes.append(f"{qid}: refusing to re-ask a question whose bytes the capture "
                                      f"cannot reproduce — inventing the intervention would invent the "
                                      f"experiment")
                    continue
                # The target *carries the bytes it was refuted against*: that is the identity of the
                # question-and-context pair, so "have we already paid to ask this one again" cannot be
                # answered by an unrelated earlier revisit.
                target = f"{qid}@{tested_fp[:12]}"
                if self._spent("revisit-refuted", target) >= 1:
                    self.notes.append(
                        f"{qid} was already re-asked once against these bytes and answered the same way "
                        f"(or the answer is not on disk) — a third opinion from a frozen question is an "
                        f"invoice, not information")
                    continue
                gain, weight_why = self._weighted("revisit-refuted", BASE_GAIN["revisit-refuted"])
                items.append(Item(
                    kind="revisit-refuted", target=target, gain=gain, tier="engine",
                    why=(f"`{obs}` has no explanation anyone has measured, and the only claim about it "
                         f"is `refuted` against bytes that no longer exist ({tested_fp[:12]}… → "
                         f"{cur_fp[:12]}…): the game changed, the rejection may have too [{weight_why}]"),
                    budget="agenda_revisit_per_feature",
                    args={"claims": [{"id": qid, "kind": v.get("kind", ""), "text": v.get("text", ""),
                                      "observable": obs, **args}],
                          "scene": str(cap.get("scene") or ""),
                          "frames": int(cap.get("frames") or 0) or None}))

        return self._sort(items)

    def _bar_weights_causal(self) -> bool:
        """Does the quality bar actually ask for causal evidence? Measured from the plan, not assumed."""
        try:
            from .production import PlanStore
            plan = PlanStore(self.root).load()
        except Exception:                                            # noqa: BLE001 - unreadable plan
            return False
        return bool(getattr(plan, "causal_claims", ()) if plan else ())

    def _question_capture(self, row: dict[str, Any]) -> dict[str, Any]:
        """The capture the belief was earned from — its claim args, scene and frame budget verbatim.

        Read from the artefact the repeatability table itself names, not from a summarised reader: a
        re-ask that silently changes a claim, a scene or a frame budget is a *different* experiment, and
        `core/protocol.py` would be right to refuse it. Refusing here is cheaper than a boot that comes
        back as `protocol-drift`.
        """
        for rel in row.get("artefacts") or []:
            try:
                doc = json.loads((self.root / str(rel)).read_text(encoding="utf-8"))
            except Exception:                                        # noqa: BLE001 - torn ≠ absent
                self.notes.append(f"{rel} could not be read; its question cannot be re-asked exactly")
                continue
            if isinstance(doc, dict) and doc.get("claims"):
                return {"claims": [dict(c) for c in doc["claims"] if isinstance(c, dict)],
                        "scene": str(doc.get("scene") or ""), "frames": doc.get("frames")}
        return {}

    def _open_counterexamples(self, proj: Path) -> list[Item]:
        """Open refutations are the most valuable measurement available — if somebody has changed anything."""
        items: list[Item] = []
        try:
            from .counterexamples import CounterexampleStore
            store = CounterexampleStore(self.root, clock=self._clock)
            opens = store.open()
        except Exception:                                            # noqa: BLE001 - a torn ledger is a note
            self.notes.append("the counterexample ledger could not be read — no rerun proposed")
            return items
        for ce in opens:
            spent = self._spent("close-counterexample", ce.rule)
            if spent >= 2:
                self.notes.append(f"{ce.rule}: two reruns already bought — the fix is staffed work, "
                                  f"not another measurement")
                continue
            if not self._bytes_moved("close-counterexample", ce.rule, proj):
                self.notes.append(f"{ce.rule}: refused — the project bytes are unchanged since the last "
                                  f"run, and the same experiment is not a second opinion")
                continue
            gain, weight_why = self._weighted("close-counterexample", BASE_GAIN["close-counterexample"])
            items.append(Item(kind="close-counterexample", target=ce.rule, gain=gain, tier="engine",
                              why=(f"{ce.rule} is falsified and still open; it breaches the commit bar at "
                                   f"both levels, so settling it is the highest-value measurement "
                                   f"available [{weight_why}]"),
                              args={"rule": ce.rule, "scene": ce.scene, "seed": ce.seed},
                              budget="agenda_rerun_per_feature"))
        return items

    def _queued_hypotheses(self) -> list[Item]:
        """What the abductor proposed and nobody has asked yet — the ordinary case, ranked last by cost."""
        items: list[Item] = []
        try:
            from .abduction import HypothesisLedger
            cands = HypothesisLedger(self.root).queue(status="proposed")
        except Exception:                                            # noqa: BLE001 - scenery, not a gate
            self.notes.append("the hypothesis queue could not be read — no probe proposed")
            return items
        for c in cands:
            # `fp`, not `fingerprint`: a wrong attribute name here reads as "no candidate has an id" and
            # the whole proposal class silently vanishes from the agenda — which is exactly the shape of
            # bug this repo calls an unmeasured lane, so the test that catches it is below.
            fp = str(getattr(c, "fp", "") or "")
            if not fp or self._spent("probe-hypothesis", fp) >= 1:
                continue
            score = float(getattr(c, "score", 0.0) or 0.0)
            # An ordinary new question is worth less than making a believed cause reproducible, and far
            # less than closing a blocking refutation. The cap is what keeps that true by construction.
            gain, weight_why = self._weighted("probe-hypothesis", min(0.4 + score,
                                                                     BASE_GAIN["probe-hypothesis"]))
            items.append(Item(kind="probe-hypothesis", target=fp, gain=gain,
                              tier="engine",
                              why=(str(getattr(c, "text", "") or getattr(c, "why", "") or "")[:330]
                                   + f" [{weight_why}]"),
                              args={"candidate": fp}, budget="agenda_probe_per_feature"))
        return items

    # ------------------------------------------------------------------ the decision
    def decide(self, items: Iterable[Item] | None = None, *,
               afford: Callable[[str], Any] | None = None,
               limits: dict[str, int] | None = None,
               attention: Any = None) -> list[Decision]:
        """Cheapest affordable tier first, then gain. Every refusal names its number or its probe.

        `afford(tier)` is the box's answer, not a threshold table kept here — the caller passes something
        backed by `SparkPlan`, so a refusal says `MemAvailable 8.2 GiB < 10.0` rather than "no".
        """
        # §3.5's antidote to self-narrowing, applied where it is free. The paper names the failure ("may
        # self-narrow, converging on locally familiar patterns") and the cure ("explicit diversity
        # constraints"), and this box's honest version is a **tie-break**: among the questions the loop was
        # already going to ask, at the same cost and the same measured payoff, ask the one about the part of
        # the game it has not been forcing. It is not a gain bonus — buying a boot for curiosity is exactly
        # what §3.3's cost constraint exists to stop, and a bonus that could outvote payoff would spend the
        # operator's GPU on novelty. Unknown attention leaves the order exactly as it was.
        usage = self._usage_map(attention)
        got = list(items) if items is not None else self.propose()
        if not got:
            return [Decision(None, "refuse", self.notes[0] if self.notes else
                             "nothing on disk says a measurement is missing — no experiment is worth a boot")]
        out: list[Decision] = []
        per_budget: dict[str, int] = {}
        limits = dict(limits or {})
        total = int(limits.pop("__total__", 0) or 0)
        spent_total = 0
        plain = self._sort(got)
        diversified_order = self._sort(got, usage) if usage else plain
        # "Sent to fresher ground" means *promoted over something we would otherwise have asked first*,
        # not merely "its slot moved": when two items swap, one boot went to untouched property and one
        # was delayed, and printing 2 would tell the operator two fresh measurements were bought.
        moved = self._promoted(plain, usage)
        self._ties_broken = len(moved)
        for item in diversified_order:
            budget = item.budget or "agenda_spends_per_feature"
            cap = int(limits.get(budget, 0) or 0)
            if cap <= 0:
                out.append(Decision(item, "refuse", f"{budget} is 0 — this kind of spend is switched off",
                                    spent_of=budget))
                continue
            if per_budget.get(budget, 0) >= cap:
                out.append(Decision(item, "refuse",
                                    f"{budget} spent ({per_budget[budget]} of {cap} this feature)",
                                    spent_of=budget))
                continue
            if total and spent_total >= total:
                out.append(Decision(item, "refuse",
                                    f"agenda ceiling spent ({spent_total} of {total} boots this feature)",
                                    spent_of="agenda_spends_per_feature"))
                continue
            if afford is not None:
                verdict = afford(item.tier)
                allowed, why = self._verdict(verdict)
                if not allowed:
                    out.append(Decision(item, "refuse", f"the box will not afford a {item.tier} pass: {why}",
                                        spent_of=budget))
                    continue
            per_budget[budget] = per_budget.get(budget, 0) + 1
            spent_total += 1
            out.append(Decision(item, "run", item.why or item.kind, spent_of=budget,
                                diversified=item.key() in moved))
        return out

    @staticmethod
    def _verdict(v: Any) -> tuple[bool, str]:
        if v is None:
            return True, ""
        if isinstance(v, bool):
            return v, "" if v else "affordability said no"
        if isinstance(v, tuple) and len(v) == 2:
            return bool(v[0]), str(v[1] or ("affordability said no" if not v[0] else ""))
        allowed = bool(getattr(v, "allowed", getattr(v, "ok", True)))
        why = str(getattr(v, "reason", "") or getattr(v, "why", "") or "")
        return allowed, why

    # ------------------------------------------------------------------ spend bookkeeping
    def note_spend(self, item: Item, *, ok: bool = True, seats: int | None = None,
                  seed: int | None = None, feature: str = "") -> str:
        """Write the receipt *before* the boot: a spend that was not billed is a spend nobody can bound.

        Each receipt gets its own `sid`, because two boots bought for one question in the same tick are
        two boots: keying a yield on the timestamp alone reported one result for both, which flatters the
        allocator exactly where a bound should be squeezing it.
        """
        prior = [r for r in self._records() if r.get("ev") == "spend"]
        sid = f"{round(self._clock(), 2)}-{len(prior)}"
        rec = {"ev": "spend", "sid": sid, "kind": item.kind, "target": item.target,
               "gain": round(item.gain, 3), "tier": item.tier, "ts": round(self._clock(), 2),
               "ok": bool(ok), "feature": feature}
        if seed is not None:
            rec["seed"] = int(seed)
        if seats is not None:
            rec["seats"] = int(seats)
        fp = self._fp()
        if fp:
            rec["fp"] = fp
        self._append(rec)
        return sid

    def spent(self, kind: str = "", target: str = "") -> int:
        return self._spent(kind, target)

    def gauge_quarantined(self, *, max_s: float | None = None) -> str:
        """Why the causal gauge is not worth paying for right now, or "" if it is.

        Set when the same experiment, on the same bytes, **with the same seed** produced two answers
        (rule 26's instrument fault). It refuses *spending*, never a verdict, and it expires — a fault
        stays readable forever in the repeatability table, but one bad hour must not bench the engine.
        """
        window = QUARANTINE_MAX_S
        if max_s is not None:
            window = float(max_s)
        state = self._read_quarantine()
        if not state:
            return ""
        first = float(state.get("first_ts") or 0.0)
        left = first + window - self._clock()
        if left <= 0:
            return ""
        return (f"the perturb gauge contradicted itself {int(self._clock() - first)}s ago on identical "
                f"bytes and seed (an instrument fault, not a game bug); causal spend parked for "
                f"{int(left)}s — the fault stays listed in the repeatability table for a person to read")

    def note_gauge_fault(self, *, reason: str) -> None:
        """Record that the instrument just contradicted itself (called by the lane that measured it)."""
        existing = self._read_quarantine()
        first = float(existing.get("first_ts") or 0.0) if existing else self._clock()
        self._quarantine_path.write_text(json.dumps(
            {"first_ts": round(first, 2), "ts": round(self._clock(), 2), "reason": reason},
            sort_keys=True), encoding="utf-8")

    @property
    def _quarantine_path(self) -> Path:
        return self.root / ".gamebuilder" / "causal_gauge.json"

    def _read_quarantine(self) -> dict[str, Any]:
        try:
            if not self._quarantine_path.is_file():
                return {}
            doc = json.loads(self._quarantine_path.read_text(encoding="utf-8"))
            return doc if isinstance(doc, dict) else {}
        except Exception:                                            # noqa: BLE001 - torn ≠ faulted
            self.notes.append("the gauge quarantine file is unreadable — treated as unfaulted")
            return {}

    def _spent(self, kind: str, target: str) -> int:
        n = 0
        for rec in self._records():
            if rec.get("ev") == "spend" and str(rec.get("kind")) == kind and str(rec.get("target")) == target:
                n += 1
        return n

    def _bytes_moved(self, kind: str, target: str, proj: Path) -> bool:
        """True unless the last spend on this target was at the same bytes as now.

        The up-to-date check, borrowed for epistemics: a rerun whose inputs are byte-identical to the
        last one is the same experiment, and paying for it twice is what the livelock lane exists to
        stop. Unknown bytes are unknown, and unknown never refuses a measurement.
        """
        now = self._fp()
        if not now:
            return True
        for rec in reversed(self._records()):
            if (rec.get("ev") == "spend" and str(rec.get("kind")) == kind
                    and str(rec.get("target")) == target):
                seen = str(rec.get("fp") or "")
                if not seen:
                    return True                                     # unknown is never an accusation
                return seen != now
        return True

    def _fp(self) -> str:
        try:
            from .livelock import content_fingerprint
            return str(content_fingerprint(self.root) or "")
        except Exception:                                            # noqa: BLE001 - unreadable ⇒ unknown
            return ""

    # ------------------------------------------------------------------ storage
    def _records(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        out: list[dict[str, Any]] = []
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                self.notes.append("agenda: a torn line was dropped")
                continue
            if isinstance(rec, dict):
                out.append(rec)
        return out

    def _append(self, rec: dict[str, Any]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            recs = self._records() + [rec]
            if len(recs) > MAX_RECORDS:
                keep = recs[-MAX_RECORDS:]
                self.notes.append(f"agenda ledger trimmed to {MAX_RECORDS} lines "
                                  f"({len(recs) - MAX_RECORDS} oldest forgotten)")
                recs = keep
                self.path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in recs),
                                     encoding="utf-8")
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
        except OSError as exc:                                        # noqa: BLE001 - never wedge a run
            self.notes.append(f"agenda ledger unwritable: {exc}")

    @staticmethod
    def _usage_map(attention: Any) -> dict[str, int]:
        """lever -> how many boots already forced it, from the diversity report. `None` = unknown."""
        levers = getattr(attention, "levers", None)
        if not isinstance(levers, dict) or not levers:
            return {}
        return {str(k).lower(): int(v) for k, v in levers.items()}

    @staticmethod
    def _lever_key(item: "Item") -> str:
        """The lever an item would force, in the attention report's own spelling."""
        args = item.args or {}
        action = str(args.get("action") or "")
        if action:
            return f"action:{action}".lower()
        node, prop = str(args.get("node") or ""), str(args.get("property") or "")
        return f"{node}.{prop}".lower() if node and prop else ""

    @classmethod
    def _promoted(cls, plain: list["Item"], usage: dict[str, int]) -> set[str]:
        """Keys of items that a *worn* peer was quietly preferred to before the diversity key existed."""
        out: set[str] = set()
        for i, item in enumerate(plain):
            mine = usage.get(cls._lever_key(item), 0)
            for other in plain[:i]:
                if (other.tier, other.gain, other.budget) != (item.tier, item.gain, item.budget):
                    continue
                if usage.get(cls._lever_key(other), 0) > mine:
                    out.add(item.key())
                    break
        return out

    @classmethod
    def _sort(cls, items: Iterable["Item"], usage: dict[str, int] | None = None) -> list["Item"]:
        """Cheapest tier first, then the biggest payoff — the tier is the constraint, gain only breaks ties.

        With a usage map, a third key appears *below* gain: the least-forced lever goes first. An item
        whose lever is unknown (or when nothing has been measured) gets 0, which is neutral: unmeasured
        must never read as "never touched, so send it first", because that would let absence outrank
        evidence — the same prohibition the allocator's yields obey.
        """
        usage = usage or {}

        def worn(i: "Item") -> int:
            return int(usage.get(cls._lever_key(i), 0)) if usage else 0

        return sorted(items, key=lambda i: (TIERS.index(i.tier) if i.tier in TIERS else len(TIERS),
                                             -i.gain, worn(i), i.kind, i.target))


def summary(workspace: Path | str) -> dict[str, Any]:
    """What the allocator bought over the whole run — for the closing cost block, never for a gate.

    Refusals are deliberately not counted here: a refusal is a line on the feed at the moment it happens,
    and a run-total of "things we chose not to pay for" is the kind of number that quietly becomes a
    target. What a person needs from the summary is *what did the supervisor spend, and is the gauge
    currently untrusted*.
    """
    ag = Agenda(workspace)
    ag.reconcile()                                            # the block must not report a stale tally
    kinds: dict[str, int] = {}
    last = 0.0
    for rec in ag._records():
        if rec.get("ev") != "spend":
            continue
        kinds[str(rec.get("kind") or "?")] = kinds.get(str(rec.get("kind") or "?"), 0) + 1
        last = max(last, float(rec.get("ts") or 0.0))
    stats = ag.yield_stats()
    return {"spends": kinds, "total": sum(kinds.values()), "last_ts": last,
            "quarantine": ag.gauge_quarantined(),
            "calibration": {k: f"{v['wins']}/{v['observed']}" for k, v in stats.items()
                            if v["observed"]},
            "unobserved": {k: v["pending"] for k, v in stats.items() if v["pending"]},
            "wasted": sum(1 for r in Agenda._latest_yields(ag._records()).values()
                          if str(r.get("yield")) not in WINS)}


def _spend_key(rec: dict[str, Any]) -> str:
    """A spend's identity, for matching a yield to the boot it describes."""
    return f"{rec.get('ts')}|{rec.get('kind')}|{rec.get('target')}"


def summarise(decisions: Iterable[Decision]) -> dict[str, Any]:
    """One dict for the feed, the journal and the cost block — one voice for the whole agenda."""
    run = [d for d in decisions if d.action == "run"]
    refused = [d for d in decisions if d.action != "run"]
    return {"run": len(run), "refused": len(refused),
            "kinds": sorted({str(d.item.kind) for d in run if d.item}),
            # Said rather than hidden: the allocator sending a boot to the untouched corner instead of
            # the worn one is a *choice the harness made*, and an operator watching the feed is entitled
            # to know which of the loop's habits produced the run they are reading.
            "diversified": sum(1 for d in run if getattr(d, "diversified", False)),
            "reasons": [d.reason for d in refused][:6]}
