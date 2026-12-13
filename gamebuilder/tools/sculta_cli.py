"""`sculta_cli` — headless 3D asset generation via sculta (AGENTS.md: the asset lane).

The engine behind this lane is **sculta** (github.com/wrong-nebula/sculta, binary
`forma`): a ~1.7 MB pure-Rust polyhedral modeling engine built for AI agents — the
independent replacement for headless Blender. Measured on this box (DGX Spark,
aarch64, v0.4.6): a beveled, boolean-cut, PBR-material prop exports to a real
`glTF` GLB in **1.8 ms** at **~13 MB** peak RSS, statically linked, zero GPU.

Two lanes, same rationale as the engine side:

* **lane A (this module)** — `forma eval --strict --out x.glb script.forma`, no UI,
  no viewport, deterministic per script (the pipe language has no RNG; the same
  parameters produce the same bytes), and every produced file is written into
  docs/ASSETS.md with its generator, seed, triangle count and licence (AGENTS.md
  §4: provenance is mandatory, because "the agent downloaded it from somewhere" is
  an unshippable asset).
* **lane B** — deleted with Blender. The old lane queried a *running* Blender over
  the official MCP bridge; sculta has no running-app mode to query (its MCP server
  is a separate process this repo does not wire), so `scene_info` is gone rather
  than faked. TODO.md keeps the gap honest.

Why there is **no GPU seat** here, unlike the Blender lane it replaces: the seat
exists because a Cycles bake contends with the inference server for the one GB10.
Sculta never touches the GPU — its renderer is a pure-Rust software rasterizer —
so taking the seat would be a lie about device usage, and `tests/test_gpu.py`'s
"max observed concurrency == 1" is about the *device*, not about CPU work. What
stays is everything else the lane owed the box: memory admission, RLIMIT/cgroup
cap, process-group kill, byte-capped log, and the guard's deny-list scan.

Strict mode is the honesty boundary: `--strict` refuses approximate booleans with
exit 3 and writes no output, so a "successful" export is watertight by the
engine's own measurement, not by this module's optimism.

Textures: sculta's `mat()` is factors only, but `core/assets.py` counts a material
as textured-PBR only when the file's own material block carries the texture
entries. `core/glb_textures.py` binds the synthesised maps into the GLB's JSON
chunk afterwards — the same bytes any exporter would have written, with the colour
spaces baked into the slot (baseColor sRGB, data maps linear) instead of tagged by
hand in a node graph.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from ..caps import Caps
from ..safety.guard import Guard, Tier
from ..safety.sandbox import SafetyViolation, WorkspaceJail
from ..safety.watchdog import MemoryWatchdog
from ..core.textures import TextureError
from ..util.procs import ExecSpec, execute
from .base import ToolError, ToolResult, ToolSpec, Unavailable

log = logging.getLogger("gamebuilder.sculta")

#: Measured peak RSS on this box: 13.5 MB for the whole engine. 0.5 GiB is already
#: generous; the admission ask exists so a box at the memory floor refuses the pass
#: *before* it spawns, not so the number means something about sculta.
SCULTA_MEM_GIB = 0.5
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")

#: The tool's public preset vocabulary — unchanged from the Blender lane so briefs,
#: prompts and the roadmap keep their words. Each maps to the closest sculta pipe
#: expression; where the pipe language has no equivalent (noise-displaced terrain)
#: the mapping is the honest nearest and is *said* in the module docstring below.
PRESETS = ("cube", "box", "sphere", "sphere_lowpoly", "cylinder", "cone", "torus", "plane",
           "crystal", "rock", "pillar", "crate", "terrain", "corridor", "wall", "floor",
           "platform", "coin", "spike", "pipe")

#: Formats the engine actually exports (`.glb`, `.obj`, `.stl`, plus `.3mf`/`.step`
#: this lane does not offer). The Blender lane's `gltf`/`fbx` are refused by name
#: rather than silently re-routed: a format the engine cannot write is a decision.
FORMATS = ("glb", "obj", "stl")


def _slug(name: str) -> str:
    s = SAFE_NAME.sub("_", (name or "asset").strip()).strip("._-") or "asset"
    return s[:64]


def _f(x: Any, default: float = 0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def _num(x: float) -> str:
    """A pipe-language number: never an exponent, never a locale decimal comma."""
    s = f"{x:.6f}".rstrip("0").rstrip(".")
    return s if s not in ("", "-") else "0"


def _color(spec: Any) -> tuple[float, float, float]:
    """`"0.8,0.2,0.1"` → (0.8, 0.2, 0.1), clamped. Unparseable is the default grey, said."""
    parts = [p.strip() for p in str(spec or "").split(",")][:3]
    vals = []
    for i, p in enumerate(parts):
        v = _f(p, 0.8)
        vals.append(min(1.0, max(0.0, v)))
    while len(vals) < 3:
        vals.append(0.8)
    return (vals[0], vals[1], vals[2])


def pipe_expression(preset: str, *, segments: int, size: float, height: float,
                    scale: float) -> str:
    """The preset → pipe-primitive mapping, one definition, quoted in refusals.

    Where the Blender lane could displace a grid with seeded noise (terrain, rock),
    the pipe language has no noise field; the honest nearest is a low-poly solid,
    and the provenance row says which preset produced which expression.
    """
    s = max(0.01, size) * max(0.001, scale)
    h = max(0.01, height) * max(0.001, scale)
    seg = max(3, min(int(segments), 256))
    if preset in ("cube", "box", "crate", "platform"):
        return f"box({_num(s)}, {_num(s)}, {_num(s)})"
    if preset == "sphere":
        return f"sphere({_num(s / 2)}, segs={seg})"
    if preset == "sphere_lowpoly":
        return f"sphere({_num(s / 2)}, segs={max(4, seg // 4)})"
    if preset == "cylinder":
        return f"cyl({_num(s / 2)}, {_num(h)}, segs={seg})"
    if preset == "cone":
        return f"cone({_num(s / 2)}, {_num(s / 40)}, {_num(h)}, segs={seg})"
    if preset == "torus":
        return f"torus({_num(s / 2)}, {_num(max(0.01, s / 8))}, segs={seg})"
    if preset in ("plane", "floor"):
        # The pipe language has no zero-thickness plane; a watertight slab is the
        # honest stand-in (and a flat box is what a floor is, structurally).
        return f"box({_num(s)}, {_num(s)}, {_num(max(0.02, h * 0.1))})"
    if preset == "terrain":
        return f"box({_num(s)}, {_num(s)}, {_num(max(0.05, h * 0.2))})"
    if preset == "corridor":
        return f"box({_num(s)}, {_num(s * 0.2)}, {_num(h)})"
    if preset == "wall":
        return f"box({_num(s * 2)}, {_num(max(0.02, s * 0.15))}, {_num(h)})"
    if preset == "pillar":
        return f"cyl({_num(s / 3)}, {_num(h)}, segs={max(6, seg)})"
    if preset == "coin":
        return f"cyl({_num(s / 2)}, {_num(max(0.01, s / 20))}, segs={max(12, seg)})"
    if preset == "spike":
        return f"cone({_num(s / 3)}, 0, {_num(h)}, segs={max(3, seg // 2)})"
    if preset == "crystal":
        return f"cone({_num(s / 2)}, 0, {_num(h)}, segs={max(4, seg // 2)})"
    if preset == "rock":
        return f"sphere({_num(s / 2)}, segs={max(5, seg // 3)})"
    if preset == "pipe":
        # Sculta has a native hollow-pipe primitive — the one preset the Blender
        # lane faked with a cylinder now gets the real thing.
        return f"pipe({_num(max(0.02, s / 4))}, {_num(max(0.005, s / 8))}, {_num(h)})"
    return f"box({_num(s)}, {_num(s)}, {_num(s)})"


def pipe_script(preset: str, *, name: str, segments: int, size: float, height: float,
                scale: float, bevel: float, subsurf: int, uv: bool,
                color: str, metallic: float, roughness: float) -> str:
    """One deterministic Sculta-Pipe script. Same inputs → same bytes, always."""
    slug = _slug(name)
    expr = pipe_expression(preset, segments=segments, size=size, height=height, scale=scale)
    lines = [f"{slug} = {expr}"]
    if bevel > 0:
        segs = max(1, min(int(segments) // 4, 6))
        lines.append(f'  | bevel("vertical", {_num(bevel)}, segs={segs})')
    if subsurf > 0:
        lines.append(f"  | subsurf(levels={max(1, min(int(subsurf), 3))})")
    if abs(scale - 1.0) > 1e-9:
        lines.append(f"  | scale({_num(scale)}, {_num(scale)}, {_num(scale)})")
    r, g, b = _color(color)
    lines.append(f'  | mat("gb_{preset}", color=({_num(r)}, {_num(g)}, {_num(b)}), '
                 f"metallic={_num(metallic)}, roughness={_num(roughness)})")
    if uv:
        # LSCM unwrap: TEXCOORD_0 in the export, which is what makes a textured
        # material sample more than one texel (core/glb_textures.py refuses without it).
        lines.append("  | unwrap()")
    return "\n".join(lines) + "\n"


class ScultaCLI:
    def __init__(self, cfg, caps: Caps, jail: WorkspaceJail, watchdog: MemoryWatchdog,
                 guard: Guard, journal=None):
        self.cfg = cfg
        self.caps = caps
        self.jail = jail
        self.wd = watchdog
        self.guard = guard
        self.journal = journal
        self.last_reports: list[dict[str, Any]] = []
        self.runs = 0
        self.fails = 0

    # ------------------------------------------------------------------ misc
    def _binary(self) -> str:
        if not self.caps.have("sculta"):
            raise Unavailable("sculta (forma) is not installed on this host",
                              hint=self.caps.install_hint("sculta") +
                                   "  (or set GB_SCULTA=/path/to/forma)")
        return self.caps.get("sculta").path

    def _version(self) -> str:
        info = self.caps.get("sculta")
        return getattr(info, "version", "") or ""

    def _script_dir(self) -> Path:
        d = self.cfg.paths.artifacts_dir / "sculta" / "scripts"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _outdir(self, sub: str) -> Path:
        """Asset output always lands in the project, never beside the system temp dirs."""
        rel = Path(sub or "Assets/Generated")
        if rel.is_absolute() or ".." in rel.parts:
            raise SafetyViolation(f"asset output must be a relative path inside the project: {sub}")
        return self.jail.check_write(str(rel))

    def _parse_obs(self, text: str) -> tuple[dict[str, Any] | None, str]:
        """The `--json` observation is one JSON object on stdout; prose around it is ignored."""
        err = ""
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    return json.loads(s), err
                except json.JSONDecodeError:
                    err = err or f"malformed JSON observation: {s[:160]}"
            elif s.startswith("ERR:"):
                err = err or s[:600]
        return None, err

    def _run(self, argv: list[str], timeout: float, stem: str) -> tuple[Any, dict | None, str]:
        self.guard.require(self.guard.check_sculta(argv))
        verdict = self.wd.admission(SCULTA_MEM_GIB, tier="heavy")
        if not verdict.allowed:
            raise ToolError_(f"sculta pass refused by the memory watchdog: {verdict.reason}")
        log_dir = self.cfg.paths.artifacts_dir / "sculta" / "logs"
        # No GPU seat: sculta is CPU-only and never touches the GB10 (module docstring).
        proc = execute(ExecSpec(
            argv=argv, cwd=self.jail.root, timeout_s=timeout,
            mem_max_gib=max(2.0, self.cfg.host.sculta_as_cap_gib or 4.0),
            as_cap_gib=self.cfg.host.sculta_as_cap_gib,
            cpu_quota_pct=200, nice=10, idle_io=True, strip_display=True,
            log_dir=log_dir, log_stem=stem))
        self.runs += 1
        text = (proc.stdout or "") + "\n" + (proc.stderr or "")
        obs, err = self._parse_obs(text)
        if proc.timed_out:
            err = err or f"sculta timed out after {timeout:.0f}s (process group killed)"
        if proc.oom_suspected:
            err = err or "sculta was cgroup-OOM-killed (host stayed alive)"
        if proc.exit_code == 3:
            err = err or ("strict mode refused an approximate boolean (SCULTA_BOOLEAN_"
                          "APPROXIMATE) — the export was not written; shift the cutting "
                          "tool off the coplanar position or inspect with --no-strict")
        elif proc.exit_code not in (0, None) and not err:
            err = err or f"sculta exited {proc.exit_code}"
        if err:
            self.fails += 1
        return proc, obs, err

    # ----------------------------------------------------------------- api
    def generate(self, name: str, preset: str = "cube", out_dir: str = "Assets/Generated",
                 fmt: str = "glb", segments: int = 16, scale: float = 1.0,
                 size: float = 1.0, height: float = 1.0, bevel: float = 0.0,
                 subsurf: int = 0, uv: bool = True, color: str = "0.8,0.8,0.8",
                 metallic: float = 0.1, roughness: float = 0.6,
                 tris_budget: int = 0, seed: int = 1337,
                 textured: bool = False, material_kind: str = "metal",
                 texture_size: int = 512, palette: Any = None,
                 timeout: float | None = None) -> ToolResult:
        """Generate one parametric mesh headlessly and record its provenance."""
        try:
            binary = self._binary()
            target_dir = self._outdir(out_dir)
        except (Unavailable, SafetyViolation) as e:
            return ToolResult(False, error=str(e), kind=getattr(e, "kind", "unavailable"),
                              hint=getattr(e, "hint", ""))
        if preset not in PRESETS:
            return ToolResult(False, error=f"unknown preset {preset!r}", kind="bad-arguments",
                              hint="presets: " + ", ".join(PRESETS))
        ext = (fmt or "glb").lstrip(".")
        if ext not in FORMATS:
            return ToolResult(False, error=f"sculta cannot export {ext!r}", kind="bad-arguments",
                              hint="sculta exports " + ", ".join(FORMATS) +
                                   " (the Blender lane's gltf/fbx are gone with it)")
        slug = _slug(name)
        target_dir.mkdir(parents=True, exist_ok=True)
        out = target_dir / f"{slug}.{ext}"

        maps: dict[str, Any] = {}
        uv_forced = False
        if textured:
            if ext != "glb":
                return ToolResult(False,
                                  error=f"textured=true needs a .glb (maps are bound into the "
                                        f"GLB's material block; .{ext} has none)",
                                  kind="bad-arguments",
                                  hint="export .glb for textured assets, or drop textured")
            try:
                maps = self._maps_for(slug, target_dir, material_kind, texture_size,
                                      palette, int(seed))
            except TextureError as e:
                return ToolResult(False, error=str(e), kind=e.kind, hint=e.hint)
            if not uv:
                uv = True                   # maps without a UV layer sample one texel: a lie
                uv_forced = True
            else:
                uv_forced = False
        script_text = pipe_script(preset, name=slug, segments=int(segments), size=float(size),
                                  height=float(height), scale=float(scale), bevel=float(bevel),
                                  subsurf=int(subsurf), uv=uv, color=color,
                                  metallic=float(metallic), roughness=float(roughness))
        script_path = self._script_dir() / f"{slug}-{int(seed)}.forma"
        script_path.write_text(script_text, encoding="utf-8")

        argv = [binary, "eval", "--strict", "--no-fs", "--json", "--out", str(out),
                str(script_path)]
        proc, obs, err = self._run(argv, timeout or self.cfg.sculta.timeout_s, f"gen-{slug}")
        if err or obs is None:
            return ToolResult(False,
                              content=f"SCULTA GENERATE: FAIL  exit={proc.exit_code} "
                                      f"wall={proc.wall_s:.1f}s\n{err or 'no JSON observation'}",
                              error=err or "generator produced no observation",
                              kind="sculta-generate",
                              hint="check the preset/parameters (the script is at "
                                   f"{script_path}); full log: {proc.stdout_path or ''}",
                              data={"log": str(proc.stdout_path or ""), "script": str(script_path)})
        if not obs.get("ok"):
            return ToolResult(False, error=f"sculta reported a failed evaluation: "
                                           f"{obs.get('text', '')[:300]}",
                              kind="sculta-generate",
                              hint="strict mode refuses approximate booleans; the script is at "
                                   f"{script_path}")
        if not out.is_file() or out.stat().st_size == 0:
            return ToolResult(False, error=f"generator claimed success but {out} is missing/empty",
                              kind="sculta-empty-output",
                              hint="Refusing to log an asset that does not exist on disk.")
        if ext == "glb" and out.read_bytes()[:4] != b"glTF":
            return ToolResult(False, error=f"{out.name} is not a glTF-Binary file (magic bytes "
                                           f"checked, not the extension)",
                              kind="sculta-empty-output",
                              hint="Refusing to log an asset whose bytes are not what it claims.")

        part = (obs.get("parts") or {}).get(slug) or {}
        tris = int(part.get("tris") or 0)
        verts = int(part.get("verts") or 0)
        # Triangle budget, enforced at build time like the Blender lane did: an agent
        # that cannot see the profiler will happily ship a 2M-tri "placeholder" prop.
        budget_note = ""
        if tris_budget and tris > tris_budget:
            ratio = max(0.02, tris_budget / float(max(1, tris)))
            script_text += f"  | decimate({_num(ratio)})\n"
            script_path.write_text(script_text, encoding="utf-8")
            proc, obs, err = self._run(argv, timeout or self.cfg.sculta.timeout_s,
                                       f"gen-{slug}-dec")
            if err or obs is None or not obs.get("ok"):
                return ToolResult(False,
                                  error=(err or "decimate pass failed") +
                                        f" — mesh exceeds triangle budget ({tris} > "
                                        f"{tris_budget}) and the budgeted re-run did not land",
                                  kind="sculta-budget",
                                  hint=f"lower the budget, the segment count or the preset; "
                                       f"script: {script_path}")
            part = (obs.get("parts") or {}).get(slug) or {}
            tris = int(part.get("tris") or tris)
            verts = int(part.get("verts") or verts)
            budget_note = f", decimated to fit budget {tris_budget}"

        row = {"asset": out.name, "path": str(out), "bytes": out.stat().st_size,
               "format": ext, "preset": preset, "verts": verts, "tris": tris,
               "materials": [f"gb_{preset}"], "sculta_version": self._version(),
               "seed": int(seed), "generator": "gamebuilder/tools/sculta_cli.py",
               "license": "Generated-by-agent (own work)",
               "params": {"segments": segments, "scale": scale, "size": size,
                          "height": height, "bevel": bevel, "subsurf": subsurf,
                          "uv": uv, "tris_budget": tris_budget}}
        inject_note = ""
        if uv_forced:
            inject_note += "\n  uv: forced on (maps without a UV layer sample one texel)"
        if maps:
            try:
                from ..core.glb_textures import GlbTextureError, inject_maps
                rep = inject_maps(out, basecolor=maps["files"]["basecolor"],
                                  orm=maps["files"]["orm"], normal=maps["files"]["normal"])
            except GlbTextureError as e:
                return ToolResult(False, error=f"texture binding failed: {e}", kind=e.kind,
                                  hint=e.hint)
            if rep.problems:
                return ToolResult(False, error="texture maps did not bind: " +
                                               "; ".join(rep.problems),
                                  kind="sculta-texture",
                                  hint="the maps were synthesised but never reached the GLB; "
                                       "the asset would ship as factor-only placeholder art")
            row["maps"] = rep.colorspaces
            self._provenance_maps(maps)
            inject_note += (f"\n  maps: {maps['kind']} {maps['size']}px from "
                           f"{maps['palette_source']} (roughness "
                           f"{maps['roughness_range'][0]:.2f}–{maps['roughness_range'][1]:.2f}, "
                           f"normal Δ{maps['normal_range'][1] - maps['normal_range'][0]:.2f}, "
                           f"mean albedo {maps['mean_basecolor']}, {rep.summary()})")
        self._provenance(row, out, preset, f"seed={seed} segs={segments} uv={int(uv)}"
                        + budget_note)
        return ToolResult(True,
                          content=(f"generated {self.jail.rel(out)} "
                                   f"({tris} tris / {verts} verts, "
                                   f"{out.stat().st_size // 1024} KiB, sculta {self._version()}"
                                   f"{budget_note})" + inject_note),
                          data={"path": self.jail.rel(out), "tris": tris, "verts": verts,
                                "bytes": out.stat().st_size, "preset": preset, "seed": seed,
                                "maps": maps.get("files", {}), "map_kind": maps.get("kind", ""),
                                "map_size": maps.get("size", 0),
                                "map_colorspace": row.get("maps") or {}},
                          kind="ok", meta={"row": row})

    # ------------------------------------------------------------------ maps
    def _palette(self, palette: Any) -> tuple[list[str], str]:
        """Colours to texture with, and *where they came from* — printed, not assumed.

        Falls back to the shipped look-target defaults rather than refusing, because the artist often
        runs before the designer has saved a bible; what it must never do is invent a palette in this
        file, which is how every generated game ends up the same grey-blue.
        """
        if isinstance(palette, str):
            cols = [c.strip() for c in palette.split(",") if c.strip()]
        elif isinstance(palette, (list, tuple)):
            cols = [str(c).strip() for c in palette if str(c).strip()]
        else:
            cols = []
        if cols:
            return cols, "given palette"
        ws = Path(getattr(self.cfg.paths, "workspace", ".")).expanduser()
        try:
            from ..core.art_direction import ArtBible, BibleStore
            bible = BibleStore(ws).load()
            if bible is not None and bible.entries("palette"):
                return list(bible.entries("palette")), f"art bible ({bible.title or 'untitled'})"
            return list(ArtBible().entries("palette")), "art bible defaults (no target saved yet)"
        except Exception:                                       # noqa: BLE001 - keep the lane alive
            return ["#8a8f98", "#3b4252", "#e5e9f0"], "fallback grey (no art bible readable)"

    def _maps_for(self, slug: str, target_dir: Path, kind: str, size: int,
                  palette: Any, seed: int) -> dict[str, Any]:
        from ..core.textures import KINDS, TextureError, maps_for
        if kind and kind.strip().lower() not in KINDS:
            raise TextureError("bad-kind", f"unknown material kind {kind!r}",
                               hint="kinds: " + ", ".join(sorted(KINDS)))
        cols, source = self._palette(palette)
        out = target_dir / "textures"
        if not self.jail.contains(out):
            raise TextureError("sandbox", f"texture dir {out} is outside the workspace",
                               hint="keep out_dir inside the project")
        maps = maps_for(name=slug, out_dir=out, kind=(kind or "metal").strip().lower(),
                        size=int(size), palette=cols, seed=seed)
        maps["palette_source"] = source
        maps["palette"] = cols
        return maps

    def _provenance_maps(self, maps: dict[str, Any]) -> None:
        """Textures are assets too — the audit counts them and the provenance gate asks for each one."""
        if self.journal is None:
            return
        for key, path in sorted((maps.get("files") or {}).items()):
            p = Path(path)
            if not p.is_file():
                continue
            self.journal.log_asset(
                name=p.name, path=self.jail.rel(p), kind=f"texture-{key}",
                generator=f"gamebuilder/core/textures.py ({maps.get('kind')} {maps.get('size')}px)",
                source=f"procedural seed={maps.get('seed')} palette={','.join(maps.get('palette', [])[:4])}",
                stats=f"{maps.get('size')}x{maps.get('size')}, "
                      f"roughness {maps.get('roughness_range')}, mean {maps.get('mean_basecolor')}",
                notes="tileable PBR map; bound into the GLB by core/glb_textures.py — "
                      "baseColor is sRGB, ORM/normal are linear data by glTF spec")

    def generate_many(self, items: list[dict], out_dir: str = "Assets/Generated",
                      common: dict | None = None, timeout: float | None = None) -> ToolResult:
        """Generate up to 200 assets.

        The Blender lane needed a batch script because one `blender -b` process cost
        seconds to start; sculta evaluates in milliseconds, so this is a loop with
        per-item error collection — same tool surface, no manifest, no shared state
        between items (one item's failure cannot take the batch down).
        """
        if not items:
            return ToolResult(False, error="items is empty", kind="bad-arguments")
        if len(items) > 200:
            return ToolResult(False, error="refusing more than 200 assets in one batch",
                              kind="too-large", hint="Split the batch.")
        try:
            self._binary()
            target_dir = self._outdir(out_dir)
        except (Unavailable, SafetyViolation) as e:
            return ToolResult(False, error=str(e), kind=getattr(e, "kind", "unavailable"),
                              hint=getattr(e, "hint", ""))
        target_dir.mkdir(parents=True, exist_ok=True)
        ok_rows: list[dict] = []
        errors: list[str] = []
        for it in items:
            if not isinstance(it, dict) or not it.get("name"):
                errors.append(f"item needs at least a name: {it!r}")
                continue
            params = dict(common or {})
            params.update({k: v for k, v in it.items() if k != "name"})
            params["out_dir"] = out_dir
            # `format` is the alias `generate()` never had: carry it onto `fmt` rather than letting
            # the TypeError surface as a refusal of a key the batch schema used to advertise.
            if "format" in params:
                params.setdefault("fmt", params.pop("format"))
            res = self.generate(str(it["name"]), **params)
            if res.ok:
                row = (res.meta or {}).get("row") or {}
                ok_rows.append(row)
            else:
                errors.append(f"{it['name']}: {res.error or res.content[:160]}")
        if not ok_rows:
            return ToolResult(False,
                              content=f"SCULTA BATCH: FAIL 0/{len(items)}\n" + "\n".join(errors[:20]),
                              error=errors[0] if errors else "no assets produced",
                              kind="sculta-generate")
        failed = len(items) - len(ok_rows)
        return ToolResult(failed == 0,
                          content=(f"SCULTA BATCH: {len(ok_rows)}/{len(items)} assets written\n"
                                   + "\n".join(f"  {Path(str(r.get('path'))).name}: {r.get('tris')} tris"
                                                for r in ok_rows[:30])
                                   + (f"\n  … {failed} failed: {errors[0]}" if failed else "")),
                          data={"ok": len(ok_rows), "failed": failed,
                                "paths": [self.jail.rel(Path(str(r["path"]))) for r in ok_rows
                                          if r.get("path")]},
                          kind="ok" if failed == 0 else "sculta-partial")

    def inspect(self, path: str) -> ToolResult:
        """Report what an exported mesh actually costs (the tri budget an agent should respect)."""
        try:
            p = self.jail.check_read(path)
        except SafetyViolation as e:
            return ToolResult(False, error=str(e), kind="sandbox")
        if not p.is_file():
            return ToolResult(False, error=f"no such asset: {self.jail.rel(p)}", kind="not-found")
        head = p.read_bytes()[:12]
        size = p.stat().st_size
        if head[:4] == b"glTF":
            kind = "glb"
        elif head[:5] == b"json" or head[:1] == b"{":
            kind = "gltf"
        elif head[:4] == b"Kayd":
            kind = "fbx"
        elif head[:2] == b"v ":
            kind = "obj"
        elif head[:5] == b"solid":
            kind = "stl"
        else:
            kind = "unknown"
        rows = [r for r in reversed(self.last_reports) if Path(str(r.get("path", ""))).name == p.name]
        note = rows[0] if rows else None
        return ToolResult(True,
                          content=(f"{self.jail.rel(p)}: {kind}, {size:,} bytes"
                                   + (f", tris={note.get('tris')} verts={note.get('verts')} "
                                      f"seed={note.get('seed')}" if note else
                                      "\n(no in-session generation record — regenerate with "
                                      "sculta_generate to get provenance)")),
                          data={"bytes": size, "kind": kind, "record": note})

    def status(self) -> ToolResult:
        info = self.caps.get("sculta")
        lines = [f"binary: {info.path or 'MISSING'}  version: {info.version or '-'}",
                 f"runs: {self.runs} ({self.fails} failed)",
                 f"assets logged to docs/ASSETS.md: "
                 f"{self.journal.asset_count() if self.journal else 0}",
                 "engine: sculta (pure-Rust, CPU-only — no GPU seat, no viewport)"]
        if not info.present:
            lines.append(f"note: {info.detail}  -> {self.caps.install_hint('sculta')}")
        return ToolResult(info.present, content="\n".join(lines),
                          data={"present": info.present}, kind="" if info.present else "unavailable")

    # ---------------------------------------------------------- provenance
    def _provenance(self, row: dict, produced: Path, preset: str, notes: str) -> None:
        self.last_reports.append({**row, "path": str(produced)})
        if len(self.last_reports) > 400:
            del self.last_reports[:100]
        if self.journal is None:
            return
        stats = f"{row.get('tris', '?')} tris / {row.get('verts', '?')} verts"
        self.journal.log_asset(
            name=produced.name, path=self.jail.rel(produced), kind="3d-mesh",
            generator=f"sculta {row.get('sculta_version', '?')} / {row.get('generator', 'sculta_cli.py')}",
            license_=row.get("license") or "Generated-by-agent (own work)",
            source=f"procedural preset={preset}", stats=stats, notes=notes)


class ToolError_(ToolError):
    """Raised by the runner; ToolRegistry converts it to a structured tool error.

    It must subclass `ToolError`, not bare `Exception`: the registry's `except
    ToolError` turns it into a `ToolResult` the model can act on, and a *refusal*
    (memory floor) that arrives as `kind=tool-crash` loses both the reason and the
    fix. A guard decision must arrive as a decision.
    """

    def __init__(self, message: str, hint: str = "", kind: str = "host-memory"):
        super().__init__(message, hint=hint or ("wait for MemAvailable to recover, or shrink the "
                                                "batch (fewer segments/subsurf)"), kind=kind)


def specs(cli: ScultaCLI) -> list[ToolSpec]:
    item_schema = {
        "type": "object", "properties": {
            "name": {"type": "string"},
            "preset": {"type": "string", "enum": list(PRESETS)},
            # `fmt`, not `format`: the single `sculta_generate` tool spells it `fmt` (and `generate()`
            # takes `fmt`), so a batch item that said `format` was a schema the handler could not
            # honour — the model followed the schema, `generate(**params)` raised TypeError, and the
            # batch died with "unexpected keyword argument 'format'" on a key the schema itself
            # advertised (measured on `snake_13122026`, twice in one session). `generate_many`
            # still accepts `format` as an alias so an older habit is carried, not refused.
            "fmt": {"type": "string", "enum": list(FORMATS)},
            "segments": {"type": "integer"}, "scale": {"type": "number"},
            "size": {"type": "number"}, "height": {"type": "number"},
            "bevel": {"type": "number"}, "subsurf": {"type": "integer"},
            "uv": {"type": "boolean"}, "color": {"type": "string"},
            "metallic": {"type": "number"}, "roughness": {"type": "number"},
            "tris_budget": {"type": "integer"}, "seed": {"type": "integer"},
            "textured": {"type": "boolean"},
            "material_kind": {"type": "string",
                              "enum": ["metal", "panel", "rust", "stone", "rock", "circuit",
                                       "energy", "cloth"]},
            "texture_size": {"type": "integer"},
            "palette": {"type": "array", "items": {"type": "string"}}},
        "required": ["name"], "additionalProperties": False}
    return [
        ToolSpec("sculta_generate",
                 "Generate one parametric 3D asset headlessly (sculta/forma eval --strict) into "
                 "the project and record its provenance in docs/ASSETS.md. Pass textured=true to "
                 "get a real PBR material: the maps are synthesised from the art bible's palette "
                 "and bound into the .glb's material block (baseColor sRGB, ORM/normal linear).",
                 {"type": "object", "properties": {
                     "name": {"type": "string"},
                     "preset": {"type": "string", "enum": list(PRESETS), "default": "cube"},
                     "out_dir": {"type": "string", "default": "Assets/Generated"},
                     "fmt": {"type": "string", "enum": list(FORMATS), "default": "glb"},
                     "segments": {"type": "integer", "default": 16},
                     "scale": {"type": "number", "default": 1.0},
                     "size": {"type": "number", "default": 1.0},
                     "height": {"type": "number", "default": 1.0},
                     "bevel": {"type": "number", "default": 0.0},
                     "subsurf": {"type": "integer", "default": 0},
                     "uv": {"type": "boolean", "default": True},
                     "color": {"type": "string", "default": "0.8,0.8,0.8"},
                     "metallic": {"type": "number", "default": 0.1},
                     "roughness": {"type": "number", "default": 0.6},
                     "tris_budget": {"type": "integer", "default": 0,
                                     "description": "decimate to stay under this triangle count"},
                     "seed": {"type": "integer", "default": 1337},
                     "textured": {"type": "boolean", "default": False,
                                  "description": "synthesise and bind albedo/normal/ORM maps; "
                                                 "without this the material is factors only, which "
                                                 "the asset audit counts as placeholder art"},
                     "material_kind": {"type": "string", "default": "metal",
                                       "enum": ["metal", "panel", "rust", "stone", "rock",
                                                "circuit", "energy", "cloth"]},
                     "texture_size": {"type": "integer", "default": 512,
                                      "description": "power of two, 64–2048; big maps are megapixels "
                                                     "the budget will bill you for"},
                     "palette": {"type": "array", "items": {"type": "string"},
                                 "description": "#rrggbb colours to texture with; empty uses the "
                                                "art bible's palette"},
                     "timeout": {"type": "number"}},
                  "required": ["name"], "additionalProperties": False},
                 cli.generate, tier=Tier.HEAVY, category="sculta", requires=("sculta",),
                 when_to_use="Prefer generate_many for more than one asset."),
        ToolSpec("sculta_generate_many",
                 "Generate up to 200 assets in one call. Use this for prop sets, tile kits, enemy "
                 "variants. Set textured=true (in `common` for the whole set, or per item) to bind "
                 "synthesised albedo/normal/ORM maps — the asset audit treats factor-only materials "
                 "as placeholder art, so an untextured set is a breach at the AAA bar whatever the "
                 "engine's exit code said.",
                 {"type": "object", "properties": {
                     "items": {"type": "array", "items": item_schema, "maxItems": 200},
                     "out_dir": {"type": "string", "default": "Assets/Generated"},
                     "common": {"type": "object", "description": "defaults merged into every item"},
                     "timeout": {"type": "number"}},
                  "required": ["items"], "additionalProperties": False},
                 cli.generate_many, tier=Tier.HEAVY, category="sculta", requires=("sculta",),
                 when_to_use="One call for a whole asset set."),
        ToolSpec("sculta_inspect",
                 "Report an exported asset's format, size and triangle/vertex count.",
                 {"type": "object", "properties": {"path": {"type": "string"}},
                  "required": ["path"], "additionalProperties": False},
                 cli.inspect, tier=Tier.READ, category="sculta"),
        ToolSpec("sculta_status",
                 "Report sculta availability, run counts and provenance state.",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 cli.status, tier=Tier.READ, category="sculta"),
    ]
