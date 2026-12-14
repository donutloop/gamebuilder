"""The unattended lane's own setup and words — config, feed wiring, cost block, closing summary.

These helpers used to live in `cli.py` beside 23 other commands. They are not argument parsing:
they are the part of a run that decides what to read, what to show and what to bill. With one command
left, the CLI is a door and this is the room behind it — which also means these strings are now the
*only* thing the operator reads, so they may not name a command that no longer exists. Two habits
this module keeps:

* **Colour only when a terminal is reading.** Stamped, coloured lines into a pipe or a `tee` log are
  corruption, not decoration (`make_theme` is driven by the stream, never by optimism).
* **A summary states facts, and absence is a named absence.** `cost_lines` prints nothing when the
  ledger is empty rather than printing `0 role sessions`; a confident zero has been the bug in this
  project more than once.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any, Callable

from .config import load_config
from .util import diag
from .util.term import human_dur, make_theme, truncate_to

log = logging.getLogger("gamebuilder.report")

__all__ = ["theme_for", "machine_plane", "autopilot_setup", "make_feed", "feed_hint",
           "summary_lines", "cost_lines", "team_row"]


def _boots(value: Any) -> str:
    """How many times a session took the one GPU seat, printed honestly.

    A role that never sampled the gate leaves the figure unknown (`metrics.role(...,
    boots_from_names=False)`), and `?` is the truth; `0` would be the flattering zero this ledger has
    already been corrected for twice (`budget.spend`, `metrics.role`).
    """
    return "?" if value is None else str(int(value))


def theme_for(args: Any = None, stream: Any = None) -> Any:
    """A theme that matches the stream, honouring NO_COLOR/GB_NO_COLOR via `make_theme`."""
    forced = str(getattr(args, "color", "") or "").strip().lower()
    if forced in ("always", "on", "1", "true"):
        return make_theme(True)
    if forced in ("never", "off", "0", "false"):
        return make_theme(False)
    return make_theme(bool(stream is not None and stream.isatty()) if stream is not None
                      else sys.stdout.isatty())


def machine_plane(args: Any) -> bool:
    """`--json-lines` or `GB_OUTPUT=json`: stdout becomes one JSON object per event, nothing else."""
    return bool(getattr(args, "json_lines", False)) or \
        os.environ.get("GB_OUTPUT", "").lower() in ("json", "jsonl")


# --------------------------------------------------------------------------- #
# setup: config, ledger, endpoint, planner — the four things a run cannot start without
# --------------------------------------------------------------------------- #
def autopilot_setup(args: Any, t: Any, *, workspace: Path, seed: str,
                    say: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Everything `GameFactory` needs, or the reason it cannot start. No engine, no tokens spent.

    `say` is the boot announcer, and every step that can take seconds is announced **before** it is
    attempted. Three silences used to add up into the operator's question “is it wedged or is it
    booting?”: a config merge that reads files, a toolchain probe that boots godot for
    `--headless --version`, and one HTTP round trip that blocks for the whole request timeout when the
    inference server is up but wedged. A line printed on the way *in* is also the diagnosis when the
    process dies inside the step — the last thing said is what it was doing, which is the point.
    """
    from .caps import Caps
    from .core.planner import caps_note_for, plan_features
    from .core.roadmap import Roadmap
    from .llm.client import LLMClient
    from .llm.tokens import TokenEstimator

    def _say(text: str) -> None:
        if say is not None:
            try:
                say(text)
            except Exception:                                       # noqa: BLE001 - a boot line is not a run
                log.debug("the boot announcer swallowed a line", exc_info=True)

    ws = Path(workspace).expanduser().resolve()
    _say("config: merging GB_* with the project's own config …")
    cfg = load_config(workspace=ws)                          # the workspace resolves *first* (rule 7)
    if getattr(args, "turns", 0):
        cfg.autopilot.max_turns_per_feature = int(args.turns)
    cfg.ensure_dirs()

    _say(f"backlog: reading the feature ledger at {cfg.paths.artifacts_dir / 'roadmap.json'} …")
    ledger = Roadmap(cfg.paths.artifacts_dir / "roadmap.json",
                     cfg.paths.docs_dir / "ROADMAP.md",
                     max_attempts=cfg.autopilot.max_feature_attempts)

    client = LLMClient(cfg.llm, TokenEstimator(cfg.ctx.chars_per_token))
    # Announced *before* the call, because this is the one boot step that can block for the whole
    # request timeout: a server that is up-but-wedged answers `/v1/models` never.
    # The URL the probe *actually* requests, not one assembled by hand next to it: `base_url` already
    # carries `/v1` on this box, and the first version printed `…/v1/v1/models`, which read like a bug
    # in the client to everyone who saw the line. A display line states facts (rule 8) — so it asks the
    # client what it will call.
    try:
        _probe_url = client.url("models")
    except Exception:                                                # noqa: BLE001 - a display line
        _probe_url = f"{cfg.llm.base_url.rstrip('/')}/v1/models"
    _say(f"endpoint: asking {_probe_url} whether {cfg.llm.model} is resident …")
    ok, msg = client.health()
    _say(f"endpoint: {msg}")
    ok, msg = _boot_model_server_if_down(cfg, client, ok, msg,
                                         dry_run=getattr(args, "dry_run", False), say=_say)

    # The 2026-process governors are opt-out, not opt-in: each removes sessions, engine passes or
    # tokens, and none of them can remove a gate.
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
    # The give-up rule is a knob a *person* turns. By default the loop never stops itself (0): a bad
    # streak is answered by the escape ladder in core/stuck.py, and an operator who wants the old
    # behaviour asks for it here or with GB_STOP_AFTER_FAILURES.
    cfg.autopilot.stop_after_failures = max(0, int(getattr(args, "stop_after_failures", 0) or 0))

    # The engine row is the expensive silence of the whole boot: `--headless --version` is an engine
    # pass of up to 30 s, and it used to happen lazily inside the first thing that asked for a
    # capability — which is exactly where a run looked hung with no explanation. A dry run may not boot
    # what it is only describing, so it says "not probed" instead of spending the pass.
    if getattr(args, "dry_run", False):
        caps = Caps(cfg, ws, spawn_probes=False)
        _say("host: not probed (--dry-run boots nothing; the toolchain is not asked for its version)")
    else:
        _say("host: probing the toolchain — godot answers `--headless --version`, a real engine pass "
             "of up to 30 s …")
        caps = Caps(cfg, ws)
        eng = caps.get("godot")
        if eng.present:
            _say(f"host: godot {eng.version or 'version unknown'} · {eng.path}")
        else:
            _say(f"host: no godot binary — {eng.install or 'run make doctor to find out why'}")
    planner: Callable[[str, Any], Any] | None = None
    if not getattr(args, "no_planner", False):
        def planner(sd: str, ledger_obj: Any) -> Any:        # noqa: ANN001 - injected callable
            return plan_features(client, sd,
                                 done_titles=ledger_obj.done_titles(30),
                                 open_titles=[f.title for f in ledger_obj.open_features()],
                                 caps_note=caps_note_for(caps))

    return {"seed": seed, "ws": ws, "cfg": cfg, "ledger": ledger, "client": client, "caps": caps,
            "planner": planner, "endpoint_ok": bool(ok), "endpoint_msg": str(msg)}


def _boot_model_server_if_down(cfg: Any, client: Any, ok: bool, msg: str, *,
                               dry_run: bool, say: Callable[[str], None]) -> tuple[bool, str]:
    """A dead endpoint is usually not a broken box — it is a model server that is not running.

    The server is a Docker service and nothing in the boot path ever started it, so before the run
    gives up with exit 3, try to bring it up. This only boots a server that is already installed on
    the box (``allow_install=False``): a 35 GiB first-time setup belongs to ``make install``, never
    to a run discovering it mid-session. When the server is not installed the refusal says so and
    names the door, so the operator knows the difference between "the box is not ready" and "the
    box was not ready, and here is what makes it ready".

    Returns ``(ok, msg)`` — unchanged when there is nothing to do (endpoint up, a dry run, autostart
    off) or the boot did not bring the endpoint up. Extracted to a module function so the boot path
    is testable without standing up the whole of ``autopilot_setup``.
    """
    if ok or dry_run:
        return ok, msg
    try:
        from .model_server import autostart_enabled, ensure
        if not autostart_enabled():
            return ok, msg
        say("endpoint: the model server is not answering — attempting to boot it "
            "(only what is already installed on this box) …")
        res = ensure(cfg, allow_install=False, say=say)
        if res.ok:
            return client.health()
        say(f"endpoint: the model server did not come up — {res.detail}")
        return ok, msg
    except Exception as exc:                              # noqa: BLE001 - a failed boot is a fact, not a crash
        say(f"endpoint: the model-server boot attempt failed — {type(exc).__name__}: {exc}")
        return ok, msg


# --------------------------------------------------------------------------- #
# narration
# --------------------------------------------------------------------------- #
def make_feed(args: Any, *, theme: Any = None, workspace: Any = None, runlog: Any = None) -> Any:
    """The narration object the run renders through: terminal + live journal + run log.

    `--quiet` keeps every committed (stamped) line and drops only the volatile ones — the difference
    between "I can read what it did" and "I can tell it is alive". `--json-lines` swaps the human
    plane for the machine one and, with it, the input lane stays shut: a prompt in a JSON stream is
    corruption.
    """
    from .feed import FactoryFeed

    machine = machine_plane(args)
    # The feed's contract is `None` = build one from `workspace`, `False` = off, an object = use it.
    # Passing the *truthy* `True` here satisfied neither reading: `self.journal` became the literal,
    # every journal call became `getattr(True, name)` inside a swallow-everything try, and a run wrote
    # no timeline at all while looking healthy — the exact failure this lane exists to make visible.
    journal = False if os.environ.get("GB_LIVE_TAIL", "").lower() in ("0", "false", "no") else None
    if getattr(args, "quiet", False):
        return FactoryFeed(theme=theme, enabled=False, quiet_s=0.0, tool_lines=False,
                           machine=machine, workspace=workspace, journal=journal, runlog=runlog)
    return FactoryFeed(theme=theme, machine=machine, workspace=workspace, journal=journal,
                       runlog=runlog)


def feed_hint(feed: Any, t: Any, *, quiet: bool = False) -> list[str]:
    """What the operator is about to see, and what they just turned off. One or two lines, no more."""
    if getattr(feed, "machine", False):
        return []                                   # stdout belongs to the supervisor process
    if quiet:
        return [f"  {t.muted}--quiet: stamped ledger lines only, no live activity line{t.reset}"]
    if not getattr(feed, "enabled", False):
        return [f"  {t.muted}no TTY: plain stamped lines, no live repaint — correct for `| tee`; "
                f"Ctrl-C finishes this feature then stops{t.reset}"]
    return [f"  {t.muted}stamped clock on every line; the live line names the role and the tool "
            f"holding the box right now{t.reset}"]


# --------------------------------------------------------------------------- #
# the closing block
# --------------------------------------------------------------------------- #
def summary_lines(rep: Any, ledger: Any, *, theme: Any = None, resumed: bool = False,
                  session: str = "", session_wall: float = 0.0,
                  log_status: Any = None) -> list[str]:
    """The block printed when the run stops. Same renderer as the live timeline, one column each.

    `session_wall` is the operator's clock — from the moment they ran the command to the moment it
    closed — and it is said when it differs from `rep.wall_s`, which is only the *feature loop*. On
    `snake_03122026` the head printed `in 51s` for a run the journal had timed at 300.7 s, three lines
    above a cycle row that said `hypothesise 250s · construct 33s`: one question (how long was my run?)
    with two answers in the same block, neither of them wrong and both of them misleading. Absence of
    the figure is unknown, never a flattering zero: pass nothing and the head says what it always
    said, the loop's own wall.
    """
    from .feed import outcome_row

    t = theme or make_theme()
    outcomes = list(getattr(rep, "outcomes", []) or [])
    turns = getattr(rep, "turns", 0) or sum(o.turns for o in outcomes)
    calls = getattr(rep, "tool_calls", 0) or sum(o.tool_calls for o in outcomes)
    done = int(getattr(rep, "done", 0) or 0)
    failed = int(getattr(rep, "failed", 0) or 0)
    loop = float(getattr(rep, "wall_s", 0.0) or 0.0)
    wall = max(loop, float(session_wall or 0.0))
    head = f"  {t.green}{done} feature(s) shipped{t.reset}, {failed} without a verified commit in " \
           f"{human_dur(wall)}"
    if wall - loop >= 5.0:                       # a five-second rounding gap is not worth a clause
        head += (f" {t.muted}({human_dur(loop)} of it in the feature loop; the design, the contract "
                 f"and the boot took the rest){t.reset}")
    head += (f" · {turns} turns · {calls} tool calls across the features" if (turns or calls) else "")
    if resumed:
        head = f"  {t.cyan}continued{t.reset}{head[2:]}" if head.startswith("  ") else head
    out = [head]
    for o in outcomes:
        out.append("  " + outcome_row(o, t))
    try:
        stats = ledger.stats()
    except Exception:                                       # noqa: BLE001 - a ledger, not a fault line
        stats = {}
    nxt = ledger.next() if hasattr(ledger, "next") else None
    out.append(f"  {t.muted}backlog{t.reset} {stats.get('open', 'not read')} open · next "
               f"{truncate_to(nxt.title, 60) if nxt else '(nothing queued — the plan is finished)'}")
    reason = str(getattr(rep, "stop_reason", "") or "")
    if reason:
        out.append(f"  {t.muted}stopped {t.reset}{t.yellow}{reason}{t.reset}")
    # The door back, named. The loop does not stop itself (rule 18), so a stopped run is a run a
    # person ended — and the person is therefore the only one who can un-stop it. The 2026-12-05 run
    # ended with **0 shipped and 10 features still open**, printed `stopped interrupted`, and left the
    # terminal holding a `steer› ` prompt nobody was reading while the process walked out; the work was
    # sitting in the backlog and the command that resumes it was written nowhere the operator could
    # read. Nothing here resumes anything: an operator's stop is their act, and only their next act is
    # the un-stop. This line only stops the close from being a status report when it could be a handoff.
    try:
        open_left = int(stats.get("open"))
    except (TypeError, ValueError):
        open_left = None
    if open_left:
        out.append(f"  {t.muted}backlog open{t.reset} {open_left} feature(s) still queued · "
                   f"{t.muted}the loop stops only for a person, and only a person starts it again"
                   f"{t.reset}")
        # The **exact** command, taken from the CLI's own vocabulary rather than from memory. Written
        # first as `continue gamebuilder`, this line would have printed a command that does not exist:
        # the program is `gamebuilder`, its one subcommand is `autodiscovery`, and resuming is a flag
        # (`--resume`) — which `cli` already spells the same way. A door that does not open is worse
        # than no door, because the operator tries it once and stops reading the block (rule 20).
        try:
            from .cli import COMMAND as _cmd, PROGRAM as _prog      # noqa: PLC0415 - cli owns the name
        except Exception:                                       # noqa: BLE001 - a line, not a gate
            _cmd, _prog = "autodiscovery", "gamebuilder"
        out.append(f"  {t.cyan}continue{t.reset} {_prog} {_cmd} --resume {t.muted}— in this folder; "
                   f"it reads .gamebuilder/run.json and takes up the same session and backlog"
                   f"{t.reset}")
    if session:
        out.append(f"  {t.muted}session{t.reset} {session}")
    # The debug floor, said only when it actually swallowed something. `log.debug("why we dropped
    # it")` calls have existed in this package since the beginning and were unreachable twice over
    # — no handler, then a floor that hid them — so a debugging reader had no reason to suspect a
    # whole class of explanation existed at all. The count is measured at the floor, the flag named
    # is the one `cli` accepts, and the first suppressed event is quoted so the sentence can be
    # checked against the file it describes (rule 20: a hint names a door that opens).
    ls = log_status if isinstance(log_status, dict) else {}
    state = str(ls.get("state") or "")
    if state == "off":
        # A missing log is a named absence (rule 6 of the one-command lane), and the reason is the
        # one the writer recorded — not a guess about the filesystem.
        out.append(f"  {t.muted}log{t.reset} {t.yellow}off{t.reset}{t.muted} — "
                   f"{ls.get('reason') or 'not writable'}: the run kept no records of its own{t.reset}")
    elif state:
        counts = ls.get("counts")
        written = (sum(int(v or 0) for v in counts.values()) if isinstance(counts, dict) else 0)
        path = str(ls.get("jsonl") or ls.get("path") or "")
        where = path if path else f"{t.muted}(path unknown){t.reset}"
        said = f"  {t.muted}log{t.reset} {where}"
        if written:
            said += f"{t.muted} · {written} record(s){t.reset}"
        hidden = int(ls.get("suppressed") or 0)
        if hidden:
            # …and what the floor swallowed. `log.debug("why we dropped it")` has lived in this
            # package since the beginning and was unreachable twice over — no handler, then a floor
            # that hid it without saying how much — so a debugging reader had no reason to suspect a
            # whole class of explanation existed. The count is measured at the floor and the first
            # suppressed event is quoted, so the sentence can be checked against the file above it.
            first = str(ls.get("suppressed_first") or "")
            head = str(ls.get("suppressed_head") or "")
            said += (f"{t.muted} · {hidden} line(s) sat below the "
                     f"{t.yellow}{ls.get('level') or 'info'}{t.reset}{t.muted} floor and were not written")
            if first:
                # Name the line, not the verb: a reader opens the file looking for a thing, and
                # `the first was \`log\`` (the bridge's literal event name) named nothing at all.
                said += f"; the first was `{first}`" + (f" {t.muted}— {head[:88]}{t.reset}"
                                                        if head else "")
            said += (f" — {t.cyan}--log-level debug{t.reset}{t.muted} (or GB_LOG_LEVEL=debug) keeps "
                     f"what the loop knows and the screen does not show{t.reset}")
        out.append(said)
    return out


def cost_lines(gf: Any, *, theme: Any = None, attention: Any = None,
             cycle: Any = None) -> list[str]:
    """What the team cost, read back out of the ledger the run wrote. Silent when it is empty."""
    t = theme or make_theme()
    try:
        s = gf.metrics.summary()
        lessons = gf.lessons.stats()
    except Exception:                                       # noqa: BLE001 - a summary never fails a run
        return []
    if not s.get("features") and not s.get("sessions"):
        return []
    tok = s.get("tokens")
    # The screen and the ledger must not answer "what did this cost?" in two different currencies:
    # the live line has always printed a token figure, and the closing block read a column the team
    # lane never filled. Unknown is said out loud rather than as a flattering zero.
    figure = (f"{tok:,} tok" if isinstance(tok, int) and tok else
              ("tokens unknown — the endpoint reported no usage" if tok is None else "0 tok"))
    out = [f"  {t.bold}team cost{t.reset}{t.muted}  {s['sessions']} role sessions · "
           f"{s['turns']} turns · {s['tool_calls']} tool calls "
           f"({s['reads']} of them reading the project) · "
           f"{_boots(s.get('engine_passes'))} engine pass(es) · {figure}{t.reset}"]
    for role, row in sorted(s.get("by_role", {}).items()):
        rt = row.get("tokens")
        rt_txt = (f"{rt:,} tok" if isinstance(rt, int) and rt else
                  ("tok unknown" if rt is None else "0 tok"))
        out.append(f"    {t.cyan}{role:<9}{t.reset}{t.muted}{row['sessions']:>3} session(s) · "
                   f"{row['turns']:>4}t{row['tool_calls']:>5}c{row['reads']:>5} reads"
                   f"{_boots(row.get('engine_passes')):>5} boots · "
                   f"{rt_txt:>12}{t.reset}")
    for why, n in sorted(s.get("skips", {}).items(), key=lambda kv: (-kv[1], kv[0]))[:4]:
        out.append(f"    {t.yellow}not convened{t.reset}{t.muted}  {why} ×{n}{t.reset}")
    out.append(f"    {t.muted}memory      {lessons.get('lessons', 0)} lesson(s), "
               f"{lessons.get('repeats', 0)} of them repeats{t.reset}")
    try:
        queued = gf.hypotheses.queue()
        asked = len(gf.hypotheses.asked_fps())
    except Exception:                                          # noqa: BLE001 - a display line, not a gate
        queued, asked = [], 0
    if queued:
        # Only when there is a queue: an operator who never generates a hypothesis should not be shown
        # wallpaper about curiosity, and a run that queued thirty questions must not be able to hide that
        # it paid for one. `asked` is the honest denominator — a question nobody asked is not knowledge.
        out.append(f"    {t.muted}questions     {len(queued)} queued, {asked} asked — the loop's own, "
                   f"from measured absences (docs/MODEL.md){t.reset}")
    try:
        from .core.agenda import summary as agenda_summary
        ag = agenda_summary(gf.workspace)
    except Exception:                                          # noqa: BLE001 - a display line, not a gate
        ag = {"spends": {}, "total": 0, "quarantine": ""}
    if ag.get("total"):
        # Only when the supervisor actually bought something. The number matters to an operator on this
        # box because each of these is a GPU boot that no role session billed, and it is the figure that
        # answers "who paid for the re-ask?" without reading the JSONL by hand.
        bought = " · ".join(f"{k}×{n}" for k, n in sorted(ag["spends"].items()))
        out.append(f"    {t.muted}agenda        {ag['total']} measurement(s) bought by the supervisor "
                   f"({bought}) — billed in run_metrics{t.reset}")
        if ag.get("calibration"):
            # The allocator's ranking is only defensible if its yields are visible. A run that bought five
            # boots and moved one belief should not be able to present that as five measurements.
            scored = " · ".join(f"{k} {v}" for k, v in sorted(ag["calibration"].items()))
            out.append(f"    {t.muted}agenda gains{t.reset}{t.muted}  {scored} moved a belief"
                       + (f", {ag['wasted']} bought silence" if ag.get("wasted") else "")
                       + f"{t.reset}")
    if ag.get("quarantine"):
        # The gauge contradicting itself is news every time it is still true: an operator who sees the
        # causal gates go quiet deserves to know the instrument is parked, not that nobody asked.
        out.append(f"    {t.yellow}gauge parked{t.reset}{t.muted}  {diag.clip(ag['quarantine'], 150)}{t.reset}")
    # §3.5's diversity instrument (§3.5): who the loop *looked at*, not how much it spent looking. A run
    # can bill honestly and still have forced one node property for twenty hours, and nothing else on this
    # screen says so. Read-only — it costs one directory scan, gates nothing, and says nothing when the
    # project is too young for the question to mean anything.
    try:
        from .core import diversity as dv
        # One read, one voice: the caller may hand us the report it already recorded, and computing a
        # second one here would let the screen and the ledger answer "what did the loop look at?" from
        # different bytes.
        att = attention if attention is not None else dv.report(gf.workspace)
        said = dv.note(att)
    except Exception:                                          # noqa: BLE001 - a display line, not a gate
        att, said = None, ""
    # §2.4's phase accounting, from the same ledger the cost block already reads. Optional on purpose:
    # this is a report, and a lane that cannot run must cost the run nothing (instrumentation, never a
    # gate). A stand-in factory with no workspace simply has no cycle to report — and no cycle to lie about.
    try:
        from .core import cycle as _cycle
        cyc = cycle if cycle is not None else (
            _cycle.report(gf.workspace) if getattr(gf, "workspace", None) else None)
        if cyc is not None:
            out += list(cyc.lines() if hasattr(cyc, "lines") else list(cyc))
    except Exception:                                          # noqa: BLE001 - display, not a decision
        pass
    if said:
        lead = t.yellow if att is not None and att.narrowing() else t.muted
        out.append(f"    {lead}attention   {t.reset}{t.muted}  {said}{t.reset}")
    moves = s.get("moves") or {}
    if moves:
        # Only when there is something to say: an operator who never gets stuck should not be shown
        # wallpaper about escalation, and a run that needed six changes of tack should not be able to
        # hide it. (Same rule the heartbeat follows: free RAM is news or it is decoration.)
        out.append(f"    {t.yellow}escalated{t.reset}{t.muted}  "
                   + " · ".join(f"{m}×{n}" for m, n in sorted(moves.items()))
                   + f" — the loop never stopped itself{t.reset}")
    return out


def team_row(workspace: Path | str, *, theme: Any = None) -> str:
    """One line about the team for a status-style print. Seeds nothing; `never ran` is the fact."""
    t = theme or make_theme()
    from .core.lessons import LESSONS_FILE, LessonStore
    from .core.metrics import METRICS_FILE, RunMetrics

    try:
        m = RunMetrics(Path(workspace) / ".gamebuilder" / METRICS_FILE).summary()
        l = LessonStore(Path(workspace) / ".gamebuilder" / LESSONS_FILE).stats()
    except Exception:                                       # noqa: BLE001 - a diagnostic may not raise
        return "no run recorded yet"
    if not m.get("features") and not m.get("sessions"):
        return "no run recorded yet — `gamebuilder autodiscovery \"<idea>\"`"
    feats = (f"{m['done']}/{m['features']} features shipped" if m.get("features")
             else "no feature finished — the last run stopped mid-feature")
    plural = "" if m["sessions"] == 1 else "s"
    return (f"{m['sessions']} role session{plural} · {m['turns']} turns · {m['tool_calls']} calls "
            f"({m['reads']} reads) · {feats} · {l.get('lessons', 0)} lesson(s) remembered")
