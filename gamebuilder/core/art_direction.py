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


#: Fields whose whole point is that they are a container of something. The bible is authored by a
#: model — through `art_bible`, and since the run of 2026-12-06 also simply by writing the file — so
#: the bytes on disk are an input like any other, and every one of these has a declared shape that the
#: rest of the package reads as granted. `brief_block` says `', '.join(self.post[:4])`:
#: when `post` arrives as the object the model actually wrote, that is `KeyError: slice(None, 4, None)`
#: — raised inside *every role's brief*, so all four team members died before their first turn and the
#: run spent fifteen minutes and seven features learning it from a clipped traceback.
#: The shape is therefore checked where the bytes come in, and what can be read *is* read: see
#: `read_fields`.
LIST_FIELDS = ("references", "palette", "post", "readability")
MATERIAL_FIELDS = ("materials",)
DICT_FIELDS = ("lighting", "camera", "feel", "perf", "assets")

#: Vocabulary the design phase and the model use for the same facts the document keeps elsewhere.
#: Carried over with credit, the way `core/architecture.py` carries a design's promise onto a module:
#: the number is the author's, only the shelf is the document's. Silently dropping `budget` is what
#: made the 2026-12-06 run score `draw_calls: 1500` — the default — against a look target that had
#: said fifty, and `godot_cli_profile` then compared the game to a budget nobody had agreed to.
PERF_ALIASES = {"fps": "fps", "framerate": "fps", "frame_ms": "frame_ms_p95",
                "frame_ms_p95": "frame_ms_p95", "frame_time_ms_p95": "frame_ms_p95",
                "p95_ms": "frame_ms_p95", "draw_calls": "draw_calls", "draws": "draw_calls",
                "triangles": "triangles", "tris": "triangles", "ms_budget_warn": "ms_budget_warn"}


def _words(value: Any) -> list[str]:
    """A list of printable entries, from whatever shape the author happened to write."""
    if value is None:
        return []
    if isinstance(value, str):
        return [p.strip() for p in re.split(r"[;,\n]", value) if p.strip()]
    if isinstance(value, dict):
        # `{"tonemap": "linear", "bloom_threshold": 0.8}` is a post stack written as a config:
        # every entry survives as `key=value`, which is the same information in the document's form.
        return [f"{k}={v if not isinstance(v, (dict, list)) else json.dumps(v)}"
                for k, v in value.items() if str(k).strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(x).strip() for x in value if str(x).strip()]
    return [str(value)]


def _mapping(value: Any) -> dict[str, Any]:
    """A dict of entries, or {} when the author wrote something that cannot be one."""
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    if isinstance(value, (list, tuple)) and all(
            isinstance(x, (list, tuple)) and len(x) == 2 for x in value) and value:
        return {str(k): v for k, v in value}
    if isinstance(value, str) and "=" in value:
        return {k.split("=", 1)[0].strip(): k.split("=", 1)[1].strip()
                for k in re.split(r"[;,\n]", value) if "=" in k}
    return {}


def read_fields(data: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Read authored bytes into the fields the document declares — and say what that took.

    Returns `(fields, notes)`. A note is not a warning that can be ignored: it is rendered into
    `docs/ART_BIBLE.md` and read by `art_status`, because the alternative — quietly substituting a
    default for what the author wrote — is how a look target stops being a target. The 2026-12-06 run
    lost the agreed frame contract exactly that way (`budget` dropped, `draw_calls` scored against the
    default 1500 instead of the agreed 50) while the screen cheerfully printed the number from the
    plan three lines above it.
    """
    fields: dict[str, Any] = {}
    notes: list[str] = []
    names = set(ArtBible.__dataclass_fields__)
    for key, value in data.items():
        if key in LIST_FIELDS:
            got = _words(value)
            if not isinstance(value, (list, tuple)) and value not in (None, "", [], {}):
                notes.append(f"{key} arrived as {type(value).__name__}; read as "
                             f"{len(got)} entr(y|ies) — author it as a list of strings")
            fields[key] = got
        elif key in MATERIAL_FIELDS:
            rows = []
            for item in (value if isinstance(value, (list, tuple)) else []):
                if isinstance(item, dict):
                    rows.append({str(k): v for k, v in item.items()})
                elif isinstance(item, str):
                    bits = [b.strip() for b in item.split(":")]
                    rows.append({"name": bits[0],
                                 "metallic": float(bits[1]) if len(bits) > 1 and _isnum(bits[1]) else 0.0,
                                 "roughness": float(bits[2]) if len(bits) > 2 and _isnum(bits[2]) else 0.5})
            if not isinstance(value, (list, tuple)) and value:
                notes.append(f"materials arrived as {type(value).__name__}; kept none of it — "
                             f"author a list of {{name, metallic, roughness}}")
            fields[key] = rows
        elif key in DICT_FIELDS:
            got = _mapping(value)
            if not got and value not in (None, "", {}, []):
                notes.append(f"{key} arrived as {type(value).__name__} and cannot be read as a "
                             f"field of values; the defaults for it are in force, not your words")
            fields[key] = got
        elif key in names:
            fields[key] = value if isinstance(value, str) or key == "updated_ts" else str(value)
        elif key == "budget":
            perf = {PERF_ALIASES[k]: v for k, v in _mapping(value).items() if k in PERF_ALIASES}
            if perf:
                merged = dict(fields.get("perf") or {})
                merged.update(perf)
                fields["perf"] = merged
                notes.append(f"frame contract read from `budget` ({', '.join(f'{k}={v}' for k, v in perf.items())})")
        elif key == "background" and isinstance(value, (list, tuple)) and value:
            # A look target that names its backdrop separately is still naming the frame's colours:
            # the 2026-12-06 bible kept `background: [#05070d, #0b0f1a, #101830]` beside `palette`, and
            # dropping it meant the VLM critique judged a frame against five of its eight colours.
            pal = list(fields.get("palette") or [])
            added = [str(c) for c in value if str(c).strip() and str(c) not in pal]
            fields["palette"] = pal + added
            notes.append(f"background read into the palette: {len(added)} tone(s) — the frame is "
                         f"judged against the colours in it, backdrop included")
        elif key == "background" and HEX_RE.match(str(value or "")):
            pal = list(fields.get("palette") or [])
            if str(value) not in pal:
                pal.append(str(value))
            fields["palette"] = pal
            notes.append("background read into the palette: the frame is judged against the colours in it")
    # A nested `lighting: {key: {energy}, fill: {energy}}` is a lighting rig, not a flat spec: read the
    # ratio out of it rather than reporting the project flat-lit when nobody said it was.
    light = fields.get("lighting")
    if light and "key_to_fill" not in light:
        k, f_ = _mapping(light.get("key")), _mapping(light.get("fill"))
        try:
            ke, fe = float(k.get("energy")), float(f_.get("energy"))
            if ke > 0 and fe > 0:
                light["key_to_fill"] = round(ke / fe, 2)
                notes.append(f"key:fill read as {ke / fe:.2f}:1 from the key/fill energies you gave")
        except (TypeError, ValueError):
            pass
    unknown = sorted(set(data) - names - {"budget", "background"})
    if unknown:
        notes.append("the look target carries fields the document cannot hold: "
                     + ", ".join(unknown) + " — they are not scored, and not remembered either")
    return fields, notes


def _isnum(text: str) -> bool:
    try:
        float(text)
        return True
    except (TypeError, ValueError):
        return False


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
    #: What it took to read the bytes this bible was built from — a shape that had to be translated, a
    #: field that could not be read at all, a contract carried over from another name. Rendered into
    #: `docs/ART_BIBLE.md` and answered by `art_status`: a default standing in for an author's words is
    #: a fact about the document, and the operator is owed it (`docs/README`-grade honesty, AGENTS
    #: rule 15/20). Empty means the bytes said exactly what is here.
    read_notes: list[str] = field(default_factory=list)
    #: Which fields the bytes actually carried. Bookkeeping like `read_notes`, excluded from the
    #: fingerprint and from `says_anything()`: a reader needs to know whether the author spoke about
    #: light, and `post` having its opinionated defaults is not the author speaking.
    authored_fields: list[str] = field(default_factory=list)

    # ------------------------------------------------------------- accessors --
    def entries(self, name: str) -> list[str]:
        """The entries of a list-valued field, whatever shape the bytes in it currently hold.

        Every renderer and gate in this module goes through here. The 2026-12-05 and 2026-12-06 runs
        both show what the alternative costs: `', '.join(self.post[:4])` in a brief, `post` authored as
        an object, and a `KeyError` that killed every role session of every feature the loop then ran.
        A look target may be wrong, missing or badly spelled; it may not be able to take the team down
        with it.
        """
        return _words(getattr(self, name, None))

    def spec(self, name: str) -> dict[str, Any]:
        """The entries of a dict-valued field, or {} when they cannot be a field of values."""
        return _mapping(getattr(self, name, None))

    def material_rows(self) -> list[dict[str, Any]]:
        """`materials` as rows of `name`/`metallic`/`roughness` — the shape `core/assets.py` judges.

        A model that wrote a list of adjectives gets nothing here, and `problems()` then says the
        document has no materials; a model that wrote `wet metal:0.9:0.25` gets a row. What none of
        them may do is raise: this is read by the artist's brief, QA's asset audit and the quality bar
        in the same pass, and a crash here takes the whole team with it.
        """
        rows = getattr(self, "materials", None)
        return [dict(r) for r in (rows or []) if isinstance(r, dict)]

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
        if not self.material_rows():
            out.append("no materials named: `core/assets.py` cannot tell a finish from a placeholder")
        for m in self.material_rows():
            for k in ("metallic", "roughness"):
                v = m.get(k)
                if v is not None and not (0.0 <= float(v) <= 1.0):
                    out.append(f"material {m.get('name')!r}: {k}={v} is outside 0..1")
        ratio = float(self.spec("lighting").get("key_to_fill", 0) or 0)
        if ratio < 2.0:
            out.append(f"key:fill is {ratio}:1 — anything under 2:1 is flat-lit and reads as a "
                       f"greybox, whatever the assets are")
        if not self.entries("post"):
            out.append("no post stack: an ungraded frame is the fastest tell of an asset-flip project")
        if not self.feel:
            out.append("no feel contract: hit-stop, screenshake and audio-per-action are what an "
                       "AAA *feel* is made of, and a model never invents them unprompted")
        for k in ("fps", "frame_ms_p95"):
            v = self.spec("perf").get(k)
            if v is None or float(v) <= 0:
                out.append(f"perf.{k} is not set, so the frame gate has nothing to measure against")
        return out

    def valid(self) -> bool:
        return not self.problems()

    # ------------------------------------------------------------- identity --
    def says_anything(self) -> bool:
        """Does this document state something the empty one would not have?

        The distinction `lighting_plan()` and the AAA gates need, and which neither a timestamp nor
        "is the file on disk" can answer: a hand-authored file has no store stamp, and an empty one has
        full of defaults. Compared against `ArtBible()` itself, field by field, so the two definitions
        cannot drift when a field is added — a new opinionated default counts as silence, not content.
        """
        blank = ArtBible()
        for f in ArtBible.__dataclass_fields__:
            if f in ("title", "seed", "updated_ts", "read_notes", "authored_fields"):
                continue
            if asdict(self)[f] != asdict(blank)[f]:
                return True
        return False

    def fingerprint(self) -> str:
        """Stable hash of the *enforceable* content — what a critique is a review of."""
        # `read_notes` is excluded like `updated_ts`: it records how the bytes were read, not what the
        # target asks, and leaving it in made the fingerprint change on a save/load round trip — the
        # same look target arriving at a new id because the loader had explained itself.
        skip = ("updated_ts", "read_notes", "authored_fields")
        payload = {k: v for k, v in asdict(self).items() if k not in skip}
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

        "Returns {} when there is no bible at all, so the caller can refuse rather than light on guesswork.

        "No bible at all" is measured by content, not inferred from a bookkeeping field. It used to be
        `if not self.updated_ts: return {}` — a timestamp the store sets when IT saves — so a look
        target an agent authored by hand (the 2026-12-06 designer wrote `.gamebuilder/art_bible.json`
        with `fs_write`) read as no target at all: `godot_cli_environment` answered
        `[no-target] no art bible to light from` twice, the circuit breaker counted two identical
        failures and halted the engineer's eight-minute session, and the operator was told the project
        had no art direction while the folder held one.

        The other half of the contract still holds, and `test_no_document_means_no_plan` pins it: an
        all-defaults object is not somebody's target either — the defaults are opinionated on purpose,
        which is exactly why they must not light a scene nobody directed. So the test is "does this
        object say anything the empty document would not have said?", not "did the store touch it?".
        """
        if not self.says_anything():
            return {}
        post = " ".join(str(p_).lower() for p_ in self.entries("post"))
        light_txt = " ".join(str(v).lower() for v in self.spec("lighting").values())
        all_text = post + " " + light_txt

        light = self.spec("lighting")
        tonemap = str(light.get("tonemap", "")).strip()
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
        ambient_color = str(self.spec("lighting").get("ambient_color", "") or "")
        if not ambient_color:
            def luma(h: str) -> float:
                h = str(h).lstrip("#")
                if len(h) != 6:
                    return 1.0
                r, g, b = (int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
                return 0.2126 * r + 0.7152 * g + 0.0722 * b
            shades = [c for c in self.entries("palette") if HEX_RE.match(str(c))]
            ambient_color = min(shades, key=luma) if shades else "#1b2b4a"

        return {
            "tonemap": tonemap,
            "exposure": float(self.spec("lighting").get("exposure", 1.0) or 1.0),
            "glow": wants("glow", "bloom"),
            "glow_intensity": float(self.spec("lighting").get("glow_intensity", 0.6) or 0.6),
            "ssao": wants("ssao", "ambient occlusion"),
            "ssr": wants("ssr", "screen space reflection", "screen-space reflection"),
            "fog": wants("fog", "haze", "atmospheric"),
            "fog_density": float(self.spec("lighting").get("fog_density", 0.02) or 0.02),
            "sky": True,
            "grade": wants("grade", "grading", "lut", "tonemap", "contrast"),
            "contrast": float(self.spec("lighting").get("contrast", 1.05) or 1.05),
            "saturation": float(self.spec("lighting").get("saturation", 1.08) or 1.08),
            "ambient": str(self.spec("lighting").get("ambient_source", "Color") or "Color"),
            "ambient_color": ambient_color,
            "ambient_energy": float(self.spec("lighting").get("ambient_energy", 0.35) or 0.35),
            "key_energy": float(self.spec("lighting").get("key_energy", 1.4) or 1.4),
            "key_to_fill": float(self.spec("lighting").get("key_to_fill", 4.0) or 4.0),
            "rim": bool(self.spec("lighting").get("rim", True)),
            "shadows": bool(self.spec("lighting").get("shadows")),
        }

    def critique_brief(self) -> str:
        """The art lead's checklist. Concrete, countable, and phrased so "no" is actionable."""
        lines = [f"LOOK TARGET — judge this frame against these, not your taste."]
        if self.title:
            lines[0] = f"LOOK TARGET for {self.title!r} — judge this frame against these, not your taste."
        lines.append(f"- palette: {', '.join(self.entries('palette')[:8])} ({self.palette_rule})")
        lines.append(f"- value: {self.value_rule}")
        mats_rows = self.material_rows()
        if mats_rows:
            mats = "; ".join(f"{m.get('name')} metallic {m.get('metallic')} rough "
                             f"{m.get('roughness')}" for m in mats_rows[:4])
            lines.append(f"- materials expected: {mats}")
        lines.append("- lighting: key:fill "
                     f"{self.spec("lighting").get('key_to_fill', '?')}:1"
                     f"{', rim light required' if self.spec("lighting").get('rim') else ''}"
                     f"; {self.spec("lighting").get('ambient', '')}"
                     f"{'; ' + self.spec("lighting").get('shadows', '') if self.spec("lighting").get('shadows') else ''}")
        post_entries = self.entries("post")
        if post_entries:
            lines.append(f"- post: {', '.join(post_entries[:6])}")
        if self.spec("camera").get("framing"):
            lines.append(f"- camera: fov {self.spec("camera").get('fov')} — {self.spec("camera")['framing']}")
        for r in self.entries("readability")[:4]:
            lines.append(f"- readability: {r}")
        if self.references:
            lines.append(f"- composition references (structure only, never copy assets): "
                         f"{', '.join(self.entries('references')[:3])}")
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
        post_brief = ", ".join(self.entries("post")[:4])
        body = [head,
                f"Palette: {', '.join(self.entries('palette')[:8])} — {self.palette_rule}",
                f"Value: {self.value_rule}",
                f"Lighting: key:fill {self.spec("lighting").get('key_to_fill')}:"
                f"1{', rim' if self.spec('lighting').get('rim') else ''}; grade: {post_brief}",
                f"Camera: fov {self.spec('camera').get('fov')} — {self.spec('camera').get('framing', '')}",
                "Feel: " + ", ".join(f"{k}={v}" for k, v in list(self.spec("feel").items())[:6]),
                "Budget: " + ", ".join(f"{k}={v}" for k, v in self.spec("perf").items())]
        if role == "artist":
            body.append("Materials to author: " + ", ".join(
                f"{m.get('name')} (metallic {m.get('metallic')}, roughness {m.get('roughness')})"
                for m in self.material_rows()[:6]))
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
        # Read, don't trust. The bytes may have been written by the model — through `art_bible`, or by
        # `fs_write` to this very path, which is what the 2026-12-06 run's designer did — and the
        # document's whole authority rests on being read into the shapes its readers assume.
        fields, notes = read_fields(data)
        if data and not fields:
            # Bytes that produced no readable field at all are not an empty bible; they are an
            # unreadable one, and the two need different sentences (rule 15). An absent/empty file is
            # different again — that is no target yet, and `load()` already answers None for it.
            raise BibleError("bible-unreadable", f"{p} holds no field this document understands",
                             "read it with `art_bible(action='read')`, or let the designer author a new "
                             "one with `art_bible(action='set', fields=…)` — docs/ART_BIBLE.md is "
                             "rendered from that file, never hand-written")
        try:
            fields["updated_ts"] = float(fields.get("updated_ts") or 0.0)
        except (TypeError, ValueError):
            notes.append(f"updated_ts={fields.get('updated_ts')!r} is not a time; the store's own "
                         f"stamp is unknown, which is said rather than guessed")
        bible = ArtBible(**fields)
        bible.read_notes = notes
        bible.authored_fields = sorted(fields)
        return bible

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
        lines += ["", "## Post stack", "", *(f"- {p}" for p in bible.entries("post")), "", "## Camera", ""]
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
