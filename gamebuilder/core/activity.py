"""The loop's own live journal — so a screen can answer "what is it doing *right now*" offline.

Why this exists (`QUEUE.md` task 4, the last honest gap in the cockpit). `gamebuilder factory` is an
unattended team and `ui/factory_feed.FactoryFeed` already narrates it — but the feed narrates to the
*terminal it was built in*. The cockpit is a different process on a different port, so it could only
guess at liveness from who held the GPU seat, which is a statement about the box, not about the work.
The gap between "a role session is 40 seconds into `godot_cli_validate`" and "the panel says nothing"
is exactly the gap this file closes.

Shape, and why it is this shape:

* **the writer is the lane that runs, never the screen.** `ui/web.py` may not create the thing it
  reports on (AGENTS.md rule 8) and polling the panel must change zero bytes, so the factory/autopilot
  process appends here as it goes and every reader is a reader. This is the same split as
  `core/steer.py` (one process posts, another takes) and for the same reason: the two are not the same
  process and never were.
* **facts, not sentences.** Each record says which role, which tool, which file, whether it passed,
  how long it took, and from which project directory. The plain-English sentences are rendered on
  read (`ui/live.py`) so rewording never rewrites history and an old journal still reads well after a
  phrasing change.
* **a beat, not a promise.** The volatile line repaints at ~1 Hz from the feed's own thread; the beat
  is written at the same cadence with the same payload. A beat is a *claim about a moment*, so the
  reader derives staleness and checks the writer's pid in `/proc` — a loop that was `kill -9`'d must
  read as "stopped answering", never as "still working".
* **bounded and unbothered.** The file is trimmed to the last `MAX_KEPT` records, a torn final line is
  dropped rather than fatal, and **no write here can raise into the loop**: narration is optional, the
  run is not. A journal that could wedge a factory is a new way to fail, not a feature.
* **never a gate.** Nothing in `core/quality.py`, `core/evidence.py` or the commit path reads this.
  It is the same kind of instrumentation as `core/metrics.py`: it may be displayed, it may not decide.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..util import diag

log = logging.getLogger("gamebuilder.activity")

#: What one tool's whole report costs in the journal. Generous on purpose — this is the bytes a
#: human reads when something went wrong at 04:00 — but bounded, because a five-day autopilot
#: writes thousands of them and the file keeps only the newest `_MAX_EVENTS`.
_TOOL_TEXT_BUDGET = 4000

#: where the journal lives, under `<project>/.gamebuilder/`
LIVE_DIR = "live"
EVENTS_FILE = "events.jsonl"
BEAT_FILE = "beat.json"

#: how many records stay on disk (a week-long autopilot must not grow a 200 MB log)
MAX_KEPT = 600
#: rewrite-the-file compaction happens when it grows past this many bytes
COMPACT_BYTES = 220_000
#: the feed beats at ~1 Hz while a role is open, so this much silence means the beat thread is gone
STALE_S = 6.0
#: a tool call with no completion event this long is reported as *still going* — no more
TOOL_INFLIGHT_MAX_S = 3600.0
#: how many of the run's own committed lines one read returns. The terminal prints the team's words
#: as they happen; the cockpit is asked to show the same stream, so the record carries the line
#: plainly (escapes stripped, clipped) instead of making the front end re-render a feed it cannot run.
STREAM_ROWS = 60
#: one committed line, as stored — long enough to read, short enough to keep 600 of them
MAX_TEXT = 220
_ANSI = re.compile(r"\x1b\[[0-9;]*m")

#: argument keys the journal may copy. Everything else is dropped: an `fs_write` call carries the
#: whole file body, and a screen that stored it would be a log file full of the project's source.
ARG_KEYS = ("path", "target", "scene", "script", "name", "title", "query", "feature", "id",
           "kind", "op", "signal", "to", "node", "parent", "type", "setting", "key",
           "value", "message", "text_head", "scene_path", "file", "filename", "dir", "only",
           "command", "asset", "url", "sha", "checkpoint", "role", "tool", "bar", "status",
           "verdict",
           # The identity of a call is often a *list of names*, and dropping it turned the journal
           # into a record that could not say what was asked. On the 2026-12-04 run:
           #   godot_cli_api        tool_started  args={}          ← it asked about Camera3D
           #   godot_cli_project_setting …  args={"op": "input_bind"}  ← which action? not recorded
           #   fs_find              tool_started  args={"path": "."}   ← searched for what?
           # An operator asking "why did that boot cost what it cost?" could not reconstruct the
           # call from the file that exists to answer that question. Names are identity, not payload.
           "classes", "pattern", "patterns", "action", "actions", "keys", "node_path",
           "group", "extension", "op_target", "deep", "verbose", "force", "wait")
#: never copied, whatever the key is called
ARG_DROP = frozenset({"content", "code", "source", "patch", "diff", "html", "body", "data",
                      "messages", "arguments", "prompt", "text", "system", "schema", "rows",
                      "cases", "claims", "invariants", "factors", "items", "rules"})
ARG_MAX_CHARS = 110
ARG_MAX_KEYS = 6
#: how many items of a `classes=[…]`-style argument survive, and what they are cut to. A bound, not
#: a taste: `godot_cli_api` may be asked about several classes at once, and the whole list is not
#: the sentence the journal needs — the first few names plus an honest count is.
ARG_MAX_ITEMS = 6
ARG_ITEM_CHARS = 40


def _flat(value: Any) -> str:
    """One line of text from whatever a tool handed back. Defensive on purpose: this lane runs on
    the far side of a model, and a journal that raises on an unexpected payload is the journal
    becoming a fault line — which is the one thing the lane is not allowed to be."""
    try:
        return " ".join(str(value if value is not None else "").split())
    except Exception:                                           # noqa: BLE001 - never the loop's problem
        return "<unprintable>"


def brief_args(args: Any) -> dict[str, Any]:
    """A bounded, boring summary of a tool call's arguments — what it is *about*, not what it carries.

    The screen needs `script/player.gd`, not the 4 KB of GDScript being written into it. Scalars
    only (plus a *short list of scalars*, which is how a call names several things at once),
    whitelisted keys only, every value shortened, and anything that looks like a payload is
    dropped by length as well as by name — because a whitelist of names is a list someone has to
    keep up with, and a length ceiling is a law.

    A dropped key is a silent gap, and the run below shows what that costs: the two engine-seat
    calls of the feature were journalled as `args={}` and `args={"op": "input_bind"}`, so nothing
    on disk said which class the engine was asked about or which action was being bound.
    """
    if not isinstance(args, dict):
        return {}
    out: dict[str, Any] = {}
    for key, val in args.items():
        name = str(key or "")
        if name.startswith("_") or name in ARG_DROP or name not in ARG_KEYS:
            continue
        if isinstance(val, bool) or isinstance(val, int):
            out[name] = val
        elif isinstance(val, str):
            text = " ".join(val.split())
            if not text:
                continue
            out[name] = diag.clip(text, ARG_MAX_CHARS, note="the whole argument went to the tool")
        elif isinstance(val, (list, tuple, set, frozenset)):
            said = _brief_list(val)
            if said:
                out[name] = said
        else:
            continue                                    # dicts, None: never on the wire
        if len(out) >= ARG_MAX_KEYS:
            break
    return out


def _brief_list(val: Any) -> str:
    """`["Camera3D", "SceneTree"]` → `Camera3D, SceneTree (+3)` — a list of names, bounded, counted.

    Only an all-scalar list qualifies; one dict in there and it is a payload (`claims`, `cases`, the
    thing `ARG_DROP` exists for`), and a payload does not belong in a journal line. The count of what
    fell off the end is part of the value, so the reader knows the call was bigger than what they see
    (rule 20: every drop names itself).
    """
    items: list[str] = []
    for v in val:
        if isinstance(v, (dict, list, tuple, set, frozenset)) or v is None:
            return ""                                    # a payload, not a list of names
        text = " ".join(str(v).split())
        if text:
            items.append(diag.clip(text, ARG_ITEM_CHARS))
    if not items:
        return ""
    shown = items[:ARG_MAX_ITEMS]
    rest = len(items) - len(shown)
    said = ", ".join(shown)
    if rest:
        said += f" (+{rest} more)"
    return diag.clip(said, ARG_MAX_CHARS, note="the rest of the names went to the tool")


def _pid_alive(pid: Any) -> bool | None:
    """Is that process still here? `None` means the box cannot tell (no /proc), not "no"."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    probe = Path("/proc") / str(pid)
    if not probe.parent.is_dir():
        return None
    return probe.is_dir()


# --------------------------------------------------------------------------- the writer

class ActivityJournal:
    """Append-only live journal. Every method swallows its own failure: the loop outranks the log."""

    def __init__(self, workspace: Path | str, *, clock: Callable[[], float] = time.time,
                 enabled: bool = True, heartbeat_s: float = 0.9, pid: int | None = None) -> None:
        self.ws = Path(workspace).expanduser().resolve()
        self.dir = self.ws / ".gamebuilder" / LIVE_DIR
        self.clock = clock
        self.enabled = bool(enabled)
        self.heartbeat_s = max(0.05, float(heartbeat_s))
        self.pid = int(os.getpid() if pid is None else pid)
        self._beaten = 0.0
        self._appends = 0
        self._lines_est = 0
        self._lead: bool | None = None                  #: does the file end in a newline (asked once)
        self._cur: dict[str, Any] = {}                    #: what the next beat will say
        self._run: dict[str, Any] = {}

    # ------------------------------------------------------------------ plumbing
    def _write(self, name: str, blob: str) -> None:
        tmp = self.dir / f".{name}.tmp"
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp.write_text(blob, encoding="utf-8")
        os.replace(tmp, self.dir / name)                   # atomic: a reader never sees half a beat

    def _append(self, record: dict[str, Any]) -> None:
        if not self.enabled:
            return
        try:
            path = self.dir / EVENTS_FILE
            # Whether the file ends in a newline is asked once per process, not once per record:
            # every write below ends with `\n`, so re-reading the whole journal to look at its last
            # byte made each event cost a full read of the file it was appending to.
            if self._lead is None:
                self._lead = not (path.is_file() and path.stat().st_size
                                  and path.read_bytes()[-1:] != b"\n")
            line = json.dumps({"ts": round(float(self.clock()), 3), "pid": self.pid,
                               **record}, ensure_ascii=False, default=str)
            self.dir.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(("" if self._lead else "\n") + line + "\n")
            self._lead = True
            self._appends += 1
            self._lines_est += 1
            if self._appends % 200 == 0 or self._lines_est > MAX_KEPT:
                self._compact(path)
        except Exception as exc:                            # noqa: BLE001 - instrumentation never wins
            log.debug("live journal append dropped: %s", exc)

    def _compact(self, path: Path) -> None:
        """Keep the newest `MAX_KEPT` lines. A trim is a rewrite, so it happens on a boundary.

        Both bounds are enforced, not just the byte one: `MAX_KEPT` is the header's promise about how
        much history exists, and a reader (or a panel drawing the last of it) should not have to find
        out by waiting. The byte ceiling is what protects the disk; the count is what protects the
        meaning — 600 records is the recent run, not the whole month.
        """
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            if len(lines) <= MAX_KEPT and path.stat().st_size < COMPACT_BYTES:
                self._lines_est = len(lines)
                return
            keep = lines[-MAX_KEPT:]
            path.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")
            self._lines_est = len(keep)
        except Exception as exc:                            # noqa: BLE001 - still just instrumentation
            log.debug("live journal trim failed: %s", exc)

    def _beat(self, *, force: bool = True, **state: Any) -> None:
        if not self.enabled:
            return
        now = float(self.clock())
        if not force and (now - self._beaten) < self.heartbeat_s:
            return
        try:
            payload = {"ts": round(now, 3), "pid": self.pid, "dir": str(self.ws),
                       "run": self._run, **self._cur, **state}
            self._write(BEAT_FILE, json.dumps(payload, ensure_ascii=False, default=str))
            self._beaten = now
        except Exception as exc:                            # noqa: BLE001
            log.debug("live journal beat dropped: %s", exc)

    # ------------------------------------------------------------------- the run
    def run_opened(self, *, mode: str = "", seed: str = "", workspace: Path | str | None = None,
                   features: int = 0, minutes: float = 0.0) -> None:
        self._run = {"mode": mode or "run", "seed": (seed or "")[:160],
                     "started": round(float(self.clock()), 2), "features": int(features or 0),
                     "minutes": round(float(minutes or 0.0), 1),
                     "dir": str(Path(workspace).expanduser().resolve() if workspace else self.ws)}
        self._append({"kind": "run", "mode": mode, "seed": self._run["seed"],
                      "features": self._run["features"], "minutes": self._run["minutes"]})
        self._beat()

    def run_closed(self, *, reason: str = "", done: int = 0, failed: int = 0,
                   stop_reason: str = "") -> None:
        """Say the run is over, and leave a *finished* beat behind.

        Without this the last beat of a clean run keeps reading "engineer is running godot_cli_test"
        forever, which is the exact fiction this lane exists to remove: a screen that can only say
        "still working" is a screen that lies twice a day.
        """
        self._append({"kind": "run_end", "reason": (reason or "")[:200], "done": int(done),
                      "failed": int(failed), "stop_reason": (stop_reason or "")[:160]})
        self._cur = {}
        if self.enabled:
            try:
                self._write(BEAT_FILE, json.dumps(
                    {"ts": round(float(self.clock()), 3), "pid": None, "dir": str(self.ws),
                     "phase": "finished", "run": self._run},
                    ensure_ascii=False, default=str))
            except Exception as exc:                        # noqa: BLE001
                log.debug("live journal close dropped: %s", exc)

    def feature(self, *, seq: Any = 0, feature_id: str = "", title: str = "",
                team: list[str] | None = None) -> None:
        self._cur = {"feature": {"seq": seq, "id": feature_id, "title": title},
                     "role": "", "tool": "", "tool_args": {}, "tool_since": 0.0,
                     "team": list(team or [])}
        self._append({"kind": "feature", "seq": seq, "id": feature_id, "title": title,
                      "team": list(team or [])})
        self._beat()

    def role_started(self, role: str, title: str = "", *, turns: int = 0,
                     limit_s: float = 0.0) -> None:
        self._cur.update({"role": role, "role_title": title, "turn_cap": int(turns or 0),
                          "limit_s": round(float(limit_s or 0.0), 1), "tool": "", "tool_args": {},
                          "tool_since": 0.0, "chars": 0, "turns": 0, "tokens": 0,
                          "started": round(float(self.clock()), 2)})
        self._append({"kind": "role_start", "role": role, "title": title, "turns": int(turns or 0),
                      "budget_s": round(float(limit_s or 0.0), 1)})
        self._beat()

    def role_closed(self, role: str, *, ok: bool = True, turns: int = 0, tool_calls: int = 0,
                    wall_s: float = 0.0, note: str = "", verify: str = "") -> None:
        self._append({"kind": "role_end", "role": role, "ok": bool(ok), "turns": int(turns),
                      "tool_calls": int(tool_calls), "wall_s": round(float(wall_s), 2),
                      "verify": (verify or "")[:160], "note": (note or "")[:160]})
        self._cur.update({"role": "", "tool": "", "tool_args": {}, "tool_since": 0.0})
        self._beat()

    def tool_started(self, tool: str, args: Any = None, *,
                     expect_device_pass: bool = False, heavy: bool | None = None) -> None:
        """Note the call that has just begun, and put a timeline row down if it may be a long one.

        The row is a *claim about the next few minutes*, not a measurement: before the handler runs,
        nothing on this box knows whether the one device seat will be entered. The field therefore
        says `expect_device_pass`, and the measured answer arrives on the completion row
        (`tool_finished(box_pass=…)`, from the seat's own counter). They used to share one name —
        `heavy`, from a filename prefix — and the live run's journal says
        `godot_cli_status … tool_started args={} heavy=true` for a tool that returned in 0.0 s having
        taken no seat, no engine and no token. That is the kind of sentence which gets a box blamed
        for a wait it never caused. `heavy=` stays accepted as the old spelling of the same expectation.
        """
        if heavy is not None:
            expect_device_pass = bool(heavy)
        about = brief_args(args)
        self._cur.update({"tool": tool, "tool_args": about,
                          "tool_since": round(float(self.clock()), 3)})
        # passes that take the seat are minutes long, so they deserve a timeline row the moment they
        # *begin*; the instant ones would turn the tail into a scroll of fs_read
        if expect_device_pass:
            self._append({"kind": "tool_start", "role": self._cur.get("role", ""), "tool": tool,
                          "about": about, "expect_device_pass": True})
        self._beat(force=True)

    def tool_finished(self, tool: str, *, ok: bool = True, dur_s: float = 0.0, kind: str = "",
                      head: str = "", chip: str = "", args: Any = None,
                      text: str = "", box_pass: Any = None) -> None:
        # `fail_kind`, never `kind`: the dict literal used to carry both, and the second silently
        # won — so a green tool call came back with `kind: ""` and the reader, which dispatches on
        # `kind == "tool"`, dropped every completion row from the tail.
        self._append({"kind": "tool", "role": self._cur.get("role", ""), "tool": tool,
                      "about": brief_args(args) or dict(self._cur.get("tool_args") or {}),
                      "ok": bool(ok), "dur_s": round(float(dur_s or 0.0), 3),
                      "fail_kind": kind,
                      # `head` is what the screen showed; `text` is what the tool actually said.
                      # They used to be the same 200-character cut, which is how a failing
                      # assertion vanished from the record along with the screen — the screen may
                      # be short, the journal is the thing a human debugs from, so it keeps the
                      # verdict and says out loud when it had to shorten it.
                      "head": diag.clip(_flat(head), 240),
                      "text": diag.clip(_flat(text), _TOOL_TEXT_BUDGET),
                      "chip": diag.clip(_flat(chip), 160),
                      # measured by the caller from the seat's own counter, never from the name.
                      # Absent means nobody could read the gate — which is unknown, and must never
                      # be rendered as "it did not touch the box" (the confident zero, rule 15).
                      **({"box_pass": bool(box_pass)} if box_pass is not None else {})})
        self._cur.update({"tool": "", "tool_since": 0.0})
        self._beat(force=True)

    def stats(self, *, turns: int = 0, tokens: int = 0, chars: int = 0, queued: int = 0,
              waiting: str = "", wait_at: float = 0.0) -> None:
        """The counters the live line carries. Called by the beat thread, so it stays throttled."""
        self._cur.update({"turns": int(turns), "tokens": int(tokens), "chars": int(chars),
                          "queued": int(queued)})
        if waiting:
            self._cur["waiting"], self._cur["wait_at"] = waiting[:80], float(wait_at or self.clock())
        else:
            self._cur.pop("waiting", None)
        self._beat(force=False)

    def role_skipped(self, role: str, reason: str) -> None:
        """A role the loop chose not to convene. Structured, because the panel draws the roster."""
        self._append({"kind": "role_skipped", "role": role,
                      "text": " ".join((reason or "").split())[:200]})

    def note(self, text: str, *, kind: str = "note") -> None:
        self._append({"kind": kind, "role": self._cur.get("role", ""),
                      "text": " ".join((text or "").split())[:240]})

    def line(self, text: str, *, role: str = "", mark: str = "") -> None:
        """Mirror one committed terminal line, so the cockpit can show the run's own words.

        The panel was asked to show the same stream the terminal shows — the tool chatter, the
        circuit breaker's warning, a role's bill of calls. Re-rendering those in the front end would
        be a second voice for one fact, so the line a human reads is stored once: escapes stripped,
        clipped, attributed. Only the committed plane comes here; the volatile heartbeat is a repaint,
        not a record, and journalling it would turn a live view into a log of nothing.
        """
        text = _ANSI.sub("", str(text or "")).strip()
        if not text:
            return
        self._append({"kind": "line", "role": str(role or ""), "mark": str(mark or ""),
                      "text": text[:MAX_TEXT]})

    def quality(self, *, bar: str = "", score: int = 0, possible: int = 0,
                breaches: list[str] | None = None, ok: bool = True) -> None:
        self._append({"kind": "quality", "bar": bar, "score": int(score), "possible": int(possible),
                      "ok": bool(ok), "breaches": [str(b)[:90] for b in (breaches or [])[:4]]})

    def result(self, *, ok: bool, status: str = "", sha: str = "", title: str = "",
               error: str = "") -> None:
        self._append({"kind": "result", "ok": bool(ok), "status": status, "sha": sha,
                      "title": title, "error": " ".join((error or "").split())[:220]})

    def released(self, sha: str, pushed: str = "") -> None:
        self._append({"kind": "released", "sha": sha, "pushed": pushed})

    def steered(self, *, kind: str = "", text: str = "", to: str = "") -> None:
        self._append({"kind": "steer", "steer_kind": kind, "text": (text or "")[:200], "to": to})

    def stopped(self, reason: str) -> None:
        self._append({"kind": "stopped", "reason": " ".join((reason or "").split())[:200]})


# ---------------------------------------------------------------------------- the reader

@dataclass
class Activity:
    """What the journal says about this moment — staleness already worked out, prose not."""

    available: bool = False
    why: str = ""                                          # why there is nothing to show
    events: list[dict[str, Any]] = field(default_factory=list)   # newest first
    beat: dict[str, Any] = field(default_factory=dict)
    age_s: float = -1.0
    stale: bool = False
    finished: bool = False
    foreign: str = ""                                      # the dir another project's beat names
    watching: str = ""                                     # the directory this read actually came from
    pid: int = 0
    pid_alive: bool | None = None
    sources: tuple[str, ...] = ()

    @property
    def running(self) -> bool:
        """A fresh beat from a live process with a role session open. Everything else is not running."""
        return bool(self.available and not self.stale and not self.finished
                    and self.pid_alive is not False and bool(self.beat.get("role")))

    @property
    def tool_running(self) -> bool:
        return bool(self.running and self.beat.get("tool"))

    def since(self, key: str, now: float) -> float:
        """How long ago the recorded moment in `key` happened (never a wall-clock guess)."""
        try:
            return max(0.0, now - float(self.beat.get(key) or 0.0))
        except (TypeError, ValueError):
            return 0.0


#: how many sibling directories the neighbour scan may look at, and how many it may name
NEIGHBOURS_SCANNED = 16
NEIGHBOURS_NAMED = 3


def live_neighbours(workspace: Path | str, *, clock: Callable[[], float] = time.time,
                    stale_s: float = STALE_S) -> list[dict[str, Any]]:
    """Projects *next door* that are running right now, newest beat first.

    The cockpit is jailed to one directory — correctly — so a panel pointed at the wrong project has
    exactly one honest answer, "nothing is running", and the operator is left to work out that the run
    is two directories away. Naming the project that is actually busy is the difference between a hint
    and a dead screen.

    Bounded and read-only by construction: siblings of the workspace only, a fixed number of them, a
    beat must be fresh, its process must still be in `/proc`, and a role session must be open. The
    terminal asks for this (at `console --serve` startup), never the page: the panel keeps its jail.
    """
    ws = Path(workspace).expanduser().resolve()
    now = float(clock())
    try:
        candidates = [p for p in sorted(ws.parent.iterdir(), key=lambda p: p.name)
                      if p.is_dir() and not p.name.startswith(".")][:NEIGHBOURS_SCANNED]
    except OSError:
        return []
    found: list[dict[str, Any]] = []
    for cand in candidates:
        if cand == ws:
            continue
        beat_path = cand / ".gamebuilder" / LIVE_DIR / BEAT_FILE
        if not beat_path.is_file():
            continue
        try:
            beat = json.loads(beat_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(beat, dict) or str(beat.get("phase") or "") == "finished" \
                or not beat.get("role"):
            continue                                        # between role sessions is not a run to chase
        try:
            age = now - float(beat.get("ts") or 0.0)
        except (TypeError, ValueError):
            continue
        if age > stale_s or _pid_alive(beat.get("pid")) is False:
            continue
        feature = beat.get("feature") if isinstance(beat.get("feature"), dict) else {}
        found.append({"dir": str(cand), "name": cand.name, "role": str(beat.get("role") or ""),
                      "tool": str(beat.get("tool") or ""),
                      "title": str(feature.get("title") or ""), "age_s": round(age, 1)})
    found.sort(key=lambda r: r["age_s"])
    return found[:NEIGHBOURS_NAMED]


def read_journal(workspace: Path | str, *, limit: int = 90,
                 clock: Callable[[], float] = time.time, stale_s: float = STALE_S) -> Activity:
    """Read the two files a run leaves behind. Never creates, never repairs, never raises.

    The beat is a claim about an instant, so it is checked two ways before anything is displayed: how
    old it is, and whether the process that wrote it is still in `/proc`. A loop that was killed
    mid-tool call must read as *stopped*, not as *still running* — that is the whole difference
    between a live tail and an anecdote.
    """
    ws = Path(workspace).expanduser().resolve()
    art = ws / ".gamebuilder" / LIVE_DIR
    ev_path, beat_path = art / EVENTS_FILE, art / BEAT_FILE
    watching = str(art)
    src = tuple(str(p.relative_to(ws)) for p in (beat_path, ev_path) if p.is_file())
    if not ev_path.is_file() and not beat_path.is_file():
        # Named in full, because "Nothing is running" is worthless when the real reason is that the
        # panel was pointed at a different directory than the run.
        return Activity(available=False, watching=watching,
                        why=f"nothing is running in {ws}, and there is no live record at "
                            f"{watching} — a run started with `--dir` elsewhere writes its own",
                        sources=tuple(str(p.relative_to(ws)) for p in (beat_path, ev_path)))

    events: list[dict[str, Any]] = []
    torn = 0
    if ev_path.is_file():
        try:
            for line in reversed(ev_path.read_text(encoding="utf-8", errors="replace").splitlines()):
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    torn += 1                                # a torn last line is expected mid-write
                    continue
                if isinstance(rec, dict):
                    events.append(rec)
                if len(events) >= limit:
                    break
        except OSError as exc:
            return Activity(available=False, watching=watching,
                        why=f"the live record could not be read: {exc}",
                            sources=src)

    beat: dict[str, Any] = {}
    if beat_path.is_file():
        try:
            loaded = json.loads(beat_path.read_text(encoding="utf-8", errors="replace"))
            beat = loaded if isinstance(loaded, dict) else {}
        except ValueError:
            beat = {}                                        # a half-written beat is treated as absent

    now = float(clock())
    foreign = ""
    stated = str(beat.get("dir") or "")
    if stated and Path(stated).expanduser().resolve() != ws:
        foreign = stated
    age = -1.0
    if beat.get("ts") is not None:
        try:
            age = max(0.0, now - float(beat["ts"]))
        except (TypeError, ValueError):
            age = -1.0
    pid = int(beat.get("pid") or 0)
    act = Activity(
        available=bool(events or beat),
        why="" if (events or beat) else "the live record is empty",
        watching=watching,
        events=events, beat=beat, age_s=round(age, 2) if age >= 0 else -1.0,
        stale=(age >= 0 and age > stale_s),
        finished=str(beat.get("phase") or "") == "finished",
        foreign=foreign, pid=pid,
        pid_alive=_pid_alive(pid) if pid else None,
        sources=src or (f".gamebuilder/{LIVE_DIR}/{BEAT_FILE}",
                        f".gamebuilder/{LIVE_DIR}/{EVENTS_FILE}"))
    if torn:
        act.beat = {**beat, "_torn_lines": torn}
    if foreign:
        act.available = False
        act.why = (f"the live record on disk was written by {foreign}, not by this project")
    return act
