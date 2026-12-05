"""Project journal — `docs/GDD.md`, `docs/STATE.md`, `docs/ERRORS.md`, `docs/ASSETS.md`.

AGENTS.md makes these four files load-bearing, not documentation theatre:

  GDD.md     the plan the agent commits to (mechanics, milestones, acceptance tests)
  STATE.md   the compaction target — when history is truncated, this is what the next
             turn is told, so it has to be a real architectural summary
  ERRORS.md  the circuit breaker's diagnostic dump, written when the loop halts
  ASSETS.md  licence/source provenance for every generated or placeholder asset

All writes go through the jail. ASSETS.md is generated from an append-only JSONL so the
provenance record survives even if a human edits the markdown.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..safety.sandbox import WorkspaceJail

log = logging.getLogger("gamebuilder.journal")

GDD_SECTIONS = [
    "Concept", "Core Loop", "Mechanics", "Content Scope", "Art Direction",
    "Audio", "Architecture", "Milestones", "Acceptance Tests", "Risks",
]

STATE_HEADER = (
    "<!-- Written by gamebuilder compaction. The agent resumes from this file: "
    "keep it factual, current, and complete enough to continue cold. -->\n")

GDD_TEMPLATE = """# Game Design Document — {title}

> Maintained by `gamebuilder` on {host}. Head: {head}
> Engine: {engine} (headless only) · Assets: Blender (headless `-b -P`) · Host: NVIDIA GB10 unified memory
> Every claim below is only true once a machine has checked it — see Verification Log.

## Concept
{brief}

## Core Loop
<!-- The 10–60 second loop the player repeats. One sentence per stage. -->
-

## Mechanics
<!-- One bullet per mechanic; state the rule the player can exploit, if any. -->
-

## Content Scope
<!-- Exact counts: levels, enemies, items, UI screens. 'Polish pass' is not a scope. -->
-

## Art Direction
<!-- Low-poly/Hi-poly, palette, triangle budget per asset, target draw calls. -->
-

## Audio
<!-- Music tracks, SFX list, mixing bus. -->
-

## Architecture
<!-- Scenes, assemblies (asmdef), systems, save format, input map. -->
-

## Milestones
<!-- Micro-milestones the agent commits to; each must be verifiable by a build or test. -->
| # | Milestone | Verify command | Status |
|---|---|---|---|
| 1 | Bootstrap project + parsing entry scene | `godot_cli_validate` | pending |

## Performance Budget
<!-- Hard numbers the slice must hit on this node, measured not guessed:
     target FPS, frame time p95, triangles drawn, draw calls, texture memory. -->
-

## Acceptance Tests
<!-- What "done" means, expressed as EditMode/PlayMode tests or a screenshot protocol. -->
- [ ] Project compiles with 0 errors
- [ ] EditMode tests green

## Verification Log
<!-- One line per committed milestone: the tool that ran, the verdict, the artefact path.
     Append with `docs_append kind=gdd`; never write a milestone here that has no verdict. -->

## Risks
- Unified-memory exhaustion (watchdog enforces; no OOM-killer on this host)
"""

ASSETS_HEADER = """# Asset Provenance

| Generated | Asset | Kind | Generator | Lic. | Source | Stats | Notes |
|---|---|---|---|---|---|---|---|
"""


class Journal:
    def __init__(self, cfg, jail: WorkspaceJail, *, create: bool = True):
        """`create=False` is the reader's constructor: a diagnostic that reports on `docs/GDD.md`
        must not be the thing that creates the project's document tree (AGENTS.md rule 8 — this is
        where `status` used to invent a GDD and then print `GDD ok`)."""
        self.cfg = cfg
        self.jail = jail
        self.dir = cfg.paths.docs_dir
        if create:
            self.dir.mkdir(parents=True, exist_ok=True)
        self.gdd = self.dir / "GDD.md"
        self.state = self.dir / "STATE.md"
        self.errors = self.dir / "ERRORS.md"
        self.assets = self.dir / "ASSETS.md"
        self._assets_jsonl = cfg.paths.artifacts_dir / "assets.jsonl"
        self._ops: list[dict[str, Any]] = []
        self.last_edit_ts: float = 0.0
        self.edits_since_compile: int = 0
        self.host = "unknown"

    # ------------------------------------------------------- file-op tracking
    def note_file_op(self, kind: str, rel: str) -> None:
        ts = time.time()
        if kind in ("write", "edit", "delete"):
            self.last_edit_ts = ts
            self.edits_since_compile += 1
        self._ops.append({"kind": kind, "path": rel, "ts": ts})
        if len(self._ops) > 2000:
            del self._ops[:500]

    def edits_since(self, ts: float) -> int:
        return sum(1 for o in self._ops if o["ts"] >= ts and o["kind"] in ("write", "edit"))

    def touched_files(self, n: int = 25) -> list[str]:
        seen: list[str] = []
        for op in reversed(self._ops):
            if op["path"] not in seen:
                seen.append(op["path"])
            if len(seen) >= n:
                break
        return seen

    def compile_finished(self) -> None:
        self.edits_since_compile = 0

    # ------------------------------------------------------------- GDD
    def ensure_gdd(self, brief: str, title: str = "") -> Path | None:
        """Seed docs/GDD.md once. Returns the path when it created it, None if it existed —
        overwriting an authored design doc because the model called this twice would be a
        data-destroying bug, so 'already there' is a distinct answer."""
        import platform
        self.host = platform.node()
        if self.gdd.is_file():
            return None
        body = GDD_TEMPLATE.format(title=title or (brief.splitlines() or ["untitled"])[0][:60],
                                  host=self.host, head="(no commits yet)",
                                  engine=getattr(self, "engine", "Godot"),
                                  brief=brief.strip() or "(brief pending)")
        target = self.jail.check_write("docs/GDD.md")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
        return target

    def read(self, kind: str) -> str:
        path = {"gdd": self.gdd, "state": self.state, "errors": self.errors,
                "assets": self.assets}.get(kind)
        if path is None:
            return f"(unknown doc '{kind}'; try gdd|state|errors|assets)"
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""

    def append(self, kind: str, text: str) -> Path:
        path = {"gdd": self.gdd, "state": self.state, "errors": self.errors,
                "assets": self.assets}[kind]
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(text.rstrip("\n") + "\n")
        return path

    def write_state(self, summary: str, meta: dict[str, Any] | None = None) -> Path:
        target = self.jail.check_write("docs/STATE.md")
        target.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        lines = [STATE_HEADER, f"\n# Session State — {stamp}\n"]
        for k, v in (meta or {}).items():
            lines.append(f"- **{k}**: {v}\n")
        lines.append("\n" + summary.strip() + "\n")
        target.write_text("".join(lines), encoding="utf-8")
        self.state = target
        return target

    def append_error(self, *, tool: str, fingerprint: str, detail: str,
                     occurrences: int, suggestion: str, context: str = "") -> Path:
        target = self.jail.check_write("docs/ERRORS.md")
        target.parent.mkdir(parents=True, exist_ok=True)
        fresh = not target.is_file()
        head = ("# Error Log\n\nWritten automatically when the circuit breaker halts the loop.\n"
                if fresh else "")
        block = [
            head,
            f"\n## {time.strftime('%Y-%m-%d %H:%M:%S')} — `{tool}` "
            f"(fingerprint `{fingerprint}`, {occurrences} consecutive)\n",
            f"- **status**: HALTED, awaiting a strategy change from the operator\n",
            f"- **detail**:\n\n```\n{detail[:6000]}\n```\n",
        ]
        if context:
            block.append(f"- **context**:\n\n```\n{context[:3000]}\n```\n")
        if suggestion:
            block.append(f"- **suggested next strategy**: {suggestion}\n")
        with target.open("a", encoding="utf-8") as fh:
            fh.write("".join(block))
        self.errors = target
        return target

    # ----------------------------------------------------------- ASSETS
    def log_asset(self, *, name: str, path: str, kind: str, generator: str,
                  license_: str = "Generated-by-agent (own work)",
                  source: str = "procedural", stats: str = "", notes: str = "") -> None:
        row = (f"| {time.strftime('%Y-%m-%d %H:%M')} | `{name}` | {kind} | `{generator}` | "
               f"{license_} | {source} | {stats} | {notes} |\n")
        self.assets.parent.mkdir(parents=True, exist_ok=True)
        if not self.assets.is_file():
            self.assets.write_text(ASSETS_HEADER, encoding="utf-8")
        with self.assets.open("a", encoding="utf-8") as fh:
            fh.write(row)
        self._assets_jsonl.parent.mkdir(parents=True, exist_ok=True)
        with self._assets_jsonl.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.time(), "name": name, "path": path,
                                 "kind": kind, "generator": generator,
                                 "license": license_, "source": source,
                                 "stats": stats, "notes": notes}) + "\n")

    def asset_count(self) -> int:
        if not self._assets_jsonl.is_file():
            return 0
        with self._assets_jsonl.open("r", encoding="utf-8") as fh:   # not a leaked handle per call
            return sum(1 for line in fh if line.strip())

    def recent_assets(self, n: int = 10) -> list[dict[str, Any]]:
        if not self._assets_jsonl.is_file():
            return []
        rows = [json.loads(l) for l in self._assets_jsonl.read_text().splitlines() if l.strip()]
        return rows[-n:]

    # ------------------------------------------------------------- status
    def status(self) -> dict[str, Any]:
        errors_written = self.errors.is_file()
        return {"gdd": self.gdd.is_file(),
                "gdd_chars": self.gdd.stat().st_size if self.gdd.is_file() else 0,
                "state": self.state.is_file(),
                "state_chars": self.state.stat().st_size if self.state.is_file() else 0,
                "errors": errors_written,
                # A file that was never written and a file that was written and holds nothing are two
                # facts, and `docs_status` used to print both of them as `ERRORS: clean`. The
                # 2026-12-05 run's designer read that word about a project whose error log had never
                # existed, and went on to plan around a box it believed had reported nothing: absence
                # is `unknown`, never zero (AGENTS rule 15, the same sentence one row further out).
                "errors_written": errors_written,
                "errors_chars": self.errors.stat().st_size if errors_written else 0,
                "assets_logged": self.asset_count(),
                "pending_edits": self.edits_since_compile,
                "touched": self.touched_files(8)}
