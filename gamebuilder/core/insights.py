"""What the loop learns in a phase, and what it does with that.

Every role session leaves machine facts behind — the tools it reached for, the calls that were refused,
the engine's own error lines, the evidence it captured. Before this file those facts were spent once:
they billed the ledger and evaporated. A factory that runs 24 hours should come out of a phase knowing
something it did not know when the phase started, and *act* on it:

* an **absence** the machine measured becomes a todo the backlog generator would not have found;
* an **unknown** — a call that failed because the loop does not know what this engine build actually
  does — becomes a knowledge session: a feature whose deliverable is a written-down answer, produced by
  an instrument that can answer it (`godot_cli_eval`, `godot_cli_inspect`), not by the model's memory.

The rule that keeps this honest is the one every other injected lane obeys: **work comes from
measurements, never from prose.** A role's own summary is data; it is not a source of new obligations,
because a model that can add "and multiplayer co-op" to the backlog by saying it has found the way to
make the run look busy — and the loop would pay five sessions and an engine pass for it.

Storage is `.gamebuilder/insights.jsonl`: bounded, repeats aggregated into a count rather than appended,
a torn file preserved as `.corrupt` and restarted. A memory that can wedge a run is not a memory
(`core/lessons.py` learned this first).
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
from typing import Any, Iterable

from .generate import signature

log = logging.getLogger("gamebuilder.insights")

#: how many probes in one session means "it was discovering the API, not using it"
PROBE_CALLS = ("godot_cli_eval", "godot_cli_inspect")
PROBE_THRESHOLD = 3
#: how many copies of one refusal in one session is a fact about the harness rather than a bad minute
REFUSAL_REPEATS = 3

KIND_TODO = "todo"
KIND_KNOWLEDGE = "knowledge"
KIND_NOTE = "note"                       # recorded, shown, never becomes work


@dataclass
class Insight:
    """One thing the phase established. `kind` decides what the loop is allowed to do with it."""

    kind: str = KIND_NOTE
    topic: str = ""
    text: str = ""
    #: the tool that must answer it, when kind == knowledge; the tool that will decide it, when todo
    verify: str = ""
    acceptance: str = ""
    #: artefact a knowledge session must write, so "we found out" is a file and not a feeling
    write_to: str = ""
    role: str = ""
    feature: str = ""
    source: str = ""                      # which measurement produced it
    at: float = field(default_factory=time.time)

    def fingerprint(self) -> str:
        return hashlib.sha256(f"{self.kind}|{self.topic}|{self.verify}".encode()).hexdigest()[:16]

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "topic": self.topic[:120], "text": self.text[:400],
                "verify": self.verify, "acceptance": self.acceptance[:300], "write_to": self.write_to,
                "role": self.role, "feature": self.feature, "source": self.source[:120],
                "fp": self.fingerprint(), "at": round(self.at, 1)}


def _symbol_from(text: str) -> str:
    """Pull the name the engine complained about out of its own diagnostic.

    Godot says `Invalid call. Nonexistent function 'add_segment' in base 'Node3D'` — that sentence is a
    precise question about this build, and the instrument that answers it is already in the engineer's
    scope. Quoted names first; a bare identifier otherwise.
    """
    m = re.search(r"'([A-Za-z_][A-Za-z0-9_]*)'", text or "")
    if m:
        return m.group(1)
    m = re.search(r"\b(Class|Function|Method|Identifier|Member) (\w+)", text or "")
    return m.group(2) if m else ""


def harvest(runs: Iterable[Any], *, feature: str = "") -> list[Insight]:
    """Read the machine facts a finished feature left behind. Never reads prose as a source of work."""
    out: list[Insight] = []
    seen: set[str] = set()

    def add(ins: Insight) -> None:
        if ins.fingerprint() in seen:
            return
        seen.add(ins.fingerprint())
        out.append(ins)

    for run in runs or []:
        role = str(getattr(run, "role", "") or "")
        calls = list(getattr(run, "calls", []) or [])
        probes = sum(1 for c in calls if str(c).split(".")[-1] in PROBE_CALLS)
        if probes >= PROBE_THRESHOLD:
            add(Insight(kind=KIND_KNOWLEDGE, topic=f"engine api used by {role}",
                        text=(f"the {role} session spent {probes} calls probing the engine for answers "
                              f"(godot_cli_eval/inspect) instead of using them — the answers were not "
                              f"written down anywhere"),
                        verify="godot_cli_eval",
                        acceptance=("the file names each probed symbol, the engine build it was asked "
                                    "of, and the instrument's own printed answer"),
                        write_to=f".gamebuilder/knowledge/{role}-api.json",
                        role=role, feature=feature, source="probes"))
        refused = [str(r) for r in (getattr(run, "refused", []) or [])]
        counted: dict[str, int] = {}
        for r in refused:
            key = re.sub(r"\d+", "N", r)[:160]
            counted[key] = counted.get(key, 0) + 1
        for key, n in counted.items():
            low = key.lower()
            if n < REFUSAL_REPEATS:
                continue
            sym = _symbol_from(key)
            if "role-scope" in low or "does not hold" in low or "not available to" in low:
                # A brief ordering a call the role cannot make is a harness defect, not game work: it is
                # recorded and printed so a maintainer sees it, and the loop may not answer it by
                # handing the tool to somebody (that decision belongs to a person).
                add(Insight(kind=KIND_NOTE, topic="role-scope refusal",
                            text=f"{role} was told to make a call its scope withholds, {n} times: {key}",
                            role=role, feature=feature, source="refusals"))
            elif sym and any(t in low for t in ("nonexistent", "not declared", "unknown identifier",
                                                "invalid call", "unrecognized identifier")):
                add(Insight(kind=KIND_KNOWLEDGE, topic=f"{sym} in this build",
                            text=(f"{role} was told by the engine that `{sym}` does not exist, {n} time(s)"
                                  f": {key}"),
                            verify="godot_cli_eval",
                            acceptance=(f"godot_cli_eval prints what this build really says about {sym} "
                                        f"and the answer is in the file"),
                            write_to=(f".gamebuilder/knowledge/"
                                    f"{re.sub(r'[^a-z0-9_]+', '-', sym.lower())[:40]}.json"),
                            role=role, feature=feature, source="refusals"))
        for rec in (getattr(run, "captures", []) or []):
            tally = getattr(rec, "tally", None) or (getattr(rec, "facts", {}) or {}).get("tally")
            exit_code = getattr(rec, "exit", None)
            if isinstance(tally, dict) and not tally.get("total", 1):
                add(Insight(kind=KIND_TODO, topic="test lane is empty",
                            text=("QA captured a test run with total=0: the green is a boot that "
                                  "exits 0 whether or not anything works"),
                            verify="godot_cli_test",
                            acceptance="godot_cli_test reports a non-zero test tally with zero failures",
                            role=role, feature=feature, source="capture"))
            elif exit_code not in (None, 0):
                add(Insight(kind=KIND_NOTE, topic="captured failure",
                            text=f"{role}'s captured pass exited {exit_code}", role=role,
                            feature=feature, source="capture"))
            # A test that is red in every capture is not a feature problem, it is an *unassigned* one.
            # On the live run one assertion stayed red for 26 hours and 26 features: every feature paid
            # for the same red suite and nobody was ever given it, because the ladder had a rung for
            # "no tests" and none for "this test". Harvest turns the capture into a work item naming
            # the test; the store aggregates the repeats, so it is staffed once rather than mourned
            # nightly. It is a claim about the instrument's output, never about what a model said.
            failed = int(getattr(rec, "tests_failed", 0)
                         or (tally or {}).get("failed", 0) or 0)
            if failed and int((tally or {}).get("total", 1) or 1):
                named = sorted(set(re.findall(r"\btest_[A-Za-z0-9_]+",
                                              str(getattr(rec, "verdict", "") or "")[:4000])))
                add(Insight(kind=KIND_TODO,
                            topic=f"{failed} failing test(s)",
                            text=(f"{role}'s captured {getattr(rec, 'tool', '') or 'verify pass'} reports "
                                  f"{failed} failing test(s)"
                                  + (f" — {', '.join(named[:3])}" if named else "")
                                  + "; it has been refusing every feature that ran it"),
                            verify="godot_cli_test",
                            acceptance=("godot_cli_test reports the failing count back to zero, with the "
                                        "named test passing"),
                            role=role, feature=feature, source="capture"))
    return out


class InsightStore:
    """`.gamebuilder/insights.jsonl` — bounded, aggregated, and survivable.

    One line per distinct insight with a repeat count, not one line per occurrence: a run that repeats
    the same discovery 40 times must not turn the memory into 40 lines of the same sentence, and a
    count is the number anyone actually reads.
    """

    MAX_LINES = 400

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._seen: dict[str, dict[str, Any]] = {}
        self.error = ""
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = self.path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            self.error = f"unreadable: {exc}"
            return
        dropped = 0
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                dropped += 1
                continue
            fp = str(rec.get("fp") or "")
            if not fp:
                dropped += 1
                continue
            prev = self._seen.get(fp)
            if prev:
                prev["count"] = int(prev.get("count", 1)) + int(rec.get("count", 1))
                prev["at"] = max(float(prev.get("at") or 0), float(rec.get("at") or 0))
            else:
                self._seen[fp] = rec
        if dropped and not self._seen:
            # Nothing survived: keep the bytes (an operator's only clue) and start clean rather than
            # let a torn file make the whole lane useless.
            self._quarantine()
            self.error = f"{dropped} torn line(s); file preserved as .corrupt"
        elif dropped:
            self.error = f"{dropped} torn line(s) dropped"

    def _quarantine(self) -> None:
        try:
            keep = Path(str(self.path) + ".corrupt")
            if keep.exists():
                keep.unlink()
            os.replace(self.path, keep)
        except OSError:
            self.error += "; could not preserve the corrupt file"

    def know(self, insight: Insight) -> bool:
        """Have we already learned this? True when this is a repeat rather than new knowledge.

        Asking is also recording: the first sighting inserts the row with count 1, every later one moves
        the count and the clock. A caller must not be trusted to remember to write it down — the lane
        that forgets is the lane whose memory silently stops growing.
        """
        fp = insight.fingerprint()
        rec = self._seen.get(fp)
        if rec is None:
            self._seen[fp] = {**insight.as_dict(), "count": 1}
            return False
        rec["count"] = int(rec.get("count", 1)) + 1
        rec["at"] = insight.at
        return True

    def count_of(self, insight: Insight) -> int:
        rec = self._seen.get(insight.fingerprint())
        return int(rec.get("count", 1)) if rec else 0

    def known_topics(self) -> set[str]:
        return {str(r.get("topic") or "") for r in self._seen.values()}

    def size(self) -> int:
        return len(self._seen)

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        return sorted(self._seen.values(), key=lambda r: -float(r.get("at") or 0))[:max(0, int(limit))]

    def _score(self, rec: dict[str, Any], now: float) -> float:
        """What an insight is worth keeping. Repeats dominate: one thing learned forty times is the
        project's actual problem, and a single note from six hours ago that nobody acted on is noise."""
        try:
            count = int(rec.get("count", 1))
        except (TypeError, ValueError):
            count = 1
        age_h = max(0.0, (now - float(rec.get("at") or 0)) / 3600.0)
        weight = {KIND_KNOWLEDGE: 3.0, KIND_TODO: 2.0, KIND_NOTE: 1.0}.get(str(rec.get("kind")), 1.0)
        return count * weight - min(12.0, age_h / 2.0)

    def compact(self, *, keep: int = 120, stale_s: float = 6 * 3600.0) -> dict[str, int]:
        """Fold, rank, and drop — with a receipt of what was dropped.

        A memory that only grows is a memory nobody reads, and a 24-hour factory produces thousands of
        observations. So: repeats are summed (that information is never lost), the top `keep` by score
        survive, and a single-occurrence item older than `stale_s` that nobody acted on is dropped. The
        drop is *stated* — a `compacted` line in the file naming how many went and on what grounds —
        because the loop may not quietly forget its own receipts (the same rule the evidence ledger and
        the run log follow).
        """
        now = time.time()
        rows = list(self._seen.values())
        if len(rows) <= keep:
            return {"kept": len(rows), "dropped": 0, "folded": 0}
        ranked = sorted(rows, key=lambda r: -self._score(r, now))
        survivors = ranked[:max(1, int(keep))]
        dropped = 0
        for rec in ranked[max(1, int(keep)):]:
            try:
                count = int(rec.get("count", 1))
            except (TypeError, ValueError):
                count = 1
            stale = (now - float(rec.get("at") or 0)) >= float(stale_s)
            if count <= 1 and stale:
                self._seen.pop(str(rec.get("fp") or ""), None)
                dropped += 1
            # else: it earns its place on repeats and stays in _seen even if it fell below `keep`
        self._seen["__compacted__"] = {"kind": "compacted", "fp": "__compacted__", "at": now,
                                       "count": int(self._seen.get("__compacted__", {}).get("count", 0)) + dropped,
                                       "text": f"{dropped} single-occurrence insight(s) older than "
                                               f"{float(stale_s) / 3600.0:.1f}h were dropped; repeats were "
                                               f"kept and counts summed"}
        return {"kept": len(survivors), "dropped": dropped, "folded": len(rows) - len(survivors)}

    def flush(self) -> int:
        """Rewrite the file atomically. Returns 0 on failure — an unwritable memory is a debug line."""
        if not self._seen:
            return 0
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            rows = sorted(self._seen.values(), key=lambda r: float(r.get("at") or 0))[-self.MAX_LINES:]
            tmp = Path(str(self.path) + ".tmp")
            tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                           encoding="utf-8")
            os.replace(tmp, self.path)
            return len(rows)
        except OSError as exc:
            self.error = f"could not write: {exc}"
            log.debug("insight store could not write %s: %s", self.path, exc)
            return 0


def work_items(insights: Iterable[Insight]) -> list[dict[str, str]]:
    """Turn insights into backlog entries. `note`-kind insights never become work, by construction.

    Every item carries its own verify command and acceptance line; an item without one is refused here
    rather than queued, so the enforceability rule lives in one place (`core/production.py`'s rule,
    applied to the backlog).
    """
    items: list[dict[str, str]] = []
    for i in insights or []:
        if i.kind not in (KIND_TODO, KIND_KNOWLEDGE):
            continue
        if not i.verify.strip() or not i.acceptance.strip():
            log.debug("insight %s has no instrument; refused", i.topic)
            continue
        if i.kind == KIND_KNOWLEDGE:
            title = f"Find out: {i.topic}"[:120]
            detail = (f"{i.text}\n\nAsk the engine, not the memory: run `{i.verify}` and write what it "
                      f"actually reports to `{i.write_to or '.gamebuilder/knowledge/'}`. The file must "
                      f"contain the instrument's own answer, dated, with the engine build it was asked "
                      f"of. Acceptance: {i.acceptance}")
        else:
            title = f"Close the measured gap: {i.topic}"[:120]
            detail = f"{i.text}\n\nAcceptance: {i.acceptance}\nDecided by: {i.verify}"
        items.append({"title": title, "detail": detail, "priority": 55 if i.kind == KIND_KNOWLEDGE else 65,
                      "origin": "insight", "verify": i.verify, "acceptance": i.acceptance})
    return items


__all__ = ["Insight", "InsightStore", "harvest", "work_items", "signature",
           "KIND_TODO", "KIND_KNOWLEDGE", "KIND_NOTE"]
