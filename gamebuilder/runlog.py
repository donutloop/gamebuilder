"""The run's own log file — because a terminal you walked away from keeps no evidence.

`Feed` already narrates a run to the terminal and beats to the live journal, but until now the
terminal was the *only* record: walk away from a four-hour `autodiscovery`, or let it die at 03:00,
and there is nothing to read afterwards except a bounded live tail. A 2026 run is expected to leave
a machine-readable log behind, so every event the feed renders is also appended here, from the same
call site — one voice, three listeners (terminal, journal, file). Three, never three loggers:
two voices for one fact is the bug this project keeps paying for.

Two files per session, both under `<project>/.gamebuilder/logs/`:

* ``<session>.log``    human-readable, timestamped, `tail -f`-able, no escapes;
* ``<session>.jsonl``  the structured plane — one object per event, with the correlation fields a
  log aggregator expects (`ts`, `level`, `event`, `session`, `feature`, `role`, `tool`, `dur_s`).

Invariants, all asserted in tests/test_runlog.py:

* **A log may not fault the run.** Every write is best-effort; a full disk or a read-only project
  costs a debug line, never a feature. This is the same rule the live journal and the cost ledger
  follow, and for the same reason: instrumentation that can wedge a build is a new way to fail.
* **No escapes on disk, ever.** The volatile heartbeat is a *repaint*, not an event; journalling it
  would turn the file into "still here" ×10k and push the one line that explains a stalled feature
  off the screen (AGENTS.md rule 16, same rule restated here for the file plane).
* **The file is bounded and cheap.** `max_bytes` triggers a `.1` rotation rather than an unbounded
  append, and the newline state is asked once per process, not once per record.
* **Absence is not zero.** A run log that was never opened reports `missing` — it does not report an
  empty run.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .util import diag

__all__ = ["RunLog", "LEVELS", "REFUSAL_KINDS", "level_for", "normalise_level", "MAX_LINE_CHARS"]

#: Levels we accept, in the order a reader expects to filter on.
LEVELS = ("debug", "info", "notice", "warning", "error")

#: A single record's text is capped: one 400 KiB engine log dump must not bury the run's timeline.
MAX_LINE_CHARS = 2000

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def normalise_level(level: Any) -> str:
    """Coerce anything a caller hands us into one of `LEVELS`. Unknown is `info`, never dropped.

    Dropping an unrecognised level is how a run goes silent about the one thing it said oddly.
    """
    text = str(level or "").strip().lower()
    if text in LEVELS:
        return text
    alias = {"warn": "warning", "err": "error", "fatal": "error", "exception": "error",
             "trace": "debug", "verbose": "debug", "debug1": "debug", "note": "notice",
             "ok": "info", "success": "info"}
    return alias.get(text, "info")


#: A refusal is not an outage. The guard saying "no" and a test run going red are different facts.
#: This is *imported*, not restated: `core/circuit.py` owns the vocabulary of refusals, and the two
#: lists had already drifted — the live run's two `kind=guard-blocked` refusals (the jail refusing a
#: whole-filesystem `find`, the deny rule refusing `rm -rf ~`) were logged at **error**, because this
#: file listed `"guard"` while the authority says `"guard-blocked"`. A guard working correctly read as
#: a broken box to anyone filtering the log, and every newer refusal kind (`arch-missing`,
#: `adr-missing`, `read-first`, `instrument-read-only`, `test-budget`, `bad-arguments`) would have
#: joined it. Parity is asserted in tests/test_runlog.py, the same discipline `feed.REFUSAL_KINDS`
#: follows.
from .core.circuit import REFUSAL_KINDS as _CONTROL_REFUSALS

REFUSAL_KINDS = frozenset(_CONTROL_REFUSALS) | {
    # The guard/jail/seat/memory refusals the registry stamps before a tool ever runs.
    "guard", "guard-blocked", "jail", "memory", "seat-busy", "no-gl", "unknown-tool", "missing",
}

#: Kinds the feed journals as a *warning* rather than an error: a fact the loop states about itself
#: that is neither a failure nor routine (`feed.warning`, `feed.refused`). Without this the run log
#: recorded them at `info`, which is precisely what `level_for` exists to prevent.
_WARNING_KINDS = frozenset({"warning", "note", "notice"})


def level_for(event: str, *, ok: Any = None, kind: str = "") -> str:
    """The level policy, in one place, owned by the log rather than by one caller.

    It used to live in the feed, which meant anything that wrote the log directly — a lane, a tool, a
    future second command — got `info` for a red test run. A failure recorded at `info` is a failure
    that a filtering reader never sees. The mirror-image bug was the one the live run showed: a
    `feed.warning(...)` journalled as `note kind=warning` and stored at `info`, so the only record of
    "the architecture lane produced nothing" sat below the default filter.
    """
    k = str(kind or "")
    if ok is False:
        return "warning" if k in REFUSAL_KINDS else "error"
    if k in REFUSAL_KINDS or k in _WARNING_KINDS:
        # A refusal journalled without an `ok` flag (the feed's own `refused()`/`warning()` rows) is
        # still a refusal: a decision, never an outage, and never routine `info` either.
        return "warning"
    name = str(event or "")
    if name.endswith("_skipped"):
        return "notice"
    if name.endswith(("stopped", "halted")):
        return "warning"
    if name.endswith("steered"):
        return "notice"
    return "info"


@dataclass
class LogPaths:
    directory: Path
    stem: str

    @property
    def human(self) -> Path:
        return self.directory / f"{self.stem}.log"

    @property
    def machine(self) -> Path:
        return self.directory / f"{self.stem}.jsonl"


class RunLog:
    """Append-only run log for one `autodiscovery` session.

    `enabled=False` (or an unwritable directory) makes every method a no-op that still answers
    honestly — the object is never None, so callers do not have to remember to check.
    """

    def __init__(self, workspace: Path | str, session: str = "", *,
                 directory: Path | str | None = None,
                 clock: Callable[[], float] = time.time,
                 min_level: str = "info",
                 max_bytes: int = 4 * 1024 * 1024,
                 keep_rotations: int = 1,
                 enabled: bool = True) -> None:
        self.workspace = Path(workspace).expanduser().resolve()
        self.session = str(session or "")
        self.clock = clock
        self.min_level = normalise_level(min_level)
        self.max_bytes = int(max_bytes)
        self.keep_rotations = max(1, int(keep_rotations))
        self._lock = threading.RLock()
        self._write_error = ""
        self._counts: dict[str, int] = {lvl: 0 for lvl in LEVELS}
        self._started = self.clock()
        self._enabled = bool(enabled) and os.environ.get("GB_RUN_LOG", "").lower() not in (
            "0", "false", "no")
        # Its own folder, deliberately: `.gamebuilder/logs/` is where the process lane writes the
        # stdout/stderr of every command it ran (`cmd-*.log`). A run log living beside those is not
        # findable by name, and "read the run's log" would mean guessing among a hundred captures.
        base = Path(directory).expanduser() if directory else self.workspace / ".gamebuilder" / "runlog"
        stem = re.sub(r"[^A-Za-z0-9._-]", "-", str(self.session or ""))[:64] or _stamp(self.clock())
        self.paths = LogPaths(directory=base, stem=stem)
        self._rotated = 0
        self.dropped = 0                                  # events the log could not shape — never silent
        self._drop_first = ""
        #: Records this floor swallowed, and the first event name among them. `counts()` alone could
        # not tell "the loop had nothing to say at debug" apart from "you filtered it out" — the
        # confident zero again, this time about the log itself. Counting the floor makes the absence
        # sayable, which is what the closing block needs to name the switch without guessing.
        self.suppressed = 0
        self._suppressed_first = ""
        #: The first swallowed record's own words, so the closing block can name the hidden line
        #: rather than only the count. Kept clipped: this is a pointer into the file, not a copy of it.
        self._suppressed_head = ""
        self._ends_newline: bool | None = None      # asked once per file, not once per record
        if self._enabled:
            try:
                self.paths.directory.mkdir(parents=True, exist_ok=True)
            except OSError as exc:                   # a log is never a fault line
                self._write_error = f"{type(exc).__name__}: {exc}"
                self._enabled = False

    # ------------------------------------------------------------------ state
    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def write_error(self) -> str:
        return self._write_error

    def exists(self) -> bool:
        """True only when something was actually written — an empty file is not a log."""
        try:
            return self.paths.human.is_file() and self.paths.human.stat().st_size > 0
        except OSError:
            return False

    def counts(self) -> dict[str, int]:
        return dict(self._counts)

    def record_drop(self, exc: BaseException) -> None:
        """Count an event this log failed to write, and keep the first reason.

        The alternative is a bare `except` and a file that quietly stops — which this project has now
        been caught doing twice with billing counters. `status()` says the number; a caller that
        prints status can never print a confident, wrong `0`.
        """
        self.dropped += 1
        if not self._drop_first:
            self._drop_first = f"{type(exc).__name__}: {exc}"

    def status(self) -> dict[str, Any]:
        """What a status line may say about the log — including when the answer is 'no log'."""
        if not self._enabled:
            return {"state": "off", "path": "", "reason": self._write_error or "disabled",
                    "dropped": self.dropped}
        try:
            size = self.paths.human.stat().st_size if self.paths.human.is_file() else 0
        except OSError:
            size = 0
        return {"state": "writing" if size else "not written yet",
                "path": str(self.paths.human), "bytes": size,
                "jsonl": str(self.paths.machine), "counts": self.counts(),
                "rotations": self._rotated, "dropped": self.dropped,
                "level": self.min_level, "suppressed": self.suppressed,
                **({"drop_reason": self._drop_first} if self._drop_first else {}),
                **({"suppressed_first": self._suppressed_first} if self._suppressed_first else {}),
                **({"suppressed_head": self._suppressed_head} if self._suppressed_head else {})}

    # ------------------------------------------------------------------- write
    def event(self, event: str, *, level: Any = None, role: str = "", tool: str = "",
              feature: str = "", session: str = "", dur_s: float | None = None,
              text: str = "", ok: Any = None, kind: str = "", **fields: Any) -> None:
        """Append one event to both planes. Never raises, whatever the disk does.

        `level=None` means *derive it* (`level_for`): the truth that a pass went red travels with the
        record, so a caller that forgot to think about levels still tells the truth.
        """
        if not self._enabled:
            return
        lvl = normalise_level(level) if level not in (None, "") else level_for(
            event, ok=ok if ok is None else bool(ok), kind=str(kind or ""))
        if LEVELS.index(lvl) < LEVELS.index(self.min_level):
            self.suppressed += 1
            if not self._suppressed_first:
                # What the floor hid, named by *which line it was* — the module for a bridged record
                # (`log.autopilot`), the tool for a tool row. A placeholder is the flattering zero in
                # a different costume: `the first was \`log\`` told a reader nothing.
                self._suppressed_first = (_clean(event) or _clean(tool) or _clean(role)
                                          or "unnamed record")
                head = _clean(text) or _clean(str(fields.get("msg") or ""))
                if head:
                    self._suppressed_head = head[:120]
            return
        self._counts[lvl] = self._counts.get(lvl, 0) + 1
        rec: dict[str, Any] = {
            "ts": round(self.clock(), 3),
            "level": lvl,
            "event": _clean(event) or "log",
            "session": str(session or self.session or ""),
        }
        if role:
            rec["role"] = str(role)
        if tool:
            rec["tool"] = str(tool)
        if feature:
            rec["feature"] = str(feature)
        if ok is not None:
            rec["ok"] = bool(ok)
        if kind:
            rec["kind"] = str(kind)
        if dur_s is not None:
            rec["dur_s"] = round(float(dur_s), 2)
        if text:
            rec["text"] = _clip(_clean(text))
        for key, value in fields.items():
            if value is None or value == "" or value == []:
                continue
            rec[key] = value
        with self._lock:
            try:
                self._append(self.paths.machine, json.dumps(rec, ensure_ascii=False,
                                                             separators=(",", ":")) + "\n")
                self._append(self.paths.human, _render(rec) + "\n")
            except OSError as exc:
                # First failure says so once on stderr; after that the log stays silent about
                # itself. A run must not lose a feature to a log it cannot write.
                if not self._write_error:
                    self._write_error = f"{type(exc).__name__}: {exc}"
                    print(f"  (run log disabled: {self._write_error})", file=sys.stderr)
                self._enabled = False
            except Exception as exc:                        # noqa: BLE001 - never into the loop
                if not self._write_error:
                    self._write_error = f"{type(exc).__name__}: {exc}"

    def close(self, *, reason: str = "", **fields: Any) -> None:
        """The last line of the log describes the end, not the middle of the run."""
        self.event("run_closed", level="notice", text=reason,
                   wall_s=round(self.elapsed(), 1), **fields)

    def elapsed(self) -> float:
        """Seconds since the command started — the operator's clock, not the feature loop's.

        The closing block used to print only `AutopilotReport.wall_s`, which begins when the first
        feature is swung at, so a run that spent four minutes on the design and the module contract
        reported itself as a 51-second run three lines below a cycle row accounting for 283 of them.
        One question, one clock; the difference between the two is now said rather than hidden.
        """
        return max(0.0, self.clock() - self._started)

    # ---------------------------------------------------------------- internals
    def _append(self, path: Path, blob: str) -> None:
        if self._ends_newline is None:
            self._ends_newline = True                     # a fresh file is fine; check only once
            if path.is_file():
                try:
                    with path.open("rb") as fh:
                        fh.seek(-1, os.SEEK_END) if path.stat().st_size else None
                        self._ends_newline = fh.read(1) in (b"\n", b"") or path.stat().st_size == 0
                except OSError:
                    self._ends_newline = True
        prefix = "" if self._ends_newline else "\n"
        with path.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write(prefix + blob)
        self._ends_newline = blob.endswith("\n")
        self._maybe_rotate(path)

    def _maybe_rotate(self, path: Path) -> None:
        try:
            if not self.max_bytes or path.stat().st_size < self.max_bytes:
                return
        except OSError:
            return
        try:
            older = path.with_suffix(path.suffix + f".{self.keep_rotations}")
            if older.exists():
                older.unlink()
            for n in range(self.keep_rotations - 1, 0, -1):
                src = path.with_suffix(path.suffix + f".{n}")
                if src.exists():
                    src.rename(path.with_suffix(path.suffix + f".{n + 1}"))
            path.rename(path.with_suffix(path.suffix + ".1"))
            self._rotated += 1
            self._ends_newline = True
        except OSError:
            pass                                          # a log that will not rotate may not stop a run


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def _stamp(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts))


def _clean(text: Any) -> str:
    """Strip escape sequences and collapse newlines: the file plane is plain text or JSON, never paint."""
    return _ANSI.sub("", str(text or "")).replace("\r\n", "\n").replace("\n", " ⏎ ").strip()


def _clip(text: str) -> str:
    # One cut of a diagnostic for the whole file plane. It used to be a head slice with an
    # ellipsis, which is the shape that hides the verdict: a report's last line is the tally, and
    # a log line ending in `…` tells a reader nothing about what is missing. Head *and* tail, with
    # the count in words.
    return diag.clip(text, MAX_LINE_CHARS)


def _fmt_extra(value: Any) -> str:
    """A float field is printed to milliseconds. `wall_s=0.0011942386627197266` is not readable."""
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".") or "0"
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _render(rec: dict[str, Any]) -> str:
    """One human-readable line. Fields appear in a fixed order so a tired eye can scan columns."""
    bits = [f"[{_stamp(float(rec.get('ts', 0) or 0))}]", str(rec.get("level", "info")).upper()]
    if rec.get("feature"):
        bits.append(f"◆ {rec['feature']}")
    if rec.get("role"):
        bits.append(f"· {rec['role']}")
    if rec.get("tool"):
        bits.append(f"› {rec['tool']}")
    if rec.get("dur_s") is not None:
        bits.append(f"{rec['dur_s']}s")
    line = " ".join(str(b) for b in bits)
    body = str(rec.get("text") or "").strip()
    extra = {k: v for k, v in rec.items()
             if k not in ("ts", "level", "event", "session", "role", "tool", "feature",
                          "dur_s", "text")}
    if extra:
        body = (body + "  " if body else "") + " ".join(
            f"{k}={_clip(_fmt_extra(v))}" for k, v in sorted(extra.items()))
    event = str(rec.get("event") or "")
    if event and event != "log" and not body.startswith(event):
        body = (f"{event}  " + body) if body else event
    return (line + ("  " if body else "") + body).rstrip()
