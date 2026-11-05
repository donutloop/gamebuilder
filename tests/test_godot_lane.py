"""End-to-end Godot lane verification against the real engine on this node.

Skips cleanly when no Godot binary is present so the suite stays portable, but on the
DGX Spark this exercises real `--headless` passes: import, script-coverage lint, boot
validate, the assertion harness, perf monitors, frame capture, and the safety guard.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.config import load_config                      # noqa: E402
from gamebuilder.detect import find_godot_binary, find_godot_projects  # noqa: E402
from gamebuilder.safety.guard import Guard, Tier                # noqa: E402
from gamebuilder.safety.sandbox import WorkspaceJail            # noqa: E402
from gamebuilder.safety.watchdog import MemoryWatchdog          # noqa: E402
from gamebuilder.caps import Caps                               # noqa: E402
from gamebuilder.tools.godot_cli import GodotCLI                # noqa: E402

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
    "scenes/main.tscn": '''[gd_scene load_steps=2 format=3]
[ext_resource type="Script" path="res://scripts/score.gd" id="1"]
[node name="Main" type="Node2D"]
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
        self.proj = build_fixture(self.tmp, with_failing_test=False)
        self.cli = make_cli(self.tmp, self.proj)

    def test_a_green_project_validates(self):
        r = self.cli.validate(verbose=False)
        self.assertTrue(r.ok, r.content)
        self.assertIn("Both passes green", r.content)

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
        self.proj = build_fixture(self.tmp, with_failing_test=True)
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
        self.proj = build_fixture(self.tmp, with_failing_test=False)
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

    def test_export_without_presets_is_actionable(self):
        tmp = Path(tempfile.mkdtemp(prefix="gb-exp-"))
        cli = make_cli(tmp, tmp / "MyGame")
        cli.scaffold_project()
        r = cli.export()
        self.assertFalse(r.ok)
        self.assertEqual(r.kind, "no-presets")
        self.assertIn("export_presets.cfg", r.hint)


if __name__ == "__main__":
    unittest.main(verbosity=2)
