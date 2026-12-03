"""Which run owns this directory — so `autodiscovery` continues instead of restarting.

`gamebuilder autodiscovery "<idea>"` is one door with two very different acts behind it: *start a
game* and *keep the game that is already being built in this directory*. The old CLI could only
express the first, and its "continue" path was an inference from the roadmap seed. This module makes
the difference explicit and checkable: one small record, `<project>/.gamebuilder/run.json`, saying
what is being built, by which process, and whether that process is still here.

Three rules, each of which is a lie this kind of file is prone to telling:

* **A beat is a claim, a `/proc` entry is a fact.** `state()` returns `running` only when the record
  says `running` *and* the pid is alive in `/proc`, *and* the beat is not older than `STALE_S`. A run
  that was killed must read as *went quiet*, never as *still working* — the same reasoning the live
  panel applies to its beats (AGENTS.md rule 16), applied here to the door that decides whether to
  start a second run. A stale `running` record that let a second process start would break the
  product invariant `max_concurrent_sessions == 1` from the outside.
* **Nothing is deleted to make room for a new session.** `--new` archives the previous record to
  `.gamebuilder/runs/<id>.json` (bounded, oldest pruned) and the evidence, checkpoints and receipts
  it points at stay put: `.gamebuilder/**` is neither snapshot material nor deletion material.
* **Absence is not "finished".** `absent` (nobody ever ran here) and `finished` (a run closed its own
  record) are different answers, and a status line must be able to tell them apart. A missing file is
  never coerced into a zero.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

__all__ = ["RunStore", "RunRecord", "RUN_FILE", "RUNS_DIR", "STALE_S", "STATES"]

RUN_FILE = "run.json"
RUNS_DIR = "runs"

#: How long a record may claim "running" after its last heartbeat while the pid check is unavailable.
#: Generous on purpose: an engine pass under a loaded box can sit inside one call for minutes, and a
#: runner that calls a live build "stale" invites the operator to start a competing one.
STALE_S = 300.0

#: `absent` = nobody has ever run here. `stale` = claimed running, process is gone or silent.
STATES = ("absent", "running", "stale", "finished", "failed", "stopped")


def _pid_alive(pid: Any) -> bool | None:
    """True/False from `/proc`, or None when the platform cannot answer (then we trust the beat)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return False
    try:
        return Path(f"/proc/{pid}").is_dir()
    except OSError:
        return None


@dataclass
class RunRecord:
    """What the directory knows about the run that owns it."""

    id: str = ""
    description: str = ""
    status: str = ""                     # one of STATES, as the *last* run left it
    pid: int = 0
    started: float = 0.0
    updated: float = 0.0
    stop_reason: str = ""
    done: int = 0
    failed: int = 0
    features: int = 0
    #: Features the run actually took a swing at, verdict or no verdict. `done`/`failed` count
    #: outcomes that reached one, so a run that attempted two features and proved nothing about
    #: either used to close saying `done 0 failed 0` — three zeros where one is a measurement and two
    #: are an absence (the confident-zero bug this repository has refused three times).
    attempted: int = 0
    model: str = ""
    log_path: str = ""
    plan_fingerprint: str = ""
    resume_of: str = ""                  # the session this one continued, when it is a continuation
    history: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "RunRecord":
        keep = {k: v for k, v in (d or {}).items() if k in RunRecord.__dataclass_fields__}
        keep["history"] = dict(keep.get("history") or {})
        return RunRecord(**keep)

    def age_s(self, now: Callable[[], float] = time.time) -> float:
        return max(0.0, now() - float(self.updated or self.started or 0.0))


class RunStore:
    """Read/write of the one record that decides what `autodiscovery` should do next."""

    def __init__(self, workspace: Path | str, *, clock: Callable[[], float] = time.time,
                 stale_s: float = STALE_S) -> None:
        self.workspace = Path(workspace).expanduser().resolve()
        self.clock = clock
        self.stale_s = float(stale_s)
        self.dir = self.workspace / ".gamebuilder"
        self.path = self.dir / RUN_FILE
        self.archive_dir = self.dir / RUNS_DIR

    # -------------------------------------------------------------------- read
    def load(self) -> RunRecord | None:
        """The record, or None when there is no file / it cannot be parsed. Never raises.

        A torn file is *kept* as `run.json.corrupt` before the caller starts a new session over it.
        Same rule as the lessons store: a memory that cannot be read is still evidence about what
        the last run claimed, and silently overwriting it removes the only record of that claim.
        """
        if not self.path.is_file():
            return None
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                return RunRecord.from_dict(json.load(fh))
        except (OSError, ValueError, TypeError):
            try:
                kept = self.path.with_suffix(".json.corrupt")
                if not kept.exists():
                    self.path.replace(kept)
            except OSError:
                pass
            return None

    def state(self) -> str:
        """`absent | running | stale | finished | failed | stopped` — checked, not believed.

        `running` requires a live pid when `/proc` can answer. When it cannot (non-Linux, a sandbox),
        the beat's age is the fallback and `stale_s` decides — an unbounded "trust the file" is how a
        dead run keeps a directory locked forever.
        """
        rec = self.load()
        if rec is None or not rec.status:
            return "absent"
        if rec.status != "running":
            return rec.status if rec.status in STATES else "finished"
        alive = _pid_alive(rec.pid)
        if alive is False:
            return "stale"
        if alive is None and rec.age_s(self.clock) > self.stale_s:
            return "stale"
        return "running"

    def summary(self) -> dict[str, Any]:
        """Everything a status line may print — with the reason when the answer is 'nobody is here'."""
        rec = self.load()
        state = self.state()
        if rec is None:
            return {"state": "absent", "reason": f"no {RUN_FILE} in {self.dir}", "record": None}
        return {"state": state, "reason": "", "pid": rec.pid, "age_s": round(rec.age_s(self.clock), 1),
                "record": rec.to_dict(),
                **({"warning": f"claims running, process {rec.pid} is gone"}
                   if state == "stale" else {})}

    # ------------------------------------------------------------------- write
    def _save(self, rec: RunRecord) -> RunRecord:
        rec.updated = self.clock()
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(rec.to_dict(), indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)                             # a reader never sees half a record
        except OSError:
            pass                                                   # instrumentation, not a gate
        return rec

    def begin(self, description: str, *, model: str = "", engine: str = "",
              log_path: str = "", resume_of: str = "") -> RunRecord:
        """Open a run. Callers must have already refused a live one — `state()` is the gate."""
        rec = RunRecord(id=_new_id(self.clock), description=str(description or "").strip(),
                        status="running", pid=os.getpid(), started=self.clock(), model=model,
                        log_path=log_path, resume_of=resume_of)
        return self._save(rec)

    def resume(self, *, reason: str = "") -> RunRecord | None:
        """Take ownership of a record that is not running, keeping its identity and its brief."""
        rec = self.load()
        if rec is None:
            return None
        rec.status, rec.pid = "running", os.getpid()
        rec.started = rec.started or self.clock()
        rec.stop_reason = ""
        rec.history["resumes"] = int(rec.history.get("resumes", 0)) + 1
        return self._save(rec)

    def heartbeat(self, **fields: Any) -> None:
        """Refresh the beat and (optionally) fold in counters. A dead record must not be revived."""
        rec = self.load()
        if rec is None:
            return
        for key, value in fields.items():
            if hasattr(rec, key) and key not in ("id", "started"):
                setattr(rec, key, value)
        self._save(rec)

    def close(self, status: str, *, reason: str = "", done: int | None = None,
              failed: int | None = None, attempted: int | None = None,
              pid_zero: bool = True) -> RunRecord | None:
        """End the run. Whatever happens afterwards, the record must describe the end, not the middle."""
        rec = self.load()
        if rec is None:
            return None
        rec.status = status if status in STATES else "finished"
        rec.stop_reason = str(reason or "")
        if done is not None:
            rec.done = int(done)
        if failed is not None:
            rec.failed = int(failed)
        if attempted is not None:
            rec.attempted = int(attempted)
        if pid_zero:
            rec.pid = 0
        return self._save(rec)

    def archive(self, *, keep: int = 12) -> str:
        """Copy the current record into `runs/<id>.json`. Never deletes the live one's evidence.

        Returns the archive path ("" when there was nothing to archive). `keep` bounds the folder:
        bookkeeping that grows without limit is a different way to fill a disk.
        """
        rec = self.load()
        if rec is None or not rec.id:
            return ""
        try:
            self.archive_dir.mkdir(parents=True, exist_ok=True)
            dest = self.archive_dir / f"{rec.id}.json"
            dest.write_text(json.dumps(rec.to_dict(), indent=2) + "\n", encoding="utf-8")
            self._prune(keep)
            return str(dest)
        except OSError:
            return ""

    def archived(self) -> list[dict[str, Any]]:
        """Past sessions, newest first — read-only, and empty is an honest answer."""
        if not self.archive_dir.is_dir():
            return []
        out = []
        for p in sorted(self.archive_dir.glob("*.json"), key=lambda p: p.stat().st_mtime,
                        reverse=True):
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return out

    def _prune(self, keep: int) -> None:
        try:
            files = sorted(self.archive_dir.glob("*.json"), key=lambda p: p.stat().st_mtime,
                           reverse=True)
            for old in files[max(0, int(keep)):]:
                old.unlink()
        except OSError:
            pass


def _new_id(now: Callable[[], float]) -> str:
    import uuid
    return time.strftime("%Y%m%d-", time.localtime(now())) + uuid.uuid4().hex[:6]
