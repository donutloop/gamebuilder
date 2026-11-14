"""`vision_inspect` — the agent asks what a captured frame actually shows.

Registered unconditionally and refusing at call time, like every other lane: without the inference
endpoint the answer is `[unavailable] …`, never a shrug. A missing, tiny or non-image frame is a
refusal naming the fix, because the whole point of this lane is that a visual claim must be backed
by a critique of the pixels that are actually on disk.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from ..core.vision import VisionReviewer, art_direction_from, review_path
from ..safety.guard import Tier
from .base import ToolResult, ToolSpec

log = logging.getLogger("gamebuilder.tools.art")

_IMG_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")


def _newest_frame(roots: list[Path]) -> Path | None:
    """Newest real image under the artifact roots. Reviews and logs are not frames."""
    best: Path | None = None
    for root in roots:
        if not root.is_dir():
            continue
        for cand in root.rglob("*"):
            if not cand.is_file() or cand.suffix.lower() not in _IMG_SUFFIXES:
                continue
            if best is None or cand.stat().st_mtime > best.stat().st_mtime:
                best = cand
    return best


class VisionTools:
    def __init__(self, cfg, caps, jail, wd, guard=None, journal=None, client: Any = None):
        self.cfg = cfg
        self.caps = caps
        self.jail = jail
        self.wd = wd
        self.guard = guard
        self.journal = journal
        self.client = client

    def _reviewer(self) -> VisionReviewer:
        client = self.client
        if client is None:
            from ..llm.client import LLMClient          # local import: no import-time socket
            client = LLMClient(self.cfg.llm)
        return VisionReviewer(self.cfg, client, gate=self.wd)

    def _gdd_art_direction(self) -> str:
        """What the frame is judged against: the agreed look target first, GDD prose otherwise.

        The bible is machine truth with a fingerprint, so a verdict can later be checked against the
        target it was given for; a paragraph in the design doc cannot be hashed, which is why it is
        the fallback rather than the source.
        """
        try:
            from ..core.art_direction import BibleStore, BibleError
            b = BibleStore(self.cfg.paths.workspace).load()
            if b is not None:
                return b.critique_brief()
        except BibleError as exc:
            log.warning("art bible unreadable, judging against the GDD instead: %s", exc)
        except Exception:                                        # noqa: BLE001 - absence is not a
            return ""                                            #        failure worth crashing on
        if self.journal is None:
            return ""
        try:
            return art_direction_from(self.journal.read("gdd") or "")
        except Exception:                               # noqa: BLE001 - absence is not a failure
            return ""

    # ------------------------------------------------------------------ tool
    def inspect(self, path: str = "", question: str = "", brief: str = "",
                against_gdd: bool = True) -> ToolResult:
        if not self.caps.have("inference"):
            return ToolResult(False, error="the vision lane needs the inference endpoint",
                              kind="unavailable", hint=self.caps.install_hint("inference"))
        if path:
            target: Path | None = Path(str(path))
        else:
            art = Path(self.cfg.paths.artifacts_dir)
            target = _newest_frame([art / "frames", art,
                                    Path(self.cfg.paths.workspace) / ".gamebuilder" / "frames"])
            if target is None:
                return ToolResult(
                    False, error="no captured frame to look at", kind="no-frame",
                    hint="capture one first: godot_cli_screenshot(scene=..., "
                         "out='.gamebuilder/frames/last.png') — needs xvfb plus a GL context; a "
                         "hand-written 1×1 PNG does not count as a frame and will be refused")
        try:
            target = self.jail.check_read(target)
        except Exception as exc:                           # SafetyViolation -> a tool error
            return ToolResult(False, error=f"frame refused: {exc}", kind="outside-jail",
                              hint="frames must live inside the workspace "
                                   "(.gamebuilder/frames is where the capture lane writes)")

        art_direction = self._gdd_art_direction() if against_gdd else ""
        res = self._reviewer().review(target, brief=brief, art_direction=art_direction,
                                      question=question)
        if not res.ok:
            return ToolResult(False, error=res.error, kind=res.kind or "vision-failed",
                              hint=res.hint, meta={"frame": str(target)})
        c, fr = res.critique, res.frame
        judged = ("the art bible (its fingerprint is stamped on this verdict)" if art_direction
                  else "nothing (no art bible, no Art Direction section in the GDD)")
        lines = [res.verdict_line(),
                 f"  saw: {c['observed'] or '(nothing reported)'}",
                 f"  frame: {fr.brief()}",
                 f"  judged against: {judged}"]
        if c["missing"]:
            lines.append("  missing: " + "; ".join(c["missing"][:5]))
        if c["fix"]:
            lines.append(f"  highest-value fix: {c['fix']}")
        lines.append(f"  recorded: {Path(res.artefact).name if res.artefact else '(not written)'}")
        return ToolResult(
            ok=not res.blocking, content="\n".join(lines),
            error=("" if not res.blocking else
                   (f"the reviewer saw a blank/black frame: {c['observed'] or '(nothing)'}"
                    if c["blank"] else
                    f"frame review came back severity=blocking: {c['observed'] or '(nothing)'}")),
            data={"frame": fr.path, "sha256": fr.sha256, "width": fr.width, "height": fr.height,
                  "artefact": res.artefact, "model": res.model, "tokens": res.tokens, **c},
            kind="ok" if not res.blocking else "vision-blocking",
            meta={"review_path": res.artefact or str(review_path(target)), "verdict": c,
                  "frame": fr})

    def status(self) -> ToolResult:
        frames_dir = Path(self.cfg.paths.artifacts_dir) / "frames"
        frames = (sorted((f for f in frames_dir.glob("*") if f.suffix.lower() in _IMG_SUFFIXES),
                         key=lambda p: p.stat().st_mtime, reverse=True)
                  if frames_dir.is_dir() else [])
        lines = [f"inference endpoint: {'up' if self.caps.have('inference') else 'DOWN'}",
                 f"model: {self.cfg.llm.model}", f"frames on disk: {len(frames)}"]
        for f in frames[:3]:
            lines.append(f"  {f.name} ({f.stat().st_size // 1024} KiB) "
                         f"{'reviewed' if review_path(f).is_file() else 'NEVER REVIEWED'}")
        if frames and not any(review_path(f).is_file() for f in frames):
            lines.append("  no frame has ever been reviewed — visual claims are currently unchecked")
        return ToolResult(True, content="\n".join(lines), data={"frames": [str(f) for f in frames]})


def specs(vt: VisionTools) -> list[ToolSpec]:
    return [
        ToolSpec("vision_inspect",
                 "Look at a captured frame with the multimodal model and get a structured critique: "
                 "blank/black detection, what is actually visible, whether it matches the GDD's Art "
                 "Direction, and the highest-value fix. `path` defaults to the newest frame under "
                 ".gamebuilder/frames. A missing, tiny or non-image frame is refused — a visual "
                 "claim with no reviewed frame behind it is not evidence.",
                 {"type": "object", "properties": {
                     "path": {"type": "string", "description": "frame to review (default: newest)"},
                     "question": {"type": "string", "description": "what to answer specifically"},
                     "brief": {"type": "string", "description": "what the feature should show"},
                     "against_gdd": {"type": "boolean", "default": True}},
                  "additionalProperties": False},
                 vt.inspect, tier=Tier.HEAVY, category="vision", requires=("inference",),
                 when_to_use="After every visual/art feature, before asking to commit it: the frame "
                             "gate wants a critique of the frame, not a description of it."),
        ToolSpec("vision_status",
                 "Report the vision lane: endpoint state, frames on disk, and which frames have "
                 "never been reviewed.",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 vt.status, tier=Tier.READ, category="vision"),
    ]
