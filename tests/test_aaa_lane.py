"""The AAA lane: a look target that can fail you, and an art budget that is measured, not claimed.

Three claims are tested here, and each is a failure mode the repo had:

1. **The target is enforceable or it does not count.** An art bible with a 1:1 key-to-fill ratio, a
   palette of words, or no frame target is *refused* through the real tool registry — because a target
   that cannot be measured is a licence to approve whatever shipped.
2. **The verdict belongs to the target it answered.** A review carries the target's fingerprint the
   same way it carries the frame's sha256; change the palette and every previous visual verdict stops
   counting. Without this, "we reviewed the frame" quietly means "we reviewed some frame once".
3. **The budget is read out of the files.** The audit runs through the Harness registry (guard, jail
   and capability probes intact) and the factory's evidence carries its numbers, so the `aaa` bar
   refuses a feature whose art nobody measured instead of scoring it as the absence of a problem.

No endpoint, no engine: the AAA gates are all offline measurements plus a stamped artefact, and the
stubbed reviewer is enough to prove the stamping.
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.config import load_config                                       # noqa: E402
from gamebuilder.core import factory as F                                         # noqa: E402
from gamebuilder.core.art_direction import ArtBible, BibleStore                    # noqa: E402
from gamebuilder.core.assets import AssetBudget                                    # noqa: E402
from gamebuilder.core.quality import Evidence, QualityBar                          # noqa: E402
from gamebuilder.core.vision import VisionReviewer, target_stamp                    # noqa: E402
from gamebuilder.harness import Harness                                             # noqa: E402
from gamebuilder.chips import chip                                                # noqa: E402

from .test_assets import PBR_MAT, glb_bytes, png_bytes                             # noqa: E402
from .test_factory import GOOD_QA, TeamFactory, make                               # noqa: E402
from .test_vision import CRITIQUE, LaneHeadroom, _Handler, llm, make_png, serve    # noqa: E402

VALID_FIELDS = {"title": "neon snake",
                "palette": ["#0b0f1a", "#1b2b4a", "#3fd6c9", "#ffd166"],
                "lighting": {"key_to_fill": 4.0},
                "materials": ["wet metal:0.9:0.25", "painted hull:0.05:0.55"]}


def _mesh(ws: Path, name: str, tris: int, *, mat: dict | None = PBR_MAT) -> Path:
    p = ws / "res" / "models" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(glb_bytes(index_count=tris * 3, position_count=tris * 3,
                            materials=[mat] if mat else []))
    return p


def _playtest_report(root: Path, scene: str = "main", **over) -> Path:
    """Drop a `godot_cli_playtest` artefact where the bar looks for it — the gate reads files, so the
    tests have to produce files."""
    import json as _json
    doc = {"contract_source": "art bible (Neon)",
           "facts": {"frames": 60, "instrumented": True,
                     "actions_injected": [{"action": "jump", "frame": 6}],
                     "sfx": [{"name": "sfx", "kind": "jump"}]},
           "verdict": {"ok": True, "failed": [], "unevidenced": [],
                       "measured": {"frames_pumped": 60, "process_frames": 60,
                                    "max_stall_ms": 66.0, "shake_peak": 0.32}}}
    doc.update(over)
    d = root / ".gamebuilder" / "playtest"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{scene}.json"
    f.write_text(_json.dumps(doc), encoding="utf-8")
    return f


def _spec_report(root: Path, scene: str = "main", **over) -> Path:
    """Drop a `godot_cli_spec` artefact where the bar looks for it.

    Same reason the playtest fixture exists: the gates read files, not kwargs, so a green logic bar
    has to be earned by an artefact the lane could have written.
    """
    import json as _json
    doc = {"scene": f"res://scenes/{scene}.tscn", "seed": 7, "trials": 4, "frames": 180,
           "rules": [{"id": "score-never-falls", "kind": "monotonic"},
                     {"id": "cells-distinct", "kind": "distinct_members"}],
           "verdicts": [{"id": "score-never-falls", "kind": "monotonic", "state": "pass",
                         # The honest shape of a pass at the `aaa` bar: the counter fell to the
                         # *sampler*, not to the reporter — `via: engine` is what `rules-observed`
                         # asks for, and a fixture that omitted it would be asserting a weaker bar
                         # than production enforces.
                         "evidence": "held across 180 samples | measured by the harness",
                         "via": "engine"},
                        {"id": "cells-distinct", "kind": "distinct_members", "state": "pass",
                         # A list-valued fact (`report_list("cells", …)`) is not something the scalar
                         # sampler can read, and the judge says so by leaving `via` **empty**: unknown,
                         # not `game`. `via: game` is a positive statement — "I judged this on the
                         # transcript" — and only the judge may make it, so a fixture that filled it in
                         # by hand would be asserting a breach the real lane never raises.
                         "evidence": "no duplicate in 4 trial(s)",
                         "via": ""}],
           "summary": {"total": 2, "passed": 2, "passed_engine": 2, "failed": 0,
                       "unevidenced": 0, "green": True},
           "instrumented": True}
    doc.update(over)
    d = root / ".gamebuilder" / "spec"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{scene}.json"
    f.write_text(_json.dumps(doc), encoding="utf-8")
    return f


def _env_report(root: Path, scene: str = "arena", **over) -> Path:
    """Drop a `godot_cli_environment` read-back where the bar looks for it."""
    import json as _json
    facts = {"ok": True, "mode": "apply", "saved": True, "mismatches": [], "errors": [],
             "environment": {"tonemap_mode": 3,
                             "tonemap_mode_names": ["Linear", "Reinhard", "Filmic", "ACES", "AgX"],
                             "glow_enabled": True, "ssao_enabled": True, "has_sky": True},
             "lights": [{"name": "gb_key_light", "energy": 1.6, "shadow": True},
                        {"name": "gb_fill_light", "energy": 0.4, "shadow": False},
                        {"name": "gb_rim_light", "energy": 0.9, "shadow": False}]}
    facts.update(over)
    d = root / ".gamebuilder" / "env"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{scene}.json"
    f.write_text(_json.dumps(facts), encoding="utf-8")
    return f


def _frame_with_review(ws: Path, target_text: str, *, verdict: dict | None = None) -> Path:
    """A frame on disk plus the review artefact that belongs to *those bytes and that target*."""
    f = ws / ".gamebuilder" / "frames" / "last.png"
    f.parent.mkdir(parents=True, exist_ok=True)
    # a real screenshot is not 45 bytes: the bar refuses a thumbnail, so the fixture has to look
    # like a frame the capture lane wrote (IHDR is truthful; the bulk is a padding chunk)
    f.write_bytes(png_bytes(1280, 720) + bytes(60_000))
    st = f.stat()
    payload = {"frame": str(f), "frame_sha256": hashlib.sha256(f.read_bytes()).hexdigest(),
               "frame_mtime": st.st_mtime, "blank": False, "readable": True,
               "observed": "a snake on a grid, lit from the left", "matches_brief": True,
               "missing": [], "severity": "ok", "fix": "",
               "palette_ok": True, "lighting_ok": True, "readability_ok": True, "polish": 4,
               "target": target_stamp(target_text)}
    payload.update(verdict or {})
    (f.parent / (f.name + ".review.json")).write_text(json.dumps(payload), encoding="utf-8")
    return f


# ------------------------------------------------------------------ the tools --
class ArtLaneToolTests(unittest.TestCase):
    """Through the Harness registry: the guard, the jail and the probes are part of the lane."""

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="gb-aaa-tools-"))
        self.h = Harness.build(workspace=self.ws, mcp_enabled=False)
        self.addCleanup(self.h.shutdown)

    def test_reading_with_no_target_refuses_and_says_which_gates_are_closed(self):
        r = self.h.registry.call("art_bible", {"action": "read"})
        self.assertFalse(r.ok)
        self.assertEqual(r.kind, "no-bible")
        self.assertIn("gates are closed", r.error)
        self.assertIn("art_bible(action=", r.hint, "the model must be told the way out")

    def test_an_unmeasurable_target_is_refused_by_the_tool_not_shipped_as_a_gate(self):
        r = self.h.registry.call("art_bible", {"action": "set",
                                               "fields": {"title": "x",
                                                          "lighting": {"key_to_fill": 1.0}}})
        self.assertFalse(r.ok)
        self.assertEqual(r.kind, "bible-invalid")
        self.assertIn("flat-lit", r.error)
        self.assertTrue(r.hint)

    def test_a_real_target_writes_the_machine_truth_and_a_doc_that_cannot_drift(self):
        r = self.h.registry.call("art_bible", {"action": "set", "fields": VALID_FIELDS,
                                               "role": "designer"})
        self.assertTrue(r.ok, r.error)
        stored = BibleStore(self.ws).load()
        self.assertIsNotNone(stored)
        self.assertEqual(stored.fingerprint(), r.data["fingerprint"])
        doc = (self.ws / "docs" / "ART_BIBLE.md").read_text()
        self.assertIn("#3fd6c9", doc)
        self.assertIn("metallic `0.9`", doc)

    def test_audit_measures_the_budget_and_refuses_the_2m_tri_prop(self):
        _mesh(self.ws, "hero.glb", 2_000_000)
        r = self.h.registry.call("assets_audit", {})
        self.assertFalse(r.ok)
        self.assertEqual(r.kind, "asset-budget")
        self.assertEqual(r.data["tris_total"], 2_000_000)
        self.assertTrue(any("hero.glb" in b for b in r.data["breaches"]), r.data["breaches"])

    def test_audit_data_renders_a_chip_only_from_what_was_measured(self):
        _mesh(self.ws, "rock.glb", 900)
        r = self.h.registry.call("assets_audit", {})
        text = chip("assets_audit", r.ok, r.kind, "", r.data)
        self.assertIn("900 tris", text)
        self.assertNotIn("{", text, "a chip is one line for a human, not a JSON dump")
        self.assertEqual(chip("assets_audit", True, "ok", "", None),
                         "assets ?  (nothing was measured — that is not a pass)")

    def test_auditing_outside_the_jail_is_refused_as_a_safety_answer_not_a_crash(self):
        r = self.h.registry.call("assets_audit", {"only": "../../etc"})
        self.assertFalse(r.ok)
        self.assertIn(r.kind, ("outside-jail", "bad-args", "tool-error"))
        self.assertTrue(r.hint or r.error)

    def test_an_asset_name_sent_as_only_is_refused_with_the_door_that_opens(self):
        """`snake_03122026` (2026-12-08): the artist sent `only="snake_body_segment"` — a mesh
        *name*, not a path — and the audit billed the mis-call as a budget breach ("nothing to
        audit: … is not a directory") with no sentence saying what `only=` is. A mis-called tool
        must teach the call (rule 18)."""
        r = self.h.registry.call("assets_audit", {"only": "snake_body_segment"})
        self.assertFalse(r.ok)
        self.assertEqual(r.kind, "not-found")
        self.assertIn("path", r.hint)
        self.assertIn("whole project", r.hint,
                      "the refusal must name the call that audits everything")

    def test_a_bible_the_operator_cannot_enforce_still_blocks_the_look_gates(self):
        """`art_status` is what QA reads to know whether a visual pass means anything."""
        r = self.h.registry.call("art_status", {})
        self.assertTrue(r.ok)
        self.assertFalse(r.data["art_bible"])
        r2 = self.h.registry.call("art_bible", {"action": "set", "fields": VALID_FIELDS})
        self.assertTrue(r2.ok)
        r3 = self.h.registry.call("art_status", {})
        self.assertTrue(r3.data["art_bible"])
        self.assertEqual(r3.data["fingerprint"], r2.data["fingerprint"])


# ----------------------------------------------------- target stamping (the memory) --
class TargetStampTests(unittest.TestCase):
    def test_the_art_lead_judges_the_bible_before_it_judges_the_gdd(self):
        ws = Path(tempfile.mkdtemp(prefix="gb-aaa-vision-"))
        cfg = load_config(workspace=ws)
        store = BibleStore(ws)
        b = ArtBible(title="neon snake")
        store.save(b)
        from gamebuilder.tools.vision import VisionTools
        vt = VisionTools(cfg, None, None, None, journal=None)
        got = vt._gdd_art_direction()
        self.assertIn("LOOK TARGET", got)
        self.assertIn(b.palette[1], got)
        # and with no bible, the GDD's prose is the fallback rather than nothing
        store.path.unlink()
        self.assertEqual(VisionTools(cfg, None, None, None, journal=None)._gdd_art_direction(), "")

    def test_the_stamp_moves_when_the_palette_moves_and_not_when_the_clock_does(self):
        a = ArtBible(title="x")
        b = ArtBible(title="x")
        b.updated_ts = 99.0
        self.assertEqual(target_stamp(a.critique_brief()), target_stamp(b.critique_brief()))
        b.palette = ["#123456", "#654321", "#abcdef", "#010101"]
        self.assertNotEqual(target_stamp(a.critique_brief()), target_stamp(b.critique_brief()))


# --------------------------------------------------------- the factory's evidence --
class FactoryEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-aaa-factory-"))

    def _bible(self) -> ArtBible:
        b = ArtBible(title="neon snake", seed="a neon snake")
        BibleStore(self.tmp).save(b, note="test")
        return b

    def test_a_feature_carries_the_audit_and_the_target_it_was_judged_against(self):
        b = self._bible()
        _mesh(self.tmp, "hero.glb", 800)
        team = TeamFactory(behaviour={"qa": GOOD_QA})
        cfg, ledger, gf = make(self.tmp, harness_factory=team)
        ledger.add("Coins sparkle")
        frame = _frame_with_review(self.tmp, b.critique_brief())
        gf._latest_frame = lambda t_start: (str(frame), frame.stat().st_size)
        ev = gf._evidence(F.RoleRun(role="qa", verdict=GOOD_QA["verify"],
                                    verify_tool=GOOD_QA["verify_tool"], ok=True), "", 0.0,
                         ledger.features[0])
        self.assertTrue(ev.asset_audit_ran, "the budget is now part of the record")
        self.assertEqual(ev.tris_total, 800)
        self.assertEqual(ev.target_expected, target_stamp(b.critique_brief()))
        self.assertEqual(ev.target_stamp, ev.target_expected)
        self.assertEqual(ev.polish, 4)
        self.assertTrue(ev.palette_ok and ev.lighting_ok and ev.readability_ok)

    def test_a_visual_feature_inside_the_budget_and_on_target_clears_the_aaa_bar(self):
        b = self._bible()
        _mesh(self.tmp, "hero.glb", 800)
        team = TeamFactory(behaviour={"qa": GOOD_QA})
        cfg, ledger, gf = make(self.tmp, harness_factory=team, bar="aaa")
        ledger.add("Coins sparkle 2")
        frame = _frame_with_review(self.tmp, b.critique_brief())
        gf._latest_frame = lambda t_start: (str(frame), frame.stat().st_size)
        # The lighting read-back is written as a *file*, not as Evidence kwargs: what the bar reads
        # has to be the artefact `godot_cli_environment` leaves behind, or the test would prove the
        # gate can be satisfied by anything that merely looks like a measurement.
        _env_report(self.tmp)
        _playtest_report(self.tmp)
        # …and so is the logic bar: the two new gates read `.gamebuilder/spec/*.json`, which only
        # `godot_cli_spec` writes in production.
        _spec_report(self.tmp)
        ev = gf._evidence(F.RoleRun(role="qa", verdict="godot_cli_test: 12 passed, 0 failed",
                                    verify_tool="godot_cli_test", ok=True), "", 0.0,
                         ledger.features[0])
        ev = replace(ev, fps=60.0, frame_ms=16.0, draw_calls=1200.0, changed_code=1,
                     tests_passed=12, tests_failed=0)
        sc = gf._quality_bar().assess(ev, feature_visual=True)
        self.assertTrue(sc.ok, sc.breaches)
        for gate in ("asset-budget", "asset-hygiene", "look-target-palette",
                     "look-target-lighting", "look-target-polish", "lighting-in-scene",
                     "playtest-ran", "feel-contract", "feel-no-unevidenced",
                     "rules-falsified", "rules-measured"):
            self.assertIn(gate, sc.passed)
        self.assertIn("tonemap=ACES", ev.env_summary)

    def test_the_same_feature_fails_the_aaa_bar_with_nobody_having_lit_the_scene(self):
        """The point of the gate: identical tests, identical frame, identical budget — and it ships
        unlit unless something asked the engine."""
        b = self._bible()
        _mesh(self.tmp, "hero.glb", 800)
        team = TeamFactory(behaviour={"qa": GOOD_QA})
        cfg, ledger, gf = make(self.tmp, harness_factory=team, bar="aaa")
        ledger.add("Coins sparkle 3")
        frame = _frame_with_review(self.tmp, b.critique_brief())
        gf._latest_frame = lambda t_start: (str(frame), frame.stat().st_size)
        ev = gf._evidence(F.RoleRun(role="qa", verdict="godot_cli_test: 12 passed, 0 failed",
                                    verify_tool="godot_cli_test", ok=True), "", 0.0,
                         ledger.features[0])
        ev = replace(ev, fps=60.0, frame_ms=16.0, draw_calls=1200.0, changed_code=1,
                     tests_passed=12, tests_failed=0)
        sc = gf._quality_bar().assess(ev, feature_visual=True)
        self.assertFalse(sc.ok)
        self.assertTrue(any("never read back from the engine" in b2 for b2 in sc.breaches),
                        sc.breaches)

    def test_a_review_of_the_old_look_target_is_not_evidence_about_this_one(self):
        """Same discipline as the frame sha: the verdict must belong to what it gates."""
        b = self._bible()
        _mesh(self.tmp, "hero.glb", 800)
        cfg, ledger, gf = make(self.tmp, harness_factory=TeamFactory(behaviour={"qa": GOOD_QA}),
                               bar="aaa")
        ledger.add("Coins sparkle 3")
        frame = _frame_with_review(self.tmp, "some older palette nobody agreed to")
        gf._latest_frame = lambda t_start: (str(frame), frame.stat().st_size)
        ev = gf._evidence(F.RoleRun(role="qa", verdict=GOOD_QA["verify"],
                                    verify_tool=GOOD_QA["verify_tool"], ok=True), "", 0.0,
                         ledger.features[0])
        ev = replace(ev, fps=60.0, frame_ms=16.0, draw_calls=1200.0, changed_code=1,
                     tests_passed=12, tests_failed=0)
        sc = gf._quality_bar().assess(ev, feature_visual=True)
        self.assertFalse(sc.ok)
        self.assertTrue(any("different look target" in b2 for b2 in sc.breaches), sc.breaches)

    def test_the_frame_target_in_the_bible_is_the_number_the_bar_uses(self):
        """`fps 120` in the bible and `55` in config are the same claim twice; the target wins."""
        b = self._bible()
        b.perf = dict(b.perf, fps=120.0, frame_ms_p95=8.3, draw_calls=900)
        BibleStore(self.tmp).save(b)
        cfg, ledger, gf = make(self.tmp, harness_factory=TeamFactory(behaviour={"qa": GOOD_QA}),
                               bar="aaa")
        bar = gf._quality_bar()
        self.assertEqual(bar.min_fps, 120.0)
        self.assertEqual(bar.max_frame_ms, 8.3)
        self.assertEqual(bar.max_draw_calls, 900.0)

    def test_every_role_that_can_act_on_the_target_is_handed_it(self):
        b = self._bible()
        team = TeamFactory(behaviour={"qa": GOOD_QA})
        cfg, ledger, gf = make(self.tmp, harness_factory=team)
        ledger.add("Coins sparkle 4")
        gf.run("a neon snake", max_features=1)
        seen = " ".join(b for h in team.built for b in h.agent.briefs)
        self.assertIn("ART BIBLE", seen, "roles were briefed with no look target at all")
        self.assertIn(b.palette[2], seen)


# ------------------------------------------------- the stamping the bar depends on --
class VerdictStampingTests(LaneHeadroom):
    """The review artefact is the evidence; these tests make the *production* path write it.

    Everything above writes artefacts by hand, which proves the reader. Only a review that went
    through `VisionReviewer` proves the writer — and "the verdict records which look target it
    answered" is the claim the whole stale-review gate rests on.
    """

    def setUp(self):
        self._headroom()
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-aaa-stamp-"))
        self.frame = make_png(self.tmp / "frames" / "last.png", 320, 180)

    def _review(self, art_direction: str, verdict: dict):
        srv = serve({"reply": json.dumps(verdict)})
        try:
            cfg = load_config(workspace=self.tmp)
            return VisionReviewer(cfg, llm(srv)).review(self.frame, art_direction=art_direction)
        finally:
            srv.shutdown()

    def test_the_verdict_records_the_target_it_answered_and_the_aaa_dimensions(self):
        b = ArtBible(title="neon snake")
        reply = dict(CRITIQUE, palette_ok=True, lighting_ok=False, readability_ok=True, polish=2)
        res = self._review(b.critique_brief(), reply)
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.critique["target"], target_stamp(b.critique_brief()))
        self.assertIs(res.critique["lighting_ok"], False,
                      "a 'no' on lighting must survive into the record, not default to true")
        self.assertEqual(res.critique["polish"], 2)
        art = json.loads(Path(res.artefact).read_text(encoding="utf-8"))
        self.assertEqual(art["target"], target_stamp(b.critique_brief()))
        self.assertEqual(art["polish"], 2)
        self.assertFalse(art["lighting_ok"])

    def test_the_target_reaches_the_model_not_just_the_file(self):
        b = ArtBible(title="neon snake")
        self._review(b.critique_brief(), dict(CRITIQUE, polish=3, palette_ok=True,
                                             lighting_ok=True, readability_ok=True))
        body = json.dumps(_Handler.calls[-1]).lower()
        self.assertIn("look target", body, "the art lead was never handed the thing to judge")
        self.assertIn("key:fill", body)

    def test_no_target_means_no_stamp_so_no_gate_can_claim_it(self):
        res = self._review("", dict(CRITIQUE))
        self.assertEqual(res.critique["target"], "",
                         "an unstamped verdict belongs to no target and must not satisfy a look gate")


# ---------------------------------------------------------------------- the CLI --
class ArtCliTests(unittest.TestCase):
    """The look target's own door. It used to be `gamebuilder art`; the lane is `BibleStore`, and
    what matters is unchanged: an absent target is a named absence, and a seeded one is written in
    two truths — the machine file and the human doc beside it, never one without the other."""

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="gb-aaa-cli-"))
        (self.ws / "docs").mkdir()

    def _store(self):
        from gamebuilder.core.art_direction import BibleStore

        return BibleStore(self.ws)

    def test_no_target_is_a_named_absence_not_a_zero(self):
        """Nobody may invent a look target so that a screen has something to show.

        `store.load()` stays None, and no `docs/ART_BIBLE.md` is written to look official: the doc is
        generated from the JSON, so fabricating the doc would be fabricating the gate (`quality`
        refuses on the missing target itself, which `QualityBarTests` in this file covers).
        """
        store = self._store()
        self.assertIsNone(store.load(), "an absent target was filled in rather than reported")
        self.assertFalse(store.doc_path.exists(),
                         "a human-facing bible was written for a look nobody chose")

    def test_seeding_writes_both_truths(self):
        from gamebuilder.core.art_direction import ArtBible

        b = ArtBible(title="Neon Snake", seed="a neon snake")
        path = self._store().save(b, note="seeded for the test")
        self.assertTrue(path.is_file(), "the machine truth is what the gate reads")
        doc = self.ws / "docs" / "ART_BIBLE.md"
        self.assertTrue(doc.is_file() and "Neon Snake" in doc.read_text(encoding="utf-8"),
                        "docs/ART_BIBLE.md is generated from the JSON, never hand-written")
        import json

        blob = json.loads(path.read_text(encoding="utf-8"))
        self.assertIn("neon", json.dumps(blob).lower())
if __name__ == "__main__":
    unittest.main(verbosity=2)
