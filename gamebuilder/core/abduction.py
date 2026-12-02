"""Abduction: the loop proposes the explanation its own measurements say is missing.

Why this exists
---------------
The paper (§3.1) is explicit that the three instruments this harness already had are not enough:
"Induction alone merely compresses the regularities already present in the data. The deeper epistemic
leap occurs with **abduction** — the generation of new, causally plausible explanations — and with
counterfactual exploration, the construction of alternative worlds that could reveal latent causal
mechanisms." It also names the discipline the generator must obey: hypothesis spaces are unbounded and
"computationally intractable", so navigation needs "partial dovetailing (Lenat, 1982) and bounded
search heuristics … to avoid infinite regress while maintaining epistemic openness", balanced between
"convergence toward parsimony and divergence toward novelty". §3.3 supplies the selection rule: assign
each hypothesis "a posterior probability of correctness together with an associated cost of validation"
and "allocate experimental resources such that expected epistemic gain is maximized under these
constraints", preferring "the simplest explanatory mechanism consistent with evidence".

So this file does three things, and none of them is *believing*:

1. **It enumerates** candidate counterfactual claims (`core/counterfactual.py`'s vocabulary) over the
   levers the offline scan can actually see — node properties with values in the scene files, mapped
   input actions — never over prose, and never over a node or property that does not exist.
2. **It ranks** them by the paper's three figures, all computed from artefacts: expected gain (how much
   of what the instruments found *unexplained* one boot would speak to), a parsimony proxy (description
   length of what the hypothesis posits), and a Laplace posterior from what the causal ledger already
   measured about that lever — `None`, not 0, when nothing has ever measured it.
3. **It queues** them in `.gamebuilder/hypotheses.jsonl` for the counterfactual lane to test. A
   candidate is a *question with a price tag*. Nothing here is ever credited: only a captured two-arm
   experiment makes a claim held or refuted, and this module cannot make one.

What keeps it from being a wish machine
---------------------------------------
* **No observation, no proposal.** A candidate exists only because an instrument recorded an observable
  that *moved* during play and that no tested lever has been shown to answer to (`attribution()` calls
  this "`obs`: no lever the plan named moved it — the cause is someone nobody asked"). With nothing
  unexplained the lane proposes **nothing** — the same rule `core/generate.py` obeys for features: an
  empty proposal list is a fact about the project, and inventing a hypothesis to look busy is the
  failure mode `AGENTS.md` rule 18 refuses.
* **Already-asked questions are never re-asked** (`core/livelock.py`'s up-to-date check): a candidate
  whose claim fingerprint is in the design's claims, the causal ledger, or this file's own `asked` set
  is dropped, with the reason kept.
* **A lever measured inert for that observable is not proposed again** — the box already paid for that
  answer, and CrashLoop's rule is bounded repetition plus a reason a person can read.
* **A claim refuted against *other bytes* comes back** (`origin="revisited"`, §3.5's "contexts in which
  rejected or marginal hypotheses acquire new explanatory relevance"), and only with both fingerprints
  named. It comes back as a *question*, never as a settled fact — the ledger still settles claims only
  on a capture.
* **Correlation is not cause, and the text says so.** A candidate's `why` names the measurement that
  motivated it, and its `text` is a hypothesis to falsify, not a conclusion. Nothing in this module
  reaches a scorecard, a quality bar or a role's toolkit of allowed tools.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from math import isfinite
from pathlib import Path
from typing import Any, Callable, Iterable

from .counterfactual import (ARTIFACTS, classify_covariance, covariance_counts,
                       question_fp)

log = logging.getLogger("gamebuilder.abduction")

HYPOTHESES_FILE = ".gamebuilder/hypotheses.jsonl"
MAX_RECORDS = 400

#: What a candidate is a question *about*, in the counterfactual lane's own vocabulary. A kind with no
#: executor in `templates/godot/gb_perturb.gd` would be a capability invented by config, so this tuple
#: is checked against that file by `tests/test_abduction_lane.py`.
PROPOSABLE = ("property_effect", "input_effect")

#: A scalar node property worth calling a lever. `transform`/`script`/`name` are structural, `_x` is
#: the author's private state, and a texture path is not something this harness can set meaningfully.
SKIP_PROPS = {"name", "parent", "owner", "script", "process_mode", "process_thread_mode",
              "physics interpolation", "top_level", "visibility_parent", "multiplayer"}

#: Actions a candidate may never name. Pressing one of these in the middle of an experiment would end
#: the experiment: the harness measures a run, and a run that quits measures nothing (the same list the
#: invariant lane's scheduler keeps, applied at proposal time so a doomed question is never queued).
SKIP_ACTIONS = {"quit", "exit", "close", "quit_game", "exit_game", "back", "menu", "pause",
                "screenshot", "fullscreen"}

#: The words that mark a lever as probably-about-this-observable. Used only for *ranking* — never for
#: deciding that a claim is true — because a name is a hint about the author's intent, not a measurement.
NEAR_WORDS = ("speed", "rate", "amount", "count", "health", "score", "time", "damage", "gravity",
              "mass", "size", "scale", "power", "chance", "cooldown", "lives", "energy")


# ------------------------------------------------------------------------------ observation
@dataclass
class Observations:
    """What the instruments actually saw, with absence named rather than zeroed."""

    series: dict[str, list[float]] = field(default_factory=dict)      # observable -> numeric series
    moved: list[str] = field(default_factory=list)                    # observables that changed value
    explained: list[str] = field(default_factory=list)                # observables with a responsive lever
    responsive: dict[str, list[str]] = field(default_factory=dict)    # observable -> claim ids
    inert: dict[str, list[str]] = field(default_factory=dict)         # observable -> claim ids
    levers_moving: list[str] = field(default_factory=list)            # claim ids that moved something
    lever_moves: dict[str, list[str]] = field(default_factory=dict)   # lever label -> responsive ids
    lever_inert: dict[str, list[str]] = field(default_factory=dict)   # lever label -> inert ids
    sources: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)                  # named absences, never silent
    #: What the harness read off the live node tree itself (`Node/Path.property` -> samples), as
    #: opposed to what a `GBSpec.report` call was handed. Not the game's account of itself, so it earns
    #: a ranking say in `propose`: a lever the instrument has already seen is a lever an experiment can
    #: move, and a candidate built on one is a cheaper question than a guess at a property name.
    read: dict[str, list[float]] = field(default_factory=dict)
    #: §3.3's structure learning, from the same frame-aligned series as above: which **pairs** of facts
    #: changed within ±1 frame of each other. Aggregated across every arm the captures hold, and classified
    #: by `counterfactual.classify_covariance` — the same function `covary()` uses, because a second
    #: implementation of "did these move together" would be the two-voices-one-fact bug in the lane whose
    #: entire job is measuring. `via` is `engine` (the harness read both off nodes) or `game` (the game
    #: reported both); the two bags are never mixed, for the reason rule 25 gives.
    covary: list[dict[str, Any]] = field(default_factory=list)
    #: Pairs that could not be read (`insufficient`/`flat`), with the reason. Absence named, not zeroed:
    #: "no coupling found" and "nothing enough was sampled to look" are different claims.
    covary_notes: list[str] = field(default_factory=list)
    subject_fp: str = ""

    @property
    def unexplained(self) -> list[str]:
        """Facts that demonstrably moved, which nothing has been shown to cause."""
        return [o for o in self.moved if o not in set(self.explained)]

    @property
    def has_any(self) -> bool:
        return bool(self.sources)


def _numbers(values: Any) -> list[float] | None:
    out: list[float] = []
    for v in (values or []):
        if isinstance(v, bool):
            out.append(1.0 if v else 0.0)
        elif isinstance(v, (int, float)):
            n = float(v)
            if not isfinite(n):
                return None
            out.append(n)
        else:
            return None                                   # a text/list series is not a number series
    return out or None


def _tally_covariance(acc: dict[tuple[str, str, str], dict[str, int]], bag: Any, via: str) -> None:
    """Add one arm's (or one trial's) aligned series to the per-pair co-movement tallies.

    Tallies are accumulated **per arm** and classified once at the end, because frame indices only mean
    something inside a single run: concatenating two runs and then looking for simultaneous changes would
    count a change at frame 4 of run one against a change at frame 4 of run two and call it a coupling.
    """
    if not isinstance(bag, dict):
        return
    series = {str(k): _numbers(v) for k, v in bag.items()}
    series = {k: v for k, v in series.items() if v}
    names = sorted(series)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            key = (a.lower(), b.lower(), via)
            bucket = acc.setdefault(key, {"a": a, "b": b, "via": via})
            for field_name, value in covariance_counts(series[a], series[b]).items():
                if field_name == "best_n":
                    # The longest single aligned run, not a sum — see `classify_covariance`.
                    bucket["best_n"] = max(int(bucket.get("best_n") or 0), int(value))
                else:
                    bucket[field_name] = int(bucket.get(field_name) or 0) + int(value)


def _merge_series(dst: dict[str, list[float]], bag: Any) -> None:
    if not isinstance(bag, dict):
        return
    for name, values in bag.items():
        nums = _numbers(values)
        if nums and name not in dst:                      # the first capture to report a fact wins
            dst[str(name)] = nums


def _lever_label(rec: dict[str, Any] | None) -> str:
    """The lever an arm record names, in the same spelling `Lever.label` uses."""
    if not isinstance(rec, dict):
        return ""
    if str(rec.get("kind") or "") == "property_effect" and rec.get("node") and rec.get("property"):
        return f"{rec['node']}.{rec['property']}"
    if rec.get("action"):
        return str(rec["action"])
    return ""


def observations(workspace: Path | str) -> Observations:
    """Read the captures the engine already wrote. Never boots anything, never raises.

    Two artefact families are read, both written by a lane that ran the game: the counterfactual lane's
    two-arm captures (`.gamebuilder/perturb/*.json`) and the invariant lane's seeded plays
    (`.gamebuilder/spec/*.json`). Both carry the per-frame series the recorder sampled, which is the
    only honest raw material here: a fact the game never reported is absent, and an absent fact cannot
    motivate a hypothesis.
    """
    root = Path(workspace).expanduser()
    obs = Observations()
    cov_acc: dict[tuple[str, str, str], dict[str, int]] = {}
    for sub, kind in ((ARTIFACTS, "perturb"), (".gamebuilder/spec", "spec")):
        d = root / sub
        if not d.is_dir():
            obs.missing.append(f"no {kind} captures on disk ({sub}/) — nothing has been observed "
                               f"moving, so there is nothing to explain yet")
            continue
        files = [p for p in sorted(d.glob("*.json")) if p.name != "claims.json"]
        if not files:
            obs.missing.append(f"no {kind} captures on disk ({sub}/)")
            continue
        for art in files:
            try:
                blob = json.loads(art.read_text(encoding="utf-8"))
            except Exception as exc:                                    # noqa: BLE001 - torn ≠ absent
                obs.missing.append(f"{art.name} could not be read ({exc}); its facts are not credited")
                continue
            if not isinstance(blob, dict):
                continue
            obs.sources.append(str(art.relative_to(root)))
            if blob.get("subject_fp"):
                obs.subject_fp = str(blob["subject_fp"])
            arms_list = blob.get("arms") if isinstance(blob.get("arms"), list) else []
            # The harness echoes each claim's own fields in its arm record, which is what turns a claim
            # *id* in the attribution table back into the lever it moved. Without this map, "was `speed`
            # already shown responsive?" could only be guessed from a slug, and a guess is not a memory.
            by_id: dict[str, dict[str, Any]] = {}
            for rec in arms_list:
                if not isinstance(rec, dict):
                    continue
                if rec.get("id") is not None:
                    by_id[str(rec["id"])] = rec
                for arm in (rec.get("arms") or {}).values():
                    if isinstance(arm, dict):
                        _merge_series(obs.series, arm.get("values"))
                        # The instrument's own inventory travels alongside the game's reports. It is
                        # kept in a separate bag for the same reason the judge keeps them separate:
                        # merging them would let a reporting call overwrite an instrument reading.
                        _merge_series(obs.read, arm.get("observed"))
                        _tally_covariance(cov_acc, arm.get("values"), "game")
                        _tally_covariance(cov_acc, arm.get("observed"), "engine")
            for trial in (blob.get("trials") or []):
                if isinstance(trial, dict):
                    _merge_series(obs.series, trial.get("values"))
                    _tally_covariance(cov_acc, trial.get("values"), "game")
                    _tally_covariance(cov_acc, trial.get("observed"), "engine")
            attrib = blob.get("attribution") if isinstance(blob.get("attribution"), dict) else {}
            for name, entry in (attrib.get("observables") or {}).items():
                if not isinstance(entry, dict):
                    continue
                resp = [str(x) for x in (entry.get("responsive") or [])]
                if resp:
                    obs.explained.append(str(name))
                    obs.responsive.setdefault(str(name), []).extend(resp)
                    obs.levers_moving.extend(resp)
                for cid in resp:
                    label = _lever_label(by_id.get(cid))
                    if label and label not in obs.lever_moves.setdefault(label, []):
                        obs.lever_moves[label].append(cid)
                inert_ids = [str(x) for x in (entry.get("inert") or [])]
                obs.inert.setdefault(str(name), []).extend(inert_ids)
                for cid in inert_ids:
                    label = _lever_label(by_id.get(cid)) or cid
                    if label not in obs.lever_inert.setdefault(label, []):
                        obs.lever_inert[label].append(cid)
    # "Moved" is a measurement, not a guess: a fact whose series ever held two different values.
    obs.moved = [name for name, s in obs.series.items() if len(set(s)) > 1]
    obs.moved.sort()
    # One classifier for all of them (`counterfactual.classify_covariance`), re-run on the aggregated
    # tallies: a pair that co-moved in one arm and not in another is `mixed`, which is what the evidence
    # says, rather than whichever arm happened to be read last.
    rank = {"coupled": 0, "single-event": 1, "mixed": 2, "independent": 3, "one-flat": 4,
            "flat": 5, "insufficient": 6}
    rows: list[dict[str, Any]] = []
    for bucket in cov_acc.values():
        state, why = classify_covariance(bucket)
        row = {k: v for k, v in bucket.items() if k not in ("a", "b", "via")}
        row.update({"a": bucket["a"], "b": bucket["b"], "via": bucket["via"],
                    "state": state, "why": why})
        rows.append(row)
        if state in ("insufficient", "flat", "one-flat"):
            obs.covary_notes.append(f"`{bucket['a']}` / `{bucket['b']}` ({bucket['via']}-sampled): {why}")
    rows.sort(key=lambda r: (rank.get(str(r.get("state")), 9), r["a"], r["b"]))
    obs.covary = rows
    obs.explained = sorted(set(obs.explained))
    obs.levers_moving = sorted(set(obs.levers_moving))
    return obs


# ---------------------------------------------------------------------------- the inventory
def moved_value(value: Any) -> Any:
    """The smallest change that is not nothing.

    A candidate that sets a lever to the value the scene file already holds is not an experiment: both
    arms would be identical, and `counterfactual.validate` refuses such a claim for exactly that reason
    (`predict: increase` while the value cannot rise). Doubling, stepping by one, or flipping is
    deterministic, so a re-run of the same candidate is the same experiment — reviewable rather than a
    roulette spin, which is the rule `core/textures.py` obeys for the same reason.
    """
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return value + 1 if value >= 0 else value - 1
    if isinstance(value, float):
        return value * 2.0 if value else 1.0
    return value


@dataclass
class Lever:
    """Something the loop could actually force, found by reading the project — not by being told."""

    kind: str                       # property_effect | input_effect
    node: str = ""
    prop: str = ""
    action: str = ""
    value: Any = None               # the value it holds now (a candidate must move it off this)
    depth: int = 0

    @property
    def label(self) -> str:
        return f"{self.node}.{self.prop}" if self.kind == "property_effect" else self.action

    def as_claim_raw(self, observable: str) -> dict[str, Any]:
        """The candidate in the counterfactual lane's own wire shape, ready for `cf.validate()`.

        Two things this has to get right, both learned from the real binary refusing the lane's own
        candidates: it must carry `text` (the vocabulary requires a sentence the team can implement, so a
        candidate without one is `counterfactual-invalid` and the experiment never runs), and the value is
        deliberately **not** the one on disk — setting a lever to what it already is proves nothing
        (`moved_value`).
        """
        if self.kind == "property_effect":
            moved = moved_value(self.value)
            return {"kind": "property_effect",
                    "text": f"raising {self.node}.{self.prop} ({self.value} → {moved}) is what moves "
                            f"{observable}",
                    "node": self.node, "property": self.prop,
                    "value": moved, "observable": observable,
                    "predict": "increase", "tolerance": 0.0}
        return {"kind": "input_effect",
                "text": f"pressing {self.action} is what raises {observable}",
                "action": self.action, "observable": observable,
                "predict": "increase", "tolerance": 0.0}


def _scalar(raw: Any) -> Any:
    """Parse a `.tscn` property value to a number/bool, or None when it is not one of those.

    Note the `is not None` test rather than `raw or ""`: the falsy values are precisely the interesting
    levers (`speed = 0`, `shielded = false`), and an `or` here silently hid every zero and every false in
    the project — the abductor would have had no idea those knobs existed.
    """
    if raw is None or isinstance(raw, (list, dict)):
        return None
    text = str(raw).strip()
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    if text.startswith(("res://", "NodePath", "\"", "[", "Transform", "Color", "Vector")):
        return None
    try:
        num = float(text)
    except ValueError:
        return None
    return int(num) if num.is_integer() and "." not in text and "e" not in text.lower() else num


def levers(scan: Any) -> list[Lever]:
    """Every forceable scalar in the project: node properties in the scene files, mapped actions."""
    out: dict[tuple, Lever] = {}
    for scene in (getattr(scan, "scenes", None) or {}).values():
        for node in (getattr(scene, "nodes", None) or []):
            path = str(getattr(node, "path", "") or getattr(node, "name", ""))
            depth = max(0, path.count("/"))
            for key, raw in (getattr(node, "props", None) or {}).items():
                name = str(key)
                if name.startswith("_") or name in SKIP_PROPS or name.lower() in SKIP_PROPS:
                    continue
                value = _scalar(raw)
                if value is None:
                    continue
                lever = Lever(kind="property_effect", node=path, prop=name, value=value, depth=depth)
                out.setdefault(("p", path.lower(), name.lower()), lever)
    for action in (getattr(scan, "input_actions", None) or {}):
        name = str(action)
        if name.startswith(("ui_", "builtin_")) or name.lower() in SKIP_ACTIONS:
            continue          # the editor's keys could quit the run the experiment is measuring
        out.setdefault(("a", name.lower()), Lever(kind="input_effect", action=name))
    return list(out.values())


# ------------------------------------------------------------------------- the candidate
@dataclass
class Candidate:
    """A hypothesis with a price tag: what it claims, why it is worth asking, what asking costs."""

    id: str
    kind: str
    text: str
    args: dict[str, Any]
    observable: str
    why: str
    origin: str                       # unexplained-fact | revisited | shared-lever
    gain: float
    complexity: int
    cost_boots: int
    posterior: float | None           # None = nobody ever measured this lever (unknown, not 0.5-by-default)
    score: float
    fp: str
    status: str = "proposed"
    asks: int = 0
    feature: str = ""
    ts: float = 0.0

    def as_claim_raw(self) -> dict[str, Any]:
        return dict(self.args)

    def brief(self) -> str:
        """One line for a brief or the feed. States the price and the status, so nobody reads it as a
        finding: `— untested` is part of the sentence, not a footnote."""
        post = "prior (unmeasured)" if self.posterior is None else f"posterior {self.posterior:.2f}"
        return (f"{self.id}: {self.text} — {self.why}; {post}, {self.cost_boots} boot, "
                f"complexity {self.complexity}, untested")

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _posterior(held: int, refuted: int) -> float | None:
    """Laplace-smoothed P(the claim holds) from what the ledger *measured*. None when unmeasured."""
    if held + refuted == 0:
        return None                                    # absence is unknown, never a 0.5 dressed as data
    return (1.0 + held) / (2.0 + held + refuted)


def _complexity(lever: Lever, observable: str) -> int:
    """The parsimony proxy: how much this hypothesis *posits*, in arbitrary but monotone units.

    This is the paper's "simplest explanatory mechanism consistent with evidence" (§3.1) rendered as a
    ranking number, and it is honest about being a proxy: it counts what the claim has to *name*, not
    the Kolmogorov complexity of the mechanism. It is deterministic and monotone — more named things is
    always a higher number — which is all the ranking needs, and anything else would be a claim about
    algorithmic information theory this box cannot check.
    """
    bits = 4                                              # the claim itself
    if lever.kind == "property_effect":
        bits += 3 * (lever.depth + 1)                     # naming where
        bits += 1 + len(lever.prop) // 6                  # naming what
    else:
        bits += 2 + len(lever.action) // 6                # an action is cheap to name
    bits += len(observable) // 8                          # the fact it must move
    return bits


def _near(lever: Lever, observable: str) -> bool:
    """Does the lever's *name* suggest it is about this fact? A ranking hint, never a decision."""
    hay = f"{lever.prop} {lever.action} {lever.node}".lower()
    return any(w in hay for w in NEAR_WORDS) and any(w in observable.lower() for w in NEAR_WORDS)


def propose(scan: Any, obs: Observations, *, known_fps: Iterable[str] = (),
            inert: dict[str, list[str]] | None = None, asked_fps: Iterable[str] = (),
            stale: Iterable[dict[str, Any]] = (), limit: int = 12,
            max_complexity: int = 40, clock=None) -> tuple[list[Candidate], list[str]]:
    """Enumerate the questions worth the next boot, or propose **nothing**.

    `known_fps`/`asked_fps`/`stale` are the loop's own memory: a hypothesis the design already states,
    one the ledger already holds open or settled, or one this file already queued is not a new
    question. `stale` is §3.5's larger loop — claims refuted against bytes the project no longer has,
    which come back as candidates with both fingerprints named.
    """
    now = (clock or time.time)()
    candidates: list[Candidate] = []
    refused: list[str] = []
    known = {str(x) for x in known_fps} | {str(x) for x in asked_fps}
    # Absence of an explicit `inert` means "use what the captures measured", not "nothing was inert":
    # a caller that forgets the argument must not turn the reprint guard off.
    inert_src = obs.inert if inert is None else inert
    # Claim ids resolve back to the lever they named through the arm records (`obs.lever_inert` is
    # lever-label -> ids), because the thing being refused is *this lever for this fact*, and a slug is
    # not a lever. An unresolved id stays in the set as well: an old capture that names only the claim
    # still refuses its own reprint, it just cannot refuse a differently-spelled one.
    id_to_label = {cid: label.lower()
                   for label, ids in (obs.lever_inert or {}).items() for cid in ids}
    inert_map: dict[str, set[str]] = {}
    for name, ids in (inert_src or {}).items():
        bucket = inert_map.setdefault(str(name).lower(), set())
        for cid in ids:
            bucket.add(str(cid).lower())
            if str(cid).lower() in id_to_label:
                bucket.add(id_to_label[str(cid).lower()])
            elif "." in str(cid):
                bucket.add(str(cid).lower())              # some lanes name the lever directly
    obs_by_name = obs.responsive

    if not obs.has_any:
        return [], ["no captured experiment to reason from — abduction proposes only what an "
                    "instrument observed, and nothing has been observed yet"]
    unexplained = obs.unexplained
    if not unexplained:
        # The wish-machine guard. Every candidate below would be a hypothesis with no anomaly behind
        # it, and a boot spent on a hypothesis nobody needed is the failure rule 18 names.
        return [], [f"nothing is unexplained: {len(obs.moved)} measured fact(s) moved and every one "
                    f"of them already has a lever that answers to it — no new explanation is owed"]

    # Revival first: the same question, asked of different bytes, is a different question (§3.5).
    for rec in list(stale):
        cid = str(rec.get("claim") or rec.get("id") or "?")
        args = dict(rec.get("args") or {})
        fp = str(rec.get("qfp") or "") or (question_fp(str(args.get("kind") or ""), args) if args else "")
        if not fp or fp in known:
            continue
        observable = str(args.get("observable") or rec.get("observable") or "")
        if not observable or not args.get("kind"):
            refused.append(f"{cid}: cannot be revisited without its original args")
            continue
        cand = Candidate(
            id=cid, kind=str(args["kind"]), text=str(rec.get("text") or args.get("text") or cid),
            args=args, observable=observable,
            why=(f"it was falsified against {_short(str(rec.get('subject_fp')))} and the project is "
                 f"now {_short(obs.subject_fp)} — a fix may have been lost, or the bug may live here"),
            origin="revisited", gain=2.0, complexity=_complexity(
                Lever(kind=str(args["kind"]), node=str(args.get("node") or ""),
                      prop=str(args.get("property") or ""), action=str(args.get("action") or ""),
                      value=args.get("value"), depth=str(args.get("node") or "").count("/")),
                observable),
            cost_boots=1, posterior=_posterior(int(rec.get("held") or 0),
                                               int(rec.get("refuted") or 1)),
            score=0.0, fp=fp, asks=int(rec.get("count") or 0), ts=now)
        cand.score = round(cand.gain / (1 + cand.complexity / 8.0), 4)
        candidates.append(cand)
        known.add(fp)

    # Which levers the instrument has already seen on a live node. A candidate whose lever was read by
    # the sampler cannot be a typo, and cannot be a property the engine would refuse to set: that is
    # worth more than a name the offline scan happened to like, so it leads the sort.
    seen_levers = {str(k).rsplit(".", 1)[-1] for k in obs.read}
    lever_pool = levers(scan)
    if not lever_pool:
        refused.append("no scalar node property and no mapped action anywhere in the project — "
                       "there is nothing the loop could force, so there is nothing to propose")
        return candidates, refused

    # One pass per unexplained fact; a lever already known to move *something* is cheaper to try
    # (its read-back works, its node exists, its recorder speaks), so it gets a gain bonus.
    per_lever_gain: dict[str, int] = {}
    for observable in unexplained:
        for lever in lever_pool:
            if lever.kind not in PROPOSABLE:
                continue
            if lever.kind == "property_effect" and lever.prop.lower() == observable.lower():
                refused.append(f"{observable} ← {lever.label}: watching the lever move because you "
                               f"moved it proves nothing (self-proving, refused by the same rule the "
                               f"design applies)")
                continue
            inert_here = inert_map.get(observable.lower(), set())
            if lever.label.lower() in inert_here or lever.prop.lower() in inert_here \
                    or lever.action.lower() in inert_here or \
                    f"{lever.node}.{lever.prop}".lower() in inert_here:
                refused.append(f"{observable} ← {lever.label}: the box already measured this lever "
                               f"inert for it; asking again is a reprint, not an experiment")
                continue
            raw = lever.as_claim_raw(observable)
            fp = question_fp(lever.kind, raw)
            if fp in known:
                continue
            known.add(fp)
            # §3.3's structure learning paying for itself: if this lever is *already measured* to move a
            # fact that moved with this one, then "the same lever causes both" is not a guess out of the
            # lever table, it is the generalisation of a cause the box already caught. Same claim, same
            # fingerprint, same boot — but it ranks first, and the reason a human can read is a measurement.
            partner = _partner_evidence(obs, observable, lever.label)
            held = len({c for c in (obs.lever_moves.get(lever.label) or [])}) or \
                sum(1 for x in obs.levers_moving if lever.label.lower() in x.lower())
            post = _posterior(held, 0) if held else None
            # An instrument reading is worth more than a name: a lever the sampler has already read off
            # a live node cannot be a typo and cannot be a property the engine would refuse to set, so
            # the boot spent on it is less likely to come back `inconclusive`.
            seen = lever.prop in seen_levers or lever.action in seen_levers
            gain = 1.0 + (0.5 if held else 0.0) + (0.5 if _near(lever, observable) else 0.0) \
                + (0.75 if seen else 0.0)
            complexity = _complexity(lever, observable)
            if complexity > max_complexity:
                refused.append(f"{observable} ← {lever.label}: posits too much to be worth the boot "
                               f"(complexity {complexity} > {max_complexity})")
                continue
            per_lever_gain[lever.label] = per_lever_gain.get(lever.label, 0) + 1
            if lever.kind == "input_effect":
                text = f"pressing {lever.action} is what raises {observable}"
            else:
                moved = moved_value(lever.value)
                verb = "turning" if isinstance(lever.value, bool) else "raising"
                text = f"{verb} {lever.label} ({lever.value} → {moved}) is what raises {observable}"
            candidates.append(Candidate(
                id=f"{_slug(lever.label)}-{_slug(observable)}", kind=lever.kind, text=text,
                args=raw, observable=observable,
                why=(f"`{observable}` changes during play ({_range(obs.series.get(observable))}) and "
                     f"no lever tested so far moves it"
                     + (f"; {lever.label} already moves "
                        f"{', '.join(sorted({k for k, v in obs_by_name.items() if lever.label in v})[:2])}"
                        if held else "")
                     + (f"; `{partner['other']}` moved with it {partner['together']}× and never alone "
                        f"({partner['via']}-sampled), and this lever is measured to move that one — the "
                        f"same cause behind both is cheaper than two" if partner else "")
                     + ("; the harness has read this lever off the node itself" if seen else "")),
                origin="shared-lever" if partner else "unexplained-fact",
                gain=gain + (1.25 if partner else 0.0), complexity=complexity, cost_boots=1,
                posterior=post, score=0.0, fp=fp, ts=now))

    # A lever that is a candidate for several unexplained facts is one boot answering several questions.
    for cand in candidates:
        if cand.origin in ("unexplained-fact", "shared-lever"):
            cand.gain += 0.5 * max(0, per_lever_gain.get(
                Lever(kind=cand.kind, node=str(cand.args.get("node") or ""),
                      prop=str(cand.args.get("property") or ""),
                      action=str(cand.args.get("action") or "")).label, 1) - 1)
            prior = cand.posterior if cand.posterior is not None else 0.5
            cand.score = round(cand.gain * prior / (1 + cand.complexity / 8.0), 4)

    candidates.sort(key=lambda c: (-c.score, c.complexity, c.id))
    if len(candidates) > limit:
        refused.append(f"{len(candidates) - limit} further candidate(s) not queued — the dovetail "
                       f"bound is `limit={limit}`; a bounded enumeration is the difference between "
                       f"open-ended search and infinite regress (§3.1)")
    return candidates[:max(0, limit)], refused


def _partner_evidence(obs: "Observations", observable: str, label: str) -> dict[str, Any] | None:
    """The measured co-movement that makes this lever a *generalisation*, or None.

    Requirements, all of them measurements: the two facts are recorded moving together (`coupled`, or
    `mixed` with the paired changes outweighing the solo ones), the partner has this lever in its
    **responsive** set, and this observable has none. `insufficient`/`flat`/`one-flat` never qualify —
    they are absences, and rule 25's whole argument is that an absence must not be read as evidence.
    """
    name = str(observable).lower()
    lab = str(label).lower()
    best: dict[str, Any] | None = None
    for row in obs.covary:
        state = str(row.get("state") or "")
        together = int(row.get("together") or 0)
        solo = int(row.get("solo_a") or 0) + int(row.get("solo_b") or 0)
        if state == "single-event" or (state == "mixed" and together <= solo):
            continue
        if state != "coupled" and not (state == "mixed" and together > solo):
            continue
        a, b = str(row.get("a") or "").lower(), str(row.get("b") or "").lower()
        other = b if a == name else (a if b == name else "")
        if not other:
            continue
        ids = [str(x) for x in (obs.responsive.get(other) or [])] \
            + [str(x) for x in (obs.responsive.get(other.title()) or [])]
        labels = {str(k).lower() for k, v in (obs.lever_moves or {}).items()
                  if v and (set(map(str, v)) & set(ids))}
        if lab in labels:
            if best is None or together > int(best.get("together") or 0):
                best = dict(row)
                best["other"] = other
                best["together"] = together
    return best


def _short(fp: str) -> str:
    return (fp or "no fingerprint")[:12]


def _range(series: list[float] | None) -> str:
    if not series:
        return "no series"
    return f"min {min(series):g}, max {max(series):g} over {len(series)} sampled frames"


def _slug(text: str) -> str:
    keep = "".join(ch.lower() if ch.isalnum() else "-" for ch in str(text).strip())
    keep = "-".join(part for part in keep.split("-") if part)
    return keep[:40] or "lever"


# ---------------------------------------------------------------------------- the ledger
class HypothesisLedger:
    """`.gamebuilder/hypotheses.jsonl` — what was proposed, by whom, and whether it was asked.

    Mirrors the other ledgers' semantics (`core/counterexamples.py`, `core/livelock.py`, the causal
    ledger): identity over the claim's bytes rather than its prose, repeats aggregate into a count, a
    torn file is quarantined as `.corrupt` and never clobbered, and the newest records win when the file
    is trimmed. The extra rule here is `asked`: the lane must never pay for the same boot twice, and
    "we already asked that" is a fact about the queue, not about the game.
    """

    def __init__(self, workspace: Path | str, *, clock: Callable[[], float] | None = None) -> None:
        self.root = Path(workspace).expanduser()
        self.path = self.root / HYPOTHESES_FILE
        self._clock = clock or time.time
        self.notes: list[str] = []

    def _keep_notes(self, notes: list[str]) -> None:
        """Notes accumulate rather than being replaced by the last read's empty list.

        A lane that trims its own queue has to still be able to say it did, one call later: `queue()`
        reading a clean file used to wipe the trim note that `record()` had just earned.
        """
        merged = list(self.notes)
        for line in notes:
            if line not in merged:
                merged.append(line)
        self.notes = merged[-20:]                                  # bounded: notes are not a log file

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
            except Exception:                                          # noqa: BLE001 - torn ≠ absent
                dropped += 1
                continue
            if isinstance(rec, dict):
                out.append(rec)
        if dropped:
            notes.append(f"{dropped} torn line(s) dropped reading the hypothesis queue — the file is "
                         f"kept as-is; nothing was invented to replace them")
        return out, notes

    def _rewrite(self, records: list[dict[str, Any]], notes: list[str]) -> None:
        keep = records[-MAX_RECORDS:]
        if len(records) > MAX_RECORDS:
            notes.append(f"hypothesis queue trimmed to the newest {MAX_RECORDS} entries "
                         f"({len(records) - MAX_RECORDS} oldest forgotten)")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for rec in keep:
                fh.write(json.dumps(rec, sort_keys=True, default=str) + "\n")
        tmp.replace(self.path)                                          # atomic: no half-written queue

    def quarantine(self, why: str) -> None:
        """A torn queue is kept, not overwritten: its last good lines are somebody's audit trail."""
        if self.path.is_file():
            try:
                os.replace(self.path, self.path.with_suffix(self.path.suffix + ".corrupt"))
            except OSError:
                return
        self.notes = list(self.notes) + [f"hypothesis queue quarantined: {why}"]

    # ------------------------------------------------------------------ proposals
    def record(self, candidates: list[Candidate], *, feature: str = "") -> int:
        """Fold a proposal round in. Returns how many candidates were new to the queue."""
        now = self._clock()
        records, notes = self._read()
        by_fp = {str(r.get("fp")): r for r in records if r.get("ev") == "hyp" and r.get("fp")}
        fresh = 0
        for cand in candidates:
            hit = by_fp.get(cand.fp)
            if hit is not None:
                hit["count"] = int(hit.get("count", 1)) + 1
                hit["last_ts"] = now
                hit["why"] = cand.why                            # the newest observation wins
                hit["score"] = cand.score
                hit["feature"] = feature or str(hit.get("feature") or "")
                continue
            fresh += 1
            d = cand.as_dict()
            d["ev"] = "hyp"
            d["count"] = 1
            d["first_ts"] = now
            d["last_ts"] = now
            d["feature"] = feature
            by_fp[cand.fp] = d
        self._rewrite(list(by_fp.values()), notes)
        self._keep_notes(notes)
        return fresh

    def queue(self, *, feature: str = "", status: str = "") -> list[Candidate]:
        records, notes = self._read()
        self._keep_notes(notes)
        out: list[Candidate] = []
        for rec in records:
            if rec.get("ev") != "hyp":
                continue
            if feature and str(rec.get("feature") or "") != feature:
                continue
            if status and str(rec.get("status") or "proposed") != status:
                continue
            try:
                out.append(_from_record(rec))
            except Exception:                                          # noqa: BLE001 - one bad line
                self.notes.append(f"a queued hypothesis could not be read ({rec.get('id')}) and was "
                                  f"skipped, not deleted")
        return out

    def asked_fps(self) -> set[str]:
        """Everything already put to the experiment — the up-to-date check that stops the reprint."""
        records, notes = self._read()
        self._keep_notes(notes)
        return {str(r.get("fp")) for r in records if r.get("ev") == "hyp" and r.get("asked")}

    def note_asked(self, fp: str, *, capture: str = "", state: str = "") -> None:
        records, notes = self._read()
        for rec in records:
            if rec.get("ev") == "hyp" and str(rec.get("fp")) == fp:
                rec["asked"] = True
                rec["status"] = "asked"          # an asked question is not a pending one
                rec["asked_at"] = self._clock()
                if capture:
                    rec["capture"] = capture
                if state:
                    rec["state"] = state
        self._rewrite(records, notes)
        self._keep_notes(notes)

    def note_refused(self, fp: str, *, why: str) -> None:
        """A candidate the *experiment* refused to run (an untestable claim) stays refused."""
        records, notes = self._read()
        for rec in records:
            if rec.get("ev") == "hyp" and str(rec.get("fp")) == fp:
                rec["status"] = "refused"
                rec["refusal"] = why[:240]
        self._rewrite(records, notes)
        self._keep_notes(notes)


def _from_record(rec: dict[str, Any]) -> Candidate:
    return Candidate(
        id=str(rec.get("id") or "?"), kind=str(rec.get("kind") or "?"),
        text=str(rec.get("text") or ""), args=dict(rec.get("args") or {}),
        observable=str(rec.get("observable") or ""), why=str(rec.get("why") or ""),
        origin=str(rec.get("origin") or "unexplained-fact"),
        gain=float(rec.get("gain") or 0.0), complexity=int(rec.get("complexity") or 0),
        cost_boots=int(rec.get("cost_boots") or 1),
        posterior=(None if rec.get("posterior") is None else float(rec["posterior"])),
        score=float(rec.get("score") or 0.0), fp=str(rec.get("fp") or ""),
        status=str(rec.get("status") or "proposed"), asks=int(rec.get("count") or 0),
        feature=str(rec.get("feature") or ""), ts=float(rec.get("last_ts") or 0.0))


def summarise(candidates: list[Candidate], *, refused: list[str] | None = None) -> str:
    """One or two lines for the feed and the brief — with the price, and with what was refused."""
    if not candidates:
        head = "no candidate explanation"
        if refused:
            head += ": " + refused[0]
        return head
    top = candidates[0]
    parts = [f"{len(candidates)} candidate explanation(s), best first: {top.brief()}"]
    if refused:
        parts.append(f"{len(refused)} refused (first: {refused[0]})")
    return "\n".join(parts)
