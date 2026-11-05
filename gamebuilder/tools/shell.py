"""`shell` — guarded command execution inside the jail.

The model gets a shell because game toolchains demand one (cmake, ffmpeg, gdtoolkit,
a stray `find`). It is not a general login: the command must scan clean against the
deny-list, runs with `$DISPLAY` removed, is bounded by the watchdog's memory admission,
is capped by cgroup/rlimit, gets its own process group so a hang is killable in one
shot, and starts in the project directory. Anything that looks like a GUI app, a
container, a power action, `sudo`, or a mass `pkill` never reaches the OS.
"""

from __future__ import annotations

import shlex
import time
from pathlib import Path

from ..caps import Caps
from ..safety.guard import Guard, Tier
from ..safety.sandbox import SafetyViolation, WorkspaceJail
from ..safety.watchdog import MemoryWatchdog
from ..util.procs import ExecSpec, execute
from .base import ToolResult, ToolSpec

# Commands that need real memory headroom before we will start them.
HEAVY_HEADS = {"blender", "unity", "unity-editor", "Unity", "godot", "xvfb-run", "cmake",
               "make", "ninja", "dotnet", "mono", "msbuild", "gcc", "g++", "clang",
               "cargo", "rustc", "npm", "npx", "pip", "pip3", "uv", "ffmpeg", "convert",
               "magick", "assimp", "systemd-run"}


class ShellTools:
    def __init__(self, cfg, caps: Caps, jail: WorkspaceJail, watchdog: MemoryWatchdog,
                 guard: Guard):
        self.cfg = cfg
        self.caps = caps
        self.jail = jail
        self.wd = watchdog
        self.guard = guard
        self.history: list[dict] = []

    def run(self, command: str, cwd: str = ".", timeout: float = 180.0,
            mem_need_gib: float = 1.0, env: dict[str, str] | None = None) -> ToolResult:
        command = (command or "").strip()
        if not command:
            return ToolResult(False, error="empty command", kind="bad-arguments")

        d = self.guard.check_shell(command)
        if not d.allowed:
            return ToolResult(False, error=f"blocked by safety policy: {d.reason}",
                              kind="guard-blocked",
                              hint="If this is genuinely needed, run it yourself outside the "
                                   "agent — the harness will not do it.",
                              data={"rule": d.matched})

        try:
            workdir = self.jail.check_read(cwd)
        except SafetyViolation as e:
            return ToolResult(False, error=str(e), kind="sandbox")
        if not workdir.is_dir():
            return ToolResult(False, error=f"no such directory: {self.jail.rel(workdir)}",
                              kind="not-found")

        verdict = self.wd.admission(mem_need_gib, tier="heavy")
        if not verdict.allowed:
            return ToolResult(False, error=f"refused by the memory watchdog: {verdict.reason}",
                              kind="host-memory",
                              hint="AGENTS.md host-safety interlock: MemAvailable must stay above "
                                   f"{self.cfg.host.critical_gib:.0f} GiB. Wait, or shrink the job.")

        cap = min(max(2.0, mem_need_gib * 3), self.cfg.host.shell_as_cap_gib or 8.0)
        argv = ["/bin/sh", "-lc", command]
        proc = execute(ExecSpec(argv=argv, cwd=workdir, timeout_s=min(float(timeout), 1800.0),
                               mem_max_gib=cap, cpu_quota_pct=1200, nice=10, idle_io=True,
                               strip_display=True, env=env,
                               log_dir=self.cfg.paths.artifacts_dir / "shell" / "logs",
                               log_stem="shell"))
        self.history.append({"cmd": command[:300], "rc": proc.exit_code, "wall": proc.wall_s,
                             "ts": time.time()})
        if len(self.history) > 200:
            del self.history[:50]

        tail = proc.tail(120)
        head = command.split()[0]
        heavy = head in HEAVY_HEADS
        if proc.ok:
            return ToolResult(True,
                              content=f"$ {command}\n(exit 0, {proc.wall_s:.1f}s)"
                                      f"\n{tail[:12000] or '(no output)'}",
                              data={"exit": 0, "log": str(proc.stdout_path or ""),
                                    "capped_by": proc.capped_by})
        return ToolResult(
            False,
            content=f"$ {command}\n(exit {proc.exit_code}"
                    + (", TIMEOUT" if proc.timed_out else "")
                    + (", OOM-KILLED-IN-SCOPE" if proc.oom_suspected else "")
                    + f", {proc.wall_s:.1f}s)\n{tail[:12000]}",
            error=f"command exited {proc.exit_code}"
                  + (" after timeout" if proc.timed_out else "")
                  + (" (cgroup OOM kill)" if proc.oom_suspected else ""),
            kind="shell-failed",
            hint=("the process was contained and the host is fine; raise mem_need_gib only if "
                  "MemAvailable can afford it" if proc.oom_suspected else
                  "read the tail above; fix the input, or use a purpose-built tool"),
            data={"exit": proc.exit_code, "timed_out": proc.timed_out,
                  "oom": proc.oom_suspected, "log": str(proc.stdout_path or "")})

    def last_output(self, n: int = 2) -> ToolResult:
        rows = self.history[-max(1, int(n)):]
        return ToolResult(True, content="\n".join(
            f"$ {r['cmd']} -> exit {r['rc']} ({r['wall']:.1f}s)" for r in rows) or "(no commands run)")


def specs(inst: ShellTools) -> list[ToolSpec]:
    return [
        ToolSpec("shell_run",
                 "Run a shell command inside the project directory under memory admission, "
                 "cgroup/rlimit caps, a timeout and with $DISPLAY stripped. Destructive and GUI "
                 "commands are refused.",
                 {"type": "object", "properties": {
                     "command": {"type": "string"},
                     "cwd": {"type": "string", "default": "."},
                     "timeout": {"type": "number", "default": 180.0},
                     "mem_need_gib": {"type": "number", "default": 1.0,
                                      "description": "peak RAM the command may need"},
                     "env": {"type": "object", "additionalProperties": {"type": "string"}}},
                  "required": ["command"], "additionalProperties": False},
                 inst.run, tier=Tier.HEAVY, category="shell",
                 when_to_use="Toolchain chores only. Prefer the dedicated unity_/godot_/"
                             "blender_/git_ tools, which parse their own output."),
        ToolSpec("shell_last", "Recap recent shell invocations and exit codes.",
                 {"type": "object", "properties": {"n": {"type": "integer", "default": 2}},
                  "additionalProperties": False},
                 inst.last_output, tier=Tier.READ, category="shell"),
    ]
