"""Capability probe — the single source of truth for "is the toolchain here?".

`doctor`, `init`, the agent prompt and every tool's `requires=` gate all read this one
probe, so they can never disagree about whether Unity or Blender exists. On the target
node both are absent, which makes this module load-bearing: the honest answer must
propagate to the model as an actionable string, not as a `FileNotFoundError`.

Version probes are run through the guarded executor, cached, and given a short timeout
— `blender --version` on a cold snap can take seconds, and a capability probe must
never be the thing that wedges a turn.
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from .util.procs import run_simple

UNITY_NAMES = ("unity-editor", "unity", "Unity", "UnityEditor", "unity-editor-bin")
UNITY_DIRS = (
    "/opt/unity/Editor/Unity", "/opt/Unity/Editor/Unity", "/usr/local/unity/Editor/Unity",
    "/opt/unity-hub/*/Editor/Unity", "/Applications/Unity/Unity.app/Contents/MacOS/Unity",
)
BLENDER_NAMES = ("blender", "blender-cli")
BLENDER_DIRS = ("/usr/bin/blender", "/usr/local/bin/blender", "/opt/blender*/blender",
                "{home}/blender*/blender", "{home}/tools/blender/*/blender",
                "{home}/.local/bin/blender", "/snap/bin/blender", "/opt/blender/blender")
#: The probe string lives in `toolchain` so the installer's "did it actually work" check and the
#: capability probe can never disagree about what "blender works" means.


@dataclass
class CapInfo:
    name: str
    present: bool = False
    path: str = ""
    version: str = ""
    detail: str = ""
    install: str = ""                       # how to get it (`gamebuilder init --only <name>`)
    note: str = ""                          # aarch64 reality-check, licensing caveats, etc.
    probed_at: float = 0.0

    def as_dict(self) -> dict[str, str]:
        return {"name": self.name, "present": "yes" if self.present else "no",
                "path": self.path, "version": self.version, "detail": self.detail,
                "note": self.note}


def _first_existing(cands: list[str]) -> str | None:
    for c in cands:
        for exp in sorted(glob.glob(os.path.expanduser(os.path.expandvars(c)))):
            p = Path(exp)
            if p.exists() and (os.access(exp, os.X_OK) or p.is_file()):
                return exp
    return None


def _version_of(argv: list[str], cwd: Path, timeout: float = 25.0) -> str:
    res = run_simple(argv, cwd=cwd, timeout_s=timeout, strip_display=True)
    if not res.ok and not res.stdout.strip():
        return ""
    blob = (res.stdout + "\n" + res.stderr).strip()
    for line in blob.splitlines():
        line = line.strip()
        if line:
            return line[:120]
    return ""


def export_lane(binary: str, workspace: Path, timeout: float = 40.0) -> tuple[bool, str]:
    """Does this blender actually have the exporter the asset pipeline runs on?

    `blender --version` answering is not proof: the Ubuntu arm64 package ships without
    python3-numpy, so every `export_scene.gltf` dies in an import while the process still exits 0.
    The token in stdout is the evidence; the exit code is decoration.
    """
    from .toolchain import EXPORT_PROBE            # one definition, shared with the installer
    res = run_simple([binary, "-b", "--python-expr", EXPORT_PROBE], cwd=workspace,
                     timeout_s=timeout, strip_display=True)
    blob = (res.stdout + "\n" + res.stderr)
    if "GB_EXPORT_LANE_OK" in blob:
        return True, ""
    for line in blob.splitlines():
        if "Error" in line or "error" in line:
            return False, line.strip()[:160]
    return False, (f"no export-lane token in output (exit {res.exit_code}"
                   f"{', timed out' if res.timed_out else ''})")


class Caps:
    """Memoised capability table. `refresh()` is cheap enough to call per command."""

    def __init__(self, cfg, workspace: Path | None = None):
        self.cfg = cfg
        self.workspace = Path(workspace or cfg.paths.workspace)
        self._cache: dict[str, CapInfo] = {}
        self._ttl = 300.0

    # ------------------------------------------------------------------ api
    def have(self, name: str) -> bool:
        return self.get(name).present

    def get(self, name: str) -> CapInfo:
        info = self._cache.get(name)
        if info and (time.time() - info.probed_at) < self._ttl:
            return info
        probe = getattr(self, f"_probe_{name.replace('-', '_').replace('.', '_')}", None)
        if probe is None:
            info = CapInfo(name=name, present=False, detail="unknown capability",
                           probed_at=time.time())
        else:
            info = probe()
            info.probed_at = time.time()
        self._cache[name] = info
        return info

    def refresh(self) -> "Caps":
        self._cache.clear()
        for name in ("godot", "godot-templates", "unity", "blender", "xvfb", "git",
                     "git-lfs", "uv", "inference", "unity-mcp", "blender-mcp"):
            self.get(name)
        return self

    def all(self) -> list[CapInfo]:
        return [self.get(n) for n in ("godot", "godot-templates", "unity", "blender",
                                      "xvfb", "git", "git-lfs", "uv", "inference",
                                      "unity-mcp", "blender-mcp")]

    def install_hint(self, name: str) -> str:
        info = self.get(name)
        if info.install:
            return info.install
        return f"gamebuilder init --only {name}   (then `gamebuilder doctor` to re-check)"

    def missing_for(self, required: list[str]) -> list[str]:
        return [r for r in required if not self.have(r)]

    def summary(self) -> str:
        rows = self.refresh().all()
        return "  ".join(f"{r.name}={'ok' if r.present else 'MISSING'}" for r in rows)

    # --------------------------------------------------------------- probes
    def _probe_godot(self) -> CapInfo:
        """Godot is the primary lane on aarch64: official linux.arm64 builds, real --headless."""
        from .detect import find_godot_binary
        info = CapInfo(name="godot", install="gamebuilder init --only godot")
        configured = getattr(self.cfg.godot, "binary", "") or ""
        path, source = ("", "")
        if configured and Path(configured).expanduser().is_file():
            path, source = str(Path(configured).expanduser()), "config"
        else:
            path, source = find_godot_binary(self.workspace)
        if not path:
            info.detail = ("no Godot 4 binary on PATH, in ~/.local/bin, or within depth 3 of the "
                           "home directory")
            info.note = ("download the official linux.arm64 build, or run "
                         "`gamebuilder init --only godot`; then `GB_GODOT_BIN=/path/to/Godot` is optional")
            return info
        ver = _version_of([path, "--headless", "--version"], self.workspace, 30.0)
        if not ver:
            info.detail = f"binary at {path} did not answer --headless --version"
            info.note = "often a missing libX11/GLES bundle on arm64; check `ldd` on the binary"
            return info
        info.present, info.path, info.version = True, path, ver
        info.detail = f"found via {source}"
        return info

    def _probe_godot_templates(self) -> CapInfo:
        info = CapInfo(name="godot-templates", install="gamebuilder init --only godot-templates")
        roots = [Path(p).expanduser() for p in (
            os.environ.get("GODOT_TEMPLATE_DIR", ""),
            str(Path.home() / ".local/share/godot/export_templates"),
            str(Path.home() / ".godot/export_templates")) if p]
        for r in roots:
            if r.is_dir():
                ver_dirs = [d for d in r.iterdir() if d.is_dir()] if r.exists() else []
                for d in ver_dirs:
                    if any(p.is_file() for p in d.glob("*.tpz")) or any(
                            p.is_file() for p in d.glob("version.*")):
                        info.present = True
                        info.path = str(d)
                        info.version = d.name
                        return info
                info.detail = f"{r} exists but holds no templates"
                return info
        info.detail = "export templates are not installed — no platform build can be produced"
        return info

    def _probe_unity(self) -> CapInfo:
        cfg = self.cfg.unity
        cands: list[str] = []
        if cfg.editor_path:
            cands.append(cfg.editor_path)
        cands += [shutil.which(n) or "" for n in UNITY_NAMES]
        cands += [os.environ.get("UNITY_EDITOR_PATH", "")]
        cands += UNITY_DIRS
        path = _first_existing([c for c in cands if c])
        info = CapInfo(name="unity")      # no `install=` on purpose: `init` cannot install this one
        if not path:
            info.detail = "no Unity Editor binary found on PATH or in the usual install dirs"
            info.note = ("Unity publishes no official Linux **arm64** Editor; on GB10/aarch64 "
                         "use a community arm64 build or Unity 6 ARM preview, then set "
                         "GB_UNITY_EDITOR. Nothing here verifies that lane — there is no Unity "
                         "fake in tests/fakes yet; the Godot lane is the one measured on this box.")
            return info
        ver = _version_of([path, "-version"], self.workspace)
        if not ver:
            # A binary that exists but won't print a version is worse than absent:
            # usually a missing libc++/libgtk dependency on arm64, or a licensing hang.
            info.detail = f"binary at {path} did not respond to -version"
            info.note = "likely missing shared libs on aarch64, or a licensing prompt blocked it"
            return info
        info.present, info.path, info.version = True, path, ver
        if not cfg.serial and not cfg.license_location:
            info.note = ("no serial / .ulf license dir configured — batchmode will fail at "
                         "licensing; set GB_UNITY_SERIAL or GB_UNITY_LICENSE_DIR")
        return info

    def _probe_blender(self) -> CapInfo:
        cfg = self.cfg.blender
        cands = ([cfg.binary] if cfg.binary else []) + \
                [shutil.which(n) or "" for n in BLENDER_NAMES] + \
                [os.environ.get("BLENDER_BIN", "")] + list(BLENDER_DIRS)
        path = _first_existing([c for c in cands if c])
        info = CapInfo(name="blender", install="gamebuilder init --only blender")
        if not path:
            info.detail = "blender not found on PATH"
            info.note = ("blender.org publishes **no** linux-arm64 build (arm64 artefacts are "
                         "macOS .dmg only), so on Spark the lane is Ubuntu's native arm64 "
                         "`blender` + `python3-numpy`; proven here by a real headless "
                         "`blender -b -P templates/blender/generate_mesh.py` GLB export")
            return info
        ver = _version_of([path, "--version"], self.workspace)
        info.present, info.path, info.version = True, path, ver
        m = re.search(r"Blender\s+(\d+\.\d+)", ver)
        if m and int(m.group(1).split(".")[0]) < 3:
            info.note = "pre-3.x: no built-in glTF exporter, use the FBX lane"
            return info
        ok, detail = export_lane(path, self.workspace)
        if not ok:                                    # a blender that cannot export is not an asset lane
            info.note = (f"glTF export lane is broken: {detail} — the Ubuntu build does not "
                         f"declare it; `sudo apt-get install -y python3-numpy`")
        return info

    def _probe_xvfb(self) -> CapInfo:
        run = shutil.which(self.cfg.unity.xvfb_path or "xvfb-run")
        xv = shutil.which("Xvfb")
        info = CapInfo(name="xvfb", present=bool(run and xv),
                       path=run or "", version="Xvfb present" if xv else "Xvfb missing",
                       install="gamebuilder init --only xvfb")
        if not info.present:
            info.detail = "Unity licensing/asset-import paths can need a display even with -nographics"
        return info

    def _probe_git(self) -> CapInfo:
        p = shutil.which("git")
        info = CapInfo(name="git", present=bool(p), path=p or "",
                       install="gamebuilder init --only git")
        if p:
            info.version = _version_of(["git", "--version"], self.workspace, 10.0)
        return info

    def _probe_git_lfs(self) -> CapInfo:
        p = shutil.which("git-lfs")
        info = CapInfo(name="git-lfs", present=False, path=p or "",
                       install="gamebuilder init --only git-lfs")
        if not p:
            info.detail = ("git-lfs not installed — .fbx/.glb/.unitypackage blobs will be "
                           "committed into git history as raw binary and bloat the repo")
            return info
        ver = _version_of(["git", "lfs", "version"], self.workspace, 15.0)
        ok = bool(ver) and "git-lfs" in ver
        info.present, info.version = ok, ver
        if ok and self.workspace:
            attrs = self.workspace / ".gitattributes"
            if not attrs.is_file():
                info.note = "git-lfs present but no .gitattributes yet — `init` writes the Unity filter rules"
        return info

    def _probe_uv(self) -> CapInfo:
        p = shutil.which("uv") or shutil.which("pip3")
        return CapInfo(name="uv", present=bool(p), path=p or "",
                       version="uv (fast resolver)" if p and p.endswith("uv") else "pip3",
                       install="gamebuilder init --only uv")

    def _probe_inference(self) -> CapInfo:
        """The vLLM co-tenant. If this is down the agent literally cannot think."""
        import json
        import urllib.request
        info = CapInfo(name="inference", install="start the vLLM stack from the repo README")
        url = self.cfg.llm.base_url.rstrip("/") + "/models"
        try:
            with urllib.request.urlopen(url, timeout=4) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
        except Exception as exc:
            info.detail = f"{self.cfg.llm.base_url} not answering: {type(exc).__name__}"
            return info
        ids = [m.get("id") for m in (data.get("data") or [])]
        info.present = self.cfg.llm.model in ids
        info.version = ", ".join(str(i) for i in ids[:3])
        if not info.present:
            info.detail = f"serving {ids}, wanted '{self.cfg.llm.model}'"
        return info

    def _mcp_probe(self, domain: str) -> CapInfo:
        from .mcp.client import load_server_specs
        info = CapInfo(name=f"{domain}-mcp",
                       install=f"gamebuilder mcp add {domain} … (see README §MCP)")
        try:
            specs = [s for s in load_server_specs(self.workspace, trusted=True)
                     if s.domain == domain and s.enabled]
        except Exception:
            specs = []
        if not specs:
            info.detail = (f"no '{domain}' MCP server configured; the batch CLI lane is used "
                           f"instead (that is the unattended default)")
            return info
        info.present = True
        info.path = specs[0].command or specs[0].url or ""
        info.version = f"{len(specs)} server(s), transport={specs[0].transport}"
        info.note = ("needs a **live** app: MCP bridges are served by the running Editor/Blender, "
                     "so this lane is unavailable to a `-batchmode`/`-b` pass by design")
        return info

    def _probe_unity_mcp(self) -> CapInfo:
        return self._mcp_probe("unity")

    def _probe_blender_mcp(self) -> CapInfo:
        return self._mcp_probe("blender")
