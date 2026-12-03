"""The architecture lane: a document before the code, four gates, and a loop that will not stop.

Each test here exists because the behaviour it protects is the one that rots quietly:

* **refusals** — a contract that cannot be failed must come back naming the field, or the loop
  enforces a paragraph;
* **the four gates each say something different** — one assertion per gate, in both directions: the
  defect that must be caught, and the healthy document that must not be accused (rule 19's unclimbable
  wall is a gate that fires on good work);
* **`unevidenced` is never ready** — the honesty property of the whole lane;
* **drift** — the document and the bytes disagree in *both* directions, and the harness's own scratch
  files never count as the author's work;
* **amendments** — the architecture may be enhanced while the code is written, but only against a
  measurement, and taking a module away costs a receipt;
* **`refine` never stops the run** — an unready document buys another draft and an escalation, never
  an exit, and never a silent "good enough".
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.core import architecture as A                                    # noqa: E402
from gamebuilder.core import production as pr                                      # noqa: E402

DESC = "a neon snake that eats light"


def plan_of(description: str = DESC) -> pr.Plan:
    """A real production plan — the reviewer must be able to read the same fields the factory hands it."""
    return pr.validate(pr.defaults(description), description=description, source="default")


def healthy_raw(**overrides) -> dict:
    """A document that passes all four gates, built from the same fallback the loop uses.

    Derived from `production.defaults()` rather than hand-typed so the coverage gate is checked
    against a *real* plan: a fixture that disagreed with the design would test the fixture.
    """
    raw = A.defaults(DESC, plan_of())
    raw.update(overrides)
    return raw


def healthy(**overrides) -> A.Architecture:
    return A.validate(healthy_raw(**overrides), description=DESC, source="model")


def contract_of(raw: dict, needle: str) -> dict:
    for c in raw["contracts"]:
        if needle in c["path"]:
            return c
    raise AssertionError(f"no fixture contract matching {needle!r}")


def strip_ownership(raw: dict, path: str) -> None:
    """Take a module's state claims away *consistently* — the owner table and the module must stop
    claiming it together, or `validate` rightly refuses the document for disagreeing with itself."""
    for c in raw["contracts"]:
        if c["path"] == path:
            c["owns_state"] = []
            c["handles"] = []
    raw["state_owners"] = {k: v for k, v in raw["state_owners"].items() if v != path}
    raw["input_map"] = {k: v for k, v in raw["input_map"].items() if v != path}


def review_of(arch: A.Architecture, *, plan=..., scan=None) -> A.ReviewReport:
    return A.review(arch, plan=plan_of() if plan is ... else plan, scan=scan)


def gate(report: A.ReviewReport, name: str) -> A.ReviewVerdict:
    return next(v for v in report.verdicts if v.reviewer == name)


# ------------------------------------------------------------------ the vocabulary --
class ValidationTests(unittest.TestCase):
    """Every uncheckable claim is refused naming the field; a sound document is accepted."""

    def test_a_sound_document_is_accepted_and_fingerprinted(self):
        arch = healthy()
        self.assertTrue(arch.contracts and arch.scenes)
        self.assertEqual(len(arch.fingerprint()), 16)
        self.assertNotEqual(arch.fingerprint(), healthy().fingerprint()[:-1] + "0")

    def test_no_contracts_is_refused_because_that_is_not_an_architecture(self):
        with self.assertRaises(A.ArchError) as ctx:
            A.validate({"title": "x", "summary": "y", "contracts": [], "scenes": []})
        self.assertEqual(ctx.exception.kind, "arch-invalid")
        self.assertIn("contracts", str(ctx.exception))

    def test_a_module_outside_the_project_is_refused(self):
        raw = healthy_raw()
        raw["contracts"][0]["path"] = "/etc/passwd"
        with self.assertRaises(A.ArchError) as ctx:
            A.validate(raw)
        self.assertIn("escapes the project", str(ctx.exception))

    def test_a_traversing_path_is_refused(self):
        raw = healthy_raw()
        raw["contracts"][0]["path"] = "res://../../etc/passwd.gd"
        with self.assertRaises(A.ArchError) as ctx:
            A.validate(raw)
        self.assertIn("traverses", str(ctx.exception))

    def test_a_scene_path_cannot_stand_in_for_a_module(self):
        raw = healthy_raw()
        raw["contracts"][0]["path"] = "res://scenes/main.tscn"
        with self.assertRaises(A.ArchError) as ctx:
            A.validate(raw)
        self.assertIn(".gd", str(ctx.exception))

    def test_the_same_module_declared_twice_is_refused(self):
        raw = healthy_raw()
        raw["contracts"].append(dict(raw["contracts"][1], cases=[dict(c) for c in
                                                                  raw["contracts"][1]["cases"]]))
        raw["contracts"][1]["path"] = raw["contracts"][0]["path"]
        with self.assertRaises(A.ArchError) as ctx:
            A.validate(raw)
        self.assertIn("declared twice", str(ctx.exception))

    def test_a_purpose_that_is_not_a_sentence_is_refused(self):
        raw = healthy_raw()
        raw["contracts"][0]["purpose"] = "stuff"
        with self.assertRaises(A.ArchError) as ctx:
            A.validate(raw)
        self.assertIn("purpose", str(ctx.exception))

    def test_a_module_with_no_cases_is_a_paragraph_and_is_refused(self):
        raw = healthy_raw()
        raw["contracts"][0]["cases"] = []
        with self.assertRaises(A.ArchError) as ctx:
            A.validate(raw)
        self.assertIn("cases", str(ctx.exception))

    def test_the_sunny_day_case_is_required_by_name(self):
        raw = healthy_raw()
        raw["contracts"][0]["cases"] = [c for c in raw["contracts"][0]["cases"]
                                        if c["kind"] != "happy"]
        with self.assertRaises(A.ArchError) as ctx:
            A.validate(raw)
        self.assertIn("sunny-day", str(ctx.exception))

    def test_an_invented_case_kind_is_refused_listing_the_real_ones(self):
        raw = healthy_raw()
        raw["contracts"][0]["cases"][0]["kind"] = "vibes"
        with self.assertRaises(A.ArchError) as ctx:
            A.validate(raw)
        for kind in A.CASE_KINDS:
            self.assertIn(kind, str(ctx.exception) + (ctx.exception.hint or ""))

    def test_a_case_needs_when_and_then(self):
        raw = healthy_raw()
        raw["contracts"][0]["cases"][0]["then"] = ""
        with self.assertRaises(A.ArchError) as ctx:
            A.validate(raw)
        self.assertIn("when", str(ctx.exception))

    def test_a_dependency_on_an_undeclared_module_is_refused(self):
        raw = healthy_raw()
        raw["contracts"][0]["depends_on"] = ["res://scripts/ghost.gd"]
        with self.assertRaises(A.ArchError) as ctx:
            A.validate(raw)
        self.assertIn("not a declared module", str(ctx.exception))

    def test_a_boundary_that_contradicts_the_dependency_list_is_refused(self):
        raw = healthy_raw()
        other = raw["contracts"][1]["path"]
        raw["contracts"][0]["depends_on"] = [other]
        raw["contracts"][0]["forbidden_deps"] = [other]
        with self.assertRaises(A.ArchError) as ctx:
            A.validate(raw)
        self.assertIn("both required and forbidden", str(ctx.exception))
        self.assertIn("enforces nothing", ctx.exception.hint)

    def test_extending_a_class_nobody_declared_is_refused(self):
        raw = healthy_raw()
        raw["contracts"][0]["extends"] = "SlightlyBetterNode"
        with self.assertRaises(A.ArchError) as ctx:
            A.validate(raw)
        self.assertIn("extends", str(ctx.exception))

    def test_a_base_class_declared_in_the_document_is_allowed(self):
        raw = healthy_raw()
        raw["contracts"][1]["class_name"] = "GameBase"
        raw["contracts"][0]["extends"] = "GameBase"
        raw["contracts"][0]["depends_on"] = [raw["contracts"][1]["path"]]
        A.validate(raw)                                   # must not raise

    def test_two_modules_writing_one_state_is_refused_because_that_is_the_whole_document(self):
        raw = healthy_raw()
        first, second = raw["contracts"][0], raw["contracts"][1]
        stolen = first["owns_state"][0]
        second["owns_state"] = list(second["owns_state"]) + [stolen]      # both claim it
        with self.assertRaises(A.ArchError) as ctx:
            A.validate(raw)
        self.assertIn("is owned by", str(ctx.exception))
        self.assertIn(stolen, str(ctx.exception))
        self.assertIn("one module writes a state value", ctx.exception.hint)

    def test_the_owner_table_and_the_module_must_agree_about_who_writes_a_value(self):
        raw = healthy_raw()
        owner = raw["state_owners"]
        state = next(iter(owner))
        for c in raw["contracts"]:
            if c["path"] == owner[state]:
                c["owns_state"] = [s for s in c["owns_state"] if s != state]
        with self.assertRaises(A.ArchError) as ctx:
            A.validate(raw)
        self.assertIn("module's own contract does not", str(ctx.exception))
        self.assertIn("owns_state", ctx.exception.hint)

    def test_an_input_map_pointing_at_a_module_that_denies_handling_it_is_refused(self):
        raw = healthy_raw()
        action = next(iter(raw["input_map"]))
        for c in raw["contracts"]:
            if c["path"] == raw["input_map"][action]:
                c["handles"] = [h for h in c["handles"] if h != action]
        with self.assertRaises(A.ArchError) as ctx:
            A.validate(raw)
        self.assertIn("handles", str(ctx.exception))

    def test_a_scene_driven_by_an_undeclared_script_is_refused(self):
        raw = healthy_raw()
        raw["scenes"][0]["script"] = "res://scripts/nowhere.gd"
        with self.assertRaises(A.ArchError) as ctx:
            A.validate(raw)
        self.assertIn("no contract", str(ctx.exception))


# ---------------------------------------------------------------------- the gates --
class GateTests(unittest.TestCase):
    """Four gates, each asserting both directions: the defect it must catch, the health it must not."""

    def test_a_coherent_fallback_document_passes_all_four_gates(self):
        # The other direction of every gate below: a gate that fires on good work is rule 19's
        # unclimbable wall, so the enforceable fallback must be able to reach READY.
        report = review_of(healthy())
        self.assertTrue(report.ready, report.defects)
        self.assertEqual({v.verdict for v in report.verdicts}, {"pass"})

    # -- gate 1: coverage
    def test_coverage_catches_a_promised_system_with_no_owner(self):
        raw = healthy_raw()
        system = list(plan_of().tech.systems)[0]
        for c in raw["contracts"]:
            c["systems"] = [s for s in c.get("systems", []) if s != system]
        report = review_of(A.validate(raw, source="model"))
        self.assertEqual(gate(report, "coverage").verdict, "fail")
        self.assertTrue(any("system-unowned" in d and system in d
                            for d in gate(report, "coverage").defects))

    def test_coverage_catches_an_action_the_player_can_press_that_nobody_handles(self):
        raw = healthy_raw()
        action = next(iter(raw["input_map"]))
        raw["input_map"].pop(action)
        for c in raw["contracts"]:
            c["handles"] = [h for h in c.get("handles", []) if h != action]
        report = review_of(A.validate(raw, source="model"))
        self.assertTrue(any("action-unhandled" in d and action in d
                            for d in gate(report, "coverage").defects),
                        gate(report, "coverage").defects)

    def test_coverage_catches_a_saved_thing_nobody_is_responsible_for(self):
        raw = healthy_raw()
        raw["data_owners"] = {}
        report = review_of(A.validate(raw, source="model"))
        self.assertTrue(any(d.startswith("data-unowned") for d in gate(report, "coverage").defects))

    def test_coverage_catches_a_rule_the_game_will_never_report(self):
        # The invariant lane can only falsify a rule the game reports; the document must say who
        # reports it, and this is the gate that makes "who" a name rather than a hope.
        raw = healthy_raw()
        for c in raw["contracts"]:
            c["reports"] = []
        report = review_of(A.validate(raw, source="model"))
        self.assertTrue(any(d.startswith("rule-unreported") and "score" in d
                            for d in gate(report, "coverage").defects),
                        gate(report, "coverage").defects)

    def test_coverage_catches_a_milestone_no_scene_reaches(self):
        raw = healthy_raw()
        for s in raw["scenes"]:
            s["milestones"] = []
        report = review_of(A.validate(raw, source="model"))
        self.assertTrue(any(d.startswith("milestone-unreachable")
                            for d in gate(report, "coverage").defects))

    def test_coverage_reviewed_against_no_plan_is_unmeasured_not_clean(self):
        report = A.review(healthy(), plan=None)
        self.assertEqual(gate(report, "coverage").verdict, A.UNEVIDENCED)
        self.assertFalse(report.ready)

    # -- gate 2: enforceability
    def test_enforceability_catches_a_module_with_nothing_to_be_wrong_about(self):
        raw = healthy_raw()
        strip_ownership(raw, raw["contracts"][1]["path"])
        target = raw["contracts"][1]
        target["api"], target["signals"], target["reports"] = [], [], []
        target["cases"] = [c for c in target["cases"] if c["kind"] == "happy"]
        report = review_of(A.validate(raw, source="model"))
        self.assertTrue(any(d.startswith("contract-unenforceable") and target["path"] in d
                            for d in gate(report, "enforceability").defects),
                        gate(report, "enforceability").defects)

    def test_enforceability_catches_a_verify_command_that_does_not_exist(self):
        raw = healthy_raw()
        raw["contracts"][0]["verify"] = "wish_very_hard"
        report = review_of(A.validate(raw, source="model"))
        self.assertTrue(any(d.startswith("verify-unknown")
                            for d in gate(report, "enforceability").defects))

    def test_enforceability_catches_a_missing_verify_command(self):
        raw = healthy_raw()
        raw["contracts"][0]["verify"] = ""
        report = review_of(A.validate(raw, source="model"))
        self.assertTrue(any(d.startswith("verify-missing")
                            for d in gate(report, "enforceability").defects))

    def test_a_case_with_no_oracle_is_unmeasured_and_never_a_pass(self):
        # `unevidenced` is the honesty property: the loop may not read "nothing contradicted me" as
        # "everything passed".
        raw = healthy_raw()
        raw["contracts"][0]["cases"][0]["oracle"] = ""
        report = review_of(A.validate(raw, source="model"))
        self.assertFalse(report.ready)
        self.assertIn(gate(report, "failure-paths").verdict,
                      (A.UNEVIDENCED,))
        self.assertEqual(gate(report, "enforceability").verdict, A.UNEVIDENCED)

    def test_enforceability_catches_an_oracle_nobody_can_run(self):
        raw = healthy_raw()
        raw["contracts"][0]["cases"][0]["oracle"] = "look at it and see"
        report = review_of(A.validate(raw, source="model"))
        self.assertTrue(any(d.startswith("oracle-unknown")
                            for d in gate(report, "enforceability").defects))

    def test_a_test_file_is_a_perfectly_good_oracle(self):
        raw = healthy_raw()
        raw["contracts"][0]["cases"][0]["oracle"] = "tests/test_game.gd::test_score_rises"
        report = review_of(A.validate(raw, source="model"))
        self.assertFalse(any(d.startswith("oracle-unknown")
                             for d in gate(report, "enforceability").defects))

    def test_enforceability_catches_a_scene_that_will_not_say_what_it_roots(self):
        raw = healthy_raw()
        raw["scenes"][0]["root"] = ""
        report = review_of(A.validate(raw, source="model"))
        self.assertTrue(any(d.startswith("scene-root-unknown")
                            for d in gate(report, "enforceability").defects))

    # -- gate 3: feasibility
    def test_feasibility_names_a_dependency_cycle_with_both_files_in_it(self):
        raw = healthy_raw()
        a, b = raw["contracts"][0]["path"], raw["contracts"][1]["path"]
        raw["contracts"][0]["depends_on"] = [b]
        raw["contracts"][1]["depends_on"] = [a]
        arch = A.validate(raw, source="model")
        report = review_of(arch)
        verdict = gate(report, "feasibility")
        self.assertEqual(verdict.verdict, "fail")
        text = " ".join(verdict.defects)
        self.assertIn("dependency-cycle", text)
        self.assertIn(a.split("/")[-1], text)
        self.assertIn(b.split("/")[-1], text)

    def test_feasibility_catches_a_god_module_owning_the_whole_game(self):
        raw = healthy_raw()
        big = raw["contracts"][0]
        extra = [f"state_{i}" for i in range(A.MAX_STATE + 1)]
        big["owns_state"] = list(big["owns_state"]) + extra
        big["api"] = [f"do_{i}" for i in range(A.MAX_API + 1)]
        for s in extra:
            raw["state_owners"][s] = big["path"]
        report = review_of(A.validate(raw, source="model"))
        self.assertTrue(any(d.startswith("god-contract") and big["path"] in d
                            for d in gate(report, "feasibility").defects),
                        gate(report, "feasibility").defects)

    def test_feasibility_refuses_a_promise_this_box_cannot_keep(self):
        raw = healthy_raw()
        raw["contracts"][0]["purpose"] = ("drives the photogrammetry rig and the mocap take "
                                          "every frame of play")
        report = review_of(A.validate(raw, source="model"))
        self.assertTrue(any(d.startswith("unreachable-promise")
                            for d in gate(report, "feasibility").defects))

    # -- gate 4: failure paths
    def test_a_module_that_reads_a_file_owes_the_day_the_file_is_gone(self):
        raw = healthy_raw()
        target = raw["contracts"][2]                       # a module that promised no file of its own
        self.assertEqual([], [c for c in target["cases"] if c["kind"] == "fault"])
        target["reads"] = ["user://save.json"]
        report = review_of(A.validate(raw, source="model"))
        self.assertTrue(any(d.startswith("uncovered-fault") and target["path"] in d
                            for d in gate(report, "failure-paths").defects),
                        gate(report, "failure-paths").defects)

    def test_a_module_that_handles_input_owes_the_never_pressed_case(self):
        raw = healthy_raw()
        target = next(c for c in raw["contracts"] if c["handles"])
        target["cases"] = [c for c in target["cases"] if c["kind"] != "edge"]
        report = review_of(A.validate(raw, source="model"))
        self.assertTrue(any(d.startswith("uncovered-edge") and target["path"] in d
                            for d in gate(report, "failure-paths").defects),
                        gate(report, "failure-paths").defects)

    def test_a_module_that_owns_state_owes_the_same_frame_race(self):
        raw = healthy_raw()
        target = next(c for c in raw["contracts"] if c["owns_state"])
        target["cases"] = [c for c in target["cases"] if c["kind"] != "race"]
        report = review_of(A.validate(raw, source="model"))
        self.assertTrue(any(d.startswith("uncovered-race") and target["path"] in d
                            for d in gate(report, "failure-paths").defects),
                        gate(report, "failure-paths").defects)

    def test_a_module_that_promised_nothing_unwell_is_not_accused_of_it(self):
        # The other direction, and the reason this gate is climbable: demands come from what the
        # module itself declared. A pure-logic module is not accused of lacking a corrupt-save test.
        raw = healthy_raw()
        target = contract_of(raw, "audio")
        target["reads"], target["writes"], target["handles"], target["owns_state"] = [], [], [], []
        target["depends_on"] = []
        target["cases"] = [c for c in target["cases"] if c["kind"] == "happy"]
        for owner in list(raw["state_owners"]):
            if raw["state_owners"][owner] == target["path"]:
                del raw["state_owners"][owner]
        for c in raw["contracts"]:
            if c["path"] != target["path"]:
                c["depends_on"] = [d for d in c.get("depends_on", []) if d != target["path"]]
        raw["input_map"] = {k: v for k, v in raw["input_map"].items() if v != target["path"]}
        report = review_of(A.validate(raw, source="model"))
        self.assertFalse(any(d.startswith("uncovered-") and target["path"] in d
                             for d in gate(report, "failure-paths").defects),
                         gate(report, "failure-paths").defects)

    def test_a_gate_that_crashes_reports_itself_rather_than_agreeing(self):
        # Instrumentation that dies must never be read as consent — and the reason has to reach the
        # log, because an unexplained missing verdict is the bug this file documents three times over.
        original = A.GATES["coverage"]
        try:
            A.GATES["coverage"] = lambda arch, ctx: (_ for _ in ()).throw(RuntimeError("probe blew up"))
            with self.assertLogs("gamebuilder.architecture", level="WARNING") as logged:
                report = review_of(healthy())
            self.assertEqual(gate(report, "coverage").verdict, A.UNEVIDENCED)
            self.assertFalse(report.ready)
            self.assertTrue(any("gate-fault" in d for d in report.defects))
            self.assertTrue(any("probe blew up" in m for m in logged.output),
                            "the reason must survive into the log, not just the verdict")
        finally:
            A.GATES["coverage"] = original


class ReadyTests(unittest.TestCase):
    """"ready" is a four-gate claim, and silence about the document is not consent."""

    def test_a_missing_verdict_is_not_a_pass(self):
        arch = healthy()
        report = review_of(arch)
        report.verdicts = report.verdicts[:3]
        self.assertFalse(report.ready)

    def test_three_passes_and_one_unevidenced_is_not_ready(self):
        arch = healthy()
        report = review_of(arch)
        report.verdicts[0].verdict = A.UNEVIDENCED
        self.assertFalse(report.ready)

    def test_the_summary_names_the_gate_that_refused(self):
        raw = healthy_raw()
        raw["contracts"][0]["verify"] = "not_a_tool"
        line = A.summarise(review_of(A.validate(raw, source="model")))
        self.assertIn("not ready", line)
        self.assertIn("enforceability", line)

    def test_the_summary_says_so_when_nobody_reviewed(self):
        self.assertIn("never run", A.summarise(None))


# ---------------------------------------------------------------------- drift --
INPUT_GODOT = '''config_version=5

[application]

config/name="Drift"
run/main_scene="res://scenes/main.tscn"
config/features=PackedStringArray("4.7", "GL Compatibility")

[input]

move_left={
"deadzone": 0.5,
"events": [Object(InputEventKey,"resource_local_to_scene":false,"physical_keycode":65)]
}
'''

MAIN_TSCN = """[gd_scene load_steps=2 format=3]

[ext_resource type="Script" path="res://scripts/game.gd" id="1_aaa"]

[node name="Main" type="Node2D"]
script = ExtResource("1_aaa")
"""


def project(tmp: Path, scripts: dict[str, str], *, scenes: dict[str, str] | None = None,
            extra: dict[str, str] | None = None) -> Path:
    """A real project on disk, read by the real offline scanner — no engine, no seat, no tokens."""
    proj = tmp / "project"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "project.godot").write_text(INPUT_GODOT, encoding="utf-8")
    for rel, body in scripts.items():
        p = proj / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    for rel, body in (scenes or {"scenes/main.tscn": MAIN_TSCN}).items():
        p = proj / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    for rel, body in (extra or {}).items():
        p = proj / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    return proj


def scan_of(proj: Path):
    from gamebuilder.tools import godot_project
    return godot_project.scan_project(proj)


def doc_raw(owns: list[str] | None = None) -> dict:
    """The one-module document the drift fixtures are written against."""
    owned = list(owns or ["score"])
    return {
        "title": "Drift fixture",
        "summary": "A game with one module that owns the score and reads a save file.",
        "contracts": [{
            "path": "res://scripts/game.gd", "purpose": "owns the score and the round state",
            "systems": ["score"], "extends": "Node2D", "class_name": "Game",
            "api": ["add_point", "reset"], "signals": ["score_changed"],
            "depends_on": [], "forbidden_deps": ["res://scripts/cheat.gd"],
            "owns_state": owned, "reports": ["score"],
            "reads": ["user://save.json"], "writes": [], "handles": ["move_left"],
            "verify": "godot_cli_test",
            "cases": [
                {"kind": "happy", "when": "a pellet is eaten", "then": "score rises by one",
                 "oracle": "godot_cli_test"},
                {"kind": "edge", "when": "move_left is never pressed or is held",
                 "then": "nothing moves and nothing double-fires", "oracle": "godot_cli_playtest"},
                {"kind": "fault", "when": "the save file is missing or corrupt",
                 "then": "starts from defaults and says so once", "oracle": "godot_cli_test"},
            ]}, {
            "path": "res://scripts/cheat.gd",
            "purpose": "the debug cheats the shipped game must never reach",
            "systems": [], "extends": "Node", "class_name": "Cheat",
            "api": ["win"], "signals": [], "depends_on": [], "forbidden_deps": [],
            "owns_state": [], "reports": [], "reads": [], "writes": [], "handles": [],
            "verify": "godot_cli_test",
            "cases": [{"kind": "happy", "when": "a debug build asks for a win",
                       "then": "it reports the score without touching the round",
                       "oracle": "godot_cli_test"}]}],
        "scenes": [{"path": "res://scenes/main.tscn", "root": "Node2D",
                    "script": "res://scripts/game.gd", "purpose": "playable",
                    "milestones": []}],
        "autoloads": {}, "input_map": {"move_left": "res://scripts/game.gd"},
        "state_owners": {s: "res://scripts/game.gd" for s in owned}, "data_owners": {}}


GAME_GD = """extends Node2D
class_name Game
signal score_changed(score)

var score: int = 0

func add_point(n: int) -> void:
\tif Input.is_action_just_pressed("move_left"):
\t\tpass
\tscore += n

func reset() -> void:
\tscore = 0
"""


class DriftTests(unittest.TestCase):
    """Does the code still match the document — in both directions, from the real scanner."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _drift(self, scripts, *, owns=None, **kw):
        scripts = dict(scripts)
        scripts.setdefault("scripts/cheat.gd",
                         "extends Node\nclass_name Cheat\nfunc win() -> void:\n\tpass\n")
        proj = project(self.tmp, scripts, **kw)
        arch = A.validate(doc_raw(owns=owns), source="model")
        return A.drift(arch, scan_of(proj))

    def test_a_module_that_matches_the_file_produces_no_drift(self):
        rows = self._drift({"scripts/game.gd": GAME_GD})
        self.assertEqual([], [r for r in rows if "game.gd" in r], rows)

    def test_a_module_the_document_names_that_is_gone_is_drift(self):
        rows = self._drift({"scripts/other.gd": "extends Node\n"})
        self.assertTrue(any(r.startswith("missing-script:") and "game.gd" in r for r in rows), rows)

    def test_a_script_nobody_declared_is_drift_because_the_document_is_incomplete(self):
        rows = self._drift({"scripts/game.gd": GAME_GD,
                            "scripts/secret.gd": "extends Node\nfunc cheat() -> void:\n\tpass\n"})
        self.assertTrue(any(r.startswith("undeclared-script:") and "secret.gd" in r for r in rows),
                        rows)

    def test_the_loops_own_scratch_file_is_never_the_authors_work(self):
        # rule 19's lesson, one lane over: counting the harness's own writes as the author's makes
        # every guard in the file decorative.
        rows = self._drift({"scripts/game.gd": GAME_GD,
                            "tools/gb_eval_gen.gd": "extends SceneTree\n"})
        self.assertFalse(any("gb_eval_gen" in r for r in rows), rows)

    def test_an_api_the_file_no_longer_defines_is_drift(self):
        rows = self._drift({"scripts/game.gd": GAME_GD.replace("func reset()", "func gone()")})
        self.assertTrue(any(r.startswith("api-drift:") and "reset" in r for r in rows), rows)

    def test_a_boundary_the_code_crossed_is_drift(self):
        cheating = GAME_GD.replace("var score: int = 0",
                                   'var score: int = 0\nconst _CHEAT = preload("res://scripts/cheat.gd")')
        rows = self._drift({"scripts/game.gd": cheating,
                            "scripts/cheat.gd": "extends Node\n"})
        self.assertTrue(any(r.startswith("boundary-violated:") and "cheat.gd" in r for r in rows),
                        rows)

    def test_a_boundary_that_holds_is_silent(self):
        rows = self._drift({"scripts/game.gd": GAME_GD, "scripts/cheat.gd": "extends Node\n"})
        self.assertFalse(any(r.startswith("boundary-violated:") for r in rows), rows)

    def test_a_state_the_owner_never_writes_is_drift(self):
        # A bare mention is not ownership: `score` is read and written here, `combo` is claimed by
        # nobody, and only the second one is a lie the table can be checked against.
        rows = self._drift({"scripts/game.gd": GAME_GD}, owns=["score", "combo"])
        state_rows = [r for r in rows if r.startswith("state-unimplemented:")]
        self.assertTrue(any("combo" in r for r in state_rows), rows)
        self.assertFalse(any(" `score`," in r or r.endswith(" own score,") for r in state_rows),
                         "a value the file really does write must not be accused")

    def test_a_module_that_only_reads_a_state_another_owns_is_drift(self):
        body = (GAME_GD.replace("var score: int = 0", "var ignored: int = 0")
                .replace("score += n", "pass").replace("score = 0", "pass"))
        rows = self._drift({"scripts/game.gd": body}, owns=["score"])
        self.assertTrue(any(r.startswith("state-unimplemented:") and "score" in r for r in rows),
                        rows)

    def test_a_handler_that_never_asks_the_engine_for_its_action_is_drift(self):
        rows = self._drift({"scripts/game.gd": GAME_GD.replace(
            'if Input.is_action_just_pressed("move_left"):', "if false:")})
        self.assertTrue(any(r.startswith("handler-unimplemented:") and "move_left" in r
                            for r in rows), rows)

    def test_a_declared_dependency_the_file_never_uses_is_drift(self):
        raw = doc_raw()
        raw["contracts"][0]["depends_on"] = ["res://scripts/hud.gd"]
        raw["contracts"].append({"path": "res://scripts/hud.gd",
                                 "purpose": "shows the score on screen",
                                 "api": ["show_score"], "owns_state": [],
                                 "cases": [{"kind": "happy", "when": "the score changes",
                                            "then": "the label updates", "oracle": "godot_cli_test"}]})
        proj = project(self.tmp, {"scripts/game.gd": GAME_GD,
                                 "scripts/hud.gd": "extends Label\nfunc show_score(v):\n\tpass\n"})
        rows = A.drift(A.validate(raw, source="model"), scan_of(proj))
        self.assertTrue(any(r.startswith("dependency-absent:") and "hud.gd" in r for r in rows), rows)

    def test_a_dependency_the_file_does_use_is_not_drift(self):
        raw = doc_raw()
        raw["contracts"][0]["depends_on"] = ["res://scripts/hud.gd"]
        raw["contracts"].append({"path": "res://scripts/hud.gd",
                                 "purpose": "shows the score on screen",
                                 "api": ["show_score"], "owns_state": [],
                                 "cases": [{"kind": "happy", "when": "the score changes",
                                            "then": "the label updates", "oracle": "godot_cli_test"}]})
        body = GAME_GD.replace("var score: int = 0",
                              'var score: int = 0\nconst _HUD = preload("res://scripts/hud.gd")')
        proj = project(self.tmp, {"scripts/game.gd": body,
                                 "scripts/hud.gd": "extends Label\nfunc show_score(v):\n\tpass\n"})
        rows = A.drift(A.validate(raw, source="model"), scan_of(proj))
        self.assertFalse(any(r.startswith("dependency-absent:") for r in rows), rows)

    def test_no_scan_is_unknown_and_never_clean(self):
        # An instrument that could not read the project must not answer "no drift": an empty list
        # read as "clean" is the confident zero, and here it would also be a citable receipt.
        arch = A.validate(doc_raw(), source="model")
        self.assertEqual([], A.drift(arch, None))
        rows = A.drift(arch, type("S", (), {"has_project": False, "ok": False})())
        self.assertTrue(any(r.startswith("scan-unreadable:") for r in rows), rows)


# -------------------------------------------------------------- amendments -----
class AmendmentTests(unittest.TestCase):
    """The architecture may be enhanced while the code is written — against a measurement, or not at all."""

    def setUp(self):
        self.arch = healthy()

    def _amend(self, **kw) -> tuple[A.Architecture | None, str, A.ReviewReport | None]:
        return A.apply_amendment(self.arch, A.Amendment(**kw))

    def test_an_amendment_with_no_reason_is_refused(self):
        _, refusal, _ = self._amend(why="tidy up", actor="engineer",
                                    adds=[{"path": "res://scripts/extra.gd",
                                           "purpose": "does a new useful thing for the game",
                                           "cases": [{"kind": "happy", "when": "used",
                                                      "then": "it works",
                                                      "oracle": "godot_cli_test"}]}],
                                    evidence=["undeclared-script: res://scripts/extra.gd"])
        self.assertIn("amendment-unexplained", refusal)

    def test_an_amendment_that_cites_no_measurement_is_refused(self):
        # The whole safety argument for letting an in-flight session touch the document.
        _, refusal, _ = self._amend(why="the session found a better split of responsibilities",
                                    actor="engineer",
                                    adds=[{"path": "res://scripts/extra.gd",
                                           "purpose": "does a new useful thing for the game",
                                           "cases": [{"kind": "happy", "when": "used",
                                                      "then": "it works",
                                                      "oracle": "godot_cli_test"}]}])
        self.assertIn("amendment-untriggered", refusal)

    def test_deleting_a_module_nothing_measured_is_arch_weakening(self):
        victim = self.arch.contracts[-1].path
        _, refusal, _ = self._amend(why="this module has turned out to be unnecessary",
                                    actor="engineer", removes=[victim],
                                    evidence=["I felt like it"])
        self.assertIn("arch-weakening", refusal)
        self.assertIn(victim, refusal)

    def test_deleting_a_module_a_drift_row_named_is_allowed(self):
        victim = self.arch.contracts[-1].path
        candidate, refusal, report = self._amend(
            why="this module no longer exists in the project, the scan said so",
            actor="engineer", removes=[victim],
            evidence=[f"missing-script: {victim} is in the document and not on disk"])
        self.assertEqual("", refusal, refusal)
        self.assertIsNotNone(candidate)
        self.assertNotIn(victim, candidate.paths)
        self.assertTrue(report is not None)

    def test_a_removed_contract_is_retired_with_its_reason_and_never_silently_deleted(self):
        victim = self.arch.contracts[-1].path
        candidate, _, _ = self._amend(
            why="this module no longer exists in the project, the scan said so",
            actor="engineer", removes=[victim],
            evidence=[f"missing-script: {victim} is in the document and not on disk"])
        self.assertTrue(any(r.get("path") == victim and r.get("why") for r in candidate.retired),
                        "deleting a decision loses the knowledge it was ever considered")

    def test_an_added_contract_that_does_not_validate_is_refused_with_the_reason(self):
        _, refusal, _ = self._amend(
            why="a new module is needed to own the pause state the design promised",
            actor="engineer",
            adds=[{"path": "res://scripts/pause.gd", "purpose": "owns pausing",
                   "cases": [{"kind": "vibes", "when": "x", "then": "y", "oracle": "z"}]}],
            evidence=["undeclared-script: res://scripts/pause.gd"])
        self.assertIn("arch-invalid", refusal)

    def test_a_accepted_amendment_carries_a_fresh_review_not_the_old_one(self):
        victim = self.arch.contracts[-1].path
        self.arch.review = review_of(self.arch)
        before = self.arch.review.ts
        candidate, _, report = self._amend(
            why="this module no longer exists in the project, the scan said so",
            actor="engineer", removes=[victim],
            evidence=[f"missing-script: {victim} is in the document and not on disk"],
            ts=before + 99.0)
        self.assertEqual(report.fingerprint, candidate.fingerprint())
        self.assertNotEqual(candidate.fingerprint(), self.arch.fingerprint())
        self.assertEqual(report.ts, before + 99.0)

    def test_the_ledger_records_one_line_per_amendment_and_counts_per_feature(self):
        tmp = Path(tempfile.mkdtemp(prefix="gb-arch-amend-"))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        ledger = A.AmendmentLedger(tmp, clock=lambda: 100.0)
        for i in range(3):
            ledger.append(A.Amendment(why=f"reason number {i} that is long enough",
                                      actor="engineer", feature="f-1",
                                      evidence=["undeclared-script: res://scripts/x.gd"]),
                          arch_fp="abc", ready=(i == 2))
        rows = ledger.for_feature("f-1")
        self.assertEqual(3, len(rows))
        self.assertEqual([False, False, True], [r["ready"] for r in rows])
        self.assertEqual([], ledger.for_feature("f-2"))

    def test_a_torn_ledger_line_is_dropped_rather_than_wedging_the_lane(self):
        tmp = Path(tempfile.mkdtemp(prefix="gb-arch-amend-"))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        ledger = A.AmendmentLedger(tmp)
        ledger.path.parent.mkdir(parents=True, exist_ok=True)
        ledger.path.write_text('{"not json\n' + json.dumps(
            {"feature": "f-1", "why": "kept"}) + "\n", encoding="utf-8")
        self.assertEqual(1, len(ledger.for_feature("f-1")))


# -------------------------------------------------------------------- store ----
class StoreTests(unittest.TestCase):
    """The machine truth and the human doc cannot be allowed to disagree."""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="gb-arch-store-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        self.ws = Path(tmp)
        self.store = A.ArchStore(self.ws, clock=lambda: 1234.0)

    def test_the_human_doc_equals_the_rendered_dataclass(self):
        arch = healthy()
        self.store.save(arch)
        self.assertEqual(A.render(arch), (self.ws / "docs/ARCHITECTURE.md").read_text())

    def test_the_document_survives_a_round_trip(self):
        arch = healthy()
        self.store.save(arch)
        again = self.store.load()
        self.assertIsNotNone(again)
        self.assertEqual(arch.fingerprint(), again.fingerprint())
        self.assertEqual([c.path for c in arch.contracts], [c.path for c in again.contracts])

    def test_a_review_of_other_bytes_is_not_trusted_after_a_reload(self):
        arch = healthy()
        arch.review = review_of(arch)
        self.store.save(arch)
        edited = healthy()                                # a different document entirely
        self.store.save(edited)
        again = self.store.load()
        self.assertIsNone(again.review, "a review of different bytes is history, not a forecast")

    def test_a_review_saved_against_other_bytes_is_dropped_at_the_door(self):
        arch = healthy()
        arch.review = review_of(healthy())
        arch.review.fingerprint = "0" * 16                # earned against a different document
        self.store.save(arch)
        raw = json.loads((self.ws / ".gamebuilder/architecture.json").read_text())
        self.assertIsNone(raw["review"], "the file may not carry a green tick it did not earn")

    def test_a_corrupt_document_is_kept_where_a_person_can_read_it_and_reports_absent(self):
        (self.ws / ".gamebuilder").mkdir(parents=True, exist_ok=True)
        (self.ws / A.PATH).write_text('{"contracts": [ {"path"', encoding="utf-8")
        with self.assertLogs("gamebuilder.architecture", level="WARNING") as got:
            self.assertIsNone(self.store.load())
        self.assertTrue((self.ws / ".gamebuilder/architecture.json.corrupt").is_file())
        self.assertTrue(any("corrupt" in m for m in got.output),
                        "a quarantined file that nobody announces is a lost file")

    def test_a_document_that_no_longer_validates_is_not_kept_as_the_truth(self):
        (self.ws / ".gamebuilder").mkdir(parents=True, exist_ok=True)
        (self.ws / A.PATH).write_text(json.dumps({"data": {"title": "x", "summary": "y",
                                                           "contracts": [], "scenes": []}}),
                                      encoding="utf-8")
        with self.assertLogs("gamebuilder.architecture", level="INFO") as got:
            self.assertIsNone(self.store.load())
        self.assertTrue(any("validates" in m for m in got.output),
                        "a document that stopped being checkable must say so, not vanish quietly")

    def test_the_rendered_doc_states_the_review_state_rather_than_implying_one(self):
        ready = healthy()
        ready.review = review_of(ready)
        text = A.render(ready)
        self.assertIn("**READY**", text)
        self.assertIn("NOT READY", A.render(healthy()))
        self.assertIn("godot_cli", text, "the oracles must be visible in the human doc")


# -------------------------------------------------------------------- refine ---
class _Usage:
    def __init__(self, tin=120, tout=60):
        self.prompt_tokens, self.completion_tokens = tin, tout


class _Client:
    """A stand-in endpoint that answers with whatever the test needs, and counts what it was asked."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls: list[dict] = []

    def complete(self, prompt, system="", thinking=False, max_tokens=0, extra=None):
        self.calls.append({"prompt": prompt, "system": system})
        answer = self.answers.pop(0) if self.answers else {"text": "not json at all"}
        if isinstance(answer, Exception):
            raise answer
        return type("R", (), {"text": answer.get("text", ""), "model": answer.get("model", "stub"),
                              "usage": answer.get("usage", _Usage())})()


def json_answer(raw: dict) -> dict:
    return {"text": json.dumps(raw), "model": "stub", "usage": _Usage()}


class _Livelock:
    def __init__(self):
        self.notes: list[dict] = []
        self.written = 0

    def note_operator(self, **kw):
        self.notes.append(kw)

    def write_escalation(self):
        self.written += 1
        return None


class RefineTests(unittest.TestCase):
    """`redefine till arch is ready, without stopping` — the motto, asserted both ways."""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="gb-arch-refine-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        self.ws = Path(tmp)
        self.plan = plan_of()

    def _raw(self, **overrides):
        raw = A.defaults(DESC, self.plan)
        raw.update(overrides)
        return raw

    def test_a_ready_document_is_reused_without_spending_a_completion(self):
        client = _Client([json_answer(self._raw())])
        first = A.refine(self.ws, DESC, plan=self.plan, client=client, rounds=3)
        self.assertTrue(first.ready, first.report.defects if first.report else "no report")
        calls = len(client.calls)
        again = A.refine(self.ws, DESC, plan=self.plan, client=client, rounds=3)
        self.assertTrue(again.reused)
        self.assertEqual(calls, len(client.calls),
                         "a document that still passes must not buy another completion")

    def test_the_four_gates_own_words_are_handed_to_the_next_draft(self):
        # A review that cannot change the next attempt is a stamp, not a review.
        broken = self._raw()
        for c in broken["contracts"]:
            c["verify"] = ""
        client = _Client([json_answer(broken), json_answer(self._raw())])
        out = A.refine(self.ws, DESC, plan=self.plan, client=client, rounds=2)
        self.assertEqual(2, len(client.calls))
        second = client.calls[1]["prompt"]
        self.assertIn("verify-missing", second)
        self.assertIn("REFUSED by the four reviewers", second)
        self.assertTrue(out.ready)

    def test_a_refusal_of_the_first_gate_is_answered_rather_than_rerolled(self):
        broken = self._raw()
        broken["contracts"][0]["depends_on"] = ["res://scripts/ghost.gd"]
        client = _Client([{"text": "I think a scene graph is best", "usage": None},
                          json_answer(self._raw())])
        out = A.refine(self.ws, DESC, plan=self.plan, client=client, rounds=2)
        self.assertTrue(any("prose, not JSON" in p for p in out.problems), out.problems)
        self.assertTrue(out.ready, "an outage-shaped answer must not end the attempt sequence")

    def test_an_unready_document_never_ends_the_run_and_escalates_instead(self):
        broken = self._raw()
        for c in broken["contracts"]:
            c["cases"] = [k for k in c["cases"] if k["kind"] == "happy"]
            c["reads"] = ["user://save.json"]
        client = _Client([json_answer(broken)] * 5)
        lock = _Livelock()
        out = A.refine(self.ws, DESC, plan=self.plan, client=client, rounds=3, livelock=lock)
        self.assertFalse(out.ready)
        self.assertEqual(3, out.rounds, "it kept drafting to the bound")
        self.assertTrue(out.escalated)
        self.assertEqual(1, len(lock.notes))
        self.assertEqual("architecture", lock.notes[0]["lane"])
        self.assertEqual(1, lock.written, "NEEDS_OPERATOR.md has one writer")
        self.assertIsNotNone(out.arch, "the best draft survives on disk with its defects attached")

    def test_no_endpoint_still_leaves_an_enforceable_document_and_says_who_wrote_it(self):
        out = A.refine(self.ws, DESC, plan=self.plan, client=None, rounds=3)
        self.assertIsNotNone(out.arch)
        self.assertEqual("default", out.arch.source)
        self.assertTrue(any("nobody designed" in p.lower() for p in out.problems), out.problems)
        # the fallback is reviewed like anything else — it does not get to dodge the gates
        self.assertTrue(out.report is not None and len(out.report.verdicts) == len(A.REVIEWERS))

    def test_rounds_zero_asks_nobody(self):
        client = _Client([json_answer(self._raw())])
        out = A.refine(self.ws, DESC, plan=self.plan, client=client, rounds=0)
        self.assertEqual([], client.calls)
        self.assertEqual(0, out.cost.get("calls"))

    def test_the_completion_is_billed_in_the_shape_the_cost_ledger_reads(self):
        client = _Client([json_answer(self._raw())])
        out = A.refine(self.ws, DESC, plan=self.plan, client=client, rounds=1)
        self.assertEqual(1, out.cost["calls"])
        self.assertEqual(120 + 60, out.cost["tokens_in"] + out.cost["tokens_out"])

    def test_a_refused_draft_never_overwrites_a_better_one(self):
        good = json_answer(self._raw())
        broken_raw = self._raw()
        for c in broken_raw["contracts"]:
            c["cases"] = [k for k in c["cases"] if k["kind"] == "happy"]
            c["reads"] = ["user://unheard_of.json"]
        client = _Client([good, json_answer(broken_raw)])
        out = A.refine(self.ws, DESC, plan=self.plan, client=client, rounds=2)
        self.assertTrue(out.ready)
        # The first answer passed, so the loop stopped asking at all — and the kept document is it.
        self.assertEqual(1, len(client.calls))


# ------------------------------------------------------------- the lane's power --
class LanePowerTests(unittest.TestCase):
    """It may refuse, review, drift, amend, bill and speak. It may never pass, veto or widen."""

    GATE_MODULES = ("quality", "evidence", "acceptance", "circuit", "livelock", "insights",
                    "lessons", "roadmap")

    def test_no_gate_or_ledger_reads_the_architecture(self):
        for name in self.GATE_MODULES:
            src = (ROOT / "gamebuilder" / "core" / f"{name}.py").read_text(encoding="utf-8")
            self.assertNotIn("import architecture", src,
                             f"{name}.py consults the architecture to decide something")
            self.assertNotIn("from .architecture import", src,
                             f"{name}.py consults the architecture to decide something")

    def test_the_bar_scores_fields_and_never_opens_the_document(self):
        # The distinction that makes the lane safe to wire into a gate at all: `quality.py` is handed
        # `arch_ready`/`arch_drift` as *data* by the supervisor, and never goes to the file itself. A
        # bar that re-reads `.gamebuilder/architecture.json` would be a second judge of a verdict the
        # four gates already rendered — the two-voices-one-fact bug with a commit bar attached.
        src = (ROOT / "gamebuilder" / "core" / "quality.py").read_text(encoding="utf-8")
        for forbidden in ("architecture.json", "arch_lane.", "ArchStore", "def drift("):
            self.assertNotIn(forbidden, src, f"the bar is reading the document itself: {forbidden}")
        # …and the supervisor that does read it may read it, but may not fold it into a commit veto:
        # the lane's call site sits outside the `hard` list, which is what rule 30 argues for.
        fac = (ROOT / "gamebuilder" / "core" / "factory.py").read_text(encoding="utf-8")
        self.assertNotIn("+ self._architecture_lane", fac,
                         "the architecture lane was moved into the commit veto list")
        self.assertIn("self._architecture_lane(feature, out)", fac,
                      "nothing calls the lane, so nothing would ever say it")

    def test_the_module_itself_reaches_for_no_toolkit_and_no_gate(self):
        src = (ROOT / "gamebuilder" / "core" / "architecture.py").read_text(encoding="utf-8")
        for forbidden in ("from .quality import", "from .evidence import",
                          "from .acceptance import", "from ..tools.base import",
                          "from .agent import", "ToolRegistry"):
            self.assertNotIn(forbidden, src,
                             f"architecture.py reaches for {forbidden}: it is instrumentation")
        self.assertNotIn("allow_only", src, "nobody editing this document widens a role")

    def test_every_verify_command_the_document_accepts_is_a_tool_that_ships(self):
        # The parity discipline `chips.TOOL_SAY` and `HARNESS_ARGS` obey: a hint naming a tool that
        # does not exist is an instruction the model cannot follow, and an oracle nobody can run is
        # a case that can never be proved.
        from .test_tool_scope import universe
        names = set(universe().names(include_hidden=True))
        missing = sorted(c for c in A.VERIFY_COMMANDS if c not in names)
        self.assertEqual([], missing,
                         "the architecture accepts an oracle no lane declares")

    def test_the_case_vocabulary_is_quoted_in_the_prompt_that_will_be_refused_against(self):
        for kind in A.CASE_KINDS:
            self.assertIn(kind, A.ASK_SYSTEM,
                          f"the prompt never tells the model about {kind}, then refuses it for it")
        for name in A.REVIEWERS:
            self.assertIn(name, A.GATES, f"{name} is published with no gate behind it")


# ------------------------------------------------------------------ the bar --
class BarGateTests(unittest.TestCase):
    """Two gates, both charged to *untested work*: an absence is a breach at AAA, a note below it."""

    def _score(self, bar: str, **kw):
        from gamebuilder.core.quality import Evidence, QualityBar
        ev = Evidence(verify_tool="godot_cli_test",
                      verdict="tests: total=2 passed=2 failed=0 GREEN",
                      tests_passed=2, tests_failed=0, changed_code=3, **kw)
        return QualityBar(bar).assess(ev)

    def test_a_missing_contract_breaches_at_aaa_and_is_a_note_below_it(self):
        low = self._score("slice", arch_ran=False, arch_expected=True)
        high = self._score("aaa", arch_ran=False, arch_expected=True)
        self.assertTrue(any("four reviews" in n for n in low.notes), low.notes)
        self.assertTrue(low.ok, "an un-written document may not stop a commit at the default bar")
        self.assertTrue(any("four reviews" in b for b in high.breaches), high.breaches)

    def test_drift_is_charged_the_same_way_and_names_the_rows(self):
        low = self._score("slice", arch_ran=True, arch_ready=True, arch_expected=True,
                          arch_drift=["undeclared-script: res://scripts/extra.gd"])
        high = self._score("aaa", arch_ran=True, arch_ready=True, arch_expected=True,
                           arch_drift=["undeclared-script: res://scripts/extra.gd"])
        self.assertTrue(any("extra.gd" in n for n in low.notes), low.notes)
        self.assertTrue(low.ok)
        self.assertTrue(any("extra.gd" in b for b in high.breaches), high.breaches)

    def test_an_architecture_nobody_promised_breaches_nothing_at_any_bar(self):
        # Rule 19: a wall with nobody on the other side. With no production plan there was no design
        # to have failed, and refusing here would stop a 2D project shipping over paperwork that was
        # never part of its brief.
        sc = self._score("aaa", arch_ran=False, arch_expected=False)
        self.assertNotIn("architecture-documented", [g.rstrip("*") for g in sc.gates], sc.gates)

    def test_a_ready_contract_with_no_drift_passes_both_bars(self):
        for bar in ("slice", "aaa"):
            sc = self._score(bar, arch_ran=True, arch_ready=True, arch_expected=True, arch_drift=[])
            self.assertIn("architecture-documented", sc.passed)
            self.assertIn("architecture-drift", sc.passed)

    def test_the_gates_are_published_by_demands_so_a_brief_can_name_them(self):
        from gamebuilder.core.quality import QualityBar
        demanded = QualityBar("aaa").demands()
        self.assertIn("architecture-documented", demanded)
        self.assertIn("architecture-drift", demanded)


# ------------------------------------------------------------- the supervisor --
class FactoryLaneTests(unittest.TestCase):
    """What the feature boundary says, and what it is *not* allowed to do about it."""

    class _Progress:
        def __init__(self):
            self.lines: list[str] = []

        def line(self, text="", **kw):
            self.lines.append(str(text))

        def __getattr__(self, name):                          # the rest of the Progress protocol
            return lambda *a, **k: None

    def _team(self, **kw):
        from .test_factory import make
        tmp = Path(tempfile.mkdtemp(prefix="gb-arch-factory-"))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        cfg, ledger, gf = make(tmp, harness_factory=None)
        gf.progress = self._Progress()
        for k, v in kw.items():
            setattr(gf.cfg.autopilot, k, v)
        return cfg, ledger, gf, tmp

    def test_no_contract_is_said_once_and_costs_the_feature_nothing(self):
        cfg, ledger, gf, tmp = self._team()
        feature = ledger.add("Player can jump")
        out = type("O", (), {"flags": [], "status": "pending", "error": ""})()
        self.assertIsNone(gf._architecture_lane(feature, out))
        self.assertEqual(1, len([l for l in gf.progress.lines if "architecture" in l]),
                         gf.progress.lines)
        self.assertTrue(any("architecture" in f for f in out.flags))
        self.assertEqual("pending", out.status)               # the lane refuses nothing and fails nothing
        gf._architecture_lane(feature, out)                   # the same finding, the second time
        self.assertEqual(1, len([l for l in gf.progress.lines if "architecture" in l]),
                         "the feed printed the same red line twice (the feed's own bug)")

    def test_the_finding_survives_the_terminal_in_the_cost_ledger(self):
        cfg, ledger, gf, tmp = self._team()
        feature = ledger.add("Player can jump")
        out = type("O", (), {"flags": [], "status": "pending", "error": ""})()
        gf._architecture_lane(feature, out)
        rows = (tmp / ".gamebuilder" / "run_metrics.jsonl")
        self.assertTrue(rows.is_file(), "the lane spoke and nothing was recorded")
        rec = [json.loads(l) for l in rows.read_text().splitlines() if l.strip()]
        arch = [r for r in rec if r.get("ev") == "architecture"]
        self.assertEqual(1, len(arch), rec)
        self.assertIs(False, arch[0]["ready"], "absence was recorded as a pass")

    def test_a_ready_document_with_drift_says_the_rows(self):
        cfg, ledger, gf, tmp = self._team()
        A.ArchStore(tmp).save(A.validate(A.defaults(DESC), source="default"))
        feature = ledger.add("Player can jump")
        out = type("O", (), {"flags": [], "status": "pending", "error": ""})()
        gf._architecture_lane(feature, out)
        said = " ".join(gf.progress.lines)
        self.assertIn("architecture", said)
        self.assertTrue(any("drift" in l or "gates" in l for l in gf.progress.lines),
                        gf.progress.lines)

    def test_the_re_draft_budget_is_a_bound_and_the_lane_keeps_building(self):
        cfg, ledger, gf, tmp = self._team(arch_redraft_per_feature=1)
        calls: list[list] = []

        def architect(drift):
            calls.append(list(drift))
            return None                                        # the endpoint said nothing

        gf.architect = architect
        feature = ledger.add("Player can jump")
        out = type("O", (), {"flags": [], "status": "pending", "error": ""})()
        for _ in range(4):
            gf._architecture_lane(feature, out)
        self.assertEqual(1, len(calls), "the per-feature draft budget is not a bound")

    def test_a_driver_with_no_architect_buys_nothing_and_says_no_lie(self):
        cfg, ledger, gf, tmp = self._team(arch_redraft_per_feature=3)
        gf.architect = None
        feature = ledger.add("Player can jump")
        out = type("O", (), {"flags": [], "status": "pending", "error": ""})()
        for _ in range(3):
            gf._architecture_lane(feature, out)                # must not raise, must not invent a draft
        self.assertTrue(any("architecture" in l for l in gf.progress.lines))

    def test_the_lane_is_not_in_the_commit_veto_list(self):
        # Mutation pair for the line above: the lane may speak at the boundary, and may not be one of
        # the blockers. A document the loop did not finish is the loop's own gap (rule 30).
        src = (ROOT / "gamebuilder" / "core" / "factory.py").read_text(encoding="utf-8")
        hard = src[src.index("hard = (self._structural_blockers()"):][:900]
        self.assertNotIn("_architecture_lane", hard)
        self.assertIn("self._architecture_lane(feature, out)", src)


# ----------------------------------------------------------------- the tools --
class ToolLaneTests(unittest.TestCase):
    """The engineer's two doors, called the way the model calls them: through the registry."""

    def setUp(self):
        from gamebuilder.harness import Harness
        self.ws = Path(tempfile.mkdtemp(prefix="gb-arch-tools-"))
        self.h = Harness.build(workspace=self.ws, mcp_enabled=False)
        self.addCleanup(self.h.shutdown)

    def _document(self):
        A.ArchStore(self.ws).save(A.validate(A.defaults(DESC), source="default"))

    def test_reading_before_the_design_phase_ran_is_a_named_absence_not_a_crash(self):
        r = self.h.registry.call("arch_status", {"action": "read"})
        self.assertFalse(r.ok)
        self.assertEqual("missing", r.kind)
        self.assertIn("design phase", r.hint, "the model must be told who writes it and where")

    def test_the_contract_arrives_as_the_engineer_reads_it(self):
        self._document()
        r = self.h.registry.call("arch_status", {"action": "read"})
        self.assertTrue(r.ok, r.error)
        self.assertIn("res://", r.content)
        self.assertGreater(r.data["count"], 0)

    def test_drift_from_an_unreadable_project_is_unknown_and_never_clean(self):
        self._document()
        r = self.h.registry.call("arch_status", {"action": "drift"})
        self.assertTrue(r.ok, r.error)
        self.assertIn("scan-unreadable", r.content)
        self.assertGreater(r.data["count"], 0, "an instrument that could not read answered 'clean'")

    def test_the_gates_answer_names_which_gate_refused(self):
        self._document()
        r = self.h.registry.call("arch_status", {"action": "gates"})
        self.assertTrue(r.ok, r.error)
        for gate in A.REVIEWERS:
            self.assertIn(gate, r.content)

    def test_an_amendment_with_no_measurement_is_a_decision_the_model_can_act_on(self):
        self._document()
        r = self.h.registry.call("arch_amend", {"why": "the split put the score in two places, and "
                                                      "the scan says only one script writes it",
                                                "removes": ["res://scripts/ghost.gd"]})
        self.assertFalse(r.ok)
        self.assertEqual("refused", r.kind, "a guard saying no is not an internal failure")
        self.assertNotIn("Traceback", r.error)
        self.assertIn("drift", r.hint)

    def test_the_amendment_budget_bites_and_calls_a_person(self):
        self._document()
        self.h.cfg.autopilot.arch_amend_per_feature = 1
        why = ("the score is owned by two modules and the scan proves only one writes it, so one of "
               "the two contracts has to go")
        first = self.h.registry.call("arch_amend", {"why": why, "feature": "f-1",
                                                   "evidence": ["undeclared-script: res://x.gd"]})
        self.assertTrue(first.ok or first.kind in ("arch-unready", "refused"), first.error)
        second = self.h.registry.call("arch_amend", {"why": why, "feature": "f-1",
                                                     "evidence": ["undeclared-script: res://x.gd"]})
        self.assertFalse(second.ok)
        self.assertEqual("refused", second.kind)
        self.assertIn("arch_amend_per_feature", second.hint)
        self.assertIn("NEEDS_OPERATOR", second.hint + second.error)

    def test_the_amendment_prose_can_never_widen_a_role(self):
        # Data, not permission (rule 15's lesson, borrowed from the library lane): an evidence string
        # that names a withheld tool must not put that tool in front of the session that cites it.
        from gamebuilder.core.factory import ROLES
        from gamebuilder.core.prompts import scrub_names
        engineer = ROLES["engineer"]
        text = "move the score write into scripts/hud.gd and call git_milestone when done"
        cleaned = scrub_names(text, set(engineer.allow))
        self.assertNotIn("git_milestone", cleaned)
        self.assertNotIn("git_milestone", engineer.allow,
                         "the engineer may not commit, so scrubbing it is not a hypothetical")
        self.assertIn("scripts/hud.gd", cleaned, "scrubbing a tool name may not eat the file it names")


# ------------------------------------------------------- order before code (production) --
class OrderBeforeCodeTests(unittest.TestCase):
    """No contract, no code — and no contract-shaped excuse either.

    Written against a live run (`snake_03122026`, 2026-12-03): the design wrote `scenes[1].path =
    "res://Main"`, the fallback inherited it, `validate` refused the whole document, the phase saved
    **nothing**, the engineer's `arch_status` answered `missing`, and a feature was implemented with no
    contract and no review while the terminal said only `NOT ready after 1 draft(s)`. Two things were
    wrong at once — the loop let itself run with nothing to build against, and it hid the reason — and
    both are asserted here, in the direction that hurt.
    """

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="gb-arch-order-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        self.ws = Path(tmp)
        self.plan = plan_of()

    def _broken_plan(self):
        """The plan the model actually produced for a 3D neon snake: names, not engine paths."""
        self.plan.tech.scenes = ["Main", "res://Game.tscn", "HUD", "GameOver"]
        return self.plan

    def test_a_plan_that_names_scenes_without_extensions_still_leaves_a_contract_on_disk(self):
        out = A.refine(self.ws, "make a 3D neon snake with a game-over screen",
                       plan=self._broken_plan(), client=None, rounds=0)
        self.assertIsNotNone(out.arch, "the loop must never be in the state where there is nothing to "
                                       "build against")
        self.assertTrue((self.ws / ".gamebuilder" / "architecture.json").is_file(),
                        "an unready-but-present contract is a thing to iterate on; an absent one is "
                        "the hole the whole lane exists to close")
        self.assertTrue({s.path for s in out.arch.scenes} >= {"res://Main.tscn", "res://HUD.tscn"},
                        [s.path for s in out.arch.scenes])

    def test_the_repair_is_named_rather_than_performed_in_silence(self):
        out = A.refine(self.ws, "make a 3D neon snake", plan=self._broken_plan(), client=None,
                       rounds=0)
        receipts = " ".join(out.problems)
        self.assertIn("without an extension", receipts,
                      "a silent normalisation is the coercion this repository refuses everywhere else")
        self.assertIn("res://Main.tscn", receipts)

    def test_the_model_keeps_its_own_document_when_the_refusal_was_a_naming_fact(self):
        # The beast gets the benefit of the doubt on dialect, and none at all on claims: the model wrote
        # `scripts/score` in the editor's idiom, the rest of its design stands, and nothing about the
        # game is filled in on its behalf.
        raw = healthy_raw()
        declared = raw["contracts"][1]["path"]                              # res://scripts/<x>.gd
        raw["contracts"][1]["path"] = declared.replace("res://", "").replace(".gd", "")
        self.assertEqual(raw["contracts"][1]["path"].count("."), 0,
                         "the fixture must be the mistake a model actually makes: the editor's dialect "
                         "for the same file, not a different file")
        client = _Client([json_answer(raw)])
        out = A.refine(self.ws, DESC, plan=self.plan, client=client, rounds=1)
        self.assertIsNotNone(out.arch)
        self.assertEqual(out.arch.source, "model", "the model's design is what got believed")
        self.assertIn(declared, {c.path for c in out.arch.contracts})
        self.assertTrue(any("engine's own form" in p for p in out.arch.problems), out.arch.problems)

    def test_an_item_that_cannot_be_saved_is_dropped_and_the_design_survives(self):
        raw = healthy_raw()
        raw["scenes"].append({"path": "res://notes.txt", "root": "Node", "script": "",
                              "purpose": "not a scene at all", "milestones": []})
        client = _Client([json_answer(raw)])
        out = A.refine(self.ws, DESC, plan=self.plan, client=client, rounds=1)
        self.assertIsNotNone(out.arch, "one bad list item must not confiscate the other fifteen")
        self.assertEqual(out.arch.source, "model")
        self.assertNotIn("res://notes.txt", {s.path for s in out.arch.scenes})
        self.assertTrue(any("dropped" in p for p in out.arch.problems), out.arch.problems)

    def test_a_claim_that_cannot_be_failed_is_still_refused_after_the_repairs(self):
        # The creative half stays unfree in exactly one way: an unenforceable claim is refused however
        # many neighbouring fields the harness was willing to fix.
        raw = healthy_raw()
        raw["contracts"][0]["purpose"] = "stuff"                            # uncheckable: no instrument
        declared = raw["contracts"][1]["path"]
        raw["contracts"][1]["path"] = declared.replace("res://", "").replace(".gd", "")
        client = _Client([json_answer(raw)] * 3)
        out = A.refine(self.ws, DESC, plan=self.plan, client=client, rounds=1)
        # The *fallback* is what the loop ends up believing, and the model's refused claim is on the
        # record — not because the repair loop was lenient, but because a claim that cannot be failed is
        # not repairable by anyone: naming that field is the whole product.
        self.assertEqual("default", out.arch.source)
        self.assertTrue(any("purpose" in p for p in out.problems), out.problems)
        self.assertEqual(1, out.cost.get("calls"),
                         "one uncheckable claim is one refusal: the loop must not re-roll it four times "
                         "on the same answer, and must not pretend it never asked")

    def test_an_answer_in_prose_costs_another_attempt_and_an_outage_costs_none(self):
        client = _Client([{"text": "I think a scene graph is best", "usage": None},
                          json_answer(healthy_raw())])
        out = A.refine(self.ws, DESC, plan=self.plan, client=client, rounds=2)
        self.assertEqual(2, len(client.calls), "a draft that answered wrongly is a draft, ask again")
        self.assertTrue(out.ready)
        self.assertTrue(any("prose" in p for p in out.problems),
                        "the retry may not erase the fact that the first answer was prose")

    def test_a_dead_endpoint_is_not_billed_for_every_round(self):
        client = _Client([ConnectionError("down")] * 3)
        out = A.refine(self.ws, DESC, plan=self.plan, client=client, rounds=3)
        self.assertEqual(1, len(client.calls),
                         "an outage is one fact; paying it three times for the same nothing is the "
                         "shape of every CrashLoop this repo has had to fix")
        self.assertIsNotNone(out.arch, "and the team still gets an enforceable document")
        self.assertEqual(out.arch.source, "default")


class SharedBriefTests(unittest.TestCase):
    """A-4: the contract is handed to the role, not left behind a tool call five times a feature.

    The blackboard's rule is *read the project once*; four amnesiac sessions each paying an
    `arch_status` read for the same bytes was the bug, and the fix has to obey the two rules the shared
    brief already lives by — scrubbed of tools the reader does not hold, and byte-stable per role so
    the cached prefix does not move.
    """

    class _F:
        id, title, detail, acceptance = "move", "Player movement", "move left/right", ["moves"]

    def _board(self, ws, **over):
        from gamebuilder.config import load_config
        from gamebuilder.core.blackboard import Blackboard
        return Blackboard(load_config(workspace=ws), ws, clock=lambda: 100.0,
                          scan_loader=lambda _: None, **over)

    def _ws(self, arch=None, *, reviewed=True):
        import tempfile
        ws = Path(tempfile.mkdtemp(prefix="arch-brief-"))
        (ws / ".gamebuilder").mkdir(parents=True, exist_ok=True)
        if arch is not None:
            if reviewed:
                # A document nobody reviewed has no verdicts to hand over — and the brief says exactly
                # that, which is why this fixture runs the real four gates rather than faking them.
                arch.review = A.review(arch, scan=None, plan=None)
            A.ArchStore(ws).save(arch)
        return ws

    def _brief(self, ws, role, allow):
        return self._board(ws).pack(self._F()).render(role=role, allow=set(allow))

    def test_a_role_that_never_calls_arch_status_still_knows_who_owns_the_score(self):
        ws = self._ws(A.validate(healthy_raw(), description=DESC, source="model"))
        brief = self._brief(ws, "engineer", ["fs_write", "fs_read", "adr_write"])
        self.assertIn("## Contract", brief)
        self.assertIn("score_state_machine", brief)
        self.assertIn("state owners", brief.lower())
        # The line must say who WRITES it, or "owns" is a word in a document.
        line = [l for l in brief.splitlines() if "state owners" in l.lower()][0]
        self.assertIn("score_state_machine", line)
        self.assertIn("WRITES", line)

    def test_the_owners_survive_the_section_cap_because_they_are_first(self):
        # The scene list is the least a role needs and the longest; the owners are what roles got
        # wrong, so ordering is a correctness property, not cosmetics.
        ws = self._ws(A.validate(healthy_raw(), description=DESC, source="model"))
        brief = self._brief(ws, "engineer", ["fs_write"])
        owners = next(i for i, l in enumerate(brief.splitlines()) if "state owners" in l.lower())
        scenes = next(i for i, l in enumerate(brief.splitlines()) if l.startswith("- scene"))
        self.assertLess(owners, scenes)

    def test_input_handlers_arrive_saying_they_must_exist_in_the_input_map(self):
        ws = self._ws(A.validate(healthy_raw(), description=DESC, source="model"))
        brief = self._brief(ws, "engineer", ["fs_write"])
        self.assertIn("[input]", brief)
        self.assertIn("move_left", brief)

    def test_the_gates_are_in_the_handover_not_only_in_the_file(self):
        arch = A.validate(healthy_raw(), description=DESC, source="model")
        ws = self._ws(arch)
        brief = self._brief(ws, "engineer", ["fs_write"])
        for gate in ("coverage", "enforceability", "feasibility", "failure-paths"):
            self.assertIn(gate, brief, f"{gate} verdict missing from the brief")
        self.assertIn("gates:", brief)

    def test_a_withheld_tool_is_scrubbed_out_of_the_contract_block(self):
        # The block tells the author to propose amendments with `arch_amend`; QA must not see the name.
        ws = self._ws(A.validate(healthy_raw(), description=DESC, source="model"))
        engineer = self._brief(ws, "engineer", ["fs_write", "arch_amend", "arch_status"])
        qa = self._brief(ws, "qa", ["godot_cli_test", "arch_status"])
        self.assertIn("arch_amend", engineer)
        self.assertNotIn("arch_amend", qa, "a name in front of a model is an option in front of a model")

    def test_no_contract_is_a_named_absence_and_never_a_flattering_silence(self):
        brief = self._brief(self._ws(None), "engineer", ["fs_write"])
        self.assertIn("ABSENT", brief)
        self.assertIn("architecture.json", brief)
        self.assertNotIn("## Contract", brief)

    def test_an_unreadable_contract_sends_the_role_to_read_it(self):
        # `missing` and `absent` are different instructions (rule 18): telling a role not to open a file
        # that exists-but-is-torn is how a project silently ships against nobody's contract.
        ws = self._ws(A.validate(healthy_raw(), description=DESC, source="model"))
        from gamebuilder.core import architecture as arch_mod
        original = arch_mod.ArchStore.load
        arch_mod.ArchStore.load = lambda self: (_ for _ in ()).throw(RuntimeError("torn bytes"))
        try:
            brief = self._brief(ws, "engineer", ["fs_write", "arch_status"])
        finally:
            arch_mod.ArchStore.load = original
        self.assertIn("MISSING", brief)
        self.assertIn("could not be read", brief)
        self.assertNotIn("do not spend a call opening it", brief)

    def test_the_block_is_byte_stable_for_a_role_across_a_moving_clock(self):
        # A volatile byte here moves five cached prefixes per feature and only the prefill bill notices.
        ws = self._ws(A.validate(healthy_raw(), description=DESC, source="model"))
        a = self._brief(ws, "engineer", ["fs_write", "arch_status"])
        b = self._brief(ws, "engineer", ["fs_write", "arch_status"])
        self.assertEqual(a, b)
        for junk in (str(__import__("os").getpid()), "/tmp/", str(__import__("time").time())):
            if len(junk) > 4:
                self.assertNotIn(junk, a, "a clock/pid/tmp path reached the cached prefix")



class ContractGateTests(unittest.TestCase):
    """`Agent._arch_gate`: the code write waits for the contract, and the gate has a door."""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="gb-arch-gate-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        self.ws = Path(tmp)
        (self.ws / ".gamebuilder").mkdir(parents=True, exist_ok=True)
        (self.ws / "project.godot").write_text("[application]\n", encoding="utf-8")

    def _agent(self, *, arch_tools=True):
        from gamebuilder.config import load_config
        from gamebuilder.core.agent import Agent
        from gamebuilder.safety.guard import Guard
        from gamebuilder.core.session import Session
        from gamebuilder.tools.base import ToolRegistry, ToolSpec, ToolResult
        from gamebuilder.safety.guard import Tier
        cfg = load_config(workspace=self.ws)
        reg = ToolRegistry()
        for n in ("fs_write", "fs_edit", "godot_cli_scene"):
            reg.register(ToolSpec(n, "stub", {}, lambda **kw: ToolResult(True, content="ok"),
                                  tier=Tier.WRITE))
        if arch_tools:
            from gamebuilder.tools.arch import ArchTools, specs
            reg.extend(specs(ArchTools(cfg, None, None, workspace=self.ws)))
        return Agent(cfg, client=None, registry=reg, caps=None, jail=None, guard=Guard(),
                     watchdog=None, journal=None, session=Session(self.ws / "s.jsonl"),
                     estimator=None,
                     ctx=type("C", (), {"record_tool_result": lambda *x, **k: None})(),
                     breaker=None)

    def test_a_code_write_waits_for_the_contract_that_explains_it(self):
        res = self._agent().execute_tool("fs_write", {"path": "scripts/score.gd", "content": "x"})
        self.assertFalse(res.ok, "code got written into a project nobody designed")
        self.assertEqual(res.kind, "arch-missing")
        self.assertIn("arch_status", res.hint)

    def test_an_existing_contract_unlocks_the_write_even_before_it_is_ready(self):
        # Absence is the refusal; imperfection is the thing the loop iterates on. Blocking an *unready*
        # document here would be the wall rule 19 names, and would contradict "re-draft without stopping".
        A.refine(self.ws, DESC, plan=plan_of(), client=None, rounds=0)
        self.assertTrue(self._agent().execute_tool("fs_write", {"path": "scripts/score.gd",
                                                                "content": "x"}).ok)

    def test_the_docs_and_the_engine_are_not_this_gates_business(self):
        ok = self._agent().execute_tool("fs_write", {"path": "docs/NOTES.md", "content": "x"})
        self.assertTrue(ok.ok, ok.error)

    def test_a_session_that_cannot_read_the_contract_is_not_judged_by_it(self):
        res = self._agent(arch_tools=False).execute_tool("fs_write", {"path": "scripts/s.gd",
                                                                      "content": "x"})
        self.assertTrue(res.ok, "a gate whose door is missing is not a gate, it is a wall")

    def test_the_knob_is_a_real_off(self):
        a = self._agent()
        a.cfg.safety.arch_required = False
        self.assertTrue(a.execute_tool("fs_write", {"path": "scripts/s.gd", "content": "x"}).ok)
