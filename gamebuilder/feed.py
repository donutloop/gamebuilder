"""Live narration for the unattended lanes: who holds the box, doing what, since when.

`gamebuilder factory` used to print one `team:` line per feature and then nothing until the
feature's result row. Each role session is minutes long — a Godot import, a Blender batch, an
18-turn engineer — so the operator's only feedback was silence, and silence looks exactly like a
wedged run. That gap is what this feed exists to close:

* **Every committed line carries a wall-clock stamp**, so "when did QA start, and how long was it
  in there" is answerable afterwards from a plain `| tee factory.log` capture.
* **While a role holds the box, one volatile line repaints** with the role, the tool actually
  executing, the turn/token counters and elapsed-vs-budget seconds — proof of life *and* the
  answer to "what is it doing right now".
* **Off a TTY nothing repaints and no escapes are emitted.** A repaint into a pipe is garbage, so
  the same information degrades to throttled plain lines (`quiet_s`) plus an immediate line for
  every engine pass, because those are the ones that take minutes.

The feed is a sink, not a supervisor. Every entry point is fenced: a closed pipe, a hostile `TERM`
or a formatting bug must degrade the narration, never take a feature — or the loop — down with it.
"""

from __future__ import annotations

import functools
import json
import logging
import sys
import threading
import time
from typing import Any, Callable

from .util.term import (Theme, display_width, human_dur, is_tty, make_theme, pad, strip_ansi,
                        term_width, truncate_to)
from . import chips
from .core.circuit import REFUSAL_KINDS as CONTROL_REFUSALS
from .util import diag

#: One tool report on the machine plane. Long enough for a whole engine verdict and its
#: diagnostics, bounded so a five-day run cannot grow the log without limit; a clip says so.
_TOOL_TEXT_BUDGET = 4000

log = logging.getLogger("gamebuilder.feed")

#: the minutes-long lanes — worth a line on a pipe the moment they start, not only when they end
HEAVY_PREFIXES = ("godot_cli_", "blender_cli_", "shell_run", "vision_")

#: Columns a committed tool line may spend on the verdict. `diag.summarize` and the display cut
#: are given the SAME number, because the drop accounting `summarize` appends ("+203 chars, 4
#: lines dropped") is part of the answer and was the first thing the narrower cut removed — the
#: line then reported itself as complete (rule 20: shortened, never silenced). A red pass gets
#: the whole budget; a green one gives 46 columns back, since green lines are only printed when
#: they are slow and the tool name already says most of it.
_TOOL_LINE = 168

#: Instant, deterministic refusals — the harness saying "that call could never work for you", not the
#: box breaking. A scoped role is no longer even *shown* the tools it may not use, so one of these lines
#: means the model invented a name or tried to edit what it never read: the first is a diagnosis, the
#: tenth is wallpaper, and the role's own close line still carries the true count
#: (`godot_cli_audit×7 ✗7 0s`). The JSON plane keeps every event either way — collapsing a human line
#: must never collapse the record.
#:
#: This is `core/circuit.py`'s set, not a second list of the same name. Control and display are asking
#: one question — *is this a decision or a failure?* — and the last time this repo kept two answers to
#: one question, `read-first` was added to the breaker and stayed out of the feed, so every session that
#: hit the read-before-edit gate printed the same red line up to eight times. `unknown-tool` is the
#: display-only addition: nothing can halt on it, but a name the model invented is still wallpaper the
#: third time.
REFUSAL_KINDS = frozenset(CONTROL_REFUSALS) | {"unknown-tool"}

# --------------------------------------------------------------------------- the grid
#
# One vertical axis, shared by every line the lane writes. A terminal is a column machine: if the
# stamp, the marker and the subject all start at the same column, the operator can scan fifteen
# lines in a second and answer "who is on, what did the last one cost". If they do not, they read
# prose. So these are constants, and the emitters below are not allowed to invent their own
# indentation the way `reporter(f"      team: …")` used to.
STAMP_W = 11            # "[12:34:56] "
CHILD = "  "            # a fact *about* the line above: indent two columns past the marker
ROLE_W = 10             # role names column-align on the open line, the live line and the close
#: `RunLog.event`'s own parameter names. A journal keyword that shares one must never be splatted
#: into the call (it raises `got multiple values for …`, which the old code threw away).
#: Our own loggers: the feed attaches to `gamebuilder` at WARNING, and its own debug
#: output must not come back out of the handler as a new line of the run it narrates.
_SELF_LOGGERS = frozenset({"gamebuilder.feed", "gamebuilder.chips"})

_RESERVED_KEYS = frozenset({"text", "head", "reason", "tool", "dur_s", "ok", "kind",
                            "role", "feature", "session", "level", "event"})

RAM_WARN_GIB = 10.0     # the watchdog's critical floor: 10-12 GiB free is this host being healthy,
                        # so the segment appears where memory becomes a problem, not beside it


def _mem_available_gib() -> float:
    """MemAvailable in GiB (-1 when /proc is absent). Cheap enough to sample on every beat."""
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return float(line.split()[1]) / 1048576.0
    except OSError:
        pass
    return -1.0


def _fenced(fn: Callable) -> Callable:
    """Narration is optional; the loop is not. One bad write degrades the feed, never the run."""
    @functools.wraps(fn)
    def guard(self, *args, **kwargs):                            # noqa: ANN001 - pass-through
        try:
            return fn(self, *args, **kwargs)
        except Exception as exc:                                  # noqa: BLE001
            log.debug("factory feed dropped an update", exc_info=True)
            self._fail(exc)
            return None
    return guard


#: The two marks `outcome_row` needs beyond ✓/✗. Module-level because `outcome_row` is imported by
#: `report` and by the autopilot's fallback reporter, neither of which has a `FactoryFeed` to ask —
#: and they are the SAME glyphs the feed uses for a stop and for a note, so the row and the line
#: above it cannot spell one event two ways.
STOP_MARK, NOTE_MARK = "■", "·"


def outcome_row(out, t: Theme | None = None) -> str:
    """One feature's outcome as a row: verdict, seq, sha, cost, title.

    One definition, three readers: the live timeline, the run's summary block, and the
    reporter-only fallback in `Autopilot._line`. When each of them formatted its own version the
    two views of the same feature stopped lining up, and a table whose columns drift is a list.
    Numbers right-aligned (they are compared), title truncated at a fixed column, and a missing
    sha as `—` rather than eight dashes pretending to be a sha.
    """
    t = t or Theme(False)
    # One glyph per kind of ending, and a person's stop is not the box losing.
    # `✗` used to stand for every non-`ok` row, including the feature someone stopped with Ctrl-C —
    # while two lines above it the same feed printed `■ not convening qa: the operator asked the run
    # to stop` and `◻ … the ladder is not asked about a stop a person asked for`. One fact, three
    # marks, one of them an accusation nobody earned (rule 41: a person's stop is not a defect).
    status = str(getattr(out, "status", "") or "")
    if out.ok:
        mark = f"{t.green}✓{t.reset}"
    elif status == "interrupted":
        mark = f"{t.yellow}{STOP_MARK}{t.reset}"
    elif status == "skipped":
        mark = f"{t.muted}{NOTE_MARK}{t.reset}"
    else:
        mark = f"{t.red}✗{t.reset}"
    return (f"{mark} {getattr(out, 'seq', 0):>2}  {t.muted}{(out.sha or '—'):<9}{t.reset}"
            f"{out.turns:>3}t{out.tool_calls:>4}c{out.wall_s:>6.0f}s  "
            f"{truncate_to(out.title, 46)}")


class FactoryFeed:
    """Renders the team's progress. Injected into `GameFactory`/`Autopilot` as `progress`."""

    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    #: one glyph per kind of event, and never two glyphs for two names of the same thing. `▸`
    #: (feature) and `▶` (role) used to sit two pixels apart while meaning different things; the
    #: alphabet now reads at a glance: ◆ feature · ▶ role opens · ✓/✗ verdict · ⚙ tool ·
    #: ! warning · · note · ■ stopped.
    renders_results = True      # the loop may hand the outcome row to this feed to render

    MARK_FEATURE, MARK_ROLE = "◆", "▶"
    MARK_TOOL, MARK_WARN, MARK_NOTE, MARK_STOP = "⚙", "!", "·", "■"

    def __init__(self, theme: Theme | None = None, stream=None, *,
                 enabled: bool | None = None,
                 clock: Callable[[], float] = time.time,
                 heartbeat_s: float = 1.0, quiet_s: float = 25.0, slow_tool_s: float = 8.0,
                 tool_lines: bool = True, width: int | None = None,
                 machine: bool = False,
                 ram_warn_gib: float = RAM_WARN_GIB, wait_ttl_s: float = 5.0,
                 mem_probe: Callable[[], float] = _mem_available_gib,
                 workspace: Any = None, journal: Any = None,
                 runlog: Any = None, input_lane: Any = None):
        self.stream = stream if stream is not None else sys.stdout
        self.enabled = is_tty(self.stream) if enabled is None else bool(enabled)
        self.t = theme or make_theme(self.enabled)
        self.clock = clock
        self.heartbeat_s = max(0.05, float(heartbeat_s))
        self.quiet_s = float(quiet_s)
        self.slow_tool_s = float(slow_tool_s)
        self.tool_lines = bool(tool_lines)
        self.ram_warn_gib = float(ram_warn_gib)
        self.width = int(width) if width else 0        # 0 = measure the terminal we are writing to
        self.mem_probe = mem_probe
        # The agent plane (M-UI-2026): one JSON object per event on stdout, no colour, no CR, so
        # another process can supervise the factory without parsing a human screen.
        self.machine = bool(machine)
        # The live plane (`core/activity.py`): the same events, appended to the project so a *second*
        # process — the cockpit, which may not write what it reports on — can answer "what is it doing
        # right now". Off by passing `journal=False`; a broken journal never reaches this feed's
        # `_fail()`, because narration degradation and a lost panel are not the same outage.
        self.journal = journal
        if journal is None and workspace is not None:
            try:
                from .core.activity import ActivityJournal
                self.journal = ActivityJournal(workspace, clock=clock)
            except Exception:                                   # noqa: BLE001 - a panel, not a fault line
                self.journal = None
        # The file plane (`runlog.RunLog`): the same events, appended to `.gamebuilder/logs/`, so a
        # run nobody watched still leaves a record a person can read at 09:00. Written from `_jr`,
        # which is the one structured choke point — the human `.log` is *rendered* from those
        # records, so there is no second voice and no chance of the file and the screen disagreeing.
        self.runlog = runlog
        # The interactive steer lane (`input_lane.SteerPrompt`): asked, never obeyed — it can only
        # ask the feed to repaint what the operator has typed so far.
        self._input = input_lane
        # ---- volatile state: the beat thread and the agent thread both write, hence _lock
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._live = False
        self._frame = 0
        self._errors = 0
        self._broken = ""
        self._role = ""
        self._title = ""
        self._opened_for = ""         # the role whose session is open; `role_end` may bill only this
        self._fid = ""            # correlation for the run log: which feature a line belongs to
        self._ftitle = ""
        self._turn_cap = 0
        self._limit_s = 0.0
        self._t0 = 0.0
        self._tool = ""
        self._tool_t0 = 0.0
        self._wait = ""                 # why the model has not answered yet (client retry hook)
        self.inbox = None             # SteerInbox, when the CLI has one to show
        self._wait_at = 0.0             # ...and when we were told: a retry reason expires
        self.wait_ttl_s = float(wait_ttl_s)
        self._said = ""                 # last refusal sentence: the outcome row must not echo it
        self._refusals: dict[str, int] = {}   # per role: "tool|kind" → times already on screen
        self._painted = ""              # last volatile line, so an idle beat writes nothing
        self._tool_args: dict[str, Any] = {}   # the in-flight call's own arguments, kept between
                                                # the two events: `tool_end` carries no args, and a
                                                # completion row that lost its file name says less
                                                # than the row that announced it
        self._handler: Any = None       # the logging handler that keeps warnings off the live line
        self._stats: dict[str, Any] = {}
        self._stats_src: Any = None       # callable -> the agent's live stats, pulled per repaint
        self._chars = 0
        self._tools: dict[str, list] = {}
        self._last_beat = 0.0

    # ---------------------------------------------------------------- live journal
    def _tool_args_captured(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._tool_args or {})

    def _jr(self, name: str, **kw: Any) -> None:
        """Tell the live journal, if there is one. A panel is never allowed to be a fault line.

        Deliberately not `@_fenced`: that decorator calls `_fail()`, which would take the terminal
        narration down with it. The journal swallows its own errors; this is the second belt.
        """
        journal = self.journal
        if journal is not None:
            try:
                getattr(journal, name)(**kw)
            except Exception:                                       # noqa: BLE001
                log.debug("live journal dropped an update", exc_info=True)
        self._rl(name, **kw)

    def _rl(self, name: str, **kw: Any) -> None:
        """Append one structured event to the run's log file. Never a fault line, never a traceback.

        Correlation (`session`/`feature`/`role`) is stamped here rather than by each call site, for
        the reason every other cross-cutting field is: call sites forget, and a log line that cannot
        be attributed to a feature is a log line nobody can filter on.

        The reserved-keyword filter is load-bearing, and so is the drop counter. This lane had the
        `got multiple values for keyword argument 'role'` shape twice in the project's history
        (`budget.spend`, `metrics.role`): a keyword collision, a bare `except`, and a ledger that
        silently never moved. A swallowed TypeError here would be "the log quietly stops".
        """
        rl = self.runlog
        if rl is None:
            return
        try:
            with self._lock:
                role, feature = self._role, self._fid
            # The level is not computed here: `runlog.level_for` owns that policy, so every writer of
            # this log tells the truth in the same way and a red pass never arrives as `info`.
            rl.event(name,
                     role=role, feature=feature,
                     tool=str(kw.get("tool", "") or ""),
                     ok=kw.get("ok") if kw.get("ok") is not None else None,
                     kind=str(kw.get("kind", "") or ""),
                     dur_s=kw.get("dur_s") if kw.get("dur_s") is not None else None,
                     text=str(kw.get("text", "") or kw.get("head", "") or kw.get("reason", "") or ""),
                     **{k: v for k, v in kw.items() if k not in _RESERVED_KEYS})
        except Exception as exc:                                   # noqa: BLE001 - a log is not an outage
            try:
                rl.record_drop(exc)
            except Exception:                                      # noqa: BLE001
                pass
            log.debug("run log dropped an event", exc_info=True)

    def attach_runlog(self, runlog: Any) -> None:
        """Start (or redirect) file capture mid-run — used by tests and by a resumed session."""
        self.runlog = runlog

    def attach_input(self, lane: Any) -> None:
        """Tell the feed who is typing, so a committed line does not eat their sentence."""
        self._input = lane

    @_fenced
    def repaint_input(self) -> bool:
        """Repaint the operator's line — the *only* correct way to write that row twice.

        The heartbeat and the prompt share one row, and each used to write it whenever it liked: a
        keystroke appended its character to whatever the beat had last painted, so the row could
        hold a beat tail, a prompt and half a sentence at once. The lane asks instead of writing,
        and the feed — which alone knows what is on the row, how wide the terminal is and how many
        rows the last write took — clears and composes it. Returns False when there is no lane to
        paint for, so a caller with no feed can still echo the character itself.
        """
        lane = self._input
        if lane is None or not self.enabled:
            return False
        with self._lock:
            self._repaint_input_locked()
        return True

    # ------------------------------------------------------------- entry points
    @_fenced
    def line(self, text: str) -> None:
        """Plain chatter with a stamp — usable directly as the loop's `reporter`."""
        # `_commit` mirrors the committed line into the journal and the run log once. Recording it
        # again as a `note` here put every reported sentence in the file twice, in two wordings — the
        # same "one voice per fact" rule, violated on the file plane rather than the terminal one.
        self._commit(text)

    def sink(self, outer: Callable[[Any], None] | None = None) -> Callable[[Any], None]:
        """An `on_event` handler for the role's agent: render here, then chain whatever was there.

        Mirrors `core.autopilot.Progress.sink` rather than inheriting it, so the UI lane keeps
        importing nothing from the loop it narrates.
        """
        def on_event(ev) -> None:
            self.event(ev)
            if outer is not None:
                try:
                    outer(ev)
                except Exception:                                 # noqa: BLE001 - UI never kills the loop
                    log.debug("chained event sink raised", exc_info=True)
        return on_event

    @_fenced
    def banner(self, text: str) -> None:
        self._commit(text, stamp=False)

    @_fenced
    def feature(self, seq: int, feature, roles: list[str]) -> None:
        """A new feature starts: say which, and who is on it."""
        self.stop_role()
        t = self.t
        # The journal goes first and reads defensively: the panel's whole idea of what is running
        # comes from this record, so a malformed feature object may not cost the durable line while
        # it costs the coloured one. (`title` on something that is not a Feature used to raise here,
        # take the JSON plane and the journal down with it, and leave the cockpit mid-sentence.)
        fid = str(getattr(feature, "id", "") or (feature.get("id") if isinstance(feature, dict)
                                                 else "") or "?")
        title = str(getattr(feature, "title", "")
                    or (feature.get("title") if isinstance(feature, dict) else "") or "?")
        self._jr("feature", seq=seq, feature_id=fid, title=title, team=list(roles))
        with self._lock:
            self._fid, self._ftitle = fid, title
        self._emit_json({"ev": "feature", "seq": seq, "feature": fid, "title": title,
                         "team": list(roles)})
        self._commit(f"{self.MARK_FEATURE} {t.bold}feature {seq}{t.reset} {t.muted}·{t.reset} "
                     f"{truncate_to(title, 56)} {t.muted}[{fid}]{t.reset}")
        self._commit(f"{CHILD}{t.muted}team: {' → '.join(roles)}{t.reset}")

    @_fenced
    def watch_inbox(self, inbox: Any) -> None:
        """Show what the operator has queued but the loop has not heard yet.

        Pending input is *state*, and it belongs on the line that answers "is it stuck?": an
        operator who typed something needs to know whether the run has it, is about to take it at
        the next seam, or is not listening at all. Cheap by contract — the inbox caches on
        (size, mtime), so this is a stat() per paint, not a read.
        """
        self.inbox = inbox

    def _queued_notes(self) -> int:
        inbox = getattr(self, "inbox", None)
        if inbox is None:
            return 0
        try:
            return len(inbox.pending())
        except Exception:                                   # noqa: BLE001 - a screen is not a failure
            return 0

    def waiting(self, reason: str) -> None:
        """The client is retrying the endpoint: put the *reason* on the live line.

        A role session sitting silent for 20 seconds has two very different explanations — the
        model is thinking, or the server is refusing and the client is backing off. Only one of
        them was on screen before; the other existed as a `log.warning` nobody read until the run
        had already wasted four minutes.
        """
        with self._lock:
            self._wait = " ".join((reason or "").split())[:64]
            self._wait_at = self.clock()
        self._paint()
    @_fenced
    def role_start(self, role: str, title: str = "", *, turns: int = 0, limit_s: float = 0.0,
                   stats: dict[str, Any] | None = None) -> None:
        """Open the volatile region for one role session."""
        self.stop_role()
        now = self.clock()
        with self._lock:
            self._role, self._title = role, title
            self._tool_args = {}
            self._turn_cap, self._limit_s = int(turns), float(limit_s)
            # A dict taken at role start is a fact about the moment *before* the role started, drawn
            # as the present — which is how a role that had run eleven turns kept reading `turn 0/18`.
            # Lanes hand over a callable and the number is read when the line is painted.
            self._stats_src = stats if callable(stats) else None
            self._stats = stats if isinstance(stats, dict) else {}
            self._t0, self._tool, self._tool_t0, self._chars = now, "", 0.0, 0
            self._opened_for = role          # what `role_end` is allowed to bill, and only this role
            self._tools, self._last_beat = {}, now
            self._refusals = {}
        t = self.t
        # the budget is metadata about the role, so it recedes and gets a separator: without one
        # a truncated task ran straight into "≤8 turns" and read as part of the task
        budget = f" {t.muted}·{t.reset} ≤{turns} turns" if turns else ""
        if limit_s:
            budget += f" {t.muted}·{t.reset} {human_dur(limit_s)}"
        self._emit_json({"ev": "role_start", "role": role, "title": title, "turns": int(turns),
                        "budget_s": round(float(limit_s), 1)})
        self._jr("role_started", role=role, title=title, turns=int(turns), limit_s=float(limit_s))
        # the role column is fixed on all three of its lines (open / live / close), so following one
        # role through a feature is a vertical scan, not a search
        self._commit(f"{self.MARK_ROLE} {t.bold}{pad(role, ROLE_W)}{t.reset}"
                     f"{t.muted}{truncate_to(title, 46)}{t.reset}{budget}")
        self._start_beat()

    @_fenced
    def role_end(self, role: str, *, turns: int = 0, tool_calls: int = 0, note: str = "",
                 ok: bool = True, verify: str = "") -> None:
        """Close the volatile region and print the role's own numbers, timed.

        **Own numbers, or none.** The wall and the tool tally belong to the session that
        `role_start` opened, and the close used to read them off the feed whatever had opened them.
        In the 2026-12-06 run the engineer's session ran eight minutes and then every crashed role of
        the next six features closed as `✗ qa 0t 0c 8m10s godot_cli_new_project ✓ 0s · …` — a
        ten-line obituary for sessions that never began, billing each of them the *engineer's* tool
        tally and the wall clock of a session that had ended minutes earlier. The ledger said
        `wall_s: 0.01` on the same run, so the two planes answered "did QA run?" differently on the
        same screen (AGENTS rule 15: an un-run measurement is not a measurement that found nothing).
        """
        with self._lock:
            opened = self._opened_for == str(role) and bool(self._t0)
            elapsed = (self.clock() - self._t0) if opened else 0.0
            tally = self._tally_locked() if opened else ""
        self._end_beat()
        t = self.t
        mark = f"{t.green}✓{t.reset}" if ok else f"{t.red}✗{t.reset}"
        # the numbers first, in the columns they always occupy; the prose last, where a long
        # sentence cannot push the measurement off the screen
        bits = [f"{mark} {pad(f'{t.bold}{role}{t.reset}', ROLE_W)}",
                f"{t.muted}{turns}t {tool_calls}c {human_dur(elapsed)}{t.reset}"]
        if not opened:
            # Said, rather than left for the reader to infer from a suspicious `0t 0c`: a session that
            # never opened is a different fact from one that opened and did nothing, and the loop's
            # own crash path lands here (the brief raised before `role_start` could run).
            bits.append(f"{t.yellow}· session never opened{t.reset}")
        if tally:
            bits.append(f"{t.muted}{tally}{t.reset}")
        if verify:
            # Head *and* tail, with the gap in words: a verify verdict ends in the thing it decided,
            # and a head cut turned `… 0 failed RED` into nothing.
            bits.append(f"{t.muted}· {diag.clip(' '.join(verify.split()), 60)}{t.reset}")
        if note:
            # The note is the sentence the operator reads to learn whether the feature exists
            # (`… nothing was written, so this feature is NOT implemented`), and it used to be taken
            # with `truncate_to(..., 80)` — a bare `…` that cut the verdict off the end, which is
            # exactly what AGENTS rule 20 forbids: shortened, never silenced. `diag.clip` keeps both
            # ends and says how much went missing.
            bits.append(f"{t.yellow}· {diag.clip(' '.join(note.split()), 80)}{t.reset}")
        self._commit(" ".join(bits))
        self._emit_json({"ev": "role_end", "role": role, "ok": bool(ok), "turns": int(turns),
                        "tool_calls": int(tool_calls), "wall_s": round(float(elapsed), 2),
                        "opened": bool(opened),
                        "verify": diag.clip(verify, 200), "note": diag.clip(note, 200)})
        self._jr("role_closed", role=role, ok=bool(ok), turns=int(turns),
                 tool_calls=int(tool_calls), wall_s=float(elapsed), note=note, verify=verify)
        with self._lock:
            self._role, self._tool, self._stats = "", "", {}
            self._stats_src = None
            self._opened_for = ""            # the next `role_end` is a different session or none

    @_fenced
    def role_skipped(self, role: str, reason: str) -> None:
        t = self.t
        self._commit(f"{t.muted}{self.MARK_NOTE} {pad(role, ROLE_W)}"
                     f"{truncate_to(reason, 90)}{t.reset}")
        self._jr("role_skipped", role=role, reason=reason)

    @_fenced
    def event(self, ev) -> None:
        """The agent's `on_event` sink. Chain anything already installed behind this call."""
        if not self._live or self._broken:
            return
        kind = ev.kind
        if kind == "tool_start":
            with self._lock:
                self._tool, self._tool_t0 = ev.tool_name, self.clock()
                self._tool_args = getattr(ev, "args", None) or {}
            self._paint()
            heavy = ev.tool_name.startswith(HEAVY_PREFIXES)
            # The pre-call row carries an *expectation* (from the tool's name — nothing on this box
            # knows yet); the completion row carries the seat's own measured answer.
            self._jr("tool_started", tool=ev.tool_name, args=getattr(ev, "args", None) or {},
                     expect_device_pass=heavy)
            if self.tool_lines and not self.enabled and heavy:
                # An engine pass is minutes long: on a pipe it says so the moment it starts, rather
                # than waiting for the heartbeat to notice. Cheap tools stay silent.
                self._commit(f"{CHILD}{self.MARK_TOOL} {self.t.blue}starting "
                             f"{ev.tool_name}…{self.t.reset}")
        elif kind == "tool_end":
            dur = float(getattr(ev, "dur", 0.0) or 0.0)
            ok = bool(getattr(ev, "ok", True))
            # Three audiences, one truth. The screen gets a short line (it is 80 columns wide and
            # a wall of text pushes the feature row off it); the JSON plane and the journal get
            # what the tool actually said. They used to share one 110-character head cut, and a
            # Godot verdict prints its tally first and the failing assertion further down — so the
            # one line that named the red test reached nobody, for 26 hours, on all three.
            # Summarise the tool's own lines *then* flatten: an engine verdict is multi-line, and
            # collapsing first would hand the line picker one long paragraph to cut anywhere.
            raw = getattr(ev, "text", "") or ""
            # The screen budget and the display budget are the same number on purpose, and a red
            # pass gets the wider one: this is the line that explains a feature, and the accounting
            # that follows it ("+203 chars, 4 lines dropped") is part of the answer. Cutting the
            # accounting off — which is what the old fixed 110 did, because `summarize` reserved 24
            # characters for a 30-character sentence — hid how much of the engine's verdict the
            # operator was not being shown (rule 20: shortened, never silenced).
            head = diag.summarize(raw, _TOOL_LINE if not ok else _TOOL_LINE - 46)
            said = " ".join(raw.split())
            # `godot_cli_test: 12 passed` under a line that already says `⚙ godot_cli_test` is the
            # same word twice on one line; keep the part that is not already on screen
            if head.lower().startswith(ev.tool_name.lower().replace("_cli_", ":").split(":")[0][:6]):
                _, _, tail = head.partition(":")
                if tail.strip():
                    head = tail.strip()
            chip_text = chips.chip(ev.tool_name, ok=ok, kind=getattr(ev, "reason", "") or "",
                                   head=head, data=getattr(ev, "data", None) or {})
            self._emit_json({"ev": "tool", "role": self._role, "tool": ev.tool_name, "ok": ok,
                            "kind": getattr(ev, "reason", "") or "", "dur_s": round(dur, 3),
                            "head": head, "text": diag.clip(said, _TOOL_TEXT_BUDGET),
                            "chip": chip_text})
            # `box_pass` is what the one device gate recorded around this call — `False` included,
            # which is the difference between "it never touched the GB10" and "nobody looked". The
            # feed used to log a heavy pass from `HEAVY_PREFIXES` and journalled `godot_cli_status`
            # (an offline read) as holding the GPU; the name prefix now only decides whether a line
            # worth printing *may* have arrived, never what the record claims.
            self._jr("tool_finished", tool=ev.tool_name, ok=ok, dur_s=dur,
                     kind=str(getattr(ev, "reason", "") or ""), head=head, chip=chip_text,
                     text=said, args=self._tool_args_captured(),
                     box_pass=(getattr(ev, "metrics", None) or {}).get("box_pass"))
            with self._lock:
                row = self._tools.setdefault(ev.tool_name, [0, 0, 0.0])
                row[0] += 1
                row[1] += 0 if ok else 1
                row[2] += dur
                self._tool = ""
                heavy = ev.tool_name.startswith(HEAVY_PREFIXES)
            if (getattr(ev, "metrics", None) or {}).get("box_pass") is True:
                heavy = True                       # the gate said so; the prefix does not get a vote
            quiet = False
            if not ok:
                kind = str(getattr(ev, "reason", "") or "")
                if kind in REFUSAL_KINDS:
                    # one line per (tool, kind) per role, however many times it is attempted
                    key = f"{ev.tool_name}|{kind}"
                    with self._lock:
                        self._refusals[key] = self._refusals.get(key, 0) + 1
                        quiet = self._refusals[key] > 1
            if self.tool_lines and not quiet and (not ok or dur >= self.slow_tool_s or heavy):
                t = self.t
                mark = f"{t.green}✓{t.reset}" if ok else f"{t.red}✗{t.reset}"
                why = "" if ok else f" {t.red}[{getattr(ev, 'reason', '') or 'failed'}]{t.reset}"
                # the duration is right-aligned in a fixed column: six tool lines then read as a
                # bill, and the eye goes straight to the expensive one
                # 110, not 70: this is the line that explains a failed pass, and the 40 characters
                # it used to get were the tally plus the first letters of the thing that mattered.
                # Debugging outranks the column layout; the volatile row is unaffected.
                self._commit(f"{CHILD}{mark} {t.muted}{self.MARK_TOOL} "
                             f"{ev.tool_name:<28}{dur:>6.1f}s{t.reset}{why} "
                             f"{t.muted}{truncate_to(head, _TOOL_LINE)}{t.reset}")
            self._paint()
        elif kind in ("delta", "reasoning"):
            with self._lock:
                self._chars += len(ev.text or "")
        elif kind == "halt":
            self._commit(f"{CHILD}{self.t.red}{self.MARK_STOP} halted: "
                         f"{truncate_to(ev.text, 96)}{self.t.reset}")
        elif kind == "note":
            self._commit(f"{CHILD}{self.t.yellow}{self.MARK_NOTE} "
                         f"{truncate_to(ev.text, 100)}{self.t.reset}")

    @_fenced
    def quality(self, score) -> None:
        self._emit_json({"ev": "quality", "bar": getattr(score, "bar", ""),
                        "score": getattr(score, "score", 0),
                        "possible": getattr(score, "possible", 0),
                        "breaches": list(getattr(score, "breaches", []) or []),
                        "notes": list(getattr(score, "notes", []) or []),
                        "ok": bool(getattr(score, "ok", True))})
        self._jr("quality", bar=str(getattr(score, "bar", "")),
                 score=int(getattr(score, "score", 0) or 0),
                 possible=int(getattr(score, "possible", 0) or 0),
                 breaches=list(getattr(score, "breaches", []) or []),
                 ok=bool(getattr(score, "ok", True)))
        t = self.t
        breaches = list(getattr(score, "breaches", []) or [])
        ok = bool(getattr(score, "ok", True))
        mark = f"{t.green}✓{t.reset}" if ok else f"{t.red}✗{t.reset}"
        self._commit(f"{CHILD}{mark} {t.muted}quality {str(getattr(score, 'bar', '')):<6} "
                     f"{getattr(score, 'score', 0)}/{getattr(score, 'possible', 0)}{t.reset}"
                     + (f" {t.yellow}{len(breaches)} gate(s) unmet{t.reset}"
                        f" {t.muted}{'; '.join(str(b)[:38] for b in breaches[:3])}{t.reset}"
                        if breaches else ""))
        if getattr(score, "notes", None) and not ok:
            # the score is the verdict, the breaches are the reason: the reason gets its own line
            # rather than being squeezed into the tally where it becomes unreadable
            self._commit(f"{CHILD}{t.muted}  fix: "
                         f"{truncate_to('; '.join(str(n) for n in list(score.notes)[:3]), 100)}"
                         f"{t.reset}")

    @_fenced
    def result(self, out) -> None:
        """One feature's outcome as a row of a table, with the reason beneath it.

        Used to be one long ragged line: `[  1] FAIL <title> -------- 0t 0c 0s <error> (flags)`,
        where the sha placeholder was eight dashes, the columns drifted with every title length,
        and a long error pushed the whole row past the terminal. Numbers belong in columns; a
        sentence does not.
        """
        t = self.t
        self._emit_json({"ev": "result", "seq": out.seq, "ok": bool(out.ok),
                        "status": out.status, "sha": out.sha, "title": out.title,
                        "error": out.error, "wall_s": round(float(out.wall_s), 1)})
        self._jr("result", ok=bool(out.ok), status=out.status, sha=out.sha, title=out.title,
                 error=out.error)
        self._commit(outcome_row(out, t))
        # "done" is not a reason. The detail line explains a feature that did not ship; on a
        # released one only the flags (skipped roles, unmet AAA gates) are worth the row.
        why = " ".join(((out.error if not out.ok else "") or
                        (out.status if not out.ok else "")).split())
        # `refused()` has usually already said this sentence out loud one line above; printing it
        # twice in the same second is not emphasis, it is the second line that makes the operator
        # wonder whether the two copies mean different things.
        if why and self._said and (why.lower() in self._said or self._said in why.lower()):
            why = ""
        if why or out.flags:
            detail = (why + ("  " if why else "") + ("; ".join(out.flags) if out.flags else ""))
            self._commit(f"{CHILD}  {t.muted}↳ {truncate_to(detail, 104)}{t.reset}")
        if out.pushed:
            self._commit(f"{CHILD}  {t.muted}↳ pushed {out.pushed}{t.reset}")

    @_fenced
    def released(self, sha: str, pushed: str = "") -> None:
        t = self.t
        self._emit_json({"ev": "released", "sha": sha, "pushed": pushed})
        self._jr("released", sha=sha, pushed=pushed)
        self._commit(f"{t.green}✓{t.reset} {t.bold}released{t.reset} "
                     f"{t.muted}{(sha or '')[:9]}{t.reset}" + (f" → {pushed}" if pushed else ""))

    @_fenced
    def refused(self, status: str, error: str) -> None:
        t = self.t
        self._emit_json({"ev": "refused", "status": status or "unverified",
                        "error": " ".join((error or "").split())[:300]})
        self._jr("note", text=f"{status or 'unverified'} — "
                              f"{' '.join((error or '').split())[:180]}", kind="refused")
        self._said = " ".join((error or "").split()).lower()
        self._commit(f"{t.red}✗{t.reset} {t.bold}{status or 'unverified'}{t.reset} "
                     f"{t.muted}{truncate_to(' '.join((error or '').split()), 96)}{t.reset}")

    @_fenced
    def steered(self, kind: str, text: str, *, to: str = "", author: str = "",
                via: str = "") -> None:
        """The loop heard the operator. Said once, with who sent it and who received it.

        Delivery is the fact worth printing — not the posting, which the shell already echoed. A
        note that was never delivered stays invisible here and shows up in `steer --list` as
        pending, which is the difference between "it ignored me" and "nobody was listening yet".
        """
        t = self.t
        self._emit_json({"ev": "steer", "kind": kind, "text": (text or "")[:240],
                        "to": to, "author": author, "via": via})
        self._jr("steered", kind=kind, text=text, to=to)
        label = {"note": "operator", "feature": "new feature", "skip": "skip",
                 "extend": "turn credit", "stop": "wind down"}.get(kind, kind)
        who = f"{author} · " if author else ""
        self._commit(f"{t.cyan}←{t.reset} {t.bold}{label}{t.reset} "
                     f"{t.muted}{who}→ {to or 'whoever is next'}{t.reset} "
                     f"{truncate_to(' '.join((text or '').split()), 92)}")

    @_fenced
    def stopped(self, reason: str) -> None:
        self._emit_json({"ev": "stopped", "reason": reason})
        self._jr("stopped", reason=reason)
        self._commit(f"{self.t.yellow}{self.MARK_STOP} {reason}{self.t.reset}")

    @_fenced
    def warning(self, text: str) -> None:
        """A host/client warning, on the grid and fenced by the live line.

        These used to escape to `logging`'s last-resort handler, which wrote straight to stderr
        between repaints — so a retry notice arrived glued to the end of the volatile line, in no
        column, with no clock, and the two writes fought each other on screen. One writer per
        line is not a style rule, it is the reason the line is readable.
        """
        self._commit(f"{self.MARK_WARN} {self.t.yellow}{truncate_to(text, 100)}{self.t.reset}")
        self._jr("note", text=text, kind="warning")

    # ------------------------------------------------- the other writers on this terminal
    def attach(self, name: str = "gamebuilder", level: int = logging.WARNING) -> None:
        """Own the screen for the duration of the run: warnings and retry reasons come here.

        Two writers, one line, is the whole bug class this fixes. `log.warning` fell through to
        logging's last-resort handler and landed between repaints — so a retry notice appeared
        glued to the tail of the volatile line, in no column and with no clock — and the reason
        the model had not answered existed only in a line nobody read.
        """
        if self._handler is None:
            self._attach_logging(name, level)
        from .llm.client import attach_wait_hook
        attach_wait_hook(self.waiting)
        # From this instant the feed is the only thing that may write a warning to the terminal;
        # `diag`'s fallback stderr handler stands down (see `diag.ui_listening`).
        from .util import diag
        diag.ui_listening(1)

    def detach(self) -> None:
        from .util import diag as _diag
        _diag.ui_listening(-1)
        self._detach_logging()
        try:
            from .llm.client import detach_wait_hook
            detach_wait_hook(self.waiting)
        except Exception:                                       # noqa: BLE001 - nothing to unwind onto
            pass

    def _attach_logging(self, name: str = "gamebuilder", level: int = logging.WARNING) -> None:
        if self._handler is not None:
            return
        feed = self

        class _FeedHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:            # noqa: ANN001
                try:
                    if record.name in _SELF_LOGGERS:                 # never echo our own chatter back
                        return
                    feed.warning(self.format(record))
                except Exception:                                       # noqa: BLE001
                    pass

        h = _FeedHandler(level=level)
        h.setFormatter(logging.Formatter("%(message)s"))
        lg = logging.getLogger(name)
        lg.addHandler(h)
        lg.setLevel(min(lg.level or level, level) if lg.level in (0, logging.NOTSET) else lg.level)
        self._handler, self._handler_logger = h, lg

    def _detach_logging(self) -> None:
        try:
            if self._handler is not None:
                self._handler_logger.removeHandler(self._handler)
                self._handler.close()
        except Exception:                                           # noqa: BLE001
            log.debug("log handler detach failed", exc_info=True)
        finally:
            self._handler = None

    def _emit_json(self, record: dict[str, Any]) -> None:
        """The machine-readable twin of a feed line — one JSON object per line, nothing else.

        A supervising agent should not have to strip colour or guess at a spinner to answer "did
        feature 7 ship, and on what evidence". Off unless `GB_OUTPUT=json`/`--json-lines`, because
        the human plane must not become someone else's parser input by accident.
        """
        if not self.machine:
            return
        try:
            rec = {"ts": round(float(self.clock()), 3), **record}
            self.stream.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            self.stream.flush()
        except Exception:                                       # noqa: BLE001 - the loop outranks the plane
            log.debug("machine plane write failed", exc_info=True)

    # ------------------------------------------------------------- heartbeat
    def _start_beat(self) -> None:
        with self._lock:
            self._live = True
            self._paint_locked()
        if self._thread is None and not self._broken:
            self._stop.clear()
            th = threading.Thread(target=self._beat, name="gb-feed", daemon=True)
            self._thread = th
            th.start()

    def _end_beat(self) -> None:
        self._stop.set()
        th, self._thread = self._thread, None
        if th is not None and th is not threading.current_thread():
            th.join(timeout=2.0)
        with self._lock:
            if self._live:
                self._painted = ""
                if self.enabled and not self._broken:
                    # Through the one clear that knows how many rows the region took: a beat that
                    # wrapped left its first row behind at the end of every role, which is where an
                    # operator looks last and remembers longest.
                    self._clear_volatile_locked()
                self._live = False              # the beat is over; nothing here will repaint again

    def stop_role(self) -> None:
        """Idempotent. The loop calls it from `finally`, so a dead role cannot leak a spinner."""
        try:
            self._end_beat()
        except Exception as exc:                                  # noqa: BLE001
            log.debug("feed stop failed", exc_info=True)
            self._fail(exc)

    def _beat(self) -> None:
        while not self._stop.wait(self.heartbeat_s):
            try:
                self.beat()
            except Exception as exc:                              # noqa: BLE001 - keep the thread alive
                log.debug("feed beat failed", exc_info=True)
                self._fail(exc)
                return

    def beat(self, now: float | None = None) -> None:
        """One repaint (TTY) or one throttled proof-of-life line (pipe). Split out so tests can
        drive the timing instead of sleeping on a wall clock."""
        now = self.clock() if now is None else float(now)
        with self._lock:
            stats = self._stats_now_locked()
            wait, wait_at, chars, role = self._wait, self._wait_at, self._chars, self._role
        # The live journal beats on both planes — a factory run under `| tee` in the background is
        # exactly the case where somebody is watching the cockpit instead of the terminal, and a
        # beat that only exists on a TTY would leave that panel claiming the loop went quiet.
        if role:
            self._beat_stats(now, stats, chars, wait, wait_at, role)
        with self._lock:
            if not self._live or self._broken:
                return
            if self.enabled:
                self._frame = (self._frame + 1) % len(self.FRAMES)
                self._paint_locked()
                return
            if self.quiet_s > 0 and now - self._last_beat >= self.quiet_s:
                self._last_beat = now
                text = self._live_text_locked(stamp=True, width=self._fit_width())
                if text:
                    self.stream.write(f"  {self.t.muted}.. {text}{self.t.reset}\n")
                    self.stream.flush()

    # ------------------------------------------------------------------ paint
    def _commit(self, text: str, stamp: bool = True) -> None:
        # The journal mirrors the human plane even when the human plane is silent (`--json-lines`
        # keeps stdout machine-clean; the panel still has to say what the team is doing).
        self._jr("line", text=text, role=self._role)
        if self.machine:
            return                       # the human plane stays silent; the JSONL plane is stdout
        with self._lock:
            if self._broken:
                return
            # Clear the line whenever it is *ours*, which is true before the first role as well:
            # the design, backlog and checkpoint lines all land before `_live` turns on, and the
            # input lane has already painted its prompt by then — so the clear used to be skipped
            # for exactly the lines that appeared under the prompt.
            if self.enabled and (self._live or self._lane_is_open()):
                self._clear_volatile_locked()
            t = self.t
            body = text if not stamp else f"{t.muted}[{self._stamp(self.clock())}]{t.reset} {text}"
            self.stream.write(body.rstrip("\n") + "\n")
            if self.enabled and self._live:
                self._paint_locked()
            self._repaint_input_locked()
            self.stream.flush()

    def _lane_is_open(self) -> bool:
        """Is somebody able to type? Then the last line belongs to their prompt."""
        lane = self._input
        try:
            return bool(lane is not None and lane.active)
        except Exception:                                          # noqa: BLE001
            return False

    def _typing_locked(self) -> bool:
        """True when the operator has a half-finished sentence on the volatile line.

        `typing()` when the lane has it (a bare prompt must not silence the heartbeat); the older
        `redraw()`-non-empty question as the fallback for lanes that predate the distinction.
        """
        lane = self._input
        try:
            if lane is None or not lane.active:
                return False
            typer = getattr(lane, "typing", None)
            return bool(typer()) if callable(typer) else bool(lane.redraw())
        except Exception:                                          # noqa: BLE001
            return False

    def _repaint_input_locked(self) -> None:
        """After a committed line, put the prompt and the typed-so-far text back on the last line."""
        lane = self._input
        if lane is None or not self.enabled:
            return
        try:
            tail = lane.redraw()
        except Exception:                                          # noqa: BLE001
            return
        if not tail:
            return
        # Two writes share one row — the heartbeat and the operator's prompt — and the second one
        # used to be written without clearing: whatever stuck out past the prompt's end was the tail
        # of the heartbeat that was there before it. It also used not to be measured, so a long typed
        # sentence wrapped onto a second row and left its first row glued above the next committed
        # line. One row is the contract; the text is fitted to it, keeping the end the cursor sits
        # on, so what a person is typing stays visible instead of becoming litter.
        self._clear_volatile_locked()
        fitted = self._fit_prompt_locked(tail, lane)
        self.stream.write(fitted)
        self.stream.flush()
        self._note_volatile_locked(fitted)

    def _fit_prompt_locked(self, text: str, lane: Any) -> str:
        """Fit the operator's line to one row — prompt in front, the end of their sentence under the
        cursor, and the middle dropped with a mark. Losing the start of a typed sentence is
        recoverable; losing the end, which is where the cursor is, is not.
        """
        width = max(20, self._fit_width())
        if self._visible_len(text) <= width:
            return text
        plain = strip_ansi(str(text))
        prompt = strip_ansi(str(getattr(lane, "prompt", "") or ""))
        head = prompt if plain.startswith(prompt) else ""
        room = max(8, width - len(head) - 1)
        return f"{head}\u2026{plain[len(head) + (len(plain) - len(head) - room):]}"

    # ------------------------------------------------------- the volatile region
    #: How many terminal rows the last volatile write covered. 1 is the common case, not a promise.
    _volatile_rows = 1

    @staticmethod
    def _visible_len(text: str) -> int:
        """Printable characters, escapes excluded — what a row is actually made of."""
        return display_width(str(text or ""))

    def _note_volatile_locked(self, text: str) -> None:
        """Remember how many rows this volatile write will have taken, so the next clear covers them."""
        width = max(20, self._fit_width())
        self._volatile_rows = max(1, -(-self._visible_len(text) // width))

    def _clear_volatile_locked(self) -> None:
        """Erase the volatile region — **every row** the last volatile write used.

        One `\r\x1b[2K` clears one row, and the painter used to assume that was the whole region.
        It is not: a heartbeat or a prompt that wrapped onto a second row left its first row glued
        above whatever the feed committed next, and nothing else on the screen could remove it. The
        2026-12-05 run's terminal ended up with
        `[19:07 the table does not know: designer) — said, not folded in` — half of a `cycle` row
        welded onto a timestamp — printed by no lane at all. A volatile region that can leak is a
        region that lies about what is on the screen, so the clear walks the rows upward and then
        erases to the bottom of the screen, which is all of it: nothing is ever written below.
        """
        rows = max(1, int(self._volatile_rows or 1))
        self.stream.write("\r\x1b[2K")
        if rows > 1:
            self.stream.write("\x1b[1A\x1b[2K" * (rows - 1))
            self.stream.write(f"\x1b[{rows - 1}B")
        self.stream.write("\x1b[J")
        self._volatile_rows = 1

    def _paint(self) -> None:
        with self._lock:
            self._paint_locked()

    def _fit_width(self) -> int:
        return self.width or max(term_width(stream=self.stream) - 1, 20)

    def _paint_locked(self) -> None:
        if not self.enabled or not self._live or self._broken:
            return
        if self._typing_locked():
            # The operator has a half-finished sentence on this line. The heartbeat can wait a few
            # seconds; overwriting their input cannot be un-done, and a repaint that eats what they
            # typed is the reason "just type into it" is usually a bad idea.
            return
        text = self._live_text_locked(stamp=True, frame=True, width=self._fit_width())
        if not text:
            return
        if text == self._painted:
            # the spinner's phase alone is not news: rewriting identical bytes twice a second is
            # flicker, and a repaint the operator cannot distinguish from the last one is a write
            # that buys nothing
            return
        self._painted = text
        # trailing reset: truncation can drop the closing escape, and a leaked colour outlives
        # this line — the next committed line would inherit it.
        self._clear_volatile_locked()
        self.stream.write(text + self.t.reset)
        self.stream.flush()
        self._note_volatile_locked(text + self.t.reset)

    #: How often the volatile beat may become a *record*. The heartbeat is a repaint, and the run
    #: log has no use for one row every half second: `Workspace/snake_03122026`'s log was 4761 lines
    #: of which 4191 were `stats` — 88% of the file saying *still here*, pushing the two hundred
    #: tool calls that explain the feature off the page and writing to the disk on a box that has no
    #: room for it. A row lands when something material moved (turns, tokens past a coarse step, the
    #: queue, a wait), and otherwise at most once per `stats_min_gap_s` as proof of life.
    stats_min_gap_s = 5.0
    stats_token_step = 1000

    def _beat_stats(self, now: float, stats: dict[str, Any], chars: int,
                    wait: str, wait_at: float, role: str) -> None:
        """Journal the beat — but only when it says something new, or slowly enough to be a pulse."""
        row = {"turns": int(stats.get("turns", 0) or 0),
               "tokens": int(stats.get("prompt_tokens", 0) or 0)
               + int(stats.get("completion_tokens", 0) or 0),
               "chars": int(chars), "queued": self._queued_notes(),
               "waiting": wait if (now - wait_at) <= self.wait_ttl_s else "",
               "wait_at": wait_at}
        # Chars stream a few at a time and would move the fingerprint on every repaint; quantise the
        # volatile half so "the model is still typing" is a pulse, not a new fact.
        fingerprint = (row["turns"], row["tokens"] // max(1, int(self.stats_token_step)),
                       row["queued"], row["waiting"], role, self._tool)
        gap = now - float(getattr(self, "_stats_jr_at", 0.0) or 0.0)
        if fingerprint == getattr(self, "_stats_jr_fp", None) and gap < self.stats_min_gap_s:
            return
        self._stats_jr_fp, self._stats_jr_at = fingerprint, now
        self._jr("stats", **row)

    def _stats_now_locked(self) -> dict[str, Any]:
        """The running session's stats, read at paint time (a snapshot is not the present tense)."""
        src = self._stats_src
        if src is None:
            return self._stats or {}
        try:
            got = src()
        except Exception:                       # noqa: BLE001 - the feed is a sink, never a fault line
            return self._stats or {}
        return got if isinstance(got, dict) else {}

    def _segments_locked(self) -> list[tuple[int, str]]:
        """The volatile line as (droppability, text) segments — 0 is never dropped.

        A line that truncates mid-way is worse than no line at all: the operator reads half a
        sentence, and the one fact that mattered — which tool has the box — is the bit that fell
        off the end. So expendable segments are dropped whole, and only then is anything cut.

        Order is by *news value*: what is happening, then what it has cost. RAM is last and
        conditional — a healthy number shown every second is wallpaper, and the operator stops
        reading the whole line because of one segment that never changes.
        """
        t, now = self.t, self.clock()
        segs: list[tuple[int, str]] = []
        if self._title:
            # droppable, and therefore last in reading priority but first in the line: on a wide
            # terminal the task explains the tool, in a narrow one the tool survives and this goes
            segs.append((60, f"{t.muted}{truncate_to(self._title, 40)}{t.reset}"))
        if self._tool:
            span = f" {now - self._tool_t0:.0f}s" if self._tool_t0 else ""
            segs.append((0, f"{t.blue}{self.MARK_TOOL} {self._tool}{t.reset}"
                            f"{t.muted}{span}{t.reset}"))
        elif self._wait and (now - self._wait_at) <= self.wait_ttl_s:
            # `retry 4/4 in 7s` painted for the next two minutes is a fact about thirty seconds ago
            # pretending to be the present: it answers "is it hung?" confidently, and wrongly. Once
            # the back-off is spent the request is simply in flight again, and the line says that.
            segs.append((0, f"{t.yellow}↻ {self._wait}{t.reset}"))
        elif self._chars:
            segs.append((0, f"{t.grey}writing {self._chars:,} chars{t.reset}"))
        else:
            segs.append((0, f"{t.muted}waiting on the model…{t.reset}"))
        queued = self._queued_notes()
        if queued:
            # ahead of the cost segments: "heard, and waiting" is the news; the
            # elapsed clock underneath it is not
            segs.append((20, f"{t.cyan}⌨ {queued} queued{t.reset}"))
        stats = self._stats_now_locked()
        turns = int(stats.get("turns", 0) or 0)
        # `turn 7` with no ceiling is the truth: the loop has no turn cap unless someone asked for
        # one, and a `/18` on the end would be a budget that does not exist
        if turns or self._turn_cap:
            segs.append((30, f"{t.muted}turn {turns}"
                            f"{('/' + str(self._turn_cap)) if self._turn_cap else ''}{t.reset}"))
        tok = int(stats.get("prompt_tokens", 0) or 0) + int(stats.get("completion_tokens", 0) or 0)
        if tok:
            segs.append((40, f"{t.muted}{tok:,} tok{t.reset}"))
        elapsed = now - self._t0
        segs.append((0, f"{t.muted}{human_dur(elapsed)}"
                        f"{('/' + human_dur(self._limit_s)) if self._limit_s else ''}{t.reset}"))
        ram = self.mem_probe()
        if 0 <= ram < self.ram_warn_gib:
            # the AGENTS.md host floor is 10-12 GiB: above it the number is the absence of a
            # problem, and the absence of a problem does not get to occupy the line
            colour = t.red if ram < max(self.ram_warn_gib - 4.0, 0.0) else t.yellow
            segs.append((50, f"{colour}ram {ram:.1f}Gi{t.reset}"))
        return segs

    def _live_text_locked(self, stamp: bool = False, frame: bool = False,
                          width: int = 0) -> str:
        if not self._role:
            return ""
        t = self.t
        # the volatile line opens in the same stamp column as every committed line, so the screen
        # is one grid — the repaint must not sit two columns left of the timeline above it
        pre = f"{t.muted}[{self._stamp(self.clock())}]{t.reset} " if stamp else ""
        if frame:
            pre += f"{t.cyan}{self.FRAMES[self._frame]}{t.reset} "
        pre += f"{t.bold}{pad(self._role, ROLE_W)}{t.reset} "
        keep = self._segments_locked()
        line = pre + "  ".join(x for _, x in keep)
        if width:
            while display_width(line) > width:
                droppable = [(p, i) for i, (p, _) in enumerate(keep) if p]
                if not droppable:
                    break
                keep.pop(max(droppable)[1])
                line = pre + "  ".join(x for _, x in keep)
            if display_width(line) > width:
                line = truncate_to(line, width)
        return line

    def _tally_locked(self) -> str:
        """`godot_cli_test×2 ✓ · fs_edit×4 ✓` — what the role actually spent its calls on.

        The budget is six distinct tools, and the cut is **not** taken in first-seen order: the
        tools that leave the project different are shown first, then the rest in the order they were
        called. Measured on a live eight-hour run, `✓ engineer 13t 21c 7m00s` listed
        `fs_read×10 · shell_run×3 · fs_edit` and no `fs_write×3` — the writes were seventh by
        first-seen order and fell off the cut, so the one number the operator was reading ("what did
        it change?") was the one number the renderer could not show. A session that read for seven
        minutes and wrote nothing now looks different from one that wrote, which is the distinction
        the whole line exists to make.
        """
        if not self._tools:
            return ""
        t = self.t
        order = list(self._tools.items())
        order.sort(key=lambda kv: (0 if kv[0] in chips.WRITE_TOOLS else 1))   # stable: writes first
        shown = order[:6]
        parts = []
        for name, (n, fails, secs) in shown:
            mark = f"{t.red}✗{fails}{t.reset}" if fails else f"{t.green}✓{t.reset}"
            parts.append(f"{name}{f'×{n}' if n > 1 else ''} {mark}{t.muted} {secs:.0f}s{t.reset}")
        # Six rows is a budget; an uncounted omission is a lie. On the run below the operator read
        # `26c` beside a tally that accounted for nine of those calls — the seventeen that fell off
        # the cut (including `fs_read×14`, the one number that says the session was reading instead
        # of building) left no trace, so the line reported itself as complete. Rule 20: every drop
        # names itself.
        rest = order[6:]
        if rest:
            hidden_calls = sum(int(n or 0) for _, (n, _f, _s) in rest)
            hidden_fails = sum(int(f or 0) for _, (_n, f, _s) in rest)
            said = (f"+{len(rest)} tool{'' if len(rest) == 1 else 's'}, "
                    f"{hidden_calls} call{'' if hidden_calls == 1 else 's'} not shown")
            if hidden_fails:
                said += f", {hidden_fails} failed"
            parts.append(f"{t.muted}[{said}]{t.reset}")
        return " · ".join(parts)

    def _fail(self, exc: BaseException) -> None:
        """Narration is broken: stop painting, say so once, keep the loop running."""
        self._errors += 1
        if self._errors == 1:
            self._broken = f"{type(exc).__name__}: {exc}"
            try:
                sys.stderr.write(f"  [narration off: {type(exc).__name__}: {exc}]\n")
                sys.stderr.flush()
            except Exception:                                     # noqa: BLE001 - nothing left to do
                pass
        self._live = False
        self._stop.set()
        th, self._thread = self._thread, None
        if th is not None and th is not threading.current_thread():
            th.join(timeout=1.0)                                  # do not idle for a heartbeat period

    @staticmethod
    def _stamp(ts: float) -> str:
        return time.strftime("%H:%M:%S", time.localtime(ts))
