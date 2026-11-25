"""The operator's console — the same controls as the CLI, in a key loop instead of a keyboard line.

Why this exists (v2.0): the harness has been driveable from a command line only. The UI is not a
second implementation of anything: every panel comes from `ui/viewmodel.py` (the one read model
the CLI screens use too), and every action is one existing `gamebuilder <subcommand>` invocation
through `cli.main()`, so the guard, the jail, the watchdog admission, the device seat and the
journal all still run — an action that skipped them would be a way around the safety model
dressed up as a button.

Two rules the file is built to make unbreakable:

* **the console may not reach what the CLI makes you ask for.** No push, no rollback, no shell, no
  commit: those are `Tier.RISK` / audited-lane operations, and a button with no `y` in front of it
  is the wrong UI for them (AGENTS.md: RISK is never auto-approved, and push is opt-in plain-only).
  `tests/test_ui_console.py` scans this table and fails on any action that could get there.
* **off a TTY it is not a UI.** No escapes, no thread, no wait for a key — `gamebuilder console
  --once` prints the same rows to stdout and exits, which is what makes the whole screen testable
  in a suite that has no terminal (and what keeps a piped run from hanging).

Keys are single characters, and `q`/Ctrl-C quits. Nothing here takes the GPU seat or calls the
model: the seat is one, and a status panel that contends with the pass it is reporting on is a
worse instrument, not a better one.
"""

from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .viewmodel import RunModel, Section

#: Keys the console answers. Every entry maps to one argv list handed to `cli.main()` — the same
#: parser the operator types into, so a console action and a typed command cannot drift apart.
@dataclass(frozen=True)
class Action:
    key: str
    label: str
    argv: tuple[str, ...]                 # placeholders: {dir} is substituted with the workspace
    section: str = ""                     # panel this action is about (highlighted after running)


#: The whole control surface. Deliberately short: `push`, `snapshot --rollback`, `git_*` and the
#: shell lane are missing on purpose, and `tests/test_ui_console.py` fails if they appear.
ACTIONS: tuple[Action, ...] = (
    Action("r", "refresh the whole board", ("status", "--dir", "{dir}", "--json"), "status"),
    Action("1", "run one feature through the team",
           ("factory", "--dir", "{dir}", "--features", "1"), "roadmap"),
    Action("2", "steer the running loop (post guidance)",
           ("steer", "--dir", "{dir}", "{note}"), "steer"),
    Action("3", "what the queue will settle next", ("gaps", "--dir", "{dir}"), "gaps"),
    Action("4", "what 'better' currently means", ("objective", "--dir", "{dir}"), "objective"),
    Action("5", "what the box will afford right now", ("host", "--dir", "{dir}"), "host"),
    Action("6", "the evidence behind the last claim", ("evidence", "--dir", "{dir}"), "evidence"),
    Action("7", "the team's own bill", ("status", "--dir", "{dir}"), "team"),
)

#: Subcommands that stay on the command line, each with the reason it stays there. The parity test
#: walks the real parser and demands a reason for every omission, so "we never got to it" cannot
#: become "the UI does not support it" silently.
CLI_ONLY: dict[str, str] = {
    "init": "provisioning a machine is one deliberate act with a sudo prompt, not a key press",
    "doctor": "boots engines to measure them; that is a seat-taking pass, not a panel",
    "run": "a one-shot brief is what the shell is for; the console supervises, it does not brief",
    "shell": "an interactive tool loop needs its own approvals on its own line",
    "godot": "engine passes take the one device seat; a button must not queue them casually",
    "assets": "vendoring a file writes it into the project — the receipt lane stays explicit",
    "art": "authoring the look target changes every future visual verdict; type it deliberately",
    "acceptance": "agreeing criteria is a contract with the operator, not a shortcut",
    "snapshot": "rollback is Tier.RISK: never a button with no prompt behind it",
    "vision": "a frame review is a completion; console refreshes must cost nothing",
    "tools": "a catalogue dump is a pipe, not a screen",
    "sessions": "transcript browsing is a pager's job",
    "roadmap": "hand-editing the plan is the same deliberate act as writing the brief",
    "autopilot": "an unattended loop that never stops is started on purpose, from a shell",
    "steer": "reachable for guidance only (its positional sentence); --extend/--stop/--skip stay typed",
    "console": "itself",
}


class Console:
    """A key loop over the read model. Rendering is pure, so the screen is testable without a tty."""

    def __init__(self, workspace: Path | str, *, theme=None, runner: Callable[[list[str]], int] | None = None,
                 model_factory: Callable[[Path], RunModel] | None = None,
                 stdin=None, stdout=None) -> None:
        self.ws = Path(workspace).expanduser().resolve()
        self.theme = theme
        self.runner = runner                       # None → cli.main, injected in tests
        self._model_factory = model_factory
        self.stdin = stdin if stdin is not None else sys.stdin
        self.stdout = stdout if stdout is not None else sys.stdout
        self.note: str = ""                        # the operator's next steer note
        self.status_line: str = ""
        self.selected: str = ""
        #: injectable so the key loop is testable without a fake terminal (a test that fakes a tty
        #: tests the fake, not the loop)
        self.key_source: Callable[[], list[str]] | None = None

    # ------------------------------------------------------------------ data
    def snapshot(self) -> RunModel:
        factory = self._model_factory or (lambda ws: RunModel.build(ws))
        return factory(self.ws)

    # ------------------------------------------------------------ rendering
    def render(self, model: RunModel | None = None, *, width: int = 100) -> list[str]:
        model = model or self.snapshot()
        t = self.theme
        dim = getattr(t, "muted", "") if t else ""
        bold = getattr(t, "bold", "") if t else ""
        reset = getattr(t, "reset", "") if t else ""
        lines: list[str] = [f"{bold}gamebuilder — {self.ws}{reset}",
                            f"{dim}built {time.strftime('%H:%M:%S', time.localtime(model.built_at))}"
                            f" · {len(model.sections)} panels{reset}"]
        for name, sec in model.sections.items():
            head = f"{bold}{name}{reset}" if name != self.selected else f"{bold}[{name}]{reset}"
            lines.append(f"  {head} {dim}{sec.source}{reset}")
            if not sec.ok:
                lines.append(f"    {dim}— {sec.missing}{reset}")
                continue
            pad = max([len(k) for k, _ in sec.rows] + [18]) + 2
            for key, value in sec.rows:
                # Width from the rows being printed, not a constant: a long label welded to its
                # value ("completions in flight0") is the difference between a board and a shrug.
                lines.append(f"    {dim}{key:<{pad}}{reset}{value}")
            if sec.unknown:
                # Absence gets its own line and the word "not measured": a panel that silently
                # drops what it could not read is how a broken game looks finished.
                lines.append(f"    {dim}not measured: {', '.join(sec.unknown[:8])}{reset}")
        lines.append(f"{dim}keys:{reset} "
                     + "  ".join(f"{a.key}={a.label}" for a in ACTIONS if a.key != "r"))
        lines.append(f"{dim}r=refresh  q=quit{reset}")
        if self.status_line:
            lines.append(f"{dim}last action:{reset} {self.status_line}")
        return [l[: width * 2] for l in lines]      # rows are wrapped by the terminal, not here

    def render_text(self, model: RunModel | None = None) -> str:
        """The off-TTY plane: the same rows, no escapes at all."""
        return "\n".join(self.render(model))

    def to_json(self, model: RunModel | None = None) -> str:
        import json
        return json.dumps((model or self.snapshot()).to_dict(), indent=1, default=str)

    # ---------------------------------------------------------------- input
    def actions(self) -> tuple[Action, ...]:
        return ACTIONS

    def argv_for(self, action: Action) -> list[str]:
        return [part.replace("{dir}", str(self.ws)).replace("{note}", self.note or "")
                for part in action.argv]

    def run_action(self, key: str) -> tuple[int, str]:
        """One action, through the CLI's own parser. The return is (exit code, status line) — the
        console never executes a tool, a git command or an engine pass by itself."""
        action = next((a for a in ACTIONS if a.key == key), None)
        if action is None:
            return 2, f"no key '{key}' — the console only answers keys it advertises"
        if "{note}" in action.argv and not (self.note or "").strip():
            return 2, "that action needs a note first (type it, then press the key)"
        argv = self.argv_for(action)
        runner = self.runner
        if runner is None:
            from ..cli import main as cli_main       # local import: cli builds this console
            runner = cli_main
        try:
            rc = int(runner(list(argv)) or 0)
        except SystemExit as exc:                     # argparse may exit; report, never crash the loop
            rc = int(exc.code or 0)
        except Exception as exc:                      # noqa: BLE001 - a dead action must not kill the loop
            rc, self.selected = 1, action.section
            return rc, f"{action.argv[0]} failed: {type(exc).__name__}: {exc}"
        self.selected = action.section
        return rc, f"{action.argv[0]} → exit {rc}"

    # ------------------------------------------------------------------ loop
    def once(self, *, as_json: bool = False) -> int:
        model = self.snapshot()
        print(self.to_json(model) if as_json else self.render_text(model))
        return 0

    def loop(self, *, interval: float = 3.0, max_ticks: int = 0) -> int:
        """Raw-mode key loop. Off a TTY this prints one snapshot and returns — a UI that blocks
        reading a pipe is a hung factory job, not a UI."""
        if not _tty(self.stdin) or not _tty(self.stdout):
            return self.once()
        keys = self.key_source() if self.key_source else \
            self._read_keys(interval=interval, max_ticks=max_ticks)
        clear = "\x1b[2J\x1b[H"                        # this stream is a tty: escapes are legal
        for key in keys:
            self.stdout.write(clear)
            if key in ("q", "Q", "\x03", "\x1b"):
                break                                    # one exit key, and it always works
            if key == "r":
                self.status_line = ""
            elif key in ("1", "2", "3", "4", "5", "6", "7"):
                self.status_line = self.run_action(key)[1]
            for line in self.render():
                self.stdout.write(line + "\n")
            self.stdout.flush()
        return 0

    def _read_keys(self, *, interval: float, max_ticks: int) -> list[str]:
        """Blocking key reader, factored out so the loop above can be driven from a test with a
        scripted key list instead of a fake terminal."""
        import select
        import termios
        import tty as tty_mod

        keys: list[str] = []
        fd = self.stdin.fileno()
        old = termios.tcgetattr(fd)
        deadline = time.monotonic() + 30 * 60            # never wait forever on a quiet box
        try:
            tty_mod.setraw(fd)
            while True:
                if max_ticks and len(keys) >= max_ticks:
                    break
                readable, _, _ = select.select([fd], [], [], interval)
                if not readable:
                    if time.monotonic() > deadline:
                        break
                    keys.append("")                       # a repaint tick
                    continue
                ch = self.stdin.read(1)
                if not ch:
                    break
                keys.append(ch)
                if ch in ("q", "Q", "\x03", "\x1b"):
                    break
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        return keys


def _tty(stream) -> bool:
    try:
        return bool(stream.isatty())
    except Exception:                                   # noqa: BLE001 - a pipe has no opinion
        return False


def console_command(workspace: Path | str, *, once: bool = False, as_json: bool = False,
                    interval: float = 3.0, theme=None, runner=None) -> int:
    c = Console(workspace, theme=theme, runner=runner)
    if once or as_json:
        return c.once(as_json=as_json)
    return c.loop(interval=interval)
