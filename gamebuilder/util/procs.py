"""Guarded subprocess execution.

This module is the host's last line of defence. The DGX Spark's unified memory does
not OOM-kill gracefully — it thrashes and hangs the box, taking vLLM (and every other
co-tenant) with it. So a runaway `blender` or `Unity -batchmode` child is not allowed
to allocate freely:

  1. Prefer a **user cgroup scope** (``systemd-run --user --scope -p MemoryMax=...``).
     Verified on this host: a 16 GiB runaway inside a 2 GiB scope was SIGKILLed by the
     *cgroup* oom killer while host MemAvailable stayed flat. That is containment.
  2. Fall back to ``prlimit --as/--data`` (also verified: allocation trips MemoryError).
  3. Always: new session (own process group) so a hung tool is killpg'able in one shot,
     wall-clock deadline, and byte-capped output capture spilling to disk (a Unity
     editor log can reach gigabytes; we never hold that in RAM).
  4. ``nice``/``ionice`` by default — the inference server is the box's primary tenant
     and a shader compile must not starve it of scheduler time.
"""

from __future__ import annotations

import collections
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("gamebuilder.proc")

_HAS_SYSTEMD_SCOPE: bool | None = None
_HAS_PRLIMIT: bool | None = None


def _probe(name: str) -> bool:
    return shutil.which(name) is not None


def systemd_scope_available() -> bool:
    """user@.service must be running *and* the scope must actually launch."""
    global _HAS_SYSTEMD_SCOPE
    if _HAS_SYSTEMD_SCOPE is None:
        _HAS_SYSTEMD_SCOPE = False
        if _probe("systemd-run") and os.environ.get("XDG_RUNTIME_DIR"):
            try:
                r = subprocess.run(
                    ["systemd-run", "--user", "--scope", "--expand-environment=no",
                     "-p", "MemoryMax=64M", "/bin/true"],
                    capture_output=True, timeout=15, stdin=subprocess.DEVNULL)
                _HAS_SYSTEMD_SCOPE = r.returncode == 0
            except Exception:
                _HAS_SYSTEMD_SCOPE = False
    return _HAS_SYSTEMD_SCOPE


def prlimit_available() -> bool:
    global _HAS_PRLIMIT
    if _HAS_PRLIMIT is None:
        _HAS_PRLIMIT = _probe("prlimit")
    return _HAS_PRLIMIT


@dataclass
class ProcResult:
    argv: list[str]
    exit_code: int
    wall_s: float
    stdout: str = ""
    stderr: str = ""
    stdout_path: Path | None = None
    stderr_path: Path | None = None
    timed_out: bool = False
    killed: bool = False
    oom_suspected: bool = False
    truncated: bool = False
    capped_by: str = "none"
    note: str = ""

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.killed

    @property
    def signal(self) -> int | None:
        return -self.exit_code if self.exit_code < 0 else None

    def tail(self, n: int = 40, which_stream: str = "both") -> str:
        lines: list[str] = []
        if which_stream in ("both", "stdout"):
            lines += self.stdout.splitlines()[-n:]
        if which_stream in ("both", "stderr"):
            lines += self.stderr.splitlines()[-n:]
        return "\n".join(lines)


@dataclass
class ExecSpec:
    """Everything a heavyweight spawn must declare before it is allowed to run."""

    argv: list[str]
    cwd: Path
    env: dict[str, str] | None = None
    timeout_s: float = 600.0
    mem_max_gib: float = 0.0          # cgroup MemoryMax (0 = no cap)
    as_cap_gib: float = 0.0           # prlimit fallback: address space
    data_cap_gib: float = 0.0         # prlimit fallback: data seg
    cpu_quota_pct: int = 0            # e.g. 400 == four cores
    tasks_max: int = 512
    nice: int = 10
    idle_io: bool = True
    strip_display: bool = True        # headless mandate: no child inherits a GUI $DISPLAY
    stdin_data: str | None = None
    log_dir: Path | None = None
    log_stem: str = "cmd"
    extra_scope_props: list[str] = field(default_factory=list)


def _wrap(spec: ExecSpec) -> tuple[list[str], str]:
    """Return (argv, capped_by) with the strongest available limiter prepended."""
    argv = list(spec.argv)
    prefix: list[str] = []

    if spec.nice and _probe("nice"):
        prefix += ["nice", "-n", str(spec.nice)]
    if spec.idle_io and _probe("ionice"):
        prefix += ["ionice", "-c", "3"]

    if spec.mem_max_gib > 0 and systemd_scope_available():
        mem = f"{int(spec.mem_max_gib * 1024 * 1024 * 1024)}"
        props = ["-p", f"MemoryMax={mem}", "-p", "MemorySwapMax=0",
                 "-p", f"TasksMax={int(spec.tasks_max)}"]
        if spec.cpu_quota_pct:
            props += ["-p", f"CPUQuota={int(spec.cpu_quota_pct)}%"]
        # RuntimeMaxSec is the belt-and-braces kill if we are SIGKILLed first.
        props += ["-p", f"RuntimeMaxSec={int(max(spec.timeout_s + 30, 60))}"]
        props += spec.extra_scope_props
        prefix += ["systemd-run", "--user", "--scope", "--expand-environment=no", *props]
        return prefix + argv, "cgroup-scope"

    if (spec.mem_max_gib > 0 or spec.as_cap_gib > 0 or spec.data_cap_gib > 0) and prlimit_available():
        # No cgroup available: fall back to rlimits. Note RLIMIT_AS is hostile to
        # Mono/IL2CPP (they reserve huge virtual space), which is why Unity asks for
        # a --data cap only and the caller decides.
        as_bytes = int((spec.as_cap_gib or 0) * 1024**3) or int((spec.mem_max_gib or 0) * 1024**3)
        data_bytes = int((spec.data_cap_gib or 0) * 1024**3) or int((spec.mem_max_gib or 0) * 1024**3)
        args = ["prlimit"]
        if as_bytes > 0:
            args.append(f"--as={as_bytes}")
        if data_bytes > 0:
            args.append(f"--data={data_bytes}")
        args.append(f"--cpu={int(max(spec.timeout_s, 30))}")
        args.append("--nofile=4096")
        return prefix + args + argv, "prlimit"

    return prefix + argv, "none"


def _drain(pipe, sink_path: Path | None, tail_len: int, cap: int,
           acc: list[int], out: collections.deque) -> None:
    """Drain a pipe to disk + a bounded in-memory tail. Never unbounded RAM."""
    try:
        sink = sink_path.open("wb") if sink_path else None
    except Exception:
        sink = None
    try:
        for raw in iter(pipe.readline, b""):
            acc[0] += len(raw)
            out.append(raw)
            used = sum(len(x) for x in out)
            while used > tail_len and len(out) > 1:
                used -= len(out.popleft())
            if sink:
                if acc[0] <= cap:
                    try:
                        sink.write(raw)
                    except Exception:
                        pass
                else:
                    acc[1] = 1
    finally:
        try:
            pipe.close()
        except Exception:
            pass
        if sink:
            sink.close()


def execute(spec: ExecSpec, tail_bytes: int = 200_000,
            max_output_bytes: int = 8_000_000,
            on_line: "callable | None" = None) -> ProcResult:
    """Run argv under guard rails and return a bounded, structured result."""
    spec.cwd.mkdir(parents=True, exist_ok=True)
    argv, capped = _wrap(spec)

    env = dict(os.environ)
    if spec.env:
        env.update({k: str(v) for k, v in spec.env.items()})
    if spec.strip_display:
        # Headless mandate: a child that needs X must be wrapped in xvfb-run itself,
        # never inherit the operator's session.
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
    env.setdefault("DOTNET_CLI_TELEMETRY_OPTOUT", "1")
    env.setdefault("UNITY_BATCHMODE", "1")
    env.setdefault("BLENDER_BACKEND", "NONE")

    log_dir = spec.log_dir or (spec.cwd / ".gamebuilder" / "logs")
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_path = log_dir / f"{spec.log_stem}-{stamp}.out.log"
    err_path = log_dir / f"{spec.log_stem}-{stamp}.err.log"

    out_acc = [0, 0]
    err_acc = [0, 0]
    out_tail: collections.deque = collections.deque(maxlen=4000)
    err_tail: collections.deque = collections.deque(maxlen=4000)

    t0 = time.time()
    try:
        proc = subprocess.Popen(
            argv, cwd=str(spec.cwd), env=env,
            stdin=subprocess.PIPE if spec.stdin_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            close_fds=True, start_new_session=True, bufsize=0)
    except FileNotFoundError:
        return ProcResult(argv=argv, exit_code=127, wall_s=0.0,
                          stderr=f"executable not found: {argv[0]}", capped_by=capped,
                          note="missing-binary")
    except OSError as exc:
        return ProcResult(argv=argv, exit_code=126, wall_s=0.0,
                          stderr=f"spawn failed: {exc}", capped_by=capped,
                          note=f"oserror:{exc}")

    threads = [
        threading.Thread(target=_drain, args=(proc.stdout, out_path, tail_bytes,
                                              max_output_bytes, out_acc, out_tail),
                         daemon=True, name="drain-out"),
        threading.Thread(target=_drain, args=(proc.stderr, err_path, tail_bytes,
                                              max_output_bytes, err_acc, err_tail),
                         daemon=True, name="drain-err"),
    ]
    for t in threads:
        t.start()

    if spec.stdin_data is not None:
        try:
            assert proc.stdin is not None
            proc.stdin.write(spec.stdin_data.encode("utf-8", "replace"))
            proc.stdin.close()
        except Exception:
            pass

    timed_out = killed = False
    try:
        proc.wait(timeout=spec.timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(os.getpgid(proc.pid), sig)
            except (ProcessLookupError, PermissionError):
                break
            if proc.poll() is not None:
                break
            time.sleep(3.0)
        killed = proc.poll() is None
        try:
            proc.wait(timeout=15)
        except Exception:
            pass

    for t in threads:
        t.join(timeout=5)

    wall = time.time() - t0
    rc = proc.returncode if proc.returncode is not None else -1
    oom = rc == -9 and capped == "cgroup-scope" and not timed_out

    def decode(dq: collections.deque, acc: list[int], path: Path) -> tuple[str, bool]:
        blob = b"".join(dq)
        txt = blob.decode("utf-8", "replace")
        if acc[1] or acc[0] > max_output_bytes:
            return (txt + f"\n… [{acc[0] - len(blob):,} more bytes; full log: {path}]", True)
        return txt, False

    stdout, tr1 = decode(out_tail, out_acc, out_path)
    stderr, tr2 = decode(err_tail, err_acc, err_path)

    if on_line:
        for line in (stdout + "\n" + stderr).splitlines()[-400:]:
            try:
                on_line(line)
            except Exception:
                break

    return ProcResult(
        argv=argv, exit_code=rc, wall_s=wall, stdout=stdout, stderr=stderr,
        stdout_path=out_path if out_acc[0] else None,
        stderr_path=err_path if err_acc[0] else None,
        timed_out=timed_out, killed=killed, oom_suspected=oom,
        truncated=tr1 or tr2, capped_by=capped,
        note=("timeout" if timed_out else ("oom-killed" if oom else "")))


def run_simple(argv: list[str], cwd: Path | None = None, timeout_s: float = 60.0,
               env: dict[str, str] | None = None, strip_display: bool = False) -> ProcResult:
    """Low-friction helper for cheap probes (git status, blender --version)."""
    return execute(ExecSpec(argv=argv, cwd=cwd or Path.cwd(), env=env,
                            timeout_s=timeout_s, mem_max_gib=0, nice=0,
                            idle_io=False, strip_display=strip_display))
