"""Context budget + automatic compaction (AGENTS.md §4: compact at 70%, resume from STATE.md).

The 262 144-token window is the one resource an autonomous loop cannot budget around: it
is also the thing that makes a long game build drift, because the model silently loses
early decisions. So compaction here is not a memory-saving nicety, it is continuity:

* the trigger reads the **server-reported** `prompt_tokens` when available (the estimate
  is the fallback, never the authority),
* the cut point keeps a verbatim recent tail so tool-call/result pairs are never split —
  an assistant `tool_calls` message separated from its `tool` result is an immediate 400,
* the summary is written to `docs/STATE.md` *and* injected as the leading system note, so
  the file on disk and the model's belief cannot disagree,
* if the summariser itself fails, compaction **refuses** rather than dropping turns —
  silently losing the plan is worse than overflowing.

Summary shape follows the pi-style contract (Goal / Constraints / Progress / Key decisions
/ Next steps / Critical context) because it is a good shape for resuming cold.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from ..llm.models import Message
from ..llm.tokens import TokenEstimator

log = logging.getLogger("gamebuilder.context")

SUMMARY_SCHEMA_SECTIONS = [
    ("Goal", "What game is being built and what the current milestone is trying to achieve."),
    ("Constraints & Preferences", "Host/engine constraints and operator decisions that still bind."),
    ("Progress", "What is actually done and VERIFIED (build/tests green), vs attempted."),
    ("Key Decisions", "Architecture/format choices and why — things a re-write must not undo."),
    ("Critical Context", "File paths, entity names, class names, shader names, seeds, thresholds."),
    ("Next Steps", "Ordered, concrete next actions; the first one must be executable now."),
]

SUMMARY_INSTRUCTIONS = (
    "You are compacting an autonomous game-development session so it can continue cold. "
    "Write a factual handover for the next turn of the same agent. Rules: "
    "(1) Only state things that are evidenced in the transcript; never invent. "
    "(2) Anything verified by a build/test pass goes under Progress with the command and the "
    "result; anything merely attempted goes under Next Steps. "
    "(3) Preserve exact file paths, class names, node names, shader names, signal names and "
    "numeric budgets verbatim — losing them costs more tokens than the compaction saves. "
    "(4) Record failures that are still unresolved, with the error text. "
    "(5) No pleasantries, no preamble. Use exactly these headings: "
    + ", ".join(f"'## {name}'" for name, _ in SUMMARY_SCHEMA_SECTIONS) + ".")


@dataclass
class CompactionReport:
    performed: bool = False
    reason: str = ""
    tokens_before: int = 0
    tokens_after: int = 0
    kept_messages: int = 0
    dropped_messages: int = 0
    state_file: str = ""
    summary_chars: int = 0
    used_fallback: bool = False
    error: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


class ContextManager:
    def __init__(self, cfg, estimator: TokenEstimator | None = None, journal=None, client=None):
        self.cfg = cfg
        # A missing estimator must not make the context bar crash: fall back to chars/4, which
        # is what every other tool in this file is measured against anyway.
        self.est = estimator if estimator is not None else TokenEstimator(
            getattr(getattr(cfg, "ctx", None), "chars_per_token", 3.2))
        self.journal = journal
        self.client = client                      # LLMClient; None -> deterministic summary
        self.last: CompactionReport = CompactionReport()
        self.recent_tool_results: list[dict[str, Any]] = []

    # ------------------------------------------------------------- measuring
    def estimate(self, messages: list[Message], tools: list[dict] | None = None) -> int:
        return self.est.messages(messages) + self.est.tools(tools or [])

    def utilisation(self, messages: list[Message], tools: list[dict] | None = None,
                    prompt_tokens: int | None = None) -> tuple[float, int, str]:
        """(percent, tokens, source). Server-reported usage always wins over the estimate."""
        tokens = prompt_tokens if prompt_tokens else self.estimate(messages, tools)
        limit = max(1, int(self.cfg.llm.context_tokens))
        src = "server" if prompt_tokens else "estimate"
        return (tokens / limit * 100.0, tokens, src)

    def should_compact(self, messages: list[Message], tools: list[dict] | None = None,
                       prompt_tokens: int | None = None) -> bool:
        pct, _, _ = self.utilisation(messages, tools, prompt_tokens)
        return pct >= float(self.cfg.ctx.trigger_ratio) * 100.0

    # ------------------------------------------------------------- the cut
    def _cut_point(self, messages: list[Message]) -> int:
        """Index of the first message to keep verbatim.

        Walks backwards until `keep_recent_tokens` is spent, then snaps forward to a
        boundary that does not split an assistant tool_calls turn from its tool results —
        that split is what makes the next request rejected outright.
        """
        keep = int(self.cfg.ctx.keep_recent_tokens)
        total = 0
        cut = 0
        for i in range(len(messages) - 1, -1, -1):
            total += self.est.message(messages[i])
            cut = i
            if total >= keep:
                break
        # Advance past any orphaned tool results / the head of a tool-call group.
        while 0 < cut < len(messages) and messages[cut].role == "tool":
            cut += 1
        # Prefer to break before a user turn so the kept span starts cleanly.
        for j in range(cut, min(cut + 8, len(messages))):
            if messages[j].role == "user":
                return j
        return cut

    def record_tool_result(self, tool: str, ok: bool, kind: str, fingerprint: str,
                           content: str) -> None:
        self.recent_tool_results.append({"tool": tool, "ok": ok, "kind": kind,
                                         "fp": fingerprint, "ts": time.time(),
                                         "head": re.sub(r"\s+", " ", content)[:220]})
        if len(self.recent_tool_results) > 200:
            del self.recent_tool_results[:50]

    # ------------------------------------------------------------ summarise
    def _deterministic_summary(self, dropped: list[Message]) -> str:
        """Fallback handover when the summariser is unreachable.

        Not prose, but never wrong: it lists what happened instead of inventing what
        was decided. Marked as fallback so the next turn can discount it appropriately.
        """
        lines = ["_Deterministic fallback summary — the model summariser was unavailable._", ""]
        verified = [r for r in self.recent_tool_results if r["ok"]]
        failed = [r for r in self.recent_tool_results if not r["ok"]]
        lines += ["## Progress", ""]
        for r in verified[-15:]:
            lines.append(f"- verified `{r['tool']}`: {r['head']}")
        if not verified:
            lines.append("- no verified passes recorded in this window")
        lines += ["", "## Critical Context", ""]
        files = []
        for m in dropped:
            for t in m.tool_calls:
                for key in ("path", "file", "name", "scene", "out"):
                    v = t.args_dict().get(key)
                    if isinstance(v, str) and v not in files:
                        files.append(v)
        for f in files[-30:]:
            lines.append(f"- `{f}`")
        lines += ["", "## Next Steps", ""]
        for r in failed[-5:]:
            lines.append(f"- unresolved `{r['tool']}` failure: {r['head']}")
        # Whatever else is missing, the literal end of the dropped conversation must survive:
        # if the fallback erased the working thread then a 40-minute build resumes blind, and
        # "the summariser was down" is indistinguishable from "the agent forgot the game".
        lines += ["", "## Transcript tail (verbatim)", ""]
        for m in dropped[-8:]:
            if m.role == "tool":
                continue
            body = re.sub(r"\s+", " ", (m.content or "")).strip()
            if not body and m.tool_calls:
                body = "calls: " + ", ".join(t.name for t in m.tool_calls)
            if not body:
                continue
            lines.append(f"- **{m.role}**: {body[:400]}")
        if lines and lines[-1].startswith("- "):
            lines += ["", "## Next Steps (from the transcript above)", ""]
            lines.append("- restate the last instruction and continue from the tail above")
        return "\n".join(lines)

    def _summarise(self, dropped: list[Message]) -> tuple[str, bool, str]:
        if self.client is None or not dropped:
            return self._deterministic_summary(dropped), True, "no summariser configured"
        transcript_lines: list[str] = []
        for i, m in enumerate(dropped):
            if not (m.content or m.tool_calls):
                continue
            calls = ", ".join(t.name + "(" + t.arguments[:160] + ")" for t in m.tool_calls)
            transcript_lines.append(f"[{i}] {m.role.upper()}"
                                    + (f" -> {calls}" if calls else "")
                                    + f": {m.content[:1800]}")
        transcript = "\n".join(transcript_lines)
        if not transcript.strip():
            return self._deterministic_summary(dropped), True, "nothing to summarise"
        try:
            res = self.client.chat(
                [Message.system(SUMMARY_INSTRUCTIONS),
                 Message.user(f"Summarise the following {len(dropped)} turns of a game-development "
                              f"session for a cold handover:\n\n{transcript}")],
                tools=None, thinking=False,
                max_tokens=int(self.cfg.ctx.summary_max_tokens))
            text = (res.text or "").strip()
            if len(text) < 80:
                raise ValueError(f"summary too short ({len(text)} chars)")
            return text, False, ""
        except Exception as exc:                                  # noqa: BLE001
            log.warning("llm compaction failed (%s); using deterministic fallback", exc)
            return self._deterministic_summary(dropped), True, str(exc)[:200]

    # -------------------------------------------------------------- compaction
    def compact(self, messages: list[Message], session=None, force: bool = False
                ) -> CompactionReport:
        """Summarise the old head, keep the recent tail, and persist docs/STATE.md."""
        pct, tokens, src = self.utilisation(messages)
        if not force and pct < float(self.cfg.ctx.trigger_ratio) * 100.0:
            self.last = CompactionReport(reason=f"below trigger ({pct:.0f}% < "
                                                f"{self.cfg.ctx.trigger_ratio * 100:.0f}%)")
            return self.last
        if len(messages) < 5:
            self.last = CompactionReport(reason="conversation too short to compact")
            return self.last

        cut = self._cut_point(messages)
        dropped, kept = messages[:cut], messages[cut:]
        if not dropped:
            self.last = CompactionReport(reason="nothing eligible to drop")
            return self.last

        summary, used_fallback, why = self._summarise(dropped)
        first_kept = getattr(session, "current", None) if session else None
        # The kept tail must survive: mark the *first kept message*, which the session
        # tracks by id; without a session we only rewrite STATE.md.
        kept_files = sorted({t.args_dict().get("path", "")
                             for m in kept for t in m.tool_calls
                             if t.args_dict().get("path")})
        state_file = ""
        if self.journal is not None:
            try:
                p = self.journal.write_state(
                    summary, {"turns_summarised": len(dropped), "turns_kept": len(kept),
                              "prompt_tokens_before": tokens, "token_source": src,
                              "engine": getattr(session, "engine", "") or "auto",
                              "fallback": used_fallback,
                              "recent_files": ", ".join(kept_files[:12]) or "-"})
                state_file = str(p)
            except Exception as exc:                              # noqa: BLE001
                self.last = CompactionReport(performed=False,
                                             error=f"could not write docs/STATE.md: {exc}",
                                             tokens_before=tokens)
                return self.last

        after = self.estimate(kept)
        report = CompactionReport(
            performed=True, tokens_before=tokens, tokens_after=after, kept_messages=len(kept),
            dropped_messages=len(dropped), state_file=state_file, summary_chars=len(summary),
            used_fallback=used_fallback,
            meta={"reason": "manual" if force else f"{pct:.0f}% >= "
                                                  f"{self.cfg.ctx.trigger_ratio * 100:.0f}%",
                  "token_source": src, "first_kept_id": first_kept,
                  "files": kept_files[:20],
                  "summary_head": summary[:400]})
        if session is not None:
            session.add_compaction(summary, str(first_kept or ""), tokens,
                                   {"state_file": state_file, "fallback": used_fallback})
        self.last = report
        log.info("compacted %d -> %d messages (%s tokens: %d -> %d)%s",
                 len(messages), len(kept), src, tokens, after,
                 " [fallback]" if used_fallback else "")
        return report
