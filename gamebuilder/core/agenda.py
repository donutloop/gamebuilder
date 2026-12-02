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

KINDS = ("close-counterexample", "reask-cause", "probe-hypothesis")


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

    def to_dict(self) -> dict[str, Any]:
        return {"item": self.item.to_dict() if self.item else None, "action": self.action,
                "reason": self.reason, "budget": self.spent_of}


class Agenda:
    """Reads the artefacts, ranks the questions, and remembers what it already paid for."""

    def __init__(self, workspace: Path | str, *, clock: Callable[[], float] | None = None) -> None:
        self.root = Path(workspace).expanduser()
        self.path = self.root / PATH
        self._clock = clock or time.time
        self.notes: list[str] = []

    # ------------------------------------------------------------------ proposals (offline only)
    def propose(self, *, project: Path | str | None = None) -> list[Item]:
        """Every measurement that is missing *according to a file on disk*, ranked by gain per tier.

        Deliberately offline: no engine, no GPU seat, no completion. Proposing is free; asking is what
        costs, which is why the proposals live here and the spends live in the factory under a budget.
        """
        from . import counterfactual as cf
        items: list[Item] = []
        self.notes = []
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
                    f"answer it twice; that is a fault to read, not a boot to buy (.gamebuilder/NEEDS_OPERATOR.md)")
                continue
            answers = int(row.get("runs") or 0)
            # gain: converting "nobody has asked it twice" into a measured fact is worth one unit; the
            # claim being load-bearing for the bar's causal gates is worth another. Ordinal, documented.
            gain = 1.0 + (1.0 if believed and self._bar_weights_causal() else 0.0)
            asked = self._question_capture(row)
            if not asked.get("claims"):
                self.notes.append(f"{qid}: believed but its capture is unreadable — refusing to "
                                  f"re-ask a question we cannot reproduce exactly")
                continue
            items.append(Item(kind="reask-cause", target=qid, gain=gain, tier="engine",
                              why=(f"{qid} is held on {answers} sample(s) — believed by the model card "
                                   f"and by the bar's causal gates without a second seed to check it"),
                              # The *registered* experiment, byte-for-byte: same scene, same frame
                              # budget, same claim dicts. `core/protocol.py` rightly refuses a rerun
                              # that shrinks the experiment, so a re-ask must not be a new one.
                              args={"claims": asked["claims"], "scene": asked.get("scene") or "",
                                    "frames": asked.get("frames"), "seed_policy": "next"},
                              budget="agenda_reask_per_feature"))

        items.extend(self._open_counterexamples(proj))
        items.extend(self._queued_hypotheses())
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
            items.append(Item(kind="close-counterexample", target=ce.rule, gain=3.0, tier="engine",
                              why=(f"{ce.rule} is falsified and still open; it breaches the commit bar at "
                                   f"both levels, so settling it is the highest-value measurement available"),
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
            items.append(Item(kind="probe-hypothesis", target=fp, gain=min(0.4 + score, 1.2),
                              tier="engine",
                              why=str(getattr(c, "text", "") or getattr(c, "why", "") or "")[:400],
                              args={"candidate": fp}, budget="agenda_probe_per_feature"))
        return items

    # ------------------------------------------------------------------ the decision
    def decide(self, items: Iterable[Item] | None = None, *,
               afford: Callable[[str], Any] | None = None,
               limits: dict[str, int] | None = None) -> list[Decision]:
        """Cheapest affordable tier first, then gain. Every refusal names its number or its probe.

        `afford(tier)` is the box's answer, not a threshold table kept here — the caller passes something
        backed by `SparkPlan`, so a refusal says `MemAvailable 8.2 GiB < 10.0` rather than "no".
        """
        got = list(items) if items is not None else self.propose()
        if not got:
            return [Decision(None, "refuse", self.notes[0] if self.notes else
                             "nothing on disk says a measurement is missing — no experiment is worth a boot")]
        out: list[Decision] = []
        per_budget: dict[str, int] = {}
        limits = dict(limits or {})
        total = int(limits.pop("__total__", 0) or 0)
        spent_total = 0
        for item in self._sort(got):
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
            out.append(Decision(item, "run", item.why or item.kind, spent_of=budget))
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
                  seed: int | None = None, feature: str = "") -> None:
        """Write the receipt *before* the boot: a spend that was not billed is a spend nobody can bound."""
        rec = {"ev": "spend", "kind": item.kind, "target": item.target, "gain": round(item.gain, 3),
               "tier": item.tier, "ts": round(self._clock(), 2), "ok": bool(ok), "feature": feature}
        if seed is not None:
            rec["seed"] = int(seed)
        if seats is not None:
            rec["seats"] = int(seats)
        fp = self._fp()
        if fp:
            rec["fp"] = fp
        self._append(rec)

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
    def _sort(items: Iterable[Item]) -> list[Item]:
        """Cheapest tier first, then the biggest payoff — the tier is the constraint, gain only breaks ties."""
        return sorted(items, key=lambda i: (TIERS.index(i.tier) if i.tier in TIERS else len(TIERS),
                                             -i.gain, i.kind, i.target))


def summary(workspace: Path | str) -> dict[str, Any]:
    """What the allocator bought over the whole run — for the closing cost block, never for a gate.

    Refusals are deliberately not counted here: a refusal is a line on the feed at the moment it happens,
    and a run-total of "things we chose not to pay for" is the kind of number that quietly becomes a
    target. What a person needs from the summary is *what did the supervisor spend, and is the gauge
    currently untrusted*.
    """
    ag = Agenda(workspace)
    kinds: dict[str, int] = {}
    last = 0.0
    for rec in ag._records():
        if rec.get("ev") != "spend":
            continue
        kinds[str(rec.get("kind") or "?")] = kinds.get(str(rec.get("kind") or "?"), 0) + 1
        last = max(last, float(rec.get("ts") or 0.0))
    return {"spends": kinds, "total": sum(kinds.values()), "last_ts": last,
            "quarantine": ag.gauge_quarantined()}


def summarise(decisions: Iterable[Decision]) -> dict[str, Any]:
    """One dict for the feed, the journal and the cost block — one voice for the whole agenda."""
    run = [d for d in decisions if d.action == "run"]
    refused = [d for d in decisions if d.action != "run"]
    return {"run": len(run), "refused": len(refused),
            "kinds": sorted({str(d.item.kind) for d in run if d.item}),
            "reasons": [d.reason for d in refused][:6]}
