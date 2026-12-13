"""Give the agent eyes: a frame in, a *structured* critique out.

Until this existed the multimodal endpoint was wired up and never used — the agent authored art
blind and "looks good" was unverifiable prose. The TODO called it P0 for exactly that reason, and
the whole module is built around the one way this feature fails usefully in the real world:

* **The frame has to be a frame.** A 1×1 white PNG is the classic fake "we looked at it" artefact —
  it is small, it is a valid PNG, and it will make any VLM answer "white". So dimensions and byte
  size are read from the file's own header before anything is sent, and a degenerate image is
  refused rather than reviewed.
* **The model has to have been handed it.** The payload carries OpenAI `image_url` parts; a
  text-only payload would come back with a fluent description of a picture that never left disk.
* **The answer is data, not prose.** Strict json_schema: `blank`, `readable`, `observed`,
  `matches_brief`, `missing[]`, `severity`, `fix`. Unparseable or unavailable fails **closed** —
  `ok=False`, no verdict — because a vision pass that defaults to "looks fine" is how an art
  milestone ships a black screen.
* **It is evidence, not a memory.** Each review is written next to the frame as
  `<frame>.review.json` with the frame's sha256, so the quality gate can demand a critique *of
  that exact frame*, captured *after* it was taken — a stale review of an older screenshot is the
  second-cheapest way to fool a visual gate, after not looking at all.

The critique is asked against the GDD's Art Direction section, so "matches the design" is a
question about the project's own words and not about anyone's taste.
"""

from __future__ import annotations

import hashlib
import json
import logging
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("gamebuilder.vision")

#: formats the capture lanes actually produce, checked by magic bytes rather than by extension
_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"
_WEBP_RIFF = b"RIFF"

REVIEW_SUFFIX = ".review.json"

#: minimum bytes for "a frame of a game" — a hand-written PNG is usually a few hundred
MIN_FRAME_BYTES = 4096

#: minimum sane dimensions for "a frame of a game", in px. A 1×1 or 16×16 thumbnail proves nothing
MIN_DIMENSION = 64

#: host memory the review pass itself needs (frame read + base64 + HTTP body), in GiB
VISION_MEM_GIB = 0.5

CRITIQUE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "blank": {"type": "boolean"},
        "readable": {"type": "boolean"},
        "observed": {"type": "string"},
        "matches_brief": {"type": "boolean"},
        "missing": {"type": "array", "items": {"type": "string"}},
        "severity": {"type": "string", "enum": ["ok", "minor", "blocking"]},
        "fix": {"type": "string"},
        # The AAA dimensions. Separate booleans rather than one score: a frame that nails the
        # palette and fails the readability rule needs an actionable "no", and a single 0-10
        # number is where subjective judgement goes to hide behind a plausible digit.
        "palette_ok": {"type": "boolean"},
        "lighting_ok": {"type": "boolean"},
        "readability_ok": {"type": "boolean"},
        "polish": {"type": "integer", "minimum": 0, "maximum": 5},
    },
    "required": ["blank", "readable", "observed", "matches_brief", "missing",
                 "severity", "fix", "palette_ok", "lighting_ok", "readability_ok", "polish"],
    "additionalProperties": False,
}

SYSTEM = (
    "You are the art lead reviewing ONE screenshot of a game being built autonomously on a single "
    "GPU node. Look at the image and report only what is actually visible in it. Rules: "
    "(1) If the image is empty, black, a solid colour, an error dialog or a missing-texture "
    "checkerboard, set blank=true and severity=blocking. "
    "(2) Never invent content that is not visible; if you cannot tell what something is, say so "
    "in `observed` rather than guessing. "
    "(3) `matches_brief` is about the stated design, not your taste. "
    "(4) `missing` lists concrete gaps a programmer could act on ('player ship not visible', "
    "'no HUD', 'text unreadable at this size'), and `fix` names the single most important one. "
    "(5) When a LOOK TARGET is supplied, `palette_ok` / `lighting_ok` / `readability_ok` answer it "
    "from what is visible in THIS frame — a target you cannot see evidence of is `false`, not "
    "`true` by charity. `polish` is 0-5: 3 is a competent game frame, 5 is a store screenshot, and "
    "anything 0-2 must be justified in `missing`. Judge the target, never your taste. "
    "Output ONLY JSON matching the schema."
)


# ------------------------------------------------------------------ frames ---
@dataclass
class Frame:
    path: str
    bytes: int
    sha256: str
    width: int
    height: int
    fmt: str
    mtime: float

    def brief(self) -> str:
        return (f"{Path(self.path).name} {self.width}×{self.height} {self.fmt} "
                f"{self.bytes // 1024} KiB sha256:{self.sha256[:12]}")


def image_dims(data: bytes) -> tuple[int, int, str] | None:
    """(w, h, format) from the file's own header — no Pillow, no network, no trust in the name.

    PNG IHDR and JPEG SOFn are fixed-offset enough to parse by hand, which is the point: the
    caller may be looking at a file the model just wrote.
    """
    if data.startswith(_PNG) and len(data) >= 24:
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h), "png"
    if data.startswith(_JPEG):
        i = 2
        n = len(data)
        while i + 9 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return int(w), int(h), "jpg"
            seg = struct.unpack(">H", data[i + 2:i + 4])[0] if i + 4 <= n else 0
            i += 2 + seg
            continue
        return None
    if data[:4] == _WEBP_RIFF and data[8:12] == b"WEBP" and len(data) >= 30:
        # VP8/VP8L/VP8X all differ; the two common ones are enough for a capture lane
        if data[20:30][:4] == b"VP8X":
            w = int.from_bytes(data[24:27], "little") + 1
            h = int.from_bytes(data[27:30], "little") + 1
            return w, h, "webp"
        if data[20:24] == b"VP8 ":
            w = struct.unpack("<H", data[26:28])[0] & 0x3FFF
            h = struct.unpack("<H", data[28:30])[0] & 0x3FFF
            return w, h, "webp"
    return None


@dataclass
class VisionResult:
    """Everything a caller needs to either act on the critique or refuse to believe it."""

    ok: bool = False
    error: str = ""
    kind: str = ""
    hint: str = ""
    frame: Frame | None = None
    critique: dict[str, Any] = field(default_factory=dict)
    artefact: str = ""
    model: str = ""
    tokens: int = 0
    wall_s: float = 0.0

    @property
    def blocking(self) -> bool:
        c = self.critique or {}
        return bool(c.get("blank")) or c.get("severity") == "blocking"

    def verdict_line(self) -> str:
        c = self.critique or {}
        if not self.ok:
            return f"vision: {self.error or self.kind or 'no verdict'}"
        flag = {"ok": "looks ok", "minor": "minor issues", "blocking": "BLOCKING"}.get(
            str(c.get("severity")), "?")
        bits = [f"vision {flag}", f"blank={bool(c.get('blank'))}",
                f"matches_brief={bool(c.get('matches_brief'))}"]
        if c.get("missing"):
            bits.append("missing: " + ", ".join(str(m)[:40] for m in list(c["missing"])[:3]))
        return " · ".join(bits)


def target_stamp(art_direction: str | None) -> str:
    """A stable id for the look target a verdict was given against.

    A frame reviewed against yesterday's palette is as stale as a screenshot of yesterday's build,
    and just as easy to mistake for evidence — so the review carries the target's stamp and the
    gates compare it before crediting the verdict.
    """
    text = (art_direction or "").strip()
    if not text:
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def review_path(frame_path: Path | str) -> Path:
    return Path(str(frame_path) + REVIEW_SUFFIX)


def load_review(frame_path: Path | str) -> dict[str, Any] | None:
    """The recorded critique for this exact frame, or None. Corrupt files read as absent."""
    p = review_path(frame_path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def review_is_current(frame_path: Path | str) -> bool:
    """True only if a review exists for the frame that is on disk *now*.

    Both halves matter: the same path may hold a new screenshot, and a review of the old one would
    otherwise keep passing the gate forever. The sha256 is the claim; the mtime catches a review
    written before the frame was re-captured.
    """
    p = Path(frame_path)
    if not p.is_file():
        return False
    review = load_review(p)
    if not review:
        return False
    try:
        st = p.stat()
        want = hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        return False
    return (str(review.get("frame_sha256")) == want
            and float(review.get("frame_mtime", -1)) == float(st.st_mtime))


def read_frame(path: Path | str, *, min_bytes: int = MIN_FRAME_BYTES,
               min_dim: int = MIN_DIMENSION) -> tuple[Frame | None, VisionResult]:
    """Validate a candidate frame. Returns (frame, None) or (None, refusal)."""
    p = Path(path)
    if not p.is_file():
        return None, VisionResult(error=f"no frame at {p}", kind="no-frame",
                                  hint="capture one with godot_cli_screenshot (needs xvfb + a GL "
                                       "context) and pass its path")
    try:
        data = p.read_bytes()
    except OSError as exc:
        return None, VisionResult(error=f"cannot read {p}: {exc}", kind="unreadable")
    dims = image_dims(data)
    if dims is None:
        return None, VisionResult(error=f"{p} is not a PNG/JPEG/WebP image", kind="not-an-image",
                                  hint="the capture lane writes PNG; check the path points at a real "
                                       "screenshot and not at a text log")
    w, h, fmt = dims
    if len(data) < min_bytes or w < min_dim or h < min_dim:
        return None, VisionResult(
            error=(f"{p} is {w}×{h} / {len(data)} B — too small to be a frame of a game"),
            kind="degenerate-frame",
            hint=f"a {w}×{h} image cannot prove the game renders: capture the real viewport "
                 f"(>= {min_dim}px on each side, >= {min_bytes} bytes) with godot_cli_screenshot")
    return Frame(path=str(p), bytes=len(data),
                 sha256=hashlib.sha256(data).hexdigest(), width=w, height=h, fmt=fmt,
                 mtime=p.stat().st_mtime), None


# --------------------------------------------------------------- the reviewer
def art_direction_from(gdd_text: str) -> str:
    """The `## Art Direction` section of docs/GDD.md, or "" when the project never wrote one.

    The critique is asked against the project's own words; taste is not a gate. Silence here is
    reported to the caller rather than papered over with a generic 'looks good?' prompt.
    """
    if not gdd_text:
        return ""
    marker_low = gdd_text.find("## Art Direction")
    if marker_low < 0:
        return ""
    start = marker_low + len("## Art Direction")
    nxt = gdd_text.find("\n## ", start)
    return (gdd_text[start:nxt] if nxt != -1 else gdd_text[start:]).strip()


class VisionReviewer:
    """One multimodal request per call, fenced and cheap: thinking off, small token budget.

    `gate` is the memory watchdog: a VLM pass contends with inference and with a running game for
    the one GB10, so heavy GPU work must queue rather than stack (M-GPU).
    """

    def __init__(self, cfg, client, gate: Any = None, *, max_tokens: int = 320):
        self.cfg = cfg
        self.client = client
        self.gate = gate
        self.max_tokens = int(max_tokens)

    def build_prompt(self, *, brief: str = "", art_direction: str = "", question: str = "",
                     frame: Frame | None = None) -> str:
        lines = ["Review this one screenshot of the game."]
        if brief:
            lines += ["", "What the feature is meant to be:", brief.strip()[:900]]
        if art_direction:
            lines += ["", "Art Direction from docs/GDD.md (judge against these words, not taste):",
                      art_direction.strip()[:1200]]
        if question:
            lines += ["", "Answer specifically:", question.strip()[:400]]
        if frame:
            lines += ["", f"(Capture: {frame.brief()} — it was taken by the engine, not authored.)"]
        return "\n".join(lines)

    def review(self, frame_path: Path | str, *, brief: str = "", art_direction: str = "",
               question: str = "", record: bool = True) -> VisionResult:
        frame, refusal = read_frame(frame_path,
                                    min_bytes=int(getattr(getattr(self.cfg, "quality", None),
                                                          "min_frame_bytes", MIN_FRAME_BYTES)))
        if frame is None:
            return refusal
        if self.client is None:
            return VisionResult(error="no inference client available", kind="unavailable",
                                hint=f"start the local vLLM stack ({getattr(getattr(self.cfg, 'llm', None), 'base_url', '?')}) "
                                     "or set GB_BASE_URL; a visual gate without eyes is not a gate",
                                frame=frame)
        if self.gate is not None:
            # The pixels travel over HTTP, but the frame is read and base64-encoded in-process and
            # the endpoint is the same single GB10 a game pass may be sitting on: ask, don't stack.
            try:
                verdict = self.gate.admission(VISION_MEM_GIB, tier="heavy")
            except Exception:                                   # noqa: BLE001 - gate bug, not refusal
                log.debug("watchdog admission raised", exc_info=True)
                verdict = None
            if verdict is not None and not verdict.allowed:
                return VisionResult(error=f"vision pass refused: {verdict.reason}",
                                    kind="memory", frame=frame,
                                    hint=f"retry when MemAvailable recovers "
                                         f"({verdict.available_gib:.1f} GiB free now)")
        import base64
        try:
            b64 = base64.b64encode(Path(frame.path).read_bytes()).decode("ascii")
        except OSError as exc:
            return VisionResult(error=f"cannot encode frame: {exc}", kind="unreadable",
                                frame=frame)
        mime = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}[frame.fmt]
        url = f"data:{mime};base64,{b64}"
        prompt = self.build_prompt(brief=brief, art_direction=art_direction, question=question,
                                   frame=frame)
        t0 = time.time()
        try:
            from ..safety.gpu import GATE                    # device work: queue, don't stack
            seat = GATE.heavy(
                "vision:review",
                timeout_s=float(getattr(getattr(self.cfg, "host", None), "gpu_wait_s", 45.0)),
                need_quiescence=bool(getattr(getattr(self.cfg, "host", None), "gpu_admission",
                                             True)))
        except Exception:                                    # noqa: BLE001 - gate bug is not a refusal
            seat = None
        if seat is None:
            return VisionResult(error="GPU gate unavailable", kind="gpu-busy", frame=frame)
        with seat as permit:
            if not permit.allowed:
                return VisionResult(error=f"vision pass refused: {permit.reason}",
                                    kind="gpu-busy", frame=frame,
                                    hint="a sculta pass, an engine pass or a live completion owns "
                                         "the GB10; retry once it drains, or widen the window with "
                                         "GB_HOST_GPU_WAIT_S")
            # A review cut mid-JSON by the token cap is *not* "not JSON" (rule 35's lesson, which
            # the vision lane never got): on snake_03122026 (2026-12-08) a long `observed`
            # description hit the 320-token default four times, each reply was reported as
            # "vision reply was not JSON", and the retry was asked under the same cap — the same
            # truncation, billed as a model failure. The cap is a hypothesis about the review's
            # size, not a resource limit: one wider ask, bounded, and the truncation names itself.
            budget = max(256, int(self.max_tokens))
            data = None
            for attempt in range(2):
                try:
                    res = self.client.complete(
                        prompt, system=SYSTEM, thinking=False, max_tokens=budget,
                        images=[url],
                        extra={"response_format": {"type": "json_schema",
                                                   "json_schema": {"name": "frame_review",
                                                                   "schema": CRITIQUE_SCHEMA,
                                                                   "strict": True}}})
                except Exception as exc:                      # noqa: BLE001 - the caller decides
                    log.debug("vision call failed", exc_info=True)
                    return VisionResult(error=f"{type(exc).__name__}: {exc}", kind="llm-error",
                                        hint="the endpoint may not accept image_url parts; check the "
                                             "served model is multimodal before trusting any visual "
                                             "verdict",
                                        frame=frame)
                text = (getattr(res, "text", "") or "").strip()
                data = _parse_json(text)
                if data is not None:
                    break
                if str(getattr(res, "finish_reason", "") or "") == "length" and attempt == 0:
                    budget = max(budget * 4, 1600)          # a wider letterbox, bounded
                    continue
                break
        if data is None:
            if str(getattr(res, "finish_reason", "") or "") == "length":
                return VisionResult(
                    error=f"vision reply hit its {budget}-token cap mid-review "
                          f"({len(text)} chars produced, finish_reason=length) — it began as JSON "
                          f"and never closed: this is not evidence the model answers in prose",
                    kind="vision-truncated", frame=frame,
                    hint="fail-closed: no verdict was recorded, so a visual gate may not be "
                         "satisfied by this call — ask again with a larger max_tokens, or capture "
                         "a clearer frame")
            return VisionResult(error=f"vision reply was not JSON: {text[:120]!r}",
                                kind="vision-unparseable", frame=frame,
                                hint="fail-closed: no verdict was recorded, so a visual gate may "
                                     "not be satisfied by this call — retry or capture a clearer frame")
        usage = getattr(res, "usage", None)
        # A blank frame cannot match the design brief: it shows nothing of it. On snake_13122026 the
        # reviewer answered `blank=true, severity=blocking` *and* `matches_brief=true` in the same
        # breath about a uniform dark-grey frame, and a verdict that contradicts itself is worse than
        # one that is merely strict — a gate reading "matches" from a frame with no content is being
        # lied to by the instrument. `blank` is the measurement; `matches_brief` is a claim about
        # content, and there is no content to match. One judge, one consistent answer.
        blank = bool(data.get("blank"))
        out = VisionResult(
            ok=True, frame=frame,
            critique={"blank": blank, "readable": bool(data.get("readable")),
                      "observed": str(data.get("observed") or "")[:600],
                      "matches_brief": bool(data.get("matches_brief")) and not blank,
                      "missing": [str(m)[:120] for m in (data.get("missing") or [])][:8],
                      "severity": str(data.get("severity") or "ok").lower(),
                      "fix": str(data.get("fix") or "")[:400],
                      "palette_ok": bool(data.get("palette_ok")),
                      "lighting_ok": bool(data.get("lighting_ok")),
                      "readability_ok": bool(data.get("readability_ok")),
                      "polish": int(data.get("polish") or 0),
                      # which LOOK TARGET this verdict belongs to: a review of the old target is
                      # not a review of this one, so `review_is_current` can say so
                      "target": target_stamp(art_direction)},
            model=str(getattr(res, "model", "") or getattr(self.cfg.llm, "model", "")),
            tokens=int(getattr(usage, "total", 0) or 0), wall_s=time.time() - t0)
        if record:
            out.artefact = str(self._record(frame, out))
        return out

    def _record(self, frame: Frame, res: "VisionResult") -> str:
        p = review_path(frame.path)
        payload = {"ev": "vision_review", "ts": time.time(),
                   "frame": str(frame.path), "frame_sha256": frame.sha256,
                   "frame_mtime": frame.mtime, "frame_bytes": frame.bytes,
                   "width": frame.width, "height": frame.height, "format": frame.fmt,
                   "model": res.model, "tokens": res.tokens, "wall_s": round(res.wall_s, 3),
                   **res.critique}
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        except OSError:                                         # noqa: BLE001 - a lost artefact is
            log.warning("could not write %s", p, exc_info=True)  # not a lost verdict
            return ""
        return str(p)


def _parse_json(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    start, end = text.find("{"), text.rfind("}")
    if not (0 <= start < end):
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None
