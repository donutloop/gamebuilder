"""The look target: what "AAA" means here, written down so a machine can refuse to accept it.

Every studio that ships at quality has a document like this, and every autonomous loop that lacks
one ships a slideshow. Not because the model is untalented — because with no stated target there is
nothing to fail against. "Make it AAA" is a mood; *"the key light is 4× the fill, the player's
silhouette survives a 25 %-brightness thumbnail, and the palette never exceeds seven hues"* is a
requirement, and the art lead (the VLM in `core/vision.py`) can say yes or no to each line.

What lives here, and why each field earns its place in a 2026 pipeline:

* **palette / value structure** — playables are read in silhouettes and thumbnails long before they
  are read in detail; a palette is the cheapest artifact to hold an agent to and the fastest way for
  a project to look "procedural".
* **materials** — named finishes with metallic/roughness numbers, because "shiny" cannot be checked
  and `metallic 0.9 / roughness 0.25` can (and `core/assets.py` counts untextured materials as the
  placeholders they are).
* **lighting / post** — a key-to-fill ratio, a tonemapper, and an explicit post stack. Flat-lit
  scenes with no grade are the single biggest tell of an asset-flip game.
* **camera** — FOV and framing rule; the difference between a game that feels cheap and one that
  doesn't is usually here, not in the assets.
* **feel** — hit-stop, screenshake budget, coyote time, animation events, SFX/VFX per player action.
  Feel is what AAA *feels* like, and an agent that is never told about it never invents it.
* **budget** — the perf and asset numbers (`fps`, `frame_ms` p95, draw calls, triangles, megapixels)
  which the quality bar and `core/assets.py` enforce from measurements, never from claims.

Stored as `.gamebuilder/art_bible.json` (the machine truth, fingerprinted) and rendered to
`docs/ART_BIBLE.md` (the human truth). If the two disagree, the JSON is right and this module has a
bug — so `render()` is generated from the dataclass and asserted in tests, not hand-written beside it.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

HEX_RE = re.compile(r"^#?[0-9a-fA-F]{6}$")
PATH = ".gamebuilder/art_bible.json"
DOC = "docs/ART_BIBLE.md"

#: what a first pass looks like when nobody has art-directed the project yet. Deliberately opinionated:
#: an empty bible is what lets a loop ship flat-lit grey boxes and call them a prototype.
DEFAULT_PALETTE = ("#0b0f1a", "#1b2b4a", "#3fd6c9", "#ffd166", "#ef476f", "#f4f4f2")
DEFAULT_POST = ("ACES tonemap", "glow on emissives > 1.0", "SSAO", "colour grade in shadows")
DEFAULT_MATERIALS = (("wet metal", 0.9, 0.25), ("painted hull", 0.05, 0.55),
                     ("glass", 0.0, 0.08))


class BibleError(ValueError):
    """A bible the operator/agent asked for that cannot mean anything. Raise, never coerce."""

    def __init__(self, kind: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.hint = hint


@dataclass
class ArtBible:
    """The look target. Every field is either enforced by a gate or named in a critique prompt."""

    title: str = ""
    seed: str = ""
    references: list[str] = field(default_factory=list)      # compositional references, not assets
    palette: list[str] = field(default_factory=lambda: list(DEFAULT_PALETTE))
    palette_rule: str = "60/30/10 dominant/mid/accent, ≤7 hues on screen at once"
    value_rule: str = "silhouette readable at 25 % brightness and at 25 % of the window width"
    materials: list[dict[str, Any]] = field(
        default_factory=lambda: [{"name": n, "metallic": m, "roughness": r}
                                 for n, m, r in DEFAULT_MATERIALS])
    lighting: dict[str, Any] = field(default_factory=lambda: {
        "key_to_fill": 4.0,                                   # AAA shading contrast, not 1:1 flat
        "rim": True,
        "ambient": "hemisphere, cool sky / warm bounce",
        "gi": "VoxelGI or SDFGI outdoors; lightprobes indoors",
        "shadows": "one directional shadow cascade set, contact shadows on the hero object"})
    post: list[str] = field(default_factory=lambda: list(DEFAULT_POST))
    camera: dict[str, Any] = field(default_factory=lambda: {
        "fov": 75.0, "framing": "third-person over-shoulder; keep the player in the lower third",
        "shake_budget": "≤0.6° roll, ≤120 ms, never on ambient events"})
    feel: dict[str, Any] = field(default_factory=lambda: {
        "hit_stop_ms": 60,                                    # freeze frames sell impact
        "screen_shake": "on impact only, scaled by damage",
        "coyote_time_s": 0.1,                                 # forgiveness windows, not randomness
        "input_buffer_s": 0.12,
        "anim_events": "footsteps/impacts are animation events, not timers",
        "sfx_per_player_action": 1,                           # an action with no sound is unfinished
        "vfx_per_feedback_event": 1,
        # numeric halves of the same promises — `godot_cli_playtest` can only gate on a number, and a
        # budget written as "≤0.6° roll, ≤120 ms" is a sentence, not a limit
        "shake_amplitude_max": 0.6,                           # world units or degrees of camera roll
        "shake_ms_max": 160.0,
        "hit_stop_ms_max": 180.0                             # a freeze that never ends is a hang
    })
    readability: list[str] = field(default_factory=lambda: [
        "HUD contrast ≥ 4.5:1 against its backdrop",
        "the player object is distinguishable from enemies by silhouette alone",
        "no text smaller than 5 % of screen height"])
    # perf: the frame contract. `fps`/`frame_ms_p95`/`draw_calls` are compared against engine-measured
    # numbers (godot_cli_profile), never against a model's summary of them.
    perf: dict[str, Any] = field(default_factory=lambda: {
        "fps": 60.0, "frame_ms_p95": 16.7, "draw_calls": 1500, "ms_budget_warn": 20.0})
    # asset budget: see core/assets.AssetBudget for what each gate means
    assets: dict[str, Any] = field(default_factory=dict)
    updated_ts: float = 0.0

    # ------------------------------------------------------------ validation --
    def problems(self) -> list[str]:
        """Things that would make this bible unenforceable. Named, not silently fixed."""
        out: list[str] = []
        if not self.palette:
            out.append("no palette: a frame cannot be judged on colour harmony with nothing to judge against")
        bad = [c for c in self.palette if not HEX_RE.match(str(c))]
        if bad:
            out.append(f"palette entries must be #rrggbb, not {bad[:3]}")
        if len(self.palette) > 16:
            out.append(f"{len(self.palette)} palette entries is a mood board, not a palette")
        if not self.materials:
            out.append("no materials named: `core/assets.py` cannot tell a finish from a placeholder")
        for m in self.materials:
            for k in ("metallic", "roughness"):
                v = m.get(k)
                if v is not None and not (0.0 <= float(v) <= 1.0):
                    out.append(f"material {m.get('name')!r}: {k}={v} is outside 0..1")
        ratio = float(self.lighting.get("key_to_fill", 0) or 0)
        if ratio < 2.0:
            out.append(f"key:fill is {ratio}:1 — anything under 2:1 is flat-lit and reads as a "
                       f"greybox, whatever the assets are")
        if not self.post:
            out.append("no post stack: an ungraded frame is the fastest tell of an asset-flip project")
        if not self.feel:
            out.append("no feel contract: hit-stop, screenshake and audio-per-action are what an "
                       "AAA *feel* is made of, and a model never invents them unprompted")
        for k in ("fps", "frame_ms_p95"):
            v = self.perf.get(k)
            if v is None or float(v) <= 0:
                out.append(f"perf.{k} is not set, so the frame gate has nothing to measure against")
        return out

    def valid(self) -> bool:
        return not self.problems()

    # ------------------------------------------------------------- identity --
    def fingerprint(self) -> str:
        """Stable hash of the *enforceable* content — what a critique is a review of."""
        payload = {k: v for k, v in asdict(self).items() if k != "updated_ts"}
        blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]

    # ----------------------------------------------------------- for the VLM --
    def lighting_plan(self) -> dict[str, Any]:
        """The bible's lighting/post prose translated into what `godot_cli_environment` writes.

        This is where "ACES, glow, SSAO, 4:1 key to fill" stops being a paragraph and becomes engine
        properties. Every value is *derived from the document* — the tonemapper comes from the post
        stack, the ambient tint from the palette's darkest entry, the ratio from `lighting` — because
        a tool that invents its own look is exactly the thing that produces a game whose art direction
        is whatever the helper function's defaults happened to be.

        Returns {} when there is no bible at all, so the caller can refuse rather than light on guesswork.
        """
        if not self.updated_ts:
            return {}
        post = " ".join(str(p_).lower() for p_ in self.post)
        light_txt = " ".join(str(v).lower() for v in self.lighting.values())
        all_text = post + " " + light_txt

        tonemap = str(self.lighting.get("tonemap", "")).strip()
        if not tonemap:
            for name in ("AgX", "ACES", "Filmic", "Reinhard", "Linear"):
                if name.lower() in all_text:
                    tonemap = name
                    break
        tonemap = tonemap or "ACES"

        def wants(*signs: str) -> bool:
            return any(sgn in all_text for sgn in signs)

        # The palette's darkest entry is the ambient tint: an ambient colour nobody chose is how a
        # lit scene drifts away from the look target while still looking "fine" to its author.
        ambient_color = str(self.lighting.get("ambient_color", "") or "")
        if not ambient_color:
            def luma(h: str) -> float:
                h = str(h).lstrip("#")
                if len(h) != 6:
                    return 1.0
                r, g, b = (int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
                return 0.2126 * r + 0.7152 * g + 0.0722 * b
            shades = [c for c in self.palette if HEX_RE.match(str(c))]
            ambient_color = min(shades, key=luma) if shades else "#1b2b4a"

        return {
            "tonemap": tonemap,
            "exposure": float(self.lighting.get("exposure", 1.0) or 1.0),
            "glow": wants("glow", "bloom"),
            "glow_intensity": float(self.lighting.get("glow_intensity", 0.6) or 0.6),
            "ssao": wants("ssao", "ambient occlusion"),
            "ssr": wants("ssr", "screen space reflection", "screen-space reflection"),
            "fog": wants("fog", "haze", "atmospheric"),
            "fog_density": float(self.lighting.get("fog_density", 0.02) or 0.02),
            "sky": True,
            "grade": wants("grade", "grading", "lut", "tonemap", "contrast"),
            "contrast": float(self.lighting.get("contrast", 1.05) or 1.05),
            "saturation": float(self.lighting.get("saturation", 1.08) or 1.08),
            "ambient": str(self.lighting.get("ambient_source", "Color") or "Color"),
            "ambient_color": ambient_color,
            "ambient_energy": float(self.lighting.get("ambient_energy", 0.35) or 0.35),
            "key_energy": float(self.lighting.get("key_energy", 1.4) or 1.4),
            "key_to_fill": float(self.lighting.get("key_to_fill", 4.0) or 4.0),
            "rim": bool(self.lighting.get("rim", True)),
            "shadows": bool(self.lighting.get("shadows")),
        }

    def critique_brief(self) -> str:
        """The art lead's checklist. Concrete, countable, and phrased so "no" is actionable."""
        lines = [f"LOOK TARGET — judge this frame against these, not your taste."]
        if self.title:
            lines[0] = f"LOOK TARGET for {self.title!r} — judge this frame against these, not your taste."
        lines.append(f"- palette: {', '.join(self.palette[:8])} ({self.palette_rule})")
        lines.append(f"- value: {self.value_rule}")
        if self.materials:
            mats = "; ".join(f"{m.get('name')} metallic {m.get('metallic')} rough "
                             f"{m.get('roughness')}" for m in self.materials[:4])
            lines.append(f"- materials expected: {mats}")
        lines.append("- lighting: key:fill "
                     f"{self.lighting.get('key_to_fill', '?')}:1"
                     f"{', rim light required' if self.lighting.get('rim') else ''}"
                     f"; {self.lighting.get('ambient', '')}"
                     f"{'; ' + self.lighting.get('shadows', '') if self.lighting.get('shadows') else ''}")
        if self.post:
            lines.append(f"- post: {', '.join(self.post[:6])}")
        if self.camera.get("framing"):
            lines.append(f"- camera: fov {self.camera.get('fov')} — {self.camera['framing']}")
        for r in self.readability[:4]:
            lines.append(f"- readability: {r}")
        if self.references:
            lines.append(f"- composition references (structure only, never copy assets): "
                         f"{', '.join(self.references[:3])}")
        lines.append("Answer the palette/lighting/readability booleans from what is VISIBLE in this "
                     "frame; `polish` is 0-5 where 3 = a competent game frame, 5 = a store screenshot, "
                     "and 0-2 needs `missing` to name what would move it up.")
        return "\n".join(lines)

    # ---------------------------------------------------------------- for the team --
    def brief_block(self, role: str = "") -> str:
        """What a role's system brief carries. Guidance with numbers, not adjectives."""
        if not self.title and not self.palette:
            return ""
        head = f"\n\n## ART BIBLE ({self.fingerprint()})"
        body = [head,
                f"Palette: {', '.join(self.palette[:8])} — {self.palette_rule}",
                f"Value: {self.value_rule}",
                f"Lighting: key:fill {self.lighting.get('key_to_fill')}:"
                f"1{', rim' if self.lighting.get('rim') else ''}; grade: {', '.join(self.post[:4])}",
                f"Camera: fov {self.camera.get('fov')} — {self.camera.get('framing', '')}",
                "Feel: " + ", ".join(f"{k}={v}" for k, v in list(self.feel.items())[:6]),
                "Budget: " + ", ".join(f"{k}={v}" for k, v in self.perf.items())]
        if role == "artist":
            body.append("Materials to author: " + ", ".join(
                f"{m.get('name')} (metallic {m.get('metallic')}, roughness {m.get('roughness')})"
                for m in self.materials[:6]))
        if role == "qa":
            body.append("You judge the frame against this target with `vision_inspect`, and the "
                        "asset budget with `assets_audit`. A frame outside the target is a FAIL, "
                        "whatever the tests say.")
        return "\n".join(body) + "\n"


# ------------------------------------------------------------------ storage ---
class BibleStore:
    """`.gamebuilder/art_bible.json` in, `docs/ART_BIBLE.md` out — one truth, two renderings."""

    def __init__(self, workspace: str | Path) -> None:
        self.workspace = Path(workspace).expanduser()

    @property
    def path(self) -> Path:
        return self.workspace / PATH

    @property
    def doc_path(self) -> Path:
        return self.workspace / DOC

    def load(self) -> ArtBible | None:
        p = self.path
        if not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            # A corrupt bible must not read as "no target": that is how a project silently drops
            # back to shipping whatever the model felt like.
            raise BibleError("bible-corrupt", f"{p} is not readable JSON",
                             "delete it and let the design phase (core/production.py) seed a new "
                             "one — docs/ART_BIBLE.md is rendered from that file, never hand-written")
        keep = {k: v for k, v in data.items() if k in ArtBible.__dataclass_fields__}
        return ArtBible(**keep)

    def load_or_default(self) -> ArtBible:
        bible = self.load()
        return bible if bible is not None else ArtBible()

    def save(self, bible: ArtBible, *, note: str = "") -> Path:
        problems = bible.problems()
        if problems:
            raise BibleError("bible-invalid", "; ".join(problems),
                             "fix the named field — an unenforceable target is worse than none, "
                             "because it launders a subjective verdict into a 'gate'")
        bible.updated_ts = time.time()
        payload = asdict(bible)
        payload["_fingerprint"] = bible.fingerprint()
        payload["_note"] = note
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        self.render_doc(bible)
        return self.path

    def render_doc(self, bible: ArtBible) -> Path:
        """The human doc is generated from the data, so the two cannot drift apart."""
        lines = [f"# Art bible — {bible.title or '(untitled)'}", "",
                 f"Machine truth: `{PATH}` · fingerprint `{bible.fingerprint()}`", ""]
        if bible.seed:
            lines += [f"Seed: _{bible.seed}_", ""]
        if bible.references:
            lines += ["## References", "", "Structure and composition only; no asset is copied from "
                      "these.", *(f"- {r}" for r in bible.references), ""]
        lines += ["## Palette", "", "`" + "` `".join(bible.palette) + "`", "", f"_{bible.palette_rule}_",
                  "", f"_{bible.value_rule}_", "", "## Materials", ""]
        for m in bible.materials:
            lines.append(f"- **{m.get('name')}** — metallic `{m.get('metallic')}`, "
                         f"roughness `{m.get('roughness')}`")
        lines += ["", "## Lighting", ""]
        for k, v in bible.lighting.items():
            lines.append(f"- {k}: {v}")
        lines += ["", "## Post stack", "", *(f"- {p}" for p in bible.post), "", "## Camera", ""]
        for k, v in bible.camera.items():
            lines.append(f"- {k}: {v}")
        lines += ["", "## Feel contract", ""]
        for k, v in bible.feel.items():
            lines.append(f"- {k}: {v}")
        lines += ["", "## Readability", "", *(f"- {r}" for r in bible.readability), "",
                  "## Frame budget", ""]
        for k, v in bible.perf.items():
            lines.append(f"- {k}: {v}")
        if bible.assets:
            lines += ["", "## Asset budget", ""]
            for k, v in bible.assets.items():
                lines.append(f"- {k}: {v}")
        lines.append("")
        self.doc_path.parent.mkdir(parents=True, exist_ok=True)
        self.doc_path.write_text("\n".join(lines), encoding="utf-8")
        return self.doc_path
