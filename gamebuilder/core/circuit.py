"""Circuit breaker (AGENTS.md §4: same error twice ⇒ halt, write ERRORS.md, ask for strategy).

Why "twice" and not "give it another go": a language model inside a build loop is a
*generator of plausible retries*. When the failure is genuinely structural — a licensing
wall, an absent toolchain, a budget the box cannot satisfy — its next attempt is a
rearrangement of the same idea, and each attempt costs an engine boot or a
container-sized Blender run on a box that is also serving inference. Two identical
failures is therefore treated as proof of a stuck strategy, not bad luck.

The halt is deliberate and informative: it writes a diagnostic into docs/ERRORS.md, tells
the human what it saw, and refuses to continue until a new strategy is supplied
(`/strategy …` in the shell). No silent give-up, no infinite retry.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..tools.base import ToolResult, fingerprint
from .journal import Journal


@dataclass
class Halt:
    halted: bool = False
    tool: str = ""
    fingerprint: str = ""
    occurrences: int = 0
    reason: str = ""
    detail: str = ""
    suggestion: str = ""
    errors_file: str = ""
    ts: float = 0.0


@dataclass
class Policy:
    max_consecutive_identical: int = 2       # AGENTS.md: "fails twice consecutively"
    #: 0 (the default) = no turn cap. A turn is a request, not a unit of work: the governors
    #: below all measure something real, and `--turns`/this field remain for anyone who wants
    #: a hard ceiling on one run.
    max_turns: int = 0
    max_wall_seconds: float = 45 * 60.0
    max_tool_calls: int = 400
    max_repeated_writes: int = 12            # same file rewritten N times = thrash
    max_compile_attempts_per_fix: int = 4
    #: How often the *same refusal* may be repeated before the loop is called a wedge. Separate from
    #: `max_consecutive_identical` because a refusal is not the box breaking — see REFUSAL_KINDS.
    max_refusal_repeats: int = 8


#: Outcomes in which the harness said "no" rather than the box failing: the scope boundary, the
#: guard, the approval gate, the evidence gate and the read-before-edit gate. The same-error halt
#: exists for a broken box (AGENTS.md: same error twice ⇒ stop), and a refusal is the opposite fact
#: — the guard is working and its own hint names the fix. Halting a healthy feature because a role
#: was told "you have not read that file" twice is the sandbox switching the loop off. Repetition is
#: still bounded, because a session hammering one refused call until the tool-call ceiling is its own
#: shape of wedge, and it gets its own reason rather than an engine-failure fingerprint.
REFUSAL_KINDS = frozenset({"role-scope", "refused", "needs-approval", "declined", "sandbox",
                          "read-first", "no-evidence", "bad-arguments",
                          # The two order gates: a session told "write the decision first" / "the
                          # contract does not exist yet" has been refused by a guard whose own hint
                          # names the fix, not met a broken box.
                          "adr-missing",
    "test-budget", "adr-unaccepted", "arch-missing",
    # Editing the gauge you are judged with is refused by a guard, not met by a broken box — the
    # session's next move is named in the hint (run the pass, fix your own file, or escalate).
    "instrument-read-only",
    # The engine lane declining a pass that cannot run: `godot_cli_smoke` on a project with no main
    # scene, `godot_cli_screenshot` on a scene that was never written. The harness said no, the hint
    # names the file to write, and no boot was taken — which is the opposite of the box breaking
    # (`Workspace/snake_03122026`: three such passes each cost a seat before the check existed).
    "no-main-scene", "scene-missing"})


class CircuitBreaker:
    def __init__(self, journal: Journal | None = None, policy: Policy | None = None):
        self.journal = journal
        self.policy = policy or Policy()
        self._counts: dict[str, int] = {}
        self._refusals: dict[str, int] = {}
        self._files: dict[str, int] = {}
        self.halt: Halt = Halt()
        self.strategy: str = ""
        self.turns = 0
        self.tool_calls = 0
        self.started = time.time()
        self.history: list[dict[str, Any]] = []

    # --------------------------------------------------------------- helpers
    def _key(self, tool: str, fp: str, kind: str) -> str:
        return f"{tool}|{kind}|{fp}"

    def reset(self, why: str = "") -> None:
        self._counts.clear()
        self._refusals.clear()
        self.halt = Halt()
        self.strategy = ""
        self.turns = 0
        self.tool_calls = 0
        self.started = time.time()
        self._files.clear()

    def note_file_write(self, path: str) -> None:
        self._files[path] = self._files.get(path, 0) + 1

    # ------------------------------------------------------------ observation
    def observe(self, tool: str, result: ToolResult, args: dict[str, Any] | None = None
                ) -> Halt:
        """Feed one tool outcome in; returns the current halt state."""
        self.tool_calls += 1
        fp = result.fingerprint or fingerprint(tool, result.failure, result.kind)
        key = self._key(tool, fp, result.kind)
        self.history.append({"tool": tool, "ok": result.ok, "fp": fp, "ts": time.time()})
        if len(self.history) > 300:
            del self.history[:50]

        refusal = (result.kind or "") in REFUSAL_KINDS
        if result.ok:
            # A success anywhere means the *loop* is progressing; clear counters for
            # that tool only, so an old failure cannot combine with a fresh one much later.
            for store in (self._counts, self._refusals):
                for k in [k for k in store if k.startswith(f"{tool}|")]:
                    store.pop(k, None)
            return self.halt

        counts = self._refusals if refusal else self._counts
        counts[key] = counts.get(key, 0) + 1
        n = counts[key]
        self.history[-1]["count"] = n
        limit = (int(self.policy.max_refusal_repeats) if refusal
                 else int(self.policy.max_consecutive_identical))
        if n < limit:
            return self.halt

        suggestion = self._suggest(tool, result)
        detail = (result.failure or "")[:4000]
        errors_file = ""
        if self.journal is not None:
            try:
                p = self.journal.append_error(
                    tool=tool, fingerprint=fp, detail=detail, occurrences=n,
                    suggestion=suggestion,
                    context=self._context_snippet(args))
                errors_file = str(p)
            except Exception:                                     # noqa: BLE001
                pass
        reason = (f"{tool} was refused {n} consecutive times ({result.kind}) and the session keeps "
                  f"asking — stop calling it this way" if refusal else
                  f"{tool} failed {n} consecutive times with the same error "
                  f"(fingerprint {fp})")
        self.halt = Halt(halted=True, tool=tool, fingerprint=fp, occurrences=n,
                         reason=reason,
                         detail=detail, suggestion=suggestion, errors_file=errors_file,
                         ts=time.time())
        return self.halt

    def budget_check(self, turns: int) -> Halt | None:
        """Non-error halts: a loop that is 'working' but going nowhere also has to stop."""
        if self.policy.max_turns and turns >= self.policy.max_turns:
            return Halt(halted=True, tool="loop", reason=f"turn budget exhausted ({turns} turns)",
                        suggestion="Raise --max-turns, or break the milestone into smaller pieces.")
        if self.tool_calls >= self.policy.max_tool_calls:
            return Halt(halted=True, tool="loop",
                        reason=f"tool-call budget exhausted ({self.tool_calls} calls)",
                        suggestion="The milestone is too large; commit what is verified and stop.")
        if time.time() - self.started > self.policy.max_wall_seconds:
            return Halt(halted=True, tool="loop",
                        reason=f"wall-clock budget exceeded ({self.policy.max_wall_seconds:.0f}s)",
                        suggestion="Split the milestone; long passes contend with the inference server.")
        for path, n in self._files.items():
            if n >= self.policy.max_repeated_writes:
                return Halt(halted=True, tool="fs_write",
                            reason=f"{path} rewritten {n} times in one run — this is thrashing",
                            suggestion="Stop regenerating the file. Read it, then make one surgical "
                                       "fs_edit, or accept the current version and commit.")
        return None

    # ------------------------------------------------------------- strategies
    def _suggest(self, tool: str, result: ToolResult) -> str:
        k = result.kind
        blob = (result.error or "").lower()
        if k == "unavailable":
            return ("the toolchain is not installed — run the printed install hint "
                    "(the installer module), then retry")
        if k == "host-memory":
            return ("stop launching heavy passes; wait for MemAvailable to recover "
                    "(`/watch`) or lower batch sizes. Do not retry in place.")
        if "timeout" in blob:
            return ("the pass is too big for its deadline: shrink the input (fewer assets/tests) "
                    "rather than raising the timeout blindly")
        if k == "bad-arguments":
            return ("the model is emitting arguments the schema does not accept; re-read the tool "
                    "description and call it with a minimal valid payload")
        if k in ("no-evidence",):
            return "run the verify pass first, then commit with its verdict as evidence"
        return (result.hint or "change the approach: a different tool, a smaller step, or a "
                               "different implementation of the same mechanic")

    def _context_snippet(self, args: dict[str, Any] | None) -> str:
        rows = []
        for h in self.history[-12:]:
            rows.append(f"{time.strftime('%H:%M:%S', time.localtime(h['ts']))} "
                        f"{h['tool']} {'ok' if h['ok'] else 'FAIL'} {h['fp']}")
        if args:
            rows.append("last args: " + ", ".join(f"{k}={str(v)[:60]}" for k, v in list(args.items())[:6]))
        return "\n".join(rows)

    # ---------------------------------------------------------------- human
    def supply_strategy(self, text: str) -> None:
        """The operator's answer to a halt; resets the breaker with the new plan attached."""
        self.strategy = (text or "").strip()
        self._counts.clear()
        self._files.clear()
        self.halt = Halt()
        self.started = time.time()
        if self.journal is not None:
            self.journal.append("errors", f"\n### Operator strategy ({time.strftime('%H:%M')}): "
                                          f"{self.strategy}\n")
            self.journal.append("gdd", f"\n- strategy change: {self.strategy}\n")

    def status(self) -> dict[str, Any]:
        return {"halted": self.halt.halted, "tool": self.halt.tool,
                "reason": self.halt.reason, "suggestion": self.halt.suggestion,
                "errors_file": self.halt.errors_file, "strategy": self.strategy,
                "counts": dict(self._counts), "turns": self.turns,
                "tool_calls": self.tool_calls,
                "wall_s": time.time() - self.started, "files": dict(self._files)}
