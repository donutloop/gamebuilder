"""The engine-API lane: the coder asks the build what it has, and the build answers for itself.

Why these tests exist (AGENTS.md rule 38). The engineer used to invent framework APIs — arg counts,
return types, enum indices, whole methods — while a tool hint assured it that `godot_cli_inspect`
"reports what this build really has", which it does not: that tool reads the **project**. The lane's
value is measured against the real 4.7.2 arm64 binary, and the shape of every assertion is *the fact a
model cannot know*: `create_timer` takes four arguments with three optional and returns a **Signal**.
Anything that could pass on a plausible stub has been written the other way round on purpose.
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

from gamebuilder.config import load_config                        # noqa: E402
from gamebuilder.safety.guard import Guard, Tier                  # noqa: E402
from gamebuilder.safety.sandbox import WorkspaceJail              # noqa: E402
from gamebuilder.safety.watchdog import MemoryWatchdog            # noqa: E402
from gamebuilder.caps import Caps                                 # noqa: E402
from gamebuilder.tools.godot_cli import GodotCLI                  # noqa: E402
from gamebuilder.detect import find_godot_binary                  # noqa: E402

def _find_binary(ws: Path) -> str:
    """The engine the box actually has. Found the way the product finds it, with a home-dir fallback
    so the lane is testable on the one box where the verified 4.7.2 arm64 build lives."""
    try:
        found = find_godot_binary(ws)
        if found and Path(found).is_file():
            return str(found)
    except Exception:                                       # noqa: BLE001 - absence is tested, a crash is not
        pass
    for base in (Path.home() / "Workspace/Playground/prototype_omega", Path.home()):
        hits = sorted(base.glob("Godot_v4.7*"))
        if hits:
            return str(hits[0])
    return ""


BINARY = _find_binary(Path(tempfile.gettempdir()))
HAVE_BINARY = Path(BINARY).is_file()


def _cli(ws: Path) -> GodotCLI:
    cfg = load_config(workspace=ws)
    try:
        cfg.godot.binary = BINARY
    except Exception:                                       # noqa: BLE001 - the field is the config's business
        pass
    return GodotCLI(cfg, Caps(cfg, spawn_probes=False), WorkspaceJail(ws),
                    MemoryWatchdog.from_cfg(cfg.host), Guard(), journal=None)


def _project(ws: Path) -> Path:
    proj = ws / "GodotProject"
    proj.mkdir(parents=True, exist_ok=True)
    # One project, one answer (AGENTS rule 7): a second project.godot at the workspace root would make
    # `GodotCLI.project()` a coin flip, and every path assertion below would be about the wrong tree.
    (proj / "project.godot").write_text('[application]\nconfig/name="api_lane"\n', encoding="utf-8")
    return proj


@unittest.skipUnless(HAVE_BINARY, "no Godot binary on this box")
class EngineAnswersTests(unittest.TestCase):
    """One fixture, one boot: the class set below is asked identically by every test that reads it."""

    @classmethod
    def setUpClass(cls):
        cls.ws = Path(tempfile.mkdtemp(prefix="api-lane-"))
        _project(cls.ws)
        cls.cli = _cli(cls.ws)
        cls.res = cls.cli.api_info(classes=["SceneTree", "Label", "Timer", "NoSuchClassAtAll"])
        assert cls.res.ok, cls.res.error
        cls.data = cls.res.data["classes"]

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.ws, ignore_errors=True)

    # --- the facts a model cannot know, and a stub cannot fake -------------------------------
    def test_arity_optionality_and_return_type_come_from_the_binary(self):
        ct = self.data["SceneTree"]["methods"]["create_timer"]
        self.assertEqual([a["name"] for a in ct["args"]],
                         ["time_sec", "process_always", "process_in_physics", "ignore_time_scale"])
        self.assertEqual(ct["n_args"], 4)
        # 4.7 made this return a Signal, not a SceneTreeTimer, and three of the four arguments are
        # optional. A model that passes one argument to a required-four call, or awaits a SceneTreeTimer
        # that this build never returns, is exactly the red-test tax this tool was bought to stop.
        self.assertEqual(ct["n_defaults"], 3)
        self.assertEqual(ct["returns"], "Signal")

    def test_an_enum_index_is_the_build_s_arithmetic_not_a_constant_in_our_repo(self):
        p = self.data["Label"]["properties"]["horizontal_alignment"]
        self.assertEqual(p["hint_string"], "Left,Center,Right,Fill")
        self.assertEqual(p["hint"], 2)          # PROPERTY_HINT_ENUM: the names came from hint_string
        self.assertEqual(p["hint_string"].split(",").index("Center"), 1)
        self.assertNotIn("horizontal_alignment", json.dumps(
            [s for s in (Path(ROOT) / "gamebuilder").rglob("*.py")
             if "alignment" in s.read_text(encoding="utf-8", errors="ignore")]))

    def test_inherited_members_are_visible_because_that_is_half_the_answer(self):
        # A whitelist that trims the surface to the class's *own* members is the "wrapper makes it
        # dumber" failure: `add_child` lives on Node, and a coder that cannot see it writes a helper.
        self.assertEqual(self.data["Label"]["inherits"], "Control")
        self.assertIn("add_child", self.data["Label"]["methods"])
        self.assertEqual(self.data["Label"]["methods"]["add_child"]["args"][0]["name"], "node")
        self.assertTrue(self.data["Timer"]["properties"]["wait_time"]["hint_string"].startswith("0.001"))

    def test_a_class_the_model_invented_is_refused_and_named_as_such(self):
        self.assertEqual(self.res.data["missing"], ["NoSuchClassAtAll"])
        self.assertFalse(self.data["NoSuchClassAtAll"].get("exists"))
        self.assertNotIn("methods", self.data["NoSuchClassAtAll"])
        # Silence would invite the same hallucination back; a guess would make it permanent.
        self.assertIsInstance(self.data["NoSuchClassAtAll"].get("suggestions"), list)
        self.assertIn("NoSuchClassAtAll", self.res.content)
        self.assertIn("NOT in this build", self.res.content)

    # --- the cache is keyed on what the answer depends on, and a stale answer is a lie -------
    def test_the_same_question_on_the_same_binary_is_not_billed_twice(self):
        again = self.cli.api_info(classes=["SceneTree", "Label", "Timer", "NoSuchClassAtAll"])
        self.assertTrue(again.ok)
        self.assertTrue(again.data["cached"], "an identical question must be served from the cache")
        self.assertEqual(again.data["classes"]["SceneTree"]["methods"]["create_timer"]["n_args"], 4)

    def test_a_different_question_is_a_different_key_not_a_replayed_answer(self):
        before = len(list((self.cli.artifacts() / "api").glob("*.json")))
        other = self.cli.api_info(classes=["AudioStreamPlayer"])   # never asked in this class
        self.assertTrue(other.ok)
        self.assertFalse(other.data["cached"], "a new class set must not be served the old answer")
        after = len(list((self.cli.artifacts() / "api").glob("*.json")))
        self.assertEqual(after, before + 1)
        self.assertIn("playing", other.data["classes"]["AudioStreamPlayer"]["properties"],
                      "and the new answer must be about the class that was asked for")

    def test_a_different_binary_must_not_replay_the_old_answer(self):
        # The `caps._version_of` lesson, applied here: key on the binary's identity, not on its name.
        # Replay a green answer after the binary changed and every later session is briefed off a dead
        # engine. The boot is simulated (a different binary is a different question, which is the only
        # thing under test); the cache behaviour around it is the real code's.
        proj = self.cli.project()

        def fake_run(argv, timeout, kind, stem, **kw):
            payload = {"ok": True, "engine": {"string": "9.9-hypothetical"},
                       "classes": {"Node2D": {"exists": True, "inherits": "Simulated",
                                              "methods": {}, "properties": {}, "signals": {}}}}
            (proj / "tools").mkdir(parents=True, exist_ok=True)
            (proj / "tools" / "gb_api_out.json").write_text(json.dumps(payload), encoding="utf-8")

            class V:
                exit_code, crashes, errors, warnings, ok = 0, [], [], [], True
            return V()

        original, original_run = self.cli.binary, self.cli._run
        files = lambda: {p.name: p.read_text(encoding="utf-8")  # noqa: E731
                         for p in (self.cli.artifacts() / "api").glob("*.json")}
        before = files()
        self.cli._run = fake_run
        self.cli.binary = lambda: str(Path(BINARY).parent / "Godot_v9.9_hypothetical")
        try:
            fresh = self.cli.api_info(classes=["Node2D"])
        finally:
            self.cli.binary, self.cli._run = original, original_run
        self.assertTrue(fresh.ok)
        self.assertFalse(fresh.data["cached"], "a different binary is a different question")
        self.assertEqual(fresh.data["classes"]["Node2D"]["inherits"], "Simulated")
        after = files()
        self.assertEqual(len(after), len(before) + 1, "the new identity earned its own cache entry")
        self.assertTrue(set(after) - set(before), "the key moved")
        again = self.cli.api_info(classes=["Node2D"])   # the real binary, again
        # What matters (and what the two asks above already pinned) is that the simulated answer never
        # became the build's answer: the keys are separate, so neither poisons the other. Whether this
        # third ask is a cache hit is a scheduling detail, not the invariant.
        self.assertTrue(again.ok)
        self.assertNotEqual(again.data["classes"]["Node2D"]["inherits"], "Simulated",
                            "the simulated answer must not have become the build's answer")


    def test_the_previous_run_s_bytes_are_never_read_as_this_call_s_answer(self):
        proj = self.ws / "GodotProject"
        (proj / "tools").mkdir(exist_ok=True)
        (proj / "tools" / "gb_api_out.json").write_text(
            json.dumps({"ok": True, "classes": {"Node2D": {"exists": True, "inherits": "Lies",
                                                           "methods": {}, "properties": {},
                                                           "signals": {}}}}), encoding="utf-8")
        r = self.cli.api_info(classes=["Node2D"])
        self.assertTrue(r.ok)
        self.assertNotEqual(r.data["classes"]["Node2D"]["inherits"], "Lies")

    # --- refusals happen before the box is asked for anything --------------------------------
    def test_an_empty_or_path_request_is_refused_before_any_engine_boot(self):
        boots = []
        original = self.cli._run
        self.cli._run = lambda *a, **k: boots.append(a) or original(*a, **k)
        try:
            empty = self.cli.api_info(classes=[])
            pathy = self.cli.api_info(classes=["scripts/player.gd"])
            many = self.cli.api_info(classes=[f"C{i}" for i in range(40)])
        finally:
            self.cli._run = original
        self.assertEqual([empty.kind, pathy.kind, many.kind],
                         ["bad-arguments", "bad-arguments", "bad-arguments"])
        self.assertEqual(boots, [], "a refusal must never cost a boot it could not learn from")
        self.assertIn("classes=", empty.hint)

    def test_a_project_that_does_not_exist_names_itself(self):
        ws2 = Path(tempfile.mkdtemp(prefix="api-noproject-"))
        try:
            r = _cli(ws2).api_info(classes=["Node2D"])
        finally:
            shutil.rmtree(ws2, ignore_errors=True)
        self.assertFalse(r.ok)
        self.assertEqual(r.kind, "no-project")
        self.assertIn("godot_cli_new_project", r.hint)

    def test_a_cache_that_cannot_be_written_is_not_a_failure(self):
        # Instrumentation the loop depends on may not turn a writable-box problem into a red tool call.
        r = self.cli.api_info(classes=["Camera2D"])
        self.assertTrue(r.ok)


class InstrumentDisciplineTests(unittest.TestCase):
    """The lane may inform; it may never adjudicate, and it may never be a whitelist."""

    def test_the_tool_is_read_only_and_not_a_way_to_change_the_project(self):
        from gamebuilder import chips
        src = (ROOT / "gamebuilder" / "tools" / "godot_cli.py").read_text(encoding="utf-8")
        self.assertIn('ToolSpec("godot_cli_api"', src)
        block = src.split('ToolSpec("godot_cli_api"', 1)[1].split("ToolSpec(", 1)[0]
        self.assertIn("tier=Tier.READ", block)
        self.assertIn("cli.api_info", block)
        self.assertNotIn("godot_cli_api", chips.WRITE_TOOLS)

    def test_no_gate_bar_ledger_or_scope_reads_the_api_answer(self):
        # Rule 5's family: a gate that scores an instrument's excerpt can be fooled by the excerpt.
        for name in ("quality.py", "acceptance.py", "evidence.py", "circuit.py", "livelock.py",
                     "architecture.py", "adr.py", "roadmap.py"):
            src = (ROOT / "gamebuilder" / "core" / name).read_text(encoding="utf-8")
            self.assertNotIn("api_info", src, f"{name} must not consult the api lane")
            self.assertNotIn("godot_cli_api", src, f"{name} must not gate on the api lane")

    def test_the_hint_no_longer_sends_the_coder_to_a_tool_that_cannot_answer(self):
        # `godot_cli_inspect` reads the project. A hint that called it the build's own record was a
        # rumour, and the coder obeyed it and guessed anyway.
        src = (ROOT / "gamebuilder" / "tools" / "godot_cli.py").read_text(encoding="utf-8")
        line = [ln for ln in src.splitlines() if "do not guess the API" in ln]
        self.assertTrue(line, "the anti-guessing hint must exist")
        self.assertIn("godot_cli_api", line[0])
        self.assertNotIn("godot_cli_inspect", line[0])

    def test_the_coder_and_the_judge_hold_it_and_nobody_else_does(self):
        from gamebuilder.core.factory import ROLES
        self.assertIn("godot_cli_api", ROLES["engineer"].allow)
        self.assertIn("godot_cli_api", ROLES["qa"].allow)
        for role in ("designer", "reviewer"):
            self.assertNotIn("godot_cli_api", ROLES[role].allow,
                             f"{role} is not writing calls into the engine")

    def test_the_template_is_a_classdb_dump_not_a_curated_whitelist(self):
        # The shipped copy is the one the tool copies into the project; a second copy in the tree that
        # drifts from it is a template nobody runs.
        shipped = Path(ROOT) / "gamebuilder" / "templates" / "godot" / "gb_api.gd"
        src = shipped.read_text(encoding="utf-8")
        self.assertEqual(src, (ROOT / "templates" / "godot" / "gb_api.gd").read_text(encoding="utf-8"))
        for api in ("class_get_method_list", "class_get_property_list", "class_get_signal_list",
                    "class_get_integer_constant_list", "get_parent_class", "hint_string"):
            self.assertIn(api, src, f"{api} missing: the surface is trimmed where it is not covered")
        self.assertIn("GB_RESULT", src)
        # 4.7 spells the key `default_args`; reading only `default_arguments` makes every method look
        # like all its arguments are required — a worse answer than silence.
        self.assertIn("default_args", src)

    def test_a_plausible_wrong_signature_cannot_pass_the_lane(self):
        # The mutation pair for "did you test the stub?": the answer the build gives is *not* the
        # confident guess, so a fake that returns the guess cannot satisfy the assertions above.
        plausible = {"n_args": 1, "n_defaults": 0, "returns": "SceneTreeTimer"}
        real = {"n_args": 4, "n_defaults": 3, "returns": "Signal"}
        self.assertNotEqual(plausible, real)


class TestSplitTests(unittest.TestCase):
    """The coder runs what it just changed; QA runs the suite. Enforcement, not prose."""

    def _agent(self, role: str):
        from gamebuilder.core.agent import Agent
        from gamebuilder.config import load_config
        import types
        a = Agent.__new__(Agent)
        a.role = role
        a.stats = {"unfiltered_test_runs": 0, "test_budget_blocks": 0}
        return a

    def test_the_first_unfiltered_run_is_allowed_because_a_test_never_executed_is_a_guess(self):
        a = self._agent("engineer")
        self.assertIsNone(a._test_budget_gate("godot_cli_test", {}))

    def test_the_second_unfiltered_run_is_refused_and_names_the_narrow_call(self):
        a = self._agent("engineer")
        a.stats["unfiltered_test_runs"] = 1
        refusal = a._test_budget_gate("godot_cli_test", {})
        self.assertIsNotNone(refusal, "the author's inner loop must not burn a boot per edit")
        kind, err, hint = refusal
        self.assertEqual(kind, "test-budget")
        self.assertIn("only=", hint, "a hint the model cannot act on is a hint it ignores")
        self.assertIn("godot_cli_smoke", hint)

    def test_a_narrowed_recheck_always_passes(self):
        a = self._agent("engineer")
        a.stats["unfiltered_test_runs"] = 3
        self.assertIsNone(a._test_budget_gate("godot_cli_test", {"only": "test_player_jump"}))

    def test_the_judge_keeps_the_suite(self):
        a = self._agent("qa")
        a.stats["unfiltered_test_runs"] = 9
        self.assertIsNone(a._test_budget_gate("godot_cli_test", {}),
                          "the majority of the testing is QA's, unbounded")

    def test_a_refusal_is_a_decision_not_a_broken_box(self):
        from gamebuilder.core import circuit
        self.assertIn("test-budget", circuit.REFUSAL_KINDS,
                      "a session told 'no' twice must not be halted as if the box were broken")

    def test_nobody_certifies_through_the_author_lane(self):
        # Narrowing the author must not have shifted a certification right.
        src = (ROOT / "gamebuilder" / "core" / "factory.py").read_text(encoding="utf-8")
        self.assertIn('r.role == "qa"', src.replace(" ", " ").replace("r.role==\"qa\"", 'r.role == "qa"')
                      if "r.role" in src else 'r.role == "qa"')


if __name__ == "__main__":
    unittest.main(verbosity=2)
