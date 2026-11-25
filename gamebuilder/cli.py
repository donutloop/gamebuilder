"""`gamebuilder` command line.

Default behaviour matters most: with no arguments it opens the interactive shell in the
current directory, auto-detecting the engine — no config file, no flags, no reading docs.
Everything else is diagnostic or bootstrap:

    gamebuilder                 interactive shell here
    gamebuilder run "brief"     one autonomous pass (CI / headless)
    gamebuilder doctor          what is installed, what is missing, what to do about it
    gamebuilder init            install the missing toolchain (dry-run first, never implicit sudo)
    gamebuilder status|tools|sessions|mcp
    gamebuilder autopilot "<idea>"  unattended: one verified feature per disposable session, forever
    gamebuilder factory   "<idea>"  the same loop run by a scoped team (design/engineer/art/QA/review)
    gamebuilder roadmap         show/edit the feature ledger the autopilot works from
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import platform
import sys
import time
import urllib.parse
from pathlib import Path

from . import __version__
from . import toolchain
from .caps import Caps

log = logging.getLogger("gamebuilder.cli")
from .config import load_config
from .detect import detect
from .harness import Harness
from .util.term import make_theme, pad, term_width, truncate_to

# --------------------------------------------------------------------------- #
# dependency manifest
#
# The manifest — and everything hard about installing it (mirror selection, retries, the apt
# ladder, ELF/arch checks, the release-index lookup) — lives in `toolchain.py`, so `make install`,
# `init` and the install audit all read one list. Anything with no supported install path on this
# host is not in that list at all; see `toolchain.UNSUPPORTED`.
# --------------------------------------------------------------------------- #
DEPS = toolchain.DEPS


def _theme(args: argparse.Namespace):
    return make_theme(bool(getattr(args, "color", False)) or None)


# --------------------------------------------------------------------------- #
# doctor
# --------------------------------------------------------------------------- #
def _probe_endpoint(cfg) -> tuple[bool, str]:
    """Cheap liveness check — /models only, so `doctor` works with no model loaded."""
    import json as _json
    import urllib.request
    try:
        with urllib.request.urlopen(cfg.llm.base_url.rstrip("/") + "/models", timeout=5) as r:
            models = [m.get("id") for m in _json.load(r).get("data", [])]
        if cfg.llm.model in models:
            return True, f"{len(models)} model(s) served, ours present"
        return False, f"endpoint up but {cfg.llm.model!r} not served (have: {', '.join(map(str, models)) or 'none'})"
    except Exception as exc:                                  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def print_doctor(h: Harness | None = None) -> int:
    t = (h.theme if h else make_theme(True))
    ws = Path(os.getcwd())
    cfg = h.cfg if h else load_config(workspace=ws)
    caps = h.caps if h else Caps(cfg, ws).refresh()
    detected = detect(ws)

    print(f"{t.bold}gamebuilder {__version__} — host report{t.reset}  "
          f"{t.muted}{platform.node()} · {platform.machine()} · Python {platform.python_version()}{t.reset}")

    free = "?"
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    free = f"{int(line.split()[1]) / 1048576:.1f} GiB"
                    break
    except OSError:
        pass
    floor = cfg.host.critical_gib
    ok_free = not free.endswith("GiB") or float(free.split()[0]) >= floor
    print(f"  memory available   {t.green if ok_free else t.red}{free}{t.reset} "
          f"{t.muted}(policy: keep >= {floor:.0f} GiB; this box has no usable OOM-killer){t.reset}")
    print(f"  engine (detected)  {t.cyan}{detected.summary()}{t.reset}")

    print(f"\n{t.bold}toolchain{t.reset}")
    worst = 0
    for c in caps.refresh().all():
        if c.present:
            mark = f"{t.green}ok     {t.reset}"
        elif c.name in toolchain.UNSUPPORTED:
            mark = f"{t.muted}n/a    {t.reset}"          # no supported install path here, on purpose
        elif c.name not in COUNTED:
            mark = f"{t.yellow}optional {t.reset}"        # init cannot install this one either
        else:
            mark = f"{t.red}MISSING{t.reset}"
            worst += 1
        print(f"  [{mark}] {c.name:<16} {t.muted}{truncate_to(c.path or c.detail, 46)}{t.reset} "
              f"{c.version}")
        note = c.note or toolchain.UNSUPPORTED.get(c.name, "")
        if note:
            print(f"           {t.yellow}↳ {truncate_to(note, term_width() - 14)}{t.reset}")

    ok, msg = (h.client.health() if h else _probe_endpoint(cfg))
    print(f"\n{t.bold}inference{t.reset}")
    mark = f"{t.green}ok     {t.reset}" if ok else f"{t.red}FAIL   {t.reset}" if h is not None else f"{t.yellow}unprobed{t.reset}"
    print(f"  [{mark}] {cfg.llm.model} @ {cfg.llm.base_url} {t.muted}{msg}{t.reset}")

    if worst:
        print(f"\n  {t.yellow}{worst} capability(ies) missing{t.reset} — "
              f"{t.cyan}gamebuilder init{t.reset} plans the install (dry-run first)")
    else:
        print(f"\n  {t.green}everything present — run{t.reset} {t.cyan}gamebuilder{t.reset} "
              f"to open the shell, or {t.cyan}gamebuilder run \"<your game brief>\"{t.reset}")
    return 0 if worst == 0 else 1


# --------------------------------------------------------------------------- #
# init — plan, apply, then measure
# --------------------------------------------------------------------------- #
#: Only what `init` can actually place on this host may make `doctor` red. Export templates,
#: the MCP bridges and Unity are said out loud but never counted as "missing — run init",
#: because init cannot fix them.
COUNTED = {n for n, tier in toolchain.TIERS.items() if tier in ("required", "recommended")}


def _hosts_needed(steps: list[toolchain.Step]) -> list[str]:
    """Who has to be reachable for this plan to work — apt's mirrors count too.

    `net` lanes (the open asset library) name their hosts explicitly, because the ones that matter
    are two: the API and the CDN its file URLs live on. A plan that can search but cannot fetch is a
    demo, and `--net-check` would have said `patch.gg ok` while the vendoring lane was dead.
    """
    hosts = [urllib.parse.urlsplit(s.url).hostname or ""
             for s in steps if s.kind in ("download", "net") and s.url]
    for s in steps:
        hosts += [h for h in (s.hosts or []) if h]
    if any(s.kind == "apt" for s in steps):
        hosts += toolchain.apt_hosts()
    return list(dict.fromkeys(h for h in hosts if h))


def _print_plan(t, steps: list[toolchain.Step], ws: Path) -> int:
    print(f"{t.bold}gamebuilder init{t.reset} — plan for {ws}")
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


def cmd_init(args: argparse.Namespace) -> int:
    t = _theme(args)
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    cfg = load_config(workspace=ws)
    caps = Caps(cfg, ws).refresh()
    have = {c.name: c.present for c in caps.all()}

    asked = [d.strip() for d in args.only.split(",") if d.strip()] if args.only else list(DEPS)
    # A lane with no supported install path here is said once and not planned: `init` will not
    # offer to fetch a binary it cannot verify — which is exactly the Unity-on-arm64 situation.
    dropped = [n for n in asked if n in toolchain.UNSUPPORTED]
    only = [n for n in asked if n not in toolchain.UNSUPPORTED]
    steps = toolchain.plan(only, have=have,
                           progress=lambda m: print(f"      {t.muted}{m}{t.reset}"))
    for st in steps:
        if st.ok and not st.result:
            # "already installed" is not evidence of anything: show *which* godot, *which* blender.
            info = caps.get(st.name)
            st.result = (info.version or info.path) if info else ""

    total = _print_plan(t, steps, ws)
    for name in dropped:
        print(f"  {t.muted}{name:<18}{t.reset} dropped — not supported on this host")
        print(f"      {t.muted}{toolchain.UNSUPPORTED[name]}{t.reset}")
    print(f"\n  {t.muted}~{total} MiB total; nothing is downloaded or installed in dry-run. "
          f"apt steps use sudo and will prompt.{t.reset}")

    pending = [s for s in steps if s.runnable]

    if args.net_check:
        ok, probes = toolchain.preflight(_hosts_needed(pending or steps))
        for pr in probes:
            print(f"  {t.green if pr.ok else t.red}{pr.line()}{t.reset}")
        if not ok:
            print(f"  {t.muted}resolver: {toolchain.dns_status()}{t.reset}")
        return 0 if ok else 1

    if args.dry_run or not args.apply:
        print(f"\n  run {t.cyan}gamebuilder init --apply{t.reset} to execute this plan")
        return 0
    if not pending:
        print("  nothing to do — everything asked for is already present")
        return 0

    # One line about the network, before the sudo prompt. "Five stack traces and a green
    # install" is the failure mode this replaced: the operator learned nothing except that
    # two dependencies were now missing.
    ok_net, probes = toolchain.preflight(_hosts_needed(pending))
    if not ok_net:
        bad = ", ".join(pr.host for pr in probes if not pr.ok)
        print(f"  {t.red}network{t.reset}  {bad} unreachable ({toolchain.dns_status()}) — steps are "
              f"retried and completed downloads are cached; re-run when it is back")

    def say(msg: str) -> None:
        print(f"  {t.muted}{msg}{t.reset}" if msg.startswith("    ") else msg)

    toolchain.apply_plan(steps, cwd=ws, attempts=max(1, int(args.retries)),
                         expect_sha=args.sha256 or "", progress=say)

    print(f"\n{t.bold}result{t.reset} "
          f"{t.muted}(measured by running the binary, not by the installer's exit code){t.reset}")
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

    print(f"\n{t.bold}re-probing{t.reset} (success is measured, not assumed)")
    print_doctor(_make_harness_for(ws, args))
    failed = [s for s in steps if s.failed]
    if failed:
        # 3 = "the network was the problem": the fix is `make install` again later, not new flags.
        return 3 if any(s.fault and s.fault.kind == toolchain.K_DNS for s in failed) else 1
    return 0


def _make_harness_for(ws: Path, args: argparse.Namespace) -> Harness | None:
    try:
        return Harness.build(workspace=ws, mcp_enabled=False)
    except Exception:                                     # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# run / status
# --------------------------------------------------------------------------- #
def cmd_run(args: argparse.Namespace) -> int:
    t = _theme(args)
    brief = " ".join(args.brief).strip()
    if not brief:
        print("usage: gamebuilder run \"<game brief>\"", file=sys.stderr)
        return 2
    h = Harness.build(workspace=args.dir or os.getcwd(), brief=brief, yes=args.yes,
                      engine=args.engine, resume=args.resume, mcp_enabled=not args.no_mcp,
                      approve=None)
    print(f"{t.muted}engine={h.engine} model={h.cfg.llm.model} "
          f"workspace={h.cfg.paths.workspace}{t.reset}")
    ok, msg = h.client.health()
    if not ok:
        print(f"{t.red}endpoint not usable:{t.reset} {msg}", file=sys.stderr)
        print(f"  {t.muted}start the vLLM stack from the model repo, or set "
              f"GB_BASE_URL. Nothing else in this tool can substitute for it.{t.reset}",
              file=sys.stderr)
        h.shutdown()
        return 3
    if args.connect_mcp:
        for name, status in h.connect_mcp().items():
            print(f"  mcp {name}: {status}")
    try:
        res = h.agent.run(brief + "\n\nPlan first (docs/GDD.md), then build milestone 1 and "
                                 "verify it with an engine pass before committing.",
                         max_turns=args.max_turns)
    finally:
        h.shutdown()
    print()
    if res.text:
        print(res.text)
    print(f"\n{t.muted}{res.turns} turns · {res.tool_calls} tool calls · "
          f"{res.tokens_prompt:,}+{res.tokens_completion:,} tok · {res.compactions} compactions · "
          f"{res.wall_s:.0f}s{t.reset}")
    if res.halted:
        print(f"{t.red}HALTED:{t.reset} {res.halt_reason}\n"
              f"  diagnostics: docs/ERRORS.md — open it, decide a strategy, then run "
              f"`gamebuilder shell` and answer /strategy <text>")
        return 4
    if res.error:
        print(f"{t.red}error:{t.reset} {res.error}")
        return 5
    return 0


def _evidence_row(ws: Path) -> tuple[str, str]:
    """One status row: what the loop last proved, and whether the receipt still says that.

    Deliberately cheap — no re-hashing here, that is `evidence --verify`'s job — because this runs
    on the same screen an operator glances at while an engine pass is mid-boot.
    """
    from .core.evidence import LEDGER_FILE, EvidenceLedger

    ledger = EvidenceLedger(Path(ws) / ".gamebuilder" / LEDGER_FILE)
    rec = ledger.latest()
    if rec is None:
        return "evidence", "none recorded (nothing has been verified and committed)"
    problems = rec.reasons()
    state = (f"{len(problems)} problem(s): {_brief_problem(problems[0])}" if problems
             else "provable" if rec.green else "not provable")
    return "evidence", (f"{rec.id} {rec.tool}".ljust(34)
                        + f"{rec.sha[:8] or 'unbound':<10} {state}"
                        + "  (gamebuilder evidence --verify to re-hash)")


def _brief_problem(text: str, limit: int = 96) -> str:
    """One evidence problem, clipped where clipping is cheap.

    `core/evidence.py` writes `{kind} {path} never existed`, and the reason sits at the *end* of
    that sentence: a naive `[:60]` kept the path and cut the diagnosis, so `status` printed
    `1 problem(s): verify-log /home/…/build/testt` — a row that says a claim is wrong and cannot
    say how. The path is the least useful half, so it collapses to its basename when the line
    would not fit, and the reason is what gets read.
    """
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    words = text.split(" ")
    paths = [w for w in words if "/" in w]
    plain = " ".join(w for w in words if "/" not in w)
    if not paths:
        return plain[:limit - 1] + "…"
    short = f"{plain} ({', '.join(w.rstrip('),.') .split('/')[-1] for w in paths)})"
    return short if len(short) <= limit else short[:limit - 1] + "…"


def cmd_acceptance(args: argparse.Namespace) -> int:
    """`gamebuilder acceptance` — the plan's "done", answered or not, per feature.

    Reads the ledger's criteria and the verdict the QA session wrote, and prints one row per
    criterion: was it answered, was it ticked, and what was it ticked *with*. Exit codes follow the
    vision lane's contract, because the two questions are the same shape: 0 = nothing outstanding
    (or no criteria were agreed), 1 = criteria unmet / unanswered / a blocking defect, 2 = there is
    no ledger or no such feature to ask about — i.e. no verdict exists to read.
    """
    from .core import acceptance as AC
    from .core.roadmap import Roadmap

    t = _theme(args)
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    cfg = load_config(workspace=ws)
    ledger = Roadmap(cfg.paths.artifacts_dir / "roadmap.json", cfg.paths.docs_dir / "ROADMAP.md")
    if not ledger.load():
        print(f"{t.red}no roadmap here:{t.reset} {cfg.paths.artifacts_dir / 'roadmap.json'}\n"
              f"  {t.muted}nothing has been planned, so nothing has acceptance criteria to check"
              f"{t.reset}")
        return 2

    want = (args.feature or "").strip()
    feats = list(getattr(ledger, "features", []) or [])
    if want:
        feats = [f for f in feats
                 if f.id == want or want.lower() in (f.title or "").lower()
                 or want.lower() in (f.id or "").lower()]
        if not feats:
            print(f"{t.red}no such feature:{t.reset} {want}  {t.muted}"
                  f"`gamebuilder roadmap` lists what is queued{t.reset}")
            return 2
    else:
        # The useful default: what is being built now, then what is next. Not the whole history.
        live = [f for f in feats if getattr(f, "status", "") == "active"]
        feats = (live or [f for f in feats if getattr(f, "status", "") != "done"] or feats)[-5:]

    rows, worst = [], 0
    for f in feats:
        expected = AC.criteria_from(f)
        rep = AC.load_report(ws, f.id) if expected else None
        breaches = AC.breaches(rep, expected)
        worst = max(worst, 1 if breaches else 0)
        rows.append({"feature": f.id, "title": f.title, "status": getattr(f, "status", ""),
                     "criteria": expected, "report": rep.to_dict() if rep else None,
                     "tally": AC.summarise(rep, expected), "breaches": breaches})

    if args.json:
        print(json.dumps(rows, indent=2, default=str))
        return worst

    if not rows:
        print(f"{t.muted}no features on the ledger{t.reset}")
        return 0
    for row in rows:
        head = (f"{t.bold}{row['title']}{t.reset} {t.muted}[{row['feature']}] "
                f"{row['status']}{t.reset}")
        print(head)
        if not row["criteria"]:
            print(f"  {t.muted}acceptance · none agreed for this feature — the planner gave no "
                  f"criteria, so there is nothing to gate on{t.reset}")
            print(f"  {t.yellow}fix it in the plan: gamebuilder roadmap --replan, or edit "
                  f".gamebuilder/roadmap.json{t.reset}")
            continue
        if row["report"] is None:
            print(f"  {t.yellow}{row['tally']}{t.reset}  {t.muted}the factory asks QA this while its "
                  f"verify capture is hot; it has not been asked for this feature{t.reset}")
            # Say *which* ones went unchecked. "2 criteria unreviewed" is a statistic; the words
            # are the thing the operator (or the next session) can act on.
            for c in row["criteria"]:
                print(f"  {t.muted}? {c}{t.reset}")
        else:
            r = row["report"]
            for c in r["criteria"]:
                ok = bool(c.get("met")) and " ".join(str(c.get("evidence") or "").split())
                mark = f"{t.green}✓{t.reset}" if ok else f"{t.red}✗{t.reset}"
                ev = " ".join(str(c.get("evidence") or "").split())
                print(f"  {mark} {c['text']}")
                if c.get("met") and not ev:
                    print(f"    {t.yellow}ticked with no evidence — not credited{t.reset}")
                elif ev:
                    print(f"    {t.muted}↳ {ev[:120]}{t.reset}")
            for d in (r.get("defects") or []):
                if str(d.get("severity") or "").lower() in ("minor", "major", "blocking"):
                    print(f"  {t.red}defect[{d['severity']}]{t.reset} {d['summary']}")
            if r.get("summary"):
                print(f"  {t.muted}{r['summary'][:200]}{t.reset}")
            print(f"  {t.muted}model={r.get('model') or '?'} · {r.get('tokens', 0)} tok · "
                  f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(r.get('ts') or 0))}{t.reset}")
        for b in row["breaches"]:
            print(f"  {t.red}✗ {b}{t.reset}")
        print()

    if worst:
        print(f"{t.red}at least one feature has criteria it cannot show{t.reset}  "
              f"{t.muted}the report is .gamebuilder/acceptance/<feature>.json; deleting it makes the "
              f"factory ask again{t.reset}")
    else:
        print(f"{t.muted}every criterion in this window was answered with evidence{t.reset}")
    return worst


def cmd_snapshot(args: argparse.Namespace) -> int:
    """`gamebuilder snapshot` — the whole-project undo button, with its receipt.

    Three modes, one command: take a checkpoint (default), list them (`--list`), or go back to one
    (`--rollback`). Listing verifies each object still exists, because a checkpoint that gc collected
    is not a way back and saying so is the difference between a safety net and a feeling of one.
    """
    from .caps import Caps
    from .safety.guard import Guard
    from .safety.sandbox import WorkspaceJail
    from .tools.git_manager import GitManager

    t = _theme(args)
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    cfg = load_config(workspace=ws)
    jail = WorkspaceJail(ws, cfg.safety.deny_write_globs)
    guard = Guard(extra_deny=tuple(cfg.safety.extra_deny),
                  allow_shell=cfg.safety.allow_shell,
                  allow_push=cfg.safety.allow_push,
                  require_approval_for_heavy=cfg.safety.require_approval_for_heavy)
    gm = GitManager(cfg, Caps(cfg, ws), jail, guard, None)

    def render(res) -> int:
        if getattr(args, "json", False):
            print(json.dumps({"ok": bool(res.ok), "error": res.error, "kind": res.kind,
                              "hint": res.hint, "data": res.data,
                              "content": res.content}, indent=2, default=str))
            return 0 if res.ok else 1
        if not res.ok:
            print(f"  {t.red}✗ {res.error}{t.reset}")
            if res.hint:
                print(f"  {t.muted}{res.hint}{t.reset}")
            return 1
        for line in (res.content or "").splitlines():
            print(f"  {line}")
        return 0

    if args.list:
        res = gm.checkpoints(last=args.last)
        if args.json:
            # Scripts read this, so the shape is the registry's own rows plus whether each object is
            # still in the store. usable=false is the answer to 'can I still go back to this?'.
            rows = res.data.get("rows") or []
            print(json.dumps({"ok": bool(res.ok), "count": len(rows), "checkpoints": rows}, indent=2))
            return 0 if res.ok else 1
        return render(res)
    if args.rollback is not None:
        rc = render(gm.rollback(to=args.rollback, reason=args.reason or "",
                                remove_new=bool(args.remove_new)))
        if rc == 0 and not args.json:
            print(f"  {t.muted}HEAD did not move and the previous state was checkpointed first — "
                  f"`gamebuilder snapshot --list` shows both{t.reset}")
        return rc
    return render(gm.checkpoint(label=args.label or ""))


def cmd_status(args: argparse.Namespace) -> int:
    t = _theme(args)
    h = Harness.build(workspace=args.dir or os.getcwd(), mcp_enabled=False)
    try:
        s = h.status_snapshot()
        from .ui.status import level_colour
        low = s.get("low_water_gib")
        # the thresholds that produced the verdict, named as thresholds; the observed minimum is a
        # different fact and gets a different word ("low water 10.6" next to "WARN" read as a
        # policy of 10.6 when the box is configured for 10.0)
        memory = (f"{s['available_gib']:.1f} GiB free of {s['total_gib']:.0f} → "
                  f"{level_colour(t, s['level'])}{s['level']}{t.reset}"
                  f"{t.muted} (warn < {s['warn_gib']:.1f} · refuse < {s['critical_gib']:.1f}"
                  + (f" · lowest seen {low:.1f})" if low is not None else ")") + f"{t.reset}")
        rows = [
            ("workspace", s["workspace"]), ("engine", s["engine"]),
            ("model", f"{s['model']} @ {s['endpoint']}"),
            ("context", f"{s['ctx_tokens']:,}/{s['context_limit']:,} ({s['ctx_pct']:.1f}% {s['ctx_source']})"),
            ("memory", memory),
            ("gpu", f"{s['gpu_util']:.0f}% {s['gpu_note']}"
                   + (f" · seat held by {s['gpu_holder']} ({s['gpu_waits']} wait(s))"
                      if s.get("gpu_holder") else "")),
            ("session", f"{s['session']} ({s['turns']} turns, {s['compactions']} compactions)"),
            ("progress", f"{s['milestones']} milestones · {s['assets']} assets · "
                         f"GDD {'ok' if s['gdd'] else 'missing'}"),
            ("tools", f"{s['tools']} registered"),
        ]
        rows.append(_evidence_row(Path(args.dir or os.getcwd()).expanduser().resolve()))
        rows.append(("team", team_row(Path(args.dir or os.getcwd()).expanduser().resolve(), theme=t)))
        w = max(len(k) for k, _ in rows)
        for k, v in rows:
            print(f"  {t.muted}{k:<{w}}{t.reset}  {v}")
        if args.json:
            print(json.dumps(s, indent=2, default=str))
    finally:
        h.shutdown()
    return 0


def cmd_tools(args: argparse.Namespace) -> int:
    t = _theme(args)
    h = Harness.build(workspace=args.dir or os.getcwd(), mcp_enabled=False)
    try:
        for row in h.describe_tools():
            mark = f"{t.green}✓{t.reset}" if row["available"] else f"{t.yellow}—{t.reset}"
            print(f"  {mark} {t.cyan}{row['name']:<34}{t.reset}{t.muted}[{row['tier']:5}]{t.reset} "
                  f"{truncate_to(row['description'], term_width() - 52)}")
    finally:
        h.shutdown()
    return 0


def cmd_art(args: argparse.Namespace) -> int:
    """`gamebuilder art` — read, seed and enforce the look target.

    The AAA gates need something to refuse against, and a design-doc paragraph cannot be hashed or
    validated. So the target is data (`.gamebuilder/art_bible.json`) with a rendered doc beside it;
    this command is the human's way in, and the same lane the designer role uses.
    """
    from .core.art_direction import ArtBible, BibleError, BibleStore
    t = _theme(args)
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    store = BibleStore(ws)

    if args.json:
        try:
            b = store.load()
        except BibleError as exc:
            print(json.dumps({"ok": False, "error": str(exc), "kind": exc.kind,
                              "hint": exc.hint}), file=sys.stdout)
            return 1
        print(json.dumps({"ok": b is not None, "exists": b is not None,
                          "path": str(store.path), "doc": str(store.doc_path),
                          "problems": b.problems() if b else [],
                          "bible": None if b is None else _bible_json(b)}, indent=2))
        return 0 if b is not None and b.valid() else (0 if b is None else 1)

    if args.reset:
        if store.path.exists():
            store.path.unlink()
        print(f"  {t.yellow}look target cleared{t.reset} — the AAA look gates are closed until the "
              f"designer authors one ({store.path})")
        return 0

    if args.seed:
        b = store.load() or ArtBible(title=args.title or "", seed=args.seed)
        if not b.title:
            b.title = args.title or args.seed[:48]
        b.seed = args.seed
        try:
            path = store.save(b, note="seeded from the CLI")
        except BibleError as exc:
            print(f"  {t.red}refused:{t.reset} {exc}", file=sys.stderr)
            print(f"  {t.muted}next: {exc.hint}{t.reset}", file=sys.stderr)
            return 1
        print(f"  {t.green}look target set{t.reset} {b.fingerprint()} — {b.title}")
        print(f"  {t.muted}{path} · {store.doc_path}{t.reset}")
        _print_bible(b, t)
        return 0

    if args.set:
        try:
            b = store.load() or ArtBible()
        except BibleError as exc:
            print(f"  {t.red}{exc}{t.reset}", file=sys.stderr)
            print(f"  {t.muted}next: {exc.hint}{t.reset}", file=sys.stderr)
            return 1
        fields: dict[str, Any] = {}
        if args.title:
            fields["title"] = args.title
        for item in args.set:
            if "=" not in item:
                print(f"  {t.red}bad field{t.reset} {item!r} — write key=value", file=sys.stderr)
                print(f"  {t.muted}next: gamebuilder art --set palette=#0b0f1a,#1b2b4a,#3fd6c9,"
                      f"#ffd166{t.reset}", file=sys.stderr)
                return 1
            k, v = item.split("=", 1)
            fields[k.strip()] = _bible_value(k.strip(), v)
        try:
            from .tools.art import ArtTools
            res = ArtTools(load_config(workspace=ws), None, None).bible("set", fields, "operator")
        except Exception as exc:                                # ToolError surfaces as a refusal
            print(f"  {t.red}refused:{t.reset} {exc}", file=sys.stderr)
            print(f"  {t.muted}next: name a palette in hex, a key_to_fill of at least 2, and a "
                  f"frame target{t.reset}", file=sys.stderr)
            return 1
        if not res.ok:
            print(f"  {t.red}{res.error}{t.reset}", file=sys.stderr)
            return 1
        print(f"  {t.green}{res.content.splitlines()[0]}{t.reset}")
        for line in res.content.splitlines()[1:]:
            print(f"  {t.muted}{line.strip()}{t.reset}")
        return 0

    try:
        b = store.load()
    except BibleError as exc:
        print(f"  {t.red}{exc}{t.reset}", file=sys.stderr)
        print(f"  {t.muted}next: {exc.hint}{t.reset}", file=sys.stderr)
        return 1
    if b is None:
        print(f"  {t.yellow}no look target{t.reset} — the AAA look gates are closed, so nothing "
              f"about the frame has been judged")
        print(f"  {t.muted}next: gamebuilder art --seed 'the idea' (or let the designer role "
              f"author it with art_bible){t.reset}")
        return 0
    if args.doc:
        print(f"  {store.render_doc(b)}")
        return 0
    _print_bible(b, t)
    for p in b.problems():
        print(f"  {t.yellow}·{t.reset} {p}")
    return 0 if b.valid() else 1


def _bible_json(b: ArtBible) -> dict[str, Any]:
    from dataclasses import asdict
    d = asdict(b)
    d["fingerprint"] = b.fingerprint()
    return d


def _bible_value(key: str, raw: str) -> Any:
    """CLI strings into the shapes the dataclass expects."""
    if key in ("palette", "post", "references", "readability", "materials"):
        return [x.strip() for x in raw.replace(";", ",").split(",") if x.strip()]
    if key in ("lighting", "camera", "feel", "perf", "assets"):
        out: dict[str, Any] = {}
        for pair in [x.strip() for x in raw.replace(";", ",").split(",") if x.strip()]:
            if "=" not in pair:
                continue
            k, v = pair.split("=", 1)
            v = v.strip()
            try:
                out[k.strip()] = int(v) if v.lstrip("-").isdigit() else float(v)
            except ValueError:
                out[k.strip()] = v
        return out
    return raw


def _print_bible(b: ArtBible, t) -> None:
    print(f"  {t.bold}look target{t.reset} {b.fingerprint()} · {b.title or '(untitled)'}")
    print(f"  palette  {' '.join(b.palette[:8])}")
    print(f"  lighting key:fill {b.lighting.get('key_to_fill')}:1 · post "
          f"{', '.join(b.post[:4]) if b.post else '(none)'}")
    print(f"  camera   fov {b.camera.get('fov')} · {str(b.camera.get('framing', ''))[:60]}")
    print(f"  feel     " + ", ".join(f"{k}={v}" for k, v in list(b.feel.items())[:4]))
    print(f"  frame    {b.perf.get('fps')} fps · p95 {b.perf.get('frame_ms_p95')}ms · "
          f"{b.perf.get('draw_calls')} draws")


def _library_lane(ws: Path):
    """The library lane, built without a Harness.

    `Harness.build` prepares an Agent, and an Agent prepares docs — a read-only `assets search` that
    seeds a GDD into a folder it was only asked to look at is the bug rule 8 exists for, so this
    command builds the one lane it needs and nothing else.
    """
    from .core.journal import Journal
    from .safety.sandbox import WorkspaceJail
    from .tools.library import AssetLibraryTools
    cfg = load_config(workspace=ws)
    jail = WorkspaceJail(cfg.paths.workspace, cfg.safety.deny_write_globs)
    return cfg, AssetLibraryTools(cfg, jail, Journal(cfg, jail))


def _cmd_assets_library(args: argparse.Namespace, action: str) -> int:
    """`assets search|vendor|library` — the open toolbox, with the operator's judgement required."""
    from .core.library import LibraryError
    t = _theme(args)
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    cfg, lane = _library_lane(ws)
    if action == "library":
        if args.receipts:
            return _cmd_assets_receipts(args, ws, cfg)
        res = lane.status(action="licence" if args.licence_text else "status",
                         license=args.licence_text or "")
        print(f"  {t.green if res.ok else t.red}{res.content or res.error}{t.reset}")
        if not res.ok and res.hint:
            print(f"  {t.muted}next: {res.hint}{t.reset}")
        return 0 if res.ok else 1
    if action == "search":
        query = args.query or " ".join(args.ids or []).strip()
        res = lane.search(query=query, types=args.types, license=args.license,
                         where=args.where, source=args.source, sort=args.sort, limit=args.limit)
        if args.json:
            print(json.dumps({"ok": res.ok, "content": res.content, "kind": res.kind,
                              "hint": res.hint, "data": res.data}, indent=2))
            return 0 if res.ok else 1
        if not res.ok:
            print(f"  {t.red}search refused{t.reset} [{res.kind}] {res.error}")
            print(f"  {t.muted}next: {res.hint}{t.reset}")
            return 1
        print(f"  {t.bold}{res.content}{t.reset}")
        return 0
    # vendor: dry-run unless --apply. `init` set the precedent: a plan the operator can read is not
    # an action, and an operator asking "what would this add" must not get files in their repo.
    ids = [i for i in (args.ids or []) if i.strip()]
    if args.apply:
        res = lane.vendor(ids=ids, out_dir=args.out, variant=args.variant, license=args.license,
                         max_mb=args.max_mb)
        print(f"  {t.bold}{res.content}{t.reset}")
        if not res.ok:
            nxt = res.hint or ("pick other ids with `assets search`, or generate the prop with the "
                               "blender lane")
            print(f"  {t.muted}next: {nxt}{t.reset}")
        return 0 if res.ok else 1
    print(f"  {t.bold}plan (dry-run — nothing is written){t.reset}  {len(ids)} asset(s) → "
          f"{args.out or cfg.library.vendor_dir}/")
    from .core.library import choose_files
    for one in ids:
        try:
            asset = lane.library.get(one)
        except LibraryError as exc:
            print(f"  {t.red}✗ {one}: {exc.line()}{t.reset}")
            print(f"    {t.muted}↳ {exc.hint}{t.reset}")
            continue
        lic = asset.get("license") or {}
        duties = ", ".join(lic.get("duties") or []) or "none"
        # the plan must predict the action: show the one variant --apply would take, with every map in
        # it. Listing the whole variant table instead shows the operator bytes that will never arrive.
        cap = float(args.max_mb or getattr(cfg.library, "max_mb_per_asset", 40.0) or 0.0)
        chosen = choose_files(asset, want_variant=args.variant or "auto",
                              max_bytes=cap * (1 << 20) if cap else 0.0)
        rows = (chosen or {}).get("files") or []
        print(f"  {t.cyan}· {one}{t.reset}  {asset.get('title')!r} [{asset.get('type')}]  "
              f"{lic.get('spdx') or '?'} ({duties})  variant {(chosen or {}).get('variant') or '-'!r}"
              f"  {len(rows)} file(s)")
        for f in rows[:6]:
            print(f"    {(f.get('size') or 0) >> 10:>7} KiB  {f.get('name')}  "
                  f"sha256:{str(f.get('sha256') or '')[:12]}")
        if len(rows) > 6:
            print(f"    … {len(rows) - 6} more")
        if not rows:
            reason = ("nothing in it is a file this engine can load" if chosen is None else
                      f"no variant fits the {cap:g} MiB cap")
            print(f"    {t.red}✗ {reason}{t.reset}")
    print(f"  {t.muted}licence duties are checked, bytes are sha256- and magic-checked, and the "
          f"catalogue's triangle count is re-measured from the file on --apply{t.reset}")
    print(f"  run {t.cyan}gamebuilder assets vendor --apply {' '.join(ids)}{t.reset} to write them")
    return 0


def _cmd_assets_receipts(args: argparse.Namespace, ws: Path, cfg) -> int:
    """`assets library --receipts` — what this project took, and whether it still proves itself.

    The bar's own re-check, printed: a vendored file edited or deleted since the receipt, a licence off
    the allowlist, a credit line removed. It exits 1 when the ledger does not hold — a diagnostic that
    always says fine is wallpaper.
    """
    from .core.library import library_state
    t = _theme(args)
    st = library_state(ws, since=float(getattr(args, "since", 0.0) or 0.0),
                       licenses=tuple(cfg.library.licenses or ()))
    if not st["library_vendored"]:
        print(f"  {t.muted}no library assets" + (" in this window" if args.since else "")
              + " — `gamebuilder assets search -q …` first" + t.reset)
        return 0
    print(f"  {t.bold}{st['library_vendored']} asset(s) vendored{t.reset}  "
          f"{len(st['library_files'])} file(s)  "
          f"{st['library_bytes_total'] / (1 << 20):.1f} MiB  "
          f"{st['library_tris_total']:,} tris")
    bad = (st["library_unverified"] + st["library_licence_breaches"]
           + st["library_claim_gaps"])
    for line in bad:
        print(f"  {t.red}✗ {line}{t.reset}")
    if not bad:
        print(f"  {t.green}✓ every receipt still hashes, every licence is on the allowlist, every "
              f"credit line is in docs/CREDITS.md{t.reset}")
    print(f"  {t.muted}next: same check the quality bar applies before a commit — fix it or "
          f"re-vendor (`assets vendor --apply <id>`); do not edit a vendored file in place{t.reset}")
    return 0 if st["library_ok"] else 1


def cmd_assets(args: argparse.Namespace) -> int:
    """`gamebuilder assets [audit|search|vendor|library]` — the budget, and the shelf it comes from.

    The default (`audit`) is the art budget read out of the files: a `.glb` states its triangle count
    in its accessor table and a PNG states its size in its IHDR, so the operator (and the CI job) can
    ask what the art costs for the price of a directory walk. Exit codes: 0 inside budget, 1 breached,
    2 could not look.
    """
    action = getattr(args, "action", "audit") or "audit"
    if action in ("search", "vendor", "library"):
        return _cmd_assets_library(args, action)
    from .core.assets import AssetBudget, audit_assets
    t = _theme(args)
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    budget: dict[str, Any] = {}
    for spec in args.budget or []:
        if "=" not in spec:
            print(f"  {t.red}bad budget{t.reset} {spec!r} — write key=N", file=sys.stderr)
            return 2
        k, v = spec.split("=", 1)
        budget[k.strip()] = v
    try:
        bud = AssetBudget.from_dict(budget)
    except (TypeError, ValueError) as exc:
        print(f"  {t.red}bad budget:{t.reset} {exc}", file=sys.stderr)
        print(f"  {t.muted}next: --budget max_tris_per_asset=200000 "
              f"--budget max_texture_side=4096{t.reset}", file=sys.stderr)
        return 2
    audit = audit_assets(ws, only=args.only or None, budget=bud)
    if args.json:
        print(json.dumps(audit.summary(), indent=2))
        return 0 if audit.ok else 1
    s = audit.summary()
    colour = t.green if audit.ok else t.red
    print(f"  {colour}{'budget ok' if audit.ok else 'BUDGET BREACHED'}{t.reset} "
          f"{s['meshes']} mesh · {s['images']} image · {s['tris_total']:,} tris "
          f"(max {s['tris_max']:,}) · {s['texture_mp_total']} MP · "
          f"{s['pbr_materials']}/{s['materials']} textured-PBR")
    top = sorted((a for a in audit.assets if a.kind == "mesh"), key=lambda a: -a.tris)[:8]
    if top:
        print(f"  {t.muted}heaviest meshes{t.reset}")
        for a in top:
            print(f"    {a.tris:>9,} tris  {a.materials} mat  {a.width}x{a.height} emb  {a.path}")
    if args.all:
        for a in audit.images:
            print(f"    {a.width:>5}x{a.height:<5} {a.megapixels:>6} MP  {a.path}")
    for breach in audit.breaches:
        print(f"  {t.red}✗{t.reset} {breach}")
    for note in audit.notes:
        print(f"  {t.muted}· {note}{t.reset}")
    if not audit.ok:
        # stdout first, then the hint: one writer per line, and a stderr hint that overtakes a
        # buffered verdict prints *above* the thing it is advising on
        sys.stdout.flush()
        print(f"  {t.muted}next: decimate or LOD the named meshes, resize the named textures, "
              f"author real materials — then run this again{t.reset}", file=sys.stderr)
    return 0 if audit.ok else 1


def cmd_sessions(args: argparse.Namespace) -> int:
    """`gamebuilder sessions [id]` — the receipts a run left behind, without `cat`-ing JSONL.

    An unattended run ends by naming the directory of discarded role sessions. Until now the only
    way to read one was to open a JSONL file by hand, which is not "the run is watchable": the
    operator asks *what did the reviewer actually do*, and that answer has to be one command away.
    A table of what each session cost, then one transcript. An id nobody recorded exits 1 rather
    than printing an empty table and calling it success.
    """
    from .core.session import Session, list_sessions
    t = _theme(args)
    cfg = load_config(workspace=args.dir or os.getcwd())
    store = Path(cfg.paths.sessions_dir)

    if args.show:
        needle = args.show.strip()
        hits = [p for p in sorted(store.glob("*.jsonl"))
                if p.stem == needle or p.stem.endswith(f"-{needle}") or needle in p.stem]
        if not hits:
            print(f"  {t.red}no session{t.reset} matching {needle!r}", file=sys.stderr)
            print(f"  {t.muted}next: gamebuilder sessions — lists the ids this box has"
                  f"{t.reset}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(Session(hits[0]).stats(), indent=2, default=str))
            return 0
        s = Session(hits[0])
        path = s.active_path()
        shown = path[-args.tail:] if args.tail > 0 else path
        title = " ".join((s.title or "(untitled)").split())
        print(f"  {t.bold}{hits[0].name}{t.reset}  {t.muted}{len(path)} entries · "
              f"{title} · {s.model or 'no model'} · {s.engine or 'no engine'}{t.reset}")
        if len(path) > len(shown):
            print(f"  {t.muted}… {len(path) - len(shown)} earlier entries "
                  f"(--tail {len(path)} for all of them){t.reset}")
        for e in shown:
            when = time.strftime("%H:%M:%S", time.localtime(e.ts))
            role = e.payload.get("role") or e.type
            text = " ".join(str(e.payload.get("preview") or e.payload.get("content")
                                 or e.payload.get("detail") or "").split())
            if not text and e.type == "milestone":
                text = f"milestone {e.payload.get('title', '')}"
            if not text and e.type == "system":
                # the header entry is the session's own answer to "what was this run for"
                text = " · ".join(x for x in (str(e.payload.get("title") or "").strip(),
                                               f"brief: {e.payload.get('brief') or '(none)'}") if x)
            if not text and e.payload.get("tool_calls"):
                text = "call: " + ", ".join(str(c.get("name"))
                                            for c in e.payload["tool_calls"])
            colour = {"user": t.green, "assistant": t.reset, "tool": t.muted
                      }.get(str(role), t.muted)
            print(f"  {t.muted}{when}{t.reset}  {colour}{pad(str(role), 10)}{t.reset}"
                  f"{colour}{truncate_to(text, term_width() - 26)}{t.reset}")
        print(f"  {t.muted}raw: {hits[0]}{t.reset}")
        return 0

    rows = list_sessions(store, limit=max(1, args.limit))
    if args.json:
        print(json.dumps({"dir": str(store), "sessions": rows}, indent=2, default=str))
        return 0
    if not rows:
        print(f"  {t.muted}no sessions recorded — nothing has run from {store.parent}{t.reset}")
        return 0
    # One column spec for the header *and* the rows: two places deciding widths is how a table
    # ends up with its numbers sitting a space off from their own labels.
    cols = [("when", 16, "<"), ("id", 30, "<"), ("msgs", 5, ">"), ("tools", 6, ">"),
            ("mile", 5, ">"), ("halt", 5, ">"), ("cmp", 4, ">")]

    def cells(values: list[str]) -> str:
        return "  " + "  ".join(f"{v:{align}{w}}" for v, (_, w, align) in zip(values, cols))

    def shorten(text: str, w: int) -> str:
        # keep both ends: the timestamp orders the rows, the suffix is the id you paste into --show
        return text if len(text) <= w else text[:w - 6] + "…" + text[-5:]

    print(f"  {t.muted}{cells([h for h, _, _ in cols])[2:]}{t.reset}  {t.muted}title{t.reset}")
    for r in rows:
        path = Path(r["path"])
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(path.stat().st_mtime))
        title = " ".join((r.get("title") or "(untitled)").split())
        body = cells([when, shorten(path.stem, 30), str(r["messages"]),
                      str(r.get("tool_calls", 0)), str(r["milestones"]), str(r["halts"]),
                      str(r["compactions"])])[2:]
        print(f"  {t.muted}{body}{t.reset}  {truncate_to(title, term_width() - 78)}")
    print(f"  {t.muted}{len(rows)} session(s) in {store} — --show <id> reads one{t.reset}")
    return 0


def cmd_steer(args: argparse.Namespace) -> int:
    """`gamebuilder steer "…"` — talk to the run that is already going.

    The loop reads `.gamebuilder/steer.jsonl` at every seam (between agent turns, at each role
    start, at each feature boundary). This command appends to that file from another process and
    then *stops short of claiming anything*: it reports the queue, never "delivered", because
    delivery is the loop's act and gets its own receipt. `--list` shows both sides.
    """
    from .core.steer import SteerError, SteerInbox

    t = _theme(args)
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    cfg = load_config(workspace=ws)
    inbox = SteerInbox(ws, file=getattr(cfg.autopilot, "steer_file", ""),
                       max_note_chars=int(getattr(cfg.autopilot, "steer_note_chars", 2000)))

    if getattr(args, "clear", False):
        n = inbox.clear()
        print(f"  {t.yellow}dropped{t.reset} {n} unread input(s) — delivered ones stay receipted")
        return 0

    kind, text = "note", ""
    if getattr(args, "feature", ""):
        kind, text = "feature", args.feature
    elif getattr(args, "skip", ""):
        kind, text = "skip", args.skip
    elif getattr(args, "extend", ""):
        raw = str(args.extend).strip()
        kind, text = "extend", (raw if any(ch.isdigit() for ch in raw) else raw)
    elif getattr(args, "stop_", False):
        kind, text = "stop", "wind down after this feature (operator request)"
    elif getattr(args, "text", ""):
        kind, text = "note", args.text

    if getattr(args, "list", False) or not kind:
        pend = inbox.pending()
        state = inbox.queue_state()
        if args.json:
            print(json.dumps({"queue": state,
                              "pending": [n.to_dict() for n in pend],
                              "heard": len(inbox._load_delivered())}, indent=2))
            return 0
        if not pend:
            print(f"  {t.muted}queue empty — nothing waiting for the loop{t.reset}")
        else:
            print(f"  {t.muted}     age  kind      to            from          text{t.reset}")
            for n in pend[-30:]:
                # the seq is a delivery key, not a thing to type: show enough of it to cross-check
                # against --json, and spend the column on what the note actually says
                print(f"  {t.muted}#{str(n.seq)[-5:]:<4}{t.reset}{n.age_s():>5.0f}s  {n.kind:<8}  "
                      f"{n.to:<12}  {n.author:<12}  {truncate_to(n.text, 58)}")
            print(f"  {t.muted}{len(pend)} waiting · heard so far: "
                  f"{len(inbox._load_delivered())}{t.reset}")
        for bad in state.get("unreadable", []):
            print(f"  {t.yellow}!{t.reset} {inbox.path.name}: {bad} — that input was never queued")
        if state.get("error"):
            print(f"  {t.red}!{t.reset} {state['error']}")
        return 0

    try:
        note = inbox.post(kind, text, to=args.to or "*",
                          **({"target": args.skip} if kind == "skip" else {}))
    except SteerError as exc:
        print(f"  {t.red}refused{t.reset} {exc}", file=sys.stderr)
        if exc.hint:
            print(f"  {t.muted}next: {exc.hint}{t.reset}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"  {t.red}cannot write{t.reset} {inbox.path}: {exc}", file=sys.stderr)
        print(f"  {t.muted}next: is {ws} writable? the queue is a file the loop reads.{t.reset}",
              file=sys.stderr)
        return 2
    where = {"feature": "the ledger, ahead of agent work",
             "skip": f"the ledger — {args.skip} blocked",
             "stop": "the loop (finishes the feature in flight, then exits)",
             "extend": f"{note.to if note.to != '*' else 'the capped role'}: turn credit at the cap",
             }.get(kind) or (note.to if note.to != "*" else "whoever is next")
    print(f"  {t.green}✓ posted{t.reset} {t.bold}{kind}{t.reset} → {where}  "
          f"{t.muted}{truncate_to(note.text, 56)}{t.reset}")
    print(f"  {t.muted}queue: {inbox.queue_state()['pending']} pending · delivery is the loop's "
          f"act, not this command's — watch with: gamebuilder steer --list{t.reset}")
    return 0


def cmd_vision(args: argparse.Namespace) -> int:
    """`gamebuilder vision [frame]` — the same lane the agent calls, from the command line.

    Deliberately routed through `tools.vision.VisionTools` rather than a CLI-only code path: the
    jail, the capability probe and the fail-closed parse are the honesty boundary, and a debug
    command that bypassed them would print a greener answer than the agent would ever get.

    Exit codes: 0 reviewed and nothing blocking, 1 reviewed and the frame is blank/blocking,
    2 no verdict at all (endpoint down, no frame, not an image, unreadable reply).
    """
    from .core.journal import Journal
    from .llm.client import LLMClient
    from .llm.tokens import TokenEstimator
    from .safety.sandbox import WorkspaceJail
    from .safety.watchdog import MemoryWatchdog
    from .tools.vision import VisionTools

    t = _theme(args)
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    cfg = load_config(workspace=ws)
    cfg.ensure_dirs()
    caps = Caps(cfg, ws)
    jail = WorkspaceJail(ws, cfg.safety.deny_write_globs)
    wd = MemoryWatchdog.from_cfg(cfg.host)
    client = LLMClient(cfg.llm, TokenEstimator(cfg.ctx.chars_per_token))
    vt = VisionTools(cfg, caps, jail, wd, None, Journal(cfg, jail), client=client)
    try:
        if args.probe:
            res = vt.status()
            if args.json:
                print(json.dumps({"ok": res.ok, "content": res.content,
                                  **(res.data or {})}, indent=2, default=str))
            else:
                print(res.content)
            return 0 if res.ok else 1
        res = vt.inspect(path=args.frame or "", question=args.ask or "", brief=args.brief or "",
                        against_gdd=bool(args.against_gdd))
        if args.json:
            print(json.dumps({"ok": res.ok, "kind": res.kind, "error": res.error,
                            "hint": res.hint, **(res.data or {})}, indent=2, default=str))
        elif res.ok:
            print(f"{t.cyan}frame{t.reset} {args.frame or '(newest)'}  {t.muted}{cfg.llm.model}"
                  f"{t.reset}")
            print(res.content)
        else:
            print(f"{t.red}✗ {res.error or res.kind or 'no verdict'}{t.reset}")
            if res.content:
                print(res.content)          # a blocking review still has the observation to show
            if res.hint:
                print(f"  {t.muted}→ {res.hint}{t.reset}")
        if res.kind == "vision-blocking":
            return 1
        return 0 if res.ok else 2
    finally:
        try:
            wd.stop()
        except Exception:                                       # noqa: BLE001 - teardown never fails a run
            pass


GODOT_VIEWS = {"project": "project", "scenes": "scenes", "tree": "scene", "scripts": "scripts",
               "settings": "settings", "input": "input", "refs": "refs"}
GODOT_PASSES = ("audit", "validate", "test", "eval", "scene", "light", "playtest", "import",
                "status")
GODOT_WORDS = tuple(GODOT_VIEWS) + GODOT_PASSES


def cmd_godot(args: argparse.Namespace) -> int:
    """`gamebuilder godot …` — the engine lane read from a human keyboard.

    Goes through `Harness`'s registry rather than constructing a `GodotCLI` here: the guard, the
    capability probe, the jail, the memory admission and the one GPU seat are the honesty boundary,
    and a debug command that skipped them would print a greener answer than the agent ever gets.
    The read views (`inspect`, `audit`) spawn no engine at all, which is what makes them worth
    asking from a terminal instead of opening an editor.

    Exit codes: 0 the lane said yes, 1 it said no (a problem was found), 2 it could not be asked at
    all (no Godot binary, lane not registered).
    """
    t = _theme(args)
    h = Harness.build(workspace=args.dir or os.getcwd(), mcp_enabled=False, engine="godot")
    try:
        if not h.caps.have("godot"):
            print(f"{t.red}no Godot binary found{t.reset}  {t.muted}`gamebuilder doctor` says what "
                  f"is missing; `gamebuilder init --only godot` installs it{t.reset}")
            return 2

        verb = args.verb or "project"
        if verb in GODOT_VIEWS:
            name, call = "godot_cli_inspect", {"target": GODOT_VIEWS[verb],
                                   "path": args.target or ""}
        elif verb == "audit":
            name, call = "godot_cli_audit", {}
        elif verb == "playtest":
            name, call = "godot_cli_playtest", {
                "scene": args.target or args.scene or "", "frames": int(args.frames or 240)
                if args.frames else 240}
        elif verb == "light":
            name, call = "godot_cli_environment", {
                "apply": bool(args.apply), "scene": args.target or args.scene or "",
                "spec": args.spec or "", "from_bible": not bool(args.spec)}
        elif verb == "import":
            name, call = "godot_cli_import", {}
        elif verb == "status":
            name, call = "godot_cli_status", {}
        elif verb == "validate":
            name, call = "godot_cli_validate", {"verbose": not args.quiet, "force": bool(args.force)}
        elif verb == "test":
            name, call = "godot_cli_test", {"only": args.only or ""}
        elif verb == "eval":
            name, call = "godot_cli_eval", {"code": args.target or args.code or "",
                                            "scene": args.scene or "",
                                            "frames": int(args.frames or 0)}
        elif verb == "scene":
            name, call = "godot_cli_scene", {
                "op": args.op or "list", "scene": args.target or "", "type": args.type or "",
                "name": args.name or "", "parent": args.parent or ".", "node": args.node or "",
                "props": args.props or "", "script": args.script or "",
                "signal": args.signal or "", "to": args.to or "", "method": args.method or ""}
        else:
            print(f"{t.red}unknown godot verb {verb!r}{t.reset}  {t.muted}one of: "
                  f"{', '.join(GODOT_WORDS)}{t.reset}")
            return 2

        if h.registry.get(name) is None:                       # engine present, lane not wired
            print(f"{t.red}{name} is not registered{t.reset}  {t.muted}`gamebuilder tools` lists "
                  f"what is{t.reset}")
            return 2
        res = h.registry.call(name, call)
        if args.json:
            print(json.dumps({"ok": res.ok, "kind": res.kind, "error": res.error,
                              "hint": res.hint, **(res.data or {})}, indent=2, default=str))
        elif res.ok:
            print(res.content)
        else:
            print(f"{t.red}✗ {res.error or res.kind or name}{t.reset}")
            if res.content:
                print(res.content)
            if res.hint:
                print(f"  {t.muted}→ {res.hint}{t.reset}")
        if not res.ok and res.kind in ("not-found", "no-binary", "unknown", "tool-error"):
            return 2
        return 0 if res.ok else 1
    finally:
        h.shutdown()


def cmd_evidence(args: argparse.Namespace) -> int:
    """`gamebuilder evidence` — read the loop's claims back, and check them while reading.

    The ledger is written by the lane that ran the engine pass; this command only reads it, and it
    re-hashes every artefact as it goes. A claim whose log has moved is reported as unprovable and
    exits non-zero, so it can be used as a CI gate and not just as a screen.
    """
    from .core.evidence import LEDGER_FILE, EvidenceLedger

    t = _theme(args)
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    cfg = load_config(workspace=ws)
    ledger = EvidenceLedger(cfg.paths.artifacts_dir / LEDGER_FILE)
    records = ledger.records(limit=max(1, int(args.last or 5)))

    def problems_for(r):
        # `--verify` re-reads and re-hashes every artefact; without it the recorded state is enough.
        return ledger.check(r) if args.verify else r.reasons()

    if args.json:
        print(json.dumps([r.to_dict() for r in records], indent=2, default=str))
        return 0 if all(problems_for(r) == [] for r in records) else 1
    if not records:
        print(f"{t.muted}no claims recorded — nothing has been verified and committed from "
              f"{ws} yet{t.reset}")
        return 0
    bad = 0
    for r in records:
        problems = problems_for(r)
        bad += 1 if problems else 0
        mark = f"{t.green}✓{t.reset}" if not problems else f"{t.red}✗{t.reset}"
        print(f"{mark} {ledger.render(r, problems)}")
        print()
    if bad:
        print(f"{t.red}{bad} claim(s) in this window are not provable{t.reset}"
              f"  {t.muted}the artefacts above are the receipt; without them it is opinion{t.reset}")
        return 1
    print(f"{t.muted}{len(records)} claim(s), every artefact still says what the pass said{t.reset}")
    return 0


def cmd_shell(args: argparse.Namespace) -> int:
    from .ui.repl import REPL
    h = Harness.build(workspace=args.dir or os.getcwd(), brief=args.brief or "",
                      yes=args.yes, engine=args.engine, resume=args.resume,
                      mcp_enabled=not args.no_mcp)
    h.agent.approve_fn = None
    repl = REPL(h)
    h.agent.approve_fn = repl.approve
    try:
        if args.connect_mcp:
            for name, status in h.connect_mcp().items():
                print(f"  mcp {name}: {status}")
        return repl.run(brief=args.brief or "")
    finally:
        h.shutdown()


# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gamebuilder",
        description="Autonomous game-development agent shell for a single NVIDIA DGX Spark node.",
        epilog="Run `gamebuilder` with no subcommand to open the interactive shell here.")
    p.add_argument("--version", action="version", version=f"gamebuilder {__version__}")
    sub = p.add_subparsers(dest="cmd")

    def common(sp: argparse.ArgumentParser) -> argparse.ArgumentParser:
        sp.add_argument("--dir", "-C", default="", help="project directory (default: cwd)")
        sp.add_argument("--engine", default="auto", choices=["auto", "godot", "unity"])
        sp.add_argument("--yes", "-y", action="store_true", help="auto-approve heavy engine passes")
        sp.add_argument("--no-mcp", action="store_true", help="skip MCP bridges (batch lanes only)")
        sp.add_argument("--connect-mcp", action="store_true", help="connect configured MCP servers at start")
        sp.add_argument("--color", action="store_true", help="force colour")
        return sp

    sp = common(sub.add_parser("shell", help="interactive shell (the default)"))
    sp.add_argument("brief", nargs="?", default="", help="optional game brief to start from")
    sp.add_argument("--resume", default="", help="session id or 'last'")
    sp.set_defaults(func=cmd_shell)

    sp = common(sub.add_parser("run", help="one autonomous pass, non-interactive"))
    sp.add_argument("brief", nargs="*", help="the game brief")
    sp.add_argument("--resume", default="")
    sp.add_argument("--max-turns", type=int, default=int(os.environ.get("GB_MAX_TURNS", "0") or 0),
                    help="hard ceiling on agent turns for one pass (0 = no cap: the wall clock and "
                         "the circuit breaker are the budget)")
    sp.set_defaults(func=cmd_run)

    sp_doc = sub.add_parser("doctor", help="capability report")
    sp_doc.add_argument("--color", action="store_true")
    sp_doc.add_argument("--dir", "-C", default="")
    sp_doc.set_defaults(func=cmd_doctor)
    sp = sub.add_parser("init", help="install missing toolchain (dry-run by default)")
    sp.add_argument("--only", default="", help="comma list: " + ",".join(DEPS))
    sp.add_argument("--apply", action="store_true", help="actually install")
    sp.add_argument("--dry-run", action="store_true", help="explicit plan-only (the default)")
    sp.add_argument("--net-check", action="store_true",
                    help="only probe the hosts this plan needs (no writes, no sudo)")
    sp.add_argument("--retries", type=int,
                    default=int(os.environ.get("GB_INSTALL_RETRIES", 3)),
                    help="attempts per step for transient network faults (default 3)")
    sp.add_argument("--reinstall", action="store_true")
    sp.add_argument("--sha256", default="", help="expected checksum for the downloaded archive")
    sp.add_argument("--dir", "-C", default="")
    sp.add_argument("--color", action="store_true")
    sp.set_defaults(func=cmd_init)

    sp = common(sub.add_parser("status", help="one-screen state snapshot"))
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_status)
    sp = common(sub.add_parser("tools", help="list the agent's tools and their gates"))
    sp.set_defaults(func=cmd_tools)
    sp = common(sub.add_parser("art",
                               help="the look target the AAA gates enforce (read, seed, set)"))
    sp.add_argument("--seed", metavar="IDEA", default="", help="write a default target for this idea")
    sp.add_argument("--title", default="", help="name the project in the target")
    sp.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="palette=#0b0f1a,#1b2b4a,… | lighting=key_to_fill=4 | "
                         "perf=fps=60,frame_ms_p95=16.7 | materials=wet metal:0.9:0.25")
    sp.add_argument("--reset", action="store_true", help="clear the target (closes the look gates)")
    sp.add_argument("--doc", action="store_true", help="just re-render docs/ART_BIBLE.md")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_art)

    sp = common(sub.add_parser("assets",
                               help="the art budget, and the open asset library it can come from"))
    sp.add_argument("action", nargs="?", default="audit",
                    choices=["audit", "search", "vendor", "library"],
                    help="audit (default) | search | vendor | library")
    sp.add_argument("ids", nargs="*", default=[], metavar="ID",
                    help="asset ids for 'vendor' (from 'assets search')")
    sp.add_argument("--only", default="", help="subdirectory to audit (default: the project)")
    sp.add_argument("--budget", action="append", default=[], metavar="KEY=N",
                    help="max_tris_per_asset / max_tris_total / max_texture_side / "
                         "max_texture_mp / max_texture_mp_total / require_pbr")
    sp.add_argument("--all", action="store_true", help="list every texture, not just the meshes")
    sp.add_argument("-q", "--query", default="", help="what to search for, e.g. 'sci-fi crate'")
    sp.add_argument("--types", default="",
                    help="model,sprite,material,hdri,audio,music (comma list)")
    sp.add_argument("--license", dest="license", default="",
                    help="SPDX ids to allow for this call (default: the project allowlist)")
    sp.add_argument("--where", default="", action="append",
                    help="facet filter: 'triangles<=2000' (repeatable)")
    sp.add_argument("--source", default="", help="Kenney, Poly Haven, ambientCG, …")
    sp.add_argument("--sort", default="best", choices=["best", "light", "triangles", "name"])
    sp.add_argument("--limit", type=int, default=12, help="how many candidates to show")
    sp.add_argument("--out", default="", help="project-relative folder to vendor into")
    sp.add_argument("--variant", default="auto", help="a named variant, or 'auto'")
    sp.add_argument("--max-mb", dest="max_mb", type=float, default=0.0,
                    help="per-asset byte cap for this call")
    sp.add_argument("--apply", action="store_true",
                    help="vendor for real (without it, 'vendor' only prints the plan)")
    sp.add_argument("--licence-text", dest="licence_text", default="",
                    help="with 'library': print this licence's duties and full text")
    sp.add_argument("--receipts", action="store_true",
                    help="with 'library': re-check what this project took from the library "
                         "(files, hashes, licences, credit lines) — the bar's own check, printed")
    sp.add_argument("--since", type=float, default=0.0,
                    help="with --receipts: only receipts newer than this epoch seconds "
                         "(0 = the project's whole history)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_assets)

    sp = common(sub.add_parser("sessions",
                               help="the transcripts a run left behind (costs, then a transcript)"))
    sp.add_argument("--limit", type=int, default=20, help="how many sessions to list")
    sp.add_argument("--show", metavar="ID", default="", help="print one session's transcript")
    sp.add_argument("--tail", type=int, default=30, help="entries to print, newest last")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_sessions)
    sp = common(sub.add_parser("steer",
                               help="talk to a factory/autopilot that is already running"))
    sp.add_argument("text", nargs="?", default="",
                    help="guidance for whoever runs next (a plain sentence)")
    sp.add_argument("--feature", default="", help="put a feature on the ledger, ahead of agent work")
    sp.add_argument("--skip", default="", help="block a feature by id or title")
    sp.add_argument("--extend", default="", metavar="N",
                    help="turns to grant the capped session, e.g. 10")
    sp.add_argument("--stop", dest="stop_", action="store_true",
                    help="wind down: finish the feature in flight, then exit")
    sp.add_argument("--to", default="", metavar="ROLE",
                    help="address one role: designer|engineer|artist|qa|reviewer")
    sp.add_argument("--clear", action="store_true", help="drop everything unread")
    sp.add_argument("--list", action="store_true", help="show what is waiting to be heard")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_steer)

    sp = common(sub.add_parser(
        "godot", help="read or check the Godot project from the command line (no editor, no GPU "
                      "seat for the read views)"))
    sp.add_argument("verb", nargs="?", default="project", choices=list(GODOT_WORDS),
                    help="read: project · scenes · tree · scripts · settings · input · refs · audit "
                         "(all offline); run: validate · test · eval · scene · light · playtest · "
                         "import · status")
    sp.add_argument("target", nargs="?", default="",
                    help="the scene/script/res-path the verb is about, or the GDScript for `eval`")
    sp.add_argument("--only", default="", help="with `test`: one test name (a narrowed run is "
                                               "reported as narrowed, never as a suite)")
    sp.add_argument("--force", action="store_true",
                    help="with `validate`: re-run the engine passes instead of replaying a cached "
                         "green verdict")
    sp.add_argument("--code", default="", help="with `eval`: snippet (or just pass it as the target)")
    sp.add_argument("--scene", default="", help="with `eval`: boot this scene before the snippet")
    sp.add_argument("--frames", type=int, default=0,
                    help="with `eval`: pump N process frames first (physics/@onready settle)")
    sp.add_argument("--op", default="list",
                    choices=("list", "create", "add", "set", "attach", "connect", "remove"),
                    help="with `scene`: what to do to the scene")
    sp.add_argument("--apply", action="store_true",
                    help="with `light`: write the art bible's lighting/post into the scene, then "
                         "read it back from the engine (no flag = report only)")
    sp.add_argument("--spec", default="",
                    help="with `light`: JSON spec file inside the project to light from instead of "
                         "the art bible")
    for flag, helptext in (("--type", "node class for create/add (e.g. Label, Sprite2D)"),
                           ("--name", "node name for create/add"),
                           ("--parent", "parent path for add (default: the root, '.')"),
                           ("--node", "target node for set/attach/remove/connect"),
                           ("--props", "prop:value pairs, comma-separated (position:10,20)"),
                           ("--script", "res:// script for attach"),
                           ("--signal", "signal name for connect (e.g. pressed)"),
                           ("--to", "target node path for connect"),
                           ("--method", "handler method name for connect")):
        sp.add_argument(flag, help=helptext)
    sp.add_argument("--quiet", action="store_true",
                    help="with `validate`: the short verdict instead of every pass's log tail")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_godot)

    sp = common(sub.add_parser(
        "snapshot", help="checkpoint the whole project, list checkpoints, or roll back to one"))
    sp.add_argument("label", nargs="?", default="",
                    help="what this checkpoint is for (default: snapshot)")
    sp.add_argument("--list", action="store_true", help="list recorded checkpoints and verify them")
    sp.add_argument("--last", type=int, default=10, help="how many to list (default 10)")
    sp.add_argument("--rollback", metavar="ID", default=None,
                    help="restore this checkpoint (id or sha prefix; empty string = newest)")
    sp.add_argument("--reason", default="", help="why, recorded in the pre-rollback checkpoint")
    sp.add_argument("--remove-new", action="store_true",
                    help="with --rollback, also delete files created after the checkpoint "
                         "(never the .gamebuilder audit trail)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_snapshot)

    sp = common(sub.add_parser(
        "acceptance", help="show each feature's planned 'done' and whether anything checked it"))
    sp.add_argument("feature", nargs="?", default="",
                    help="feature id or a word from its title (default: what is active/next)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_acceptance)

    sp = common(sub.add_parser(
        "evidence", help="read the claims the loop has made, and re-check their artefacts"))
    sp.add_argument("--last", type=int, default=5, help="how many records to show (default 5)")
    sp.add_argument("--verify", action="store_true",
                    help="re-hash every artefact and exit 1 if a claim is no longer provable")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_evidence)

    sp = common(sub.add_parser(
        "vision", help="ask the multimodal model what a captured frame actually shows"))
    sp.add_argument("frame", nargs="?", default="",
                    help="PNG/JPEG under the project (default: newest .gamebuilder/frames/*.png)")
    sp.add_argument("--ask", "--question", dest="ask", default="",
                    help="what to answer specifically about the frame")
    sp.add_argument("--brief", default="", help="what the feature is supposed to show")
    sp.add_argument("--no-gdd", dest="against_gdd", action="store_false",
                    help="do not judge the frame against docs/GDD.md Art Direction")
    sp.add_argument("--probe", action="store_true",
                    help="report the vision lane instead of reviewing: endpoint, frames, "
                         "which ones have never been looked at")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_vision)

    sp = common(sub.add_parser(
        "autopilot", help="unattended build loop: one seed in, one verified feature per disposable "
                          "session, forever"))
    sp.add_argument("seed", nargs="*", help="the game idea, in one or two sentences")
    sp.add_argument("--features", type=int, default=0,
                    help="stop after N features (0 = no feature budget)")
    sp.add_argument("--minutes", type=float, default=0.0,
                    help="stop after N minutes of wall clock (0 = no time budget)")
    sp.add_argument("--turns", type=int, default=0,
                    help="agent turns per feature (default from config)")
    sp.add_argument("--push", action="store_true",
                    help="publish each verified feature commit with git push (opt-in, audited; "
                         "force/tag/mirror push stays refused)")
    sp.add_argument("--no-planner", action="store_true",
                    help="skip the LLM planner and use the deterministic backlog")
    sp.add_argument("--dry-run", action="store_true",
                    help="plan and show the next feature + the brief the session gets; run nothing")
    sp.add_argument("--reset", action="store_true",
                    help="start a new ledger from this seed (existing ledger is kept as .bak)")
    sp.add_argument("--quiet", action="store_true",
                    help="no live line and no per-tool chatter; keep the stamped ledger lines only")
    sp.add_argument("--json-lines", action="store_true",
                    help="agent plane: stdout becomes one JSON object per event (also "
                         "GB_OUTPUT=json); replaces the human narration, does not join it")
    sp.add_argument("--json", action="store_true", help="machine-readable run report")
    sp.set_defaults(func=cmd_autopilot)

    # `new` is the front door. `factory` is the engine room: correct, complete, and not the thing a
    # first-time builder should have to read. Everything `new` does is delegate to that same audited
    # command with the defaults a first run wants — one feature, and a hint telling the operator where
    # to watch. No second implementation: it builds its argv and goes back through `main()`.
    sp = common(sub.add_parser(
        "new", help="START HERE: type your game idea and the team plans it, then builds and commits "
                    "the first feature"))
    sp.add_argument("seed", nargs="*", metavar="IDEA",
                    help='the game, in one or two sentences — e.g. "a newsroom sim where the story '
                         'must ship before the deadline"')
    sp.add_argument("--features", type=int, default=1,
                    help="how many features to build now (default 1 — watch one land, then ask for more)")
    sp.add_argument("--bar", default="", choices=["", "slice", "aaa"],
                    help="quality bar: slice = honest gates, aaa = also gates fps/frame-time/draw calls")
    sp.add_argument("--minutes", type=float, default=0.0,
                    help="wall-clock budget for the whole build (0 = no ceiling)")
    sp.add_argument("--quiet", action="store_true", help="no live line; stamped ledger lines only")
    sp.add_argument("--json-lines", action="store_true", help="agent plane: JSON events on stdout")
    sp.add_argument("--dry-run", action="store_true",
                    help="just show the plan, the team roster and the brief — build nothing")
    sp.set_defaults(func=cmd_new)

    sp = common(sub.add_parser(
        "factory", help="unattended build TEAM: design → engineer → artist → QA → reviewer → commit, "
                        "one verified feature per set of disposable role sessions"))
    sp.add_argument("seed", nargs="*", help="the game idea, in one or two sentences")
    sp.add_argument("--features", type=int, default=0)
    sp.add_argument("--minutes", type=float, default=0.0)
    sp.add_argument("--turns", type=int, default=0,
                    help="hard ceiling on agent turns per feature (0 = no cap, the default: a "
                         "session iterates until the model stops calling tools or the minutes run "
                         "out)")
    sp.add_argument("--review-rounds", type=int, default=1,
                    help="how many times the reviewer may send the feature back for rework")
    sp.add_argument("--bar", default="", choices=["", "slice", "aaa"],
                    help="quality bar to score against (aaa also gates fps/frame-time/draw calls)")
    sp.add_argument("--push", action="store_true")
    sp.add_argument("--no-planner", action="store_true")
    sp.add_argument("--dry-run", action="store_true",
                    help="print the team roster and the engineer's brief; run nothing")
    sp.add_argument("--reset", action="store_true")
    sp.add_argument("--quiet", action="store_true",
                    help="no live line and no per-tool chatter; keep the stamped ledger lines only")
    sp.add_argument("--json-lines", action="store_true",
                    help="agent plane: one JSON object per event on stdout, no human narration "
                         "(also GB_OUTPUT=json)")
    sp.add_argument("--rollback-on-fail", action="store_true",
                    help="revert a feature whose own verify pass exited non-zero, back to the "
                         "checkpoint taken before it started (the pre-revert state is itself "
                         "checkpointed, so this is undoable)")
    sp.add_argument("--no-shared-brief", action="store_true",
                    help="hand every role the project to read for itself again: the behaviour "
                         "before the supervisor read it once per feature and handed the same bytes "
                         "to all five (more calls, more tokens, the same facts)")
    sp.add_argument("--no-precheck", action="store_true",
                    help="skip the engine-free structural gate that runs before QA. It normally "
                         "buys one named repair pass instead of paying for GPU passes to discover "
                         "a missing res:// that a file read had already named")
    sp.add_argument("--no-lessons", action="store_true",
                    help="do not retrieve this project's earlier failures into role briefs")
    sp.add_argument("--no-cost-ledger", action="store_true",
                    help="do not write .gamebuilder/run_metrics.jsonl (who paid for each feature)")
    sp.add_argument("--no-shots", action="store_true",
                    help="do not photograph the game while it builds. The loop takes one picture per "
                         "feature, after the check, so the panel can show the game changing; each one "
                         "is a real engine boot under a GL context, which is why it is bounded")
    sp.add_argument("--shots-per-run", type=int, default=None,
                    help="ceiling on those pictures for the whole run (0 = none)")
    sp.add_argument("--shot-gap", type=float, default=None,
                    help="minimum seconds between two pictures (default 240)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_factory)

    sp = common(sub.add_parser("gaps",
                               help="the queue of unsettled claims, in the order the loop will take "
                                    "them (screen is read-only; --work runs the scheduler)"))
    sp.add_argument("--limit", type=int, default=12, help="how many open gaps to show")
    sp.add_argument("--receipts", type=int, default=24, help="how many attempt receipts to tail")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--work", action="store_true",
                    help="run the scheduler against the wired lanes (offline-scan, measure, "
                         "asset-audit, engine-verify); this is the one that takes the GPU seat")
    sp.add_argument("--steps", type=int, default=4,
                    help="--work: stop after this many loop rounds including rounds that start "
                         "nothing — a bound that only counts work is not a bound")
    sp.add_argument("--minutes", type=float, default=0.0, help="--work: wall-clock bound")
    sp.add_argument("--oracle", action="append", default=[], metavar="NAME",
                    help="--work: restrict to these oracles (repeatable); an unwired name is a "
                         "refusal that names it")
    sp.set_defaults(func=cmd_gaps)

    sp = common(sub.add_parser("objective",
                               help="what \"better\" currently means: the spine, the targets, the measured index"))
    sp.add_argument("--raise", dest="raise_targets", action="store_true",
                    help="derive and put in force the next tier of targets")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_objective)

    sp = common(sub.add_parser("host",
                               help="what the Spark will afford right now, per kind of work"))
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_host)

    sp = common(sub.add_parser("roadmap", help="show/edit the feature ledger"))
    sp.add_argument("--add", default="", help="add a feature title")
    sp.add_argument("--unblock", default="", help="retry a blocked feature by id")
    sp.add_argument("--replan", action="store_true", help="ask the planner for more features")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_roadmap)

    # v2.0: the same controls as every subcommand above, in a key loop. `--once` is the plane the
    # tests and a pipe use — off a tty the console is a printout, never a blocked read.
    sp = common(sub.add_parser("console",
                               help="supervise a run from the keyboard (same commands, no new powers)"))
    sp.add_argument("--once", action="store_true",
                    help="print the board and exit (what a pipe or a screenshot gets)")
    sp.add_argument("--interval", type=float, default=3.0,
                    help="seconds between repaints when no key is pressed")
    sp.add_argument("--json", action="store_true", help="the board as data on stdout")
    sp.add_argument("--note", default="", help="the steer note to leave for the next key press")
    sp.add_argument("--serve", action="store_true",
                    help="serve the cockpit to your own browser on loopback (the box opens no window)")
    sp.add_argument("--port", type=int, default=8765,
                    help="port for --serve (default 8765; 0 picks a free one)")
    sp.set_defaults(func=cmd_console)
    return p


def cmd_gaps(args: argparse.Namespace) -> int:
    """`gamebuilder gaps` — the queue the broker will work next, in the order it will take it.

    Read-only and offline: no engine, no GPU seat, no tokens, and nothing written. A diagnostic that
    manufactured the queue it reports on (the `status`/GDD mistake, AGENTS.md rule 8) would be worse
    than no queue at all, so this only ever reads `.gamebuilder/gaps.json` and the receipts plane.
    """
    from .core.gaps import GapLedger

    t = _theme(args)
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    if getattr(args, "work", False):
        return _gaps_work(args, ws, t)
    led = GapLedger(ws / ".gamebuilder")
    loaded = led.load()
    st = led.stats()
    if args.json:
        print(json.dumps({"stats": st, "open": [g.to_dict() for g in led.open_gaps(args.limit)],
                         "blocked": [g.to_dict() for g in led.blocked()],
                         "settled": [g.to_dict() for g in led.settled(args.limit)],
                         "receipts": led.receipts(args.receipts), "loaded": loaded}, indent=1))
        return 0
    print(f"{t.bold}gap queue{t.reset} {t.muted}{ws / '.gamebuilder'}{t.reset}")
    if not loaded and not led.gaps:
        print(f"  {t.muted}nothing queued yet — the loop opens gaps from what it measures, "
              "never from a wish{t.reset}")
        return 0
    print(f"  {t.muted}{st['open']} open · {st['blocked']} blocked · {st['settled']} settled · "
          f"{st['retired']} retired · {st['total']} known to the ledger"
          + (f" · {st['torn']} torn line(s)" if st["torn"] else "") + t.reset)
    for line in led.render(args.limit):
        print(f"  {line}")
    blocked = [g for g in led.blocked()][:6]
    if blocked:
        print(f"  {t.yellow}blocked{t.reset}")
        for g in blocked:
            print(f"    {g.kind:<20} {g.subject[:40]:<40} {g.note[:70]}")
    retired = [g for g in led.gaps.values() if g.status == "retired"][:6]
    if retired:
        print(f"  {t.red}given up on (each with a written reason){t.reset}")
        for g in retired:
            print(f"    {g.kind:<20} {g.subject[:40]:<40} {g.note[:70]}")
    rec = led.receipts(args.receipts)[-8:]
    if rec:
        print(f"  {t.muted}last receipts{t.reset}")
        for r in rec:
            print(f"    {t.muted}{r.get('oracle', '?'):<18}{t.reset} "
                  f"{'ok ' if r.get('ok') else 'no '}{str(r.get('note', ''))[:64]}")
    return 0


def _objective_records(ws: Path) -> list:
    """The project's committed evidence records, or nothing at all.

    Three readers take this one answer — `objective`, the operator console and the broker's
    `measure` oracle — because a fact the screens disagree about is two facts. An unreadable ledger
    is "no evidence", which renders as *unknown*; reading it may never create it.
    """
    from .core.evidence import LEDGER_FILE

    try:
        return EvidenceLedger(ws / ".gamebuilder" / LEDGER_FILE).records()
    except Exception:                                       # noqa: BLE001 - the panel never fails the run
        log.debug("evidence ledger unreadable", exc_info=True)
        return []


def _offline_scan(ws: Path):
    """The engine-free structural read, or None when there is nothing to read.

    None must stay None: the scanner over a directory with no `project.godot` would report "no
    problems", which the spine would read as a clean project. Absence is unknown (AGENTS.md).
    """
    from .tools.godot_project import scan_project

    try:
        if (ws / "project.godot").is_file():
            return scan_project(ws)
    except Exception:                                       # noqa: BLE001 - "no project" is not "broken"
        log.debug("offline scan failed", exc_info=True)
    return None


def _roadmap_feature_dicts(rm) -> list:
    try:
        rm.load()
        return list(rm.features)
    except Exception:                                       # noqa: BLE001 - an unreadable plan is no plan
        log.debug("roadmap unreadable", exc_info=True)
        return []


def _objective_state(ws: Path):
    """Read the index, the book and the roadmap. Shared by the command and `status`.

    The scan is the *offline* one (`godot_project.scan_project`) so this stays free: an instrument
    panel that costs a completion or a GPU seat is a lie you pay for.
    """
    from .core.evidence import LEDGER_FILE
    from .core.gaps import GapLedger
    from .core.objective import ObjectiveBook, measure
    from .core.roadmap import Roadmap

    artifacts = ws / ".gamebuilder"
    records = _objective_records(ws)
    scan = _offline_scan(ws)
    features = []
    try:
        rm = Roadmap(artifacts / "roadmap.json")
        rm.load()
        features = list(rm.features)
    except Exception:                                       # noqa: BLE001
        log.debug("roadmap unreadable", exc_info=True)
    book = ObjectiveBook(artifacts)
    book.load()
    led = GapLedger(artifacts)
    led.load()
    idx = measure(artifacts, records=records, scan=scan, features=features,
                  ledger_path=str(artifacts / LEDGER_FILE))
    return idx, book, led, features


class AuditedEngineLane:
    """The engine oracle's one door: `godot_cli_validate` through the harness registry.

    `core/broker_lanes.py` could build a `GodotCLI` itself, and that is the failure: the guard, the
    capability probe, the jail, the memory admission and the single GPU seat live behind
    `registry.call`, so a scheduler that called the engine directly would print — and settle — a
    greener verdict than the agent is ever allowed. Same reason `gamebuilder godot validate` goes
    this way (see `cmd_godot`).
    """

    def __init__(self, harness) -> None:
        self._h = harness

    @property
    def available(self) -> bool:
        """Is the lane *wired* — not "will it pass".

        Deliberately not `caps.have("godot")`: a capability guess that says "no binary" would put
        the engine oracle into `unknown` before it had asked anything, and the answer to "can this
        project boot" belongs to the engine pass itself. `registry.call` answers `no-binary` when
        there is no binary, and the executor turns that verdict into `unknown` with the lane's own
        words — the same reason `cmd_godot` distinguishes "lane not registered" from "the lane
        said no".
        """
        try:
            return self._h.registry.get("godot_cli_validate") is not None
        except Exception:                                    # noqa: BLE001 - unknown, not broken
            return False

    def validate(self, *, force: bool = True):
        return self._h.registry.call("godot_cli_validate",
                                     {"force": bool(force), "verbose": False})

    def close(self) -> None:
        try:
            self._h.shutdown()
        except Exception:                                    # noqa: BLE001 - closing must not out-shout
            log.debug("engine lane shutdown failed", exc_info=True)


def _engine_lane(ws: Path):
    """The audited engine lane for a project, or None — which the engine oracle reads as `unknown`.

    Building the harness is the whole cost; a missing binary is reported by `available`, not by an
    exception, because "no Godot on this box" is a fact the ledger should record, not a crash.
    """
    try:
        lane = AuditedEngineLane(Harness.build(workspace=ws, mcp_enabled=False, engine="godot"))
    except Exception:                                        # noqa: BLE001 - "no lane" is a real answer
        log.debug("engine lane unavailable for %s", ws, exc_info=True)
        return None
    if not lane.available:
        log.debug("engine lane registered nothing for %s", ws)
        lane.close()
        return None
    return lane


def _gaps_work(args: argparse.Namespace, ws: Path, t) -> int:
    """`gamebuilder gaps work`: the scheduler, run against the lanes this build really has.

    `core/broker.py` is tested with doubles — right, for ordering, no-repeat and bounded waits —
    and this is the door where a claim meets the instrument that closes it. Two rules this command
    deliberately does **not** re-implement: only a gap's declared prover may settle it, and an
    oracle with no executor here is a receipt rather than a capability claim (`core/gaps.py`,
    asserted end-to-end in `tests/test_broker_executors.py`).
    """
    from .core.broker import Broker
    from .core.broker_lanes import WIRED, build_executors
    from .core.budget import Ration
    from .core.gaps import GapLedger
    from .core.metrics import RunMetrics
    from .core.objective import ObjectiveBook, Spine, measure
    from .core.roadmap import Roadmap
    from .host.dgx import SparkPlan, calibration, probe
    from .safety.gpu import GATE, completions_inflight

    art = ws / ".gamebuilder"
    wanted = {str(o).strip() for o in (args.oracle or []) if str(o).strip()}
    unwired = sorted(wanted - set(WIRED))
    if unwired:
        print(f"  {t.muted}refused: not wired on this build: {', '.join(unwired)}{t.reset}\n"
              f"    wired: {', '.join(WIRED)} — an unwired oracle is a refusal that names it, "
              f"not a capability claim{t.reset}")
        return 2

    led = GapLedger(art)
    led.load()
    book = ObjectiveBook(art)
    book.load()
    host_probe = probe(inflight=completions_inflight, seat=GATE.holder)
    plan = SparkPlan(host_probe, calibration=calibration(art))
    lane = _engine_lane(ws) if not wanted or "engine-verify" in wanted else None
    executors = {k: v for k, v in build_executors(ws, godot=lane).items()
                 if not wanted or k in wanted}
    if not executors:
        print(f"  {t.muted}refused: nothing to run: none of {sorted(wanted)} has an executor here"
              f"{t.reset}")
        return 2

    def index():
        """The same measurement `objective` prints, from the same readers.

        Passing `scan=None` here used to reopen the structural claim every loop: the broker
        re-checks a settled gap against the index, and an index that never looked at the tree
        says "still broken" — so the run settled the same gap over and over and billed itself
        for each re-settle.
        """
        return measure(art, records=_objective_records(ws), scan=_offline_scan(ws),
                       features=_roadmap_feature_dicts(Roadmap(art)),
                       ledger_path=str(art / "evidence.jsonl"))

    def refill(idx) -> int:
        """Where work comes from: every spine rung no artefact has earned yet.

        `holds()` is None when nobody has measured a rung, and None opens a gap just as False does:
        "nobody looked" is a claim to settle, not a rung to skip (AGENTS.md: absence is unknown,
        never zero). The ledger's no-repeat rule is what keeps a refill from spinning.
        """
        opened = 0
        try:
            for stage in Spine(idx).stages:
                if stage.holds(idx) is True:
                    continue
                before = len(led.gaps)
                led.open("spine", stage.key, oracle=stage.oracle, detail=stage.title,
                         origin="spine")
                opened += max(0, len(led.gaps) - before)
        except Exception:                                    # noqa: BLE001 - refill is a convenience
            log.debug("spine refill failed", exc_info=True)
        return opened

    quiet = bool(getattr(args, "json", False))
    feed = (lambda s: None) if quiet else (lambda s: print(f"    {t.muted}{s}{t.reset}"))
    broker = Broker(ledger=led, book=book, plan=plan, executors=executors, index=index,
                    budget=Ration(), metrics=RunMetrics(art / "run_metrics.jsonl"), reporter=feed,
                    max_steps=int(getattr(args, "steps", 0) or 4),
                    max_minutes=float(getattr(args, "minutes", 0) or 0),
                    max_waits=2, max_total_waits=6)
    try:
        rep = broker.run(refill=refill)
    finally:
        if lane is not None:
            lane.close()
    if quiet:
        print(json.dumps({"steps": rep.steps, "loops": rep.loops, "settled": rep.settled,
                          "emitted": rep.emitted, "refused": rep.refused, "waited": rep.waited,
                          "parked": rep.parked, "stopped": rep.stopped, "tokens": rep.tokens,
                          "spine_score": rep.spine_score, "spine_open": rep.spine_open},
                         sort_keys=True))
        return 0
    print(f"{t.bold}scheduler run{t.reset} {t.muted}{ws}{t.reset}")
    print(f"  {rep.loops} loops · {rep.settled} settled · {rep.emitted} opened · "
          f"{rep.waited} wait(s) · {rep.tokens:,} tokens")
    print(f"  stopped: {rep.stopped or 'step budget spent'}")
    print(f"  spine: {rep.spine_score:.0%}"
          + (f" · {rep.spine_open} still open" if rep.spine_open else " · complete"))
    return 0


def cmd_objective(args: argparse.Namespace) -> int:
    """`gamebuilder objective` — what "better" currently means, in measured numbers.

    The spine (is there a game yet?) then the targets in force. Unknown reads as `unmeasured`, never
    as zero: the whole point of this screen is that a run cannot pass a gate because nobody looked.
    """
    from .core.objective import Spine

    t = _theme(args)
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    idx, book, _led, features = _objective_state(ws)
    spine = Spine(idx)
    if args.raise_targets:
        n, refused = book.raise_targets(idx, feature=(features[-1].id if features else ""))
        verb = "target raised" if n == 1 else "targets raised"
        print(f"{t.green}{n} {verb}{t.reset} — the loop now owes these: "
              f"{', '.join(sorted(x.id for x in book.targets.values()))}")
        for r in refused:
            print(f"  {t.yellow}{r}{t.reset}")
        return 0
    if args.json:
        print(json.dumps({"spine": [{"key": s.key, "title": s.title, "holds": ok,
                                     "metric": s.metric, "oracle": s.oracle}
                                    for s, ok in spine.status()],
                          "spine_score": spine.score,
                          "index": {m: f.value for m, f in idx.facts.items()},
                          "unmeasured": idx.unknown,
                          "targets": [x.to_dict() for x in book.open_targets()],
                          "scorecard": book.scorecard(idx)}, indent=1, default=str))
        return 0
    print(f"{t.bold}objective{t.reset} {t.muted}{ws}{t.reset}")
    print(f"  {t.muted}index{t.reset}  {idx.summary()}")
    if spine.complete:
        print(f"  {t.green}spine 100% held{t.reset} — there is a playable ladder; polish is now legal work")
    else:
        print(f"  {t.yellow}spine {spine.score:.0%} held{t.reset} — nothing outranks this ladder:")
    for line in spine.render():
        print(line)
    # The scorecard, not `book.render()`: that helper renders the spine too, and a screen that
    # prints the same ladder twice teaches the operator to stop reading the screen.
    sc = book.scorecard(idx)
    print(f"  {t.muted}targets{t.reset}  {len(book.targets)} in force · {len(sc['met'])} met · "
          f"{len(sc['missed'])} missed · {len(sc['unmeasured'])} unmeasured")
    for line in sc["missed"][:6]:
        print(f"    {t.red}✗{t.reset} {line}")
    for line in sc["unmeasured"][:6]:
        print(f"    {t.yellow}?{t.reset} {line}")
    for line in sc["met"][:3]:
        print(f"    {t.green}✓{t.reset} {line}")
    if not book.targets:
        print(f"  {t.muted}no targets in force: meeting nothing is not meeting everything "
              f"(run `gamebuilder objective --raise`){t.reset}")
    return 0


def cmd_host(args: argparse.Namespace) -> int:
    """`gamebuilder host` — what the box will afford right now, in the box's own numbers.

    Every refusal is printed with the probe that produced it, because the operator and the model both
    act on that word: `MemAvailable` means start nothing heavy, `completions-inflight` means wait for
    a slot, `temperature.gpu` means leave it alone. `N/A` from the binary reads as unknown, not zero.
    """
    from .host.dgx import (KIND_ENGINE, KIND_OFFLINE, KIND_SESSION, MAX_CONCURRENT_COMPLETIONS,
                           SparkPlan, calibration, probe)
    from .safety.gpu import GATE, completions_inflight

    t = _theme(args)
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    cal = calibration(ws / ".gamebuilder")
    hp = probe(inflight=completions_inflight, seat=GATE.holder)
    plan = SparkPlan(hp, calibration=cal)
    st = hp.state(force=True)
    payload = {"board": st.board, "is_spark": st.is_spark, "arch": st.arch, "cores": st.cores,
               "mem_total_gib": st.mem_total_gib, "mem_available_gib": st.mem_available_gib,
               "psi_some_avg10": st.psi_some_avg10, "gpu_util_pct": st.gpu_util_pct,
               "gpu_temp_c": st.gpu_temp_c, "inference_resident": st.inference_resident,
               "inference_resident_gib": st.inference_resident_gib,
               "completions_inflight": st.completions_inflight, "max_seqs": MAX_CONCURRENT_COMPLETIONS,
               "seat_holder": st.seat_holder, "missing_probes": st.missing,
               "decisions": {}, "calibration": {}}
    for kind in (KIND_OFFLINE, KIND_ENGINE, KIND_SESSION):
        d = plan.allow(kind)
        payload["decisions"][kind] = {"allowed": bool(d.allowed), "reason": d.reason,
                                      "probe": d.matched, "wait_s": plan.wait_s(kind)}
    for kind in ("offline", "engine", "session", "boot", "inference_tokens_per_s"):
        payload["calibration"][kind] = plan.estimate(kind)
    if args.json:
        print(json.dumps(payload, indent=1))
        return 0
    print(f"{t.bold}host{t.reset}  {plan.describe()}")
    if st.missing:
        print(f"  {t.yellow}unreadable{t.reset}: {', '.join(st.missing)} "
              f"{t.muted}(unknown is not zero; the heavy kinds refuse on it){t.reset}")
    for kind in (KIND_OFFLINE, KIND_ENGINE, KIND_SESSION):
        d = payload["decisions"][kind]
        glyph = f"{t.green}ok{t.reset}" if d["allowed"] else f"{t.yellow}no{t.reset}"
        est = payload["calibration"].get(kind if kind != "session" else "session", -1.0)
        timing = (f"{t.muted} · median {est:.1f}s{t.reset}" if est > 0 else
                  f"{t.muted} · unmeasured{t.reset}")
        print(f"  {glyph} {kind:<8} {d['reason'][:70]}"
              + (f" {t.muted}[{d['probe']}]{t.reset}" if not d["allowed"] and d["probe"] else "")
              + timing)
    print(f"  {t.muted}seat{t.reset} {st.seat_holder or 'free'} · {st.completions_inflight}/"
          f"{MAX_CONCURRENT_COMPLETIONS} streaming · free work is never gated")
    return 0


def cmd_console(args: argparse.Namespace) -> int:
    """`gamebuilder console` — the operator's board, running the same commands the CLI runs.

    Read-only by default. Panels come from `ui/viewmodel.py` (built with `read_only=True`, so the
    screen never creates a document, a ledger or an engine log that it then reports on — AGENTS.md
    rule 8), and every key is one existing subcommand dispatched through `cli.main()`, so the
    guard, the jail, the watchdog and the seat all still sit in front of it. Off a tty it is a
    printout: a piped `gamebuilder console` that blocked on a keystroke would be a hung job, not a
    UI.
    """
    from .ui.console import Console

    t = _theme(args)
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    c = Console(ws, theme=t)
    if getattr(args, "note", ""):
        c.note = args.note
    if getattr(args, "serve", False):
        return _serve_cockpit(ws, int(getattr(args, "port", 8765) or 0))
    if (getattr(args, "once", False) or getattr(args, "json", False)
            or not (hasattr(sys.stdin, "isatty") and sys.stdin.isatty())):
        return c.once(as_json=bool(getattr(args, "json", False)))
    return c.loop(interval=float(getattr(args, "interval", 3.0) or 3.0))


def _cockpit_banner(ws: Path, url: str) -> str:
    """What `console --serve` prints: the URL, and — when nothing runs *here* — where the run actually is.

    The panel is jailed to the project it was given, so a cockpit opened in the wrong directory can
    only say "nothing is running". That is true and it is useless, and it is exactly the dead panel
    an operator screenshots. The terminal that started it may look wider — a bounded, read-only scan
    of sibling projects — so the banner names the one that is busy and gives back the command that
    opens the right panel. The page itself still reads one directory and nothing else.
    """
    lines = [f"cockpit for {ws}", f"  {url}", "  (loopback only; Ctrl-C stops the panel)"]
    try:
        from .core.activity import live_neighbours, read_journal

        if read_journal(ws).available:
            return "\n".join(lines)
        near = live_neighbours(ws)
    except Exception:                                       # noqa: BLE001 - a hint is never a fault line
        return "\n".join(lines)
    if not near:
        return "\n".join(lines)
    first = near[0]
    doing = " ".join(x for x in (first.get("role"), first.get("tool")) if x)
    lines.append(f"  nothing is running in this project"
                 f" — {first['name']} is{': ' + doing if doing else ''}"
                 f" ({first['age_s']:.0f}s ago)"
                 + (f", and {len(near) - 1} more" if len(near) > 1 else ""))
    lines.append(f"  open that one instead: gamebuilder console --serve --dir {first['dir']}")
    return "\n".join(lines)


def _serve_cockpit(ws: Path, port: int) -> int:
    """`gamebuilder console --serve` — the cockpit, on loopback, printing the only URL that opens it.

    The box stays headless: nothing here opens a window or needs a display. It binds 127.0.0.1 (a
    non-loopback bind is refused by `ui/web.serve`, and there is deliberately no `--host` flag to ask
    for one), and the token in the printed line is what keeps a random page in the operator's own
    browser from driving a harness that can spend hours of GPU time.
    """
    from .ui.web import Refused, serve

    try:
        _httpd, cockpit = serve(ws, port=port, ready=lambda url: print(_cockpit_banner(ws, url)))
    except Refused as exc:
        print(f"refused: {exc.reason}")
        return 2
    except OSError as exc:
        # An occupied port is the common case and the operator must know which number to change.
        print(f"could not bind 127.0.0.1:{port} — {exc}\n  try another port: "
              f"gamebuilder console --serve --port {port + 1}")
        return 2
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    return print_doctor(None)


# --------------------------------------------------------------------------- #
# autopilot — one seed in, one verified feature per disposable session, forever
# --------------------------------------------------------------------------- #
def _autopilot_setup(args: argparse.Namespace, t, *, colour_env: bool = True):
    """Shared setup for `autopilot` and `factory`: config, ledger, endpoint check, planner."""
    from .core.planner import caps_note_for, plan_features
    from .core.roadmap import Roadmap
    from .llm.client import LLMClient
    from .llm.tokens import TokenEstimator

    seed = " ".join(getattr(args, "seed", []) or []).strip()
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    cfg = load_config(workspace=ws)
    if getattr(args, "turns", 0):
        cfg.autopilot.max_turns_per_feature = int(args.turns)
    cfg.ensure_dirs()
    ledger = Roadmap(cfg.paths.artifacts_dir / "roadmap.json",
                     cfg.paths.docs_dir / "ROADMAP.md",
                     max_attempts=cfg.autopilot.max_feature_attempts)
    if getattr(args, "reset", False):
        if ledger.path.is_file():
            ledger.path.replace(ledger.path.with_suffix(".json.bak"))
        ledger.features, ledger._seq, ledger.created = [], 0, 0.0
        ledger.save()
    client = LLMClient(cfg.llm, TokenEstimator(cfg.ctx.chars_per_token))
    ok, msg = client.health()
    caps = Caps(cfg, ws)
    planner = None
    if not getattr(args, "no_planner", False):
        def planner(sd, ledger_obj):                      # noqa: ANN001 - injected callable
            return plan_features(client, sd,
                                 done_titles=ledger_obj.done_titles(30),
                                 open_titles=[f.title for f in ledger_obj.open_features()],
                                 caps_note=caps_note_for(caps))
    return {"seed": seed, "ws": ws, "cfg": cfg, "ledger": ledger, "client": client,
            "caps": caps, "planner": planner, "endpoint_ok": ok, "endpoint_msg": msg}


def _machine_plane(args: argparse.Namespace) -> bool:
    """`--json-lines` or `GB_OUTPUT=json`: stdout becomes one JSON object per event, nothing else.

    The point is that another agent can supervise the factory without parsing colour, spinners or
    prose — and without the human plane quietly changing shape under it.
    """
    return bool(getattr(args, "json_lines", False)) or os.environ.get("GB_OUTPUT", "").lower() \
        in ("json", "jsonl")


def _make_feed(args: argparse.Namespace, *, quiet: bool = False, workspace=None):
    """The narration object the unattended lanes render through.

    `--quiet` keeps every committed line (stamped, so a `tee` log is still a timeline) and drops
    only the volatile ones: the repaint, the heartbeat and the per-tool lines. That is the
    difference between "I can read what it did" and "I can tell it is alive", so it is a flag and
    not a rewrite. `--json-lines`/`GB_OUTPUT=json` replaces the human plane with the machine one.

    With a `workspace`, the same events are also appended to that project's live journal
    (`core/activity.py`) so the cockpit can say what the loop is doing from another process — the
    panel is a reader and may not write what it reports on, so the lane that runs is the writer.
    `GB_LIVE_TAIL=0` turns the journal off; the terminal narration is unaffected either way.
    """
    from .ui.factory_feed import FactoryFeed

    machine = _machine_plane(args)
    journal = None if os.environ.get("GB_LIVE_TAIL", "").lower() in ("0", "false", "no") else True
    if quiet:
        return FactoryFeed(theme=_theme(args), enabled=False, quiet_s=0.0, tool_lines=False,
                           machine=machine, workspace=workspace, journal=journal)
    return FactoryFeed(theme=_theme(args), machine=machine, workspace=workspace, journal=journal)


def _live_run_opened(feed, mode: str, seed: str, ws, *, features: int = 0) -> None:
    """Open the live journal for a run the panel will watch (`core/activity.py`).

    The run must open and close it, not the screen: a beat left behind by a lane that exited quietly
    would keep a cockpit claiming "the engineer is checking the scripts" for the rest of the day.
    """
    journal = getattr(feed, "journal", None)
    if journal is None:
        return
    try:
        journal.run_opened(mode=mode, seed=seed, workspace=ws, features=int(features or 0))
    except Exception:                                       # noqa: BLE001 - a panel is never a fault line
        pass


class _DeadRun:
    """Stand-in for a report a lane never got to return, so the journal still says how it ended.

    A run that raised is precisely the run somebody is watching the panel for; leaving the last beat
    claiming "the engineer is checking the scripts" would be a confident statement about a moment
    that has passed.
    """

    stop_reason = "the run raised before it could report"
    done = 0
    failed = 0


def _live_run_closed(feed, rep) -> None:
    """Close the live journal: the last beat must describe the end, not the middle of the run."""
    journal = getattr(feed, "journal", None)
    if journal is None:
        return
    try:
        journal.run_closed(reason=getattr(rep, "stop_reason", "") or "",
                           done=int(getattr(rep, "done", 0) or 0),
                           failed=int(getattr(rep, "failed", 0) or 0),
                           stop_reason=getattr(rep, "stop_reason", "") or "")
    except Exception:                                       # noqa: BLE001
        pass


def _feed_hint(feed, t, *, quiet: bool = False) -> str:
    """One line telling the operator what they are about to see — and what they turned off."""
    if getattr(feed, "machine", False):
        return ""
    if quiet:
        return (f"  {t.muted}--quiet: stamped ledger lines only, no live activity line{t.reset}")
    if not feed.enabled:
        return (f"  {t.muted}no TTY: plain stamped lines, no live repaint — correct for "
                f"`| tee`, Ctrl-C finishes this feature then stops · steer it from another shell "
                f"with: gamebuilder steer \"…\"{t.reset}")
    return (f"  {t.muted}stamped clock on every line; the live line names the role and the tool "
            f"holding the box right now · Ctrl-C finishes this feature, then stops · "
            f"steer it while it runs: {t.reset}gamebuilder steer \"…\" {t.muted}(--list to watch "
            f"it get heard){t.reset}")


def _steer_lane(ws: Path, cfg):
    """The operator's input lane, shared by the loop and the screen that shows it."""
    from .core.steer import SteerInbox
    return SteerInbox(ws, file=getattr(cfg.autopilot, "steer_file", ""),
                      max_note_chars=int(getattr(cfg.autopilot, "steer_note_chars", 2000)),
                      poll_s=float(getattr(cfg.autopilot, "steer_poll_s", 0.5)))


def cmd_autopilot(args: argparse.Namespace) -> int:
    import signal

    from .core.autopilot import Autopilot

    t = _theme(args)
    parts = _autopilot_setup(args, t)
    seed, cfg, ledger = parts["seed"], parts["cfg"], parts["ledger"]
    if not seed and not args.dry_run:
        print('usage: gamebuilder autopilot "<game idea>"', file=sys.stderr)
        return 2
    if not parts["endpoint_ok"] and not args.dry_run:
        print(f"{t.red}endpoint not usable:{t.reset} {parts['endpoint_msg']}", file=sys.stderr)
        print(f"  {t.muted}the loop cannot think without {cfg.llm.base_url}; start the vLLM stack "
              f"or set GB_BASE_URL.{t.reset}", file=sys.stderr)
        return 3

    feed = _make_feed(args, quiet=getattr(args, "quiet", False), workspace=parts["ws"])
    inbox = _steer_lane(parts["ws"], cfg)
    loop = Autopilot(cfg, ledger, planner=parts["planner"], workspace=parts["ws"],
                     reporter=lambda m: feed.line(m), progress=feed, steer=inbox)
    feed.watch_inbox(inbox)

    def on_sigint(signum, frame):                          # noqa: ANN001 - signal handler
        if loop.abort.is_set():
            feed.stopped("hard stop requested — not waiting for the session")
            raise SystemExit(130)
        feed.stopped("finishing this feature, then stopping (Ctrl-C again to quit now)")
        loop.stop("interrupted")

    if hasattr(signal, "SIGINT"):
        try:
            signal.signal(signal.SIGINT, on_sigint)
        except (ValueError, OSError):                       # pragma: no cover - non-main thread
            pass

    if args.dry_run:
        if not ledger.features:
            loop._bootstrap_backlog(seed)
        nxt = ledger.next()
        print(f"{t.bold}plan{t.reset}  {t.muted}{ledger.stats()}{t.reset}")
        if nxt is None:
            print("  nothing queued — `gamebuilder roadmap --replan` to generate features")
            return 1
        print(f"  next: {t.cyan}{nxt.label()}{t.reset}")
        print(loop.brief(seed or ledger.seed or "(no seed supplied)", nxt))
        return 0

    if not feed.machine:
        print(f"{t.bold}gamebuilder autopilot{t.reset} {t.muted}{parts['ws']} · {cfg.llm.model} · "
              f"one feature per session · stop file {cfg.autopilot.stop_file}{t.reset}")
    feed.banner(_feed_hint(feed, t, quiet=bool(getattr(args, "quiet", False))))
    feed.attach()
    _live_run_opened(feed, "autopilot", seed, parts["ws"], features=int(args.features or 0))
    rep = None
    try:
        rep = loop.run(seed, max_features=args.features, max_minutes=args.minutes,
                       push=True if args.push else None)
    finally:
        feed.detach()
        feed.stop_role()
        # closed on every exit path, including the one that raised: a beat left claiming "the
        # engineer is checking the scripts" after the process died is the lie this lane exists to
        # remove, and an exception is exactly when somebody is watching the panel
        _live_run_closed(feed, rep if rep is not None else _DeadRun())
    if feed.machine:
        # one closing record, same plane as every line above it
        feed._emit_json({"ev": "report", "seed": rep.seed, "stop_reason": rep.stop_reason,
                        "wall_s": round(rep.wall_s, 1), "done": rep.done, "failed": rep.failed,
                        "exit_code": rep.exit_code(),
                        "outcomes": [o.__dict__ for o in rep.outcomes]})
    else:
        print()
        for line in summary_lines(rep, ledger, theme=t):
            print(line)
    if args.json and not feed.machine:
        print(json.dumps({"seed": rep.seed, "stop_reason": rep.stop_reason,
                          "wall_s": round(rep.wall_s, 1), "done": rep.done,
                          "failed": rep.failed,
                          "outcomes": [o.__dict__ for o in rep.outcomes]}, indent=2))
    return rep.exit_code()


def _continuation_seed(ledger: Any) -> str:
    """The brief an already-planned project can be continued from, or "" when there is none.

    Only the recorded seed and the plan's own open work count. Inventing a seed would be the panel
    manufacturing its own subject (AGENTS.md rule 8) one level down: a run whose brief nobody wrote
    is a fiction with a sha on it.
    """
    seed = str(getattr(ledger, "seed", "") or "").strip()
    if seed:
        return seed
    try:
        feats = list(getattr(ledger, "features", []) or [])
    except Exception:                                       # noqa: BLE001 - an unreadable ledger is "no plan"
        return ""
    for f in feats:
        if getattr(f, "status", "") in ("planned", "active", "failed"):
            title = str(getattr(f, "title", "") or "").strip()
            if title:
                return title
    return ""


def cmd_new(args: argparse.Namespace) -> int:
    """`gamebuilder new "<your game idea>"` — the one command that starts a game.

    A first run should not require knowing that the team is called `factory`, that it wants
    `--features`, or that a cockpit exists to watch it in. This says the idea, gets one verified
    feature built, and tells the operator where to look while it happens. It delegates by building a
    `factory` argv and re-entering `main()`, so the guard, the jail, the memory admission, the one
    device seat, the evidence gate and the journal are exactly the ones the typed command would meet —
    there is no easier path to a commit here than there is on the command line.
    """
    seed = " ".join(getattr(args, "seed", []) or []).strip()
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    if not seed:
        print("what should the game be? Tell me in a sentence and I will plan it and build the first "
              "feature, e.g.\n"
              '  gamebuilder new "a newsroom sim where the story must ship before the deadline" '
              f"--dir {ws}", file=sys.stderr)
        return 2
    if not (getattr(args, "dry_run", False) or getattr(args, "json_lines", False)):
        print(f"{ws.name}  ·  {seed[:72]}{'…' if len(seed) > 72 else ''}")
        print("  1  the team plans the idea into features (designer)")
        print("  2  one feature is built, verified and committed (engineer → artist → QA → reviewer)")
        print(f"  3  watch it live:  gamebuilder console --serve --dir {ws}")
    argv = ["factory", "--dir", str(ws), "--features", str(max(1, int(args.features or 1)))]
    if getattr(args, "bar", ""):
        argv += ["--bar", args.bar]
    if getattr(args, "minutes", 0):
        argv += ["--minutes", str(float(args.minutes))]
    if getattr(args, "quiet", False):
        argv.append("--quiet")
    if getattr(args, "json_lines", False):
        argv.append("--json-lines")
    if getattr(args, "dry_run", False):
        argv.append("--dry-run")
    argv.append(seed)                                        # the positional may follow the flags
    return main(argv)


def cmd_factory(args: argparse.Namespace) -> int:
    """`gamebuilder factory "<idea>"` — the team version of the loop."""
    import signal

    from .core.factory import GameFactory, ROLES

    t = _theme(args)
    parts = _autopilot_setup(args, t)
    seed, cfg, ledger = parts["seed"], parts["cfg"], parts["ledger"]
    if not seed and not args.dry_run:
        # Continuing a plan is not the same act as starting one. The ledger already carries the brief
        # it was planned from (`roadmap.json`'s own `seed`), and demanding it be retyped made "build
        # the next feature" inexpressible on the command line at all — which is how the cockpit's ▶
        # button came to name a command that could only ever exit 2. A project with nothing planned
        # still refuses, and names the line to type instead of printing a usage block.
        seed = _continuation_seed(ledger)
        if not seed:
            print(f'nothing is planned yet — start one deliberately:\n'
                  f'  gamebuilder factory "<your game idea>" --dir {parts["ws"]}', file=sys.stderr)
            return 2
    if not parts["endpoint_ok"] and not args.dry_run:
        print(f"{t.red}endpoint not usable:{t.reset} {parts['endpoint_msg']}", file=sys.stderr)
        return 3

    feed = _make_feed(args, quiet=getattr(args, "quiet", False), workspace=parts["ws"])
    # The 2026-process governors are opt-out, not opt-in: each one removes sessions, engine passes or
    # tokens from a feature, and none of them can remove a gate. An operator who does not trust one
    # of them turns it off here rather than editing a config file.
    cfg.autopilot.share_context = not getattr(args, "no_shared_brief", False)
    cfg.autopilot.precheck_before_qa = not getattr(args, "no_precheck", False)
    if getattr(args, "no_lessons", False):
        cfg.autopilot.lessons_in_brief = 0
    cfg.autopilot.record_costs = not getattr(args, "no_cost_ledger", False)
    cfg.autopilot.take_screenshots = not getattr(args, "no_shots", False)
    if getattr(args, "shots_per_run", None) is not None:
        cfg.autopilot.screenshots_per_run = max(0, int(args.shots_per_run))
    if getattr(args, "shot_gap", None) is not None:
        cfg.autopilot.screenshot_min_gap_s = max(0.0, float(args.shot_gap))
    inbox = _steer_lane(parts["ws"], cfg)
    gf = GameFactory(cfg, ledger, planner=parts["planner"], workspace=parts["ws"],
                     reporter=lambda m: feed.line(m), review_rounds=args.review_rounds,
                     bar=getattr(args, "bar", "") or None, progress=feed, steer=inbox,
                     rollback_on_fail=bool(getattr(args, "rollback_on_fail", False)))
    feed.watch_inbox(inbox)

    if args.dry_run:
        nxt = ledger.next() or ledger.add("Bootstrap a playable project", origin="operator")
        roster = gf.roles_for(nxt)
        print(f"{t.bold}team{t.reset}  " + " → ".join(roster))
        for name, why in gf.role_skips(nxt).items():
            # A role that is not on the roster is not missing: the reason is the fact that called it.
            print(f"  {t.muted}{name:<9}not convened — {why}{t.reset}")
        for name in roster:
            role = ROLES[name]
            print(f"  {t.cyan}{name:<9}{t.reset}{t.muted}{role.title}{t.reset}")
            print(f"           {t.muted}{len(role.allow)} scoped tools: "
                  f"{', '.join(role.allow[:6])}…{t.reset}")
        print()
        print(gf._role_brief(ROLES["engineer"], nxt, seed or ledger.seed,
                             pack=gf._pack_for(nxt),
                             lessons=gf._lessons_block(ROLES["engineer"], nxt)))
        return 0

    def on_sigint(signum, frame):                          # noqa: ANN001 - signal handler
        if gf.autopilot is not None and gf.autopilot.abort.is_set():
            feed.stopped("hard stop requested — not waiting for the role session")
            raise SystemExit(130)
        if gf.autopilot is not None:
            feed.stopped("finishing this feature, then stopping (Ctrl-C again to quit now)")
            gf.autopilot.stop("interrupted")

    if hasattr(signal, "SIGINT"):
        try:
            signal.signal(signal.SIGINT, on_sigint)
        except (ValueError, OSError):                       # pragma: no cover
            pass

    if not feed.machine:
        print(f"{t.bold}gamebuilder factory{t.reset} {t.muted}{parts['ws']} · {cfg.llm.model} · "
              f"design → engineer → [artist] → QA → reviewer → commit{t.reset}")
    feed.banner(_feed_hint(feed, t, quiet=bool(getattr(args, "quiet", False))))
    feed.attach()
    _live_run_opened(feed, "factory", seed, parts["ws"], features=int(args.features or 0))
    rep = None
    try:
        rep = gf.run(seed, max_features=args.features, max_minutes=args.minutes,
                     push=True if args.push else None)
    finally:
        feed.detach()
        feed.stop_role()
        _live_run_closed(feed, rep if rep is not None else _DeadRun())
    if feed.machine:
        feed._emit_json({"ev": "report", "seed": rep.seed, "stop_reason": rep.stop_reason,
                        "wall_s": round(rep.wall_s, 1), "done": rep.done, "failed": rep.failed,
                        "exit_code": rep.exit_code(),
                        "outcomes": [o.__dict__ for o in rep.outcomes]})
    else:
        print()
        for line in summary_lines(rep, ledger, theme=t):
            print(line)
        for line in cost_lines(gf, theme=t):
            print(line)
    if args.json and not feed.machine:
        print(json.dumps({"seed": rep.seed, "stop_reason": rep.stop_reason,
                          "wall_s": round(rep.wall_s, 1), "done": rep.done, "failed": rep.failed,
                          "outcomes": [o.__dict__ for o in rep.outcomes]}, indent=2))
    return rep.exit_code()


def cost_lines(gf, theme=None) -> list[str]:
    """What the team cost, read back out of the cost ledger the run wrote.

    A run that cannot say who did the work, how many of those calls were spent *reading* the project
    and which roles were deliberately not convened is not optimisable — it is only arguable. Printed
    only when the ledger has something in it, and read-only: nothing here decides anything.
    """
    t = theme or make_theme()
    try:
        s = gf.metrics.summary()
        lessons = gf.lessons.stats()
    except Exception:                                       # noqa: BLE001 - a summary never fails a run
        return []
    if not s.get("features") and not s.get("sessions"):
        return []
    out = [f"  {t.bold}team cost{t.reset}{t.muted}  {s['sessions']} role sessions · "
           f"{s['turns']} turns · {s['tool_calls']} tool calls "
           f"({s['reads']} of them reading the project){t.reset}"]
    for role, row in sorted(s.get("by_role", {}).items()):
        out.append(f"    {t.cyan}{role:<9}{t.reset}{t.muted}{row['sessions']:>3} session(s) · "
                   f"{row['turns']:>4}t{row['tool_calls']:>5}c{row['reads']:>5} reads{t.reset}")
    if s.get("skips"):
        for why, n in sorted(s["skips"].items(), key=lambda kv: (-kv[1], kv[0]))[:4]:
            out.append(f"    {t.yellow}not convened{t.reset}{t.muted}  {why} ×{n}{t.reset}")
    out.append(f"    {t.muted}memory      {lessons.get('lessons', 0)} lesson(s), "
               f"{lessons.get('repeats', 0)} of them repeats{t.reset}")
    return out


def team_row(workspace: Path, theme=None) -> str:
    """The `status` row about the unattended team: what it recorded, or that it never ran.

    A read of two files. It seeds nothing, creates nothing and does not claim a run happened — a
    project nobody has built yet reads `no factory run recorded`, which is the fact.
    """
    t = theme or make_theme()
    from .core.lessons import LESSONS_FILE, LessonStore
    from .core.metrics import METRICS_FILE, RunMetrics
    try:
        m = RunMetrics(Path(workspace) / ".gamebuilder" / METRICS_FILE).summary()
        l = LessonStore(Path(workspace) / ".gamebuilder" / LESSONS_FILE).stats()
    except Exception:                                       # noqa: BLE001 - a diagnostic may not raise
        return "no factory run recorded yet"
    if not m.get("features") and not m.get("sessions"):
        return "no factory run recorded yet — `gamebuilder factory \"<idea>\"`"
    # A run that billed four role sessions and never closed a feature is an interrupted run, and
    # "0/0 features shipped" reads like a healthy one that simply had nothing to do. Say which.
    feats = (f"{m['done']}/{m['features']} features shipped" if m.get("features")
             else "no feature finished — the last run stopped mid-feature")
    plural = "" if m["sessions"] == 1 else "s"
    return (f"{m['sessions']} role session{plural} · {m['turns']} turns · {m['tool_calls']} calls "
            f"({m['reads']} reads) · {feats} · "
            f"{l.get('lessons', 0)} lesson(s) remembered")


def summary_lines(rep, ledger, theme=None) -> list[str]:
    from .util.term import human_dur, make_theme, truncate_to
    # The old `make_theme(True)` colourised the summary even into a pipe or a `tee` log: escapes
    # in a file are not decoration, they are corruption. Same rule as the feed — colour only when
    # a terminal is reading.
    t = theme or make_theme()
    turns = getattr(rep, "turns", 0) or sum(o.turns for o in rep.outcomes)
    calls = getattr(rep, "tool_calls", 0) or sum(o.tool_calls for o in rep.outcomes)
    out = [f"  {t.green}{rep.done} feature(s) shipped{t.reset}, {rep.failed} without a verified "
           f"commit in {human_dur(rep.wall_s)}"
           + (f" · {turns} turns · {calls} tool calls" if turns else "")]
    from .ui.factory_feed import outcome_row
    # The same renderer the live timeline used, so the block at the end lines up with the rows the
    # operator watched scroll past — and the labels below share one column for the same reason.
    for o in rep.outcomes:
        out.append("  " + outcome_row(o, t))
    nxt = ledger.next()
    out.append(f"  {t.muted}backlog {t.reset}{ledger.stats()['open']} open · next "
               f"{truncate_to(nxt.title, 60) if nxt else '(replan: gamebuilder roadmap --replan)'}")
    if rep.stop_reason:
        out.append(f"  {t.muted}stopped {t.reset}{t.yellow}{rep.stop_reason}{t.reset}")
    out.append(f"  {t.muted}sessions{t.reset} {load_config().paths.sessions_dir}")
    return out


def cmd_roadmap(args: argparse.Namespace) -> int:
    from .core.planner import caps_note_for, plan_features
    from .core.roadmap import Roadmap
    from .llm.client import LLMClient
    from .llm.tokens import TokenEstimator

    t = _theme(args)
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    cfg = load_config(workspace=ws)
    ledger = Roadmap(cfg.paths.artifacts_dir / "roadmap.json",
                     cfg.paths.docs_dir / "ROADMAP.md",
                     max_attempts=cfg.autopilot.max_feature_attempts)
    if args.add:
        f = ledger.add(args.add, origin="operator")
        print(f"  {t.green}queued{t.reset} {f.id} — {f.title}")
    if args.unblock:
        f = ledger.get(args.unblock)
        if f is None:
            print(f"  {t.red}no such feature:{t.reset} {args.unblock}")
            return 2
        f.status, f.note, f.attempts = "planned", "", 0
        ledger.save()
        print(f"  {t.green}re-queued{t.reset} {f.id} — {f.title}")
    if args.replan:
        client = LLMClient(cfg.llm, TokenEstimator(cfg.ctx.chars_per_token))
        ok, msg = client.health()
        if not ok:
            print(f"  {t.red}planner needs the endpoint:{t.reset} {msg}", file=sys.stderr)
            return 3
        items = plan_features(client, ledger.seed, done_titles=ledger.done_titles(30),
                              open_titles=[f.title for f in ledger.open_features()],
                              caps_note=caps_note_for(Caps(cfg, ws)))
        added = ledger.seed_backlog(items, origin="agent")
        print(f"  {t.green}+{added}{t.reset} feature(s) from the planner "
              f"({len(items)} proposed, {len(items) - added} already known)")
    if args.json:
        print(json.dumps({"seed": ledger.seed, "stats": ledger.stats(),
                          "features": [f.to_dict() for f in ledger.features]}, indent=2))
        return 0
    print(ledger.markdown())
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Zero-config default: no subcommand ⇒ interactive shell in cwd.
    known = {"shell", "run", "doctor", "init", "status", "tools", "sessions", "steer", "godot",
             "vision", "evidence", "acceptance", "snapshot", "autopilot", "factory", "roadmap",
             "art", "assets", "gaps", "objective", "host", "console", "new",
             "--version", "--help", "-h"}
    if not argv or (argv[0] not in known and not argv[0].startswith("-")):
        argv = ["shell", *argv]
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    except BrokenPipeError:                               # | head
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
