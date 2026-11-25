"""Occasional pictures of the game while it is being built — for the human, never for a gate.

The loop already knows how to take a screenshot: `godot_cli_screenshot` boots the engine under
Xvfb and writes a PNG. What it did not have is a *reason* to. The tool is called when the model
decides to look at the art, which means the dashboard showed a picture only on the days the agent
happened to feel artistic — and a builder watching a five-minute feature have no idea what the game
now looks like.

So the lane takes the picture itself, at a seam it already has, and writes down what it photographed:
which feature was in flight, which role was holding the box, what the file's bytes actually are.

Three rules keep this honest:

* **it is a caller, not an engine.** the shot goes through the tool registry, so the guard, the
  capability probe, the memory admission and the one device seat all stay in front of it — the same
  rule `core/broker_lanes.py` holds for the scheduler. A camera that built its own `GodotCLI` would
  be a second, unaudited way to boot an engine.
* **a picture is not evidence.** nothing in the loop reads this journal to decide anything; the
  visual *gate* is `core/vision.py` reviewing the bytes a claim was made about, and that stays where
  it is. What lives here is a caption for a human, and the panel says whether anybody has actually
  looked at the picture rather than inventing a grade.
* **absence is a sentence.** no Godot, no Xvfb, approval switched off, budget of pictures spent —
  each is recorded with its reason, so the screen can say why the strip is empty instead of showing
  a decorative hole.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

#: where the pictures go — the same folder the cockpit's `<img>` route is confined to
FRAMES_DIR = "frames"
#: what names a shot as the loop's own, so a model capture and a camera capture stay distinguishable
SHOT_PREFIX = "progress-"
#: the manifest, beside the live journal it is shown in
SHOT_LOG = "live/shots.jsonl"
#: a picture smaller than this is a failed capture wearing a PNG's clothes (see core/quality.py's floor)
MIN_BYTES = 2048
#: how many records the manifest keeps (a week-long autopilot must not hoard screenshots)
MAX_SHOTS = 40
#: the file is believed only when these bytes are at its front
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@dataclass
class Shot:
    """One photograph, as the camera recorded it. `ok=False` records *why there is none*."""

    file: str = ""                       # project-relative, e.g. `.gamebuilder/frames/progress-….png`
    at: float = 0.0
    feature: str = ""
    role: str = ""
    moment: str = ""
    scene: str = ""
    bytes: int = 0
    width: int = 0
    height: int = 0
    sha: str = ""
    ok: bool = True
    why: str = ""                        # the named reason when ok is False
    secs: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"file": self.file, "at": round(self.at, 2), "feature": self.feature,
                "role": self.role, "moment": self.moment, "scene": self.scene,
                "bytes": int(self.bytes), "width": int(self.width), "height": int(self.height),
                "sha": self.sha, "ok": bool(self.ok), "why": self.why,
                "secs": round(float(self.secs), 2)}

    @property
    def name(self) -> str:
        return Path(self.file).name if self.file else ""


def _slug(text: str, limit: int = 28) -> str:
    words = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return words[:limit].strip("-") or "run"


def read_shots(workspace: Path | str, *, limit: int = 12) -> list[Shot]:
    """The manifest, newest first. A torn line is skipped; a missing file is a named absence.

    The bytes are re-checked on read (magic + size), because a picture deleted or truncated after it
    was taken is not the picture the camera saw — the same currency rule the frame reviews obey.
    """
    ws = Path(workspace).expanduser().resolve()
    path = ws / ".gamebuilder" / SHOT_LOG
    if not path.is_file():
        return []
    out: list[Shot] = []
    for line in reversed(path.read_text(encoding="utf-8", errors="replace").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue                                        # a torn write is dropped, never fatal
        if not isinstance(rec, dict):
            continue
        # known fields only: a manifest written by a newer loop must still be readable by this one
        known = Shot.__dataclass_fields__
        shot = Shot(**{k: rec[k] for k in known
                       if k in rec and isinstance(rec[k], type(known[k].default))})
        if not shot.ok:
            out.append(shot)                                # a recorded refusal is information
            if len(out) >= limit:
                break
            continue
        target = ws / shot.file
        size = target.stat().st_size if target.is_file() else 0
        if size < MIN_BYTES or target.read_bytes()[:8] != PNG_MAGIC:
            shot.ok = False
            shot.why = (f"{shot.file} is not there any more" if not size
                        else "the file behind this picture is not a PNG")
            out.append(shot)
            continue
        shot.bytes = size
        out.append(shot)
        if len(out) >= limit:
            break
    return out[:limit]


def caption(shot: Shot) -> str:
    """One plain sentence for the strip. Measurements only: what was photographed, when, how big."""
    if not shot.ok:
        return shot.why or "the camera could not take a picture"
    size = f"{shot.width}×{shot.height} " if shot.width and shot.height else ""
    return (f"{size}{shot.bytes // 1024} KiB · "
            + (f"while {shot.role} was working on " if shot.role else "")
            + (f"“{shot.feature}” " if shot.feature else "")
            + (f"({shot.moment})" if shot.moment else "")).strip(" ·(").strip()


class ProgressShots:
    """The loop's own camera. Bounded by construction, and quiet by policy.

    Every bound is a real one: one shot per feature, a minimum gap between pictures, and a ceiling
    for the whole run. Each of those exists because a screenshot is a full engine boot under a GL
    context — the most expensive thing the box does apart from the model — and a camera that fired on
    every seam would spend the feature's own time budget on scenery.
    """

    def __init__(self, cfg: Any, *, workspace: Path | str,
                 call: Callable[[str, dict[str, Any]], Any] | None = None,
                 clock: Callable[[], float] = time.time,
                 mono: Callable[[], float] = time.monotonic,
                 enabled: bool = True, per_feature: int = 1, min_gap_s: float = 240.0,
                 max_per_run: int = 8, width: int = 960, height: int = 540,
                 frames: int = 30, reporter: Callable[[str], None] | None = None) -> None:
        self.cfg = cfg
        self.ws = Path(workspace).expanduser().resolve()
        self.call = call
        # two clocks on purpose: `clock` stamps the record a human reads (wall time), `mono` measures
        # the gap between shots. Stamping with a monotonic clock would put "09:41:02" next to a
        # picture taken at midnight, which is the sort of confident wrong number this project keeps
        # having to take back.
        self.clock = clock
        self.mono = mono
        self.enabled = bool(enabled)
        self.per_feature = max(0, int(per_feature))
        self.min_gap_s = max(0.0, float(min_gap_s))
        self.max_per_run = max(0, int(max_per_run))
        self.width = int(width or 0)
        self.height = int(height or 0)
        self.frames = max(1, int(frames or 30))
        self.reporter = reporter or (lambda m: None)
        self.taken = 0
        self._per_feature: dict[str, int] = {}
        # None means "no picture yet" — 0.0 would not, because a monotonic clock is legitimately
        # small just after boot, and a falsy first timestamp is how a minimum gap silently never
        # applies to the first feature of a run.
        self._last_at: float | None = None
        self.reason = ""                                    # why the strip is empty, in one sentence

    def reset(self) -> None:
        """New run, new picture budget (and new per-feature counters)."""
        self.taken = 0
        self._per_feature = {}
        self._last_at = None
        self.reason = ""

    # ------------------------------------------------------------------ bounds
    def _refusal(self, why: str, *, feature: str = "", role: str = "", moment: str = "") -> None:
        """Record why nothing was photographed. Silence here would read as 'nothing to show'."""
        self.reason = why
        self._write(Shot(at=float(self.clock()), feature=feature, role=role, moment=moment,
                         ok=False, why=why))

    def _ready(self) -> str:
        """Can a picture be taken at all? Returns '' when yes, the reason when no."""
        if not self.enabled:
            return "the camera is switched off (--no-shots)"
        if self.taken >= self.max_per_run:
            return f"the run's picture budget ({self.max_per_run}) is spent"
        # an engine boot is a heavy pass; when the operator wants to approve heavy passes, the
        # camera is not allowed to answer for them
        if not bool(getattr(getattr(self.cfg, "safety", None), "auto_approve", True)):
            return "heavy passes need approval, so the camera does not run unattended"
        if self.call is None:
            return "no tool lane is wired to take pictures"
        caps = getattr(self.cfg, "godot", None)
        if caps is not None and not bool(getattr(caps, "enabled", True)):
            return "godot is switched off for this project"
        return ""

    # ------------------------------------------------------------------- write
    def shoot(self, *, feature: str = "", role: str = "", moment: str = "",
              scene: str = "") -> Shot | None:
        """Take one picture if the bounds allow it. Never raises; never decides anything.

        Returns the Shot (which may itself record a refusal), or None when the bounds said no — a
        caller does not need to be told twice that it is not time for a photograph.
        """
        why = self._ready()
        if why:
            if self.reason != why:                          # say it once, not on every seam
                self._refusal(why, feature=feature, role=role, moment=moment)
            return None
        key = _slug(feature or "run")
        if self._per_feature.get(key, 0) >= self.per_feature:
            return None
        now = float(self.clock())
        moment_mono = float(self.mono())
        if self._last_at is not None and moment_mono - self._last_at < self.min_gap_s:
            return None                                     # too soon: the last one is still current
        name = f"{SHOT_PREFIX}{time.strftime('%H%M%S', time.localtime(now))}-{key}.png"
        # the tool writes where it is told, and the panel will only ever serve frames from
        # .gamebuilder/frames — ask for the path that is both true, or the picture lands somewhere
        # the strip can never show and the manifest points at a file that does not exist
        rel = f".gamebuilder/{FRAMES_DIR}/{name}"
        t0 = self.mono()
        try:
            res = self.call("godot_cli_screenshot",
                            {"scene": scene, "out": rel, "frames": self.frames,
                             "width": self.width, "height": self.height})
        except Exception as exc:                            # noqa: BLE001 - a camera is never fatal
            self._refusal(f"the camera failed: {type(exc).__name__}: {exc}",
                          feature=feature, role=role, moment=moment)
            return None
        secs = max(0.0, float(self.mono()) - t0)
        ok = bool(getattr(res, "ok", False))
        data = getattr(res, "data", {}) or {}
        png = str(data.get("png") or "")
        target = (self.ws / png) if png else (self.ws / rel)
        try:
            size = target.stat().st_size if target.is_file() else 0
        except OSError:
            size = 0
        if not ok or size < MIN_BYTES or not target.is_file():
            why = str(getattr(res, "error", "") or getattr(res, "kind", "") or "")
            self._refusal(f"no picture: {why or 'the engine wrote nothing'}",
                          feature=feature, role=role, moment=moment)
            return None
        blob = target.read_bytes()
        if blob[:8] != PNG_MAGIC:
            self._refusal(f"no picture: {name} is not a PNG", feature=feature, role=role,
                          moment=moment)
            return None
        w, h = _dims(blob)
        shot = Shot(file=f".gamebuilder/{FRAMES_DIR}/{target.name}", at=now, feature=feature,
                    role=role, moment=moment, scene=scene, bytes=size, width=w, height=h,
                    sha=hashlib.sha256(blob).hexdigest()[:16], ok=True, secs=secs)
        self._write(shot)
        self.taken += 1
        self._per_feature[key] = self._per_feature.get(key, 0) + 1
        self._last_at = moment_mono
        self.reason = ""
        self.reporter(f"  ▸ picture of the game: {shot.file} "
                      f"({shot.width or '?'}×{shot.height or '?'}, {shot.bytes // 1024} KiB)")
        return shot

    def _write(self, shot: Shot) -> None:
        path = self.ws / ".gamebuilder" / SHOT_LOG
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            lines: list[str] = []
            if path.is_file():
                lines = [ln for ln in path.read_text(encoding="utf-8",
                                                     errors="replace").splitlines() if ln.strip()]
            lines.append(json.dumps(shot.to_dict(), ensure_ascii=False))
            # the newest entries are the ones the panel draws, so the *old* ones go when it compacts
            if len(lines) > MAX_SHOTS:
                lines = lines[-MAX_SHOTS:]
            tmp = path.parent / f".{path.name}.tmp"
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            tmp.replace(path)                               # atomic: no torn manifest, ever
        except OSError:
            self.reason = self.reason or "the picture manifest could not be written"


def _dims(blob: bytes) -> tuple[int, int]:
    """The picture's own size, from its header — never from what the tool claimed it asked for."""
    from .assets import _image_dims
    try:
        got = _image_dims(blob)
    except Exception:                                       # noqa: BLE001 - a header is not worth a crash
        return 0, 0
    return (int(got[0]), int(got[1])) if got else (0, 0)
