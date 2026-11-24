"""The objective: what "better" means, measured — and what to chase once the current answer is met.

Why the factory needs a target it can *measure*
-----------------------------------------------
"Keep trying until the game is better" is only a rule if "better" is a number somebody can point
at, and "keep trying" is only safe if every attempt can be checked for having moved it. This file is
where both halves live:

* :class:`GameIndex` — a set of facts read out of artefacts already on disk (evidence records,
  acceptance answers, frame reviews, lighting read-backs, playtest samples, asset audits, the git
  log). Anything nobody measured reads as **unknown**, never as zero and never as a pass: a run that
  passes a gate because nobody looked is the failure mode AGENTS.md rule 6 refuses.
* :class:`Spine` — the six stages a *playable* game must pass, in dependency order: it boots → the
  input map answers → the player's action changes the world → a goal state is reachable → the game
  restarts → it is stable for N frames. The spine is the 24-hour definition of "first working
  version", and nothing on the polish ladder outranks an open spine stage. That ordering is the
  difference between a game that exists at hour 8 and a mood board at hour 24.
* :class:`ObjectiveBook` — the targets currently in force, plus :meth:`ObjectiveBook.ratchet`, which
  is the answer to "what happens when they are all met?" — *new targets are derived and the loop
  goes after those*. When the frame is on screen, the next question is whether it is the frame the
  art bible promised; when the tests pass, the next question is whether enough of them pass. A
  target that no probe can measure is refused with `[target-invalid]` naming the metric, exactly as
  `core/art_direction.py` refuses an unmeasurable look target.

Everything here is offline: no engine, no GPU seat, no tokens. That is deliberate — the objective is
the instrument panel, and an instrument panel that itself costs a completion is a lie you pay for.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

log = logging.getLogger("gamebuilder.objective")

#: The product promise the whole scheduler is paced against: a first *working* version of the game
#: inside one day of wall clock on one DGX Spark, with the Qwen 3.8 instance resident the whole time.
DAY_S = 24 * 3600.0


# ------------------------------------------------------------------------------ measurement
def _jload(path: Path) -> dict[str, Any]:
    try:
        val = json.loads(path.read_text(encoding="utf-8"))
        return val if isinstance(val, dict) else {}
    except (OSError, ValueError):
        return {}


def _json_tree(root: Path, limit: int = 200) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        for p in sorted(root.rglob("*.json")):
            if p.name.startswith("."):
                continue
            d = _jload(p)
            if d:
                d.setdefault("__path__", str(p))
                out.append(d)
            if len(out) >= limit:
                break
    except OSError:
        return out
    return out


@dataclass
class Fact:
    """One measured quantity, or an honest `unknown` naming what would have to be captured."""

    metric: str
    value: float | None = None
    unit: str = ""
    evidence: str = ""
    note: str = ""

    @property
    def known(self) -> bool:
        return self.value is not None

    def __str__(self) -> str:
        if not self.known:
            return f"{self.metric}=unknown ({self.note or 'nobody measured it'})"
        return f"{self.metric}={self.value:g}{self.unit} ← {Path(self.evidence).name or 'derived'}"


@dataclass
class GameIndex:
    """The state of the game as the artefacts describe it. Read-only, offline, cacheable."""

    facts: dict[str, Fact] = field(default_factory=dict)
    unknown: list[str] = field(default_factory=list)

    def value(self, metric: str) -> float | None:
        f = self.facts.get(metric)
        return f.value if f and f.known else None

    def fact(self, metric: str) -> Fact:
        return self.facts.get(metric) or Fact(metric, note="not a known metric")

    def set(self, f: Fact) -> None:
        self.facts[f.metric] = f
        if not f.known and f.metric not in self.unknown:
            self.unknown.append(f.metric)

    @property
    def complete(self) -> bool:
        return not self.unknown

    def summary(self) -> str:
        known = [str(f) for f in self.facts.values() if f.known]
        return f"{len(known)} measured · {len(self.unknown)} unmeasured" + (
            f": {', '.join(self.unknown[:6])}" if self.unknown else "")


#: metric -> (probe, unit). Each probe returns a Fact; `None` means "no artefact says", never 0.
PROBES: dict[str, tuple[Callable[[Path, dict[str, Any]], Fact], str]] = {}


def probe(metric: str, unit: str = "") -> Callable:
    def deco(fn: Callable[[Path, dict[str, Any]], Fact]) -> Callable:
        PROBES[metric] = (fn, unit)
        return fn
    return deco


def _ledger_records(ctx: dict[str, Any]) -> list[Any]:
    return list(ctx.get("records") or [])


def scan_dict(scan: Any) -> dict[str, Any]:
    """One shape for the offline scan, whether the caller has a `ProjectScan` or its dict twin.

    The probes are read by the factory (which has the object, from `godot_project.scan_project`) and
    by tests and `gamebuilder gaps` (which have a dict), and a probe that silently reads a missing
    attribute off the wrong one reports "nothing is wrong" — a normaliser that raises on neither
    shape is the difference between an instrument and a comfort blanket.
    """
    if scan is None:
        return {}
    if isinstance(scan, dict):
        raw = dict(scan)
        counts = raw.get("counts") or {}
        errs = raw.get("errors") if isinstance(raw.get("errors"), list) else (raw.get("problems") or [])
        return {
            # "No scan" and "a scan that found nothing" are different facts, and the whole structural
            # gate turns on telling them apart: an empty dict is the absence of a scan, never a clean
            # one. Anything with a field in it is a scan that ran.
            "available": raw.get("available", bool(raw)),
            "scenes": raw.get("scenes", counts.get("scenes", 0)),
            "scripts": raw.get("scripts", counts.get("scripts", 0)),
            "assets": raw.get("assets", counts.get("assets", 0)),
            "input_actions": raw.get("input_actions", counts.get("input_actions", 0)),
            "errors": errs,
        }
    counts = getattr(scan, "counts", {}) or {}
    problems = list(getattr(scan, "problems", []) or [])
    errs = [p for p in problems if getattr(p, "severity", "") == "error"] or \
        (problems if not any(getattr(p, "severity", "") for p in problems) else [])
    return {
        "available": bool(getattr(scan, "has_project", False)),
        "scenes": len(getattr(scan, "scenes", {}) or {}) or counts.get("scenes", 0),
        "scripts": len(getattr(scan, "scripts", {}) or {}) or counts.get("scripts", 0),
        "assets": len(getattr(scan, "assets", []) or []) or counts.get("assets", 0),
        "input_actions": len(getattr(scan, "input_actions", {}) or {})
        or counts.get("input_actions", 0),
        "errors": errs,
    }


def _scan(ctx: dict[str, Any]) -> dict[str, Any]:
    cached = ctx.get("_scan")
    if cached is None:
        cached = ctx["_scan"] = scan_dict(ctx.get("scan"))
    return cached


@probe("verified_commits")
def _p_verified(root: Path, ctx: dict[str, Any]) -> Fact:
    recs = [r for r in _ledger_records(ctx) if getattr(r, "green", False) and getattr(r, "sha", "")]
    shas = {getattr(r, "sha", "") for r in recs}
    return Fact("verified_commits", float(len(shas)), evidence=str(ctx.get("ledger_path") or ""))


@probe("features_done")
def _p_done(root: Path, ctx: dict[str, Any]) -> Fact:
    feats = list(ctx.get("features") or [])
    return Fact("features_done", float(sum(1 for f in feats if getattr(f, "status", "") == "done")),
                evidence=".gamebuilder/roadmap.json")


@probe("tests_passing")
def _p_tests(root: Path, ctx: dict[str, Any]) -> Fact:
    green = [r for r in _ledger_records(ctx) if getattr(r, "tests_passed", 0) and not getattr(r, "tests_failed", 0)]
    if not green:
        return Fact("tests_passing", note="no captured test run with a passing tally "
                                          "(godot_cli_test writes one)")
    best = max(green, key=lambda r: getattr(r, "tests_passed", 0))
    return Fact("tests_passing", float(getattr(best, "tests_passed", 0)),
                evidence=str(getattr(best, "id", "") or "evidence"))


@probe("tests_failing")
def _p_tests_failing(root: Path, ctx: dict[str, Any]) -> Fact:
    red = [r for r in _ledger_records(ctx) if getattr(r, "tests_failed", 0)]
    if not red:
        latest = [r for r in _ledger_records(ctx) if getattr(r, "tests_passed", 0)]
        if not latest:
            return Fact("tests_failing", note="no captured test run at all")
        return Fact("tests_failing", 0.0, evidence=str(getattr(latest[-1], "id", "")))
    return Fact("tests_failing", float(max(getattr(r, "tests_failed", 0) for r in red)),
                evidence=str(getattr(red[-1], "id", "")))


@probe("scenes")
def _p_scenes(root: Path, ctx: dict[str, Any]) -> Fact:
    scan = _scan(ctx)
    if not scan.get("available"):
        return Fact("scenes", note="no project.godot to scan — there is no project yet")
    n = scan.get("scenes")
    return Fact("scenes", float(len(n) if isinstance(n, (list, tuple)) else (n or 0)))


@probe("scripts")
def _p_scripts(root: Path, ctx: dict[str, Any]) -> Fact:
    scan = _scan(ctx)
    if not scan.get("available"):
        return Fact("scripts", note="no project.godot to scan — there is no project yet")
    n = scan.get("scripts") or scan.get("gdscripts") or []
    return Fact("scripts", float(len(n) if isinstance(n, (list, tuple)) else (n or 0)))


@probe("input_actions")
def _p_input(root: Path, ctx: dict[str, Any]) -> Fact:
    """Actions the engine will actually put in its `InputMap`, counted out of `project.godot`.

    This metric exists because the spine's "the player can play" rung used to be measured by the
    *script count*: a project with one `main.gd` and no `[input]` section at all climbed it, which is
    the check-that-passes-on-nothing AGENTS.md refuses. The offline scan parses the section and
    rejects the malformed shapes (`input-action-shape`), so a counted action is one Godot can load.
    """
    scan = _scan(ctx)
    if not scan.get("available"):
        return Fact("input_actions", note="no project.godot to read the [input] section from")
    n = scan.get("input_actions")
    return Fact("input_actions", float(len(n) if isinstance(n, (list, tuple, dict)) else (n or 0)),
                evidence="project.godot")


@probe("frames_reviewed")
def _p_frames(root: Path, ctx: dict[str, Any]) -> Fact:
    live = 0
    src = ""
    for d in _json_tree(root / "frames", 40):
        if d.get("frame_sha256") and not d.get("blank"):
            live += 1
            src = str(d.get("__path__") or "")
    return Fact("frames_reviewed", float(live) if live else None, evidence=src,
                note="no vision review of a captured frame exists yet")


@probe("frames_blank")
def _p_blank(root: Path, ctx: dict[str, Any]) -> Fact:
    for d in _json_tree(root / "frames", 40):
        if d.get("blank"):
            return Fact("frames_blank", 1.0, evidence=str(d.get("__path__") or ""))
    return Fact("frames_blank", 0.0)


@probe("lighting_readback")
def _p_light(root: Path, ctx: dict[str, Any]) -> Fact:
    good = [d for d in _json_tree(root / "env", 20) if d.get("matched", d.get("mismatches")) not in (None, [])]
    n = sum(1 for d in _json_tree(root / "env", 20) if not d.get("mismatches"))
    return Fact("lighting_readback", float(n) if n else None,
                evidence=str((good or [{}])[0].get("__path__", "")),
                note="no engine read-back of the authored lighting (godot_cli_environment)")


@probe("playtests")
def _p_playtests(root: Path, ctx: dict[str, Any]) -> Fact:
    runs = _json_tree(root / "playtest", 20)
    return Fact("playtests", float(len(runs)) if runs else None,
                evidence=str((runs or [{}])[0].get("__path__", "")),
                note="no instrumented playtest captured (godot_cli_playtest)")


@probe("frames_sampled")
def _p_frames_sampled(root: Path, ctx: dict[str, Any]) -> Fact:
    best = 0.0
    src = ""
    for d in _json_tree(root / "playtest", 20):
        n = float(d.get("frames_sampled") or d.get("frames") or 0)
        if n > best:
            best, src = n, str(d.get("__path__") or "")
    return Fact("frames_sampled", best or None, evidence=src,
                note="no playtest has sampled any frames yet")


@probe("fps_measured")
def _p_fps(root: Path, ctx: dict[str, Any]) -> Fact:
    vals = [float(d.get("fps") or 0) for d in _json_tree(root / "playtest", 20)] + \
           [float(getattr(r, "metrics", {}).get("fps", 0) or 0) for r in _ledger_records(ctx)]
    vals = [v for v in vals if v > 0]
    return Fact("fps_measured", max(vals) if vals else None, unit=" fps",
                note="no frame counter sampled through a real run")


@probe("p95_frame_ms")
def _p_p95(root: Path, ctx: dict[str, Any]) -> Fact:
    vals = [float(d.get("p95_frame_ms") or d.get("frame_time_p95_ms") or 0)
            for d in _json_tree(root / "playtest", 20)]
    vals = [v for v in vals if v > 0]
    return Fact("p95_frame_ms", min(vals) if vals else None, unit=" ms",
                note="no frame-time distribution captured")


@probe("draw_calls")
def _p_draws(root: Path, ctx: dict[str, Any]) -> Fact:
    vals = [float(getattr(r, "metrics", {}).get("draw_calls", 0) or 0) for r in _ledger_records(ctx)]
    vals = [v for v in vals if v > 0]
    return Fact("draw_calls", min(vals) if vals else None,
                note="no Performance monitor read during a pass")


@probe("assets_textured_pbr")
def _p_pbr(root: Path, ctx: dict[str, Any]) -> Fact:
    audit = ctx.get("assets") or {}
    n = audit.get("textured_pbr")
    return Fact("assets_textured_pbr", float(n) if n is not None else None,
                evidence=".gamebuilder/ASSETS.md",
                note="no material in the project carries baseColor+normal maps yet (core/textures.py)")


@probe("vendor_receipts")
def _p_vendor(root: Path, ctx: dict[str, Any]) -> Fact:
    n = len(list((root / "vendor").glob("*.json"))) if (root / "vendor").is_dir() else 0
    return Fact("vendor_receipts", float(n) if n else None,
                note="no borrowed asset has been pulled with a licence receipt")


@probe("acceptance_met")
def _p_accept(root: Path, ctx: dict[str, Any]) -> Fact:
    rows = _json_tree(root / "acceptance", 40)
    met = sum(1 for d in rows for c in (d.get("criteria") or [])
              if isinstance(c, dict) and c.get("met") and str(c.get("evidence") or "").strip())
    return Fact("acceptance_met", float(met) if met else None,
                evidence=str((rows or [{}])[0].get("__path__", "")),
                note="no acceptance criterion has been answered with evidence")


@probe("unevidenced_claims")
def _p_unevidenced(root: Path, ctx: dict[str, Any]) -> Fact:
    rows = _json_tree(root / "acceptance", 40) + _json_tree(root / "playtest", 20)
    n = sum(1 for d in rows for v in (d.get("criteria") or d.get("checks") or [])
            if isinstance(v, dict) and str(v.get("status", "")).lower() == "unevidenced")
    return Fact("unevidenced_claims", float(n), note="nothing is claiming anything without proof")


@probe("structural_errors")
def _p_structural(root: Path, ctx: dict[str, Any]) -> Fact:
    """Errors the engine-free scan names. **Unknown, not zero, when no scan has run.**

    This is a spine gate, so the difference matters: a run that never called `godot_cli_audit` would
    otherwise read `structural_errors=0`, hold the stage, and go polishing a project nobody has
    parsed. Absence of a measurement is never a pass (AGENTS.md rule 6).
    """
    scan = _scan(ctx)
    if not scan.get("available"):
        return Fact("structural_errors", note="no offline scan has run — run godot_cli_audit")
    errs = scan.get("errors") or []
    return Fact("structural_errors", float(len(errs)),
                evidence=".gamebuilder (offline scan)",
                note="")


@probe("verify_exit")
def _p_exit(root: Path, ctx: dict[str, Any]) -> Fact:
    recs = _ledger_records(ctx)
    for r in reversed(recs):
        code = getattr(r, "exit_code", None)
        if code is not None:
            return Fact("verify_exit", float(code), evidence=str(getattr(r, "id", "")))
    return Fact("verify_exit", note="no engine pass has been captured yet")


def measure(root: Path | str, *, records: list[Any] | None = None, scan: dict[str, Any] | None = None,
            features: Iterable[Any] | None = None, assets: dict[str, Any] | None = None,
            ledger_path: str = "") -> GameIndex:
    """Read every probe over the artefacts. Unknown stays unknown; absence is never a pass."""
    root = Path(root)
    ctx = {"records": records or [], "scan": scan or {}, "features": list(features or []),
           "assets": assets or {}, "ledger_path": ledger_path}
    idx = GameIndex()
    for metric, (fn, unit) in PROBES.items():
        try:
            f = fn(root, ctx)
        except Exception as exc:                            # noqa: BLE001 - one bad probe must not blind the run
            log.debug("probe %s failed: %s", metric, exc)
            f = Fact(metric, note=f"probe failed: {type(exc).__name__}")
        f.unit = f.unit or unit
        idx.set(f)
    return idx


# ------------------------------------------------------------------------------------ spine
@dataclass(frozen=True)
class Stage:
    """One rung of "is there a game yet?" — with the oracle that can answer it and the cost of asking."""

    key: str
    title: str
    metric: str
    need: float
    op: str
    oracle: str
    hint: str

    def holds(self, idx: GameIndex) -> bool | None:
        """True/false when an artefact says so, `None` when nobody has looked yet."""
        v = idx.value(self.metric)
        if v is None:
            return None
        return _cmp(v, self.op, self.need)


def _cmp(v: float, op: str, need: float) -> bool:
    return {"==": v == need, ">=": v >= need, "<=": v <= need, ">": v > need, "<": v < need}.get(op, False)


#: Dependency order, not a wish list. A factory that polishes a scene that never boots has paid for
#: a screenshot of nothing — which is precisely how the previous pipeline spent three features.
SPINE: tuple[Stage, ...] = (
    Stage("boots", "the project boots without engine errors", "verify_exit", 0, "==", "engine-verify",
          "godot_cli_validate green, and the offline scan clean"),
    Stage("structural", "no missing resource or broken script in the tree", "structural_errors", 0, "==",
          "offline-scan", "godot_cli_audit names file:line for anything unresolvable"),
    Stage("input", "the player's keys are mapped in the engine's own InputMap", "input_actions", 1, ">=",
          "offline-scan", "the [input] section must parse and hold a real action; an input map Godot "
          "cannot load is an unplayable game that boots green"),
    Stage("responds", "an action changes the world (camera/physics moved)", "frames_sampled", 10, ">=",
          "playtest", "godot_cli_playtest samples process/physics frames per action"),
    Stage("goal", "a goal state is reachable and reported by a test", "tests_passing", 1, ">=",
          "engine-verify", "a test that asserts the win/lose condition, not that a file exists"),
    Stage("restart", "the game can be lost and restarted (state resets)", "acceptance_met", 1, ">=",
          "judge", "the acceptance answer for the restart criterion, with evidence"),
    Stage("stable", "stable under an instrumented run at the frame target", "fps_measured", 30, ">=",
          "playtest", "fps sampled through the run, not asserted in prose"),
)


class Spine:
    """The playable ladder. The broker works the *first unheld* stage and nothing outranks it.

    A stage whose probe is unknown is not "failed" and not "passed": it is a gap, and the stage's
    oracle is what closes it. Marking the ladder from the top also encodes the one thing a
    generate-anything loop gets wrong over and over — asking "is it pretty?" about a build that does
    not boot.
    """

    stages = SPINE

    def __init__(self, idx: GameIndex):
        self.idx = idx

    def status(self) -> list[tuple[Stage, bool | None]]:
        return [(s, s.holds(self.idx)) for s in self.stages]

    @property
    def first_open(self) -> Stage | None:
        for s in self.stages:
            if s.holds(self.idx) is not True:
                return s
        return None

    @property
    def complete(self) -> bool:
        return self.first_open is None

    @property
    def score(self) -> float:
        """0..1 of the spine held. Unknown stages count as unheld — the pessimistic reading, on purpose."""
        held = sum(1 for s in self.stages if s.holds(self.idx) is True)
        return round(held / len(self.stages), 3)

    def render(self) -> list[str]:
        out = []
        for s, ok in self.status():
            glyph = "✓" if ok is True else ("✗" if ok is False else "?")
            v = self.idx.value(s.metric)
            shown = f"{s.metric}={v:g}" if v is not None else f"{s.metric}=unmeasured"
            out.append(f"  [{glyph}] {s.key:<11} {s.title[:52]:<52} {shown:<28} → {s.oracle}")
        return out


# -------------------------------------------------------------------------------- objectives
@dataclass
class Target:
    """One enforced claim about the game, with the metric that decides it and the oracle that can move it."""

    metric: str
    op: str
    value: float
    tier: int = 1
    unit: str = ""
    source: str = "baseline"          # baseline | ratchet | operator | spine | bible
    feature: str = ""
    origin: str = ""                  # gap id it was derived from, when it came from one
    id: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            self.id = f"t{self.tier}:{self.metric}:{self.op}{self.value:g}"

    @property
    def known(self) -> bool:
        return self.metric in PROBES

    def probe(self, idx: GameIndex) -> Fact:
        return idx.fact(self.metric)

    def verdict(self, idx: GameIndex) -> tuple[str, str]:
        """("met"|"missed"|"unmeasured", the sentence that says which)."""
        f = self.probe(idx)
        if not f.known:
            return "unmeasured", f"{self.metric} unmeasured — {f.note}"
        return ("met" if _cmp(f.value or 0.0, self.op, self.value) else "missed",
                f"{self.metric}={f.value:g}{self.unit} vs {self.op} {self.value:g}{self.unit}")

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "metric": self.metric, "op": self.op, "value": self.value,
                "tier": self.tier, "unit": self.unit, "source": self.source,
                "feature": self.feature, "origin": self.origin}

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> "Target":
        return Target(str(raw.get("metric") or ""), str(raw.get("op") or ">="),
                      float(raw.get("value") or 0), int(raw.get("tier") or 1),
                      str(raw.get("unit") or ""), str(raw.get("source") or "baseline"),
                      str(raw.get("feature") or ""), str(raw.get("origin") or ""),
                      str(raw.get("id") or ""))


@dataclass
class Rung:
    """The next number to demand for a metric once the current one is met — plus how to earn it.

    `tiers` is deliberately short and every entry is measurable: a ratchet that raises to a number
    nothing can measure is how a mood becomes a gate. `oracle` is what the broker must run to move
    the metric, so a raised target is immediately a gap with a cost, not a wish in a document.
    """

    metric: str
    tiers: tuple[float, ...]
    op: str = ">="
    unit: str = ""
    oracle: str = "engine-verify"
    note: str = ""

    def next_after(self, current: float | None) -> float | None:
        for t in self.tiers:
            if current is None or t > current:
                return t
        return None


RUNGS: dict[str, Rung] = {r.metric: r for r in (
    Rung("structural_errors", (0,), "==", oracle="offline-scan",
         note="the offline scan must name nothing: a missing ext_resource boots green and lies"),
    Rung("scripts", (1, 4, 8, 14, 22), oracle="author", note="real systems, not one godot main scene"),
    Rung("input_actions", (1, 3, 6), oracle="offline-scan",
         note="move/jump/fire/restart as actions the engine loads, not a hand-joined keycode"),
    Rung("scenes", (1, 3, 6, 10), oracle="author", note="menu, arena, game-over as their own scenes"),
    Rung("tests_passing", (1, 4, 10, 18, 30), oracle="engine-verify",
         note="zero tests passing is not green; the tally has to grow with the systems"),
    Rung("frames_reviewed", (1, 3, 8, 16), oracle="frame-review",
         note="every visual claim needs a critique of those exact bytes"),
    Rung("lighting_readback", (1, 2, 4), oracle="lighting-readback",
         note="authored lighting that the saved file agrees with"),
    Rung("playtests", (1, 2, 5, 10), oracle="playtest", note="an instrumented run per feel change"),
    Rung("fps_measured", (30, 45, 60), oracle="playtest",
         note="the art bible's own frame target wins when it has one"),
    Rung("assets_textured_pbr", (1, 3, 8), oracle="author",
         note="factors are a greybox with a file size attached"),
    Rung("acceptance_met", (1, 4, 10, 20), oracle="judge",
         note="a criterion nobody answered with evidence is not a criterion met"),
    Rung("verified_commits", (1, 3, 8, 16, 30), oracle="engine-verify",
         note="a sha with a captured verdict behind it"),
)}


class ObjectiveBook:
    """.gamebuilder/objective.json — the targets in force, and the ratchet that raises them.

    The loop's contract with the operator: it always has a named next thing to do, it never declares
    victory while the spine is open, and when everything currently demanded *is* met it derives the
    next tier rather than idling. `next_tier()` is where "metrics met → invent harder metrics" lives.
    """

    FILE = "objective.json"

    def __init__(self, root: Path | str, *, clock: Callable[[], float] = time.time,
                 frame_target_fps: float | None = None):
        self.root = Path(root)
        self.clock = clock
        self.targets: dict[str, Target] = {}
        self.log: list[dict[str, Any]] = []
        #: the art bible's own fps number: a look target the designer chose outranks our default tier.
        self.frame_target_fps = float(frame_target_fps) if frame_target_fps else None

    @property
    def path(self) -> Path:
        return self.root / self.FILE

    # --------------------------------------------------------------------- io
    def load(self) -> bool:
        raw = _jload(self.path)
        for t in raw.get("targets") or []:
            if isinstance(t, dict):
                try:
                    tg = Target.from_dict(t)
                except (TypeError, ValueError):
                    continue
                self.targets[tg.id] = tg
        self.log = list(raw.get("log") or [])[-200:]
        return bool(self.targets)

    def save(self) -> Path:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            payload = {"updated": self.clock(),
                       "targets": [t.to_dict() for t in self.targets.values()],
                       "log": self.log[-200:]}
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as exc:                              # noqa: BLE001 - the instrument never stops the run
            log.debug("objective book unwritable: %s", exc)
        return self.path

    # ---------------------------------------------------------------- targets
    def add(self, metric: str, op: str, value: float, *, tier: int = 1, source: str = "baseline",
            feature: str = "", origin: str = "") -> tuple[Target | None, str]:
        """Add a target — or refuse it. An unmeasurable metric comes back `[target-invalid]`."""
        if metric not in PROBES:
            return None, (f"[target-invalid] no probe can measure {metric!r}; known metrics: "
                          f"{', '.join(sorted(PROBES))}")
        if op not in ("==", ">=", "<=", ">", "<"):
            return None, f"[target-invalid] operator {op!r} is not comparable"
        t = Target(metric, op, float(value), tier=tier, unit=PROBES[metric][1], source=source,
                   feature=feature, origin=origin)
        self.targets[t.id] = t
        return t, ""

    def open_targets(self) -> list[Target]:
        return sorted(self.targets.values(), key=lambda t: (t.tier, t.metric))

    def scorecard(self, idx: GameIndex) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {"met": [], "missed": [], "unmeasured": []}
        for t in self.open_targets():
            kind, sentence = t.verdict(idx)
            out[kind].append(f"{t.id}: {sentence}")
        return out

    def met(self, idx: GameIndex) -> bool:
        if not self.targets:
            return False
        sc = self.scorecard(idx)
        return not sc["missed"] and not sc["unmeasured"]

    # ---------------------------------------------------------------- ratchet
    def next_tier(self, idx: GameIndex, *, feature: str = "") -> tuple[list[Target], list[str]]:
        """Derive the *next* set of targets from what is already true. This is the ratchet.

        Rules, all of them assertions in `tests/test_objective_lane.py`:

        * the spine comes first: while a stage is unheld, the raised targets are that stage's, and
          nothing on the polish ladder is ever raised above them — a "prettier frame" target on a
          game that does not boot is the exact mistake this loop made at 4 a.m.;
        * a metric only advances one tier at a time, and only past a number nobody measured before;
        * a rung with no tier left returns nothing (that metric is done — the run moves on to the
          next-worst metric rather than inventing an unmeasurable one);
        * the art bible's own frame target outranks our default fps tier, because it is the number
          somebody chose for the look, and `core/quality.py` already treats its absence as a breach.
        """
        new: list[Target] = []
        refused: list[str] = []
        stage = Spine(idx).first_open
        if stage is not None:
            rung = RUNGS.get(stage.metric) or Rung(stage.metric, (stage.need,), stage.op,
                                                   oracle=stage.oracle, note=stage.hint)
            want = stage.need if stage.metric not in RUNGS else (
                rung.next_after(idx.value(stage.metric)) or stage.need)
            if stage.metric not in PROBES:
                refused.append(f"[target-invalid] spine stage {stage.key!r} names {stage.metric!r}, "
                               f"which no probe can measure")
            else:
                t = Target(stage.metric, stage.op, float(want), tier=0,
                           unit=PROBES[stage.metric][1], source="spine", feature=feature,
                           origin=f"spine:{stage.key}")
                if t.id not in self.targets:
                    new.append(t)
            return new, refused

        # Spine closed → climb. The worst-measured metric goes first: the loop always chases its own
        # weakest measured dimension, which is what "every second closer to a better game" has to mean
        # to be implementable at all.
        lagging = []
        for metric, rung in RUNGS.items():
            cur = idx.value(metric)
            want = rung.next_after(cur if cur is not None and rung.op in (">=", ">", "==") else None)
            if want is None:
                continue
            if metric == "fps_measured" and self.frame_target_fps:
                want = max(want, float(self.frame_target_fps))
            gap = 1.0 if cur is None else (want - cur) / max(1.0, want)
            lagging.append((gap, metric, rung, want))
        lagging.sort(key=lambda x: (-x[0], x[1]))
        if self.frame_target_fps:
            # The bible's frame number is a constraint somebody *chose* for the look and that
            # `core/quality.py` already treats as a breach when it is missing, so it leads the climb
            # rather than competing with the other metrics for a slot in it. Left to the ranking, an
            # unmeasured `assets_textured_pbr` (gap 1.0 by definition) would quietly outrank a game
            # running at 45 fps against a 90 fps target — which is how a look goes unbuilt.
            cur = idx.value("fps_measured")
            want = max(float(self.frame_target_fps),
                       RUNGS["fps_measured"].next_after(cur) or float(self.frame_target_fps))
            if cur is None or cur < float(self.frame_target_fps):
                lagging = [x for x in lagging if x[1] != "fps_measured"]
                lagging.insert(0, (1.1, "fps_measured", RUNGS["fps_measured"], want))
        for gap, metric, rung, want in lagging[:3]:
            t = Target(metric, rung.op, float(want), tier=max(1, (int((idx.value(metric) or 0)) // 4) + 1),
                       unit=rung.unit, source="ratchet", feature=feature, origin=f"ratchet:{metric}")
            if t.id in self.targets:
                continue
            if metric not in PROBES:                        # unreachable by construction; belt and braces
                refused.append(f"[target-invalid] {metric} has no probe")
                continue
            new.append(t)
        return new, refused

    def raise_targets(self, idx: GameIndex, *, feature: str = "") -> tuple[int, list[str]]:
        """Commit the ratchet: put the next tier in force and say what just became the goal."""
        added, refused = self.next_tier(idx, feature=feature)
        for t in added:
            self.targets[t.id] = t
            self.log.append({"ts": self.clock(), "event": "raised", "target": t.id,
                             "source": t.source, "origin": t.origin})
        if added:
            self.save()
        return len(added), refused

    def render(self, idx: GameIndex) -> list[str]:
        sc = self.scorecard(idx)
        out = [f"targets in force: {len(self.targets)} · {len(sc['met'])} met · "
               f"{len(sc['missed'])} missed · {len(sc['unmeasured'])} unmeasured"]
        for line in sc["missed"][:5]:
            out.append(f"  ✗ {line}")
        for line in sc["unmeasured"][:5]:
            out.append(f"  ? {line}")
        spine = Spine(idx)
        out.append(f"spine {spine.score:.0%} held")
        out.extend(spine.render()[:3])
        return out


# ---------------------------------------------------------------------------- the 24-hour pace
@dataclass
class Pace:
    """Is the first working version still going to land inside a day? With measured numbers only.

    The 24-hour promise is a budget, and a budget needs measured costs rather than optimism: the
    box's own median engine-pass time and measured tok/s (from `host.dgx.Calibration`) decide whether
    the remaining spine stages can be settled before the deadline. `behind` is not a failure — it is
    the signal that makes the broker prefer free oracles over billed ones until the spine closes.
    """

    started: float
    now: Callable[[], float]
    budget_s: float = DAY_S
    estimate: Callable[[str], float] = lambda kind: -1.0

    @property
    def elapsed_s(self) -> float:
        return max(0.0, self.now() - self.started)

    @property
    def remaining_s(self) -> float:
        return max(0.0, self.budget_s - self.elapsed_s)

    def projected_s(self, stages: Sequence) -> float:
        """Rough wall-clock cost of the stages still open, in this box's own measured seconds.

        An unmeasured kind costs a minute here rather than nothing: a plan built on estimates of zero
        is always on schedule, which is the answer an instrument must never give.
        """
        total = 0.0
        for s in stages:
            est = self.estimate(ORACLE_COST.get(s.oracle, "offline"))
            total += est if est > 0 else 60.0               # unmeasured: a minute, not zero
        return total

    def behind(self, spine: Spine) -> str:
        open_stages = [s for s in spine.stages if s.holds(spine.idx) is not True]
        if not open_stages:
            return ""
        need = self.projected_s(open_stages)
        if need <= self.remaining_s:
            return ""
        return (f"behind the 24 h plan: {len(open_stages)} spine stages left, ~{need / 60:.0f} min of "
                f"measured work against {self.remaining_s / 60:.0f} min of budget — the broker should "
                f"run free oracles and batch the engine passes")


ORACLE_COST = {"offline-scan": "offline", "measure": "offline", "asset-audit": "offline",
               "respec": "offline", "retire": "offline", "checkpoint": "offline",
               "engine-verify": "engine", "frame-review": "engine", "lighting-readback": "engine",
               "playtest": "engine", "author": "session", "judge": "session",
               "vendor-decide": "session", "library-pull": "session"}
