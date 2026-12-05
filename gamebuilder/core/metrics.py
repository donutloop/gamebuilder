"""Who paid for a feature, written down where a machine can read it back.

An unattended team is a cost centre with no finance department: five sessions per feature, engine
passes that hold the one GPU seat, an inference server that holds the box. Every optimisation in
`core/factory.py` (skipping a role that had nothing to do, reading the project once instead of five
times, refusing to buy a review for a feature the engine already failed) is a claim about cost, and
a claim about cost that is not recorded is the same kind of fiction the evidence gate exists to
reject. So the factory reports here, append-only, one line per role and one per feature:

* **Per role** — turns, tool calls, how many of those calls were *reading* the project, wall time.
  That last one is the number that tells you whether the shared brief in `core/blackboard.py` is
  earning its keep or just taking up space in the prompt.
* **Per feature** — status, who ran, who was skipped and *why*, the captured exit code, the scorecard,
  the perf numbers, the sha.
* **A perf baseline** — the frame numbers of the last feature that actually shipped. Not a gate:
  fps measured through llvmpipe is noisy enough that a hard regression gate would refuse good work,
  so the loop prints the trend and `TODO.md` keeps the gate honest about the noise floor it has not
  measured yet.

Like the evidence ledger, a torn line is skipped rather than fatal, and nothing in this file is ever
proof of anything: it is instrumentation, and the gates stay where they are.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("gamebuilder.metrics")

METRICS_FILE = "run_metrics.jsonl"

#: read-only calls: a role spending its budget here is rediscovering what the brief already had
OBSERVE_CALLS = frozenset({"fs_ls", "fs_read", "fs_find", "fs_grep", "docs_read", "docs_status",
                           "git_status", "git_diff", "git_log", "memory_status", "roadmap_status",
                           "assets_audit", "art_status", "godot_cli_inspect", "godot_cli_audit",
                           "godot_cli_status", "blender_cli_inspect", "vision_status"})

#: how much worse than the last shipped feature before the trend is worth a line on the screen
REGRESSION_TOLERANCE = 0.25
_PERF = (("fps", "min"), ("frame_ms", "max"), ("draw_calls", "max"))


def call_tally(calls: Any) -> dict[str, int]:
    """Split a session's tool calls into reads / writes / neither — **the one answer** to that question.

    Three places used to answer it their own way, and the 2026-12-04 run printed two of them twenty
    lines apart about the *same session*: the role's close line said
    `ran out of its 700s budget … (24 reads, 2 writes)` (everything that is not a write, so a
    `shell_run`, a `godot_cli_api` and an `adr_status` all counted as reading the project) while the
    team cost block said `14 reads` for that same engineer (this module's `OBSERVE_CALLS`). One
    number, two vocabularies, and an operator cannot tell which is the measurement — the
    two-voices-one-fact bug this repository has now paid for repeatedly (`budget.spend`,
    `metrics.role`, `feed`'s retry line).

    So the counts come from here, and a call that is neither reading nor writing is named as what it
    is rather than being folded into "reads": `26 calls — 14 reads, 2 writes, 10 neither` is a
    sentence an operator can act on, `24 reads` is a guess.

    `writes` is `chips.WRITE_TOOLS` — the same frozenset `core/factory.MUTATING_TOOLS` *is*, so the
    screen, the ledger and the "did this session change the project?" test cannot drift apart. It is
    imported inside the function to keep this module importable without the tool lanes.
    """
    from ..chips import WRITE_TOOLS                      # noqa: PLC0415 - import direction, see above
    names = [str(c or "") for c in (calls or [])]
    writes = sum(1 for c in names if c in WRITE_TOOLS)
    reads = sum(1 for c in names if c in OBSERVE_CALLS)
    return {"reads": reads, "writes": writes,
            "neither": max(0, len(names) - reads - writes), "calls": len(names)}


def call_phrase(calls: Any) -> str:
    """`call_tally` as the sentence every lane prints, so no lane writes its own."""
    t = call_tally(calls)
    return f"{t['calls']} call{'' if t['calls'] == 1 else 's'} — {t['reads']} reads, " \
           f"{t['writes']} writes, {t['neither']} neither"


def billed(res: Any) -> int | None:
    """What the endpoint says one `TurnResult` cost, or `None` when it never said.

    A session that asked the model questions and came back with zero tokens was not free — the server
    sent no usage block. Recording 0 there is how a cost ledger starts telling lies, and this box has
    been bitten by exactly that twice (`budget.spend`, the first `metrics.role`). Both lanes — the team
    and the single-session autopilot — ask through here, so neither can define "unmeasured" as 0 in
    its own words.
    """
    total = (int(getattr(res, "tokens_prompt", 0) or 0)
             + int(getattr(res, "tokens_completion", 0) or 0))
    if not total and int(getattr(res, "turns", 0) or 0) > 0:
        return None
    return total


def add_tokens(total: int | None, *vals: Any) -> int | None:
    """Sum token counts where `None` means *nobody measured it* and wins the argument.

    One unbilled session in a run makes the run's inference figure unknown rather than "the billed
    part". A total that quietly drops the unknown sessions is the confident zero this ledger has
    produced twice before (`budget.spend`, the first `metrics.role`), and a reader cannot tell the
    two apart after the fact.
    """
    if total is None:
        # Once anything in this figure is unmeasured, the sum is unmeasured. Resuming the total from
        # the sessions that *were* billed is precisely the confident zero this helper exists to stop.
        return None
    out: int | None = int(total or 0)
    for v in vals:
        if v is None:
            return None
        out = int(out) + int(v)
    return out


@dataclass
class RunMetrics:
    """The run's cost ledger. Cheap, append-only, and never able to stop a feature."""

    path: Path
    clock: Callable[[], float] = time.time
    enabled: bool = True

    def __post_init__(self) -> None:
        self.path = Path(self.path)

    # ---------------------------------------------------------------- write
    def _append(self, record: dict[str, Any]) -> None:
        if not self.enabled:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # A previous run may have died between a record and its newline; rejoin rather than
            # glue, or the next two features' costs both become unreadable.
            lead = self.path.is_file() and self.path.stat().st_size > 0 \
                and self.path.read_bytes()[-1:] != b"\n"
            with open(self.path, "a", encoding="utf-8") as fh:
                if lead:
                    fh.write("\n")
                fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError as exc:                                # noqa: BLE001 - instrumentation never wins
            log.debug("metrics append failed: %s", exc)

    def stuck(self, *, feature: str = "", move: str = "", why: str = "", level: int = 0,
              sleep_s: float = 0.0, added: int = 0) -> dict[str, Any]:
        """One change of tack by the loop (see :mod:`gamebuilder.core.stuck`).

        The record exists because a run that silently rewrites its own plan is indistinguishable from a
        run that is quietly stuck. Afterwards the operator can ask what it tried, in what order, and
        whether the ladder was ever the thing that got it moving — which is also how a bad escalation
        policy gets *found*, rather than defended. Instrumentation only: nothing reads this to decide.
        """
        rec = {"ev": "stuck", "ts": round(self.clock(), 2), "feature": feature[:120],
               "move": move, "why": (why or "")[:240], "level": int(level),
               "sleep_s": round(float(sleep_s or 0.0), 1), "added": int(added or 0)}
        self._append(rec)
        return rec

    def role(self, *, feature: str = "", role: str = "", ok: bool = True, turns: int = 0,
             tool_calls: int = 0, calls: list[str] | None = None, wall_s: float = 0.0,
             tokens: int | None = 0, reads: int | None = None,
             engine_passes: int | None = None, box_tools: dict[str, int] | None = None,
             note: str = "", boots_from_names: bool = True) -> dict[str, Any]:
        """One session's cost. `calls` are the tool ids it called, so reads are measurable.

        `reads` may be stated outright: an oracle step is one instrument reading the project, and
        counting its call ids against `OBSERVE_CALLS` would answer 0 for something that is nothing
        but a read. Left None, it is derived, which is what a role session wants.

        `engine_passes` is how many times the session took the one GPU seat — the number that says
        what a feature cost the box, since a boot is the expensive serialised thing this host does.
        A role session hands it over *measured* (the agent sampled `safety/gpu.py` around each call);
        left None it is guessed from the call names, and the guess is only trusted for callers with no
        agent to sample — because the guess is what was wrong here: `godot_cli_inspect` is offline and
        `godot_cli_eval` is not, and both share the prefix.

        `tokens` is `None` when the endpoint never reported a usage figure. It is *not* 0: a session
        that asked the model four questions and was billed nothing is not a free session, it is an
        unbilled one, and this ledger has already been burned twice by a counter that quietly never
        moved (`budget.spend`, the first `metrics.role`). Absence prints as absence.
        """
        calls = list(calls or [])
        if reads is None:
            reads = sum(1 for c in calls if c in OBSERVE_CALLS)
        if engine_passes is None and boots_from_names:
            engine_passes = sum(1 for c in calls
                                if c.startswith(("godot_cli_", "blender_cli_"))
                                and c not in OBSERVE_CALLS)
        rec = {"ev": "role", "ts": round(self.clock(), 2), "feature": feature[:120],
               "role": role, "ok": bool(ok), "turns": int(turns),
               "tokens": None if tokens is None else int(tokens),
               "tool_calls": int(tool_calls), "reads": int(reads),
               # `None` is kept, not zeroed: a caller that passed `boots_from_names=False` is saying the
               # seat never answered, and a boot count we could not observe is not a boot count of none.
               "engine_passes": (None if engine_passes is None else int(engine_passes)),
               "wall_s": round(float(wall_s), 2), "note": (note or "")[:200]}
        if box_tools:
            # One fact, one key, spelled the same by the writer and the reader. This row used to be
            # filed under `heavy` while `core/cycle.py` asked for `box_tools` — the same sentence
            # written under one name and read under another, which is how the run log could claim a
            # per-tool boot attribution that no report ever performed. `heavy` is still written, so
            # a ledger read by an older build loses nothing; `box_tools` is the name both sides use.
            rec["box_tools"] = {str(k): int(v) for k, v in box_tools.items()}
            rec["heavy"] = rec["box_tools"]
        self._append(rec)
        return rec

    def feature(self, *, feature: str = "", title: str = "", status: str = "",
                roles: list[str] | None = None, skipped: dict[str, str] | None = None,
                turns: int = 0, tool_calls: int = 0, wall_s: float = 0.0,
                tokens: int | None = 0,
                verify_exit: int | None = None, sha: str = "", bar: str = "",
                score: int = 0, possible: int = 0, metrics: dict[str, float] | None = None,
                precheck: str = "", review_skipped: str = "") -> dict[str, Any]:
        """One feature, everything it cost, and who was deliberately not called in.

        `tokens` follows the same rule as the role line: `None` means the endpoint reported no usage,
        which the closing cost block prints as *unknown* rather than as a flattering zero.
        """
        rec = {"ev": "feature", "ts": round(self.clock(), 2), "feature": feature[:120],
               "title": title[:120], "status": status, "roles": list(roles or []),
               "skipped": {k: str(v)[:160] for k, v in (skipped or {}).items()},
               "turns": int(turns), "tool_calls": int(tool_calls),
               "tokens": None if tokens is None else int(tokens),
               "wall_s": round(float(wall_s), 2), "verify_exit": verify_exit,
               "sha": (sha or "")[:12], "bar": bar, "score": int(score),
               "possible": int(possible), "precheck": (precheck or "")[:200],
               "review_skipped": (review_skipped or "")[:200],
               "perf": {k: float(v) for k, v in (metrics or {}).items()
                        if isinstance(v, (int, float))}}
        self._append(rec)
        return rec

    # ----------------------------------------------------------------- read
    def note(self, *, ev: str, feature: str = "", **fields: Any) -> None:
        """One *observation* about the run: recorded, never consulted by a gate.

        `core/diversity.py` is the only writer today. It exists so a claim the loop makes about itself
        ("you have forced one lever twelve times") is checkable afterwards from a file rather than from
        the feed's memory — and so that adding it cannot change a verdict: unlike `role`/`feature`, no
        summary reads these rows, which is what makes it safe for a lane that measures attention.
        """
        rec = {"ev": str(ev), "ts": round(self.clock(), 2), "feature": (feature or "")[:120]}
        rec.update({k: v for k, v in fields.items() if k != "feature"})
        self._append(rec)

    def events(self, limit: int = 0) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                log.warning("metrics: skipping unreadable cost record")
                continue
            if isinstance(rec, dict):
                out.append(rec)
        return out[-limit:] if limit else out

    def summary(self) -> dict[str, Any]:
        """The whole recorded run in one dict: sessions by role, cost by role, skips by reason.

        One read of the file, then derived. It used to call `events()` once per projection, and a
        screen that polls this against a long ledger re-read the same megabytes three times a tick.
        """
        all_events = self.events()
        feats = [r for r in all_events if r.get("ev") == "feature"]
        roles = [r for r in all_events if r.get("ev") == "role"]
        stuck = [r for r in all_events if r.get("ev") == "stuck"]
        by_role: dict[str, dict[str, Any]] = {}
        for r in roles:
            row = by_role.setdefault(r.get("role") or "?",
                                     {"sessions": 0, "turns": 0, "tool_calls": 0, "reads": 0,
                                      "engine_passes": 0, "wall_s": 0.0, "tokens": 0})
            row["sessions"] += 1
            for k in ("turns", "tool_calls", "reads", "engine_passes"):
                row[k] += int(r.get(k) or 0)
            row["tokens"] = add_tokens(row["tokens"], r.get("tokens"))
            row["wall_s"] = round(row["wall_s"] + float(r.get("wall_s") or 0.0), 1)
        skips: dict[str, int] = {}
        for f in feats:
            for role, why in (f.get("skipped") or {}).items():
                skips[f"{role}: {why}"[:120]] = skips.get(f"{role}: {why}"[:120], 0) + 1
        # The feature is the unit that holds the whole bill: role sessions *plus* the completions the
        # loop asked for itself (the reviewer's verdict, QA's acceptance answer), which live in no role
        # record. Summing the role lines instead would quietly bill only the measurable part — the
        # confident zero again — so the run's figure comes from the feature lines, and the role lines
        # only fill it in when no feature ran at all.
        run_tokens = (add_tokens(0, *(f.get("tokens") for f in feats)) if feats
                      else add_tokens(0, *(r.get("tokens") for r in roles)))
        return {"features": len(feats),
                "done": sum(1 for f in feats if f.get("status") == "done"),
                "sessions": len(roles),
                "turns": sum(int(r.get("turns") or 0) for r in roles),
                "tool_calls": sum(int(r.get("tool_calls") or 0) for r in roles),
                "reads": sum(int(r.get("reads") or 0) for r in roles),
                # The box's own bill: a boot is the expensive, serialised thing this host does, so
                # "how many engine passes did today's features cost" is the number an operator on one
                # GB10 is actually asking for.
                "engine_passes": sum(int(r.get("engine_passes") or 0) for r in roles),
                # How often the loop had to change tack, by move. A run that needed 12 escalations to
                # ship three features is a run worth reading the log of, and that is only askable if
                # the escalations are records rather than terminal lines that scrolled past.
                "moves": {mv: sum(1 for s in stuck if s.get("move") == mv)
                          for mv in sorted({s.get("move", "") for s in stuck if s.get("move")})},
                "tokens": run_tokens,
                "by_role": by_role, "skips": skips}

    # ------------------------------------------------------------- perf trend
    def baseline(self) -> dict[str, float]:
        """The frame numbers of the most recent feature that actually shipped."""
        for rec in reversed(self.events()):
            if rec.get("ev") != "feature" or rec.get("status") != "done":
                continue
            m = rec.get("perf")
            if isinstance(m, dict) and m:
                return {k: float(v) for k, v in m.items() if isinstance(v, (int, float))}
        return {}

    def regression(self, current: dict[str, float] | None, *,
                   baseline: dict[str, float] | None = None) -> str:
        """A sentence about the trend, or "" when there is nothing measured to compare.

        Deliberately a *note*, not a breach: fps on this box is measured through llvmpipe and moves
        run to run for reasons no feature caused. A gate on an uncharacterised measurement refuses
        good work and then gets switched off, which is worse than a line on the screen.
        """
        base = baseline if baseline is not None else self.baseline()
        cur = {k: float(v) for k, v in (current or {}).items() if isinstance(v, (int, float))}
        if not base or not cur:
            return ""
        worse: list[str] = []
        for key, sense in _PERF:
            if key not in cur or key not in base or not base[key]:
                continue
            b, c = base[key], cur[key]
            if sense == "min" and c < b * (1.0 - REGRESSION_TOLERANCE):
                worse.append(f"fps {c:.0f} (was {b:.0f})")
            elif sense == "max" and c > b * (1.0 + REGRESSION_TOLERANCE):
                worse.append(f"{key} {c:.1f} (was {b:.1f})")
        return ("perf worse than the last shipped feature: " + ", ".join(worse)
                if worse else "")
