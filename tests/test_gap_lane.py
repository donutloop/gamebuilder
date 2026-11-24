"""The gap ledger: does a queue of *claims* keep the promises a role-based plan never had to make?

Scheduling by gap instead of by role buys exactly three properties, and each one is only real if a
machine checks it, because all three are the kind of thing that is comfortable to believe:

* **a settled gap carries the artefact that settled it** — so the tests here try to close a gap with
  a sentence, with a path nobody wrote, and with a file that changed afterwards. All three must be
  refusals. `verify=None` is the case that matters most: the caller that forgets to inject the
  verifier must still not be able to close "the verify pass is green" with "the verify pass is green";
* **only the oracle that owns the claim may close it** — a free file read is allowed to refute an
  engine-proved gap and to emit work, never to certify it (AGENTS.md: the precheck "never makes a
  feature pass"). Without this, escalation is a way to launder a cheap answer into an expensive
  verdict;
* **an identical retry is refused, not run** — with the refusal backed by the receipt that says when
  it was asked, because "we did try that" is a claim that needs its own evidence for an unbounded
  loop to be trustworthy.

Plus the two ways a 24/7 queue dies in practice rather than in review: state that only lives in
memory (so a crash loses the night's plan), and a torn file that reads as an empty queue (so the run
starts inventing work it already did).
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.core.gaps import (OPEN, RETIRED, SETTLED, Attempt, Gap, GapLedger,   # noqa: E402
                                   ORACLES, RETIRED as QUARANTINED, fingerprint)


class _Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / ".gamebuilder"
        self.t = [1_000.0]
        self.led = GapLedger(self.root, clock=lambda: self.t[0])

    def artefact(self, rel: str = "logs/verify.log", text: str = "godot_cli_test: 9 passed\n") -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p


class OpenTests(_Case):
    def test_the_same_question_opens_one_gap(self):
        a = self.led.open("verify", "boot-is-green", oracle="engine-verify")
        b = self.led.open("verify", "boot-is-green", oracle="engine-verify")
        self.assertEqual(a.id, b.id)
        self.assertEqual(len(self.led.gaps), 1)

    def test_the_same_subject_by_another_oracle_is_a_different_gap_because_that_is_escalation(self):
        a = self.led.open("verify", "boot-is-green", oracle="engine-verify")
        b = self.led.open("verify", "boot-is-green", oracle="offline-scan")
        self.assertNotEqual(a.id, b.id, "a different instrument is a different question")

    def test_a_richer_detail_wins_so_the_file_line_survives_a_noisier_reopen(self):
        self.led.open("structural", "scenes/a.tscn", detail="missing res://x.gd", oracle="offline-scan")
        self.led.open("structural", "scenes/a.tscn", detail="short", oracle="offline-scan")
        g = list(self.led.gaps.values())[0]
        self.assertIn("res://x.gd", g.detail)

    def test_a_settled_fact_that_comes_back_is_reopened_with_its_history(self):
        g = self.led.open("tests", "tally", oracle="engine-verify")
        self.artefact()
        self.led.settle(g.id, evidence="logs/verify.log", note="12 passed")
        self.led.open("tests", "tally", oracle="engine-verify")
        again = self.led.gaps[g.id]
        self.assertEqual(again.status, OPEN)
        self.assertIn("reopened", again.note)
        self.assertEqual(again.evidence, "", "a reopened gap may not keep the old proof as if it were new")

    def test_the_catalogue_is_the_only_source_of_cost_and_artefacts(self):
        for name, orc in ORACLES.items():
            self.assertIn(orc.cost, ("offline", "engine", "session"), name)
        self.assertEqual(ORACLES["offline-scan"].cost, "offline")
        self.assertEqual(ORACLES["engine-verify"].cost, "engine")
        self.assertTrue(ORACLES["engine-verify"].artefact,
                        "an engine pass that needs no artefact is the evidence gate removed")
        self.assertFalse(ORACLES["measure"].artefact, "a re-read of the index cannot be required to produce a file")


class SettleHonestyTests(_Case):
    def test_a_sentence_may_not_close_a_gap_whose_oracle_produces_a_file(self):
        g = self.led.open("visual", "frame-is-not-blank", oracle="frame-review")
        s = self.led.settle(g.id, evidence="the frame looks great", note="trust me")
        self.assertFalse(s.ok)
        self.assertEqual(s.kind, "missing-artefact")
        self.assertEqual(g.status, OPEN, "a gap closed by prose is still open")
        self.assertIn("not on disk", s.reason)

    def test_a_path_that_was_never_written_is_refused_rather_than_believed(self):
        g = self.led.open("verify", "green", oracle="engine-verify")
        s = self.led.settle(g.id, evidence="logs/imaginary.log")
        self.assertEqual(s.kind, "missing-artefact")
        self.assertIn("logs/", s.reason, "the refusal must name where the artefact belongs")

    def test_a_real_artefact_closes_it_and_the_name_of_it_is_kept(self):
        g = self.led.open("verify", "green", oracle="engine-verify")
        p = self.artefact()
        s = self.led.settle(g.id, evidence=str(p), note="9 passed")
        self.assertTrue(s.ok)
        self.assertEqual(self.led.gaps[g.id].status, SETTLED)
        self.assertEqual(self.led.gaps[g.id].evidence, str(p))

    def test_an_empty_file_is_not_an_artefact(self):
        g = self.led.open("verify", "green", oracle="engine-verify")
        p = self.artefact("logs/empty.log", "")
        s = self.led.settle(g.id, evidence=str(p))
        self.assertEqual(s.kind, "missing-artefact", "a zero-byte log is how a crashed pass looks")

    def test_a_drifted_artefact_refuses_at_settle_time(self):
        g = self.led.open("visual", "frame", oracle="frame-review")
        p = self.artefact("frames/f.json", '{"blank": false}')
        s = self.led.settle(g.id, evidence=str(p), verify=lambda _p: "changed after capture (hash drifted)")
        self.assertFalse(s.ok)
        self.assertEqual(s.kind, "drift")
        self.assertIn("drifted", s.reason)

    def test_no_verifier_is_not_a_door(self):
        """The specific hole this file was written around: `verify=None` must still mean *evidence*."""
        g = self.led.open("playtest", "feel", oracle="playtest")
        s = self.led.settle(g.id, evidence="playtest says the feel numbers are fine")
        self.assertFalse(s.ok, "the ledger may not be talked into believing a file it cannot see")
        self.assertEqual(s.kind, "missing-artefact")

    def test_only_the_declared_prover_may_close_the_claim(self):
        g = self.led.open("verify", "green", oracle="engine-verify")
        p = self.artefact("logs/scan.txt", "no problems found\n")
        s = self.led.settle(g.id, evidence=str(p), by_oracle="offline-scan")
        self.assertFalse(s.ok)
        self.assertEqual(s.kind, "wrong-oracle")
        self.assertIn("engine-verify", s.reason, "the refusal has to name who can actually prove it")
        self.assertEqual(g.status, OPEN)
        ok = self.led.settle(g.id, evidence=str(p), by_oracle="engine-verify")
        self.assertTrue(ok.ok)

    def test_an_unknown_oracle_blocks_the_gap_instead_of_closing_it(self):
        g = self.led.open("verify", "green", oracle="crystal-ball")
        s = self.led.settle(g.id, evidence="whatever")
        self.assertFalse(s.ok)
        self.assertEqual(s.kind, "unknown-oracle")
        self.assertEqual(self.led.gaps[g.id].status, "blocked")

    def test_settling_a_gap_that_does_not_exist_is_refused_by_name(self):
        self.assertEqual(self.led.settle("verify:deadbeef").kind, "unknown-gap")


class NoRepeatTests(_Case):
    def test_an_identical_retry_is_refused_with_the_receipt_behind_it(self):
        g = self.led.open("verify", "green", oracle="engine-verify")
        self.assertEqual(self.led.refuse_repeat(g, "engine-verify"), "")
        self.led.record(g.id, Attempt(oracle="engine-verify", note="godot exited 1: bad.gd:2"))
        why = self.led.refuse_repeat(g, "engine-verify")
        self.assertIn("already ran", why)
        self.assertIn("bad.gd:2", why, "the refusal must carry what the last attempt learned")
        self.assertIn("escalate", why)

    def test_the_receipts_plane_is_append_only_and_survives_a_state_rewrite(self):
        g = self.led.open("verify", "green", oracle="engine-verify")
        self.led.record(g.id, Attempt(oracle="offline-scan", note="first"))
        self.artefact()
        self.led.settle(g.id, evidence="logs/verify.log")
        self.led.save()
        raw = (self.root / "gaps.jsonl").read_text().splitlines()
        self.assertEqual(len(raw), 1)
        self.assertEqual(json.loads(raw[0])["note"], "first")

    def test_a_torn_receipt_line_is_counted_not_swallowed(self):
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "gaps.jsonl").write_text('{"oracle":"a"}\nnot json\n{"oracle":"b"}\n', encoding="utf-8")
        rows = self.led.receipts()
        self.assertEqual([r["oracle"] for r in rows], ["a", "b"])
        self.assertEqual(self.led.torn, 1)

    def test_attempt_history_keeps_the_first_and_the_latest(self):
        g = self.led.open("verify", "green", oracle="engine-verify")
        for i in range(12):
            self.led.record(g.id, Attempt(oracle=f"o{i}", note=f"n{i}"))
        kept = self.led.gaps[g.id].attempts
        self.assertLessEqual(len(kept), GapLedger.MAX_ATTEMPTS_PER_GAP)
        self.assertEqual(kept[0].note, "n0", "“we have been here before” must survive")
        self.assertEqual(kept[-1].note, "n11", "“this is where we are” must survive")


class QuarantineTests(_Case):
    def test_retire_quarantines_with_a_written_diagnosis_and_never_deletes(self):
        g = self.led.open("feature", "player-movement", oracle="author")
        s = self.led.retire(g.id, "author produced no bytes in two sessions; the input map is the blocker")
        self.assertTrue(s.ok)
        row = self.led.gaps[g.id]
        self.assertEqual(row.status, QUARANTINED)
        self.assertIn("input map", row.note)
        self.assertIn(g.id, self.led.gaps, "a retired gap must still answer “what did the loop give up on”")

    def test_blocking_names_the_condition_that_holds_it_open(self):
        g = self.led.open("asset", "pbr", oracle="asset-audit")
        self.led.block(g.id, "blender is not installed on this host")
        self.assertEqual(self.led.gaps[g.id].status, "blocked")
        self.assertIn("blender", self.led.gaps[g.id].note)
        self.assertNotIn(g, self.led.open_gaps())


class PersistenceTests(_Case):
    def test_the_queue_survives_a_crash_because_mutations_persist_themselves(self):
        """No one calls `save()` on a 24/7 loop's happy path; the plan must be on disk anyway."""
        g = self.led.open("verify", "green", oracle="engine-verify")
        self.led.record(g.id, Attempt(oracle="engine-verify", note="boom"))
        fresh = GapLedger(self.root, clock=lambda: self.t[0])
        self.assertTrue(fresh.load())
        self.assertIn(g.id, fresh.gaps)
        self.assertEqual(fresh.gaps[g.id].attempts[0].note, "boom")
        self.assertEqual(fresh.gaps[g.id].oracle, "engine-verify")

    def test_a_torn_state_file_is_kept_as_evidence_and_the_run_continues(self):
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "gaps.json").write_text("{not json", encoding="utf-8")
        led = GapLedger(self.root, clock=lambda: 1.0)
        self.assertFalse(led.load())
        self.assertTrue((self.root / "gaps.json.corrupt").is_file(),
                        "the bytes are the evidence of what the queue said; they are not debris")
        self.assertEqual(led.torn, 1)

    def test_an_absent_file_is_not_a_torn_one(self):
        self.assertFalse(self.led.load())
        self.assertEqual(self.led.torn, 0)

    def test_a_bad_line_costs_that_line_and_not_the_ledger(self):
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "gaps.json").write_text(json.dumps(
            {"gaps": [{"kind": "verify", "subject": "ok"}, "not-a-dict", 7]}), encoding="utf-8")
        led = GapLedger(self.root)
        self.assertTrue(led.load())
        self.assertEqual(len(led.gaps), 1)
        self.assertEqual(led.torn, 2)


class QueryTests(_Case):
    def test_the_queue_is_read_cheapest_first_so_free_work_is_never_starved(self):
        self.led.open("feature", "movement", oracle="author")
        self.led.open("structural", "broken scene", oracle="offline-scan")
        self.led.open("verify", "green", oracle="engine-verify")
        order = [g.cost for g in self.led.open_gaps()]
        self.assertEqual(order, ["offline", "engine", "session"],
                         f"the box may be busy with inference all day; free work goes first, got {order}")

    def test_the_render_names_the_oracle_and_the_tries_the_operator_can_ask_about(self):
        g = self.led.open("structural", "scenes/levels.tscn missing res://hero.png", oracle="offline-scan")
        self.led.record(g.id, Attempt(oracle="offline-scan", note="named it"))
        line = self.led.render()[0]
        self.assertIn("offline-scan", line)
        self.assertIn("structural", line)
        self.assertIn("tried 1", line)

    def test_stats_adds_up_and_reports_the_torn_lines_too(self):
        a = self.led.open("verify", "a", oracle="engine-verify")
        self.led.open("structural", "b", oracle="offline-scan")
        self.artefact()
        self.led.settle(a.id, evidence="logs/verify.log")
        st = self.led.stats()
        self.assertEqual((st["total"], st["open"], st["settled"]), (2, 1, 1))
        self.assertEqual(st["open_by_cost"], {"offline": 1})


class IdentityTests(unittest.TestCase):
    def test_the_fingerprint_is_stable_and_case_insensitive(self):
        self.assertEqual(fingerprint("Verify", " Boot Is Green "), fingerprint("verify", "boot is green"))
        self.assertNotEqual(fingerprint("verify", "a"), fingerprint("verify", "b"))

    def test_a_gap_roundtrips_through_the_state_file_shape(self):
        g = Gap(kind="visual", subject="frame", oracle="frame-review", feature="f1",
                attempts=[Attempt(oracle="frame-review", note="blank", evidence="f.png")])
        back = Gap.from_dict(g.to_dict())
        self.assertEqual(back.id, g.id)
        self.assertEqual(back.attempts[0].note, "blank")
        self.assertEqual(back.cost, "engine")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
