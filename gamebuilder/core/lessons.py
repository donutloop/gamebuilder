"""What the loop remembers after the session that learned it dies.

The expensive event in an unattended build is not a feature that takes long — it is a feature that
*fails*, because a failure costs four or five disposable sessions and then the transcript holding
the diagnosis is thrown away by design (see `core/autopilot.py`). The circuit breaker stops a
session repeating itself, but it is per-session: it dies with the transcript. `docs/ERRORS.md` is
written by the breaker and never read back into a brief. So across features the team re-runs into
the same wall — the same missing `class_name` before an import, the same `main_scene` that was never
set, the same criterion QA always fails — and each collision costs a full round of engine passes.

This store is the missing memory, kept as data on disk rather than in a context window:

* **Written from measurements, never from prose.** The factory records what an engine exit code,
  a quality breach, an acceptance defect or a scope refusal said — not what a model concluded.
  A lesson is an observation with a fingerprint, not a belief.
* **Retrieved by relevance, not dumped.** `relevant()` ranks by tool, role, kind, repeat count and
  recency, and the caller injects a handful of lines into one role's brief. An unbounded memory
  dump is just a smaller context window with extra steps.
* **Data, never permission.** A lesson's text is model-adjacent bytes: the brief fences it, and
  `core/blackboard.py` scrubs any tool name the reading role does not hold out of it. Reading a
  lesson must no more change what a role may call than a search result changes it (same rule the
  asset library's prose follows in `core/library.py`).
* **Cheap and recoverable.** One small JSON file, atomic writes, a torn file preserved rather than
  wiped, and a hard entry cap with oldest-singletons pruned first. A memory that can wedge a run is
  worse than no memory.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

log = logging.getLogger("gamebuilder.lessons")

LESSONS_FILE = "lessons.json"

#: Who wrote the lesson and what kind of fact it is. Open-ended on purpose — a new lane may name a
#: new kind — but these are the ones the factory itself produces, and `relevant()` weighs them.
KINDS = ("verify-fail", "quality-breach", "acceptance-defect", "scope-refusal", "precheck",
         "review-changes", "role-crash", "engine-refusal", "plan-rejected", "session-truncated")

_WS = re.compile(r"\s+")


def normalise(text: str, limit: int = 60) -> str:
    """Identity of a lesson: case, punctuation and run length do not make a new wall."""
    s = _WS.sub(" ", (text or "").strip()).lower().strip(" .:;,")
    return s[:limit]


@dataclass
class Lesson:
    kind: str = ""
    tool: str = ""
    role: str = ""
    summary: str = ""
    count: int = 1
    first_ts: float = 0.0
    ts: float = 0.0
    features: list[str] = field(default_factory=list)

    def key(self) -> str:
        return f"{self.kind}|{self.tool}|{normalise(self.summary)}"

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "tool": self.tool, "role": self.role,
                "summary": self.summary, "count": self.count, "first_ts": self.first_ts,
                "ts": self.ts, "features": self.features}

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> "Lesson":
        f = [str(x)[:120] for x in (raw.get("features") or []) if str(x).strip()][:5]
        # Read back what was written, whole. A lesson stored by an older build under the old
        # 240-character cap is already short; shortening it again on the way in would lose the second
        # half a second time, and this time silently.
        return Lesson(kind=str(raw.get("kind") or ""), tool=str(raw.get("tool") or ""),
                      role=str(raw.get("role") or ""),
                      summary=str(raw.get("summary") or ""),
                      count=max(1, int(raw.get("count") or 1)),
                      first_ts=float(raw.get("first_ts") or 0.0),
                      ts=float(raw.get("ts") or 0.0), features=f)


class LessonStore:
    """Append-by-aggregate store of the walls this project has already hit."""

    def __init__(self, path: Path | str, *, clock: Callable[[], float] = time.time,
                 max_entries: int = 60, max_summary: int = 400):
        self.path = Path(path)
        self.clock = clock
        self.max_entries = max(5, int(max_entries))
        #: A suggested **display** budget for one rendered lesson, in characters — 400 because the
        #: sentence this store exists to keep measured 270, and the 240 that used to serve as both the
        #: record's bound and the row's cut took out the middle of it, verdict included. The store never
        #: applies it: `test_nothing_that_decides_anything_reads_an_excerpt` walls this module against
        #: the sanctioned clipper, and rightly — `relevant()` scores on the summary's own words, and a
        #: gate that scores a shortened diagnostic is a gate the shortening can fool. So the record
        #: keeps what was said, whole, and whoever puts it in front of a model owns the shortening and
        #: says how much it dropped (see `core/factory.py::_lessons_block`). The 2026-12-05 run is why
        #: the two numbers are no longer allowed to be the same one: a single hard `[:240]` served both,
        #: and `lessons.json` — the only memory that outlives a role session — was left holding
        #: `… Write the files first with fs_write/fs_edit, then `, the rest of the instruction gone
        #: mid-word with nothing on the face of the record to say a piece was missing. A display may
        #: ellipsize; a record may not (AGENTS rule 20).
        self.max_summary = max(40, int(max_summary))
        self.lessons: list[Lesson] = []
        self.corrupt = False
        self.load()

    # ------------------------------------------------------------------ io
    def load(self) -> bool:
        if not self.path.is_file():
            return False
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8") or "{}")
        except (json.JSONDecodeError, OSError) as exc:
            # Same rule as the roadmap: keep the bad bytes, start clean, keep building. A memory
            # that can stop a healthy run is not a memory, it is a new way to fail.
            bad = self.path.with_suffix(".corrupt")
            try:
                self.path.replace(bad)
                log.error("lessons unreadable (%s); preserved at %s and starting clean", exc, bad)
            except OSError:
                log.error("lessons unreadable (%s); starting clean", exc)
            self.lessons, self.corrupt = [], True
            return False
        items = raw.get("lessons") if isinstance(raw, dict) else raw
        self.lessons = [Lesson.from_dict(d) for d in (items or []) if isinstance(d, dict)]
        return True

    def save(self) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"updated": self.clock(), "lessons": [l.to_dict() for l in self.lessons]}
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)
        return self.path

    # -------------------------------------------------------------- record
    def note(self, *, kind: str, tool: str = "", role: str = "", summary: str = "",
             feature: str = "", save: bool = True) -> Lesson | None:
        """Record one measured fact. Repeats of the same wall bump the counter, not the file.

        Returns None when the observation was too thin to be a lesson — an empty summary is not a
        memory, and storing "failed" would make retrieval useless.
        """
        text = _WS.sub(" ", (summary or "").strip())
        if len(text) < 4:
            return None
        now = self.clock()
        probe = Lesson(kind=(kind or "").strip()[:32], tool=(tool or "").strip()[:64],
                       role=(role or "").strip()[:24], summary=text, count=1,
                       first_ts=now, ts=now,
                       features=[(feature or "").strip()[:120]] if feature else [])
        for l in self.lessons:
            if l.key() == probe.key():
                l.count += 1
                l.ts = now
                if feature and feature not in l.features:
                    l.features = ([feature] + l.features)[:5]
                if not l.role and probe.role:
                    l.role = probe.role
                if not l.tool and probe.tool:
                    l.tool = probe.tool
                if save:
                    self.save()
                return l
        self.lessons.append(probe)
        self._prune()
        if save:
            self.save()
        return probe

    def _prune(self) -> None:
        """Bound the store. A wall hit once is the first to go; a repeat never is.

        Ranking is (fewest repeats, oldest first) and the bottom of that list is what gets dropped —
        the first version of this sorted the wrong way and pruned the newest evidence instead of the
        stalest, which is exactly how a memory ends up remembering nothing that matters.
        """
        if len(self.lessons) <= self.max_entries:
            return
        worst_first = sorted(self.lessons, key=lambda l: (min(l.count, 5), l.ts))
        keep = {id(l) for l in worst_first[len(self.lessons) - self.max_entries:]}
        dropped = [l for l in self.lessons if id(l) not in keep]
        self.lessons = [l for l in self.lessons if id(l) in keep]
        if dropped:
            log.info("lessons: pruned %d stale entries (cap %d)", len(dropped), self.max_entries)

    # ------------------------------------------------------------ retrieval
    def relevant(self, *, role: str = "", tools: Iterable[str] = (), text: str = "",
                 limit: int = 5, now: float | None = None) -> list[Lesson]:
        """The handful of past failures this role should be told about.

        Ranking, in the order that matters: did *this* tool fail, is it *this* role's tool, how many
        times has it happened, how recent, and does the wording touch this feature. A memory you
        cannot rank is a second context window, and just as full.
        """
        if not self.lessons:
            return []
        now = self.clock() if now is None else now
        have = {str(t) for t in (tools or ())}
        words = {w for w in re.findall(r"[a-z0-9]{4,}", (text or "").lower())}
        scored: list[tuple[float, float, str, Lesson]] = []
        for l in self.lessons:
            s = 0.0
            if l.tool and l.tool in have:
                s += 3.0
            if role and l.role and l.role == role:
                s += 1.5
            if l.kind in KINDS:
                s += 0.5
            s += min(3.0, 0.75 * (l.count ** 0.7))            # repeats matter, sub-linearly
            age = max(0.0, now - (l.ts or now))
            s += 1.0 if age < 86_400 else (0.4 if age < 604_800 else 0.0)
            if words:
                own = {w for w in re.findall(r"[a-z0-9]{4,}", l.summary.lower())}
                s += 0.6 * len(own & words)
            scored.append((s, l.ts or 0.0, l.key(), l))
        scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
        return [t[3] for t in scored[:max(0, int(limit))]]

    # ------------------------------------------------------------- reporting
    def stamp(self) -> str:
        """Fingerprint of what the store says *now* — a retrieval is only valid for these bytes."""
        blob = "\n".join(f"{l.key()}|{l.count}|{round(l.ts, 1)}" for l in self.lessons)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]

    def stats(self) -> dict[str, Any]:
        return {"lessons": len(self.lessons),
                "repeats": sum(1 for l in self.lessons if l.count > 1),
                "hits": sum(l.count for l in self.lessons),
                "corrupt": self.corrupt, "path": str(self.path)}

    def render(self, lessons: Iterable[Lesson] | None = None, *, limit: int = 5) -> list[str]:
        """The retrieval as brief lines. Tool names may survive here; `blackboard` scrubs them per
        role before a model ever reads them."""
        rows = list(lessons) if lessons is not None else self.relevant(limit=limit)
        out = []
        for l in rows[:limit]:
            who = f"[{l.role}] " if l.role else ""
            tool = f"{l.tool} " if l.tool else ""
            where = f" (last seen on: {l.features[0]})" if l.features else ""
            # Whole, and unmarked: this is the record speaking. The caller that puts it in front of a
            # model does the shortening, with the sanctioned clipper, and says how much it dropped.
            out.append(f"- {who}{tool}{l.kind} ×{l.count}: {l.summary}{where}")
        return out
