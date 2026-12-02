"""Counterexamples: what an instrument actually falsified, kept as a work item.

Why a file and not a paragraph
------------------------------
The closed-loop literature's fix for "the model generated the claim and also graded it" is not a
better paragraph prompt; it is to make the *falsification* a first-class object with an identity.
Before this module, a broken rule travelled as prose inside a tool result: the fixer got a
description, the loop got no memory of having been told, and the same bug could be re-discovered by
three sessions in one night (the 26-hour `snake` run did exactly that with a failing test).

Three rules make the ledger worth its bytes:

* **A counterexample has a fingerprint** over the rule + the evidence + the repro, so "the same bug
  again" is a fact about bytes rather than a judgement about wording — which is what lets the loop
  refuse to buy a second repair pass against an unchanged set.
* **Settling requires a measurement.** A counterexample closes when a *later captured run* stops
  falsifying that rule — never because a model said it had fixed it.
* **Absence is unknown, not clean.** An empty ledger after a feature that never ran the spec lane is
  `unmeasured`, not `green`; the quality bar treats those two differently.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .gaps import fingerprint

PATH = ".gamebuilder/counterexamples.jsonl"
MAX_RECORDS = 400


@dataclass
class Counterexample:
    """One falsified rule, with the input sequence that broke it."""

    id: str
    rule: str
    kind: str
    text: str
    evidence: str
    hint: str = ""
    scene: str = ""
    seed: int = 0
    sequence: list = field(default_factory=list)
    shrunk_by: str = ""
    feature: str = ""
    role: str = ""
    artefact: str = ""
    status: str = "open"                 # open | settled
    count: int = 1
    first_ts: float = 0.0
    last_ts: float = 0.0
    settled_by: str = ""

    @staticmethod
    def fingerprint(rule: str, kind: str, evidence: str,
                    sequence: list | None = None) -> str:
        """Identity over what was claimed and what broke — not over who reported it or when.

        The repro is deliberately *not* in the fingerprint: shrinking changes it, and a bug that got
        smaller is the same bug. Wording changes in `evidence` do move it, which is right — a
        different failing sample is a different finding.
        """
        blob = json.dumps({"rule": rule, "kind": kind, "evidence": evidence},
                          sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()[:12]

    def brief(self) -> str:
        """One line for a brief or a feed. The repro is the point of the whole object."""
        replay = " → ".join(f"{s.get('action')}@{s.get('frame')}" for s in self.sequence[:8])
        return (f"{self.rule} [{self.kind}] {self.evidence}"
                + (f" | repro(seed {self.seed}, {self.shrunk_by or 'as played'}): {replay}"
                   if replay else ""))

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


#: How long an instrument stays untrusted after it contradicted itself, and how much good behaviour
#: lifts it. Both are bounds, because a quarantine with no exit is an unbounded gate: it would bench
#: the only engine on the box over one bad hour and read, to whoever is watching, as a hung factory.
QUARANTINE_MAX_S = 6 * 3600.0
QUARANTINE_HEALSEC = 3


class CounterexampleStore:
    """`.gamebuilder/counterexamples.jsonl` — append-only, deduped by fingerprint, bounded.

    The shape is the lessons store's: aggregate repeats instead of appending a second copy, keep a
    torn file as `.corrupt` and restart, and never let a broken ledger wedge a run (it is
    instrumentation; a store that raises costs a feature nothing).
    """

    def __init__(self, workspace: Path | str, *, clock=None) -> None:
        self.root = Path(workspace).expanduser()
        self.path = self.root / PATH
        self._clock = clock or time.time

    # ------------------------------------------------------------------ storage
    def _read(self) -> tuple[list[dict[str, Any]], list[str]]:
        if not self.path.is_file():
            return [], []
        out: list[dict[str, Any]] = []
        notes: list[str] = []
        dropped = 0
        for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:                                        # noqa: BLE001 - torn line
                dropped += 1
                continue
            if isinstance(rec, dict):
                out.append(rec)
        if dropped:
            notes.append(f"{dropped} torn line(s) were dropped while reading the counterexample "
                         f"ledger — the file is kept as-is; re-run the spec lane to refresh it")
        return out, notes

    def _rewrite(self, records: list[dict[str, Any]], notes: list[str]) -> None:
        keep = records[-MAX_RECORDS:]
        if len(records) > MAX_RECORDS:
            notes.append(f"counterexample ledger trimmed to the newest {MAX_RECORDS} entries "
                         f"({len(records) - MAX_RECORDS} oldest forgotten)")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for rec in keep:
                fh.write(json.dumps(rec, sort_keys=True, default=str) + "\n")
        tmp.replace(self.path)                                       # atomic: no half-written ledger

    def quarantine(self, why: str) -> None:
        """A torn ledger is kept, not overwritten — its last good lines are somebody's evidence."""
        if self.path.is_file():
            try:
                bad = self.path.with_suffix(self.path.suffix + ".corrupt")
                os.replace(self.path, bad)
            except OSError:
                return
        self.notes = list(getattr(self, "notes", [])) + [f"counterexample ledger quarantined: {why}"]

    # ------------------------------------------------------------------- record
    def record(self, verdicts: list[dict[str, Any]], *, scene: str = "", seed: int = 0,
               feature: str = "", role: str = "", artefact: str = "") -> list[Counterexample]:
        """Fold one spec run's falsifications into the ledger (repeats bump `count`)."""
        now = time.time()
        existing, notes = self._read()
        by_fp = {str(r.get("fp")): r for r in existing
                 if r.get("ev") == "ce" and r.get("fp")}
        made: list[Counterexample] = []
        for v in verdicts or []:
            if str(v.get("state")) != "fail":
                continue
            ce_id = Counterexample.fingerprint(str(v.get("id")), str(v.get("kind")),
                                               str(v.get("evidence")), v.get("counterexample"))
            cx = Counterexample(
                id=ce_id, rule=str(v.get("id") or "?"), kind=str(v.get("kind") or "?"),
                text=str(v.get("text") or ""), evidence=str(v.get("evidence") or ""),
                hint=str(v.get("hint") or ""), scene=scene, seed=int(seed or 0),
                sequence=list((v.get("counterexample") or {}).get("sequence") or []),
                shrunk_by=str((v.get("counterexample") or {}).get("shrunk_by") or ""),
                feature=feature, role=role, artefact=artefact,
                first_ts=now, last_ts=now)
            made.append(cx)
            hit = by_fp.get(ce_id)
            if hit is not None:
                # A repeat is one record with a bigger count: appending a second copy of the same
                # falsification is how a ledger turns into the wallpaper this project already
                # learned to refuse.
                hit["count"] = int(hit.get("count", 1)) + 1
                hit["last_ts"] = now
                hit["status"] = "open"                              # it broke again; it is not settled
                hit["sequence"] = cx.sequence or hit.get("sequence") or []
                hit["shrunk_by"] = cx.shrunk_by or str(hit.get("shrunk_by") or "")
                hit["feature"] = feature or str(hit.get("feature") or "")
                hit["artefact"] = artefact or str(hit.get("artefact") or "")
            else:
                d = cx.as_dict()
                d["fp"] = ce_id
                d["ev"] = "ce"
                by_fp[ce_id] = d
        # A rule that was open, was measured again, and did not come back: settled by the capture.
        # "Someone said they fixed it" closes nothing — that is the fail-open this ledger exists to
        # keep out.
        broken = {m.id for m in made}
        measured = {str(v.get("id")) for v in (verdicts or [])
                    if str(v.get("state")) in ("pass", "fail")}
        for fp, rec in by_fp.items():
            if rec.get("status") == "open" and str(rec.get("rule")) in measured and fp not in broken:
                rec["status"] = "settled"
                rec["settled_by"] = artefact or "a later captured spec run"
                rec["last_ts"] = now
        self._rewrite(list(by_fp.values())
                      + [r for r in existing if r.get("ev") != "ce"], notes)
        self.notes = notes
        return made

    # -------------------------------------------------------------------- query
    def open(self, feature: str = "") -> list[Counterexample]:
        records, _notes = self._read()
        return [_from_record(rec) for rec in records
                if rec.get("ev") == "ce" and rec.get("status") == "open"
                and (not feature or str(rec.get("feature") or "") == feature)]

    def sightings(self) -> dict[str, dict[str, Any]]:
        """Every rule the ledger has ever seen, with the fields a *later* reader needs.

        `open()` answers "what is still broken"; the allocator needs the other question — did a rerun I
        paid for close this one, or was it closed before I paid? That is only answerable with `status`,
        `settled_by` and `last_ts` together, and a reader should not have to reach into `_read()` for the
        honesty-critical ledger. Newest record per rule wins (the fingerprint dedupes repeats already).
        """
        records, _notes = self._read()
        out: dict[str, dict[str, Any]] = {}
        for rec in records:
            if rec.get("ev") != "ce":
                continue
            rule = str(rec.get("rule") or "")
            if not rule:
                continue
            out[rule] = {"status": str(rec.get("status") or "open"),
                         "settled_by": str(rec.get("settled_by") or ""),
                         "last_ts": float(rec.get("last_ts") or 0.0),
                         "count": int(rec.get("count") or 1)}
        return out

    def unmeasured(self, verdicts: list[dict[str, Any]] | None) -> list[str]:
        """Rule ids the last capture could not evidence. Absence of a measurement, said out loud."""
        return [str(v.get("id")) for v in (verdicts or []) if str(v.get("state")) == "unevidenced"]

    # --------------------------------------------------- reproducibility & consistency
    def note_observations(self, verdicts: list[dict[str, Any]], *, protocol: str = "",
                          project: str = "", seed: int = 0, scene: str = "",
                          oracle: str = "engine", feature: str = "") -> list[dict[str, Any]]:
        """Record what this experiment said, and **compare it with the last time it said anything**.

        The closed-loop paper's background-knowledge box sorts results into positive, negative,
        *inconsistent* and *irreproducible*. The last two are different from a failing rule: when the
        same protocol, the same project bytes and the same seed produce a different verdict, the
        thing that broke is the **instrument**, not the game. Treating that as a game bug is the worst
        kind of waste — the loop will faithfully staff a fix for a bug that does not exist, and the
        author will change code to satisfy a flaky gauge.

        So a disagreement on identical inputs records a `fault`, quarantines the oracle for the rest
        of the run, and leaves the counterexample open (an untrustworthy judge settles nothing).
        """
        now = self._clock()
        existing, notes = self._read()
        made: list[dict[str, Any]] = []
        key_of = lambda rule: fingerprint("obs", rule, protocol, project, int(seed), scene)  # noqa: E731
        by_key = {str(r.get("key")): r for r in existing if r.get("ev") == "obs"}
        for v in verdicts or []:
            rule = str(v.get("id") or "?")
            state = str(v.get("state") or "")
            if state not in ("pass", "fail"):
                continue                                      # unevidenced is absence, not an observation
            key = key_of(rule)
            prior = by_key.get(key)
            rec = {"ev": "obs", "key": key, "rule": rule, "state": state, "oracle": oracle,
                   "protocol": protocol, "project": project, "seed": int(seed), "scene": scene,
                   "feature": feature, "ts": round(now, 2)}
            if prior is not None and str(prior.get("state")) != state:
                # Same question, same bytes, same seed, different answer: the box contradicted itself.
                rec["fault"] = "irreproducible"
                rec["contradicts"] = {"state": prior.get("state"), "ts": prior.get("ts")}
                existing.append({"ev": "fault", "rule": rule, "oracle": oracle, "key": key,
                                 "protocol": protocol, "project": project, "seed": int(seed),
                                 "why": (f"{oracle} answered `{prior.get('state')}` and then `{state}` for the "
                                         f"same rule under the same protocol/project/seed "
                                         f"({protocol[:12]} / {project[:12]} / {seed})"),
                                 "ts": round(now, 2)})
                self._mark_fault(existing, rule, "irreproducible")
                self._quarantine(existing, oracle, now,
                                 why=(f"it contradicted itself on `{rule}` with identical inputs"))
                notes.append(f"{oracle} is irreproducible on `{rule}` — its verdicts are quarantined "
                             f"for this run; re-check the harness before staffing a fix for the game")
            by_key[key] = rec
            existing = [r for r in existing if r.get("key") != key or r.get("ev") != "obs"] + [rec]
            made.append(rec)
        self._rewrite(existing, notes)
        self.notes = notes
        return made

    def _mark_fault(self, records: list[dict[str, Any]], rule: str, fault: str) -> None:
        for rec in records:
            if rec.get("ev") == "ce" and str(rec.get("rule")) == rule:
                rec["fault"] = fault
                rec["fault_ts"] = round(self._clock(), 2)

    def _quarantine(self, records: list[dict[str, Any]], oracle: str, now: float, *, why: str) -> None:
        records[:] = [r for r in records if not (r.get("ev") == "quarantine"
                                                 and str(r.get("oracle")) == oracle)]
        records.append({"ev": "quarantine", "oracle": oracle, "why": why, "ts": round(now, 2)})

    def quarantined(self) -> dict[str, str]:
        """Which oracles the loop has stopped believing, and why. The broker honours this.

        **The quarantine expires.** An unbounded gate is the failure this box already refuses twice
        (`safety/gpu.py`'s wait must be bounded, `stuck_*_caps` bound every rung), and a fault is a
        measurement rather than a verdict on an instrument's soul: a GB10 that once gave two answers
        under memory pressure must not be benched for the week. Two exits, both facts in the ledger:

        * `QUARANTINE_MAX_S` after the fault, the oracle is askable again — the gap it was refused is
          still open, so the re-probe asks the same claim rather than doing a favour; and
        * `QUARANTINE_HEALSEC` later observations of the *same rule* agreeing with one another, which
          is the evidence that the flakiness was weather.

        Lifting is visible: the fault stays in `faults()` for a person to read, and the reason string
        is what sends them to look at the gauge. A quarantine can never settle anything — it only
        withholds permission to settle.
        """
        existing, _ = self._read()
        now = self._clock()
        behaved: dict[str, int] = {}
        for rec in existing:
            if rec.get("ev") == "obs" and str(rec.get("state")) in ("pass", "fail"):
                rule = str(rec.get("rule"))
                behaved[rule] = behaved.get(rule, 0) + 1
        faulted: dict[str, dict[str, Any]] = {}
        for rec in existing:
            if rec.get("ev") == "fault":
                faulted.setdefault(str(rec.get("oracle")), rec)     # first contradiction is the one
        out: dict[str, str] = {}
        for rec in existing:
            if rec.get("ev") != "quarantine":
                continue
            oracle = str(rec.get("oracle"))
            why = str(rec.get("why") or "quarantined")
            fault = faulted.get(oracle) or rec
            try:
                ts = float(fault.get("ts") or rec.get("ts") or 0.0)
            except (TypeError, ValueError):
                ts = 0.0
            if now - ts > QUARANTINE_MAX_S:
                continue                               # expired: the box gets another look
            rule = str(fault.get("rule") or "")
            if rule and behaved.get(rule, 0) >= QUARANTINE_HEALSEC:
                continue                               # it has behaved since
            out[oracle] = why
        return out

    def clear_quarantine(self, oracle: str) -> None:
        existing, notes = self._read()
        existing[:] = [r for r in existing
                       if not (r.get("ev") == "quarantine" and str(r.get("oracle")) == oracle)]
        self._rewrite(existing, notes)
        self.notes = notes

    def faults(self) -> list[dict[str, Any]]:
        """The instrument-fault register, newest last. An operator reads this, not the model."""
        existing, _ = self._read()
        return [r for r in existing if r.get("ev") == "fault"]

    def note_inconsistency(self, *, proposition: str, a_oracle: str, b_oracle: str,
                           a_says: str, b_says: str) -> dict[str, Any]:
        """Two oracles disagreed about one proposition. Neither wins by being asked first.

        This is the offline scanner's `0 structural errors` against an engine that refuses to boot:
        the loop's existing reflex is to trust the cheaper instrument or the louder one, and the
        paper's taxonomy says the honest state is **inconsistent** — a fact about the loop, worth an
        operator's attention, and a reason not to conclude anything from either side tonight.
        """
        existing, notes = self._read()
        rec = {"ev": "inconsistent", "proposition": proposition, "a": a_oracle, "b": b_oracle,
               "a_says": a_says, "b_says": b_says, "ts": round(self._clock(), 2)}
        existing.append(rec)
        self._rewrite(existing, notes)
        self.notes = notes
        notes.append(f"{a_oracle} and {b_oracle} disagree about {proposition} "
                     f"({a_says} vs {b_says}) — neither is credited until something reconciles them")
        return rec

    def inconsistencies(self) -> list[dict[str, Any]]:
        existing, _ = self._read()
        return [r for r in existing if r.get("ev") == "inconsistent"]


    def set_fingerprint(self, feature: str = "") -> str:
        """The identity of *this set* of open counterexamples — the thing a repair pass is bought
        against. Same set, same fingerprint, and a second pass on it is a repeat purchase."""
        ids = sorted(f"{c.rule}|{c.id}" for c in self.open(feature))
        if not ids:
            return ""
        return hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest()[:12]

    # ------------------------------------------------------------------- repair
    def note_repair(self, feature: str, set_fp: str, *, made_change: bool | None = None) -> int:
        """Book a repair pass against this set; return how many times that exact set has been bought."""
        existing, notes = self._read()
        prior = [r for r in existing if r.get("ev") == "repair" and str(r.get("feature")) == feature
                 and str(r.get("set")) == set_fp]
        existing.append({"ev": "repair", "feature": feature, "set": set_fp, "ts": time.time(),
                         "made_change": ("unknown" if made_change is None else
                                         ("yes" if made_change else "no"))})
        self._rewrite(existing, notes)
        self.notes = notes
        return len(prior) + 1

    def repairs_bought(self, feature: str, set_fp: str) -> int:
        existing, _ = self._read()
        return sum(1 for r in existing if r.get("ev") == "repair"
                   and str(r.get("feature")) == feature and str(r.get("set")) == set_fp)

    def brief(self, feature: str = "", limit: int = 6) -> list[str]:
        """The lines a fixer gets. Machine facts only — the repro, not a description of the bug."""
        items = self.open(feature)
        out = [c.brief() for c in items[:limit]]
        rest = len(items) - len(out)
        if rest > 0:
            out.append(f"(+{rest} more open counterexample(s) in "
                       f"{PATH} — not forgotten, just past the limit)")
        return out


def _from_record(rec: dict[str, Any]) -> Counterexample:
    return Counterexample(
        id=str(rec.get("fp") or rec.get("id") or ""), rule=str(rec.get("rule") or ""),
        kind=str(rec.get("kind") or ""), text=str(rec.get("text") or ""),
        evidence=str(rec.get("evidence") or ""), hint=str(rec.get("hint") or ""),
        scene=str(rec.get("scene") or ""), seed=int(rec.get("seed") or 0),
        sequence=list(rec.get("sequence") or []), shrunk_by=str(rec.get("shrunk_by") or ""),
        feature=str(rec.get("feature") or ""), role=str(rec.get("role") or ""),
        artefact=str(rec.get("artefact") or ""), status=str(rec.get("status") or "open"),
        count=int(rec.get("count") or 1), first_ts=float(rec.get("first_ts") or 0.0),
        last_ts=float(rec.get("last_ts") or 0.0), settled_by=str(rec.get("settled_by") or ""))


# --------------------------------------------------------------------- harvesting
def harvest(workspace: Path | str, *, feature: str = "", role: str = "qa") -> dict[str, Any]:
    """Fold the newest captured spec records into the ledger.

    Reading the artefact rather than trusting a transcription is the whole design: the lane that ran
    the pass wrote those bytes, and a counterexample that no engine run produced does not exist.
    """
    root = Path(workspace).expanduser()
    store = CounterexampleStore(root)
    out: dict[str, Any] = {"recorded": 0, "open": 0, "unmeasured": [], "notes": [],
                           "specs": 0, "artefacts": []}
    spec_dir = root / ".gamebuilder" / "spec"
    if not spec_dir.is_dir():
        out["notes"].append("no spec capture on disk (.gamebuilder/spec/) — the game's logic has "
                            "never been falsified, which is unmeasured, not correct")
        out["open"] = len(store.open(feature))
        out["unmeasured"] = ["(no capture)"]
        return out
    for art in sorted(spec_dir.glob("*.json")):
        try:
            blob = json.loads(art.read_text(encoding="utf-8"))
        except Exception as exc:                                   # noqa: BLE001 - torn ≠ absent
            out["notes"].append(f"{art.name} could not be read ({exc}); its falsifications are "
                                f"not credited")
            continue
        verdicts = list(blob.get("verdicts") or [])
        if not verdicts:
            out["notes"].append(f"{art.name} holds no verdicts — an empty spec record proves nothing")
            continue
        out["specs"] += 1
        out["artefacts"].append(str(art))
        made = store.record(verdicts, scene=str(blob.get("scene") or ""),
                            seed=int(blob.get("seed") or 0), feature=feature, role=role,
                            artefact=str(art.relative_to(root)))
        out["recorded"] += len(made)
        out["unmeasured"].extend(store.unmeasured(verdicts))
    out["open"] = len(store.open(feature))
    out["notes"].extend(getattr(store, "notes", []))
    return out
