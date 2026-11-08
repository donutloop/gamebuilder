"""Wire types for the OpenAI-compatible chat API.

Kept deliberately small and explicit: the model is the only thing in the system that
can end a turn, so the representation of "what the model said" has to be unambiguous
about content vs. reasoning vs. tool calls vs. why it stopped.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

ROLE_SYSTEM = "system"
ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_TOOL = "tool"


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str = "{}"          # raw JSON string exactly as streamed
    call_id: str = ""

    def args_dict(self) -> dict[str, Any]:
        try:
            val = json.loads(self.arguments or "{}")
        except json.JSONDecodeError:
            # A truncated tool payload is recoverable: the model gets a tool error
            # back and retries, which is cheaper than crashing the run.
            return {"__malformed_arguments__": self.arguments[:500]}
        return val if isinstance(val, dict) else {"__value__": val}

    def to_wire(self) -> dict[str, Any]:
        return {"id": self.id, "type": "function",
                "function": {"name": self.name, "arguments": self.arguments}}


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0

    @property
    def total(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @staticmethod
    def from_raw(raw: dict[str, Any] | None) -> "Usage":
        raw = raw or {}
        det = raw.get("completion_tokens_details") or {}
        pdet = raw.get("prompt_tokens_details") or {}
        return Usage(int(raw.get("prompt_tokens") or 0),
                     int(raw.get("completion_tokens") or 0),
                     int(det.get("reasoning_tokens") or 0),
                     int(pdet.get("cached_tokens") or 0))


@dataclass
class Message:
    role: str
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str = ""
    name: str = ""
    reasoning: str = ""                    # model's chain of thought (display + audit only)
    # OpenAI-style multimodal parts for a user turn: ready-to-send URLs (`data:` or http(s):).
    # The caller encodes and size-checks the image; the wire type stays dumb on purpose.
    images: list[str] = field(default_factory=list)
    # Bookkeeping, never sent to the wire:
    ts: float = 0.0
    usage: Usage | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    # ------------------------------------------------------------- factories
    @staticmethod
    def system(c: str) -> "Message":
        return Message(ROLE_SYSTEM, c)

    @staticmethod
    def user(c: str, images: list[str] | None = None, **meta: Any) -> "Message":
        return Message(ROLE_USER, c, images=list(images or []), meta=meta)

    @staticmethod
    def assistant(c: str = "", tool_calls: list[ToolCall] | None = None,
                  reasoning: str = "", usage: Usage | None = None) -> "Message":
        return Message(ROLE_ASSISTANT, c, tool_calls=tool_calls or [],
                       reasoning=reasoning, usage=usage)

    @staticmethod
    def tool_result(tool_call_id: str, content: str, name: str = "") -> "Message":
        return Message(ROLE_TOOL, content, tool_call_id=tool_call_id, name=name)

    # ---------------------------------------------------------------- wiring
    def is_compact(self) -> bool:
        return bool(self.meta.get("compaction"))

    def to_wire(self) -> dict[str, Any]:
        """OpenAI-shaped payload. `reasoning` is deliberately NOT sent — replaying a
        model's own chain of thought back to it as assistant text skews the next
        turn and wastes the very budget compaction is trying to save."""
        if self.role == ROLE_TOOL:
            return {"role": "tool", "tool_call_id": self.tool_call_id,
                    "content": self.content, **({"name": self.name} if self.name else {})}
        if self.role == ROLE_ASSISTANT and self.tool_calls:
            return {"role": "assistant", "content": self.content or None,
                    "tool_calls": [t.to_wire() for t in self.tool_calls]}
        if self.role == ROLE_USER and self.images:
            # A frame the model was never handed is the failure this branch exists for: a text-only
            # payload still comes back with a confident description of a picture that stayed on the
            # disk, which is worse than no answer at all. Parts array, or nothing.
            parts: list[dict[str, Any]] = []
            if self.content:
                parts.append({"type": "text", "text": self.content})
            parts.extend({"type": "image_url", "image_url": {"url": u}} for u in self.images)
            return {"role": self.role, "content": parts}
        return {"role": self.role, "content": self.content}

    def preview(self, n: int = 90) -> str:
        base = self.content or ("tool_calls:" + ",".join(t.name for t in self.tool_calls))
        base = base.replace("\n", " ").strip()
        return base[: n - 1] + "…" if len(base) > n else base


@dataclass
class ChatResult:
    message: Message
    finish_reason: str = "stop"
    usage: Usage = field(default_factory=Usage)
    model: str = ""
    wall_s: float = 0.0
    ttft_s: float = 0.0                 # time to first token
    attempts: int = 1
    aborted: bool = False
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and not self.aborted

    @property
    def tool_calls(self) -> list[ToolCall]:
        return self.message.tool_calls

    @property
    def text(self) -> str:
        return self.message.content


@dataclass
class StreamEvent:
    """What the UI gets while tokens and tool calls are arriving.

    `tool_end` carries the three fields a live view needs to answer "what is it doing right
    now": which tool just finished, whether it passed, and how long it took. Without a completion
    event the UI is blind for exactly the longest span of a turn — a Godot import or a Blender
    batch — so a running tool is indistinguishable from a wedged one.
    """

    kind: str                    # "delta" | "reasoning" | "tool_delta" | "tool_start" | "tool_end"
                                 # | "note" | "halt" | "usage" | "done" | "error"
    text: str = ""
    tool_name: str = ""
    usage: Usage | None = None
    finish_reason: str = ""
    # tool_end payload (defaults keep every existing emitter untouched)
    ok: bool = True
    # A whitelisted slice of the tool result's `data` (see ui/chips.CHIP_KEYS): enough for a
    # measured chip, bounded so the event stream never ships a whole diff to a terminal.
    data: dict[str, Any] = field(default_factory=dict)
    dur: float = 0.0
    reason: str = ""             # ToolResult.kind when the tool failed
