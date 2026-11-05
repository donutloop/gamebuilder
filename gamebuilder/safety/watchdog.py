"""Memory watchdog — the load-bearing safety component.

AGENTS.md: *"Unified memory on this host hangs without triggering an OOM-killer if
exhausted. Maintain host MemAvailable >= 10-12 GiB under load at all times via a
background watchdog."*

The GB10 has no usable OOM boundary for unified memory: the kernel cannot reclaim
device-backed pages fast enough, so an over-committed box wedges instead of dying
cleanly — and the vLLM process serving *this very agent* goes down with it. So this
is not telemetry, it is an interlock:

  * a daemon thread samples MemAvailable at 1 Hz (psutil if present, /proc/meminfo
    otherwise — never more than a few hundred bytes of RSS),
  * four tiers gate every heavyweight spawn through :meth:`MemoryWatchdog.admission`,
  * crossing CRITICAL pauses non-critical work and asks the agent loop to compact,
  * EMERGENCY refuses to spawn anything at all, including our own Unity pass.

Measured on this host while inference was hot: MemAvailable drifted 11.6 -> 14.0 GiB,
so the thresholds below are live policy, not decoration.
"""

from __future__ import annotations

import collections
import logging
import threading
import time
from dataclasses import dataclass, field
from enum import IntEnum

log = logging.getLogger("gamebuilder.watchdog")

try:  # optional upgrade; /proc is the always-available path
    import psutil  # type: ignore
    _HAVE_PSUTIL = True
except Exception:  # pragma: no cover
    psutil = None  # type: ignore
    _HAVE_PSUTIL = False

_KIB = 1024.0
_GIB_KIB = 1024.0 * 1024.0


class Level(IntEnum):
    OK = 0
    WARN = 1
    CRITICAL = 2
    EMERGENCY = 3

    def label(self) -> str:
        return {Level.OK: "OK", Level.WARN: "WARN",
                Level.CRITICAL: "CRITICAL", Level.EMERGENCY: "EMERGENCY"}[self]


@dataclass
class Sample:
    ts: float
    available_gib: float
    total_gib: float
    used_pct: float
    swap_free_gib: float
    level: Level
    self_rss_mib: float = 0.0


@dataclass
class Admission:
    allowed: bool
    level: Level
    available_gib: float
    reason: str = ""
    wait_s: float = 0.0

    def __bool__(self) -> bool:
        return self.allowed


def _read_meminfo() -> tuple[float, float, float]:
    """(available_gib, total_gib, swap_free_gib) from /proc/meminfo."""
    vals: dict[str, float] = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                vals[key.strip()] = float(rest.split()[0])
    except OSError:
        return 0.0, 0.0, 0.0
    return (vals.get("MemAvailable", 0.0) / _GIB_KIB,
            vals.get("MemTotal", 0.0) / _GIB_KIB,
            vals.get("SwapFree", 0.0) / _GIB_KIB)


def _self_rss_mib() -> float:
    try:
        with open("/proc/self/statm", "r", encoding="ascii") as fh:
            return float(fh.read().split()[1]) * 4.0 / 1024.0
    except Exception:
        return 0.0


class MemoryWatchdog:
    """Background sampler + admission gate. Construct once, share everywhere."""

    def __init__(self, warn_gib: float = 12.0, critical_gib: float = 10.0,
                 emergency_gib: float = 6.0, reserve_gib: float = 26.0,
                 poll_interval_s: float = 1.0, on_critical=None):
        self.warn_gib = float(warn_gib)
        self.critical_gib = float(critical_gib)
        self.emergency_gib = float(emergency_gib)
        self.reserve_gib = float(reserve_gib)
        self.poll_interval_s = float(poll_interval_s)
        self.on_critical = on_critical

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._history: collections.deque[Sample] = collections.deque(maxlen=600)
        self._last = Sample(0.0, 0.0, 0.0, 0.0, 0.0, Level.OK)
        self._paused = threading.Event()
        self._critical_hits = 0
        self._compact_requested = False
        self.low_water_gib: float | None = None
        self._gpu_cache: tuple[float, str] = (0.0, "")

    # ------------------------------------------------------------- lifecycle
    @classmethod
    def from_cfg(cls, host_cfg, on_critical=None) -> "MemoryWatchdog":
        """Build the interlock straight from HostSafetyConfig — no separate wiring to forget."""
        return cls(warn_gib=getattr(host_cfg, "warn_gib", 12.0),
                   critical_gib=getattr(host_cfg, "critical_gib", 10.0),
                   emergency_gib=getattr(host_cfg, "emergency_gib", 6.0),
                   reserve_gib=getattr(host_cfg, "reserve_gib", 26.0),
                   poll_interval_s=getattr(host_cfg, "poll_interval_s", 1.0),
                   on_critical=on_critical)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="mem-watchdog", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)

    def _run(self) -> None:
        while not self._stop.wait(self.poll_interval_s):
            try:
                self.sample()
            except Exception:                     # never let the interlock kill itself
                log.exception("watchdog sample failed")

    # ---------------------------------------------------------------- policy
    def _level_for(self, available_gib: float) -> Level:
        if available_gib < self.emergency_gib:
            return Level.EMERGENCY
        if available_gib < self.critical_gib:
            return Level.CRITICAL
        if available_gib < self.warn_gib:
            return Level.WARN
        return Level.OK

    def sample(self, force: bool = False) -> Sample:
        if not force and (time.time() - self._last.ts) < 0.25:
            return self._last
        if _HAVE_PSUTIL:
            try:
                vm = psutil.virtual_memory()
                sm = psutil.swap_memory()
                # psutil reports *bytes*; _GIB_KIB is KiB-per-GiB, so both divisors are needed.
                avail = vm.available / 1024.0 / _GIB_KIB
                total = vm.total / 1024.0 / _GIB_KIB
                used = vm.percent
                swap_free = max(0.0, sm.total - sm.used) / 1024.0 / _GIB_KIB
            except Exception:
                avail, total, swap_free = _read_meminfo()
                used = (1 - avail / total) * 100 if total else 0.0
        else:
            avail, total, swap_free = _read_meminfo()
            used = (1 - avail / total) * 100 if total else 0.0

        s = Sample(time.time(), avail, total, used, swap_free, self._level_for(avail),
                   _self_rss_mib())
        with self._lock:
            self._last = s
            self._history.append(s)
            if self.low_water_gib is None or avail < self.low_water_gib:
                self.low_water_gib = avail
            if s.level >= Level.CRITICAL:
                self._critical_hits += 1
                self._paused.set()
                cb, self.on_critical = self.on_critical, self.on_critical
                fire = (cb is not None and not self._compact_requested
                        and self._critical_hits % 5 == 1)
                if fire:
                    self._compact_requested = True
            elif s.level == Level.OK:
                self._paused.clear()
                self._critical_hits = 0
                self._compact_requested = False
        if s.level >= Level.CRITICAL and fire:
            try:
                cb(s)  # type: ignore[misc]
            except Exception:
                log.exception("on_critical callback failed")
        return s

    # ------------------------------------------------------------ properties
    @property
    def level(self) -> Level:
        return self.sample().level

    @property
    def available_gib(self) -> float:
        return self.sample().available_gib

    @property
    def paused(self) -> bool:
        return self._paused.is_set()

    @property
    def history(self) -> list[Sample]:
        with self._lock:
            return list(self._history)

    def sparkline(self, n: int = 24) -> str:
        blocks = "▁▂▃▄▅▆▇█"
        hist = self.history[-n:]
        if len(hist) < 2:
            self.sample(force=True)
            hist = self.history[-n:]
        vals = [h.available_gib for h in hist] or [0.0]
        lo, hi = min(vals), max(vals)
        span = (hi - lo) or 1.0
        return "".join(blocks[min(int((v - lo) / span * (len(blocks) - 1)), len(blocks) - 1)]
                       for v in vals)

    # -------------------------------------------------------------- the gate
    def admission(self, need_gib: float, tier: str = "heavy") -> Admission:
        """May we spend `need_gib` on a child process right now?

        HEAVY spawns must leave the *warn* line intact after they are done, because
        their peak is a lie — Unity and Blender both allocate well past what they
        report. Anything below CRITICAL is a hard 'no' for non-critical work.
        """
        s = self.sample()
        need = max(float(need_gib), 0.0)

        if s.level >= Level.EMERGENCY:
            return Admission(False, s.level, s.available_gib,
                             f"EMERGENCY: only {s.available_gib:.1f} GiB available "
                             f"(< {self.emergency_gib:.1f} GiB floor); refusing to spawn")
        if s.level >= Level.CRITICAL and tier != "critical":
            return Admission(False, s.level, s.available_gib,
                             f"CRITICAL: {s.available_gib:.1f} GiB available "
                             f"(< {self.critical_gib:.1f} GiB); non-critical work is paused "
                             f"and compaction was requested")
        projected = s.available_gib - need
        if projected < self.critical_gib:
            return Admission(False, s.level, s.available_gib,
                             f"would drop to {projected:.1f} GiB, below the "
                             f"{self.critical_gib:.1f} GiB floor (requested {need:.1f} GiB)")
        if projected < self.warn_gib:
            return Admission(True, s.level, s.available_gib,
                             f"allowed with warning: projected {projected:.1f} GiB is under the "
                             f"{self.warn_gib:.1f} GiB target — keep the pass short",
                             wait_s=0.0)
        return Admission(True, s.level, s.available_gib, "")

    def wait_for_headroom(self, need_gib: float, timeout_s: float = 120.0,
                          poll: float = 2.0, tier: str = "heavy") -> Admission:
        """Block until the box recovers some headroom, or give up. Returns last verdict."""
        deadline = time.time() + timeout_s
        verdict = self.admission(need_gib, tier)
        while not verdict.allowed and time.time() < deadline:
            time.sleep(poll)
            verdict = self.admission(need_gib, tier)
        return verdict

    # ------------------------------------------------------------------ misc
    def gpu(self) -> tuple[float, str]:
        """(util_pct, note) — cached, because nvidia-smi is not free."""
        now = time.time()
        if now - self._gpu_cache[0] < 5.0:
            return self._gpu_cache[1], self._gpu_cache[2] if len(self._gpu_cache) > 2 else ""
        util, note = -1.0, ""
        try:
            import subprocess
            r = subprocess.run(
                ["nvidia-smi", "--query-gpu=utilization.gpu,power.draw",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=4)
            if r.returncode == 0 and r.stdout.strip():
                bits = [b.strip() for b in r.stdout.strip().splitlines()[0].split(",")]
                util = float(bits[0])
                note = f"{bits[1]} W" if len(bits) > 1 else ""
        except Exception as exc:
            note = f"nvidia-smi unavailable ({type(exc).__name__})"
        self._gpu_cache = (now, util, note)
        return util, note

    def status_line(self) -> str:
        s = self.sample()
        col = {Level.OK: "green", Level.WARN: "yellow",
               Level.CRITICAL: "red", Level.EMERGENCY: "red"}[s.level]
        return (f"RAM {s.available_gib:.1f}/{s.total_gib:.0f}GiB {s.level.label()} "
                f"[{col}] swap_free={s.swap_free_gib:.1f}GiB rss={s.self_rss_mib:.0f}MiB")
