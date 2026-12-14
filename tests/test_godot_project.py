"""Offline tests for `godot_project` — the structural read that needs no engine.

These run with Godot absent. That is the point: the lane's whole claim is that a missing
`[ext_resource]` target, a bad `parent=` and an autoload pointing at nothing are knowable from
the bytes on disk, before an engine pass is spent (and before the GPU seat is taken from
inference).

Fixtures are real Godot 4.7 serialisation, transcribed from what the engine itself writes — the
one case that made this module's existence necessary is reproduced verbatim in
`BrokenSceneTests`: a scene referencing a script and a texture that do not exist, which
`$GODOT --headless --quit` reports nothing about.
"""

from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.tools import godot_project as gp                         # noqa: E402

PROJECT_GODOT = """config_version=5

[application]

config/name="Fixture"
run/main_scene="res://scenes/main.tscn"
config/features=PackedStringArray("4.7", "GL Compatibility")
"""

MAIN_TSCN = """[gd_scene load_steps=2 format=3]

[ext_resource type="Script" path="res://scripts/main.gd" id="1_aaa"]

[node name="Main" type="Node2D"]
script = ExtResource("1_aaa")

[node name="HUD" type="CanvasLayer" parent="."]

[node name="Score" type="Label" parent="HUD"]
text = "0"

[node name="Button" type="Button" parent="HUD"]

[connection signal="pressed" from="HUD/Button" to="." method="on_pressed"]
"""

MAIN_GD = """extends Node2D
class_name Main
signal scored(points: int)

@onready var label: Label = $HUD/Score

func _ready() -> void:
\tvar cfg = load("res://assets/config.tres")
\tprint(cfg)

func on_pressed() -> void:
\tscored.emit(1)
"""


def workspace() -> Path:
    return Path(tempfile.mkdtemp(prefix="gb-proj-"))


def write(proj: Path, rel: str, text: str) -> Path:
    p = proj / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def base_project(extra: dict[str, str] | None = None) -> Path:
    proj = workspace() / "project"
    write(proj, "project.godot", PROJECT_GODOT)
    write(proj, "scenes/main.tscn", MAIN_TSCN)
    write(proj, "scripts/main.gd", MAIN_GD)
    write(proj, "assets/config.tres", '[gd_resource type="Resource" format=3]\n\n[resource]\n')
    for rel, text in (extra or {}).items():
        write(proj, rel, text)
    return proj


class SettingsParseTests(unittest.TestCase):
    def test_flat_keys_and_quoted_values(self):
        s = gp.parse_settings(PROJECT_GODOT)
        self.assertEqual(gp.get_setting(s, "application/config/name"), "Fixture")
        self.assertEqual(gp.get_setting(s, "application/run/main_scene"), "res://scenes/main.tscn")

    def test_multiline_input_action_survives(self):
        text = PROJECT_GODOT + '\n[input]\n\njump={\n"deadzone": 0.5,\n"events": [Object(InputEventKey,"resource_local_to_scene":false,"physical_keycode":32)]\n}\n'
        s = gp.parse_settings(text)
        self.assertIn("input/jump", s)
        self.assertIn("physical_keycode", s["input/jump"])

    def test_comments_are_ignored_and_an_unterminated_value_does_not_swallow_the_file(self):
        text = ("; a comment\n# another\nconfig_version=5\n[application]\n"
                'config/name="C"\n\n[audio]\n\ndriver/enable_output=false\n')
        s = gp.parse_settings(text)
        self.assertEqual(gp.get_setting(s, "application/config/name"), "C")
        self.assertEqual(s.get("audio/driver/enable_output"), "false")
        # an unterminated bracket is a truncated hand-edit: it must not raise, and everything
        # before it must still be readable
        broken = "[application]\nconfig/name=\"C\"\nweird=[1,2\nmore\n"
        self.assertEqual(gp.get_setting(gp.parse_settings(broken), "application/config/name"), "C")


class SettingsWriteTests(unittest.TestCase):
    def test_set_preserves_comments_and_other_keys(self):
        text = '; human note\n[application]\nconfig/name="X"   \n# keep me\n[rendering]\n'
        out, msg = gp.set_setting_text(text, "display/window/size/viewport_width", "1600")
        self.assertIn("; human note", out)
        self.assertIn("# keep me", out)
        self.assertIn('config/name="X"', out)
        self.assertIn("window/size/viewport_width=1600", out)
        self.assertIn("created [display]", msg)

    def test_replace_in_place_and_idempotence(self):
        out, _ = gp.set_setting_text(PROJECT_GODOT, "application/config/name", '"Other"')
        self.assertIn('config/name="Other"', out)
        self.assertNotIn('config/name="Fixture"', out)
        out2, msg2 = gp.set_setting_text(out, "application/config/name", '"Other"')
        self.assertIn("already set", msg2)
        self.assertEqual(out2.count("config/name="), 1, "must not duplicate the key")

    def test_unset(self):
        out, msg = gp.set_setting_text(PROJECT_GODOT, "application/run/main_scene", "", unset=True)
        self.assertNotIn("run/main_scene", out)
        self.assertIn("removed", msg)

    def test_key_without_section_is_refused(self):
        with self.assertRaises(ValueError):
            gp.set_setting_text(PROJECT_GODOT, "main_scene", "1")

    def test_input_bind_writes_the_canonical_event_and_keeps_existing(self):
        first, msg = gp.bind_input_text(PROJECT_GODOT, "jump",
                                        [gp.input_event_key_text(gp.key_constant("space"))])
        self.assertIn("Object(InputEventKey", first)
        self.assertIn('"physical_keycode":32', first)
        second, msg2 = gp.bind_input_text(first, "jump",
                                          [gp.input_event_key_text(gp.key_constant("d"))])
        self.assertIn('"physical_keycode":68', second)
        self.assertIn('"physical_keycode":32', second)   # the earlier binding survives
        self.assertEqual(second.count('"physical_keycode"'), 2)
        third, msg3 = gp.bind_input_text(second, "jump",
                                         [gp.input_event_key_text(gp.key_constant("space"))])
        self.assertIn("already had those bindings", msg3)
        self.assertEqual(third.count('"physical_keycode"'), 2, "no duplicate events")

    def test_a_new_action_survives_the_engine_and_the_scanner(self):
        # `bind_input_text` has three write paths: create a whole `[input]` section, append a new action
        # to one that exists, and update an action already there (the last one has its own test above).
        # Only the middle one was broken: it wrote a bare `{…}` block with no key in front of it, so
        # Godot parsed no action at all while the tool reported "created input action 'boost'" — and a
        # bug that fires on one of three paths is exactly what a happy-path test misses.
        #
        # The assertions run through the scanner (`[input]` → `input_actions`) and a fresh
        # `settings_from_file`, because that pair is the oracle the whole harness trusts: `input_mapped`
        # in the invariant lane, the perturb harness's schedule, `gamebuilder status`. One fixture is
        # written the way Godot itself writes it (unquoted `jump=`) so the writer is tested against the
        # bytes a real project presents, not against its own formatting.
        branches = (
            ("appended to an existing [input]", PROJECT_GODOT + '\n[input]\n\njump={\n'
             '"deadzone": 0.5,\n"events": []\n}\n', ["boost", "jump", "roll"]),
            ("into a file with no [input] section", PROJECT_GODOT, ["boost", "roll"]),
        )
        for label, base, expected in branches:
            with self.subTest(branch=label):
                out, msg = gp.bind_input_text(base, "boost",
                                              [gp.input_event_key_text(gp.key_constant("b"))])
                self.assertIn("created", msg, f"{label}: {msg}")
                proj = base_project()
                (proj / "project.godot").write_text(out, encoding="utf-8")
                names = {str(k).split("/")[-1].strip('"') for k in gp.settings_from_file(
                    proj / "project.godot") if str(k).startswith("input/")}
                self.assertIn("boost", names,
                              f"{label}: the written file parses without the action: {sorted(names)}")
                self.assertIn("boost", gp.scan_project(proj).input_actions,
                              f"{label}: the scanner that gates `input_mapped` cannot see a binding "
                              f"the tool just made")
                out2, _ = gp.bind_input_text(out, "roll",
                                             [gp.input_event_key_text(gp.key_constant("r"))])
                (proj / "project.godot").write_text(out2, encoding="utf-8")
                self.assertEqual(sorted(gp.scan_project(proj).input_actions), expected,
                                 f"{label}: a second new action was lost, or an old one overwritten")

    def test_key_names_map_to_godot_constants(self):
        self.assertEqual(gp.key_constant("space"), 32)
        self.assertEqual(gp.key_constant("A"), 65)
        self.assertEqual(gp.key_constant("escape"), 4194305)
        self.assertIsNone(gp.key_constant("not-a-key"))

    def test_the_arrow_keys_are_the_arrow_keys(self):
        """The values are measured from the engine, and the first table was wrong on every one of
        these: `up` was 4194306 — **TAB** — so every scaffolded project bound its arrow keys to
        Tab/Backtab/Backspace/Enter and shipped a game the operator could not steer with them
        (`snake_13122026_A`: 16 hours, 45 green tests, zero working arrow keys). The engine parity
        test in `tests/test_godot_lane.py` pins the same numbers against the live binary; this one
        is the offline regression guard so a hand-edit cannot silently re-break them.
        """
        self.assertEqual(gp.key_constant("up"), 4194320)
        self.assertEqual(gp.key_constant("down"), 4194322)
        self.assertEqual(gp.key_constant("left"), 4194319)
        self.assertEqual(gp.key_constant("right"), 4194321)
        self.assertEqual(gp.key_constant("tab"), 4194306)
        self.assertEqual(gp.key_constant("backspace"), 4194308)
        self.assertEqual(gp.key_constant("enter"), 4194309)
        # the `key*` spellings resolve through the same one table, not a second copy of it
        self.assertEqual(gp.key_constant("keyup"), gp.key_constant("up"))
        self.assertEqual(gp.key_constant("key_left"), gp.key_constant("left"))
        # and the WASD half that always worked stays worked
        self.assertEqual(gp.key_constant("w"), 87)
        self.assertEqual(gp.key_constant("a"), 65)


class SceneParseTests(unittest.TestCase):
    def setUp(self):
        self.proj = base_project()
        self.sc = gp.parse_scene(self.proj / "scenes/main.tscn", "scenes/main.tscn",
                                 "res://scenes/main.tscn")

    def test_node_tree_is_resolved_with_scripts(self):
        paths = [n.path for n in self.sc.nodes]
        # Godot addresses children *relative to the root*, and the root's own name is not part of
        # the path — `get_node("HUD/Score")`, not "Main/HUD/Score". The parser keeps the engine's
        # semantics so a path copied out of here can be pasted into get_node().
        self.assertEqual(paths, ["Main", "Main/HUD", "Main/HUD/Score", "Main/HUD/Button"],
                         "paths are root-inclusive, the way the engine lane prints and addresses them")
        self.assertEqual(self.sc.nodes[0].script, "res://scripts/main.gd")
        self.assertEqual(self.sc.nodes[2].type, "Label")

    def test_tree_lines_are_indented_and_named(self):
        lines = self.sc.tree_lines()
        self.assertIn("HUD/Score", lines[2])
        self.assertTrue(lines[2].startswith("  "), "depth is shown by indentation")
        self.assertTrue(any("signal HUD/Button.pressed -> " in l and "on_pressed" in l
                            for l in lines))

    def test_connections_are_read(self):
        self.assertEqual(self.sc.connections[0].signal, "pressed")
        self.assertEqual(self.sc.connections[0].method, "on_pressed")


class InspectScenePathTests(unittest.TestCase):
    """`snake_03122026` (2026-12-08): eight failed calls in one session — the model kept asking
    `godot_cli_inspect(target="scene", path="GodotProject/scenes/main.tscn")`, the workspace-relative
    spelling of the project's own scene (the default project directory is literally `GodotProject/`).
    When the literal lookup misses and the path is prefixed with the project's own directory name,
    the scan gets a second chance with the prefix stripped — the scan decides, never a guess."""

    def setUp(self):
        from gamebuilder.config import load_config
        from gamebuilder.safety.guard import Guard
        from gamebuilder.safety.watchdog import MemoryWatchdog
        from gamebuilder.safety.sandbox import WorkspaceJail
        from gamebuilder.tools.godot_cli import GodotCLI

        self.ws = Path(tempfile.mkdtemp(prefix="gb-inspect-"))
        proj = self.ws / "GodotProject"
        write(proj, "project.godot", PROJECT_GODOT)
        write(proj, "scenes/main.tscn", MAIN_TSCN)
        write(proj, "scripts/main.gd", MAIN_GD)

        class Caps:
            def have(self, k): return False
            def path(self, *a, **k): return None
            def get(self, k):
                return type("B", (), {"path": None, "found": False, "version": "",
                                      "reason": "stub"})()

        cfg = load_config(workspace=self.ws)
        self.cli = GodotCLI(cfg, Caps(), WorkspaceJail(self.ws, cfg.safety.deny_write_globs),
                            MemoryWatchdog.from_cfg(cfg.host), Guard(), journal=None)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_the_workspace_relative_spelling_of_the_projects_own_scene_resolves(self):
        r = self.cli.inspect(target="scene", path="GodotProject/scenes/main.tscn")
        self.assertTrue(r.ok, r.error)
        self.assertIn("main.tscn", r.content)

    def test_a_genuinely_missing_scene_still_refuses_and_names_the_known_ones(self):
        # The mutation direction: normalisation may never become a lookup that always answers.
        r = self.cli.inspect(target="scene", path="GodotProject/scenes/nowhere.tscn")
        self.assertFalse(r.ok)
        self.assertEqual(r.kind, "not-found")
        self.assertIn("scenes/main.tscn", r.hint,
                      "the refusal must name the scenes that do exist")


class ScriptScanTests(unittest.TestCase):
    def test_scripts_are_summarised(self):
        scan = gp.scan_project(base_project())
        info = scan.scripts["res://scripts/main.gd"]
        self.assertEqual(info.class_name, "Main")
        self.assertEqual(info.extends, "Node2D")
        self.assertIn("scored", info.signals)
        self.assertIn("on_pressed", info.funcs)
        self.assertIn("res://assets/config.tres", info.refs)


class BrokenSceneTests(unittest.TestCase):
    """The reason this module exists — measured against Godot 4.7.2 arm64.

    `$GODOT --headless --quit` exits 0 and prints nothing for this project, because nothing ever
    loads `scenes/levels.tscn`. An agent can therefore ship a scene whose script and texture do
    not exist and watch the verify gate go green.
    """

    def setUp(self):
        self.proj = base_project({
            "scenes/levels.tscn": '[gd_scene load_steps=3 format=3]\n'
                                  '[ext_resource type="Script" path="res://scripts/ghost.gd" id="1"]\n'
                                  '[ext_resource type="Texture2D" path="res://assets/missing.png" id="2"]\n'
                                  '[node name="Levels" type="Node2D"]\n'
                                  'script = ExtResource("1")\n',
        })
        self.scan = gp.scan_project(self.proj)
        self.codes = {p.code for p in self.scan.problems}

    def test_missing_ext_resources_are_errors_with_lines(self):
        self.assertFalse(self.scan.ok)
        hits = [p for p in self.scan.errors() if p.code == "missing-ext-resource"]
        self.assertEqual(len(hits), 2)
        self.assertEqual({h.line for h in hits}, {2, 3}, "the reported line is the [ext_resource]")
        self.assertTrue(all("levels.tscn" in h.file for h in hits))
        self.assertTrue(all("godot_cli" in h.hint or "reference" in h.hint for h in hits))

    def test_brief_names_the_problem_without_being_asked(self):
        self.assertIn("ghost.gd", self.scan.brief())

    def test_load_of_a_missing_resource_in_code_is_caught(self):
        proj = base_project({"scripts/uses.gd": 'extends RefCounted\nfunc f():\n'
                                                '\treturn load("res://scripts/absent.gd")\n'})
        codes = {p.file: p.code for p in gp.scan_project(proj).errors()}
        self.assertEqual(codes.get("scripts/uses.gd"), "missing-loaded-resource")


class StructuralProblemTests(unittest.TestCase):
    def codes(self, rel: str, text: str) -> set[str]:
        proj = base_project({rel: text})
        return {p.code for p in gp.scan_project(proj).problems}

    def test_bad_parent_reference(self):
        self.assertIn("bad-node-parent", self.codes("scenes/bad.tscn",
            '[gd_scene format=3]\n[node name="A" type="Node2D" parent="Ghost"]\n'))

    def test_duplicate_node_names(self):
        self.assertIn("duplicate-node", self.codes("scenes/bad.tscn",
            '[gd_scene format=3]\n[node name="A" type="Node2D"]\n'
            '[node name="B" type="Node2D" parent="A"]\n'
            '[node name="B" type="Node2D" parent="A"]\n'))

    def test_slash_in_node_name(self):
        self.assertIn("bad-node-name", self.codes("scenes/bad.tscn",
            '[gd_scene format=3]\n[node name="A" type="Node2D"]\n'
            '[node name="UI/Score" type="Label" parent="A"]\n'))

    def test_script_ext_resource_declared_but_missing(self):
        self.assertIn("unknown-ext-resource-id", self.codes("scenes/bad.tscn",
            '[gd_scene format=3]\n[node name="A" type="Node2D"]\nscript = ExtResource("nope")\n'))

    def test_script_attached_to_a_non_script_resource(self):
        self.assertIn("wrong-resource-type", self.codes("scenes/bad.tscn",
            '[gd_scene format=3]\n[ext_resource type="Texture2D" path="res://assets/config.tres" '
            'id="t"]\n[node name="A" type="Node2D"]\nscript = ExtResource("t")\n'))

    def test_connection_to_a_node_that_is_not_there(self):
        self.assertIn("bad-connection", self.codes("scenes/bad.tscn",
            '[gd_scene format=3]\n[node name="A" type="Node2D"]\n'
            '[connection signal="ready" from="Ghost" to="." method="f"]\n'))

    def test_malformed_header(self):
        self.assertIn("malformed-scene", self.codes("scenes/bad.tscn", 'node name="A"\n'))

    def test_load_steps_mismatch_is_a_warning_not_a_block(self):
        proj = base_project({"scenes/extra.tscn":
                             '[gd_scene load_steps=9 format=3]\n[node name="A" type="Node2D"]\n'})
        scan = gp.scan_project(proj)
        self.assertTrue(scan.ok, "a wrong load_steps must not block a milestone")
        self.assertIn("load-steps-mismatch", {p.code for p in scan.warnings()})


class TscnFormatHardeningTests(unittest.TestCase):
    """The TSCN spec (godot-docs/engine_details/file_formats/tscn.rst) names import failures the
    boot pass cannot see: `--quit` never loads an unreferenced scene, so a second root, a root
    with a parent, or a resource reference to an id the file never declares all pass verify green
    and only explode when something finally loads the scene. These are the offline oracle's job.
    Every check is asserted both ways — the defect is caught, and a healthy file is not accused."""

    def codes(self, rel: str, text: str) -> set[str]:
        return {p.code for p in gp.scan_project(base_project({rel: text})).problems}

    def scan_of(self, rel: str, text: str):
        return gp.scan_project(base_project({rel: text}))

    # --- scene root structure -------------------------------------------------------------
    def test_a_second_root_is_an_error(self):
        # tscn.rst: "All scene files should have exactly one scene root. If it doesn't, Godot
        # will fail to import the file." A node with no parent= after the first is a second root.
        self.assertIn("second-root", self.codes("scenes/bad.tscn",
            '[gd_scene format=3]\n[node name="A" type="Node2D"]\n'
            '[node name="B" type="Node2D"]\n'))
        self.assertFalse(self.scan_of("scenes/bad.tscn",
            '[gd_scene format=3]\n[node name="A" type="Node2D"]\n'
            '[node name="B" type="Node2D"]\n').ok, "a second root blocks the milestone")

    def test_a_root_that_carries_a_parent_is_an_error(self):
        # The root must have NO parent= attribute. parent="." keeps it out of bad-node-parent so
        # this asserts the new check in isolation.
        self.assertIn("bad-scene-root", self.codes("scenes/bad.tscn",
            '[gd_scene format=3]\n[node name="A" type="Node2D" parent="."]\n'))

    def test_a_healthy_single_root_is_not_accused(self):
        codes = self.codes("scenes/bad.tscn",
            '[gd_scene format=3]\n[node name="A" type="Node2D"]\n'
            '[node name="B" type="Node2D" parent="."]\n')
        self.assertNotIn("second-root", codes)
        self.assertNotIn("bad-scene-root", codes)

    # --- undeclared resource references ---------------------------------------------------
    def test_a_property_referencing_an_undeclared_ext_resource_is_an_error(self):
        self.assertIn("unknown-resource-ref", self.codes("scenes/bad.tscn",
            '[gd_scene format=3]\n[node name="A" type="Node2D"]\n'
            'mesh = ExtResource("nope")\n'))

    def test_a_property_referencing_an_undeclared_sub_resource_is_an_error(self):
        self.assertIn("unknown-resource-ref", self.codes("scenes/bad.tscn",
            '[gd_scene format=3]\n[node name="A" type="Node2D"]\n'
            'shape = SubResource("nope")\n'))

    def test_an_instance_of_an_undeclared_scene_is_an_error(self):
        self.assertIn("unknown-resource-ref", self.codes("scenes/bad.tscn",
            '[gd_scene format=3]\n[node name="UI" type="Node" '
            'instance=ExtResource("nope")]\n'))

    def test_a_declared_sub_resource_reference_is_not_accused(self):
        # The mutation direction: the check may never fire on a reference the file does declare.
        codes = self.codes("scenes/bad.tscn",
            '[gd_scene format=3]\n[sub_resource type="SphereShape3D" id="s1"]\n'
            '[node name="A" type="Node2D"]\nshape = SubResource("s1")\n')
        self.assertNotIn("unknown-resource-ref", codes)
        self.assertNotIn("sub-resource-order", codes)

    # --- sub_resource ordering -------------------------------------------------------------
    def test_a_sub_resource_referencing_a_later_sub_resource_is_an_error(self):
        # tscn.rst: "the referring resource must appear before the reference to it" — B (line 2)
        # points at A, which is only declared at line 4.
        self.assertIn("sub-resource-order", self.codes("scenes/bad.tscn",
            '[gd_scene format=3]\n'
            '[sub_resource type="ArrayMesh" id="B"]\n'
            '_surfaces = [{ "material": SubResource("A") }]\n'
            '[sub_resource type="SphereShape3D" id="A"]\n'))

    def test_a_sub_resource_referencing_an_earlier_sub_resource_is_fine(self):
        codes = self.codes("scenes/bad.tscn",
            '[gd_scene format=3]\n'
            '[sub_resource type="SphereShape3D" id="A"]\n'
            '[sub_resource type="ArrayMesh" id="B"]\n'
            '_surfaces = [{ "material": SubResource("A") }]\n')
        self.assertNotIn("sub-resource-order", codes)
        self.assertNotIn("unknown-resource-ref", codes)

    # --- `;` comments ----------------------------------------------------------------------
    def test_a_semicolon_comment_line_is_not_a_property(self):
        # A `; shape = SubResource("ghost")` comment must not become a property and trip the
        # undeclared-reference check — comments are skipped, so the healthy scan stays green.
        scan = self.scan_of("scenes/bad.tscn",
            '[gd_scene format=3]\n[node name="A" type="Node2D"]\n'
            '; shape = SubResource("ghost")\n'
            'text = "hello"\n')
        self.assertNotIn("unknown-resource-ref", {p.code for p in scan.problems})
        self.assertTrue(scan.ok)

    def test_parse_scene_drops_semicolon_comment_properties(self):
        import tempfile
        from pathlib import Path as _P
        d = _P(tempfile.mkdtemp())
        f = d / "s.tscn"
        f.write_text('[gd_scene format=3]\n[node name="A" type="Node2D"]\n'
                     '; not = a property\ntext = "hi"\n', encoding="utf-8")
        sc = gp.parse_scene(f, "s.tscn", "res://s.tscn")
        self.assertNotIn("not", sc.nodes[0].props)
        self.assertEqual(sc.nodes[0].props.get("text"), '"hi"')

    # --- format ---------------------------------------------------------------------------
    def test_a_non_godot4_format_is_a_warning_not_a_block(self):
        scan = self.scan_of("scenes/bad.tscn",
            '[gd_scene format=2]\n[node name="A" type="Node2D"]\n')
        self.assertIn("bad-format", {p.code for p in scan.warnings()})
        self.assertTrue(scan.ok, "a format warning must not block a milestone")

    def test_format_3_is_not_flagged(self):
        self.assertNotIn("bad-format", self.codes("scenes/bad.tscn",
            '[gd_scene format=3]\n[node name="A" type="Node2D"]\n'))

    # --- the shipped fixture stays clean ---------------------------------------------------
    def test_the_healthy_fixture_triggers_none_of_the_new_codes(self):
        scan = gp.scan_project(base_project())
        new = {"second-root", "bad-scene-root", "unknown-resource-ref", "sub-resource-order",
               "bad-format"}
        self.assertFalse(new & {p.code for p in scan.problems},
                         "the real-serialisation fixture must stay green")
        self.assertTrue(scan.ok)

    # --- the spec's own complex examples stay clean (false-positive guard) ------------------
    # Transcribed verbatim from tscn.rst: a RigidBody3D with three sub_resources, a
    # surface_material_override, a node_paths header attribute and a Transform3D; and an
    # AnimationPlayer whose AnimationLibrary references an Animation declared above it, with a
    # multi-line `keys` dictionary. If any new check fires on these, it is a false positive.
    DOC_BALL_TSCN = """[gd_scene format=3 uid="uid://cecaux1sm7mo0"]

[sub_resource type="SphereShape3D" id="SphereShape3D_tj6p1"]

[sub_resource type="SphereMesh" id="SphereMesh_4w3ye"]

[sub_resource type="StandardMaterial3D" id="StandardMaterial3D_k54se"]
albedo_color = Color(1, 0.639216, 0.309804, 1)

[node name="Ball" type="RigidBody3D" unique_id=1358867382]

[node name="CollisionShape3D" type="CollisionShape3D" parent="." unique_id=1279975976]
shape = SubResource("SphereShape3D_tj6p1")

[node name="MeshInstance3D" type="MeshInstance3D" parent="." unique_id=558852834]
mesh = SubResource("SphereMesh_4w3ye")
surface_material_override/0 = SubResource("StandardMaterial3D_k54se")

[node name="OmniLight3D" type="OmniLight3D" parent="." unique_id=1581292810 node_paths=PackedStringArray("follow_node")]
light_color = Color(1, 0.698039, 0.321569, 1)
omni_range = 10.0
follow_node = NodePath("..")

[node name="Camera3D" type="Camera3D" parent="." unique_id=795715540]
transform = Transform3D(1, 0, 0, 0, 0.939693, 0.34202, 0, -0.34202, 0.939693, 0, 1, 3)
"""

    DOC_ANIMATION_TSCN = """[gd_scene format=3 uid="uid://cdyt3nktp6y6"]

[sub_resource type="Animation" id="Animation_r2qdp"]
resource_name = "scale_down"
length = 1.5
loop_mode = 2
step = 0.05
tracks/0/type = "value"
tracks/0/imported = false
tracks/0/enabled = true
tracks/0/path = NodePath("Box:scale")
tracks/0/interp = 1
tracks/0/loop_wrap = true
tracks/0/keys = {
"times": PackedFloat32Array(0, 1),
"transitions": PackedFloat32Array(1, 1),
"update": 0,
"values": [Vector3(1, 1, 1), Vector3(0, 0, 0)]
}

[sub_resource type="AnimationLibrary" id="AnimationLibrary_4qx36"]
_data = {
"scale_down": SubResource("Animation_r2qdp")
}

[sub_resource type="BoxMesh" id="BoxMesh_u688r"]

[node name="Node3D" type="Node3D" unique_id=2076735200]

[node name="AnimationPlayer" type="AnimationPlayer" parent="." unique_id=2139773137]
autoplay = "scale_down"
libraries = {
"": SubResource("AnimationLibrary_4qx36")
}

[node name="Box" type="MeshInstance3D" parent="." unique_id=711004519]
mesh = SubResource("BoxMesh_u688r")
"""

    def test_the_specs_ball_scene_is_clean(self):
        scan = self.scan_of("scenes/ball.tscn", self.DOC_BALL_TSCN)
        new = {"second-root", "bad-scene-root", "unknown-resource-ref", "sub-resource-order",
               "bad-format"}
        self.assertFalse(new & {p.code for p in scan.problems},
                         "the spec's own example must not trip any new check")
        self.assertTrue(scan.ok, scan.brief())

    def test_the_specs_animation_scene_is_clean(self):
        scan = self.scan_of("scenes/anim.tscn", self.DOC_ANIMATION_TSCN)
        new = {"second-root", "bad-scene-root", "unknown-resource-ref", "sub-resource-order",
               "bad-format"}
        self.assertFalse(new & {p.code for p in scan.problems},
                         "the spec's animation example (multi-line keys, library ref) must be clean")
        self.assertTrue(scan.ok, scan.brief())


class ResWriteReadOnlyTests(unittest.TestCase):
    """data_paths.rst: res:// is read-only in an exported game, so a runtime write there is a bug
    that passes every headless pass (the project dir is writable under --path .) and only fails in
    the export. The offline scan is the only oracle that can see it — so it must, as a warning
    (advisory: it must never block a healthy milestone)."""

    def scan_with(self, rel: str, text: str):
        return gp.scan_project(base_project({rel: text}))

    def codes(self, rel: str, text: str) -> set[str]:
        return {p.code for p in self.scan_with(rel, text).problems}

    def test_a_res_write_is_a_warning_that_names_user(self):
        scan = self.scan_with("scripts/saver.gd",
            'extends Node\nfunc save() -> void:\n'
            '\tvar f := FileAccess.open("res://save.dat", FileAccess.WRITE)\n')
        hits = [p for p in scan.warnings() if p.code == "res-write-readonly"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].line, 3)
        self.assertIn("user://", hits[0].hint)
        self.assertTrue(scan.ok, "a res:// write is advisory — it must not block a milestone")

    def test_write_read_mode_is_also_caught(self):
        self.assertIn("res-write-readonly", self.codes("scripts/saver.gd",
            'extends Node\nfunc f() -> void:\n'
            '\tvar f := FileAccess.open("res://x", FileAccess.WRITE_READ)\n'))

    def test_a_user_write_is_not_flagged(self):
        # The mutation direction: the check may never fire on the *correct* pattern.
        self.assertNotIn("res-write-readonly", self.codes("scripts/saver.gd",
            'extends Node\nfunc save() -> void:\n'
            '\tvar f := FileAccess.open("user://save.dat", FileAccess.WRITE)\n'))

    def test_a_res_read_is_not_flagged(self):
        self.assertNotIn("res-write-readonly", self.codes("scripts/loader.gd",
            'extends Node\nfunc f() -> void:\n'
            '\tvar f := FileAccess.open("res://data.json", FileAccess.READ)\n'))

    def test_a_variable_mode_is_not_accused(self):
        # The regex is deliberately narrow: a mode that is not an explicit WRITE constant is
        # unknown, and unknown is never an accusation.
        self.assertNotIn("res-write-readonly", self.codes("scripts/saver.gd",
            'extends Node\nfunc f(mode) -> void:\n'
            '\tvar f := FileAccess.open("res://x", mode)\n'))

    def test_a_tool_script_is_editor_context_and_skipped(self):
        # @tool scripts run in the editor, where res:// is writable by design.
        self.assertNotIn("res-write-readonly", self.codes("scripts/editor_util.gd",
            '@tool\nextends Node\nfunc f() -> void:\n'
            '\tvar g := FileAccess.open("res://x", FileAccess.WRITE)\n'))

    def test_a_test_script_is_not_shipped_game_code_and_skipped(self):
        self.assertNotIn("res-write-readonly", self.codes("tests/fixture.gd",
            'extends Node\nfunc f() -> void:\n'
            '\tvar g := FileAccess.open("res://x", FileAccess.WRITE)\n'))

    def test_the_healthy_fixture_writes_nothing_to_res(self):
        scan = gp.scan_project(base_project())
        self.assertNotIn("res-write-readonly", {p.code for p in scan.problems})


class ResReadImportedTests(unittest.TestCase):
    """import_process.rst: imported assets live in .godot/imported/ and the originals are not
    exported, so FileAccess on one works in the editor and breaks in the export. The offline scan
    must see it (no engine pass can) — as a warning, never blocking."""

    def codes(self, rel: str, text: str) -> set[str]:
        return {p.code for p in gp.scan_project(base_project({rel: text})).problems}

    def test_an_imported_asset_read_is_a_warning(self):
        scan = gp.scan_project(base_project({"scripts/loader.gd":
            'extends Node\nfunc f() -> void:\n'
            '\tvar img = FileAccess.open("res://assets/icon.png", FileAccess.READ)\n'}))
        hits = [p for p in scan.warnings() if p.code == "res-read-imported"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].line, 3)
        self.assertIn("load()", hits[0].hint)
        self.assertTrue(scan.ok, "advisory — must not block a milestone")

    def test_a_default_mode_read_is_also_caught(self):
        # FileAccess.open's mode defaults to READ, so an omitted mode is a read.
        self.assertIn("res-read-imported", self.codes("scripts/loader.gd",
            'extends Node\nfunc f() -> void:\n'
            '\tvar f := FileAccess.open("res://assets/icon.png")\n'))

    def test_an_audio_or_font_read_is_caught(self):
        for ext in ("sound.ogg", "font.ttf", "model.glb"):
            self.assertIn("res-read-imported",
                          self.codes("scripts/loader.gd",
                                     'extends Node\nfunc f() -> void:\n'
                                     f'\tvar f := FileAccess.open("res://assets/{ext}", FileAccess.READ)\n'),
                          ext)

    def test_a_write_is_not_double_reported_as_a_read(self):
        # The mutation direction: a WRITE of an imported asset is the *write* bug; the read check
        # must stay silent so one line is not reported under two codes.
        codes = self.codes("scripts/loader.gd",
            'extends Node\nfunc f() -> void:\n'
            '\tvar f := FileAccess.open("res://assets/icon.png", FileAccess.WRITE)\n')
        self.assertIn("res-write-readonly", codes)
        self.assertNotIn("res-read-imported", codes)

    def test_a_native_file_read_is_not_flagged(self):
        # .json/.txt/.cfg are not imported — FileAccess is the *correct* door for them.
        for ext in ("data.json", "notes.txt", "config.cfg"):
            self.assertNotIn("res-read-imported",
                             self.codes("scripts/loader.gd",
                                        'extends Node\nfunc f() -> void:\n'
                                        f'\tvar f := FileAccess.open("res://{ext}", FileAccess.READ)\n'),
                             ext)

    def test_a_variable_mode_is_not_accused(self):
        self.assertNotIn("res-read-imported", self.codes("scripts/loader.gd",
            'extends Node\nfunc f(m) -> void:\n'
            '\tvar f := FileAccess.open("res://assets/icon.png", m)\n'))

    def test_a_user_read_is_not_flagged(self):
        self.assertNotIn("res-read-imported", self.codes("scripts/loader.gd",
            'extends Node\nfunc f() -> void:\n'
            '\tvar f := FileAccess.open("user://assets/icon.png", FileAccess.READ)\n'))

    def test_a_tool_script_is_skipped(self):
        self.assertNotIn("res-read-imported", self.codes("scripts/editor_util.gd",
            '@tool\nextends Node\nfunc f() -> void:\n'
            '\tvar f := FileAccess.open("res://assets/icon.png", FileAccess.READ)\n'))

    def test_the_healthy_fixture_reads_no_imported_asset_via_fileaccess(self):
        scan = gp.scan_project(base_project())
        self.assertNotIn("res-read-imported", {p.code for p in scan.problems})


class ProjectLevelProblemTests(unittest.TestCase):
    def test_main_scene_that_does_not_exist(self):
        proj = base_project()
        (proj / "scenes/main.tscn").unlink()
        codes = {p.code for p in gp.scan_project(proj).errors()}
        self.assertIn("missing-main-scene", codes)

    def test_autoload_must_be_an_existing_script(self):
        proj = base_project()
        write(proj, "autoload/events.gd", "extends Node\n")
        write(proj, "autoload/quiet.gd", "extends Node\n")
        text = (proj / "project.godot").read_text() + (
            "\n[autoload]\n\n"
            'Events="*res://autoload/events.gd"\n'
            'Broken="res://autoload/gone.gd"\n'
            'Quiet="res://autoload/quiet.gd"\n')
        write(proj, "project.godot", text)
        scan = gp.scan_project(proj)
        by_code = {p.code for p in scan.problems}
        self.assertIn("autoload-missing", by_code, "the non-existent one is an error")
        self.assertIn("autoload-not-enabled", by_code,
                      "an autoload without the leading * is declared but never loaded")
        self.assertNotIn("res://autoload/events.gd", scan.orphans, "an autoload counts as used")
        self.assertIn("Events", scan.autoloads)

    def test_duplicate_class_names_are_caught(self):
        proj = base_project({"scripts/other.gd": "extends RefCounted\nclass_name Main\n"})
        self.assertIn("duplicate-class-name", {p.code for p in gp.scan_project(proj).errors()})

    def test_stale_class_cache_is_reported_as_a_warning(self):
        proj = base_project()
        (proj / ".godot").mkdir()
        write(proj, ".godot/global_script_class_cache.cfg", "list=Array([])\n")
        scan = gp.scan_project(proj)
        self.assertIn("stale-import", {p.code for p in scan.warnings()})
        self.assertTrue(scan.ok, "a stale cache is a warning, not a blocked milestone")

    def test_a_class_the_cache_already_knows_is_not_reported(self):
        proj = base_project()
        (proj / ".godot").mkdir()
        write(proj, ".godot/global_script_class_cache.cfg", 'list=Array([{ "name": "Main" }])\n')
        self.assertNotIn("stale-import", {p.code for p in gp.scan_project(proj).problems})

    def test_bad_renderer_name(self):
        proj = base_project()
        write(proj, "project.godot", (proj / "project.godot").read_text() +
              '\n[rendering]\n\nrenderer/rendering_method="vulkan_next"\n')
        self.assertIn("bad-rendering-method", {p.code for p in gp.scan_project(proj).errors()})

    def test_no_project_is_actionable(self):
        scan = gp.scan_project(workspace())
        self.assertFalse(scan.ok)
        self.assertEqual(scan.problems[0].code, "no-project")
        self.assertIn("godot_cli_new_project", scan.problems[0].hint)


class ReachabilityTests(unittest.TestCase):
    def test_unreferenced_scene_and_orphan_script_are_info_only(self):
        proj = base_project({"scenes/dead.tscn": '[gd_scene format=3]\n[node name="D" type="Node2D"]\n',
                             "scripts/unused.gd": "extends RefCounted\nfunc x():\n\treturn 1\n"})
        scan = gp.scan_project(proj)
        self.assertTrue(scan.ok, "dead weight is a note, never a blocked commit")
        self.assertIn("scenes/dead.tscn", scan.unreachable)
        self.assertIn("scripts/unused.gd", scan.orphans)

    def test_a_script_used_by_a_class_name_is_not_an_orphan(self):
        proj = base_project({"scripts/spawner.gd": "extends Node2D\nfunc f():\n"
                                                  "\tvar m = Main.new()\n\treturn m\n"})
        scan = gp.scan_project(proj)
        self.assertNotIn("scripts/main.gd", scan.orphans)

    def test_our_own_harness_files_are_not_orphans(self):
        proj = base_project({"tools/gb_harness.gd": "extends SceneTree\nfunc _init():\n\tquit(0)\n"})
        self.assertNotIn("tools/gb_harness.gd", gp.scan_project(proj).orphans)

    def test_the_generated_eval_scratch_file_is_invisible(self):
        proj = base_project({"tools/gb_eval_gen.gd": "extends SceneTree\nfunc _init():\n\tquit(0)\n"})
        scan = gp.scan_project(proj)
        self.assertNotIn("res://tools/gb_eval_gen.gd", scan.scripts)
        self.assertNotIn("tools/gb_eval_gen.gd", scan.orphans)


class FingerprintTests(unittest.TestCase):
    def test_same_bytes_same_id(self):
        proj = base_project()
        a = gp.project_fingerprint(proj)
        write(proj, "scripts/main.gd", MAIN_GD)            # rewrite identical content
        self.assertEqual(a, gp.project_fingerprint(proj),
                         "touching a file without changing it must not force an engine pass")

    def test_a_real_edit_changes_it(self):
        proj = base_project()
        a = gp.project_fingerprint(proj)
        write(proj, "scripts/extra.gd", "extends RefCounted\n")
        self.assertNotEqual(a, gp.project_fingerprint(proj))
        write(proj, "project.godot", PROJECT_GODOT.replace("Fixture", "Other"))
        self.assertNotEqual(a, gp.project_fingerprint(proj))


class EvalSourceTests(unittest.TestCase):
    TEMPLATE = (ROOT / "gamebuilder" / "templates" / "godot" / "gb_eval.gd").read_text()

    def build(self, code, **kw):
        return gp.build_eval_source(self.TEMPLATE, code, **kw)

    def test_statements_are_nested_into_the_user_function(self):
        src, offset, top = self.build("var s = 1\nreturn s + 1")
        self.assertFalse(top)
        self.assertIn("func _gb_user(", src)
        self.assertIn("\treturn s + 1", src.split("func _gb_user(", 1)[1])
        self.assertNotIn("__GB_USER_CODE__", src)
        self.assertGreater(offset, 0)

    def test_a_statement_only_snippet_still_returns_something(self):
        """The wrapper has to close itself. Godot refuses to compile a function whose block can
        end without a value, and the error would name `tools/gb_eval_gen.gd` — a generated file
        the author cannot edit — instead of answering the question that was asked."""
        src, _, _ = self.build("print('side effect only')")
        self.assertIn("\treturn null", src.split("func _gb_user(", 1)[1])

    def test_a_bare_expression_becomes_a_return(self):
        src, _, _ = self.build("InputMap.has_action('jump')")
        self.assertIn("return InputMap.has_action('jump')", src)

    def test_mixed_indentation_is_normalised_to_tabs(self):
        src, _, _ = self.build("for i in 3:\n        print(i)")
        block = src.split("func _gb_user(", 1)[1]
        self.assertNotIn("    ", block, "Godot 4.7 refuses spaces where the file uses tabs")

    def test_line_offset_points_at_the_snippet_not_the_wrapper(self):
        src, offset, _ = self.build("var a = 1\nvar b = 2\nreturn a + b")
        lines = src.split("\n")
        self.assertEqual(lines[offset].strip(), "var a = 1",
                         "generated line N + (-offset) must name the author's own line")

    def test_top_level_script_mode_appends_and_keeps_their_gb_user(self):
        src, offset, top = self.build("func helper(n):\n\treturn n\n\nfunc _gb_user():\n\treturn 7")
        self.assertTrue(top)
        self.assertIn("func helper(n):", src)
        self.assertEqual(src.count("func _gb_user("), 1, "our stub must be dropped in script mode")

    def test_dangerous_snippets_are_refused_before_the_engine_runs(self):
        for bad in ('OS.execute("/bin/sh", ["-c","ls"])', 'DirAccess.remove_absolute("res://x")',
                    "OS.create_process(['ls'])"):
            with self.assertRaises(gp.EvalRefused):
                self.build(bad)

    def test_extends_and_init_are_refused(self):
        with self.assertRaises(gp.EvalRefused):
            self.build("extends Node\nfunc f():\n\tpass")
        with self.assertRaises(gp.EvalRefused):
            self.build("func _init():\n\tpass")

    def test_empty_is_refused(self):
        with self.assertRaises(gp.EvalRefused):
            self.build("   ")

    def test_scene_and_frames_are_injected(self):
        src, _, _ = self.build("return 1", scene="res://scenes/main.tscn", frames=12)
        self.assertIn('const GB_SCENE := "res://scenes/main.tscn"', src)
        self.assertIn("const GB_FRAMES := 12", src)


class ImportableAssetTests(unittest.TestCase):
    """The offline half of "why does the engine say `No loader found` about a file that exists".

    A `.godot` cache that predates a new texture is the asset twin of the class_name staleness
    this lane already checks for: the pass reports an error in a file that is not the problem, and
    the author is sent to fix the wrong thing. The check is a file read, so it can run before
    every pass — and it is asserted here without an engine, because the *rule* is offline.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "assets").mkdir()

    def _touch(self, rel: str, *, sidecar: bool = False) -> Path:
        f = self.root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"\x89PNG\r\n")
        if sidecar:
            (f.parent / (f.name + ".import")).write_text("[default]\n", encoding="utf-8")
        return f

    def test_a_new_asset_with_no_sidecar_is_named(self):
        f = self._touch("assets/hero.png")
        self.assertIn(f, gp.importable_assets(self.root))

    def test_an_imported_asset_is_not_named(self):
        self._touch("assets/hero.png", sidecar=True)
        self.assertEqual(gp.importable_assets(self.root), [])

    def test_the_engine_cache_directory_never_counts_as_material(self):
        self._touch(".godot/imported/hero-1234.stex", sidecar=False)
        self._touch(".godot/uid_cache.bin")
        self.assertEqual(gp.importable_assets(self.root), [])

    def test_source_files_are_not_import_targets(self):
        for rel in ("scripts/main.gd", "scenes/main.tscn", "project.godot", "docs/notes.md"):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text("x", encoding="utf-8")
        self.assertEqual(gp.importable_assets(self.root), [])

    def test_audio_and_models_are_targets_too(self):
        for rel in ("assets/jump.ogg", "assets/robot.glb", "assets/UI.ttf"):
            self._touch(rel)
        named = {f.name for f in gp.importable_assets(self.root)}
        self.assertEqual(named, {"jump.ogg", "robot.glb", "UI.ttf"})


class EvalLessonTests(unittest.TestCase):
    """The eval lane must teach its own commonest error, not just report it.

    Two identical failures halt a session — correctly, that is the circuit breaker. Which means an
    unexplained common failure costs a whole disposable role session per guess: one live run lost five
    of them to a single fingerprint because the snippet said `get_tree()` in a script that extends
    SceneTree, where the tree is `self` (a gotcha AGENTS.md already records — the model was never told
    at the moment it needed to know).
    """

    class _V:
        def __init__(self, *msgs):
            self.errors = [types.SimpleNamespace(message=m, file="", line=0) for m in msgs]
            self.warnings = []

    def _hint(self, code: str, *msgs: str) -> str:
        from gamebuilder.tools.godot_cli import GodotCLI
        cli = GodotCLI.__new__(GodotCLI)                      # no engine, no binary, no seat
        return cli._eval_hint(code, self._V(*msgs))

    def test_the_scene_tree_gotcha_names_the_fix(self):
        hint = self._hint("var root := get_tree().root", "Invalid call. Nonexistent function 'get_tree'")
        self.assertIn("extends SceneTree", hint)
        # The template now *serves* `get_tree()` (it returns self), so the fix is to use it. The
        # previous version of this lesson pointed at `Engine.get_main_loop()` — measured on 4.7.2
        # arm64, that is a **null object** during `_init` (the engine's main-loop pointer is not set
        # until after the first frame), so it sent the model to a door that opens onto nothing.
        self.assertIn("get_tree()", hint)
        self.assertIn("self", hint)

    def test_the_null_main_loop_idiom_is_named_as_broken(self):
        # The other half of the same measurement: a snippet that reaches for
        # `Engine.get_main_loop()` in this lane dies on a null instance, and the hint must say so
        # and name the door that works, or the model retries the same null call until the breaker
        # halts the session.
        hint = self._hint("var t := Engine.get_main_loop() as SceneTree\nreturn t.root",
                          "Invalid access to property or key 'root' on a base object of type "
                          "'null instance'")
        self.assertIn("null", hint)
        self.assertIn("get_tree()", hint)

    def test_an_unknown_api_question_points_at_the_instrument(self):
        hint = self._hint("return Score.new().x", "Invalid call. Nonexistent function 'boom'")
        # The instrument for "what does this build have" is ClassDB, not the project scan:
        # pointing an API question at godot_cli_inspect was a rumour (AGENTS rule 38).
        self.assertIn("godot_cli_api", hint)

    def test_an_ordinary_failure_still_gets_the_honest_answer(self):
        hint = self._hint("return 1/0", "Attempt to divide by zero")
        self.assertIn("re-run", hint)



class InputBindingTests(unittest.TestCase):
    """An action nothing can press is not an action.

    `Workspace/snake_03122026`: the audit line read `input actions: 8` about a game with eight
    declared actions, every one of them carrying an empty `events` list — so `Input.is_action_just_pressed`
    was false for all of them forever — and the `restart` action the design, the architecture and the
    acceptance criteria all promised was not declared at all. The invariant and causal harnesses press
    the project's *own mapped* actions, so they pressed nothing and the box reported a measurement.
    """

    def _with_input(self, body: str):
        proj = base_project()
        write(proj, "project.godot", PROJECT_GODOT + "\n[input]\n\n" + body)
        return proj

    def test_an_action_with_no_events_is_reported_as_unbound(self):
        proj = self._with_input('jump={\n"deadzone": 0.5,\n"events": []\n}\n'
                                'restart={\n"deadzone": 0.5,\n'
                                '"events": [Object(InputEventKey,"resource_local_to_scene":false)]\n}\n')
        scan = gp.scan_project(proj)
        row = [p for p in scan.problems if p.code == "input-actions-unbound"]
        self.assertEqual(len(row), 1)
        self.assertIn("jump", row[0].message)
        self.assertNotIn("restart", row[0].message, "a bound action must not be accused")
        self.assertEqual(row[0].severity, "warning",
                         "half a control scheme unbound is a warning, not a blocked milestone")
        self.assertIn("godot_cli_input_map", row[0].hint)
        self.assertEqual(scan.counts["input_bound"], 1)

    def test_a_game_nobody_can_play_is_an_error_not_a_warning(self):
        proj = self._with_input('jump={\n"deadzone": 0.5,\n"events": []\n}\n'
                                'fire={\n"deadzone": 0.5,\n"events": []\n}\n')
        scan = gp.scan_project(proj)
        row = [p for p in scan.errors() if p.code == "input-actions-unbound"]
        self.assertEqual(len(row), 1, "every action unbound is the game having no controls at all")
        self.assertIn("nothing in the game can ever be pressed", row[0].message)
        self.assertFalse(scan.ok)

    def test_a_fully_bound_control_scheme_is_never_accused(self):
        proj = self._with_input('jump={\n"deadzone": 0.5,\n'
                                '"events": [Object(InputEventKey,"resource_local_to_scene":false)]\n}\n')
        self.assertNotIn("input-actions-unbound", {p.code for p in gp.scan_project(proj).problems})


class ScaffoldHonestyTests(unittest.TestCase):
    """The bootstrap may not manufacture the defect its own auditor then reports.

    Both of these sat in `Workspace/snake_03122026`'s audit on all six passes: `project.godot`
    pointed `application/run/main_scene` at a `scenes/main.tscn` nothing had ever written — the one
    blocker the pre-QA gate named on every feature all night, never staffed because the run stopped
    after two — and `config/icon` pointed at an `icon.svg` nothing had written either.
    """

    def _cli(self):
        from gamebuilder.config import load_config
        from gamebuilder.safety.guard import Guard
        from gamebuilder.safety.watchdog import MemoryWatchdog
        from gamebuilder.safety.sandbox import WorkspaceJail
        from gamebuilder.tools.godot_cli import GodotCLI

        class Caps:
            def have(self, k): return False
            def path(self, *a, **k): return None
            def get(self, k):
                return type("B", (), {"path": None, "found": False, "version": "", "reason": "stub"})()

        ws = Path(tempfile.mkdtemp(prefix="gb-scaffold-"))
        cfg = load_config(workspace=ws)
        return GodotCLI(cfg, Caps(), WorkspaceJail(ws, cfg.safety.deny_write_globs),
                        MemoryWatchdog.from_cfg(cfg.host), Guard(), journal=None), ws

    def test_a_fresh_project_does_not_point_at_a_scene_that_was_never_written(self):
        cli, ws = self._cli()
        res = cli.scaffold_project(name="Snake")
        self.assertTrue(res.ok, res.error)
        proj = Path(res.data["project"])
        text = (proj / "project.godot").read_text(encoding="utf-8")
        self.assertNotIn("run/main_scene", text,
                         "the scaffold wrote a main_scene pointing at nothing it had created")
        self.assertIn("main scene", res.content, "the missing piece has to be said, not hidden")
        self.assertIn("godot_cli_scene", res.content)
        scan = gp.scan_project(proj)
        self.assertNotIn("missing-main-scene", {p.code for p in scan.problems},
                         "the audit spent the whole run reporting a defect the tool invented")

    def test_the_icon_the_settings_promise_is_a_file_that_exists(self):
        cli, ws = self._cli()
        res = cli.scaffold_project(name="Snake")
        proj = Path(res.data["project"])
        self.assertTrue((proj / "icon.svg").is_file(), "config/icon pointed at a file nobody wrote")
        self.assertIn("<svg", (proj / "icon.svg").read_text(encoding="utf-8"))
        self.assertNotIn("missing-icon", {p.code for p in gp.scan_project(proj).problems})

    def test_the_scaffold_does_not_report_actions_it_has_just_bound(self):
        """A bootstrap may not invent the defect its own auditor then reports (rule 8, again).

        The line was `if want: todo.append(f"{len(want)} input action(s) are declared with no keys
        yet")` — unconditional, so a scaffold that had *just* bound all five told the author, the
        auditor and the operator that five actions were deaf. The engineer on the 2026-12-04 run
        believed its own tool: `godot_cli_project_setting` answered *"action 'move_up' already had
        those bindings"*, two `godot_cli_inspect` calls proved the tool wrong, and minutes of a 700 s
        session went on a defect that did not exist.
        """
        cli, ws = self._cli()
        res = cli.scaffold_project(name="Snake",
                                   actions=["up", "down", "left", "right", "restart"])
        self.assertTrue(res.ok, res.error)
        self.assertNotIn("no keys", res.content,
                         "the scaffold reported five deaf actions it had just written bindings for")
        self.assertNotIn("input-actions-unbound", res.content)
        self.assertEqual(res.data["input_actions"], 5)
        self.assertEqual(res.data["input_bound"], 5,
                         "the count is the scan's answer about the bytes on disk, not the ask")
        # the same instrument the auditor uses agrees — this is not the tool grading its own claim
        bound = gp.scan_project(Path(res.data["project"])).input_actions or {}
        self.assertEqual([k for k, evs in bound.items() if not list(evs or [])], [],
                         "the scaffold said nothing was deaf while the scanner could press none of them")

    def test_an_action_that_really_is_deaf_is_named_and_not_merely_counted(self):
        """The other direction: honesty about the case the fix must not paper over.

        An action whose name says nothing (`comboshot`) gets no key from the scaffold's table, stays
        `"events": []`, and `is_action_just_pressed("comboshot")` is false forever. The scanner files
        that as `input-actions-unbound`; the scaffold that created it has to say so *and say which*.
        """
        cli, ws = self._cli()
        res = cli.scaffold_project(name="Snake", actions=["up", "down", "comboshot"])
        self.assertIn("1 of 3", res.content, f"the count is wrong: {res.content!r}")
        self.assertIn("comboshot", res.content, "naming the count without naming the action sends "
                                                "the author to go and find it")
        self.assertNotIn("'up'", res.content)
        self.assertIn("godot_cli_input_map", res.content, "a refusal names the door that opens it")
        self.assertEqual(res.data["input_bound"], 2)

    def test_the_designs_actions_survive_into_the_input_map(self):
        cli, ws = self._cli()
        res = cli.scaffold_project(name="Snake", actions=["up", "down", "left", "right", "restart"])
        text = (Path(res.data["project"]) / "project.godot").read_text(encoding="utf-8")
        for a in ("up", "down", "left", "right", "restart"):
            self.assertIn(f'"{a}"={{', text,
                          "the design promised this control and the input map has not heard of it")
        self.assertNotIn("move_left", text,
                         "the old fixed six are not force-fed when the caller named its own")
        # and the binding is real: an action whose events hold `physical_keycode: None` is a
        # declaration nothing can press, which is the defect the scanner now catches.
        self.assertNotIn('"physical_keycode":None', text)
        self.assertIn('"physical_keycode":87', text)          # up → W

    def test_an_existing_project_is_left_alone(self):
        cli, ws = self._cli()
        first = cli.scaffold_project(name="First")
        proj = Path(first.data["project"])
        write(proj, "project.godot", 'config_version=5\n\n[application]\n\nconfig/name="Mine"\n')
        again = cli.scaffold_project(name="Second")
        self.assertIn('config/name="Mine"', (proj / "project.godot").read_text(encoding="utf-8"),
                      "re-scaffolding overwrote a project that already existed")

    # ---- the fact recorder ---------------------------------------------------------------
    #
    # The production plan, the module contract, the model card and every `unevidenced` hint all order
    # the author to "report it from the game loop" — and on `Workspace/snake_03122026` (2026-12-04) the
    # recorder they meant was not in the project at all: `fs_find **/gb_spec*.gd` answered *nothing
    # matching*, `godot_cli_api` answered "GBSpec: NOT in this build", and the session spent its whole
    # 700 s budget without writing a file. A bootstrap that ships the instruction without the door is
    # the same rule-8 failure as a `main_scene` pointing at a scene nobody wrote.

    def test_the_recorder_the_contract_orders_the_author_to_call_ships_with_the_project(self):
        cli, ws = self._cli()
        res = cli.scaffold_project(name="Snake")
        proj = Path(res.data["project"])
        self.assertTrue((proj / "tools" / "gb_spec.gd").is_file(),
                        "the loop tells every author to report facts to GBSpec; the bootstrap must "
                        "be the one that puts the recorder there")
        text = (proj / "project.godot").read_text(encoding="utf-8")
        self.assertIn('GBSpec="*res://tools/gb_spec.gd"', text,
                      "the recorder is `extends Node` with no class_name: without the autoload the "
                      "name does not resolve, and the author is told to call an identifier that does "
                      "not exist")
        self.assertIn("gb_spec.gd", res.content, "what the bootstrap installed has to be said")
        scan = gp.scan_project(proj)
        self.assertIn("GBSpec", scan.autoloads)
        self.assertNotIn("autoload-missing", {p.code for p in scan.problems},
                         "the bootstrap must not register an autoload pointing at nothing")

    def test_the_recorder_is_registered_once_however_often_the_bootstrap_runs(self):
        cli, ws = self._cli()
        cli.scaffold_project(name="Snake")
        cli.scaffold_project(name="Snake")
        proj = cli.project()
        text = (proj / "project.godot").read_text(encoding="utf-8")
        self.assertEqual(text.count('GBSpec='), 1,
                         "a duplicated autoload is two nodes answering to one name")

    def test_a_recorder_the_project_ships_for_itself_is_not_replaced(self):
        cli, ws = self._cli()
        cli.scaffold_project(name="Snake")
        proj = cli.project()
        write(proj, "autoload/events.gd", "extends Node\nfunc report(n, v):\n\tpass\n")
        proj_file = proj / "project.godot"
        proj_file.write_text(proj_file.read_text(encoding="utf-8").replace(
            'GBSpec="*res://tools/gb_spec.gd"', 'GBSpec="*res://autoload/events.gd"'),
            encoding="utf-8")
        cli._ensure_spec_recorder()
        text = proj_file.read_text(encoding="utf-8")
        self.assertIn('GBSpec="*res://autoload/events.gd"', text,
                      "the loop may install a missing gauge; it may not swap somebody's recorder "
                      "out from under them")

    def test_the_hint_for_an_undeclared_recorder_names_a_door_that_exists(self):
        """Three true answers with no instruction between them is how that session died.

        `godot_cli_api` says "no such class", `godot_cli_inspect` says `autoloads=0`, and writing the
        file is refused by the instrument gate — so the failure must name both halves of the fix: the
        call that installs the recorder, and the one spelling that compiles under `--script`.
        """
        from gamebuilder.tools.godot_log import GodotVerdict, GodotError
        cli, ws = self._cli()

        def verdict(message: str):
            return GodotVerdict(kind="lint", ok=False, exit_code=1, wall_s=0.2,
                                errors=[GodotError(file="res://scripts/player.gd", line=4,
                                                   message=message)])

        for wording in ("Compile Error: Identifier not found: GBSpec",
                        'Parse Error: Identifier "GBSpec" not declared in the current scope'):
            notes = cli._recorder_notes(verdict(wording))
            self.assertEqual(len(notes), 1, wording)
            self.assertIn("godot_cli_new_project", notes[0], "the door must be a real command")
            self.assertIn('get_node_or_null("/root/GBSpec")', notes[0],
                          "the half the author cannot guess: the node form, not the bare identifier")
        self.assertEqual(cli._recorder_notes(verdict(
            "Compile Error: Identifier not found: GBFeel")), [],
            "a hint that fires on every identifier is noise, and the author stops reading it")




class RendererCoherenceTests(unittest.TestCase):
    """The project may not hold two answers to "which renderer".

    `snake_03122026` ended with `rendering/renderer/rendering_method="forward_plus"` beside
    `application/config/features=PackedStringArray("4.7", "GL Compatibility")`: a session set one
    half and never the other. The runtime obeys the first, the editor and the export lane read the
    second, and every in-engine pass reported green while the two disagreed.
    """

    def _scan(self, features: str, method: str):
        root = Path(tempfile.mkdtemp(prefix="gb-render-")) / "P"
        root.mkdir(parents=True)
        lines = ['[application]', '', 'run/main_scene="res://scenes/main.tscn"']
        if features:
            lines += ['', f'config/features=PackedStringArray({features})']
        if method:
            lines += ['', '[rendering]', '', f'renderer/rendering_method="{method}"']
        (root / "project.godot").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (root / "scenes").mkdir()
        (root / "scenes" / "main.tscn").write_text('[gd_scene format=3]\n', encoding="utf-8")
        return gp.scan_project(root)

    def test_a_project_naming_two_renderers_says_so(self):
        codes = [p.code for p in self._scan('"4.7", "GL Compatibility"', "forward_plus").problems]
        self.assertIn("renderer-features-mismatch", codes,
                      "the last entry's trailing paren used to defeat the parse and report coherence")

    def test_an_agreement_is_not_accused(self):
        codes = [p.code for p in self._scan('"4.7", "GL Compatibility"', "gl_compatibility").problems]
        self.assertNotIn("renderer-features-mismatch", codes)

    def test_a_missing_half_is_unknown_not_a_contradiction(self):
        for feats, method in (("", "forward_plus"), ('"4.7", "GL Compatibility"', "")):
            codes = [p.code for p in self._scan(feats, method).problems]
            self.assertNotIn("renderer-features-mismatch", codes,
                             f"nobody said {feats or method!r}; absence is not a clash")

    def test_the_hint_names_the_setting_call_that_fixes_both_halves(self):
        hit = [p for p in self._scan('"4.7", "GL Compatibility"', "forward_plus").problems
               if p.code == "renderer-features-mismatch"][0]
        self.assertIn("godot_cli_project_setting", hit.hint)
        self.assertIn("Forward Plus", hit.hint, "the hint must name the word the features array wants")



class BootLogParseTests(unittest.TestCase):
    """A failure the model cannot read is not a failure — it is a guess.

    Godot's CLI-fatal line (`Error: Can't run project: no main scene defined in the project.`) has
    no `ERROR:` prefix, no file and no line number, so every project-error filter in `godot_log`
    passed it by: the boot pass came back `FAIL exit=1` with zero errors, zero diagnostics and no
    hint — a red verdict with no sentence in it, which the engineer answered by guessing.
    """

    def test_the_cli_fatal_no_main_scene_line_survives_the_parse(self):
        from gamebuilder.tools.godot_log import parse
        text = ("Godot Engine v4.7.2.stable\n"
                "Error: Can't run project: no main scene defined in the project.\n")
        v = parse(text, kind="validate", exit_code=1)
        self.assertFalse(v.ok)
        self.assertTrue(v.errors, "the pass was red and said nothing at all")
        self.assertIn("no main scene", v.errors[0].message.lower())

    def test_a_green_boot_is_not_accused_of_missing_a_scene(self):
        from gamebuilder.tools.godot_log import parse
        v = parse("Godot Engine v4.7.2.stable\n", kind="validate", exit_code=0)
        self.assertEqual(v.errors, [])



if __name__ == "__main__":
    unittest.main(verbosity=2)


class ScenePreflightTests(unittest.TestCase):
    """The heavy passes refuse a run that cannot happen, *before* taking the one GPU seat.

    From `Workspace/snake_03122026`'s first feature: `godot_cli_smoke` exited 1 with `Can't run
    project: no main scene defined in the project`, `godot_cli_screenshot` exited 2 with `Cannot open
    file 'res://scenes/main.tscn'`, and the lighting read-back answered "no scene to look at". Each
    held the one GPU seat to hear the engine say what an offline read of `project.godot` already knew,
    and each came back as a red **game** verdict when the missing thing was a file the loop had never
    written (AGENTS rule 40's bootstrap half). Here the same three facts are a free refusal whose hint
    names the file to write — asserted as **zero boots**, the only currency this box is short of.
    """

    PASSES = ("smoke", "screenshot", "environment", "playtest", "spec_check", "perturb_check")

    def setUp(self):
        from gamebuilder.config import load_config
        from gamebuilder.safety.guard import Guard
        from gamebuilder.safety.watchdog import MemoryWatchdog
        from gamebuilder.safety.sandbox import WorkspaceJail
        from gamebuilder.tools.godot_cli import GodotCLI

        class Caps:
            def have(self, k): return True          # Xvfb "present": the refusal must hide behind nothing
            def path(self, *a, **k): return "/usr/bin/godot"
            def install_hint(self, k): return "install it"
            def get(self, k):
                return type("B", (), {"path": "/usr/bin/godot", "found": True,
                                      "version": "4.7.2.stable", "reason": ""})()

        self.tmp = Path(tempfile.mkdtemp(prefix="gb-preflight-"))
        cfg = load_config(workspace=self.tmp)
        self.cli = GodotCLI(cfg, Caps(), WorkspaceJail(self.tmp, cfg.safety.deny_write_globs),
                            MemoryWatchdog.from_cfg(cfg.host), Guard(), journal=None)
        self.cli.binary = lambda: "/usr/bin/godot"
        self.cli._gl_dead_reason = lambda: ""       # the GL question is not what these tests are about
        self.boots: list = []

        class Verdict:
            ok = True
            exit = 0
            wall = 0.0
            log_lines = 0

            def brief(self): return "BOOT"

            def __getattr__(self, item):      # an offline stand-in for the engine's verdict object
                return ""

        def _run(argv, *a, **kw):
            self.boots.append([str(x) for x in argv])
            return Verdict()

        self.cli._run = _run                          # nothing here may boot the real engine
        self.proj = self.cli.scaffold_project(name="Preflight").data["project"]

    # ------------------------------------------------------------------ refusal
    def test_a_project_with_no_main_scene_is_refused_before_the_seat_is_taken(self):
        for name in self.PASSES:
            with self.subTest(pass_=name):
                self.boots.clear()
                res = getattr(self.cli, name)()
                self.assertFalse(res.ok, name)
                self.assertEqual(res.kind, "no-main-scene", f"{name} said {res.kind!r}: {res.error}")
                self.assertIn("no main scene", res.error)
                self.assertIn("godot_cli_scene", res.hint, "the hint must name the door that opens")
                self.assertEqual(self.boots, [], f"{name} took the box's one seat for a refusal")

    def test_a_declared_scene_that_was_never_written_names_the_file_and_costs_no_boot(self):
        # The snake state exactly: the bootstrap declared `run/main_scene` and never wrote the .tscn.
        settings = Path(self.proj) / "project.godot"
        settings.write_text(settings.read_text(encoding="utf-8")
                            + "\n[application]\n\nrun/main_scene=\"res://scenes/main.tscn\"\n",
                            encoding="utf-8")
        for name in self.PASSES:
            with self.subTest(pass_=name):
                self.boots.clear()
                res = getattr(self.cli, name)()
                self.assertFalse(res.ok, name)
                self.assertEqual(res.kind, "scene-missing", f"{name}: {res.error}")
                self.assertIn("scenes/main.tscn", res.error, "the refusal must name the missing file")
                self.assertIn("godot_cli_scene", res.hint)
                self.assertEqual(self.boots, [], f"{name} booted to be told the file is missing")

    def test_create_without_a_name_is_refused_before_any_boot(self):
        # The 2026-12-07 run: `op=create` with no --name wrote `[node name="" …]` — a broken .tscn the
        # engine serialises happily and every later check inherited. ClassDB.instantiate() gives the
        # root no name, so the refusal has to happen here, before the seat is taken.
        self.boots.clear()
        res = self.cli.scene_op("create", "res://scenes/main.tscn", type="Node3D")
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "bad-arguments")
        self.assertIn("name=", res.hint, "the hint must show the call that names the root")
        self.assertIn("--name", res.error, "the short reason names the missing flag")
        self.assertEqual(self.boots, [], "a broken scene was written by paying for a boot")

    def test_a_workspace_relative_scene_path_is_refused_not_silently_rerooted(self):
        # The same run grew a *nested* project: "GodotProject/scenes/main.tscn" typed from the
        # workspace root was re-rooted to res://GodotProject/scenes/main.tscn, a second project
        # directory inside this one, holding a broken scene. A path whose first segment is the
        # project's own directory name is a workspace path, and is refused before the boot.
        proj_name = Path(self.proj).name
        self.boots.clear()
        res = self.cli.scene_op("create", f"{proj_name}/scenes/main.tscn",
                                type="Node3D", name="Main")
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "bad-arguments")
        self.assertIn("workspace-relative", res.error)
        self.assertIn("res://scenes/main.tscn", res.hint,
                      "the hint must name the project-root spelling that works")
        self.assertEqual(self.boots, [], "a nested project was created by paying for a boot")
        self.assertFalse((Path(self.proj) / proj_name).exists(),
                         "the nested directory was created anyway")

    # ------------------------------------------------------------------ not a wall
    def test_a_project_with_a_scene_on_disk_still_boots(self):
        # The other direction, because a guard that fires on a healthy project is a new way to stop
        # shipping: once the scene exists and is declared, the pass must reach the engine.
        proj = Path(self.proj)
        (proj / "scenes").mkdir(parents=True, exist_ok=True)
        (proj / "scenes/main.tscn").write_text(
            '[gd_scene load_steps=1 format=3]\n\n[node name="Main" type="Node2D"]\n',
            encoding="utf-8")
        settings = proj / "project.godot"
        settings.write_text(settings.read_text(encoding="utf-8")
                            + '\n[application]\n\nrun/main_scene="res://scenes/main.tscn"\n',
                            encoding="utf-8")
        self.assertIsNone(self.cli._preflight_scene("", tool="godot_cli_smoke"))
        self.boots.clear()
        self.cli.smoke()
        self.assertTrue(any("--quit-after" in a for a in self.boots),
                        "a runnable project was refused by the pre-flight: no smoke boot recorded")
        self.boots.clear()
        self.cli.screenshot()
        self.assertTrue(any("--screenshot" in a for a in self.boots),
                        "screenshot was refused although the scene exists")

    def test_an_unreadable_project_is_unknown_and_never_refuses(self):
        # Rule 22's absence rule, applied to the box's own instrument: the scanner not answering is not
        # the project having no scene. The engine, not a guess, must get to speak.
        from gamebuilder.tools import godot_cli as mod
        real = mod.gp.scan_project
        mod.gp.scan_project = lambda *a, **kw: (_ for _ in ()).throw(OSError("unreadable"))
        try:
            self.assertIsNone(self.cli._preflight_scene("", tool="godot_cli_smoke"))
        finally:
            mod.gp.scan_project = real

    def test_which_scene_the_project_runs_is_read_in_exactly_one_place(self):
        # Four passes used to keep their own `re.search(r'main_scene=...')` over project.godot, which
        # cannot tell `run/main_scene` from another section's `main_scene`, nor a value from a comment.
        from gamebuilder.tools import godot_cli as mod
        src = Path(mod.__file__).read_text(encoding="utf-8")
        self.assertNotIn("search(r'main_scene=", src,
                         "a second regex reading the main scene appeared in godot_cli.py")
        self.assertGreaterEqual(src.count("self._resolved_scene("), 5,
                                "the scene-dependent passes must go through _resolved_scene")
