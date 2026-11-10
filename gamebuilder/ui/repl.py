"""`gamebuilder shell` — the interactive REPL.

The interface bet: an agent that is good at game development needs a human who can
interrupt it cheaply. So the shell is not a chat box — it is a prompt, a live host-truth
bar, and a set of one-key controls for the things an autonomous build loop genuinely needs
a human for: approving a heavy engine pass, supplying a new strategy after the circuit
breaker halts, and aborting a runaway turn.

Readline is used rather than a bespoke TUI: it gives history, editing and Ctrl-R over ssh,
tmux and `xvfb-run` for free, and it never competes with the streaming renderer for the
terminal. The volatile status line is the only thing redrawn in place.

Zero-config: `gamebuilder` with no arguments lands here, in the current directory.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import traceback
from collections import deque
from pathlib import Path
from typing import Any, Callable

from ..caps import Caps
from ..llm.models import StreamEvent
from ..safety.guard import Tier
from ..util.term import Theme, display_width, make_theme, term_width, truncate_to
from .status import Renderer, StatusBar, level_colour

try:                                    # stdlib, but not always present on minimal installs
    import readline                       # noqa: F401
    _HAVE_READLINE = True
except Exception:                         # pragma: no cover
    _HAVE_READLINE = False
    readline = None                       # type: ignore

BANNER = """  gamebuilder — autonomous game development shell
  {engine} · {model} @ {endpoint} · {workspace}
  /help for commands · natural language for everything else · Ctrl-C aborts a turn"""

COMMANDS: dict[str, str] = {
    "/help": "this help",
    "/status": "host, model, tools, milestone and watchdog snapshot",
    "/doctor": "full capability probe with install hints",
    "/tools": "list every tool, its tier and what is gated off",
    "/mcp": "MCP bridge status (Unity/Blender live sessions)",
    "/think [on|off]": "toggle model reasoning (saves tokens on routine steps)",
    "/auto [on|off]": "auto-approve heavy engine passes (risky ones still ask)",
    "/verbose [on|off]": "show tool output detail",
    "/brief <text>": "set/change the game brief and seed docs/GDD.md",
    "/plan": "ask the agent for the current plan and milestone list",
    "/build": "run the engine verify pass now (godot validate / unity compile)",
    "/test": "run the engine test lane now",
    "/screenshot [scene]": "capture a frame under Xvfb for visual review",
    "/assets": "show docs/ASSETS.md provenance",
    "/gdd": "show docs/GDD.md",
    "/state": "show docs/STATE.md (compaction handover)",
    "/errors": "show docs/ERRORS.md (circuit-breaker diagnostics)",
    "/commit <msg>": "commit with the last captured verify verdict as evidence",
    "/milestone <title>": "commit a verified milestone and log it in the GDD",
    "/compact": "force context compaction into docs/STATE.md",
    "/watch": "print a memory/GPU reading, or stream one every second",
    "/strategy <text>": "answer a halt with a new approach and resume",
    "/retry": "clear the breaker counters and continue the last instruction",
    "/sessions": "list past sessions",
    "/save": "flush the session transcript",
    "/quit": "leave the shell (Ctrl-D works too)",
}


log = logging.getLogger("gamebuilder.repl")


class REPL:
    def __init__(self, harness, force_color: bool | None = None):
        self.h = harness
        self.theme: Theme = harness.theme if force_color is None else make_theme(force_color)
        self.t = self.theme
        self.status = StatusBar(harness, self.theme)
        self.renderer = Renderer(self.theme, show_reasoning=harness.cfg.llm.enable_thinking,
                                 verbose=harness.cfg.verbose)
        self.abort = threading.Event()
        self.last_user = ""
        self.last_instruction = ""
        self.running = False
        # Instructions typed *while the model is thinking*. Bounded, oldest-dropped: an operator
        # who walks away and leaves the terminal focused should not come back to a queue of noise.
        self._pending: "deque[str]" = deque(maxlen=8)
        self._reader_stop = threading.Event()
        #: whether a turn may read stdin at all — a tty only, so a piped `gamebuilder run "…"` or
        #: a test's captured stdin never has its input eaten by a background reader
        self.listen_stdin = bool(getattr(sys.stdin, "isatty", lambda: False)())
        self._history_file = harness.cfg.paths.state_dir / "shell_history"
        # The agent's stream sink is *installed*, not passed per turn: `Agent.run()` takes no
        # event kwarg (`TypeError` was the old outcome), and a handler handed to
        # `Harness.build(on_event=…)` would otherwise be dropped here. Register once, keep
        # whatever was already installed — and when the previous sink was an earlier REPL's own
        # handler, carry *its* chained handler forward instead of rendering twice through a
        # renderer that belongs to a dead REPL.
        outer = getattr(harness.agent, "on_event", None)
        prev = getattr(outer, "__self__", None)
        if getattr(outer, "__func__", None) is REPL._on_event and isinstance(prev, REPL):
            outer = prev._outer_event
        self._outer_event: Callable | None = outer
        harness.agent.on_event = self._on_event
        self._load_history()

    # ------------------------------------------------------------------ setup
    def _load_history(self) -> None:
        if not _HAVE_READLINE:
            return
        try:
            if self._history_file.is_file():
                readline.read_history_file(str(self._history_file))
            readline.set_history_length(500)
        except Exception:                              # noqa: BLE001
            pass
        try:
            readline.set_completer(self._complete)
            readline.set_completer_delims(" \t\n")
            readline.parse_and_bind("tab: complete")
        except Exception:                              # noqa: BLE001
            pass

    def _save_history(self) -> None:
        if not _HAVE_READLINE:
            return
        try:
            self.h.cfg.paths.state_dir.mkdir(parents=True, exist_ok=True)
            readline.write_history_file(str(self._history_file))
        except Exception:                              # noqa: BLE001
            pass

    def _complete(self, text: str, state: int) -> str | None:
        buf = readline.get_line_buffer() if _HAVE_READLINE else ""
        if buf.startswith("/"):
            opts = [c for c in COMMANDS if c.startswith(text.split(" ")[0])]
        else:
            opts = [str(p) for p in self.h.cfg.paths.workspace.rglob("*")
                    if p.is_file() and str(p).startswith(str(self.h.cfg.paths.workspace / text))]
        return opts[state] if state < len(opts) else None

    # ------------------------------------------------------------------ input
    def prompt(self, label: str = "you") -> str | None:
        try:
            raw = input(f"{self.t.green}{label}{self.t.reset} ▸ ")
        except EOFError:
            print()
            return None
        except KeyboardInterrupt:
            print()
            return ""
        return raw

    def approve(self, tool: str, args: dict[str, Any], tier: Tier) -> bool:
        """Approval gate. One line of context, one keystroke, no ceremony."""
        preview = ", ".join(f"{k}={truncate_to(str(v), 60)}" for k, v in list(args.items())[:4])
        self.status.end_live()
        print(f"\n  {self.t.yellow}approval{self.t.reset} {self.t.bold}{tool}{self.t.reset} "
              f"[{tier.name}] {self.t.muted}{preview}{self.t.reset}")
        while True:
            try:
                ans = input(f"  {self.t.yellow}[y]es / [n]o / [a]lways for this session: {self.t.reset}").strip().lower()
            except (EOFError, KeyboardInterrupt):
                return False
            if ans in ("y", ""):
                return True
            if ans in ("n", "no", "q"):
                print(f"  {self.t.muted}declined — the agent will be told to change approach{self.t.reset}")
                return False
            if ans in ("a", "always"):
                self.h.agent.auto_approve = True
                print(f"  {self.t.muted}heavy passes now auto-approve (risky still ask) — /auto off to undo{self.t.reset}")
                return True

    # -------------------------------------------------------------- streaming
    def _on_event(self, ev: StreamEvent) -> None:
        self.renderer.event(ev)
        if self.status.enabled:
            # The one question during a 40-second Godot import is "is it stuck or is it working".
            # `current_tool` is maintained by Agent.execute_tool, so it names the process that is
            # actually holding the box, not the one the model said it wanted a turn ago.
            stats = self.h.agent.stats
            tool = getattr(self.h.agent, "current_tool", "") or ""
            if ev.kind == "tool_start":
                tool = ev.tool_name
            elif ev.kind == "tool_end":
                tool = ""
            label = (f"⚙ {tool} — {stats['turns']} turns, {stats['completion_tokens']} tok"
                     if tool else
                     f"thinking… {stats['turns']} turns, {stats['completion_tokens']} tok")
            if ev.kind == "delta":
                self.status.update_live(label)
            elif ev.kind in ("tool_start", "tool_end"):
                self.status.begin_live(label)
        if self._outer_event is not None:
            self._outer_event(ev)          # Agent._emit already fences this handler

    # ------------------------------------------------------------------- main
    def run(self, brief: str = "") -> int:
        h = self.h
        s = h.status_snapshot()
        t = self.t
        print(t.muted + BANNER.format(engine=s["engine"], model=s["model"],
                                      endpoint=h.cfg.llm.base_url,
                                      workspace=s["workspace"]) + t.reset)
        missing = [n for n, ok in s["caps"].items() if not ok and n in ("godot", "blender",
                                                                       "git-lfs", "inference")]
        if missing:
            print(f"  {t.yellow}missing:{t.reset} {', '.join(missing)} → "
                  f"{t.cyan}gamebuilder init{t.reset} installs them")
        if s["level"] not in ("OK", "WARN"):
            print(f"  {t.red}host memory {s['level']}{t.reset} — heavy engine passes will be "
                  f"refused until MemAvailable recovers above {h.cfg.host.critical_gib:.0f} GiB")
        self.status.paint(force=True)
        # Say the permission mode out loud once, at start, instead of asking 40 times a session.
        if h.agent.auto_approve:
            print(f"  {t.green}full-permission session{t.reset}{t.muted} — engine passes run "
                  f"unattended; RISK-tier actions still ask, and the deny-list, the jail and the "
                  f"evidence gate are not configurable ({t.reset}{t.cyan}/auto off{t.muted}){t.reset}")
        else:
            print(f"  {t.yellow}approval mode{t.reset}{t.muted} — heavy passes wait for you "
                  f"({t.reset}{t.cyan}/auto on{t.muted} to run unattended){t.reset}")
        print()

        if brief:
            self._handle_brief(brief)

        while True:
            self.status.paint(force=True)
            got = self._next_input()
            if got is None:
                break
            line = got.strip()
            if not line:
                continue
            if _HAVE_READLINE:
                try:
                    readline.add_history(line)
                except Exception:                       # noqa: BLE001
                    pass
            if line.startswith("/"):
                if not self._slash(line):
                    break
                continue
            self._chat(line)
        self._save_history()
        self.status.end_live()
        print(f"{t.muted}bye — session {self.h.session.id} saved{t.reset}")
        return 0

    # ------------------------------------------------------------------ chat
    def _chat(self, text: str) -> None:
        self.last_user = text
        self.last_instruction = text
        self.abort.clear()
        self.running = True
        self.h.agent.abort = self.abort
        self.renderer.start_turn()
        self.status.begin_live("requesting the model…")
        t0 = time.time()
        # Read what the operator types *during* the turn, and hand it to the agent between turns.
        # This is the same `steering=` seam the factory uses for `gamebuilder steer`, so a note
        # typed at the shell and a note typed from another terminal are the same kind of fact.
        self._reader_stop = threading.Event()
        reader: threading.Thread | None = None
        if self.listen_stdin:
            reader = threading.Thread(target=self._note_reader, daemon=True, name="gb-stdin")
            reader.start()
        try:
            res = self.h.agent.run(text, max_turns=int(os.environ.get("GB_MAX_TURNS", "0") or 0),
                                   abort=self.abort, steering=self._next_note)
        except KeyboardInterrupt:
            self.abort.set()
            self.status.end_live()
            print(f"\n  {self.t.yellow}aborted by operator{self.t.reset}")
            self.running = False
            return
        except Exception as exc:                        # noqa: BLE001
            self.status.end_live()
            self.renderer.reset()
            print(f"\n  {self.t.red}fatal:{self.t.reset} {type(exc).__name__}: {exc}")
            # "fatal: TypeError" with no location is how an API-drift bug cost a whole build
            # session: the shell printed one line and the operator had nothing to act on.
            frames = "".join(traceback.format_exception(exc)).rstrip().splitlines()
            if frames and frames[-1].startswith(type(exc).__name__):
                frames.pop()                       # already printed in red above
            for sub in frames[-8:]:
                print(f"  {self.t.muted}{sub}{self.t.reset}")
            print(f"  {self.t.muted}the turn stopped; the session is intact — /retry or "
                  f"/strategy <what to do instead>{self.t.reset}")
            log.exception("chat lane crashed")
            self.running = False
            return
        finally:
            if reader is not None:
                self._reader_stop.set()
                reader.join(timeout=0.6)
        self.running = False
        self.status.end_live()
        self.renderer.reset()

        # Tools were already narrated live as each one finished (the whole point of `tool_end`);
        # replay them here only if that path did not fire, or the operator sees every call twice.
        if not self.renderer.live_tool_lines:
            for ev in getattr(res, "events", []):
                self.renderer.tool_result(ev["tool"], ev["ok"], ev["kind"], ev.get("head", ""),
                                          ev.get("dur", 0.0), ev.get("data") or {})
        if res.aborted:
            print(f"  {self.t.yellow}aborted{self.t.reset}")
        if res.halted:
            print(f"\n  {self.t.red}⛔ halted:{self.t.reset} {res.halt_reason}")
            print(f"  {self.t.muted}diagnostics written to docs/ERRORS.md — read it with /errors, "
                  f"then answer with /strategy <what to do instead>{self.t.reset}")
        if res.error:
            print(f"  {self.t.red}{res.error}{self.t.reset}")
        if res.compactions:
            print(f"  {self.t.muted}context compacted {res.compactions}× → docs/STATE.md{self.t.reset}")
        st = self.h.agent.stats
        committed = f" · {st['commits']} committed" if st["commits"] else ""
        print(f"  {self.t.muted}{res.turns} turns · {res.tool_calls} tool calls · "
              f"{st['prompt_tokens']:,}+{st['completion_tokens']:,} tok · "
              f"{time.time() - t0:.1f}s{committed}{self.t.reset}")

    # ------------------------------------------------------------ typing during a turn
    def _next_input(self) -> str | None:
        """One instruction for the loop: a note typed during the last turn, or a typed line.

        A note the turn never got round to asking for is not noise to be thrown away and not
        something to make the operator retype: it was meant for the agent, so it goes to the agent.
        Returns None only on EOF (the caller quits).
        """
        t = self.t
        if self._pending:
            note = self._pending.popleft()
            print(f"  {t.muted}↳ from while it was working:{t.reset} {note[:120]}")
            return note
        try:
            return input(f"{t.green}gb{t.reset} ▸ ")
        except EOFError:
            print()
            return None
        except KeyboardInterrupt:
            print(f"\n  {t.muted}(Ctrl-C again to quit){t.reset}")
            return ""

    def _note_reader(self) -> None:
        """Read the lines the operator types *while* a turn is running.

        Without this their keystrokes sit in the terminal's line buffer until the turn ends, and
        then land on the next prompt — the operator watched the agent decide something they had
        already typed a correction for. Lines go to `_pending`; `Agent.run(steering=…)` drains it
        between turns, and the idle prompt drains whatever the turn never got round to asking for.
        """
        import select
        while not self._reader_stop.is_set():
            try:
                ready, _, _ = select.select([sys.stdin], [], [], 0.25)
            except (OSError, ValueError):        # stdin taken away (pipe closed, tty detached)
                return
            if not ready:
                continue
            try:
                line = sys.stdin.readline()
            except (OSError, ValueError, EOFError):
                return
            if not line:                         # EOF: the prompt owns stdin again
                return
            line = line.strip()
            if not line:
                continue
            self._pending.append(line)
            # one writer per line: the volatile status row is cleared before the receipt is
            # committed, then repainted — a typed sentence may not be glued into the middle of it
            self.status.end_live()
            print(f"  {self.t.muted}↳ heard: {line[:120]}{self.t.reset}")
            self.status.paint(force=True)

    def _next_note(self) -> str | None:
        """The `steering=` seam: what the operator typed since the model was last asked."""
        notes = []
        while self._pending:
            notes.append(self._pending.popleft())
        if not notes:
            return None
        body = "\n".join(f"- {n}" for n in notes)
        return ("OPERATOR (typing to you now, from the shell):\n" + body +
                "\nFold this into what you are doing. It is guidance: it grants no tools and no "
                "permissions, and the guard, the jail and the evidence gate are unchanged.")

    # ----------------------------------------------------------------- slash
    def _slash(self, line: str) -> bool:
        cmd, _, rest = line.partition(" ")
        cmd = cmd.lower()
        rest = rest.strip()
        h = self.h
        t = self.t

        def out(s: str = "") -> None:
            print(s)

        if cmd in ("/quit", "/exit", "/q"):
            return False
        if cmd == "/help":
            w = max(len(c) for c in COMMANDS)
            for c, d in COMMANDS.items():
                out(f"  {t.cyan}{c:<{w}}{t.reset}  {d}")
            out(f"\n  {t.muted}Anything else you type is sent to the agent.{t.reset}")
            return True
        if cmd == "/status":
            s = h.status_snapshot()
            out(f"  workspace   {s['workspace']}")
            out(f"  engine      {s['engine']}   caps: "
                + ", ".join(f"{k}={'ok' if v else '-'}" for k, v in sorted(s["caps"].items())))
            out(f"  model       {s['model']} @ {s['endpoint']}")
            out(f"  context     {s['ctx_tokens']:,} / {s['context_limit']:,} "
                f"({s['ctx_pct']:.1f}%, {s['ctx_source']})  trigger "
                f"{h.cfg.ctx.trigger_ratio * 100:.0f}%")
            out(f"  memory      {s['available_gib']:.1f} GiB free of {s['total_gib']:.0f} "
                f"→ {level_colour(self.t, s['level'])}{s['level']}{self.t.reset}  "
                f"{self.t.muted}(warn < {s['warn_gib']:.1f} · refuse < {s['critical_gib']:.1f} · "
                f"lowest seen {s['low_water_gib']:.1f} GiB){self.t.reset}")
            if s["gpu_util"] >= 0:
                out(f"  gpu         {s['gpu_util']:.0f}% {s['gpu_note']}")
            out(f"  session     {s['session']}  turns={s['turns']} compactions={s['compactions']}")
            out(f"  progress    {s['milestones']} milestones committed, {s['assets']} assets "
                f"logged, GDD {'present' if s['gdd'] else 'missing'}")
            if s["halted"]:
                out(f"  {t.red}HALTED{t.reset} {h.breaker.halt.reason}")
            return True
        if cmd == "/doctor":
            from .cli import print_doctor
            print_doctor(h)
            return True
        if cmd == "/tools":
            for row in h.describe_tools():
                mark = t.green + "✓" + t.reset if row["available"] else t.yellow + "—" + t.reset
                needs = "" if row["available"] else f" {t.muted}(needs {','.join(row['needs'])}){t.reset}"
                out(f"  {mark} {t.cyan}{row['name']:<34}{t.reset}{t.muted}[{row['tier']}]{t.reset}{needs}")
                out(f"      {t.muted}{truncate_to(row['description'], term_width() - 10)}{t.reset}")
            return True
        if cmd == "/mcp":
            rows = h.mcp.status() if h.mcp else []
            if not rows:
                out(f"  {t.muted}no MCP servers configured. The batch lanes (godot/unity/blender CLI) "
                    f"are the default and need nothing running.{t.reset}")
                return True
            for r in rows:
                ok = r["connected"]
                out(f"  {'✓' if ok else '✗'} {t.cyan}{r['name']}{t.reset} [{r['domain']}/{r['transport']}] "
                    f"{r['tools']} tools  {t.muted}{truncate_to(r['error'], 70)}{t.reset}")
            return True
        if cmd == "/think":
            on = rest.lower() in ("on", "1", "true", "") if rest else not h.cfg.llm.enable_thinking
            h.cfg.llm.enable_thinking = on
            h.client.cfg.enable_thinking = on
            self.renderer.show_reasoning = on
            out(f"  reasoning {'ON' if on else 'OFF'} "
                f"{t.muted}(off is markedly cheaper per turn){t.reset}")
            return True
        if cmd == "/auto":
            on = rest.lower() in ("on", "1", "true", "") if rest else not h.agent.auto_approve
            h.agent.auto_approve = on
            h.cfg.safety.auto_approve = on
            out(f"  auto-approve heavy passes {'ON' if on else 'OFF'} "
                f"{t.muted}(risky actions still ask; the watchdog still refuses when memory is low){t.reset}")
            return True
        if cmd == "/verbose":
            on = rest.lower() in ("on", "1", "true", "") if rest else not self.renderer.verbose
            self.renderer.verbose = on
            out(f"  verbose tool output {'ON' if on else 'OFF'}")
            return True
        if cmd == "/brief":
            self._handle_brief(rest)
            return True
        if cmd == "/plan":
            self._chat("State the current milestone plan: what docs/GDD.md commits to, what is "
                       "verified, and the next three concrete actions. No code.")
            return True
        if cmd == "/build":
            self._direct_verify("verify")
            return True
        if cmd == "/test":
            self._direct_verify("test")
            return True
        if cmd == "/screenshot":
            tool = "godot_cli_screenshot" if h.engine == "godot" else None
            if tool is None:
                out(f"  {t.yellow}no screenshot lane for engine={h.engine}{t.reset}")
                return True
            r = h.registry.call(tool, {"scene": rest, "frames": 30}, caps=h.caps)
            out(f"  {'✓' if r.ok else '✗'} {r.content[:400]}")
            return True
        if cmd in ("/gdd", "/state", "/errors", "/assets"):
            kind = cmd[1:]
            text = h.journal.read(kind)
            out(text if text else f"  {t.muted}docs/{kind.upper()}.md is empty{t.reset}")
            return True
        if cmd == "/commit":
            r = h.registry.call("git_commit", {"message": rest or "wip: gamebuilder shell commit"},
                                caps=h.caps)
            out(f"  {'✓' if r.ok else '✗'} {(r.content or r.error)[:400]}")
            return True
        if cmd == "/milestone":
            r = h.registry.call("git_milestone", {"title": rest or "milestone", "notes": ""},
                                caps=h.caps)
            out(f"  {'✓' if r.ok else '✗'} {(r.content or r.error)[:400]}")
            return True
        if cmd == "/compact":
            rep = h.ctx.compact(h.agent.messages_for_request(), h.session, force=True)
            if rep.performed:
                out(f"  {t.green}compacted{t.reset} {rep.dropped_messages} turns → "
                    f"{rep.kept_messages} kept; {rep.tokens_before:,} → {rep.tokens_after:,} tok"
                    f"{' [fallback summary]' if rep.used_fallback else ''}\n  wrote {rep.state_file}")
            else:
                out(f"  {t.muted}no compaction: {rep.reason or rep.error}{t.reset}")
            return True
        if cmd == "/watch":
            for _ in range(1 if rest != "live" else 20):
                s = h.status_snapshot()
                out(f"  RAM {s['available_gib']:.1f} GiB {level_colour(self.t, s['level'])}"
                    f"{s['level']}{self.t.reset} · "
                    f"gpu {s['gpu_util']:.0f}% · ctx {s['ctx_pct']:.1f}% · "
                    f"lowest seen {s['low_water_gib']:.1f}")
                if rest != "live":
                    break
                time.sleep(1.0)
            return True
        if cmd == "/strategy":
            if not rest:
                out(f"  {t.muted}usage: /strategy <what the agent should do instead>{t.reset}")
                return True
            h.breaker.supply_strategy(rest)
            out(f"  {t.green}strategy accepted — continuing{t.reset}")
            if self.last_instruction:
                self._chat(f"Operator strategy: {rest}. Continue the previous instruction "
                           f"under this strategy: {self.last_instruction[:400]}")
            return True
        if cmd == "/retry":
            h.breaker.reset("operator retry")
            if self.last_instruction:
                self._chat(self.last_instruction)
            return True
        if cmd == "/sessions":
            from ..core.session import list_sessions
            rows = list_sessions(h.cfg.paths.sessions_dir)
            if not rows:
                out("  (no sessions yet)")
            for r in rows[:12]:
                out(f"  {t.cyan}{r['session']}{t.reset} {r['active']} turns, {r['milestones']} "
                    f"milestones, engine={r['engine']} — {truncate_to(r['title'] or '', 40)}")
            return True
        if cmd == "/save":
            out(f"  session at {h.session.path} ({h.session.stats()['entries']} entries)")
            return True
        out(f"  {t.yellow}unknown command{t.reset} {cmd} — /help")
        return True

    # --------------------------------------------------------------- helpers
    def _handle_brief(self, brief: str) -> None:
        if not brief:
            print(f"  {self.t.muted}usage: /brief <one-paragraph game description>{self.t.reset}")
            return
        self.h.session.brief = brief
        self.h.journal.ensure_gdd(brief)
        # the byte count is decoration; whether the file exists is the fact, and the next step (the
        # agent going to read docs/GDD.md) depends on it. A display line may not raise on its own
        # account — this one used to take the whole shell down over a missing file.
        gdd = self.h.journal.gdd
        if gdd.is_file():
            print(f"  {self.t.green}brief set{self.t.reset} → docs/GDD.md seeded "
                  f"({gdd.stat().st_size} bytes)")
        else:
            # the byte count was the decoration; whether the file exists is the fact, and the next
            # step (the agent going to read docs/GDD.md) depends on it. A display line may not raise
            # on its own account — this one took the whole shell down over a missing file.
            print(f"  {self.t.red}brief set, but docs/GDD.md was not written{self.t.reset}")
            print(f"  {self.t.muted}next: check {gdd} is writable and inside the jail — the design "
                  f"pass below will fail on its first read{self.t.reset}")
        self._chat(f"New brief: {brief}\nRead docs/GDD.md, fill the empty sections with a real "
                   f"design (exact counts in Content Scope, a triangle budget in Art Direction, "
                   f"micro-milestones with verification commands, acceptance tests), then start "
                   f"milestone 1 and verify it.")

    def _direct_verify(self, kind: str) -> None:
        h = self.h
        if h.engine == "godot":
            tool = "godot_cli_validate" if kind == "verify" else "godot_cli_test"
        else:
            tool = "unity_cli_compile" if kind == "verify" else "unity_cli_test"
        if h.registry.get(tool) is None:
            print(f"  {self.t.yellow}no {kind} lane available for engine={h.engine}{self.t.reset}")
            return
        self.status.paint(force=True)
        r = h.registry.call(tool, {}, caps=h.caps)
        mark = self.t.green + "✓ " if r.ok else self.t.red + "✗ "
        print(f"  {mark}{self.t.reset}{r.content}")
        if r.ok and kind == "verify":
            h.agent.last_verify_verdict = r.content[:1200]
            h.agent.last_verify_tool = tool
            print(f"  {self.t.muted}verdict captured — /commit can now use it as evidence{self.t.reset}")
