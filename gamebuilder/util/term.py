"""Terminal primitives: capability detection, ANSI, width-aware text.

No third-party TUI library is imported. `rich` is used opportunistically for
tracebacks only; the shell must render correctly over ssh, in tmux, and under
`xvfb-run` with no terminfo guarantees.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import time
from dataclasses import dataclass

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")


def is_tty(stream=None) -> bool:
    stream = stream or sys.stdout
    return bool(getattr(stream, "isatty", lambda: False)()) and os.environ.get("TERM") != "dumb"


def color_enabled() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return is_tty()


def term_width(default: int = 100, stream=None) -> int:
    """Columns of the terminal we are actually writing to.

    `stream` is measured first when the caller writes somewhere other than stdout; the
    stdout/stderr probe stays as the fallback. Both arguments are *values* — an earlier
    signature-only-on-default caller passed its stream positionally and got
    `int(sys.stdout)` the moment stdout was a pipe (no TTY, no COLUMNS).
    """
    streams = ([stream] if stream is not None else []) + [sys.stdout, sys.stderr]
    for s in streams:
        try:
            w = os.get_terminal_size(s.fileno()).columns
            if w > 1:
                return w
        except Exception:
            continue
    return int(os.environ.get("COLUMNS") or default)


def strip_ansi(s: str) -> str:
    return _ANSI_RE.sub("", s)


def display_width(s: str) -> int:
    """Width that ignores escapes and counts CJK / emoji as two columns."""
    import unicodedata
    n = 0
    for ch in strip_ansi(s):
        if unicodedata.combining(ch):
            continue
        n += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return n


#: A `diag` drop accounting at the end of a line: `… [+203 chars, 4 lines dropped — full bytes: x]`.
#: Matched so a display cut can spend its columns on the body and keep the accounting, which is the
#: one part that tells a reader the line they are reading is a fragment. Trailing colour is allowed
#: because callers wrap values in a reset.
_DROP_TAIL_RE = re.compile(r"(\s*\[\+[^\]]*dropped[^\]]*\](?:\x1b\[[0-9;]*m)*)\s*$")


def _cut_to(s: str, width: int, ell: str) -> str:
    """The plain head cut, ANSI-aware: sequences are copied whole and cost nothing."""
    out, used, i = [], 0, 0
    limit = max(width - display_width(ell), 0)
    n = len(s)
    while i < n:
        m = _ANSI_RE.match(s, i)
        if m:
            out.append(m.group(0))
            i = m.end()
            continue
        ch = s[i]
        w = 2 if _wide(ch) else 1
        if used + w > limit:
            break
        out.append(ch)
        used += w
        i += 1
    return "".join(out) + ell


def truncate_to(s: str, width: int, ell: str = "…") -> str:
    """Cut to a *display* width, counting what the terminal actually draws.

    Counting escape characters as columns was the old bug, and it had two halves: a coloured line
    came out half its intended length, and cutting inside an escape sequence left a bare ESC on
    screen — which swallows the following characters until the next terminator. So sequences are
    copied whole and cost nothing, exactly as `display_width` treats them.

    A trailing drop accounting survives the cut and the body gives way instead. The live run's tool
    line ended `[+203 chars, 4 lines dro…`: the words that said *this is an excerpt, and here is
    where the whole bytes live* were themselves cut off, so the line denied being an excerpt while
    carrying the proof of it (AGENTS rule 20 — a diagnostic may be shortened, never silenced).
    """
    if display_width(s) <= width:
        return s
    m = _DROP_TAIL_RE.search(s)
    if m:
        tail = m.group(1).rstrip()
        cost = display_width(tail) + 1
        if cost + 8 < width:                 # otherwise the accounting IS the line; let it be cut
            return _cut_to(s[:m.start(1)], width - cost, ell) + " " + tail
    return _cut_to(s, width, ell)


def _wide(ch: str) -> bool:
    import unicodedata
    return unicodedata.combining(ch) == "" and unicodedata.east_asian_width(ch) in ("W", "F")


def pad(s: str, width: int) -> str:
    d = width - display_width(s)
    return s + (" " * d if d > 0 else "")


@dataclass
class Theme:
    """Compact two-tone theme. Kept as data so /theme can swap it without a rewrite."""

    enabled: bool = True
    reset: str = "\x1b[0m"

    def __post_init__(self) -> None:
        # `reset` is a field rather than a property, so a disabled theme used to keep emitting
        # it: `NO_COLOR`/`TERM=dumb` output was still littered with escapes.
        if not self.enabled:
            self.reset = ""

    def _c(self, code: str) -> str:
        return code if self.enabled else ""

    @property
    def dim(self) -> str:   return self._c("\x1b[2m")
    @property
    def bold(self) -> str:  return self._c("\x1b[1m")
    @property
    def italic(self) -> str: return self._c("\x1b[3m")
    @property
    def red(self) -> str:   return self._c("\x1b[31m")
    @property
    def green(self) -> str: return self._c("\x1b[32m")
    @property
    def yellow(self) -> str: return self._c("\x1b[33m")
    @property
    def blue(self) -> str:  return self._c("\x1b[34m")
    @property
    def magenta(self) -> str: return self._c("\x1b[35m")
    @property
    def cyan(self) -> str:  return self._c("\x1b[36m")
    @property
    def grey(self) -> str:  return self._c("\x1b[90m")
    @property
    def muted(self) -> str: return self._c("\x1b[90m")
    @property
    def inverse(self) -> str: return self._c("\x1b[7m")

    def think(self, s: str) -> str: return f"{self.grey}{self.italic}{s}{self.reset}"
    def ok(self, s: str) -> str:    return f"{self.green}{s}{self.reset}"
    def warn(self, s: str) -> str:  return f"{self.yellow}{s}{self.reset}"
    def err(self, s: str) -> str:   return f"{self.red}{s}{self.reset}"
    def tool(self, s: str) -> str:  return f"{self.cyan}{s}{self.reset}"
    def label(self, s: str) -> str: return f"{self.bold}{self.magenta}{s}{self.reset}"


def make_theme(force_color: bool | None = None) -> Theme:
    on = color_enabled() if force_color is None else force_color
    return Theme(enabled=on)


class Spinner:
    """Single-line activity indicator; no-ops when the stream is not a TTY."""

    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self, label: str, theme: Theme | None = None, stream=None):
        self.label = label
        self.theme = theme or Theme(False)
        self.stream = stream or sys.stderr
        self.enabled = is_tty(self.stream)
        self._i = 0
        self._t0 = time.time()
        self._dirty = False

    def __enter__(self) -> "Spinner":
        if self.enabled:
            self._dirty = True
            self._paint()
        return self

    def tick(self, label: str | None = None) -> None:
        if label:
            self.label = label
        if self.enabled:
            self._paint()

    def _paint(self) -> None:
        self._i = (self._i + 1) % len(self.FRAMES)
        el = time.time() - self._t0
        txt = truncate_to(self.label, max(term_width() - 12, 20))
        self.stream.write(f"\r{self.theme.cyan}{self.FRAMES[self._i]}{self.theme.reset} {txt} "
                          f"{self.theme.muted}({el:4.1f}s){self.theme.reset}\x1b[K")
        self.stream.flush()

    def __exit__(self, *exc) -> None:
        if self.enabled and self._dirty:
            self.stream.write("\r\x1b[K")
            self.stream.flush()
        return False


def human_dur(secs: float) -> str:
    """Seconds as the unit a human reads: 40s, 3m05s, 1h04m (sub-second is not a duration)."""
    secs = max(0.0, float(secs))
    if secs < 90:
        return f"{secs:.0f}s"
    m, s = divmod(int(secs), 60)
    if m < 60:
        return f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


def human_gib(kib: float) -> str:
    gib = kib / (1024 * 1024)
    return f"{gib:.1f} GiB" if gib < 100 else f"{gib:.0f} GiB"


def human_bytes(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TiB"


def which(binary: str) -> str | None:
    return shutil.which(binary)


def fit_box(lines: list[str], width: int) -> list[str]:
    return [truncate_to(l, width) for l in lines]
