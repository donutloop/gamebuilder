"""Real executors for the broker's oracles — where a claim meets the instrument that closes it.

`core/broker.py` is a scheduler and nothing else: it takes an `executors` map and every entry in
the tests is a double. That is the right shape for testing ordering, no-repeat and bounded waits,
and the wrong shape for claiming the loop works — a `ok=True` from a fake is the fail-open AGENTS.md
rule 5 was written against. This file is where each oracle meets its real lane, under two rules:

* **an artefact or it did not happen.** Every executor writes bytes under the oracle's own
  artefact directory and hands the ledger that path. `ok=True` with nothing on disk is refused by
  `GapLedger.settle`, and here it is refused before it is returned, so the failure names the
  executor that produced it rather than surfacing as an unexplained `missing-artefact` later.
* **"the instrument could not tell" is its own answer.** `unknown=True` reaches the ledger as a
  block with a reason. A missing `project.godot` does not mean "no structural errors" — it means
  nobody looked, which is the difference between an honest queue and one that quietly graduates
  broken projects (AGENTS.md: absence is `unknown`, never zero).

Which oracles are wired is stated in `WIRED`, and `gamebuilder gaps work` refuses to schedule any
other: an unwired oracle stays a receipt the broker records, not a claim of capability.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from .broker import ExecResult
from .gaps import Gap, ORACLES

log = logging.getLogger("gamebuilder.broker.lanes")

#: Oracles this build can actually run. Everything else answers `unwired`, which the ledger
#: receipts and steps past — the difference between "not tonight" and "investigated".
WIRED = ("offline-scan", "measure", "asset-audit", "engine-verify")


def _write_artefact(ws: Path, oracle: str, payload: dict[str, Any], *,
                    clock: Callable[[], float]) -> Path:
    """Land the capture where the ledger's artefact rule will look for it, and return the path.

    The directory is the oracle's own (`Oracle.artefact`), because that declaration is what
    `GapLedger.settle` checks: an executor that filed its evidence somewhere convenient would be
    settling gaps the ledger cannot audit.
    """
    where = (ORACLES[oracle].artefact or ".gamebuilder/gaps/").strip("/")
    target_dir = ws / where
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(clock()))
    tail = abs(hash(str(payload.get("gap", "")))) % 10000
    path = target_dir / f"{oracle}-{stamp}-{tail:04d}.json"
    path.write_text(json.dumps(payload, indent=1, sort_keys=True, default=str), encoding="utf-8")
    return path


def _rel(ws: Path, path: Path) -> str:
    """Name the artefact the way `GapLedger` resolves it — or the ledger will call a real capture
    a lie and refuse a pass that happened.

    `GapLedger.settle` tries the path as given, then against its own root (the `.gamebuilder`
    directory), then inside the oracle's artefact directory. So a capture that lives under
    `.gamebuilder/` must be named *relative to that*, and one outside it relative to the project:
    `.gamebuilder/godot/logs/x.log` from the project root matches none of those three, and a
    green engine pass came back as a claim about a file that is not on disk."""
    p = Path(path)
    for base in (ws / ".gamebuilder", ws):
        try:
            return str(p.relative_to(base))
        except ValueError:
            continue
    return str(p)


def build_executors(workspace: Path | str, *, cfg: Any = None, godot: Any = None,
                    clock: Callable[[], float] = time.time) -> dict[str, Callable[[Gap], ExecResult]]:
    """The executor table for one project.

    `godot` is an injected `GodotCLI` (the caller owns the seat-taking lane and its config); when
    it is absent the engine oracle reports `unknown` rather than building one with defaults,
    because a scheduler that quietly invents its own engine configuration is how a box ends up
    booting the wrong binary.
    """
    ws = Path(workspace).expanduser().resolve()
    art = ws / ".gamebuilder"

    def offline_scan(gap: Gap) -> ExecResult:
        from ..tools.godot_project import scan_project

        proj = _project_root(ws)
        if proj is None:
            return ExecResult(unknown=True,
                              note=f"no project.godot under {ws}: the scanner has nothing to read, "
                                   f"which is not the same as the project being clean")
        scan = scan_project(proj)
        payload = {"gap": gap.id, "oracle": "offline-scan", "project": str(proj),
                   "ok": bool(scan.ok), "counts": dict(scan.counts),
                   "problems": [f"{p.file}:{p.line} {p.code}: {p.message}" for p in scan.problems][:40]}
        path = _write_artefact(ws, "offline-scan", payload, clock=clock)
        emits: list[tuple[str, str, str, str]] = []
        for p in scan.problems[:12]:
            if p.severity != "error":
                continue        # a warning is not a claim to settle; it would queue forever
            # One broken file is one child claim, aimed at the oracle that can actually prove the
            # fix — the scan may name it, only the engine may say it is gone.
            emits.append(("structural", f"{p.file}:{p.line} {p.code}", "engine-verify",
                          f"{p.message} (found by offline scan)"))
        return ExecResult(ok=bool(scan.ok),
                          subject_fp=project_fingerprint(ws),
                          note=(f"{len(scan.problems)} structural problem(s) in "
                                f"{scan.counts.get('scenes', 0)} scene(s), "
                                f"{scan.counts.get('scripts', 0)} script(s)"
                                if scan.problems else
                                f"scan clean: {scan.counts.get('scenes', 0)} scenes, "
                                f"{scan.counts.get('scripts', 0)} scripts, "
                                f"{len(scan.input_actions)} input action(s)"),
                          evidence=_rel(ws, path), emits=emits)

    def measure_gap(gap: Gap) -> ExecResult:
        from .objective import measure                       # noqa: E402 - the index is the fact
        from .roadmap import Roadmap                         # noqa: E402 - same reader as `index()`

        # The same readers `index()` uses, and for the same reason (AGENTS.md, scheduler lane 8): the
        # broker re-checks a settled gap against the index, so an index built with `scan=None` says
        # "still broken" and the run settles the same gap again, billing itself for each re-settle.
        # `from ..cli import _objective_records` lived here until the cockpit was deleted: the import
        # raised ImportError into the caller's bare except, so the `measure` oracle had never once run.
        idx = measure(art, records=_evidence_records(ws), scan=_offline_scan(ws),
                      features=_feature_dicts(Roadmap(art)),
                      ledger_path=str(art / "evidence.jsonl"))
        payload = {"gap": gap.id, "oracle": "measure", "facts": {m: f.value for m, f in idx.facts.items()
                                                                 if f.known},
                   "unknown": list(idx.unknown)}
        path = _write_artefact(ws, "measure", payload, clock=clock)
        if not any(f.known for f in idx.facts.values()):
            return ExecResult(unknown=True, evidence=_rel(ws, path),
                              note="no artefact on disk describes this project yet — the index "
                                   "measured nothing")
        return ExecResult(ok=True, evidence=_rel(ws, path),
                          subject_fp=project_fingerprint(ws), note=idx.summary())

    def asset_audit(gap: Gap) -> ExecResult:
        from .assets import audit_assets

        proj = _project_root(ws) or ws
        audit = audit_assets(proj)
        problems = list(getattr(audit, "problems", []) or [])
        payload = {"gap": gap.id, "oracle": "asset-audit",
                   "totals": getattr(audit, "totals", {}) or {},
                   "problems": [str(p) for p in problems][:40],
                   "assets": len(getattr(audit, "assets", []) or [])}
        path = _write_artefact(ws, "asset-audit", payload, clock=clock)
        return ExecResult(ok=not problems, evidence=_rel(ws, path),
                          subject_fp=project_fingerprint(ws),
                          note=(f"{len(problems)} budget/hygiene breach(es)" if problems else
                                f"{len(getattr(audit, 'assets', []) or [])} asset(s) inside budget"),
                          emits=[("asset-budget", str(p)[:120], "asset-audit", str(p))
                                 for p in problems[:6]])

    def engine_verify(gap: Gap) -> ExecResult:
        if godot is None:
            return ExecResult(unknown=True,
                              note="no engine lane was handed to the broker: the engine oracle does "
                                   "not configure godot for itself")
        res = godot.validate(force=True)
        # "There is no engine on this box" and "this project does not boot" are different sentences,
        # and the ledger must treat them differently: one blocks the gap with a reason, the other is
        # a red verdict that sends the ladder to the next instrument.
        if getattr(res, "kind", "") in ("no-binary", "not-found", "no-project", "unknown",
                                        "lane-unwired"):
            return ExecResult(unknown=True,
                              note=(getattr(res, "error", "") or getattr(res, "kind", "")
                                    or "the engine lane refused to answer"))
        log_path = _find_log(res, art)
        payload = {"gap": gap.id, "oracle": "engine-verify", "ok": bool(res.ok),
                   "content": (res.content or res.error or "")[:4000]}
        path = _write_artefact(ws, "engine-verify", payload, clock=clock)
        evidence = _rel(ws, path)
        if log_path:
            # Prefer the engine's own log — the bytes the verdict was read from, which is what a
            # later audit re-hashes. The JSON summary is filed alongside either way.
            evidence = _rel(ws, log_path)
            payload["report"] = _rel(ws, path)
            path.write_text(json.dumps(payload, indent=1, sort_keys=True, default=str),
                            encoding="utf-8")
        return ExecResult(ok=bool(res.ok), evidence=evidence,
                          # The engine's answer is about these bytes: take the fingerprint after the
                          # pass (a validate may import), and only from the one function the
                          # recalibration compares against, or every claim is permanently stale.
                          subject_fp=project_fingerprint(ws),
                          note=(res.error or res.content or "")[:300].replace("\n", " · ")
                               or "the engine pass reported nothing")

    return {"offline-scan": offline_scan, "measure": measure_gap,
            "asset-audit": asset_audit, "engine-verify": engine_verify}


def _project_root(ws: Path) -> Path | None:
    """The project the oracles read: the workspace if it is one, else the single project inside it.

    Not found is `None` — and every caller must turn that into `unknown`, never into a clean bill.
    """
    if (ws / "project.godot").is_file():
        return ws
    from ..detect import find_godot_projects

    found = find_godot_projects(ws)
    return found[0] if len(found) == 1 else None


def project_fingerprint(ws: Path) -> str:
    """What a settled claim is **about**, in one place, so the claim and the recalibration agree.

    The closed-loop literature's antidote to a loop reasoning forever on stale measurements is
    recalibration against the bytes (`core/gaps.py: GapLedger.recalibrate`), and that only means
    anything if the fingerprint written at settlement and the fingerprint compared at pick-time are
    computed by the same function against the same directory. Two spellings would mean every claim is
    either permanently stale or permanently fresh — the second is the dangerous one.

    No project is `""`, which reads as *unknown*: a claim with no recorded subject is never drifted,
    because "nobody looked" is not evidence that the thing moved.
    """
    try:
        proj = _project_root(Path(ws).expanduser().resolve())
        if proj is None:
            return ""
        from ..tools.godot_project import project_fingerprint as _bytes
        from .gaps import fingerprint as _fp
        return _fp("game", _bytes(proj))
    except Exception as exc:                                        # noqa: BLE001 - unknown, never zero
        log.debug("project fingerprint unavailable: %s", type(exc).__name__)
        return ""


def _find_log(res: Any, art: Path) -> Path | None:
    """The engine's own log for the pass, if the lane recorded one.

    The artefact rule wants the bytes the verdict was read from, not a summary of them: a godot
    pass that exits with FAILED still leaves a log, and the log is what makes the verdict
    re-checkable (AGENTS.md rule 5)."""
    data = getattr(res, "data", {}) or {}
    for key in ("log", "log_path", "validate_log"):
        v = data.get(key)
        if v and Path(v).is_file():
            return Path(v)
    newest: Path | None = None
    logs = art / "logs"
    if logs.is_dir():
        files = [p for p in logs.glob("*.log") if p.is_file() and p.stat().st_size]
        if files:
            newest = max(files, key=lambda p: p.stat().st_mtime)
    return newest


# --------------------------------------------------------------------------- #
# the door the CLI used to own
# --------------------------------------------------------------------------- #
class AuditedEngineLane:
    """The engine oracle's one door: `godot_cli_validate` through the harness registry.

    This class could build a `GodotCLI` itself, and that is the failure: the guard, the capability
    probe, the jail, the memory admission and the single GPU seat live behind `registry.call`, so a
    scheduler that called the engine directly would print — and settle — a greener verdict than the
    agent is ever allowed.
    """

    def __init__(self, harness) -> None:
        self._h = harness

    @property
    def available(self) -> bool:
        """Is the lane *wired* — not "will it pass".

        Deliberately not `caps.have("godot")`: a capability guess that says "no binary" would put the
        engine oracle into `unknown` before it had asked anything. `registry.call` answers
        `no-binary`, and the executor turns that verdict into `unknown` with the lane's own words.
        """
        try:
            return self._h.registry.get("godot_cli_validate") is not None
        except Exception:                                    # noqa: BLE001 - unknown, not broken
            return False

    def validate(self, *, force: bool = True):
        return self._h.registry.call("godot_cli_validate",
                                     {"force": bool(force), "verbose": False})

    def close(self) -> None:
        try:
            self._h.shutdown()
        except Exception:                                    # noqa: BLE001 - closing must not out-shout
            log.debug("engine lane shutdown failed", exc_info=True)


def engine_lane(ws: Path | str):
    """The audited engine lane for a project, or None — which the engine oracle reads as `unknown`.

    "No Godot on this box" is a fact the ledger records, not a crash.
    """
    from ..harness import Harness

    try:
        lane = AuditedEngineLane(Harness.build(workspace=Path(ws), mcp_enabled=False,
                                               engine="godot"))
    except Exception:                                        # noqa: BLE001 - "no lane" is a real answer
        log.debug("engine lane unavailable for %s", ws, exc_info=True)
        return None
    if not lane.available:
        log.debug("engine lane registered nothing for %s", ws)
        lane.close()
        return None
    return lane


def _offline_scan(ws: Path):
    """The engine-free structural scan, or None when there is no project to scan."""
    from ..tools.godot_project import scan_project

    try:
        if (ws / "project.godot").is_file():
            return scan_project(ws)
    except Exception:                                        # noqa: BLE001 - unknown, not zero
        return None
    return None


def _evidence_records(ws: Path) -> list:
    from .evidence import LEDGER_FILE, EvidenceLedger

    try:
        return EvidenceLedger(ws / ".gamebuilder" / LEDGER_FILE).records()
    except Exception:                                        # noqa: BLE001 - absence is not a verdict
        return []


def _feature_dicts(rm) -> list:
    try:
        return list(rm.features)
    except Exception:                                        # noqa: BLE001
        return []


@dataclass
class WorkResult:
    """What an oracle run did. The lane returns facts; whoever prints them decides the words."""

    code: int = 0
    lines: list[str] = field(default_factory=list)
    refused_oracles: list[str] = field(default_factory=list)
    report: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.code == 0


def work(workspace: Path | str, *, oracles: Iterable[str] = (), steps: int = 0,
         minutes: float = 0.0, reporter: Callable[[str], None] | None = None) -> WorkResult:
    """Run the scheduler against the lanes this build really has.

    This is where a claim meets the instrument that closes it. It used to be `gamebuilder gaps work`
    — the only door the scheduler had — and it moved here when the CLI became one command, because a
    scheduler nobody can start is decoration. Two rules it does not re-implement: only a gap's
    declared prover may settle it, and an oracle with no executor here is a refusal that names it
    (`core/gaps.py`, asserted in `tests/test_broker_executors.py`).
    """
    from .broker import Broker
    from .budget import Ration
    from .gaps import GapLedger
    from .metrics import RunMetrics
    from .objective import ObjectiveBook, Spine, measure
    from .roadmap import Roadmap
    from ..host.dgx import SparkPlan, calibration, probe
    from ..safety.gpu import GATE, completions_inflight

    ws = Path(workspace).expanduser().resolve()
    art = ws / ".gamebuilder"
    out = WorkResult()
    wanted = {str(o).strip() for o in (oracles or ()) if str(o).strip()}
    unwired = sorted(wanted - set(WIRED))
    if unwired:
        out.code = 2
        out.refused_oracles = unwired
        out.lines = [f"refused: not wired on this build: {', '.join(unwired)}",
                     f"  wired: {', '.join(WIRED)} — an unwired oracle is a refusal that names it, "
                     f"not a capability claim"]
        # The machine plane carries the refusal too. `{}` on a refusal is the "failure with no text"
        # bug this project has already been bitten by: the supervisor sees an empty success-shaped
        # object and the loop cannot act on a sentence that only ever existed in colour.
        out.report = {"refused": unwired, "reason": "not wired on this build",
                      "wired": list(WIRED), "settled": 0, "steps": 0}
        return out

    led = GapLedger(art)
    led.load()
    book = ObjectiveBook(art)
    book.load()
    host_probe = probe(inflight=completions_inflight, seat=GATE.holder)
    plan = SparkPlan(host_probe, calibration=calibration(art))
    lane = engine_lane(ws) if not wanted or "engine-verify" in wanted else None
    executors = {k: v for k, v in build_executors(ws, godot=lane).items()
                 if not wanted or k in wanted}
    if not executors:
        out.code = 2
        out.refused_oracles = sorted(wanted)
        out.lines = [f"refused: nothing to run: none of {sorted(wanted)} has an executor here"]
        out.report = {"refused": sorted(wanted), "reason": "no executor for these oracles",
                      "wired": list(WIRED), "settled": 0, "steps": 0}
        if lane is not None:
            lane.close()
        return out

    def index():
        """The same measurement the screens read, from the same readers.

        `scan=None` used to reopen the structural claim every loop: the broker re-checks a settled
        gap against the index, and an index that never looked at the tree says "still broken" — so the
        run settled the same gap over and over and billed itself for each re-settle.
        """
        return measure(art, records=_evidence_records(ws), scan=_offline_scan(ws),
                       features=_feature_dicts(Roadmap(art)),
                       ledger_path=str(art / "evidence.jsonl"))

    def refill(idx) -> int:
        """Work comes from every spine rung no artefact has earned yet. `None` opens a gap just as
        `False` does: "nobody looked" is a claim to settle, not a rung to skip."""
        opened = 0
        try:
            for stage in Spine(idx).stages:
                if stage.holds(idx) is True:
                    continue
                before = len(led.gaps)
                led.open("spine", stage.key, oracle=stage.oracle, detail=stage.title,
                         origin="spine")
                opened += max(0, len(led.gaps) - before)
        except Exception:                                    # noqa: BLE001 - refill is a convenience
            log.debug("spine refill failed", exc_info=True)
        return opened

    say = reporter or (lambda s: None)

    # ---- the two hooks the broker is not allowed to compute for itself -----------------------
    # The counterexample ledger is the only thing that knows which instrument contradicted itself;
    # the broker must not import that judgement, and a quarantined oracle must not bench the gap it
    # was supposed to prove (AGENTS.md: an unwired oracle is a receipt, not a `blocked`). Offline read
    # of a JSONL file — no engine, no seat, no tokens.
    def _quarantined() -> dict[str, str]:
        try:
            from .counterexamples import CounterexampleStore
            return CounterexampleStore(art).quarantined()
        except Exception as exc:                             # noqa: BLE001 - a blind judge is no judge
            log.debug("quarantine unavailable: %s", type(exc).__name__)
            return {}

    # The fingerprint the objective index is keyed on: the offline scan, already the index this run
    # passes to the broker. A claim settled against other bytes goes back in the queue rather than
    # being remembered — that is the recalibration the closed-loop literature asks for, and the one
    # thing standing between a long run and its own stale answers.
    def _game_fingerprint() -> str:
        # The same function the oracles bill their settlements to — two spellings would make every
        # claim permanently stale or, worse, permanently fresh.
        return project_fingerprint(ws)

    broker = Broker(ledger=led, book=book, plan=plan, executors=executors, index=index,
                    budget=Ration(), metrics=RunMetrics(art / "run_metrics.jsonl"), reporter=say,
                    max_steps=int(steps or 4), max_minutes=float(minutes or 0.0),
                    max_waits=2, max_total_waits=6,
                    quarantine=_quarantined, game_fp=_game_fingerprint)
    try:
        rep = broker.run(refill=refill)
    finally:
        if lane is not None:
            lane.close()
    out.report = {"steps": rep.steps, "loops": rep.loops, "settled": rep.settled,
                  "emitted": rep.emitted, "refused": rep.refused, "waited": rep.waited,
                  "parked": rep.parked, "stopped": rep.stopped, "tokens": rep.tokens,
                  "spine_score": rep.spine_score, "spine_open": rep.spine_open}
    out.lines = [f"{rep.loops} loops · {rep.settled} settled · {rep.emitted} opened · "
                 f"{rep.waited} wait(s) · {rep.tokens:,} tokens",
                 f"stopped: {rep.stopped or 'step budget spent'}",
                 f"spine: {rep.spine_score:.0%}"
                 + (f" · {rep.spine_open} still open" if rep.spine_open else " · complete")]
    return out
