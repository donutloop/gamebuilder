"""Session store — an append-only JSONL transcript the shell can resume and replay.

Entries form a tree (each carries `parent`), so a compaction or a branch does not erase
history; it just changes which path is active. That property matters for an autonomous
game loop: when the agent goes wrong at milestone 9 you want to be able to read what it
believed at milestone 3, and to resume from there rather than start over.

Kept deliberately small: ~1 file, one JSON object per line, no database.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..llm.models import Message, ToolCall


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


@dataclass
class Entry:
    id: str
    parent: str | None
    type: str                       # message | compaction | system | milestone | halt | note
    ts: float
    payload: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "parent": self.parent, "type": self.type,
                "ts": self.ts, **self.payload}

    @staticmethod
    def from_json(raw: dict[str, Any]) -> "Entry":
        return Entry(id=str(raw.get("id") or _new_id()), parent=raw.get("parent"),
                     type=str(raw.get("type") or "message"), ts=float(raw.get("ts") or 0.0),
                     payload={k: v for k, v in raw.items()
                              if k not in ("id", "parent", "type", "ts")})


class Session:
    def __init__(self, path: Path, session_id: str = "", *, create: bool = True):
        self.path = Path(path)
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.id = session_id or self.path.stem
        self.entries: list[Entry] = []
        self.current: str | None = None
        self.created = time.time()
        self.title: str = ""
        self.model: str = ""
        self.brief: str = ""
        self.engine: str = ""
        if self.path.is_file():
            self._load()

    # ------------------------------------------------------------------ load
    def _load(self) -> None:
        by_id: dict[str, Entry] = {}
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = json.loads(line)
                except json.JSONDecodeError:
                    continue
                e = Entry.from_json(raw)
                self.entries.append(e)
                by_id[e.id] = e
        if self.entries:
            self.current = self.entries[-1].id
            head = self.entries[0]
            self.title = str(head.payload.get("title") or "")
            self.model = str(head.payload.get("model") or "")
            self.brief = str(head.payload.get("brief") or "")
            self.engine = str(head.payload.get("engine") or "")

    # ---------------------------------------------------------------- append
    def _append(self, e: Entry) -> Entry:
        self.entries.append(e)
        self.current = e.id
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(e.to_json(), ensure_ascii=False) + "\n")
        return e

    def header(self, title: str, model: str, brief: str = "", engine: str = "") -> Entry:
        self.title, self.model, self.brief, self.engine = title, model, brief, engine
        return self._append(Entry(_new_id(), None, "system", time.time(),
                                  {"title": title, "model": model, "brief": brief,
                                   "engine": engine}))

    def add_message(self, m: Message) -> Entry:
        payload: dict[str, Any] = {"role": m.role, "content": m.content,
                                   "preview": m.preview(120)}
        if m.tool_calls:
            payload["tool_calls"] = [{"id": t.id, "name": t.name, "arguments": t.arguments}
                                     for t in m.tool_calls]
        if m.tool_call_id:
            payload["tool_call_id"] = m.tool_call_id
        if m.name:
            payload["name"] = m.name
        if m.reasoning:
            payload["reasoning"] = m.reasoning[:4000]
        if m.usage:
            payload["usage"] = {"prompt_tokens": m.usage.prompt_tokens,
                                "completion_tokens": m.usage.completion_tokens,
                                "reasoning_tokens": m.usage.reasoning_tokens}
        if m.meta:
            payload["meta"] = m.meta
        return self._append(Entry(_new_id(), self.current, "message", m.ts or time.time(),
                                  payload))

    def add_note(self, text: str, **meta: Any) -> Entry:
        return self._append(Entry(_new_id(), self.current, "note", time.time(),
                                  {"content": text, **meta}))

    def add_milestone(self, title: str, sha: str, evidence: str) -> Entry:
        return self._append(Entry(_new_id(), self.current, "milestone", time.time(),
                                  {"content": title, "sha": sha, "evidence": evidence[:400]}))

    def add_halt(self, reason: str, fingerprint: str, tool: str, detail: str) -> Entry:
        return self._append(Entry(_new_id(), self.current, "halt", time.time(),
                                  {"content": reason, "fingerprint": fingerprint,
                                   "tool": tool, "detail": detail[:2000]}))

    def add_compaction(self, summary: str, first_kept_id: str, tokens_before: int,
                       meta: dict[str, Any] | None = None) -> Entry:
        return self._append(Entry(_new_id(), self.current, "compaction", time.time(),
                                  {"content": summary, "first_kept_id": first_kept_id,
                                   "tokens_before": tokens_before, "meta": meta or {}}))

    # --------------------------------------------------------------- reading
    def active_path(self) -> list[Entry]:
        """Walk parent links from `current` — the branch that becomes the next request."""
        by_id = {e.id: e for e in self.entries}
        out: list[Entry] = []
        cur = self.current
        guard = 0
        while cur and cur in by_id and guard < 100_000:
            out.append(by_id[cur])
            cur = by_id[cur].parent
            guard += 1
        out.reverse()
        return out

    def messages(self) -> list[Message]:
        """Context for the next model request, honouring the LATEST compaction marker."""
        path = self.active_path()
        idx = [i for i, e in enumerate(path) if e.type == "compaction"]
        if not idx:
            return [m for m in (self._to_message(e) for e in path) if m is not None]
        i = idx[-1]                                   # the newest compaction wins
        e = path[i]
        kept = str(e.payload.get("first_kept_id") or "")
        cut = next((j for j, e2 in enumerate(path) if e2.id == kept), i + 1)
        head = [Message.system(self._summary_as_context(e))]
        tail = [self._to_message(x) for x in path[max(cut, i + 1):] if x.type == "message"]
        return head + [m for m in tail if m is not None]

    def _summary_as_context(self, e: Entry) -> str:
        meta = e.payload.get("meta") or {}
        bits = [f"[Context compacted at {time.strftime('%Y-%m-%d %H:%M', time.localtime(e.ts))}. "
                f"Earlier turns were summarised; the full transcript remains in "
                f"{self.path.name}.]"]
        if meta.get("state_file"):
            bits.append(f"Authoritative project state: {meta['state_file']}")
        bits.append(str(e.payload.get("content") or ""))
        return "\n\n".join(bits)

    def _to_message(self, e: Entry) -> Message | None:
        if e.type != "message":
            return None
        role = str(e.payload.get("role") or "user")
        calls = []
        for raw in e.payload.get("tool_calls") or []:
            calls.append(ToolCall(id=str(raw.get("id") or _new_id()),
                                  name=str(raw.get("name") or ""),
                                  arguments=str(raw.get("arguments") or "{}")))
        usage = None
        if e.payload.get("usage"):
            from ..llm.models import Usage
            u = e.payload["usage"]
            usage = Usage(int(u.get("prompt_tokens", 0)), int(u.get("completion_tokens", 0)),
                          int(u.get("reasoning_tokens", 0)))
        return Message(role=role, content=str(e.payload.get("content") or ""),
                       tool_calls=calls, tool_call_id=str(e.payload.get("tool_call_id") or ""),
                       name=str(e.payload.get("name") or ""),
                       reasoning=str(e.payload.get("reasoning") or ""),
                       ts=e.ts, usage=usage, meta=dict(e.payload.get("meta") or {}))

    def milestones(self) -> list[Entry]:
        return [e for e in self.entries if e.type == "milestone"]

    def halts(self) -> list[Entry]:
        return [e for e in self.entries if e.type == "halt"]

    def compactions(self) -> list[Entry]:
        return [e for e in self.entries if e.type == "compaction"]

    def stats(self) -> dict[str, Any]:
        path = self.active_path()
        return {"session": self.id, "path": str(self.path), "entries": len(self.entries),
                "active": len(path), "messages": sum(1 for e in path if e.type == "message"),
                # what the session *cost*: an operator deciding whether to read a transcript wants
                # to know how much work is in it, and "42 messages" does not say that
                "tool_calls": sum(1 for e in path
                                  if e.type == "message" and e.payload.get("tool_calls")),
                "milestones": len(self.milestones()), "compactions": len(self.compactions()),
                "halts": len(self.halts()), "title": self.title, "engine": self.engine}

    # ------------------------------------------------------------- lifecycle
    def rewind_to(self, entry_id: str) -> bool:
        """Point the active branch at an earlier entry (pi-style session tree)."""
        if any(e.id == entry_id for e in self.entries):
            self.current = entry_id
            return True
        return False

    def fork(self, new_path: Path) -> "Session":
        """Copy the active branch into a new session file."""
        s = Session(Path(new_path))
        mapping: dict[str, str] = {}
        parent: str | None = None
        for e in self.active_path():
            nid = _new_id()
            mapping[e.id] = nid
            s._append(Entry(nid, parent, e.type, e.ts, dict(e.payload)))
            parent = nid
        s.title, s.model, s.brief, s.engine = self.title, self.model, self.brief, self.engine
        return s


def list_sessions(sessions_dir: Path, limit: int = 25) -> list[dict[str, Any]]:
    d = Path(sessions_dir)
    if not d.is_dir():
        return []
    rows = []
    for p in sorted(d.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]:
        try:
            s = Session(p)
            rows.append(s.stats())
        except Exception:
            continue
    return rows
