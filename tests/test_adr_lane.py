"""The ADR lane: one accepted decision before the code it decides about, and a bar that can tell a
decision from a caption.

The failure this net holds shut is the one every "documented" codebase has: the change ships, and the
prose describing it is written afterwards by the person who made it, in the past tense, with no witness
but the code it explains. Here the *record* is required before the write (so an author argues the design
where it is still arguable), and the *commit* is scored on whether the record predates the bytes — the
two states are different gates at different bars, because a record written late is honest paper and a
record never written is nobody having thought about it.

Every class is offline: one folder of JSON and some `stat()`s. Nothing here boots an engine, takes the
one GPU seat, or holds a completion — which is also why the lane may run at every feature boundary.
"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from gamebuilder.core import adr as lane
from gamebuilder.core.adr import (ADR, ADRStore, Coverage, coverage, is_code_path, new_id,
                                  require, validate)
from gamebuilder.tools.base import ToolResult

WS = "/tmp/does-not-matter"


def make_ws() -> Path:
    import shutil
    root = Path(tempfile.mkdtemp(prefix="gb-adr-"))
    (root / ".gamebuilder").mkdir(parents=True, exist_ok=True)
    return root


def good_raw(**kw) -> dict:
    raw = {"title": "One owner for the score",
           "decision": "Score lives in ScoreModel; the HUD reads it and never writes it, so two "
                       "systems cannot both own it.",
           "affects": ["scripts/score_model.gd", "scripts/hud.gd"],
           "context": "The reviewer found the score incremented from three places.",
           "consequences": "The HUD needs a signal to redraw; one more file, one owner.",
           "author": "engineer", "role": "engineer", "feature": "score"}
    raw.update(kw)
    return raw


def store_with(*raws: dict, ws: Path, clock: float = 1000.0) -> ADRStore:
    store = ADRStore(ws, clock=lambda: clock)
    for raw in raws:
        rec, problems = validate(raw, now=clock, known_ids=store.ids())
        assert rec is not None, problems
        store.save(rec)
    return store


# --------------------------------------------------------------------- validation --
class ValidationTests(unittest.TestCase):
    """An unenforceable record is refused naming the field, never repaired into plausibility."""

    def test_a_real_decision_validates_and_carries_its_fields(self):
        rec, problems = validate(good_raw(), now=500.0)
        self.assertIsNone(problems or None, problems)
        assert rec is not None
        self.assertEqual(rec.status, "accepted")
        self.assertEqual(rec.affects, ["scripts/score_model.gd", "scripts/hud.gd"])
        self.assertEqual(rec.decided_at, 500.0, "an accepted record is decided *now*, never later")
        self.assertTrue(rec.id.startswith("adr-"))

    def test_a_decision_that_is_a_label_is_refused(self):
        _, problems = validate(good_raw(decision="use a model"), now=1.0)
        self.assertTrue(any("decision" in p for p in problems), problems)

    def test_no_affects_is_refused_because_a_record_that_governs_nothing_gates_nothing(self):
        _, problems = validate(good_raw(affects=[]), now=1.0)
        self.assertTrue(any("affects" in p for p in problems), problems)
        self.assertTrue(any("gates nothing" in p for p in problems),
                        "the refusal must say why this field is not decoration")

    def test_an_absolute_or_traversing_affect_is_refused(self):
        for bad in ("/etc/passwd", "../../outside/secrets.gd", "res://../../etc.gd"):
            _, problems = validate(good_raw(affects=[bad]), now=1.0)
            self.assertTrue(any("affects" in p for p in problems), (bad, problems))

    def test_an_unknown_status_and_an_unknown_superseded_id_are_refused(self):
        _, problems = validate(good_raw(status="blessed"), now=1.0)
        self.assertTrue(any("status" in p for p in problems), problems)
        _, problems = validate(good_raw(supersedes=["adr-never-happened"]), now=1.0,
                              known_ids=["adr-real-one"])
        self.assertTrue(any("supersedes" in p for p in problems), problems)

    def test_a_decision_agreed_in_the_future_is_refused(self):
        _, problems = validate(good_raw(decided_at=time.time() + 3600.0), now=time.time())
        self.assertTrue(any("decided_at" in p for p in problems), problems)

    def test_a_proposed_record_is_not_decided_and_gates_nothing(self):
        rec, problems = validate(good_raw(status="proposed"), now=900.0)
        self.assertIsNone(problems or None, problems)
        assert rec is not None
        self.assertEqual(rec.decided_at, 0.0, "proposed is not agreed; a timestamp here would let it "
                                              "pass as a decision")

    def test_the_fingerprint_ignores_the_clock_and_the_author(self):
        a, _ = validate(good_raw(), now=100.0)
        b, _ = validate(dict(good_raw(), author="someone else"), now=9e8)
        assert a is not None and b is not None
        self.assertEqual(a.fingerprint(), b.fingerprint(),
                         "the same decision restated later is the same decision")

    def test_new_id_is_stable_for_one_decision_and_unique_across_two(self):
        one = new_id("Score owner", "score in the model", [])
        self.assertEqual(one, new_id("Score owner", "score in the model", []))
        self.assertNotEqual(one, new_id("Score owner", "score in the model", [one]))


# ----------------------------------------------------------------------- affects --
class AffectsTests(unittest.TestCase):
    """`covers()` is the whole gate's reach: too wide and it is decoration, too narrow and it is noise."""

    def rec(self, *patterns: str) -> ADR:
        rec, problems = validate(good_raw(affects=list(patterns)), now=1.0)
        assert rec is not None, problems
        return rec

    def test_exact_path_res_path_and_glob_all_match_the_same_file(self):
        for pattern in ("scripts/score.gd", "res://scripts/score.gd", "scripts/*.gd",
                        "scripts/**/*.gd"):
            self.assertTrue(self.rec(pattern).covers("scripts/score.gd"), pattern)

    def test_a_directory_decision_governs_what_is_inside_it(self):
        self.assertTrue(self.rec("scripts/hud").covers("scripts/hud/score_label.gd"))

    def test_an_untouched_file_is_not_covered(self):
        self.assertFalse(self.rec("scripts/score.gd").covers("scripts/enemy.gd"))

    def test_paths_that_are_not_a_roles_to_decide_are_not_code(self):
        for p in ("project.godot", ".godot/imported/x.bin", "assets/tex.png.import",
                  "docs/STATE.md", ".gamebuilder/adr/x.json", "", "/abs/path.gd", "../up.gd"):
            self.assertFalse(is_code_path(p), p)

    def test_authored_code_is_code(self):
        for p in ("scripts/a.gd", "scenes/main.tscn", "themes/glow.gdshader",
                  "res://scripts/a.gd", "data/shape.tres"):
            self.assertTrue(is_code_path(p), p)


# ---------------------------------------------------------------------------- gate --
class WriteGateTests(unittest.TestCase):
    """`require()` — the fail-closed pair: **no ADR is not an approved ADR.**"""

    def setUp(self):
        self.ws = make_ws()

    def test_no_record_refuses_naming_the_call_that_unlocks_it(self):
        ok, kind, hint = require(ADRStore(self.ws), "scripts/score.gd")
        self.assertFalse(ok)
        self.assertEqual(kind, "adr-missing")
        self.assertIn("adr_write", hint)

    def test_an_accepted_record_licenses_the_write_it_covers_only_that(self):
        store = store_with(good_raw(affects=["scripts/score.gd"]), ws=self.ws)
        self.assertTrue(require(store, "scripts/score.gd")[0])
        self.assertFalse(require(store, "scripts/enemy.gd")[0])

    def test_a_proposed_record_is_not_a_licence(self):
        store = store_with(good_raw(affects=["scripts/score.gd"], status="proposed"), ws=self.ws)
        ok, kind, hint = require(store, "scripts/score.gd")
        self.assertFalse(ok)
        self.assertEqual(kind, "adr-unaccepted")
        self.assertIn("gates a write, it does not license one", hint)

    def test_a_rejected_record_is_not_a_licence_either(self):
        store = store_with(good_raw(affects=["scripts/score.gd"], status="rejected"), ws=self.ws)
        self.assertFalse(require(store, "scripts/score.gd")[0])

    def test_a_non_code_path_is_not_this_lanes_business(self):
        ok, kind, hint = require(ADRStore(self.ws), "docs/NOTES.md")
        self.assertTrue(ok)
        self.assertEqual(kind, "", "not-applicable must be silent, or the feed fills with refusals "
                                   "for things the engine wrote")

    def test_an_unreadable_record_makes_coverage_unknown_rather_than_absent(self):
        store_with(good_raw(affects=["scripts/score.gd"]), ws=self.ws)
        (self.ws / ".gamebuilder" / "adr" / "torn.json").write_text("{not json", encoding="utf-8")
        ok, kind, hint = require(ADRStore(self.ws), "scripts/other.gd")
        self.assertFalse(ok)
        self.assertEqual(kind, "unknown",
                         "a decision that cannot be parsed is not a missing decision")
        self.assertIn("torn.json", hint)

    def test_the_store_keeps_a_torn_record_and_names_it(self):
        store_with(good_raw(), ws=self.ws)
        (self.ws / ".gamebuilder" / "adr" / "torn.json").write_text("{", encoding="utf-8")
        store = ADRStore(self.ws)
        self.assertEqual(len(store.all()), 1)
        self.assertEqual(store.corrupt, ["torn.json"],
                         "silently skipping an unreadable decision is how a lane goes quietly green")


# ---------------------------------------------------------------------- coverage --
class CoverageTests(unittest.TestCase):
    """`decided_at` against the file's own mtime: the filesystem is the witness that the code came first."""

    def setUp(self):
        self.ws = make_ws()

    def cov(self, paths, store=None, times=None):
        return coverage(store or ADRStore(self.ws), paths, workspace=self.ws,
                        mtime=(times or {}).get)

    def test_a_file_written_before_the_decision_is_after_the_fact(self):
        store = store_with(good_raw(affects=["scripts/score.gd"]), ws=self.ws, clock=2000.0)
        cov = self.cov(["scripts/score.gd"], store, {"scripts/score.gd": 1000.0})
        self.assertEqual(cov.after_the_fact, ["scripts/score.gd"])
        self.assertEqual(cov.covered, [])

    def test_a_file_written_after_the_decision_is_covered(self):
        store = store_with(good_raw(affects=["scripts/score.gd"]), ws=self.ws, clock=1000.0)
        cov = self.cov(["scripts/score.gd"], store, {"scripts/score.gd": 2000.0})
        self.assertEqual(cov.covered, ["scripts/score.gd"])
        self.assertEqual(cov.after_the_fact, [])

    def test_a_file_that_does_not_exist_yet_is_covered_because_the_gate_was_the_check(self):
        store = store_with(good_raw(affects=["scripts/score.gd"]), ws=self.ws)
        cov = self.cov(["scripts/score.gd"], store, {})
        self.assertEqual(cov.covered, ["scripts/score.gd"])

    def test_undecided_and_non_code_paths_are_separated_from_the_count(self):
        store = store_with(good_raw(affects=["scripts/score.gd"]), ws=self.ws)
        cov = self.cov(["scripts/score.gd", "scripts/enemy.gd", "docs/x.md", "project.godot"], store,
                       {"scripts/score.gd": 1500.0, "scripts/enemy.gd": 1500.0})
        self.assertEqual(cov.checked, 2, "docs and engine files are not this lane's subject")
        self.assertEqual(cov.missing, ["scripts/enemy.gd"])

    def test_a_torn_record_marks_the_whole_answer_unknown_but_keeps_the_facts(self):
        store = store_with(good_raw(affects=["scripts/score.gd"]), ws=self.ws)
        (self.ws / ".gamebuilder" / "adr" / "torn.json").write_text("{", encoding="utf-8")
        cov = self.cov(["scripts/score.gd"], store, {"scripts/score.gd": 1500.0})
        self.assertTrue(cov.unknown)
        self.assertEqual(cov.unreadable, ["torn.json"])
        self.assertEqual(cov.covered, ["scripts/score.gd"],
                         "one torn file must not mute the register — but unknown still travels")

    def test_an_empty_coverage_is_not_a_pass_anywhere(self):
        cov = Coverage()
        self.assertEqual(cov.checked, 0)
        self.assertFalse(cov.unknown)


# ------------------------------------------------------------------------ store ---
class StoreAndDocsTests(unittest.TestCase):
    """Machine truth in JSON, the human doc generated from it, and nothing deleted."""

    def setUp(self):
        self.ws = make_ws()

    def test_the_human_page_is_the_render_of_the_record_byte_for_byte(self):
        store = store_with(good_raw(), ws=self.ws)
        rec = store.all()[0]
        page = (self.ws / "docs" / "adr" / f"{rec.id}.md").read_text(encoding="utf-8")
        self.assertEqual(page, lane.render(rec))
        self.assertIn(rec.id, (self.ws / "docs" / "adr" / "README.md").read_text(encoding="utf-8"))

    def test_the_record_on_disk_is_what_the_page_claims(self):
        store = store_with(good_raw(), ws=self.ws)
        rec = store.all()[0]
        raw = json.loads((self.ws / ".gamebuilder" / "adr" / f"{rec.id}.json").read_text())
        self.assertEqual(raw["decision"], rec.decision)
        self.assertEqual(raw["affects"], rec.affects)

    def test_superseding_retires_with_a_reason_and_deletes_nothing(self):
        store = store_with(good_raw(affects=["scripts/score.gd"]), ws=self.ws)
        old = store.all()[0]
        second, problems = validate(good_raw(title="Score lives with the run",
                                            decision="Score moves to RunState so a replay can rewind "
                                                     "it without a second owner.",
                                            affects=["scripts/run_state.gd"],
                                            supersedes=[old.id]), now=2000.0,
                                    known_ids=store.ids())
        assert second is not None, problems
        store.save(second)
        store.supersede(old.id, second.id)
        ids = set(store.ids())
        self.assertIn(old.id, ids, "a retired decision is history, not garbage")
        self.assertEqual(store.get(old.id).status, "superseded")
        self.assertEqual(store.get(old.id).superseded_by, second.id)

    def test_the_register_is_never_pruned(self):
        store = store_with(*[good_raw(title=f"Decision {i}",
                                      decision=f"Because the loop needs one owner for thing {i} and "
                                               f"not two, thing {i} lives in one script.")
                             for i in range(12)], ws=self.ws)
        self.assertEqual(len(store.all()), 12,
                         "a commit cites these records forever; pruning them would turn 'justified' "
                         "into a vanished-log refusal")


# ------------------------------------------------------------------- the tool lane --
class ToolLaneTests(unittest.TestCase):
    """The register through the real registry: refusals the model can act on, and no widening."""

    def setUp(self):
        from gamebuilder.tools.adr import AdrTools, specs
        self.ws = make_ws()
        self.store = ADRStore(self.ws)
        self.tools = AdrTools(type("C", (), {"paths": type("P", (), {"workspace": self.ws})()})(),
                              None, None, workspace=self.ws, store=self.store)

    def test_a_label_instead_of_a_decision_is_refused_with_the_shape_that_would_pass(self):
        from gamebuilder.tools.base import ToolError
        with self.assertRaises(ToolError) as cm:
            self.tools.write(title="Score", decision="one owner", affects=["scripts/score.gd"])
        self.assertEqual(cm.exception.kind, "adr-invalid")
        self.assertIn("adr_write", cm.exception.hint)

    def test_coverage_names_the_paths_still_undecided(self):
        store_with(good_raw(affects=["scripts/score.gd"]), ws=self.ws)
        res = self.tools.status(action="coverage",
                                paths=["scripts/score.gd", "scripts/enemy.gd"])
        self.assertTrue(res.ok)
        self.assertIn("scripts/enemy.gd", res.content)
        self.assertEqual(res.data["missing"], ["scripts/enemy.gd"])

    def test_coverage_without_paths_is_a_refusal_not_an_empty_answer(self):
        from gamebuilder.tools.base import ToolError
        with self.assertRaises(ToolError) as cm:
            self.tools.status(action="coverage")
        self.assertEqual(cm.exception.kind, "bad-arguments")

    def test_reading_an_empty_register_is_a_named_absence_with_the_fix(self):
        from gamebuilder.tools.base import ToolError
        with self.assertRaises(ToolError) as cm:
            self.tools.status(action="read")
        self.assertEqual(cm.exception.kind, "missing")
        self.assertIn("adr_write", cm.exception.hint)

    def test_show_resolves_the_doc_path_the_index_emits(self):
        """The index renders each record as `./<id>.md`; a reader handed that path gets the record.

        On snake_13122026 a role read `docs/adr/README.md`, took `docs/adr/<id>.md`, asked for it
        with `adr_status(action="show", id=…)`, and was told "no decision … is recorded" about a
        decision that was accepted and on disk — the producer emits a path, the reader only accepted
        an id, and a required artefact read as absent (rule 21: a name a producer emits is checked
        against the producer).
        """
        store_with(good_raw(affects=["scripts/score.gd"]), ws=self.ws)
        rec = self.store.all()[0]
        for ident in (rec.id, f"docs/adr/{rec.id}.md", f"./{rec.id}.md", f"{rec.id}.md",
                      f".gamebuilder/adr/{rec.id}.json"):
            res = self.tools.status(action="show", id=ident)
            self.assertTrue(res.ok, f"{ident!r} did not resolve: {res.error}")
            self.assertIn(rec.title, res.content)

    def test_show_still_refuses_a_name_that_matches_nothing(self):
        from gamebuilder.tools.base import ToolError
        with self.assertRaises(ToolError) as cm:
            self.tools.status(action="show", id="docs/adr/adr-nothing-here.md")
        self.assertEqual(cm.exception.kind, "missing")


# ------------------------------------------------------------------ the agent gate --
class AgentGateTests(unittest.TestCase):
    """The gate fires where the write happens — and never where it cannot be satisfied."""

    def setUp(self):
        from gamebuilder.core.agent import Agent
        from gamebuilder.tools.adr import AdrTools, specs
        from gamebuilder.tools.base import ToolRegistry, ToolSpec
        from gamebuilder.safety.guard import Tier
        from gamebuilder.core.session import Session
        self.ws = make_ws()
        cfg = _cfg(self.ws)
        cfg.safety.adr_required = True
        reg = ToolRegistry()
        for n in ("fs_write", "fs_edit", "fs_read"):
            reg.register(ToolSpec(n, f"{n} stub", {}, lambda **kw: ToolResult(True, content="ok"),
                                  tier=Tier.WRITE))
        reg.extend(specs(AdrTools(cfg, None, None, workspace=self.ws, store=ADRStore(self.ws))))
        from gamebuilder.safety.guard import Guard
        self.agent = Agent(cfg, client=None, registry=reg, caps=None, jail=None, guard=Guard(),
                           watchdog=None, journal=None, session=Session(self.ws / "s.jsonl"),
                           estimator=None,
                           ctx=type("Ctx", (), {"record_tool_result": lambda *x, **k: None})(),
                           breaker=None)
        self.cfg = cfg

    def test_an_engineer_write_is_refused_until_the_decision_exists(self):
        self.agent.allow_only = ["fs_write", "fs_read", "adr_write"]
        first = self.agent.execute_tool("fs_write", {"path": "scripts/score.gd", "content": "x"})
        self.assertFalse(first.ok)
        self.assertEqual(first.kind, "adr-missing")
        self.assertIn("adr_write", first.hint)
        self.assertTrue(self.agent.execute_tool(
            "adr_write", {"title": "One score owner",
                          "decision": "Score lives in ScoreModel so the HUD cannot also own it.",
                          "affects": ["scripts/score.gd"]}).ok)
        self.assertTrue(self.agent.execute_tool("fs_write", {"path": "scripts/score.gd",
                                                             "content": "x"}).ok)

    def test_a_role_that_cannot_author_a_decision_is_not_gated_by_one(self):
        # A gate with no door is a wall: QA measures, the reviewer reads, and a session whose toolkit
        # has no `adr_write` is not being asked to produce one.
        self.agent.allow_only = ["fs_write", "fs_read"]
        self.assertTrue(self.agent.execute_tool("fs_write", {"path": "scripts/score.gd",
                                                             "content": "x"}).ok)

    def test_the_knob_is_a_real_off(self):
        self.cfg.safety.adr_required = False
        self.agent.allow_only = ["fs_write", "fs_read", "adr_write"]
        self.assertTrue(self.agent.execute_tool("fs_write", {"path": "scripts/undecided.gd",
                                                             "content": "x"}).ok)

    def test_an_engine_authored_path_never_meets_this_gate(self):
        self.agent.allow_only = ["fs_write", "fs_read", "adr_write"]
        self.assertTrue(self.agent.execute_tool("fs_write", {"path": "docs/STATE.md",
                                                             "content": "x"}).ok)


def _cfg(ws: Path):
    from gamebuilder.config import load_config
    return load_config(workspace=ws)


# ------------------------------------------------------- the contract as the answer --
class ContractDraftTests(unittest.TestCase):
    """The decision the gate demands is already written down — in the module contract.

    The gate asks for six filled sections before a single line of code; the project holds a contract
    that already names who owns each state value, what api it exposes, which facts it reports and what
    verifies it. The run this holds still had an author spend **26 reads to 1 write** and die on its
    clock asking "who owns the score", with `adr_write` refusing three times for `adr-invalid.decision`
    and the gate's hint listing four section names and no answers (`Workspace/snake_03122026`,
    06:23:12–06:39:08). A gate whose answer is on disk has to offer the bridge, and the bridge has to
    say what it wrote.
    """

    DESC = ("make a 3D neon snake: 60fps, grid-locked AI food spawning, game-over screen")

    def setUp(self):
        from gamebuilder.core import architecture as arch_lane
        from gamebuilder.tools.adr import AdrTools
        self.ws = make_ws()
        self.arch = arch_lane.validate(arch_lane.defaults(self.DESC), source="default")
        assert self.arch is not None and self.arch.contracts, "fixture: a contract with modules in it"
        arch_lane.ArchStore(self.ws).save(self.arch)
        self.contract_path = self.arch.contracts[0].path
        self.rel = self.contract_path.replace("res://", "")
        self.tools = AdrTools(type("C", (), {"paths": type("P", (), {"workspace": self.ws})()})(),
                              None, None, workspace=self.ws, store=ADRStore(self.ws))

    # ---- drafting ----
    def test_a_decision_renders_from_the_module_it_decides_about(self):
        draft = lane.draft_for(self.arch, [self.rel], feature="grid-movement")
        self.assertTrue(draft, "the contract is the answer; drafting nothing from it is the bug")
        rec, problems = lane.validate({**draft, "author": "engineer", "role": "engineer"}, now=1.0)
        self.assertIsNone(problems or None, problems)
        assert rec is not None
        self.assertTrue(rec.decision and len(rec.decision) >= lane.MIN_DECISION)
        self.assertIn("PlayerController", " ".join([rec.title, rec.context, rec.decision]))
        self.assertTrue(any("architecture.json" in e for e in rec.evidence),
                        "a decision the lane drafted says so in the record a reviewer reads")

    def test_the_rendered_consequences_name_the_instrument_that_can_fail_them(self):
        """Enforceability or refusal, the rule every artefact in this repo obeys."""
        draft = lane.draft_for(self.arch, [self.rel])
        self.assertIn(self.arch.contracts[0].verify, draft["consequences"],
                      "a decision with no verify command is a paragraph about a module")
        if not self.arch.contracts[0].reports:
            self.assertIn("unevidenced", draft["consequences"],
                          "a module that reports nothing owes the loop a report call, and the "
                          "decision must not hide that")

    def test_absence_is_a_named_absence_and_never_a_padded_record(self):
        self.assertEqual(lane.draft_for(None, [self.rel]), {},
                         "no contract is not a licence to invent six sections")
        self.assertEqual(lane.draft_for(self.arch, ["scripts/somebody_elses_file.gd"]), {},
                         "drafting about a file the contract does not own would put words in "
                         "a module's mouth")
        from gamebuilder.tools.base import ToolError
        with self.assertRaises(ToolError) as cm:
            self.tools.write(title="Stray", affects=["scripts/somebody_elses_file.gd"],
                             draft_from_contract=True)
        self.assertEqual(cm.exception.kind, "adr-no-draft")
        self.assertIn('adr_status(action="draft"', cm.exception.hint,
                      "the refusal names the instrument that says what the contract does own")
        self.assertNotIn("there is no .gamebuilder/architecture.json", cm.exception.hint,
                         "a contract that exists but does not cover this file is not a missing "
                         "contract — the two refusals are different facts")
        (self.ws / ".gamebuilder" / "architecture.json").unlink()
        with self.assertRaises(ToolError) as cm2:
            self.tools.write(title="Stray", affects=[self.rel], draft_from_contract=True)
        self.assertEqual(cm2.exception.kind, "adr-no-draft")
        self.assertIn("architecture.json", cm2.exception.hint,
                      "with nothing to draft against, the author is told which absence they hit")

    def test_a_promised_test_file_is_draftable_from_the_module_it_verifies(self):
        """The 2026-12-07 dead-end: the contract's own verify commands name test files it does not own.

        Every module's `verify` promised a test file (`tests/test_main.gd::…`), but a test file is not
        a module, so `contract()` owned none of them — all nine promised test files were unowned, the
        draft bridge returned `{}` for each, and the ADR gate refused every write to the very files the
        contract itself promised. A test file is its module's deliverable, so it is attributed to it.
        """
        import copy
        arch = copy.deepcopy(self.arch)
        arch.contracts[0].verify = "tests/test_player.gd::test_player_moves"
        draft = lane.draft_for(arch, ["tests/test_player.gd"])
        self.assertTrue(draft, "a test file the contract's verify names must be draftable")
        self.assertIn("test deliverable", draft["context"])
        self.assertEqual(draft["affects"], ["tests/test_player.gd"])
        self.assertTrue(any("verify" in e for e in draft["evidence"]),
                        "the record says the draft came from the module's verify command")
        rec, problems = lane.validate({**draft, "author": "engineer", "role": "engineer"}, now=1.0)
        self.assertIsNone(problems or None, problems)
        assert rec is not None
        # …and a test file no verify names is still a named absence, not a padded record.
        self.assertEqual(lane.draft_for(arch, ["tests/test_nobody_promises.gd"]), {})

    def test_the_author_wins_where_it_spoke_and_the_lane_fills_only_the_blanks(self):
        own = ("The HUD polls the score once per frame instead of subscribing, because the score "
               "changes at grid-step rate and a signal storm would reorder input.")
        res = self.tools.write(decision=own, affects=[self.rel], draft_from_contract=True)
        self.assertTrue(res.ok, res.content)
        rec = self.store_get(res.data["id"])
        self.assertEqual(rec.decision, own, "a sentence the role wrote is never overwritten by a "
                                            "sentence the lane rendered")
        self.assertNotIn("decision", res.data["drafted"])
        self.assertIn("context", res.data["drafted"])
        self.assertIn("rendered from the module", res.content,
                      "what the lane wrote on the author's behalf is said, not hidden")

    def store_get(self, id_: str):
        rec = self.tools.store.get(id_)
        assert rec is not None
        return rec

    # ---- the gate, both directions ----
    def test_the_refusal_offers_the_draft_only_when_there_is_something_to_draft_from(self):
        ok, kind, hint = require(ADRStore(self.ws), self.rel, arch=self.arch)
        self.assertFalse(ok)
        self.assertEqual(kind, "adr-missing")
        self.assertIn("draft_from_contract=true", hint)
        self.assertIn(self.rel, hint)
        ok2, kind2, hint2 = require(ADRStore(self.ws), self.rel)          # no contract in hand
        self.assertFalse(ok2)
        self.assertNotIn("draft_from_contract", hint2,
                         "offering a draft that cannot be rendered is a hint that wastes a turn")
        self.assertIn("adr_status", hint2, "and the empty version still names a real door")
        # …and the same refusal when the contract exists but says nothing about this file: the offer
        # would come back `adr-no-draft`, which is a turn spent to learn the gate was lying.
        _ok, _kind, hint3 = require(ADRStore(self.ws), "scripts/somebody_elses_file.gd",
                                    arch=self.arch)
        self.assertNotIn("draft_from_contract", hint3)

    def test_a_drafted_decision_unlocks_the_write_the_gate_refused(self):
        """The loop closed: refused → one call → written. Nothing invented, nothing bypassed."""
        from gamebuilder.core.agent import Agent
        from gamebuilder.tools.adr import AdrTools, specs
        from gamebuilder.tools.base import ToolRegistry, ToolSpec
        from gamebuilder.safety.guard import Guard, Tier
        from gamebuilder.core.session import Session
        cfg = _cfg(self.ws)
        cfg.safety.adr_required = True
        reg = ToolRegistry()
        for n in ("fs_write", "fs_read"):
            reg.register(ToolSpec(n, f"{n} stub", {}, lambda **kw: ToolResult(True, content="ok"),
                                  tier=Tier.WRITE))
        reg.extend(specs(AdrTools(cfg, None, None, workspace=self.ws, store=ADRStore(self.ws))))
        agent = Agent(cfg, client=None, registry=reg, caps=None, jail=None, guard=Guard(),
                      watchdog=None, journal=None, session=Session(self.ws / "s.jsonl"),
                      estimator=None,
                      ctx=type("Ctx", (), {"record_tool_result": lambda *x, **k: None})(),
                      breaker=None)
        agent.allow_only = ["fs_write", "fs_read", "adr_write"]
        first = agent.execute_tool("fs_write", {"path": self.rel, "content": "extends Node"})
        self.assertEqual(first.kind, "adr-missing")
        self.assertIn("draft_from_contract=true", first.hint)
        wrote = agent.execute_tool("adr_write", {"affects": [self.rel], "draft_from_contract": True,
                                                 "decision": ""})
        self.assertTrue(wrote.ok, wrote.content)
        again = agent.execute_tool("fs_write", {"path": self.rel, "content": "extends Node"})
        self.assertTrue(again.ok, again.content)

    def test_the_draft_can_be_read_without_writing_anything(self):
        res = self.tools.status(action="draft", paths=[self.rel])
        self.assertTrue(res.ok)
        self.assertIn("PlayerController", res.content)
        self.assertIn("draft_from_contract=true", res.content, "and it ends by naming the door")
        self.assertEqual(self.tools.store.all(), [],
                         "reading the answer must not file a decision nobody agreed to")
        from gamebuilder.tools.base import ToolError
        with self.assertRaises(ToolError) as cm:
            self.tools.status(action="draft")
        self.assertEqual(cm.exception.kind, "bad-arguments")


# --------------------------------------------------------------------------- bar --
class BarGateTests(unittest.TestCase):
    """The two gates, on two bars, and the reason they are not on the same one."""

    def score(self, bar: str, **kw):
        from gamebuilder.core.quality import Evidence, QualityBar
        ev = Evidence(verify_tool="godot_cli_test",
                      verdict="tests: total=2 passed=2 failed=0 GREEN",
                      tests_passed=2, tests_failed=0, changed_code=4, **kw)
        return QualityBar(bar).assess(ev)

    @staticmethod
    def failed(sc) -> list[str]:
        """Gate names that **blocked** — applied, not passed, and not an advisory (`*`) gate below the
        AAA bar. The distinction is the whole subject of this class, so the helper may not blur it: a
        starred gate is a note, and reading a note as a refusal would make the slice/aaa split
        untestable. Breach *sentences* carry no gate ids by house convention, so grepping those for a
        name would be testing prose rather than the gate."""
        return [g for g in sc.gates if not g.endswith("*") and g not in sc.passed]

    def test_no_decision_blocks_the_commit_at_both_bars(self):
        for bar in ("slice", "aaa"):
            sc = self.score(bar, adr_expected=True, adr_ran=True,
                            adr_missing=["scripts/score.gd"])
            self.assertIn("adr-missing", self.failed(sc), (bar, sc.breaches))
            self.assertFalse(sc.ok, bar)
            self.assertTrue(any("adr_write" in b for b in sc.breaches),
                            "the refusal must name the one call that fixes it")

    def test_a_late_decision_is_a_breach_only_where_the_process_is_AAA(self):
        kw = dict(adr_expected=True, adr_ran=True, adr_after_the_fact=["scripts/score.gd"])
        low = self.score("slice", **kw)
        self.assertNotIn("adr-after-the-fact", self.failed(low),
                         "a late-but-recorded decision may ship at the default bar; the gate that "
                         "prevents it is the write gate, not the bar")
        self.assertIn("adr-after-the-fact", [g.rstrip("*") for g in low.gates],
                      "it is still published and still said, just not blocking")
        high = self.score("aaa", **kw)
        self.assertIn("adr-after-the-fact", self.failed(high), high.breaches)

    def test_an_unreadable_register_is_refused_rather_than_credited(self):
        sc = self.score("slice", adr_expected=True, adr_ran=False, adr_unknown=True)
        self.assertIn("adr-missing", self.failed(sc), sc.breaches)
        self.assertFalse(sc.ok)

    def test_covered_code_passes_both_doors(self):
        for bar in ("slice", "aaa"):
            sc = self.score(bar, adr_expected=True, adr_ran=True, adr_covered=4)
            applied = [g.rstrip("*") for g in sc.gates]
            for name in ("adr-missing", "adr-after-the-fact"):
                self.assertIn(name, applied, (bar, sc.gates))
                self.assertNotIn(name, self.failed(sc), (bar, sc.breaches))

    def test_nothing_is_owed_when_no_code_changed(self):
        sc = self.score("aaa", adr_expected=False)
        for name in ("adr-missing", "adr-after-the-fact"):
            self.assertNotIn(name, [g.rstrip("*") for g in sc.gates],
                             "a gate that does not apply must not appear as a green claim either")

    def test_the_gates_are_published_so_a_brief_can_name_them(self):
        from gamebuilder.core.quality import QualityBar
        demanded = QualityBar("aaa").demands()
        self.assertIn("adr-missing", demanded)
        self.assertIn("adr-after-the-fact", demanded)


# ---------------------------------------------------------------------- its place --
class LanePowerTests(unittest.TestCase):
    """It may refuse, require, score and speak. It may never make a feature pass."""

    def test_the_bar_never_opens_the_register(self):
        src = (Path(lane.__file__).parent / "quality.py").read_text(encoding="utf-8")
        self.assertNotIn("from .adr", src)
        self.assertNotIn("import adr", src)
        # The bar may *mention* the path in prose; what it may not do is open it. A store class, a
        # path join or an `open()` would be the second judge this lane exists to prevent.
        for forbidden in ("ADRStore", "adr.json", "open("):
            self.assertNotIn(forbidden, src,
                             f"{forbidden}: the bar reading the register itself is a second judge of "
                             "one fact, and this repo has been bitten by that three times")

    def test_the_lane_reaches_no_toolkit_and_no_gate(self):
        src = Path(lane.__file__).read_text(encoding="utf-8")
        for forbidden in ("from ..tools", "import registry", "from .quality", "from .evidence",
                          "from .acceptance", "allow_only"):
            self.assertNotIn(forbidden, src, forbidden)

    def test_the_record_grants_nothing_by_being_read(self):
        rec, _ = validate(good_raw(), now=1.0)
        assert rec is not None
        store = ADRStore(make_ws())
        store.save(rec)
        # Nothing in the record's text moves a scope: an ADR that names a tool is prose, not a grant.
        rec.decision = "Use git_milestone and vision_inspect for every change."
        store.save(rec)
        self.assertEqual([a.id for a in store.all()], [rec.id])


class CurrencyTests(unittest.TestCase):
    """A decision is about the bytes it was written for; the register cannot be its own receipt."""

    def test_the_docs_are_regenerated_from_disk_not_from_the_argument(self):
        ws = make_ws()
        store = store_with(good_raw(), ws=ws)
        rec = store.all()[0]
        rec.title = "Rewritten in memory only"
        self.assertNotEqual((ws / "docs" / "adr" / f"{rec.id}.md").read_text(encoding="utf-8"),
                            lane.render(rec),
                            "the page must describe the record that is on disk")

    def test_the_fingerprint_excludes_the_clock_so_a_rerender_is_not_a_new_decision(self):
        ws = make_ws()
        first = store_with(good_raw(), ws=ws, clock=10.0).all()[0]
        again, _ = validate(dict(good_raw(), id=first.id), now=9_000_000.0)
        assert again is not None
        self.assertEqual(first.fingerprint(), again.fingerprint())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
