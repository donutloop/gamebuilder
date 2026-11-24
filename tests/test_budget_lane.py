"""The token ration: is the day's inference a measured budget, or a number somebody liked?

The product promise is a first working version inside 24 hours on a box that is *also* hosting the
Qwen 3.8 instance all day, which makes it an arithmetic problem: the device affords a measured ~45
tok/s for one stream while its memory controller feeds resident weights, so a day affords a finite
number of completion tokens. Two properties, both asserted from the side that would be embarrassing:

* **the run must not discover mid-feature that it is out of inference.** A session that cannot finish
  leaves half-written files and a feature with a burned attempt, so the broker asks before convening
  billed work and the refusal has to *name the number* — a bare "no" sends a loop back to retry the
  same call hoping for a different answer;
* **an unmeasured box gets a smaller plan than it can afford, and says so.** The fallback rate is
  deliberately below what the Spark really does, and the basis string records that nobody measured
  it, because a budget derived from a guess with a decimal point in it is a rumour.

Plus the persistence that makes it a budget at all: a factory restarted at hour 14 must not behave as
though the day's inference had not already been bought.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.core.budget import (DEFAULT_INFERENCE_SHARE, FALLBACK_TOKENS_PER_S,   # noqa: E402
                                     Ration, TokenBudget)


class Cal:
    def __init__(self, tok_s=None, boom=False):
        self.tok_s, self.boom = tok_s, boom

    def estimate(self, kind):
        if self.boom:
            raise RuntimeError("no calibration file")
        return -1.0 if self.tok_s is None else float(self.tok_s)


class PlanTests(unittest.TestCase):
    def test_an_unmeasured_box_is_planned_below_what_it_can_really_do(self):
        total, basis = Ration().plan()
        self.assertLess(total, int(FALLBACK_TOKENS_PER_S * 86_400 * DEFAULT_INFERENCE_SHARE) + 1)
        self.assertIn("unmeasured", basis, "the basis must admit that nobody timed this endpoint")
        self.assertLess(FALLBACK_TOKENS_PER_S, 45.0,
                        "the assumed rate has to sit under the shipping host's ~45 tok/s")

    def test_a_measured_rate_is_used_and_labelled_as_measured(self):
        total, basis = Ration().plan(40.0)
        self.assertEqual(total, int(40.0 * 86_400 * DEFAULT_INFERENCE_SHARE))
        self.assertNotIn("unmeasured", basis)

    def test_an_operator_number_is_honoured_exactly_not_adjusted(self):
        total, basis = Ration(tokens_per_day=250_000).plan(400.0)
        self.assertEqual(total, 250_000)
        self.assertIn("operator-set", basis)

    def test_the_share_is_clamped_because_a_config_typo_is_not_a_license_to_burn_the_day(self):
        self.assertEqual(Ration(inference_share=5.0).plan(10.0)[0], Ration(inference_share=0.8).plan(10.0)[0])
        self.assertLessEqual(Ration(inference_share=0.0).plan(10.0)[0], Ration().plan(10.0)[0])

    def test_a_feature_is_a_twelfth_of_the_day_and_never_below_one_session(self):
        r = Ration(tokens_per_day=120_000)
        self.assertEqual(r.feature_allowance(), 10_000 if 10_000 >= 20_000 else 20_000)
        self.assertGreaterEqual(Ration(tokens_per_day=1).feature_allowance(), 20_000)


class AllowTests(unittest.TestCase):
    def test_a_request_over_the_day_s_ration_is_refused_with_the_number_it_refused_on(self):
        r = Ration(tokens_per_day=10_000)
        ok, why = r.allow(11_000)
        self.assertFalse(ok)
        self.assertIn("11,000", why)
        self.assertIn("10,000", why)
        self.assertEqual(r.refused, 1)

    def test_a_refusal_never_spends_anything(self):
        r = Ration(tokens_per_day=10_000)
        r.allow(50_000)
        self.assertEqual(r.spent, 0, "being told no may not cost tokens")

    def test_the_per_feature_cap_is_measured_per_feature(self):
        r = Ration(tokens_per_day=1_000_000, tokens_per_feature=10_000)
        r.spend(9_000, feature="f1")
        ok, why = r.allow(5_000, feature="f1")
        self.assertFalse(ok)
        self.assertIn("f1", why)
        self.assertIn("free oracle", why, "the refusal should say what to do instead of paying")
        self.assertTrue(r.allow(5_000, feature="f2")[0], "another feature has its own allowance")

    def test_spending_tallies_by_oracle_and_feature(self):
        r = Ration(tokens_per_day=1_000_000)
        r.spend(1_000, oracle="author", feature="f1")
        r.spend(500, oracle="author", feature="f1")
        r.spend(200, oracle="judge", feature="f2")
        self.assertEqual(r.spent, 1_700)
        self.assertEqual(r.by_oracle, {"author": 1_500, "judge": 200})
        self.assertEqual(r.by_feature, {"f1": 1_500, "f2": 200})

    def test_tight_is_a_threshold_on_the_remaining_day_not_on_the_spend(self):
        r = Ration(tokens_per_day=100_000)
        self.assertFalse(r.tight)
        r.spend(88_000)
        self.assertTrue(r.tight, "the last sixth of the day is when free oracles take over")

    def test_remaining_never_goes_negative_however_overspent_the_run_gets(self):
        r = Ration(tokens_per_day=1_000)
        r.spend(5_000)
        self.assertEqual(r.remaining(), 0)

    def test_summary_says_what_the_tokens_bought_not_only_how_many_they_were(self):
        r = Ration(tokens_per_day=100_000)
        r.spend(9_000, oracle="author", feature="f1")
        s = r.summary()
        self.assertIn("9,000", s)
        self.assertIn("author", s)
        self.assertIn("nothing billed yet" if not r.by_oracle else "9,000", s)


class _Disk(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()) / ".gamebuilder"


class BudgetTests(_Disk):
    def test_the_ration_survives_a_restart_because_a_budget_forgets_is_a_budget_forgiven(self):
        b = TokenBudget(self.dir, clock=lambda: 1_000.0)
        b.spend(4_000, oracle="author", feature="f1")
        again = TokenBudget(self.dir, clock=lambda: 1_100.0)
        self.assertTrue(again.load())
        self.assertEqual(again.ration.spent, 4_000)
        self.assertEqual(again.ration.by_feature, {"f1": 4_000})

    def test_a_new_day_resets_the_spend_and_keeps_the_plan(self):
        b = TokenBudget(self.dir, clock=lambda: 1_000.0)
        b.spend(50_000, oracle="author", feature="f1")
        later = TokenBudget(self.dir, clock=lambda: 1_000.0 + 25 * 3600.0)
        later.load()
        self.assertEqual(later.ration.spent, 0, "yesterday's tokens are not today's excuse")
        self.assertEqual(later.ration.tokens_per_day, b.ration.tokens_per_day)

    def test_the_basis_is_written_once_and_quotable(self):
        b = TokenBudget(self.dir, calibration=Cal(40.0), clock=lambda: 5.0)
        line = b.prime()
        self.assertIn("tokens/day", line)
        self.assertIn("measured", line)
        self.assertIn("40 tok/s", b.ration.basis)

    def test_a_calibration_that_explodes_reads_as_unmeasured_rather_than_zero(self):
        b = TokenBudget(self.dir, calibration=Cal(boom=True), clock=lambda: 1.0)
        self.assertIsNone(b.tokens_per_s)
        self.assertGreater(b.ration.day_allowance(), 0, "the plan falls back, it does not collapse")

    def test_a_calibration_reporting_no_samples_is_unknown_not_free(self):
        b = TokenBudget(self.dir, calibration=Cal(None), clock=lambda: 1.0)
        self.assertIsNone(b.tokens_per_s)

    def test_spend_persists_immediately_because_the_next_process_is_the_one_that_must_not_overpay(self):
        b = TokenBudget(self.dir, clock=lambda: 1.0)
        b.spend(1_234, oracle="judge", feature="f9")
        raw = json.loads((b.path).read_text(encoding="utf-8"))
        self.assertEqual(raw["spent"], 1_234)
        self.assertEqual(raw["by_oracle"]["judge"], 1_234)

    def test_an_unwritable_budget_is_a_debug_line_and_never_a_stopped_run(self):
        b = TokenBudget(self.dir, clock=lambda: 1.0)
        (self.dir).mkdir(parents=True, exist_ok=True)
        (b.path).write_text("", encoding="utf-8")
        (b.path).chmod(0o000)
        try:
            self.assertIsInstance(b.spend(10), int)
        finally:
            (b.path).chmod(0o644)

    def test_a_torn_budget_file_starts_fresh_rather_than_crashing(self):
        (self.dir).mkdir(parents=True, exist_ok=True)
        (self.dir / TokenBudget.FILE).write_text("{nope", encoding="utf-8")
        b = TokenBudget(self.dir, clock=lambda: 1.0)
        self.assertEqual(b.ration.spent, 0)
        self.assertTrue(b.allow(1)[0])

    def test_allow_delegates_and_the_refusal_reaches_the_caller_verbatim(self):
        b = TokenBudget(self.dir, clock=lambda: 1.0, tokens_per_day=1_000)
        ok, why = b.allow(5_000)
        self.assertFalse(ok)
        self.assertIn("5,000", why)

    def test_the_overrides_come_from_config_and_ignore_unknown_keys(self):
        b = TokenBudget(self.dir, clock=lambda: 1.0, tokens_per_day=7_777, nonsense="x")
        self.assertEqual(b.ration.tokens_per_day, 7_777)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
