"""The parallel test lane's own net — the runner is a scheduler for scarce hardware, so it is
asserted like one: the box lane never overlaps, silence is a failure, a bound is a bound, and a
lane table that lies about the seat fails the run.

These drive the real runner (`scripts/parallel_tests.py`) over synthetic fixture modules in a
temp directory — sleeping modules, a hung module, a module that spawns an engine, a module that
does not even import. Stubbing the scheduler to test the scheduler is the failure mode AGENTS.md
rule 1 was written against.
"""

from __future__ import annotations

import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import parallel_tests as pt          # noqa: E402  (the thing under test, imported by path)


def _write(d: Path, name: str, body: str) -> None:
    (d / name).write_text(body, encoding="utf-8")


HEAD = "import time, unittest\n\n"


class Fixture(unittest.TestCase):
    """One temp tests/ directory per case. The runner is pointed at it two ways — `Plan` for the
    library path, `GB_TESTS_DIR` for the CLI path, because the gates in `main()` are as
    untested as the scheduler is if only one of them is driven."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dir = self.root / "tests"
        self.dir.mkdir(parents=True)
        # A real package, not a namespace package: the repo's own tests/ (with __init__.py) would
        # otherwise win the import and the fixtures would silently not be found.
        (self.dir / "__init__.py").write_text("", encoding="utf-8")
        self.addCleanup(self._tmp.cleanup)
        self._env = dict(os.environ)
        os.environ["GB_TESTS_DIR"] = str(self.dir)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self._env)))

    def plan(self, *, jobs: int = 4, lanes: dict | None = None, timeout: float = 900.0,
             serial: bool = False) -> pt.Plan:
        mods = pt.discover(None, self.dir)
        if lanes is None:
            lanes = {m: {"tests": 1, "engine": 0, "live": 0, "seat": 0} for m, _ in mods}
        return pt.Plan(jobs=jobs, timeout_s=timeout, modules=mods, tests_dir=self.dir,
                       lanes=lanes, serial=serial)

    def offline(self, *names: str) -> dict:
        return {f"tests.{n}": {"tests": 1, "engine": 0, "live": 0, "seat": 0} for n in names}

    def noisy_offline(self, *names: str) -> dict:
        """Below every threshold: a fake-blender spawn and two health probes must not serialise a
        module, or the box lane swallows the suite and the fast lane is a story."""
        return {f"tests.{n}": {"tests": 1, "engine": 4, "live": 0, "seat": 0} for n in names}

    def write_lanes(self, recs: dict) -> None:
        """The lane table is part of the suite directory, so a fixture suite carries its own."""
        (self.dir / "lanes.json").write_text(json.dumps({"schema": 1, "modules": recs},
                                                        sort_keys=True), encoding="utf-8")

    def worker(self, mod: str) -> subprocess.CompletedProcess:
        # stderr merged, exactly as the runner does it: unittest writes its report there, and the
        # trailer has to be parsed out of the same stream the runner parses.
        return subprocess.run([sys.executable, "-W", "ignore::ResourceWarning",
                               str(ROOT / "scripts" / "lane_worker.py"), f"tests.{mod}"],
                              cwd=str(self.root), stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True,
                              env=dict(os.environ, PYTHONPATH=os.pathsep.join(
                                  [str(self.root), str(ROOT)])))


class BoxLaneTests(Fixture):
    def test_the_box_lane_never_overlaps_itself(self):
        # Four heavy modules, 0.6s each, on eight workers: if the scheduler let two of them run
        # together it would be two godot boots on one GB10 seat — the exact thing safety/gpu.py
        # promises cannot happen inside a process, and cannot promise across processes.
        for i in range(4):
            _write(self.dir, f"test_heavy{i}.py", HEAD + f"""

class T(unittest.TestCase):
    def test_slow(self):
        time.sleep(0.6)
""")
        # `engine: 25` is the unit the threshold is stated in (spawns measured by the probe), not
        # a boolean: one version probe is not device work, twenty boots of a real engine are.
        lanes = {f"tests.test_heavy{i}": {"engine": 25, "tests": 1} for i in range(4)}
        t0 = time.monotonic()
        results = pt.run(self.plan(jobs=8, lanes=lanes))
        wall = time.monotonic() - t0
        self.assertEqual(pt.max_lane_concurrency(results, "box"), 1)
        self.assertTrue(all(r.ok for r in results), [r.tail for r in results if not r.ok])
        self.assertGreaterEqual(wall, 4 * 0.6 * 0.8, "the box lane ran in parallel")

    def test_the_light_lane_actually_fans_out(self):
        # The other half of the promise: a "faster" suite that quietly serialised would satisfy
        # every other test here, so concurrency itself is asserted, not assumed.
        for i in range(6):
            _write(self.dir, f"test_fast{i}.py", HEAD + """

class T(unittest.TestCase):
    def test_wait(self):
        time.sleep(0.5)
""")
        results = pt.run(self.plan(jobs=6, lanes=self.offline(
            *[f"test_fast{i}" for i in range(6)])))
        self.assertGreater(pt.max_lane_concurrency(results, "light"), 1)
        self.assertTrue(all(r.ok for r in results), [r.tail for r in results if not r.ok])

    def test_one_seat_acquisition_is_enough_to_be_box(self):
        """`SEAT_LIMIT` is 1 and stays 1: `safety/gpu.py` promises one device pass at a time *inside
        a process*, and the box lane is what keeps that promise across worker processes. A module
        that acquired the seat once must never share the wall clock with another one's godot boot."""
        _write(self.dir, "test_seat.py", HEAD + """

class T(unittest.TestCase):
    def test_hold(self):
        time.sleep(0.3)
""")
        results = pt.run(self.plan(jobs=4, lanes={"tests.test_seat": {"tests": 1, "engine": 0,
                                                                      "live": 0, "seat": 1}}))
        self.assertEqual([r.lane for r in results], ["box"])

    def test_an_unmeasured_module_is_not_trusted_with_the_seat(self):
        # Safe default: absent from the lane table means serial, not "probably offline".
        _write(self.dir, "test_new.py", HEAD + """

class T(unittest.TestCase):
    def test_one(self):
        pass
""")
        results = pt.run(self.plan(jobs=4, lanes={}))
        self.assertEqual(results[0].lane, "box")


class FailureReportingTests(Fixture):
    def test_a_hung_module_is_killed_and_counted_as_a_failure(self):
        _write(self.dir, "test_wedged.py", HEAD + """

class T(unittest.TestCase):
    def test_never_ends(self):
        time.sleep(120)
""")
        t0 = time.monotonic()
        results = pt.run(self.plan(jobs=2, lanes={"tests.test_wedged": {"tests": 1, "engine": 0,
                                                                        "live": 0, "seat": 0}},
                                   timeout=2.0))
        self.assertLess(time.monotonic() - t0, 60, "the bound did not bound")
        self.assertTrue(results[0].timed_out)
        self.assertFalse(results[0].ok)
        # The kill has to take the whole process group: a survivor keeps the device seat busy
        # after the runner has already called it a failure.
        left = subprocess.run(["pgrep", "-f", "test_wedged"], capture_output=True, text=True)
        self.assertEqual(left.stdout.strip(), "", f"wedged worker survived: {left.stdout}")

    def test_a_module_that_dies_before_reporting_is_not_a_skip(self):
        _write(self.dir, "test_broken.py", "import nonexistent_module_xyz\n")
        _write(self.dir, "test_fine.py", HEAD + """

class T(unittest.TestCase):
    def test_one(self):
        pass
""")
        results = pt.run(self.plan(jobs=2, lanes={**self.offline("test_fine"),
                                                  "tests.test_broken": {"tests": 1}}))
        by = {r.module: r for r in results}
        self.assertFalse(by["tests.test_broken"].ok)
        self.assertIn("nonexistent_module_xyz", by["tests.test_broken"].tail,
                      "an unimportable module has to name the import that failed")
        self.assertTrue(by["tests.test_fine"].ok)

    def test_a_failing_module_is_not_allowed_to_be_silent(self):
        _write(self.dir, "test_fails.py", HEAD + """

class T(unittest.TestCase):
    def test_no(self):
        self.assertEqual(1, 2)
""")
        results = pt.run(self.plan(jobs=2, lanes=self.offline("test_fails")))
        self.assertFalse(results[0].ok)
        self.assertIn("AssertionError", results[0].tail)

    def test_captured_output_is_byte_capped(self):
        _write(self.dir, "test_spam.py", HEAD + """

class T(unittest.TestCase):
    def test_flood(self):
        for i in range(200000):
            print("x" * 80)
        self.assertTrue(False)
""")
        plan = self.plan(jobs=2, lanes=self.offline("test_spam"))
        plan.tail_bytes = 1000                       # the cap is the point, not the default
        results = pt.run(plan)
        self.assertLess(len(results[0].tail.encode()), 2048,
                        "an unbounded tail is how a runner turns one chatty module into a 40 MB log")


class LiveCountingTests(Fixture):
    """`live` counts *completions against the resident endpoint*, not connections.

    Three distinctions, all measured rather than declared, because the lane table is trusted:

      * a `GET /v1/models` health probe (what every spawned CLI fires) is not inference;
      * a `POST /v1/chat/completions` **is** — that is what `MAX_NUM_SEQS=4` is scarce for;
      * a completion against a test's own stub on another port is neither: the resident model
        lives on one port, and billing a local fake as the model would serialise the offline
        suite behind a server that competes with nothing.

    `GB_TEST_LIVE_PORT` is the port the probe calls the model's; `GB_TEST_SERVER_PORT` is
    where the fixture actually listens. Making those two differ is most of this test.
    """

    SRV = HEAD + """
import os
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer


class _H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def do_POST(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


class T(unittest.TestCase):
    def test_talk_to_the_endpoint(self):
        port = int(os.environ["GB_TEST_SERVER_PORT"])
        srv = HTTPServer(("127.0.0.1", port), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:" + str(port)
        for _ in range(%d):
            if "%s" == "POST":
                req = urllib.request.Request(base + "%s", data=b"{}", method="POST")
                urllib.request.urlopen(req, timeout=5).read()
            else:
                urllib.request.urlopen(base + "%s", timeout=5).read()
        srv.shutdown()
"""

    def free_port(self) -> int:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            return probe.getsockname()[1]

    def scarce_for(self, *, method: str, path: str, n: int, endpoint_port: int,
                   server_port: int) -> dict:
        os.environ["GB_TEST_LIVE_PORT"] = str(endpoint_port)
        os.environ["GB_TEST_SERVER_PORT"] = str(server_port)
        self.addCleanup(os.environ.pop, "GB_TEST_LIVE_PORT", None)
        self.addCleanup(os.environ.pop, "GB_TEST_SERVER_PORT", None)
        _write(self.dir, "test_endpoint.py", self.SRV % (n, method, path, path))
        results = pt.run(self.plan(jobs=1, lanes=self.offline("test_endpoint")))
        self.assertEqual(len(results), 1)
        return dict(results[0].scarce or {})

    def test_health_probes_are_not_inference(self):
        port = self.free_port()
        scarce = self.scarce_for(method="GET", path="/v1/models", n=6,
                                 endpoint_port=port, server_port=port)
        self.assertEqual(scarce.get("live", 0), 0,
                         f"a GET against the model port was billed as inference: {scarce}")

    def test_a_completion_on_the_endpoint_port_is_inference(self):
        port = self.free_port()
        scarce = self.scarce_for(method="POST", path="/v1/chat/completions", n=3,
                                 endpoint_port=port, server_port=port)
        self.assertGreaterEqual(scarce.get("live", 0), 3,
                                f"three completions and the probe saw none: {scarce}")
        self.assertEqual(
            pt.lane_of("tests.test_endpoint", self.plan(lanes={"tests.test_endpoint": {
                "tests": 1, "engine": 0, "live": 1, "seat": 0}})),
            "box", "one completion is not something to overlap with another one")

    def test_a_stub_on_another_port_is_not_the_model(self):
        server = self.free_port()
        scarce = self.scarce_for(method="POST", path="/v1/chat/completions", n=3,
                                 endpoint_port=server + 1, server_port=server)
        self.assertEqual(scarce.get("live", 0), 0,
                         f"a local stub was billed as the resident model: {scarce}")

    def test_a_table_that_calls_a_completion_module_light_fails_the_run(self):
        port = self.free_port()
        os.environ["GB_TEST_LIVE_PORT"] = str(port)
        os.environ["GB_TEST_SERVER_PORT"] = str(port)
        self.addCleanup(os.environ.pop, "GB_TEST_LIVE_PORT", None)
        self.addCleanup(os.environ.pop, "GB_TEST_SERVER_PORT", None)
        _write(self.dir, "test_endpoint.py", self.SRV % (2, "POST", "/v1/chat/completions",
                                                        "/v1/chat/completions"))
        results = pt.run(self.plan(jobs=1, lanes=self.offline("test_endpoint")))
        self.assertTrue(results[0].touched_scarce,
                        "the table said offline, the module made the model think, nobody "
                        "noticed")


class LaneHonestyTests(Fixture):
    def test_a_light_module_that_takes_the_seat_fails_the_run(self):
        # lanes.json says offline; the module disagrees by spawning an engine. The run is red and
        # says the table is stale — a scheduler that trusts a wrong table is worse than serial.
        _write(self.dir, "test_liar.py", HEAD + """
import subprocess


class T(unittest.TestCase):
    def test_boots_something(self):
        for _ in range(%d):
            subprocess.run(["echo", "b" + "lender", "-b"], capture_output=True)
""" % pt.ENGINE_LIMIT)
        plan = self.plan(jobs=2, lanes={"tests.test_liar": {"tests": 1, "engine": 0, "live": 0,
                                                            "seat": 0}})
        results = pt.run(plan)
        self.assertTrue(results[0].touched_scarce)
        self.assertEqual(results[0].lane, "light",
                         "the record must keep what was scheduled, or the gate that compares "
                         "scheduled-vs-measured has nothing to compare")
        self.write_lanes({"tests.test_liar": {"tests": 1, "engine": 0, "live": 0, "seat": 0}})
        err, out = io.StringIO(), io.StringIO()
        with mock.patch("sys.stderr", err), mock.patch("sys.stdout", out):
            rc = pt.main(["test_liar", "--no-count-check"])
        self.assertEqual(rc, 1)                                  # the gate lives in the CLI too
        self.assertIn("stale", err.getvalue())

    def test_the_count_gate_refuses_a_run_that_billed_the_wrong_number(self):
        _write(self.dir, "test_two.py", HEAD + """

class T(unittest.TestCase):
    def test_a(self):
        pass

    def test_b(self):
        pass
""")
        err1, out1 = io.StringIO(), io.StringIO()
        with mock.patch("sys.stderr", err1), mock.patch("sys.stdout", out1):
            self.assertEqual(pt.main(["test_two", "--expect-count", "999"]), 1)
        self.assertIn("billed 2 tests", err1.getvalue())
        err2, out2 = io.StringIO(), io.StringIO()
        with mock.patch("sys.stderr", err2), mock.patch("sys.stdout", out2):
            self.assertEqual(pt.main(["test_two", "--expect-count", "2"]), 0)

    def test_a_typo_must_not_look_like_a_green_run(self):
        _write(self.dir, "test_real.py", HEAD + """

class T(unittest.TestCase):
    def test_a(self):
        pass
""")
        err, out = io.StringIO(), io.StringIO()
        with mock.patch("sys.stderr", err), mock.patch("sys.stdout", out):
            self.assertEqual(pt.main(["test_rell", "--no-count-check"]), 2)
        self.assertIn("no such test module", err.getvalue())

    def test_probe_wrapping_does_not_change_what_it_measures(self):
        # If installing the probe could alter a verdict, the lane table it writes is fiction.
        mod = "probe_target"
        _write(self.dir, f"{mod}.py", """
import socket, subprocess, sys, unittest


class T(unittest.TestCase):
    def test_spawns_and_sockets(self):
        subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True)
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", 0))
        finally:
            s.close()

    def test_skips_by_choice(self):
        self.skipTest("deliberate")
""")
        plain = subprocess.run([sys.executable, "-m", "unittest", "-v", f"tests.{mod}"],
                               cwd=str(self.root), capture_output=True, text=True,
                               env=dict(os.environ, PYTHONPATH=os.pathsep.join(
                                   [str(self.root), str(ROOT)])))
        wrapped = self.worker(mod)
        self.assertEqual(plain.returncode, wrapped.returncode,
                         (plain.stdout + plain.stderr)[-2000:] + "\n====\n"
                         + wrapped.stdout[-2000:])
        plain_all = plain.stdout + plain.stderr
        ran = re.findall(r"^Ran (\d+) tests?", plain_all, re.M)
        self.assertTrue(ran, plain_all[-2000:])
        wrapped_ran = re.findall(r"^Ran (\d+) tests?", wrapped.stdout, re.M)
        self.assertEqual(ran, wrapped_ran,
                         "the probe changed how many tests ran")
        self.assertRegex(wrapped.stdout, r"##LANE \{")
        self.assertEqual(json.loads(re.search(r"##LANE (\{.*\})", wrapped.stdout).group(1))
                         ["skipped"], 1, "a skipped test must still be billed as skipped")


class ThresholdTests(Fixture):
    def test_a_module_below_the_thresholds_is_not_serialised(self):
        """The other side of the seat rule: a module that boots the *fake* blender a few times and
        says hello to the endpoint twice is offline work. Serialising those would put the whole
        suite back in one queue and `make test` would quietly stop being parallel."""
        names = [f"test_noisy{i}" for i in range(4)]
        for name in names:
            _write(self.dir, f"{name}.py", HEAD + """

class T(unittest.TestCase):
    def test_quick(self):
        time.sleep(0.4)
""")
        results = pt.run(self.plan(jobs=4, lanes=self.noisy_offline(*names)))
        self.assertTrue(all(r.lane == "light" for r in results),
                        "a module under the seat/endpoint thresholds was serialised")
        self.assertGreater(pt.max_lane_concurrency(results, "light"), 1)
        self.assertTrue(all(r.ok for r in results), [r.tail for r in results if not r.ok])


class LaneTableTests(unittest.TestCase):
    """The checked-in measurement has to stay a measurement of *this* tree."""

    def test_every_module_is_measured(self):
        doc = json.loads((ROOT / "tests" / "lanes.json").read_text(encoding="utf-8"))
        self.assertEqual(doc.get("schema"), 1)
        self.assertTrue(doc.get("measured_utc"), "no stamp: nobody knows when this was measured")
        self.assertTrue(doc.get("host"), "a lane table is a fact about one box")
        measured = set(doc["modules"])
        present = {f"tests.{f.stem}" for f in (ROOT / "tests").glob("test_*.py")}
        missing = sorted(present - measured)
        self.assertFalse(missing,
                         f"unmeasured modules would run serially forever: {missing} — run "
                         f"`python3 scripts/parallel_tests.py --calibrate`")

    def test_the_table_agrees_with_itself(self):
        doc = json.loads((ROOT / "tests" / "lanes.json").read_text(encoding="utf-8"))
        for name, rec in doc["modules"].items():
            heavy = pt.is_heavy(rec)
            if rec.get("force_lane") == "light" and heavy:
                self.fail(f"{name} is pinned light while measured to touch the seat")
            if rec.get("force_lane") not in (None, "box", "light"):
                self.fail(f"{name} has an unknown force_lane {rec['force_lane']!r}")

    def test_the_real_suite_is_faster_than_the_serial_one(self):
        # The whole point. Measured on the shipped table, not asserted: if parallelism ever
        # stops paying (everything drifted into the box lane), this says so instead of quietly
        # becoming a slower `make test`.
        doc = json.loads((ROOT / "tests" / "lanes.json").read_text(encoding="utf-8"))
        recs = list(doc["modules"].values())
        heavy = [r for r in recs if pt.is_heavy(r)]
        self.assertLess(len(heavy), len(recs), "every module is box: there is no parallel suite")
        serial_sum = sum(r["seconds"] for r in recs) or 1.0
        box_sum = sum(r["seconds"] for r in heavy)
        self.assertLess(box_sum, serial_sum * 0.8,
                        "the serialised lane holds ~all the wall clock; there is nothing to "
                        "overlap, so `make test` is not actually parallel")
        # and the claim the whole exercise is about, stated as a number rather than a hope
        self.assertLess(box_sum, 300.0,
                        f"the box lane alone is {box_sum:.0f}s; go and make the heavy lane cheaper")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
