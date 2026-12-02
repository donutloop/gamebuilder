"""What the loop *looks at* is itself a measurement — §3.5's diversity instrument.

Why this exists
---------------
The paper's warning about the outer loop is explicit: "without extrinsic incentives or explicit
diversity constraints, closed-loop systems may **self-narrow**, converging on locally familiar
patterns rather than exploring the wider space" — and the failure is invisible from inside, because
every individual step was locally rational. This harness has exactly the shape that predicts it: one
resident model, a bounded tool table, a budget per feature, and an allocator that ranks by measured
gain. Every one of those pushes toward re-probing what already answers.

Nothing in the earlier lanes could see it. `run_metrics.jsonl` counts *how many* boots a run took and
`core/agenda.py` counts what they achieved; neither asks **which of the game** they touched. A run can
ship five features, spend forty engine boots, and have forced one node property on one scene the whole
time — a healthy ledger and a project the loop is only ever reading the same corner of.

So this file reads the artefacts the other lanes already wrote (`.gamebuilder/perturb/*.json`,
`.gamebuilder/spec/*.json`, `.gamebuilder/agenda.jsonl`, `.gamebuilder/run_metrics.jsonl`) and the
offline scan's forceable-lever table, and reports **attention**: which levers were forced how many
times, which observables were sampled, which scenes and seeds were used, which oracles ran.

What it may and may not do
--------------------------
* It may **say**. One feed line, one cost-block row, one `run_metrics.jsonl` record.
* It may **name its own blindness**: a missing capture directory is `unknown`, never `0 probed`, and a
  denominator the scan could not supply is `None`, printed as such. A flattering zero about coverage is
  the failure this whole project refuses (rule 15: absence is unknown, never zero).
* It may **never gate, staff, or decide**. It imports no gate, no bar, no registry and no agent; no
  quality bar, evidence ledger, roadmap or role scope reads this module to conclude anything, and
  `tests/test_diversity_lane.py` enforces that by import scan. In particular it cannot queue a feature:
  "you have not looked at the rest of the game" is an observation for a human and the feed, not a work
  item — inventing boot-buying jobs because a counter looked narrow is rule 18's failure in a
  productive costume, and the allocator (which *does* spend) is where a diversity term would belong if
  one were ever justified.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

PERTURB = ".gamebuilder/perturb"
SPEC = ".gamebuilder/spec"
AGENDA = ".gamebuilder/agenda.jsonl"
METRICS = ".gamebuilder/run_metrics.jsonl"

#: Below this many lever-forcing boots, "you only touched one lever" is arithmetic, not a pattern.
#: Three boots on one lever is a focused investigation; the self-narrowing the paper describes is a
#: property of a run's *habit*, and a habit needs samples.
MIN_BOOTS = 6
#: One lever carrying this share of all forcing is a habit rather than a coincidence.
CONCENTRATION = 0.8
#: And touching this share of what the loop *could* force (with ≥ MIN_BOOTS) is what narrowing means.
COVERAGE_FLOOR = 0.15


def _count(dst: dict[str, int], key: str, by: int = 1) -> None:
    if key:
        dst[key] = dst.get(key, 0) + by


def _lines(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out: list[dict] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:                                           # noqa: BLE001 - torn ≠ absent
                continue
            if isinstance(rec, dict):
                out.append(rec)
    except OSError:
        return []
    return out


def _lever_of(rec: dict[str, Any]) -> str:
    """The lever an arm record names, in the abductor's own spelling (one vocabulary, one denominator)."""
    if str(rec.get("kind") or "") == "input_effect" or rec.get("action"):
        action = str(rec.get("action") or "")
        return f"action:{action}" if action else ""
    node, prop = str(rec.get("node") or ""), str(rec.get("property") or "")
    return f"{node}.{prop}" if node and prop else ""


@dataclass
class Attention:
    """Where the loop's measurement attention actually went."""

    levers: dict[str, int] = field(default_factory=dict)
    observables: dict[str, int] = field(default_factory=dict)
    scenes: dict[str, int] = field(default_factory=dict)
    seeds: dict[int, int] = field(default_factory=dict)
    rules: dict[str, int] = field(default_factory=dict)
    oracles: dict[str, int] = field(default_factory=dict)
    captures: int = 0
    boots: int = 0                                     # boots that forced a lever
    #: Denominators. `None` means the instrument could not read them — which is *unknown*, and is
    #: printed as unknown rather than as "0 of 0, 100% covered".
    forceable: int | None = None
    actions_mapped: int | None = None
    scripts: int | None = None
    scenes_on_disk: int | None = None
    missing: list[str] = field(default_factory=list)
    at: float = field(default_factory=time.time)

    # ------------------------------------------------------------------ the numbers
    def coverage(self) -> float | None:
        """Share of the forceable levers that have ever been forced. `None` = no denominator."""
        if not self.forceable:
            return None
        return round(len(self.levers) / float(self.forceable), 4)

    def concentration(self) -> float | None:
        """Share of forcing boots spent on the single most-forced lever."""
        if not self.boots or not self.levers:
            return None
        return round(max(self.levers.values()) / float(self.boots), 4)

    def top_lever(self) -> tuple[str, int] | None:
        if not self.levers:
            return None
        name = max(self.levers.items(), key=lambda kv: (kv[1], kv[0]))
        return name[0], name[1]

    # ------------------------------------------------------------------ what it says
    def narrowing(self) -> list[str]:
        """Sentences naming a habit, or [] when nothing here supports the claim.

        Each one carries its own number, because "you are narrowing" is a mood and "12 of 12 boots
        forced `Player.pitch_scale`" is a measurement a person can check in the artefacts.
        """
        out: list[str] = []
        top = self.top_lever()
        if self.boots >= MIN_BOOTS and top:
            share = self.concentration() or 0.0
            if share >= CONCENTRATION and top[1] >= MIN_BOOTS:
                out.append(f"{top[1]} of {self.boots} perturbation boots forced one lever "
                           f"(`{top[0]}`) — the loop keeps asking the same corner of the game")
        cov = self.coverage()
        if self.boots >= MIN_BOOTS and cov is not None and cov <= COVERAGE_FLOOR:
            out.append(f"{len(self.levers)} of {self.forceable} forceable levers have ever been forced "
                       f"({int(cov * 100)}%) — most of the game has never been touched by an "
                       f"intervention")
        if self.boots >= MIN_BOOTS and len(self.seeds) == 1:
            out.append(f"every one of the {self.boots} forcing boots used seed "
                       f"{next(iter(self.seeds))} — the schedule has never been varied, so nothing here "
                       f"tests whether the answer depends on it")
        if self.captures >= MIN_BOOTS and self.scenes and len(self.scenes) == 1 and cov is not None \
                and (self.scenes_on_disk or 0) > 1:
            out.append(f"all {self.captures} captures are from `{next(iter(self.scenes))}` while "
                       f"{self.scenes_on_disk} scenes exist — the other scenes have never been played "
                       f"by anything")
        return out

    def to_dict(self) -> dict[str, Any]:
        return {"levers": dict(sorted(self.levers.items(), key=lambda kv: (-kv[1], kv[0]))[:12]),
                "distinct_levers": len(self.levers),
                "forceable": self.forceable,
                "lever_coverage": self.coverage(),
                "concentration": self.concentration(),
                "observables": dict(sorted(self.observables.items(), key=lambda kv: (-kv[1], kv[0]))[:12]),
                "distinct_observables": len(self.observables),
                "scenes": dict(sorted(self.scenes.items(), key=lambda kv: (-kv[1], kv[0]))[:6]),
                "scenes_on_disk": self.scenes_on_disk,
                "seeds": sorted(self.seeds),
                "oracles": dict(sorted(self.oracles.items())),
                "captures": self.captures,
                "forcing_boots": self.boots,
                "scripts": self.scripts,
                "actions_mapped": self.actions_mapped,
                "narrowing": self.narrowing(),
                "missing": list(self.missing),
                "at": self.at}


def report(workspace: Path | str, *, scan: Any = None) -> Attention:
    """Read the captures on disk. Offline, byte-reading only: no engine, no GPU seat, no completion.

    `scan` is the offline `ProjectScan`: pass the caller's so one scan is read by many lanes, pass
    `False` to skip the denominators, leave it `None` to resolve and read one here (still offline — this
    module boots nothing on a reader's behalf, rule 8). Without a denominator every share is `None` and
    is *said* as unknown, which is the difference between this lane and a coverage badge.
    """
    root = Path(workspace).expanduser()
    a = Attention()
    if scan is None:
        scan = _auto_scan(root, a)
    for sub, kind in ((PERTURB, "perturb"), (SPEC, "spec")):
        d = root / sub
        if not d.is_dir():
            a.missing.append(f"no {kind} captures on disk ({sub}/) — coverage of that lane is "
                             f"unknown, not zero")
            continue
        for art in sorted(d.glob("*.json")):
            if art.name == "claims.json":                   # the lane's input, not a capture
                continue
            try:
                blob = json.loads(art.read_text(encoding="utf-8"))
            except Exception as exc:                        # noqa: BLE001 - torn ≠ absent
                a.missing.append(f"{art.name} could not be read ({exc}); its boots are not counted")
                continue
            if not isinstance(blob, dict):
                continue
            a.captures += 1
            scene = str(blob.get("scene") or "")
            if scene:
                _count(a.scenes, scene)
            try:
                seed = int(blob.get("seed") or 0)
            except (TypeError, ValueError):
                seed = 0
            a.seeds[seed] = a.seeds.get(seed, 0) + 1
            forced_here = False
            for rec in (blob.get("arms") or []):
                if not isinstance(rec, dict):
                    continue
                lever = _lever_of(rec)
                if lever:
                    _count(a.levers, lever)
                    forced_here = True
                for arm in (rec.get("arms") or {}).values():
                    if isinstance(arm, dict):
                        for bag in ("observed", "values"):
                            for name in (arm.get(bag) or {}):
                                _count(a.observables, str(name))
            for v in (blob.get("verdicts") or []):
                if isinstance(v, dict):
                    if v.get("observable"):
                        _count(a.observables, str(v["observable"]))
                    if v.get("rule"):
                        _count(a.rules, str(v["rule"]))
            if forced_here:
                a.boots += 1
    for rec in _lines(root / AGENDA):
        _count(a.oracles, f"agenda:{rec.get('kind') or '?'}")
    for rec in _lines(root / METRICS):
        role = str(rec.get("role") or "")
        if role.startswith("oracle:") or role.startswith("supervisor:"):
            _count(a.oracles, role)
    if scan is not None:
        a.scenes_on_disk = len(getattr(scan, "scenes", {}) or {}) or None
        a.scripts = len(getattr(scan, "scripts", {}) or {}) or None
        a.actions_mapped = len(getattr(scan, "input_actions", {}) or {}) or None
        try:
            from .abduction import levers as _levers        # the abductor's own definition of forceable
            table = _levers(scan)
            a.forceable = len(table) or None
        except Exception as exc:                            # noqa: BLE001 - a denominator, not a verdict
            a.missing.append(f"the forceable-lever table could not be read ({type(exc).__name__}) — "
                             f"coverage is unknown, not 0%")
    elif scan is False:
        a.missing.append("the denominator was not asked for (scan=False), so this report counts what was "
                         "probed and cannot say what was not")
    return a


def _auto_scan(root: Path, a: Attention) -> Any:
    """The zero-config offline scan, through the same resolver the godot lane uses. May return None."""
    try:
        from ..detect import find_godot_projects
        from ..tools.godot_project import scan_project
        found = find_godot_projects(root)
        proj = found[0] if found else root
        scan = scan_project(proj)
        if not getattr(scan, "has_project", False):
            a.missing.append(f"no engine project found under {root} — there is no denominator to "
                             f"compare against, so coverage is unknown")
            return None
        return scan
    except Exception as exc:                                    # noqa: BLE001 - absence, not a verdict
        a.missing.append(f"the offline scan could not be read ({type(exc).__name__}) — coverage is "
                         f"unknown, not 0%")
        return None


def summarise(a: Attention) -> str:
    """One line for the feed or the cost block. Numbers first, the refusal to flatter included."""
    cov = a.coverage()
    bits = [f"{len(a.levers)}" + (f"/{a.forceable}" if a.forceable is not None else "/?")
            + " levers forced",
            f"{len(a.observables)} observable(s) sampled",
            f"{len(a.seeds)} seed(s)"]
    if cov is not None:
        bits.append(f"{int(cov * 100)}% of the game ever intervened on")
    else:
        bits.append("coverage unknown (no scan denominator)")
    if not a.captures:
        return "measurement attention: nothing has been captured yet — " + ", ".join(bits)
    return f"measurement attention: {', '.join(bits)}"


def note(a: Attention) -> str:
    """The closing block's sentence, narrowing included. Empty string when there is nothing to show.

    Deliberately quiet when the project is untouched: an operator who has run one feature should not be
    shown wallpaper about their meagreness, and a run that has probed widely should not be lectured.
    """
    lines = a.narrowing()
    if not lines and a.captures < MIN_BOOTS:
        return ""
    text = summarise(a)
    if lines:
        text += " — " + "; ".join(lines)
    return diag_clip(text, 520)


def diag_clip(text: str, width: int) -> str:
    """A drop that names itself (rule 20). Kept local so no rendering budget can silence a finding."""
    try:
        from ..util import diag
        return diag.clip(text, width)
    except Exception:                                       # noqa: BLE001 - the fallback is the whole text
        return text if len(text) <= width else text[:width] + f"… [+{len(text) - width} chars]"


def observe(workspace: Path | str, *, scan: Any = None, metrics: Iterable[Any] = ()) -> Attention:
    """`report()` plus the one `run_metrics.jsonl` line that makes the claim checkable later.

    Writing this record is the lane's only side effect, and it is instrumentation: nothing reads it to
    decide anything, and a run that cannot write it loses a debug line rather than a feature.
    """
    a = report(workspace, scan=scan)
    try:
        root = Path(workspace).expanduser()
        rec = {"ev": "diversity", "at": a.at}
        rec.update(a.to_dict())
        out = root / METRICS
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
    except Exception:                                         # noqa: BLE001 - a ledger, never a wedge
        pass
    return a
