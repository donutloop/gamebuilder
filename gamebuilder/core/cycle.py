"""The cycle's own clock, per phase — §2.4's quantitative demand, which the loop never answered.

The paper is not vague about this one. §2.4 asks for "fine-grained quantification of discovery time,
interaction overhead, and error propagation across these stages", defines the cycle as
``T = T_obs + T_hyp + T_exp + T_eval + T_int`` with a hybrid coordination term ``C_int``, and makes the
open question empirical: *when does automation stop accelerating* — "in highly automated domains
C_int → 0 … in interpretive domains C_int may dominate the loop, turning potential acceleration into
drag". §4 repeats it: "determine when the interaction cost C_int turns from synergy to friction".

The repo already bills itself (``run_metrics.jsonl``: per-role wall seconds, tool calls, reads, billed
tokens, GPU-seat acquisitions; per-feature totals) and already receipts steering
(``.gamebuilder/steer.jsonl`` + ``.delivered``). What it never did was **attribute** any of that to the
five phases — so "is the loop bottlenecked on experimenting or on evaluating?" and "is the operator's
input paying for itself?" were questions the box could not answer about itself, only assert about.

This module is the attribution. Rules it obeys, all of them the shape of bugs this project has already
been bitten by:

* **stdlib-only, so it cannot gate anything.** No import of quality/evidence/acceptance/registry/agent;
  a test scans the gating modules for an import of *this* one. It reports; the stuck ladder, the bar and
  the ledger keep working without it.
* **absence is ``None``, never 0.** No run log ⇒ "not measured", not a flattering zero — and a phase with
  no recorded sessions is ``None`` rather than "0s", because a phase that costs nothing and a phase that
  was never observed are different claims (`metrics.role`, `budget.spend`, `metrics.note`: three times).
* **an unattributed second is a named second.** Roles and tools not in the table below land in
  ``unattributed_s`` with the names that produced them, so a new tool cannot silently inflate a phase —
  the failure mode `chips.TOOL_SAY` was written against.
* **it may refuse to answer.** The paper's own question (does the hybrid beat both endpoints?) needs
  repeated features to ask; below ``MIN_FEATURES`` the answer is a refusal naming the sample, not a
  guess dressed as a metric.
"""

from __future__ import annotations

import json
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

PATH = ".gamebuilder/run_metrics.jsonl"
STEER_PATH = ".gamebuilder/steer.jsonl"
STEER_DELIVERED = ".gamebuilder/steer.delivered.jsonl"

#: How many features must have run before the lane will speak to the paper's own question
#: ("does the hybrid outperform both endpoints?"). Below that the answer is a refusal: an n of two is a
#: story, and a confident story about two samples is how a metric becomes a rumour.
MIN_FEATURES = 5

#: The paper's five phases. `construct` is a sixth, added on purpose and said out loud: the scientist in
#: §2.4 does not have to grow the crystal, but a loop that builds games does, and folding implementation
#: into "experiment" would make the dominant phase a lie about the wrong thing.
PHASES = ("observe", "hypothesise", "construct", "experiment", "evaluate", "integrate")

#: Role sessions → phase. Anything else is unattributed (named), never guessed.
#:
#: **This table is checked against the roster the loop actually bills, in both directions**
#: (`tests/test_cycle_lane.py::RoleTableParityTests`). It used to be a hand-typed list with no
#: such check, and the gap was the run: the 2026-12-05 `snake_03122026` session billed
#: `designer · 7 turns · 15 calls · 420.04 s · 80,983 tok` and the table did not know the word
#: `designer`, so the largest single session of the run — 64% of its wall clock — sat in
#: `unattributed_s` while `dominant` reported `hypothesise 205s` for a phase that had cost 625 s.
#: The line the operator read named the one role the table was missing, and the note below it
#: claimed the accounting was complete. A phase that was never observed and a phase nobody added
#: to the table are the same absence, and both have to be impossible.
ROLE_PHASE = {
    "design": "hypothesise",                  # the design completion, the plan
    "designer": "hypothesise",                # the feature's spec: the claim QA later measures
    "planner": "hypothesise",
    # The module contract is a hypothesis about how the game is shaped, written before the code that
    # tests it — the paper's own ordering. It billed itself as `architecture` and the table did not
    # know the name, so the whole 72 s of the live run's arch phase sat in `unattributed_s` and the
    # cost block had to say it could not account for the phase it had just paid for.
    "architecture": "hypothesise",
    "supervisor:architecture": "hypothesise",
    "engineer": "construct",
    "artist": "construct",
    "qa": "evaluate",                          # QA's session is the measurement *and* its judgement
    "reviewer": "evaluate",
    "supervisor:hypothesis": "hypothesise",    # the abductor's probe
    "supervisor:causal": "experiment",         # controlled perturbation: it intervenes
    "supervisor:spec": "experiment",           # the invariant lane plays to break the rules
    "supervisor:agenda": "experiment",         # its spends are re-asks of an experiment
}

#: Tool → phase, used for the *boots* a session took (``box_tools``), which is the only honest way to
#: tell an intervention from a measurement: both are "an engine pass", and only one changes a variable.
TOOL_PHASE = {
    # observation: read the world, change nothing
    "godot_cli_screenshot": "observe",
    # A ClassDB read costs a boot and tells the author what the build has: an observation, not a build.
    "godot_cli_api": "observe",
    "godot_cli_playtest": "observe",
    "godot_cli_profile": "observe",
    "godot_cli_inspect": "observe",
    "godot_cli_audit": "observe",
    "godot_cli_status": "observe",
    "godot_log": "observe",
    "vision_inspect": "observe",
    "assets_audit": "observe",
    "assets_logged": "observe",
    "blender_cli_inspect": "observe",
    "blender_cli_scene_info": "observe",
    "library_state": "observe", "library_ok": "observe",
    "docs_read": "observe",
    "docs_status": "observe",
    "assets_library": "observe", "assets_search": "observe", "assets_status": "observe",
    "blender_cli_status": "observe", "blender_version": "observe", "godot_cli_status": "observe",
    "vision_status": "observe", "godot_cli": "observe", "godot_cli_audit": "observe",
    "fs_read": "observe", "fs_ls": "observe", "fs_find": "observe", "fs_grep": "observe",
    "git_status": "observe", "git_log": "observe", "git_diff": "observe",
    "git_checkpoints": "observe",
    # experiment: a variable is moved on purpose
    "godot_cli_perturb": "experiment",
    "godot_cli_spec": "experiment",
    # evaluation: the pass that decides whether the work is good enough
    "godot_cli_test": "evaluate",
    "godot_cli_validate": "evaluate",
    "godot_cli_lint": "evaluate",
    "godot_cli_smoke": "evaluate",
    "godot_cli_check_script": "evaluate",
    "godot_cli_environment": "evaluate",       # the lighting read-back is an instrument check
    # construction: the thing being built
    "fs_write": "construct", "fs_edit": "construct", "fs_txt": "construct",
    "godot_cli_scene": "construct", "godot_cli_eval": "construct",
    "godot_cli_import": "construct", "godot_cli_new_project": "construct",
    "blender_cli_generate": "construct", "blender_cli_generate_many": "construct",
    "docs_write_gdd": "construct", "docs_append": "construct",
    # integration: the result entering the body of knowledge (§3.5's phase)
    "git_milestone": "integrate", "git_commit": "integrate", "git_add": "integrate",
    "git_checkpoint": "integrate", "git_push": "integrate", "git_rollback": "integrate",
    "git_gitignore": "integrate", "git_lfs_enable": "integrate", "godot_cli_export": "integrate",
    # Vendoring an asset writes it into the project; browsing the library does not.
    "assets_vendor": "construct", "fs_mkdir": "construct",
    "godot_cli_project_setting": "construct",
}

#: Sessions the broker's scheduler ran: each is one instrument reading the project.
_ORACLE_PREFIX = "oracle:"


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


@dataclass
class Phase:
    """One phase of the cycle, or the honest admission that nobody measured it."""

    name: str
    wall_s: float | None = None
    sessions: int | None = None
    boots: int | None = None
    reads: int | None = None
    tokens: int | None = None
    unknown_tokens: int = 0            # sessions whose endpoint reported no usage
    roles: list[str] = field(default_factory=list)

    @property
    def measured(self) -> bool:
        return any(v is not None for v in (self.wall_s, self.sessions, self.boots, self.reads))


@dataclass
class CycleReport:
    """What one run's cycle cost, phase by phase — plus what it cannot say."""

    phases: dict[str, Phase]
    total_wall_s: float | None = None
    features: int | None = None
    shipped: int | None = None
    unattributed_s: float | None = None
    unattributed_names: list[str] = field(default_factory=list)
    notes_posted: int | None = None
    notes_delivered: int | None = None
    c_int_s: float | None = None                # sum of post→delivery latencies
    c_int_median_s: float | None = None
    notes: list[str] = field(default_factory=list)

    # ------------------------------------------------------------------ derived
    @property
    def dominant(self) -> str | None:
        """Which phase the loop actually spends its time in — or None when nothing was measured."""
        timed = [(p.name, p.wall_s) for p in self.phases.values()
                 if p.wall_s is not None and p.wall_s > 0]
        if not timed:
            return None
        return max(timed, key=lambda kv: kv[1])[0]

    @property
    def c_int_share(self) -> float | None:
        """Interaction overhead as a fraction of the loop's own wall clock. Unknown, not 0."""
        if self.c_int_s is None or not self.total_wall_s:
            return None
        return round(self.c_int_s / float(self.total_wall_s), 4)

    def cooperation_verdict(self) -> str:
        """§2.4's question, asked only of a sample big enough to answer it."""
        feats = int(self.features or 0)
        if feats < MIN_FEATURES:
            return (f"not answerable yet: does the human-in-the-loop help (T_H+M < min(T_H,T_M)) needs "
                    f"{MIN_FEATURES} features of evidence and this run recorded {feats}")
        share = self.c_int_share
        if share is None:
            return (f"{feats} features recorded and no steering note was ever delivered — the operator "
                    f"is not in this loop, so C_int is unmeasured, not zero")
        if share > 0.5:
            return (f"over half the loop's wall time is coordination around the operator's input "
                    f"(C_int ≈ {share:.0%}) — §2.4's 'drag' case is the measured shape of this run")
        return f"the operator's input costs C_int ≈ {share:.0%} of wall time across {feats} features"

    def lines(self) -> list[str]:
        """Sentences for the closing cost block. Silent when there is nothing measured to say."""
        out: list[str] = []
        if not any(p.measured for p in self.phases.values()):
            return out
        row = " · ".join(
            f"{p.name} " + (f"{p.wall_s:.0f}s" if p.wall_s is not None else "time unknown")
            + (f"/{p.boots}b" if p.boots else "")
            for p in (self.phases[k] for k in PHASES) if p.measured)
        out.append(f"cycle   {row}")
        dom = self.dominant
        if dom:
            out.append(f"cycle   the loop spends most of its time *{dom}*")
        if self.unattributed_s:
            out.append(f"cycle   {self.unattributed_s:.0f}s unattributed (roles/tools the table does "
                       f"not know: {', '.join(self.unattributed_names[:5])}) — said, not folded in")
        if self.c_int_s is not None:
            out.append(f"cycle   operator input: {self.notes_delivered}/{self.notes_posted} note(s) "
                       f"heard, C_int ≈ {self.c_int_s:.0f}s"
                       + (f" (median {self.c_int_median_s:.0f}s to be heard)"
                          if self.c_int_median_s is not None else ""))
        # Two different claims, two different prefixes: "what did the operator's input cost" is a
        # measurement from the receipts, and "is the human in the loop paying for itself" is the paper's
        # question, which needs a sample. Printing the second below its floor is how a metric becomes a
        # story, so the verdict row simply does not exist until `cooperation_verdict` will answer.
        verdict = self.cooperation_verdict()
        if not verdict.startswith("not answerable"):
            out.append("cycle   human-in-the-loop: " + verdict)
        return out + [f"cycle   {n}" for n in self.notes]


def _rows(workspace: Path) -> tuple[list[dict[str, Any]], list[str]]:
    path = workspace / PATH
    notes: list[str] = []
    if not path.is_file():
        return [], [f"no run log at {PATH} — the cycle is unmeasured, not free"]
    out: list[dict[str, Any]] = []
    torn = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            torn += 1
            continue
        if isinstance(row, dict):
            out.append(row)
    if torn:
        notes.append(f"{torn} torn line(s) dropped while reading the run log — the totals below are "
                     f"short by whatever they cost")
    return out, notes


def _steer(workspace: Path) -> tuple[int | None, int | None, float | None, float | None]:
    """(posted, delivered, sum of latencies, median latency). None means the files are not there."""
    posted_path = workspace / STEER_PATH
    if not posted_path.is_file():
        return None, None, None, None
    posted: dict[int, float] = {}
    for line in posted_path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
            if isinstance(row, dict) and int(row.get("seq") or 0) > 0:
                posted[int(row["seq"])] = float(row.get("ts") or 0.0)
        except (ValueError, TypeError):
            continue
    delivered: dict[int, float] = {}
    dp = workspace / STEER_DELIVERED
    if dp.is_file():
        for line in dp.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
                if isinstance(row, dict) and int(row.get("seq") or 0) in posted:
                    delivered[int(row["seq"])] = float(row.get("at") or 0.0)
            except (ValueError, TypeError):
                continue
    lat = [delivered[s] - posted[s] for s in delivered if delivered[s] >= posted[s]]
    if not lat:
        return (len(posted) or None, (len(delivered) if delivered else None), None, None)
    return len(posted), len(delivered), round(sum(lat), 2), round(statistics.median(lat), 2)


def report(workspace: Path | str, *, records: Iterable[dict[str, Any]] | None = None) -> CycleReport:
    """Attribute a run's recorded costs to the cycle's phases. Read-only, offline, never fatal."""
    root = Path(workspace).expanduser()
    notes: list[str] = []
    if records is not None:
        rows = list(records)
    else:
        rows, notes = _rows(root)
    phases: dict[str, Phase] = {k: Phase(name=k) for k in PHASES}
    unattr: list[float] = [0.0]
    unattr_names: list[str] = []

    def into(role: str, phase: str) -> Phase:
        p = phases[phase]
        if role and role not in p.roles:
            p.roles.append(role)
        return p

    for row in rows:
        ev = str(row.get("ev") or "")
        if ev == "role":
            role = str(row.get("role") or "")
            phase = ROLE_PHASE.get(role)
            if phase is None and role.startswith(_ORACLE_PREFIX):
                phase = "observe"                  # a scheduler oracle is one instrument reading
            if phase is None:
                # Named, never folded into a phase that happens to exist.
                unattr[0] += float(row.get("wall_s") or 0.0)
                if role and role not in unattr_names:
                    unattr_names.append(role)
                continue
            p = into(role, phase)
            secs = _num(row.get("wall_s"))
            p.sessions = (p.sessions or 0) + 1
            if secs is not None:
                p.wall_s = (p.wall_s or 0.0) + secs
            # The boot is attributed to the **tool that took the seat**, not to the session's job title:
            # a QA session that ran a perturb pass paid for an experiment, and charging it to "evaluate"
            # because of the role name is the name-based billing bug of AGENTS.md rule 15, one layer up.
            # Only when the row names no tools at all does the undifferentiated count fall to the
            # session's own phase — and that is the recorded truth, not a guess about the tool.
            # `box_tools` is the key; `heavy` is what `metrics.role` has always written, and a
            # ledger written by an older build must still read. One name, read under both — the
            # other way round (writer says `heavy`, reader asks for `box_tools`) is what made this
            # whole branch dead for every run ever recorded.
            raw_box = row.get("box_tools")
            if not isinstance(raw_box, dict):
                raw_box = row.get("heavy")
            box = raw_box if isinstance(raw_box, dict) else {}
            if box:
                for tool, count in sorted(box.items()):
                    n = int(count or 0)
                    if n <= 0:
                        continue
                    tp = TOOL_PHASE.get(str(tool))
                    if tp is None:
                        if str(tool) not in unattr_names:
                            unattr_names.append(str(tool))
                        continue
                    target = into(str(tool), tp)
                    target.boots = (target.boots or 0) + n
            else:
                boots = _num(row.get("engine_passes"))
                if boots:
                    p.boots = (p.boots or 0) + int(boots)
            reads = _num(row.get("reads"))
            if reads is not None:
                p.reads = (p.reads or 0) + int(reads)
            toks = _num(row.get("tokens"))
            if toks is None:
                p.unknown_tokens += 1
            else:
                p.tokens = (p.tokens or 0) + int(toks)
        elif ev == "feature":
            continue

    feats = [r for r in rows if str(r.get("ev") or "") == "feature"]
    # An unmapped *tool* is worse than an unmapped role: it means a boot was counted in no phase at
    # all, and the honest move is to say the table is stale rather than let the number go missing.
    # The names are collected first and the line is printed **only if there are names** — on the live
    # run the filter matched nothing (the unknown name was the *role* `architecture`, not a tool) and
    # the box still asserted `boots taken by  are attributed to no phase`, a confident complaint with
    # an empty subject. An unbacked accusation is worse than silence, and silence is free here.
    stale = sorted(n for n in unattr_names
                   if str(n).startswith(("godot_", "blender_", "vision_", "assets_", "library_",
                                         "docs_", "fs_", "git_", "arch_", "adr_", "art_", "asset_"))
                   and str(n).strip())
    if stale and not any(k in TOOL_PHASE for k in stale):
        notes.append("the tool table is stale: boots taken by "
                     + ", ".join(stale[:4])
                     + " are attributed to no phase — add them to TOOL_PHASE (this lane reports, it "
                       "does not guess)")
    features = len(feats) if feats else None
    shipped = sum(1 for r in feats if str(r.get("status") or "").lower() in ("done", "shipped", "ok")) if feats else None
    total = _num(sum(_num(r.get("wall_s")) or 0.0 for r in feats)) if feats else None
    posted, delivered, csum, cmed = _steer(root)
    rep = CycleReport(phases=phases, total_wall_s=total, features=features, shipped=shipped,
                      unattributed_s=round(unattr[0], 2) if unattr[0] else None,
                      unattributed_names=sorted(set(unattr_names)),
                      notes_posted=posted, notes_delivered=delivered,
                      c_int_s=csum, c_int_median_s=cmed, notes=notes)
    if features is None:
        rep.notes.append("no feature completed or failed on the record — the cycle has no denominator")
    rep.notes.append("a session's wall time belongs to its role whole; only its boots are split per "
                     "tool — a QA run that also screenshotted charges the boot to *observe* and the "
                     "minutes to *evaluate*, because the run log does not record where inside a session "
                     "the time went (and inventing that split would be inventing a measurement)")
    return rep
