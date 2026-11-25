"""The operator's cockpit — a localhost instrument panel for a run that is building without you.

Why this exists (v2.0, the 0→100 question). `gamebuilder factory` is an unattended team: hours of
role sessions, engine passes and tokens, with no terminal attached. The single-shot commands answer
"what does this artefact say"; what a builder actually needs while the loop runs is one screen that
answers **how far along is the game, what is it doing right now, what is it waiting for, and what is
it costing me** — in the box's own units (one GPU seat, four inference slots, a memory floor).

The design is not a generic dashboard, because the facts are not generic:

* **the ascent**, not a progress bar: the spine's seven rungs, each drawn *lit*, *red*, or
  *hollow-and-dashed*. Hollow means nobody measured it, and it is never counted as either held or
  failed — the AGENTS.md rule "absence is unknown, never zero" made visible, because a game that is
  0% measured and a game that is 0% good must not look the same.
* **the seat**, not a spinner: the panel shows who holds the one GB10 device seat, for how long, and
  which of the model's four slots are busy — so "why is the loop quiet" is a legible state instead of
  an apparently hung process.
* **the bill**, not a count of commits: tokens and read-share per feature, from the team's own
  `run_metrics.jsonl`, the numbers that say whether a session earned its keep.

Three rules this file is built to make unbreakable, each asserted in `tests/test_ui_web.py`:

1. **it is a caller, not a control plane.** The only executable surface is the `ACTIONS` table
   shared with the terminal console, and every action is an argv list handed to `cli.main()` — so the
   guard, the jail, the watchdog admission, the one seat and the journal are still in front of it.
   There is no route that takes an argv, a command or a path from the browser, and the table has no
   route to push, rollback or the shell lane.
2. **it is a reader.** Polling the panel writes zero bytes into the project. A screen that
   manufactures its own subject (the `status`/GDD mistake) is worse than no screen.
3. **it stays on the box.** Bound to loopback, refused at construction otherwise; a per-launch token
   on every request, so a page open in the operator's browser cannot be coerced into driving the
   harness; artefact reads go through the workspace jail and refuse traversal and symlink escapes.

Strictly headless, still: the box opens no window and needs no display. It serves bytes; the
operator's own browser draws them. No dependencies, no CDN, no external font — the page is one
self-contained document, which is also what makes it work over SSH with no internet on the Spark.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from .console import ACTIONS, Console

#: Where the panel lives. Loopback only, and `serve()` refuses any other bind address: this is a
#: control surface for the box, not a web service, and the actions it can take are real ones.
LOOPBACK = "127.0.0.1"
DEFAULT_PORT = 8765

#: Artefacts the drawer will show you, in the order a builder reads them. Anything outside the
#: project is refused by the jail regardless of this list; the list only orders the index.
ARTEFACT_DIRS = ("logs", "frames", "env", "playtest", "acceptance", "assets", "gaps", "vendor")

#: A file the drawer will hand over, in full. Bigger than this and it says so instead of hanging
#: the browser on a 40 MB engine log.
MAX_ARTEFACT_BYTES = 400_000


#: The operator's control surface, in the vocabulary every gamer already has: a controller.
#:
#: This is not decoration. A builder opening a cockpit at 2am should not have to read a dashboard to
#: find out what they can do — a game answers that question with one screen of controller and a
#: legend, and so does this. The layout is Xbox-flavoured (A low, B right, X left, Y high) because
#: that is the muscle memory people already have, and the face buttons carry the four things that
#: matter while a run is going: build, refresh, claims, objective.
#:
#: Two rules keep the picture honest, both asserted in `tests/test_ui_web.py`:
#:
#: * **every control drawn does something.** Each binding names either a real key from the console's
#:   `ACTIONS` table (`kind="action"`, fired through `cli.main()`) or a client-side panel movement
#:   (`kind="nav"`). A control with no behaviour behind it is a prop, and a prop in an instrument is
#:   a lie about capability — the same rule that keeps a frame from being believed unreviewed.
#: * **every action the harness offers is reachable from the pad.** The check runs both ways, as
#:   `CLI_ONLY` does for the parser: a key that exists but is unbound is a feature nobody finds.
@dataclass(frozen=True)
class Binding:
    """One control on the pad: what it is called, what it does, and where it is drawn.

    The coordinates travel with the binding rather than living in a geometry table inside the page,
    so the browser has no drawing vocabulary of its own either: a control the server does not place
    does not exist, and a control it places cannot fail to be wired. That is the same rule as the
    bindings, extended to the picture.
    """

    button: str            # the label printed on the pad
    caption: str           # what it does, in the operator's words
    key: str               # an ACTIONS key, or one of the NAV_ bindings below
    x: int = 0             # viewBox space (0-440 × 0-250)
    y: int = 0
    r: int = 0             # non-zero = a round face button; zero = a shoulder/pill
    kind: str = "action"   # "action" fires a key through the CLI; "nav" moves the panel
    tone: str = "look"     # "go" | "look" | "talk" — colour carries meaning, never decoration
    composer: bool = False  # opens the note box first (a steer with no sentence is a no-op)


NAV_PREV, NAV_NEXT, NAV_UP, NAV_DOWN, NAV_MENU, NAV_READOUT = (
    "nav-prev", "nav-next", "nav-up", "nav-down", "nav-menu", "nav-readout")

PAD: tuple[Binding, ...] = (
    # face buttons, Xbox-flavoured: A low, B right, X left, Y high
    Binding("A", "run the next feature", "1", 322, 158, 21, tone="go"),
    Binding("B", "refresh the board", "r", 358, 126, 21, tone="go"),
    Binding("X", "what the queue settles next", "3", 286, 126, 21, tone="look"),
    Binding("Y", "what 'better' currently means", "4", 322, 94, 21, tone="look"),
    # shoulders and triggers: the two reads you check most, and the one control that costs nothing
    Binding("L1", "what the box will afford", "5", 104, 52, tone="look"),
    Binding("R1", "the team's own bill", "7", 336, 52, tone="look"),
    Binding("L2", "the evidence behind the claim", "6", 92, 24, tone="talk"),
    Binding("R2", "talk to the running loop", "2", 348, 24, tone="talk", composer=True),
    # d-pad: move around the board
    Binding("▲", "scroll up", NAV_UP, 110, 96, tone="look", kind="nav"),
    Binding("▼", "scroll down", NAV_DOWN, 110, 152, tone="look", kind="nav"),
    Binding("◀", "previous panel", NAV_PREV, 82, 124, tone="look", kind="nav"),
    Binding("▶", "next panel", NAV_NEXT, 138, 124, tone="look", kind="nav"),
    # centre row
    Binding("SELECT", "fold the dense readout", NAV_READOUT, 208, 128, tone="look", kind="nav"),
    Binding("START", "the menu — run anything", NAV_MENU, 236, 128, tone="talk", kind="nav"),
)


class Refused(Exception):
    """A refusal with the reason in it — the browser gets the sentence, not a stack trace."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status, self.reason = status, reason


# --------------------------------------------------------------------------- the read side

class Cockpit:
    """Everything the panel shows, assembled from the objects that already own those facts.

    Injected in tests: `model_factory`, `runner` and `seat` exist so a test can drive the exact same
    code path without booting an engine, calling the model or waiting on a real loop. What is *not*
    injectable is the action table — the panel has no vocabulary of its own.
    """

    def __init__(self, workspace: Path | str, *, runner: Callable[[list[str]], int] | None = None,
                 model_factory: Callable[[Path], Any] | None = None,
                 seat: Callable[[], dict[str, Any]] | None = None) -> None:
        self.ws = Path(workspace).expanduser().resolve()
        self.console = Console(self.ws, runner=runner, model_factory=model_factory)
        self._seat = seat
        self._lock = threading.Lock()
        self._busy: str = ""
        self.last_action: dict[str, Any] = {}
        #: per-launch secret, printed once by `gamebuilder console --serve`
        self.token = secrets.token_urlsafe(16)

    # ------------------------------------------------------------------ state
    def state(self) -> dict[str, Any]:
        """One snapshot: the model, the ascent, the seat, the bill. Reads only."""
        model = self.console.snapshot()
        return {
            "workspace": str(self.ws),
            "built_at": model.built_at,
            "sections": {name: sec.to_dict() for name, sec in model.sections.items()},
            "studio": self._studio(),
            "next": self._next_action(),
            "showcase": self._showcase(),
            "momentum": self._momentum(),
            "ascent": self._ascent(model),
            "seat": self._seat_state(),
            "bill": self._bill(model),
            "actions": [{"key": a.key, "label": a.label, "argv": list(a.argv),
                         "section": a.section} for a in ACTIONS if a.key != "r"],
            # the pad travels with the state, so the client never has a vocabulary of its own
            "pad": [{"button": b.button, "caption": b.caption, "key": b.key, "kind": b.kind,
                     "composer": b.composer, "tone": b.tone,
                     "x": b.x, "y": b.y, "r": b.r} for b in PAD],
            "last_action": self.last_action,
            "busy": self._busy,
        }

    # ------------------------------------------------------- the inviting side of the read model
    #
    # A builder who has to decode a wall of key/value rows before they can see that the game is
    # getting better will stop opening the panel. So the state leads with the four things that make
    # the next decision obvious — what the game can do, what the next move is, what the last ones
    # produced, and whether the run has momentum — and the dense readout sits underneath it. None of
    # it is decoration: every string here comes off the same ledgers the panels below read, and
    # where a lane has not produced something, the answer is the word "not yet", never a blank.

    def _studio(self) -> dict[str, Any]:
        title, seed = "", ""
        bible = self.ws / ".gamebuilder" / "art_bible.json"
        if bible.is_file():
            try:
                doc = json.loads(bible.read_text(encoding="utf-8"))
                title, seed = str(doc.get("title") or ""), str(doc.get("seed") or "")
            except (OSError, ValueError):
                pass
        if not title:
            gdd = self.ws / "docs" / "GDD.md"
            if gdd.is_file():
                for line in gdd.read_text(encoding="utf-8", errors="replace").splitlines()[:8]:
                    if line.startswith("#"):
                        title = line.lstrip("# ").strip()
                        break
        return {"title": title or self.ws.name, "seed": seed, "dir": str(self.ws)}

    def _next_action(self) -> dict[str, Any]:
        """One next move, in the builder's language, with the key that performs it.

        Read through the object the loop itself consults — `Roadmap.next()` — so the button and the
        factory can never point at different pieces of work. And never by guessing at an API: the
        first draft called `Roadmap.load_or_default()`, which does not exist, swallowed its own
        `AttributeError`, and the panel then told every planned project it had nothing queued. A
        screen that fails quietly into "nothing here" is worse than one that says it could not read.

        An empty `key` means no button. A control that is guaranteed to fail is not a control.
        """
        from ..core.roadmap import Roadmap

        path = self.ws / ".gamebuilder" / "roadmap.json"
        try:
            ledger = Roadmap(path, repair_on_corrupt=False)        # reader mode: a torn file stays put
            pick = ledger.next()
            planned = bool(ledger.features)
            # A file that is there and yielded nothing is *torn*, not empty — and "the plan is torn"
            # must never render as "nothing is planned", which is the same lie as a zero for a metric
            # nobody probed. The reader never quarantines; it says what it could not read.
            if path.is_file() and not planned and not (getattr(ledger, "seed", "") or "").strip():
                return {"label": "the plan could not be read",
                        "detail": ".gamebuilder/roadmap.json exists but yielded no features — "
                                  "it is torn, not empty",
                        "command": f"gamebuilder roadmap --dir {self.ws}", "key": "", "done": False}
        except Exception as exc:                                  # noqa: BLE001 - report, never guess
            return {"label": "the plan could not be read", "detail": f"{type(exc).__name__}: {exc}",
                    "command": f"gamebuilder roadmap --dir {self.ws}", "key": "", "done": False}
        if pick is None:
            if planned:
                return {"label": "the plan is built",
                        "detail": "every feature on the ledger is settled; the next brief is a "
                                  "decision, not a button",
                        "command": "", "key": "", "done": True}
            return {"label": "the first brief",
                    "detail": "nothing is planned yet — type the idea yourself",
                    "command": f'gamebuilder factory "<your game idea>" --dir {self.ws}',
                    "key": "", "done": False}
        return {"label": str(getattr(pick, "title", "") or "the next feature"),
                "detail": str(getattr(pick, "detail", "") or "")[:220],
                "command": "", "key": "1", "done": False,
                "feature": str(getattr(pick, "id", "") or ""),
                "status": str(getattr(pick, "status", "planned")),
                "criteria": len(str(getattr(pick, "acceptance", "") or ""))}

    def _showcase(self) -> dict[str, Any]:
        """What the game now looks like and what shipped — the two things that keep a builder here.

        A frame is listed as *looked at* only when `core/vision.review_is_current` says a review
        exists for those exact bytes. A PNG on disk is not evidence that anyone saw it (the evidence
        rule), so an unreviewed frame is labelled as unreviewed rather than shown as a success.
        """
        from ..core.vision import load_review, review_is_current

        frames: list[dict[str, Any]] = []
        root = self.ws / ".gamebuilder" / "frames"
        if root.is_dir():
            shots = [p for p in root.iterdir() if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")]
            for p in sorted(shots, key=lambda q: q.stat().st_mtime, reverse=True)[:6]:
                looked = False
                verdict = ""
                try:
                    looked = review_is_current(p)
                    if looked:
                        doc = load_review(p) or {}
                        verdict = str(doc.get("verdict") or doc.get("grade") or "")
                except OSError:
                    looked = False
                frames.append({"path": str(p.relative_to(self.ws)), "bytes": p.stat().st_size,
                               "mtime": round(p.stat().st_mtime, 1),
                               "looked": bool(looked), "verdict": verdict})
        return {"frames": frames,
                "frames_dir": ".gamebuilder/frames" if root.is_dir() else "",
                "unreviewed": sum(1 for f in frames if not f["looked"])}

    def _momentum(self) -> dict[str, Any]:
        """Streak and cost trend, from the team's own ledger — momentum you can point at."""
        ledger = self.ws / ".gamebuilder" / "run_metrics.jsonl"
        if not ledger.is_file():
            return {"available": False, "why": "no run has billed itself yet"}
        from ..core.metrics import RunMetrics

        events = RunMetrics(ledger).events()
        feats = [e for e in events if e.get("ev") == "feature"]
        done = [f for f in feats if f.get("status") == "done"]
        streak = 0
        for f in reversed(feats):
            if f.get("status") == "done":
                streak += 1
            else:
                break
        # tokens per feature, attributed the same way `_bill` does it
        per_feat, pend = [], 0
        for e in events:
            if e.get("ev") == "role":
                pend += int(e.get("tokens") or 0)
            elif e.get("ev") == "feature":
                per_feat.append(pend)
                pend = 0
        avg = lambda xs: round(sum(xs) / len(xs)) if xs else 0    # noqa: E731 - one-line mean
        return {"available": True, "shipped": len(done), "streak": streak, "features": len(feats),
                "tokens_recent": avg(per_feat[-3:]), "tokens_earlier": avg(per_feat[-6:-3]),
                "skipped": sum(1 for f in feats for _ in (f.get("skipped") or {})),
                "last_sha": (done[-1].get("sha") or "")[:9] if done else ""}

    def _ascent(self, model: Any) -> list[dict[str, Any]]:
        """The 0→100 ladder: one row per spine rung, with the *measured* verdict and nothing else.

        `holds()` returning None is a real third state — nobody has looked — and it is the one a
        progress bar lies about, so it gets its own colour and is excluded from the score the panel
        prints, exactly as `Spine.score` excludes it from the pessimistic reading.
        """
        from ..core.objective import Spine

        sec = model.sections.get("objective")
        rungs: list[dict[str, Any]] = []
        score, next_rung = 0.0, ""
        try:
            idx = _measure(self.ws)
            spine = Spine(idx)
            for stage, held in spine.status():
                rungs.append({"key": stage.key, "title": stage.title, "metric": stage.metric,
                              "state": ("held" if held is True else
                                        "missed" if held is False else "unknown"),
                              "oracle": stage.oracle, "hint": stage.hint})
            score, next_rung = spine.score, (spine.first_open.key if spine.first_open else "")
        except Exception as exc:                            # noqa: BLE001 - a blind rung, not a dead panel
            if sec is not None:
                sec.unknown.append(f"ascent unreadable: {exc}")
        return {"rungs": rungs, "score": score, "next": next_rung,
                "measured": sum(1 for r in rungs if r["state"] != "unknown"),
                "total": len(rungs)}

    def _seat_state(self) -> dict[str, Any]:
        """Who owns the one GPU, and how many of the model's four slots are busy.

        A quiet panel with the seat held is a loop doing a 90-second engine pass; a quiet panel with
        the seat free and nothing running is a loop that stopped. Those must not look alike, which is
        the whole reason this row exists.
        """
        try:
            snap = self._seat() if self._seat else _seat_snapshot()
        except Exception as exc:                            # noqa: BLE001 - blind, never fatal
            return {"holder": "", "held_s": 0.0, "slots": 0, "note": f"seat probe unavailable: {exc}"}
        return {"holder": snap.get("holder") or "", "held_s": float(snap.get("held_s") or 0.0),
                "slots": int(snap.get("completions_inflight") or 0), "note": ""}

    def _bill(self, model: Any) -> dict[str, Any]:
        """The team's own numbers, read back — per feature, with the read-share that says whether
        the shared brief did its job."""
        ledger = self.ws / ".gamebuilder" / "run_metrics.jsonl"
        if not ledger.is_file():
            return {"available": False, "why": "no cost ledger — no run has billed itself yet",
                    "features": []}
        from ..core.metrics import RunMetrics

        events = RunMetrics(ledger).events()
        # A feature row is appended when the feature *ends*, and the role rows are billed while it
        # runs — so the tokens belong to the roles that came before the row, not to the row itself.
        # Reading `feature.tokens` would print 0 for every feature ever built, which is the exact
        # kind of confident zero this project refuses.
        rows, pend = [], {"tokens": 0, "reads": 0, "turns": 0, "sessions": 0}
        for e in events:
            if e.get("ev") == "role":
                pend["tokens"] += int(e.get("tokens") or 0)
                pend["reads"] += int(e.get("reads") or 0)
                pend["turns"] += int(e.get("turns") or 0)
                pend["sessions"] += 1
            elif e.get("ev") == "feature":
                rows.append({"feature": e.get("title") or e.get("feature") or "?",
                             "status": e.get("status") or "?",
                             "tokens": pend["tokens"], "reads": pend["reads"],
                             "turns": pend["turns"] or int(e.get("turns") or 0),
                             "sessions": pend["sessions"],
                             "tool_calls": int(e.get("tool_calls") or 0),
                             "secs": round(float(e.get("wall_s") or 0.0), 1),
                             "score": f"{e.get('score', 0)}/{e.get('possible', 0)}",
                             "sha": (e.get("sha") or "")[:9],
                             "skipped": sorted((e.get("skipped") or {}).keys())})
                pend = {"tokens": 0, "reads": 0, "turns": 0, "sessions": 0}
        recent = rows[-12:]
        return {"available": True, "features": recent,
                "tokens": sum(int(e.get("tokens") or 0) for e in events if e.get("ev") == "role"),
                "sessions": sum(1 for e in events if e.get("ev") == "role")}

    # ----------------------------------------------------------------- actions
    def run(self, key: str, *, note: str = "") -> dict[str, Any]:
        """One action, through `cli.main()`, one at a time.

        Serialized by a lock and answered 409 while busy: the terminal console has one key loop and
        the factory has one session, and a browser with two tabs open must not be a way to run two
        engine passes at once.
        """
        if not any(a.key == key for a in ACTIONS):
            raise Refused(400, f"no key {key!r} — the panel only answers the keys it prints "
                              f"({', '.join(a.key for a in ACTIONS)})")
        if self._busy:
            raise Refused(409, f"the panel runs one action at a time; {self._busy} is still going")
        with self._lock:
            self._busy = key
        try:
            self.console.note = note
            import io
            from contextlib import redirect_stdout
            buf = io.StringIO()
            t0 = time.monotonic()
            with redirect_stdout(buf):
                rc, status = self.console.run_action(key)
            tail = buf.getvalue()[-20_000:]
            self.last_action = {"key": key, "exit": int(rc), "status": status,
                                "secs": round(time.monotonic() - t0, 2),
                                "at": time.time(), "tail": tail}
            return dict(self.last_action)
        finally:
            self._busy = ""

    # ---------------------------------------------------------------- artefacts
    def artefact(self, rel: str) -> dict[str, Any]:
        """Read one artefact the panel named — inside the project, or refused with the reason.

        Reused guard rules rather than a private ones: the path is resolved and then checked against
        the project root, so `..`, absolute paths and a symlink pointing out of the tree are all the
        same refusal. A missing file is 404 *with a reason*, never an empty 200: an empty panel and a
        file that was never written are different facts.
        """
        rel = (rel or "").strip().replace("\\", "/")
        if not rel:
            raise Refused(400, "no artefact named")
        if rel.startswith(("/", "~")) or ":" in rel.split("/")[0]:
            raise Refused(400, f"{rel!r} is not a project-relative path")
        target = (self.ws / rel).resolve()
        try:
            target.relative_to(self.ws)
        except ValueError:
            # Covers `../`, and the case that matters more: a symlink inside the project that
            # resolves to somewhere the panel has no business reading (~/.aws, ~/.ssh, /etc).
            raise Refused(403, f"{rel} leaves the project directory; the drawer reads inside it only"
                              ) from None
        if not target.is_file():
            raise Refused(404, f"{rel} is not on disk — nothing wrote it, which the panel reports "
                               f"as missing rather than as empty")
        size = target.stat().st_size
        if size > MAX_ARTEFACT_BYTES:
            return {"path": rel, "truncated": True, "size": size,
                    "text": f"(… {size:,} bytes — too big for the drawer; `tail -f {target}` …)"}
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise Refused(500, f"{rel} could not be read: {exc}") from exc
        return {"path": rel, "size": size, "text": text, "truncated": False}

    def artefact_bytes(self, rel: str, *, limit: int = MAX_ARTEFACT_BYTES) -> bytes:
        """Bytes of a jailed artefact, or a refusal. Same path rules as :meth:`artefact`."""
        clean = (rel or "").strip().replace("\\", "/")
        target = (self.ws / clean).resolve()
        try:
            target.relative_to(self.ws)
        except ValueError:
            raise Refused(403, f"{clean} leaves the project directory") from None
        if not target.is_file():
            raise Refused(404, f"{clean} is not on disk")
        if target.stat().st_size > limit:
            raise Refused(413, f"{clean} is bigger than the panel will send")
        try:
            return target.read_bytes()
        except OSError as exc:
            raise Refused(500, f"{clean} could not be read: {exc}") from exc

    def artefact_index(self) -> list[dict[str, Any]]:
        """What the drawer can show, newest first — from the directories the lanes actually write."""
        out: list[dict[str, Any]] = []
        for d in ARTEFACT_DIRS:
            root = self.ws / ".gamebuilder" / d
            if not root.is_dir():
                continue
            for p in sorted(root.rglob("*"), key=lambda q: q.stat().st_mtime, reverse=True)[:12]:
                if p.is_file():
                    out.append({"path": str(p.relative_to(self.ws)), "kind": d,
                                "bytes": p.stat().st_size,
                                "mtime": round(p.stat().st_mtime, 1)})
        return out[:40]


def _seat_snapshot() -> dict[str, Any]:
    from ..safety.gpu import GATE
    return GATE.snapshot()


def _measure(ws: Path):
    """The same index `gamebuilder objective` prints, from the same readers (see cli._objective_state)."""
    from ..core.objective import measure
    from ..core.evidence import LEDGER_FILE, EvidenceLedger
    from ..core.roadmap import Feature
    from ..tools.godot_project import scan_project

    art = ws / ".gamebuilder"
    try:
        records = EvidenceLedger(art / LEDGER_FILE).records()
    except Exception:                                       # noqa: BLE001 - no evidence, not zero
        records = []
    scan = None
    try:
        if (ws / "project.godot").is_file():
            scan = scan_project(ws)
    except Exception:                                       # noqa: BLE001 - "no project" isn't "broken"
        scan = None
    try:
        raw = json.loads((art / "roadmap.json").read_text(encoding="utf-8"))
        features = [Feature.from_dict(d, i)
                    for i, d in enumerate(raw.get("features") or []) if isinstance(d, dict)]
    except Exception:                                       # noqa: BLE001
        features = []
    return measure(art, records=records, scan=scan, features=features,
                   ledger_path=str(art / LEDGER_FILE))


# --------------------------------------------------------------------------- the wire

class _Handler(BaseHTTPRequestHandler):
    server_version = "gamebuilder-console"

    @property
    def cockpit(self) -> "Cockpit":
        """Set on the *server* by `serve()`; the handler is created per request.

        (Reading `self.cockpit` directly was a 500 on every request: handlers do not inherit the
        server's attributes, and an exception here closes the socket rather than answering.)
        """
        return self.server.cockpit                                # type: ignore[attr-defined]

    def do_GET(self) -> None:                                # noqa: N802 - stdlib naming
        self._dispatch("GET")

    def do_POST(self) -> None:                               # noqa: N802 - stdlib naming
        self._dispatch("POST")

    # ---------------------------------------------------------------- plumbing
    def _dispatch(self, method: str) -> None:
        u = urlparse(self.path)
        # The token is the whole boundary: the panel binds to loopback, and every other local
        # process — including a page the operator has open in their own browser — has to prove it
        # was handed the URL this run printed.
        if not secrets.compare_digest(_token_of(self), self.cockpit.token):
            return self._json(403, {"refused": "missing or wrong token — the URL `gamebuilder "
                                               "console --serve` printed is the only way in"})
        try:
            if method == "GET":
                return self._get(u.path, parse_qs(u.query))
            if method == "POST":
                return self._post(u.path)
        except Refused as exc:
            return self._json(exc.status, {"refused": exc.reason})
        except Exception as exc:                              # noqa: BLE001 - the panel never 500s naked
            return self._json(500, {"refused": f"{type(exc).__name__}: {exc}"})
        return self._json(405, {"refused": "that is not a thing this panel does"})

    def _get(self, path: str, query: dict[str, list[str]]) -> None:
        if path in ("/", "/index.html"):
            return self._html(_PAGE.replace("__TITLE__", self.cockpit.ws.name))
        if path == "/api/state":
            return self._json(200, self.cockpit.state())
        if path == "/api/artefacts":
            return self._json(200, {"artefacts": self.cockpit.artefact_index()})
        if path == "/api/artefact":
            return self._json(200, self.cockpit.artefact((query.get("path") or [""])[0]))
        if path == "/api/artefact/img":
            return self._img((query.get("path") or [""])[0])
        return self._json(404, {"refused": f"no such page: {path}"})

    def _img(self, rel: str) -> None:
        """A captured frame, for the strip. Frames only — the jail rules still apply, and a page
        that could read any file by `<img src>` would not need the token check at all."""
        import mimetypes

        clean = (rel or "").strip().replace("\\", "/")
        if not clean.startswith(".gamebuilder/frames/"):
            raise Refused(403, "the strip shows captured frames, which live under "
                               ".gamebuilder/frames — nothing else")
        blob = self.cockpit.artefact_bytes(clean, limit=8_000_000)
        ctype = mimetypes.guess_type(clean)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(blob)))
        self._headers()
        self.end_headers()
        self.wfile.write(blob)

    def _post(self, path: str) -> None:
        if path != "/api/action":
            # There is exactly one thing the browser may ask for, and it is a key. A route that took
            # an argv or a command line would be a shell with a nicer face.
            return self._json(404, {"refused": "the only action is POST /api/action with a key"})
        body = self._body()
        key = str(body.get("key") or "")
        note = str(body.get("note") or "")[:4000]
        return self._json(200, self.cockpit.run(key, note=note))

    def _body(self) -> dict[str, Any]:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        raw = self.rfile.read(min(n, 64_000)) if n else b""
        if not raw:
            return {}
        try:
            doc = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            raise Refused(400, "the body must be JSON: {\"key\": \"3\"}") from None
        return doc if isinstance(doc, dict) else {}

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        blob = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(blob)))
        self._headers()
        self.end_headers()
        self.wfile.write(blob)

    def _html(self, body: str) -> None:
        blob = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(blob)))
        self._headers()
        self.end_headers()
        self.wfile.write(blob)

    def _headers(self) -> None:
        # Same-origin all the way down: no other page may read what this one shows, and nothing here
        # is cacheable, because a stale panel is a panel that lies about what is running.
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")

    def log_message(self, *args: Any) -> None:      # silence: the panel is not a web server's access log
        return


def _token_of(handler: BaseHTTPRequestHandler) -> str:
    q = parse_qs(urlparse(handler.path).query)
    return (q.get("token") or [""])[0] or (handler.headers.get("X-GB-Token") or "")


# --------------------------------------------------------------------------- the server

def serve(workspace: Path | str, *, port: int = DEFAULT_PORT, host: str = LOOPBACK,
          runner: Callable[[list[str]], int] | None = None,
          model_factory: Callable[[Path], Any] | None = None,
          seat: Callable[[], dict[str, Any]] | None = None,
          ready: Callable[[str], None] | None = None,
          once: bool = False) -> tuple[ThreadingHTTPServer, Cockpit]:
    """Start the panel and hand back (server, cockpit).

    `host` defaults to loopback and is *checked*: a panel that could be pointed at 0.0.0.0 is a
    remote control for a machine that can spend hours of GPU time, and this project runs headless on
    a shared Spark. The refusal is named rather than silently corrected.
    """
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise Refused(400, f"the cockpit binds to loopback only (asked for {host!r}); on a box that "
                           f"can burn a GPU-day, an exposed control panel is not a feature")
    cockpit = Cockpit(workspace, runner=runner, model_factory=model_factory, seat=seat)
    httpd = ThreadingHTTPServer((host, port), _Handler)
    httpd.cockpit = cockpit                                # type: ignore[attr-defined]
    httpd.daemon_threads = True
    url = f"http://{LOOPBACK}:{httpd.server_address[1]}/?token={cockpit.token}"
    if ready:
        ready(url)
    if once:                                               # tests: build it, don't run it
        return httpd, cockpit
    try:
        httpd.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()
        httpd.server_close()
    return httpd, cockpit


# --------------------------------------------------------------------------- the page
# One document, no dependencies: no CDN, no font download, no build step. That is what lets a
# builder on a headless Spark behind SSH open it and have it work offline.


# The page. One document, no dependencies: no CDN, no font download, no build step — which is what
# lets a builder on a headless Spark behind SSH open it and have it work offline.
#
# It opens on the **controller**, not on a dashboard, because that is how a game answers "what do I
# do here": one screen, the pad, the buttons labelled. `PAD` above is the only source of bindings —
# the SVG is drawn from it, the legend is drawn from it, and the keyboard is bound from it — so the
# picture cannot claim a control the harness does not implement.

_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>gamebuilder · __TITLE__</title>
<style>
:root{color-scheme:dark;
 --bg:#07080b;--panel:#0d1016;--raise:#141922;--line:#1d232e;--line2:#2c3644;
 --ink:#e9edf4;--ink2:#98a6b8;--ink3:#5d6a7c;
 --lit:#3ee08f;--dim:#f2b03a;--miss:#ff5c70;--cool:#6aa5ff;--violet:#b389ff;--warm:#ff9b6a;
 --sans:system-ui,-apple-system,"Segoe UI",Roboto,Ubuntu,sans-serif;
 --mono:ui-monospace,SFMono-Regular,"JetBrains Mono",Menlo,Consolas,monospace;
 --r:18px;--pad:16px}
@media(prefers-color-scheme:light){:root{color-scheme:light;--bg:#f5f6f9;--panel:#fff;--raise:#eef1f5;
 --line:#e2e6ec;--line2:#ccd3dd;--ink:#0c111a;--ink2:#4c5a6d;--ink3:#8490a2}}
*{box-sizing:border-box}html,body{margin:0;min-height:100%}
body{background:var(--bg);color:var(--ink);font:14px/1.55 var(--sans);
 -webkit-font-smoothing:antialiased;padding:16px}
body::before{content:"";position:fixed;inset:-40% -10% auto;height:72%;pointer-events:none;z-index:-1;
 background:radial-gradient(60% 60% at 14% 0%,rgba(106,165,255,.16),transparent 70%),
            radial-gradient(52% 60% at 86% 4%,rgba(179,137,255,.14),transparent 70%),
            radial-gradient(40% 50% at 50% 0%,rgba(62,224,143,.08),transparent 70%)}
.wrap{max-width:1400px;margin:0 auto;display:flex;flex-direction:column;gap:14px}
header{display:flex;align-items:center;gap:10px;padding:2px 2px 0}
.mark{width:26px;height:26px;border-radius:9px;flex:0 0 26px;position:relative;
 background:conic-gradient(from 140deg,var(--lit),var(--cool),var(--violet),var(--lit));
 box-shadow:0 0 22px -6px rgba(106,165,255,.8)}
.mark::after{content:"";position:absolute;inset:4px;border-radius:6px;background:var(--bg)}
.b{font:650 14px/1 var(--sans)}.dir{font:11px/1 var(--mono);color:var(--ink3)}
.live{margin-left:auto;display:flex;align-items:center;gap:8px;font:11px/1 var(--mono);color:var(--ink3)}
.dot{width:7px;height:7px;border-radius:50%;background:var(--ink3)}
.dot.on{background:var(--lit);box-shadow:0 0 10px 1px rgba(62,224,143,.5)}
.dot.hot{background:var(--dim);box-shadow:0 0 10px 1px rgba(242,176,58,.55)}
button{font:inherit;color:inherit;background:none;border:0;cursor:pointer}
.card{background:linear-gradient(180deg,var(--panel),rgba(13,16,22,.6));border:1px solid var(--line);
 border-radius:var(--r);padding:var(--pad);box-shadow:0 24px 50px -34px #000}
h2{margin:0 0 12px;font:600 10px/1.6 var(--sans);letter-spacing:.16em;text-transform:uppercase;color:var(--ink3)}
h2 span{float:right;text-transform:none;letter-spacing:0;font:400 10px/1.6 var(--mono)}
/* ---------- CONTROLS: the pad, first and largest ---------- */
.controls{display:grid;grid-template-columns:minmax(360px,460px) minmax(280px,1fr);gap:18px;align-items:start}
.pad{width:100%;height:auto;display:block;overflow:visible}
.pad .body{fill:url(#bodyg);stroke:var(--line2);stroke-width:1.5}
.pad .ctl{cursor:pointer;transition:transform .12s ease}
.pad .ctl:focus{outline:none}
.pad .ctl:focus-visible .cap{stroke:var(--cool);stroke-width:2}
.pad .cap{fill:var(--raise);stroke:var(--line2);stroke-width:1.4;transition:fill .14s,stroke .14s}
.pad .gl{fill:none;stroke:var(--cool);stroke-width:2.5;opacity:0}
.pad .lb{font:700 12px/1 var(--mono);fill:var(--ink2);text-anchor:middle;pointer-events:none;
 transition:fill .14s}
.pad .sub{font:600 8px/1 var(--mono);fill:var(--ink3);text-anchor:middle;pointer-events:none}
.pad .ctl[data-tone=go] .cap{fill:#12251c;stroke:rgba(62,224,143,.55)}.pad .ctl[data-tone=go] .lb{fill:var(--lit)}
.pad .ctl[data-tone=look] .cap{fill:#141d2b;stroke:rgba(106,165,255,.5)}.pad .ctl[data-tone=look] .lb{fill:var(--cool)}
.pad .ctl[data-tone=talk] .cap{fill:#1d1830;stroke:rgba(179,137,255,.5)}.pad .ctl[data-tone=talk] .lb{fill:var(--violet)}
.pad .ctl.lit .cap{fill:var(--cool);stroke:#fff}.pad .ctl.lit .lb{fill:#04070a}
.pad .ctl[data-tone=go].lit .cap{fill:var(--lit)}.pad .ctl[data-tone=talk].lit .cap{fill:var(--violet)}
.pad .ctl.lit .gl{opacity:.9}
.pad .ctl.off .cap{fill:#101318;stroke:var(--line);stroke-dasharray:3 3}
.pad .ctl.off .lb,.pad .ctl.off .sub{fill:#39414d}
.pad .hint{font:600 9px/1 var(--mono);fill:var(--ink3);text-anchor:middle;letter-spacing:.08em}
.press{display:flex;align-items:center;gap:10px;min-height:34px;margin-bottom:10px;
 font:600 13px/1.3 var(--sans);color:var(--ink)}
.press em{font-style:normal;color:var(--ink3);font-weight:400;font:11px/1.4 var(--mono)}
.press .go{margin-left:auto;font:700 12px/1 var(--mono);letter-spacing:.1em;color:var(--lit);
 animation:pulse 1.8s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:.55}50%{opacity:1}}
.legend{display:grid;grid-template-columns:1fr 1fr;gap:6px 14px}
.leg{display:grid;grid-template-columns:38px 1fr;gap:9px;align-items:center;padding:5px 7px;
 border-radius:10px;border:1px solid transparent;cursor:pointer;text-align:left}
.leg:hover,.leg.on{background:var(--raise);border-color:var(--line2)}
.leg .k{font:700 11px/1.9 var(--mono);text-align:center;border-radius:7px;border:1px solid var(--line2);
 background:var(--raise);color:var(--ink2)}
.leg .t{font:12.5px/1.35 var(--sans);color:var(--ink)}
.leg .t i{display:block;font:10px/1.4 var(--mono);color:var(--ink3);font-style:normal}
.leg.off{opacity:.45}
/* ---------- HUD ---------- */
.hud{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(220px,.7fr) minmax(200px,.7fr);gap:14px}
.game{font:700 clamp(22px,3vw,34px)/1.1 var(--sans);letter-spacing:-.4px;margin:0}
.can{margin:12px 0 0;display:flex;flex-wrap:wrap;gap:6px}
.pills{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
.pill{display:flex;gap:7px;align-items:baseline;padding:5px 10px;border-radius:99px;
 border:1px solid var(--line);background:var(--raise);font:11px/1.3 var(--mono);color:var(--ink2)}
.pill b{font:650 14px/1 var(--mono);color:var(--ink);font-variant-numeric:tabular-nums}
.pill.up b,.pill.down b{color:var(--lit)}
.meter{height:6px;border-radius:99px;background:var(--raise);border:1px solid var(--line);overflow:hidden;margin:10px 0 4px}
.meter i{display:block;height:100%;background:linear-gradient(90deg,var(--cool),var(--lit));transition:width .6s cubic-bezier(.2,.7,.2,1)}
.pips7{display:flex;gap:5px;margin:8px 0 2px}
.pips7 i{flex:1;height:6px;border-radius:3px;background:var(--raise);border:1px solid var(--line2)}
.pips7 i.held{background:var(--lit);border-color:var(--lit)}
.pips7 i.missed{background:var(--miss);border-color:var(--miss)}
.pips7 i.unknown{background:repeating-linear-gradient(45deg,var(--raise) 0 4px,transparent 4px 8px);
 border-style:dashed;border-color:var(--dim)}
.seat{display:flex;gap:12px;align-items:center}
.dial{position:relative;width:58px;flex:0 0 58px;aspect-ratio:1;border-radius:50%;
 background:conic-gradient(from -90deg,var(--dim) var(--arc,0deg),var(--raise) 0deg);border:1px solid var(--line2)}
.dial::after{content:"";position:absolute;inset:7px;border-radius:50%;background:var(--panel)}
.dial b{position:absolute;inset:0;display:grid;place-items:center;font:600 12px/1 var(--mono);z-index:1}
.slots{display:flex;gap:5px;margin-top:6px}
.slots i{width:16px;height:5px;border-radius:2px;background:var(--raise);border:1px solid var(--line2)}
.slots i.on{background:var(--cool);border-color:var(--cool);box-shadow:0 0 8px rgba(106,165,255,.55)}
.note{font:10px/1.5 var(--mono);color:var(--ink3)}
.note em{font-style:normal;color:var(--dim)}
/* ---------- the rest ---------- */
.strip{display:flex;gap:10px;overflow-x:auto}
.shot{flex:0 0 auto;width:180px;border-radius:12px;overflow:hidden;border:1px solid var(--line2);
 background:var(--raise);cursor:pointer}
.shot img{display:block;width:100%;height:100px;object-fit:cover;background:#04060a}
.shot .cap{padding:5px 8px;font:10px/1.4 var(--mono);color:var(--ink3);display:flex;gap:6px;
 align-items:center;justify-content:space-between}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:14px}
.row{display:grid;grid-template-columns:minmax(72px,130px) 1fr;gap:10px;padding:4px 0;
 border-bottom:1px dashed var(--line)}
.row:last-child{border-bottom:0}
.row dt{color:var(--ink3);font:11px/1.55 var(--mono)}
.row dd{margin:0;font:12px/1.55 var(--mono);word-break:break-word}
.rows{display:flex;flex-direction:column}.rows .row:last-child{border-bottom:0}
.chip{display:inline-block;padding:1px 8px;border-radius:99px;border:1px solid var(--line2);
 background:var(--raise);font:10px/1.7 var(--mono);color:var(--ink2)}
.chip.unknown{color:var(--dim);border-style:dashed;border-color:rgba(242,176,58,.5)}
.chip.miss{color:var(--miss);border-color:rgba(255,92,112,.5)}
.chip.held{color:var(--lit);border-color:rgba(62,224,143,.45)}
.chip.look{color:var(--cool);border-color:rgba(106,165,255,.5)}
.src{font:10px/1.6 var(--mono);color:var(--ink3);margin-top:9px;word-break:break-all}
.src a{color:var(--cool);text-decoration:none;border-bottom:1px dotted var(--line2);cursor:pointer}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th{text-align:left;font:600 9.5px/1.8 var(--mono);color:var(--ink3);letter-spacing:.06em;
 text-transform:uppercase;border-bottom:1px solid var(--line);padding:4px 6px}
td{font:12px/1.5 var(--mono);padding:5px 6px;border-bottom:1px dashed var(--line)}
tr:last-child td{border-bottom:0}td.r{text-align:right}
.card.focus{border-color:var(--cool);box-shadow:0 0 0 3px rgba(106,165,255,.14)}
pre{margin:0;max-height:190px;overflow:auto;background:var(--raise);border:1px solid var(--line);
 border-radius:12px;padding:11px;font:11px/1.55 var(--mono);color:var(--ink2);white-space:pre-wrap}
.toast{position:fixed;right:16px;bottom:16px;max-width:400px;background:var(--raise);
 border:1px solid var(--line2);border-left:3px solid var(--cool);border-radius:12px;padding:11px 13px;
 font:12.5px/1.5 var(--sans);opacity:0;transform:translateY(8px);transition:.25s;pointer-events:none;z-index:9}
.toast.show{opacity:1;transform:none}.toast.bad{border-left-color:var(--miss)}
.overlay{position:fixed;inset:0;background:rgba(4,6,9,.82);display:none;place-items:center;padding:20px;z-index:8;
 backdrop-filter:blur(3px)}
.overlay.open{display:grid}
.sheet{width:min(1020px,100%);max-height:90vh;overflow:auto;background:var(--panel);
 border:1px solid var(--line2);border-radius:var(--r);padding:18px}
.sheet h3{margin:0 0 6px;font:700 clamp(20px,2.6vw,28px)/1.15 var(--sans);letter-spacing:-.3px}
.sheet p.kicker{margin:0 0 14px;color:var(--ink2);font:13px/1.5 var(--sans)}
.anykey{margin-top:14px;text-align:center;font:600 12px/1 var(--mono);color:var(--ink3);
 animation:pulse 1.8s ease-in-out infinite}
#menu .list{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:8px;margin-top:10px}
#menu input{width:100%;padding:10px 12px;border-radius:11px;background:var(--raise);color:var(--ink);
 border:1px solid var(--line2);font:14px/1.4 var(--sans)}
#menu input:focus{outline:none;border-color:var(--cool)}
body.calm .readout{display:none}
@media(prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
@media(max-width:1080px){.controls{grid-template-columns:1fr}.hud{grid-template-columns:1fr}}
</style></head><body class="calm">
<div class="wrap">
 <header><span class="mark"></span><span class="b">gamebuilder</span>
  <span class="dir" id="ws">connecting…</span>
  <span class="live"><button onclick="openMenu()" title="START">menu</button>
   <span class="dot" id="dot"></span><span id="clock" role="status" aria-live="polite">—</span></span></header>

 <!-- CONTROLS FIRST: a game answers "what do I do?" with the pad, so do we -->
 <section class="card" id="controlscard">
  <h2>controls <span id="ctrlhint">the pad below is the whole control surface · START opens the menu</span></h2>
  <div class="controls">
   <div>
    <div class="press" id="press" role="status" aria-live="polite">
     <span id="presslab">ready</span><em id="pressmeta"></em>
     <span class="go" id="cta"></span></div>
    <svg class="pad" id="pad" viewBox="0 0 440 250" role="group" aria-label="operator controls"></svg>
   </div>
   <div><div class="legend" id="legend"></div>
    <div class="note" id="legendfoot" style="margin-top:12px"></div></div>
  </div>
 </section>

 <!-- HUD: how far along, what is running, what it costs -->
 <section class="hud">
  <div class="card"><h2>what you are building <span id="ascr"></span></h2>
   <p class="game" id="title">—</p>
   <div class="pips7" id="rungs"></div><div class="meter"><i id="fill" style="width:0"></i></div>
   <div class="note" id="asclegend"></div>
   <div class="can" id="can"></div><div class="pills" id="momentum"></div></div>
  <div class="card"><h2>the box <span>one seat · four slots</span></h2>
   <div class="seat"><div class="dial" id="dial"><b id="dialn">—</b></div>
    <div style="flex:1;min-width:0"><div class="rows" id="seatkv"></div>
     <div class="slots" id="slots"><i></i><i></i><i></i><i></i></div></div></div>
   <div class="note" id="pulsenote"></div></div>
  <div class="card"><h2>the game so far <span id="framemeta"></span></h2>
   <div class="strip" id="shots"></div></div>
 </section>

 <div class="readout grid" id="panels"></div>
 <div class="readout grid">
  <section class="card" style="grid-column:1/-1"><h2>the team's own bill <span id="billmeta"></span></h2>
   <div id="bill"></div></section>
  <section class="card" style="grid-column:1/-1"><h2>last action <span id="lastmeta"></span></h2>
   <pre id="out">press A (or click a button) to run the next feature.</pre></section>
 </div>
</div>

<div class="overlay" id="controls-help"><div class="sheet">
 <h3 id="help-title">Controls</h3>
 <p class="kicker" id="help-kicker">Learn the pad. Everything on this screen is one of these fourteen controls.</p>
 <div class="controls" style="grid-template-columns:minmax(320px,420px) 1fr">
  <svg class="pad" id="pad2" viewBox="0 0 440 250" role="img" aria-label="operator controls"></svg>
  <div><div class="legend" id="legend2"></div>
   <div class="note" style="margin-top:12px">Nothing else: the panel reads only these ledgers, and every
    action goes through the same audited command line you could type yourself.</div></div></div>
 <div class="anykey">press any key to start</div></div></div>

<div class="overlay" id="menu"><div class="sheet">
 <h3>Menu</h3><p class="kicker">Run anything, or open what the panel read.</p>
 <input id="menuq" placeholder="filter… (A, evidence, claims, gaps)" autocomplete="off">
 <div class="list" id="menu-list"></div>
 <div class="anykey">esc to close</div></div></div>

<div class="overlay" id="drawer"><div class="sheet"><h2 id="dpath" style="margin:0 0 10px"></h2>
 <pre id="dtext"></pre></div></div>
<div class="toast" id="toast"></div>

<script>
const TOK=new URLSearchParams(location.search).get("token")||"";
const HDR={"Content-Type":"application/json","X-GB-Token":TOK};
const el=id=>document.getElementById(id);
const esc=s=>String(s??"").replace(/[&<>]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));
const num=n=>Number(n||0).toLocaleString("en-US");
let ACT=[],PAD=[],LIVE=new Set(),BUSY=false,FOCUS=-1,LAST={},MENU="",SPEECH_LOCK=0;

/* ---- the pad is drawn from the bindings the server sent: every control placed is a control wired,
   and a control with no behaviour behind it is not drawn at all ---- */
function padSVG(svg,pad){
 if(!svg)return;
 const NS="http://www.w3.org/2000/svg";
 svg.innerHTML=`<defs><linearGradient id="bodyg" x1="0" y1="0" x2="0" y2="1">
  <stop offset="0" stop-color="var(--raise)"/><stop offset="1" stop-color="var(--panel)"/></linearGradient></defs>
  <path class="body" d="M96 40h248c26 0 40 20 46 44l22 88c8 32-6 52-28 52-16 0-24-12-34-30l-16-28H114l-16 28
   c-10 18-18 30-34 30-22 0-36-20-28-52l22-88C68 60 82 40 108 40z"/>
  <text class="hint" x="220" y="196">gamebuilder</text>`;
 pad.forEach(b=>{
  if(!b||!b.button)return;                                // nothing to draw, nothing to claim
  const btn=b.button,x=b.x,y=b.y,r=b.r,tone=b.tone||"look";
  if(!(x||y))return;                                      // unplaced by the server: not on the pad
  const g=document.createElementNS(NS,"g");
  g.setAttribute("class","ctl");g.setAttribute("data-btn",btn);g.setAttribute("data-tone",tone);
  g.setAttribute("tabindex","0");g.setAttribute("role","button");
  g.setAttribute("aria-label",b.caption);
  let shape;
  if(r){shape=document.createElementNS(NS,"circle");
        shape.setAttribute("cx",x);shape.setAttribute("cy",y);shape.setAttribute("r",r);
        shape.setAttribute("class","cap");}
  else {shape=document.createElementNS(NS,"rect");
        const w=btn==="L1"||btn==="R1"?86:(btn==="L2"||btn==="R2"?64:26);
        const h=btn==="L2"||btn==="R2"?18:(btn==="START"||btn==="SELECT"?18:26);
        shape.setAttribute("x",x-w/2);shape.setAttribute("y",y-h/2);
        shape.setAttribute("width",w);shape.setAttribute("height",h);
        shape.setAttribute("rx",7);shape.setAttribute("class","cap");}
  g.appendChild(shape);
  const ring=shape.cloneNode();ring.setAttribute("class","gl");g.appendChild(ring);
  const t=document.createElementNS(NS,"text");
  t.setAttribute("x",x);t.setAttribute("y",y+(r?4:3.5));t.setAttribute("class","lb");
  t.textContent=btn;g.appendChild(t);
  const cap=document.createElementNS(NS,"text");
  cap.setAttribute("x",x);cap.setAttribute("y",y+(r?r+13:(btn==="L2"||btn==="R2"?-16:22)));
  cap.setAttribute("class","sub");
  cap.textContent=(b.caption.length>26?b.caption.slice(0,25)+"…":b.caption);
  g.appendChild(cap);
  g.addEventListener("click",()=>fire(b));
  g.addEventListener("keydown",e=>{if(e.key==="Enter"||e.key===" "){e.preventDefault();fire(b)}});
  svg.appendChild(g);});
}
function lit(btn){
 document.querySelectorAll(`.ctl[data-btn="${CSS.escape(btn)}"]`).forEach(g=>{
  g.classList.add("lit");clearTimeout(g._t);g._t=setTimeout(()=>g.classList.remove("lit"),260)});
}
function legend(target,pad){
 if(!target)return;
 target.innerHTML=pad.map(b=>`<button class="leg${b.kind==="action"&&!ACT.some(a=>a.key===b.key)?" off":""}"
   onclick="fireKey('${b.key}')"><span class="k">${esc(b.button)}</span>
   <span class="t">${esc(b.caption)}<i>${b.kind==="action"?esc(b.key==="r"?"key r":"key "+b.key):"panel"}
    ${b.composer?"· opens the note box":""}</i></span></button>`).join("");
}
function bindingFor(key){return PAD.find(b=>b.key===key)}
function press(txt,meta,hold){el("presslab").textContent=txt;el("pressmeta").textContent=meta||"";
 if(hold)SPEECH_LOCK=Date.now()+hold}                       // a result gets a moment before the idle line
function fire(b){
 const k=b.key;
 if(k==="nav-menu"){openMenu();return}
 if(k==="nav-readout"){toggleMode();lit(b.button);press("readout toggled");return}
 if(["nav-prev","nav-next","nav-up","nav-down"].includes(k)){nav(k);lit(b.button);press(b.caption);return}
 lit(b.button);press(b.label||b.caption,"running…");
 run(k,b.composer?askNote():undefined);
}
function fireKey(key){
 const b=bindingFor(key)||{key,caption:key,button:key};
 const el2=document.querySelector(`[data-btn="${CSS.escape(b.button||key)}"]`);
 if(el2)el2.classList.add("lit"),setTimeout(()=>el2.classList.remove("lit"),260);
 if(key==="nav-menu")return openMenu();
 if(key==="nav-readout")return toggleMode();
 if(["nav-prev","nav-next","nav-up","nav-down"].includes(key))return nav(key);
 press(b.caption||("key "+key),"running…");
 run(key,b.composer?askNote():undefined);
}
function askNote(){
 const n=prompt("What should the loop know? (posted as guidance, never as permission)","","");
 return n===null?undefined:n;
}
async function get(p){const r=await fetch(p,{headers:HDR});const j=await r.json();
 if(!r.ok)throw new Error(j.refused||("http "+r.status));return j}
async function post(p,b){const r=await fetch(p,{method:"POST",headers:HDR,body:JSON.stringify(b)});
 const j=await r.json();if(!r.ok)throw new Error(j.refused||("http "+r.status));return j}
function toast(m,bad){const t=el("toast");t.textContent=m;t.className="toast show"+(bad?" bad":"");
 clearTimeout(toast._);toast._=setTimeout(()=>t.className="toast",4500)}
function toggleMode(){const on=document.body.classList.toggle("calm")===false;
 localStorage.setItem("gb-calm",on?"0":"1")}
function row(k,v){return `<div class="row"><dt>${esc(k)}</dt><dd>${v}</dd></div>`}
function nav(k){
 const cards=[...document.querySelectorAll("#panels .card, #controlscard, .hud .card")];
 if(!cards.length)return;
 if(k==="nav-up"){FOCUS=Math.max(0,FOCUS-1);window.scrollBy({top:-160,behavior:"smooth"})}
 else if(k==="nav-down"){FOCUS=Math.min(cards.length-1,FOCUS+1);window.scrollBy({top:160,behavior:"smooth"})}
 else if(k==="nav-next"){FOCUS=(FOCUS+1)%cards.length}
 else {FOCUS=(FOCUS-1+cards.length)%cards.length}
 cards.forEach((c,i)=>c.classList.toggle("focus",i===FOCUS));
 if(cards[FOCUS])cards[FOCUS].scrollIntoView({block:"nearest",behavior:"smooth"});
}
async function run(key,note){
 if(BUSY||!key)return;
 if(key==="2"&&(note===undefined||note===null||!String(note).trim()))
  {press("steer needs a sentence","cancelled — nothing posted");return}
 BUSY=true;el("dot").className="dot hot";press("running…","key "+key);
 try{const r=await post("/api/action",{key,note:note??""});
  el("out").textContent=(r.tail||r.status||"").trim()||"(no output)";
  el("lastmeta").textContent=`key ${r.key} → exit ${r.exit} · ${r.secs}s`;
  press(r.key==="1"?"next feature run":("key "+r.key),`exit ${r.exit} · ${r.secs}s`,7000);
  toast(r.status||"done",r.exit>1)}catch(e){press("refused",e.message);toast(e.message,true)}
 finally{BUSY=false;refresh()}}

function drawPad(){
 padSVG(el("pad"),PAD);padSVG(el("pad2"),PAD);legend(el("legend"),PAD);legend(el("legend2"),PAD);
 LIVE=new Set(PAD.map(b=>b.key));                              // what the pad answers, from the table
 const off=PAD.filter(b=>b.kind==="action"&&!ACT.some(a=>a.key===b.key));
 el("legendfoot").innerHTML=off.length
  ?`<span class="chip miss">${off.length} controls have no command behind them right now</span>`
  :`every control on the pad maps to a command the CLI answers · <a onclick="openHelp()">the controls again</a>`;
}
function drawHud(s){
 el("ws").textContent=s.workspace;
 const st=s.studio||{};el("title").textContent=st.title||s.workspace.split("/").pop();
 const rungs=(s.ascent&&s.ascent.rungs)||[];
 el("rungs").innerHTML=rungs.map(r=>`<i class="${r.state}" title="${esc(r.title)}"></i>`).join("");
 el("fill").style.width=Math.round(((s.ascent&&s.ascent.score)||0)*100)+"%";
 el("ascr").textContent=Math.round(((s.ascent&&s.ascent.score)||0)*100)+" / 100";
 const unk=(s.ascent?s.ascent.total-s.ascent.measured:0);
 el("asclegend").innerHTML=unk?`<em>${unk} of ${s.ascent.total} rungs nobody has measured</em> —`
  +" drawn hollow, counted as neither held nor failed":`all ${s.ascent?s.ascent.total:0} rungs measured`;
 const held=rungs.filter(r=>r.state==="held");
 el("can").innerHTML=held.length?held.map(r=>`<span class="chip held">${esc(r.title)}</span>`).join("")
  :`<span class="chip unknown">nothing measured yet — press A to build the first feature</span>`;
 const m=s.momentum||{},d=(m.tokens_recent||0)-(m.tokens_earlier||0);
 el("momentum").innerHTML=m.available?[
  pill("shipped",num(m.shipped||0),"up"),pill("streak",num(m.streak||0),m.streak>1?"up":""),
  pill("tokens / feature",num(m.tokens_recent||0),""),pill("sessions spared",num(m.skipped||0),"")
 ].join(""):`<span class="chip unknown">${esc(m.why||"no run billed itself yet")}</span>`;
 const nx=s.next||{};
 const a=bindingFor("1"),g=document.querySelector('#pad [data-btn="A"]');
 if(g){const off=!nx.key;if(off){g.classList.add("off");g.setAttribute("aria-disabled","true")}
  else{g.classList.remove("off");g.removeAttribute("aria-disabled")}}
 el("cta").textContent=BUSY?"RUNNING…":(nx.key?"PRESS A TO BUILD":"");
 if(Date.now()<SPEECH_LOCK)return;                          // do not talk over a result just landed
 press(BUSY?"running…":(nx.key?nx.label:(nx.done?"the plan is built":"nothing queued yet")),
       BUSY?"":(nx.key?((nx.status||"planned")+(nx.feature?" · "+nx.feature:"")):(nx.command||"")));
 el("pulsenote").innerHTML=s.seat&&s.seat.holder
  ?`<span class="chip miss">${esc(s.seat.holder)}</span> ${Math.round(s.seat.held_s||0)}s on the seat`
  :"seat free · nothing running";
 [...el("slots").children].forEach((p,i)=>p.className=i<((s.seat&&s.seat.slots)||0)?"on":"");
 const held2=!!(s.seat&&s.seat.holder),secs=Math.round((s.seat&&s.seat.held_s)||0);
 el("dial").style.setProperty("--arc",held2?Math.min(360,secs*6)+"deg":"0deg");
 el("dialn").textContent=held2?secs+"s":"idle";el("dialn").style.color=held2?"var(--dim)":"var(--ink3)";
 el("seatkv").innerHTML=row("seat",held2?`<span class="chip miss">${esc(s.seat.holder)}</span>`
  :`<span class="chip">free</span>`)+row("slots",((s.seat&&s.seat.slots)||0)+" of 4 busy");
 el("dot").className="dot "+(BUSY?"hot":(held2||((s.seat&&s.seat.slots)||0)?"on":""));
 LAST=s.last_action||LAST;
 if(Object.keys(LAST).length){el("out").textContent=(LAST.tail||LAST.status||"").trim();
  el("lastmeta").textContent=`key ${LAST.key} → exit ${LAST.exit} · ${LAST.secs}s`}
}
function pill(k,v,c){return `<span class="pill ${c||""}"><span>${esc(k)}</span><b>${esc(v)}</b></span>`}
function drawShots(sc){
 const f=(sc&&sc.frames)||[];el("framemeta").textContent=f.length?
  `${sc.unreviewed} of ${f.length} not yet reviewed`:"no frame captured yet";
 el("shots").innerHTML=f.length?f.map(x=>`<div class="shot" onclick="openArt('${esc(x.path)}')">
   <img src="/api/artefact/img?path=${encodeURIComponent(x.path)}&token=${encodeURIComponent(TOK)}"
    alt="captured frame" loading="lazy">
   <div class="cap"><span>${(x.bytes/1024).toFixed(0)} KiB</span>
    <span class="chip ${x.looked?"look":"unknown"}">${x.looked?("looked"+(x.verdict?" · "+esc(x.verdict):"")):"not reviewed"}</span>
   </div></div>`).join("")
  :`<div class="note">nothing on screen yet — a frame lands here the first time the engine captures one.
    A frame counts as seen only once vision has reviewed those exact bytes.</div>`;
}
function drawPanels(sections){
 const want=["gaps","objective","evidence","checkpoints","steer","host","status","team"];
 const names=want.filter(k=>sections[k]).concat(Object.keys(sections).filter(k=>!want.includes(k)));
 el("panels").innerHTML=names.map(name=>{const s=sections[name];
  const body=s.ok?Object.entries(s.rows||{}).map(([k,v])=>row(k,esc(v))).join("")
   :row("here",`<span class="chip unknown">${esc(s.missing||"nothing here")}</span>`);
  const unk=(s.unknown&&s.unknown.length)?`<div class="note">not measured: `
    +s.unknown.slice(0,8).map(u=>`<span class="chip unknown">${esc(u)}</span>`).join(" ")+"</div>":"";
  const src=String(s.source||""),tail=src.split("/").pop();
  const link=/\.(json|jsonl|log|png|jpg|md)$/.test(src)
   ?` · <a onclick="openArt('${esc(src)}')">${esc(tail)}</a>`:"";
  return `<section class="card"><h2>${esc(name)}<span>${s.ok?"":"absent"}</span></h2>
   <div class="rows">${body||'<span class="note">empty</span>'}</div>${unk}
   <div class="src">from ${esc(src||"?")}${link}</div></section>`}).join("");
}
function drawBill(b){b=b||{};
 if(!b.available){el("billmeta").textContent="";el("bill").innerHTML=
  `<span class="chip unknown">${esc(b.why||"no ledger")}</span>`;return}
 el("billmeta").textContent=num(b.tokens)+" tokens · "+num(b.sessions)+" role sessions";
 const max=Math.max(1,...(b.features||[]).map(f=>f.tokens||0));
 el("bill").innerHTML=(b.features||[]).length?`<table><thead><tr><th>feature</th><th>state</th>
  <th class="r">tokens</th><th class="r">reads</th><th class="r">wall</th><th class="r">skipped</th>
  </tr></thead><tbody>`+b.features.map(f=>`<tr>
   <td>${esc((f.sha?f.sha+" ":"")+(f.feature||"")).slice(0,30)}</td>
   <td><span class="chip ${f.status==="done"?"held":f.status?"miss":"unknown"}">${esc(f.status)}</span></td>
   <td class="r">${num(f.tokens)}<div class="bar" style="height:3px;border-radius:2px;
     background:linear-gradient(90deg,var(--violet),var(--cool));margin-top:3px;width:${
     Math.round(100*(f.tokens||0)/max)}%"></div></td>
   <td class="r">${num(f.reads)}</td><td class="r">${(f.secs||0).toFixed(1)}s</td>
   <td class="r">${(f.skipped||[]).join(", ")||"—"}</td></tr>`).join("")+"</tbody></table>"
  :`<span class="chip unknown">the ledger is empty</span>`;
}
async function refresh(){if(BUSY)return;
 try{const s=await get("/api/state");
  el("clock").textContent="refreshed "+new Date().toLocaleTimeString();
  ACT=s.actions||[];PAD=s.pad||[];
  drawPad();drawHud(s);drawShots(s.showcase);drawPanels(s.sections||{});drawBill(s.bill);
  if(MENU)menuList(MENU);
 }catch(e){el("clock").textContent="offline";el("dot").className="dot";toast(e.message,true)}}
function openHelp(){el("controls-help").classList.add("open")}
function closeHelp(){el("controls-help").classList.remove("open");
 localStorage.setItem("gb-seen","1")}
function openMenu(){el("menu").classList.add("open");menuList(MENU);setTimeout(()=>el("menuq").focus(),30)}
function menuList(q){
 MENU=q||"";const needle=(q||"").toLowerCase();
 const items=[];
 PAD.forEach(b=>items.push({t:`[${b.button}] ${b.caption}`,d:b.kind==="action"?"key "+b.key:"panel",
   on:()=>{closeMenu();fireKey(b.key)}}));
 ACT.forEach(a=>items.push({t:a.label,d:a.argv.join(" "),on:()=>{closeMenu();run(a.key)}}));
 (window.ARTS||[]).forEach(p=>items.push({t:p.split("/").pop(),d:p,on:()=>{closeMenu();openArt(p)}}));
 el("menu-list").innerHTML=items.filter(i=>!needle||i.t.toLowerCase().includes(needle)||
  i.d.toLowerCase().includes(needle)).map((i,idx)=>
  `<button class="leg" onclick="MENU_ACT[${items.indexOf(i)}]()"><span class="k">▶</span>
   <span class="t">${esc(i.t)}<i>${esc(i.d)}</i></span></button>`).join("")||
  `<span class="note">nothing matches</span>`;
 window.MENU_ACT=items.map(i=>i.on);
}
function closeMenu(){el("menu").classList.remove("open");MENU=""}
async function openArt(p){
 try{const a=await get("/api/artefact?path="+encodeURIComponent(p));
  el("dpath").textContent=a.path+(a.truncated?" · truncated":"");
  el("dtext").textContent=a.text;el("drawer").classList.add("open");
  try{const l=await get("/api/artefacts");window.ARTS=(l.artefacts||[]).map(x=>x.path)}catch(e){}}
 catch(e){toast(e.message,true)}}
addEventListener("keydown",e=>{
 if(el("drawer").classList.contains("open")||el("menu").classList.contains("open")){
  if(e.key==="Escape"){document.querySelectorAll(".overlay.open").forEach(o=>o.classList.remove("open"));
   closeMenu();return}}
 if(el("controls-help").classList.contains("open")){closeHelp();e.preventDefault();return}
 if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==="k"){e.preventDefault();openMenu();return}
 if(e.key==="Escape"){closeMenu();closeHelp();return}
 const typing=/^(INPUT|TEXTAREA)$/.test(document.activeElement.tagName);
 if(typing)return;
 if(e.key==="?"||e.key==="h"){openHelp();return}
 if(e.key==="Enter"){const ab=PAD.find(b=>b.button==="A");        // Enter = whatever A is bound to
                   if(ab)fireKey(ab.key);return}
 if(e.key==="ArrowUp"){nav("nav-up");return}
 if(e.key==="ArrowDown"){nav("nav-down");return}
 if(e.key==="ArrowLeft"){nav("nav-prev");return}
 if(e.key==="ArrowRight"){nav("nav-next");return}
 if(e.key==="t"){toggleMode();return}
 // only keys the table actually binds are live; the page owns no vocabulary of its own
 if(LIVE.has(e.key)){e.preventDefault();fireKey(e.key)}
});
el("menuq").addEventListener("input",e=>menuList(e.target.value));
["menu","drawer"].forEach(id=>el(id).onclick=e=>{if(e.target.id===id){closeMenu();
 if(id==="drawer")e.target.classList.remove("open")}});
el("controls-help").onclick=e=>{if(e.target.id==="controls-help")closeHelp()};
if(localStorage.getItem("gb-calm")==="0")document.body.classList.remove("calm");
if(localStorage.getItem("gb-seen")!=="1")openHelp();
refresh();setInterval(refresh,2000);
</script></body></html>"""
