"""Stub HTTP servers that stop when asked, not half a second later.

Why this file exists: `socketserver.BaseServer.serve_forever()` polls with `poll_interval=0.5`, so
every `shutdown()` waits out a slice of that poll before the thread notices it has been told to
leave — a quarter second on average, half a second at worst, **per stub**. Seven modules had grown
the same five-line stub-server idiom, and the arithmetic came to ~8 seconds of suite spent inside
`select()` waiting to be dismissed: serialisation the harness invented, with nothing under test
waiting for it. (`tests/test_vision.py` was 6.5s of its 6.9s, all of it poll slices.)

One helper, so the number is set once and cannot grow back, and one call shape so a stub that
starts slowly is a visible deviation rather than the default.

Only the offline lanes use this. Nothing here touches the configured endpoint port — a test's own
stub on an ephemeral port is not the resident model (`scripts/lane_probe.py` counts POSTs to the
configured port for exactly that reason), and the modules that really drive inference stay in the
serialised `box` lane.
"""

from __future__ import annotations

import functools
import threading

#: How long a stub's accept loop may sleep between checks. 20 ms is still no measurable CPU cost
#: and turns every `shutdown()` in the suite from ~250-500 ms into ~20 ms.
POLL_S = 0.02


def serve_forever_in_thread(srv, *, name: str = "gb-stub") -> threading.Thread:
    """Serve `srv` in a daemon thread; `srv.shutdown()` then returns in about `POLL_S`.

    Takes the already-built server rather than constructing one, because every lane has its own
    handler and its own fixture shape — the only thing worth centralising is the poll interval.
    """
    thread = threading.Thread(
        target=functools.partial(srv.serve_forever, poll_interval=POLL_S),
        daemon=True, name=name)
    thread.start()
    return thread
