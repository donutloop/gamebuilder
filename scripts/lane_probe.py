"""Lane probe — measures which scarce resource a test module actually touches.

Why this exists: the parallel runner may fan a module out only if it never takes the device
seat, never boots an engine, and never talks to the inference endpoint (AGENTS.md: one GB10,
three claimants; one endpoint, four slots). Reading a module's source for the word "godot" is
not evidence — half of those mentions are in docstrings, and the offline scanner tests are
`light` while the boot tests are not. So the runner measures instead of guessing: this probe
wraps the three choke points (process spawn, socket connect, `GpuGate.acquire`), forwards
everything unchanged, and counts.

The wrapper being invisible is asserted in `tests/test_parallel_runner.py`: a module's verdict
must be identical with and without the probe installed. A probe that changes what it measures
is worse than no probe, because the lane table it writes is trusted.
"""

from __future__ import annotations

import os
import socket
import subprocess
import threading
from typing import Any

#: Binaries whose presence in a spawn means "this module drives an engine". `xvfb-run` counts:
#: it exists only to give a GL context to something that will paint.
ENGINE_TOKENS = {"godot", "godot-cli", "sculta", "forma", "unity", "unity-editor", "xvfb-run", "xvfb"}
#: The local inference endpoint's port (`MAX_NUM_SEQS=4` lives there).
LIVE_PORTS = {int(os.environ.get("GB_TEST_LIVE_PORT", "8888"))}

_LOCK = threading.Lock()
_COUNTS = {"engine": 0, "live": 0, "seat": 0, "probe": 0}
_INSTALLED = False


def reset() -> None:
    with _LOCK:
        for k in _COUNTS:
            _COUNTS[k] = 0


def snapshot() -> dict[str, int]:
    with _LOCK:
        return dict(_COUNTS)


def _bump(key: str) -> None:
    with _LOCK:
        _COUNTS[key] += 1


def _argv_of(args: Any, kwargs: Any) -> list[str]:
    seq: list[str] = []
    for a in args:
        if isinstance(a, (list, tuple)):
            seq += [str(x) for x in a]
        elif isinstance(a, str):
            seq.append(a)
    for key in ("args", "cmd"):
        v = kwargs.get(key)
        if isinstance(v, (list, tuple)):
            seq += [str(x) for x in v]
        elif isinstance(v, str):
            seq.append(v)
    return seq


def _is_engine(tokens: list[str]) -> bool:
    for tok in tokens:
        name = os.path.basename(tok.strip()).lower()
        stem = name.split(".")[0]
        if name in ENGINE_TOKENS or stem in ENGINE_TOKENS or name.startswith("godot_"):
            return True
        # `gamebuilder godot …` / `gamebuilder godot-cli …` spawns the engine inside the child;
        # the subcommand is the signal, and no offline test passes that word as a bare argument.
        if tok.strip() in {"godot", "unity", "sculta", "forma"}:
            return True
    return False


def install() -> None:
    """Wrap the choke points once per process. Idempotent; never changes behaviour."""
    global _INSTALLED
    if _INSTALLED:
        return
    _INSTALLED = True

    real_init = subprocess.Popen.__init__

    def init(self, *args, **kwargs):                    # type: ignore[no-untyped-def]
        try:
            if _is_engine(_argv_of(args, kwargs)):
                _bump("engine")
        except Exception:                               # noqa: BLE001 — a probe may be blind
            pass
        return real_init(self, *args, **kwargs)

    subprocess.Popen.__init__ = init                     # type: ignore[method-assign]

    # A completion, not a connection, is what the four slots are scarce for. The endpoint answers
    # health probes (`GET /v1/models`) from every spawned CLI in a few milliseconds and those do not
    # compete with anything; a `POST /v1/chat/completions` holds one of `MAX_NUM_SEQS=4` slots for
    # as long as the model is thinking. Counting connects put every CLI-spawning module in the
    # serial lane for the wrong reason; this counts the thing that actually contends.
    try:
        import http.client as _http

        real_request = _http.HTTPConnection.request

        def request(self, method, url, *a, **kw):        # type: ignore[no-untyped-def]
            # The port is part of the definition: a test's own stub endpoint on 41233 is not the
            # resident model on 8888, and billing it as inference would serialise half the offline
            # suite behind a server that competes with nothing.
            try:
                if (str(method).upper() == "POST" and "chat/completions" in str(url)
                        and getattr(self, "port", None) in LIVE_PORTS
                        and str(getattr(self, "host", "")).replace("localhost", "127.0.0.1")
                        == "127.0.0.1"):
                    _bump("live")
            except Exception:                           # noqa: BLE001 — a probe may be blind
                pass
            return real_request(self, method, url, *a, **kw)

        _http.HTTPConnection.request = request            # type: ignore[assignment]
        _http.HTTPSConnection.request = request           # type: ignore[assignment]
    except Exception:                                     # noqa: BLE001
        pass

    real_connect = socket.socket.connect

    def connect(self, address, *a, **kw):                # type: ignore[no-untyped-def]
        # Kept as a backstop for a client that speaks to the endpoint without http.client, and
        # counted only on a *successful* handshake: a refused connect is a health probe against a
        # box with no model resident, and counting attempts used to make every offline lane "live"
        # whenever the server happened to be down.
        counted = False
        try:
            host, port = address[0], address[1]
            counted = isinstance(port, int) and port in LIVE_PORTS and str(host).startswith("127.")
        except Exception:                               # noqa: BLE001 — a probe may be blind
            counted = False
        result = real_connect(self, address, *a, **kw)
        if counted:
            _bump("probe")            # diagnostic only: a handshake is not one of the four slots
        return result

    socket.socket.connect = connect                      # type: ignore[assignment]

    real_cc = socket.create_connection

    def create_connection(address, *a, **kw):            # type: ignore[no-untyped-def]
        counted = (isinstance(address, tuple) and len(address) >= 2
                   and address[1] in LIVE_PORTS)
        out = real_cc(address, *a, **kw)                 # raises on a refused probe: not counted
        if counted:
            _bump("probe")
        return out

    socket.create_connection = create_connection         # type: ignore[assignment]

    try:                                                 # the seat is the real scarce thing
        from gamebuilder.safety import gpu as _gpu

        real_acquire = _gpu.GpuGate.acquire

        def acquire(self, label, *a, **kw):              # type: ignore[no-untyped-def]
            _bump("seat")
            return real_acquire(self, label, *a, **kw)

        _gpu.GpuGate.acquire = acquire                    # type: ignore[method-assign]
    except Exception:                                    # noqa: BLE001 — blind, not fatal
        pass
