"""Procedural PBR map synthesis — albedo/normal/ORM PNGs from the look target, stdlib only.

Why this exists: `core/assets.py` counts a material as **placeholder art** unless it ships real
texture maps, and the AAA quality bar refuses on that. Until now the asset lane could only set
Principled *factors* (`metallic 0.9`, `roughness 0.2`) — which is exactly what a flat-coloured
greybox looks like to the audit — so the bar was stricter than the producer's capability, which is a
bug, not a standard. This module closes that gap without pretending to be something it is not: no
Substance, no scanned 4K library, no photographic asset store. What it does is synthesise **tileable,
palette-driven, deterministic** maps from the art bible's own colours, in pure stdlib (`zlib`/`struct`
write the PNGs), so the loop can author the thing the gate demands and the audit can measure it.

Three properties are load-bearing, and each has a test:

* **Tileable.** Noise lattices wrap at their period, so an asset tiled across a floor shows no seam.
  Non-tiling textures are the fastest tell of a procedural placeholder.
* **Derived from the document.** Colours come from `ArtBible.palette`; a palette nobody agreed on is
  refused rather than filled in with grey. The same seed and palette must give the same bytes.
* **Not a constant.** A map that is one flat value is a factor pretending to be a texture, so
  `TextureError` refuses roughness/normal sets with no variation, and the generator reports the range
  it produced so the number can be checked rather than admired.
"""

from __future__ import annotations

import json
import math
import re
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HEX_RE = re.compile(r"^#?[0-9a-fA-F]{6}$")
SIZES = (64, 128, 256, 512, 1024, 2048)
GENERATOR = "gb-textures-1"

__all__ = ["TextureError", "KINDS", "TextureSet", "generate_set", "maps_for", "write_png_rgb",
           "hex_rgb", "rgb_hex", "srgb_to_linear", "mix"]


class TextureError(Exception):
    """A map that cannot be honoured. `kind`/`hint` follow the tool-error convention."""

    def __init__(self, kind: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.hint = hint


# ----------------------------------------------------------------- colour utils
def hex_rgb(value: str) -> tuple[float, float, float]:
    h = str(value).strip().lstrip("#")
    if not HEX_RE.match("#" + h):
        raise TextureError("bad-palette", f"{value!r} is not a #rrggbb colour",
                           hint="palette entries are hex; the tool will not guess at 'deep sea blue'")
    return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))          # type: ignore[return-value]


def rgb_hex(rgb: tuple[float, float, float]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*[max(0, min(255, int(round(c * 255)))) for c in rgb])


def srgb_to_linear(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def mix(a: tuple[float, float, float], b: tuple[float, float, float], t: float) -> tuple[float, float, float]:
    t = max(0.0, min(1.0, t))
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t)


# ----------------------------------------------------------------- tile noise --
def _hash2(xi: int, yi: int, period: int, seed: int) -> float:
    """Deterministic lattice value in [0,1). Indices wrap at `period`, which is what makes every
    field below tile: the cell at x=period-1 and the cell at x=0 are neighbours, not a cut."""
    xi %= period
    yi %= period
    h = (xi * 374761393 + yi * 668265263 + seed * 1442695040888963407) & 0xFFFFFFFF
    h = ((h ^ (h >> 13)) * 1274126177) & 0xFFFFFFFF
    h = (h ^ (h >> 16)) & 0xFFFFFFFF
    return h / float(0xFFFFFFFF)


def _fade(t: float) -> float:
    return t * t * (3.0 - 2.0 * t)


def value_noise(x: float, y: float, period: int = 8, seed: int = 0) -> float:
    """Smoothed, tileable value noise in [0,1] over the unit square."""
    x -= math.floor(x)
    y -= math.floor(y)
    fx, fy = x * period, y * period
    x0, y0 = int(math.floor(fx)), int(math.floor(fy))
    tx, ty = _fade(fx - x0), _fade(fy - y0)
    v00 = _hash2(x0, y0, period, seed)
    v10 = _hash2(x0 + 1, y0, period, seed)
    v01 = _hash2(x0, y0 + 1, period, seed)
    v11 = _hash2(x0 + 1, y0 + 1, period, seed)
    a = v00 + (v10 - v00) * tx
    b = v01 + (v11 - v01) * tx
    return a + (b - a) * ty


def fbm(x: float, y: float, seed: int = 0, base: int = 4, octaves: int = 4,
        gain: float = 0.5) -> float:
    """Multi-octave tileable noise. Each octave doubles an integer lattice period, so the sum still
    wraps at the unit square — the reason this is used instead of a screen-space hash."""
    total = 0.0
    norm = 0.0
    amp = 1.0
    period = max(1, int(base))
    for o in range(max(1, int(octaves))):
        total += amp * value_noise(x, y, period, seed + 7919 * o)
        norm += amp
        amp *= gain
        period *= 2                                        # integer doubling keeps the wrap intact
    return total / norm if norm else 0.0


def voronoi(x: float, y: float, cells: int = 8, seed: int = 0) -> float:
    """Tileable F1 distance (0 = on a feature point) normalised to [0,1]."""
    x -= math.floor(x)
    y -= math.floor(y)
    fx, fy = x * cells, y * cells
    cx, cy = int(math.floor(fx)), int(math.floor(fy))
    best = 4.0
    for oy in (-1, 0, 1):
        for ox in (-1, 0, 1):
            gx, gy = cx + ox, cy + oy
            px = gx + (0.5 + 0.45 * (_hash2(gx, gy, cells, seed) * 2.0 - 1.0))
            py = gy + (0.5 + 0.45 * (_hash2(gx, gy, cells, seed + 31) * 2.0 - 1.0))
            dx, dy = px - fx, py - fy
            # wrap the *cell* distance too, or the tile edges tear
            wx = min(abs(dx), cells - abs(dx))
            wy = min(abs(dy), cells - abs(dy))
            best = min(best, math.hypot(wx, wy))
    return min(1.0, best / max(0.35, cells * 0.35))


def wave(x: float, y: float, freq: float = 6.0, seed: int = 0, warp: float = 0.35) -> float:
    """Panel lines / brushed metal: a wrapped sine with a noise-warped axis."""
    w = (value_noise(x, y, 8, seed + 5) - 0.5) * warp
    v = math.sin((y + w) * freq * math.tau) * 0.5 + 0.5
    return v


# ------------------------------------------------------------------- the kinds
# A recipe is not a colour: it is which field drives height, which drives colour break-up, how much
# roughness varies, and how strong the normal is. These numbers are what "material study" means when
# there is no artist on the box — tuned to read as metal/stone/panel rather than as noise.
KINDS: dict[str, dict[str, Any]] = {
    "metal":     {"field": "fbm", "base": 8, "oct": 4, "contrast": 0.22, "rough": 0.28,
                  "rough_var": 0.16, "metal": 0.92, "normal": 0.35, "grime": 0.25},
    "panel":     {"field": "wave", "base": 7.0, "oct": 3, "contrast": 0.30, "rough": 0.45,
                  "rough_var": 0.22, "metal": 0.70, "normal": 0.80, "grime": 0.35},
    "rust":      {"field": "voronoi", "base": 10, "oct": 4, "contrast": 0.48, "rough": 0.72,
                  "rough_var": 0.30, "metal": 0.35, "normal": 1.05, "grime": 0.55},
    "stone":     {"field": "fbm", "base": 5, "oct": 5, "contrast": 0.40, "rough": 0.80,
                  "rough_var": 0.22, "metal": 0.03, "normal": 1.15, "grime": 0.45},
    "rock":      {"field": "fbm", "base": 4, "oct": 6, "contrast": 0.44, "rough": 0.85,
                  "rough_var": 0.20, "metal": 0.02, "normal": 1.35, "grime": 0.40},
    "circuit":   {"field": "voronoi", "base": 12, "oct": 3, "contrast": 0.42, "rough": 0.36,
                  "rough_var": 0.26, "metal": 0.65, "normal": 0.75, "grime": 0.20},
    "energy":    {"field": "wave", "base": 11.0, "oct": 3, "contrast": 0.55, "rough": 0.22,
                  "rough_var": 0.30, "metal": 0.20, "normal": 0.45, "grime": 0.12},
    "cloth":     {"field": "wave", "base": 34.0, "oct": 2, "contrast": 0.20, "rough": 0.88,
                  "rough_var": 0.14, "metal": 0.0, "normal": 0.60, "grime": 0.18},
}


def _field(kind: str, x: float, y: float, seed: int) -> float:
    r = KINDS[kind]
    f = r["field"]
    if f == "voronoi":
        n = voronoi(x, y, max(3, int(r["base"])), seed)
        for o in range(1, max(1, int(r["oct"]))):
            n += value_noise(x, y, max(2, int(r["base"])) * (2 ** o), seed + 101 * o) / (2 ** o)
        return min(1.0, n / 1.4)
    if f == "wave":
        return wave(x, y, float(r["base"]), seed)
    return fbm(x, y, seed, max(2, int(r["base"])), max(1, int(r["oct"])))


# -------------------------------------------------------------------- PNG out --
def write_png_rgb(path: Path, size: int, pixels: list[tuple[float, float, float]]) -> Path:
    """8-bit RGB PNG, written by hand: stdlib has no encoder and a dependency is not free here.

    Filter 0 per scanline is deliberate — it keeps the encoder 20 lines and the decoder (ours, in
    `core/assets.py`, and every engine's) honest. Colour space is the caller's business: albedo is
    authored in sRGB, normal/ORM are linear data and the *consumer* tags them Non-Color.
    """
    if len(pixels) != size * size:
        raise TextureError("bad-field", f"expected {size * size} pixels, got {len(pixels)}",
                           hint="the field and the map size must agree")
    raw = bytearray()
    stride = size * 3
    for row in range(size):
        raw.append(0)                                    # filter type: None
        for c in pixels[row * size:(row + 1) * size]:
            raw.append(max(0, min(255, int(round(c[0] * 255)))))
            raw.append(max(0, min(255, int(round(c[1] * 255)))))
            raw.append(max(0, min(255, int(round(c[2] * 255)))))
    comp = zlib.compress(bytes(raw), 9)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n"
                     + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", comp)
                     + chunk(b"IEND", b""))
    return path


# ------------------------------------------------------------------ the set ---
@dataclass
class TextureSet:
    """One material's maps on disk, plus the numbers that let a human disagree with them."""

    name: str
    kind: str
    size: int
    seed: int
    palette: list[str]
    files: dict[str, str] = field(default_factory=dict)
    rough_range: tuple[float, float] = (0.0, 0.0)
    normal_range: tuple[float, float] = (0.0, 0.0)
    mean_rgb: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"generator": GENERATOR, "name": self.name, "kind": self.kind, "size": self.size,
                "seed": self.seed, "palette": self.palette, "files": dict(self.files),
                "roughness_range": [round(self.rough_range[0], 3), round(self.rough_range[1], 3)],
                "normal_range": [round(self.normal_range[0], 3), round(self.normal_range[1], 3)],
                "mean_basecolor": self.mean_rgb}

    def paths(self) -> list[Path]:
        return [Path(self.files[k]) for k in ("basecolor", "normal", "orm", )
                if self.files.get(k)]


def generate_set(out_dir: str | Path, name: str, kind: str = "metal", size: int = 512,
                 palette: list[str] | None = None, seed: int = 1337,
                 metallic: float | None = None, roughness: float | None = None) -> TextureSet:
    """Write `<name>_basecolor.png`, `_normal.png`, `_orm.png` and a provenance sidecar.

    Palette is mandatory: the whole point is that the asset matches the look target. Pass the
    art bible's palette (or its own defaults) rather than a tool-local grey.
    """
    kind = (kind or "").strip().lower()
    if kind not in KINDS:
        raise TextureError("bad-kind", f"unknown material kind {kind!r}",
                           hint="kinds: " + ", ".join(sorted(KINDS)))
    try:
        size_i = int(size)
    except (TypeError, ValueError):
        raise TextureError("bad-size", f"texture size {size!r} is not a number",
                           hint="use one of: " + ", ".join(str(s) for s in SIZES)) from None
    if size_i not in SIZES:
        raise TextureError("bad-size", f"texture size {size_i} is not a power of two in "
                                       f"{SIZES[0]}…{SIZES[-1]}",
                           hint="tiling and mipmaps assume power-of-two; pick one of those")
    cols = [str(c) for c in (palette or []) if str(c).strip()]
    if not cols:
        raise TextureError("no-palette", "no palette given: a texture with no agreed colours is a "
                                         "placeholder with extra steps",
                           hint="pass the art bible's palette, or `gamebuilder art --set palette=…`")
    if len(cols) > 8:
        raise TextureError("bad-palette", f"{len(cols)} colours is a mood board, not a palette",
                           hint="3–8: dominant, mid, accent (+ the value ramp)")
    rgbs = [hex_rgb(c) for c in cols]
    rec = KINDS[kind]
    n = size_i

    # One field drives everything, so albedo, relief and roughness agree about where the wear is.
    heights = [_field(kind, (i + 0.5) / n, (j + 0.5) / n, int(seed))
               for j in range(n) for i in range(n)]

    base: list[tuple[float, float, float]] = []
    orm: list[tuple[float, float, float]] = []
    r_min, r_max = 2.0, -1.0
    rough_base = rec["rough"] if roughness is None else float(roughness)
    metal = rec["metal"] if metallic is None else float(metallic)
    grime = float(rec["grime"])
    contrast = float(rec["contrast"])
    ramp = sorted(rgbs, key=lambda c: 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2])
    dark, light = ramp[0], ramp[-1]
    accents = [c for c in rgbs if c not in (dark, light)] or [light]
    for idx, h in enumerate(heights):
        t = max(0.0, min(1.0, 0.5 + (h - 0.5) * (1.0 + contrast)))
        col = mix(dark, light, t)
        if accents:
            a = accents[int(h * 0.999 * len(accents) * 4) % len(accents)]
            wear = max(0.0, (h - 0.62)) * 2.6            # wear exposes the accent on the highs
            if wear > 0.0:
                col = mix(col, a, min(1.0, wear))
        col = mix(col, dark, grime * (1.0 - h) * 0.45)   # grime settles in the lows
        base.append(col)
        r = max(0.0, min(1.0, rough_base + (h - 0.5) * float(rec["rough_var"]) * 2.0))
        m = max(0.0, min(1.0, metal * (1.0 - 0.25 * (1.0 - h))))
        ao = max(0.0, min(1.0, 0.35 + 0.65 * h))
        orm.append((ao, r, m))                            # glTF packs occlusion/roughness/metallic
        r_min, r_max = min(r_min, r), max(r_max, r)

    # Tangent-space normals from the height field by central differences.
    strength = float(rec["normal"])
    normal: list[tuple[float, float, float]] = []
    n_min, n_max = 2.0, -1.0
    for j in range(n):
        jm = (j - 1) % n                                  # modulo, not clamp: tileable
        jp = (j + 1) % n
        for i in range(n):
            im = (i - 1) % n
            ip = (i + 1) % n
            dhx = (heights[j * n + ip] - heights[j * n + im]) * strength
            dhy = (heights[jp * n + i] - heights[jm * n + i]) * strength
            nx, ny, nz = -dhx, -dhy, 1.0
            ln = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
            px, py = (nx / ln) * 0.5 + 0.5, (ny / ln) * 0.5 + 0.5
            pz = (nz / ln) * 0.5 + 0.5
            normal.append((px, py, pz))
            n_min, n_max = min(n_min, px, py), max(n_max, px, py)

    if r_max - r_min < 0.02:
        raise TextureError("flat-roughness",
                           f"roughness varies only {r_min:.3f}–{r_max:.3f}: that is a factor, not a "
                           "texture",
                           hint="raise rough_var for the kind, or do not ship a map at all")
    if n_max - n_min < 0.02:
        raise TextureError("flat-normal", "the height field produced a flat normal map",
                           hint="check the kind's normal strength; a flat normal map is noise nobody "
                                "can see")

    out = Path(out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    srgb = [_to_srgb(c) for c in base]                   # albedo is authored for display
    files = {
        "basecolor": str(write_png_rgb(out / f"{name}_basecolor.png", n, srgb)),
        "normal": str(write_png_rgb(out / f"{name}_normal.png", n, normal)),
        "orm": str(write_png_rgb(out / f"{name}_orm.png", n, orm)),
    }
    mean = (sum(c[0] for c in base) / len(base), sum(c[1] for c in base) / len(base),
            sum(c[2] for c in base) / len(base))
    ts = TextureSet(name=name, kind=kind, size=n, seed=int(seed), palette=cols, files=files,
                    rough_range=(r_min, r_max), normal_range=(n_min, n_max),
                    mean_rgb=rgb_hex(mean))
    (out / f"{name}.texture.json").write_text(json.dumps(ts.as_dict(), indent=2, sort_keys=True),
                                              encoding="utf-8")
    return ts


def _to_srgb(c: tuple[float, float, float]) -> tuple[float, float, float]:
    def enc(v: float) -> float:
        v = max(0.0, min(1.0, v))
        return v * 12.92 if v <= 0.0031308 else 1.055 * (v ** (1.0 / 2.4)) - 0.055
    return (enc(c[0]), enc(c[1]), enc(c[2]))


def maps_for(name: str, out_dir: str | Path, kind: str = "metal", size: int = 512,
             palette: list[str] | None = None, seed: int = 1337, metallic: float | None = None,
             roughness: float | None = None) -> dict[str, Any]:
    """The lane the Blender tool calls: maps on disk + the provenance record to log with them."""
    ts = generate_set(out_dir, name=name, kind=kind, size=size, palette=palette, seed=seed,
                      metallic=metallic, roughness=roughness)
    return {"name": ts.name, "kind": ts.kind, "size": ts.size, "seed": ts.seed,
            "files": dict(ts.files), "sidecar": str(Path(ts.files["basecolor"]).parent /
                                                    f"{ts.name}.texture.json"),
            "roughness_range": [round(ts.rough_range[0], 3), round(ts.rough_range[1], 3)],
            "normal_range": [round(ts.normal_range[0], 3), round(ts.normal_range[1], 3)],
            "mean_basecolor": ts.mean_rgb}
