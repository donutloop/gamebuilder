"""Invariants: the rules the game must obey, as data an engine can falsify.

Why this exists
---------------
The loop has always been able to say "the tests pass" and "the frame looks right" while the *logic*
of the game was wrong, because the only statements about logic were prose: an acceptance criterion
reading "the snake cannot win by reversing into itself" is judged by a model, by a reviewer, and by
nobody else. That is the closed-loop failure the 2026 *Frontiers in AI* paper names — "the same AI
that generates a hypothesis may also judge its success, potentially collapsing the distinction
between theory and experiment" — and its prescription is the one this module implements: a
**neurosymbolic scaffold**, a closed vocabulary of machine-checkable rules, each tied to an
instrument that already exists, so that a rule the loop cannot falsify is *refused* rather than
accepted as a vibe.

Three rules that make this worth having
---------------------------------------
* **A closed vocabulary, not arbitrary code.** Every kind here maps to a check the playtest harness
  performs on sampled frames, or to the offline scan. A model-authored predicate it could write
  its way around is not a gate; an unmeasurable claim is refused with `[invariant-invalid]` naming
  the field, exactly like an unmeasurable look target.
* **A self-proving rule is refused.** `conservation: score == score`, `forbidden_value` with an
  empty set, `reachable` with a zero window — those pass by construction, which is the worst kind
  of pass, so validation rejects them rather than flattering the author.
* **An unreported fact is `unevidenced`, never a pass.** The game reports through `GBSpec`
  (`templates/godot/gb_spec.gd`); a project that never calls it does not get a green tick because
  nothing contradicted it. Same rule as `GBFeel.sfx()` and the same one the evidence ledger runs on.

Nothing here decides whether a feature ships. The quality bar reads the verdicts; this module
produces them.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

PASS, FAIL, UNEVIDENCED = "pass", "fail", "unevidenced"

#: kind -> (where it is measured, required args, optional args with defaults, one-line instrument)
#:
#: Adding a kind means adding the check to the engine harness too; a kind listed here with no
#: evaluator is the "capability invented by config" failure the broker lane refuses outright.
VOCAB: dict[str, tuple[str, tuple[str, ...], dict[str, Any], str]] = {
    "monotonic": ("playtest", ("subject",), {"min": None},
                  "the reported fact `subject`, sampled every frame by the harness"),
    "conservation": ("playtest", ("lhs", "rhs"), {"offset": 0.0},
                     "two reported facts compared every frame by the harness"),
    "forbidden_value": ("playtest", ("subject", "forbidden"), {},
                        "the reported fact `subject` never holds a member of `forbidden`"),
    "distinct_members": ("playtest", ("subject",), {},
                         "the reported list `subject` never holds a duplicate"),
    "guarded_transition": ("playtest", ("subject", "from_state", "to_state", "guard"), {},
                           "the reported state `subject` goes `from_state`→`to_state` only while `guard` held"),
    "event_after_input": ("playtest", ("event", "actions"), {},
                          "the reported event `event` only ever follows a press of one of `actions`"),
    "reachable": ("playtest", ("event",), {"within_frames": 0},
                  "the reported event `event` is observed at least once in the schedule"),
    "input_mapped": ("offline", ("actions",), {},
                     "the parsed [input] section of project.godot"),
    "nodes_exist": ("offline", ("nodes",), {},
                    "the offline scene scan"),
    "no_project_errors": ("offline", (), {},
                          "the engine log of the run being judged, filtered to project paths"),
}

#: Args whose values must be lists of strings, so a typo is caught here rather than in the engine.
_LIST_ARGS = ("forbidden", "actions", "nodes")

#: Which argument of each kind names the fact the game must **report** for the rule to be measurable.
#: This is the vocabulary's own statement of "what does this rule need somebody to report", and it is
#: exported because the architecture's `coverage` gate asks exactly that question of every rule the
#: design wrote. It used to ask only for `subject`, which refused a well-written `event_after_input`
#: (whose reported fact is its `event`) with `rule-subjectless` — a defect the author could not lift,
#: since the rule lane requires `event` and *never* reads a `subject` for that kind. Two lanes, two
#: answers to "what is reported here?": the table now has one owner (the same argument as
#: `chips.WRITE_TOOLS` being imported by the factory rather than restated).
REPORTED: dict[str, tuple[str, ...]] = {
    "monotonic": ("subject",),
    "conservation": ("lhs", "rhs"),
    "forbidden_value": ("subject",),
    "distinct_members": ("subject",),
    "guarded_transition": ("subject",),
    "event_after_input": ("event",),
    "reachable": ("event",),
    # Offline kinds: the scan and the engine log report these, the game does not.
    "input_mapped": (),
    "nodes_exist": (),
    "no_project_errors": (),
}


def reported_names(rule: dict[str, Any] | Any) -> list[str]:
    """The facts a rule obliges some module to report, in the order the rule names them.

    Reads both spellings (nested `args`, or the flat strict-schema object) and skips empty ones, so
    "nobody named it" is distinguishable from "this kind needs no reporter" — the first is a defect
    somebody can fix, the second is nothing to check.
    """
    raw = rule if isinstance(rule, dict) else getattr(rule, "args", None) or {}
    args = dict(raw.get("args") or {}) if isinstance(raw, dict) else {}
    kind = str((raw.get("kind") if isinstance(raw, dict) else getattr(rule, "kind", "")) or "")
    out: list[str] = []
    for name in REPORTED.get(kind, ()):
        val = args.get(name) if name in args else (raw.get(name) if isinstance(raw, dict) else None)
        if val in (None, "", [], {}, ()):
            val = getattr(rule, name, None) if not isinstance(rule, dict) else None
        text = " ".join(str(val if val is not None else "").split())
        if text and text not in out:
            out.append(text)
    return out

#: Every field name any kind uses. The design phase asks the model for a **flat** rule object (a
#: strict json_schema needs a closed shape, and the closed shape is this union), while hand-written
#: and file-loaded rules use a nested `args`. Both arrive here; the vocabulary decides what is needed.
_ALL_FIELDS: tuple[str, ...] = tuple(sorted(
    {n for (_lane, req, opt, _i) in VOCAB.values() for n in list(req) + list(opt)}))


class InvariantError(ValueError):
    """A rule that cannot be checked. `kind` is a stable string; the message names the field."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


@dataclass
class Invariant:
    """One falsifiable statement about the running game."""

    id: str
    kind: str
    text: str
    args: dict[str, Any] = field(default_factory=dict)
    source: str = "plan"                 # plan | author | default | harness
    feature: str = ""

    @property
    def measured_by(self) -> str:
        return VOCAB[self.kind][3]

    @property
    def lane(self) -> str:
        return VOCAB[self.kind][0]

    def fingerprint(self) -> str:
        """Stable identity: the same rule about the same subject is the same rule, whoever wrote
        it and whenever — which is what lets a repeat be counted instead of re-bought."""
        blob = json.dumps({"id": self.id, "kind": self.kind, "args": self.args},
                          sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()[:12]

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "text": self.text, "args": self.args,
                "source": self.source, "feature": self.feature, "check": self.lane,
                "instrument": self.measured_by, "fp": self.fingerprint()}

    def as_rule(self) -> dict[str, Any]:
        """The storable form — what `.gamebuilder/production.json` keeps, so a reload re-validates
        the rule instead of trusting a rendering of it."""
        return {"id": self.id, "kind": self.kind, "text": self.text, "args": dict(self.args),
                "source": self.source, "feature": self.feature}


def _slug(text: str, fallback: str) -> str:
    keep = [c if (c.isalnum() or c in "-_") else "-" for c in str(text or "").strip().lower()]
    out = "".join(keep).strip("-")
    return (out[:48] or fallback)


def validate(raw: dict[str, Any], *, index: int = 0, source: str = "plan",
             feature: str = "") -> Invariant:
    """One raw claim → an `Invariant`, or a refusal that names what is missing.

    Refusals are the point. A plan field like `{"kind": "fair"}` — a mood, not a rule — must come
    back `[invariant-invalid]` naming the field, or the loop enforces a word and reports it as a
    gate.
    """
    if not isinstance(raw, dict):
        raise InvariantError("invariant-invalid", f"invariant #{index} is not an object")
    kind = str(raw.get("kind") or "").strip().lower()
    if not kind:
        raise InvariantError("invariant-invalid", f"invariant #{index}: `kind` is required")
    if kind not in VOCAB:
        raise InvariantError(
            "invariant-invalid",
            f"invariant #{index}: kind {kind!r} has no instrument; known kinds: "
            + ", ".join(sorted(VOCAB)))
    lane, required, optional, _instrument = VOCAB[kind]
    args_in = dict(raw.get("args") or {})
    # Flat form: the strict-schema answer carries `subject`/`event`/… beside `kind`. Absent and "" are
    # the same thing there (the schema requires every field), so an empty string is not a value.
    for name in _ALL_FIELDS:
        if name not in args_in and name in raw:
            val = raw.get(name)
            if val not in (None, "", [], {}, ()):
                args_in[name] = val
    text = " ".join(str(raw.get("text") or "").split())
    if not text:
        raise InvariantError("invariant-invalid",
                             f"invariant #{index} ({kind}): `text` is required — a rule nobody can "
                             f"read is not a promise the team can implement")

    # An argument the instrument does not read is a claim about something the instrument does not
    # measure. The flat strict-schema form carries every field of the schema beside `kind` (empty
    # ones are dropped above), so only what the author *named inside `args`* is held to this — a
    # `direction: decreasing` silently ignored would leave a rule meaning the opposite of what the
    # design promised, and a green tick on a rule nobody wrote is rule 21's whole objection.
    named = raw.get("args") if isinstance(raw.get("args"), dict) else {}
    stray = [k for k in named if k not in required and k not in optional]
    if stray:
        raise InvariantError(
            "invariant-invalid",
            f"invariant #{index} ({kind}): {', '.join(f'`{k}`' for k in sorted(stray))} "
            f"is not something this instrument reads — it takes "
            f"{', '.join('`' + k + '`' for k in list(required) + list(optional)) or '(no arguments)'}. "
            f"A dropped argument is a promise the harness cannot check: use a kind that measures it, "
            f"or remove it")
    if "min" in args_in and args_in["min"] is not None:
        try:
            float(str(args_in["min"]).strip())
        except (TypeError, ValueError):
            raise InvariantError("invariant-invalid",
                                 f"invariant #{index} ({kind}): `min` must be a number, not "
                                 f"{args_in['min']!r} — a floor that cannot be compared is not a floor")

    args: dict[str, Any] = {}
    for name in required:
        if name not in args_in or args_in[name] in (None, "", [], {}):
            raise InvariantError("invariant-invalid",
                                 f"invariant #{index} ({kind}): `{name}` is required — it names the "
                                 f"thing the {lane} lane measures")
        args[name] = args_in[name]
    for name, default in optional.items():
        args[name] = args_in.get(name, default)
    for name in _LIST_ARGS:
        if name in args:
            vals = args[name]
            if isinstance(vals, str):
                vals = [p.strip() for p in vals.split(",") if p.strip()]
            if not isinstance(vals, (list, tuple)) or not vals:
                raise InvariantError("invariant-invalid",
                                     f"invariant #{index} ({kind}): `{name}` must be a non-empty "
                                     f"list — an empty one is vacuously true, which is not a check")
            args[name] = [str(v) for v in vals]

    # --- self-proving rules: the pass-by-construction cases, refused rather than credited ------
    if kind == "conservation":
        lhs, rhs = str(args["lhs"]).strip(), str(args["rhs"]).strip()
        offset = float(args.get("offset") or 0.0)
        if lhs == rhs and offset == 0.0:
            raise InvariantError("invariant-invalid",
                                 f"invariant #{index} (conservation): `lhs` and `rhs` are the same "
                                 f"value — `x == x` passes by construction, so it proves nothing")
    if kind == "reachable":
        try:
            within = int(args.get("within_frames") or 0)
        except (TypeError, ValueError):
            raise InvariantError("invariant-invalid",
                                 f"invariant #{index} (reachable): `within_frames` must be a number")
        if within <= 0:
            raise InvariantError("invariant-invalid",
                                 f"invariant #{index} (reachable): `within_frames` must be > 0 — "
                                 f"a liveness rule with no window is an absence of measurement, not "
                                 f"a budget")
    if kind == "monotonic":
        mn = args.get("min")
        if mn is not None:
            try:
                args["min"] = float(mn)
            except (TypeError, ValueError):
                raise InvariantError("invariant-invalid",
                                     f"invariant #{index} (monotonic): `min` must be a number")
    if kind == "conservation":
        try:
            args["offset"] = float(args.get("offset") or 0.0)
        except (TypeError, ValueError):
            raise InvariantError("invariant-invalid",
                                 f"invariant #{index} (conservation): `offset` must be a number")

    ident = _slug(raw.get("id") or f"{kind}-{args.get('subject') or args.get('event') or ''}",
                  f"{kind}-{index}")
    return Invariant(id=ident, kind=kind, text=text, args=args, source=source, feature=feature)


def validate_all(raws: Iterable[dict[str, Any]], *, source: str = "plan",
                 feature: str = "") -> tuple[list[Invariant], list[str]]:
    """Never half a set: a bad rule is a named problem, the good ones still land."""
    out: list[Invariant] = []
    problems: list[str] = []
    seen: set[str] = set()
    for i, raw in enumerate(raws or []):
        try:
            inv = validate(raw, index=i, source=source, feature=feature)
        except InvariantError as exc:
            problems.append(f"{exc.kind}: {exc}")
            continue
        fp = inv.fingerprint()
        if fp in seen:
            problems.append(f"invariant-duplicate: {inv.id} repeats a rule already in the plan")
            continue
        seen.add(fp)
        out.append(inv)
    return out, problems


# --------------------------------------------------------------------------- plan → rules
_SUBJECT_HINTS: tuple[tuple[tuple[str, ...], str, dict[str, Any]], ...] = (
    # (keywords found in the description/plan, kind, args template)
    (("score", "point", "cash", "coin"), "monotonic", {"subject": "score"}),
    (("high score", "hi_score", "best"), "monotonic", {"subject": "hi_score"}),
)


def from_plan(plan: Any, description: str = "") -> tuple[list[Invariant], list[str]]:
    """The rules the plan itself commits to, plus the ones its own fields imply.

    Derived rules are only ever derived from something the plan *already named* — an input action
    it listed, a score it promised — never invented to look thorough. A generator that manufactures
    rules for an unknown game is the wish machine `core/generate.py` already refuses to be.
    """
    raws: list[dict[str, Any]] = []
    problems: list[str] = []
    for raw in (getattr(plan, "invariants", None) or []):
        raws.append(dict(raw) if isinstance(raw, dict) else {})

    # A plan that names actions it never maps is a logic bug waiting to be called a design choice.
    actions = [str(a) for a in (getattr(getattr(plan, "tech", None), "input_actions", None) or [])
               if str(a).strip()]
    if actions:
        raws.append({"id": "plan-input-actions-mapped", "kind": "input_mapped",
                     "text": "every action the design lists is actually mapped in the engine",
                     "args": {"actions": actions}, "source": "plan-derived"})

    text = f"{getattr(plan, 'title', '')} {getattr(plan, 'premise', '')} {description}".lower()
    for keywords, kind, args in _SUBJECT_HINTS:
        if any(k in text for k in keywords):
            subject = str(args["subject"])
            raws.append({"id": f"plan-{subject}-monotonic", "kind": kind,
                         "text": f"`{subject}` never decreases during a run",
                         "args": dict(args), "source": "plan-derived"})

    invs, more = validate_all(raws, source="plan")
    problems.extend(more)
    return invs, problems


# --------------------------------------------------------------------------- verdicts
@dataclass
class Verdict:
    """What the instrument said about one rule."""

    id: str
    kind: str
    state: str                                   # pass | fail | unevidenced
    evidence: str = ""
    hint: str = ""
    counterexample: dict[str, Any] = field(default_factory=dict)
    measured_by: str = ""
    #: which instrument the rule was judged on: `engine` (the sampler read the node), `mixed` (some
    #: subjects were node-read, some are the game's account) or `game` (nothing was node-read).
    #: Absence of a *measured* verdict is not `game`, it is no verdict at all — `unevidenced` rows
    #: leave this empty, because there is no number to have come from anywhere.
    via: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "state": self.state, "evidence": self.evidence,
                "hint": self.hint, "counterexample": self.counterexample,
                "measured_by": self.measured_by, "via": self.via}


def _any_numeric(tokens) -> bool:
    """Would any of these tokens ever match a numeric reading at all?

    The positive control's question (rule 30, applied to the rule lane): a prohibition written in a
    unit the observable never reports cannot be *satisfied*, only unfired — and `pass` would read as
    the second thing.
    """
    return any(_num(t) is not None for t in (tokens or ()))


def _num(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f else None                  # NaN never proves anything


#: rule kinds whose subject is a scalar the harness can read off a node itself. `distinct_members`
#: is deliberately absent: its subject is a *list*, the sampler stores scalars only, and a rule that
#: can only be read from the game's own `report_list` stays report-only — and says so, rather than
#: quietly comparing a bag that never had the fact.
SCALAR_RULES = ("monotonic", "conservation", "forbidden_value")


def _provenance(report: dict[str, Any], *names: str) -> tuple[dict[str, Any], str]:
    """Prefer the harness's own reading of each subject; answer `(overrides, via)`.

    `overrides` maps a subject name to the series the sampler read off the live node tree, and is
    consulted before the game's `report` bag by `_series`/`_has`. `via` is what the verdict carries:
    `engine` (every scalar subject in this rule was node-read), `mixed` (some were), or `game`
    (none were, i.e. the rule is being judged on the transcript the author wrote).

    A subject the two instruments disagree about is **not** resolved here: the caller refuses the pair
    (`unevidenced`, naming both numbers), because choosing between the accused's report and the node
    is the judge deciding a story rather than reading a fact.
    """
    from .counterfactual import conflicts, observed_series, stats     # one matcher, one owner
    observed = report.get("observed") if isinstance(report.get("observed"), dict) else {}
    if not observed:
        return {}, "game"
    overrides: dict[str, Any] = {}
    seen_engine = False
    for name in names:
        st, key, _capped = observed_series({"observed": observed}, name)
        if st is None:
            continue
        reported = stats((report.get("values") or {}).get(name)
                         or (report.get("states") or {}).get(name))
        if reported is not None and conflicts(st, reported):
            overrides[str(name)] = {"__contradicted__": {"key": key, "node": st, "report": reported}}
            seen_engine = True
            continue
        overrides[str(name)] = {"__engine__": list(observed[key]), "__key__": key}
        seen_engine = True
    if not seen_engine:
        return {}, "game"
    # `engine` only when *every* scalar subject of the rule was node-read; anything less is `mixed`,
    # which the bar reads as "this rule is still partly a confession" rather than as a pass.
    via = "engine" if len(overrides) == len([n for n in names if n]) else "mixed"
    return overrides, via


def _keys_of(overrides: dict[str, Any], *names: str) -> list[str]:
    """The node paths the instrument read for these subjects — the evidence's citation."""
    return [str((overrides.get(n) or {}).get("__key__")) for n in names
            if (overrides.get(n) or {}).get("__key__")]


def _contradiction(overrides: dict[str, Any], name: str) -> dict[str, Any] | None:
    hit = overrides.get(name) or {}
    return hit.get("__contradicted__")


def _series_from(overrides: dict[str, Any], report: dict[str, Any], name: str) -> list[Any]:
    """The series this rule should be judged on: the instrument's if it read the name."""
    hit = overrides.get(name) or {}
    if "__engine__" in hit:
        return list(hit["__engine__"])
    return _series(report, name)


def _has_any(overrides: dict[str, Any], report: dict[str, Any], name: str) -> bool:
    return bool(overrides.get(name)) or _has(report, name)


def _series(report: dict[str, Any], name: str) -> list[Any]:
    for key in ("values", "states", "lists"):
        blob = report.get(key) or {}
        if name in blob:
            v = blob[name]
            return list(v) if isinstance(v, (list, tuple)) else [v]
    return []


def _has(report: dict[str, Any], name: str) -> bool:
    return any(name in (report.get(key) or {}) for key in ("values", "states", "lists"))


def _witness(overrides: dict[str, Any], *names: str) -> str:
    """The citation suffix: which instrument, and which node it read."""
    keys = _keys_of(overrides, *names)
    if keys:
        return " | measured by the harness (" + ", ".join(keys) + ")"
    return " | reported by the game only" if overrides or True else ""


def _witness_suffix(overrides: dict[str, Any], *names: str) -> str:
    return _witness(overrides, *names)


def _pass(inv: "Invariant", evidence: str, via: str = "game",
          keys: Sequence[str] = ()) -> "Verdict":
    """Render a satisfied rule, saying which instrument was satisfied.

    `measured_by` stays what the vocabulary says; `via` is the new half and it is rendered into the
    *evidence*, not only into the json — a person reading one line on the feed has to be able to tell
    "the box read the node and the counter never fell" from "the game never said otherwise".
    """
    where = f" | measured by the harness" + (f" ({', '.join(keys)})" if keys else "") \
        if via == "engine" else (f" | partly reported by the game" if via == "mixed" else
                                 f" | reported by the game only")
    return Verdict(inv.id, inv.kind, PASS, evidence=evidence + where, measured_by=inv.measured_by,
                   via=via)


def _seq_frames(sequence: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [dict(s) for s in (sequence or [])]


def evaluate(invs: Sequence[Invariant], report: dict[str, Any], *,
             sequence: Sequence[dict[str, Any]] | None = None,
             engine_errors: Sequence[str] | None = None,
             mapped_actions: Sequence[str] | None = None,
             scene_nodes: Sequence[str] | None = None,
             frames_seen: int = 0) -> list[Verdict]:
    """Judge the rules against one sampled run. Absence of a report is `unevidenced`.

    `report` is what `GBSpec` printed: `{values: {name: [per-frame]}, lists: {...}, states: {...},
    events: [{name, frame, ...}]}`. `sequence` is the injected schedule that produced it, so a
    falsification can carry its own repro.
    """
    from .counterfactual import report_hint   # one wording for "report it", one owner
    events = [dict(e) for e in (report.get("events") or [])]
    pressed = [str(s.get("action") or "") for s in (sequence or [])
               if s.get("press") in (True, "true", 1)]
    out: list[Verdict] = []

    def unevidenced(inv: Invariant, missing: str) -> Verdict:
        return Verdict(inv.id, inv.kind, UNEVIDENCED,
                       evidence=f"nothing reported `{missing}` during {frames_seen} sampled frame(s)",
                       hint=report_hint(missing, extra="an unreported rule is not a satisfied one"),
                       measured_by=inv.measured_by)

    for inv in invs:
        a = inv.args
        kind = inv.kind

        # Which instrument the rule is judged on, decided once per rule from its own subjects, so a
        # pass can say whether the box measured it or the game merely asserted it.
        names = tuple(str(a[k]) for k in VOCAB[kind][1] if k in a) if kind in VOCAB else ()
        scalar_subjects = tuple(n for n in names if kind in SCALAR_RULES)
        overrides, via = _provenance(report, *scalar_subjects) if scalar_subjects else ({}, "game")

        def contradicted(name: str) -> Verdict | None:
            hit = _contradiction(overrides, name)
            if not hit:
                return None
            # Not a pass, not a falsification: the rule is unverifiable while two instruments give two
            # answers about the same name, and the game is not on trial for a gauge problem. Same
            # reasoning as the counterfactual lane's `inconclusive`, and the same fix named.
            return Verdict(inv.id, kind, UNEVIDENCED,
                           evidence=(f"`{name}` cannot be judged: the game reports "
                                     f"{hit['report']} while the node ({hit['key']}) holds "
                                     f"{hit['node']} — two instruments, two answers"),
                           hint=report_hint(
                                 name,
                                 # The contradiction's own instruction, in front of the general one: the
                                 # report must be the field the node holds, or it must stop existing.
                                 extra="report the same field the node holds — or stop reporting a copy "
                                       "of it; the loop will not pass a rule on a fact its own sampler "
                                       "contradicts",
                                 # the witness here is the node, so the value must come from the node
                                 call='_spec.call("report", name, node.get(name))'),
                           measured_by=inv.measured_by)

        # The witness is appended centrally, so a falsification cites its instrument the same way a
        # pass does — one renderer for one fact (rule 20's lesson, applied to the *why* of a verdict).
        witness = _witness(overrides, *scalar_subjects) if scalar_subjects else ""

        def cite(text: str) -> str:
            return (text + witness) if (witness and witness not in text) else text

        if kind == "monotonic":
            subject = str(a["subject"])
            bad = contradicted(subject)
            if bad:
                out.append(bad); continue
            if not _has_any(overrides, report, subject):
                out.append(unevidenced(inv, subject)); continue
            series = [v for v in (_num(x) for x in _series_from(overrides, report, subject)) if v is not None]
            drops = [(i, series[i - 1], series[i]) for i in range(1, len(series))
                     if series[i] < series[i - 1] - 1e-9]
            mn = a.get("min")
            below = [(i, v) for i, v in enumerate(series) if mn is not None and v < mn]
            if drops or below:
                i, prev, val = drops[0] if drops else (below[0][0], below[0][1], below[0][1])
                out.append(Verdict(inv.id, kind, FAIL, via=via,
                                   evidence=cite(f"`{subject}` went {prev} → {val} at sample {i}"
                                             + (f"; {len(below)} sample(s) below min {mn}" if below else "")),
                                   hint="a counter that can fall is either a reset path or a "
                                        "double-decrement; prove it with the shrunk sequence",
                                   counterexample={"sequence": _seq_frames(sequence),
                                                   "sample": i, "expected": f">= {prev}",
                                                   "actual": val},
                                   measured_by=inv.measured_by))
            else:
                out.append(_pass(inv, f"`{subject}` held or rose across {len(series)} sample(s)",
                                 via, _keys_of(overrides, subject)))

        elif kind == "conservation":
            lhs, rhs = str(a["lhs"]), str(a["rhs"])
            offset = float(a.get("offset") or 0.0)
            bad = contradicted(lhs) or contradicted(rhs)
            if bad:
                out.append(bad); continue
            if not _has_any(overrides, report, lhs) or not _has_any(overrides, report, rhs):
                missing = lhs if not _has_any(overrides, report, lhs) else rhs
                out.append(unevidenced(inv, missing)); continue
            # A conservation law is one comparison between two *instruments*, not one between a
            # reading and a story — but "the report disagrees with the node" is not automatically a
            # falsification of the law, it is a contradiction about one side of it. So the pair that
            # disagrees is refused (`unevidenced`, naming both numbers) exactly as `monotonic` refuses
            # it, and only a law that both instruments agree on — or that the node itself breaks — is
            # decided. Same judge, same rule, reached through the shared matcher.
            L = [v for v in (_num(x) for x in _series_from(overrides, report, lhs))]
            R = [v for v in (_num(x) for x in _series_from(overrides, report, rhs))]
            n = min(len(L), len(R))
            bad = next((i for i in range(n)
                        if L[i] is None or R[i] is None or abs(L[i] - (R[i] + offset)) > 1e-6), None)
            if bad is not None:
                out.append(Verdict(inv.id, kind, FAIL, via=via,
                                   evidence=cite(f"sample {bad}: `{lhs}`={L[bad]} but `{rhs}`={R[bad]}"
                                             f"{f' + {offset}' if offset else ''}"),
                                   hint="the two are computed from different state; make one the "
                                        "single source of truth and derive the other",
                                   counterexample={"sequence": _seq_frames(sequence),
                                                   "sample": bad,
                                                   "expected": f"{lhs} == {rhs} + {offset}"},
                                   measured_by=inv.measured_by))
            else:
                out.append(_pass(inv, f"`{lhs}` == `{rhs}` + {offset} across {n} sample(s)",
                                 via, _keys_of(overrides, lhs, rhs)))

        elif kind == "forbidden_value":
            subject = str(a["subject"])
            forbidden = {str(x) for x in a["forbidden"]}
            bad = contradicted(subject)
            if bad:
                out.append(bad); continue
            if not _has_any(overrides, report, subject):
                out.append(unevidenced(inv, subject)); continue
            # Judged on the node's own value whenever the sampler read it: a game may report a state it
            # never enters, and it may also report a state it *does* enter while swearing it never does.
            seen = [str(v) for v in _series_from(overrides, report, subject)]
            # Rule 30's positive control, aimed at the rule lane: a prohibition the observable could
            # never satisfy is not a rule that held, it is a rule that was never run. A `score` that
            # only ever reported numbers against `forbidden: ["__never__"]` passes 10,000 samples
            # without the pair ever being comparable — and a pass here buys a quality-gate tick, so
            # the silence has to be named `unevidenced`, with the fix in its hand.
            if seen and all(_num(v) is not None for v in seen) and not _any_numeric(forbidden):
                out.append(Verdict(
                    inv.id, kind, UNEVIDENCED, via=via,
                    evidence=f"`{subject}` only ever reported numbers "
                             f"({', '.join(sorted(set(seen))[:4])}…), and none of the forbidden "
                             f"values ({', '.join(sorted(forbidden))}) is one — the two can never "
                             f"meet, so this rule could not have fired",
                    hint="forbid a value this observable can actually take (a number, or the string "
                         "form the game reports), or state the rule as `monotonic`/`conservation`"))
                continue
            hit = next((i for i, v in enumerate(seen) if v in forbidden), None)
            if hit is not None:
                out.append(Verdict(inv.id, kind, FAIL, via=via,
                                   evidence=cite(f"`{subject}` held {seen[hit]} at sample {hit}"),
                                   counterexample={"sequence": _seq_frames(sequence),
                                                   "sample": hit, "forbidden": sorted(forbidden)},
                                   hint="the value is reachable — guard the write, not the read",
                                   measured_by=inv.measured_by))
            else:
                out.append(_pass(inv, f"`{subject}` never held {sorted(forbidden)} in "
                                      f"{len(seen)} sample(s)", via, _keys_of(overrides, subject)))

        elif kind == "distinct_members":
            subject = str(a["subject"])
            if not _has(report, subject):
                out.append(unevidenced(inv, subject)); continue
            rows = report.get("lists") or {}
            frames = rows.get(subject) or []
            frames = frames if frames and isinstance(frames[0], (list, tuple)) else [frames]
            bad = None
            for i, frame in enumerate(frames):
                members = [str(v) for v in (frame or [])]
                dupes = {m for m in members if members.count(m) > 1}
                if dupes:
                    bad = (i, sorted(dupes)); break
            if bad:
                out.append(Verdict(inv.id, kind, FAIL,
                                   evidence=f"`{subject}` duplicated {bad[1]} at sample {bad[0]}",
                                   counterexample={"sequence": _seq_frames(sequence),
                                                   "sample": bad[0], "duplicates": bad[1]},
                                   hint="self-overlap is the classic growth/off-by-one bug — the "
                                        "shrunk sequence names the move that did it",
                                   measured_by=inv.measured_by))
            else:
                out.append(Verdict(inv.id, kind, PASS,
                                   evidence=f"`{subject}` stayed distinct across {len(frames)} sample(s)",
                                   measured_by=inv.measured_by))

        elif kind == "guarded_transition":
            # `subject` is the *variable* the harness samples (`phase`); from/to are the values it
            # takes. Conflating them is how a rule about a state machine ends up reading a variable
            # named after one of its states and quietly never firing.
            subject, frm, to, guard = (str(a["subject"]), str(a["from_state"]), str(a["to_state"]),
                                       str(a["guard"]))
            if not _has(report, subject):
                out.append(unevidenced(inv, subject)); continue
            if not _has(report, guard):
                out.append(unevidenced(inv, guard)); continue
            states = [str(s) for s in _series(report, subject)]
            guards = [bool(_num(v)) if _num(v) is not None else bool(v)
                      for v in _series(report, guard)]
            bad = None
            for i in range(1, len(states)):
                if states[i] == to and states[i - 1] == frm:
                    g = guards[i - 1] if i - 1 < len(guards) else None
                    if not g:
                        bad = i; break
            if bad is not None:
                out.append(Verdict(inv.id, kind, FAIL,
                                   evidence=f"`{frm}` → `{to}` at sample {bad} with `{guard}` false",
                                   counterexample={"sequence": _seq_frames(sequence), "sample": bad,
                                                   "expected": f"{guard} true before the transition"},
                                   hint="the transition is reachable without its precondition — "
                                        "the shrunk sequence is the repro",
                                   measured_by=inv.measured_by))
            else:
                out.append(Verdict(inv.id, kind, PASS,
                                   evidence=f"`{frm}` → `{to}` only observed with `{guard}` true "
                                            f"({len(states)} sample(s))", measured_by=inv.measured_by))

        elif kind == "event_after_input":
            name = str(a["event"])
            allowed = {str(x) for x in a["actions"]}
            fired = [e for e in events if str(e.get("name")) == name]
            if not fired:
                # Nothing to falsify: the rule says *whenever* this happens, that preceded it. A game
                # that never fired the event is unmeasured, not innocent — same rule as a test that
                # asserts nothing.
                out.append(Verdict(
                    inv.id, kind, UNEVIDENCED,
                    evidence=f"`{name}` never fired in {frames_seen} sampled frame(s), so the "
                             f"ordering was never tested",
                    hint=report_hint(name, "event",
                                     extra="otherwise the rule is about a thing the game does not do"),
                    measured_by=inv.measured_by))
                continue
            bad = None
            for e in fired:
                frame = int(e.get("frame") or 0)
                before = [str(s.get("action") or "") for s in (sequence or [])
                          if s.get("press") in (True, "true", 1)
                          and int(s.get("frame") or 0) <= frame]
                if not (set(before) & allowed):
                    bad = (e, before); break
            if bad:
                out.append(Verdict(inv.id, kind, FAIL,
                                   evidence=f"`{name}` fired at frame {bad[0].get('frame')} with no "
                                            f"press of {sorted(allowed)} before it "
                                            f"(pressed: {bad[1] or 'nothing'})",
                                   counterexample={"sequence": _seq_frames(sequence),
                                                   "frame": bad[0].get("frame")},
                                   hint="the event is reachable without the input that should own "
                                        "it — find the other caller",
                                   measured_by=inv.measured_by))
            else:
                out.append(Verdict(inv.id, kind, PASS,
                                   evidence=f"{len(fired)} `event:{name}` occurrence(s), each after "
                                            f"a press of {sorted(allowed)}",
                                   measured_by=inv.measured_by))

        elif kind == "reachable":
            name = str(a["event"])
            within = int(a.get("within_frames") or 0)
            fired = [e for e in events if str(e.get("name")) == name]
            silent = not (report.get("values") or report.get("lists") or report.get("states")
                          or events) and not report.get("reported")
            if not fired:
                # Three different absences, three different sentences: a game that reported nothing at
                # all, a run too short to have reached the window, and a schedule that played long
                # enough and never got there. Only the last one is a broken promise.
                state = UNEVIDENCED if (silent or frames_seen < within) else FAIL
                out.append(Verdict(
                    inv.id, kind, state,
                    evidence=(f"`{name}` never fired in {frames_seen} sampled frame(s)"
                              if state == FAIL else
                              ("the game reported no facts at all, so nothing was testable"
                               if silent else
                               f"only {frames_seen} of the {within} frames the window asks for were "
                               f"sampled")),
                    hint=("the promised outcome is unreachable with the schedule injected — either "
                          f"the rule is wrong or the game cannot get there" if state == FAIL else
                          report_hint(name, "event", extra="and pump enough frames")),
                    counterexample={"sequence": _seq_frames(sequence), "within_frames": within},
                    measured_by=inv.measured_by))
            else:
                out.append(Verdict(inv.id, kind, PASS,
                                   evidence=f"`{name}` fired {len(fired)}× , first at frame "
                                            f"{fired[0].get('frame')} (window {within})",
                                   measured_by=inv.measured_by))

        elif kind == "input_mapped":
            wanted = [str(x) for x in a["actions"]]
            have = {str(x) for x in (mapped_actions or [])}
            missing = [w for w in wanted if w not in have]
            # `None` and `[]` are different instructions: None means the scan could not read [input]
            # at all (proves nothing, in either direction), [] means it read an empty section — which
            # is exactly the bug this rule exists to catch.
            if mapped_actions is None:
                out.append(Verdict(inv.id, kind, UNEVIDENCED,
                                   evidence="the scan could not read [input] at all",
                                   hint="run the offline scan against the real project.godot",
                                   measured_by=inv.measured_by))
            elif missing:
                out.append(Verdict(inv.id, kind, FAIL,
                                   evidence=f"not mapped in [input]: {', '.join(missing)}",
                                   hint="map them in project.godot ([input] with an InputEventKey) "
                                        "or stop calling them actions",
                                   measured_by=inv.measured_by))
            else:
                out.append(Verdict(inv.id, kind, PASS,
                                   evidence=f"all {len(wanted)} listed action(s) are mapped",
                                   measured_by=inv.measured_by))

        elif kind == "nodes_exist":
            wanted = [str(x) for x in a["nodes"]]
            have = {str(x) for x in (scene_nodes or [])}
            missing = [w for w in wanted if w not in have]
            if scene_nodes is None:
                out.append(Verdict(inv.id, kind, UNEVIDENCED, evidence="no scene snapshot",
                                   hint="pass scene_nodes from the scan or the playtest snapshot",
                                   measured_by=inv.measured_by))
            elif missing:
                out.append(Verdict(inv.id, kind, FAIL, evidence=f"missing nodes: {', '.join(missing)}",
                                   hint="build them at runtime *and* name them, or bake them in the "
                                        "scene — a node a test cannot find is a node that does not "
                                        "exist", measured_by=inv.measured_by))
            else:
                out.append(Verdict(inv.id, kind, PASS,
                                   evidence=f"all {len(wanted)} node(s) present",
                                   measured_by=inv.measured_by))

        elif kind == "no_project_errors":
            errs = [str(e) for e in (engine_errors or []) if str(e).strip()]
            if errs:
                out.append(Verdict(inv.id, kind, FAIL,
                                   evidence=f"{len(errs)} project error line(s) in the engine log; "
                                            f"first: {errs[0][:180]}",
                                   hint="fix the first one; the rest usually go with it",
                                   measured_by=inv.measured_by))
            else:
                out.append(Verdict(inv.id, kind, PASS,
                                   evidence="no project-scoped engine errors in the run",
                                   measured_by=inv.measured_by))
    return out


def summarise(verdicts: Sequence[Verdict]) -> dict[str, Any]:
    """The one dict every consumer reads: counts, and the falsifications that carry repros."""
    states = [v.state for v in verdicts]
    passed = [v for v in verdicts if v.state == PASS]
    return {"total": len(verdicts),
            "passed": len(passed),
            # How many of the passes the instrument was able to check itself. A pass is a green tick;
            # a *node-read* pass is evidence, and the chip/bar must be able to tell the two apart
            # without opening the capture (rule 25's one-renderer-per-fact rule).
            "passed_engine": sum(1 for v in passed if str(v.via or "").startswith("engine")),
            "failed": states.count(FAIL),
            "unevidenced": states.count(UNEVIDENCED),
            "green": bool(verdicts) and states.count(PASS) == len(verdicts),
            "falsifications": [v.as_dict() for v in verdicts if v.state == FAIL],
            "unmeasured": [v.as_dict() for v in verdicts if v.state == UNEVIDENCED]}


# --------------------------------------------------------------------------- shrinking
def shrink(sequence: Sequence[dict[str, Any]], fails: Callable[[list[dict[str, Any]]], bool],
           *, max_steps: int = 24) -> tuple[list[dict[str, Any]], int]:
    """Delta-debug the injected schedule down to the shortest one that still falsifies.

    A counterexample the size of the run is a bug report nobody reproduces; the 2026 paper's
    "multi-level validation" is worth nothing if the falsification cannot be replayed. So: try
    dropping half, then quarters, then single steps, keeping any reduction that still fails.
    Deterministic — the schedule is data, and the same schedule must produce the same bug — and
    bounded by `max_steps`, because a shrink that runs away is a wedge wearing a debug coat.
    """
    current = [dict(s) for s in (sequence or [])]
    if not current or not fails(list(current)):
        return list(current), 0
    tried = 0
    chunk = max(1, len(current) // 2)
    while chunk >= 1 and tried < max_steps:
        i = 0
        while i < len(current) and tried < max_steps:
            candidate = current[:i] + current[i + chunk:]
            tried += 1
            if candidate and fails(list(candidate)):
                current = candidate            # the smaller repro is the new truth
            else:
                i += chunk
        chunk //= 2
    return current, tried


def prefix_trim(sequence: Sequence[dict[str, Any]], frame: int) -> list[dict[str, Any]]:
    """The sound half of shrinking, for free: nothing injected *after* the falsifying frame can have
    caused it, so the counterexample is the schedule up to that frame.

    Sound precisely because `gb_specrun.gd` freezes the game's RNG per trial (`seed()`). Without that
    guarantee, trimming a prefix would be a guess about a roll of the dice and the harness would ship
    a repro that does not repro. Removing a step from the *middle* needs a replay per candidate, so
    deep shrinking stays opt-in in the tool and is billed as the engine boots it costs.
    """
    return [dict(s) for s in (sequence or []) if int(s.get("frame") or 0) <= frame]
