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
from pathlib import Path
from typing import Any, Callable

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
        from ..cli import _objective_records                 # noqa: E402  same reader as the screen

        records = _objective_records(ws)
        idx = measure(art, records=records, scan=None, features=[], ledger_path=str(art / "evidence.jsonl"))
        payload = {"gap": gap.id, "oracle": "measure", "facts": {m: f.value for m, f in idx.facts.items()
                                                                 if f.known},
                   "unknown": list(idx.unknown)}
        path = _write_artefact(ws, "measure", payload, clock=clock)
        if not any(f.known for f in idx.facts.values()):
            return ExecResult(unknown=True, evidence=_rel(ws, path),
                              note="no artefact on disk describes this project yet — the index "
                                   "measured nothing")
        return ExecResult(ok=True, evidence=_rel(ws, path), note=idx.summary())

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
