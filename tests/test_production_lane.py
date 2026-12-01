"""The design-from-scratch lane: it may refuse, it may be reused, it may never be believed as a mood.

Written against the habits this project has already paid for: an unmeasurable target must come back
as a named refusal (`core/art_direction.py`), a missing measurement is a breach and not a zero
(`core/quality.py`), prose where JSON was asked for is *no answer* and not an approval
(`core/acceptance.py`), and a generated document must not be able to drift from the file it renders
(`docs/ART_BIBLE.md`).
"""

from __future__ import annotations

import inspect
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gamebuilder.core import production as pr  # noqa: E402
from gamebuilder.llm.client import LLMClient            # noqa: E402  (the signature is the contract)


_REAL_COMPLETE = inspect.signature(LLMClient.complete)


class StubClient:
    """An endpoint with a fixed answer and a counter — the counter is what proves reuse.

    It is a contract, not a convenience. `complete` takes `**kw` only so it can *forward* them, and
    every call is first bound against the real `LLMClient.complete`'s own signature: a stub that
    swallows an argument the real client never had is how the design phase asked for `model=` for
    the entire life of this feature, died with a TypeError in every real run, and still reported
    green here. See `ClientCallSignatureDriftTests` in tests/test_core.py for the same net cast
    over the shipped source rather than the test doubles.
    """

    def __init__(self, text: str = "", *, model: str = "stub-resident",
                 usage: dict | None = None) -> None:
        self.text = text
        self.calls = 0
        self.seen_prompt = ""
        self.seen_kwargs: dict = {}
        self.model = model
        self.usage = usage

    def complete(self, prompt, **kw):                     # noqa: ANN001, D102
        try:
            _REAL_COMPLETE.bind(self, prompt, **kw)
        except TypeError as exc:
            raise AssertionError(
                f"the design lane calls the client in a way the client does not accept: {exc}"
            ) from exc
        self.calls += 1
        self.seen_prompt = prompt
        self.seen_kwargs = dict(kw)
        return type("R", (), {"text": self.text, "model": self.model,
                              "usage": self.usage})()


def good_raw(**over) -> dict:
    raw = json.loads(json.dumps(pr.defaults("a neon snake that eats light")))
    raw.update(over)
    return raw


class ValidateTests(unittest.TestCase):
    def test_a_sound_design_is_accepted_and_measured(self):
        plan = pr.validate(good_raw(), description="a neon snake that eats light",
                           allowed_licences=["cc0"])
        self.assertEqual(plan.source, "model")
        self.assertGreaterEqual(len(plan.milestones), 1)
        self.assertTrue(plan.fingerprint())
        self.assertNotEqual(plan.fingerprint(), "0000000000000000")

    def _refused(self, raw: dict, needle: str, **kw) -> str:
        with self.assertRaises(pr.PlanError) as cm:
            pr.validate(raw, description="x", **kw)
        msg = f"{cm.exception.kind}: {cm.exception}"
        self.assertIn(needle, msg, f"refusal must name the field, got: {msg}")
        self.assertEqual(cm.exception.kind, "plan-invalid")
        return str(cm.exception)

    def test_a_look_that_names_nothing_checkable_is_refused_not_softened(self):
        # "Make it AAA" is the exact sentence this lane exists to refuse, and the frame reviewer
        # cannot fail a mood — so the plan must die here, not four features later.
        self._refused(good_raw(look="cinematic,AAA,dramatic"), "look")

    def test_a_palette_of_words_is_refused(self):
        self._refused(good_raw(palette=["midnight", "neon", "teal"]), "palette")

    def test_an_absent_budget_is_refused_rather_than_read_as_zero(self):
        raw = good_raw()
        raw["perf"]["fps"] = 0
        self._refused(raw, "perf.fps")

    def test_a_photogrammetry_plan_is_refused_because_this_node_cannot_do_it(self):
        raw = good_raw()
        raw["assets"]["generate"] = ["mesh", "photogrammetry"]
        self._refused(raw, "assets.generate")

    def test_borrowing_without_a_licence_is_refused(self):
        raw = good_raw()
        raw["assets"]["borrow"] = ["environment"]
        raw["assets"]["licences"] = []
        self._refused(raw, "assets.licences")

    def test_a_licence_off_the_allowlist_is_refused_by_name(self):
        raw = good_raw()
        raw["assets"]["borrow"] = ["environment"]
        raw["assets"]["licences"] = ["cc-by-nc-4.0"]
        self._refused(raw, "cc-by-nc-4.0", allowed_licences=["cc0", "cc-by-4.0"])

    def test_no_input_actions_means_the_player_can_do_nothing_the_engine_can_name(self):
        raw = good_raw()
        raw["tech"]["input_actions"] = []
        self._refused(raw, "tech.input_actions")

    def test_an_unmappable_action_name_is_refused(self):
        raw = good_raw()
        raw["tech"]["input_actions"] = ["Move Left!"]
        self._refused(raw, "is not a Godot action name")

    def test_a_milestone_with_nothing_agreed_is_refused(self):
        raw = good_raw()
        raw["milestones"][0]["acceptance"] = []
        self._refused(raw, "acceptance")

    def test_a_milestone_with_no_oracle_is_refused(self):
        raw = good_raw()
        raw["milestones"][0]["verify"] = "  "
        self._refused(raw, "verify")

    def test_a_garbage_answer_is_refused_as_a_whole(self):
        with self.assertRaises(pr.PlanError):
            pr.validate(["not", "an", "object"])           # type: ignore[arg-type]

    def test_american_wire_keys_still_work_so_a_model_can_spelling_drift(self):
        raw = good_raw()
        raw["assets"]["licenses"] = ["cc0"]
        del raw["assets"]["licences"]
        plan = pr.validate(raw, allowed_licences=["cc0"])
        self.assertEqual(plan.assets.licences, ["cc0"])


class AskTests(unittest.TestCase):
    def test_the_design_actually_reaches_the_model(self):
        """The one test that would have failed for the life of this feature: a plan whose `source`
        is "model" is only real if the completion call itself is legal."""
        client = StubClient(json.dumps(good_raw()), usage={"prompt_tokens": 1800,
                                                           "completion_tokens": 420})
        plan, problems = pr.ask(client, description="a neon snake")
        self.assertEqual(problems, [])
        self.assertIsNotNone(plan)
        self.assertEqual(plan.source, "model")
        self.assertEqual(client.calls, 1)
        self.assertEqual(client.seen_kwargs.get("model", "<<absent>>"), "<<absent>>",
                         "the design lane is naming a model the client cannot be asked to choose")

    def test_the_call_matches_the_real_clients_own_signature(self):
        """Drift, caught against `inspect.signature` rather than against somebody's memory."""
        with self.assertRaises(AssertionError):
            StubClient("{}").complete("p", model="anything")     # the fake is strict, by design

    def test_the_strict_json_contract_survives_the_call(self):
        client = StubClient("{}")
        pr.ask(client, description="a neon snake")
        fmt = client.seen_kwargs.get("extra", {}).get("response_format", {})
        self.assertEqual(fmt.get("type"), "json_schema")
        self.assertTrue(fmt.get("json_schema", {}).get("strict"),
                        "a design asked for as prose is a design nobody can gate on")

    def test_the_model_that_answered_is_recorded_by_name(self):
        client = StubClient(json.dumps(good_raw()), model="qwen3.8-flash-next")
        plan, _ = pr.ask(client, description="a neon snake")
        self.assertEqual((plan.cost or {}).get("model"), "qwen3.8-flash-next")

    def test_prose_is_no_answer_at_all_and_never_a_half_plan(self):
        client = StubClient("I'd say a moody neon affair with cinematic lighting.")
        plan, problems = pr.ask(client, description="a neon snake")
        self.assertIsNone(plan, "prose became a plan — the fail-open this lane replaced")
        self.assertTrue(problems and "prose" in problems[0])

    def test_a_dead_endpoint_is_reported_not_defaulted_inside_the_ask(self):
        class Boom(StubClient):
            def complete(self, prompt, **kw):
                raise TimeoutError("connection refused")

        plan, problems = pr.ask(Boom(), description="a neon snake")
        self.assertIsNone(plan)
        self.assertIn("connection refused", problems[0])

    def test_no_client_is_no_answer(self):
        plan, problems = pr.ask(None, description="a neon snake")
        self.assertIsNone(plan)
        self.assertTrue(problems)

    def test_a_valid_json_answer_becomes_the_plan(self):
        client = StubClient(json.dumps(good_raw()))
        plan, problems = pr.ask(client, description="a neon snake", allowed_licences=["cc0"])
        self.assertEqual(problems, [])
        self.assertIsNotNone(plan)
        self.assertEqual(plan.source, "model")
        self.assertEqual(client.calls, 1)

    def test_a_fenced_json_answer_is_still_read(self):
        client = StubClient("here you go:\n```json\n" + json.dumps(good_raw()) + "\n```\n")
        plan, _ = pr.ask(client, description="a neon snake")
        self.assertIsNotNone(plan)

    def test_an_unenforceable_json_answer_is_refused_and_says_why(self):
        client = StubClient(json.dumps(good_raw(look="vibes")))
        plan, problems = pr.ask(client, description="a neon snake")
        self.assertIsNone(plan)
        self.assertIn("look", problems[0])

    def test_the_prompt_asks_for_the_these_gates_can_measure(self):
        # A prompt that never mentions the instruments produces designs that fail them every time.
        client = StubClient(json.dumps(good_raw()))
        pr.ask(client, description="a neon snake")
        p = client.seen_prompt.lower()
        for needle in ("acceptance", "licence", "input_actions", "playtest"):
            self.assertIn(needle, p, f"the design brief never asked about {needle}")


class DesignTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name)

    def test_the_first_session_designs_once_and_writes_both_planes(self):
        client = StubClient(json.dumps(good_raw()))
        plan = pr.design(self.ws, "a neon snake that eats light", client=client,
                         allowed_licences=["cc0"])
        self.assertEqual(client.calls, 1)
        self.assertTrue((self.ws / pr.PATH).is_file())
        self.assertTrue((self.ws / pr.DOC).is_file())
        self.assertEqual(plan.title, good_raw()["title"])
        self.assertEqual(plan.description, "a neon snake that eats light")

    def test_a_resumed_session_reuses_the_design_rather_than_redesigning_the_game(self):
        # "From scratch each time" means each *session*. Re-designing on every process launch would
        # move the look target under the features already built and invalidate every review of them.
        client = StubClient(json.dumps(good_raw()))
        first = pr.design(self.ws, "a neon snake", client=client)
        again = pr.design(self.ws, "a neon snake", client=client)
        self.assertEqual(client.calls, 1, "a resumed session re-spent a completion designing")
        self.assertEqual(first.fingerprint(), again.fingerprint())

    def test_new_forces_a_fresh_design(self):
        client = StubClient(json.dumps(good_raw()))
        pr.design(self.ws, "a neon snake", client=client)
        pr.design(self.ws, "a neon snake", client=client, force=True)
        self.assertEqual(client.calls, 2)

    def test_no_endpoint_still_leaves_an_enforceable_plan_and_says_it_was_refused(self):
        plan = pr.design(self.ws, "a neon snake that eats light", client=None)
        self.assertEqual(plan.source, "default")
        self.assertTrue(plan.problems, "the fallback must admit it is the fallback")
        # …and the fallback is not a loophole: it still validates against the same rules.
        pr.validate(pr.defaults("a neon snake that eats light"), allowed_licences=[])

    def test_a_corrupt_plan_is_absent_never_a_lie(self):
        (self.ws / pr.PATH).parent.mkdir(parents=True, exist_ok=True)
        (self.ws / pr.PATH).write_text("{not json", encoding="utf-8")
        self.assertIsNone(pr.PlanStore(self.ws).load())
        client = StubClient(json.dumps(good_raw()))
        plan = pr.design(self.ws, "a neon snake", client=client)
        self.assertEqual(plan.source, "model")

    def test_a_plan_that_no_longer_validates_is_not_kept_as_the_truth(self):
        # An artefact an older build wrote, whose budget is now unreadable, must not go on holding
        # the loop to a number nobody can enforce.
        raw = good_raw()
        raw["perf"]["fps"] = 60
        (self.ws / pr.PATH).parent.mkdir(parents=True, exist_ok=True)
        broken = json.loads(json.dumps(raw))
        del broken["perf"]
        (self.ws / pr.PATH).write_text(json.dumps(broken), encoding="utf-8")
        self.assertIsNone(pr.PlanStore(self.ws).load())

    def test_a_different_sentence_keeps_the_sessions_own_design_and_says_so(self):
        client = StubClient(json.dumps(good_raw()))
        pr.design(self.ws, "a neon snake", client=client)
        kept = pr.design(self.ws, "a farming sim", client=client)
        self.assertEqual(client.calls, 1, "the session's design was replaced under its own features")
        self.assertTrue(any("differs" in p for p in kept.problems))

    def test_a_stamped_fingerprint_moves_when_the_look_moves(self):
        client = StubClient(json.dumps(good_raw()))
        plan = pr.design(self.ws, "a neon snake", client=client)
        before = plan.fingerprint()
        plan.palette = ["#111111", "#222222", "#333333"]
        self.assertNotEqual(before, plan.fingerprint(),
                            "changing the palette must invalidate every review of it")


class DocumentTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name)

    def test_the_doc_is_generated_from_the_data_and_says_who_owns_it(self):
        plan = pr.design(self.ws, "a neon snake", client=StubClient(json.dumps(good_raw())))
        doc = (self.ws / pr.DOC).read_text(encoding="utf-8")
        self.assertIn(plan.fingerprint(), doc, "the human doc must name the machine truth")
        self.assertIn("Do not edit this file", doc)
        self.assertIn(plan.milestones[0].name, doc)
        self.assertIn(plan.tech.input_actions[0], doc)

    def test_a_refusal_at_design_time_is_written_down_not_hidden(self):
        plan = pr.design(self.ws, "a neon snake", client=StubClient("prose, not json"))
        doc = (self.ws / pr.DOC).read_text(encoding="utf-8")
        self.assertIn("Refused at design time", doc)
        self.assertIn("prose", doc)

    def test_re_rendering_follows_the_data(self):
        plan = pr.design(self.ws, "a neon snake", client=StubClient(json.dumps(good_raw())))
        store = pr.PlanStore(self.ws)
        plan.tech.input_actions = ["dash"]
        store.write_doc(plan)
        doc = (self.ws / pr.DOC).read_text(encoding="utf-8")
        self.assertIn("dash", doc)


if __name__ == "__main__":
    unittest.main()


class BriefWiringTests(unittest.TestCase):
    """The design reaches five roles as *data* — once, in the shared brief, scrubbed like any quote.

    This is the whole point of the lane: an engineer who never saw the look target ships grey boxes,
    and an engineer who saw it as an *instruction* would treat it as a licence to widen its own
    toolkit. Both directions are asserted here.
    """

    def setUp(self) -> None:
        import tempfile
        from gamebuilder.config import load_config
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name)
        self.cfg = load_config(workspace=self.ws)
        self.cfg.ensure_dirs()

    def _feature(self):
        class F:
            id = "playable-core"
            title = "playable core: the player moves the subject"
            detail = "move, score, restart"
            criteria = ["pressing the mapped actions moves the subject on screen"]
            verify = "godot_cli_test"
            def to_dict(self):
                return {"id": self.id, "title": self.title}
        return F()

    def _pack(self, role: str = "", allow=None):
        from gamebuilder.core.blackboard import Blackboard
        pack = Blackboard(self.cfg, self.ws).pack(self._feature())
        return pack.render(role=role, allow=allow)

    def test_the_plan_arrives_in_the_brief_the_roles_are_given(self):
        pr.design(self.ws, "a neon snake", client=StubClient(json.dumps(good_raw())))
        text = self._pack()
        self.assertIn("the design every role in this session is building to", text)
        self.assertIn("180,000 triangles", text)
        self.assertIn("move_left", text)
        self.assertIn("playable core", text)
        self.assertNotIn("nobody designed", text)

    def test_no_design_is_a_named_absence_and_not_a_quiet_blank(self):
        # "There is no plan" and "the plan is empty" must not render the same: the first tells the
        # role to say so rather than invent a look, the second reads like nothing was agreed.
        text = self._pack()
        self.assertIn("production plan", text)
        self.assertIn("MISSING", text)

    def test_a_tool_named_in_the_plan_is_scrubbed_for_a_role_that_does_not_hold_it(self):
        # Plan prose is somebody's text. It may not hand a QA session an option it was denied —
        # the same rule `prompts.scrub` holds for library listings and lessons.
        pr.design(self.ws, "a neon snake", client=StubClient(json.dumps(good_raw())))
        raw = json.loads((self.ws / pr.PATH).read_text(encoding="utf-8"))
        raw["tech"]["systems"] = ["score machine wired to git_milestone"]
        (self.ws / pr.PATH).write_text(json.dumps(raw), encoding="utf-8")
        qa_holds = [t for t in ["fs_read", "godot_cli_test"] ]
        text = self._pack(role="qa", allow=qa_holds)
        self.assertIn("score machine wired to", text)
        self.assertNotIn("git_milestone", text,
                        "a plan's prose put a tool in front of a role that does not hold it")

    def test_the_brief_fences_the_plan_as_data_that_grants_nothing(self):
        pr.design(self.ws, "a neon snake", client=StubClient(json.dumps(good_raw())))
        text = self._pack()
        self.assertIn("grants no tools and no permissions", text)

    def test_a_redesign_moves_the_cached_brief(self):
        from gamebuilder.core.blackboard import Blackboard
        pr.design(self.ws, "a neon snake", client=StubClient(json.dumps(good_raw())))
        bb = Blackboard(self.cfg, self.ws)
        first = bb.pack(self._feature()).render()
        self.assertIn("180,000 triangles", first)
        pr.design(self.ws, "a neon snake", client=StubClient(json.dumps(
            good_raw(perf={"fps": 30, "frame_ms_p95": 33.3, "draw_calls": 90, "triangles": 40000}))),
            force=True)
        second = bb.pack(self._feature()).render()
        self.assertIn("40,000 triangles", second,
                       "the roles were still being briefed under the retired budget")
