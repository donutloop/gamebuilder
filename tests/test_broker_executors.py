"""The broker's oracles meeting their real lanes — where a claim is closed by an instrument.

`tests/test_broker_lane.py` proves the scheduler's *rules* with doubles: cheapest-first ordering,
no repeats, bounded waits, real ratchets. Those fakes are also the reason this file has to exist:
an `ok=True` from a lambda is exactly the fail-open AGENTS.md rule 5 was written against, and
`gamebuilder gaps work` claims the loop can actually settle claims. So everything here is a real
lane over a real project directory:

* the offline scanner settles the structural claim it owns, **with an artefact the ledger can
  re-read** — `ok=True` and nothing on disk is refused here before the ledger ever sees it;
* the scanner *cannot* settle the engine's claim: a free file read looking at an engine-proved gap
  records a receipt and leaves the gap open (`wrong-oracle`), which is the precheck rule wearing a
  scheduler's hat;
* **no `project.godot` is `unknown`, never clean.** The executor's `unknown=True` blocks the gap
  with a reason instead of letting an unread project graduate;
* the engine oracle runs a real `godot --headless` validate under the lane's own seat when the
  binary is on this box, and its artefact is the engine's log — skipped, not faked, when it is not.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder import cli                                       # noqa: E402
from gamebuilder.core.broker import Broker, ExecResult            # noqa: E402
from gamebuilder.core.broker_lanes import WIRED, build_executors  # noqa: E402
from gamebuilder.core.gaps import (BLOCKED, OPEN, SETTLED, GapLedger)  # noqa: E402
from gamebuilder.core.objective import GameIndex                  # noqa: E402
from tests.test_broker_lane import FakeBudget, StubPlan           # noqa: E402

PROJECT_GODOT = """config_version=5

[application]

config/name="BrokerFixture"
run/main_scene="res://scenes/main.tscn"
config/features=PackedStringArray("4.7", "GL Compatibility")

[input]

move_up={
"deadzone": 0.5,
"events": [Object(InputEventKey,"resource_local_to_scene":false,"device":-1,"press_only":false,
"physical_keycode":87,"key_label":0,"unicode":119,"location":0,"modifier":0)]
}
"""

MAIN_TSCN = """[gd_scene load_steps=2 format=3]

[ext_resource type="Script" path="res://scripts/main.gd" id="1_aaa"]

[node name="Main" type="Node2D"]
script = ExtResource("1_aaa")
"""

BROKEN_TSCN = """[gd_scene load_steps=3 format=3]

[ext_resource type="Script" path="res://scripts/main.gd" id="1_aaa"]
[ext_resource type="Texture2D" path="res://assets/missing.png" id="2_bbb"]

[node name="Main" type="Node2D"]
script = ExtResource("1_aaa")
"""

MAIN_GD = """extends Node2D

func _ready() -> void:
\tprint("ready")
"""


def on_disk(ws: Path, evidence: str) -> bool:
    """Resolve an artefact the way `GapLedger` does — as given, under the project, under
    `.gamebuilder/`. A test that resolves it its own way would pass while the ledger refuses."""
    if not evidence:
        return False
    p = Path(evidence)
    return any(q.is_file() and q.stat().st_size > 0 for q in
               (p, ws / evidence, ws / ".gamebuilder" / evidence))


def artefact_path(ws: Path, evidence: str) -> Path:
    for q in (Path(evidence), ws / evidence, ws / ".gamebuilder" / evidence):
        if q.is_file():
            return q
    raise AssertionError(f"no artefact at {evidence!r} under {ws}")


def project(*, broken: bool = False, with_project_file: bool = True) -> Path:
    """A project directory the *offline* lanes can read. `broken` plants the one failure mode
    `--headless --quit` is blind to: a scene whose `[ext_resource]` target does not exist."""
    ws = Path(tempfile.mkdtemp(prefix="gb-broker-lanes-"))
    (ws / "scripts").mkdir(parents=True, exist_ok=True)
    (ws / "scenes").mkdir(parents=True, exist_ok=True)
    if with_project_file:
        (ws / "project.godot").write_text(PROJECT_GODOT, encoding="utf-8")
    (ws / "scripts" / "main.gd").write_text(MAIN_GD, encoding="utf-8")
    (ws / "scenes" / "main.tscn").write_text(BROKEN_TSCN if broken else MAIN_TSCN, encoding="utf-8")
    return ws


class OfflineScanExecutorTests(unittest.TestCase):
    def test_a_clean_project_settles_with_an_artefact_the_ledger_can_reread(self):
        ws = project()
        led = GapLedger(ws / ".gamebuilder")
        gap = led.open("structural", "the tree resolves", oracle="offline-scan",
                       detail="no missing resource anywhere")
        res = build_executors(ws)["offline-scan"](gap)
        self.assertTrue(res.ok, res.note)
        self.assertTrue(res.evidence, "an ok with no artefact is the fail-open, not a pass")
        self.assertTrue(on_disk(ws, res.evidence),
                        f"the executor claims {res.evidence!r}, which is not on disk")
        payload = json.loads(artefact_path(ws, res.evidence).read_text(encoding="utf-8"))
        self.assertEqual(payload["oracle"], "offline-scan")
        settle = led.settle(gap.id, evidence=res.evidence, note=res.note,
                            by_oracle="offline-scan")
        self.assertTrue(settle.ok, settle.reason)
        self.assertEqual(led.gaps[gap.id].status, SETTLED)

    def test_a_broken_scene_is_not_clean_and_opens_one_child_claim_per_problem(self):
        ws = project(broken=True)
        led = GapLedger(ws / ".gamebuilder")
        gap = led.open("structural", "the tree resolves", oracle="offline-scan")
        res = build_executors(ws)["offline-scan"](gap)
        self.assertFalse(res.ok, "a missing [ext_resource] target passed as clean")
        self.assertIn("missing.png", res.note + json.dumps(res.emits))
        self.assertTrue(res.emits, "a scanner that finds a fault and emits no work is a dead end")
        # the children aim at the oracle that can prove the fix, not at the one that found it
        self.assertTrue(all(e[2] == "engine-verify" for e in res.emits),
                        "structural repairs may not be certified by a file read")

    def test_a_free_scan_may_look_at_an_engine_claim_but_may_not_sign_it(self):
        ws = project(broken=True)
        led = GapLedger(ws / ".gamebuilder")
        gap = led.open("boots", "the project boots without engine errors",
                       oracle="engine-verify", detail="verify_exit == 0")
        res = build_executors(ws)["offline-scan"](gap)
        settle = led.settle(gap.id, evidence=res.evidence, note=res.note, by_oracle="offline-scan")
        self.assertFalse(settle.ok)
        self.assertEqual(settle.kind, "wrong-oracle")
        self.assertIn("engine-verify", settle.reason)
        self.assertEqual(led.gaps[gap.id].status, OPEN,
                         "a cheap oracle talked the engine's claim shut")

    def test_no_project_is_unknown_and_never_clean(self):
        ws = project(with_project_file=False)
        led = GapLedger(ws / ".gamebuilder")
        gap = led.open("structural", "the tree resolves", oracle="offline-scan")
        res = build_executors(ws)["offline-scan"](gap)
        self.assertTrue(res.unknown, "a project that cannot be read reported a verdict")
        self.assertFalse(res.ok)
        self.assertIn("no project.godot", res.note)
        step = self._broker(ws, led, executors=["offline-scan"]).step()
        self.assertEqual(step.kind, "unknown", step.note)
        self.assertEqual(led.gaps[gap.id].status, BLOCKED,
                        "an unreadable project left the queue as if it had been checked")
        self.assertTrue(led.gaps[gap.id].note, "blocked with no reason is a hunch")

    def _broker(self, ws: Path, led: GapLedger, executors: list[str],
                index: GameIndex | None = None) -> Broker:
        from gamebuilder.core.objective import ObjectiveBook
        return Broker(ledger=led, book=ObjectiveBook(ws / ".gamebuilder"),
                      plan=StubPlan(afford=("offline",)),
                      executors={k: v for k, v in build_executors(ws).items() if k in executors},
                      index=lambda: index or GameIndex(),
                      budget=FakeBudget(), max_steps=1, max_waits=1, sleep=lambda s: None)


def _glb(indices: list[int], positions: list[tuple[float, float, float]],
         json_block: str = "") -> bytes:
    """A real GLB, byte-for-byte (the same construction `tests/test_assets.py` pins): the audit
    must be able to read the numbers out of it, because an asset it cannot parse is a breach."""
    import struct as _struct

    def chunk(tag: str, payload: bytes) -> bytes:
        pad = (-len(payload)) % 4
        return (_struct.pack("<I", len(payload) + pad) + tag.encode("ascii")
                + payload + b" " * pad)

    bin_payload = b"".join(_struct.pack("<I", i) for i in indices) + b"".join(
        _struct.pack("<fff", *p) for p in positions)
    defaults = ('{"asset":{"version":"2.0","generator":"gb"},"scenes":[{"nodes":[0]}],'
                '"nodes":[{"mesh":0}],"meshes":[{"primitives":[{"attributes":{"POSITION":1},'
                '"indices":0}]}],"accessors":[{"bufferView":0,"componentType":5125,"count":'
                + str(len(indices)) + ',"type":"SCALAR"},{"bufferView":1,"componentType":5126,'
                '"count":' + str(len(positions)) + ',"type":"VEC3","min":[-1,-1,-1],'
                '"max":[1,1,1]}],"bufferViews":[{"buffer":0,"byteOffset":0,"byteLength":'
                + str(len(indices) * 4) + '},{"buffer":0,"byteOffset":' + str(len(indices) * 4)
                + ',"byteLength":' + str(len(positions) * 12) + '}],"buffers":[{"byteLength":'
                + str(len(bin_payload)) + '}]}')
    j = json_block or defaults
    pad = (-len(j)) % 4
    jb = j.encode() + b" " * pad
    total = 8 + len(jb) + len(chunk("BIN\0", bin_payload))
    return (_struct.pack("<3I", 0x46546C67, 2, total) + chunk("JSON", jb)
            + chunk("BIN\0", bin_payload))


class AssetAuditExecutorTests(unittest.TestCase):
    def test_the_numbers_come_out_of_the_files_and_are_written_down(self):
        ws = project()
        assets = ws / "assets"
        assets.mkdir(parents=True, exist_ok=True)
        (assets / "prop.glb").write_bytes(
            _glb([0, 1, 2], [(-1.0, -1.0, 0.0), (1.0, -1.0, 0.0), (0.0, 1.0, 0.0)]))
        led = GapLedger(ws / ".gamebuilder")
        gap = led.open("asset-budget", "props within budget", oracle="asset-audit")
        res = build_executors(ws)["asset-audit"](gap)
        self.assertTrue(on_disk(ws, res.evidence), res.evidence)
        self.assertTrue(res.ok, res.note)
        self.assertIn("asset(s)", res.note)


class EngineVerifyExecutorTests(unittest.TestCase):
    """The only test half that boots the real engine, and it is skipped rather than faked when the
    binary is not on this box (AGENTS.md: a fake may never make a broken lane look green)."""

    @classmethod
    def setUpClass(cls):
        from gamebuilder.detect import find_godot_binary
        found = find_godot_binary(Path(tempfile.mkdtemp()))
        # the detector answers (path, source) — the source is for the doctor's column, not for us
        cls.binary = (found[0] if isinstance(found, tuple) else found) or ""

    def setUp(self):
        # As in `test_ui_lane` (LANE_HEADROOM) and `test_godot_lane`: this box idles at ~10.4 GiB
        # free with the inference server resident, right on the watchdog's 10.0 GiB floor, so an
        # engine pass here is refused by admission control for a reason that is about the *box*,
        # not the project. The guard's own refusal is asserted in the watchdog tests; here we are
        # testing what the engine oracle reports about a project, and it has to be allowed to ask.
        self._saved_floor = os.environ.get("GB_CRITICAL_GIB")
        os.environ["GB_CRITICAL_GIB"] = "1"
        self.addCleanup(self._restore_floor)

    def _restore_floor(self):
        if self._saved_floor is None:
            os.environ.pop("GB_CRITICAL_GIB", None)
        else:
            os.environ["GB_CRITICAL_GIB"] = self._saved_floor

    def _lane(self, ws: Path):
        from gamebuilder.core.broker_lanes import engine_lane as _engine_lane
        lane = _engine_lane(ws)
        if lane is not None:
            self.addCleanup(lane.close)
        return lane

    def test_a_real_validate_pass_settles_the_boots_claim_with_its_log(self):
        if not self.binary or not Path(self.binary).is_file():
            self.skipTest(f"no godot binary on this box ({self.binary!r})")
        from tests.test_godot_lane import imported_project   # noqa: E402 - the shared, imported copy
        root = Path(tempfile.mkdtemp(prefix="gb-broker-engine-"))
        proj = imported_project(root, with_failing_test=False)
        led = GapLedger(proj / ".gamebuilder")
        gap = led.open("boots", "the project boots without engine errors",
                       oracle="engine-verify", detail="verify_exit == 0")
        ex = build_executors(proj, godot=self._lane(proj))["engine-verify"]
        res = ex(gap)
        self.assertTrue(res.ok, f"green fixture came back red: {res.note[:400]}")
        self.assertTrue(res.evidence, "an engine verdict with no log is a sentence, not a pass")
        self.assertTrue(on_disk(proj, res.evidence),
                        f"the engine claims a log at {res.evidence!r} that is not on disk")
        settle = led.settle(gap.id, evidence=res.evidence, note=res.note,
                            by_oracle="engine-verify")
        self.assertTrue(settle.ok, settle.reason)

    def test_a_broken_project_stays_red_however_often_we_ask(self):
        """The control on the retry above: a real defect is red on the second ask as well, so the
        single re-ask cannot wash a failure into a pass."""
        if not self.binary or not Path(self.binary).is_file():
            self.skipTest(f"no godot binary on this box ({self.binary!r})")
        from tests.test_godot_lane import imported_project   # noqa: E402
        root = Path(tempfile.mkdtemp(prefix="gb-broker-broken-"))
        proj = imported_project(root, with_failing_test=False)
        (proj / "scripts" / "broken.gd").write_text("extends Node2D\nfunc _ready() -> void:\n\tvar x =\n",
                                                    encoding="utf-8")
        gap = GapLedger(proj / ".gamebuilder").open("boots", "boots clean", oracle="engine-verify")
        ex = build_executors(proj, godot=self._lane(proj))["engine-verify"]
        first, second = ex(gap), ex(gap)
        self.assertFalse(first.ok, "a parse error validated green")
        self.assertFalse(second.ok, "asking twice turned a red verdict green")
        self.assertTrue((first.note + second.note).strip(), "a red verdict with no diagnosis")

    def test_no_injected_lane_is_an_unknown_never_a_pass(self):
        ws = project()
        led = GapLedger(ws / ".gamebuilder")
        gap = led.open("boots", "the project boots", oracle="engine-verify")
        res = build_executors(ws, godot=None)["engine-verify"](gap)
        self.assertTrue(res.unknown and not res.ok)
        self.assertIn("no engine lane", res.note)


class SchedulerWorkLaneTests(unittest.TestCase):
    """The scheduler's one door: the oracle lane must run the real instruments, respect `steps` as a
    bound, and refuse an unwired oracle by name instead of quietly doing nothing (a no-op that exits
    0 is how a capability gets invented).

    It used to be reached by `gamebuilder gaps work`. The CLI is one command now, so the door is
    `core.broker_lanes.work()` itself — the same object the loop calls, with nothing argparse-shaped
    in the way.
    """

    def run_cli(self, *argv: str) -> tuple[int, str]:
        from gamebuilder.core.broker_lanes import work

        argv = list(argv)
        steps, oracles = 0, []
        for i, a in enumerate(argv):
            if a == "--steps":
                steps = int(argv[i + 1])
            elif a == "--oracle":
                oracles.append(argv[i + 1])
        ws = Path(argv[argv.index("--dir") + 1])
        res = work(ws, oracles=oracles, steps=steps)
        if "--json" in argv:
            # The lane returns facts; the machine rendering is the caller's, and it is rendered from
            # the same dict the human lines were rendered from — one voice, two planes.
            return res.code, json.dumps(res.report, sort_keys=True)
        return res.code, "\n".join(res.lines)

    def test_a_clean_project_leaves_no_free_claim_open(self):
        """Free claims about a clean project must converge: the spine's offline-proved rungs are
        measured, so refill stops asking and the run stops early rather than billing the question."""
        ws = project()
        rc, out = self.run_cli("gaps", "--work", "--dir", str(ws), "--steps", "6",
                               "--oracle", "offline-scan", "--json")
        self.assertEqual(rc, 0, out)
        rep = json.loads(out.strip().splitlines()[-1])
        self.assertGreaterEqual(rep["spine_score"], 0.28, f"a clean project did not climb: {rep}")
        led = GapLedger(ws / ".gamebuilder")
        led.load()
        still_open = [g.subject for g in led.gaps.values()
                      if g.open and g.oracle == "offline-scan"]
        self.assertEqual(still_open, [], f"the free oracle left claims it can answer: {still_open}")
        self.assertTrue(list((ws / ".gamebuilder").rglob("offline-scan-*.json")),
                        "the scanner ran and left nothing behind to audit")

    def test_a_broken_project_is_worked_not_graduated(self):
        """The failure this lane exists to prevent: a project with a missing `[ext_resource]`
        target — which `--headless --quit` passes with exit 0 — must not reach "settled"."""
        ws = project(broken=True)
        rc, out = self.run_cli("gaps", "--work", "--dir", str(ws), "--steps", "6",
                               "--oracle", "offline-scan", "--json")
        self.assertEqual(rc, 0, out)
        rep = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(rep["settled"], 0, f"a broken project was certified by a file read: {rep}")
        led = GapLedger(ws / ".gamebuilder")
        led.load()
        receipts = [a.oracle + " " + a.note for g in led.gaps.values() for a in g.attempts]
        self.assertTrue(any("offline-scan" in r for r in receipts),
                        f"the scanner never reported on the broken tree: {receipts}")
        children = [g for g in led.gaps.values() if "missing.png" in (g.subject + g.detail)]
        self.assertTrue(children, "the fault was seen and no child claim was opened")
        self.assertTrue(all(g.oracle == "engine-verify" for g in children),
                        "a file read queued itself as the prover of its own fix")

    def test_the_run_bills_its_own_oracle_steps(self):
        """"The run bills itself" is only true if the line lands. The broker's per-step billing call
        passed kwargs `RunMetrics.role` never accepted, so it raised TypeError into its own bare
        `except` and the ledger stayed empty for every oracle ever run — the same disease AGENTS.md
        records for the token ration. Reading the JSONL back is the only check that catches it."""
        ws = project()
        rc, _ = self.run_cli("gaps", "--work", "--dir", str(ws), "--steps", "6",
                             "--oracle", "offline-scan")
        self.assertEqual(rc, 0)
        metrics = ws / ".gamebuilder" / "run_metrics.jsonl"
        self.assertTrue(metrics.is_file(), "a scheduler run that billed nothing looks idle")
        lines = [json.loads(x) for x in metrics.read_text(encoding="utf-8").splitlines() if x.strip()]
        billed = [r for r in lines
                  if r.get("ev") == "role" and str(r.get("role", "")).startswith("oracle:")]
        self.assertTrue(billed, f"no oracle step in the cost ledger: {[r.get('ev') for r in lines]}")
        self.assertTrue(any(r.get("tool_calls", 0) >= 1 for r in billed), billed)
        self.assertTrue(any(r.get("reads", 0) >= 1 for r in billed),
                        f"a free instrument billed as a write: {billed}")

    def test_an_engine_oracle_bills_the_seat_it_actually_took(self):
        """The scheduler settles `boots` with a real Godot pass — so the box's bill must show a pass.

        The broker billed an oracle step as `tool_calls=1` and nothing else, so the one lane whose whole
        claim is that everything heavy queues for the single GPU seat reported that it never queued for
        it. The count is sampled from `safety/gpu.py` around the executor, which means the seat itself
        is the witness: an executor that really holds the seat is billed, and one that merely claims to
        have run an engine is not.
        """
        from gamebuilder.core.metrics import RunMetrics
        from gamebuilder.core.objective import ObjectiveBook
        from gamebuilder.safety.gpu import GATE

        ws = project()
        art = ws / ".gamebuilder"
        led, metrics = GapLedger(art), RunMetrics(art / "run_metrics.jsonl")
        led.open("boots", "the project boots without engine errors", oracle="engine-verify")

        def boot(gap):
            with GATE.heavy("godot"):                       # the seat, really taken
                log = art / "godot/logs/validate.log"
                log.parent.mkdir(parents=True, exist_ok=True)
                log.write_text("Godot Engine v4.7.2 — ok\n", encoding="utf-8")
            return ExecResult(ok=True, evidence="godot/logs/validate.log", note="exit 0")

        Broker(ledger=led, book=ObjectiveBook(art), plan=StubPlan(), index=lambda: GameIndex(),
               executors={"engine-verify": boot}, metrics=metrics, sleep=lambda s: None,
               max_steps=2).run()
        lines = [r for r in metrics.events()
                 if r.get("ev") == "role" and str(r.get("role", "")).startswith("oracle:")]
        self.assertTrue(lines, "the scheduler ran an oracle and billed nothing for it")
        self.assertEqual(lines[-1]["engine_passes"], 1,
                         f"a boot the ledger cannot see is a boot nobody can account for: {lines[-1]}")

        # and the free instrument must not be credited with a boot it did not take
        led2 = GapLedger(art)
        led2.open("structure", "no structural errors", oracle="offline-scan")
        Broker(ledger=led2, book=ObjectiveBook(art), plan=StubPlan(), index=lambda: GameIndex(),
               executors={"offline-scan": lambda g: ExecResult(ok=True, note="clean")},
               metrics=metrics, sleep=lambda s: None, max_steps=2).run()
        scans = [r for r in metrics.events()
                 if r.get("ev") == "role" and str(r.get("role", "")).startswith("oracle:offline")]
        self.assertTrue(scans)
        self.assertEqual(scans[-1]["engine_passes"], 0,
                         "a file read billed as an engine pass is the same bug, one door over")

    def test_an_unwired_oracle_is_a_named_refusal_not_a_silent_zero(self):
        ws = project()
        rc, out = self.run_cli("gaps", "--work", "--dir", str(ws), "--oracle", "judge", "--json")
        self.assertEqual(rc, 2, out)
        self.assertIn("not wired", out)
        self.assertIn("judge", out)
        self.assertNotIn("settled 1", out)

    def test_the_step_bound_ends_a_run_that_has_nothing_to_do(self):
        """A bound that only counts work is not a bound: a parked loop used to spin past `--steps`
        until the harness killed it. Here the process must exit on its own."""
        ws = project(with_project_file=False)      # every oracle answers unknown -> nothing runnable
        rc, out = self.run_cli("gaps", "--work", "--dir", str(ws), "--steps", "3",
                               "--oracle", "offline-scan", "--json")
        self.assertEqual(rc, 0, out)
        rep = json.loads(out.strip().splitlines()[-1])
        self.assertLessEqual(rep["loops"], 12, f"--steps was not a bound: {rep}")
        self.assertFalse(rep["settled"], "an unreadable project was settled anyway")


if __name__ == "__main__":
    unittest.main(verbosity=2)
