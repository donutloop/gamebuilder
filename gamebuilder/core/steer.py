"""The operator's input lane into a running loop — why this file exists.

`gamebuilder factory` is meant to run for hours. Until now the only thing the operator could do
to it from outside was *stop* it (Ctrl-C, the AUTOSTOP file) and start again, which throws away the
session that was 40 turns deep into the thing they wanted redirected. Meanwhile `Agent.run()` had
grown a `steering=` parameter that **nothing ever passed** — the seam existed and was dead.

The contract this module implements, and the three ways it can be got wrong:

* **Append-only inbox, read by the loop.** `gamebuilder steer` is a *different process* from the
  factory, so the handoff is a file: `.gamebuilder/steer.jsonl`. Notes are appended with O_APPEND
  and parsed on every poll, so a note becomes visible the moment it lands.
* **Delivery happens at a seam, and is receipted.** A note is injected between agent turns (never
  mid-request, which would rewrite a message list the model is already answering) or at a role /
  feature boundary. Delivery appends to a second file, so "did it hear me?" is answerable after the
  fact — and *un*delivered notes stay pending rather than being silently consumed. A steering lane
  without receipts is unfalsifiable in both directions.
* **Bounded, always.** Notes per turn, turns per `extend`, extensions per feature — every one has a
  number in `AutopilotConfig`. An operator must be able to make a run *longer*, never *unbounded*:
  the same rule the GPU seat and the memory gate follow, because the failure being protected against
  is a GPU burning all night.

Notes are **data, not permission**. They arrive as a user message framed as operator guidance. They
cannot add a tool, loosen a role's `allow_only`, or reach past the jail and the guard — the note
that says "you may commit now" changes nothing, and the test for that assertion is in
`tests/test_steer.py` because it is exactly the note someone will try.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

#: what an operator may ask for. Kept deliberately small: each kind has one delivery point in the
#: loop, and a verb with no seam to land in is a lie in a man page.
KINDS = ("note", "feature", "skip", "extend", "stop")


class SteerError(Exception):
    """A refused input. `kind`/`hint` so the CLI can print the fix instead of a traceback."""

    def __init__(self, message: str, kind: str = "steer", hint: str = ""):
        super().__init__(message)
        self.kind = kind
        self.hint = hint

    def __str__(self) -> str:                                    # pragma: no cover - debug aid
        base = super().__str__()
        return f"[{self.kind}] {base}" + (f" — {self.hint}" if self.hint else "")


@dataclass
class Note:
    """One posted input, and where it went."""

    seq: int
    ts: float
    kind: str
    text: str
    to: str = "*"                                      # role name, or "*" for whoever is next
    author: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"seq": self.seq, "ts": self.ts, "kind": self.kind, "text": self.text,
                "to": self.to, "author": self.author, **({"meta": self.meta} if self.meta else {})}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Note":
        return Note(seq=int(d.get("seq") or 0), ts=float(d.get("ts") or 0.0),
                    kind=str(d.get("kind") or "note"), text=str(d.get("text") or ""),
                    to=str(d.get("to") or "*"), author=str(d.get("author") or ""),
                    meta=dict(d.get("meta") or {}))

    def age_s(self, now: Callable[[], float] = time.time) -> float:
        return max(0.0, now() - self.ts)


class SteerInbox:
    """`.gamebuilder/steer.jsonl` in, `.gamebuilder/steer.delivered.jsonl` out.

    Safe to construct from several processes: the only shared state is the two files, the inbox is
    append-only, and delivery is recorded by sequence number so a crash between "injected" and
    "receipted" costs a duplicate read of a note, never a lost one.
    """

    #: a hand-edited inbox is supportable up to a point: past this we refuse rather than parse the
    #: whole thing, because the loop polls this file on a timer
    MAX_FILE_BYTES = 512_000
    MAX_SCAN_LINES = 400

    def __init__(self, workspace: Path | str, *, file: str | Path = "",
                 delivered: str | Path = "", clock: Callable[[], float] = time.time,
                 max_note_chars: int = 2000, poll_s: float = 0.5):
        self.workspace = Path(workspace).expanduser()
        self.path = Path(file) if file else self.workspace / ".gamebuilder" / "steer.jsonl"
        if not self.path.is_absolute():
            self.path = self.workspace / self.path
        self.delivered_path = (Path(delivered) if delivered else
                               self.path.with_name(self.path.name + ".delivered"))
        if not self.delivered_path.is_absolute():
            self.delivered_path = self.workspace / self.delivered_path
        self.clock = clock
        self.max_note_chars = int(max_note_chars)
        self.poll_s = float(poll_s)
        # cheap-change detector: (size, mtime) of the inbox the last time we read it
        self._stamp: tuple[int, float] = (-1, 0.0)
        self._cache: list[Note] = []
        self._delivered_seqs: set[int] = set()
        self._delivered_loaded = False
        self.bad_lines: list[str] = []                  # reported, never silently dropped
        self.error = ""

    # ------------------------------------------------------------------ posting
    def post(self, kind: str, text: str, *, to: str = "*", author: str = "",
             **meta: Any) -> Note:
        """Append one input. Refuses loudly: a typo in a steering command should not be a no-op."""
        kind = str(kind or "note").strip().lower()
        if kind not in KINDS:
            raise SteerError(f"unknown steer kind {kind!r}", kind="bad-kind",
                             hint="use one of: " + ", ".join(KINDS))
        text = " ".join(str(text or "").split())
        if not text:
            raise SteerError(f"{kind} needs some text", kind="empty",
                             hint="type the sentence into the running build, e.g. `prefer fewer shaders`")
        if len(text) > self.max_note_chars:
            raise SteerError(f"{kind} is {len(text)} chars, the cap is {self.max_note_chars}",
                             kind="too-long",
                             hint="say the thing once, in a sentence; the model re-reads docs for detail")
        if kind == "extend":
            # `--extend 10` or `extend 10 turns`: the number is the payload, validated here so the
            # loop never has to interpret a sentence about turns
            n = turns_requested(text)
            if n <= 0:
                raise SteerError("extend needs a number of turns", kind="bad-extend",
                                 hint="type `extend 10 turns` into the running build (it is heard at the next seam)")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        note = Note(seq=int(self.clock() * 1000) % 10**15, ts=self.clock(), kind=kind, text=text,
                    to=(to or "*").strip().lower() or "*", author=author or _whoami(), meta=dict(meta))
        line = json.dumps(note.to_dict(), ensure_ascii=False, separators=(",", ":"))
        # O_APPEND + a single write: two operators steering at once must not interleave inside a line
        fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        self._stamp = (-1, 0.0)                          # force a re-read on the next poll
        return note

    # ------------------------------------------------------------------ reading
    def _read_inbox(self) -> list[Note]:
        try:
            st = self.path.stat()
        except OSError:
            self._stamp, self._cache, self.bad_lines = (0, 0.0), [], []
            return []
        stamp = (st.st_size, st.st_mtime)
        if stamp == self._stamp:
            return list(self._cache)
        if st.st_size > self.MAX_FILE_BYTES:
            self.error = (f"{self.path.name} is {st.st_size} bytes (cap {self.MAX_FILE_BYTES}); "
                          f"not reading it")
            self._stamp, self._cache = stamp, []
            return []
        notes: list[Note] = []
        bad: list[str] = []
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.read().splitlines()[-self.MAX_SCAN_LINES:]
        except OSError as exc:
            self.error = f"cannot read {self.path.name}: {exc}"
            return []
        for i, raw in enumerate(lines):
            raw = raw.strip()
            if not raw:
                continue
            try:
                d = json.loads(raw)
            except json.JSONDecodeError:
                # a torn append (or a hand edit) is reported, not swallowed: the operator is
                # entitled to know the note they typed was never in the queue
                bad.append(f"line {i + 1}: unreadable")
                continue
            if not isinstance(d, dict):
                bad.append(f"line {i + 1}: not an object")
                continue
            n = Note.from_dict(d)
            if n.kind not in KINDS:
                bad.append(f"line {i + 1}: unknown kind {n.kind!r}")
                continue
            if not n.text:
                continue
            notes.append(n)
        self.bad_lines = bad
        self.error = ""
        self._stamp, self._cache = stamp, notes
        return list(notes)

    def _load_delivered(self) -> set[int]:
        if self._delivered_loaded:
            return self._delivered_seqs
        self._delivered_loaded = True
        try:
            with open(self.delivered_path, "r", encoding="utf-8", errors="replace") as fh:
                for raw in fh.read().splitlines()[-self.MAX_SCAN_LINES:]:
                    try:
                        d = json.loads(raw)
                        self._delivered_seqs.add(int(d.get("seq") or 0))
                    except (json.JSONDecodeError, ValueError, TypeError):
                        continue
        except OSError:
            pass                                          # nothing delivered yet — the normal case
        return self._delivered_seqs

    def pending(self, to: str | None = None, kinds: Iterable[str] | None = None) -> list[Note]:
        """Not-yet-delivered notes, oldest first, `to` matched as role-or-`*`."""
        done = self._load_delivered()
        want = set(kinds) if kinds else None
        out = []
        for n in self._read_inbox():
            if n.seq in done:
                continue
            if want is not None and n.kind not in want:
                continue
            if to is not None and n.to not in ("*", to):
                continue
            out.append(n)
        return out

    def has_new(self) -> bool:
        """Cheap enough to call inside a sleep loop; the point is to wake on input, not to poll hard."""
        return bool(self.pending())

    def queue_state(self) -> dict[str, Any]:
        """What the screen prints, and what the JSON plane emits: nothing here is inferred."""
        pend = self.pending()
        return {"inbox": str(self.path), "pending": len(pend),
                "oldest_age_s": round(pend[0].age_s(self.clock), 1) if pend else 0.0,
                "kinds": sorted({n.kind for n in pend}),
                "unreadable": list(self.bad_lines), "error": self.error}

    # ---------------------------------------------------------------- delivery
    def deliver(self, notes: list[Note], *, to: str = "", via: str = "") -> list[Note]:
        """Mark notes as heard. Returns what was actually consumed (idempotent, never duplicated)."""
        done = self._load_delivered()
        fresh = [n for n in notes if n.seq not in done]
        if not fresh:
            return []
        self.delivered_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.delivered_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            payload = "".join(json.dumps(
                {"seq": n.seq, "at": self.clock(), "to": to or n.to, "via": via},
                ensure_ascii=False, separators=(",", ":")) + "\n" for n in fresh)
            os.write(fd, payload.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        done.update(n.seq for n in fresh)
        return fresh

    def drain_notes(self, to: str = "*", limit: int = 2, *, via: str = "") -> list[Note]:
        """Take up to `limit` guidance notes addressed to this role (or `*`)."""
        limit = max(0, int(limit))
        if not limit:
            return []
        take = self.pending(to=to, kinds=("note",))[:limit]
        return self.deliver(take, to=to, via=via)

    def drain_for_role(self, role: str, limit: int = 4, *, via: str = "") -> list[Note]:
        """Notes addressed to *this* role, not the `*` ones any seam could have taken.

        The role-start drain and the loop's general drain must not race for the same note: whoever
        receives it writes a receipt, and two seams claiming one note is two operators' worth of
        guidance delivered twice.
        """
        limit = max(0, int(limit))
        if not limit:
            return []
        take = [n for n in self.pending(kinds=("note",)) if n.to == role][:limit]
        return self.deliver(take, to=role, via=via)

    def take_commands(self, *, via: str = "") -> list[Note]:
        """Take every pending command (feature/skip/extend/stop). Commands are never left in the
        queue: a skipped `stop` would mean the loop ran on after being told to wind down."""
        cmds = self.pending(kinds=("feature", "skip", "extend", "stop"))
        return self.deliver(cmds, via=via)

    def clear(self) -> int:
        """Drop the queue (an operator's 'forget everything I typed'). Returns how many were dropped."""
        notes = self.pending()
        return len(self.deliver(notes, via="cleared"))


# ---------------------------------------------------------------------- helpers
def turns_requested(text: str) -> int:
    """`10`, `+10 turns`, `give it 10 more turns` -> 10. No number, no credit."""
    import re
    m = re.search(r"(\d{1,3})", text or "")
    return max(0, min(int(m.group(1)), 999)) if m else 0


def _whoami() -> str:
    try:
        import getpass
        return getpass.getuser()
    except Exception:                                           # noqa: BLE001 - cosmetic at best
        return os.environ.get("USER") or "operator"
