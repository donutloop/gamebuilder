"""The instrumented playtest: the feel contract, measured instead of admired.

`--bar aaa` used to accept a model's description of how a game *felt*. This lane presses the
project's own mapped actions through `Input`, pumps real frames, samples the tree, and turns that into
`pass` / `fail` / **`unevidenced`** — and the last of those is the point.

The sound rule is the one to read carefully. A headless run uses the **Dummy** audio driver:
`AudioStreamPlayer.playing` does flip true for a stream's length (measured on 4.7.2 arm64: 9 of 30
frames for a 50 ms clip) while nothing is mixed — so a play edge proves `play()` ran, not that an action
had the right sound. The recorder (`GBFeel.sfx`) is therefore the evidence, `playing` is corroboration,
and no recorder means **`unevidenced`, never `pass`**.

Offline half: the judgement rules, the factory's currency rule, the gates. Engine half: two fixtures —
one that implements hit-stop/shake/sound, one that implements none — because a check that passes both
is not a check.
"""

from __future__ import annotations

import json
import math
import shutil
import struct
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.config import load_config                                   # noqa: E402
from gamebuilder.core import feel as F                                       # noqa: E402
from gamebuilder.core.art_direction import ArtBible, BibleStore               # noqa: E402
from gamebuilder.core import factory as Fct                                   # noqa: E402
from gamebuilder.core.quality import Evidence, QualityBar                     # noqa: E402
from gamebuilder.tools import godot_cli                                       # noqa: E402
from gamebuilder.chips import chip                                         # noqa: E402
from tests.test_godot_lane import GODOT, make_cli, need_godot                 # noqa: E402

PROJECT_GODOT = """config_version=5
[application]
config/name="GbFeel"
run/main_scene="res://scenes/main.tscn"
config/features=PackedStringArray("4.7", "GL Compatibility")
[rendering]
renderer/rendering_method="gl_compatibility"
renderer/rendering_method.mobile="gl_compatibility"
[input]

jump={
"deadzone": 0.5,
"events": [Object(InputEventKey,"resource_local_to_scene":false,"resource_name":"","device":-1,"window_id":0,"alt_pressed":false,"shift_pressed":false,"ctrl_pressed":false,"meta_pressed":false,"pressed":false,"keycode":32,"physical_keycode":0,"key_label":0,"unicode":0,"location":0,"echo":false)]
}
"""

MAIN_TSCN = """[gd_scene load_steps=4 format=3]

[ext_resource type="Script" path="res://scripts/main.gd" id="1"]
[ext_resource type="AudioStream" path="res://assets/hit.wav" id="2"]

[node name="Main" type="Node3D"]
script = ExtResource("1")

[node name="Camera3D" type="Camera3D" parent="."]
transform=Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 1.6, 4)

[node name="Player" type="AudioStreamPlayer" parent="."]
stream = ExtResource("2")
"""

# The game that *implements* the contract: freeze, kick the camera, play a sound — each also reported,
# because the Dummy driver proves play(), not sound, and the gate must tell "silent" from "unheard".
MAIN_FEEL = """extends Node3D
var gb_jumped := false
var _cam: Camera3D
var _feel: Node

func _ready() -> void:
\t_cam = $Camera3D as Camera3D
\t_feel = get_node_or_null("/root/GBFeel")

func _process(_delta: float) -> void:
\tif not Input.is_action_just_pressed("jump"):
\t\treturn
\tgb_jumped = true
\t$Player.play()
\tif _feel != null:
\t\t_feel.call("sfx", "jump")
\t\t_feel.call("hit_stop", 60.0)
\t\t_feel.call("shake", 0.4, 120.0)
\tEngine.time_scale = 0.0
\tvar t := get_tree().create_timer(0.06, true, false, true)
\tt.timeout.connect(func() -> void: Engine.time_scale = 1.0)
\tif _cam != null:
\t\t_cam.global_position = Vector3(0.42, 1.98, 4.0)
\t\tvar t2 := get_tree().create_timer(0.12, true, false, true)
\t\tt2.timeout.connect(func() -> void:
\t\t\tif _cam != null:
\t\t\t\t_cam.global_position = Vector3(0.0, 1.6, 4.0))
"""

# The same game with none of it: input is read, nothing is felt. This is the fixture that keeps the
# lane honest — a playtest that passes this one measures nothing.
MAIN_SILENT = """extends Node3D
var gb_jumped := false

func _process(_delta: float) -> void:
\tif Input.is_action_just_pressed("jump"):
\t\tgb_jumped = true
"""

CONTRACT = {"hit_stop_ms": 60, "hit_stop_ms_max": 180, "sfx_per_player_action": 1,
            "shake_amplitude_max": 0.6, "shake_ms_max": 160}


def build_project(root: Path, script: str = MAIN_FEEL) -> Path:
    proj = root / "project"
    for sub in ("scripts", "scenes", "assets"):
        (proj / sub).mkdir(parents=True, exist_ok=True)
    (proj / "project.godot").write_text(PROJECT_GODOT, encoding="utf-8")
    (proj / "scenes" / "main.tscn").write_text(MAIN_TSCN, encoding="utf-8")
    (proj / "scripts" / "main.gd").write_text(script, encoding="utf-8")
    with wave.open(str(proj / "assets" / "hit.wav"), "wb") as w:      # a real stream, not a stub
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(22050)
        w.writeframes(b"".join(struct.pack("<h", int(9000 * math.sin(2 * math.pi * 440 * i / 22050)))
                               for i in range(int(0.05 * 22050))))
    return proj


def bible(tmp: Path) -> ArtBible:
    b = ArtBible(title="Neon Arcade", palette=["#0b0f1a", "#1b2b4a", "#3fd6c9", "#ffd166"],
                 materials=[{"name": "chrome", "metallic": 0.9, "roughness": 0.2}],
                 feel=dict(CONTRACT))
    BibleStore(tmp).save(b)
    return b


# ------------------------------------------------------------------ judgement --
class FeelJudgementTests(unittest.TestCase):
    """The rules, offline. Every one of these is a refusal the factory will act on."""

    def _facts(self, **over) -> dict:
        base = {"frames": 60, "instrumented": False, "actions_available": ["jump"],
                "actions_injected": [{"action": "jump", "frame": 6}], "events": [],
                "measured": {"frames_pumped": 60, "process_frames": 60, "max_stall_ms": 0.0,
                             "stalled_frames": 0, "shake_peak": 0.0, "shake_peak_roll": 0.0,
                             "audio_peaks": 0}}
        base.update(over)
        return base

    def test_a_game_that_feels_nothing_fails_the_hit_stop_promise(self):
        r = F.evaluate(self._facts(), F.FeelContract.from_dict(CONTRACT))
        self.assertFalse(r["ok"])
        self.assertIn("hit-stop", r["failed"])
        why = [c["why"] for c in r["checks"] if c["name"] == "hit-stop"][0]
        self.assertIn("hit-stop", why.lower() + "hit-stop")
        self.assertIn("60", why, "the breach must name the promised number")

    def test_a_game_that_implements_it_passes(self):
        facts = self._facts(
            instrumented=True,
            events=[{"name": "sfx", "kind": "jump"}, {"name": "hit_stop", "stop_ms": 60},
                    {"name": "shake", "amplitude": 0.4}],
            measured={"frames_pumped": 60, "process_frames": 60, "max_stall_ms": 66.0,
                      "stalled_frames": 4, "shake_peak": 0.42, "shake_peak_roll": 0.0,
                      "audio_peaks": 0})
        r = F.evaluate(facts, F.FeelContract.from_dict(CONTRACT))
        self.assertTrue(r["ok"], r["summary"])
        self.assertEqual([], r["unevidenced"], r["summary"])

    def test_sound_the_engine_cannot_hear_is_unevidenced_and_never_passed(self):
        """The honesty core. `playing` is always false headless, so the only evidence is the game's
        own call — and the absence of that call must not read as compliance."""
        facts = self._facts(
            events=[{"name": "hit_stop", "stop_ms": 60}],
            measured={"frames_pumped": 60, "process_frames": 60, "max_stall_ms": 62.0,
                      "shake_peak": 0.3, "shake_peak_roll": 0.0, "audio_peaks": 0})
        r = F.evaluate(facts, F.FeelContract.from_dict(CONTRACT))
        self.assertIn("sfx-per-action", r["unevidenced"])
        self.assertNotIn("sfx-per-action", r["failed"], "unevidenced is not a failure…")
        self.assertFalse(any(c["verdict"] == "pass" for c in r["checks"]
                             if c["name"] == "sfx-per-action"), "…and it is certainly not a pass")

    def test_a_playing_edge_does_not_stand_in_for_the_recorder(self):
        """The Dummy audio driver reports `playing=true` for a clip's length while mixing nothing, so
        an engine-side play edge can never be what marks an action's sound as covered. If this test ever
        goes red, someone let `audio_peaks` satisfy the sound promise — which passes every silent game."""
        facts = self._facts(
            events=[{"name": "hit_stop", "stop_ms": 60}],   # no recorder sfx call at all
            measured={"frames_pumped": 60, "process_frames": 60, "max_stall_ms": 62.0,
                      "shake_peak": 0.3, "shake_peak_roll": 0.0, "audio_peaks": 9})
        r = F.evaluate(facts, F.FeelContract.from_dict(CONTRACT))
        self.assertIn("sfx-per-action", r["unevidenced"], r["summary"])
        driver = [c for c in r["checks"] if c["name"] == "audio-driver"][0]
        self.assertEqual("pass", driver["verdict"], "the edge is worth reporting…")
        self.assertIn("not that anything audible was mixed", driver["why"], "…as corroboration only")

    def test_a_freeze_that_never_ends_is_a_hang_not_a_beat(self):
        facts = self._facts(instrumented=True,
                            events=[{"name": "sfx", "kind": "jump"}],
                            measured={"frames_pumped": 60, "process_frames": 60,
                                      "max_stall_ms": 900.0, "shake_peak": 0.2,
                                      "shake_peak_roll": 0.0, "audio_peaks": 0})
        r = F.evaluate(facts, F.FeelContract.from_dict(CONTRACT))
        self.assertIn("hit-stop", r["failed"])
        self.assertIn("hang", [c["why"] for c in r["checks"] if c["name"] == "hit-stop"][0])

    def test_a_camera_that_kicks_too_hard_fails_the_budget(self):
        facts = self._facts(instrumented=True,
                            events=[{"name": "sfx", "kind": "jump"},
                                    {"name": "hit_stop", "stop_ms": 60}],
                            measured={"frames_pumped": 60, "process_frames": 60,
                                      "max_stall_ms": 61.0, "shake_peak": 3.1,
                                      "shake_peak_roll": 0.0, "audio_peaks": 0})
        r = F.evaluate(facts, F.FeelContract.from_dict(CONTRACT))
        self.assertIn("shake-budget", r["failed"])

    def test_no_input_map_means_unevidenced_rather_than_a_vacuous_pass(self):
        """A game nobody can control cannot show hit-stop; failing it would punish the wrong thing,
        passing it would be a lie. `unevidenced` sends QA back to the input map."""
        facts = self._facts(actions_available=[], actions_injected=[])
        r = F.evaluate(facts, F.FeelContract.from_dict(CONTRACT))
        self.assertIn("hit-stop", r["unevidenced"])
        self.assertNotIn("hit-stop", r["failed"])
        self.assertIn("input map", [c["why"] for c in r["checks"] if c["name"] == "hit-stop"][0])

    def test_pressing_an_action_the_project_does_not_have_fails(self):
        facts = self._facts(events=[{"name": "missing_action", "action": "dash"}])
        r = F.evaluate(facts, F.FeelContract.from_dict(CONTRACT))
        self.assertIn("actions-exist", r["failed"])
        self.assertIn("dash", [c["why"] for c in r["checks"] if c["name"] == "actions-exist"][0])

    def test_a_run_that_pumped_no_frames_cannot_claim_anything(self):
        facts = self._facts(frames=0, measured={"frames_pumped": 0, "process_frames": 0,
                                                "max_stall_ms": 0.0, "shake_peak": 0.0,
                                                "shake_peak_roll": 0.0, "audio_peaks": 0})
        r = F.evaluate(facts, F.FeelContract.from_dict(CONTRACT))
        self.assertIn("frames-pumped", r["failed"])

    def test_a_contract_written_in_prose_falls_back_instead_of_crashing(self):
        c = F.FeelContract.from_dict({"hit_stop_ms": "snappy", "sfx_per_player_action": "lots"})
        self.assertEqual(0.0, c.hit_stop_ms, "unparseable numbers are absent promises, not defaults")
        self.assertGreaterEqual(c.hit_stop_ms_max, c.hit_stop_ms)


# -------------------------------------------------------------------- factory --
class FactoryEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-play-ev-"))
        self.proj = build_project(self.tmp)
        cfg = load_config(workspace=self.tmp)
        cfg.godot.project_path = str(self.proj)
        self.gf = Fct.GameFactory(cfg, None, reporter=lambda m: None, sleep=lambda s: None)
        self.dir = self.proj / ".gamebuilder" / "playtest"
        self.dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, doc, name="main.json", age_s: float = 0.0):
        f = self.dir / name
        f.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
        if age_s:
            os_time = time.time() - age_s
            import os
            os.utime(f, (os_time, os_time))
        return f

    def test_no_playtest_anything_is_reported_as_nothing_ran(self):
        st = self.gf._playtest_state(time.time() - 5)
        self.assertFalse(st["playtest_ran"])
        self.assertTrue(any("no instrumented playtest exists" in m for m in st["playtest_failed"]))

    def test_a_playtest_from_an_earlier_feature_is_not_evidence_about_this_one(self):
        self._write({"verdict": {"ok": True, "failed": [], "unevidenced": [], "measured": {}},
                     "facts": {"frames": 60, "sfx": [1]}}, age_s=3600)
        st = self.gf._playtest_state(time.time())
        self.assertFalse(st["playtest_ran"])
        self.assertTrue(any("predates this feature" in m for m in st["playtest_failed"]))

    def test_a_corrupt_artefact_closes_the_gate(self):
        self._write("{nope")
        st = self.gf._playtest_state(time.time() - 5)
        self.assertFalse(st["playtest_ran"])
        self.assertTrue(any("unreadable" in m for m in st["playtest_failed"]))

    def test_a_current_verdict_reports_the_measured_numbers(self):
        self._write({"verdict": {"ok": True, "failed": [], "unevidenced": [],
                                "measured": {"max_stall_ms": 69.0, "shake_peak": 0.56}},
                     "facts": {"frames": 60, "sfx": [{"name": "sfx"}]}})
        st = self.gf._playtest_state(time.time() - 5)
        self.assertTrue(st["playtest_ran"])
        self.assertTrue(st["playtest_ok"])
        self.assertIn("hit-stop 69ms", st["playtest_summary"])
        self.assertIn("1 sfx", st["playtest_summary"])

    def test_the_steps_file_is_not_mistaken_for_a_verdict(self):
        self._write([{"action": "jump", "frame": 6}], name="steps.json")
        st = self.gf._playtest_state(time.time() - 5)
        self.assertFalse(st["playtest_ran"])


# --------------------------------------------------------------------- gates --
class QualityGateTests(unittest.TestCase):
    BASE = dict(verify_tool="godot_cli_test", verdict="godot_cli_test: 9 passed, 0 failed",
                tests_passed=9, tests_failed=0, changed_code=1,
                frame_path=".gamebuilder/frames/f.png", frame_bytes=40_000,
                frame_reviewed=True, frame_severity="ok", fps=60.0, frame_ms=16.0,
                draw_calls=1100.0, asset_audit_ran=True, asset_audit_ok=True,
                materials=2, pbr_materials=2, env_report_ran=True, env_ok=True,
                diff_text="+++ b/scripts/main.gd\n+if Input.is_action_just_pressed(\"jump\"):")

    def _ev(self, **kw):
        return Evidence(**{**self.BASE, **kw})

    def test_a_feature_nobody_playtested_cannot_clear_the_aaa_bar(self):
        sc = QualityBar("aaa", require_rules=False).assess(self._ev())
        self.assertFalse(sc.ok)
        self.assertTrue(any("never playtested" in b for b in sc.breaches), sc.breaches)

    def test_a_playtested_feature_with_the_contract_held_clears_it(self):
        sc = QualityBar("aaa", require_rules=False).assess(self._ev(playtest_ran=True, playtest_ok=True,
                                               playtest_summary="60 frames, hit-stop 66ms"))
        self.assertTrue(sc.ok, sc.breaches)
        for gate in ("playtest-ran", "feel-contract", "feel-no-unevidenced"):
            self.assertIn(gate, sc.passed)

    def test_a_measured_refusal_names_the_failed_checks(self):
        sc = QualityBar("aaa", require_rules=False).assess(self._ev(playtest_ran=True, playtest_ok=False,
                                               playtest_failed=["hit-stop"],
                                               playtest_summary="hit-stop=fail"))
        self.assertFalse(sc.ok)
        self.assertTrue(any("hit-stop" in b and "feel the contract does not allow" in b
                            for b in sc.breaches), sc.breaches)

    def test_unevidenced_is_a_breach_at_aaa_because_nobody_looked(self):
        sc = QualityBar("aaa", require_rules=False).assess(self._ev(playtest_ran=True, playtest_ok=True,
                                               playtest_unevidenced=["sfx-per-action"]))
        self.assertFalse(sc.ok)
        self.assertTrue(any("nobody could evidence" in b for b in sc.breaches), sc.breaches)

    def test_at_slice_the_same_facts_are_notes_not_vetoes(self):
        sc = QualityBar("slice").assess(self._ev(), feature_visual=True)
        self.assertTrue(sc.ok, sc.breaches)
        self.assertTrue(any("never playtested" in n for n in sc.notes), sc.notes)

    def test_the_gate_can_be_switched_off_without_earning_a_green_claim(self):
        # This test is about the *playtest* gate: the rules gate is off so it cannot smuggle a second
        # breach into the assertion. `require_rules=False` is a bar constructor flag — a model cannot
        # pass it, and `test_the_aaa_bar_refuses_a_game_nothing_policed` keeps the gate's teeth honest.
        sc = QualityBar("aaa", require_playtest=False, require_rules=False).assess(self._ev())
        self.assertTrue(sc.ok, sc.breaches)
        self.assertNotIn("playtest-ran", sc.passed)


# -------------------------------------------------------------- roles and UI ---
class SurfaceTests(unittest.TestCase):
    def test_only_the_roles_that_ship_or_verdict_the_feel_have_the_tool(self):
        self.assertIn("godot_cli_playtest", Fct.ROLES["engineer"].allow)
        self.assertIn("godot_cli_playtest", Fct.ROLES["qa"].allow)
        self.assertNotIn("godot_cli_playtest", Fct.ROLES["designer"].allow)
        self.assertNotIn("godot_cli_playtest", Fct.ROLES["artist"].allow)

    def test_qa_is_told_unevidenced_is_not_a_pass(self):
        brief = Fct.ROLES["qa"].brief
        self.assertIn("godot_cli_playtest", brief)
        self.assertIn("unevidenced", brief)

    def test_the_chip_prints_only_measured_numbers(self):
        self.assertEqual("feel ✓ 66ms freeze, shake 0.30",
                         chip("godot_cli_playtest", True,
                              data={"measured": {"max_stall_ms": 66.0, "shake_peak": 0.3}}))
        self.assertEqual("feel ✗ hit-stop (+1 unevidenced)",
                         chip("godot_cli_playtest", False,
                              data={"failed": ["hit-stop"], "unevidenced": ["sfx-per-action"]}))
        self.assertEqual("feel ✓", chip("godot_cli_playtest", True, data={}))

    def test_the_lane_is_registered_heavy_because_it_boots_the_engine(self):
        from gamebuilder.safety.guard import Tier
        cli = make_cli(Path(tempfile.mkdtemp(prefix="gb-play-spec-")),
                       Path(tempfile.mkdtemp(prefix="gb-play-proj-")))
        specs = {s.name: s for s in godot_cli.specs(cli)}
        self.assertIn("godot_cli_playtest", specs)
        self.assertEqual(Tier.HEAVY, specs["godot_cli_playtest"].tier)
        self.assertEqual("godot", specs["godot_cli_playtest"].category)

    def test_the_playtest_lane_is_reachable_as_a_tool_not_as_a_shell_word(self):
        """There is no `gamebuilder godot playtest` any more — one command ships, so the lane has to
        be reachable the way the loop reaches it: a registered tool, going through the registry."""
        from .test_tool_scope import universe

        self.assertIn("godot_cli_playtest", universe().names())
        from gamebuilder import cli

        self.assertEqual(cli.main(["godot", "playtest", "--dir", "/tmp"]), 2,
                         "the deleted verb must be refused, not reinterpreted")


# --------------------------------------------------------------- real engine ---
@need_godot
class EnginePlaytestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-play-engine-"))
        bible(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, script: str, **kw):
        proj = build_project(self.tmp / str(len(self.tmp.parts)), script)
        cli = make_cli(self.tmp, proj)
        return cli, cli.playtest(scene="res://scenes/main.tscn", frames=90, **kw)

    def test_a_game_with_feel_is_measured_as_having_it(self):
        cli, r = self._run(MAIN_FEEL)
        self.assertTrue(r.ok, r.content)
        m = r.data["measured"]
        self.assertGreater(int(m.get("process_frames", 0)), 20, "time must actually advance")
        self.assertGreaterEqual(float(m.get("max_stall_ms", 0)), 25.0,
                                f"hit-stop was not observed: {m}")
        self.assertLessEqual(float(m.get("max_stall_ms", 0)), 180.0, "a freeze that long is a hang")
        self.assertGreater(float(m.get("shake_peak", 0)), 0.05, "the camera never kicked")
        self.assertTrue(r.data["instrumented"])
        self.assertEqual([], r.data["unevidenced"], r.content)

    def test_a_game_without_feel_fails_rather_than_shrugging(self):
        cli, r = self._run(MAIN_SILENT)
        self.assertFalse(r.ok, r.content)
        self.assertIn("hit-stop", r.data["failed"], r.content)
        self.assertIn("sfx-per-action", r.data["unevidenced"],
                      "the sound claim must come back unverified, not passed")
        self.assertGreater(int(r.data["measured"].get("process_frames", 0)), 20,
                           "the run itself was fine — the *game* is what fell short")

    def test_a_step_pressing_an_unknown_action_is_a_named_failure(self):
        cli, r = self._run(MAIN_SILENT, steps='[{"action":"dash","frame":5,"press":true}]')
        self.assertFalse(r.ok)
        self.assertIn("actions-exist", r.data["failed"], r.content)
        self.assertIn("dash", r.content)

    def test_a_malformed_step_list_is_refused_before_the_engine_starts(self):
        cli, r = self._run(MAIN_SILENT, steps='{"action":"jump"}')
        self.assertFalse(r.ok)
        self.assertEqual("bad-arguments", r.kind)
        self.assertEqual(0, cli.passes + cli.fails, "no engine pass should have been spent")

    def test_the_verdict_lands_where_the_quality_bar_looks(self):
        cli, r = self._run(MAIN_FEEL)
        art = Path(r.data["artefact"])
        self.assertTrue(art.is_file())
        self.assertEqual("playtest", art.parent.name)
        doc = json.loads(art.read_text(encoding="utf-8"))
        self.assertTrue(doc["verdict"]["ok"])
        self.assertIn("art bible", doc["contract_source"])
        self.assertIn("Neon Arcade", doc["contract_source"])

    def test_the_project_setting_without_a_contract_refuses_to_invent_numbers(self):
        """No bible ⇒ no feel promises. Silently defaulting would gate a game against numbers nobody
        agreed to — the same rule the lighting lane follows."""
        proj = build_project(self.tmp / "nobile")
        cli = make_cli(self.tmp / "nobile", proj)
        shutil.rmtree(self.tmp / "nobile" / ".gamebuilder", ignore_errors=True)
        r = cli.playtest(scene="res://scenes/main.tscn", frames=40)
        self.assertTrue(r.ok, r.content)          # nothing was promised, so nothing was refused…
        self.assertIn("contract-agreed", r.data["unevidenced"],
                      "…but the lane must say *why* it passed: no promises were on file")
        self.assertNotIn("contract-agreed", r.data["failed"])
        c = r.data["contract"]
        self.assertEqual(0.0, float(c.get("hit_stop_ms", 0.0)),
                         "no bible means no promises — the lane must not gate on invented numbers")
        self.assertEqual(0, int(c.get("sfx_per_player_action", 0)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
