"""The diversity instrument: does the loop notice that it only ever looks at one corner of the game?

§3.5's warning about the outer loop — a closed system "may self-narrow, converging on locally familiar
patterns rather than exploring the wider space", invisibly from inside — is the one failure mode of an
unattended factory that no other ledger in this repo can see. `run_metrics.jsonl` says *how much* was
spent; nothing said *on what*. These tests are the difference between that sentence being an
intuition and being an instrument, and the two directions that matter are both checked: a run that
re-forced one property twelve times must be caught, and a run that spread out must not be accused.
"""
from __future__ import annotations

import itertools
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from gamebuilder import report as rp                                          # noqa: E402
from gamebuilder.core import diversity as dv                                   # noqa: E402


def _scan(nodes, actions=(), scenes=1):
    """A stand-in for `ProjectScan` big enough to give a denominator worth disagreeing with."""
    store = {}
    for i in range(max(1, scenes)):
        store[f"res://scenes/s{i}.tscn"] = SimpleNamespace(
            nodes=[SimpleNamespace(path=p, props=dict(pr)) for p, pr in nodes])
    return SimpleNamespace(scenes=store, scripts={"res://a.gd": None, "res://b.gd": None},
                           input_actions={a: {} for a in actions}, has_project=True)


_SEQ = itertools.count()


def _capture(workspace, *, lever="Player.pitch_scale", seed=1, scene="res://scenes/main.tscn",
             observables=("score",), name=None, action=None, torn=False) -> Path:
    """One perturb artefact, in the shape the lane writes and the ledger believes.

    Named by a monotonic counter rather than a hash of the lever: two levers colliding modulo the
    filename's alphabet silently overwrote one another's capture, and a test that writes eight files and
    asserts on nine is a test of the fixture's luck.
    """
    d = Path(workspace) / ".gamebuilder" / "perturb"
    d.mkdir(parents=True, exist_ok=True)
    stem = (name or f"cap-{seed}-{next(_SEQ)}").replace(".json", "")
    art = d / f"{stem}.json"
    if torn:
        art.write_text("{not json", encoding="utf-8")
        return art
    node, _, prop = lever.partition(".")
    rec = {"id": "c1", "kind": "input_effect" if action else "property_effect",
           "observable": observables[0] if observables else "score", "applied": True}
    if action:
        rec["action"] = action
    else:
        rec["node"], rec["property"] = node, prop
    bag = {o: [0, 0, 1, 1, 2, 2] for o in observables}
    art.write_text(json.dumps({
        "kind": "perturb", "scene": scene, "seed": seed, "subject_fp": "fp:1:x",
        "arms": [{"id": "c1", "kind": rec["kind"], "node": node, "property": prop,
                  "action": action, "arms": {"baseline": {"observed": bag, "values": bag}}}],
        "verdicts": [{"id": "c1", "state": "held", "observable": o} for o in observables],
    }), encoding="utf-8")
    return art


class QuietWhenYoungTests(unittest.TestCase):
    def test_an_untouched_project_is_not_accused_and_is_not_a_zero(self):
        with tempfile.TemporaryDirectory() as ws:
            a = dv.report(ws, scan=False)
            self.assertEqual(a.captures, 0)
            self.assertEqual([], a.narrowing(), "nothing has been probed: 'you are narrowing' is a lie")
            self.assertEqual("", dv.note(a), "an operator who has run one feature gets no wallpaper")
            said = dv.summarise(a)
            self.assertIn("nothing has been captured yet", said)
            self.assertTrue(any("unknown" in m for m in a.missing),
                            "an absent capture directory is unknown, never '0 probed': %s" % a.missing)

    def test_the_lane_input_file_is_not_a_capture(self):
        # `claims.json` sits in the same directory and is the lane's *question list*; counting it as an
        # observation would inflate every coverage figure by the size of the plan.
        with tempfile.TemporaryDirectory() as ws:
            d = Path(ws) / ".gamebuilder" / "perturb"
            d.mkdir(parents=True)
            (d / "claims.json").write_text(json.dumps({"claims": []}), encoding="utf-8")
            self.assertEqual(dv.report(ws, scan=False).captures, 0)


class NarrowingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gb-diverse-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.nodes = [(f"Main/N{i}", {f"p{i}": 1.0}) for i in range(12)]

    def test_twelve_boots_on_one_lever_are_named_with_their_number(self):
        for i in range(12):
            _capture(self.tmp, lever="Player.pitch_scale", seed=100 + i,
                     observables=("score", "distance"))
        a = dv.report(self.tmp, scan=_scan(self.nodes))
        self.assertEqual(12, a.boots)
        self.assertEqual({"Player.pitch_scale": 12}, a.levers)
        self.assertEqual(1.0, a.concentration())
        self.assertEqual(0.0833, a.coverage())
        said = "; ".join(a.narrowing())
        self.assertIn("12 of 12 perturbation boots forced one lever", said)
        self.assertIn("1 of 12 forceable levers", said)
        self.assertIn("8%", said)

    def test_a_run_that_spread_out_is_not_called_narrow(self):
        # The other half of the assertion: a threshold that fires on healthy behaviour is noise, and
        # noise on the one line that is supposed to be a finding kills the line.
        for i in range(12):
            _capture(self.tmp, lever=f"Main.N{i % 8}.p{i % 8}", seed=200 + i,
                     observables=("score", "fuel"))
        a = dv.report(self.tmp, scan=_scan(self.nodes))
        self.assertEqual([], a.narrowing(), a.narrowing())
        self.assertGreater(len(a.levers), 5, a.levers)

    def test_three_boots_on_one_lever_is_a_focus_not_a_habit(self):
        for i in range(3):
            _capture(self.tmp, lever="Player.pitch_scale", seed=300 + i)
        a = dv.report(self.tmp, scan=_scan(self.nodes))
        self.assertEqual([], a.narrowing(), "below MIN_BOOTS the share is arithmetic, not a pattern")

    def test_one_seed_repeated_is_said_because_the_answer_cannot_be_about_variability(self):
        for i in range(9):
            _capture(self.tmp, lever=f"Main.N{i}.p{i}", seed=7)
        said = "; ".join(dv.report(self.tmp, scan=_scan(self.nodes)).narrowing())
        self.assertIn("every one of the 9 forcing boots used seed 7", said)

    def test_the_one_scene_habit_is_named_against_the_scenes_that_exist(self):
        for i in range(9):
            _capture(self.tmp, lever=f"Main.N{i}.p{i}", seed=40 + i,
                     scene="res://scenes/arena.tscn")
        said = "; ".join(dv.report(self.tmp, scan=_scan(self.nodes, scenes=3)).narrowing())
        self.assertIn("all 9 captures are from `res://scenes/arena.tscn`", said)
        self.assertIn("3 scenes exist", said)

    def test_an_action_counts_as_a_lever_the_loop_could_pull(self):
        _capture(self.tmp, action="jump", seed=1)
        a = dv.report(self.tmp, scan=_scan(self.nodes, actions=("jump", "crouch")))
        self.assertIn("action:jump", a.levers)


class UnknownDenominatorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gb-diverse-unknown-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_no_scan_means_unknown_never_an_accusation_and_never_a_percent(self):
        for i in range(12):
            _capture(self.tmp, lever="Player.pitch_scale", seed=500 + i)
        a = dv.report(self.tmp, scan=False)
        self.assertIsNone(a.coverage())
        self.assertIsNone(a.to_dict()["forceable"])
        self.assertIn("coverage unknown", dv.summarise(a))
        said = "; ".join(a.narrowing())
        self.assertNotIn("forceable levers", said,
                         "a missing denominator became an accusation about coverage")
        self.assertIn("12 of 12", said, "the habit the artefacts do prove is still said")

    def test_a_torn_artefact_is_named_and_its_boot_is_not_counted(self):
        _capture(self.tmp, lever="Main.N0.p0", seed=1)
        _capture(self.tmp, torn=True, name="torn")
        a = dv.report(self.tmp, scan=False)
        self.assertEqual(1, a.boots)
        self.assertTrue(any("could not be read" in m for m in a.missing), a.missing)
        self.assertIn("torn", " ".join(a.missing))


class NeverGatesTests(unittest.TestCase):
    """The lane may speak and record. Everything else in this repo decides things, and it may not."""

    GATES = ["quality.py", "evidence.py", "acceptance.py", "chips.py", "roadmap.py", "circuit.py",
             "livelock.py", "protocol.py", "insights.py", "lessons.py", "registry.py", "agent.py",
             "broker.py", "blackboard.py"]

    def test_no_gate_or_ledger_reads_the_diversity_report(self):
        root = REPO / "gamebuilder" / "core"
        found = 0
        for name in self.GATES:
            path = root / name
            if not path.is_file():
                continue
            found += 1
            text = path.read_text(encoding="utf-8")
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                if "import diversity" in stripped or "from .diversity" in stripped \
                        or "core.diversity" in stripped:
                    self.fail(f"{name} reads the diversity lane ({stripped}); it may speak, not gate")
        self.assertGreater(found, 8, "the scan found almost nothing to scan — the list is stale")

    def test_the_host_that_speaks_it_cannot_gate_on_it(self):
        # factory.py is the one module allowed to import the lane, because it is the one that says the
        # line. That licence is exactly what needs its own check: the report must reach the feed and the
        # ledger and nowhere near a verdict, a veto or a status.
        src = (REPO / "gamebuilder" / "core" / "factory.py").read_text(encoding="utf-8")
        start = src.index("    def _attention(")
        end = src.index("    def _write_model_card(")
        body = src[start:end]
        # The read lives in one place, shared by the lane that speaks it and the allocator that breaks
        # ties with it — two reads of "what has the loop looked at" would be two answers to one question.
        self.assertEqual(1, body.count("dv.report("), "more than one attention read in the host")
        self.assertIn("att = self._attention()", src[src.index("    def _diversity_lane("):end])
        for chunk in (src[:start], src[end:]):
            for line in chunk.splitlines():
                if "diversity" in line and not line.strip().startswith("#") \
                        and "_diversity_lane(feature, out)" not in line \
                        and "_diversity_said" not in line:
                    self.fail(f"something outside the lane reads diversity in factory.py ({line.strip()})")
        for banned in ("hard.append", "out.status", "out.error", "veto", "blockers"):
            self.assertNotIn(banned, body,
                             f"the diversity lane touches {banned}; it may speak and record, nothing else")

    def test_the_lane_itself_imports_nothing_that_could_adjudicate(self):
        # Import lines only: the module's own docstring is full of the words for the things it promises
        # not to touch, and a scan that cannot tell prose from a dependency would pass by accident.
        src = (REPO / "gamebuilder" / "core" / "diversity.py").read_text(encoding="utf-8")
        imports = [l.strip() for l in src.splitlines()
                   if l.strip().startswith(("import ", "from "))]
        self.assertTrue(imports, "no imports at all? the reader is broken, not clean")
        banned = ("quality", "acceptance", "evidence", "registry", "agent", "roadmap",
                  "godot_cli", "QualityBar", "ToolRegistry", "subprocess", "GodotCLI", "circuit")
        for line in imports:
            for word in banned:
                self.assertNotIn(word, line, f"diversity.py imports through {line} ({word})")

    def test_it_staffs_no_work_and_queues_nothing(self):
        with tempfile.TemporaryDirectory() as ws:
            for i in range(9):
                _capture(ws, lever="Player.pitch_scale", seed=1)
            before = sorted(p.name for p in Path(ws).glob("**/*.json"))
            dv.observe(ws, scan=False)
            after = sorted(p.name for p in Path(ws).glob("**/*.json"))
            self.assertEqual(before, after, "the lane wrote a json file it was not asked to write")


class RecordTests(unittest.TestCase):
    def test_the_sentence_is_checkable_afterwards_from_the_ledger(self):
        # Instrumentation that cannot be audited is a mood. The claim "one lever, nine boots" has to be
        # in a file afterwards, with the numbers, because the feed line goes away.
        with tempfile.TemporaryDirectory() as ws:
            for i in range(9):
                _capture(ws, lever="Player.pitch_scale", seed=60 + i)
            dv.observe(ws, scan=False)
            rows = [json.loads(l) for l in
                    (Path(ws) / ".gamebuilder" / "run_metrics.jsonl")
                    .read_text(encoding="utf-8").splitlines() if l.strip()]
            rec = [r for r in rows if r.get("ev") == "diversity"]
            self.assertEqual(1, len(rec), rows)
            rec = rec[0]
            self.assertEqual(1, rec["distinct_levers"])
            self.assertEqual(9, rec["forcing_boots"])
            self.assertIsNone(rec["forceable"], "unknown must survive into the file, not become 0")
            self.assertEqual(1, len(rec["levers"]))


class _FactoryCase(unittest.TestCase):
    """A real `GameFactory` on a temp workspace: the lane and the screen are tested on the same object."""

    def setUp(self):
        from gamebuilder.config import load_config
        from gamebuilder.core import factory as F
        from gamebuilder.core.roadmap import Roadmap
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-diversity-lane-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cfg = load_config(workspace=self.tmp)
        cfg.autopilot.idle_sleep_s = 0.0
        cfg.autopilot.minutes_per_feature = 0.0
        self.roadmap = Roadmap(self.tmp / ".gamebuilder" / "roadmap.json",
                               self.tmp / "docs" / "ROADMAP.md")
        self.roadmap.set_seed("neon snake")
        self.gf = F.GameFactory(cfg, self.roadmap, reporter=lambda m: None, sleep=lambda s: None)
        self.F = F

    def bill_the_run(self):
        # The block reads the ledger and stays silent when nothing was billed, so the run has to have
        # spent something before it will talk about what it looked at either.
        self.gf.metrics.role(feature="f1", role="qa", tool_calls=1, calls=["godot_cli_test"])


class CostBlockTests(_FactoryCase):
    def test_the_closing_block_says_what_the_loop_looked_at(self):
        for i in range(12):
            _capture(self.tmp, lever="Player.pitch_scale", seed=900 + i)
        self.bill_the_run()
        lines = "\n".join(rp.cost_lines(self.gf, attention=dv.report(self.tmp, scan=False)))
        self.assertIn("attention", lines)
        self.assertIn("12 of 12", lines)

    def test_the_row_stays_silent_when_there_is_nothing_to_report(self):
        self.bill_the_run()
        lines = "\n".join(rp.cost_lines(self.gf, attention=dv.report(self.tmp, scan=False)))
        self.assertNotIn("attention", lines)

    def test_a_display_function_that_cannot_read_the_disk_does_not_stop_the_block(self):
        self.bill_the_run()
        # attention=None makes it read the disk itself; a broken path must cost a row, not a summary.
        self.assertIsInstance(rp.cost_lines(self.gf, attention=None), list)

    def test_a_factory_without_a_workspace_costs_the_closing_block_nothing(self):
        # The CLI lane drives a FakeGameFactory, and it found this: a display input that a stand-in does
        # not carry must degrade to no row, not to a traceback printed over a finished run.
        self.bill_the_run()
        self.assertIsInstance(rp.cost_lines(SimpleNamespace()), list)


class AllocatorTieBreakTests(unittest.TestCase):
    """§3.5's "explicit diversity constraint", where it costs nothing: which of two questions the loop
    was already going to ask gets asked first. It is a tie-break and nothing else — the moment a
    diversity term could outvote measured payoff, the allocator would be spending the operator's GPU on
    novelty, which is precisely what §3.3's cost constraint was imported to stop."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gb-diverse-agenda-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def items(self):
        from gamebuilder.core.agenda import Item
        worn = Item(kind="reask-cause", target="pitch-claim", gain=2.0, tier="engine",
                    why="believed on one seed", args={"node": "Player", "property": "pitch_scale",
                                                      "scene": "res://scenes/main.tscn", "frames": 8},
                    budget="agenda_reask_per_feature")
        fresh = Item(kind="reask-cause", target="shield-claim", gain=2.0, tier="engine",
                     why="believed on one seed", args={"node": "Player", "property": "shield",
                                                       "scene": "res://scenes/main.tscn", "frames": 8},
                     budget="agenda_reask_per_feature")
        return worn, fresh

    def attention(self, **overrides):
        a = dv.Attention(levers={"Player.pitch_scale": 11}, boots=12, forceable=12)
        for k, v in overrides.items():
            setattr(a, k, v)
        return a

    def decide(self, items, attention):
        from gamebuilder.core.agenda import Agenda, summarise
        ag = Agenda(self.tmp)
        limits = {"__total__": 2, "agenda_reask_per_feature": 2}
        decisions = ag.decide(items, afford=None, limits=limits, attention=attention)
        return decisions, summarise(decisions)

    def test_the_untouched_lever_wins_the_tie(self):
        worn, fresh = self.items()
        decisions, said = self.decide([worn, fresh], self.attention())
        self.assertEqual(["shield-claim", "pitch-claim"], [d.item.target for d in decisions if d.action == "run"],
                         "the loop asked the same question about the property it has already forced 11 times")
        self.assertEqual(1, said["diversified"], said)

    def test_the_tie_break_never_outranks_the_measured_payoff(self):
        # The mutation check for "diversity became a bonus": the worn lever's item has the bigger
        # measured payoff, and paying for curiosity with the operator's GPU must stay impossible.
        worn, fresh = self.items()
        worn.gain, fresh.gain = 3.0, 2.0
        decisions, said = self.decide([worn, fresh], self.attention())
        self.assertEqual("pitch-claim", [d.item.target for d in decisions if d.action == "run"][0])
        self.assertEqual(0, said["diversified"], "an item was reordered against its own payoff")

    def test_the_tier_is_a_constraint_and_stays_one(self):
        worn, fresh = self.items()
        worn.tier, fresh.tier = "light", "engine"
        decisions, _said = self.decide([worn, fresh], self.attention())
        self.assertEqual("pitch-claim", [d.item.target for d in decisions if d.action == "run"][0],
                         "diversity bought an engine pass while free work was waiting")

    def test_unknown_attention_changes_nothing_at_all(self):
        # Unmeasured must not read as "never touched, therefore send it first": that would let an absent
        # report outrank evidence, which is the same prohibition the allocator's yields obey.
        worn, fresh = self.items()
        plain, said_plain = self.decide([worn, fresh], None)
        diversified, said_div = self.decide([worn, fresh], self.attention(levers={}))
        self.assertEqual([d.item.target for d in plain], [d.item.target for d in diversified])
        self.assertEqual(0, said_plain["diversified"] + said_div["diversified"])

    def test_the_choice_is_said_rather_than_hidden(self):
        # A silent preference is a decision nobody can audit. The count reaches the feed line, whose text
        # is asserted here as a string because the live lane is covered by the allocator's own tests.
        from gamebuilder.core.agenda import summarise
        worn, fresh = self.items()
        decisions, _ = self.decide([worn, fresh], self.attention())
        self.assertEqual(1, summarise(decisions)["diversified"])
        src = (REPO / "gamebuilder" / "core" / "factory.py").read_text(encoding="utf-8")
        self.assertIn("sent to fresher ground", src,
                      "the feed must name the ordering it applied, not just the boots it bought")
        self.assertIn("attention=self._attention()", src,
                      "the allocator must be handed the shared read, not build its own")


class FactoryLaneTests(_FactoryCase):

    def test_one_line_per_habit_not_ten_and_a_record_per_line(self):
        for i in range(12):
            _capture(self.tmp, lever="Player.pitch_scale", seed=1010 + i)
        f = self.roadmap.add("playable core", detail="move and score", priority=1)
        out = self.F.FeatureOutcome(seq=1, feature_id=f.id, title=f.title)
        first = self.gf._diversity_lane(f, out)
        self.assertIsNone(first)
        said = " | ".join(out.flags)
        self.assertIn("attention:", said)
        self.assertIn("12 of 12", said)
        rows = [json.loads(l) for l in
                (self.tmp / ".gamebuilder" / "run_metrics.jsonl")
                .read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual(1, len([r for r in rows if r.get("ev") == "diversity"]), rows)
        # The same habit on the next feature must not print the same sentence again (the feed's own rule).
        out2 = self.F.FeatureOutcome(seq=2, feature_id=f.id, title=f.title)
        self.gf._diversity_lane(f, out2)
        self.assertEqual([], out2.flags, "a repeated warning is the same-red-line bug this feed fixed once")

    def test_a_lane_that_cannot_read_anything_costs_the_feature_nothing(self):
        f = self.roadmap.add("playable core", detail="move and score", priority=1)
        out = self.F.FeatureOutcome(seq=1, feature_id=f.id, title=f.title)
        real = dv.report

        def boom(*a, **k):
            raise RuntimeError("disk on fire")
        dv.report = boom
        self.addCleanup(setattr, dv, "report", real)
        self.assertIsNone(self.gf._diversity_lane(f, out))
        self.assertEqual([], out.flags)


if __name__ == "__main__":
    unittest.main(verbosity=2)
