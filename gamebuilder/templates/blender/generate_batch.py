"""Headless batch asset generation: N meshes, ONE Blender process.

Blender costs a second or two of startup each time it is invoked, so asking the agent to
call `blender -b` once per prop turns a 20-asset milestone into a minute of pure process
churn. This runner takes a JSON manifest and produces every asset in a single process,
emitting one `GB_RESULT` per asset — the same batching principle AGENTS.md applies to
the batch-then-inspect discipline, applied to the DCC side.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))


def load_generator():
    spec = importlib.util.spec_from_file_location(
        "gb_generate_mesh", os.path.join(HERE, "generate_mesh.py"))
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load generate_mesh.py next to this script")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["gb_generate_mesh"] = mod
    spec.loader.exec_module(mod)
    return mod


def parse_args() -> argparse.Namespace:
    argv = sys.argv
    argv = argv[argv.index("--") + 1:] if "--" in argv else argv[1:]
    ap = argparse.ArgumentParser(prog="generate_batch.py", add_help=False)
    ap.add_argument("--manifest", required=True)
    a = ap.parse_args(argv)
    if not os.path.isfile(a.manifest):
        print(f"GB_ERROR: manifest not found: {a.manifest}", file=sys.stderr)
        sys.exit(2)
    with open(a.manifest, "r", encoding="utf-8") as fh:
        a.data = json.load(fh)
    return a


def defaults(item: dict, common: dict) -> argparse.Namespace:
    merged = {**common, **item}
    return argparse.Namespace(
        out=merged["out"], preset=merged.get("preset", "cube"),
        segments=int(merged.get("segments", 16)), rings=int(merged.get("rings", 8)),
        scale=float(merged.get("scale", 1.0)), size=float(merged.get("size", 1.0)),
        height=float(merged.get("height", 1.0)), bevel=float(merged.get("bevel", 0.0)),
        subsurf=int(merged.get("subsurf", 0)), solidify=float(merged.get("solidify", 0.0)),
        uv=str(merged.get("uv", "1")), smooth=str(merged.get("smooth", "1")),
        material=merged.get("material", ""), color=str(merged.get("color", "0.8,0.8,0.8")),
        metallic=float(merged.get("metallic", 0.1)), roughness=float(merged.get("roughness", 0.6)),
        format=merged.get("format", ""), seed=int(merged.get("seed", 1337)),
        tris_budget=int(merged.get("tris_budget", 0) or 0),
        flat=str(merged.get("flat_shade", "0")), name=merged.get("name", ""),
        texture_basecolor=merged.get("texture_basecolor", ""),
        texture_normal=merged.get("texture_normal", ""),
        texture_orm=merged.get("texture_orm", ""),
        texture_kind=merged.get("texture_kind", ""))


def main() -> int:
    a = parse_args()
    try:
        import bpy                                   # noqa: F401
    except ImportError:
        print("GB_ERROR: run inside `blender -b -P generate_batch.py -- --manifest …`",
              file=sys.stderr)
        return 2

    gen = load_generator()
    common = a.data.get("common", {})
    items = a.data.get("items", [])
    ok = 0
    failures = []
    for idx, item in enumerate(items):
        ns = defaults(item, common)
        try:
            obj, verts, tris = gen.build(ns)
            out = gen.export(ns, obj)
            print("GB_RESULT " + json.dumps({
                "asset": os.path.basename(out), "path": out, "bytes": os.path.getsize(out),
                "format": ns.format or os.path.splitext(out)[1].lstrip("."),
                "preset": ns.preset, "verts": verts, "tris": tris,
                "blender_version": __import__("bpy").app.version_string,
                "seed": ns.seed, "index": idx, "maps": getattr(gen, "MAP_COLORSPACE", {}),
                "generator": "gamebuilder/templates/blender/generate_batch.py",
                "license": "Generated-by-agent (own work)",
            }, separators=(",", ":")))
            ok += 1
        except SystemExit:                            # gen.fail() calls sys.exit
            failures.append({"item": ns.out, "error": "generator called fail()"})
            print("GB_RESULT " + json.dumps({"asset": os.path.basename(ns.out),
                                             "path": ns.out, "error": "failed",
                                             "index": idx}))
        except Exception as exc:                       # noqa: BLE001 - keep the batch alive
            failures.append({"item": ns.out, "error": f"{type(exc).__name__}: {exc}"})
            print("GB_RESULT " + json.dumps({"asset": os.path.basename(ns.out),
                                             "path": ns.out, "error": str(exc),
                                             "index": idx}))
    print("GB_SUMMARY " + json.dumps({"requested": len(items), "ok": ok,
                                      "failed": len(failures), "failures": failures}))
    return 0 if ok == len(items) and items else 1


if __name__ == "__main__":
    sys.exit(main())
