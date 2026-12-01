"""The command line: one command, `gamebuilder autodiscovery`, plus flags.

Why it is this small. The harness used to ship 24 subcommands, and the extra 23 were an operator
convenience that quietly created a second control plane: `status` that could invent the thing it
reported, `gaps`/`objective`/`host` that re-read instruments nobody had measured, `steer` that had to
guess what a process in another terminal was doing, and a cockpit that re-implemented half of it in
JavaScript. Everything a run needs to *decide* lives in lane modules behind the guard, the jail, the
memory admission and the single GPU seat; everything a run needs to *say* lives in `feed.py` and
`report.py`. What is left for a CLI is the door.

Usage, in full:

    gamebuilder autodiscovery ["<what the game should be>"] [flags]
    gamebuilder --help

Interactive steering is not a mode you enter and leave: while the run is going, **the terminal below
the log is the steering input** (`gamebuilder/input_lane.py`). A typed sentence is guidance posted to
the receipted inbox the loop drains at its seams — it can change what gets built next, never what the
role is permitted to do.

Exit codes are part of the interface, because these runs are supervised by other processes:

    0  the run finished (or `--dry-run` answered the question)
    1  the run ran and did not get there / a live run already owns this directory
    2  what was asked cannot be asked (no description, wrong directory, no session to continue)
    3  the box is not ready: the local model did not answer
    130 Ctrl-C — the loop finished the feature it was on and stopped
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import __version__
from .util import diag
from .util.term import make_theme

__all__ = ["build_parser", "main", "COMMAND", "USAGE_FLAGS"]

#: The one command. Asserted against the parser by tests/test_cli_surface.py — a second `add_parser`
#: that reaches `main()` is the regression this file exists to prevent.
COMMAND = "autodiscovery"

PROGRAM = "gamebuilder"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=PROGRAM,
        description="Build a game from scratch on one NVIDIA DGX Spark node, and steer it while it "
                    "builds. One command: `gamebuilder autodiscovery \"<your idea>\"`.",
        epilog="While it runs, type in the same terminal to steer it. Ctrl-C finishes the current "
               "feature and stops; Ctrl-D closes the input and lets the build continue.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"{PROGRAM} {__version__}")
    sub = p.add_subparsers(dest="command", metavar=COMMAND)

    a = sub.add_parser(
        COMMAND,
        help="discover what the game needs, build it, and take steering input while it runs",
        description="Runs the whole unattended process for one project directory: what the game is, "
                    "what it needs, who builds what, and the verified commits at the end. If a "
                    "session already exists in this directory it is continued, not restarted.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("description", nargs="*", metavar="<description>",
                   help="what the game should be, in a sentence or a paragraph")
    _session_flags(a)
    _scope_flags(a)
    _governor_flags(a)
    _output_flags(a)
    a.set_defaults(func=_dispatch)
    return p


def _session_flags(a: argparse.ArgumentParser) -> None:
    g = a.add_argument_group("session")
    g.add_argument("--dir", default="", metavar="PATH",
                   help="project directory to work in (default: the current one)")
    g.add_argument("--new", action="store_true",
                   help="start a fresh session here; the previous session record is archived, "
                        "never deleted")
    g.add_argument("--resume", action="store_true",
                   help="continue the session that is already recorded here")


def _scope_flags(a: argparse.ArgumentParser) -> None:
    g = a.add_argument_group("scope")
    g.add_argument("-n", "--features", type=int, default=0, metavar="N",
                   help="stop after N features (default: 0 = keep going until the plan runs out)")
    g.add_argument("--minutes", type=float, default=0.0, metavar="M",
                   help="stop after M minutes of wall clock (the default governor; turns are not a "
                        "unit of work)")
    g.add_argument("--turns", type=int, default=0, metavar="N",
                   help="opt-in ceiling on model requests per feature — when it truncates, the run "
                        "says so rather than letting unfinished work look finished")
    g.add_argument("--bar", default="", choices=("", "slice", "aaa"),
                   help="quality bar to commit against (default: from config)")
    g.add_argument("--review-rounds", type=int, default=1, metavar="N",
                   help="review rounds per feature before giving up (an approving review ends it — "
                        "it does not run the team twice)")
    g.add_argument("--push", action="store_true",
                   help="allow one plain, audited push at the end (force/tag/mirror stay refused "
                        "unconditionally)")
    g.add_argument("--rollback-on-fail", action="store_true",
                   help="roll the project back to the last checkpoint when a feature fails")


def _governor_flags(a: argparse.ArgumentParser) -> None:
    g = a.add_argument_group("governors (each removes work, none can remove a gate)")
    g.add_argument("--no-shared-brief", action="store_true",
                   help="re-read the project in every role session")
    g.add_argument("--no-precheck", action="store_true",
                   help="skip the engine-free structural scan that runs before QA takes the seat")
    g.add_argument("--no-lessons", action="store_true", help="do not inject remembered failures")
    g.add_argument("--no-cost-ledger", action="store_true", help="do not write the cost ledger")
    g.add_argument("--no-shots", action="store_true",
                   help="no screenshots (each one is a full engine boot under a GL context)")
    g.add_argument("--shots-per-run", type=int, default=None, metavar="N")
    g.add_argument("--shot-gap", type=float, default=None, metavar="SECONDS")
    g.add_argument("--no-planner", action="store_true",
                   help="build only the operator's own plan; no feature proposals")
    g.add_argument("--stop-after-failures", type=int, default=0, metavar="N",
                   help="arm the give-up rule: stop after N features with no verified commit "
                        "(default 0 = the loop never stops itself, it escalates instead)")


def _output_flags(a: argparse.ArgumentParser) -> None:
    g = a.add_argument_group("output")
    g.add_argument("--quiet", action="store_true",
                   help="stamped lines only: no volatile activity line")
    g.add_argument("--json-lines", action="store_true",
                   help="machine plane: one JSON object per event on stdout, no colour, no prompt "
                        "(the input lane stays shut — a prompt would corrupt the stream)")
    g.add_argument("--no-input", action="store_true",
                   help="do not open the interactive steering input on this terminal")
    g.add_argument("--log-level", default="", choices=("", "debug", "info", "notice", "warning",
                                                       "error"),
                   help="floor for the run log in .gamebuilder/logs/ (default: info)")
    g.add_argument("--color", default="", choices=("", "always", "never"), metavar="WHEN")
    g.add_argument("--dry-run", action="store_true",
                   help="print the team and the opening brief; build nothing, boot no engine, "
                        "spend no completion")


def _dispatch(args: argparse.Namespace) -> int:
    from . import autodiscovery

    args._theme = make_theme(sys.stdout.isatty() and not machine_wanted(args))
    return autodiscovery.run(args)


def machine_wanted(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json_lines", False)) or \
        os.environ.get("GB_OUTPUT", "").lower() in ("json", "jsonl")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Configured before parsing as well as after: `GB_DEBUG=1` must work on the paths that never
    # reach an argument (a rejected command, the no-command display), and the call is idempotent —
    # the one after parsing is what lets the `--log-level` flag win over the environment.
    diag.configure_logging()
    parser = build_parser()

    if not argv:
        return _no_command(parser)
    if argv[0] not in (COMMAND,) and argv[0] not in ("-h", "--help", "--version"):
        # Never guess. `gamebuilder run "…"` used to mean something; letting an unknown first word
        # become a game description would turn a typo into a build, and a build is hours of a GPU.
        print(f"{PROGRAM}: no such command: {argv[0]!r}", file=sys.stderr)
        print(f"  there is one command: {PROGRAM} {COMMAND} \"<what the game should be>\"",
              file=sys.stderr)
        return 2

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:                                   # argparse already printed the reason
        return int(exc.code or 0)
    # The box has had `log.debug("why we dropped it")` calls since the beginning and no handler to
    # put them anywhere; `--log-level debug` (or GB_DEBUG=1, which also un-clips every excerpt) is
    # the one switch that makes the run explain itself. Configured after parsing because the flag
    # is the answer, and before anything can log a reason a person would need.
    diag.configure_logging(force_level={"notice": "info"}.get(
        str(getattr(args, "log_level", "") or ""), str(getattr(args, "log_level", "") or "")))
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:                                    # pragma: no cover - racy by nature
        print("\ninterrupted", file=sys.stderr)
        return 130
    except BrokenPipeError:                                      # | head
        return 0


def _no_command(parser: argparse.ArgumentParser) -> int:
    """Bare `gamebuilder` says what is here. It creates nothing — not a GDD, not a session record."""
    t = make_theme(sys.stdout.isatty())
    ws = Path(os.getcwd()).expanduser().resolve()
    print(f"{t.bold}{PROGRAM} {__version__}{t.reset} — one command, one game per directory")
    print()
    print(f"  {t.cyan}{PROGRAM} {COMMAND} \"<what the game should be>\"{t.reset}"
          f"   {t.muted}build it, and type here to steer it{t.reset}")
    try:
        from .core.runs import RunStore

        store = RunStore(ws)
        info = store.summary()
        rec = info.get("record") or {}
        state = info.get("state", "absent")
        if state == "absent":
            print(f"  {t.muted}nothing is being built in {ws}{t.reset}")
        else:
            desc = str(rec.get("description", ""))[:72]
            print(f"  session {rec.get('id', '?')} is {t.cyan}{state}{t.reset} here: "
                  f"\"{desc}{'…' if len(str(rec.get('description', ''))) > 72 else ''}\"")
            if state == "running":
                print(f"  {t.muted}that run owns this directory — type in its terminal to steer it"
                      f"{t.reset}")
            elif state == "stale":
                print(f"  {t.muted}{info.get('warning', '')} — continue with "
                      f"{PROGRAM} {COMMAND} --resume{t.reset}")
            else:
                print(f"  {t.muted}continue it with {PROGRAM} {COMMAND} --resume, or start a new one "
                      f"with --new{t.reset}")
            done, feats = int(rec.get("done") or 0), int(rec.get("features") or 0)
            if feats:
                print(f"  {t.muted}last recorded {done}/{feats} feature(s){t.reset}")
    except Exception as exc:                                     # noqa: BLE001 - a door may not raise
        print(f"  {t.muted}(session state unreadable: {type(exc).__name__}){t.reset}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
