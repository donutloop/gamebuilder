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

from ..util.term import Theme, display_width, human_dur, is_tty, make_theme, term_width, truncate_to
from . import chips

log = logging.getLogger("gamebuilder.ui.factory")

#: the minutes-long lanes — worth a line on a pipe the moment they start, not only when they end
HEAVY_PREFIXES = ("godot_cli_", "unity_cli_", "blender_cli_", "shell_run", "vision_")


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


class FactoryFeed:
    """Renders the team's progress. Injected into `GameFactory`/`Autopilot` as `progress`."""

    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self, theme: Theme | None = None, stream=None, *,
                 enabled: bool | None = None,
                 clock: Callable[[], float] = time.time,
                 heartbeat_s: float = 0.5, quiet_s: float = 25.0, slow_tool_s: float = 8.0,
                 tool_lines: bool = True, width: int | None = None,
                 machine: bool = False,
                 mem_probe: Callable[[], float] = _mem_available_gib):
        self.stream = stream if stream is not None else sys.stdout
        self.enabled = is_tty(self.stream) if enabled is None else bool(enabled)
        self.t = theme or make_theme(self.enabled)
        self.clock = clock
        self.heartbeat_s = max(0.05, float(heartbeat_s))
        self.quiet_s = float(quiet_s)
        self.slow_tool_s = float(slow_tool_s)
        self.tool_lines = bool(tool_lines)
        self.width = int(width) if width else 0        # 0 = measure the terminal we are writing to
        self.mem_probe = mem_probe
        # The agent plane (M-UI-2026): one JSON object per event on stdout, no colour, no CR, so
        # another process can supervise the factory without parsing a human screen.
        self.machine = bool(machine)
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
        self._turn_cap = 0
        self._limit_s = 0.0
        self._t0 = 0.0
        self._tool = ""
        self._tool_t0 = 0.0
        self._stats: dict[str, Any] = {}
        self._chars = 0
        self._tools: dict[str, list] = {}
        self._last_beat = 0.0

    # ------------------------------------------------------------- entry points
    @_fenced
    def line(self, text: str) -> None:
        """Plain chatter with a stamp — usable directly as the loop's `reporter`."""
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
        fid = getattr(feature, "id", "") or "?"
        self._emit_json({"ev": "feature", "seq": seq, "feature": fid, "title": feature.title,
                         "team": list(roles)})
        self._commit(f"{t.bold}▸ feature {seq}{t.reset} · {t.cyan}{feature.title}{t.reset} "
                     f"{t.muted}[{fid}]{t.reset}")
        self._commit(f"            team: {' → '.join(roles)}", stamp=False)

    @_fenced
    def role_start(self, role: str, title: str = "", *, turns: int = 0, limit_s: float = 0.0,
                   stats: dict[str, Any] | None = None) -> None:
        """Open the volatile region for one role session."""
        self.stop_role()
        now = self.clock()
        with self._lock:
            self._role, self._title = role, title
            self._turn_cap, self._limit_s = int(turns), float(limit_s)
            self._stats = stats if isinstance(stats, dict) else {}
            self._t0, self._tool, self._tool_t0, self._chars = now, "", 0.0, 0
            self._tools, self._last_beat = {}, now
        budget = f" ≤{turns} turns" if turns else ""
        if limit_s:
            budget += f" / {human_dur(limit_s)}"
        t = self.t
        self._emit_json({"ev": "role_start", "role": role, "title": title, "turns": int(turns),
                        "budget_s": round(float(limit_s), 1)})
        self._commit(f"{t.blue}▶{t.reset} {t.bold}{role}{t.reset} {t.muted}— "
                     f"{truncate_to(title, 60)}{t.reset}{budget}")
        self._start_beat()

    @_fenced
    def role_end(self, role: str, *, turns: int = 0, tool_calls: int = 0, note: str = "",
                 ok: bool = True, verify: str = "") -> None:
        """Close the volatile region and print the role's own numbers, timed."""
        with self._lock:
            elapsed = (self.clock() - self._t0) if self._t0 else 0.0
            tally = self._tally_locked()
        self._end_beat()
        t = self.t
        mark = f"{t.green}✓{t.reset}" if ok else f"{t.red}✗{t.reset}"
        bits = [f"{mark} {t.bold}{role}{t.reset}", f"{turns}t {tool_calls}c {human_dur(elapsed)}"]
        if tally:
            bits.append(tally)
        if verify:
            bits.append(f"{t.muted}{truncate_to(' '.join(verify.split()), 70)}{t.reset}")
        if note:
            bits.append(f"{t.yellow}{truncate_to(' '.join(note.split()), 90)}{t.reset}")
        self._commit(" · ".join(bits))
        self._emit_json({"ev": "role_end", "role": role, "ok": bool(ok), "turns": int(turns),
                        "tool_calls": int(tool_calls), "wall_s": round(float(elapsed), 2),
                        "verify": verify[:200], "note": note[:200]})
        with self._lock:
            self._role, self._tool, self._stats = "", "", {}

    @_fenced
    def role_skipped(self, role: str, reason: str) -> None:
        self._commit(f"{self.t.muted}· {role}: {reason}{self.t.reset}")

    @_fenced
    def event(self, ev) -> None:
        """The agent's `on_event` sink. Chain anything already installed behind this call."""
        if not self._live or self._broken:
            return
        kind = ev.kind
        if kind == "tool_start":
            with self._lock:
                self._tool, self._tool_t0 = ev.tool_name, self.clock()
            self._paint()
            if self.tool_lines and not self.enabled and ev.tool_name.startswith(HEAVY_PREFIXES):
                # An engine pass is minutes long: on a pipe it says so the moment it starts, rather
                # than waiting for the heartbeat to notice. Cheap tools stay silent.
                self._commit(f"  {self.t.blue}⚙ starting {ev.tool_name}…{self.t.reset}")
        elif kind == "tool_end":
            dur = float(getattr(ev, "dur", 0.0) or 0.0)
            ok = bool(getattr(ev, "ok", True))
            head = " ".join((getattr(ev, "text", "") or "").split())[:110]
            self._emit_json({"ev": "tool", "role": self._role, "tool": ev.tool_name, "ok": ok,
                            "kind": getattr(ev, "reason", "") or "", "dur_s": round(dur, 3),
                            "head": head,
                            "chip": chips.chip(ev.tool_name, ok=ok,
                                                kind=getattr(ev, "reason", "") or "",
                                                head=head, data=getattr(ev, "data", None) or {})})
            with self._lock:
                row = self._tools.setdefault(ev.tool_name, [0, 0, 0.0])
                row[0] += 1
                row[1] += 0 if ok else 1
                row[2] += dur
                self._tool = ""
                heavy = ev.tool_name.startswith(HEAVY_PREFIXES)
            if self.tool_lines and (not ok or dur >= self.slow_tool_s or heavy):
                t = self.t
                mark = f"{t.green}✓{t.reset}" if ok else f"{t.red}✗{t.reset}"
                why = "" if ok else f" {t.red}[{getattr(ev, 'reason', '') or 'failed'}]{t.reset}"
                self._commit(f"  {mark} {t.muted}⚙ {ev.tool_name} {dur:.1f}s{t.reset}{why} "
                             f"{t.muted}{head}{t.reset}")
            self._paint()
        elif kind in ("delta", "reasoning"):
            with self._lock:
                self._chars += len(ev.text or "")
        elif kind == "halt":
            self._commit(f"  {self.t.red}⛔ halted: {ev.text}{self.t.reset}")
        elif kind == "note":
            self._commit(f"  {self.t.yellow}· {ev.text}{self.t.reset}")

    @_fenced
    def quality(self, score) -> None:
        self._emit_json({"ev": "quality", "bar": getattr(score, "bar", ""),
                        "score": getattr(score, "score", 0),
                        "possible": getattr(score, "possible", 0),
                        "breaches": list(getattr(score, "breaches", []) or []),
                        "notes": list(getattr(score, "notes", []) or []),
                        "ok": bool(getattr(score, "ok", True))})
        self._commit(f"  {score.line()}")

    @_fenced
    def released(self, sha: str, pushed: str = "") -> None:
        t = self.t
        self._emit_json({"ev": "released", "sha": sha, "pushed": pushed})
        self._commit(f"  {t.green}✓ released{t.reset} {t.muted}{(sha or '')[:9]}{t.reset}"
                     + (f" → {pushed}" if pushed else ""))

    @_fenced
    def refused(self, status: str, error: str) -> None:
        t = self.t
        self._emit_json({"ev": "refused", "status": status or "unverified",
                        "error": " ".join((error or "").split())[:300]})
        self._commit(f"  {t.red}✗ {status or 'unverified'}{t.reset} "
                     f"{t.muted}{truncate_to(' '.join((error or '').split()), 110)}{t.reset}")

    @_fenced
    def stopped(self, reason: str) -> None:
        self._emit_json({"ev": "stopped", "reason": reason})
        self._commit(f"{self.t.yellow}■ {reason}{self.t.reset}")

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
                self._live = False
                if self.enabled and not self._broken:
                    self.stream.write("\r\x1b[2K")
                    self.stream.flush()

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
        if self.machine:
            return                       # the human plane stays silent; the JSONL plane is stdout
        with self._lock:
            if self._broken:
                return
            if self.enabled and self._live:
                self.stream.write("\r\x1b[2K")
            t = self.t
            body = text if not stamp else f"{t.muted}[{self._stamp(self.clock())}]{t.reset} {text}"
            self.stream.write(body.rstrip("\n") + "\n")
            if self.enabled and self._live:
                self._paint_locked()
            self.stream.flush()

    def _paint(self) -> None:
        with self._lock:
            self._paint_locked()

    def _fit_width(self) -> int:
        return self.width or max(term_width(stream=self.stream) - 1, 20)

    def _paint_locked(self) -> None:
        if not self.enabled or not self._live or self._broken:
            return
        text = self._live_text_locked(stamp=True, frame=True, width=self._fit_width())
        if not text:
            return
        # trailing reset: truncation can drop the closing escape, and a leaked colour outlives
        # this line — the next committed line would inherit it.
        self.stream.write("\r\x1b[2K" + text + self.t.reset)
        self.stream.flush()

    def _segments_locked(self) -> list[tuple[int, str]]:
        """The volatile line as (droppability, text) segments — 0 is never dropped.

        A line that truncates mid-way is worse than no line at all: the operator reads half a
        sentence, and the one fact that mattered — which tool has the box — is the bit that fell
        off the end. So expendable segments are dropped whole, and only then is anything cut.
        """
        t, now = self.t, self.clock()
        segs: list[tuple[int, str]] = [(0, f"{t.bold}{self._role}{t.reset}")]
        if self._title:
            segs.append((60, f"{t.muted}{truncate_to(self._title, 44)}{t.reset}"))
        if self._tool:
            span = f" {now - self._tool_t0:.0f}s" if self._tool_t0 else ""
            segs.append((0, f"{t.blue}⚙ {self._tool}{t.reset}{t.muted}{span}{t.reset}"))
        elif self._chars:
            segs.append((0, f"{t.grey}writing {self._chars} chars{t.reset}"))
        else:
            segs.append((0, f"{t.muted}waiting on the model…{t.reset}"))
        stats = self._stats or {}
        turns = int(stats.get("turns", 0) or 0)
        if turns or self._turn_cap:
            segs.append((30, f"turn {turns}/{self._turn_cap or '?'}"))
        tok = int(stats.get("prompt_tokens", 0) or 0) + int(stats.get("completion_tokens", 0) or 0)
        if tok:
            segs.append((40, f"{tok:,} tok"))
        elapsed = now - self._t0
        segs.append((0, f"{human_dur(elapsed)}/{human_dur(self._limit_s)}" if self._limit_s
                     else human_dur(elapsed)))
        ram = self.mem_probe()
        if ram >= 0:
            segs.append((50, f"RAM {ram:.1f}Gi"))
        return segs

    def _live_text_locked(self, stamp: bool = False, frame: bool = False,
                          width: int = 0) -> str:
        if not self._role:
            return ""
        t = self.t
        pre = ""
        if frame:
            pre += f"{t.cyan}{self.FRAMES[self._frame]}{t.reset} "
        if stamp:
            pre += f"{t.muted}[{self._stamp(self.clock())}]{t.reset} "
        keep = self._segments_locked()
        line = pre + " · ".join(x for _, x in keep)
        if width:
            while display_width(line) > width:
                droppable = [(p, i) for i, (p, _) in enumerate(keep) if p]
                if not droppable:
                    break
                keep.pop(max(droppable)[1])
                line = pre + " · ".join(x for _, x in keep)
            if display_width(line) > width:
                line = truncate_to(line, width)
        return line

    def _tally_locked(self) -> str:
        """`godot_cli_test×2 ✓ · fs_edit×4 ✓` — what the role actually spent its calls on."""
        if not self._tools:
            return ""
        t = self.t
        parts = []
        for name, (n, fails, secs) in list(self._tools.items())[:6]:
            mark = f"{t.red}✗{fails}{t.reset}" if fails else f"{t.green}✓{t.reset}"
            parts.append(f"{name}{f'×{n}' if n > 1 else ''} {mark}{t.muted} {secs:.0f}s{t.reset}")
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
