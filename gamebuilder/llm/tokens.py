"""Token accounting.

`tiktoken` is not installed on this node and pulling it in would add a 9 MB wheel plus
a vocab download to a tool that must boot instantly on a shared box. Instead:

  * a cheap, stable chars/4-style estimator decides *budget* (when to compact),
  * the server's own reported `usage.prompt_tokens` is authoritative and, when
    present, is what the status bar and the 70% trigger act on,
  * the estimator keeps a self-calibrated ratio learned from that server truth, so
    the estimate is good enough to pre-flight a request without ever being trusted
    as the number of record.

The estimator is deliberately monotone and cache-friendly: it must not itself become
a memory or CPU cost inside the render loop.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass

from .models import Message

# Per-message framing overhead in the ChatML-family templates (role + punctuation).
MSG_OVERHEAD = 4
TOOL_SCHEMA_OVERHEAD = 8


class TokenEstimator:
    def __init__(self, chars_per_token: float = 3.4, clamp: tuple[float, float] = (0.45, 2.2)):
        self.chars_per_token = max(chars_per_token, 1.0)
        self.clamp = clamp
        self._lock = threading.Lock()
        self._ratio = 1.0
        self._samples = 0
        self._last_prompt_tokens = 0

    # ------------------------------------------------------------------ core
    def _raw_text(self, s: str) -> float:
        if not s:
            return 0.0
        ascii_n = sum(1 for ch in s if ord(ch) < 128)
        other = len(s) - ascii_n
        # CJK / emoji genuinely cost ~1 token per char; naive chars/4 undercounts them
        # badly, and the agent reads CJK scene files often.
        return ascii_n / self.chars_per_token + other * 1.15

    def text(self, s: str) -> int:
        return int(self._raw_text(s) * self._ratio)

    def message(self, m: Message) -> int:
        n = self._raw_text(m.content) + MSG_OVERHEAD
        for tc in m.tool_calls:
            n += self._raw_text(tc.name) + self._raw_text(tc.arguments) + 8
        return max(1, int(n * self._ratio))

    def messages(self, msgs: list[Message]) -> int:
        return sum(self.message(m) for m in msgs)

    def tools(self, schemas: list[dict]) -> int:
        if not schemas:
            return 0
        blob = json.dumps(schemas, separators=(",", ":"))
        return int((self._raw_text(blob) + TOOL_SCHEMA_OVERHEAD * len(schemas)) * self._ratio)

    # ------------------------------------------------------- server accuracy
    @property
    def last_prompt_tokens(self) -> int:
        return self._last_prompt_tokens

    def calibrate(self, estimated: int, observed_prompt_tokens: int) -> None:
        """Learn the estimator's error against ground truth reported by vLLM."""
        if estimated <= 20 or observed_prompt_tokens <= 20:
            return
        target = observed_prompt_tokens / estimated
        target = max(self.clamp[0], min(self.clamp[1], target))
        with self._lock:
            w = 0.25 if self._samples < 6 else 0.08       # settle fast, then hold
            self._ratio = self._ratio * (1 - w) + target * w
            self._samples += 1
            self._last_prompt_tokens = observed_prompt_tokens

    def note_usage(self, prompt_tokens: int) -> None:
        if prompt_tokens:
            self._last_prompt_tokens = prompt_tokens

    def context_pct(self, context_limit: int, prompt_tokens: int | None = None) -> float:
        pt = prompt_tokens if prompt_tokens is not None else self._last_prompt_tokens
        return (pt / context_limit * 100.0) if context_limit else 0.0

    @property
    def ratio(self) -> float:
        return self._ratio
