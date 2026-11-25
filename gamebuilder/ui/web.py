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

Four rules this file is built to make unbreakable, each asserted in `tests/test_ui_web.py`:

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
4. **it is obvious, and it measures what is obvious.** The screen asks the first unfinished question of
   `guide.JOURNEY` and nothing else, in the operator's words; a step is ticked by the artefact it
   produces, never by the button that was pressed, and "nobody has measured that" is a state the page
   shows instead of a flattering zero. The technical view is one key away (`d`), fed by the same state.

Strictly headless, still: the box opens no window and needs no display. It serves bytes; the
operator's own browser draws them. No dependencies, no CDN, no external font — the page is one
self-contained document, which is also what makes it work over SSH with no internet on the Spark.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from .console import ACTIONS, Console
from .guide import HUMAN, JARGON, JOURNEY, PLAIN, Step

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


# --------------------------------------------------------------------------- the read side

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
            # the guided flow travels with the state: the client owns no steps, no labels, no commands
            "journey": self._journey(),
            "artefacts": self.artefact_index(),
            "human": dict(HUMAN),
            "plain": dict(PLAIN),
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

    # ------------------------------------------------------------------ the guided flow
    def _measured(self) -> dict[str, Any]:
        """Completion, read off the files the lanes actually write. Nothing here is remembered.

        This is the honesty the wizard depends on: a step is finished when its artefact exists, and
        never because a button was pressed. Each fact is False (not started), None (nobody measured)
        or True (the file says so) — and the `*_why` strings say why an unknown is unknown, so the
        screen can tell "not yet" from "cannot tell" without either becoming a zero.
        """
        from ..core.evidence import LEDGER_FILE, EvidenceLedger
        from ..core.vision import review_is_current

        root = self.ws / ".gamebuilder"
        facts: dict[str, Any] = {"planned": None, "built": None, "look": None, "seen": None,
                                "played": None, "shipped": None, "why": {}}

        def read_json(path: Path) -> dict[str, Any]:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}
            return data if isinstance(data, dict) else {}

        # the plan: a roadmap on disk, with features in it
        plan_path = root / "roadmap.json"
        plan = read_json(plan_path)
        feats = plan.get("features") if isinstance(plan.get("features"), list) else []
        facts["planned"] = bool(feats)
        if not facts["planned"]:
            facts["why"]["planned"] = ("the plan file is torn — something was agreed, none of it survived"
                                        if plan_path.exists() else "no plan on disk yet")

        # the look: the art tool refuses an unmeasurable target, so a written bible means a chosen one
        bible = read_json(root / "art_bible.json")
        if bible:
            chosen = [k for k in ("palette", "references", "materials", "lighting", "camera", "feel")
                      if bible.get(k)]
            facts["look"] = bool(chosen)
            if not chosen:
                facts["why"]["look"] = "the look file holds no target that could be enforced"
        else:
            facts["why"]["look"] = "nobody has set the look yet"

        # something finished: a green evidence record, not a claim
        try:
            records = [r for r in EvidenceLedger(root / LEDGER_FILE).records() if r.feature]
        except OSError:
            records = []
        green = [r for r in records if r.green]
        if records:
            facts["built"] = bool(green)
            if not green:
                facts["why"]["built"] = "every capture so far came back red"
        else:
            facts["why"]["built"] = "the loop has not captured a verdict yet"

        # something seen: a review of those exact bytes, by the same rule the showcase uses
        frames = sorted((root / "frames").glob("*.png"), key=lambda q: q.stat().st_mtime,
                        reverse=True) if (root / "frames").is_dir() else []
        if frames:
            facts["seen"] = any(self._looks(p, review_is_current) for p in frames)
            facts["why"]["seen"] = "" if facts["seen"] else "nobody has looked at these frames yet"
        else:
            facts["why"]["seen"] = "no screens have been captured yet"

        # something played: an instrumented playtest report, written by the playtest lane
        played = sorted((root / "playtest").glob("*.json")) if (root / "playtest").is_dir() else []
        if played:
            facts["played"] = bool(read_json(played[-1]))
            if not facts["played"]:
                facts["why"]["played"] = "the playtest report is empty or unreadable"
        else:
            facts["why"]["played"] = "nobody has played it yet"

        facts["shipped"] = None
        facts["why"]["shipped"] = ("a build is on your machine; publishing is your own typed "
                                   "command, and nothing here knows whether you ran it")
        return facts

    @staticmethod
    def _looks(frame: Path, checker) -> bool:
        try:
            return bool(checker(frame))
        except OSError:
            return False

    def _journey(self) -> list[dict[str, Any]]:
        """The wizard: each step, what it asks, what its button runs, and whether it is truly done.

        The first unfinished step is the one the screen puts in front of the operator; everything else
        is a small row underneath. Optional steps never hold the flow up.
        """
        facts = self._measured()
        out: list[dict[str, Any]] = []
        for n, st in enumerate(JOURNEY):
            # a step needs typing when its command has a placeholder the operator must fill in —
            # {dir} is filled by the panel, so it does not count as a question
            asks = bool(st.run) and any(a.startswith("{") and "dir" not in a for a in st.run)
            why = facts.get("why", {}).get(st.done, "") if facts.get(st.done) is None else ""
            out.append({"n": n, "ask": st.ask, "button": st.button, "why": st.why,
                        "hint": (f"e.g. {st.hint}" if n == 0 and st.hint else st.hint),
                        "manual": st.manual, "optional": st.optional, "unknown": why,
                        "done": facts.get(st.done), "needs_text": asks, "has_button": bool(st.run)})
        return out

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
            return {"available": False, "why": "no run has billed itself yet",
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

    def run_step(self, n: int, text: str = "") -> dict[str, Any]:
        """One guided step — the terminal's flow, behind the browser's lock.

        The browser holds nothing of its own about the journey: the step table, the completion facts
        and the command all live in `ui/console.py` and `ui/guide.py`, so the two screens cannot
        tick different boxes for the same game.
        """
        # the panel refuses to *offer* something that cannot run; a command that runs and fails is
        # a result (exit code + status), which is a different thing and stays a 200
        try:
            step = JOURNEY[int(n)]
        except (ValueError, IndexError, TypeError):
            raise Refused(400, f"no step {n!r} — this flow has {len(JOURNEY)} steps") from None
        if not step.run:
            raise Refused(400, step.manual or f"{step.ask} has no button in this build")
        if any(a.startswith("{") and "dir" not in a for a in step.run) and not (text or "").strip():
            raise Refused(400, f"{step.ask} — type an answer first")
        if self._busy:
            raise Refused(409, f"the panel runs one action at a time; {self._busy} is still going")
        with self._lock:
            self._busy = f"step {n}"
        try:
            import io
            from contextlib import redirect_stdout

            buf = io.StringIO()
            t0 = time.monotonic()
            with redirect_stdout(buf):
                exit_code, status = self.console.run_step(n, text)
            record = {"key": f"step:{n}", "argv": _step_argv(n, text, self.ws),
                      "exit": int(exit_code), "status": _plain(status, PLAIN),
                      "secs": round(time.monotonic() - t0, 2), "at": time.time(),
                      "tail": buf.getvalue()[-20_000:]}
            self.last_action = record
            return dict(record)
        finally:
            self._busy = ""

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
        # Two shapes of request, both naming something in a server-side table: a key from the console's
        # action list, or a numbered step of the guided flow. A body carrying an argv, a command or a
        # path is refused — that would be a shell with a friendly face.
        if "argv" in body or "command" in body or "cmd" in body:
            raise Refused(400, "the panel runs what its tables name, not what a page asks for")
        text = str(body.get("text") or body.get("note") or "")[:4000]
        if "step" in body:
            return self._json(200, self.cockpit.run_step(body["step"], text))
        key = str(body.get("key") or "")
        return self._json(200, self.cockpit.run(key, note=text))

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
# One document, no dependencies: no CDN, no font download, no build step — which is what
# lets a builder on a headless Spark behind SSH open it and have it work offline.
#
# It opens like a game rather than like a dashboard — the project's name, one question, one big button —
# and the whole flow it walks is served (`guide.JOURNEY`): the client holds no steps, no labels and no
# commands, so the wizard cannot become a second opinion about whether you have a game yet.


# ─── helpers the two screens share ──────────────────────────────────────────────────────────────

def _plain(text: str, table: dict[str, str] | None = None) -> str:
    """Developer words out of the sentence a person is handed; the facts underneath stay as they are.

    The client applies the same table to everything it renders; this is for the strings the *server*
    puts on the wire, which are the ones that would otherwise arrive in jargon.
    """
    out = str(text or "")
    for word in (table if table is not None else PLAIN):
        out = re.sub(rf"\b{re.escape(word)}\b", table[word], out, flags=re.I)
    return out


def _step_argv(n: int, text: str, ws: Path) -> list[str]:
    """The command a step runs, for the audit record — the same substitution the console performs."""
    try:
        step = JOURNEY[int(n)]
    except (ValueError, IndexError, TypeError):
        return []
    if not step.run:
        return []
    return [a.replace("{dir}", str(ws)).replace("{idea}", (text or "").strip())
             .replace("{note}", (text or "").strip()) for a in step.run]


# ─── the page ───────────────────────────────────────────────────────────────────────────────────
# One self-contained document: no CDN, no font download, no build step — so it works over SSH on a
# Spark with no internet. It opens like a game does: the name of the thing, one question, one big
# button. Everything technical — the spine, the claims queue, the evidence and cost records, the seat,
# the file each number came from — sits in the developer fold on `d`, which the same state fills.

# ─── the page ───────────────────────────────────────────────────────────────────────────────────
# One self-contained document: no CDN, no font download, no build step — so it works over SSH on a
# Spark with no internet. It opens like a game does — the name of the thing, one question, one big
# button — and every technical panel (the ladder, the queue, the evidence and cost records, the seat,
# the file each number came from) lives behind `developer view`, filled from the same state.

_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
:root{color-scheme:dark;
 --bg:#07080b;--panel:#0d1016;--raise:#141922;--line:#1d232e;--line2:#2b3441;
 --ink:#e9edf4;--ink2:#9aa8ba;--ink3:#5d6a7c;
 --go:#3ee08f;--cool:#6aa5ff;--violet:#b389ff;--dim:#f2b03a;--miss:#ff5c70;
 --sans:system-ui,-apple-system,"Segoe UI",Roboto,Ubuntu,sans-serif;
 --mono:ui-monospace,SFMono-Regular,"JetBrains Mono",Menlo,Consolas,monospace;--r:20px}
@media(prefers-color-scheme:light){:root{color-scheme:light;--bg:#f6f7f9;--panel:#fff;--raise:#eff2f6;
 --line:#e3e7ed;--line2:#cfd6e0;--ink:#0b1018;--ink2:#4b5a6d;--ink3:#8592a4}}
*{box-sizing:border-box}html,body{margin:0;min-height:100%}
body{background:var(--bg);color:var(--ink);font:15px/1.55 var(--sans);padding:18px;
 -webkit-font-smoothing:antialiased}
body::before{content:"";position:fixed;inset:-45% -12% auto;height:80%;pointer-events:none;z-index:-1;
 background:radial-gradient(58% 60% at 16% 0%,rgba(106,165,255,.17),transparent 70%),
  radial-gradient(50% 55% at 84% 2%,rgba(179,137,255,.15),transparent 70%),
  radial-gradient(42% 50% at 48% 0%,rgba(62,224,143,.09),transparent 70%)}
.wrap{max-width:1180px;margin:0 auto;display:flex;flex-direction:column;gap:16px}
header{display:flex;align-items:center;gap:10px}
.mark{width:24px;height:24px;border-radius:8px;position:relative;flex:0 0 24px;
 background:conic-gradient(from 140deg,var(--go),var(--cool),var(--violet),var(--go))}
.mark::after{content:"";position:absolute;inset:4px;border-radius:5px;background:var(--bg)}
.b{font:650 13px/1 var(--sans)}
.dir{font:11px/1 var(--mono);color:var(--ink3);max-width:44ch;overflow:hidden;
 text-overflow:ellipsis;white-space:nowrap}
.live{margin-left:auto;display:flex;align-items:center;gap:9px;font:11px/1 var(--mono);color:var(--ink3)}
button{font:inherit;color:inherit;background:none;border:0;cursor:pointer}
.tb{padding:5px 11px;border-radius:9px;border:1px solid var(--line2);background:var(--raise);
 font:600 11px/1.6 var(--sans);color:var(--ink2)}
.tb[aria-pressed=true]{color:var(--cool);border-color:var(--cool)}
.dot{width:7px;height:7px;border-radius:50%;background:var(--ink3)}
.dot.on{background:var(--go);box-shadow:0 0 10px 1px rgba(62,224,143,.5)}
.dot.hot{background:var(--dim);box-shadow:0 0 10px 1px rgba(242,176,58,.55)}
.card{background:linear-gradient(180deg,var(--panel),rgba(13,16,22,.55));border:1px solid var(--line);
 border-radius:var(--r);padding:18px;box-shadow:0 26px 60px -40px #000}
h3{margin:0 0 10px;font:600 10px/1.6 var(--sans);letter-spacing:.16em;text-transform:uppercase;color:var(--ink3)}
.hero{text-align:center;padding:44px 22px 30px;position:relative;overflow:hidden}
.eyebrow{font:600 11px/1 var(--mono);letter-spacing:.22em;text-transform:uppercase;color:var(--ink3)}
h1{margin:10px 0 4px;font:800 clamp(30px,5.4vw,54px)/1.05 var(--sans);letter-spacing:-1.1px}
.ask{font:600 clamp(17px,2.4vw,22px)/1.3 var(--sans);margin:16px 0 14px}
.askbox{display:flex;gap:10px;justify-content:center;align-items:stretch;flex-wrap:wrap}
.askbox input{width:min(560px,92%);padding:15px 17px;border-radius:14px;background:var(--raise);
 color:var(--ink);border:1px solid var(--line2);font:16px/1.4 var(--sans)}
.askbox input:focus{outline:none;border-color:var(--cool);box-shadow:0 0 0 4px rgba(106,165,255,.14)}
.big{padding:15px 26px;border-radius:14px;font:700 16px/1 var(--sans);color:#04120b;white-space:nowrap;
 background:linear-gradient(120deg,var(--go),var(--cool));transition:transform .14s,filter .14s,opacity .2s}
.big:hover{transform:translateY(-1px);filter:brightness(1.1)}
.big:disabled{opacity:.45;cursor:progress;transform:none}
.why{margin:12px auto 0;max-width:68ch;font:13px/1.55 var(--sans);color:var(--ink2)}
.status{min-height:22px;margin-top:14px;font:600 13px/1.4 var(--sans)}
.status em{font:11px/1.4 var(--mono);color:var(--ink3);font-style:normal;margin-left:8px}
.steps{display:flex;gap:8px;justify-content:center;flex-wrap:wrap;margin-top:20px}
.stp{display:flex;gap:8px;align-items:center;padding:6px 12px;border-radius:99px;border:1px solid var(--line);
 background:var(--raise);font:600 12px/1 var(--sans);color:var(--ink2)}
.stp .m{width:16px;height:16px;border-radius:50%;display:grid;place-items:center;font:700 9px/1 var(--mono);
 border:1px solid var(--line2);color:var(--ink3)}
.stp[data-d=1]{color:var(--ink);border-color:rgba(62,224,143,.45)}
.stp[data-d=1] .m{background:rgba(62,224,143,.16);border-color:var(--go);color:var(--go)}
.stp[data-d=now]{border-color:var(--cool);color:var(--ink);box-shadow:0 0 0 3px rgba(106,165,255,.12)}
.stp[data-d=unk] .m{border-style:dashed;color:var(--dim)}
.stp[data-d=0]{opacity:.72}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(266px,1fr));gap:14px}
.rows{display:flex;flex-direction:column;gap:7px}
.row{display:grid;grid-template-columns:minmax(84px,38%) 1fr;gap:10px;align-items:baseline}
.row dt{font:11px/1.5 var(--mono);color:var(--ink3)}
.row dd{margin:0;font:13px/1.5 var(--sans)}
.chip{display:inline-block;padding:1px 9px;border-radius:99px;border:1px solid var(--line2);
 background:var(--raise);font:10px/1.8 var(--mono);color:var(--ink2)}
.chip.unk{color:var(--dim);border-style:dashed;border-color:rgba(242,176,58,.5)}
.chip.ok{color:var(--go);border-color:rgba(62,224,143,.45)}
.chip.bad{color:var(--miss);border-color:rgba(255,92,112,.5)}
.chip.seen{color:var(--cool);border-color:rgba(106,165,255,.5)}
.meter{height:8px;border-radius:99px;background:var(--raise);border:1px solid var(--line);overflow:hidden}
.meter i{display:block;height:100%;background:linear-gradient(90deg,var(--cool),var(--go));
 transition:width .7s cubic-bezier(.2,.7,.2,1)}
.pips{display:flex;gap:5px;margin:10px 0 8px}
.pips i{flex:1;height:7px;border-radius:4px;background:var(--raise);border:1px solid var(--line2)}
.pips i.held{background:var(--go);border-color:var(--go)}
.pips i.missed{background:var(--miss);border-color:var(--miss)}
.pips i.unknown{border-style:dashed;border-color:var(--dim);
 background:repeating-linear-gradient(45deg,var(--raise) 0 4px,transparent 4px 8px)}
.strip{display:flex;gap:10px;overflow-x:auto}
.shot{flex:0 0 auto;width:190px;border-radius:12px;overflow:hidden;border:1px solid var(--line2);
 background:var(--raise);cursor:pointer;padding:0;text-align:left}
.shot img{display:block;width:100%;height:108px;object-fit:cover;background:#04060a}
.shot .c{padding:6px 8px;font:10px/1.4 var(--mono);color:var(--ink3);display:flex;justify-content:space-between;gap:6px}
.devg{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:14px}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th{text-align:left;font:600 9.5px/1.8 var(--mono);color:var(--ink3);letter-spacing:.06em;
 text-transform:uppercase;border-bottom:1px solid var(--line);padding:4px 6px}
td{font:12px/1.5 var(--mono);padding:5px 6px;border-bottom:1px dashed var(--line)}
tr:last-child td{border-bottom:0}td.r{text-align:right}
.src{font:10px/1.6 var(--mono);color:var(--ink3);margin-top:9px;word-break:break-all}
.src a{color:var(--cool);text-decoration:none;border-bottom:1px dotted var(--line2);cursor:pointer}
pre{margin:0;max-height:210px;overflow:auto;background:var(--raise);border:1px solid var(--line);
 border-radius:12px;padding:11px;font:11px/1.55 var(--mono);color:var(--ink2);white-space:pre-wrap}
.keys{display:flex;flex-wrap:wrap;gap:7px}
kbd{font:600 11px/1.8 var(--mono);border:1px solid var(--line2);border-bottom-width:2px;border-radius:7px;
 padding:0 8px;background:var(--raise);color:var(--ink2);cursor:pointer}
kbd i{font-style:normal;font-weight:400;color:var(--ink3);font-family:var(--sans);font-size:11px;margin-left:6px}
.overlay{position:fixed;inset:0;background:rgba(4,6,9,.84);display:none;place-items:center;padding:20px;
 z-index:9;backdrop-filter:blur(3px)}
.overlay.open{display:grid}
.sheet{width:min(760px,100%);max-height:90vh;overflow:auto;background:var(--panel);
 border:1px solid var(--line2);border-radius:var(--r);padding:24px}
.sheet h2{margin:0 0 8px;font:800 clamp(22px,3.4vw,32px)/1.1 var(--sans);letter-spacing:-.6px}
.sheet p{margin:0 0 12px;color:var(--ink2);font:14px/1.6 var(--sans)}
.toast{position:fixed;right:18px;bottom:18px;max-width:440px;background:var(--raise);
 border:1px solid var(--line2);border-left:3px solid var(--cool);border-radius:12px;padding:12px 14px;
 font:13px/1.5 var(--sans);opacity:0;transform:translateY(8px);transition:.25s;pointer-events:none;z-index:11}
.toast.show{opacity:1;transform:none}.toast.bad{border-left-color:var(--miss)}
.hint{margin-top:12px;text-align:center;font:11px/1.5 var(--mono);color:var(--ink3)}
.dev{display:none;flex-direction:column;gap:14px}
body.dev .dev{display:flex}
@media(prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
</style></head><body>
<div class="wrap">
 <header><span class="mark"></span><span class="b">gamebuilder</span>
  <span class="dir" id="ws">connecting…</span>
  <span class="live">
   <button class="tb" id="devbtn" onclick="toggleDev()" aria-pressed=false title="the technical view (d)">developer view</button>
   <button class="tb" onclick="openMenu()" title="everything the harness can do (⌘K)">menu</button>
   <span class="dot" id="dot"></span><span id="clock" role="status" aria-live="polite">—</span></span></header>

 <section class="card hero">
  <div class="eyebrow" id="eyebrow">making a game</div>
  <h1 id="title">…</h1>
  <div class="ask" id="ask">What do you want to build?</div>
  <div class="askbox"><input id="answer" placeholder="type your idea…" autocomplete="off" aria-label="your answer">
   <button class="big" id="go" onclick="press()">Start building</button></div>
  <div class="why" id="why"></div>
  <div class="status" id="status" role="status" aria-live="polite"></div>
  <div class="steps" id="steps"></div>
  <div class="hint">Enter whenever · <b>d</b> developer view · <b>⌘K</b> everything else · <b>?</b> help</div>
 </section>

 <section class="cards" id="cards"></section>
 <section class="card"><h3>Screens so far</h3><div class="strip" id="shots"></div></section>

 <div class="dev">
  <section class="card"><h3>The machine it runs on</h3><div id="box"></div></section>
  <div class="devg" id="panels"></div>
  <section class="card"><h3>What it cost, build by build</h3><div id="bill"></div></section>
  <section class="card"><h3>Last thing the panel ran</h3>
   <div id="lastmeta" style="font:11px/1.6 var(--mono);color:var(--ink3);margin-bottom:8px"></div>
   <pre id="out">nothing yet.</pre></section>
  <section class="card"><h3>Keyboard</h3><div class="keys" id="keys"></div></section>
 </div>
</div>

<div class="overlay" id="welcome"><div class="sheet">
 <h2>Let's make a game.</h2>
 <p>Type what you want to build, in one sentence, and press <b>Start building</b>. The team plans it,
  builds the first thing you can actually do, checks it, and shows you a screen when it lands. On this
  machine that takes a few minutes — you can close this tab and come back.</p>
 <div style="text-align:center"><button class="big" onclick="closeWelcome()">I'm ready</button></div>
 <div class="hint">press any key</div></div></div>

<div class="overlay" id="menu"><div class="sheet">
 <h2>Everything the harness can do</h2>
 <p>Each of these is a command the terminal answers too — the panel runs the same one, with the same
  guard rails in front of it.</p>
 <input id="menuq" placeholder="filter…" autocomplete="off" style="width:100%;padding:11px 13px;
  border-radius:12px;background:var(--raise);color:var(--ink);border:1px solid var(--line2);font:15px/1.4 var(--sans)">
 <div id="menu-list" style="display:grid;gap:8px;margin-top:12px"></div>
 <div class="hint">esc to close</div></div></div>

<div class="overlay" id="drawer"><div class="sheet"><h3 id="dpath"></h3><pre id="dtext"></pre></div></div>
<div class="toast" id="toast"></div>

<script>
const TOK=new URLSearchParams(location.search).get("token")||"";
const HDR={"Content-Type":"application/json","X-GB-Token":TOK};
const el=id=>document.getElementById(id);
const esc=s=>String(s??"").replace(/[&<>]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));
const num=n=>Number(n||0).toLocaleString("en-US");
let S={},STEP=0,BUSY=false,PLAIN={},ACT=[];

/* one state, two vocabularies: the same rows, relabelled for whoever is looking */
function plain(t){let o=String(t??"");for(const k in PLAIN)
 o=o.split(new RegExp(k,"gi")).join(PLAIN[k]);return o}
async function get(p){const r=await fetch(p,{headers:HDR});const j=await r.json();
 if(!r.ok)throw new Error(plain(j.refused||("http "+r.status)));return j}
async function post(b){const r=await fetch("/api/action",{method:"POST",headers:HDR,
 body:JSON.stringify(b)});const j=await r.json();
 if(!r.ok)throw new Error(plain(j.refused||("http "+r.status)));return j}
function toast(m,bad){const t=el("toast");t.textContent=m;t.className="toast show"+(bad?" bad":"");
 clearTimeout(toast._);toast._=setTimeout(()=>t.className="toast",6000)}
function say(txt,meta){el("status").innerHTML=esc(txt)+(meta?`<em>${esc(meta)}</em>`:"")}
function toggleDev(){const on=document.body.classList.toggle("dev");
 el("devbtn").setAttribute("aria-pressed",on?"true":"false");
 localStorage.setItem("gb-dev",on?"1":"0")}

/* ── the guided flow: the first unfinished step is the only thing the hero asks ──────────────── */
function currentStep(){const j=S.journey||[];
 const open=i=>j.findIndex(s=>(i==="false"?s.done===false:s.done===null)&&!s.optional);
 const a=open("false");if(a>=0)return a;const b=open("null");return b>=0?b:Math.max(0,j.length-1)}
function showStep(i){
 STEP=i;const st=(S.journey||[])[i]||{};
 el("ask").textContent=st.ask||"";
 el("answer").style.display=st.needs_text?"":"none";
 if(st.needs_text)el("answer").placeholder=st.hint||"type it…";
 el("go").textContent=BUSY?"Building…":(st.button||"Nothing left to press");
 el("go").disabled=BUSY||!st.has_button;
 el("why").textContent=st.has_button?(st.why||""):(st.manual||st.why||"");
 el("steps").innerHTML=(S.journey||[]).map((x,k)=>`<button class="stp" data-d="${
   x.done===true?1:(x.done===null?"unk":(k===STEP?"now":"0"))}" onclick="showStep(${k})">
   <span class="m">${x.done===true?"✓":x.done===null?"?":(k===STEP?"▸":k+1)}</span>${esc(x.ask)}</button>`).join("")}
function drawHero(){
 showStep(currentStep());
 el("title").textContent=(S.studio&&S.studio.title)||String(S.workspace||"").split("/").pop()||"your game";
 const m=S.momentum||{};
 el("eyebrow").textContent=m.available?`making a game · ${m.shipped||0} things shipped`:"making a game"}
async function press(){
 const st=(S.journey||[])[STEP]||{};if(!st.has_button||BUSY)return;
 BUSY=true;showStep(STEP);
 say(st.button+" …","a real build takes a few minutes on this box — you can come back");
 try{const r=await post({step:STEP,text:st.needs_text?el("answer").value:""});
  say(r.exit===0?"done — the panels below changed":("that did not work: "+r.status),
      "exit "+r.exit+" · "+r.secs+"s");
  toast(r.exit===0?plain(r.status):r.status,r.exit!==0)}
 catch(e){say(plain(e.message));toast(plain(e.message),true)}
 finally{BUSY=false;refresh()}}

/* ── the four things a person reads, in their words ─────────────────────────────────────────── */
function card(title,body,foot){return `<section class="card"><h3>${esc(title)}</h3>${
 body||'<span class="chip unk">nobody has looked at this yet</span>'}${foot||""}</section>`}
function row(k,v){return `<div class="row"><dt>${esc(plain(k))}</dt><dd>${esc(v)}</dd></div>`}
function rowsOf(name){const s=(S.sections||{})[name];if(!s||!s.ok)return "";
 return Object.entries(s.rows||{}).slice(0,6).map(([k,v])=>row(k,v)).join("")}
function ladder(){const a=S.ascent||{},r=a.rungs||[];if(!r.length)return "";
 const unk=r.filter(x=>x.state==="unknown").length;
 return `<div class="pips">${r.map(x=>`<i class="${x.state}" title="${esc(plain(x.title))}"></i>`).join("")}</div>
  <div class="meter"><i style="width:${Math.round((a.score||0)*100)}%"></i></div>
  <div style="font:11px/1.7 var(--mono);color:var(--ink3);margin-top:6px">${
   Math.round((a.score||0)*100)} of 100 · ${esc(plain(a.next||"nothing left to climb"))}
   · ${unk} not measured</div>`}
function drawCards(){
 const H=S.human||{},b=S.bill||{},m=S.momentum||{};
 el("cards").innerHTML=[
  card(H.objective||"What it can do",rowsOf("objective")||ladder()),
  card(H.gaps||"What still needs doing",rowsOf("gaps")),
  card(H.evidence||"What we actually know",rowsOf("evidence")),
  card(H.team||"What it cost",b.available
    ?row("shipped",num(m.shipped||0)+" things")+row("last build",num(m.tokens_recent||0)+" tokens")
      +row("in a row",num(m.streak||0)+" features")
    :`<span class="chip unk">${esc(plain(b.why||"nothing has run yet"))}</span>`)
 ].join("")}
function drawShots(){
 const f=(S.showcase||{}).frames||[];
 el("shots").innerHTML=f.length?f.map(x=>`<button class="shot" onclick="openArt('${esc(x.path)}')">
   <img src="/api/artefact/img?path=${encodeURIComponent(x.path)}&token=${encodeURIComponent(TOK)}"
    alt="a screen from your game" loading="lazy">
   <div class="c"><span>${(x.bytes/1024).toFixed(0)} KiB</span>
    <span class="chip ${x.looked?"seen":"unk"}">${x.looked?"looked at"+(x.verdict?" · "+esc(x.verdict):"")
     :"nobody has looked yet"}</span></div></button>`).join("")
  :`<span class="chip unk">no screens yet — they appear here while the team builds</span>`}

/* ── the developer fold: everything technical, from the very same numbers ────────────────────── */
function drawDev(){
 const sec=S.sections||{},seat=S.seat||{},b=S.bill||{};
 el("box").innerHTML=`<div class="rows">
  ${row("who is using the GPU",seat.holder?`<span class="chip bad">${esc(seat.holder)}</span> ${
    Math.round(seat.held_s||0)}s`:`<span class="chip ok">free</span>`)}
  ${row("model slots",(seat.slots||0)+" of 4 busy")}${seat.note?row("the box",seat.note):""}
  ${(sec.host&&sec.host.ok)?Object.entries(sec.host.rows||{}).slice(0,4).map(([k,v])=>row(k,v)).join(""):""}
  </div>`;
 el("panels").innerHTML=Object.keys(sec)
  .filter(k=>!["objective","gaps","evidence","team","host"].includes(k))
  .map(name=>{const s=sec[name];
   const body=s.ok?Object.entries(s.rows||{}).slice(0,9).map(([k,v])=>row(k,v)).join("")
    :`<span class="chip unk">${esc(s.missing||"nothing here yet")}</span>`;
   const src=String(s.source||""),link=/\.(json|jsonl|log|png|jpg|md)$/.test(src)
    ?` · <a onclick="openArt('${esc(src)}')">open</a>`:"";
   return `<section class="card"><h3>${esc(name)}${s.ok?"":" · absent"}</h3>
    <div class="rows">${body}</div><div class="src">from ${esc(src||"?")}${link}</div></section>`}).join("")||
  `<span class="chip unk">nothing to show yet</span>`;
 if(b.available){const max=Math.max(1,...(b.features||[]).map(f=>f.tokens||0));
  el("bill").innerHTML=`<table><thead><tr><th>feature</th><th>state</th><th class="r">tokens</th>
   <th class="r">reads</th><th class="r">wall</th><th class="r">skipped</th></tr></thead><tbody>`
   +(b.features||[]).map(f=>`<tr><td>${esc(((f.sha||"")+" "+(f.feature||"")).trim()).slice(0,30)}</td>
    <td><span class="chip ${f.status==="done"?"ok":f.status?"bad":"unk"}">${esc(f.status||"?")}</span></td>
    <td class="r">${num(f.tokens)}<div style="height:3px;border-radius:2px;margin-top:3px;width:${
     Math.round(100*(f.tokens||0)/max)}%;background:linear-gradient(90deg,var(--violet),var(--cool))"></div></td>
    <td class="r">${num(f.reads)}</td><td class="r">${(f.secs||0).toFixed(1)}s</td>
    <td class="r">${(f.skipped||[]).join(", ")||"—"}</td></tr>`).join("")+"</tbody></table>";
 } else el("bill").innerHTML=`<span class="chip unk">${esc(plain(b.why||"nothing has run yet"))}</span>`;
 const L=S.last_action||{};
 el("lastmeta").textContent=Object.keys(L).length
  ?`${L.key} · ${(L.argv||[]).join(" ")} → exit ${L.exit} · ${L.secs}s`:"";
 el("out").textContent=(L.tail||L.status||"").trim()||"nothing yet.";
 el("keys").innerHTML=(S.actions||[]).map(a=>`<kbd onclick="runKey('${a.key}')" title="${
   esc((a.argv||[]).join(" "))}">${a.key}<i>${esc(a.label)}</i></kbd>`).join("")
  +`<kbd onclick="openMenu()">⌘K<i>everything else</i></kbd>`}

async function refresh(){if(BUSY)return;
 try{S=await get("/api/state");PLAIN=S.plain||{};
  el("ws").textContent=S.workspace||"";
  el("clock").textContent="live · "+new Date().toLocaleTimeString();
  el("dot").className="dot "+(BUSY?"hot":((S.seat&&S.seat.holder)||"")?"on":"");
  drawHero();drawCards();drawShots();drawDev()}
 catch(e){el("clock").textContent="offline";el("dot").className="dot";toast(plain(e.message),true)}}

async function runKey(key){if(BUSY)return;BUSY=true;say("running…","key "+key);
 try{const r=await post({key,note:el("answer").value});
  say(plain(r.status),"exit "+r.exit+" · "+r.secs+"s");toast(r.status,r.exit>1)}
 catch(e){toast(plain(e.message),true)}finally{BUSY=false;refresh()}}

/* ⌘K: everything the harness offers, without needing the words for it */
function openMenu(){el("menu").classList.add("open");menu(el("menuq").value);setTimeout(()=>el("menuq").focus(),30)}
function closeMenu(){el("menu").classList.remove("open")}
function menu(q){
 const n=(q||"").toLowerCase();ACT.length=0;const items=[];
 (S.journey||[]).forEach((st,i)=>items.push({t:(st.button?"▶ ":"· ")+st.ask,
   d:st.why||st.manual||"",on:()=>{closeMenu();showStep(i);if(st.has_button)press()}}));
 (S.actions||[]).forEach(a=>items.push({t:a.label,d:(a.argv||[]).join(" "),
   on:()=>{closeMenu();runKey(a.key)}}));
 (S.artefacts||[]).slice(0,40).forEach(x=>items.push({t:x.path,d:"the file the loop saved",
   on:()=>{closeMenu();openArt(x.path)}}));
 ACT.push(...items.map(i=>i.on));
 el("menu-list").innerHTML=items.map((i,k)=>({i,k})).filter(({i})=>
   !n||i.t.toLowerCase().includes(n)||i.d.toLowerCase().includes(n))
  .map(({i,k})=>`<button class="stp" style="justify-content:flex-start;text-align:left" onclick="ACT[${k}]()">
   <span class="m">▸</span><span>${esc(i.t)}<i style="display:block;font:10px/1.4 var(--mono);
   color:var(--ink3);font-style:normal">${esc(i.d)}</i></span></button>`).join("")
  ||`<span class="chip unk">nothing matches that</span>`}

async function openArt(p){try{const a=await get("/api/artefact?path="+encodeURIComponent(p));
 el("dpath").textContent=a.path;el("dtext").textContent=a.text;el("drawer").classList.add("open")}
 catch(e){toast(plain(e.message),true)}}
function closeWelcome(){el("welcome").classList.remove("open");localStorage.setItem("gb-hello","1")}

addEventListener("keydown",e=>{
 if(el("welcome").classList.contains("open")){closeWelcome();return}
 const typing=/^(INPUT|TEXTAREA)$/.test((document.activeElement||{}).tagName||"");
 if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==="k"){e.preventDefault();openMenu();return}
 if(e.key==="Escape"){closeMenu();document.querySelectorAll(".overlay.open").forEach(o=>o.classList.remove("open"));return}
 if(e.key==="Enter"&&typing){e.preventDefault();press();return}
 if(typing)return;
 if(e.key==="d"){toggleDev();return}
 if(e.key==="?"){el("welcome").classList.add("open");return}
 const a=(S.actions||[]).find(x=>x.key===e.key);if(a){e.preventDefault();runKey(a.key)}});
el("menuq").addEventListener("input",e=>menu(e.target.value));
["menu","drawer"].forEach(id=>el(id).onclick=e=>{if(e.target.id===id){closeMenu();
 if(id==="drawer")e.target.classList.remove("open")}});
el("welcome").onclick=e=>{if(e.target.id==="welcome")closeWelcome()};
if(localStorage.getItem("gb-dev")==="1"){document.body.classList.add("dev");
 el("devbtn").setAttribute("aria-pressed","true")}
if(localStorage.getItem("gb-hello")!=="1")el("welcome").classList.add("open");
refresh();setInterval(refresh,2000);
</script></body></html>"""

