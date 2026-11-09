"""Status bar + streaming render for the interactive shell.

Two hard rules from running a TUI on a box that is also serving inference:
* rendering must never block the turn, and must degrade to plain text when stdout is not a
  TTY (ssh, tmux, `| tee`, xvfb-run wrappers);
* the volatile line (RAM/GPU/context %) is the only thing redrawn, so a slow nvidia-smi can
  never stall token output — the GPU sample is cached by the watchdog and refreshed lazily.
"""

from __future__ import annotations

import shutil
import sys
import time
from typing import Any, Callable

from ..util.term import Theme, display_width, term_width, truncate_to
from . import chips


#: one place decides what an alarm looks like. The bar, `gamebuilder status` and the shell's
#: `/status` used to keep three copies of this map, and a level that is alarming in one screen had
#: to stay alarming in the others — colour is how an operator triages a wall of output.
LEVEL_COLOUR = {"OK": "green", "WARN": "yellow", "CRITICAL": "red", "EMERGENCY": "red"}


def level_colour(t: Theme, level: str) -> str:
    return getattr(t, LEVEL_COLOUR.get(str(level), "grey"), t.grey)


class StatusBar:
    """One line of host truth, always visible, never self-important."""

    def __init__(self, harness, theme: Theme | None = None, enabled: bool | None = None,
                 stream=None):
        self.h = harness
        self.theme = theme or harness.theme
        self.stream = stream or sys.stdout
        self.enabled = (self.stream.isatty() if enabled is None else enabled) and \
            bool(shutil.which("tput") or True)
        self._last_paint = 0.0
        self._started = time.time()          # wall clock for the live row: 'how long has this taken?'
        self._live_line = ""
        self.min_interval = 0.5

    # ---------------------------------------------------------------- helpers
    def _model(self) -> str:
        try:
            return (self.h.cfg.llm.model or "?").rsplit("/", 1)[-1][:28]
        except Exception:                                   # noqa: BLE001 - a bar never kills a shell
            return "?"

    def _stats(self) -> dict:
        try:
            return dict(getattr(self.h.agent, "stats", {}) or {})
        except Exception:                                   # noqa: BLE001
            return {}

    def _feature(self) -> str:
        """The ledger feature being worked right now — the screen must answer 'what is it doing'."""
        try:
            led = getattr(self.h, "roadmap", None)
            if led is None:
                return "—"
            for f in reversed(getattr(led, "features", []) or []):
                if getattr(f, "status", "") == "active":
                    return (f.title or f.id)[:38]
            nxt = led.next()
            return (nxt.title[:38] if nxt is not None else "—")
        except Exception:                                   # noqa: BLE001
            return "—"

    def _elapsed(self) -> str:
        secs = int(max(0.0, time.time() - self._started))
        hours, rem = divmod(secs, 3600)
        mins, sec = divmod(rem, 60)
        return (f"{hours}h{mins:02d}m" if hours else
                (f"{mins}m{sec:02d}s" if mins else f"{sec}s"))

    # ------------------------------------------------------------------ paint
    def snapshot(self) -> str:
        try:
            s = self.h.status_snapshot()
        except Exception as exc:                       # noqa: BLE001 - the bar must never kill the shell
            return f"status unavailable: {type(exc).__name__}: {exc}"
        t = self.theme
        ram_col = level_colour(t, s["level"])
        ctx = s["ctx_pct"]
        ctx_col = t.green if ctx < 55 else (t.yellow if ctx < 70 else t.red)
        gpu = s["gpu_util"]
        gpu_txt = f"GPU {gpu:.0f}%" if gpu >= 0 else "GPU --"
        # The supervision fields: what is being built, what it has cost, and the wall clock that
        # makes an engine pass that has run for 9 minutes obviously different from a wedged one.
        st = self._stats()
        toks = int(st.get("prompt_tokens", 0)) + int(st.get("completion_tokens", 0))
        feat = self._feature()
        clock = time.strftime("%H:%M:%S")

        # Tiered, left to right by decreasing unimportance. An 80-column ssh window used to clip
        # the *right* edge, which is exactly where the clock and the counters live: the operator
        # lost the answer to "is it stuck" first and the asset count last. So the decoration goes
        # first, then the identity fields, and the supervision fields are the last things standing.
        tail = [f"{s['tools']} tools"]
        if s["milestones"]:
            tail.append(f"{t.green}{s['milestones']} committed{t.reset}")
        if s["assets"]:
            tail.append(f"{s['assets']} assets")
        tail.append(f"{t.muted}{s['ctx_tokens']:,}/{s['context_limit'] // 1024}k"
                    f"[{s['ctx_source']}]{t.reset}")
        if s["halted"]:
            tail.append(f"{t.red}HALTED{t.reset}")
        if s["paused"]:
            tail.append(f"{t.yellow}PAUSED{t.reset}")

        core = [f"RAM {ram_col}{s['available_gib']:.1f}Gi {s['level']}{t.reset}",
                f"ctx {ctx_col}{ctx:.1f}%{t.reset}"]
        seat = s.get("gpu_holder") or ""
        if seat:
            # "is it stuck, or is it queued behind inference" is a supervision question, so the
            # seat sits with the core fields and survives every narrowing below.
            core.append(f"{t.yellow}⚙{seat}{t.reset}")
        core += [f"{t.muted}feat {feat}{t.reset}",
                 f"{st.get('turns', 0)}t {st.get('tool_calls', 0)}c {self._tokens(toks)}",
                 f"{t.muted}{clock} +{self._elapsed()}{t.reset}"]
        heads = [f"{t.bold}gamebuilder{t.reset}", f"{t.muted}{s['engine']}{t.reset}",
                 f"{t.muted}{self._model()}{t.reset}", f"{t.muted}{gpu_txt}{t.reset}"]
        # `GPU --` used to be built and then only appended when a sample existed, so a box with no
        # nvidia-smi showed nothing at all: absence hidden is the same lie as absence faked.

        width = max(term_width(stream=self.stream) - 1, 20)
        # 1. shed the decoration on the right (asset count, tool count, the ctx detail)
        while tail and not self._fits(heads + core + tail, width):
            tail.pop(0)
        # 2. shed the decoration on the left, keeping as much of it as still fits
        for cut in range(len(heads)):
            cand = heads[cut:]
            if self._fits(cand + core + tail, width):
                return truncate_to(" · ".join(cand + core + tail), width)
        # 3. still narrow: abbreviate the core itself - clock to the minute, tokens to `k`, a short
        #    feature title. Losing precision is honest; losing the clock is not.
        seat_field = [f"{t.yellow}⚙{seat}{t.reset}"] if seat else []
        counters = f"{st.get('turns', 0)}t {st.get('tool_calls', 0)}c {self._tokens(toks, tight=True)}"
        clock_field = f"{t.muted}{clock[:5]} +{self._elapsed()}{t.reset}"
        # Two more steps of last resort: the feature title is the droppable one, the counters and
        # the clock are not. A row that says only "7t 4c 5.9k · 12:38 +2m" is still actionable.
        for tight in ([f"RAM {ram_col}{s['available_gib']:.1f}G {s['level'][:4]}{t.reset}",
                       f"ctx {ctx_col}{ctx:.0f}%{t.reset}"] + seat_field +
                      [f"{t.muted}feat {truncate_to(feat, 18)}{t.reset}", counters, clock_field],
                      [f"RAM {ram_col}{s['available_gib']:.1f}G{t.reset}",
                       f"ctx {ctx_col}{ctx:.0f}%"] + seat_field + [counters, clock_field]):
            while tail and not self._fits(tight + tail, width):
                tail.pop(0)
            if self._fits(tight, width):
                return truncate_to(" · ".join(tight + tail), width)
        return truncate_to(" · ".join([counters, clock_field]), width)

    @staticmethod
    def _fits(parts: list[str], width: int) -> bool:
        return display_width(" · ".join(parts)) <= width

    @staticmethod
    def _tokens(n: int, tight: bool = False) -> str:
        if n >= 1000:
            return f"{n / 1000:.1f}k" if tight else f"{n / 1000:.1f}k tok"
        return f"{n}" if tight else f"{n} tok"

    def paint(self, force: bool = False) -> None:
        if not self.enabled:
            return
        now = time.time()
        if not force and now - self._last_paint < self.min_interval:
            return
        self._last_paint = now
        self.stream.write("\r\x1b[2K" + self.snapshot())
        self.stream.write("\n" if self._live_line else "")
        self.stream.flush()

    # ------------------------------------------------------- streaming region
    def begin_live(self, label: str = "") -> None:
        if not self.enabled:
            return
        self._live_line = label
        self.stream.write("\r\x1b[2K" + self.theme.muted + (label or "…") + self.theme.reset)
        self.stream.flush()

    def update_live(self, label: str) -> None:
        if not self.enabled:
            return
        self._live_line = label
        self.stream.write("\r\x1b[2K" + self.theme.muted + truncate_to(
            label, term_width(stream=self.stream) - 2)
            + self.theme.reset)
        self.stream.flush()

    def end_live(self) -> None:
        if not self.enabled:
            return
        self._live_line = ""
        self.stream.write("\r\x1b[2K")
        self.stream.flush()
        self.paint(force=True)


class Renderer:
    """Turns agent StreamEvents into terminal output while tokens arrive."""

    def __init__(self, theme: Theme, stream=None, show_reasoning: bool = True,
                 verbose: bool = False):
        self.t = theme
        self.stream = stream or sys.stdout
        self.show_reasoning = show_reasoning
        self.verbose = verbose
        self._in_reasoning = False
        self._in_content = False
        # Tools narrated *while* the turn ran: the shell's post-turn replay must not print them
        # twice, and this count is what tells the caller the live path really fired.
        self.live_tool_lines = 0
        self._pending_tool = ""

    def start_turn(self) -> None:
        self.live_tool_lines = 0
        self._pending_tool = ""

    def reset(self) -> None:
        if self._in_reasoning or self._in_content:
            self.stream.write("\n")
            self.stream.flush()
        self._in_reasoning = False
        self._in_content = False

    def event(self, ev) -> None:
        k = ev.kind
        if k == "reasoning":
            if not self.show_reasoning:
                return
            if not self._in_reasoning:
                self.stream.write(f"{self.t.grey}{'│ ' if self.show_reasoning else ''}{self.t.reset}")
                self._in_reasoning = True
            self.stream.write(self.t.grey + ev.text.replace("\n", " ") + self.t.reset)
        elif k == "delta":
            if self._in_reasoning:
                self.stream.write("\n")
                self._in_reasoning = False
            if not self._in_content:
                self.stream.write(f"{self.t.cyan}gb{self.t.reset} ▸ ")
                self._in_content = True
            self.stream.write(ev.text)
        elif k == "usage":
            return
        elif k == "tool_start":
            self.reset()
            self._pending_tool = ev.tool_name
            self.stream.write(f"  {self.t.blue}⚙ {ev.tool_name}{self.t.reset} ")
            self.stream.flush()
        elif k == "tool_end":
            self.reset()
            self.live_tool_lines += 1
            # tool_start already put the name on this line; repeating it made the live row read
            # `⚙ fs_write ✓ fs_write 0.0s`, which is the sort of thing that makes people stop reading.
            inline = self._pending_tool == ev.tool_name
            self._pending_tool = ""
            self.tool_result(ev.tool_name, bool(getattr(ev, "ok", True)),
                             getattr(ev, "reason", "") or "",
                             getattr(ev, "text", "") or "",
                             float(getattr(ev, "dur", 0.0) or 0.0),
                             getattr(ev, "data", None) or {}, inline=inline)
        elif k == "note":
            self.reset()
            self.stream.write(f"  {self.t.yellow}· {ev.text}{self.t.reset}\n")
        elif k == "halt":
            self.reset()
            self.stream.write(f"  {self.t.red}⛔ HALTED: {ev.text}{self.t.reset}\n")
        self.stream.flush()

    def tool_result(self, name: str, ok: bool, kind: str, head: str, dur: float,
                    data: dict | None = None, inline: bool = False) -> None:
        """One line per call: mark, tool, elapsed, the **measured chip**, then the tool's own head.

        The chip comes first because it is the comparable part — scanned down twenty calls it reads
        as a scoreboard, which the tool's prose never does. It is also the part that must never be
        invented: no tally in the output renders as `tests ?/0`, not as a tidy 0/0.
        """
        mark = f"{self.t.green}✓{self.t.reset}" if ok else f"{self.t.red}✗{self.t.reset}"
        first = (head or "").strip().splitlines()
        brief = first[0][:140] if first else ""
        tag = chips.chip(name, ok=ok, kind=kind, head=head, data=data or {})
        chip_txt = f" {self.t.cyan}{tag}{self.t.reset}" if tag else ""
        lead = "" if inline else f"{name} "
        self.stream.write(f"{mark} {self.t.muted}{lead}{dur:.1f}s{self.t.reset}{chip_txt} "
                          f"{'[' + kind + '] ' if kind and not ok else ''}{brief}{self.t.reset}\n")
        if self.verbose:
            for key in ("log", "png", "sha"):
                val = (data or {}).get(key)
                if val:
                    self.stream.write(f"    {self.t.muted}↳ {key}={str(val)[:120]}{self.t.reset}\n")
        if self.verbose and len(first) > 1:
            for line in first[1:12]:
                self.stream.write(f"    {self.t.muted}{line[:160]}{self.t.reset}\n")
        self.stream.flush()

    def error(self, text: str) -> None:
        self.reset()
        self.stream.write(f"{self.t.red}error:{self.t.reset} {text}\n")
        self.stream.flush()
