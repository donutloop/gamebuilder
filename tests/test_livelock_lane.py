"""The livelock lane: a refusal that cannot be satisfied must be *named*, not re-bought.

Why this file exists (a measurement, not a hypothesis): a 26-hour unattended run on this box, 26
features, ~40M tokens, hundreds of engine boots, **zero commits and zero tracebacks**. Every feature
died with the reviewer's own sentence — "the diff contains only build artifacts and metadata, I cannot
verify the implementation" — and the loop's response to an identical answer was to buy another
four-to-seven role sessions and ask again. The per-session circuit breaker could not see it, because
each session is disposable: the failure is *across* sessions.

The assertions below are deliberately asymmetric, in the direction AGENTS.md demands:

* the guard may **stop paying** for a lane that would only reprint its own verdict;
* it may **name** a wait-for cycle and write a note a human can act on;
* it may **never** make a feature pass, lift a bar, or widen a role — several tests here exist only to
  catch this lane becoming a way to ship what the reviewer refused;
* and no skip is ever derived from a missing measurement: an unmeasured session is unknown, not idle.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.config import load_config                                     # noqa: E402
from gamebuilder.core import factory as F                                      # noqa: E402
from gamebuilder.core.livelock import (LivelockLedger, SCRATCH_FILES, content_fingerprint,   # noqa: E402
                                       fingerprint)
from gamebuilder.core.roadmap import PLANNED, Roadmap                          # noqa: E402
from gamebuilder.tools.git_manager import is_bookkeeping                       # noqa: E402

from tests.test_factory import GOOD_QA, FakeGit, TeamFactory                   # noqa: E402


class LedgerTests(unittest.TestCase):
    """Counting a verdict is only honest if *changing the bytes* is allowed to change the answer."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-livelock-"))
        self.led = LivelockLedger(self.tmp, clock=lambda: 1000.0)

    def test_the_same_refusal_about_the_same_bytes_three_times_is_a_stall(self):
        inputs = {"tree": "abc123", "spec": {"id": "f1"}}
        self.assertEqual(self.led.note_verdict("reviewer", "review-changes", "f1", inputs=inputs), 1)
        self.assertEqual(self.led.note_verdict("reviewer", "review-changes", "f1", inputs=inputs), 2)
        self.assertIsNone(self.led.stalled(target="f1"), "two is a pattern, not yet a verdict")
        self.assertEqual(self.led.note_verdict("reviewer", "review-changes", "f1", inputs=inputs), 3)
        v = self.led.stalled(target="f1")
        self.assertIsNotNone(v, "three identical answers about identical bytes is a fact about the ask")
        self.assertEqual(v.lane, "reviewer")
        self.assertEqual(v.inputs, fingerprint(inputs))

    def test_an_edit_rearms_the_review(self):
        """The whole guard rests on this: a verdict about *different* bytes is history, not a forecast."""
        a = {"tree": "a"}
        for _ in range(3):
            self.led.note_verdict("reviewer", "review-changes", "f1", inputs=a)
        self.assertIsNotNone(self.led.stalled(target="f1"))
        self.assertIsNone(self.led.stalled(target="f1", inputs={"tree": "b"}),
                          "somebody changed a file; asking the reviewer again is a new question")
        self.assertEqual(self.led.note_verdict("reviewer", "review-changes", "f1", inputs={"tree": "b"}),
                         1, "the count restarts on new bytes rather than inheriting the old grudge")

    def test_the_wait_for_cycle_is_named_only_when_both_lanes_are_actually_stuck(self):
        """One refusal is a review; a cycle is a deadlock, and the two must not be confused."""
        for _ in range(3):
            self.led.note_verdict("reviewer", "review-changes", "f1", inputs={"tree": "a"})
        self.assertEqual(self.led.deadlock(), [],
                         "the release lane is not stuck, so nothing is waiting on it")
        for _ in range(3):
            self.led.note_verdict("release", "no-commit", "f1", inputs={"tree": "a"})
        cycle = self.led.deadlock()
        self.assertEqual(cycle[:2], ["reviewer", "release"])
        self.assertEqual(cycle[-1], cycle[0], "a cycle must close, or it is only a dependency")
        line = self.led.diagnosis()
        self.assertIn("reviewer", line)
        self.assertIn("release", line)
        self.assertIn("staffed", line,
                      "the line names what the loop does about it, not who it is waiting for")

    def test_a_lone_refusal_says_nothing_and_writes_nothing(self):
        self.led.note_verdict("reviewer", "review-changes", "f1", inputs={"tree": "a"})
        self.assertEqual(self.led.unresolved(), [])
        self.assertEqual(self.led.diagnosis(), "")

    def test_the_loop_never_leaves_a_request_for_help_on_disk(self):
        """`NEEDS_OPERATOR.md` is deleted, and a file like it must not come back.

        Every lane that ran out of ideas used to write a bullet into it and carry on, which read as
        diligence and behaved as an idle wait for a human who is never there. The facts stay on the
        machine plane (`unresolved()`, `status()`), and the *action* is a staffed feature or a changed
        approach — never a note.
        """
        for _ in range(4):
            self.led.note_verdict("reviewer", "review-changes", "f1", inputs={"tree": "a"})
            self.led.note_verdict("release", "no-commit", "f1", inputs={"tree": "a"})
        self.led.note_unresolved(lane="architecture", target="f1", reason="four gates refuse it")
        self.assertTrue(self.led.unresolved(), "the fact is kept")
        self.assertTrue(self.led.diagnosis(), "and it can be said")
        for name in ("NEEDS_OPERATOR.md", "BLOCKERS.md", "NEEDS_HUMAN.md"):
            self.assertFalse((self.tmp / name).exists(),
                             f"{name} is the asking-for-help file again")
        for attr in ("write_escalation", "escalation", "note_operator", "clear_operator_notes"):
            self.assertFalse(hasattr(self.led, attr), f"the API may not grow the old door back: {attr}")

    def test_an_unmeasured_session_is_never_read_as_wrote_nothing(self):
        """The fixed-point skip must be earned by measurements; `None` is unknown, not guilty."""
        inputs = {"tree": "a"}
        self.led.note_attempt("f1", inputs=inputs, mutated=None, roles=4)
        self.led.note_attempt("f1", inputs=inputs, mutated=None, roles=4)
        self.assertEqual(self.led.no_progress("f1", inputs), "",
                         "two sessions that recorded no calls prove nothing about what they touched")
        self.led.note_attempt("f1", inputs=inputs, mutated=False, roles=4)
        self.assertEqual(self.led.no_progress("f1", inputs), "", "still only one measured no-write")
        self.led.note_attempt("f1", inputs=inputs, mutated=False, roles=4)
        why = self.led.no_progress("f1", inputs)
        self.assertIn("byte-identical", why)
        self.assertIn("wrote nothing", why)

    def test_a_shipped_attempt_clears_the_ladder(self):
        inputs = {"tree": "a"}
        for _ in range(3):
            self.led.note_verdict("reviewer", "review-changes", "f1", inputs=inputs)
        self.led.note_attempt("f1", inputs=inputs, shipped=True, mutated=True)
        self.assertIsNone(self.led.stalled(target="f1"),
                          "something shipped: a healthy project must not be treated as a stuck one")

    def test_the_fingerprint_ignores_the_loops_own_note_taking(self):
        """The trap this test exists to keep: `docs/ERRORS.md` is rewritten on every halt.

        If the input digest counted it, the breaker's own log line would report "the inputs moved" and
        reset the counter every single time — a watchdog with amnesia, which is the failure this whole
        lane was written to end. The judge judges code.
        """
        (self.tmp / "GodotProject").mkdir()
        (self.tmp / "docs").mkdir()
        (self.tmp / "GodotProject" / "main.gd").write_text("extends Node3D\n", encoding="utf-8")
        (self.tmp / ".gamebuilder").mkdir()
        (self.tmp / ".gamebuilder" / "livelock.json").write_text("{}", encoding="utf-8")
        base = content_fingerprint(self.tmp)
        for name in ("ERRORS.md", "STATE.md", "ROADMAP.md"):
            (self.tmp / "docs" / name).write_text("a halt! a halt! " * 50, encoding="utf-8")
        (self.tmp / ".gamebuilder" / "verdicts").mkdir()
        (self.tmp / ".gamebuilder" / "verdicts" / "v.json").write_text('{"exit":1}', encoding="utf-8")
        self.assertEqual(content_fingerprint(self.tmp)["tree"], base["tree"],
                         "the loop writing its own diary is not the author making a change")
        (self.tmp / "GodotProject" / "main.gd").write_text("extends Node3D\nfunc a():\n\tpass\n",
                                                           encoding="utf-8")
        self.assertNotEqual(content_fingerprint(self.tmp)["tree"], base["tree"],
                            "rewriting identical bytes must not read as progress, and real edits must")

    def test_a_rewritten_file_with_identical_bytes_is_not_progress(self):
        (self.tmp / "a.gd").write_text("extends Node\n", encoding="utf-8")
        before = content_fingerprint(self.tmp)["tree"]
        (self.tmp / "a.gd").write_text("extends Node\n", encoding="utf-8")
        self.assertEqual(content_fingerprint(self.tmp)["tree"], before,
                         "mtime is not a fact about the work; content is")

    def test_the_harnesss_own_scratch_file_is_not_the_authors_work(self):
        """The instrument that made the eight-hour run's stall counter decorative.

        Measured on `Workspace/snake` (2026-12-02, 8 h, 15 features, 0 commits): the reviewer said
        one sentence about one empty project six times, and the ledger recorded six *different*
        input digests with `since_inputs` stuck at 1 — so `STALL_THRESHOLD` was unreachable and the
        loop bought ~30 reviewer sessions to hear it. The reason is `tools/gb_eval_gen.gd`: every
        `godot_cli_eval` call rewrites that file inside the project with the snippet it is about to
        run, and QA calls it several times per feature. The scanner already refuses to treat it as
        project source (`godot_project.SKIP_FILES`); the judge must agree with the scanner, or the
        loop's own instrumentation reports "the author changed something" on the author's behalf.
        """
        from gamebuilder.tools import godot_project
        tools = self.tmp / "GodotProject" / "tools"
        tools.mkdir(parents=True)
        (self.tmp / "GodotProject" / "main.gd").write_text("extends Node3D\n", encoding="utf-8")
        gen = tools / "gb_eval_gen.gd"
        gen.write_text("extends SceneTree\n", encoding="utf-8")
        base = content_fingerprint(self.tmp)
        for i in range(5):                       # five QA eval passes between two reviews
            gen.write_text(f"extends SceneTree\nfunc _gb_user():\n\tvar x = {i}\n", encoding="utf-8")
            self.assertEqual(content_fingerprint(self.tmp)["tree"], base["tree"],
                             "the eval lane rewrote its own scratch file and the loop called that "
                             "progress — the livelock guard can never reach its threshold")
        # mutation guard the other way: excluding the scratch must not become excluding everything
        (self.tmp / "GodotProject" / "main.gd").write_text(
            "extends Node3D\nfunc go():\n\treturn 1\n", encoding="utf-8")
        self.assertNotEqual(content_fingerprint(self.tmp)["tree"], base["tree"],
                            "an author's real edit must still move the digest")
        # and the two vocabularies may not drift apart: the scanner and the judge judge one project
        self.assertEqual(set(SCRATCH_FILES), set(godot_project.SKIP_FILES),
                         "livelock.SCRATCH_FILES and godot_project.SKIP_FILES name the same "
                         "harness-written files; one drifting means the judge believes an instrument")

    def test_a_torn_ledger_is_kept_and_the_run_goes_on(self):
        self.led.note_verdict("reviewer", "review-changes", "f1", inputs={"tree": "a"})
        self.led.path.write_text("{ not json", encoding="utf-8")
        again = LivelockLedger(self.tmp)
        self.assertIsNotNone(again._corrupt)
        self.assertTrue(again._corrupt.is_file(), "the torn bytes are evidence, not trash")
        self.assertEqual(again.note_verdict("reviewer", "review-changes", "f1", inputs={"tree": "a"}), 1)

    def test_the_lane_can_never_make_a_claim_pass(self):
        """Structure, not intent: nothing that decides pass/fail is allowed to read this ledger."""
        offenders = []
        for name in ("quality.py", "evidence.py", "acceptance.py", "guard.py", "roadmap.py",
                     "agent.py"):
            for p in ROOT.rglob(name):
                if "templates" in p.parts or "__pycache__" in p.parts:
                    continue
                src = p.read_text(encoding="utf-8", errors="replace")
                if "import livelock" in src or "from .livelock" in src or "from ..core.livelock" in src:
                    offenders.append(str(p.relative_to(ROOT)))
        self.assertEqual(offenders, [], f"{offenders} deciding on the ledger's word is a reopened gate")
        # The stronger form, from the imports rather than the prose: this module physically cannot reach
        # the toolkit, a gate or a scope, because it does not import them.
        mine = (ROOT / "gamebuilder" / "core" / "livelock.py").read_text(encoding="utf-8")
        external = sorted({m for line in mine.splitlines()
                           for m in [line.strip()] if m.startswith(("import ", "from "))})
        self.assertTrue(external, "the module should import something")
        allowed = ("json", "hashlib", "os", "time", "dataclasses", "pathlib", "typing", "logging",
                   "__future__")
        for line in external:
            mod = line.split()[1].lstrip(".")
            self.assertIn(mod.split(".")[0], allowed,
                          f"{line}: a lane that imports the toolkit can widen a role or lift a bar")


class _Guarded:
    """One feature, attempted repeatedly, with a reviewer that never changes its mind."""

    def __init__(self, behaviour=None, verdicts=("changes",), git=None, **cfg_over):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-livelock-fac-"))
        cfg = load_config(workspace=self.tmp)
        cfg.autopilot.idle_sleep_s = 0.0
        cfg.autopilot.minutes_per_feature = 0.0
        cfg.autopilot.max_turns_per_feature = 20
        for k, v in cfg_over.items():
            setattr(cfg.autopilot, k, v)
        self.ledger = Roadmap(self.tmp / ".gamebuilder" / "roadmap.json",
                              self.tmp / "docs" / "ROADMAP.md")
        self.ledger.set_seed("neon snake")
        self.ledger.add(title="Add neon materials", detail="emissive materials on the snake",
                        priority=1, verify="godot_cli_validate")
        self.git = git or FakeGit({})
        self.team = TeamFactory(behaviour=behaviour or {"qa": GOOD_QA}, git=self.git,
                                verdicts=list(verdicts))
        self.gf = F.GameFactory(cfg, self.ledger, reporter=lambda m: None,
                                sleep=lambda s: None)
        self.gf.harness_factory = self.team
        self.report = None

    def attempt(self, n=1):
        """Re-attempt the *same* feature n times — what `rotate`/`revive` do on a stuck project."""
        fid = self.ledger.open_features()[0].id
        for _ in range(n):
            f = self.ledger.get(fid)
            f.status, f.attempts, f.note = PLANNED, 0, ""
            self.ledger.save()
            self.report = self.gf.run("neon snake", max_features=1)
        return fid

    def role_count(self, role, since):
        return sum(1 for h in self.team.built[since:] if h.role == role)

    @property
    def flags(self):
        return " ".join(f for o in (self.report.outcomes if self.report else []) for f in o.flags)

    @property
    def errors(self):
        return " ".join(o.error for o in (self.report.outcomes if self.report else []))


class ReprintGuardTests(unittest.TestCase):
    """The 26-hour failure, reproduced with the real supervisor and a fake team."""

    def test_the_loop_stops_buying_an_answer_it_already_has(self):
        g = _Guarded()
        g.attempt(1)
        first = g.role_count("reviewer", 0)
        self.assertGreater(first, 0, "the reviewer must start out being convened")
        g.attempt(3)
        later = g.role_count("reviewer", len(g.team.built) - 1)
        self.assertIn("refused these exact bytes", g.flags)
        self.assertIn("not convened", g.flags)
        self.assertLess(later, first,
                        "the reviewer kept being asked about bytes nobody moved")

    def test_the_guard_is_never_a_way_to_ship_what_the_reviewer_refused(self):
        g = _Guarded()
        g.attempt(4)
        self.assertEqual(g.git.commits, [],
                         "a skipped review is a cheaper refusal, not a consent")
        self.assertEqual(g.report.done, 0)
        errs = g.errors
        self.assertTrue("review blocked the commit" in errs or "review withheld" in errs,
                        f"neither the review nor its standing refusal stopped it: {errs[:200]}")

    def test_a_repeated_refusal_becomes_a_different_approach_not_a_note(self):
        """CrashLoop's lesson kept (the reason is persisted, not painted); the person's inbox deleted.

        What the loop may not do with a refusal that will not move is write "a person has to decide
        this" into a file and carry on as if it had been handled. Here the ladder decomposed the
        feature into the sub-tasks that were actually missing (`author the files`, `wire it in`,
        `prove it`) — a changed approach, taken by the loop, from the machine facts.
        """
        g = _Guarded()
        g.attempt(3)
        self.assertFalse((g.tmp / ".gamebuilder" / "NEEDS_OPERATOR.md").exists(),
                         "there is no ask-a-human file to write into")
        titles = [str(getattr(f, "title", "")) for f in g.ledger.features]
        self.assertTrue(any(t != "Add neon materials" for t in titles),
                        f"nothing changed about how the work is approached: {titles}")
        self.assertTrue(any("the reviewer refused these exact bytes" in f
                            for f in [g.flags]),
                        "the refusal is still said out loud, with the count and the bytes")

    def test_a_wait_for_cycle_becomes_a_p0_task_the_loop_can_do(self):
        """Both lanes stuck waiting on each other → one priority-0 feature naming the refusal.

        The classical cure for a wait-for cycle is to change what one of the lanes is given, and every
        lane in this graph belongs to the loop — so the block is staffed, not announced.
        """
        g = _Guarded()
        for _ in range(3):
            g.gf.livelock.note_verdict("release", "no-commit", "add-neon-materials",
                                       inputs={"tree": "unborn"})
        g.attempt(3)
        item = next((f for f in g.ledger.features
                     if "Unblock" in str(getattr(f, "title", ""))), None)
        self.assertIsNotNone(item, "the cycle became no work the loop can do: %s"
                                    % [str(getattr(f, "title", "")) for f in g.ledger.features])
        self.assertEqual(getattr(item, "priority", None), 0)
        detail = str(getattr(item, "detail", ""))
        self.assertIn("byte-identical", detail)
        self.assertIn("reviewer", detail,
                      "the task quotes which lane refused, about which bytes")
        self.assertFalse((g.tmp / ".gamebuilder" / "NEEDS_OPERATOR.md").exists())

    def test_an_edit_reattracts_the_reviewer(self):
        g = _Guarded()
        g.attempt(2)
        self.assertIn("refused these exact bytes", g.flags)
        before = len(g.team.built)
        (g.tmp / "GodotProject").mkdir(exist_ok=True)
        (g.tmp / "GodotProject" / "neon_materials.gd").write_text(
            "extends Node3D\nfunc build():\n\treturn 1\n", encoding="utf-8")
        g.attempt(1)
        self.assertEqual(sum(1 for h in g.team.built[before:] if h.role == "reviewer"), 2,
                         "new bytes must be judged again — the guard is about repetition, not about work")

    def test_the_knob_rebuys_the_verdict_but_still_does_not_commit_anything(self):
        g = _Guarded(review_reprint_guard=False)
        g.attempt(3)
        self.assertNotIn("refused these exact bytes", g.flags)
        self.assertEqual(g.git.commits, [], "switching the governor off may not un-block a commit")

    def test_the_role_scopes_are_untouched_by_escalation(self):
        """Guidance and escalation are data: a stuck run may not widen a role to unstick itself."""
        g = _Guarded(behaviour={"qa": GOOD_QA, "engineer": {"tool_calls": ["fs_read"]}})
        g.attempt(3)
        for h in g.team.built:
            only = getattr(h.agent, "allow_only", None)
            self.assertTrue(only is None or "git_commit" not in (only or []),
                            "no lane in this file may hand a role the commit tool")
        self.assertEqual(g.git.commits, [])

    def test_the_reprint_guard_survives_an_eval_pass_between_the_reviews(self):
        """The eight-hour run, one level up: the guard must still fire when the harness writes bytes.

        Without `SCRATCH_FILES` this fails — every review is booked against a fresh digest, the
        counter resets, and the reviewer is convened again. That is what cost the box eight hours and
        39M tokens for an empty scene: the reviewer said the same sentence six times.
        """
        g = _Guarded(behaviour={"qa": dict(GOOD_QA, writes={
            "GodotProject/tools/gb_eval_gen.gd": "extends SceneTree\n# {seq}\n"})})
        g.attempt(1)
        self.assertGreater(g.role_count("reviewer", 0), 0,
                           "the reviewer starts out being convened, scratch file or no scratch file")
        g.attempt(3)
        self.assertIn("refused these exact bytes", g.flags,
                      "the reviewer kept being asked about bytes nobody moved, because the harness "
                      "moved its own between the reviews")
        self.assertEqual(g.git.commits, [])

    def test_an_author_edit_between_reviews_still_buys_a_fresh_review(self):
        """The other half of the same knife: excluding the harness's file may not exclude the work."""
        g = _Guarded(behaviour={"qa": dict(GOOD_QA, writes={
            "GodotProject/tools/gb_eval_gen.gd": "extends SceneTree\n# {seq}\n"})})
        g.attempt(1)
        (g.tmp / "GodotProject").mkdir(exist_ok=True)
        (g.tmp / "GodotProject" / "snake.gd").write_text("extends Node2D\nclass_name Snake\n", encoding="utf-8")
        before = len(g.team.built)
        g.attempt(1)
        self.assertEqual(sum(1 for h in g.team.built[before:] if h.role == "reviewer"), 2,
                         "a real edit must be judged again — the guard counts repetitions about the "
                         "same bytes, not repetitions of a sentence")

    def test_a_skipped_reviewer_leaves_its_refusal_in_place(self):
        """Mutation-checked: delete the `review withheld` branch in the commit gate and this fails.

        The tempting bug is to treat "we did not ask the reviewer again" as "nobody objected". The
        refusal is on record against these exact bytes; skipping the session saves the invoice, not the
        answer. This is the one assertion in this file that a careless optimisation would break.
        """
        g = _Guarded()
        g.attempt(4)
        self.assertIn("standing refusal", g.flags)
        self.assertEqual(g.git.commits, [])
        self.assertEqual(g.report.done, 0)


class NoProgressGateTests(unittest.TestCase):
    """A build system does not re-run a pass whose inputs did not change; neither should the team."""

    def test_a_third_team_on_unchanged_bytes_is_said_not_bought(self):
        behaviour = {"qa": GOOD_QA, "engineer": {"tool_calls": ["fs_read"]},
                     "artist": {"tool_calls": ["fs_read"]}, "designer": {"tool_calls": ["fs_read"]}}
        g = _Guarded(behaviour=behaviour)
        g.attempt(2)
        before = len(g.team.built)
        g.attempt(1)
        roles = [h.role for h in g.team.built[before:]]
        self.assertIn("engineer", roles, "the author always runs; only measurement is skipped")
        self.assertNotIn("qa", roles, "the bytes are the ones QA already measured")
        self.assertNotIn("reviewer", roles)
        self.assertIn("byte-identical", g.flags)

    def test_a_session_that_wrote_something_defeats_the_gate(self):
        behaviour = {"qa": GOOD_QA, "engineer": {"tool_calls": ["fs_write"]}}
        g = _Guarded(behaviour=behaviour)
        g.attempt(3)
        self.assertNotIn("byte-identical", g.flags,
                         "the author touched files: the measurement lanes are owed another look")

    def test_an_unmeasured_author_keeps_the_team_whole(self):
        """No calls recorded is *unknown*; skipping QA on that would be a fail-open in a costume."""
        behaviour = {"qa": GOOD_QA}          # engineer/artist record no tool calls at all
        g = _Guarded(behaviour=behaviour)
        g.attempt(3)
        self.assertNotIn("byte-identical", g.flags)


class UnresolvedRecordTests(unittest.TestCase):
    """One unresolved refusal is one record, however many features tripped over it (rule 9).

    The live project's deleted `NEEDS_OPERATOR.md` held four identical bullets, one per feature, for
    one architecture that would not validate. The duplication was the bug the first version of this
    class guarded; the *file* was the bigger one — an inbox for a human is how a lane files paperwork
    instead of solving, so the record now lives on the machine plane and the action lives in the
    roadmap.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / ".gamebuilder"
        self.ledger = LivelockLedger(self.dir)

    def _bullets(self) -> list[str]:
        """One rendered line per distinct unresolved refusal."""
        return [f"{r['lane']}/{r['kind']} {r['target']} {r['reason']}"
                for r in self.ledger.unresolved()]

    def test_the_same_refusal_about_one_lane_is_one_record(self):
        for feature in ("bootstrapping", "grid-locked", "food spawning", "game-over screen"):
            self.ledger.note_unresolved(lane="architecture", target=feature,
                                        reason="no module contract exists for this project")
        rows = [r for r in self.ledger.unresolved() if r["lane"] == "architecture"]
        self.assertEqual(len(rows), 1,
                         f"one refusal recorded {len(rows)} times: {rows}")
        self.assertEqual(rows[0]["repeat"], 4,
                         "the repetition is the CrashLoop half of the receipt, kept as a number")
        # Every target is *kept*: the record answers "what is this loop stuck on?" and the answer has
        # to be checkable against the features, not folded away into a count.
        kept = [n for n in self.ledger.status()["unresolved"] if n["lane"] == "architecture"]
        self.assertTrue(kept and all("bootstrapping" in r["target"] for r in kept))
        for feature in ("grid-locked", "food spawning", "game-over screen"):
            self.assertIn(feature, kept[0]["target"],
                          "a folded target is a lost fact, not a shorter line")

    def test_a_different_refusal_still_gets_its_own_record(self):
        # Deduping may not become a cap: two refusals are two things to fix.
        self.ledger.note_unresolved(lane="architecture", target="a",
                                    reason="no module contract exists for this project")
        self.ledger.note_unresolved(lane="adr", target="a",
                                    reason="no accepted decision covers scripts/player.gd")
        self.assertEqual(len(self._bullets()), 2)

    def test_a_repeat_of_the_same_target_is_not_a_second_target(self):
        for _ in range(5):
            self.ledger.note_unresolved(lane="architecture", target="the same feature",
                                        reason="no module contract exists for this project")
        rows = [r for r in self.ledger.unresolved() if r["lane"] == "architecture"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["target"], "the same feature")
        self.assertEqual(rows[0]["repeat"], 5)

    def test_clearing_happens_when_the_thing_moves(self):
        self.ledger.note_unresolved(lane="architecture", target="f9", reason="gate refuses it")
        self.assertTrue([r for r in self.ledger.unresolved() if r["target"] == "f9"])
        self.assertEqual(self.ledger.clear_unresolved(lane="architecture", target="f9"), 1)
        self.assertEqual([r for r in self.ledger.unresolved() if r["target"] == "f9"], [])


if __name__ == "__main__":
    unittest.main()
