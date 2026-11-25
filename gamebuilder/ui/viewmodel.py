"""One read model for every operator screen — the CLI and the console render the same bytes.

Why this exists (v2.0): `gamebuilder status|gaps|objective|host|evidence|snapshot|steer` each
already read one part of the truth. A UI that re-derives any of those facts is a second
implementation of it, which is a second thing that can be wrong — and the console is exactly the
place where a plausible number beats a true one, because nobody sees the query behind it. So the
console asks the same questions, in the same order, through here.

Two rules are load-bearing, both from AGENTS.md:

* **read-only, and it may not manufacture what it reports** (rule 8). No GDD seeding, no
  `gaps.json`, no directories, no quarantining a corrupt ledger — a diagnostic that creates the
  thing it then reports on is how `status` used to print `GDD ok` about a file it had just
  invented. When a file is unreadable the section says so; when it does not exist, that is a fact
  about the project, not a bug to fix.
* **never take the scarce resources**. No engine pass, no inference call, no device seat. Rows
  about the GPU come from the watchdog's and the seat's own report, not from a probe that
  contends with them. The host numbers come from `/proc` and one cached `nvidia-smi`.

Absence is stated as `unknown`, never as zero — the rule the scheduler lane is built on. A screen
that shows `0 structural errors` when no scan has ever run is a broken game wearing a green badge.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

#: The word a screen must show when nobody measured the thing. Never 0, never "".
UNKNOWN = "not measured"

#: Sections in the order the console renders them. `status` first: "what is this box running at"
#: is the first question an operator asks, and the answer is already on `gamebuilder status`.
SECTIONS = ("live", "status", "host", "roadmap", "gaps", "objective", "evidence", "checkpoints",
            "steer", "team")


@dataclass
class Section:
    """One panel: what was read, from where, and what could not be read."""

    name: str
    source: str = ""
    ok: bool = True
    missing: str = ""                       # named reason when the source could not be read
    rows: list[tuple[str, Any]] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)

    def row(self, label: str, value: Any) -> None:
        self.rows.append((label, value))

    def note_unknown(self, *fields: str) -> None:
        self.unknown.extend(fields)

    def to_dict(self) -> dict[str, Any]:
        return {"source": self.source, "ok": self.ok, "missing": self.missing,
                "rows": {k: v for k, v in self.rows}, "unknown": self.unknown}


@dataclass
class RunModel:
    workspace: Path
    built_at: float
    sections: dict[str, Section] = field(default_factory=dict)

    def get(self, name: str) -> Section:
        return self.sections.get(name) or Section(name, ok=False, missing="not collected")

    def to_dict(self) -> dict[str, Any]:
        return {"workspace": str(self.workspace), "built_at": self.built_at,
                "sections": {k: v.to_dict() for k, v in self.sections.items()}}

    # ------------------------------------------------------------------ build
    @classmethod
    def build(cls, workspace: Path | str, *, include: tuple[str, ...] = SECTIONS,
              harness: Any = None, host: Any = None) -> "RunModel":
        ws = Path(workspace).expanduser().resolve()
        model = cls(workspace=ws, built_at=time.time())
        art = ws / ".gamebuilder"
        builders: dict[str, Callable[[], Section]] = {
            "live": lambda: _live(ws),
            "status": lambda: _status(ws, harness),
            "host": lambda: _host(host),
            "roadmap": lambda: _roadmap(art / "roadmap.json"),
            "gaps": lambda: _gaps(art / "gaps.json"),
            "objective": lambda: _objective(ws),
            "evidence": lambda: _evidence(art / "evidence.jsonl"),
            "checkpoints": lambda: _checkpoints(art),
            "steer": lambda: _steer(ws),
            "team": lambda: _team(art / "run_metrics.jsonl"),
        }
        for name in include:
            fn = builders.get(name)
            if fn is None:
                model.sections[name] = Section(name, ok=False, missing="no such section")
                continue
            try:
                model.sections[name] = fn()
            except Exception as exc:                        # noqa: BLE001 - a blind panel, not a
                model.sections[name] = Section(name, ok=False,   # dead screen: a read that throws
                                               missing=f"read failed: {exc}")
                log.debug("view model: section %s failed", name, exc_info=True)
        return model


# ------------------------------------------------------------------ helpers

def _read_json(path: Path) -> tuple[dict | None, str]:
    """Parse without touching: a corrupt ledger is reported, never quarantined here. The loop's
    own loaders keep the `.corrupt` dance — a screen that renames files is not a screen."""
    if not path.is_file():
        return None, f"{path.name} does not exist"
    try:
        return json.loads(path.read_text(encoding="utf-8")), ""
    except (OSError, ValueError) as exc:
        return None, f"{path.name} is unreadable ({exc}); the loop quarantines it, this screen " \
                     f"only reports it"


def _live(ws: Path) -> Section:
    """What the loop is doing this second, from the journal the loop itself wrote.

    Read-only and seat-free: it opens two small files and the offline index. A run that has never
    happened is reported as *nothing is running*, never as a spinner or a confident zero, and the
    terminal board and the cockpit show the same sentence because they call the same function.
    """
    from .live import live_view

    art = ws / ".gamebuilder" / "live"
    sec = Section("live", source=str(art / "beat.json"))
    view = live_view(ws, limit=14)
    if not view["available"]:
        sec.ok, sec.missing = False, view["why"] or "nothing is running and nothing has been recorded"
        return sec
    sec.row("state", view["phase"])
    sec.row("right now", view["headline"])
    if view["subline"]:
        sec.row("on", view["subline"])
    if view["role"]:
        sec.row("held for", f"{view['role_age_s']:.0f}s this role"
                + (f", {view['tool_age_s']:.0f}s on the step" if view["tool"] else ""))
    if view["waiting"]:
        sec.row("waiting on", f"{view['waiting']['reason']}"
                              f" ({view['waiting']['age_s']:.0f}s ago)"
                              + (" — that reason has expired" if view["waiting"]["stale"] else ""))
    for row in view["tail"][:5]:
        sec.row(row["at"], row["say"] + (f" ({row['dur_s']:.1f}s)" if row["dur_s"] else ""))
    # the same sentence the cockpit draws as a picture, in the two screens' shared words
    if view.get("shot_count"):
        newest = view["shots"][0]
        sec.row("pictures", f"{view['shot_count']} taken — newest: {newest['caption']}"
                           + (" · looked at" if newest["looked"] else " · nobody has looked yet"))
    elif view.get("shot_reason"):
        sec.row("pictures", view["shot_reason"])
    if view["torn"]:
        sec.row("torn lines", view["torn"])
    sec.note_unknown(*(["right now"] if view["phase"] == "idle" else []))
    return sec


def _status(ws: Path, harness: Any) -> Section:
    from ..harness import Harness

    sec = Section("status", source="harness status snapshot")
    own = harness is None
    h = harness if harness is not None else Harness.build(workspace=ws, mcp_enabled=False,
                                                read_only=True)
    try:
        s = h.status_snapshot()
    finally:
        if own:
            h.shutdown()
    for key in ("engine", "model", "endpoint", "session"):
        sec.row(key, s.get(key, UNKNOWN))
    sec.row("memory", f"{s.get('available_gib', -1):.1f} GiB free of "
                      f"{s.get('total_gib', -1):.0f} → {s.get('level', UNKNOWN)}")
    sec.row("context", f"{s.get('ctx_tokens', 0):,}/{s.get('context_limit', 0):,} "
                       f"({s.get('ctx_pct', 0.0):.1f}% {s.get('ctx_source', UNKNOWN)})")
    gpu_util = s.get("gpu_util", -1.0)
    sec.row("gpu", (UNKNOWN if gpu_util < 0 else f"{gpu_util:.0f}% {s.get('gpu_note', '')}")
            + (f" · seat held by {s['gpu_holder']}" if s.get("gpu_holder") else ""))
    sec.row("tools", s.get("tools", UNKNOWN))
    sec.row("progress", f"{s.get('milestones', 0)} milestones · {s.get('assets', 0)} assets · "
                        f"GDD {'ok' if s.get('gdd') else 'missing'}")
    if s.get("halted"):
        sec.row("breaker", "halted — the same error came back twice")
    if float(gpu_util) < 0:
        sec.note_unknown("gpu")
    return sec


def _host(host: Any) -> Section:
    from ..host.dgx import probe as host_probe

    p = host if host is not None else host_probe()
    st = p.state()
    sec = Section("host", source="host/dgx (cached nvidia-smi + /proc)")

    def num(v: float, unit: str = "") -> Any:
        return UNKNOWN if v is None or v < 0 else f"{v:.1f}{unit}"

    sec.row("board", f"{st.board} ({st.arch or UNKNOWN})")
    sec.row("mem", f"available {num(st.mem_available_gib, ' GiB')} of "
                   f"{num(st.mem_total_gib, ' GiB')}")
    sec.row("psi_some_avg10", st.psi_some_avg10)
    sec.row("gpu", f"util {UNKNOWN if st.gpu_util_pct < 0 else f'{st.gpu_util_pct:.0f}%'} · "
                   f"temp {UNKNOWN if st.gpu_temp_c < 0 else f'{st.gpu_temp_c:.0f}°C'}")
    sec.row("inference", "resident" if st.inference_resident else "not resident",)
    sec.row("completions in flight", st.completions_inflight)
    sec.row("seat", st.seat_holder or "free")
    sec.note_unknown(*(st.missing or ()))
    return sec


def _roadmap(path: Path) -> Section:
    from ..core.roadmap import Feature

    raw, why = _read_json(path)
    sec = Section("roadmap", source=str(path))
    if raw is None:
        # "no roadmap" is not "no work": one is a project nobody has briefed, the other is a
        # team with nothing to do. Showing 0/0 for both would be the same lie twice.
        sec.ok, sec.missing = False, why or "no roadmap yet — nothing has been planned"
        return sec
    feats = [Feature.from_dict(d, i) for i, d in enumerate(raw.get("features") or [])
             if isinstance(d, dict)]
    done = [f for f in feats if f.status == "done"]
    blocked = [f for f in feats if f.status == "blocked"]
    nxt = next((f for f in feats if f.open), None)
    sec.row("seed", raw.get("seed") or UNKNOWN)
    sec.row("features", f"{len(feats)} known · {len(done)} done · {len(blocked)} blocked")
    sec.row("next", nxt.label() if nxt else "nothing open")
    if feats and not done:
        sec.row("first commit", UNKNOWN)
    return sec


def _gaps(path: Path) -> Section:
    from ..core.gaps import GapLedger

    sec = Section("gaps", source=str(path))
    raw, why = _read_json(path)
    if raw is None:
        # Absence here is not "no open questions" — it means no run has ever opened one. The
        # difference is the whole content of the screen.
        sec.ok, sec.missing = False, why or "nothing is queued up to find out yet"
        return sec
    led = GapLedger(path.parent)
    led.load()
    st = led.stats()
    for key in ("open", "blocked", "settled", "retired", "total"):
        sec.row(key, st.get(key, UNKNOWN))
    if st.get("torn"):
        sec.row("torn lines", st["torn"])
    head = led.open_gaps(3)
    sec.row("next question", f"{head[0].kind} · {head[0].subject}" if head else "nothing open")
    return sec


def _objective(ws: Path) -> Section:
    """The same measurement `gamebuilder objective` prints — via `measure()`, `Spine` and
    `ObjectiveBook.scorecard`, the three objects that own those facts — but wired without the
    loaders that quarantine a corrupt ledger. A screen may report a torn file; only the loop may
    move it."""
    from ..core.evidence import LEDGER_FILE, EvidenceLedger
    from ..core.objective import ObjectiveBook, Spine, measure
    from ..core.roadmap import Feature

    sec = Section("objective", source=".gamebuilder/objective.json + the measured index")
    art = ws / ".gamebuilder"
    try:
        records = EvidenceLedger(art / LEDGER_FILE).records()
    except Exception:                                     # noqa: BLE001 - a panel, not a crash
        records = []
    scan = None
    try:
        from ..tools.godot_project import scan_project    # offline: no engine, no seat, no tokens
        if (ws / "project.godot").is_file():
            scan = scan_project(ws)
    except Exception:                                     # noqa: BLE001 - "no project" ≠ "broken"
        scan = None
    raw, _why = _read_json(art / "roadmap.json")
    features = [Feature.from_dict(d, i)
                for i, d in enumerate((raw or {}).get("features") or []) if isinstance(d, dict)]
    try:
        idx = measure(art, records=records, scan=scan, features=features,
                      ledger_path=str(art / LEDGER_FILE))
    except Exception as exc:                              # noqa: BLE001
        sec.ok, sec.missing = False, f"index could not be measured: {exc}"
        return sec
    spine = Spine(idx)
    book = ObjectiveBook(art)
    book.load()
    sc = book.scorecard(idx)
    sec.row("index", idx.summary())
    sec.row("how playable", f"{spine.score:.0%} of the ladder held · next: "
                    + (spine.first_open.title if spine.first_open else "nothing left to climb"))
    sec.row("targets", f"{len(book.targets)} in force · {len(sc['met'])} met · "
                       f"{len(sc['missed'])} missed · {len(sc['unmeasured'])} unmeasured")
    if not book.targets:
        sec.row("criteria agreed", "none — meeting nothing is not meeting everything")
    if idx.unknown:
        sec.note_unknown(*idx.unknown)
    return sec


def _evidence(path: Path) -> Section:
    from ..core.evidence import EvidenceLedger

    sec = Section("evidence", source=str(path))
    if not path.is_file():
        sec.ok, sec.missing = False, "nothing has been checked yet — until a run actually happens and leaves a log, " \
                                      "nothing here is backed by proof"
        return sec
    led = EvidenceLedger(path)
    recs = led.records(5)
    sec.row("records", len(recs))
    last = led.latest()
    sec.row("latest", (f"{last.feature} · {last.sha[:9] if last.sha else 'unbound'} · "
                       f"{'green' if last.green else 'NOT green'}") if last else UNKNOWN)
    stale = [(rec, problems) for rec, problems in led.audit(5) if problems]
    if stale:
        sec.row("drifted", f"{len(stale)} record(s) whose file has moved or gone")
    if last is not None and not last.green:
        sec.row("why not green", "; ".join(last.reasons[:3]) or "the capture did not pass")
    return sec


def _checkpoints(art: Path) -> Section:
    from ..tools.git_manager import checkpoint_rows

    sec = Section("checkpoints", source=str(art / "checkpoints.jsonl"))
    rows = checkpoint_rows(art)
    if not rows:
        sec.ok, sec.missing = False, "no checkpoint recorded — nothing to roll back to"
        return sec
    last = rows[-1]
    sec.row("recorded", len(rows))
    sec.row("newest", f"{last.get('id')} {str(last.get('sha'))[:9]} · "
                      f"{last.get('files', UNKNOWN)} files · "
                      f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(last.get('ts') or 0))}")
    return sec


def _steer(ws: Path) -> Section:
    from ..core.steer import SteerInbox

    sec = Section("steer", source=str(ws / ".gamebuilder" / "steer.jsonl"))
    try:
        q = SteerInbox(ws).queue_state()
    except Exception as exc:                            # noqa: BLE001
        sec.ok, sec.missing = False, f"inbox unreadable: {exc}"
        return sec
    if not q.get("total"):
        sec.ok, sec.missing = False, "nothing posted — the loop is building what it was told to"
        return sec
    sec.row("pending", q.get("pending", 0))
    sec.row("delivered", q.get("delivered", 0))
    return sec


def _team(ledger: Path) -> Section:
    from ..core.metrics import RunMetrics

    sec = Section("team", source=str(ledger))
    if not ledger.is_file():
        # "no ledger" and "a ledger that bills nothing" are different facts: one is a project no
        # run has touched, the other is a run that never billed itself. Both read as 0 otherwise.
        sec.ok, sec.missing = False, "no run has billed itself yet — the team has not built this project"
        return sec
    s = RunMetrics(ledger).summary()
    if not s:
        sec.ok, sec.missing = False, "nothing has been billed yet"
        return sec
    for key in sorted(s):
        sec.row(key, s[key])
    return sec
