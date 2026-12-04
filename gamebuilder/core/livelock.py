"""`livelock` — the loop must notice a refusal that cannot be satisfied, and work around it itself.

The measurement that produced this module: a 26-hour unattended run on this box, 26 features, ~40M
tokens, several hundred engine boots, **zero commits and zero tracebacks**. Nothing crashed. Every
feature died the same way — the reviewer refused to consent, saying "the diff contains only build
artifacts and metadata, I cannot verify the implementation" — and the loop answered by buying another
four-to-seven role sessions and asking again. Forever. The reviewer was right, by the way: the tool
feeding it was listing filenames in alphabetical order and cutting at 60, so the whole evidence budget
went to bookkeeping JSON and the seven `.gd` files were never shown at all.

The existing breaker (`core/circuit.py`) cannot catch this class. It is **per session**, and the failure
is **across sessions**: each role session is disposable, so each one starts with a clean breaker and a
clean memory of what the last one was refused for. Within a session, repeating a call is a bug; across
sessions, repeating a *verdict* against *bytes that have not moved* is a property of the harness, and
nothing was watching it.

Four ideas, each borrowed from a place that already had to solve it:

* **Circuit breaker with shared scope** (Fowler, *PoEAA*; the lesson Hystrix learned the hard way when
  per-thread breakers left a shared dependency melting). The dependency here is a verdict, and it is
  shared by every session, so the breaker has to be too.
* **Wait-for graph and deadlock detection** (Coffman et al. 1971; Dijkstra's waiter analysis). A cycle
  in "who can unblock whom" is not a retryable condition, it is a *deadlock*, and the classical cure is
  to name a victim and abort with a diagnostic — never to wait. Reviewer waits for the first commit;
  the commit waits for the reviewer. That cycle is the whole 26 hours.
* **CrashLoopBackOff** (Kubernetes): repeated identical failure gets a bounded backoff **and a loud,
  persisted reason** — because the point of the counter is not to stop, it is to answer "what is this
  thing stuck on?" without a transcript, so the *next* move can be taken without one.
* **The up-to-date check** (Gradle's build cache; a pass manager's fixed-point rule in LLVM): do not run
  a pass whose inputs are byte-identical to the last run. If the reviewer said it about these exact
  bytes, another session will say the same sentence, and it is not information, it is an invoice.

What this module deliberately never does — the line AGENTS.md draws around every new lane:

* It is **not a gate and never a pass**. Nothing here can make a feature succeed, lower a quality bar,
  or widen a role. Its only powers are *do not buy another session that will say the same thing*,
  *queue the work that would actually unblock it*, and *say what the loop is doing about it instead*.
* **It never asks for help, and it never stops.** There is no `NEEDS_OPERATOR.md` and there must never
  be one: a file that says "a person must decide" is the loop handing its own job to somebody else and
  then idling until they come back. An unresolved refusal is kept here as a *fact with a plan* — the
  callers (`core/factory.py`, `core/architecture.py`) turn it into staffed work, a changed approach or a
  rotated feature. The only thing that ends this run is the operator's own keystroke.
* **A refusal is never laundered.** "The reviewer keeps refusing" is not "the reviewer is satisfied".
  The feature stays unshipped, and the run says why.
* **Absence is unknown, not progress.** A session that recorded no calls proves nothing, so no skip is
  ever derived from a missing measurement (see `factory.run_made_change`).
* **Cheap and recoverable**: one small JSON file, atomic replace, a torn file preserved as `.corrupt`
  and restarted. A watchdog that can wedge the run is a new way to fail, not a fix.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

log = logging.getLogger("gamebuilder.livelock")

LIVELOCK_FILE = "livelock.json"
#: The file that used to live here was `NEEDS_OPERATOR.md`, and it was the worst file in this
#: repository: every lane that ran out of ideas wrote a bullet into it and then carried on as if the
#: problem had been handled, while the actual behaviour was "wait for a human who is not there". Its
#: replacements are facts, not requests: `unresolved()` on the machine plane (what a feed or a script
#: asks "what is it stuck on?" reads) and, for anything the loop *can* act on, a priority-0 feature
#: queued by the caller. Deleted, not deprecated.

#: How many times one lane may say the same thing about the same bytes before the repetition is
#: evidence about the harness rather than about the work. Three: once is a review, twice is a pattern,
#: three identical verdicts and nothing has moved is a door that does not open.
STALL_THRESHOLD = 3
#: How many consecutive attempts on one feature with identical inputs and no shipped sha (and no
#: write) before the team is not convened again. Two, because the second one is already the proof.
NO_PROGRESS_THRESHOLD = 2

#: The wait-for graph, as data: `lane -> the lanes that alone can unblock it`. A cycle is a deadlock.
#: These two edges are the 26-hour run: the reviewer's consent is the only thing that lets the release
#: lane commit, and until that first commit exists the reviewer is told there is nothing to consent to.
#: Declared rather than inferred, because an inferred dependency is a guess wearing an algorithm.
WAITS_ON: dict[str, set[str]] = {
    "reviewer": {"release"},
    "release": {"reviewer"},
    "qa": {"author"},
    "author": set(),
}


def fingerprint(inputs: Any) -> str:
    """Stable identity of "the bytes this verdict was about". Key-sorted, so dict order is not a fact."""
    try:
        blob = json.dumps(inputs, sort_keys=True, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        blob = repr(inputs)
    return hashlib.sha1(blob.encode("utf-8", "replace")).hexdigest()[:12]


#: The files that *are* the work, for the purpose of asking "did the bytes move?". Content, not
#: mtime: rewriting identical bytes must not read as progress, and a fingerprint that moves on a
#: no-op rewrite would make this whole detector decorative (same lesson `godot_cli_validate` learned
#: about `[cached]` verdicts).
#:
#: Deliberately *no* markdown and no `docs/`: those are the loop's own prose, and `docs/ERRORS.md`
#: is rewritten by the circuit breaker every time a session halts. A fingerprint that counted it
#: would report "the inputs moved" for the loop's own note-taking and reset the very counter this
#: lane exists to keep — a watchdog with amnesia is worse than no watchdog. The judge judges code.
WORK_EXTS = (".gd", ".gdshader", ".tscn", ".tres", ".godot", ".cfg", ".cs", ".py", ".js",
             ".ts", ".cpp", ".c", ".h", ".hpp", ".rs", ".glsl", ".shader", ".json",
             ".png", ".jpg", ".glb", ".gltf", ".ttf", ".ogg", ".wav")
SKIP_DIRS = {".git", ".godot", ".gamebuilder", ".qabuilder", "__pycache__", ".import",
             "node_modules", ".vscode", ".idea", ".cache", "build", "dist", "docs"}

#: Files the *harness* writes into the project as its own instruments. They are not the author's
#: work, and they move on every pass: `godot_cli_eval` rewrites `tools/gb_eval_gen.gd` with the
#: snippet it is running, and QA calls `godot_cli_eval` several times per feature.
#:
#: Measured on the 2026-12-02 `snake` run (8 h, 15 features, 0 commits): the reviewer said the same
#: sentence about the same empty project six times, and `since_inputs` never left 1 — the recorded
#: input digests were all different, because between two reviews a QA session had run an eval and
#: rewritten its scratch file. `STALL_THRESHOLD = 3` therefore never fired and the loop bought ~30
#: reviewer sessions saying one sentence. Excluding this is what makes the up-to-date check able to
#: exist at all. Kept in step with `godot_project.SKIP_FILES` (which already refuses to treat the
#: same file as project source) by an assertion in `tests/test_livelock_lane.py`.
SCRATCH_FILES = frozenset({"gb_eval_gen.gd"})


def content_fingerprint(root: Path | str, *, max_files: int = 900,
                        max_bytes: int = 8_000_000) -> dict[str, Any]:
    """Identity of the project's bytes, offline: no engine, no GPU seat, no completion.

    Used as the input side of a verdict: if these numbers have not moved, the measurement a role is
    about to take has already been taken, and the answer is in the ledger. Truncation is reported
    rather than hidden, because a digest that silently stops covering files is a digest that can
    declare "nothing changed" about a rewrite it never read.
    """
    root = Path(root)
    rows: list[str] = []
    total = 0
    truncated = False
    try:
        walk = sorted(root.rglob("*"))
    except OSError:
        return {"tree": "unreadable", "files": 0, "bytes": 0, "truncated": True}
    for p in walk:
        try:
            if not p.is_file():
                continue
        except OSError:
            continue
        rel = p.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if p.name in SCRATCH_FILES:
            continue                                        # the harness's own instrument, not the work
        if not any(p.name.endswith(e) for e in WORK_EXTS):
            continue
        if len(rows) >= max_files or total > max_bytes:
            truncated = True
            break
        try:
            st = p.stat()
            total += st.st_size
            digest = hashlib.sha1(p.read_bytes()).hexdigest()[:10]
        except OSError:
            digest = "err"
        rows.append(f"{rel.as_posix()}:{st.st_size}:{digest}")
    return {"tree": hashlib.sha1("\n".join(rows).encode()).hexdigest()[:12],
            "files": len(rows), "bytes": total, "truncated": truncated}


@dataclass
class Verdict:
    """One lane's repeated claim about one target, counted rather than believed."""
    lane: str = ""
    kind: str = ""
    target: str = ""
    detail: str = ""
    count: int = 0
    since_inputs: int = 0            # repetitions since the input bytes last changed
    inputs: str = ""                 # fingerprint of the last inputs it was about
    first_ts: float = 0.0
    last_ts: float = 0.0
    seen_inputs: list[str] = field(default_factory=list)

    def key(self) -> str:
        return f"{self.lane}|{self.kind}|{self.target}"


class LivelockLedger:
    """Cross-session memory of refusals, so a verdict can be recognised as a repeat.

    Injected into the factory and into tests with a fake clock; it owns no thread, no process and no
    opinion about correctness. It counts, it draws the wait-for graph, and it remembers what is still
    unresolved so the next move is taken from data rather than from a transcript.
    """

    def __init__(self, artifacts_dir: Path | str, *, clock: Callable[[], float] | None = None,
                 stall_threshold: int = STALL_THRESHOLD,
                 no_progress_threshold: int = NO_PROGRESS_THRESHOLD,
                 waits_on: dict[str, set[str]] | None = None,
                 max_verdicts: int = 200) -> None:
        self.dir = Path(artifacts_dir)
        self.clock = clock or time.time
        self.stall_threshold = max(1, int(stall_threshold))
        self.no_progress_threshold = max(1, int(no_progress_threshold))
        self.waits_on = dict(waits_on if waits_on is not None else WAITS_ON)
        self.max_verdicts = max(20, int(max_verdicts))
        self._verdicts: dict[str, Verdict] = {}
        self._attempts: dict[str, list[dict[str, Any]]] = {}
        #: Refusals the loop has not resolved yet. The consumers are `status()` (a feed or a script
        #: asking "what is it stuck on?"), the closing cost block, and the caller that turns the fact
        #: into staffed work. It is *not* an inbox and there is no markdown file: nothing here may be
        #: read as "the run is waiting for somebody", because nothing here waits for anybody.
        self._notes: list[dict[str, Any]] = []
        self._corrupt: Path | None = None
        self._load()

    # ------------------------------------------------------------------ persistence
    @property
    def path(self) -> Path:
        return self.dir / LIVELOCK_FILE

    def _load(self) -> None:
        p = self.path
        if not p.is_file():
            return
        try:
            raw = json.loads(p.read_text(encoding="utf-8") or "{}")
        except (json.JSONDecodeError, OSError) as exc:
            # A memory that cannot be read is restarted, never wiped silently: the torn bytes are kept
            # where a maintainer can read them (same rule as lessons.json).
            try:
                bad = p.with_name(p.name + ".corrupt")
                os.replace(p, bad)
                self._corrupt = bad
            except OSError:
                pass
            log.warning("livelock ledger unreadable (%s); restarted — the torn file is kept as %s",
                        type(exc).__name__, self._corrupt or "?")
            return
        self._notes = [n for n in (raw.get("notes") or []) if isinstance(n, dict)][-25:]
        for row in (raw.get("verdicts") or []):
            try:
                v = Verdict(**{k: row[k] for k in Verdict.__dataclass_fields__ if k in row})
            except TypeError:
                continue
            if v.key():
                self._verdicts[v.key()] = v
        self._attempts = {str(k): [d for d in (rows or []) if isinstance(d, dict)]
                          for k, rows in (raw.get("attempts") or {}).items()}
        # `escalations` is the ledger's log of the deleted `NEEDS_OPERATOR.md` writes. Old files still
        # load (a torn memory is not a reason to lose the verdicts); nothing reads it and nothing
        # writes it, and the key is dropped on the next save.
        raw.get("escalations")

    def note_unresolved(self, *, lane: str, target: str, reason: str) -> None:
        """Record a refusal the loop has not resolved yet — a fact with a plan, never a request.

        The identity of a note is the **lane and the reason**, not what the lane happened to be
        working on: the architecture note used to fire once for the session's sentence and once for the
        feature title, so the old markdown carried two bullets for one fact and a reader at 04:00
        counted two problems. Every target the same refusal was seen against is kept (bounded, newest
        last) and printed on the one line — the fact survives, the duplication does not.

        Nothing waits on this list. Its consumers are `unresolved()`, `status()`, and the caller that
        turns it into staffed work; the only thing that ends a run is the operator's own keystroke.
        """
        reason = (reason or "")[:600]
        existing = next((n for n in self._notes
                         if n.get("lane") == lane and n.get("reason") == reason), None)
        if existing is not None:
            targets = [str(t) for t in (existing.get("targets") or [existing.get("target") or ""])]
            if target and target not in targets:
                targets = (targets + [target])[-6:]
            existing["targets"] = targets
            existing["target"] = targets[0]
            existing["seen"] = int(existing.get("seen") or 1) + 1
            existing["ts"] = self.clock()
        else:
            self._notes = [n for n in self._notes
                           if not (n.get("lane") == lane and n.get("target") == target)]
            self._notes.append({"lane": lane, "target": target, "targets": [target] if target else [],
                                "reason": reason, "seen": 1, "ts": self.clock()})
        self._save()

    def clear_unresolved(self, *, lane: str = "", target: str = "") -> int:
        """Forget queued notes when the thing they were about genuinely moved."""
        before = len(self._notes)
        self._notes = [n for n in self._notes
                       if (lane and n.get("lane") != lane) or (target and n.get("target") != target)]
        if len(self._notes) != before:
            self._save()
        return before - len(self._notes)

    def _save(self) -> None:
        # Bounded and pruned oldest-first by last-sight, because an unbounded ledger is just a slow one.
        keep = sorted(self._verdicts.values(), key=lambda v: v.last_ts)[-self.max_verdicts:]
        payload = {
            "verdicts": [v.__dict__ for v in keep],
            "attempts": {k: rows[-6:] for k, rows in self._attempts.items()},
            "notes": self._notes[-25:],
        }
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:                                  # a watchdog must never wedge a run
            log.debug("livelock ledger unwritable: %s", exc)

    # ------------------------------------------------------------------ writing (facts only)
    def note_verdict(self, lane: str, kind: str, target: str, *, inputs: Any,
                     detail: str = "") -> int:
        """Record that `lane` said `kind` about `target`, against `inputs`. Returns the repeat count.

        The count that matters is `since_inputs`: the same sentence about the *same bytes*. New inputs
        reset it, because a verdict about changed code is a new verdict, not a repeat.
        """
        fp = fingerprint(inputs)
        v = self._verdicts.get(f"{lane}|{kind}|{target}") or Verdict(lane=lane, kind=kind,
                                                                     target=target)
        now = self.clock()
        if v.inputs != fp:
            v.since_inputs = 0
            v.count = 0
        v.count += 1
        v.since_inputs += 1
        v.inputs = fp
        v.detail = (detail or v.detail)[:400]
        if not v.first_ts:
            v.first_ts = now
        v.last_ts = now
        if fp not in v.seen_inputs:
            v.seen_inputs = (v.seen_inputs + [fp])[-10:]
        self._verdicts[v.key()] = v
        self._save()
        return v.since_inputs

    def note_attempt(self, feature_id: str, *, inputs: Any, shipped: bool = False,
                     mutated: bool | None = None, roles: int = 0) -> int:
        """Record how a feature attempt ended. Returns how many identical ones there have been."""
        fp = fingerprint(inputs)
        rows = self._attempts.setdefault(feature_id, [])
        rows.append({"inputs": fp, "shipped": bool(shipped), "mutated": mutated,
                     "roles": int(roles or 0), "ts": self.clock()})
        self._save()
        if shipped:
            # Something shipped: the ladder is dropped, exactly as `StuckCabinet.note_progress` does.
            # A healthy project must not be treated as a stuck one.
            self.clear(target=feature_id)
            return 0
        return self.repeats(feature_id, fp)

    def clear(self, *, lane: str = "", kind: str = "", target: str = "") -> int:
        """Forget verdicts — call it when the inputs genuinely moved or something shipped."""
        drop = [k for k, v in self._verdicts.items()
                if (not lane or v.lane == lane) and (not kind or v.kind == kind)
                and (not target or v.target == target)]
        for k in drop:
            self._verdicts.pop(k, None)
        if not lane and not kind and not target:
            self._attempts.clear()
        if drop:
            self._save()
        return len(drop)

    # ------------------------------------------------------------------ reading (detectors)
    def repeats(self, feature_id: str, inputs_fp: str) -> int:
        """Consecutive attempts on this feature with these exact inputs and no shipped result."""
        rows = self._attempts.get(feature_id) or []
        n = 0
        for row in reversed(rows):
            if row.get("shipped"):
                break
            if row.get("inputs") != inputs_fp:
                break
            n += 1
        return n

    def stalled(self, *, lane: str = "", kind: str = "", target: str = "",
                inputs: Any = None) -> Verdict | None:
        """The worst verdict at or past the threshold — i.e. an answer that will not change.

        "Same claim, same bytes, again" is not the model being difficult. Three identical verdicts with
        no input movement means the thing being asked for is not obtainable by asking again, and the
        missing instrument — not the missing effort — is the actual work item.

        Pass `inputs` to ask the sharper question: *would this verdict repeat about the bytes I am
        about to hand over?* A verdict recorded against different bytes is history, not a forecast.
        """
        want = fingerprint(inputs) if inputs is not None else ""
        worst: Verdict | None = None
        for v in self._verdicts.values():
            if lane and v.lane != lane:
                continue
            if kind and v.kind != kind:
                continue
            if target and v.target != target:
                continue
            if want and v.inputs != want:
                continue
            if v.since_inputs < self.stall_threshold:
                continue
            if worst is None or v.since_inputs > worst.since_inputs:
                worst = v
        return worst

    def no_progress(self, feature_id: str, inputs: Any) -> str:
        """Why this feature must not be given another whole team, or "" to go ahead.

        The fixed-point rule: a feature whose inputs are unchanged, which shipped nothing last time and
        whose author wrote nothing, has already converged — onto nothing. Re-running the team is not
        iteration, it is a reprint. An unmeasured `mutated` is never read as "wrote nothing".
        """
        rows = (self._attempts.get(feature_id) or [])[-2:]
        if len(rows) < 2:
            return ""
        fp = fingerprint(inputs)
        if any(r.get("inputs") != fp for r in rows):
            return ""
        if any(r.get("shipped") for r in rows):
            return ""
        if any(r.get("mutated") is True for r in rows):
            return ""                      # something was written; the bytes moved, ask again
        if any(r.get("mutated") is None for r in rows):
            return ""                      # nobody measured — absence is never an accusation
        return (f"two consecutive attempts on this feature with byte-identical inputs shipped nothing "
                f"and wrote nothing ({sum(int(r.get('roles') or 0) for r in rows)} role sessions for "
                f"no change) — the team is not the missing ingredient here")

    def _cycle_from(self, start: str) -> list[str]:
        """DFS on the wait-for graph, from a lane the ledger says is actually stuck."""
        stack: list[str] = []
        seen: set[str] = set()

        def walk(lane: str) -> list[str] | None:
            if lane in stack:
                return stack[stack.index(lane):] + [lane]
            if lane in seen:
                return None
            seen.add(lane)
            stack.append(lane)
            for nxt in sorted(self.waits_on.get(lane, set())):
                # Only follow an edge that is *live*: a lane that is not currently stuck is not waiting.
                if nxt != start and self.stalled(lane=nxt) is None:
                    continue
                found = walk(nxt)
                if found:
                    return found
            stack.pop()
            return None

        return walk(start) or []

    def deadlock(self) -> list[str]:
        """A live cycle in the wait-for graph — the shape of "waiting forever", named.

        Only lanes the ledger has actually seen stuck participate, so an ordinary review (one verdict,
        inputs moving) is not a deadlock. `reviewer → release → reviewer` with both stuck is: nobody in
        the cycle can unblock anybody by asking again, so the move is to change what one of them is
        given — which is something the loop does, not something it waits for.
        """
        for v in sorted(self._verdicts.values(), key=lambda v: -v.since_inputs):
            if v.since_inputs < self.stall_threshold:
                continue
            cycle = self._cycle_from(v.lane)
            if len(cycle) >= 3:            # [a, b, a] — a real cycle, not a self-edge
                return cycle
        return []

    # ------------------------------------------------------------- unresolved (the loop's own)
    def unresolved(self) -> list[dict[str, Any]]:
        """What is still unresolved, as data: the stalled verdicts plus the recorded refusals.

        One renderer for both halves, because "what is it stuck on?" has one answer and the feed, the
        run log and `status()` must not each compose their own. Never writes a file, never raises: a
        lane that cannot say what it is doing still does what it is doing.
        """
        rows: list[dict[str, Any]] = []
        for v in sorted((v for v in self._verdicts.values()
                         if v.since_inputs >= self.stall_threshold),
                        key=lambda v: -v.since_inputs)[:8]:
            rows.append({"lane": v.lane, "kind": v.kind, "target": v.target,
                         "repeat": v.since_inputs, "inputs": v.inputs,
                         "reason": v.detail or v.kind, "seen_inputs": len(v.seen_inputs)})
        for n in self._notes[-8:]:
            targets = [str(t) for t in (n.get("targets") or []) if t] or [n.get("target") or ""]
            rows.append({"lane": str(n.get("lane") or ""), "kind": "unresolved",
                         "target": ", ".join(t for t in targets if t) or "the run",
                         "repeat": int(n.get("seen") or 1), "inputs": "",
                         "reason": str(n.get("reason") or ""), "seen_inputs": 0})
        return rows

    def diagnosis(self) -> str:
        """One line naming what is unresolved **and what the loop is doing about it instead**.

        The sentence is in the loop's own voice. The old rendering ended "…needs a decision" and
        pointed at a markdown file, which was two failures at once: a second voice for a fact the feed
        already had, and an invitation to idle waiting for somebody who is not coming.
        """
        rows = self.unresolved()
        if not rows:
            return ""
        cycle = self.deadlock()
        joined = " → ".join(cycle)
        head = (f"wait-for cycle {joined}: asking again cannot break it, so the block became "
                f"staffed work" if cycle else f"{len(rows)} refusal(s) this loop has not resolved yet")
        bits = [f"{r['lane']}/{r['kind']} on {r['target']} ×{r['repeat']}" for r in rows[:3]]
        out = head + ": " + "; ".join(bits)
        if len(rows) > 3:
            out += f" (+{len(rows) - 3} more)"
        return out + " — building continues, this is the loop's own work queue"

    def status(self) -> dict[str, Any]:
        return {
            "verdicts": {k: {"count": v.since_inputs, "kind": v.kind, "lane": v.lane,
                             "target": v.target, "inputs": v.inputs}
                         for k, v in self._verdicts.items() if v.since_inputs > 1},
            "deadlock": " → ".join(self.deadlock()) or "none",
            # What the loop has not resolved, on the machine plane: the same facts `unresolved()`
            # renders, for a feed or a script that asks "what is it stuck on?" and must not be handed
            # a markdown file to go and read.
            "unresolved": self.unresolved(),
            "corrupt_kept": str(self._corrupt) if self._corrupt else "",
        }

    def __contains__(self, target: str) -> bool:
        return any(v.target == target and v.since_inputs >= self.stall_threshold
                   for v in self._verdicts.values())
