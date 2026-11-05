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
        self._live_line = ""
        self.min_interval = 0.5

    # ------------------------------------------------------------------ paint
    def snapshot(self) -> str:
        try:
            s = self.h.status_snapshot()
        except Exception as exc:                       # noqa: BLE001 - the bar must never kill the shell
            return f"status unavailable: {type(exc).__name__}: {exc}"
        t = self.theme
        ram_col = {"OK": t.green, "WARN": t.yellow, "CRITICAL": t.red, "EMERGENCY": t.red}.get(
            s["level"], t.grey)
        ctx = s["ctx_pct"]
        ctx_col = t.green if ctx < 55 else (t.yellow if ctx < 70 else t.red)
        gpu = s["gpu_util"]
        gpu_txt = f"GPU {gpu:.0f}%" if gpu >= 0 else "GPU --"
        parts = [
            f"{t.bold}gamebuilder{t.reset}",
            f"{t.muted}{s['engine']}{t.reset}",
            f"RAM {ram_col}{s['available_gib']:.1f}Gi{t.reset}",
            f"ctx {ctx_col}{ctx:.1f}%{t.reset}",
        ]
        if gpu >= 0:
            parts.append(f"{t.muted}{gpu_txt}{t.reset}")
        parts.append(f"{s['tools']} tools")
        if s["milestones"]:
            parts.append(f"{t.green}{s['milestones']} committed{t.reset}")
        if s["assets"]:
            parts.append(f"{s['assets']} assets")
        parts.append(f"{t.muted}{s['ctx_tokens']:,}/{s['context_limit'] // 1024}k"
                     f"[{s['ctx_source']}]{t.reset}")
        if s["halted"]:
            parts.append(f"{t.red}HALTED{t.reset}")
        if s["paused"]:
            parts.append(f"{t.yellow}PAUSED{t.reset}")
        line = " · ".join(parts)
        return truncate_to(line, max(term_width(stream=self.stream) - 1, 20))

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
            self.stream.write(f"  {self.t.blue}⚙ {ev.tool_name}{self.t.reset} ")
            self.stream.flush()
        elif k == "note":
            self.reset()
            self.stream.write(f"  {self.t.yellow}· {ev.text}{self.t.reset}\n")
        elif k == "halt":
            self.reset()
            self.stream.write(f"  {self.t.red}⛔ HALTED: {ev.text}{self.t.reset}\n")
        self.stream.flush()

    def tool_result(self, name: str, ok: bool, kind: str, head: str, dur: float) -> None:
        mark = f"{self.t.green}✓{self.t.reset}" if ok else f"{self.t.red}✗{self.t.reset}"
        first = (head or "").strip().splitlines()
        brief = first[0][:140] if first else ""
        self.stream.write(f"{mark} {self.t.muted}{name} {dur:.1f}s "
                          f"{'[' + kind + '] ' if kind and not ok else ''}{brief}{self.t.reset}\n")
        if self.verbose and len(first) > 1:
            for line in first[1:12]:
                self.stream.write(f"    {self.t.muted}{line[:160]}{self.t.reset}\n")
        self.stream.flush()

    def error(self, text: str) -> None:
        self.reset()
        self.stream.write(f"{self.t.red}error:{self.t.reset} {text}\n")
        self.stream.flush()
