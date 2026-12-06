"""The terminal input lane: type while it builds, and the typing *is* the steering.

There is no `steer` subcommand. `gamebuilder autodiscovery "<idea>"` runs the loop and keeps this
lane open on the same terminal — the process that owns the run owns the conversation about it.
A typed line is posted to the same `SteerInbox` the loop already drains at its seams
(feature boundary, role brief, between turns), so exactly-once delivery, delivery receipts and the
"guidance is data, never permission" rule are unchanged: **a typed line can never widen
`Agent.allow_only`**, no matter how it is phrased (AGENTS.md rule 8).

Two hard problems, both solved here rather than papered over:

* **The log must keep printing while you type.** The feed commits stamped lines to the same line the
  terminal is echoing your sentence on. Canonical mode loses your text every repaint, so this reads
  the terminal in raw mode and keeps the buffer itself; the feed asks `redraw()` for the prompt +
  partial buffer after every committed line. Result: log lines keep streaming, your sentence stays
  on screen, and the volatile heartbeat just waits those few seconds (a heartbeat painted over
  half a sentence tells you nothing and loses your input — it can wait).
* **Ctrl-C must keep meaning what it always meant.** In raw mode `0x03` never becomes `SIGINT`, so
  the lane translates it to the same stop request the signal handler made (`on_stop`), and `0x04`
  closes the *input* lane while the run keeps building. Nobody who has trained this reflex gets a
  surprise.

Every bound is a bound and nothing here may raise into the loop: a broken stdin (redirected, closed,
a pipe that dies, a terminal with no `termios`) degrades to "keep building" and says so once.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .core.steer import KINDS, SteerError

__all__ = ["SteerPrompt", "COMMANDS", "usage_lines"]

#: The typed vocabulary. Plain text is a note; a leading `/` picks one of the kinds the loop already
#: consumes, so nothing here invents a second steering mechanism.
COMMANDS = {
    "/feature": "feature",
    "/skip": "skip",
    "/extend": "extend",
    "/stop": "stop",
}

_EOF, _EOT = "\x04", "\x03"          # Ctrl-D closes the lane; Ctrl-C means the loop's soft stop


def usage_lines() -> list[str]:
    """What the operator can type. Printed once at the top of a run, never again."""
    return [
        "  type + ↵ to steer this run — the loop hears it at the next seam and receipts it",
        "  /stop · /feature <text> · /skip <feature> · /extend <minutes> · /status · /clear · /quit",
        "  Ctrl-C finishes the current feature then stops · Ctrl-D closes this input, build continues",
    ]


class SteerPrompt:
    """One daemon thread reading the operator's keystrokes; zero threads when there is no terminal."""

    def __init__(self, workspace: Path | str, inbox: Any, *, feed: Any = None,
                 reader: Callable[[], str] | None = None,
                 stdin: Any = None, stdout: Any = None,
                 theme: Any = None, author: str = "", prompt: str = "steer› ",
                 clock: Callable[[], float] = time.time, on_stop: Callable[[], Any] | None = None,
                 enabled: bool | None = None, poll_s: float = 0.05,
                 status: Callable[[], str] | None = None) -> None:
        self.workspace = Path(workspace).expanduser().resolve()
        self.inbox = inbox
        self.feed = feed
        self._reader = reader                       # tests inject lines here; no TTY needed
        self.stdin = stdin if stdin is not None else sys.stdin
        self.stdout = stdout if stdout is not None else sys.stdout
        self.theme = theme
        self.author = author or "operator"
        self.prompt = prompt
        self.clock = clock
        self.on_stop = on_stop
        #: The operator's console (`gamebuilder/console.py`), injected as a *reader*.
        #: This lane imports no toolkit and holds no scope: `/status` asks somebody else
        #: to describe the run and prints the answer, so the lane's own rule — data, never
        #: permission — survives a richer screen.
        self.status = status
        self.poll_s = poll_s

        self._buf = ""
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._active = False
        self.posted = 0
        self.rejected = 0
        self.reason = ""                            # why the lane is not listening, when it is not
        self._told = False                          # …and whether that reason has reached the screen
        self._enabled = enabled
        self._raw_state: Any = None
        self._raw = False

    # ---------------------------------------------------------------- lifecycle
    @property
    def active(self) -> bool:
        """True while a human is actually able to type (a TTY, or an injected reader)."""
        return self._active

    def start(self) -> bool:
        """Open the lane. Returns False — with a reason — when nothing can type into this run."""
        if self._thread is not None:
            return self._active
        if self._enabled is False:
            self.reason = "input lane off (--no-input)"
            return False
        if self._reader is None:
            if not _is_tty(self.stdin):
                self.reason = "stdin is not a terminal — the build runs unattended"
                return False
            if getattr(self.feed, "machine", False):
                # The machine plane owns stdout byte-for-byte; a prompt would corrupt the JSONL.
                self.reason = "machine plane (--json-lines) — type from the journal instead"
                return False
        self._active = True
        self._thread = threading.Thread(target=self._loop, name="gb-steer", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        """Stop listening. Nothing is waiting on this, so it never needs the keyboard back."""
        self._finish("")

    def close(self, reason: str = "") -> None:
        """Stop listening **and say so on the line the lane was painting**.

        While a run lives, the last thing on the screen is usually this lane's `steer› `. Tearing the
        lane down in silence left that prompt sitting in a dead process — a prompt nobody is reading,
        which is the terminal shape of a log line saying `clean` about a check that never ran. The run
        that ended this way printed its closing block under a live-looking prompt and asked nobody
        anything. A close names itself, and names the door back in.
        """
        self._finish(reason or "input closed")

    def _finish(self, reason: str = "") -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=1.0)
        self._restore_raw()
        was_active = self._active
        self._active = False
        text = " ".join(str(reason or self.reason or "").split())
        if text and not self._told:
            self._told = True
            self.reason = text                      # the reason stays readable after the close
            self._write(("\n" if was_active else "") + f"  {text}\n")

    # ------------------------------------------------------------------- redraw
    def typing(self) -> bool:
        """True only while the operator actually has characters on the line.

        Separate from :meth:`redraw` on purpose: the feed's volatile heartbeat yields the line to a
        *half-typed sentence* (repainting over it loses their input) but must keep beating next to a
        prompt nobody has typed into yet. Fold the two into one question and the proof-of-life line
        stops painting the moment a session opens — which is how it would read as hung.
        """
        with self._lock:
            return bool(self._active and self._buf)

    def redraw(self) -> str:
        """What the feed must repaint after it commits a line, so typing survives a log line.

        The prompt is part of the answer even with an empty buffer: while the lane is open the last
        line *is* the prompt's. Returning "" for "nothing typed yet" is what let the first lines of
        a run print themselves over the prompt — `steer› [10:40:42] backlog: 10 open features` — and
        left the operator typing guidance into a log line.
        """
        with self._lock:
            if not self._active:
                return ""
            return self._prompt_text() + self._buf

    def _prompt_text(self) -> str:
        t = self.theme
        if t is None:
            return self.prompt
        return f"{getattr(t, 'cyan', '')}{self.prompt}{getattr(t, 'reset', '')}"

    def _write(self, text: str) -> None:
        try:
            self.stdout.write(text)
            self.stdout.flush()
        except Exception:                                    # noqa: BLE001 - a sink never raises
            pass

    def _repaint_line(self, fallback: str) -> None:
        """Echo one keystroke by repainting the whole line — when something owns that line.

        The heartbeat and the prompt share the last row, and writing a bare character assumed the row
        held nothing but the prompt. It often did not: the beat had painted over the prompt between
        two commits, and the typed character landed on its tail. So the lane asks the feed to compose
        the row (it is the only writer that knows what is on it and how wide the terminal is), and
        falls back to the bare echo only when there is no feed to ask — which is what the unit tests,
        and a lane standing alone, still get.
        """
        repaint = getattr(self.feed, "repaint_input", None)
        if callable(repaint):
            try:
                if repaint():
                    return
            except Exception:                                # noqa: BLE001 - an echo never stops a run
                pass
        self._write(fallback)

    def _receipt(self, kind: str, text: str, *, to: str = "*") -> None:
        """Say what was *queued* — never "delivered", which is the loop's claim to make."""
        if self.feed is not None and hasattr(self.feed, "steered"):
            try:
                self.feed.steered(kind, text, to=to, author=self.author)
                return
            except Exception:                                # noqa: BLE001
                pass
        self._write(f"{self.prompt and ''}{text[:60]!r} queued\n")

    # --------------------------------------------------------------- the thread
    def _loop(self) -> None:                                   # pragma: no cover - thread body
        try:
            self._enter_raw()
            self._write("\n" + self._prompt_text())
        except Exception as exc:                               # noqa: BLE001
            self.reason = f"input lane unavailable ({type(exc).__name__})"
            self._active = False
            return
        while not self._stop.is_set():
            try:
                ch = self._read_char()
            except Exception as exc:                           # noqa: BLE001 - closed/rotten stdin
                self.reason = f"input closed ({type(exc).__name__}) — keep building"
                break
            if ch is None:
                if self._reader is not None:                   # an injected reader that ran dry
                    break
                time.sleep(self.poll_s)
                continue
            if ch == "":
                time.sleep(self.poll_s)
                continue
            if ch == _EOF:                                      # Ctrl-D: stop listening, keep building
                self.reason = "input closed by you (Ctrl-D) — the build continues"
                break
            if ch == _EOT:                                      # Ctrl-C: exactly what it always did
                self._request_stop("Ctrl-C")
                continue
            if ch in ("\r", "\n"):
                self._submit()
                continue
            if ch in ("\x7f", "\b"):
                with self._lock:
                    if self._buf:
                        self._buf = self._buf[:-1]
                        self._repaint_line("\b \b")
                continue
            if ch == "\x1b":                                   # arrows/escape: swallow the sequence
                self._drain_escape()
                continue
            if ch.isprintable():
                with self._lock:
                    self._buf += ch
                self._repaint_line(ch)
                continue
        self._finish(self.reason)

    def _read_char(self) -> str | None:
        if self._reader is not None:
            return self._reader()
        import select
        ready, _, _ = select.select([self.stdin], [], [], self.poll_s)
        if not ready:
            return ""
        ch = self.stdin.read(1)
        return ch if ch else None                               # None == EOF on the real stream

    def _drain_escape(self) -> None:
        """Consume `ESC [ A`-style sequences so arrow keys do not litter the buffer."""
        if self._reader is not None:
            return
        try:
            import select
            for _ in range(3):
                ready, _, _ = select.select([self.stdin], [], [], 0.01)
                if not ready:
                    return
                ch = self.stdin.read(1)
                if not ch or ch == "":
                    return
                if ch.isalpha():
                    return
        except Exception:                                       # noqa: BLE001
            return

    # ------------------------------------------------------------------ submit
    def _submit(self) -> None:
        with self._lock:
            line, self._buf = self._buf, ""
        self._write("\n")
        text = line.strip()
        if not text:
            self._write(self._prompt_text())
            return
        try:
            self._handle(text)
        except SteerError as exc:                               # a refusal, reported not swallowed
            self.rejected += 1
            self._write(f"  refused: {exc}{' — ' + exc.hint if exc.hint else ''}\n")
        except Exception as exc:                                # noqa: BLE001 - never into the loop
            self.rejected += 1
            self._write(f"  input ignored ({type(exc).__name__}: {exc}) — the build continues\n")
        self._write(self._prompt_text())

    def _handle(self, text: str) -> None:
        """One typed line → one posted note (or one named command). Data, never permission."""
        if text in ("/quit", "/exit", "/detach"):
            self.reason = "input closed by you (/quit) — the build continues"
            self._stop.set()
            return
        if text in ("/status", "/state"):
            self._status()
            return
        if text in ("/clear", "/drop"):
            n = self.inbox.clear() if hasattr(self.inbox, "clear") else 0
            self._write(f"  dropped {n} unread note(s) — delivered ones stay receipted\n")
            return
        if text in ("/help", "/?", "help", "?"):
            for line in usage_lines():
                self._write(line + "\n")
            return
        if text.startswith("/") and " " not in text and text not in COMMANDS:
            # Counted as a rejection, not just printed: `rejected` is the number that says the
            # operator tried to do something and the run did not do it.
            self.rejected += 1
            self._write(f"  not a command: {text} — try /help, or just type the guidance\n")
            return
        if text.startswith("/"):
            head, _, rest = text.partition(" ")
            kind = COMMANDS[head]
            body = rest.strip()
            if kind != "stop" and not body:
                self._write(f"  {head} needs a following phrase — nothing was sent\n")
                return
            if kind == "stop" and not body:
                body = "wind down after this feature (operator typed /stop)"
            self._post(kind, body)
            return
        self._post("note", text)

    def _post(self, kind: str, text: str) -> None:
        if kind not in KINDS:                                   # pragma: no cover - COMMANDS covers it
            raise SteerError(f"unknown kind {kind}", kind="steer",
                             hint="use one of: " + ", ".join(KINDS))
        self.inbox.post(kind, text, author=self.author)
        self.posted += 1
        self._receipt(kind, text)

    def _status(self) -> None:
        # The operator's console. When the run handed this lane a `status` callable
        # (`gamebuilder/console.py`) it answers the whole question — what the loop is doing, on
        # which feature, with how much of its clock and how much of the box left, what it has spent,
        # what it could not settle, what it last refused. Without one it still answers the one fact
        # this lane owns: its own queue.
        if self.status is not None:
            try:
                text = self.status()
            except Exception as exc:                            # noqa: BLE001 - never into the loop
                # The reason rides on the line (rule 20): a console that goes quiet because of a
                # bug is indistinguishable from a console with nothing to say.
                text = (f"  console unreadable ({type(exc).__name__}: {exc}) — reporting the "
                        f"queue alone\n")
            if text:
                self._write(text if text.endswith("\n") else text + "\n")
        state = {}
        try:
            state = self.inbox.queue_state() if hasattr(self.inbox, "queue_state") else {}
        except Exception as exc:                                # noqa: BLE001
            self._write(f"  queue unreadable ({type(exc).__name__})\n")
            return
        pending = int(state.get("pending") or 0)
        delivered = int(state.get("delivered") or state.get("receipts") or 0)
        self._write(f"  queued {pending} · delivered {delivered} · you posted {self.posted}\n")

    def _request_stop(self, why: str) -> None:
        """Ctrl-C must do what Ctrl-C always did — the loop's own soft stop, not a new idea of one."""
        if self.on_stop is not None:
            try:
                self.on_stop(why)
            except Exception as exc:                            # noqa: BLE001
                self._write(f"  stop request failed ({type(exc).__name__}) — Ctrl-C again\n")
        else:                                                   # pragma: no cover - cli always passes one
            self._write("\n  no loop to stop (input lane is standing alone)\n")

    # ------------------------------------------------------------------ raw tty
    def _enter_raw(self) -> None:
        if self._reader is not None or self._raw:
            return
        import termios
        import tty
        fd = self.stdin.fileno()
        self._raw_state = termios.tcgetattr(fd)
        tty.setcbreak(fd)                                       # char-at-a-time, signals still ours
        self._raw = True

    def _restore_raw(self) -> None:
        if not self._raw:
            return
        try:
            import termios
            termios.tcsetattr(self.stdin.fileno(), termios.TCSADRAIN, self._raw_state)
        except Exception:                                       # noqa: BLE001
            pass
        self._raw = False


def _is_tty(stream: Any) -> bool:
    try:
        return bool(stream and stream.isatty() and stream.fileno() >= 0)
    except Exception:                                           # noqa: BLE001
        return False



