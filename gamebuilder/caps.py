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
import hashlib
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
#: How long a cached "I reached the open asset library" stamp counts as evidence. The library is a
#: network service with no install step, so this row is a claim about *someone else's* uptime; past
#: the window it says "probe it again" rather than "installed", exactly as a frame review expires.
LIBRARY_STAMP_MAX_AGE_S = 14 * 86400.0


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


#: A version probe boots the binary. On this box `godot --headless --version` costs about a
#: second of real engine start-up, and a fresh `Caps` per command (or per test) used to pay it
#: every time — 58 godot boots to learn the same string. Memoised on the *binary's identity*
#: (resolved path, size, mtime), not on elapsed time: reinstalling an engine changes the file, so
#: the next probe is a fresh one, and a long-running factory loop never re-asks.
_VERSION_MEMO: dict[tuple, str] = {}
#: Failures are never memoised: "the binary did not answer" is a verdict worth re-checking after
#: a blip, and freezing it would keep a healthy box looking broken until someone restarted it.
_MEMO_MAX = 128


def reset_probe_memo() -> None:
    """Forget every memoised probe. The installer calls it after putting a new binary down, and
    so do the tests that need to watch a probe actually run."""
    _VERSION_MEMO.clear()


#: How much of the binary gets hashed into its identity. The whole file would be honest and slow
#: (godot is ~150 MB); the head is what differs between two builds of anything, and between a
#: fake binary and the broken one a test writes over it in the same second.
_IDENTITY_HEAD = 1 << 16


def _env_key() -> str:
    """A digest of the environment the probe would actually run under.

    The answer a binary gives is a function of more than its bytes: the fake blender in
    `tests/test_toolchain.py` answers the export probe green, and the same binary with
    `GB_FAKE_BLENDER_NO_NUMPY=1` answers it red — an identity that ignored the environment replayed
    the green verdict and the model was told the asset lane works. Within one process the
    environment barely moves, so the memo still hits; when it does move, the memo is wrong not to.
    """
    blob = "\x1f".join(f"{k}={v}" for k, v in sorted(os.environ.items()))
    return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()[:16]


def _probe_identity(argv: list[str], cwd: Path, share_across_workspaces: bool) -> tuple:
    """Identity, not age: a memo keyed on time hides a changed binary, and a memo keyed on the
    path alone hid a *replaced* one — a test wrote a failing blender over the passing one within
    the same second at the same size, and the probe happily replayed the green answer.

    So: real path, size, `st_mtime_ns` and a hash of the head of the file. A real install changes
    all four; a re-run of the same binary changes none and costs one cached 64 KiB read."""
    target = str(argv[0])
    resolved = target if ("/" in target or os.path.isabs(target)) else (shutil.which(target) or target)
    try:
        st = os.stat(resolved)
        head = b""
        with open(resolved, "rb") as fh:
            head = fh.read(_IDENTITY_HEAD)
        ident = (str(os.path.realpath(resolved)), st.st_size, st.st_mtime_ns,
                 hashlib.sha256(head).hexdigest()[:16])
    except OSError:
        ident = (resolved, "unstatable")
    return (tuple(argv), ident, _env_key(), None if share_across_workspaces else str(Path(cwd)))


def _version_of(argv: list[str], cwd: Path, timeout: float = 25.0, *,
                share_across_workspaces: bool = False) -> str:
    key = _probe_identity(argv, cwd, share_across_workspaces)
    hit = _VERSION_MEMO.get(key)
    if hit is not None:
        return hit
    res = run_simple(argv, cwd=cwd, timeout_s=timeout, strip_display=True)
    if not res.ok and not res.stdout.strip():
        return ""
    blob = (res.stdout + "\n" + res.stderr).strip()
    for line in blob.splitlines():
        line = line.strip()
        if line:
            out = line[:120]
            if len(_VERSION_MEMO) >= _MEMO_MAX:       # a bounded memo, not a leak
                _VERSION_MEMO.pop(next(iter(_VERSION_MEMO)))
            _VERSION_MEMO[key] = out
            return out
    return ""


def export_lane(binary: str, workspace: Path, timeout: float = 40.0) -> tuple[bool, str]:
    """Does this blender actually have the exporter the asset pipeline runs on?

    `blender --version` answering is not proof: the Ubuntu arm64 package ships without
    python3-numpy, so every `export_scene.gltf` dies in an import while the process still exits 0.
    The token in stdout is the evidence; the exit code is decoration.
    """
    from .toolchain import EXPORT_PROBE            # one definition, shared with the installer
    # The expensive probe in the whole capability table: it boots blender to run the exporter.
    # Memoised on the binary's identity for the same reason as `--version` — and only successes
    # are memoised, so a blender that failed once (mid-package-upgrade) is asked again.
    key = ("export-lane",) + _probe_identity([binary, "-b", "--python-expr", EXPORT_PROBE],
                                             workspace, True)
    hit = _VERSION_MEMO.get(key)
    if hit is not None:
        return True, hit
    res = run_simple([binary, "-b", "--python-expr", EXPORT_PROBE], cwd=workspace,
                     timeout_s=timeout, strip_display=True)
    blob = (res.stdout + "\n" + res.stderr)
    if "GB_EXPORT_LANE_OK" in blob:
        if len(_VERSION_MEMO) >= _MEMO_MAX:
            _VERSION_MEMO.pop(next(iter(_VERSION_MEMO)))
        _VERSION_MEMO[key] = ""
        return True, ""
    for line in blob.splitlines():
        if "Error" in line or "error" in line:
            return False, line.strip()[:160]
    return False, (f"no export-lane token in output (exit {res.exit_code}"
                   f"{', timed out' if res.timed_out else ''})")


class Caps:
    """Memoised capability table. `refresh()` is cheap enough to call per command."""

    #: `asset-library` is in the list because the lane's honesty depends on it being *measured* —
    #: but the probe reads a cached stamp from the last real probe (see `_probe_asset_library`), so
    #: `doctor` on a train with no Wi-Fi costs one file read, not a hung TCP connect.
    NAMES = ("godot", "godot-templates", "unity", "blender", "xvfb", "git", "git-lfs", "uv",
             "inference", "unity-mcp", "blender-mcp", "asset-library")

    def __init__(self, cfg, workspace: Path | None = None, *, spawn_probes: bool = True):
        self.cfg = cfg
        self.workspace = Path(workspace or cfg.paths.workspace)
        self._cache: dict[str, CapInfo] = {}
        self._ttl = 300.0
        #: False = report what is *on disk* and say the version was not asked. Booting godot to
        #: print a version costs a 30 s engine pass and leaves a log in the project; an operator
        #: screen that refreshes every couple of seconds must not do that (AGENTS.md: the seat is
        #: one, and a screen may not contend with the thing it reports on).
        self.spawn_probes = spawn_probes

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

    def refresh(self, spawn: bool | None = None) -> "Caps":
        if spawn is not None:
            self.spawn_probes = spawn
        self._cache.clear()
        for name in self.NAMES:
            self.get(name)
        return self

    def all(self) -> list[CapInfo]:
        return [self.get(n) for n in self.NAMES]

    def install_hint(self, name: str) -> str:
        info = self.get(name)
        if info.install:
            return info.install
        return f"gamebuilder init --only {name}   (then `gamebuilder doctor` to re-check)"

    def _version(self, argv: list[str], cwd: Path, timeout: float = 25.0, *,
                 share: bool = False) -> str:
        """Version probe that respects `spawn_probes`. Empty string means "we did not ask", and
        every caller that could mistake that for "it did not answer" has to check.

        `share=True` says the answer is a property of the binary rather than of the workspace it
        was asked from — true for `--version`, false for anything that could read project state."""
        if not self.spawn_probes:
            return ""
        return _version_of(argv, cwd, timeout, share_across_workspaces=share)

    def unprobed(self) -> list[str]:
        """Capabilities whose binary was found but not booted — the read-only pass's own honesty
        list, so a screen can say which rows it did not measure."""
        return [n for n, info in self._cache.items()
                if info.present and not info.version and "not probed" in (info.detail or "")]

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
        ver = self._version([path, "--headless", "--version"], self.workspace, 30.0,
                             share=True)
        if not ver and not self.spawn_probes:
            # "not asked" is not "did not answer": the second one is a broken binary and the
            # screen would be telling you a lie about the engine.
            info.present, info.path = True, path
            info.detail = f"found via {source} — version not probed (read-only pass)"
            info.note = "run `gamebuilder doctor` to boot it and read the version"
            return info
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
        ver = self._version([path, "-version"], self.workspace, share=True)
        if not ver and not self.spawn_probes:
            info.present, info.path = True, path
            info.detail = f"found at {path} — version not probed (read-only pass)"
            return info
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
        ver = self._version([path, "--version"], self.workspace, share=True)
        if not ver and not self.spawn_probes:
            # Not just the version: the export-lane probe below boots blender with a bake. A
            # read-only pass that claimed "asset lane ok" from that would be a guess priced as
            # a measurement.
            info.present, info.path = True, path
            info.detail = "found; version and glTF export lane not probed (read-only pass)"
            info.note = "`gamebuilder doctor` measures the export lane for real"
            return info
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
            info.version = self._version(["git", "--version"], self.workspace, 10.0, share=True)
            if not info.version and not self.spawn_probes:
                info.detail = "on PATH — version not asked (read-only pass)"
        return info

    def _probe_git_lfs(self) -> CapInfo:
        p = shutil.which("git-lfs")
        info = CapInfo(name="git-lfs", present=False, path=p or "",
                       install="gamebuilder init --only git-lfs")
        if not p:
            info.detail = ("git-lfs not installed — .fbx/.glb/.unitypackage blobs will be "
                           "committed into git history as raw binary and bloat the repo")
            return info
        ver = self._version(["git", "lfs", "version"], self.workspace, 15.0, share=True)
        if not ver and not self.spawn_probes:
            # Blind, not wrong: PATH says it is installed; `git lfs version` was never asked. The
            # read-only pass must not answer "absent" to a question it declined to ask.
            info.present, info.detail = True, "on PATH — `git lfs version` not asked (read-only pass)"
            return info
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

    def _probe_asset_library(self) -> CapInfo:
        """The open toolbox: reachable, and how many assets does it actually hold.

        Two things make this probe safe to put next to the engine probes. It reads the stamp the last
        real probe (`gamebuilder init --only asset-library`, or `gamebuilder assets library`) wrote,
        and it does not go on the wire by itself: `doctor` on a box with no Wi-Fi, and every test that
        builds a Harness, cost a file read and print an honest `-`. Only an explicit
        `GB_ASSET_LIBRARY_PROBE=1` makes the capability table ask the endpoint live.
        """
        info = CapInfo(name="asset-library", install="gamebuilder init --only asset-library")
        lib_cfg = getattr(self.cfg, "library", None)
        if lib_cfg is not None and not getattr(lib_cfg, "enabled", True):
            info.detail = "lane switched off (GB_ASSET_LIBRARY=0); blender still generates props"
            info.note = "re-enable with GB_ASSET_LIBRARY=1"
            return info
        import json
        import time as _t
        cache = Path(getattr(lib_cfg, "cache_dir", "~/.cache/gamebuilder/library")).expanduser()
        stamp = cache / "health.json"
        base = str(getattr(lib_cfg, "base_url", "") or "")
        doc: dict = {}
        if stamp.is_file():
            try:
                doc = json.loads(stamp.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                doc = {}
        if os.environ.get("GB_ASSET_LIBRARY_PROBE", "") in ("1", "true", "yes", "on"):
            from .core.library import AssetLibrary, LibraryError
            probe = AssetLibrary(base_url=getattr(lib_cfg, "base_url", ""),
                                 timeout_s=min(6.0, float(getattr(lib_cfg, "timeout_s", 20.0))),
                                 attempts=1, cache_dir=cache,
                                 licenses=tuple(getattr(lib_cfg, "licenses", ()) or ()))
            try:
                st = probe.status()
            except LibraryError as exc:                            # status() swallows these; belt and braces
                st = {"reachable": False, "detail": exc.line()}
            if st.get("reachable"):
                doc = {"ts": _t.time(), "base_url": str(getattr(lib_cfg, "base_url", "") or ""),
                       "total": st.get("total", 0), "ready": st.get("ready", 0),
                       "environment": st.get("environment", ""), "kinds": st.get("kinds", {}),
                       "licenses": sorted((st.get("kinds") or {}).keys())}
                try:
                    cache.mkdir(parents=True, exist_ok=True)
                    stamp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
                except OSError:
                    pass
            else:
                doc = {"ts": _t.time(), "total": 0, "detail": st.get("detail", "unreachable")}
        else:
            # A stamp is evidence about *one* endpoint at *one* moment. One written for a different
            # `base_url` — or weeks ago — says nothing about the library this command is about to
            # ask, and must not be able to talk `doctor` into a green row. Same currency rule the
            # evidence ledger applies to frame reviews and acceptance reports.
            stamp_base = str(doc.get("base_url") or "").rstrip("/")
            if doc and stamp_base and stamp_base != str(base).rstrip("/"):
                doc, stale = {}, f"the stamp on disk was written for {stamp_base}"
            elif doc.get("ts") and _t.time() - float(doc["ts"]) > LIBRARY_STAMP_MAX_AGE_S:
                days = (_t.time() - float(doc["ts"])) / 86400.0
                doc, stale = {}, f"last probed {days:.0f} days ago"
            else:
                stale = ""
        total = int(doc.get("total") or 0)
        if total <= 0:
            info.detail = doc.get("detail") or stale or \
                "the library has never been probed from this box"
            info.note = (f"run `gamebuilder init --only asset-library` (no binary: it probes the "
                         f"API and caches the licence texts the project may ship)")
            return info
        info.present, info.path = True, str(stamp)
        seen = (" · seen " + time.strftime("%H:%M", time.localtime(float(doc.get("ts") or 0)))
                if doc.get("ts") else "")
        info.version = f"{total:,} assets{seen}"
        kinds = ", ".join(f"{k}:{v}" for k, v in sorted((doc.get("kinds") or {}).items())[:4])
        info.detail = f"{getattr(lib_cfg, 'base_url', '')} ({kinds})" if kinds else \
            str(getattr(lib_cfg, "base_url", ""))
        if not os.environ.get(getattr(lib_cfg, "token_env", "GB_ASSET_LIBRARY_TOKEN"), ""):
            info.note = ("no API token: search and file URLs are public, but a sign-in-gated "
                         "download refuses with kind=auth rather than faking an asset")
        return info
