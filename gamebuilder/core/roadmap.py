"""The feature ledger — the memory of an agent that is allowed to forget.

M-AUTOPILOT deliberately runs one disposable agent session per feature. That only works if
"what is left to do" lives somewhere other than the context window, because a compacted
transcript is a rumour and a JSON ledger is a fact. So this file is the loop's source of
truth: `gamebuilder`'s TODO items for the *game*, per game project.

Three properties are load-bearing:

* **Deterministic selection.** `next()` orders by (priority, insertion seq), never by dict
  luck or mtime. Two runs on the same ledger pick the same next feature, which is what makes
  a 400-feature autonomous build reproducible and debuggable.
* **Done is earned, not asserted.** `mark_done` requires the commit sha and the verify verdict
  text that justified it. A feature whose session committed nothing stays `planned` and gets
  its attempt counter bumped — the loop retries it later instead of believing it.
* **Blocked is not lost.** A session that cannot do a feature (missing toolchain, needs a human
  decision) marks it `blocked` with a reason, and the loop moves on. Silent skipping is how an
  autonomous system hides that it is stuck.

Atomic writes (tmp + `os.replace`) because this file is what a crash at 4 a.m. must not corrupt.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("gamebuilder.roadmap")

PLANNED, ACTIVE, DONE, BLOCKED, FAILED, SKIPPED = (
    "planned", "active", "done", "blocked", "failed", "skipped")
OPEN_STATUSES = (PLANNED, ACTIVE, FAILED)          # retryable
ALL_STATUSES = (PLANNED, ACTIVE, DONE, BLOCKED, FAILED, SKIPPED)

#: Fallback backlog used only when the agent produced no plan at all. It is ordered the way a
#: vertical slice is actually built — a thing that moves before a thing that looks good — and it
#: is stamped `origin=fallback` so the ledger never pretends the agent authored it.
FALLBACK_BACKLOG: list[tuple[str, str, int]] = [
    ("Playable prototype: player-controlled object with one verb",
     "A keyboard-driven object moves or acts, one scene, no menu. Verify: boots and smoke-runs.", 10),
    ("Win/lose condition with a visible score",
     "The core loop can end, and the result is readable on screen.", 20),
    ("Fixed-camera gameplay scene with lighting",
     "Scene composition, lighting, one material pass. Verify: screenshot + validate.", 30),
    ("Feel pass: juice, screen shake, hit-stop, SFX hooks",
     "The same mechanic has to feel different. One animation/effect budget per event.", 40),
    ("Menu, pause and restart flow",
     "Start, pause, game-over, retry — no dead ends.", 50),
    ("Audio: one music loop plus three SFX on a mix bus",
     "Loudness-checked, no clipping; silent is acceptable, unlabelled is not.", 60),
    ("Difficulty curve over three waves/levels",
     "Escalation expressed as data, not hardcoded numbers in one script.", 70),
    ("Performance and polish pass under the stated budget",
     "Perf monitors inside the GDD budget; fix the worst offender found.", 80),
    ("Build/export artefact and README for a human to run",
     "Something a person can launch; requires export templates.", 90),
]


def slugify(text: str, maxlen: int = 34) -> str:
    s = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^a-zA-Z0-9]+", "-", s).strip("-").lower()
    return (s[:maxlen].rstrip("-")) or "feature"


def _normalise(title: str) -> str:
    """Identity for dedupe: case, punctuation and whitespace do not make a new feature."""
    return re.sub(r"[\s\-_]+", " ", re.sub(r"[^\w\s]", "", (title or "").lower())).strip()


@dataclass
class Feature:
    id: str
    title: str
    detail: str = ""
    status: str = PLANNED
    priority: int = 100
    seq: int = 0
    origin: str = "agent"                  # seed | agent | fallback | operator
    attempts: int = 0
    sha: str = ""
    evidence: str = ""
    verify: str = ""                        # the command that decides it
    acceptance: str = ""                    # what a human would look at
    note: str = ""                          # blocked/failed reason
    ts: float = 0.0
    done_ts: float = 0.0
    session: str = ""
    #: Extra attempts bought by the escape ladder, and the receipts that justify them. `attempts` is
    #: never reset: how many times a feature failed is history the next pass needs, not a counter to
    #: zero out.
    extra_attempts: int = 0
    revivals: list = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}

    @staticmethod
    def from_dict(raw: dict[str, Any], seq: int = 0) -> "Feature":
        f = Feature(id=str(raw.get("id") or slugify(str(raw.get("title") or "feature"))),
                    title=str(raw.get("title") or "").strip() or "(untitled feature)",
                    detail=str(raw.get("detail") or ""),
                    status=str(raw.get("status") or PLANNED),
                    priority=int(raw.get("priority") or 100),
                    seq=int(raw.get("seq") if raw.get("seq") is not None else seq),
                    origin=str(raw.get("origin") or "agent"))
        f.attempts = int(raw.get("attempts") or 0)
        f.sha = str(raw.get("sha") or "")
        f.evidence = str(raw.get("evidence") or "")
        f.verify = str(raw.get("verify") or "")
        f.acceptance = str(raw.get("acceptance") or "")
        f.note = str(raw.get("note") or "")
        f.ts = float(raw.get("ts") or 0.0) or time.time()
        f.done_ts = float(raw.get("done_ts") or 0.0)
        f.session = str(raw.get("session") or "")
        f.extra_attempts = max(0, int(raw.get("extra_attempts") or 0))
        revs = raw.get("revivals")
        f.revivals = [dict(r) for r in revs if isinstance(r, dict) and str(r.get("why") or "").strip()][-6:] \
            if isinstance(revs, list) else []
        if f.status not in ALL_STATUSES:
            f.status = PLANNED
        return f

    @property
    def open(self) -> bool:
        return self.status in OPEN_STATUSES

    def label(self) -> str:
        return f"{self.id} — {self.title}"


class Roadmap:
    """Append-mostly feature ledger with an atomic JSON store and a markdown mirror."""

    def __init__(self, path: Path | str, mirror: Path | str | None = None,
                 max_attempts: int = 3, *, repair_on_corrupt: bool = True):
        """`repair_on_corrupt=False` is the reader's mode: a torn ledger is *reported* and left
        where it is. The rename-to-`.corrupt` is the loop's recovery move, and a screen that
        performs it is destroying the evidence it came to describe (AGENTS.md rule 8)."""
        self.path = Path(path)
        self.mirror = Path(mirror) if mirror else None
        self.max_attempts = max(1, int(max_attempts))
        self.repair_on_corrupt = repair_on_corrupt
        self.features: list[Feature] = []
        self.seed: str = ""
        self.title: str = ""
        self.created: float = 0.0
        self._seq = 0
        self.load()

    # ------------------------------------------------------------------ io
    def load(self) -> bool:
        if not self.path.is_file():
            return False
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8") or "{}")
        except (json.JSONDecodeError, OSError) as exc:
            # Never trust a ledger we cannot read, and never silently wipe it: keep the bad
            # bytes and start clean so the loop can still run.
            if not self.repair_on_corrupt:
                log.warning("roadmap unreadable (%s); left untouched — a read does not quarantine",
                            exc)
                self.features, self._seq = [], 0
                return False
            bad = self.path.with_suffix(".corrupt")
            try:
                self.path.replace(bad)
                log.error("roadmap unreadable (%s); preserved at %s and starting clean", exc, bad)
            except OSError:
                log.error("roadmap unreadable (%s); starting clean", exc)
            self.features, self._seq = [], 0
            return False
        self.seed = str(raw.get("seed") or "")
        self.title = str(raw.get("title") or "")
        self.created = float(raw.get("created") or 0.0)
        self.features = [Feature.from_dict(d, i) for i, d in enumerate(raw.get("features") or [])]
        self._seq = max([f.seq for f in self.features], default=-1) + 1
        return True

    def save(self) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"seed": self.seed, "title": self.title, "created": self.created,
                   "updated": time.time(), "features": [f.to_dict() for f in self.features]}
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)
        if self.mirror:
            try:
                self.mirror.parent.mkdir(parents=True, exist_ok=True)
                mtmp = self.mirror.with_suffix(self.mirror.suffix + ".tmp")
                mtmp.write_text(self.markdown(), encoding="utf-8")
                os.replace(mtmp, self.mirror)
            except OSError as exc:                            # pragma: no cover - mirror is advisory
                log.warning("roadmap mirror write failed: %s", exc)
        return self.path

    # ------------------------------------------------------------- mutation
    def set_seed(self, seed: str, title: str = "") -> None:
        self.seed = seed or self.seed
        self.title = title or self.title or (seed or "")[:60]
        if not self.created:
            self.created = time.time()

    def add(self, title: str, detail: str = "", priority: int = 100, origin: str = "agent",
            verify: str = "", acceptance: str = "", id_hint: str = "") -> Feature:
        """Add a feature, or return the identical one that is already on the ledger.

        Dedupe is by normalised title: a model that re-plans the same feature every session
        would otherwise bury the backlog in near-duplicates and starve the real work.
        """
        title = (title or "").strip().replace("\n", " ")[:200]
        if not title:
            raise ValueError("feature needs a title")
        want = _normalise(title)
        for f in self.features:
            if _normalise(f.title) == want:
                # Later detail/acceptance beats nothing, but never resurrects a done feature.
                changed = False
                if detail and len(detail) > len(f.detail):
                    f.detail, changed = detail, True
                if acceptance and not f.acceptance:
                    f.acceptance = acceptance
                if verify and not f.verify:
                    f.verify = verify
                if priority and priority < f.priority and f.open:
                    f.priority, changed = priority, True
                if changed:
                    self.save()
                return f
        f = Feature(id=id_hint or self._new_id(title), title=title, detail=detail,
                    priority=int(priority), origin=origin, verify=verify,
                    acceptance=acceptance, ts=time.time(), seq=self._seq)
        self._seq += 1
        self.features.append(f)
        self.save()
        return f

    def seed_backlog(self, items: list[dict[str, Any]] | list[tuple[str, str, int]],
                     origin: str = "seed") -> int:
        """Accept dicts or (title, detail, priority) triples. Returns how many were new."""
        added = 0
        for it in items:
            if isinstance(it, dict):
                before = len(self.features)
                self.add(str(it.get("title") or ""), detail=str(it.get("detail") or ""),
                         priority=int(it.get("priority") or 100), origin=origin,
                         verify=str(it.get("verify") or ""),
                         acceptance=str(it.get("acceptance") or ""))
                added += 1 if len(self.features) > before else 0
            else:
                title, detail, prio = it
                before = len(self.features)
                self.add(title, detail=detail, priority=prio, origin=origin)
                added += 1 if len(self.features) > before else 0
        return added

    def seed_fallback(self) -> int:
        return self.seed_backlog(FALLBACK_BACKLOG, origin="fallback")

    def get(self, fid: str) -> Feature | None:
        for f in self.features:
            if f.id == fid:
                return f
        return None

    def _new_id(self, title: str) -> str:
        base = slugify(title)
        candidate, n = base, 2
        have = {f.id for f in self.features}
        while candidate in have:
            candidate, n = f"{base}-{n}", n + 1
        return candidate

    # ------------------------------------------------------------- selection
    def _ceiling(self, f: Feature) -> int:
        """How many attempts this feature may have. The base ceiling is a budget, not a verdict:
        `extra_attempts` is what the escape ladder bought, receipt by receipt."""
        return self.max_attempts + max(0, int(f.extra_attempts or 0))

    def open_features(self) -> list[Feature]:
        return sorted([f for f in self.features if f.open], key=lambda f: (f.priority, f.seq))

    def exhausted(self) -> list[Feature]:
        """Open features that have spent their whole attempt budget — the work the loop walked away from.

        Ranked the way `next()` ranks, so the ladder revives what it would have built next rather than
        whatever the dict remembered last. `blocked` is deliberately absent: that status means a human
        has to decide something, and a loop that revives it is deciding on their behalf.
        """
        return [f for f in self.open_features() if f.attempts >= self.max_attempts]

    def revive(self, fid: str, why: str, extra: int = 1, max_revivals: int = 2) -> Feature | None:
        """Buy a retired feature more attempts, and put the reason on the record. Returns None when refused.

        The loop may not revive by itself: `why` is required and stored, because "run it again" is what
        burned 88 minutes and zero features on the snake project. Reviving is the ladder's answer to an
        empty queue, and the receipts are what makes it auditable afterwards. `attempts` is never reset —
        a feature that failed four times does not become a feature that never failed.
        """
        f = self.get(fid)
        if f is None or not f.open or f.status == DONE:
            return None                                    # not there, done, or waiting on a human
        if not (why or "").strip():
            return None                                    # an unexplained revive is a retry loop
        if len(f.revivals) >= max(0, int(max_revivals)):
            return None                                    # earned its rest
        f.revivals.append({"why": str(why).strip()[:300], "at": time.time(),
                           "extra": max(1, int(extra))})
        f.extra_attempts += max(1, int(extra))
        f.status = PLANNED                                 # back in the queue, note kept as history
        f.ts = time.time()
        self.save()
        return f

    def next(self, exclude: tuple[str, ...] = ()) -> Feature | None:
        """The next feature to attempt, or None when the loop genuinely has nothing left."""
        for f in self.open_features():
            if f.id in exclude:
                continue
            if f.attempts >= self._ceiling(f):
                continue
            return f
        # A feature that burned its attempts is not silently skipped forever: it is retired
        # loudly so `status` can show why the loop stopped having ideas.
        for f in self.open_features():
            if f.attempts >= self._ceiling(f) and f.status != FAILED:
                f.status, f.note = FAILED, f"retired after {f.attempts} attempts without a verified commit"
                self.save()
                log.warning("feature %s retired: %s", f.id, f.note)
        return None

    def mark_active(self, fid: str, session: str = "") -> Feature | None:
        f = self.get(fid)
        if not f:
            return None
        f.status, f.attempts, f.note, f.session = ACTIVE, f.attempts + 1, "", session
        f.ts = time.time()
        self.save()
        return f

    def mark_done(self, fid: str, sha: str, evidence: str, verify_tool: str = "") -> Feature | None:
        """Only the autopilot calls this, and only with a commit sha + captured verdict."""
        f = self.get(fid)
        if not f:
            return None
        if not (sha or "").strip():
            raise ValueError("a feature is only done when it produced a commit")
        f.status, f.sha, f.evidence = DONE, sha.strip()[:12], (evidence or "").strip()[:900]
        f.done_ts, f.ts = time.time(), time.time()
        if verify_tool and not f.verify:
            f.verify = verify_tool
        f.note = ""
        self.save()
        return f

    def mark_planned(self, fid: str, note: str = "") -> Feature | None:
        """Put a feature back in the queue **as neither a pass nor a failure**.

        The only caller is a feature the operator stopped mid-flight. `mark_failed` is not that fact:
        it applies the attempt ceiling, so four Ctrl-Cs in a row would retire a feature the loop never
        got to measure — retirement is the budget that attempts spend (rule 18), not a toll on a
        person's stop sign. `attempts` is not touched here either way: history the next pass needs is
        not a counter to zero out.
        """
        f = self.get(fid)
        if not f:
            return None
        f.status = PLANNED
        f.note = (note or "interrupted").strip()[:400]
        f.ts = time.time()
        self.save()
        return f

    def mark_failed(self, fid: str, reason: str, blocked: bool = False) -> Feature | None:
        f = self.get(fid)
        if not f:
            return None
        f.status = BLOCKED if blocked else PLANNED
        f.note = (reason or "unverified").strip()[:400]
        f.ts = time.time()
        if f.attempts >= self._ceiling(f) and not blocked:
            f.status, f.note = FAILED, f"retired after {f.attempts} attempts: {f.note}"
        self.save()
        return f

    def stats(self) -> dict[str, Any]:
        c = {s: 0 for s in ALL_STATUSES}
        for f in self.features:
            c[f.status] = c.get(f.status, 0) + 1
        return {"total": len(self.features), "open": sum(c[s] for s in OPEN_STATUSES),
                "retriable": sum(1 for f in self.features
                                 if f.open and f.attempts < self._ceiling(f)),
                "retired": len(self.exhausted()),
                **c}

    def done_titles(self, n: int = 12) -> list[str]:
        done = sorted([f for f in self.features if f.status == DONE],
                      key=lambda f: f.done_ts, reverse=True)
        return [f.title for f in done[:n]]

    # ------------------------------------------------------------- rendering
    def markdown(self) -> str:
        st = self.stats()
        head = [f"# Feature roadmap — {self.title or 'game'}",
                "",
                "<!-- Generated by the gamebuilder loop from .gamebuilder/roadmap.json. "
                "Edit the ledger, not this file. -->",
                f"> seed: `{self.seed[:200] or '(none)'}`",
                f"> {st['done']} done · {st['planned']} planned · {st['failed']} failed · "
                f"{st['blocked']} blocked", ""]
        marks = {DONE: "- [x]", PLANNED: "- [ ]", ACTIVE: "- [~]",
                 FAILED: "- [!]", BLOCKED: "- [=]", SKIPPED: "- [-]"}
        for f in sorted(self.features, key=lambda f: (f.priority, f.seq)):
            head.append(f"{marks.get(f.status, '- [ ]')} **{f.title}** `{f.id}` "
                        f"(p{f.priority}, {f.origin}, attempts {f.attempts}"
                        f"{', ' + f.sha if f.sha else ''})")
            if f.detail:
                head.append(f"  - {f.detail}")
            if f.acceptance:
                head.append(f"  - verify: `{f.verify or 'engine pass'}` — {f.acceptance}")
            if f.note:
                head.append(f"  - note: {f.note}")
        return "\n".join(head) + "\n"
