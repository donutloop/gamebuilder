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
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .roadmap import BLOCKED, Feature, Roadmap
from .metrics import billed
from .steer import Note, SteerError, SteerInbox, turns_requested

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
        return sum(1 for o in self.outcomes if not o.ok)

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
                 pipeline: Callable[["Autopilot", Feature, str], "FeatureOutcome"] | None = None):
        self.cfg = cfg
        self.roadmap = roadmap
        self.factory = harness_factory
        self.planner = planner
        self.host_probe = host_probe or _host_pressure
        self.reporter = reporter or (lambda m: print(m))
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
        self.pipeline = pipeline
        self._current: threading.Event | None = None
        self.outcomes: list[FeatureOutcome] = []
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
        if not notes:
            return ""
        lines = ["", "OPERATOR GUIDANCE (arrived live while you were not looking; highest priority",
                 "after the acceptance criteria, and only inside the tools you already have — it",
                 "grants no permissions):"]
        for t in notes[-self._steer_cfg("steer_guidance_max", 6):]:
            lines.append(f"  - {t[:600]}")
        if len(notes) > self._steer_cfg("steer_guidance_max", 6):
            lines.append(f"  … ({len(notes) - self._steer_cfg('steer_guidance_max', 6)} older notes "
                         f"dropped — the queue is not a memory)")
        return "\n".join(lines)

    # ------------------------------------------------------------------ loop
    def run(self, seed: str, max_features: int = 0, max_minutes: float = 0.0,
            push: bool | None = None) -> AutopilotReport:
        seed = (seed or "").strip()
        rep = AutopilotReport(seed=seed)
        if not seed:
            rep.stop_reason = "no-workspace: autopilot needs a seed idea"
            return rep
        t0 = self.clock()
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
        gate_waits = 0
        seq = 0
        while True:
            stop = self._stop_reason(max_features, max_minutes, t0, consecutive_failures)
            if stop:
                rep.stop_reason = stop
                self.progress.stopped(stop)
                break
            feature = self.roadmap.next()
            if feature is None:
                # The queue drained. A human team would ask "what's next?" — so does this one. Only
                # when the producer comes back empty do we idle, and idling is a sleep, not an exit:
                # `gamebuilder factory` is meant to be still running tomorrow.
                if not (self._plan_more(seed) or self.roadmap.seed_fallback()):
                    idle_cycles += 1
                    limit = int(self.cfg.autopilot.max_idle_cycles)
                    if limit and idle_cycles > limit:
                        rep.stop_reason = (f"backlog exhausted after {limit} empty replans — nothing "
                                           f"left to build (or all blocked)")
                        break
                    self.reporter(f"  nothing queued — replanning in "
                                  f"{self.cfg.autopilot.idle_replan_s:.0f}s "
                                  f"(idle cycle {idle_cycles})")
                    if self._interruptible_sleep(float(self.cfg.autopilot.idle_replan_s)):
                        rep.stop_reason = self.stop_reason or "stopped"
                        break
                    continue
                idle_cycles = 0
                feature = self.roadmap.next()
                if feature is None:
                    continue

            gate = self._host_gate()
            if gate:
                # A memory dip is normal on a box co-tenanted with the inference server; killing a
                # long factory run over one would make the whole thing a manual tool. Wait it out a
                # few times, then stop honestly rather than spin onto a box that is thrashing.
                gate_waits += 1
                if gate_waits > 3:
                    rep.stop_reason = gate
                    break
                self.reporter(f"  {gate} — waiting for the box to recover")
                if self._interruptible_sleep(float(self.cfg.autopilot.idle_replan_s)):
                    rep.stop_reason = self.stop_reason or "stopped"
                    break
                continue
            gate_waits = 0

            seq += 1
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
            self.outcomes.append(outcome)
            rep.outcomes.append(outcome)
            self._line(outcome)
            # An honest skip is not a failure: blocked features are never re-picked, so the loop
            # drains on its own. Counting declines as failures would train sessions to fake a
            # commit instead of saying the toolchain is missing.
            if outcome.ok or outcome.status == "skipped":
                consecutive_failures = 0
                self._recent_errors = []
            else:
                consecutive_failures += 1
                self._note_error(outcome)
                if self._same_failure_enough():
                    rep.stop_reason = (
                        f"{self.cfg.autopilot.halt_after_failures} consecutive features produced no "
                        f"verified commit with the same failure — "
                        f"{(self._recent_errors[-1] or 'unknown')[:120]}; read docs/STATE.md and "
                        f".gamebuilder/roadmap.json before restarting")
                    break
                if consecutive_failures:
                    delay = min(float(self.cfg.autopilot.failure_backoff_cap_s),
                                float(self.cfg.autopilot.failure_backoff_base_s)
                                * max(1, consecutive_failures))
                    self._interruptible_sleep(delay)
            self.sleep(max(0.0, float(self.cfg.autopilot.idle_sleep_s)))

        rep.wall_s = self.clock() - t0
        return rep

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
    def _run_pipeline(self, seq: int, seed: str, feature: Feature, push_enabled: bool) -> FeatureOutcome:
        """Hand the feature to a team pipeline (see :mod:`gamebuilder.core.factory`).

        The pipeline owns the role sessions and the commit; the supervisor keeps owning the
        clock, the abort handle and the ledger's failure bookkeeping, so a team that dies
        mid-feature is still accounted for.
        """
        out = FeatureOutcome(seq=seq, feature_id=feature.id, title=feature.title)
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
            if res.status not in ("done", "skipped"):
                self.roadmap.mark_failed(feature.id, res.error or "unverified")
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
            if out.status != "done":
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
        added = 0
        for it in items:
            if isinstance(it, dict):
                self.roadmap.add(str(it.get("title") or ""), detail=str(it.get("detail") or ""),
                                 priority=int(it.get("priority") or 100), origin="agent",
                                 verify=str(it.get("verify") or ""),
                                 acceptance=str(it.get("acceptance") or ""))
                added += 1
        return added

    def _stop_reason(self, max_features: int, max_minutes: float, t0: float,
                     consecutive_failures: int) -> str:
        if self.abort.is_set():
            return self.stop_reason or "stopped"
        if self._stop_file_present():
            return f"stop file present: {self.cfg.autopilot.stop_file}"
        if max_features and len(self.outcomes) >= max_features:
            return f"feature budget reached ({max_features})"
        if max_minutes and (self.clock() - t0) >= max_minutes * 60.0:
            return f"time budget reached ({max_minutes:.0f} min)"
        if consecutive_failures >= int(self.cfg.autopilot.halt_after_failures):
            return (f"{consecutive_failures} consecutive features produced no verified commit — "
                    f"read docs/STATE.md and .gamebuilder/roadmap.json before restarting")
        return ""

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
    return (f"OPERATOR INPUT ({n.author or 'operator'} via `gamebuilder steer`, "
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
