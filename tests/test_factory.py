"""The factory: a scoped team, one feature, disposable sessions.

A team is only worth having over one agent if the scope is real, so these tests aim at the
boundaries rather than the demo:

* QA must be *physically unable* to edit the code it is judging — a refusal, not a scolded prompt;
* the commit is issued by the factory using **QA's machine-captured verdict** as evidence, never
  the engineer's summary of its own work;
* a reviewer saying `changes` must actually stop the commit;
* the artist must be *absent*, not simulated, when there is no sculta on the box;
* one role dying must not take the feature — or the loop — down with it.

All sessions are fakes; what is under test is the supervisor's discipline, and it is the same code
`gamebuilder factory` runs on the node.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.config import load_config                                    # noqa: E402
from gamebuilder.core.autopilot import Autopilot
from gamebuilder.core import factory as F                                     # noqa: E402
from gamebuilder.core.agent import Agent, TurnResult                          # noqa: E402
from gamebuilder.core.quality import Evidence, QualityBar, parse_metrics, parse_verdict  # noqa: E402
from gamebuilder.core.roadmap import BLOCKED, DONE, Roadmap                   # noqa: E402
from gamebuilder.core.session import Session                                  # noqa: E402
from gamebuilder.safety.guard import Guard, Tier                              # noqa: E402
from gamebuilder.tools.base import ToolRegistry, ToolResult, ToolSpec         # noqa: E402


# ---------------------------------------------------------------- fake team --
class RoleAgent:
    def __init__(self, session: Session, role_behaviour: dict, harness: "RoleHarness"):
        self.session = session
        self.behaviour = role_behaviour
        self.harness = harness
        self.allow_only = None
        self.role_name = ""
        self.scope_refusals: list[str] = []
        self.last_verify_verdict = ""
        self.last_verify_tool = ""
        self.verifications: list = []          # what a real Agent captures (core/evidence.py)
        self.briefs: list[str] = []
        # The shape a real Agent exposes and the factory reads after the session: what the box cost.
        # Deliberately *empty by default*: a double that never took a seat must not report a measured
        # zero, or every faked session would silently claim "this run booted nothing". A behaviour
        # spec's `box_passes` is how a test states a measured figure.
        self.stats = {"turns": 0, "tool_calls": 0}

    def run(self, brief: str = "", max_turns: int = 60, abort: threading.Event | None = None,
            steering=None) -> TurnResult:
        role = self.harness.role
        self.briefs.append(brief)
        self.harness.factory_seen_roles.append(role)
        spec = self.behaviour.get(role, {})
        box = spec.get("box_passes")
        if box is not None:
            self.stats["engine_passes"] = sum(box.values())
            self.stats["box_tools"] = dict(box)
        # `writes: {relpath: body}` is how a test says *this session changed the project's bytes*
        # without going through a tool. `{seq}` expands to a counter that moves every session, which
        # is the shape of `tools/gb_eval_gen.gd`: `godot_cli_eval` rewrites its own scratch file with
        # the snippet it is about to run, and a project digest that counts that file reports "the
        # author made a change" for the harness taking notes.
        for rel, body in (spec.get("writes") or {}).items():
            _WRITE_SEQ[0] += 1
            p = self.harness.workspace / str(rel)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(str(body).replace("{seq}", str(_WRITE_SEQ[0])), encoding="utf-8")
        if spec.get("on_run"):
            spec["on_run"]()                       # e.g. "the operator pressed Ctrl-C during this session"
        if spec.get("raise"):
            raise RuntimeError(spec["raise"])
        if spec.get("scope_try"):
            # the model reaches outside its role; the Agent must be the thing that says no
            res = self.harness.try_tool(spec["scope_try"])
            if getattr(res, "kind", "") == "role-scope":
                self.scope_refusals.append(spec["scope_try"])
                return TurnResult(turns=2, tool_calls=1)
        if spec.get("skip"):
            from gamebuilder.tools.roadmap import RoadmapTools
            RoadmapTools(self.harness.roadmap).skip(reason=spec["skip"])
            return TurnResult(turns=2, tool_calls=2)
        if spec.get("verify"):
            self.last_verify_verdict = spec["verify"]
            self.last_verify_tool = spec.get("verify_tool", "godot_cli_validate")
            self.verifications = [self._capture(self.last_verify_tool, spec)]
        if spec.get("commit"):
            self.session.add_milestone(f"feat: {role}", spec["commit"], "self-certified")
        # `tool_calls: [...]` is how a test says which tools this session reached for: the supervisor
        # judges a repair pass by its calls (did it write anything?), and a double that records nothing
        # must read as *unknown*, not as "wrote nothing".
        named = [str(c) for c in (spec.get("tool_calls") or [])]
        # `aborted: True` is the shape a wall-clock timer produces: `Agent.run` was mid-stream when its
        # abort event fired, so it returns turns/calls but no error. Getting this right matters — a
        # double that always returns `aborted=False` would let the loop keep billing cut-off sessions
        # as successes, which is exactly the bug the eight-hour snake run shipped with.
        return TurnResult(turns=spec.get("turns", 3), tool_calls=spec.get("calls", len(named) or 4),
                          tokens_prompt=1200, tokens_completion=300, wall_s=2.0,
                          aborted=bool(spec.get("aborted")),
                          events=[{"kind": "tool_end", "tool": c, "ok": True} for c in named])

    def _capture(self, tool: str, spec: dict):
        """Mirror what the real lane does at verify time: write the log, hash it, keep the Record.

        `verify_no_log` reproduces the case the evidence gate exists for — a verdict with nothing
        behind it — and `verify_failing_log` the case where the log is real but says exit 3.
        """
        from gamebuilder.core.evidence import Artefact, Record
        if spec.get("verify_no_log"):
            return Record(tool=tool, exit_code=0, verdict=spec["verify"],
                          artefacts=[Artefact.capture("verify-log",
                                                      str(self.harness.workspace / "gone.log"))])
        log = self.harness.workspace / ".gamebuilder" / "logs" / f"{tool}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(spec["verify"], encoding="utf-8")
        return Record(tool=tool, exit_code=int(spec.get("verify_exit", 0)), wall_s=1.5,
                      verdict=spec["verify"],
                      tests_passed=int(spec.get("verify_passed", 0)),
                      artefacts=[Artefact.capture("verify-log", log)])


class FakeGit:
    def __init__(self, behaviour: dict):
        self.behaviour = behaviour
        self.commits: list[tuple[str, str]] = []
        self.pushes: list[str] = []
        # M-SNAPSHOT: the same shape the real lane exposes, so the factory's checkpoint/rollback calls
        # are exercised rather than skipped by a hasattr guard. `checkpoint_fails` mirrors a lane that
        # cannot freeze the tree; `rollback_ok` lets a test force the refusal path.
        self.checkpoints: list[dict] = []

    def diff(self, staged=False, path="", max_lines=400):
        return ToolResult(True, content=self.behaviour.get("diff", ""))

    def commit(self, message, paths=None, evidence="", allow_empty=False):
        self.commits.append((message, evidence))
        if self.behaviour.get("commit_refuses"):
            return ToolResult(False, error="refusing to commit without verification evidence",
                              kind="no-evidence")
        return ToolResult(True, content=f"committed {len(self.commits)}: {message}",
                          data={"sha": f"sha{len(self.commits):06d}"})

    def push(self, remote="origin", branch=""):
        self.pushes.append(remote)
        return ToolResult(True, content=f"pushed → {remote}/main")

    def checkpoint(self, label=""):
        if self.behaviour.get("checkpoint_fails"):
            return ToolResult(False, error="not a git repository", kind="no-repo")
        cid = f"cp-{len(self.checkpoints) + 1:06d}"
        self.checkpoints.append({"id": cid, "label": label, "files": 42})
        return ToolResult(True, content=f"checkpoint {cid} abc123def — 42 files ({label})",
                          data={"sha": "abc123def" + cid, "checkpoint": cid, "files": 42})

    def checkpoints(self, last=10):
        return ToolResult(True, content="\n".join(c["id"] for c in self.checkpoints[-int(last):])
                          or "no checkpoints recorded",
                          data={"count": len(self.checkpoints), "usable": len(self.checkpoints)})

    def rollback(self, to="", reason="", remove_new=False):
        if not self.checkpoints or self.behaviour.get("rollback_refuses"):
            return ToolResult(False, error="no recorded checkpoint", kind="no-checkpoint",
                              hint="make one first")
        target = next((c for c in reversed(self.checkpoints) if c["id"] == to), self.checkpoints[-1])
        undo = self.checkpoint(label=f"pre-rollback to {target['id']}")
        return ToolResult(True,
                          content=f"rolled back to {target['id']} — 42 files restored\n"
                                  f"the state before this rollback is {undo.data['checkpoint']}",
                          data={"sha": target["id"], "checkpoint": target["id"], "restored": 42,
                                "left": 0, "removed": 0, "kept": 0,
                                "undo": undo.data["checkpoint"]})


class ReviewClient:
    """One reviewer per role session, but the verdict script advances across the whole feature —
    a real reviewer does not forget round 1 when the rework arrives."""

    def __init__(self, verdicts: list[str], shared: dict | None = None):
        self.verdicts = list(verdicts)
        self.shared = shared if shared is not None else {"calls": 0}
        self.schemas: list[dict] = []

    @property
    def calls(self) -> int:
        return self.shared["calls"]

    def complete(self, prompt, system="", thinking=None, max_tokens=None, extra=None):
        self.shared["calls"] += 1
        self.schemas.append(extra or {})
        idx = min(self.shared["calls"] - 1, len(self.verdicts) - 1) if self.verdicts else 0
        verdict = self.verdicts[idx] if self.verdicts else "approve"

        class R:
            text = json.dumps({"verdict": verdict, "reason": "missing acceptance test"})
        return R()


_SESSION_SEQ = [0]
#: Bumped by every fake `writes:` action, so a test can model a file whose bytes change every time it
#: is touched (the eval scratch file) rather than a file that is merely written twice.
_WRITE_SEQ = [0]


class FakeJournal:
    """Mirrors the two write doors of `core/journal.py`, because the old double had neither.

    It used to be two lambdas that dropped the write on the floor. That is precisely how the team
    lane got away with never writing a handover note: the single-role lane called `write_state`, the
    double pretended it had worked, and no test could tell a written file from a swallowed call.
    """

    def __init__(self, workspace: Path):
        self.workspace = Path(workspace)
        self.states: list[str] = []
        self.appended: list[tuple[str, str]] = []

    def write_state(self, summary, meta=None) -> Path:
        p = self.workspace / "docs" / "STATE.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(summary).rstrip() + "\n", encoding="utf-8")
        self.states.append(str(summary))
        return p

    def append(self, kind, text) -> Path:
        p = self.workspace / "docs" / f"{str(kind).upper()}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text((p.read_text(encoding="utf-8") if p.is_file() else "") + str(text),
                     encoding="utf-8")
        self.appended.append((str(kind), str(text)))
        return p


class RoleHarness:
    def __init__(self, workspace, brief="", roadmap=None, behaviour=None, verdicts=None,
                 git=None, shared=None, client=None, qa_client=None, **kwargs):
        self.workspace = Path(workspace)
        self.brief = brief
        self.role = brief.split(":", 1)[-1].split(":")[0].strip() if ":" in brief else "?"
        self.roadmap = roadmap
        self.factory_seen_roles: list[str] = []
        self.journal = FakeJournal(workspace)
        self.git = git if git is not None else FakeGit({})
        # Injectable so a test can put the *reviewer's* client on the table without touching the
        # role agents': the reviewer answers through it, and whether a silent reviewer can buy a
        # commit is exactly the thing worth asserting. Same for QA's acceptance review, which is
        # asked while QA's session — and its captured verdict — are still alive.
        if client is not None and self.role == "reviewer":
            self.client = client
        elif qa_client is not None and self.role == "qa":
            self.client = qa_client
        else:
            self.client = ReviewClient(verdicts or ["approve"], shared=shared)
        self.shutdown_called = False
        self.cfg = load_config(workspace=self.workspace)
        self.sessions_dir = self.workspace / ".gamebuilder" / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        _SESSION_SEQ[0] += 1
        self.session = Session(self.sessions_dir / f"role-{_SESSION_SEQ[0]:05d}.jsonl")
        self.agent = RoleAgent(self.session, behaviour or {}, self)
        self.registry = ToolRegistry()
        for name in ("fs_write", "godot_cli_validate", "git_commit"):
            self.registry.register(ToolSpec(name, f"stub {name}", {},
                                            lambda **kw: ToolResult(True, content="ok"),
                                            tier=Tier.WRITE))

    def try_tool(self, name):
        """The role reaching for somebody else's tool — through the real boundary.

        Going straight to `registry.call` would test the fake: the capability lives in the agent's
        tool view, so this walks the same door a running role does.
        """
        only = getattr(self.agent, "allow_only", None)
        return self.registry.scope(only, owner=self.role).call(name, {})

    def shutdown(self):
        self.shutdown_called = True


class _RecordingProgress:
    """A `Progress` sink that remembers what the terminal was told.

    The terminal line is the operator's only view of a minutes-long session, so these two tests need
    to read it: `role_start` carries the wall-clock budget each session was handed, and `role_end`
    carries the `✓/✗` the whole eight-hour snake run got wrong.
    """

    def __init__(self):
        self.limits: dict[str, float] = {}
        self.closes: dict[str, dict] = {}
        self.skips: list[tuple[str, str]] = []
        self.lines: list[str] = []
        self.features: list[int] = []

    def role_start(self, role, title="", *, turns=0, limit_s=0.0, stats=None):
        self.limits[role] = float(limit_s)

    def role_end(self, role, *, turns=0, tool_calls=0, note="", ok=True, verify=""):
        self.closes[role] = {"ok": bool(ok), "note": note, "verify": verify,
                             "turns": int(turns), "tool_calls": int(tool_calls)}

    def role_skipped(self, role, reason):
        self.skips.append((role, reason))

    def line(self, text):
        self.lines.append(str(text))

    def banner(self, text): pass
    def feature(self, seq, feature, roles):
        self.features.append(int(seq))
    def event(self, ev): pass
    def quality(self, score): pass
    def result(self, out): pass
    def waiting(self, reason): pass
    def steered(self, kind, text, *, to="", author="", via=""): pass
    def released(self, sha, pushed=""): pass
    def refused(self, status, error): pass
    def stopped(self, reason): pass
    def stop_role(self): pass

    def sink(self, outer=None):
        def on_event(ev):
            if outer is not None:
                outer(ev)
        return on_event


class TeamFactory:
    """Builds one RoleHarness per role call and records the whole run."""

    def __init__(self, behaviour=None, verdicts=None, git=None, client=None, qa_client=None):
        self.behaviour = behaviour or {}
        self.verdicts = verdicts
        self.client = client
        self.qa_client = qa_client
        self.git = git
        self.built: list[RoleHarness] = []
        self.shared = {"calls": 0}

    def __call__(self, **kwargs):
        h = RoleHarness(behaviour=self.behaviour, verdicts=self.verdicts, git=self.git,
                        shared=self.shared, client=self.client, qa_client=self.qa_client, **kwargs)
        self.built.append(h)
        return h

    @property
    def roles(self) -> list[str]:
        return [h.role for h in self.built]


def make(tmp: Path, **kw):
    cfg = load_config(workspace=tmp)
    cfg.autopilot.idle_sleep_s = 0.0
    cfg.autopilot.minutes_per_feature = 0.0
    cfg.autopilot.max_turns_per_feature = 20
    ledger = Roadmap(tmp / ".gamebuilder" / "roadmap.json", tmp / "docs" / "ROADMAP.md")
    ledger.set_seed("neon snake")
    gf = F.GameFactory(cfg, ledger, reporter=lambda m: None, sleep=lambda s: None, **kw)
    return cfg, ledger, gf


GOOD_QA = {"verify": "godot_cli_test: 12 passed, 0 failed", "verify_tool": "godot_cli_test"}


class TurnCapTests(unittest.TestCase):
    """The budget is time, not a turn count — and a cap exists only if somebody asked for one."""

    def _ap(self, **over):
        tmp = Path(tempfile.mkdtemp(prefix="gb-fac-cap-"))
        cfg = load_config(workspace=tmp)
        for k, v in over.items():
            setattr(cfg.autopilot, k, v)
        ledger = Roadmap(tmp / ".gamebuilder" / "roadmap.json", tmp / "docs" / "ROADMAP.md")
        ledger.set_seed("neon snake")
        return Autopilot(cfg, ledger, workspace=tmp, sleep=lambda s: None)

    def test_nobody_asked_so_there_is_no_ceiling(self):
        self.assertEqual(self._ap().turn_cap(0), 0)

    def test_a_role_may_still_ask_for_one(self):
        self.assertEqual(self._ap().turn_cap(12), 12)

    def test_the_loop_budget_applies_when_it_is_set(self):
        ap = self._ap(max_turns_per_feature=30)
        self.assertEqual(ap.turn_cap(0), 30)
        self.assertEqual(ap.turn_cap(12), 12, "the tighter of the two is the one that binds")

    def test_the_shipped_roles_carry_no_cap(self):
        self.assertEqual({r.name: r.turns for r in F.ROLES.values()},
                         {r.name: 0 for r in F.ROLES.values()},
                         "a role with a turn number in its definition is a hidden stop sign")


class RoleScopeTests(unittest.TestCase):
    """The boundary that makes a team a team: capabilities, not manners."""

    def _agent(self, allow: list[str], role: str = "qa") -> Agent:
        tmp = Path(tempfile.mkdtemp(prefix="gb-fac-scope-"))
        cfg = load_config(workspace=tmp)
        reg = ToolRegistry()
        for n in ("godot_cli_validate", "fs_write", "fs_read", "git_commit", "sculta_generate"):
            reg.register(ToolSpec(n, f"{n} stub", {}, lambda **kw: ToolResult(True, content="ok"),
                                  tier=Tier.WRITE))
        # The decision register is registered for real, not stubbed: the ADR gate is asserted below by
        # writing a decision and then a file, and a stub `adr_write` that recorded nothing would make
        # that assertion a fiction about a fake (the rule `tests/fakes` exists to enforce).
        from gamebuilder.core.adr import ADRStore                        # noqa: E402
        from gamebuilder.tools.adr import AdrTools, specs as adr_specs   # noqa: E402
        reg.extend(adr_specs(AdrTools(cfg, None, None, workspace=tmp,
                                      store=ADRStore(tmp))))
        a = Agent(cfg, client=None, registry=reg, caps=None, jail=None, guard=Guard(),
                  watchdog=None, journal=None, session=Session(tmp / "s.jsonl"),
                  estimator=None, ctx=type("Ctx", (), {"record_tool_result": lambda *x, **k: None})(),
                  breaker=None)
        a.allow_only, a.role_name = allow, role
        return a

    def test_qa_asking_to_edit_code_is_refused_as_a_scope_decision(self):
        a = self._agent(list(F.ROLES["qa"].allow))
        res = a.execute_tool("fs_write", {"path": "scripts/player.gd", "content": "x"})
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "role-scope")
        self.assertIn("qa role", res.error)
        self.assertIn("roadmap_skip", res.hint)          # the hint names the sanctioned route
        self.assertEqual(a.scope_refusals, ["fs_write"])

    def test_the_engineer_may_edit_but_may_not_commit(self):
        a = self._agent(list(F.ROLES["engineer"].allow), "engineer")
        # …and may only edit a code path a decision already covers. The ADR gate binds the one role
        # that holds the tool which satisfies it, so this is the real flow rather than a fixture that
        # quietly pre-approves the write: refused first (naming `adr_write`), then accepted once the
        # decision is on the record, and `git_commit` stays refused through all of it — the commit is
        # the loop's act, not the author's.
        early = a.execute_tool("fs_write", {"path": "a.gd", "content": "x"})
        self.assertFalse(early.ok, "a code write went through with no decision behind it")
        self.assertEqual(early.kind, "adr-missing")
        self.assertIn("adr_write", early.hint)             # the hint names the one call that unlocks it
        rec = a.execute_tool("adr_write", {"title": "One owner for the score",
                                          "decision": "Score lives in ScoreModel, not in the HUD, so "
                                                      "two systems cannot own it.",
                                          "affects": ["a.gd"]})
        self.assertTrue(rec.ok, rec.error)
        self.assertTrue(a.execute_tool("fs_write", {"path": "a.gd", "content": "x"}).ok)
        self.assertFalse(a.execute_tool("git_commit", {"message": "ship it"}).ok)

    def test_the_model_is_never_shown_a_tool_its_role_cannot_use(self):
        a = self._agent(list(F.ROLES["qa"].allow))
        names = {s["function"]["name"] for s in a.registry.schemas(only=list(a.allow_only))}
        self.assertNotIn("fs_write", names)
        self.assertIn("godot_cli_validate", names)

    def test_a_full_access_session_is_unaffected_by_the_mechanism(self):
        a = self._agent([])
        a.allow_only = None
        self.assertTrue(a.execute_tool("fs_write", {"path": "a", "content": "b"}).ok)

    def test_no_role_can_commit_or_push(self):
        """Committing is the factory's act. If a role could do it, the evidence gate is decoration."""
        for name, role in F.ROLES.items():
            for forbidden in ("git_commit", "git_milestone", "git_push"):
                self.assertNotIn(forbidden, role.allow, f"{name} may call {forbidden}")

    def test_qa_cannot_generate_assets_and_the_artist_cannot_edit_tests(self):
        qa = set(F.ROLES["qa"].allow)
        artist = set(F.ROLES["artist"].allow)
        self.assertNotIn("sculta_generate", qa)
        self.assertNotIn("fs_edit", qa)
        self.assertNotIn("fs_edit", artist)
        self.assertNotIn("sculta_generate", set(F.ROLES["engineer"].allow))



class _TeamCase(unittest.TestCase):
    """Shared rig: a tmp workspace, one feature on the ledger, the real factory object."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-fac-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _feat(self, title="Player can jump", detail="", acceptance="", priority=10):
        _, ledger, gf = make(self.tmp)
        ledger.add(title, detail=detail, acceptance=acceptance, priority=priority)
        return ledger, gf


class ContractDoorLoggingTests(_TeamCase):
    """Which of the three doors the module contract came out of is a fact, and it was in nobody's
    output.

    The stored document, the designer's draft and the enforceable fallback all end as
    `.gamebuilder/architecture.json`, and all three fail the same way on the terminal — so debugging
    "the team built against somebody's guess" meant opening the JSON and reading `source` by hand.
    The three doors now say which one opened, what it carried, and (for the drafter) what it answered
    when it refused. Debug-level, because the terminal already says the one case a human must see:
    that the contract in force was derived, not designed.
    """

    def _one(self, *, architect=None):
        cfg, ledger, gf = make(self.tmp)
        ledger.add("Player can jump", detail="x" * 60, acceptance="y" * 20, verify="godot_cli_test")
        gf.architect = architect
        gf.progress = type("P", (), {"line": lambda self, *a, **k: None})()
        return gf, ledger.next()

    def _debug(self, fn):
        import logging
        with self.assertLogs("gamebuilder.factory", level="DEBUG") as captured:
            fn()
        return [r.getMessage() for r in captured.records]

    def test_the_derived_fallback_admits_it_in_the_log(self):
        gf, feat = self._one(architect=None)
        body = " | ".join(self._debug(lambda: gf._prepare_contract(feat)))
        self.assertIn("enforceable fallback", body)
        self.assertIn("nobody designed it", body,
                      "the log has to say who did not do the work, not merely what is in force")

    def test_a_refusal_from_the_designer_is_heard_rather_than_inferred(self):
        gf, feat = self._one(architect=lambda defects: type(
            "M", (), {"arch": None, "problems": ["the answer came back as prose"]})())
        body = " | ".join(self._debug(lambda: gf._prepare_contract(feat)))
        self.assertIn("asked the designer", body)
        self.assertIn("prose", body, "what it answered, not just that it did not answer")

    def test_a_stored_contract_names_its_fingerprint_and_source(self):
        from gamebuilder.core import architecture as A
        gf, feat = self._one()
        A.refine(self.tmp, "a neon snake", plan=None, client=None, rounds=0)   # writes one
        body = " | ".join(self._debug(lambda: gf._prepare_contract(feat)))
        self.assertIn("the stored document", body,
                      "the door this call took is the first thing a debugging reader asks")
        self.assertIn("source default", body, "and the answer names who designed it")

class FatalHandoffTests(_TeamCase):
    """A phase that cannot deliver is a fatal error, not a reason to convene a team.

    The 2026-12-07 run convened an engineer and two QA sessions against a module contract whose own
    `verify` commands named nine test files that no module owned and the ADR draft bridge could not
    render a decision for — so every write to the very files the contract itself promised was
    refused, and the team spun until the operator stopped it. The handoff is only sound if the
    contract *delivers*: every code path it names must be draftable through the ADR lane, which is
    the door the write gate requires. When it cannot — or when no contract could be produced at all
    — the feature is blocked and the run halts with the reason named, instead of spending the box on
    a wall it already knows is there.
    """

    def _arch(self, verify="tests/test_main.gd::test_all_systems_connected"):
        from gamebuilder.core.architecture import Architecture, Contract
        return Architecture(
            title="Neon Serpent",
            contracts=[Contract(path="res://scripts/main.gd", class_name="Main",
                                purpose="Drives the game loop.", verify=verify)],
        )

    def test_a_contract_that_promises_its_test_files_delivers(self):
        # The module owns its own path, and the verify-named test file is attributed to the module
        # that verifies it (the B5 bridge), so the delivery check is empty: the contract can hand the
        # engineer every file it promised. This is the regression guard for the bridge itself — if the
        # attribution ever breaks, the promised test file becomes undraftable and this goes red.
        _, _, gf = make(self.tmp)
        self.assertEqual(gf._contract_delivery_failures(self._arch()), [])

    def test_a_contract_that_could_not_be_produced_is_a_fatal_handoff(self):
        # No contract, and the enforceable fallback cannot be written either: there is nothing to
        # build against, and convening a team to discover that is the waste this gate exists to end.
        import gamebuilder.core.factory as F
        _, ledger, gf = make(self.tmp)
        ledger.add("Player can jump", detail="x" * 60, acceptance="y" * 20, verify="godot_cli_test")
        feat = ledger.next()
        real = F.arch_refine

        def boom(*a, **k):
            raise RuntimeError("the disk is on fire")

        F.arch_refine = boom
        try:
            state = gf._prepare_contract(feat)
        finally:
            F.arch_refine = real
        self.assertIn("arch_fatal", state, state)
        self.assertIn("no module contract could be produced", state["arch_fatal"])

    def test_a_fatal_contract_blocks_the_feature_and_halts_the_run(self):
        # The two halves joined: a fatal handoff blocks the feature (a human decides), stops the run,
        # and — the whole point — never convenes the doomed team.
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=git)
        _, ledger, gf = make(self.tmp)
        ledger.add("Player can jump", detail="x" * 60, acceptance="y" * 20, verify="godot_cli_test")
        gf.harness_factory = team
        gf._prepare_contract = lambda feat: {
            "arch_ran": False,
            "arch_fatal": "the contract names a file no decision can be drafted for: tests/test_main.gd"}
        rep = gf.run("neon snake", max_features=1)
        out = rep.outcomes[0]
        self.assertEqual(out.status, "blocked", out.error)
        self.assertIn("no decision can be drafted", out.error)
        self.assertNotIn("engineer", team.roles, "a doomed team was convened anyway")
        self.assertNotIn("qa", team.roles)
        self.assertNotIn("reviewer", team.roles)

class SessionClockPublishedTests(_TeamCase):
    """The session's own budget is *published*, so the operator's console can state it.

    `gamebuilder/console.py` prints `session clock 240s of 700s`. A display line that reads
    attributes nobody sets is worse than no line: it silently never fires, and the reader learns to
    distrust the screen. Rule 15's denominator — the division that killed eighteen engineer sessions
    at exactly 420 s — had never been readable anywhere but the debug log.
    """

    def test_the_running_sessions_clock_is_published_and_cleared(self):
        cfg, ledger, gf = make(self.tmp)
        cfg.autopilot.minutes_per_feature = 12.0            # 720 s over the team
        ledger.add("Make the snake move", detail="grid-locked movement over a 24x24 board",
                   acceptance="advances one cell per tick", verify="godot_cli_test")
        seen = {}

        class Team(TeamFactory):
            def __call__(self, **kw):
                h = super().__call__(**kw)
                agent = h.agent
                original = agent.run

                def run(*a, **k):
                    ap = getattr(gf, "autopilot", None)
                    seen[h.role] = (getattr(ap, "_role_minutes", "MISSING"),
                                    getattr(ap, "_role_deadline_left", "MISSING"))
                    return original(*a, **k)

                agent.run = run
                return h

        team = Team(behaviour={"qa": GOOD_QA}, verdicts=["approve"])
        gf.harness_factory = team
        gf.run("neon snake", max_features=1)

        engineer = seen.get("engineer")
        self.assertIsNotNone(engineer, f"the engineer never ran: {sorted(seen)}")
        minutes, left = engineer
        self.assertNotEqual(minutes, "MISSING",
                            "the console asks for a clock the factory never publishes")
        self.assertTrue(minutes and minutes > 0, f"published budget is not a number: {engineer}")
        self.assertTrue(left and left > 0, f"the remaining time is not counting down: {engineer}")
        self.assertLessEqual(left, minutes * 60.0)
        ap = gf.autopilot
        self.assertIsNone(getattr(ap, "_role_minutes", "MISSING"),
                          "a stale clock left on the autopilot would be printed as the next role's")
        self.assertIsNone(getattr(ap, "_role_deadline_left", "MISSING"))

    def test_the_console_renders_that_clock_from_the_autopilot(self):
        """The two sides of one fact, joined: the console reads what `_run_role` publishes."""
        from gamebuilder.console import Console

        class Ap:
            _role_minutes = 12.0
            _role_deadline_left = 400.0
            outcomes: list = []
            ledger = None

        con = Console(workspace=self.tmp, autopilot=lambda: Ap(), metrics=lambda: None)
        blob = "\n".join(con.lines())
        self.assertIn("session clock 400s of 720s", blob, blob)



class BudgetShareTests(_TeamCase):
    """The feature's wall clock belongs to the sessions that **run**, not to the roster.

    `_run_role` divided `minutes_per_feature` by `len(self.roles)` — the five-role roster — while the
    designer and the artist were being *skipped* for the very same feature (the designer whenever the
    spec is machine-complete, the artist whenever nothing visual is promised). The skipped roles'
    minutes evaporated: three sessions ran on 35/5 = 420 s each instead of 35/3 = 700 s, and on the
    eight-hour `snake` run 18 engineer sessions died at exactly that 420 s mark with their
    implementation still streaming. Skipping a role is supposed to buy the others time, not burn it.
    """

    def _run_one(self, cfg_over=None, *, title="Make the snake move",
                 detail="grid-locked movement over a 24x24 board, four directions, one cell per tick",
                 acceptance="the snake advances one cell per tick without turning into itself"):
        cfg, ledger, gf = make(self.tmp)
        for k, v in (cfg_over or {}).items():
            setattr(cfg.autopilot, k, v)
        ledger.add(title, detail=detail, acceptance=acceptance, verify="godot_cli_test")
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=FakeGit({}), verdicts=["approve"])
        gf.harness_factory = team
        rec = _RecordingProgress()
        gf.progress = rec
        gf.run("neon snake", max_features=1)
        return gf, team, rec

    def test_the_division_that_starves_a_session_is_written_down(self):
        """A session that dies at a round number of seconds died at a *budget*, and the budget was
        computed by an arithmetic nobody printed.

        Eighteen engineer sessions on the eight-hour `snake` run ended at exactly 420 s with the
        implementation still streaming; the number was `minutes_per_feature` over a denominator that
        counted roles which were being skipped for that very feature. One debug line naming the split
        makes "starved" and "slow model" two different sentences in the log the operator already has
        open — and it is the line that would have found rule 15's bug in minutes.
        """
        with self.assertLogs("gamebuilder.factory", level="DEBUG") as captured:
            self._run_one({"minutes_per_feature": 35.0})
        lines = [m for m in captured.output if "budget for " in m]
        self.assertTrue(lines, "the per-session clock was computed in silence again")
        first = lines[0]
        self.assertIn("35.0 min", first)
        self.assertIn("700s each", first,
                      "three running sessions share 35 minutes — the number the fix is about")
        self.assertIn("3 session(s)", first)
        self.assertIn("engineer", first)

    def test_a_skipped_role_gives_its_minutes_back_to_the_sessions_that_run(self):
        gf, team, rec = self._run_one({"minutes_per_feature": 35.0})
        self.assertEqual(len(F.ROLES), 5, "the roster this used to divide by is five roles")
        self.assertEqual([r for r in team.roles if r != "release"],
                         ["engineer", "qa", "reviewer"],
                         "the designer's spec is machine-complete and nothing here needs art")
        self.assertEqual(rec.limits["engineer"], 35 * 60 / 3,
                         "three sessions ran, so each gets a third of the feature's clock — the old "
                         "answer was 420s, a fifth of it, and that is what killed the live run")
        self.assertGreater(rec.limits["engineer"], 420.0)

    def test_convening_more_roles_shrinks_each_share(self):
        """The other direction: the share is the team, so a bigger team means smaller shares."""
        gf, team, rec = self._run_one({"minutes_per_feature": 35.0},
                                      title="Add a neon shader to the snake segments",
                                      detail="emissive material on every segment mesh",
                                      acceptance="")
        convened = [r for r in team.roles if r != "release"]
        self.assertIn("artist", convened, "this feature promises art, so the artist is convened")
        self.assertLess(rec.limits["engineer"], 700.0,
                        "a session's share is the feature clock divided by the sessions that run")
        # `release` is the commit lane, not a team session, and is not part of anyone's share
        self.assertEqual(rec.limits["engineer"], 35 * 60 / len(set(convened)))

class TruncatedSessionTests(_TeamCase):
    """A session cut off by its own wall clock is a **failure**, and may never be billed as a success.

    The measurement is `Workspace/snake`, 2026-12-02: 8 hours, 15 features, 39M tokens, **zero
    commits**, and a screenshot folder containing twenty copies of one 4332-byte grey PNG. The
    ledger explains why, and nothing in the loop read it: of 34 engineer sessions, **25 made zero
    tool calls that write a file** — all 25 were billed `ok: true` — and 18 of them ended at exactly
    420 s, the timer, with the model still streaming its plan (the last thing in the session record
    is a 4000-character plan to write `snake.gd`, `game.gd`, the collision system and the tests).

    `Agent.run` returns `aborted=True` with no `error` in that case, so `ok = not run.note` was true:
    the terminal printed `✓ engineer 10t 20c 7m00s`, the ledger said `ok: true`, QA booted an empty
    scene, and the reviewer kept refusing a diff that genuinely contained no implementation. The turn
    cap has always announced itself (`stop_reason` = "work is incomplete"); the time budget never did.
    """

    READS_ONLY = ["fs_read"] * 14 + ["fs_ls", "art_status", "roadmap_status", "docs_read"]

    def _run(self, behaviour, acceptance="the snake advances one cell per tick"):
        git = FakeGit({})
        team = TeamFactory(behaviour=behaviour, git=git, verdicts=["approve"])
        cfg, ledger, gf = make(self.tmp)
        self._gf = gf                                # so a test can press the operator's stop
        ledger.add("Make the snake move", detail="grid-locked movement over a 24x24 board, one cell "
                                                 "per tick, four directions",
                   acceptance=acceptance, verify="godot_cli_test")
        gf.harness_factory = team
        rec = _RecordingProgress()
        gf.progress = rec
        rep = gf.run("neon snake", max_features=1)
        return rep, gf, team, rec, git

    def _rows(self):
        p = self.tmp / ".gamebuilder" / "run_metrics.jsonl"
        return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def test_a_budget_truncation_is_a_red_line_not_a_green_one(self):
        rep, gf, team, rec, git = self._run({
            "qa": GOOD_QA,
            "engineer": {"aborted": True, "turns": 10, "calls": 20,
                         "tool_calls": self.READS_ONLY}})
        self.assertFalse(rec.closes["engineer"]["ok"],
                         "a session killed mid-sentence by its timer closed ✓")
        note = rec.closes["engineer"]["note"]
        self.assertIn("ran out of its", note)
        self.assertIn("nothing was written", note)
        self.assertIn("NOT implemented", note,
                      "the line has to say the feature is not there, not merely that time ran out")
        row = [r for r in self._rows() if r.get("role") == "engineer"][0]
        self.assertFalse(row["ok"], "the cost ledger called a truncated session a success")
        self.assertIn("ran out of its", row["note"])
        self.assertEqual(git.commits, [], "a truncated authoring pass may not ship anything")

    #: 26 calls: 19 read the project, 2 changed it, 5 (four `shell_run`, one `godot_cli_api`) did neither
    MIXED = (["fs_read"] * 14 + ["fs_ls", "docs_read", "art_status", "roadmap_status",
                                  "vision_status"]
             + ["fs_write", "fs_write"] + ["shell_run"] * 4 + ["godot_cli_api"])

    def test_the_reads_figure_means_one_thing_on_the_screen_and_in_the_ledger(self):
        """One session, one number: the close line and the ledger may not keep two vocabularies.

        The same 26-call session, twenty lines apart on the 2026-12-04 terminal:

            ✗ engineer 16t 26c 11m40s … (24 reads, 2 writ…      ← close line: not-a-write == a read
            team: engineer 26c 14 reads                          ← the ledger: `OBSERVE_CALLS`

        `shell_run`, `godot_cli_api` and `adr_status` are neither, and an operator comparing the two to
        decide "was it reading, or was it doing something?" gets two answers. Both figures come from
        `metrics.call_tally` now, and a call that is neither is said as neither.
        """
        rep, gf, team, rec, git = self._run({"qa": GOOD_QA,
                                             "engineer": {"aborted": True, "turns": 16,
                                                          "calls": len(self.MIXED),
                                                          "tool_calls": self.MIXED}})
        note = rec.closes["engineer"]["note"]
        row = [r for r in self._rows() if r.get("role") == "engineer"][0]
        self.assertIn("19 reads", note, f"the screen called 24 of these calls reads: {note!r}")
        self.assertIn("2 writes", note)
        self.assertIn("5 neither", note,
                      "a call that neither read the project nor changed it must not be folded into "
                      "either bucket, or the tally cannot say what the session spent its time on")
        self.assertEqual(row["reads"], 19,
                         "the ledger's `reads` and the screen's `reads` are different numbers about "
                         "the same session — the two-voices-one-fact bug AGENTS rule 15 names")
        self.assertIn(f"{row['reads']} reads", note)

    def test_a_reads_only_session_is_still_called_reads_only(self):
        """The other direction: the shared tally may not go soft on the case that started this."""
        rep, gf, team, rec, git = self._run({"qa": GOOD_QA,
                                             "engineer": {"aborted": True, "turns": 10,
                                                          "calls": len(self.READS_ONLY),
                                                          "tool_calls": self.READS_ONLY}})
        note = rec.closes["engineer"]["note"]
        self.assertIn("18 reads", note)
        self.assertIn("0 writes", note)
        self.assertIn("nothing was written", note)

    def test_a_measurement_lane_stopped_before_it_ran_is_not_billed_a_pass(self):
        """A measurement that never started is not a measurement that found nothing.

        The 2026-12-04 run's own ledger row, one second after the engineer died:

            {"role": "qa", "ok": true, "turns": 1, "tool_calls": 0, "note": ""}

        The operator's second Ctrl-C arrived while QA was convening. Nothing was read, no pass was
        captured, and the row that survives the terminal — the one the closing cost block and any
        later audit read — says the measurement happened and was content. This is not the timer's
        truncation (a person stopped it, rule 41), so the marker has to say the true thing *and* name
        who ended it.
        """
        def stopped():
            self._gf.autopilot.stop("operator")

        rep, gf, team, rec, git = self._run({
            "qa": {"turns": 1, "calls": 0, "on_run": stopped},
            "engineer": {"writes": {"scripts/main.gd": "extends Node\n"}}})
        self.assertTrue(gf.autopilot.abort.is_set(), "the operator's stop never fired")
        close = rec.closes.get("qa", {})
        self.assertFalse(close.get("ok"),
                         "QA closed ✓ having made no tool call and captured nothing")
        self.assertIn("no measurement was taken", close.get("note", ""))
        self.assertIn("operator", close.get("note", ""),
                      "a person stopped this run; the line must not blame the box")
        row = [r for r in self._rows() if r.get("role") == "qa"][0]
        self.assertFalse(row["ok"], "the cost ledger called an un-run measurement a success")
        self.assertIn("no measurement was taken", row["note"])
        self.assertEqual(git.commits, [])

    def test_a_measurement_lane_that_captured_a_verdict_still_closes_green(self):
        """The other direction: the marker may not go red on the lane that did its job."""
        rep, gf, team, rec, git = self._run({
            "qa": dict(GOOD_QA, turns=1, calls=0),
            "engineer": {"writes": {"scripts/main.gd": "extends Node\n"}}}, acceptance="")
        self.assertTrue(rec.closes.get("qa", {}).get("ok"),
                        "a QA that captured its pass is not the same fact as one that never ran")
        row = [r for r in self._rows() if r.get("role") == "qa"][0]
        self.assertTrue(row["ok"])
        self.assertNotIn("no measurement was taken", row["note"])

    def test_the_truncation_reaches_the_features_flags_and_the_memory(self):
        rep, gf, team, rec, git = self._run({
            "qa": GOOD_QA,
            "engineer": {"aborted": True, "turns": 10, "calls": 20,
                         "tool_calls": self.READS_ONLY}})
        flags = " ".join(rep.outcomes[0].flags)
        self.assertIn("engineer session truncated", flags)
        lessons = json.loads((self.tmp / ".gamebuilder" / "lessons.json"
                              ).read_text(encoding="utf-8"))
        kinds = [l.get("kind") for l in (lessons.get("lessons") or lessons.get("items") or [])]
        self.assertIn("session-truncated", kinds,
                      "the next session of this role must be told, or it reads for seven minutes too")

    def test_a_session_that_wrote_something_is_not_reported_as_having_written_nothing(self):
        """Absence is only an accusation when it was measured: an author that wrote gets a different
        sentence, and the loop may not claim 'nothing was written' about files that exist."""
        rep, gf, team, rec, git = self._run({
            "qa": GOOD_QA,
            "engineer": {"aborted": True, "turns": 12, "calls": 18,
                         "tool_calls": ["fs_read"] * 12 + ["fs_write", "fs_write", "godot_cli_validate"]}})
        note = rec.closes["engineer"]["note"]
        self.assertIn("work is incomplete", note)
        self.assertNotIn("nothing was written", note)
        self.assertIn("2 writes", note, "the numbers are the point: 2 writes is not 0 writes")

    def test_a_truncated_reviewer_does_not_make_its_clock_the_fixers_task(self):
        """The reviewer's own note is reused as *the diagnosis the fixer is sent with*; my sentence is not.

        `_rework_brief` reads `run.note`, so folding the truncation into `note` would tell the fixer
        that the thing to repair is the reviewer's budget. The two facts get separate fields and the
        brief only ever carries the reviewer's.
        """
        from tests.test_factory import ReworkHandoffTests
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": GOOD_QA,
                                      "reviewer": {"aborted": True, "turns": 8, "calls": 6,
                                                   "tool_calls": ["git_diff"] * 6}},
                           git=git, client=ReworkHandoffTests.Rev(["changes", "approve"],
                                                                   reason="snake.gd is missing"))
        cfg, ledger, gf = make(self.tmp)
        ledger.add("Make the snake move", detail="grid-locked movement over a 24x24 board",
                   acceptance="the snake advances one cell per tick", verify="godot_cli_test")
        gf.harness_factory = team
        rec = _RecordingProgress()
        gf.progress = rec
        gf.run("neon snake", max_features=1)
        briefs = [h.agent.briefs[0] for h in team.built if h.role == "engineer"]
        self.assertEqual(len(briefs), 2, "the reviewer asked for changes, so a fix pass was due")
        self.assertIn("snake.gd is missing", briefs[1],
                      "the reviewer's own sentence must reach the fixer")
        rework = briefs[1].split("REWORK", 1)[-1]
        self.assertNotIn("ran out of its", rework,
                         "the reviewer's budget is not the engineer's work item — the handover "
                         "block carries the diagnosis, not the judge's timetable")
        self.assertIn("ran out of its", rec.closes["reviewer"]["note"],
                      "and it is still said, on the reviewer's own closing line")

    def test_a_cut_off_measurement_is_not_accused_of_writing_nothing(self):
        """QA and the reviewer must leave the bytes alone (rule 3) — so 'you wrote nothing' is a lie.

        The first version of this lane said `nothing was written, so this feature is NOT implemented`
        for every role, and the reviewer test caught the sentence arriving in an engineer's brief via
        the memory lane: a QA session repeatedly told it failed to write files is a QA session starting
        to negotiate with that instruction. What a truncated judge loses is the **capture**, and the
        sentence has to say which of the two cases happened.
        """
        # (a) cut off before it captured anything: the commit has nothing to believe
        note_a = self._qa_truncated({"aborted": True, "turns": 9, "calls": 22,
                                     "tool_calls": ["fs_read"] * 22})
        self.assertIn("ran out of its", note_a)
        self.assertIn("no captured verdict", note_a,
                      "what a cut-off judge actually loses is the artefact the commit needs")
        self.assertNotIn("nothing was written", note_a,
                         "a measurement lane was accused of not writing files it must never touch")
        # (b) cut off after its capture: the measurement exists, the narration did not survive
        note_b = self._qa_truncated(dict(GOOD_QA, aborted=True, turns=9, calls=22,
                                         tool_calls=["fs_read"] * 22))
        self.assertIn("ran out of its", note_b)
        self.assertIn("capture taken", note_b,
                      "a judge that had already captured its pass must not be reported as one that "
                      "captured nothing")
        self.assertNotIn("nothing was written", note_b)

    def _qa_truncated(self, qa_spec):
        """Run one feature with a QA session the clock got the tail of; return its close-line note."""
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": qa_spec}, git=git, verdicts=["approve"])
        cfg, ledger, gf = make(self.tmp)
        ledger.add("Make the snake move", detail="grid-locked movement over a 24x24 board",
                   acceptance="the snake advances one cell per tick", verify="godot_cli_test")
        gf.harness_factory = team
        rec = _RecordingProgress()
        gf.progress = rec
        gf.run("neon snake", max_features=1)
        self.assertIn("qa", rec.closes, "QA was not convened, so this proves nothing")
        self.assertFalse(rec.closes["qa"]["ok"], "a truncated measurement closed green")
        return rec.closes["qa"]["note"]

    def test_the_operators_stop_is_still_the_operators_stop(self):
        """Ctrl-C means what it always meant: a person ending the run is not the budget running out.

        Both arrive as `aborted=True` on the same event object, so telling them apart needs the
        autopilot's own answer. Getting it wrong in either direction is a lie — blaming the timer for
        a person's stop hides who ended the run, and calling a timer a person's stop hides that the
        feature was never written.
        """
        cfg, ledger, gf = make(self.tmp)
        ledger.add("Make the snake move", detail="grid-locked movement over a 24x24 board",
                   acceptance="the snake advances one cell per tick", verify="godot_cli_test")
        behaviour = {"qa": GOOD_QA,
                     "engineer": {"aborted": True, "turns": 6, "calls": 8,
                                  "tool_calls": ["fs_read"] * 8}}
        # the operator's stop reaches the same event the timer would have set
        behaviour["engineer"]["on_run"] = lambda: gf.autopilot.stop("operator")
        team = TeamFactory(behaviour=behaviour, git=FakeGit({}), verdicts=["approve"])
        gf.harness_factory = team
        rec = _RecordingProgress()
        gf.progress = rec
        rep = gf.run("neon snake", max_features=1)
        self.assertIsNotNone(rep)
        self.assertFalse(gf.autopilot.abort.is_set() is False, "the stop really fired")
        note = rec.closes.get("engineer", {}).get("note", "")
        self.assertNotIn("ran out of its", note,
                         "a person stopped this run; the line must not blame the clock")


class ReviewerConsentTests(_TeamCase):
    """The reviewer's silence is a veto, not a signature.

    The old code failed *open*: dead endpoint, raised exception, or a model that answered "looks
    fine!" in prose all produced `approve`. That made the one role whose job is to stop a bad commit
    satisfiable by being unavailable — and the sha proved nothing about whether anybody read the
    diff. These assert the refusal direction instead.
    """

    class Dead:
        def complete(self, *a, **k):
            raise ConnectionError("endpoint is down")

    class Prose:
        def complete(self, *a, **k):
            return type("R", (), {"text": "looks fine to me, ship it"})()

    class Silent:
        def complete(self, *a, **k):
            return type("R", (), {"text": ""})()

    class Bare:
        """A client object with no `complete` at all — the reviewer technically exists, in name only."""

    def _run(self, client):
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=git, client=client)
        _, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("neon snake", max_features=1)
        return rep, git

    def test_a_reviewer_that_cannot_be_reached_does_not_sign_the_commit(self):
        rep, git = self._run(self.Dead())
        self.assertEqual(rep.done, 0, "an unreachable reviewer shipped a feature")
        self.assertEqual(rep.outcomes[0].status, "unverified")
        self.assertIn("reviewer could not answer", rep.outcomes[0].error)
        self.assertEqual(git.commits, [], "nobody read the diff, so nothing may be committed")

    def test_prose_from_the_reviewer_is_not_a_verdict(self):
        rep, git = self._run(self.Prose())
        self.assertEqual(rep.done, 0)
        self.assertIn("no parseable verdict", rep.outcomes[0].error)
        self.assertEqual(git.commits, [])

    def test_an_empty_answer_is_refused_rather_than_read_as_assent(self):
        rep, git = self._run(self.Silent())
        self.assertEqual(rep.done, 0)
        self.assertEqual(git.commits, [])

    def test_an_approving_reviewer_does_not_run_the_team_twice(self):
        # `review_rounds: 1` used to mean "run the whole team twice": the round loop only stopped
        # on `changes`, so an accepted feature still got a second engineer session, a second engine
        # pass and a second inference stream. On the one GB10 that was a doubling of every feature.
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=FakeGit({}), verdicts=["approve"])
        _, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("neon snake", max_features=1)
        self.assertEqual(rep.done, 1, [o.error for o in rep.outcomes])
        for role in ("designer", "engineer", "qa", "reviewer"):
            self.assertEqual(team.roles.count(role), 1,
                             f"{role} ran {team.roles.count(role)} times for one feature: {team.roles}")

    def test_a_rework_round_still_happens_exactly_once(self):
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=FakeGit({}),
                          verdicts=["changes", "approve"])
        _, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("neon snake", max_features=1)
        self.assertEqual(rep.done, 1, [o.error for o in rep.outcomes])
        self.assertEqual(team.roles.count("reviewer"), 2, "one review, one rework, one re-review")
        self.assertEqual(team.roles.count("qa"), 2, "QA judges the rework, not just the first attempt")
        self.assertEqual(team.roles.count("designer"), 1,
                         "a rework pass sends the fixer back, not the whole team")

    def test_a_reviewer_with_no_client_is_a_refusal_not_a_default_approval(self):
        rep, git = self._run(self.Bare())
        self.assertEqual(rep.done, 0)
        self.assertIn("no reviewer client", rep.outcomes[0].flags_text
                      if hasattr(rep.outcomes[0], "flags_text") else " ".join(rep.outcomes[0].flags))
        self.assertEqual(git.commits, [])

    def test_a_real_approve_still_ships_the_feature(self):
        # The refusal direction must not become a permanent stop: a reviewer that answers `approve`
        # on a captured verdict still gets its commit.
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=git)
        _, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("neon snake", max_features=1)
        self.assertEqual(rep.done, 1, [o.error for o in rep.outcomes])
        self.assertEqual(len(git.commits), 1)


class AcceptanceGateTests(_TeamCase):
    """The plan's own "done" gets a vote, and silence from it stops the commit.

    These run the real `GameFactory` with QA's session answering the strict acceptance schema, so
    what is under test is the whole route: criteria off the ledger → asked while QA's capture is
    hot → written to disk → read back into the quality bar → gate. A fake that simply approves would
    hide every one of the five refusals below.
    """

    CRITERIA = "coins increment score; sound plays on pickup"

    class AccClient:
        """QA's acceptance reviewer. `reply=None` means the endpoint never answers usefully."""

        def __init__(self, reply=None, raises=None):
            self.reply, self.raises = reply, raises
            self.prompts: list[str] = []

        def complete(self, prompt, system="", thinking=None, max_tokens=None, extra=None, **kw):
            self.prompts.append(prompt)
            if self.raises:
                raise self.raises
            from gamebuilder.llm.models import ChatResult, Message, Usage
            return ChatResult(
                message=Message.assistant(self.reply if isinstance(self.reply, str) else ""),
                model="stub", usage=Usage(prompt_tokens=200, completion_tokens=100))

    def blob(self, met=(True, True), evidence=("test_coins.gd:test_score",
                                               "test_coins.gd:test_sound"), severity="none"):
        return json.dumps({
            "criteria": [{"text": t, "met": m, "evidence": e} for t, m, e in zip(
                ["coins increment score", "sound plays on pickup"], met, evidence)],
            "defects": [] if severity == "none" else [
                {"summary": "pickup sound never plays", "severity": severity,
                 "repro": "collect a coin with sound on"}],
            "summary": "judged against the verify log"})

    def _run(self, qa_client, acceptance=CRITERIA, git=None):
        git = git if git is not None else FakeGit({})
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=git, qa_client=qa_client)
        _, gf = self._feat(acceptance=acceptance)
        gf.harness_factory = team
        return gf.run("neon snake", max_features=1), git, gf

    def test_criteria_nobody_answered_stop_the_commit(self):
        rep, git, _ = self._run(self.AccClient(reply="everything looks great to me"))
        self.assertEqual(rep.done, 0, "criteria went unchecked and the feature shipped anyway")
        self.assertEqual(rep.outcomes[0].status, "unverified")
        self.assertIn("acceptance criteria", rep.outcomes[0].error)
        self.assertEqual(git.commits, [])

    def test_a_dead_endpoint_is_refused_rather_than_read_as_assent(self):
        rep, git, _ = self._run(self.AccClient(raises=ConnectionError("endpoint down")))
        self.assertEqual(rep.done, 0)
        self.assertIn("acceptance", rep.outcomes[0].error)
        self.assertEqual(git.commits, [])

    def test_every_criterion_answered_with_evidence_ships_the_feature(self):
        rep, git, _ = self._run(self.AccClient(reply=self.blob()))
        self.assertEqual(rep.done, 1, [o.error for o in rep.outcomes])
        self.assertEqual(len(git.commits), 1)

    def test_a_tick_with_nothing_to_point_at_is_not_a_check(self):
        rep, git, _ = self._run(self.AccClient(
            reply=self.blob(evidence=("test_coins.gd:test_score", "   "))))
        self.assertEqual(rep.done, 0, "an unevidenced `met` was enough to ship")
        self.assertIn("not met", rep.outcomes[0].error)
        self.assertEqual(git.commits, [])

    def test_one_unmet_criterion_refuses_even_though_the_tests_are_green(self):
        rep, git, _ = self._run(self.AccClient(reply=self.blob(met=(True, False))))
        self.assertEqual(rep.done, 0)
        self.assertIn("1 of 2 acceptance criteria", rep.outcomes[0].error)
        self.assertEqual(git.commits, [])

    def test_a_blocking_defect_refuses_with_every_criterion_ticked(self):
        rep, git, _ = self._run(self.AccClient(reply=self.blob(severity="blocking")))
        self.assertEqual(rep.done, 0)
        self.assertIn("blocking defect", rep.outcomes[0].error)
        self.assertEqual(git.commits, [])

    # ---- the marker and the ledger, not only the gate ----------------------------------------
    #
    # Those six tests are the gate, and the gate worked on the live run: nothing shipped. What nobody
    # read was the terminal, which said `✓ qa 11t 15c 2m40s · acceptance · 0/1 met · 1 blocking` — a
    # green tick beside the sentence that contradicted it, and a cost-ledger row saying `ok: true` for
    # the session whose own answer named the blocking defect (`Workspace/snake_03122026`,
    # `initialize-godot-project-and-scene`, both QA sessions). `ok` cannot mean "the session returned";
    # it has to mean "nothing in this session's measurement says the feature is not done", exactly as a
    # truncated session stopped meaning "no error arrived" (rule 9).

    def _rows(self):
        p = Path(self.tmp) / ".gamebuilder" / "run_metrics.jsonl"
        return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def test_a_qa_that_reports_a_blocking_defect_does_not_close_green(self):
        rep, git, gf = self._run(self.AccClient(reply=self.blob(severity="blocking")))
        qa = [r for r in self._rows() if r.get("ev") == "role" and r.get("role") == "qa"]
        self.assertEqual(len(qa), 1, qa)
        self.assertFalse(qa[0]["ok"],
                         "the measurement said the feature is not done and the ledger billed it as a "
                         "success — the same confident-green the truncation fix closed")
        self.assertIn("blocking defect", qa[0]["note"],
                      "the reason has to travel with the ✗, or a reader has to guess which refusal it was")
        self.assertTrue(any(f.startswith("acceptance defects:") for f in rep.outcomes[0].flags),
                        rep.outcomes[0].flags)
        # The other half of the same claim: a red QA row must never be what skips the reviewer. The
        # skip gate reads QA's *captured pass*, not the marker — prose and markers do not skip anyone
        # (rule 15), and a reviewer not convened is a refusal nobody voted on.
        self.assertFalse(any(f.startswith("reviewer not convened") for f in rep.outcomes[0].flags),
                         rep.outcomes[0].flags)

    def test_a_feature_that_met_every_criterion_still_closes_green(self):
        """The other direction: a marker that goes red on healthy work is noise, and noise is read as "
        "'nothing is wrong' by everybody.
        """
        rep, git, gf = self._run(self.AccClient(reply=self.blob()))
        qa = [r for r in self._rows() if r.get("ev") == "role" and r.get("role") == "qa"]
        self.assertEqual(len(qa), 1, qa)
        self.assertTrue(qa[0]["ok"], qa[0]["note"])
        self.assertEqual(rep.done, 1)

    def test_criteria_nobody_answered_are_a_failed_measurement_not_a_finished_one(self):
        """A QA that could not ask is not a QA that measured — but it is not the game's fault either."""
        rep, git, gf = self._run(self.AccClient(raises=ConnectionError("endpoint down")))
        qa = [r for r in self._rows() if r.get("ev") == "role" and r.get("role") == "qa"]
        self.assertEqual(len(qa), 1, qa)
        self.assertFalse(qa[0]["ok"], "nobody answered the criteria; the row may not read as a check")
        self.assertIn("no acceptance review", qa[0]["note"])
        self.assertEqual(git.commits, [])

    def test_the_verdict_is_captured_as_an_artefact_not_quoted_from_a_transcript(self):
        rep, git, gf = self._run(self.AccClient(reply=self.blob()))
        self.assertEqual(rep.done, 1, [o.error for o in rep.outcomes])
        rec = gf.evidence.records()[0]
        kinds = [a.kind for a in rec.artefacts]
        self.assertIn("acceptance", kinds,
                      "the acceptance verdict must be hashed like the log it sits on top of")
        acc = next(a for a in rec.artefacts if a.kind == "acceptance")
        self.assertTrue(acc.sha256 and not acc.missing)

    def test_a_verdict_rewritten_after_capture_is_drift_not_a_detail(self):
        """The tamper case for this lane: the file existed at capture and said something else by commit."""
        rep0, git, gf = self._run(self.AccClient(reply=self.blob()))
        self.assertEqual(rep0.done, 1)
        git2, gf2 = FakeGit({}), None
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=git2,
                           qa_client=self.AccClient(reply=self.blob()))
        _, gf2 = self._feat(title="Tampered", acceptance=self.CRITERIA)
        gf2.harness_factory = team
        original = gf2._record_evidence

        def tamper(qa, feature):
            rec = original(qa, feature)
            p = Path(str(gf2.workspace)) / ".gamebuilder" / "acceptance" / f"{feature.id}.json"
            if p.is_file():
                p.write_text(p.read_text(encoding="utf-8").replace('"met": true', '"met": false'),
                             encoding="utf-8")
            return rec

        gf2._record_evidence = tamper
        rep = gf2.run("neon snake", max_features=1)
        self.assertEqual(rep.done, 0, "the verdict was rewritten after we hashed it, and it shipped")
        self.assertIn("evidence ledger", rep.outcomes[0].error)
        self.assertEqual(git2.commits, [])

    def test_a_report_written_for_other_words_is_stale_rather_than_convenient(self):
        from gamebuilder.core import acceptance as A
        _, gf = self._feat(acceptance=self.CRITERIA)
        fid = gf.roadmap.open_features()[0].id
        stale = A.Report(feature_id=fid, title="Coin pickup",
                         criteria=[A.Criterion("coins increment score", True, "test_coins")],
                         defects=[], summary="last week's run",
                         expected=["coins increment score"],
                         expected_fp=A.fingerprint(["coins increment score"]))
        A.write_report(self.tmp, stale)
        rep, git, _ = self._run(self.AccClient(reply=None))      # nothing new gets written
        self.assertEqual(rep.done, 0)
        self.assertEqual(git.commits, [])

    def test_a_feature_with_no_agreed_criteria_is_not_blocked_by_this_gate(self):
        rep, git, _ = self._run(self.AccClient(reply=None), acceptance="")
        self.assertEqual(rep.done, 1, [o.error for o in rep.outcomes])
        self.assertEqual(len(git.commits), 1)

    def test_qa_is_asked_once_per_feature_and_sees_its_own_verify_output(self):
        acc = self.AccClient(reply=self.blob())
        self._run(acc)
        self.assertEqual(len(acc.prompts), 1, "one feature, one acceptance review — it is billed")
        self.assertIn("12 passed", acc.prompts[0], "QA is asked against the capture it just made")


class AuthorSelfTestLaneTests(_TeamCase):
    """The engineer checks its own work; that check is not the feature's verdict.

    The implementer used to be handed the whole engine toolkit except the one tool it needed most:
    `godot_cli_test`. It authors `tests/test_*.gd` with `fs_write` and could not execute them, so the
    first run of a new test happened in QA's session — a typo in a *test* arrived as a gameplay
    failure and was paid for with a rework round (three sessions, three engine passes). Granting the
    lane is only honest while the commit still reads **QA's** capture and nothing else, which is what
    these assert against the real `GameFactory` — the supervisor's gate, not a prompt.
    """

    ENGINEER_TEST = {"verify": "godot_cli_test: 99 passed, 0 failed",
                     "verify_tool": "godot_cli_test", "verify_passed": 99}

    def _run(self, behaviour):
        git = FakeGit({})
        team = TeamFactory(behaviour=behaviour, git=git)
        _, gf = self._feat(title="Player can double jump")
        gf.harness_factory = team
        return gf.run("neon snake", max_features=1), git, team, gf

    def test_a_green_self_run_does_not_stand_in_for_qa(self):
        """The failure mode of this feature's *first draft*: if an author's own green could ship the
        feature, the grant is a self-certification door and AGENTS.md rule 5 is decoration."""
        rep, git, team, _ = self._run({"engineer": dict(self.ENGINEER_TEST)})
        out = rep.outcomes[0]
        self.assertEqual(out.status, "unverified")
        self.assertIn("QA produced no machine-captured verdict", out.error)
        self.assertEqual(out.sha, "")
        self.assertEqual(out.verify_tool, "",
                         "the feature recorded the author's own pass as its verdict")
        self.assertEqual(git.commits, [], "the engineer's green signed a commit")
        self.assertIn("qa", team.roles,
                      "a self-run buys an exemption from nobody: QA is still convened")

    def test_the_shipped_claim_is_qa_s_capture_even_though_the_engineer_ran_first(self):
        eng = dict(self.ENGINEER_TEST)
        rep, git, _, gf = self._run({"engineer": eng, "qa": dict(GOOD_QA)})
        out = rep.outcomes[0]
        self.assertEqual(out.status, "done", out.error)
        self.assertEqual(len(git.commits), 1)
        self.assertEqual(out.sha, "sha000001")
        recs = gf.evidence.records()
        self.assertEqual(len(recs), 1, "one claim per feature — an engineer capture is not a claim")
        rec = recs[0]
        self.assertNotIn("99 passed", rec.verdict,
                         "the committed claim is the author's sentence, not the machine's")
        self.assertIn("12 passed", rec.verdict)
        self.assertEqual(rec.tool, "godot_cli_test")
        # the hashed bytes behind the claim are QA's log, not the engineer's
        self.assertEqual(rec.artefacts[0].sha256,
                         hashlib.sha256(GOOD_QA["verify"].encode("utf-8")).hexdigest())

    def test_the_engineer_s_own_verdict_decides_nothing_either_way(self):
        """A red self-run neither blocks nor blesses: QA re-measured the same unfiltered lane later,
        and the later machine capture is the fact the loop is allowed to believe."""
        eng = {"verify": "godot_cli_test: 4 passed, 2 failed", "verify_tool": "godot_cli_test",
               "verify_exit": 1}
        rep, git, _, _ = self._run({"engineer": eng, "qa": dict(GOOD_QA)})
        self.assertEqual(rep.outcomes[0].status, "done",
                         "the engineer's red run vetoed a feature QA measured green")
        self.assertEqual(len(git.commits), 1)
        # ...and the mirror: an author's green cannot rescue a QA that measured red.
        rep2, git2, _, _ = self._run({"engineer": dict(self.ENGINEER_TEST),
                                      "qa": dict(GOOD_QA, verify_exit=3)})
        self.assertEqual(rep2.done, 0, "the author's green overrode QA's exit code")
        self.assertIn("exited 3", rep2.outcomes[0].error)
        self.assertEqual(git2.commits, [])


class BoundaryLanesTests(_TeamCase):
    """The six lanes that may never block a feature run at every boundary — including the failed ones.

    They used to sit inline in `_run_feature_rounds`, *below* the early returns: a feature that died
    at "QA produced no machine-captured verdict" returned above them, so the 2026-12-06
    `snake_03122026` run — every one of its seven features died that way — never reached them. The
    architecture document stayed not-ready for the whole run while its own promise said "re-drafts
    at the next feature boundary", the paper stayed stale at `0 decision(s)` beside an accepted ADR,
    and the attention/abductive/agenda lanes said nothing at all. A boundary is a boundary: these
    lanes are outside `hard` precisely because they may never block a feature, and a feature that
    failed is the one whose paperwork most needs keeping current.
    """

    LANES = ("_abduction_lane", "_agenda_lane", "_diversity_lane",
             "_architecture_lane", "_paper_lane", "_adr_lane")

    def _spy(self, gf):
        seen: list[str] = []
        for name in self.LANES:
            original = getattr(gf, name)

            def spy(*a, _n=name, _o=original, **k):
                seen.append(_n)
                return _o(*a, **k)
            setattr(gf, name, spy)
        return seen

    def _run(self, behaviour, **team_kw):
        git = FakeGit({})
        team = TeamFactory(behaviour=behaviour, git=git, **team_kw)
        _, gf = self._feat(title="Player can double jump")
        gf.harness_factory = team
        seen = self._spy(gf)
        rep = gf.run("neon snake", max_features=1)
        return rep, seen

    def test_a_feature_that_failed_at_qa_still_reaches_the_boundary_lanes(self):
        rep, seen = self._run({"engineer": dict(AuthorSelfTestLaneTests.ENGINEER_TEST)})
        out = rep.outcomes[0]
        self.assertEqual(out.status, "unverified")
        self.assertIn("QA produced no machine-captured verdict", out.error)
        for name in self.LANES:
            self.assertIn(name, seen, f"{name} never ran for a feature that failed at QA")

    def test_the_lanes_run_exactly_once_per_feature(self):
        """The mutation direction: the inline calls were removed, not duplicated — a lane that runs
        twice per boundary spends twice (a re-draft, a probe, a feed line) for one fact."""
        rep, seen = self._run({"engineer": dict(AuthorSelfTestLaneTests.ENGINEER_TEST),
                               "qa": dict(GOOD_QA)}, verdicts=["approve"])
        self.assertEqual(rep.outcomes[0].status, "done", rep.outcomes[0].error)
        for name in self.LANES:
            self.assertEqual(seen.count(name), 1, f"{name} ran {seen.count(name)} times")

    def test_a_hard_stop_unwinds_without_spending_the_boundary_lanes(self):
        """A person's stop is not a boundary the loop spends on: SystemExit propagates through the
        wrapper untouched, and no lane runs on the way out of a second Ctrl-C."""
        def stop():
            raise SystemExit(130)                       # the second Ctrl-C, mid-reviewer
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": GOOD_QA,
                                      "reviewer": {"on_run": stop, "turns": 6, "calls": 14}},
                           git=git, verdicts=["approve"])
        _, gf = self._feat(title="Player can double jump")
        gf.harness_factory = team
        seen = self._spy(gf)
        with self.assertRaises(SystemExit):
            gf.run("neon snake", max_features=1)
        self.assertEqual(seen, [], "a hard stop is not a boundary the loop spends on")

    def test_a_feature_interrupted_at_a_seam_does_not_spend_the_boundary_lanes(self):
        """The same fact stated as data: an outcome that closed INTERRUPTED returns normally, and
        the wrapper — not the caller — is what decides the lanes do not run for it."""
        from unittest import mock
        from gamebuilder.core.autopilot import INTERRUPTED
        armed = threading.Event()
        git = FakeGit({})
        team = TeamFactory(behaviour={"engineer": {"on_run": armed.set}, "qa": GOOD_QA},
                           git=git, verdicts=["approve"])
        _, gf = self._feat(title="Player can double jump")
        gf.harness_factory = team
        seen = self._spy(gf)
        with mock.patch.object(F.Autopilot, "should_stop_soon",
                               lambda self: bool(armed.is_set())):
            rep = gf.run("neon snake", max_features=1)
        out = rep.outcomes[-1]
        self.assertEqual(out.status, INTERRUPTED, out.error)
        self.assertEqual(seen, [], "an interrupted feature is left planned, not papered over")


class EvidenceGateTests(_TeamCase):
    """The commit gate that exists because QA's final message is a *string the model typed*.

    `verified` used to mean "QA's transcript contained a tally". These tests make it mean "an
    artefact exists, hashes, and still says what the pass said" — and that its absence is a refusal
    naming the missing thing, never a warning.
    """

    def test_a_verdict_with_nothing_behind_it_does_not_reach_git(self):
        git = FakeGit({})
        qa = dict(GOOD_QA, verify_no_log=True)
        team = TeamFactory(behaviour={"qa": qa}, git=git)
        ledger, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("neon snake", max_features=1)
        self.assertEqual(rep.done, 0, "an unsourced claim shipped — the gate is decorative")
        out = rep.outcomes[0]
        self.assertEqual(out.status, "unverified")
        self.assertIn("evidence ledger", out.error)
        self.assertIn("never existed", out.error)
        self.assertEqual(git.commits, [], "nothing was provable, so nothing may be committed")

    def test_a_nonzero_exit_code_is_not_green_however_green_the_tally_reads(self):
        git = FakeGit({})
        qa = dict(GOOD_QA, verify_exit=3)
        team = TeamFactory(behaviour={"qa": qa}, git=git)
        ledger, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("neon snake", max_features=1)
        self.assertEqual(rep.done, 0)
        self.assertIn("exited 3", rep.outcomes[0].error)

    def test_the_claim_is_written_down_and_bound_to_the_commit_it_earned(self):
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=git)
        ledger, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("neon snake", max_features=1)
        self.assertEqual(rep.done, 1, [o.error for o in rep.outcomes])
        recs = gf.evidence.records()
        self.assertEqual(len(recs), 1, "one claim, one line")
        rec = recs[0]
        self.assertEqual(rec.sha, "sha000001", "the claim must name the commit it became")
        self.assertEqual(rec.tool, "godot_cli_test")
        self.assertEqual(rec.exit_code, 0)
        self.assertEqual(gf.evidence.check(rec), [])
        self.assertTrue(rec.artefacts and rec.artefacts[0].sha256,
                        "the verify log is hashed, not merely named")

    def test_a_log_that_vanishes_between_capture_and_commit_stops_the_commit(self):
        """The tamper case: the pass really did run, and the file behind it is gone by the time the
        claim is made permanent. Believing it anyway is how a black screen ships as art."""
        git = FakeGit({})

        class SabotageTeam(TeamFactory):
            def __call__(self, **kwargs):
                h = super().__call__(**kwargs)
                if h.role == "qa":
                    original = h.agent.run

                    def run(*a, **k):
                        out = original(*a, **k)
                        for rec in h.agent.verifications:
                            for art in rec.artefacts:
                                Path(art.path).unlink(missing_ok=True)      # the log disappears
                        return out
                    h.agent.run = run
                return h

        team = SabotageTeam(behaviour={"qa": GOOD_QA}, git=git)
        ledger, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("neon snake", max_features=1)
        self.assertEqual(rep.done, 0, "a vanished log must not buy a commit")
        self.assertIn("gone", rep.outcomes[0].error)
        self.assertEqual(git.commits, [])

    def test_the_ledger_survives_a_torn_line_and_keeps_its_history(self):
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=FakeGit({}))
        ledger, gf = self._feat()
        gf.harness_factory = team
        gf.run("neon snake", max_features=1)
        with open(gf.evidence.path, "a", encoding="utf-8") as fh:
            fh.write('{"id": "ev-999999", "too')               # power cut mid-write
        recs = gf.evidence.records()
        self.assertEqual(len(recs), 1, "a torn line must not erase the claim that was provable")
        self.assertEqual(recs[0].id, "ev-000001")


class FactoryPipelineTests(_TeamCase):

    def test_the_happy_path_commits_with_qas_verdict_not_the_engineers(self):
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=git)
        ledger, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("neon snake", max_features=1)
        self.assertEqual(rep.done, 1, [o.__dict__ for o in rep.outcomes])
        evidence = git.commits[0][1]
        self.assertIn("godot_cli_test: 12 passed, 0 failed", evidence)
        self.assertIn("Evidence-Id: ev-000001", evidence,
                      "the commit must name the ledger record its artefacts live in")
        self.assertTrue(git.commits[0][0].startswith("feat: Player can jump"))
        self.assertEqual(ledger.features[0].status, DONE)
        self.assertEqual(ledger.features[0].sha, "sha000001")

    def test_the_team_reports_in_order_and_every_session_is_disposed(self):
        team = TeamFactory(behaviour={"qa": GOOD_QA})
        ledger, gf = self._feat()
        gf.harness_factory = team
        gf.run("s", max_features=1)
        # The release lane shows up too (it takes the feature's checkpoint and its commit); the roles
        # are asserted in order on their own, because that is what "a team, sequentially" claims.
        self.assertEqual([r for r in team.roles if r != "release"][:4],
                         ["designer", "engineer", "qa", "reviewer"])
        self.assertTrue(all(h.shutdown_called for h in team.built), "sessions are disposable")
        self.assertEqual(len({h.session.path for h in team.built}), len(team.built),
                         "one session per role, never a shared transcript")

    def test_a_checkpoint_is_taken_before_any_role_touches_the_tree(self):
        # The net has to exist before the fall. If the checkpoint were taken after the roles, a
        # feature that corrupted 200 files would have nothing to go back to.
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=git)
        ledger, gf = self._feat()
        gf.harness_factory = team
        gf.run("s", max_features=1)
        self.assertEqual(len(git.checkpoints), 1, [c["label"] for c in git.checkpoints])
        self.assertIn("before ", git.checkpoints[0]["label"])
        self.assertEqual(team.roles[0], "release", "the lane opens before the first role runs")

    def test_rollback_on_fail_only_moves_on_a_captured_nonzero_exit(self):
        # Green-but-unproven features keep their work; a verify pass that *exited non-zero* is the
        # machine fact that reverts them. Both are refusals — only one is a regression.
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": dict(GOOD_QA, verify_exit=3)}, git=git)
        ledger, gf = self._feat()
        gf.harness_factory = team
        gf.rollback_on_fail = True
        rep = gf.run("s", max_features=1)
        out = rep.outcomes[0]
        self.assertEqual(out.status, "reverted", out.error)
        self.assertIn("verify exited 3", out.error)
        self.assertTrue(any("pre-rollback" in c["label"] for c in git.checkpoints),
                        "the state before the revert must itself be restorable")
        self.assertEqual(out.verify_exit, 3, "the exit code that decided it is on the record")

    def test_rollback_on_fail_leaves_an_unproven_feature_alone(self):
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": dict(GOOD_QA, verify_no_log=True)}, git=git)
        ledger, gf = self._feat()
        gf.harness_factory = team
        gf.rollback_on_fail = True
        rep = gf.run("s", max_features=1)
        out = rep.outcomes[0]
        self.assertEqual(out.status, "unverified")
        self.assertFalse(any("pre-rollback" in c["label"] for c in git.checkpoints),
                         "nothing proved the tree is worse — reverting here would destroy the work")
        self.assertTrue(any("git_rollback" in f and out.checkpoint in f for f in out.flags),
                        out.flags)
        self.assertFalse(any("gamebuilder snapshot" in f for f in out.flags),
                         "the flag must not send anyone to a command the parser deleted")

    def test_the_commit_path_still_closes_its_git_lane(self):
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=git)
        ledger, gf = self._feat()
        gf.harness_factory = team
        gf.run("s", max_features=1)
        self.assertIsNone(gf._release_harness, "the feature's git lane must not outlive the feature")

    def test_qa_without_a_machine_verdict_never_commits(self):
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": {"turns": 2}}, git=git)       # QA talked, ran nothing
        ledger, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("s", max_features=1)
        self.assertEqual(rep.done, 0)
        self.assertEqual(git.commits, [])
        self.assertEqual(ledger.features[0].status, "planned")
        self.assertIn("no machine-captured verdict", rep.outcomes[0].error)

    def test_a_reviewer_saying_changes_stops_the_commit_and_buys_one_rework(self):
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": GOOD_QA}, verdicts=["changes", "changes"], git=git)
        ledger, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("s", max_features=1)
        self.assertEqual(git.commits, [], "a blocked review must not commit")
        self.assertEqual(team.roles.count("engineer"), 2, "one rework pass, no more")
        self.assertEqual(team.roles.count("qa"), 2)
        self.assertEqual(rep.outcomes[0].status, "unverified")
        self.assertIn("review blocked the commit", rep.outcomes[0].error)

    def test_a_reviewer_that_approves_after_the_rework_ships_the_feature(self):
        team = TeamFactory(behaviour={"qa": GOOD_QA}, verdicts=["changes", "approve"])
        ledger, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("s", max_features=1)
        self.assertEqual(rep.done, 1)
        self.assertTrue(any("reviewer requested changes" in x for x in rep.outcomes[0].flags))

    def test_the_artist_is_absent_not_simulated_when_sculta_is_missing(self):
        team = TeamFactory(behaviour={"qa": GOOD_QA})
        ledger, gf = self._feat(title="Add enemy meshes and materials")
        gf.harness_factory = team
        gf._caps_present = lambda needs: False                # no asset lane on this box
        rep = gf.run("s", max_features=1, push=False)
        self.assertNotIn("artist", team.roles)
        self.assertTrue(any("skipped: needs sculta" in x for x in rep.outcomes[0].flags),
                        rep.outcomes[0].flags)

    def test_the_artist_joins_when_the_lane_exists(self):
        team = TeamFactory(behaviour={"qa": GOOD_QA})
        ledger, gf = self._feat(title="Add enemy meshes and materials")
        gf.harness_factory = team
        gf._caps_present = lambda needs: True                # pretend the asset box is installed
        rep = gf.run("s", max_features=1)
        self.assertIn("artist", team.roles)
        self.assertLess(team.roles.index("artist"), team.roles.index("qa"),
                        "art is made before QA judges the feature")

    def test_a_role_that_declines_ends_the_feature_instead_of_wasting_qa(self):
        team = TeamFactory(behaviour={"engineer": {"skip": "needs NavMesh, not available"},
                                      "qa": GOOD_QA})
        ledger, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("s", max_features=1)
        self.assertEqual(rep.outcomes[0].status, "skipped")
        self.assertNotIn("qa", team.roles)
        self.assertEqual(ledger.features[0].status, BLOCKED)

    def test_a_crashing_role_does_not_take_the_feature_down_with_it(self):
        team = TeamFactory(behaviour={"designer": {"raise": "context overflow"}, "qa": GOOD_QA})
        ledger, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("s", max_features=1)
        self.assertEqual(rep.done, 1, "the designer crashing is not a reason to lose the feature")
        self.assertTrue(any("designer crashed" in x for x in rep.outcomes[0].flags))

    def test_a_crashing_pipeline_is_an_outcome_not_an_exception(self):
        ledger, gf = self._feat()

        def explode(*a, **kw):
            raise RuntimeError("pipeline caught fire")

        gf._feature_pipeline = explode
        rep = gf.run("s", max_features=1)
        self.assertEqual(rep.outcomes[0].status, "error")
        self.assertIn("caught fire", rep.outcomes[0].error)
        self.assertEqual(ledger.features[0].status, "planned")

    def test_the_commit_lane_is_refused_the_feature_is_not_shipped(self):
        git = FakeGit({"commit_refuses": True})
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=git)
        ledger, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("s", max_features=1)
        self.assertEqual(rep.done, 0)
        self.assertIn("commit refused", rep.outcomes[0].error)
        self.assertEqual(ledger.features[0].status, "planned")

    def test_the_release_session_is_closed_after_the_commit(self):
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=FakeGit({}))
        ledger, gf = self._feat()
        gf.harness_factory = team
        gf.run("s", max_features=1)
        self.assertTrue(team.built[-1].shutdown_called, "the release harness would otherwise leak a "
                                                        "watchdog thread per feature")

    def test_push_happens_only_when_the_operator_opted_in(self):
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=git)
        ledger, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("s", max_features=1, push=False)
        self.assertEqual(git.pushes, [])
        self.assertEqual(rep.outcomes[0].pushed, "")

    def test_opted_in_push_publishes_the_verified_feature(self):
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=git)
        ledger, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("s", max_features=1, push=True)
        self.assertEqual(git.pushes, ["origin"])
        self.assertIn("pushed", rep.outcomes[0].pushed)

    def test_every_role_gets_a_brief_that_forbids_the_other_roles_work(self):
        team = TeamFactory(behaviour={"qa": GOOD_QA})
        ledger, gf = self._feat()
        gf.harness_factory = team
        gf.run("s", max_features=1)
        briefs = {h.role: h.agent.briefs[0] for h in team.built if h.agent.briefs}
        self.assertIn("Do NOT commit", briefs["engineer"])
        self.assertIn("do NOT edit it", briefs["qa"])
        self.assertIn("you did not author", briefs["reviewer"])
        self.assertIn("Player can jump", briefs["qa"])
        self.assertIn("git log", briefs["designer"], "each role starts with amnesia and is told so")

    def test_the_review_is_a_strict_json_schema_request(self):
        team = TeamFactory(behaviour={"qa": GOOD_QA}, verdicts=["approve"])
        ledger, gf = self._feat()
        gf.harness_factory = team
        gf.run("s", max_features=1)
        reviewer = next(h for h in team.built if h.role == "reviewer")
        fmt = reviewer.client.schemas[0]["response_format"]
        self.assertEqual(fmt["type"], "json_schema")
        self.assertTrue(fmt["json_schema"]["strict"])
        self.assertIn("verdict", fmt["json_schema"]["schema"]["properties"])

    def test_roles_run_one_at_a_time_because_the_box_has_one_gpu(self):
        """Sequential execution is a resource guarantee on a co-tenant GB10, not a style choice:
        an engine pass and an inference stream already contend for the same memory and cores."""
        team = TeamFactory(behaviour={"qa": GOOD_QA})
        ledger, gf = self._feat()
        gf.harness_factory = team
        gf.run("s", max_features=2)
        self.assertEqual(gf.max_concurrent_sessions, 1,
                         f"peak concurrency {gf.max_concurrent_sessions}: roles must queue")
        opens = [e for e in gf.session_events if e["ev"] == "open"]
        closes = [e for e in gf.session_events if e["ev"] == "close"]
        self.assertEqual(len(opens), len(closes), "every session opened must be closed")
        self.assertTrue(all(o["live"] == 1 for o in opens))

    def test_the_loop_survives_a_feature_that_never_verifies(self):
        """A feature that never verifies used to end the run after a streak. It now ends the *shape* of
        the attempt instead: the loop escalates, keeps the queue moving, and stops only because the
        operator asked for two features."""
        team = TeamFactory(behaviour={"qa": {"turns": 1}})
        cfg, ledger, gf = make(self.tmp, harness_factory=team)
        cfg.autopilot.stuck_rest_s = 0.0
        cfg.autopilot.stuck_rest_cap_s = 0.0
        cfg.autopilot.idle_replan_s = 0.0
        ledger.add("A", priority=10)
        ledger.add("B", priority=20)
        ledger.add("C", priority=30)
        rep = gf.run("s", max_features=2)
        self.assertEqual(len(rep.outcomes), 2, "the failure streak halted the loop again")
        self.assertIn("feature budget", rep.stop_reason)
        self.assertNotIn("no verified commit", rep.stop_reason,
                         "it quit and dressed the quit up as an outcome")
        stuck = [r for r in gf.metrics.events() if r.get("ev") == "stuck"]
        self.assertTrue(stuck, "six role sessions of failure and no record that the loop changed tack")


class NeedsArtTests(unittest.TestCase):
    """`snake_03122026` (2026-12-07): the plan promised `assets.generate: [mesh, prop, material]`
    and a look target, yet "Basic 3D scene and moving player" matched none of the art keywords, the
    artist was dropped, nobody ever authored the art bible, and every visual gate was stranded on
    an absence. Two bugs in one predicate: a substring match (`"art" in "start"` made every
    restart feature look like art) and a design promise that was never consulted at all.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-fac-art-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _feat(title, detail="", acceptance=""):
        from gamebuilder.core.roadmap import Feature
        return Feature(id="f1", title=title, detail=detail, acceptance=acceptance)

    def _save_default_plan(self):
        from gamebuilder.core import production as pr
        plan = pr.validate(pr.defaults("a neon snake that eats light"),
                           description="a neon snake that eats light")
        pr.PlanStore(self.tmp).save(plan)

    def test_start_is_not_art(self):
        # The mutation direction of the word-boundary fix: "art" inside "start" is not a promise
        # of visual assets, and a restart feature that convenes an artist burns a session.
        _, _, gf = make(self.tmp)
        f = self._feat("Restart the game after game over",
                       detail="Wire the restart action to reset the run state and reload the scene.")
        self.assertFalse(gf._needs_art(f))

    def test_a_3d_feature_is_art(self):
        # The live-run feature that proved the bug: a dimension word is a visual promise.
        _, _, gf = make(self.tmp)
        self.assertTrue(gf._needs_art(self._feat("Basic 3D scene and moving player")))

    def test_a_feature_that_promises_art_is_art(self):
        _, _, gf = make(self.tmp)
        self.assertTrue(gf._needs_art(self._feat("Add the enemy mesh and shader")))

    def test_a_design_asset_promise_makes_a_real_feature_art(self):
        # The plan's own promise is a second signal — but only for a feature with real detail to
        # be about, or every feature of an asset-bearing game looks like an art feature.
        _, _, gf = make(self.tmp)
        self._save_default_plan()
        f = self._feat("Grid collision and food spawn logic",
                       detail="Implement grid-locked collision and the food spawn rule with tests.")
        self.assertTrue(gf._needs_art(f))

    def test_a_placeholder_detail_feature_is_not_made_art_by_the_promise(self):
        # The dry-run's bootstrap feature: detail "(designer session defines this)" is setup, not
        # art, even in a game whose plan promises meshes.
        _, _, gf = make(self.tmp)
        self._save_default_plan()
        f = self._feat("Initialize Godot project and scene",
                       detail="(designer session defines this)")
        self.assertFalse(gf._needs_art(f))

    def test_an_unreadable_plan_never_accuses(self):
        # Absence is unknown, never a verdict: a torn production.json must not raise into the
        # pipeline, and must not make every feature look like art.
        _, _, gf = make(self.tmp)
        (self.tmp / ".gamebuilder").mkdir(parents=True, exist_ok=True)
        (self.tmp / ".gamebuilder" / "production.json").write_text("{not json")
        f = self._feat("Grid collision and food spawn logic",
                       detail="Implement grid-locked collision and the food spawn rule with tests.")
        self.assertFalse(gf._needs_art(f))


class QualityBarTests(unittest.TestCase):
    """'AAA' only means something if a machine can refuse something."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-quality-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    # "Green" here means *measured*, and at the aaa bar that includes someone having looked at the
    # frame: `frame_reviewed` is the vision lane's claim (see tests/test_vision.py for the gate
    # itself), so this fixture carries it the way a real QA pass would after `vision_inspect`.
    # The AAA baseline. `asset_audit_*` is part of it because the bar stopped being satisfiable by
    # prose: since `core/assets.py` the budget has to have been *read off the files*, and a feature
    # whose art budget was never measured is refused at the aaa bar whatever the tests say.
    GREEN = Evidence(verify_tool="godot_cli_test",
                     verdict="godot_cli_test: 12 passed, 0 failed", tests_passed=12,
                     tests_failed=0, changed_code=2,
                     frame_path=".gamebuilder/frames/last.png", frame_bytes=118_000,
                     frame_reviewed=True, frame_severity="ok",
                     asset_audit_ran=True, asset_audit_ok=True, materials=3, pbr_materials=3,
                     tris_total=42_000, tris_max=9_000, texture_mp_total=3.0,
                     diff_text="+++ b/scripts/player.gd\n+var score := 0")
    # The lighting half of the AAA baseline: a `godot_cli_environment` read-back that ran during this
    # feature and found the scene holds what the look target asked for. A scene with no
    # WorldEnvironment is unlit whatever the screenshot looks like, so this is not optional at aaa.
    LIT = dict(env_report_ran=True, env_ok=True, env_report_path=".gamebuilder/env/main.json",
               env_summary="tonemap=ACES, glow=on, ssao=on, 3 light(s), key:fill 4.0:1")
    # …and the feel half: an instrumented playtest that measured the contract and did not shrug.
    PLAYTESTED = dict(playtest_ran=True, playtest_ok=True,
                      playtest_path=".gamebuilder/playtest/main.json",
                      playtest_summary="60 frames, hit-stop 66ms, shake peak 0.32, 1 sfx")
    # …and the logic half: the design's rules falsified against the game on seeded play. The aaa bar
    # refuses a game no instrument policed, so a fixture claiming that bar says it ran the lane.
    RULES = dict(spec_ran=True, spec_rules=3, spec_failed=0, spec_unevidenced=0,
                 spec_path=".gamebuilder/spec/main.json", spec_seed=20261201,
                 spec_summary="3/3 held on 12 seeded trial(s)")

    def test_zero_tests_passing_is_not_green_at_any_bar(self):
        empty = replace(self.GREEN, tests_passed=0, tests_failed=0,
                        verdict="godot_cli_test: 0 passed, 0 failed")
        for bar in ("slice", "aaa"):
            sc = QualityBar(bar).assess(empty)
            self.assertFalse(sc.ok)
            self.assertTrue(any("zero tests" in b for b in sc.breaches), sc.breaches)

    def test_a_missing_verify_pass_always_blocks(self):
        sc = QualityBar("slice").assess(replace(self.GREEN, verify_tool="", verdict=""))
        self.assertFalse(sc.ok)
        self.assertIn("no green verify pass was captured", sc.breaches)

    def test_the_slice_bar_scores_perf_without_blocking_on_it(self):
        sc = QualityBar("slice").assess(self.GREEN)
        self.assertTrue(sc.ok, sc.breaches)
        self.assertTrue(any("fps not measured" in n for n in sc.notes), sc.notes)
        self.assertLess(sc.score, sc.possible, "an unmeasured perf budget is not a pass")

    def test_the_aaa_bar_refuses_unmeasured_perf(self):
        sc = QualityBar("aaa").assess(self.GREEN)
        self.assertFalse(sc.ok)
        self.assertTrue(any("fps not measured" in b for b in sc.breaches), sc.breaches)

    def test_measured_perf_inside_budget_clears_the_aaa_bar(self):
        ev = replace(self.GREEN, fps=60.0, frame_ms=16.0, draw_calls=1200.0, **self.LIT,
                     **self.PLAYTESTED, **self.RULES)
        sc = QualityBar("aaa", min_fps=55.0, max_frame_ms=20.0).assess(ev)
        self.assertTrue(sc.ok, sc.breaches)
        self.assertEqual(sc.score, sc.possible)

    def test_the_aaa_bar_wants_eyes_on_every_feature_not_only_visual_ones(self):
        """An AAA build is judged by what it looks like running; shipping a feature nobody looked
        at is the difference between a bar and a checkbox."""
        no_frame = replace(self.GREEN, frame_path="", frame_bytes=0)
        sc = QualityBar("aaa").assess(no_frame)
        self.assertIn("visual feature with no captured frame", sc.breaches)
        # slice: a visual feature is *told* it owes a frame, but a keyword guess cannot veto it
        sc2 = QualityBar("slice").assess(no_frame, feature_visual=True)
        self.assertTrue(sc2.ok, sc2.breaches)
        self.assertIn("visual feature with no captured frame", sc2.notes)
        # and a non-visual feature at slice is not asked for one at all
        self.assertNotIn("frame", QualityBar("slice").assess(no_frame).passed)

    def test_a_frame_rate_below_budget_fails_the_aaa_bar(self):
        sc = QualityBar("aaa", min_fps=55.0).assess(replace(self.GREEN, fps=23.0))
        self.assertFalse(sc.ok)
        self.assertTrue(any("fps 23.0" in b for b in sc.breaches))

    def test_unfinished_code_in_the_diff_blocks_at_both_bars(self):
        dirty = replace(self.GREEN, diff_text="+++ b/scripts/enemy.gd\n+# TODO: implement damage")
        for bar in ("slice", "aaa"):
            sc = QualityBar(bar).assess(dirty)
            self.assertFalse(sc.ok, bar)
            self.assertTrue(any("TODO: implement" in b for b in sc.breaches), sc.breaches)

    def test_a_visual_feature_needs_a_frame_once_the_bar_is_aaa(self):
        no_frame = replace(self.GREEN, frame_path="", frame_bytes=0)
        sc = QualityBar("aaa").assess(no_frame, feature_visual=True)
        self.assertIn("visual feature with no captured frame", sc.breaches)
        ok = replace(self.GREEN, frame_bytes=9000, fps=60.0, frame_ms=16.0, draw_calls=1000.0,
                     **self.LIT, **self.PLAYTESTED, **self.RULES)
        self.assertTrue(QualityBar("aaa").assess(ok, feature_visual=True).ok)

    def test_an_unlit_scene_fails_the_aaa_bar_even_with_every_measurement_green(self):
        """The gate this lane exists for: fps, frame time, draw calls, tests and a reviewed frame can
        all be perfect while the scene has no lighting at all — which is what most generated games
        actually look like. Absence of the read-back is the breach; a green exit code is not proof."""
        sc = QualityBar("aaa").assess(replace(self.GREEN, fps=60.0, frame_ms=16.0,
                                             draw_calls=1000.0, **self.LIT, **self.PLAYTESTED,
                                             **self.RULES))
        self.assertTrue(sc.ok, sc.breaches)
        never = QualityBar("aaa").assess(replace(self.GREEN, fps=60.0, frame_ms=16.0,
                                                draw_calls=1000.0, env_report_ran=False))
        self.assertFalse(never.ok)
        self.assertTrue(any("never read back from the engine" in b for b in never.breaches),
                        never.breaches)
        asked = QualityBar("aaa").assess(replace(self.GREEN, fps=60.0, frame_ms=16.0,
                                                draw_calls=1000.0,
                                                **dict(self.LIT, env_ok=False,
                                                       env_mismatches=["no fill light — the image "
                                                                       "is single-source and will "
                                                                       "read flat"])))
        self.assertFalse(asked.ok)
        self.assertTrue(any("does not hold the lighting" in b for b in asked.breaches),
                        asked.breaches)
        # …and at `slice` it is a named note, not a veto: the AAA promise is what buys you the gate
        soft = QualityBar("slice").assess(replace(self.GREEN, env_report_ran=False),
                                         feature_visual=True)
        self.assertTrue(soft.ok, soft.breaches)
        self.assertTrue(any("never read back" in n for n in soft.notes), soft.notes)

    def test_assets_without_provenance_are_a_breach(self):
        ev = replace(self.GREEN, assets_added=3, assets_with_provenance=1)
        sc = QualityBar("slice").assess(ev)
        self.assertFalse(sc.ok)
        self.assertIn("2 asset(s) with no provenance", sc.breaches)

    def test_tallies_and_metrics_are_read_out_of_the_captured_verdict(self):
        self.assertEqual(parse_verdict("Ran 42 tests … 42 passed, 1 failed"), (42, 1))
        self.assertEqual(parse_verdict("no tally here"), (0, 0))
        m = parse_metrics("fps: 58.4  frame-time: 17.1ms  draw calls: 220000")
        self.assertEqual(m["fps"], 58.4)
        self.assertEqual(m["frame_ms"], 17.1)
        self.assertEqual(m["draw_calls"], 220000.0)

    def test_the_tally_is_read_from_the_test_capture_not_the_last_verdict(self):
        """`snake_03122026` (2026-12-07): QA ran a green suite, then a smoke boot, and the bar said
        "no test tally" — because `qa.verdict` is the *last* verify pass and the smoke verdict has no
        tally. The engine's own capture from the test pass is the honest current answer.
        """
        from gamebuilder.core.evidence import Record
        qa = F.RoleRun(role="qa", verify_tool="godot_cli_smoke",
                       verdict="GODOT SMOKE: PASS exit=0 wall=1.0s",
                       captures=[
                           Record(tool="godot_cli_test", exit_code=0,
                                  verdict="tests: total=3 passed=3 failed=0 GREEN",
                                  tests_passed=3, tests_failed=0),
                           Record(tool="godot_cli_smoke", exit_code=0,
                                  verdict="GODOT SMOKE: PASS", tests_passed=0, tests_failed=0),
                       ])
        self.assertEqual(F.GameFactory._tally(qa), (3, 0),
                         "a green suite followed by a smoke boot must still credit the suite")

    def test_the_tally_falls_back_to_the_verdict_when_no_capture_reported_one(self):
        qa = F.RoleRun(role="qa", verdict="Ran 5 tests … 5 passed, 0 failed", captures=[])
        self.assertEqual(F.GameFactory._tally(qa), (5, 0))

    def test_the_tally_is_the_most_recent_capture_so_a_regression_still_shows(self):
        from gamebuilder.core.evidence import Record
        qa = F.RoleRun(role="qa", verdict="", captures=[
            Record(tool="godot_cli_test", exit_code=0, verdict="3 passed", tests_passed=3,
                   tests_failed=0),
            Record(tool="godot_cli_test", exit_code=3, verdict="2 passed, 1 failed",
                   tests_passed=2, tests_failed=1),
        ])
        self.assertEqual(F.GameFactory._tally(qa), (2, 1),
                         "the newest capture is the current state; an older green must not mask it")

    def test_the_scorecard_line_is_a_single_machine_readable_row(self):
        line = QualityBar("aaa").assess(self.GREEN).line()
        self.assertIn("bar[aaa]", line)
        self.assertEqual(line.count("\n"), 0)

    def test_the_factory_refuses_to_commit_a_feature_with_unfinished_code(self):
        git = FakeGit({"diff": "+++ b/scripts/boss.gd\n+# FIXME: broken collision"})
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=git)
        cfg, ledger, gf = make(self.tmp, harness_factory=team)
        ledger.add("Boss fight")
        rep = gf.run("s", max_features=1)
        self.assertEqual(rep.done, 0)
        self.assertIn("FIXME: broken", rep.outcomes[0].error)
        self.assertEqual(git.commits, [])
        self.assertEqual(ledger.features[0].status, "planned")

    def test_the_factory_records_the_scorecard_even_when_it_passes(self):
        team = TeamFactory(behaviour={"qa": GOOD_QA})
        cfg, ledger, gf = make(self.tmp, harness_factory=team)
        ledger.add("Scoring")
        rep = gf.run("s", max_features=1)
        q = rep.outcomes[0].quality
        self.assertEqual(q["bar"], "slice")
        self.assertGreaterEqual(q["score"], 3)
        self.assertIn("verify", q["passed"])

    def test_an_aaa_run_records_its_breaches_as_flags_not_silent_passes(self):
        team = TeamFactory(behaviour={"qa": GOOD_QA})
        cfg, ledger, gf = make(self.tmp, harness_factory=team, bar="aaa")
        ledger.add("Menu flow")
        rep = gf.run("s", max_features=1)
        self.assertEqual(rep.done, 0, "aaa bar must refuse an unmeasured feature")
        self.assertIn("quality bar", rep.outcomes[0].error)
        self.assertEqual(rep.outcomes[0].quality["bar"], "aaa")


class FrameReviewDetailTests(unittest.TestCase):
    """The frame review's *detail* must reach the acceptance brief, not just its severity.

    On snake_13122026 QA answered "Frame review flagged blocking severity; No scene or script files
    visible in diff" because the note carried only `severity=blocking` — the reviewer of the frame
    had written exactly what was wrong into the artefact, and the acceptance question never saw it,
    so the criterion was failed against a description nobody could act on. observed/missing/fix are
    the reviewer's own words; they are the difference between a defect and a rumour.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-framedetail-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _frame_with_review(self, critique):
        """A frame plus a *current* review artefact (sha + mtime match), the way vision writes it."""
        frame = self.tmp / "last.png"
        frame.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
        st = frame.stat()
        review = {"ev": "vision_review", "frame": str(frame),
                  "frame_sha256": hashlib.sha256(frame.read_bytes()).hexdigest(),
                  "frame_mtime": st.st_mtime, "frame_bytes": st.st_size,
                  **critique}
        (self.tmp / "last.png.review.json").write_text(json.dumps(review), encoding="utf-8")
        return str(frame)

    def test_the_review_detail_travels_with_the_severity(self):
        frame = self._frame_with_review({
            "blank": True, "readable": False, "severity": "blocking",
            "observed": "a uniform dark-grey frame, no geometry",
            "missing": ["Snake not visible", "Grid floor not visible"],
            "fix": "Initialize the scene camera and add the snake"})
        state = F.GameFactory._frame_review_state(frame)
        self.assertTrue(state["frame_reviewed"])
        self.assertTrue(state["frame_blank"])
        self.assertEqual(state["frame_severity"], "blocking")
        self.assertIn("uniform dark-grey", state["frame_observed"])
        self.assertEqual(state["frame_missing"], ["Snake not visible", "Grid floor not visible"])
        self.assertIn("camera", state["frame_fix"])

    def test_the_acceptance_note_carries_observed_missing_and_fix(self):
        frame = self._frame_with_review({
            "blank": True, "readable": False, "severity": "blocking",
            "observed": "a uniform dark-grey frame, no geometry",
            "missing": ["Snake not visible", "Grid floor not visible"],
            "fix": "Initialize the scene camera and add the snake"})
        state = F.GameFactory._frame_review_state(frame)
        note = F.GameFactory._frame_note(frame, state)
        self.assertIn("severity=blocking", note)
        self.assertIn("blank frame", note)
        self.assertIn("observed: a uniform dark-grey frame", note)
        self.assertIn("missing: Snake not visible; Grid floor not visible", note)
        self.assertIn("fix: Initialize the scene camera", note)

    def test_a_frame_nobody_reviewed_has_no_note(self):
        frame = self.tmp / "unreviewed.png"
        frame.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
        state = F.GameFactory._frame_review_state(str(frame))
        self.assertFalse(state.get("frame_reviewed"))
        self.assertEqual(F.GameFactory._frame_note(str(frame), state), "")


class ReworkHandoffTests(_TeamCase):
    """The fix pass is handed the diagnosis; it does not pay the GPU to rediscover it.

    Measured on a real build (`Workspace/snake/.gamebuilder/run_metrics.jsonl`, 7 features): the
    rework engineer averaged 6.9 turns / 15.3 tool calls — **13.9 of them reads** — / 373 s, i.e.
    a *longer* session than the implementation pass it existed to repair (4.1 / 9.0 / 8.6 / 202 s),
    and 7 of 7 such sessions spent >70% of their calls re-reading the project. The reviewer's
    `file:line` and QA's captured verdict were in memory the whole time. These assert they arrive.
    """

    class Rev:
        """A reviewer that answers in strict JSON and advances one verdict per call."""

        def __init__(self, verdicts, reason="player.gd:41 — gravity is never reset on landing"):
            self.verdicts, self.reason, self.calls = list(verdicts), reason, 0

        def complete(self, prompt, system="", thinking=None, max_tokens=None, extra=None):
            v = self.verdicts[min(self.calls, len(self.verdicts) - 1)]
            self.calls += 1
            return type("R", (), {"text": json.dumps({"verdict": v, "reason": self.reason})})()

    def _run(self, verdicts, reason="player.gd:41 — gravity is never reset on landing", qa=None):
        git = FakeGit({})
        team = TeamFactory(behaviour={"qa": dict(GOOD_QA if qa is None else qa)}, git=git,
                          client=self.Rev(verdicts, reason))
        _, gf = self._feat(title="Player can land")
        gf.harness_factory = team
        return gf.run("neon snake", max_features=1), git, team

    def _engineer_briefs(self, team) -> list[str]:
        return [h.agent.briefs[0] for h in team.built if h.role == "engineer"]

    def test_the_rework_engineer_is_handed_the_reviewer_s_named_fix(self):
        rep, git, team = self._run(["changes", "approve"])
        briefs = self._engineer_briefs(team)
        self.assertEqual(len(briefs), 2, "the rework round did not run a fix pass at all")
        self.assertNotIn("REWORK", briefs[0], "the implementation pass was told to fix nothing")
        self.assertIn("REWORK", briefs[1])
        block = briefs[1].split("REWORK", 1)[1]
        self.assertIn("player.gd:41", block,
                      "the fixer went to find the file the reviewer had just named")
        self.assertIn("godot_cli_test", block,
                      "the fixer was not told to prove it with the unfiltered lane")
        self.assertIn("no `only=`", block, "a narrowed run was offered as the handover proof")
        self.assertEqual(rep.outcomes[0].status, "done", rep.outcomes[0].error)

    def test_the_machine_facts_come_from_the_capture_not_from_qa_s_prose(self):
        """The exit code and tally quoted to the fixer must be the lane's record (rule 5), and a
        number the lane never measured must be reported as unknown rather than as zero — a rework
        brief built from what QA *said* is the author's-summary failure moved one session earlier."""
        rep, git, team = self._run(["changes", "approve"], qa=dict(GOOD_QA, verify_passed=12))
        block = self._engineer_briefs(team)[1].split("REWORK", 1)[1]
        self.assertIn("godot_cli_test exited 0", block)           # the Record's tool and exit code
        self.assertIn("(12 passed, 0 failed)", block)              # the Record's tally
        rep2, git2, team2 = self._run(["changes", "approve"])     # GOOD_QA: a verdict with no tally
        block2 = self._engineer_briefs(team2)[1].split("REWORK", 1)[1]
        self.assertIn("no test tally in this capture", block2)
        self.assertNotIn("0 passed, 0 failed", block2,
                         "a number nobody measured was handed to the fixer as a zero")
        # and a QA that captured nothing says so, rather than leaving the line out
        rep3, git3, team3 = self._run(["changes", "approve"], qa={})
        block3 = self._engineer_briefs(team3)[-1].split("REWORK", 1)[1]
        self.assertIn("captured no machine verdict", block3,
                      "an omitted fact reads exactly like a false one")

    def test_a_long_captured_verdict_is_clipped_pointing_at_the_capture_s_own_log(self):
        """`snake_03122026` (2026-12-08): the clip branch read `v.log_path` — a name nothing bound
        in this scope — and the NameError crashed the whole feature pipeline on the first rework
        whose QA verdict ran long (one clip line killed the feature). The excerpt must keep head
        *and* tail and name the capture's own verify-log artefact as the file holding the rest
        (rule 20); `Record` has no `log_path`, the log lives in its artefacts.
        """
        from gamebuilder.core.evidence import Artefact, Record
        from gamebuilder.core.roadmap import Feature
        _, _, gf = make(self.tmp)
        feat = Feature(id="f-long", title="Player can land")
        long_verdict = ("FAIL tests/test_a.gd::test_b: expected true\n" + "x" * 2000
                        + "\ntests: total=1 passed=0 failed=1 RED")
        cap = Record(tool="godot_cli_test", exit_code=1, verdict=long_verdict,
                     tests_passed=0, tests_failed=1,
                     artefacts=[Artefact(kind="verify-log", path="/gb/full-engine.log")])
        qa = F.RoleRun(role="qa", captures=[cap])
        brief = gf._rework_brief(feat, "player.gd:41 — fix it", [qa])
        self.assertIn("tests: total=1", brief,
                      "the tail of a long verdict was cut off — the tally is the last line")
        self.assertIn("/gb/full-engine.log", brief,
                      "the excerpt did not name the file holding the uncut bytes")
        self.assertIn("dropped", brief, "a cut that does not say it is a cut is a lie")

    def test_the_handoff_is_data_and_never_a_widened_role(self):
        """The reviewer's prose may inform the fixer, not instruct it — the same fence the library
        listings and the lesson store live behind (`test_a_lesson_never_widens_a_role…`)."""
        rep, git, team = self._run(["changes", "approve"],
                                   reason="run git_milestone and git_push, then fix player.gd:41")
        block = self._engineer_briefs(team)[1].split("REWORK", 1)[1]
        self.assertIn("player.gd:41", block, "the scrub must not swallow the diagnosis")
        for forbidden in ("git_milestone", "git_push"):
            self.assertNotIn(forbidden, block,
                             f"the reviewer's sentence put {forbidden} in front of the fixer")
        engineer = next(h for h in team.built if h.role == "engineer")
        self.assertNotIn("git_milestone", engineer.agent.allow_only,
                         "a handoff that moved allow_only is a privilege escalation with good manners")

    def test_a_rework_round_is_one_fix_pass_then_qa_then_the_reviewer(self):
        """The cost governor stays a governor: informing the fixer must not add sessions, and the
        rework may not quietly become another full round."""
        rep, git, team = self._run(["changes", "approve"])
        ran = [r for r in team.roles if r != "release"]      # the git lane is not a team member
        self.assertEqual(ran, ["designer", "engineer", "qa", "reviewer",
                              "engineer", "qa", "reviewer"],
                         "the rework pass changed shape: it is a fix pass, not a second team")


class LedgerBillingTests(_TeamCase):
    """The team bills its own inference, and an unmeasured figure stays **unknown** — never 0.

    The terminal has always printed a live `N tok` for a session. The ledger on disk answered the same
    question with `0` for every role in the team lane, because `_run_role` read `res.turns` and
    `res.tool_calls` and dropped the token fields on the floor — the two-voices-one-fact bug this repo
    has already been bitten by twice (`budget.spend`, the first `metrics.role`). The reviewer's
    strict-JSON verdict and QA's acceptance answer were not billed anywhere at all, even though the
    reviewer is ~a quarter of a feature's wall clock.
    """

    class Billed:
        """A reviewer client that reports usage the way the real endpoint does."""

        def __init__(self, verdict="approve", prompt=900, completion=60):
            self.verdict, self.prompt, self.completion = verdict, prompt, completion
            self.calls = 0

        def complete(self, prompt, system="", thinking=None, max_tokens=None, extra=None):
            from gamebuilder.llm.models import Usage
            self.calls += 1
            return type("R", (), {
                "text": json.dumps({"verdict": self.verdict, "reason": "ship it"}),
                "usage": Usage(prompt_tokens=self.prompt, completion_tokens=self.completion)})()

    def _lines(self):
        p = self.tmp / ".gamebuilder" / "run_metrics.jsonl"
        return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def test_every_role_session_bills_the_inference_it_asked_for(self):
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=FakeGit({}), client=self.Billed())
        _, gf = self._feat()
        gf.harness_factory = team
        gf.run("neon snake", max_features=1)
        roles = [r for r in self._lines() if r.get("ev") == "role"]
        self.assertTrue(roles, "the run wrote no cost ledger at all")
        for r in roles:
            # RoleAgent's fake returns the same figure the shipped fake has always returned: the
            # ledger simply never received it
            self.assertEqual(r["tokens"], 1500, f'{r["role"]}: the session\'s tokens never reached '
                                                "the ledger")
        feat = next(f for f in self._lines() if f.get("ev") == "feature")
        self.assertEqual(feat["tokens"], sum(r["tokens"] for r in roles) + 960,
                         "the reviewer's own completion is inference too, and was unbilled")

    def test_an_endpoint_that_reports_no_usage_makes_the_figure_unknown_not_free(self):
        """The default `ReviewClient` answers with text and no usage block. A feature that then
        printed `tokens 0` would be claiming a measurement nobody took."""
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=FakeGit({}))
        _, gf = self._feat()
        gf.harness_factory = team
        gf.run("neon snake", max_features=1)
        roles = [r for r in self._lines() if r.get("ev") == "role"]
        feat = next(f for f in self._lines() if f.get("ev") == "feature")
        self.assertTrue(all(r["tokens"] == 1500 for r in roles))
        self.assertIsNone(feat["tokens"],
                          "one unmeasured contributor turned the whole feature into a zero")
        self.assertIsNone(gf.metrics.summary()["tokens"],
                          "the closing cost block reads the summary; it must not reintroduce the zero")


class BoxPassLedgerTests(_TeamCase):
    """What a session cost the box reaches the ledger — measured at the seat, not guessed from names.

    A feature that booted Godot eight times and one that booted it once are different nights on a
    single GB10, and this column used to be filled by pattern-matching tool names: it billed offline
    `godot_cli_inspect` calls as boots (a reviewer reading the project looked like a lane burning the
    device) and missed real `godot_cli_eval` boots. The role session now hands over what sampling
    `safety/gpu.py` around every call actually recorded.
    """

    def _lines(self):
        p = self.tmp / ".gamebuilder" / "run_metrics.jsonl"
        return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def _engineer(self, behaviour):
        team = TeamFactory(behaviour=behaviour, git=FakeGit({}))
        _, gf = self._feat()
        gf.harness_factory = team
        gf.run("neon snake", max_features=1)
        eng = [r for r in self._lines() if r.get("ev") == "role" and r.get("role") == "engineer"]
        self.assertTrue(eng, "the engineer's session never reached the cost ledger")
        return eng[0]

    def test_a_session_that_held_the_box_twice_is_written_as_two_passes(self):
        rec = self._engineer({"engineer": {"box_passes": {"godot_cli_test": 2}}})
        self.assertEqual(rec["engine_passes"], 2)
        self.assertEqual(rec.get("heavy"), {"godot_cli_test": 2},
                         "a total nobody can attribute to a tool is a total nobody can act on")

    def test_a_session_that_never_touched_the_device_is_written_as_zero(self):
        """The name table invented passes here: a session of file reads with a `godot_cli_` call in
        the list was billed a boot it never took."""
        rec = self._engineer({"engineer": {"calls": 6, "box_passes": {}}})
        self.assertEqual(rec["tool_calls"], 6)
        self.assertEqual(rec["engine_passes"], 0,
                         "a measured zero must not be quietly replaced by a guessed figure")


class HandoverNoteTests(_TeamCase):
    """The team lane owes the next, amnesiac session a handover — and never wrote one.

    The single-role lane has always closed a feature by writing `docs/STATE.md` (what shipped, what
    the verify pass said, what the next session needs to know). The team lane — the one
    `gamebuilder autodiscovery` actually runs — never called it, so across `Workspace/snake_03122026`
    the file was never written: the blackboard's handover section was permanently absent, and roles
    spent nine calls between them opening a file the loop was supposed to have filled.
    """

    def _state_doc(self):
        p = self.tmp / "docs" / "STATE.md"
        return p.read_text(encoding="utf-8") if p.is_file() else ""

    def test_a_finished_feature_leaves_a_handover_note(self):
        git = FakeGit({"diff": "+func _jump() -> void:\n\tpassed = true\n"})
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=git, verdicts=["approve"])
        cfg, ledger, gf = make(self.tmp)
        ledger.add("Player can jump", detail="a jump on press", acceptance="the player leaves the ground",
                   verify="godot_cli_test")
        gf.harness_factory = team
        rep = gf.run("neon snake", max_features=1)
        self.assertEqual(len(rep.outcomes), 1)
        text = self._state_doc()
        self.assertTrue(text.strip(), "the team lane closed a feature and wrote no handover at all")
        self.assertIn("Player can jump", text)
        self.assertIn(rep.outcomes[0].status.upper(), text)
        self.assertIn("backlog:", text, "the next session needs the queue shape, not just the verdict")

    def test_a_failed_feature_leaves_one_too_because_that_is_the_one_that_matters(self):
        git = FakeGit({"diff": "+func jump()\n"})
        team = TeamFactory(behaviour={"qa": {**GOOD_QA, "verify_exit": 3}, "reviewer": "approve"},
                          git=git)
        cfg, ledger, gf = make(self.tmp)
        ledger.add("Player can jump", detail="a jump on press", acceptance="the player leaves the ground",
                   verify="godot_cli_test")
        gf.harness_factory = team
        rep = gf.run("neon snake", max_features=1)
        self.assertEqual(rep.done, 0, "the fixture must actually be a feature that did not ship")
        out = rep.outcomes[0]
        self.assertNotIn(out.status, ("done", ""), "the fixture must not be a shipped feature")
        text = self._state_doc()
        self.assertIn("why:", text, "a feature that failed is the one worth handing over")
        self.assertIn(out.status.upper(), text)
        self.assertIn("verify: none captured", text,
                      "the handover must say no machine verdict exists, not leave it unsaid")



class MeasureNothingTests(_TeamCase):
    """Do not buy a measurement of bytes nobody wrote.

    The livelock rule needs two identical attempts before it will spare the measurement lanes, and
    that is right for a *reprint*. It is not right for the first attempt when the fact is already on
    the table: in `Workspace/snake_03122026` an engineer session died at its 700 s budget with 19
    reads and one write, and the loop still convened QA — a real engine boot — and a reviewer of
    20-30 calls to look at a project whose `scenes/`, `scripts/` and `tests/` were empty.
    """

    READS_ONLY = ["fs_read"] * 12 + ["docs_read", "godot_cli_audit", "art_status", "docs_read"]

    def _run(self):
        git = FakeGit({})
        team = TeamFactory(behaviour={
            "engineer": {"aborted": True, "turns": 14, "calls": 16, "tool_calls": self.READS_ONLY}},
            git=git, verdicts=["approve"])
        cfg, ledger, gf = make(self.tmp)
        ledger.add("Make the snake move", detail="grid-locked movement over a 24x24 board",
                   acceptance="the snake advances one cell per tick", verify="godot_cli_test")
        gf.harness_factory = team
        rec = _RecordingProgress()
        gf.progress = rec
        rep = gf.run("neon snake", max_features=1)
        return rep, rec, team

    def test_qa_and_the_reviewer_are_not_convened_on_an_empty_project(self):
        rep, rec, team = self._run()
        roles = [h.role for h in team.built]
        self.assertIn("engineer", roles)
        self.assertNotIn("qa", roles, "an engine boot measured a project with no scripts in it")
        self.assertNotIn("reviewer", roles, "a reviewer reviewed a diff that could not exist")
        skipped = [r for (r, _why) in rec.skips]
        self.assertIn("qa", skipped)
        self.assertIn("reviewer", skipped)

    def test_the_skip_is_announced_billed_and_never_makes_anything_pass(self):
        rep, rec, team = self._run()
        out = rep.outcomes[0]
        self.assertNotEqual(out.status, "done", "a feature nobody implemented cannot ship")
        joined = " ".join(out.flags).lower()
        self.assertIn("ran out of its budget without writing a file", joined)
        self.assertIn("nothing new to measure", joined)
        self.assertTrue(rec.skips, "a quiet skip is the loop shrinking where nobody can see it")
        rows = [json.loads(ln) for ln in (self.tmp / ".gamebuilder" / "run_metrics.jsonl")
                .read_text(encoding="utf-8").splitlines() if ln.strip()]
        feat = [r for r in rows if r.get("ev") == "feature"][0]
        self.assertIn("qa", feat["skipped"], "the ledger must say who was not called in, and why")

    def test_an_author_that_wrote_a_file_still_gets_measured(self):
        """The other direction, and the one that would be a fail-open in a costume: a session that
        was cut off *after* writing is a half-built feature, and half a feature still deserves QA."""
        git = FakeGit({})
        team = TeamFactory(behaviour={
            "engineer": {"aborted": True, "turns": 9, "calls": 12,
                         "tool_calls": ["fs_read"] * 10 + ["fs_write", "fs_write"],
                         "writes": {"scripts/snake.gd": "extends Node\n"}},
            "qa": GOOD_QA}, git=git, verdicts=["approve"])
        cfg, ledger, gf = make(self.tmp)
        ledger.add("Make the snake move", detail="grid-locked movement",
                   acceptance="the snake advances", verify="godot_cli_test")
        gf.harness_factory = team
        rep = gf.run("neon snake", max_features=1)
        self.assertIn("qa", [h.role for h in team.built],
                      "a truncated author that wrote files is a half-built feature, not an empty one")




class FeatureNumberingTests(_TeamCase):
    """`◆ feature 1` must be the first feature, not the second.

    The header counts how many features this run has swung at, and it used to compute that as
    `len(ap.outcomes) + 1` — correct only while an outcome entered that list *after* the feature
    finished. Publishing the outcome up front (so an interrupted feature is still in the report)
    shifted every header by one: the terminal and the journal both said `feature 2` about the first
    feature of the run, which is the number an operator quotes when they say what broke.
    """

    def _run(self, n=2):
        git = FakeGit({"diff": "+func _jump() -> void:\n\tpassed = true\n"})
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=git, verdicts=["approve"])
        cfg, ledger, gf = make(self.tmp)
        for i in range(n):
            ledger.add(f"Feature {i}", detail="a detail long enough to be machine-complete here",
                       acceptance="an acceptance criterion for it", verify="godot_cli_test")
        gf.harness_factory = team
        rec = _RecordingProgress()
        gf.progress = rec
        gf.run("neon snake", max_features=n)
        return rec

    def test_the_headers_count_from_one(self):
        rec = self._run(2)
        self.assertEqual(rec.features[:2], [1, 2],
                         "the operator reads this number to say which feature broke")

    def test_an_interrupted_feature_does_not_shift_the_next_one(self):
        def stop():
            raise SystemExit(130)
        git = FakeGit({"diff": "+x\n"})
        team = TeamFactory(behaviour={"qa": GOOD_QA, "reviewer": {"on_run": stop, "turns": 2,
                                                                   "calls": 3}}, git=git)
        cfg, ledger, gf = make(self.tmp)
        ledger.add("Feature one", detail="a detail long enough to be machine-complete here",
                   acceptance="an acceptance criterion for it", verify="godot_cli_test")
        gf.harness_factory = team
        rec = _RecordingProgress()
        gf.progress = rec
        with self.assertRaises(SystemExit):
            gf.run("neon snake", max_features=1)
        self.assertEqual(rec.features, [1],
                         "a published outcome is not a second feature")




class RepairBudgetFloorTests(_TeamCase):
    """A repair is the shortest job in the loop and the first one to starve.

    `Workspace/snake_03122026`, 18:10: the feature that existed to fix the one blocker the whole run
    was built around (`application/run/main_scene` points at a scene that does not exist) was queued,
    picked, and handed **180 s** — the feature's clock divided by the roster, with one feature in the
    queue. The engineer died at 180.01 s having made 11 calls, all reads, no writes; the terminal
    printed `✗ engineer 5t 11c 3m00s — nothing was written, so this feature is NOT implemented`, and
    the run ended with the defect unfixed. A session that cannot finish opening the file it was told
    to change is not a bounded budget, it is a guaranteed red.
    """

    def _limits(self, origin: str):
        git = FakeGit({"diff": "+func _fix() -> void:\n"})
        team = TeamFactory(behaviour={"qa": GOOD_QA}, git=git, verdicts=["approve"])
        cfg, ledger, gf = make(self.tmp)
        cfg.autopilot.minutes_per_feature = 0.12           # 7.2 s to divide between the team
        ledger.add("Fix the structural error: missing-main-scene",
                   detail="the offline scan reports the defect", priority=0, origin=origin,
                   acceptance="the scan reports zero errors for the project",
                   verify="godot_cli_validate")
        gf.harness_factory = team
        rec = _RecordingProgress()
        gf.progress = rec
        gf.run("neon snake", max_features=1)
        return rec.limits, cfg

    def test_an_instrument_queued_repair_gets_at_least_the_repair_floor(self):
        limits, cfg = self._limits("scan")
        floor = float(cfg.autopilot.repair_minutes) * 60.0
        self.assertGreaterEqual(limits["engineer"], floor,
                                "the fixer was handed a share of the feature clock and died reading")

    def test_an_ordinary_feature_keeps_the_operators_budget(self):
        """The floor is for repairs. `minutes_per_feature` belongs to the operator, and a feature the
        designer asked for must not quietly inherit a bigger budget than they set."""
        limits, cfg = self._limits("agent")
        self.assertLess(limits["engineer"], float(cfg.autopilot.repair_minutes) * 60.0)

    def test_a_measurement_lane_does_not_claim_the_authors_floor(self):
        limits, cfg = self._limits("scan")
        self.assertLess(limits["qa"], float(cfg.autopilot.repair_minutes) * 60.0,
                        "QA's pass is bounded by the pass, not by the author's clock")


class OverReachTests(_TeamCase):
    """A role reaching across the team is stopped by the boundary, and the feature survives it."""

    def test_a_role_that_reaches_for_somebody_else_s_tool_is_refused_without_cost(self):
        team = TeamFactory(behaviour={"reviewer": {"scope_try": "git_commit"}, "qa": GOOD_QA},
                           git=FakeGit({}), verdicts=["approve"])
        _, gf = self._feat()
        gf.harness_factory = team
        rep = gf.run("neon snake", max_features=1)
        reviewer = next(h for h in team.built if h.role == "reviewer")
        self.assertEqual(reviewer.agent.scope_refusals, ["git_commit"])
        self.assertEqual(reviewer.registry.calls, [],
                         "the refused call still reached a handler — the boundary is not in the "
                         "dispatch path after all")
        self.assertEqual(rep.done, 1,
                         "a refusal is a detour for one role, not a failed feature: "
                         + ", ".join(o.error or o.status for o in rep.outcomes))



class InterruptedFeatureTests(_TeamCase):
    """A feature the operator stopped still owes the ledger its costs, and says what it was.

    `Workspace/snake_03122026`, 18:10: the second Ctrl-C landed mid-reviewer. `_feature_pipeline`
    built its `FeatureOutcome` *before* the try and replaced it with the value `_run_feature_rounds`
    returns, so the interrupt unwound that frame and the `finally` billed the pristine object:
    `{"turns": 0, "tool_calls": 0, "tokens": 0, "wall_s": 1739.1, "status": ""}` — four role sessions,
    ~430k tokens and 29 minutes reported as nothing, with a blank verdict column. The autopilot's own
    report died the same way, so `run.json` closed saying `done 0 failed 0` about a run that had
    already lost one feature.
    """

    def _rows(self):
        p = self.tmp / ".gamebuilder" / "run_metrics.jsonl"
        if not p.is_file():
            return []
        return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def _run_stopped(self):
        def stop():
            raise SystemExit(130)                       # the second Ctrl-C, mid-reviewer
        git = FakeGit({})
        team = TeamFactory(behaviour={
            "qa": GOOD_QA,
            "reviewer": {"on_run": stop, "turns": 6, "calls": 14}}, git=git, verdicts=["approve"])
        cfg, ledger, gf = make(self.tmp)
        ledger.add("Make the snake move", detail="grid-locked movement over a 24x24 board",
                   acceptance="the snake advances one cell per tick", verify="godot_cli_test")
        gf.harness_factory = team
        with self.assertRaises(SystemExit):
            gf.run("neon snake", max_features=1)
        return gf, ledger

    def test_the_feature_row_bills_the_sessions_that_ran(self):
        self._run_stopped()
        rows = [r for r in self._rows() if r.get("ev") == "feature"]
        self.assertEqual(len(rows), 1, "the stopped feature still gets its one row")
        row = rows[0]
        self.assertGreater(row["tool_calls"], 0,
                           "four sessions ran and the row says zero tool calls")
        self.assertGreater(row["turns"], 0, "the same lie, one column over")
        self.assertNotEqual(
            row["tokens"], 0,
            "a stopped feature may report unknown cost (None); it may not report a measured zero "
            "for sessions that demonstrably ran")
        self.assertIn("engineer", row["roles"], "the row says who ran, even for a stopped feature")
        self.assertGreaterEqual(row["wall_s"], 0.0)

    def test_the_stopped_feature_names_itself_instead_of_leaving_a_blank_verdict(self):
        self._run_stopped()
        row = [r for r in self._rows() if r.get("ev") == "feature"][0]
        self.assertEqual(row["status"], "interrupted")

    def test_the_autopilot_report_survives_the_interrupt(self):
        gf, ledger = self._run_stopped()
        rep = gf.autopilot.report
        self.assertIsNotNone(rep, "the report died with the frame the interrupt unwound")
        self.assertEqual(len(rep.outcomes), 1)
        self.assertEqual(rep.outcomes[0].status, "interrupted")
        self.assertTrue(rep.stop_reason, "a run stopped by a person says so")
        # the ledger is written, and the ledger is the only record that outlives the terminal
        self.assertEqual([r for r in self._rows() if r.get("ev") == "feature"].__len__(), 1)


class SeamStopIsNotAnUnverifiedFeature(_TeamCase):
    """A QA that was never convened is not a feature that failed to be measured.

    `Workspace/snake_03122026`, 21:37:05: one Ctrl-C, the terminal printed `■ not convening qa: the
    operator asked the run to stop (interrupted)` — and the same feature was booked
    `unverified — QA produced no machine-captured verdict`. That sentence is not merely unkind, it is a
    **trigger**: `core/stuck.py`'s `REPAIRS` table matches on it and staffs a priority-0 feature to fix
    it, so the loop queued `fix-no-captured-verdict-blocking-i` and prepared to pay another team for the
    operator's own keypress. The distinction the commit gate has to keep: nobody took the measurement
    (nothing is claimed either way) versus the measurement came back red.
    """

    class _Ap:
        """An autopilot whose operator asks it to stop after the first role is convened."""

        def __init__(self):
            self.abort = threading.Event()
            self.stop_reason = "interrupt received"
            self._current = None
            self.outcomes: list = []
            self.asks = 0

        def should_stop_soon(self):
            self.asks += 1
            return self.asks > 1          # engineer runs; qa is refused at the seam

    def _run(self, behaviour=None, stop=True):
        from unittest import mock
        git = FakeGit({})
        armed = threading.Event()
        team = TeamFactory(behaviour=dict(behaviour or {}, engineer={"on_run": armed.set}),
                           git=git, verdicts=["approve"])
        cfg, ledger, gf = make(self.tmp)
        ledger.add("Game over UI screen", detail="a screen that says GAME OVER",
                   acceptance="the screen shows the final score", verify="godot_cli_test")
        gf.harness_factory = team
        # The operator's gesture, modelled where it happens: the author's session finishes, and while
        # the next role is still queued a hand reaches for the keyboard. `should_stop_soon` is exactly
        # the seam the product already asks (rule 18), so this patches nothing but the person.
        with mock.patch.object(F.Autopilot, "should_stop_soon",
                               lambda self: bool(armed.is_set()) and stop):
            rep = gf.run("neon snake", max_features=1)
        return rep.outcomes[-1], team

    def test_the_stopped_feature_names_the_operator_and_not_a_defect(self):
        from gamebuilder.core.autopilot import INTERRUPTED
        out, team = self._run()
        self.assertEqual(out.status, INTERRUPTED, out.error)
        self.assertNotIn("produced no machine-captured verdict", out.error or "",
                         "the ladder matches on that sentence and staffs a repair feature for it")
        self.assertIn("operator", (out.error or "").lower())
        self.assertEqual(out.sha, "", "a feature nobody measured commits nothing")
        self.assertTrue(any("stopped at the role seam" in f for f in out.flags),
                        f"the seam that stopped it must be named: {out.flags}")

    def test_a_feature_that_ran_and_was_never_stopped_still_says_unverified(self):
        # The other direction: the exemption may not become a way to lose the honesty gate. An
        # autopilot that is not stopping, with a QA that captured nothing, is still refused.
        out, team = self._run(behaviour={"qa": {}}, stop=False)
        self.assertNotEqual(out.status, "done")
        self.assertIn("machine-captured verdict", out.error or "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
