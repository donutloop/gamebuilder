"""The autopilot lane: one seed, one feature per disposable session, verified or it didn't happen.

These tests drive the *supervisor*, so they are written around the failure modes that make an
unattended loop dangerous rather than the happy path that makes a demo look good:

* a session that says "done" without a machine verdict must not move the ledger;
* a session that verifies but commits nothing must not move the ledger;
* both halves are required — verdict **and** commit sha — so a fabricated claim cannot pass;
* the loop must halt on repeated failure instead of rebuilding the same broken scene all night;
* the box (memory floor, PSI) and the operator (stop file, budgets, Ctrl-C) outrank the loop;
* publishing is opt-in, plain-push-only, and the agent never holds the trigger.

Everything is injected — no endpoint, no engine, no GPU — and what is asserted is the same code
`gamebuilder autopilot` runs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.config import load_config                                  # noqa: E402
from gamebuilder.core.agent import TurnResult                                 # noqa: E402
from gamebuilder.core.autopilot import Autopilot, FeatureOutcome              # noqa: E402
from gamebuilder.core.planner import (_extract_json, plan_features, refuse_unverifiable,
                                      INSTRUMENTS)             # noqa: E402
from gamebuilder.core.roadmap import ACTIVE, BLOCKED, DONE, FAILED, Roadmap   # noqa: E402
from gamebuilder.core.metrics import RunMetrics                                # noqa: E402
from gamebuilder.core.session import Session                                  # noqa: E402
from gamebuilder.safety.guard import Guard, Tier                              # noqa: E402
from gamebuilder.safety.sandbox import WorkspaceJail                          # noqa: E402
from gamebuilder.caps import Caps                                             # noqa: E402
from gamebuilder.tools.git_manager import GitManager                          # noqa: E402
from gamebuilder.tools.roadmap import RoadmapTools                            # noqa: E402
from gamebuilder.tools.base import ToolError                                  # noqa: E402


def make_cfg(tmp: Path):
    cfg = load_config(workspace=tmp)
    cfg.autopilot.idle_sleep_s = 0.0
    cfg.autopilot.halt_after_failures = 3
    cfg.autopilot.max_turns_per_feature = 12
    # The escape ladder's waits are sleeps, and a test suite that slept 4 minutes per escalation
    # would never finish. Zero means "look again immediately", not "spin": the ladder still changes
    # the move each time round.
    cfg.autopilot.stuck_rest_s = 0.0
    cfg.autopilot.stuck_rest_cap_s = 0.0
    cfg.autopilot.idle_replan_s = 0.0
    return cfg


def make_ledger(tmp: Path, max_attempts: int = 3) -> Roadmap:
    return Roadmap(tmp / ".gamebuilder" / "roadmap.json",
                   tmp / "docs" / "ROADMAP.md", max_attempts=max_attempts)


class FakeAgent:
    """Stands in for the model-driven loop. `behaviour` decides what the session leaves behind."""

    def __init__(self, session: Session, behaviour: str = "commit", harness: "FakeHarness" = None):
        self.session = session
        self.behaviour = behaviour
        self.harness = harness
        self.last_verify_verdict = ""
        self.last_verify_tool = ""
        self.briefs: list[str] = []
        self.abort_seen: list[bool] = []

    def run(self, brief: str = "", max_turns: int = 60, abort: threading.Event | None = None,
            steering=None) -> TurnResult:
        self.briefs.append(brief)
        self.abort_seen.append(bool(abort is not None))
        b = self.behaviour
        if b == "boom":
            raise RuntimeError("scene crashed the session")
        if b == "chatter":                        # talked a lot, verified nothing, committed nothing
            return TurnResult(text="the feature is complete and looks great", turns=6,
                              tool_calls=9, tokens_prompt=900, tokens_completion=200, wall_s=3.0)
        if b == "verified_no_commit":
            self.last_verify_verdict = "validate: 0 errors, 0 warnings"
            self.last_verify_tool = "godot_cli_validate"
            return TurnResult(turns=8, tool_calls=12, wall_s=4.0)
        if b == "committed_no_verify":
            self.session.add_milestone("feat: smuggled", "cafef00dbeef", "I tested it, trust me")
            return TurnResult(turns=5, tool_calls=7, wall_s=2.0)
        if b == "two_commits":
            self.last_verify_verdict = "validate: green"
            self.last_verify_tool = "godot_cli_validate"
            self.session.add_milestone("feat: assigned one", "aaaa1111", "validate: green")
            self.session.add_milestone("feat: while I was here", "bbbb2222", "validate: green")
            return TurnResult(turns=20, tool_calls=40, wall_s=9.0)
        if b == "skip":                            # honest decline via the ledger tool
            if self.harness is not None:
                RoadmapTools(self.harness.roadmap).skip(reason="needs export templates")
            return TurnResult(turns=3, tool_calls=3, wall_s=1.0)
        if b == "adds_work":
            self.last_verify_verdict = "validate: green"
            self.last_verify_tool = "godot_cli_validate"
            self.session.add_milestone("feat: x", "cccc3333", "validate: green")
            self.harness.roadmap.add("Screen shake on hit", origin="agent")
            return TurnResult(turns=7, tool_calls=10, wall_s=3.0)
        if b == "timeboxed":
            if abort is not None:
                abort.set()
            self.last_verify_verdict = "validate: green"
            self.last_verify_tool = "godot_cli_validate"
            self.session.add_milestone("feat: slow but shipped", "dddd4444", "validate: green")
            return TurnResult(turns=45, tool_calls=80, wall_s=60.0, aborted=True)
        if b == "flaky" and self.harness is not None and self.harness.index % 2 == 1:
            return TurnResult(turns=4, tool_calls=4, wall_s=1.0)
        # honest success: green verify + a milestone commit that carries the verdict
        self.last_verify_verdict = "validate: 0 errors / tests 12 passed"
        self.last_verify_tool = "godot_cli_test"
        self.session.add_milestone("feat: " + (self.harness.feature_title if self.harness else "x"),
                                   "deadbee112233", self.last_verify_verdict)
        return TurnResult(text="done", turns=9, tool_calls=15, tokens_prompt=4000,
                          tokens_completion=800, wall_s=5.0)


class FakeJournal:
    def __init__(self):
        self.states: list[str] = []
        self.log: list[str] = []

    def write_state(self, summary, meta=None):
        self.states.append(summary)
        return Path("docs/STATE.md")

    def append(self, kind, text):
        self.log.append(f"{kind}:{text}")
        return Path("docs/GDD.md")


class FakeGit:
    def __init__(self, behaviour: str = "ok"):
        self.behaviour = behaviour
        self.calls: list[str] = []

    def push(self, remote: str = "origin", branch: str = ""):
        self.calls.append(remote)
        from gamebuilder.tools.base import ToolResult
        if self.behaviour == "disabled":
            return ToolResult(False, error="push is disabled", kind="push-disabled")
        if self.behaviour == "no_remote":
            return ToolResult(False, error="remote 'origin' is not configured", kind="no-remote")
        if self.behaviour == "boom":
            raise RuntimeError("ssh blew up")
        return ToolResult(True, content=f"pushed HEAD → {remote}/main")


class FakeHarness:
    """The smallest thing that satisfies what the supervisor asks a session for."""

    index = 0

    def __init__(self, workspace: Path, brief: str = "", roadmap: Roadmap | None = None,
                 behaviour: str = "commit", push: str = "ok", **kwargs):
        self.workspace = Path(workspace)
        self.brief = brief
        self.roadmap = roadmap
        self.journal = FakeJournal()
        self.git = FakeGit(push)
        self.shutdown_called = False
        self.cfg = load_config(workspace=self.workspace)
        FakeHarness.index += 1
        self.name = f"session-{FakeHarness.index:03d}"
        self.sessions_dir = self.workspace / ".gamebuilder" / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.session = Session(self.sessions_dir / f"{self.name}.jsonl")
        self.session.header(brief, "fake-model", brief, "godot")
        self.feature_title = brief.replace("autopilot: ", "")[:40]
        self.agent = FakeAgent(self.session, behaviour, self)

    def shutdown(self):
        self.shutdown_called = True


class HarnessFactory:
    """Records what the supervisor asked for, so 'fresh session per feature' is asserted not assumed."""

    def __init__(self, behaviour: str = "commit", push: str = "ok", explode: bool = False):
        self.behaviour = behaviour
        self.push = push
        self.explode = explode
        self.built: list[FakeHarness] = []
        self.kwargs: list[dict] = []

    def __call__(self, **kwargs):
        if self.explode:
            raise RuntimeError("godot binary vanished")
        self.kwargs.append(dict(kwargs))
        h = FakeHarness(behaviour=self.behaviour, push=self.push, **kwargs)
        self.built.append(h)
        return h


class RoadmapLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-ap-ledger-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dedupe_is_by_normalised_title_not_string_equality(self):
        r = make_ledger(self.tmp)
        a = r.add("Player Moves")
        b = r.add("  player   moves!! ")
        self.assertIs(a, b)
        self.assertEqual(a.id, b.id)
        self.assertEqual(len(r.features), 1)

    def test_selection_is_deterministic_not_dict_ordered(self):
        r = make_ledger(self.tmp)
        r.add("Later", priority=50)
        r.add("First", priority=10)
        r.add("Same as later", priority=50)
        order = [f.title for f in r.open_features()]
        self.assertEqual(order, ["First", "Later", "Same as later"])
        again = make_ledger(self.tmp)                    # same file, same answer
        again.features, again._seq = r.features, r._seq
        self.assertEqual([f.title for f in again.open_features()], order)

    def test_done_requires_a_commit_sha(self):
        r = make_ledger(self.tmp)
        f = r.add("One feature")
        with self.assertRaises(ValueError):
            r.mark_done(f.id, "", "validate green")
        self.assertNotEqual(f.status, DONE)

    def test_attempts_eventually_retire_a_feature_loudly(self):
        r = make_ledger(self.tmp, max_attempts=2)
        f = r.add("Stubborn")
        r.mark_active(f.id)
        r.mark_failed(f.id, "still broken")
        self.assertEqual(r.next().id, f.id)              # second attempt is allowed
        r.mark_active(f.id)
        r.mark_failed(f.id, "still broken")
        self.assertIsNone(r.next())
        self.assertEqual(r.get(f.id).status, FAILED)
        self.assertIn("retired", r.get(f.id).note)

    def test_blocked_features_are_skipped_but_never_forgotten(self):
        r = make_ledger(self.tmp)
        a = r.add("Needs sculta", priority=5)
        r.add("Needs nothing", priority=60)
        r.mark_active(a.id)
        r.mark_failed(a.id, "sculta missing", blocked=True)
        self.assertEqual(r.next().title, "Needs nothing")
        self.assertEqual(r.stats()["blocked"], 1)
        self.assertEqual(r.get(a.id).note, "sculta missing")

    def test_a_corrupt_ledger_is_preserved_not_wiped(self):
        r = make_ledger(self.tmp)
        r.add("Worth keeping")
        good = r.path.read_text(encoding="utf-8")
        r.path.write_text("{not json at all", encoding="utf-8")
        again = Roadmap(r.path)
        self.assertEqual(len(again.features), 0)
        corrupt = r.path.with_suffix(".corrupt")
        self.assertTrue(corrupt.is_file())
        self.assertEqual(corrupt.read_text(encoding="utf-8"), "{not json at all")
        # and the same file loaded with its good bytes back is readable again
        r.path.write_text(good, encoding="utf-8")
        self.assertEqual(Roadmap(r.path).features[0].title, "Worth keeping")

    def test_markdown_mirror_is_regenerated(self):
        r = make_ledger(self.tmp)
        r.set_seed("a snake that eats the grid")
        r.add("Snake moves", acceptance="screenshot shows a snake")
        md = r.mirror.read_text(encoding="utf-8")
        self.assertIn("- [ ] **Snake moves**", md)
        self.assertIn("a snake that eats the grid", md)


class RobotFactoryLaneTests(unittest.TestCase):
    """The 24-hour requirements, from the run that failed them.

    The 2026-11-28 `snake` run retired 8 features at the attempt ceiling, then ended itself with
    `backlog exhausted … nothing left to build` — 88 minutes, 190 engine boots, zero commits, no crash.
    A factory that waits for someone to feed it a TODO list, or that exits when its own budget of
    attempts runs out, is not unattended. These assert the three replacements: an empty queue produces
    work, a retired feature can be bought back with a receipt, and an exception is an incident rather
    than a dead process.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-ap-robot-"))
        self.cfg = make_cfg(self.tmp)
        (self.tmp / "project.godot").write_text(
            '[application]\n\nrun/main_scene="res://scenes/main.tscn"\n\n', encoding="utf-8")
        (self.tmp / "scripts").mkdir(exist_ok=True)
        (self.tmp / "scripts" / "game.gd").write_text("extends Node3D\n", encoding="utf-8")
        self.ledger = make_ledger(self.tmp)
        self.ledger.set_seed("cyber-snake: a snake that eats the grid", "cyber-snake")
        self.ledger.add("Playable prototype", priority=10)
        self.ledger.add("Score UI", priority=20)
        # burn the whole queue: this is the state the old loop called "nothing left to build"
        for f in list(self.ledger.features):
            for _ in range(self.ledger.max_attempts):
                self.ledger.mark_active(f.id)
        self.assertEqual(self.ledger.next(), None, "the fixture must reproduce the drained queue")

    def _loop(self, factory, **kw):
        lines: list[str] = []
        loop = Autopilot(self.cfg, self.ledger, harness_factory=factory,
                         reporter=lines.append, sleep=lambda s: None, **kw)
        loop._plan_more = lambda seed: False        # no planner: the offline measurement is on its own
        loop.roadmap.seed_fallback = lambda: False
        return loop, lines

    def test_an_empty_queue_produces_work_and_keeps_building(self):
        f = HarnessFactory(behaviour="commit")
        loop, lines = self._loop(f)
        rep = loop.run("cyber-snake", max_features=1)
        robot = [x for x in self.ledger.features if x.origin == "robot"]
        self.assertTrue(robot, "the queue drained and nothing new was ever invented")
        self.assertTrue(any("godot_cli" in (x.verify or "") for x in robot),
                        "a produced feature must carry the command that decides it")
        self.assertEqual(rep.done, 1, "the produced work was queued but never built")
        self.assertNotIn("exhausted", (rep.stop_reason or "").lower(),
                         "it gave up and dressed the give-up up as a budget")
        self.assertTrue(any("measurement" in l for l in lines), "new work must be said out loud")

    def test_a_retired_feature_is_bought_back_with_a_receipt(self):
        """With the generator off, the only honest new work is the work the loop walked away from."""
        self.cfg.autopilot.auto_backlog = False
        f = HarnessFactory(behaviour="commit")
        loop, lines = self._loop(f)
        rep = loop.run("cyber-snake", max_features=1)
        revived = [x for x in self.ledger.features if x.revivals]
        self.assertEqual(len(revived), 1, "a retired feature should have been bought back")
        self.assertIn("attempt", revived[0].revivals[-1]["why"].lower())
        self.assertGreater(revived[0].extra_attempts, 0)
        self.assertEqual(rep.done, 1, "the revived feature was queued but not built")
        self.assertTrue(any("another pass" in l for l in lines))

    def test_revival_refuses_an_unexplained_retry(self):
        """'Run it again' is what burned the 88 minutes; a receipt is not a formality."""
        f = self.ledger.features[0]
        self.assertIsNone(self.ledger.revive(f.id, why=""))
        self.assertEqual(f.extra_attempts, 0)
        self.assertIsNotNone(self.ledger.revive(f.id, why="last pass failed on the missing main scene"))
        self.assertEqual(f.extra_attempts, 1)

    def test_revival_is_capped_and_never_resurrects_finished_work(self):
        f = self.ledger.features[0]
        for n in range(5):
            self.ledger.revive(f.id, why=f"attempt {n} named a different approach")
        self.assertLessEqual(len(f.revivals), 2, "buying back the same feature forever is a retry loop")
        done = self.ledger.add("Shipped thing")
        self.ledger.mark_done(done.id, "abc123def456", "green capture", "godot_cli_test")
        self.assertIsNone(self.ledger.revive(done.id, why="let's do it again"),
                         "a committed feature is not work the loop gets to reconsider")

    def test_an_exception_is_an_incident_and_the_build_continues(self):
        """The bug that used to be a dead process.

        The supervisor in `Autopilot.run` is what stands between an unexpected exception and an ended
        build — the shape of an engine binary vanishing mid-run, a KeyError three layers under a tool
        call, a ledger that will not parse. Two crashes must be caught, counted, said out loud, and the
        cycle re-entered with the same budgets; only the operator's `--features` ends the run.
        """
        loop, lines = self._loop(HarnessFactory(behaviour="commit"))
        real_cycle = loop._run_cycle
        state = {"n": 0}

        def flaky_cycle(*a, **kw):
            state["n"] += 1
            if state["n"] <= 2:
                raise RuntimeError("godot binary vanished")
            return real_cycle(*a, **kw)

        loop._run_cycle = flaky_cycle
        self.cfg.autopilot.incident_backoff_cap_s = 0.0
        rep = loop.run("cyber-snake", max_features=1)
        self.assertEqual(len(loop.incidents), 2, "both crashes should have been caught and counted")
        self.assertEqual(loop.incidents[0]["type"], "RuntimeError")
        self.assertTrue(any("incident" in l for l in lines), "an incident must be visible, not swallowed")
        self.assertEqual(rep.done, 1, "the run ended on the bug instead of on the operator's budget")

    def test_a_person_still_means_what_they_say(self):
        """Ctrl-C is not an incident. The net must not eat the only stop button that works."""
        loop, _ = self._loop(HarnessFactory(behaviour="commit"))

        def interrupted(*a, **kw):
            raise KeyboardInterrupt

        loop._run_cycle = interrupted
        self.cfg.autopilot.incident_backoff_cap_s = 0.0
        with self.assertRaises(KeyboardInterrupt):
            loop.run("cyber-snake", max_features=1)
        self.assertEqual(loop.incidents, [], "a person is not a bug")

    def test_learned_facts_become_the_next_item(self):
        """The phase closes with something it did not know when it started — and the loop acts on it."""
        loop, _ = self._loop(HarnessFactory(behaviour="commit"))
        before = len(self.ledger.features)
        probe_run = types.SimpleNamespace(
            role="engineer", ok=True,
            calls=["fs_read", "godot_cli_eval", "godot_cli_eval", "godot_cli_inspect", "fs_edit"],
            refused=[], captures=[])
        added = loop.note_insights([probe_run], "f1")
        self.assertEqual(added, 1, "a knowledge gap was found and nothing was queued")
        new = self.ledger.features[before]
        self.assertTrue(new.title.startswith("Find out:"), new.title)
        self.assertEqual(new.verify, "godot_cli_eval")
        self.assertIn("knowledge", new.detail, "the deliverable is a written-down answer, named in the brief")
        self.assertEqual(loop.note_insights([probe_run], "f1"), 0,
                         "the same discovery twice must not queue the same item twice")
        self.assertTrue(Path(self.tmp, ".gamebuilder", "insights.jsonl").is_file(),
                        "what the run learned has to outlive it")

    def test_wishes_do_not_become_work(self):
        loop, _ = self._loop(HarnessFactory(behaviour="commit"))
        before = len(self.ledger.features)
        chat = types.SimpleNamespace(role="engineer", ok=True, calls=["fs_edit"], refused=[],
                                     captures=[],
                                     note="we should add multiplayer, a shop and 4K textures next",
                                     verdict="approve", review="add achievements", acceptance="")
        self.assertEqual(loop.note_insights([chat], "f1"), 0,
                         "the model's summary reached the backlog as an obligation")
        self.assertEqual(len(self.ledger.features), before)


class AutopilotLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-ap-loop-"))
        self.cfg = make_cfg(self.tmp)
        self.ledger = make_ledger(self.tmp)
        self.ledger.set_seed("cyber-snake: a snake that eats the grid", "cyber-snake")
        self.ledger.add("Playable prototype", priority=10)
        self.ledger.add("Score UI", priority=20)
        self.ledger.add("Juice pass", priority=30)

    def _loop(self, factory, **kw):
        lines: list[str] = []
        return Autopilot(self.cfg, self.ledger, harness_factory=factory,
                         reporter=lines.append, sleep=lambda s: None,
                         host_probe=kw.pop("host_probe", lambda: (60.0, 1.0)), **kw), lines

    def test_a_claim_of_done_without_a_verify_pass_does_not_move_the_ledger(self):
        """The whole point: model prose is not evidence."""
        f = HarnessFactory(behaviour="chatter")
        loop, _ = self._loop(f)
        rep = loop.run("cyber-snake", max_features=1)
        self.assertEqual(rep.done, 0)
        self.assertEqual(rep.outcomes[0].status, "unverified")
        self.assertEqual(self.ledger.stats()["done"], 0)
        self.assertEqual(self.ledger.features[0].attempts, 1)   # attempt burned, still queued

    def test_a_green_verify_that_committed_nothing_is_not_done_either(self):
        f = HarnessFactory(behaviour="verified_no_commit")
        loop, _ = self._loop(f)
        rep = loop.run("s", max_features=1)
        self.assertEqual(rep.outcomes[0].status, "unverified")
        self.assertIn("nothing was committed", rep.outcomes[0].error)
        self.assertEqual(self.ledger.stats()["done"], 0)

    def test_a_commit_with_no_verdict_is_not_done(self):
        f = HarnessFactory(behaviour="committed_no_verify")
        loop, _ = self._loop(f)
        rep = loop.run("s", max_features=1)
        self.assertEqual(rep.outcomes[0].status, "unverified")
        self.assertEqual(self.ledger.stats()["done"], 0)

    def test_the_happy_path_records_sha_verdict_and_a_fresh_session(self):
        f = HarnessFactory(behaviour="commit")
        loop, _ = self._loop(f)
        rep = loop.run("cyber-snake", max_features=1)
        o = rep.outcomes[0]
        self.assertEqual(o.status, "done")
        self.assertEqual(o.sha, "deadbee112233")
        self.assertEqual(o.verify_tool, "godot_cli_test")
        self.assertEqual(self.ledger.features[0].status, DONE)
        self.assertEqual(self.ledger.features[0].sha, "deadbee11223")
        self.assertTrue(o.session.endswith(".jsonl"))
        self.assertTrue(f.built[0].shutdown_called, "the session must be discarded")
        self.assertIn("deadbee112", self.ledger.mirror.read_text(encoding="utf-8"))

    def test_every_feature_gets_its_own_amnesiac_session(self):
        f = HarnessFactory(behaviour="commit")
        loop, _ = self._loop(f)
        loop.run("cyber-snake", max_features=3)
        self.assertEqual(len(f.built), 3)
        paths = {Path(k["brief"]).name for k in f.kwargs}
        sessions = [b.session.path for b in f.built]
        self.assertEqual(len(set(sessions)), 3, "sessions must not be shared between features")
        self.assertEqual(len(set(paths)), 3)
        for kw in f.kwargs:
            self.assertIsNone(kw["resume"], "resuming would smuggle the previous session's beliefs in")
            self.assertIs(kw["roadmap"], self.ledger, "session and supervisor share one ledger")
        self.assertTrue(all(b.shutdown_called for b in f.built))

    def test_the_session_is_told_exactly_one_feature_and_how_to_decline(self):
        f = HarnessFactory(behaviour="commit")
        loop, _ = self._loop(f)
        loop.run("a snake that eats the grid", max_features=1)
        brief = f.built[0].agent.briefs[0]
        self.assertIn("Playable prototype", brief)
        self.assertIn("exactly this feature", brief)
        self.assertIn("roadmap_skip", brief)
        self.assertIn("a snake that eats the grid", brief)
        self.assertIn("docs/STATE.md", brief)

    def test_failures_escalate_and_the_loop_keeps_going(self):
        """Nothing crashed, so nothing may quit.

        The old policy stopped after three unverified features. On the 2026-11-28 run that meant 88
        minutes, 190 engine boots and 64 role sessions for zero commits, while one named, fixable
        blocker (`application/run/main_scene` points at a scene that does not exist) sat there
        unfixed. A failure now buys a move on the ladder; only the operator's own budget ends the run.
        """
        f = HarnessFactory(behaviour="chatter")
        metrics = RunMetrics(self.tmp / ".gamebuilder" / "run_metrics.jsonl")
        loop, _ = self._loop(f, metrics=metrics)
        rep = loop.run("s", max_features=6)                 # a human asked for six features
        self.assertEqual(len(rep.outcomes), 6, "the loop stopped itself again")
        self.assertEqual(rep.done, 0)
        self.assertIn("feature budget", rep.stop_reason,
                      "the only thing allowed to stop this run is a budget somebody asked for")
        recs = [r for r in metrics.events() if r.get("ev") == "stuck"]
        self.assertTrue(recs, "a loop that changes tack silently is a loop that is quietly stuck")
        moves = {r["move"] for r in recs}
        self.assertGreaterEqual(len(moves), 2, f"one strategy repeated instead of escalating: {moves}")
        self.assertTrue(any(r["move"] in ("repair", "decompose") and r.get("added", 0) >= 1 for r in recs),
                        f"escalation that creates no new work is a retry in costume: "
                        f"{[(r['move'], r.get('added')) for r in recs]}")

    def test_an_operator_may_still_arm_the_give_up_rule(self):
        """Escalation is the default and quitting is a knob. A human who asks for the old behaviour
        gets it — and the run names the knob that stopped it rather than pretending it was out of ideas."""
        f = HarnessFactory(behaviour="chatter")
        self.cfg.autopilot.stop_after_failures = 3
        loop, _ = self._loop(f)
        rep = loop.run("s")
        self.assertEqual(len(rep.outcomes), 3)
        self.assertIn("stop_after_failures=3", rep.stop_reason)

    def test_a_named_structural_blocker_becomes_the_next_feature(self):
        """The case the 88-minute run died on: the pre-QA gate names the missing main scene on every
        feature, and nobody is assigned to it. Naming a blocker must produce work."""
        f = HarnessFactory(behaviour="chatter")
        metrics = RunMetrics(self.tmp / ".gamebuilder" / "run_metrics.jsonl")
        loop, _ = self._loop(f, metrics=metrics)
        outcome = FeatureOutcome(seq=1, feature_id="f1", title="Grid food", status="unverified",
                                 error="structural gate: project.godot: [error] missing-main-scene: "
                                       "application/run/main_scene = res://scenes/main.tscn does not exist")
        mv = loop._escape(self.ledger.features[0], outcome, 2)
        self.assertEqual(mv.name, "repair", f"a named blocker bought no work: {mv}")
        loop._add_queued(mv.new_features)
        titles = [x.title for x in self.ledger.features]
        self.assertTrue(any("main scene" in t.lower() for t in titles),
                        f"the repair never reached the backlog: {titles}")
        fix = next(x for x in self.ledger.features if "main scene" in x.title.lower())
        self.assertEqual(fix.priority, 0, "the cheapest way out of a stuck run goes first")
        self.assertEqual(fix.origin, "stuck")
        self.assertIn("godot_cli_smoke", fix.verify)

    def test_a_session_that_raises_is_an_outcome_not_a_crash(self):
        class Boom(FakeAgent):
            def run(self, *a, **kw):
                raise RuntimeError("segfault in the render loop")

        f = HarnessFactory(behaviour="commit")
        built = []

        def factory(**kw):
            h = FakeHarness(**kw)
            h.agent = Boom(h.session, "commit", h)
            built.append(h)
            return h

        loop, _ = self._loop(factory)
        rep = loop.run("s", max_features=1)
        self.assertEqual(rep.outcomes[0].status, "error")
        self.assertIn("segfault", rep.outcomes[0].error)
        self.assertEqual(self.ledger.stats()["done"], 0)
        self.assertTrue(built[0].shutdown_called, "a crashed session is still discarded")

    def test_a_harness_that_cannot_start_reports_and_moves_on(self):
        f = HarnessFactory(explode=True)
        loop, _ = self._loop(f)
        rep = loop.run("s", max_features=1)
        self.assertEqual(rep.outcomes[0].status, "error")
        self.assertIn("godot binary vanished", rep.outcomes[0].error)

    def test_a_session_may_honestly_decline_its_feature(self):
        f = HarnessFactory(behaviour="skip")
        loop, _ = self._loop(f)
        rep = loop.run("s", max_features=1)
        self.assertEqual(self.ledger.features[0].status, BLOCKED)
        self.assertIn("export templates", self.ledger.features[0].note)
        self.assertEqual(rep.outcomes[0].status, "skipped")
        self.assertTrue(any("declined by the session" in x for x in rep.outcomes[0].flags))
        # and the supervisor must not silently un-block it back into the queue
        second = HarnessFactory(behaviour="skip")
        loop2, _ = self._loop(second)
        loop2.run("s", max_features=1)
        self.assertEqual(self.ledger.features[0].status, BLOCKED, "a declined feature is not re-picked")
        self.assertEqual(self.ledger.features[1].attempts, 1, "the loop moved on to the next one")

    def test_sessions_leave_new_work_behind_on_the_ledger(self):
        f = HarnessFactory(behaviour="adds_work")
        loop, _ = self._loop(f)
        loop.run("s", max_features=1)
        added = self.ledger.get("screen-shake-on-hit")
        self.assertIsNotNone(added)
        self.assertEqual(added.origin, "agent")

    def test_committing_two_features_in_one_session_is_flagged(self):
        f = HarnessFactory(behaviour="two_commits")
        loop, _ = self._loop(f)
        rep = loop.run("s", max_features=1)
        self.assertTrue(any("committed 2 features" in x for x in rep.outcomes[0].flags))

    def test_a_timeboxed_session_still_gets_credit_for_a_verified_commit(self):
        f = HarnessFactory(behaviour="timeboxed")
        loop, _ = self._loop(f)
        rep = loop.run("s", max_features=1)
        self.assertEqual(rep.outcomes[0].status, "done")
        self.assertIn("time-boxed", rep.outcomes[0].flags)

    def test_the_loop_always_passes_an_abort_handle_to_the_session(self):
        f = HarnessFactory(behaviour="commit")
        loop, _ = self._loop(f)
        loop.run("s", max_features=1)
        self.assertTrue(f.built[0].agent.abort_seen, "a session that cannot be interrupted cannot be stopped")

    def test_stop_file_stops_the_loop_before_the_next_feature(self):
        stop = self.tmp / ".gamebuilder" / "AUTOSTOP"
        f = HarnessFactory(behaviour="commit")
        loop, _ = self._loop(f)

        def write_stop():
            stop.write_text("human said stop\n")

        original = loop._run_feature

        def wrapped(seq, seed, feature, push):
            res = original(seq, seed, feature, push)
            if seq == 1:
                write_stop()
            return res

        loop._run_feature = wrapped
        rep = loop.run("s", max_features=5)
        self.assertEqual(len(rep.outcomes), 1)
        self.assertIn("stop file", rep.stop_reason)

    def test_the_breakout_brief_reaches_the_author_and_grants_nothing(self):
        """The ladder's one piece of injected text, held to the rules every other injected text obeys.

        It is addressed to the authoring role (a QA session told to redesign starts writing the code it
        is supposed to be judging), it is bound to the feature that earned it (a hint must not follow a
        session onto unrelated work), and it says in its own wording that it buys no tools — the same
        fence the live operator notes sit behind, and `allow_only` is untouched by either.
        """
        f = HarnessFactory(behaviour="commit")
        loop, _ = self._loop(f)
        loop._current_feature_id = "grid-food"
        loop.stuck_hint = "MATERIALLY DIFFERENT: try a different scene ownership"
        loop.stuck_hint_for = "grid-food"
        eng = loop.guidance_block("engineer")
        self.assertIn("MATERIALLY DIFFERENT", eng)
        self.assertIn("grants no tools", eng, "a brief must not let guidance read like a permission")
        self.assertEqual(loop.guidance_block("qa"), "",
                         "the judge of the code must not be handed a brief to rewrite it")
        loop._current_feature_id = "score-ui"
        self.assertEqual(loop.guidance_block("engineer"), "",
                         "a stale hint followed the session onto a different feature")

    def test_a_host_memory_dip_waits_and_does_not_end_the_run(self):
        """A memory dip on a box shared with the inference server is weather.

        The old loop quit after three waits, which made a scheduling condition into a manual tool and
        threw away a long run for something that recovers by itself. It still must not *start* a
        feature onto a box at the floor — that part of the guard is load-bearing.
        """
        f = HarnessFactory(behaviour="commit")
        samples = iter([(4.0, 1.0)] * 3 + [(60.0, 1.0)] * 20)
        loop, lines = self._loop(f, host_probe=lambda: next(samples, (60.0, 1.0)))
        rep = loop.run("s", max_features=1)
        self.assertEqual(len(f.built), 1, "the feature never ran after the box recovered")
        self.assertNotIn("host-memory", rep.stop_reason,
                         "the loop stopped for weather instead of waiting it out")
        self.assertIn("feature budget", rep.stop_reason)
        self.assertTrue([l for l in lines if "not ready" in l or "waiting" in l],
                        "a wait the operator cannot see is a hang the operator will report")

    def test_a_box_at_the_memory_floor_is_never_handed_a_feature(self):
        """The wait is new; the refusal is not. Waiting must never degrade into "run it anyway" — an
        engine pass onto a thrashing box is the failure the floor exists to stop, so the ordering is
        asserted: while the probe was below the floor, nothing had been built."""
        f = HarnessFactory(behaviour="commit")
        trace: list[tuple[float, int]] = []
        samples = iter([(4.0, 1.0)] * 4 + [(60.0, 1.0)])

        def probe():
            s = next(samples, (60.0, 1.0))
            trace.append((s[0], len(f.built)))               # what had been built at the moment we asked
            return s

        loop, _ = self._loop(f, host_probe=probe)
        loop.run("s", max_features=1)                         # a human budget ends it, not the box
        self.assertGreaterEqual(len([t for t in trace if t[0] < 9.0]), 3,
                                "it did not wait at all — it just ran")
        for avail, built in trace:
            if avail < 9.0:
                self.assertEqual(built, 0, f"a feature started onto a box at {avail} GiB")
        self.assertEqual(len(f.built), 1, "and the feature ran once the box came back")

    def test_psi_pressure_waits_too_because_memavailable_lags(self):
        f = HarnessFactory(behaviour="commit")
        samples = iter([(60.0, 88.0)] * 2 + [(60.0, 1.0)] * 20)
        loop, _ = self._loop(f, host_probe=lambda: next(samples, (60.0, 1.0)))
        rep = loop.run("s", max_features=1)
        self.assertEqual(rep.exit_code(), 0, "a thrashing box is a wait, and the run still shipped")
        self.assertEqual(rep.done, 1)

    def test_state_handover_is_written_even_when_the_feature_failed(self):
        f = HarnessFactory(behaviour="chatter")
        loop, _ = self._loop(f)
        loop.run("s", max_features=1)
        states = f.built[0].journal.states
        self.assertEqual(len(states), 1)
        self.assertIn("UNVERIFIED", states[0])
        self.assertIn("no green verify pass", states[0])
        self.assertIn("next:", states[0])

    def test_the_next_session_is_told_what_the_last_one_finished(self):
        f = HarnessFactory(behaviour="commit")
        loop, _ = self._loop(f)
        loop.run("s", max_features=2)
        self.assertIn("Playable prototype", f.built[0].agent.briefs[0])
        self.assertIn("Score UI", f.built[1].agent.briefs[0])
        self.assertNotIn("Playable prototype", f.built[1].agent.briefs[0].split("YOUR ONE FEATURE")[1])

    def test_budgets_bound_the_loop(self):
        f = HarnessFactory(behaviour="commit")
        loop, _ = self._loop(f)
        rep = loop.run("s", max_features=2)
        self.assertEqual(len(rep.outcomes), 2)
        self.assertIn("feature budget", rep.stop_reason)

    def test_time_budget_uses_the_injected_clock(self):
        f = HarnessFactory(behaviour="commit")
        loop, _ = self._loop(f)
        t = [0.0]
        loop.clock = lambda: t[0]

        original = loop._run_feature

        def wrapped(*a, **kw):
            t[0] += 600.0
            return original(*a, **kw)

        loop._run_feature = wrapped
        rep = loop.run("s", max_minutes=15)
        self.assertLessEqual(len(rep.outcomes), 2)
        self.assertIn("time budget", rep.stop_reason)

    def test_a_broken_planner_is_reported_and_the_loop_uses_the_fallback_backlog(self):
        self.ledger.features = []                       # fresh project: nothing queued yet
        self.ledger._seq = 0

        def broken_planner(seed, ledger):
            raise RuntimeError("response_format not supported by this build")

        f = HarnessFactory(behaviour="commit")
        loop, lines = self._loop(f, planner=broken_planner)
        rep = loop.run("a snake game", max_features=1)
        self.assertEqual(rep.done, 1, "a broken planner must not stop the build")
        self.assertIn("response_format", loop.planner_error)
        self.assertTrue(any("planner failed" in l for l in lines),
                        "the operator must see that the planner died, not just a warning log")
        self.assertTrue(any("fallback" in l for l in lines))
        self.assertTrue(any(f.origin == "fallback" for f in self.ledger.features))

    def test_the_loop_writes_the_verification_log_only_for_verified_work(self):
        ok = HarnessFactory(behaviour="commit")
        loop, _ = self._loop(ok)
        loop.run("s", max_features=1)
        gdd = "\n".join(ok.built[0].journal.log)
        self.assertIn("autopilot: Playable prototype → deadbee112233", gdd)

        bad = HarnessFactory(behaviour="chatter")
        loop2, _ = self._loop(bad)
        loop2.run("s", max_features=1)
        self.assertEqual([l for l in bad.built[0].journal.log if "gdd:" in l], [])

    # ------------------------------------------------------------------ push
    def test_no_push_happens_unless_the_operator_asked_for_it(self):
        f = HarnessFactory(behaviour="commit", push="ok")
        loop, _ = self._loop(f)
        rep = loop.run("s", max_features=1, push=False)
        self.assertEqual(rep.outcomes[0].pushed, "")
        self.assertEqual(f.built[0].git.calls, [])
        self.assertFalse(self.cfg.safety.allow_push)

    def test_opted_in_push_publishes_the_verified_commit_and_is_recorded(self):
        f = HarnessFactory(behaviour="commit", push="ok")
        loop, _ = self._loop(f)
        rep = loop.run("s", max_features=1, push=True)
        self.assertTrue(self.cfg.safety.allow_push, "opt-in must be explicit and visible in config")
        self.assertEqual(f.built[0].git.calls, ["origin"])
        self.assertIn("pushed", rep.outcomes[0].pushed)
        self.assertIn("origin/main", "\n".join(f.built[0].journal.log))

    def test_a_refused_push_never_undoes_a_verified_feature(self):
        f = HarnessFactory(behaviour="commit", push="no_remote")
        loop, _ = self._loop(f)
        rep = loop.run("s", max_features=1, push=True)
        self.assertEqual(rep.outcomes[0].status, "done")
        self.assertEqual(rep.outcomes[0].pushed, "")
        self.assertTrue(any("push refused" in x for x in rep.outcomes[0].flags))

    def test_a_push_that_throws_does_not_kill_the_loop(self):
        f = HarnessFactory(behaviour="commit", push="boom")
        loop, _ = self._loop(f)
        rep = loop.run("s", max_features=2, push=True)
        self.assertEqual(rep.done, 2)
        self.assertTrue(all(any("push failed" in x for x in o.flags) for o in rep.outcomes))

    def test_an_unverified_feature_is_never_pushed_even_when_push_is_on(self):
        f = HarnessFactory(behaviour="chatter", push="ok")
        loop, _ = self._loop(f)
        loop.run("s", max_features=1, push=True)
        self.assertEqual(f.built[0].git.calls, [])


class PlannerTests(unittest.TestCase):
    class Client:
        def __init__(self, reply, boom=False):
            self.reply, self.boom = reply, boom
            self.payloads: list[dict] = []

        def complete(self, prompt, system="", thinking=None, max_tokens=None, extra=None):
            self.payloads.append({"prompt": prompt, "system": system, "extra": extra})
            if self.boom:
                raise ConnectionError("endpoint down")

            class R:
                text = self.reply
            return R()

    def _plan(self, reply, **kw):
        c = self.Client(reply)
        return plan_features(c, "a snake that eats the grid", **kw), c

    def test_it_asks_for_strict_json_schema_not_prose(self):
        _, c = self._plan('{"features":[]}')
        fmt = c.payloads[0]["extra"]["response_format"]
        self.assertEqual(fmt["type"], "json_schema")
        self.assertTrue(fmt["json_schema"]["strict"])
        self.assertIn("features", fmt["json_schema"]["schema"]["properties"])

    def test_fenced_and_preambled_output_still_parses(self):
        plan, _ = self._plan('Sure! Here you go:\n```json\n{"features":[{"title":"Boss","detail":"d",'
                            '"acceptance":"a","verify":"godot_cli_test","priority":20}]}\n```')
        self.assertEqual(plan[0]["title"], "Boss")

    def test_garbage_and_dead_endpoints_fail_closed_to_an_empty_plan(self):
        plan, _ = self._plan("I'm not able to help with that.")
        self.assertEqual(plan, [])
        c = self.Client("", boom=True)
        self.assertEqual(plan_features(c, "seed"), [])

    def test_a_client_that_cannot_take_structured_output_is_a_crash_not_an_empty_plan(self):
        """Regression: `complete()` used to lack `extra=`, the planner swallowed the TypeError and
        the autopilot built the fallback list all night looking completely healthy."""
        class OldClient:
            def complete(self, prompt, system="", thinking=None, max_tokens=None):
                raise AssertionError("never reached — the call itself must fail")

        with self.assertRaises(RuntimeError):
            plan_features(OldClient(), "seed")

    def test_priority_is_clamped_and_items_are_capped(self):
        items = [{"title": f"F{i}", "detail": "", "acceptance": "", "verify": "", "priority": -50}
                 for i in range(30)]
        plan, _ = self._plan(json.dumps({"features": items}))
        self.assertLessEqual(len(plan), 10)
        self.assertTrue(all(p["priority"] >= 1 for p in plan))

    def test_done_and_queued_work_is_subtracted_from_the_prompt(self):
        _, c = self._plan('{"features":[]}', done_titles=["Score UI"], open_titles=["Juice pass"])
        prompt = c.payloads[0]["prompt"]
        self.assertIn("Already built and committed (do not re-plan these): Score UI", prompt)
        self.assertIn("Already queued (do not duplicate): Juice pass", prompt)

    def test_the_planner_is_told_what_the_box_can_actually_do(self):
        _, c = self._plan('{"features":[]}', caps_note="missing: sculta")
        self.assertIn("missing: sculta", c.payloads[0]["prompt"])

    def test_extract_json_survives_trailing_prose(self):
        self.assertIsNone(_extract_json("no json here"))
        self.assertEqual(_extract_json('{"a":1} trailing')["a"], 1)

    def test_a_truncated_plan_keeps_the_items_it_finished(self):
        """Captured from the real endpoint: the model stops mid-string at max_tokens."""
        blob = ('{"features": ['
                '{"title":"A","detail":"d","acceptance":"a","verify":"v","priority":10},'
                '{"title":"B","detail":"created a new scene player.tsc"')
        plan, _ = self._plan(blob)
        self.assertEqual([p["title"] for p in plan], ["A"], "the partial item must be dropped, not half-read")

    def test_a_plan_truncated_before_any_complete_item_yields_nothing(self):
        plan, _ = self._plan('{"features": [{"title": "A", "detail": "cut')
        self.assertEqual(plan, [])

    def test_strings_inside_json_are_not_walked_as_structure(self):
        blob = ('{"features": [{"title": "Braces } and quotes \\" and commas, everywhere", '
                '"detail": "}{[", "acceptance": "a", "verify": "v", "priority": 5}]}')
        plan, _ = self._plan(blob)
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["detail"], "}{[")
        self.assertIn('"', plan[0]["title"])

    def test_a_truncated_array_with_braces_inside_strings_still_salvages_cleanly(self):
        blob = ('{"features": [{"title": "Tricky } { content", "detail": "a{[b", '
                '"acceptance": "ok", "verify": "v", "priority": 5}, '
                '{"title": "half written", "detail": "cut')
        plan, _ = self._plan(blob)
        self.assertEqual([p["title"] for p in plan], ['Tricky } { content'])


class PushGuardTests(unittest.TestCase):
    def test_push_is_refused_by_default_and_says_which_switch_opens_it(self):
        d = Guard().check_git(["git", "push", "origin", "main"])
        self.assertFalse(d.allowed)
        self.assertIn("allow_push", d.reason)

    def test_opting_in_allows_a_plain_push_only(self):
        g = Guard(allow_push=True)
        self.assertTrue(g.check_git(["git", "push", "origin", "main"]).allowed)
        self.assertEqual(g.check_git(["git", "push", "origin", "main"]).tier, Tier.RISK)

    def test_force_tag_mirror_and_bulk_push_stay_refused_when_opted_in(self):
        g = Guard(allow_push=True)
        for argv in (["git", "push", "--force", "origin"], ["git", "push", "-f"],
                     ["git", "push", "--force-with-lease"], ["git", "push", "--tags"],
                     ["git", "push", "--all"], ["git", "push", "--mirror"],
                     ["git", "push", "--delete", "origin", "main"],
                     ["git", "push", "-u", "origin", "main"]):
            self.assertFalse(g.check_git(argv).allowed, argv)

    def test_enabling_the_git_lane_never_opens_the_shell_lane(self):
        """The deny-list must still fire on `git push` through the shell, or opt-in becomes a
        second way out that no one audited."""
        g = Guard(allow_push=True, allow_shell=True)
        d = g.check_shell("cd proj && git push origin main")
        self.assertFalse(d.allowed)
        self.assertEqual(d.matched, "git-push")

    def test_destructive_git_is_still_blocked_with_push_enabled(self):
        g = Guard(allow_push=True)
        self.assertFalse(g.check_git(["git", "reset", "--hard"]).allowed)
        self.assertFalse(g.check_git(["git", "clean", "-fdx"]).allowed)
        self.assertFalse(g.check_git(["git", "filter-branch", "--all"]).allowed)


class GitManagerPushTests(unittest.TestCase):
    """Real git, real bare remote: the push lane is either proven or it is not shipped."""

    def setUp(self):
        import shutil
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-ap-git-"))
        self.work = self.tmp / "work"
        self.work.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.work, check=True)
        subprocess.run(["git", "init", "-q", "--bare", str(self.tmp / "remote.git")], check=True)
        (self.work / "game.gd").write_text("extends Node\n", encoding="utf-8")
        self.cfg = load_config(workspace=self.work)
        self.caps = Caps(self.cfg, self.work)
        self.jail = WorkspaceJail(self.work, self.cfg.safety.deny_write_globs)
        self.gm = GitManager(self.cfg, self.caps, self.jail,
                             Guard(allow_push=False), journal=None)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _commit_something(self):
        self.gm.ensure_repo()
        self.gm.commit("feat: first", evidence="godot_cli_validate: 0 errors")

    def test_push_is_refused_while_the_switch_is_off(self):
        self._commit_something()
        r = self.gm.push(remote="origin")
        self.assertFalse(r.ok)
        self.assertEqual(r.kind, "push-disabled")
        self.assertIn("--push", r.hint)
        self.assertIn("autodiscovery", r.hint, "the hint must name the one command that exists")
        self.assertNotIn("autopilot", r.hint, "…and not the verb the parser deleted")

    def test_push_names_the_exact_fix_when_no_remote_is_configured(self):
        self.cfg.safety.allow_push = True
        self.gm.guard = Guard(allow_push=True)
        self._commit_something()
        r = self.gm.push(remote="origin")
        self.assertFalse(r.ok)
        self.assertEqual(r.kind, "no-remote")
        self.assertIn("remote add origin", r.hint)

    def test_a_verified_commit_reaches_a_real_remote_when_the_operator_opted_in(self):
        self.cfg.safety.allow_push = True
        self.gm.guard = Guard(allow_push=True)
        self._commit_something()
        subprocess.run(["git", "remote", "add", "origin", str(self.tmp / "remote.git")],
                       cwd=self.work, check=True)
        r = self.gm.push(remote="origin")
        self.assertTrue(r.ok, r.error)
        self.assertEqual(self.gm.pushes, 1)
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=self.work,
                             capture_output=True, text=True).stdout.strip()
        heads = subprocess.run(["git", "ls-remote", "--heads", str(self.tmp / "remote.git")],
                               capture_output=True, text=True).stdout
        self.assertIn(sha[:7], heads)

    def test_a_repo_with_no_commits_is_not_pushed(self):
        self.cfg.safety.allow_push = True
        self.gm.guard = Guard(allow_push=True)
        subprocess.run(["git", "remote", "add", "origin", str(self.tmp / "remote.git")],
                       cwd=self.work, check=True)
        r = self.gm.push(remote="origin")
        self.assertFalse(r.ok)
        self.assertEqual(r.kind, "no-branch")

    def test_the_push_tool_is_invisible_until_the_operator_opens_the_door(self):
        from gamebuilder.tools import git_manager as gmod
        names = [s.name for s in gmod.specs(self.gm)]
        self.assertNotIn("git_push", names)
        self.cfg.safety.allow_push = True
        names = [s.name for s in gmod.specs(self.gm)]
        self.assertIn("git_push", names)
        spec = next(s for s in gmod.specs(self.gm) if s.name == "git_push")
        self.assertEqual(spec.tier, Tier.RISK, "never automatic, even when visible")


class RoadmapToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-ap-tools-"))
        self.ledger = make_ledger(self.tmp)
        self.tools = RoadmapTools(self.ledger)

    def test_the_agent_can_add_work_but_cannot_mark_it_done(self):
        r = self.tools.add(title="Screen shake", detail="on hit", priority=20,
                           verify="godot_cli_test")
        self.assertTrue(r.ok)
        self.assertEqual(self.ledger.get("screen-shake").origin, "agent")
        for name in ("mark_done", "complete", "done"):
            self.assertFalse(hasattr(self.tools, name), f"{name}: the agent must not self-certify")

    def test_adding_work_you_already_queued_reports_it_instead_of_duplicating(self):
        self.tools.add(title="Screen shake", verify="godot_cli_test")
        r = self.tools.add(title="screen shake!", verify="godot_cli_test")
        self.assertEqual(len(self.ledger.features), 1)
        self.assertIn("already on the ledger", r.content)

    def test_add_accepts_a_batch(self):
        r = self.tools.add(items=[{"title": "A", "verify": "godot_cli_test"},
                                  {"title": "B", "verify": "godot_cli_test"},
                                  {"title": "C", "verify": "godot_cli_test"}])
        self.assertEqual(len(self.ledger.features), 3)
        self.assertEqual(len(r.data["added"]), 3)

    def test_a_feature_with_no_verify_is_refused_and_the_door_is_named(self):
        """The exact feature `snake_13122026_A` queued with an empty verify: "Commit working tree
        so acceptance evidence becomes git_diff-visible" — work no role can do (the commit is the
        factory's act) and no machine can decide. A wish buys sessions that can only end unverified,
        so the ledger refuses it and the refusal names the door that would make it real.
        """
        r = self.tools.add(title="Commit working tree so acceptance evidence becomes visible",
                           detail="the reviewer computes verdicts from git_diff")
        self.assertFalse(r.ok)
        self.assertIn("instrument", r.error + (r.hint or ""))
        self.assertIn("godot_cli_test", r.hint or "", "the refusal must name a door that exists")
        self.assertEqual(len(self.ledger.features), 0, "a wish never reaches the ledger")

    def test_a_verify_naming_no_shipped_tool_is_refused(self):
        r = self.tools.add(title="Commit restart_test evidence to repo",
                           verify="git log --oneline -1")
        self.assertFalse(r.ok)
        self.assertEqual(len(self.ledger.features), 0)

    def test_a_batch_keeps_the_verifiable_and_reports_the_wishes(self):
        r = self.tools.add(items=[{"title": "Run the suite", "verify": "godot_cli_test"},
                                  {"title": "Commit everything", "verify": ""}])
        self.assertTrue(r.ok)
        self.assertEqual(len(r.data["added"]), 1)
        self.assertEqual(len(r.data["refused"]), 1)
        self.assertIn("refused", r.content)

    def test_a_raw_engine_command_is_carried_onto_the_audited_door(self):
        """The planner's own repair, at the agent's door: `godot --path . --quit` is the right
        thing in the engine's vocabulary, and the registry pass is the audited door for it —
        carried with a receipt, not refused as a wish."""
        r = self.tools.add(title="Scaffold the project", verify="godot --path . --quit")
        self.assertTrue(r.ok)
        self.assertEqual(len(r.data["added"]), 1)
        f = self.ledger.get(r.data["added"][0])
        self.assertEqual(f.verify, "godot_cli_validate")
        self.assertTrue(any("carried" in c for c in r.data["carried"]))

    def test_declining_a_feature_without_a_reason_is_refused(self):
        f = self.ledger.add("Hard thing")
        self.ledger.mark_active(f.id)
        with self.assertRaises(ToolError):
            self.tools.skip(reason="nope")
        self.assertEqual(self.ledger.get(f.id).status, ACTIVE)

    def test_declining_with_a_real_reason_moves_the_loop_on(self):
        f = self.ledger.add("Hard thing")
        self.ledger.add("Easy thing")
        self.ledger.mark_active(f.id)
        r = self.tools.skip(reason="export templates are not installed")
        self.assertTrue(r.ok)
        self.assertEqual(self.ledger.get(f.id).status, BLOCKED)
        self.assertEqual(self.ledger.next().title, "Easy thing")

    def test_status_tells_the_session_what_it_owns_and_what_is_next(self):
        self.ledger.add("Mine", priority=1)
        self.ledger.add("Theirs", priority=2)
        self.ledger.mark_active("mine")
        out = self.tools.status()
        self.assertIn("active now: mine — Mine", out.content)
        self.assertIn("next up: theirs", out.content)

    def test_done_report_carries_the_receipts(self):
        f = self.ledger.add("Audited")
        self.ledger.mark_active(f.id)
        self.ledger.mark_done(f.id, "abcdef123456", "godot_cli_test 12 passed", "godot_cli_test")
        out = self.tools.done_report()
        self.assertIn("abcdef123456", out.content)
        self.assertIn("godot_cli_test", out.content)


class CliSurfaceTests(unittest.TestCase):
    """The loop is a product feature, so the command line that starts it is part of the contract."""

    def test_dry_run_needs_no_endpoint_and_shows_the_team_and_the_brief(self):
        """Zero-config check: plan a build in a bare directory with the server switched off."""
        tmp = Path(tempfile.mkdtemp(prefix="gb-ap-cli-dry-"))
        env = dict(os.environ, GB_BASE_URL="http://127.001.0.1:1/v1", PYTHONPATH=str(ROOT))
        env["GB_BASE_URL"] = "http://127.0.0.1:1/v1"
        r = subprocess.run([sys.executable, "-m", "gamebuilder", "autodiscovery",
                            "a snake that eats the grid", "--dry-run", "--no-planner"],
                           cwd=tmp, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = r.stdout
        self.assertIn("team", out)
        for role in ("designer", "engineer", "qa", "reviewer"):
            self.assertIn(role, out, f"the roster must say who would be convened: {role}")
        self.assertIn("PROJECT BRIEF", out, "the operator should see what the role is told")
        self.assertIn("Bootstrap a playable project", out)
        self.assertTrue((tmp / ".gamebuilder" / "roadmap.json").is_file(),
                        "the fallback backlog must be written, not improvised per session")
        self.assertNotIn("Traceback", out + r.stderr)

    def test_the_roadmap_ledger_is_offline_and_machine_readable(self):
        """The plan a supervisor reads: same data, two renderings, neither needs the endpoint."""
        from gamebuilder.core.roadmap import Roadmap

        tmp = Path(tempfile.mkdtemp(prefix="gb-ap-cli-rm-"))
        led = Roadmap(tmp / "roadmap.json", tmp / "ROADMAP.md")
        led.add("Boss fight", origin="operator")
        doc = [f.to_dict() for f in led.features]
        self.assertEqual(doc[0]["title"], "Boss fight")
        self.assertEqual(doc[0]["origin"], "operator")
        self.assertIn("Boss fight", led.markdown(), "the human document and the ledger agree")

    def test_the_one_command_carries_the_operators_governors(self):
        from gamebuilder.cli import COMMAND, build_parser

        a = build_parser().parse_args([COMMAND, "a", "snake", "game", "--push", "--features", "3"])
        self.assertEqual(a.push, True)
        self.assertEqual(a.features, 3)
        self.assertEqual(" ".join(a.description), "a snake game")

    def test_a_run_somebody_stopped_is_marked_and_not_counted_as_broken(self):
        """Three lines said one thing about the same fact: `not convening qa: the operator asked the
        run to stop`, `the ladder is not asked about a stop a person asked for`, and `✗ 1 — no
        machine-captured verdict`. Two of them were right and the third was an accusation, printed
        under `0 feature(s) shipped, 0 without a verified commit` so nobody could tell who was being
        blamed. The mark is the outcome's kind, not the outcome's success."""
        from gamebuilder.feed import outcome_row
        from gamebuilder.util.term import Theme

        stopped = FeatureOutcome(1, "godot-project-init", "Godot project init and headless run",
                                 "interrupted", error="stopped before qa was convened")
        broken = FeatureOutcome(2, "hud", "Score HUD", "unverified",
                                error="no green verify pass")
        t = Theme(False)
        row_stopped = outcome_row(stopped, t)
        row_broken = outcome_row(broken, t)
        self.assertIn("■", row_stopped, "a person's stop has its own mark in the timeline")
        self.assertNotIn("✗", row_stopped, "and it is not the box's failure mark")
        self.assertIn("✗", row_broken, "a feature the loop failed is still accused by name")

    def test_the_closing_block_names_the_clock_it_is_printing(self):
        """The run printed `in 51s` for a session the journal had timed at 300.7 s, three lines above
        a cycle row accounting for 283 of them. One question — how long was my run? — answered twice
        in one block, and neither answer was the one the operator was asking."""
        from gamebuilder.report import summary_lines

        tmp = Path(tempfile.mkdtemp(prefix="gb-ap-wall-"))
        ledger = make_ledger(tmp)
        ledger.set_seed("s")
        rep = type("R", (), {})()
        rep.seed, rep.wall_s, rep.stop_reason = "s", 51.0, "stopped by the operator"
        rep.outcomes, rep.done, rep.failed = [], 0, 0
        out = "\n".join(summary_lines(rep, ledger, session_wall=300.7))
        self.assertIn("5m", out, "the operator waited five minutes; the block says so")
        self.assertIn("51s", out, "and the feature loop's own share is named, not hidden")
        plain = "\n".join(summary_lines(rep, ledger))
        self.assertIn("51s", plain, "without the figure it says what it always said — no zero, no lie")

    def test_a_run_that_ends_with_the_backlog_open_names_the_door_back_in(self):
        """The 2026-12-05 `snake_03122026` run quit 72 s into a 420 s designer session with **ten
        features still queued**, and its closing block read::

            0 feature(s) shipped, 0 without a verified commit in 9m31s · 9 turns · 19 tool calls
            ■  1  —          9t  19c   444s  Project Setup and Godot Configuration
            backlog 10 open · next Neon Snake Body Implementation
            stopped interrupted

        Four lines answering "what happened", and nothing answering "what now". The one command that
        resumes this exact run — same session, same backlog — appears nowhere in what the run printed,
        and the screen still held a live-looking `steer› ` prompt. A run is allowed to stop; it is not
        allowed to stop somewhere the operator cannot find their way back from."""
        from gamebuilder.cli import COMMAND, PROGRAM
        from gamebuilder.report import summary_lines

        def block(tmp_name: str, *, queue: bool) -> str:
            tmp = Path(tempfile.mkdtemp(prefix=tmp_name))
            ledger = make_ledger(tmp)
            ledger.set_seed("s")
            if queue:
                ledger.add("Neon Snake Body Implementation", origin="agent")
            rep = type("R", (), {})()
            rep.seed, rep.wall_s, rep.stop_reason = "s", 571.0, "interrupted"
            rep.outcomes, rep.done, rep.failed = [], 0, 0
            return "\n".join(summary_lines(rep, ledger))

        out = block("gb-ap-door-", queue=True)
        self.assertIn("still queued", out, "the unfinished backlog is a fact the block owes them")
        self.assertIn("continue", out.lower())
        self.assertIn(f"{PROGRAM} {COMMAND} --resume", out,
                      "the exact command, not a description of one: `continue gamebuilder` is not a "
                      "command anybody can run — the program is `gamebuilder`, the one subcommand is "
                      "autodiscovery, and resuming is a flag")
        self.assertIn("run.json", out, "and it says what a resumption reads, so it can be checked")
        self.assertNotIn("still queued", block("gb-ap-door-empty-", queue=False),
                         "an empty backlog is not given a door either — the line is earned")

    def test_summary_lines_report_ship_versus_unverified_and_the_next_feature(self):
        from gamebuilder.report import summary_lines

        tmp = Path(tempfile.mkdtemp(prefix="gb-ap-cli-"))
        ledger = make_ledger(tmp)
        ledger.set_seed("s")
        ledger.add("Queued next")
        rep = type("R", (), {})()
        rep.seed, rep.wall_s, rep.stop_reason = "s", 120.0, "feature budget reached (2)"
        rep.outcomes = [FeatureOutcome(1, "a", "Playable prototype", "done", "deadbee1",
                                      "godot_cli_validate"),
                        FeatureOutcome(2, "b", "Score UI", "unverified",
                                       error="no green verify pass")]
        rep.done, rep.failed = 1, 1
        out = "\n".join(summary_lines(rep, ledger))
        self.assertIn("Playable prototype", out)
        self.assertIn("deadbee1", out)
        self.assertIn("Score UI", out)
        self.assertIn("Queued next", out)
        self.assertIn("feature budget", out)
        self.assertIn("1 feature(s) shipped", out)
_LIVE = os.environ.get("GAMERBUILDER_LIVE", "") == "1"


def _endpoint_up() -> bool:
    import urllib.request
    base = os.environ.get("GAMERBUILDER_BASE_URL", "http://127.0.0.1:8888/v1")
    try:
        with urllib.request.urlopen(base.rstrip("/") + "/models", timeout=4) as r:
            return bool(json.loads(r.read().decode("utf-8", "replace")).get("data"))
    except Exception:
        return False


@unittest.skipUnless(_LIVE and _endpoint_up(), "set GAMERBUILDER_LIVE=1 with the endpoint up")
class LivePlannerTests(unittest.TestCase):
    """The planner's contract is with a real qwen build: strict json_schema, real data back."""

    def test_strict_json_schema_round_trips_into_usable_features(self):
        from gamebuilder.config import LLMConfig
        from gamebuilder.llm import LLMClient
        from gamebuilder.llm.tokens import TokenEstimator
        cfg = LLMConfig(base_url=os.environ.get("GAMERBUILDER_BASE_URL",
                                                "http://127.0.0.1:8888/v1"),
                        model=os.environ.get("GAMERBUILDER_MODEL", "Qwen4-35B-FP8"))
        client = LLMClient(cfg, TokenEstimator())
        plan = plan_features(client, "Cyber-snake: a neon 3D snake eats data packets on a grid, "
                                     "dies if it hits a firewall, three waves per run",
                             caps_note="available: godot, xvfb; missing: sculta",
                             max_items=5)
        self.assertGreaterEqual(len(plan), 2, "the model produced no plan")
        for f in plan:
            self.assertTrue(f["title"] and f["verify"], f)
            self.assertIsInstance(f["priority"], int)
        self.assertEqual([f["priority"] for f in plan], sorted(f["priority"] for f in plan))

    def test_the_planner_prompt_is_byte_stable_so_the_prefix_cache_hits(self):
        """M-MODELS: the cached prefix is the system prompt. If it churns, every plan re-pays."""
        from gamebuilder.config import LLMConfig
        from gamebuilder.llm import LLMClient
        from gamebuilder.llm.tokens import TokenEstimator
        cfg = LLMConfig(base_url=os.environ.get("GAMERBUILDER_BASE_URL",
                                                "http://127.0.0.1:8888/v1"),
                        model=os.environ.get("GAMERBUILDER_MODEL", "Qwen4-35B-FP8"))
        client = LLMClient(cfg, TokenEstimator())
        real = client.complete
        seen: list[str] = []

        def spy(prompt, system="", **kw):
            seen.append(system)
            return real(prompt, system=system, **kw)

        client.complete = spy                                        # type: ignore[assignment]
        plan_features(client, "seed one", done_titles=["Done A"])
        plan_features(client, "seed one", done_titles=["Done A", "Done B"])
        self.assertEqual(len(seen), 2)
        self.assertTrue(seen[0].strip())
        self.assertEqual(seen[0], seen[1], "volatile facts must go in the user turn, not the system prompt")


class PlannerRefusalTests(unittest.TestCase):
    """Two refusals the live run paid for: toolchain work as a feature, and an item with no instrument.

    `Workspace/snake_03122026` (2026-12-03) planned, from the model:
    `Install Godot templates · verify: godot_cli_validate`. The loop convened a whole team on it — an
    engineer session, QA's engine boot, a reviewer — burned an attempt, and when it failed the ladder
    staffed `fix-no-captured-verdict-blocking-i` as a *repair* of it. An agent session cannot install
    an engine component: that is the installer's job, which checks SHA256, magic bytes and the ELF
    machine before executing anything. So the only honest ending for that feature was red — forever —
    and the ladder kept paying for it. `core/generate.py` already refuses to queue an item with no
    instrument; the planner, which is the lane that actually queued this one, did not.
    """

    LIVE = [
        {"title": "Initialize Godot Project", "detail": "Create the project and its main scene",
         "verify": "godot --path . --quit", "priority": 5},
        {"title": "Install Godot templates", "detail": "Download and install the export templates",
         "verify": "godot_cli_validate", "priority": 10},
        {"title": "Neon material for snake", "detail": "emissive PBR",
         "verify": "godot_cli_screenshot", "priority": 20},
        {"title": "Check the vibes", "detail": "make sure it feels good",
         "verify": "visually inspect the game", "priority": 30},
        {"title": "Self collision game over", "detail": "die on self-hit",
         "verify": "tests/test_collision.gd", "priority": 40},
    ]

    def _kept_titles(self, items):
        kept, refusals = refuse_unverifiable(items)
        return [i["title"] for i in kept], refusals

    def test_toolchain_work_is_refused_and_the_door_is_named(self):
        from gamebuilder.toolchain import INSTALL_DOOR
        kept, refusals = self._kept_titles(self.LIVE)
        self.assertNotIn("Install Godot templates", kept,
                         "a role session may not be convened to download an engine component")
        said = next(r for r in refusals if "Install Godot templates" in r)
        self.assertIn(INSTALL_DOOR, said,
                      "the refusal must name the door that can do it — a bare no sends the loop "
                      "back to the same call (and a hint naming a command that exits 2 is worse)")

    def test_an_item_with_no_instrument_is_refused(self):
        kept, refusals = self._kept_titles(self.LIVE)
        self.assertNotIn("Check the vibes", kept)
        self.assertTrue(any("Check the vibes" in r for r in refusals))

    def test_the_items_that_name_a_real_instrument_are_kept(self):
        kept, refusals = self._kept_titles(self.LIVE)
        self.assertEqual(kept, ["Initialize Godot Project", "Neon material for snake",
                                "Self collision game over"], refusals)
        self.assertEqual(refusals, [r for r in refusals if "Install" in r or "vibes" in r
                                    or "Initialize Godot Project" in r])

    def test_a_hand_written_engine_command_is_carried_onto_the_audited_door_not_refused(self):
        """`godot --path . --quit` is the engine's own spelling of a pass this loop already ships.

        The live run refused it — the check compared the *first word* against `"godot "`, which can
        never be true once the string has been split — and the project spent its first feature with
        nobody assigned to scaffolding it while the terminal said `names no instrument that can
        decide it`. Two wrongs in one line: the item was real work, and the raw command is also not
        the door the loop should run (the registry pass is the one with the guard, the jail, the
        capability probe, the memory admission and the one GPU seat behind it). So: carry it, and say
        that you carried it.
        """
        from gamebuilder.core.planner import is_carried
        kept, refusals = refuse_unverifiable(
            [{"title": "Initialize Godot Project", "detail": "create the project",
              "verify": "godot --path . --quit", "priority": 5}])
        self.assertEqual(len(kept), 1, "real, decidable work may not be dropped over spelling")
        self.assertEqual(kept[0]["verify"], "godot_cli_validate")
        receipts = [r for r in refusals if is_carried(r)]
        self.assertEqual(len(receipts), 1, refusals)
        self.assertIn("godot --path . --quit", receipts[0])
        self.assertIn("godot_cli_validate", receipts[0])
        self.assertEqual([r for r in refusals if not is_carried(r)], [])

    def test_a_test_command_written_by_hand_becomes_the_test_lane(self):
        kept, _ = refuse_unverifiable(
            [{"title": "Collision suite", "detail": "x", "verify": "godot --headless tests/",
              "priority": 1}])
        self.assertEqual(kept[0]["verify"], "godot_cli_test")

    def test_a_wish_is_still_a_refusal_and_never_a_receipt(self):
        # The mutation direction: if everything became a "carried" receipt, the planner would queue
        # undecidable work again and the ladder would pay for it forever.
        from gamebuilder.core.planner import is_carried
        kept, refusals = refuse_unverifiable(
            [{"title": "Check the vibes", "detail": "x", "verify": "visually inspect the game",
              "priority": 1}])
        self.assertEqual(kept, [])
        self.assertEqual([r for r in refusals if not is_carried(r)], refusals)
        self.assertFalse(any(is_carried(r) for r in refusals))

    def test_every_instrument_the_planner_accepts_is_a_shipped_tool(self):
        # The parity discipline `VERIFY_COMMANDS` and `HARNESS_ARGS` obey. A verify naming a tool that
        # does not exist is an instruction nobody can follow, and the loop would pay a team for it.
        from tests.test_tool_scope import universe
        have = set(universe().names())
        missing = {n for n in INSTRUMENTS if not n.startswith(("godot ", "make "))} - have
        self.assertFalse(missing, f"planner INSTRUMENTS names tools the registry does not ship: {missing}")

    def test_refusals_are_said_and_never_reach_the_roadmap(self):
        tmp = Path(tempfile.mkdtemp(prefix="gb-ap-plan-"))
        cfg = make_cfg(tmp)
        ledger = make_ledger(tmp)
        ledger.set_seed("3d neon snake", "3d-neon-snake")
        lines: list[str] = []
        loop = Autopilot(cfg, ledger, harness_factory=lambda *a, **k: None,
                         reporter=lines.append, sleep=lambda s: None,
                         planner=lambda seed, rm: [dict(i) for i in self.LIVE])
        added = loop._plan_more("3d neon snake")
        self.assertEqual(added, 3)
        self.assertEqual([f.title for f in ledger.features],
                         ["Initialize Godot Project", "Neon material for snake",
                          "Self collision game over"],
                         "the refused items must not be in the queue at all")
        self.assertTrue(any("planner refused" in l and "Install Godot templates" in l for l in lines),
                        f"a dropped item nobody hears is the same failure as an empty ledger: {lines}")
        self.assertTrue(
            any("planner carried" in l and "Initialize Godot Project" in l for l in lines),
            "a repair printed under `refused` is a fact about the loop mistaken for a fact about "
            f"the plan: {lines}")
        self.assertEqual([f.verify for f in ledger.features if f.title == "Initialize Godot Project"],
                         ["godot_cli_validate"], "the queue must hold the audited door")


class OperatorStopIsNotAFailureTests(unittest.TestCase):
    """A person's Ctrl-C may not spend a feature's attempts or feed the escalation ladder.

    The same run, one second later: the operator stopped the loop while QA was still queued. The
    feature was booked `unverified — QA produced no machine-captured verdict`, which is both untrue
    (nobody was asked for a verdict) and, worse, **the trigger string** the ladder's `REPAIRS` table
    matches. The next thing the loop did was queue `fix-no-captured-verdict-blocking-i` at priority 0
    and prepare to convene another team — work invented out of somebody pressing a key.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-ap-stop-"))
        self.cfg = make_cfg(self.tmp)
        self.ledger = make_ledger(self.tmp)
        self.ledger.set_seed("3d neon snake", "3d-neon-snake")
        self.ledger.add("Game over UI screen", priority=10)

    def _stopped_pipeline(self, loop, feature, seed):
        from gamebuilder.core.autopilot import INTERRUPTED
        out = FeatureOutcome(seq=feature.seq if hasattr(feature, "seq") else 1,
                             feature_id=feature.id, title=feature.title)
        out.status, out.error = INTERRUPTED, "the operator asked the run to stop"
        return out

    def test_a_stopped_feature_keeps_its_attempts_and_asks_the_ladder_nothing(self):
        lines: list[str] = []
        stuck_calls: list[Any] = []
        loop = Autopilot(self.cfg, self.ledger, harness_factory=lambda *a, **k: None,
                         reporter=lines.append, sleep=lambda s: None,
                         pipeline=self._stopped_pipeline)
        loop.cabinet.decide = lambda *a, **k: stuck_calls.append(a) or type(
            "Mv", (), {"name": "retry", "sleep_s": 0.0, "new_features": [], "hint": ""})()
        rep = loop.run("3d neon snake", max_features=1)
        feat = self.ledger.features[0]
        self.assertEqual(feat.attempts, 0,
                         f"a person's stop spent a feature attempt: {feat.attempts}")
        self.assertEqual(feat.status, "planned")
        self.assertEqual(rep.done, 0)
        self.assertEqual(rep.failed, 0, "an interrupted feature is not a failed one")
        self.assertTrue(any("ladder is not asked" in l for l in lines),
                        f"the ladder was consulted about a stop: {lines}")


class HardStopAccountingTests(unittest.TestCase):
    """What a hard stop leaves in the report has to be as true as what a normal exit leaves.

    The 2026-12-04 `snake_03122026` closing block, one screenful:

        0 feature(s) shipped, 0 without a verified commit in 15m16s (0s of it in the feature loop;
        the design, the contract and the boot took the rest) · 17 turns · 26 tool calls
        ■  0  —         17t  26c   711s  Project scaffold and headless runner

    Both lines are the loop's own, and they disagree: the row says the feature loop ran 711 s, the
    head says it ran none of the 15m16s. And the row is numbered `0` under a live line that had said
    `◆ feature 1`. Both had the same root cause — the fields were written where the *normal return*
    happens, and the second Ctrl-C unwinds that frame instead of returning through it. Rule 40
    published the outcome object for exactly this reason; these two fields were the rest of the bug.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-ap-hardstop-"))
        self.cfg = make_cfg(self.tmp)
        self.ledger = self._ledger()

    def _ledger(self):
        """A fresh queue with the one feature the run gets stopped inside of."""
        n = getattr(self, "_n", 0)
        self._n = n + 1
        ledger = make_ledger(self.tmp / f"run{n}")
        ledger.set_seed("3d neon snake", "3d-neon-snake")
        ledger.add("Project scaffold and headless runner", priority=10)
        return ledger

    def _hard_stop(self, loop, feature, seed):
        """The real `_feature_pipeline`'s shape: publish the frame, then get stopped dead in it."""
        out = FeatureOutcome(seq=0, feature_id=feature.id, title=feature.title)
        loop.publish_outcome(out)                    # the pipeline's own object, published early
        out.turns, out.tool_calls = 17, 26
        raise SystemExit(130)                        # `on_sigint` in raw mode: the second Ctrl-C

    def _loop(self, clock):
        return Autopilot(self.cfg, self.ledger, harness_factory=lambda *a, **k: None,
                         reporter=lambda m: None, sleep=lambda s: None,
                         clock=clock, pipeline=self._hard_stop)

    @staticmethod
    def _advancing(start: float = 1_000.0, step: float = 300.0):
        """A clock that moves — each reading is a quarter of an hour later.

        The loop is timed by reading this clock several times per feature, so an unwinding pipeline
        genuinely sits *later* than the `t0` the cycle stamped. A frozen clock is the other test.
        """
        state = {"t": start}

        def tick() -> float:
            now = state["t"]
            state["t"] = now + step
            return now
        return tick

    def test_the_report_still_knows_how_long_the_loop_was_busy(self):
        loop = self._loop(self._advancing())
        with self.assertRaises(SystemExit):
            loop.run("3d neon snake", max_features=1)
        # The stop lands 711 s after the loop started — mid-feature, which is the whole point.
        # (The clock advances on every read inside the pipeline so the arithmetic is the loop's own.)
        rep = loop.report
        self.assertEqual(len(rep.outcomes), 1, "the published frame must survive the unwind")
        self.assertGreater(rep.wall_s, 0.0,
                           "`0s of it in the feature loop` over a 711 s feature row is two answers "
                           "to one question, and the wrong one is the headline")

    def test_the_clock_moves_with_the_clock_it_is_measured_against(self):
        """A wall clock that never moves must not be able to produce a confident non-zero either."""
        loop = self._loop(lambda: 5_000.0)
        with self.assertRaises(SystemExit):
            loop.run("3d neon snake", max_features=1)
        self.assertEqual(loop.report.wall_s, 0.0)     # the loop said 0 because 0 s went past

    def test_the_feature_the_stop_caught_keeps_its_number(self):
        loop = self._loop(self._advancing())
        with self.assertRaises(SystemExit):
            loop.run("3d neon snake", max_features=1)
        out = loop.report.outcomes[0]
        self.assertEqual(out.seq, 1,
                         "the live line said `◆ feature 1` and the summary row says `0`; the loop "
                         "numbers its features, so the number may not depend on which frame "
                         "happened to allocate the outcome")

    def test_the_number_is_the_same_on_both_paths(self):
        """The other direction, and the one that keeps this honest: the number is the loop's.

        A pipeline that *returns* its outcome gets `seq` stamped by `_run_pipeline`; the unwinding one
        gets it from `publish_outcome`. If those two ever disagree, the timeline row and the summary row
        stop being the same feature — which is the drift `outcome_row` exists to prevent.
        """
        def returning(loop, feature, seed):
            out = FeatureOutcome(seq=0, feature_id=feature.id, title=feature.title)
            loop.publish_outcome(out)
            out.status = "done"
            return out

        loop = Autopilot(self.cfg, self._ledger(), harness_factory=lambda *a, **k: None,
                         reporter=lambda m: None, sleep=lambda s: None,
                         pipeline=returning)
        rep = loop.run("3d neon snake", max_features=1)
        self.assertEqual(rep.outcomes[0].seq, 1)

        loop = Autopilot(self.cfg, self._ledger(), harness_factory=lambda *a, **k: None,
                         reporter=lambda m: None, sleep=lambda s: None,
                         clock=self._advancing(), pipeline=self._hard_stop)
        with self.assertRaises(SystemExit):
            loop.run("3d neon snake", max_features=1)
        self.assertEqual(loop.report.outcomes[0].seq, rep.outcomes[0].seq,
                         "the feature the stop caught is numbered differently from the one that "
                         "finished — the two rows are then not the same feature")


if __name__ == "__main__":
    unittest.main(verbosity=2)
