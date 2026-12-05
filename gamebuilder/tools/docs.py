"""Agent-facing tools for the four operational docs and for host state.

AGENTS.md makes `docs/GDD.md`, `docs/STATE.md`, `docs/ERRORS.md` and `docs/ASSETS.md`
part of the contract, so the agent needs first-class ways to read and extend them —
otherwise it invents a scratch file and the next compaction loses the plot.
"""

from __future__ import annotations

import json
from pathlib import Path

from ..safety.guard import Tier
from .base import ToolResult, ToolSpec


class DocTools:
    def __init__(self, journal, watchdog, caps, cfg):
        self.journal = journal
        self.wd = watchdog
        self.caps = caps
        self.cfg = cfg

    # ------------------------------------------------------------------ GDD
    #: What to tell a role when its document does not exist. The hint used to name
    #: `docs_state(content=...)`, a tool this registry has never shipped — and a hint is an
    #: instruction the model follows, so three roles in `Workspace/snake_03122026` spent nine calls
    #: between them on `docs_read(kind=state)` for a file the loop only ever writes at compaction,
    #: while the same facts sat in the shared brief they were handed for free (rule 18: `missing`
    #: and `absent` are different instructions, and neither one may name a door that is not there).
    _MISSING_HINT = {
        "gdd": "nothing to read: docs/GDD.md is written by the design phase. "
               "docs_write_gdd(content=…) or (section=…, body=…) creates or fills it",
        "state": "nothing to read, and nobody has written it: do not spend another call opening it. "
                 "What the loop knows about the project is already in your shared brief; write this "
                 "file yourself at close-out with docs_append(kind=\"state\", text=…) — what changed, "
                 "what is untested, what the next session needs to know",
        "errors": "nothing to read: the error log is written by the lanes that hit failures. "
                  "docs_append(kind=\"errors\", text=…) records one you just diagnosed",
        "assets": "nothing to read: the asset log is written by the art and library lanes. "
                  "docs_append(kind=\"assets\", text=…) records one you just brought in",
    }

    def read(self, kind: str = "gdd") -> ToolResult:
        kind = (kind or "gdd").lower()
        text = self.journal.read(kind)
        if not text:
            return ToolResult(False, error=f"docs/{kind.upper()}.md is empty or missing",
                              kind="missing",
                              hint=self._MISSING_HINT.get(
                                  kind, "docs_write_gdd or docs_append(kind=…, text=…) creates it"))
        return ToolResult(True, content=text)

    def write_gdd(self, content: str = "", section: str = "", body: str = "",
                  brief: str = "") -> ToolResult:
        """Replace the GDD, fill one section, or append a section."""
        if content.strip():
            self.journal.ensure_gdd(brief or "")
            target = self.journal.gdd
            target.write_text(content.rstrip() + "\n", encoding="utf-8")
            return ToolResult(True, content=f"wrote docs/GDD.md ({len(content)} chars)")
        if section and body:
            if not self.journal.gdd.is_file():
                self.journal.ensure_gdd(brief or "")
            text = self.journal.gdd.read_text(encoding="utf-8")
            marker = f"## {section}"
            if marker in text:
                start = text.index(marker) + len(marker)
                nxt = text.find("\n## ", start)
                end = nxt if nxt != -1 else len(text)
                updated = text[:start] + "\n" + body.strip() + "\n" + text[end:]
            else:
                updated = text.rstrip() + f"\n\n## {section}\n{body.strip()}\n"
            self.journal.gdd.write_text(updated, encoding="utf-8")
            return ToolResult(True, content=f"updated GDD section '## {section}'")
        if brief:
            self.journal.ensure_gdd(brief)
            return ToolResult(True, content=f"created docs/GDD.md from the brief ({self.journal.gdd.stat().st_size} bytes)")
        return ToolResult(False, error="nothing to do: pass content, or section+body, or brief",
                          kind="bad-arguments")

    def append(self, kind: str, text: str) -> ToolResult:
        kind = (kind or "").lower()
        if kind not in ("gdd", "state", "errors", "assets"):
            return ToolResult(False, error=f"unknown doc '{kind}'", kind="bad-arguments",
                              hint="kind must be gdd|state|errors|assets")
        if not text.strip():
            return ToolResult(False, error="empty text", kind="bad-arguments")
        p = self.journal.append(kind, text)
        return ToolResult(True, content=f"appended {len(text)} chars to {p.name}")

    def state(self, summary: str = "") -> ToolResult:
        if summary:
            p = self.journal.write_state(
                summary, {"engine": ",".join(sorted({e.engine for e in []})) or "n/a",
                          "watchdog": self.wd.status_line(),
                          "assets_logged": self.journal.asset_count()})
            return ToolResult(True, content=f"wrote {p.name} ({len(summary)} chars)")
        text = self.journal.read("state")
        return ToolResult(bool(text), content=text or "(no STATE.md yet — written at compaction)",
                          kind="" if text else "missing")

    def status(self) -> ToolResult:
        s = self.journal.status()
        # Three states, not two. `ERRORS: clean` used to be the answer for a project whose error log
        # had never been written at all — the 2026-12-05 run's designer read that word about a folder
        # in which nothing had ever failed *because nothing had ever run*, and planned around a box it
        # believed had reported nothing. Absence is `unknown`, never zero: the line now says which of
        # the three it is looking at (`STATE` above has always done this, `ERRORS` is the outlier).
        if not s.get("errors_written", False):
            errors_line = ("ERRORS: not written yet (no error record has ever been written; "
                           "absence, not 'none')")
        elif not s.get("errors_chars", 0):
            errors_line = "ERRORS: written, empty"
        else:
            errors_line = f"ERRORS: has entries ({s['errors_chars']} chars)"
        lines = [
            f"GDD: {'present' if s['gdd'] else 'MISSING'} ({s['gdd_chars']} chars)",
            f"STATE: {'present' if s['state'] else 'not yet written'} ({s['state_chars']} chars)",
            errors_line,
            f"assets logged: {s['assets_logged']}",
            f"edits pending since last green compile: {s['pending_edits']}",
            "recent files: " + (", ".join(s["touched"][:8]) or "-"),
        ]
        return ToolResult(True, content="\n".join(lines), data=s)


class MemoryTools:
    def __init__(self, watchdog, cfg, agent=None):
        self.wd = watchdog
        self.cfg = cfg
        self.agent = agent

    def status(self) -> ToolResult:
        s = self.wd.sample(force=True)
        gpu, gpu_note = self.wd.gpu()
        rows = self.wd.history[-10:]
        return ToolResult(
            True,
            content=(f"MemAvailable {s.available_gib:.1f} GiB of {s.total_gib:.0f} GiB "
                     f"({s.used_pct:.0f}% used) -> {s.level.label()}\n"
                     f"swap free {s.swap_free_gib:.1f} GiB · harness RSS {s.self_rss_mib:.0f} MiB\n"
                     f"GPU util {gpu:.0f}% {gpu_note}\n"
                     f"thresholds: warn<{self.wd.warn_gib:.0f} critical<{self.wd.critical_gib:.0f} "
                     f"emergency<{self.wd.emergency_gib:.0f} reserve={self.wd.reserve_gib:.0f} GiB\n"
                     f"low water this session: {self.wd.low_water_gib:.1f} GiB\n"
                     f"trend: {self.wd.sparkline(24)}"),
            data={"available_gib": s.available_gib, "level": s.level.name,
                  "gpu_util": gpu, "paused": self.wd.paused})

    def advice(self) -> ToolResult:
        s = self.wd.sample(force=True)
        tips = []
        if s.level >= 2:
            tips.append("Compact history and stop launching engine passes until MemAvailable recovers.")
            tips.append("Check for a wedged engine/blender child (the run log names the pass that never returned).")
        if s.swap_free_gib < 1.0:
            tips.append("Swap is nearly gone — the box will stall before it OOMs; reduce batch size.")
        gpu, _ = self.wd.gpu()
        if gpu > 92:
            tips.append("GPU is saturated by inference; defer Blender Cycles bakes and use the CPU lane.")
        if not tips:
            tips.append("Headroom is healthy; run the next heavy pass.")
        return ToolResult(True, content="\n".join(f"- {t}" for t in tips),
                          data={"level": s.level.name})


def specs(docs: DocTools, mem: MemoryTools) -> list[ToolSpec]:
    return [
        ToolSpec("docs_read", "Read one of the four operational docs (gdd|state|errors|assets).",
                 {"type": "object", "properties": {
                     "kind": {"type": "string", "enum": ["gdd", "state", "errors", "assets"]}},
                  "required": ["kind"], "additionalProperties": False},
                 docs.read, tier=Tier.READ, category="docs"),
        ToolSpec("docs_write_gdd",
                 "Author the game design doc: pass `brief` to scaffold it, `content` to replace it, "
                 "or `section`+`body` to fill one section.",
                 {"type": "object", "properties": {
                     "content": {"type": "string", "default": ""},
                     "section": {"type": "string", "default": ""},
                     "body": {"type": "string", "default": ""},
                     "brief": {"type": "string", "default": ""}}, "additionalProperties": False},
                 docs.write_gdd, tier=Tier.WRITE, category="docs",
                 when_to_use="Plan phase. Fill Mechanics, Content Scope, Milestones and "
                             "Acceptance Tests before writing any code."),
        ToolSpec("docs_append", "Append a note to GDD/STATE/ERRORS/ASSETS.",
                 {"type": "object", "properties": {
                     "kind": {"type": "string", "enum": ["gdd", "state", "errors", "assets"]},
                     "text": {"type": "string"}},
                  "required": ["kind", "text"], "additionalProperties": False},
                 docs.append, tier=Tier.WRITE, category="docs"),
        ToolSpec("docs_status", "Report the state of the four operational docs and pending edits.",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 docs.status, tier=Tier.READ, category="docs"),
        ToolSpec("memory_status",
                 "Read the host memory watchdog: MemAvailable, tier, swap, GPU utilisation, trend.",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 mem.status, tier=Tier.READ, category="memory",
                 when_to_use="Check before planning a heavy pass; this box has no OOM-killer."),
        ToolSpec("memory_advice", "Ask the watchdog what to do about current pressure.",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 mem.advice, tier=Tier.READ, category="memory"),
    ]
