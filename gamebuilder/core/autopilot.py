"""The autopilot: seed it with one game idea, it runs itself.

This is the outer loop the product is actually shaped around. A human types **one** seed
prompt; from then go, unattended:

    pick exactly one feature → disposable agent session implements it → machine-verifies it
    → commit (+ push, if opted in) → throw the session away → re-derive the backlog → repeat

Why disposable sessions instead of one long conversation: a 400-feature build cannot keep its
context in a window, and a compacted transcript is a rumour. Forgetting on purpose forces the
state into artefacts a machine can check — git history, `docs/STATE.md`, `.gamebuilder/roadmap.json`
— and every session starts with those facts rather than with 60k tokens of its own earlier
opinions. It also makes failures cheap: a bad session dies with its own transcript, not with the
project.

The rules that keep an infinite loop honest:

* **A feature is done only with a commit sha and a captured verify verdict** — the loop cannot
  believe prose. Nothing verified ⇒ the feature goes back to `planned` with an attempt burned.
* **One feature per session.** More than one commit in a session is flagged, not celebrated.
* **Failures halt; they do not spin.** Consecutive unverified features stop the run before it
  burns a GPU rebuilding the same broken scene at 4 a.m.
* **The box comes first.** No feature starts below the memory floor or while PSI pressure says
  the host is thrashing.
* **Egress is not the loop's call.** Push happens only if the operator opted in, only for a
  verified commit, and only through the one audited `git_manager.push` door.
"""

from __future__ import annotations

import logging
import os
import re
import textwrap
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .planner import (CARRIED as _CARRIED, is_carried as _is_carried,
                       refuse_unverifiable as _refuse_unverifiable)
from .roadmap import BLOCKED, Feature, Roadmap
from .metrics import billed
from .stuck import (BREAKOUT, DECOMPOSE, PRODUCE, QUEUE_KEY, REPAIR, REST, ROTATE, REVIVE,
                     STUCK_QUEUE, Move, StuckCabinet, StuckSignal)
from .generate import BacklogGenerator
from .steer import Note, SteerError, SteerInbox, turns_requested

#: A feature a **person** stopped mid-flight. Not a verdict — nothing was measured, so nothing may be
#: claimed either way — and deliberately not a `failed` feature, because the status decides who spends
#: an attempt (`Roadmap.mark_failed` retires at the attempt ceiling) and who gets consulted about it
#: (the escalation ladder). An operator's Ctrl-C is a stop sign, not a defect report.
INTERRUPTED = "interrupted"

#: Outcomes that neither spend a feature's attempts nor send the stuck ladder looking for a move.
#: `skipped` is the loop's own honest "there was nothing here to measure"; `interrupted` is the
#: operator's. Both used to fall into the failure branch, which made a person's stop sign a work item.
NOT_A_FAILURE = ("done", "skipped", INTERRUPTED)

log = logging.getLogger("gamebuilder.autopilot")

#: What the disposable session is told. Kept as a template so tests can assert the contract
#: the agent actually sees, not the one the README claims.
FEATURE_BRIEF = """\
## Autopilot: one feature, this session only

Seed (the whole game, for context — do not build all of it):
{seed}

YOUR ONE FEATURE THIS SESSION: **{title}**
{id_line}{accept_line}
Definition of done, in this order:
1. {verify_hint}
2. `godot_cli_validate` (or the engine's equivalent verify pass) comes back green. Zero tests
   passing or an untouched verify pass is NOT green.
3. `git_milestone` with that verdict as `evidence`. Then stop.

Rules for this session:
- Implement **exactly this feature** and nothing else. No opportunistic refactor, no second
  feature, no "while I'm here" polish: another session owns the next one, and unclaimed edits
  make its start state unknowable.
- Do not mark the ledger yourself; the loop does that from the commit + verdict.
- If this feature cannot be done now (toolchain missing, needs a human decision, blocked by an
  earlier feature), call `roadmap_skip` with a precise reason and stop. An honest skip costs one
  feature; a fake commit costs the project its only source of truth.
- If you discovered work worth doing, add it with `roadmap_add` so a later session picks it up.
- Read `docs/STATE.md`, `docs/GDD.md` and `git log --oneline -15` before writing anything: those
  files are the memory you were not given.
"""


class Progress:
    """The narration contract for the unattended lanes — and its no-op implementation.

    Lives in the core lane so the loop never has to import the UI to say nothing; the CLI injects
    `gamebuilder.feed.FactoryFeed`, which implements exactly these methods. Two rules
    for any implementation: callable from any thread, and never raise. A terminal that cannot be
    written to is a reason to stop narrating, never a reason to lose a feature.
    """

    def line(self, text: str) -> None: pass
    def banner(self, text: str) -> None: pass
    def feature(self, seq: int, feature: "Feature", roles: list[str]) -> None: pass
    def role_start(self, role: str, title: str = "", *, turns: int = 0, limit_s: float = 0.0,
                   stats: dict[str, Any] | None = None) -> None: pass
    def role_end(self, role: str, *, turns: int = 0, tool_calls: int = 0, note: str = "",
                 ok: bool = True, verify: str = "") -> None: pass
    def role_skipped(self, role: str, reason: str) -> None: pass
    def event(self, ev: Any) -> None: pass
    def quality(self, score: Any) -> None: pass
    def result(self, out: "FeatureOutcome") -> None: pass
    def waiting(self, reason: str) -> None: pass
    def steered(self, kind: str, text: str, *, to: str = "", author: str = "",
                via: str = "") -> None: pass
    def released(self, sha: str, pushed: str = "") -> None: pass
    def refused(self, status: str, error: str) -> None: pass
    def stopped(self, reason: str) -> None: pass
    def stop_role(self) -> None: pass

    def sink(self, outer: Callable[[Any], None] | None = None) -> Callable[[Any], None]:
        """An `on_event` handler that feeds this progress sink and chains whatever was installed."""
        def on_event(ev) -> None:
            self.event(ev)
            if outer is not None:
                try:
                    outer(ev)
                except Exception:                                 # noqa: BLE001 - UI never kills the loop
                    log.debug("chained event sink raised", exc_info=True)
        return on_event


@dataclass
class FeatureOutcome:
    seq: int
    feature_id: str
    title: str
    status: str = ""                       # done | unverified | skipped | blocked | error | refused
    sha: str = ""
    verify_tool: str = ""
    turns: int = 0
    tool_calls: int = 0
    tokens: int | None = 0
    #: What the endpoint billed for the whole feature: every role session plus the loop's own
    #: completions (the reviewer's verdict, QA's acceptance answer). `None` means somebody in this
    #: feature reported no usage — which the closing cost block prints as *unknown*. A zero here is
    #: a claim about a measurement, and the loop may not make one it does not have.
    wall_s: float = 0.0
    pushed: str = ""
    error: str = ""
    session: str = ""
    commits: int = 0
    added_features: int = 0
    quality: dict[str, Any] = field(default_factory=dict)     # quality-bar scorecard, if measured
    flags: list[str] = field(default_factory=list)
    # The whole-project checkpoint taken before this feature started (M-SNAPSHOT). An id, never a
    # bare sha the model could invent; `--rollback-on-fail` only ever restores a recorded one.
    checkpoint: str = ""
    # QA's engine exit code as captured — the machine fact that decides whether the tree is
    # demonstrably worse, rather than the model's prose about it being worse.
    verify_exit: int | None = None

    @property
    def ok(self) -> bool:
        return self.status == "done"


@dataclass
class AutopilotReport:
    seed: str = ""
    outcomes: list[FeatureOutcome] = field(default_factory=list)
    stop_reason: str = ""
    wall_s: float = 0.0

    @property
    def done(self) -> int:
        return sum(1 for o in self.outcomes if o.ok)

    @property
    def failed(self) -> int:
        """Features the **box** could not ship.

        Not `not o.ok`: that counted an honest `skipped` decline and a feature somebody stopped with
        Ctrl-C as failures, so the closing block told the operator the loop had lost two features when
        one was a decision and one was their own keypress. A stop is a person's, and the report says so.
        """
        return sum(1 for o in self.outcomes if o.status not in NOT_A_FAILURE)

    @property
    def interrupted(self) -> int:
        return sum(1 for o in self.outcomes if o.status == INTERRUPTED)

    @property
    def skipped(self) -> int:
        return sum(1 for o in self.outcomes if o.status == "skipped")

    def exit_code(self) -> int:
        """0 shipped something, 1 nothing shipped, 3 the host/endpoint refused to cooperate."""
        if self.stop_reason.startswith(("endpoint", "host-memory", "host-pressure", "no-workspace")):
            return 3
        return 0 if self.done else 1


class Autopilot:
    """The supervisor. Everything it depends on is injected, so the loop is testable with no
    endpoint, no engine and no GPU — and what the tests drive is the same code an operator runs."""

    def __init__(self, cfg, roadmap: Roadmap, *,
                 harness_factory: Callable[..., Any] | None = None,
                 planner: Callable[[str, Roadmap], list[dict[str, Any]]] | None = None,
                 host_probe: Callable[[], tuple[float, float]] | None = None,
                 reporter: Callable[[str], None] | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.time,
                 workspace: Path | None = None,
                 progress: Progress | None = None,
                 steer: Any | None = None,
                 metrics: Any = None,
                 pipeline: Callable[["Autopilot", Feature, str], "FeatureOutcome"] | None = None):
        self.cfg = cfg
        self.roadmap = roadmap
        self.factory = harness_factory
        self.planner = planner
        self.host_probe = host_probe or _host_pressure
        self.reporter = reporter or (lambda m: print(m))
        # The cost ledger, when the caller has one (the team lane always does). The loop writes its
        # escalations here: a run that silently changes its own plan is indistinguishable from one
        # that is quietly stuck, so every change of tack is a record, not just a screen line.
        self.metrics = metrics
        # One narration object per run, shared with the team pipeline. The default is the no-op,
        # so tests and library callers stay silent and nothing here ever depends on a terminal.
        self.progress = progress or Progress()
        self.sleep = sleep
        self.clock = clock
        self.workspace = Path(workspace or cfg.paths.workspace)
        self.abort = threading.Event()
        self.stop_reason: str = ""
        self.planner_error: str = ""
        self._recent_errors: list[str] = []
        # The escape ladder (core/stuck.py). A failed feature is answered by a *move* — repair the
        # named blocker, decompose, rotate, run a breakout session, wait — and never by `break`. Only
        # a human stops this loop: abort, the stop file, a budget they asked for, or the wind-down note.
        self.cabinet = StuckCabinet(reporter=self.reporter,
                                    escalate_after=int(getattr(self.cfg.autopilot,
                                                                "escalate_after_failures", 1)),
                                    rest_s=float(getattr(self.cfg.autopilot, "stuck_rest_s", 240.0)),
                                    rest_cap_s=float(getattr(self.cfg.autopilot, "stuck_rest_cap_s", 900.0)),
                                    caps={REPAIR: int(getattr(self.cfg.autopilot, "stuck_repair_caps", 2)),
                                          DECOMPOSE: int(getattr(self.cfg.autopilot, "stuck_decompose_caps", 2)),
                                          BREAKOUT: int(getattr(self.cfg.autopilot, "stuck_breakout_caps", 2))},
                                    decomposer=self._decompose_with_planner)
        self.stuck_hint: str = ""
        # the empty-backlog lane's own memory: what the generator last saw, and how often it may look
        self._generator_cache: Any = None
        # incidents caught by the supervisor in `run`: every entry is a bug that used to be a dead process
        self.incidents: list[dict[str, Any]] = []
        # what the phases taught the loop (core/insights.py): built lazily, so a reader that never
        # runs a feature never creates the file
        self._insight_cache: Any = None
        self._produce_fp: str = ""
        self._produce_t: float = float('-inf')
        self._idle_planner_calls: int = 0
        self.stuck_hint_for: str = ""
        self._current_feature_id: str = ""
        self._exclude_next: tuple[str, ...] = ()
        self.pipeline = pipeline
        self._current: threading.Event | None = None
        self.outcomes: list[FeatureOutcome] = []
        #: The report the *current* cycle is building, published as it goes.
        #: A second Ctrl-C unwinds `_run_cycle` and with it the local `rep` — which left the
        #: operator's `run.json` reading `done 0 failed 0` after two features had actually run and
        #: one of them had failed. The report must outlive the frame that made it.
        self.report: "AutopilotReport | None" = None
        # ---- live input lane. Built lazily-by-default so library callers and tests that never
        # steer pay nothing but an object; injected in CI so a test can post without a filesystem.
        self.steer = steer if steer is not None else SteerInbox(
            self.workspace, file=getattr(cfg.autopilot, "steer_file", ""),
            max_note_chars=int(getattr(cfg.autopilot, "steer_note_chars", 2000)),
            poll_s=float(getattr(cfg.autopilot, "steer_poll_s", 0.5)), clock=clock)
        self.operator_notes: list[str] = []          # guidance for whoever runs next
        self.role_notes: dict[str, list[str]] = {}   # guidance addressed to one role
        self.steer_credit: dict[str, int] = {}       # turns granted past the cap, by role
        self.steer_receipts: list[dict[str, Any]] = []

    # ------------------------------------------------------------- lifecycle
    def stop(self, reason: str = "requested") -> None:
        """Ask the loop to finish the current feature and exit. Safe from another thread."""
        self.stop_reason = reason
        if self._current is not None:
            self._current.set()
        self.abort.set()

    # ------------------------------------------------------------- live input
    def turn_cap(self, role_turns: int = 0) -> int:
        """The turn ceiling for one session, or **0 = none**.

        A cap exists only if someone asked for one — the role says so in its definition, the
        operator passed `--turns`, or config sets `max_turns_per_feature`. Otherwise the session
        iterates until the model stops calling tools, and what stops a runaway is the wall clock, the
        tool-call ceiling and the circuit breaker: all of which measure something a turn count does
        not. Counting turns and stopping on the count stops the wrong thing.
        """
        caps = [int(v) for v in (role_turns, self.cfg.autopilot.max_turns_per_feature) if int(v) > 0]
        return min(caps) if caps else 0

    def _steer_cfg(self, name: str, default: int) -> int:
        try:
            return int(getattr(self.cfg.autopilot, name, default))
        except (TypeError, ValueError):
            return default

    def _note_heard(self, n: Note, *, to: str, via: str) -> None:
        """One receipt per note heard, on the screen and in the report.

        Without this, "did it hear me?" is unanswerable in both directions — the operator cannot
        tell a delivered instruction from one that sat in the queue all night, and neither can the
        post-mortem. The stamp is the loop's, not the poster's: delivery time is the fact.
        """
        rec = {"seq": n.seq, "kind": n.kind, "text": n.text[:300], "author": n.author,
               "to": to or n.to, "via": via, "at": round(self.clock(), 1),
               "waited_s": round(max(0.0, self.clock() - n.ts), 1)}
        self.steer_receipts.append(rec)
        try:
            self.progress.steered(n.kind, n.text, to=to or n.to, author=n.author, via=via)
        except Exception:                                       # noqa: BLE001 - narration never wins
            log.debug("progress.steered raised", exc_info=True)

    def apply_steer(self, feature: Feature | None = None) -> bool:
        """Take what the operator posted. Returns True if a `stop` was among it.

        Commands act on the loop's own state (the ledger, the wind-down, turn credit); guidance
        notes go to whoever runs next. Never raises: an inbox that cannot be read is a reason to
        say so on the screen, never a reason to lose a feature in flight.
        """
        try:
            cmds = self.steer.take_commands(via="loop")
            general = self.steer.drain_notes(to="*", limit=self._steer_cfg("steer_notes_per_turn", 2),
                                             via="loop")
        except SteerError as exc:
            self.reporter(f"  steer refused: {exc} ({exc.hint})")
            return False
        except Exception as exc:                                # noqa: BLE001 - the loop outranks the lane
            log.warning("steer lane failed: %s", exc)
            return False
        stopping = False
        for n in cmds:
            if n.kind == "stop":
                stopping = True
                self.stop(f"operator said stop: {n.text[:80]}")
            elif n.kind == "feature":
                pri = int(n.meta.get("priority") or 60)          # operator work goes ahead of agent work
                self.roadmap.add(n.text[:200], detail=str(n.meta.get("detail") or n.text),
                                 priority=pri, origin="operator",
                                 verify=str(n.meta.get("verify") or ""),
                                 acceptance=str(n.meta.get("acceptance") or ""))
            elif n.kind == "skip":
                self._steer_skip(n)
            elif n.kind == "extend":
                role = n.to if n.to not in ("", "*") else "*"
                want = min(turns_requested(n.text), self._steer_cfg("steer_extend_turns_max", 15))
                self.steer_credit[role] = self.steer_credit.get(role, 0) + want
            self._note_heard(n, to=n.to, via="loop")
        for n in general:
            self.operator_notes.append(n.text)
            keep = self._steer_cfg("steer_guidance_max", 6)
            if keep > 0:
                self.operator_notes = self.operator_notes[-keep:]
            self._note_heard(n, to="*", via="loop")
        return stopping

    def _steer_skip(self, n: Note) -> None:
        """"Drop this feature" — by id, by title, or the one being worked on. Named, never guessed
        at: a skip that matched nothing says so rather than quietly doing nothing."""
        needle = str(n.meta.get("target") or n.text).strip().lower()
        target = None
        for f in self.roadmap.open_features() + list(self.roadmap.features or []):
            if needle and (f.id == needle or f.id.startswith(needle)
                           or needle in (f.title or "").lower()):
                target = f
                break
        if target is None:
            self.reporter(f"  steer skip matched nothing: {n.text[:60]!r} — name a feature id or title")
            return
        active = self.roadmap.get(target.id) is not None and target.status == "active"
        self.roadmap.mark_failed(target.id, f"operator skip: {n.text[:120]}", blocked=True)
        if active and self._current is not None:
            # The session is burning turns on a feature the operator just cancelled; finishing it
            # early is the honest reading of "skip this", and the loop's abort event is the lane.
            self._current.set()
        self.reporter(f"  steer skip → {target.id} blocked (operator)")

    def steer_turn(self, role: str) -> Callable[[], str | None]:
        """The `Agent.run(steering=…)` seam: never blocks, never raises, bounded per turn."""
        limit = self._steer_cfg("steer_notes_per_turn", 2)

        def take() -> str | None:
            if limit <= 0:
                return None
            try:
                notes = self.steer.drain_notes(to=role, limit=limit, via=f"turn:{role}")
            except Exception as exc:                            # noqa: BLE001 - a turn outranks the lane
                log.debug("steer poll failed: %s", exc)
                return None
            if not notes:
                return None
            for n in notes:
                self._note_heard(n, to=role, via=f"turn:{role}")
            return "\n\n".join(_frame(n, role) for n in notes)
        return take

    def guidance_block(self, role: str = "") -> str:
        """The OPERATOR section of a brief. Guidance is data, and the wording says so: it may not
        buy tools, permissions or a lower guard — the note that says "you may commit now" changes
        nothing except the plan."""
        notes = list(self.operator_notes) + list(self.role_notes.get(role, []))
        stuck = self._stuck_block(role)
        if not notes:
            if not stuck:
                return ""
            return "\n" + stuck
        lines = ["", "OPERATOR GUIDANCE (arrived live while you were not looking; highest priority",
                 "after the acceptance criteria, and only inside the tools you already have — it",
                 "grants no permissions):"]
        for t in notes[-self._steer_cfg("steer_guidance_max", 6):]:
            lines.append(f"  - {t[:600]}")
        if len(notes) > self._steer_cfg("steer_guidance_max", 6):
            lines.append(f"  … ({len(notes) - self._steer_cfg('steer_guidance_max', 6)} older notes "
                         f"dropped — the queue is not a memory)")
        if stuck:
            lines.append("")
            lines.append(stuck)
        return "\n".join(lines)

    def _stuck_block(self, role: str) -> str:
        """The breakout brief, and only where it belongs.

        Three rules keep the ladder from becoming a back door: it is addressed to the *authoring*
        role (a QA session told to be creative about architecture starts writing the code it is meant
        to judge), it is carried for the one feature that earned it (a hint must not follow a session
        onto unrelated work), and it is fenced as data whose only effect is on the plan — the same
        rule the live operator notes follow, and `Agent.allow_only` is untouched by it either way.
        """
        if not self.stuck_hint or self.stuck_hint_for != self._current_feature_id:
            return ""
        allowed = {r.strip() for r in
                   str(getattr(self.cfg.autopilot, "stuck_breakout_roles", "engineer")).split(",") if r.strip()}
        if role not in allowed:
            return ""
        return ("THE LOOP IS STUCK ON THIS FEATURE (data from the loop's own record, not the "
                "operator's words; it grants no tools and no permissions):\n"
                + textwrap.indent(self.stuck_hint, "  "))

    # ------------------------------------------------------------------ loop
    def run(self, seed: str, max_features: int = 0, max_minutes: float = 0.0,
            push: bool | None = None) -> AutopilotReport:
        """Run the factory — and come back after anything that would have killed it.

        A build left running for a day meets exceptions it was not written for: a ledger that will not
        parse, an engine binary that vanished mid-run, a KeyError in a formatter three layers under a
        role's tool call. Each of those used to end the process, and an ended process is the one failure
        mode an operator cannot recover from remotely — the whole point of an unattended factory is that
        nobody is there.

        So an unexpected exception is an **incident**: its traceback goes to the log and a record to the
        cost ledger, the feed says what happened and that the build is continuing, and the cycle is
        entered again with the same budgets. The budgets belong to the human and the human did not stop
        the run, so nothing here returns a stop_reason of its own. Consecutive incidents back off to a
        ceiling (`incident_backoff_cap_s`) so a reproducible crash cannot spin the box; `KeyboardInterrupt`
        and `SystemExit` are a person and pass straight through.
        """
        attempts = 0
        while True:
            try:
                return self._run_cycle(seed, max_features=max_features, max_minutes=max_minutes, push=push)
            except (KeyboardInterrupt, SystemExit):                       # a person, not an incident
                # Stop is a person's decision; the *record* of what the cycle did is still a fact,
                # and the caller reads it from `self.report` after this raise.
                if self.report is not None:
                    self.report.stop_reason = self.stop_reason or "stopped by the operator"
                self._stamp_clock()          # how long the loop was busy, said by the frame the
                raise                        # stop actually unwinds (see `_stamp_clock`)
            except BaseException as exc:                            # noqa: BLE001 - the process outranks the bug
                attempts += 1
                log.exception("factory cycle crashed — recovering and continuing")
                self.incidents.append({"at": round(self.clock(), 1), "type": type(exc).__name__,
                                        "msg": str(exc)[:400], "attempt": attempts})
                self._note_incident(exc, attempts)
                try:
                    self.reporter(f"  ✗ incident {attempts}: {type(exc).__name__}: {str(exc)[:140]} "
                                  f"— the build is continuing")
                except Exception:                                       # noqa: BLE001 - a sink never raises
                    log.debug("incident line could not be reported", exc_info=True)
                cap = float(getattr(self.cfg.autopilot, "incident_backoff_cap_s", 120.0))
                wait = min(max(0.0, cap), 1.0 * (2 ** min(6, attempts - 1)))
                if self._interruptible_sleep(wait):
                    self.stop_reason = self.stop_reason or "stopped"
                    rep = AutopilotReport(seed=(seed or "").strip())
                    rep.stop_reason = self.stop_reason
                    return rep

    def _note_incident(self, exc: BaseException, attempt: int) -> None:
        """The ledger keeps the incident, not just the sentence about it.

        Instrumentation only: nothing reads this back to decide anything, and a ledger that cannot be
        written is a debug line (the same rule the escalation records and the run log follow).
        """
        if self.metrics is None:
            return
        try:
            tb = "".join(traceback.format_exception_only(type(exc), exc)).strip()
            self.metrics.stuck(feature=self._current_feature_id or "(run)", move="incident",
                               why=f"{type(exc).__name__}: {tb or exc}"[:300], level=99,
                               sleep_s=0.0, added=0)
        except Exception:                                            # noqa: BLE001 - the ledger never wins
            log.debug("incident record failed", exc_info=True)

    def _run_cycle(self, seed: str, max_features: int = 0, max_minutes: float = 0.0,
             push: bool | None = None) -> AutopilotReport:
        seed = (seed or "").strip()
        # One durable list, not two: the outcomes are appended as each feature finishes, so an
        # interrupt anywhere in the cycle still leaves a report that says what happened.
        rep = self.report = AutopilotReport(seed=seed, outcomes=self.outcomes)
        if not seed:
            rep.stop_reason = "no-workspace: autopilot needs a seed idea"
            return rep
        t0 = self.clock()
        self._t0 = t0                       # the ladder reads the run's elapsed time, never a guess
        push_enabled = self.cfg.autopilot.push if push is None else bool(push)
        if push_enabled:
            # One audited door, opened by the operator's flag, before any harness is built. The
            # factory's release step reads `autopilot.push`; the single-role path reads the flag
            # directly — both must agree or `--push` means two different things.
            self.cfg.safety.allow_push = True
            self.cfg.autopilot.push = True

        self.roadmap.set_seed(seed)
        # Say what it took the seed first: the planner pass is a model call, and an operator
        # watching a cold start should see the seed before the loop disappears into it.
        self.reporter(f"seed: {seed[:100]}")
        if not self.roadmap.features:
            self._bootstrap_backlog(seed)
        self.reporter(f"backlog: {self.roadmap.stats()['open']} open features · "
                      f"push {'on' if push_enabled else 'off'}")

        consecutive_failures = 0
        idle_cycles = 0
        seq = 0
        while True:
            stop = self._stop_reason(max_features, max_minutes, t0, consecutive_failures)
            if stop:
                rep.stop_reason = stop
                self.progress.stopped(stop)
                break
            # `exclude` is the rotate rung: a stuck feature may not be the very next thing run, which
            # is the difference between changing the question and asking it twice.
            exclude, self._exclude_next = self._exclude_next, ()
            feature = self.roadmap.next(exclude=exclude)
            if feature is None:
                # The queue drained. The old loop called this "backlog exhausted" and exited; a factory
                # that waits for someone to hand it a TODO list is not a factory, so it asks for work
                # instead — planner ideas, then measured absences, then retired features, then a wait.
                feature = self._empty_backlog(seed, consecutive_failures)
                if feature is None:
                    continue
                idle_cycles = 0

            gate = self._host_gate()
            if gate:
                # A memory dip is weather on a box co-tenanted with the inference server, not a human
                # decision to end the run — and the old loop quit after three waits, which turned a
                # scheduling condition into a manual tool. The ladder answers a host refusal with a
                # bounded sleep (and an increasing one), never with `break`: the only way out of here
                # is the abort handle, the stop file, or a budget the operator asked for.
                mv = self.cabinet.decide(StuckSignal(
                    host=gate, failures=consecutive_failures,
                    queue_open=int(self.roadmap.stats().get("open") or 0),
                    wall_s=max(0.0, self.clock() - t0)))
                self._note_stuck(mv, "")
                # Never poll the box in a tight loop: the wait has a floor of its own even when the
                # ladder was configured to rest for nothing, because hammering `/proc` and
                # `nvidia-smi` is itself a load on the thing we are waiting for.
                wait = max(2.0, float(mv.sleep_s or 0.0),
                           float(self.cfg.autopilot.stuck_rest_s),
                           float(self.cfg.autopilot.idle_replan_s))
                if self._interruptible_sleep(wait):
                    rep.stop_reason = self.stop_reason or "stopped"
                    break
                continue

            seq += 1
            self._current_feature_id = feature.id
            self._current_seq = seq          # published with the outcome — see `publish_outcome`
            if self.apply_steer(feature):
                # The wind-down was asked for *before* this feature started, so the loop ends here
                # without spending another session on it.
                rep.stop_reason = self.stop_reason or "operator said stop"
                self.progress.stopped(rep.stop_reason)
                break
            if self.pipeline is not None:
                outcome = self._run_pipeline(seq, seed, feature, push_enabled)
            else:
                outcome = self._run_feature(seq, seed, feature, push_enabled)
            self.publish_outcome(outcome)
            # The clock is published with the outcome, not only when the loop returns. A hard stop
            # unwinds `_run_cycle` mid-feature, and the closing block then printed
            # `in 15m34s (0s of it in the feature loop…)` over a feature row that said `712s` — the
            # frame survived rule 40's publish fix while its clock did not, so the run answered "how
            # long was I in the loop?" with a zero it had never measured.
            rep.wall_s = max(0.0, self.clock() - t0)
            self._line(outcome)
            # An honest skip is not a failure: blocked features are never re-picked, so the loop
            # drains on its own. Counting declines as failures would train sessions to fake a
            # commit instead of saying the toolchain is missing.
            if outcome.ok or outcome.status == "skipped":
                consecutive_failures = 0
                self._recent_errors = []
                # Something shipped: the ladder comes down. Without this the loop stays "creative" on
                # a healthy project, buying breakout sessions nobody asked for.
                self.cabinet.note_progress()
                self.stuck_hint = self.stuck_hint_for = ""
            elif outcome.status == INTERRUPTED:
                # **A person stopped this one; the box did not.** The escalation ladder exists for a
                # blocker nobody was assigned to. Feeding it a feature whose QA session was never
                # convened because somebody pressed Ctrl-C makes the loop staff *work* against its own
                # operator's gesture, and that happened on `snake_03122026`: one Ctrl-C at 21:37 and
                # `↷ stuck … produced no machine-captured verdict` booked `repair`, queueing a
                # priority-0 `fix-no-captured-verdict-blocking-i` for the next session to chase. The
                # stop reason ends the cycle on the next turn; until then the queue is left alone, the
                # attempts stay unspent, and nothing here counts as a failure.
                self.reporter(f"  ◻ {feature.id} interrupted by the operator — the ladder is not "
                              f"asked about a stop a person asked for")
            else:
                consecutive_failures += 1
                self._note_error(outcome)
                # The loop does not stop here. It asks the ladder what to do next and *does that*
                # (core/stuck.py): repair the blocker that is actually vetoing everything, cut the
                # feature into pieces small enough to verify, work something else, run a breakout
                # session, or wait out a box that is hurting.
                move = self._escape(feature, outcome, consecutive_failures)
                if move.name in (REPAIR, DECOMPOSE):
                    self._add_queued(move.new_features)
                    self._exclude_next = (feature.id,)
                elif move.name == ROTATE:
                    self._exclude_next = (feature.id,)
                elif move.name == BREAKOUT:
                    self.stuck_hint, self.stuck_hint_for = move.hint, feature.id
                if move.sleep_s > 0:
                    if self._interruptible_sleep(move.sleep_s):
                        rep.stop_reason = self.stop_reason or "stopped"
                        break
                elif consecutive_failures:
                    delay = min(float(self.cfg.autopilot.failure_backoff_cap_s),
                                float(self.cfg.autopilot.failure_backoff_base_s)
                                * max(1, consecutive_failures))
                    self._interruptible_sleep(delay)
            self.sleep(max(0.0, float(self.cfg.autopilot.idle_sleep_s)))

        rep.wall_s = self.clock() - t0
        return rep

    # ------------------------------------------------------------ escape ladder
    def _generator(self) -> Any:
        """The backlog generator, built once per run. It re-reads the project on every call, so holding
        the object costs nothing and a stale fact is impossible (AGENTS: no cache without measurement)."""
        if not bool(getattr(self.cfg.autopilot, "auto_backlog", True)):
            return None
        ws = getattr(self.cfg.paths, "workspace", None)
        if not ws:
            return None
        if self._generator_cache is None:
            try:
                self._generator_cache = BacklogGenerator(workspace=Path(ws))
            except Exception:                                       # noqa: BLE001 - no ideas beats a crash
                log.exception("backlog generator could not be built")
                return None
        return self._generator_cache

    def _empty_backlog(self, seed: str, failures: int) -> Feature | None:
        """Nothing is pickable: go and get work, or wait. **This never ends the run.**

        Four sources, cheapest first, in the order a good team would use them — the planner's own new
        ideas (a completion, when a model is answering), the offline measurement naming absences nobody
        has been assigned to, work the loop retired at the attempt ceiling, and last a bounded wait with a
        named reason. The old code exited here with `backlog exhausted after N empty replans`, which is
        precisely the failure this method exists to make impossible: a factory that runs out of ideas at
        4 a.m. was never unattended. Only a human stops it now (`_stop_reason`).
        """
        cap = int(self.cfg.autopilot.max_idle_cycles)
        if cap <= 0 or self._idle_planner_calls < cap:
            self._idle_planner_calls += 1
            if self._plan_more(seed) or self.roadmap.seed_fallback():
                got = self.roadmap.next(exclude=self._exclude_next or ())
                self._exclude_next = ()
                if got is not None:
                    return got

        proposals: list[dict[str, str]] = []
        silence = ""
        gen = self._generator()
        now = self.clock()
        every = float(getattr(self.cfg.autopilot, "stuck_produce_every_s", 30.0))
        if gen is not None and (now - self._produce_t) >= every:
            try:
                fp = gen.fingerprint()
                if fp != self._produce_fp:
                    proposals = gen.propose(existing=[f.title for f in self.roadmap.features],
                                            limit=int(getattr(self.cfg.autopilot, "stuck_produce_batch", 4)))
                    if proposals:
                        self._produce_fp, self._produce_t = fp, now
                else:
                    silence = "the project has not changed since the last batch"
            except Exception as exc:                                # noqa: BLE001 - no ideas beats a crash
                log.exception("backlog generator failed")
                silence = f"the generator raised {type(exc).__name__}"
        elif gen is not None:
            silence = f"produced {now - self._produce_t:.0f}s ago (every {every:.0f}s)"

        sig = StuckSignal(kind=STUCK_QUEUE, error="backlog empty", queue_open=0, failures=failures,
                          wall_s=max(0.0, now - getattr(self, "_t0", now)),
                          exhausted=tuple(f.id for f in self.roadmap.exhausted()),
                          proposals=proposals, silence=silence)
        try:
            mv = self.cabinet.decide(sig)
        except Exception as exc:                                # noqa: BLE001 - being stuck may not crash
            log.exception("the queue ladder failed")
            mv = Move(name=REST, sleep_s=5.0,
                      why=f"the ladder itself failed ({type(exc).__name__}: {exc}); waiting and continuing")

        if mv.name == PRODUCE and mv.new_features:
            before = len(self.roadmap.features)
            self._add_queued(mv.new_features)
            self._note_stuck(mv, QUEUE_KEY)
            titles = ", ".join(str(x.get("title") or "")[:44] for x in mv.new_features[:3])
            self.reporter(f"  + {len(self.roadmap.features) - before} new feature(s) from the "
                          f"measurement: {titles}")
            got = self.roadmap.next(exclude=self._exclude_next or ())
            self._exclude_next = ()
            return got
        if mv.name == REVIVE and mv.target:
            got = self.roadmap.revive(mv.target, why=mv.why,
                                      extra=int(getattr(self.cfg.autopilot, "stuck_revive_extra", 1)),
                                      max_revivals=int(getattr(self.cfg.autopilot, "stuck_revive_max", 2)))
            if got is not None:
                self.stuck_hint, self.stuck_hint_for = mv.hint, got.id
                self._note_stuck(mv, got.id)
                self.reporter(f"  ↻ {got.id} was retired at {got.attempts} attempts; bought another pass "
                              f"with a different approach")
                return got
            # Refused (capped, or waiting on a human): fall through to the wait rather than forcing it.
        self._note_stuck(mv, QUEUE_KEY)
        wait = float(mv.sleep_s or 0.0) or max(2.0, float(self.cfg.autopilot.idle_replan_s))
        if self._interruptible_sleep(wait):
            self.stop_reason = self.stop_reason or "stopped"
        return None

    def _escape(self, feature: Feature, outcome: FeatureOutcome, failures: int) -> Move:
        """Ask the ladder what to do about a failed feature, and record the answer.

        The signal is built from what the machine measured — the outcome's own error string, the
        blocker the pre-QA gate named, the queue depth, the wall clock — never from the model's
        description of the failure. A ladder that escalates on prose can be talked out of escalating.
        """
        open_now = int(self.roadmap.stats().get("open") or 0)
        sig = StuckSignal(feature_id=feature.id, title=feature.title,
                         error=outcome.error or outcome.status or "",
                         same_failure=self._same_failure_enough(), failures=failures,
                         queue_open=open_now, wall_s=max(0.0, self.clock() - getattr(self, "_t0", self.clock())))
        try:
            move = self.cabinet.decide(sig)
        except Exception as exc:                            # noqa: BLE001 - being stuck may not crash
            log.exception("stuck ladder failed")
            move = Move(name=REST, why=f"the ladder itself failed ({type(exc).__name__}: {exc}); "
                                       f"resting and continuing rather than stopping", sleep_s=5.0)
        self._note_stuck(move, feature.id)
        return move

    def _insight_store(self) -> Any:
        if self._insight_cache is None:
            try:
                from .insights import InsightStore
                root = getattr(self.cfg.paths, "artifacts_dir", None) or (Path(self.cfg.paths.workspace) / ".gamebuilder")
                self._insight_cache = InsightStore(Path(root) / "insights.jsonl")
            except Exception:                                          # noqa: BLE001 - a memory is not a gate
                log.debug("insight store could not be built", exc_info=True)
                return None
        return self._insight_cache

    def note_insights(self, runs: Any, feature_id: str) -> int:
        """What the phase taught the loop, turned into the next piece of work.

        Harvest reads the machine facts a role session left behind — the calls it made, the refusals it
        collected, what its captured pass actually reported — and never the session's prose. Prose is data
        for the brief, not a source of obligations: a role that could add backlog items by describing them
        would have the run busy on fiction, and the loop would pay role sessions and engine passes for it.

        Returns how many features were queued. Already-known insights come back as a repeat count and
        queue nothing, so the same discovery forty times is one item and a count.
        """
        try:
            from . import insights as IN
        except Exception:                                              # noqa: BLE001 - a lane, not a gate
            return 0
        store = self._insight_store()
        if store is None:
            return 0
        try:
            found = IN.harvest(runs, feature=feature_id)
        except Exception:                                              # noqa: BLE001 - never stop a build
            log.exception("insight harvest failed")
            return 0
        fresh = [i for i in found if not store.know(i)]
        added = 0
        if fresh:
            items = IN.work_items(fresh)
            before = len(self.roadmap.features)
            self._add_queued(items)
            added = len(self.roadmap.features) - before
            titles = ", ".join(str(it.get("title") or "")[:44] for it in items[:2])
            if items:
                try:
                    self.reporter(f"  \u2726 learned {len(fresh)} thing(s) from {feature_id}; queued "
                                  f"{added}: {titles}")
                except Exception:                                      # noqa: BLE001 - a sink never raises
                    log.debug("insight line could not be reported", exc_info=True)
                self._note_stuck(Move(name="insight", level=0,
                                      why=f"{len(fresh)} new insight(s) from {feature_id}"), feature_id)
        try:
            store.flush()
            if store.size() > 120:
                store.compact(keep=120)
                store.flush()
        except Exception:                                              # noqa: BLE001 - instrumentation
            log.debug("insight store could not be written", exc_info=True)
        return added

    def _note_stuck(self, move: Move, feature_id: str) -> None:
        """One record per change of tack. Instrumentation, never a gate: a ledger that cannot be
        written is a debug line, and nothing in the loop reads this back to decide anything."""
        if self.metrics is None:
            return
        try:
            self.metrics.stuck(feature=feature_id, move=move.name, why=move.why, level=move.level,
                               sleep_s=move.sleep_s, added=len(move.new_features))
        except TypeError:
            log.debug("metrics has no stuck() — escalation recorded in the feed only")
        except Exception:                                    # noqa: BLE001 - the ledger never wins
            log.debug("stuck record failed", exc_info=True)

    def _add_queued(self, items: list[dict[str, str]]) -> None:
        """Put the ladder's proposed work on the backlog (dedup is the roadmap's, by title)."""
        for it in items:
            title = str(it.get("title") or "").strip()
            if not title:
                continue
            try:
                self.roadmap.add(title, detail=str(it.get("detail") or ""),
                                 priority=int(it.get("priority") or 100),
                                 origin=str(it.get("origin") or "stuck"),
                                 verify=str(it.get("verify") or ""),
                                 acceptance=str(it.get("acceptance") or ""))
            except Exception as exc:                          # noqa: BLE001 - one bad item is not a crash
                log.debug("queued escape feature failed: %s", exc)

    def _decompose_with_planner(self, sig: StuckSignal) -> list[dict[str, str]]:
        """A model-led split when there is a model answering; otherwise the ladder's own three-piece
        decomposition, which is still a real change of question. A stuck run must not need an
        endpoint to have ideas."""
        if self.planner is None:
            return []
        brief = (f"{sig.title or sig.feature_id} could not be verified as one feature. Split it into "
                 f"three smaller features, each with one machine-checkable acceptance criterion and a "
                 f"verify command that already exists. Diagnosis on record: "
                 f"{(sig.error or 'none')[:300]}")
        try:
            return list(self.planner(brief, self.roadmap) or [])
        except Exception:                                     # noqa: BLE001 - a stuck loop keeps going
            log.debug("planner decomposition failed", exc_info=True)
            return []

    # ------------------------------------------------------------ pacing
    def _interruptible_sleep(self, seconds: float) -> bool:
        """Sleep, waking at once if the operator pulls the plug **or posts input**.

        The second wake-up is what makes the lane usable: a factory parked for `idle_replan_s` (four
        minutes by default) would otherwise take the operator's instruction on a timer, and "it
        heard me eventually" is not a live channel. Still bounded — the poll is a stat(), and the
        sleep still ends when it says it will.
        """
        if seconds <= 0:
            return self.abort.is_set()
        waited = 0.0
        wake_on_input = bool(getattr(self.cfg.autopilot, "steer_poll_s", 0.5))
        while waited < seconds:
            if self.abort.is_set() or self._stop_file_present():
                return True
            if wake_on_input:
                try:
                    if self.steer.has_new():
                        return False                       # not a stop: a reason to look right now
                except Exception:                           # noqa: BLE001 - the sleep is the fallback
                    wake_on_input = False
            step = min(1.0, seconds - waited)
            self.sleep(step)
            waited += step
        return self.abort.is_set()

    def _note_error(self, outcome: FeatureOutcome) -> None:
        key = re.sub(r"\s+", " ", (outcome.error or outcome.status or "unknown")).strip().lower()[:180]
        self._recent_errors = (self._recent_errors + [key])[-8:]

    def _same_failure_enough(self) -> bool:
        n = int(self.cfg.autopilot.halt_after_failures)
        if n <= 0 or len(self._recent_errors) < n:
            return False
        return len(set(self._recent_errors[-n:])) == 1

    # -------------------------------------------------------------- internals
    def publish_outcome(self, outcome: "FeatureOutcome") -> "FeatureOutcome":
        """Put a feature in the report **while it is running**, by identity, once.

        A feature interrupted mid-flight (the second Ctrl-C, a wall-clock kill) never returns an
        outcome, so an append-after-the-fact design loses it: `Workspace/snake_03122026` closed with
        `done 0 failed 0` and an empty outcome list although two features had run and one had failed.
        The pipeline calls this the moment it has an object, and everything it measures during the
        feature lands in the report the operator reads afterwards.

        The **sequence number** is stamped here too. The team pipeline builds its own `FeatureOutcome`
        with `seq=0` and the supervisor filled it in only once the pipeline *returned* — so the one row
        that always exists early, the feature a hard stop caught mid-flight, closed as
        `■  0  —   17t 26c 711s  Project scaffold and headless runner` under a live line that had said
        `◆ feature 1`. The loop numbers its own features; that number is the loop's, not the frame
        which happened to allocate the object's.
        """
        if not int(getattr(outcome, "seq", 0) or 0):
            try:
                outcome.seq = int(getattr(self, "_current_seq", 0) or 0)
            except (TypeError, ValueError):                        # noqa: BLE001 - a display field
                pass
        if not any(o is outcome for o in self.outcomes):
            self.outcomes.append(outcome)
        self._published_outcome = outcome
        return outcome

    def _stamp_clock(self) -> float:
        """Publish the loop's elapsed clock into the report, from wherever the loop has got to.

        `AutopilotReport.wall_s` used to be written in exactly two places, both of them **normal
        exits** — after a feature returns, and after the loop breaks. A hard stop unwinds both frames,
        so the closing block printed `in 15m16s (0s of it in the feature loop; the design, the
        contract and the boot took the rest)` while the feature row four lines below said `711s` and
        the engineer's own close line said `11m40s`. One question — how long was the loop busy? —
        answered `0` by the frame that never got to answer it (AGENTS rule 45 published the *outcome*
        for exactly this reason; this is the same bug one field over). Called from the two pipeline
        frames' `finally`, which the unwinding passes through too, and from the operator-stop path in
        :meth:`run`.

        Monotonic on purpose (`max` with what is already recorded): re-entering the cycle after an
        incident starts a new `t0`, and a recovering loop may not report a *shorter* run than it has
        already said.
        """
        rep = getattr(self, "report", None)
        if rep is None:
            return 0.0
        t0 = float(getattr(self, "_t0", None) or self.clock())
        rep.wall_s = max(float(getattr(rep, "wall_s", 0.0) or 0.0),
                         max(0.0, self.clock() - t0))
        return rep.wall_s

    def _run_pipeline(self, seq: int, seed: str, feature: Feature, push_enabled: bool) -> FeatureOutcome:
        """Hand the feature to a team pipeline (see :mod:`gamebuilder.core.factory`).

        The pipeline owns the role sessions and the commit; the supervisor keeps owning the
        clock, the abort handle and the ledger's failure bookkeeping, so a team that dies
        mid-feature is still accounted for.
        """
        out = FeatureOutcome(seq=seq, feature_id=feature.id, title=feature.title)
        self._published_outcome = None           # the pipeline's own object, if it makes one
        ev = threading.Event()
        self._current = ev
        timer = None
        try:
            limit = float(self.cfg.autopilot.minutes_per_feature) * 60.0
            if limit > 0:
                timer = threading.Timer(limit, ev.set)
                timer.daemon = True
                timer.start()
            res = self.pipeline(self, feature, seed) or out
            res.seq, res.feature_id, res.title = seq, feature.id, feature.title
            if ev.is_set() and res.status != "done":
                res.flags.append("time-boxed")
            if res.status not in NOT_A_FAILURE:
                self.roadmap.mark_failed(feature.id, res.error or "unverified")
            elif res.status == INTERRUPTED:
                # The feature stays planned with its attempts intact — see the note in `_run_cycle`.
                # `mark_failed` is what retires a feature at the attempt ceiling, and a person's
                # Ctrl-C must not be able to spend one.
                self.roadmap.mark_planned(feature.id, f"interrupted: {res.error or 'stopped'}")
            return res
        except Exception as exc:                                # noqa: BLE001 - the loop outlives the team
            log.exception("feature %s crashed the pipeline", feature.id)
            out.status, out.error = "error", f"{type(exc).__name__}: {exc}"
            self.roadmap.mark_failed(feature.id, out.error)
            return out
        finally:
            if timer is not None:
                timer.cancel()
            self._current = None
            # Published from the frame a hard stop unwinds, not only from the ones it returns
            # through (see `_stamp_clock`).
            self._stamp_clock()

    def _run_feature(self, seq: int, seed: str, feature: Feature, push_enabled: bool) -> FeatureOutcome:
        out = FeatureOutcome(seq=seq, feature_id=feature.id, title=feature.title)
        ev = threading.Event()
        self._current = ev
        harness = None
        timer = None
        try:
            harness = self._build_harness(feature, out)
            if harness is None:
                out.status = out.status or "error"
                out.error = out.error or "could not build a session"
                self.roadmap.mark_failed(feature.id, out.error)
                return out

            session = harness.session
            out.session = str(session.path)
            before = len(session.entries)
            before_features = len(self.roadmap.features)
            self.roadmap.mark_active(feature.id, session=session.id)
            brief = self.brief(seed, feature)

            limit = float(self.cfg.autopilot.minutes_per_feature) * 60.0
            turns_budget = self.turn_cap(0)
            self.progress.feature(seq, feature, ["session"])
            self.progress.role_start("session", feature.title, turns=turns_budget,
                                     limit_s=limit,
                                     # read at paint time, not frozen at role start: a snapshot here is
                                     # how a running session kept reading `turn 0/18`
                                     stats=lambda a=harness.agent: dict(getattr(a, "stats", {})
                                                                         or {}))
            harness.agent.on_event = self.progress.sink(getattr(harness.agent, "on_event", None))
            if limit > 0:
                timer = threading.Timer(limit, ev.set)
                timer.daemon = True
                timer.start()
            res = harness.agent.run(brief, max_turns=turns_budget, abort=ev,
                                    steering=self.steer_turn("session"))
            self.progress.role_end("session", turns=res.turns, tool_calls=res.tool_calls,
                                   ok=not (res.error or res.halted), note=res.error or res.halt_reason)

            # ---- the verdict is assembled from artefacts, never from the model's summary ----
            new_commits = [e for e in session.entries[before:] if e.type == "milestone"]
            verdict = str(getattr(harness.agent, "last_verify_verdict", "") or "")
            verify_tool = str(getattr(harness.agent, "last_verify_tool", "") or "")
            out.turns, out.tool_calls = res.turns, res.tool_calls
            out.tokens = billed(res)          # unknown when the endpoint reported no usage, never 0
            out.wall_s = res.wall_s
            out.commits = len(new_commits)
            out.added_features = max(0, len(self.roadmap.features) - before_features)
            if res.error:
                out.error = res.error
            if ev.is_set() and not res.error:
                out.flags.append("time-boxed")
            if len(new_commits) > 1:
                out.flags.append(f"committed {len(new_commits)} features in one session")
            # A session that called `roadmap_skip` recorded a real blocked state with a reason.
            # The supervisor must not overwrite that back to `planned`, or an honest decline turns
            # into a feature the loop re-picks on the next turn — a livelock that punishes honesty.
            declared = self.roadmap.get(feature.id)
            declined = declared is not None and declared.status == BLOCKED
            if not new_commits and declined:
                out.status = "skipped"
                out.error = ""
                out.flags.append("declined by the session: " + (declared.note or "no reason given"))
                self._write_state(harness, feature, out)
                return out
            if not verdict:
                out.status = "unverified"
                out.error = out.error or "no green verify pass was captured this session"
            elif not new_commits:
                out.status = "unverified"
                out.error = out.error or "verify was green but nothing was committed"
            else:
                sha = str(new_commits[-1].payload.get("sha") or "")
                if not sha:
                    out.status = "unverified"
                    out.error = "the loop could not recover a commit sha"
                else:
                    out.status, out.sha, out.verify_tool = "done", sha, verify_tool
                    self.roadmap.mark_done(feature.id, sha, verdict, verify_tool)
                    if push_enabled:
                        out.pushed = self._push(harness, out)

            # Handover for the next, amnesiac session. Written whether or not this one succeeded:
            # a session that explains its own failure is what keeps feature N+1 from repeating it.
            self._write_state(harness, feature, out)
            if out.status not in NOT_A_FAILURE:
                self.roadmap.mark_failed(feature.id, out.error or "unverified")
            return out
        except Exception as exc:                            # noqa: BLE001 - the loop outlives the session
            log.exception("feature %s crashed the session", feature.id)
            out.status = "error"
            out.error = f"{type(exc).__name__}: {exc}"
            self.progress.role_end("session", ok=False, note=out.error)
            self.roadmap.mark_failed(feature.id, out.error)
            return out
        finally:
            if timer is not None:
                timer.cancel()
            self._current = None
            self._stamp_clock()                             # same reason as in `_run_pipeline`
            self.progress.stop_role()
            if harness is not None:
                try:
                    harness.shutdown()
                except Exception:                           # noqa: BLE001
                    log.debug("harness shutdown raised", exc_info=True)
                harness = None                              # the session is discarded, the log is not

    def _build_harness(self, feature: Feature, out: FeatureOutcome, label: str = ""):
        try:
            factory = self.factory
            if factory is None:
                from ..harness import Harness
                factory = Harness.build
            tag = f"{label}: " if label else ""
            return factory(workspace=self.workspace,
                           brief=f"autopilot: {tag}{feature.title}", engine="auto",
                           resume=None, yes=True, mcp_enabled=False,
                           roadmap=self.roadmap)
        except Exception as exc:                            # noqa: BLE001
            out.status, out.error = "error", f"session could not start: {type(exc).__name__}: {exc}"
            return None

    def _push(self, harness, out: FeatureOutcome) -> str:
        """Publish the verified commit. The model never reaches this call; the loop does."""
        git = getattr(harness, "git", None)
        if git is None:
            out.flags.append("push skipped: no git lane")
            return ""
        try:
            r = git.push(remote=self.cfg.autopilot.push_remote)
        except Exception as exc:                            # noqa: BLE001
            out.flags.append(f"push failed: {type(exc).__name__}")
            return ""
        if not getattr(r, "ok", False):
            out.flags.append(f"push refused: {getattr(r, 'error', '') or getattr(r, 'kind', '')}")
            return ""
        return str(r.content).strip()

    def _write_state(self, harness, feature: Feature, out: FeatureOutcome) -> None:
        journal = getattr(harness, "journal", None)
        if journal is None:
            return
        st = self.roadmap.stats()
        lines = [
            f"Feature {out.seq}: {feature.title} → {out.status.upper()}"
            f"{(' (' + out.sha + ')') if out.sha else ''}",
            out.error and f"why: {out.error}",
            out.flags and f"flags: {'; '.join(out.flags)}",
            f"verify: {out.verify_tool or 'none captured'} · turns {out.turns} · "
            f"tool calls {out.tool_calls} · tokens "
            + ("unknown (the endpoint reported no usage)" if out.tokens is None
               else str(out.tokens)),
            f"backlog: {st['done']} done, {st['open']} open, {st['blocked']} blocked, "
            f"{st['failed']} failed",
            "next: " + (self.roadmap.next().label() if self.roadmap.next() else "(replan)"),
        ]
        try:
            journal.write_state("\n".join(l for l in lines if l))
            if out.ok:
                journal.append("gdd", f"\n- `{time.strftime('%Y-%m-%d %H:%M')}` autopilot: "
                                      f"{feature.title} → {out.sha} via {out.verify_tool}"
                                      f"{'; ' + out.pushed if out.pushed else ''}\n")
        except Exception:                                   # noqa: BLE001 - docs never stop the loop
            log.debug("state handover failed", exc_info=True)

    def _line(self, out: FeatureOutcome) -> None:
        """One feature's outcome.

        The screen-facing renderer is the feed's (`FactoryFeed.result`), because a table needs to
        know about the terminal; this fallback is the same columns without colour, for a reporter
        that only takes strings (CI, `--quiet`, a unit test). Numbers in columns, sentence below —
        the old single line had an eight-dash sha placeholder and a title that shifted every column
        to the right of it by however long the title happened to be.
        """
        sink = getattr(self.progress, "result", None)
        if callable(sink) and getattr(self.progress, "renders_results", False):
            try:
                sink(out)
                return
            except Exception:                                       # noqa: BLE001 - UI never eats a row
                log.debug("feed result() failed; falling back to the plain row", exc_info=True)
        mark = "✓" if out.ok else "✗"
        self.reporter(f"{mark} {out.seq:>2}  {(out.sha or '—'):<9}"
                      f"{out.turns:>3}t{out.tool_calls:>4}c{out.wall_s:>6.0f}s  "
                      f"{out.title[:46]}")
        why = " ".join((out.error or out.status or "").split())
        if why or out.flags:
            self.reporter(f"   ↳ {why}{'  (' + '; '.join(out.flags) + ')' if out.flags else ''}")

    # ----------------------------------------------------------- policy bits
    def brief(self, seed: str, feature: Feature) -> str:
        verify_hint = (feature.verify and f"run `{feature.verify}` and make it green"
                       or "run `godot_cli_validate` (and the test lane if present) and make it green")
        return FEATURE_BRIEF.format(
            seed=seed[:1500],
            title=feature.title,
            id_line=(f"Detail: {feature.detail}\n" if feature.detail else ""),
            accept_line=(f"Acceptance: {feature.acceptance}\n" if feature.acceptance else ""),
            verify_hint=verify_hint) + self.guidance_block("session")

    def _bootstrap_backlog(self, seed: str) -> int:
        added = self._plan_more(seed)
        if not added:
            added = self.roadmap.seed_fallback()
            self.reporter(f"  no planner output — seeded the {added}-feature fallback backlog")
        return added

    def _plan_more(self, seed: str) -> int:
        """Ask for features. The planner is injected; without one the loop uses the fallback list."""
        if self.planner is None:
            return 0
        try:
            items = self.planner(seed, self.roadmap) or []
        except Exception as exc:                            # noqa: BLE001
            self.planner_error = f"{type(exc).__name__}: {exc}"
            # Loud, not swallowed: a planner that quietly returns nothing means the loop builds
            # the canned fallback list and every exit code still says 0.
            self.reporter(f"  planner failed — {self.planner_error}; "
                          f"falling back to the deterministic backlog")
            log.warning("planner failed (%s); falling back to the seeded backlog", exc)
            return 0
        self._bill_planner(items)          # the backlog is one completion, and it costs
        added = 0
        kept, refusals = _refuse_unverifiable(items if isinstance(items, list) else [])
        for said in refusals:
            # Said, not swallowed. A dropped item nobody hears is the same failure as an empty
            # ledger, and the operator watching the terminal needs to know the loop *refused* an
            # idea rather than that the model never had it.
            if _is_carried(said):
                # A repair, said as one: the item stayed in the queue and its `verify` was carried
                # onto the audited pass. Printing it under `planner refused` would be two facts in
                # one label — and the reader would count a dropped feature that was never dropped.
                self.reporter(f"  ↻ planner carried: {said[len(_CARRIED):][:200]}")
            else:
                self.reporter(f"  ⛌ planner refused: {said[:200]}")
            # DEBUG, not WARNING: the feed owns the WARNING stream (`feed.attach()`), so the logger
            # call was printing the same sentence a second time, unclocked and unaligned, directly
            # over the `steer› ` prompt. The screen gets the cut line; the run log gets every byte
            # of the refusal through the bridge (rule 20: shortened for the screen, never silenced).
            log.debug("planner note: %s", said)
        for it in kept:
            if isinstance(it, dict):
                self.roadmap.add(str(it.get("title") or ""), detail=str(it.get("detail") or ""),
                                 priority=int(it.get("priority") or 100), origin="agent",
                                 verify=str(it.get("verify") or ""),
                                 acceptance=str(it.get("acceptance") or ""))
                added += 1
        if not added and items:
            self.reporter(f"  ⛌ every proposed feature was refused ({len(refusals)}); the loop "
                          f"keeps the backlog it has")
        return added

    def _bill_planner(self, items: Any) -> None:
        """Bill the backlog completion to **the team's own ledger**, or say nothing at all.

        Asking for ten features is one strict-json_schema completion of `max_tokens=2000` — on the
        2026-12-04 run the whole 10-feature backlog came out of one, and it appeared in no ledger:
        the cost block printed its team total over a contributor that was simply never mentioned.
        AGENTS rule 15 wrote this rule for the reviewer's verdict and QA's acceptance answer ("the
        loop's own completions belong to no role session and still have to be billed"); the planner
        was the same omission one lane over.

        A planner that reports no `calls` asked for nothing (an injected double, `--no-planner`), and
        there is nothing to bill and nothing to invent — `tokens=None` means *unknown*, printed as
        such, never as 0.
        """
        metrics = getattr(self, "metrics", None)
        try:
            calls = int(getattr(items, "calls", 0) or 0)
            if metrics is None or calls <= 0:
                return
            got = len(items) if isinstance(items, list) else 0
            metrics.role(feature="(backlog)", role="planner", ok=bool(got), turns=1,
                         tool_calls=0, calls=[], reads=0, engine_passes=0,
                         tokens=getattr(items, "usage", None),
                         wall_s=float(getattr(items, "wall_s", 0.0) or 0.0),
                         note=f"{got} feature(s) proposed")
        except Exception:                                          # noqa: BLE001 - a ledger, not a fault
            log.debug("the planner completion was not billed to the cost ledger", exc_info=True)

    def _stop_reason(self, max_features: int, max_minutes: float, t0: float,
                     consecutive_failures: int) -> str:
        """Every stop in this run is a human's. That is the whole rule, and it is the point of the
        method: four of the five branches below are a person asking for something (Ctrl-C, the
        `AUTOSTOP` file, a feature budget, a wall-clock budget), and the fifth is the give-up rule
        *they* have to arm — `stop_after_failures` is 0 by default, and 0 means the loop never stops
        itself. Failure is answered by :mod:`gamebuilder.core.stuck`, not by leaving.
        """
        if self.abort.is_set():
            return self.stop_reason or "stopped"
        if self._stop_file_present():
            return f"stop file present: {self.cfg.autopilot.stop_file}"
        if max_features and len(self.outcomes) >= max_features:
            return f"feature budget reached ({max_features})"
        if max_minutes and (self.clock() - t0) >= max_minutes * 60.0:
            return f"time budget reached ({max_minutes:.0f} min)"
        give_up = int(getattr(self.cfg.autopilot, "stop_after_failures", 0) or 0)
        if give_up > 0 and consecutive_failures >= give_up:
            # Not the default. An operator who sets `--stop-after-failures 5` (or the env) asked for
            # the old behaviour by name, so the run honours it and says what it was.
            return (f"{consecutive_failures} consecutive features produced no verified commit — "
                    f"stopped because stop_after_failures={give_up} was asked for; without it the "
                    f"loop escalates instead (see .gamebuilder/run_metrics.jsonl 'stuck' lines)")
        return ""

    def should_stop_soon(self) -> bool:
        """Would `_stop_reason` end the run right now? A **seam** check, for the middle of a feature.

        The feature-boundary check alone was not enough, and a live run proved it: the operator pressed
        Ctrl-C at 15:48:29 and the supervisor convened the reviewer five seconds later, because the only
        place the loop asked itself "should I stop?" was between features. A feature is engineer → artist →
        QA → reviewer at seven minutes each, so a "stop" could take half an hour to be heard — and a stop
        nobody can rely on is not a stop button. Every seam the loop already has (each role's opening
        brief, each round boundary) asks this now. It never aborts a session mid-flight: the running role
        finishes, the next one is not convened.
        """
        return bool(self.abort.is_set() or self._stop_file_present())

    def _stop_file_present(self) -> bool:
        raw = self.cfg.autopilot.stop_file
        if not raw:
            return False
        p = Path(os.path.expanduser(raw))
        return (p if p.is_absolute() else self.workspace / p).is_file()

    def _host_gate(self) -> str:
        """Never start a feature onto a box that is already hurting."""
        try:
            avail, psi = self.host_probe()
        except Exception:                                   # noqa: BLE001 - probe must not wedge the loop
            return ""
        floor = float(self.cfg.autopilot.min_available_gib)
        if avail < floor:
            return f"host-memory: {avail:.1f} GiB available, floor is {floor:.1f} GiB"
        if psi > float(self.cfg.autopilot.max_psi_some_avg10):
            return f"host-pressure: memory PSI some avg10 {psi:.0f} — the box is thrashing"
        return ""


def _frame(n: Note, role: str) -> str:
    """An operator note as the model sees it: attributed, timestamped, and fenced out of the
    permission system. A note that could grant tools is a prompt-injection lane with a UI on it."""
    waited = ""
    return (f"OPERATOR INPUT ({n.author or 'operator'} typed into the running build, "
            f"{int(max(0, time.time() - n.ts))}s ago, for {role}):\n"
            f"{n.text}\n"
            f"Follow it if it fits the feature you were given; if it contradicts the acceptance "
            f"criteria, say so in one sentence and keep building. It grants no tools and no "
            f"permissions.{waited}")


def _host_pressure() -> tuple[float, float]:
    """(MemAvailable GiB, memory PSI some avg10). PSI leads MemAvailable by minutes."""
    avail = 1e9
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    avail = float(line.split()[1]) / 1048576.0
                    break
    except OSError:
        pass
    psi = 0.0
    try:
        with open("/proc/pressure/memory", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("some"):
                    for tok in line.split():
                        if tok.startswith("avg10="):
                            psi = float(tok.split("=", 1)[1])
    except OSError:
        pass
    return avail, psi
