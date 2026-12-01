"""The engine lanes' artefact directories are bounded, and nothing may delete a receipt.

Every ledger in this repo is bounded — `lessons` prunes stale singletons, `counterexamples` caps its
records, the activity journal drops torn lines, `runs` prunes archived sessions — because an unbounded
store on a day-long unattended run is a slow way to fill the box. The engine *captures* were the
exception: `.gamebuilder/perturb/` and `.gamebuilder/spec/` are keyed by scene **and seed** (and, for
the causal lane, by question set), so a run that re-asks a question under twelve seeds writes twelve
186 KiB files per question, per feature, forever. Measured on this box: one question set, six seeds →
seven files and 501 KiB, every byte of which `harvest`, `repeatability` and `observations` re-read on
every following feature.

Pruning here is a *spending* decision with one hard constraint: **a file some record still believes in
may never be deleted.** The evidence gate, the causal ledger, the counterexample ledger and the model
card all re-read the bytes behind a claim (AGENTS.md rule 5), and a refusal caused by the loop's own
housekeeping is the worst possible outcome of an optimisation — it is indistinguishable from the box
having lost the evidence. So:

* `protected()` collects every path mentioned in any `.gamebuilder/*.jsonl` ledger or in `model.json`
  and protects it, scanning *any* path-shaped string rather than knowing each ledger's schema. That is
  deliberately over-broad: keeping a file that could have gone costs a kilobyte, deleting one that was
  believed costs a feature;
* files are dropped oldest-first, `keep` per directory, and the drop is **said** — the receipt names the
  count and the directory, because a silent deletion is a lie by omission (rule 20);
* the pruner never touches a file it did not write in the directory it is given, never follows a
  symlink, and refuses a directory outside the workspace.

It is instrumentation as well as housekeeping: `audit()` reports what each lane directory holds and
how big it is, so `gamebuilder status`-style reporting and tests can ask the question instead of
guessing.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

#: How many captures a lane directory keeps by default. Chosen against the measurement above: the
#: lanes read the *newest* capture per scene, and a day of re-asks under different seeds is dozens of
#: files — this keeps enough history to compare a claim's answers while capping the pile.
KEEP_DEFAULT = 24

#: Refuse to prune a directory holding more files than this: it is either not a lane directory or
#: something has gone wrong, and deleting in bulk is not a housekeeping mistake one gets to make.
SANITY_CEILING = 5000

#: A path mention in a ledger, in whichever shape the lane wrote it.
_PATH = re.compile(r"(?<![\w/])((?:\.gamebuilder|/?[A-Za-z0-9._-]+/[^\s\"'\\]*?)?[^\s\"'*/]+\.json)")
_REL = re.compile(r"\.gamebuilder/[^\s\"'\\]+\.json")


@dataclass
class Pruned:
    """What a prune call did — a receipt, not a boolean."""

    directory: str = ""
    kept: int = 0
    deleted: list[str] = field(default_factory=list)
    protected: list[str] = field(default_factory=list)      # over the cap but believed: kept anyway
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"directory": self.directory, "kept": self.kept, "deleted": len(self.deleted),
                "protected": len(self.protected), "notes": list(self.notes)}

    def __str__(self) -> str:  # the sentence a feed or a log line prints
        if not self.deleted and not self.protected:
            return f"{self.directory}: {self.kept} capture(s), nothing pruned"
        bits = [f"{self.directory}: kept {self.kept}"]
        if self.deleted:
            bits.append(f"dropped {len(self.deleted)} older capture(s)")
        if self.protected:
            bits.append(f"{len(self.protected)} kept regardless (a ledger still reads them)")
        return "; ".join(bits)


def protected(workspace: Path | str, *, budget_bytes: int = 2_000_000) -> set[str]:
    """Basenames and workspace-relative paths that some record still points at.

    Reads every ledger under `.gamebuilder/` and lifts *every* `.json` mention out of it, rather than
    trusting a list of fields. A ledger that later stores a path under a new key is protected by this
    without anyone editing two places — the failure mode this prevents is a pruner whose idea of
    "referenced" drifted from the ledgers' and ate a receipt.
    """
    root = Path(workspace).expanduser()
    base = root / ".gamebuilder"
    out: set[str] = set()
    if not base.is_dir():
        return out
    read = 0
    candidates = sorted(base.glob("*.jsonl")) + sorted(base.glob("*.json"))
    for f in candidates:
        try:
            if f.stat().st_size > budget_bytes:               # a torn/oversized ledger is not a licence
                continue
            blob = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        read += len(blob)
        for m in _REL.finditer(blob):
            out.add(m.group(0))                               # ".gamebuilder/spec/main-s1.json"
            out.add(m.group(0).split("/")[-1])                # and its basename
        for m in _PATH.finditer(blob):
            name = m.group(1).split("/")[-1]
            if name.endswith(".json"):
                out.add(name)
        if read > 20_000_000:
            break                                             # bounded: the scan is cheap by contract
    return out


def prune(root: Path | str, subdir: str, *, keep: int = KEEP_DEFAULT,
          ledger_root: Path | str | None = None,
          protected_paths: Iterable[str] | None = None,
          patterns: tuple[str, ...] = ("*.json",),
          keep_names: Iterable[str] = (),
          sanity_ceiling: int = SANITY_CEILING) -> Pruned:
    """Trim `<root>/.gamebuilder/<subdir>` to the newest `keep` files, never touching a believed one.

    Two roots, because the two live in different places: captures sit under the **project**, while the
    ledgers that cite them sit at the **workspace** (AGENTS.md rule 7 — one project, one answer). Passing
    `ledger_root` is how the caller says "the receipts are over there"; the protection scan and the
    refuse-to-prune-anywhere-else check are both done against the right one.

    `keep < 0` disables pruning (an operator who wants every capture keeps every capture, and says so in
    config). Nothing here raises: a lane that cannot tidy up still gets to run, and the reason is
    reported.
    """
    root = Path(root).expanduser()
    scan = Path(ledger_root).expanduser() if ledger_root is not None else root
    d = root / ".gamebuilder" / subdir
    receipt = Pruned(directory=f".gamebuilder/{subdir}")
    if keep < 0:
        receipt.notes.append(f"pruning disabled for .gamebuilder/{subdir} (keep < 0)")
        return receipt
    if not d.is_dir():
        receipt.notes.append(f"nothing to prune in .gamebuilder/{subdir} (no captures yet)")
        return receipt
    try:
        if d.resolve().parent != (root / ".gamebuilder").resolve():
            receipt.notes.append(f"refused to prune {subdir}: not a lane directory under {root}")
            return receipt
    except OSError as exc:                                    # an unreadable path is a reason to touch nothing
        receipt.notes.append(f"refused to prune {subdir}: {exc}")
        return receipt
    files: list[Path] = []
    for pat in patterns:
        files.extend(p for p in d.glob(pat) if p.is_file() and not p.is_symlink())
    files = sorted({p for p in files}, key=lambda p: _mtime(p), reverse=True)
    files = [p for p in files if p.resolve().parent == d.resolve()]   # no symlink out of the lane dir
    if len(files) > sanity_ceiling:
        receipt.kept = len(files)
        receipt.notes.append(f"{len(files)} files in {subdir} is past the sanity ceiling "
                             f"({sanity_ceiling}) — refusing to delete in bulk; prune by hand")
        return receipt
    refs = set(protected_paths) if protected_paths is not None else protected(scan)
    # Files the lane *owns* rather than wrote — `claims.json` is the causal lane's input, and eating it
    # would quietly un-ask every question the design promised. The caller names them; the pruner never
    # decides for itself what counts as material.
    own = {str(n) for n in keep_names}
    kept = 0
    for p in files:
        rel = _relative(p, root)
        if p.name in own:
            continue
        if p.name in refs or rel in refs:
            kept += 1
            if kept > keep:
                receipt.protected.append(rel)
            continue
        if kept >= keep:
            try:
                p.unlink()
                receipt.deleted.append(rel)
            except OSError as exc:                            # a wedged file is not a reason to stop a run
                receipt.notes.append(f"could not delete {rel}: {exc}")
        else:
            kept += 1
    receipt.kept = kept
    if receipt.deleted and not receipt.notes:
        receipt.notes.append(
            f"dropped {len(receipt.deleted)} older capture(s) from {subdir} beyond the newest {keep}; "
            "raise godot.capture_keep if a lane needs the history — anything a ledger still reads was kept")
    return receipt


def audit(workspace: Path | str, subdirs: Iterable[str]) -> list[dict[str, Any]]:
    """What each lane directory holds — measured, never estimated."""
    root = Path(workspace).expanduser()
    out: list[dict[str, Any]] = []
    for sub in subdirs:
        d = root / ".gamebuilder" / sub
        files = [p for p in (d.glob("*.json") if d.is_dir() else []) if p.is_file()]
        out.append({"dir": sub, "files": len(files),
                    "bytes": sum(p.stat().st_size for p in files) if files else 0,
                    "missing": not d.is_dir()})
    return out


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _relative(p: Path, root: Path) -> str:
    try:
        return str(p.relative_to(root))
    except ValueError:
        return str(p)


def mentions(blob: Any) -> set[str]:
    """Every `.json` path mention inside a decoded JSON document (used by tests and by callers)."""
    return set(_REL.findall(json.dumps(blob, default=str)))
