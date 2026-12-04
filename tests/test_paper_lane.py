"""The research-paper lane (`core/paper.py`): the write-up, its citations, and its lack of power.

The obligations this file holds are the paper's own obligations, and each was written against the
failure it prevents:

* a claim with no artefact is reported under Threats, never as a finding;
* absence renders as *unknown*, never as a flattering zero (the token figure, the test tally,
  the whole system model when no contract could be read);
* `docs/RESEARCH.md` equals `paper.render()` byte for byte (the generated-document rule every
  other doc here obeys);
* the lane may speak and record — never gate, veto, staff, or widen (asserted by import scans,
  the `livelock.py` discipline).

Offline by construction: no engine, no GPU seat, no completion, no stub server.
"""
from __future__ import annotations

import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from gamebuilder.core import paper as P


def _plan() -> SimpleNamespace:
    return SimpleNamespace(
        title="Neon Grid Snake", description="a 3d neon snake at 60fps",
        milestones=[{"name": "crawl", "playable_claim": "the snake crawls one cell per tick"},
                    {"name": "eat", "playable_claim": "food respawns only off the body"}],
        invariants=[{"kind": "monotonic", "args": {"subject": "score"}}],
        tech=SimpleNamespace(systems=["move", "food"], scenes=[], data=[], input_actions=["up"]),
    )


def _case(kind: str) -> SimpleNamespace:
    return SimpleNamespace(kind=kind)


def _contract(path: str, owns: list[str], *, forbidden: list[str] | None = None,
              weird_case: bool = False) -> SimpleNamespace:
    kinds = ["happy", "edge", "fault", "race"] + (["spelunking"] if weird_case else [])
    return SimpleNamespace(
        path=path, systems=["move"], api=["setup", "reset"], signals=["changed"],
        owns_state=owns, depends_on=[], forbidden_deps=forbidden or [],
        reports=list(owns), reads=[], cases=[_case(k) for k in kinds],
        verify="godot_cli_test",
    )


def _arch(source: str = "model") -> SimpleNamespace:
    return SimpleNamespace(
        source=source, contracts=[_contract("res://scripts/move.gd", ["score"]),
                                  _contract("res://scripts/food.gd", ["combo"],
                                            forbidden=["res://scripts/move.gd"],
                                            weird_case=True)],
        state_owners={"score": "res://scripts/move.gd", "combo": "res://scripts/food.gd"},
        input_map={"up": "res://scripts/move.gd"}, data_owners={},
        scenes=[SimpleNamespace(path="res://Main.tscn")],
        review=SimpleNamespace(fingerprint="abc123", verdicts=[
            SimpleNamespace(reviewer="coverage", verdict="pass"),
            SimpleNamespace(reviewer="enforceability", verdict="pass")]),
        problems=[],
    )


def _capture(artefact: str = ".gamebuilder/perturb/main-s1.json", seed: int = 1) -> dict:
    return {"artefact": artefact, "seed": seed,
            "verdicts": [
                {"id": "q-held", "kind": "property_effect", "observable": "fall",
                 "state": "held", "predict": "increase",
                 "detail": {"observable_via": "engine"}},
                {"id": "q-quiet", "kind": "input_effect", "observable": "combo",
                 "state": "unevidenced", "detail": {}},
            ]}


class _Ws(unittest.TestCase):
    """A scratch project with the artefacts a mid-run loop would have left behind."""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="gb-paper-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        self.ws = Path(tmp)
        (self.ws / ".gamebuilder").mkdir(parents=True)

    def _write(self, rel: str, text: str) -> None:
        p = self.ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def _midrun(self) -> None:
        """The registers a real feature boundary would have produced."""
        self._write(".gamebuilder/architecture.json", json.dumps({"title": "x"}))
        self._write(".gamebuilder/perturb/main-s1.json", json.dumps({"seed": 1}))
        self._write(".gamebuilder/spec/main.json", json.dumps({"verdicts": []}))
        self._write(".gamebuilder/protocols.jsonl",
                    json.dumps({"ev": "register", "lane": "causal"}) + "\n")
        self._write(".gamebuilder/agenda.jsonl", json.dumps({"ok": True, "kind": "reask-cause"}) + "\n")
        self._write(".gamebuilder/run_metrics.jsonl", "\n".join([
            json.dumps({"ev": "role", "role": "engineer", "tokens": 4000, "engine_passes": 0}),
            json.dumps({"ev": "role", "role": "qa", "tokens": 2000, "engine_passes": 3}),
            json.dumps({"ev": "feature", "feature": "f1", "status": "committed"}),
        ]) + "\n")
        self._write(".gamebuilder/evidence.jsonl", json.dumps({
            "tests": {"total": 3, "passed": 2, "failed": 1}, "exit": 3,
            "perf": {"fps": 58}}) + "\n")


class MarkupTests(_Ws):
    """The paper is a document somebody reads, so its markup and its phrasing are part of the claim.

    Two things the operator saw in `Workspace/snake_03122026/docs/RESEARCH.md` and called *odd*, neither
    of which any assertion about citations, fingerprints or absence could have caught:

    * the vocabulary table rendered as a five-column row under a three-column header, because the
      `Causal claim` definition contains `held | refuted | unevidenced | inconclusive` and nothing
      escaped the pipes — the section a reader uses to learn what `held` means was itself unreadable;
    * §1 asked the reader to care about the loop's instrument (`RQ(rule input_mapped(?)): does every
      captured play satisfy it, and does the instrument report its subject?`) — printed **twice**, for
      two different rules, with a `?` where the player's controls should have been. The rule lane fixed
      its own version of that bug in rule 41 (`invariants.REPORTED`); the paper had kept its copy.
    """

    def _plan_with_rules(self):
        plan = _plan()
        plan.invariants = [
            {"id": "cells-uniq", "kind": "distinct_members",
             "text": "the snake never holds one cell twice", "args": {"subject": "cells"}},
            {"id": "in-a", "kind": "input_mapped", "args": {"actions": ["move_up", "move_right"]}},
            {"id": "in-b", "kind": "input_mapped", "args": {"actions": ["restart", "pause"]}},
            {"id": "die-event", "kind": "event_after_input",
             "text": "dying is always preceded by a collision",
             "args": {"event": "died", "actions": ["move_left"]}},
        ]
        return plan

    def test_the_research_questions_ask_about_the_game_not_about_the_loop(self):
        self._midrun()
        paper = P.PaperStore(self.ws).build(description="a 3d neon snake", plan=self._plan_with_rules(),
                                            arch=_arch(), captures=[_capture()])
        assert paper is not None
        doc = paper.render()
        self.assertIn("the snake never holds one cell twice", doc,
                      "the design's own sentence about the game belongs in §1")
        for action in ("move_up", "move_right", "restart", "pause"):
            self.assertIn(action, doc, "the controls the player actually presses")
        self.assertIn("died", doc)
        self.assertNotIn("(?)", doc, "a placeholder where a subject should be is the confident ?")
        self.assertNotIn("does the instrument report its subject",
                         doc, "that is a question about the loop, not about the game")
        rows = [ln for ln in doc.splitlines() if ln.lstrip().startswith("- RQ(rule")]
        self.assertEqual(len(rows), len(set(rows)),
                         f"two rules produced one identical question, so one is never asked:\n{rows}")
        # A rule nobody wrote a sentence for gets its registry named, not a padded line.
        unworded = [ln for ln in rows if "in-a" in ln]
        self.assertEqual(len(unworded), 1, rows)
        self.assertIn("registered by plan", unworded[0],
                      "who wrote the rule is a fact the reader needs, and it is not the design")
        self.assertNotIn("as the design stated it", doc)

    def test_a_pipe_or_a_newline_in_a_cell_cannot_grow_a_column(self):
        self._midrun()
        paper = P.PaperStore(self.ws).build(
            description="a game", plan=self._plan_with_rules(), arch=_arch(),
            claims=[{"id": "c1", "text": "gravity | combo\nboth rise", "verdict": "held",
                     "artefact": ".gamebuilder/perturb/main-s1.json"}])
        assert paper is not None
        doc = paper.render()
        self.assertIn("gravity \\| combo", doc, "the cell's own text survives, escaped")
        # every table row in the document must have exactly as many unescaped pipes as its header
        blocks: list[list[str]] = [[]]
        for line in doc.splitlines():
            if line.startswith("|"):
                blocks[-1].append(line)
            elif blocks[-1]:
                blocks.append([])
        for block in blocks:
            if not block:
                continue
            widths = {len(re.findall(r"(?<!\\)\|", ln)) for ln in block}
            self.assertEqual(len(widths), 1,
                             f"a table row grew a column of its own: {block}")

    def test_the_shipped_vocabulary_table_renders_three_columns(self):
        """The row that started this: `Verdicts: held | refuted | unevidenced | inconclusive.`"""
        self._midrun()
        paper = P.PaperStore(self.ws).build(description="a game", plan=_plan(), arch=_arch())
        assert paper is not None
        causal = [ln for ln in paper.render().splitlines()
                  if ln.startswith("| **Causal claim**")]
        self.assertEqual(len(causal), 1)
        self.assertEqual(len(re.findall(r"(?<!\\)\|", causal[0])), 4,
                         "three cells means four unescaped pipes; more means the table is broken")
        self.assertIn("\\|", causal[0], "the vocabulary's own text survives, escaped")

    def test_the_question_names_the_states_and_the_guard_the_rule_actually_declares(self):
        """The vocabulary in `core/invariants.py` is the paper's, so its holes are the paper's.

        `guarded_transition`'s instrument sentence used to read "goes from→to only while guard was
        true" with the field names in bare prose, so the substitution never happened and every such
        question in the document was about an unnamed transition of an unnamed state.
        """
        self._midrun()
        plan = self._plan_with_rules()
        plan.invariants = [{
            "id": "gt", "kind": "guarded_transition",
            "text": "the game only dies when the head hits something",
            "args": {"subject": "game_state", "from_state": "Playing", "to_state": "GameOver",
                     "guard": "collision_detected"}, "source": "model"}]
        doc = P.PaperStore(self.ws).build(description="a game", plan=plan, arch=_arch()).render()
        row = [ln for ln in doc.splitlines() if "`gt`" in ln][0]
        for want in ("Playing", "GameOver", "collision_detected", "the game only dies when the head "
                                                                            "hits something"):
            self.assertIn(want, row, row)
        self.assertNotIn("goes from→to", row, "the placeholders must be filled or said absent")

    def test_a_claim_that_ends_its_own_sentence_is_not_asked_twice(self):
        """`…moving at 10 cells/second.?` — the detail that says *generated*, in a paper about a game."""
        self._midrun()
        plan = _plan()
        plan.milestones = [{"name": "crawl", "text": "", "playable_claim":
                            "The player controls a cube on a 20x20 grid at 10 cells/second."}]
        doc = P.PaperStore(self.ws).build(description="a game", plan=plan, arch=_arch()).render()
        self.assertIn("cells/second?", doc)
        self.assertNotIn("second.?", doc)


    def test_a_reporter_that_is_not_the_owner_is_said_rather_than_printed_twice(self):
        """Definition 2 owns a value; Definition 6 may not silently hand the same value to a module.

        The fixture used to give every module `reports=["score"]`, and the generated document printed
        `score ↦ food.gd` two paragraphs after `score ↦ move.gd`. The renderer may not smooth that over
        (the contract is what it is) and may not print it as though it were unremarkable: the reader is
        shown the disagreement, with the owner named.
        """
        self._midrun()
        honest = _arch()                      # reports == owns_state: the healthy shape
        paper = P.PaperStore(self.ws).build(description="a 3d neon snake",
                                           plan=self._plan_with_rules(), arch=honest)
        assert paper is not None
        doc = paper.render()
        self.assertNotIn("reports a value it does not own", doc,
                         "a contract that agrees with itself must not be accused")
        strayed = _arch()
        strayed.contracts[1].reports = ["score"]        # food.gd claims to report move.gd's value
        paper2 = P.PaperStore(self.ws).build(description="a 3d neon snake",
                                            plan=self._plan_with_rules(), arch=strayed)
        assert paper2 is not None
        line = [ln for ln in paper2.render().splitlines() if "↦" in ln and "score" in ln]
        self.assertTrue(any("does not own" in ln and "move.gd" in ln for ln in line),
                        f"the disagreement is invisible:\n{line}")

    def test_a_shortened_line_names_what_it_dropped_and_where_the_rest_lives(self):
        """Rule 20, applied to the paper: five `[:200]` cuts, one bare sentence ending mid-word.

        The operator's `docs/RESEARCH.md` carried
        `architecture lane: arch-invalid: … the same names the invariant lan` — the cut was invisible,
        and the complete refusal was sitting in `.gamebuilder/architecture.json` two directories away.
        """
        self._midrun()
        long_problem = ("arch-invalid: contracts[1].reports: 'input_mapped(move_up)' is not a valid "
                        "name — hint: a fact the game reports: `score`, `SnakeHead.position` or "
                        "`Arena/Snake/score` — the same names the invariant lane takes as a rule "
                        "subject, and the gate refuses anything else " + ("detail " * 40))
        arch = _arch(); arch.problems = [long_problem]
        paper = P.PaperStore(self.ws).build(description="a 3d neon snake",
                                           plan=self._plan_with_rules(), arch=arch)
        assert paper is not None
        doc = paper.render()
        hits = [ln for ln in doc.splitlines() if "architecture lane:" in ln]
        self.assertEqual(len(hits), 1, hits)
        self.assertIn(long_problem[:60], hits[0], "the head of the refusal survives")
        self.assertIn(long_problem[-20:], hits[0],
                      "and so does the tail — a head-only cut hides the consequence of the refusal")
        self.assertNotIn("and the gate refuses anything else", hits[0], "the middle is what got cut")
        self.assertIn("chars", hits[0], "the drop must name itself (rule 20: no bare `…`)")
        self.assertIn("+", hits[0])
        self.assertIn(".gamebuilder/architecture.json", hits[0],
                      "and name where the whole bytes are, or the reader cannot go and look")
        self.assertEqual(P.clip("a short refusal that needs no cutting", 200),
                         "a short refusal that needs no cutting",
                         "shortening is a bound, not a rewrite of everything that passes through it")

    def test_registered_rules_are_not_reported_as_unregistered_when_only_the_capture_is_missing(self):
        """§1 asks the questions the design registered; §6.2 may not then say none exist.

        The two sections used to contradict each other on the operator's own artefacts: §1 listed the
        design's rules and §6.2 answered "No rules were registered". What is missing is the *capture*,
        and that is a different fact — with a different fix (`godot_cli_spec`).
        """
        self._midrun()
        paper = P.PaperStore(self.ws).build(description="a 3d neon snake",
                                            plan=self._plan_with_rules(), arch=_arch())
        assert paper is not None
        doc = paper.render()
        self.assertNotIn("No rules were registered", doc,
                         "§1 lists four registered rules; §6.2 contradicts the paper's own §1")
        self.assertIn("4 rule(s) are registered in the design", doc)
        self.assertIn("none has been captured", doc)
        self.assertIn("godot_cli_spec", doc, "the absence must come with the instrument that lifts it")
        # The other direction: a project with no registered rules keeps the original sentence.
        bare = _plan()
        bare.invariants = []
        paper2 = P.PaperStore(self.ws).build(description="a 3d neon snake", plan=bare, arch=_arch())
        assert paper2 is not None
        self.assertIn("No rules were registered", paper2.render())

    def test_a_rule_whose_id_is_its_kind_is_named_once(self):
        """A harness-registered rule arrives with `id == kind`; printing both is caption stutter."""
        self._midrun()
        plan = _plan()
        plan.invariants = [{"id": "input_mapped", "kind": "input_mapped",
                            "args": {"actions": ["move_up"]}}]
        paper = P.PaperStore(self.ws).build(description="a 3d neon snake", plan=plan, arch=_arch())
        assert paper is not None
        line = [ln for ln in paper.render().splitlines() if ln.lstrip().startswith("- RQ(rule")][0]
        self.assertIn("`input_mapped`", line)
        self.assertNotIn("`input_mapped` · input_mapped", line,
                         f"the same word twice is the caption voice, not a fact: {line}")


class AssemblyTests(_Ws):
    def test_an_unstarted_project_gets_no_paper(self):
        # rule 8: a read may not manufacture its subject — a title page over nothing is fiction.
        got = P.PaperStore(self.ws).build(description="a game")
        self.assertIsNone(got)
        self.assertFalse((self.ws / P.DOC).exists())

    def test_the_document_is_generated_from_the_dataclass_byte_for_byte(self):
        self._midrun()
        store = P.PaperStore(self.ws)
        paper = store.build(description="a game", plan=_plan(), arch=_arch(),
                            captures=[_capture()], subject_fp="fp123")
        assert paper is not None
        out = store.save(paper)
        self.assertEqual(paper.render(), (self.ws / P.DOC).read_text(encoding="utf-8"),
                         "docs/RESEARCH.md must equal render() — the human doc cannot drift")
        self.assertEqual(P.DATA, out["data"])
        saved = json.loads((self.ws / P.DATA).read_text(encoding="utf-8"))
        self.assertEqual(saved["fingerprint"], paper.fingerprint())

    def test_the_fingerprint_is_the_content_not_the_clock(self):
        self._midrun()
        store = P.PaperStore(self.ws)
        a = store.build(description="a game", plan=_plan(), arch=_arch(), captures=[_capture()])
        b = P.PaperStore(self.ws, clock=lambda: 10_000.0).build(
            description="a game", plan=_plan(), arch=_arch(), captures=[_capture()])
        assert a is not None and b is not None
        self.assertEqual(a.fingerprint(), b.fingerprint())
        c = P.PaperStore(self.ws).build(description="a game", plan=_plan(), arch=_arch(),
                                        captures=[_capture(), _capture(
                                            ".gamebuilder/perturb/main-s2.json", 2)])
        assert c is not None
        self.assertNotEqual(a.fingerprint(), c.fingerprint(),
                            "one new capture must move the identity — the up-to-date check has to bite")

    def test_concepts_are_written_down_and_cited_to_the_code_that_enforces_them(self):
        # The operator's requirement, literally: the paper must contain the concepts and the
        # technical architecture, and the vocabulary section is where a reader learns what
        # `held`, `unevidenced` or a `capture` mean before any number claims anything.
        self._midrun()
        paper = P.PaperStore(self.ws).build(description="a game", plan=_plan(), arch=_arch(),
                                            captures=[_capture()])
        assert paper is not None
        text = paper.render()
        terms = {c[0] for c in paper.concepts}
        for must in ("Module contract", "Four-gate review", "Positive control",
                     "Pre-registered protocol", "Repeatability", "Machine-captured verdict"):
            self.assertIn(must, terms)
        for line in text.splitlines():
            if line.startswith("| **") and "** |" in line:
                self.assertRegex(line, r"`[^`]+` \|$",
                                 "every definition cites the code that enforces it")

    def test_the_system_model_is_the_contract_rendered_as_definitions(self):
        self._midrun()
        paper = P.PaperStore(self.ws).build(description="a game", plan=_plan(), arch=_arch(),
                                            captures=[_capture()])
        assert paper is not None
        text = paper.render()
        self.assertIn("Definition 1 (modules)", text)
        self.assertIn("`score` ↦ `res://scripts/move.gd`", text)         # ownership map
        self.assertIn("`up` ↦ `res://scripts/move.gd`", text)             # input map
        self.assertIn("must not reach", text)                             # forbidden boundary
        self.assertIn("`res://Main.tscn`", text)
        self.assertIn("coverage: **pass**", text)
        self.assertIn("1/1/1/1/1", text,
                      "a case kind outside the four still counts, under `other`")

    def test_a_missing_contract_is_an_absence_said_not_an_empty_model(self):
        self._midrun()
        (self.ws / ".gamebuilder/architecture.json").unlink()   # the lane could not read it
        paper = P.PaperStore(self.ws).build(description="a game", plan=_plan(), arch=None)
        assert paper is not None
        text = paper.render()
        self.assertIn("unmeasured, not empty", text)
        self.assertIn(".gamebuilder/architecture.json", "\n".join(paper.threats))


class CitationTests(_Ws):
    def test_a_result_row_cites_the_capture_whose_bytes_it_reports(self):
        self._midrun()
        paper = P.PaperStore(self.ws).build(description="a game", arch=_arch(),
                                            captures=[_capture()])
        assert paper is not None
        rows = [c for c in paper.claims if c.id == "q-held"]
        self.assertEqual(1, len(rows))
        self.assertEqual("held", rows[0].verdict)
        self.assertEqual("engine", rows[0].via)
        self.assertTrue(rows[0].cite.startswith("[R"), rows[0].cite)
        refs = {r.path for r in paper.references}
        self.assertIn(".gamebuilder/perturb/main-s1.json", refs)
        # and the reference carries a content hash — believed through its bytes
        for r in paper.references:
            if r.path.endswith("main-s1.json"):
                self.assertEqual(16, len(r.sha), r.as_dict())

    def test_a_claim_whose_bytes_are_gone_is_a_threat_not_a_finding(self):
        self._midrun()   # note: main-s1.json exists; delete it to make the artefact unreadable
        (self.ws / ".gamebuilder/perturb/main-s1.json").unlink()
        paper = P.PaperStore(self.ws).build(description="a game", arch=_arch(),
                                            captures=[_capture()])
        assert paper is not None
        self.assertTrue(any("main-s1.json" in t and "unverified" in t for t in paper.threats),
                        paper.threats)
        self.assertTrue(any("no readable capture" in t for t in paper.threats), paper.threats)
        text = paper.render()
        self.assertIn("no artefact", text)      # the row survives, disowned

    def test_references_are_deduped_and_numbered(self):
        self._midrun()
        paper = P.PaperStore(self.ws).build(description="a game", arch=_arch(),
                                            captures=[_capture(), _capture()])
        assert paper is not None
        paths = [r.path for r in paper.references]
        self.assertEqual(len(paths), len(set(paths)), "one artefact, one reference")


class HonestyTests(_Ws):
    def test_an_endpoint_that_reported_no_usage_leaves_the_figure_unknown_never_zero(self):
        self._midrun()
        self._write(".gamebuilder/run_metrics.jsonl", json.dumps(
            {"ev": "role", "role": "engineer", "tokens": None, "engine_passes": 0}) + "\n")
        paper = P.PaperStore(self.ws).build(description="a game", plan=_plan())
        assert paper is not None
        self.assertEqual("unknown", paper.costs["tokens"])
        self.assertIn("unknown, not zero", paper.render())

    def test_zero_tests_is_never_green_and_no_record_is_never_a_zero_tally(self):
        self._midrun()
        paper = P.PaperStore(self.ws).build(description="a game", plan=_plan())
        assert paper is not None
        self.assertEqual(3, paper.verify["total"], "the tally comes from the captured record")
        self.assertEqual(1, paper.verify["failed"])
        # now: no evidence ledger at all
        (self.ws / ".gamebuilder/evidence.jsonl").unlink()
        bare = P.PaperStore(self.ws).build(description="a game", plan=_plan())
        assert bare is not None
        self.assertEqual({}, bare.verify)
        self.assertIn("verification is unmeasured", bare.render())

    def test_a_quarantined_gauge_is_a_named_threat(self):
        self._midrun()
        self._write(".gamebuilder/causal_gauge.json",
                    json.dumps({"faults": [{"rule": "r", "key": "k"}]}))
        paper = P.PaperStore(self.ws).build(description="a game", plan=_plan())
        assert paper is not None
        self.assertTrue(any("quarantine" in t for t in paper.threats), paper.threats)

    def test_the_fallback_contract_is_admitted_in_the_threats_section(self):
        self._midrun()
        paper = P.PaperStore(self.ws).build(description="a game", plan=_plan(),
                                            arch=_arch(source="default"))
        assert paper is not None
        self.assertTrue(any("FALLBACK" in t for t in paper.threats),
                        "a scaffold believed as a reviewed design is the lie this section exists for")
        # …said exactly once, even though arch.problems carries the same admission
        paper2 = P.PaperStore(self.ws).build(
            description="a game", plan=_plan(),
            arch=SimpleNamespace(**{**_arch("default").__dict__,
                                    "problems": ["nobody designed this architecture: …"]}))
        assert paper2 is not None
        said = [t for t in paper2.threats if t.startswith("nobody designed")]
        self.assertEqual([], said, "the FALLBACK threat is the one voice for that fact")

    def test_unrepeatable_claims_are_labelled_not_silently_believed(self):
        self._midrun()
        rep = {"questions": {"q-held": {"reliable": False, "why": "answered held/refuted"}},
               "notes": ["one note"]}
        paper = P.PaperStore(self.ws).build(description="a game", arch=_arch(),
                                            captures=[_capture()], repeatability=rep)
        assert paper is not None
        row = next(c for c in paper.claims if c.id == "q-held")
        self.assertFalse(row.repeatable)
        self.assertIn("no (flaky)", paper.render())
        self.assertTrue(any("repeatability instrument: one note" in t for t in paper.threats))


class PowerTests(unittest.TestCase):
    """The lane may speak and record. Everything else is asserted away, structurally."""

    def test_paper_py_imports_stdlib_only(self):
        # The livelock discipline: a module that physically cannot reach the toolkit cannot
        # grow a gate later either. Line-by-line, so docstring words cannot "pass" the scan.
        src = (Path(__file__).resolve().parents[1] / "gamebuilder" / "core" / "paper.py") \
            .read_text(encoding="utf-8")
        allowed = {"__future__", "json", "hashlib", "time", "dataclasses", "pathlib", "typing"}
        for line in src.splitlines():
            m = re.match(r"^(?:from|import)\s+([A-Za-z_][\w.]*)", line)
            if not m:
                continue
            root = m.group(1).split(".")[0]
            self.assertIn(root, allowed, f"paper.py grew a reach into {m.group(1)!r}")

    def test_no_gate_bar_ledger_or_chip_imports_the_paper(self):
        core = Path(__file__).resolve().parents[1] / "gamebuilder" / "core"
        for name in ("quality.py", "acceptance.py", "evidence.py", "circuit.py", "livelock.py",
                     "insights.py", "lessons.py", "roadmap.py", "protocol.py", "agenda.py",
                     "architecture.py", "adr.py"):
            text = (core / name).read_text(encoding="utf-8")
            self.assertNotIn("from .paper", text, f"{name} may not read the paper to decide anything")
            self.assertNotIn("import paper", text, f"{name} may not read the paper to decide anything")

    def test_the_lanes_body_can_only_speak(self):
        src = (Path(__file__).resolve().parents[1] / "gamebuilder" / "core" / "factory.py") \
            .read_text(encoding="utf-8")
        start = src.index("def _paper_lane(")
        body = src[start:start + src[start:].index("def _adr_lane(")]
        for forbidden in ("hard.append", "hard +=", "out.status", "out.error", "allow_only",
                          "QualityBar", "settle("):
            self.assertNotIn(forbidden, body,
                             f"the paper lane grew power it was never given: {forbidden}")

    def test_the_knob_is_a_real_off(self):
        from gamebuilder.core.factory import GameFactory
        fake = SimpleNamespace(cfg=SimpleNamespace(autopilot=SimpleNamespace(paper_lane=False)),
                               workspace=Path("/nonexistent-no-paper"))
        self.assertEqual("", GameFactory.write_paper(fake))


class SummaryTests(_Ws):
    def test_the_summary_says_what_the_paper_can_and_cannot_say(self):
        self._midrun()
        paper = P.PaperStore(self.ws).build(description="a game", plan=_plan(), arch=_arch(),
                                            captures=[_capture()])
        assert paper is not None
        line = P.summarise(paper)
        self.assertIn("1 held", line)
        self.assertIn("docs/RESEARCH.md", line)
        no_claims = P.PaperStore(self.ws).build(description="a game", plan=_plan(), arch=_arch())
        assert no_claims is not None
        self.assertIn("reports an absence, not a pass", P.summarise(no_claims))

    def test_questions_come_from_the_plan_not_from_wishful_thinking(self):
        self._midrun()
        paper = P.PaperStore(self.ws).build(description="a game", plan=_plan(), arch=_arch())
        assert paper is not None
        joined = "\n".join(paper.questions)
        self.assertIn("crawls one cell per tick", joined)       # milestone claim
        self.assertIn("monotonic", joined)                      # rule from the design
        self.assertIn("score", joined)                          # the rule's subject


if __name__ == "__main__":   # pragma: no cover
    unittest.main()
