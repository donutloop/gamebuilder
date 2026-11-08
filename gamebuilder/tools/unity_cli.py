"""`unity_cli` — headless Unity Editor lane (AGENTS.md §3).

The contract is `xvfb-run unity-editor -batchmode -nographics -projectPath … -logFile …`,
and the two flags are not suggestions: the guard rejects any Unity invocation that is
not `-batchmode -nographics`, so an editor window can never appear on this box.

Two behaviours exist specifically because of how Unity actually hurts on a shared box:

* **Batched compiles.** Every domain reload is seconds of CPU contending with the LLM
  that is co-tenant on the same 20 cores, so AGENTS.md demands edits be batched. A
  compile with no edits since the last green pass is refused as a no-op (and tells the
  model so) rather than burning a reload.
* **The log is the verdict.** Exit code alone lies (test runs exit 2 with failing tests;
  licensing failures exit 0 on some builds). The parsed editor log decides, and the log
  is tailed from disk with a byte cap — a batchmode log can be hundreds of MB and we
  never slurp all of it.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..caps import Caps
from ..safety.guard import Guard, Tier
from ..safety import gpu
from ..safety.sandbox import WorkspaceJail
from ..safety.watchdog import MemoryWatchdog
from ..util.procs import ExecSpec, execute
from .base import ToolError, ToolResult, ToolSpec, Unavailable
from .unity_log import UnityLogVerdict, parse, is_transient

log = logging.getLogger("gamebuilder.unity")

# Peak RSS budgets used for admission control, measured per pass type.
COMPILE_MEM_GIB = 6.0
TEST_MEM_GIB = 8.0
EXEC_MEM_GIB = 5.0

_UTILITY_METHODS = {
    "compile": "GameBuilder.Editor.Batch.CompileCheck",
    "test": "GameBuilder.Editor.Batch.RunTests",
}


@dataclass
class UnityState:
    last_pass: str = ""
    last_ok: bool | None = None
    last_verdict: UnityLogVerdict | None = None
    last_compile_ts: float = 0.0
    passes: int = 0
    fails: int = 0


class UnityCLI:
    def __init__(self, cfg, caps: Caps, jail: WorkspaceJail, watchdog: MemoryWatchdog,
                 guard: Guard, journal=None, mcp=None):
        self.cfg = cfg
        self.caps = caps
        self.jail = jail
        self.wd = watchdog
        self.guard = guard
        self.journal = journal
        self.mcp = mcp
        self.state = UnityState()

    # --------------------------------------------------------------- layout
    def project(self) -> Path:
        raw = self.cfg.unity.project_path
        if raw:
            p = Path(raw).expanduser()
            return p if p.is_absolute() else (self.jail.root / p)
        return self.jail.root / "UnityProject"

    def artifacts(self) -> Path:
        d = self.cfg.paths.artifacts_dir / "unity"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def scaffold(self) -> list[str]:
        """Create the minimum tree Unity will accept a build against."""
        proj = self.project()
        created: list[str] = []
        for rel in ("Assets/Scripts", "Assets/Editor", "Assets/Resources", "Assets/Scenes",
                    "Assets/Generated", "Assets/Tests/EditMode", "ProjectSettings", "Packages"):
            p = proj / rel
            if not p.exists():
                p.mkdir(parents=True, exist_ok=True)
                created.append(rel + "/")
        ign = proj / ".gitignore"
        if not ign.is_file():
            ign.write_text("/Library/\n/Temp/\n/Obj/\n/Logs/\n/UserSettings/\n"
                           "/MemoryCaptures/\n/Builds/\n*.csproj\n*.sln\n", encoding="utf-8")
            created.append(".gitignore")
        return created

    def _binary(self) -> str:
        if not self.caps.have("unity"):
            raise Unavailable(
                "Unity Editor is not installed on this host",
                hint=self.caps.install_hint("unity") +
                     " — or point GB_UNITY_EDITOR at an existing Editor binary")
        info = self.caps.get("unity")
        return info.path

    # ------------------------------------------------------------- plumbing
    def _read_log(self, path: Path, cap: int | None = None) -> str:
        """Tail the editor log without loading it all into RAM."""
        cap = cap or self.cfg.host.stdout_tail_bytes * 6
        if not path.is_file():
            return ""
        size = path.stat().st_size
        if size == 0:
            return ""
        with path.open("rb") as fh:
            if size > cap:
                fh.seek(size - cap)
                fh.readline()                      # drop the partial first line
            return fh.read().decode("utf-8", "replace")

    def _base_argv(self, kind: str) -> list[str]:
        binary = self._binary()
        proj = self.project()
        if not (proj / "Assets").is_dir():
            self.scaffold()
        argv: list[str] = []
        if self.caps.have("xvfb") and (self.cfg.unity.xvfb_path or "xvfb-run"):
            argv += [self.cfg.unity.xvfb_path or "xvfb-run", "-a",
                     "--auto-servernum", "--server-args=-screen 0 1024x768x24"]
        argv += [binary, "-batchmode", "-nographics", "-silent-crashes",
                 "-projectPath", str(proj)]
        if self.cfg.unity.serial:
            argv += ["-serial", self.cfg.unity.serial]
        if self.cfg.unity.license_location:
            argv += ["-licenseFile", str(Path(self.cfg.unity.license_location).expanduser())]
        argv += list(self.cfg.unity.extra_args or [])
        return argv

    def _run(self, argv: list[str], timeout: float, stem: str, kind: str,
             need_gib: float, results_xml: Path | None = None) -> UnityLogVerdict:
        self.guard.require(self.guard.check_unity(argv))
        verdict = self.wd.admission(need_gib, tier="heavy")
        if not verdict.allowed:
            raise ToolError(f"Unity pass refused by the memory watchdog: {verdict.reason}",
                            kind="host-memory",
                            hint="Wait for MemAvailable to recover, close other jobs, or lower the "
                                 "pass size. This is the AGENTS.md host-safety interlock, not a bug.")
        if not verdict.reason.startswith("allowed with warning") is False:
            pass
        log_dir = self.artifacts() / "logs"
        log_path = log_dir / f"{stem}-{time.strftime('%Y%m%d-%H%M%S')}.editor.log"
        log_dir.mkdir(parents=True, exist_ok=True)
        argv = list(argv) + ["-logFile", str(log_path)]

        spec = ExecSpec(
            argv=argv, cwd=self.jail.root, timeout_s=timeout,
            mem_max_gib=self.cfg.host.unity_data_cap_gib or TEST_MEM_GIB * 4,
            as_cap_gib=self.cfg.host.unity_as_cap_gib,
            cpu_quota_pct=1600, tasks_max=1024, nice=5, idle_io=True,
            strip_display=True, log_dir=log_dir, log_stem=stem)
        # M-GPU: the Editor opens a real GL context even in -batchmode -nographics, and a bake-sized
        # import pass will fight the inference server for the GB10 if nothing sequences them.
        seat = gpu.GATE.heavy(
            f"unity:{kind or stem}",
            timeout_s=float(getattr(self.cfg.host, "gpu_wait_s", 45.0)),
            need_quiescence=bool(getattr(self.cfg.host, "gpu_admission", True)))
        with seat as permit:
            if not permit.allowed:
                raise ToolError(f"Unity pass refused by the GPU gate: {permit.reason}",
                                kind="gpu-busy",
                                hint="one GB10 serves inference and the Editor: wait for the "
                                     "running completion/device pass to finish, or widen the "
                                     "window with GB_HOST_GPU_WAIT_S")
            proc = execute(spec)
        text = self._read_log(log_path) or (proc.stdout + "\n" + proc.stderr)
        v = parse(text, kind=kind, exit_code=proc.exit_code if proc.exit_code >= 0 else 128 - proc.exit_code,
                  wall_s=proc.wall_s, log_path=str(log_path), truncated=proc.truncated,
                  command=" ".join(argv), results_xml=results_xml)
        if proc.timed_out:
            v.ok = False
            v.crashes.append(f"wall-clock timeout after {timeout:.0f}s; killed the process group")
            v.notes.append("increase GB_UNITY_*_TIMEOUT_S or shrink the pass")
        if proc.oom_suspected:
            v.ok = False
            v.crashes.append("killed by the cgroup OOM killer inside its scope "
                             f"(cap {spec.mem_max_gib:.0f} GiB)")
            v.notes.append("host stayed alive; raise the cap only if MemAvailable allows it")
        if proc.exit_code == 0 and v.errors:
            v.notes.append("Unity exited 0 but the log shows compiler errors — trust the log")
        if proc.exit_code != 0 and v.ok and not v.errors:
            v.notes.append(f"non-zero exit {proc.exit_code} with a clean log; re-check the pass kind")
        self.state.passes += 1 if v.ok else 0
        self.state.fails += 0 if v.ok else 1
        self.state.last_pass, self.state.last_ok, self.state.last_verdict = kind, v.ok, v
        if kind == "compile":
            self.state.last_compile_ts = time.time()
            if self.journal and v.ok:
                self.journal.compile_finished()
        return v

    # ---------------------------------------------------------------- passes
    def compile(self, target: str = "Editor", force: bool = False) -> ToolResult:
        """Script compilation via a `-quit` batchmode pass (the cheap, safe pass)."""
        self.scaffold()
        # AGENTS.md §2 — batched execution. A reload with nothing to compile is pure loss.
        if not force and self.state.last_ok and self.journal is not None and \
                self.journal.edits_since_compile == 0 and \
                (time.time() - self.state.last_compile_ts) < self.cfg.unity.compile_dedupe_window_s * 30:
            v = self.state.last_verdict
            return ToolResult(True, content=(
                "SKIPPED: no .cs edits since the last green compile — nothing would be "
                "reloaded.\nMake your edits first (batch them all), then compile once.\n"
                f"(last pass: {self.state.last_pass} at "
                f"{time.strftime('%H:%M:%S', time.localtime(self.state.last_compile_ts))})"),
                data={"skipped": True, "cached_ok": True})

        argv = self._base_argv("compile") + ["-quit"]
        if target.lower() == "player":
            argv += ["-buildTarget", "StandaloneLinux64"]
        v = self._run(argv, self.cfg.unity.compile_timeout_s, "compile", "compile",
                      COMPILE_MEM_GIB)
        return ToolResult(v.ok, content=v.brief(),
                          data={"kind": "compile", "errors": len(v.errors),
                                "warnings": len(v.warnings), "log": v.log_path,
                                "wall_s": round(v.wall_s, 1), "transient": is_transient(v.command)},
                          kind="unity-compile" if not v.ok else "ok",
                          hint=(v.hints[0] if (v.ok and v.hints) else "") or
                               ("Batch every remaining edit, then compile once." if not v.ok else ""),
                          meta={"verdict": v})

    def run_tests(self, mode: str = "EditMode", test_filter: str = "",
                  timeout: float | None = None) -> ToolResult:
        """EditMode/PlayMode tests via `-runTests`; the XML tally is authoritative."""
        mode_norm = (mode or "EditMode").strip().lower()
        if mode_norm not in ("editmode", "playmode"):
            return ToolResult(False, error=f"unknown test mode '{mode}'", kind="bad-arguments",
                              hint="mode must be EditMode or PlayMode.")
        self.scaffold()
        xml = self.artifacts() / f"test-results-{mode_norm}.xml"
        if xml.is_file():
            xml.unlink()
        argv = self._base_argv("test") + ["-runTests", "-testPlatform", mode_norm,
                                          "-testResults", str(xml)]
        if test_filter:
            argv += ["-testFilter", test_filter]
        v = self._run(argv, timeout or self.cfg.unity.test_timeout_s, f"tests-{mode_norm}",
                      "test", TEST_MEM_GIB, results_xml=xml)
        tally = v.tests
        return ToolResult(v.ok, content=v.brief(),
                          data={"kind": "test", "mode": mode_norm,
                                "tests": None if tally is None else
                                       {"total": tally.total, "passed": tally.passed,
                                        "failed": tally.failed, "skipped": tally.skipped,
                                        "failures": tally.failures[:12]},
                                "xml": str(xml), "log": v.log_path,
                                "wall_s": round(v.wall_s, 1)},
                          kind="unity-tests" if not v.ok else "ok",
                          hint="" if v.ok else "Fix the failing tests above before committing.",
                          meta={"verdict": v})

    def execute_method(self, method: str, args: dict[str, str] | None = None,
                       timeout: float | None = None) -> ToolResult:
        """Run a static Editor method (the escape hatch for custom batch automation)."""
        if not method or not all(ch.isalnum() or ch in "._" for ch in method):
            return ToolResult(False, error=f"invalid executeMethod name {method!r}",
                              kind="bad-arguments",
                              hint="Use Namespace.Class.Method with only letters, digits, '_' and '.'.")
        self.scaffold()
        argv = self._base_argv("execute") + ["-executeMethod", method, "-quit"]
        for k, val in (args or {}).items():
            argv += [f"-{k}", str(val)]
        v = self._run(argv, timeout or self.cfg.unity.compile_timeout_s,
                      f"exec-{method.split('.')[-1]}", "execute", EXEC_MEM_GIB)
        return ToolResult(v.ok, content=v.brief(),
                          data={"method": method, "log": v.log_path},
                          kind="unity-execute" if not v.ok else "ok",
                          meta={"verdict": v})

    def status(self) -> ToolResult:
        info = self.caps.get("unity")
        xv = self.caps.get("xvfb")
        proj = self.project()
        lines = [f"binary: {info.path or 'MISSING'}  version: {info.version or '-'}",
                 f"xvfb: {'yes' if xv.present else 'NO (Unity may need a display)'}",
                 f"project: {proj}  exists: {(proj / 'Assets').is_dir()}",
                 f"project scripts: {len(list((proj / 'Assets').rglob('*.cs'))) if (proj / 'Assets').is_dir() else 0}",
                 f"passes: {self.state.passes} ok / {self.state.fails} failed",
                 f"last pass: {self.state.last_pass or '-'} ok={self.state.last_ok}",
                 f"pending edits since last green compile: "
                 f"{self.journal.edits_since_compile if self.journal else '?'}"]
        if info.note:
            lines.append(f"note: {info.note}")
        return ToolResult(info.present, content="\n".join(lines),
                          data={"present": info.present, "path": info.path,
                                "version": info.version},
                          kind="" if info.present else "unavailable",
                          hint="" if info.present else self.caps.install_hint("unity"))

    def live_scene_status(self) -> ToolResult:
        """Lane B: ask a *running* Editor through the Unity MCP bridge, if one is up."""
        if self.mcp is None:
            return ToolResult(False, error="MCP manager not initialised", kind="unavailable")
        try:
            rows = [r for r in self.mcp.status() if r["domain"] == "unity"]
        except Exception:
            rows = []
        if not any(r["connected"] for r in rows):
            return ToolResult(False,
                              error="no live Unity MCP session",
                              kind="mcp-unavailable",
                              hint="The Unity MCP bridge needs a running Editor "
                                   "(com.unity.ai.assistant). The batchmode lanes above "
                                   "are the unattended default and do not need it.")
        return ToolResult(True, content="Unity MCP live: " +
                          ", ".join(f"{r['name']}({r['tools']} tools)" for r in rows if r["connected"]))


def specs(cli: UnityCLI) -> list[ToolSpec]:
    req = ("unity",)
    return [
        ToolSpec("unity_cli_compile",
                 "Compile the Unity project headlessly (-batchmode -nographics -quit) and get "
                 "parsed compiler diagnostics. Call ONCE after a batch of edits.",
                 {"type": "object", "properties": {
                     "target": {"type": "string", "enum": ["Editor", "Player"], "default": "Editor"},
                     "force": {"type": "boolean", "default": False,
                               "description": "compile even if nothing changed since last green pass"}},
                  "additionalProperties": False},
                 cli.compile, tier=Tier.HEAVY, category="unity", requires=req,
                 when_to_use="Verify phase. NEVER compile between individual edits — batch all "
                             "fs_edit/fs_write calls first, then compile once."),
        ToolSpec("unity_cli_test",
                 "Run EditMode or PlayMode tests headlessly and return the parse of the NUnit "
                 "XML plus failing test names.",
                 {"type": "object", "properties": {
                     "mode": {"type": "string", "enum": ["EditMode", "PlayMode"], "default": "EditMode"},
                     "test_filter": {"type": "string", "default": "",
                                     "description": "namespace or test-name filter"},
                     "timeout": {"type": "number"}}, "additionalProperties": False},
                 cli.run_tests, tier=Tier.HEAVY, category="unity", requires=req,
                 when_to_use="Acceptance gate for a milestone: green tests, then commit."),
        ToolSpec("unity_cli_execute_method",
                 "Invoke a static Editor method in a batchmode pass (custom project automation, "
                 "asset import, build profiles).",
                 {"type": "object", "properties": {
                     "method": {"type": "string", "description": "Namespace.Class.Method"},
                     "args": {"type": "object", "additionalProperties": {"type": "string"}},
                     "timeout": {"type": "number"}},
                  "required": ["method"], "additionalProperties": False},
                 cli.execute_method, tier=Tier.HEAVY, category="unity", requires=req),
        ToolSpec("unity_cli_status",
                 "Report Unity toolchain availability, project path, script count and pass history.",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 cli.status, tier=Tier.READ, category="unity"),
        ToolSpec("unity_cli_live_session",
                 "Check whether a live Unity Editor is attached over the MCP bridge.",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 cli.live_scene_status, tier=Tier.READ, category="unity"),
    ]
