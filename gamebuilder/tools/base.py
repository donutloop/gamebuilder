"""Tool framework: schema, dispatch, structured results, error fingerprints.

The registry is the seam between the model and the box. Three properties matter:

* **Typed tiering** — every tool declares a :class:`~gamebuilder.safety.guard.Tier`, and
  the shell gates `HEAVY`/`RISK` calls on approval + memory admission. No tool decides
  its own safety policy.
* **Structured failures** — a failed call returns a *fingerprint* the circuit breaker
  can compare, so "the same error twice" is a mechanical test, not a vibe check.
* **Capability gating** — an engine or asset-lane binary that is not installed on this node. A missing
  toolchain returns `[unavailable]` plus the install command, rather than a stack trace
  the model can't act on.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable

from ..safety.guard import Tier
from ..util import diag
from ..safety.sandbox import SafetyViolation

log = logging.getLogger("gamebuilder.tools")

#: Keys a UI may read out of `ToolResult.data` to build a measured chip. Anything a chip wants has
#: to be named here, so the event stream stays small and the UI cannot invent a number the lane
#: never reported (see `ui/chips.py`).
CHIP_KEYS = frozenset({"png", "sha", "log", "frame", "width", "height", "tests_passed",
                       "tests_failed", "fps", "frame_ms", "draw_calls", "assets", "bytes",
                       "breaches", "monitors", "blank", "severity", "pushed", "noop", "path",
                       # checkpoints (M-SNAPSHOT): ids and counts, never paths beyond `path`
                       "checkpoint", "files", "dirty", "count", "usable", "restored",
                       "left", "removed", "kept", "undo",
                       # the godot lane's measured facts (validate cache state, audit, scene authoring)
                       "cached", "lint", "problems", "nodes", "value", "type", "errors",
                       "warnings", "narrowed", "frame_ms", "gl", "op", "target", "bound",
                       "referenced_by", "actions",
                       # the shell lane's measured exit code and timeout flag. Without `exit` in this
                       # whitelist the chip can only regex the content, and the shell lane writes
                       # `(exit 0, 0.0s)` — no `=` — so a red command rendered `exit=?` exactly like a
                       # green one. A measured fact has to be allowed to travel to the screen.
                       "exit", "timed_out",
                       # the AAA lane (core/assets.py + core/art_direction.py): measured art facts,
                       # so a chip can say "tris 41,200" only when something actually counted them
                       # the lighting read-back: what the engine says the scene holds, not what
                       # someone asked it to hold
                       # the playtest's measured feel: freeze length, shake peak, what stayed unseen
                       "measured", "failed", "unevidenced", "instrumented", "checks",
                       # the invariant lane: which rules held, which broke, which were never measured
                       # — ids and counts only, so a chip can never carry a whole repro onto the wire
                       "summary", "failed_rules", "refuted_claims", "unmeasured_rules", "seed",
                       "trials", "replays",
                       "lights", "mismatches", "environment", "counts",
                       "asset_audit", "tris_total", "tris_max", "texture_mp_total",
                       "texture_max_side", "materials", "pbr_materials", "meshes", "images",
                       "unreadable", "art_bible", "fingerprint", "fps_target", "polish",
                       "palette_ok", "lighting_ok", "readability_ok",
                       # the open asset library (core/library.py): what the shelf offered, what the
                       # licence policy withheld, what actually landed. `total` is the endpoint's own
                       # count — a chip may print it because a probe said it, not because we hoped
                       "library", "reachable", "offered", "withheld", "vendored", "total",
                       "licenses"})


class ToolError(Exception):
    """Raised by tools; surfaces to the model as a tool error, not a crash."""

    def __init__(self, message: str, hint: str = "", kind: str = "tool-error"):
        super().__init__(message)
        self.hint = hint
        self.kind = kind


class Unavailable(ToolError):
    def __init__(self, message: str, hint: str = ""):
        super().__init__(message, hint=hint, kind="unavailable")


@dataclass
class ToolResult:
    ok: bool
    content: str = ""                       # what the model reads
    data: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    kind: str = ""
    hint: str = ""
    duration_s: float = 0.0
    fingerprint: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    #: What the *harness* measured around the call — whether it held the one device seat, how many
    #: times, how long it ran. Distinct from `data` (what the tool claims) and `meta` (how it was
    #: refused). This field did not exist: the cost ledger read `getattr(res, "metrics", {})`, which
    #: answered `{}` for every tool that ever ran, so the seat-sampled boot count silently fell back
    #: to `name.startswith("godot_cli_")` and billed `godot_cli_inspect` — a file read — as a boot
    #: while `godot_cli_eval` went unbilled. A defaulted `getattr` is how a missing measurement
    #: becomes a confident wrong number (AGENTS rule 15; the same class as `budget.spend`).
    metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def failure(self) -> str:
        """What a failed call actually says.

        `error` is the short field, but the engine lanes build their diagnostics into `content` and
        leave `error` empty — and then the model was handed `[godot-validate] ` with an empty body
        (measured on a live bootstrap feature: QA repeated the identical call, the breaker counted two
        "same errors" that had never been the same error, because both fingerprints were computed from
        an empty string, and the feature died unanswered while the operator's own feed showed the parse
        error the model never saw). Both fields, in that order: a refusal the model cannot read is not
        a refusal, it is a retry.
        """
        return self.error or self.content

    def to_message(self) -> str:
        if self.ok:
            return self.content
        parts = [f"[{self.kind or 'error'}] {self.failure}"]
        if self.hint:
            parts.append(f"HINT: {self.hint}")
        return "\n".join(parts)

    def chip_data(self) -> dict[str, Any]:
        """Whitelisted slice of `data` for the UI (chips, live line, JSONL plane).

        Bounded deliberately: `data` can hold a whole diff, and an event stream that carries it
        turns a progress line into a memory leak. Anything a chip needs must be named here.
        """
        if not isinstance(self.data, dict):
            return {}
        return {k: v for k, v in self.data.items() if k in CHIP_KEYS}

    def json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)[:2000]

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "content": self.content, "error": self.error,
                "kind": self.kind, "hint": self.hint, "data": self.data,
                "duration_s": round(self.duration_s, 3), "fingerprint": self.fingerprint}


# -------------------------------------------------------------------------- #
_NORM_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"0x[0-9a-fA-F]+"), "0xADDR"),
    (re.compile(r"/(?:[^\s:'\"]+/)+"), "/"),                     # strip dir prefixes
    (re.compile(r"\b\d{2,}:\d{2}(?::\d{2})?\b"), "TIME"),
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]?\d{2}:\d{2}:\d{2}"), "TS"),
    (re.compile(r"\bpid[: ]+\d+\b", re.I), "PID"),
    (re.compile(r"\d+\.\d+\.\d+"), "VER"),
    (re.compile(r"Assets/[^\s:()]+"), "ASSET"),
    (re.compile(r"\s+"), " "),
]


def fingerprint(tool: str, error: str, kind: str = "") -> str:
    """Stable id for 'the same failure', so the circuit breaker can count it.

    Deliberately aggressive normalisation: file paths, addresses, pids and timestamps
    all churn between two genuinely identical engine failures, and a breaker that
    counts those as different errors is a breaker that never trips.
    """
    text = (error or "").strip()
    for rx, rep in _NORM_RULES:
        text = rx.sub(rep, text)
    # First meaningful line usually carries the compiler/test diagnosis.
    head = next((l.strip() for l in text.splitlines() if l.strip()), "")
    cs = re.search(r"\bCS\d{4}\b", head)
    key = f"{tool}|{kind}|{cs.group(0) if cs else head[:180]}"
    return hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:12]


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., ToolResult]
    tier: Tier = Tier.READ
    category: str = "misc"                 # fs | godot | sculta | git | docs | memory | shell
    requires: tuple[str, ...] = ()         # capability names from the doctor probe
    # Guidance injected into the system prompt; lets the tool catalogue teach the
    # model the workflow instead of leaving it to guess.
    when_to_use: str = ""
    hidden: bool = False

    def schema(self) -> dict[str, Any]:
        return {"type": "function",
                "function": {"name": self.name,
                             "description": self.description.strip(),
                             "parameters": self.parameters or {"type": "object",
                                                               "properties": {}}}}


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self.calls: list[dict[str, Any]] = []
        self.consecutive_failures: dict[str, int] = {}

    # ------------------------------------------------------------ management
    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"duplicate tool name: {spec.name}")
        self._tools[spec.name] = spec

    def tool(self, fn: Callable[..., ToolResult], *, name: str, description: str,
             parameters: dict[str, Any] | None = None, tier: Tier = Tier.READ,
             category: str = "misc", requires: tuple[str, ...] = (),
             when_to_use: str = "", hidden: bool = False) -> ToolSpec:
        spec = ToolSpec(name=name, description=description, parameters=parameters or {},
                        handler=fn, tier=tier, category=category, requires=requires,
                        when_to_use=when_to_use, hidden=hidden)
        self.register(spec)
        return spec

    def extend(self, specs: list[ToolSpec]) -> None:
        for s in specs:
            if s.name not in self._tools:
                self.register(s)

    def unregister(self, name: str) -> None:
        self._tools.pop(name, None)

    # --------------------------------------------------------------- queries
    def names(self, include_hidden: bool = False) -> list[str]:
        return sorted(n for n, s in self._tools.items() if include_hidden or not s.hidden)

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def schemas(self, only: list[str] | None = None) -> list[dict[str, Any]]:
        return [s.schema() for n, s in sorted(self._tools.items())
                if not s.hidden and (only is None or n in only)]

    def by_category(self) -> dict[str, list[ToolSpec]]:
        out: dict[str, list[ToolSpec]] = {}
        for s in self._tools.values():
            if not s.hidden:
                out.setdefault(s.category, []).append(s)
        for v in out.values():
            v.sort(key=lambda s: s.name)
        return out

    def tier_of(self, name: str) -> Tier:
        s = self._tools.get(name)
        return s.tier if s else Tier.RISK

    def scope(self, only: list[str] | None = None, owner: str = "this") -> "ToolScope":
        """A view of this registry restricted to `only` — one role's toolkit.

        `None` is the whole table, which is what an interactive shell and the CLI lanes get.
        """
        return ToolScope(self, only=only, owner=owner)

    def note_failure(self, fp: str) -> int:
        self.consecutive_failures[fp] = self.consecutive_failures.get(fp, 0) + 1
        return self.consecutive_failures[fp]

    def note_success(self) -> None:
        self.consecutive_failures.clear()

    def failures_for(self, fp: str) -> int:
        return self.consecutive_failures.get(fp, 0)

    def reset_counters(self) -> None:
        self.consecutive_failures.clear()

    # --------------------------------------------------------------- running
    def call(self, name: str, args: dict[str, Any], *,
             caps: Any = None, on_progress: Callable[[str], None] | None = None,
             approval_granted: bool = False) -> ToolResult:
        """Single entry point. Never raises: an exception becomes a tool error."""
        t0 = time.time()
        spec = self._tools.get(name)
        if spec is None:
            near = ", ".join(self.names()[:12])
            err = f"unknown tool '{name}'. Available: {near}"
            return ToolResult(False, error=err, kind="unknown-tool",
                              fingerprint=fingerprint(name, err, "unknown-tool"))
        if caps is not None:
            for cap in spec.requires:
                if not caps.have(cap):
                    err = f"toolchain '{cap}' is not available on this host"
                    return ToolResult(False, error=err, kind="unavailable",
                                      hint=caps.install_hint(cap),
                                      fingerprint=fingerprint(name, err, "unavailable"))
        try:
            res = spec.handler(**(args or {}))
            if not isinstance(res, ToolResult):
                res = ToolResult(True, content=str(res))
            res.duration_s = time.time() - t0
            if not res.fingerprint:
                # `res.failure`, never `res.error`: the engine lanes build their diagnostics into
                # `content` and leave `error` empty, so fingerprinting the empty field gave every
                # failure of one tool+kind the *same* fingerprint — measured on the 2026-12-07 run,
                # where a genuine `op=create needs --type` FAIL and a later PASS-billed-as-failed
                # both hashed to `0fe9406317b9` and the breaker halted a healthy session for "the
                # same error twice" when the two diagnoses had nothing in common. The circuit's own
                # fallback (`result.fingerprint or fingerprint(tool, result.failure, …)`) was written
                # for exactly this and was dead code: the registry always pre-set the field, so the
                # fallback never ran. One string, both sides (AGENTS rule 3).
                res.fingerprint = fingerprint(name, res.failure, res.kind) if not res.ok else ""
            if res.ok:
                self.note_success()
            else:
                self.note_failure(res.fingerprint)
        except ToolError as exc:
            res = ToolResult(False, error=str(exc), kind=exc.kind, hint=exc.hint,
                             duration_s=time.time() - t0)
            res.fingerprint = fingerprint(name, str(exc), exc.kind)
            self.note_failure(res.fingerprint)
        except TypeError as exc:                       # bad tool args from the model
            # The message has to teach the call, not just refuse it (AGENTS rule 3: the model reads
            # the hint). Observed live: a role called `docs_read` with a key the handler never had,
            # was told to "match the declared JSON schema" — which it cannot do from memory — and
            # retried shapes until the same-error breaker took the session. Naming the accepted keys
            # and the offending one is what makes the second attempt a different attempt.
            spec = self.get(name)
            props = sorted(((getattr(spec, "parameters", None) or {}).get("properties") or {}).keys()) \
                if spec is not None else []
            sent = sorted((args or {}).keys())
            accepts = ", ".join(props) or "(no arguments)"
            msg = (f"invalid arguments for {name}: {exc}. {name} accepts: {accepts}"
                   + (f"; you sent: {', '.join(sent)}" if sent else ""))
            res = ToolResult(False, error=msg, kind="bad-arguments",
                             hint=(f"re-issue `{name}` with only these arguments: {accepts}"
                                   + (f" (remove {', '.join(sorted(set(sent) - set(props)))})"
                                      if props and sent else "")),
                             duration_s=time.time() - t0)
            res.fingerprint = fingerprint(name, msg, "bad-arguments")
            self.note_failure(res.fingerprint)
        except SafetyViolation as exc:
            # A guard refusing is a *decision*, not a bug. It used to fall into the crash branch, so
            # the operator's feed printed a Python traceback for the sandbox working correctly (live
            # run: a profile pass that could have opened a window), and the model was handed
            # "Internal tool failure; try a different approach" for what was actually an instruction
            # it could follow. Same shape as every other refusal: reason first, then the fix.
            log.warning("tool %s refused by safety: %s", name, exc)
            msg = f"{type(exc).__name__}: {exc}"
            res = ToolResult(False, error=msg, kind="refused",
                             hint="The guard's refusal is the answer — change the call, not the "
                                  "guard. The reason above names what it wanted.",
                             duration_s=time.time() - t0)
            res.fingerprint = fingerprint(name, msg, "refused")
            self.note_failure(res.fingerprint)
        except Exception as exc:                        # noqa: BLE001 - keep the loop alive
            log.exception("tool %s crashed", name)
            msg = f"{type(exc).__name__}: {exc}"
            res = ToolResult(False, error=msg, kind="tool-crash",
                             hint="Internal tool failure; try a different approach or report it.",
                             duration_s=time.time() - t0,
                             meta={"traceback": traceback.format_exc(limit=6)})
            res.fingerprint = fingerprint(name, msg, "tool-crash")
            self.note_failure(res.fingerprint)
        self.calls.append({"tool": name, "ok": res.ok, "kind": res.kind,
                           "fp": res.fingerprint, "dur": res.duration_s,
                           "ts": time.time(), "args": _shrink(args)})
        if len(self.calls) > 500:
            del self.calls[:100]
        return res


class ToolScope:
    """One role's own view of the toolkit: outside it, a tool is neither visible nor callable.

    The factory's roles used to be *told* what they could not do and then handed the whole
    registry's schemas anyway — and the system prompt advertised every registered tool under
    "the only capabilities you have". So a reviewer reached for `godot_cli_inspect`, which it had
    never been given, spent a turn on a `role-scope` refusal, and printed a 0.0s failure line for
    the operator to read. A capability boundary written in prose is a request; this is the same
    boundary as a data structure:

    * `schemas()` / `names()` / `by_category()` — the model can only ever be **shown** its own tools,
      so it never learns the names of the ones it is not allowed to want;
    * `get()` / `call()` — it can only ever **run** them; an out-of-scope name resolves to nothing
      here, so there is no path from a hallucinated call to somebody else's handler.

    A *view*, not a copy: handlers, tiers, the call log and the failure counters stay shared with
    the registry, so a scope cannot fork the circuit breaker's memory or drift from the live table.
    """

    def __init__(self, registry: "ToolRegistry", only: list[str] | None = None,
                 owner: str = "this") -> None:
        self._reg = registry
        self.only: list[str] | None = None if only is None else [str(n) for n in only]
        self.owner = owner or "this"

    def __repr__(self) -> str:
        return f"<ToolScope {self.owner} {'all' if self.only is None else len(self.only)}>"

    @property
    def registry(self) -> "ToolRegistry":
        """The parent table. For operator diagnostics only — never on the model's path."""
        return self._reg

    # ------------------------------------------------------------ membership
    def allows(self, name: str) -> bool:
        return self.only is None or name in self.only

    def names(self, include_hidden: bool = False) -> list[str]:
        return [n for n in self._reg.names(include_hidden=include_hidden) if self.allows(n)]

    def get(self, name: str) -> ToolSpec | None:
        return self._reg.get(name) if self.allows(name) else None

    def tier_of(self, name: str) -> Tier:
        s = self.get(name)
        return s.tier if s else Tier.RISK

    def schemas(self) -> list[dict[str, Any]]:
        return self._reg.schemas(only=self.only)

    def by_category(self) -> dict[str, list[ToolSpec]]:
        out: dict[str, list[ToolSpec]] = {}
        for cat, specs in self._reg.by_category().items():
            keep = [s for s in specs if self.allows(s.name)]
            if keep:
                out[cat] = keep
        return out

    # --------------------------------------------------------------- refusal
    def handoff_route(self) -> str:
        """How this scope is allowed to say "not mine" — only routes it actually has.

        Telling a reviewer to `roadmap_skip` (which it does not hold) sends a refusal into a second
        refusal, which is the log spam this boundary is supposed to remove.
        """
        if self.allows("roadmap_skip") or self.allows("roadmap_add"):
            offers = []
            if self.allows("roadmap_add"):
                offers.append("roadmap_add the feature")
            if self.allows("roadmap_skip"):
                offers.append("roadmap_skip it with the reason")
            return " or ".join(offers) + ", and let the loop hand it over"
        return "state it in your final message and let the loop hand the work over"

    def refusal(self, name: str) -> ToolResult:
        """The one phrasing of "not yours", shared by the prompt and the runtime.

        The hint names the sanctioned route (hand the work over), because a refusal that only says
        no is a refusal the model retries under another name.
        """
        mine = ", ".join(sorted(self.names())) or "(none)"
        return ToolResult(
            False,
            error=f"{name} is outside the scope of the {self.owner} role",
            kind="role-scope",
            hint=f"your role's tools are: {mine}. Ask for the work to be handed to the role that "
                 f"owns {name} ({self.handoff_route()}) instead of reaching across the team",
            fingerprint=fingerprint(name, "outside role scope", "role-scope"))

    # ----------------------------------------------------------------- call
    def problem(self, name: str) -> ToolResult | None:
        """Why this name cannot run here, or `None` when it can.

        One phrasing shared by the view and by `Agent.execute_tool`, so a name that is not this
        role's is answered *before* the guard, the approval gate or the evidence gate — a tool the
        role does not have has no tier to approve and nothing to prove.
        """
        if not self.allows(name):
            return self.refusal(name)
        if self._reg.get(name) is None:
            # The names on offer must be *this scope's*: telling a scoped role about the whole
            # registry is how a refusal turns into a shopping list of tools it cannot use.
            err = (f"unknown tool '{name}'. Your tools are: "
                   f"{', '.join(sorted(self.names())) or '(none)'}")
            return ToolResult(False, error=err, kind="unknown-tool",
                              fingerprint=fingerprint(name, err, "unknown-tool"))
        return None

    def call(self, name: str, args: dict[str, Any], *, caps: Any = None,
             on_progress: Callable[[str], None] | None = None) -> ToolResult:
        bad = self.problem(name)
        if bad is not None:
            return bad
        return self._reg.call(name, args, caps=caps, on_progress=on_progress)


def _shrink(args: Any, n: int = 160) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in args.items():
        s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        # an excerpt of an argument the model sent has to say it is one, or the model reads its
        # own call back as complete and "fixes" a line that was never in front of anyone
        out[k] = diag.clip(s, n)
    return out
