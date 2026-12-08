"""The design the loop is held to: every aspect of *this* game, decided before the first feature.

An autonomous team given a sentence ("a neon snake that eats light") and no design produces the same
game every time: grey boxes, three scripts, a camera it never thought about, and a roadmap of
features that were never about anything. The roadmap lane knows how to order work; it has never
known what the work was *for*. This module is that missing decision, made once per session from the
operator's sentence and believed only as data.

Why a phase and not a prompt: the alternative is five amnesiac roles each inventing their own
answer. The designer writes a GDD, the engineer builds a different game, QA verifies a third, and
the reviewer — who was handed nobody's plan — approves the mismatch. So style, asset strategy,
technical architecture and the milestone order are decided **once**, by one strict-schema call, and
then read by every role from one file (`core/blackboard.py` ships it in the shared brief as data
that grants nothing, exactly like STATE.md).

Every field is here because an existing instrument can fail it. That is the whole test of whether a
field belongs in a plan this box writes:

| field                     | who can say no to it
| --------------------------- -----------------------------------------------------------
| look / palette / post      | `core/vision.py` critiques a captured frame against it, and
|                            | `core/art_direction.py` already refuses an unmeasurable look target
| fps / frame_ms / draw calls| `core/quality.py` at the `aaa` bar (absence is a breach, never a pass)
| triangles / texture px     | `core/assets.py` measures the files; `core/library.py` re-measures
|                            | what was borrowed
| hit-stop / shake / sfx     | `core/feel.py` reads an instrumented playtest, not a description
| licences                   | `core/library.py` refuses a licence off `cfg.library.licenses`
| input actions              | `godot_project.scan_project` parses `[input]`; the objective lane
|                            | refused to call a game playable while the section was empty
| acceptance per milestone   | `core/acceptance.py` answers criterion by criterion; a milestone
|                            | with nothing agreed has no oracle and is refused here

Stored as `.gamebuilder/production.json` (the machine truth, fingerprinted) and rendered to
`docs/PRODUCTION.md` (the human truth, generated — never hand-written beside the data, same rule as
`docs/ART_BIBLE.md`). A plan is designed once per **session**: a resumed session reuses the plan it
is mid-way through building, because re-designing the game the operator is currently steering is
not "from scratch", it is amnesia with a GPU bill. `--new` archives the session and designs again.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from .invariants import VOCAB as _INV_VOCAB, from_plan as rules_from_plan
from .invariants import validate_all as validate_rules
from .counterfactual import VOCAB as _CF_VOCAB
from .counterfactual import validate_all as validate_claims

#: the falsifiable rule kinds the design phase may ask for. Exported so a prompt, a refusal message
#: and the playtest lane all name the same closed vocabulary rather than three near-copies of it.
INVARIANT_KINDS = tuple(sorted(_INV_VOCAB))

#: the causal kinds `godot_cli_perturb` can intervene on (§3.1's counterfactual instrument). Same
#: discipline as `INVARIANT_KINDS`: one list, quoted by the prompt, the refusal and the lane.
CAUSAL_KINDS = tuple(sorted(_CF_VOCAB))
#: every field any causal kind reads, plus the two the judge also reads — the flat shape a strict
#: json_schema needs and the shape `core/counterfactual.validate` accepts.
#: The `2` fields belong to `factorial_effect`: the second lever of a four-arm design. They are flat and
#: stringly-typed for the same reason as the rest — a strict json_schema needs a closed shape — and
#: `counterfactual._factors` is the one place that assembles them into factors (and refuses one factor,
#: three factors, a repeated factor, and a factor that sets the very name the claim is about).
CAUSAL_FIELDS: tuple[str, ...] = ("node", "property", "value", "setting", "action", "observable",
                                  "predict", "expect", "tolerance", "hold_frames", "baseline",
                                  "node2", "property2", "value2", "setting2", "action2")

PATH = ".gamebuilder/production.json"
DOC = "docs/PRODUCTION.md"

#: what a first pass looks like when nobody has designed the game yet. Opinionated on purpose: a
#: blank plan is how a loop ends up shipping flat-lit grey boxes and calling them a prototype.
DEFAULT_PALETTE = ("#0b0f1a", "#1b2b4a", "#3fd6c9", "#ffd166", "#ef476f")
DEFAULT_PERF = {"fps": 60, "frame_ms_p95": 16.7, "draw_calls": 220, "triangles": 180_000}
DEFAULT_FEEL = {"hit_stop_ms": 60, "shake_amplitude_max": 8.0, "sfx_per_player_action": 1}

#: the kinds the asset lanes can actually produce or legitimately borrow. A plan that asks for
#: photogrammetry on one GB10 is not ambitious, it is a promise nobody can keep (`TODO.md`).
KINDS = ("mesh", "prop", "environment", "character", "texture", "material", "hdris",
         "audio", "sprite", "ui", "vfx")
UNREACHABLE = ("photogrammetry", "mocap", "motion capture", "4k scan", "scanned asset")

HEX_RE = re.compile(r"^#?[0-9a-fA-F]{6}$")
ACTION_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
NUMBER_RE = re.compile(r"\d")

PLAN_SYSTEM = (
    "You are the supervisor of a one-node game studio designing a game from scratch.\n"
    "You are not writing a mood board. Every field must be something an instrument can fail:\n"
    "a number a playtest samples, a triangle budget a file is measured against, a licence an\n"
    "allowlist either contains or does not, an input action the engine can parse, an acceptance\n"
    "criterion a reviewer can answer yes or no to. Anything you cannot picture a machine checking\n"
    "must not be in the answer. `invariants` are the rules the game must obey, and they are what\n"
    "separates a game that passes tests from a game whose logic is right: name only rules an\n"
    "instrument can falsify (see the listed kinds), and state them so one randomised playtest could\n"
    "prove you wrong. A rule you cannot falsify must not be in the answer. Answer with the requested\n"
    "JSON object and nothing else."
)

SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "logline", "look", "palette", "post", "perf", "feel",
                 "assets", "tech", "milestones", "invariants", "causal_claims"],
    "properties": {
        "title": {"type": "string"},
        "logline": {"type": "string"},
        "look": {"type": "string"},
        "palette": {"type": "array", "items": {"type": "string"}},
        "post": {"type": "array", "items": {"type": "string"}},
        "perf": {"type": "object", "additionalProperties": False,
                 "required": ["fps", "frame_ms_p95", "draw_calls", "triangles"],
                 "properties": {"fps": {"type": "number"}, "frame_ms_p95": {"type": "number"},
                                "draw_calls": {"type": "number"}, "triangles": {"type": "number"}}},
        "feel": {"type": "object", "additionalProperties": False,
                 "required": ["hit_stop_ms", "shake_amplitude_max", "sfx_per_player_action"],
                 "properties": {"hit_stop_ms": {"type": "number"},
                                "shake_amplitude_max": {"type": "number"},
                                "sfx_per_player_action": {"type": "number"}}},
        "assets": {"type": "object", "additionalProperties": False,
                   "required": ["generate", "borrow", "blockout", "licences"],
                   "properties": {"generate": {"type": "array", "items": {"type": "string"}},
                                  "borrow": {"type": "array", "items": {"type": "string"}},
                                  "blockout": {"type": "array", "items": {"type": "string"}},
                                  "licences": {"type": "array", "items": {"type": "string"}}}},
        "tech": {"type": "object", "additionalProperties": False,
                 "required": ["scenes", "systems", "data", "input_actions"],
                 "properties": {"scenes": {"type": "array", "items": {"type": "string"}},
                                "systems": {"type": "array", "items": {"type": "string"}},
                                "data": {"type": "array", "items": {"type": "string"}},
                                "input_actions": {"type": "array", "items": {"type": "string"}}}},
        "milestones": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["name", "playable_claim", "acceptance", "verify"],
            "properties": {"name": {"type": "string"}, "playable_claim": {"type": "string"},
                           "acceptance": {"type": "array", "items": {"type": "string"}},
                           "verify": {"type": "string"}}}},
        # One flat object per rule, every field a string. Not taste: a strict json_schema needs a
        # closed shape, and the closed shape here is the union of the vocabulary's fields —
        # `core/invariants.py` decides which of them a given `kind` actually requires, and refuses
        # the rule when the field it measures is missing. Lists arrive comma-separated.
        "invariants": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["kind", "text", "subject", "forbidden", "actions", "nodes",
                         "lhs", "rhs", "offset", "from_state", "to_state", "guard",
                         "event", "within_frames", "min"],
            "properties": {
                "kind": {"type": "string"}, "text": {"type": "string"},
                "subject": {"type": "string"}, "forbidden": {"type": "string"},
                "actions": {"type": "string"}, "nodes": {"type": "string"},
                "lhs": {"type": "string"}, "rhs": {"type": "string"},
                "offset": {"type": "string"}, "from_state": {"type": "string"},
                "to_state": {"type": "string"}, "guard": {"type": "string"},
                "event": {"type": "string"}, "within_frames": {"type": "string"},
                "min": {"type": "string"}}}},
        # The counterfactual half (§3.1: "counterfactual exploration, the construction of alternative
        # worlds that could reveal latent causal mechanisms"). A hypothesis is only worth designing if
        # an intervention can fail it, so the shape is closed here too and `core/counterfactual.py`
        # refuses the ones that cannot move: no observable, a magnitude prediction about a fact the
        # game reports as text, a lever set to the value it already holds. Flat strings for the same
        # reason `invariants` is flat: a strict json_schema needs a closed shape.
        "causal_claims": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["kind", "text", "node", "property", "value", "setting", "action",
                         "observable", "predict", "expect", "tolerance", "hold_frames",
                         "baseline"],
            "properties": {"kind": {"type": "string"}, "text": {"type": "string"},
                           "node": {"type": "string"}, "property": {"type": "string"},
                           "value": {"type": "string"}, "setting": {"type": "string"},
                           "action": {"type": "string"}, "observable": {"type": "string"},
                           "predict": {"type": "string"}, "expect": {"type": "string"},
                           "tolerance": {"type": "string"}, "hold_frames": {"type": "string"},
                           "baseline": {"type": "string"}}}},
    },
}


class PlanError(ValueError):
    """A plan that cannot mean anything. Raise with the field named; never coerce silently."""

    def __init__(self, kind: str, message: str, hint: str = "") -> None:
        super().__init__(f"{message}" + (f" — {hint}" if hint else ""))
        self.kind = kind
        self.hint = hint


# ------------------------------------------------------------------------ data
@dataclass
class Perf:
    fps: float
    frame_ms_p95: float
    draw_calls: int
    triangles: int


@dataclass
class Feel:
    hit_stop_ms: float
    shake_amplitude_max: float
    sfx_per_player_action: int


@dataclass
class Assets:
    generate: list[str] = field(default_factory=list)
    borrow: list[str] = field(default_factory=list)
    blockout: list[str] = field(default_factory=list)
    licences: list[str] = field(default_factory=list)


@dataclass
class Tech:
    scenes: list[str] = field(default_factory=list)
    systems: list[str] = field(default_factory=list)
    data: list[str] = field(default_factory=list)
    input_actions: list[str] = field(default_factory=list)


@dataclass
class Milestone:
    name: str
    playable_claim: str
    acceptance: list[str] = field(default_factory=list)
    verify: str = ""


@dataclass
class Plan:
    """The design, as decided. `source` says who decided it; `problems` says what was refused."""

    title: str
    logline: str
    look: str
    palette: list[str]
    post: list[str]
    perf: Perf
    feel: Feel
    assets: Assets
    tech: Tech
    milestones: list[Milestone]
    #: the rules the game must obey, already validated against `core/invariants.VOCAB`. Empty is
    #: legal (a non-interactive demo has none) but not flattering: the quality bar reads absence as
    #: an unpoliced game, never as a game with nothing to break.
    invariants: list[dict[str, Any]] = field(default_factory=list)
    #: what the design claims *causes* what, validated against `core/counterfactual.VOCAB`. These are
    #: the hypotheses `godot_cli_perturb` intervenes on. Empty is legal — but a game nobody has a
    #: causal hypothesis about is a game the loop only ever observes, which is the self-referential
    #: loop the paper says drifts. Nothing is generated to fill it: an invented hypothesis is the
    #: same failure as an invented todo (`core/generate.py`), so absence is named, never dressed up.
    causal_claims: list[dict[str, Any]] = field(default_factory=list)
    description: str = ""
    source: str = "model"                 # model | default | file
    problems: list[str] = field(default_factory=list)
    #: what the design actually cost. Billed by the caller (`core/metrics.py`), because a completion
    #: nobody paid for is how a run's cost block starts printing confident zeros.
    cost: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d

    def fingerprint(self) -> str:
        """Identity of the *design*, not of the file. A review stamped with this must go stale when
        the palette or a budget moves, exactly as an art-bible change invalidates frame reviews."""
        # `cost` is not part of the design: re-asking the same question costs different tokens, and a
        # fingerprint that moved would invalidate frame reviews that have nothing to do with tokens.
        core = {k: v for k, v in self.to_dict().items()
                if k not in ("source", "problems", "cost")}
        blob = json.dumps(core, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]

    def _source_line(self) -> str:
        """Who decided this design, said out loud.

        This line exists because a run that fell back to the generic default looked byte-identical
        to a run that had been designed. One session asked for “a 3D neon snake” and got
        `title Locked — A short, legible game about locked`, three generic milestones and no causal
        claim, and every gate that ran afterwards was aimed at a game nobody described — while the
        feed printed the fallback's look and budget as if they were the answer. `source` was already
        in the file; it just had no voice.
        """
        if self.source == "model":
            return "who    the model's own answer, kept only where an instrument can fail it"
        if self.source == "default":
            return ("who    NOBODY — this is the enforceable FALLBACK design, not a design for this "
                    "game; the refusals below say why the model's answer was not used")
        return "who    reused from `.gamebuilder/production.json` (this session's earlier design)"

    def headline(self) -> list[str]:
        """The plan in the lines an operator should see before a GPU starts burning."""
        a = self.assets
        causal_kinds = sorted({str(c.get("kind", "?")) for c in self.causal_claims})
        causal_line = ("causal  " + (f"{len(self.causal_claims)} hypothesis(es): "
                                     f"{', '.join(causal_kinds)}" if causal_kinds else
                                     "none — nothing in this game has an explanation anyone intends "
                                     "to test"))
        return [
            f"title   {self.title} — {self.logline}"[:150],
            self._source_line()[:170],
            f"look    {self.look}"[:150],
            f"budget  {self.perf.fps:g} fps · p95 {self.perf.frame_ms_p95:g} ms · "
            f"{self.perf.draw_calls} draws · {self.perf.triangles:,} tris · palette "
            f"{len(self.palette)}",
            f"assets  make {', '.join(a.generate) or '—'} · borrow "
            f"{', '.join(a.borrow) or 'nothing'} "
            f"({', '.join(a.licences) or 'no licences'})",
            f"tech    {len(self.tech.scenes)} scenes · {len(self.tech.systems)} systems · "
            f"input {', '.join(self.tech.input_actions) or 'none named'}",
            f"plan    {len(self.milestones)} milestones, first is "
            f"{self.milestones[0].name if self.milestones else '—'}",
            f"rules   {len(self.invariants)} falsifiable "
            f"({', '.join(sorted({r.get('kind', '?') for r in self.invariants})) or 'none'}) "
            f"· {len(self.problems)} refused",
            f"causal  {causal_line[7:]}",
        ]


def _words(items: Any, cap: int, *, lower: bool = False) -> list[str]:
    out: list[str] = []
    for it in items if isinstance(items, list) else []:
        s = " ".join(str(it).split())
        if not s:
            continue
        out.append(s.lower() if lower else s)
        if len(out) >= cap:
            break
    return out


# ------------------------------------------------------------------- validation
def validate(raw: dict[str, Any], *, description: str = "",
             allowed_licences: list[str] | None = None,
             source: str = "model") -> Plan:
    """Accept a design or refuse it, naming the field. Nothing here coerces a bad value into a
    plausible one: a plan the loop believes is a plan a machine can fail against.

    `allowed_licences` is the config's allowlist. Borrowing is the whole point of the library lane
    and the whole source of its licence debt, so an unknown licence is a refusal, not a warning.
    """
    if not isinstance(raw, dict):
        raise PlanError("plan-invalid", "the design came back as something other than an object")

    def bad(field_: str, why: str, hint: str = "") -> PlanError:
        return PlanError("plan-invalid", f"{field_}: {why}", hint or f"fix `{field_}` and ask again")

    def num(field_: str, val: Any, lo: float, hi: float) -> float:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise bad(field_, f"must be a number between {lo:g} and {hi:g}, got {val!r}",
                      "a budget nobody can measure is not a budget")
        v = float(val)
        if not (lo <= v <= hi):
            raise bad(field_, f"{v:g} is outside {lo:g}…{hi:g} on this hardware",
                      "raise the bar deliberately, never by omission")
        return v

    def strs(field_: str, val: Any, cap: int, *, minimum: int = 0) -> list[str]:
        got = _words(val, cap)
        if len(got) < minimum:
            plural = "entry" if minimum == 1 else "entries"
            raise bad(field_, f"needs at least {minimum} {plural}, got {len(got)}")
        return got

    title = " ".join(str(raw.get("title") or "").split())[:80]
    logline = " ".join(str(raw.get("logline") or "").split())[:200]
    look = " ".join(str(raw.get("look") or "").split())[:400]
    if not title:
        raise bad("title", "the game has no name, so no role can tell what it is building")
    if not logline:
        raise bad("logline", "nothing states what the player does, which is what the milestones "
                             "must deliver")
    # Enforceability, not poetry: a look target with no number and no gate-able noun in it is a mood,
    # and `core/art_direction.py` already refuses those. Same rule, one level earlier.
    if not look or not (NUMBER_RE.search(look) or any(
            w in look.lower() for w in ("silhouette", "thumbnail", "palette", "tonemap", "glow",
                                        "occlusion", "reflection", "rim", "contrast"))):
        raise bad("look", f"{look!r} names nothing an instrument can check",
                  "name a number, or the thing a gate measures (silhouette, thumbnail, palette, "
                  "tonemap, glow, occlusion, contrast)")

    palette = _words(raw.get("palette"), 8)
    if len(palette) < 3:
        raise bad("palette", f"needs 3–8 hex colours, got {len(palette)}",
                  "a palette of words is not a palette")
    for c in palette:
        if not HEX_RE.match(c):
            raise bad("palette", f"{c!r} is not #rrggbb", "the VLM compares bytes, not adjectives")
    palette = [c if c.startswith("#") else f"#{c}" for c in (p.lstrip("#") for p in palette)]

    post = strs("post", raw.get("post"), 6, minimum=1)

    perf_raw = raw.get("perf") or {}
    perf = Perf(fps=num("perf.fps", perf_raw.get("fps") if isinstance(perf_raw, dict) else None,
                        15, 240),
                frame_ms_p95=num("perf.frame_ms_p95",
                                 perf_raw.get("frame_ms_p95") if isinstance(perf_raw, dict) else None,
                                 2.0, 200.0),
                draw_calls=int(num("perf.draw_calls",
                                   perf_raw.get("draw_calls") if isinstance(perf_raw, dict) else None,
                                   1, 4000)),
                triangles=int(num("perf.triangles",
                                  perf_raw.get("triangles") if isinstance(perf_raw, dict) else None,
                                  100, 5_000_000)))

    feel_raw = raw.get("feel") or {}
    feel = Feel(hit_stop_ms=num("feel.hit_stop_ms",
                                feel_raw.get("hit_stop_ms") if isinstance(feel_raw, dict) else None,
                                0, 400),
                shake_amplitude_max=num("feel.shake_amplitude_max",
                                        feel_raw.get("shake_amplitude_max")
                                        if isinstance(feel_raw, dict) else None, 0, 60),
                sfx_per_player_action=int(num("feel.sfx_per_player_action",
                                              feel_raw.get("sfx_per_player_action")
                                              if isinstance(feel_raw, dict) else None, 0, 8)))

    araw = raw.get("assets") or {}
    if not isinstance(araw, dict):
        raise bad("assets", "must be an object with generate/borrow/blockout/licences")
    def asset_kinds(field_: str, values: Any, cap: int) -> tuple[list[str], list[str], int]:
        """The asset kinds one list promised, minus the ones no lane can deliver.

        Per item, not per plan — the rule `core/invariants.validate_rules` and
        `core/counterfactual.validate_claims` already follow two fields below: keep what an
        instrument can check, drop what it cannot, and **name** every drop. The dropped lines land
        in `plan.problems`, which reach the feed and the "Refused at design time" section of
        `docs/PRODUCTION.md`, so nothing disappears.

        The reason for the change is a real run: the model answered a neon-snake design whose
        `assets.generate` read `["mesh_snake_head_box", …]` — an asset *name* where a *kind* was
        wanted — and one bad string in a list of eleven killed the entire design, so the session
        spent its life enforcing the generic default's look, palette and milestones against a game
        nobody had designed. Dropping the item cannot loosen anything either: no gate reads these
        lists (`core/assets.py` measures the files, `core/library.py` the receipts), and a word
        that is not a deliverable kind could never have been failed by an instrument in the first
        place. What *is* refused outright is a design that named art and had **every** word of it
        refused across the three lists: that plan states no asset work at all, which is the
        unenforceable-promise case (`assets` below), not a typo in a list.
        """
        named = [str(k).lower() for k in _words(values, cap)]
        kept: list[str] = []
        dropped: list[str] = []
        seen: set[str] = set()
        for k in named:
            if k in seen:
                continue
            seen.add(k)
            if k in UNREACHABLE:
                dropped.append(f"{field_}: {k!r} cannot be produced on this node — one GB10 has no "
                               f"mocap rig, no scanner and no GI farm (see TODO.md); design around "
                               f"it, do not promise it")
            elif k not in KINDS:
                dropped.append(f"{field_}: {k!r} is not something the asset lanes can make or "
                               f"borrow (known kinds: {', '.join(KINDS)})")
            else:
                kept.append(k)
        return kept, [f"{d} [dropped; the rest of the plan stands]" for d in dropped], len(named)

    generate, gen_problems, n_gen = asset_kinds("assets.generate", araw.get("generate"), 8)
    borrow, borrow_problems, n_borrow = asset_kinds("assets.borrow", araw.get("borrow"), 8)
    blockout, blockout_problems, n_block = asset_kinds("assets.blockout", araw.get("blockout"), 6)
    if (n_gen + n_borrow + n_block) and not (generate or borrow or blockout):
        raise bad("assets", "every kind the plan promised art for was refused — "
                            + " | ".join((gen_problems + borrow_problems + blockout_problems)[:3]),
                  "name kinds the lanes can actually deliver: " + ", ".join(KINDS))
    licences = sorted({l.lower() for l in _words(araw.get("licences"), 6)} |
                      {str(l).lower() for l in (araw.get("licenses") or []) if str(l).strip()})
    if borrow and not licences:
        raise bad("assets.licences", "the plan borrows art but names no licence",
                  "borrowed art without an allowlisted licence is licence debt, not an asset")
    if allowed_licences is not None and licences:
        allowed = {str(l).lower() for l in allowed_licences}
        stray = [l for l in licences if l not in allowed]
        if stray:
            raise bad("assets.licences", f"{', '.join(stray)} not in the project's allowlist",
                      f"allowed: {', '.join(sorted(allowed)) or '(none)'} — `core/library.py` will "
                      f"refuse the download either way; name one that is allowed or make it")

    traw = raw.get("tech") or {}
    if not isinstance(traw, dict):
        raise bad("tech", "must be an object with scenes/systems/data/input_actions")
    scenes = strs("tech.scenes", traw.get("scenes"), 12, minimum=1)
    systems = strs("tech.systems", traw.get("systems"), 16, minimum=1)
    data = strs("tech.data", traw.get("data"), 12)
    actions = [a.lower() for a in _words(traw.get("input_actions"), 16)]
    if not actions:
        raise bad("tech.input_actions", "the player can do nothing that the engine can name",
                  "`godot_project.scan_project` reads `[input]`, and the spine will not call a game "
                  "playable while that section is empty — name the mapped actions")
    for a in actions:
        if not ACTION_RE.match(a):
            raise bad("tech.input_actions", f"{a!r} is not a Godot action name",
                      "lowercase letters, digits and underscores, starting with a letter")

    mraw = raw.get("milestones") or []
    milestones: list[Milestone] = []
    for i, m in enumerate(mraw[:8], start=1):
        if not isinstance(m, dict):
            raise bad(f"milestones[{i}]", "must be an object")
        name = " ".join(str(m.get("name") or "").split())[:80]
        claim = " ".join(str(m.get("playable_claim") or "").split())[:240]
        acc = strs(f"milestones[{i}].acceptance", m.get("acceptance"), 6, minimum=1)
        verify = " ".join(str(m.get("verify") or "").split())[:200]
        if not name or not claim:
            raise bad(f"milestones[{i}]", "a milestone needs a name and the claim it makes about "
                                          "what the player can now do")
        if not verify:
            raise bad(f"milestones[{i}].verify",
                      "nothing states how it gets checked",
                      "name the command or tool that proves it; an acceptance answer with no oracle "
                      "is a mood")
        milestones.append(Milestone(name=name, playable_claim=claim, acceptance=acc, verify=verify))
    if not milestones:
        raise bad("milestones", "the plan has no order to work through",
                  "at least one milestone, each with a playable claim, ≥1 acceptance criterion and "
                  "a way to verify it")

    # ------------------------------------------------------------------ the rules the game obeys
    # The paper's neurosymbolic scaffold, applied here: a claim about game logic that no instrument
    # can falsify is refused at the moment it is designed, not absorbed as a vibe and enforced as a
    # gate later. Rules the plan's own fields imply (a named action that must be mapped, a promised
    # score that must not fall) are added by `core/invariants.from_plan`.
    inv_raw = raw.get("invariants") or []
    if not isinstance(inv_raw, list):
        raise bad("invariants", "must be an array of rules, each naming a kind and the subject an "
                               "instrument reads")
    rules, inv_problems = validate_rules(inv_raw, source=source)
    if inv_raw and not rules:
        raise bad("invariants", "every rule was refused — " + " | ".join(inv_problems[:3]),
                  "each rule must use a kind with an instrument ("
                  + ", ".join(sorted(INVARIANT_KINDS)) + ") and name the thing it measures")

    # ---------------------------------------------------------- what the game claims causes what
    # The paper's fourth instrument (§3.1) and its cure for the loop that only observes (§3.2).
    # A hypothesis with no intervention that could fail it is refused here, naming the field, exactly
    # like an unmeasurable look target — and a plan that states *none* is allowed through with the
    # absence on the record, because inventing a causal story for a game nobody has built is the wish
    # machine in another costume.
    cf_raw = raw.get("causal_claims") or []
    if not isinstance(cf_raw, list):
        raise bad("causal_claims", "must be an array of hypotheses, each naming a kind, the "
                                   "intervention and the observable the game must report")
    claims, cf_problems = validate_claims(cf_raw, source=source)
    if cf_raw and not claims:
        raise bad("causal_claims", "every hypothesis was refused — " + " | ".join(cf_problems[:3]),
                  "each claim must use a kind the harness can intervene on ("
                  + ", ".join(sorted(CAUSAL_KINDS)) + "), name the observable GBSpec reports, and "
                  "predict a direction it must move")

    plan = Plan(title=title, logline=logline, look=look, palette=palette, post=post, perf=perf,
                feel=feel, assets=Assets(generate=generate, borrow=borrow, blockout=blockout,
                                         licences=licences),
                tech=Tech(scenes=scenes, systems=systems, data=data, input_actions=actions),
                milestones=milestones, description=" ".join(description.split())[:300],
                source=source)
    for c in claims:
        plan.causal_claims.append(c.as_rule())
    derived, derived_problems = rules_from_plan(plan, description)
    # `seen` starts empty on purpose. Pre-seeding it with the authored rules' own keys made every
    # authored rule look like a duplicate of itself and silently dropped all of them — a plan could
    # then report three rules in its answer and enforce one derived one, which is exactly the
    # quiet-authority bug this lane exists to prevent.
    seen: set[str] = set()
    for rule in [r.as_rule() for r in rules] + [r.as_rule() for r in derived]:
        key = rule["kind"] + "|" + json.dumps(rule.get("args") or {}, sort_keys=True, default=str)
        if key in seen:
            continue
        seen.add(key)
        plan.invariants.append(rule)
    plan.problems.extend(gen_problems + borrow_problems + blockout_problems)
    plan.problems.extend(inv_problems)
    plan.problems.extend(derived_problems)
    plan.problems.extend(cf_problems)
    if not plan.causal_claims:
        plan.problems.append(
            "no causal claim was designed: the loop has no hypothesis about what causes what, so "
            "godot_cli_perturb has nothing to intervene on — an unexplained game is unmeasured, not "
            "understood")
    return plan


# --------------------------------------------------------------------- defaults
def defaults(description: str) -> dict[str, Any]:
    """A first pass that is itself enforceable. Not a stand-in for taste: the loop can keep it and
    every gate still applies, or the operator can `--new` and ask for another design."""
    words = [w for w in re.findall(r"[a-zA-Z]{4,}", description.lower())]
    hook = max(set(words), key=words.count) if words else "the idea"
    return {
        "title": hook.title()[:80],
        "logline": f"A short, legible game about {hook}, playable inside three scenes.",
        "look": ("Reads as a silhouette at 25% brightness; one accent hue against a dark palette, "
                 "ACES tonemap, glow on emissives only, SSAO so contacts are visible."),
        "palette": list(DEFAULT_PALETTE),
        "post": ["ACES tonemap", "glow on emissives > 1.0", "SSAO", "colour grade in shadows"],
        "perf": dict(DEFAULT_PERF),
        "feel": dict(DEFAULT_FEEL),
        "assets": {"generate": ["mesh", "prop", "material"], "borrow": [], "blockout": ["mesh"],
                   "licences": []},
        "tech": {"scenes": ["main.tscn", "arena.tscn", "ui.tscn"],
                 "systems": ["player controller", "score/state machine", "input map",
                             "audio cues", "restart flow"],
                 "data": ["docs/GDD.md", ".gamebuilder/production.json"],
                 "input_actions": ["move_left", "move_right", "confirm", "pause"]},
        "milestones": [
            {"name": "playable core",
             "playable_claim": "the player can move the subject and one verb changes the world",
             "acceptance": ["pressing the mapped actions moves the subject on screen",
                            "the score changes and is visible"],
             "verify": "godot_cli_validate then godot_cli_playtest"},
            {"name": "loop closes",
             "playable_claim": "the game can be won and lost, and restarting takes one press",
             "acceptance": ["a lose state and a win state are both reachable",
                            "confirm restarts without reloading the process"],
             "verify": "godot_cli_test"},
            {"name": "reads like the look",
             "playable_claim": "a captured frame matches the look target when the VLM reviews it",
             "acceptance": ["vision_inspect reports the accent hue and no flat grey box",
                            "the frame meets the perf numbers in this plan"],
             "verify": "godot_cli_screenshot then vision_inspect"},
        ],
        # Deliberately empty, and the reason is the same one `core/counterfactual.from_plan` gives for
        # deriving nothing: a causal story invented for a game nobody has built is the wish machine in
        # a lab coat, and the loop would pay boots testing a hypothesis nobody holds. `validate()` puts
        # the absence on the record in `problems`, and `docs/PRODUCTION.md` says it out loud.
        "causal_claims": [],
        # Nothing invented to look thorough: each rule below is the falsifiable form of a claim this
        # default plan already makes (a score that is visible, a lose state that is reachable, the
        # actions it named). A generator of rules for an unknown game is the wish machine.
        "invariants": [
            {"kind": "monotonic", "text": "the score never falls during a run",
             "subject": "score", "forbidden": "", "actions": "", "nodes": "", "lhs": "", "rhs": "",
             "offset": "", "from_state": "", "to_state": "", "guard": "", "event": "",
             "within_frames": "", "min": ""},
            {"kind": "reachable", "text": "the lose state is reachable while the schedule is played",
             "subject": "", "forbidden": "", "actions": "", "nodes": "", "lhs": "", "rhs": "",
             "offset": "", "from_state": "", "to_state": "", "guard": "", "event": "died",
             "within_frames": "240", "min": ""},
            {"kind": "input_mapped",
             "text": "every action this design names is mapped in the engine",
             "subject": "", "forbidden": "", "actions": "move_left,move_right,confirm,pause",
             "nodes": "", "lhs": "", "rhs": "", "offset": "", "from_state": "", "to_state": "",
             "guard": "", "event": "", "within_frames": "", "min": ""},
        ],
    }


# -------------------------------------------------------------------------- ask
def _extract(blob: str) -> dict[str, Any] | None:
    """The model's answer, or None. Never a partial guess: prose over a refused plan is the
    fail-open this lane replaces."""
    text = (blob or "").strip()
    if not text:
        return None
    try:
        got = json.loads(text)
        return got if isinstance(got, dict) else None
    except Exception:                                           # noqa: BLE001 - try the fences
        pass
    for chunk in reversed(text.split("```")):
        c = chunk.strip()
        if c.startswith("{"):
            try:
                got = json.loads(c)
                if isinstance(got, dict):
                    return got
            except Exception:                                   # noqa: BLE001
                continue
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            got = json.loads(text[start:end + 1])
            return got if isinstance(got, dict) else None
        except Exception:                                       # noqa: BLE001
            return None
    return None


def _retry_feedback(problems: list[str]) -> str:
    """The sentence appended to the prompt when an answer was refused and is asked for again.

    The architecture lane learned this the hard way (rule 37): *an endpoint that answered is asked
    again; one that is down is asked once*. A design refused on one field — `post: []`, a look that
    names nothing — is a draft, not a dead endpoint, and throwing the whole answer away for it is how
    the 2026-12-07 `snake_03122026` run ended up building to the generic fallback (title "Food", no
    causal claim, an idle causal lane) because the model left one array empty. The refusal is quoted
    back verbatim, and the model is told to re-answer the **whole** design, not just the field.
    """
    return ("\n\nYour previous answer was REFUSED by the validator, and the whole design was about "
            "to be thrown away for it. Fix exactly what is named below and answer again with the "
            "complete design — every field, not just the fixed one:\n"
            + "\n".join(f"- {p}" for p in problems)
            + "\nAn empty field is still a field you must answer: give the smallest real value this "
              "game actually has, because a budget or a list nobody filled is a measurement the "
              "gates will read as absent.")


def ask(client, *, description: str, allowed_licences: list[str] | None = None,
        model: str = "", max_tokens: int = 2600,
        retries: int = 1) -> tuple[Plan | None, list[str]]:
    """A strict-schema completion that designs the game, asked again when it is refused.

    Returns `(plan, problems)`. `plan` is None when there is no answer to believe — no client, a
    transport fault, or an answer the validator refuses after the retry budget. It is **never** a
    half-validated plan: a design that cannot be enforced is worse than the default one, because the
    loop will believe whichever file it found.

    `retries` is the number of *re-asks* after a refusal (0 = ask once). A refusal is only ever
    re-asked when the endpoint **answered** — prose instead of JSON, or JSON the validator refuses —
    because that is a draft worth one more round; a transport fault is an outage, and burning it
    through every round is paying for the same nothing. This mirrors the architecture lane's rule 37
    distinction, which the design lane never got: on the live run a single empty `post` array cost
    the entire session its design.
    """
    if client is None or not hasattr(client, "complete"):
        return None, ["no model available to design with"]
    base_prompt = (
        "Design this game from scratch for a single NVIDIA GB10 (one GPU, 60 fps target, "
        "llvmpipe screenshots, local model only).\n\n"
        f"What the operator asked for: {description!r}\n\n"
        "Rules:\n"
        "- `look` must name something a frame review can fail (a number, or silhouette/thumbnail/"
        "palette/tonemap/glow/occlusion/contrast).\n"
        "- `perf` and `feel` are budgets measured by the quality bar and the instrumented playtest. "
        "Zero is not conservative, it is a missing measurement.\n"
        "- `assets.generate` / `assets.borrow` / `assets.blockout` list **kinds, not asset "
        "names**: every item must be exactly one of " + ", ".join(KINDS) + ". "
        "`mesh_snake_head_box` is not a kind — no lane can make one, and the item is dropped when "
        "the design is checked. Name the specific things you need in a milestone instead.\n"
        "- `assets.borrow` only if you also list licences the project allowlists; otherwise make it.\n"
        "- `tech.input_actions` are the mapped action names the engine will parse.\n"
        "- Every milestone states what the player can do, ≥1 acceptance criterion a reviewer can "
        "answer, and how it gets verified.\n"
        "- `invariants` are the logic rules a randomised playtest must not be able to break. Use "
        "only these kinds: monotonic, conservation, forbidden_value, distinct_members, "
        "guarded_transition, event_after_input, reachable, input_mapped, nodes_exist, "
        "no_project_errors — and fill the fields that kind reads (`subject`, `lhs`/`rhs`, "
        "`forbidden`, `actions`, `nodes`, `from_state`/`to_state`/`guard`, `event`, "
        "`within_frames`); leave the rest \"\". Two rules about the same thing is worse than one: "
        "a rule that cannot fail is refused.\n"
        "- `causal_claims` are your **explanations**, not your observations: for each one the loop "
        "will run the same seeded play twice and change exactly one thing between the arms "
        "(`godot_cli_perturb`). Use only these kinds: property_effect (set `node`.`property` to "
        "`value`), setting_effect (set the project setting named by `setting`), input_effect (press "
        "`action` in the perturbed arm only). Every claim must name an `observable` the game reports "
        "through GBSpec and a `predict` of increase, decrease, change, unchanged, above, below or "
        "equals (with a numeric `expect` for the last three). Say what would count as the claim being "
        "WRONG — 'faster should feel better' is a mood, not a hypothesis, and watching a lever move "
        "because you moved it is refused. A claim predicting `unchanged` (or naming a cause you expect "
        "to be inert) is only believed if the experiment has *seen* that observable move somewhere: "
        "pair it with a claim that must move the same observable, or make the game change it during "
        "play, or it comes back `inconclusive` and is charged as untested — a gauge that never left one "
        "value cannot acquit anything. For a mechanism that could plausibly need **two** levers at once "
        "(a combo that only fires with the charge *and* the dash, an upgrade that only matters while the "
        "shield is up) use `factorial_effect` and name the second lever with `node2`/`property2`/`value2` "
        "(or `setting2`, `action2`): the loop then plays the scene four times in one boot — untouched, A, "
        "B, both — and reports what the pair did that neither half did. One lever is not a factorial and "
        "three is eight arms nobody agreed to pay for. 1-3 claims, the ones the game's design actually "
        "rests on."
    )
    t0 = time.time()
    # Named by whoever answered, not by whoever asked: a cost block claiming a model nobody queried
    # is the same fiction as a token count invented for a contributor that reported none. Accumulated
    # across the retry budget, because a design that cost two completions cost two.
    cost = {"calls": 0, "model": model or "", "tokens_in": 0, "tokens_out": 0, "wall_s": 0.0}
    feedback = ""
    problems: list[str] = []
    for attempt in range(max(0, int(retries)) + 1):
        prompt = base_prompt + feedback
        try:
            # NOTE the `model=` that is *not* here. `LLMClient.complete` has never accepted one — this
            # box serves one resident set of weights, and the model is the config's to choose — so every
            # design run in the field died on `TypeError: complete() got an unexpected keyword argument
            # 'model'`, which the broad except below turned into a tidy "refused" line and the loop
            # quietly built to the default plan. The tests missed it because their stub took `**kw`.
            # `AskTests.test_the_call_matches_the_real_clients_own_signature` now checks it against
            # `inspect.signature`, which is the only thing in the room that knows the truth.
            res = client.complete(prompt, system=PLAN_SYSTEM, thinking=False,
                                  max_tokens=max_tokens,
                                  extra={"response_format": {
                                      "type": "json_schema",
                                      "json_schema": {"name": "production_plan",
                                                      "schema": SCHEMA, "strict": True}}})
        except Exception as exc:                                # noqa: BLE001 - no answer is one
            # A transport fault is an outage, not a draft: it is reported, never re-asked.
            return None, [f"the design call failed: {exc}"]
        usage = getattr(res, "usage", None)
        cost["calls"] += 1
        cost["model"] = cost["model"] or str(getattr(res, "model", "") or "")
        cost["tokens_in"] += int(getattr(usage, "prompt_tokens", 0) or 0)
        cost["tokens_out"] += int(getattr(usage, "completion_tokens", 0) or 0)
        cost["wall_s"] = round(time.time() - t0, 2)
        data = _extract(getattr(res, "text", "") or "")
        if not data:
            problems = [f"the design came back as prose, not JSON: "
                        f"{(getattr(res, 'text', '') or '')[:120]!r}"]
            if attempt < retries:
                feedback = _retry_feedback(problems)
                continue
            return None, problems
        try:
            plan = validate(data, description=description,
                            allowed_licences=allowed_licences, source="model")
            plan.cost = cost
            return plan, []
        except PlanError as exc:
            # Refused, not repaired — but a refusal is a draft, so it is asked for again with the
            # refusal quoted back, until the retry budget is spent. The problems go in the artefact
            # so the operator can see *why* the loop is building to the default design instead of the
            # one the model proposed.
            problems = [f"{exc.kind}: {exc}"]
            if attempt < retries:
                feedback = _retry_feedback(problems)
                continue
            return None, problems
    return None, problems


# ------------------------------------------------------------------------ store
class PlanStore:
    """`.gamebuilder/production.json` plus the generated `docs/PRODUCTION.md`."""

    def __init__(self, workspace: Path | str, *, clock: Callable[[], float] | None = None) -> None:
        self.ws = Path(workspace)
        self.path = self.ws / PATH
        self.doc = self.ws / DOC
        self._clock = clock

    # -- read/write
    def load(self) -> Plan | None:
        if not self.path.is_file():
            return None
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:                                        # noqa: BLE001 - corrupt ≠ absent
            return None
        try:
            return validate(raw, description=str(raw.get("description") or ""),
                            allowed_licences=None, source=str(raw.get("source") or "file"))
        except PlanError:
            # A plan written by an older build that no longer validates is *not* a plan: keeping it
            # quietly would hold the loop to a budget nobody can enforce any more.
            return None

    def save(self, plan: Plan) -> Path:
        blob = json.dumps(plan.to_dict(), indent=2, ensure_ascii=False,
                          separators=(",", ": ")) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(blob, encoding="utf-8")
        tmp.replace(self.path)                                   # atomic: a reader never sees half
        self.write_doc(plan)
        return self.path

    def write_doc(self, plan: Plan) -> Path:
        """Generated from the data — a hand-written PRODUCTION.md drifts from the machine truth,
        which is the bug `docs/ART_BIBLE.md` already had and fixed."""
        lines = [f"# Production plan — {plan.title}", "",
                 f"> Generated from `.gamebuilder/production.json` (fingerprint "
                 f"`{plan.fingerprint()}`, source `{plan.source}`). Do not edit this file: change "
                 f"the plan and re-run, or this document becomes a second, contradicting truth.",
                 "", f"*{plan.logline}*", ""]
        if plan.description:
            lines += [f"Asked for: “{plan.description}”", ""]
        lines += ["## Look", "", f"{plan.look}", "",
                  f"Palette: {' '.join(plan.palette)}", "",
                  "Post: " + "; ".join(plan.post), "",
                  "## Budget (measured, not admired)", "",
                  f"- {plan.perf.fps:g} fps, p95 frame {plan.perf.frame_ms_p95:g} ms, "
                  f"{plan.perf.draw_calls} draw calls, {plan.perf.triangles:,} triangles",
                  f"- feel: hit-stop {plan.feel.hit_stop_ms:g} ms, shake ≤ "
                  f"{plan.feel.shake_amplitude_max:g}px, ≥{plan.feel.sfx_per_player_action} SFX "
                  f"per player action", "",
                  "## Assets", "",
                  f"- make: {', '.join(plan.assets.generate) or '—'}",
                  f"- borrow: {', '.join(plan.assets.borrow) or 'nothing'}"
                  f"{' under ' + ', '.join(plan.assets.licences) if plan.assets.licences else ''}",
                  f"- blockout: {', '.join(plan.assets.blockout) or '—'}", "",
                  "## Architecture", "",
                  f"- scenes: {', '.join(plan.tech.scenes)}",
                  f"- systems: {', '.join(plan.tech.systems)}",
                  f"- data: {', '.join(plan.tech.data) or '—'}",
                  f"- input actions: {', '.join(plan.tech.input_actions)}", "",
                  "## Rules the engine can falsify", "",
                  ("_Nobody designed any, so nothing about this game's logic is policed. That is a "
                   "gap in the design, not a clean bill of health._"
                   if not plan.invariants else
                   "Each rule below is checked by `godot_cli_spec` against a seeded randomised "
                   "playtest; a rule the game never reports on comes back "
                   "`unevidenced` — never a pass."),
                  ""]
        for r in plan.invariants:
            args = ", ".join(f"{k}={v}" for k, v in sorted((r.get("args") or {}).items())
                             if v not in (None, "", [], {}))
            lines += [f"- **{r.get('id') or r.get('kind')}** ({r.get('kind')}, measured by "
                      f"{r.get('instrument') or _INV_VOCAB.get(str(r.get('kind')), ('', '', '', '?'))[3]})"
                      f" — {r.get('text')}"
                      + (f" `({args})`" if args else "")]
        lines += ["", "## What the design claims causes what", "",
                  ("_No causal claim was designed. Nothing in this game has an explanation anyone "
                   "intends to test: the loop can observe it, but it cannot ask it a question._"
                   if not plan.causal_claims else
                   "Each claim below is tested by `godot_cli_perturb`: the same seeded play, run "
                   "twice, with one thing changed between the arms. A claim whose lever the engine "
                   "could not move comes back `inconclusive` — never held, never refuted."),
                  ""]
        for c in plan.causal_claims:
            args = ", ".join(f"{k}={v}" for k, v in sorted((c.get("args") or {}).items())
                             if v not in (None, "", [], {}, 0.0))
            lines += [f"- **{c.get('id') or c.get('kind')}** ({c.get('kind')}) — {c.get('text')} "
                      f"`({args})`"]
        lines += ["", "## Milestones", ""]
        for i, m in enumerate(plan.milestones, 1):
            lines += [f"{i}. **{m.name}** — {m.playable_claim}",
                      f"   - verify: `{m.verify}`"]
            lines += [f"   - [ ] {a}" for a in m.acceptance]
            lines += [""]
        if plan.problems:
            lines += ["## Refused at design time", "",
                      "These were asked for and rejected; the loop is building to what remains.", ""]
            lines += [f"- {p}" for p in plan.problems]
            lines += [""]
        self.doc.parent.mkdir(parents=True, exist_ok=True)
        self.doc.write_text("\n".join(lines), encoding="utf-8")
        return self.doc


def design(workspace: Path | str, description: str, *, client: Any = None,
           allowed_licences: list[str] | None = None, force: bool = False,
           store: PlanStore | None = None) -> Plan:
    """The session's design: reuse what this session already decided, otherwise design it now.

    `force` is `--new`: the session is being started from scratch, so the old design goes and a new
    one is asked for. Reusing is not laziness — a resumed session that re-designed the game would
    hold the roles to a different look than the one the features so far were built to.
    """
    store = store or PlanStore(workspace, )
    existing = store.load()
    same = existing is not None and " ".join(existing.description.split()) == \
        " ".join((description or "").split())
    if existing is not None and not force:
        if same:
            return existing
        # The operator typed a different sentence at an existing session (the CLI refuses that
        # combination; a resumed session keeps the description it was designed for).
        # `replace`, not `Plan(**asdict(...))`: asdict recurses, and re-feeding its own output built
        # a Plan whose `perf` was a dict — a plan that renders fine and then crashes the moment a
        # role asks for a number out of it.
        kept = replace(existing, description=" ".join((description or "").split()))
        kept.source = "file"
        kept.problems = list(existing.problems) + [
            "the description typed now differs from the one this plan was designed for; the plan "
            "was kept, because re-designing mid-session would move the target under the features "
            "already built"]
        store.save(kept)
        return kept

    plan, problems = ask(client, description=description, allowed_licences=allowed_licences)
    if plan is None:
        plan = validate(defaults(description), description=description,
                        allowed_licences=allowed_licences, source="default")
        # `extend`, not `replace`: the fallback plan carries its own admissions (no causal claim was
        # designed, any rule the defaults got refused), and overwriting them with the single reason
        # we fell back left `production.json` admitting one fact out of three.
        plan.problems = problems + list(plan.problems)
        plan.cost = {"calls": 0, "tokens_in": 0, "tokens_out": 0, "wall_s": 0.0}
    store.save(plan)
    return plan
