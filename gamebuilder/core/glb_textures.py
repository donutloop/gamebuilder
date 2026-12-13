"""Bind synthesised PBR maps into a glTF-Binary (.glb) file — stdlib only.

Why this module exists
----------------------
The asset lane used to bind albedo/normal/ORM maps through a bpy node graph inside
`blender -b -P generate_mesh.py`. The engine behind that lane is now **sculta**
(wrong-nebula/sculta, binary `forma`), whose pipe language materials are *factors
only* — `mat(name, color=…, metallic=…, roughness=…)` has no image-binding op.
But `core/assets.py` counts a material as textured-PBR only when the file's **own**
material block carries `baseColorTexture`/`metallicRoughnessTexture` (plus a normal
map); factors are a greybox with a file size attached. So the maps have to reach the
GLB some other way, and the honest way is the one any exporter would have written:
edit the GLB's JSON chunk and append the PNG bytes to its BIN chunk.

The glTF 2.0 binary container is deliberately simple — a 12-byte header, a JSON
chunk and a BIN chunk — so this is ~150 lines of stdlib, with no decoder and no
dependency. Images are copied, never re-encoded (the same rule sculta's own
round-trip follows: "Images are copied, never decoded or resized").

Colour spaces are *baked into the slot*, which is the whole point of the format:
`baseColorTexture` is sRGB by spec, and `metallicRoughnessTexture`/`normalTexture`/
`occlusionTexture` are linear data by spec. The Blender lane had to tag each image
Non-Color by hand and *report* the space it applied, because a normal map left in
sRGB is a lighting bug the material block never mentions; here the slot says it,
and `inject_maps` reports what landed where so the provenance row can say the same.

The ORM packing matches glTF's convention exactly (R=occlusion, G=roughness,
B=metallic — see `core/textures.py`), so one PNG serves both the
`metallicRoughnessTexture` and the `occlusionTexture` slots.
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

GLB_MAGIC = b"glTF"
_CHUNK_JSON = 0x4E4F534A
_CHUNK_BIN = 0x004E4942
_MIME_PNG = "image/png"
#: glTF 2.0 places these two *inside* the material's pbrMetallicRoughness block;
#: normalTexture and occlusionTexture are material members. core/assets.py reads
#: each from where the spec says it lives.
_PBR_SLOTS = frozenset({"baseColorTexture", "metallicRoughnessTexture"})
# glTF sampler defaults that make a *tileable* map actually tile (the value-noise
# lattice in core/textures.py wraps at its period; a CLAMP sampler would show the seam).
_SAMPLER = {"magFilter": 9729, "minFilter": 9987, "wrapS": 10497, "wrapT": 10497}


class GlbTextureError(Exception):
    """A GLB that cannot carry the maps asked of it — named, never guessed at."""

    def __init__(self, kind: str, message: str, hint: str = ""):
        super().__init__(message)
        self.kind = kind
        self.hint = hint


@dataclass
class InjectReport:
    """What landed, what was skipped, and why — the same honesty rule as every
    other lane: an excerpt of a failure is a failure, and absence is said."""

    injected: list[str] = field(default_factory=list)   # map kinds that reached the file
    skipped: list[str] = field(default_factory=list)    # "kind: reason"
    materials: int = 0
    uv: bool = False
    bytes_added: int = 0
    colorspaces: dict[str, str] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if not self.injected:
            return "no maps injected (" + "; ".join(self.skipped or self.problems or ["nothing asked"]) + ")"
        spaces = ", ".join(f"{k}={v}" for k, v in sorted(self.colorspaces.items()))
        return (f"injected {', '.join(self.injected)} into {self.materials} material(s) "
                f"(+{self.bytes_added // 1024} KiB; {spaces})")


def _read_glb(path: Path) -> tuple[dict[str, Any], bytearray, int]:
    """(json doc, BIN chunk bytes, BIN chunk offset). Refuses anything that is not a GLB."""
    blob = path.read_bytes()
    if len(blob) < 20 or blob[:4] != GLB_MAGIC:
        raise GlbTextureError("not-glb", f"{path.name} is not a glTF-Binary file (no 'glTF' magic)",
                              hint="the injector edits the GLB container; export .glb first")
    version, length = struct.unpack_from("<II", blob, 4)
    if version != 2:
        raise GlbTextureError("bad-version", f"{path.name} is glTF {version}, expected 2")
    if length > len(blob):
        raise GlbTextureError("torn", f"{path.name} header claims {length} bytes, file holds {len(blob)}")
    off = 12
    doc: dict[str, Any] | None = None
    bin_bytes = bytearray()
    while off + 8 <= len(blob):
        clen, ctype = struct.unpack_from("<II", blob, off)
        body = blob[off + 8: off + 8 + clen]
        if len(body) != clen:
            raise GlbTextureError("torn", f"{path.name}: chunk at {off} is truncated")
        if ctype == _CHUNK_JSON:
            try:
                doc = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise GlbTextureError("bad-json", f"{path.name}: JSON chunk does not parse: {exc}")
        elif ctype == _CHUNK_BIN:
            bin_bytes = bytearray(body)
        off += 8 + clen + ((4 - clen % 4) % 4)
    if doc is None:
        raise GlbTextureError("no-json", f"{path.name} holds no JSON chunk")
    return doc, bin_bytes


def _write_glb(path: Path, doc: dict[str, Any], bin_bytes: bytes) -> None:
    payload = json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    payload += b" " * ((4 - len(payload) % 4) % 4)          # JSON chunk pads with spaces
    bin_pad = b"\x00" * ((4 - len(bin_bytes) % 4) % 4)      # BIN chunk pads with zeros
    bin_bytes = bytes(bin_bytes) + bin_pad
    chunks = struct.pack("<II", len(payload), _CHUNK_JSON) + payload
    if bin_bytes:
        chunks += struct.pack("<II", len(bin_bytes), _CHUNK_BIN) + bin_bytes
    total = 12 + len(chunks)
    path.write_bytes(struct.pack("<4sII", GLB_MAGIC, 2, total) + chunks)


def _prims_without_uv(doc: dict[str, Any]) -> list[str]:
    out = []
    for mi, mesh in enumerate(doc.get("meshes") or []):
        for pi, prim in enumerate(mesh.get("primitives") or []):
            if "TEXCOORD_0" not in (prim.get("attributes") or {}):
                out.append(f"meshes[{mi}].primitives[{pi}] ({mesh.get('name') or '?'})")
    return out


def inject_maps(path: Path, *, basecolor: str | Path | None = None,
                orm: str | Path | None = None, normal: str | Path | None = None) -> InjectReport:
    """Append the given PNG maps to `path`'s GLB and wire them into every material.

    Slots (glTF 2.0, `core/assets.py` reads exactly these — and the spec says *where* each
    lives, so the injector places them there and not merely "on the material"):
      basecolor → `pbrMetallicRoughness.baseColorTexture`            (sRGB by spec)
      orm       → `pbrMetallicRoughness.metallicRoughnessTexture` +
                  `occlusionTexture`   (linear data; R=occlusion, G=roughness,
                  B=metallic — the packing core/textures.py writes)
      normal    → `normalTexture`               (linear data)

    Refuses — with a named reason, never a silent skip — when the file is not a GLB,
    when a map is missing/empty/not a PNG, or when a primitive has no `TEXCOORD_0`:
    a texture on geometry with no UVs samples one texel and looks like flat colour
    with a file size attached, which is the broken mesh this lane exists to refuse.
    """
    rep = InjectReport()
    path = Path(path)
    if not path.is_file():
        raise GlbTextureError("not-found", f"no such GLB: {path}", hint="export the mesh first")
    wanted: list[tuple[str, Path, list[str]]] = []
    for kind, src, slots in (("basecolor", basecolor, ["baseColorTexture"]),
                             ("orm", orm, ["metallicRoughnessTexture", "occlusionTexture"]),
                             ("normal", normal, ["normalTexture"])):
        if not src:
            continue
        p = Path(src)
        if not p.is_file() or p.stat().st_size == 0:
            rep.problems.append(f"{kind}: {p} is missing or empty")
            continue
        head = p.read_bytes()[:8]
        if head[:8] != b"\x89PNG\r\n\x1a\n":
            rep.problems.append(f"{kind}: {p.name} is not a PNG (magic bytes checked, not the name)")
            continue
        wanted.append((kind, p, slots))
    if not wanted:
        rep.problems.append("no usable maps were given")
        return rep

    doc, bin_bytes = _read_glb(path)
    no_uv = _prims_without_uv(doc)
    if no_uv:
        raise GlbTextureError(
            "no-uv", f"{path.name}: {len(no_uv)} primitive(s) have no TEXCOORD_0 "
                     f"({'; '.join(no_uv[:3])})",
            hint="a texture on geometry with no UVs samples one texel; generate the mesh "
                 "with unwrap() (the sculta lane adds `| unwrap()` whenever textured=true)")
    rep.uv = True

    buffers = doc.setdefault("buffers", [])
    if not buffers:
        buffers.append({"byteLength": 0})
    images = doc.setdefault("images", [])
    samplers = doc.setdefault("samplers", [])
    textures = doc.setdefault("textures", [])
    sampler_idx = len(samplers)
    samplers.append(dict(_SAMPLER))

    bin_len = len(bin_bytes)
    for kind, p, _slots in wanted:
        data = p.read_bytes()
        pad = b"\x00" * ((4 - bin_len % 4) % 4)
        bin_bytes += pad + data
        view = {"buffer": 0, "byteOffset": bin_len + len(pad), "byteLength": len(data)}
        bin_len += len(pad) + len(data)
        images.append({"bufferView": _append_view(doc, view), "mimeType": _MIME_PNG})
        textures.append({"sampler": sampler_idx, "source": len(images) - 1})
        rep.injected.append(kind)
        rep.bytes_added += len(data) + len(pad)

    if buffers:
        buffers[0]["byteLength"] = max(int(buffers[0].get("byteLength") or 0), bin_len)
    mats = doc.get("materials") or []
    if not mats:
        # A GLB with no materials at all: add one per mesh primitive so the maps have a home.
        for mesh in doc.get("meshes") or []:
            for _prim in mesh.get("primitives") or []:
                mats.append({"name": mesh.get("name") or "material",
                             "pbrMetallicRoughness": {"baseColorFactor": [0.8, 0.8, 0.8, 1.0],
                                                      "metallicFactor": 1.0,
                                                      "roughnessFactor": 1.0}})
        doc["materials"] = mats
    tex_of = {kind: len(textures) - len(wanted) + i for i, (kind, _p, _s) in enumerate(wanted)}
    for m in mats:
        rep.materials += 1
        pbr = m.setdefault("pbrMetallicRoughness", {})
        for kind, _p, slots in wanted:
            idx = tex_of[kind]
            for slot in slots:
                # glTF 2.0 puts the two PBR textures *inside* pbrMetallicRoughness;
                # normalTexture/occlusionTexture are material members. The audit reads
                # each from where the spec says it lives, so a top-level baseColorTexture
                # would be invisible to it — a textured material counting as placeholder.
                holder = pbr if slot in _PBR_SLOTS else m
                if slot in holder:
                    rep.skipped.append(f"{kind}: {slot} already set — left alone")
                    continue
                entry: dict[str, Any] = {"index": idx, "texCoord": 0}
                if slot == "normalTexture":
                    entry["scale"] = 1.0
                holder[slot] = entry
            if kind == "basecolor" and "baseColorTexture" in m:
                pbr.pop("baseColorFactor", None)      # the texture *is* the base colour now
            if kind == "orm" and "metallicRoughnessTexture" in m:
                # glTF multiplies factors by the texture; with a packed ORM the factors
                # must be 1.0 or the maps come back dark.
                pbr["metallicFactor"] = 1.0
                pbr["roughnessFactor"] = 1.0
    rep.colorspaces = {"basecolor": "sRGB", "orm": "linear-data", "normal": "linear-data"}
    _write_glb(path, doc, bytes(bin_bytes))
    return rep


def _append_view(doc: dict[str, Any], view: dict[str, Any]) -> int:
    views = doc.setdefault("bufferViews", [])
    views.append(view)
    return len(views) - 1
