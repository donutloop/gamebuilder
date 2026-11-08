"""Evidence ledger: the artefacts behind a claim, hashed, so the loop can disbelieve the model.

Everything in this file exists to answer one question at commit time — *who saw this, and can it
still be produced?* — because the alternative is trusting a string the model typed. The verify
lanes already write a log file per engine pass and record its exit code; what was missing was a
durable bond between a claim and those files, and the willingness to check the bond later:

* an artefact that **never existed** is a refusal, not an empty hash;
* an artefact whose bytes changed **after** it was captured is drift — the log was edited, deleted,
  or the pass was re-run and nobody looked;
* a claim with **no artefact at all** is the loudest case of all: "tests pass" with nothing on disk
  is exactly the hallucination this gate was written to catch;
* a non-zero exit code is never green, however green the transcribed verdict text reads.

Records are append-only JSONL (`.gamebuilder/evidence.jsonl`) with a monotone `ev-000123` id, and a
corrupt trailing line is skipped rather than wiping history — the ledger is the audit trail, and an
audit trail that self-destructs on a partial write is a rumour.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("gamebuilder.evidence")

LEDGER_FILE = "evidence.jsonl"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                h.update(block)
    except OSError:
        return ""
    return h.hexdigest()


@dataclass
class Artefact:
    """One file the claim rests on: the engine's log, the frame, the review of that frame."""

    kind: str
    path: str
    sha256: str = ""
    bytes: int = 0
    missing: bool = False

    @staticmethod
    def capture(kind: str, path: str | Path) -> "Artefact":
        p = Path(str(path))
        if not p.is_file():
            return Artefact(kind=kind, path=str(p), missing=True)
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        return Artefact(kind=kind, path=str(p), sha256=_sha256(p), bytes=size)

    def recheck(self) -> str:
        """'' if the file still says what it said; otherwise what changed."""
        p = Path(self.path)
        if not p.is_file():
            return f"{self.kind} {self.path} is gone (captured {self.bytes} B)" if not self.missing \
                else f"{self.kind} {self.path} never existed"
        if self.missing:
            return f"{self.kind} {self.path} did not exist when the claim was made"
        now = _sha256(p)
        if now != self.sha256:
            return f"{self.kind} {self.path} changed after capture (hash drifted)"
        return ""

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "path": self.path, "sha256": self.sha256,
                "bytes": self.bytes, "missing": self.missing}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Artefact":
        return Artefact(kind=str(d.get("kind") or "file"), path=str(d.get("path") or ""),
                        sha256=str(d.get("sha256") or ""), bytes=int(d.get("bytes") or 0),
                        missing=bool(d.get("missing")))


@dataclass
class Record:
    """One machine-captured verification, plus everything it was derived from."""

    id: str = ""
    ts: float = 0.0
    tool: str = ""
    feature: str = ""
    role: str = ""
    sha: str = ""
    exit_code: int | None = None
    wall_s: float = 0.0
    verdict: str = ""
    tests_passed: int = 0
    tests_failed: int = 0
    metrics: dict[str, float] = field(default_factory=dict)
    artefacts: list[Artefact] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    # -------------------------------------------------------------- honesty
    def reasons(self) -> list[str]:
        """Why this record may not be believed. Empty list ⇒ it may."""
        out: list[str] = []
        if not self.artefacts:
            out.append("no artefact was captured: the claim has no source on disk")
        for a in self.artefacts:
            if a.missing:
                out.append(f"{a.kind} {a.path} never existed")
            elif not a.sha256:
                out.append(f"{a.kind} {a.path} could not be read to be hashed")
        if self.exit_code not in (0, None):
            out.append(f"{self.tool or 'the verify pass'} exited {self.exit_code}")
        if self.tests_failed:
            out.append(f"{self.tests_failed} failing test(s) captured")
        return out

    @property
    def green(self) -> bool:
        return not self.reasons()

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "ts": self.ts, "tool": self.tool, "feature": self.feature,
                "role": self.role, "sha": self.sha, "exit_code": self.exit_code,
                "wall_s": self.wall_s, "verdict": self.verdict[:2000],
                "tests_passed": self.tests_passed, "tests_failed": self.tests_failed,
                "metrics": self.metrics, "artefacts": [a.to_dict() for a in self.artefacts],
                "notes": self.notes[:8]}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Record":
        ec = d.get("exit_code")
        return Record(id=str(d.get("id") or ""), ts=float(d.get("ts") or 0.0),
                      tool=str(d.get("tool") or ""), feature=str(d.get("feature") or ""),
                      role=str(d.get("role") or ""), sha=str(d.get("sha") or ""),
                      exit_code=None if ec is None else int(ec),
                      wall_s=float(d.get("wall_s") or 0.0), verdict=str(d.get("verdict") or ""),
                      tests_passed=int(d.get("tests_passed") or 0),
                      tests_failed=int(d.get("tests_failed") or 0),
                      metrics=dict(d.get("metrics") or {}),
                      artefacts=[Artefact.from_dict(a) for a in (d.get("artefacts") or [])
                                 if isinstance(a, dict)],
                      notes=[str(n) for n in (d.get("notes") or [])][:8])


class EvidenceLedger:
    """Append-only JSONL of captured verifications. Reading it re-checks the bytes."""

    def __init__(self, path: Path | str):
        self.path = Path(path)

    # ---------------------------------------------------------------- write
    def append(self, record: Record) -> Record:
        if not record.ts:
            record.ts = time.time()
        if not record.id:
            record.id = f"ev-{self._next_seq():06d}"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # A previous run can die between writing a record and its newline. Rejoin the file rather
        # than gluing the next record onto the torn one, or both become unreadable.
        needs_lead = self.path.is_file() and self.path.stat().st_size > 0 \
            and not self.path.read_bytes()[-1:] == b"\n"
        with open(self.path, "a", encoding="utf-8") as fh:
            if needs_lead:
                fh.write("\n")
            fh.write(json.dumps(record.to_dict(), ensure_ascii=False) + "\n")
        return record

    def _next_seq(self) -> int:
        try:
            lines = [ln for ln in self.path.read_text(encoding="utf-8",
                                                      errors="replace").splitlines() if ln.strip()]
        except OSError:
            lines = []
        return len(lines) + 1

    # ----------------------------------------------------------------- read
    def records(self, limit: int = 0) -> list[Record]:
        """Newest-last, one entry per id — the last line for an id wins.

        Two things the format has to survive: a torn write (a line that will not parse is skipped,
        never a wiped history) and a re-bound record (a claim gets its commit sha after the fact,
        which is written as another line rather than editing the first — an audit trail that can be
        rewritten in place is not an audit trail).
        """
        if not self.path.is_file():
            return []
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        order: list[str] = []
        latest: dict[str, Record] = {}
        anon = 0
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except ValueError:
                log.warning("evidence ledger: skipping unreadable record")
                continue
            if not isinstance(data, dict):
                continue
            rec = Record.from_dict(data)
            key = rec.id or f"(anon-{anon})"
            anon += 1
            if key not in latest:
                order.append(key)
            latest[key] = rec
        out = [latest[k] for k in order]
        return out[-limit:] if limit else out

    def latest(self) -> Record | None:
        recs = self.records(limit=1)
        return recs[-1] if recs else None

    def by_sha(self, sha: str) -> Record | None:
        if not sha:
            return None
        for r in reversed(self.records()):
            if r.sha and (r.sha == sha or r.sha.startswith(sha) or sha.startswith(r.sha)):
                return r
        return None

    def by_id(self, rec_id: str) -> Record | None:
        for r in reversed(self.records()):
            if r.id == rec_id:
                return r
        return None

    def bind(self, record: Record, sha: str) -> Record:
        """Attach the commit a claim became, as an appended line. Never rewrites history."""
        record.sha = (sha or "").strip()
        return self.append(record)

    # --------------------------------------------------------------- audit
    @staticmethod
    def check(record: Record) -> list[str]:
        """Re-hash every artefact and name every drift. Silent means still provable."""
        problems = list(record.reasons())
        for a in record.artefacts:
            problem = a.recheck()
            if problem and problem not in problems:
                problems.append(problem)
        return problems

    def audit(self, limit: int = 10) -> list[tuple[Record, list[str]]]:
        return [(r, self.check(r)) for r in self.records(limit=limit)]

    # --------------------------------------------------------------- render
    def render(self, record: Record, problems: list[str] | None = None) -> str:
        problems = record.reasons() if problems is None else problems
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.ts or 0))
        head = (f"{record.id or '(unrecorded)'}  {stamp}  {record.tool or '?'}  "
                f"exit={record.exit_code if record.exit_code is not None else '?'}")
        who = " ".join(x for x in (f"[{record.role}]" if record.role else "",
                                   record.feature, f"@{record.sha[:9]}" if record.sha else "") if x)
        lines = [(head + ("  " + who if who else "")).rstrip()]
        tally = (f"  tests: {record.tests_passed} passed, {record.tests_failed} failed"
                 if (record.tests_passed or record.tests_failed) else "")
        if tally:
            lines.append(tally)
        for a in record.artefacts:
            mark = "·" if a.sha256 and not a.missing else "✗"
            lines.append(f"  {mark} {a.kind:<13}{a.path}"
                         f"{'' if a.missing else f'  {a.bytes // 1024} KiB sha256:{a.sha256[:12]}'}")
        if problems:
            lines += [f"  ✗ {p}" for p in problems]
            lines.append("  → NOT PROVABLE: the artefacts above do not support this claim")
        else:
            lines.append("  ✓ every artefact is present and unchanged since capture")
        return "\n".join(lines)
