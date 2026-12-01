"""Pre-registration: the experiment is agreed **before** the box runs it.

Why this file exists
--------------------
The closed-loop-science paper's diagnosis of a self-grading loop is that *the same agent that
proposes the hypothesis also decides whether the experiment settled it*, and its prescription is a
formal, reproducible protocol layer: "reproducibility improves when the instructions, actions, and
outcomes of experiments are represented within a unified formal language that machines can interpret
and execute deterministically" (Zenil et al. 2026, §3.2).

In this harness the failure mode has a specific shape, and it is not exotic: a role calls
`godot_cli_spec` with the plan's rules, one of them is falsified, and the *same* role calls it again
with the awkward rule missing, or with `trials: 1`, or with `deep_shrink` off — and the newest
capture on disk now looks green. Nobody edited a file; the experiment was quietly weakened after
knowing its answer. That is goal-post moving with extra steps, and no amount of prose in a prompt
prevents it, because the schema accepts any rule list.

So the loop writes down what it is about to measure *first*, and refuses the weaker rerun:

* **within one feature, a rule may be added but never dropped** — a superset is a wider experiment,
  a subset is an evasion;
* **trials and frames may not shrink** — half the sampling is half the evidence;
* **`deep_shrink` may not go from on to off** — dropping the shrinker is dropping the repro;
* **the same scene is the same experiment** — a new scene is a new registration, not an amendment.

Every refusal names the registered number and the requested one, because a refusal the reader can
check is a guard rail and a refusal the reader cannot check is a wall.

What this lane may and may not do
---------------------------------
It can refuse to boot an experiment that was weakened mid-feature, and it can stamp the capture with
the fingerprint of the protocol that was registered before it ran — which is what lets the quality
bar and the counterexample ledger see that the bytes on disk came from the agreed experiment. It can
never *pass* a feature: a matching protocol means "this measurement is the one we promised to take",
not "the game is correct".
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .gaps import fingerprint

PATH = ".gamebuilder/protocols.jsonl"
MAX_RECORDS = 300


@dataclass
class Protocol:
    """The experiment as data: what will be played, how many times, against which rules."""

    scene: str = ""
    rules: list[str] = field(default_factory=list)       # rule fingerprints, not prose
    trials: int = 0
    frames: int = 0
    seed: int = 0
    seed_policy: str = "frozen-per-trial"
    actions: list[str] = field(default_factory=list)     # what the schedule may press
    actions_source: str = "input-map"
    deep_shrink: bool = False
    project: str = ""                                    # content fingerprint of the project bytes

    def fingerprint(self) -> str:
        """Identity of the *plan*. The project bytes are excluded: re-measuring changed code is not
        a weaker experiment, it is the same experiment about a different object."""
        return fingerprint("protocol", self.scene, tuple(sorted(self.rules)),
                           int(self.trials), int(self.frames), self.seed_policy,
                           tuple(sorted(self.actions)), self.actions_source,
                           bool(self.deep_shrink))

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["fp"] = self.fingerprint()
        return d


def rule_fingerprint(kind: str, rule_id: str, args: dict[str, Any] | None = None) -> str:
    """One rule's identity. Kept here so the tool, the ledger and the bar all spell it the same way
    (one voice per fact — a second spelling is a second judge)."""
    return fingerprint("rule", kind, rule_id, json.dumps(args or {}, sort_keys=True, default=str))


class ProtocolStore:
    """`.gamebuilder/protocols.jsonl` — the register. Append-only, like every other receipt here."""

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
            except Exception:                                          # noqa: BLE001 - torn line
                dropped += 1
                continue
            if isinstance(rec, dict):
                out.append(rec)
        if dropped:
            notes.append(f"{dropped} torn line(s) dropped while reading the protocol register; "
                         f"the file is kept as-is")
        return out, notes

    def _write(self, records: list[dict[str, Any]], notes: list[str]) -> None:
        keep = records[-MAX_RECORDS:]
        if len(records) > MAX_RECORDS:
            notes.append(f"protocol register trimmed to the newest {MAX_RECORDS} entries "
                         f"({len(records) - MAX_RECORDS} oldest forgotten)")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for rec in keep:
                fh.write(json.dumps(rec, sort_keys=True, default=str) + "\n")
        tmp.replace(self.path)                                         # atomic: a reader sees all or nothing

    def quarantine(self, why: str) -> None:
        """A torn register is kept, not overwritten — those lines are the proof of what was agreed."""
        if self.path.is_file():
            try:
                os.replace(self.path, self.path.with_suffix(self.path.suffix + ".corrupt"))
            except OSError:
                return
        self.notes = list(getattr(self, "notes", [])) + [f"protocol register quarantined: {why}"]

    # ----------------------------------------------------------------- register
    def register(self, proto: Protocol, *, feature: str = "", role: str = "",
                 lane: str = "spec") -> dict[str, Any]:
        """Record the protocol *before* the run. Re-registering the identical plan is a no-op read
        back, not a duplicate line — a register full of reprints hides the one amendment that matters."""
        existing, notes = self._read()
        rec = {"ev": "protocol", "feature": feature, "role": role, "lane": lane,
               "ts": round(self._clock(), 2), **proto.as_dict()}
        prior = [r for r in existing if r.get("ev") == "protocol"
                 and str(r.get("feature") or "") == feature
                 and str(r.get("lane") or "") == lane and r.get("fp") == rec["fp"]]
        if prior:
            self.notes = notes
            return {**prior[-1], "reprint": True}
        existing.append(rec)
        self._write(existing, notes)
        self.notes = notes
        return rec

    def registered(self, *, feature: str = "", lane: str = "spec") -> dict[str, Any] | None:
        """The protocol this feature is bound to — the one it may not walk back from."""
        existing, _notes = self._read()
        for rec in reversed(existing):
            if (rec.get("ev") == "protocol" and str(rec.get("feature") or "") == feature
                    and str(rec.get("lane") or "") == lane):
                return rec
        return None

    # -------------------------------------------------------------------- drift
    def drift(self, proto: Protocol, *, feature: str = "",
              lane: str = "spec") -> tuple[bool, str, str]:
        """May this experiment be run, given what was already agreed for this feature?

        Returns `(ok, kind, reason)`. `ok=True` means run it; `ok=False` is a refusal that names the
        registered number and the requested one. Bytes-changing is fine (that is the loop working);
        *weakening* the measurement after seeing its answer is not.

        `lane` is not decoration: the counterfactual lane registers under its own lane, and a gate that
        read only `"spec"` registrations would let a perturbation rerun drop every awkward claim while
        still printing "pre-registered". A gate that cannot fire is worse than no gate — it is a claim
        of safety that has never been tested.
        """
        reg = self.registered(feature=feature, lane=lane)
        if not reg:
            return True, "", ""
        reg_rules = {str(r) for r in (reg.get("rules") or [])}
        new_rules = {str(r) for r in proto.rules}
        if str(reg.get("scene") or "") != str(proto.scene or ""):
            # A different scene is a different experiment: not an amendment, so no drift — but it is
            # said out loud so nobody reads "the rules hold" as covering a scene nobody played.
            return True, "new-scene", (f"a different scene than the registered experiment "
                                       f"({reg.get('scene')} → {proto.scene}); this is a new "
                                       f"registration, not a weakening of the old one")
        dropped = sorted(reg_rules - new_rules)
        if dropped:
            return False, "rules-dropped", (
                f"the experiment for this feature was pre-registered with {len(reg_rules)} rule(s); "
                f"this run drops {len(dropped)} of them ({', '.join(dropped[:3])}"
                f"{' …' if len(dropped) > 3 else ''}) — a rule may be added mid-feature, never removed. "
                f"Fix the rule or ask the operator to retire it; do not un-ask it")
        for name, got, want in (("trials", int(proto.trials), int(reg.get("trials") or 0)),
                                ("frames", int(proto.frames), int(reg.get("frames") or 0))):
            if want and got < want:
                return False, f"{name}-shrunk", (
                    f"the registered experiment sampled {want} {name}; this rerun asks for {got} — "
                    f"less sampling is less evidence, and the number may not shrink after the answer is known")
        if bool(reg.get("deep_shrink")) and not bool(proto.deep_shrink):
            return False, "shrink-dropped", (
                "the registered experiment shrinks its counterexamples to a minimal repro; "
                "turning that off after a falsification would ship a bug with no minimal repro attached")
        return True, "", ""


def capture_stamp(proto: Protocol, registered: dict[str, Any] | None) -> dict[str, Any]:
    """What the capture carries so a later reader can tell an agreed experiment from an improvised one.

    `agreed` is the honest field to gate on: the fingerprint that ran, matched against the fingerprint
    that was registered for this feature. A capture that disagrees is not green, it is unattributed.
    """
    reg_fp = str((registered or {}).get("fp") or "")
    ran = proto.fingerprint()
    return {
        "protocol": ran,
        "protocol_registered": reg_fp,
        "agreed": (not reg_fp) or ran == reg_fp,
        "seed_policy": proto.seed_policy,
        "actions_source": proto.actions_source,
        "actions": list(proto.actions),
        "project": proto.project,
    }
