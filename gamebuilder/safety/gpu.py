"""GPU admission: one GB10, and three things that all want it at once (M-GPU).

The memory interlock (`MemoryWatchdog.admission`) already refuses to spawn past the host floor.
This is the other half of the same host-safety problem: a Blender Cycles bake, a VLM frame review
and a running Godot build are all GPU work — and so is the inference server that is thinking about
the next tool call. RAM headroom does not stop them *stacking* on the one GB10, and when they stack
the bake slows the completion, the completion times out, the circuit breaker fires, and the run
dies in a way that looks like a model problem and is really a scheduling one.

Two facts are tracked, and only two:

* **completions in flight** — while a completion streams, inference owns the device;
* **one GPU pass** — at most one engine/bake/capture holds the seat, ever.

Rules that are deliberate, not incidental:

* **A wait is always bounded.** A gate that blocks forever on a wedged sibling turns a bug into a
  hung unattended run; the caller gets a refusal naming who holds the seat and for how long, which
  it can hand back to the model as a tool error.
* **The gate is blind-safe.** No `nvidia-smi` (or a probe that fails) degrades *visibility*, never
  the serialisation — the seat is the point, and the seat needs no probe.
* **The owner may re-enter.** A lane that captures a screenshot inside an engine pass must not
  deadlock against itself, so re-entry is counted rather than refused.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class Permit:
    """What `GpuGate.acquire` hands back. Pass it to `release` on every path, including failure."""

    label: str = ""
    allowed: bool = False
    reason: str = ""
    waited_s: float = 0.0
    token: int = 0
    thread: int = 0
    reentry: bool = False

    def __bool__(self) -> bool:
        return self.allowed

    def release(self) -> None:
        GATE.release(self)


class GpuGate:
    """Process-wide seat + inference counter. Clock and completion probe are injectable."""

    def __init__(self, completions: Callable[[], int] | None = None,
                 clock: Callable[[], float] | None = None, poll_s: float = 0.05):
        self._cv = threading.Condition()
        self._completions: Callable[[], int] = completions or (lambda: _COMPLETIONS[0])
        self._clock: Callable[[], float] = clock or time.monotonic
        self._poll_s = poll_s
        self._seat: Permit | None = None
        self._held_since: float = 0.0
        self._depth: dict[int, int] = {}                    # token → re-entries held by its owner
        self._token = 0
        self.history: list[dict] = []
        self.waits = 0
        self.refusals = 0

    # ---------------------------------------------------------- inference side
    def completions_inflight(self) -> int:
        try:
            return max(0, int(self._completions()))
        except Exception:                                    # noqa: BLE001 - a bad probe is not a hang
            return 0

    def note_inference_drained(self) -> None:
        with self._cv:
            self._cv.notify_all()

    # -------------------------------------------------------------- GPU side
    def acquire(self, label: str, *, timeout_s: float = 30.0, need_quiescence: bool = True,
                owner: int | None = None) -> Permit:
        """Take the seat, waiting (bounded) for inference to drain and for the seat to free.

        Refusal, not suspension: `allowed=False` with a reason naming the holder or the in-flight
        completion count — a timeout here must read like a decision, not like a hang.
        """
        owner = threading.get_ident() if owner is None else owner
        t0 = self._clock()
        deadline = t0 + max(0.0, float(timeout_s))
        with self._cv:
            while True:
                seat = self._seat
                if seat is not None and seat.thread == owner and seat.label == label:
                    # re-entry: the same pass, deeper (a screenshot inside an engine pass)
                    self._depth[seat.token] = self._depth.get(seat.token, 1) + 1
                    self._log("reenter", seat)
                    return Permit(label=label, allowed=True, token=seat.token,
                                  thread=owner, reentry=True, waited_s=self._clock() - t0)
                inflight = self.completions_inflight() if need_quiescence else 0
                if seat is None and inflight == 0:
                    break                                    # the device is ours
                if self._clock() >= deadline:
                    self.waits += 1
                    if seat is not None:
                        return self._refuse(
                            label, f"GPU pass {seat.label!r} has held the seat for "
                                   f"{self._clock() - self._held_since:.1f}s", t0)
                    return self._refuse(label, f"{inflight} inference completion(s) are using "
                                               f"the GPU", t0)
                # Whoever we are waiting for must tell us when they are done; the timeout keeps a
                # wedged sibling from becoming a hung run.
                self._cv.wait(self._poll_s)
            self._token += 1
            self._seat = Permit(label=label, allowed=True, token=self._token, thread=owner,
                                waited_s=self._clock() - t0)
            self._held_since = self._clock()
            self._depth[self._token] = 1
            self._log("acquire", self._seat)
            if self._seat.waited_s:
                self.waits += 1
            return self._seat

    def release(self, permit: Permit | None) -> None:
        if permit is None or not permit.allowed:
            return
        with self._cv:
            seat = self._seat
            if seat is None or seat.token != permit.token:
                return                                       # someone else's seat is not ours to free
            depth = self._depth.get(seat.token, 1) - 1
            if depth > 0:
                self._depth[seat.token] = depth
                self._log("release-reentry", seat)
                return
            self._depth.pop(seat.token, None)
            self._log("release", seat)
            self._seat = None
            self._cv.notify_all()

    # ------------------------------------------------------------------ state
    def holder(self) -> str:
        with self._cv:
            return self._seat.label if self._seat else ""

    def snapshot(self) -> dict:
        with self._cv:
            return {"holder": self._seat.label if self._seat else "",
                    "held_s": round(self._clock() - self._held_since, 1) if self._seat else 0.0,
                    "completions_inflight": self.completions_inflight(),
                    "waits": self.waits, "refusals": self.refusals}

    def acquisitions(self) -> int:
        """Seats granted since process start — re-entries are not new passes, so this is a count of
        *engine passes*, not of `acquire()` calls.

        A lane that wants to know whether the tool call it is about to make booted anything samples
        this before and after. That is measurement where the old `startswith("godot_cli_")` table was
        guesswork: it billed `godot_cli_inspect` (an offline file read that never touches the device)
        as a boot and missed `godot_cli_eval`, which really does start Godot — so the same ledger line
        was wrong in both directions. A lane that spawns an engine *without* taking the seat is not
        counted here, and is a bug in that lane: `safety/gpu.py` requires every heavy pass through
        this gate, and `tests/test_gpu.py` holds the one-seat invariant.
        """
        with self._cv:
            return self._token

    def heavy(self, label: str, *, timeout_s: float = 30.0, need_quiescence: bool = True):
        """`with GATE.heavy("blender") as p:` — released on every exit path, exception included."""
        return _Seat(self, label, timeout_s, need_quiescence)

    def reset(self) -> None:
        """Test seam only: forget the seat and the counters."""
        with self._cv:
            self._seat, self._depth, self._held_since = None, {}, 0.0
            self._token = 0                                      # so `acquisitions()` is per-test
            self.history.clear()
            self.waits = self.refusals = 0

    # ------------------------------------------------------------------ debug
    def _refuse(self, label: str, why: str, t0: float) -> Permit:
        self.refusals += 1
        return Permit(label=label, allowed=False, reason=f"{why}; {label} refused",
                      waited_s=self._clock() - t0)

    def _log(self, what: str, permit: Permit) -> None:
        self.history.append({"ev": what, "label": permit.label, "at": time.time(),
                             "token": permit.token})
        if len(self.history) > 64:
            del self.history[:-64]


class _Seat:
    def __init__(self, gate: GpuGate, label: str, timeout_s: float, need_quiescence: bool):
        self.gate, self.label = gate, label
        self.timeout_s, self.need_quiescence = timeout_s, need_quiescence
        self.permit: Permit | None = None

    def __enter__(self) -> Permit:
        self.permit = self.gate.acquire(self.label, timeout_s=self.timeout_s,
                                       need_quiescence=self.need_quiescence)
        return self.permit

    def __exit__(self, *exc) -> bool:
        self.gate.release(self.permit)
        return False


# ------------------------------------------------------------------ shared --
#: Completions currently streaming, bumped by `LLMClient` around every request. A list-of-one
#: because the client and the gate are imported by different subsystems and both must see the same
#: integer without either owning it.
_COMPLETIONS = [0]
_LOCK = threading.Lock()

#: The process-wide gate: engine lanes, the vision lane and the LLM client all speak to this one.
GATE = GpuGate()


def note_completion_start() -> int:
    with _LOCK:
        _COMPLETIONS[0] += 1
        return _COMPLETIONS[0]


def note_completion_end() -> int:
    with _LOCK:
        _COMPLETIONS[0] = max(0, _COMPLETIONS[0] - 1)
    GATE.note_inference_drained()
    return _COMPLETIONS[0]


def completions_inflight() -> int:
    return _COMPLETIONS[0]
