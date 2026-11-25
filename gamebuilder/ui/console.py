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

from .guide import HUMAN, JOURNEY, plain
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
    Action("n", "start a new game from your idea (type the idea first)",
           ("new", "{idea}", "--dir", "{dir}"), "roadmap"),
    Action("1", "build the next feature with the team",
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
        self.idea: str = ""                        # the operator's idea, for `new`
        self.status_line: str = ""
        self.selected: str = ""
        #: injectable so the key loop is testable without a fake terminal (a test that fakes a tty
        #: tests the fake, not the loop)
        self.key_source: Callable[[], list[str]] | None = None

    # ------------------------------------------------------------------ data
    def snapshot(self) -> RunModel:
        factory = self._model_factory or (lambda ws: RunModel.build(ws))
        return factory(self.ws)

    # ------------------------------------------------------------ the guided flow
    #: The same table the browser panel draws — one flow, two screens, no second copy to drift.
    def steps(self) -> list[dict]:
        model = self.snapshot()
        facts = self._facts(model)
        out = []
        for n, st in enumerate(JOURNEY):
            asks = bool(st.run) and any(a.startswith("{") and "dir" not in a for a in st.run)
            out.append({"n": n, "ask": st.ask, "button": st.button, "why": st.why, "manual": st.manual,
                        "optional": st.optional, "needs_text": asks, "has_button": bool(st.run),
                        "done": facts.get(st.done),
                        "command": (" ".join(st.run).replace("{dir}", str(self.ws))
                                    .replace("{idea}", "<your idea>").replace("{note}", "<your note>")
                                    if st.run else st.manual and st.manual.split(":")[-1].strip())})
        return out

    def _facts(self, model: RunModel) -> dict[str, object]:
        """Which steps the *files* say are finished. The panel never remembers a button press.

        Measured on the read model already built for the screen, so the terminal and the browser
        cannot disagree about whether you have played your own game.
        """
        from ..core.evidence import LEDGER_FILE, EvidenceLedger

        root = self.ws / ".gamebuilder"
        facts: dict[str, object] = {"planned": None, "built": None, "look": None, "seen": None,
                                    "played": None, "shipped": None}

        def js(p):
            try:
                import json as _json
                data = _json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}
            return data if isinstance(data, dict) else {}

        plan = js(root / "roadmap.json")
        feats = plan.get("features") if isinstance(plan.get("features"), list) else []
        facts["planned"] = bool(feats)
        bible = js(root / "art_bible.json")
        if bible:
            facts["look"] = any(bible.get(k) for k in
                                ("palette", "references", "materials", "lighting", "camera", "feel"))
        try:
            records = [r for r in EvidenceLedger(root / LEDGER_FILE).records() if r.feature]
        except OSError:
            records = []
        if records:
            facts["built"] = any(r.green for r in records)
        try:
            from ..core.vision import review_is_current
            shots = sorted((root / "frames").glob("*.png"),
                           key=lambda q: q.stat().st_mtime, reverse=True) if (root / "frames").is_dir() else []
            if shots:
                facts["seen"] = any(review_is_current(p) for p in shots)
        except OSError:
            pass
        played = sorted((root / "playtest").glob("*.json")) if (root / "playtest").is_dir() else []
        if played:
            facts["played"] = bool(js(played[-1]))
        return facts

    def current_step(self) -> int:
        steps = self.steps()
        for i, st in enumerate(steps):
            if not st["done"] and not st["optional"]:
                return i
        return len(steps) - 1

    def run_step(self, n: int, text: str = "") -> tuple[int, str]:
        """Run one guided step through the same door as a typed command.

        A step with no button says so and says what to type instead; a step whose question has not
        been answered is refused, not guessed at. Guidance is data — taking a step never widens what
        any session is allowed to do.
        """
        try:
            step = JOURNEY[int(n)]
        except (ValueError, IndexError, TypeError):
            return 2, f"no step {n} — this flow has {len(JOURNEY)} steps"
        if not step.run:
            return 2, step.manual or f"{step.ask} has no button in this build"
        if any(a.startswith("{") and "dir" not in a for a in step.run):
            answer = (text or "").strip()
            if not answer:
                return 2, f"{step.ask} — type an answer first"
            for word in ("sudo ", "&&", ";", "|", "rm ", "curl ", "wget "):
                if word in answer.lower():
                    return 2, (f"that answer reads like a command, not a description. {step.ask} "
                               f"wants a sentence about the game")
        argv = [a.replace("{dir}", str(self.ws)).replace("{idea}", text.strip())
                 .replace("{note}", text.strip()) for a in step.run]
        return self.run_argv(argv)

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
        try:
            st = self.steps()[self.current_step()]
            if st["done"]:
                lines.append(f"{dim}everything the flow asks has been measured{reset}")
            elif st["has_button"] and not st["needs_text"]:
                lines.append(f"{bold}next{reset}  {st['ask']} — press {bold}↵{reset} "
                             f"{dim}({st['button']}){reset}")
            else:
                lines.append(f"{bold}next{reset}  {st['ask']} — type: "
                             f"{bold}gamebuilder {st['command']}{reset}")
        except Exception:                                    # a header may not take the screen down
            pass
        for name, sec in model.sections.items():
            # the operator's board speaks the operator's words; the developer view keeps the file
            # names, and both read the same rows — two vocabularies, never two facts
            label = HUMAN.get(name, name)
            head = f"{bold}{label}{reset}" if name != self.selected else f"{bold}[{label}]{reset}"
            lines.append(f"  {head} {dim}{sec.source}{reset}")
            if not sec.ok:
                lines.append(f"    {dim}— {sec.missing}{reset}")
                continue
            # Labels are translated, values are not: the read model writes its own sentences in
            # plain words, and a table rewriting them turns honest prose into word soup. Pad from
            # the labels actually printed — a translated key is longer than the technical one, and
            # a value welded to its label ("time spent waiting (10s)0.0") is a shrug, not a board.
            rows = [(plain(k), v) for k, v in sec.rows]
            pad = max([len(k) for k, _ in rows] + [18]) + 2
            for key, value in rows:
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

    #: the text the operator typed for a text-taking action — the idea for `new`, the guidance for
    #: `steer`. Data, never permission: no typed sentence widens a role or unlocks a tool.
    def argv_for(self, action: Action) -> list[str]:
        return [part.replace("{dir}", str(self.ws)).replace("{note}", self.note or "")
                .replace("{idea}", self.idea or "")
                for part in action.argv]

    def needs_text(self, action: Action) -> str:
        """Which placeholder still needs typing, or "" when the key can run as it stands."""
        if "{idea}" in action.argv and not (self.idea or "").strip():
            return "idea"
        if "{note}" in action.argv and not (self.note or "").strip():
            return "note"
        return ""

    def run_argv(self, argv: list[str]) -> tuple[int, str]:
        """The one door: an argv list from a table we own, through the CLI's parser.

        Keys and guided steps both end up here, so there is exactly one place a UI-initiated command
        enters the harness — and it is `cli.main`, with the guard, the jail, the watchdog admission,
        the one device seat and the journal in front of it. Nothing upstream of this method accepts a
        command line from a browser, a terminal, or a model.
        """
        runner = self.runner
        if runner is None:
            from ..cli import main as cli_main       # local import: cli builds this console
            runner = cli_main
        try:
            rc = int(runner(list(argv)) or 0)
        except SystemExit as exc:                     # argparse may exit; report, never crash the loop
            rc = int(exc.code or 0)
        except Exception as exc:                      # noqa: BLE001 - a dead action must not kill the loop
            return 1, f"{argv[0]} failed: {type(exc).__name__}: {exc}"
        self.selected = argv[0]
        return rc, f"{' '.join(argv[:1])} → exit {rc}"

    def run_action(self, key: str) -> tuple[int, str]:
        """One action, through the CLI's own parser. The return is (exit code, status line) — the
        console never executes a tool, a git command or an engine pass by itself."""
        action = next((a for a in ACTIONS if a.key == key), None)
        if action is None:
            return 2, f"no key '{key}' — the console only answers keys it advertises"
        missing = self.needs_text(action)
        if missing:
            return 2, f"that action needs {missing} first — type it in, then press the key"
        argv = self.argv_for(action)
        rc, msg = self.run_argv(argv)
        self.selected = action.section
        # The message the operator sees is the one the door produced: a crash sentence ("… failed:
        # ConnectionError: endpoint on fire") must survive, or the board reports "exit 1" for a
        # failure whose own sentence named the fix.
        return rc, msg if (rc and "failed" in msg) else f"{action.argv[0]} → exit {rc}"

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
            elif key in ("\r", "\n", "a"):
                # one key for the whole guided flow: it runs the step the screen is asking about
                self.status_line = self.run_step(self.current_step())[1]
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
