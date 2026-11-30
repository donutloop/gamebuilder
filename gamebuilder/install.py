"""The installer lane: put the engines on this box (`python -m gamebuilder.install`).

The product ships exactly one subcommand — `gamebuilder autodiscovery` — and `tests/test_cli_surface.py`
asserts that, so the toolchain bootstrap is a **module entry point the Makefile owns** rather than a
second product verb. It used to be `gamebuilder init`; the one-command cutover deleted the verb and left
`make install` calling it, so every bootstrap line printed `no such command: 'init'` and a fresh box got
a wheel with no godot, no blender, no git-lfs. A command the installer prints must be a command that
exists — this file is where that promise lives again.

Contract kept from the old `init` (AGENTS.md "Toolchain / make install gotchas"):

* plan first, download second — `--only`/`--net-check` never write;
* the mirrors are probed **before** the sudo prompt, and every step is retried;
* completed downloads are cached, so a re-run after an outage resumes instead of re-pulling 900 MiB;
* a lane with no supported install path on this host is *said*, not planned (`toolchain.UNSUPPORTED`);
* success is measured by running the binary, never by the installer's exit code;
* exit 0 = everything asked for is verified present, 1 = something is still missing,
  3 = the network was the problem (the fix is `make install` later, not new flags).
"""

from __future__ import annotations

import argparse
import os
import sys
import urllib.parse
from pathlib import Path

from .caps import Caps
from .config import load_config
from . import toolchain
from .util.term import make_theme, term_width, truncate_to


def hosts_needed(steps: list[toolchain.Step]) -> list[str]:
    """Who has to be reachable for this plan to work — apt's mirrors count too.

    `net` lanes (the open asset library) name their hosts explicitly, because the ones that matter are
    two: the API and the CDN its file URLs live on. A plan that can search but cannot fetch is a demo,
    and `--net-check` would have said `patch.gg ok` while the vendoring lane was dead.
    """
    hosts = [urllib.parse.urlsplit(s.url).hostname or ""
             for s in steps if s.kind in ("download", "net") and s.url]
    for s in steps:
        hosts += [h for h in (s.hosts or []) if h]
    if any(s.kind == "apt" for s in steps):
        hosts += toolchain.apt_hosts()
    return list(dict.fromkeys(h for h in hosts if h))


def _print_plan(t, steps: list[toolchain.Step], ws: Path) -> int:
    print(f"{t.bold}toolchain{t.reset} — plan for {ws}")
    total = 0
    for st in steps:
        if st.kind and st.ok is None:                     # only what is actually going to happen
            total += st.size_mib
        action = st.action
        mark = t.green if action.startswith("skip") else (
            t.yellow if ("no build" in action or "unknown" in action or "manual" in action) else t.cyan)
        print(f"  {mark}{st.name:<18}{t.reset} {action}")
        if st.purpose:
            print(f"      {t.muted}{st.purpose}{t.reset}")
        if st.note:
            print(f"      {t.yellow}↳ {truncate_to(st.note, term_width() - 14)}{t.reset}")
    return total


def _report(t, steps: list[toolchain.Step]) -> None:
    """What actually happened, with the hint that names the fix. A FAILED line is resumable."""
    for st in steps:
        if st.ok:
            print(f"  {t.green}ok     {t.reset}{st.name:<16}"
                  f"{t.muted}{truncate_to(st.result, term_width() - 30)}{t.reset}")
        elif st.failed:
            print(f"  {t.red}FAILED {t.reset}{st.name:<16}{truncate_to(st.result, term_width() - 30)}")
            if st.fault and st.fault.hint:
                print(f"      {t.muted}↳ {truncate_to(st.fault.hint, term_width() - 14)}{t.reset}")
    print(f"  toolchain   : {toolchain.summary(steps)}")
    again = toolchain.retry_command(steps)
    if again:
        print(f"  retry       : {t.cyan}{again}{t.reset}  "
              f"{t.muted}(completed downloads are already cached){t.reset}")


def run(argv: list[str] | None = None, *, cwd: Path | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m gamebuilder.install",
                                 description="Install/verify the toolchain this product needs.")
    ap.add_argument("--only", default="", help="comma-separated lanes (default: the whole manifest)")
    ap.add_argument("--net-check", action="store_true",
                    help="probe the mirrors this plan needs and exit (no sudo, no download)")
    ap.add_argument("--apply", action="store_true", help="execute the plan (apt steps use sudo)")
    ap.add_argument("--dry-run", action="store_true", help="plan only (the default)")
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--sha256", default="", help="require this digest on a downloaded artefact")
    ap.add_argument("--dir", default="", help="project directory to plan for (default: cwd)")
    ap.add_argument("--no-color", action="store_true")
    args = ap.parse_args(argv)

    t = make_theme(force_color=False if args.no_color else None)
    ws = Path(cwd or args.dir or os.getcwd()).expanduser().resolve()
    cfg = load_config(workspace=ws)
    caps = Caps(cfg, ws).refresh()
    have = {c.name: c.present for c in caps.all()}

    asked = [d.strip() for d in args.only.split(",") if d.strip()] if args.only else list(toolchain.DEPS)
    # A lane with no supported install path here is said once and not planned: the installer will not
    # offer to fetch a binary it cannot verify.
    dropped = [n for n in asked if n in toolchain.UNSUPPORTED]
    only = [n for n in asked if n not in toolchain.UNSUPPORTED]

    steps = toolchain.plan(only, have=have,
                           progress=lambda m: print(f"      {t.muted}{m}{t.reset}"))
    for st in steps:
        if st.ok and not st.result:
            # "already installed" is not evidence of anything: show *which* godot, *which* blender.
            info = caps.get(st.name)
            st.result = (info.version or info.path or info.detail) if info else ""

    total = _print_plan(t, steps, ws)
    for name in dropped:
        print(f"  {t.muted}{name:<18}{t.reset} dropped — not supported on this host")
        print(f"      {t.muted}{toolchain.UNSUPPORTED[name]}{t.reset}")

    pending = [s for s in steps if s.runnable]

    if args.net_check:
        ok, probes = toolchain.preflight(hosts_needed(pending or steps))
        for pr in probes:
            print(f"  {t.green if pr.ok else t.red}{pr.line()}{t.reset}")
        if not ok:
            print(f"  {t.muted}resolver: {toolchain.dns_status()}{t.reset}")
        return 0 if ok else 1

    if not pending:
        # `make doctor` lands here on a healthy box. Telling an operator to `--apply` a plan with
        # nothing in it is the confident-noise class of bug again: say what is true instead.
        print(f"  {t.green}nothing to do{t.reset} — everything asked for is present and answered when asked")
        return 0
    if args.dry_run or not args.apply:
        print(f"\n  {t.muted}~{total} MiB total; nothing is downloaded in a plan. apt steps use sudo and "
              f"will prompt.{t.reset}")
        print(f"  run {t.cyan}python -m gamebuilder.install --apply{t.reset} to execute this plan"
              f" {t.muted}(or `make toolchain`){t.reset}")
        return 0

    # One line about the network, before the sudo prompt. "Five stack traces and a green install" is
    # the failure mode this replaced: the operator learned nothing except that two deps went missing.
    ok_net, _probes = toolchain.preflight(hosts_needed(pending))
    if not ok_net:
        bad = ", ".join(pr.host for pr in _probes if not pr.ok)
        print(f"  {t.red}network{t.reset}  {bad} unreachable ({toolchain.dns_status()}) — steps are "
              f"retried and completed downloads are cached; re-run when it is back")

    def say(msg: str) -> None:
        print(f"  {t.muted}{msg}{t.reset}" if msg.startswith("    ") else msg)

    toolchain.apply_plan(steps, cwd=ws, attempts=max(1, int(args.retries)),
                         expect_sha=args.sha256 or "", progress=say)

    print(f"\n{t.bold}result{t.reset} "
          f"{t.muted}(measured by running the binary, not by the installer's exit code){t.reset}")
    _report(t, steps)

    print(f"\n{t.bold}re-probing{t.reset} (success is measured, not assumed)")
    fresh = Caps(cfg, ws).refresh()
    for name in (asked or list(toolchain.DEPS)):
        c = fresh.get(name)
        if c is None:
            continue
        # A missing *required* lane is red; anything else the operator asked for is a yellow note.
        # The verdict comes from re-running the binary, not from the installer's own opinion.
        mark = t.green if c.present else (t.red if toolchain.TIERS.get(name) == "required" else t.yellow)
        print(f"  {mark}{c.name:<18}{t.reset} {c.version or c.detail or 'missing'}")

    failed = [s for s in steps if s.failed]
    if failed:
        # 3 = "the network was the problem": the fix is `make install` again later, not new flags.
        return 3 if any(s.fault and s.fault.kind == toolchain.K_DNS for s in failed) else 1
    return 0


def main(argv: list[str] | None = None) -> int:
    return run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
