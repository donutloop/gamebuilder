"""Counterfactuals: the loop changes **one** thing on purpose and measures what moved.

Why this exists
---------------
The closed-loop paper (Zenil et al. 2026, *Frontiers in AI*) lists four instruments of inference —
deduction, induction, **abduction** and **counterfactual reasoning** — and insists the last two are
where the epistemic leap lives: "the deeper epistemic leap occurs with abduction … and with
counterfactual exploration, the construction of alternative worlds that could reveal latent causal
mechanisms" (§3.1). §3.2 names the failure of a loop that never intervenes: deprived of
instrumented interaction it "would therefore operate within a self-referential data loop, potentially
leading to epistemic drift", and the cure is "controlled perturbation, measurement, and
recalibration". §3.3 states the payoff — model selection by "the causal or algorithmic efficiency
with which those models explain observations", and reduction to a minimal sufficient representation
that reveals "which parameters and state variables were most responsible for emergent behavior".

This harness already had observation (`godot_cli_playtest`), falsification of rules by playing
(`godot_cli_spec`, `core/invariants.py`), pre-registration (`core/protocol.py`) and recalibration
(`core/metrics.py`, `core/gaps.py`). What it never had was **intervention**: every causal statement
in the loop — "the score goes up because eating makes you grow", "this lever is what controls the
difficulty" — was prose from a model, believed by a model. That is the self-referential loop, one
layer down from the one the paper is about.

So a *causal claim* here is data with a closed vocabulary, and an experiment is two arms of the same
seeded play: the same schedule, the same frozen RNG, one variable deliberately moved. The engine
reports facts only; the judgement is in this file, in one place, offline-testable — the same
"one judge" rule `core/invariants.py` obeys.

What makes the experiment mean something
----------------------------------------
* **An intervention that did not land is `inconclusive`, never `refuted`.** The harness reads the
  property back after setting it. If the engine could not set it — no such property, wrong node,
  an action the project does not map, a setting the build refuses — then "nothing changed" is a fact
  about the instrument. Reporting that as a refuted claim would make the game pay for a broken gauge,
  which is the mistake `core/counterexamples.py` already quarantines an unreliable judge for.
* **A fact the game never reported is `unevidenced`, never `held`.** Same rule as the feel lane and
  the invariant lane: absence is named, not credited.
* **`unevidenced` and `inconclusive` never settle anything either.** A claim closed by a capture that
  could not measure it is a fail-open wearing a receipt. Only a re-measurement that stops refuting
  the claim closes it.
* **A claim that cannot fail is refused at design time**, naming the field: no observable, no
  intervention, a magnitude prediction about a fact the game reports as text, `increase` caused by
  setting a thing to the value it already has.

Attribution is the §3.3 payoff, and it is a report, not a verdict: `attribution()` says which claims
measurably moved which observable, which were inert, which are redundant with each other, and what
the *minimal sufficient set* of levers is. Nothing here can make a feature pass; the quality bar and
the factory read these verdicts, they do not write them.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .gaps import fingerprint

#: **How a fact is reported** — the one wording the whole loop uses to say it, and it is a fact about
#: the engine, not a style choice. Measured on Godot 4.7.2 arm64: a game script that says
#: `GBSpec.report("score", _score)` dies with `Compile Error: Identifier not found: GBSpec` in every
#: `--script` pass (the lint pass, the test lane, `godot_cli_spec`, `godot_cli_perturb`) because GDScript
#: resolves an autoload singleton only when the engine *boots the game*, not when it runs a script. So
#: the shorthand compiled in a real boot and red-lined under every instrument — a game that obeyed the
#: old hint was punished by its own gauge, and a rule nobody could report stayed `unevidenced` forever
#: while the AAA `rules-measured` gate breached. `templates/godot/gb_spec.gd` carries the same snippet
#: for the human, and every hint that says "report it from the game loop" quotes this one (rule 20: one
#: fact, one voice).
#: The literal GDScript the loop teaches, as data rather than as prose, so an engine test can compile
#: **the exact lines the hints tell the author to write**. A hint nobody can execute is a rumour; here
#: the cost of the rumour was every rule the design stated coming back `unevidenced`, because the
#: shorthand does not compile under the instruments that would have measured them.
RECORDER_SNIPPET = (
    "var _spec: Node = null\n"
    "\n"
    "func _ready() -> void:\n"
    "\t_spec = get_node_or_null(\"/root/GBSpec\")\n"
    "\n"
    "func _report() -> void:\n"
    "\tif _spec:\n"
    "\t\t_spec.call(\"report\", \"score\", 0)\n")

#: …and the shorthand that must **not** be taught, kept as data so the same test can prove the gauge
#: really does refuse it (measured: `Compile Error: Identifier not found: GBSpec` under `--script`).
RECORDER_WRONG = '\tGBSpec.report("score", 0)\n'

#: The idiom in the three pieces that compose into a sentence, so a lane needing a different call
#: (`node.get(name)` rather than a local variable) asks for it as an argument instead of doing string
#: surgery on prose — which is how a hint silently stops matching the template it came from.
RECORDER_FETCH = 'fetch it in `_ready()` with `_spec = get_node_or_null("/root/GBSpec")`'
RECORDER_CALL = '_spec.call("report", name, value)'
RECORDER_CAUTION = ('the bare `GBSpec.report(...)` form does not compile in a `--script` pass, and '
                    '`get_node()` with an absolute path is an error outside the tree, so fetch it in '
                    '`_ready()`, not as a field initialiser')


def recorder_idiom(call: str = RECORDER_CALL) -> str:
    """The sentence, with the calling half substituted. `RECORDER_IDIOM` is this with the default."""
    return (f'the recorder is a **node**, not a global: {RECORDER_FETCH} and call it as `{call}`, '
            f'guarded for null — {RECORDER_CAUTION}')


RECORDER_IDIOM = recorder_idiom()


def report_hint(what: str, method: str = "report", *, extra: str = "", call: str = "") -> str:
    """The lane's one sentence for "go and report this fact".

    Fourteen call sites used to write the bare-`GBSpec.` shorthand themselves, each slightly differently,
    and every one of them sent an author to code that could not compile under the instruments. One
    renderer now says it, so the hint and the template cannot drift apart.
    """
    tail = f" — {extra}" if extra else ""
    return (f"report `{what}` where the game changes it: {recorder_idiom(call or RECORDER_CALL)}"
            + (f"; this rule reads `{method}`" if method != "report" else "")
            + tail)

log = logging.getLogger("gamebuilder.counterfactual")

PATH = ".gamebuilder/causal_claims.jsonl"
ARTIFACTS = ".gamebuilder/perturb"
#: The harness's *input*, written next to the captures. It is named here rather than spelled in two
#: places because `harvest` must never read it as evidence: "I wrote down the question" is not
#: "I have the answer", and a lane that confuses the two has invented a measurement.
CLAIMS_FILE = "claims.json"
MAX_RECORDS = 400

#: The four knowledge states. `inconclusive` and `unevidenced` are both *refusals to conclude*, and
#: they are distinct on purpose: one says "the gauge did not work", the other says "the game never
#: told us", and the fix each names is different.
HELD, REFUTED, UNEVIDENCED, INCONCLUSIVE = "held", "refuted", "unevidenced", "inconclusive"

#: kind -> (lane, required args, optional args with defaults, one-line instrument)
#:
#: Adding a kind means adding the intervention to `templates/godot/gb_perturb.gd` as well; a kind
#: listed here with no executor is the "capability invented by config" failure the broker lane
#: refuses outright (`core/broker_lanes.py`), and `tests/test_counterfactual_lane.py` walks both.
VOCAB: dict[str, tuple[str, tuple[str, ...], dict[str, Any], str]] = {
    "property_effect": (
        "engine", ("node", "property", "value", "observable", "predict"),
        {"tolerance": 0.0},
        "the node's own property, set in the live tree and read back, vs the GBSpec series"),
    "setting_effect": (
        "engine", ("setting", "value", "observable", "predict"), {"tolerance": 0.0},
        "ProjectSettings.set_setting read back through the engine, vs the GBSpec series"),
    "input_effect": (
        "engine", ("action", "observable", "predict"), {"tolerance": 0.0, "hold_frames": 6},
        "the action pressed in the perturbed arm only (never in the baseline), vs the GBSpec series"),
    # §3.3's factorial design: **two** interventions, run separately and together, in one boot. This is
    # the one thing the single-lever lane structurally cannot see — "the score only climbs when the pitch
    # *and* the assist are both on" is inert under each lever alone, so the one-variable loop concludes
    # neither is a cause and the reduction drops both. Four arms (baseline / a / b / ab), one seed, one
    # schedule; the second factor's flat fields carry a `2` because the design schema is all-strings.
    "factorial_effect": (
        "engine", ("observable", "predict"),
        # Every lever field is *optional here* and mandatory in one of the two: a factorial is written
        # either as `factors` (nested) or as the flat pair `node`/`property`/`value` + the `2` variants.
        # They must be listed as optional or the "drop what this kind does not read" filter below deletes
        # the first lever and the claim comes back demanding a second one it was never allowed to name.
        {"tolerance": 0.0, "hold_frames": 6, "factors": [],
         "node": "", "property": "", "value": "", "setting": "", "action": "",
         "node2": "", "property2": "", "value2": "", "setting2": "", "action2": ""},
        "two interventions applied alone and together (baseline / a / b / ab) in one boot, vs the GBSpec series"),
}

#: The four arms a factorial claim must have measured. Four short runs inside one engine boot — which
#: is why the design is affordable at all: the boot, not the arm, is what costs.
_FACTOR_ARMS: tuple[str, ...] = ("baseline", "a", "b", "ab")

#: The kinds that name one intervention and can therefore be a *factor* of a factorial claim. A
#: factorial is never a factor of a factorial: eight arms is not a design, it is a budget accident.
_FACTOR_KINDS: tuple[str, ...] = ("property_effect", "setting_effect", "input_effect")
_FACTOR_SUFFIXES: tuple[str, ...] = ("", "2")

#: The closed set of predicted directions. Anything else is refused rather than guessed at.
PREDICTS = ("increase", "decrease", "change", "unchanged", "above", "below", "equals")

#: Args that must be lists of strings, so a typo is caught here rather than in the engine.
_LIST_ARGS: tuple[str, ...] = ()

#: Every field any kind uses. The design phase asks the model for a **flat** claim object (a strict
#: json_schema needs a closed shape, and the closed shape is this union plus `kind`/`text`), while
#: hand-written and file-loaded claims use a nested `args`. Both arrive here; the vocabulary decides.
_ALL_FIELDS: tuple[str, ...] = tuple(sorted(
    {n for (_lane, req, opt, _i) in VOCAB.values() for n in list(req) + list(opt)}))


class CounterfactualError(ValueError):
    """A claim that cannot be tested. `kind` is a stable string; the message names the field."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


# ------------------------------------------------------------------------ numbers
def _num(value: Any) -> float | None:
    """Coerce to a float or answer `None`. A value that is not a number is never read as zero."""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _as_value(raw: Any) -> Any:
    """The engine-side value for an intervention: int, float, bool or string — decided once, here.

    The design schema is all-strings (a strict json_schema needs a closed shape), so `value: "2.5"`
    has to become a float or the engine sets a string on a float property and the read-back disagrees
    with the request — which this lane would then rightly call `inconclusive`.
    """
    if isinstance(raw, bool) or isinstance(raw, (int, float)):
        return raw
    text = str(raw if raw is not None else "").strip()
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    num = _num(text)
    if num is not None and text.lower() not in ("inf", "-inf", "nan"):
        return int(num) if num == int(num) and "." not in text and "e" not in text.lower() else num
    return text


def _slug(text: str, fallback: str) -> str:
    keep = "".join(ch.lower() if ch.isalnum() else "-" for ch in str(text).strip())
    keep = "-".join(part for part in keep.split("-") if part)
    return keep[:48] or fallback


# ---------------------------------------------------------------------------- claim
@dataclass
class Claim:
    """One falsifiable statement about what causes what in the running game."""

    id: str
    kind: str
    text: str
    args: dict[str, Any] = field(default_factory=dict)
    source: str = "plan"                 # plan | author | default | harness
    feature: str = ""

    @property
    def lane(self) -> str:
        return VOCAB[self.kind][0]

    @property
    def instrument(self) -> str:
        return VOCAB[self.kind][3]

    @property
    def observable(self) -> str:
        return str(self.args.get("observable") or "")

    @property
    def intervention(self) -> str:
        """How the claim is intervened on, in one line — for a brief, a feed or a ledger."""
        if self.kind == "property_effect":
            return f"set {self.args.get('node')}.{self.args.get('property')} = {self.args.get('value')!r}"
        if self.kind == "setting_effect":
            return f"set setting {self.args.get('setting')} = {self.args.get('value')!r}"
        if self.kind == "input_effect":
            return f"press {self.args.get('action')} (perturbed arm only)"
        return f"?{self.kind}"

    def fingerprint(self) -> str:
        """Identity over the intervention and the prediction — never over the prose.

        A reworded claim is the same claim (`core/counterexamples.py` makes the same argument about a
        shrunk repro: a bug that got smaller is the same bug). The observable and the direction *do*
        move it: a different prediction about the same lever is a different hypothesis.
        """
        blob = json.dumps({"id": self.id, "kind": self.kind, "args": self.args},
                          sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()[:12]

    def brief(self) -> str:
        return (f"{self.id}: {self.text} — if you {self.intervention}, then `{self.observable}` "
                f"must {self.args.get('predict')}"
                + (f" {self.args.get('expect')}" if self.args.get("expect") not in (None, "") else ""))

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "text": self.text, "args": dict(self.args),
                "source": self.source, "feature": self.feature, "lane": self.lane,
                "instrument": self.instrument, "fp": self.fingerprint()}

    def as_rule(self) -> dict[str, Any]:
        """The storable form — what `.gamebuilder/production.json` keeps, so a reload re-validates
        the claim instead of trusting a rendering of it."""
        return {"id": self.id, "kind": self.kind, "text": self.text, "args": dict(self.args),
                "source": self.source, "feature": self.feature}


def _ident(text: Any, *, field_name: str) -> str:
    name = str(text or "").strip()
    if not name:
        raise CounterfactualError("counterfactual-invalid", f"`{field_name}` is required")
    return name


def _one_factor(args: dict[str, Any], suffix: str, *, observable: str, text: str,
                where: str, declared: Any = None) -> dict[str, Any]:
    """One lever of a factorial, normalised to `{kind, ...}` and validated as its own claim.

    Validating through `validate()` rather than checking fields by hand is deliberate: the rules a lever
    must satisfy (an identifier the engine can resolve, a value that is a value, an action that exists as
    a word) are exactly the rules every other claim obeys, and a second copy of them would drift.
    """
    raw = {"kind": None, "observable": observable, "predict": "change", "text": f"{text} (factor {where})"}
    if declared not in (None, ""):
        # A nested `factors` entry names its own kind, and it is honoured rather than re-derived: a
        # factor that *says* `factorial_effect` and happens to carry a node+property would otherwise be
        # quietly reclassified as a plain lever, and the eight-arm run nobody asked for would be an
        # ordinary pair. Say no out loud.
        raw["kind"] = str(declared).strip()
    setting = str(args.get(f"setting{suffix}") or "").strip()
    action = str(args.get(f"action{suffix}") or "").strip()
    node = str(args.get(f"node{suffix}") or "").strip()
    prop = str(args.get(f"property{suffix}") or "").strip()
    value = args.get(f"value{suffix}")
    if str(raw["kind"] or "") not in ("", "None", "factorial_effect") and str(raw["kind"]) not in _FACTOR_KINDS:
        raise CounterfactualError("counterfactual-invalid",
                                  f"factor {where!r} is kind {raw['kind']!r}; a factor must be one of "
                                  f"{', '.join(_FACTOR_KINDS)} — a factorial of factorials is eight arms "
                                  f"and no design")
    if str(raw["kind"] or "") == "factorial_effect":
        raise CounterfactualError("counterfactual-invalid",
                                  f"factor {where!r} is itself a `factorial_effect` — a factorial of "
                                  f"factorials is eight arms and no design")
    if setting and str(raw["kind"] or "") != "factorial_effect":
        raw["kind"], raw["setting"], raw["value"] = "setting_effect", setting, value
    elif action and str(raw["kind"] or "") != "factorial_effect":
        raw["kind"], raw["action"] = "input_effect", action
    elif node and prop and str(raw["kind"] or "") not in ("factorial_effect", "input_effect"):
        raw["kind"], raw["node"], raw["property"], raw["value"] = "property_effect", node, prop, value
    elif str(raw["kind"] or "") in _FACTOR_KINDS:
        pass                                   # the entry declared its kind; `validate` checks its fields
    else:
        raise CounterfactualError(
            "counterfactual-invalid",
            f"factor {where!r} names no intervention — give it a `node`+`property` and a `value`, a "
            f"`setting` and a `value`, or an `action`; 'nothing' is a baseline, not a factor")
    try:
        inner = validate(raw)
    except CounterfactualError as exc:
        raise CounterfactualError(exc.kind, f"factor {where!r}: {exc}") from None
    factor = dict(inner.args)
    factor["kind"] = inner.kind
    factor["target"] = (f"{inner.args.get('node', '')}.{inner.args.get('property', '')}"
                        if inner.kind == "property_effect" else
                        str(inner.args.get("setting") or inner.args.get("action") or "?"))
    if str(factor.get("property", "")).strip().lower() == observable.strip().lower() or \
            str(factor.get("setting", "")).strip().lower() == observable.strip().lower():
        raise CounterfactualError(
            "counterfactual-invalid",
            f"factor {where!r} sets `{factor.get('property') or factor.get('setting')}` and the claim is "
            f"about the same name — the intervention would be moving the ruler it is measured with")
    return factor


def _factors(args: dict[str, Any], *, observable: str, text: str) -> list[dict[str, Any]]:
    """The two levers of a factorial claim, from a `factors` list or from the flat pair of fields.

    Exactly two, and two *different* ones. Three factors is an eight-arm boot somebody has to pay for,
    and repeating one factor is a single-lever test wearing four arms — both are refused with the shape
    that would have worked.
    """
    given = args.get("factors")
    factors: list[dict[str, Any]] = []
    if isinstance(given, str):
        try:
            import json as _json
            given = _json.loads(given)
        except ValueError:
            given = None
    if isinstance(given, list) and given:
        for i, entry in enumerate(given):
            if not isinstance(entry, dict):
                raise CounterfactualError("counterfactual-invalid",
                                          f"factor {i} is {type(entry).__name__}, not an object naming "
                                          f"one intervention (kind, node/property/value | setting | action)")
            flat: dict[str, Any] = {}
            for k, v in entry.items():
                flat[f"{k}{'' if i == 0 else '2'}"] = v
            factors.append(_one_factor(flat, "" if i == 0 else "2", observable=observable,
                                       text=text, where=str(i), declared=entry.get("kind")))
    else:
        for suffix in _FACTOR_SUFFIXES:
            if any(args.get(f"{f}{suffix}") not in (None, "") for f in
                   ("node", "property", "setting", "action")):
                factors.append(_one_factor(args, suffix, observable=observable, text=text,
                                           where="'2'" if suffix else "the first"))
    if len(factors) != 2:
        raise CounterfactualError(
            "counterfactual-invalid",
            f"a factorial needs exactly two interventions, got {len(factors)} — one is "
            f"`property_effect`/`setting_effect`/`input_effect`, three is eight arms nobody asked to pay "
            f"for; give the second lever its `node2`/`property2`/`value2` (or `setting2`, `action2`)")
    a, b = factors
    if (a["kind"], str(a.get("target", ""))) == (b["kind"], str(b.get("target", ""))):
        raise CounterfactualError(
            "counterfactual-invalid",
            f"both factors are the same intervention (`{a['kind']} {a.get('target')}`) — the `ab` arm "
            f"would be a repeat of `a`, and the run would report an interaction between a lever and itself")
    return factors


def validate(raw: dict[str, Any], *, index: int = 0, source: str = "plan",
             feature: str = "") -> Claim:
    """One raw claim object (flat *or* nested) → a validated `Claim`, or a named refusal.

    Refusals are the point. Every one of them is a claim that would otherwise "pass" by construction,
    by measuring nothing, or by blaming the game for a gauge that could not move.
    """
    if not isinstance(raw, dict):
        raise CounterfactualError("counterfactual-invalid",
                                  f"claim {index} is {type(raw).__name__}, not an object")
    kind = str(raw.get("kind") or "").strip()
    if kind not in VOCAB:
        raise CounterfactualError(
            "counterfactual-invalid",
            f"kind {kind!r} has no instrument — known kinds: {', '.join(sorted(VOCAB))}")
    lane, required, optional, instrument = VOCAB[kind]

    nested = raw.get("args") if isinstance(raw.get("args"), dict) else {}
    args: dict[str, Any] = {}
    # The union across kinds, so a flat claim (the design schema is flat: a strict json_schema needs
    # a closed shape) carries `expect`/`baseline` for the kinds that read them even though `expect` is
    # required by no vocabulary entry. The per-kind check below is what decides what must be present.
    for name in sorted(set(required) | set(optional) | set(_LIST_ARGS) | set(_ALL_FIELDS)
                       | {"expect", "baseline"}):
        if name in nested and nested[name] not in (None, ""):
            args[name] = nested[name]
        elif name in raw and raw[name] not in (None, ""):
            args[name] = raw[name]
        elif name in optional:
            args[name] = optional[name]
    # Drop what this kind does not read: a claim carrying another kind's arguments would fingerprint
    # as a *different* hypothesis while being tested identically, and the ledger would count two.
    allowed = set(required) | set(optional) | {"expect", "baseline"}
    args = {k: v for k, v in args.items() if k in allowed}

    for name in _LIST_ARGS:
        if name in args and not isinstance(args[name], list):
            args[name] = [str(x) for x in str(args[name]).split(",") if str(x).strip()]

    missing = [n for n in required if args.get(n) in (None, "")]
    if missing:
        raise CounterfactualError(
            "counterfactual-invalid",
            f"{kind} is missing {', '.join(missing)} — this kind is measured by {instrument}")

    # The design schema is all-strings (a strict json_schema needs a closed shape), so a lever has to
    # become a number *here*: a harness handed `value: "4"` sets a string on a float property, the
    # engine's read-back then disagrees with the request, and this lane would rightly call the claim
    # inconclusive — a gauge problem invented by a type. Coercing once also makes `"4"` and `4` the
    # same claim in the ledger instead of two.
    for name in ("value", "value2", "baseline"):
        if name in args and args[name] not in (None, ""):
            args[name] = _as_value(args[name])

    predict = str(args.get("predict") or "").strip().lower()
    if predict not in PREDICTS:
        raise CounterfactualError(
            "counterfactual-invalid",
            f"predict {predict!r} is not a direction the harness can check "
            f"({', '.join(PREDICTS)}) — say what would count as the claim being wrong")
    args["predict"] = predict

    text = str(raw.get("text") or "").strip()
    if not text:
        # A claim with no prose cannot be implemented by the engineer or read by the reviewer; the
        # invariant lane refuses the same shape for the same reason.
        raise CounterfactualError("counterfactual-invalid",
                                  f"{kind} needs `text`: what the game claims causes what")

    # --- self-proving / unexecutable shapes, each refused rather than quietly passing -------------
    observable = _ident(args.get("observable"), field_name="observable")
    if kind == "factorial_effect":
        # Built here rather than in the harness: by the time a factor reaches the engine it has to be a
        # dictionary of things to set, and every refusal worth making about it is a refusal about
        # *design* — which the loop can still act on, in the brief, rather than an engine error.
        args["factors"] = _factors(args, observable=observable, text=text)
        # The flat lever fields were the *material* for those factors, and they are dropped once built:
        # kept, `node=Player…` + `factors=[…]` would fingerprint differently from the nested spelling of
        # the same experiment, and the ledger would count one test as two hypotheses (rule: one claim,
        # one fingerprint).
        for flat_field in ("node", "property", "value", "setting", "action",
                           "node2", "property2", "value2", "setting2", "action2"):
            args.pop(flat_field, None)
    if kind == "property_effect":
        prop = _ident(args.get("property"), field_name="property")
        _ident(args.get("node"), field_name="node")
        if observable.strip().lower() == prop.strip().lower():
            raise CounterfactualError(
                "counterfactual-self-proving",
                f"the observable {observable!r} *is* the property being set — watching the lever move "
                f"because you moved it proves nothing; name a fact the game reports that should move")
        baseline = args.get("baseline")
        if baseline not in (None, "") and _same(args.get("value"), baseline):
            raise CounterfactualError(
                "counterfactual-self-proving",
                f"{prop} is being set to the value it already holds ({args.get('value')!r}) — an "
                f"intervention that changes nothing measures nothing")
    elif kind == "setting_effect":
        _ident(args.get("setting"), field_name="setting")
    elif kind == "input_effect":
        action = _ident(args.get("action"), field_name="action")
        if action.startswith("ui_") or action.startswith("builtin_"):
            raise CounterfactualError(
                "counterfactual-invalid",
                f"action {action!r} is the editor's, not the game's — pressing it could quit the run "
                f"being measured; map an action in [input] and press that")

    if predict in ("above", "below", "equals"):
        expect = args.get("expect")
        if expect in (None, "") or _num(expect) is None:
            raise CounterfactualError(
                "counterfactual-invalid",
                f"predict={predict} needs a numeric `expect` — otherwise nothing can fail the claim")
        args["expect"] = _num(expect)

    tol = _num(args.get("tolerance"))
    args["tolerance"] = 0.0 if tol is None or tol < 0 else tol
    if "hold_frames" in optional:
        hold = _num(args.get("hold_frames"))
        args["hold_frames"] = int(optional["hold_frames"] if hold is None else max(1, min(hold, 240)))

    raw_id = str(raw.get("id") or "").strip()
    cid = _slug(raw_id, _slug(f"{kind}-{observable}", f"claim-{index}"))
    return Claim(id=cid, kind=kind, text=text, args=args, source=source, feature=feature)


def _same(a: Any, b: Any) -> bool:
    na, nb = _num(a), _num(b)
    if na is not None and nb is not None:
        return abs(na - nb) < 1e-9
    return str(a).strip() == str(b).strip()


def validate_all(raws: Iterable[dict[str, Any]], *, source: str = "plan",
                 feature: str = "") -> tuple[list[Claim], list[str]]:
    """Validate a batch, keeping the refusals instead of dropping them.

    `problems` travels with the result: a plan that had four claims and kept two must *say* which two
    were refused (rule 21's "a refused rule is kept as a problem rather than vanishing").
    """
    claims: list[Claim] = []
    problems: list[str] = []
    seen: set[str] = set()
    for i, raw in enumerate(raws or []):
        try:
            claim = validate(raw, index=i, source=source, feature=feature)
        except CounterfactualError as exc:
            problems.append(f"[{exc.kind}] {exc}")
            continue
        fp = claim.fingerprint()
        if fp in seen:
            problems.append(f"[duplicate-claim] {claim.id} is already in the list — counted once")
            continue
        seen.add(fp)
        claims.append(claim)
    return claims, problems


def from_plan(plan: Any, description: str = "") -> tuple[list[Claim], list[str]]:
    """Claims the plan itself states. **Nothing is derived.**

    `core/invariants.from_plan` may derive rules the plan's fields imply, because a named action that
    is not mapped is a fact about the file. A causal implication is a different animal: inferring
    "gravity causes the score to rise" from a plan that mentions both would be the loop inventing a
    hypothesis to look busy — the exact failure `AGENTS.md` rule 18 refuses. A claim comes from the
    design call or from a human; absence here is a named gap, not a generated guess.
    """
    raws = list(getattr(plan, "causal_claims", None) or [])
    title = str(getattr(plan, "title", "") or "the game")
    if not raws:
        # A named absence, not an empty list that reads as "nothing left to test".
        return [], [f"the design states no causal claim about {title} — the loop has no hypothesis "
                    f"about what causes what, which is unmeasured, not verified"]
    return validate_all(raws, source=str(getattr(plan, "source", "plan") or "plan"),
                        feature=title)


# ------------------------------------------------------------------------ judge
@dataclass
class Verdict:
    """What the two arms said about one claim. The only place a claim's fate is decided."""

    id: str
    kind: str
    text: str
    state: str
    evidence: str
    hint: str = ""
    observable: str = ""
    intervention: str = ""
    seed: int = 0
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _canon(value: Any) -> str:
    """One spelling for one value, so the same lever is not two questions.

    The scene file says `1.0`, the design's strict-JSON answer says `"1"`, and the tool coerces it to
    `1`. Those are the same intervention; if the identity saw them as three, the abductor would queue a
    question the design had already paid a boot to ask.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return f"{float(value):g}"
    text = str(value if value is not None else "").strip()
    try:
        return f"{float(text):g}"
    except ValueError:
        return text.lower()


#: The fields that make a question. Everything else a claim carries — prose, provenance, the slack in the
# measurement (`tolerance`, `min_delta`, `hold_frames`), and the defaults `validate` fills in — is not the
# question, and a blacklist would let each new default a validator grows split the identity again.
_IDENTITY_FIELDS = ("node", "property", "setting", "action", "predict", "expect")


def question_fp(kind: str, args: dict[str, Any] | None) -> str:
    """Identity of the *question*, whoever phrased it — shared by the ledger, the plan and the abductor.

    Three lanes state the same experiment in three shapes: the design's `causal_claims` (raw dicts from a
    strict-JSON completion), the ledger's records (verdicts folded from a capture) and `core/abduction.py`'s
    candidates (built from the offline scan's levers). If each computed its own identity, an already-asked
    question would look new to whichever lane disagreed about the spelling, and the box would pay a second
    two-arm boot for a reprint. `predict`/`expect` are part of the question ("it rises" and "it does not
    move" are different claims); the slack in the measurement (`tolerance`, `min_delta`) is not.

    The **magnitude is not part of the question** either: "does raising speed raise the score" is one
    question whether the design tests `6` or the abductor tests `2` (a candidate's value is derived by
    `moved_value`, so an identity that included it would split every question the design already paid a
    boot to ask). Two doses of one lever stay apart in the ledger itself, whose record key does include
    the intervention.
    """
    core = {"observable": _canon((args or {}).get("observable"))}
    for key in _IDENTITY_FIELDS:
        raw = (args or {}).get(key)
        if raw not in (None, "", ()):
            core[key] = _canon(raw)
    return fingerprint(str(kind).lower(), core.pop("observable"),
                       json.dumps(core, sort_keys=True))


def _args_from_v(v: dict[str, Any] | None) -> dict[str, Any]:
    """The claim's own args as the judge stamped them onto the verdict (`evaluate`'s `detail.args`)."""
    return dict(((v or {}).get("detail") or {}).get("args") or {})


def captures(root: Path | str, *, limit: int = 40) -> list[dict[str, Any]]:
    """Every judged experiment on disk, newest first — the raw material of the model card.

    Read-only and refusal-cheap: a torn or unjudged file is *reported* in `notes` rather than dropped,
    because `core/model.py` has to be able to say "the record itself is incomplete" instead of looking
    clean. The claims file is skipped here for the same reason `harvest` skips it: it is the question.
    """
    root = Path(root).expanduser()
    out: list[dict[str, Any]] = []
    notes: list[str] = []
    art_dir = root / ARTIFACTS
    if not art_dir.is_dir():
        return out
    files = sorted((p for p in art_dir.glob("*.json") if p.name != CLAIMS_FILE),
                   key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    for art in files[:max(0, limit)]:
        try:
            blob = json.loads(art.read_text(encoding="utf-8"))
        except Exception as exc:                                        # noqa: BLE001 - torn ≠ absent
            notes.append(f"{art.name} could not be read ({exc})")
            continue
        if not isinstance(blob, dict) or not isinstance(blob.get("verdicts"), list):
            notes.append(f"{art.name} holds no judged verdicts; it says nothing about causes")
            continue
        out.append({"artefact": str(art.relative_to(root)),
                    "scene": str(blob.get("scene") or ""),
                    "seed": int(blob.get("seed") or 0),
                    "subject_fp": str(blob.get("subject_fp") or ""),
                    "protocol": str(blob.get("protocol") or ""),
                    "verdicts": [v for v in blob["verdicts"] if isinstance(v, dict)],
                    "attribution": blob.get("attribution") if isinstance(blob.get("attribution"), dict) else {},
                    "ts": art.stat().st_mtime})
    if notes:
        log.debug("capture reading: %s", "; ".join(notes))
    return out


def asked_questions(root: Path | str, *, limit: int = 60) -> set[str]:
    """Every question any captured experiment put to the game, whatever it answered.

    This is the memory the abductor must respect. The causal ledger is not enough: it opens on a
    *refutation*, so a question the engine answered `held` would look unasked and be re-queued — the box
    paying a second two-arm boot for an answer it already has. Each capture records the claims it was
    driven by, which is the honest source: the question was asked **of the engine**, and the record proves
    it. (The lane's `claims.json` is still not read as evidence anywhere; "was this asked?" is a question
    about the queue's history, not about the game.)
    """
    out: set[str] = set()
    for cap in captures(root, limit=limit):
        art = cap.get("artefact") or ""
        blob: dict[str, Any] = {}
        try:
            blob = json.loads((Path(root).expanduser() / str(art)).read_text(encoding="utf-8"))
        except Exception:                                                  # noqa: BLE001 - torn ≠ absent
            continue
        for raw in (blob.get("claims") if isinstance(blob.get("claims"), list) else []):
            if not isinstance(raw, dict) or not raw.get("kind"):
                continue
            # A capture stores a `Claim`, whose arguments live under `args`; the design and the abductor
            # hand the same claim over flat. Both shapes must hash to one identity, exactly as
            # `validate` accepts both — otherwise the question a capture already asked looks new.
            flat = {k: v for k, v in raw.items() if k != "args"}
            if isinstance(raw.get("args"), dict):
                flat.update(raw["args"])
            out.add(question_fp(str(raw["kind"]), flat))
    return out


def answered_questions(root: Path | str, *, limit: int = 60) -> dict[str, str]:
    """Which questions a captured experiment actually **answered**, and what it said.

    `asked_questions` answers "was it put to the engine"; that is the right question for dedupe, and the
    wrong one for value. An experiment that came back `unevidenced` asked something and learned nothing,
    and an allocator that books it as a win will keep buying the same silence. Only `held`/`refuted` count:
    the two states where the game's behaviour moved a belief. Same flattening as `asked_questions`, so a
    claim stored as a `Claim` and the same claim handed over flat hash to one identity.
    """
    out: dict[str, str] = {}
    for cap in captures(root, limit=limit):
        art = cap.get("artefact") or ""
        blob: dict[str, Any] = {}
        try:
            blob = json.loads((Path(root).expanduser() / str(art)).read_text(encoding="utf-8"))
        except Exception:                                                  # noqa: BLE001 - torn ≠ absent
            continue
        states: dict[str, str] = {}
        for v in (blob.get("verdicts") if isinstance(blob.get("verdicts"), list) else []):
            if isinstance(v, dict) and str(v.get("state") or "") in (HELD, REFUTED):
                states[str(v.get("id") or "")] = str(v.get("state"))
        for raw in (blob.get("claims") if isinstance(blob.get("claims"), list) else []):
            if not isinstance(raw, dict) or not raw.get("kind"):
                continue
            flat = {k: v for k, v in raw.items() if k != "args"}
            if isinstance(raw.get("args"), dict):
                flat.update(raw["args"])
            state = states.get(str(raw.get("id") or ""))
            if not state:
                continue                                                   # asked, and answered nothing
            qfp = question_fp(str(raw["kind"]), flat)
            # A refutation outranks a confirmation when the same question was asked twice: it is the
            # answer that changes what the loop may believe, and the one worth billing a rerun for.
            if out.get(qfp) != REFUTED:
                out[qfp] = state
    return out


def subject_fingerprint(root: Path | str) -> str:
    """The bytes an experiment was run against — one function, so producer and checker can never disagree.

    Rule 22's other half: a claim proven against other bytes is not a claim about these. Both sides of
    that comparison (the tool stamping the artefact, the factory asking what is stale) call *this*
    function, the way the gap lane shares `broker_lanes.project_fingerprint`. The truncation flag is part
    of the value on purpose: a digest that stopped covering files halfway through must never be able to
    answer "nothing changed" about a rewrite it never read.
    """
    from .livelock import content_fingerprint                        # local: livelock stays stdlib-only
    blob = content_fingerprint(root)
    return (f"{blob.get('tree')}:{blob.get('files')}:"
            f"{'trunc' if blob.get('truncated') else 'full'}")


def stats(values: Any) -> dict[str, Any] | None:
    """Summarise one arm's per-frame series for an observable. `None` = never reported.

    Three numbers carry every prediction, and each is printed in the evidence so a reader can check
    the verdict without rerunning anything: `first`, `max`, `min`, `last`. A list-valued observable is
    measured by its length (a cell list, an inventory); a string by its distinct values.
    """
    if values is None:
        return None
    series = list(values) if isinstance(values, (list, tuple)) else [values]
    if not series:
        return None
    numeric = [n for n in (_num(v) for v in series) if n is not None]
    kinds = {type(v).__name__ for v in series}
    if len(numeric) == len(series):
        return {"kind": "number", "first": numeric[0], "last": numeric[-1],
                "max": max(numeric), "min": min(numeric), "n": len(numeric)}
    lengths = [len(v) for v in series if isinstance(v, (list, tuple))]
    if lengths and len(lengths) == len(series):
        return {"kind": "count", "first": float(lengths[0]), "last": float(lengths[-1]),
                "max": float(max(lengths)), "min": float(min(lengths)), "n": len(lengths)}
    if len(kinds) == 1 and "str" in kinds:
        uniq = sorted(set(series))
        return {"kind": "text", "first": series[0], "last": series[-1], "max": None, "min": None,
                "n": len(series), "distinct": uniq[:8]}
    if len(kinds) == 1 and "bool" in kinds:
        flags = [1.0 if v else 0.0 for v in series]
        return {"kind": "bool", "first": flags[0], "last": flags[-1], "max": max(flags),
                "min": min(flags), "n": len(flags)}
    # Mixed or unparseable: honest `None` beats a comparison built on a guess about the type.
    return None


def _fmt(s: dict[str, Any] | None) -> str:
    if not s:
        return "(nothing reported)"
    if s.get("kind") in ("text",):
        return f"{s['n']} sample(s), first={s['first']!r} last={s['last']!r}"
    return (f"{s['n']} sample(s): first={s['first']:g} max={s['max']:g} min={s['min']:g} "
            f"last={s['last']:g}")


def _compare(predict: str, b: dict[str, Any], p: dict[str, Any], *, expect: Any,
             tol: float) -> tuple[str, str, str]:
    """The one definition of each prediction. Kept in one function so the four callers (chip, bar,
    ledger, feed) cannot drift into four opinions — and so a test can table every row."""
    numeric = b.get("kind") in ("number", "count", "bool") and p.get("kind") in ("number", "count", "bool")
    if predict in ("increase", "decrease", "above", "below") and not numeric:
        return (INCONCLUSIVE,
                "the observable is not numeric, so a magnitude prediction cannot be checked",
                "report a number from the game loop — " + RECORDER_IDIOM
                + " — or predict `change`/`equals` instead")
    if predict == "increase":
        d = p["max"] - b["max"]
        ok = d > tol
        return ((HELD if ok else REFUTED),
                f"max moved {b['max']:g} → {p['max']:g} (Δ{d:+g}, tolerance {tol:g})",
                "" if ok else "the lever did not raise the ceiling: it is not the cause of that fact, "
                              "or it is not wired to it")
    if predict == "decrease":
        d = b["min"] - p["min"]
        ok = d > tol
        return ((HELD if ok else REFUTED),
                f"min moved {b['min']:g} → {p['min']:g} (Δ{-d:+g}, tolerance {tol:g})",
                "" if ok else "the lever did not lower the floor: find what actually does")
    if predict == "change":
        moved = (abs(p["max"] - b["max"]) > tol or abs(p["min"] - b["min"]) > tol
                 or abs(p["last"] - b["last"]) > tol) if numeric else (p["last"] != b["last"])
        return ((HELD if moved else REFUTED),
                f"{_fmt(b)} → {_fmt(p)} (tolerance {tol:g})",
                "" if moved else "nothing measurable moved: the intervention is not connected to the "
                                 "observable (or the game recomputes it from something else)")
    if predict == "unchanged":
        moved = (abs(p["max"] - b["max"]) > tol or abs(p["min"] - b["min"]) > tol
                 or abs(p["last"] - b["last"]) > tol) if numeric else (p["last"] != b["last"])
        return ((REFUTED if moved else HELD),
                f"{_fmt(b)} → {_fmt(p)} — a change this large was *not* expected (tolerance {tol:g})",
                "" if not moved else "something else reads this lever, or the two facts share state; "
                                     "isolate them before shipping the coupling")
    if predict == "above":
        ok = p["max"] > float(expect)
        return ((HELD if ok else REFUTED),
                f"perturbed max {p['max']:g} vs expected > {float(expect):g}",
                "" if ok else "the run never got there under the intervention")
    if predict == "below":
        ok = p["min"] < float(expect)
        return ((HELD if ok else REFUTED),
                f"perturbed min {p['min']:g} vs expected < {float(expect):g}",
                "" if ok else "the run never got there under the intervention")
    # equals
    if numeric:
        ok = abs(p["last"] - float(expect)) <= max(tol, 1e-9)
        return ((HELD if ok else REFUTED),
                f"perturbed last {p['last']:g} vs expected {float(expect):g} (tolerance {tol:g})",
                "" if ok else "the value settled somewhere else: check the clamp, the tick order, or "
                              "a competing writer")
    ok = p["last"] == expect
    return ((HELD if ok else REFUTED),
            f"perturbed last {p['last']!r} vs expected {expect!r}",
            "" if ok else "the value settled somewhere else")


def _interaction(claim: "Claim", baseline: dict[str, Any], singles: dict[str, dict[str, Any]],
                 paired: dict[str, Any], *, tol: float) -> dict[str, Any]:
    """What the pair did that neither half did — the only question a one-lever lane cannot ask.

    The classification is deliberately coarse and every bucket is named by what was *seen*, because the
    alternative (fitting an effect size) would be a model of the game's internals that nothing here can
    validate. `synergy` and `cancel` are the two cases where a single-lever loop would be **wrong**: an
    effect that exists only in the combination reads as "this lever does nothing" from either half, and
    the reduction would drop both and call that parsimony.
    """
    obs = claim.observable
    base = _arm_observable(baseline, obs)
    vals = {n: _arm_observable(a, obs) for n, a in singles.items()}
    vals["ab"] = _arm_observable(paired, obs)

    def moved(other: Any) -> bool:
        if base is None or other is None:
            return False
        # `HELD` under `predict="change"` is the one definition of "this arm differed from the baseline"
        # the lane has, and reusing it is the point: an interaction computed by a second, looser notion of
        # "moved" would be a second judge, and this project has been bitten by those three times.
        return _compare("change", base, other, expect=None, tol=tol)[0] == HELD

    a_moved, b_moved, ab_moved = moved(vals.get("a")), moved(vals.get("b")), moved(vals.get("ab"))
    if ab_moved and not a_moved and not b_moved:
        kind = "synergy"
        why = (f"neither lever alone moved `{obs}` and the pair did — the effect exists only in the "
               f"combination, which a lane that moves one variable at a time cannot see")
    elif a_moved and b_moved and not ab_moved:
        kind = "cancel"
        why = (f"each lever alone moved `{obs}` and the two together did not — they interfere, and "
               f"believing either claim about it alone is wrong in the other direction")
    elif a_moved and b_moved and ab_moved:
        kind = "additive"
        why = f"both halves moved `{obs}` and so did the pair: no interaction to explain"
    elif ab_moved and (a_moved != b_moved):
        kind = "carried"
        why = (f"`{obs}` moved with one lever alone"
               f" ({'a' if a_moved else 'b'}) and the pair added nothing — the other is not a cause "
               f"of this")
    else:
        kind = "none"
        why = f"nothing moved `{obs}` in any arm"
    return {"kind": kind, "why": why, "arms": {k: _fmt(v) for k, v in vals.items()},
            "base": _fmt(base), "moved": {"a": a_moved, "b": b_moved, "ab": ab_moved},
            "factors": [str(f.get("kind", "")) + " " + str(f.get("target", ""))
                        for f in (claim.args.get("factors") or []) if isinstance(f, dict)]}


#: How far a run may be extended, as a multiple of its own length, before "still moving" stops being
#: an excuse for "inert". A rate so small that tolerance would take ten thousand frames to cross is not
#: a measurement cut short — it is no effect, and the lane says so.
CENSOR_MAX_EXTRA_FRAMES = 96
#: Consecutive samples that must agree in direction at the end of the arm before an end-rate is believed.
CENSOR_TAIL = 4

_POSITIVE = ("increase", "decrease", "change", "above", "below", "equals")


def _raw_series(arm: dict[str, Any], observable: str, *, observed_key: str = "") -> list[float] | None:
    """The per-frame samples behind one arm's observable, as numbers — or None if that is unknown.

    `stats()` already collapses a series to first/last/max/min, which is what a verdict needs and what
    hides a *trend*: a value climbing all the way to the last sampled frame and a value that never moved
    can share a max. This reads the samples themselves, from the same bag the verdict was judged on
    (`observed` when the harness's own reading decided it, the reported bags otherwise), and refuses to
    guess when a sample is not numeric.
    """
    bags: list[Any] = []
    if observed_key:
        obs = arm.get("observed")
        if isinstance(obs, dict):
            bags.append({observable: obs.get(observed_key)})
    for key in ("values", "lists", "states"):
        bag = arm.get(key)
        if isinstance(bag, dict):
            bags.append(bag)
    for bag in bags:
        if observable in bag:
            raw = bag.get(observable)
            if not isinstance(raw, (list, tuple)) or not raw:
                return None
            out: list[float] = []
            for v in raw:
                n = _num(v) if not isinstance(v, (list, tuple)) else float(len(v))
                if n is None:
                    return None
                out.append(n)
            return out
    return None


def censorship(predict: str, base: list[float] | None, arm: list[float] | None, *,
               tol: float, expect: Any = None, frames: int = 0,
               observed_key: str = "") -> dict[str, Any] | None:
    """Was this refutation cut short by the frame budget? Returns the measurement, or None.

    §3.3's reduction paragraph — "which parameters and state variables were most responsible" — is a
    question about *time scales*, and a lane that only compares two endpoints cannot ask it. `_compare`
    judges max-vs-max (or min-vs-min), so a fact still climbing at the last sampled frame can be filed as
    "this lever is not a cause": a `refuted` verdict, which breaches `causal-claims-falsified` at **both**
    bars and blocks the commit — for the length of a loop's own `frames` argument.

    So the accusation is withheld only on a measured, arithmetic case, all of it read from the arm's own
    samples: the last `CENSOR_TAIL` steps must each move **in the predicted direction** (an oscillation is
    noise, not a trend), and at that end-rate the tolerance (or the expected value) must be reachable
    within `CENSOR_MAX_EXTRA_FRAMES`. Anything slower is honestly inert and stays refuted. Absence of a
    series is *unknown*, which censors nothing.
    """
    if predict not in _POSITIVE or not arm or len(arm) < CENSOR_TAIL + 2:
        return None
    tail = arm[-(CENSOR_TAIL + 1):]
    deltas = [tail[i + 1] - tail[i] for i in range(len(tail) - 1)]
    if not deltas:
        return None

    # Which way the claim says things should go, and how far there is still to go.
    last = arm[-1]
    if predict == "increase":
        want, gap = 1, float(tol) - (max(arm) - max(base or arm))
    elif predict == "decrease":
        want, gap = -1, float(tol) - (min(base or arm) - min(arm))
    elif predict == "change":
        signs = {1 if d > 0 else -1 for d in deltas}
        if len(signs) != 1:
            return None
        want = signs.pop()
        gap = float(tol) - max(abs(max(arm) - max(base or arm)), abs(min(arm) - min(base or arm)))
    elif predict in ("above", "below", "equals"):
        target = _num(expect)
        if target is None:
            return None                       # no threshold to aim at → no projection, no censoring
        if predict == "equals":
            gap = abs(last - target) - float(tol)
            want = 1 if last < target else -1
        else:
            want = 1 if predict == "above" else -1
            gap = abs(last - target)
    else:                                    # pragma: no cover - guarded above
        return None
    if gap <= 0:
        return None                           # it already crossed: the verdict is not a censoring case

    rate = sum(deltas) / len(deltas)
    if rate * want <= 0 or abs(rate) <= 0.0:
        return None                           # not moving in the predicted direction at the end
    if not all((d * want) > 0 for d in deltas):
        return None                           # one flat or reversed step is not a trend
    extra = int(-(-gap // abs(rate)))          # ceil, in samples
    if extra <= 0 or extra > CENSOR_MAX_EXTRA_FRAMES:
        return None                           # too slow to ever get there: that is inert, and honest
    return {"predict": predict, "rate_per_sample": round(rate, 6), "gap": round(gap, 6),
            "samples_to_threshold": extra, "ask_frames": int(frames or 0) + extra,
            "tail": [round(d, 6) for d in deltas], "last": last,
            "observed_key": observed_key or None}


def _values_emitted(s: dict[str, Any] | None) -> set[Any]:
    """The distinct values one instrument actually produced for one observable's stats block."""
    if not s:
        return set()
    if str(s.get("kind") or "") == "text":
        uniq = {str(x) for x in (s.get("distinct") or [])}
        last = s.get("last")
        if last is not None:
            uniq.add(str(last))
        return uniq
    out: set[Any] = set()
    for key in ("first", "last", "max", "min"):
        v = s.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out.add(round(float(v), 9))
        elif isinstance(v, bool):
            out.add(bool(v))
    return out


#: The verdicts that rest on *"there was no difference"* rather than on one being seen. They are the ones
#: a dead gauge can manufacture, and they are the only ones the positive-control rule is applied to — a
#: verdict that *did* see a difference is its own proof that the instrument can register one.
NO_DIFFERENCE = {("unchanged", HELD), ("change", REFUTED), ("increase", REFUTED), ("decrease", REFUTED)}


def capture_resolution(capture: dict[str, Any],
                       claims: Iterable["Claim"] = ()) -> tuple[dict[str, set[Any]], dict[str, set[Any]]]:
    """Every value each instrument emitted for each observable, over *all* the claims in one capture.

    Two bags, never merged — the same rule the judge applies to a single arm (rule 25): an invariance
    judged on the game's own numbers is acquitted or refused by the game's numbers, and a reading the
    sampler took off a live node does not lend its resolution to a confession.

    The observable name comes from the **claim**, not from the harness's echo. An echo that left its
    `observable` field out used to make every gauge look frozen (the first draft of this function read
    the echo and refused a whole run's verdicts on that silence), and the claim is the thing the
    experiment was about anyway.
    """
    game: dict[str, set[Any]] = {}
    node: dict[str, set[Any]] = {}
    by_id = {str(c.get("id")): c for c in (capture.get("claims") or []) if isinstance(c, dict)}
    for claim in claims:
        obs = str(getattr(claim, "observable", "") or "")
        rec = by_id.get(str(getattr(claim, "id", "") or ""))
        if not obs or not isinstance(rec, dict):
            continue
        bucket_g, bucket_n = game.setdefault(obs, set()), node.setdefault(obs, set())
        for arm in (rec.get("arms") or {}).values():
            if not isinstance(arm, dict):
                continue
            st = _arm_observable(arm, obs)
            if st:
                bucket_g.update(_values_emitted(st))
            ob, key, _capped = _observed_observable(arm, obs)
            if ob:
                bucket_n.update(_values_emitted(ob))
                if key:
                    node.setdefault(key, set()).update(_values_emitted(ob))
    return game, node


def conflicts(a: dict[str, Any] | None, b: dict[str, Any] | None, tol: float = 0.05) -> bool:
    """Public form: does a report contradict the instrument, same name, same sample?"""
    return _conflicts(a, b, tol)


def _conflicts(a: dict[str, Any] | None, b: dict[str, Any] | None, tol: float = 0.05) -> bool:
    """Do two instruments' series for one name disagree?

    Compared on the shape that carries the information — the range and the ending value — rather than
    texel by texel: a game that reports the same counter one frame late is not contradicting the node,
    and calling that a lie would make every lagged reporter untrustworthy. A 5% relative slack (and an
    absolute one for counters that never leave single digits) keeps rounding and a one-frame lag from
    reading as dishonesty; anything larger means two instruments watched the same name and wrote down
    different games.
    """
    if not a or not b:
        return False
    for ka, kb in (("max", "max"), ("min", "min"), ("last", "last")):
        x, y = a.get(ka), b.get(kb)
        if x is None or y is None:
            continue
        spread = max(abs(float(x)), abs(float(y)), 1.0)
        if abs(float(x) - float(y)) > max(1.0, tol * spread):
            return True
    return False


def observed_series(sample: dict[str, Any], observable: str) -> tuple[dict[str, Any] | None, str, bool]:
    """Public door onto the harness-read bag, for any lane that has a sampled bag to hand.

    The invariant lane reads through this too (`core/invariants.py`): two lanes with two copies of
    "how do I match a rule's subject against what the instrument read" is the two-voices-one-fact bug
    waiting to be billed, and the matching rules (whole key, else one trailing-name hit, never a guess
    between two nodes) are subtle enough that they must have exactly one owner.
    """
    return _observed_observable(sample, observable)


def _observed_observable(arm: dict[str, Any], observable: str) -> tuple[dict[str, Any] | None, str, bool]:
    """Match an observable against what the HARNESS read off the live node tree.

    Returns `(stats, key, capped)`. Matching is deliberately two-tier and both tiers are named in the
    evidence, because "which node did you read?" is a question a reader has to be able to answer:

    1. the whole key — the claim named `Arena/Snake.score` and the harness read exactly that;
    2. the trailing property name on any node — `score` matches `Arena/Snake.score`. If several nodes
       carry a `score`, the match is **ambiguous** and returns nothing: believing one of them would be
       the judge choosing a story, and the honest answer is `inconclusive` naming the candidates.

    A scalar observable reported by the game as a number and sampled by the harness as a string is not
    the same fact; `_num` returning None for every sample also means no match.
    """
    bag = arm.get("observed")
    if not isinstance(bag, dict) or not bag:
        return None, "", bool(arm.get("observed_capped"))
    capped = bool(arm.get("observed_capped"))
    name = str(observable).strip()
    if name in bag:
        st = stats(bag.get(name))
        return (st, name, capped) if st is not None else (None, name, capped)
    hits = [k for k in bag if str(k).rsplit(".", 1)[-1] == name]
    if len(hits) == 1:
        st = stats(bag.get(hits[0]))
        return (st, str(hits[0]), capped) if st is not None else (None, str(hits[0]), capped)
    if len(hits) > 1:
        return None, "ambiguous:" + ",".join(sorted(str(h) for h in hits)[:4]), capped
    return None, "", capped


def _arm_observable(arm: dict[str, Any], observable: str) -> dict[str, Any] | None:
    """Pull one observable's series out of one arm's facts, whatever recorder channel it came from."""
    for key in ("values", "lists", "states"):
        bag = arm.get(key)
        if isinstance(bag, dict) and observable in bag:
            return stats(bag.get(observable))
    return None


def evaluate(claims: list[Claim], capture: dict[str, Any], *,
             mapped_actions: Iterable[str] | None = None,
             engine_errors: Iterable[str] = ()) -> list[Verdict]:
    """Judge every claim against one captured two-arm experiment. Order of checks matters:

    the gauge first, then the game's silence, then the numbers — because a `refuted` verdict is an
    accusation against the game, and it must never be issued on the strength of a run that never
    intervened or never measured.
    """
    mapped = {str(a) for a in (mapped_actions or [])}
    errors = [str(e) for e in engine_errors or ()]
    by_id = {str(c.get("id")): c for c in (capture.get("claims") or []) if isinstance(c, dict)}
    res_game, res_node = capture_resolution(capture, claims)
    seed = int(capture.get("seed") or 0)
    out: list[Verdict] = []
    for claim in claims:
        base = {"id": claim.id, "kind": claim.kind, "text": claim.text,
                "observable": claim.observable, "intervention": claim.intervention, "seed": seed}
        rec = by_id.get(claim.id)
        if rec is None:
            out.append(Verdict(**base, state=INCONCLUSIVE,
                               evidence="the harness never ran this claim",
                               hint="re-run godot_cli_perturb; a claim no arm tested is not a claim "
                                    "that held"))
            continue
        arms = rec.get("arms") if isinstance(rec.get("arms"), dict) else {}
        baseline = arms.get("baseline") or {}
        perturbed = arms.get("perturbed") or {}
        # §3.3's four-arm design: the claim is judged on `ab` against the baseline exactly as a plain
        # claim is judged on `perturbed` — the two extra arms are not a second verdict, they are what
        # makes the first one interpretable. An incomplete design is refused rather than quietly read
        # as a two-arm one: three arms cannot say whether the pair interacted.
        singles: dict[str, dict[str, Any]] = {}
        if claim.kind == "factorial_effect":
            missing = [n for n in _FACTOR_ARMS if not arms.get(n)]
            if missing:
                out.append(Verdict(**base, state=INCONCLUSIVE,
                                   evidence=(f"the factorial needs all four arms "
                                             f"({', '.join(_FACTOR_ARMS)}); this capture has "
                                             f"{', '.join(sorted(arms)) or 'nothing'} — no "
                                             f"{', '.join(missing)} arm, so nothing about the pair was "
                                             f"measured"),
                                   hint="re-run godot_cli_perturb against this build — an unfinished "
                                        "experiment is not a refutation of the game",
                                   detail={"arms_present": sorted(arms), "args": dict(claim.args)}))
                continue
            for name in ("a", "b"):
                arm = arms.get(name) or {}
                if int(arm.get("frames") or 0) <= 0 or not arm.get("loaded", True):
                    out.append(Verdict(**base, state=INCONCLUSIVE,
                                       evidence=(f"the `{name}` arm pumped no frames "
                                                 f"({arm.get('error') or 'no reason given'})"),
                                       hint="godot_cli_validate first — one dead arm and the interaction "
                                            "cannot be computed, so the pair says nothing"))
                    continue
                if not bool(arm.get("applied", False)):
                    out.append(Verdict(**base, state=INCONCLUSIVE,
                                       evidence=(f"the `{name}` arm never landed: "
                                                 f"{arm.get('error') or 'the engine refused it'} — the "
                                                 f"interaction cannot be computed from an arm that did "
                                                 f"not run its intervention"),
                                       hint="fix that one lever (node path, property, setting key, or "
                                            "map the action); the judge will not blame the game for a "
                                            "lever the engine would not move"))
                    continue
                singles[name] = arm
            if len(singles) != 2:
                continue
            perturbed = arms.get("ab") or {}
        broken = [str(baseline.get("error") or ""), str(perturbed.get("error") or "")]
        if int(baseline.get("frames") or 0) <= 0 or int(perturbed.get("frames") or 0) <= 0 \
                or not baseline.get("loaded", True) or not perturbed.get("loaded", True):
            why = next((b for b in broken if b), "an arm pumped no frames")
            out.append(Verdict(**base, state=INCONCLUSIVE,
                               evidence=f"the run itself failed: {why}",
                               hint="godot_cli_validate first — a scene that cannot boot produces no "
                                    "comparison, and no comparison is not a refutation"))
            continue

        # 1. the gauge. Did the intervention actually land, and stay landed?
        if claim.kind == "input_effect":
            action = str(claim.args.get("action") or "")
            if mapped and action not in mapped:
                out.append(Verdict(**base, state=INCONCLUSIVE,
                                   evidence=f"project.godot does not map {action!r}, so no arm pressed it",
                                   hint="map the action with godot_cli_project_setting(op='input', …) — "
                                        "a run that presses nothing measures nothing"))
                continue
        if not bool(rec.get("applied", False)):
            why = str(rec.get("error") or "the engine refused the intervention")
            out.append(Verdict(**base, state=INCONCLUSIVE,
                               evidence=f"the intervention never landed: {why}",
                               hint="fix the intervention (node path, property name, setting key) — "
                                    "'nothing changed' from a gauge that could not move is a fact "
                                    "about the gauge"))
            continue
        if rec.get("effective") is not None and rec.get("before") is not None \
                and _same(rec.get("effective"), rec.get("before")) \
                and not _same(rec.get("requested"), rec.get("before")):
            out.append(Verdict(**base, state=INCONCLUSIVE,
                               evidence=(f"setting it to {rec.get('requested')!r} left it at "
                                         f"{rec.get('effective')!r} (the read-back never moved off "
                                         f"the value it already had)"),
                               hint="the property is read-only, or `_process`/`_physics_process` writes "
                                    "it back every frame, or it belongs to a different instance — make "
                                    "the lever real before believing the answer"))
            continue

        # 2. the game's silence — and the instrument's opinion. Absence is never a pass and never a
        # refutation, and a fact the game *reports* may still be a fact the harness declines to believe:
        # `observed` is what the sampler read off the live node tree, which the game did not author.
        # Two rules follow from having two instruments for one name, and both are the judge's, not the
        # harness's: prefer the reading nobody could have written a line about, and refuse the pair when
        # they disagree — a lie is caught by comparing instruments, never by trusting the polite one.
        ob, ob_key, capped = _observed_observable(baseline, claim.observable)
        op, op_key2, _c2 = _observed_observable(perturbed, claim.observable)
        gb = _arm_observable(baseline, claim.observable)
        gp = _arm_observable(perturbed, claim.observable)
        prov = "game"
        # An arm's two instruments describe one arm, so that is the comparison: the game's account of
        # *this* arm against the node's reading of *this* arm. Comparing the game's baseline against
        # the node's perturbed arm would report the experiment's own result as a contradiction — which
        # is exactly the kind of false accusation this judge must never make.
        if ob is not None and op is not None and gb is not None and gp is not None \
                and (_conflicts(ob, gb) or _conflicts(op, gp)):
            conflict_hint = ("one of them is a copy nobody keeps current. Report the real thing — "
                             + report_hint(claim.observable, extra="read the same field the node holds")
                             + " — or drop the claim: the loop will not judge a cause on a fact two "
                             "instruments disagree about")
            out.append(Verdict(**base, state=INCONCLUSIVE,
                               evidence=(f"the game reports `{claim.observable}` as {_fmt(gb)} in the "
                                         f"baseline while the node itself ({ob_key}) reads {_fmt(ob)} — "
                                         f"two instruments, two answers"),
                               hint=conflict_hint))
            continue
        detail_key = ob_key or ""
        if ob is not None and op is not None:
            b, p, prov = ob, op, ("engine-harnessed" if ob_key else "engine")
        else:
            b, p = gb, gp
            prov = "game"
        if b is None:
            out.append(Verdict(**base, state=UNEVIDENCED,
                               evidence=(f"the game never reported `{claim.observable}` in the baseline "
                                         f"arm" + (f" ({why})" if (why := str(rec.get('error') or '')) else "")),
                               hint=report_hint(claim.observable,
                                               extra="an unreported fact is not a held one")))
            continue
        if p is None:
            out.append(Verdict(**base, state=INCONCLUSIVE,
                               evidence=(f"the baseline arm reported `{claim.observable}` but the "
                                         f"perturbed arm stopped reporting it"),
                               hint="the intervention appears to break the game before the fact is "
                                    "ever produced" + (f"; engine said: {errors[0][:160]}" if errors else "")))
            continue

        # 3. the numbers, under one definition per prediction.
        state, evidence, hint = _compare(str(claim.args.get("predict")), b, p,
                                        expect=claim.args.get("expect"),
                                        tol=float(claim.args.get("tolerance") or 0.0))
        # 4. §3.2's positive control, and the half the lane was missing. The gauge has always been
        # checked before an *accusation* — a lever that could not move never refutes the game. But a
        # verdict of "no difference" is equally manufactured by an observable that never emitted more
        # than one value: "the lever does not touch `score`" and "nothing in this game ever moves
        # `score`" are the same bytes, and both currently read as an acquittal. A claim about a fact
        # that has never been seen to change is refused, in both directions — it may not refute a cause
        # and it may not certify an invariance.
        predict = str(claim.args.get("predict") or "")
        if (predict, state) in NO_DIFFERENCE:
            seen = (res_node if str(prov).startswith("engine") else res_game).get(claim.observable) or set()
            if len(seen) <= 1:
                only = (f"{sorted(seen)[0]!r}" if seen else "nothing at all")
                out.append(Verdict(**base, state=INCONCLUSIVE,
                                   evidence=(f"every sample of `{claim.observable}` this instrument "
                                             f"produced in either arm was {only} — a gauge that never "
                                             f"left one value cannot tell '{predict}' apart from a "
                                             f"report that is simply frozen"),
                                   hint=(f"make the baseline actually move `{claim.observable}` at least "
                                         f"once during the run (score one point, fire once, die once) or "
                                         f"put a claim in the same experiment that does — the loop "
                                         f"credits an invariance, or a refutation, only against an "
                                         f"observable that has been seen to change"),
                                   detail={"baseline": b, "perturbed": p, "args": dict(claim.args),
                                           "no_positive_control": True,
                                           "values_emitted": sorted(str(v) for v in seen)[:6],
                                           "observable_via": prov}))
                continue
        # 4b. §3.3's other question — *when* does it move, not just whether. `_compare` judges endpoints
        # and extremes, so a fact still climbing at the last sampled frame is filed as "this lever is not
        # a cause": a `refuted` verdict, which breaches `causal-claims-falsified` at both bars and blocks
        # the commit because of the length of the loop's own `frames` argument. An accusation may not be
        # issued by a run that stopped measuring mid-flight, so the case is checked against the arm's own
        # samples and only withheld when the end-rate is real, monotone, and within reach.
        if state == REFUTED and predict in _POSITIVE:
            okey = str(detail_key) if str(prov).startswith("engine") else ""
            censor = censorship(predict,
                                _raw_series(baseline, claim.observable, observed_key=okey),
                                _raw_series(perturbed, claim.observable, observed_key=okey),
                                tol=float(claim.args.get("tolerance") or 0.0),
                                expect=claim.args.get("expect"),
                                frames=int(perturbed.get("frames") or 0),
                                observed_key=okey)
            if censor:
                dirn = "climbing" if censor["rate_per_sample"] > 0 else "falling"
                out.append(Verdict(**base, state=INCONCLUSIVE,
                                   evidence=(f"`{claim.observable}` was still {dirn} when the run ended: "
                                             f"the last {len(censor['tail'])} samples each moved "
                                             f"{censor['rate_per_sample']:+g}, and it is {censor['gap']:g} "
                                             f"short of what this claim asks for — at that rate "
                                             f"{censor['samples_to_threshold']} more sample(s) would "
                                             f"cross it, so 'not a cause' is a verdict about the frame "
                                             f"budget, not about the game"),
                                   hint=(f"the run is too short to accuse anything: re-ask with "
                                         f"frames={censor['ask_frames']} (or leave the claim alone — the "
                                         f"lever is still a candidate, and this is not a refutation)"),
                                   detail={"baseline": b, "perturbed": p, "args": dict(claim.args),
                                           "censored": True, "censor": censor,
                                           "observable_via": prov}))
                continue
        detail = {"baseline": b, "perturbed": p,
                  # The claim's own args, stamped by the judge onto the verdict. The artefact is the
                  # record of the experiment, and `core/abduction.py` re-proposes a refuted claim from
                  # these bytes; a revival that had to guess the node or the value would be proposing an
                  # experiment nobody ran.
                  "args": dict(claim.args),
                  "applied": bool(rec.get("applied")), "requested": rec.get("requested"),
                  "before": rec.get("before"), "effective": rec.get("effective"),
                  "frames": {"baseline": baseline.get("frames"), "perturbed": perturbed.get("frames")}}
        detail["observable_via"] = prov
        if ob_key:
            detail["observable_key"] = ob_key
        if capped:
            detail["observed_capped"] = True
        if singles:
            inter = _interaction(claim, baseline, singles, perturbed,
                                 tol=float(claim.args.get("tolerance") or 0.0))
            detail["interaction"] = inter
            if inter["kind"] in ("synergy", "cancel", "carried"):
                # The interaction is stated in the sentence, not only in the json: a person reading the
                # feed, and a reviewer reading the diff evidence, must be able to see that the pair was
                # tested and what it said, without opening the artefact.
                evidence = f"{evidence} | pair: {inter['why']}"
        out.append(Verdict(**base, state=state,
                           evidence=f"{evidence} | baseline {_fmt(b)} | perturbed {_fmt(p)}"
                                    f" | intervention {claim.intervention} landed="
                                    f"{bool(rec.get('applied'))}"
                                    # the provenance travels in the sentence, not only in the json: a
                                    # person reading the feed must be able to tell "the node said so"
                                    # from "the game said so" without opening the artefact
                                    f" | observed via {prov}"
                                    + (f" ({ob_key})" if ob_key else ""),
                           hint=hint, detail=detail))
    return out


def summarise(verdicts: Iterable[Verdict]) -> dict[str, Any]:
    v = list(verdicts or [])
    held = [x for x in v if x.state == HELD]
    return {"total": len(v),
            "held": len(held),
            "refuted": sum(1 for x in v if x.state == REFUTED),
            "unevidenced": sum(1 for x in v if x.state == UNEVIDENCED),
            "inconclusive": sum(1 for x in v if x.state == INCONCLUSIVE),
            # How many of the holds rest on a value the harness read off the live node rather than on a
            # `GBSpec.report` call. It is a count of *provenance*, not of outcome: a held claim whose
            # number the accused wrote is a weaker fact, and the chip has to be able to show the
            # difference instead of printing the same green `3/3` for both.
            "held_engine": sum(1 for x in held
                               if str(((x.detail or {}).get("observable_via"))
                                      or "").startswith("engine")),
            "conflicted": sum(1 for x in v
                              if "two instruments" in (x.evidence or "")),
            # Counted separately from `inconclusive`, because the fix is different: an inconclusive
            # verdict from a lever that would not move is a broken intervention, and one from an
            # observable that never left its first value is a missing positive control. The first is
            # fixed in the scene, the second in the experiment design.
            "censored": sum(1 for x in v
                           if isinstance(x.detail, dict) and x.detail.get("censored")),
            "frozen_gauge": sum(1 for x in v
                                if isinstance(x.detail, dict) and x.detail.get("no_positive_control"))}


# -------------------------------------------------------------------- attribution
COVARY_MIN_FRAMES = 6


def _steps(xs: list[Any]) -> set[int]:
    """Frame indices where the sample differs from the one before it (index 1..n-1)."""
    out: set[int] = set()
    for i in range(1, len(xs)):
        a, b = xs[i - 1], xs[i]
        if isinstance(a, bool) or isinstance(b, bool):
            if bool(a) != bool(b):
                out.add(i)
        elif isinstance(a, (int, float)) and isinstance(b, (int, float)):
            if abs(float(a) - float(b)) > 1e-9:
                out.add(i)
        elif str(a) != str(b):
            out.add(i)
    return out


def _direction(xs: list[Any], i: int) -> str:
    a, b = xs[i - 1], xs[i]
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) \
            and not isinstance(a, bool) and not isinstance(b, bool):
        return "up" if float(b) > float(a) else "down"
    return "up" if str(b) >= str(a) else "down"


def covariance_counts(a: list[Any], b: list[Any], *, lag: int = 1) -> dict[str, int]:
    """Raw co-movement tallies for two frame-aligned series. Counts only; no verdict here."""
    n = min(len(a), len(b))
    ca, cb = _steps(a[:n]), _steps(b[:n])
    counts = {"n": n, "best_n": n, "moved_a": len(ca), "moved_b": len(cb),
              "together": 0, "solo_a": 0, "solo_b": 0, "same_direction": 0, "opposite": 0}
    partnered_a = {i for i in ca if any(abs(i - j) <= lag for j in cb)}
    partnered_b = {j for j in cb if any(abs(j - i) <= lag for i in ca)}
    # Distinct paired changes, **not** a tally over both sides: counting a coincidence at frame 5 twice
    # (once for each series) would call a single shared event "two pairings", and two pairings is the
    # threshold that separates a hint from a coupling below.
    counts["together"] = len({*partnered_a, *partnered_b})
    counts["solo_a"] = len(ca) - len(partnered_a)
    counts["solo_b"] = len(cb) - len(partnered_b)
    for i in sorted({*partnered_a, *partnered_b}):
        # A pair moving the same way is a shared-variable story; moving opposite ways is just as much
        # one, so both are counted — the distinction is reported, never used to decide anything.
        mine = _direction(a, i) if i in ca else _direction(b, i)
        theirs = ({_direction(b, i)} if i in cb else set()) | {
            _direction(b, j) for j in cb if abs(i - j) <= lag and j != i}
        if not theirs:
            theirs = {_direction(a, j) for j in ca if abs(i - j) <= lag and j != i}
        if mine in theirs:
            counts["same_direction"] += 1
        else:
            counts["opposite"] += 1
    return counts


def classify_covariance(counts: dict[str, int], *, min_frames: int = COVARY_MIN_FRAMES) -> tuple[str, str]:
    """The **one** place a co-movement gets its state. `covary()` and the abductor share this.

    Every state that is not `coupled` is a refusal to conclude, and the wording says which kind of
    absence it is: too few frames is *insufficient*, one side never moving is *one-flat* (which is **not**
    independence — a lag longer than the window, a fact the recorder samples at the wrong rate, or a
    threshold all look identical here), and neither side moving is *flat*, the same
    "absence is not a pass" rule the invariant lane applies to a fact the game never reported.
    """
    # `best_n`, not `n`: the aggregate across several arms must not clear the floor by addition. Two runs
    # of three frames are two short looks at the same question, not one six-frame sample — the frames are
    # not aligned with each other, so summing them would manufacture exactly the sample the rule exists to
    # refuse. The floor is the longest *single* aligned run.
    n = int(counts.get("best_n") or counts.get("n") or 0)
    ma, mb = int(counts.get("moved_a") or 0), int(counts.get("moved_b") or 0)
    together = int(counts.get("together") or 0)
    solo = int(counts.get("solo_a") or 0) + int(counts.get("solo_b") or 0)
    if n < max(3, int(min_frames)):
        return ("insufficient", f"only {n} aligned frame(s) sampled; co-movement needs "
                                f"≥{max(3, int(min_frames))} before anything may be read out of it")
    if not ma and not mb:
        return "flat", "neither fact ever changed during the run: there is no movement to correlate"
    if not ma or not mb:
        return ("one-flat", f"{'a' if not ma else 'b'} never moved while the other did — **not** "
                            f"independence: a lag longer than ±1 frame, a mis-sampled rate or a "
                            f"threshold all look exactly like this")
    if not together:
        return ("independent", f"{ma} and {mb} changes with no partner inside ±{1} frame(s) — no "
                               f"covariance at this sampling rate")
    if solo:
        return ("mixed", f"{together} change(s) had a partner and {solo} did not: sometimes together, "
                         f"sometimes not, which is a story about two mechanisms rather than one")
    state = "coupled" if together >= 2 else "single-event"
    why = (f"{together} change(s) came in pairs and none came alone"
           + (f" ({int(counts.get('same_direction') or 0)} same way, "
              f"{int(counts.get('opposite') or 0)} opposite)"
              if int(counts.get("same_direction") or 0) + int(counts.get("opposite") or 0) else "")
           + " — a shared hidden variable, or one cause with two consequences, is the cheap explanation")
    if state == "single-event":
        why = ("one paired change only; that is a hint, not a coupling — one coincidence is what noise "
               "looks like")
    return state, why


def covary(a: list[Any], b: list[Any], *, lag: int = 1,
           min_frames: int = COVARY_MIN_FRAMES) -> dict[str, Any]:
    """Do these two frame-aligned series move together? §3.3's cheap structure learning.

    Deliberately not a regression: this box has one game at a time and a handful of observables, so the
    honest output is *which pairs moved together, how many times, and what that cannot show* — a
    coefficient would be precision the sampling does not support.
    """
    counts = covariance_counts(a, b, lag=lag)
    state, why = classify_covariance(counts, min_frames=min_frames)
    return {"n": counts["n"], "moved_a": counts["moved_a"], "moved_b": counts["moved_b"],
            "together": counts["together"], "solo_a": counts["solo_a"], "solo_b": counts["solo_b"],
            "same_direction": counts["same_direction"], "opposite": counts["opposite"],
            "state": state, "why": why}


def covariation(series: dict[str, list[Any]], *, lag: int = 1, min_frames: int = COVARY_MIN_FRAMES,
                only: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """Every pair in one instrument's bag, classified — the abductor's raw material."""
    names = sorted(str(k) for k in (series or {}))
    if only:
        keep = {str(x) for x in only}
        names = [n for n in names if n in keep]
    rows: list[dict[str, Any]] = []
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            row = covary(list((series or {}).get(a) or []), list((series or {}).get(b) or []),
                         lag=lag, min_frames=min_frames)
            row.update({"a": a, "b": b})
            rows.append(row)
    return rows


def attribution(claims: list[Claim], capture: dict[str, Any]) -> dict[str, Any]:
    """§3.3's reduction: which levers actually carry the observable, and the fewest that explain it.

    Returns data a human and a brief can read; it decides nothing. `minimal` is the smallest set of
    *measured* claims that covers every observable the plan claimed — one per observable, the simplest
    by what it posits — and the notes say what is unmeasured, because a "minimal sufficient
    representation" built from half the observations is a story.
    """
    by_id = {str(c.get("id")): c for c in (capture.get("claims") or []) if isinstance(c, dict)}
    out: dict[str, Any] = {"observables": {}, "minimal": [], "redundant": [], "notes": []}
    seen_obs: set[str] = set()
    for claim in claims:
        rec = by_id.get(claim.id)
        arms = (rec or {}).get("arms") if isinstance((rec or {}).get("arms"), dict) else {}
        b = _arm_observable(arms.get("baseline") or {}, claim.observable) if arms else None
        p = _arm_observable(arms.get("perturbed") or {}, claim.observable) if arms else None
        applied = bool((rec or {}).get("applied", False))
        entry = out["observables"].setdefault(claim.observable, {"responsive": [], "inert": [],
                                                                 "unmeasured": []})
        seen_obs.add(claim.observable)
        if b is None or p is None or not applied:
            entry["unmeasured"].append(claim.id)
            continue
        numeric = b.get("kind") in ("number", "count", "bool") and p.get("kind") in ("number", "count", "bool")
        moved = ((abs(p["max"] - b["max"]) > 1e-9 or abs(p["min"] - b["min"]) > 1e-9
                  or abs(p["last"] - b["last"]) > 1e-9) if numeric else (p["last"] != b["last"]))
        if claim.args.get("predict") == "unchanged":
            moved = not moved                          # for an invariance claim, "responsible" = it broke
        entry["responsive" if moved else "inert"].append(claim.id)

    # One lever per observable is the reduction; prefer the one positing the fewest things.
    for obs, entry in sorted(out["observables"].items()):
        pool = [c for c in claims if c.observable == obs and c.id in entry["responsive"]]
        if not pool:
            if entry["inert"]:
                out["notes"].append(
                    f"`{obs}`: no lever the plan named moved it — the cause is someone nobody asked")
            continue
        pool.sort(key=lambda c: (len([k for k, v in c.args.items()
                                      if v not in (None, "", 0.0, 6)]), c.id))
        chosen = pool[0]
        out["minimal"].append(chosen.id)
        if len(pool) > 1:
            out["redundant"].append([chosen.id] + [c.id for c in pool[1:]])
            out["notes"].append(
                f"`{obs}`: {', '.join(c.id for c in pool[1:])} move it the way {chosen.id} does — "
                f"{chosen.id} is the one the game is actually wired to")
    # The same instrument fact, said where the reduction is reported: a "minimal" set built while some
    # observable never left its first value is a reduction over half the measurement. `evaluate()` is
    # still the only judge — this is the sentence, not the verdict.
    res_game, res_node = capture_resolution(capture, claims)
    for obs, entry in sorted(out["observables"].items()):
        seen = res_game.get(obs) or res_node.get(obs) or set()
        if len(seen) <= 1 and (entry["responsive"] or entry["inert"] or entry["unmeasured"]):
            out["notes"].append(
                f"`{obs}`: every sample this instrument produced was "
                f"{(sorted(str(v) for v in seen)[:1] or ['nothing'])[0]} — nothing about it can be "
                f"distinguished, so no verdict about it is credited (see the positive-control hint)")
    # A pair that only works together cannot be reduced to one of its halves, and a reduction that does
    # not know that deletes the effect while looking like parsimony. The verdicts carry the classification
    # (`_interaction` ran under the four arms); this names it where the minimal set is assembled.
    for v in (capture.get("verdicts") or []) if isinstance(capture.get("verdicts"), list) else []:
        det = (v or {}).get("detail") or {}
        if det.get("censored"):
            c = det.get("censor") or {}
            out["notes"].append(
                f"`{v.get('observable')}`: {v.get('id')} was still moving when the run ended "
                f"(end-rate {c.get('rate_per_sample')} per sample, {c.get('samples_to_threshold')} more "
                f"samples would cross tolerance) — it is **unmeasured**, not inert, and the reduction "
                f"may not drop the lever for a run that stopped early (ask frames="
                f"{c.get('ask_frames')})")
        inter = det.get("interaction") or {}
        if inter.get("kind") in ("synergy", "cancel"):
            pair = " + ".join(str(f) for f in (inter.get("factors") or [])) or "the two levers"
            out["notes"].append(
                f"`{v.get('observable')}`: {pair} — {inter.get('why', '')} "
                f"(arms {', '.join(f'{k}={x}' for k, x in sorted((inter.get('arms') or {}).items()))}); "
                f"the minimal set above may not drop either half and keep this effect")
    unmeasured = sum(len(e["unmeasured"]) for e in out["observables"].values())
    if unmeasured:
        out["notes"].append(f"{unmeasured} claim(s) were never measured: the minimal set above covers "
                            f"what was observed, not what was claimed")
    if not seen_obs:
        out["notes"].append("no causal claim was stated, so there is no attribution to report")
    return out


# ------------------------------------------------------------------------ ledger
@dataclass
class OpenClaim:
    """A refuted claim as a work item, with the two arms that refuted it."""

    id: str
    fp: str
    claim: str
    kind: str
    text: str
    observable: str
    intervention: str
    evidence: str
    hint: str = ""
    scene: str = ""
    seed: int = 0
    feature: str = ""
    role: str = ""
    artefact: str = ""
    status: str = "open"
    count: int = 1
    first_ts: float = 0.0
    last_ts: float = 0.0
    settled_by: str = ""
    #: The claim's own args, and the project bytes the two arms ran against. Both are here for one
    #: reason: `core/abduction.py` re-asks a refuted question after the bytes move (§3.5), and it can
    #: only do that if the ledger can rebuild the experiment rather than paraphrase it.
    args: dict[str, Any] = field(default_factory=dict)
    subject_fp: str = ""

    def brief(self) -> str:
        return f"{self.claim} [{self.kind}] {self.evidence}"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class CausalLedger:
    """`.gamebuilder/causal_claims.jsonl` — what an intervention actually falsified.

    Mirrors `core/counterexamples.py` where the semantics are the same (identity over bytes-not-prose,
    repeats bump a count, a torn file is kept as `.corrupt`, a claim closes only when a *capture* stops
    reporting it) and differs in one deliberate place: a claim covered as `unevidenced` or
    `inconclusive` neither opens nor settles. Absence is not evidence in either direction, and this
    ledger has to be able to say so without lying.
    """

    def __init__(self, workspace: Path | str, *, clock=None) -> None:
        self.root = Path(workspace).expanduser()
        self.path = self.root / ".gamebuilder" / "causal_claims.jsonl"
        self._clock = clock or time.time
        self.notes: list[str] = []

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
            except Exception:                                       # noqa: BLE001 - torn ≠ absent
                dropped += 1
                continue
            if isinstance(rec, dict):
                out.append(rec)
        if dropped:
            notes.append(f"{dropped} torn line(s) dropped while reading the causal ledger — the file "
                         f"is kept as-is; re-run godot_cli_perturb to refresh it")
        return out, notes

    def _rewrite(self, records: list[dict[str, Any]], notes: list[str]) -> None:
        keep = records[-MAX_RECORDS:]
        if len(records) > MAX_RECORDS:
            notes.append(f"causal ledger trimmed to the newest {MAX_RECORDS} entries "
                         f"({len(records) - MAX_RECORDS} oldest forgotten)")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for rec in keep:
                fh.write(json.dumps(rec, sort_keys=True, default=str) + "\n")
        tmp.replace(self.path)                                      # atomic: no half-written ledger

    def quarantine(self, why: str) -> None:
        """A torn ledger is kept, not overwritten — its last good lines are somebody's evidence."""
        if self.path.is_file():
            try:
                os.replace(self.path, self.path.with_suffix(self.path.suffix + ".corrupt"))
            except OSError:
                return
        self.notes = list(self.notes) + [f"causal ledger quarantined: {why}"]

    # ------------------------------------------------------------------- record
    def record(self, verdicts: list[dict[str, Any]], *, scene: str = "", seed: int = 0,
               feature: str = "", role: str = "", artefact: str = "",
               subject_fp: str = "") -> list[OpenClaim]:
        """Fold one captured experiment in: refutations open, later measurements close."""
        now = self._clock()
        existing, notes = self._read()
        by_fp = {str(r.get("fp")): r for r in existing if r.get("ev") == "cf" and r.get("fp")}
        made: list[OpenClaim] = []
        for v in verdicts or []:
            if str(v.get("state")) != REFUTED:
                continue
            fp = fingerprint(str(v.get("id")), str(v.get("kind")), str(v.get("observable")),
                             str(v.get("intervention")))
            item = OpenClaim(
                id=str(v.get("id") or "?"), fp=fp, claim=str(v.get("id") or "?"),
                kind=str(v.get("kind") or "?"), text=str(v.get("text") or ""),
                observable=str(v.get("observable") or ""),
                intervention=str(v.get("intervention") or ""),
                evidence=str(v.get("evidence") or ""), hint=str(v.get("hint") or ""),
                scene=scene, seed=int(seed or 0), feature=feature, role=role, artefact=artefact,
                args=dict((v.get("detail") or {}).get("args") or {}),
                subject_fp=str(subject_fp or (v.get("detail") or {}).get("subject_fp") or ""),
                first_ts=now, last_ts=now)
            made.append(item)
            hit = by_fp.get(fp)
            if hit is not None:
                hit["count"] = int(hit.get("count", 1)) + 1
                hit["last_ts"] = now
                hit["status"] = "open"                              # it broke again; it is not settled
                hit["evidence"] = item.evidence or str(hit.get("evidence") or "")
                hit["feature"] = feature or str(hit.get("feature") or "")
                hit["artefact"] = artefact or str(hit.get("artefact") or "")
                # The newest measurement's bytes win: `stale()` compares against *now*, not against the
                # first time this bug happened to be seen.
                if item.subject_fp:
                    hit["subject_fp"] = item.subject_fp
                if item.args:
                    hit["args"] = item.args
                    hit["qfp"] = question_fp(item.kind, item.args)
            else:
                d = item.as_dict()
                d["ev"] = "cf"
                d["qfp"] = question_fp(item.kind, item.args or _args_from_v(v))
                by_fp[fp] = d
        # A claim that was open, was *measured again*, and did not come back: settled by the capture.
        # `unevidenced`/`inconclusive` are deliberately absent from `measured` — a gauge that could not
        # move, or a game that stayed silent, closes nothing.
        broken = {m.fp for m in made}
        measured = {str(v.get("id")) for v in (verdicts or []) if str(v.get("state")) == HELD}
        for fp, rec in by_fp.items():
            if rec.get("status") == "open" and str(rec.get("claim")) in measured and fp not in broken:
                rec["status"] = "settled"
                rec["settled_by"] = artefact or "a later captured experiment"
                rec["last_ts"] = now
        self._rewrite(list(by_fp.values()) + [r for r in existing if r.get("ev") != "cf"], notes)
        self.notes = notes
        return made

    # -------------------------------------------------------------------- query
    def open(self, feature: str = "") -> list[OpenClaim]:
        records, notes = self._read()
        self.notes = notes                       # whoever asks about the open set hears about its holes
        return [_open_from_record(rec) for rec in records
                if rec.get("ev") == "cf" and rec.get("status") == "open"
                and (not feature or str(rec.get("feature") or "") == feature)]

    def question_fps(self) -> set[str]:
        """Every question this ledger has an opinion about — the dedupe the abductor must respect.

        A record written before the args were stamped has no recoverable question identity, and guessing
        one from the prose would silently un-queue a question that was already paid for. Those are counted
        and named in `notes` rather than dropped into the set.
        """
        records, _notes = self._read()
        out: set[str] = set()
        guessable = 0
        for rec in records:
            if rec.get("ev") != "cf":
                continue
            qfp = str(rec.get("qfp") or "")
            if qfp:
                out.add(qfp)
                continue
            args = dict(rec.get("args") or {})
            if args:
                out.add(question_fp(str(rec.get("kind") or ""), args))
            else:
                guessable += 1
        if guessable:
            self.notes = list(self.notes) + [
                f"{guessable} refutation(s) in the causal ledger predate the stamped args, so their "
                f"question identity is unknown — they are not counted as already-asked"]
        return out

    def stale(self, subject_fp: str) -> list[dict[str, Any]]:
        """Refuted claims whose experiment was run against bytes the project no longer has.

        §3.5's larger loop: a hypothesis rejected under one configuration "may acquire new explanatory
        relevance" when the configuration moves. This does **not** re-open or settle anything — it hands
        `core/abduction.py` the original args so the question can be re-asked of the current bytes, and
        the only thing that closes a claim stays a capture.
        """
        current = str(subject_fp or "")
        if not current:
            return []                                  # unknown bytes are not "different bytes"
        records, _notes = self._read()
        out = []
        for rec in records:
            if rec.get("ev") != "cf":
                continue
            was = str(rec.get("subject_fp") or "")
            if not was or was == current:
                continue
            out.append({"claim": str(rec.get("claim") or rec.get("id") or ""),
                        "fp": str(rec.get("fp") or ""),
                        "qfp": str(rec.get("qfp") or ""),
                        "text": str(rec.get("text") or ""),
                        "observable": str(rec.get("observable") or ""),
                        "args": dict(rec.get("args") or {}),
                        "status": str(rec.get("status") or "open"),
                        "subject_fp": was, "count": int(rec.get("count") or 1)})
        return out

    def unmeasured(self, verdicts: list[dict[str, Any]] | None) -> list[str]:
        """Claim ids a capture could not evidence or could not trust. Said out loud, never zeroed."""
        return [str(v.get("id")) for v in (verdicts or [])
                if str(v.get("state")) in (UNEVIDENCED, INCONCLUSIVE)]

    def set_fingerprint(self, feature: str = "") -> str:
        """Identity of the open set — which claims are broken, not how many times.

        Counting `count` here (the first draft) made the repair budget unreachable: every re-observation
        bumps a count, which moves the fingerprint, which resets the count of repairs bought against it,
        so the loop could buy a repair pass forever and still say it had bought none. "Same set" has to
        mean the same claims are still broken, which is what a person reading NEEDS_OPERATOR means by it.
        """
        items = self.open(feature)
        if not items:
            return ""
        return fingerprint(*sorted({x.fp for x in items}))

    def note_repair(self, feature: str, set_fp: str, *, made_change: bool | None = None) -> int:
        """Book a repair pass bought against this exact open set. Returns how many have now been bought."""
        records, notes = self._read()
        now = self._clock()
        bought = 0
        for rec in records:
            if rec.get("ev") == "repair" and rec.get("lane") == "causal" \
                    and str(rec.get("feature")) == feature and str(rec.get("set")) == set_fp:
                bought += 1
        records.append({"ev": "repair", "lane": "causal", "feature": feature, "set": set_fp,
                        "at": now, "made_change": made_change})
        self._rewrite(records, notes)
        self.notes = notes
        return bought + 1

    def repairs_bought(self, feature: str, set_fp: str) -> int:
        records, _notes = self._read()
        return sum(1 for rec in records
                   if rec.get("ev") == "repair" and rec.get("lane") == "causal"
                   and str(rec.get("feature")) == feature and str(rec.get("set")) == set_fp)


def _open_from_record(rec: dict[str, Any]) -> OpenClaim:
    return OpenClaim(
        id=str(rec.get("id") or ""), fp=str(rec.get("fp") or ""), claim=str(rec.get("claim") or ""),
        kind=str(rec.get("kind") or ""), text=str(rec.get("text") or ""),
        observable=str(rec.get("observable") or ""), intervention=str(rec.get("intervention") or ""),
        evidence=str(rec.get("evidence") or ""), hint=str(rec.get("hint") or ""),
        scene=str(rec.get("scene") or ""), seed=int(rec.get("seed") or 0),
        feature=str(rec.get("feature") or ""), role=str(rec.get("role") or ""),
        artefact=str(rec.get("artefact") or ""), status=str(rec.get("status") or "open"),
        count=int(rec.get("count") or 1), first_ts=float(rec.get("first_ts") or 0.0),
        last_ts=float(rec.get("last_ts") or 0.0), settled_by=str(rec.get("settled_by") or ""),
        args=dict(rec.get("args") or {}), subject_fp=str(rec.get("subject_fp") or ""))


# --------------------------------------------------------------------- harvesting
def repeatability(workspace: Path | str) -> dict[str, Any]:
    """Group every captured answer by question and ask whether the box answers the same way twice.

    Rule 22's epistemics, applied to causes instead of rules. A held claim used to be a single seed:
    `deep=true` runs two arms, nothing compared the answers, so a claim that holds on seed 9 and would
    not hold on seed 10 was invisible — and worse, the model card and the `aaa` bar believed it.

    Two disagreements, two different owners, and the whole design of this function is keeping them
    apart:

    * **same protocol, same bytes, same seed, two answers** ⇒ a fault against the *instrument*. The
      game did not change, the intervention did not change, the schedule did not change; only the
      answer did. Nothing may be staffed against the game for that (rule 22 quarantines the gauge
      rather than the code), and the claim is not believed either way.
    * **same protocol, same bytes, different seeds, two answers** ⇒ the claim is *seed-sensitive*
      (`flaky`). Not an instrument fault — a seeded play is one sample, and a causal claim that only
      holds under one schedule has not been shown to be a cause. It stays open, unbelieved, and named.

    `protocol` is deliberately the question set plus scene/frames/trials (the experiment, not the
    project): re-running a wider experiment is a different question set, and comparing across it would
    report an enlarged experiment as a contradiction. Absence of a second answer is *unknown*, printed
    as such — one answer is never evidence of repeatability.
    """
    root = Path(workspace).expanduser()
    out: dict[str, Any] = {"questions": {}, "instrument_faults": [], "flaky": [], "notes": []}
    art_dir = root / ARTIFACTS
    files = [p for p in sorted(art_dir.glob("*.json")) if p.name != CLAIMS_FILE] \
        if art_dir.is_dir() else []
    if not files:
        out["notes"].append("no intervention experiment on disk (.gamebuilder/perturb/) — "
                            "repeatability is unmeasured, not verified")
        return out
    for art in files:
        try:
            blob = json.loads(art.read_text(encoding="utf-8"))
        except Exception as exc:                                   # noqa: BLE001 - torn ≠ absent
            out["notes"].append(f"{art.name} could not be read ({exc}); its answers are not credited")
            continue
        if not isinstance(blob, dict) or not isinstance(blob.get("verdicts"), list):
            continue
        key = (str(blob.get("scene") or ""), int(blob.get("frames") or 0),
               str(blob.get("protocol") or ""), str(blob.get("subject_fp") or ""))
        seed = int(blob.get("seed") or 0)
        for v in blob["verdicts"]:
            if not isinstance(v, dict):
                continue
            state = str(v.get("state") or "")
            if state not in (HELD, REFUTED):
                # `unevidenced`/`inconclusive` are absences: two silences are not a disagreement, and
                # a silence beside an answer is not one either (rule 22's `unevidenced is never an
                # observation`, kept out of this lane by the same argument).
                continue
            qid = str(v.get("id") or "?")
            row = out["questions"].setdefault(
                qid, {"id": qid, "kind": str(v.get("kind") or ""),
                      "observable": str(v.get("observable") or ""), "answers": {},
                      "protocols": set(), "artefacts": []})
            row["protocols"].add(key)
            row["answers"].setdefault((key, seed), []).append(state)
            if str(art.relative_to(root)) not in row["artefacts"]:
                row["artefacts"].append(str(art.relative_to(root)))
    for qid, row in out["questions"].items():
        protocols = sorted({k[0] for k in row["answers"]})
        row["protocols"] = [k[3] for k in protocols]
        same_key: dict[str, set[str]] = {}
        # The seed-dependent comparison is only meaningful inside **one** experiment: two captures
        # recorded under different protocols (different scene, frame budget, or registered experiment)
        # are different questions, and calling their disagreement "flaky" would report an enlargement of
        # the experiment as a contradiction. Same-key self-contradiction still counts across protocols,
        # because a same-key pair is by construction the same experiment run twice.
        per_protocol: dict[tuple, set[str]] = {}
        for (key, seed), states in row["answers"].items():
            states = set(states)
            same_key.setdefault(f"{key}|{seed}", set()).update(states)
            per_protocol.setdefault(key, set()).update(states)
        row["runs"] = len(row["answers"])
        if any(len(states) > 1 for states in same_key.values()):
            row["reliable"] = False
            row["why"] = ("the same protocol on the same bytes and the same seed answered "
                          + "/".join(sorted(set().union(*same_key.values()))) + " — the box disagrees "
                          "with itself, so neither answer is a statement about the game")
            out["instrument_faults"].append(qid)
        elif any(len(states) > 1 for states in per_protocol.values()):
            mixed = sorted(set().union(*[v for v in per_protocol.values() if len(v) > 1]))
            row["reliable"] = False
            row["why"] = ("answered " + "/".join(mixed) + " across "
                          f"{len(row['answers'])} seeded run(s) of one experiment — the explanation "
                          f"holds under one schedule and not another")
            out["flaky"].append(qid)
        else:
            row["reliable"] = True if len(row["answers"]) > 1 else None
            row["why"] = ("agreed on every run" if len(row["answers"]) > 1 else
                          "one answer only: nobody has asked it twice, so repeatability is unknown")
        row["answers"] = {f"{k[0][3]}|{k[1]}": sorted(v) for k, v in row["answers"].items()}
    out["questions"] = {k: v for k, v in sorted(out["questions"].items())}
    return out


def harvest(workspace: Path | str, *, feature: str = "", role: str = "qa") -> dict[str, Any]:
    """Fold the newest captured experiments into the ledger — by reading the bytes the lane wrote.

    Same principle as the evidence ledger and `counterexamples.harvest`: a refutation no engine run
    produced does not exist, and an empty capture directory is *unmeasured*, never clean.
    """
    root = Path(workspace).expanduser()
    store = CausalLedger(root)
    out: dict[str, Any] = {"recorded": 0, "open": 0, "unmeasured": [], "notes": [],
                           "experiments": 0, "artefacts": [], "attribution": {"minimal": [], "notes": []}}
    art_dir = root / ARTIFACTS
    if not art_dir.is_dir():
        out["notes"].append("no intervention experiment on disk (.gamebuilder/perturb/) — the loop "
                            "has never changed one thing on purpose to see what moved, which is "
                            "unmeasured, not verified")
        out["open"] = len(store.open(feature))
        out["unmeasured"] = ["(no capture)"]
        return out
    for art in sorted(art_dir.glob("*.json")):
        if art.name == CLAIMS_FILE:
            # The claims file is the lane's *input* — the hypotheses it was asked to test. Reading it as
            # a capture would turn "I asked the question" into "I have the answer", which is the whole
            # failure mode of this lane in one filename.
            continue
        try:
            blob = json.loads(art.read_text(encoding="utf-8"))
        except Exception as exc:                                    # noqa: BLE001 - torn ≠ absent
            out["notes"].append(f"{art.name} could not be read ({exc}); its refutations are not "
                                f"credited")
            continue
        if not isinstance(blob, dict):
            out["notes"].append(f"{art.name} is not an experiment record ({type(blob).__name__}); "
                                f"nothing was credited from it")
            continue
        records = list(blob.get("claims") or [])
        verdicts = list(blob.get("verdicts") or [])
        if not records:
            out["notes"].append(f"{art.name} holds no arms — an empty experiment record proves nothing")
            continue
        if not verdicts:
            out["notes"].append(f"{art.name} was never judged (no verdicts): its arms are facts with "
                                f"no reader, credited as nothing")
            continue
        out["experiments"] += 1
        out["artefacts"].append(str(art))
        made = store.record(verdicts, scene=str(blob.get("scene") or ""),
                            seed=int(blob.get("seed") or 0), feature=feature, role=role,
                            artefact=str(art.relative_to(root)),
                            subject_fp=str(blob.get("subject_fp") or ""))
        out["recorded"] += len(made)
        out["unmeasured"].extend(store.unmeasured(verdicts))
        if blob.get("attribution"):
            out["attribution"] = blob["attribution"]
    out["open"] = len(store.open(feature))
    out["notes"].extend(store.notes)
    return out
