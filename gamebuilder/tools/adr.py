"""Agent-facing doors onto the ADR register: ask what is decided, put a decision down.

Two tools, deliberately different in power, and one thing deliberately missing:

* **`adr_status`** (read) — the register, one record, or *coverage*: for the files you are about to
  touch, which have an accepted decision and which do not. Free (a folder of small JSON), so a role
  that can ask cheap, asks — the same reason `docs_status` and `assets_audit` are in every toolkit.
* **`adr_write`** (write) — the engineer's own decision record. The shortest honest form is three
  fields: `title`, `decision`, `affects`. Everything else (id, timestamps, authorship, the generated
  `docs/adr/`) is derived, because a required artefact with a long form is an artefact that gets
  skipped.
* **no `adr_delete`, no `adr_approve`.** Decisions are retired by superseding them, with the successor
  named, and nobody grants their own decision — the gate is *existence of an accepted record*, so a
  role that could both write and delete the register would be able to unlock its own writes with a
  keystroke. The reviewer reads the decision with the diff; that is the review.

The gate itself lives in `core/adr.py:require()` and is enforced by the agent before the mutating
tool is dispatched, so it bites whoever is writing — including a human driving the shell.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core import adr as adr_lane
from ..safety.guard import Tier
from .base import ToolError, ToolResult, ToolSpec


class AdrTools:
    def __init__(self, cfg: Any, jail: Any = None, wd: Any = None, *,
                 workspace: Path | str | None = None, store: Any = None) -> None:
        self.cfg = cfg
        self.jail = jail
        self.wd = wd
        self.workspace = Path(workspace or Path(getattr(cfg.paths, "workspace", "."))).expanduser()
        self.store = store or adr_lane.ADRStore(self.workspace)
        # Set by the factory when it can, and by the model otherwise. Neither may make it a guess:
        # an empty feature is recorded as unknown, not as ""-means-everything.
        self._feature = ""
        self._role = ""

    # ------------------------------------------------------------------ reads
    def status(self, action: str = "read", id: str = "", paths: list | None = None) -> ToolResult:
        """The register, one record, the coverage of a list of paths, or a draft to answer."""
        action = (action or "read").lower()
        if action not in ("read", "show", "coverage", "draft"):
            raise ToolError(f"unknown action {action!r}", kind="bad-arguments",
                            hint="action is read | show | coverage | draft")
        records = self.store.all()
        corrupt = list(getattr(self.store, "corrupt", []) or [])
        if action == "show":
            want = str(id or "").strip()
            if not want:
                raise ToolError("show needs an id", kind="bad-arguments",
                                hint="adr_status(action=\"read\") lists the ids")
            rec = self.store.get(want)
            if rec is None:
                raise ToolError(f"no decision {want!r} is recorded", kind="missing",
                                hint="adr_status(action=\"read\") lists what exists; ids are stable")
            return ToolResult(True, content=adr_lane.render(rec),
                              data={"count": len(rec.affects), "status": rec.status})
        if action == "coverage":
            want = [str(p) for p in (paths or []) if str(p).strip()]
            if not want:
                raise ToolError("coverage needs the paths you are about to change",
                                kind="bad-arguments",
                                hint='adr_status(action="coverage", paths=["scripts/score.gd"]) — '
                                     "it answers which of them an accepted decision already covers")
            cov = adr_lane.coverage(self.store, want, workspace=self.workspace)
            lines = [f"{cov.checked} code path(s) asked about"]
            if cov.covered:
                lines.append("decided: " + ", ".join(cov.covered[:12]))
            if cov.missing:
                lines.append("NO accepted decision: " + ", ".join(cov.missing[:12]))
            if cov.after_the_fact:
                lines.append("decided AFTER the bytes existed: " + ", ".join(cov.after_the_fact[:12]))
            if cov.unknown:
                lines.append(f"unreadable record(s): {', '.join(cov.unreadable[:4])} — coverage is "
                             "unknown until a person resolves them")
            return ToolResult(True, content="\n".join(lines), data=cov.as_dict())
        if action == "draft":
            # Reading the answer costs nothing and grants nothing, so the roles that cannot write an
            # ADR (QA, reviewer) can still see what the engineer is being asked to sign.
            want = [str(p) for p in (paths or []) if str(p).strip()]
            if not want:
                raise ToolError("draft needs the path you are about to write",
                                kind="bad-arguments",
                                hint='adr_status(action="draft", paths=["scripts/score.gd"])')
            from ..core.architecture import ArchStore
            try:
                arch = ArchStore(self.workspace).load()
            except Exception:                                        # noqa: BLE001 - a read, not a gate
                arch = None
            draft = adr_lane.draft_for(arch, want, feature=str(getattr(self, "_feature", "") or ""))
            if not draft:
                raise ToolError(
                    "nothing to draft from" if arch is None else
                    f"no module in the contract owns {want[0]}",
                    kind="adr-no-draft",
                    hint="arch_status to see what the contract does name; a decision about a file the "
                         "contract does not own is a new module, and `arch_amend` is that door")
            lines = ["a decision rendered from the module contract — read it, edit what is wrong:"]
            for key in ("title", "context", "decision", "consequences"):
                lines.append(f"  {key}: {draft[key]}")
            lines.append("  affects: " + ", ".join(draft["affects"]))
            lines.append("  → submit it with: adr_write(affects=[…], draft_from_contract=true)")
            return ToolResult(True, content="\n".join(lines),
                              data={"drafted": sorted(k for k in draft if k not in
                                                      ("affects", "evidence"))})
        # read
        if not records:
            raise ToolError("no architecture decisions are recorded for this project",
                            kind="missing",
                            hint=adr_lane.write_hint(["scripts/…"], seeded=True))
        lines = [f"{len(records)} decision(s) in the register"]
        for a in records[-14:]:
            decided = ("decided" if a.decided_at else "NOT accepted")
            lines.append(f"- [{a.status}] {a.id} · {a.title} · {decided} · "
                         f"{len(a.affects)} file(s) · by {a.author or '(nobody)'}")
        if corrupt:
            lines.append(f"UNREADABLE: {', '.join(corrupt[:6])} — fix them; a record nobody can "
                         "parse cannot cover its files")
        return ToolResult(True, content="\n".join(lines),
                          data={"count": len(records), "corrupt": len(corrupt)})

    # ----------------------------------------------------------------- writes
    def write(self, title: str = "", decision: str = "", affects: list | None = None,
              context: str = "", consequences: str = "", supersedes: list | None = None,
              evidence: list | None = None, role: str = "", feature: str = "",
              author: str = "", status: str = "accepted",
              draft_from_contract: bool = False) -> ToolResult:
        """Put a decision on the record. The write gate consults this within the same session.

        `draft_from_contract` fills the sections a role would otherwise have to invent from the module
        contract that already exists — see `_draft_from_architecture`. It is opt-in per call and only
        ever fills a section the caller left blank, because a decision the loop wrote itself is a
        receipt nobody agreed to.
        """
        known = self.store.ids()
        paths = [str(p) for p in (affects or []) if str(p).strip()]
        raw = {"title": title, "decision": decision, "context": context,
               "consequences": consequences, "affects": paths,
               "supersedes": supersedes or [], "evidence": evidence or [],
               "author": str(author or self._role or "agent"), "role": str(role or self._role or ""),
               "feature": str(feature or getattr(self, "_feature", "") or ""),
               "status": status, "source": "agent"}
        try:
            # The module contract this decision is written against, when one exists. Read-only: an
            # ADR never edits the architecture — that is `arch_amend`'s job, with its receipts.
            from ..core.architecture import ArchStore
            arch = ArchStore(self.workspace).load()
            if arch is not None:
                raw["arch_fingerprint"] = arch.fingerprint()
        except Exception:                                            # noqa: BLE001 - a stamp, not a gate
            arch = None
        drafted: list[str] = []
        if draft_from_contract:
            # The bridge between a required artefact and the fact that its answer is already written
            # down elsewhere. Only blanks are filled — a sentence the role typed always wins — and the
            # record carries the receipt, because a decision the loop drafted by itself is a decision
            # nobody argued with.
            blank = [k for k in ("title", "context", "decision", "consequences")
                     if not str(raw.get(k) or "").strip()]
            draft = adr_lane.draft_for(arch, paths, feature=raw["feature"]) if blank else {}
            if blank and not draft:
                raise ToolError(
                    "nothing to draft from" if arch is None else
                    f"no module in the contract owns {paths[0]}",
                    kind="adr-no-draft",
                    hint=(adr_lane.write_hint(paths[:1] or ["scripts/….gd"], seeded=False)
                          if arch is not None else
                          "there is no .gamebuilder/architecture.json to draft against: `arch_status` "
                          "to see the contract, then adr_write with the sections you chose"))
            if draft:
                for key in ("title", "context", "decision", "consequences"):
                    if key in blank:
                        raw[key] = draft[key]
                        drafted.append(key)
                raw["evidence"] = list(raw.get("evidence") or []) + list(draft.get("evidence") or [])
        rec, problems = adr_lane.validate(raw, known_ids=known)
        if problems:
            # A refusal the model can act on: the field, the reason, and the shape that would pass.
            raise ToolError("architecture decision refused — " + problems[0], kind="adr-invalid",
                            hint="adr_write(title=\"…\", decision=\"what you chose and over what\", "
                                 "affects=[\"scripts/score.gd\"]); the decision is a sentence a "
                                 "reviewer could disagree with, and affects names the files it governs"
                                 + (" — or pass draft_from_contract=true and let the module contract "
                                    "render the sections you left blank" if arch is not None else ""))
        assert rec is not None
        self.store.save(rec)
        for old in rec.supersedes:
            self.store.supersede(old, rec.id)
        return ToolResult(True, content=f"recorded {rec.id} ({rec.status}, "
                                        f"{len(rec.affects)} file(s)) — {rec.title}"
                                        + (f"\nnote: {', '.join(drafted)} rendered from the module "
                                           f"contract — read it; a decision nobody read is a caption"
                                           if drafted else ""),
                          data={"count": len(rec.affects), "status": rec.status, "id": rec.id,
                                "drafted": drafted})


def specs(tools: AdrTools) -> list[ToolSpec]:
    return [
        ToolSpec("adr_status",
                 "Read the decision register, one decision, or the coverage of the paths you are "
                 "about to change.",
                 {"type": "object", "properties": {
                     "action": {"type": "string", "enum": ["read", "show", "coverage", "draft"]},
                     "id": {"type": "string"},
                     "paths": {"type": "array", "items": {"type": "string"}}},
                  "additionalProperties": False},
                 tools.status, tier=Tier.READ, category="adr",
                 when_to_use="Before you write or edit a script: `coverage` says which files already "
                             "have an accepted decision and which need one, so you are not refused "
                             "mid-change; `draft` shows the decision the module contract would render "
                             "for a path. `show` reads a decision you are reviewing against."),
        ToolSpec("adr_write",
                 "Record an architecture decision (title, decision, affects) before implementing it.",
                 {"type": "object", "properties": {
                     "title": {"type": "string"},
                     "decision": {"type": "string"},
                     "affects": {"type": "array", "items": {"type": "string"}},
                     "context": {"type": "string"},
                     "consequences": {"type": "string"},
                     "supersedes": {"type": "array", "items": {"type": "string"}},
                     "evidence": {"type": "array", "items": {"type": "string"}},
                     "role": {"type": "string"},
                     "feature": {"type": "string"},
                     "author": {"type": "string"},
                     "draft_from_contract": {"type": "boolean"},
                     "status": {"type": "string", "enum": list(adr_lane.STATUSES)}},
                  "required": ["title", "decision", "affects"],
                  "additionalProperties": False},
                 tools.write, tier=Tier.WRITE, category="adr",
                 when_to_use="Once per new design decision, **before** the first `fs_write`/`fs_edit`/"
                             "`godot_cli_scene` to the files it governs: what you chose, what you "
                             "rejected, and which files it covers. The write is refused until an "
                             "accepted record covers the path — an ADR typed after the code is a "
                             "caption, and the bar names it (`adr-after-the-fact`). "
                             "`draft_from_contract=true` fills the sections you left blank from the "
                             "module contract and stamps the record as drafted — the answer to \"who "
                             "owns the score\" is already written there, and re-inventing it is what a "
                             "stuck session spends its budget on."),
    ]
