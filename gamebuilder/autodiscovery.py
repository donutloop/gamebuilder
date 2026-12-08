"""`gamebuilder autodiscovery "<idea>"` — the one door: build the game, and steer it while it runs.

One command, one mode. It resolves the session in this directory, works out whether the operator
means *start* or *continue*, runs the team, and keeps the terminal open as the steering input
(:class:`gamebuilder.input_lane.SteerPrompt`). There is no `steer` subcommand to lose, and no second
process that has to guess what this one is doing.

The decisions it makes before a single token is spent, and why each is a refusal rather than a guess:

* **A live run owns the directory.** `state() == running` (record says running *and* the pid is in
  `/proc`) means a second loop may not start — `GameFactory.max_concurrent_sessions == 1` is a product
  invariant, and two `autodiscovery` processes in one project would launder it away. The refusal names
  the pid and says where to type.
* **A dead run is continued, not restarted.** `--new` is the only way to start fresh, and it archives
  rather than deletes. Continuing keeps the brief the plan was made from; re-typing a different
  description against an existing session is refused rather than silently dropped, because the worst
  possible behaviour is to keep building the old game while appearing to hear the new sentence.
* **An unusable endpoint is exit 3, not a fiction.** The planners, reviewers and role sessions all
  need the local model; starting a build that cannot think would burn the GPU seat on nothing
  (AGENTS.md rule 1: a failure with no text is not a failure, and `--dry-run` is the exception).
* **Steering is data.** The input lane posts into the same receipted inbox the loop drains at its
  seams. No typed sentence — whatever it says — reaches `Agent.allow_only`
  (`tests/test_steer.py` holds that literally, and it does not care where the note came from).

Everything expensive stays behind the lane that owns it: the guard, the jail, memory admission and
the single GPU seat live inside the registry calls `GameFactory` makes, not in this module.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

from .config import load_config
from .core.runs import RunStore
from .util import diag
from .util.term import make_theme

__all__ = ["run", "plan_session", "SessionDecision"]

#: The module logger, and only the logger. `run()` used to keep a local named `log` holding the
#: *run log* (`runlog.RunLog`, a writer with `.event/.close/.status` and no `.debug`), and the
#: logger idiom was pasted into both scopes: `_design_phase` called `log.debug` with no `log` in
#: scope at all (NameError, raised *inside* the handler that was meant to swallow a billing
#: failure — so a design that spent a completion took the command line down with a traceback), and
#: the diversity-note handler below called `.debug` on the RunLog. Both are why the local is now
#: `runlog` and this name is reserved for `logging`.
log = logging.getLogger("gamebuilder.autodiscovery")

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_ENDPOINT = 0, 1, 2, 3


class SessionDecision:
    """What the directory says the command should do. Rendered by `plan_session`, never hand-made."""

    def __init__(self, action: str, description: str, *, reason: str = "", hint: str = "",
                 code: int = EXIT_OK, record: Any = None) -> None:
        self.action = action                    # start | continue | refuse | archive-and-start
        self.description = description
        self.reason = reason
        self.hint = hint
        self.code = code
        self.record = record

    @property
    def ok(self) -> bool:
        return self.action in ("start", "continue", "archive-and-start")


def plan_session(store: RunStore, description: str, *, new: bool = False,
                 resume_flag: bool = False) -> SessionDecision:
    """Decide what this invocation means. Pure: no config, no endpoint, no writes.

    `resume_flag` is the operator explicitly asking to continue; `new` is the explicit fresh start.
    Silence is resolved by the state of the directory, never by inventing a brief — a run whose
    description nobody wrote is a fiction with a sha on it (AGENTS.md rule 8).
    """
    state = store.state()
    rec = store.load()
    typed = str(description or "").strip()

    if state == "running":
        pid = int(getattr(rec, "pid", 0) or 0)
        return SessionDecision(
            "refuse", typed, reason=f"a run is already building here (process {pid})",
            hint="type into that terminal to steer it — that process owns this project; "
                 "if it is a zombie, remove the claim with `--new` (it archives the record first)",
            code=EXIT_FAIL, record=rec)

    if new:
        if not typed:
            # `--new` with no idea: the previous brief is not the new brief. Asking is cheaper than
            # rebuilding the same game and calling it a fresh start.
            prior = str(getattr(rec, "description", "") or "").strip()
            if prior:
                return SessionDecision(
                    "refuse", "", reason="--new needs a description: what should the game be?",
                    hint=f'the session that was here last said "{prior[:70]}" — to continue *that*, '
                         f"drop --new; to start over, name the new idea",
                    code=EXIT_USAGE, record=rec)
            return SessionDecision("refuse", "", reason="what should the game be?",
                                   hint='give it a sentence: gamebuilder autodiscovery "a ..." ',
                                   code=EXIT_USAGE)
        return SessionDecision("archive-and-start", typed, record=rec)

    if resume_flag:
        if rec is None:
            return SessionDecision("refuse", "", reason="there is no session to continue here",
                                   hint="name the idea to start one: "
                                        'gamebuilder autodiscovery "a newsroom sim…"',
                                   code=EXIT_USAGE)
        return SessionDecision("continue", str(rec.description or ""), record=rec)

    if typed and rec is not None and str(rec.description or "").strip() not in ("", typed) \
            and state != "absent":
        # The dangerous case, and the reason this is a refusal: the sentence was typed by a human and
        # silently discarding it would keep building a different game than the one they asked for.
        return SessionDecision(
            "refuse", typed,
            reason=f"this directory is already building something else ({rec.id})",
            hint=f'continue it with --resume, or start the new one deliberately with --new '
                 f'(the old record is archived, never deleted): '
                 f'gamebuilder autodiscovery "{typed[:60]}" --new',
            code=EXIT_USAGE, record=rec)

    if rec is not None and state in ("stale", "finished", "failed", "stopped"):
        return SessionDecision("continue", typed or str(rec.description or ""), record=rec)

    if typed:
        return SessionDecision("start", typed, record=rec)

    # Nothing on disk and nothing typed: the plan's own seed is the only honest thing left to offer.
    seed = _continuation_seed_from(ledger=None, record=rec)
    if seed:
        return SessionDecision("continue", seed, record=rec)
    return SessionDecision("refuse", "", reason="nothing is planned here yet",
                           hint='say what to build: gamebuilder autodiscovery "a newsroom sim '
                                'where the story must ship before the deadline"',
                           code=EXIT_USAGE)


def _continuation_seed_from(ledger: Any = None, record: Any = None) -> str:
    """The brief an already-planned project can continue from, or "" when there is none."""
    for source in (ledger, record):
        seed = str(getattr(source, "seed", "") or getattr(source, "description", "") or "").strip()
        if seed:
            return seed
    return ""


def make_stop_handling(*, get_gf: Any, feed: Any, cfg: Any, ws: Path):
    """The Ctrl-C / `/stop` handling, as a testable unit.

    Extracted from `run()` because the bug it carries was invisible from inside: the design and
    architecture phases run **before** the factory attaches its autopilot, so a stop request that
    arrived then had nowhere to go — `gf.autopilot` was None, `request_stop` did nothing, and the
    screen still said "finishing this feature, then stopping". The 2026-12-06 run's operator
    pressed Ctrl-C five times during the design phase and watched the run continue for fourteen
    more minutes (rule 16: the run may not lie about what it is doing).

    The fix has three parts, and each is asserted in `tests/test_stop_lane.py`:

    * **before the autopilot exists**, the request writes the loop's own durable stop door
      (`cfg.autopilot.stop_file`, checked at every seam via `should_stop_soon`) — the promise
      becomes true instead of decorative;
    * **a second press is the hard stop the first one offered**, in both worlds — before the
      autopilot there is no abort event to check, so the record itself is the evidence;
    * **only a file this process wrote is removed at close**, so a stop never outlives the run
      that heard it (the next session would inherit a stop nobody asked for) and an operator's
      own AUTOSTOP is never eaten.

    Returns `(state, request_stop, on_sigint, clear_stop_file)`; `state["why"]` is the stop on
    record ("" = none) and the phase seams in `run()` read it to skip work a person already ended.
    """
    state: dict[str, Any] = {"why": "", "file": False}

    def stop_file_path() -> Path | None:
        raw = str(getattr(getattr(cfg, "autopilot", None), "stop_file", "") or "")
        if not raw:
            return None
        p = Path(os.path.expanduser(raw))
        return p if p.is_absolute() else ws / p

    def request_stop(why: str = "Ctrl-C") -> None:
        """One path for Ctrl-C, `/stop` and the AUTOSTOP file: ask the loop to finish and stop."""
        gf = get_gf()
        if gf is not None and getattr(gf, "autopilot", None) is not None:
            gf.autopilot.stop(why)
            state["why"] = state["why"] or why
            return
        # Before the autopilot exists there is no event to set — but the stop file is the loop's
        # own durable door, checked at every seam it has. Only a file this process wrote is
        # removed at close, so an operator's own AUTOSTOP is never eaten.
        state["why"] = state["why"] or why
        p = stop_file_path()
        if p is not None:
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(f"{why}\n", encoding="utf-8")
                state["file"] = True
            except OSError:
                log.debug("the stop file could not be written; the phase check still holds",
                          exc_info=True)

    def clear_stop_file() -> None:
        """The door this process opened is closed by this process."""
        if not state["file"]:
            return
        state["file"] = False
        p = stop_file_path()
        if p is not None:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                log.debug("the stop file could not be removed", exc_info=True)

    def on_sigint(signum, frame):                                   # noqa: ANN001
        gf = get_gf()
        attached = gf is not None and getattr(gf, "autopilot", None) is not None
        if attached and gf.autopilot.abort.is_set():
            feed.stopped("hard stop requested — not waiting for the role session")
            raise SystemExit(130)
        if state["why"] and not attached:
            # A second press with a stop already on record is the hard stop the first one
            # offered — and before the autopilot exists there is no abort event to check, so
            # the record itself is the evidence. "Ctrl-C again to quit now" has to mean it.
            feed.stopped("hard stop requested — not waiting for the role session")
            raise SystemExit(130)
        request_stop("interrupted")
        if attached:
            feed.stopped("finishing this feature, then stopping (Ctrl-C again to quit now)")
        else:
            feed.stopped("stop recorded — the loop hears it at its next seam "
                         "(Ctrl-C again to quit now)")

    return state, request_stop, on_sigint, clear_stop_file


# --------------------------------------------------------------------------- #
# the command
# --------------------------------------------------------------------------- #
def run(args) -> int:                                            # noqa: ANN001 - argparse.Namespace
    """`gamebuilder autodiscovery`. Returns the process exit code; never raises into a traceback."""
    import signal

    from .report import (autopilot_setup, cost_lines, feed_hint, make_feed, summary_lines)
    from .core.factory import GameFactory, ROLES
    from .core.steer import SteerInbox
    from .input_lane import SteerPrompt, usage_lines
    from .runlog import RunLog

    t = getattr(args, "_theme", None) or make_theme(sys.stdout.isatty())
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    store = RunStore(ws)
    typed = " ".join(getattr(args, "description", []) or []).strip()

    # ---- the announcer: nothing below this line is silent --------------------------------------
    # The run log and the feed need nothing from config — a workspace, argv and a theme — so they are
    # built **before** the first slow step. Building them after the setup was the bug the operator
    # reported: `autodiscovery` printed nothing for a visible stretch while the config merged, the
    # endpoint answered `/v1/models`, and godot was booted for `--headless --version` (a 30 s engine
    # pass). "Is it wedged or is it booting?" was unanswerable from the terminal, which is the same
    # failure AGENTS.md names for a minutes-long tool. One voice, three listeners (rule 16): these are
    # ordinary feed lines, so the terminal, the live journal and the run log all get them, in order.
    prior_description = ""
    try:
        prior_description = str(getattr(store.load(), "description", "") or "")
    except Exception:                                       # noqa: BLE001 - a slug, not a decision
        log.debug("the stored run record could not be read for the log's session slug", exc_info=True)
    runlog = RunLog(ws, session=_slug(typed) or _slug(prior_description)
                    or time.strftime("%Y%m%d-%H%M%S"),
                    min_level=str(getattr(args, "log_level", "") or "info"))
    feed = make_feed(args, theme=t, workspace=ws, runlog=runlog)

    def boot(text: str) -> None:
        """One stamped line about a boot step, on every plane, before the step is attempted."""
        feed.line(f"boot   {text}")

    boot(f"opening {ws.name}" + (f" · brief: {typed[:72]}" if typed else " · resuming this project's brief")
         + " …")
    boot("session: reading .gamebuilder/run.json and /proc to decide new-vs-continue …")

    decision = plan_session(store, typed, new=bool(getattr(args, "new", False)),
                            resume_flag=bool(getattr(args, "resume", False)))
    if not decision.ok:
        print(f"{t.red}cannot start here:{t.reset} {decision.reason}", file=sys.stderr)
        if decision.hint:
            print(f"  {t.muted}{decision.hint}{t.reset}", file=sys.stderr)
        return decision.code
    boot(f"session: {decision.action} — building {decision.description[:72]!r}")

    parts = autopilot_setup(args, t, workspace=ws, seed=decision.description, say=boot)
    cfg, ledger = parts["cfg"], parts["ledger"]

    if not parts["endpoint_ok"] and not getattr(args, "dry_run", False):
        print(f"{t.red}endpoint not usable:{t.reset} {parts['endpoint_msg']}", file=sys.stderr)
        print(f"  {t.muted}the local model is at {cfg.llm.base_url} — nothing was built{t.reset}",
              file=sys.stderr)
        return EXIT_ENDPOINT

    # ---- the session: continue in place, or archive the old record and open a new one -----------
    resumed = decision.action == "continue"
    archived = ""
    if decision.action == "archive-and-start":
        archived = store.archive()
    if decision.action == "start" or decision.action == "archive-and-start":
        rec = store.begin(decision.description, model=cfg.llm.model, log_path=str(runlog.paths.human))
    else:
        rec = store.resume() or store.begin(decision.description, model=cfg.llm.model,
                                            log_path=str(runlog.paths.human))
    session_id = getattr(rec, "id", "") or "run"

    # Every swallowed reason in the package (`log.debug("run log dropped an event")`, the bare
    # excepts in the ledgers) is a sentence with no reader. It goes into the run log now, so the
    # question "why did the ledger stay empty at 04:00" has an answer the next morning.
    diag.install_log_bridge(runlog)

    inbox = SteerInbox(ws, file=getattr(cfg.autopilot, "steer_file", ""),
                       max_note_chars=int(getattr(cfg.autopilot, "steer_note_chars", 2000)))
    gf = None                                                          # bound before the handler can fire

    # The operator's live view (`gamebuilder/console.py`), handed to the lane as a *reader*. The
    # getters are lazy because the factory and its team are built after the prompt opens, and the
    # console is allowed to read nothing it cannot print: no registry, no gate, no scope.
    from .console import Console as _Console

    def _ap():
        return getattr(gf, "autopilot", None) if gf is not None else None

    def _metrics():
        return getattr(gf, "metrics", None) if gf is not None else None

    console = _Console(workspace=ws, runlog=runlog, autopilot=_ap, metrics=_metrics)
    lane = SteerPrompt(ws, inbox, feed=feed, theme=t, author="operator",
                       status=console.render)

    # The Ctrl-C / `/stop` handling, extracted to module level so the pre-autopilot seam is
    # testable: the 2026-12-06 run's operator pressed Ctrl-C five times during the design phase
    # and every press was answered with "finishing this feature, then stopping" while the request
    # went nowhere — `gf.autopilot` does not exist until the factory's run starts, and a promise
    # the screen cannot keep is a lie about what the run is doing (rule 16).
    stop_state, request_stop, on_sigint, _clear_stop_file = make_stop_handling(
        get_gf=lambda: gf, feed=feed, cfg=cfg, ws=ws)

    lane.on_stop = lambda why: request_stop(why)

    if hasattr(signal, "SIGINT"):
        try:
            signal.signal(signal.SIGINT, on_sigint)
        except (ValueError, OSError):                                # pragma: no cover
            pass

    def banner() -> None:
        if getattr(feed, "machine", False):
            return
        state = "continued" if resumed else "new session"
        print(f"{t.bold}autodiscovery{t.reset} {t.muted}{ws.name} · {state} · {cfg.llm.model}"
              f"{t.reset}")
        print(f"  {t.muted}building:{t.reset} {decision.description[:96]}")
        if archived:
            print(f"  {t.muted}previous session archived:{t.reset} {archived}")
        if runlog.enabled:
            print(f"  {t.muted}log:{t.reset} {runlog.paths.human}")
        for line in feed_hint(feed, t, quiet=bool(getattr(args, "quiet", False))):
            print(line)
        if lane.active:
            for line in usage_lines():
                print(line)
        elif lane.reason:
            print(f"  {t.muted}{lane.reason}{t.reset}")

    # The architecture lane's one way to buy a draft after the session starts: a driver with no client
    # (offline, `--dry-run`, a unit-test stub) gets `None`, and the lane then reads, reviews and speaks
    # without spending a completion. It is a *draft*, not a verdict: whatever it returns is re-reviewed
    # by the four gates before anything believes it.
    arch_client = (None if (getattr(args, "dry_run", False) or not parts.get("endpoint_ok"))
                   else parts.get("client"))
    design_holder: dict[str, Any] = {"plan": None}

    def _architect(defects: list[str]) -> Any:                                  # noqa: ANN001
        from .core import architecture as arch_lane
        allowed = [str(x) for x in (getattr(getattr(cfg, "library", None), "licenses", []) or [])]
        # The scan is not optional scenery: `refine` re-reviews the stored document before spending a
        # completion, and a gate that reviews with `scan=None` cannot see the project at all — the
        # feasibility gate's `autoload-not-registered` check is skipped, so a document that is *not*
        # ready comes back all-pass and gets **saved** over the real verdict. On the live run
        # (snake_03122026, 2026-12-07) the bar said "the module contract has not passed its four
        # reviews — autoload-not-registered" and the very next line said "re-checked: 4/4 pass" —
        # two answers to one question, and the lying one was the one that wrote to disk. The session
        # phase (`_architecture_phase`) always passed the scan; this driver must too, or the two
        # re-reviews of one document disagree about the project it was read against.
        try:
            scan = gf.board.scan()
        except Exception:                                       # noqa: BLE001 - absence is reported
            log.debug("the offline scan could not be read for the architecture re-draft",
                      exc_info=True)
            scan = None
        return arch_lane.refine(ws, decision.description, plan=design_holder["plan"],
                                client=arch_client, rounds=1, allowed_licences=allowed, scan=scan,
                                # Not None: an unresolved record that goes nowhere is a fact nobody can
                                # read back. The ledger is the single place refusals are counted, and on
                                # the live run this argument was never passed at all, so the phase died
                                # with no line and nothing on the machine plane to show for it.
                                livelock=getattr(gf, "livelock", None))

    gf = GameFactory(cfg, ledger, planner=parts["planner"], workspace=ws,
                     reporter=lambda m: feed.line(m),
                     review_rounds=int(getattr(args, "review_rounds", 1) or 1),
                     bar=getattr(args, "bar", "") or None, progress=feed, steer=inbox,
                     rollback_on_fail=bool(getattr(args, "rollback_on_fail", False)),
                     architect=None if arch_client is None else _architect)

    # The operator's own words, printed once — and printed *before* the design completion, not after
    # it. The banner used to arrive minutes into the run because the design phase sat in front of it,
    # so the first thing a person saw was whatever the model eventually answered with.
    if not getattr(args, "dry_run", False):
        banner()                                                   # the operator's own words
        feed.attach()

    # The design happens once per session, before any role is convened (rule: five amnesiac roles each
    # inventing their own look is what this lane replaces). A dry run may not spend a completion to
    # describe itself, so it reads/derives the plan without the model. The factory owns the cost ledger,
    # so the design line is billed into *it* — one ledger, one answer to "what did this run cost".
    boot("design: asking the model for the plan — one completion, and the role prompts are cold, so "
         "this is the slow one …")
    plan = _design_phase(cfg, ws, parts, decision, args, metrics=getattr(gf, "metrics", None))
    design_holder["plan"] = plan
    # The session record names the design it is building to. `plan_fingerprint` has been a field of
    # `run.json` since the design lane landed and nothing ever wrote it — a record that carries the
    # field and leaves it blank answers "which design is this run building?" with an absence that
    # reads like "none" (rule 15). The plan's fingerprint excludes the clock, so a resumed run
    # re-stamps the same value, and a fallback design stamps its own honest id.
    store.heartbeat(plan_fingerprint=str(getattr(plan, "fingerprint", lambda: "")() or ""))
    # The architecture is designed *after* the plan and *before* any role is convened: the module
    # contract has to exist before the engineer is told to build to it, and it is the plan's own
    # claims (scenes, systems, actions, milestones) that the coverage gate is checked against.
    if stop_state["why"]:
        # The stop was heard at the seam between design and architecture: a run a person ended
        # does not spend an architecture completion on the work it was asked to end (the 2026-12-06
        # run's architecture phase took 177 s and 14k tokens — after five Ctrl-C presses had
        # already been promised, falsely, that the run was finishing). The close below says whose
        # stop it was and that nothing was built.
        arch = None
        boot(f"architecture: skipped — {stop_state['why']} was heard at the seam")
    else:
        boot("architecture: designing the module contract, then reviewing it four ways …")
        arch = _architecture_phase(cfg, ws, parts, decision, args, plan,
                                   metrics=getattr(gf, "metrics", None),
                                   board=getattr(gf, "board", None), gf=gf)
        if arch is None:
            boot("architecture: the phase failed, so the team builds without a contract")
        else:
            _why = "" if arch.ready else _arch_reason(arch, ws)
            boot(f"architecture: {'ready' if arch.ready else 'NOT ready'} after {arch.rounds} "
                 f"draft(s){_why}")

    if getattr(args, "dry_run", False):
        _clear_stop_file()
        return _dry_run(gf, ledger, decision, t, plan=plan)

    if lane.start():
        feed.attach_input(lane)
    # The live journal (the timeline `report.read_journal` and the cost block read) is built by the
    # feed itself from `workspace` — see `report.make_feed`, whose `journal=` sentinel was the bug
    # that made this invisible. One builder, one voice.
    # The design is on the transcript, not just on disk: an operator watching a five-minute feature
    # should be able to scroll up and see what the team is aiming at, and the log keeps it for after.
    if plan is not None:
        for _line in plan.headline():
            feed.line(f"design  {_line}")
        for _p in plan.problems[:3]:
            feed.line(f"design  refused: {_p[:140]}")
    if arch is not None:                                # the same transcript rule, one lane over
        # One voice per fact (rule 20): `headline()` is the single renderer of this lane's verdict,
        # refusals and receipts. This loop used to re-print `arch.problems` as `refused:` after the
        # headline had already printed the same strings as `dropped:` — six lines for four facts,
        # two of them lying about what they were.
        for _line in arch.headline():
            feed.line(f"arch    {_line}")
    # Seed the research paper before the first feature: the write-up is assembled from artefacts on
    # disk (no engine, no seat, no completion), so it can exist from the first minute and then
    # regenerate at every boundary. A failure here is a debug line, never a stopped run.
    try:
        _paper_line = gf.write_paper()
        if _paper_line:
            feed.line(f"paper   {_paper_line}")
    except Exception:                                    # noqa: BLE001 - a document never costs a run
        log.debug("the research paper could not be seeded", exc_info=True)
    journal = getattr(feed, "journal", None)
    _live_run_opened(feed, decision.description, ws, features=int(getattr(args, "features", 0) or 0))
    store.heartbeat(features=int(getattr(args, "features", 0) or 0))

    rep = None
    code = EXIT_FAIL
    try:
        if stop_state["why"]:
            # The stop was heard at the seam between phases: a run a person ended during design
            # or architecture does not spend a feature — or an architecture completion — on the
            # work it was asked to end. The record says whose stop it was and that nothing ran
            # (rule 41: a person's stop is not a defect, and the ledger bills what actually ran).
            from .core.autopilot import AutopilotReport
            rep = AutopilotReport(seed=decision.description)
            rep.stop_reason = f"stopped before the first feature: {stop_state['why']}"
            code = 130
            feed.line(f"■ stopped before the first feature — {stop_state['why']} was heard at "
                      f"the seam; nothing was built")
        else:
            rep = gf.run(decision.description, max_features=getattr(args, "features", 0),
                         max_minutes=float(getattr(args, "minutes", 0) or 0.0),
                         push=True if getattr(args, "push", False) else None)
            code = rep.exit_code()
    except (KeyboardInterrupt, SystemExit) as exc:                   # pragma: no cover - racing Ctrl-C
        # The hard stop — a second Ctrl-C — unwinds the cycle from under its own report, and it does
        # so as **two different exceptions**: `KeyboardInterrupt` if the terminal got through to the
        # interpreter, `SystemExit(130)` from `on_sigint`, which is what actually happens in raw mode
        # with the steering lane owning the keyboard. Only the first was ever caught, so the second
        # sailed past this `try`, the `finally` ran with `rep = None`, and `run.json` closed a run that
        # had attempted a feature as `done 0 failed 0 attempted 0` with `stop_reason: "the run ended"`
        # — a person's stop reported as a run that finished having done nothing (rule 18: every stop is
        # a person's, and the record has to say whose; rule 40: the ledger bills what actually ran).
        live = getattr(getattr(gf, "autopilot", None), "report", None)
        if live is None:
            from .core.autopilot import AutopilotReport
            rep = AutopilotReport(seed=decision.description)
        else:
            rep = live
        code = exc.code if isinstance(getattr(exc, "code", None), int) else 130
        if code == 0:
            code = 130                                               # a stop is never a success exit
        if getattr(rep, "stop_reason", "") == "":
            rep.stop_reason = ("hard stop by the operator (Ctrl-C)"
                               if isinstance(exc, SystemExit) else "interrupted")
        # The features that were mid-flight when the stop landed are in `rep.outcomes` — published by
        # `Autopilot.publish_outcome` before anything could go wrong — so `attempted` below is the
        # count of what the run swung at, not a zero it never earned.
    finally:
        # Closed with a reason, not torn down in silence. The last thing this lane painted is the
        # `steer› ` prompt; leaving it on screen while the process walks out leaves a prompt nobody is
        # reading, which is the terminal shape of a status line that says `clean` about a check that
        # never ran. The sentence also names the way back in, because the run below the line may well
        # have stopped with the whole backlog still open.
        try:
            _open_left = 0
            try:
                _roadmap = getattr(gf, "roadmap", None)
                if _roadmap is not None and hasattr(_roadmap, "stats"):
                    _open_left = int((getattr(_roadmap, "stats")() or {}).get("open") or 0)
            except Exception:                                    # noqa: BLE001 - a sentence, not a gate
                _open_left = 0
            lane.close("input closed — the run ended"
                       + (f"; {_open_left} feature(s) still open, and the loop stops only for a person"
                          if _open_left else ""))
        except Exception:                                        # noqa: BLE001 - a screen never exits for
            lane.stop()
        feed.detach()
        feed.stop_role()
        reason = str(getattr(rep, "stop_reason", "") or "the run ended")
        attempted = len(getattr(rep, "outcomes", None) or [])
        _clear_stop_file()
        store.close(_run_status(rep, code), reason=reason,
                    done=int(getattr(rep, "done", 0) or 0),
                    failed=int(getattr(rep, "failed", 0) or 0), attempted=attempted)
        runlog.close(reason=reason, done=int(getattr(rep, "done", 0) or 0),
                     failed=int(getattr(rep, "failed", 0) or 0), attempted=attempted)
        _live_run_closed(feed, rep, journal=journal)

    if getattr(feed, "machine", False):
        feed._emit_json({"ev": "report", "session": session_id,
                         "seed": getattr(rep, "seed", decision.description),
                         "stop_reason": getattr(rep, "stop_reason", ""),
                         "done": int(getattr(rep, "done", 0) or 0),
                         "failed": int(getattr(rep, "failed", 0) or 0),
                         "log": str(runlog.paths.human) if runlog.enabled else ""})
    else:
        print()
        for line in summary_lines(rep, ledger, theme=t, resumed=resumed, session=session_id,
                                 session_wall=_session_wall(runlog), log_status=_log_status(runlog)):
            print(line)
        # §3.5's diversity instrument, recorded once per run by the lane that closes it — not by the
        # display function, which stays a reader. The screen and the ledger then answer "what did the
        # loop actually look at?" from the same bytes. It gates nothing and staffs nothing: if reading it
        # fails, the run loses a line and says why in the log.
        att = None
        try:
            # `workspace` is a real GameFactory attribute; a stand-in may not carry one, and a missing
            # display input is a missing row, not a stack trace in the middle of somebody's run.
            ws = getattr(gf, "workspace", None)
            if ws:
                from .core import diversity
                att = diversity.observe(ws)
        except Exception:                                        # noqa: BLE001 - instrumentation only
            log.debug("the diversity record could not be written", exc_info=True)
        for line in cost_lines(gf, theme=t, attention=att):
            print(line)
        if runlog.enabled:
            st = runlog.status()
            print(f"  {t.muted}log{t.reset} {st['path']} ({st.get('bytes', 0)} bytes)"
                  + (f" {t.yellow}· {st['dropped']} event(s) could not be logged: "
                     f"{st.get('drop_reason', '')}{t.reset}" if st.get("dropped") else ""))
    return code


# --------------------------------------------------------------------------- #
# small pieces the command needs, kept here so they are testable without a terminal
# --------------------------------------------------------------------------- #
def _slug(text: str) -> str:
    import re
    return re.sub(r"[^A-Za-z0-9]+", "-", str(text or "")).strip("-").lower()[:40]


def _run_status(rep: Any, code: int) -> str:
    reason = str(getattr(rep, "stop_reason", "") or "").lower()
    if code == 130 or "interrupt" in reason or "stop" in reason:
        return "stopped"
    if int(getattr(rep, "failed", 0) or 0) and not int(getattr(rep, "done", 0) or 0):
        return "failed"
    return "finished"


def _design_phase(cfg, ws: Path, parts: dict, decision: SessionDecision, args,
                  *, metrics: Any = None) -> Any:      # noqa: ANN001 - the factory's RunMetrics
    """Design the game, or reuse the design this session is already building to.

    Returns the plan (never None — the fallback is itself an enforceable design, with `problems`
    saying what was refused and why the model's answer was not used). Bills the completion it spent
    into **the team's own ledger** (`GameFactory.metrics`, which also honours `record_costs`): a
    second `RunMetrics` built from a second path is a second answer to "what did this run cost", and
    the cost block would then print `0c` for a phase that spent a completion — the confident zero
    this project refuses twice already.

    This billing path runs *only* when the design came from the model (`cost.calls == 1`), which is
    precisely why nobody ever saw it: every field run until the design lane stopped refusing good
    answers fell back to the default plan, where `calls` is 0. It crashed with a `TypeError` on
    `RunMetrics(cfg)` — `RunMetrics` takes a path — and the handler meant to make instrumentation
    harmless raised `NameError: log` on the way out, taking the command line down with it.
    """
    from .core.production import design

    dry = bool(getattr(args, "dry_run", False))
    client = None if (dry or not parts.get("endpoint_ok")) else parts.get("client")
    allowed = [str(x) for x in (getattr(getattr(cfg, "library", None), "licenses", []) or [])]
    plan = design(ws, decision.description, client=client, allowed_licences=allowed,
                  force=bool(getattr(args, "new", False)))
    cost = plan.cost or {}
    if cost.get("calls"):
        try:
            if metrics is None:
                from .core.metrics import METRICS_FILE, RunMetrics
                metrics = RunMetrics(Path(ws) / ".gamebuilder" / METRICS_FILE)
            # The same rule `metrics.billed` owns for the two lanes that bill themselves: a server
            # that sent no usage block did not make this session free, it left the figure unmeasured.
            tokens = int(cost.get("tokens_in") or 0) + int(cost.get("tokens_out") or 0)
            # `turns` is the number of completions the design actually cost: a refused answer is
            # asked for again (rule 37's distinction), and a cost block that printed `1` for a design
            # that took two completions is the confident zero's cousin — the under-count.
            metrics.role(role="design", ok=True, turns=int(cost.get("calls") or 1), tool_calls=0,
                         wall_s=float(cost.get("wall_s") or 0.0),
                         tokens=tokens if tokens else None,
                         reads=0, note=f"designed {plan.title!r} ({plan.source})")
        except Exception as exc:                                 # noqa: BLE001 - ledger never bites
            # Instrumentation may not cost a run — but a reason nobody can read is what kept this
            # path broken for its whole life, so the reason is *warned* (one voice, the logger's) and
            # bridged into the run log, not swallowed. `log.debug` alone was invisible by default.
            log.warning("the design completion was not billed to the cost ledger: %s", exc,
                        exc_info=True)
    return plan


def _arch_reason(arch: Any, workspace: Any = None) -> str:           # noqa: ANN001 - ArchOutcome
    """The first thing the four gates blamed, in the boot line itself.

    `NOT ready after 1 draft(s)` is a verdict with no address: on the live run the whole architecture
    phase died on `scenes[1].path: 'res://Main' is not a res://….tscn path`, and that sentence existed
    only in a variable nobody printed. Rule 20: a diagnostic may be shortened, never silenced.
    """
    # What to blame, in the order of what the sentence actually *is*. `ArchOutcome` keeps refusals,
    # receipts and admissions apart for exactly this reason (rule 35/41: one fact, one label), and
    # reading `problems` first printed a **receipt** — `the design's 'GridManager' had no owner:
    # carried onto …` — as the reason the document was NOT ready. A carry is not a refusal, and on the
    # live run the two lines the operator got about one verdict named two different things.
    defects = [str(r) for r in (getattr(arch, "refusals", None) or []) if str(r).strip()]
    if not defects:
        report = getattr(arch, "report", None)
        try:
            defects = [f"{v.gate}: {v.detail}" for v in (report.verdicts if report else [])
                       if getattr(v, "state", "pass") != "pass" or getattr(v, "detail", "")]
        except Exception:                                           # noqa: BLE001 - a display line
            defects = []
    if not defects:
        defects = [str(p) for p in (getattr(arch, "problems", None) or []) if str(p).strip()]
    if not defects:
        return ""
    # The pointer must be a door that exists. When the lane produced no document there is no
    # `.gamebuilder/architecture.json` to go and read — the live run printed `+3 more in
    # .gamebuilder/architecture.json` about a file that had never been written, which sends an
    # operator to a path that is not there (rule 8: a display line states facts; rule 20: a drop
    # names its remedy). The reasons live in the refusal lines the lane printed, so name that.
    where = "the reasons are in the refusal lines above"
    remedy = ""
    try:
        from pathlib import Path as _P
        from .core.architecture import PATH as _APATH
        ws_path = _P(str(workspace)) if workspace is not None else None
        if ws_path is not None and (ws_path / _APATH).is_file():
            where = f"+{len(defects) - 1} more in {_APATH}"
            remedy = f"{len(defects) - 1} more in {_APATH}"
        elif getattr(arch, "unresolved", False):
            where = (f"+{len(defects) - 1} more, and the loop is re-drafting them with the gates' "
                     "own words at every feature boundary")
    except Exception:                                               # noqa: BLE001 - a display line
        pass
    # One accounting, said once, and never a naked slice. This line used to be
    # `f" — {defects[0][:120]}" + f", {where}"`, and on the live run the hard cut landed mid-word:
    # `… depends on GridManager, which is not a declared module — hint: declare i, +5 more in
    # .gamebuilder/architecture.json` — so the reader could not tell where the gate's sentence ended
    # and the counter began, and the orphaned `declare i` read as a mangled instruction (rule 20: a
    # drop names itself, and `diag.clip` keeps the head *and* the tail because a gate's sentence ends
    # in its remedy).
    from .util import diag
    first = diag.clip(defects[0], 120, note=remedy) if remedy else defects[0][:120]
    return f" — {first}" + ("" if remedy else (f", {where}" if len(defects) > 1 else ""))


def _architecture_phase(cfg, ws: Path, parts: dict, decision: SessionDecision, args,
                        plan: Any = None, *, metrics: Any = None,
                        board: Any = None, gf: Any = None) -> Any:   # noqa: ANN001 - ArchOutcome
    """Design the module contract, review it four ways, and re-draft until it is ready.

    Runs once per session, after the plan and before any role is convened: the engineer is told to
    build to this document, so it has to exist before the first `fs_write` rather than describe the
    code afterwards. The four gates (`coverage`, `enforceability`, `feasibility`, `failure-paths`) are
    the review; the re-draft loop is the operator's motto, and "without stopping" is literal — an
    unready document costs another draft and a line to a person, never an exit (rule 18).

    Like the plan, this bills itself into **the team's own ledger** as `role=architecture`: a cost
    block that prints `0c` for a phase that spent completions is the confident zero this project has
    refused three times, and a second `RunMetrics` built on a second path would be a second answer to
    "what did this run cost".
    """
    from .core import architecture as arch_lane

    ap = getattr(cfg, "autopilot", None)
    if not getattr(ap, "architecture_lane", True):
        return None                                     # switched off is off, not silently defaulted
    dry = bool(getattr(args, "dry_run", False))
    client = None if (dry or not parts.get("endpoint_ok")) else parts.get("client")
    # A dry run may not spend what it is describing: it re-reviews what is on disk, or derives the
    # enforceable fallback, and asks the model for nothing (design-phase rule 7, applied here).
    rounds = 0 if client is None else max(0, int(getattr(ap, "arch_review_rounds", 3) or 0))
    scan = None
    try:                                                    # the offline structural read, shared object
        scan = board.scan() if board is not None else None
    except Exception:                                       # noqa: BLE001 - absence is reported downstream
        log.debug("the offline scan could not be read for the architecture review", exc_info=True)
    allowed = [str(x) for x in (getattr(getattr(cfg, "library", None), "licenses", []) or [])]
    try:
        out = arch_lane.refine(ws, decision.description, plan=plan, client=client, scan=scan,
                               rounds=rounds, allowed_licences=allowed,
                               livelock=getattr(gf, "livelock", None),
                               force=bool(getattr(args, "new", False)))
    except Exception as exc:                                # noqa: BLE001 - no contract, but never no run
        # A missing contract is a named absence the bar scores as unmeasured; a crash here would be an
        # exit, and exits belong to people. The reason is warned, not debugged into silence.
        log.warning("the architecture phase failed; the team builds without a contract: %s", exc,
                    exc_info=True)
        return None
    cost = out.cost or {}
    if cost.get("calls"):
        try:
            if metrics is None:
                from .core.metrics import METRICS_FILE, RunMetrics
                metrics = RunMetrics(Path(ws) / ".gamebuilder" / METRICS_FILE)
            tokens = int(cost.get("tokens_in") or 0) + int(cost.get("tokens_out") or 0)
            # The rule `metrics.billed` owns: an endpoint that sent no usage block did not make this
            # phase free, it left the figure unmeasured.
            metrics.role(role="architecture", ok=bool(out.ready), turns=int(cost.get("calls") or 1),
                         tool_calls=0, wall_s=float(cost.get("wall_s") or 0.0),
                         tokens=tokens if tokens else None, reads=0,
                         note=(f"designed the module contract "
                               f"({'ready' if out.ready else 'not ready'} after {out.rounds} "
                               f"draft(s), {len(out.refusals)} refusal(s), "
                               f"{len(out.problems)} receipt(s))"))
        except Exception as exc:                            # noqa: BLE001 - ledger never bites
            log.warning("the architecture completion was not billed to the cost ledger: %s", exc,
                        exc_info=True)
    return out


def _dry_run(gf, ledger, decision: SessionDecision, t, plan: Any = None) -> int:      # noqa: ANN001
    """Say what would run, run nothing. No engine, no completion, no writes beyond the record."""
    from .core.factory import ROLES

    if plan is not None:
        print(f"{t.bold}design{t.reset}  (.gamebuilder/production.json, source {plan.source}"
              + (f", refused {len(plan.problems)}" if plan.problems else "") + ")")
        for line in plan.headline():
            print(f"  {t.muted}{line}{t.reset}")
        print()

    nxt = ledger.next() or ledger.add("Bootstrap a playable project", origin="operator")
    roster = gf.roles_for(nxt)
    print(f"{t.bold}team{t.reset}  " + " → ".join(roster))
    for name, why in gf.role_skips(nxt).items():
        print(f"  {t.muted}{name:<9}not convened — {why}{t.reset}")
    for name in roster:
        role = ROLES[name]
        print(f"  {t.cyan}{name:<9}{t.reset}{t.muted}{role.title}{t.reset}")
        # Printed, not assumed: a role's toolkit is a data structure, and an operator should be able
        # to see that QA holds no editor and the artist holds no `fs_edit` before the run starts.
        print(f"           {t.muted}{len(role.allow)} scoped tools: "
              f"{', '.join(role.allow[:6])}…{t.reset}")
    print()
    print(gf._role_brief(ROLES["engineer"], nxt, decision.description,
                         pack=gf._pack_for(nxt),
                         lessons=gf._lessons_block(ROLES["engineer"], nxt)))
    return EXIT_OK


def _live_run_opened(feed, description: str, ws: Path, *, features: int = 0) -> None:
    journal = getattr(feed, "journal", None)
    if journal is None:
        return
    try:
        journal.run_opened(mode="autodiscovery", seed=description, workspace=ws, features=features)
    except Exception:                                                # noqa: BLE001 - never a fault line
        pass


def _log_status(runlog: Any) -> dict:
    """What the log can say about itself, for the closing block. A read, never a verdict."""
    try:
        status = runlog.status()
        return status if isinstance(status, dict) else {}
    except Exception:                                          # noqa: BLE001 - a display input
        return {}


def _session_wall(runlog: Any) -> float:
    """How long the operator waited, from the log's own clock. Never a zero it did not measure."""
    try:
        return float(runlog.elapsed())
    except Exception:                                          # noqa: BLE001 - a display input
        return 0.0


def _live_run_closed(feed, rep, *, journal=None) -> None:
    journal = journal or getattr(feed, "journal", None)
    if journal is None:
        return
    try:
        reason = str(getattr(rep, "stop_reason", "") or "the run ended")
        journal.run_closed(reason=reason, done=int(getattr(rep, "done", 0) or 0),
                           failed=int(getattr(rep, "failed", 0) or 0), stop_reason=reason)
    except Exception:                                                # noqa: BLE001
        pass
