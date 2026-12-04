"""The operator's live view: one question per line, answered from the bytes the loop already wrote.

`gamebuilder autodiscovery` owns the terminal while it builds, and the only door into it is the
`steer› ` prompt (rule 4). The feed answers *what is happening right now*; the run log answers
*what happened*. Nothing answered the question an operator actually types into a run at 04:00:

    is it working, on what, with how much time and how much box left — and what did it just refuse?

This module renders that from sources that already exist and are already believed: the beat the loop
last claimed (`core/activity.py`, checked against `/proc` and its own age), the team's cost ledger,
the roadmap, the run log's refusals, the host probe, the one GPU seat. It boots nothing, buys no
completion, takes no seat, and decides nothing: no gate, bar, ledger or role scope may import it,
which `tests/test_cli_lane.py` asserts by source scan.

Two rules it exists to keep:

* **A display line states facts and may not raise.** Every read is wrapped; a source that cannot be
  read prints `unknown (why)`, never a flattering zero and never a traceback (rule 8: a read may
  not manufacture its subject; a display line may not cost a run).
* **One fact, one voice, one label.** The lines are keyed (`run`, `box`, `spent`, `queue`, `open`,
  `refused`, `last`), so the same sentence is never rendered twice in two wordings by two callers.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

from .core.activity import read_journal
from .core.cycle import TOOL_PHASE

__all__ = ["Console", "render", "STALE_S"]

#: A beat older than this is not a claim that work is happening; it is a run that went quiet.
STALE_S = 90.0


def _safe(fn: Callable[[], Any], default: Any = None) -> Any:
    """A console line may not cost a run: an unreadable source becomes `unknown`, and says so."""
    try:
        return fn()
    except Exception:                                              # noqa: BLE001 - a display line
        return default


class Console:
    """Assembles the operator's `/status` snapshot from the live objects the run already has.

    Everything arrives as an *object to read*, never as a permission to act: the console holds no
    registry, calls no factory method, and cannot reach a scope. `autopilot`/`factory`/`metrics` are
    zero-arg getters because the run builds them after the input lane opens.
    """

    def __init__(self, *, workspace: Path | str, runlog: Any = None,
                 autopilot: Callable[[], Any] = lambda: None,
                 metrics: Callable[[], Any] = lambda: None,
                 clock: Callable[[], float] = time.time) -> None:
        self.workspace = Path(workspace).expanduser()
        self.runlog = runlog
        self._autopilot = autopilot
        self._metrics = metrics
        self.clock = clock

    # ------------------------------------------------------------------ public
    def lines(self) -> list[str]:
        """The snapshot, one line per fact, in the order an operator reads them."""
        ap = _safe(self._autopilot)
        out = [self._line_run(ap), self._line_box(), self._line_spent(), self._line_queue(ap)]
        out += [self._line_open(), self._line_refused(), self._line_last()]
        return [ln for ln in out if ln]

    def render(self) -> str:
        """`lines()` as one string: what the input lane writes when you type `/status`."""
        rows = self.lines()
        if not rows:
            return ("  nothing to report yet — the run is still booting (no beat, no ledger, "
                    "nothing queued)\n")
        return "".join("  " + ln + "\n" for ln in rows)

    # ------------------------------------------------------------------ halves
    def _line_run(self, ap: Any) -> str:
        """One line: what the run claims, checked against the box, plus the session's own clock.

        The clock half is reported even when the beat is missing or unreadable — a session that is
        burning its budget is a fact the operator needs *most* when the beat has gone stale, and
        returning early here would make the line silently disappear exactly when it matters.
        """
        bits: list[str] = []
        act = _safe(lambda: read_journal(self.workspace, clock=self.clock))
        if act is None or not act.available:
            bits.append("unknown — " + (_flat(getattr(act, "why", "")) or "no live record"))
            bits += self._clock_bits(ap)
            return _kv("run", *bits)
        beat = act.beat or {}
        claim = _flat(beat.get("text") or beat.get("title") or "")
        if act.stale or act.pid_alive is False:
            # A killed run reads as *went quiet*, never as *working* — rule 16's whole point.
            bits.append(f"went quiet {max(0.0, act.age_s):.0f}s ago"
                        + (f" (last claim: {_cut(claim, 56)})" if claim else ""))
        elif claim:
            bits.append(_cut(claim, 78))
        else:
            bits.append("running" if act.running else "idle")
        role = _flat(beat.get("role") or "")
        if role:
            bits.append(f"role {role}"
                        + (f" · phase {TOOL_PHASE[role]}" if role in TOOL_PHASE else ""))
        if act.tool_running:
            bits.append(f"tool {beat.get('tool')}")
        feat = _flat(beat.get("feature") or "")
        if feat:
            bits.append(f"feature {feat}")
        bits += self._clock_bits(ap)
        n = _safe(lambda: len(getattr(ap, "outcomes", []) or []))
        if n:
            bits.append(f"{n} feature outcome(s)")
        return _kv("run", *bits)

    def _clock_bits(self, ap: Any) -> list[str]:
        """The session's clock, in the numbers the loop computed it from (`factory._run_role`
        publishes both). A role that dies at a *round* second died at a budget, and rule 15's
        denominator had never been written down anywhere an operator could see it."""
        left = _safe(lambda: getattr(ap, "_role_deadline_left", None))
        total = _safe(lambda: getattr(ap, "_role_minutes", None))
        if isinstance(left, (int, float)) and isinstance(total, (int, float)) and total:
            return [f"session clock {max(0.0, float(left)):.0f}s of {float(total) * 60.0:.0f}s"]
        return []

    def _line_box(self) -> str:
        from .host.dgx import HostProbe                        # measured now, at the moment of asking
        from .safety.gpu import GATE

        st = _safe(lambda: HostProbe().state())
        if st is None:
            return _kv("box", "unknown — the probe could not be read")
        parts: list[str] = []
        for attr, label, unit in (("mem_available_gib", "mem", "GiB"),
                                  ("gpu_temp_c", "gpu", "°C"),
                                  ("power_draw_w", "draw", "W")):
            v = getattr(st, attr, -1.0)
            parts.append(f"{label} {v:.1f}{unit}" if isinstance(v, (int, float)) and v >= 0
                         else f"{label} unknown")
        inflight = _safe(lambda: int(GATE.completions_inflight()), None)
        parts.append(f"completions {inflight}" if isinstance(inflight, int) else "completions unknown")
        holder = _safe(lambda: str(GATE.holder() or ""), "")
        parts.append(f"seat busy ({_cut(holder, 22)})" if holder else "seat free")
        if getattr(st, "missing", None):
            parts.append(f"probes missing: {_cut(', '.join(map(str, st.missing)), 40)}")
        return _kv("box", *parts)

    def _line_spent(self) -> str:
        m = _safe(self._metrics)
        s = _safe(lambda: m.summary()) if m is not None else None
        if not s:
            return _kv("spent", "unknown — no cost ledger written yet")
        tok = s.get("tokens")
        bits = [f"{int(s.get('sessions') or 0)} session(s)",
                f"{int(s.get('tool_calls') or 0)} call(s)",
                f"{int(s.get('reads') or 0)} read(s)"]
        bits.append(f"{int(tok):,} tok" if isinstance(tok, int) and tok
                    else ("tokens unknown — the endpoint reported no usage" if tok is None
                          else "0 tok"))
        boots = s.get("engine_passes")
        bits.append(f"{int(boots)} boot(s)" if isinstance(boots, int) else "boots unknown")
        moves = s.get("moves") or {}
        if moves:
            bits.append("escalated " + ", ".join(f"{k}×{v}" for k, v in sorted(moves.items())))
        return _kv("spent", *bits)

    def _line_queue(self, ap: Any) -> str:
        ledger = _safe(lambda: getattr(ap, "ledger", None))
        if ledger is None:
            return _kv("queue", "unknown — no roadmap")
        stats = _safe(lambda: ledger.stats()) or {}
        nxt = _safe(lambda: ledger.next())
        bits = [f"{stats.get('open', 'unknown')} open", f"{stats.get('done', 'unknown')} done"]
        if getattr(nxt, "title", ""):
            bits.append(f"next {_cut(str(nxt.title), 52)}")
        else:
            bits.append("nothing queued — the backlog generator has produced nothing yet")
        return _kv("queue", *bits)

    def _line_open(self) -> str:
        """What the loop could not settle, as *work it owns* — never as a request for a human."""
        from .core.livelock import LivelockLedger

        led = _safe(lambda: LivelockLedger(self.workspace, clock=self.clock))
        rows = _safe(lambda: led.unresolved()) or []
        if not rows:
            return ""
        first = rows[0] if isinstance(rows[0], dict) else {}
        target = _cut(_flat(first.get("target")), 40)
        lane = _flat(first.get("lane"))
        return _kv("open", f"{len(rows)} unresolved block(s)"
                          + (f" — latest {lane or 'lane?'} {target}".rstrip() if target else "")
                          + "; the loop re-tries these at the next boundary")

    def _line_refused(self) -> str:
        rows = self._tail(400)
        kinds: list[str] = []
        for r in rows:
            if str(r.get("level") or "") not in ("warning", "error"):
                continue
            kind = str(r.get("kind") or "").strip()
            text = _cut(_flat(r.get("text") or r.get("event")), 46)
            if not text:
                continue
            kinds.append((f"[{kind}] " if kind else "") + text)
            if len(kinds) >= 3:
                break
        return _kv("refused", *kinds) if kinds else ""

    def _line_last(self) -> str:
        rows = self._tail(6)
        lines = [_cut(_flat(r.get("text") or r.get("event")), 46)
                 for r in rows if (r.get("text") or r.get("event"))]
        return _kv("last", *(lines[-4:])) if lines else ""

    def _tail(self, n: int) -> list[dict[str, Any]]:
        """The newest rows of the run log's machine plane — bounded, torn lines dropped."""
        path = _safe(lambda: Path(self.runlog.paths.machine))
        if not path or not path.is_file():
            return []
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - 128_000))
                blob = fh.read()
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for line in blob.splitlines()[-n:]:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue                                     # a torn line is dropped, never guessed
        return out


# ------------------------------------------------------------------------ render
def render(snapshot: dict[str, Any]) -> list[str]:
    """Turn an already-measured snapshot into lines. Separate so a test can hand it facts."""
    return [f"{k}: {v}" for k, v in (snapshot or {}).items() if str(v or "").strip()]


def _kv(label: str, *bits: Any) -> str:
    return f"{label}: " + " · ".join(str(b) for b in bits if str(b or "").strip())


def _flat(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split())


def _cut(text: Any, n: int) -> str:
    text = _flat(text)
    return text if len(text) <= n else text[:max(1, n - 1)] + "…"
