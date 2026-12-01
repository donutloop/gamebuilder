"""Gaps: the propositions a game factory is trying to settle, and what it may spend to settle them.

Why this file exists instead of "run the five roles again"
---------------------------------------------------------
The team pipeline is a human metaphor, and on one GB10 it is an expensive one: five disposable
sessions per feature, each of which starts amnesiac and re-reads the project. A shipped run burned
**303 of 338 tool calls on reads** and shipped nothing, because the reviewer and QA were paying to
discover facts the supervisor already had, and the engineer wrote no bytes at all before its session
died. Scheduling by *role* means someone works because it is their turn.

Scheduling by **gap** means work happens because a specific claim about the game is unsettled:

    "the verify pass is green"      oracle: engine-verify   cost: engine
    "the frame is not blank"        oracle: frame-review    cost: engine (+ one billed critique)
    "the tests pass, n of them"     oracle: offline-scan /  engine-verify
    "this feature has bytes"        oracle: author          cost: session
    "the look target is in scene"   oracle: lighting-readback cost: engine

Each gap names the **only** thing that can close it and what that thing costs, so the scheduler's
whole decision reduces to: settle the cheapest open gap the box can afford right now
(:class:`gamebuilder.host.dgx.SparkPlan`). Free work runs while Qwen 3.8 streams; device work runs
when the seat is free; billed work runs when the token ration allows. Nothing runs "because it is
QA's turn".

Three invariants, all asserted in `tests/test_gap_lane.py`:

1. **A settled gap carries the artefact that settled it.** A gap closed by prose is still open. The
   same honesty rule as `core/evidence.py`: `requires_artefact` oracles refuse to settle on a
   sentence, and a review of bytes that have since changed does not settle anything.
2. **An identical retry is refused, not run.** `(gap, oracle)` is asked at most once per gap; a
   repeat comes back `refused` with the receipt that says what the first ask learned. This is what
   lets the run be unbounded without
   being a spin: repeating yourself is not a plan, so escalation must change the *oracle*, and
   changing the oracle is how a stuck feature gets a new approach instead of another invoice.
3. **Settling emits new gaps.** Fixing one thing changes the facts — a new script breaks the scan, a
   first screenshot makes "is it blank?" answerable, a green feature makes the raised frame target
   the next gap. Emission is where "solving one problem reveals ten" stops being a complaint and
   becomes the loop's fuel source.

Gap prose is data. A gap's `detail` may mention a tool the reader does not hold (it arrives from the
roadmap, a library listing, or a model-written note), so the role briefs scrub it through
`prompts.scrub_names` — same rule as lessons and library listings.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

log = logging.getLogger("gamebuilder.gaps")

OPEN, SETTLED, BLOCKED, RETIRED = "open", "settled", "blocked", "retired"
ACTIVE_STATUSES = (OPEN, BLOCKED)

COST_FREE, COST_ENGINE, COST_SESSION = "offline", "engine", "session"
#: Scheduling order. Free work first is not a preference: on a box whose GPU is 94% busy with an
#: always-on inference server, the only work that is always available is the work that needs neither.
COST_RANK = {COST_FREE: 0, COST_ENGINE: 1, COST_SESSION: 2}


@dataclass(frozen=True)
class Oracle:
    """What it takes to close a kind of gap, as data.

    `needs` is the hardware/toolchain prerequisite (`godot`, `blender`, `endpoint`) that the broker
    probes before scheduling — a gap whose oracle needs a missing binary is *blocked*, not retried,
    and the refusal says which one. `artefact` means the gap cannot be settled without an on-disk
    artefact the ledger can re-hash, which is the `core/evidence.py` rule wearing a scheduler's hat.
    """

    name: str
    cost: str = COST_FREE
    artefact: str = ""
    needs: tuple[str, ...] = ()
    describe: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "cost": self.cost, "artefact": self.artefact,
                "needs": list(self.needs), "describe": self.describe}


#: The oracle catalogue. Adding an oracle here is adding a way to *know* something about the game;
#: an oracle that cannot measure anything belongs in a prompt, not in this table.
ORACLES: dict[str, Oracle] = {o.name: o for o in (
    Oracle("offline-scan", COST_FREE, describe="parse project.godot/.tscn/.tres/.gd without the engine"),
    Oracle("measure", COST_FREE, describe="re-read the objective index from artefacts on disk"),
    Oracle("checkpoint", COST_FREE, describe="take the whole-project snapshot a rework round rolls back to"),
    Oracle("respec", COST_FREE, artefact=".gamebuilder/respec/",
           describe="narrow or split the feature into pieces small enough to verify"),
    Oracle("retire", COST_FREE, describe="quarantine the feature with its written diagnosis"),
    Oracle("engine-verify", COST_ENGINE, artefact=".gamebuilder/logs/", needs=("godot",),
           describe="godot validate/import/test under --headless"),
    Oracle("frame-review", COST_ENGINE, artefact=".gamebuilder/frames/", needs=("godot", "endpoint"),
           describe="capture a frame, then have the model critique those exact bytes"),
    Oracle("lighting-readback", COST_ENGINE, artefact=".gamebuilder/env/", needs=("godot",),
           describe="author lighting through the engine and re-read the saved file"),
    Oracle("playtest", COST_ENGINE, artefact=".gamebuilder/playtest/", needs=("godot",),
           describe="press the mapped actions and sample frames/physics/pause"),
    Oracle("asset-audit", COST_FREE, artefact=".gamebuilder/assets/",
           describe="count triangles and texture bytes out of the files themselves"),
    Oracle("library-pull", COST_SESSION, artefact=".gamebuilder/vendor/", needs=("endpoint",),
           describe="fetch a borrowed asset and issue its licence receipt"),
    Oracle("author", COST_SESSION, needs=("endpoint",),
           describe="write the bytes nobody has written yet (the only tool-dense oracle)"),
    Oracle("judge", COST_SESSION, artefact=".gamebuilder/judgements/", needs=("endpoint",),
           describe="one schema-bound judgement, no tool catalogue, no wandering"),
    Oracle("vendor-decide", COST_SESSION, artefact=".gamebuilder/judgements/", needs=("endpoint",),
           describe="pick between candidate approaches on the facts already on disk"),
)}


def fingerprint(*parts: Any) -> str:
    """A stable short id for "this exact question, asked this exact way"."""
    blob = "\x1f".join(str(p or "").strip().lower()[:4000] for p in parts)
    return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()[:12]


@dataclass
class Attempt:
    """One receipt for one oracle against one gap. The run's own audit trail of *how* it tried."""

    oracle: str = ""
    ts: float = 0.0
    ok: bool = False
    secs: float = 0.0
    tokens: int = 0
    note: str = ""
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"oracle": self.oracle, "ts": round(self.ts, 3), "ok": self.ok,
                "secs": round(self.secs, 2), "tokens": int(self.tokens),
                "note": (self.note or "")[:400], "evidence": self.evidence}

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> "Attempt":
        return Attempt(str(raw.get("oracle") or ""), float(raw.get("ts") or 0),
                       bool(raw.get("ok")), float(raw.get("secs") or 0),
                       int(raw.get("tokens") or 0), str(raw.get("note") or ""),
                       str(raw.get("evidence") or ""))


@dataclass
class Gap:
    kind: str
    subject: str = ""
    detail: str = ""
    oracle: str = "offline-scan"
    status: str = OPEN
    origin: str = "system"
    priority: int = 100
    feature: str = ""
    evidence: str = ""
    note: str = ""
    opened_ts: float = 0.0
    settled_ts: float = 0.0
    #: The bytes this claim was measured against. A settlement is about a *build*: if the project has
    #: changed underneath it, the claim is not false, it is **unverified against the current object** —
    #: the recalibration debt (AGENTS.md rule 22, after Zenil et al. §3.2: an instrumented loop that
    #: never re-measures drifts into reasoning about a world it stopped touching).
    settled_fp: str = "" 
    children: list[str] = field(default_factory=list)      # gaps this one emitted
    parent: str = ""
    attempts: list[Attempt] = field(default_factory=list)
    id: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            self.id = f"{self.kind}:{fingerprint(self.kind, self.subject, self.oracle)}"
        if not self.oracle:
            self.oracle = "offline-scan"

    @property
    def spec(self) -> str:
        """The oracle catalogue entry this gap answers to (possibly unknown — the broker refuses it)."""
        return ORACLES.get(self.oracle, Oracle(self.oracle)).describe

    @property
    def cost(self) -> str:
        return ORACLES.get(self.oracle, Oracle(self.oracle)).cost

    @property
    def open(self) -> bool:
        return self.status in ACTIVE_STATUSES

    @property
    def tries(self) -> int:
        return len(self.attempts)

    def tried(self, oracle: str = "") -> list[str]:
        want = (oracle or self.oracle).lower()
        return [a.note for a in self.attempts if (a.oracle or "").lower() == want]

    def has_tried(self, oracle: str) -> bool:
        """Has *this exact question by this exact oracle* already been asked? Repeating it is the spin."""
        want = (oracle or "").lower()
        return any((a.oracle or "").lower() == want and a.ok is not None and a.ts for a in self.attempts)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "subject": self.subject,
                "detail": (self.detail or "")[:1500], "oracle": self.oracle,
                "status": self.status, "origin": self.origin, "priority": int(self.priority),
                "feature": self.feature, "evidence": self.evidence, "note": (self.note or "")[:400],
                "opened_ts": self.opened_ts, "settled_ts": self.settled_ts,
                "children": list(self.children), "parent": self.parent,
                "attempts": [a.to_dict() for a in self.attempts[-12:]]}

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> "Gap":
        g = Gap(kind=str(raw.get("kind") or "gap"), subject=str(raw.get("subject") or ""),
                detail=str(raw.get("detail") or ""), oracle=str(raw.get("oracle") or "offline-scan"),
                status=str(raw.get("status") or OPEN), origin=str(raw.get("origin") or "system"),
                priority=int(raw.get("priority") or 100), feature=str(raw.get("feature") or ""),
                evidence=str(raw.get("evidence") or ""), note=str(raw.get("note") or ""),
                opened_ts=float(raw.get("opened_ts") or 0), settled_ts=float(raw.get("settled_ts") or 0),
                children=list(raw.get("children") or []), parent=str(raw.get("parent") or ""),
                id=str(raw.get("id") or ""))
        g.attempts = [Attempt.from_dict(a) for a in (raw.get("attempts") or []) if isinstance(a, dict)]
        return g


@dataclass
class Settlement:
    """The ledger's answer to "may I close this?" — and when it may not, the reason it must say out loud."""

    gap: str = ""
    ok: bool = False
    kind: str = ""                       # settled | refused | already-tried | unknown-oracle | missing-artefact | drift
    reason: str = ""
    emits: list[str] = field(default_factory=list)

    @property
    def closed(self) -> bool:
        return self.ok


class GapLedger:
    """.gamebuilder/gaps.json — the current state, plus an append-only receipts plane.

    State is one JSON document (read whole, written atomically): it has to be readable by
    `gamebuilder gaps` and by a human in ten minutes without replaying a log. The receipts plane
    (`.gamebuilder/gaps.jsonl`) is append-only so nothing can rewrite history: "we did try that" is
    a claim that needs its own evidence, which is the whole reason an unbounded loop is trustworthy.
    """

    FILE = "gaps.json"
    RECEIPTS = "gaps.jsonl"
    MAX_ATTEMPTS_PER_GAP = 6

    def __init__(self, root: Path | str, *, clock: Callable[[], float] = time.time,
                 max_open: int = 400, autosave: bool = True):
        self.root = Path(root)
        self.clock = clock
        self.max_open = int(max_open)
        #: A 24/7 run is killed by a power cut, an OOM and a Ctrl-C, and the queue is the run's
        #: memory of what it decided to do next. Mutations therefore persist themselves: `open()`
        #: and `settle()` that only mutate the in-memory dict lose the night's plan on the first
        #: crash, while the append-only receipts (which do persist) would then describe gaps the
        #: state file never had.
        self.autosave = bool(autosave)
        self.gaps: dict[str, Gap] = {}
        self.torn = 0

    # ------------------------------------------------------------------- io
    @property
    def path(self) -> Path:
        return self.root / self.FILE

    def load(self) -> bool:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            if self.path.is_file():
                self.torn += 1
                log.warning("gaps ledger unreadable; keeping the bytes as %s.corrupt", self.path.name)
                try:
                    self.path.replace(self.path.with_suffix(self.path.suffix + ".corrupt"))
                except OSError:
                    pass
            return False
        for raw_gap in raw.get("gaps") or []:
            if not isinstance(raw_gap, dict):
                # A line the writer never wrote is news: counted, not quietly dropped, so a queue
                # that is losing rows tells you instead of looking shorter than it should be.
                self.torn += 1
                continue
            try:
                g = Gap.from_dict(raw_gap)
            except Exception:                           # noqa: BLE001 - one bad line is not the ledger
                self.torn += 1
                continue
            self.gaps[g.id] = g
        return True

    def save(self) -> Path:
        """Atomic, and never fatal. An instrument that cannot be written is a debug line."""
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            order = sorted(self.gaps.values(), key=lambda g: (not g.open, g.priority, g.opened_ts))
            payload = {"updated": self.clock(), "gaps": [g.to_dict() for g in order[:2000]]}
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as exc:                              # noqa: BLE001 - the queue never stops the run
            log.debug("gap ledger unwritable: %s", exc)
        return self.path

    def _mutated(self) -> None:
        if self.autosave:
            self.save()

    def receipt(self, gap_id: str, attempt: Attempt) -> None:
        """Append-only. The state file may be rewritten; what was tried is never editable."""
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with open(self.root / self.RECEIPTS, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"gap": gap_id, **attempt.to_dict()}) + "\n")
        except OSError as exc:                              # noqa: BLE001 - receipts never stop a run
            log.debug("gap receipt failed: %s", exc)

    def receipts(self, limit: int = 50) -> list[dict[str, Any]]:
        p = self.root / self.RECEIPTS
        out: list[dict[str, Any]] = []
        try:
            with open(p, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        self.torn += 1                      # a torn line is reported, never skipped silently
        except OSError:
            return []
        return out[-limit:] if limit else out

    # ------------------------------------------------------------------ open
    def open(self, kind: str, subject: str, *, detail: str = "", oracle: str = "offline-scan",
             origin: str = "system", priority: int = 100, feature: str = "",
             parent: str = "") -> Gap:
        """Open a gap, or return the identical open one.

        Dedupe is by (kind, subject, oracle): the same question answered by a different oracle is a
        *different* gap, which is exactly what escalation means — asking again the same way is the
        thing this ledger exists to refuse.
        """
        g = Gap(kind=kind, subject=subject, detail=detail, oracle=oracle, origin=origin,
                priority=priority, feature=feature, parent=parent, opened_ts=self.clock())
        existing = self.gaps.get(g.id)
        if existing is not None:
            if detail and len(detail) > len(existing.detail):
                existing.detail = detail
            if priority and priority < existing.priority:
                existing.priority = int(priority)
            if not existing.open and existing.status == SETTLED:
                # A settled question that comes back is a *regression*, and that is news: it reopens
                # with its history intact so the run can see it has been here before.
                existing.status, existing.settled_ts, existing.evidence = OPEN, 0.0, ""
                existing.note = "reopened: the fact that closed it no longer holds"
            self._mutated()
            return existing
        if len([x for x in self.gaps.values() if x.open]) >= self.max_open:
            log.warning("gap ledger at its ceiling (%d); oldest open gaps are being reused", self.max_open)
        self.gaps[g.id] = g
        if parent and parent in self.gaps and g.id not in self.gaps[parent].children:
            self.gaps[parent].children.append(g.id)
        self._mutated()
        return g

    # --------------------------------------------------------------- settle
    def settle(self, gap_id: str, *, evidence: str = "", note: str = "",
               by_oracle: str = "", subject_fp: str = "",
               verify: Callable[[str], str] | None = None) -> Settlement:
        """Close a gap — if the artefact rule for the oracle that *ran* is satisfied.

        `verify(path)` returns "" for "this file is still what the pass said" or the reason it is
        not (missing, hashed to something else). Injected because the authority for that answer is
        `core/evidence.py`, not this file; a gap settled without a verifier is a gap closed on the
        model's word, which is the hole AGENTS.md rule 5 refuses.

        `by_oracle` is the oracle the scheduler actually executed. It must be the gap's declared
        prover: the escalation ladder lets a stuck feature be *approached* by cheaper oracles (an
        offline scan looking at a gap whose prover is the engine), and without this check the run
        would let the cheap one sign the certificate. A free file read may refute "the verify pass is
        green" and may emit new work; it may not settle it. (AGENTS.md, precheck: "it never makes a
        feature pass".)
        """
        g = self.gaps.get(gap_id)
        if g is None:
            return Settlement(gap_id, False, "unknown-gap", "no such gap on the ledger")
        if not g.open:
            return Settlement(gap_id, True, "settled", g.note or "already settled", [])
        if by_oracle and by_oracle != g.oracle:
            g.note = (f"{by_oracle} cannot close this: only {g.oracle} can prove {g.kind!r} "
                      f"({g.subject[:60]!r}); it reported, and the report is kept")
            self._mutated()
            return Settlement(gap_id, False, "wrong-oracle", g.note)
        orc = ORACLES.get(g.oracle)
        if orc is None:
            g.status, g.note = BLOCKED, f"unknown oracle {g.oracle!r}: nobody can close this"
            self._mutated()
            return Settlement(gap_id, False, "unknown-oracle", g.note)
        if orc.artefact:
            if not (evidence or "").strip():
                g.note = f"{g.oracle} needs an artefact under {orc.artefact}, got a sentence"
                self._mutated()
                return Settlement(gap_id, False, "missing-artefact", g.note)
            # The verifier is the authority when one is wired (`core/evidence.py` re-hashes the
            # bytes), but its absence may not be a door: a caller that forgets to inject one would
            # otherwise close "the frame is not blank" on the sentence "the frame is not blank".
            bad = (verify(evidence) if verify is not None else self._artefact_missing(orc, evidence)) or ""
            if bad:
                kind = "drift" if verify is not None else "missing-artefact"
                g.note = (f"artefact drifted: {bad}" if kind == "drift"
                          else f"{g.oracle} names {evidence!r}, which is not on disk: {bad}")
                self._mutated()
                return Settlement(gap_id, False, kind, g.note)
        g.status, g.evidence, g.settled_ts = SETTLED, evidence, self.clock()
        g.settled_fp = (subject_fp or "").strip()
        g.note = note[:400]
        self._mutated()
        return Settlement(gap_id, True, "settled", note, [])

    def _artefact_missing(self, orc: Oracle, evidence: str) -> str:
        """"Does the thing the oracle claims to have captured actually exist?"" " — without a verifier.

        Accepts a real file (non-empty) or a directory that actually holds the capture, resolved
        against the artefacts root, the project root, or the oracle's own artefact directory, so a
        lane may name its evidence the way it names it in its own log. Refuses everything else,
        including a sha, an id and a confident sentence: those are all ways a model closes a gap
        without anyone having looked.
        """
        rel = (evidence or "").strip().replace("\\", "/")
        name = Path(rel).name
        cands = [Path(rel), self.root / rel]
        if orc.artefact:
            cands.append(self.root / orc.artefact.rstrip("/") / name)
        for p in cands:
            try:
                if p.is_file() and p.stat().st_size > 0:
                    return ""
                if p.is_dir() and any(ch.is_file() and ch.stat().st_size > 0
                                      for ch in p.glob("*.json")):
                    return ""
            except OSError:
                continue
        where = orc.artefact or "the artefacts directory"
        return f"no captured file behind it — {orc.name} must write one under {where} first"

    def block(self, gap_id: str, reason: str) -> Settlement:
        g = self.gaps.get(gap_id)
        if g is None:
            return Settlement(gap_id, False, "unknown-gap", "no such gap on the ledger")
        g.status, g.note = BLOCKED, (reason or "blocked")[:400]
        self._mutated()
        return Settlement(gap_id, False, "blocked", g.note)

    def retire(self, gap_id: str, reason: str) -> Settlement:
        """Quarantine, never delete. A retired gap still answers "what did the loop give up on, and why"."""
        g = self.gaps.get(gap_id)
        if g is None:
            return Settlement(gap_id, False, "unknown-gap", "no such gap on the ledger")
        g.status, g.note = RETIRED, (reason or "retired")[:400]
        g.settled_ts = self.clock()
        self._mutated()
        return Settlement(gap_id, True, "retired", g.note)

    def refuse_repeat(self, g: Gap, oracle: str) -> str:
        """The no-spin answer: "" when this is a new question, the receipt-backed reason when it is not."""
        if not g.has_tried(oracle):
            return ""
        last = [a for a in g.attempts if (a.oracle or "").lower() == oracle.lower()]
        prior = last[-1].note if last else "asked before"
        return (f"{oracle} already ran against {g.id} ({prior[:120]}) — repeating it costs the same "
                f"and learns nothing; escalate the oracle instead")

    def record(self, gap_id: str, attempt: Attempt) -> Attempt:
        g = self.gaps.get(gap_id)
        attempt.ts = attempt.ts or self.clock()
        if g is not None:
            g.attempts.append(attempt)
            if len(g.attempts) > self.MAX_ATTEMPTS_PER_GAP:
                # Keep the first and the last: "we have been here before" and "this is where we are".
                g.attempts = [g.attempts[0]] + g.attempts[-(self.MAX_ATTEMPTS_PER_GAP - 1):]
        self.receipt(gap_id, attempt)
        self._mutated()
        return attempt

    # ---------------------------------------------------------------- queries
    def open_gaps(self, limit: int = 0) -> list[Gap]:
        """The queue in the order the broker will take it. `limit` is for the screen, not for logic."""
        rows = sorted([g for g in self.gaps.values() if g.status == OPEN],
                      key=lambda g: (COST_RANK.get(g.cost, 9), g.priority, g.opened_ts))
        return rows[:limit] if limit else rows

    def blocked(self, limit: int = 0) -> list[Gap]:
        rows = [g for g in self.gaps.values() if g.status == BLOCKED]
        return rows[:limit] if limit else rows

    def recalibrate(self, current_fp: str, *, limit: int = 8) -> tuple[list[str], list[str]]:
        """Re-open settled claims whose bytes have moved. Returns `(reopened, notes)`.

        The paper's embodiment argument, applied to a claim queue: an agent that measures once and
        then reasons forever "operates within a self-referential data loop, potentially leading to
        epistemic drift", and what prevents the collapse is "controlled perturbation, measurement,
        and **recalibration**". So a settlement carries the fingerprint of the thing it was earned
        against, and when that fingerprint moves the question goes back in the queue — it is not
        assumed false, and it is not assumed true either.

        Two honesty rules keep this from becoming a churn machine:

        * a gap settled **without** a recorded fingerprint is untouched: absence of a measurement is
          unknown, never drift (a human decision or a vendor receipt is not a byte-dependent claim);
        * at most `limit` re-opens per call, oldest-first, and the note says how many are still owing
          — a queue that re-opens 400 claims because one file changed would starve the run of work.
        """
        cur = (current_fp or "").strip()
        if not cur:
            return [], ["no current fingerprint: nothing to recalibrate against"]
        stale = [g for g in self.gaps.values()
                 if g.status == SETTLED and (g.settled_fp or "").strip()
                 and g.settled_fp.strip() != cur]
        stale.sort(key=lambda g: g.settled_ts)
        reopened: list[str] = []
        notes: list[str] = []
        for g in stale[:max(0, int(limit))]:
            g.status = OPEN
            g.note = (f"recalibration: settled against {(g.settled_fp or '?')[:12]}, the project is "
                      f"now {cur[:12]} — the claim must be measured again, not remembered")
            g.settled_fp = ""
            reopened.append(g.id)
        if stale and len(stale) > len(reopened):
            notes.append(f"{len(stale) - len(reopened)} further claim(s) are still stale and will be "
                         f"re-opened on a later pass (bounded at {limit} per recalibration)")
        if reopened:
            self._mutated()                                        # a re-open the disk never sees is a rumour
        if reopened:
            self._mutated()
        return reopened, notes

    def settled(self, limit: int = 50) -> list[Gap]:
        done = [g for g in self.gaps.values() if g.status == SETTLED]
        return sorted(done, key=lambda g: -g.settled_ts)[:limit]

    def by_feature(self, feature: str) -> list[Gap]:
        return [g for g in self.gaps.values() if g.feature == feature]

    def stats(self) -> dict[str, Any]:
        by_cost: dict[str, int] = {}
        for g in self.open_gaps():
            by_cost[g.cost] = by_cost.get(g.cost, 0) + 1
        return {"total": len(self.gaps), "open": sum(1 for g in self.gaps.values() if g.status == OPEN),
                "blocked": sum(1 for g in self.gaps.values() if g.status == BLOCKED),
                "settled": sum(1 for g in self.gaps.values() if g.status == SETTLED),
                "retired": sum(1 for g in self.gaps.values() if g.status == RETIRED),
                "open_by_cost": by_cost, "torn": self.torn}

    def render(self, limit: int = 12) -> list[str]:
        """What `gamebuilder gaps` prints: the queue in the order the broker will take it."""
        out = []
        for g in self.open_gaps()[:limit]:
            tries = f" · tried {g.tries}" if g.tries else ""
            out.append(f"[{g.cost:<7}] {g.kind:<22} {g.oracle:<18} {g.subject[:44]:<44}"
                       f"{('← ' + g.note[:60]) if g.note else ''}{tries}")
        return out
