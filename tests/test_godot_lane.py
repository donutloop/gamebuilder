"""End-to-end Godot lane verification against the real engine on this node.

Skips cleanly when no Godot binary is present so the suite stays portable, but on the
DGX Spark this exercises real `--headless` passes: import, script-coverage lint, boot
validate, the assertion harness, perf monitors, frame capture, and the safety guard.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import time
import unittest
import unittest.mock as mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.config import load_config                      # noqa: E402
from gamebuilder.detect import find_godot_binary, find_godot_projects  # noqa: E402
from gamebuilder.safety.guard import Guard, Tier                # noqa: E402
from gamebuilder.safety.sandbox import WorkspaceJail            # noqa: E402
from gamebuilder.safety.watchdog import MemoryWatchdog          # noqa: E402
from gamebuilder.caps import Caps                               # noqa: E402
from gamebuilder.tools.godot_cli import GodotCLI, EVAL_GRACE_S   # noqa: E402

GODOT, SOURCE = find_godot_binary(Path.home())
need_godot = unittest.skipUnless(bool(GODOT), "no Godot 4 binary on this host")

SCRIPTS = {
    "scripts/score.gd": '''extends RefCounted
class_name Score
var value: int = 0
func add(n: int) -> void:
\tvalue += n
func double() -> int:
\treturn value * 2
''',
    "tests/test_score_ok.gd": '''extends RefCounted
func test_accumulates() -> void:
\tvar s := Score.new()
\ts.add(2)
\ts.add(2)
\tGB.expect_eq(s.value, 4, "accumulates")
func test_starts_empty() -> void:
\tGB.expect_eq(Score.new().value, 0, "fresh")
''',
    "tests/test_score_bad.gd": '''extends RefCounted
func test_wrong_math() -> void:
\tvar s := Score.new()
\ts.add(3)
\tGB.expect_eq(s.double(), 99, "deliberately wrong")
''',
    "scripts/main.gd": '''extends Node2D
var score := Score.new()

func _ready() -> void:
	score.add(1)
''',
    "scenes/main.tscn": '''[gd_scene load_steps=3 format=3]
[ext_resource type="Script" path="res://scripts/score.gd" id="1"]
[ext_resource type="Script" path="res://scripts/main.gd" id="2"]
[node name="Main" type="Node2D"]
script = ExtResource("2")
[node name="HUD" type="CanvasLayer" parent="."]
[node name="Score" type="Label" parent="HUD"]
text = "0"
''',
    "gb_assert.gd": None,                     # filled from the shipped template
}

PROJECT_GODOT = """config_version=5
[application]
config/name="GbFixture"
run/main_scene="res://scenes/main.tscn"
config/features=PackedStringArray("4.7", "GL Compatibility")
[rendering]
renderer/rendering_method="gl_compatibility"
renderer/rendering_method.mobile="gl_compatibility"
"""


def build_fixture(root: Path, with_failing_test: bool = True) -> Path:
    proj = root / "project"
    for sub in ("scripts", "tests", "scenes", "assets", "shaders"):
        (proj / sub).mkdir(parents=True, exist_ok=True)
    (proj / "project.godot").write_text(PROJECT_GODOT, encoding="utf-8")
    tmpl = ROOT / "gamebuilder" / "templates" / "godot"
    for rel, body in SCRIPTS.items():
        if body is None:
            continue
        if rel.startswith("tests/") and not with_failing_test:
            continue
        (proj / rel).parent.mkdir(parents=True, exist_ok=True)
        (proj / rel).write_text(body, encoding="utf-8")
    shutil.copy2(tmpl / "gb_assert.gd", proj / "gb_assert.gd")
    return proj


#: One already-imported project per fixture shape, built the first time it is asked for and
#: `copytree`d thereafter. Each test used to build a fresh project and pay a real `godot --import`
#: (~2 s of engine start-up) for the right to run the pass it was actually testing — 40 identical
#: imports a run. It is only honest because `GodotCLI._ensure_imported()` checks the *cache
#: contents* against the declared `class_name`s, so a copy whose cache does not describe its
#: scripts is re-imported by the lane rather than trusted by the test.
_IMPORTED: dict[bool, Path] = {}
_IMPORTED_ROOT: Path | None = None


def imported_project(base: Path, *, with_failing_test: bool = False) -> Path:
    """This test's own copy of the shared, already-imported fixture."""
    global _IMPORTED_ROOT
    if _IMPORTED_ROOT is None:
        _IMPORTED_ROOT = Path(tempfile.mkdtemp(prefix="gb-imported-"))
    if with_failing_test not in _IMPORTED:
        home = _IMPORTED_ROOT / ("bad" if with_failing_test else "clean")
        proj = build_fixture(home, with_failing_test=with_failing_test)
        make_cli(home, proj).import_assets()
        if not (proj / ".godot").is_dir():
            raise RuntimeError(f"godot produced no .godot cache at {proj} — the fixture is not usable")
        _IMPORTED[with_failing_test] = proj
    dest = Path(base) / "project"
    shutil.copytree(_IMPORTED[with_failing_test], dest)
    return dest


def make_cli(workspace: Path, project: Path | None = None) -> GodotCLI:
    cfg = load_config(workspace=workspace)
    cfg.godot.binary = GODOT
    if project is not None:
        cfg.godot.project_path = str(project)
    cfg.host.emergency_gib = 0.5                # do not skip on a busy co-tenant box
    cfg.host.critical_gib = 1.0
    jail = WorkspaceJail(workspace, cfg.safety.deny_write_globs)
    caps = Caps(cfg, workspace).refresh()
    return GodotCLI(cfg, caps, jail, MemoryWatchdog.from_cfg(cfg.host), Guard(), journal=None)


@need_godot
class DetectionTest(unittest.TestCase):
    def test_finds_binary_without_config(self):
        path, source = find_godot_binary(Path.home())
        self.assertTrue(path, "godot must be discoverable with zero configuration")
        self.assertIn(source, ("env", "path", "probe", "home-sweep"))

    def test_finds_project_in_a_subdirectory(self):
        tmp = Path(tempfile.mkdtemp(prefix="gb-detect-"))
        build_fixture(tmp)
        found = find_godot_projects(tmp)
        self.assertEqual([p.name for p in found], ["project"])

    def test_only_one_project_per_subtree(self):
        tmp = Path(tempfile.mkdtemp(prefix="gb-detect2-"))
        build_fixture(tmp)
        build_fixture(tmp / "nested")
        (tmp / "nested" / "project" / "inner").mkdir(exist_ok=True)
        (tmp / "nested" / "project" / "inner" / "project.godot").write_text(PROJECT_GODOT)
        self.assertEqual(len(find_godot_projects(tmp)), 2,
                         "nested project must not double-count its parent")


@need_godot
class ValidateGateTest(unittest.TestCase):
    """The gate must be able to see what the operator's `--quit` gate cannot."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-val-"))
        self.proj = imported_project(self.tmp, with_failing_test=False)
        self.cli = make_cli(self.tmp, self.proj)

    def test_a_green_project_validates(self):
        r = self.cli.validate(verbose=False)
        self.assertTrue(r.ok, r.content)
        self.assertIn("All three passes green", r.content)

    def test_b_unreferenced_broken_script_is_caught(self):
        """THE regression this whole design turns on.

        `--headless --quit` exits 0 with scripts/bad.gd syntactically broken, because
        nothing in a loaded scene references it. validate() must still fail.
        """
        (self.proj / "scripts" / "bad.gd").write_text(
            "extends RefCounted\nfunc broken(\n\tvar x := if else\n", encoding="utf-8")
        r = self.cli.validate(verbose=False)
        self.assertFalse(r.ok, "broken unreferenced script must fail the gate")
        self.assertIn("bad.gd", r.content)

    def test_c_recovers_when_the_error_is_fixed(self):
        bad = self.proj / "scripts" / "bad.gd"
        bad.write_text("extends RefCounted\nfunc broken(\n\tvar x := if else\n", encoding="utf-8")
        self.assertFalse(self.cli.validate(verbose=False).ok)
        bad.write_text("extends RefCounted\nfunc ok() -> int:\n\treturn 42\n", encoding="utf-8")
        self.assertTrue(self.cli.validate(verbose=False).ok)

    def test_d_missing_project_is_actionable(self):
        cli = make_cli(self.tmp, self.tmp / "nowhere")
        r = cli.validate()
        self.assertFalse(r.ok)
        self.assertEqual(r.kind, "no-project")
        self.assertIn("godot_cli_new_project", r.hint)


@need_godot
class TestHarnessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-test-"))
        self.proj = imported_project(self.tmp, with_failing_test=True)
        self.cli = make_cli(self.tmp, self.proj)

    def test_a_detects_the_failing_assertion(self):
        r = self.cli.run_tests()
        self.assertFalse(r.ok)
        self.assertIn("deliberately wrong", r.content)
        t = r.data["tests"]
        self.assertEqual(t["total"], 3)
        self.assertEqual(t["failed"], 1)
        self.assertEqual(t["passed"], 2)

    def test_b_pass_when_the_test_is_fixed(self):
        (self.proj / "tests" / "test_score_bad.gd").write_text(
            'extends RefCounted\nfunc test_wrong_math() -> void:\n'
            '\tvar s := Score.new()\n\ts.add(3)\n\tGB.expect_eq(s.double(), 6, "fixed")\n',
            encoding="utf-8")
        r = self.cli.run_tests()
        self.assertTrue(r.ok, r.content)
        self.assertEqual(r.data["tests"]["failed"], 0)

    def test_c_zero_tests_is_not_green(self):
        for f in (self.proj / "tests").glob("*.gd"):
            f.unlink()
        r = self.cli.run_tests()
        self.assertFalse(r.ok, "a green run with zero tests must not count as a pass")
        self.assertEqual(r.data["tests"]["total"], 0)

    def test_d_harness_is_installed_into_the_project(self):
        self.cli.run_tests()
        self.assertTrue((self.proj / "tools" / "gb_harness.gd").is_file())
        self.assertTrue((self.proj / "gb_assert.gd").is_file())


@need_godot
class PerfAndCaptureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-perf-"))
        self.proj = imported_project(self.tmp, with_failing_test=False)
        self.cli = make_cli(self.tmp, self.proj)

    def test_profile_returns_monitors(self):
        r = self.cli.profile(seconds=0.6)
        self.assertIn("monitors", r.data, r.content)
        self.assertIn("Fps", r.data["monitors"])
        self.assertGreater(r.data["monitors"]["Fps"], 0.0)

    def test_perf_budget_breach_is_reported(self):
        self.cli.cfg.godot.min_fps = 100_000.0            # impossible budget
        r = self.cli.profile(seconds=0.6)
        self.assertFalse(r.ok)
        self.assertIn("PERF BUDGET BREACHED", r.content)

    def test_screenshot_produces_a_png(self):
        r = self.cli.screenshot(out=".gamebuilder/frames/x.png", frames=8)
        if r.kind == "godot-screenshot" and not r.ok:
            self.skipTest(f"no GL context in this environment: {r.content[:160]}")
        self.assertTrue(r.ok, r.content)
        png = Path(r.data["png"])
        self.assertTrue(png.is_file())
        self.assertGreater(png.stat().st_size, 400, "an empty PNG means a black frame")
        self.assertEqual(png.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")


@need_godot
class GuardTest(unittest.TestCase):
    def test_gui_editor_invocation_is_refused(self):
        g = Guard()
        d = g.check_godot([GODOT, "--path", "p", "--editor"])
        self.assertFalse(d.allowed)
        self.assertIn("GUI", d.reason)

    def test_non_headless_pass_is_refused(self):
        d = Guard().check_godot([GODOT, "--path", "p", "--quit"])
        self.assertFalse(d.allowed, "a window-opening pass must not be allowed")
        self.assertIn("--headless", d.reason)

    def test_headless_pass_is_heavy_tier(self):
        d = Guard().check_godot([GODOT, "--headless", "--path", "p", "--quit"])
        self.assertTrue(d.allowed)
        self.assertEqual(d.tier, Tier.HEAVY)

    def test_screenshot_lane_is_allowed_without_headless(self):
        d = Guard().check_godot([GODOT, "--path", "p", "--script", "t.gd", "--", "--screenshot"])
        self.assertTrue(d.allowed)

    def test_impostor_binary_is_refused(self):
        d = Guard().check_godot(["/bin/sh", "--headless"])
        self.assertFalse(d.allowed)


@need_godot
class ScaffoldTest(unittest.TestCase):
    def test_new_project_is_immediately_verifiable(self):
        tmp = Path(tempfile.mkdtemp(prefix="gb-new-"))
        cli = make_cli(tmp, tmp / "MyGame")
        r = cli.scaffold_project(name="MyGame")
        self.assertTrue(r.ok, r.content)
        self.assertTrue((tmp / "MyGame" / "project.godot").is_file())
        (tmp / "MyGame" / "scenes").mkdir(exist_ok=True)
        (tmp / "MyGame" / "scenes" / "main.tscn").write_text(
            '[gd_scene format=3]\n[node name="Main" type="Node2D"]\n', encoding="utf-8")
        v = cli.validate(verbose=False)
        self.assertTrue(v.ok, v.content)

    def test_an_unborn_project_is_not_reported_as_a_broken_one(self):
        """The scaffold no longer invents `scenes/main.tscn`, so the boot pass has nothing to boot.

        Godot exits 1 on `no main scene defined`, and the pass used to answer "the game is broken"
        about a project whose very first feature *is* writing that scene — a red gate the engineer
        could only satisfy by guessing, on a loop that bills every guess. The boot is reported as
        *not run*, lint and the offline scan still decide, and the sentence names the call that sets
        the scene once it exists.
        """
        tmp = Path(tempfile.mkdtemp(prefix="gb-unborn-boot-"))
        cli = make_cli(tmp, tmp / "MyGame")
        cli.scaffold_project(name="MyGame")
        v = cli.validate(verbose=False)
        self.assertTrue(v.ok, v.content)
        self.assertIsNone(v.data["boot_ok"], "nothing booted, so nothing was measured")
        self.assertIn("not run: no main scene yet", v.content)
        self.assertIn("application/run/main_scene", v.content,
                      "the line has to name the door that would make it bootable")
        # and the same pass with a *broken* script is still red — the downgrade is not an escape hatch
        write = tmp / "MyGame" / "scripts" / "broken.gd"
        write.parent.mkdir(exist_ok=True)
        write.write_text("extends Node\nfunc _ready() -> void\n\tbroken(\n", encoding="utf-8")
        (tmp / "MyGame" / "scenes").mkdir(exist_ok=True)
        (tmp / "MyGame" / "scenes" / "main.tscn").write_text(
            '[gd_scene format=3]\n[node name="Main" type="Node2D"]\n', encoding="utf-8")
        r = cli.scaffold_project(name="MyGame")     # re-runs: project.godot exists, so nothing is overwritten
        self.assertTrue(r.ok)
        again = cli.validate(verbose=True, force=True)
        self.assertFalse(again.ok, "a script that cannot parse is a red pass, unborn or not")

    def test_export_without_presets_is_actionable(self):
        tmp = Path(tempfile.mkdtemp(prefix="gb-exp-"))
        cli = make_cli(tmp, tmp / "MyGame")
        cli.scaffold_project()
        r = cli.export()
        self.assertFalse(r.ok)
        self.assertEqual(r.kind, "no-presets")
        self.assertIn("export_presets.cfg", r.hint)



@need_godot
class SceneIntegrityTests(unittest.TestCase):
    """The gate must catch a broken scene, not only a broken script.

    Measured on this box with Godot 4.7.2 arm64: `scenes/levels.tscn` whose [ext_resource] points
    at a script and a texture that do not exist makes `$GODOT --headless --quit` exit **0** and
    print nothing, because nothing ever loads that scene. Before the offline scan, the verify gate
    therefore green-lit a project that crashes the moment the level is entered.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-scene-"))
        self.proj = imported_project(self.tmp, with_failing_test=False)
        self.cli = make_cli(self.tmp, self.proj)
        (self.proj / "scenes" / "levels.tscn").write_text(
            "[gd_scene load_steps=3 format=3]\n"
            '[ext_resource type="Script" path="res://scripts/ghost.gd" id="1"]\n'
            '[ext_resource type="Texture2D" path="res://assets/missing.png" id="2"]\n'
            '[node name="Levels" type="Node2D"]\n'
            'script = ExtResource("1")\n', encoding="utf-8")

    def test_audit_names_the_file_the_line_and_the_missing_target(self):
        r = self.cli.audit()
        self.assertFalse(r.ok)
        self.assertIn("levels.tscn", r.content)
        self.assertIn("res://scripts/ghost.gd", r.content)
        self.assertIn("res://assets/missing.png", r.content)
        self.assertIn(":2", r.content, "the reported line is the [ext_resource] line")

    def test_validate_fails_even_though_the_boot_pass_passes(self):
        """THE regression: boot green + scan red must not be allowed to commit."""
        r = self.cli.validate(verbose=False)
        self.assertFalse(r.ok)
        self.assertTrue(r.data["boot_ok"], "the engine itself still says the project boots")
        self.assertFalse(r.data["scan_ok"], "and the gate still refuses")
        self.assertIn("project scan", r.content)

    def test_the_engine_side_lint_sees_it_too(self):
        """Two independent oracles: the in-engine load() also refuses the broken scene."""
        r = self.cli.lint_scripts()
        self.assertFalse(r.ok, "the engine's own load() of the scene must fail the pass")
        self.assertIn("levels.tscn", r.content)

    def test_a_red_validate_names_the_file_that_broke_in_the_message_the_model_reads(self):
        """The message *is* the fix path, and for a while it was empty.

        A live bootstrap feature wrote a test calling a `GB` helper that did not exist. The lint pass
        found the parse error, `validate` put the diagnostics in `content` and left `error` empty, and
        the model was handed `[godot-validate] ` with nothing in it — so it called the same thing again
        and the circuit breaker halted the session for "the same error twice". The operator's own feed
        was printing the parse error the whole time.
        """
        (self.proj / "scripts" / "hud.gd").write_text(
            "extends Node\n\nfunc draw_score() -> void:\n\tprint(unknown_helper.value)\n",
            encoding="utf-8")
        r = self.cli.validate(verbose=False)
        self.assertFalse(r.ok, r.content)
        self.assertIn("hud.gd", r.to_message(),
                      "the model can only fix the file it is actually told about")
        self.assertNotEqual(r.to_message().strip(), "[godot-validate]",
                            "an empty refusal is a retry, not an instruction")
        # negative control, so the name cannot be coming from a file listing or a count: the same
        # project with the same other faults stops mentioning hud.gd once the parse error is gone
        (self.proj / "scripts" / "hud.gd").write_text(
            "extends Node\n\nfunc draw_score() -> void:\n\tprint(42)\n", encoding="utf-8")
        fixed = self.cli.validate(verbose=False, force=True)
        self.assertNotIn("hud.gd", fixed.to_message(),
                         "the name came from the parse error, not from the project being listed")

    def test_fixing_the_references_turns_the_gate_green(self):
        (self.proj / "scripts" / "ghost.gd").write_text(
            "extends Node2D\nfunc ready_it() -> void:\n\tpass\n", encoding="utf-8")
        (self.proj / "assets").mkdir(exist_ok=True)
        import base64
        (self.proj / "assets" / "missing.png").write_bytes(base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="))
        r = self.cli.validate(verbose=False)
        self.assertTrue(r.ok, r.content)


@need_godot
class TemplateParseTests(unittest.TestCase):
    """A template that does not parse makes every lane silently fail — so parse them in CI.

    This is not ceremony: while writing these lanes three of the templates shipped with GDScript
    errors (adjacent string literals, `DirAccess.file_exists` called statically, and
    `ClassDB.is_parent_class_included`, which does not exist). Each one made its lane report a
    mysterious "Parse error" instead of the project's real errors.
    """

    def test_every_shipped_template_parses_with_the_real_engine(self):
        tmp = Path(tempfile.mkdtemp(prefix="gb-tpl-"))
        proj = imported_project(tmp, with_failing_test=False)
        cli = make_cli(tmp, proj)
        for name in ("gb_lint.gd", "gb_harness.gd", "gb_scene.gd"):
            rel = cli._ensure_script(name)
            v = cli._run([cli.binary(), "--headless", "--path", str(proj), "--check-only",
                          "--script", rel], 60.0, "check", f"tpl-{name}")
            self.assertTrue(v.ok, f"{name} does not parse:\n{v.brief()}")

    def test_get_tree_works_in_an_eval_snippet(self):
        """`get_tree()` is the idiom a model reaches for, and here it used to cost a session.

        The generated eval script extends SceneTree, where `get_tree()` does not exist (AGENTS.md
        records the gotcha). One live run lost five role sessions to it: two identical failures halt a
        session, and the fifth is where a 26-hour build was killed with nothing shipped. The template
        now serves the idiom — the tree *is* self — so the commonest question costs one call instead of
        a session and a halt.
        """
        tmp = Path(tempfile.mkdtemp(prefix="gb-eval-tree-"))
        proj = imported_project(tmp, with_failing_test=False)
        cli = make_cli(tmp, proj)
        res = cli.eval_code("var t := get_tree()\nvar n := 0\nfor c in t.root.get_children():\n"
                            "\tn += 1\nreturn n")
        self.assertTrue(res.ok, f"get_tree() must work in a SceneTree eval:\n{res.content}\n"
                                f"{res.hint}")
        self.assertNotIn("Nonexistent function", res.content or "")

    def test_the_eval_template_parses_after_composition(self):
        from gamebuilder.tools import godot_project as gproj
        tmp = Path(tempfile.mkdtemp(prefix="gb-tpl2-"))
        proj = imported_project(tmp, with_failing_test=False)
        cli = make_cli(tmp, proj)
        (proj / "tools").mkdir(exist_ok=True)
        tmpl = (ROOT / "gamebuilder" / "templates" / "godot" / "gb_eval.gd").read_text()
        for snippet in ("return 1 + 1", "for i in 3:\n\tprint(i)",
                        "func h(n):\n\treturn n\n\nfunc _gb_user():\n\treturn h(1)"):
            src, _, _ = gproj.build_eval_source(tmpl, snippet)
            (proj / "tools" / "gb_eval_gen.gd").write_text(src, encoding="utf-8")
            v = cli._run([cli.binary(), "--headless", "--path", str(proj), "--check-only",
                          "--script", "tools/gb_eval_gen.gd"], 60.0, "check", "tpl-eval")
            self.assertTrue(v.ok, f"snippet {snippet!r} produced an unparseable script:\n{v.brief()}")


@need_godot
class InspectTests(unittest.TestCase):
    """Introspection must not cost an engine boot — that is the whole reason it exists."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-insp-"))
        self.proj = imported_project(self.tmp, with_failing_test=False)
        self.cli = make_cli(self.tmp, self.proj)

    def test_no_engine_process_is_spawned(self):
        from gamebuilder.tools import godot_cli as gc
        real = gc.execute
        calls = []
        def spy(spec):
            calls.append(spec.argv)
            raise AssertionError("inspect/audit must not spawn the engine")
        gc.execute = spy
        try:
            for r in (self.cli.inspect("project"), self.cli.inspect("scenes"),
                      self.cli.inspect("scene", "scenes/main.tscn"),
                      self.cli.inspect("scripts"), self.cli.inspect("input"),
                      self.cli.inspect("refs", "scripts/score.gd"), self.cli.audit()):
                self.assertTrue(r.ok, r.content or r.error)
        finally:
            gc.execute = real
        self.assertEqual(calls, [])

    def test_the_node_tree_comes_back_with_classes_and_scripts(self):
        r = self.cli.inspect("scene", "scenes/main.tscn")
        self.assertIn("Main", r.content)
        self.assertIn("«Node2D»", r.content)
        self.assertIn("HUD/Score", r.content, "children are addressed as the engine addresses them")
        self.assertIn("res://scripts/main.gd", r.content, "the attached script is shown")

    def test_unknown_scene_names_the_scenes_that_do_exist(self):
        r = self.cli.inspect("scene", "scenes/nope.tscn")
        self.assertFalse(r.ok)
        self.assertIn("main.tscn", r.hint)

    def test_refs_answers_before_a_rename_not_after(self):
        r = self.cli.inspect("refs", "scripts/score.gd")
        self.assertIn("main.tscn", r.content)
        r2 = self.cli.inspect("refs", "scripts/lonely.gd")
        self.assertIn("nothing in the project references", r2.content)

    def test_an_unplayable_input_map_is_said_out_loud(self):
        r = self.cli.inspect("input")
        self.assertIn("no input actions", r.content)


@need_godot
class SceneAuthoringTests(unittest.TestCase):
    """`.tscn` written by the engine cannot be malformed — the point of the lane."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-auth-"))
        self.proj = imported_project(self.tmp, with_failing_test=False)
        self.cli = make_cli(self.tmp, self.proj)

    def test_create_add_and_connect_round_trip(self):
        r = self.cli.scene_op("create", "res://scenes/hud.tscn", type="CanvasLayer", name="Hud")
        self.assertTrue(r.ok, r.content)
        r = self.cli.scene_op("add", "res://scenes/hud.tscn", parent=".", name="Score",
                              type="Label", props="text:0")
        self.assertTrue(r.ok, r.content)
        self.assertIn("Hud/Score", r.content)
        body = (self.proj / "scenes" / "hud.tscn").read_text()
        self.assertIn('parent="."', body, "written the way the editor writes it")
        # the child must survive an actual load, not just be present in the text
        again = self.cli.scene_op("list", "res://scenes/hud.tscn")
        self.assertEqual([n["path"] for n in again.data["node_list"]], ["Hud", "Hud/Score"])

    def test_a_same_basename_file_s_error_is_not_attributed_to_the_scene_written(self):
        # The 2026-12-07 run billed a genuine PASS as a failure: the offline scan flagged a *nested*
        # file (GodotProject/scenes/main.tscn, an empty node name), and scene_op matched scan errors
        # to the target by **basename**, so the nested file's error was charged to the scene actually
        # written (scenes/main.tscn). The fix matches the full project-relative path, so a broken
        # sibling with the same basename cannot fail — or halt a session over — a healthy write.
        nested = self.proj / "nested" / "scenes"
        nested.mkdir(parents=True, exist_ok=True)
        (nested / "main.tscn").write_text(
            '[gd_scene format=3]\n\n[node name="" type="Node3D"]\n', encoding="utf-8")
        r = self.cli.scene_op("create", "res://scenes/main.tscn", type="Node3D", name="Main")
        self.assertTrue(r.ok, "the nested file's error was attributed to the scene written:\n"
                              + r.content)
        self.assertTrue((self.proj / "scenes" / "main.tscn").is_file(),
                        "the healthy scene was not written")

    def test_a_property_that_does_not_exist_names_the_real_ones(self):
        self.cli.scene_op("create", "res://scenes/lbl.tscn", type="Label", name="L")
        r = self.cli.scene_op("set", "res://scenes/lbl.tscn", node="L", props="textt:hello")
        self.assertFalse(r.ok)
        self.assertIn("has no property 'textt'", r.content)

    def test_connecting_to_a_missing_handler_is_refused_not_silently_dropped(self):
        self.cli.scene_op("create", "res://scenes/btn.tscn", type="Control", name="Root")
        self.cli.scene_op("add", "res://scenes/btn.tscn", parent=".", name="Go", type="Button")
        r = self.cli.scene_op("connect", "res://scenes/btn.tscn", node="Go", signal="pressed",
                              to=".", method="not_written_yet")
        self.assertFalse(r.ok)
        self.assertIn("not_written_yet", r.content)

    def test_a_signal_the_node_does_not_emit_lists_the_ones_it_does(self):
        self.cli.scene_op("create", "res://scenes/b2.tscn", type="Control", name="Root")
        self.cli.scene_op("add", "res://scenes/b2.tscn", parent=".", name="Go", type="Button")
        r = self.cli.scene_op("connect", "res://scenes/b2.tscn", node="Go", signal="nope",
                              to=".", method="_not_there")
        self.assertFalse(r.ok)
        self.assertIn("pressed", r.content, "the engine's own signal list comes back")

    def test_attaching_a_script_that_cannot_load_is_refused(self):
        self.cli.scene_op("create", "res://scenes/att.tscn", type="Node2D", name="Root")
        r = self.cli.scene_op("attach", "res://scenes/att.tscn", node="Root",
                              script="res://scripts/absent.gd")
        self.assertFalse(r.ok)
        self.assertEqual(r.kind, "not-found")

    def test_an_unknown_op_is_told_what_the_options_are(self):
        r = self.cli.scene_op("teleport", "res://scenes/main.tscn")
        self.assertFalse(r.ok)
        self.assertIn("create", r.hint)

    def test_authored_scene_passes_the_full_gate(self):
        self.cli.scene_op("create", "res://scenes/ship.tscn", type="Node2D", name="Ship")
        self.cli.scene_op("add", "res://scenes/ship.tscn", parent=".", name="Sprite",
                          type="Sprite2D", props="position:10,20")
        self.assertTrue(self.cli.validate(force=True).ok, "the written file must be loadable")


@need_godot
class EvalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-eval-"))
        self.proj = imported_project(self.tmp, with_failing_test=False)
        self.cli = make_cli(self.tmp, self.proj)

    def test_a_value_comes_back(self):
        r = self.cli.eval_code("var s = Score.new()\ns.add(3)\nreturn s.double()")
        self.assertTrue(r.ok, r.content)
        self.assertEqual(r.data["value"], "6", "3 added, doubled — the engine, not an assumption")
        self.assertEqual(r.data["type"], "int")

    def test_a_bare_expression_is_enough(self):
        r = self.cli.eval_code("2 ** 10")
        self.assertTrue(r.ok, r.content)
        self.assertEqual(r.data["value"], "1024")

    def test_a_runtime_error_is_a_failure_and_names_the_snippet_line(self):
        r = self.cli.eval_code("var n = 5\nreturn n.not_a_property")
        self.assertFalse(r.ok, "null with an error is never presented as success")
        self.assertIn("snippet line 2", r.content)

    def test_a_snippet_that_returns_nothing_does_not_count_as_a_pass(self):
        r = self.cli.eval_code("print('side effect only')")
        self.assertFalse(r.ok)
        self.assertIn("proves nothing", r.content)

    def test_a_hanging_snippet_is_killed_and_reported(self):
        # A wedged snippet cannot be stopped from inside (`GB_TIMEOUT` is a cooperative timer and
        # the loop never yields), so the only thing between `while true` and a GPU seat held forever
        # is the wall-clock kill. It used to cost 24 s of the serial lane for a 4 s ask — the outer
        # budget was `timeout_s + 20` — and the test only said `not ok`, which the 20 s of slack
        # made unfalsifiable: a pass that ignored the budget entirely looked identical. Both halves
        # are asserted now: it died of the deadline, and it died *at* the deadline.
        t0 = time.monotonic()
        r = self.cli.eval_code("var i = 0\nwhile true:\n\ti += 1\nreturn i", timeout_s=2)
        wall = time.monotonic() - t0
        self.assertFalse(r.ok)
        self.assertIn("timeout", r.content.lower())
        self.assertLess(wall, 2 + EVAL_GRACE_S + 8,
                        f"a 2 s eval held the seat for {wall:.0f}s — the grace is no longer a grace, "
                        f"and an wedged snippet is queuing the operator's inference behind it")

    def test_the_lane_is_not_a_second_shell(self):
        for bad in ('OS.execute("/bin/echo", ["hi"])', "OS.create_process(['ls'])",
                    'DirAccess.remove_absolute("res://scripts/score.gd")'):
            r = self.cli.eval_code(bad)
            self.assertFalse(r.ok)
            self.assertEqual(r.kind, "eval-refused", bad)

    def test_the_scene_is_boots_before_the_snippet_runs(self):
        r = self.cli.eval_code("return root.get_child_count()",
                               scene="res://scenes/main.tscn", frames=3)
        self.assertTrue(r.ok, r.content)
        self.assertGreater(int(r.data["value"]), 0)

    def test_a_snippet_that_awaits_frames_is_awaited_not_called(self):
        """The commonest thing a model writes to observe the game is `await tree.process_frame`.

        Calling an async function without `await` is a script error in Godot 4: it aborts `_init`
        before `quit()`, so the watchdog then spends the whole timeout on the one GPU seat and
        reports "the snippet never returned" for a snippet that was fine — and two identical
        failures halt the session. Measured on 4.7.2 arm64 (`SCRIPT ERROR: Trying to call an async
        function without "await"`); the template now awaits the snippet's coroutine.
        """
        r = self.cli.eval_code(
            "var t: SceneTree = get_tree()\n"
            "for i in range(5):\n"
            "\tawait t.process_frame\n"
            "return t.root.get_child_count()")
        self.assertTrue(r.ok,
                        f"an async snippet must run, not time out:\n{r.content}\n{r.hint}")
        self.assertNotIn("never returned", r.content or "",
                         "an async snippet was reported as if it had hung")
        self.assertEqual(r.data["type"], "int")


@need_godot
class ValidateCacheTests(unittest.TestCase):
    """A green verdict may be replayed while the bytes are the same; a new engine pass is not free."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-cache-"))
        self.proj = imported_project(self.tmp, with_failing_test=False)
        self.cli = make_cli(self.tmp, self.proj)
        self.assertTrue(self.cli.validate(verbose=False).ok)

    def _count_passes(self, fn):
        from gamebuilder.tools import godot_cli as gc
        real, seen = gc.execute, []
        def spy(spec):
            seen.append(" ".join(spec.argv))
            return real(spec)
        gc.execute = spy
        try:
            fn()
        finally:
            gc.execute = real
        return seen

    def test_an_unchanged_project_runs_no_engine(self):
        argv = self._count_passes(lambda: self.cli.validate(verbose=False))
        self.assertEqual(argv, [], "nothing changed, so nothing should have run")

    def test_a_replayed_verdict_says_it_is_replayed(self):
        r = self.cli.validate(verbose=False)
        self.assertTrue(r.data["cached"])
        self.assertIn("[cached]", r.content)

    def test_an_edit_forces_a_real_pass(self):
        (self.proj / "scripts" / "extra.gd").write_text(
            "extends RefCounted\nfunc two() -> int:\n\treturn 2\n", encoding="utf-8")
        seen: list = []
        result: list = []
        from gamebuilder.tools import godot_cli as gc
        real = gc.execute
        def spy(spec):
            seen.append(" ".join(spec.argv))
            return real(spec)
        gc.execute = spy
        try:
            result.append(self.cli.validate(verbose=False))
        finally:
            gc.execute = real
        self.assertTrue(seen, "a new script must be re-linted, not replayed")
        self.assertNotIn("[cached]", result[0].content)

    def test_touching_a_file_without_changing_it_does_not_cost_a_pass(self):
        f = self.proj / "scripts" / "score.gd"
        f.write_text(f.read_text(), encoding="utf-8")
        self.assertTrue(self.cli.validate(verbose=False).data["cached"])

    def test_force_always_runs(self):
        argv = self._count_passes(lambda: self.cli.validate(verbose=False, force=True))
        self.assertTrue(argv)


@need_godot
class TestFilterAndProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-tf-"))
        self.proj = imported_project(self.tmp, with_failing_test=True)
        self.cli = make_cli(self.tmp, self.proj)

    def test_a_narrowed_run_is_reported_as_narrowed(self):
        r = self.cli.run_tests(only="test_score_ok")
        self.assertTrue(r.ok, r.content)
        self.assertEqual(r.data["tests"]["total"], 2)
        self.assertTrue(r.data["narrowed"])
        self.assertIn("not the whole suite", r.content)

    def test_the_full_run_still_sees_the_failing_test(self):
        r = self.cli.run_tests()
        self.assertFalse(r.ok)
        self.assertFalse(r.data["narrowed"])
        self.assertEqual(r.data["tests"]["total"], 3)

    def test_frame_times_come_back_as_a_distribution_not_an_average(self):
        r = self.cli.profile(seconds=0.4)
        self.assertIn("p95", r.data["frame_ms"], "an average alone hides the hitch")
        for key in ("avg", "p50", "p95", "p99", "max"):
            self.assertIn(key, r.data["frame_ms"])
        self.assertIn("not a frame-rate measurement", r.content,
                      "headless frame times must not be sold as measurements")

    def test_a_wedged_suite_is_stopped_by_its_own_deadline(self):
        # Same shape as the eval case one lane over: `--deadline=` is cooperative and a test that
        # spins forever never returns to check it, so the wall-clock kill is the backstop that has
        # to work. It used to be paid for at the product's 30 s default (33 s of wall, 40 % of this
        # module) while asserting nothing but `not ok`. The bound is what is being proven, so the
        # test states the bound and holds the run to it.
        (self.proj / "tests" / "test_wedge.gd").write_text(
            "extends RefCounted\nfunc test_never_ends() -> void:\n\twhile true:\n"
            "\t\tpass\n", encoding="utf-8")
        budget = 5.0
        t0 = time.monotonic()
        r = self.cli.run_tests(timeout=budget)
        wall = time.monotonic() - t0
        self.assertFalse(r.ok)
        text = (r.content or "").lower()
        self.assertIn("timeout", text, f"the wedged suite must be stopped by its deadline: {r.content}")
        self.assertIn("process group killed", text,
                      "the kill has to take the group — a godot that survives leaves children on the box")
        self.assertLess(wall, budget + 10,
                        f"a {budget:.0f}s test budget took {wall:.0f}s of wall: the deadline did not "
                        f"bind, and the GPU seat was held for the difference")


@need_godot
class ProjectSettingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-set-"))
        self.proj = imported_project(self.tmp, with_failing_test=False)
        self.cli = make_cli(self.tmp, self.proj)

    def test_a_binding_is_read_back_by_the_engine(self):
        r = self.cli.project_setting("input_bind", action="jump", key_name="space")
        self.assertTrue(r.ok, r.content)
        self.assertTrue(r.data["bound"])
        self.assertIn("InputEventKey", r.data["engine_readback"])
        self.assertIn("32", r.data["engine_readback"])
        # and the engine agrees the project now has that action
        check = self.cli.eval_code('return InputMap.has_action("jump")')
        self.assertEqual(check.data["value"], "true")

    def test_setting_a_res_path_that_does_not_exist_is_refused(self):
        r = self.cli.project_setting("set", key="application/run/main_scene",
                                      value="res://scenes/nowhere.tscn")
        self.assertFalse(r.ok)
        self.assertEqual(r.kind, "not-found")

    def test_an_autoload_of_a_missing_script_is_refused(self):
        r = self.cli.project_setting("autoload", autoload="Events",
                                      path="res://autoload/events.gd")
        self.assertFalse(r.ok)
        self.assertIn("does not exist", r.error)

    def test_a_real_autoload_lands_in_the_file_and_the_scan(self):
        (self.proj / "autoload").mkdir(exist_ok=True)
        (self.proj / "autoload" / "events.gd").write_text(
            "extends Node\nsignal scored(n: int)\n", encoding="utf-8")
        r = self.cli.project_setting("autoload", autoload="Events",
                                      path="res://autoload/events.gd")
        self.assertTrue(r.ok, r.content)
        self.assertIn('Events="*res://autoload/events.gd"',
                      (self.proj / "project.godot").read_text())
        self.assertTrue(self.cli.audit().ok, "a working autoload must not trip the audit")

    def test_an_unknown_key_is_told_what_is_accepted(self):
        r = self.cli.project_setting("input_bind", action="jump", key_name="bananna")
        self.assertFalse(r.ok)
        self.assertIn("space", r.hint)



@need_godot
class ChipTests(unittest.TestCase):
    """The live feed is the operator's only view of an unattended run, so a lane that reports a
    number must put that number on the screen — and must never put a dict there instead."""

    def setUp(self):
        from gamebuilder.chips import chip
        self.chip = chip
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-chip-"))
        self.proj = imported_project(self.tmp, with_failing_test=False)
        self.cli = make_cli(self.tmp, self.proj)

    def test_every_new_lane_has_a_measured_chip(self):
        cases = [
            (self.cli.audit(), "godot_cli_audit", "audit"),
            (self.cli.inspect("scene", "scenes/main.tscn"), "godot_cli_inspect", "inspect scene"),
            (self.cli.inspect("refs", "scripts/score.gd"), "godot_cli_inspect", "inspect refs"),
            (self.cli.eval_code("return 6 * 7"), "godot_cli_eval", "eval"),
            (self.cli.scene_op("create", "res://scenes/c.tscn", type="Node2D", name="C"),
             "godot_cli_scene", "scene create"),
            (self.cli.project_setting("input_bind", action="jump", key_name="space"),
             "godot_cli_project_setting", "setting"),
        ]
        for r, name, head in cases:
            c = self.chip(name, ok=r.ok, kind=r.kind or "", head=r.content, data=r.chip_data())
            self.assertTrue(c, f"{name} produced no chip at all")
            self.assertTrue(c.startswith(head), f"{name} chip {c!r} does not name the lane")
            self.assertNotIn("{", c, f"{name} leaked raw JSON into the feed: {c!r}")
            self.assertNotIn("\n", c, f"{name} chip is not one line: {c!r}")

    def test_a_failed_lane_shows_the_refusal_kind_not_a_zero(self):
        r = self.cli.eval_code('OS.execute("/bin/ls", [])')
        c = self.chip("godot_cli_eval", ok=r.ok, kind=r.kind or "", head=r.content,
                      data=r.chip_data())
        self.assertIn("✗", c)
        self.assertIn("eval-refused", c)

    def test_the_chip_carries_nothing_the_lane_never_measured(self):
        r = self.cli.audit()
        d = r.chip_data()
        self.assertNotIn("project", d, "an absolute path is not a measurement")
        self.assertIsInstance(d["errors"], int)

    def test_a_cached_verdict_is_visible_on_the_feed(self):
        self.cli.validate(verbose=False)
        r = self.cli.validate(verbose=False)
        self.assertTrue(r.data["cached"])
        self.assertIn("[cached]", r.content,
                      "the feed must not present a replayed verdict as a fresh measurement")





class _StubCaps:
    """Capabilities without probing: these tests fake the engine process, so nothing here boots."""

    def __init__(self, binary: str = "Godot_v4.7.2-stable_linux.arm64"):
        self._b = binary

    def have(self, name: str) -> bool:
        return True

    def get(self, name: str):
        return type("Info", (), {"path": self._b, "name": name})()

    def install_hint(self, name: str) -> str:
        return f"install {name}"


class _Permit:
    allowed = True
    reason = ""


class _Seat:
    """The GPU gate is `tests/test_gpu.py`'s subject, not these tests'."""

    def heavy(self, name, timeout_s=0.0, need_quiescence=False):
        class _Ctx:
            def __enter__(self_inner): return _Permit()

            def __exit__(self_inner, *a): return False
        return _Ctx()


_PROC_SEQ = [0]


class _Proc:
    """What `util.procs.execute` answers with — including the log file the caller is told about."""

    def __init__(self, out: str = "", code: int = 0, log_dir: Path | None = None):
        self.stdout, self.stderr = out, ""
        self.exit_code, self.wall_s = code, 0.1
        self.timed_out = self.oom_suspected = False
        _PROC_SEQ[0] += 1
        self.stdout_path = ""
        if log_dir is not None:
            f = Path(log_dir) / f"fake-{_PROC_SEQ[0]}.out.log"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(out, encoding="utf-8")
            self.stdout_path = str(f)


GL_BROKEN = ("Godot Engine v4.7.2.stable\n"
             "WARNING: Failed to create wd.xic as the input method or its xim server may not have "
             "started yet.\n"
             "ERROR: Couldn't create Vulkan device (VkResult error -3).\n"
             "ERROR: Couldn't initialize Vulkan device. This may be caused by an incompatible or "
             "outdated graphics driver.\n"
             "ERROR: Failed to initialize driver for device.\n"
             "WARNING: Display driver x11 failed, falling back to wayland.\n"
             "ERROR: Can't connect to a Wayland display.\n"
             "ERROR: Unable to create DisplayServer, all display drivers failed.\n")
GL_WOKING = ("Godot Engine v4.7.2.stable\n"
             "Vulkan 1.4.318 - Forward+ - Using Device #0: Unknown - llvmpipe (LLVM 20.1.2, 128 "
             "bits)\n")


class InstrumentIntegrityTests(unittest.TestCase):
    """The lane's own instruments, believed only after a compare — and a box with no GL says so.

    Both halves come from `Workspace/snake_03122026` (2026-12-03), where 75 minutes and ~1.8M tokens
    bought zero game files:

    * a reviewer's invented advice ("add `async`") was applied to `tools/gb_harness.gd`, and because
      `_ensure_script` copied "unless it is already there", the poisoned harness was never re-read:
      test, boot and screenshot stayed red on the *instrument* while every lane blamed the game;
    * every screenshot pass died on `Couldn't create Vulkan device`, three boots and three GPU-seat
      holds, with no lane ever recording that this box has no working GL — while `VK_DRIVER_FILES`
      pointing at the lavapipe ICD makes the very same command write a real PNG (measured).
    """

    def setUp(self):
        import gamebuilder.tools.godot_cli as gc
        self.gc = gc
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        (self.ws / "project").mkdir()
        (self.ws / "project" / "project.godot").write_text("config_version=5\n", encoding="utf-8")
        self._patches = []
        self._patches.append(mock.patch.object(gc, "ICD_DIRS", (str(self.ws),)))
        self._patches.append(mock.patch.object(gc.gpu, "GATE", _Seat()))
        for p in self._patches:
            p.start()
        (self.ws / "lvp_icd.json").write_text('{"ICD": {"library_path": "libvulkan_lvp.so"}}',
                                              encoding="utf-8")
        self.cli = self._cli()

    def tearDown(self):
        # **Reverse order, or the lane stays stubbed for the rest of the process.** This class
        # patches `godot_cli.execute` twice in one test (the dead-device probe, then the retry that
        # finds an ICD); stopping first-started-first means the second stop restores the *first*
        # fake, and every later test in the module then "runs godot" against a Python function and
        # dies with a Vulkan error it cannot explain. Patches are a stack: unwind them LIFO.
        for p in reversed(self._patches):
            p.stop()
        self._patches = []
        self._tmp.cleanup()

    def _cli(self) -> GodotCLI:
        import gamebuilder.tools.godot_cli as gc
        cfg = load_config(workspace=self.ws)
        cfg.host.emergency_gib = 0.5
        cfg.host.critical_gib = 1.0
        return gc.GodotCLI(cfg, _StubCaps(), WorkspaceJail(self.ws, cfg.safety.deny_write_globs),
                          MemoryWatchdog.from_cfg(cfg.host), Guard(), journal=None)

    def _fake_execute(self, plan):
        """`plan(spec)` -> _Proc. Records every spec it was asked to run."""
        import gamebuilder.tools.godot_cli as gc
        calls: list = []

        def run(spec):
            calls.append(spec)
            return plan(spec)
        self._patches.append(mock.patch.object(gc, "execute", run))
        self._patches[-1].start()
        return calls

    # ------------------------------------------------------------------ instrument
    def _harness(self) -> Path:
        return self.cli.project() / "tools" / "gb_harness.gd"

    def test_an_instrument_the_project_rewrote_is_restored_before_the_pass_and_says_so(self):
        from gamebuilder.tools.godot_cli import TEMPLATES
        self.cli._ensure_harness(self.cli.project())
        good = self._harness().read_bytes()
        self.assertEqual(good, (TEMPLATES / "gb_harness.gd").read_bytes())
        self._harness().write_text(good.decode() + "\nasync func _run_screenshot() -> void:\n"
                                                 "\tpass\n", encoding="utf-8")
        calls = self._fake_execute(lambda spec: _Proc("GODOT TEST: PASS\nGB_RESULT {}\n",
                                                      0, log_dir=self.ws))
        self.cli._ensure_harness(self.cli.project())     # what every heavy pass does first
        v = self.cli._run([self.cli.binary(), "--headless", "--script",
                           "res://tools/gb_harness.gd"], 20.0, "test", "tests")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._harness().read_bytes(), good,
                         "the instrument is the install's, not the author's to rewrite")
        self.assertIn("was not the shipped gb_harness.gd", v.brief(),
                      "a silent repair is a lie by omission — the pass must say it repaired")

    def test_a_patch_a_person_marked_is_kept_and_named(self):
        from gamebuilder.tools.godot_cli import INSTRUMENT_PATCH_MARK
        self.cli._ensure_harness(self.cli.project())
        self._harness().write_text(f"# {INSTRUMENT_PATCH_MARK}\n# kept because this project needs it\n",
                                   encoding="utf-8")
        kept = self._harness().read_text()
        self.cli._ensure_harness(self.cli.project())
        self.assertEqual(self._harness().read_text(), kept,
                         "a person's marked patch is not overwritten by an unattended lane")
        self.assertTrue(any("marked local patch" in n for n in self.cli.instrument_notes()),
                        "keeping it is fine; not saying so is not")

    # ------------------------------------------------------------------------- GL
    def test_a_gl_pass_retries_once_with_a_working_icd_and_caches_the_answer(self):
        def plan(spec):
            good = (spec.env or {}).get("VK_DRIVER_FILES")
            return _Proc(GL_WOKING if good else GL_BROKEN, 1 if not good else 0, log_dir=self.ws)
        calls = self._fake_execute(plan)
        v = self.cli._run([self.cli.binary(), "--screenshot"], 20.0, "screenshot", "screenshot",
                          use_xvfb=True)
        self.assertEqual(len(calls), 2, "one dead boot to learn, one good boot to measure")
        self.assertFalse(v.render_problem)
        self.assertIn("software ICD", "\n".join(v.notes))
        st = self.cli.gl_status()
        self.assertTrue(st["usable"])
        self.assertIn("Using Device", st["device"],
                      "the stamp quotes the engine's own banner, not our hope")
        stamp = self.cli._gl_stamp_path()
        self.assertTrue(stamp.is_file(), "the answer must survive the process, not just the session")
        again = self._fake_execute(lambda spec: _Proc(GL_WOKING, 0, log_dir=self.ws))
        self.cli._gl = None                                  # force a stamp re-read
        self.cli._run([self.cli.binary(), "--screenshot"], 20.0, "screenshot", "screenshot",
                      use_xvfb=True)
        self.assertEqual(len(again), 1, "a probed box must not re-probe every feature")
        self.assertIn("lvp_icd.json", (again[0].env or {}).get("VK_DRIVER_FILES", ""))

    def test_the_measured_icd_fills_in_and_never_overrides_an_operator(self):
        """The fallback ICD is what the probe measured; the operator's word outranks it.

        `procs` builds the child env from `os.environ` and lets the call's `spec.env` win, so the
        first version of this lane let our own probe's cached answer stomp a `VK_DRIVER_FILES` the
        operator had exported. The visible failure: somebody plugs the box into a real GPU (or names
        a different ICD for one pass), and the loop goes on rendering with llvmpipe — under a stamp
        that says `usable`, in a project whose perf numbers are now measured off the wrong device.
        """
        import os
        self.cli._gl_write({"VK_DRIVER_FILES": "/usr/share/vulkan/icd.d/lvp_icd.json"},
                           device="llvmpipe")
        calls = self._fake_execute(lambda spec: _Proc(GL_WOKING, 0, log_dir=self.ws))
        saved = os.environ.get("VK_DRIVER_FILES")
        try:
            os.environ["VK_DRIVER_FILES"] = "/opt/operator/icd.json"
            self.cli._run([self.cli.binary(), "--screenshot"], 20.0, "screenshot", "screenshot",
                          use_xvfb=True)
            # what the child actually sees: `procs` starts from os.environ and lets spec.env win
            def effective(spec):
                return {**os.environ, **(spec.env or {})}
            got = effective(calls[-1]).get("VK_DRIVER_FILES")
            self.assertEqual(got, "/opt/operator/icd.json",
                             "our probe is a fallback, not a veto on the operator's hardware")
            # and this call's own explicit env outranks both
            self.cli._run([self.cli.binary(), "--screenshot"], 20.0, "screenshot", "screenshot",
                          use_xvfb=True, env={"VK_DRIVER_FILES": "/opt/for-this-pass.json"})
            self.assertEqual(effective(calls[-1]).get("VK_DRIVER_FILES"),
                             "/opt/for-this-pass.json")
        finally:
            if saved is None:
                os.environ.pop("VK_DRIVER_FILES", None)
            else:
                os.environ["VK_DRIVER_FILES"] = saved

    def test_a_box_with_no_gl_is_declined_before_the_boot_not_after_it(self):
        calls = self._fake_execute(lambda spec: _Proc(GL_BROKEN))
        self.cli._gl_write({}, dead="no device anywhere")
        # A scene that exists: the scene pre-flight (rule 40) refuses a screenshot of nothing *before*
        # the GL question is asked, and this test is about the GL answer, not about the scene.
        (self.ws / "project" / "scenes").mkdir(exist_ok=True)
        (self.ws / "project" / "scenes" / "main.tscn").write_text(
            '[gd_scene load_steps=1 format=3]\n\n[node name="Main" type="Node2D"]\n', encoding="utf-8")
        r = self.cli.screenshot(scene="res://scenes/main.tscn")
        self.assertFalse(r.ok)
        self.assertEqual(r.kind, "no-gl")
        self.assertEqual(calls, [], "a boot cannot teach a box anything it already said")
        self.assertIn("gl_context.json", r.hint, "the hint must name the door")

    def test_the_vulkan_failure_that_actually_prints_is_a_render_problem(self):
        from gamebuilder.tools.godot_log import parse
        v = parse(GL_BROKEN, kind="screenshot", exit_code=1)
        self.assertTrue(v.render_problem,
                        "the words this box really prints were not in the signature list")
        self.assertNotIn("wd.xic", "\n".join(v.diagnostics),
                         "input-method chatter was the line the operator was shown instead of the "
                         "device failure")
        self.assertIn("Couldn't create Vulkan device", "\n".join(v.diagnostics))


class CrashSignatureTests(unittest.TestCase):
    """The crash scan is a grep, and the headless Dummy renderer prints leak diagnostics about
    *itself* at exit — which turned a successful scene write into a crash.

    On snake_13122026 every scene pass that instantiated a mesh printed the Dummy renderer's
    exit-time "Leaked instance dependency" (at servers/rendering/storage/utilities.cpp), and the
    whole-text scan read it as a project crash: `GB_SCENE add: FAIL … crash: Leaked instance` on a
    file that was written (`saved:true`, nodes on disk), and the model was told to "fix the reported
    cause and re-run" a write that had succeeded. Engine-internal diagnostics are not project errors
    (rule 6); an unambiguous crash still is, and a leak that names the project still is.
    """

    NOISE = ("Godot Engine v4.7.2.stable\n"
             "WARNING: Leaked instance dependency: Bug - did not call instance_notify_deleted "
             "when freeing.\n"
             "   at: ~Dependency (servers/rendering/storage/utilities.cpp:56)\n"
             "ERROR: 1 RID allocations of type 'N13RendererDummy9DummyMeshE' were leaked at exit.\n")

    def test_the_dummy_renderers_own_exit_noise_is_not_a_crash(self):
        from gamebuilder.tools.godot_log import parse
        v = parse(self.NOISE, kind="scene", exit_code=0)
        self.assertEqual(v.crashes, [],
                         "the engine describing its own shutdown is not a project fault")
        self.assertTrue(v.ok)

    def test_a_real_segfault_still_fires_whatever_printed_it(self):
        from gamebuilder.tools.godot_log import parse
        v = parse("Segmentation fault (core dumped)\n", kind="scene", exit_code=139)
        self.assertIn("Segmentation fault", v.crashes)

    def test_a_leak_that_names_the_project_is_still_a_crash(self):
        from gamebuilder.tools.godot_log import parse
        v = parse("WARNING: Leaked instance at res://scripts/player.gd\n", kind="scene",
                  exit_code=0)
        self.assertIn("Leaked instance", v.crashes,
                      "a leak the project owns is a finding, not engine chatter")


@need_godot
class KeyConstantParityTests(unittest.TestCase):
    """Rule 21: a name a producer emits is checked against the producer.

    `godot_project.KEY_CONSTANTS` is a hand-maintained copy of the engine's own `Key` enum, and the
    first version of it was wrong on nearly every special key — `up` was 4194306, which is **TAB**.
    Every project the scaffold bootstrapped therefore bound its arrow keys to Tab/Backtab/
    Backspace/Enter: `snake_13122026_A` ran 16 hours, 45 tests green, and the operator could not
    steer the snake with the arrow keys at all. The table is now measured; this test re-measures it
    against the live binary on every run that has one, so the copy cannot drift from the producer
    again. One boot for the whole table — the enum is read once, compared name by name.
    """

    #: table name -> the engine global that owns it. Godot 4's enum has no left/right modifier
    #: variants, so both spellings resolve to the one constant. A new special-key entry in
    #: `KEY_CONSTANTS` without a row here fails the parity test rather than shipping unmeasured.
    ENGINE_GLOBALS = {
        "escape": "KEY_ESCAPE", "tab": "KEY_TAB", "backtab": "KEY_BACKTAB",
        "backspace": "KEY_BACKSPACE", "enter": "KEY_ENTER", "kp_enter": "KEY_KP_ENTER",
        "insert": "KEY_INSERT", "delete": "KEY_DELETE", "pause": "KEY_PAUSE",
        "print": "KEY_PRINT", "sysreq": "KEY_SYSREQ", "clear": "KEY_CLEAR",
        "home": "KEY_HOME", "end": "KEY_END", "left": "KEY_LEFT", "up": "KEY_UP",
        "right": "KEY_RIGHT", "down": "KEY_DOWN", "pageup": "KEY_PAGEUP",
        "pagedown": "KEY_PAGEDOWN", "shift": "KEY_SHIFT", "ctrl": "KEY_CTRL",
        "meta": "KEY_META", "alt": "KEY_ALT", "capslock": "KEY_CAPSLOCK",
        "numlock": "KEY_NUMLOCK", "f1": "KEY_F1", "f2": "KEY_F2", "f3": "KEY_F3",
        "f4": "KEY_F4", "f5": "KEY_F5", "f6": "KEY_F6", "f7": "KEY_F7", "f8": "KEY_F8",
        "f9": "KEY_F9", "f10": "KEY_F10", "f11": "KEY_F11", "f12": "KEY_F12",
        "f13": "KEY_F13", "lshift": "KEY_SHIFT", "rshift": "KEY_SHIFT",
        "lctrl": "KEY_CTRL", "rctrl": "KEY_CTRL", "lalt": "KEY_ALT", "ralt": "KEY_ALT",
        "lmeta": "KEY_META", "rmeta": "KEY_META", "lsuper": "KEY_META",
        "rsuper": "KEY_META",
    }

    def test_every_special_key_name_in_the_table_is_pinned_against_the_engine(self):
        from gamebuilder.tools import godot_project as gp
        special = {n for n, v in gp.KEY_CONSTANTS.items() if v >= 4194305}
        unpinned = special - set(self.ENGINE_GLOBALS)
        self.assertEqual(unpinned, set(),
                         "a special-key entry with no engine global to compare it against is a "
                         "hand-typed value waiting to be wrong again")
        # and the ASCII half is ASCII, not enum drift
        for n, v in gp.KEY_CONSTANTS.items():
            if v < 4194305:
                self.assertTrue(32 <= v <= 126, f"{n}={v} is neither a Key enum value nor ASCII")

    def test_the_table_equals_the_builds_own_key_enum(self):
        import subprocess
        import tempfile
        from gamebuilder.tools import godot_project as gp
        globals_needed = sorted(set(self.ENGINE_GLOBALS.values()))
        with tempfile.TemporaryDirectory(prefix="gb-keyparity-") as tmp:
            proj = Path(tmp)
            (proj / "project.godot").write_text(
                "config_version=5\n[application]\nconfig/name=\"KeyParity\"\n", encoding="utf-8")
            lines = ["extends SceneTree", "func _initialize() -> void:"]
            for g in globals_needed:
                lines.append(f"\tprint(\"{g}=\", {g})")
            lines.append("\tquit(0)")
            (proj / "gb_key_parity.gd").write_text("\n".join(lines) + "\n", encoding="utf-8")
            res = subprocess.run(
                [GODOT, "--headless", "--path", str(proj), "--script", "res://gb_key_parity.gd"],
                capture_output=True, text=True, timeout=120)
        measured = {}
        for line in res.stdout.splitlines():
            if "=" in line and line.split("=", 1)[0].strip() in globals_needed:
                name, _, val = line.partition("=")
                try:
                    measured[name.strip()] = int(val.strip())
                except ValueError:
                    pass
        self.assertEqual(len(measured), len(globals_needed),
                         f"the engine did not answer for every constant:\n{res.stdout[-400:]}\n"
                         f"{res.stderr[-400:]}")
        for name, global_name in self.ENGINE_GLOBALS.items():
            self.assertEqual(gp.key_constant(name), measured[global_name],
                             f"key_constant({name!r}) disagrees with the engine's {global_name} — "
                             "the table is a copy of the producer's enum and the producer moved")


if __name__ == "__main__":
    unittest.main(verbosity=2)
