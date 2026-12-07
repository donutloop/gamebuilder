"""`blender_cli` — headless 3D asset generation (AGENTS.md §3: `blender -b -P script.py`).

Two lanes, same rationale as the engine side:

* **lane A (this module)** — `blender -b -P generate_mesh.py -- …`, no UI, no viewport,
  deterministic per `--seed`, and every produced file is written into docs/ASSETS.md with
  its generator, seed, triangle count and licence (AGENTS.md §4: provenance is mandatory,
  because "the agent downloaded it from somewhere" is an unshippable asset).
* **lane B** — the official Blender MCP bridge (`blender.org/lab/mcp-server`) against a
  *running* Blender, for live scene surgery. That bridge is served by the app's event
  loop, so it cannot exist in a `-b` pass; the tool reports which lane answered.

Blender is absent on the target node; the guard rails here (memory admission, RLIMIT/cgroup
cap, process-group kill, byte-capped log) are what make it safe to run the moment it is
installed, and the whole lane is exercised against `tests/fakes/blender`.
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
from ..safety import gpu
from ..safety.sandbox import SafetyViolation, WorkspaceJail
from ..safety.watchdog import MemoryWatchdog
from ..core.textures import TextureError
from ..util.procs import ExecSpec, execute
from .base import ToolError, ToolResult, ToolSpec, Unavailable

log = logging.getLogger("gamebuilder.blender")

TEMPLATES = Path(__file__).resolve().parents[1] / "templates" / "blender"
GEN_SCRIPT = TEMPLATES / "generate_mesh.py"
BATCH_SCRIPT = TEMPLATES / "generate_batch.py"

BLENDER_MEM_GIB = 3.0            # bpy + depsgraph peak for prop-scale generation
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")

PRESETS = ("cube", "box", "sphere", "sphere_lowpoly", "cylinder", "cone", "torus", "plane",
           "crystal", "rock", "pillar", "crate", "terrain", "corridor", "wall", "floor",
           "platform", "coin", "spike", "pipe")


def _slug(name: str) -> str:
    s = SAFE_NAME.sub("_", (name or "asset").strip()).strip("._-") or "asset"
    return s[:64]


class BlenderCLI:
    def __init__(self, cfg, caps: Caps, jail: WorkspaceJail, watchdog: MemoryWatchdog,
                 guard: Guard, journal=None, mcp=None):
        self.cfg = cfg
        self.caps = caps
        self.jail = jail
        self.wd = watchdog
        self.guard = guard
        self.journal = journal
        self.mcp = mcp
        self.last_reports: list[dict[str, Any]] = []
        self.runs = 0
        self.fails = 0

    # ------------------------------------------------------------------ misc
    def _binary(self) -> str:
        if not self.caps.have("blender"):
            raise Unavailable("Blender is not installed on this host",
                              hint=self.caps.install_hint("blender") +
                                   "  (or set GB_BLENDER=/path/to/blender)")
        return self.caps.get("blender").path

    def _template(self, name: str) -> Path:
        p = TEMPLATES / name
        if not p.is_file():
            raise Unavailable(f"generator template missing from the install: {p}",
                              hint="reinstall gamebuilder")
        return p

    def _outdir(self, sub: str) -> Path:
        """Asset output always lands in the project, never beside the system temp dirs."""
        rel = Path(sub or "Assets/Generated")
        if rel.is_absolute() or ".." in rel.parts:
            raise SafetyViolation(f"asset output must be a relative path inside the project: {sub}")
        return self.jail.check_write(str(rel))

    def _parse_results(self, text: str) -> tuple[list[dict[str, Any]], str]:
        rows: list[dict[str, Any]] = []
        err = ""
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("GB_RESULT "):
                try:
                    rows.append(json.loads(s[len("GB_RESULT "):]))
                except json.JSONDecodeError:
                    err = f"malformed GB_RESULT line: {s[:160]}"
            elif s.startswith("GB_ERROR:"):
                err = s[len("GB_ERROR:"):].strip()[:600]
            elif s.startswith("GB_SUMMARY "):
                try:
                    summ = json.loads(s[len("GB_SUMMARY "):])
                    for f in summ.get("failures") or []:
                        err = err or str(f.get("error") or f)
                except json.JSONDecodeError:
                    pass
        return rows, err

    def _run(self, argv: list[str], timeout: float, stem: str) -> tuple[Any, list[dict], str]:
        self.guard.require(self.guard.check_blender(argv))
        verdict = self.wd.admission(BLENDER_MEM_GIB, tier="heavy")
        if not verdict.allowed:
            raise_unavailable = ToolError_(
                f"Blender pass refused by the memory watchdog: {verdict.reason}")
            raise raise_unavailable
        log_dir = self.cfg.paths.artifacts_dir / "blender" / "logs"
        # M-GPU: a Cycles bake is the heaviest thing this box does, and it contends with the
        # inference server for the same GB10. One seat, inference drains first, bounded wait.
        seat = gpu.GATE.heavy(
            f"blender:{stem}",
            timeout_s=float(getattr(self.cfg.host, "gpu_wait_s", 45.0)),
            need_quiescence=bool(getattr(self.cfg.host, "gpu_admission", True)))
        with seat as permit:
            if not permit.allowed:
                raise ToolError_(f"Blender pass refused by the GPU gate: {permit.reason}")
            proc = execute(ExecSpec(
                argv=argv, cwd=self.jail.root, timeout_s=timeout,
                mem_max_gib=max(6.0, self.cfg.host.blender_as_cap_gib or 12.0),
                as_cap_gib=self.cfg.host.blender_as_cap_gib,
                cpu_quota_pct=800, nice=10, idle_io=True, strip_display=True,
                log_dir=log_dir, log_stem=stem))
        self.runs += 1
        text = (proc.stdout or "") + "\n" + (proc.stderr or "")
        rows, err = self._parse_results(text)
        if proc.timed_out:
            err = err or f"blender timed out after {timeout:.0f}s (process group killed)"
        if proc.oom_suspected:
            err = err or "blender was cgroup-OOM-killed (host stayed alive); lower segment counts"
        if err:
            self.fails += 1
        return proc, rows, err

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
            script = self._template("generate_mesh.py")
            target_dir = self._outdir(out_dir)
        except (Unavailable, SafetyViolation) as e:
            return ToolResult(False, error=str(e), kind=getattr(e, "kind", "unavailable"),
                              hint=getattr(e, "hint", ""))
        if preset not in PRESETS:
            return ToolResult(False, error=f"unknown preset {preset!r}", kind="bad-arguments",
                              hint="presets: " + ", ".join(PRESETS))
        slug = _slug(name)
        ext = (fmt or "glb").lstrip(".")
        target_dir.mkdir(parents=True, exist_ok=True)
        out = target_dir / f"{slug}.{ext}"

        maps: dict[str, Any] = {}
        forced_uv = False
        if textured:
            try:
                maps = self._maps_for(slug, target_dir, material_kind, texture_size,
                                      palette, int(seed))
            except TextureError as e:
                return ToolResult(False, error=str(e), kind=e.kind, hint=e.hint)
            if not uv:
                uv = True                   # maps without a UV layer sample one texel: a lie
                forced_uv = True
        argv = [binary, "-b", "-P", str(script), "--",
                "--out", str(out), "--preset", preset, "--segments", str(int(segments)),
                "--scale", str(float(scale)), "--size", str(float(size)),
                "--height", str(float(height)), "--bevel", str(float(bevel)),
                "--subsurf", str(int(subsurf)), "--uv", "1" if uv else "0",
                "--color", str(color), "--metallic", str(float(metallic)),
                "--roughness", str(float(roughness)), "--seed", str(int(seed)),
                "--format", ext]
        if tris_budget:
            argv += ["--tris-budget", str(int(tris_budget))]
        if maps:
            argv += ["--texture-basecolor", maps["files"]["basecolor"],
                     "--texture-normal", maps["files"]["normal"],
                     "--texture-orm", maps["files"]["orm"],
                     "--texture-kind", maps["kind"]]

        proc, rows, err = self._run(argv, timeout or self.cfg.blender.timeout_s, f"gen-{slug}")
        if err or not rows:
            return ToolResult(False,
                              content=f"BLENDER GENERATE: FAIL  exit={proc.exit_code} "
                                      f"wall={proc.wall_s:.1f}s\n{err or 'no GB_RESULT emitted'}",
                              error=err or "generator produced no result",
                              kind="blender-generate",
                              hint="Lower --segments/--subsurf, or check the preset name; "
                                   "full log: " + str(proc.stdout_path or ""),
                              data={"log": str(proc.stdout_path or "")})
        row = rows[0]
        produced = Path(row.get("path") or out)
        if not produced.is_file() or produced.stat().st_size == 0:
            return ToolResult(False, error=f"generator claimed success but {produced} is missing/empty",
                              kind="blender-empty-output",
                              hint="Refusing to log an asset that does not exist on disk.")
        self._provenance(row, produced, preset, "generate_mesh.py",
                         f"seed={seed} segs={segments} uv={int(uv)}")
        if maps:
            self._provenance_maps(maps)
        extra = "\n  uv: forced on — a mapped material with no UV layer samples one texel" \
            if forced_uv else ""
        if maps:
            extra += (f"\n  maps: {maps['kind']} {maps['size']}px from {maps['palette_source']} "
                     f"(roughness {maps['roughness_range'][0]:.2f}–{maps['roughness_range'][1]:.2f}, "
                     f"normal Δ{maps['normal_range'][1] - maps['normal_range'][0]:.2f}, "
                     f"mean albedo {maps['mean_basecolor']}, "
                     f"spaces {row.get('maps') or maps.get('colorspace', {})})")
        return ToolResult(True,
                          content=(f"generated {self.jail.rel(produced)} "
                                   f"({row.get('tris', '?')} tris / {row.get('verts', '?')} verts, "
                                   f"{produced.stat().st_size // 1024} KiB, {row.get('blender_version', '')})"
                                   + extra),
                          data={"path": self.jail.rel(produced), "tris": row.get("tris"),
                                "verts": row.get("verts"), "bytes": produced.stat().st_size,
                                "preset": preset, "seed": seed,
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
                # Read through the bible's own accessors, not by reaching for the attribute: the field
                # is whatever the author wrote into the JSON (the 2026-12-06 target kept its background
                # tones beside `palette`, and a model that writes a string there would raise here,
                # inside a colour lane that has no business knowing about look-target shapes).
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
                notes="tileable PBR map; albedo is sRGB, normal/ORM are linear data")

    def generate_many(self, items: list[dict], out_dir: str = "Assets/Generated",
                      common: dict | None = None, timeout: float | None = None) -> ToolResult:
        """Batch N assets into a single Blender process (startup cost paid once)."""
        if not items:
            return ToolResult(False, error="items is empty", kind="bad-arguments")
        if len(items) > 200:
            return ToolResult(False, error="refusing more than 200 assets in one batch",
                              kind="too-large", hint="Split the batch.")
        try:
            binary = self._binary()
            script = self._template("generate_batch.py")
            target_dir = self._outdir(out_dir)
        except (Unavailable, SafetyViolation) as e:
            return ToolResult(False, error=str(e), kind=getattr(e, "kind", "unavailable"),
                              hint=getattr(e, "hint", ""))
        target_dir.mkdir(parents=True, exist_ok=True)
        manifest_dir = self.cfg.paths.artifacts_dir / "blender"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        mpath = manifest_dir / f"manifest-{int(time.time())}.json"
        normalised = []
        batch_maps: dict[str, dict[str, Any]] = {}
        for it in items:
            if not isinstance(it, dict) or not it.get("name"):
                return ToolResult(False, error=f"item needs at least a name: {it!r}",
                                  kind="bad-arguments")
            ext = str(it.get("format") or "glb").lstrip(".")
            clone = dict(it)
            clone["out"] = str(target_dir / f"{_slug(str(it['name']))}.{ext}")
            clone.setdefault("preset", "cube")
            want_maps = bool(clone.get("textured", (common or {}).get("textured", False)))
            if want_maps:
                try:
                    maps = self._maps_for(
                        _slug(str(it["name"])), target_dir,
                        str(clone.get("material_kind") or (common or {}).get("material_kind")
                            or "metal"),
                        int(clone.get("texture_size") or (common or {}).get("texture_size") or 512),
                        clone.get("palette") or (common or {}).get("palette"),
                        int(clone.get("seed") or (common or {}).get("seed") or 1337))
                except TextureError as e:
                    return ToolResult(False, error=f"{it['name']}: {e}", kind=e.kind, hint=e.hint)
                clone["texture_basecolor"] = maps["files"]["basecolor"]
                clone["texture_normal"] = maps["files"]["normal"]
                clone["texture_orm"] = maps["files"]["orm"]
                clone["texture_kind"] = maps["kind"]
                clone["uv"] = "1"
                batch_maps[str(it["name"])] = maps
            normalised.append(clone)
        mpath.write_text(json.dumps({"common": common or {}, "items": normalised}),
                         encoding="utf-8")

        argv = [binary, "-b", "-P", str(script), "--", "--manifest", str(mpath)]
        proc, rows, err = self._run(argv, timeout or self.cfg.blender.timeout_s * 2,
                                    f"batch-{int(time.time())}")
        ok_rows = [r for r in rows if not r.get("error")]
        for row in ok_rows:
            p = Path(row.get("path", ""))
            if p.is_file() and p.stat().st_size > 0:
                self._provenance(row, p, row.get("preset", "?"), "generate_batch.py",
                                 f"seed={row.get('seed')} batch={len(items)}")
                stem = p.stem
                for key, maps in batch_maps.items():
                    if _slug(key) == stem:
                        self._provenance_maps(maps)
                        break
        if not ok_rows:
            return ToolResult(False,
                              content=f"BLENDER BATCH: FAIL 0/{len(items)} exit={proc.exit_code}\n{err}",
                              error=err or "no assets produced", kind="blender-generate")
        failed = len(items) - len(ok_rows)
        return ToolResult(failed == 0,
                          content=(f"BLENDER BATCH: {len(ok_rows)}/{len(items)} assets written\n"
                                   + "\n".join(f"  {Path(r['path']).name}: {r.get('tris')} tris"
                                                for r in ok_rows[:30])
                                   + (f"\n  … {failed} failed: {err}" if failed else "")),
                          data={"ok": len(ok_rows), "failed": failed,
                                "paths": [self.jail.rel(Path(r["path"])) for r in ok_rows]},
                          kind="ok" if failed == 0 else "blender-partial")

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
        kind = "unknown"
        if head[:4] == b"glTF":
            kind = "glb"
        elif head[:5] == b"json" or head[:1] == b"{":
            kind = "gltf"
        elif head[:4] == b"Kayd":
            kind = "fbx"
        elif head[:2] == b"v ":
            kind = "obj"
        else:
            kind = {"binary": "binary"}["binary"]
        rows = [r for r in reversed(self.last_reports) if Path(str(r.get("path", ""))).name == p.name]
        note = rows[0] if rows else None
        return ToolResult(True,
                          content=(f"{self.jail.rel(p)}: {kind}, {size:,} bytes"
                                   + (f", tris={note.get('tris')} verts={note.get('verts')} "
                                      f"seed={note.get('seed')}" if note else
                                      "\n(no in-session generation record — regenerate with "
                                      "blender_cli_generate to get provenance)")),
                          data={"bytes": size, "kind": kind, "record": note})

    def scene_info(self) -> ToolResult:
        """Lane B: ask a *running* Blender over the official MCP bridge."""
        if self.mcp is None:
            return ToolResult(False, error="MCP manager not initialised", kind="mcp-unavailable")
        rows = [r for r in self.mcp.status() if r["domain"] == "blender" and r["connected"]]
        if not rows:
            return ToolResult(False,
                              error="no live Blender MCP session (the addon serves its socket from "
                                    "the running app, so a -b pass cannot expose one)",
                              kind="mcp-unavailable",
                              hint="Start Blender with the MCP addon enabled (under xvfb-run to stay "
                                   "headless), or use the batch lane: blender_cli_generate.")
        try:
            out = self.mcp.call(rows[0]["name"], "get_scene_info", {})
            return ToolResult(bool(out.get("ok")), content=str(out.get("text"))[:4000],
                              data={"server": rows[0]["name"]})
        except Exception as e:                            # noqa: BLE001
            return ToolResult(False, error=f"mcp call failed: {e}", kind="mcp-error")

    def status(self) -> ToolResult:
        info = self.caps.get("blender")
        mcp = [r for r in (self.mcp.status() if self.mcp else [])
               if r["domain"] == "blender"]
        lines = [f"binary: {info.path or 'MISSING'}  version: {info.version or '-'}",
                 f"generator: {GEN_SCRIPT.name} {'ok' if GEN_SCRIPT.is_file() else 'MISSING'}",
                 f"batch runner: {BATCH_SCRIPT.name} {'ok' if BATCH_SCRIPT.is_file() else 'MISSING'}",
                 f"runs: {self.runs} ({self.fails} failed)",
                 f"assets logged to docs/ASSETS.md: "
                 f"{self.journal.asset_count() if self.journal else 0}",
                 f"live MCP session: {', '.join(r['name'] for r in mcp if r['connected']) or 'none'}"]
        if not info.present:
            lines.append(f"note: {info.detail}  -> {self.caps.install_hint('blender')}")
        return ToolResult(info.present, content="\n".join(lines),
                          data={"present": info.present}, kind="" if info.present else "unavailable")

    # ---------------------------------------------------------- provenance
    def _provenance(self, row: dict, produced: Path, preset: str, script: str,
                    notes: str) -> None:
        self.last_reports.append({**row, "path": str(produced)})
        if len(self.last_reports) > 400:
            del self.last_reports[:100]
        if self.journal is None:
            return
        stats = f"{row.get('tris', '?')} tris / {row.get('verts', '?')} verts"
        self.journal.log_asset(
            name=produced.name, path=self.jail.rel(produced), kind="3d-mesh",
            generator=f"blender {row.get('blender_version', '?')} / {script}",
            license_=row.get("license") or "Generated-by-agent (own work)",
            source=f"procedural preset={preset}", stats=stats, notes=notes)


class ToolError_(ToolError):
    """Raised by the runner; ToolRegistry converts it to a structured tool error.

    It used to subclass bare `Exception`, so the registry's `except ToolError` missed it and a
    *refusal* reached the model as `kind=tool-crash` with an internal traceback and a hint saying
    "try a different approach" — losing both the reason (memory floor) and the fix (shrink the
    batch). A guard decision must arrive as a decision, and the circuit breaker must be able to
    count it as one.
    """

    def __init__(self, message: str, hint: str = "", kind: str = "host-memory"):
        super().__init__(message, hint=hint or ("wait for MemAvailable to recover, or shrink the "
                                                "batch (fewer segments/subsurf)"), kind=kind)


def specs(cli: BlenderCLI) -> list[ToolSpec]:
    item_schema = {
        "type": "object", "properties": {
            "name": {"type": "string"},
            "preset": {"type": "string", "enum": list(PRESETS)},
            "format": {"type": "string", "enum": ["glb", "gltf", "fbx", "obj", "stl"]},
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
        ToolSpec("blender_cli_generate",
                 "Generate one parametric 3D asset headlessly (blender -b -P) into the project and "
                 "record its provenance in docs/ASSETS.md. Pass textured=true to get a real PBR "
                 "material: the maps are synthesised from the art bible's palette, bound through the "
                 "right node graph, and embedded in the .glb.",
                 {"type": "object", "properties": {
                     "name": {"type": "string"},
                     "preset": {"type": "string", "enum": list(PRESETS), "default": "cube"},
                     "out_dir": {"type": "string", "default": "Assets/Generated"},
                     "fmt": {"type": "string", "enum": ["glb", "gltf", "fbx", "obj", "stl"],
                             "default": "glb"},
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
                 cli.generate, tier=Tier.HEAVY, category="blender", requires=("blender",),
                 when_to_use="Prefer generate_many for more than one asset (one Blender process)."),
        ToolSpec("blender_cli_generate_many",
                 "Batch-generate up to 200 assets in a SINGLE Blender process. Use this for "
                 "prop sets, tile kits, enemy variants. Set textured=true (in `common` for the "
                 "whole set, or per item) to bind synthesised albedo/normal/ORM maps — the asset "
                 "audit treats factor-only materials as placeholder art, so an untextured set is a "
                 "breach at the AAA bar whatever Blender's exit code said.",
                 {"type": "object", "properties": {
                     "items": {"type": "array", "items": item_schema, "maxItems": 200},
                     "out_dir": {"type": "string", "default": "Assets/Generated"},
                     "common": {"type": "object", "description": "defaults merged into every item"},
                     "timeout": {"type": "number"}},
                  "required": ["items"], "additionalProperties": False},
                 cli.generate_many, tier=Tier.HEAVY, category="blender", requires=("blender",),
                 when_to_use="One call for a whole asset set — Blender startup is expensive."),
        ToolSpec("blender_cli_inspect",
                 "Report an exported asset's format, size and triangle/vertex count.",
                 {"type": "object", "properties": {"path": {"type": "string"}},
                  "required": ["path"], "additionalProperties": False},
                 cli.inspect, tier=Tier.READ, category="blender"),
        ToolSpec("blender_cli_scene_info",
                 "Query a LIVE Blender instance over the official MCP bridge (scene graph, objects).",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 cli.scene_info, tier=Tier.READ, category="blender"),
        ToolSpec("blender_cli_status",
                 "Report Blender availability, generator templates, run counts and provenance state.",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 cli.status, tier=Tier.READ, category="blender"),
    ]
