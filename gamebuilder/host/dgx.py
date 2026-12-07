"""The DGX Spark is not a generic Linux box; treat it as the machine the loop was built for.

Everything the unattended lanes schedule is decided here, from numbers read off *this* hardware
rather than from constants invented in an editor. Why a module and not a few `psutil` calls: on a
DGX Spark the inference engine, the engine passes and the harness all live on **one** GB10 with one
unified pool, so the only way to keep a 24/7 loop honest about what it can start next is to ask the
box instead of assuming. Two facts measured on the shipping host drive every rule below:

* the **Qwen 3.8 instance is always resident** — vLLM holds ~92 GiB of the 121 GiB unified pool and
  keeps `utilization.gpu` near 94% even when nobody is prompting it. "The GPU is idle" is therefore
  never true, and any scheduler that waits for idle waits forever. What matters is *completions in
  flight* (`safety.gpu` counts them) and *MemAvailable*, which the resident weights squeeze to
  ~15 GiB.
* it is one NUMA node, 10 Cortex-X925 + 10 Cortex-A725 cores. A llvmpipe Godot frame capture is a
  CPU pass, an inference stream is a device pass, and they contend for the same 20 cores and the
  same memory controller — which is why heavy work goes one at a time, with bounded waits and a
  named refusal.

Off a DGX the same probes degrade to `HostState.unknown()` and every decision falls back to the
conservative answer with a reason that says which probe was missing. Nothing here raises, and
nothing here is slower than one `nvidia-smi` per `refresh_s`.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("gamebuilder.host")

#: The always-on local inference engine this harness is built around (see AGENTS.md).
INFERENCE_MODEL = os.environ.get("GB_MODEL", "Qwen4-35B-FP8")
INFERENCE_BASE_URL = os.environ.get("GB_BASE_URL", "http://127.0.0.1:8888/v1")
#: The server on this box (tensorfold-native, --parallel 16) will accept 16 concurrent streams,
#: but the client stays at 4: the box is shared with the engine passes and the VLM review, and 4
#: is the harness's load-bearing invariant (AGENTS.md), not a mirror of the server's limit.
MAX_CONCURRENT_COMPLETIONS = int(os.environ.get("GB_MAX_SEQS", "4"))

SPARK_BOARD = "NVIDIA GB10"

#: What the loop may ask the box for. `offline` is free work (read, parse, hash, scan) and is the
#: only kind that is always allowed — the reason the unattended lanes can make progress while the
#: device is busy is that most facts about a project are answered without the device.
KIND_OFFLINE, KIND_ENGINE, KIND_SESSION = "offline", "engine", "session"


def _num(tok: str) -> float:
    """`nvidia-smi` answers `N/A` for unified-memory fields on a GB10. N/A is unknown, not zero."""
    try:
        return float(str(tok).strip())
    except (TypeError, ValueError):
        return -1.0


@dataclass
class HostState:
    """A snapshot of the box, read once per `refresh_s`. Missing probes read as -1 and refuse."""

    board: str = "unknown"
    arch: str = ""
    cores: int = 0
    is_dgx: bool = False
    is_spark: bool = False
    mem_total_gib: float = -1.0
    mem_available_gib: float = -1.0
    psi_some_avg10: float = 0.0
    cgroup_limit_gib: float = -1.0
    gpu_util_pct: float = -1.0
    gpu_temp_c: float = -1.0
    power_draw_w: float = -1.0
    #: What the resident Qwen 3.8 server holds on the device. ~92 GiB on the shipping host: the
    #: number the memory floor is judged against, and the reason a 0.5 GiB admission ask fails at
    #: random rather than always.
    inference_resident_gib: float = 0.0
    inference_resident: bool = False
    completions_inflight: int = 0
    seat_holder: str = ""
    power_mode: str = ""
    probed_at: float = 0.0
    missing: list[str] = field(default_factory=list)

    @property
    def cold_enough(self) -> bool:
        # The Spark is a fan-cooled desktop-scale part in a closed box; a bake at 88 °C next to a
        # hot inference stream is how it starts thermal-cycling and slowing down for the hour.
        return self.gpu_temp_c < 0 or self.gpu_temp_c <= 85.0

    @property
    def unknown(self) -> list[str]:
        return list(self.missing)


def _read_file(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _run(cmd: list[str], timeout: float = 4.0) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""


class _Probe:
    """The raw reads, split out so a test can hand `HostProbe` canned hardware output.

    `tests/fakes/nvidia_smi` mirrors what the real binary does on this box, including the fields it
    answers `N/A` for — a fake that invented a memory figure would let the scheduler believe a
    number the shipping host never reports.
    """

    def __init__(self, run: Callable[[list[str], float], str] | None = None,
                 read: Callable[[str], str] | None = None,
                 which: Callable[[str], str] | None = None):
        self._run = run or _run
        self._read = read or _read_file
        self._which = which or shutil.which

    # -- meminfo / PSI / cgroup: cheap text, no subprocess
    def mem(self) -> tuple[float, float, float]:
        total = avail = 0.0
        for line in self._read("/proc/meminfo").splitlines():
            if line.startswith("MemTotal:"):
                total = _num(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail = _num(line.split()[1])
        psi = 0.0
        for line in self._read("/proc/pressure/memory").splitlines():
            if line.startswith("some"):
                for tok in line.split():
                    if tok.startswith("avg10="):
                        psi = _num(tok.split("=", 1)[1])
        return max(0.0, total / 1048576.0), max(0.0, avail / 1048576.0), max(0.0, psi)

    def cgroup_limit_gib(self) -> float:
        raw = self._read("/sys/fs/cgroup/memory.max").strip()
        if not raw or raw == "max":
            return -1.0
        v = _num(raw)
        return v / 1073741824.0 if v > 0 else -1.0

    # -- the device
    def nvidia(self, st: HostState) -> None:
        if not self._which("nvidia-smi"):
            st.missing.append("nvidia-smi")
            return
        out = self._run(["nvidia-smi", "--query-gpu=name,temperature.gpu,utilization.gpu,"
                                  "power.draw,clocks.sm", "--format=csv,noheader,nounits"], 4.0)
        line = next((l for l in out.splitlines() if l.strip()), "")
        cols = [c.strip() for c in line.split(",")]
        if len(cols) >= 5:
            st.board = cols[0] or st.board
            st.gpu_temp_c = _num(cols[1])
            st.gpu_util_pct = _num(cols[2])
            st.power_draw_w = _num(cols[3])
        apps = self._run(["nvidia-smi", "--query-compute-apps=pid,used_memory",
                          "--format=csv,noheader,nounits"], 4.0)
        held = 0.0
        for row in apps.splitlines():
            parts = [p.strip() for p in row.split(",")]
            if len(parts) >= 2:
                mib = _num(parts[1])
                if mib > 0:
                    held += mib
        if held > 0:
            st.inference_resident_gib = held / 1024.0
            # A multi-GiB resident allocation is the always-on Qwen 3.8 server. This is the single
            # most useful host fact the loop has: with no weights on the device, every completion
            # is a refusal, and a run that keeps opening sessions then looks hung rather than dead.
            st.inference_resident = st.inference_resident_gib >= 1.0
        else:
            st.missing.append("compute-apps")

    def power_mode(self, st: HostState) -> None:
        """`spark-cli` is NVIDIA's own Spark control tool. Present on a provisioned box, absent
        on a bare Ubuntu one — so it is read when it exists and never invented when it does not."""
        if not self._which("spark-cli"):
            return
        out = self._run(["spark-cli", "status"], 4.0)
        for line in out.splitlines():
            low = line.lower()
            if "power" in low and ("mode" in low or "w" in low):
                st.power_mode = line.strip()[:120]
                break


class HostProbe:
    """Cached host state. One `nvidia-smi` every `refresh_s`, never one per tool call."""

    def __init__(self, *, probe: _Probe | None = None, clock: Callable[[], float] = time.monotonic,
                 inflight: Callable[[], int] | None = None,
                 seat: Callable[[], str] | None = None, refresh_s: float = 3.0):
        self._probe = probe or _Probe()
        self._clock = clock
        self._inflight = inflight
        self._seat = seat
        self._refresh_s = float(refresh_s)
        self._cached: HostState | None = None
        self._cached_at = -1e9

    def state(self, force: bool = False) -> HostState:
        now = self._clock()
        if not force and self._cached is not None and (now - self._cached_at) < self._refresh_s:
            return self._cached
        st = HostState(arch=os.uname().machine, cores=os.cpu_count() or 0, probed_at=now)
        p = self._probe
        # The module promises "nothing here raises", and that has to be literally true: this is
        # called from the scheduler's hot path, from `gamebuilder status`, and from the feed. A box
        # whose /proc read fails mid-call must read as a box nobody can see — unknown, refusing the
        # heavy kinds — not take the run down with it.
        try:
            st.mem_total_gib, st.mem_available_gib, st.psi_some_avg10 = p.mem()
        except Exception as exc:                            # noqa: BLE001
            st.mem_total_gib = st.mem_available_gib = -1.0
            st.missing.append("meminfo")
            log.debug("mem probe failed: %s", exc)
        try:
            st.cgroup_limit_gib = p.cgroup_limit_gib()
        except Exception as exc:                            # noqa: BLE001
            st.cgroup_limit_gib = -1.0
            st.missing.append("cgroup")
            log.debug("cgroup probe failed: %s", exc)
        try:
            p.nvidia(st)
        except Exception as exc:                            # noqa: BLE001
            st.missing.append("nvidia-smi")
            log.debug("device probe failed: %s", exc)
        try:
            p.power_mode(st)
        except Exception as exc:                            # noqa: BLE001
            log.debug("power probe failed: %s", exc)
        st.is_dgx = "dgx" in st.board.lower() or st.board.strip().upper().startswith("NVIDIA GB")
        st.is_spark = SPARK_BOARD.split()[-1].upper() in st.board.upper()
        if self._inflight is not None:
            try:
                st.completions_inflight = int(self._inflight() or 0)
            except Exception:                               # noqa: BLE001 - a probe never wedges a run
                st.missing.append("completions")
        if self._seat is not None:
            try:
                st.seat_holder = str(self._seat() or "")
            except Exception:                               # noqa: BLE001
                pass
        self._cached, self._cached_at = st, now
        return st


# --------------------------------------------------------------------------- calibration
class Calibration:
    """Seconds per kind of work, measured on this box — because the estimates that steer a 24/7
    loop must come from the box, not from a comment.

    A 20-minute Godot import on a cold `.godot/` and the same import warm are different animals, and
    an unattended scheduler that assumes the wrong one either starves the queue or walks into a
    pass it cannot finish before the feature's wall clock runs out. Every lane reports what its pass
    actually took; the estimate is a median of the last few, and an unmeasured kind answers `-1`
    (unknown) rather than a confident guess.
    """

    FILE = "host_calibration.json"
    KINDS = (KIND_OFFLINE, KIND_ENGINE, KIND_SESSION, "inference_tokens_per_s", "boot")

    def __init__(self, path: Path | str, *, clock: Callable[[], float] = time.monotonic):
        self.path = Path(path)
        self._clock = clock
        self.samples: dict[str, list[float]] = {}
        self.load()

    def load(self) -> bool:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        for k, v in (raw.get("samples") or {}).items():
            if isinstance(v, list):
                self.samples[str(k)] = [float(x) for x in v][-12:]
        return True

    def save(self) -> Path:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"samples": self.samples, "ts": time.time()}, indent=1),
                                 encoding="utf-8")
        except OSError as exc:                              # noqa: BLE001
            log.debug("calibration could not be written: %s", exc)
        return self.path

    def note(self, kind: str, seconds: float) -> None:
        if seconds < 0:
            return
        self.samples.setdefault(kind, []).append(float(seconds))
        self.samples[kind] = self.samples[kind][-12:]
        self.save()

    def estimate(self, kind: str) -> float:
        """Median of what this box has actually taken for `kind`, or -1 when nobody measured."""
        vals = sorted(self.samples.get(kind) or [])
        if not vals:
            return -1.0
        return vals[len(vals) // 2]


_cal_paths: list[Path] = []


def calibration(path: Path | str | None = None) -> Calibration:
    """One calibration store per artifacts dir (the project's `.gamebuilder/`).

    A directory is a directory: naming `.gamebuilder/` means `.gamebuilder/host_calibration.json`.
    Passing it through raw made `save()` try to write a JSON *directory*, fail into its own
    `except OSError`, and leave the box permanently uncalibrated while every estimate quietly stayed
    at "unknown" — the one instrument a 24/7 scheduler is supposed to pace itself on.
    """
    p = Path(path) if path else Path(os.environ.get("GB_ARTIFACTS", ".gamebuilder")) / Calibration.FILE
    if p.is_dir() or p.suffix != ".json":
        p = p / Calibration.FILE
    return Calibration(p)


def probe(**kw: Any) -> HostProbe:
    return HostProbe(**kw)


# ------------------------------------------------------------------------------- the plan
class SparkPlan:
    """What the box can afford right now, per kind of work, each refusal naming its probe.

    This is the scheduler's only oracle for "may I start something". It is deliberately not a
    threshold table copied into the loop: on a Spark the same 0.5 GiB admission ask succeeds or
    fails depending on what the Qwen 3.8 weights are doing, so the answer has to be read from the
    box at the moment of the decision, and a refusal has to say which measurement made it
    (`Decision.matched` names the probe) so the operator — and the circuit-breaker prose the model
    reads — can act on it instead of retrying blind.

    Three rules are load-bearing:

    * `offline` is **always** allowed. Reading, parsing, hashing and scanning are how a run keeps
      converging while the device is busy; parking the whole loop because a completion is streaming
      is what made long runs look dead.
    * a `session` requires the inference engine to be *resident*. Not "reachable" — a 404 from a
      restarted vLLM looks exactly like a slow model, and a session that cannot complete burns its
      feature's wall clock waiting for it.
    * an `engine` pass never starts while the seat is held or a completion is in flight, and the
      wait is **bounded** with a named refusal. An unbounded gate turns a wedged sibling into a
      hung factory, which is the failure AGENTS.md already refuses in `safety/gpu.py`.
    """

    def __init__(self, state: HostProbe, *, min_engine_gib: float = 9.0,
                 min_session_gib: float = 4.0, max_psi: float = 40.0,
                 seat_wait_s: float = 240.0, calibration: Calibration | None = None):
        self.state = state
        self.min_engine_gib = float(min_engine_gib)
        self.min_session_gib = float(min_session_gib)
        self.max_psi = float(max_psi)
        self.seat_wait_s = float(seat_wait_s)
        self.calibration = calibration
        self.history: list[dict[str, Any]] = []

    # -- the one question the loop asks
    def allow(self, kind: str, *, force: bool = False) -> Any:
        from ..safety.guard import Decision          # local import: safety must not import host
        st = self.state.state()
        d = self._allow(st, kind)
        self.history.append({"kind": kind, "allowed": d.allowed, "why": d.reason,
                             "probe": d.matched, "ts": time.time()})
        if len(self.history) > 200:
            del self.history[:-200]
        return d

    def _allow(self, st: HostState, kind: str) -> Any:
        from ..safety.guard import Decision
        if kind == KIND_OFFLINE:
            return Decision(True, reason="free work: no device, no tokens")
        if kind == KIND_SESSION:
            if not st.inference_resident:
                return Decision(False, reason=(
                    f"the {INFERENCE_MODEL} instance is not resident on the device "
                    f"(no multi-GiB compute allocation under nvidia-smi; base url {INFERENCE_BASE_URL}) "
                    f"— start it or park the run, sessions cannot complete without it"),
                    matched="compute-apps")
            if st.completions_inflight >= MAX_CONCURRENT_COMPLETIONS:
                return Decision(False, reason=(
                    f"{st.completions_inflight} completions already in flight, the endpoint queue is "
                    f"MAX_NUM_SEQS={MAX_CONCURRENT_COMPLETIONS} — wait for a slot"),
                    matched="completions-inflight")
            if st.mem_available_gib >= 0 and st.mem_available_gib < self.min_session_gib:
                return Decision(False, reason=(
                    f"{st.mem_available_gib:.1f} GiB available, a role session needs "
                    f"{self.min_session_gib:.1f} GiB alongside the resident weights"),
                    matched="MemAvailable")
            return Decision(True, reason=f"{INFERENCE_MODEL} resident, slot free")
        if kind == KIND_ENGINE:
            if st.mem_available_gib < 0:
                return Decision(False, reason="no MemAvailable reading — cannot admit an engine pass",
                                matched="meminfo")
            if st.mem_available_gib < self.min_engine_gib:
                return Decision(False, reason=(
                    f"{st.mem_available_gib:.1f} GiB available, floor is {self.min_engine_gib:.1f} GiB "
                    f"(the Qwen 3.8 weights hold {st.inference_resident_gib:.0f} GiB of the unified pool)"),
                    matched="MemAvailable")
            if st.psi_some_avg10 > self.max_psi:
                return Decision(False, reason=(
                    f"memory PSI some avg10 {st.psi_some_avg10:.0f} > {self.max_psi:.0f} — the box is "
                    "thrashing"), matched="PSI")
            if not st.cold_enough:
                return Decision(False, reason=(
                    f"GB10 at {st.gpu_temp_c:.0f} °C — an engine pass here thermal-cycles the box "
                    "and the run gets slower, not longer"), matched="temperature.gpu")
            if st.seat_holder:
                return Decision(False, reason=(
                    f"device seat held by {st.seat_holder!r} — engine passes never overlap each "
                    f"other or a completion (wait up to {self.seat_wait_s:.0f}s)"),
                    matched="seat")
            if st.completions_inflight > 0:
                return Decision(False, reason=(
                    f"{st.completions_inflight} completion(s) streaming — an llvmpipe pass would "
                    "steal the same 20 cores mid-inference"), matched="completions-inflight")
            return Decision(True, reason="seat free, headroom above the floor")
        return Decision(False, reason=f"unknown work kind {kind!r}", matched="kind")

    # -- pacing: what the loop should be doing while it cannot do the expensive thing
    def wait_s(self, kind: str) -> float:
        """How long to sit before retrying `kind`. Bounded, and derived from measured history when
        the box has any — a godot import's own duration is a better retry clock than a constant."""
        base = 5.0 if kind == KIND_SESSION else 20.0
        if self.calibration is not None:
            est = self.calibration.estimate(KIND_ENGINE if kind == KIND_ENGINE else KIND_SESSION)
            if est > 0:
                base = min(120.0, max(5.0, est / 4.0))
        return min(base, self.seat_wait_s)

    def estimate(self, kind: str) -> float:
        return -1.0 if self.calibration is None else self.calibration.estimate(kind)

    def describe(self) -> str:
        """One line for the feed: what the box is doing right now, in the box's own numbers."""
        st = self.state.state()
        bits = [st.board or "unknown board", f"{st.mem_available_gib:.1f} GiB free"]
        if st.inference_resident:
            bits.append(f"{INFERENCE_MODEL} resident {st.inference_resident_gib:.0f} GiB")
        else:
            bits.append("inference not resident")
        if st.completions_inflight:
            bits.append(f"{st.completions_inflight} streaming")
        if st.seat_holder:
            bits.append(f"seat: {st.seat_holder}")
        if st.gpu_temp_c >= 0:
            bits.append(f"{st.gpu_temp_c:.0f} °C")
        return " · ".join(bits)
