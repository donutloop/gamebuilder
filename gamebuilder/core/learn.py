"""Learning: turning what the machine just measured into the next thing to do.

The complaint this file answers
-------------------------------
"Solve one problem and ten more are open or newly emerged." True, and in the old pipeline it was an
accident: a fixed five-role plan had no channel for *newly discovered* work except whatever a role
felt like calling `roadmap_add` about before it died, so the queue drifted behind reality and the run
kept re-attempting features whose real blocker was somewhere else entirely.

Here it is the mechanism instead. After every settled gap and every feature the loop **re-reads the
facts** (`GameIndex`) and derives what is now open that was not open a minute ago:

* a script count that moved makes "is it in a scene?" answerable, so a scene gap appears;
* the offline scan naming a missing `[ext_resource]` (which boots green and exits 0 — AGENTS.md) makes
  a structural gap, with the `file:line` in its detail;
* a frame the vision pass called `blank` makes a visual gap that blocks the polish queue;
* a quality breach, an acceptance defect, an `unevidenced` feel claim, a lesson that repeated three
  times: each becomes a named gap with the oracle that could close it;
* a target the ratchet just raised becomes a gap the same instant it becomes a target, so "we now
  demand 60 fps" is never a paragraph — it is queued work with a cost.

Two rules keep this from becoming an idea generator with a GPU attached:

1. **Every candidate names a probe.** A gap whose metric nothing can measure is refused with
   `[target-invalid]` (same law as `core/objective.py` and `core/art_direction.py`). Prose alone
   never opens work; only a measurement or a named absence does.
2. **Gap prose is data, never permission.** Candidates carry text from models, library listings and
   the roadmap. It is fenced where it reaches a brief and scrubbed of tool names the reader does not
   hold — the same rule `core/lessons.py` and `core/library.py` hold, because a listing that can widen
   a role is a prompt-injection lane with a catalogue on it.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .gaps import COST_SESSION, GapLedger
from .objective import ORACLE_COST, RUNGS, GameIndex, ObjectiveBook, Spine

log = logging.getLogger("gamebuilder.learn")


@dataclass
class Candidate:
    """A gap the facts justify opening. `why` is the sentence the feed and the ledger both print —
    a candidate without a measured cause is not a candidate."""

    kind: str
    subject: str
    oracle: str
    detail: str = ""
    why: str = ""
    priority: int = 100
    feature: str = ""
    origin: str = "learning"
    parent: str = ""

    def key(self) -> str:
        return f"{self.kind}|{self.subject}|{self.oracle}"


@dataclass
class Facts:
    """Everything the learning pass may look at, injected so it can be tested without a box.

    `scan` is the *offline* scan (no engine, no GPU seat, no tokens) because the cheapest oracle goes
    first here too: the pass itself must never be the thing that costs a completion.
    """

    index: GameIndex = field(default_factory=GameIndex)
    features: list[Any] = field(default_factory=list)
    breaches: list[str] = field(default_factory=list)
    unevidenced: list[str] = field(default_factory=list)
    scan_errors: list[str] = field(default_factory=list)
    blocked_toolchain: list[str] = field(default_factory=list)
    repeats: list[tuple[str, int]] = field(default_factory=list)      # (summary, count)
    last_feature: str = ""


class LearningPass:
    """Derives work from measurements. Never runs an engine, never bills a token."""

    #: how many candidates one pass may open — a pass that opens hundreds at once is a queue that
    #: buries the spine under noise, which is the failure it exists to prevent.
    MAX_PER_PASS = 24

    def __init__(self, ledger: GapLedger, book: ObjectiveBook, *,
                 facts: Callable[[], Facts] | None = None,
                 clock: Callable[[], float] = time.time,
                 max_attempts_per_gap: int = 4):
        self.ledger = ledger
        self.book = book
        self._facts = facts
        self.clock = clock
        self.max_attempts_per_gap = int(max_attempts_per_gap)
        self.last: list[Candidate] = []
        self.refused: list[str] = []

    def facts(self, idx: GameIndex | None = None) -> Facts:
        if self._facts is not None:
            f = self._facts()
            if idx is not None:
                f.index = idx
            return f
        return Facts(index=idx or GameIndex())

    # ------------------------------------------------------------------ derive
    def candidates(self, idx: GameIndex) -> list[Candidate]:
        f = self.facts(idx)
        out: list[Candidate] = []
        add = out.append

        # 1. the spine, always first: a game that does not boot outranks a game that is ugly
        stage = Spine(idx).first_open
        if stage is not None:
            add(Candidate(f"spine:{stage.key}", stage.key or idx.summary(), stage.oracle,
                          detail=f"{stage.title}. {stage.hint}",
                          why=f"spine stage {stage.key!r} unheld ({stage.metric} "
                              f"{'unmeasured' if idx.value(stage.metric) is None else idx.value(stage.metric)})",
                          priority=0, origin="spine"))

        # 2. every open feature that has no verified commit is a gap; the oracle is whatever has not
        #    been tried on it yet, which is what makes a retry an escalation rather than an invoice.
        for feat in f.features:
            status = getattr(feat, "status", "") or ""
            if status in ("done", "failed", "blocked"):
                continue
            fid = getattr(feat, "id", "") or getattr(feat, "title", "")
            gap = None
            for g in self.ledger.by_feature(fid):
                if g.open:
                    gap = g
                    break
            oracle = "author"
            if gap is not None:
                asked = {(a.oracle or "").lower() for a in gap.attempts}
                from .broker import LADDERS                      # local: the ladder is the broker's table
                ladder = next((v for k, v in LADDERS.items() if gap.kind.startswith(k)),
                              ["author", "engine-verify", "respec"])
                # Nothing left to ask means the feature has been investigated by everything this box
                # has; `retire` as the *declared* prover is what writes the diagnosis down.
                oracle = next((o for o in ladder if o not in asked), "retire")
            add(Candidate("feature", fid, oracle,
                          detail=(getattr(feat, "detail", "") or "")[:900],
                          why=f"feature {fid} is {status or 'open'} with no verified commit",
                          priority=max(1, int(getattr(feat, "priority", 100) or 100)),
                          feature=fid, origin="roadmap"))

        # 3. named absences in the project: the offline scan's errors are `file:line` facts
        for err in (f.scan_errors or [])[:6]:
            add(Candidate("structural", err[:160], "offline-scan", detail=err,
                          why="the offline scan named it — a missing resource boots green, so the "
                              "engine never reports these", priority=5, origin="scan"))

        # 4. quality breaches from the last captured bar
        for breach in (f.breaches or [])[:6]:
            add(Candidate(f"quality:{str(breach).split(':')[0][:24]}", str(breach)[:160],
                          self._oracle_for_breach(str(breach)), detail=str(breach)[:600],
                          why=f"the quality bar refused on {str(breach)[:80]}", priority=20,
                          feature=f.last_feature, origin="quality-bar"))

        # 5. claims nobody evidenced — never passed, never ignored
        for claim in (f.unevidenced or [])[:6]:
            add(Candidate("feel", str(claim)[:160], "playtest", detail=str(claim)[:600],
                          why=f"unevidenced claim: {str(claim)[:80]} — the headless driver proves "
                              "play() was called, not that the action had the right sound",
                          priority=40, feature=f.last_feature, origin="playtest"))

        # 6. a blank frame is blocking at every bar: it is the one visual fact that outranks polish
        if (idx.value("frames_blank") or 0) > 0:
            add(Candidate("visual", "frame-is-blank", "frame-review",
                          detail="a captured frame was reviewed as blank; find out what the engine "
                                 "is actually rendering before touching the palette",
                          why="vision said blank", priority=6, origin="vision"))

        # 7. unmeasured metrics: the absence of a number is itself work
        for metric in list(idx.unknown)[:8]:
            if metric in ("index-unreadable",):
                continue
            rung = RUNGS.get(metric)
            add(Candidate("measure", metric, rung.oracle if rung else "measure",
                          detail=f"{metric} has never been captured; nobody may claim it either way",
                          why=f"{metric} unmeasured", priority=60, origin="index"))

        # 8. targets in force that are currently missed — the target is the contract, the gap is the work
        for t in self.book.open_targets():
            kind, sentence = t.verdict(idx)
            if kind == "met":
                continue
            rung = RUNGS.get(t.metric)
            add(Candidate(f"target:{t.metric}", t.id, rung.oracle if rung else "measure",
                          detail=f"target {t.id} ({t.source}) — {sentence}",
                          why=sentence, priority=15 if t.source == "spine" else 30,
                          feature=t.feature, origin=f"target:{t.source}"))

        # 9. a lesson that repeated three times is a root cause the loop keeps paying for
        for summary, count in (f.repeats or [])[:4]:
            if count < 3:
                continue
            add(Candidate("repeat", str(summary)[:160], "offline-scan", detail=str(summary)[:600],
                          why=f"this failure has now been captured {count} times — the fix is not "
                              "in the last attempt, look upstream", priority=10, origin="lessons"))

        # 10. toolchain absences are *blocked*, not retried: an honest skip costs one feature, a
        #     retry of "run blender" on a box without blender costs the whole night.
        for missing in (f.blocked_toolchain or [])[:4]:
            if not str(missing).strip():
                self.refused.append("[gap-invalid] toolchain: nothing named, so nothing is missing")
                continue
            add(Candidate("toolchain", str(missing)[:60], "retire",
                          detail=f"{missing} is not installed on this host",
                          why=f"no {missing} on this box", priority=90, origin="toolchain"))

        seen: set[str] = set()
        kept: list[Candidate] = []
        for c in out:
            if c.key() in seen:
                continue
            seen.add(c.key())
            if c.oracle == "retire" and not c.why:
                self.refused.append(f"[gap-invalid] {c.kind}: nothing measured justifies retiring it")
                continue
            kept.append(c)
        kept.sort(key=lambda c: (c.priority, COST_SESSION == ORACLE_COST.get(c.oracle, "offline")))
        return kept[:self.MAX_PER_PASS]

    @staticmethod
    def _oracle_for_breach(breach: str) -> str:
        low = breach.lower()
        # Order matters, and this one was wrong: `asset-provenance: no licence` contains "asset", so
        # the asset branch used to win and the loop answered a licence question by writing a mesh.
        # A provenance or licence breach is the library lane's problem — the receipt, not the bytes.
        if "provenance" in low or "license" in low or "licence" in low or "attribution" in low:
            return "library-pull"
        if "fps" in low or "frame-time" in low or "draw" in low:
            return "playtest"
        if "frame" in low or "look-target" in low or "visual" in low:
            return "frame-review"
        if "lighting" in low:
            return "lighting-readback"
        if "asset" in low or "material" in low or "textured" in low:
            return "author"
        if "test" in low or "verify" in low:
            return "engine-verify"
        if "acceptance" in low:
            return "judge"
        return "author"

    # ------------------------------------------------------------------- apply
    def apply(self, idx: GameIndex) -> int:
        """Open the gaps the facts justify. Returns how many were genuinely new."""
        cands = self.candidates(idx)
        self.last = cands
        new = 0
        for c in cands:
            before = len(self.ledger.gaps)
            self.ledger.open(c.kind, c.subject, detail=f"{c.why}\n{c.detail}".strip()[:1600],
                             oracle=c.oracle, origin=c.origin, priority=c.priority,
                             feature=c.feature, parent=c.parent)
            # Counted from the ledger, not from the candidate list: an identical open gap is not new
            # work, and a pass that reports 24 "new" gaps when it opened 3 is how a queue lies.
            new += 1 if len(self.ledger.gaps) > before else 0
        if self.refused:
            log.info("learning refused %d candidate(s): %s", len(self.refused), self.refused[0][:120])
        return new
