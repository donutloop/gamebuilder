"""The architecture: one document, four reviews, and a loop that re-drafts it until it passes.

The design phase (`core/production.py`) already decides the look, the budgets and the milestone
order — and it has always stopped one level short of the thing this document is about. Its `tech`
section is four lists of strings: `scenes`, `systems`, `data`, `input_actions`. Nothing downstream
can fail those lists. A run could therefore "have an architecture" while every script in the project
was written by whichever session felt like writing one, ownership was whatever the last author
assumed, and the reviewer approved the mismatch — the same failure the design phase was written
against, one level down, in a document nobody could refuse.

This module is that document, held to the same rule as every other artefact in this repository:
**a claim no instrument can fail is refused, not believed.** It is not a wiki page the model fills
with prose; it is a data structure whose every field is either checked by the offline scanner
(`tools/godot_project.scan_project`), demanded by the production plan, or named by a verify command
the shipped registry actually declares.

| what the document claims              | who can say no to it
| ------------------------------------- ----------------------------------------------
| a module owns a state variable        | two owners is a contradiction (`arch-invalid`)
| a module exposes an api/signal        | `scan_script`'s own `FUNC_RE`/`SIGNAL_RE` (drift)
| a module depends on another           | its own `preload`/`load` text and class-name use (drift)
| a module must NOT depend on one       | the same, read the other way — a boundary is an observation
| an action has a handler               | `godot_project`'s parsed `[input]` section
| a rule the game must obey             | some module promises to report its subject (`reports`)
| a case the game must survive          | the `oracle:` — a shipped tool or a tests/*.gd file
| a module is implementable here        | a dependency cycle is a cycle; a base class is either
                                        | an engine class or a class this document declares

## Two doors, one judge each

* **`review()`** asks *is this document ready?* — four gates (§ below), offline: no engine, no GPU
  seat, no tokens. It runs **before** any code exists, which is the whole point: the document is
  written first and the code is written against it.
* **`drift()`** asks *does the code still match the document?* — also offline. Kept separate from
  `review()` because they decide different facts, and this repository has been bitten three times by
  growing a second implementation of one question.

## The four gates (`REVIEWERS`), and why these four

A one-line "self-review" produces a document that reads well and enforces nothing, which is the
failure this lane exists to remove. Four independent verdicts, each with its own named defects, so a
re-draft fixes listed things rather than re-rolling a paragraph and hoping:

1. **coverage** — nothing the game promises is unowned. Every system, input action, saved value and
   falsifiable rule in the plan must have an owner here, and every milestone must be reachable
   through a declared scene. This is the gate that catches "the design promised a score and no
   script says it owns the score".
2. **enforceability** — every line is something an instrument can fail. A contract with no api, no
   signal and no state has no way to be wrong, so it is a paragraph; a case with no `oracle:` is a
   wish; a `verify:` naming a command the registry does not declare is a mood.
3. **feasibility** — it can be built on this box, headless, with the lanes that ship. Dependency
   cycles are named as cycles (the same graph read `core/livelock.py` uses for a waiting cycle); a
   base class must be an engine class or one this project declared; a single module owning the whole
   game is a `god-contract`, which is how a loop ends up with one 2 000-line `game.gd` nobody can
   test; a promise of scanned or mocap'd assets is refused here as it is in the plan.
4. **failure-paths** — the unhappy path is designed, not discovered. Every contract states the cases
   it must survive (`happy` / `edge` / `fault` / `race`) with what it does and the oracle that
   proves it, and *what is demanded is derived from what the contract itself declared*: claim you
   read a save file and you owe a missing/corrupt-file case; claim you own state and you owe a
   same-frame case. A module that promised nothing unwell is not accused of being unprepared —
   rule 30's "absence gates only what was promised".

**The motto, said precisely: `ready` means all four gates `pass`, and the loop re-drafts until it
gets there without ever ending the run.** `unevidenced` is never ready (rule 21: a game that goes
quiet has not passed), and a gate that is not ready costs *another draft of the document*, not an
exit — `core/stuck.py`'s "the loop does not stop itself", applied here. Rounds are bounded per
attempt (`autopilot.arch_review_rounds`); what never happens is quitting, what never happens is
filing a note for a human to open later, and what never happens either is falling back to a blank
document and calling the gap a pass. When the drafts run out the loop keeps the best draft, keeps
building against it, records the open defects as its own unresolved work, and tries again — with
those exact defects as the brief — at every feature boundary.

Stored as `.gamebuilder/architecture.json` (machine truth, fingerprinted, with the review verdicts
and the bytes they were earned against) and rendered to `docs/ARCHITECTURE.md` (human truth,
generated from the dataclass — `docs/ART_BIBLE.md` and `docs/PRODUCTION.md` already learned that a
hand-written second copy drifts). Amendments during implementation go through `AmendmentLedger` and
re-enter all four gates: an amendment that leaves the document unready is recorded as **pending**,
never believed, and named in the next role's brief.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from ..util import diag

from .counterfactual import RECORDER_IDIOM, report_hint as cf_report_hint   # one wording for "report it"

log = logging.getLogger("gamebuilder.architecture")

PATH = ".gamebuilder/architecture.json"
DOC = "docs/ARCHITECTURE.md"
AMENDMENTS = "arch_amendments.jsonl"

#: the four gates, in the order a reviewer should read them: is anything missing, is what is there
#: checkable, can it be built here, and has anybody thought about the day it goes wrong.
REVIEWERS: tuple[str, ...] = ("coverage", "enforceability", "feasibility", "failure-paths")

PASS, FAIL, UNEVIDENCED = "pass", "fail", "unevidenced"

#: the case kinds the failure-path gate demands, and what each one means to the author. Closed,
#: because "consider edge cases" as free prose is a paragraph nobody can be shown to have skipped.
CASE_KINDS: tuple[str, ...] = ("happy", "edge", "fault", "race")
CASE_MEANING = {
    "happy": "the sunny day: the thing works, and something proves it worked",
    "edge": "empty, zero, one, maximum — never pressed, pressed twice, held, list empty, score at 0",
    "fault": "something the module needs is missing, corrupt or unavailable — the save file is gone, "
             "the asset will not load, the config arrived empty",
    "race": "two writes in one frame, or a signal that arrives while another is in flight",
}

#: base classes `extends` may name that are not declared by this project. Deliberately small: the
#: point is not to model Godot's class table (the engine is the oracle for that, and
#: `godot_cli_check_script` will say), it is to refuse an `extends` that names neither an engine
#: class nor a class this architecture declared — a typo'd base is a whole feature of guesswork.
ENGINE_BASES = frozenset({
    "Node", "Node2D", "Node3D", "Control", "CanvasItem", "CanvasLayer", "CharacterBody2D",
    "CharacterBody3D", "RigidBody2D", "RigidBody3D", "StaticBody2D", "StaticBody3D",
    "Area2D", "Area3D", "AnimatedSprite2D", "AnimatedSprite3D", "Sprite2D", "Sprite3D",
    "Camera2D", "Camera3D", "Label", "Button", "Container", "HBoxContainer", "VBoxContainer",
    "Panel", "TextureRect", "Timer", "AudioStreamPlayer", "AudioStreamPlayer2D", "Path2D",
    "PathFollow2D", "TileMap", "TileMapLayer", "Resource", "RefCounted", "Object",
    "Marker2D", "Marker3D", "CollisionShape2D", "CollisionShape3D", "GPUParticles2D",
    "GPUParticles3D", "AnimationPlayer", "HttpRequest", "SubViewport", "HTTPRequest",
})

#: the commands a `verify:` may name, besides a `tests/*.gd` file. Parity with the shipped registry
#: is asserted in tests/test_architecture_lane.py — the same discipline as `chips.TOOL_SAY` and
#: `HARNESS_ARGS`, because a hint naming a tool that does not exist is an instruction the model
#: cannot follow, and a document whose oracles are unrunnable is a document that cannot fail.
VERIFY_COMMANDS = frozenset({
    "godot_cli_validate", "godot_cli_test", "godot_cli_lint", "godot_cli_audit",
    "godot_cli_check_script", "godot_cli_smoke", "godot_cli_inspect", "godot_cli_spec",
    "godot_cli_perturb", "godot_cli_playtest", "godot_cli_environment", "godot_cli_import",
    "assets_audit", "docs_read", "arch_status",
})

RES_PATH_RE = re.compile(r"^res://[A-Za-z0-9._/\-]+$")
SCENE_RE = re.compile(r"^res://[A-Za-z0-9._/\-]+\.tscn$")
IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
ACTION_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
AUTOLOAD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,30}$")

#: A **member** of a GDScript file, which is not the same vocabulary as an identifier. Godot spells
#: every frame callback `_process`/`_physics_process`/`_ready` and every private field `_score`, and
#: `tools/godot_project.FUNC_RE` (the instrument `drift()` reads) reports those names with the
#: underscore intact. Refusing them was never strictness: the live `snake_03122026` run watched
#: `contracts[1].api: 'func _process(delta: float) -> void' is not a valid name` confiscate the
#: model's entire document — the repair stripped the declaration and then `IDENT_RE` rejected what it
#: had uncovered — so the loop built on the enforceable fallback while the terminal said `4/4 gates`.
#: An instrument that cannot refuse a claim is not a gate, and a gate that refuses what its own
#: instrument reports is worse than no gate.
MEMBER_RE = re.compile(r"^(?:[a-z]|_[a-z])[a-z0-9_]{0,31}$")

#: A *reported fact* is not an identifier. The invariant lane's subjects and the sampler's observed
#: keys are `score`, `SnakeHead.position`, `Arena/Snake/score` — the same name space
#: `core/invariants.py` accepts and `core/counterfactual.py::observed_series` matches, so the
#: architecture may not refuse what the rule lane already believed (`snakehead.position` was exactly
#: this: the design's own rule subject, copied by `defaults()` into `reports`, refused by
#: `IDENT_RE`, and the enforceable fallback therefore could not exist either — the whole document
#: died because two lanes kept two vocabularies for one fact).
OBSERVABLE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:[./][A-Za-z0-9_]+){0,4}$")


def observable_key(name: Any) -> str:
    """The one canonical form for comparing two names of a reported fact.

    Defined here and used by `defaults()` and the coverage gate together, because a comparison that
    normalises on one side only is a second judge that disagrees with the first: `Arena/Snake.score`
    and `arena.snake.score` are one fact, and `score` twice must never read as two.
    """
    parts = [p.strip().lower() for p in str(name or "").replace("/", ".").split(".")]
    return ".".join(p for p in parts if p)

#: the bounds a document may not exceed. Each is a smell an author can lift in one edit, and each is
#: here because the alternative — an unbounded god-module — is what the loop ships when nobody says no.
MAX_STATE = 12
MAX_API = 24
#: The hard ceilings `validate` refuses past, deliberately above the gate thresholds above. The
#: split matters: `validate` decides *shape* (is this a document?), the review decides *judgement*
#: (is this buildable). Truncating a claim at MAX_STATE made `god-contract` unreachable — the
#: author could declare forty state values, sixteen would be believed silently, and the gate that
#: exists to refuse a whole game in one file would never see the forty. A bound is a bound; a
#: silent bound is a lie.
SANITY_STATE = 64
SANITY_API = 128
MAX_CONTRACTS = 40
MAX_SCENES = 24
MAX_AUTOLOADS = 8
MAX_PURPOSE_WORDS = 60
UNREACHABLE = ("photogrammetry", "mocap", "motion capture", "4k scan", "scanned asset",
               "ray tracing", "path tracing")


class ArchError(ValueError):
    """A document that cannot mean anything. Raise with the field named; never coerce."""

    def __init__(self, kind: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.hint = hint


# ----------------------------------------------------------------------- data
@dataclass
class Case:
    """One thing the module must survive, and the artefact that proves it survived it."""

    kind: str = "happy"
    when: str = ""
    then: str = ""
    oracle: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "when": self.when, "then": self.then, "oracle": self.oracle}


@dataclass
class Contract:
    """One module's contract with everybody else: what it exposes, what it needs, what it owns."""

    path: str = ""                                 # res://scripts/player.gd
    systems: list[str] = field(default_factory=list)
    purpose: str = ""
    extends: str = ""
    class_name: str = ""
    api: list[str] = field(default_factory=list)
    signals: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    forbidden_deps: list[str] = field(default_factory=list)
    owns_state: list[str] = field(default_factory=list)
    reports: list[str] = field(default_factory=list)     # observables it must GBSpec.report
    reads: list[str] = field(default_factory=list)       # res:///user:// things it consumes
    writes: list[str] = field(default_factory=list)      # things it persists
    handles: list[str] = field(default_factory=list)     # input actions it is the handler for
    cases: list[Case] = field(default_factory=list)
    verify: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "systems": list(self.systems), "purpose": self.purpose,
                "extends": self.extends, "class_name": self.class_name,
                "api": list(self.api), "signals": list(self.signals),
                "depends_on": list(self.depends_on),
                "forbidden_deps": list(self.forbidden_deps),
                "owns_state": list(self.owns_state), "reports": list(self.reports),
                "reads": list(self.reads), "writes": list(self.writes),
                "handles": list(self.handles),
                "cases": [c.as_dict() for c in self.cases], "verify": self.verify}


@dataclass
class SceneContract:
    """One scene: what it roots, which script drives it, which milestones it serves."""

    path: str = ""
    root: str = ""
    script: str = ""
    purpose: str = ""
    milestones: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "root": self.root, "script": self.script,
                "purpose": self.purpose, "milestones": list(self.milestones)}


@dataclass
class ReviewVerdict:
    """One gate's answer about the document — with the defects that produced it."""

    reviewer: str = ""
    verdict: str = UNEVIDENCED
    defects: list[str] = field(default_factory=list)
    checked: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {"reviewer": self.reviewer, "verdict": self.verdict,
                "defects": list(self.defects), "checked": self.checked}


@dataclass
class ReviewReport:
    """The four gates together. `ready` is all four `pass`; anything else is not ready."""

    fingerprint: str = ""
    plan_fingerprint: str = ""
    subject_fp: str = ""
    reviewer_role: str = ""
    verdicts: list[ReviewVerdict] = field(default_factory=list)
    ts: float = 0.0

    def verdict_for(self, reviewer: str) -> str:
        for v in self.verdicts:
            if v.reviewer == reviewer:
                return v.verdict
        return UNEVIDENCED

    @property
    def ready(self) -> bool:
        # Every gate must have spoken *and* passed. A missing verdict is not a pass: this is the
        # same fail-closed rule the reviewer's consent runs on (`factory.ReviewerConsentTests`) —
        # silence about the architecture must cost a re-draft, never ship a document unheard.
        if len(self.verdicts) != len(REVIEWERS):
            return False
        if {v.reviewer for v in self.verdicts} != set(REVIEWERS):
            return False
        return all(v.verdict == PASS for v in self.verdicts)

    @property
    def defects(self) -> list[str]:
        out: list[str] = []
        for v in self.verdicts:
            for d in v.defects:
                if d not in out:
                    out.append(d)
        return out

    def refusals(self) -> list[str]:
        """What the next draft must answer, in the order the reviewers wrote it."""
        return [f"[{v.reviewer}] {d}" for v in self.verdicts for d in v.defects]

    def summary(self) -> str:
        parts = [f"{v.reviewer}={v.verdict}" for v in self.verdicts] or ["(never reviewed)"]
        return "arch review " + " ".join(parts)

    def as_dict(self) -> dict[str, Any]:
        return {"fingerprint": self.fingerprint, "plan_fingerprint": self.plan_fingerprint,
                "subject_fp": self.subject_fp, "reviewer_role": self.reviewer_role,
                "verdicts": [v.as_dict() for v in self.verdicts], "ts": self.ts}

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> "ReviewReport":
        vs = [ReviewVerdict(reviewer=str(v.get("reviewer") or ""),
                            verdict=str(v.get("verdict") or UNEVIDENCED),
                            defects=[str(d) for d in (v.get("defects") or [])],
                            checked=int(v.get("checked") or 0))
              for v in (raw.get("verdicts") or []) if isinstance(v, dict)]
        return ReviewReport(fingerprint=str(raw.get("fingerprint") or ""),
                            plan_fingerprint=str(raw.get("plan_fingerprint") or ""),
                            subject_fp=str(raw.get("subject_fp") or ""),
                            reviewer_role=str(raw.get("reviewer_role") or ""),
                            verdicts=vs, ts=float(raw.get("ts") or 0.0))


@dataclass
class Architecture:
    """The document. `source` says who wrote it; `review` says whether it was ever passed."""

    title: str = ""
    summary: str = ""
    description: str = ""
    contracts: list[Contract] = field(default_factory=list)
    scenes: list[SceneContract] = field(default_factory=list)
    autoloads: dict[str, str] = field(default_factory=dict)
    input_map: dict[str, str] = field(default_factory=dict)      # action -> res://script
    state_owners: dict[str, str] = field(default_factory=dict)   # state -> res://script
    data_owners: dict[str, str] = field(default_factory=dict)    # saved thing -> res://script
    decisions: list[str] = field(default_factory=list)            # ADR ids this rests on
    retired: list[dict[str, Any]] = field(default_factory=list)   # lifted, with the reason — never deleted
    source: str = "model"                                         # model | default | file | amended
    problems: list[str] = field(default_factory=list)
    cost: dict[str, Any] = field(default_factory=dict)
    #: what the four reviews said about *this* fingerprint. Cleared by any edit: a review of other
    # bytes is history, not a forecast (the currency rule every other capture in this repo obeys).
    review: ReviewReport | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title, "summary": self.summary, "description": self.description,
            "contracts": [c.as_dict() for c in self.contracts],
            "scenes": [s.as_dict() for s in self.scenes],
            "autoloads": dict(self.autoloads), "input_map": dict(self.input_map),
            "state_owners": dict(self.state_owners), "data_owners": dict(self.data_owners),
            "decisions": list(self.decisions), "retired": list(self.retired),
        }

    def fingerprint(self) -> str:
        """Identity of the *document*, not of the file. `cost`/`source`/`problems` are excluded for
        the same reason `Plan.fingerprint()` excludes cost: re-asking costs different tokens, and a
        review must not go stale because of a meter reading."""
        blob = json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False,
                          separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]

    def contract(self, path: str) -> Contract | None:
        want = str(path or "").strip().replace("\\", "/")
        if not want:
            return None
        for c in self.contracts:
            if c.path == want:
                return c
        # An author writes `scripts/player.gd` far more often than `res://scripts/player.gd`, and a
        # refusal that turns on a missing prefix teaches nobody anything about the architecture.
        for c in self.contracts:
            if c.path == "res://" + want.lstrip("/") or c.path.endswith("/" + want):
                return c
        return None

    @property
    def paths(self) -> set[str]:
        return {c.path for c in self.contracts}

    def headline(self) -> list[str]:
        """The document in the lines an operator should see before a GPU starts burning."""
        ready = bool(self.review and self.review.ready)
        return [
            f"arch    {self.title or '(untitled)'} — {len(self.contracts)} module(s), "
            f"{len(self.scenes)} scene(s), {len(self.input_map)} action(s) mapped"[:150],
            f"who     {self._who()}"[:150],
            f"owner   {len(self.state_owners)} state value(s), each with exactly one writer"[:140],
            f"cases   {sum(len(c.cases) for c in self.contracts)} declared ("
            + ", ".join(f"{sum(1 for c in self.contracts for k in c.cases if k.kind == kind)} {kind}"
                       for kind in CASE_KINDS) + ")"[:150],
            f"adr     {len(self.decisions)} decision record(s) cited"[:140],
            f"status  {'READY — all four gates passed' if ready else 'NOT READY'} · "
            + (self.review.summary() if self.review else "arch review (never reviewed)")[:160],
        ]

    def _who(self) -> str:
        if self.source == "model":
            return "the model's own answer, kept only where four reviews could fail it"
        if self.source == "default":
            return ("NOBODY — this is the enforceable FALLBACK architecture; the refusals below say "
                    "why the model's answer was not used")
        if self.source == "amended":
            return "amended during implementation; the ledger names each change and its receipt"
        return "reused from `.gamebuilder/architecture.json` (this session's document)"

    def brief_block(self) -> list[str]:
        """The compact form every role is handed. Bytes here are paid by every session in the
        feature, so it is the contract that ships, not the prose (rule 15's shared-brief budget)."""
        ready = bool(self.review and self.review.ready)
        lines = [f"… the architecture this feature is written against (fingerprint "
                 f"{self.fingerprint()}, "
                 + ("reviewed and ready" if ready else
                    "NOT reviewed/ready — a gap in it is not licence to improvise; "
                    "`arch_status` lists the defects") + "):"]
        if self.summary:
            lines.append(f"«{self.summary}»")
        for c in self.contracts[:18]:
            bits = [c.path]
            if c.extends:
                bits.append(f"extends {c.extends}")
            if c.class_name:
                bits.append(f"class {c.class_name}")
            if c.api:
                bits.append("api " + ",".join(c.api[:6]))
            if c.signals:
                bits.append("signals " + ",".join(c.signals[:4]))
            if c.owns_state:
                bits.append("owns " + ",".join(c.owns_state[:6]))
            if c.depends_on:
                bits.append("needs " + ",".join(c.depends_on[:4]))
            if c.forbidden_deps:
                bits.append("MUST NOT use " + ",".join(c.forbidden_deps[:3]))
            lines.append("- " + " · ".join(bits))
            if c.verify:
                lines.append(f"  verify: {c.verify}")
            for case in c.cases[:3]:
                lines.append(f"  {case.kind}: {case.when[:70]} -> {case.then[:70]}")
        if len(self.contracts) > 18:
            lines.append(f"- …{len(self.contracts) - 18} more module(s): read "
                         "docs/ARCHITECTURE.md — do not guess an interface")
        if self.input_map:
            lines.append("- input handlers: " + ", ".join(
                f"{a}→{str(s).split('/')[-1]}" for a, s in list(self.input_map.items())[:10]))
        if self.retired:
            lines.append("- retired by amendment (do not resurrect silently): "
                         + " | ".join(f"{r.get('path')} because {str(r.get('why'))[:60]}"
                                      for r in self.retired[:3]))
        return lines[:70]


# ------------------------------------------------------------- construction
def _clean(text: Any, cap: int = 240) -> str:
    return " ".join(str(text if text is not None else "").split())[:cap]


def _strs(value: Any, cap: int, *, pattern: re.Pattern[str] | None = None,
          lower: bool = False, field_: str = "field", refuse_past: int | None = None,
          hint: str = "lowercase letters, digits and underscores, starting with a letter") -> list[str]:
    """A list of names, or a refusal naming the field and the shape that would have worked.

    A bare string where a list was meant is the single most common thing a model does with an array
    field, so it is read as one entry rather than refused: the alternative is a whole document
    dropped over a comma, which is the `assets.generate` lesson in `core/production.py`.

    `refuse_past` is the difference between a bound and a censor: past it the document is refused
    rather than quietly cut, because every caller of this function feeds something a gate later
    measures, and a truncated claim makes that gate decorative.
    """
    items: list[Any]
    if isinstance(value, list):
        items = list(value)
    elif value is None or isinstance(value, (dict, bool)):
        items = []
    else:
        items = [value]
    out: list[str] = []
    for it in items:
        s = _clean(it, 140)
        if not s:
            continue
        s = s.lower() if lower else s
        if pattern is not None and not pattern.match(s):
            raise ArchError("arch-invalid", f"{field_}: {s!r} is not a valid name", hint)
        if s not in out:
            out.append(s)
            if refuse_past is not None and len(out) > refuse_past:
                raise ArchError("arch-invalid",
                                f"{field_}: {len(out)} entries is past any sane document",
                                f"≤{refuse_past}; split the module rather than padding this one")
            if len(out) >= cap:
                break
    return out


def _path(value: Any, field_: str, *, scene: bool = False) -> str:
    s = _clean(value, 160).replace("\\", "/")
    if not s:
        raise ArchError("arch-invalid", f"{field_}: no path given",
                        "a project-relative engine path, e.g. res://scripts/player.gd")
    if s.startswith("/") or ".." in s.split("/") or "\x00" in s:
        raise ArchError("arch-invalid", f"{field_}: {s!r} traverses or escapes the project",
                        "the document describes files inside the project, nothing else")
    if not s.startswith("res://"):
        s = "res://" + s.lstrip("/")
    if scene:
        if not SCENE_RE.match(s):
            raise ArchError("arch-invalid", f"{field_}: {s!r} is not a res://….tscn path")
        return s
    if not RES_PATH_RE.match(s) or not s.endswith(".gd"):
        raise ArchError("arch-invalid", f"{field_}: {s!r} is not a res://….gd script",
                        "a module contract is about a script; scenes have their own section")
    return s


def _case(raw: Any, field_: str) -> Case:
    if not isinstance(raw, dict):
        raise ArchError("arch-invalid", f"{field_}: a case must be an object with "
                                        "kind/when/then/oracle")
    kind = _clean(raw.get("kind") or "happy", 12).lower()
    if kind not in CASE_KINDS:
        raise ArchError("arch-invalid", f"{field_}: case kind {kind!r} is not one of "
                                        f"{', '.join(CASE_KINDS)}",
                        "; ".join(f"{k} = {v}" for k, v in CASE_MEANING.items()))
    when = _clean(raw.get("when"), 200)
    then = _clean(raw.get("then"), 200)
    if not when or not then:
        raise ArchError("arch-invalid", f"{field_}: a case needs `when` (the situation) and "
                                        "`then` (what the game must do)",
                        "an undocumented recovery is a recovery nobody will ever check")
    return Case(kind=kind, when=when, then=then, oracle=_clean(raw.get("oracle"), 160))


def validate(raw: dict[str, Any], *, description: str = "", source: str = "model") -> Architecture:
    """Accept a document or refuse it, naming the field. Nothing is coerced into something plausible.

    `source` is stamped, not trusted: whoever wrote the document says who they were, and
    `headline()` prints it, so a run built on the fallback does not look like a designed one.
    """
    if not isinstance(raw, dict):
        raise ArchError("arch-invalid", "the architecture came back as something other than an "
                                        "object")

    def bad(field_: str, why: str, hint: str = "") -> ArchError:
        return ArchError("arch-invalid", f"{field_}: {why}",
                         hint or f"fix `{field_}` and ask again")

    title = _clean(raw.get("title"), 80)
    summary = _clean(raw.get("summary"), 300)
    if not title:
        raise bad("title", "the architecture has no title, so no role can tell which game these "
                           "modules belong to")
    if not summary:
        raise bad("summary", "nothing states how the game is put together, which is the one thing "
                             "this document is for")

    craw = raw.get("contracts")
    if not isinstance(craw, list) or not craw:
        raise bad("contracts", "no modules were declared — a game with no modules is not an "
                               "architecture, it is a hope")
    contracts: list[Contract] = []
    seen_paths: set[str] = set()
    for i, item in enumerate(craw[:MAX_CONTRACTS], start=1):
        if not isinstance(item, dict):
            raise bad(f"contracts[{i}]", "must be an object")
        path = _path(item.get("path"), f"contracts[{i}].path")
        if path in seen_paths:
            raise bad(f"contracts[{i}].path", f"{path} is declared twice",
                      "one contract per module — two answers about one module is how a refactor "
                      "leaves half of it dead")
        seen_paths.add(path)
        purpose = _clean(item.get("purpose"), 240)
        words = purpose.split()
        if len(words) < 3:
            raise bad(f"contracts[{i}].purpose", f"{purpose!r} does not say what the module is for",
                      "one sentence: what this module is responsible for, and who asks it")
        if len(words) > MAX_PURPOSE_WORDS:
            raise bad(f"contracts[{i}].purpose", "too long to be a purpose",
                      f"≤{MAX_PURPOSE_WORDS} words; the detail belongs in `api` and `cases`")
        c = Contract(
            path=path,
            systems=_strs(item.get("systems"), 8, field_=f"contracts[{i}].systems"),
            purpose=purpose,
            extends=_clean(item.get("extends"), 60),
            class_name=_clean(item.get("class_name"), 60),
            api=_strs(item.get("api"), SANITY_API, pattern=MEMBER_RE,
                      field_=f"contracts[{i}].api", refuse_past=SANITY_API,
                      hint="a member the file really defines — `setup`, `get_next_position`, "
                           "`_process`. Name the member, not the declaration: no `func`, no "
                           "parameter list, no return type"),
            signals=_strs(item.get("signals"), 12, pattern=MEMBER_RE,
                          field_=f"contracts[{i}].signals",
                          hint="a signal the file really emits — `score_changed`, `died`"),
            depends_on=_strs(item.get("depends_on"), 12, field_=f"contracts[{i}].depends_on"),
            forbidden_deps=_strs(item.get("forbidden_deps"), 8,
                                 field_=f"contracts[{i}].forbidden_deps"),
            owns_state=_strs(item.get("owns_state"), SANITY_STATE, pattern=MEMBER_RE,
                             field_=f"contracts[{i}].owns_state", refuse_past=SANITY_STATE,
                             hint="a value this module is the only writer of — `score`, `_lives`"),
            reports=_strs(item.get("reports"), 12, pattern=OBSERVABLE_RE,
                          field_=f"contracts[{i}].reports",
                          hint="a fact the game reports: `score`, `SnakeHead.position` or "
                               "`Arena/Snake/score` — the same names the invariant lane takes "
                               "as a rule subject"),
            reads=_strs(item.get("reads"), 8, field_=f"contracts[{i}].reads"),
            writes=_strs(item.get("writes"), 8, field_=f"contracts[{i}].writes"),
            handles=_strs(item.get("handles"), 12, pattern=ACTION_RE, lower=True,
                          field_=f"contracts[{i}].handles"),
            verify=_clean(item.get("verify"), 160),
        )
        cases = item.get("cases")
        if not isinstance(cases, list) or not cases:
            raise bad(f"contracts[{i}].cases",
                      "no cases were declared — a module with no stated behaviour has nothing that "
                      "can be wrong, which makes it a paragraph rather than a contract",
                      "at least the happy path, plus the edge/fault/race cases its own "
                      "reads/writes/state/handles imply")
        c.cases = [_case(cv, f"contracts[{i}].cases[{j}]")
                   for j, cv in enumerate(cases[:12]) if cv is not None]
        if not any(cv.kind == "happy" for cv in c.cases):
            raise bad(f"contracts[{i}].cases", "the sunny-day case is missing",
                      "say what happens when this module works, and what proves it")
        contracts.append(c)

    sraw = raw.get("scenes")
    if not isinstance(sraw, list) or not sraw:
        raise bad("scenes", "the game has no scene the player can be in",
                  "declare at least the scene the main loop runs in")
    scenes: list[SceneContract] = []
    for i, item in enumerate(sraw[:MAX_SCENES], start=1):
        if not isinstance(item, dict):
            raise bad(f"scenes[{i}]", "must be an object")
        scenes.append(SceneContract(
            path=_path(item.get("path"), f"scenes[{i}].path", scene=True),
            root=_clean(item.get("root"), 60),
            script=_clean(item.get("script"), 160).replace("\\", "/"),
            purpose=_clean(item.get("purpose"), 160),
            milestones=_strs(item.get("milestones"), 8, field_=f"scenes[{i}].milestones")))

    declared = {c.path for c in contracts}

    def resolved(values: Iterable[str], where: str) -> list[str]:
        return [_path(v, where) for v in values]

    araw = raw.get("autoloads") or {}
    if not isinstance(araw, dict):
        raise bad("autoloads", "must be an object of name → res:// script")
    autoloads: dict[str, str] = {}
    autoload_receipts: list[str] = []
    for name, target in list(araw.items())[:MAX_AUTOLOADS]:
        key = _clean(name, 40)
        if not AUTOLOAD_RE.match(key):
            raise bad(f"autoloads.{key or '?'}", "not an autoload name",
                      "letters, digits and underscore, starting with a letter")
        # An instrument's autoload is normalised to the file the install ships it at (rule 42), with a
        # receipt. Naming a location wrong is notation; refusing the document over it cost the live run
        # its whole architecture, because the model wrote `scripts/GBSpec.gd` for the recorder and every
        # draft died on "which has no contract" — a contract no session is permitted to write.
        fixed = _instrument_autoload(key, str(target or ""))
        if fixed and str(target) != fixed:
            autoload_receipts.append(
                f"autoload `{key}` pointed at {str(target)[:70]!r}: moved to {fixed}, the file the "
                f"install ships and `godot_cli_new_project` registers — no project module may own it "
                f"(the instrument gate refuses writing it), so it needs no contract and takes no owner")
            target = fixed
        autoloads[key] = _path(target, f"autoloads.{key}")

    iraw = raw.get("input_map") or {}
    if not isinstance(iraw, dict):
        raise bad("input_map", "must be an object of action → the res:// script that handles it")
    imap: dict[str, str] = {}
    for action, script in list(iraw.items())[:24]:
        a = _clean(action, 40).lower()
        if not ACTION_RE.match(a):
            raise bad(f"input_map.{action}", "not an input action name the engine could parse",
                      "lowercase letters, digits and underscores, starting with a letter")
        imap[a] = _path(script, f"input_map.{action}")

    oraw = raw.get("state_owners") or {}
    if not isinstance(oraw, dict):
        raise bad("state_owners", "must be an object of state name → the one script that writes it")
    owners: dict[str, str] = {}
    for state, script in list(oraw.items())[:64]:
        key = _clean(state, 40).lower()
        # The same vocabulary as `owns_state`, on purpose: the table and the module's own claim are
        # two spellings of one promise, and a pair where one side accepts `_score` and the other
        # refuses it is a document that can only be written wrong.
        if not MEMBER_RE.match(key):
            raise bad(f"state_owners.{state}", "not a state name",
                      "lowercase letters, digits and underscores — a leading `_` is allowed, "
                      "because so is `var _score`")
        owners[key] = _path(script, f"state_owners.{state}")

    draw = raw.get("data_owners") or {}
    if not isinstance(draw, dict):
        raise bad("data_owners", "must be an object of saved-thing → the script responsible for it")
    downers: dict[str, str] = {}
    for thing, script in list(draw.items())[:32]:
        key = _clean(thing, 60)
        if not key:
            raise bad("data_owners", "an empty saved-thing name")
        downers[key] = _path(script, f"data_owners.{thing}")

    arch = Architecture(title=title, summary=summary,
                        description=_clean(description, 300),
                        # Whoever produced the raw document may have left receipts on it (the fallback
                        # records what it had to derive); the validator's own (an instrument autoload
                        # moved) join them here, because this is the one place the document is built.
                        problems=_unique([str(x) for x in (raw.get("problems") or [])],
                                         autoload_receipts),
                        contracts=contracts, scenes=scenes, autoloads=autoloads,
                        input_map=imap, state_owners=owners, data_owners=downers,
                        decisions=_strs(raw.get("decisions"), 16, field_="decisions"),
                        retired=[r for r in (raw.get("retired") or []) if isinstance(r, dict)],
                        source=source)

    # ------------------------------------------------ the cross-field refusals
    # These are the checks that make it a *document* rather than a list: each is a pair of claims
    # that cannot both be true, caught when it is written instead of in a crash six sessions later.
    # Every message names the field and the fix, because the model reads a hint as an instruction
    # and will obey the first one it can actually act on.
    for c in contracts:
        for dep in c.depends_on + c.forbidden_deps:
            if dep not in declared:
                raise ArchError("arch-invalid",
                                f"{c.path}: depends on {dep}, which is not a declared module",
                                "declare it under `contracts`, or drop the edge — a dependency on "
                                "an undeclared module cannot be checked by anything")
        clash = sorted(set(c.depends_on) & set(c.forbidden_deps))
        if clash:
            raise ArchError("arch-invalid",
                            f"{c.path}: {', '.join(clash)} is both required and forbidden",
                            "a boundary that contradicts itself cannot fail, so it enforces nothing")
        if c.extends and c.extends not in ENGINE_BASES and \
                not any(k.class_name == c.extends for k in contracts):
            raise ArchError("arch-invalid",
                            f"{c.path}: extends {c.extends!r}, which is neither an engine class nor "
                            "a class_name this document declares",
                            "name the engine class, or declare the base module with that class_name")
    for table, field, template, hint in _ECHO_CLAIMS:
        values = owners if table == "state_owners" else imap
        for name, script in values.items():
            holder = next((c for c in contracts if c.path == script), None)
            if holder is None:
                raise ArchError("arch-invalid",
                                f"{table}.{name} points at {script}, which is not a declared module",
                                "declare the module under `contracts` — an owner with no contract is "
                                "a value nobody is answerable for")
            claimed = holder.owns_state if field == "owns_state" else holder.handles
            if name not in claimed:
                raise ArchError("arch-invalid", template.format(name=name, path=script), hint)
    # Two owners of one variable is the contradiction every other rule here exists to prevent, and
    # it is refused rather than warned about: the whole value of the document is that "who writes
    # score" has one answer.
    owners_per_state: dict[str, list[str]] = {}
    for c in contracts:
        for state in c.owns_state:
            owners_per_state.setdefault(state, []).append(c.path)
    dupes = {k: v for k, v in owners_per_state.items() if len(v) > 1}
    if dupes:
        state, scripts = next(iter(dupes.items()))
        raise ArchError("arch-invalid",
                        f"state_owners: {state} is owned by {', '.join(scripts)}",
                        "exactly one module writes a state value; the other must ask for it")
    for s in scenes:
        if s.script and s.script not in declared:
            raise ArchError("arch-invalid",
                            f"scene {s.path} is driven by {s.script}, which has no contract")
    for name, target in autoloads.items():
        if target in declared:
            continue
        # The install's own gauge is not the author's module: refusing the document for the absence of
        # a contract nobody is allowed to write was killing whole runs (`scripts/GBSpec.gd`).
        if _instrument_autoload(name, target) == target:
            continue
        raise ArchError("arch-invalid",
                        f"autoload {name} → {target}, which has no contract",
                        "declare the module under `contracts`, or point the autoload at the "
                        "install's own instrument (res://tools/gb_spec.gd) if this is the recorder")
    return arch


# ---------------------------------------------------------------------- review
@dataclass
class ReviewContext:
    """What the gates are allowed to look at. Everything here is an offline read."""

    scan: Any = None                                   # tools.godot_project.ProjectScan | None
    plan: Any = None                                   # core.production.Plan | None
    verify_tools: frozenset[str] = VERIFY_COMMANDS
    adr_titles: dict[str, str] = field(default_factory=dict)


def _oracle_ok(oracle: str, ctx: ReviewContext) -> bool:
    """Is this `oracle:` something a machine could actually run?

    Accepted shapes: a shipped tool name (with or without arguments), a `tests/*.gd` file, optionally
    `::test_name`, and a bare `godot …`/`make …` command. Anything else — "visually inspect", "the
    player will notice" — is not an oracle. A case with no oracle makes its gate `unevidenced`, which
    is not a pass (rule 21), and a case naming a *fake* tool is a defect, because it can never be
    run at all.
    """
    text = str(oracle or "").strip()
    if not text:
        return False
    head = text.split("(")[0].split()[0].strip("`").strip(",")
    if head in ctx.verify_tools or head in VERIFY_COMMANDS:
        return True
    if text.startswith("godot ") or text.startswith("make "):
        return True
    if ".gd::" in text or (text.startswith("tests/") and text.endswith(".gd")):
        return True
    return False


def _verdict(v: ReviewVerdict, unevidenced: bool = False) -> ReviewVerdict:
    """One place a verdict is decided. `fail` means something is wrong with the document;
    `unevidenced` means nobody could tell — neither is ready, and they are not the same message."""
    if v.defects:
        v.verdict = FAIL
    elif unevidenced or not v.checked:
        v.verdict = UNEVIDENCED
    else:
        v.verdict = PASS
    return v


def _r_coverage(arch: Architecture, ctx: ReviewContext) -> ReviewVerdict:
    """Gate 1 — nothing the plan promised is unowned."""
    v = ReviewVerdict(reviewer="coverage")
    defects: list[str] = []
    checks = 0
    plan, declared = ctx.plan, arch.paths

    # Falsy entries are dropped, not matched: `"" in key` is True, so one module that declared an empty
    # system silently "covered" every promise the design made and the gate passed on nothing.
    owned = {s for c in arch.contracts for s in c.systems if str(s).strip()}
    if plan is not None:
        tech = getattr(plan, "tech", None)
        for system in list(getattr(tech, "systems", []) or []):
            checks += 1
            key = " ".join(str(system).lower().split())
            if not any(key == o.lower() or key in o.lower() or o.lower() in key for o in owned):
                defects.append(f"system-unowned: the design's {str(system)!r} is implemented by no "
                               "module — name it in some module's `systems`, or the promise has no "
                               "owner and no gate can ever find somebody to blame for it")
        for action in list(getattr(tech, "input_actions", []) or []):
            checks += 1
            if str(action).lower() not in arch.input_map:
                defects.append(f"action-unhandled: {str(action)!r} is promised in the design and "
                               "mapped by no module in `input_map` — the player can do something "
                               "nobody is responsible for")
        for thing in list(getattr(tech, "data", []) or []):
            checks += 1
            low = str(thing).lower()
            if not any(low in k.lower() or k.lower() in low for k in arch.data_owners):
                defects.append(f"data-unowned: {str(thing)!r} is saved or loaded by the design and "
                               "nobody is responsible for it in `data_owners`")
        reporters = {observable_key(r) for c in arch.contracts for r in c.reports}
        from .invariants import reported_names as _reported
        for rule in list(getattr(plan, "invariants", []) or []):
            kind = str((rule or {}).get("kind") or "")
            # What this kind needs reported is the vocabulary's answer, not this gate's guess: an
            # `event_after_input` is reported through its `event`, a `conservation` through both sides,
            # an `input_mapped` not at all. Asking every kind for a `subject` refused rules the rule
            # lane had itself accepted, and called the author — who could not satisfy it — the defect.
            names = _reported(rule or {})
            if not names:
                # Either an offline kind (the scan reports it) or a rule whose author named nothing.
                # The first is nothing to check; the second cannot be reached from the design lane,
                # which requires the field, so it is only said when the rule *should* report something.
                from .invariants import REPORTED as _REPORTED
                if _REPORTED.get(kind):
                    checks += 1
                    defects.append(f"rule-nameless: the rule {kind} names nothing for the game to "
                                   "report, so it can never be measured — name the one fact it is about")
                continue
            for subject in names:
                checks += 1
                if observable_key(subject) not in reporters:
                    defects.append(f"rule-unreported: the rule {kind}({subject}) will never be "
                                   f"measured — no module lists {subject!r} in `reports`, so nothing "
                                   "reports it to the recorder node "
                                   f"({cf_report_hint(subject).split(': ', 1)[-1]})")
        served = {m.lower() for s in arch.scenes for m in s.milestones}
        for milestone in list(getattr(plan, "milestones", []) or []):
            checks += 1
            name = " ".join(str(getattr(milestone, "name", "") or "").lower().split())
            if not name:
                continue
            if not any(name == m or name in m or m in name for m in served):
                defects.append(f"milestone-unreachable: {getattr(milestone, 'name', '')!r} is served "
                               "by no declared scene — the plan's order and the module map have "
                               "diverged, and whichever one the roles obey, the other is fiction")
    else:
        # Not a defect the author can lift, and not a pass either: reviewed against nothing.
        v.checked = 1
        return _verdict(v, unevidenced=True)

    for s in arch.scenes:
        checks += 1
        if s.script and s.script not in declared:
            defects.append(f"scene-orphan: {s.path} is driven by {s.script}, which has no contract")
    for action, script in arch.input_map.items():
        checks += 1
        if script not in declared:
            defects.append(f"handler-undeclared: {action} → {script}, which has no contract")
    if ctx.scan is not None and getattr(ctx.scan, "ok", False):
        reachable = {s.script for s in arch.scenes} | set(arch.autoloads.values()) \
            | {dep for c in arch.contracts for dep in c.depends_on} | set(arch.input_map.values())
        for c in arch.contracts:
            checks += 1
            if c.path in ctx.scan.scripts and c.path not in reachable \
                    and not any(c.path in (o.depends_on or []) for o in arch.contracts):
                defects.append(f"module-unreachable: {c.path} is declared and no scene, autoload, "
                               "handler or dependency reaches it — dead code with a contract on it "
                               "is still dead code")
    v.defects, v.checked = defects, checks
    return _verdict(v)


def _r_enforceability(arch: Architecture, ctx: ReviewContext) -> ReviewVerdict:
    """Gate 2 — every line is something an instrument can fail."""
    v = ReviewVerdict(reviewer="enforceability")
    defects: list[str] = []
    checks = 0
    unevidenced = False
    for c in arch.contracts:
        checks += 1
        if not (c.api or c.signals or c.owns_state or c.reports):
            defects.append(f"contract-unenforceable: {c.path} exposes no api, no signal, no state "
                           "and no reported fact — nothing can ever be wrong about it, so it is a "
                           "paragraph; give it an interface or fold it into the module that owns the "
                           "behaviour")
        if not c.verify:
            defects.append(f"verify-missing: {c.path} names no command that decides whether it is "
                           "right — `godot_cli_validate`, `godot_cli_test`, one oracle per module")
        elif not _oracle_ok(c.verify, ctx):
            defects.append(f"verify-unknown: {c.path} says {c.verify!r}, which is neither a shipped "
                           "tool nor a tests/*.gd file — name an instrument that exists on this box")
        for case in c.cases:
            checks += 1
            if not case.oracle:
                unevidenced = True
            elif not _oracle_ok(case.oracle, ctx):
                defects.append(f"oracle-unknown: {c.path} · {case.kind} "
                               f"({case.when[:60]}) names {case.oracle!r}, which cannot be run — a "
                               "case with an unrunnable oracle is a wish with a citation")
    for s in arch.scenes:
        checks += 1
        if not s.root:
            defects.append(f"scene-root-unknown: {s.path} does not state its root node type, so no "
                           "gate can tell whether the scene on disk is the one claimed")
    v.defects, v.checked = defects, checks
    return _verdict(v, unevidenced=unevidenced)


def _cycle(contracts: list[Contract]) -> list[str] | None:
    """The first dependency cycle, by name — the same graph read `core/livelock.py` uses for a
    waiting cycle. Here the deadlock is in the module graph, and it is found before the build."""
    edges = {c.path: [d for d in c.depends_on if d != c.path] for c in contracts}
    state: dict[str, int] = {}                       # 0 = new, 1 = on the stack, 2 = done
    stack: list[str] = []

    def walk(node: str) -> list[str] | None:
        mark = state.get(node, 0)
        if mark == 1:
            return stack[stack.index(node):] + [node]
        if mark == 2:
            return None
        state[node] = 1
        stack.append(node)
        for nxt in edges.get(node, []):
            found = walk(nxt)
            if found:
                return found
        stack.pop()
        state[node] = 2
        return None

    for node in sorted(edges):
        found = walk(node)
        if found:
            return found
    return None


def _r_feasibility(arch: Architecture, ctx: ReviewContext) -> ReviewVerdict:
    """Gate 3 — buildable on this box, headless, with the lanes that ship."""
    v = ReviewVerdict(reviewer="feasibility")
    defects: list[str] = []
    checks = 0
    checks += 1
    cycle = _cycle(arch.contracts)
    if cycle:
        defects.append("dependency-cycle: " + " → ".join(p.split("/")[-1] for p in cycle)
                       + " — nobody can build, test or reason about this ring; break one edge, "
                         "usually by moving the shared state to the module that owns it")
    for c in arch.contracts:
        checks += 1
        if len(c.owns_state) > MAX_STATE or len(c.api) > MAX_API:
            defects.append(f"god-contract: {c.path} owns {len(c.owns_state)} state value(s) and "
                           f"exposes {len(c.api)} function(s) — that is not a module, it is the "
                           "whole game in one file; split it along the state it owns")
        low = (c.purpose + " " + arch.summary).lower()
        for word in UNREACHABLE:
            if word in low:
                defects.append(f"unreachable-promise: {c.path} promises {word!r}, which one GB10 "
                               "cannot produce (TODO.md) — design around it, do not plan on it")
        for dep in c.depends_on:
            checks += 1
            provider = arch.contract(dep)
            if provider is not None and c.path in provider.depends_on:
                defects.append(f"mutual-dependency: {c.path} and {dep} each need the other — the "
                               "engine loads one of them half-built; extract the shared piece into "
                               "the module that owns it")
    checks += 1
    if len(arch.autoloads) > MAX_AUTOLOADS:
        defects.append(f"autoload-inflation: {len(arch.autoloads)} autoloads is global-state "
                       f"spaghetti in another font; ≤{MAX_AUTOLOADS}, each one a service with a "
                       "documented interface")
    if ctx.scan is not None and getattr(ctx.scan, "ok", False) and getattr(ctx.scan, "has_project",
                                                                            False):
        for name, target in arch.autoloads.items():
            checks += 1
            if ctx.scan.autoloads.get(name) != target:
                defects.append(f"autoload-not-registered: {name} is in the document and "
                               "project.godot does not register it that way — write it with "
                               "godot_cli_project_setting and believe the read-back over the "
                               "intention")
    v.defects, v.checked = defects, checks
    return _verdict(v)


def _demands(c: Contract) -> list[tuple[str, str]]:
    """The cases this contract owes, derived from what *it* declared.

    This is the whole trick of gate 4, and the reason it is not rule 19's unclimbable wall: nobody
    is asked to have thought of everything, only to have covered what they themselves claimed to
    touch. `core/quality.py`'s `causal_claims_expected` gate obeys the same rule — an absence gates
    a promise, never a silence.
    """
    owed: list[tuple[str, str]] = []
    if c.reads or c.writes:
        owed.append(("fault", "the file/save/resource it reads is missing, empty or corrupt"))
    elif c.depends_on:
        owed.append(("fault", "a module it depends on returns nothing, or is not ready yet"))
    if c.handles:
        owed.append(("edge", "the action it handles is never pressed, is pressed twice, or is held"))
    if c.owns_state:
        owed.append(("race", "two writes to the same state in one frame, or a write while a signal "
                            "is in flight"))
    return owed


def _r_failure_paths(arch: Architecture, ctx: ReviewContext) -> ReviewVerdict:
    """Gate 4 — the unhappy path is designed too, and every case has a runnable oracle."""
    v = ReviewVerdict(reviewer="failure-paths")
    defects: list[str] = []
    checks = 0
    unevidenced = False
    for c in arch.contracts:
        checks += 1
        kinds = {case.kind for case in c.cases}
        for kind, why in _demands(c):
            checks += 1
            if kind not in kinds:
                defects.append(f"uncovered-{kind}: {c.path} declares "
                               + ("it reads or writes files" if kind == "fault" and (c.reads or c.writes)
                                  else "it depends on another module" if kind == "fault"
                                  else "it handles input" if kind == "edge"
                                  else "it owns state")
                               + f" and therefore owes a {kind!r} case: {why}")
        for case in c.cases:
            checks += 1
            if not case.oracle:
                unevidenced = True
    if not any(c.cases for c in arch.contracts):
        defects.append("no-cases: not one module states what it does when things go wrong")
    v.defects, v.checked = defects, checks
    return _verdict(v, unevidenced=unevidenced)


GATES: dict[str, Callable[[Architecture, ReviewContext], ReviewVerdict]] = {
    "coverage": _r_coverage,
    "enforceability": _r_enforceability,
    "feasibility": _r_feasibility,
    "failure-paths": _r_failure_paths,
}


def review(arch: Architecture, *, scan: Any = None, plan: Any = None,
           verify_tools: frozenset[str] | None = None,
           adr_titles: dict[str, str] | None = None, reviewer_role: str = "reviewer",
           subject_fp: str = "", clock: Callable[[], float] = time.time) -> ReviewReport:
    """The four gates, all of them, every time. Never raises; a gate that cannot tell says so.

    The report is stamped with the fingerprint of the document it was about **and** the bytes it was
    read against (`subject_fp`): a review of a different document or a different project is not a
    verdict with an asterisk, it is no verdict — which is why `ArchStore.save` clears a review whose
    fingerprint no longer matches rather than rendering it as a green tick.
    """
    ctx = ReviewContext(scan=scan, plan=plan,
                        verify_tools=verify_tools or VERIFY_COMMANDS,
                        adr_titles=adr_titles or {})
    verdicts: list[ReviewVerdict] = []
    for name in REVIEWERS:
        try:
            verdicts.append(GATES[name](arch, ctx))
        except Exception as exc:                                    # noqa: BLE001 - a gate may not crash the run
            # Instrumentation that cannot speak reports itself; a reviewer that dies must not be
            # read as a reviewer that agreed, and must not take the build down either.
            log.warning("architecture gate %s could not run: %s", name, exc, exc_info=True)
            verdicts.append(ReviewVerdict(reviewer=name, verdict=UNEVIDENCED,
                                          defects=[f"gate-fault: {name} could not run ({exc})"],
                                          checked=0))
    plan_fp = ""
    if plan is not None:
        try:
            plan_fp = str(plan.fingerprint())
        except Exception:                                           # noqa: BLE001
            plan_fp = ""
    return ReviewReport(fingerprint=arch.fingerprint(), plan_fingerprint=plan_fp,
                        subject_fp=subject_fp, reviewer_role=reviewer_role,
                        verdicts=verdicts, ts=clock())


# ---------------------------------------------------------------- amendments
@dataclass
class Amendment:
    """A proposed change to the document, made while the code was being written.

    The honest half of "the architecture may be enhanced during implementation" is that the loop
    must not be able to rewrite the document to match whatever it happened to type. So an amendment
    is data, it must be **triggered by a measurement**, and taking something away costs a named
    receipt — `Protocol`'s "may widen, may not weaken" rule applied to the module map.
    """

    why: str = ""
    actor: str = ""                                          # role name, or "supervisor"
    adds: list[dict[str, Any]] = field(default_factory=list)
    changes: list[dict[str, Any]] = field(default_factory=list)
    removes: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)        # drift rows / capture paths / captured errors
    feature: str = ""
    ts: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {"why": self.why, "actor": self.actor, "adds": list(self.adds),
                "changes": list(self.changes), "removes": list(self.removes),
                "evidence": list(self.evidence), "feature": self.feature, "ts": self.ts}


class AmendmentLedger:
    """`.gamebuilder/arch_amendments.jsonl` — bounded, one line per proposed amendment.

    Powers: record, refuse, count and notify. Non-powers: nothing here decides whether a feature
    ships, and no gate, bar, ledger or role scope reads this file (asserted by an import scan in
    tests/test_architecture_lane.py). Kubernetes' CrashLoopBackOff is the borrowed shape again:
    bounded repetition **plus** a persisted reason a person can read without a transcript.
    """

    def __init__(self, workspace: Path | str, *, clock: Callable[[], float] | None = None,
                 max_records: int = 200) -> None:
        self.ws = Path(workspace)
        self.path = self.ws / ".gamebuilder" / AMENDMENTS
        self._clock = clock or time.time
        self.max_records = max_records

    def append(self, amendment: Amendment, *, arch_fp: str, ready: bool,
               refusal: str = "") -> dict[str, Any]:
        row = amendment.as_dict()
        row["arch"] = arch_fp
        row["ready"] = bool(ready)
        row["refusal"] = refusal
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
            self._trim()
        except OSError as exc:                                 # noqa: BLE001 - a ledger never costs a feature
            log.warning("the amendment ledger could not be written: %s", exc)
        return row

    def _trim(self) -> None:
        try:
            lines = [l for l in self.path.read_text(encoding="utf-8").splitlines() if l.strip()]
        except OSError:
            return
        if len(lines) <= self.max_records:
            return
        dropped = len(lines) - self.max_records
        self.path.write_text("\n".join(lines[-self.max_records:]) + "\n", encoding="utf-8")
        # A silent deletion is a lie by omission (rule 27): say what the bound forgot.
        log.info("arch amendments: kept the newest %d record(s), dropped %d stale one(s)",
                 self.max_records, dropped)

    def for_feature(self, feature: str) -> list[dict[str, Any]]:
        if not feature or not self.path.is_file():
            return []
        out: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue                                        # a torn line is dropped, and counted
            if isinstance(row, dict) and str(row.get("feature") or "") == feature:
                out.append(row)
        return out


def drift(arch: Architecture, scan: Any) -> list[str]:
    """Where the code and the document disagree, as rows an author can act on. Offline, always.

    Kept apart from `review()` on purpose: this is a fact about bytes, that is a judgement about a
    document, and this repository has been bitten three times by growing a second implementation of
    one question. Each row doubles as an amendment's **receipt** — an amendment has to name one of
    these (or a captured artefact) before it may take something away.
    """
    rows: list[str] = []
    if scan is None:
        return rows
    if not getattr(scan, "has_project", False):
        # An instrument that could not read the project answers *unknown*, never "no drift": an
        # empty list read as "clean" is the confident zero this repository has been bitten by three
        # times, and this one would let an amendment cite nothing as if it were a measurement.
        return ["scan-unreadable: no project.godot could be read, so the drift between the document "
                "and the code is unknown — run godot_cli_new_project / check the project path; an "
                "unreadable project is not a clean one"]
    scripts = getattr(scan, "scripts", {}) or {}
    scenes = getattr(scan, "scenes", {}) or {}
    declared = arch.paths

    for c in arch.contracts:
        info = scripts.get(c.path)
        if info is None:
            rows.append(f"missing-script: {c.path} is in the document and not on disk")
            continue
        if c.class_name and str(getattr(info, "class_name", "")) != c.class_name:
            rows.append(f"class-name-drift: {c.path} declares class_name {c.class_name!r}, the file "
                        f"says {str(getattr(info, 'class_name', '') or '(nothing)')!r}")
        if c.extends and str(getattr(info, "extends", "")) != c.extends:
            rows.append(f"extends-drift: {c.path} declares extends {c.extends!r}, the file says "
                        f"{str(getattr(info, 'extends', '') or '(nothing)')!r}")
        have_funcs = set(getattr(info, "funcs", []) or [])
        gone = [f for f in c.api if f not in have_funcs]
        if gone:
            rows.append(f"api-drift: {c.path} promises {', '.join(gone[:6])}"
                        + (" …" if len(gone) > 6 else "")
                        + ", which the file does not define")
        have_signals = set(getattr(info, "signals", []) or [])
        lost = [s for s in c.signals if s not in have_signals]
        if lost:
            rows.append(f"signal-drift: {c.path} declares {', '.join(lost[:6])}, which the file "
                        "never emits")
        text = _script_text(scan, c.path)
        refs = set(getattr(info, "refs", []) or [])
        for dep in c.depends_on:
            if dep in refs or _mentions(text, dep):
                continue
            rows.append(f"dependency-absent: {c.path} declares it needs {dep}, and neither preloads, "
                        "loads nor names it")
        for dep in c.forbidden_deps:
            if dep in refs or _mentions(text, dep):
                rows.append(f"boundary-violated: {c.path} must not use {dep}, and "
                            + ("preloads/loads it" if dep in refs else "names it"))
    for c in arch.contracts:
        for state in c.owns_state:
            text = _script_text(scan, c.path)
            if c.path in scripts and text and not _writes(text, state):
                rows.append(f"state-unimplemented: {c.path} claims to own {state}, and the file "
                            "never declares it nor writes to it — an unowned value is a value two "
                            "modules will each write")
    for c in arch.contracts:
        for action in c.handles:
            text = _script_text(scan, c.path)
            if c.path in scripts and text and f'is_action_{action}' not in text \
                    and f'"{action}"' not in text and f"'{action}'" not in text:
                rows.append(f"handler-unimplemented: {c.path} claims to handle {action!r}, and the "
                            "file never asks the engine for it")
    # Undeclared files: the document is incomplete, which is its own kind of drift.
    for path in sorted(scripts):
        if path in declared:
            continue
        if _is_harness_file(path):
            continue
        rows.append(f"undeclared-script: {path} exists and no contract describes it — add it, or "
                    "delete it")
    for path in sorted(scenes):
        if path not in {s.path for s in arch.scenes}:
            rows.append(f"undeclared-scene: {path} exists and the document does not list it")
    for action in sorted(getattr(scan, "input_actions", {}) or {}):
        if action.lower() not in arch.input_map:
            rows.append(f"undeclared-action: [input] maps {action!r} and `input_map` says nobody "
                        "handles it")
    return rows


def _script_text(scan: Any, res_path: str) -> str:
    """The file's own text, for the two checks the scan does not precompute (action use, state use).

    Resolved through the **scan's own root** with the engine lane's own `res_to_path`, never through
    a caller-supplied path: this module must not be able to read outside the project it is
    describing, and an unreadable file returns \"\" — which every caller reads as *unknown*, never
    as evidence of absence. A gauge that cannot see must not accuse.
    """
    root = getattr(scan, "root", None)
    if root is None:
        return ""
    try:
        from ..tools.godot_project import res_to_path
        path = res_to_path(Path(root), res_path)
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except Exception:                                              # noqa: BLE001 - unreadable is unknown
        return ""


def _writes(text: str, state: str) -> bool:
    """Does this file actually own the value — declared, assigned, or assigned through self?

    A bare mention is not ownership: a script that only *reads* `score` in a label is not the
    module the document says writes it, and the whole value of the ownership table is that "who
    writes score" has one answer that the bytes corroborate.
    """
    name = re.escape(state)
    return bool(re.search(r"\b(?:var|@export)\s+" + name + r"\b", text)
                or re.search(r"\b(?:self\.)?" + name + r"\s*(?:=[^=]|\+=|-=|\*=)", text))


def _mentions(text: str, dep_res: str) -> bool:
    """Does this source name that module — by path, by file stem, or by its declared class?"""
    if not text or not dep_res:
        return False
    stem = dep_res.rsplit("/", 1)[-1]
    base = stem[:-3] if stem.endswith(".gd") else stem
    return bool(re.search(r"\b" + re.escape(base) + r"\b", text))


def _is_harness_file(res_path: str) -> bool:
    """The loop's own scratch, which is never the author's work (rule 19's `SCRATCH_FILES`)."""
    name = res_path.rsplit("/", 1)[-1]
    try:
        from ..tools.godot_project import SKIP_FILES
        return name in SKIP_FILES or res_path.startswith("res://tools/")
    except Exception:                                              # noqa: BLE001
        return name.startswith("gb_") and name.endswith("_gen.gd")


# ------------------------------------------------------------------ generation
#: strict json_schema for the design completion. Flat-scalar leaves everywhere, as in
#: `core/production.py`'s: the server needs a closed shape and a `null` union reads as an option to
#: omit the truth.
SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "summary", "contracts", "scenes", "autoloads", "input_map",
                 "state_owners", "data_owners"],
    "properties": {
        "title": {"type": "string"},
        "summary": {"type": "string"},
        "contracts": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["path", "purpose", "cases", "verify"],
            "properties": {
                "path": {"type": "string"}, "purpose": {"type": "string"},
                "systems": {"type": "array", "items": {"type": "string"}},
                "extends": {"type": "string"}, "class_name": {"type": "string"},
                "api": {"type": "array", "items": {"type": "string"}},
                "signals": {"type": "array", "items": {"type": "string"}},
                "depends_on": {"type": "array", "items": {"type": "string"}},
                "forbidden_deps": {"type": "array", "items": {"type": "string"}},
                "owns_state": {"type": "array", "items": {"type": "string"}},
                "reports": {"type": "array", "items": {"type": "string"}},
                "reads": {"type": "array", "items": {"type": "string"}},
                "writes": {"type": "array", "items": {"type": "string"}},
                "handles": {"type": "array", "items": {"type": "string"}},
                "verify": {"type": "string"},
                "cases": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["kind", "when", "then", "oracle"],
                    "properties": {"kind": {"type": "string", "enum": list(CASE_KINDS)},
                                   "when": {"type": "string"}, "then": {"type": "string"},
                                   "oracle": {"type": "string"}}}}}}},
        "scenes": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["path", "root", "script", "purpose", "milestones"],
            "properties": {"path": {"type": "string"}, "root": {"type": "string"},
                           "script": {"type": "string"}, "purpose": {"type": "string"},
                           "milestones": {"type": "array", "items": {"type": "string"}}}}},
        "autoloads": {"type": "object", "additionalProperties": {"type": "string"}},
        "input_map": {"type": "object", "additionalProperties": {"type": "string"}},
        "state_owners": {"type": "object", "additionalProperties": {"type": "string"}},
        "data_owners": {"type": "object", "additionalProperties": {"type": "string"}}}}

ASK_SYSTEM = (
    "You are the software architect of a one-node game studio, writing the architecture document "
    "the whole team will be held to before anybody writes a line of code.\n"
    "You are not writing an essay. Every line must be something a machine can fail: a module that "
    "exists at a res:// path, a function the file does define, a state value exactly one module "
    "writes, an input action the engine can parse, a case with an oracle that can be run. Anything "
    "you cannot picture an instrument checking must not be in the answer.\n"
    "Two modules writing one variable is a refusal, not a style choice. A module with no api, no "
    "signal and no state is a paragraph, not a contract. For each module you must state the "
    '"happy" case AND the unhappy ones: "edge" for empty/zero/never-pressed/held, "fault" for the '
    'thing it reads being missing, empty or corrupt, "race" for two writes in one frame — and every '
    'case names the oracle that proves it, because a design that only describes the sunny day has '
    'not designed the part that breaks. Answer with the requested JSON object and nothing else.'
)


#: One completion has to hold the *whole* contract: five modules with sixteen cases, oracles and
#: dependency edges is comfortably past the 4000 tokens the first default asked for, and the live
#: `snake_03122026` run (2026-12-03) answered a perfectly good `{"title": "Neon Grid Snake"…}` three
#: times over, cut each time mid-string, and all three drafts were filed as "prose, not JSON" — the
#: run shipped the fallback contract while the terminal said `READY — 4/4 gates`. The box is not
#: short of memory (DGX Spark, 121 GiB, 262k window); the cheap thing is a wrong verdict, not tokens.
#: `refine` doubles this on a truncation, bounded by `MAX_ASK_TOKENS`.
ASK_TOKENS = 16000
MAX_ASK_TOKENS = 64000


def _unique(*groups: Any) -> list[str]:
    """One fact, once, in first-seen order (rule 20).

    Two drafts can name the same refusal, and the fallback path joins the draft refusals to the
    fallback's own receipts — so `out.problems` used to carry `no model available to design the
    architecture with` twice for one dead client. `headline()` renders a *repeat* as `(×N)`, which only
    means something if the list underneath it says the fact once; a reader counting lines in
    `docs/ARCHITECTURE.md` must not count one blocker twice.
    """
    seen: dict[str, None] = {}
    for group in groups:
        for item in (group or []):
            text = str(item or "").strip()
            if text:
                seen.setdefault(text, None)
    return list(seen)


def ask(client: Any, *, description: str, plan: Any = None,
        prior_defects: list[str] | None = None, max_tokens: int = ASK_TOKENS,
        allowed: list[str] | None = None) -> tuple[Architecture | None, list[str], dict[str, Any]]:
    """One strict-schema completion that writes the document. `(arch, problems, cost)`.

    `prior_defects` is the whole of the re-draft loop: the reviewers' named defects, quoted back at
    the model so attempt two answers the four gates instead of re-rolling a paragraph and hoping.
    `arch` is None when there is nothing to believe — no client, a transport fault, prose. It is
    **never** a half-validated document: the loop believes whichever file it finds, so a document
    that cannot be enforced is worse than the default one.
    """
    if client is None or not hasattr(client, "complete"):
        return None, ["no model available to design the architecture with"], {}
    lines = ["Write the architecture for this game before any code exists.",
             f"\nWhat the operator asked for: {description!r}"]
    if plan is not None:
        tech = getattr(plan, "tech", None)
        lines += [f"\nThe production plan (already agreed — your document must own every line of "
                  f"it): title {getattr(plan, 'title', '')!r}",
                  "systems: " + ", ".join(list(getattr(tech, "systems", []) or [])),
                  "scenes: " + ", ".join(list(getattr(tech, "scenes", []) or [])),
                  "data: " + (", ".join(list(getattr(tech, "data", []) or [])) or "(none named)"),
                  "input actions: " + ", ".join(list(getattr(tech, "input_actions", []) or []))]
        rules = list(getattr(plan, "invariants", []) or [])
        if rules:
            # The brief must print the shape the field accepts. This line used to render each rule as
            # `monotonic(snake_length)` and tell the model to put it in `reports` — and `validate`
            # refused exactly that string, so an obedient author was executed by the gauge that read
            # its instructions (`monotonic(snake_length)` is the live run's own refusal). Rule 42's
            # lesson, one lane over: the teaching and the tool must agree, and here the tool is
            # `core/invariants.REPORTED`, so the brief renders through it.
            from .invariants import reported_names as _reported
            said = []
            for r in rules[:12]:
                names = _reported(r if isinstance(r, dict) else {})
                kind = str((r or {}).get("kind") or "?")
                names = ", ".join(names) if names else "(nothing — the offline scan checks this kind)"
                said.append(f"{kind} → reports {names}")
            lines.append("rules the game must obey — the module that reports each rule's fact lists "
                         "that fact, in this exact shape, in `reports` (a bare observable name like "
                         "`snake_length` or `SnakeHead.position` — never `monotonic(snake_length)`, "
                         "never a sentence): " + "; ".join(said))
        for i, m in enumerate(list(getattr(plan, "milestones", []) or [])[:8], 1):
            lines.append(f"milestone {i}: {getattr(m, 'name', '')} — "
                         f"{getattr(m, 'playable_claim', '')}")
    if prior_defects:
        lines.append("\nThe last draft was REFUSED by the four reviewers. Your answer must fix "
                     "these, and only these — do not re-litigate what they did not object to:")
        lines += [f"- {d}" for d in prior_defects[:30]]
    if allowed:
        lines.append("\nThe project's asset licences (borrow nothing outside this list): "
                     + ", ".join(allowed))
    lines += [
        "\nRules, each of which the reviewers will refuse a draft over:",
        "- `contracts[].path` is a res://….gd script; `systems` names which design systems it "
        "implements; `api`/`signals`/`owns_state` are the names the file really defines — write "
        "`_process`, not `func _process(delta: float) -> void` (Godot's own frame callbacks and "
        "private members start with an underscore, and the scanner reads them that way)",
        "- one owner per state value. If two modules want the same variable, one of them owns it "
        "and the other asks.",
        "- `depends_on` may only name other modules in this document, and `forbidden_deps` is a "
        "boundary you can point at — name the module that must not reach across a layer.",
        "- every module has `verify`: the one command that decides whether it is right — "
        "`godot_cli_validate`, `godot_cli_test`, or `tests/something.gd::test_something`. The "
        "enforceability reviewer refuses a module that names none, so write it in the first draft: "
        "it is a field of the module, not of its cases.",
        "- every module has `cases`: the `happy` one, plus `edge` for empty/never-pressed/max, "
        "`fault` for a missing or corrupt thing it reads, `race` for two writes in one frame — and "
        "every case names its `oracle`: a shipped tool (godot_cli_validate, godot_cli_test, "
        "godot_cli_spec, assets_audit…) or tests/something.gd::test_something.",
        "- `input_map` maps every action the design promises to the one script that asks the engine "
        "for it; `state_owners` and `data_owners` name one responsible script each. **The table and "
        "the module are one claim spelled twice:** if `input_map` names a module for `move_up`, that "
        "module's own `handles` must list `move_up` too, and the same for `state_owners` and "
        "`owns_state` — a document that says it in one place only is refused.",
        "- `extends` must be a Godot class or a `class_name` you declared here.",
    ]
    prompt = "\n".join(lines)
    t0 = time.time()
    try:
        # NOTE the `model=` that is *not* here, and the `thinking=False` that is: this is the exact
        # call shape `core/production.py::ask` paid for — `LLMClient.complete` has never taken a
        # model argument (one resident set of weights on this box), and a wrong kwarg becomes a
        # tidy "refused" line while every run silently builds on the fallback.
        res = client.complete(prompt, system=ASK_SYSTEM, thinking=False,
                              max_tokens=max_tokens,
                              extra={"response_format": {
                                  "type": "json_schema",
                                  "json_schema": {"name": "architecture",
                                                  "schema": SCHEMA, "strict": True}}})
    except Exception as exc:                                     # noqa: BLE001 - no answer is one answer
        return None, [f"the architecture call failed: {exc}"], {}
    usage = getattr(res, "usage", None)
    finish = str(getattr(res, "finish_reason", "") or "")
    cost = {"calls": 1, "model": str(getattr(res, "model", "") or ""),
            "tokens_in": int(getattr(usage, "prompt_tokens", 0) or 0),
            "tokens_out": int(getattr(usage, "completion_tokens", 0) or 0),
            "wall_s": round(time.time() - t0, 2), "truncated": finish == "length"}
    text = getattr(res, "text", "") or ""
    data = _extract(text)
    if not data:
        # Two different failures used to be one sentence, and the more expensive one wore the other's
        # clothes: an answer cut mid-JSON by the token cap is *not* prose, it is a document that got
        # refused for its binding rather than its content. It must name itself and its remedy (rule 20:
        # a diagnostic may be shortened, never silenced; rule 3: the hint names the fix).
        if finish == "length":
            return None, [f"the architecture hit its {max_tokens}-token cap mid-document "
                          f"({len(text)} chars produced, finish_reason=length) — it began as JSON "
                          f"and never closed: the next draft asks for a larger cap, this one is "
                          f"not evidence the model answers in prose"], cost
        return None, [f"the architecture came back as prose, not JSON: {text[:120]!r}"], cost
    problems: list[str] = []
    receipts: list[str] = []
    # The coverage gate's `system-unowned` used to be the most expensive refusal in the lane: the model
    # named its four systems in the plan, drew four modules that never echoed them, and three drafts
    # died on "name it in some module's `systems`" — a defect the author kept "fixing" by retyping a
    # sentence, while the loop already knew which system each module was for. The design's systems are
    # the plan's own list, so carrying them into the module that obviously implements them is notation
    # (rule 41), and where no module could implement one the harness adds the module the fallback would
    # have added (`defaults()` does exactly this for an undesigned game) — with a receipt either way.
    _carry_systems(data, plan, receipts)
    for _ in range(5):
        try:
            arch = validate(data, description=description, source="model")
            # The model's own document, kept — with every repair it needed printed in `problems`. The
            # alternative (return None on the first bad field) is what left a live run building on the
            # fallback because the model wrote `res://Main` instead of `res://Main.tscn`: the design
            # work survives the typo, the *uncheckable* claims still never get through, and a person can
            # read exactly what the harness changed on the model's behalf.
            arch.problems = list(receipts) + list(arch.problems or [])
            return arch, problems, cost
        except ArchError as exc:
            said = f"{exc.kind}: {exc}" + (f" — hint: {exc.hint}" if exc.hint else "")
            # The helpers blame a field by reading the *rendered* refusal, kind prefix included: `str(exc)`
            # alone carries "contracts[1].path: …" without it, and the first draft of this loop therefore
            # never matched, never repaired, and quietly confiscated the model's whole document — which
            # is precisely the failure this repair loop was written to end.
            blamed = f"{exc.kind}: {exc}"
            if _repair_field(data, blamed, receipts):
                problems.append(said)                       # said, then repaired: never silently
                continue
            if _drop_blamed(data, blamed, receipts):
                # Drop the item, keep the design (A-1's rule, one level up): a module that is wrong in
                # one of sixteen fields must not take the other fifteen with it. `coverage` will say
                # which system the surviving document no longer owns.
                problems.append(said)
                continue
            # Nothing here is a naming fact and nothing is a single list item: the document is refused,
            # and the reason goes to the artefact so the operator can see *why* the loop ends up on the
            # fallback rather than the draft the model proposed. Every defect the draft carried, not
            # just the one `validate` happened to reach — see `_further_defects`.
            return None, _further_defects(data, said, f"{exc.kind}: {exc}", description), cost
    return None, problems or ["the document could not be repaired within 4 attempts"], cost


def _neutralise(raw: dict[str, Any], message: str) -> bool:
    """Set one refused thing aside **in a scratch copy** so the next refusal can surface.

    Entry-level only, and deliberately so: popping a whole module would open a hole and then report
    the defects the hole caused — a defect the author never wrote must never reach their brief. A
    refusal about a `path`, an absent table entry or anything else this cannot lift ends the sweep
    where it stands, which costs one unreported defect and buys the honesty of every reported one.
    """
    if _carry_claim(raw, message, []):
        return True
    hit = _blamed(raw, message)
    if hit is not None:
        key, idx, field = hit
        items = raw.get(key)
        if not isinstance(items, list) or idx >= len(items) or not isinstance(items[idx], dict):
            return False
        value = items[idx].get(field)
        quoted = re.search(r"'([^']*)'", message or "")
        if not isinstance(value, list) or not quoted:
            return False                        # a scalar/path refusal: lifting it means deleting a module
        want = quoted.group(1)
        rest = [v for v in value if str(v).strip() != want]
        if len(rest) == len(value):
            return False
        items[idx][field] = rest
        return True
    for table in ("input_map", "state_owners", "data_owners", "autoloads"):
        m = re.match(r"^\s*arch-invalid:\s*" + table + r"\.(?P<name>[^ ]+)", message or "")
        if m and isinstance(raw.get(table), dict) and m.group("name") in raw[table]:
            del raw[table][m.group("name")]
            return True
    return False


def _further_defects(raw: dict[str, Any], first_said: str, first_raw: str,
                     description: str, *, bound: int = 6) -> list[str]:
    """Every refusal this draft carries — not only the first one the validator happened to reach.

    `validate` is a judge and stops at the first offence, which is right for a verdict and wrong for
    a brief. On `snake_03122026` the loop spent three drafts and 214 s learning three defects one at
    a time: draft 1 died on `reports`, was therefore never asked about `input_map`, and draft 2 —
    told only about `reports`, which it fixed — died on `input_map`. With N defect classes and
    `arch_review_rounds` N, an answer-at-a-time lane cannot converge; it can only run out of drafts
    and fall back. Enumeration is free here (offline, no engine, no GPU seat, no completion), so the
    sweep neutralises each found defect in a scratch copy and asks again. The scratch is never
    believed — it exists to name what the same bytes *also* got wrong.
    """
    out = [first_said]
    try:
        scratch = copy.deepcopy(raw)
    except Exception:                                          # noqa: BLE001 - a sweep, not a fault line
        return out
    if not _neutralise(scratch, first_raw):
        return out
    seen = {first_said}
    for _ in range(max(0, int(bound))):
        try:
            validate(scratch, description=description, source="model")
            break
        except ArchError as exc:
            said = f"{exc.kind}: {exc}" + (f" — hint: {exc.hint}" if exc.hint else "")
            if said in seen or not _neutralise(scratch, f"{exc.kind}: {exc}"):
                break
            seen.add(said)
            out.append(said)
    return out


def _extract(text: str) -> dict[str, Any] | None:
    """Pull the object out of a fenced, prefixed or trailed answer."""
    if not text:
        return None
    for chunk in reversed(text.split("```")):
        c = chunk.strip()
        if c.startswith("{"):
            try:
                got = json.loads(c)
                if isinstance(got, dict):
                    return got
            except Exception:                                     # noqa: BLE001
                continue
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            got = json.loads(text[start:end + 1])
            return got if isinstance(got, dict) else None
        except Exception:                                         # noqa: BLE001
            return None
    return None


def _blamed(raw: dict[str, Any], message: str) -> tuple[str, int, str] | None:
    """Which list item the refusal is actually about: `(key, index, field)`.

    The index in the message is *not* trusted on its own. `validate` reports the position it reached
    after its own normalisation, and the first version of this repair loop cheerfully "fixed"
    `contracts[2]` — the input map — because the refusal had been about the module the model had
    mis-named at some other index: the document was then refused again, four times, and the loop ended
    on the fallback while the log claimed the repair had run. So the quoted value is the address and the
    index is the hint.
    """
    m = re.match(r"^\s*arch-invalid:\s*(scenes|contracts)\[(\d+)\](?:\.([a-z_]+))?", message or "")
    if not m:
        return None
    key, idx, field = m.group(1), int(m.group(2)), (m.group(3) or "path")
    items = raw.get(key)
    if not isinstance(items, list):
        return None
    quoted = re.search(r"'([^']*)'", message or "")
    if quoted:
        want = quoted.group(1)
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            have = item.get(field, "")
            if isinstance(have, list):
                # A list field (`api`, `signals`, `reports`) is blamed by *entry*, so the entry is the
                # address. Matching only `str(have)` would never hit, the index would be believed, and
                # the repair would edit whichever item `validate` happened to have numbered — the
                # off-by-one this function's own docstring warns about, arriving from the other side.
                if any(str(x).strip() == want for x in have):
                    return key, i, field
                continue
            have = str(have)
            # The validator speaks in normalised paths (`_path` prefixes `res://` before it refuses), the
            # author speaks in whatever they typed — `'scripts/player'` in the document and
            # `'res://scripts/player'` in the message are the same line. Matching only the exact string
            # aimed the repair at an innocent item, which repaired nothing, and the loop then refused the
            # model's document four times over while the receipt claimed a fix had been made.
            for cand in (have, have.lstrip("/"), f"res://{have.lstrip('/')}",
                         have.replace("res://", "") if have.startswith("res://") else have):
                if cand == want:
                    return key, i, field
    return (key, idx, field) if idx < len(items) else None


def _rewrite_path_refs(raw: dict[str, Any], old: str, new: str) -> int:
    """Move a repaired module path through the rest of the document, or the repair breaks the document.

    Renaming `scripts/player` → `res://scripts/player.gd` while `state_owners`, `input_map`,
    `depends_on` and the scenes still point at the old spelling produces a contract that is *worse* than
    the one that was refused: it now contradicts itself, and the consistency check (rightly) refuses it.
    The engine has one name for one file, so the harness moves the name it changed — it does not choose
    owners, dependencies or handlers, which are the parts only an instrument may decide.
    """
    def norm(v: str) -> str:
        v = str(v or "").strip().replace("\\", "/")
        return v if v.startswith("res://") else "res://" + v.lstrip("/")

    old_n, new_n, moved = norm(old), norm(new), 0
    if old_n == new_n:
        return 0

    def sub(v):
        nonlocal moved
        if isinstance(v, str) and norm(v) == old_n:
            moved += 1
            return new
        return v

    for key in ("state_owners", "data_owners", "input_map", "autoloads"):
        block = raw.get(key)
        if isinstance(block, dict):
            for k in list(block):
                block[k] = sub(block[k])
    for c in raw.get("contracts") or []:
        if not isinstance(c, dict):
            continue
        for key in ("depends_on", "forbidden_deps", "reads", "writes"):
            if isinstance(c.get(key), list):
                c[key] = [sub(x) for x in c[key]]
    for sc in raw.get("scenes") or []:
        if isinstance(sc, dict) and "script" in sc:
            sc["script"] = sub(sc["script"])
    return moved


#: The autoloads the **install** owns. A design may name `GBSpec` (the fact recorder, rule 42) or
#: `GBFeel`; it may not own them — writing `tools/gb_spec.gd` is refused by the instrument gate, so a
#: contract for one would describe a file the author is forbidden to create, and the four gates would
#: refuse the document for something no session can lift. That is exactly what happened on
#: `Workspace/snake_03122026`: the model declared `GBSpec → res://scripts/GBSpec.gd`, `validate`
#: answered "which has no contract", all three drafts died, and the run built a game against no
#: architecture at all while printing `NOT ready after 3 draft(s)`.
#:
#: The answer is not a special case in prose, it is the install's own file list: `gb_spec.gd` →
#: `GBSpec`, `gb_feel.gd` → `GBFeel`, read from the shipped template directory through
#: `godot_cli.shipped_instruments()` so a template added to the install is recognised here in the same
#: commit and there is no second list to forget.
def _instrument_autoload(name: str, target: str) -> str:
    """The install's own path for an instrument autoload, or "" when this is somebody's module.

    The name and the file are matched on the same normalised key (case, underscores and separators
    stripped), which is how `GBSpec`, `GB_Spec`, `gbspec.gd` and `GBSpec.gd` all land on
    `res://tools/gb_spec.gd`. Nothing is invented: the path returned is the one the scaffold installs
    the file at and registers the autoload under, so a repaired entry is a claim the box can check.
    """
    want = "".join(ch for ch in str(name or "").lower() if ch.isalnum())
    tgt = str(target or "").replace("\\", "/").lower()
    stem = tgt.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    stem_key = "".join(ch for ch in stem if ch.isalnum())
    if not want and not stem_key:
        return ""
    try:
        from ..tools.godot_cli import shipped_instruments
        files = sorted(shipped_instruments())
    except Exception:                                       # noqa: BLE001 - a broken install says so
        return ""
    for fname in files:
        base = fname[:-3] if fname.endswith(".gd") else fname
        key = "".join(ch for ch in base if ch.isalnum())
        if not key.startswith("gb"):
            continue
        if (want and want == key) or (stem_key and stem_key == key):
            return f"res://tools/{fname}"
    return ""


def _system_covers(declared: list[str], system: str) -> bool:
    """Does one of these declared `systems` answer for that design system?

    The one matching rule the coverage gate and this repair share (one judge, one spelling): token
    collapse, then substring either way, so `Grid & Movement Core` and `grid movement` are one thing
    and `Audio` is not `Score`.
    """
    key = " ".join(str(system).lower().split())
    if not key:
        return True
    for o in declared:
        have = " ".join(str(o).lower().split())
        if not have:
            continue
        if key == have or key in have or have in key:
            return True
    return False


def _carry_systems(raw: dict[str, Any], plan: Any, receipts: list[str]) -> None:
    """Give every system the design promised an owner, instead of refusing the draft for not having one.

    `system-unowned` was the most expensive refusal in this lane on the live run: the model wrote four
    contracts, never echoed the plan's `systems` list into them, and all three drafts died while the
    terminal printed the same four sentences. The loop already *knows* the answers — the plan named
    the systems, the modules name themselves — so this is a carry, not a choice: a system whose words
    already appear in a module's path, class name or purpose is assigned to that module; a system
    nothing resembles gets the module `defaults()` would have written for it. Both cases leave a receipt
    in `problems` and reach `docs/ARCHITECTURE.md`, because a silent normalisation is the coercion this
    repository refuses everywhere else.
    """
    tech = getattr(plan, "tech", None)
    wanted = [str(x) for x in (list(getattr(tech, "systems", []) or []) if tech is not None else [])]
    wanted = [w for w in wanted if w.strip()]
    contracts = raw.get("contracts")
    if not wanted or not isinstance(contracts, list) or not contracts:
        return
    declared = [str(x) for c in contracts if isinstance(c, dict)
                for x in (c.get("systems") or [])]

    def tokens(text: str) -> set[str]:
        return {t for t in re.findall(r"[a-z0-9]{3,}", str(text or "").lower())}

    for system in wanted[:12]:
        if _system_covers(declared, system):
            continue
        st = tokens(system)
        best, best_score = None, 0
        for c in contracts:
            if not isinstance(c, dict):
                continue
            ct = tokens(" ".join([str(c.get("path") or ""), str(c.get("class_name") or ""),
                                  str(c.get("purpose") or ""),
                                  " ".join(str(x) for x in (c.get("owns_state") or [])),
                                  " ".join(str(x) for x in (c.get("api") or []))]))
            score = len(st & ct)
            if score > best_score:
                best, best_score = c, score
        if best is not None and best_score >= 1:
            got = best.get("systems")
            best["systems"] = ([x for x in got if isinstance(x, str)] if isinstance(got, list) else [])
            if system not in best["systems"]:
                best["systems"].append(system)
            receipts.append(
                f"the design's {system!r} had no owner: carried onto {best.get('path')} (the module "
                f"whose own name, purpose or state already speaks it) — the coverage gate refuses a "
                f"promise with nobody to blame for it, and the promise was the design's, not ours")
        else:
            slug = _slug_name(system, f"system{len(contracts) + 1}")
            path = f"res://scripts/{slug}.gd"
            contracts.append({
                "path": path, "systems": [system],
                "purpose": (f"Implements {system}: holds its state and answers to the scene that "
                            f"owns it, so nobody else writes those values."),
                "extends": "Node",
                "class_name": "".join(x.capitalize() for x in slug.split("_")) + "Module",
                "api": ["setup", "reset", "process"], "signals": [], "depends_on": [],
                "forbidden_deps": [], "owns_state": [slug], "reports": [], "reads": [],
                "writes": [], "handles": [],
                "cases": [
                    {"kind": "happy", "when": f"{system} is set up and driven for 60 frames",
                     "then": "it reports its own values and no error is printed",
                     "oracle": "godot_cli_test"},
                    {"kind": "edge", "when": f"{system} is asked to act on empty state (zero, one, max)",
                     "then": "it does nothing harmful and reports the same value back",
                     "oracle": "godot_cli_test"},
                    {"kind": "race", "when": f"{system} receives two writes in the same frame",
                     "then": "the last write wins and the value is never read mid-update",
                     "oracle": "godot_cli_test"},
                ],
                "verify": "godot_cli_test",
            })
            receipts.append(
                f"the design's {system!r} was implemented by no module and nothing in the document "
                f"resembled it, so the harness added {path} (the same module shape the enforceable "
                f"fallback writes for an undesigned system) — review it, or amend it with the "
                f"measurement that says it should not exist")
        declared.append(system)


#: Where the whole text of a cut refusal lives. Said on every cut, because a drop that names no
#: remedy is a `…` with a number on it (rule 20), and because the refused drafts are never stored
#: anywhere else — the document on disk is the one that survived.
WHERE_FULL_TEXT = "docs/ARCHITECTURE.md"


#: The two tables that name an owner, and the module field that must echo the same claim. The
#: table (`state_owners`, `input_map`) is the authority — it is what `coverage` and the engine's own
#: `[input]` section are read against — and the module's list is its echo.
#:
#: The messages are constants rather than literals because `_carry_claim` **matches** them to repair
#: them: a reworded refusal that the repair no longer recognises silently restores the bug where one
#: missing echo confiscated the whole architecture. The live run died exactly that way — the model
#: wrote `input_map.move_up → res://scripts/input_handler.gd` (the true claim, in the authoritative
#: field), the handler's `handles` did not repeat it, and the document was refused outright even
#: though the refusal's own hint said what to do.
_ECHO_CLAIMS: tuple[tuple[str, str, str, str], ...] = (
    ("state_owners", "owns_state",
     "state_owners.{name} says {path} writes it and that module's own contract does not",
     "list it in `owns_state` — two answers about who writes a variable is how a score gets clobbered"),
    ("input_map", "handles",
     "input_map.{name} says {path} handles it and that module does not claim to",
     "list the action in that module's `handles`"),
)


def _echo_matcher(template: str) -> re.Pattern[str]:
    """A matcher derived from the refusal's own wording, so the check and its repair cannot drift."""
    parts: list[str] = []
    for chunk in re.split(r"(\{(?:name|path)\})", template):
        hole = re.fullmatch(r"\{(name|path)\}", chunk)
        parts.append(f"(?P<{hole.group(1)}>[^ ]+)" if hole else re.escape(chunk))
    return re.compile("".join(parts))


def _same_script(left: Any, right: Any) -> bool:
    """`scripts/player.gd`, `res://scripts/player.gd`, `res://scripts/player` — one file.

    The refusal quotes the *normalised* path `validate` reached; the document holds whatever the
    author typed. Comparing the raw strings aimed the carry at no module at all — the same off-by-one
    class `_blamed` documents from the other side.
    """
    def norm(value: Any) -> str:
        text = str(value or "").strip().replace("\\", "/")
        fixed, _rec = _script_path(text)
        return (fixed or text).lower()
    return bool(left) and bool(right) and norm(left) == norm(right)


def _carry_claim(raw: dict[str, Any], message: str, receipts: list[str]) -> bool:
    """Copy a claim the document already made into the field that forgot to repeat it.

    Not an invention: the author named the owner in the authoritative table, and the module's own
    list is that same claim's second spelling. The lane's precedent is `_rewrite_path_refs` — “a
    half-renamed contract contradicts itself worse than the refused one did”. Filling the echo is
    also the *stricter* direction: `failure-paths` demands a same-frame case from a module that owns
    state, so carrying a claim adds an obligation rather than removing one.

    It refuses to act when the table names a module that is not declared at all — that is a claim
    about a file nobody wrote, and it stays a refusal.
    """
    for table, field, template, _hint in _ECHO_CLAIMS:
        m = _echo_matcher(template).search(message or "")
        if not m:
            continue
        name, path = m.group("name"), m.group("path")
        # The table entry itself must be the one the refusal quoted, or the carry would be answering
        # a different line than the one that was refused.
        if not any(str(k).strip().lower() == name.lower() and _same_script(v, path)
                   for k, v in (raw.get(table) or {}).items()):
            return False
        target = next((c for c in raw.get("contracts") or [] if isinstance(c, dict)
                       and _same_script(c.get("path"), path)), None)
        if target is None:
            return False
        values = target.get(field)
        items = list(values) if isinstance(values, list) else (
            [values] if values not in (None, "", {}, []) else [])
        have = {str(v).strip().lower() for v in items}
        # Everything this table assigns to this module, not just the blamed entry: a model that
        # forgets one action forgets all six, and `_ask`'s repair budget is five rounds — a one-at-a-
        # time carry would run out on the author's bookkeeping and refuse the design (the same lesson
        # `_repair_member` learned with signatures).
        missing = [str(k).strip() for k, v in (raw.get(table) or {}).items()
                   if _same_script(v, path) and str(k).strip().lower() not in have]
        if not missing:
            return False                        # already claimed: this refusal is about something else
        items.extend(missing)
        target[field] = items
        said = ", ".join(f"`{x}`" for x in missing[:8]) + (" …" if len(missing) > 8 else "")
        receipts.append(
            f"{table} already said {path} {(('writes ' if field == 'owns_state' else 'handles ') + said)} "
            f"and the module's own `{field}` did not repeat it; the contract says it once now, in both "
            "places — the owner was the author's choice, not the harness's")
        return True
    return False


def _repair_field(raw: dict[str, Any], message: str, receipts: list[str]) -> bool:
    """Fix the ONE field a refusal blamed, when the fix is a naming fact and not a claim.

    This is where the model gets the benefit of the doubt, and the doubt is bounded by arithmetic
    rather than taste: Godot opens `Main.tscn` and nothing else, a script lives at `….gd`, and a
    `res://` prefix is how the engine names a file inside the project. A model that writes
    `{"path": "scripts/player"}` has said the true thing in the editor's dialect, and confiscating a
    whole architecture over the missing `.gd` is how a review lane ends up building on a fallback
    nobody designed — which is what happened on the live run (`scenes[1].path: 'res://Main'`).

    Nothing about the *game* is ever filled in here: no system, owner, case, budget or boundary is
    invented. Those are the parts only an instrument can fail, and an uncheckable claim stays refused.
    The one exception is `_carry_claim`, which copies a claim the document has already made in its
    authoritative table into the echo field that forgot it — copying the author's own words is a
    naming fact; leaving the two halves disagreeing is the refusal that costs a run its design.
    Every repair is returned as a receipt that travels into the document's `problems`.
    """
    if _carry_claim(raw, message, receipts):
        return True
    hit = _blamed(raw, message)
    if hit is None:
        return False
    key, idx, field = hit
    items = raw.get(key)
    if not isinstance(items, list) or idx >= len(items) or not isinstance(items[idx], dict):
        return False
    item = items[idx]
    current = str(item.get(field) or "")
    if field in ("api", "signals"):
        return _repair_member(item, field, receipts)
    if field == "reports":
        return _repair_reported(item, receipts)
    if field != "path":
        return False
    if key == "scenes":
        fixed, rec = _scene_path(current)
        if fixed is None or fixed == current:
            return False                                # see the script branch: no-op repairs are refusals
        item["path"] = fixed
        receipts.append(rec or f"the scene path {current!r} was written as {fixed!r}")
        return True
    fixed, rec = _script_path(current)
    if fixed is None or fixed == current:
        return False                                    # a "repair" that changes nothing is a refusal
    item["path"] = fixed
    moved = _rewrite_path_refs(raw, current, fixed)
    receipts.append(rec or f"the script path {current!r} was written as {fixed!r}")
    if moved:
        receipts.append(f"and {moved} reference(s) to it moved with the name (one module, one name — "
                        "owners, dependencies and handlers were not chosen by the harness)")
    return True


#: What a model puts in front of a member name when it writes an interface out the way the editor
#: shows it: decorators, `static`, `func`, `signal`.
_MEMBER_PREFIX = re.compile(r"^(?:(?:@[\w.]+|\s)+)*(?:static\s+)?(?:func|signal)\s+", re.I)

#: …and what it puts *around* a reported fact when it copies a rule across instead of naming the
#: thing the rule is about: `monotonic(snake_length)`. The live run's own refusal, and the reason it
#: wrote it that way is the lane's own brief (see `ask`), which used to render the rules exactly so.
_RULE_SHAPE = re.compile(r"^(?P<kind>[A-Za-z][A-Za-z0-9_]*)\((?P<what>[^()]*)\)$")


def _rule_reports(what: Any) -> list[str] | None:
    """`monotonic(snake_length)` → [`snake_length`], read through the rule lane's own vocabulary.

    This is a naming fact, not a guess about the game: `core/invariants.REPORTED` is the single table
    of what each kind obliges somebody to report, so taking the parenthesised argument of a rule the
    design already registered is the same reading the coverage gate and the fallback's reporter
    staffing already do. A kind that reports nothing (`input_mapped`, `nodes_exist`), a rule whose
    inside names two sides, or a head that is not a rule kind at all returns None — that is a claim,
    and claims are refused, not repaired.
    """
    from .invariants import REPORTED                     # one vocabulary, imported lazily

    m = _RULE_SHAPE.match(str(what or "").strip())
    if not m:
        return None
    kind = m.group("kind").strip().lower()
    inner = m.group("what").strip()
    if kind not in REPORTED or not inner or "," in inner or not OBSERVABLE_RE.match(inner):
        return None
    return [inner]


def _repair_reported(item: dict[str, Any], receipts: list[str]) -> bool:
    """Repair the `reports` entries that are a rule spelled instead of the fact the rule needs.

    The contract asks for an *observable* — the name `core/counterfactual.py`'s matcher and
    `core/invariants.py`'s subjects already agree on — and a model that was just told "the module that
    reports each rule's subject must list it in `reports`" answers with the rule. Stripping the rule
    to its subject changes no claim (the instrument reads the same name either way), so it is a
    receipt; a reports entry that is prose (`the score over time`) still dies, because nothing can
    say what that instrument would have looked at.
    """
    values = item.get("reports")
    if not isinstance(values, list):
        return False
    fixes: list[tuple[int, str, str]] = []
    seen = {observable_key(v) for v in values if OBSERVABLE_RE.match(str(v or "").strip())}
    for i, value in enumerate(values):
        text = str(value or "").strip()
        if not text or OBSERVABLE_RE.match(text):
            continue
        got = _rule_reports(text)
        if not got or observable_key(got[0]) == observable_key(text):
            return False                        # not a rule spelled out: this entry is a claim
        fixes.append((i, got[0],
                      f"the reported fact {text!r} was written as the rule; the invariant lane reads "
                      f"that rule's subject, so the contract names `{got[0]}` — the claim is the "
                      "rule's, the name the instrument reads is the subject's"))
    if not fixes:
        return False
    for i, fixed, receipt in reversed(fixes):
        if observable_key(fixed) in seen:                  # the repair collapsed two names into one
            values.pop(i)
        else:
            values[i] = fixed
            seen.add(observable_key(fixed))
        receipts.append(receipt)
    return True


def _member_name(current: Any) -> tuple[str | None, str | None]:
    """`func get_next_position(pos: Vector2i, action: StringName) -> Vector2i` → `get_next_position`.

    The contract's `api`/`signals` fields name *members*, and GDScript spells a member as a
    declaration. Stripping the keyword, the parameter list, the return type and the class the author
    qualified it with is a fact about the engine's own notation, not a guess about intent: the claim
    does not change, and the signature lives in the file the enforceability gate reads anyway. What
    would take taste is refused instead — a name nobody wrote is never invented, and a name the
    author chose (`GetState`) is never re-lowercased, because a repair that makes the document
    disagree with the code is worse than the refusal it avoided.

    Like every repair here it returns a receipt, so the change is readable in
    `docs/ARCHITECTURE.md` rather than invisible.
    """
    raw = str(current or "").strip().strip("`").strip()
    if not raw:
        return None, None
    said = ""
    s = _MEMBER_PREFIX.sub("", raw)
    if s != raw:
        said = "declaration"
    if "(" in s:
        s = s.split("(", 1)[0].strip()
        said = said or "signature"
    s = s.split("->", 1)[0].strip()
    s = s.split(":", 1)[0].strip()
    if not s or s == raw:
        return None, None                       # a repair that changes nothing is a refusal
    if "." in s:                                 # `SnakeBody.reset` names the member of a class
        head, _dot, tail = s.rpartition(".")
        if not (head.isidentifier() and tail.isidentifier()):
            return None, None
        s = tail
        said = "qualified name"
    if not MEMBER_RE.match(s):
        return None, None
    return s, (f"the {said or 'spelling'} {raw!r} was written as a declaration; the contract names "
               f"members, so it is kept as `{s}` — the signature itself lives in the file")


def _repair_member(item: dict[str, Any], field: str, receipts: list[str]) -> bool:
    """Repair the entries a refusal blamed inside `api`/`signals`, in place.

    Every failing entry in the blamed list is repaired in one pass, because a model that writes one
    signature writes eight — and `_ask`'s repair budget is five rounds, so a one-at-a-time repair
    would run out of rounds on the model's *spelling* and drop its design. The safety property is
    kept the other way round: if any single entry is not a naming problem, nothing is repaired and
    the document is refused, so this cannot be used to push a document through with junk where its
    interface should be.
    """
    values = item.get(field)
    if not isinstance(values, list):
        return False
    fixes: list[tuple[int, str, str]] = []
    seen = {str(v).strip() for v in values if MEMBER_RE.match(str(v or "").strip())}
    for i, value in enumerate(values):
        text = str(value or "").strip()
        if not text or MEMBER_RE.match(text):
            continue
        fixed, receipt = _member_name(text)
        if not fixed or fixed == text:
            return False                        # this entry is not a naming problem: refuse
        fixes.append((i, fixed, receipt))
    if not fixes:
        return False
    for i, fixed, receipt in reversed(fixes):
        if fixed in seen:                       # the repair collapsed two names into one
            values.pop(i)
        else:
            values[i] = fixed
            seen.add(fixed)
        receipts.append(receipt)
    return True


def _scene_path(current: str) -> tuple[str | None, str | None]:
    """`Main`, `res://Main`, `scenes/Main.tscn` → `res://Main.tscn`. Nothing else is inferred."""
    s = str(current or "").strip().replace("\\", "/")
    if not s:
        return None, None
    if not s.startswith("res://"):
        s = "res://" + s.lstrip("/")
    head, _dot, ext = s.rpartition(".")
    if not head or len(ext) > 5 or not ext.isalnum():
        return s + ".tscn", (f"the design named the scene {current!r} without an extension; the "
                             "contract names the engine's own form, `<name>.tscn`")
    return (None, None) if ext != "tscn" else (s, None)


def _script_path(current: str) -> tuple[str | None, str | None]:
    """`scripts/player` → `res://scripts/player.gd`, said out loud; `.tscn`/`.gd` mismatches are not."""
    s = str(current or "").strip().replace("\\", "/")
    if not s or s.endswith((".tscn", ".tres")):
        return None, None
    if not s.startswith("res://"):
        s = "res://" + s.lstrip("/")
    head, _dot, ext = s.rpartition(".")
    if not head or len(ext) > 5 or not ext.isalnum():
        return s + ".gd", (f"the model named the script {current!r} without an extension; the "
                           "contract names the engine's own form, `<name>.gd`")
    return (s, None) if ext == "gd" else (None, None)


def _slug_name(text: Any, fallback: str) -> str:
    """A design system's name → an identifier the validator will accept, or the fallback.

    This is the fallback's own naming rule, applied to our own words, and it exists because the
    fallback must be *satisfiable by construction* (rule 37): a system called `3D Renderer` used to
    reach `validate` as `3d_renderer`, fail `IDENT_RE` on `owns_state`/`signals`, and — since
    `_drop_blamed` may only drop an unnammable *file* — take the whole enforceable document down with
    it. A fallback that can be killed by the plan's prose is a wall wearing a safety net.
    """
    slug = re.sub(r"[^a-z0-9]+", "_", str(text or "").lower()).strip("_")[:24]
    if not IDENT_RE.match(slug):
        slug = ("m_" + slug).strip("_")[:24]
    return slug if IDENT_RE.match(slug) else fallback


def _normalise_scenes(paths: list[Any]) -> tuple[list[str], list[str]]:
    """Turn the design's scene names into paths the engine can open, and **say** every repair.

    A plan that says `res://Main` means `res://Main.tscn` — that is the engine's own naming rule, not a
    guess about intent. This exists because of a specific live failure: the design wrote
    `scenes[1].path = "res://Main"`, the fallback contract inherited it verbatim, `validate` refused the
    whole document, and the run shipped a feature with **no architecture at all** — the engineer called
    `arch_status`, got `missing`, and improvised, which is the exact hole rule 35 exists to close.

    A silent repair would be the coercion this repository refuses everywhere else, so every change and
    every drop is returned as a receipt that lands in the document's `problems` — printed by the feed,
    written into `docs/ARCHITECTURE.md`, readable by a person.
    """
    out: list[str] = []
    receipts: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        s = str(raw or "").strip().replace("\\", "/")
        if not s:
            receipts.append("a scene entry was empty and was dropped")
            continue
        if not s.startswith("res://"):
            s = "res://" + s.lstrip("/")
        head, _dot, ext = s.rpartition(".")
        if not head or len(ext) > 5 or not ext.isalnum():
            fixed = s + ".tscn"
            receipts.append(f"the design named scene {raw!r} without an extension; the contract names "
                            f"{fixed!r}, because `.tscn` is the only thing the engine opens")
            s = fixed
        elif ext != "tscn":
            receipts.append(f"the design named {raw!r} as a scene but it is a .{ext} file; dropped — "
                            "a scene the engine cannot load is a milestone nobody can reach")
            continue
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out, receipts


def _drop_blamed(raw: dict[str, Any], message: str, receipts: list[str]) -> bool:
    """Drop the one item a refusal blamed, so the rest of the document can still be believed.

    A-1's rule for a bad field in a list — **drop the item, keep the design, print the receipt** —
    applied to the fallback. Deleting a whole contract because one of its sixteen fields was wrong is
    how a lane throws away an architecture over a comma; keeping a partial document is honest as long
    as the coverage gate still names what is missing, which it does.
    """
    hit = _blamed(raw, message)
    if hit is None:
        return False
    key, idx, field = hit
    # Only an item that cannot be *named* is a dropped item. Deleting a module because its `purpose`
    # sentence was thin is not "keep the design, lose the bad field" — it silently orphans the state
    # that module owns, and the coverage gate then reports a missing system nobody removed on purpose.
    # An unenforceable claim is refused outright (the document falls back, with the reason on the
    # record); an unnammable file is simply not a module.
    if field != "path":
        return False
    items = raw.get(key)
    if not isinstance(items, list) or idx >= len(items):
        return False
    dropped = items.pop(idx)
    ident = (dropped.get("path") if isinstance(dropped, dict) else dropped) or f"{key}[{idx}]"
    receipts.append(f"{ident} was refused ({(message or '')[:140]}) and dropped; the rest of the "
                    "contract still stands and the coverage gate will name what is missing")
    return bool(items)



def minimal_document(subject: str, *, verify: str = "") -> dict[str, Any]:
    """The contract the loop can always write, from the one thing that is guaranteed to exist.

    `Agent._arch_gate` refuses a code write while the project has no module contract (rule 37), so a
    state where nothing could be produced is not an honest gap, it is a wall the loop built against
    itself — the engineer sits at 26 reads and 1 write, and the run ships nothing. The model may fail,
    the plan may be missing, `defaults()` may be refused field by field, and still there is something
    to build against, because a feature is itself a statement about shape: it names a deliverable, and
    a deliverable has a file, an owner, an api and the command that decides it.

    Nothing is invented that an instrument cannot fail. It is stamped `source="minimal"`, printed as
    the derivation it is, and put through the **same four gates** as a designed document; `ready` is
    earned, never assumed. Dropping to it is a receipt, and the receipt is what the feed prints.
    """
    subject = str(subject or "").strip() or "the game"
    slug = _slug_name(subject, "feature") or "feature"
    path = f"res://scripts/{slug}.gd"
    tool = str(verify or "").strip().split("(")[0].split()[0].strip("`") if verify else ""
    oracle = tool if tool in VERIFY_COMMANDS else "godot_cli_test"
    return {
        "title": f"{subject[:60]} — working contract",
        "summary": (f"The minimum the loop can build against: one module owning {subject[:60]!r}, "
                    f"one owner per state value, and the command that decides whether it works."),
        "contracts": [{
            "path": path, "systems": [subject[:60]],
            "purpose": (f"Implements {subject[:80]}: owns the state this feature moves and answers "
                        f"to the scene that runs it, so a write has one address."),
            "extends": "Node",
            "class_name": "".join(x.capitalize() for x in slug.split("_")) + "Feature",
            "api": ["setup", "reset", "process"],
            "signals": [], "depends_on": [], "forbidden_deps": [],
            "owns_state": [f"{slug}_state"] if IDENT_RE.match(f"{slug}_state") else [],
            "reports": [], "reads": [], "writes": [], "handles": [],
            "cases": [
                {"kind": "happy", "when": f"{subject[:60]} is running and is driven normally",
                 "then": "it does the thing the feature says and reports the fact the rules need",
                 "oracle": oracle},
                {"kind": "edge", "when": "it is asked to act on empty state (zero, one, max)",
                 "then": "it does nothing harmful and the value it reports is unchanged",
                 "oracle": oracle},
                {"kind": "fault", "when": "a thing it reads is missing, empty or corrupt",
                 "then": "it starts from defaults, says so once, and never crashes the scene",
                 "oracle": oracle},
                {"kind": "race", "when": "two writes land in the same frame",
                 "then": "the last write wins and the value is never read mid-update",
                 "oracle": oracle},
            ],
            "verify": oracle,
        }],
        "scenes": [{"path": "res://scenes/main.tscn", "root": "Node", "script": path,
                    "purpose": "the scene the player is in", "milestones": []}],
        "autoloads": {}, "input_map": {}, "state_owners": {}, "data_owners": {}, "decisions": [],
        "problems": [f"nobody designed this module map: it is derived from the feature's own "
                     f"deliverable ({subject[:60]!r}), so it is buildable and checkable but thin — "
                     f"the four gates will say what is missing and the next feature boundary re-drafts"],
    }


def _fallback_document(description: str, plan: Any, *, feature: str = "") -> tuple["Architecture | None", list[str]]:
    """The enforceable fallback, with a bounded repair loop in front of the validator.

    Returning `None` here used to mean "the team improvises", which is not an acceptable state for a lane
    whose whole purpose is that the shape is decided before the code. So: validate; if the validator
    blames one list item, drop that item and try again (bounded at 4 drops, so a document that is wrong
    in every field still stops). Nothing is invented — every surviving field came from the plan.
    """
    raw = defaults(description, plan)
    receipts: list[str] = []
    for _ in range(5):
        try:
            arch = validate(raw, description=description, source="default")
            # `validate` already put its own receipts here (an instrument autoload moved, say); they
            # are facts too, and dropping them would make the repair invisible.
            arch.problems = _unique(arch.problems, receipts, [str(x) for x in (raw.get("problems") or [])])
            return arch, receipts
        except ArchError as exc:
            if not _drop_blamed(raw, str(exc), receipts):
                receipts.append(f"{exc.kind}: {exc}")
                return None, receipts
    receipts.append("the enforceable fallback could not be validated within 4 dropped items, so the "
                    "contract the loop builds against is the minimal one derived from this feature")
    # The wall this closes: no contract → `_arch_gate` refuses every code write → the engineer can
    # only read, the feature ships nothing, and the run has refused itself with its own paperwork.
    raw = minimal_document(feature or description)
    try:
        arch = validate(raw, description=description, source="minimal")
        arch.problems = _unique(arch.problems, receipts, [str(x) for x in (raw.get("problems") or [])])
        return arch, receipts
    except ArchError as exc:
        # Even our own last resort can only be refused by a bug in this file. Say so, with the field,
        # rather than handing the team nothing and letting the code gate swallow the reason.
        receipts.append(f"the minimal contract was refused too ({exc.kind}: {exc}) — the team is "
                        f"building with no contract, which will show up as refused code writes")
        log.error("the minimal architecture document was refused: %s", exc)
        return None, receipts


def defaults(description: str, plan: Any = None) -> dict[str, Any]:
    """An enforceable first pass for when nobody designed the game's structure.

    Not a stand-in for taste and not presented as one: it is stamped `source="default"`, its
    `problems` say nobody designed it, and it still has to pass the same four gates — a fallback
    that dodged the review would be the confident gap this repository refuses everywhere else.
    """
    words = [w for w in re.findall(r"[a-zA-Z]{4,}", (description or "").lower())]
    hook = (max(set(words), key=words.count) if words else "the game")
    systems = [s for s in (getattr(getattr(plan, "tech", None), "systems", None) or [])] \
        or ["player controller", "game state", "score/HUD"]
    actions = [a for a in (getattr(getattr(plan, "tech", None), "input_actions", None) or [])] \
        or ["left", "right", "action1"]
    scenes = [s for s in (getattr(getattr(plan, "tech", None), "scenes", None) or [])] \
        or ["res://scenes/main.tscn"]
    contracts: list[dict[str, Any]] = []
    owners: dict[str, str] = {}
    owners_data: dict[str, str] = {}
    imap: dict[str, str] = {}
    for i, system in enumerate(systems[:10], start=1):
        slug = _slug_name(system, f"system{i}")
        path = f"res://scripts/{slug}.gd"
        owns = [slug] if not owners.get(slug) else []
        contracts.append({
            "path": path,
            "systems": [system],
            "purpose": f"Implements {system}: holds its state and answers to the scene that owns "
                       f"it, so nobody else writes those values.",
            "extends": "Node",
            "class_name": "".join(p.capitalize() for p in slug.split("_")) + "Module",
            "api": ["setup", "reset", "process"],
            "signals": [f"{slug}_changed"],
            "depends_on": [],
            "forbidden_deps": [],
            "owns_state": owns,
            "reports": [],
            "reads": [], "writes": [], "handles": [],
            "cases": [
                {"kind": "happy", "when": f"{system} is set up and driven for 60 frames",
                 "then": "it reports its own values and no error is printed",
                 "oracle": "godot_cli_test"},
                {"kind": "edge", "when": f"{system} is asked to act on empty state (zero, one, max)",
                 "then": "it does nothing harmful and reports the same value back",
                 "oracle": "godot_cli_test"},
                {"kind": "race", "when": f"{system} receives two writes in the same frame",
                 "then": "the last write wins and the value is never read mid-update",
                 "oracle": "godot_cli_test"},
            ],
            "verify": "godot_cli_test",
        })
        for s in owns:
            owners[s] = path
    # The input side: every promised action gets exactly one handler, in the controller.
    controller = next((c for c in contracts if "controller" in c["path"] or "player" in c["path"]),
                      contracts[0] if contracts else None)
    if controller is not None:
        controller["handles"] = list(actions[:12])
        controller["cases"].append(
            {"kind": "edge", "when": "an action is never pressed, is pressed twice, or is held down",
             "then": "the game waits, ignores the repeat, and does not double-fire",
             "oracle": "godot_cli_playtest"})
        for a in actions:
            imap[a] = controller["path"]
    # Every rule the design can falsify needs exactly one module that says it will report the fact.
    # Wiring that here — rather than leaving the fallback to fail `rule-unreported` forever — is what
    # makes an undesigned game *checkable*; a rule nothing reports is the `rules-measured` breach the
    # invariant lane already refuses, and a fallback that could never pass review would be a wall.
    reporters = {observable_key(r) for c in contracts for r in c["reports"]}
    subjects = []
    unnamed: list[str] = []
    from .invariants import reported_names as _reported
    for rule in list(getattr(plan, "invariants", []) or []):
        # The fact each kind obliges somebody to report comes from the vocabulary's table, so the
        # fallback staffs a reporter for an event rule's *event* rather than for a subject it has not
        # got — which is what left `event_after_input` permanently unreported and the document
        # permanently not-ready on the live run.
        for subject in _reported(rule or {}):
            subject = " ".join(str(subject).split())
            # The key is canonical, the *name kept* is the plan's own spelling: `SnakeHead.position` is
            # what the sampler's whole-key match looks for, and lowercasing it here would make the
            # contract disagree with the node the instrument reads.
            key = observable_key(subject)
            if not key:
                continue
            if not OBSERVABLE_RE.match(subject):
                # The rule lane accepts a free-text subject; a *reported fact* has to be a name, because
                # `GBSpec.report(name, …)` and the sampler's keys are names. Naming it for the design
                # would invent a claim, and refusing the whole enforceable document over one prose
                # subject is rule 37's wall again — so it is left out, and said.
                unnamed.append(subject)
                continue
            if key not in reporters and key not in {observable_key(s) for s in subjects}:
                subjects.append(subject)
    by_state = {s: c for c in contracts for s in c["owns_state"]}
    sink = contracts[-1] if contracts else None
    for subject in subjects[:12]:
        home = by_state.get(observable_key(subject)) or by_state.get(subject) or sink
        if home is None:
            break
        if subject not in home["reports"]:
            home["reports"].append(subject)
        reporters.add(observable_key(subject))
    # The happy case says what the module will hand the instrument, in the same words the `reports`
    # field uses. This used to be a one-shot string built inside the loop above — guarded on
    # `"reports" not in case["then"]` against a generated sentence that already contained the word
    # `reports`, so it never once fired and every fallback module promised only to "report its own
    # values", which no gate can fail. One case per module, naming every fact it owns.
    for c in contracts:
        if not c["reports"]:
            continue
        facts = ", ".join(f"`{r}`" for r in c["reports"][:6])
        for case in c["cases"]:
            if case["kind"] == "happy":
                case["then"] = (f"it reports {facts} from the game loop through the recorder "
                                f"node (its `report`/`event`/`report_list`, whichever the rule "
                                "reads) and no error is printed")
                break
    # The saved things the design promises: each one gets exactly one responsible module, or the
    # coverage gate will (rightly) say nobody is in charge of the save file.
    persistence = next((c for c in contracts if any(
        w in c["path"] for w in ("save", "persist", "storage", "data"))), contracts[-1] if contracts else None)
    for thing in list(getattr(getattr(plan, "tech", None), "data", None) or [])[:12]:
        if persistence is not None:
            owners_data[str(thing)] = persistence["path"]
            if str(thing) not in persistence["reads"] and str(thing).startswith(("res://", "user://")):
                persistence["reads"].append(str(thing))
    if persistence is not None and persistence["reads"] and not any(
            c["kind"] == "fault" for c in persistence["cases"]):
        persistence["cases"].append(
            {"kind": "fault",
             "when": "a file it reads is missing, empty or corrupt (first run, torn write)",
             "then": "it starts from defaults, says so once, and never crashes the scene",
             "oracle": "godot_cli_test"})
    if not scenes:
        scenes = ["res://scenes/main.tscn"]
    scenes, scene_receipts = _normalise_scenes(scenes)
    if not scenes:
        scenes = ["res://scenes/main.tscn"]
        scene_receipts.append("nobody named a scene the engine could open: the contract names "
                              "res://scenes/main.tscn, and the coverage gate will say which milestone "
                              "has no scene serving it")
    milestone_names = [str(getattr(m, "name", "")) for m in
                       list(getattr(plan, "milestones", []) or [])][:8]
    scene_contracts = [{"path": s if s.startswith("res://") else "res://" + s.lstrip("/"),
                        "root": "Node2D" if i == 0 else "Node",
                        "script": (contracts[i]["path"] if i < len(contracts) else
                                   (controller["path"] if controller else "")),
                        "purpose": "the playable scene" if i == 0 else f"scene {i}",
                        # Every milestone must be reachable through a declared scene, so one scene
                        # carries them all rather than stranding the second and third.
                        "milestones": (milestone_names if len(scenes) == 1 else
                                       milestone_names[i * 2:i * 2 + 2])}
                       for i, s in enumerate(scenes[:8])]
    if len(scenes) > 1:                            # anything the split left unserved goes to the first
        served = {m for sc in scene_contracts for m in sc["milestones"]}
        scene_contracts[0]["milestones"] += [m for m in milestone_names if m not in served]
    # The plan already named this game, and the plan is the truth the rest of the run is built on: a
    # fallback card called "Locked — module map" beside a design called "Neon Grid Serpent" is two
    # voices for one fact, which this repository has been bitten by three times. The hook word is the
    # fallback for when there is no plan at all.
    planned = str(getattr(plan, "title", "") or "").split("—")[0].strip()
    return {"title": f"{planned or hook.title()} — module map", "summary":
            f"How {hook.title()} is put together: one module per design system, one owner per "
            f"state value, one handler per input action.",
            "contracts": contracts, "scenes": scene_contracts, "autoloads": {},
            "input_map": imap, "state_owners": owners, "data_owners": owners_data,
            "decisions": [], "problems": scene_receipts + [
        f"the rule subject {s!r} is not a name the harness can report (the recorder's `report` "
        f"takes a name, and so does the node sampler): no module was told to report it, and the "
        f"coverage gate will say so — rename the rule to name one fact" for s in unnamed[:6] if s]}


# ---------------------------------------------------------------------- store
class ArchStore:
    """`.gamebuilder/architecture.json` plus the generated `docs/ARCHITECTURE.md`.

    The document on disk carries the four review verdicts that justified it *and* the two
    fingerprints they were earned against. A save that would leave a stale review looking green
    drops the review instead — the currency rule every other capture in this repo obeys (frame
    reviews, lighting read-backs, acceptance reports).
    """

    def __init__(self, workspace: Path | str, *, clock: Callable[[], float] | None = None) -> None:
        self.ws = Path(workspace)
        self.path = self.ws / PATH
        self.doc = self.ws / DOC
        self._clock = clock or time.time

    def load(self) -> Architecture | None:
        """The document, or None. A corrupt or unparseable file is *absent*, and kept where a
        maintainer can read it — never overwritten in place."""
        if not self.path.is_file():
            return None
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            try:
                bad = self.path.with_name(self.path.name + ".corrupt")
                self.path.replace(bad)
                log.warning("the architecture file was unreadable; kept as %s and restarted",
                            bad.name)
            except OSError:
                pass
            return None
        if not isinstance(raw, dict):
            return None
        try:
            arch = validate(raw.get("data") or {}, description=str(raw.get("description") or ""),
                            source=str(raw.get("source") or "file"))
        except ArchError:
            # Written by an older build and no longer enforceable: keeping it quietly would hold
            # the team to a contract nothing can check any more.
            log.info("the stored architecture no longer validates; it is not the truth")
            return None
        rdata = raw.get("review")
        if isinstance(rdata, dict):
            report = ReviewReport.from_dict(rdata)
            # Trust it only while it is about these exact bytes.
            arch.review = report if report.fingerprint == arch.fingerprint() else None
        arch.problems = _unique(arch.problems, [str(p) for p in (raw.get("problems") or [])])
        return arch

    def save(self, arch: Architecture) -> Path:
        """Write the machine truth and re-render the human truth from the same data."""
        payload = {"version": 1, "description": arch.description, "source": arch.source,
                   "problems": list(arch.problems)[:40], "updated": self._clock(),
                   "data": arch.to_dict(),
                   "review": arch.review.as_dict() if arch.review else None}
        # A review of different bytes may not survive the write looking like a green tick.
        if payload["review"] and payload["review"].get("fingerprint") != arch.fingerprint():
            log.info("dropping a stale architecture review: it was about %s, the document is %s",
                     payload["review"].get("fingerprint"), arch.fingerprint())
            payload["review"] = None
        blob = json.dumps(payload, indent=2, ensure_ascii=False, separators=(",", ": ")) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(blob, encoding="utf-8")
        tmp.replace(self.path)                                    # atomic: a reader never sees half
        self.write_doc(arch)
        return self.path

    def write_doc(self, arch: Architecture) -> Path:
        """Rendered from the dataclass — a hand-written ARCHITECTURE.md drifts from the machine
        truth, which is the bug `docs/ART_BIBLE.md` and `docs/PRODUCTION.md` already had and fixed."""
        self.doc.parent.mkdir(parents=True, exist_ok=True)
        self.doc.write_text(render(arch), encoding="utf-8")
        return self.doc


def render(arch: Architecture) -> str:
    """`docs/ARCHITECTURE.md`, generated. Asserted equal to the file on disk in tests."""
    ready = bool(arch.review and arch.review.ready)
    lines = [f"# Architecture — {arch.title or '(untitled)'}", "",
             "> Generated from `.gamebuilder/architecture.json` (fingerprint "
             f"`{arch.fingerprint()}`, source `{arch.source}`). Do not edit this file: change the "
             "document and re-render, or this becomes a second, contradicting truth.", "",
             f"*{arch.summary}*", ""]
    if arch.description:
        lines += [f"Asked for: “{arch.description}”", ""]
    lines += ["## Review status", "",
              ("**READY** — all four gates passed. Code written against this document is written "
               "against something a machine was able to refuse." if ready else
               "**NOT READY** — the run keeps working, but nothing here has been believed. Every "
               "defect below is a thing the next draft must answer; a gap in an unready document is "
               "not licence to improvise."), "",
              "| gate | verdict | checked | defects", "| --- | --- | --- | --- |"]
    verdicts = arch.review.verdicts if arch.review else []
    for v in verdicts or [ReviewVerdict(reviewer=g, verdict=UNEVIDENCED, checked=0)
                          for g in REVIEWERS]:
        lines.append(f"| {v.reviewer} | {v.verdict} | {v.checked} | {len(v.defects)} |")
    if verdicts:
        lines += [""] + [f"- `{d}`" for d in arch.review.defects[:40]] if arch.review.defects else []
        lines += ["", f"_Reviewed {arch.review.summary()}, against plan "
                      f"`{arch.review.plan_fingerprint or 'nothing'}` and project bytes "
                      f"`{arch.review.subject_fp or 'unknown'}`._", ""]
    lines += ["## Modules", ""]
    if not arch.contracts:
        lines += ["_Nobody declared a module. That is not a simple project, it is an undesigned "
                  "one._", ""]
    for c in arch.contracts:
        head = f"### `{c.path}`"
        if c.class_name:
            head += f" · `class {c.class_name}`"
        if c.extends:
            head += f" · extends `{c.extends}`"
        lines += [head, "", c.purpose, ""]
        if c.systems:
            lines += [f"- implements: {', '.join(c.systems)}"]
        if c.api:
            lines += [f"- api: {', '.join(f'`{a}()`' for a in c.api)}"]
        if c.signals:
            lines += [f"- signals: {', '.join(f'`{s}`' for s in c.signals)}"]
        if c.owns_state:
            lines += [f"- owns state (only writer): {', '.join(f'`{s}`' for s in c.owns_state)}"]
        if c.reports:
            lines += [f"- reports for the rule lane: {', '.join(f'`{r}`' for r in c.reports)}"]
        if c.depends_on:
            lines += [f"- depends on: {', '.join(c.depends_on)}"]
        if c.forbidden_deps:
            lines += [f"- **must not** depend on: {', '.join(c.forbidden_deps)}"]
        if c.reads:
            lines += [f"- reads: {', '.join(c.reads)}"]
        if c.writes:
            lines += [f"- writes: {', '.join(c.writes)}"]
        if c.verify:
            lines += [f"- verify: `{c.verify}`"]
        lines += ["", "| case | when | then | oracle |", "| --- | --- | --- | --- |"]
        for case in c.cases:
            lines.append(f"| {case.kind} | {case.when} | {case.then} | "
                         + (f"`{case.oracle}`" if case.oracle else "**none — unproved**") + " |")
        lines += [""]
    lines += ["## Scenes", "", "| scene | root | script | serves |", "| --- | --- | --- | --- |"]
    for s in arch.scenes:
        lines.append(f"| `{s.path}` | {s.root or '?'} | `{s.script or '—'}` | "
                     f"{', '.join(s.milestones) or '—'} |")
    lines += ["", "## Ownership — one writer per fact", ""]
    if arch.state_owners:
        lines += ["| state | owner |", "| --- | --- |"]
        lines += [f"| `{k}` | `{v}` |" for k, v in sorted(arch.state_owners.items())]
    else:
        lines += ["_No state is claimed by anybody, which means nothing here says who writes the "
                  "score. An unowned variable is a variable two modules will each write._"]
    if arch.data_owners:
        lines += ["", "| saved thing | owner |", "| --- | --- |"]
        lines += [f"| {k} | `{v}` |" for k, v in sorted(arch.data_owners.items())]
    if arch.input_map:
        lines += ["", "## Input", "", "| action | handler |", "| --- | --- |"]
        lines += [f"| `{k}` | `{v}` |" for k, v in sorted(arch.input_map.items())]
    if arch.autoloads:
        lines += ["", "## Autoloads", ""]
        lines += [f"- `{k}` → `{v}`" for k, v in sorted(arch.autoloads.items())]
    if arch.decisions:
        lines += ["", "## Decisions this rests on", "",
                  "Each id is an Architecture Decision Record under `docs/adr/` — the reason the "
                  "code is shaped this way, written down **before** the code.", ""]
        lines += [f"- `{d}`" for d in arch.decisions]
    if arch.retired:
        lines += ["", "## Retired by amendment", "",
                  "Lifted while the code was being written. Kept visible on purpose: deleting a "
                  "decision loses the knowledge that it was ever considered.", ""]
        lines += [f"- `{r.get('path')}` — {r.get('why', 'no reason given')}"
                  f"{' (evidence: ' + str(r.get('evidence'))[:120] + ')' if r.get('evidence') else ''}"
                  for r in arch.retired]
    if arch.problems:
        lines += ["", "## Refused while designing", "",
                  "Asked for and rejected; the loop builds to what remains.", ""]
        lines += [f"- {p}" for p in arch.problems]
    lines += ["", "---", "",
              "`core/architecture.py` renders this from `.gamebuilder/architecture.json`. It is "
              "instrumentation, never a gate: no quality bar, evidence ledger or role scope reads it "
              "to decide whether a feature ships.", ""]
    return "\n".join(lines)


def summarise(report: ReviewReport | None) -> str:
    """One feed line. Rendered in one place so the terminal and the run log cannot disagree.

    It names *which* gates refused, not merely how many: the operator reading one line has to be
    able to tell a coverage gap from an unrunnable oracle, because those two have different fixes
    and the line is the only thing they will see before the run carries on.
    """
    if report is None:
        return "arch review never run — the document is unmeasured, not approved"
    passed = [v.reviewer for v in report.verdicts if v.verdict == PASS]
    refused = [v.reviewer for v in report.verdicts if v.verdict == FAIL]
    unmeasured = [v.reviewer for v in report.verdicts if v.verdict == UNEVIDENCED]
    state = "READY" if report.ready else "not ready"
    out = (f"arch {state} — {len(passed)}/{len(REVIEWERS)} gates passed"
           + (f" ({', '.join(refused)} refused" if refused else "")
           + (f"{', ' if refused else ' ('}{', '.join(unmeasured)} unmeasured" if unmeasured else "")
           + (")" if (refused or unmeasured) else ""))
    if report.defects:
        out += f": {report.defects[0][:110]}" + ("" if len(report.defects) == 1
                                                 else f" (+{len(report.defects) - 1} more)")
    return out


@dataclass
class ArchOutcome:
    """What the design phase ended up with, and what it cost to get there."""

    arch: Architecture | None = None
    ready: bool = False
    rounds: int = 0
    report: ReviewReport | None = None
    problems: list[str] = field(default_factory=list)
    #: Why a draft was refused on the way here — prose, a cut-off completion, an unrepairable field.
    #: Kept apart from `problems` (the receipts the harness made on the author's behalf) because the
    #: terminal used to print the *same list* twice under two wrong labels: `dropped:` for refusals
    #: and `refused:` for the receipts, one fact in two voices (rule 20). One list, one label, once.
    refusals: list[str] = field(default_factory=list)
    #: Admissions the lane makes about itself — currently the one sentence that says the document on
    #: disk is the enforceable FALLBACK, not a draft anybody reviewed. `production.Plan` prints its
    #: equivalent (`source: "default"`); it is a note, not a refusal and not a repair receipt, and
    #: the screen says which.
    notes: list[str] = field(default_factory=list)
    #: The four gates still refuse this document. Not an exit, not a request for help: the loop
    #: keeps building against the best draft and re-drafts at every feature boundary.
    unresolved: bool = False
    cost: dict[str, Any] = field(default_factory=dict)
    reused: bool = False

    def line(self) -> str:
        if self.arch is None:
            # "Nothing was produced" is the fact; the *reason* is the part that has to reach the
            # terminal, or the run is undiagnosable from the screen (rule 20). Clipped, never cut.
            why = diag.clip(self.problems[0], 140) if self.problems else \
                "the four gates could not reach a verdict"
            return f"architecture: nothing was produced — {why} — the team is improvising"
        return (f"{summarise(self.report)} after {self.rounds} draft(s)"
                + (" (reused from this session)" if self.reused else "")
                + ("" if not self.unresolved else
                   " — re-drafting continues at every feature boundary; the gates' own words are in "
                   "docs/ARCHITECTURE.md"))

    def headline(self) -> list[str]:
        """What the terminal gets before any role is convened: the verdict, whose document it is, and
        what the gates refused.

        The design is on the transcript rather than only on disk for the same reason the plan is — an
        operator watching a five-minute feature should be able to scroll up and see whether the team is
        building to a reviewed contract or inventing one five times per feature.
        """
        if self.arch is None:
            return [self.line()]
        lines = [self.line(),
                 f"{len(self.arch.contracts)} module contract(s), "
                 f"{sum(len(c.cases) for c in self.arch.contracts)} case(s), "
                 f"{len(self.arch.state_owners)} owned state value(s) — source {self.arch.source}"]
        for d in (self.report.defects[:3] if self.report is not None else []):
            lines.append("refused: " + diag.clip(d, 200, note=WHERE_FULL_TEXT))
        # Each fact once, in its own voice: refusals are refusals, receipts are receipts. The old
        # shape printed `problems[:2]` here and autodiscovery re-printed `problems[:4]` as `refused:`
        # — six lines for four facts, two of them mislabelled. A refusal the same draft made three
        # times is one fact; the count rides along with it rather than printing three clones.
        _seen: dict[str, int] = {}
        for r in self.refusals:
            _seen[r] = _seen.get(r, 0) + 1
        for r, n in list(_seen.items())[:4]:
            lines.append("refused: " + diag.clip(r, 200, note=WHERE_FULL_TEXT)
                         + (f" (×{n})" if n > 1 else ""))
        if len(_seen) > 4:
            # A cut that names itself (rule 20). A draft now reports *every* defect it carried, so a
            # headline that showed four and left the rest unmentioned would be the loop rationing its
            # own diagnosis — the exact shape that made the 26-hour run unreadable.
            lines.append(f"refused: +{len(_seen) - 4} more this session carried, each of them "
                         "in " + WHERE_FULL_TEXT)
        for n in self.notes[:2]:
            lines.append("note:    " + diag.clip(n, 160))
        for p in [x for x in self.problems if x not in self.refusals and x not in self.notes][:3]:
            lines.append("receipt: " + diag.clip(p, 200, note=WHERE_FULL_TEXT))
        return lines


# ------------------------------------------------------------ re-draft / amend
def _score(report: ReviewReport) -> tuple[int, int]:
    """What to keep when no draft passed: ready first, then the fewest defects. Total order, so two
    runs of the same input keep the same document rather than whichever finished last."""
    return (sum(1 for v in report.verdicts if v.verdict == PASS), -len(report.defects))


def refine(workspace: Path | str, description: str, *, plan: Any = None, client: Any = None,
           scan: Any = None, store: ArchStore | None = None, rounds: int = 3,
           force: bool = False, livelock: Any = None, allowed_licences: list[str] | None = None,
           subject_fp: str = "", max_tokens: int = 0, feature: str = "",
           clock: Callable[[], float] = time.time) -> ArchOutcome:
    """Design the document, review it four ways, and **re-draft until it is ready** — without ever
    ending the run.

    This is the operator's motto implemented: *redefine till arch is ready, without stopping*. Two
    failure modes were available and both are refused by the shape of this function:

    * **stopping** — the loop does not quit on an unready document (rule 18: only a person's own
      keystroke ends a run). When the rounds run out it keeps the best draft on disk with its defects
      attached, records the open defects as *its own* unresolved work (`unresolved`, read back by
      `status()` and the closing cost block), and the build goes on with the gap named in every role's
      brief. Nothing is written to a "somebody must decide this" file, because that file was the loop
      outsourcing its own job and then idling.
    * **shrugging** — an unready document is never recorded as ready, and `unevidenced` is never
      `pass`. A gate that could not run says `gate-fault`, which costs another draft.

    Re-drafts are bounded per call (`rounds`, 0 = never ask the model) because an unbounded inner
    loop on one GB10 is the same bug as a hang; the *outer* loop is not bounded, because the next
    feature boundary calls this again and keeps trying until the document passes.
    """
    store = store or ArchStore(workspace, clock=clock)
    rounds = max(0, int(rounds or 0))
    out = ArchOutcome()
    existing = None if force else store.load()
    if existing is not None:
        # A stored document is only trusted after being read again — re-reviewing is free (offline,
        # no engine, no tokens), so re-checking the gates before spending a completion is always the
        # right trade. If it still passes, this session reuses the design it is mid-way through
        # building, exactly as `production.design()` reuses the plan.
        report = review(existing, scan=scan, plan=plan, subject_fp=subject_fp, clock=clock)
        existing.review = report
        out.arch, out.report, out.ready, out.reused = existing, report, report.ready, True
        if report.ready:
            store.save(existing)
            return out
    best: tuple[int, int] | None = None
    best_arch: Architecture | None = existing
    best_report: ReviewReport | None = out.report
    problems: list[str] = list(existing.problems) if existing is not None else []
    refused_drafts: list[str] = []
    notes_out: list[str] = []
    cost_total = {"calls": 0, "tokens_in": 0, "tokens_out": 0, "wall_s": 0.0}
    # The token cap is a hypothesis about the document's size, not a resource limit (this box has
    # 121 GiB and a 262k window). When an answer hits it, the next draft asks for more — the live
    # `snake_03122026` run watched one good document die three times as "prose" because a 4000-token
    # default cut it mid-string every time. Bounded by MAX_ASK_TOKENS so a runaway schema cannot
    # spend the whole context on one draft.
    budget = max(1024, int(max_tokens or ASK_TOKENS))

    prior = best_report.refusals() if best_report else []
    for attempt in range(1, rounds + 1):
        candidate, problems_now, cost = ask(client, description=description, plan=plan,
                                            prior_defects=prior, allowed=allowed_licences,
                                            max_tokens=budget)
        out.rounds = attempt
        if cost:
            cost_total["calls"] += int(cost.get("calls") or 0)
            for k in ("tokens_in", "tokens_out"):
                cost_total[k] += int(cost.get(k) or 0)
            cost_total["wall_s"] = round(cost_total["wall_s"] + float(cost.get("wall_s") or 0.0), 2)
        if candidate is None:
            problems.extend(problems_now)
            refused_drafts.extend(problems_now)
            # Two different facts used to be one `break`. An endpoint that is *down* must not be burned
            # through every round (that is paying an outage four times for the same nothing); an
            # endpoint that answered in prose, or wrote a field nothing can check, is a draft — and the
            # motto is redefine till it is ready, so the round is spent asking again with the defect
            # quoted back. The distinction is the call's own billing: `calls: 1` means it answered.
            if not cost.get("calls"):
                break
            if cost.get("truncated"):
                # Not prose — too small a letterbox. The next draft gets a wider one; the defect the
                # draft itself named still goes back as the brief.
                budget = min(max(budget * 2, ASK_TOKENS), MAX_ASK_TOKENS)
            # The whole text, once, where a person debugging the run will find it. The feed shows
            # the head and the tail of a refusal; the run log gets every byte of every draft that
            # died, with the round it died on — which is the difference between "arch refused my
            # document" and "the validator blamed `state_owners.score`, because the model put the
            # score under two modules". Nobody can debug a verdict they cannot read (rule 20).
            log.debug("architecture draft %d refused: %s", attempt,
                      " ;; ".join(problems_now) or "no reason reported")
            prior = problems_now or prior
            continue
        report = review(candidate, scan=scan, plan=plan, subject_fp=subject_fp, clock=clock)
        candidate.review = report
        # Not-ready is the interesting case and it used to be unrecordable: the four gates' verdicts
        # reached the terminal in a cut form and the document, and nowhere else. One DEBUG line per
        # draft, with the defects in full, so "why is the contract not ready" has an answer in the
        # log the operator already has open.
        if not report.ready:
            log.debug("architecture draft %d reviewed NOT ready (%d/%d gates pass): %s",
                      attempt, sum(1 for v in report.verdicts if v.verdict == PASS),
                      len(REVIEWERS),
                      " ;; ".join(report.refusals()[:8]) or "no named defect")
        # `problems_now` carries what the validators refused *and repaired* on the way in, and
        # `candidate.problems` carries the receipts `_ask` made on the model's behalf; both are facts
        # about this draft and both have to survive into the document, or the repairs become invisible.
        candidate.problems = list(problems_now) + [p for p in (candidate.problems or [])
                                                   if p not in problems_now]
        if best is None or _score(report) > best:
            best, best_arch, best_report = _score(report), candidate, report
            candidate.cost = dict(cost_total)
        if report.ready:
            out.arch, out.report, out.ready, out.cost = candidate, report, True, candidate.cost
            # A fact that happened is not dropped because a later one is better: an earlier answer that
            # came back as prose, or a field the validators refused and repaired, stays in the record
            # even though the draft that finally passed is ready. "Ready" describes the document, not
            # the whole session that produced it.
            out.problems = _unique(problems, candidate.problems or [])
            out.refusals = list(refused_drafts)
            # …and they have to reach the *saved* document too, not just this call's return value:
            # `headline()` points a reader at `docs/ARCHITECTURE.md` for the full text of a cut
            # refusal, and a hint that names a file which does not hold it is the door that is not a
            # door (rule 43). A draft that died is a fact about the session that produced this one.
            candidate.problems = _unique(problems, refused_drafts, candidate.problems or [])
            store.save(candidate)
            return out
        # Not ready: the four gates' own words are the brief for the next draft. This is the
        # difference between a review and a decorator — a verdict that cannot change the next
        # attempt is a stamp.
        prior = report.refusals()

    if best_arch is None:
        # Nobody produced anything: neither the model nor a previous session. The fallback is still
        # an enforceable document that must pass the same four gates — a fallback that dodged the
        # review would be the confident gap this repository refuses everywhere else.
        fallback, receipts = _fallback_document(description, plan, feature=feature)
        if fallback is None:
            # The one remaining way to hand the team nothing — after the model, the plan-derived
            # fallback *and* the feature-derived minimal contract have all been refused. It is not an
            # exit (rule 18) and it is not a request for help either: nothing is filed for a person to
            # open later and nobody is waited for. The reasons go to the run log at DEBUG (the feed
            # owns the WARNING stream, and this sentence used to reach the screen three times in two
            # wordings), to the caller's own line, and to the ledger as an unresolved fact that the
            # next feature boundary picks up again — `refine` is called every boundary and keeps trying.
            out.problems = _unique(problems, receipts, [
                "nothing to build against: neither the model, the plan-derived fallback nor the "
                "feature-derived minimal contract produced a document, so this feature has no module "
                "contract and the code gate will refuse writes until one exists"])
            out.refusals = list(refused_drafts)
            out.cost = cost_total
            log.debug("the architecture lane produced no document at all: %s",
                      "; ".join(out.problems[:4]) or "no reason reported")
            _record_unresolved(livelock, description, out.problems)
            out.unresolved = True
            return out
        report = review(fallback, scan=scan, plan=plan, subject_fp=subject_fp, clock=clock)
        fallback.review = report
        # One voice, one fact (rule 20): the sentence may not claim the fallback failed review in the
        # same breath that the gates say it passed. And the *repairs* the fallback had to make to become
        # valid — a scene the design named without its `.tscn`, an item the validator blamed and was
        # dropped — survive here, because a document that quietly fixed the design is the coercion this
        # repository refuses, and a person has to be able to see what was changed on their behalf.
        verdict = ("it has not passed review" if not report.ready
                   else "it passed all four gates")
        _note = (f"nobody designed this architecture: the model produced nothing this "
                 f"session could keep, so the enforceable fallback is in force and {verdict}")
        # The document is believed and *printed*: these lines reach `docs/ARCHITECTURE.md` and the
        # feed's `arch refused:` rendering. One fact, once, or a person counts one blocker twice.
        fallback.problems = _unique(fallback.problems, problems, receipts, [_note])
        best_arch, best_report = fallback, report
        notes_out = [_note]
        out.rounds = max(out.rounds, 0)
    out.arch, out.report, out.ready, out.cost = best_arch, best_report, bool(
        best_report and best_report.ready), dict(cost_total)
    out.problems = _unique(problems, best_arch.problems or [])
    out.refusals = list(refused_drafts)
    out.notes = list(notes_out)
    store.save(best_arch)
    if not out.ready:
        # Not a person's decision and not an exit: the best draft is kept, the build goes on against
        # it, and this same call runs again at the next feature boundary with the gates' own words as
        # its brief. "Redefine till the architecture is ready, without stopping."
        _record_unresolved(livelock, description,
                           best_report.refusals() if best_report else out.problems)
        out.unresolved = True
    return out


def record_unresolved(livelock: Any, description: str, defects: list[str]) -> None:
    """Record what the four gates still refuse, as the loop's own open work. Public door.

    There is deliberately no "escalate to operator" door any more. This lane does not stop, does not
    block a feature on its own paperwork, and does not file a request for help: it records the facts
    (which `status()` and the closing cost block can say out loud) and keeps re-drafting at every
    feature boundary. Exposed so the tool lane records a spent amendment budget through the same mouth
    rather than inventing a second one.
    """
    _record_unresolved(livelock, description, defects)


def _record_unresolved(livelock: Any, description: str, defects: list[str]) -> None:
    """Say what is still open, in the loop's own voice. Never raises, never halts, never asks."""
    if livelock is None:
        return
    try:
        # Every drop names itself (rule 20). The 2026-12-06 run's own ledger carried a reason that
        # ended mid-word — `… `god` — because this was `d[:140]`, a bare slice with no accounting and
        # no pointer to the bytes that hold the rest. A note whose whole job is answering "what is it
        # stuck on?" may not hide that it is cut.
        shown = "; ".join(diag.clip(d, 140, full=".gamebuilder/architecture.json")
                           for d in defects[:4])
        note = shown or "the four gates could not reach a verdict"
        if len(defects) > 4:
            note += (f" (+{len(defects) - 4} more defect(s) — .gamebuilder/architecture.json "
                     f"holds them all)")
        livelock.note_unresolved(
            lane="architecture", target=(description or "the game")[:80],
            reason=(f"the contract has not passed its four reviews yet: {note} — the loop keeps "
                    "building against this draft, re-drafts with these exact defects at the next "
                    "feature boundary, and adopts whichever draft passes"))
    except Exception as exc:                                       # noqa: BLE001 - never costs a feature
        log.debug("the unresolved-architecture record could not be written: %s", exc)


def apply_amendment(arch: Architecture, amendment: Amendment, *, scan: Any = None,
                    plan: Any = None) -> tuple[Architecture | None, str, ReviewReport | None]:
    """Put a proposed change to the document, or refuse it with the reason. `(arch, refusal, report)`.

    The three refusals are the whole safety argument for letting an in-flight session edit the
    architecture at all:

    * `amendment-unexplained` — "I made it better" is not a reason;
    * `amendment-untriggered` — nothing was measured. An amendment must cite a `drift()` row, a
      captured artefact or a captured error, because a document that can be edited to match whatever
      the loop typed is not a constraint, it is a transcript;
    * `arch-weakening` — removing a module needs the receipt that named it. This is `core/protocol.py`'s
      "may widen, may not weaken" rule moved next door: adding contracts is free, deleting them is
      what loses the knowledge that somebody considered it.

    On success the candidate carries a **fresh** four-gate review; it is the caller's job to decide
    whether an unready candidate takes force (it must not) or waits as pending.
    """
    why = _clean(amendment.why, 400)
    if len(why) < 20:
        return None, ("amendment-unexplained: an amendment must say why in a sentence a reviewer "
                      "can disagree with (≥20 characters) — 'I made it better' is not a reason"), None
    evidence = [str(e) for e in (amendment.evidence or []) if str(e).strip()]
    if not evidence:
        return None, ("amendment-untriggered: nothing was measured. Name a `drift()` row, a captured "
                      "artefact path or a captured error — the architecture changes when the box "
                      "says it must, not when the author feels like it"), None
    raw = arch.to_dict()
    declared = arch.paths
    for path in amendment.removes:
        want = _clean(path, 160).replace("\\", "/")
        if want not in declared:
            return None, f"arch-unknown: {want} is not in the document", None
        # Two ways the box itself can have asked for this: the evidence the author cites names the
        # file, or the drift table (computed from the real scan) says the file is already gone.
        receipted = any(want in e for e in evidence)
        if not receipted:
            receipted = any(row.startswith(f"missing-script: {want}") for row in drift(arch, scan))
        if not receipted:
            return None, (f"arch-weakening: {want} is being deleted and nothing measured asked for "
                          "it. Name the drift row, the failing capture or the error that proves this "
                          "module should go — or keep it and change it instead"), None
        # A module that is still load-bearing cannot be lifted by an amendment: the document would
        # go silently uncheckable (a scene driven by nothing, a dependency on a nameless module).
        # Refusing names the dependent, so the author lifts the edge first and the deletion second.
        drivers = [s.path for s in arch.scenes if s.script == want]
        if drivers:
            return None, (f"arch-load-bearing: {want} still drives {', '.join(drivers)} — move the "
                          "scene's script (or amend that scene) before deleting the module"), None
        users = [c.path for c in arch.contracts
                 if c.path != want and want in (c.depends_on or [])]
        if users:
            return None, (f"arch-load-bearing: {', '.join(users)} still depends on {want} — drop "
                          "that edge first, then delete the module it no longer needs"), None
        raw["contracts"] = [c for c in raw["contracts"] if c.get("path") != want]
        raw.setdefault("retired", []).append({"path": want, "why": why,
                                              "evidence": evidence[:3],
                                              "actor": amendment.actor, "ts": amendment.ts})
        for table in ("state_owners", "data_owners", "input_map", "autoloads"):
            raw[table] = {k: v for k, v in (raw.get(table) or {}).items() if v != want}
        for c in raw["contracts"]:
            c["depends_on"] = [d for d in (c.get("depends_on") or []) if d != want]
            c["forbidden_deps"] = [d for d in (c.get("forbidden_deps") or []) if d != want]
    for change in amendment.changes:
        target = _clean(change.get("path"), 160)
        for c in raw["contracts"]:
            if c.get("path") == target:
                for k, val in change.items():
                    if k == "path" or k not in c:
                        continue
                    c[k] = val
                break
        else:
            return None, f"arch-unknown: nothing to change at {target}", None
    for add in amendment.adds:
        if not isinstance(add, dict):
            return None, "arch-invalid: an added contract must be an object", None
        raw["contracts"] = [c for c in raw["contracts"]
                            if c.get("path") != _clean(add.get("path"), 160)] + [add]
    try:
        candidate = validate(raw, description=arch.description, source="amended")
    except ArchError as exc:
        hint = f" — hint: {exc.hint}" if exc.hint else ""
        return None, f"{exc.kind}: {exc}{hint}", None
    report = review(candidate, scan=scan, plan=plan,
                    clock=((lambda: amendment.ts) if amendment.ts else time.time))
    candidate.review = report
    candidate.problems = list(arch.problems)
    return candidate, "", report
