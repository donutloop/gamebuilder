"""gamebuilder headless asset generator — run with:

    blender -b -P generate_mesh.py -- --out Assets/Generated/prop.glb \
        --preset crystal --segments 8 --scale 1.2 --uv --tris-budget 4000

Design rules
------------
* Runs with **no UI and no user**: `-b` only, everything from argv, and it must be
  deterministic — the same `--seed` produces the same mesh, or milestone diffs are noise.
* Emits exactly one machine-readable `GB_RESULT {json}` line on stdout. The CLI parses
  that for the licence-provenance row it writes into docs/ASSETS.md; prose on stdout is
  for humans and is not parsed.
* Exits non-zero (and says why on stderr as `GB_ERROR: ...`) rather than writing a
  half-built export file. A zero-byte .glb committed to a game repo is worse than a crash.
* Stays inside the triangle budget: an agent that cannot see the profiler will happily
  ship a 2M-tri "placeholder" prop, so the budget is enforced here, at build time.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys

PRESETS = ("cube", "box", "sphere", "cylinder", "cone", "torus", "plane", "crystal",
           "rock", "pillar", "crate", "sphere_lowpoly", "terrain", "corridor", "wall",
           "platform", "coin", "spike", "pipe")


def log(msg: str) -> None:
    print(f"GB: {msg}")


def fail(msg: str, code: int = 1) -> "None":
    print(f"GB_ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def parse_args() -> argparse.Namespace:
    argv = sys.argv
    if "--" in argv:
        argv = argv[argv.index("--") + 1:]
    else:
        argv = argv[1:]
    ap = argparse.ArgumentParser(prog="generate_mesh.py", add_help=False)
    ap.add_argument("--out", required=True)
    ap.add_argument("--preset", default="cube")
    ap.add_argument("--segments", type=int, default=16)
    ap.add_argument("--rings", type=int, default=8)
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--size", type=float, default=1.0)
    ap.add_argument("--height", type=float, default=1.0)
    ap.add_argument("--bevel", type=float, default=0.0)
    ap.add_argument("--subsurf", type=int, default=0)
    ap.add_argument("--solidify", type=float, default=0.0)
    ap.add_argument("--uv", default="1")
    ap.add_argument("--smooth", default="1")
    ap.add_argument("--material", default="")
    ap.add_argument("--color", default="0.8,0.8,0.8")
    ap.add_argument("--metallic", type=float, default=0.1)
    ap.add_argument("--roughness", type=float, default=0.6)
    # Map files written by gamebuilder.core.textures. A material with only factors is what the
    # asset audit calls placeholder art, so the AAA bar needs these to be real files.
    ap.add_argument("--texture-basecolor", default="")
    ap.add_argument("--texture-normal", default="")
    ap.add_argument("--texture-orm", default="")
    ap.add_argument("--texture-kind", default="")
    ap.add_argument("--format", default="")            # glb|gltf|fbx|obj (else from --out)
    ap.add_argument("--seed", type=int, default=1337)
    ap.add_argument("--tris-budget", dest="tris_budget", type=int, default=0)
    ap.add_argument("--tri-budget", dest="tris_budget", type=int, default=0)
    ap.add_argument("--flat-shade", dest="flat", default="0")
    return ap.parse_args(argv)


def _as_float(s: str, default: float = 0.0) -> float:
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


def build(a: argparse.Namespace) -> "tuple[object, int, int]":
    import bpy

    seg = max(3, min(int(a.segments), 256))
    rings = max(2, min(int(a.rings), 128))
    size = max(0.01, float(a.size))
    height = max(0.01, float(a.height))

    ops = {
        "cube": lambda: bpy.ops.mesh.primitive_cube_add(size=size),
        "box": lambda: bpy.ops.mesh.primitive_cube_add(size=size),
        "sphere": lambda: bpy.ops.mesh.primitive_uv_sphere_add(radius=size / 2,
                                                                segments=seg, ring_count=rings),
        "sphere_lowpoly": lambda: bpy.ops.mesh.primitive_ico_sphere_add(
            radius=size / 2, subdivisions=max(1, min(seg // 4, 5))),
        "cylinder": lambda: bpy.ops.mesh.primitive_cylinder_add(radius=size / 2, depth=height,
                                                                 vertices=seg),
        "cone": lambda: bpy.ops.mesh.primitive_cone_add(radius1=size / 2, radius2=size / 20,
                                                        depth=height, vertices=seg),
        "torus": lambda: bpy.ops.mesh.primitive_torus_add(major_radius=size / 2,
                                                          minor_radius=size / 8,
                                                          major_segments=seg,
                                                          minor_segments=max(3, rings // 2)),
        "plane": lambda: bpy.ops.mesh.primitive_plane_add(size=size),
        "terrain": lambda: bpy.ops.mesh.primitive_grid_add(x_subdivisions=seg,
                                                           y_subdivisions=seg, size=size),
        "wall": lambda: bpy.ops.mesh.primitive_cube_add(size=1.0),
        "floor": lambda: bpy.ops.mesh.primitive_plane_add(size=size),
        "corridor": lambda: bpy.ops.mesh.primitive_plane_add(size=size),
        "pillar": lambda: bpy.ops.mesh.primitive_cylinder_add(radius=size / 3, depth=height,
                                                               vertices=max(6, seg)),
        "crate": lambda: bpy.ops.mesh.primitive_cube_add(size=size),
        "platform": lambda: bpy.ops.mesh.primitive_cube_add(size=size),
        "coin": lambda: bpy.ops.mesh.primitive_cylinder_add(radius=size / 2, depth=size / 20,
                                                            vertices=max(12, seg)),
        "spike": lambda: bpy.ops.mesh.primitive_cone_add(radius1=size / 3, radius2=0.0,
                                                         depth=height, vertices=max(3, seg // 2)),
        "pipe": lambda: bpy.ops.mesh.primitive_cylinder_add(radius=size / 4, depth=height,
                                                            vertices=max(8, seg)),
        "crystal": lambda: bpy.ops.mesh.primitive_cone_add(radius1=size / 2, radius2=0.0,
                                                           depth=height, vertices=max(4, seg // 2)),
        "rock": lambda: bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=2, radius=size / 2),
    }
    preset = a.preset if a.preset in ops else "cube"
    if a.preset not in ops:
        log(f"unknown preset {a.preset!r}; falling back to cube (known: {', '.join(sorted(ops))})")

    # Determinism: identical seed -> identical mesh.
    try:
        import random
        random.seed(a.seed)
    except Exception:
        pass

    ops[preset]()
    obj = bpy.context.active_object
    if obj is None:
        fail("primitive add produced no active object")

    # --- preset shaping that cannot be expressed by the primitive call alone -----
    if preset in ("wall",):
        obj.scale = (size * 2.0, size * 0.15, height)
    elif preset in ("floor", "platform"):
        obj.scale = (size, size, max(0.02, height * 0.1))
    elif preset == "corridor":
        obj.scale = (size, size * 0.2, height)
    elif preset == "crate":
        obj.scale = (size, size, size)
    elif preset == "crystal":
        obj.scale = (size * 0.5, size * 0.5, height)
    elif preset == "rock":
        obj.scale = (size, size * 0.85, size * 0.7)

    if preset in ("rock", "terrain"):
        # Displace with a seeded noise so terrain/rock silhouettes are reproducible.
        tex = bpy.data.textures.new(f"gb_noise_{preset}", type="CLOUDS")
        tex.noise_scale = 0.35
        disp = obj.modifiers.new("GB_Displace", "DISPLACE")
        disp.texture = tex
        disp.strength = 0.35 if preset == "rock" else 0.9
        disp.mid_level = 0.5

    if a.bevel > 0:
        bv = obj.modifiers.new("GB_Bevel", "BEVEL")
        bv.width = max(0.0005, float(a.bevel))
        bv.segments = max(1, min(int(a.segments // 4), 6))
        bv.limit_method = "ANGLE"

    if a.solidify > 0:
        so = obj.modifiers.new("GB_Solidify", "SOLIDIFY")
        so.thickness = max(0.001, float(a.solidify))

    if a.subsurf > 0:
        ss = obj.modifiers.new("GB_Subsurf", "SUBSURF")
        ss.levels = max(0, min(int(a.subsurf), 3))
        ss.render_levels = ss.levels

    if a.scale not in (1.0,):
        obj.scale = (obj.scale[0] * a.scale, obj.scale[1] * a.scale, obj.scale[2] * a.scale)

    bpy.ops.object.select_all(action="DESELECT")
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    try:
        bpy.ops.object.modifier_apply(modify_all=True)
    except Exception as exc:                            # older/newer operator name
        log(f"modifier_apply unavailable ({exc}); leaving modifiers live")

    if _as_float(a.flat, 0.0) < 0.5:
        try:
            bpy.ops.object.shade_smooth()
            if hasattr(obj.data, "use_auto_smooth"):     # removed in Blender 4.1+
                obj.data.use_auto_smooth = True
                obj.data.auto_smooth_angle = math.radians(45)
        except Exception:
            pass

    if str(a.uv).lower() not in ("0", "false", "no"):
        try:
            bpy.ops.object.mode_set(mode="EDIT")
            bpy.ops.mesh.select_all(action="SELECT")
            bpy.ops.uv.smart_project(angle_limit=math.radians(66), island_margin=0.02)
            bpy.ops.object.mode_set(mode="OBJECT")
        except Exception as exc:
            log(f"UV unwrap skipped: {exc}")

    mat_name = a.material or f"gb_{preset}"
    mat = bpy.data.materials.get(mat_name) or bpy.data.materials.new(mat_name)
    mat.use_nodes = True
    try:
        bsdf = mat.node_tree.nodes.get("Principled BSDF")
        if bsdf:
            try:
                rgba = [float(x) for x in str(a.color).split(",")]
                if len(rgba) == 3:
                    bsdf.inputs["Base Color"].default_value = (*rgba, 1.0)
            except KeyError:
                pass
            for slot in ("Metallic", "Roughness"):
                if slot in bsdf.inputs:
                    try:
                        bsdf.inputs[slot].default_value = (
                            a.metallic if slot == "Metallic" else a.roughness)
                    except Exception:
                        pass
    except Exception as exc:
        log(f"material wiring skipped: {exc}")
    wired = _wire_maps(mat, a)
    if wired:
        if not obj.data.uv_layers:
            # A texture on a mesh with no UVs is not a textured mesh; it is a broken one that will
            # sample one texel and look like flat colour with a file size attached.
            fail("texture maps were requested but the mesh has no UV layer: pass --uv 1")
        tris_pre = sum(len(p.vertices) - 2 for p in obj.data.polygons)
        log(f"GB_MAPS_OK {','.join(wired)} on {obj.name} ({tris_pre} tris, "
            f"{len(obj.data.uv_layers)} uv layer(s))")
    if obj.data.materials:
        obj.data.materials[0] = mat
    else:
        obj.data.materials.append(mat)

    tris = sum(len(p.vertices) - 2 for p in obj.data.polygons)
    if a.tris_budget and tris > a.tris_budget:
        # Enforce the GDD's art-direction budget here, where it is cheap, instead of in
        # a profiler the agent cannot look at.
        dec = obj.modifiers.new("GB_Decimate", "DECIMATE")
        dec.ratio = max(0.02, a.tris_budget / float(max(1, tris)))
        try:
            bpy.ops.object.modifier_apply(modify_all=True)
            tris = sum(len(p.vertices) - 2 for p in obj.data.polygons)
            log(f"decimated to fit budget: {tris} tris (budget {a.tris_budget})")
        except Exception as exc:
            fail(f"mesh exceeds triangle budget ({tris} > {a.tris_budget}) and decimate failed: {exc}")

    obj.name = os.path.splitext(os.path.basename(a.out))[0] or f"gb_{preset}"
    return obj, len(obj.data.vertices), tris


MAP_COLORSPACE: "dict[str, str]" = {}


def _wire_maps(mat, a: argparse.Namespace) -> "list[str]":
    """Wire the lane's albedo/normal/ORM PNGs into the Principled BSDF; returns what landed.

    Two Blender behaviours make this worth its own function, both measured rather than assumed:
    the data maps must be tagged **Non-Color** or colour management rewrites the numbers (a normal
    map gets a gamma applied and the surface lights as if it were warped), and the glTF exporter
    only emits a packed `metallicRoughnessTexture` when the ORM image reaches the BSDF through a
    Separate Color node — G is roughness, B is metallic, by the glTF convention.
    """
    wanted = [("basecolor", getattr(a, "texture_basecolor", "")),
              ("normal", getattr(a, "texture_normal", "")),
              ("orm", getattr(a, "texture_orm", ""))]
    wanted = [(k, v) for k, v in wanted if v and os.path.isfile(str(v))]
    if not wanted:
        return []
    import bpy                                  # the template imports it lazily; so must this helper
    global MAP_COLORSPACE
    MAP_COLORSPACE = {}
    def kind_of(path):
        for k, v in wanted:
            if str(v) == str(path):
                return k
        return "?"
    # Reported, not assumed: a normal map that silently kept sRGB gets a gamma applied and the
    # surface lights as if it were warped, so the export has to say which space each map landed in.
    MAP_COLORSPACE.update({k: "?" for k, _v in wanted})
    tree = mat.node_tree
    bsdf = tree.nodes.get("Principled BSDF") if tree else None
    if not bsdf:
        log("no Principled BSDF to wire maps into")
        return []
    wired: "list[str]" = []

    def tex(path: str, noncolor: bool):
        img = bpy.data.images.load(path, check_existing=True)
        if noncolor:
            try:
                img.colorspace_settings.name = "Non-Color"
            except Exception as exc:
                log(f"could not tag {os.path.basename(path)} Non-Color: {exc}")
        node = tree.nodes.new("ShaderNodeTexImage")
        node.image = img
        try:
            node.extension = "REPEAT"        # tileable maps should actually tile
        except Exception:
            pass
        try:
            MAP_COLORSPACE[kind_of(path)] = str(img.colorspace_settings.name)
        except Exception:
            pass
        return node

    for kind, path in wanted:
        try:
            if kind == "basecolor":
                node = tex(path, False)
                tree.links.new(node.outputs["Color"], bsdf.inputs["Base Color"])
            elif kind == "orm":
                node = tex(path, True)
                sep = tree.nodes.new("ShaderNodeSeparateColor")
                tree.links.new(node.outputs["Color"], sep.inputs["Color"])
                if "Roughness" in bsdf.inputs:
                    tree.links.new(sep.outputs["Green"], bsdf.inputs["Roughness"])
                if "Metallic" in bsdf.inputs:
                    tree.links.new(sep.outputs["Blue"], bsdf.inputs["Metallic"])
            else:
                node = tex(path, True)
                nm = tree.nodes.new("ShaderNodeNormalMap")
                tree.links.new(node.outputs["Color"], nm.inputs["Color"])
                if "Normal" in bsdf.inputs:
                    tree.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])
            wired.append(kind)
        except Exception as exc:
            log(f"map {kind} not wired: {exc}")
    return wired


def export(a: argparse.Namespace, obj) -> str:
    import bpy
    out = os.path.abspath(a.out)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    fmt = (a.format or os.path.splitext(out)[1].lstrip(".")).lower() or "glb"

    bpy.ops.object.select_all(action="DESELECT")
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj

    if fmt in ("glb", "gltf", "glb_binary"):
        kwargs = dict(filepath=out, export_format="GLB" if fmt == "glb" else "GLTF_SEPARATE",
                      use_selection=True, export_apply=True,
                      export_yup=True, export_materials="EXPORT")
        try:
            bpy.ops.export_scene.gltf(**kwargs)
        except TypeError:                                # flags move between versions
            bpy.ops.export_scene.gltf(filepath=out, use_selection=True, export_format="GLB")
    elif fmt == "fbx":
        try:
            bpy.ops.export_scene.fbx(filepath=out, use_selection=True, apply_scale_options="FBX_SCALE_ALL",
                                     use_mesh_modifiers=True, path_mode="COPY",
                                     embed_textures=True)
        except TypeError:
            bpy.ops.export_scene.fbx(filepath=out, use_selection=True)
    elif fmt == "obj":
        bpy.ops.export_scene.obj(filepath=out, use_selection=True, use_materials=True)
    elif fmt == "stl":
        bpy.ops.export_mesh.stl(filepath=out, use_selection=True)
    else:
        fail(f"unsupported export format {fmt!r} (use glb|gltf|fbx|obj|stl)")

    if not os.path.isfile(out) or os.path.getsize(out) == 0:
        fail(f"export wrote nothing to {out} — refusing to report success")
    return out


def main() -> int:
    a = parse_args()
    if not hasattr(sys.modules.get("bpy", None), "ops"):
        try:
            import bpy                                  # noqa: F401
        except ImportError:
            fail("this script must run inside `blender -b -P generate_mesh.py -- …`")
    obj, verts, tris = build(a)
    out = export(a, obj)
    import bpy
    result = {
        "asset": os.path.basename(out),
        "path": out,
        "bytes": os.path.getsize(out),
        "format": (a.format or os.path.splitext(out)[1].lstrip(".")).lower(),
        "preset": a.preset,
        "verts": verts,
        "tris": tris,
        "materials": [m.name for m in bpy.data.materials if m.users],
        "blender_version": bpy.app.version_string,
        "seed": a.seed,
        "generator": "gamebuilder/templates/blender/generate_mesh.py",
        "license": "Generated-by-agent (own work)",
        "params": {"segments": a.segments, "scale": a.scale, "size": a.size,
                   "height": a.height, "bevel": a.bevel, "subsurf": a.subsurf,
                   "uv": a.uv, "tris_budget": a.tris_budget},
        # which colour space each map actually landed in — the exporter's behaviour differs between
        # sRGB and Non-Color, and a normal map run through gamma is a lighting bug you can only see
        "maps": dict(MAP_COLORSPACE),
    }
    print("GB_RESULT " + json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
