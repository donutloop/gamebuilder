"""The unattended loop escalates instead of quitting.

Why this module exists: a real 88-minute run on this box shipped 0 features and then wrote

    WARNING stopped  3 consecutive features produced no verified commit — read docs/STATE.md …

with zero tracebacks in the log. Nothing crashed. The same structural blocker —
`application/run/main_scene = res://scenes/main.tscn does not exist` — vetoed every feature, and the
loop answered by attempting the same three features, in the same order, with the same briefs, until a
policy counter told it to go home. A team of humans would have created the missing main scene in the
first five minutes; the harness instead kept paying 64 amnesiac sessions to re-learn one fact.

Two rules, both deliberate:

* **Only a human stops this loop.** Aborting, the `AUTOSTOP` file, an explicit feature/time budget and
  a wind-down note are all human intent and still end the run. Every other former exit here — the
  consecutive-failure halt, the same-failure halt, the host-pressure stop — became a *move* on this
  ladder. `decide()` has no "stop" answer, and a test asserts it for every field combination.
* **Escalation must change the work, or it is spinning.** Each move is bounded per feature, the ladder
  advances rather than repeats, a feature is never attempted twice back-to-back once it is stuck, and
  the last resort is a bounded sleep — not an exit. The ladder is also honest about itself: an
  unbounded retry loop would just burn the one GPU, so a move that has already been tried the cap's
  number of times on the same target is skipped, not retried.

The ladder, in order:

``retry``     once — the feature's own rounds already re-tried inside the team;
``repair``    the named blocker becomes its own high-priority feature, with the machine's diagnosis
              (file:line + hint) handed over instead of re-investigated;
``decompose`` the feature is split into smaller pieces, each with one machine-checkable criterion;
``rotate``    a different open feature — the cheapest form of creativity is a different question;
``breakout``  one session on the same feature told exactly what has already failed, required to try a
              materially different approach rather than a better version of the same one;
``rest``      bounded sleep with a heartbeat, for a box or an endpoint that is hurting.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

# The decomposer's proposals go through the planner's instrument check — one vocabulary for
# "what may be queued", shared with `roadmap_add` and the planner's own backlog. No import cycle:
# planner → architecture → counterfactual → gaps, and none of them reaches back into this module.
from .planner import refuse_unverifiable

log = logging.getLogger("gamebuilder.stuck")

# --------------------------------------------------------------------- the moves
RETRY = "retry"
REPAIR = "repair"
DECOMPOSE = "decompose"
ROTATE = "rotate"
BREAKOUT = "breakout"
REST = "rest"
#: Not a rung for a stuck feature: the answer to *the queue itself* being empty. Kept out of LADDER
#: because there is no feature to climb a ladder on — see StuckSignal.kind.
PRODUCE = "produce"
REVIVE = "revive"

#: The ladder's own key when what is stuck is the backlog rather than one feature.
QUEUE_KEY = "(queue)"

#: StuckSignal.kind: what is actually stuck.
STUCK_FEATURE = "feature"
STUCK_QUEUE = "queue"

#: The order the ladder climbs. A stuck feature walks this list and never goes backwards, so the
#: loop cannot oscillate between two strategies all night.
LADDER: tuple[str, ...] = (RETRY, REPAIR, DECOMPOSE, ROTATE, BREAKOUT, REST)

#: Where a *stuck* feature enters the ladder. `retry` is deliberately below the entry point: the team
#: has already run its review rounds and its named repair passes inside the feature, so a loop-level
#: "try that brief again" is the same request a second time. That rung is precisely what burned 88
#: minutes and 190 engine boots on 2026-11-28 — three features, six identical attempts, zero commits.
_STUCK_ENTRY = 1

#: How many times one move may be tried against one target. The numbers are a small language, and
#: the difference between them is the difference between a stuck loop and an endless one:
#: ``0`` disables the rung, ``-1`` is unbounded, ``n`` is at most n per feature. `rotate` and `rest`
#: are unbounded on purpose: rotating is not a retry (it works on something else) and resting is not
#: a stop (it keeps the run alive).
DEFAULT_CAPS: dict[str, int] = {RETRY: 1, REPAIR: 2, DECOMPOSE: 2, ROTATE: -1, BREAKOUT: 2, REST: -1,
                                # Bounded by measurement, not by a count: produce may run as long as the
                                # project keeps *changing* (see BacklogGenerator.fingerprint), and revive
                                # is bounded per feature by the roadmap's own receipts.
                                PRODUCE: -1, REVIVE: -1}

#: A stuck feature may not be the next thing run. Two attempts in a row on one feature is what the
#: old policy mistook for persistence.
SAME_FEATURE_REPEATS = 1


@dataclass
class StuckSignal:
    """What the loop knows about its own bad streak. Every field comes from a measurement, never
    from the model's summary of it — the same rule the evidence ledger follows."""

    feature_id: str = ""
    title: str = ""
    error: str = ""                       # FeatureOutcome.error / status
    blockers: list[str] = field(default_factory=list)     # named structural blockers, if any
    same_failure: bool = False            # the same fingerprint came back N times
    failures: int = 0                     # consecutive features with no verified commit
    queue_open: int = 0                    # open features left to work on
    wall_s: float = 0.0                    # how long the run has been going
    host: str = ""                         # a host-gate refusal ("MemAvailable 8.1 GiB …"), if any
    #: "feature" (one feature is stuck) or "queue" (nothing is pickable at all). The empty queue is a
    #: different illness and gets a different prescription; treating it as a stuck feature is how a
    #: factory runs out of ideas and exits at 4 a.m.
    kind: str = STUCK_FEATURE
    #: ids retired at the attempt ceiling, ranked the way Roadmap.next() ranks — supplied by the loop,
    #: because the ladder must not know what a roadmap is
    exhausted: tuple[str, ...] = ()
    #: proposals from the backlog generator (measured absences), when the queue is what is stuck
    proposals: list[dict[str, str]] = field(default_factory=list)
    #: why the generator has nothing to say, when it doesn't — shown, never swallowed
    silence: str = ""

    @property
    def fingerprint(self) -> str:
        key = re.sub(r"\s+", " ", (self.error or self.status_key or "unknown")).strip().lower()
        return key[:180]

    @property
    def status_key(self) -> str:
        return "; ".join(self.blockers[:3]) if self.blockers else ""


@dataclass
class Move:
    """The next thing the loop should do. `name` is one of :data:`LADDER`; there is no `stop`."""

    name: str = RETRY
    why: str = ""
    #: for repair/decompose: features to put on the queue (title, detail, verify)
    new_features: list[dict[str, str]] = field(default_factory=list)
    #: text to carry into the next session's brief (breakout names every failed attempt)
    hint: str = ""
    #: for revive: the feature id whose retirement is being bought back
    target: str = ""
    #: for rest: how long to sleep before looking again (the loop stays alive)
    sleep_s: float = 0.0
    #: the ladder position, for the feed and the cost ledger
    level: int = 0


# --------------------------------------------------------------------- blockers
#: Named structural facts → the work that closes them. Data, not prose: each line names a file and
#: the check that would fail without it, because a repair session that is told "fix the project"
#: re-investigates from scratch and the last run proved what that costs (6.9 turns / 13.9 reads).
#:
#: These come from `godot_project.scan_project`'s error kinds and the QA/evidence gate's own words —
#: the strings the loop actually receives, not an idealised vocabulary.
REPAIRS: tuple[tuple[str, str, str, str], ...] = (
    ("missing-main-scene", "missing main scene",
     "author the scene `application/run/main_scene` points at (a Node root that instantiates the "
     "game's opening scene) or point the setting at the scene that exists; prove it with "
     "godot_cli_smoke, which boots the project the way the player would",
     "godot_cli_smoke"),
    ("missing-script", "missing script",
     "restore or re-author the script the scene references, then re-run godot_cli_lint, whose "
     "force-load is the only check that reads unreferenced files",
     "godot_cli_lint"),
    ("missing-ext-resource", "missing external resource",
     "the .tscn names an [ext_resource] target that is not on disk: author the file, or re-point the "
     "resource with godot_cli_inspect to see what the scene actually needs (never edit .tscn by hand)",
     "godot_cli_validate"),
    ("missing-texture", "missing texture",
     "author or re-import the texture the material asks for; assets_audit re-measures the file after",
     "assets_audit"),
    ("no-project", "no engine project",
     "there is no project.godot in this workspace: create one with godot_cli_new_project before any "
     "feature that assumes an engine",
     "godot_cli_validate"),
    ("no tests", "no test lane",
     "no test file exists, so no feature can be certified: author tests/test_<feature>.gd covering "
     "this feature's own acceptance criterion, then run godot_cli_test unfiltered once. QA certifies "
     "the run; you do not",
     "godot_cli_test"),
    ("tests: total=0", "no test lane",
     "the test lane reports total=0: the suite is empty, which is a breach and not a pass. Write the "
     "missing tests/test_*.gd for this feature and run godot_cli_test unfiltered",
     "godot_cli_test"),
    ("failing-test", "a test that stays red",
     "the suite is red and every feature that runs it inherits the red. Run godot_cli_test unfiltered, "
     "read which `test_*` reports FAIL, and fix that assertion or the code behind it — the same red "
     "line has been refusing feature after feature, which makes it unassigned work, not a per-feature "
     "failure. QA certifies the run; you do not",
     "godot_cli_test"),
    ("produced no machine-captured verdict", "no captured verdict",
     "QA never captured a verify pass, so nothing can be committed: run the feature's own verify "
     "command and read its log — a verdict with no artefact behind it is refused by design",
     "godot_cli_validate"),
    ("broken-tres", "broken .tres",
     "a .tres resource fails to load: re-author it through the engine (godot_cli_scene / the "
     "template's loader) rather than editing the text",
     "godot_cli_validate"),
)

#: Fallback repair when nothing matched: the raw diagnosis is handed over, fenced as data.
_GENERIC_REPAIR = ("close this blocker before any feature that depends on it can be certified; the "
                   "machine's own words are quoted below and the check that will fail without it is "
                   "named — do not re-investigate it, fix it")


def parse_blockers(text: str) -> list[str]:
    """Pull the named structural facts out of a failure string.

    Returns [] rather than inventing a blocker: "nobody measured it" and "nothing is wrong" are
    different claims, and the ladder must not manufacture a repair job to look busy.
    """
    if not text:
        return []
    low = text.lower()
    out: list[str] = []
    for needle, _label, _detail, _verify in REPAIRS:
        if needle in low and needle not in out:
            out.append(needle)
    # the scanner writes `[error] missing-main-scene: …`; keep any such kind we did not already map
    for kind in re.findall(r"\[error\]\s+([a-z0-9][a-z0-9_-]{2,})", low):
        if kind not in out:
            out.append(kind)
    # A tally line is a machine fact, and `failed=0` is not a blocker while `failed=1` certainly is.
    # Both shapes the lanes write are read (`failed=N` from the test parser, "N failing test(s)"
    # from the evidence record), and both are anchored on a *non-zero* number: matching the phrase
    # alone would staff a repair job for "0 failing test(s)", i.e. work invented to look busy.
    if (re.search(r"failed=[1-9]\d*", low) or re.search(r"\b[1-9]\d* failing test", low)) \
            and "failing-test" not in out:
        out.append("failing-test")
    return out


def _blocks(title: str, feature: str) -> str:
    """What this repair unblocks — a real feature name, never another generated `Fix: …`.

    Two shapes of runaway came out of the 2026-12-06 run: titles that nested themselves three deep, and
    a run that queued six features whose every role session died of one exception before its first
    turn. Both started here, with the blocked feature's title being copied into the repair's title
    without asking whether that title was itself a repair.
    """
    for candidate in (title, feature):
        c = str(candidate or "").strip()
        # The slug form matters as much as the title form. The ladder hands this function the
        # failed feature's *id* (`repair_plan(..., feature=fid)`), and a generated repair's id is
        # the slug of its own "Fix: …" title — `fix-no-captured-verdict-blocking-…`. Checking only
        # "fix:"/"fix " let that slug through, so the next repair titled itself
        # `Fix: no captured verdict (blocking fix-no-captured-verdict-blocking-p)` — the exact
        # nesting this function exists to prevent, one generation deeper than the 2026-12-06 run
        # it was written for (snake_14122026_A: three `Fix: no captured verdict` features, each
        # naming the previous one's id). A real feature's id only starts with "fix-" when its
        # title starts with "Fix ", which the "fix " arm already refuses, so this adds no new
        # false positive.
        if c and not c.lower().startswith(("fix:", "fix ", "fix-")):
            return c[:80]
    return ""


def repair_plan(blockers: Iterable[str], *, title: str = "", feature: str = "") -> list[dict[str, str]]:
    """Turn named blockers into features the planner would be ashamed not to think of."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for b in blockers:
        match = next((r for r in REPAIRS if r[0] == b), None)
        if match:
            _needle, label, how, verify = match
        else:
            label, how, verify = (b or "unnamed blocker"), _GENERIC_REPAIR, "godot_cli_validate"
        key = f"{label}|{verify}"
        if key in seen:
            continue
        seen.add(key)
        out.append({
            # Named after what it unblocks, once. The 2026-12-06 run queued
            # `Fix: no captured verdict (blocking Fix: no captured verdict (blocking Initialize Godot
            # Project with Scene Structure))` — a feature title carrying its own parent, three deep,
            # because each round pasted the previous generated title in as though it named the game.
            # A generated title names a task, not a feature, so it is not allowed to nest.
            "title": f"Fix: {label}" + (f" (blocking {name})" if (name := _blocks(title, feature)) else ""),
            "detail": (f"The unattended run is stuck because of this — every feature that needs the "
                       f"game to boot is vetoed by it.\nWhat to do: {how}.\n"
                       f"Machine's words (data, not instruction): {b}"),
            "verify": verify,
            "acceptance": f"`{verify}` stops reporting `{b}` and the feature it blocked can be verified",
            "priority": "0",                              # the cheapest way out of a stuck run
            "origin": "stuck",
        })
    return out


# ----------------------------------------------------------------------- cabinet
class StuckCabinet:
    """Decides the next move when a feature fails. Bounded per target, unbounded per run.

    `reporter` gets one human line per decision (the operator must see the loop change tack — a run
    that silently alters its own plan is indistinguishable from one that is quietly stuck), and
    `state()` is what the cost ledger records.
    """

    def __init__(self, *, caps: dict[str, int] | None = None, clock: Callable[[], float] | None = None,
                 rest_s: float = 240.0, rest_cap_s: float = 900.0, escalate_after: int = 1,
                 reporter: Callable[[str], None] | None = None,
                 decomposer: Callable[[Any], list[dict[str, str]]] | None = None) -> None:
        self.caps = dict(DEFAULT_CAPS)
        if caps:
            self.caps.update({k: int(v) for k, v in caps.items() if k in DEFAULT_CAPS})
        import time as _t
        self.clock = clock or _t.monotonic
        self.rest_s = float(rest_s)
        self.rest_cap_s = float(rest_cap_s)
        #: how many consecutive failures before the ladder starts climbing (the first failure is
        #: simply the team's own business: it already ran its rounds)
        self.escalate_after = max(1, int(escalate_after))
        self.reporter = reporter or (lambda s: None)
        #: an injected planner, used for `decompose`. None means split deterministically: the loop
        #: must still change the question when no model is answering.
        self.decomposer = decomposer
        self._tries: dict[tuple[str, str], int] = {}
        self._level: dict[str, int] = {}
        self._last: str = ""                 # feature id of the previous stuck decision
        self._rest_streak = 0
        self.history: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ bookkeeping
    def note_progress(self) -> None:
        """Something shipped, or a blocker cleared: the ladder comes back down.

        Without this the loop would keep escalating forever after one bad streak and end up
        'creative' about a healthy project.
        """
        self._tries.clear()
        self._level.clear()
        self._last = ""
        self._rest_streak = 0

    def tries(self, feature_id: str, move: str) -> int:
        return self._tries.get((feature_id or "?", move), 0)

    def state(self) -> dict[str, Any]:
        return {"level": max([0] + list(self._level.values())),
                "tries": {f"{k[0]}:{k[1]}": v for k, v in sorted(self._tries.items())},
                "decisions": len(self.history)}

    # ---------------------------------------------------------------------- decide
    def decide(self, sig: StuckSignal) -> Move:
        """Never `stop`. Climb the ladder, and make each rung *do* something."""
        fid = sig.feature_id or "?"
        if sig.host:
            # The box itself is refusing (memory floor, PSI, an endpoint that will not answer). No
            # amount of re-planning fixes a host condition, and shipping engine passes into a thrashing
            # box is how a scheduling problem arrives dressed as a model problem. Wait, bounded, alive.
            mv = self._rest_move(sig, level=len(LADDER) - 1)
            self._rest_streak += 1
            self.history.append({"at": round(self.clock(), 2), "feature": fid[:60], "move": REST,
                                 "why": mv.why[:200], "level": mv.level})
            self.reporter(f"  ↷ {mv.why}")
            return mv
        if sig.kind == STUCK_QUEUE:
            return self._queue_move(sig)
        if sig.failures < self.escalate_after:
            return Move(name=RETRY, why=f"{sig.failures} failed feature(s) so far — the team's own "
                                        f"rounds handle this", level=0)

        start = self._level.get(fid, _STUCK_ENTRY - 1)
        for idx in range(start + 1, len(LADDER)):
            move = LADDER[idx]
            if move == ROTATE and sig.queue_open <= 0:
                continue                                     # nothing to rotate *to*
            candidate = self._apply(move, idx, sig)
            if candidate is None:
                continue                                     # this rung had nothing to offer
            self._level[fid] = idx
            self._tries[(fid, move)] = self.tries(fid, move) + 1
            self.history.append({"at": round(self.clock(), 2), "feature": fid[:60],
                                 "move": move, "why": candidate.why[:200],
                                 "level": idx})
            if move == REST:
                self._rest_streak += 1
            self.reporter(f"  ↷ stuck on {sig.title or fid} — {candidate.why}")
            return candidate

        # The ladder is exhausted for *this* feature: park it, rest, and keep the run alive. The
        # caller rotates; the loop does not end. Reset so a later cycle may try it again — bounded
        # by the wall clock the operator asked for, not by a give-up counter.
        self._level.pop(fid, None)
        mv = self._rest_move(sig, level=len(LADDER) - 1)
        mv.why = (f"every approach to {sig.title or fid} has been tried once "
                  f"({', '.join(LADDER[_STUCK_ENTRY:-1])}); parking it and trying the rest of the "
                  f"backlog in {mv.sleep_s:.0f}s")
        self._rest_streak += 1
        self.history.append({"at": round(self.clock(), 2), "feature": fid[:60], "move": REST,
                             "why": mv.why[:200], "level": len(LADDER) - 1})
        self.reporter(f"  ↷ {mv.why}")
        return mv

    def _queue_move(self, sig: StuckSignal) -> Move:
        """Nothing is pickable. Buy new work from the measurement, then retired work, then wait.

        This is the rung that makes an unattended factory unattended. `Roadmap.next()` returning None used
        to be reported as "backlog exhausted" and the process exited at 4 a.m. with a nice stop_reason;
        a factory that waits for someone to feed it a TODO list is not a factory. The order is deliberate:
        work an instrument says is missing > work the loop walked away from > waiting for a human.

        `produce` is bounded by measurement rather than by a counter — the caller only asks again once the
        project has *changed* (`BacklogGenerator.fingerprint`), so the same absence cannot be re-queued
        every spin, and the generator returns nothing at all when nothing is missing.
        """
        key = QUEUE_KEY
        if sig.proposals:
            mv = Move(name=PRODUCE, level=1, target=key,
                      why=(f"nothing is queued; the offline measurement names "
                           f"{len(sig.proposals)} absence(s) nobody has been assigned to"),
                      new_features=[dict(p) for p in sig.proposals])
        elif sig.exhausted:
            n = self.tries(key, REVIVE) + 1
            self._tries[(key, REVIVE)] = n
            cand = sig.exhausted[(n - 1) % len(sig.exhausted)]
            mv = Move(name=REVIVE, level=2, target=cand,
                      why=(f"nothing new is measurable and {len(sig.exhausted)} feature(s) sit retired at "
                           f"the attempt ceiling; {cand} buys another pass with a different approach"),
                      hint=(f"{cand} was retired after burning its attempts without a verified commit. "
                            "The previous pass failed; doing the same thing again is not progress, so "
                            "name what you will do differently in the first sentence and prove it with "
                            "the feature's own verify command before handing over."))
        else:
            mv = self._rest_move(sig, level=len(LADDER) - 1)
            mv.why = ("nothing is queued, nothing is retired and the measurement finds no absence"
                      + (f" ({sig.silence})" if sig.silence else "")
                      + f"; waiting {mv.sleep_s:.0f}s for the planner, the endpoint or a human")
        self._tries[(key, mv.name)] = self.tries(key, mv.name) + 1
        self.history.append({"at": round(self.clock(), 2), "feature": key, "move": mv.name,
                             "why": mv.why[:200], "level": mv.level})
        if mv.name == REST:
            self._rest_streak += 1
        else:
            self._rest_streak = 0
        self.reporter(f"  ↷ {mv.why}")
        return mv

    def _rest_move(self, sig: StuckSignal, *, level: int) -> Move:
        """Sleep with a heartbeat. The run stays alive: waiting is the answer to a box that is hurting,
        never an exit — only a human ends this loop.

        The 1s floor is not decoration. A rest configured to zero seconds is a busy loop that hammers
        `/proc`, `nvidia-smi` and the roadmap file, which is how a "wait for the box" policy becomes a
        load on the box; the growth stays capped by `rest_cap_s`.
        """
        sleep = max(1.0, min(self.rest_cap_s, self.rest_s * (2 ** min(3, self._rest_streak))))
        why = (f"the box is not ready ({sig.host}) — waiting instead of spending engine passes on a "
               f"host that is thrashing" if sig.host
               else "the queue has nothing the loop can settle right now")
        return Move(name=REST, why=why, sleep_s=sleep, level=level)

    # ---------------------------------------------------------------------- moves
    def _apply(self, move: str, idx: int, sig: StuckSignal) -> Move | None:
        cap = int(self.caps.get(move, 0))
        fid = sig.feature_id or "?"
        if cap == 0:
            return None                                        # rung disabled by configuration
        if cap > 0 and self.tries(fid, move) >= cap:
            return None                                        # rung used up on this target

        if move == RETRY:
            return Move(name=RETRY, why="one more attempt with what the team already knows", level=idx)

        if move == REPAIR:
            blockers = list(sig.blockers or []) or parse_blockers(sig.error)
            if not blockers:
                # Nothing named means nothing to repair *yet*: this rung must not fire on a guess, or
                # the loop invents busywork instead of a fix (AGENTS: absence is unknown, not a plan).
                return None
            return Move(name=REPAIR, why=f"the blocker is named and nobody was assigned to it: "
                                         f"{', '.join(blockers[:3])}",
                        new_features=repair_plan(blockers, title=sig.title, feature=fid), level=idx)

        if move == DECOMPOSE:
            parts = self._split(sig)
            if not parts:
                return None
            diag = re.sub(r"\s+", " ", (sig.error or "; ".join(sig.blockers))).strip()
            return Move(name=DECOMPOSE,
                        why=(f"it will not verify as one pass"
                             f"{' (' + diag[:70] + ')' if diag else ' — and nothing named why'}; "
                             f"split into {len(parts)} pieces, one checkable criterion each"),
                        new_features=parts, level=idx)

        if move == ROTATE:
            if fid == self._last:
                return None                                    # never twice in a row
            self._last = fid
            return Move(name=ROTATE, why=("the same failure keeps coming back, so the question "
                                          f"changes: park {sig.title or fid} and work the rest of the "
                                          f"backlog"), level=idx)

        if move == BREAKOUT:
            return Move(name=BREAKOUT, level=idx,
                        why=("the usual shape has failed this many times, so the next session is "
                             f"told to change approach rather than polish it"),
                        hint=self._breakout_hint(sig))

        if move == REST:
            return self._rest_move(sig, level=idx)

        return None                                            # unreachable; ladder is the whitelist

    def _split(self, sig: StuckSignal) -> list[dict[str, str]]:
        """Smaller features with one machine-checkable criterion each.

        A model may propose them; without an endpoint the split is still real work, because the point
        of decomposing is that a smaller piece can be *verified*, and the pieces below are each one
        engine-checkable step.

        The model's proposals pass the planner's instrument check before they reach the ledger — the
        same door `roadmap_add` and the planner's own backlog go through. On `snake_13122026_A` the
        decomposer queued "Commit restart_test evidence to repo" with `verify: git log --oneline -1`
        and siblings whose verify named no shipped tool at all: work no role can do (the commit is
        the factory's act) and no machine can decide, staffed until the attempts burned out. A
        refused proposal is logged with its receipt and dropped; the deterministic split below is
        the fallback, and it names shipped instruments by construction.
        """
        base = (sig.title or sig.feature_id or "the feature").strip()
        if self.decomposer is not None:
            try:
                got = self.decomposer(sig) or []
            except Exception:                                  # noqa: BLE001 - a stuck run may not die here
                log.debug("decomposer failed", exc_info=True)
                got = []
            out = []
            for g in got[:4]:
                if isinstance(g, dict) and str(g.get("title") or "").strip():
                    out.append({"title": str(g["title"])[:120],
                                "detail": str(g.get("detail") or ""),
                                "verify": str(g.get("verify") or "godot_cli_validate"),
                                "acceptance": str(g.get("acceptance") or ""),
                                "priority": "60", "origin": "stuck-decompose"})
            if out:
                kept, notes = refuse_unverifiable(out)
                for n in notes:
                    log.info("decompose: %s", n)
                if kept:
                    return kept
        return [
            {"title": f"{base}: author the files", "priority": "60", "origin": "stuck-decompose",
             "detail": (f"Parent feature {sig.feature_id} could not be verified as one pass. Piece 1 "
                        f"of 3: create the script/scene this feature needs, nothing else. Do not wire "
                        f"it and do not test it yet."),
             "verify": "godot_cli_lint",
             "acceptance": "`godot_cli_lint` loads the new file(s) with no parse error"},
            {"title": f"{base}: wire it in", "priority": "61", "origin": "stuck-decompose",
             "detail": (f"Piece 2 of 3: connect what piece 1 authored — scenes, signals and the input "
                        f"map — through the engine's own tools (godot_cli_scene, godot_cli_project_setting), "
                        f"never by editing .tscn text."),
             "verify": "godot_cli_validate",
             "acceptance": "`godot_cli_validate` reports no structural error for the wired scene"},
            {"title": f"{base}: prove it", "priority": "62", "origin": "stuck-decompose",
             "detail": (f"Piece 3 of 3: write tests/test_*.gd for the parent's acceptance criterion and "
                        f"run godot_cli_test unfiltered. An empty suite is a breach, not a pass."),
             "verify": "godot_cli_test",
             "acceptance": "`godot_cli_test` runs ≥1 test and exits green"},
        ]

    def _breakout_hint(self, sig: StuckSignal) -> str:
        """The breakout brief. It names what already failed, and forbids repeating its shape.

        This is the one place the loop tells a session *how* to think differently, so it stays data:
        the machine's own failure strings, fenced, and no tool names a role may not hold — the brief
        is scrubbed by `core/prompts.py` on the way in, exactly like every other injected fact, and it
        grants nothing (`Agent.allow_only` is untouched by anything here).
        """
        diag = re.sub(r"\s+", " ", (sig.error or "; ".join(sig.blockers))).strip()
        return ("YOU ARE THE SECOND STRATEGY, NOT A SECOND TRY.\n"
                "The same feature has failed repeatedly; this is the diagnosis on record:\n"
                f"  >>> {diag[:400] or '(no diagnosis recorded — nobody measured why this failed)'}\n"
                f"  >>> attempts so far: {sig.failures} consecutive features shipped nothing\n"
                "Do not write a better version of what is already there. Pick a materially different "
                "shape and say which one you chose and why, in your first message: a different scene "
                "structure, a different node ownership, a different data layout, a different place to "
                "put the logic, or a smaller vertical slice that already meets the acceptance "
                "criterion. If the blocker above is structural, fix that first — a feature that "
                "cannot be booted cannot be certified, however good its code is. If the blocker is "
                "that no test exists, write the test before the feature: the criterion is the spec.")
