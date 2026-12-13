"""Godot 4 headless output parsing — the verify gate for the primary engine lane.

The operator's own AGENTS.md reduces the acceptance gate to one command:

    $GODOT --path project/ --headless --quit      # "fix all parse/script errors before committing"

Godot reports script problems as a two-line pair — a `SCRIPT ERROR:` / `ERROR:` message
followed by an indented `at: <context> (res://path:line)` — plus, on 4.4+, a rich
multi-line block quoting the offending source. All three shapes are handled, and each
error class carries the fix the model should apply, several of which are Godot-4 traps
documented in the operator's AGENTS.md (`return` in a fragment shader, `:=` with a
mixed-type ternary, `@onready` ordering, CanvasLayer stacking).

Pure functions: unit-testable with no engine present.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..util import diag

# SCRIPT ERROR: Parse Error: <msg>
#   at: GDScript::reload (res://scripts/snake3d.gd:42)
#: NOTE the file group: `[^):]+` looks harmless and silently matches nothing, because every
#: Godot path is `res://…` and the class excludes the very colon it must cross. Measured on
#: 4.7.2 arm64: a `SCRIPT ERROR … at: _ready (res://scripts/main.gd:5)` pair produced zero
#: parsed errors with the old pattern, i.e. the gate was leaning on the exit code alone.
#: `.+?` plus an anchored `:(\d+)` is what actually resolves file:line.
SCRIPT_ERR_RE = re.compile(
    r"^(?:(?:SCRIPT ERROR|ERROR|WARNING):\s*)?(?P<parse>Parse Error:\s*)?(?P<msg>.+?)\s*\n"
    r"\s*at:\s*(?P<ctx>[^\n(]*)\((?P<file>.+?):(?P<line>\d+)(?::(?P<col>\d+))?\)", re.M)

# Godot 4.4+ rich parser output:
#   Parse Error: Cannot assign a value of type "String" to variable "x" with type "int".
#     --> res://scripts/hud.gd:12:5
RICH_ERR_RE = re.compile(
    r"^(?P<sev>SCRIPT ERROR|ERROR|WARNING|Parse Error):\s*(?P<msg>.+?)\s*\n"
    r"\s*-->\s*(?P<file>\S+?):(?P<line>\d+)(?::(?P<col>\d+))?", re.M)

# res:// paths inside free-text messages, as a fallback locator
RES_PATH_RE = re.compile(r"\b(?:res|user)://[^\s'\"(),]+")

STACK_RE = re.compile(r"^\s+at:\s+(?P<fn>[^\n(]+)\((?P<file>.+?):(?P<line>\d+)\)", re.M)

_CRASH_SIGNS = ("handle_crash:", "Fatal error:", "Segmentation fault", "SIGSEGV",
                "SIGABRT", "Leaked instance", "Orphan", "ERROR: Failed to create")
_GLSIGN = ("Failed to create Vulkan instance", "WGL: The driver does not appear to support",
           "GLIBC", "Couldn't create the rendering device", "No supported renderer",
           # Measured on this box (Godot 4.7.2 arm64 under xvfb-run): these are the words a GL-less
           # host actually prints, and none of them were in the list, so a screenshot pass that got
           # no device at all reported `render_problem=False` and the tool answered with the generic
           # "needs a working GL context" hint instead of naming the driver failure.
           "Couldn't create Vulkan device", "Couldn't initialize Vulkan device",
           "Failed to initialize driver for device", "Unable to create DisplayServer")

#: Platform chatter that is true of the *display server*, not of the project. It used to crowd the
#: diagnostic list and — because it arrives first and scores like an error — it was the one line the
#: operator's screen chose to show, while the Vulkan failure that explained the whole screenshot
#: lane sat below it (AGENTS.md rule 20: shortened, never silenced, and the line worth reading is the
#: one that names the failure). Kept in the log; kept out of the summary list.
_DISPLAY_NOISE = ("wd.xic", "xim server", "falling back to wayland",
                  "Can't connect to a Wayland display", "Could not initialize the Wayland thread",
                  "Can't create the Wayland display server",
                  "ObjectDB instances were leaked")

#: Crash signatures that are object-lifecycle messages the *engine itself* also prints about its own
#: shutdown, so they are held to the engine-internal discipline (rule 6) before they can fail a pass.
#: The unambiguous crashes — a segfault, a handled crash, a fatal error — are never filtered: those
#: are a dead process whatever printed them. On `snake_13122026` the headless Dummy renderer printed
#: "WARNING: Leaked instance dependency: …" at `servers/rendering/storage/utilities.cpp` on every
#: scene pass that instantiated a mesh, and the whole-text crash scan read it as a project crash — a
#: scene that was written (`saved:true`, nodes on disk) came back `GB_SCENE add: FAIL … crash:
#: Leaked instance`, and the model was told to "fix the reported cause and re-run" a write that had
#: succeeded. Absence of a real leak is not the same as silence: a genuine leak names the project's
#: own resources, and this filter only withholds the accusation from the engine talking about itself.
_FILTERABLE_CRASH_SIGNS = frozenset({"Leaked instance", "Orphan"})

#: The headless renderer's own storage, named in its exit-time leak diagnostics. A line that names
#: one of these is the box taking its own readings, never a project finding.
_DUMMY_RENDERER = ("RendererDummy", "RasterizerSceneDummy", "DummyMaterial", "DummyShader",
                   "DummyMesh", "DummyTexture")

_AT_LOC_RE = re.compile(r"at:\s*[^\n(]*\(([^:)]+):")


def _engine_internal_line(lines: list[str], i: int) -> bool:
    """Is line *i* (or the diagnostic it heads) engine C++ talking about itself, not the project?

    Two signals, both already used elsewhere in this module: the line names the headless Dummy
    renderer's own storage, or the `at:` line beneath it points at a path `is_project_path` rejects
    (`servers/…`, `core/…`, …). Used only to decide whether a *filterable* crash signature is a real
    project fault; an unambiguous crash never reaches it.
    """
    ln = lines[i]
    if any(tok in ln for tok in _DUMMY_RENDERER):
        return True
    m = _AT_LOC_RE.search(lines[i + 1]) if i + 1 < len(lines) else None
    return bool(m) and not is_project_path(m.group(1))

# message fragment -> actionable guidance (matched case-insensitively, substring)
HINTS: list[tuple[str, str]] = [
    ("cannot assign a value of type",
     "Static typing violation: give the variable an explicit type or convert the value "
     "(`var x: int = int(value)`). Never use `:=` with a ternary whose branches have "
     "different types — declare the type explicitly."),
    ("with type", "Type mismatch: cast explicitly (int()/float()/str()) or widen the declared type."),
    ("identifier not found",
     "Unknown identifier: the class is missing a `class_name`, or the global class cache is stale — "
     "run godot_cli_import to rebuild `.godot/global_script_class_cache.cfg`, and confirm the script "
     "is inside the project."),
    ("no member called", "Typo or wrong type on the base object; check the node's actual script type."),
    ("nonexistent function",
     "Calling a method that does not exist on that base: check spelling, the script attached to the "
     "node, and whether the base is `null` (`Nil`) because @onready has not run yet."),
    ("in base 'nil'",
     "The base is null: the node was never added to the tree, or @onready has not fired. Use "
     "`get_node_or_null()` + `is_instance_valid()` and defer work out of `_init`."),
    ("node not found",
     "Wrong NodePath: use an absolute path from the scene root, or `get_node_or_null()`; "
     "do not rely on relative paths across branches."),
    ("the method signature doesn't match the parent",
     "Override signature drift: match the base parameters and return type exactly."),
    ("cannot call non-static function",
     "Call it on an instance, or mark the helper `static func`."),
    ("too arguments to", "Wrong arity — check the signature."),
    ("not enough arguments", "Wrong arity — check the signature."),
    ("expected", "Syntax error (parser expected a token): check the reported line and the line above; "
                 "most often a missing ':' after a function/if header or an unbalanced bracket."),
    ("cannot open", "File missing or unreadable — a `.gd`/`.tscn`/`.tres` referenced in the scene does "
                    "not exist at that res:// path."),
    ("failed loading script", "Script failed to load: usually a parse error inside it, or a stale .uid. "
                              "Re-run the import pass."),
    ("failed loading resource",
     "Resource missing: re-run the import pass, and check the file was committed (LFS pointer not "
     "resolved, or excluded by .gitignore)."),
    ("cannot instantiate a gdscript that has",
     "The script itself has a parse error; fix the first error only — later ones are usually cascade."),
    ("returned no value", "Add an explicit return on every path, or declare `-> void`."),
    ("shader", "Shader error: in Godot 4 a `fragment()` must not `return` early — use if/else; post-process "
               "shaders need `render_mode unshaded` and "
               "`uniform sampler2D screen_texture : hint_screen_texture, repeat_disable, filter_nearest;`."),
    ("blocked pushing canvas item into layer",
     "CanvasLayer stacking conflict — HUD layer must be below the post-process layer "
     "(e.g. HUD = 5, CRT = 10), per the project AGENTS.md."),
    ("mouse_filter", "Overlay ColorRect must set `mouse_filter = 2` (MOUSE_FILTER_IGNORE) or it eats input."),
    ("vulkan", "Renderer could not start: headless needs `--headless`; if a real GL context is required "
               "(screenshots), wrap the run in `xvfb-run`."),
    ("display driver", "No GL driver available headless: run under `xvfb-run`."),
    ("leaked instance",
     "Object leak: free dynamically created Nodes/Resources (`queue_free()`), and check for signals "
     "holding references after scene change."),
]


# Engine-internal C++ locations. These are Godot talking about itself; they are never
# something the agent can fix by editing a file, so they must never be counted as
# project errors (doing so turns a harmless engine warning into a blocked milestone).
_ENGINE_PATHS = ("modules/", "platform/", "core/", "scene/", "servers/", "editor/",
                 "drivers/", "thirdparty/", "main/", "tests_build/")
_PROJECT_SUFFIX = (".gd", ".cs", ".tscn", ".tres", ".gdshader")


def is_project_path(path: str) -> bool:
    p = (path or "").replace("\\", "/")
    if p.startswith(("res://", "user://", "Assets/", "Packages/", "Editor/")):
        return True
    # The settings file is a project file: the offline scanner already files its findings as errors
    # (`missing-main-scene`, `autoload-missing`), and a boot-pass finding about it must reach the
    # model as an error rather than sink into `notes` — `project.godot` has no directory and no
    # suffix in `_PROJECT_SUFFIX`, so it used to be filtered out as "not a project path".
    if p.rsplit("/", 1)[-1] in ("project.godot", "export_presets.cfg"):
        return True
    if p.startswith(_ENGINE_PATHS) or p.startswith(("/usr/", "/tmp/.mount_", "/home/")):
        return False
    return p.endswith(_PROJECT_SUFFIX)


@dataclass
class GodotError:
    file: str = ""
    line: int = 0
    col: int = 0
    severity: str = "error"           # error | warning
    message: str = ""
    context: str = ""

    def short(self) -> str:
        loc = self.file or "?"
        if self.line:
            loc += f":{self.line}"
            if self.col:
                loc += f":{self.col}"
        return f"{loc}: {self.severity}: {self.message}"


@dataclass
class GodotTestTally:
    total: int = 0
    passed: int = 0
    failed: int = 0
    failures: list[dict[str, str]] = field(default_factory=list)

    @property
    def green(self) -> bool:
        return self.total > 0 and self.failed == 0

    def summary(self) -> str:
        return f"total={self.total} passed={self.passed} failed={self.failed}"


@dataclass
class GodotVerdict:
    kind: str = "validate"
    ok: bool = False
    exit_code: int = 0
    wall_s: float = 0.0
    errors: list[GodotError] = field(default_factory=list)
    warnings: list[GodotError] = field(default_factory=list)
    tests: GodotTestTally | None = None
    monitors: dict[str, float] = field(default_factory=dict)
    frame_ms: dict[str, float] = field(default_factory=dict)
    eval_value: str = ""
    eval_type: str = ""
    scene: dict[str, Any] = field(default_factory=dict)
    lint: dict[str, Any] = field(default_factory=dict)
    #: the lighting/post lane's read-back (`templates/godot/gb_env.gd`): what the scene's
    #: Environment and lights actually hold, not what someone asked for
    env: dict[str, Any] = field(default_factory=dict)
    #: the instrumented playtest lane's payload (`templates/godot/gb_playtest.gd`): injected input,
    #: per-frame samples, and the GBFeel events the game reported about itself
    playtest: dict[str, Any] = field(default_factory=dict)
    #: the invariant lane's payload (`templates/godot/gb_specrun.gd`): seeded randomised schedules
    #: and what GBSpec said the game did about itself on each one. Data only — the verdicts are
    #: made once, in `core/invariants.py`, so the box never has two judges of the same run.
    spec: dict[str, Any] = field(default_factory=dict)
    #: the counterfactual lane's payload (`templates/godot/gb_perturb.gd`): two arms of the same
    #: seeded play — one untouched, one with a single variable deliberately moved — plus the engine's
    #: own read-back of whether the intervention landed. Data only; the verdicts are made once, in
    #: `core/counterfactual.py`, so an observation and an intervention never get two judges.
    perturb: dict[str, Any] = field(default_factory=dict)
    crashes: list[str] = field(default_factory=list)
    #: the harness's own words (GB_* lines and the engine's ERROR/SCRIPT ERROR lines), kept so a
    #: failed lane can show *why* — an exit code alone is not a diagnosis the model can act on
    diagnostics: list[str] = field(default_factory=list)
    render_problem: bool = False
    hints: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    log_path: str = ""
    log_lines: int = 0
    command: str = ""

    def brief(self, max_errors: int = 25) -> str:
        head = f"GODOT {self.kind.upper()}: " + ("PASS" if self.ok else "FAIL")
        head += f"  exit={self.exit_code} wall={self.wall_s:.1f}s log={self.log_lines:,}l"
        lines = [head]
        if self.errors:
            lines.append(f"errors: {len(self.errors)}")
            for e in self.errors[:max_errors]:
                lines.append(f"  {e.short()}")
            if len(self.errors) > max_errors:
                lines.append(f"  … {len(self.errors) - max_errors} more")
        if self.warnings:
            lines.append(f"warnings: {len(self.warnings)}")
            for w in self.warnings[:5]:
                lines.append(f"  {w.short()}")
            if len(self.warnings) > 5:
                # a count without a "shown" number reads as the whole list
                lines.append(f"  [+{len(self.warnings) - 5} warning(s) not listed"
                             + (f" — in {self.log_path}" if self.log_path else "]"))
        if self.tests:
            lines.append(f"tests: {self.tests.summary()} "
                         f"{'GREEN' if self.tests.green else 'RED'}")
            for f in self.tests.failures[:12]:
                # this is the line the whole run is about. A fixed 200-character cut here is how
                # `expected true: blockout food present` — the one fact that explained 26 hours of
                # failures — reached neither the model nor the terminal nor the journal.
                lines.append(f"  FAIL {f.get('name','?')}: "
                             f"{diag.clip(str(f.get('message', '')), 600, full=self.log_path)}")
            if len(self.tests.failures) > 12:
                lines.append(f"  [+{len(self.tests.failures) - 12} failing test(s) not listed]")
        if self.monitors:
            lines.append("monitors: " + ", ".join(f"{k}={v:.2f}" for k, v in
                                                   list(self.monitors.items())[:8]))
        if self.frame_ms:
            lines.append("frame ms: " + " ".join(f"{k}={val:.2f}" for k, val in self.frame_ms.items()))
        if self.eval_value:
            lines.append(f"eval: {self.eval_value}" + (f"   ({self.eval_type})" if self.eval_type else ""))
        if self.playtest:
            m = self.playtest.get("measured") or {}
            lines.append(
                f"playtest: {self.playtest.get('frames', 0)} frames pumped, "
                f"{len(self.playtest.get('actions_injected') or [])} action(s) injected, "
                f"hit-stop {float(m.get('max_stall_ms', 0) or 0):.0f}ms, "
                f"camera peak {float(m.get('shake_peak', 0) or 0):.2f}, "
                f"{len(self.playtest.get('sfx') or [])} sfx event(s), "
                f"{'instrumented' if self.playtest.get('instrumented') else 'no recorder'}")
        if self.env:
            env = self.env.get("environment") or {}
            lights = self.env.get("lights") or []
            names = env.get("tonemap_mode_names") or []
            tone = ""
            if names:
                idx = int(env.get("tonemap_mode", -1) or -1)
                tone = names[idx] if 0 <= idx < len(names) else f"?{idx}"
            lines.append(
                f"lighting: {'WorldEnvironment' if self.env.get('has_world_environment') else 'no WorldEnvironment'}, "
                f"tonemap={tone or 'none'}, glow={'on' if env.get('glow_enabled') else 'off'}, "
                f"ssao={'on' if env.get('ssao_enabled') else 'off'}, "
                f"sky={'on' if env.get('has_sky') else 'off'}, {len(lights)} light(s)"
                + (" (written)" if self.env.get("saved") else ""))
            for m in (self.env.get("mismatches") or [])[:6]:
                lines.append(f"  asked but not in the scene: {m}")
        if self.scene:
            nodes = self.scene.get("nodes") or []
            lines.append(f"scene {self.scene.get('path','?')}: {len(nodes)} node(s)" +
                         (" (written)" if self.scene.get("saved") else ""))
        if self.lint:
            lines.append("lint coverage: {scripts} scripts, {resources} scenes/resources"
                         .format(scripts=self.lint.get("checked", 0),
                                 resources=self.lint.get("resources", 0)))
        for d in getattr(self, "diagnostics", [])[:6]:
            lines.append(f"  | {d}")
        for c in self.crashes[:3]:
            lines.append(f"crash: {c[:180]}")
        if self.render_problem:
            lines.append("rendering could not start: this engine pass needs a GL context — "
                         "run it under xvfb-run (the harness does this automatically when available)")
        for n in self.notes[:8]:
            lines.append(f"note: {n}")
        if self.hints:
            lines.append("action:")
            for h in self.hints[:8]:
                lines.append(f"  - {h}")
        if self.log_path:
            lines.append(f"full log: {self.log_path}")
        return "\n".join(lines)


def hints_for(messages: list[str]) -> list[str]:
    out: list[str] = []
    blob = "\n".join(messages).lower()
    for frag, hint in HINTS:
        if frag in blob and hint not in out:
            out.append(hint)
    return out


def project_error_messages(errors) -> list[str]:
    """The engine's own error lines, and nothing else.

    A lane's note about itself — the spec harness's "the game reported nothing to GBSpec", a lighting
    mismatch, a playtest shrug — arrives as a `warning`-severity `GodotError` so a failed pass can
    still explain itself. Counting those as project errors lets a rule be falsified by the judge's own
    diary, which is how `no_project_errors` once failed a game for not being instrumented
    (AGENTS.md rule 6: parse engine output, do not grep it).
    """
    return [str(e.message) for e in (errors or [])
            if getattr(e, "severity", "error") == "error"]


def parse(text: str, kind: str = "validate", exit_code: int = 0, wall_s: float = 0.0,
          log_path: str = "", command: str = "") -> GodotVerdict:
    v = GodotVerdict(kind=kind, exit_code=exit_code, wall_s=wall_s, log_path=log_path,
                     command=command, log_lines=text.count("\n") + 1)

    seen: set[tuple[str, int, int, str]] = set()

    def add(err: GodotError) -> None:
        key = (err.file, err.line, err.col, err.message[:120])
        if key in seen:
            return
        seen.add(key)
        if not is_project_path(err.file):
            # Engine-internal noise: keep it visible but out of the verdict.
            note = f"{err.file}:{err.line} {err.severity}: {err.message}" if err.file else err.message
            if note not in v.notes:
                v.notes.append(note[:240])
            return
        (v.errors if err.severity == "error" else v.warnings).append(err)

    for m in RICH_ERR_RE.finditer(text):
        sev = m.group("sev").lower()
        add(GodotError(file=m.group("file"), line=int(m.group("line") or 0),
                       col=int(m.group("col") or 0),
                       severity="warning" if sev == "warning" else "error",
                       message=re.sub(r"^Parse Error:\s*", "", m.group("msg")).strip()))

    for m in SCRIPT_ERR_RE.finditer(text):
        msg = m.group("msg").strip()
        if not msg or msg.lower().startswith(("at:", "-->")):
            continue
        add(GodotError(file=m.group("file").strip(), line=int(m.group("line") or 0),
                       severity="warning" if msg.upper().startswith("WARNING") else "error",
                       message=re.sub(r"^Parse Error:\s*", "", msg),
                       context=(m.group("ctx") or "").strip()))

    # Godot's CLI-fatal line — `Error: Can't run project: no main scene defined in the project.` —
    # carried no path, no `ERROR:` prefix and no file:line, so every filter above passed it by and the
    # pass came back `FAIL` with **nothing to read**: the model was handed a red boot and no sentence
    # (AGENTS rule 5: a failure with no text is not a failure). It is also the answer the boot pass
    # gives a project whose first feature has not been built yet — which `validate` reports as
    # "not run", not "broken" — so the words have to survive the parse to be recognised at all.
    if "no main scene defined" in text.lower() and not v.errors:
        add(GodotError(file="project.godot", severity="error",
                       message="Can't run project: no main scene defined in the project",
                       context="application/run/main_scene"))
        v.notes.append("the project has nothing to boot: author the scene and set "
                       "application/run/main_scene (godot_cli_project_setting)")

    for line in text.splitlines():
        s = line.strip()
        if s.startswith(("GB_SCENE:", "GB_HARNESS:", "GB_EVAL:", "GB_ASSERT:", "GB_LINT:")) or \
                (s.startswith(("ERROR:", "SCRIPT ERROR:", "WARNING:", "Error:", "ERROR: "))
                 and len(v.diagnostics) < 24):
            if any(n in s.lower() for n in _DISPLAY_NOISE):
                continue                      # display-server chatter, not a project finding
            if s not in v.diagnostics:
                v.diagnostics.append(s[:300])

    low = text.lower()
    lines = text.splitlines()
    for sign in _CRASH_SIGNS:
        needle = sign.lower()
        if sign in _FILTERABLE_CRASH_SIGNS:
            # An object-lifecycle message: it fails the pass only when at least one of its matches is
            # not the engine describing its own shutdown (rule 6). The Dummy renderer's exit-time
            # "Leaked instance dependency" and the rendering server's own diagnostics are the box
            # taking readings, and a whole-text grep turned them into a crash on a successful pass.
            fired = any(needle in ln.lower() and not _engine_internal_line(lines, i)
                        for i, ln in enumerate(lines))
        else:
            fired = needle in low
        if fired:
            v.crashes.append(sign)
    v.render_problem = any(s.lower() in low for s in _GLSIGN)

    # `GB_RESULT {json}` lines emitted by our own harness scripts (templates/godot/)
    for m in re.finditer(r"^GB_RESULT\s+(\{.*)$", text, re.M):
        import json
        try:
            raw = json.loads(m.group(1))
        except Exception:
            continue
        if raw.get("kind") == "playtest":
            v.playtest = raw
            v.ok = v.ok and bool(raw.get("ok"))
            for e in raw.get("events") or []:
                if str(e.get("name") or "") == "missing_action":
                    v.errors.append(GodotError(
                        file=raw.get("scene", "scene"),
                        message=f"playtest: steps pressed action '{e.get('action')}', which the "
                                "InputMap does not have"))
            continue
        if raw.get("kind") == "spec":
            v.spec = raw
            # `ok` here is about the *run*, never about a rule: a falsified invariant is a good
            # measurement, and turning it into a failed engine pass would let the harness's exit code
            # disagree with the verdict the ledger binds.
            v.ok = v.ok and bool(raw.get("ok"))
            for w in raw.get("warnings") or []:
                # The harness talking about itself, not the project misbehaving. Severity matters:
                # `no_project_errors` counts engine errors, and "the game reported nothing to GBSpec"
                # is the lane saying it could not measure — falsifying a rule with it would punish a
                # game for the very absence the lane is supposed to *name* (AGENTS.md rule 6).
                v.errors.append(GodotError(file=raw.get("scene", "scene"), severity="warning",
                                           message=f"spec: {w}"))
            continue
        if raw.get("kind") == "perturb":
            v.perturb = raw
            # Same rule as the spec lane: `ok` is about the *run*. A refuted causal claim is a good
            # measurement, and a claim the gauge could not apply is not a bad engine pass — it is an
            # `inconclusive` verdict, and the exit code must not decide which one it was.
            v.ok = v.ok and bool(raw.get("ok"))
            for w in raw.get("warnings") or []:
                v.errors.append(GodotError(file=raw.get("scene", "scene"), severity="warning",
                                           message=f"counterfactual: {w}"))
            continue
        if "has_world_environment" in raw:
            v.env = raw
            v.ok = v.ok and bool(raw.get("ok"))
            for e in raw.get("errors") or []:
                v.errors.append(GodotError(file=raw.get("scene", "scene"),
                                           message=f"lighting: {e}"))
            for m in raw.get("mismatches") or []:
                v.errors.append(GodotError(file=raw.get("scene", "scene"),
                                           message=f"lighting: asked and measured differ — {m}; "
                                                   "re-run with apply, or fix the art bible to say "
                                                   "what you want"))
            continue
        if "tests" in raw:
            t = raw["tests"]
            v.tests = GodotTestTally(total=int(t.get("total", 0)), passed=int(t.get("passed", 0)),
                                     failed=int(t.get("failed", 0)),
                                     failures=list(t.get("failures") or []))
        if isinstance(raw.get("monitors"), dict):
            v.monitors.update({str(k): float(x) for k, x in raw["monitors"].items()
                               if isinstance(x, (int, float))})
        if isinstance(raw.get("frame_ms"), dict):
            v.frame_ms.update({str(k): float(x) for k, x in raw["frame_ms"].items()
                               if isinstance(x, (int, float))})
        # The lint pass reports the file it was loading, which is the only way a broken scene
        # nothing references becomes a file:line the agent can act on instead of an exit code.
        if isinstance(raw.get("lint"), dict):
            v.lint = {k: raw["lint"].get(k) for k in ("checked", "resources", "bad", "missing")
                      if k in raw["lint"]}
            for rep in (raw["lint"].get("reports") or []):
                if not isinstance(rep, dict):
                    continue
                f = str(rep.get("file", ""))
                add(GodotError(file=f if f.startswith(("res://", "user://")) else "res://" + f,
                               line=int(rep.get("line") or 0),
                               message=str(rep.get("message", "resource failed to load"))))
        if isinstance(raw.get("eval"), dict):
            v.eval_value = str(raw["eval"].get("value", ""))[:2000]
            v.eval_type = str(raw["eval"].get("type", ""))
        if isinstance(raw.get("scene"), dict):
            v.scene = dict(raw["scene"])
        if raw.get("note"):
            v.notes.append(str(raw["note"])[:300])

    if not v.errors and not v.crashes:
        # Anything on stderr that looks like an engine ERROR with a res:// path is still a
        # failure even if it did not match the structured shapes.
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("ERROR:") and RES_PATH_RE.search(s):
                add(GodotError(message=s[6:].strip()[:300],
                               file=(RES_PATH_RE.search(s).group(0) if RES_PATH_RE.search(s) else "")))

    if kind in ("test", "harness") and v.tests is None:
        v.ok = False
        v.notes.append("test pass produced no GB_RESULT tally — treat as failure "
                       "(harness never ran, crashed at load, or the wrong --script was used)")
    else:
        v.ok = (exit_code == 0 and not v.errors and not v.crashes
                and (v.tests.green if v.tests is not None else True))
    v.hints = hints_for([e.message for e in v.errors] + [c for c in v.crashes])
    if not v.ok and not v.hints:
        v.hints.append("Open the reported file at the reported line; fix the FIRST error only, "
                       "then re-validate (later errors are usually cascades).")
    return v
