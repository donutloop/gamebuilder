"""Unity Editor log parsing — the "Verify" half of Observe→Plan→Act→**Verify**.

A raw Unity batchmode log is useless to an agent: it is 50k–500k lines, mostly
shader-variance and package-resolution noise, and the three lines that decide whether
the milestone passes are buried in it. This module turns that into a structured
verdict: compiler diagnostics with file/line/column, test tallies, crash and licensing
signals, and — most importantly — an actionable `hint` per error class, because "CS0246"
alone does not tell the model what to do next.

Pure functions, no Unity required: the behaviour below is unit-tested against captured
real log shapes and the fakes in `tests/fakes/`.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# `Assets/Scripts/Player.cs(42,17): error CS0246: The type or namespace ...`
CS_RE = re.compile(
    r"^(?P<file>[^\s(]+)\((?P<line>\d+),(?P<col>\d+)\):\s*(?P<sev>error|warning)\s+"
    r"(?P<code>CS\d{4}):\s*(?P<msg>.*)$", re.M)

# Library/Bee/artifacts/.../Foo.cs(12): error CS0103: ...  (no column)
CS_RELAXED_RE = re.compile(
    r"^(?P<file>[^\s(]+)\((?P<line>\d+)\):\s*(?P<sev>error|warning)\s+"
    r"(?P<code>CS\d{4}):\s*(?P<msg>.*)$", re.M)

TEST_TALLY_RE = re.compile(
    r"(?P<verdict>Passed!|Failed!)\s*-\s*Failed:\s*(?P<failed>\d+),\s*Passed:\s*(?P<passed>\d+),"
    r"(?:\s*Ignored:\s*(?P<ignored>\d+),)?(?:\s*Skipped:\s*(?P<skipped>\d+),)?"
    r"\s*Total:\s*(?P<total>\d+)", re.I)

STACK_RE = re.compile(r"^\s+at\s+(?P<sig>[^\s(]+)\(")
UNITY_EX_RE = re.compile(r"^(?:Unhandled Exception:|Exception:)\s+(?P<msg>.+)$", re.M)

CRASH_SIGNS = (
    "Segmentation fault", "Crash!!!", "======= CommandLine:", "Aborting batchmode due to failure",
    "Fatal error", "Received signal SIGSEGV", "Unity has crashed",
)
LICENSE_SIGNS = (
    "No valid Unity Editor license", "Unable to activate", "licensing", "License Selection",
    "FAILED LICENSE", "Unity must be manually activated", "com.unity.services.core",
    "Unable to complete License Validation", "exit code 4",
)
DISPLAY_SIGNS = ("Unable to open display", "DISPLAY is not set", "cannot open the display",
                 "Xvfb", "Gtk-WARNING")
NOISE_PREFIXES = (
    "Shader variation processing", "LazyMenu", "Shader found: ", "UnloadTime: ",
    "Begin MonoManager ReloadAssembly", "Thread 0x", "  at ",
)

# error code -> what the model should actually go and do
HINTS: dict[str, str] = {
    "CS0246": "Type or namespace not found: add the missing `using`, or the type is in another "
              "assembly — add a reference in the .asmdef, or move the script to the right assembly.",
    "CS0103": "Name not in scope: usually a typo, a field declared in a partial class you did not "
              "include, or a UnityEngine.Object name collision.",
    "CS0234": "Namespace member missing: the assembly reference is missing, or a package is not "
              "installed — check the .asmdef `references`/`autoReferenced` and Packages/manifest.json.",
    "CS1061": "Member does not exist on that type: check the exact API spelling and the Unity "
              "version this package targets.",
    "CS0117": "Class has no such static member — API renamed in this Unity version.",
    "CS0122": "Member is inaccessible: wrong accessibility, or an editor-only API used at runtime; "
              "move it into an Editor-only assembly with an Editor .asmdef.",
    "CS0433": "The same type exists in two assemblies: delete the duplicate, or isolate one copy "
              "behind an .asmdef with `overrideReferences`.",
    "CS0012": "Type comes from an assembly you do not reference — add it to the .asmdef references.",
    "CS1529": "A `using` directive appears after type declarations; move usings to the top of the file.",
    "CS1002": "Missing ';' — syntax error at the reported line (check the line above too).",
    "CS1513": "Missing closing '}'.", "CS1519": "Invalid token at class/member level.",
    "CS1022": "Brace imbalance — check the end of the file.",
    "CS0104": "Ambiguous reference: fully qualify the type or add an alias.",
    "CS0535": "Interface member is not implemented — implement every member of the interface.",
    "CS0508": "Return type of an overridden member must match the base.",
    "CS0108": "Member hides an inherited member: add `new` or rename.",
    "CS0649": "Field is never assigned — wire it in the Inspector or assign in Awake.",
    "CS4014": "async call not awaited — await it or discard explicitly.",
    "CS0165": "Use of unassigned local — initialise it on every path.",
}

_MISSING_SCRIPT = "referenced script (on this Behaviour) (is missing|has missing)"


@dataclass
class CSMessage:
    file: str
    line: int
    col: int
    severity: str            # "error" | "warning"
    code: str
    message: str

    def short(self) -> str:
        return f"{self.file}({self.line},{self.col}): {self.severity} {self.code}: {self.message}"


@dataclass
class TestTally:
    failed: int = 0
    passed: int = 0
    skipped: int = 0
    total: int = 0
    verdict: str = ""
    failures: list[dict[str, str]] = field(default_factory=list)

    @property
    def green(self) -> bool:
        return self.total > 0 and self.failed == 0

    def summary(self) -> str:
        bits = [f"total={self.total}", f"passed={self.passed}", f"failed={self.failed}"]
        if self.skipped:
            bits.append(f"skipped={self.skipped}")
        return " ".join(bits)


@dataclass
class UnityLogVerdict:
    """What a Unity pass produced, in a form the agent can act on."""

    kind: str = "compile"                 # compile | test | execute | build
    exit_code: int = 0
    wall_s: float = 0.0
    ok: bool = False
    errors: list[CSMessage] = field(default_factory=list)
    warnings: list[CSMessage] = field(default_factory=list)
    tests: TestTally | None = None
    exceptions: list[str] = field(default_factory=list)
    crashes: list[str] = field(default_factory=list)
    license_problem: bool = False
    display_problem: bool = False
    domain_reloads: int = 0
    compile_succeeded: bool = False
    notes: list[str] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)
    log_path: str = ""
    log_lines: int = 0
    log_bytes: int = 0
    truncated: bool = False
    command: str = ""

    # ---------------------------------------------------------------- render
    def error_lines(self, limit: int = 25) -> list[str]:
        return [e.short() for e in self.errors[:limit]]

    def hints_for(self, codes: list[str]) -> list[str]:
        out: list[str] = []
        for code in dict.fromkeys(codes):
            if code in HINTS:
                out.append(f"{code}: {HINTS[code]}")
        return out

    def brief(self, max_errors: int = 25) -> str:
        """The exact text the model reads back for a failed pass."""
        head = f"UNITY {self.kind.upper()}: " + ("PASS" if self.ok else "FAIL")
        head += (f"  exit={self.exit_code} wall={self.wall_s:.1f}s "
                 f"log={self.log_lines:,}l/{self.log_bytes // 1024}KiB")
        lines = [head]
        if self.errors:
            codes = [e.code for e in self.errors]
            uniq = sorted(set(codes))
            shown = ", ".join(uniq[:8]) + ("…" if len(uniq) > 8 else "")
            lines.append(f"compiler errors: {len(self.errors)} ({shown})")
            lines += [f"  {l}" for l in self.error_lines(max_errors)]
            if len(self.errors) > max_errors:
                lines.append(f"  … {len(self.errors) - max_errors} more")
            lines.append("action:")
            for h in self.hints_for(codes):
                lines.append(f"  - {h}")
            unknown = [c for c in dict.fromkeys(codes) if c not in HINTS]
            if unknown:
                lines.append(f"  - unlisted codes {unknown}: read the file at the reported line")
        if self.warnings:
            wcodes = ", ".join(sorted({w.code for w in self.warnings})[:5])
            lines.append(f"compiler warnings: {len(self.warnings)} (e.g. {wcodes})")
        if self.tests:
            lines.append(f"tests: {self.tests.summary()} "
                         f"{'GREEN' if self.tests.green else 'RED'}")
            for f in self.tests.failures[:15]:
                lines.append(f"  FAIL {f.get('name','?')}: {f.get('message','')[:220]}")
        for e in self.exceptions[:6]:
            lines.append(f"exception: {e[:300]}")
        for c in self.crashes[:4]:
            lines.append(f"crash signal: {c[:200]}")
        if self.license_problem:
            lines.append("LICENSING looks broken: batchmode cannot activate a license headlessly. "
                         "Set GB_UNITY_SERIAL / GB_UNITY_LICENSE_DIR, or activate once interactively "
                         "as the same user.")
        if self.display_problem:
            lines.append("display problem detected: launch through `xvfb-run` (the harness does this "
                         "automatically when Xvfb exists)")
        for n in self.notes[:8]:
            lines.append(f"note: {n}")
        if self.log_path:
            lines.append(f"full log: {self.log_path}")
        return "\n".join(lines)


def parse_test_xml(path: Path) -> TestTally | None:
    """Unity writes `-testResults` as NUnit-style XML; parse the authoritative counts."""
    try:
        root = ET.parse(path).getroot()
    except Exception:
        return None
    runs = [root] if root.tag == "test-run" else list(root.iter("test-run"))
    if not runs:
        return None
    r = runs[0]
    tally = TestTally(
        failed=int(r.get("failed") or 0), passed=int(r.get("passed") or 0),
        skipped=int(r.get("skipped") or r.get("ignored") or 0),
        total=int(r.get("total") or 0), verdict=r.get("result") or "")
    for case in root.iter("test-case"):
        if (case.get("result") or "").lower() in ("failed", "error"):
            msg = ""
            for out in case.iter("message"):
                msg = (out.text or "").strip()
                break
            stack = ""
            for st in case.iter("stack-trace"):
                stack = (st.text or "").strip()
                break
            tally.failures.append({"name": case.get("fullname") or case.get("name") or "?",
                                   "message": msg[:600], "stack": stack[:600]})
    return tally


def parse(text: str, kind: str = "compile", exit_code: int = 0, wall_s: float = 0.0,
          log_path: str = "", truncated: bool = False,
          command: str = "", results_xml: Path | None = None) -> UnityLogVerdict:
    v = UnityLogVerdict(kind=kind, exit_code=exit_code, wall_s=wall_s, log_path=log_path,
                        truncated=truncated, command=command,
                        log_lines=text.count("\n") + 1, log_bytes=len(text.encode("utf-8", "replace")))

    seen: set[tuple[str, int, int, str]] = set()
    for rx in (CS_RE, CS_RELAXED_RE):
        for m in rx.finditer(text):
            item = CSMessage(file=m.group("file"), line=int(m.group("line")),
                             col=int(m.group("col") or 0), severity=m.group("sev"),
                             code=m.group("code"), message=m.group("msg").strip()[:400])
            key = (item.file, item.line, item.col, item.code)
            if key in seen:
                continue
            seen.add(key)
            (v.errors if item.severity == "error" else v.warnings).append(item)

    for m in TEST_TALLY_RE.finditer(text):
        v.tests = TestTally(failed=int(m.group("failed")), passed=int(m.group("passed")),
                            skipped=int(m.group("skipped") or m.group("ignored") or 0),
                            total=int(m.group("total")), verdict=m.group("verdict"))

    if results_xml and Path(results_xml).is_file():
        parsed = parse_test_xml(Path(results_xml))
        if parsed is not None:
            if v.tests is None or parsed.total >= v.tests.total:
                parsed.verdict = parsed.verdict or (v.tests.verdict if v.tests else "")
                v.tests = parsed

    for m in UNITY_EX_RE.finditer(text):
        msg = m.group("msg").strip()
        if msg and msg not in v.exceptions:
            v.exceptions.append(msg[:400])
    if re.search(_MISSING_SCRIPT, text, re.I):
        v.exceptions.append("A MonoBehaviour reference is missing: a script GUID in a .unity/"
                            ".prefab .meta no longer resolves. Re-attach the component; do not "
                            "hand-edit the GUID.")

    low = text.lower()
    for sign in CRASH_SIGNS:
        if sign.lower() in low:
            v.crashes.append(sign)
    if any(s.lower() in low for s in LICENSE_SIGNS) and ("license" in low or "activate" in low):
        v.license_problem = True
    if any(s.lower() in low for s in DISPLAY_SIGNS):
        v.display_problem = True
        v.notes.append("Unity needed a display even with -nographics")

    v.domain_reloads = len(re.findall(r"Refreshing native plugins compatible for Editor|"
                                      r"Refreshing native plugins", text))
    if "Compilation failed" in text or "Scripts have compiler errors" in text:
        v.notes.append("Unity reported 'Scripts have compiler errors'")
    if "Batchmode quit successfully invoked" in text or "Batchmode quit successfully" in text:
        v.compile_succeeded = True

    # ---- verdict: the decision the whole loop turns on
    if v.kind == "test" and v.tests is not None:
        v.ok = (exit_code in (0, 2)) and v.tests.green and not v.errors and not v.crashes
    elif v.kind == "test":
        # No tally at all is a failure, not a pass: a test run that found nothing is how
        # a green-looking milestone ships zero coverage.
        v.ok = False
        v.notes.append("test pass produced no test tally — treat as failure "
                       "(wrong -testPlatform, assembly not testable, or crashed early)")
        if not v.errors:
            v.hints.append("Confirm the test assembly has an .asmdef with `includePlatforms: []` "
                           "and references nunit; then re-run -runTests -testPlatform editmode.")
    else:
        v.ok = exit_code == 0 and not v.errors and not v.crashes and not v.license_problem
    if v.ok:
        v.hints.append("Compiles clean — commit this milestone now (git_manager.commit).")
    else:
        v.hints.extend(v.hints_for([e.code for e in v.errors]))
    return v


def is_transient(text: str) -> bool:
    """Failures that are worth an immediate retry (license server hiccup, lock file)."""
    low = (text or "").lower()
    return any(k in low for k in (
        "another instance of unity is already running", "tempfile lock", "index.lock",
        "connection to the license server", "internet connection", "timeout requesting"))
