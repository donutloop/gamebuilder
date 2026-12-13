"""`shell` — guarded command execution inside the jail.

The model gets a shell because game toolchains demand one (cmake, ffmpeg, gdtoolkit,
a stray `find`). It is not a general login: the command must scan clean against the
deny-list, runs with `$DISPLAY` removed, is bounded by the watchdog's memory admission,
is capped by cgroup/rlimit, gets its own process group so a hang is killable in one
shot, and starts in the project directory. Anything that looks like a GUI app, a
container, a power action, `sudo`, or a mass `pkill` never reaches the OS.
"""

from __future__ import annotations

import re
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
HEAVY_HEADS = {"sculta", "forma", "godot", "xvfb-run", "cmake",
               "make", "ninja", "dotnet", "mono", "msbuild", "gcc", "g++", "clang",
               "cargo", "rustc", "npm", "npx", "pip", "pip3", "uv", "ffmpeg", "convert",
               "magick", "assimp", "systemd-run"}


#: Commands whose job is to read a whole tree. Inside the project they are the right tool; aimed at
#: the operator's home directory they are a stall — `Workspace/snake_03122026` spent **123 seconds**
#: of one engineer's budget on `grep -rl "GBSpec" /home/donutloop …` and died mid-search, in a
#: session that had already run out of its 700 s without writing the scene. The narrow tools exist
#: (`fs_grep`, `fs_find`, `roadmap_status`, and `godot_cli_api` for "what does this engine call
#: look like"), and they all stay inside the jail.
_SWEEP_HEADS = {"grep", "egrep", "fgrep", "rg", "ag", "ack", "find", "du", "rsync"}
#: An absolute path token, roughly: something starting at a word boundary with `/` and running to the
#: next shell separator. Quoting is imperfect on purpose — this is a guard, not a parser, and a
#: command that hides its target well enough to fool it was not going to be a runaway grep.
_ABS_PATH = re.compile(r"(?<![\w=\"'])(/[A-Za-z0-9._\-/]+|/)")
# Anything that lives directly under / is a system tree; /tmp and /var/tmp are scratch the lane owns.
_ALWAYS_OUTSIDE = ("/", "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/opt", "/proc",
                   "/root", "/run", "/sbin", "/srv", "/sys", "/usr", "/home", "/mnt", "/media")


def sweep_outside_jail(command: str, jail_root: Path) -> str:
    """The first absolute path this command searches *outside* the workspace, or "" when it does not.

    Deliberately narrow: only a recursive reader (`grep -r`, `find`) aimed at a directory the project
    does not own, and only when that directory exists. `python3 /usr/bin/foo.py`, `--version` probes
    and `/dev/null` redirections pass untouched — a guard that fires on ordinary commands is not a
    guard, it is a reason for the model to find another way.
    """
    try:
        parts = shlex.split(command)
    except ValueError:
        return ""
    if not parts or Path(parts[0]).name not in _SWEEP_HEADS:
        return ""
    lowered = [p.lower() for p in parts]
    head = Path(parts[0]).name
    # `find`, `du`, `rsync`, `rg`, `ag` and `ack` recurse by default; grep needs to be told.
    recursive = head in {"find", "du", "rsync", "rg", "ag", "ack"} or any(
        a in ("-r", "-R", "--recursive") or (a.startswith("-") and "--" not in a and "r" in a[1:])
        for a in lowered)
    if not recursive:
        return ""
    root = jail_root.resolve()
    for token in parts[1:]:
        if token.startswith("-"):
            continue
        for m in _ABS_PATH.finditer(token):
            raw = m.group(1)
            if raw in ("/dev/null", "/dev/stdout", "/dev/stderr") or raw.startswith("/dev/"):
                continue
            if raw in ("/tmp", "/var/tmp") or raw.startswith("/tmp/") or raw.startswith("/var/tmp/"):
                continue
            try:
                p = Path(raw).expanduser().resolve()
            except OSError:
                continue
            if not p.is_dir():
                continue                                   # an executable is not a sweep
            try:
                p.relative_to(root)
            except ValueError:
                return str(p)
            top = "/" + p.relative_to(root).parts[0] if p != root else ""
            if top in _ALWAYS_OUTSIDE or p == Path("/"):
                return str(p)
    return ""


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

        swept = sweep_outside_jail(command, self.jail.root)
        if swept:
            return ToolResult(
                False,
                error=f"refused: this command searches the whole filesystem from {swept}, which is "
                      f"outside the project and not this run's to read",
                kind="guard-blocked",
                data={"rule": "no-filesystem-sweep", "path": swept},
                hint="stay inside the project: fs_grep / fs_find search the workspace, "
                     "roadmap_status and docs_read(kind=…) answer \u201cwhat exists\u201d from the loop\u2019s "
                     "own records, and godot_cli_api asks the engine what a call is called \u2014 a "
                     "recursive grep over /home burns the session\u2019s whole budget and dies mid-search")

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
                 when_to_use="Toolchain chores only. Prefer the dedicated godot_/"
                             "sculta_/git_ tools, which parse their own output."),
        ToolSpec("shell_last", "Recap recent shell invocations and exit codes.",
                 {"type": "object", "properties": {"n": {"type": "integer", "default": 2}},
                  "additionalProperties": False},
                 inst.last_output, tier=Tier.READ, category="shell"),
    ]
