"""Zero-config engine + project autodetection.

The product promise is `pip install gamebuilder`, cd into a game folder, type
`gamebuilder`, and be productive — no YAML, no env vars, no flags. This module is what
makes that true: it looks at the tree, decides which engine lanes are real, finds the
binaries, and hands the rest of the harness a single resolved picture.

It is deliberately conservative: a folder containing `project.godot` anywhere is a Godot
project; `Assets/` **plus** `ProjectSettings/` is Unity (one without the other is a
half-checked-in repo, which we report rather than guess about).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class EngineProfile:
    engine: str                          # godot | unity
    project_root: Path
    confidence: float
    binary: str = ""
    binary_source: str = ""              # path | env | probe
    version: str = ""
    entry: str = ""                      # main scene / startup path
    notes: list[str] = field(default_factory=list)
    test_dir: str = ""
    asset_dir: str = ""


@dataclass
class DetectedWorkspace:
    root: Path
    engines: list[EngineProfile] = field(default_factory=list)
    is_git_repo: bool = False
    has_docs: bool = False
    brief_hint: str = ""

    def has(self, engine: str) -> bool:
        return any(e.engine == engine for e in self.engines)

    def primary(self) -> EngineProfile | None:
        return max(self.engines, key=lambda e: e.confidence) if self.engines else None

    def summary(self) -> str:
        if not self.engines:
            return f"{self.root} — no engine project detected"
        p = self.primary()
        return (f"{self.root} — {p.engine} project at {p.project_root} "
                f"({p.confidence:.0%}) bin={p.binary or 'MISSING'} {p.version}")


_UNITY_MARKERS = ("ProjectSettings", "Assets")
_SKIP = {".git", "node_modules", "Library", "Temp", "obj", "bin", "Logs", "UserSettings",
         ".godot", "__pycache__", ".venv", "Build", "Builds", ".gamebuilder", "Records"}


def _looks_like_godot(d: Path) -> bool:
    return (d / "project.godot").is_file()


def _looks_like_unity(d: Path) -> bool:
    return all((d / m).is_dir() for m in _UNITY_MARKERS)


def find_godot_projects(root: Path, max_depth: int = 3) -> list[Path]:
    """Locate `project.godot` without walking the whole disk."""
    out: list[Path] = []
    root = root.resolve()
    for dirp, dirnames, filenames in os.walk(root):
        p = Path(dirp)
        try:
            depth = len(p.relative_to(root).parts)
        except ValueError:
            continue
        if depth > max_depth:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d not in _SKIP and not d.startswith(".")]
        if "project.godot" in filenames:
            out.append(p)
            dirnames[:] = []                      # one project per subtree
    return sorted(out)


def find_unity_projects(root: Path, max_depth: int = 3) -> list[Path]:
    out: list[Path] = []
    root = root.resolve()
    for dirp, dirnames, filenames in os.walk(root):
        p = Path(dirp)
        try:
            depth = len(p.relative_to(root).parts)
        except ValueError:
            continue
        if depth > max_depth:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d not in _SKIP and not d.startswith(".")]
        if all(m in dirnames for m in _UNITY_MARKERS):
            out.append(p)
            dirnames[:] = []
    return sorted(out)


def find_godot_binary(workspace: Path) -> tuple[str, str]:
    """Zero-config Godot discovery: PATH, common dirs, then a bounded home sweep.

    Bounded on purpose — on this box the real binary lives two directories under
    `~/Workspace/Playground/…`, and a naive `which godot` would miss it while an
    unbounded `find ~` would burn minutes and RAM on a 3.7 TB volume.
    """
    for env in ("GODOT_BIN", "GODOT_PATH", "GODOT"):
        v = os.environ.get(env)
        if v and Path(v).expanduser().is_file():
            return str(Path(v).expanduser()), "env"
    for name in ("godot", "godot4", "godot-headless", "Godot"):
        w = shutil.which(name)
        if w:
            return w, "path"
    home = Path.home()
    quick = [home / ".local/bin/godot", home / "bin/godot", Path("/usr/local/bin/godot"),
             Path("/opt/godot/godot"), Path("/usr/local/share/godot/godot")]
    for c in quick:
        if c.is_file() and os.access(c, os.X_OK):
            return str(c), "probe"
    # Bounded sweep: depth 3, 4 s wall budget, newest match wins.
    try:
        r = subprocess.run(
            ["find", str(home), "-maxdepth", "3", "-type", "f",
             "(", "-name", "Godot_v*linux*", "-o", "-name", "godot", ")"],
            capture_output=True, text=True, timeout=4)
        cands = [Path(l.strip()) for l in r.stdout.splitlines()
                 if l.strip() and os.access(l.strip(), os.X_OK)]
        # Prefer the highest version string; ties broken by mtime.
        cands.sort(key=lambda p: (p.name, p.stat().st_mtime if p.exists() else 0), reverse=True)
        if cands:
            return str(cands[0]), "home-sweep"
    except Exception:
        pass
    return "", ""


def read_godot_main_scene(proj: Path) -> str:
    try:
        for line in (proj / "project.godot").read_text(encoding="utf-8",
                                                       errors="replace").splitlines():
            s = line.strip()
            if s.startswith("run/main_scene="):
                return s.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return ""


def detect(workspace: Path) -> DetectedWorkspace:
    ws = Path(workspace).expanduser().resolve()
    dw = DetectedWorkspace(root=ws, is_git_repo=(ws / ".git").exists(),
                           has_docs=(ws / "docs").is_dir())
    if not ws.is_dir():
        return dw

    for proj in find_godot_projects(ws):
        binary, source = find_godot_binary(ws)
        notes: list[str] = []
        if proj != ws:
            notes.append(f"project is in a subdirectory ({proj.relative_to(ws)})")
        if not (proj / ".godot").is_dir():
            notes.append("never imported yet — the first validate pass will run --import")
        tests = next((proj / c for c in ("tests", "test", "Tests") if (proj / c).is_dir()), "")
        dw.engines.append(EngineProfile(
            engine="godot", project_root=proj,
            confidence=0.95 if _looks_like_godot(proj) else 0.5,
            binary=binary, binary_source=source,
            entry=read_godot_main_scene(proj), notes=notes,
            test_dir=str(tests) if tests else "",
            asset_dir=str(next((proj / c for c in ("assets", "Assets") if (proj / c).is_dir()), ""))))

    for proj in find_unity_projects(ws):
        dw.engines.append(EngineProfile(
            engine="unity", project_root=proj, confidence=0.9,
            notes=["Unity has no official Linux arm64 Editor — verify before relying on this lane"],
            asset_dir=str(proj / "Assets")))

    if not dw.engines and (ws / "docs").is_dir():
        dw.brief_hint = "docs/ present — resuming an existing gamebuilder project"
    return dw
