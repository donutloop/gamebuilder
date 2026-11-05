"""Command / argument guard.

Three questions get answered here, for every action the model proposes:

1. **Is this destructive?**  Regex deny-list, tuned for a box that must stay alive.
2. **Is it actually headless?**  AGENTS.md forbids GUI editors, Blender viewports and
   ComfyUI containers; a `-batchmode`-less Unity call or a viewport-mode Blender call
   is rejected *as a class of bug*, not warned about.
3. **How much trust does it need?**  read / write / heavy / risk tiers drive approval.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from enum import IntEnum

from .sandbox import SafetyViolation


class Tier(IntEnum):
    READ = 0      # pure observation -> auto-approve
    WRITE = 1     # jailed file mutation -> auto-approve
    HEAVY = 2     # Unity/Blender/long shell -> ask unless /auto on
    RISK = 3      # git-history / process / memory danger -> always ask


@dataclass
class Decision:
    allowed: bool
    tier: Tier = Tier.READ
    reason: str = ""
    matched: str = ""

    @property
    def needs_approval(self) -> bool:
        return self.allowed and self.tier >= Tier.HEAVY


# ---------------------------------------------------------------- deny rules
# (name, regex, human reason)
_DENY: list[tuple[str, str, str]] = [
    ("rm-root", r"\brm\b[^\n]*\s(-[a-zA-Z]*[rf][a-zA-Z]*\s+)*/(\s|$)", "recursive delete of filesystem root"),
    ("rm-home", r"\brm\b[^\n]*\s(-[a-zA-Z]*[rf][a-zA-Z]*\s+)*(~|\$HOME)(\s|/|$)", "recursive delete of home"),
    ("rm-wildcard", r"\brm\b[^\n]*\s(-[a-zA-Z]*[rf][a-zA-Z]*\s+)*\*(\s|$)", "recursive delete of bare glob"),
    ("rm-outside", r"\brm\b[^\n]*\s(-[a-zA-Z]*[rf][a-zA-Z]*\s+)*/(usr|etc|bin|boot|lib|sys|proc|dev|var)(\s|/)", "recursive delete of system tree"),
    ("dd-device", r"\bdd\b[^\n]*of=/dev/(sd|nvme|mmc|null|zero|random)", "dd onto a block device"),
    ("mkfs", r"\b(mkfs|fdisk|parted|wipefs|sgdisk)\b", "filesystem/partition mutation"),
    ("mount", r"^\s*(mount|umount)\b", "mount namespace mutation"),
    ("power", r"\b(shutdown|reboot|halt|poweroff|systemctl\s+(stop|restart|kill)|loginctl\s+poweroff)\b", "host power/service control"),
    ("kill-init", r"\bkill(?:all|-\s*9)\s+(-?\s*)?1\b", "kill of init"),
    ("pkill-vllm", r"\b(pkill|killall)\b[^\n]*(python|vllm|node|unity|blender)", "mass process kill would take the inference server"),
    ("fork-bomb", r":\(\)\s*\{\s*:\|:&\s*\}\s*;|fork\s*bomb", "fork bomb"),
    ("curl-pipe-sh", r"\b(curl|wget)\b[^\n]*\|[^\n]*\b(ba|z|d)?sh\b", "curl | sh"),
    ("sudo", r"^\s*(sudo|su|doas|pkexec)\b|[;&|]\s*(sudo|su|doas|pkexec)\b", "privilege escalation"),
    ("chmod-others", r"\bchmod\b[^\n]*(-[a-zA-Z]*R[a-zA-Z]*\s+)*/(\s|$)", "recursive chmod of root"),
    ("chown-others", r"\bchown\b[^\n]*(-[a-zA-Z]*R[a-zA-Z]*\s+)*/(\s|$)", "recursive chown of root"),
    ("dev-write", r">\s*/dev/(sd|nvme|mmc)", "raw write to block device"),
    ("sql-nuke", r"\bDROP\s+(TABLE|DATABASE)\b", "destructive SQL"),
    ("docker", r"\bdocker\b", "containers forbidden on the co-tenant box"),
    ("comfyui", r"\b(comfy|ComfyUI)\b", "ComfyUI containers forbidden (AGENTS.md)"),
    ("x-gui", r"\b(startx|Xorg|xterm|nautilus|gnome-terminal)\b", "GUI session tool forbidden"),
    ("secrets", r"(^|[\s'\"])(\.env|id_rsa|\.aws/credentials|\.netrc)(\s|$|['\"])", "reading/using credentials"),
    ("git-nuke", r"\bgit\b[^\n]*\b(reset\s+--hard|clean\s+-[a-zA-Z]*[fd]|push\s+[^\n]*(--force|-f)\b|filter-branch)", "destructive git history operation"),
    ("git-push", r"\bgit\b[^\n]*\bpush\b", "push is a human action"),
    ("self-modify", r"\bgamebuilder\b[^\n]*\b(rm|self-update|uninstall)\b", "self-modification"),
]

_COMPILED = [(n, re.compile(p, re.I), why) for n, p, why in _DENY]


# ------------------------------------------------------- headless enforcement
def _contains_flag(argv: list[str], *names: str) -> bool:
    for a in argv:
        for n in names:
            if a == n or a.startswith(n + "="):
                return True
    return False


@dataclass
class Guard:
    """Stateless policy object; extra_deny comes from user config."""

    extra_deny: tuple[str, ...] = ()
    # Off by default *in this class*: the agent has purpose-built guarded tools, and a general
    # shell is the widest blast radius on a box whose memory is shared with the inference
    # server. The shipped harness opts in via `SafetyConfig.allow_shell` — the deny-list above
    # is applied either way, so enabling the lane never enables `rm -rf ~`.
    allow_shell: bool = False
    require_approval_for_heavy: bool = True

    # ---------------------------------------------------------------- policy
    def needs_approval(self, tier: Tier, auto_approve: bool = False) -> bool:
        """Who has to say yes before this tier may run.

        RISK is **never** automatic — there is no config knob for it, on purpose: it is the
        line the deny-list, the jail and the evidence gate lean on, and asserting the
        invariant here (rather than trusting a field) is what keeps a future "make it
        configurable" change from quietly opening the box. HEAVY asks only when policy
        requires it and the session has not opted into auto-approve; READ/WRITE inside the
        jail never ask, which is what makes an unattended build possible at all.
        """
        if tier >= Tier.RISK:
            return True
        if tier >= Tier.HEAVY:
            return self.require_approval_for_heavy and not auto_approve
        return False

    def __post_init__(self) -> None:
        self._extra: list[tuple[str, re.Pattern[str]]] = []
        for pat in self.extra_deny:
            try:
                self._extra.append((pat, re.compile(pat, re.I)))
            except re.error:
                pass

    # ---------------------------------------------------------------- public
    def scan_text(self, text: str) -> Decision:
        for name, rx, why in _COMPILED:
            if rx.search(text):
                return Decision(False, Tier.RISK, why, name)
        for pat, rx in self._extra:
            if rx.search(text):
                return Decision(False, Tier.RISK, "operator deny rule", pat)
        return Decision(True, Tier.READ)

    def check_shell(self, command: str) -> Decision:
        if not self.allow_shell:
            return Decision(False, Tier.RISK, "shell tools are disabled by configuration")
        d = self.scan_text(command)
        if not d.allowed:
            return d
        tier = self._shell_tier(command)
        return Decision(True, tier, "", "")

    def _shell_tier(self, command: str) -> Tier:
        try:
            parts = shlex.split(command)
        except ValueError:
            parts = command.split()
        if not parts:
            return Tier.READ
        head = parts[0].rsplit("/", 1)[-1]
        if head in ("ls", "cat", "head", "tail", "wc", "find", "rg", "grep", "stat",
                    "du", "df", "file", "git", "which", "env", "sed", "sort", "uniq",
                    "tree", "date", "uname", "nvidia-smi", "free", "jq"):
            if head == "git" and len(parts) > 1 and parts[1] in (
                    "commit", "add", "checkout", "switch", "branch", "restore", "stash",
                    "rebase", "merge", "am", "rm", "mv", "tag"):
                return Tier.WRITE
            return Tier.READ
        if head in ("echo", "printf", "mkdir", "touch"):
            return Tier.WRITE
        if head in ("unity", "unity-editor", "Unity", "blender", "xvfb-run", "make",
                    "dotnet", "msbuild", "mono", "pip", "pip3", "uv", "npm", "apt", "apt-get"):
            return Tier.HEAVY
        return Tier.HEAVY

    # ------------------------------------------------------ toolchain argv
    def check_unity(self, argv: list[str]) -> Decision:
        d = self.scan_text(" ".join(argv))
        if not d.allowed:
            return d
        joined = " ".join(argv)
        if not _contains_flag(argv, "-batchmode", "--batchmode"):
            return Decision(False, Tier.HEAVY,
                            "Unity must run -batchmode (AGENTS.md: no interactive editor windows)")
        if _contains_flag(argv, "-gui", "--gui"):
            return Decision(False, Tier.HEAVY, "-gui is forbidden on this host")
        if not _contains_flag(argv, "-nographics", "--nographics") and \
                not _contains_flag(argv, "-runTests", "--runTests"):
            # -nographics is required for every pass we drive; the test runner is the
            # one documented exception and is itself headless.
            return Decision(False, Tier.HEAVY,
                            "Unity must run -nographics (no editor window / no display)")
        if _contains_flag(argv, "-adb2Batch", "-freeForm", "-appleLogin"):
            return Decision(False, Tier.RISK, "unsupported interactive Unity mode")
        if re.search(r"-projectPath(\s|=)[^\s]*\.git(\s|$)", joined):
            return Decision(False, Tier.RISK, "projectPath must not be a .git directory")
        return Decision(True, Tier.HEAVY, "", "")

    def check_blender(self, argv: list[str]) -> Decision:
        d = self.scan_text(" ".join(argv))
        if not d.allowed:
            return d
        if not _contains_flag(argv, "-b", "--background"):
            return Decision(False, Tier.HEAVY,
                            "Blender must run with -b/--background (AGENTS.md: no viewports)")
        if _contains_flag(argv, "--python-console", "--python", "-P"):
            if _contains_flag(argv, "--python-console"):
                return Decision(False, Tier.HEAVY, "interactive Blender console forbidden")
        return Decision(True, Tier.HEAVY, "", "")

    def check_git(self, argv: list[str]) -> Decision:
        joined = " ".join(argv)
        d = self.scan_text(joined)
        if not d.allowed:
            return d
        sub = ""
        for a in argv[1:]:
            if a.startswith("-"):
                continue
            sub = a
            break
        if sub in ("push", "filter-branch"):
            return Decision(False, Tier.RISK,
                            f"git {sub} is blocked: publishing is a human decision "
                            f"(use the terminal outside the agent)")
        if sub == "reset" and "--hard" in argv:
            return Decision(False, Tier.RISK, "git reset --hard is blocked (AGENTS.md)")
        if sub == "clean":
            return Decision(False, Tier.RISK, "git clean is blocked (AGENTS.md)")
        if sub == "checkout" and any(a in ("--", ".") for a in argv[2:]) and "--" in argv:
            return Decision(True, Tier.WRITE, "", "")
        if sub in ("commit", "add", "tag", "branch", "checkout", "switch", "restore", "stash"):
            return Decision(True, Tier.WRITE, "", "")
        if sub in ("status", "log", "diff", "show", "blame", "ls-files", "rev-parse", "config"):
            return Decision(True, Tier.READ, "", "")
        return Decision(True, Tier.WRITE, "", "")

    def check_godot(self, argv: list[str]) -> Decision:
        d = self.scan_text(" ".join(argv))
        if not d.allowed:
            return d
        if not argv:
            return Decision(False, Tier.HEAVY, "empty godot invocation")
        head = argv[0].rsplit("/", 1)[-1].lower()
        if not (head.startswith("godot") or head.startswith("godot_v") or head == "godot"):
            return Decision(False, Tier.HEAVY,
                            f"refusing to run {argv[0]!r} as a Godot pass")
        # A display-less pass must be explicitly headless; anything that could open a
        # window must come through xvfb-run (screenshot lane) instead.
        if "--headless" not in argv and "--export-release" not in argv and \
                "--export-pack" not in argv and "--editor" not in argv:
            if "--screenshot" not in " ".join(argv):
                return Decision(False, Tier.HEAVY,
                                "Godot passes must use --headless (no windows on this box); "
                                "the screenshot lane wraps itself in xvfb-run")
        if "--editor" in argv:
            return Decision(False, Tier.HEAVY,
                            "--editor opens a GUI Editor — forbidden by AGENTS.md")
        return Decision(True, Tier.HEAVY, "", "")

    # ------------------------------------------------------------- helpers
    def require(self, decision: Decision) -> None:
        if not decision.allowed:
            raise SafetyViolation(decision.reason or "blocked by safety policy")
