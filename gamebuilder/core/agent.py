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
from pathlib import Path
from typing import Any, Callable

from ..caps import Caps
from ..llm.client import ContextOverflow, LLMClient, LLMError
from ..llm.models import Message, StreamEvent, ToolCall
from ..llm.tokens import TokenEstimator
from ..safety.guard import Tier
from ..safety.gpu import GATE
from ..safety.watchdog import MemoryWatchdog
from ..tools.base import ToolRegistry, ToolResult, ToolScope
from .activity import brief_args
from .circuit import CircuitBreaker
from .context import ContextManager
from .journal import Journal
from .prompts import build_system_prompt, volatile_context
from .session import Session

log = logging.getLogger("gamebuilder.agent")

VERIFY_TOOLS = {"godot_cli_validate", "godot_cli_lint", "godot_cli_test", "godot_cli_smoke",
                "godot_cli_profile"}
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
        # a single-role session and the REPL get. When set, it is a hard boundary held by
        # `self.tools` — a ToolScope over the registry — because "QA may not edit the code it is
        # judging" has to be a capability fact, not a polite request. The agent never goes to the
        # registry directly for model-facing work: the schemas on the wire, the prompt's tool
        # catalogue and every dispatch go through the scope, so a role cannot see, be told about, or
        # call a tool that belongs to somebody else. `self.registry` stays the parent table for
        # operator diagnostics (`gamebuilder tools`, the harness status rows).
        parent = registry.registry if isinstance(registry, ToolScope) else registry
        self.registry = parent
        self._allow_only: list[str] | None = (list(registry.only)
                                              if isinstance(registry, ToolScope) else None)
        self._role_name = ""
        self.tools: ToolScope = (registry if isinstance(registry, ToolScope)
                                 else parent.scope(None, owner="this"))
        self.scope_refusals: list[str] = []
        # Which paths this session has actually looked at. An agent that edits a file it never read
        # is the classic harness failure: the edit is a guess, the guess costs an engine pass, and
        # the engine's answer costs a rework round. Reads are free on this box (the model is local,
        # there is no per-token bill), so forcing one costs nothing and buys the difference between
        # a surgical change and a hallucinated one. See `_blind_edit`.
        self._read_paths: set[str] = set()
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
                      "commits": 0, "refusals": 0, "blind_edits_blocked": 0,
                      # How many times a call took the GPU seat, and which tools did it. Counted by
                      # sampling the gate, never by the tool's name — see `_note_box_pass`.
                      "engine_passes": 0, "box_tools": {},
                      # How many writes the ADR gate refused. Billed with the session like the reads,
                      # because "the engineer never wrote anything" has two very different causes — it
                      # had nothing to say, or it never found the door — and only the count tells them
                      # apart.
                      "adr_blocks": 0, "arch_blocks": 0, "test_budget_blocks": 0, "unfiltered_test_runs": 0}

    # ------------------------------------------------------------------ prep
    def _render_system_prompt(self) -> str:
        """The system prompt, rendered from *this agent's* tool view.

        The catalogue is the model's map of what it can do. Rendering it from the full registry
        while handing the model scoped schemas is the worst of both: the prompt advertised tools
        the role could never call, so every feature paid a turn (and the operator a log line) for
        the refusal.
        """
        return build_system_prompt(self.cfg, self.caps, self.tools, self.detected, self.engine)

    def _rebind_tools(self) -> None:
        """Rebuild the tool view from the current name list and role name, and repaint the prompt.

        A fresh view rather than mutating the old one: a caller may hold the same scope for two
        agents, and one of them getting a new name should not rename the other's door.
        """
        self.tools = self.registry.scope(self._allow_only, owner=self._role_name or "this")
        if self.system_prompt:
            # Already prepared (Harness.build does that for every command) → the map on the wall has
            # to change with the door, not stay a picture of the whole building.
            self.system_prompt = self._render_system_prompt()

    @property
    def allow_only(self) -> list[str] | None:
        return self._allow_only

    @allow_only.setter
    def allow_only(self, names: list[str] | None) -> None:
        self._allow_only = None if names is None else [str(n) for n in names]
        self._rebind_tools()

    @property
    def role_name(self) -> str:
        return self._role_name

    @role_name.setter
    def role_name(self, name: str) -> None:
        # Either order works for a caller (`a.allow_only, a.role_name = …` is the common one), and
        # both repaint: the prompt quotes the role back in its "your tools as <role>" heading, and a
        # refusal names the role in the sentence the operator reads.
        self._role_name = name or ""
        self._rebind_tools()

    def prepare(self, brief: str = "") -> str:
        self.system_prompt = self._render_system_prompt()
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
        note = volatile_context(self.cfg, self.caps, self.wd, self.tools, self.session,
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
        # The scope answers first, before the guard, the approval gate and the evidence gate: a tool
        # that is not this role's has no tier to approve and nothing to prove, and asking it to
        # prove something is the log spam this boundary exists to remove.
        blocked = self.tools.problem(name)
        if blocked is not None:
            if blocked.kind == "role-scope":
                self.stats["refusals"] += 1
                if name not in self.scope_refusals:
                    self.scope_refusals.append(name)
            return blocked
        spec = self.tools.get(name)
        tier = spec.tier if spec else Tier.RISK
        if self._needs_approval(name, tier):
            if self.approve_fn is None:
                self.stats["refusals"] += 1
                # A hint has to name the fix that works at *this* tier. Telling an operator
                # that `--yes` clears a RISK gate is how an unattended run loops forever on a
                # refusal it was told to ignore.
                if tier >= Tier.RISK:
                    hint = (f"{name} is {tier.name}-tier and is never automatic: a human approves it in the "
                            f"run's prompt, or you do without this step")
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
                    hint="call godot_cli_validate first; the loop then "
                         "supplies its verdict as evidence automatically")
        # Read-before-edit: a decision, not a failure. The session that cannot see the file cannot
        # edit it intelligently, and the hint names the one call that unlocks it.
        instrument_refusal = self._instrument_gate(name, args)
        if instrument_refusal is not None:
            kind, err, hint = instrument_refusal
            self.stats["instrument_blocks"] = int(self.stats.get("instrument_blocks") or 0) + 1
            return ToolResult(False, error=err, kind=kind, hint=hint)

        blind = self._blind_edit(name, args)
        if blind is not None:
            self.stats["blind_edits_blocked"] += 1
            return ToolResult(
                False,
                error=f"{name} refused: this session has not read {blind} and cannot edit what it "
                      f"has not seen",
                kind="read-first",
                hint=f"fs_read(\"{blind}\") (or godot_cli_inspect for a scene) and issue the edit "
                     f"against those bytes; do not re-issue the same edit hoping for a different "
                     f"answer — old_text was written from memory")

        # ADR before code: the engineer's second required artefact. Same shape as read-first — a
        # decision is friction, not safety, so it is a knob (`safety.adr_required`) and a refusal kind
        # (`circuit.REFUSAL_KINDS`), and the hint names the one call that unlocks the write.
        # Order first, everywhere: the module contract, then the decision, then the code. Each of the
        # two gates below has the same shape for the same reason — it binds only a session that holds
        # the door that unlocks it, it refuses with the fix in the hint, and it is a decision
        # (`circuit.REFUSAL_KINDS`), not the box breaking.
        test_refusal = self._test_budget_gate(name, args)
        if test_refusal is not None:
            kind, err, hint = test_refusal
            self.stats["test_budget_blocks"] = int(self.stats.get("test_budget_blocks") or 0) + 1
            return ToolResult(False, error=err, kind=kind, hint=hint)
        if name == "godot_cli_test" and not str(args.get("only", "") or "").strip():
            # Counted here, at the dispatch that was actually allowed, not in the tool: the budget is a
            # property of this session's inner loop, and the tool has no idea who is calling it.
            self.stats["unfiltered_test_runs"] = int(self.stats.get("unfiltered_test_runs") or 0) + 1

        adr_refusal = self._adr_gate(name, args)
        if adr_refusal is not None:
            kind, err, hint = adr_refusal
            self.stats["adr_blocks"] = int(self.stats.get("adr_blocks") or 0) + 1
            return ToolResult(False, error=err, kind=kind, hint=hint)

        arch_refusal = self._arch_gate(name, args)
        if arch_refusal is not None:
            kind, err, hint = arch_refusal
            self.stats["arch_blocks"] = int(self.stats.get("arch_blocks") or 0) + 1
            return ToolResult(False, error=err, kind=kind, hint=hint)

        if name in ("godot_cli_new_project", "fs_write", "fs_edit") and self.journal:
            self.breaker.note_file_write(str(args.get("path", "")))
        elif name in ("godot_cli_scene", "godot_cli_project_setting") and self.journal:
            # The engine wrote the file, but the circuit breaker still has to see that this turn
            # changed project state — otherwise a run that only ever authors scenes through
            # `godot_cli_scene` looks identical to one that is doing nothing.
            self.breaker.note_file_write(str(args.get("path") or args.get("key") or
                                             args.get("autoload") or "project.godot"))

        before = GATE.acquisitions()
        res = self.tools.call(name, args, caps=self.caps)
        self._note_box_pass(name, before, res)
        if res.ok:
            self._note_read(name, args)

        if name in VERIFY_TOOLS:
            # A red pass is a *capture*, not a verdict to believe, and the two halves are gated
            # differently on purpose. `last_verify_verdict` is the string a commit message may quote,
            # so it stays empty for a red pass (rule 5: a red — author's or QA's — never launders a
            # commit). `verifications` is what the machine read off the engine's own log, and the loop
            # needs it precisely when the answer is bad: capturing only under `res.ok` meant a
            # failing suite left no record at all, so a feature could only ever be reported as
            # "QA produced no machine-captured verdict" instead of the truth ("the captured pass
            # exited 3 with 0 tests") — `_review_is_wasted` could not fire, the `verify-fail` lesson
            # was never written, and rollback never saw a machine fact to act on.
            if res.ok:
                self.last_verify_verdict = (res.content or "")[:1200]
            else:
                self.last_verify_verdict = ""
            if self.note_verification(name, res):
                self.last_verify_tool = name
        if name in COMMIT_TOOLS and res.ok:
            self.stats["commits"] += 1
            self.session.add_milestone(str(args.get("title") or args.get("message") or "")[:160],
                                       str(res.data.get("sha", "")),
                                       self.last_verify_verdict[:400] or str(args.get("evidence", "")))
            self.note_commit(str(res.data.get("sha", "")))
        self.ctx.record_tool_result(name, res.ok, res.kind, res.fingerprint,
                                    res.content or res.error)
        return res

    # ------------------------------------------------------------ box accounting
    def _note_box_pass(self, name: str, before: int, res: Any = None) -> None:
        """Bill the call by what the box recorded, not by what the tool is called.

        The ledger used to decide "was this an engine pass?" with `name.startswith("godot_cli_")`,
        which billed `godot_cli_inspect` — a file read with no engine, no seat and no GPU — as a boot,
        and did not bill `godot_cli_eval`, which really does start Godot. Sampling the seat counter
        around the call cannot drift like that table, and it also catches a lane that boots something
        indirectly (the camera capturing inside an engine pass, a vendor pull that then inspects the
        GLB) because the seat does not care which module asked for it.
        The answer is written on the result **both ways** — `box_pass: False` is the measured
        difference between "this call never touched the GB10" and "nobody looked", which is what
        the ledger's unknown-vs-zero rule and the feed's timeline row both need. Before this, both
        consulted a filename prefix and called `godot_cli_status` a device pass: an offline read that
        never enters the seat, journalled as holding the one GPU while it was not (rule 15's
        name-based billing bug, still live in the screen). A gate that could not be read leaves the
        field absent, which every reader must treat as unknown.
        """
        try:
            after = GATE.acquisitions()
        except Exception:                                       # noqa: BLE001 - telemetry never wins
            return
        took = after - before
        if res is not None:
            try:
                res.metrics["box_pass"] = bool(took > 0)
            except Exception:                                   # noqa: BLE001 - a display input
                pass
        if took > 0:
            self.stats["engine_passes"] += took
            box: dict[str, int] = self.stats["box_tools"]
            box[name] = box.get(name, 0) + took

    # ------------------------------------------------------------ read-before-edit
    #: Success on these means the session has genuinely seen the file: `fs_read` returns its bytes,
    #: `docs_read` returns a doc, and `godot_cli_inspect` is the engine's own answer about a scene or
    #: a script — which is what an edit to a `.tscn` has to be written against.
    READ_TOOLS = ("fs_read", "docs_read", "godot_cli_inspect")
    #: Edits the gate covers. `fs_write` of a *new* file is not blind — the model is authoring it,
    #: and the tool itself already refuses to overwrite an unread file without `overwrite=true`.
    EDIT_TOOLS = ("fs_edit",)

    @staticmethod
    def _path_key(args: dict[str, Any]) -> str:
        # Only real path arguments. `target` is deliberately absent: on `godot_cli_inspect` it is an
        # enum ("project", "scene", "script"), and letting it key the knowledge set would register a
        # file called `script` and unlock an edit nobody had read.
        for key in ("path", "file", "doc"):
            v = args.get(key)
            if isinstance(v, str) and v.strip():
                p = v.strip().replace("\\", "/")
                while p.startswith("./"):
                    p = p[2:]
                return p.lstrip("/")
        return ""

    def _read_before_edit_enabled(self) -> bool:
        return bool(getattr(getattr(self.cfg, "safety", None), "read_before_edit", True))

    #: The tools that author *code* the loop has to answer for. `fs_write`/`fs_edit` are obvious;
    #: `godot_cli_scene`/`godot_cli_resource` write `.tscn`/`.tres` bytes that a role chose, and the
    #: engine merely serialised. Setting files and the engine's own caches are outside the lane — see
    #: `core.adr.is_code_path`, which is the single definition of "a path an ADR can be about".
    ADR_TOOLS = ("fs_write", "fs_edit", "godot_cli_scene", "godot_cli_resource")
    #: The two doors through which a session could overwrite an instrument the *install* owns.
    INSTRUMENT_TOOLS = ("fs_write", "fs_edit")

    def _instrument_gate(self, name: str, args: dict[str, Any]) -> tuple[str, str, str] | None:
        """Refuse to let a session rewrite the instrument it is judged with. `(kind, error, hint)`,
        or None.

        `tools/gb_harness.gd`, `gb_lint.gd`, `gb_spec.gd`, `gb_perturb.gd` … are not project code:
        they are the gauges the quality bar, the invariant lane and QA read. An author that can edit
        them can edit its own judge — the same hole rule 35 closes by refusing to ship an
        `arch_author` tool, one level down. This is not hypothetical: in `Workspace/snake_03122026`
        a reviewer invented a GDScript keyword (`async`), the engineer applied it to the shipped
        harness in thirteen edits, and the test, boot and screenshot lanes stayed red on the
        *gauge* while every feed line blamed the game.

        It stays a gate and not a wall (rule 19): the refusal names the one door that works — a
        deliberate, human-authored patch carries `INSTRUMENT_PATCH_MARK` in the file, and the lane
        keeps it (and says so) instead of restoring over it. Repairing a genuinely missing template
        is also still possible: the gate only fires for bytes that would overwrite a shipped file.
        """
        if name not in self.INSTRUMENT_TOOLS:
            return None
        raw = str((args or {}).get("path") or "").replace("\\", "/").strip()
        if not raw:
            return None
        base = raw.rsplit("/", 1)[-1]
        try:
            from ..tools.godot_cli import INSTRUMENT_PATCH_MARK, shipped_instruments
            instruments = shipped_instruments()
        except Exception:                                       # noqa: BLE001 - a lane that cannot
            return None                                         # name its instruments never blocks
        if base not in instruments:
            return None
        body = "".join(str((args or {}).get(k) or "") for k in ("content", "new_text"))[:600]
        if INSTRUMENT_PATCH_MARK in body:
            return None
        return ("instrument-read-only",
                f"{name} refused: {raw} is the install's instrument, not project code — "
                f"{base} is what the test lane, the lint pass and the invariant lane read",
                f"do not edit it — the lane restores it on the next pass anyway. Run the pass you "
                f"need (godot_cli_test / godot_cli_validate / godot_cli_check_script) and fix **your** "
                f"script or scene. If the evidence says the gauge itself is wrong, say so in your "
                f"report with the captured line that proves it: the lane re-installs the instrument "
                f"from the build, so a wrong gauge is a fact the loop repairs, not a file to leave "
                f"a note in. (A patch a person wrote on purpose carries "
                f"`{INSTRUMENT_PATCH_MARK}` on its first lines, and the lane keeps it and says so.)")


    #: Who is expected to write the project. A judge's session has no inner loop to budget.
    _TEST_BUDGET_ROLES = ("engineer", "artist")

    def _test_budget_gate(self, name: str, args: dict[str, Any]) -> tuple[str, str, str] | None:
        """The coder gets the lite lane; QA runs the majority of the testing.

        Measured on this box, an unfiltered `godot_cli_test` is an engine boot that runs *every*
        `tests/test_*.gd` in the project — the most expensive thing the inner loop can buy, and the
        author used to buy it after each small edit. Narrow (`only=`) re-checks are the author's lane;
        the full suite is QA's, and QA's capture is the only one that reaches the bar, the evidence
        ledger or a sha (`factory._run_feature_rounds` takes a capture from `role == "qa"` alone). So
        this budget narrows the author's loop without moving a single certification.

        One unfiltered run per authoring session survives, because an author that never executed the
        test file it just wrote ships a guess — that rule is paid for in AGENTS rule 2 and stays.
        """
        if name != "godot_cli_test":
            return None
        role = str(getattr(self, "role", "") or getattr(self, "role_name", "") or "").lower()
        if role not in self._TEST_BUDGET_ROLES:
            return None                                   # QA/reviewer: the suite is theirs to run
        if str(args.get("only", "") or "").strip():
            return None                                   # a narrowed re-check is exactly the lite lane
        if int(self.stats.get("unfiltered_test_runs") or 0) < 1:
            return None                                   # the one pre-handover run is still owed
        return ("test-budget",
                "this session already spent its one unfiltered test run",
                "narrow it: godot_cli_test(only='test_<what_you_changed>') for what you just touched, "
                "or godot_cli_smoke for 'does it still boot' — QA runs the full suite and its capture "
                "is the verdict, not yours")

    def _adr_gate(self, name: str, args: dict[str, Any]) -> tuple[str, str, str] | None:
        """Refuse a code write that no accepted decision covers. `(kind, error, hint)` or None.

        Deliberately conservative in the direction that cannot wedge a run, like read-first: a path
        that is empty, not code, or not placeable inside the project is not this lane's business, and
        the tool's own verdict speaks. The one thing it does not do is guess the other way — an
        unreadable register answers `unknown` (rule 22's state, not a shrug) rather than "no ADRs
        exist", because writing a justification nobody could read has to stay a refusal.
        """
        if name not in self.ADR_TOOLS:
            return None
        if not bool(getattr(getattr(self.cfg, "safety", None), "adr_required", True)):
            return None
        # A gate a role cannot satisfy is not a gate, it is a wall. The roles that author code hold
        # the door that unlocks the write (`adr_write`, engineer-only); a session whose toolkit has no
        # such tool is not being asked to produce one — QA measures, the reviewer reads, and a shell
        # session with `fs_write` but no register is the operator's own hand, not the loop's. The
        # commit bar still scores the register either way.
        scope = getattr(self, "_allow_only", None)
        if scope is not None and "adr_write" not in scope:
            return None
        # …and the same rule one level down: if the register's authoring tool is not even in this
        # session's toolkit, no amount of good intentions can produce a decision, and a refusal here
        # would be a wall with no door. The registry, not the scope list, is what the session can call.
        try:
            if "adr_write" not in self.tools.names():
                return None
        except Exception:                                        # noqa: BLE001 - fail closed the honest way
            return None
        a = args or {}
        path = str(a.get("path") or a.get("scene") or a.get("resource") or "").strip()
        if not path:
            return None
        try:
            from . import adr as adr_lane
            store = adr_lane.ADRStore(Path(str(self.cfg.paths.workspace)))
            ok, kind, hint = adr_lane.require(store, path, arch=self._contract_for_gate())
        except Exception as exc:                                   # noqa: BLE001 - a gate, not a fault line
            log.debug("the ADR gate could not read the register; letting the write through", exc_info=True)
            # A lane that cannot see its own register must not become the reason nothing can be built;
            # the bar still scores the commit, and the reason is in the log.
            return None
        if ok:
            return None
        return (kind, f"{name} refused: no accepted architecture decision covers {path}", hint)

    def _contract_for_gate(self) -> Any:
        """The module contract, for the one sentence the ADR refusal needs.

        The gate is allowed to *know* the contract exists — not to read it into a decision — because
        the difference between the two hint spellings is the difference between a refusal the author
        can act on and one they can only obey. `quality.py` never opens the register and this lane
        never reads the contract to decide anything: same document, one judge per question.
        """
        try:
            from .architecture import ArchStore
            return ArchStore(Path(str(self.cfg.paths.workspace))).load()
        except Exception:                                          # noqa: BLE001 - a hint, not a gate
            return None

    def _arch_gate(self, name: str, args: dict[str, Any]) -> tuple[str, str, str] | None:
        """No module contract, no code. `(kind, error, hint)` or None.

        The document is what the engineer is *told* to build against — the shared brief names the owner
        of every state value and the handler for every action out of it — so writing a script while the
        project has none is not "moving fast", it is the run improvising an interface that four gates
        have never seen. That is the exact state the live `snake` run shipped in: the architecture phase
        died on a malformed scene path, nothing was written, `arch_status` answered `missing`, and the
        engineer wrote a feature nobody had designed.

        Three things keep it a gate and not a wall (rule 19):

        * the supervisor guarantees a document before any authoring session is convened
          (`GameFactory._prepare_contract`: existing file → the injected drafter → the enforceable
          fallback, in that order), so being refused here means the loop's own production of the
          document failed and the run log says why;
        * a session that cannot even *read* the contract (`arch_status` absent from its registry) is
          not gated by it — no door, no gate;
        * a document that exists but has **not** passed its four gates is allowed: the order exists, the
          bar keeps scoring readiness, and the lane re-drafts at each feature boundary. Absence is the
          refusal; imperfection is the thing the loop is supposed to iterate on.

        Like `read_before_edit` and `adr_required` this is friction, not safety: `safety.arch_required`
        turns it off, and the jail, the watchdog, the evidence gate and the GPU seat refuse whatever it
        says.
        """
        if name not in self.ADR_TOOLS:
            return None
        cfg = self.cfg
        if not bool(getattr(getattr(cfg, "safety", None), "arch_required", True)):
            return None
        if not bool(getattr(getattr(cfg, "autopilot", None), "architecture_lane", True)):
            return None                                        # switched off is off, not silently off
        a = args or {}
        path = str(a.get("path") or a.get("scene") or a.get("resource") or "").strip()
        if not path:
            return None
        try:
            from . import adr as _adr
            if not _adr.is_code_path(path):
                return None                                    # docs and engine files: not my business
        except Exception:                                      # noqa: BLE001 - the tool will judge it
            return None
        try:
            if "arch_status" not in self.tools.names():
                return None
        except Exception:                                      # noqa: BLE001 - fail the honest way
            return None
        try:
            from .architecture import ArchStore
            arch = ArchStore(Path(str(self.cfg.paths.workspace))).load()
        except Exception as exc:                               # noqa: BLE001 - a gate, not a fault line
            log.debug("the module contract could not be read; letting the write through", exc_info=True)
            return None
        if arch is not None:
            return None
        return ("arch-missing",
                f"{name} refused: this project has no module contract, so nothing here was designed "
                f"before it was written ({path})",
                'the supervisor writes the enforceable contract before any code (read it with '
                'arch_status(action="read"); four gates decide it, and `arch_amend` with measured '
                'drift rows repairs a wrong one). If you are a human at a shell and mean it: '
                'safety.arch_required=false or GB_ARCH_REQUIRED=0')

    def _blind_edit(self, name: str, args: dict[str, Any]) -> str | None:
        """The path this edit would be written blind, or None to let it through.

        Deliberately conservative in the direction that cannot wedge a run: if the file does not
        exist, if the jail cannot answer, or if anything about the path is unusual, the gate stands
        aside and the tool's own verdict (`not-found`, `no-match`, a sandbox refusal) speaks. The gate
        exists to stop *confident* edits, not to invent a new failure mode.
        """
        if name not in self.EDIT_TOOLS or not self._read_before_edit_enabled():
            return None
        key = self._path_key(args or {})
        if not key or key in self._read_paths:
            return None
        root = getattr(self.jail, "root", None)
        base = Path(str(root)) if root else Path(str(self.cfg.paths.workspace))
        try:
            target = (base / key) if not Path(key).is_absolute() else Path(key)
            if not target.is_file():
                return None                       # nothing to have read; let the tool answer
        except OSError:
            return None                           # cannot prove it exists → do not refuse
        return key

    def _note_read(self, name: str, args: dict[str, Any]) -> None:
        """Remember what the session has seen, including what it just wrote itself."""
        if name not in self.READ_TOOLS and name not in ("fs_write", "fs_edit"):
            return
        key = self._path_key(args or {})
        if key:
            self._read_paths.add(key)

    # -------------------------------------------------------------- evidence
    def note_verification(self, name: str, res: ToolResult) -> bool:
        """Freeze what the engine produced while it is still there to read.

        Captured here, at the only moment we know the file we are looking at is the file that pass
        wrote: the thing later trusted is a *string the model types into a commit message*, and by
        then the log may be edited, deleted, or from an entirely different pass. Hashing now is what
        makes "tests pass" answerable after the fact (M-EVIDENCE). A pass that wrote no log is
        captured as an artefact-less record — it then fails its own `reasons()` check, which is the
        point: an unsourced claim cannot be recorded as a source. Returns whether the pass left a
        machine fact to trust; that is what makes a tool "the verify pass" for this session, and it
        is deliberately not the same question as whether the pass was green.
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
        # Did this pass leave a machine fact behind (a parsed verdict, a log, a frame)? A verify tool
        # that answered from an offline scan alone produced none, and the caller must not promote it
        # to "the verify pass" on the strength of its name.
        return bool(arts) or v is not None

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
        schemas = self.tools.schemas()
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
                if call.malformed:
                    # Streaming truncation is routine for small local models. Two things have to be
                    # true and only one of them used to be: tell the model precisely what went wrong
                    # (naming the keys that survived, so the retry is a correction rather than a
                    # re-guess), and keep the half-written payload out of the *replay*. The broken
                    # call is stored as the assistant's own turn and sent back on the next request,
                    # where the endpoint answers `400 Unterminated string` — which killed the session
                    # outright, having written nothing (`ToolCall.to_wire` repairs it for the wire).
                    trunc = (call.arguments or "")[:240]
                    keys = call.salvaged()
                    named = (f" Keys that survived: {', '.join(keys)}. Re-send those and complete the "
                             f"rest." if keys else
                             " No arguments survived at all — send the whole payload again.")
                    tool_res = ToolResult(
                        False,
                        error=f"{call.name} was called with truncated JSON arguments and could "
                              f"not be parsed. It was NOT executed. Re-issue the call with "
                              f"complete, valid JSON.",
                        kind="bad-arguments",
                        hint=f"raw payload began: {trunc!r}.{named}",
                        fingerprint=f"{call.name}:truncated-arguments")
                    self.stats["tool_calls"] += 1
                    out.tool_calls += 1
                    out.events.append({"tool": call.name, "ok": False, "kind": "bad-arguments",
                                       "fp": "truncated-arguments", "dur": 0.0,
                                       "head": tool_res.error, "data": {}})
                    self._emit(StreamEvent("tool_end", tool_name=call.name, ok=False,
                                           dur=0.0, reason="bad-arguments",
                                           text=tool_res.error))
                    self.session.add_message(Message.tool_result(call.id, tool_res.to_message(),
                                                                 name=call.name))
                    continue
                # the arguments ride along, pruned to what identifies the call (a path, a scene,
                # a name) — never the payload, so a live tail can name the file being written
                self._emit(StreamEvent("tool_start", tool_name=call.name,
                                       args=brief_args(args)))
                tool_res = self.execute_tool(call.name, args)
                self.stats["tool_calls"] += 1
                out.tool_calls += 1
                # Emitted before the breaker gets a say: a live view that only learns a tool ended
                # when the turn is over is the same silence it had before.
                self._emit(StreamEvent("tool_end", tool_name=call.name, ok=bool(tool_res.ok),
                                       dur=float(tool_res.duration_s or 0.0),
                                       reason="" if tool_res.ok else (tool_res.kind or ""),
                                       data=tool_res.chip_data(),
                                       # What the harness measured around the call — above all whether
                                       # it held the one device seat — so the feed and the journal
                                       # never have to guess a heavy pass from a filename again.
                                       metrics=dict(tool_res.metrics or {}),
                                       # The FULL text, never a bare slice: every consumer clips
                                       # with its own accounting (the feed's display summarize, the
                                       # JSON plane and the journal at 4000 via diag.clip, the run
                                       # log at 2000), and a `[:400]` here starved all of them —
                                       # on snake_03122026 (2026-12-08) a GB_SCENE failure's engine
                                       # diagnosis began at character 353 and was cut mid-word with
                                       # no accounting, so the one line that explained the red pass
                                       # reached nobody (rule 20: shortened, never silenced). The
                                       # string is already in memory; the event holds a reference.
                                       text=(tool_res.content or tool_res.error or "")))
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
