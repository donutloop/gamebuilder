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


class CounterexampleStore:
    """`.gamebuilder/counterexamples.jsonl` — append-only, deduped by fingerprint, bounded.

    The shape is the lessons store's: aggregate repeats instead of appending a second copy, keep a
    torn file as `.corrupt` and restart, and never let a broken ledger wedge a run (it is
    instrumentation; a store that raises costs a feature nothing).
    """

    def __init__(self, workspace: Path | str) -> None:
        self.root = Path(workspace).expanduser()
        self.path = self.root / PATH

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

    def unmeasured(self, verdicts: list[dict[str, Any]] | None) -> list[str]:
        """Rule ids the last capture could not evidence. Absence of a measurement, said out loud."""
        return [str(v.get("id")) for v in (verdicts or []) if str(v.get("state")) == "unevidenced"]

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
