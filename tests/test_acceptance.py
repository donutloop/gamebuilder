"""Acceptance criteria as data (M-STRUCTURED): the plan's "done" must be answered, not assumed.

The failure this lane exists for is quiet rather than dramatic: a feature ships because its tests
went green, while the criterion the *planner* wrote — "coins increment the score" — was never looked
at. So the assertions here are all about the three ways a tick is not a check:

* nobody answered (dead endpoint, prose instead of JSON, no client) ⇒ no verdict, and the gate says
  "criteria went unanswered" rather than reading silence as consent;
* answered `met: true` with nothing to point at ⇒ not credited;
* answered, but for a *different* criterion list than the ledger holds ⇒ stale, not usable.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gamebuilder.core import acceptance as A                                   # noqa: E402
from gamebuilder.core.quality import Evidence, QualityBar                      # noqa: E402
from gamebuilder.llm.models import ChatResult, Message, Usage                   # noqa: E402


class F:
    """Stand-in for a ledger Feature: the lane only ever reads `id`/`title`/`acceptance`."""

    def __init__(self, fid="f-coins", title="Coin pickup", acceptance="coins increment score; "
                 "sound plays on pickup"):
        self.id, self.title, self.acceptance = fid, title, acceptance


class FakeClient:
    """Answers through `complete()` exactly as `core/factory.py` calls it, and remembers the wire."""

    def __init__(self, reply=None, raises=None):
        self.reply, self.raises = reply, raises
        self.calls: list[dict] = []

    def complete(self, prompt, system="", thinking=None, max_tokens=None, extra=None, **kw):
        self.calls.append({"prompt": prompt, "system": system, "thinking": thinking,
                           "extra": extra or {}})
        if self.raises:
            raise self.raises
        # The shipped reply type, not a lookalike: `.text`, `.usage.total` and `.model` are what the
        # lane actually reads, and a fake with invented field names hides API drift.
        return ChatResult(message=Message.assistant(self.reply if isinstance(self.reply, str) else ""),
                          model="qwen3.8-flash-next",
                          usage=Usage(prompt_tokens=400, completion_tokens=112))


def ok_reply(met=True, evidence="test_coins.gd:test_coin_score", severity="none",
             summary="all criteria checked against the verify log"):
    return json.dumps({
        "criteria": [{"text": "coins increment score", "met": met, "evidence": evidence},
                     {"text": "sound plays on pickup", "met": met, "evidence": evidence}],
        "defects": [] if severity == "none" else [{"summary": "pickup sound never plays",
                                                   "severity": severity,
                                                   "repro": "collect a coin with sound enabled"}],
        "summary": summary})


# ---------------------------------------------------------------------------- criteria parsing
class CriteriaTests(unittest.TestCase):
    def test_the_planners_prose_becomes_one_criterion_per_claim(self):
        got = A.criteria_from(F())
        self.assertEqual(got, ["coins increment score", "sound plays on pickup"])

    def test_no_agreed_criteria_is_not_the_same_thing_as_zero_criteria_passed(self):
        for text in ("", "   ", "see GDD", "n/a", "-"):
            self.assertEqual(A.criteria_from(F(acceptance=text)), [], text)

    def test_the_fingerprint_follows_the_words_not_their_order_of_punctuation(self):
        a = ["coins increment score", "sound plays on pickup"]
        self.assertEqual(A.fingerprint(a), A.fingerprint([c.upper() for c in a]))
        self.assertNotEqual(A.fingerprint(a), A.fingerprint(a[:1]))

    def test_a_criterion_that_is_only_a_tiny_fragment_is_not_a_criterion(self):
        self.assertEqual(A.criteria_from(F(acceptance="ok; -; a; jump")), ["jump"])


# ------------------------------------------------------------------------------ the ask
class AskTests(unittest.TestCase):
    def test_no_client_and_no_answer_are_the_same_answer_none(self):
        self.assertIsNone(A.ask(None, feature=F(), expected=["a"]))
        self.assertIsNone(A.ask(object(), feature=F(), expected=["a"]))

    def test_a_feature_with_no_criteria_is_never_asked_about(self):
        c = FakeClient(reply=ok_reply())
        self.assertIsNone(A.ask(c, feature=F(acceptance="see GDD"), expected=[]))
        self.assertEqual(c.calls, [], "asking about nothing costs tokens and proves nothing")

    def test_the_request_is_strict_schema_and_thinking_off(self):
        c = FakeClient(reply=ok_reply())
        A.ask(c, feature=F(), expected=A.criteria_from(F()),
              verdict="godot_cli_test: 12 passed, 0 failed")
        call = c.calls[0]
        self.assertIs(call["thinking"], False)
        rf = call["extra"]["response_format"]
        self.assertEqual(rf["type"], "json_schema")
        self.assertTrue(rf["json_schema"]["strict"])
        self.assertEqual(rf["json_schema"]["schema"], A.CRITERIA_SCHEMA)
        self.assertIn("coins increment score", call["prompt"],
                      "the criteria must be named in the prompt, not implied")
        self.assertIn("12 passed", call["prompt"],
                      "the verify output is what it must judge against, in the prompt")
        self.assertIn("You did not write this feature", call["system"])

    def test_the_schema_leaves_no_room_for_extra_fields_or_free_form_severity(self):
        s = A.CRITERIA_SCHEMA
        self.assertTrue(s["additionalProperties"] is False and "criteria" in s["required"])
        defect = s["properties"]["defects"]["items"]
        self.assertEqual(defect["properties"]["severity"]["enum"], list(A.SEVERITIES))
        self.assertTrue(defect["additionalProperties"] is False)

    def test_a_dead_endpoint_produces_no_verdict_rather_than_a_polite_default(self):
        self.assertIsNone(A.ask(FakeClient(raises=ConnectionError("down")),
                               feature=F(), expected=["a"]))
        for junk in ("", "looks done to me!", "{not json", '{"criteria": "nope"}', "[1,2]",
                     '{"criteria": []}'):
            self.assertIsNone(A.ask(FakeClient(reply=junk), feature=F(),
                                    expected=["a"]), junk)

    def test_a_met_criterion_needs_something_to_point_at(self):
        rep = A.ask(FakeClient(reply=ok_reply(met=True, evidence="")),
                    feature=F(), expected=A.criteria_from(F()))
        self.assertIsNotNone(rep)
        self.assertEqual(rep.met, 0, "an unevidenced tick is the model agreeing with itself")
        self.assertEqual(rep.unmet, 2)

    def test_a_real_answer_carries_the_numbers_and_the_provenance(self):
        rep = A.ask(FakeClient(reply=ok_reply()), feature=F(), expected=A.criteria_from(F()))
        self.assertEqual((rep.met, rep.unmet, rep.unevaluated), (2, 0, 0))
        self.assertEqual(rep.model, "qwen3.8-flash-next")
        self.assertEqual(rep.tokens, 512)
        self.assertEqual(rep.expected_fp, A.fingerprint(A.criteria_from(F())))

    def test_an_unknown_severity_degrades_to_minor_rather_than_to_no_defect(self):
        blob = json.dumps({"criteria": [{"text": "coins increment score", "met": True,
                                         "evidence": "test_x"}],
                           "defects": [{"summary": "stutter", "severity": "catastrophic",
                                        "repro": ""}],
                           "summary": ""})
        rep = A.ask(FakeClient(reply=blob), feature=F(), expected=["coins increment score"])
        self.assertEqual(rep.defects[0].severity, "minor")
        self.assertFalse(rep.blocking, "an unrecognised severity is not a licence to block…")

    def test_missing_rows_are_reported_as_never_answered(self):
        blob = json.dumps({"criteria": [{"text": "coins increment score", "met": True,
                                         "evidence": "test_x"}],
                           "defects": [], "summary": ""})
        rep = A.ask(FakeClient(reply=blob), feature=F(), expected=A.criteria_from(F()))
        self.assertEqual((rep.met, rep.unevaluated), (1, 1))
        self.assertTrue(A.breaches(rep, A.criteria_from(F())),
                        "one criterion silently dropped must not read as a pass")


# --------------------------------------------------------------------------- storing
class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-accept-"))

    def test_a_report_survives_the_round_trip_with_its_numbers(self):
        rep = A.ask(FakeClient(reply=ok_reply()), feature=F(), expected=A.criteria_from(F()))
        p = A.write_report(self.tmp, rep)
        self.assertTrue(p.is_file())
        self.assertEqual(p.parent, self.tmp / A.ACCEPTANCE_DIR)
        back = A.load_report(self.tmp, F().id)
        self.assertEqual(back.expected_fp, rep.expected_fp)
        self.assertEqual(back.met, 2)
        self.assertEqual(A.summarise(back, A.criteria_from(F())), "acceptance · 2/2 met")

    def test_no_temporary_file_is_left_behind(self):
        rep = A.ask(FakeClient(reply=ok_reply()), feature=F(), expected=A.criteria_from(F()))
        A.write_report(self.tmp, rep)
        self.assertEqual(list((self.tmp / A.ACCEPTANCE_DIR).glob("*.tmp")), [])

    def test_a_corrupt_verdict_reads_as_absent_rather_than_as_passing(self):
        A.write_report(self.tmp, A.ask(FakeClient(reply=ok_reply()), feature=F(),
                                       expected=A.criteria_from(F())))
        p = A.path_for(self.tmp, F().id)
        p.write_text("{ \"criteria\": [", encoding="utf-8")
        self.assertIsNone(A.load_report(self.tmp, F().id))
        self.assertFalse(A.is_current(self.tmp, F().id, A.criteria_from(F())))
        self.assertTrue(A.breaches(None, A.criteria_from(F())))

    def test_a_report_is_only_valid_for_the_words_it_answered(self):
        expected = A.criteria_from(F())
        A.write_report(self.tmp, A.ask(FakeClient(reply=ok_reply()), feature=F(), expected=expected))
        self.assertTrue(A.is_current(self.tmp, F().id, expected))
        # the operator reworded the criterion; yesterday's verdict cannot answer today's claim
        self.assertFalse(A.is_current(self.tmp, F().id, expected + ["pause menu works"]))
        rep = A.load_report(self.tmp, F().id)
        self.assertIn("different criterion list", " ".join(A.breaches(rep, expected + ["x"])))

    def test_a_feature_id_that_is_not_a_filename_cannot_escape_the_directory(self):
        p = A.path_for(self.tmp, "../../etc/passwd")
        self.assertEqual(p.parent, self.tmp / A.ACCEPTANCE_DIR)
        self.assertNotIn("..", p.name)


# ------------------------------------------------------------------------------ gating
class BreachTests(unittest.TestCase):
    def test_no_criteria_means_the_gate_has_nothing_to_say(self):
        self.assertEqual(A.breaches(None, []), [])

    def test_no_report_names_the_count_it_failed_to_check(self):
        got = A.breaches(None, ["a", "b", "c"])
        self.assertEqual(len(got), 1)
        self.assertIn("3 acceptance criteria", got[0])
        self.assertIn("nobody checked them", got[0])

    def test_a_blocking_defect_is_named_with_its_repro(self):
        rep = A.ask(FakeClient(reply=ok_reply(severity="blocking")), feature=F(),
                    expected=A.criteria_from(F()))
        got = " | ".join(A.breaches(rep, A.criteria_from(F())))
        self.assertIn("blocking defect", got)
        self.assertIn("pickup sound never plays", got)
        self.assertIn("collect a coin with sound enabled", got)

    def test_major_is_blocking_too_because_half_a_feature_is_not_a_feature(self):
        rep = A.ask(FakeClient(reply=ok_reply(severity="major")), feature=F(),
                    expected=A.criteria_from(F()))
        self.assertTrue(A.breaches(rep, A.criteria_from(F())))

    def test_a_green_answer_has_no_breaches(self):
        rep = A.ask(FakeClient(reply=ok_reply()), feature=F(), expected=A.criteria_from(F()))
        self.assertEqual(A.breaches(rep, A.criteria_from(F())), [])


class QualityGateTests(unittest.TestCase):
    def base(self, **kw) -> Evidence:
        ev = Evidence(verify_tool="godot_cli_test", verdict="12 passed, 0 failed",
                      tests_passed=12, tests_failed=0, changed_code=2,
                      acceptance_expected=2)
        for k, v in kw.items():
            setattr(ev, k, v)
        return ev

    def bar(self):
        return QualityBar("slice")

    def test_criteria_nobody_answered_are_a_breach_not_a_note(self):
        sc = self.bar().assess(self.base(acceptance_reviewed=False, acceptance_unevaluated=2,
                                         acceptance_unmet=2))
        self.assertFalse(sc.ok)
        self.assertTrue(any("acceptance criteria" in b for b in sc.breaches), sc.breaches)

    def test_criteria_answered_without_evidence_are_the_same_breach(self):
        sc = self.bar().assess(self.base(acceptance_reviewed=True, acceptance_met=0,
                                         acceptance_unmet=2))
        self.assertFalse(sc.ok)
        self.assertTrue(any("ticked without evidence" in b for b in sc.breaches), sc.breaches)

    def test_a_blocking_defect_refuses_even_when_every_criterion_was_ticked(self):
        sc = self.bar().assess(self.base(acceptance_reviewed=True, acceptance_met=2,
                                         acceptance_blocking=1))
        self.assertFalse(sc.ok)
        self.assertTrue(any("blocking defect" in b for b in sc.breaches), sc.breaches)

    def test_a_feature_with_no_agreed_criteria_is_not_blocked_by_this_gate(self):
        ev = Evidence(verify_tool="godot_cli_test", verdict="12 passed, 0 failed",
                      tests_passed=12, tests_failed=0, changed_code=2)
        sc = self.bar().assess(ev)
        self.assertTrue(sc.ok, sc.breaches)
        self.assertNotIn("acceptance", " ".join(sc.passed + sc.breaches))

    def test_a_clean_answer_passes_and_is_counted_in_the_score(self):
        sc = self.bar().assess(self.base(acceptance_reviewed=True, acceptance_met=2))
        self.assertTrue(sc.ok, sc.breaches)
        self.assertIn("acceptance", sc.passed)


if __name__ == "__main__":
    unittest.main()
