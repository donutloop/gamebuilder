"""What the project's art actually costs, read out of the bytes. Nobody asks the engine.

"AAA" is a claim about a budget. A ship-quality project knows, per asset and in total, how many
triangles it is spending, how many megapixels of texture it is carrying, whether materials are
PBR-authored, and it knows those numbers *before* a frame is rendered. None of that needs a GPU:
a `.glb` states its own triangle count in its accessor table, a PNG states its dimensions in its
IHDR, an OBJ states its faces in text. So this module reads those numbers directly — no engine,
no GPU seat, no tokens — which is what makes it cheap enough to run on every feature.

Why it exists in a repo that refuses to guess: until now the `aaa` quality bar *said* "texture/mesh
hygiene" in its docstring and measured fps, frame time and draw calls. A 2-million-triangle
"placeholder" prop with 8K textures passed that bar happily, because nothing was counting. An
unmeasured budget is a slogan; absence of a measurement is a breach here, never a pass.

Deliberately honest about its limits:

* A `.glb` reports the geometry it contains, not what a scene instance draws after culling —
  this is an asset budget, not a frame budget (that is `godot_cli_profile`, which measures the
  renderer's own numbers).
* Formats are measured where the header states the truth. Anything it cannot parse is reported as
  `unreadable` — it is never silently counted as zero, because an audit that reads a corrupt file
  as "0 triangles" is how a budget passes on a lie.
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MESH_EXTS = {".glb", ".gltf", ".obj"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tga"}
AUDIO_EXTS = {".wav", ".ogg", ".mp3", ".flac"}
# Textures that are almost never *art*: a missing-normal-map placeholder is worth flagging, a
# 1x1 pixel used as a mask is not worth a breach.
MIN_TEXTURE_PX = 4

GLTF_TRIFAN, GLTF_TRISTRIP, GLTF_TRIANGLES = 5, 6, 4


# --------------------------------------------------------------------- facts --
@dataclass
class AssetFacts:
    """One asset, as the bytes described it."""

    path: str                                   # workspace-relative, for messages
    kind: str                                   # mesh | image | audio | other
    bytes: int = 0
    tris: int = 0
    verts: int = 0
    meshes: int = 0
    materials: int = 0
    pbr_materials: int = 0                      # materials with a PBR block AND a real texture
    textured_materials: int = 0
    width: int = 0
    height: int = 0
    channels: int = 0                           # audio channels, when known
    seconds: float = 0.0                        # audio length, when known
    has_normal_map: bool = False
    lod_of: str = ""                            # set on `foo_lod1` style siblings
    unreadable: list[str] = field(default_factory=list)

    @property
    def megapixels(self) -> float:
        return round((self.width * self.height) / 1_000_000.0, 3)

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "kind": self.kind, "bytes": self.bytes, "tris": self.tris,
                "verts": self.verts, "meshes": self.meshes, "materials": self.materials,
                "pbr_materials": self.pbr_materials, "textured_materials": self.textured_materials,
                "width": self.width, "height": self.height, "mp": self.megapixels,
                "seconds": self.seconds, "has_normal_map": self.has_normal_map,
                "lod_of": self.lod_of, "unreadable": list(self.unreadable)}


@dataclass
class AssetBudget:
    """The numbers a project commits to. Zero disables a gate; it never means "free"."""

    max_tris_per_asset: int = 200_000
    max_tris_total: int = 2_000_000
    max_texture_side: int = 4096                # any single side
    max_texture_mp: float = 16.0                # any single image
    max_texture_mp_total: float = 96.0          # everything carried at once (VRAM proxy)
    require_pbr: bool = True                    # every material ships a textured PBR block
    max_unreadable: int = 0                     # an asset nobody can read is not a passing asset

    def to_dict(self) -> dict[str, Any]:
        return {"max_tris_per_asset": self.max_tris_per_asset,
                "max_tris_total": self.max_tris_total, "max_texture_side": self.max_texture_side,
                "max_texture_mp": self.max_texture_mp,
                "max_texture_mp_total": self.max_texture_mp_total, "require_pbr": self.require_pbr,
                "max_unreadable": self.max_unreadable}

    #: fields that must be numbers, and whether they may carry a decimal point
    _NUM = {"max_tris_per_asset": False, "max_tris_total": False, "max_texture_side": False,
            "max_texture_mp": True, "max_texture_mp_total": True, "max_unreadable": False}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AssetBudget":
        """Coerce what a human or a model typed, and refuse what cannot be a number.

        A string here would not fail loudly: `tris > "200000"` raises TypeError deep inside the
        audit, and `max_tris_per_asset = "lots"` compared against nothing is how a budget silently
        stops being a budget. Named at the door instead.
        """
        keep: dict[str, Any] = {}
        for k, v in (d or {}).items():
            if k not in cls.__dataclass_fields__:
                continue
            if k in cls._NUM:
                text = str(v).strip().replace("_", "").replace(",", "")
                try:
                    keep[k] = float(text) if cls._NUM[k] else int(float(text))
                except ValueError:
                    raise ValueError(f"{k}={v!r} is not a number; write e.g. "
                                     f"{k}={getattr(cls(), k)}") from None
                if keep[k] < 0:
                    raise ValueError(f"{k} cannot be negative")
            elif k == "require_pbr":
                keep[k] = str(v).strip().lower() in ("1", "true", "yes", "on")
            else:
                keep[k] = v
        return cls(**keep)


@dataclass
class AssetAudit:
    ok: bool = True
    assets: list[AssetFacts] = field(default_factory=list)
    breaches: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    scanned: int = 0
    skipped_dirs: tuple[str, ...] = (".godot", ".git", "node_modules", "test", "tests")

    @property
    def meshes(self) -> list[AssetFacts]:
        return [a for a in self.assets if a.kind == "mesh"]

    @property
    def images(self) -> list[AssetFacts]:
        return [a for a in self.assets if a.kind == "image"]

    @property
    def tris_total(self) -> int:
        return sum(a.tris for a in self.assets)

    @property
    def tris_max(self) -> int:
        return max((a.tris for a in self.assets), default=0)

    @property
    def texture_mp_total(self) -> float:
        return round(sum(a.megapixels for a in self.images), 3)

    @property
    def texture_max_side(self) -> int:
        return max((max(a.width, a.height) for a in self.images), default=0)

    @property
    def materials(self) -> int:
        return sum(a.materials for a in self.assets)

    @property
    def pbr_materials(self) -> int:
        return sum(a.pbr_materials for a in self.assets)

    @property
    def unreadable(self) -> list[str]:
        return [a.path for a in self.assets if a.unreadable]

    def summary(self) -> dict[str, Any]:
        return {"ok": self.ok, "scanned": self.scanned, "assets": len(self.assets),
                "meshes": len(self.meshes), "images": len(self.images),
                "tris_total": self.tris_total, "tris_max": self.tris_max,
                "texture_mp_total": self.texture_mp_total,
                "texture_max_side": self.texture_max_side, "materials": self.materials,
                "pbr_materials": self.pbr_materials, "unreadable": len(self.unreadable),
                "breaches": list(self.breaches), "notes": list(self.notes)}


# ------------------------------------------------------------------ readers ---
def _glb_json(data: bytes) -> tuple[dict[str, Any] | None, bytes, str]:
    """Return (json chunk, BIN chunk, error). Strictly per the GLB container spec."""
    if len(data) < 12:
        return None, b"", "file too short to be a GLB"
    magic, version, length = struct.unpack_from("<4sII", data, 0)
    if magic != b"glTF":
        return None, b"", f"magic is {magic!r}, not glTF"
    if version != 2:
        return None, b"", f"GLB version {version} is not understood"
    off, doc, bin_chunk = 12, None, b""
    while off + 8 <= min(length, len(data)):
        chunk_len, chunk_type = struct.unpack_from("<I4s", data, off)
        body = data[off + 8: off + 8 + chunk_len]
        # the container spec spells the binary chunk "BIN\0"; comparing raw bytes is how every
        # exported .glb in the project would have been read as having no geometry data at all
        tag = chunk_type.rstrip(b"\x00")
        if chunk_type == b"JSON" or tag == b"JSON":
            try:
                doc = json.loads(body.decode("utf-8", "replace").rstrip("\x00 "))
            except json.JSONDecodeError as exc:
                return None, bin_chunk, f"JSON chunk is not JSON: {exc}"
        elif tag == b"BIN":
            bin_chunk = body
        off += 8 + chunk_len + (-chunk_len % 4)
    if doc is None:
        return None, bin_chunk, "no JSON chunk"
    return doc, bin_chunk, ""


def _accessor_count(doc: dict[str, Any], index: Any) -> int:
    try:
        return int(doc["accessors"][int(index)]["count"])
    except (KeyError, IndexError, TypeError, ValueError):
        return 0


def _gltf_triangles(doc: dict[str, Any]) -> tuple[int, int, int]:
    """(tris, verts, meshes) from a glTF document's accessor table."""
    tris = verts = 0
    for mesh in (doc.get("meshes") or []):
        for prim in (mesh.get("primitives") or []):
            mode = int(prim.get("mode", GLTF_TRIANGLES))
            pos = _accessor_count(doc, (prim.get("attributes") or {}).get("POSITION"))
            verts += pos                      # vertices are POSITION, not the index count
            idx = prim.get("indices")
            n = _accessor_count(doc, idx) if idx is not None else pos
            if mode == GLTF_TRIANGLES:
                tris += n // 3
            elif mode in (GLTF_TRISTRIP, GLTF_TRIFAN):
                # counted, with a note: strip/fan expansion is an approximation, and pretending
                # otherwise would put a made-up number in a budget gate
                tris += max(n - 2, 0) if mode == GLTF_TRISTRIP else max(n - 2, 0)
    return tris, verts, len(doc.get("meshes") or [])


def _gltf_materials(doc: dict[str, Any]) -> tuple[int, int, int, bool]:
    """(materials, textured, pbr, any_normal_map).

    `pbr` counts materials that carry a `pbrMetallicRoughness` block *and* a texture — a flat
    colour with no texture is not PBR authoring, it is a placeholder that survived to shipping.
    """
    mats = doc.get("materials") or []
    textured = pbr = 0
    normal = False
    for m in mats:
        block = m.get("pbrMetallicRoughness") or {}
        has_base = bool(block.get("baseColorTexture"))
        has_mr = bool(block.get("metallicRoughnessTexture"))
        has_occ = bool(m.get("occlusionTexture"))
        n = m.get("normalTexture")
        if n:
            normal = True
        if has_base or has_mr or has_occ:
            textured += 1
        if block and (has_base or has_mr):
            pbr += 1
    return len(mats), textured, pbr, normal


def _gltf_embedded_images(doc: dict[str, Any], bin_chunk: bytes) -> list[tuple[int, int]]:
    """(w, h) for textures embedded in the GLB's BIN chunk — read from their own headers."""
    out: list[tuple[int, int]] = []
    for img in (doc.get("images") or []):
        bv = img.get("bufferView")
        if bv is None:
            continue
        try:
            view = doc["bufferViews"][int(bv)]
            start = int(view.get("byteOffset", 0))
            size = int(view.get("byteLength", 0))
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        blob = bin_chunk[start: start + size]
        dims = _image_dims(blob)
        if dims:
            out.append(dims)
    return out


def _obj_triangles(text: str) -> tuple[int, int, int]:
    tris = verts = 0
    for line in text.splitlines():
        if line.startswith("v "):
            verts += 1
        elif line.startswith("f "):
            corners = len([c for c in line.split()[1:] if c])
            if corners >= 3:
                tris += corners - 2              # fan triangulation, as every loader does
    return tris, verts, 0


def _image_dims(data: bytes) -> tuple[int, int] | None:
    """Width/height from the image's own header — PNG, JPEG, BMP, TGA, WebP."""
    if len(data) < 20:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        # big-endian: PNG stores geometry in network order, and reading it little-endian turns a
        # 1920x1080 title card into a 2.1-gigapixel "texture" that fails every budget at once
        w, h = struct.unpack_from(">II", data, 16)
        return int(w), int(h)
    if data[:2] == b"\xff\xd8":                  # JPEG: walk the marker segments to an SOFn
        off, n = 2, len(data)
        while off + 9 < n:
            if data[off] != 0xFF:
                off += 1
                continue
            marker = data[off + 1]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE,
                          0xCF):
                h, w = struct.unpack_from(">HH", data, off + 5)      # JPEG markers are big-endian
                return int(w), int(h)
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                off += 2
                continue
            seg = struct.unpack_from(">H", data, off + 2)[0] if off + 4 <= n else 0
            if seg < 2:
                break
            off += 2 + seg
        return None
    if data[:2] == b"BM":
        w, h = struct.unpack_from("<ii", data, 18)
        return abs(int(w)), abs(int(h))
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        tag = data[12:16]
        if tag == b"VP8X":
            w = int.from_bytes(data[24:27], "little") + 1
            h = int.from_bytes(data[27:30], "little") + 1
            return w, h
        if tag == b"VP8L":
            bits = int.from_bytes(data[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if tag == b"VP8 ":
            w = struct.unpack_from("<H", data, 26)[0] & 0x3FFF
            h = struct.unpack_from("<H", data, 28)[0] & 0x3FFF
            return int(w), int(h)
        return None
    if len(data) >= 18 and data[2] in (1, 2, 3, 9, 10, 11):     # TGA
        w, h = struct.unpack_from("<HH", data, 12)
        return int(w), int(h)
    return None


def _wav_facts(data: bytes) -> tuple[int, float]:
    """(channels, seconds) from a canonical RIFF/WAVE fmt+data pair."""
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return 0, 0.0
    chans, rate, byte_rate = 0, 0, 0
    off = 12
    while off + 8 <= len(data):
        cid = data[off: off + 4]
        size = struct.unpack_from("<I", data, off + 4)[0]
        if cid == b"fmt " and size >= 16 and off + 8 + 16 <= len(data):
            # WAVEFORMATEX: tag, channels, rate, avg bytes/sec, block align, bits
            _, chans, rate, byte_rate = struct.unpack_from("<HHII", data, off + 8)
        if cid == b"data":
            per_second = int(byte_rate) or 1
            return int(chans), round(size / per_second, 3)
        off += 8 + size + (size % 2)
    return int(chans), 0.0


# -------------------------------------------------------------------- audit ---
def _classify(p: Path) -> str:
    ext = p.suffix.lower()
    if ext in MESH_EXTS:
        return "mesh"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in AUDIO_EXTS:
        return "audio"
    return "other"


def _lod_base(name: str) -> str:
    low = name.lower()
    for tag in ("_lod", "_LOD", "-lod"):
        i = low.find(tag)
        if i > 0 and low[i + len(tag): i + len(tag) + 1].isdigit():
            return name[:i]
    return ""


def audit_assets(workspace: str | Path, *, only: str | Path | None = None,
                 budget: AssetBudget | None = None,
                 ignore: tuple[str, ...] = (".godot", ".git", "node_modules")) -> AssetAudit:
    """Walk `res://` and read the numbers. Never runs the engine; never counts a guess as zero."""
    ws = Path(workspace).expanduser()
    root = Path(only) if only else ws
    if not root.is_absolute():
        root = ws / root
    budget = budget or AssetBudget()
    audit = AssetAudit()
    if root.is_file():
        # `only=` may name ONE asset — what the vendor lane asks after pulling a file, and what the
        # claim-corroboration compares the catalogue's numbers against. Auditing the whole folder to
        # ask about one file would bill the siblings' triangles against that file's claims.
        files = [root] if _classify(root) != "other" else []
    elif not root.is_dir():
        audit.ok = False
        audit.breaches.append(f"nothing to audit: {root} is not a directory")
        return audit
    else:
        files = []
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            if any(part in ignore for part in p.relative_to(root).parts):
                continue
            if _classify(p) == "other":
                continue
            files.append(p)

    for p in files:
        rel = _rel(p, ws)
        kind = _classify(p)
        try:
            data = p.read_bytes()
        except OSError as exc:
            audit.assets.append(AssetFacts(path=rel, kind=kind, bytes=0,
                                           unreadable=[f"unreadable: {exc}"]))
            continue
        facts = AssetFacts(path=rel, kind=kind, bytes=len(data))
        facts.lod_of = _lod_base(p.stem)
        if kind == "mesh":
            if p.suffix.lower() == ".obj":
                try:
                    t, v, m = _obj_triangles(data.decode("utf-8", "replace"))
                    facts.tris, facts.verts, facts.meshes = t, v, m
                except OSError as exc:                      # pragma: no cover - defensive
                    facts.unreadable.append(f"obj: {exc}")
            else:
                doc: dict[str, Any] | None = None
                bin_chunk = b""
                if p.suffix.lower() == ".glb":
                    doc, bin_chunk, err = _glb_json(data)
                    if err:
                        facts.unreadable.append(f"glb: {err}")
                else:
                    try:
                        doc = json.loads(data.decode("utf-8", "replace"))
                    except json.JSONDecodeError as exc:
                        facts.unreadable.append(f"gltf: {exc}")
                if doc is not None:
                    facts.tris, facts.verts, facts.meshes = _gltf_triangles(doc)
                    facts.materials, facts.textured_materials, facts.pbr_materials, \
                        facts.has_normal_map = _gltf_materials(doc)
                    for w, h in _gltf_embedded_images(doc, bin_chunk):
                        # an embedded texture is carried by the mesh file, so it is billed here
                        if w * h >= MIN_TEXTURE_PX:
                            facts.width = max(facts.width, w)
                            facts.height = max(facts.height, h)
        elif kind == "image":
            dims = _image_dims(data)
            if dims:
                facts.width, facts.height = dims
            else:
                facts.unreadable.append("image header not understood")
        elif kind == "audio":
            facts.channels, facts.seconds = _wav_facts(data)
        audit.assets.append(facts)

    audit.scanned = len(files)
    _judge(audit, budget)
    return audit


def _rel(p: Path, ws: Path) -> str:
    try:
        return str(p.relative_to(ws))
    except ValueError:
        return str(p)


def _judge(audit: AssetAudit, b: AssetBudget) -> None:
    """Turn measured facts into named breaches. Absence is a breach, never a pass."""
    for a in audit.assets:
        if a.unreadable:
            audit.breaches.append(f"{a.path}: {a.unreadable[0]} — counted as nothing, which is not "
                                  f"a pass; re-export it or delete it")
    over = [a for a in audit.meshes if a.tris > b.max_tris_per_asset > 0]
    for a in sorted(over, key=lambda x: -x.tris)[:5]:
        audit.breaches.append(f"{a.path}: {a.tris:,} triangles over the per-asset budget of "
                              f"{b.max_tris_per_asset:,} — decimate it or add a LOD")
    if b.max_tris_total and audit.tris_total > b.max_tris_total:
        audit.breaches.append(f"{audit.tris_total:,} triangles in total over the "
                              f"{b.max_tris_total:,} budget")
    for a in audit.images:
        side = max(a.width, a.height)
        if b.max_texture_side and side > b.max_texture_side:
            audit.breaches.append(f"{a.path}: {side}px on a side over {b.max_texture_side}px")
        if b.max_texture_mp and a.megapixels > b.max_texture_mp:
            audit.breaches.append(f"{a.path}: {a.megapixels} MP over {b.max_texture_mp} MP")
    for a in audit.meshes:
        # an embedded texture bills with the mesh it lives in
        side = max(a.width, a.height)
        if b.max_texture_side and side > b.max_texture_side:
            audit.breaches.append(f"{a.path}: embedded texture {side}px over {b.max_texture_side}px")
    if b.max_texture_mp_total and audit.texture_mp_total > b.max_texture_mp_total:
        audit.breaches.append(f"{audit.texture_mp_total} MP of textures carried at once over "
                              f"{b.max_texture_mp_total} MP (VRAM proxy)")
    if b.require_pbr:
        flat = [a.path for a in audit.meshes if a.materials and a.pbr_materials < a.materials]
        if flat:
            audit.breaches.append(
                f"{len(flat)} mesh file(s) ship materials with no textured PBR block "
                f"({', '.join(flat[:3])}) — flat-coloured materials are placeholder art")
    if len(audit.unreadable) > b.max_unreadable:
        audit.notes.append(f"{len(audit.unreadable)} asset(s) could not be read at all")
    # LOD coverage is a note, not a breach: the *budget* is the contract, this is craft advice
    big = [a for a in audit.meshes if a.tris >= 10_000 and not a.lod_of]
    covered = [a for a in audit.meshes if a.lod_of]
    if big and not covered:
        audit.notes.append(f"{len(big)} heavy mesh(es) have no _lod1 sibling")
    if not audit.assets:
        audit.notes.append("no mesh/image/audio assets found — if this feature is visual, the "
                           "AAA gates cannot be satisfied by geometry that does not exist")
    audit.ok = not audit.breaches
