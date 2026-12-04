"""Agent-facing tools for the architecture lane: consult the document, propose a change.

Two doors, deliberately asymmetric, because the whole value of a design document in an autonomous
loop is that the person writing the code is not the person who decides what it says:

* **`arch_status`** (read) — the contract, the four gates' verdicts, and the drift between the
  document and the bytes. Free: an offline scan, no engine, no GPU seat, no completion. A role that
  can ask cheap, asks — which is the reason `docs_status` and `assets_audit` exist too.
* **`arch_amend`** (write) — propose an amendment. It is *data*, it must cite a measurement, and it
  re-enters all four gates before it has any force (`core/architecture.apply_amendment`).

There is deliberately **no** `arch_author`: the document is designed once per session by the design
phase (`core/production.py`'s neighbour, driven from `core/autodiscovery.py`), and a role that could
rewrite the contract it is being judged against would put the author back in the seat of the judge —
the hole AGENTS.md rule 3 closes for the test lane, one level up.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..safety.guard import Tier
from ..core import architecture as arch_lane
from .base import ToolError, ToolResult, ToolSpec


class ArchTools:
    def __init__(self, cfg: Any, jail: Any = None, wd: Any = None, *,
                 workspace: Path | str | None = None, board: Any = None) -> None:
        self.cfg = cfg
        self.jail = jail
        self.wd = wd
        self.workspace = Path(workspace or Path(getattr(cfg.paths, "workspace", "."))).expanduser()
        self.store = arch_lane.ArchStore(self.workspace)
        self.ledger = arch_lane.AmendmentLedger(self.workspace)
        if board is None:
            from ..core.blackboard import Blackboard          # the one door that knows where the
            board = Blackboard(cfg, self.workspace)           # engine project lives, and how to scan it
        self.board = board
        #: The feature the current session is working on. A driver may set it (`factory` does, per
        #: role session); the model may also pass it explicitly. Neither may make it a *guess*: an
        #: empty feature means the per-feature budget is not counted, and the tool says so.
        self._feature = ""
        self._liv: Any = None

    # ------------------------------------------------------------------ reads
    def _scan(self) -> Any:
        try:
            return self.board.scan()
        except Exception:                                      # noqa: BLE001 - absence is unknown
            return None

    def _plan(self) -> Any:
        try:
            from ..core.production import PlanStore
            return PlanStore(self.workspace).load()
        except Exception:                                      # noqa: BLE001
            return None

    def _livelock(self) -> Any:
        """The ledger of refusals this loop has not resolved yet — borrowed, not duplicated.

        It is a *record*, not an inbox: nothing waits on it and no file is written for somebody to
        open later. The lanes read it, the feed says it, and the next feature boundary acts on it.
        """
        if self._liv is None:
            try:
                from ..core.livelock import LivelockLedger
                self._liv = LivelockLedger(self.workspace / ".gamebuilder")
            except Exception:                                    # noqa: BLE001 - escalation is best effort
                self._liv = None
        return self._liv

    def status(self, action: str = "read", feature: str = "") -> ToolResult:
        """The document, its review, and how far the code has drifted from it."""
        action = (action or "read").lower()
        if action not in ("read", "gates", "drift", "amendments"):
            raise ToolError(f"unknown action {action!r}", kind="bad-arguments",
                            hint="action is read | gates | drift | amendments")
        arch = self.store.load()
        if arch is None:
            raise ToolError("no architecture has been written for this project",
                            kind="missing",
                            hint="the design phase writes `.gamebuilder/architecture.json` before the "
                                 "first role session; on a resumed run it is reused. Until it exists, "
                                 "say so in your report rather than inventing a module map")
        if action == "read":
            return ToolResult(True, content="\n".join(arch.brief_block()),
                              data={"count": len(arch.contracts), "ready": bool(
                                  arch.review and arch.review.ready)})
        if action == "gates":
            report = arch_lane.review(arch, scan=self._scan(), plan=self._plan())
            lines = [arch_lane.summarise(report)]
            for v in report.verdicts:
                lines.append(f"{v.reviewer}: {v.verdict} ({v.checked} checked, "
                             f"{len(v.defects)} defect(s))")
                lines += [f"  - {d}" for d in v.defects[:8]]
            return ToolResult(True, content="\n".join(lines),
                              data={"ready": report.ready, "count": len(report.defects)})
        if action == "drift":
            scan = self._scan()
            if scan is None:
                raise ToolError("the project could not be scanned, so drift is unknown",
                                kind="unknown",
                                hint="run godot_cli_import / check the project path; an unreadable "
                                     "project is not a clean one")
            rows = arch_lane.drift(arch, scan)
            if not rows:
                return ToolResult(True, content="the code matches the document", data={"count": 0})
            return ToolResult(True, content="\n".join(f"- {r}" for r in rows[:40]),
                              data={"count": len(rows)})
        rows = self.ledger.for_feature(str(feature or getattr(self, "_feature", "") or ""))
        if not rows:
            return ToolResult(True, content="no amendments recorded for this feature",
                              data={"count": 0})
        return ToolResult(True, content="\n".join(
            f"- [{r.get('actor')}] {str(r.get('why'))[:120]} → "
            + ("accepted" if r.get("ready") else f"REFUSED: {str(r.get('refusal'))[:160]}")
            for r in rows[-12:]), data={"count": len(rows)})

    # ---------------------------------------------------------------- writes
    def amend(self, why: str = "", adds: list | None = None, changes: list | None = None,
              removes: list | None = None, evidence: list | None = None,
              actor: str = "", feature: str = "") -> ToolResult:
        """Propose a change to the architecture. Refused unless something measured asked for it."""
        arch = self.store.load()
        if arch is None:
            raise ToolError("there is no architecture to amend", kind="missing",
                            hint="the design phase writes it before the first role session; propose "
                                 "the change in your final report instead")
        feature = str(feature or getattr(self, "_feature", "") or "")
        # CrashLoop's shape (rule 19): bounded repetition *and* a reason a person can read without a
        # transcript. The bound is `arch_amend_per_feature`; without a feature id it cannot be counted,
        # and an uncounted bound is a knob that does nothing — so the absence is said out loud.
        budget = int(getattr(getattr(self.cfg, "autopilot", None), "arch_amend_per_feature", 3) or 0)
        if feature and budget > 0:
            spent = self.ledger.for_feature(feature)
            if len(spent) >= budget:
                last = str(spent[-1].get("refusal") or spent[-1].get("why") or "")[:200]
                # The bound is on *this session's* amendments, never on the work. The design lane
                # re-drafts the document at every feature boundary with the gates' own words as its
                # brief, so an exhausted amendment budget here is a hand-off to that loop — not a
                # stop, not a pass, and not a note for a human to open tomorrow.
                try:
                    liv = self._livelock()
                    if liv is not None:
                        liv.note_unresolved(
                            lane="architecture", target=feature,
                            reason=(f"{len(spent)} of {budget} amendments spent on this feature; the "
                                    f"last one ended: {last} — the design lane re-drafts it at the "
                                    f"next feature boundary while this one builds to the document "
                                    f"that is on disk"))
                except Exception:                                    # noqa: BLE001 - a record never costs a call
                    pass
                raise ToolError(
                    f"architecture amendments for this feature are spent ({len(spent)} of {budget})",
                    kind="refused",
                    hint=f"the bound is autopilot.arch_amend_per_feature, and it is spent on this "
                         f"feature only — the design lane re-drafts the contract with these defects "
                         f"at the next feature boundary. Build to the contract that is on disk now "
                         f"(arch_status(action=\"drift\") names what actually disagrees with it); an "
                         f"amendment loop that argues with its own document is how the feature goes "
                         f"unbuilt")
        evidence = [str(e) for e in (evidence or []) if str(e).strip()]
        amendment = arch_lane.Amendment(why=str(why or ""), actor=str(actor or "agent"),
                                       adds=[a for a in (adds or []) if isinstance(a, dict)],
                                       changes=[c for c in (changes or []) if isinstance(c, dict)],
                                       removes=[str(r) for r in (removes or []) if str(r).strip()],
                                       evidence=evidence,
                                       feature=feature)
        candidate, refusal, report = arch_lane.apply_amendment(
            arch, amendment, scan=self._scan(), plan=self._plan())
        if refusal:
            # `refused` is in circuit.REFUSAL_KINDS on purpose: the guard is working, and the hint
            # below is the instruction the model can act on. A session that hammers one refused
            # amendment still stops, on its own counter.
            raise ToolError(f"architecture amendment refused — {refusal}", kind="refused",
                            hint="cite the measurement: run arch_status(action=\"drift\") and pass "
                                 "the rows you are answering as `evidence`; a change to the contract "
                                 "must be something the box asked for, not something that matches "
                                 "the code you already wrote")
        if candidate is None:
            raise ToolError("the amendment could not be applied", kind="tool-error",
                            hint="name one change at a time and keep the paths as res://…")
        ready = bool(report and report.ready)
        self.ledger.append(amendment, arch_fp=arch.fingerprint(), ready=ready,
                           refusal="" if ready else "; ".join(report.defects[:3]) if report else "")
        if not ready:
            # Recorded, not believed: an unready document does not take force, and the defects go
            # back to the author as the work list. The last accepted document stays in place.
            return ToolResult(
                False,
                error="amendment recorded but the document is not ready: "
                      + "; ".join(report.defects[:3]) if report else "amendment recorded, gates silent",
                kind="arch-unready",
                hint="fix the named defects and propose again — until all four gates pass, the "
                     "document on disk is unchanged and the old contract is the one you build against",
                data={"count": len(report.defects) if report else 0})
        self.store.save(candidate)
        return ToolResult(True, content=f"architecture amended and re-reviewed: "
                                        f"{candidate.fingerprint()} — {arch_lane.summarise(report)}",
                          data={"count": len(candidate.contracts), "ready": True})


def specs(tools: ArchTools) -> list[ToolSpec]:
    return [
        ToolSpec("arch_status",
                 "Read the architecture document, its four-gate review, the drift between it and the "
                 "code, or the amendments recorded this feature.",
                 {"type": "object", "properties": {
                     "action": {"type": "string", "enum": ["read", "gates", "drift", "amendments"]}},
                  "additionalProperties": False},
                 tools.status, tier=Tier.READ, category="arch",
                 when_to_use="Before you write a script: read the contract, so you implement the "
                             "module somebody is accountable for instead of inventing an interface. "
                             "`drift` before you finish, to see what the document no longer describes."),
        ToolSpec("arch_amend",
                 "Propose a change to the architecture (adds/changes/removes), citing the "
                 "measurement that asks for it.",
                 {"type": "object", "properties": {
                     "why": {"type": "string"},
                     "adds": {"type": "array", "items": {"type": "object"}},
                     "changes": {"type": "array", "items": {"type": "object"}},
                     "removes": {"type": "array", "items": {"type": "string"}},
                     "evidence": {"type": "array", "items": {"type": "string"}},
                     "actor": {"type": "string"},
                     "feature": {"type": "string"}},
                  "required": ["why", "evidence"], "additionalProperties": False},
                 tools.amend, tier=Tier.WRITE, category="arch",
                 when_to_use="When implementation has proved the document wrong — you found a better "
                             "split, a module turned out not to exist, an owner was wrong. Pass the "
                             "`arch_status(action=\"drift\")` rows (or a captured error) as "
                             "`evidence`; without a measurement the amendment is refused, because a "
                             "contract you can edit to match your code is not a contract."),
    ]
