"""The texture lane: procedural PBR maps the AAA art budget can actually be satisfied with.

`core/assets.py` calls a factor-only material placeholder art, and the `aaa` bar refuses on it — so
until this lane existed, the bar was stricter than the asset lane's capability: an artist role could
only ever breach `asset-hygiene`. That is a bug dressed up as a standard. Three halves here:

* **Offline** (`core/textures.py`): map synthesis, and the refusals that stop a "texture" being a
  flat colour with a file size attached. Runs everywhere, no engine.
* **Binding** (`core/glb_textures.py` via `sculta_generate(textured=true)`): sculta's `mat()` is
  factors only, so the maps are bound into the GLB's JSON chunk afterwards — the same bytes any
  exporter would have written. The audit reads the `.glb`'s own material block, so that block is
  the evidence. The untextured control case is what proves those numbers mean something.
* **Real engine** (gated on the binary): the real `forma` export must accept the binding — the
  fake mirrors the contract, but only the real binary proves the contract.
"""

from __future__ import annotations

import json
import os
import shutil
import struct
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.caps import CapInfo, Caps                                  # noqa: E402
from gamebuilder.config import load_config                                  # noqa: E402
from gamebuilder.core import textures as T                                   # noqa: E402
from gamebuilder.core.art_direction import ArtBible, BibleStore              # noqa: E402
from gamebuilder.core.assets import AssetBudget, _glb_json, audit_assets     # noqa: E402
from gamebuilder.core.journal import Journal                                 # noqa: E402
from gamebuilder.safety.guard import Guard                                   # noqa: E402
from gamebuilder.safety.sandbox import WorkspaceJail                         # noqa: E402
from gamebuilder.safety.watchdog import MemoryWatchdog                       # noqa: E402
from gamebuilder.tools import sculta_cli                                     # noqa: E402

FAKES = ROOT / "tests" / "fakes"


def real_binary() -> str:
    """The installed sculta, if this host has one — the real-engine half skips without it."""
    for cand in (shutil.which("sculta"), shutil.which("forma"),
                 str(Path.home() / "tools" / "sculta" / "forma")):
        if cand and Path(cand).is_file():
            return cand
    return ""


REAL = real_binary()
need_real = unittest.skipUnless(bool(REAL), "no sculta/forma binary on this host")

PALETTE = ["#0b0f1a", "#1b2b4a", "#3fd6c9", "#ffd166"]


def make_cli(tmp: Path, journal: bool = True, binary: str | None = None) -> sculta_cli.ScultaCLI:
    cfg = load_config(workspace=tmp)
    wd = MemoryWatchdog.from_cfg(cfg.host)
    wd.admission = lambda need, tier="normal": type(
        "V", (), {"allowed": True, "reason": ""})()             # co-tenant box, same lane under test
    caps = Caps(cfg, tmp)
    caps._cache["sculta"] = CapInfo(
        name="sculta", present=bool(binary), path=binary or "",
        version="forma 0.4.6" if binary else "", detail="", note="",
        install="make toolchain", probed_at=time.time())
    jail = WorkspaceJail(tmp, cfg.safety.deny_write_globs)
    j = Journal(cfg, jail) if journal else None
    return sculta_cli.ScultaCLI(cfg, caps, jail, wd, Guard(allow_shell=True), journal=j)


def decode_png(path: Path) -> tuple[int, int, list[list[tuple[int, int, int]]]]:
    """Decode our own PNGs strictly — CRCs included — so a malformed header cannot pass as a texture.

    The audit only reads IHDR, which a corrupt file can survive; the engine would not, so this test
    plays the part of the consumer that actually parses the pixels.
    """
    b = path.read_bytes()
    assert b[:8] == b"\x89PNG\r\n\x1a\n", "png magic"
    pos, idat, ihdr = 8, b"", None
    while pos < len(b):
        ln = struct.unpack(">I", b[pos:pos + 4])[0]
        tag, data = b[pos + 4:pos + 8], b[pos + 8:pos + 8 + ln]
        crc = struct.unpack(">I", b[pos + 8 + ln:pos + 12 + ln])[0]
        assert zlib.crc32(tag + data) & 0xFFFFFFFF == crc, f"bad CRC in {tag} of {path.name}"
        if tag == b"IHDR":
            ihdr = data
        if tag == b"IDAT":
            idat += data
        pos += 12 + ln
    w, h, depth, colour = struct.unpack(">IIBBBBB", ihdr)[:4]
    assert (depth, colour) == (8, 2), "8-bit RGB expected"
    raw = zlib.decompress(idat)
    stride = w * 3
    out, y = [], 0
    for _ in range(h):
        f = raw[y]
        y += 1
        assert f == 0, f"filter {f}: this encoder writes filter 0"
        line = raw[y:y + stride]
        y += stride
        out.append([tuple(line[i:i + 3]) for i in range(0, stride, 3)])
    return w, h, out


# ----------------------------------------------------------------- synthesis --
class SynthesisTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-tex-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _set(self, kind: str = "metal", size: int = 128, **kw) -> T.TextureSet:
        return T.generate_set(self.tmp, name=kw.pop("name", "prop"), kind=kind, size=size,
                              palette=kw.pop("palette", PALETTE), **kw)

    def test_maps_are_real_pngs_at_the_requested_size(self):
        from gamebuilder.core.assets import _image_dims
        ts = self._set(size=128)
        for key in ("basecolor", "normal", "orm"):
            f = Path(ts.files[key])
            self.assertTrue(f.is_file(), key)
            self.assertEqual((128, 128), _image_dims(f.read_bytes()), key)
            w, h, px = decode_png(f)
            self.assertEqual((128, 128), (w, h))

    def test_a_map_that_is_one_flat_value_is_refused_not_shipped(self):
        """The placeholder-with-extra-steps case: a constant image satisfies "has a texture" in a
        naive audit and shows nothing on screen."""
        ts = self._set(kind="metal", size=128)
        for key in ("basecolor", "normal", "orm"):
            _, _, px = decode_png(Path(ts.files[key]))
            uniq = len({p for row in px for p in row})
            self.assertGreater(uniq, 24, f"{key} has only {uniq} distinct values")

    def test_the_lattice_wraps_rather_than_clamps(self):
        """The seam invariant lives in the lattice: the cell just past the end *is* the cell at the
        start. Clamping instead of wrapping still renders, still tiles "approximately", and shows a
        visible line down every floor tile — so it has to be checked where it is defined."""
        period = 8
        for y in (0, 3, 7):
            self.assertEqual(T._hash2(period, y, period, 11), T._hash2(0, y, period, 11),
                             "index past the end must repeat the first, not the last")
            self.assertEqual(T._hash2(-1, y, period, 11), T._hash2(period - 1, y, period, 11),
                             "index before the start must repeat the last, not the first")

    def test_the_field_is_continuous_across_the_seam(self):
        """The limit approaching x=1 must equal the value at x=0. A field that clamps its lattice
        satisfies 'is periodic' trivially (x is wrapped before lookup) and fails this."""
        for p in (4, 8, 16):
            for y in (0.0, 0.31, 0.77):
                left = T.value_noise(1.0 - 1e-12, y, p, 5)
                at0 = T.value_noise(0.0, y, p, 5)
                self.assertAlmostEqual(left, at0, places=6,
                                       msg=f"value_noise not continuous across the wrap at p={p}")
            left = T.fbm(1.0 - 1e-12, y, 5, 4, 4)
            at0 = T.fbm(0.0, y, 5, 4, 4)
            self.assertAlmostEqual(left, at0, places=6, msg="fbm not continuous across the wrap")

    def test_the_normal_map_is_the_wrapped_derivative_of_the_height_field(self):
        """An independent oracle at the *border* texels, on the kinds with real relief.

        Checking an interior texel proves the arithmetic and nothing else: clamping the neighbour
        index instead of wrapping it is invisible away from the edge, harmless-looking on a smooth
        material, and unmistakable on panel/rust — where it puts a seam line down every tiled floor.
        """
        import math as _m
        n = 64
        for kind in ("panel", "rust"):
            ts = self._set(name=f"nm_{kind}", kind=kind, size=n)
            strength = T.KINDS[kind]["normal"]
            h = [[T._field(kind, (i + 0.5) / n, (j + 0.5) / n, ts.seed) for i in range(n)]
                 for j in range(n)]
            _w, _h, px = decode_png(Path(ts.files["normal"]))
            checked = signal = 0
            for (i, j) in ([(0, jj) for jj in range(0, n, 4)]
                           + [(ii, 0) for ii in range(0, n, 4)]
                           + [(n - 1, jj) for jj in range(0, n, 8)]
                           + [(ii, n - 1) for ii in range(0, n, 8)]):
                dhx = (h[j][(i + 1) % n] - h[j][(i - 1) % n]) * strength
                dhy = (h[(j + 1) % n][i] - h[(j - 1) % n][i]) * strength
                ln = _m.sqrt(dhx * dhx + dhy * dhy + 1.0)
                want = int(round((-dhx / ln * 0.5 + 0.5) * 255))
                got = px[j][i][0]
                self.assertLessEqual(abs(got - want), 1,
                                     f"{kind} texel ({i},{j}) x={got}, oracle={want}")
                checked += 1
                signal += 1 if abs(got - 128) > 2 else 0
            self.assertGreater(checked, 20, "sampled too few border texels to notice anything")
            self.assertGreater(signal, 3, f"{kind}'s normal map carries no relief at the border")

    def test_the_field_is_periodic_across_the_unit_square(self):
        for kind in ("metal", "stone", "panel", "circuit"):
            for (x, y) in ((0.13, 0.77), (0.5, 0.0)):
                a = T._field(kind, x, y, 5)
                b = T._field(kind, x + 1.0, y + 1.0, 5)
                self.assertAlmostEqual(a, b, places=9, msg=f"{kind} does not tile")

    def test_maps_tile_without_a_seam(self):
        """Value-noise lattices wrap at their period; a texture that does not tile is the fastest
        tell of procedural filler, and floors/walls are where it shows."""
        ts = self._set(kind="stone", size=128)
        _, h, px = decode_png(Path(ts.files["normal"]))
        w = len(px[0])

        def d(a: int, b: int) -> int:
            return max(abs(px[r][a][0] - px[r][b][0]) for r in range(h))
        seam = d(0, w - 1)
        interior = max(d(i, i + 1) for i in range(4, 24))
        self.assertLessEqual(seam, interior + 1,
                             f"seam delta {seam} exceeds interior delta {interior}")

    def test_the_same_seed_and_palette_gives_the_same_bytes(self):
        a = self._set(name="a", kind="panel", size=64)
        b = self._set(name="b", kind="panel", size=64)
        for key in ("basecolor", "normal", "orm"):
            # different names → different files, same content: determinism is what makes a re-run
            # reviewable rather than a roulette spin
            self.assertEqual(Path(a.files[key]).read_bytes(), Path(b.files[key]).read_bytes(), key)

    def test_the_albedo_stays_in_the_palette_it_was_given(self):
        """Colours come from the document. If the generator were free to invent greys, every
        generated game would drift to the same slate no matter what the bible said."""
        ts = self._set(kind="energy", size=64, palette=PALETTE)
        _, _, px = decode_png(Path(ts.files["basecolor"]))
        cols = [T.hex_rgb(c) for c in PALETTE]
        lo = [min(c[i] for c in cols) for i in range(3)]
        hi = [max(c[i] for c in cols) for i in range(3)]
        mean = [sum(p[i] for row in px for p in row) / (len(px) * len(px[0])) / 255.0
                for i in range(3)]
        for i in range(3):
            self.assertGreaterEqual(mean[i], lo[i] - 0.10, f"channel {i} darker than the palette")
            self.assertLessEqual(mean[i], hi[i] + 0.10, f"channel {i} brighter than the palette")

    def test_orm_follows_the_glTF_channel_convention(self):
        """R=occlusion, G=roughness, B=metallic. Swap two channels and the exporter happily produces
        a metal roughness map and a dielectric shine, which reads as plastic."""
        ts = self._set(kind="metal", size=64)
        _, _, px = decode_png(Path(ts.files["orm"]))
        rs = [p[1] for row in px for p in row]
        ms = [p[2] for row in px for p in row]
        ao = [p[0] for row in px for p in row]
        self.assertGreater(max(rs) - min(rs), 8, "roughness (G) must vary")
        self.assertGreater(sum(ms) / len(ms) / 255.0, 0.5, "metal kind must be metallic in B")
        self.assertGreater(min(ao), 0, "occlusion in R")

    def test_a_sidecar_records_the_numbers_behind_the_maps(self):
        ts = self._set(kind="rock", size=64)
        side = Path(ts.files["basecolor"]).parent / "prop.texture.json"
        self.assertTrue(side.is_file())
        doc = json.loads(side.read_text(encoding="utf-8"))
        self.assertEqual("rock", doc["kind"])
        self.assertEqual(PALETTE, doc["palette"])
        self.assertLess(doc["roughness_range"][0], doc["roughness_range"][1])


class RefusalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-tex-r-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _expect(self, want: str, **kw):
        args = dict(name="x", kind="metal", size=64, palette=PALETTE)
        args.update(kw)
        with self.assertRaises(T.TextureError) as cm:
            T.generate_set(self.tmp, **args)
        return cm.exception

    def test_refusals_name_the_fix(self):
        cases = {"bad-kind": dict(kind="plastic"), "bad-size": dict(size=200),
                 "bad-size": dict(size="wide"), "no-palette": dict(palette=[]),
                 "bad-palette": dict(palette=["deep sea blue"]),
                 "bad-palette": dict(palette=["#112233"] * 12)}
        for want, kw in cases.items():
            e = self._expect(want, **kw)
            self.assertEqual(want, e.kind, f"{kw}: {e}")
            self.assertTrue(e.hint, f"{kw}: a refusal with no hint is a dead end for the model")

    def test_an_unknown_kind_lists_the_ones_that_exist(self):
        e = self._expect("bad-kind", kind="plastic")
        for k in ("metal", "rust", "cloth"):
            self.assertIn(k, e.hint)

    def test_a_prose_palette_is_refused_because_prose_cannot_be_measured(self):
        e = self._expect("bad-palette", palette=["deep sea blue"])
        self.assertIn("#rrggbb", str(e) + e.hint)


# ---------------------------------------------------------------- tool lane --
class ToolLaneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-tex-tool-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_palette_comes_from_the_look_target_and_says_so(self):
        cli = make_cli(self.tmp, binary="")
        BibleStore(self.tmp).save(ArtBible(title="Neon", palette=["#101820", "#3fd6c9", "#ffd166"]))
        cols, source = cli._palette(None)
        self.assertEqual(["#101820", "#3fd6c9", "#ffd166"], cols)
        self.assertIn("art bible", source)
        self.assertIn("Neon", source)

    def test_with_no_look_target_the_lane_states_its_fallback_instead_of_hiding_it(self):
        cli = make_cli(self.tmp, binary="")
        _cols, source = cli._palette(None)
        self.assertIn("defaults", source)             # honest about the absence, not silent

    def test_asking_for_maps_forces_a_uv_layer_rather_than_shipping_a_lie(self):
        """A mapped material with no UV layer samples a single texel: flat colour with a file size
        attached. The tool overrides `uv=False` and *says it did*, because the alternative is an
        asset that audits as textured and renders as untextured."""
        cli = make_cli(self.tmp, binary=str(FAKES / "forma"))
        BibleStore(self.tmp).save(ArtBible(title="Neon", palette=PALETTE))
        r = cli.generate(name="uvprobe", preset="crate", out_dir="assets_uv", textured=True,
                         material_kind="metal", texture_size=64, uv=False, fmt="glb")
        self.assertTrue(r.ok, r.content)
        self.assertIn("uv: forced on", r.content)
        doc, _b, _e = _glb_json((self.tmp / r.data["path"]).read_bytes())
        tex = (doc.get("materials") or [{}])[0].get("pbrMetallicRoughness", {})
        self.assertIn("baseColorTexture", tex, "maps must survive the override")

    def test_a_bad_kind_or_size_is_refused_before_the_engine_starts(self):
        """The engine pass is the expensive thing here; a typo must cost nothing. `runs == 0` is
        the proof — a check that only looked at the exit code would pass on a spawn-and-fail."""
        cli = make_cli(self.tmp, binary=str(FAKES / "forma"))
        r = cli.generate(name="hero", preset="crate", out_dir="assets", textured=True,
                         material_kind="plastic")
        self.assertFalse(r.ok)
        self.assertEqual("bad-kind", r.kind)
        self.assertIn("cloth", r.hint)
        r2 = cli.generate(name="hero", preset="crate", out_dir="assets", textured=True,
                          texture_size=100)
        self.assertFalse(r2.ok)
        self.assertEqual("bad-size", r2.kind)
        self.assertEqual(0, cli.runs, "refused before spawning the engine")


class RolesAreToldTests(unittest.TestCase):
    """A capability the roles are not told about is a capability that does not exist — and this one
    decides whether the AAA art bar is passable at all."""

    def test_the_artist_is_told_to_ship_maps_not_factors(self):
        from gamebuilder.core.factory import ROLES
        brief = ROLES["artist"].brief
        self.assertIn("textured=true", brief)
        self.assertIn("material_kind", brief)
        self.assertIn("placeholder art", brief)

    def test_the_craft_rule_names_the_material_block_as_the_evidence(self):
        from gamebuilder.core.prompts import LOOP_RULES
        self.assertIn("baseColorTexture", LOOP_RULES)
        self.assertIn("placeholder art", LOOP_RULES)

    def test_the_breach_names_the_fix_not_just_the_failure(self):
        """Every refusal in this project has to be actionable by the model that reads it."""
        from gamebuilder.core.quality import Evidence, QualityBar
        ev = Evidence(verify_tool="godot_cli_test", verdict="godot_cli_test: 9 passed, 0 failed",
                      tests_passed=9, tests_failed=0, changed_code=1,
                      frame_path=".gamebuilder/frames/f.png", frame_bytes=40_000,
                      frame_reviewed=True, frame_severity="ok", fps=60.0, frame_ms=16.0,
                      draw_calls=900.0, asset_audit_ran=True, asset_audit_ok=True,
                      materials=4, pbr_materials=1,
                      diff_text="+++ b/a.gd\n+var x := 1")
        sc = QualityBar("aaa").assess(ev)
        hit = [b for b in sc.breaches if "untextured" in b]
        self.assertTrue(hit, sc.breaches)
        self.assertIn("sculta_generate(textured=true", hit[0])


# ------------------------------------------------------- binding, offline --
class GlbInjectorTests(unittest.TestCase):
    """`core/glb_textures.py` edits the GLB container directly, so its refusals are the
    honesty boundary: a map that cannot bind must be a named refusal, never a silent skip
    that leaves a factor-only material counting as textured."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-glb-"))
        self.cli = make_cli(self.tmp, binary=str(FAKES / "forma"))
        r = self.cli.generate(name="plain", preset="crate", out_dir="assets", uv=True)
        self.assertTrue(r.ok, r.content)
        self.glb = self.tmp / r.data["path"]
        self.maps = T.generate_set(self.tmp, name="m", kind="metal", size=64, palette=PALETTE)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_maps_reach_the_file_and_resolve_inside_the_bin_chunk(self):
        from gamebuilder.core.glb_textures import inject_maps
        rep = inject_maps(self.glb, basecolor=self.maps.files["basecolor"],
                          orm=self.maps.files["orm"], normal=self.maps.files["normal"])
        self.assertEqual(["basecolor", "orm", "normal"], rep.injected)
        self.assertFalse(rep.problems)
        doc, bin_chunk, _err = _glb_json(self.glb.read_bytes())
        self.assertIsNotNone(doc)
        # every image's bufferView must point inside the BIN chunk that now exists
        for img in doc.get("images") or []:
            view = (doc.get("bufferViews") or [{}])[img["bufferView"]]
            self.assertLess(view["byteOffset"] + view["byteLength"], len(bin_chunk) + 4096)
            self.assertEqual("image/png", img["mimeType"])
        # the PNG bytes themselves survive the copy, magic intact
        pngs = [bin_chunk[v["byteOffset"]:v["byteOffset"] + v["byteLength"]]
                for v in (doc.get("bufferViews") or [])
                if v.get("byteLength", 0) > 8]
        self.assertTrue(any(p[:8] == b"\x89PNG\r\n\x1a\n" for p in pngs),
                        "no PNG magic inside the BIN chunk")

    def test_a_sampler_wraps_so_a_tileable_map_actually_tiles(self):
        from gamebuilder.core.glb_textures import inject_maps
        inject_maps(self.glb, basecolor=self.maps.files["basecolor"])
        doc, _b, _e = _glb_json(self.glb.read_bytes())
        s = (doc.get("samplers") or [{}])[0]
        self.assertEqual(10497, s.get("wrapS"), "REPEAT, not CLAMP_TO_EDGE")
        self.assertEqual(10497, s.get("wrapT"))

    def test_a_non_glb_is_refused_by_its_magic_bytes(self):
        from gamebuilder.core.glb_textures import GlbTextureError, inject_maps
        fake = self.tmp / "liar.glb"
        fake.write_bytes(b"NOT A GLB" * 64)
        with self.assertRaises(GlbTextureError) as cm:
            inject_maps(fake, basecolor=self.maps.files["basecolor"])
        self.assertEqual("not-glb", cm.exception.kind)

    def test_a_non_png_map_is_refused_by_its_magic_bytes(self):
        """The contract is "the file is not a PNG" — a JPEG or an HTML error page saved under a
        .png name. (A PNG with a valid signature but a torn body is a different failure class:
        the engine's decoder is the instrument that refuses it, and the synthesis side's own
        tests decode every map strictly.)"""
        from gamebuilder.core.glb_textures import inject_maps
        junk = self.tmp / "fake.png"
        junk.write_bytes(b"\xff\xd8\xff\xe0" + b"JPEG-ish bytes, definitely not a PNG" * 8)
        rep = inject_maps(self.glb, basecolor=junk)
        self.assertFalse(rep.injected)
        self.assertTrue(any("not a PNG" in p for p in rep.problems), rep.problems)

    def test_geometry_without_uvs_is_refused_not_textured(self):
        """A texture on geometry with no UVs samples one texel: flat colour with a file size
        attached. The injector refuses rather than shipping the lie."""
        from gamebuilder.core.glb_textures import GlbTextureError, inject_maps
        # build a GLB whose primitive has no TEXCOORD_0
        doc = {"asset": {"version": "2.0"}, "scenes": [{"nodes": [0]}], "nodes": [{"mesh": 0}],
               "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "material": 0}]}],
               "materials": [{"pbrMetallicRoughness": {}}],
               "buffers": [{"byteLength": 0}], "bufferViews": [], "accessors": []}
        import json as _json
        import struct as _struct
        payload = _json.dumps(doc, separators=(",", ":")).encode()
        payload += b" " * ((4 - len(payload) % 4) % 4)
        chunk = _struct.pack("<II", len(payload), 0x4E4F534A) + payload
        body = _struct.pack("<4sII", b"glTF", 2, 12 + len(chunk)) + chunk
        nouv = self.tmp / "nouv.glb"
        nouv.write_bytes(body)
        with self.assertRaises(GlbTextureError) as cm:
            inject_maps(nouv, basecolor=self.maps.files["basecolor"])
        self.assertEqual("no-uv", cm.exception.kind)
        self.assertIn("unwrap", cm.exception.hint)


class TexturedBindingTests(unittest.TestCase):
    """The only proof that matters: the exported .glb's own material block.

    Runs against the fake, which ships what the real exporter ships after `unwrap()`
    (POSITION + TEXCOORD_0 + one material), so the binding rules are checked on every run —
    the real-engine half below proves the fake's contract is the real one.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-tex-glb-"))
        self.cli = make_cli(self.tmp, binary=str(FAKES / "forma"))
        BibleStore(self.tmp).save(ArtBible(title="Neon", palette=PALETTE))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _glb_material(self, path: Path) -> tuple[dict, list]:
        doc, _bin, err = _glb_json(path.read_bytes())
        self.assertIsNotNone(doc, err or "not a glb")
        mats = [m for m in (doc.get("materials") or []) if m.get("name", "").startswith("gb_")]
        return (mats or doc.get("materials") or [{}])[0], (doc.get("images") or [])

    def test_textured_generate_emits_all_three_maps_in_the_glb(self):
        r = self.cli.generate(name="hero crate", preset="crate", out_dir="assets",
                              textured=True, material_kind="metal", texture_size=128, fmt="glb")
        self.assertTrue(r.ok, r.content)
        glb = self.tmp / r.data["path"]
        mat, images = self._glb_material(glb)
        pbr = mat.get("pbrMetallicRoughness") or {}
        self.assertIn("baseColorTexture", pbr, json.dumps(mat))
        self.assertIn("metallicRoughnessTexture", pbr, json.dumps(mat))
        self.assertIn("normalTexture", mat, json.dumps(mat))
        self.assertGreaterEqual(len(images), 3, "all three maps should be embedded")

    def test_the_colorspaces_are_baked_into_the_slots_not_tagged_by_hand(self):
        """glTF 2.0 says which slot is which: baseColor is sRGB by spec, the data maps are
        linear. The injector reports what landed where, and the provenance row says the same —
        a normal map run through sRGB gamma is a shading bug the material block never mentions."""
        r = self.cli.generate(name="csprobe", preset="crate", out_dir="assets_cs", textured=True,
                              material_kind="stone", texture_size=64, fmt="glb")
        self.assertTrue(r.ok, r.content)
        spaces = r.data.get("map_colorspace") or {}
        self.assertEqual("sRGB", spaces.get("basecolor"), spaces)
        self.assertEqual("linear-data", spaces.get("normal"), spaces)
        self.assertEqual("linear-data", spaces.get("orm"), spaces)

    def test_the_audit_counts_a_textured_material_as_authored_not_placeholder(self):
        r = self.cli.generate(name="panel", preset="crate", out_dir="assets2", textured=True,
                              material_kind="panel", texture_size=128, fmt="glb")
        self.assertTrue(r.ok, r.content)
        audit = audit_assets(self.tmp / "assets2",
                            budget=AssetBudget(max_tris_per_asset=200_000,
                                               max_texture_mp_total=64, require_pbr=True))
        self.assertTrue(audit.materials, "the mesh declares a material")
        self.assertEqual(audit.materials, audit.pbr_materials, audit.breaches)
        self.assertTrue(audit.ok, audit.breaches)

    def test_the_same_asset_untextured_is_a_breach_the_same_way_the_bar_says(self):
        """The control. Without it, "the audit passed" would only prove the audit is asleep."""
        r = self.cli.generate(name="bare", preset="crate", out_dir="assets3", textured=False,
                              fmt="glb")
        self.assertTrue(r.ok, r.content)
        audit = audit_assets(self.tmp / "assets3", budget=AssetBudget(require_pbr=True))
        self.assertFalse(audit.ok, "an untextured material must not pass a PBR requirement")
        self.assertTrue(any("placeholder art" in b for b in audit.breaches), audit.breaches)

    def test_maps_land_inside_the_jail_and_get_recorded_like_any_other_asset(self):
        """Textures are assets: the provenance gate counts each file, so an unlogged PNG is a breach
        the artist never chose and could not predict."""
        cli = make_cli(self.tmp, binary=str(FAKES / "forma"))
        BibleStore(self.tmp).save(ArtBible(title="Neon", palette=PALETTE))
        before = cli.journal.asset_count() if cli.journal else 0
        r = cli.generate(name="rivet", preset="crate", out_dir="assets4", textured=True,
                         material_kind="rust", texture_size=64, fmt="glb")
        self.assertTrue(r.ok, r.content)
        for key, p in (r.data["maps"] or {}).items():
            f = Path(p)
            self.assertTrue(f.is_file(), key)
            self.assertTrue(f.is_relative_to(self.tmp), f"{f} outside the workspace")
        self.assertGreaterEqual((cli.journal.asset_count() if cli.journal else 0), before + 4,
                                "mesh + three maps must all be in the provenance ledger")


# ------------------------------------------------------------- real engine --
@need_real
class RealEngineBindingTests(unittest.TestCase):
    """The fake mirrors the contract; only the real binary proves the contract. The real
    `forma` export must carry TEXCOORD_0 after `unwrap()` and accept the injected maps —
    the audit then reads the file's own material block, exactly as the AAA bar does."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-tex-real-"))
        self.cli = make_cli(self.tmp, binary=REAL)
        BibleStore(self.tmp).save(ArtBible(title="Neon", palette=PALETTE))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_the_real_export_accepts_the_binding_and_the_audit_counts_it(self):
        r = self.cli.generate(name="real crate", preset="crate", out_dir="assets",
                              textured=True, material_kind="metal", texture_size=64, fmt="glb")
        self.assertTrue(r.ok, r.content)
        glb = self.tmp / r.data["path"]
        doc, _bin, err = _glb_json(glb.read_bytes())
        self.assertIsNotNone(doc, err or "not a glb")
        pbr = (doc.get("materials") or [{}])[0].get("pbrMetallicRoughness") or {}
        self.assertIn("baseColorTexture", pbr, json.dumps(doc.get("materials")))
        audit = audit_assets(self.tmp / "assets",
                            budget=AssetBudget(max_tris_per_asset=200_000,
                                               max_texture_mp_total=64, require_pbr=True))
        self.assertEqual(audit.materials, audit.pbr_materials, audit.breaches)
        self.assertTrue(audit.ok, audit.breaches)


if __name__ == "__main__":
    unittest.main(verbosity=2)