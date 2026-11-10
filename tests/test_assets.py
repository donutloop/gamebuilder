"""The asset budget is measured from bytes, so the bytes have to be real.

Every expectation here is a number the *file itself* states — a GLB's accessor table, a PNG's IHDR,
a JPEG's SOF marker, an OBJ's face list, a WAV's fmt/data pair. Nothing here asserts what a parser
*ought* to do; it asserts what a shipped asset says about itself, because these are the numbers an
AAA budget gate refuses on. A parser that reads a corrupt `.glb` as "0 triangles" would happily
pass a 2M-tri prop through the bar, so the failure paths are asserted as loudly as the counts.
"""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.core.assets import (AssetBudget, _image_dims, _obj_triangles,
                                     _wav_facts, audit_assets)


def png_bytes(w: int, h: int) -> bytes:
    """A PNG whose IHDR is truthful; the rest is a valid-enough stub for a header read."""
    ihdr = struct.pack(">II", w, h) + bytes([8, 6, 0, 0, 0])
    return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr
            + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr)) + b"IEND" + struct.pack(">I", 0))


def jpeg_bytes(w: int, h: int) -> bytes:
    sof = b"\xff\xc0" + struct.pack(">H", 17) + b"\x08" + struct.pack(">HH", h, w) + b"\x03" \
        + b"\x01\x11\x00" * 3
    return b"\xff\xd8" + b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + bytes(9) + sof \
        + b"\xff\xd9"


def glb_bytes(*, index_count: int, position_count: int, materials: list[dict],
              embedded_png: bytes | None = None, meshes: int = 1) -> bytes:
    """A GLB that says exactly what we tell it to say, built to the container spec."""
    bin_blob = b""
    images = []
    doc: dict = {"accessors": [{"count": index_count, "type": "SCALAR", "componentType": 5123},
                               {"count": position_count, "type": "VEC3", "componentType": 5126}],
                 "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": 4}],
                 "buffers": [{"byteLength": max(len(bin_blob), 4)}],
                 "meshes": [{"primitives": [{"attributes": {"POSITION": 1}, "indices": 0,
                                             "material": 0 if materials else None,
                                             "mode": 4}]}] * meshes,
                 "materials": materials}
    if embedded_png:
        bin_blob = embedded_png
        pad = -len(bin_blob) % 4
        bin_blob += b"\x00" * pad
        doc["bufferViews"] = [{"buffer": 0, "byteOffset": 0, "byteLength": 4},
                              {"buffer": 0, "byteOffset": 0, "byteLength": len(embedded_png)}]
        doc["images"] = [{"bufferView": 1, "mimeType": "image/png"}]
        doc["buffers"] = [{"byteLength": len(bin_blob)}]
    json_chunk = json.dumps(doc).encode("utf-8")
    json_chunk += b" " * (-len(json_chunk) % 4)

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack("<I4s", len(body), tag) + body

    payload = chunk(b"JSON", json_chunk) + (chunk(b"BIN", bin_blob) if bin_blob else b"")
    return b"glTF" + struct.pack("<II", 2, 12 + len(payload)) + payload


PBR_MAT = {"name": "metal", "pbrMetallicRoughness":
           {"baseColorTexture": {"index": 0}, "metallicRoughnessTexture": {"index": 0}}}
FLAT_MAT = {"name": "grey", "pbrMetallicRoughness": {"baseColorFactor": [0.5, 0.5, 0.5, 1]}}


class MeshNumbersTests(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="gb-assets-"))

    def _write(self, rel: str, data: bytes) -> Path:
        p = self.ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def test_a_glb_is_billed_by_its_own_accessor_table(self):
        self._write("res/models/rock.glb",
                    glb_bytes(index_count=36, position_count=12, materials=[PBR_MAT]))
        audit = audit_assets(self.ws)
        rock = audit.meshes[0]
        self.assertEqual(rock.tris, 12, "36 indices are 12 triangles, whatever the loader feels")
        self.assertEqual(rock.verts, 12)
        self.assertEqual(rock.materials, 1)
        self.assertEqual(rock.pbr_materials, 1)
        self.assertTrue(rock.has_normal_map is False)
        self.assertEqual(audit.tris_total, 12)

    def test_a_texture_inside_the_glb_is_billed_with_the_mesh(self):
        self._write("res/models/rock.glb",
                    glb_bytes(index_count=3, position_count=3, materials=[PBR_MAT],
                              embedded_png=png_bytes(1024, 512)))
        rock = audit_assets(self.ws).meshes[0]
        self.assertEqual((rock.width, rock.height), (1024, 512),
                         "an embedded 1K texture that nobody counts is how VRAM budgets lie")

    def test_a_flat_material_is_placeholder_art_not_pbr(self):
        self._write("res/models/blob.glb", glb_bytes(index_count=3, position_count=3,
                                                    materials=[FLAT_MAT]))
        audit = audit_assets(self.ws)
        self.assertEqual(audit.meshes[0].pbr_materials, 0)
        self.assertTrue(any("no textured PBR block" in b for b in audit.breaches), audit.breaches)

    def test_a_corrupt_glb_is_counted_as_nothing_and_that_is_a_breach(self):
        """The specific lie to prevent: garbage parses as zero triangles, zero is under budget."""
        self._write("res/models/broken.glb", b"glTF" + struct.pack("<II", 2, 20) + b"\x00" * 12)
        audit = audit_assets(self.ws)
        self.assertFalse(audit.ok)
        self.assertTrue(any("broken.glb" in b and "counted as nothing" in b
                           for b in audit.breaches), audit.breaches)

    def test_a_non_glb_dressed_as_one_is_refused_not_guessed(self):
        self._write("res/models/fake.glb", b"PK\x03\x04 not a glb at all, just a zip of regret")
        audit = audit_assets(self.ws)
        self.assertTrue(any("magic" in b for b in audit.breaches), audit.breaches)

    def test_obj_faces_are_triangulated_the_way_a_loader_does_it(self):
        obj = "v 0 0 0\nv 1 0 0\nv 1 1 0\nv 0 1 0\nv 0 0 1\nf 1 2 3\nf 1 2 4 5\n"
        tris, verts, _ = _obj_triangles(obj)
        self.assertEqual((tris, verts), (1 + 2, 5), "a quad is two triangles, a tri is one")
        self._write("res/models/hex.obj", obj.encode())
        self.assertEqual(audit_assets(self.ws).tris_total, 3)

    def test_strip_mode_is_counted_rather_than_dropped(self):
        doc = {"accessors": [{"count": 20, "type": "VEC3", "componentType": 5126}],
               "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "mode": 6}]}],
               "materials": []}
        p = self.ws / "res" / "strip.gltf"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(doc))
        self.assertEqual(audit_assets(self.ws).tris_total, 18)


class ImageNumbersTests(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="gb-assets-img-"))

    def _write(self, rel: str, data: bytes) -> Path:
        p = self.ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def test_png_and_jpeg_are_measured_from_their_own_headers(self):
        self._write("res/ui/title.png", png_bytes(1920, 1080))
        self._write("res/ui/menu.jpg", jpeg_bytes(2048, 512))
        audit = audit_assets(self.ws)
        by = {a.path.split("/")[-1]: a for a in audit.images}
        self.assertEqual((by["title.png"].width, by["title.png"].height), (1920, 1080))
        self.assertEqual((by["menu.jpg"].width, by["menu.jpg"].height), (2048, 512))
        self.assertAlmostEqual(audit.texture_mp_total, round(2.0736 + 1.048576, 3), places=2)

    def test_webp_and_bmp_headers_are_read(self):
        vp8x = (b"RIFF" + struct.pack("<I", 40) + b"WEBP" + b"VP8X" + struct.pack("<I", 10)
                + b"\x00" * 4 + (1023).to_bytes(3, "little") + (767).to_bytes(3, "little"))
        self.assertEqual(_image_dims(vp8x), (1024, 768))
        bmp = b"BM" + bytes(16) + struct.pack("<ii", 64, 32) + bytes(8)
        self.assertEqual(_image_dims(bmp), (64, 32))

    def test_a_header_that_lies_or_is_absent_is_unreadable_not_zero(self):
        self._write("res/ui/what.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 40)
        audit = audit_assets(self.ws)
        self.assertEqual(audit.unreadable, ["res/ui/what.png"])
        self.assertFalse(audit.ok, "an asset nobody can read must not pass the budget")

    def test_oversized_textures_breach_a_named_budget(self):
        self._write("res/textures/ground.png", png_bytes(8192, 8192))
        audit = audit_assets(self.ws, budget=AssetBudget(max_texture_side=4096,
                                                        max_texture_mp=16.0,
                                                        require_pbr=False))
        self.assertTrue(any("8192px" in b for b in audit.breaches), audit.breaches)
        self.assertTrue(any("MP" in b for b in audit.breaches), audit.breaches)


class BudgetAndHygieneTests(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="gb-assets-budget-"))

    def _glb(self, rel: str, tris: int, *, mat: dict | None = PBR_MAT, meshes: int = 1) -> None:
        p = self.ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(glb_bytes(index_count=tris * 3, position_count=tris * 3,
                                materials=[mat] if mat else [], meshes=meshes))

    def test_a_two_million_tri_prop_stops_the_bar_it_used_to_walk_past(self):
        """The bug this module exists for: the aaa bar claimed mesh hygiene and measured none."""
        self._glb("res/models/hero.glb", 2_000_000)
        audit = audit_assets(self.ws, budget=AssetBudget(max_tris_per_asset=200_000,
                                                        max_tris_total=2_000_001,
                                                        require_pbr=False))
        self.assertFalse(audit.ok)
        self.assertTrue(any("2,000,000 triangles" in b and "hero.glb" in b
                           for b in audit.breaches), audit.breaches)

    def test_total_budget_breaches_even_when_every_asset_is_legal(self):
        for i in range(4):
            self._glb(f"res/models/prop{i}.glb", 80_000)
        audit = audit_assets(self.ws, budget=AssetBudget(max_tris_per_asset=200_000,
                                                        max_tris_total=200_000,
                                                        require_pbr=False))
        self.assertTrue(any("in total" in b for b in audit.breaches), audit.breaches)

    def test_a_lod_sibling_silences_the_advice_and_heavy_meshes_without_one_ask_for_it(self):
        self._glb("res/models/rock.glb", 40_000, mat=None)
        audit = audit_assets(self.ws, budget=AssetBudget(require_pbr=False))
        self.assertTrue(any("no _lod1 sibling" in n for n in audit.notes), audit.notes)
        self._glb("res/models/rock_lod1.glb", 8_000, mat=None)
        audit = audit_assets(self.ws, budget=AssetBudget(require_pbr=False))
        self.assertFalse(any("no _lod1 sibling" in n for n in audit.notes), audit.notes)

    def test_engine_and_vcs_directories_are_never_billable_art(self):
        self._glb(".godot/imported/cached.glb", 900_000, mat=None)
        self._glb("res/models/tiny.glb", 12, mat=None)
        audit = audit_assets(self.ws, budget=AssetBudget(require_pbr=False))
        self.assertEqual(audit.tris_total, 12, "the import cache is not the game's budget")

    def test_an_empty_project_says_so_instead_of_looking_compliant(self):
        audit = audit_assets(self.ws / "nothing-here")
        self.assertFalse(audit.ok)
        self.assertTrue(any("not a directory" in b for b in audit.breaches), audit.breaches)
        (self.ws / "scripts").mkdir()
        audit = audit_assets(self.ws)
        self.assertEqual(audit.assets, [])
        self.assertTrue(any("geometry that does not exist" in n for n in audit.notes), audit.notes)


class AudioFactsTests(unittest.TestCase):
    def test_a_wav_states_its_own_length(self):
        fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 2, 44100, 176400, 4, 16)
        data = b"data" + struct.pack("<I", 44100 * 4) + bytes(44100 * 4)
        blob = b"RIFF" + struct.pack("<I", 4 + len(fmt) + 8 + 44100 * 4) + b"WAVE" + fmt + data
        chans, seconds = _wav_facts(blob)
        self.assertEqual((chans, seconds), (2, 1.0),
                         "a 1s 44.1k stereo file must read as 1s, or the mix gate is fiction")


if __name__ == "__main__":
    unittest.main(verbosity=2)
