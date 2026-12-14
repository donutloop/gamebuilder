"""`roadmap_*` — the agent's view of the work queue (M-AUTOPILOT).

The autopilot gives a session exactly one feature and then throws the session away. Two things
follow, and both are tools rather than prompt-vibes:

* The session must be able to **say it cannot do the feature**. `roadmap_skip` writes a real
  blocked state with a reason, so "sculta is not installed" becomes ledger data a human can read
  at 9 a.m. instead of a fabricated commit.
* The session must be able to **leave work behind**. Ideas discovered mid-build are the whole
  point of the loop; if they die with the context window, the next session re-derives them
  expensively or not at all.

Both write through the shared :class:`~gamebuilder.core.roadmap.Roadmap` ledger, and neither can
mark anything *done* — that belongs to the supervisor and requires a commit sha plus a captured
verify verdict.
"""

from __future__ import annotations

from typing import Any

from ..core.planner import is_carried, refuse_unverifiable
from ..core.roadmap import ACTIVE, DONE
from ..safety.guard import Tier
from .base import ToolResult, ToolSpec, ToolError


class RoadmapTools:
    def __init__(self, roadmap, engine: str = "auto"):
        self.roadmap = roadmap
        self.engine = engine

    # ------------------------------------------------------------------ reads
    def status(self) -> ToolResult:
        st = self.roadmap.stats()
        active = [f for f in self.roadmap.features if f.status == ACTIVE]
        lines = [f"backlog: {st['open']} open · {st['done']} done · {st['blocked']} blocked · "
                 f"{st['failed']} failed (max {self.roadmap.max_attempts} attempts each)",
                 f"seed: {self.roadmap.seed[:160] or '(none)'}"]
        if active:
            lines.append("active now: " + ", ".join(f.label() for f in active))
        nxt = self.roadmap.next(exclude=tuple(f.id for f in active))
        lines.append(f"next up: {nxt.label() if nxt else '(nothing retriable — replan or stop)'}")
        upcoming = [f for f in self.roadmap.open_features()
                    if not f.status == ACTIVE][:8]
        if upcoming:
            lines.append("queue:")
            lines += [f"  - {f.label()} (p{f.priority}, {f.origin}, attempts {f.attempts})"
                      for f in upcoming]
        done = self.roadmap.done_titles(5)
        if done:
            lines.append("recently done: " + "; ".join(done))
        return ToolResult(True, content="\n".join(lines), data=st, kind="ok")

    # ----------------------------------------------------------------- writes
    def add(self, title: str = "", detail: str = "", priority: int = 100,
            acceptance: str = "", verify: str = "",
            items: list[dict[str, Any]] | None = None) -> ToolResult:
        """Add one feature, or a batch of them. Near-duplicates are collapsed, not appended.

        Every item passes the planner's instrument check (`refuse_unverifiable`) before it reaches
        the ledger: a feature whose `verify` is empty or names no shipped tool is a wish, and a wish
        buys a session that can only end unverified. On `snake_13122026_A` the loop queued
        "Commit working tree so acceptance evidence becomes git_diff-visible" with an **empty**
        verify — work no role can ever do (`git_commit` is withheld from every role; the commit is
        the factory's act) — and the ladder spent sessions and attempts on it until the feature
        burned out. The refusal is a receipt naming the door, so the agent can re-queue with a
        verify that can actually decide the feature.
        """
        payload: list[dict[str, Any]] = list(items or [])
        if title:
            payload.insert(0, {"title": title, "detail": detail, "priority": priority,
                               "acceptance": acceptance, "verify": verify})
        if not payload:
            raise ToolError("roadmap_add needs `title` or `items`",
                            hint='{"title": "...", "detail": "...", "priority": 30} '
                                 'or {"items": [{"title": "..."}]}')
        payload = [it for it in payload if isinstance(it, dict) and str(it.get("title") or "").strip()]
        if not payload:
            raise ToolError("roadmap_add needs a title",
                            hint="give the feature a one-line, testable title")
        kept, notes = refuse_unverifiable(payload)
        # A carried note (↻) is a repair receipt — the item was kept, its `verify` was carried onto
        # the audited door. A refusal (⛌) is a drop. One list, two labels, printed differently.
        carried = [n for n in notes if is_carried(n)]
        refusals = [n for n in notes if not is_carried(n)]
        added, existing = [], []
        for it in kept:
            try:
                before = len(self.roadmap.features)
                f = self.roadmap.add(str(it.get("title")), detail=str(it.get("detail") or ""),
                                     priority=int(it.get("priority") or 100),
                                     origin="agent",
                                     verify=str(it.get("verify") or ""),
                                     acceptance=str(it.get("acceptance") or ""))
            except ValueError as exc:
                raise ToolError(str(exc), hint="give the feature a one-line, testable title",
                                kind="bad-arguments") from exc
            (added if len(self.roadmap.features) > before else existing).append(f)
        body = [f"added {len(added)}: " + ", ".join(f.id for f in added) if added else "",
                f"already on the ledger: " + ", ".join(f.id for f in existing) if existing else ""]
        body += list(carried)          # already prefixed "↻ carried: " by the planner
        body += [f"⛌ refused: {r}" for r in refusals]
        if refusals and not added and not existing:
            return ToolResult(False,
                              error=refusals[0],
                              hint="name a shipped instrument in `verify` (godot_cli_test, "
                                   "godot_cli_validate, godot_cli_smoke, assets_audit, …) or a "
                                   "tests/test_*.gd file — a feature no machine can decide is "
                                   "work the loop will spend sessions on and never close",
                              data={"refused": refusals}, kind="bad-arguments")
        return ToolResult(True, content="\n".join(b for b in body if b) or "nothing added",
                          data={"added": [f.id for f in added],
                                "existing": [f.id for f in existing],
                                "refused": refusals, "carried": carried},
                          kind="ok" if not (refusals or carried) else "partial")

    def skip(self, reason: str = "", feature_id: str = "", blocked: bool = True) -> ToolResult:
        """Decline the assigned feature honestly. Requires a reason that names the obstacle."""
        target = (self.roadmap.get(feature_id) if feature_id else
                  next((f for f in self.roadmap.features if f.status == ACTIVE), None))
        if target is None:
            return ToolResult(False, error="no active feature to skip", kind="bad-arguments",
                              hint="call roadmap_status to see what is assigned")
        reason = (reason or "").strip()
        if len(reason) < 8:
            raise ToolError("skipping a feature needs a real reason",
                            hint="name the obstacle and the fix, e.g. 'needs export templates; "
                                 "run python -m gamebuilder.install --only godot-templates --apply'")
        f = self.roadmap.mark_failed(target.id, reason, blocked=blocked)
        if f is None:
            return ToolResult(False, error=f"unknown feature {feature_id}", kind="bad-arguments")
        nxt = self.roadmap.next()
        return ToolResult(True, content=f"skipped {f.id}: {reason}\n"
                                        f"status={f.status}"
                                        f"{f' — loop will try {nxt.id} next' if nxt else ''}",
                          data={"id": f.id, "status": f.status}, kind="ok")

    def done_report(self) -> ToolResult:
        """Read-only: what the ledger believes is finished, with its receipts."""
        rows = [f for f in self.roadmap.features if f.status == DONE]
        if not rows:
            return ToolResult(True, content="nothing is done yet — no feature has a commit + verdict")
        return ToolResult(True, content="\n".join(
            f"- {f.title} → {f.sha or '?'} via {f.verify or 'unknown'}" for f in rows[-20:]))


def specs(tools: RoadmapTools) -> list[ToolSpec]:
    return [
        ToolSpec("roadmap_status", "Read the feature ledger: the seed, what is done (with commit "
                                   "shas), what is blocked and why, what the loop will attempt next.",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 tools.status, tier=Tier.READ, category="roadmap",
                 when_to_use="First call in every session, before you touch a file."),
        ToolSpec("roadmap_add", "Add discovered work to the ledger so a later session does it. "
                                "Near-duplicate titles collapse into one entry.",
                 {"type": "object", "properties": {
                     "title": {"type": "string"},
                     "detail": {"type": "string", "default": ""},
                     "priority": {"type": "integer", "default": 100},
                     "acceptance": {"type": "string", "default": "",
                                    "description": "what a machine or human checks to call it done"},
                     "verify": {"type": "string", "default": "",
                                "description": "the command that decides it, e.g. godot_cli_test"},
                     "items": {"type": "array", "items": {"type": "object"}}},
                     "additionalProperties": False},
                 tools.add, tier=Tier.WRITE, category="roadmap",
                 when_to_use="Whenever you notice work worth doing that is not this feature."),
        ToolSpec("roadmap_skip", "Decline the assigned feature with a reason (missing toolchain, "
                                 "needs a human decision). The loop moves on instead of stalling.",
                 {"type": "object", "properties": {
                     "reason": {"type": "string"},
                     "feature_id": {"type": "string", "default": ""},
                     "blocked": {"type": "boolean", "default": True}},
                  "additionalProperties": False},
                 tools.skip, tier=Tier.WRITE, category="roadmap",
                 when_to_use="When the feature genuinely cannot be done now — never to avoid work."),
        ToolSpec("roadmap_done_report", "List finished features with their commit sha and the verify "
                                        "tool that justified each one.",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 tools.done_report, tier=Tier.READ, category="roadmap"),
    ]
