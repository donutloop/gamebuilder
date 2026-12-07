"""The lighting lane: an art bible that ends up *in the scene*, verified by the engine.

Two halves, deliberately. The offline half is the cheap one — the bible→spec translation, the
refusals, the quality gate, the factory's evidence rules — and it runs everywhere. The engine half
runs only where a Godot 4 binary exists, and it is the half that earns the feature's name: applying
the lighting, then reading the saved file back in a *second* engine pass and reporting what the
engine would not hold. An intent that was never verified is exactly the kind of claim this repository
is built to refuse.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.caps import Caps                                          # noqa: E402
from gamebuilder.config import load_config                                 # noqa: E402
from gamebuilder.core.art_direction import ArtBible, BibleStore            # noqa: E402
from gamebuilder.core import factory as F                                  # noqa: E402
from gamebuilder.core.prompts import LOOP_RULES                            # noqa: E402
from gamebuilder.core.quality import Evidence, QualityBar                  # noqa: E402
from gamebuilder.detect import find_godot_binary                           # noqa: E402
from gamebuilder.safety.guard import Guard                                  # noqa: E402
from gamebuilder.safety.sandbox import WorkspaceJail                        # noqa: E402
from gamebuilder.safety.watchdog import MemoryWatchdog                      # noqa: E402
from gamebuilder.tools import godot_cli                                     # noqa: E402
from gamebuilder.tools.godot_cli import GodotCLI                            # noqa: E402
from gamebuilder.chips import chip                                       # noqa: E402

GODOT, _SOURCE = find_godot_binary(Path.home())
need_godot = unittest.skipUnless(bool(GODOT), "no Godot 4 binary on this host")

PROJECT_GODOT = """config_version=5
[application]
config/name="GbLighting"
run/main_scene="res://scenes/arena.tscn"
config/features=PackedStringArray("4.7", "GL Compatibility")
[rendering]
renderer/rendering_method="gl_compatibility"
renderer/rendering_method.mobile="gl_compatibility"
"""

# A 3D scene with nothing but a camera: no lighting, no environment, nothing to hide behind.
ARENA_TSCN = """[gd_scene load_steps=1 format=3]

[node name="Arena" type="Node3D"]

[node name="Camera3D" type="Camera3D" parent="."]
transform=Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 1.6, 4)
"""


def build_project(root: Path) -> Path:
    proj = root / "project"
    (proj / "scenes").mkdir(parents=True, exist_ok=True)
    (proj / "project.godot").write_text(PROJECT_GODOT, encoding="utf-8")
    (proj / "scenes" / "arena.tscn").write_text(ARENA_TSCN, encoding="utf-8")
    return proj


def make_cli(workspace: Path, project: Path | None = None, binary: str | None = GODOT) -> GodotCLI:
    cfg = load_config(workspace=workspace)
    if binary:
        cfg.godot.binary = binary
    if project is not None:
        cfg.godot.project_path = str(project)
    cfg.host.emergency_gib = 0.5                # a busy co-tenant box must not skip the lane
    cfg.host.critical_gib = 1.0
    jail = WorkspaceJail(workspace, cfg.safety.deny_write_globs)
    caps = Caps(cfg, workspace).refresh()
    return GodotCLI(cfg, caps, jail, MemoryWatchdog.from_cfg(cfg.host), Guard(), journal=None)


def bible(tmp: Path, **over) -> ArtBible:
    b = ArtBible(title="Neon Arcade", seed="neon arcade",
                 palette=["#0b1026", "#12204a", "#3fd6c9", "#ff2e88"],
                 post=["ACES tonemap", "glow", "SSAO", "colour grade"],
                 lighting={"key_to_fill": 5.0, "rim": True, "shadows": "cascade set",
                           "key_energy": 1.8},
                 materials=[{"name": "chrome", "metallic": 0.9, "roughness": 0.2}])
    for k, v in over.items():
        setattr(b, k, v)
    BibleStore(tmp).save(b)
    return b


# ------------------------------------------------------------------ offline --
class LightingPlanTests(unittest.TestCase):
    """The plan must come out of the document. A tool with its own taste is how every generated game
    ends up with the same three defaults."""

    def test_plan_comes_from_the_document(self):
        tmp = Path(tempfile.mkdtemp(prefix="gb-light-plan-"))
        bible(tmp)
        b = BibleStore(tmp).load()
        plan = b.lighting_plan()
        self.assertEqual("ACES", plan["tonemap"])
        self.assertTrue(plan["glow"], "the post stack says glow")
        self.assertTrue(plan["ssao"], "the post stack says SSAO")
        self.assertFalse(plan["ssr"], "nobody asked for SSR")
        self.assertEqual(5.0, plan["key_to_fill"])
        self.assertEqual(1.8, plan["key_energy"])
        self.assertTrue(plan["shadows"])
        # the ambient tint is the palette's darkest entry, not a constant in a helper function
        self.assertEqual("#0b1026", plan["ambient_color"])

    def test_a_different_document_produces_a_different_scene(self):
        """The check that the plan is *derived*: change the prose, the engine properties move."""
        tmp = Path(tempfile.mkdtemp(prefix="gb-light-plan2-"))
        bible(tmp, post=["AgX tonemap", "SSR", "fog"], lighting={"key_to_fill": 2.0,
                                                                  "shadows": ""})
        plan = BibleStore(tmp).load().lighting_plan()
        self.assertEqual("AgX", plan["tonemap"])
        self.assertTrue(plan["ssr"])
        self.assertTrue(plan["fog"])
        self.assertFalse(plan["glow"])
        self.assertFalse(plan["shadows"])
        self.assertEqual(2.0, plan["key_to_fill"])

    def test_no_document_means_no_plan(self):
        tmp = Path(tempfile.mkdtemp(prefix="gb-light-plan3-"))
        self.assertEqual({}, ArtBible(title="never saved").lighting_plan(),
                         "an unsaved bible is not a target, so it must not light anything")


class ToolRefusalTests(unittest.TestCase):
    """Every refusal names the fix, because the model reads these strings and decides what to do."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-light-refuse-"))
        self.proj = build_project(self.tmp)
        self.cli = make_cli(self.tmp, self.proj, binary="")     # no binary: refusals must not need one

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_lighting_without_a_look_target_is_refused_not_guessed(self):
        r = self.cli.environment(apply=True)
        self.assertFalse(r.ok)
        self.assertEqual("no-target", r.kind)
        self.assertIn("art_bible", r.hint)

    def test_the_three_absences_are_three_sentences(self):
        """`no art bible to light from` covered all of them, and the run paid for it.

        The 2026-12-06 engineer was halted by the circuit breaker after `godot_cli_environment` twice
        answered `no art bible to light from` — while `.gamebuilder/art_bible.json` sat in the folder
        containing a look target (the plan was empty because `lighting_plan()` bailed on a timestamp).
        The model picks its next action from this string, so "nobody wrote one", "the file is empty"
        and "it says nothing about lighting" cannot share a sentence (AGENTS rule 15).
        """
        missing = self.cli.environment(apply=True)
        self.assertIn("ever been written", missing.error)

        (self.proj.parent / ".gamebuilder").mkdir(parents=True, exist_ok=True)
        bible_path = self.proj.parent / ".gamebuilder" / "art_bible.json"
        bible_path.write_text(json.dumps({"title": "empty target"}), encoding="utf-8")
        empty = self.cli.environment(apply=True)
        self.assertIn("empty", empty.error)
        self.assertNotIn("ever been written", empty.error,
                         "an authored-but-empty document is not the same absence as no file")

        bible_path.write_text(json.dumps({"title": "palette only", "palette": ["#101010", "#abcdef"],
                                          "materials": [{"name": "chrome", "metallic": 0.9,
                                                         "roughness": 0.2}]}), encoding="utf-8")
        no_lighting = self.cli.environment(apply=True)
        self.assertIn("nothing about lighting", no_lighting.error)
        self.assertNotIn("empty", no_lighting.error,
                         "a target that names colours and finishes did state something")

    def test_a_hand_written_look_target_lights_the_scene(self):
        """Authored by `fs_write`, never touched by the store: no stamp, all authority.

        This is the exact shape the 2026-12-06 designer produced. The store's own timestamp is 0 and
        the fields are the shapes a model writes (`post` as an object, `background` beside `palette`,
        `budget` instead of `perf`), and the scene must light from it.
        """
        (self.proj.parent / ".gamebuilder").mkdir(parents=True, exist_ok=True)
        (self.proj.parent / ".gamebuilder" / "art_bible.json").write_text(
            json.dumps({"title": "3D neon snake",
                        "palette": ["#0b0f1a", "#3fd6c9"],
                        "post": {"tonemap": "linear", "bloom_threshold": 0.8},
                        "lighting": {"key": {"energy": 1.2}, "fill": {"energy": 0.25}}}),
            encoding="utf-8")
        r = self.cli.environment(apply=True)
        self.assertTrue(r.ok, f"a real authored target must light: {r.error}")
        self.assertIn("art bible", r.content or "")

    def test_a_spec_that_is_not_json_is_a_named_failure(self):
        (self.proj / "spec.json").write_text("{tonemap: ACES", encoding="utf-8")
        r = self.cli.environment(apply=True, spec="spec.json")
        self.assertFalse(r.ok)
        self.assertEqual("bad-arguments", r.kind)

    def test_a_scene_cannot_walk_out_of_the_project(self):
        """`Path.is_relative_to` says `project/../../etc/passwd` starts with `project`, because it
        compares unnormalised parts. The jail resolves before it answers, which is the whole point
        of having one — so this must be a refusal, not a read of somebody's /etc."""
        # The first two escape the workspace and must be refused *as escapes*; the third collapses
        # back inside it (`a/b/../../..` lands on the workspace root), so it is simply a scene that
        # does not exist. Either way nothing outside the jail is read, and no path is echoed as if it
        # had been.
        for attempt, expected in (("res://../../etc/passwd", "sandbox"),
                                  ("res://./../../etc/passwd", "sandbox"),
                                  ("res://a/b/../../../etc/passwd", "scene-missing")):
            r = self.cli.environment(apply=True, scene=attempt)
            self.assertFalse(r.ok, attempt)
            self.assertEqual(expected, r.kind, attempt)
        self.assertNotIn("root:", r.content or "", "the tool must not have read /etc/passwd")

    def test_a_spec_file_cannot_be_a_way_to_read_the_host(self):
        r = self.cli.environment(apply=True, spec="../../etc/passwd")
        self.assertFalse(r.ok)
        self.assertEqual("sandbox", r.kind)

    def test_a_scene_that_does_not_exist_says_so(self):
        r = self.cli.environment(apply=False, scene="res://scenes/ghost.tscn")
        self.assertFalse(r.ok)
        # `scene-missing`, not a generic `not-found`: the refusal names the file, names the tool that
        # writes it, and is in `circuit.REFUSAL_KINDS` so a role repeating it is treated as spinning
        # rather than as meeting a broken box — and it costs no boot to learn.
        self.assertEqual("scene-missing", r.kind)
        self.assertIn("godot_cli_scene", r.hint)

    def test_the_lane_is_registered_as_a_write_tier_godot_tool(self):
        """A tool the model can light a scene with must be guarded as a write, or the whole
        guard/capability model has a hole in it."""
        specs = {s.name: s for s in godot_cli.specs(self.cli)}
        self.assertIn("godot_cli_environment", specs)
        spec = specs["godot_cli_environment"]
        self.assertEqual("godot", spec.category)
        self.assertEqual(godot_cli.Tier.WRITE, spec.tier)


class FactoryEvidenceTests(unittest.TestCase):
    """The gate reads artefacts off disk, and an artefact from an earlier feature is not evidence
    about this one — the same discipline the frame review follows."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-light-ev-"))
        self.proj = build_project(self.tmp)
        cfg = load_config(workspace=self.tmp)
        cfg.godot.project_path = str(self.proj)
        self.gf = F.GameFactory(cfg, None, reporter=lambda m: None, sleep=lambda s: None)
        self.env_dir = self.proj / ".gamebuilder" / "env"
        self.env_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, payload, name="arena.json", age_s: float = 0.0):
        f = self.env_dir / name
        f.write_text(json.dumps(payload) if not isinstance(payload, str) else payload,
                     encoding="utf-8")
        if age_s:
            os.utime(f, (time.time() - age_s, time.time() - age_s))
        return f

    def test_a_read_back_from_an_earlier_feature_is_not_evidence_about_this_one(self):
        self._write({"ok": True, "environment": {"tonemap_mode": 3}, "lights": []}, age_s=3600)
        st = self.gf._lighting_state(time.time())
        self.assertFalse(st["env_report_ran"])
        self.assertTrue(any("predates this feature" in m for m in st["env_mismatches"]), st)

    def test_a_corrupt_read_back_closes_the_gate_rather_than_opening_it(self):
        self._write("{not json")
        st = self.gf._lighting_state(time.time() - 5)
        self.assertFalse(st["env_report_ran"])
        self.assertFalse(st["env_ok"])
        self.assertTrue(any("unreadable" in m for m in st["env_mismatches"]), st)

    def test_no_read_back_at_all_is_reported_as_nothing_ran(self):
        st = self.gf._lighting_state(time.time() - 5)
        self.assertFalse(st["env_report_ran"])
        self.assertTrue(any("no lighting read-back exists" in m for m in st["env_mismatches"]), st)

    def test_a_current_read_back_reports_what_the_engine_measured(self):
        self._write({"ok": True,
                     "environment": {"tonemap_mode": 3,
                                     "tonemap_mode_names": ["Linear", "Reinhard", "Filmic", "ACES",
                                                            "AgX"],
                                     "glow_enabled": True, "ssao_enabled": True},
                     "lights": [{"name": "gb_key_light", "energy": 1.6, "shadow": True},
                                {"name": "gb_fill_light", "energy": 0.4, "shadow": False},
                                {"name": "gb_rim_light", "energy": 0.9, "shadow": False}]})
        st = self.gf._lighting_state(time.time() - 5)
        self.assertTrue(st["env_report_ran"])
        self.assertTrue(st["env_ok"])
        self.assertIn("tonemap=ACES", st["env_summary"])
        self.assertIn("key:fill 4.0:1", st["env_summary"])
        self.assertIn("3 light(s)", st["env_summary"])

    def test_a_scene_that_only_looks_lit_does_not_pass_on_looks(self):
        """`ok` true but a mismatch recorded is a refusal: the report is allowed to contradict itself
        only in the strict direction."""
        self._write({"ok": True, "environment": {}, "lights": [],
                     "mismatches": ["no fill light — the image is single-source and will read flat"]})
        st = self.gf._lighting_state(time.time() - 5)
        self.assertTrue(st["env_report_ran"])
        self.assertFalse(st["env_ok"])


class RoleAndPromptTests(unittest.TestCase):
    """Capability scoping and the words the roles are given — both are load-bearing, both drift."""

    def test_only_the_roles_that_can_act_on_lighting_have_the_tool(self):
        self.assertIn("godot_cli_environment", F.ROLES["engineer"].allow)
        self.assertIn("godot_cli_environment", F.ROLES["qa"].allow)
        self.assertNotIn("godot_cli_environment", F.ROLES["designer"].allow)
        self.assertNotIn("godot_cli_environment", F.ROLES["artist"].allow,
                         "the artist makes geometry and materials; the rig is the engineer's job")

    def test_qa_is_told_an_unlit_scene_is_a_fail(self):
        brief = F.ROLES["qa"].brief
        self.assertIn("godot_cli_environment", brief)
        self.assertIn("WorldEnvironment", brief)

    def test_the_craft_rules_teach_the_read_back_not_the_intent(self):
        """The prompt half matters as much as the tool half: if the roles are never told a scene can
        be unlit, they will keep shipping frames that are."""
        self.assertIn("godot_cli_environment", LOOP_RULES)
        self.assertIn("re-reads it in the engine", LOOP_RULES)
        self.assertIn("unlit however tolerable the screenshot looks", LOOP_RULES)


class ChipTests(unittest.TestCase):
    """A chip may only print numbers that were measured. This is the UI's honesty contract."""

    def test_the_chip_reports_measured_state(self):
        line = chip("godot_cli_environment", True, data={
            "environment": {"tonemap_mode": 3,
                            "tonemap_mode_names": ["Linear", "Reinhard", "Filmic", "ACES", "AgX"],
                            "glow_enabled": True, "ssao_enabled": True},
            "lights": [{}, {}, {}]})
        self.assertEqual("light ✓ aces, glow, ssao, 3 lights", line)

    def test_the_chip_says_what_broke_without_inventing_numbers(self):
        self.assertEqual("light ✗ 2 mismatches",
                         chip("godot_cli_environment", False, data={"mismatches": ["a", "b"]}))
        self.assertEqual("light ✗ unlit",
                         chip("godot_cli_environment", False, data={}))


# --------------------------------------------------------------- real engine --
@need_godot
class EngineLightingTests(unittest.TestCase):
    """Real `--headless` passes against Godot on this node: apply, then read the file back."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-light-engine-"))
        self.proj = build_project(self.tmp)
        self.cli = make_cli(self.tmp, self.proj)
        # a wedged engine pass must not hold the GPU seat; the lane carries its own deadline
        self.t0 = time.time()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_applying_the_bible_lights_the_scene_and_the_engine_agrees(self):
        bible(self.tmp)
        r = self.cli.environment(apply=True)
        self.assertTrue(r.ok, r.content)
        self.assertTrue(r.data["apply"])
        scene = (self.proj / "scenes" / "arena.tscn").read_text(encoding="utf-8")
        self.assertIn("WorldEnvironment", scene)
        self.assertIn("Environment", scene)
        self.assertIn("gb_key_light", scene)
        self.assertIn("gb_fill_light", scene)
        self.assertLess(time.time() - self.t0, 180.0)

    def test_the_saved_file_reads_back_with_the_targets_numbers(self):
        """The proof is the *second* pass reading the first pass's bytes, so a save that silently
        dropped the resource cannot report success."""
        bible(self.tmp)
        self.assertTrue(self.cli.environment(apply=True).ok)
        again = self.cli.environment(apply=False)
        self.assertTrue(again.ok, again.content)
        env = again.data["environment"]
        names = env["tonemap_mode_names"]
        # resolved by name against the engine's own enum metadata — not a hardcoded 3
        self.assertEqual(names.index("ACES"), int(env["tonemap_mode"]))
        self.assertTrue(env["glow_enabled"])
        self.assertTrue(env["ssao_enabled"])
        self.assertTrue(env["has_sky"])
        lights = {l["name"]: l for l in again.data["lights"]}
        self.assertIn("gb_key_light", lights)
        self.assertIn("gb_fill_light", lights)
        self.assertTrue(lights["gb_key_light"]["shadow"], "the key light carries the shadows")
        self.assertFalse(lights["gb_fill_light"]["shadow"], "the fill must not double the shadow cost")
        ratio = (float(lights["gb_key_light"]["energy"]) /
                 float(lights["gb_fill_light"]["energy"]))
        self.assertAlmostEqual(5.0, ratio, delta=0.5)

    def test_an_unlit_scene_is_reported_as_unlit(self):
        """The negative case, because a tool that always finds lighting proves nothing: this scene
        really has no WorldEnvironment, and the report must say so rather than reassure."""
        r = self.cli.environment(apply=False)
        self.assertTrue(r.ok, r.content)
        self.assertFalse(r.data["environment"])
        self.assertEqual([], r.data["lights"])

    def test_an_enum_the_build_does_not_have_is_a_named_refusal_not_a_silent_noop(self):
        """The dangerous failure this lane exists to avoid: `set()` on a bad enum value is a no-op,
        so the scene keeps the old look while every call reports success. We refuse by name instead."""
        (self.proj / "spec.json").write_text(json.dumps({"tonemap": "Unobtainium"}),
                                             encoding="utf-8")
        r = self.cli.environment(apply=True, spec="spec.json", from_bible=False)
        self.assertFalse(r.ok)
        self.assertIn("not one of", r.content)
        self.assertIn("AgX", r.content, "the refusal must list what this build actually offers")

    def test_a_scene_that_cannot_be_saved_does_not_report_a_green_lighting_pass(self):
        """Exit code 0 from the engine is not the verdict — the write must have happened."""
        bible(self.tmp)
        scene = self.proj / "scenes" / "arena.tscn"
        os.chmod(scene, 0o444)
        try:
            r = self.cli.environment(apply=True)
        finally:
            os.chmod(scene, 0o644)
        self.assertFalse(r.ok, r.content)
        self.assertTrue(any("ResourceSaver" in c or "save" in c.lower()
                            for c in r.data.get("changes", [])) or "save" in r.content.lower(),
                        r.content)

    def test_the_report_is_written_where_the_quality_bar_can_find_it(self):
        """The factory's gate reads `.gamebuilder/env/*.json`; if the lane stopped writing it, the
        bar would fail every AAA feature for a reason nobody could see from the tool output."""
        bible(self.tmp)
        self.assertTrue(self.cli.environment(apply=True).ok)
        artefacts = list((self.proj / ".gamebuilder" / "env").glob("*.json"))
        self.assertEqual(1, len(artefacts), artefacts)
        facts = json.loads(artefacts[0].read_text(encoding="utf-8"))
        self.assertTrue(facts["ok"])
        self.assertIn("tonemap_mode_names", facts["environment"])


class QualityGateWiringTests(unittest.TestCase):
    """The gate's own truth table, independent of the engine half."""

    BASE = dict(verify_tool="godot_cli_test", verdict="godot_cli_test: 9 passed, 0 failed",
                tests_passed=9, tests_failed=0, changed_code=2,
                frame_path=".gamebuilder/frames/last.png", frame_bytes=90_000,
                frame_reviewed=True, frame_severity="ok", fps=60.0, frame_ms=16.0,
                draw_calls=1200.0, asset_audit_ran=True, asset_audit_ok=True,
                materials=2, pbr_materials=2,
                # the other AAA gates are satisfied here so this class measures exactly one thing:
                # the lighting read-back gate. An unrelated breach would make every assertion a coin flip.
                playtest_ran=True, playtest_ok=True,
                playtest_summary="60 frames, hit-stop 66ms, shake peak 0.32, 1 sfx",
                diff_text="+++ b/scenes/arena.tscn\n+[node name=\"Arena\" type=\"Node3D\"]")

    def _ev(self, **kw):
        return Evidence(**{**self.BASE, **kw})

    def test_absence_of_the_read_back_is_the_breach_at_aaa(self):
        sc = QualityBar("aaa", require_rules=False).assess(self._ev())
        self.assertFalse(sc.ok)
        self.assertTrue(any("never read back from the engine" in b for b in sc.breaches), sc.breaches)

    def test_a_measured_lit_scene_clears_the_gate(self):
        sc = QualityBar("aaa", require_rules=False).assess(self._ev(env_report_ran=True, env_ok=True,
                                               env_summary="tonemap=ACES"))
        self.assertTrue(sc.ok, sc.breaches)
        self.assertIn("lighting-in-scene", sc.passed)

    def test_the_gate_can_be_turned_off_honestly_but_not_by_a_model(self):
        """A flag on the bar, for a 2D project where the gate does not apply — never a string the
        model can pass, and never a config knob that quietly launders an unlit scene."""
        sc = QualityBar("aaa", require_lighting=False, require_rules=False).assess(self._ev())
        self.assertTrue(sc.ok, sc.breaches)
        self.assertNotIn("lighting-in-scene", sc.passed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
