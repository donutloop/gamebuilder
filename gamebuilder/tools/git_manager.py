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

import logging
import re
import time
from pathlib import Path
from typing import Any

from ..caps import Caps
from ..safety.guard import Guard, Tier
from ..safety.sandbox import SafetyViolation, WorkspaceJail
from ..util.procs import ExecSpec, execute, run_simple
from .base import ToolResult, ToolSpec

log = logging.getLogger("gamebuilder.git")

LFS_PATTERNS = ("*.fbx", "*.FBX", "*.glb", "*.gltf", "*.blend", "*.blend1", "*.unitypackage",
                "*.png", "*.jpg", "*.jpeg", "*.tga", "*.psd", "*.tif", "*.tiff", "*.exr",
                "*.hdr", "*.mp3", "*.ogg", "*.wav", "*.opus", "*.mp4", "*.mov", "*.webm",
                "*.ttf", "*.otf", "*.webp", "*.ktx", "*.ktx2", "*.dds", "*.3ds", "*.dae",
                "*.usd", "*.usda", "*.usdc", "*.usdz", "*.a", "*.lib", "*.dll", "*.so",
                "*.dylib", "*.zip", "*.tpz")

_UNITY_IGNORE = ["/Library/", "/Temp/", "/Obj/", "/Logs/", "/UserSettings/", "/MemoryCaptures/",
                 "/Builds/", "/.utmp/", "*.csproj", "*.sln", "*.user", "/Recordings/"]
_GODOT_IGNORE = ["/.godot/", "/.import/", "*.import", "/export/", "/build/", "/.cache/"]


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
    def _git(self, args: list[str], timeout: float = 120.0, check: bool = True) -> tuple[int, str, str]:
        argv = ["git", *args]
        d = self.guard.check_git(argv)
        if not d.allowed:
            self.blocked.append(" ".join(args))
            raise SafetyViolation(f"git blocked: {d.reason}")
        res = execute(ExecSpec(argv=argv, cwd=self.repo, timeout_s=timeout, nice=0,
                               idle_io=False, strip_display=False,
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
                              hint="gamebuilder init will `git init` it and write the "
                                   "engine-specific .gitignore")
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

    def diff(self, staged: bool = False, path: str = "", max_lines: int = 400) -> ToolResult:
        args = ["diff", "--no-color"]
        if staged:
            args.append("--cached")
        if path:
            args += ["--", path]
        rc, out, err = self._git(args, check=False)
        if rc not in (0, 1):
            return ToolResult(False, error=err.strip()[:400] or f"git diff exit {rc}",
                              kind="git-error")
        lines = out.splitlines()
        return ToolResult(True,
                          content="\n".join(lines[:max_lines]) +
                                  (f"\n… {len(lines) - max_lines} more lines"
                                   if len(lines) > max_lines else "") or "(no changes)")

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
            message = message[:597] + "..."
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
                     "unity_cli_compile) and pass its result as `evidence`. A milestone commit is "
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
                hint="the operator opts in with `gamebuilder autopilot --push` (or GB_ALLOW_PUSH=1); "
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
        if engine in ("auto", "unity"):
            lines += _UNITY_IGNORE if (self.jail.root / "Assets").is_dir() or engine == "unity" else []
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
                 "Write the engine-specific .gitignore (Unity Library/, Godot .godot/, build junk).",
                 {"type": "object", "properties": {
                     "engine": {"type": "string", "enum": ["auto", "unity", "godot"],
                                "default": "auto"}}, "additionalProperties": False},
                 cli.gitignore, tier=Tier.WRITE, category="git"),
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
