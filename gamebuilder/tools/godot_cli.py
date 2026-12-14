"""`godot_cli` — the primary engine lane (verified working on this aarch64 node).

Godot is the engine that actually runs here: official `linux.arm64` binaries, first-class
`--headless`, no asset database, no licensing service, no GUI. This is the engine lane
official Linux arm64 Editor at all, so this lane carries the autonomous verify loop while
because it is the one that is measured on this box.

Every pass is guarded: memory admission, cgroup/prlimit caps, process-group kill on
timeout, byte-capped log tail, and `$DISPLAY` stripped — the only way an engine window
appears on this box is through `xvfb-run`, which is what the screenshot lane uses.
"""

from __future__ import annotations

import hashlib
import os
import json
import logging
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..caps import Caps
from ..core import artefacts
from ..core import counterfactual as cf
from ..safety.guard import Guard, Tier
from ..safety import gpu
from ..safety.sandbox import WorkspaceJail
from ..safety.watchdog import MemoryWatchdog
from ..util.procs import ExecSpec, execute
from . import godot_project as gp
from .base import ToolResult, ToolSpec, Unavailable
from .godot_log import GodotVerdict, parse, project_error_messages

log = logging.getLogger("gamebuilder.godot")

GODOT_MEM_GIB = 1.5            # observed footprint for an editor-less headless pass
GODOT_CAP_GIB = 8.0
#: An eval pass gets `timeout_s` **plus this grace** before the process group is killed.
#
#: The snippet's own watchdog (`gb_eval.gd`'s `GB_TIMEOUT`) is cooperative: it can only fire
#: between frames, so a snippet that spins (`while true: i += 1`) never yields to it and the only
#: thing that ends the pass is the wall-clock kill in `_run`. The grace is therefore boot + compile
#: + kill, and it is measured, not guessed: an eval boot on this box — engine start, script
#: compile, a scene and a short frame pump — is 0.17 s bare and 0.65-0.9 s with a scene
#: (`tests/test_godot_lane.py::TemplateParseTests` runs dozens of them at that price).
#
#: The constant used to be a flat `+ 20.0`, i.e. ~30× the thing it was slack for, and it was paid
#: while **holding the one GPU seat**: a 4-second ask kept the seat for 24 s and the operator's
#: inference queue waited on a snippet that had already failed. `tests/test_godot_lane.py`
#: pins the wall time of a wedged eval against the budget it was given, so this cannot quietly
#: drift back into an unbounded hold.
EVAL_GRACE_S = 6.0
HARNESS_NAME = "gb_harness.gd"
LINT_NAME = "gb_lint.gd"
SCENE_NAME = "gb_scene.gd"
ENV_NAME = "gb_env.gd"
PLAYTEST_NAME = "gb_playtest.gd"
FEEL_NAME = "gb_feel.gd"
SPEC_RECORDER_NAME = "gb_spec.gd"
#: The name game code calls the recorder by. `gb_spec.gd` is `extends Node` with no `class_name`, so
#: `GBSpec.report(...)` in a game script resolves **only** through this autoload — see
#: `GodotCLI._ensure_spec_recorder`.
SPEC_AUTOLOAD_NAME = "GBSpec"
SPECRUN_NAME = "gb_specrun.gd"
PERTURB_NAME = "gb_perturb.gd"
EVAL_TEMPLATE = "gb_eval.gd"
EVAL_GEN = "gb_eval_gen.gd"
API_TEMPLATE = "gb_api.gd"
API_REQ = "gb_api_req.json"
API_OUT = "gb_api_out.json"
API_MAX_CLASSES = 16
API_CACHE_KEEP = 40
SHOT_NAME = "gb_screenshot.gd"
TEMPLATES = Path(__file__).resolve().parents[1] / "templates" / "godot"

#: A project may keep its own patched copy of one of these — by saying so, in the file itself, on
#: its first lines. The mark is something a *person* writes: a session on a clock is not the
#: authority on the instrument that judges it (the same argument that keeps `arch_author` out of the
#: toolkit, AGENTS.md rule 35). What happened here instead: a reviewer's wrong advice ("add `async`")
#: reached `tools/gb_harness.gd`, the engine's own answer became `Unexpected identifier "async"`, and
#: for the rest of that run the test, boot and screenshot passes all failed on the loop's *own*
#: instrument while every lane in the feed blamed the game.
INSTRUMENT_PATCH_MARK = "gamebuilder: patched instrument"

#: Where a software Vulkan ICD may live, and how to point the loader at it. Probed, never assumed:
#: the box's own device is tried first, and the first candidate that yields a real device wins.
ICD_DIRS = ("/usr/share/vulkan/icd.d", "/etc/vulkan/icd.d")
GL_CANDIDATES = ("lvp_icd.json", "vk_swiftshader_icd.json", "lvp_icd.aarch64.json")
GL_ENV_KEYS = ("VK_DRIVER_FILES", "VK_ICD_FILENAMES")
GL_STAMP = "gl_context.json"
GL_STAMP_MAX_AGE_S = 6 * 3600.0     # a driver update changes the answer; a stale 'yes' must not lie
GL_PROBES_MAX = 3                   # bounded: a probe that walks the whole catalogue is a boot storm


def shipped_instruments() -> frozenset[str]:
    """The file names the *install* owns inside a project.

    Read from the shipped template directory rather than written out again by hand: a template added
    to the install becomes instrument material in the same commit, and there is no second list to
    forget to update (the one-vocabulary rule this repository keeps learning).
    """
    try:
        return frozenset(p.name for p in TEMPLATES.glob("*.gd") if p.is_file())
    except OSError:                                    # a broken install says so where it is used
        return frozenset()


#: What the instruments *write* under the project's own `tools/`: the eval pass regenerates
#: `gb_eval_gen.gd` with the snippet it is about to run, and the api pass writes its answer next to
#: its request. None of these is template material (so `_check_instrument` leaves them alone), and
#: none of them is the author's work either — the reviewer's diff filter and the livelock digest both
#: need to know the difference.
INSTRUMENT_OUTPUTS = frozenset({EVAL_GEN, API_REQ, API_OUT})


def instrument_file_names() -> frozenset[str]:
    """Every file name the harness owns inside a project: the install's templates and its outputs."""
    return shipped_instruments() | INSTRUMENT_OUTPUTS


@dataclass
class _PassCache:
    """A green verify pass, replayable while the project's bytes are unchanged.

    The engine passes are cheap (0.2 s each here) but not free: each one takes the single GPU seat
    away from inference for its duration. An agent that calls `validate` twice with no edit in
    between — which the loop does when it is nervous — should not pay twice, and a cached verdict
    is honest precisely because the *bytes* the engine read are the ones being claimed: same input,
    same output. The log it points at is the real one, still hashed by the evidence ledger.
    """

    fingerprint: str
    ok: bool
    ts: float
    content: str
    data: dict[str, Any]
    verdict: GodotVerdict
    lint_verdict: GodotVerdict | None
    log_path: str


def _caps_version(caps: Any) -> str:
    """The engine version the api cache keys on. Unknown is its own key: a probe that cannot read the
    binary must never make two different builds look like the same question and replay an answer."""
    for name in ("godot_version", "version", "version_of"):
        fn = getattr(caps, name, None)
        if callable(fn):
            try:
                return str(fn() or "unknown")
            except Exception:      # noqa: BLE001 - a blind probe is allowed, a wrong cache key is not
                return "unprobed"
    return "unprobed"


def boot_ok_seen(boot: GodotVerdict) -> bool:
    """Did the boot pass fail *only* because the project has no main scene yet?

    Split out so the rule is one thing in one place: `validate` downgrades that boot to
    *not run* (an unborn project is not a broken one), and anything else — a script that will not
    parse, a scene that will not load — stays the red pass it is.
    """
    blob = " ".join([m.message for m in boot.errors] + list(boot.diagnostics or [])).lower()
    return ("no main scene defined" in blob
            and not any("parse" in (m.message or "").lower() or
                        "script error" in (m.message or "").lower() for m in boot.errors))


class GodotCLI:
    def __init__(self, cfg, caps: Caps, jail: WorkspaceJail, watchdog: MemoryWatchdog,
                 guard: Guard, journal=None):
        self.cfg = cfg
        self.caps = caps
        self.jail = jail
        self.wd = watchdog
        self.guard = guard
        self.journal = journal
        self.passes = 0
        self.fails = 0
        self.last_verdict: GodotVerdict | None = None
        self.last_ok: bool | None = None
        self.last_ts = 0.0
        # "did my last edit actually change anything?" is the question an agent asks every turn, and
        # the answer must come from the engine's own words, not from the model's hope.
        self._last_errors: dict[str, set[tuple]] = {}
        self._cache: _PassCache | None = None
        # Two things the lane must be able to say out loud rather than quietly fix: an instrument
        # file that is not the one the install shipped, and a box that cannot make a GL context.
        self._instrument_notes: list[str] = []
        self._gl: dict[str, Any] | None = None

    # --------------------------------------------------------------- layout
    def project(self) -> Path:
        """Zero-config project resolution: explicit config, else detect, else a new default."""
        raw = self.cfg.godot.project_path
        if raw:
            p = Path(raw).expanduser()
            return p if p.is_absolute() else (self.jail.root / p)
        from ..detect import find_godot_projects
        found = find_godot_projects(self.jail.root)
        if found:
            return found[0]
        return self.jail.root / "GodotProject"

    def binary(self) -> str:
        if not self.caps.have("godot"):
            raise Unavailable("no Godot 4 binary found on this host",
                              hint=self.caps.install_hint("godot") +
                                   " — or set GB_GODOT_BIN=/path/to/Godot_v4.x_linux.arm64")
        return self.caps.get("godot").path

    def artifacts(self) -> Path:
        d = self.cfg.paths.artifacts_dir / "godot"
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ---------------------------------------------------------------- new
    #: The controls a project gets when nobody said what the game is. A design's own action names
    #: belong here (rule 1: an action the engine could not map is refused at design time, so the
    #: bootstrap should be able to make the ones it promised).
    DEFAULT_INPUT_ACTIONS = ("move_left", "move_right", "move_up", "move_down", "action_a", "pause")
    #: ...and what those defaults are *bound to*. A declared action with an empty `events` list is
    #: not a control: it parses, it counts, and `is_action_just_pressed` is false forever. The
    #: scaffold used to write six of them and call the project ready, and the audit called it
    #: `input actions: 6` — the same lie the scanner now catches (rule 30's control, one lane over).
    DEFAULT_INPUT_KEYS = {
        "move_left": ("left", "a"), "move_right": ("right", "d"),
        "move_up": ("up", "w"), "move_down": ("down", "s"),
        "action_a": ("space", "enter"), "pause": ("escape", "p"),
        "jump": ("space",), "fire": ("space",), "restart": ("r",),
        "left": ("left", "a"), "right": ("right", "d"), "up": ("up", "w"),
        "down": ("down", "s"),
    }
    #: The project's own icon. `config/icon` used to be written without the file, which put
    #: `missing-icon` into every audit of every run ever bootstrapped here.
    ICON_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" '
                'viewBox="0 0 128 128"><rect width="128" height="128" fill="#101018"/>'
                '<rect x="24" y="24" width="80" height="80" fill="#24e0a1"/></svg>\n')

    def scaffold_project(self, name: str = "Game", renderer: str = "mobile",
                         main_scene: str = "res://scenes/main.tscn",
                         actions: "list[str] | None" = None) -> ToolResult:
        """Write a minimal Godot 4 project the validator accepts — **and nothing it would fail on**.

        Two defects used to be manufactured here and then reported by the auditor for the rest of
        the run (`Workspace/snake_03122026`, present on all six audits): `application/run/main_scene`
        pointing at a `scenes/main.tscn` nothing had ever written, and `config/icon` pointing at an
        `icon.svg` nothing had written either. The first one is the blocker the pre-QA gate named on
        every single feature all night and never staffed, and the feature that would have fixed it
        was never run, because the run stopped after two. A bootstrap may not invent the defect its
        own instrument then reports (AGENTS.md rule 8, one level down).
        """
        from ..safety.sandbox import SafetyViolation
        try:
            proj = self.project()
        except (SafetyViolation, ValueError) as e:
            return ToolResult(False, error=str(e), kind="sandbox")
        if proj.is_relative_to(self.jail.root):
            target = proj.relative_to(self.jail.root)
        else:
            target = proj
        try:
            proj = self.jail.check_write(target)
        except SafetyViolation as e:
            return ToolResult(False, error=str(e), kind="sandbox")
        created: list[str] = []
        for rel in ("scenes", "scripts", "assets", "shaders", "tests", "addons"):
            d = proj / rel
            if not d.is_dir():
                d.mkdir(parents=True, exist_ok=True)
                created.append(rel + "/")
        #: what the caller has to do that this tool deliberately did not fake
        todo: list[str] = []
        #: facts about the bootstrap that the author may check the tool's own claim against
        info: dict[str, Any] = {}
        want = [str(a).strip() for a in (actions if actions is not None
                                         else self.DEFAULT_INPUT_ACTIONS)
                if str(a).strip()]
        pg = proj / "project.godot"
        if not pg.is_file():
            scene_rel = str(main_scene or "").replace("res://", "", 1).lstrip("/")
            # The scene is written by `godot_cli_scene`, not here: a hand-written `.tscn` is where
            # agents fail silently (AGENTS.md), and a `main_scene` pointing at nothing is a project
            # that boots to black while every call reports success.
            have_scene = bool(scene_rel) and (proj / scene_rel).is_file()
            if not have_scene:
                todo.append(f'no main scene yet: author {main_scene} with godot_cli_scene, then '
                            f'godot_cli_project_setting(key="application/run/main_scene", '
                            f'value="{main_scene}")')
            pg.write_text(
                "; Engine configuration file.\n"
                "; Generated by gamebuilder — edit via godot_cli or the Editor, not by hand.\n"
                "config_version=5\n\n"
                "[application]\n\n"
                f'config/name="{name}"\n'
                + (f'run/main_scene="{main_scene}"\n' if have_scene else "")
                + 'config/features=PackedStringArray("4.7", "GL Compatibility")\n'
                  'config/icon="res://icon.svg"\n\n'
                "[display]\n\n"
                'window/size/viewport_width=1280\n'
                'window/size/viewport_height=720\n\n'
                "[rendering]\n\n"
                f'renderer/rendering_method="{ "gl_compatibility" if renderer != "forward" else "forward_plus"}"\n'
                'renderer/rendering_method.mobile="gl_compatibility"\n\n'
                "[input]\n\n"
                + "\n".join(
                    f'{k}={{\n"deadzone": 0.5,\n"events": []\n}}' for k in want)
                + "\n", encoding="utf-8")
            # Bind what we can name, through the lane that writes input bindings (so the engine
            # reads the same bytes `godot_cli_input_map` would have written). An action whose name
            # says nothing stays unbound and is named in `todo` below — the scaffold may invent a
            # starting point, not a control scheme nobody asked for.
            for k in want:
                keys = self.DEFAULT_INPUT_KEYS.get(k.lower())
                if not keys:
                    continue
                try:
                    events = [gp.input_event_key_text(code)
                              for code in (gp.key_constant(key) for key in keys) if code is not None]
                    if not events:
                        continue
                    pg.write_text(
                        gp.bind_input_text(pg.read_text(encoding="utf-8"), k, events)[0],
                        encoding="utf-8")
                except Exception as exc:                            # noqa: BLE001 - a scaffold still
                    log.debug("input bind failed for %s: %s", k, exc)  # works with unbound actions
            created.append("project.godot")
            # **Believed through its bytes, not through our own bookkeeping.** This line used to be
            # `if want: todo.append(f"{len(want)} input action(s) are declared with no keys yet")`
            # — unconditional, so a scaffold that had just bound every one of them told the author,
            # the auditor and the operator that five actions were deaf. On the 2026-12-04 run the
            # engineer believed it and spent `godot_cli_project_setting` (which answered *"action
            # 'move_up' already had those bindings"*) plus two `godot_cli_inspect` calls proving the
            # tool wrong — minutes of a 700 s session, on a defect that did not exist. AGENTS rule 8:
            # a read may not manufacture its subject; here the *bootstrap* was inventing the very
            # defect (`input-actions-unbound`) its own auditor was written to report.
            #
            # So the claim comes from the offline scan of the file as written — the same instrument
            # that later grades the project — and an action that really is deaf is named, not counted.
            unbound: list[str] = []
            scanned = True
            try:
                bound = gp.scan_project(proj).input_actions or {}
                unbound = [k for k in want if not list(bound.get(k) or [])]
            except Exception as exc:                                # noqa: BLE001 - absence is unknown
                log.debug("the scaffold could not re-read its own input map: %s", exc)
                scanned = False
                unbound = list(want)      # unknown, so nothing is claimed as bound
            info["input_actions"] = len(want)
            info["input_bound"] = (len(want) - len(unbound)) if scanned else None
            if unbound:
                todo.append((f"{len(unbound)} of {len(want)} input action(s) still have no keys — "
                             if scanned else
                             f"the scaffold could not confirm any of the {len(want)} action(s) "
                             "it declared as bindable — ")
                            + ", ".join(f"{k!r}" for k in unbound[:8])
                            + (f" (+{len(unbound) - 8} more)" if len(unbound) > 8 else "")
                            + ': bind them with godot_cli_input_map(action="…", keys=[…]) — an '
                              "unmapped action hears nothing, so `is_action_just_pressed` is a "
                              "promise that cannot be kept")
        icon = proj / "icon.svg"
        if not icon.is_file():
            # Not a placeholder to be believed — a real file so the project is valid, and the
            # artist lane replaces it when the look target asks for one.
            icon.write_text(self.ICON_SVG, encoding="utf-8")
            created.append("icon.svg")
        # The fact recorder goes in with the rest of the bootstrap, not "later, when a lane needs
        # it": the production plan, the module contract and the model card all order the author to
        # "report it from the game loop with `GBSpec.report`", and that identifier only exists once
        # the recorder is on disk *and* registered as the autoload. A bootstrap that ships the
        # instruction without the door is how a whole run reads rules as unevidenced.
        try:
            recorder = self._ensure_spec_recorder()
        except Exception as exc:                                    # noqa: BLE001 - a scaffold still
            log.debug("recorder install failed: %s", exc)            # builds without it
            todo.append(f"the fact recorder could not be installed ({type(exc).__name__}) — "
                        f"rules about the game's own values stay unevidenced until "
                        f"tools/{SPEC_RECORDER_NAME} exists with a {SPEC_AUTOLOAD_NAME} autoload")
        else:
            if recorder:
                created.append(f"{recorder} (+ autoload {SPEC_AUTOLOAD_NAME})")
            else:
                todo.append(f"tools/{SPEC_RECORDER_NAME} is missing from the install — the rule lane "
                            f"has nothing to read until it is restored (reinstall gamebuilder)")
        if self.journal:
            self.journal.note_file_op("write", f"{self.jail.rel(proj)}/project.godot")
        return ToolResult(True, content=f"godot project at {self.jail.rel(proj)}\n"
                                        f"created: {', '.join(created) or '(all present)'}"
                                        + ("\n" + "\n".join(todo) if todo else ""),
                          data={"project": str(proj), "created": created, "todo": todo, **info})

    def _ensure_imported(self) -> None:
        """Make the engine able to see this project's `class_name`s before any pass that needs them.

        No import cache means every `class_name` (e.g. GB, or the project's own Score) is an
        unknown identifier and every script "fails to parse" — a wall of phantom errors in files
        that are not the problem. The subtler case is the one that used to cost a debugging cycle
        per occurrence: a cache that exists but predates a *newly added* class_name. Checking the
        cache's contents against the declared names is an offline read, so it is cheap to always
        do and it makes `godot_cli_eval "Score.new()"` work the first time.
        """
        proj = self.project()
        if not (proj / "project.godot").is_file():
            return
        if not (proj / ".godot").is_dir():
            self.import_assets()
            return
        # The other half of the same failure: a cache that predates a *new asset* — a texture, a
        # model, an audio clip — loads as `No loader found for resource`, and the author is told
        # their file is broken when what is missing is an import pass. Offline check, so it is
        # cheap enough to always do, exactly like the class_name check below.
        if gp.importable_assets(proj, limit=200):
            self.import_assets()
            return
        cache = proj / ".godot" / "global_script_class_cache.cfg"
        known = cache.read_text(encoding="utf-8", errors="replace") if cache.is_file() else ""
        for f in proj.rglob("*.gd"):
            if any(part in gp.SKIP_DIRS for part in f.relative_to(proj).parts):
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for m in gp.CLASS_NAME_RE.finditer(text):
                if m.group(1) not in known:
                    self.import_assets()
                    return

    # ------------------------------------------------------------- instruments
    def instrument_notes(self) -> list[str]:
        """What the lane had to fix about its own instrument files, in the words it said."""
        return list(self._instrument_notes)

    def _note_instrument(self, text: str) -> None:
        self._instrument_notes.append(text[:300])
        if len(self._instrument_notes) > 8:
            self._instrument_notes[:] = self._instrument_notes[-8:]

    def _check_instrument(self, target: Path, src: Path) -> None:
        """Believe the copy on disk only after comparing it with the bytes the install shipped.

        A harness that is *valid but stale* is the nasty case (the same lesson the `.godot` class
        cache taught): it looks like a broken project, not like a broken gauge. `_ensure_script` used
        to copy "unless it is already there", so once a project had a `tools/gb_harness.gd` nothing
        ever looked at it again. In `Workspace/snake_03122026` an authoring session applied a
        reviewer's invented advice (`add async`) to that file; GDScript 4 has no `async` keyword, the
        parse error killed the harness, and test/boot/screenshot stayed red for the rest of the run —
        with the loop blaming the game, because the instrument was never re-read.
        """
        if target == src or not src.is_file() or not target.is_file():
            return
        try:
            disk = target.read_bytes()
            shipped = src.read_bytes()
        except OSError:
            return
        if disk == shipped:
            return
        rel = self.jail.rel(target) if target.is_relative_to(self.jail.root) else str(target)
        if INSTRUMENT_PATCH_MARK in disk[:600].decode("utf-8", "replace"):
            self._note_instrument(f"{rel} keeps a marked local patch ({src.name} shipped bytes not "
                                  f"applied) — a person wrote that mark, so it stays")
            return
        try:
            shutil.copy2(src, target)
        except OSError as exc:                        # a lane that cannot repair still runs
            self._note_instrument(f"{rel} differs from the shipped {src.name} and could not be "
                                  f"restored ({exc.__class__.__name__})")
            return
        self._note_instrument(f"{rel} was not the shipped {src.name}; restored from the install "
                              f"before this pass — the loop may not patch the instrument it is "
                              f"judged with (write `{INSTRUMENT_PATCH_MARK}` in the file to keep a "
                              f"deliberate local patch)")

    def _ensure_script(self, filename: str) -> str:
        """Drop one of our in-engine scripts into the project, believing it only after a compare."""
        target = self.project() / "tools" / filename
        if target.is_file():
            self._check_instrument(target, TEMPLATES / filename)
            return str(target.relative_to(self.project()))
        src = TEMPLATES / filename
        if not src.is_file():
            raise Unavailable(f"harness template missing from the install: {src}",
                              hint="reinstall gamebuilder, or recreate tools/" + filename)
        (self.project() / "tools").mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        assert_file = self.project() / "gb_assert.gd"
        if assert_file.is_file():
            self._check_instrument(assert_file, TEMPLATES / "gb_assert.gd")
        elif (TEMPLATES / "gb_assert.gd").is_file():
            shutil.copy2(TEMPLATES / "gb_assert.gd", assert_file)
        return str(target.relative_to(self.project()))

    def _ensure_harness(self, proj: Path) -> str:
        # Deliberately not "if it exists, done": the file existing is exactly the case that has to
        # be compared. `_ensure_script` owns that decision for every instrument in the install.
        return self._ensure_script(HARNESS_NAME)

    def _ensure_spec_recorder(self) -> str:
        """Install the fact recorder **and** make its name resolve from game code. `(recorder path)`,
        or "" when the template is missing from the install.

        Copying `gb_spec.gd` in was never enough on its own. The recorder is `extends Node` with no
        `class_name`, so the only way a game script can say `GBSpec.report("score", _score)` is
        through the **autoload singleton** — and GDScript resolves that identifier at *parse* time.
        Measured against the 4.7.2 arm64 binary: a script whose only line of interest is
        `GBSpec.report("score", 0)` fails
        `Parse Error: Identifier "GBSpec" not declared in the current scope`, so every rule the
        design states lands `unevidenced` forever, the `rules-measured` gate can never be satisfied,
        and the author is stuck: `tools/gb_spec.gd` is the install's instrument (writing it is
        refused), so the loop's own instruction — "report it from the game loop with `GBSpec.report`"
        — named a door no session could open. (`Workspace/snake_03122026`, 2026-12-04: the engineer
        asked `godot_cli_eval`, `godot_cli_api` and `fs_find` about GBSpec, got "no" three times, and
        spent its whole 700 s budget without writing a file.)

        Registering the autoload is idempotent, and a project that already ships its own `GBSpec` is
        left alone — the loop may install a missing gauge, it may not replace someone's recorder.
        """
        try:
            rel = self._ensure_script(SPEC_RECORDER_NAME)
        except Unavailable:
            return ""
        proj = self.project()
        pg = proj / "project.godot"
        if not pg.is_file():
            return rel
        try:
            existing = gp.scan_project(proj).autoloads
        except Exception:                                        # noqa: BLE001 - unknown, not absent
            return rel
        if SPEC_AUTOLOAD_NAME in existing:
            return rel
        try:
            text, msg = gp.set_setting_text(pg.read_text(encoding="utf-8"),
                                            f"autoload/{SPEC_AUTOLOAD_NAME}",
                                            f'"*res://{rel}"')
        except Exception as exc:                                 # noqa: BLE001 - a scaffold still works
            log.debug("could not register the %s autoload: %s", SPEC_AUTOLOAD_NAME, exc)
            return rel
        if "already set" not in msg:
            pg.write_text(text, encoding="utf-8")
            self._note_instrument(f"registered autoload {SPEC_AUTOLOAD_NAME} = res://{rel}: the "
                                  "recorder's name only resolves from game code through the "
                                  "autoload, and the rule lane reads what the game reports")
        return rel

    # ------------------------------------------------------------- pre-flight
    def _resolved_scene(self, scene: str = "") -> str:
        """The scene this project would run, as a `res://` path — or "" when nothing declares one.

        One definition, read offline through the scanner. Four passes used to derive it with their own
        `re.search` for `main_scene=…` over `project.godot`, and a regex cannot tell
        `run/main_scene` from any other section's `main_scene`, nor tell a value from a comment — so the
        box could boot a scene the engine itself would never have loaded.
        """
        want = str(scene or "").strip().strip('"')
        if not want:
            try:
                want = str(getattr(gp.scan_project(self.project()), "main_scene", "") or "").strip()
            except Exception:                                        # noqa: BLE001 - unknown, not absent
                log.debug("the offline scan could not read the project's main scene", exc_info=True)
                return ""
        if not want:
            return ""
        if not want.startswith(("res://", "user://")):
            want = "res://" + want.lstrip("/")
        return want

    #: Which heavy passes need a scene that can actually be *run* before they can say anything.
    #: Each of these takes the one GPU seat; each used to take it to hear the engine say what an
    #: offline read of `project.godot` already knew.
    def _preflight_scene(self, scene: str = "", *, tool: str = "this pass") -> ToolResult | None:
        """Refuse a scene-dependent boot that cannot run, and name the file to make.

        The evidence is three wasted boots in `Workspace/snake_03122026`: `godot_cli_smoke` exited 1
        with `Can't run project: no main scene defined in the project`, `godot_cli_screenshot` exited 2
        with `Cannot open file 'res://scenes/main.tscn'`, and the lighting read-back answered *"no scene
        to look at"* — all on the first feature of a project whose bootstrap had written no scene (rule
        40's half of this). Each one held the seat, each came back as a red **game** verdict when the
        missing thing was a file the loop had never written, and QA's session spent its rounds
        re-asking. The cheapest oracle goes first: the scanner reads `application/run/main_scene` and
        `stat()`s the target offline, so the refusal is free and the boot is not taken.

        This refuses two states and no others: *nothing declared*, and *declared but not on disk*. A
        scan that cannot be read is **unknown**, and unknown never refuses — the boot proceeds and the
        engine, not this check, answers (rule 22's absence-is-not-absence, applied to the box's own
        instrument).
        """
        proj = self.project()
        want = str(scene or "").strip()
        known = bool(want)
        if not want:
            want = self._resolved_scene()
        if not want:
            if not known and self._scan_readable():
                return ToolResult(
                    False,
                    error=(f"{tool} boots the game, and this project declares no main scene "
                           f"(`application/run/main_scene` is empty) — there is nothing to run"),
                    kind="no-main-scene",
                    hint="write the scene first: godot_cli_scene authors a .tscn the engine can load, "
                         "then godot_cli_project_setting(key=\"application/run/main_scene\", "
                         "value=\"res://scenes/main.tscn\") registers it — or pass a scene that exists "
                         "(scene=\"res://…\"), which `godot_cli_inspect` will list")
            return None
        target = gp.res_to_path(proj, want)
        # The jail first, always: `res://../../etc/passwd` is an escape, and answering it with a file
        # probe would make this refusal an existence oracle over the host (`tests/test_lighting_lane.py`
        # keeps that pair). The jail resolves before it answers — `is_relative_to` does not.
        if not self.jail.contains(target):
            return ToolResult(False,
                              error=f"{want} resolves outside the project ({self.jail.rel(target)})",
                              kind="sandbox",
                              hint="name a scene inside the project — `godot_cli_inspect` lists the "
                                   "scenes and scripts the project really has")
        if not target.is_file():
            return ToolResult(
                False,
                error=(f"{tool} would run {want}, and that file is not on disk "
                       f"({self.jail.rel(target)})"),
                kind="scene-missing",
                hint=f"create it with godot_cli_scene, or fix `application/run/main_scene` "
                     f"(godot_cli_project_setting) to name a scene that exists — "
                     f"`godot_cli_inspect` reports the scenes and scripts the project really has")
        return None

    def _scan_readable(self) -> bool:
        """Did the offline scan actually answer? An instrument that could not read the project may not
        refuse on its behalf — unknown is not absence."""
        try:
            gp.scan_project(self.project())
            return True
        except Exception:                                            # noqa: BLE001
            return False

    # ------------------------------------------------------------- diagnostics
    #: The engine's own words when game code reached for the fact recorder and the name was not
    #: there. GDScript says it this way, and this is the only failure in the lane where the author
    #: is *forbidden* to write the missing file themselves.
    _UNDECLARED_RECORDER = re.compile(
        r"\bIdentifier\b.{0,40}\b" + SPEC_AUTOLOAD_NAME + r"\b", re.I | re.S)

    def _recorder_notes(self, v: GodotVerdict) -> list[str]:
        """Name the door when a script failed on an undeclared `GBSpec`.

        Without this line the author has no way out, and this run proved it: writing
        `tools/gb_spec.gd` is refused (it is the install's instrument — `Agent._instrument_gate`),
        `godot_cli_api` answers "no such class" (correctly — it is a Node, not a ClassDB class),
        `godot_cli_inspect` says `autoloads=0`. Three true answers with no instruction between them is
        how one engineer session spent its whole 700 s budget and wrote no file. The hint is the door,
        and it names **both** halves of the fix: install the recorder, and reach it the one way that
        compiles under `--script` (`core/counterfactual.py`'s `RECORDER_IDIOM`).
        """
        text = "\n".join(str(getattr(e, "message", "") or "") for e in (v.errors or []))
        if not text or not self._UNDECLARED_RECORDER.search(text):
            return []
        return [f"{SPEC_AUTOLOAD_NAME} is the game's fact recorder — the file the rule lane reads — "
                f"and two separate things make it missing here, so check both. "
                f"(1) it is not in the project: it is the install's instrument at "
                f"tools/{SPEC_RECORDER_NAME}, so ask for it — godot_cli_new_project installs it and "
                f"registers the {SPEC_AUTOLOAD_NAME} autoload (do not write it yourself: the "
                f"instrument gate refuses that). (2) reach it the only way that compiles here: "
                f"{cf.RECORDER_IDIOM}. Keep the reporting call either way: a rule the game "
                f"never reports is `unevidenced`, never passed"]

    def _delta(self, kind: str, v: GodotVerdict) -> list[str]:
        """Compare this pass's errors with the last one of the same kind.

        The single most useful sentence for an agent mid-fix is "the edit fixed 3 of the 4 errors
        and added 1" — it is what tells a good-faith iterate from a thrash, and it is what the
        circuit breaker's fingerprint alone cannot say. Derived from the parsed verdict, so it
        cannot drift from what the engine actually printed.
        """
        keys = {(e.file, e.line, e.message[:80]) for e in v.errors}
        prev = self._last_errors.get(kind, set())
        out: list[str] = []
        out.extend(self._recorder_notes(v))
        if prev:
            fixed = len(prev - keys)
            new = len(keys - prev)
            same = len(prev & keys)
            if fixed or new or same:
                out.append(f"vs last {kind} pass: {fixed} fixed, {new} new, {same} unchanged")
        self._last_errors[kind] = keys
        return out

    def scan(self) -> gp.ProjectScan:
        """The offline structural read — no engine, no GPU seat, no tokens."""
        return gp.scan_project(self.project())

    # ------------------------------------------------------------- plumbing
    def _run(self, argv: list[str], timeout: float, kind: str, stem: str,
             cwd: Path | None = None, need: float = GODOT_MEM_GIB,
             use_xvfb: bool = False, env: dict[str, str] | None = None) -> GodotVerdict:
        self.guard.require(self.guard.check_godot(argv))
        gl = bool(use_xvfb and self.caps.have("xvfb"))
        if gl:
            # A box that cannot make a GL context does not learn anything new from being booted at
            # it every feature. The probe is believed because it watched the engine's own banner.
            dead = self._gl_dead_reason()
            if dead:
                return GodotVerdict(kind=kind, exit_code=-1, ok=False, render_problem=True,
                                    crashes=[f"no GL context available: {dead}"],
                                    notes=[f"cached in {GL_STAMP} per binary; delete that file to "
                                           f"re-probe after changing the driver "
                                           f"(GB_GODOT_BIN, or the driver itself)"])
        full: list[str] = []
        if gl:
            full += [self.cfg.godot.xvfb_path or "xvfb-run", "-a",
                     "--server-args=-screen 0 1280x720x24"]
            cached = self._gl_env()
            if cached:
                # The ICD that was *measured* to work on this box — as a fallback, never an override.
                # `procs` builds the child env from `os.environ` and lets `spec.env` win, so an
                # unconditional merge here let our own probe's answer stomp a `VK_DRIVER_FILES` the
                # operator exported (or that a caller named for this one pass): the box would go on
                # using the software rasteriser after somebody plugged in a real device and said so.
                # Precedence, same shape as rule 7: this call's explicit env > the operator's own
                # environment > what the probe measured > nothing.
                named = set(env or {}) | {k for k in GL_ENV_KEYS if os.environ.get(k)}
                env = {**{k: v for k, v in cached.items() if k not in named}, **(env or {})}
        full += argv
        v = self._exec(full, timeout, cwd or self.jail.root, need, kind, stem, env)
        if gl and v.render_problem:
            v = self._gl_fallback(full, timeout, kind, stem, cwd, need, env, v)
        for note in self._drain_instrument_notes():
            if note not in v.notes:
                v.notes.insert(0, note)
        return v

    def _drain_instrument_notes(self) -> list[str]:
        out, self._instrument_notes = list(self._instrument_notes), []
        return out

    # ------------------------------------------------------------------ GL lane
    def _binary_key(self) -> str:
        try:
            b = Path(self.binary()).resolve()
            st = b.stat()
            return f"{b}:{st.st_size}:{st.st_mtime_ns}"
        except Exception:                                       # noqa: BLE001 - a blind probe is
            return "unknown"                                    # allowed to be blind, not fatal

    def _icd_candidates(self) -> list[str]:
        out: list[str] = []
        for d in ICD_DIRS:
            for name in GL_CANDIDATES:
                p = Path(d) / name
                if p.is_file() and str(p) not in out:
                    out.append(str(p))
        return out[:GL_PROBES_MAX]

    def _gl_key(self) -> str:
        """Everything the answer depends on: the binary, the ICD files, and the operator's own env.

        A capability memo keyed on less than this is the bug AGENTS.md already records twice — a
        green answer replayed after the thing it actually depended on changed underneath it.
        """
        import os
        parts = [self._binary_key()]
        for p in self._icd_candidates():
            try:
                st = Path(p).stat()
                parts.append(f"{p}:{st.st_size}:{st.st_mtime_ns}")
            except OSError:
                parts.append(p)
        parts.append("env:" + ",".join(f"{k}={os.environ.get(k, '')}" for k in GL_ENV_KEYS))
        return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]

    def _gl_state(self) -> dict[str, Any] | None:
        if self._gl is not None:
            return self._gl
        p = self._gl_stamp_path()
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict) or raw.get("key") != self._gl_key():
            return None                                  # different binary / ICDs: not our answer
        if time.time() - float(raw.get("ts", 0) or 0) > GL_STAMP_MAX_AGE_S:
            return None                                  # a driver update may have fixed or broken it
        # The answer is a *path*, and paths go away. A stamp naming a deleted ICD must not be
        # replayed: the child then inherits `VK_DRIVER_FILES=/somewhere/gone.json`, the Vulkan
        # loader finds no device at all, and every pass dies with `Couldn't create Vulkan device`
        # while the stamp insists the box has GL. That is the confident-green shape again — and a
        # test that handed this lane a temporary ICD found it, which is what tests are for.
        for key, value in ((raw.get("env") or {}) if isinstance(raw.get("env"), dict) else {}).items():
            if str(value).startswith("/") and not Path(str(value)).is_file():
                log.debug("gl stamp names a vanished %s=%s — re-probing", key, value)
                return None
        self._gl = raw
        return raw

    def _gl_stamp_path(self) -> Path:
        return self.artifacts().parent / "caps" / GL_STAMP

    def _gl_write(self, env: dict[str, str], device: str = "", dead: str = "") -> None:
        state = {"key": self._gl_key(), "ts": time.time(), "env": env, "device": device,
                 "dead": dead, "binary": self._binary_key()}
        self._gl = state
        p = self._gl_stamp_path()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
            tmp.replace(p)
        except OSError as exc:                            # a stamp that cannot be written is a
            log.debug("gl stamp not written: %s", exc)     # re-probe next time, never a failure

    def _gl_dead_reason(self) -> str:
        st = self._gl_state()
        return str((st or {}).get("dead") or "")

    def _gl_env(self) -> dict[str, str]:
        st = self._gl_state()
        return dict((st or {}).get("env") or {})

    def _gl_fallback(self, full: list[str], timeout: float, kind: str, stem: str,
                     cwd: Path | None, need: float, env: dict[str, str] | None,
                     first: GodotVerdict) -> GodotVerdict:
        """The box's own Vulkan device failed: try the software ICDs, once, and remember the answer.

        Measured on this node: the NVIDIA ICD cannot create a device for a headless Xvfb session
        (`Couldn't create Vulkan device (VkResult error -3)`, then every display driver fails), while
        the Mesa lavapipe ICD comes up as `Vulkan 1.4.318 - Forward+ - Using Device #0: llvmpipe`
        and the screenshot harness writes a real PNG. The lane used to pay that dead boot every
        single feature and never learn.
        """
        base = self._gl_env()
        for icd in self._icd_candidates():
            if icd in base.values():
                continue                                  # already the answer we are using
            tried = dict(env or {})
            tried.update({k: icd for k in GL_ENV_KEYS})
            v = self._exec(full, timeout, cwd or self.jail.root, need, kind, f"{stem}-gl", tried)
            if not v.render_problem:
                device = self._banner_device(v)
                self._gl_write({k: icd for k in GL_ENV_KEYS}, device=device)
                v.notes.insert(0, f"GL context found with the software ICD {Path(icd).name} "
                                  f"({Path(icd)}); cached for this binary")
                return v
        self._gl_write({}, dead="the box's own Vulkan device and "
                               f"{len(self._icd_candidates())} software ICD(s) all failed to start a "
                               f"rendering device")
        first.notes.append("no GL context on this box: the vendor device and every software ICD "
                           "failed. Frames cannot be captured until a driver works — this is a host "
                           "gap (see TODO.md), not a bug in the scene")
        return first

    def _banner_device(self, v: GodotVerdict) -> str:
        """The engine's own `Using Device #0: …` banner, for the stamp — the thing that proves the
        pass really had a device rather than merely not complaining about missing one."""
        try:
            text = Path(v.log_path).read_text(encoding="utf-8", errors="replace")[-8000:]
        except (OSError, TypeError, ValueError):
            return ""
        for line in text.splitlines():
            if "Using Device" in line:
                return line.strip()[:200]
        return ""

    def gl_status(self) -> dict[str, Any]:
        """What this box can do about frames, as data — read by the camera lane and `status`."""
        st = self._gl_state()
        if st is None:
            return {"probed": False, "usable": None,
                    "note": "no GL pass has run yet this project, so the box is unprobed, not known-bad"}
        return {"probed": True, "usable": not bool(st.get("dead")), "env": st.get("env") or {},
                "device": st.get("device", ""), "reason": st.get("dead", ""),
                "binary": st.get("binary", "")}

    def _exec(self, full: list[str], timeout: float, cwd: Path, need: float,
              kind: str, stem: str, env: dict[str, str] | None) -> GodotVerdict:
        verdict = self.wd.admission(need, tier="heavy")
        if not verdict.allowed:
            return GodotVerdict(kind=kind, exit_code=-1, ok=False,
                                crashes=[f"refused by memory watchdog: {verdict.reason}"],
                                notes=["AGENTS.md host-safety interlock — not an engine bug"])
        log_dir = self.artifacts() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        # M-GPU: a boot/screenshot pass is device work. Hold the seat for its duration and let
        # inference drain first, rather than both pressing on the one GB10 — the observed failure
        # is a slow completion that times out and reads like a model bug. The seat itself stays on
        # even when quiescence is switched off: two engine passes at once is the thing to prevent.
        seat = gpu.GATE.heavy(
            f"godot:{kind}",
            timeout_s=float(getattr(self.cfg.host, "gpu_wait_s", 45.0)),
            need_quiescence=bool(getattr(self.cfg.host, "gpu_admission", True)))
        with seat as permit:
            if not permit.allowed:
                return GodotVerdict(kind=kind, exit_code=-1, ok=False,
                                    crashes=[f"refused by the GPU gate: {permit.reason}"],
                                    notes=["one GB10: heavy device passes serialise with inference "
                                           "(GB_HOST_GPU_WAIT_S widens the window)"])
            proc = execute(ExecSpec(
                argv=full, cwd=cwd, timeout_s=timeout,
                mem_max_gib=GODOT_CAP_GIB, cpu_quota_pct=800, nice=10, idle_io=True,
                strip_display=True, env=env, log_dir=log_dir, log_stem=stem))
        text = proc.stdout + "\n" + proc.stderr
        v = parse(text, kind=kind, exit_code=proc.exit_code, wall_s=proc.wall_s,
                  command=" ".join(full))
        if proc.timed_out:
            v.ok = False
            v.crashes.append(f"wall-clock timeout after {timeout:.0f}s; process group killed")
        if proc.oom_suspected:
            v.ok = False
            v.crashes.append(f"cgroup OOM kill (cap {GODOT_CAP_GIB:.0f} GiB) — host stayed alive")
        v.log_path = str(proc.stdout_path or "")
        self.passes += 1 if v.ok else 0
        self.fails += 0 if v.ok else 1
        self.last_verdict, self.last_ok, self.last_ts = v, v.ok, time.time()
        return v

    # ----------------------------------------------------------------- api
    def lint_scripts(self) -> ToolResult:
        """Force-load every .gd **and every .tscn/.tres** in the project.

        `--headless --quit` only compiles scripts a loaded scene actually references, so a
        brand-new or unreferenced file can be syntactically broken and the boot pass still
        exits 0. Measured on this host: a deliberately broken scripts/bad.gd produced exit 0
        and no output from --quit, while this pass reported res://scripts/bad.gd:2. The scene
        half is the same blind spot one level up — an unreferenced scene with a missing
        `[ext_resource]` is invisible to `--quit` too, and only fails when something loads it.
        """
        proj = self.project()
        if not (proj / "project.godot").is_file():
            return ToolResult(False, error=f"no project.godot under {self.jail.rel(proj)}",
                              kind="no-project")
        rel = self._ensure_script(LINT_NAME)
        self._ensure_imported()
        argv = [self.binary(), "--headless", "--path", str(proj), "--script", rel]
        v = self._run(argv, self.cfg.godot.validate_timeout_s, "lint", "lint")
        notes = self._delta("lint", v)
        content = v.brief()
        if notes:
            content += "\n" + "\n".join(notes)
        return ToolResult(v.ok, content=content, data={"kind": "lint", "lint": v.lint},
                          kind="godot-lint" if not v.ok else "ok", meta={"verdict": v})

    def validate(self, verbose: bool = True, force: bool = False) -> ToolResult:
        """The full gate: offline scan, force-load every script *and scene*, then boot headless.

        Three passes, each catching what the others cannot. The scan is free (no engine, no GPU
        seat) and names a missing `[ext_resource]` target with file:line. The lint pass asks the
        engine to load everything, including files nothing references. The boot pass catches the
        runtime errors that only appear once the game starts. Reporting any one alone has been
        observed to hide real failures — including a genuinely broken project going green.

        `force=False` lets an unchanged project replay its last verdict instead of taking the GPU
        seat again; the replay says so on its own first line and is never counted as a pass.
        """
        proj = self.project()
        if not (proj / "project.godot").is_file():
            return ToolResult(False, error=f"no project.godot under {self.jail.rel(proj)}",
                              kind="no-project",
                              hint="Call godot_cli_new_project first, or point GB_GODOT_PROJECT at an "
                                   "existing project directory.")
        scan = self.scan()
        fp = self._fingerprint(proj)
        if not force and self._cache is not None and self._cache.fingerprint == fp \
                and self._cache.log_path and Path(self._cache.log_path).is_file():
            age = time.time() - self._cache.ts
            data = dict(self._cache.data)
            data["cached"] = True
            data["cached_age_s"] = round(age, 1)
            return ToolResult(self._cache.ok,
                              content=f"[cached] no engine pass ran: nothing the engine reads has "
                                      f"changed since the {'green' if self._cache.ok else 'red'} "
                                      f"validate {age:.0f}s ago (project {fp}). "
                                      f"Pass force=True to re-run.\n" + self._cache.content,
                              data=data, kind="ok" if self._cache.ok else "godot-validate",
                              meta={"verdict": self._cache.verdict,
                                    "lint_verdict": self._cache.lint_verdict, "scan": scan})

        if not (proj / ".godot").is_dir():
            self.import_assets()

        lint = self.lint_scripts()
        lint_v: GodotVerdict | None = lint.meta.get("verdict")

        argv = [self.binary(), "--headless", "--path", str(proj), "--quit"]
        if verbose:
            argv.append("--verbose")
        boot = self._run(argv, self.cfg.godot.validate_timeout_s, "validate", "validate")

        # An unborn project is not a broken project. Godot exits 1 on `no main scene defined in the
        # project`, and the scaffold deliberately no longer invents a `scenes/main.tscn` it has not
        # written (rule 8) — so the boot pass used to answer "the game is broken" about a project
        # whose first feature *is* building that scene. The lane that cannot boot anything yet reports
        # the boot pass as not-run and says why; lint and the offline scan still decide, and the
        # scan's own `no-main-scene` warning names the call that sets it once the scene exists.
        not_built_yet = (not boot.ok and boot_ok_seen(boot))
        boot_ok = None if not_built_yet else boot.ok
        ok = lint.ok and (boot_ok is None or boot_ok) and scan.ok
        parts: list[str] = []
        if scan.problems:
            parts.append("[project scan]  (offline — no engine pass was needed to find these)")
            for q in (scan.errors() + scan.warnings())[:15]:
                parts.append("  " + q.short())
                if q.hint:
                    parts.append(f"    fix: {q.hint}")
        else:
            parts.append("[project scan]  no structural problems ("
                         + " · ".join(f"{k}={v}" for k, v in scan.counts.items()) + ")")
        if lint_v is not None:
            parts.append("[script+scene coverage]  " + lint_v.brief(max_errors=15))
        parts.append("[boot pass]  " + ("not run: no main scene yet — the game has nothing to boot "
                                        "(build the scene, then "
                                        "godot_cli_project_setting(key=\"application/run/main_scene\", "
                                        "value=\"res://scenes/main.tscn\"))"
                                        if not_built_yet else boot.brief(max_errors=15)))
        parts.extend(self._delta("validate", boot))
        if ok:
            parts.append("All three passes green: every .gd/.tscn/.tres loads and the project boots.")
        else:
            parts.append("Fix the FIRST error, then re-validate — later errors are usually cascades.")
        content = "\n".join(parts)
        res = ToolResult(ok, content=content,
                         data={"kind": "validate", "lint_ok": lint.ok, "boot_ok": boot_ok,
                               "scan_ok": scan.ok, "cached": False,
                               "errors": len(boot.errors) + (len(lint_v.errors) if lint_v else 0)
                                         + len(scan.errors()),
                               "problems": [p.as_dict() for p in scan.errors()[:12]],
                               "log": boot.log_path},
                         kind="godot-validate" if not ok else "ok",
                         hint="" if ok else "Batch every remaining edit, then validate once.",
                         meta={"verdict": boot, "lint_verdict": lint_v, "scan": scan})
        # recomputed *after* the passes: validate() may itself change what the fingerprint covers
        # (it runs an import when .godot is absent), and storing the pre-pass value would mean the
        # next call sees a different project than the one that was actually verified.
        self._cache = _PassCache(fingerprint=self._fingerprint(proj), ok=ok, ts=time.time(),
                                 content=content,
                                 data=dict(res.data), verdict=boot, lint_verdict=lint_v,
                                 log_path=boot.log_path)
        return res

    def _fingerprint(self, proj: Path) -> str:
        h = hashlib.sha256(gp.project_fingerprint(proj).encode())
        h.update(b"imported" if (proj / ".godot").is_dir() else b"never-imported")
        h.update((self.caps.get("godot").version or "?").encode())
        return h.hexdigest()[:12]

    # ------------------------------------------------------------ introspection
    def api_info(self, classes: Any = "", deep: bool = True,
                 timeout_s: float = 45.0) -> ToolResult:
        """Ask this build what it actually has, out of `ClassDB`, instead of trusting a memory of the docs.

        Why the lane needed a second door next to `inspect`: `inspect` reads the **project**, and a tool
        hint had been telling the engineer "`godot_cli_inspect` reports what this build really has" for
        the life of the repo — a rumour. Nothing answered `create_timer`'s arity, `Label`'s enum names or
        whether a method exists on *this* version, so the coder guessed and the box paid in red tests.
        Measured on 4.7.2 arm64: `create_timer` takes 4 args with 3 defaults and returns a **Signal**
        (not a `SceneTreeTimer`) — exactly the kind of fact no model gets right from memory and no
        scraped HTML page states usefully.

        Inherited members come back too (`deep=True`), because half the answer lives on an ancestor and a
        wrapper that trims the surface to a curated whitelist makes the coder *dumber*, which is the one
        regression this tool exists to avoid.

        One engine boot per uncached question, through `_run` — guard, capability probe, jail, watchdog
        admission and the single GPU seat all behind it, exactly as every other engine pass.
        """
        proj = self.project()
        if not (proj / "project.godot").is_file():
            return ToolResult(False, error="no project.godot", kind="no-project",
                              hint="godot_cli_new_project first, or point GB_GODOT_PROJECT at the game")
        if isinstance(classes, str):
            want = [c.strip() for c in classes.replace(";", ",").split(",") if c.strip()]
        else:
            want = [str(c).strip() for c in (classes or []) if str(c).strip()]
        want = [c for c in dict.fromkeys(want) if c]
        if not want:
            return ToolResult(False, error="no classes named",
                              kind="bad-arguments",
                              hint="classes=['CharacterBody2D','Timer'] — name the classes you are about "
                                   "to call into; godot_cli_api is not a search engine over prose")
        if len(want) > API_MAX_CLASSES:
            return ToolResult(False, error=f"{len(want)} classes in one call",
                              kind="bad-arguments",
                              hint=f"ask for at most {API_MAX_CLASSES} per call — each call is one engine "
                                   "boot when uncached; ask the next batch after reading this answer")
        for c in want:
            if "/" in c or c.lower().endswith((".gd", ".tscn", ".tres")):
                return ToolResult(False, error=f"{c!r} is a path, not a class", kind="bad-arguments",
                                  hint="pass the engine class name (SceneTree2D…) for ClassDB, or "
                                       "godot_cli_inspect(target='script', path=…) for your own file")
        binp = self.binary()
        try:
            st = Path(binp).stat()
            ident = f"{Path(binp).resolve()}|{st.st_size}|{st.st_mtime_ns}"
        except OSError:
            ident = str(binp)          # unreadable binary: cache on the name alone, still version-keyed
        cache_dir = self.artifacts() / "api"
        cache_dir.mkdir(parents=True, exist_ok=True)
        # The key is the identity of the thing the answer depends on: this binary's bytes (resolved
        # path + size + mtime_ns — a replaced build moves all three) and the question. The version
        # *probe* is deliberately not in the key: `Caps(spawn_probes=False)` answers lazily, so a probe
        # that filled itself in between calls would re-key the same question and replay a boot, and a
        # blind probe would make two builds look like one question. The version the answer carries is
        # recorded in the payload instead, where a person can read it back.
        key = hashlib.sha1(json.dumps({"b": ident, "c": sorted(want), "d": bool(deep)},
                                      sort_keys=True).encode("utf-8")).hexdigest()[:20]
        cached = cache_dir / f"{key}.json"
        if cached.is_file():
            try:
                payload = json.loads(cached.read_text(encoding="utf-8"))
                if payload.get("ok"):
                    return self._api_result(payload, cached=True)
            except (OSError, ValueError) as exc:
                log.debug("api cache unreadable at %s: %s", cached, exc, exc_info=True)
        req = proj / "tools" / API_REQ
        out = proj / "tools" / API_OUT
        try:
            req.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(TEMPLATES / API_TEMPLATE, req.parent / API_TEMPLATE)
            req.write_text(json.dumps({"classes": want, "deep": bool(deep)}), encoding="utf-8")
            # A stale answer is worse than none: read the previous run's bytes and the coder is told
            # `create_timer` returns a SceneTreeTimer by a build that died an hour ago.
            if out.exists():
                out.unlink()
        except OSError as exc:
            return ToolResult(False, error=f"cannot stage the api pass: {exc}", kind="io",
                              hint="the project's tools/ directory is not writable")
        argv = [binp, "--headless", "--path", str(proj), "--script", f"tools/{API_TEMPLATE}"]
        v = self._run(argv, timeout_s, "api", "api")
        if not out.is_file():
            why = "; ".join(getattr(v, "crashes", []) or []) or f"exit {getattr(v, 'exit_code', '?')}"
            return ToolResult(False, error=f"the api pass produced no answer ({why})",
                              kind="engine",
                              hint="godot_cli_audit for a broken project; the template is "
                                   "tools/gb_api.gd and reports via GB_RESULT")
        try:
            payload = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return ToolResult(False, error=f"the api answer is not readable JSON: {exc}",
                              kind="engine", hint="re-run; if it persists the template printed partial "
                                                  "output — check tools/gb_api_out.json")
        if not payload.get("ok"):
            return ToolResult(False, error=str(payload.get("error") or "api pass refused"),
                              kind="engine", hint="check tools/gb_api_req.json was written for this call")
        payload["cached"] = False
        try:
            cached.write_text(json.dumps(payload), encoding="utf-8")
            self._prune_api_cache(cache_dir)
        except OSError as exc:
            log.debug("api cache not written at %s: %s", cached, exc, exc_info=True)
        return self._api_result(payload, cached=False)

    def _prune_api_cache(self, cache_dir: Path) -> None:
        """Bound the derived cache. Nothing cites these bytes (unlike a capture or an evidence artefact),
        so the oldest goes — but the count is said in the log rather than silently reclaimed."""
        try:
            files = sorted((p for p in cache_dir.glob("*.json") if p.is_file()),
                           key=lambda p: p.stat().st_mtime_ns, reverse=True)
        except OSError:
            return
        for stale in files[API_CACHE_KEEP:]:
            try:
                stale.unlink()
            except OSError:
                pass
        if len(files) > API_CACHE_KEEP:
            log.debug("api cache pruned to %d entries (%d dropped)", API_CACHE_KEEP, len(files) - API_CACHE_KEEP)

    def _api_result(self, payload: dict, cached: bool) -> ToolResult:
        classes = payload.get("classes") or {}
        lines: list[str] = []
        missing: list[str] = []
        for cname, d in classes.items():
            if not isinstance(d, dict) or not d.get("exists"):
                near = ", ".join(str(x) for x in (d or {}).get("suggestions", [])[:6]) if isinstance(d, dict) else ""
                missing.append(cname)
                lines.append(f"{cname}: NOT in this build"
                             + (f" — names it is close to: {near}" if near else
                                " — no such class; check the spelling against ClassDB"))
                continue
            meth = int(d.get("n_methods", 0)) or len(d.get("methods") or {})
            lines.append(
                f"{cname} -> {d.get('inherits')} · {meth} methods · "
                f"{len(d.get('properties') or {})} props · {len(d.get('signals') or {})} signals"
                + (" · inherited included" if d.get("deep", True) else ""))
            for name, m in list((d.get("methods") or {}).items())[:12]:
                args = ", ".join(f"{a.get('name')}: {a.get('type')}" for a in (m.get("args") or []))
                opt = f" (+{m.get('n_defaults')} optional)" if m.get("n_defaults") else ""
                lines.append(f"    {name}({args}) -> {m.get('returns')}" + opt)
            for name, p in list((d.get("properties") or {}).items())[:8]:
                hs = p.get("hint_string")
                lines.append(f"    .{name}: {p.get('type')}" + (f"  [{hs}]" if hs else ""))
        engine = (payload.get("engine") or {}).get("string", "?")
        head = (f"ClassDB of Godot {engine}" + ("  [cached — same binary, same question]" if cached else ""))
        return ToolResult(True, content="\n".join([head] + lines),
                          data={"classes": classes, "engine": engine, "cached": cached,
                                "missing": missing,
                                "asked": sorted(classes.keys())})

    def inspect(self, target: str = "project", path: str = "", limit: int = 60) -> ToolResult:
        """Answer "what is in this project?" with no engine, no GPU seat and no tokens.

        Before this lane an agent asked that question by `fs_read`-ing raw `.tscn` text and
        rebuilding a node tree in its head — slow, token-hungry, and the usual source of "the node
        I just edited is not the node I thought I was editing". `target` picks the view:
        project | scene | scenes | script | scripts | settings | input | refs.
        """
        proj = self.project()
        if not (proj / "project.godot").is_file():
            return ToolResult(False, error=f"no project.godot under {self.jail.rel(proj)}",
                              kind="no-project",
                              hint="godot_cli_new_project creates one, or point GB_GODOT_PROJECT "
                                   "at the directory that has it")
        scan = self.scan()
        t = (target or "project").lower()
        if t == "scene":
            sc = scan.scene_for(path)
            if sc is None and path:
                # The model keeps reaching for the workspace-relative spelling of the project's own
                # scene (`GodotProject/scenes/main.tscn` from a workspace whose project lives in
                # `GodotProject/`) — eight failed calls in one snake_03122026 session. When the
                # literal lookup misses and the path is prefixed with the project's own directory
                # name, retry with the prefix stripped: the scan decides, never a guess.
                prefix = proj.name + "/"
                if str(path).startswith(prefix):
                    sc = scan.scene_for(str(path)[len(prefix):])
            if sc is None:
                known = ", ".join(sorted(scan.scenes)[:12]) or "(none yet)"
                return ToolResult(False, error=f"no scene found for {path!r}", kind="not-found",
                                  hint=f"scenes in this project: {known}")
            lines = [f"scene {sc.rel}  ({len(sc.nodes)} nodes, {len(sc.ext)} external resource(s), "
                     f"{len(sc.connections)} signal connection(s))"]
            lines += sc.tree_lines(limit)
            return ToolResult(True, content="\n".join(lines),
                              data={"target": "scene", "path": sc.rel, "nodes": len(sc.nodes),
                                    "scene": sc.as_dict()})
        if t == "scenes":
            if not scan.scenes:
                return ToolResult(True, content="no .tscn files yet — the game has no scenes; "
                                                "godot_cli_scene(op=create) makes the first one",
                                  data={"target": "scenes", "scenes": []})
            rows = [f"{sc.rel}: {len(sc.nodes)} nodes, {len(sc.ext)} resources"
                    + (", main scene" if sc.res == scan.main_scene else "")
                    + (", unreachable" if sc.rel in scan.unreachable else "")
                    for sc in scan.scenes.values()]
            return ToolResult(True, content="\n".join(rows[:200]),
                              data={"target": "scenes", "scenes": sorted(scan.scenes)})
        if t == "script":
            want = (path or "").strip().lstrip("/")
            info = scan.scripts.get("res://" + want) or scan.scripts.get(want)
            if info is None:
                for s in scan.scripts.values():
                    if s.rel == want or s.rel.endswith("/" + want) or s.class_name == want:
                        info = s
                        break
            if info is None:
                return ToolResult(False, error=f"no script found for {path!r}", kind="not-found",
                                  hint="godot_cli_inspect(target='scripts') lists them")
            return ToolResult(True, content=f"{info.rel}  ({info.lines} lines)\n"
                                            f"  extends {info.extends or '?'}"
                                            + (f"  class_name {info.class_name}"
                                               if info.class_name else "") + "\n"
                                            f"  signals: {', '.join(info.signals) or '-'}\n"
                                            f"  funcs: {', '.join(info.funcs[:40]) or '-'}\n"
                                            f"  loads: {', '.join(info.refs) or '-'}",
                              data={"target": "script", "path": info.rel,
                                    "script": info.as_dict()})
        if t == "scripts":
            rows = [f"{s.rel}: extends {s.extends or '?'}"
                    + (f" class_name {s.class_name}" if s.class_name else "")
                    + (f" ({len(s.funcs)} funcs)" if s.funcs else "")
                    + (", orphan — nothing references it" if s.rel in scan.orphans else "")
                    for s in scan.scripts.values()]
            return ToolResult(True, content="\n".join(rows[:300]) or "(no .gd files)",
                              data={"target": "scripts", "scripts": sorted(scan.scripts)})
        if t in ("settings", "project"):
            body = [f"project: {self.jail.rel(proj)}",
                    f"engine features: {scan.engine_version or '(unspecified)'}",
                    f"main scene: {scan.main_scene or '(NOT SET — a boot pass would run nothing)'}"]
            for k in sorted(scan.settings):
                if k.endswith("config/name") or k.startswith(("display/", "rendering/",
                                                               "physics/", "audio/")):
                    body.append(f"  {k} = {scan.settings[k]}")
            if t == "project":
                body.append(scan.brief())
            return ToolResult(True, content="\n".join(body),
                              data={"target": t, "counts": scan.counts,
                                    "main_scene": scan.main_scene})
        if t == "input":
            if not scan.input_actions:
                return ToolResult(True, content="no input actions defined — nothing is playable "
                                                "until one exists (godot_cli_project_setting "
                                                "op=input_bind)",
                                  data={"target": "input", "actions": {}})
            return ToolResult(True, content="input actions:\n  " + "\n  ".join(
                f"{k}: {', '.join(v) or 'NO EVENTS BOUND'}" for k, v in
                sorted(scan.input_actions.items())),
                              data={"target": "input", "actions": scan.input_actions})
        if t == "refs":
            who = self._referencers(scan, path)
            if not who:
                return ToolResult(True, content=f"nothing in the project references {path}\n"
                                                "  safe to delete or rename: nothing reads it",
                                  data={"target": "refs", "path": path, "referenced_by": []})
            return ToolResult(True, content=f"{len(who)} file(s) reference {path}:\n  "
                                            + "\n  ".join(who[:60]),
                              data={"target": "refs", "path": path, "referenced_by": who[:60]})
        return ToolResult(True, content=scan.brief(),
                          data={"target": "project", "counts": scan.counts,
                                "scenes": sorted(scan.scenes), "main_scene": scan.main_scene,
                                "autoloads": scan.autoloads, "errors": len(scan.errors())})

    def _referencers(self, scan: gp.ProjectScan, path: str) -> list[str]:
        """Who reads this file — the question to ask *before* a rename, not after."""
        target = (path or "").strip()
        if not target:
            return []
        if not target.startswith("res://"):
            target = "res://" + target.lstrip("/")
        out: list[str] = []
        for sc in scan.scenes.values():
            for e in sc.ext:
                if e.path == target:
                    out.append(f"{sc.rel} (ext_resource {e.id!r}, line {e.line})")
        for s in scan.scripts.values():
            if target in s.refs:
                out.append(s.rel)
        for name, p in scan.autoloads.items():
            if p.lstrip("*") == target:
                out.append(f"project.godot [autoload {name}]")
        if scan.main_scene == target:
            out.append("project.godot [run/main_scene]")
        return out

    def audit(self) -> ToolResult:
        """The offline integrity gate: structural problems a boot pass physically cannot see.

        Costs nothing and needs no engine, so it belongs *before* an expensive pass. The case it
        exists for, measured here: `scenes/levels.tscn` referencing a script and a texture that do
        not exist — `$GODOT --headless --quit` exits 0 and prints nothing, because nothing loaded
        that scene. The engine only complains when something finally `load()`s it.
        """
        scan = self.scan()
        if not scan.has_project:
            return ToolResult(False,
                              error=scan.problems[0].message if scan.problems else "no project.godot",
                              kind="no-project", hint="godot_cli_new_project, or GB_GODOT_PROJECT")
        errs, warns = scan.errors(), scan.warnings()
        lines = [f"GODOT AUDIT: {'PASS' if not errs else 'FAIL'}  " +
                 " · ".join(f"{k}={v}" for k, v in sorted(scan.counts.items()))]
        for p in errs[:25]:
            lines.append("  " + p.short())
            if p.hint:
                lines.append(f"    fix: {p.hint}")
        for p in warns[:10]:
            lines.append("  " + p.short())
        if not errs and not warns:
            lines.append("  no structural problems found")
        return ToolResult(not errs, content="\n".join(lines),
                          data={"errors": len(errs), "warnings": len(warns),
                                "problems": [p.as_dict() for p in (errs + warns)[:30]],
                                "counts": scan.counts},
                          kind="godot-audit" if errs else "ok", meta={"scan": scan})


    def import_assets(self, rescan: bool = True) -> ToolResult:
        proj = self.project()
        if not (proj / "project.godot").is_file():
            return ToolResult(False, error=f"no project.godot under {self.jail.rel(proj)}",
                              kind="no-project")
        argv = [self.binary(), "--headless", "--path", str(proj), "--import"]
        if rescan:
            argv.append("--import")                     # idempotent; forces a rescan pass
        v = self._run(argv, self.cfg.godot.import_timeout_s, "import", "import")
        return ToolResult(v.ok, content=v.brief(),
                          data={"kind": "import", "log": v.log_path},
                          kind="godot-import" if not v.ok else "ok", meta={"verdict": v})

    def check_script(self, path: str) -> ToolResult:
        """Fast single-file syntax check (`--check-only`), no project boot."""
        try:
            f = self.jail.check_read(path)
        except Exception as e:
            return ToolResult(False, error=str(e), kind="sandbox")
        if not f.is_file():
            return ToolResult(False, error=f"no such file: {self.jail.rel(f)}", kind="not-found")
        proj = self.project()
        try:
            rel = f.relative_to(proj).as_posix()
        except ValueError:
            return ToolResult(False, error=f"{self.jail.rel(f)} is not inside the godot project "
                                            f"{self.jail.rel(proj)}", kind="out-of-project",
                              hint="Set GB_GODOT_PROJECT or write the file under the project dir.")
        argv = [self.binary(), "--headless", "--path", str(proj), "--check-only",
                "--script", rel]
        v = self._run(argv, 90.0, "check", f"check-{f.stem}")
        # The cheapest door an author uses for one file must still hand over the fix: an undeclared
        # recorder is precisely the failure the author cannot repair by writing the file themselves.
        content = v.brief()
        notes = self._recorder_notes(v)
        if notes:
            content += "\n" + "\n".join(notes)
        return ToolResult(v.ok, content=content, data={"file": rel},
                          kind="godot-check" if not v.ok else "ok", meta={"verdict": v})

    def run_tests(self, suite: str = "", only: str = "", timeout: float | None = None) -> ToolResult:
        """Run `tests/test_*.gd` through the bundled harness; the GB_RESULT tally is the verdict.

        `only` narrows the run to one file or one test name — the difference between a 3-second
        inner loop and a 40-second one while iterating on a single failing assertion. A narrowed
        run is reported as narrowed (in the content and in `data`), because a filtered green is not
        a suite green and the quality bar must be able to tell them apart.
        """
        proj = self.project()
        if not (proj / "project.godot").is_file():
            return ToolResult(False, error=f"no project.godot under {self.jail.rel(proj)}",
                              kind="no-project")
        rel = self._ensure_harness(proj)
        self._ensure_imported()
        budget = float(timeout or self.cfg.godot.test_timeout_s)
        argv = [self.binary(), "--headless", "--path", str(proj), "--script", rel, "--",
                # the in-engine deadline beats the wall-clock kill: a test that loops forever
                # would otherwise sit on the GPU seat for the whole timeout
                f"--deadline={max(5.0, budget - 15.0):.0f}"]
        if suite:
            argv.append(f"--suite={suite}")
        if only:
            argv.append(f"--only={only}")
        v = self._run(argv, budget, "test", "tests")
        t = v.tests
        narrowed = bool(suite or only)
        parts = [v.brief()]
        if narrowed:
            parts.append(f"NOTE: narrowed run (suite={suite or '-'} only={only or '-'}) — this is "
                         f"not the whole suite; run godot_cli_test with no filter before committing")
        parts.extend(self._delta("test", v))
        return ToolResult(v.ok, content="\n".join(parts),
                          data={"kind": "test", "narrowed": narrowed,
                                "tests": None if t is None else {"total": t.total,
                                                                 "passed": t.passed,
                                                                 "failed": t.failed,
                                                                 "failures": t.failures[:12]},
                                # The chip's tally fallback reads these *flat* keys — they are the
                                # shape CHIP_KEYS declares, the shape objective.py and the agent's
                                # own Record read, and the only shape that survives chip_data()'s
                                # whitelist. The nested `tests` dict above is the verdict's own
                                # shape and no chip reads it. Without these, a green pass whose
                                # display cut dropped the mid-line tally rendered
                                # `tests ?/0 (no tally — that is not green)` — the screen and the
                                # verdict disagreeing on the one number that matters (snake_14122026_A:
                                # `total=3 passed=3 failed=0 GREEN` printed `?/0`).
                                "tests_passed": None if t is None else int(t.passed or 0),
                                "tests_failed": None if t is None else int(t.failed or 0)},
                          kind="godot-tests" if not v.ok else "ok",
                          hint="" if v.ok else "Write the failing assertion out of the test and "
                                               "fix the system, not the assertion.",
                          meta={"verdict": v})

    def smoke(self, scene: str = "", frames: int = 120) -> ToolResult:
        """Boot the game headless for N frames — catches runtime crashes a validate pass cannot."""
        proj = self.project()
        refusal = self._preflight_scene(scene, tool="godot_cli_smoke")
        if refusal is not None:
            return refusal
        argv = [self.binary(), "--headless", "--path", str(proj)]
        if scene:
            argv += ["--scene", scene]
        argv += ["--quit-after", str(max(1, int(frames)))]
        v = self._run(argv, self.cfg.godot.smoke_timeout_s, "smoke", "smoke")
        return ToolResult(v.ok, content=v.brief(), data={"frames": frames, "scene": scene},
                          kind="godot-smoke" if not v.ok else "ok", meta={"verdict": v})

    def profile(self, scene: str = "", seconds: float = 3.0, gl: bool = False) -> ToolResult:
        """Sample `Performance` monitors + per-frame times, and assert them against the budget.

        `gl=True` runs the game under Xvfb with a real GL context instead of headless. That is the
        difference between a number and a measurement: a headless main loop has no vsync and no
        renderer, so its "fps" is the speed of an empty while-loop and its draw-call counters read
        0. Perf budgets claimed from a headless pass are decoration.
        """
        proj = self.project()
        if not (proj / "project.godot").is_file():
            return ToolResult(False, error="no project.godot", kind="no-project")
        if gl and not self.caps.have("xvfb"):
            return ToolResult(False, error="gl=True needs a display server but Xvfb is absent",
                              kind="unavailable", hint=self.caps.install_hint("xvfb") +
                                   ", or run the headless pass and treat its numbers as unmeasured")
        rel = self._ensure_harness(proj)
        self._ensure_imported()
        argv = [self.binary(), "--path" if gl else "--headless", "--path", str(proj),
                "--script", rel, "--", "--profile", f"--seconds={seconds}",
                f"--deadline={max(10.0, seconds + self.cfg.godot.smoke_timeout_s - 15.0):.0f}"]
        if scene:
            argv.append(f"--scene={scene}")
        v = self._run(argv, seconds + self.cfg.godot.smoke_timeout_s, "profile", "profile",
                      use_xvfb=gl)
        budget = dict(self.cfg.godot.perf_budget_max)
        breaches: list[str] = []
        # A software rasteriser is a real GL context but not a real GB10: it produces numbers a
        # headless pass cannot, and it produces them ~10x slower than the device. Believing its fps
        # as *the game's* frame rate is the same mistake as believing a headless loop's.
        soft = bool(gl and self._gl_env())
        fps = v.monitors.get("Fps")
        if fps is not None and fps < self.cfg.godot.min_fps:
            breaches.append(f"Fps={fps:.1f} < minimum {self.cfg.godot.min_fps:.0f} "
                            f"({'software rasteriser (llvmpipe): not the frame rate a player sees' if soft else 'real GL run' if gl else 'headless: not a frame-rate measurement'})")
        for k, cap in budget.items():
            val = v.monitors.get(k)
            if val is None and k in ("DrawCalls", "DrawCallsPrimitives"):
                continue                     # absent by design on a headless renderer
            if val is not None and val > cap:
                breaches.append(f"{k}={val:.0f} > budget {cap:.0f}")
        # p95/max are the numbers a player feels; the average is the number a benchmark reports
        p95_cap = budget.get("FrameTimeP95")
        if p95_cap is not None and v.frame_ms.get("p95") is not None \
                and v.frame_ms["p95"] > p95_cap:
            breaches.append(f"frame p95={v.frame_ms['p95']:.1f}ms > budget {p95_cap:.0f}ms "
                            f"(the average hides the hitch that isn't the average)")
        max_cap = budget.get("FrameTimeMax")
        if max_cap is not None and v.frame_ms.get("max") is not None \
                and v.frame_ms["max"] > max_cap:
            breaches.append(f"frame max={v.frame_ms['max']:.1f}ms > budget {max_cap:.0f}ms")
        content = v.brief()
        if soft:
            content += ("\n(software Vulkan ICD in use on this box — the frame exists and is "
                        "renderable, but the fps/draw-call figures are the CPU rasteriser's, not "
                        "the GB10's: treat them as a floor, not as the perf gate's answer)")
        if not gl:
            content += "\n(headless sampling: no vsync, no renderer — fps/draw-calls here are not " \
                       "a frame-rate measurement; pass gl=true for the real frame loop)"
        if breaches:
            content += "\nPERF BUDGET BREACHED:\n  " + "\n".join(breaches)
        return ToolResult(v.ok and not breaches, content=content,
                          data={"monitors": v.monitors, "frame_ms": v.frame_ms,
                                "breaches": breaches, "gl": gl,
                                "fps": v.monitors.get("Fps"),
                                "frame_ms_p95": v.frame_ms.get("p95")},
                          kind="godot-perf" if breaches else ("godot-profile" if not v.ok else "ok"),
                          meta={"verdict": v})

    def screenshot(self, scene: str = "", out: str = ".gamebuilder/frames/last.png",
                   frames: int = 30, width: int = 0, height: int = 0) -> ToolResult:
        """Capture a real frame under Xvfb so the multimodal model can *look at* the game."""
        proj = self.project()
        if not (proj / "project.godot").is_file():
            return ToolResult(False, error="no project.godot", kind="no-project")
        if not self.caps.have("xvfb"):
            return ToolResult(False, error="screenshot needs a display server but Xvfb is absent",
                              kind="unavailable", hint=self.caps.install_hint("xvfb"))
        refusal = self._preflight_scene(scene, tool="godot_cli_screenshot")
        if refusal is not None:
            # Before the GL probe and before the harness copy: a scene that does not exist needs no
            # rendering device to be diagnosed, and this pass is the most expensive one the box does.
            return refusal
        dead = self._gl_dead_reason()
        if dead:
            # Declining is not failing: a box that cannot make a device learns nothing new from a
            # boot, and every feature used to pay one (three dead boots in `snake_03122026`, each
            # holding the one GPU seat, each leaving `vision_inspect` nothing to review).
            return ToolResult(False,
                              error=f"this box cannot make a GL context: {dead}",
                              kind="no-gl",
                              hint="not a problem with the scene: the vendor Vulkan device and every "
                                   "software ICD failed to start a rendering device. Install/repair a "
                                   "working ICD, then delete .gamebuilder/caps/gl_context.json to "
                                   "re-probe. Until then no visual claim can be certified")
        rel = self._ensure_harness(proj)
        self._ensure_imported()
        target = self.jail.check_write(out)
        target.parent.mkdir(parents=True, exist_ok=True)
        argv = [self.binary(), "--path", str(proj), "--script", rel, "--",
                "--screenshot", f"--out={target}", f"--frames={max(1, int(frames))}"]
        if width and height:
            argv += ["--resolution", f"{width}x{height}"]
        if scene:
            argv.append(f"--scene={scene}")
        v = self._run(argv, self.cfg.godot.smoke_timeout_s, "screenshot", "screenshot",
                      use_xvfb=True, need=3.0)
        if not target.is_file() or target.stat().st_size == 0:
            v.ok = False
            return ToolResult(False, content=v.brief() + "\n(no PNG written)",
                              kind="godot-screenshot",
                              hint="Frame capture needs a working GL context. On GB10 that means the "
                                   "NVIDIA driver inside `xvfb-run`; if it still fails, capture from a "
                                   "Camera3D viewport via RenderingServer instead.",
                              meta={"verdict": v, "png": str(target)})
        return ToolResult(True, content=f"captured {self.jail.rel(target)} "
                                        f"({target.stat().st_size // 1024} KiB)\n{v.brief()}",
                          data={"png": str(target), "bytes": target.stat().st_size},
                          kind="ok", meta={"verdict": v, "png": str(target)})

    def export(self, preset: str = "Linux/X11", out: str = "",
               platform: str = "Linux") -> ToolResult:
        proj = self.project()
        if not (proj / "export_presets.cfg").is_file():
            return ToolResult(False, error="no export_presets.cfg in the project",
                              kind="no-presets",
                              hint="Create an export preset (or ask the agent to write "
                                   "export_presets.cfg) before exporting.")
        if not self.caps.have("godot-templates"):
            return ToolResult(False,
                              error="Godot export templates are not installed",
                              kind="unavailable",
                              hint=self.caps.install_hint("godot-templates") +
                                   "  (they are ~1 GiB; the exporter refuses to download them implicitly)")
        target = Path(out) if out else (self.cfg.paths.artifacts_dir / "build" /
                                        f"{preset.replace('/', '-').replace(' ', '_')}.x86_64")
        try:
            target = self.jail.check_write(target)
        except Exception as e:
            return ToolResult(False, error=str(e), kind="sandbox")
        target.parent.mkdir(parents=True, exist_ok=True)
        argv = [self.binary(), "--headless", "--path", str(proj), "--export-release",
                preset, str(target)]
        v = self._run(argv, self.cfg.godot.export_timeout_s, "export", "export", need=2.0)
        ok = v.ok and target.is_file() and target.stat().st_size > 0
        return ToolResult(ok, content=v.brief() + (f"\nartefact: {target} "
                                                   f"({target.stat().st_size // 1024 // 1024} MiB)"
                                                   if target.is_file() else "\n(no artefact written)"),
                          data={"preset": preset, "out": str(target)},
                          kind="godot-export" if not ok else "ok", meta={"verdict": v})

    # ------------------------------------------------------------ scratch lanes
    def eval_code(self, code: str, scene: str = "", frames: int = 0,
                  timeout_s: float = 30.0) -> ToolResult:
        """Run a GDScript snippet inside the project and print the value it produced.

        The one-line version of "write a test file, run the suite, read the tally" — which is why
        agents used to guess at runtime behaviour instead of asking it. The snippet is written to
        `tools/gb_eval_gen.gd` (not eval'd from a string) so a runtime error names a real file and
        line; the line is then mapped back to the agent's own snippet line, so what comes back says
        `snippet line 3`, not a line number in a file nobody wrote.

        Returns `ok=False` when the snippet errored: a value of `null` is never presented as a
        success on its own, because "the expression evaluated to null" and "it blew up before
        returning" look identical in the log and mean completely different things.
        """
        proj = self.project()
        if not (proj / "project.godot").is_file():
            return ToolResult(False, error="no project.godot", kind="no-project",
                              hint="godot_cli_new_project, or GB_GODOT_PROJECT")
        try:
            template = (TEMPLATES / EVAL_TEMPLATE).read_text(encoding="utf-8")
            source, offset, top_level = gp.build_eval_source(
                template, code, scene=scene, frames=int(frames), timeout_s=timeout_s)
        except gp.EvalRefused as e:
            return ToolResult(False, error=str(e), kind="eval-refused",
                              hint="rewrite the snippet without the refused construct, or write a "
                                   "real test with godot_cli_test")
        gen = proj / "tools" / EVAL_GEN
        gen.parent.mkdir(parents=True, exist_ok=True)
        gen.write_text(source, encoding="utf-8")
        self._ensure_imported()
        argv = [self.binary(), "--headless", "--path", str(proj), "--script",
                f"tools/{EVAL_GEN}"]
        v = self._run(argv, timeout_s + EVAL_GRACE_S, "eval", "eval")
        # map engine-reported lines in the generated file back to the snippet the agent wrote
        for e in list(v.errors) + list(v.warnings):
            if EVAL_GEN in (e.file or ""):
                user_line = max(0, e.line - offset)
                e.message = f"{e.message}  (snippet line {user_line})" if user_line else e.message
                e.file = f"tools/{EVAL_GEN}"
        head = f"GB_EVAL: {'PASS' if v.ok else 'FAIL'}"
        body = [f"  ran: {code.strip()[:400]}"]
        if v.eval_value:
            body.append(f"  value: {v.eval_value}")
            if v.eval_type:
                body.append(f"  type:  {v.eval_type}")
        body.append(v.brief(max_errors=12))
        got = v.eval_value not in ("", "<null>", "null", "[]", "{}")
        if v.ok and not got:
            v.ok = False
            body.append("no value came back — a snippet that returns nothing proves nothing; "
                        "make the last line `return <thing you want to know>` (a null result is "
                        "reported as a failure, because it looks identical to a crash)")
        return ToolResult(v.ok, content="\n".join(body),
                          data={"value": v.eval_value if got else "", "type": v.eval_type,
                                "top_level": top_level, "scene": scene, "frames": frames,
                                "errors": len(v.errors)},
                          kind="godot-eval" if not v.ok else "ok",
                          hint="" if v.ok else self._eval_hint(code, v),
                          meta={"verdict": v, "offset": offset})

    #: Errors the eval lane meets over and over, each with the sentence that ends the loop on the
    #: *second* attempt rather than the third. Two identical failures halt a session (the circuit
    #: breaker, correctly), so a lane that cannot explain its own commonest error spends a whole role
    #: session per guess: on one live run `godot_cli_eval` halted five sessions on one fingerprint
    #: because the snippet said `get_tree()` inside a script that extends SceneTree — where the tree is
    #: `self` (AGENTS.md records the gotcha; nobody had told the model at the moment it mattered). A
    #: hint is an instruction, because the model reads it as one, so it names the fix and not the fault.
    EVAL_LESSONS: tuple[tuple[str, str], ...] = (
        ("get_tree",
         "this snippet runs inside a script that *extends SceneTree*: the tree IS `self`, and the "
         "template already serves `get_tree()` (it returns self), so `get_tree().root` and "
         "`await get_tree().process_frame` are the idiom — they work here. If `get_tree()` failed, "
         "the fault is in what you called on it, not in the tree"),
        # Measured on 4.7.2 arm64: during `_init` (where the snippet runs) `Engine.get_main_loop()`
        # is a **null object** — the script *is* the tree but the engine's main-loop pointer is not
        # set until after the first frame — so `Engine.get_main_loop().root` dies on a null instance.
        # The previous `get_tree` lesson taught exactly this idiom, so the model was being sent to a
        # broken door; this is the correction, and it is why the needle is the call, not the error.
        ("get_main_loop",
         "in this lane `Engine.get_main_loop()` is **null** until the first frame has run (the "
         "script IS the tree, but the engine's pointer is not set during `_init`), so "
         "`Engine.get_main_loop().root` fails on a null instance. The tree is `self`: use "
         "`get_tree()` (served by the template, returns self) or `self` — "
         "`get_tree().root`, `await get_tree().process_frame`"),
        ("nonexistent function",
         "do not guess the API: `godot_cli_api` reports what this build really has (ClassDB of the "
         "exact binary), and godot_cli_eval on `ClassDB.class_exists(...)` settles the rest"),
        # The recorder lane's own thrash, from `Workspace/snake_03122026`: six calls of
        # `res = await GBHarness.run(...)  # res.ok`, each one red, each one the same sentence back.
        # Two identical failures halt a session, so the three facts that were missing are the whole
        # hint — and `godot_cli_api` answers the rest of the engine's surface.
        ("gbharness",
         "`await GBHarness.run(...)` returns an **exit code (int)** — there is no `.ok`, `.data` or "
         "`.crashes` on it. Ask the int: `var code = await GBHarness.run(...) ; if code != 0: …`. "
         "The structured facts come out of the run's stdout (`GB_RESULT {json}`), and "
         "`godot_cli_api(class=[…])` reports the real signature of anything else you are about to call"),
        ("gbresult",
         "print exactly **one** `GB_RESULT {json}` line and nothing else on that channel — the lanes "
         "parse the last one and ignore prose. The facts a rule needs come from the recorder "
         "node — " + cf.RECORDER_IDIOM + " — sampled every frame; a fact the game never "
         "reports is measured as *unevidenced*, which is not a pass"),
    )

    def _eval_hint(self, code: str, v: Any) -> str:
        """The named fix for a known eval failure, or the honest general one."""
        blob = " ".join([str(code or "")] + [str(e.message or "") for e in (v.errors or [])]
                         + [str(e.message or "") for e in (v.warnings or [])]).lower()
        for needle, how in self.EVAL_LESSONS:
            if needle in blob:
                return how
        # `godot_cli_inspect` reads the **project**, not the engine — it was the sentence that let a
        # coder keep guessing signatures while the hint pointed at the wrong instrument (rule 38).
        return ("Fix the snippet or the code it exercises, then re-run; a guessed value is worse than "
                "no value. If the question is what the engine has, ask the build itself with "
                "godot_cli_api(class=[\u2026]); godot_cli_inspect reads the project, not the engine.")

    def scene_op(self, op: str, scene: str, parent: str = ".", name: str = "", type: str = "",
                 inst: str = "", node: str = "", props: str = "", script: str = "",
                 signal: str = "", to: str = ".", method: str = "",
                 save_as: str = "") -> ToolResult:
        """Author a scene through the engine, so the `.tscn` on disk cannot be malformed.

        Hand-writing `.tscn` is where agents reliably hurt themselves: `load_steps` wrong, an
        `[ext_resource]` id nothing references, a child whose `parent=` is declared later in the
        file. And the boot pass will not catch it, because nothing loads an unreferenced scene.
        This lane does what the editor does — instantiate, mutate, `PackedScene.pack()`,
        `ResourceSaver.save()` — and then re-reads the file with the offline scanner, so the write
        is checked rather than assumed.
        """
        ops = ("list", "create", "add", "set", "attach", "connect", "remove")
        op = (op or "").lower()
        if op not in ops:
            return ToolResult(False, error=f"unknown scene op {op!r}", kind="bad-arguments",
                              hint=f"op must be one of: {', '.join(ops)}")
        # op=create without a name writes a root node with an *empty* name — `ClassDB.instantiate`
        # gives the root no name, and Godot happily serialises `[node name="" …]`, a .tscn the
        # scanner (and the engine) reject. Measured on 2026-12-07: the nested scene the model made
        # this way was the broken file every later check inherited. Refuse before the boot, and name
        # the fix, the way op=add already does (the model reads the hint as an instruction).
        if op == "create" and not str(name or "").strip():
            return ToolResult(
                False, error="op=create needs --name=Main (the root node's name)",
                kind="bad-arguments",
                hint="an unnamed scene root is a broken .tscn the engine will still write — name it: "
                     "godot_cli_scene(op=create, scene=\"res://scenes/main.tscn\", name=\"Main\", "
                     "type=\"Node3D\")")
        proj = self.project()
        if not (proj / "project.godot").is_file():
            return ToolResult(False, error="no project.godot", kind="no-project",
                              hint="godot_cli_new_project first")
        # A workspace-relative scene path is silently re-rooted below, which is how the 2026-12-07
        # run grew a *nested* project: "GodotProject/scenes/main.tscn" typed from the workspace root
        # became res://GodotProject/scenes/main.tscn — a second project directory inside this one.
        # A path whose first segment is the project's own directory name is a workspace path, so it
        # is refused here, before a boot, with the project-root spelling named.
        for raw in (scene, save_as):
            if raw and not raw.startswith(("res://", "/")):
                first = raw.lstrip("/").split("/", 1)[0]
                if first and first == proj.name:
                    return ToolResult(
                        False, error=f"{raw!r} looks like a workspace-relative path, not a project one",
                        kind="bad-arguments",
                        hint=f"this tool works inside the project ({proj.name}/); address the scene "
                             f"from the project root, e.g. res://scenes/main.tscn — a path starting "
                             f"with '{proj.name}/' would nest a second project inside this one")
        if not scene.startswith("res://") and not scene.startswith("/"):
            scene = "res://" + scene.lstrip("/")
        target = save_as or scene
        if target.startswith("res://") and not gp.res_to_path(proj, target).is_relative_to(proj):
            return ToolResult(False, error=f"{target} resolves outside the project",
                              kind="sandbox")
        rel = self._ensure_script(SCENE_NAME)
        self._ensure_imported()
        if script and not gp.res_to_path(proj, script).is_file():
            return ToolResult(False, error=f"script {script} does not exist", kind="not-found",
                              hint="write it first (fs_write) and lint it — attaching a script that "
                                   "cannot load is how a scene ends up with a null script")
        if inst and not gp.res_to_path(proj, inst).is_file():
            return ToolResult(False, error=f"scene to instantiate, {inst}, does not exist",
                              kind="not-found")
        argv = [self.binary(), "--headless", "--path", str(proj), "--script", rel, "--",
                f"--op={op}", f"--scene={scene}"]
        for flag, val in (("--parent", parent), ("--name", name), ("--type", type),
                          ("--inst", inst), ("--node", node), ("--props", props),
                          ("--script", script), ("--signal", signal), ("--to", to),
                          ("--method", method), ("--save-as", save_as)):
            if val:
                argv.append(f"{flag}={val}")
        v = self._run(argv, self.cfg.godot.validate_timeout_s, f"scene-{op}", f"scene-{op}")
        nodes = (v.scene or {}).get("nodes") or []
        after = gp.scan_project(proj)
        # Match the scan's problems by the target's *full* project-relative path, never by basename:
        # basename matching attributed a different file's error (a nested GodotProject/scenes/main.tscn)
        # to the scene actually written (scenes/main.tscn), so a genuine PASS was billed as a failure
        # and the circuit breaker halted a healthy session on it.
        rel_target = target[len("res://"):] if target.startswith("res://") else target
        rel_target = rel_target.lstrip("/")
        problems = [q for q in after.errors() if q.file == rel_target]
        lines = [f"GB_SCENE {op}: {'PASS' if v.ok else 'FAIL'}  {target}"]
        if v.scene:
            lines.append(f"  {len(nodes)} node(s) in the written file")
            lines.extend("    " + f"{n.get('path')}  «{n.get('type')}»"
                         + (f" ({n.get('script')})" if n.get("script") else "")
                         for n in nodes[:40])
            if len(nodes) > 40:
                lines.append(f"    … {len(nodes) - 40} more")
        lines.append(v.brief(max_errors=10))
        for q in problems[:8]:
            lines.append(f"  after the write: {q.short()}")
            if q.hint:
                lines.append(f"    fix: {q.hint}")
        ok = v.ok and not problems
        if op == "list":
            ok = v.ok
        return ToolResult(ok, content="\n".join(lines),
                          data={"op": op, "scene": target, "nodes": len(nodes),
                                "node_list": nodes[:80],
                                "problems": [q.as_dict() for q in problems[:10]]},
                          kind="godot-scene" if not ok else "ok",
                          hint="" if ok else "The scene was not written or is broken; fix the "
                                             "reported cause and re-run the same op.",
                          meta={"verdict": v})

    # ---------------------------------------------------------------- lighting
    def environment(self, apply: bool = False, scene: str = "", spec: str = "",
                    from_bible: bool = True) -> ToolResult:
        """Read or author the scene's lighting/post, and prove it by reading it back.

        The art bible can say "ACES, glow, SSAO, key:fill 4:1" and change nothing on disk. This lane
        writes a `WorldEnvironment` + a three-point rig through the engine and then **re-reads the
        saved file in a second engine pass**, reporting any property the engine refused to hold as a
        mismatch. That read-back is the whole design: an asset someone *asked* for is intent, an
        asset the engine reports back is evidence — the same rule the input-map lane follows.

        Enum values are resolved by name against the engine's own enum metadata, so `ACES` means
        whatever index this Godot build calls ACES (4.7: 3) instead of a constant I guessed.
        """
        proj = self.project()
        if not (proj / "project.godot").is_file():
            return ToolResult(False, error="no project.godot", kind="no-project",
                              hint="godot_cli_new_project first")
        # One definition of "which scene does this project run", read offline, and a refusal
        # before the GPU seat is taken: the engine's own words about a scene that was never
        # written are not a verdict about the game (`snake_03122026` paid three boots for
        # hearing them). Unknown — a scan that cannot read the project — never refuses.
        refusal = self._preflight_scene(scene, tool="godot_cli_environment")
        if refusal is not None:
            return refusal
        scene = self._resolved_scene(scene)
        if not scene:
            return ToolResult(False, error="no scene to look at", kind="no-main-scene",
                              hint="the offline scan could not read a main scene for this "
                                   "project: pass scene=\"res://scenes/main.tscn\" for a "
                                   "file that is on disk, or write one with godot_cli_scene "
                                   "and register it")
        # `Path.is_relative_to` compares unnormalised parts, so `res://../../etc/passwd` *looks*
        # like it starts with the project. The jail resolves before it answers, which is the
        # difference between a jail and a string comparison.
        scene_abs = gp.res_to_path(proj, scene)
        if not self.jail.contains(scene_abs):
            return ToolResult(False, error=f"{scene} resolves outside the workspace", kind="sandbox",
                              hint="pass a res:// path inside the project")
        if not scene_abs.is_file():
            return ToolResult(False, error=f"scene {scene} does not exist", kind="not-found",
                              hint="godot_cli_scene can create it")

        # What to ask for: an explicit spec file, or the art bible's own lighting numbers.
        spec_path = ""
        if apply:
            payload: dict[str, Any] = {}
            if spec:
                f = gp.res_to_path(proj, spec) if spec.startswith("res://") else (proj / spec)
                if not self.jail.contains(f):
                    return ToolResult(False, error=f"spec {spec} resolves outside the workspace",
                                      kind="sandbox")
                if not f.is_file():
                    return ToolResult(False, error=f"spec file {spec} does not exist",
                                      kind="not-found",
                                      hint="write it with fs_write, or pass from_bible=true")
                try:
                    payload = json.loads(f.read_text(encoding="utf-8"))
                except Exception as e:
                    return ToolResult(False, error=f"spec {spec} is not valid JSON: {e}",
                                      kind="bad-arguments",
                                      hint="an object like {\"tonemap\":\"ACES\",\"key_to_fill\":4.0}")
                if not isinstance(payload, dict):
                    return ToolResult(False, error="spec must be a JSON object",
                                      kind="bad-arguments")
            elif from_bible:
                from ..core.art_direction import BibleStore
                ws = Path(getattr(self.cfg.paths, "workspace", ".")).expanduser()
                bible = BibleStore(ws).load()
                # Four different states, four sentences. The 2026-12-06 run called every one of them
                # `no art bible to light from`, including the case where the file sat in the folder
                # holding a look target (the plan had come back empty because `lighting_plan()` bailed
                # on a timestamp). The model picks its next action from this string, so "nobody wrote
                # one", "the file is empty" and "it says nothing about light" cannot share a sentence
                # (AGENTS rule 15).
                if bible is None:
                    error = ("no art bible: no look target has ever been written for this project "
                             "(absence, not 'none')")
                    hint = ("art_bible op='set' first — lighting must come from the look target, not "
                            "from a tool's own opinion")
                elif not bible.says_anything():
                    error = "art bible is empty: the document exists and states nothing yet"
                    hint = ("art_bible op='set' with palette/lighting/post — an empty target is not a "
                            "target")
                elif not (set(bible.authored_fields or ()) & {"lighting", "post", "feel"}):
                    # Colours and finishes are named, light is not. `post` carries opinionated defaults,
                    # and a plan built from them is this tool painting its own look onto somebody
                    # else's game — which the docstring here refuses outright.
                    set_what = ", ".join(k for k in ("palette", "materials") if bible.entries(k)) \
                        or "nothing but a title"
                    error = (f"the art bible states a look ({set_what}) but says nothing about "
                             "lighting or post")
                    hint = ("art_bible op='set' with lighting (key_to_fill, ambient) and the post "
                            "stack, or pass spec explicitly and say where the numbers came from")
                else:
                    error, hint = "", ""
                payload = bible.lighting_plan() if bible else {}
                # `error` is set for the states above, including the one where a plan *does* come back
                # — from `post`'s defaults rather than from anybody's words. A plan that proves nothing
                # is not a licence to light the scene.
                if error or not payload:
                    return ToolResult(False, error=error or "art bible yielded no lighting plan",
                                      kind="no-target",
                                      hint=hint or "art_bible op='set' first — lighting must come from "
                                                   "the look target, not from a tool's own opinion")
                spec_path = f"art bible ({bible.title or 'untitled'})"
            if payload:
                out = proj / ".gamebuilder" / "env-spec.json"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
                spec_arg = ".gamebuilder/env-spec.json"
            else:
                spec_arg = spec
        else:
            spec_arg = ""

        rel = self._ensure_script(ENV_NAME)
        argv = [self.binary(), "--headless", "--path", str(proj), "--script", rel, "--",
                f"--{'apply' if apply else 'report'}", f"--scene={scene}"]
        if apply and spec_arg:
            argv.append(f"--spec={spec_arg}")
        v = self._run(argv, self.cfg.godot.validate_timeout_s, "environment", "environment")
        facts = dict(v.env or {})
        ok = v.ok and bool(facts.get("ok", True))

        # The artefact the quality bar checks: a report is only worth anything if we can say *when*
        # it was taken and against what, same as a frame review binds sha256+mtime.
        if facts:
            ev = proj / ".gamebuilder" / "env"
            ev.mkdir(parents=True, exist_ok=True)
            art = ev / (scene.split("/")[-1].replace(".tscn", "") + ".json")
            self._prune_captures("env")          # scene renames pile these up
            art.write_text(json.dumps(facts, indent=2, sort_keys=True), encoding="utf-8")

        lines = [f"GODOT ENVIRONMENT ({'apply' if apply else 'report'}): "
                 f"{'PASS' if ok else 'FAIL'}  {scene}"]
        lines.append(v.brief(max_errors=8))
        if facts.get("asked"):
            lines.append(f"  lit from: {spec_path or 'given spec'}")
        if facts.get("changes"):
            lines.append("  changes: " + "; ".join(facts["changes"][:12]) +
                         (f" (+{len(facts['changes']) - 12})" if len(facts["changes"]) > 12 else ""))
        for m in (facts.get("mismatches") or [])[:8]:
            lines.append(f"  asked, not in the scene: {m}")
        return ToolResult(ok, content="\n".join(lines),
                          data={"scene": scene, "apply": apply,
                                "environment": facts.get("environment", {}),
                                "lights": facts.get("lights", []),
                                "counts": facts.get("counts", {}),
                                "monitors": facts.get("monitors", {}),
                                "mismatches": facts.get("mismatches", []),
                                "changes": facts.get("changes", [])[:40]},
                          kind="godot-environment" if not ok else "ok",
                          hint="" if ok else (
                              "the scene does not hold what was asked: re-run apply, and if a value "
                              "is rejected the art bible names something this build does not have"
                              if facts.get("mismatches") or facts.get("errors") else
                              "the engine could not load the scene — run godot_cli_validate first"),
                          meta={"verdict": v, "env": facts})

    # ------------------------------------------------------ instrumented playtest
    def playtest(self, scene: str = "", steps: str = "", frames: int = 240,
                 contract: Any = None, from_bible: bool = True) -> ToolResult:
        """Play the scene headlessly with real input and judge the **feel contract**.

        The bible promises hit-stop, a shake budget and a sound per player action. Until now the only
        evidence for those was a model's description of a screenshot. This injects the project's own
        input actions through `Input`, pumps frames, and samples the tree — a time-freeze, a camera
        kick and the game's own `GBFeel.sfx(...)` calls are numbers by the end of it.

        The rule that makes it worth running: sound is only *half* observable headless — the run uses
        the Dummy audio driver, so `playing` flips true without a single sample being mixed. A play
        edge is corroboration, not evidence of which action made which sound, so an SFX claim with no
        `GBFeel.sfx()` behind it comes back **unevidenced**, never passed. Silence is not a green tick.
        """
        from ..core.feel import FeelContract, evaluate as judge_feel
        proj = self.project()
        if not (proj / "project.godot").is_file():
            return ToolResult(False, error="no project.godot", kind="no-project",
                              hint="godot_cli_new_project first")
        # One definition of "which scene does this project run", read offline, and a refusal
        # before the GPU seat is taken: the engine's own words about a scene that was never
        # written are not a verdict about the game (`snake_03122026` paid three boots for
        # hearing them). Unknown — a scan that cannot read the project — never refuses.
        refusal = self._preflight_scene(scene, tool="godot_cli_playtest")
        if refusal is not None:
            return refusal
        scene = self._resolved_scene(scene)
        if not scene:
            return ToolResult(False, error="no scene to play", kind="no-main-scene",
                              hint="the offline scan could not read a main scene for this "
                                   "project: pass scene=\"res://scenes/main.tscn\" for a "
                                   "file that is on disk, or write one with godot_cli_scene "
                                   "and register it")
        scene_abs = gp.res_to_path(proj, scene)
        if not self.jail.contains(scene_abs):
            return ToolResult(False, error=f"{scene} resolves outside the workspace", kind="sandbox")
        if not scene_abs.is_file():
            return ToolResult(False, error=f"scene {scene} does not exist", kind="not-found",
                              hint="godot_cli_scene can create it")

        # The contract: from the look target unless the caller hands one over (numbers, not prose).
        ws = Path(getattr(self.cfg.paths, "workspace", ".")).expanduser()
        source = "given contract"
        raw_contract: dict[str, Any] = {}
        if contract:
            raw_contract = dict(contract if isinstance(contract, dict) else {})
        elif from_bible:
            from ..core.art_direction import BibleStore
            bible = BibleStore(ws).load()
            if bible is not None:
                raw_contract = dict(bible.spec("feel"))
                source = f"art bible ({bible.title or 'untitled'})"
        fc = FeelContract.from_dict(raw_contract)

        # Optional step list: inline JSON, or a file inside the project.
        steps_arg = ""
        if steps:
            inline = steps.strip()[:1] in ("[", "{")
            if inline:
                try:
                    parsed = json.loads(steps)
                    if not isinstance(parsed, list):
                        raise ValueError("steps must be a JSON **array** of steps, not one object")
                except Exception as exc:
                    return ToolResult(False, error=f"steps is not usable: {exc}",
                                      kind="bad-arguments",
                                      hint='[{"action":"jump","frame":6,"press":true}, '
                                           '{"action":"jump","frame":12,"press":false}] — one object '
                                           'per injected press')
                out = proj / ".gamebuilder" / "playtest"
                out.mkdir(parents=True, exist_ok=True)
                (out / "steps.json").write_text(json.dumps(parsed), encoding="utf-8")
                steps_arg = ".gamebuilder/playtest/steps.json"
            else:
                f = gp.res_to_path(proj, steps) if steps.startswith("res://") else (proj / steps)
                if not self.jail.contains(f):
                    return ToolResult(False, error="steps file resolves outside the workspace",
                                      kind="sandbox")
                if not f.is_file():
                    return ToolResult(False, error=f"steps file {steps} does not exist",
                                      kind="not-found")
                steps_arg = steps

        rel = self._ensure_script(PLAYTEST_NAME)
        self._ensure_script(FEEL_NAME)          # the recorder the harness instantiates
        self._ensure_imported()
        argv = [self.binary(), "--headless", "--path", str(proj), "--script", rel, "--",
                f"--scene={scene}", f"--frames={max(8, int(frames))}"]
        if steps_arg:
            argv.append(f"--steps={steps_arg}")
        v = self._run(argv, self.cfg.godot.validate_timeout_s * 2, "playtest", "playtest")
        facts = dict(v.playtest or {})
        if not facts:
            return ToolResult(False,
                              content=v.brief(),
                              error="the playtest harness reported nothing",
                              kind="playtest-silent",
                              hint="run godot_cli_validate first; a scene that cannot boot produces "
                                   "no samples",
                              meta={"verdict": v})
        verdict = judge_feel(facts, fc)
        ok = v.ok and bool(verdict["ok"])

        # The artefact the quality bar reads — same currency discipline as the lighting read-back and
        # the frame review: a playtest from an earlier feature is not evidence about this one.
        ev = proj / ".gamebuilder" / "playtest"
        ev.mkdir(parents=True, exist_ok=True)
        slug = scene.split("/")[-1].replace(".tscn", "")
        art = ev / f"{slug}.json"
        art.write_text(json.dumps({"facts": facts, "verdict": verdict, "contract_source": source},
                                  indent=2, sort_keys=True), encoding="utf-8")

        lines = [f"GODOT PLAYTEST: {'PASS' if ok else 'FAIL'}  {scene}  (from {source})"]
        lines.append(v.brief(max_errors=6))
        lines.append(f"  contract: hit-stop {fc.hit_stop_ms:.0f}ms · ≤{fc.hit_stop_ms_max:.0f}ms, "
                     f"{fc.sfx_per_player_action} sfx/action, shake ≤{fc.shake_amplitude_max:.2f}")
        lines.append("  verdicts: " + ", ".join(f"{c['name']}={c['verdict']}"
                                                for c in verdict["checks"]))
        for c in verdict["checks"]:
            if c["verdict"] in ("fail", "unevidenced"):
                lines.append(f"    {c['name']} [{c['verdict']}] measured={c['measured']} "
                             f"asked={c['asked']}")
                if c["why"]:
                    lines.append(f"      why: {c['why']}")
        if verdict["unevidenced"]:
            lines.append("  unevidenced (not passed): " + ", ".join(verdict["unevidenced"])
                         + " — the Dummy driver proves play(), not sound: wire GBFeel.sfx() where the "
                         "action makes its noise")
        return ToolResult(ok, content="\n".join(lines),
                          data={"scene": scene, "frames": facts.get("frames", 0),
                                "measured": verdict.get("measured", {}),
                                "checks": verdict["checks"],
                                "failed": verdict["failed"],
                                "unevidenced": verdict["unevidenced"],
                                "instrumented": bool(facts.get("instrumented")),
                                "contract": verdict.get("contract", {}),
                                "artefact": str(art),
                                "pruned": self._prune_captures("playtest")},
                          kind="playtest" if not ok else "ok",
                          hint="" if ok else (
                              "the feel contract is not implemented, or cannot be evidenced: press "
                              "the actions in a real run and wire GBFeel where the sound/shake happens"
                              if verdict["failed"] or verdict["unevidenced"] else
                              "the engine could not boot the scene — run godot_cli_validate"),
                          meta={"verdict": v, "playtest": facts, "feel": verdict})

    # ------------------------------------------------------------- the invariant lane
    def spec_check(self, scene: str = "", invariants: Any = None, trials: int = 4,
                   seed: int = 0, frames: int = 180, steps: str = "",
                   deep_shrink: bool = False, max_replays: int = 4,
                   feature: str = "", role: str = "qa") -> ToolResult:
        """Play the scene on seeded random input and try to **break the rules the design promised**.

        The feel lane proves a game feels like something; this one proves it is *logically* the game
        that was designed. The rules come from the production plan (or from the caller), the engine
        injects schedules drawn from the project's own `InputMap`, the game reports its own facts
        through `GBSpec`, and `core/invariants.py` — in one place, offline-testable — decides.

        Three properties that make this more than "the tool ran":

        * a rule the game never reports on is **`unevidenced`, never passed** (GBFeel's rule, and the
          one failure mode that would make the whole lane a costume);
        * a falsification carries a **repro**: the schedule is seeded and the game's RNG is frozen
          per trial, so the counterexample can be replayed — the counterexample *is* the work item;
        * the engine's exit code is about the *run*, never about a rule. A broken rule is a good
          measurement, and the verdict lives in the ledger, not in a return code.
        """
        from ..core import invariants as inv
        from ..core.production import PlanStore

        proj = self.project()
        if not (proj / "project.godot").is_file():
            return ToolResult(False, error="no project.godot", kind="no-project",
                              hint="godot_cli_new_project first")
        # One definition of "which scene does this project run", read offline, and a refusal
        # before the GPU seat is taken: the engine's own words about a scene that was never
        # written are not a verdict about the game (`snake_03122026` paid three boots for
        # hearing them). Unknown — a scan that cannot read the project — never refuses.
        refusal = self._preflight_scene(scene, tool="godot_cli_spec")
        if refusal is not None:
            return refusal
        scene = self._resolved_scene(scene)
        if not scene:
            return ToolResult(False, error="no scene to play", kind="no-main-scene",
                              hint="the offline scan could not read a main scene for this "
                                   "project: pass scene=\"res://scenes/main.tscn\" for a "
                                   "file that is on disk, or write one with godot_cli_scene "
                                   "and register it")
        scene_abs = gp.res_to_path(proj, scene)
        if not self.jail.contains(scene_abs):
            return ToolResult(False, error=f"{scene} resolves outside the workspace", kind="sandbox")
        if not scene_abs.is_file():
            return ToolResult(False, error=f"scene {scene} does not exist", kind="not-found",
                              hint="godot_cli_scene can create it")

        # ---- the rules: whose are they, and are any of them unmeasurable? --------------------
        problems: list[str] = []
        rules: list[inv.Invariant] = []
        source = ""
        if invariants:
            raws = list(invariants) if isinstance(invariants, (list, tuple)) else [invariants]
            rules, problems = inv.validate_all(raws, source="author")
            source = "given rules"
            if raws and not rules:
                return ToolResult(False,
                                  error=("".join(problems) or "no rule in that list can be checked"),
                                  kind="invariant-invalid",
                                  hint="each rule must name a kind the harness knows ("
                                       + ", ".join(sorted(inv.VOCAB)) + ") and the subject "
                                         "GBSpec reports — a rule nothing can falsify is not a gate")
        else:
            ws = Path(getattr(self.cfg.paths, "workspace", ".")).expanduser()
            plan = PlanStore(ws).load()
            if plan is None:
                return ToolResult(False,
                                  error="no design on disk, so there are no rules to hold the game "
                                        "to",
                                  kind="no-plan",
                                  hint="the design phase writes `.gamebuilder/production.json`; "
                                       "pass invariants=[{kind, text, args}] to check rules ad hoc")
            rules, problems = inv.validate_all(list(plan.invariants or []), source="plan",
                                               feature=str(plan.title or ""))
            derived, dprob = inv.from_plan(plan, plan.description)
            seen = {r.fingerprint() for r in rules}
            for r in derived:
                if r.fingerprint() not in seen:
                    seen.add(r.fingerprint())
                    rules.append(r)
            problems.extend(dprob)
            source = f"production plan ({plan.title or 'untitled'}, fp {plan.fingerprint()})"
        if not rules:
            return ToolResult(False,
                              error="the plan states no falsifiable rule about this game's logic",
                              kind="no-invariants",
                              hint="an unpoliced game is not a correct one: add `invariants` to the "
                                   "design (monotonic, conservation, forbidden_value, "
                                   "distinct_members, guarded_transition, event_after_input, "
                                   "reachable, input_mapped, nodes_exist, no_project_errors)")

        # ---- the schedule: caller's steps, or the harness's seeded taps -------------------------
        steps_arg = ""
        if steps:
            inline = str(steps).strip()[:1] in ("[", "{")
            if inline:
                try:
                    parsed = json.loads(steps)
                    if not isinstance(parsed, list):
                        raise ValueError("steps must be a JSON array of steps")
                except Exception as exc:                        # noqa: BLE001 - model-authored JSON
                    return ToolResult(False, error=f"steps is not usable: {exc}",
                                      kind="bad-arguments",
                                      hint='[{"action":"move_left","frame":4,"press":true}, …] — '
                                           'one object per injected press')
                out = proj / ".gamebuilder" / "spec"
                out.mkdir(parents=True, exist_ok=True)
                (out / "steps.json").write_text(json.dumps(parsed), encoding="utf-8")
                steps_arg = ".gamebuilder/spec/steps.json"
            else:
                f = gp.res_to_path(proj, steps) if str(steps).startswith("res://") else (proj / steps)
                if not self.jail.contains(f):
                    return ToolResult(False, error="steps file resolves outside the workspace",
                                      kind="sandbox")
                if not f.is_file():
                    return ToolResult(False, error=f"steps file {steps} does not exist",
                                      kind="not-found")
                steps_arg = str(steps)

        # ---- pre-registration: say what will be measured, then measure it ----------------------
        # The paper's "unified formal language" applied to a tool call: the plan of the experiment is
        # written down before the box runs, so a second call cannot quietly ask a weaker question
        # after learning the answer. The check is deliberately *before* the boot — a refusal that
        # arrives after the engine pass has burned the one GPU seat is a refusal that cost something.
        from ..core.protocol import Protocol, ProtocolStore, capture_stamp, rule_fingerprint
        ws_root = Path(getattr(self.cfg.paths, "workspace", ".")).expanduser()
        scan0 = gp.scan_project(proj)
        proto = Protocol(
            scene=scene,
            rules=sorted({rule_fingerprint(r.kind, r.id, r.args) for r in rules}),
            trials=max(1, min(int(trials), 24)), frames=int(frames), seed=int(seed),
            actions=sorted({str(a) for r in rules for a in (r.args.get("actions") or [])}),
            deep_shrink=bool(deep_shrink),
            project=self._fingerprint(proj))
        store = ProtocolStore(ws_root)
        ok_drift, drift_kind, drift_why = store.drift(proto, feature=feature)
        if not ok_drift:
            return ToolResult(False,
                              error=(f"the experiment was pre-registered and this rerun weakens it: "
                                     f"{drift_why}"),
                              kind="protocol-drift",
                              hint=("run the registered experiment (same rules, same trials/frames), "
                                    f"or ask the operator to retire a rule — "
                                    f"see .gamebuilder/protocols.jsonl"),
                              meta={"drift": drift_kind, "registered": proto.fingerprint()})
        registered = store.register(proto, feature=feature, role=role, lane="spec")
        stamp = capture_stamp(proto, registered)
        if drift_kind == "new-scene":
            log.info("spec: %s", drift_why)

        self._ensure_spec_recorder()
        self._ensure_script(SPECRUN_NAME)
        self._ensure_imported()

        wants: set[str] = set()
        for r in rules:
            for key in ("actions",):
                wants.update(str(x) for x in (r.args.get(key) or []))
        v, facts = self._spec_run(proj, scene, max(1, min(int(trials), 24)), int(seed),
                                  int(frames), steps_arg, ",".join(sorted(wants)))
        if facts is None:
            return v

        scan = gp.scan_project(proj)
        mapped = sorted(scan.input_actions or {})
        # Engine errors only. A `warning` here is a lane note (the spec harness's own "the game
        # reported nothing" sentence, say), and a rule falsified by the judge's own diary entry is a
        # false accusation, not a measurement.
        engine_errors = project_error_messages(v.errors)

        # One judgement per trial, then combine: any trial that breaks a rule breaks it, and a rule
        # no trial ever measured is `unevidenced` — the lane must not read its own silence as proof.
        combined: dict[str, inv.Verdict] = {}
        first_break: dict[str, tuple[dict[str, Any], inv.Verdict]] = {}
        measured_ids: set[str] = set()
        replays = 0
        for t in (facts.get("trials") or []):
            # `recorder` is the runner's own flag that the game called into GBSpec at all. Without it
            # "no events" would be ambiguous between "the game reported facts and this one never
            # happened" (a broken promise) and "the game never reported anything" (no measurement).
            report = {"values": t.get("values") or {}, "lists": t.get("lists") or {},
                      "states": t.get("states") or {}, "events": t.get("events") or [],
                      "reported": bool(t.get("recorder")),
                      # What the sampler read off the live tree for this trial. It travels in its own bag
                      # all the way to the judge, because a rule decided on the game's transcript alone
                      # is a rule the game can satisfy by echoing a lever into a reporter (rule 25).
                      "observed": t.get("observed") or {},
                      "observed_capped": bool(t.get("observed_capped"))}
            seq = list(t.get("schedule") or [])
            for verdict in inv.evaluate(rules, report, sequence=seq,
                                        engine_errors=engine_errors, mapped_actions=mapped,
                                        scene_nodes=list(t.get("nodes") or []),
                                        frames_seen=int(t.get("frames") or 0)):
                prev = combined.get(verdict.id)
                if verdict.state == inv.FAIL and verdict.id not in first_break:
                    first_break[verdict.id] = (t, verdict)
                if verdict.state != inv.UNEVIDENCED:
                    measured_ids.add(verdict.id)
                if prev is None or (prev.state != inv.FAIL and verdict.state == inv.FAIL):
                    combined[verdict.id] = verdict
        verdicts = [combined[r.id] for r in rules if r.id in combined]
        summary = inv.summarise(verdicts)

        # Deep shrinking costs engine boots, so it is asked for rather than assumed. Prefix trimming
        # (everything after the broken frame cannot have caused it) is free and always applied.
        for rule in rules:
            hit = first_break.get(rule.id)
            if not hit:
                continue
            t, verdict = hit
            frame = int((verdict.counterexample or {}).get("frame")
                        or (verdict.counterexample or {}).get("sample") or 0) * 4
            verdict.counterexample["sequence"] = inv.prefix_trim(
                list(t.get("schedule") or []), frame)
            verdict.counterexample["trial"] = t.get("trial")
            verdict.counterexample["seed"] = int(seed)
            verdict.counterexample["shrunk_by"] = "prefix-trim"
            if deep_shrink and replays < max(0, int(max_replays)):
                def fails(candidate: list[dict[str, Any]], _rule=rule, _t=t) -> bool:
                    nonlocal replays
                    # The budget is checked *before* the boot, not after: spending max_replays + 1
                    # because the probe was counted as an exception is exactly the "a bound that is
                    # not a bound" bug this box already got burned by.
                    if replays >= max(0, int(max_replays)):
                        return False                          # budget spent; keep the larger repro
                    replays += 1
                    out = proj / ".gamebuilder" / "spec"
                    out.mkdir(parents=True, exist_ok=True)
                    (out / "candidate.json").write_text(json.dumps(candidate), encoding="utf-8")
                    vv, ff = self._spec_run(proj, scene, 1, int(seed), int(frames),
                                            ".gamebuilder/spec/candidate.json", "")
                    if ff is None:
                        return False
                    one = (ff.get("trials") or [{}])[0]
                    rep = {"values": one.get("values") or {}, "lists": one.get("lists") or {},
                           "states": one.get("states") or {}, "events": one.get("events") or [],
                           "reported": bool(one.get("recorder"))}
                    again = inv.evaluate([_rule], rep, sequence=candidate,
                                        mapped_actions=mapped,
                                        scene_nodes=list(one.get("nodes") or []),
                                        frames_seen=int(one.get("frames") or 0))
                    return bool(again) and again[0].state == inv.FAIL
                small, tried = inv.shrink(list(verdict.counterexample["sequence"]), fails,
                                          max_steps=max(1, int(max_replays)))
                if tried and small != verdict.counterexample["sequence"]:
                    verdict.counterexample["sequence"] = small
                    verdict.counterexample["shrunk_by"] = f"delta-debug over {tried} replay(s)"

        # The lane that ran the experiment is the one that records what it said — same principle as
        # the evidence ledger, and the only way a contradiction becomes detectable at all: two runs of
        # one protocol over one build answering differently is an instrument fault, not a bug report
        # about the game (core/counterexamples.py, and the paper's `irreproducible` category).
        #
        # It may name a broken judge; it may never settle a counterexample. Everything here is a
        # best-effort note, and a lane that cannot write the note still returns its measurement.
        try:
            from ..core.counterexamples import CounterexampleStore
            CounterexampleStore(proj).note_observations(
                [x.as_dict() for x in verdicts], protocol=proto.fingerprint(),
                project=proto.project, seed=int(seed), scene=scene, oracle="engine",
                feature=feature)
        except Exception as exc:                                  # noqa: BLE001 - never a wedge
            log.debug("could not record the observations", exc_info=True)
            problems.append(f"observations not recorded ({type(exc).__name__}); reproducibility "
                            f"cannot be checked for this capture")

        # The artefact — same currency discipline as the frame review and the playtest record: an
        # old verdict is not evidence about this feature.
        ev = proj / ".gamebuilder" / "spec"
        ev.mkdir(parents=True, exist_ok=True)
        slug = scene.split("/")[-1].replace(".tscn", "")
        art = ev / f"{slug}.json"
        art.write_text(json.dumps({
            "scene": scene, "seed": int(seed), "trials": len(facts.get("trials") or []),
            "frames": int(frames), "rules": [r.as_dict() for r in rules],
            # The samples themselves, not only the verdicts they produced. `core/abduction.py` reads
            # this file for facts that moved with no known cause, and it cannot do that from a summary:
            # a verdict says what was decided, the series says what was seen. `trials` above stays the
            # count (readers depend on it), so this is additive — `sampled` by name, never confused
            # with the number of trials.
            "sampled": [{k: t.get(k) for k in
                         ("trial", "frames", "schedule", "values", "lists", "states", "events",
                          "recorder", "nodes", "observed", "observed_capped")}
                        for t in (facts.get("trials") or []) if isinstance(t, dict)],
            "verdicts": [x.as_dict() for x in verdicts], "summary": summary,
            "source": source, "problems": problems, "replays": replays,
            "instrumented": bool(facts.get("instrumented")),
            "actions": facts.get("actions") or [], "warnings": facts.get("warnings") or [],
            # The receipt of the agreed experiment: which protocol ran, which was registered, and
            # whether they are the same experiment. A reader that cannot tie a verdict to a registered
            # protocol treats it as unattributed, never as green (core/protocol.py).
            **(stamp if stamp else {}),
        }, indent=2, sort_keys=True), encoding="utf-8")

        ok = summary["failed"] == 0 and summary["unevidenced"] == 0
        word = "FAIL" if summary["failed"] else ("UNMEASURED" if summary["unevidenced"] else "PASS")
        lines = [f"GODOT SPEC: {word}  {scene}  "
                 f"({summary['total']} rule(s), {facts.get('trials') and len(facts.get('trials') or [])} "
                 f"seeded trial(s), seed {seed}, from {source})"]
        lines.append(v.brief(max_errors=6))
        for x in verdicts:
            if x.state == inv.PASS:
                lines.append(f"  ✓ {x.id} [{x.kind}] {x.evidence}")
            elif x.state == inv.FAIL:
                seq = (x.counterexample or {}).get("sequence") or []
                replay = " → ".join(f"{s.get('action')}@{s.get('frame')}" for s in seq) or "(no input "\
                         f"was needed)"
                lines.append(f"  ✗ {x.id} [{x.kind}] {x.evidence}")
                lines.append(f"      repro: {replay}"
                             f"  [seed {seed}, {(x.counterexample or {}).get('shrunk_by', '')}]")
                if x.hint:
                    lines.append(f"      fix: {x.hint}")
            else:
                lines.append(f"  ? {x.id} [{x.kind}] {x.evidence}")
                if x.hint:
                    lines.append(f"      fix: {x.hint}")
        if summary["unevidenced"]:
            lines.append("  unevidenced is not passed: the game never reported the facts these rules "
                         "need — " + cf.RECORDER_IDIOM)
        for p in problems:
            lines.append(f"  refused rule: {p}")

        return ToolResult(ok, content="\n".join(lines),
                          data={"scene": scene, "seed": int(seed), "summary": summary,
                                "verdicts": [x.as_dict() for x in verdicts],
                                "counterexamples": [x.as_dict() for x in verdicts
                                                    if x.state == inv.FAIL],
                                # ids only: the feed line names *which* rules broke, the repro stays
                                # in `counterexamples` / the artefact, not on the event plane
                                "failed_rules": [x.id for x in verdicts if x.state == inv.FAIL],
                                "unmeasured_rules": [x.id for x in verdicts
                                                     if x.state == inv.UNEVIDENCED],
                                "unmeasured": [x.as_dict() for x in verdicts
                                               if x.state == inv.UNEVIDENCED],
                                "rules": [r.as_dict() for r in rules], "source": source,
                                "trials": len(facts.get("trials") or []), "replays": replays,
                                "instrumented": bool(facts.get("instrumented")),
                                "artefact": str(art),
                                "pruned": self._prune_captures("spec")},
                          kind="spec" if not ok else "ok",
                          hint="" if ok else (
                              "a rule the design promised is falsified: the repro sequence in this "
                              "result is the bug report, and it reproduces" if summary["failed"] else
                              "the game reports nothing about its own state, so no rule can be "
                              "checked — instrument GBSpec first, then re-run"),
                          meta={"verdict": v, "spec": facts})

    def _spec_run(self, proj: Path, scene: str, trials: int, seed: int, frames: int,
                  steps_arg: str, actions_csv: str):
        """One boot, N seeded trials. Returns `(verdict, facts)` or `(ToolResult, None)` — the caller
        never has to know how the harness was invoked, and a silent harness is a failure it can act
        on rather than an empty list that reads as 'nothing broke'."""
        argv = [self.binary(), "--headless", "--path", str(proj), "--script",
                "res://tools/" + SPECRUN_NAME, "--",
                f"--scene={scene}", f"--trials={trials}", f"--seed={seed}",
                f"--frames={max(8, int(frames))}"]
        if steps_arg:
            argv.append(f"--steps={steps_arg}")
        if actions_csv:
            argv.append(f"--actions={actions_csv}")
        v = self._run(argv, self.cfg.godot.validate_timeout_s * 2, "spec", "spec")
        if not v.spec:
            return ToolResult(False, content=v.brief(),
                              error="the invariant harness reported nothing",
                              kind="spec-silent",
                              hint="run godot_cli_validate first; a scene that cannot boot produces "
                                   "no samples — and no samples is not a pass", meta={"verdict": v}), None
        return v, dict(v.spec)

    # ------------------------------------------------------ counterfactual experiments
    def perturb_check(self, scene: str = "", claims: Any = None, seed: int = 0,
                      frames: int = 180, feature: str = "", role: str = "qa",
                      deep: bool = False) -> ToolResult:
        """Change **one** thing on purpose and measure what moved — the loop's counterfactual lane.

        The paper's fourth instrument (§3.1 "counterfactual exploration, the construction of
        alternative worlds that could reveal latent causal mechanisms") and its cure for a loop that
        only ever observes (§3.2: without "controlled perturbation, measurement, and recalibration"
        the system "would therefore operate within a self-referential data loop, potentially leading
        to epistemic drift"). Every causal sentence this harness produced before now — "the score
        rises because eating grows the snake", "this lever is what makes it harder" — was a model's
        prose believed by a model. Here each claim becomes two arms of the same seeded play, and the
        engine answers.

        Three properties the comparison depends on:

        * both arms run the **same schedule under the same frozen RNG**, so the intervention is the
          only difference — otherwise the lane is a story about noise;
        * the intervention is **read back** by the engine. A claim whose gauge could not move is
          `inconclusive`, never `refuted`: the game must not pay for a broken instrument (the same
          rule that quarantines an unreliable judge in `core/counterexamples.py`);
        * a fact the game never reported is `unevidenced`, never held — GBFeel's rule, the invariant
          lane's rule, the ledger's rule.

        A `setting_effect` is applied *before* the arm is built, because physics/audio/time-scale are
        read as the tree comes into being; a `property_effect` is applied after the first processed
        frame, because a node built inside `_ready()` does not exist before it. Both choices are the
        difference between measuring the game and measuring nothing.
        """
        from ..core import counterfactual as cf
        from ..core.production import PlanStore

        proj = self.project()
        if not (proj / "project.godot").is_file():
            return ToolResult(False, error="no project.godot", kind="no-project",
                              hint="godot_cli_new_project first")
        # One definition of "which scene does this project run", read offline, and a refusal
        # before the GPU seat is taken: the engine's own words about a scene that was never
        # written are not a verdict about the game (`snake_03122026` paid three boots for
        # hearing them). Unknown — a scan that cannot read the project — never refuses.
        refusal = self._preflight_scene(scene, tool="godot_cli_perturb")
        if refusal is not None:
            return refusal
        scene = self._resolved_scene(scene)
        if not scene:
            return ToolResult(False, error="no scene to play", kind="no-main-scene",
                              hint="the offline scan could not read a main scene for this "
                                   "project: pass scene=\"res://scenes/main.tscn\" for a "
                                   "file that is on disk, or write one with godot_cli_scene "
                                   "and register it")
        scene_abs = gp.res_to_path(proj, scene)
        if not self.jail.contains(scene_abs):
            return ToolResult(False, error=f"{scene} resolves outside the workspace", kind="sandbox")
        if not scene_abs.is_file():
            return ToolResult(False, error=f"scene {scene} does not exist", kind="not-found",
                              hint="godot_cli_scene can create it")

        # ---- the hypotheses: whose are they, and can any of them fail? --------------------------
        problems: list[str] = []
        parsed: list = []
        source = ""
        if claims:
            raws = list(claims) if isinstance(claims, (list, tuple)) else [claims]
            parsed, problems = cf.validate_all(raws, source="author")
            source = "given claims"
            if raws and not parsed:
                return ToolResult(False,
                                  error=("".join(problems) or "no claim in that list can be tested"),
                                  kind="counterfactual-invalid",
                                  hint=("each claim must name a kind the harness knows ("
                                        + ", ".join(sorted(cf.VOCAB))
                                        + ") and the observable the game reports — a claim nothing "
                                          "can fail is not a hypothesis"))
        else:
            ws = Path(getattr(self.cfg.paths, "workspace", ".")).expanduser()
            plan = PlanStore(ws).load()
            if plan is None:
                return ToolResult(False,
                                  error="no design on disk, so there is nothing anyone claimed to test",
                                  kind="no-plan",
                                  hint="the design phase writes `.gamebuilder/production.json`; pass "
                                       "claims=[{kind, text, …}] to test hypotheses ad hoc")
            parsed, problems = cf.validate_all(list(plan.causal_claims or []),
                                               source="plan",
                                               feature=str(plan.title or ""))
            source = f"production plan ({plan.title or 'untitled'}, fp {plan.fingerprint()})"
        if not parsed:
            return ToolResult(False,
                              error="nothing was claimed about what causes what, so there is nothing "
                                    "to intervene on",
                              kind="no-causal-claims",
                              hint=("an un-hypothesised game is an un-understood one: add `causal_claims` "
                                    "to the design (property_effect / setting_effect / input_effect, "
                                    "each naming the observable the game must report)"))

        # ---- pre-registration, before the seat is asked for ------------------------------------
        # Same discipline as the invariant lane: the experiment is agreed first, so a rerun after
        # learning an answer cannot quietly drop the awkward claim or halve the frames.
        from ..core.protocol import Protocol, ProtocolStore, capture_stamp, rule_fingerprint
        ws_root = Path(getattr(self.cfg.paths, "workspace", ".")).expanduser()
        proto = Protocol(
            scene=scene,
            rules=sorted({rule_fingerprint(c.kind, c.id, c.args) for c in parsed}),
            trials=2 if deep else 1, frames=int(frames), seed=int(seed),
            actions=sorted({str(c.args.get("action")) for c in parsed
                            if c.args.get("action")}),
            deep_shrink=bool(deep), project=self._fingerprint(proj))
        store = ProtocolStore(ws_root)
        ok_drift, drift_kind, drift_why = store.drift(proto, feature=feature, lane="causal")
        if not ok_drift:
            return ToolResult(False,
                              error=(f"the experiment was pre-registered and this rerun weakens it: "
                                     f"{drift_why}"),
                              kind="protocol-drift",
                              hint=("run the registered experiment (same claims, same frames), or ask "
                                    f"the operator to retire a claim — see .gamebuilder/protocols.jsonl"),
                              meta={"drift": drift_kind, "registered": proto.fingerprint()})
        registered = store.register(proto, feature=feature, role=role, lane="causal")
        stamp = capture_stamp(proto, registered)
        if drift_kind == "new-scene":
            log.info("counterfactual: %s", drift_why)

        out = proj / ".gamebuilder" / "perturb"
        out.mkdir(parents=True, exist_ok=True)
        payload = [{"id": c.id, "kind": c.kind, "text": c.text, **c.args} for c in parsed]
        (out / cf.CLAIMS_FILE).write_text(json.dumps(payload, indent=2,
                                                     sort_keys=True, default=str),
                                          encoding="utf-8")
        self._ensure_spec_recorder()
        self._ensure_script(PERTURB_NAME)
        self._ensure_imported()

        v, facts = self._perturb_run(proj, scene, int(seed), int(frames))
        if facts is None:
            return v

        scan = gp.scan_project(proj)
        mapped = sorted(scan.input_actions or {})
        engine_errors = project_error_messages(v.errors)
        verdicts = cf.evaluate(parsed, facts, mapped_actions=mapped,
                              engine_errors=engine_errors)
        summary = cf.summarise(verdicts)
        attrib = cf.attribution(parsed, facts)

        # The artefact — same currency discipline as the frame review, the playtest record and the
        # spec capture: an old experiment is not evidence about this feature, and the ledger believes
        # these bytes and nothing anyone said about them.
        slug = scene.split("/")[-1].replace(".tscn", "")
        # Named by the *question set*, not only by the scene: the design's claims and a supervisor's
        # ad-hoc probe are different experiments on the same scene, and letting the second overwrite the
        # first would make QA's capture depend on which lane booted last. Same questions ⇒ same file ⇒
        # a re-run is a recalibration, not a pile of near-duplicates.
        # …and keyed by the **seed** as well. Two runs of one question set under one seed are the same
        # experiment repeated, so they share a file (a recalibration, not a pile of near-duplicates);
        # two runs under *different* seeds are different samples of the game, and letting the second
        # overwrite the first would make seed-sensitivity unmeasurable by construction — the very thing
        # `counterfactual.repeatability` exists to read (rule 22's `irreproducible`, applied to causes).
        qfp = cf.fingerprint(*sorted(cf.question_fp(str(c.kind or ""), c.args) for c in parsed))
        slug = f"{slug}-{qfp}-s{int(seed)}" + ("-deep" if deep else "")
        art = out / f"{slug}.json"
        art.write_text(json.dumps({
            "kind": "perturb", "scene": scene, "seed": int(seed), "frames": int(frames),
            # The bytes this experiment was run against. `core/abduction.py` re-asks a refuted claim
            # only when those bytes have moved (§3.5), and it can only do that if the capture says what
            # it was true of.
            "subject_fp": cf.subject_fingerprint(proj),
            "claims": [c.as_dict() for c in parsed],
            "arms": facts.get("claims") or [],
            "verdicts": [x.as_dict() for x in verdicts], "summary": summary,
            "attribution": attrib, "source": source, "problems": problems,
            "instrumented": bool(facts.get("instrumented")),
            "warnings": facts.get("warnings") or [],
            **(stamp if stamp else {}),
        }, indent=2, sort_keys=True), encoding="utf-8")

        ok = summary["refuted"] == 0 and summary["unevidenced"] == 0
        word = ("REFUTED" if summary["refuted"] else
                ("UNMEASURED" if summary["unevidenced"] else
                 ("HELD" if summary["held"] else "INCONCLUSIVE")))
        lines = [f"GODOT PERTURB: {word}  {scene}  ({summary['total']} claim(s), "
                 f"two arms per claim on one seed {seed}, from {source})"]
        lines.append(v.brief(max_errors=6))
        for x in verdicts:
            if x.state == cf.HELD:
                lines.append(f"  ✓ {x.id} [{x.kind}] {x.evidence}")
            elif x.state == cf.REFUTED:
                lines.append(f"  ✗ {x.id} [{x.kind}] {x.evidence}")
                if x.hint:
                    lines.append(f"      fix: {x.hint}")
            elif x.state == cf.UNEVIDENCED:
                lines.append(f"  ? {x.id} [{x.kind}] {x.evidence}")
                if x.hint:
                    lines.append(f"      fix: {x.hint}")
            else:
                lines.append(f"  ! {x.id} [{x.kind}] {x.evidence}")
                if x.hint:
                    lines.append(f"      gauge: {x.hint}")
        if summary["unevidenced"]:
            lines.append("  unevidenced is not held: the game never reported the fact these claims "
                         "need — " + cf.RECORDER_IDIOM)
        if summary["inconclusive"]:
            lines.append("  inconclusive is not held either: the gauge could not move, so nothing was "
                         "learned about those claims — fix the lever (node path, property, setting key, "
                         "mapped action) and run it again")
        for note in (attrib.get("notes") or [])[:4]:
            lines.append(f"  attribution: {note}")
        for p in problems:
            lines.append(f"  refused claim: {p}")

        return ToolResult(ok, content="\n".join(lines),
                          data={"scene": scene, "seed": int(seed), "summary": summary,
                                "verdicts": [x.as_dict() for x in verdicts],
                                "refuted_claims": [x.id for x in verdicts if x.state == cf.REFUTED],
                                "unmeasured": [x.id for x in verdicts
                                               if x.state in (cf.UNEVIDENCED, cf.INCONCLUSIVE)],
                                "attribution": attrib,
                                "artefact": str(art.relative_to(proj)),
                                "claims": len(parsed),
                                "pruned": self._prune_captures("perturb", keep_names=(cf.CLAIMS_FILE,))},
                          meta={"verdict": v})

    def _prune_captures(self, subdir: str, *,
                        keep_names: tuple[str, ...] = ()) -> dict[str, Any]:
        """Bound a lane's capture directory and say what it dropped (`core/artefacts.py`).

        Called by the lane that *writes*, not by a sweeper: the writer knows which directory it filled,
        and a prune living beside the write cannot drift from the naming rule that grew the pile
        (captures are keyed by scene **and seed**, so every re-ask under a new seed is a new file).
        Housekeeping may never cost a feature, so nothing raises here — a failed prune comes back as a
        note, and the pass still runs with its evidence intact.
        """
        try:
            receipt = artefacts.prune(self.project(), subdir,
                                      keep=int(getattr(self.cfg.godot, "capture_keep", 24)),
                                      ledger_root=self.jail.root, keep_names=keep_names)
        except Exception as exc:                                # noqa: BLE001 - tidying is not a gate
            log.debug("capture prune failed for %s", subdir, exc_info=True)
            return {"directory": f".gamebuilder/{subdir}", "notes": [f"prune failed: {exc}"]}
        if receipt.deleted or receipt.protected or receipt.notes:
            log.info("%s", receipt)
        return receipt.to_dict()

    def _perturb_run(self, proj: Path, scene: str, seed: int, frames: int):
        """One boot, two arms per claim. Returns `(verdict, facts)` or `(ToolResult, None)`.

        The caller never learns how the harness was invoked, and a silent harness is a failure it can
        act on rather than an empty dict that reads as 'nothing was refuted'.
        """
        argv = [self.binary(), "--headless", "--path", str(proj), "--script",
                "res://tools/" + PERTURB_NAME, "--",
                f"--scene={scene}", f"--claims=.gamebuilder/perturb/claims.json",
                f"--seed={seed}", f"--frames={max(8, int(frames))}"]
        v = self._run(argv, self.cfg.godot.validate_timeout_s * 2, "perturb", "perturb")
        if not v.perturb:
            return ToolResult(False, content=v.brief(),
                              error="the counterfactual harness reported nothing",
                              kind="perturb-silent",
                              hint="run godot_cli_validate first; a scene that cannot boot produces "
                                   "no arms — and no arms is not a held claim",
                              meta={"verdict": v}), None
        return v, dict(v.perturb)

    # ------------------------------------------------------- project settings
    def project_setting(self, op: str = "get", key: str = "", value: str = "",
                        action: str = "", key_name: str = "", ctrl: bool = False,
                        shift: bool = False, alt: bool = False, meta: bool = False,
                        autoload: str = "", path: str = "", deadzone: float = 0.5) -> ToolResult:
        """Edit `project.godot` as data, not as a text file an agent hopes it formatted correctly.

        The settings an agent gets wrong by hand-editing are autoloads (a missing `*` silently
        disables the autoload), input actions (the `Object(InputEventKey,…)` serialisation is not
        guessable) and the main scene path. Each write is line-oriented, so the human's comments and
        section order survive; and an input binding is read back through `InputMap` in a real engine
        pass, because a binding the engine cannot parse is otherwise indistinguishable from one that
        works.
        """
        proj = self.project()
        pf = proj / "project.godot"
        if not pf.is_file():
            return ToolResult(False, error=f"no project.godot under {self.jail.rel(proj)}",
                              kind="no-project", hint="godot_cli_new_project first")
        op = (op or "get").lower()
        settings = gp.settings_from_file(pf)

        if op == "get":
            if key:
                k = key if "/" in key else f"application/{key}"
                if k not in settings:
                    near = [s for s in sorted(settings) if key in s][:12]
                    return ToolResult(False, error=f"no setting {k!r}", kind="not-found",
                                      hint=("close matches: " + ", ".join(near)) if near else
                                      "list them with godot_cli_inspect(target='settings')")
                return ToolResult(True, content=f"{k} = {settings[k]}",
                                  data={"key": k, "value": settings[k]})
            return ToolResult(True, content="\n".join(f"{k} = {v}" for k, v in sorted(settings.items())),
                              data={"count": len(settings)})

        text = pf.read_text(encoding="utf-8")
        try:
            if op == "set":
                if not key or value == "":
                    return ToolResult(False, error="op=set needs key and value",
                                      kind="bad-arguments",
                                      hint="e.g. key='display/window/size/viewport_width', value='1280'")
                if "/" not in key:
                    return ToolResult(False, error=f"key {key!r} must be 'section/name'",
                                      kind="bad-arguments",
                                      hint="Godot settings are addressed as section/name, e.g. "
                                           "rendering/renderer/rendering_method")
                rendered = value
                if key.endswith("rendering_method") and value not in gp.RENDERERS:
                    return ToolResult(False, error=f"unknown renderer {value!r}", kind="bad-arguments",
                                      hint=f"use one of: {', '.join(gp.RENDERERS)}")
                if value.startswith(("res://", "user://")) and not value.startswith('"'):
                    rendered = f'"{value}"'
                    if not gp.res_to_path(proj, value).is_file() and "icon" not in key:
                        return ToolResult(False, error=f"{value} does not exist — refusing to write "
                                                       f"a setting that points at nothing",
                                          kind="not-found",
                                          hint="create the file first, or fix the path")
                text, msg = gp.set_setting_text(text, key, rendered)
            elif op == "unset":
                if not key:
                    return ToolResult(False, error="op=unset needs key", kind="bad-arguments")
                text, msg = gp.set_setting_text(text, key, "", unset=True)
            elif op == "autoload":
                if not gp.autoload_name_ok(autoload):
                    return ToolResult(False, error=f"invalid autoload name {autoload!r}",
                                      kind="bad-arguments",
                                      hint="an autoload is an identifier: letters, digits, underscore")
                if not path.startswith("res://") or not gp.res_to_path(proj, path).is_file():
                    return ToolResult(False, error=f"autoload script {path or '(none)'} does not exist",
                                      kind="not-found",
                                      hint="write the script first; an autoload of a missing script "
                                           "makes every scene that references it fail at boot")
                text, msg = gp.set_setting_text(text, f"autoload/{autoload}",
                                                f'"*{path}"' if path.startswith("res://") else f'"*res://{path}"')
            elif op == "unautoload":
                if not autoload:
                    return ToolResult(False, error="op=unautoload needs autoload", kind="bad-arguments")
                text, msg = gp.set_setting_text(text, f"autoload/{autoload}", "", unset=True)
            elif op == "input_bind":
                if not action:
                    return ToolResult(False, error="op=input_bind needs action", kind="bad-arguments",
                                      hint="e.g. action='jump', key='space' (or 'k', 'up', 'enter')")
                code = gp.key_constant(key_name)
                if code is None:
                    return ToolResult(False, error=f"unknown key {key_name!r}", kind="bad-arguments",
                                      hint="pass a single character ('k'), a name ('space', 'up', "
                                           "'enter', 'escape', 'f1') or the numeric Key enum value")
                events = [gp.input_event_key_text(code, ctrl=ctrl, shift=shift, alt=alt, meta=meta)]
                text, msg = gp.bind_input_text(text, action, events, deadzone)
            else:
                return ToolResult(False, error=f"unknown op {op!r}", kind="bad-arguments",
                                  hint="op is get | set | unset | autoload | unautoload | input_bind")
        except ValueError as e:
            return ToolResult(False, error=str(e), kind="bad-arguments")

        try:
            pf.write_text(text, encoding="utf-8")
        except OSError as e:
            return ToolResult(False, error=f"could not write {self.jail.rel(pf)}: {e}",
                              kind="io")
        if self.journal:
            self.journal.note_file_op("write", f"{self.jail.rel(pf)}")
        data: dict[str, Any] = {"op": op, "key": key or autoload or action, "message": msg}

        # an input binding is only real once the engine has parsed it back
        if op == "input_bind" and self.caps.have("godot"):
            probe = "\n".join([
                f'var evs := InputMap.action_get_events("{action}")',
                "var out := []",
                "for x in evs:",
                "    out.append(x.get_class() + \":\" + str(x.physical_keycode))",
                'return ", ".join(out) if InputMap.has_action("%s") else "NO ACTION"' % action,
            ])
            check = self.eval_code(probe, timeout_s=25.0)
            seen = check.data.get("value", "") if check.ok else ""
            data["engine_readback"] = str(seen)
            if not check.ok:
                return ToolResult(False,
                                  content=f"{msg}, but the engine could not read it back:\n"
                                          + check.content,
                                  data=data, kind="godot-input",
                                  hint="the binding was written to project.godot but InputMap "
                                       "refused it — check the file is still valid INI")
            data["bound"] = str(seen).strip() != "" and "NO ACTION" not in str(seen)
            if not data["bound"]:
                return ToolResult(False, content=f"{msg}, but InputMap reports no events for "
                                                 f"{action!r} (readback: {seen!r})",
                                  data=data, kind="godot-input",
                                  hint="look for a malformed action block in the [input] section")
            return ToolResult(True, content=f"{msg}; InputMap confirms: {seen}", data=data)
        return ToolResult(True, content=msg + "\n(re-read project.godot with "
                                              "godot_cli_project_setting(op='get', key=…) to see it)",
                          data=data)

    def status(self) -> ToolResult:
        info = self.caps.get("godot")
        tmpl = self.caps.get("godot-templates")
        proj = self.project()
        gd = proj / "project.godot"
        lines = [f"binary: {info.path or 'MISSING'}  version: {info.version or '-'}",
                 f"export templates: {'installed' if tmpl.present else 'NOT INSTALLED'}",
                 f"project: {self.jail.rel(proj)}  project.godot: {gd.is_file()}",
                 f"gdscripts: {len(list(proj.rglob('*.gd'))) if proj.is_dir() else 0}",
                 f"scenes: {len(list(proj.rglob('*.tscn'))) if proj.is_dir() else 0}",
                 f"shaders: {len(list(proj.rglob('*.gdshader'))) if proj.is_dir() else 0}",
                 f"passes: {self.passes} ok / {self.fails} failed",
                 f"last pass ok: {self.last_ok}"]
        if lines[0].endswith("-"):
            lines.append(f"note: {self.caps.install_hint('godot')}")
        return ToolResult(info.present, content="\n".join(lines),
                          data={"present": info.present, "version": info.version,
                                "project": str(proj)},
                          kind="" if info.present else "unavailable")

def specs(cli: GodotCLI) -> list[ToolSpec]:
    req = ("godot",)
    return [
        ToolSpec("godot_cli_validate",
                 "THE verify gate. Three passes: an offline structural scan, an engine pass that "
                 "force-loads every .gd/.tscn/.tres (including files nothing references, which "
                 "`--headless --quit` silently skips), and a headless boot. Returns file:line "
                 "diagnostics and, after the first call, how many errors your last edit fixed. "
                 "Calling it again with nothing changed replays the last verdict instead of "
                 "spending the GPU seat again.",
                 {"type": "object", "properties": {"verbose": {"type": "boolean", "default": True},
                                                   "force": {"type": "boolean", "default": False}},
                  "additionalProperties": False},
                 cli.validate, tier=Tier.HEAVY, category="godot", requires=req,
                 when_to_use="Before EVERY commit, exactly once per batch of edits. The loop may "
                             "not commit while this fails."),
        ToolSpec("godot_cli_audit",
                 "Offline integrity gate — no engine, no GPU seat, no tokens. Finds the failures a "
                 "boot pass cannot see: [ext_resource] paths that do not exist (an unreferenced "
                 "scene with a missing script boots green), bad parent= references, duplicate node "
                 "names, autoloads pointing at nothing, a main scene that is not there, scripts "
                 "with duplicate class_name, and a stale global class cache.",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 cli.audit, tier=Tier.READ, category="godot", requires=req,
                 when_to_use="Cheap enough to run before every expensive pass, and right after "
                             "writing or editing any .tscn/.tres by hand."),
        ToolSpec("godot_cli_api",
                 "Ask the engine — not your memory, not a scraped doc page — what this build has: real "
                 "methods with argument names/types/return, how many trailing arguments are optional, "
                 "properties with their hint_string (so an enum's names and indices come from the build), "
                 "signals, integer constants and the parent class. Answers 'does X exist on this version' "
                 "and 'what exactly does this call take' before a line of GDScript is written.",
                 {"type": "object", "properties": {
                     "classes": {"anyOf": [{"type": "array", "items": {"type": "string"}},
                                           {"type": "string"}],
                                 "description": "engine class names, e.g. ['CharacterBody2D','Timer'] "
                                                "or 'CharacterBody2D,Timer'"},
                     "deep": {"type": "boolean", "default": True,
                              "description": "include inherited members (almost always what you want)"},
                     "timeout_s": {"type": "number", "default": 45.0}},
                  "additionalProperties": False},
                 cli.api_info, tier=Tier.READ, category="godot", requires=req,
                 when_to_use="Before writing or fixing any call into the engine you have not already "
                             "seen work in this project — arity, argument order, return type, enum "
                             "indices, 'is this class even in 4.7'. One boot per uncached batch: ask the "
                             "classes you are about to use together, not one at a time."),
        ToolSpec("godot_cli_inspect",
                 "Read the project as data instead of reading raw .tscn text: node trees with the "
                 "real class and attached script of each node, signal connections, scripts with "
                 "their extends/class_name/funcs/signals, project settings, the input map, and who "
                 "references a given file.",
                 {"type": "object", "properties": {
                     "target": {"type": "string", "enum": ["project", "scene", "scenes", "script",
                                                            "scripts", "settings", "input", "refs"],
                                "default": "project"},
                     "path": {"type": "string", "default": "",
                              "description": "scene/script path for target=scene|script|refs"},
                     "limit": {"type": "integer", "default": 60}},
                  "additionalProperties": False},
                 cli.inspect, tier=Tier.READ, category="godot", requires=req,
                 when_to_use="Before editing a scene you have not seen this session, and before "
                             "deleting or renaming any file (target='refs')."),
        ToolSpec("godot_cli_scene",
                 "Author scenes through the engine (instantiate → mutate → PackedScene.pack → "
                 "ResourceSaver.save), so the .tscn cannot be malformed. op=list reads a tree; "
                 "create/add/set/attach/connect/remove change one. Signal connections are saved "
                 "with CONNECT_PERSIST, and owners are set after add_child — both are things a "
                 "hand-written scene reliably gets wrong.",
                 {"type": "object", "properties": {
                     "op": {"type": "string", "enum": ["list", "create", "add", "set", "attach",
                                                        "connect", "remove"]},
                     "scene": {"type": "string", "description": "res://scenes/main.tscn"},
                     "parent": {"type": "string", "default": ".",
                                "description": "node path to add under ('.' = root)"},
                     "name": {"type": "string", "default": "", "description": "node name for op=add"},
                     "type": {"type": "string", "default": "", "description": "node class, e.g. Label"},
                     "inst": {"type": "string", "default": "",
                              "description": "res:// scene to instantiate as the child"},
                     "node": {"type": "string", "default": "", "description": "target node path"},
                     "props": {"type": "string", "default": "",
                               "description": "name:value pairs separated by ';' — vectors are "
                                              "comma components: position:10,20"},
                     "script": {"type": "string", "default": ""},
                     "signal": {"type": "string", "default": ""},
                     "to": {"type": "string", "default": "."},
                     "method": {"type": "string", "default": ""},
                     "save_as": {"type": "string", "default": ""}},
                  "required": ["op", "scene"], "additionalProperties": False},
                 cli.scene_op, tier=Tier.WRITE, category="godot", requires=req,
                 when_to_use="Prefer this over writing .tscn text with fs_write. Use op=list first "
                             "to see what is actually in the scene."),
        ToolSpec("godot_cli_environment",
                 "Read or author the scene's lighting and post — the thing that separates a lit game "
                 "from a flat one. apply=true writes a WorldEnvironment (tonemapper, glow, SSAO, SSR, "
                 "fog, sky, ambient, colour grade) plus a key/fill/rim directional rig, then re-reads "
                 "the saved file in the engine and reports any property it could not hold. Default "
                 "numbers come from the art bible, so the look target is what ends up in the scene.",
                 {"type": "object", "properties": {
                     "apply": {"type": "boolean", "default": False,
                               "description": "write the lighting, then verify it by reading it back"},
                     "scene": {"type": "string", "default": "",
                               "description": "res://main.tscn (defaults to the project main scene)"},
                     "spec": {"type": "string", "default": "",
                              "description": "optional JSON spec file in the project; empty = use the "
                                             "art bible"},
                     "from_bible": {"type": "boolean", "default": True,
                                   "description": "derive the spec from .gamebuilder/art_bible.json"}},
                  "additionalProperties": False},
                 cli.environment, tier=Tier.WRITE, category="godot", requires=req,
                 when_to_use="apply=true once per scene after authoring it, then check the report. A "
                             "frame with no WorldEnvironment is unlit no matter how good the assets "
                             "are, and the AAA quality bar fails on it."),
        ToolSpec("godot_cli_playtest",
                 "Play the scene headlessly with injected input and judge the art bible's feel "
                 "contract from measured frames: hit-stop freeze length, camera-shake amplitude and "
                 "sound-per-action. Samples the engine's own counters, so 'the loop ran' is a number; "
                 "claims that cannot be evidenced headless come back `unevidenced`, never passed.",
                 {"type": "object", "properties": {
                     "scene": {"type": "string", "default": "",
                               "description": "res://main.tscn (defaults to the project main scene)"},
                     "steps": {"type": "string", "default": "",
                               "description": 'JSON array or in-project file: '
                                              '[{"action":"jump","frame":6,"press":true}]'},
                     "frames": {"type": "integer", "default": 240,
                                "description": "process frames to pump"},
                     "contract": {"type": "object",
                                  "description": "override the bible's feel numbers "
                                                 "(hit_stop_ms, sfx_per_player_action, "
                                                 "shake_amplitude_max, hit_stop_ms_max)"},
                     "from_bible": {"type": "boolean", "default": True}},
                  "additionalProperties": False},
                 cli.playtest, tier=Tier.HEAVY, category="godot", requires=req,
                 when_to_use="Before claiming a feature 'feels good': it is the only check that can "
                             "see a missing hit-stop or an over-shaking camera, and QA's AAA verdict "
                             "reads its artefact."),
        ToolSpec("godot_cli_spec",
                 "Try to break the rules the design promised. Plays the scene on seeded randomised "
                 "input drawn from the project's own InputMap, reads the facts the game reports "
                 "through GBSpec, and falsifies the plan's invariants (score monotonic, score=="
                 "segments+offset, forbidden value, self-overlap, guarded transition, event-after-"
                 "input, reachable, actions mapped, nodes present, no project errors). A broken rule "
                 "comes back with a repro sequence that reproduces; a rule the game never reports on "
                 "comes back `unevidenced`, never passed.",
                 {"type": "object", "properties": {
                     "scene": {"type": "string", "default": "",
                               "description": "res://main.tscn (defaults to the project main scene)"},
                     "invariants": {"type": "array",
                                    "description": "rules to check instead of the plan's: "
                                                   '[{"kind":"monotonic","text":"…",'
                                                   '"args":{"subject":"score"}}]'},
                     "trials": {"type": "integer", "default": 4,
                                "description": "seeded schedules to play (one boot, not N boots)"},
                     "seed": {"type": "integer", "default": 0,
                              "description": "same seed + same game = same schedules, so a "
                                             "counterexample replays"},
                     "frames": {"type": "integer", "default": 180,
                                "description": "process frames pumped per trial"},
                     "steps": {"type": "string", "default": "",
                               "description": 'fixed schedule played as trial 0: JSON array or an '
                                              'in-project file'},
                     "deep_shrink": {"type": "boolean", "default": False,
                                     "description": "delta-debug the counterexample with extra "
                                                    "engine boots (prefix trimming is always free)"},
                     "max_replays": {"type": "integer", "default": 4,
                                     "description": "how many boots deep shrinking may spend"},
                     # The pre-registration stamp needs to know who is asking and about what, and the
                     # schema says `additionalProperties: false` — so a field the lane reads has to be
                     # a field the lane declares, or the registry refuses the call as bad-arguments.
                     "feature": {"type": "string", "default": "",
                                 "description": "feature this experiment is about (stamped into the "
                                                "pre-registration, so a later pass cannot weaken it)"},
                     "role": {"type": "string", "default": "",
                              "description": "who asked (qa|supervisor|…) — bookkeeping on the "
                                             "register, never a permission"}},
                  "additionalProperties": False},
                 cli.spec_check, tier=Tier.HEAVY, category="godot", requires=req,
                 when_to_use="Before anyone says the game's *logic* works — the tests check code you "
                             "wrote, this checks the rules the design claimed. QA reads its artefact "
                             "at the bar; a falsified rule arrives as a repro sequence, not a vibe."),
        ToolSpec("godot_cli_perturb",
                 "Change ONE thing on purpose and measure what moved. Two arms of the same seeded play "
                 "— same schedule, same frozen RNG — differing only in the intervention: a node "
                 "property (`property_effect`), a project setting applied before the arm is built "
                 "(`setting_effect`), or an action pressed in the perturbed arm only (`input_effect`). "
                 "Each claim predicts how a fact the game reports through GBSpec must move. This is the "
                 "only lane that can tell 'speed controls difficulty' from 'speed is decorative': the "
                 "engine sets it, reads it back, and answers — and a gauge that could not move comes "
                 "back `inconclusive`, never `refuted`.",
                 {"type": "object", "properties": {
                     "scene": {"type": "string", "default": "",
                               "description": "res://main.tscn (defaults to the project main scene)"},
                     "claims": {"type": "array",
                                "description": "hypotheses to test instead of the plan's: "
                                               '[{"kind":"property_effect","text":"…","node":'
                                               '"Arena/Snake","property":"speed","value":3,'
                                               '"observable":"score","predict":"increase"}]'},
                     "seed": {"type": "integer", "default": 0,
                              "description": "both arms use it, so a refutation replays"},
                     "frames": {"type": "integer", "default": 180,
                                "description": "process frames pumped per arm"},
                     "deep": {"type": "boolean", "default": False,
                              "description": "widen the experiment (registered as such — narrowing "
                                             "one is refused)"},
                     "feature": {"type": "string", "default": "",
                                 "description": "feature this experiment is about (stamped into the "
                                                "pre-registration, so a later pass cannot weaken it)"},
                     "role": {"type": "string", "default": "",
                              "description": "who asked (qa|supervisor|…) — bookkeeping on the "
                                             "register, never a permission"}},
                  "additionalProperties": False},
                 cli.perturb_check, tier=Tier.HEAVY, category="godot", requires=req,
                 when_to_use="When the loop is about to *explain* something rather than observe it — "
                             "before claiming a lever works, a mechanic causes an outcome, or a setting "
                             "matters. Tests check the code; godot_cli_spec checks the rules; this "
                             "checks the causal story. QA reads its artefact at the bar."),
        ToolSpec("godot_cli_eval",
                 "Run a GDScript snippet inside the running project and get the value back — the "
                 "fast way to answer 'what does this function actually return', 'is the input action "
                 "registered', 'how many children did the scene get after 30 frames'. Errors name "
                 "your own snippet line. Refused: spawning processes or writing outside the project.",
                 {"type": "object", "properties": {
                     "code": {"type": "string",
                              "description": "statements, last line `return <value>`; or top-level "
                                             "funcs plus `func _gb_user()`"},
                     "scene": {"type": "string", "default": "",
                               "description": "instantiate this scene into the tree first"},
                     "frames": {"type": "integer", "default": 0,
                                "description": "process N frames before running the snippet"},
                     "timeout_s": {"type": "number", "default": 30.0}},
                  "required": ["code"], "additionalProperties": False},
                 cli.eval_code, tier=Tier.HEAVY, category="godot", requires=req,
                 when_to_use="Whenever you are about to guess at runtime behaviour. A checked fact "
                             "beats a plausible one."),
        ToolSpec("godot_cli_project_setting",
                 "Read and write project.godot as data: get/set/unset any setting, add or remove an "
                 "autoload, bind a key to an input action. Comments and ordering survive the write, "
                 "and an input binding is confirmed by reading it back through InputMap in a real "
                 "engine pass.",
                 {"type": "object", "properties": {
                     "op": {"type": "string", "enum": ["get", "set", "unset", "autoload",
                                                        "unautoload", "input_bind"],
                            "default": "get"},
                     "key": {"type": "string", "default": "",
                             "description": "section/name, e.g. display/window/size/viewport_width"},
                     "value": {"type": "string", "default": ""},
                     "action": {"type": "string", "default": "", "description": "input action name"},
                     "key_name": {"type": "string", "default": "",
                                  "description": "key to bind: 'space', 'up', 'enter', 'k', 'f1' or a number"},
                     "ctrl": {"type": "boolean", "default": False},
                     "shift": {"type": "boolean", "default": False},
                     "alt": {"type": "boolean", "default": False},
                     "meta": {"type": "boolean", "default": False},
                     "autoload": {"type": "string", "default": "", "description": "autoload name"},
                     "path": {"type": "string", "default": "", "description": "res:// script for autoload"},
                     "deadzone": {"type": "number", "default": 0.5}},
                  "additionalProperties": False},
                 cli.project_setting, tier=Tier.WRITE, category="godot", requires=req,
                 when_to_use="For input maps, autoloads and main-scene wiring — not by editing "
                             "project.godot with fs_edit."),
        ToolSpec("godot_cli_lint",
                 "Fast coverage pass only: load() every .gd, .tscn and .tres in the tree and report "
                 "parse/load errors with file:line — including the ones nothing references yet.",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 cli.lint_scripts, tier=Tier.HEAVY, category="godot", requires=req),
        ToolSpec("godot_cli_import",
                 "Run a headless asset re-import (--import). Needed after adding .obj/.fbx/.png/.tres "
                 "or after adding a class_name — until then the engine does not know the name and "
                 "reports 'identifier not found' in files that are not the problem.",
                 {"type": "object", "properties": {"rescan": {"type": "boolean", "default": True}},
                  "additionalProperties": False},
                 cli.import_assets, tier=Tier.HEAVY, category="godot", requires=req),
        ToolSpec("godot_cli_check_script",
                 "Fast single-file syntax check with --check-only (no full project boot).",
                 {"type": "object", "properties": {"path": {"type": "string"}},
                  "required": ["path"], "additionalProperties": False},
                 cli.check_script, tier=Tier.HEAVY, category="godot", requires=req),
        ToolSpec("godot_cli_test",
                 "Run tests/test_*.gd through the bundled harness; returns the GB_RESULT tally and "
                 "the failing assertions. A run with no tally, or zero tests, is a failure.",
                 {"type": "object", "properties": {
                     "suite": {"type": "string", "default": "",
                               "description": "substring filter on the test file path"},
                     "only": {"type": "string", "default": "",
                              "description": "run only tests whose file or method name contains this"
                                             " — narrowed runs are reported as narrowed"},
                     "timeout": {"type": "number"}}, "additionalProperties": False},
                 cli.run_tests, tier=Tier.HEAVY, category="godot", requires=req,
                 when_to_use="Acceptance gate for a milestone: green tests, unfiltered, then commit."),
        ToolSpec("godot_cli_smoke",
                 "Boot the game headless for N frames to catch runtime crashes and leaked instances.",
                 {"type": "object", "properties": {
                     "scene": {"type": "string", "default": ""},
                     "frames": {"type": "integer", "default": 120}}, "additionalProperties": False},
                 cli.smoke, tier=Tier.HEAVY, category="godot", requires=req),
        ToolSpec("godot_cli_profile",
                 "Sample Performance monitors plus per-frame times (avg/p50/p95/p99/max) and assert "
                 "them against the configured budget. gl=true runs under Xvfb with a real renderer — "
                 "headless has no vsync, so its fps is not a frame-rate measurement and says so.",
                 {"type": "object", "properties": {
                     "scene": {"type": "string", "default": ""},
                     "seconds": {"type": "number", "default": 3.0},
                     "gl": {"type": "boolean", "default": False,
                            "description": "run the real frame loop under xvfb instead of headless"}},
                  "additionalProperties": False},
                 cli.profile, tier=Tier.HEAVY, category="godot", requires=req),
        ToolSpec("godot_cli_screenshot",
                 "Capture a real frame under Xvfb into the project, so a multimodal pass can review "
                 "the art against the GDD.",
                 {"type": "object", "properties": {
                     "scene": {"type": "string", "default": ""},
                     "out": {"type": "string", "default": ".gamebuilder/frames/last.png"},
                     "frames": {"type": "integer", "default": 30},
                     "width": {"type": "integer", "default": 0},
                     "height": {"type": "integer", "default": 0}}, "additionalProperties": False},
                 cli.screenshot, tier=Tier.HEAVY, category="godot", requires=req,
                 when_to_use="Whenever an art/visual claim is about to be made or committed — and "
                             "then vision_inspect the frame you just captured."),
        ToolSpec("godot_cli_export",
                 "Export a release build headlessly using an existing export preset.",
                 {"type": "object", "properties": {
                     "preset": {"type": "string", "default": "Linux/X11"},
                     "out": {"type": "string", "default": ""},
                     "platform": {"type": "string", "default": "Linux"}},
                  "additionalProperties": False},
                 cli.export, tier=Tier.HEAVY, category="godot", requires=req),
        ToolSpec("godot_cli_new_project",
                 "Scaffold a minimal Godot 4 project (project.godot, folders, input map) to start a "
                 "new game. It does not invent a main scene or an icon it has not written: pass the "
                 "design's action names, author the scene with godot_cli_scene, and the result names "
                 "whatever is still missing.",
                 {"type": "object", "properties": {
                     "name": {"type": "string", "default": "Game"},
                     "renderer": {"type": "string", "enum": ["mobile", "forward"], "default": "mobile"},
                     "main_scene": {"type": "string",
                                    "default": "res://scenes/main.tscn"},
                     "actions": {"type": "array", "items": {"type": "string"},
                                 "description": "the input action names this game's design promises "
                                                "(up/down/left/right/jump/restart/…); they are "
                                                "declared with empty bindings until "
                                                "godot_cli_input_map gives them keys"}},
                  "additionalProperties": False},
                 cli.scaffold_project, tier=Tier.WRITE, category="godot"),
        ToolSpec("godot_cli_status",
                 "Report Godot availability, version, project stats and pass history.",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 cli.status, tier=Tier.READ, category="godot"),
    ]
