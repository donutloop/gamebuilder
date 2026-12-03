"""One role's toolkit, and nothing else's — the capability boundary as a data structure.

Why this file exists: the factory's roles were *told* what they could not do and then handed the
whole tool table anyway. The system prompt advertised every registered tool under "the only
capabilities you have"; the shared rules ordered every role to run the verify pass, the test lane
and `git_milestone` (which no role may call — none may commit at all); and the reviewer's own brief
told it to call `godot_cli_inspect`, which it did not have. So a feature paid turns — and the
operator read lines like `✗ ⚙ godot_cli_audit 0.0s [role-scope]` — for calls that could only ever
be refusals, and the boundary that makes a team a team was a paragraph of manners.

What is asserted here, in the order it hurts:

1. **A scope shows the model only its own schemas** — what goes on the wire, in `names()` and in
   `by_category()`;
2. **and only its own *names***: rules a role cannot obey are dropped from its briefing, and a
   withheld tool's name is scrubbed even out of another tool's own description;
3. **an out-of-scope call never reaches a handler** — the registry's call log stays empty, and no
   approval/evidence policy is consulted for a tool the role does not have;
4. **a refusal offers only routes the role actually has** — telling a role without `roadmap_skip`
   to `roadmap_skip` sends a refusal into a second refusal;
5. **briefs and toolkits cannot drift apart**: every id a role's prose names is either granted or
   deliberately denied, and every id in `allow`/`deny` is a real registered tool;
6. **an unscoped agent is untouched** — the shell and the single-session autopilot still get the
   whole team briefing, byte for byte.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.config import load_config                                    # noqa: E402
from gamebuilder.core.agent import Agent                                      # noqa: E402
from gamebuilder.core.factory import ROLES, named_in                          # noqa: E402
from gamebuilder.core.prompts import named_tools, volatile_context            # noqa: E402
from gamebuilder.core.session import Session                                  # noqa: E402
from gamebuilder.safety.guard import Guard, Tier                              # noqa: E402
from gamebuilder.tools import (adr, art, arch, blender_cli, docs, fs, git_manager,      # noqa: E402
                               godot_cli, library, roadmap, shell, vision)
from gamebuilder.tools.base import ToolRegistry                                # noqa: E402

from .test_cli_lane import StreamingClient                                     # noqa: E402


class _Lane:
    """A stand-in engine lane. `specs()` only needs attribute *names* to build schemas, so the
    whole shipped tool table can be assembled offline, with no engine and no endpoint."""

    def __getattr__(self, item):                                               # noqa: ANN001
        return _Lane()

    def __call__(self, *a, **kw):
        return None

    def __bool__(self):
        return True


def universe() -> ToolRegistry:
    """Every tool the shipped lanes declare, whether or not this box can run them.

    The registry a role is scoped against must be the *whole* table for these assertions to mean
    anything: scoping against three tools proves nothing about the sixty that leaked.
    """
    reg = ToolRegistry()
    reg.extend(fs.specs(_Lane()))
    reg.extend(docs.specs(_Lane(), _Lane()))
    reg.extend(shell.specs(_Lane()))
    reg.extend(git_manager.specs(_Lane()))            # `_Lane().cfg.safety.allow_push` is truthy
    reg.extend(roadmap.specs(_Lane()))
    reg.extend(godot_cli.specs(_Lane()))
    reg.extend(blender_cli.specs(_Lane()))
    reg.extend(vision.specs(_Lane()))
    reg.extend(art.specs(_Lane()))
    reg.extend(arch.specs(_Lane()))
    reg.extend(adr.specs(_Lane()))
    reg.extend(library.specs(_Lane()))
    return reg


class _Caps:
    def __init__(self, have=("godot", "blender")):
        self._have = set(have)

    def have(self, name):
        return name in self._have

    def get(self, name):
        return type("I", (), {"version": "4.7.2", "present": True})()


def _agent(allow=None, role="", registry=None):
    """A real `Agent` over the shipped tool table with fakes for everything that talks to a box."""
    tmp = Path(tempfile.mkdtemp(prefix="gb-scope-"))
    reg = registry if registry is not None else universe()
    a = Agent(load_config(workspace=tmp), client=StreamingClient([{"text": "done"}]),
              registry=reg, caps=_Caps(), jail=None, guard=Guard(), watchdog=None, journal=None,
              session=Session(tmp / "s.jsonl"), estimator=None,
              ctx=type("Ctx", (), {"record_tool_result": lambda *a, **k: None,
                                   "should_compact": lambda *a, **k: False})(),
              breaker=type("B", (), {"budget_check": lambda *a, **k: None,
                                     "turns": 0, "strategy": "",
                                     "observe": lambda *a, **k:
                                     type("H", (), {"halted": False, "reason": "",
                                                     "fingerprint": "", "tool": "",
                                                     "detail": ""})()})())
    a.role_name = role
    if allow is not None:
        a.allow_only = list(allow)
    a.prepare("a feature nobody has written yet")
    return a


# ------------------------------------------------------------------ the view --
class ToolScopeViewTests(unittest.TestCase):
    def setUp(self):
        self.reg = universe()

    def test_a_scope_shows_only_its_own_schemas(self):
        only = list(ROLES["qa"].allow)
        scope = self.reg.scope(only, owner="qa")
        names = {s["function"]["name"] for s in scope.schemas()}
        self.assertTrue(names)
        self.assertLessEqual(names, set(only),
                             f"a scoped view advertised {sorted(names - set(only))}")

    def test_names_and_by_category_never_leak_another_role_s_tools(self):
        scope = self.reg.scope(list(ROLES["designer"].allow), owner="designer")
        self.assertLessEqual(set(scope.names()), set(ROLES["designer"].allow))
        flat = {s.name for specs in scope.by_category().values() for s in specs}
        self.assertLessEqual(flat, set(ROLES["designer"].allow))
        # ...and the same table, unscoped, is still the whole team's
        self.assertEqual(set(self.reg.scope(None).names()), set(self.reg.names()))

    def test_an_out_of_scope_call_never_reaches_a_handler(self):
        # An invented name gets the same answer as a real one it was not given: the model is not
        # told which tools exist, so it learns nothing about what to ask for next.
        scope = self.reg.scope(list(ROLES["qa"].allow), owner="qa")
        for name in ("fs_write", "godot_cli_telepathy"):
            res = scope.call(name, {"path": "scripts/player.gd", "content": "x"})
            self.assertFalse(res.ok)
            self.assertEqual(res.kind, "role-scope")
            self.assertIn("qa role", res.error)
        self.assertEqual(self.reg.calls, [],
                         "the refusal happened at the view; no handler was entered")

    def test_an_unwired_tool_from_a_role_s_own_list_reports_its_own_menu(self):
        # The common real case: a tool is in QA's toolkit and its lane is not wired on this box.
        # "unknown tool" must list what *this* role may call, not the team's.
        reg = universe()
        reg.unregister("godot_cli_test")
        scope = reg.scope(list(ROLES["qa"].allow), owner="qa")
        res = scope.call("godot_cli_test", {})
        self.assertEqual(res.kind, "unknown-tool")
        self.assertIn("godot_cli_validate", res.error)
        self.assertNotIn("fs_write", res.error)

    def test_an_unwired_tool_is_not_held_for_approval_it_cannot_satisfy(self):
        # A name in the allow-list that no lane declares has no tier, and a RISK default would ask
        # an operator who is not there to approve a tool that does not exist.
        a = _agent(list(ROLES["qa"].allow), "qa", registry=self._table_without("godot_cli_test"))
        res = a.execute_tool("godot_cli_test", {})
        self.assertEqual(res.kind, "unknown-tool")
        self.assertNotIn("approval", res.error)

    @staticmethod
    def _table_without(*names):
        reg = universe()
        for n in names:
            reg.unregister(n)
        return reg

    def test_a_name_that_belongs_to_another_role_is_refused_not_listed(self):
        scope = self.reg.scope(list(ROLES["reviewer"].allow), owner="reviewer")
        res = scope.call("fs_write", {"path": "a", "content": "b"})
        self.assertEqual(res.kind, "role-scope")
        self.assertIn("reviewer role", res.error)

    def test_a_refusal_hint_offers_only_routes_the_role_actually_has(self):
        designer = self.reg.scope(list(ROLES["designer"].allow), owner="designer")
        self.assertIn("roadmap_add", designer.refusal("fs_write").hint)
        self.assertNotIn("roadmap_skip", designer.refusal("fs_write").hint)
        reviewer = self.reg.scope(list(ROLES["reviewer"].allow), owner="reviewer")
        # the reviewer holds neither: a hint telling it to skip the feature is a second refusal
        self.assertNotIn("roadmap_skip", reviewer.refusal("fs_write").hint)
        self.assertIn("final message", reviewer.refusal("fs_write").hint)


# ------------------------------------------------------------------- the agent --
class AgentScopeTests(unittest.TestCase):
    def test_the_wire_carries_only_the_role_s_schemas(self):
        client = StreamingClient([{"text": "done"}])
        a = _agent(list(ROLES["qa"].allow), "qa")
        a.client = client
        a.run("judge this feature")
        self.assertTrue(client.calls, "the model was never asked at all")
        sent = {s["function"]["name"] for s in client.calls[0]["tools"]}
        self.assertLessEqual(sent, set(ROLES["qa"].allow),
                             f"QA was handed {sorted(sent - set(ROLES['qa'].allow))} on the wire")
        self.assertIn("godot_cli_test", sent)

    def test_reaching_over_is_refused_before_any_policy_runs(self):
        # `git_rollback` is Tier.RISK and never auto-approved: if the answer is `role-scope` rather
        # than `needs-approval`, the boundary was decided by capability and nothing else was consulted.
        reg = universe()
        a = _agent(list(ROLES["engineer"].allow), "engineer", registry=reg)
        res = a.execute_tool("git_rollback", {"sha": "deadbeef"})
        self.assertEqual(res.kind, "role-scope")
        self.assertEqual(reg.calls, [])
        self.assertEqual(a.scope_refusals, ["git_rollback"])
        self.assertEqual(a.stats["refusals"], 1)

    def test_a_repeated_over_reach_is_counted_once_and_refused_every_time(self):
        a = _agent(list(ROLES["designer"].allow), "designer")
        for _ in range(3):
            self.assertEqual(a.execute_tool("fs_edit", {}).kind, "role-scope")
        self.assertEqual(a.scope_refusals, ["fs_edit"])
        self.assertEqual(a.stats["refusals"], 3)

    def test_the_prompt_is_repainted_when_the_scope_arrives_after_prep(self):
        # Harness.build() prepares every agent unscoped; the factory then hands it a role. The map
        # on the wall has to change with the door.
        a = _agent(None, "")
        a.prepare("brief")
        self.assertIn("git_milestone", a.system_prompt)
        a.role_name = "reviewer"
        a.allow_only = list(ROLES["reviewer"].allow)
        self.assertIn("Your tools as **reviewer**", a.system_prompt)
        self.assertNotIn("git_milestone", a.system_prompt)
        self.assertNotIn("fs_write", a.system_prompt)
        self.assertIn("godot_cli_inspect", a.system_prompt)

    def test_an_agent_born_on_a_scope_is_scoped(self):
        scope = universe().scope(list(ROLES["artist"].allow), owner="artist")
        a = _agent(None, "", registry=scope)
        self.assertEqual(sorted(a.tools.only), sorted(ROLES["artist"].allow))
        self.assertEqual(a.role_name, "")            # named by the factory, not guessed here
        a.role_name = "artist"
        self.assertIn("blender_cli_generate_many", a.system_prompt)
        self.assertNotIn("godot_cli_validate", a.system_prompt)

    def test_an_unscoped_agent_keeps_the_whole_team_briefing(self):
        a = _agent(None, "")
        self.assertIn("git_milestone", a.system_prompt)
        self.assertIn("godot_cli_test", a.system_prompt)
        self.assertIn("when you commit",
                      volatile_context(a.cfg, a.caps, None, a.tools, a.session))


# ------------------------------------------------- prose may not outrun scope --
class BriefHonestyTests(unittest.TestCase):
    """The refusal is the last line of defence, not the plan: the briefing must never ask for it."""

    @classmethod
    def setUpClass(cls):
        cls.universe = set(universe().names(include_hidden=True))

    def test_every_toolkit_name_is_a_real_tool(self):
        for name, role in ROLES.items():
            self.assertEqual(sorted(set(role.allow) - self.universe), [],
                             f"{name} holds tool ids that no lane declares")
            self.assertEqual(sorted(set(role.deny) - self.universe), [],
                             f"{name} denies tool ids that no lane declares")

    def test_a_denied_tool_is_denied_not_misremembered(self):
        for name, role in ROLES.items():
            clash = sorted(set(role.allow) & set(role.deny))
            self.assertEqual(clash, [], f"{name} both holds and denies {clash}")

    def test_a_brief_may_name_a_missing_tool_only_if_it_declares_the_withholding(self):
        for name, role in ROLES.items():
            declared = set(role.allow) | set(role.deny)
            stray = sorted(t for t in named_in(role.brief) if t not in declared)
            self.assertEqual(stray, [],
                             f"the {name} brief orders {stray}, which the role does not have and "
                             f"the role definition does not declare withheld")

    def test_the_reviewer_can_read_what_its_brief_asks_it_to_read(self):
        # The bug this file was written for: the reviewer's brief named `godot_cli_inspect`, the
        # toolkit did not contain it, and every feature paid for the refusal.
        brief = ROLES["reviewer"].brief
        for tool in named_in(brief):
            self.assertIn(tool, ROLES["reviewer"].allow)
        self.assertIn("godot_cli_inspect", ROLES["reviewer"].allow)
        self.assertIn("godot_cli_audit", ROLES["reviewer"].allow)

    def test_no_role_s_prompt_names_a_tool_it_cannot_call(self):
        reg = universe()
        for name, role in ROLES.items():
            a = _agent(role.allow, name, registry=universe())
            a.role_name = name
            a.allow_only = list(role.allow)
            named = set(named_tools(a.system_prompt, a.tools))
            self.assertLessEqual(named, set(role.allow),
                                 f"the {name} prompt advertises {sorted(named - set(role.allow))}")
            self.assertEqual(a.tools.only, list(role.allow))
            self.assertTrue(reg.get("git_commit"), "sanity: the table really is the whole team's")

    def test_a_role_that_may_not_commit_is_never_told_to(self):
        for name, role in ROLES.items():
            if "git_milestone" in role.allow or "git_commit" in role.allow:
                continue
            a = _agent(role.allow, name)
            note = volatile_context(a.cfg, a.caps, None, a.tools, a.session)
            self.assertNotIn("when you commit", note)
            self.assertIn("the loop, not you, commits", note)

    def test_a_verify_line_is_a_pass_the_role_can_actually_run(self):
        from gamebuilder.core.factory import GameFactory
        from gamebuilder.core.roadmap import Feature
        feat = Feature(id="f1", title="player can jump", detail="d", acceptance="a",
                       verify="godot_cli_validate + godot_cli_test")
        for name, role in ROLES.items():
            brief = GameFactory._role_brief(None, role, feat, "a roguelike about typing")
            named = named_in(brief.splitlines()[4])         # the "Verify with:" line
            self.assertTrue(named or "the role that owns the engine passes" in brief,
                            f"{name}: an unrunnable verify instruction reached the brief")
            for tool in named:
                self.assertIn(tool, role.allow, f"{name} was told to run {tool}")


class AuthorSelfTestScopeTests(unittest.TestCase):
    """The implementer may **run** the suite; only QA's capture may **certify** the feature.

    Why this is a boundary test and not a line in a config: the tests are `tests/test_*.gd` files
    the engineer *authors* with `fs_write`, so withholding `godot_cli_test` meant a brand-new test
    file was executed for the first time in QA's session. A typo in a *test* — the exact class of bug
    AGENTS.md's Godot gotchas is full of — arrived as a *gameplay* failure and cost a whole rework
    round (engineer + QA + reviewer: three sessions, three engine passes, three completions). Handing
    the lane to the author is only safe while both halves below hold; each is the way a naive grant
    would reopen the hole AGENTS.md rule 5 closes.
    """

    def setUp(self):
        self.reg = universe()

    def test_the_implementer_holds_the_lane_for_the_tests_it_writes(self):
        self.assertIn("godot_cli_test", ROLES["engineer"].allow,
                      "an author that cannot run the tests it wrote ships them blind")
        self.assertIn("godot_cli_test", ROLES["engineer"].brief,
                      "the toolkit grants it, so the brief must order it — otherwise the role "
                      "still does not know it may check its own work")
        scope = self.reg.scope(list(ROLES["engineer"].allow), owner="engineer")
        self.assertIn("godot_cli_test", scope.names())
        self.assertIsNone(scope.problem("godot_cli_test"))

    def test_running_the_lane_is_a_dispatch_not_a_verdict(self):
        # The grant is real: the call reaches the handler, and the ledger of the run records it. A
        # scope that merely *listed* the tool would satisfy the test above and change nothing.
        reg = universe()
        scope = reg.scope(list(ROLES["engineer"].allow), owner="engineer")
        res = scope.call("godot_cli_test", {})
        self.assertTrue(res.ok)
        self.assertEqual([c["tool"] for c in reg.calls], ["godot_cli_test"],
                         "the engineer's call went through the shared registry, as every pass must")

    def test_running_the_suite_did_not_make_the_engineer_the_verifier(self):
        allow = set(ROLES["engineer"].allow)
        for forbidden in ("git_commit", "git_milestone", "git_push", "git_rollback",
                          # a self-captured, self-reviewed frame is the real self-certification
                          # hole; the test lane is not, so the screenshot half stays shut.
                          "godot_cli_screenshot", "vision_inspect"):
            self.assertNotIn(forbidden, allow, f"{forbidden} reached the implementer's toolkit")
        for held in ("godot_cli_screenshot", "vision_inspect"):
            self.assertIn(held, ROLES["qa"].allow,
                          f"{held} belongs to QA — moving it to the author is the laundering this "
                          "feature must not smuggle in behind the test lane")

    def test_a_role_that_never_touched_the_code_still_cannot_run_it_as_its_own_check(self):
        # The grant is to the *author*, because the author can fix what the lane reports. The
        # designer has no write tools, so a red suite in its session would be a second refusal.
        for name in ("designer", "reviewer"):
            scope = self.reg.scope(list(ROLES[name].allow), owner=name)
            res = scope.call("godot_cli_test", {})
            self.assertFalse(res.ok)
            self.assertEqual(res.kind, "role-scope")
        self.assertEqual(self.reg.calls, [],
                         "a refusal at the view must never enter another role's handler")


class PromptCacheShapeTests(unittest.TestCase):
    """The fixed prefix is the cached prefix, so its shape is a performance contract.

    On this box a feature costs ~49 model turns (measured: `Workspace/snake/.gamebuilder/run_metrics
    .jsonl`), and every one of them re-sends the role's system prompt plus its tool schemas — for the
    engineer that is 16.5 KB of briefing and 18.8 KB of schemas, ~10k tokens per turn, ~500k tokens
    per feature, all of which the resident server can reuse from its prefix cache *only* while those
    bytes are identical. A `{now}`, a pid, a tmp path or an unordered schema dict turns that reuse into
    a full prefill on every turn of every session, and nothing fails when it happens. So it is pinned.
    """

    def _prefix(self, role):
        import hashlib
        import json
        a = _agent(ROLES[role].allow, role, registry=universe())
        return (hashlib.sha256(a.system_prompt.encode("utf-8")).hexdigest(),
                hashlib.sha256(json.dumps(a.tools.schemas(), sort_keys=True,
                                          ensure_ascii=False).encode("utf-8")).hexdigest(),
                a.system_prompt)

    def test_the_same_role_s_prefix_is_byte_identical_across_sessions(self):
        for role in ROLES:
            one = self._prefix(role)
            two = self._prefix(role)                       # a fresh Agent in a fresh workspace
            self.assertEqual(one[0], two[0], f"{role}: the system prompt moved between sessions")
            self.assertEqual(one[1], two[1], f"{role}: the schemas on the wire moved between sessions")

    def test_the_schemas_arrive_in_a_stable_order(self):
        # An unordered tool table is the quiet way to invalidate every cached prefix.
        reg = universe()
        first = [s["function"]["name"] for s in reg.scope(list(ROLES["engineer"].allow)).schemas()]
        again = [s["function"]["name"] for s in universe().scope(
            list(ROLES["engineer"].allow)).schemas()]
        self.assertEqual(first, again)
        self.assertEqual(first, sorted(first))

    def test_the_fixed_prefix_carries_no_clock_no_pid_and_no_scratch_path(self):
        import re
        volatile = re.compile(r"/tmp/|/dev/shm|\bpid\b|\b\d{1,7}\.sock\b"
                              r"|\b\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}\b|gb-(fac|scope|ap)-[0-9a-f]{6,}")
        for role in ROLES:
            prompt = self._prefix(role)[2]
            hit = volatile.search(prompt)
            if hit:
                self.fail(f"{role}: the cached prefix contains {hit.group(0)!r}, so every turn of "
                          "every session now pays a full prefill for it")


class ToolNameVisibilityTests(unittest.TestCase):
    """Every shipped tool must be *visible* to the scrubber, or its name leaks into a role that cannot
    call it — and a name in front of a model is an option in front of a model (rule 2).

    `TOOL_RX` is hand-maintained by design (`scrub_names` runs on prose the registry never saw), so the
    list rots silently unless something measures it against the real table. `arch_amend` and
    `adr_write` were both invisible when this was written: the brief told a QA session it could propose
    an amendment and write a decision, and nothing failed.
    """

    def test_every_shipped_tool_name_is_recognised_as_a_tool_name(self):
        from gamebuilder.core.prompts import named_in, TOOL_PREFIXES
        invisible = [n for n in sorted(universe().names()) if named_in(n) != [n]]
        self.assertEqual(invisible, [],
                         "these tool names are invisible to scrub_names — add their namespace to "
                         f"gamebuilder.core.prompts.TOOL_PREFIXES: {invisible}")
        self.assertTrue(TOOL_PREFIXES, "the scrubber has no namespaces at all")

    def test_a_withheld_lane_is_scrubbed_out_of_the_role_that_cannot_call_it(self):
        from gamebuilder.core.prompts import scrub_names
        prose = ("read `arch_status`, propose with `arch_amend`, write `adr_write`, "
                 "then run `godot_cli_test`")
        scoped = scrub_names(prose, {"godot_cli_test"})
        self.assertNotIn("arch_amend", scoped)
        self.assertNotIn("adr_write", scoped)
        self.assertIn("godot_cli_test", scoped)
        self.assertEqual(scrub_names(prose, None), prose,
                         "allow=None means unscoped — byte for byte, no editorialising")


class RoleShapeTests(unittest.TestCase):
    """A `Role(...)` is built from positional arguments, so a misplaced comma is a type bug.

    Found while wiring the architecture lane: one extra `",` in the middle of QA's brief made the rest
    of the prose the **second positional argument**, which is `needs`. QA therefore "needed" a 900-
    character sentence, the capability probe refused it, and QA was skipped for every feature of every
    run — while the suite stayed green, because nothing read the flag. The types are the check: a role
    is a dataclass, and prose is not a capability.
    """

    def test_every_field_holds_the_type_its_position_implies(self):
        for name, role in ROLES.items():
            with self.subTest(role=name):
                self.assertIsInstance(role.name, str)
                self.assertIsInstance(role.title, str)
                self.assertIsInstance(role.brief, str)
                for group in (role.allow, role.deny, role.needs):
                    self.assertIsInstance(group, tuple, f"{name}: allow/deny/needs are tuples")
                    for item in group:
                        self.assertIsInstance(item, str)
                        self.assertTrue(item and " " not in item and "," not in item,
                                        f"{name}: {item!r} is prose sitting in a tool/capability field")

    def test_every_granted_or_refused_tool_is_one_the_lanes_actually_ship(self):
        names = set(universe().names(include_hidden=True))
        for role, r in ROLES.items():
            for tool in r.allow + r.deny:
                self.assertIn(tool, names, f"{role} grants or refuses {tool!r}, which no lane declares")

    def test_the_brief_is_one_string_and_asks_for_the_placeholders_the_factory_fills(self):
        from string import Formatter

        for name, role in ROLES.items():
            fields = {f for _, f, _, _ in Formatter().parse(role.brief) if f}
            self.assertEqual({"title"}, fields,
                             f"{name}'s brief needs {sorted(fields)}; _run_role fills in `title` only")
            self.assertTrue(len(role.brief) > 100, f"{name}'s brief is not a brief")


if __name__ == "__main__":
    unittest.main(verbosity=2)
