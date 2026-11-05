"""Workspace file tools (AGENTS.md §1).

Every path goes through the jail before it is touched, results are size-capped, and
reads return line numbers so the model can address `fs_edit` at an exact line instead
of regenerating a whole file from memory — which is how C# files get silently broken.
"""

from __future__ import annotations

import difflib
import fnmatch
import os
import re
from pathlib import Path

from .base import ToolError, ToolResult, ToolSpec
from ..safety.guard import Tier
from ..safety.sandbox import SafetyViolation, WorkspaceJail

_BIN_SNIFF = b"\x00\x01\x02\x03\x04\x05\x06\x0e\x0f"
_SKIP_DIRS = {".git", "Library", "Temp", "Obj", "obj", "bin", "Logs", "UserSettings",
              "node_modules", "__pycache__", ".gamebuilder", ".utmp", "MemoryCaptures",
              ".venv", "Build", "Builds", "Records", ".vs"}
_IGNORABLE = re.compile(r"^(Binary file .* matches)$")


def _is_probably_text(p: Path, n: int = 4096) -> bool:
    try:
        with p.open("rb") as fh:
            blob = fh.read(n)
    except OSError:
        return False
    if not blob:
        return True
    return not any(b in blob for b in _BIN_SNIFF)


class FileTools:
    def __init__(self, jail: WorkspaceJail, cfg, docs=None):
        self.jail = jail
        self.cfg = cfg
        self.docs = docs
        self.max_read = cfg.ctx.max_file_read_chars

    # ------------------------------------------------------------------ ls
    def ls(self, path: str = ".", recursive: bool = False,
           include_hidden: bool = False, limit: int = 400) -> ToolResult:
        try:
            root = self.jail.check_read(path)
        except SafetyViolation as e:
            return ToolResult(False, error=str(e), kind="sandbox")
        if not root.exists():
            return ToolResult(False, error=f"no such path: {self.jail.rel(root)}",
                              kind="not-found", hint="Check the path, or fs_mkdir it first.")
        if root.is_file():
            st = root.stat()
            return ToolResult(True, content=f"{self.jail.rel(root)}  {st.st_size} bytes  "
                                            f"mtime={int(st.st_mtime)}")
        entries: list[str] = []
        if recursive:
            for dirp, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames
                               if (include_hidden or not d.startswith(".")) and d not in _SKIP_DIRS]
                rel = self.jail.rel(Path(dirp))
                for f in sorted(filenames):
                    if not include_hidden and f.startswith("."):
                        continue
                    entries.append(f"{rel}/{f}" if rel != "." else f)
                if len(entries) > limit:
                    break
        else:
            for child in sorted(root.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
                if not include_hidden and child.name.startswith("."):
                    continue
                if child.name in _SKIP_DIRS:
                    continue
                entries.append((self.jail.rel(child) + "/") if child.is_dir()
                               else self.jail.rel(child))
                if len(entries) > limit:
                    break
        if not entries:
            return ToolResult(True, content=f"{self.jail.rel(root)}: (empty)")
        truncated = len(entries) > limit
        body = "\n".join(entries[:limit])
        return ToolResult(True, content=body + (f"\n… truncated at {limit} entries" if truncated else ""),
                          data={"count": len(entries)})

    def mkdir(self, path: str) -> ToolResult:
        try:
            target = self.jail.guard_mkdir(path)
        except SafetyViolation as e:
            return ToolResult(False, error=str(e), kind="sandbox")
        return ToolResult(True, content=f"created {self.jail.rel(target)}")

    # ---------------------------------------------------------------- read
    def read(self, path: str, offset: int = 1, limit: int = 800,
             tail: bool = False) -> ToolResult:
        try:
            p = self.jail.check_read(path)
        except SafetyViolation as e:
            return ToolResult(False, error=str(e), kind="sandbox")
        if not p.is_file():
            return ToolResult(False, error=f"not a file: {self.jail.rel(p)}", kind="not-found")
        if not _is_probably_text(p):
            return ToolResult(False, error=f"{self.jail.rel(p)} looks binary; "
                                            f"inspect it with a purpose-built tool",
                              kind="binary",
                              hint="For .fbx/.glb/.asset use blender_cli; for .unity/.prefab "
                                   "read the YAML but keep edits structural.")
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
        total = len(lines)
        if tail:
            start = max(1, total - int(limit) + 1)
        else:
            start = max(1, int(offset))
        chunk = lines[start - 1: start - 1 + int(limit)]
        text = "".join(f"{i:>5} | {ln.rstrip(chr(10))}\n" for i, ln in enumerate(chunk, start))
        body = text[: self.max_read]
        head = f"{self.jail.rel(p)}  lines {start}-{start + len(chunk) - 1} of {total}\n"
        return ToolResult(True, content=head + body,
                          data={"total_lines": total, "shown": len(chunk), "path": self.jail.rel(p)})

    # ---------------------------------------------------------------- write
    def write(self, path: str, content: str, overwrite: bool = False) -> ToolResult:
        try:
            p = self.jail.check_write(path)
        except SafetyViolation as e:
            return ToolResult(False, error=str(e), kind="sandbox")
        existed = p.is_file()
        if existed and not overwrite:
            return ToolResult(False, error=f"{self.jail.rel(p)} already exists; "
                                            f"pass overwrite=true or use fs_edit",
                              kind="exists",
                              hint="fs_edit is cheaper for the model and for review.")
        if len(content) > 400_000:
            return ToolResult(False, error="content too large for one write (400k chars)",
                              kind="too-large", hint="Split the file, or write a generator script.")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8", newline="\n")
        if self.docs:
            self.docs.note_file_op("write", self.jail.rel(p))
        delta = "created" if not existed else "overwrote"
        return ToolResult(True, content=f"{delta} {self.jail.rel(p)} "
                                        f"({content.count(chr(10)) + 1} lines, {len(content)} chars)",
                          data={"path": self.jail.rel(p), "lines": content.count("\n") + 1})

    def edit(self, path: str, old_text: str, new_text: str, replace_all: bool = False) -> ToolResult:
        try:
            p = self.jail.check_write(path)
        except SafetyViolation as e:
            return ToolResult(False, error=str(e), kind="sandbox")
        if not p.is_file():
            return ToolResult(False, error=f"{self.jail.rel(p)} does not exist; use fs_write",
                              kind="not-found")
        text = p.read_text(encoding="utf-8", errors="replace")
        hits = text.count(old_text)
        if hits == 0:
            probe = old_text.strip().splitlines()
            near = ""
            if probe:
                target = probe[0].strip()
                for i, line in enumerate(text.splitlines(), 1):
                    if target and target[:40] in line:
                        near = f" (similar text at line {i})"
                        break
            return ToolResult(False,
                              error=f"old_text not found in {self.jail.rel(p)}{near}",
                              kind="no-match",
                              hint="fs_read the file first and copy the exact region, "
                                   "whitespace included.")
        if hits > 1 and not replace_all:
            return ToolResult(False, error=f"old_text matches {hits} places; make it unique "
                                            f"or set replace_all=true", kind="ambiguous")
        updated = text.replace(old_text, new_text) if replace_all else \
            text.replace(old_text, new_text, 1)
        p.write_text(updated, encoding="utf-8", newline="\n")
        if self.docs:
            self.docs.note_file_op("edit", self.jail.rel(p))
        diff = "".join(difflib.unified_diff(text.splitlines(keepends=True),
                                            updated.splitlines(keepends=True),
                                            "a", "b", n=1))
        return ToolResult(True, content=f"edited {self.jail.rel(p)} ({hits if replace_all else 1} place(s))\n"
                                        f"{diff[:4000]}",
                          data={"path": self.jail.rel(p), "replacements": hits if replace_all else 1})

    # ---------------------------------------------------------------- grep
    def grep(self, pattern: str, path: str = ".", glob: str = "**/*",
             max_hits: int = 80, ignore_case: bool = False, show_lines: bool = True) -> ToolResult:
        try:
            root = self.jail.check_read(path)
        except SafetyViolation as e:
            return ToolResult(False, error=str(e), kind="sandbox")
        try:
            rx = re.compile(pattern, re.I if ignore_case else 0)
        except re.error as e:
            return ToolResult(False, error=f"bad regex: {e}", kind="bad-regex",
                              hint="Use a simple literal or valid Python regex syntax.")
        files: list[Path] = []
        if root.is_file():
            files = [root]
        else:
            for dirp, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".git")]
                for f in filenames:
                    fp = Path(dirp) / f
                    if fnmatch.fnmatch(self.jail.rel(fp), glob):
                        files.append(fp)
                    if len(files) > 6000:
                        break
        out: list[str] = []
        scanned = 0
        for fp in files:
            if not _is_probably_text(fp):
                continue
            scanned += 1
            try:
                with fp.open("r", encoding="utf-8", errors="replace") as fh:
                    for i, line in enumerate(fh, 1):
                        if rx.search(line):
                            rel = self.jail.rel(fp)
                            out.append(f"{rel}:{i}: {line.strip()[:220]}" if show_lines
                                       else rel)
                            if len(out) >= max_hits:
                                break
            except OSError:
                continue
            if len(out) >= max_hits:
                break
        if not out:
            return ToolResult(True, content=f"no matches for {pattern!r} in {self.jail.rel(root)} "
                                            f"({scanned} files scanned)")
        return ToolResult(True, content="\n".join(out),
                          data={"hits": len(out), "files_scanned": scanned})

    def find(self, pattern: str = "*", path: str = ".", limit: int = 300) -> ToolResult:
        try:
            root = self.jail.check_read(path)
        except SafetyViolation as e:
            return ToolResult(False, error=str(e), kind="sandbox")
        hits: list[str] = []
        for dirp, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            for f in filenames:
                if fnmatch.fnmatch(f, pattern):
                    hits.append(self.jail.rel(Path(dirp) / f))
                    if len(hits) >= limit:
                        break
            if len(hits) >= limit:
                break
        return ToolResult(True, content="\n".join(sorted(hits)) or f"nothing matching {pattern}")

    def delete(self, path: str) -> ToolResult:
        """Deliberately not registered as an agent tool; see ToolRegistry wiring."""
        try:
            p = self.jail.check_write(path)
        except SafetyViolation as e:
            return ToolResult(False, error=str(e), kind="sandbox")
        if not p.exists():
            return ToolResult(False, error=f"{self.jail.rel(p)} does not exist", kind="not-found")
        if p.is_dir():
            return ToolResult(False, error="refusing to delete a directory", kind="blocked",
                              hint="Delete files individually; never rm -rf from the agent.")
        p.unlink()
        return ToolResult(True, content=f"deleted {self.jail.rel(p)}")


def specs(inst: FileTools) -> list[ToolSpec]:
    R, W = Tier.READ, Tier.WRITE
    return [
        ToolSpec("fs_ls", "List the game project tree. Use before editing anything unfamiliar.",
                 {"type": "object", "properties": {
                     "path": {"type": "string", "default": "."},
                     "recursive": {"type": "boolean", "default": False},
                     "include_hidden": {"type": "boolean", "default": False},
                     "limit": {"type": "integer", "default": 400}}, "additionalProperties": False},
                 inst.ls, tier=R, category="fs",
                 when_to_use="Observe phase: understand the project before planning."),
        ToolSpec("fs_read", "Read a file with line numbers (addressable in fs_edit).",
                 {"type": "object", "properties": {
                     "path": {"type": "string"}, "offset": {"type": "integer", "default": 1},
                     "limit": {"type": "integer", "default": 800},
                     "tail": {"type": "boolean", "default": False}},
                  "required": ["path"], "additionalProperties": False},
                 inst.read, tier=R, category="fs",
                 when_to_use="Read build logs, .cs files, GDD.md before changing them."),
        ToolSpec("fs_write", "Create or overwrite a file inside the project.",
                 {"type": "object", "properties": {
                     "path": {"type": "string"}, "content": {"type": "string"},
                     "overwrite": {"type": "boolean", "default": False}},
                  "required": ["path", "content"], "additionalProperties": False},
                 inst.write, tier=W, category="fs",
                 when_to_use="Author new C# scripts, editor helpers, blender generator scripts."),
        ToolSpec("fs_edit", "Exact-match string replacement. Returns a unified diff.",
                 {"type": "object", "properties": {
                     "path": {"type": "string"}, "old_text": {"type": "string"},
                     "new_text": {"type": "string"}, "replace_all": {"type": "boolean",
                                                                      "default": False}},
                  "required": ["path", "old_text", "new_text"], "additionalProperties": False},
                 inst.edit, tier=W, category="fs",
                 when_to_use="Fix compiler errors surgically; batch all edits before one compile."),
        ToolSpec("fs_grep", "Regex search across the project (skips Library/, Temp/, .git).",
                 {"type": "object", "properties": {
                     "pattern": {"type": "string"}, "path": {"type": "string", "default": "."},
                     "glob": {"type": "string", "default": "**/*"},
                     "max_hits": {"type": "integer", "default": 80},
                     "ignore_case": {"type": "boolean", "default": False}},
                  "required": ["pattern"], "additionalProperties": False},
                 inst.grep, tier=R, category="fs"),
        ToolSpec("fs_find", "Glob filenames, e.g. pattern='*.cs' or 'GameAssets.md'.",
                 {"type": "object", "properties": {
                     "pattern": {"type": "string", "default": "*"},
                     "path": {"type": "string", "default": "."},
                     "limit": {"type": "integer", "default": 300}}, "additionalProperties": False},
                 inst.find, tier=R, category="fs"),
        ToolSpec("fs_mkdir", "Create a directory inside the project.",
                 {"type": "object", "properties": {"path": {"type": "string"}},
                  "required": ["path"], "additionalProperties": False},
                 inst.mkdir, tier=W, category="fs"),
    ]
