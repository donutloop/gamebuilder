"""Tool framework: schema, dispatch, structured results, error fingerprints.

The registry is the seam between the model and the box. Three properties matter:

* **Typed tiering** — every tool declares a :class:`~gamebuilder.safety.guard.Tier`, and
  the shell gates `HEAVY`/`RISK` calls on approval + memory admission. No tool decides
  its own safety policy.
* **Structured failures** — a failed call returns a *fingerprint* the circuit breaker
  can compare, so "the same error twice" is a mechanical test, not a vibe check.
* **Capability gating** — Unity and Blender are not installed on this node. A missing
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
                       # the AAA lane (core/assets.py + core/art_direction.py): measured art facts,
                       # so a chip can say "tris 41,200" only when something actually counted them
                       # the lighting read-back: what the engine says the scene holds, not what
                       # someone asked it to hold
                       # the playtest's measured feel: freeze length, shake peak, what stayed unseen
                       "measured", "failed", "unevidenced", "instrumented", "checks",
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

    def to_message(self) -> str:
        if self.ok:
            return self.content
        parts = [f"[{self.kind or 'error'}] {self.error}"]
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
    all churn between two genuinely identical Unity failures, and a breaker that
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
    category: str = "misc"                 # fs | unity | blender | git | docs | memory | shell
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
                res.fingerprint = fingerprint(name, res.error, res.kind) if not res.ok else ""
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
            msg = f"invalid arguments for {name}: {exc}"
            res = ToolResult(False, error=msg, kind="bad-arguments",
                             hint="Re-issue the call matching the declared JSON schema.",
                             duration_s=time.time() - t0)
            res.fingerprint = fingerprint(name, msg, "bad-arguments")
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


def _shrink(args: Any, n: int = 160) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in args.items():
        s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        out[k] = (s[: n - 1] + "…") if len(s) > n else s
    return out
