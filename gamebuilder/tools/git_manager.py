"""`git_manager` — milestone commits with a provenance trail (AGENTS.md §3/§4).

The interesting rule is not "block `reset --hard`" (that is a regex). It is the
**evidence gate**: a milestone commit requires the machine-captured verdict of the
verification pass that earned it. Otherwise a model that has never run the tests can
commit a message claiming they passed, and the repo becomes a fiction. The loop fills
`evidence` in from the last real pass; if the agent hand-writes a commit with no
verification behind it, this refuses and says why.

`git push` is not offered to the model by default: publishing is a human act. When an operator opts in
(`safety.allow_push`, i.e. `gamebuilder autopilot --push`) a single RISK-tier `git_push` tool appears —
never automatic, always journalled — and the autopilot harness itself does the pushing after a feature's
verified commit. Force/tag/mirror push stays refused either way, and the shell lane's `git push` deny
rule is unaffected, so there is no second way out.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from ..caps import Caps
from ..safety.guard import Guard, Tier
from ..safety.sandbox import SafetyViolation, WorkspaceJail
from ..util.procs import ExecSpec, execute, run_simple
from ..util import diag
from .base import ToolResult, ToolSpec

log = logging.getLogger("gamebuilder.git")

LFS_PATTERNS = ("*.fbx", "*.FBX", "*.glb", "*.gltf", "*.blend", "*.blend1",
                "*.png", "*.jpg", "*.jpeg", "*.tga", "*.psd", "*.tif", "*.tiff", "*.exr",
                "*.hdr", "*.mp3", "*.ogg", "*.wav", "*.opus", "*.mp4", "*.mov", "*.webm",
                "*.ttf", "*.otf", "*.webp", "*.ktx", "*.ktx2", "*.dds", "*.3ds", "*.dae",
                "*.usd", "*.usda", "*.usdc", "*.usdz", "*.a", "*.lib", "*.dll", "*.so",
                "*.dylib", "*.zip", "*.tpz")

_GODOT_IGNORE = ["/.godot/", "/.import/", "*.import", "/export/", "/build/", "/.cache/"]

#: The loop's own receipts and the engine's cache, matched as a path **component at any depth**.
#: The filter used to be anchored to the repo root (`ln.startswith(".gamebuilder/")`), so the 116
#: files under `GodotProject/.gamebuilder/` counted as the author's work — and, listed in git's own
#: alphabetical order and cut to the first 60, they *were* the entire diff the reviewer was shown.
#: Its verdict — "the diff contains only build artifacts and metadata files, I cannot verify the
#: implementation" — was a correct reading of the evidence it was handed. 26 features, ~40M tokens
#: and zero commits later, that tool was still the blocker; the game was fine.
BOOKKEEPING_DIRS = {".gamebuilder", ".qabuilder", ".godot", ".import", "__pycache__",
                    "node_modules", ".vscode", ".idea", ".cache"}

#: Ranking for what little evidence budget a diff has. The author's code must never be truncated by
#: a directory listing, so the order is decided by *what the file is*, never by its name.
SOURCE_EXTS = (".gd", ".gdshader", ".tscn", ".tres", ".cs", ".py", ".js", ".ts", ".tsx", ".mjs",
               ".cpp", ".cc", ".c", ".h", ".hpp", ".rs", ".glsl", ".shader", ".rb", ".go", ".java")
CONFIG_EXTS = (".godot", ".cfg", ".json", ".toml", ".yaml", ".yml", ".ini", ".xml")
DOC_EXTS = (".md", ".txt", ".rst", ".adoc")
BINARY_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tga", ".tif", ".tiff", ".exr",
               ".hdr", ".svg", ".glb", ".gltf", ".fbx", ".blend", ".ogg", ".wav", ".mp3", ".opus",
               ".mp4", ".mov", ".webm", ".ttf", ".otf", ".woff", ".woff2", ".ktx", ".ktx2", ".dds",
               ".zip", ".gz", ".dll", ".so", ".dylib", ".bin", ".dat")


def _porcelain_path(line: str) -> str:
    """The path out of one `git status --porcelain` line, quotes and all."""
    p = (line or "").strip()
    return p.strip('"').strip()


#: The engine-side instruments the harness installs and rewrites under its own name:
#: `godot_cli_eval` regenerates `tools/gb_eval_gen.gd` with the snippet it is about to run, the api
#: pass writes `tools/gb_api_out.json`, and every imported asset grows a `.import` sidecar. Those are
#: the box taking readings, not the author's work — the same parity rule rule 19 holds for
#: `SCRATCH_FILES` in the livelock digest and rule 27 for `keep_names` in the capture pruner, applied
#: here to the reviewer's evidence budget. In `Workspace/snake_03122026` the diff the reviewer was
#: handed listed the harness scratch among the `.gd` files, and a reviewer that spends its budget on
#: the instrument is a reviewer that refuses the feature for having changed nothing.
_INSTRUMENT_DIRS = {"tools", "addons"}


def _instrument_basenames() -> frozenset[str]:
    try:
        from .godot_cli import instrument_file_names
        return frozenset(instrument_file_names())
    except Exception:                                       # noqa: BLE001 - a filter, never a fault
        return frozenset()


def is_bookkeeping(path: str) -> bool:
    """Is this path the loop's own bookkeeping rather than anybody's feature work?"""
    norm = (path or "").replace("\\", "/")
    parts = norm.split("/")
    if set(parts) & BOOKKEEPING_DIRS:
        return True
    if norm.endswith(".import"):                            # the engine's own import sidecars
        return True
    leaf = parts[-1]
    if parts[-2:-1] == ["addons"] and leaf == "godot_unit_test.gd" or leaf == "godot_unit_test.gd":
        return True
    if parts[-2:-1] == ["tools"] and leaf in _instrument_basenames():
        return True
    return False


def evidence_rank(path: str) -> int:
    """0 = the code the reviewer must see, 4 = a blob that is only ever named. A diff that lists
    files in git's alphabetical order spends its whole budget on whatever sorts first."""
    p = path or ""
    ext = "." + p.rsplit(".", 1)[-1].lower() if "." in p.rsplit("/", 1)[-1] else ""
    if ext in SOURCE_EXTS:
        return 0
    if ext in CONFIG_EXTS:
        return 1
    if ext in DOC_EXTS:
        return 2
    if ext in BINARY_EXTS:
        return 4
    return 3


def checkpoint_rows(artifacts_dir: Path | str, last: int = 0) -> list[dict[str, Any]]:
    """Read the checkpoint registry. Module-level because two callers read it and only one of
    them owns the tool: `git_checkpoints` (through `GitManager`) and the operator's screens
    (`ui/viewmodel.py`), and a rollback list rendered by a second parser is a rollback list that
    can disagree with the one that writes it. A torn line is skipped, never rewritten."""
    p = Path(artifacts_dir) / "checkpoints.jsonl"
    if not p.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            log.info("checkpoint registry: skipping unreadable line")
            continue
        if isinstance(row, dict) and row.get("sha"):
            rows.append(row)
    return rows[-int(last):] if last else rows


class GitManager:
    def __init__(self, cfg, caps: Caps, jail: WorkspaceJail, guard: Guard, journal=None):
        self.cfg = cfg
        self.caps = caps
        self.jail = jail
        self.guard = guard
        self.journal = journal
        self.repo = self.jail.root
        self.last_commit: str = ""
        self.commits = 0
        self.pushes = 0
        self.last_push: str = ""
        self.blocked: list[str] = []
        self.last_verdict_text: str = ""         # injected by the agent loop

    # -------------------------------------------------------------- plumbing
    def _git(self, args: list[str], timeout: float = 120.0, check: bool = True,
             env: dict[str, str] | None = None) -> tuple[int, str, str]:
        argv = ["git", *args]
        d = self.guard.check_git(argv)
        if not d.allowed:
            self.blocked.append(" ".join(args))
            raise SafetyViolation(f"git blocked: {d.reason}")
        res = execute(ExecSpec(argv=argv, cwd=self.repo, timeout_s=timeout, nice=0,
                               idle_io=False, strip_display=False, env=env,
                               log_dir=self.cfg.paths.artifacts_dir / "git" / "logs",
                               log_stem="git-" + (args[0] if args else "op")))
        if res.exit_code != 0 and check:
            log.debug("git %s -> %s\n%s", " ".join(args), res.exit_code, res.tail(20))
        return res.exit_code, res.stdout or "", res.stderr or ""

    def is_repo(self) -> bool:
        rc, out, _ = self._git(["rev-parse", "--is-inside-work-tree"], check=False)
        return rc == 0 and out.strip() == "true"

    def ensure_repo(self, init: bool = True) -> tuple[bool, str]:
        if self.is_repo():
            return True, ""
        if not init:
            return False, "not a git repository"
        rc, out, err = self._git(["init"], check=False)
        if rc != 0:
            return False, err or out
        rc, out, _ = self._git(["config", "user.email"], check=False)
        if not out.strip():
            self._git(["config", "user.email", "gamebuilder@localhost"], check=False)
        rc, out, _ = self._git(["config", "user.name"], check=False)
        if not out.strip():
            self._git(["config", "user.name", "gamebuilder"], check=False)
        return True, "initialised"

    # ----------------------------------------------------------------- reads
    def status(self) -> ToolResult:
        ok, note = self.ensure_repo(init=False)
        if not ok:
            return ToolResult(False, error="this workspace is not a git repository",
                              kind="no-repo",
                              hint="`git init` this directory (shell_run), then `git_gitignore` "
                                   "for the engine ignores")
        _, branch, _ = self._git(["rev-parse", "--abbrev-ref", "HEAD"], check=False)
        rc, porcelain, _ = self._git(["status", "--porcelain=v2", "--branch"], check=False)
        lines = porcelain.splitlines()
        changed = [l for l in lines if not l.startswith(("#", "1 ", "2 ", "? "))]
        added = [l[2:] for l in lines if l.startswith("? ")]
        rc2, ahead_behind, _ = self._git(["rev-list", "--left-right", "--count",
                                          "HEAD...@{upstream}"], check=False)
        ab = ahead_behind.strip() if rc2 == 0 else ""
        _, sha, _ = self._git(["rev-parse", "--short", "HEAD"], check=False)
        staged = [l[3:].split(" ")[-1] for l in lines if l.startswith("1 ")]
        body = [f"branch: {branch.strip() or '(unborn)'}  HEAD: {sha.strip() or '-'}",
                f"tracked changes: {len(changed)}  untracked: {len(added)}"]
        if ab:
            a, _, b = ab.partition("\t")
            body.append(f"vs upstream: +{a.strip()} -{b.strip()}")
        if changed:
            body.append("changed:")
            body += [f"  {c}" for c in changed[:30]]
        if added:
            body.append("untracked:")
            body += [f"  {a}" for a in added[:30]]
        lfs = self.caps.get("git-lfs")
        lfs_txt = ("installed" if lfs.present else
                   "NOT INSTALLED — binary assets will bloat the repo forever")
        body.append(f"git-lfs: {lfs_txt}")
        return ToolResult(True, content="\n".join(body),
                          data={"branch": branch.strip(), "sha": sha.strip(),
                                "changed": len(changed), "untracked": len(added),
                                "staged": staged[:40]})

    def diff(self, staged: bool = False, path: str = "", max_lines: int = 400,
             max_bytes: int = 20000, max_file_lines: int = 160) -> ToolResult:
        if staged:
            args = ["diff", "--cached", "--no-color"]
            if path:
                args += ["--", path]
            rc, out, err = self._git(args, check=False)
            if rc not in (0, 1):
                return ToolResult(False, error=err.strip()[:400] or f"git diff exit {rc}",
                                  kind="git-error")
            lines = out.splitlines()
            content = "\n".join(lines[:max_lines]) + (
                f"\n… {len(lines) - max_lines} more lines" if len(lines) > max_lines else "")
            return ToolResult(True, content=content or "(no changes)")

        # The default view is **the whole change**, because that is the question the reviewer is
        # asking. Plain `git diff` compares the worktree with the *index*, so a file the engineer
        # has staged (`git_add` is in the toolkit) is invisible — it matches its own staged copy —
        # and on `snake_13122026_A` that single blind spot cost the whole run: 16 hours, 59 reviewer
        # sessions, every one answering "the diff contains only bookkeeping/log files, no actual
        # implementation files are staged", zero commits, 39 failed features. So the tracked side
        # diffs against **HEAD** (staged + unstaged together) when there is a HEAD, and every file
        # git has never committed — staged *or* untracked — gets a synthesised content section.
        rc_head, _, _ = self._git(["rev-parse", "--verify", "HEAD"], check=False)
        unborn = rc_head != 0
        if unborn:
            lines = []                       # `git diff HEAD` is impossible; the worktree is the change
        else:
            args = ["diff", "--no-color", "HEAD"]
            if path:
                args += ["--", path]
            rc, out, err = self._git(args, check=False)
            if rc not in (0, 1):
                return ToolResult(False, error=err.strip()[:400] or f"git diff exit {rc}",
                                  kind="git-error")
            lines = out.splitlines()
        hidden = 0
        if not path:
            # The harness's own bookkeeping and instruments are filtered out of the *tracked* diff
            # too, not just the untracked one below. Once the loop staged `tools/gb_eval_gen.gd`
            # (which every eval pass rewrites), the reviewer was handed the box's own scratch as the
            # author's change and blocked the feature on a file the author is not even allowed to
            # edit (rule 40's instrument gate) — on `snake_13122026` that single scratch file was the
            # whole of one reviewer's blocking defect. Same filter, both paths, one vocabulary.
            lines, hidden = self._filter_bookkeeping(lines)
        if not path:
            # A non-empty tracked diff is not the whole story either: new files git has never
            # committed carry their own content section (staged ones on an unborn HEAD, untracked
            # ones always), so the reviewer sees the implementation whether it is staged, unstaged,
            # untracked, or all three. An empty tracked diff never meant "nothing happened" — on the
            # first feature of a new project it is empty by construction, and the reviewer handed
            # "(no changes)" concluded "no code changes were made" about a game that had just been
            # written. The change *is* the files; say so, and say what the loop's own bookkeeping is
            # so it is not mistaken for the author's work.
            rc2, status, _ = self._git(["status", "--porcelain", "--untracked-files=all"],
                                       check=False)
            # `-uall`, not the default: porcelain collapses a new directory to `GodotProject/`, and the
            # reviewer's first reaction to that was "insufficient to verify the implementation — I need
            # to inspect the actual files", i.e. back to ls-ing the tree itself.
            new = self._new_file_paths(status, unborn=unborn)
            work = [p for p in new if p and not is_bookkeeping(p)]
            hidden += len([p for p in new if p and is_bookkeeping(p)])
            if work:
                body, data = self._untracked_body(work, hidden, max_bytes, max_file_lines,
                                                  unborn=unborn, with_tracked=bool(lines))
                if not lines:
                    return ToolResult(True, content="\n".join(body), data=data)
                tracked = "\n".join(lines[:max_lines]) + (
                    f"\n… {len(lines) - max_lines} more lines" if len(lines) > max_lines else "")
                return ToolResult(True, content=tracked + "\n\n" + "\n".join(body),
                                  data=dict(data, tracked_lines=len(lines)))
        content = "\n".join(lines[:max_lines]) + (
            f"\n… {len(lines) - max_lines} more lines" if len(lines) > max_lines else "")
        # The note only accompanies a diff that is actually shown. `diff()`'s own `_git` logging
        # leaves `.gamebuilder/git/logs/*` on disk, so the untracked fallback above always counts a
        # few bookkeeping files; announcing them under an empty tree would be noise (and the clean
        # tree must stay "(no changes)").
        if hidden and lines:
            content += (f"\n… {hidden} bookkeeping file(s) (this loop's own ledgers, the engine's "
                        f"instruments and cache) are excluded: they are the harness's receipts, "
                        f"never the author's change.")
        return ToolResult(True, content=content or "(no changes)")

    @staticmethod
    def _new_file_paths(status: str, unborn: bool) -> list[str]:
        """The paths of files git has never committed, out of `status --porcelain -uall`.

        Untracked (`??`) always. On an unborn HEAD, **staged** files too: they are `A ` in porcelain,
        never `??`, and plain `git diff` shows nothing for a file whose worktree matches its staged
        copy — which is exactly how a whole implementation became invisible to 59 reviewer sessions.
        A staged-then-deleted path (`AD`) is not part of the change and is skipped.
        """
        out: list[str] = []
        for ln in (status or "").splitlines():
            if ln.startswith("?? "):
                out.append(_porcelain_path(ln[3:]))
            elif unborn and len(ln) > 3 and ln[0] in "AMR" and ln[1] != "D":
                p = _porcelain_path(ln[3:])
                if " -> " in p:                 # a rename names its destination
                    p = p.split(" -> ")[-1]
                out.append(p)
        return out

    @staticmethod
    def _diff_block_path(block: list[str]) -> str:
        """The repo-relative path one `diff --git` block is about, or "" when it cannot be read.

        The `+++ b/<path>` line is the new path and the reliable one; a deletion has `+++ /dev/null`
        and falls back to the `b/` side of the header. A path with spaces survives because the whole
        remainder of the line is taken, never split on whitespace.
        """
        for ln in block:
            if ln.startswith("+++ b/"):
                return ln[6:].strip()
        head = block[0] if block else ""
        if head.startswith("diff --git "):
            idx = head.rfind(" b/")
            if idx != -1:
                return head[idx + 3:].strip()
        return ""

    @classmethod
    def _filter_bookkeeping(cls, lines: list[str]) -> tuple[list[str], int]:
        """Drop every `diff --git` block whose path is bookkeeping; return (kept, hidden_count).

        A block whose path cannot be read is **kept**: a filter that drops what it cannot identify is
        a filter that can hide the author's work, and the reviewer's evidence budget is the one place
        that must never lose a real file to a heuristic.
        """
        if not lines:
            return lines, 0
        blocks: list[list[str]] = []
        cur: list[str] = []
        for ln in lines:
            if ln.startswith("diff --git ") and cur:
                blocks.append(cur)
                cur = [ln]
            else:
                cur.append(ln)
        if cur:
            blocks.append(cur)
        kept: list[str] = []
        hidden = 0
        for blk in blocks:
            p = cls._diff_block_path(blk)
            if p and is_bookkeeping(p):
                hidden += 1
                continue
            kept.extend(blk)
        return kept, hidden

    #: The bytes a reviewer is handed for brand-new files. Every role session costs ~200k tokens, so
    #: 30 KB of the thing being reviewed is not the expensive part — a wrong verdict is.
    def _untracked_body(self, work: list[str], hidden: int,
                        max_bytes: int = 30000, max_file_lines: int = 140,
                        unborn: bool = False, with_tracked: bool = False) -> tuple[list[str], dict]:
        """Show the *content* of new files as a real diff, because a file list cannot be judged.

        Listing names was the first fix and it was not enough: on a project whose very first commit
        has not happened yet, `git diff` is empty by construction, so the reviewer was handed 60
        filenames and asked to certify an implementation. It can ask for source and it can ask again,
        but nothing in the loop's action space can put code into a filename list — the only thing that
        ever did was the commit the reviewer was withholding. A closed dependency, paid for nightly.

        So the diff is synthesised (`--- /dev/null`, `+++ b/<path>`, `+` lines): the same bytes
        `git diff --no-index` would print, without one process spawn per file, and shaped so the
        quality bar's `+++ b/` and `+`-line parsers finally see brand-new code. Ranked by what each
        file *is*, so the code is never the part that gets truncated.

        `with_tracked` marks the case where this section *joins* a non-empty tracked diff (the file
        was staged or is untracked beside real changes): the header then says so, instead of
        claiming there are no tracked changes.
        """
        order = sorted(work, key=lambda p: (evidence_rank(p), p.lower()))
        body: list[str] = []
        if unborn:
            body.append("no commits in this repository yet — `git diff` is empty by construction, so "
                        "this is the whole change: every file below is new (staged or not) and shown "
                        "with its content.")
        elif with_tracked:
            body.append(f"{len(work)} new file(s) git has never committed join the tracked diff "
                        "above — staged or untracked, shown with their content so nothing the "
                        "reviewer must judge is a filename.")
        else:
            body.append(f"no tracked changes — the change is {len(work)} untracked file(s), which is "
                        "what a new project looks like before its first commit.")
        if not with_tracked:
            body.append(f"(a new project, not an empty change: nothing has been committed yet on this "
                        f"branch — read the files themselves with fs_read / godot_cli_inspect to judge "
                        f"them, and never read an empty tracked diff as 'the author did nothing')")
        shown: list[str] = []
        omitted: dict[str, list[str]] = {"binary": [], "too big": [], "over budget": [],
                                          "unreadable": []}
        used = sum(len(b) for b in body)
        for rel in order:
            if evidence_rank(rel) == 4:
                omitted["binary"].append(rel)
                continue
            p = self._inside(rel)
            if p is None:
                omitted["unreadable"].append(rel)
                continue
            if p.stat().st_size > 512_000:
                omitted["too big"].append(rel)
                continue
            hunk = self._new_file_hunk(rel, p, max_file_lines)
            if hunk is None:
                omitted["binary"].append(rel)
                continue
            if used + len(hunk) > max_bytes:
                omitted["over budget"].append(rel)
                continue
            body.append(hunk)
            used += len(hunk)
            shown.append(rel)
        for reason, paths in omitted.items():
            if not paths:
                continue
            body.append(f"not shown — {reason} ({len(paths)} file(s), named rather than hidden):")
            body += [f"  o {r}" for r in paths[:12]]
            if len(paths) > 12:
                body.append(f"  … {len(paths) - 12} more")
            if reason == "over budget":
                body.append("    (fs_read \"<path>\" reads any of these in full — the budget is a "
                            "context limit, not a judgement about the file)")
        if hidden:
            body.append(f"{hidden} bookkeeping file(s) (this loop's own ledgers, verdicts, logs and "
                        "the engine cache) are excluded: they are the harness's receipts, never the "
                        "author's change.")
        n_code = sum(1 for r in shown if evidence_rank(r) == 0)
        n_named = sum(len(v) for v in omitted.values())
        body.insert(1, f"showing {len(shown)} of {len(work)} new file(s) with content "
                      f"({n_code} of them code/scene files); {n_named} named only.")
        return body, {"untracked_diff": len(work), "untracked_shown": len(shown),
                      "untracked_code_shown": n_code,
                      "untracked_bookkeeping_hidden": hidden,
                      "unborn_head": unborn,
                      "untracked_named_only": n_named}

    def _inside(self, rel: str) -> Path | None:
        """Resolve a repo-relative path, refusing anything that has escaped the worktree."""
        try:
            p = (self.repo / rel).resolve()
            return p if p.is_file() and (p == self.repo or self.repo in p.parents) else None
        except OSError:
            return None

    @staticmethod
    def _new_file_hunk(rel: str, path: Path, max_file_lines: int) -> str | None:
        """A `git diff` hunk for a file git has never seen, or None when it must not be shown."""
        try:
            if path.stat().st_size > 512_000:
                return None
            raw = path.read_bytes()
        except OSError:
            return None
        if b"\0" in raw[:8000]:                      # a blob pretending to be a path
            return None
        text = raw.decode("utf-8", errors="replace")
        src = text.splitlines()
        total = len(src)
        kept = src[:max_file_lines]
        out = ["--- /dev/null", f"+++ b/{rel}", f"@@ -0,0 +{total} @@"]
        out += ["+" + ln for ln in kept]
        if total > len(kept):
            out.append(f"+… {total - len(kept)} more line(s) — fs_read \"{rel}\" for the rest")
        return "\n".join(out)

    def log(self, n: int = 15, path: str = "") -> ToolResult:
        args = ["log", f"--max-count={int(n)}", "--date=short",
                "--pretty=format:%h %ad %s"]
        if path:
            args += ["--", path]
        rc, out, err = self._git(args, check=False)
        if rc != 0:
            if "does not have any commits" in (err + out):
                return ToolResult(True, content="(no commits yet)")
            return ToolResult(False, error=(err or out).strip()[:300], kind="git-error")
        return ToolResult(True, content=out)

    # ---------------------------------------------------------------- writes
    def add(self, paths: list[str] | None = None) -> ToolResult:
        ok, note = self.ensure_repo()
        targets = self._safe_paths(paths or ["-A"])
        if isinstance(targets, ToolResult):
            return targets
        args = ["add", "--"] if targets != ["-A"] else ["add", "-A"]
        if targets != ["-A"]:
            args += targets
        rc, out, err = self._git(args, check=False)
        if rc != 0:
            return ToolResult(False, error=(err or out).strip()[:600], kind="git-add-failed",
                              hint="A path may be ignored or inside a denied directory.")
        return ToolResult(True, content=f"staged {', '.join(targets) if targets != ['-A'] else 'all'}")

    def commit(self, message: str, paths: list[str] | None = None,
               evidence: str = "", allow_empty: bool = False) -> ToolResult:
        """Commit a milestone. `evidence` is the verification result that justifies it."""
        message = (message or "").strip()
        if not message:
            return ToolResult(False, error="empty commit message", kind="bad-arguments")
        if len(message) > 600:
            # what gets cut here is the reviewer's trail, and it sits at the *bottom* of the
            # body — a head slice would drop exactly the part that justifies the commit
            message = diag.clip(message, 597, note="the cut is the commit body, not the change")
        ok, note = self.ensure_repo()
        targets = self._safe_paths(paths or ["-A"])
        if isinstance(targets, ToolResult):
            return targets

        evidence = (evidence or self.last_verdict_text or "").strip()
        if not evidence:
            return ToolResult(
                False,
                error="refusing to commit without verification evidence",
                kind="no-evidence",
                hint="Run the engine's verify pass first (godot_cli_validate / godot_cli_test / "
                     "godot_cli_validate) and pass its result as `evidence`. A milestone commit is "
                     "a claim that something works; it has to carry the proof.")

        self.add(paths)
        args = ["commit", "-m", message, "-m", f"Verified-by: {evidence[:900]}"]
        if allow_empty:
            args.append("--allow-empty")
        rc, out, err = self._git(args, check=False)
        blob = (out + err).strip()
        if rc != 0:
            if "nothing to commit" in blob:
                return ToolResult(True, content="nothing to commit — tree already matches HEAD",
                                  data={"noop": True})
            return ToolResult(False, error=blob[:800], kind="git-commit-failed")
        sha = ""
        m = re.search(r"\[[\w/.-]+ ([0-9a-f]{6,})\]", blob)
        if m:
            sha = m.group(1)
        else:
            _, s, _ = self._git(["rev-parse", "--short", "HEAD"], check=False)
            sha = s.strip()
        self.commits += 1
        self.last_commit = sha
        if self.journal:
            self.journal.compile_finished()
        return ToolResult(True,
                          content=f"committed {sha}: {message.splitlines()[0]}\n"
                                  f"evidence: {evidence[:200]}",
                          data={"sha": sha, "evidence": evidence[:300]},
                          kind="ok")

    def milestone(self, title: str, notes: str = "", evidence: str = "",
                 paths: list[str] | None = None) -> ToolResult:
        """Conventional-commit a verified milestone and mirror it into GDD.md."""
        title = (title or "").strip()
        if not title:
            return ToolResult(False, error="milestone needs a title", kind="bad-arguments")
        msg = title if re.match(r"^\w+(\([^)]+\))?!?:", title) else f"feat: {title}"
        r = self.commit(msg, paths=paths, evidence=evidence)
        if r.ok and self.journal and notes:
            self.journal.append("gdd", f"\n- **{time.strftime('%Y-%m-%d %H:%M')}** "
                                       f"`{r.data.get('sha', '')}` {title} — {notes}\n")
        return r

    # ---------------------------------------------------------------- checkpoints
    #: append-only registry of whole-project checkpoints (M-SNAPSHOT). Same shape as the evidence
    #: ledger: a torn line is skipped, never rewritten, and history is never edited in place.
    CHECKPOINT_LOG = "checkpoints.jsonl"

    @property
    def _artifacts_rel(self) -> str:
        """The artefacts dir relative to the repo root, e.g. `.gamebuilder` — never an absolute path.

        One helper for two rules that must agree: a checkpoint must not freeze the audit trail, and a
        rollback must not delete it. If they ever disagree, the loop can eat its own receipts.
        """
        ad = str(self.cfg.paths.artifacts_dir)
        base = str(self.repo)
        return ad[len(base):].lstrip("/") if ad.startswith(base) else ".gamebuilder"

    def _checkpoint_log(self) -> Path:
        return self.cfg.paths.artifacts_dir / self.CHECKPOINT_LOG

    def _checkpoint_rows(self) -> list[dict[str, Any]]:
        return checkpoint_rows(self.cfg.paths.artifacts_dir)

    def checkpoint(self, label: str = "") -> ToolResult:
        """Freeze the *whole project* — tracked, staged, modified and untracked — as one commit.

        An agent that rewrites 200 files has to be able to go back, and `git stash` is not that:
        it ignores untracked files, which is exactly where the new scripts and assets live. So the
        snapshot is built in a scratch index (`GIT_INDEX_FILE`) — the operator's index and HEAD are
        never touched — and registered locally so a rollback can be offered without inventing a sha.
        """
        ok, note = self.ensure_repo()
        if not ok:
            return ToolResult(False, error="this workspace is not a git repository",
                              kind="no-repo",
                              hint="`git init` this directory (shell_run), then `git_gitignore`; "
                                   "a checkpoint needs an object store to live in")
        scratch = (self.cfg.paths.artifacts_dir / "git"
                   / f"ckpt-index-{os.getpid()}-{int(time.time() * 1000)}.idx")
        scratch.parent.mkdir(parents=True, exist_ok=True)
        env = {"GIT_INDEX_FILE": str(scratch)}
        try:
            rc, head, _ = self._git(["rev-parse", "--verify", "HEAD"], check=False)
            head = head.strip() if rc == 0 else ""
            if head:
                self._git(["read-tree", "-m", "HEAD"], env=env, check=False)
            else:
                self._git(["read-tree", "--empty"], env=env, check=False)
            rc, out, err = self._git(["add", "-A", "--", ".", f":!{self._artifacts_rel}"],
                                     env=env, check=False, timeout=300.0)
            if rc != 0:
                return ToolResult(False, error=(out + err)[:400] or "could not index the worktree",
                                  kind="checkpoint-failed",
                                  hint="the scratch index failed; nothing was staged and HEAD is "
                                       "untouched — retry, or check for a filesystem error")
            rc, out, err = self._git(["write-tree"], env=env, check=False)
            tree = (out or "").strip().splitlines()[0] if rc == 0 and out.strip() else ""
            if not tree:
                return ToolResult(False, error=(out + err)[:400] or "write-tree produced nothing",
                                  kind="checkpoint-failed")
            args = ["commit-tree", tree]
            if head:
                args += ["-p", head]
            args += ["-m", f"gamebuilder checkpoint: {' '.join((label or '').split())[:120] or 'snapshot'}"
                     f"\n\nTaken by gamebuilder {time.strftime('%Y-%m-%d %H:%M:%S')}. Not a milestone: "
                     "nothing was verified and HEAD did not move."]
            # identity supplied on the command line: an agent-run repo may have no user.email, and a
            # dangling `commit-tree` failure with no ident is a confusing way to lose a checkpoint.
            rc, out, err = self._git(["-c", "user.name=gamebuilder",
                                      "-c", "user.email=gamebuilder@localhost", *args], check=False)
            sha = (out or "").strip().splitlines()[0] if rc == 0 and out.strip() else ""
            if not sha:
                return ToolResult(False, error=(out + err)[:400] or "commit-tree failed",
                                  kind="checkpoint-failed")
            _, listed, _ = self._git(["ls-tree", "-r", "--name-only", sha], check=False)
            files = len([l for l in listed.splitlines() if l.strip()])
            dirty = True
            if head:
                rc2, _, _ = self._git(["diff", "--quiet", head, tree, "--"], check=False)
                dirty = rc2 != 0
            rows = self._checkpoint_rows()
            cid = f"cp-{len(rows) + 1:06d}"
            row = {"id": cid, "sha": sha, "label": " ".join((label or "").split())[:120],
                   "ts": time.time(), "head": head[:12], "files": files, "dirty": dirty}
            logp = self._checkpoint_log()
            logp.parent.mkdir(parents=True, exist_ok=True)
            new_file = not logp.is_file()
            with logp.open("a", encoding="utf-8") as fh:
                if not new_file and logp.stat().st_size and \
                        logp.read_bytes()[-1:] not in (b"\n", b""):
                    fh.write("\n")                       # a torn tail must not weld two records
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            return ToolResult(True,
                              content=f"checkpoint {cid} {sha[:9]} — {files} files "
                                      f"({'worktree differs from HEAD' if dirty else 'matches HEAD'})"
                                      + (f" · {row['label']}" if row["label"] else "")
                                      + f"\nroll back with: git_rollback(to=\"{cid}\") "
                                        "(a human approves that call)",
                              data={"sha": sha, "checkpoint": cid, "files": files,
                                    "path": str(logp), "dirty": dirty})
        finally:
            # The scratch index is a working file, not an artefact; leaving one behind in the
            # artifacts dir is how a debugging session becomes a disk leak.
            try:
                scratch.unlink(missing_ok=True)
            except OSError:
                pass

    def checkpoints(self, last: int = 10) -> ToolResult:
        """The registry, with each checkpoint's object verified — a sha whose blob is gone is not a way back."""
        rows = self._checkpoint_rows()[-max(1, int(last or 10)):]
        if not rows:
            return ToolResult(True, content="no checkpoints recorded for this project\n"
                                            "make one with the `git_checkpoint` tool before a "
                                            "risky change",
                              data={"count": 0})
        lines = [f"{len(rows)} checkpoint(s), newest last:"]
        alive = 0
        out_rows: list[dict[str, Any]] = []
        for r in rows:
            rc, _, _ = self._git(["cat-file", "-e", f"{r['sha']}^{{commit}}"], check=False)
            good = rc == 0
            alive += 1 if good else 0
            out_rows.append(dict(r, usable=good))
            lines.append(f"  {'✓' if good else '✗'} {r['id']} {str(r['sha'])[:9]} "
                         f"{r.get('files', '?')} files "
                         f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(r.get('ts') or 0))} "
                         f"{r.get('label') or ''}".rstrip()
                         + ("" if good else "  OBJECT GONE (gc'd) — this is no longer a way back"))
        return ToolResult(True, content="\n".join(lines),
                          data={"count": len(rows), "usable": alive, "rows": out_rows})

    def rollback(self, to: str = "", reason: str = "", remove_new: bool = False) -> ToolResult:
        """Put the project back the way a recorded checkpoint had it. Reversible, never merely destructive.

        Three rules, because this is the one tool that can unmake an afternoon:

        * the current state is checkpointed *first*, always — so a rollback that turned out to be the
          wrong call has its own undo, and nothing is ever the only copy;
        * only a recorded checkpoint can be restored. A sha the model invents is refused and pointed
          at `git_checkpoints`, because restoring an arbitrary object is how `HEAD` becomes a rumour;
        * `git reset --hard`/`git clean` stay blocked by the guard, so the restore is a
          `read-tree -u --reset` (index + worktree, HEAD unmoved) and files that appeared *after* the
          checkpoint are reported rather than deleted — deleting them needs `remove_new=True`, and
          each path goes through the jail.
        """
        ok, note = self.ensure_repo(init=False)
        if not ok:
            return ToolResult(False, error="this workspace is not a git repository",
                              kind="no-repo", hint="no git repository here — `git init` it (shell_run) first")
        rows = self._checkpoint_rows()
        if not rows:
            return ToolResult(False, error="no checkpoint to roll back to",
                              kind="no-checkpoint",
                              hint="make one before the risky change with the `git_checkpoint` tool — rollback "
                                   "never guesses a sha")
        want = (to or "").strip()
        target = rows[-1] if not want else next(
            (r for r in reversed(rows) if r["id"] == want or str(r["sha"]).startswith(want)), None)
        if target is None:
            return ToolResult(False, error=f"no recorded checkpoint {want!r}", kind="unknown-checkpoint",
                              hint="rollback only restores checkpoints this project recorded — the "
                                   "`git_checkpoints` tool shows the ids")
        rc, _, _ = self._git(["cat-file", "-e", f"{target['sha']}^{{commit}}"], check=False)
        if rc != 0:
            return ToolResult(False,
                              error=f"checkpoint {target['id']} ({target['sha'][:9]}) is gone from the "
                                    f"object store — nothing was restored",
                              kind="checkpoint-gone",
                              hint="gc collected it; `git_checkpoints` lists the rows that still exist — roll "
                                   "back to one of those instead")

        # Undo-the-undo first. If the current state cannot be saved, it is not safe to overwrite it.
        saved = self.checkpoint(label=f"pre-rollback to {target['id']}"
                                      + (f" ({' '.join(reason.split())[:60]})" if reason else ""))
        if not saved.ok:
            return ToolResult(False,
                              error=f"refusing to roll back: the current state could not be checkpointed "
                                    f"first ({saved.error})",
                              kind="rollback-blocked",
                              hint="nothing was changed; fix the checkpoint failure and try again — "
                                   "a rollback without a way back is just data loss")
        rc, out, err = self._git(["read-tree", "-u", "--reset", target["sha"]], check=False, timeout=300.0)
        if rc != 0:
            return ToolResult(False, error=(out + err)[:400] or "read-tree failed",
                              kind="rollback-failed",
                              hint=f"nothing more was changed; the state before the rollback is "
                                   f"{saved.data.get('checkpoint')} ({str(saved.data.get('sha'))[:9]})")
        # Files that exist now and did not then: left in place by default, named so nobody has to
        # wonder whether the rollback was complete. Deletion is opt-in and jailed, path by path.
        _, porcelain, _ = self._git(["status", "--porcelain"], check=False)
        extra = [l[3:].strip() for l in porcelain.splitlines() if l.startswith("?? ")]
        restored: list[str] = []
        kept: list[str] = []
        if remove_new and extra:
            rel_artifacts = self._artifacts_rel
            for rel in extra:
                if rel == rel_artifacts or rel.startswith(rel_artifacts.rstrip("/") + "/"):
                    # The loop's own audit trail — evidence.jsonl, checkpoints.jsonl, the engine logs
                    # the evidence ledger hashed — is never rollback material. Deleting a receipt after
                    # the claim was made is precisely the tamper case the ledger exists to catch.
                    kept.append(rel)
                    continue
                try:
                    target_path = self.jail.check_write(rel)
                except SafetyViolation:
                    continue                                  # never reach outside the jail
                if not target_path.is_file():
                    continue
                try:
                    target_path.unlink()
                    restored.append(rel)
                except OSError:
                    pass
        restored_n = len([l for l in porcelain.splitlines() if not l.startswith("?? ")])
        return ToolResult(True,
                          content=f"rolled back to {target['id']} {str(target['sha'])[:9]} — "
                                  f"{target.get('files', '?')} files restored"
                                  + (f" ({restored_n} entries differed)" if restored_n else "")
                                  + (f"; {len(extra)} newer untracked file(s) left in place"
                                     f"{'; removed ' + ', '.join(restored[:5]) if restored else ''}"
                                     f"{'; kept ' + str(len(kept)) + ' journal/evidence file(s)' if kept else ''}"
                                     if extra else "")
                                  + f"\nthe state before this rollback is "
                                    f"{saved.data.get('checkpoint')} ({str(saved.data.get('sha'))[:9]})"
                                  + (f" — reason: {' '.join(reason.split())[:120]}" if reason else "")
                                  + "\nHEAD did not move; re-run your verify pass before committing",
                          data={"sha": str(target["sha"]), "checkpoint": target["id"],
                                "restored": restored_n, "left": len(extra),
                                "removed": len(restored), "kept": len(kept),
                                "undo": str(saved.data.get("checkpoint") or "")})

    def push(self, remote: str = "origin", branch: str = "") -> ToolResult:
        """Publish the branch. Opt-in, audited, plain-push-only (M-GITPOLICY).

        The agent does not normally own this call: `git_push` is registered as a RISK-tier tool
        (never automatic) and the autopilot harness calls this directly after a feature's verified
        commit. Every push is appended to the journal's verification log, because "it is on the
        remote" is a claim about the outside world and needs a receipt.
        """
        if not self.cfg.safety.allow_push:
            return ToolResult(
                False,
                error="push is disabled: publishing is a human decision",
                kind="push-disabled",
                hint="the operator opts in when starting the run: `gamebuilder autodiscovery … --push` "
                     "(or GB_ALLOW_PUSH=1); "
                     "nothing the model says can turn this on mid-run")
        ok, note = self.ensure_repo(init=False)
        if not ok:
            return ToolResult(False, error="nothing to push: this workspace is not a git repository",
                              kind="no-repo")
        rc, url, _ = self._git(["remote", "get-url", remote], check=False)
        if rc != 0 or not url.strip():
            return ToolResult(
                False,
                error=f"remote '{remote}' is not configured",
                kind="no-remote",
                hint=f"choose the egress destination yourself, outside the agent: "
                     f"git -C {self.repo} remote add {remote} <url>. gamebuilder will not pick a "
                     f"server to publish somebody's game to")
        if not branch:
            _, branch_out, _ = self._git(["rev-parse", "--abbrev-ref", "HEAD"], check=False)
            branch = branch_out.strip()
        if branch in ("", "HEAD"):
            return ToolResult(False, error="detached/unborn HEAD: refusing to guess a branch to push",
                              kind="no-branch", hint="checkout a branch, then push")
        rc, out, err = self._git(["push", remote, branch], timeout=180.0, check=False)
        blob = (out + "\n" + err).strip()
        if rc != 0:
            # A rejected push is usually divergence or auth, and "run it again" is the wrong advice
            # for a diverged remote — say what to inspect instead.
            low = blob.lower()
            hint = ("inspect `git log @{upstream}` and rebase by hand; gamebuilder never force-pushes"
                    if "non-fast-forward" in low or "rejected" in low or "fetch first" in low else
                    "check credentials/network for the remote, then retry")
            return ToolResult(False, error=blob[:600] or f"git push exit {rc}",
                              kind="git-push-failed", hint=hint)
        self.pushes += 1
        self.last_push = f"{remote}/{branch}"
        if self.journal:
            self.journal.append("gdd", f"\n- `{time.strftime('%Y-%m-%d %H:%M')}` pushed "
                                       f"{self.last_commit or branch} → {self.last_push}")
        return ToolResult(True, content=f"pushed {self.last_commit or branch} → {self.last_push}",
                          data={"remote": remote, "branch": branch}, kind="ok")

    def lfs_enable(self, patterns: list[str] | None = None) -> ToolResult:
        if not self.caps.have("git-lfs"):
            return ToolResult(False,
                              error="git-lfs is not installed on this host",
                              kind="unavailable",
                              hint=self.caps.install_hint("git-lfs") +
                                   " — without it every .fbx/.glb/.png is committed as raw "
                                   "binary into history and the repo never shrinks again")
        self.ensure_repo()
        rc, out, err = self._git(["lfs", "install", "--local"], check=False)
        if rc != 0:
            return ToolResult(False, error=(err or out).strip()[:400], kind="git-lfs-failed")
        attrs = self.repo / ".gitattributes"
        existing = attrs.read_text(encoding="utf-8") if attrs.is_file() else ""
        want = patterns or [p for p in LFS_PATTERNS if p not in existing]
        added = [p for p in want if p not in existing]
        if added:
            with attrs.open("a", encoding="utf-8") as fh:
                if existing and not existing.endswith("\n"):
                    fh.write("\n")
                for p in added:
                    fh.write(f"{p} filter=lfs diff=lfs merge=lfs -text\n")
        return ToolResult(True, content=f"git-lfs installed locally; tracking {len(added)} new "
                                        f"pattern(s)\n{chr(10).join(added[:20])}")

    def gitignore(self, engine: str = "auto") -> ToolResult:
        """Write the engine-specific ignore file; a committed Library/ or .godot/ is a repo bug."""
        self.ensure_repo()
        gi = self.repo / ".gitignore"
        lines: list[str] = []
        if engine in ("auto", "godot"):
            lines += _GODOT_IGNORE if (self.jail.root / "project.godot").is_file() or engine == "godot" else []
        lines += ["/.gamebuilder/", "docs/ERRORS.md.bak", "__pycache__/", "*.pyc"]
        lines = [l for l in dict.fromkeys(lines) if l]
        existing = gi.read_text(encoding="utf-8") if gi.is_file() else ""
        missing = [l for l in lines if l.strip("/") not in existing]
        if missing:
            with gi.open("a", encoding="utf-8") as fh:
                fh.write(("" if not existing or existing.endswith("\n") else "\n")
                         + "\n".join(missing) + "\n")
        return ToolResult(True, content=f".gitignore: {len(missing)} rules added"
                                        if missing else ".gitignore already covers the engine")

    # --------------------------------------------------------------- helpers
    def _safe_paths(self, paths: list[str]) -> list[str] | ToolResult:
        if paths == ["-A"]:
            return ["-A"]
        out: list[str] = []
        for p in paths:
            if not self.jail.contains(p):
                return ToolResult(False, error=f"refusing to stage a path outside the workspace: {p}",
                                  kind="sandbox")
            out.append(p)
        return out


def specs(cli: GitManager) -> list[ToolSpec]:
    out = [
        ToolSpec("git_status", "Working-tree status: branch, HEAD, changed/untracked counts, "
                               "ahead/behind, git-lfs state.",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 cli.status, tier=Tier.READ, category="git"),
        ToolSpec("git_diff", "Unified diff of the working tree (or the staged index).",
                 {"type": "object", "properties": {
                     "staged": {"type": "boolean", "default": False},
                     "path": {"type": "string", "default": ""},
                     "max_lines": {"type": "integer", "default": 400}},
                  "additionalProperties": False},
                 cli.diff, tier=Tier.READ, category="git"),
        ToolSpec("git_log", "Recent commit history.",
                 {"type": "object", "properties": {
                     "n": {"type": "integer", "default": 15},
                     "path": {"type": "string", "default": ""}}, "additionalProperties": False},
                 cli.log, tier=Tier.READ, category="git"),
        ToolSpec("git_add", "Stage workspace paths (paths must be inside the project).",
                 {"type": "object", "properties": {
                     "paths": {"type": "array", "items": {"type": "string"}}},
                  "additionalProperties": False},
                 cli.add, tier=Tier.WRITE, category="git"),
        ToolSpec("git_commit",
                 "Commit work. REQUIRES `evidence`: the result of the verification pass that "
                 "justifies the claim. Destructive git (reset --hard, clean, push) is unavailable.",
                 {"type": "object", "properties": {
                     "message": {"type": "string"},
                     "paths": {"type": "array", "items": {"type": "string"}},
                     "evidence": {"type": "string",
                                  "description": "verbatim verdict from the last verify pass"},
                     "allow_empty": {"type": "boolean", "default": False}},
                  "required": ["message"], "additionalProperties": False},
                 cli.commit, tier=Tier.WRITE, category="git",
                 when_to_use="Only after a green verify pass; pass the verdict text as evidence."),
        ToolSpec("git_milestone",
                 "Commit a verified milestone (conventional-commit prefix applied) and mirror it "
                 "into docs/GDD.md.",
                 {"type": "object", "properties": {
                     "title": {"type": "string"}, "notes": {"type": "string", "default": ""},
                     "evidence": {"type": "string", "default": ""},
                     "paths": {"type": "array", "items": {"type": "string"}}},
                  "required": ["title"], "additionalProperties": False},
                 cli.milestone, tier=Tier.WRITE, category="git",
                 when_to_use="The end of every milestone: green verify -> git_milestone."),
        ToolSpec("git_lfs_enable", "Install git-lfs filters and write binary-asset tracking rules.",
                 {"type": "object", "properties": {
                     "patterns": {"type": "array", "items": {"type": "string"}}},
                  "additionalProperties": False},
                 cli.lfs_enable, tier=Tier.WRITE, category="git"),
        ToolSpec("git_gitignore",
                 "Write the engine-specific .gitignore (.godot/ cache, build junk, exports).",
                 {"type": "object", "properties": {
                     "engine": {"type": "string", "enum": ["auto", "godot"],
                                "default": "auto"}}, "additionalProperties": False},
                 cli.gitignore, tier=Tier.WRITE, category="git"),
        ToolSpec("git_checkpoint",
                 "Freeze the whole project (tracked, staged and untracked files) as a local "
                 "checkpoint commit. HEAD and the index do not move, nothing is verified, and no "
                 "milestone is claimed.",
                 {"type": "object", "properties": {
                     "label": {"type": "string", "default": ""}}, "additionalProperties": False},
                 cli.checkpoint, tier=Tier.WRITE, category="git",
                 when_to_use="Before any change that touches many files (a refactor, a shader "
                             "rewrite, an asset reimport) so `git_rollback` has somewhere to go."),
        ToolSpec("git_checkpoints",
                 "List the recorded checkpoints and whether each object still exists.",
                 {"type": "object", "properties": {
                     "last": {"type": "integer", "default": 10}}, "additionalProperties": False},
                 cli.checkpoints, tier=Tier.READ, category="git"),
        ToolSpec("git_rollback",
                 "Restore the project to a recorded checkpoint. It checkpoints the current state "
                 "first (so the rollback itself can be undone) and refuses any target that is not "
                 "in the registry.",
                 {"type": "object", "properties": {
                     "to": {"type": "string", "default": "",
                            "description": "checkpoint id or sha prefix; empty = the newest one"},
                     "reason": {"type": "string", "default": ""},
                     "remove_new": {"type": "boolean", "default": False,
                                    "description": "also delete files created after the checkpoint"}},
                  "additionalProperties": False},
                 cli.rollback, tier=Tier.RISK, category="git",
                 when_to_use="Only when the tree is demonstrably worse than the checkpoint — it "
                             "overwrites the working tree. Re-run your verify pass afterwards."),
    ]
    if cli.cfg.safety.allow_push:
        # Only visible when the operator opened the door. RISK tier means it is never automatic:
        # an unattended run gets a refusal, and the autopilot harness is the thing that pushes.
        out.append(ToolSpec(
            "git_push", "Publish the current branch to the configured remote. Plain push only — "
                        "force, tag, mirror and bulk pushes are refused outright.",
            {"type": "object", "properties": {
                "remote": {"type": "string", "default": "origin"},
                "branch": {"type": "string", "default": ""}}, "additionalProperties": False},
            cli.push, tier=Tier.RISK, category="git",
            when_to_use="After a milestone commit that the operator opted in to publish."))
    return out
