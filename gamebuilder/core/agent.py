"""The agent loop: Observe → Plan → Act → Verify, with teeth.

What makes this a *game* loop rather than a generic tool-runner is the discipline baked
into the three places an autonomous coder quietly lies to itself:

* **Verify is not optional.** Engine passes are the only source of truth about whether the
  game compiles/tests; the loop captures that verdict verbatim (`last_verify_verdict`).
* **Commits require evidence.** `git_milestone` cannot be satisfied by the model's prose. If
  it asks to commit right after a green verify, the loop supplies the captured verdict as
  `evidence`; if nothing has verified, the commit is refused. That closes the "tests pass"
  hallucination at the door where the claim becomes permanent.
* **Failure is counted, not retried.** Two identical failures halt the run and hand the human
  a diagnostic (docs/ERRORS.md) plus a strategy request — see
  :class:`gamebuilder.core.circuit.CircuitBreaker`.

Context is managed on the same path: the compaction check runs between turns (after tool
results are appended, before the next request), and a server-side context overflow triggers
one compact-and-retry rather than a dead run.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..caps import Caps
from ..llm.client import ContextOverflow, LLMClient, LLMError
from ..llm.models import Message, StreamEvent, ToolCall
from ..llm.tokens import TokenEstimator
from ..safety.guard import Tier
from ..safety.watchdog import MemoryWatchdog
from ..tools.base import ToolRegistry, ToolResult
from .circuit import CircuitBreaker
from .context import ContextManager
from .journal import Journal
from .prompts import build_system_prompt, volatile_context
from .session import Session

log = logging.getLogger("gamebuilder.agent")

VERIFY_TOOLS = {"godot_cli_validate", "godot_cli_lint", "godot_cli_test", "godot_cli_smoke",
                "godot_cli_profile", "unity_cli_compile", "unity_cli_test"}
COMMIT_TOOLS = {"git_commit", "git_milestone"}


@dataclass
class TurnResult:
    text: str = ""
    tool_calls: int = 0
    aborted: bool = False
    halted: bool = False
    halt_reason: str = ""
    error: str = ""
    turns: int = 0
    tokens_prompt: int = 0
    tokens_completion: int = 0
    reasoning_tokens: int = 0
    compactions: int = 0
    stop_reason: str = ""           # "turn cap" / "abort" / "" when the model finished itself
    milestones: list[str] = field(default_factory=list)
    wall_s: float = 0.0
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.error and not self.halted


class ApprovalNeeded(Exception):
    def __init__(self, tool: str, args: dict[str, Any], tier: Tier, reason: str = ""):
        super().__init__(f"approval required for {tool}")
        self.tool, self.args, self.tier, self.reason = tool, args, tier, reason


class Agent:
    def __init__(self, cfg, client: LLMClient, registry: ToolRegistry, caps: Caps,
                 jail, guard, watchdog: MemoryWatchdog, journal: Journal, session: Session,
                 estimator: TokenEstimator, ctx: ContextManager, breaker: CircuitBreaker,
                 engine: str = "godot", detected: Any = None, mcp: Any = None,
                 approve: Callable[[str, dict, Tier], bool] | None = None,
                 on_event: Callable[[StreamEvent], None] | None = None):
        self.cfg = cfg
        self.client = client
        self.registry = registry
        self.caps = caps
        self.jail = jail
        self.guard = guard
        self.wd = watchdog
        self.journal = journal
        self.session = session
        self.est = estimator
        self.ctx = ctx
        self.breaker = breaker
        self.engine = engine
        self.detected = detected
        self.mcp = mcp
        self.approve_fn = approve
        self.on_event = on_event
        self.auto_approve = bool(cfg.safety.auto_approve)
        # Role scope (see gamebuilder.core.factory). `None` = the whole team's toolkit, which is what
        # a single-role session and the REPL get. When set, it is a hard boundary: the model sees
        # only these schemas, and calling anything else by name is refused as `role-scope` — because
        # "QA may not edit the code it is judging" has to be a capability fact, not a polite request.
        self.allow_only: list[str] | None = None
        self.role_name: str = ""
        self.scope_refusals: list[str] = []
        self.system_prompt = ""
        self.last_verify_verdict: str = ""
        self.last_verify_tool: str = ""
        # Captured at the moment the engine spoke, never transcribed later (see core/evidence.py).
        self.verifications: list = []
        self.ledger = None                                       # EvidenceLedger, set by the harness
        self.current_milestone: str = ""
        self.abort = threading.Event()
        self.stats = {"turns": 0, "tool_calls": 0, "prompt_tokens": 0,
                      "completion_tokens": 0, "reasoning_tokens": 0, "compactions": 0,
                      "commits": 0, "refusals": 0}

    # ------------------------------------------------------------------ prep
    def prepare(self, brief: str = "") -> str:
        self.system_prompt = build_system_prompt(
            self.cfg, self.caps, self.registry, self.detected, self.engine)
        if self.journal:
            # Seed the design doc only when somebody actually stated a brief. `Harness.build()`
            # prepares an Agent for *every* command — `gamebuilder status` and `tools` included —
            # and seeding on an empty brief left an "(untitled) / (brief pending)" GDD in a project
            # the operator had only asked about, and then `status` reported "GDD ok" about the
            # document the diagnostic had just invented.
            wanted = " ".join((brief or self.session.brief or "").split())
            if wanted:
                self.journal.ensure_gdd(wanted)
        return self.system_prompt

    def messages_for_request(self, extra_note: str = "") -> list[Message]:
        """The exact message list that goes on the wire.

        Exactly ONE system message: vLLM's qwen template answers 400 "System message must be
        at the beginning" for a second one, and that error arrives only after the whole stack
        is pointed at a live server. The volatile host/session snapshot is therefore appended
        to the same system block instead of sent as a second one — it is regenerated every
        turn, so merging loses nothing.
        """
        base = self.system_prompt or self.prepare()
        note = volatile_context(self.cfg, self.caps, self.wd, self.registry, self.session,
                                self.current_milestone)
        if extra_note:
            note = note + "\n" + extra_note
        return [Message.system(base + "\n\n" + note), *self.session.messages()]

    # -------------------------------------------------------------- approvals
    def _needs_approval(self, tool: str, tier: Tier) -> bool:
        """Policy lives in the Guard so the shipped defaults are asserted, not assumed.

        A session runs full-permission by default (`safety.auto_approve`), which covers HEAVY
        engine passes; RISK still asks whoever is watching, and that cannot be configured off.
        """
        return self.guard.needs_approval(tier, auto_approve=self.auto_approve)

    # ------------------------------------------------------------- dispatch
    def execute_tool(self, name: str, args: dict[str, Any]) -> ToolResult:
        if self.allow_only is not None and name not in self.allow_only:
            self.stats["refusals"] += 1
            if name not in self.scope_refusals:
                self.scope_refusals.append(name)
            owner = self.role_name or "this"
            return ToolResult(
                False,
                error=f"{name} is outside the scope of the {owner} role",
                kind="role-scope",
                hint=f"your role's tools are: {', '.join(sorted(self.allow_only))}. "
                     f"Ask for the work to be handed to the role that owns {name} "
                     f"(roadmap_add a feature, or roadmap_skip with the reason) instead of "
                     f"reaching across the team")
        spec = self.registry.get(name)
        tier = spec.tier if spec else Tier.RISK
        if self._needs_approval(name, tier):
            if self.approve_fn is None:
                self.stats["refusals"] += 1
                # A hint has to name the fix that works at *this* tier. Telling an operator
                # that `--yes` clears a RISK gate is how an unattended run loops forever on a
                # refusal it was told to ignore.
                if tier >= Tier.RISK:
                    hint = (f"{name} is {tier.name}-tier and is never automatic: approve it in "
                            f"`gamebuilder shell`, or do without this step")
                else:
                    hint = (f"{name} is a heavy pass held for approval: `/auto on` in the "
                            f"shell, or --yes / safety.auto_approve=true, when you accept it "
                            f"running unattended")
                return ToolResult(
                    False, error=f"{name} requires approval (tier={tier.name}) and no operator "
                                 f"is available to approve it",
                    kind="needs-approval",
                    hint=hint)
            if not self.approve_fn(name, args, tier):
                self.stats["refusals"] += 1
                return ToolResult(False, error=f"operator declined {name}", kind="declined",
                                  hint="ask for a different approach instead of retrying this one")
        # Evidence: never let the model write its own proof.
        if name in COMMIT_TOOLS and not str(args.get("evidence") or "").strip():
            if self.last_verify_verdict:
                args = dict(args)
                args["evidence"] = self.last_verify_verdict
            else:
                return ToolResult(
                    False,
                    error=f"{name} refused: no verification has been captured this session",
                    kind="no-evidence",
                    hint="call godot_cli_validate (or unity_cli_compile) first; the loop then "
                         "supplies its verdict as evidence automatically")
        if name in ("godot_cli_new_project", "fs_write", "fs_edit") and self.journal:
            self.breaker.note_file_write(str(args.get("path", "")))
        elif name in ("godot_cli_scene", "godot_cli_project_setting") and self.journal:
            # The engine wrote the file, but the circuit breaker still has to see that this turn
            # changed project state — otherwise a run that only ever authors scenes through
            # `godot_cli_scene` looks identical to one that is doing nothing.
            self.breaker.note_file_write(str(args.get("path") or args.get("key") or
                                             args.get("autoload") or "project.godot"))

        res = self.registry.call(name, args, caps=self.caps)

        if name in VERIFY_TOOLS:
            if res.ok:
                self.last_verify_verdict = (res.content or "")[:1200]
                self.last_verify_tool = name
                self.note_verification(name, res)
            else:
                self.last_verify_verdict = ""
        if name in COMMIT_TOOLS and res.ok:
            self.stats["commits"] += 1
            self.session.add_milestone(str(args.get("title") or args.get("message") or "")[:160],
                                       str(res.data.get("sha", "")),
                                       self.last_verify_verdict[:400] or str(args.get("evidence", "")))
            self.note_commit(str(res.data.get("sha", "")))
        self.ctx.record_tool_result(name, res.ok, res.kind, res.fingerprint,
                                    res.content or res.error)
        return res

    # -------------------------------------------------------------- evidence
    def note_verification(self, name: str, res: ToolResult) -> None:
        """Freeze what the engine produced while it is still there to read.

        Captured here, at the only moment we know the file we are looking at is the file that pass
        wrote: the thing later trusted is a *string the model types into a commit message*, and by
        then the log may be edited, deleted, or from an entirely different pass. Hashing now is what
        makes "tests pass" answerable after the fact (M-EVIDENCE). A pass that wrote no log is
        captured as an artefact-less record — it then fails its own `reasons()` check, which is the
        point: an unsourced claim cannot be recorded as a source.
        """
        from .evidence import Artefact, Record

        v = (res.meta or {}).get("verdict")
        data = res.data or {}
        arts: list = []
        log_path = str(getattr(v, "log_path", "") or data.get("log") or "")
        if log_path:
            arts.append(Artefact.capture("verify-log", log_path))
        png = str(data.get("png") or "")
        if png:
            arts.append(Artefact.capture("frame", png))
        tally = getattr(v, "tests", None)
        rec = Record(ts=time.time(), tool=name, role=self.role_name or "",
                     exit_code=(None if v is None else int(getattr(v, "exit_code", 0) or 0)),
                     wall_s=float(getattr(v, "wall_s", 0.0) or res.duration_s or 0.0),
                     verdict=(res.content or "")[:2000],
                     tests_passed=int(getattr(tally, "passed", 0) or 0),
                     tests_failed=int(getattr(tally, "failed", 0) or 0),
                     metrics={str(k): float(x) for k, x in
                               (getattr(v, "monitors", None) or {}).items() if isinstance(x, (int, float))},
                     artefacts=arts,
                     notes=[str(c)[:200] for c in (getattr(v, "crashes", None) or [])[:3]])
        self.verifications.append(rec)
        if len(self.verifications) > 20:
            self.verifications = self.verifications[-20:]
        return None

    def last_verification(self):
        """The newest captured verification, or None — the factory commits against this."""
        return self.verifications[-1] if self.verifications else None

    def note_commit(self, sha: str) -> None:
        """Bind the newest capture to the commit it justified, in the ledger, appended not edited."""
        rec = self.last_verification()
        if rec is None or not sha or self.ledger is None:
            return
        try:
            self.ledger.bind(rec, sha)
        except Exception:                                       # noqa: BLE001 - auditing never breaks a run
            log.exception("could not bind evidence %s to %s", rec.id, sha)

    # ------------------------------------------------------------ streaming
    def _emit(self, ev: StreamEvent) -> None:
        if self.on_event:
            try:
                self.on_event(ev)
            except Exception:                             # noqa: BLE001 - UI must never kill the loop
                log.exception("ui event handler failed")

    # ----------------------------------------------------------------- loop
    def run(self, user_text: str = "", max_turns: int = 0, abort: threading.Event | None = None,
            steering: Callable[[], str | None] | None = None) -> TurnResult:
        """Run until the model stops calling tools, or a guard halts the run.

        `max_turns=0` (the default) means **no turn cap**: the loop iterates until the model has
        nothing left to call, an abort is set, or a guard that measures something real stops it —
        wall clock, tool-call ceiling, same-error repeats, the same file rewritten twelve times. A
        turn count is not a measure of work: a session that finishes in four turns may have shipped
        a feature, and one that takes two hundred may be re-writing the same shader. Counting turns
        and stopping on the count stops the wrong thing, so the count is kept as *information* and
        the budget is time. A caller may still ask for a cap (`max_turns=N`), and then the truncation
        is announced, never hidden.
        """
        self.abort = abort or threading.Event()
        out = TurnResult()
        if user_text:
            self.session.add_message(Message.user(user_text))
        schemas = (self.registry.schemas(only=list(self.allow_only))
                   if self.allow_only is not None else self.registry.schemas())
        t0 = time.time()
        compacted_once = False

        turn = 0
        while True:
            turn += 1
            if max_turns and turn > max_turns:
                break                    # a cap the caller asked for; said out loud below
            if self.abort.is_set():
                out.aborted = True
                break
            budget = self.breaker.budget_check(turn)
            if budget is not None:
                out.halted, out.halt_reason = True, budget.reason
                self.session.add_halt(budget.reason, "budget", budget.tool, budget.suggestion)
                break

            msgs = self.messages_for_request(
                extra_note=(f"operator strategy note: {self.breaker.strategy}"
                            if self.breaker.strategy else ""))
            try:
                res = self.client.chat(msgs, tools=schemas, on_event=self._emit,
                                       abort=self.abort)
            except ContextOverflow:
                if compacted_once:
                    out.error = "context overflow survived a compaction; the milestone is too large"
                    break
                self.ctx.compact(msgs, self.session, force=True)
                self.stats["compactions"] += 1
                out.compactions += 1
                compacted_once = True
                continue
            except LLMError as exc:
                out.error = str(exc)
                self.session.add_note(f"LLM error: {exc}", kind="llm-error")
                break

            self.stats["turns"] += 1
            out.turns += 1
            self.breaker.turns = out.turns
            self.stats["prompt_tokens"] += res.usage.prompt_tokens
            self.stats["completion_tokens"] += res.usage.completion_tokens
            self.stats["reasoning_tokens"] += res.usage.reasoning_tokens
            out.tokens_prompt, out.tokens_completion = (self.stats["prompt_tokens"],
                                                        self.stats["completion_tokens"])
            out.reasoning_tokens = self.stats["reasoning_tokens"]
            out.text = res.text or out.text

            if self.abort.is_set():
                out.aborted = True
                break

            self.session.add_message(Message.assistant(res.text, res.tool_calls,
                                                       res.message.reasoning, res.usage))

            if not res.tool_calls:
                out.text = res.text
                break

            for call in res.tool_calls:
                if self.abort.is_set():
                    out.aborted = True
                    break
                args = call.args_dict()
                if "__malformed_arguments__" in args:
                    # Streaming truncation is routine for small local models. The fix is to
                    # tell the model precisely what went wrong so the retry succeeds, not to
                    # hand the handler a fake keyword argument and hope.
                    trunc = str(args.get("__malformed_arguments__", ""))[:240]
                    tool_res = ToolResult(
                        False,
                        error=f"{call.name} was called with truncated JSON arguments and could "
                              f"not be parsed. Re-issue the call with complete, valid JSON.",
                        kind="bad-arguments",
                        hint=f"raw payload began: {trunc!r}",
                        fingerprint=f"{call.name}:truncated-arguments")
                    self.stats["tool_calls"] += 1
                    out.tool_calls += 1
                    out.events.append({"tool": call.name, "ok": False, "kind": "bad-arguments",
                                       "fp": "truncated-arguments", "dur": 0.0,
                                       "head": tool_res.error, "data": {}})
                    self._emit(StreamEvent("tool_end", tool_name=call.name, ok=False,
                                           dur=0.0, reason="bad-arguments",
                                           text=tool_res.error[:400]))
                    self.session.add_message(Message.tool_result(call.id, tool_res.error,
                                                                 name=call.name))
                    continue
                self._emit(StreamEvent("tool_start", tool_name=call.name))
                tool_res = self.execute_tool(call.name, args)
                self.stats["tool_calls"] += 1
                out.tool_calls += 1
                # Emitted before the breaker gets a say: a live view that only learns a tool ended
                # when the turn is over is the same silence it had before.
                self._emit(StreamEvent("tool_end", tool_name=call.name, ok=bool(tool_res.ok),
                                       dur=float(tool_res.duration_s or 0.0),
                                       reason="" if tool_res.ok else (tool_res.kind or ""),
                                       data=tool_res.chip_data(),
                                       text=(tool_res.content or tool_res.error or "")[:400]))
                halt = self.breaker.observe(call.name, tool_res, args)
                if halt.halted:
                    out.halted, out.halt_reason = True, halt.reason
                    self.session.add_halt(halt.reason, halt.fingerprint, halt.tool, halt.detail)
                    self._emit(StreamEvent("halt", text=halt.reason, tool_name=halt.tool))
                body = tool_res.to_message() if hasattr(tool_res, "to_message") else str(tool_res)
                cap = int(self.cfg.ctx.max_tool_result_chars)
                if len(body) > cap:
                    body = body[:cap] + f"\n… [{len(body) - cap} chars truncated]"
                self.session.add_message(Message.tool_result(call.id, body, name=call.name))
                out.events.append({"tool": call.name, "ok": tool_res.ok, "kind": tool_res.kind,
                                   "fp": tool_res.fingerprint, "dur": tool_res.duration_s,
                                   "head": (tool_res.content or tool_res.error or "")[:600],
                                   "data": tool_res.chip_data()})
                if halt.halted:
                    break

            if out.halted or out.aborted:
                break

            # Between-turn compaction: after tool results are in, before the next request.
            if self.ctx.should_compact(self.messages_for_request(), schemas):
                rep = self.ctx.compact(self.messages_for_request(), self.session)
                if rep.performed:
                    self.stats["compactions"] += 1
                    out.compactions += 1
                    self._emit(StreamEvent("note", text=f"compacted {rep.dropped_messages} turns "
                                                        f"→ {rep.state_file}"))

            if steering is not None:
                injected = steering()
                if injected:
                    self.session.add_message(Message.user(injected, meta={"steering": True}))
        if max_turns and not (out.halted or out.aborted) and out.turns >= max_turns:
            # Silent truncation is the worst failure mode in an autonomous loop: the operator
            # sees an answer and assumes the milestone shipped. Say it stopped short.
            out.stop_reason = f"turn cap reached after {out.turns} turns — work is incomplete"
            self._emit(StreamEvent("note", text=out.stop_reason))
        out.wall_s = time.time() - t0
        return out
