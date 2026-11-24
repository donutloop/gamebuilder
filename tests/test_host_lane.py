"""The host as a scheduler's oracle: does it refuse in sentences, and never invent a number?

The DGX Spark is one GB10 shared by the resident Qwen 3.8 weights, the engine passes and the harness,
so "may I start something" has exactly one honest answerer: the box, right now. Three claims here,
each asserted from both sides:

* **free work is always allowed.** The loop must keep converging while the device is busy; a scheduler
  that waits for a GPU that is 94 % busy with resident weights all day is a loop that never runs;
* **every refusal names the measurement that made it** (`Decision.matched`), because a bare "no" is
  what sends a run back to retry the same call hoping for a different answer;
* **an unreadable probe is unknown, never zero.** `nvidia-smi` answers `N/A` for the unified-memory
  fields on this part; a parser that reads that as `0` would report an idle device and a cold box, and
  the scheduler would act on it.

The fakes here mirror the real binary's habits — including the `N/A` fields and the compute-apps table
that is the only way to see the always-on instance — because a fake that invented a memory figure
would let the scheduler believe a number the shipping host never reports.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.host.dgx import (MAX_CONCURRENT_COMPLETIONS, Calibration, HostProbe,   # noqa: E402
                                  HostState, SparkPlan, _Probe, calibration)

GOOD = dict(board="NVIDIA GB10", arch="aarch64", cores=20, mem_total_gib=121.0,
            mem_available_gib=14.0, psi_some_avg10=1.0, gpu_temp_c=55.0, gpu_util_pct=94.0,
            inference_resident=True, inference_resident_gib=92.0, completions_inflight=0)


class StaticState:
    """A HostProbe-shaped thing that returns one canned snapshot (the plan calls `.state.state()`)."""

    def __init__(self, st):
        self.st = st

    def state(self, force=False):
        return self.st


def state(**kw):
    base = dict(GOOD)
    base.update(kw)
    return HostState(**base)


class Plan(_Probe):
    """Canned hardware, fed through the *real* parsers.

    `_Probe` takes its `run`/`read`/`which` as callables precisely so a test can hand it a fake box
    without re-implementing — and therefore not re-deciding — how `N/A` and the compute-apps table are
    read. A fake that overrides `nvidia()` would be testing itself.
    """

    def __init__(self, *, smi="NVIDIA GB10, 55, 94, 140, 2400\n", apps="1234, 94208\n",
                 meminfo="MemTotal:  125829120 kB\nMemAvailable:  14680064 kB\n",
                 psi="some avg10=1.23 avg60=2.0 avg300=3.0 total=12345\n", has_smi=True,
                 cgroup="max\n", spark_status=""):
        self.nvidia_calls = 0
        self.has_smi = has_smi

        def run(cmd, timeout=4.0):
            joined = " ".join(cmd)
            if "query-compute-apps" in joined:
                return apps
            if "nvidia-smi" in joined:
                self.nvidia_calls += 1
                return smi
            if "spark-cli" in joined:
                return spark_status
            return ""

        def read(path):
            if path.endswith("/proc/meminfo"):
                return meminfo
            if "pressure/memory" in path:
                return psi
            if path.endswith("memory.max"):
                return cgroup
            return ""

        def which(name):
            return f"/usr/bin/{name}" if (has_smi and name == "nvidia-smi") else None

        super().__init__(run=run, read=read, which=which)

    def snapshot(self):
        """Run the real device probe against a fresh state, the way HostProbe does."""
        st = HostState(arch="aarch64", cores=20)
        st.mem_total_gib, st.mem_available_gib, st.psi_some_avg10 = self.mem()
        st.cgroup_limit_gib = self.cgroup_limit_gib()
        self.nvidia(st)
        self.power_mode(st)
        return st


def probe_with(**kw):
    return HostProbe(probe=Plan(**kw), clock=lambda: 0.0, refresh_s=0.0)


class FreeWorkTests(unittest.TestCase):
    def test_offline_work_is_afforded_when_the_box_is_on_fire(self):
        plan = SparkPlan(HostProbe(probe=Plan(), refresh_s=0.0), min_engine_gib=9.0)
        setattr(plan, "state", StaticState(state(mem_available_gib=0.2, gpu_temp_c=99.0,
                                                  psi_some_avg10=99.0, seat_holder="wedged godot",
                                                  completions_inflight=4, inference_resident=False)))
        d = plan.allow("offline")
        self.assertTrue(d.allowed, "free work is how a contended box keeps converging")
        self.assertNotIn("nvidia", d.reason.lower())

    def test_an_unknown_kind_is_refused_rather_than_treated_as_free(self):
        plan = SparkPlan(HostProbe(probe=Plan(), refresh_s=0.0))
        d = plan.allow("summon-gpu")
        self.assertFalse(d.allowed)
        self.assertEqual(d.matched, "kind")


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.plan = SparkPlan(HostProbe(probe=Plan(), refresh_s=0.0))

    def decide(self, d=None):
        setattr(self.plan, "state", StaticState(state(**(d or {}))))
        return self.plan.allow("session")

    def test_a_session_needs_the_weights_resident_not_merely_the_port_open(self):
        d = self.decide({"inference_resident": False, "inference_resident_gib": 0.0})
        self.assertFalse(d.allowed)
        self.assertEqual(d.matched, "compute-apps")
        self.assertIn("not resident", d.reason)

    def test_the_fifth_completion_is_a_refusal_because_max_num_seqs_is_hardware(self):
        d = self.decide({"completions_inflight": MAX_CONCURRENT_COMPLETIONS})
        self.assertFalse(d.allowed)
        self.assertEqual(d.matched, "completions-inflight")

    def test_a_tight_pool_refuses_the_session_by_the_number_it_refused_on(self):
        d = self.decide({"mem_available_gib": 2.0})
        self.assertFalse(d.allowed)
        self.assertEqual(d.matched, "MemAvailable")
        self.assertIn("2.0 GiB", d.reason)

    def test_a_quiet_box_affords_it(self):
        self.assertTrue(self.decide().allowed)


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.plan = SparkPlan(HostProbe(probe=Plan(), refresh_s=0.0), min_engine_gib=9.0,
                              max_psi=40.0, seat_wait_s=240.0)

    def decide(self, d=None, **kw):
        merged = dict(d or {})
        merged.update(kw)
        setattr(self.plan, "state", StaticState(state(**merged)))
        return self.plan.allow("engine")

    def test_a_pass_is_not_started_below_the_memory_floor(self):
        d = self.decide(mem_available_gib=6.0)
        self.assertFalse(d.allowed)
        self.assertEqual(d.matched, "MemAvailable")
        self.assertIn("92 GiB", d.reason, "the refusal should say what is squeezing the pool")

    def test_no_reading_is_not_the_same_as_a_good_reading(self):
        d = self.decide(mem_available_gib=-1.0)
        self.assertFalse(d.allowed)
        self.assertEqual(d.matched, "meminfo")

    def test_thrashing_is_a_refusal(self):
        self.assertEqual(self.decide(psi_some_avg10=70.0).matched, "PSI")

    def test_a_hot_spark_is_left_alone(self):
        d = self.decide(gpu_temp_c=91.0)
        self.assertFalse(d.allowed)
        self.assertEqual(d.matched, "temperature.gpu")

    def test_the_seat_is_never_shared(self):
        d = self.decide(seat_holder="vision frame review")
        self.assertFalse(d.allowed)
        self.assertEqual(d.matched, "seat")
        self.assertIn("vision frame review", d.reason)
        self.assertIn("240", d.reason, "the wait must be stated as bounded")

    def test_an_inference_stream_holds_the_engine_back(self):
        self.assertEqual(self.decide(completions_inflight=1).matched, "completions-inflight")

    def test_a_cool_quiet_box_with_the_seat_free_says_yes(self):
        self.assertTrue(self.decide().allowed)


class WaitTests(unittest.TestCase):
    def test_waits_are_bounded_however_long_the_measured_pass_is(self):
        cal = Calibration(Path(tempfile.mkdtemp()) / "cal.json")
        cal.note("engine", 3_000.0)
        plan = SparkPlan(HostProbe(probe=Plan(), refresh_s=0.0), seat_wait_s=30.0, calibration=cal)
        self.assertLessEqual(plan.wait_s("engine"), 30.0)

    def test_an_unmeasured_box_falls_back_to_a_short_clock(self):
        plan = SparkPlan(HostProbe(probe=Plan(), refresh_s=0.0))
        self.assertGreater(plan.wait_s("engine"), 0.0)
        self.assertEqual(plan.estimate("engine"), -1.0, "unknown is answered as unknown")


class ProbeTests(unittest.TestCase):
    def test_n_a_is_unknown_and_never_zero(self):
        p = Plan(smi="NVIDIA GB10, N/A, N/A, N/A, N/A\n")
        st = HostState()
        p.nvidia(st)
        self.assertEqual(st.gpu_temp_c, -1.0)
        self.assertTrue(st.cold_enough, "an unreadable temperature may not block work, but it may not be 0 °C either")

    def test_the_resident_weights_are_read_out_of_the_compute_apps_table(self):
        st = Plan(apps="999, 94208\n").snapshot()
        self.assertTrue(st.inference_resident)
        self.assertAlmostEqual(st.inference_resident_gib, 92.0, delta=0.5)

    def test_no_compute_apps_is_a_missing_probe_not_an_idle_gpu(self):
        st = Plan(apps="").snapshot()
        self.assertFalse(st.inference_resident)
        self.assertIn("compute-apps", st.missing)

    def test_a_box_without_the_binary_reports_the_missing_probe(self):
        st = Plan(has_smi=False).snapshot()
        self.assertIn("nvidia-smi", st.missing)

    def test_the_state_is_cached_so_a_tool_call_cannot_burn_a_subprocess_each_time(self):
        p = Plan()
        hp = HostProbe(probe=p, clock=lambda: 0.0, refresh_s=30.0)
        hp.state(), hp.state(), hp.state()
        self.assertEqual(p.nvidia_calls, 1)
        hp.state(force=True)
        self.assertEqual(p.nvidia_calls, 2)

    def test_the_board_is_recognised_for_what_it_is(self):
        hp = HostProbe(probe=Plan(), clock=lambda: 0.0, refresh_s=0.0)
        st = hp.state()
        self.assertTrue(st.is_spark)
        self.assertTrue(st.is_dgx, "the loop's whole premise is that this is the box it was built for")

    def test_a_missing_endpoint_reads_as_no_inference_rather_than_zero_utilisation(self):
        hp = HostProbe(probe=Plan(apps=""), clock=lambda: 0.0, refresh_s=0.0)
        st = hp.state()
        self.assertEqual(st.inference_resident_gib, 0.0)
        self.assertFalse(st.inference_resident)

    def test_describe_says_what_the_box_is_doing_in_the_box_s_numbers(self):
        plan = SparkPlan(HostProbe(probe=Plan(), clock=lambda: 0.0, refresh_s=0.0))
        setattr(plan, "state", StaticState(state(completions_inflight=2, seat_holder="godot screenshot")))
        line = plan.describe()
        for frag in ("GB10", "GiB", "resident", "2 streaming", "godot screenshot"):
            self.assertIn(frag, line)

    def test_a_probe_that_raises_cannot_wedge_the_run(self):
        class Angry(Plan):
            def mem(self):
                raise RuntimeError("/proc unreadable")

        hp = HostProbe(probe=Angry(), clock=lambda: 0.0, refresh_s=0.0)
        st = hp.state()          # an unreadable /proc must read as unknown, never as a 0 GiB box
        self.assertEqual(st.mem_available_gib, -1.0)
        self.assertIn("meminfo", st.missing)
        plan = SparkPlan(hp)
        self.assertFalse(plan.allow("engine").allowed, "an invisible box may not be given an engine pass")
        self.assertTrue(plan.allow("offline").allowed, "and it may still be read")


class CalibrationTests(unittest.TestCase):
    def setUp(self):
        self.cal = Calibration(Path(tempfile.mkdtemp()) / "cal.json")

    def test_the_estimate_is_the_median_of_what_this_box_actually_took(self):
        for secs in (30.0, 4.0, 5.0, 200.0, 6.0):
            self.cal.note("engine", secs)
        self.assertIn(self.cal.estimate("engine"), (5.0, 6.0, 30.0))

    def test_an_unmeasured_kind_costs_minus_one_not_zero(self):
        self.assertEqual(self.cal.estimate("boot"), -1.0,
                         "a zero-second estimate makes every plan fit its budget")

    def test_the_store_is_bounded_and_persisted(self):
        for i in range(30):
            self.cal.note("session", float(i))
        self.assertLessEqual(len(self.cal.samples["session"]), 12)
        again = Calibration(self.cal.path)
        self.assertTrue(again.samples.get("session"))

    def test_a_negative_sample_is_not_a_measurement(self):
        self.cal.note("engine", -1.0)
        self.assertEqual(self.cal.estimate("engine"), -1.0)

    def test_one_store_per_artefacts_directory(self):
        c = calibration(Path(tempfile.mkdtemp()) / ".gamebuilder")
        self.assertEqual(c.path.name, Calibration.FILE)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
