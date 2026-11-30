"""Workspace isolation (AGENTS.md §1: "Restrict file I/O strictly to the project dir").

Everything the model touches goes through this jail. The threat is not a malicious
user — it is a language model confidently emitting `../../..` while "fixing" a build,
or symlinking `Assets` onto `$HOME`. Checks are therefore done on the *resolved*
path, not the string.
"""

from __future__ import annotations

import fnmatch
import os
import posixpath
import re
from pathlib import Path


class SafetyViolation(Exception):
    """Raised when an operation would leave the jail or cross a hard deny rule."""


_DEFAULT_DENY = (
    ".git/**", ".hg/**", ".svn/**",
    "**/.env", "**/.env.*", "**/.netrc", "**/.npmrc", "**/.ssh/**",
    "**/id_rsa", "**/id_dsa", "**/*.pem", "**/*.key",
    "**/*.dll", "**/*.so", "**/*.dylib", "**/*.exe", "**/*.elf",
)

# Names that must never be created inside the tree by the agent.
_SENSITIVE = re.compile(r"(^|/)(\.ssh|\.aws|\.config/gcloud|\.gnupg|\.azure|"
                        r"\.config/gh|\.docker|\.nv|\.colab|\.mozilla)(/|$)")
# Files whose loss or tampering is either unrecoverable or a security incident. A game agent
# has no legitimate reason to overwrite a keystore or a private key, and a signing keystore is
# the one file that makes an Android release permanently un-updatable if it goes.
_SENSITIVE_FILES = re.compile(
    r"(^|/)(\.env(\..*)?|\.netrc|\.npmrc|\.pypirc|\.git-credentials|credentials\.json"
    r"|service-account.*\.json|id_rsa|id_ed25519|.*\.keystore|.*\.jks|.*\.pem|.*\.key"
    r"|google-services\.json|GoogleService-Info\.plist)$", re.I)


def _norm_glob(p: str) -> str:
    """Normalise for fnmatch. NOTE: `lstrip("./")` would be wrong — it takes a character
    *set*, which turns `.git/config` into `git/config` and silently unmoors every
    `.git/**` deny rule (and blocks unrelated paths that start with a dot)."""
    s = p.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s[1:] if s.startswith("/") else s


def _pattern_matches(norm: str, pattern: str) -> bool:
    """fnmatch against the normalised path.

    The `**/x` form must also match a bare basename, but only when the tail has no '/'.
    (A naive `fnmatch(basename, pattern)` fallback makes `**` match *any* filename, which
    was blocking `.gamebuilder/frames/x.png` under the `.git/**` rule.)
    """
    if fnmatch.fnmatch(norm, pattern):
        return True
    if pattern.startswith("**/"):
        tail = pattern[3:]
        if "/" not in tail and fnmatch.fnmatch(posixpath.basename(norm), tail):
            return True
    return False


class WorkspaceJail:
    """Confines reads/writes to `root`, resolving symlinks before deciding."""

    def __init__(self, root: Path, deny_write_globs: list[str] | tuple[str, ...] = (),
                 allow_outside_read: tuple[Path, ...] = ()):
        self.root = Path(root).expanduser().resolve(strict=False)
        self.deny_write = tuple(_norm_glob(g) for g in (*_DEFAULT_DENY, *deny_write_globs))
        self.allow_outside_read = tuple(p.expanduser().resolve(strict=False)
                                        for p in allow_outside_read)

    # -------------------------------------------------------------- internals
    def _abs(self, path: str | os.PathLike[str]) -> Path:
        p = Path(str(path)).expanduser()
        if not p.is_absolute():
            p = self.root / p
        # Lexical normalisation first so `..` cannot be used to confuse the
        # symlink check below.
        return Path(posixpath.normpath(str(p).replace("\\", "/")))

    def _realself(self, p: Path) -> Path:
        """Realpath that tolerates a not-yet-existing leaf (write targets)."""
        try:
            return p.resolve(strict=True)
        except FileNotFoundError:
            parent = p.parent
            try:
                return parent.resolve(strict=False) / p.name
            except Exception:
                return p
        except Exception:
            return p

    def contains(self, path: str | os.PathLike[str]) -> bool:
        try:
            real = self._realself(self._abs(path))
        except Exception:
            return False
        try:
            real.relative_to(self.root)
            return True
        except ValueError:
            return False

    def _check_symlink_escape(self, target: Path, resolved: Path) -> None:
        # An existing symlink inside the jail may point outside it.
        if not resolved.is_relative_to(self.root):
            raise SafetyViolation(
                f"path escapes workspace jail: {target} -> {resolved} "
                f"(root={self.root})")

    # -------------------------------------------------------------- public
    def check_read(self, path: str | os.PathLike[str]) -> Path:
        raw = self._abs(path)
        resolved = self._realself(raw)
        if not resolved.is_relative_to(self.root):
            for allow in self.allow_outside_read:
                if resolved.is_relative_to(allow):
                    return resolved
            raise SafetyViolation(f"read outside workspace is not allowed: {raw}")
        return resolved

    def check_write(self, path: str | os.PathLike[str]) -> Path:
        raw = self._abs(path)
        resolved = self._realself(raw)
        self._check_symlink_escape(raw, resolved)

        try:
            rel = resolved.relative_to(self.root).as_posix()
        except ValueError:
            raise SafetyViolation(f"write outside workspace is not allowed: {raw}") from None

        norm = _norm_glob(rel)
        if _SENSITIVE.search("/" + norm):
            raise SafetyViolation(f"refusing to write inside a sensitive directory: {rel}")
        if _SENSITIVE_FILES.match(norm):
            raise SafetyViolation(
                f"refusing to write sensitive file: {rel} — keystores, keys and secret stores "
                f"are operator-owned")
        for pattern in self.deny_write:
            if _pattern_matches(norm, pattern):
                raise SafetyViolation(
                    f"write blocked by deny rule '{pattern}': {rel}")
        # Never let the model rewrite git plumbing directly; use git_manager.
        if norm.startswith(".git/") or norm == ".git":
            raise SafetyViolation(f"direct writes into .git are blocked; use git tools: {rel}")
        return resolved

    def rel(self, path: Path) -> str:
        try:
            return Path(path).resolve(strict=False).relative_to(self.root).as_posix()
        except ValueError:
            return str(path)

    def guard_mkdir(self, path: str | os.PathLike[str]) -> Path:
        target = self.check_write(path)
        target.mkdir(parents=True, exist_ok=True)
        return target
