"""Async-in-spirit streaming client for the local OpenAI-compatible endpoint.

Design constraints, in priority order:

1. **Never wedge the host.** Requests are capped in flight at `MAX_NUM_SEQS` (4 by
   default). Fanning out past the server's batch slots does not buy throughput — it
   queues work onto a box that is co-tenanted with the very toolchain we are trying
   to compile on.
2. **Never lose a turn.** Every failure surfaces as a typed `LLMError` with a
   `kind`, so the agent loop can distinguish *compact and retry* (context overflow)
   from *back off* (429) from *give up* (4xx).
3. **Stream or die.** Token deltas reach `on_event` as they arrive: an interactive
   shell that renders only after `finish_reason` feels broken on a 20-cpu box that is
   also doing inference.
4. **The server is the token authority.** Reported usage is fed back into the
   estimator, and it is the reported `prompt_tokens` that the 70% compaction trigger
   reads — not our own guess.

Uses urllib, not requests: no third-party wheel required on the target node.
"""

from __future__ import annotations

import json
import logging
import random
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from ..config import LLMConfig
from ..safety import gpu                     # GPU admission: inference is device work too
from .models import ChatResult, Message, StreamEvent, ToolCall, Usage
from .tokens import TokenEstimator

log = logging.getLogger("gamebuilder.llm")


#: observers of "why is this request still not answered" (the unattended feed attaches). The
#: client must not import the UI, and the UI must not have to thread a callback through every
#: harness that ever builds a client — so this is a module sink, the same shape as the GPU seat.
_WAIT_HOOKS: list[Callable[[str], None]] = []


def attach_wait_hook(hook: Callable[[str], None]) -> None:
    if hook not in _WAIT_HOOKS:
        _WAIT_HOOKS.append(hook)


def detach_wait_hook(hook: Callable[[str], None]) -> None:
    if hook in _WAIT_HOOKS:
        _WAIT_HOOKS.remove(hook)


def note_wait(reason: str) -> bool:
    """Why are we still waiting? `""` means the question is answered. Never raises into the loop.

    Returns whether a UI was listening. The retry is logged at WARNING only when nobody was: the
    operator watching a live run already reads it on the role's line, and the same sentence twice
    — once as state, once as a log line — is two lines to say one fact.
    """
    told = False
    for hook in list(_WAIT_HOOKS):
        try:
            hook(reason)
            told = True
        except Exception:                                       # noqa: BLE001 - the request outranks the screen
            log.debug("wait hook failed", exc_info=True)
    return told


class LLMError(Exception):
    """Typed transport/model failure. `kind` is what the loop branches on."""

    def __init__(self, message: str, kind: str = "unknown", status: int | None = None,
                 retryable: bool = False, body: str = ""):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.retryable = retryable
        self.body = body

    def __str__(self) -> str:  # pragma: no cover - debug aid
        return f"[{self.kind}] {super().__str__()}"


class ContextOverflow(LLMError):
    def __init__(self, message: str, body: str = ""):
        super().__init__(message, kind="context-overflow", status=400,
                         retryable=False, body=body)


_OVERFLOW_HINTS = (
    "maximum context length", "context length exceeded", "reduce the length",
    "prompt is too long", "exceeds the model", "max_model_len", "input length and",
)


def _is_overflow(text: str) -> bool:
    low = text.lower()
    return any(h in low for h in _OVERFLOW_HINTS)


@dataclass
class _Accumulator:
    """Reassembles a streamed assistant turn, including fragmented tool calls."""

    content: list[str]
    reasoning: list[str]
    calls: dict[int, dict[str, str]]

    def __init__(self) -> None:
        self.content = []
        self.reasoning = []
        self.calls = {}

    def merge_tool_delta(self, deltas: Iterable[dict[str, Any]]) -> list[tuple[int, str]]:
        """Returns [(index, 'name'|'arguments'|'id')] for UI feedback."""
        touched: list[tuple[int, str]] = []
        for d in deltas:
            idx = int(d.get("index") or 0)
            slot = self.calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
            cid = d.get("id")
            if cid:
                # vLLM emits a fresh id per fragment; keep the first non-empty one.
                if not slot["id"]:
                    slot["id"] = str(cid)
                touched.append((idx, "id"))
            fn = d.get("function") or {}
            if fn.get("name"):
                slot["name"] += str(fn["name"])
                touched.append((idx, "name"))
            if fn.get("arguments"):
                slot["arguments"] += str(fn["arguments"])
                touched.append((idx, "arguments"))
        return touched

    def build(self) -> tuple[str, str, list[ToolCall]]:
        calls: list[ToolCall] = []
        for idx in sorted(self.calls):
            s = self.calls[idx]
            if not s["name"] and not s["arguments"]:
                continue
            args = s["arguments"].strip()
            if not args:
                args = "{}"
            calls.append(ToolCall(id=s["id"] or f"call_{idx}", name=s["name"], arguments=args))
        return "".join(self.content), "".join(self.reasoning), calls


class LLMClient:
    def __init__(self, cfg: LLMConfig, estimator: TokenEstimator | None = None,
                 gate=None):
        """`gate` is the MemoryWatchdog: an optional pre-flight check so we do not add
        inference pressure while the box is already at the memory floor."""
        self.cfg = cfg
        self.est = estimator or TokenEstimator()
        self.gate = gate
        self._sem = threading.Semaphore(max(1, int(cfg.max_concurrency)))
        self._hdr = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if cfg.api_key:
            self._hdr["Authorization"] = f"Bearer {cfg.api_key}"
        self.total_requests = 0
        self.total_usage = Usage()
        self.last_error: str = ""
        self._closed = False

    # ------------------------------------------------------------------ misc
    def url(self, path: str) -> str:
        return f"{self.cfg.base_url.rstrip('/')}/{path.lstrip('/')}"

    def health(self, timeout: float = 4.0) -> tuple[bool, str]:
        try:
            req = urllib.request.Request(self.url("models"), headers=self._hdr)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            ids = [m.get("id") for m in data.get("data", [])]
            if self.cfg.model in ids:
                return True, f"{self.cfg.model} ready ({len(ids)} models)"
            if ids:
                return True, f"serving {ids} — requested '{self.cfg.model}' not listed"
            return False, "empty model list"
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    def model_info(self, timeout: float = 6.0) -> dict[str, Any]:
        try:
            req = urllib.request.Request(self.url("models"), headers=self._hdr)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            for m in data.get("data", []):
                if m.get("id") == self.cfg.model:
                    return {"id": m.get("id"), "root": m.get("root"),
                            "max_model_len": (m.get("permission") or [{}])[0].get("max_model_len")}
        except Exception:
            pass
        return {}

    def close(self) -> None:
        self._closed = True

    @staticmethod
    def _normalise_system(messages: list[Message]) -> list[Message]:
        """Collapse extra system messages into the first one.

        vLLM's qwen template answers HTTP 400 "System message must be at the beginning" for a
        second system message, and that failure only appears once the whole stack is aimed at a
        live server — so the transport enforces it. Merging is lossless: system turns here are
        regenerated per request, and one 400 otherwise kills the entire run.
        """
        head: Message | None = None
        out: list[Message] = []
        for m in messages:
            if m.role == "system":
                if head is None:
                    head = Message.system(m.content)
                    out.append(head)
                else:
                    head.content = f"{head.content}\n\n{m.content}"
                continue
            out.append(m)
        return out

    # -------------------------------------------------------------- payload
    def build_payload(self, messages: list[Message], tools: list[dict] | None,
                      stream: bool, thinking: bool | None,
                      tool_choice: str | dict, max_tokens: int | None,
                      extra: dict[str, Any] | None) -> dict[str, Any]:
        c = self.cfg
        messages = self._normalise_system(messages)
        payload: dict[str, Any] = {
            "model": c.model,
            "messages": [m.to_wire() for m in messages],
            "max_tokens": int(max_tokens or c.max_completion_tokens),
            "temperature": float(c.temperature),
            "stream": bool(stream),
        }
        if stream:
            # Without this the streamed response carries no usage and the compaction
            # trigger would be flying blind on the only number that matters.
            payload["stream_options"] = {"include_usage": True}
        if c.top_p is not None:
            payload["top_p"] = float(c.top_p)
        if c.top_k is not None:
            payload["top_k"] = int(c.top_k)
        if c.presence_penalty:
            payload["presence_penalty"] = float(c.presence_penalty)
        if c.frequency_penalty:
            payload["frequency_penalty"] = float(c.frequency_penalty)
        if c.seed is not None:
            payload["seed"] = int(c.seed)
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice
            payload["parallel_tool_calls"] = True
        if extra:
            payload.update(extra)

        think = c.enable_thinking if thinking is None else bool(thinking)
        style = c.thinking_style
        if style == "none":
            pass
        elif style == "chat_template_kwargs":
            payload.setdefault("chat_template_kwargs", {})["enable_thinking"] = think
        elif style == "enable_thinking":
            payload["enable_thinking"] = think
        else:  # auto — cover both known shapes, verified live on this endpoint
            payload["chat_template_kwargs"] = {**(payload.get("chat_template_kwargs") or {}),
                                               "enable_thinking": think}
            payload["enable_thinking"] = think
        return payload

    # ------------------------------------------------------------------ chat
    def chat(self, messages: list[Message], tools: list[dict] | None = None,
             on_event: Callable[[StreamEvent], None] | None = None,
             abort: threading.Event | None = None,
             thinking: bool | None = None,
             tool_choice: str | dict = "auto",
             max_tokens: int | None = None,
             extra: dict[str, Any] | None = None) -> ChatResult:
        if self._closed:
            raise LLMError("client closed", kind="closed")
        if self.gate is not None:
            verdict = self.gate.admission(0.5, tier="critical")
            if not verdict.allowed:
                raise LLMError(f"host memory guard: {verdict.reason}", kind="host-memory",
                               retryable=True)

        payload = self.build_payload(messages, tools, stream=True, thinking=thinking,
                                     tool_choice=tool_choice, max_tokens=max_tokens,
                                     extra=extra)
        est = self.est.messages(messages) + self.est.tools(tools or [])

        last_exc: LLMError | None = None
        for attempt in range(1, self.cfg.max_retries + 2):
            if abort is not None and abort.is_set():
                return ChatResult(message=Message.assistant(""), aborted=True)
            try:
                with self._sem:
                    # Inference is GPU work: while this stream is open, heavy device passes queue
                    # behind it (and vice versa) instead of stacking on the one GB10 — M-GPU.
                    gpu.note_completion_start()
                    try:
                        res = self._stream_once(payload, on_event, abort)
                    finally:
                        gpu.note_completion_end()
                note_wait("")
                res.attempts = attempt
                if res.usage and res.usage.prompt_tokens:
                    self.est.calibrate(est, res.usage.prompt_tokens)
                self.total_requests += 1
                self.total_usage.prompt_tokens += res.usage.prompt_tokens
                self.total_usage.completion_tokens += res.usage.completion_tokens
                self.total_usage.reasoning_tokens += res.usage.reasoning_tokens
                self.last_error = ""
                return res
            except ContextOverflow:
                raise
            except LLMError as exc:
                last_exc = exc
                self.last_error = str(exc)
                if not exc.retryable or attempt > self.cfg.max_retries:
                    raise
                delay = min(self.cfg.retry_max_delay_s,
                            self.cfg.retry_base_delay_s * (2 ** (attempt - 1)))
                delay *= 0.6 + 0.8 * random.random()
                shown = note_wait(f"{exc.kind} · retry {attempt}/{self.cfg.max_retries} "
                                  f"in {delay:.0f}s")
                if shown:
                    log.debug("llm %s (attempt %d/%d) — retrying in %.1fs",
                              exc.kind, attempt, self.cfg.max_retries, delay)
                else:
                    log.warning("llm %s (attempt %d/%d) — retrying in %.1fs",
                                exc.kind, attempt, self.cfg.max_retries, delay)
                if abort is not None:
                    if abort.wait(delay):
                        return ChatResult(message=Message.assistant(""), aborted=True)
                else:
                    time.sleep(delay)
        assert last_exc is not None
        raise last_exc

    # ------------------------------------------------------------- streaming
    def _stream_once(self, payload: dict[str, Any],
                     on_event: Callable[[StreamEvent], None] | None,
                     abort: threading.Event | None) -> ChatResult:
        t0 = time.time()
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self.url("chat/completions"), data=body,
                                     headers=dict(self._hdr), method="POST")
        acc = _Accumulator()
        usage = Usage()
        finish = ""
        model = payload.get("model", "")
        ttft = 0.0
        raw_buf = ""
        # An idle ceiling that survives a chatty, unproductive stream. `request_timeout_s` is the
        # socket's own read timeout and only bites when *no* bytes arrive; a server that dribbles out
        # keep-alive comments (or `data:` frames with nothing in them) keeps that timer reset and the
        # run waits forever — on `snake_03122026` two sessions sat 742 s and 900 s in exactly that
        # state and the loop, correctly, was still waiting. Progress is measured in *useful* events
        # (content, reasoning, tool arguments): the ceiling bounds the silence between them, and a
        # breach is a retryable transport fault, so the existing ladder re-asks instead of the run
        # hanging. Absence of a configured bound (0) means "as before", for an operator who wants the
        # socket timeout to be the only governor.
        idle_limit = max(0.0, float(getattr(self.cfg, "idle_event_timeout_s", 0.0) or 0.0))
        first_limit = max(0.0, float(getattr(self.cfg, "first_token_timeout_s", 0.0) or 0.0))
        last_useful = t0

        try:
            resp = urllib.request.urlopen(
                req, timeout=self.cfg.request_timeout_s)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:1200]
            except Exception:
                pass
            retry = exc.code in (408, 409, 429, 500, 502, 503, 504, 529)
            if exc.code in (400, 413, 422) and _is_overflow(detail):
                raise ContextOverflow(f"context limit hit: {detail[:300]}", detail) from exc
            raise LLMError(f"HTTP {exc.code}: {detail[:400] or exc.reason}",
                           kind=f"http-{exc.code}", status=exc.code,
                           retryable=retry, body=detail) from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            raise LLMError(f"endpoint unreachable ({self.cfg.base_url}): {exc}",
                           kind="unreachable", retryable=True) from exc

        try:
            for raw in resp:
                if abort is not None and abort.is_set():
                    break
                now = time.time()
                limit = first_limit if not ttft else idle_limit
                if limit and (now - last_useful) > limit:
                    raise LLMError(
                        f"stream produced nothing useful for {now - last_useful:.1f}s "
                        f"(bound {limit:.0f}s"
                        + (" — still waiting for the first token" if not ttft
                           else " — no token, no reasoning, no tool call")
                        + ")",
                        kind="stalled", retryable=True)
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if not line:
                    continue
                if line.startswith(":"):            # SSE keep-alive comment
                    continue
                if not line.startswith("data:"):
                    raw_buf += line[:500]
                    continue
                chunk = line[5:].strip()
                if chunk == "[DONE]":
                    break
                try:
                    obj = json.loads(chunk)
                except json.JSONDecodeError:
                    continue
                if obj.get("model"):
                    model = obj["model"]
                if obj.get("usage"):
                    usage = Usage.from_raw(obj["usage"])
                    self.est.note_usage(usage.prompt_tokens)
                    if on_event:
                        on_event(StreamEvent("usage", usage=usage))
                choices = obj.get("choices") or []
                if not choices:
                    continue
                ch = choices[0]
                if ch.get("finish_reason"):
                    finish = ch["finish_reason"]
                delta = ch.get("delta") or {}

                rdelta = delta.get("reasoning")
                if rdelta is None:
                    rdelta = delta.get("reasoning_content")
                if rdelta:
                    last_useful = time.time()
                    acc.reasoning.append(str(rdelta))
                    if on_event:
                        on_event(StreamEvent("reasoning", text=str(rdelta)))

                piece = delta.get("content")
                if piece:
                    last_useful = time.time()
                    if not ttft:
                        ttft = time.time() - t0
                    acc.content.append(str(piece))
                    if on_event:
                        on_event(StreamEvent("delta", text=str(piece)))

                if delta.get("tool_calls"):
                    last_useful = time.time()
                    if not ttft:
                        ttft = time.time() - t0
                    touched = acc.merge_tool_delta(delta["tool_calls"])
                    if on_event:
                        for idx, what in touched:
                            if what == "name":
                                on_event(StreamEvent("tool_delta",
                                                     tool_name=acc.calls[idx]["name"]))
                            elif what == "arguments":
                                on_event(StreamEvent("tool_delta",
                                                     tool_name=acc.calls[idx]["name"],
                                                     text=acc.calls[idx]["arguments"]))
        except urllib.error.HTTPError as exc:  # pragma: no cover - mid-stream failure
            raise LLMError(f"stream aborted: HTTP {exc.code}", kind="stream",
                           status=getattr(exc, "code", None), retryable=True) from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            raise LLMError(f"stream broken: {exc}", kind="stream", retryable=True) from exc
        finally:
            try:
                resp.close()
            except Exception:
                pass

        content, reasoning, calls = acc.build()
        if not content and not calls and not reasoning and raw_buf and _is_overflow(raw_buf):
            raise ContextOverflow(raw_buf[:300], raw_buf)
        aborted = bool(abort and abort.is_set())
        if not calls and finish == "" and not content and not reasoning and not aborted:
            raise LLMError("empty response from endpoint", kind="empty", retryable=True)

        msg = Message.assistant(content, tool_calls=calls, reasoning=reasoning, usage=usage)
        return ChatResult(message=msg, finish_reason=finish or "stop", usage=usage,
                          model=model, wall_s=time.time() - t0, ttft_s=ttft, aborted=aborted)

    # --------------------------------------------------------------- helpers
    def complete(self, prompt: str, system: str = "", thinking: bool | None = None,
                 max_tokens: int | None = None,
                 extra: dict[str, Any] | None = None,
                 images: list[str] | None = None) -> ChatResult:
        """One-shot completion (no tools). `extra` is the escape hatch structured-output
        callers need — `response_format` for strict json_schema plans — and it must be
        forwarded here as well as in `chat`, or a caller asking for strict JSON silently
        gets prose and the lane looks green while producing nothing.

        `images` are ready-to-send URLs (`data:` or http) attached as multimodal parts on the
        user turn. A vision call that silently degraded to text would still return a fluent
        description of a frame nobody sent, so the caller must see the parts on the wire.
        """
        msgs = ([Message.system(system)] if system else []) + [Message.user(prompt,
                                                                            images=images)]
        return self.chat(msgs, tools=None, thinking=thinking, max_tokens=max_tokens,
                         extra=extra)
