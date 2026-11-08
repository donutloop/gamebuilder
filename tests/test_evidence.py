"""The evidence ledger: can the loop still disbelieve the model after the claim is written down?

M-EVIDENCE is the anti-hallucination gate, and its failure mode is a lie that looks like a log
line. So these tests do not check that records are written — they check the four ways a claim is
not entitled to become a commit:

* nothing on disk behind it ("tests pass", no artefact);
* an artefact that never existed (a path the pass only claimed to write);
* an artefact that changed or vanished after capture (the tamper case);
* a non-zero exit code wearing a green tally as a costume.

Plus the capture seam itself: the record must be produced by the lane that ran the engine pass,
because anything transcribed later is the model's own summary of events.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.config import load_config                                     # noqa: E402
from gamebuilder.core.agent import Agent                                        # noqa: E402
from gamebuilder.core.evidence import Artefact, EvidenceLedger, Record          # noqa: E402
from gamebuilder.core.session import Session                                    # noqa: E402
from gamebuilder.safety.guard import Guard, Tier                                # noqa: E402
from gamebuilder.tools.base import ToolRegistry, ToolResult, ToolSpec           # noqa: E402


def write(path: Path, text: str = "godot_cli_test: 12 passed, 0 failed\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class ArtefactTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-evid-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_path_that_was_never_written_is_recorded_as_missing_not_as_an_empty_hash(self):
        a = Artefact.capture("verify-log", self.tmp / "nope.log")
        self.assertTrue(a.missing)
        self.assertEqual(a.sha256, "")
        self.assertIn("never existed", a.recheck())

    def test_a_file_that_moves_after_capture_is_drift(self):
        p = write(self.tmp / "verify.log")
        a = Artefact.capture("verify-log", p)
        self.assertEqual(a.recheck(), "", "an untouched log is not a problem")
        p.write_text("godot_cli_test: 0 passed, 12 failed\n", encoding="utf-8")
        self.assertIn("changed after capture", a.recheck())
        p.unlink()
        self.assertIn("is gone", a.recheck())

    def test_a_log_that_appears_later_is_still_not_evidence(self):
        """Otherwise a run could commit on a promise and the file could be manufactured afterwards."""
        p = self.tmp / "later.log"
        a = Artefact.capture("verify-log", p)
        write(p)
        self.assertIn("did not exist when the claim was made", a.recheck())


class RecordTests(unittest.TestCase):
    def _rec(self, **kw):
        base = dict(tool="godot_cli_test", exit_code=0, verdict="12 passed", ts=1.0)
        base.update(kw)
        return Record(**base)

    def test_a_claim_with_no_artefact_names_its_own_emptiness(self):
        rec = self._rec()
        self.assertFalse(rec.green)
        self.assertTrue(any("no artefact was captured" in r for r in rec.reasons()))

    def test_a_nonzero_exit_is_never_green_however_green_the_text_reads(self):
        tmp = Path(tempfile.mkdtemp(prefix="gb-evid-"))
        try:
            log = write(tmp / "v.log", "godot_cli_test: 12 passed, 0 failed\n")
            rec = self._rec(exit_code=3, artefacts=[Artefact.capture("verify-log", log)])
            self.assertFalse(rec.green)
            self.assertIn("exited 3", " ".join(rec.reasons()))
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_captured_failing_tally_is_a_refusal_too(self):
        tmp = Path(tempfile.mkdtemp(prefix="gb-evid-"))
        try:
            log = write(tmp / "v.log")
            rec = self._rec(tests_failed=4, artefacts=[Artefact.capture("verify-log", log)])
            self.assertFalse(rec.green)
            self.assertIn("4 failing test(s) captured", " ".join(rec.reasons()))
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-ledger-"))
        self.ledger = EvidenceLedger(self.tmp / "evidence.jsonl")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _rec(self, missing: bool = False) -> Record:
        if missing:
            return Record(tool="godot_cli_validate", exit_code=0, ts=1.0,
                          artefacts=[Artefact.capture("verify-log", self.tmp / "absent.log")])
        log = write(self.tmp / f"v{len(self.ledger.records())}.log")
        return Record(tool="godot_cli_validate", exit_code=0, ts=1.0,
                      artefacts=[Artefact.capture("verify-log", log)])

    def test_ids_are_monotone_and_survive_a_round_trip(self):
        self.assertEqual(self.ledger.append(self._rec()).id, "ev-000001")
        self.assertEqual(self.ledger.append(self._rec()).id, "ev-000002")
        recs = self.ledger.records()
        self.assertEqual([r.id for r in recs], ["ev-000001", "ev-000002"])
        self.assertEqual(recs[0].tool, "godot_cli_validate")
        self.assertTrue(recs[0].artefacts[0].sha256)
        self.assertIsNone(self.ledger.by_sha("deadbeef"))
        self.assertEqual(self.ledger.by_sha(recs[1].sha or "nope"), None)

    def test_binding_a_commit_appends_rather_than_editing(self):
        rec = self.ledger.append(self._rec())
        self.ledger.bind(rec, "a1b2c3d4e5")
        raw = self.ledger.path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(raw), 2, "history is appended; a claim must not be editable in place")
        recs = self.ledger.records()
        self.assertEqual(len(recs), 1, "one claim, last write wins")
        self.assertEqual(recs[0].sha, "a1b2c3d4e5")
        self.assertEqual(self.ledger.by_sha("a1b2c3d").id, recs[0].id)

    def test_a_torn_final_line_skips_itself_without_erasing_the_rest(self):
        self.ledger.append(self._rec())
        with open(self.ledger.path, "a", encoding="utf-8") as fh:
            fh.write('{"id": "ev-000002", "tool": "go')          # no newline, truncated
        recs = self.ledger.records()
        self.assertEqual(len(recs), 1)
        self.ledger.append(self._rec())                          # ids must not be reused
        self.assertEqual(self.ledger.records()[-1].id, "ev-000003")

    def test_audit_reports_the_artefact_that_moved(self):
        good = self.ledger.append(self._rec())
        bad = self.ledger.append(self._rec())
        Path(bad.artefacts[0].path).rename(Path(bad.artefacts[0].path).with_name("renamed.log"))
        results = dict((r.id, problems) for r, problems in self.ledger.audit())
        self.assertEqual(results[good.id], [])
        self.assertTrue(any("gone" in p for p in results[bad.id]), results[bad.id])

    def test_render_says_not_provable_loudly_and_provable_quietly(self):
        good = self.ledger.render(self.ledger.append(self._rec()))
        self.assertIn("✓ every artefact is present", good)
        bad = self.ledger.render(self.ledger.append(self._rec(missing=True)))
        self.assertIn("NOT PROVABLE", bad)
        self.assertIn("never existed", bad)
        self.assertIn("verify-log", bad)


class _Verdict:
    def __init__(self, exit_code=0, log_path="", tests=None, wall_s=2.0):
        self.exit_code, self.log_path, self.wall_s = exit_code, log_path, wall_s
        self.tests = tests
        self.crashes: list[str] = []
        self.monitors: dict[str, float] = {"FPS": 60.0}


class _Tally:
    def __init__(self, passed=12, failed=0):
        self.passed, self.failed = passed, failed


class AgentCaptureTests(unittest.TestCase):
    """The capture must happen in the lane, with the real log under it — not in a summary."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-evid-agent-"))
        self.cfg = load_config(workspace=self.tmp)
        self.log = write(self.tmp / ".gamebuilder" / "logs" / "test.log")
        reg = ToolRegistry()
        reg.register(ToolSpec("godot_cli_test", "stub", {}, self._handler, tier=Tier.HEAVY))
        reg.register(ToolSpec("git_commit", "stub", {}, self._commit, tier=Tier.WRITE))
        self.agent = Agent(self.cfg, client=None, registry=reg, caps=None, jail=None,
                           guard=Guard(), watchdog=None, journal=None,
                           session=Session(self.tmp / "s.jsonl"), estimator=None,
                           ctx=type("Ctx", (), {"record_tool_result": lambda *a, **k: None})(),
                           breaker=None)
        self.agent.role_name = "qa"
        self.agent.ledger = EvidenceLedger(self.tmp / "evidence.jsonl")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _handler(self, **kw):
        return ToolResult(True, content="godot_cli_test: 12 passed, 0 failed",
                          data={"log": str(self.log)},
                          meta={"verdict": _Verdict(exit_code=0, log_path=str(self.log),
                                                    tests=_Tally())})

    def _commit(self, **kw):
        return ToolResult(True, content="committed", data={"sha": "cafe1234"})

    def test_the_pass_is_hashed_at_the_moment_it_verifies(self):
        res = self.agent.execute_tool("godot_cli_test", {})
        self.assertTrue(res.ok)
        rec = self.agent.last_verification()
        self.assertIsNotNone(rec)
        self.assertEqual(rec.tool, "godot_cli_test")
        self.assertEqual(rec.role, "qa")
        self.assertEqual(rec.exit_code, 0)
        self.assertEqual(rec.tests_passed, 12)
        self.assertEqual(rec.metrics, {"FPS": 60.0})
        self.assertEqual(rec.artefacts[0].kind, "verify-log")
        self.assertEqual(self.agent.ledger.check(rec), [])

    def test_a_verify_pass_that_wrote_no_log_is_recorded_and_is_not_green(self):
        self.agent.registry._tools["godot_cli_test"].handler = lambda **kw: ToolResult(
            True, content="all good", data={}, meta={"verdict": _Verdict(log_path="")})
        self.agent.execute_tool("godot_cli_test", {})
        rec = self.agent.last_verification()
        self.assertEqual(rec.artefacts, [])
        self.assertFalse(rec.green)
        self.assertIn("no artefact was captured", " ".join(rec.reasons()))

    def test_a_commit_binds_the_capture_it_was_made_on(self):
        self.agent.execute_tool("godot_cli_test", {})
        self.agent.execute_tool("git_commit", {"message": "feat: jump",
                                               "evidence": "captured by the loop"})
        recs = self.agent.ledger.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0].sha, "cafe1234")
        self.assertEqual(recs[0].tool, "godot_cli_test")

    def test_captures_are_bounded_so_a_long_run_cannot_grow_unbounded(self):
        for _ in range(25):
            self.agent.execute_tool("godot_cli_test", {})
        self.assertLessEqual(len(self.agent.verifications), 20)
        self.assertTrue(all(r.green for r in self.agent.verifications))


if __name__ == "__main__":
    unittest.main(verbosity=2)
