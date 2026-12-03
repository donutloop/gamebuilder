"""The idea machine: work must come from an instrument that can fail it, or not at all.

Motivated by a real run. The stuck `snake` project (~/Workspace/snake, 2026-11-28) had 8 features retired
at the attempt ceiling, `main_scene` pointing at a scene that does not exist, and zero tests — and the
loop's answer to that state was `backlog exhausted … nothing left to build`, which ended the process.
The generator's job is to look at exactly that project and say what is missing, with the pass that will
decide it; its honesty test is the fixture on the other side, the one where it has nothing to say.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gamebuilder.core.generate import BacklogGenerator, signature


def make_project(root: Path, *, complete: bool = False) -> Path:
    """Two fixtures: a half-built game with real holes, and one where the checks are satisfied."""
    root.mkdir(parents=True, exist_ok=True)
    if not complete:
        (root / "project.godot").write_text(
            '[application]\n\nrun/main_scene="res://scenes/main.tscn"\n\n'
            '[rendering]\n\n', encoding="utf-8")
        (root / "scenes").mkdir(exist_ok=True)
        (root / "scenes" / "game.tscn").write_text(
            '[gd_scene load_steps=1 format=3]\n\n[node name="Root" type="Node3D"]\n', encoding="utf-8")
        (root / "scripts").mkdir(exist_ok=True)
        (root / "scripts" / "game.gd").write_text("extends Node3D\nfunc _ready():\n\tpass\n",
                                                  encoding="utf-8")
        (root / "scripts" / "orphan.gd").write_text("extends Node\n", encoding="utf-8")
        return root
    # A *finished* game has controls a player can actually press. An action with an empty `events`
    # list parses, counts in the InputMap, and can never be pressed — so leaving the binding out here
    # would make the fixture genuinely incomplete, and the generator would be right to say so.
    (root / "project.godot").write_text(
        '[application]\n\nrun/main_scene="res://scenes/main.tscn"\n\n'
        '[input]\n\nmove_left={\n"deadzone": 0.5,\n'
        '"events": [Object(InputEventKey,"resource_local_to_scene":false,"device":-1,'
        '"physical_keycode":65)]\n}\n', encoding="utf-8")
    (root / "scenes").mkdir(exist_ok=True)
    (root / "scenes" / "main.tscn").write_text(
        '[gd_scene load_steps=2 format=3]\n\n'
        '[ext_resource type="Script" path="res://scripts/game.gd" id="1"]\n\n'
        '[node name="Root" type="Node3D"]\nscript = ExtResource("1")\n\n'
        '[node name="Key" type="DirectionalLight3D" parent="."]\n\n'
        '[node name="HUD" type="CanvasLayer" parent="."]\n\n'
        '[node name="Score" type="Label" parent="HUD"]\n', encoding="utf-8")
    (root / "scripts").mkdir(exist_ok=True)
    (root / "scripts" / "game.gd").write_text(
        "extends Node3D\nfunc _ready():\n\tGBFeel.sfx(\"ready\")\n\tGBFeel.shake(0.2)\n"
        "func _unhandled_input(e):\n\tif e.is_action_pressed(\"pause\"):\n"
        "\t\tget_tree().paused = not get_tree().paused\n"
        "func _save():\n\tvar f = FileAccess.open(\"user://save.cfg\", FileAccess.WRITE)\n",
        encoding="utf-8")
    (root / "tests").mkdir(exist_ok=True)
    (root / "tests" / "test_game.gd").write_text("extends Node\n", encoding="utf-8")
    (root / "audio" / "blip.ogg").parent.mkdir(exist_ok=True)
    (root / "audio" / "blip.ogg").write_bytes(b"OggS")
    return root


class ProducerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-gen-"))

    def _gen(self, root: Path) -> BacklogGenerator:
        return BacklogGenerator(workspace=root)

    def test_a_half_built_game_names_what_is_missing(self):
        root = make_project(self.tmp / "half", complete=False)
        items = self._gen(root).propose(existing=[], limit=20)
        titles = " | ".join(i["title"] for i in items).lower()
        self.assertTrue(items, "a project with no input map, no tests and no bootable scene proposed nothing")
        for want in ("boots", "actions", "test lane", "feel", "pausable", "progress", "player"):
            self.assertIn(want, titles, f"{want!r} is a measured absence here and is not on the list: {titles}")
        for it in items:
            self.assertTrue(it["verify"].strip(), f"{it['title']} has no instrument")
            self.assertTrue(it["acceptance"].strip(), f"{it['title']} has no acceptance line")
            self.assertEqual(it["origin"], "robot")

    def test_a_finished_game_says_nothing(self):
        """The honesty half. A generator that always finds something is a wish machine, and every item
        it invents costs a role session and an engine pass."""
        root = make_project(self.tmp / "whole", complete=True)
        items = self._gen(root).propose(existing=[], limit=20)
        self.assertEqual([i["title"] for i in items], [],
                         f"nothing is missing, so nothing may be claimed: {items}")

    def test_a_gap_is_asked_once_even_across_runs(self):
        root = make_project(self.tmp / "half2", complete=False)
        g = self._gen(root)
        first = g.propose(existing=[], limit=20)
        again = self._gen(root).propose(existing=[i["title"] for i in first], limit=20)
        self.assertEqual(again, [], "the same measured absence came back as new work a second time")

    def test_a_fact_nobody_can_fail_is_refused_not_queued(self):
        root = make_project(self.tmp / "half3", complete=False)
        g = self._gen(root)
        facts, readings = g.facts()
        self.assertTrue(facts)
        facts[0].verify = "   "                                 # a rule that lost its instrument
        g.facts = lambda: (facts, readings)
        items = g.propose(existing=[], limit=20)
        self.assertEqual(len(items), len(facts) - 1,
                         "an item with no verify command was queued anyway")
        self.assertTrue(g.last_error, "an unenforceable item was dropped in silence")
        self.assertIn("refused", g.last_error)
        self.assertIn(facts[0].key, g.last_error, "the refusal must name the fact it refused")

    def test_the_same_project_produces_the_same_list(self):
        root = make_project(self.tmp / "half4", complete=False)
        a = [i["title"] for i in self._gen(root).propose(existing=[], limit=20)]
        b = [i["title"] for i in self._gen(root).propose(existing=[], limit=20)]
        self.assertEqual(a, b, "selection must be deterministic or a 24-hour run is not debuggable")
        self.assertEqual(self._gen(root).fingerprint(), self._gen(root).fingerprint())

    def test_a_missing_project_is_reported_not_invented(self):
        root = self.tmp / "nothing"
        root.mkdir(parents=True, exist_ok=True)
        self.assertEqual(self._gen(root).propose(existing=[]), [],
                         "with no project there is nothing to measure, so there is nothing to propose")

    def test_the_generator_is_offline_by_construction(self):
        """No engine, no GPU seat, no endpoint: this runs inside the picker, on every empty queue."""
        src = (Path(__file__).resolve().parents[1] / "gamebuilder" / "core" / "generate.py").read_text()
        for forbidden in ("subprocess", "safety.gpu", "safety import gpu", "LLMClient", "GodotCLI("):
            self.assertNotIn(forbidden, src, f"{forbidden} has no business being in the idea lane")
        self.assertIn("scan_project", src, "the facts must come from the offline scanner")

    def test_signature_folds_wording_not_meaning(self):
        self.assertEqual(signature("Add pause support!"), signature("pause support, add it"))
        self.assertNotEqual(signature("Add pause support"), signature("Add audio support"))


if __name__ == "__main__":
    unittest.main()
