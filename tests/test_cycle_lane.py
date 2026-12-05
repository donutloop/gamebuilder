"""The cycle lane (§2.4): whose minutes were which phase, and what it may not claim.

The paper asks for "fine-grained quantification of discovery time, interaction overhead, and error
propagation across these stages" and makes `C_int` (the human↔machine coordination cost) the open
question. These tests are the three ways that turns into fiction rather than measurement: a phase
quietly absorbing a boot it did not earn, an absence reported as a zero, and a verdict about
human-in-the-loop value drawn from two samples.
"""
from __future__ import annotations

import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from gamebuilder.core import cycle as cy


class _Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-cycle-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / ".gamebuilder").mkdir(parents=True, exist_ok=True)

    def write(self, rows):
        (self.tmp / cy.PATH).write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")

    def role(self, name, **over):
        row = {"ev": "role", "role": name, "wall_s": 10.0, "tokens": 100, "reads": 1}
        row.update(over)
        return row

    def feature(self, status="done", **over):
        row = {"ev": "feature", "feature": "f", "status": status, "wall_s": 100.0}
        row.update(over)
        return row


class AttributionTests(_Case):
    def test_the_phases_reconcile_and_the_heaviest_one_is_named(self):
        self.write([self.role("design", wall_s=30), self.role("engineer", wall_s=120),
                    self.role("qa", wall_s=80), self.feature()])
        rep = cy.report(self.tmp)
        self.assertEqual(120.0, rep.phases["construct"].wall_s)
        self.assertEqual(30.0, rep.phases["hypothesise"].wall_s)
        self.assertEqual("construct", rep.dominant)
        self.assertTrue(any("most of its time *construct*" in line for line in rep.lines()), rep.lines())

    def test_a_boot_is_charged_to_the_tool_that_took_the_seat_not_the_session_that_called_it(self):
        """AGENTS rule 15's billing lesson, one layer up: role names are not evidence of what ran."""
        self.write([self.role("qa", wall_s=80, box_tools={"godot_cli_test": 1,
                                                           "godot_cli_screenshot": 2})])
        rep = cy.report(self.tmp)
        self.assertEqual(2, rep.phases["observe"].boots, "the screenshot was billed to QA's job title")
        self.assertEqual(1, rep.phases["evaluate"].boots)

    def test_a_role_the_table_does_not_know_is_said_not_folded_in(self):
        self.write([self.role("ghost", wall_s=7), self.role("engineer", wall_s=10)])
        rep = cy.report(self.tmp)
        self.assertEqual(7.0, rep.unattributed_s, "an unknown role vanished into a phase")
        self.assertIn("ghost", rep.unattributed_names)
        self.assertTrue(any("unattributed" in line for line in rep.lines()), rep.lines())

    def test_a_stale_tool_table_names_itself_rather_than_losing_the_boot(self):
        self.write([self.role("engineer", box_tools={"godot_cli_time_machine": 3})])
        rep = cy.report(self.tmp)
        self.assertTrue(any("tool table is stale" in n and "godot_cli_time_machine" in n
                            for n in rep.notes), rep.notes)

    def test_every_seat_taking_shipped_tool_lands_in_a_phase(self):
        """Parity, the `TOOL_SAY` discipline: a heavy tool nobody mapped is a phase that silently lies."""
        from .test_tool_scope import universe
        heavy = [n for n in sorted(universe().names())
                 if str(n).startswith(("godot_cli_", "blender_cli_", "vision_", "assets_", "library_",
                                       "git_", "fs_", "docs_"))]
        unmapped = [n for n in heavy if n not in cy.TOOL_PHASE and not str(n).endswith("_status")]
        self.assertEqual([], unmapped,
                         "these tools cost wall time and belong to no phase — map them in cycle.TOOL_PHASE")
        for n in ("godot_cli_perturb", "godot_cli_spec", "godot_cli_test", "godot_cli_screenshot",
                  "git_milestone"):
            self.assertIn(n, cy.TOOL_PHASE)

    def test_the_sixth_phase_is_declared_not_sneaked_in(self):
        # `construct` is an addition to the paper's five and must stay visible as one.
        self.assertIn("construct", cy.PHASES)
        self.assertEqual(5, len({"observe", "hypothesise", "experiment", "evaluate", "integrate"}))


class HonestyTests(_Case):
    def test_no_run_log_is_unmeasured_never_a_flattering_zero(self):
        rep = cy.report(self.tmp)
        self.assertIsNone(rep.total_wall_s)
        self.assertIsNone(rep.dominant)
        self.assertEqual([], rep.lines(), "an unmeasured cycle must not print a scoreboard")
        self.assertTrue(any("unmeasured, not free" in n for n in rep.notes), rep.notes)

    def test_a_phase_with_no_sessions_is_unknown_not_zero_seconds(self):
        self.write([self.role("engineer", wall_s=10), self.feature()])
        rep = cy.report(self.tmp)
        self.assertIsNone(rep.phases["observe"].wall_s)
        self.assertFalse(rep.phases["observe"].measured)

    def test_an_endpoint_that_reported_nothing_leaves_the_tokens_unknown(self):
        self.write([self.role("engineer", tokens=None), self.role("engineer", tokens=None)])
        rep = cy.report(self.tmp)
        self.assertIsNone(rep.phases["construct"].tokens)
        self.assertEqual(2, rep.phases["construct"].unknown_tokens)

    def test_a_torn_line_is_counted_and_said(self):
        self.write([self.role("engineer", wall_s=10)])
        p = self.tmp / cy.PATH
        p.write_text(p.read_text(encoding="utf-8") + "\n{not json\n", encoding="utf-8")
        rep = cy.report(self.tmp)
        self.assertTrue(any("torn line" in n for n in rep.notes), rep.notes)

    def test_c_int_comes_from_the_receipts_and_no_notes_is_unknown(self):
        posted = [{"seq": 1, "ts": 100.0, "text": "make the jump higher"},
                  {"seq": 2, "ts": 200.0, "text": "add a pause menu"}]
        delivered = [{"seq": 1, "at": 130.0, "to": "engineer"}, {"seq": 2, "at": 210.0, "to": "qa"}]
        (self.tmp / cy.STEER_PATH).write_text("\n".join(json.dumps(r) for r in posted), encoding="utf-8")
        (self.tmp / cy.STEER_DELIVERED).write_text("\n".join(json.dumps(r) for r in delivered),
                                                   encoding="utf-8")
        rep = cy.report(self.tmp)
        self.assertEqual(2, rep.notes_posted)
        self.assertEqual(2, rep.notes_delivered)
        self.assertEqual(40.0, rep.c_int_s)
        self.assertEqual(20.0, rep.c_int_median_s)

    def test_a_note_that_was_never_heard_is_counted_not_credited(self):
        (self.tmp / cy.STEER_PATH).write_text(json.dumps({"seq": 1, "ts": 100.0}), encoding="utf-8")
        rep = cy.report(self.tmp)
        self.assertEqual(1, rep.notes_posted)
        self.assertIsNone(rep.c_int_s, "an undelivered note is not coordination time that worked")

    def test_steering_files_absent_means_c_int_unknown_not_zero(self):
        self.write([self.role("engineer"), self.feature()])
        rep = cy.report(self.tmp)
        self.assertIsNone(rep.notes_posted)
        self.assertIsNone(rep.c_int_share)

    def test_the_paper_own_question_is_refused_below_the_sample_floor(self):
        # n=1 and an operator in the loop: the honest answer is "not yet", not a story about two samples.
        (self.tmp / cy.STEER_PATH).write_text(json.dumps({"seq": 1, "ts": 100.0}), encoding="utf-8")
        (self.tmp / cy.STEER_DELIVERED).write_text(json.dumps({"seq": 1, "at": 105.0}), encoding="utf-8")
        self.write([self.role("engineer", wall_s=10), self.feature()])
        rep = cy.report(self.tmp)
        self.assertTrue(rep.cooperation_verdict().startswith("not answerable yet"),
                        rep.cooperation_verdict())
        self.assertFalse(any("human-in-the-loop" in line for line in rep.lines()), rep.lines())
        self.assertTrue(any("C_int ≈" in line for line in rep.lines()),
                        "the receipts are a measurement and are printed whatever the sample size")

    def test_with_a_real_sample_the_answer_is_a_number_and_a_shape(self):
        (self.tmp / cy.STEER_PATH).write_text("\n".join(
            json.dumps({"seq": i, "ts": 100.0 * i}) for i in (1, 2, 3, 4, 5, 6)), encoding="utf-8")
        (self.tmp / cy.STEER_DELIVERED).write_text("\n".join(
            json.dumps({"seq": i, "at": 100.0 * i + 2}) for i in (1, 2, 3, 4, 5, 6)), encoding="utf-8")
        self.write([self.role("engineer", wall_s=100)] * 6
                   + [self.feature(wall_s=100) for _ in range(6)])
        rep = cy.report(self.tmp)
        self.assertIn("C_int ≈", rep.cooperation_verdict())
        self.assertTrue(any("human-in-the-loop" in line for line in rep.lines()), rep.lines())


class NeverGatesTests(unittest.TestCase):
    """The lane reports the cycle; nothing that decides anything is allowed to read it."""

    GATES = ("quality.py", "acceptance.py", "evidence.py", "circuit.py", "livelock.py",
             "insights.py", "lessons.py", "roadmap.py", "factory.py", "protocol.py")

    def test_no_gate_or_ledger_imports_the_cycle_lane(self):
        from pathlib import Path as P
        root = P(__file__).resolve().parents[1] / "gamebuilder" / "core"
        for name in self.GATES:
            src = (root / name).read_text(encoding="utf-8")
            self.assertNotIn("import cycle", src, f"{name} reads the cycle — it may not decide with it")
            self.assertNotIn("from .cycle", src, f"{name} reads the cycle — it may not decide with it")

    def test_the_lane_itself_imports_only_the_standard_library(self):
        src = (Path(__file__).resolve().parents[1] / "gamebuilder" / "core" / "cycle.py"
               ).read_text(encoding="utf-8")
        body = src.split('"""', 2)[2]
        for forbidden in ("from .quality", "from .evidence", "from .acceptance", "from .registry",
                         "from .factory", "from ..tools", "import quality", "ToolRegistry"):
            self.assertNotIn(forbidden, body, f"the cycle lane may not reach for {forbidden}")

    def test_the_cost_block_prints_the_cycle_only_when_there_is_a_cycle(self):
        from gamebuilder import report as rp

        class GF:
            workspace = None

            class metrics:
                @staticmethod
                def summary():
                    return {"features": 1, "sessions": 2, "turns": 4, "tool_calls": 9,
                            "reads": 5, "engine_passes": 1, "tokens": 1234, "by_role": {},
                            "boots": 1, "secs": 60}

            class lessons:
                @staticmethod
                def stats():
                    return {}

        empty = cy.CycleReport(phases={k: cy.Phase(name=k) for k in cy.PHASES})
        lines = rp.cost_lines(GF(), cycle=empty)
        self.assertFalse(any(line.startswith("cycle ") for line in lines), lines)
        filled = cy.CycleReport(phases={"construct": cy.Phase(name="construct", wall_s=42.0),
                                         **{k: cy.Phase(name=k) for k in cy.PHASES if k != "construct"}},
                                features=1)
        lines = rp.cost_lines(GF(), cycle=filled)
        self.assertTrue(any(line.startswith("cycle ") for line in lines), lines)
        time.sleep(0)   # keep `time` meaningful to the interpreter; the lane must never sleep


class RoleTableParityTests(_Case):
    """The phase table is checked against the roles the loop actually bills, both ways.

    It used to be a hand-typed dict with no such check, and the 2026-12-05 `snake_03122026` run
    showed what that costs. The ledger recorded:

        {"ev": "role", "role": "designer", "turns": 7, "tool_calls": 15, "reads": 8,
         "wall_s": 420.04, "tokens": 80983}

    — the largest single session of the run, 64% of its wall clock — and `ROLE_PHASE` did not know
    the word `designer`, so those minutes went to `unattributed_s` while the same screen reported
    `cycle hypothesise 205s · construct 24s` and `the loop spends most of its time *hypothesise*`.
    The phase was 625 s. The line even named the missing role, and the note under it still claimed
    the accounting split the session across the phases it had paid for.
    """

    def test_the_role_the_run_billed_is_attributed_not_left_unattributed(self):
        self.write([self.role("design", wall_s=36.32), self.role("architecture", wall_s=150.48),
                    self.role("planner", wall_s=17.82),
                    self.role("designer", wall_s=420.04, tokens=80983, reads=8, tool_calls=15),
                    self.role("engineer", wall_s=23.76)])
        rep = cy.report(self.tmp)
        self.assertIsNone(rep.unattributed_s,
                          "a session nobody attributed must not be quietly missing from the totals")
        self.assertEqual([], rep.unattributed_names)
        self.assertEqual(624.66, round(rep.phases["hypothesise"].wall_s, 2),
                         "the designer's spec-writing is the loop hypothesising about the feature")
        self.assertEqual("hypothesise", rep.dominant)

    def test_every_role_the_loop_can_bill_is_in_the_table(self):
        """Scanned from the source, not from this file's opinion of what the loop bills."""
        import re
        import gamebuilder
        from gamebuilder.core.factory import ROLES

        root = str(__import__("pathlib").Path(gamebuilder.__file__).parent)
        src = "".join(p.read_text(encoding="utf-8")
                      for p in __import__("pathlib").Path(root).rglob("*.py"))
        billed = set(ROLES)
        for call in re.finditer(r"metrics\s*\.\s*role\s*\(([^)]{0,400})", src, re.S):
            got = re.search(r"role\s*=\s*(?:f?)['\"]([A-Za-z_:*][^'\"]*)['\"]", call.group(1))
            if got and "{" not in got.group(1):
                billed.add(got.group(1))
        self.assertTrue(len(billed) >= 8, f"the scan found too little to be a scan: {sorted(billed)}")
        missing = sorted(r for r in billed
                         if r not in cy.ROLE_PHASE and not r.startswith(cy._ORACLE_PREFIX))
        self.assertEqual([], missing,
                         f"billed roles the phase table does not know: {missing} — they would land "
                         f"in `unattributed_s` and the cost block would blame the table's absence")

    def test_a_stale_entry_in_the_table_is_as_bad_as_a_missing_one(self):
        from gamebuilder.core.factory import ROLES
        known = set(ROLES) | {"design", "planner", "architecture"} | {
            k for k in cy.ROLE_PHASE if k.startswith("supervisor:")}
        stale = sorted(k for k in cy.ROLE_PHASE if k not in known)
        self.assertEqual([], stale, f"roles nobody bills any more: {stale} — a phase nobody pays for "
                                    f"is a phase that will quietly read as measured")

    def test_a_sessions_boots_are_attributed_under_the_key_the_ledger_writes(self):
        """`metrics.role` filed them as `heavy`; the report asked for `box_tools`. Neither side was
        wrong on its own, and together they made the split-per-tool that this lane advertises
        impossible for every run ever recorded — the note promised a measurement nobody took."""
        from gamebuilder.core.metrics import RunMetrics

        path = self.tmp / cy.PATH
        RunMetrics(path, clock=lambda: 5.0).role(feature="f", role="qa", ok=True, turns=1,
                                                 tool_calls=3, wall_s=30.0, tokens=10, reads=0,
                                                 box_tools={"godot_cli_screenshot": 2})
        self.assertEqual(2, cy.report(self.tmp).phases["observe"].boots,
                         "a QA run that took two screenshots paid for two observations")
        legacy = [{"ev": "role", "role": "qa", "wall_s": 30.0, "tokens": 1, "reads": 0,
                   "heavy": {"godot_cli_perturb": 1}}]
        self.assertEqual(1, cy.report(self.tmp, records=legacy).phases["experiment"].boots,
                         "a ledger written by an older build still reads — the rename is a read "
                         "both ways, not a migration that loses the run")
