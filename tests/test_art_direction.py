"""The look target has to be enforceable, or "AAA" is a vibe the reviewer happens to share.

These tests are the difference between a quality gate and a mood board: the bible refuses fields it
cannot check, the doc cannot drift from the data that generated it, and the critique prompt names
numbers rather than adjectives. The most important test here is the one where an unart-directed
target is *rejected* — a gate that accepts an empty or flat-lit target launders a subjective verdict
into a pass, which is the failure this whole repo is built to catch.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.core.art_direction import ArtBible, BibleError, BibleStore    # noqa: E402


def store() -> tuple[BibleStore, Path]:
    ws = Path(tempfile.mkdtemp(prefix="gb-bible-"))
    return BibleStore(ws), ws


class DefaultsTests(unittest.TestCase):
    def test_a_project_with_no_art_direction_still_starts_with_a_real_target(self):
        """An empty target is how a loop ships flat-lit grey boxes and calls them a prototype."""
        b = ArtBible()
        self.assertTrue(b.valid(), b.problems())
        self.assertGreaterEqual(len(b.palette), 4)
        self.assertGreaterEqual(float(b.lighting["key_to_fill"]), 2.0)
        self.assertTrue(b.post, "no post stack = no grade = the asset-flip tell")
        self.assertIn("hit_stop_ms", b.feel)
        self.assertEqual(float(b.perf["fps"]), 60.0)


class EnforceabilityTests(unittest.TestCase):
    def test_a_flat_lit_target_is_refused_not_floored(self):
        b = ArtBible()
        b.lighting["key_to_fill"] = 1.0
        self.assertFalse(b.valid())
        self.assertTrue(any("flat-lit" in p for p in b.problems()), b.problems())

    def test_numbers_outside_their_range_are_named_not_clamped(self):
        b = ArtBible()
        b.materials = [{"name": "gold", "metallic": 4.0, "roughness": -1}]
        problems = b.problems()
        self.assertTrue(any("metallic" in p for p in problems), problems)
        self.assertTrue(any("roughness" in p for p in problems), problems)

    def test_a_palette_of_things_that_are_not_colours_cannot_be_judged(self):
        b = ArtBible()
        b.palette = ["crimson", "#zzzzzz"]
        self.assertTrue(any("#rrggbb" in p for p in b.problems()), b.problems())

    def test_a_mood_board_is_not_a_palette(self):
        b = ArtBible()
        b.palette = ["#111111"] * 20
        self.assertTrue(any("mood board" in p for p in b.problems()), b.problems())

    def test_no_feel_contract_is_called_out(self):
        b = ArtBible()
        b.feel = {}
        self.assertTrue(any("feel" in p.lower() for p in b.problems()), b.problems())

    def test_a_missing_frame_target_leaves_the_frame_gate_measuring_air(self):
        b = ArtBible()
        b.perf = {"draw_calls": 900}
        self.assertTrue(any("perf.fps" in p for p in b.problems()), b.problems())


class StorageTests(unittest.TestCase):
    def test_save_then_load_survives_the_round_trip_identically(self):
        st, _ = store()
        b = ArtBible(title="neon snake", seed="a neon snake eats data packets")
        fp = b.fingerprint()
        st.save(b, note="seeded by the designer")
        again = st.load()
        self.assertIsNotNone(again)
        self.assertEqual(again.fingerprint(), fp, "the enforceable content changed on a round trip")
        self.assertEqual(again.title, "neon snake")

    def test_saving_an_unenforceable_bible_raises_and_names_the_field(self):
        st, _ = store()
        b = ArtBible()
        b.palette = []
        with self.assertRaises(BibleError) as cm:
            st.save(b)
        self.assertEqual(cm.exception.kind, "bible-invalid")
        self.assertIn("palette", str(cm.exception))

    def test_a_corrupt_bible_never_reads_as_no_target(self):
        """`None` here means "no look target", which silently reopens every visual gate."""
        st, ws = store()
        st.path.parent.mkdir(parents=True, exist_ok=True)
        st.path.write_text("{ this was truncated", encoding="utf-8")
        with self.assertRaises(BibleError) as cm:
            st.load()
        self.assertEqual(cm.exception.kind, "bible-corrupt")
        self.assertTrue(cm.exception.hint, "a refusal must say what to do about it")

    def test_the_human_doc_is_generated_from_the_data_so_the_two_cannot_drift(self):
        st, ws = store()
        b = ArtBible(title="hollow lantern",
                     materials=[{"name": "wet metal", "metallic": 0.9, "roughness": 0.25}])
        st.save(b)
        doc = (ws / "docs" / "ART_BIBLE.md").read_text()
        self.assertIn("hollow lantern", doc)
        self.assertIn(b.palette[2], doc, "the doc must show the palette, not describe it")
        self.assertIn("metallic `0.9`", doc)
        self.assertIn("hit_stop_ms", doc)
        self.assertIn(b.fingerprint(), doc, "the doc states which data it was rendered from")


class PromptTests(unittest.TestCase):
    def test_the_critique_prompt_hands_the_art_lead_numbers_not_adjectives(self):
        b = ArtBible(title="neon snake")
        text = b.critique_brief()
        self.assertIn("LOOK TARGET", text)
        for colour in b.palette[:3]:
            self.assertIn(colour, text)
        self.assertIn(str(b.lighting["key_to_fill"]), text)
        self.assertIn("polish", text)
        self.assertIn("not your taste", text,
                      "an ungrounded critique is the reviewer's opinion with a gate's authority")

    def test_a_role_only_sees_the_part_it_can_act_on(self):
        b = ArtBible(title="neon snake")
        artist = b.brief_block("artist")
        qa = b.brief_block("qa")
        self.assertIn("wet metal", artist)                       # authoring detail
        self.assertIn("assets_audit", qa)                         # what QA enforces with
        self.assertNotIn("Materials to author", qa)

    def test_the_fingerprint_moves_when_the_target_moves(self):
        """A review is only valid against the bytes *and* the target it was asked about."""
        a = ArtBible(title="x")
        b = ArtBible(title="x")
        self.assertEqual(a.fingerprint(), b.fingerprint())
        b.palette = ["#000000", "#ffffff", "#123456", "#654321"]
        self.assertNotEqual(a.fingerprint(), b.fingerprint())
        c = ArtBible(title="x")
        c.updated_ts = 12345.0
        self.assertEqual(a.fingerprint(), c.fingerprint(), "a timestamp is not a change of target")


if __name__ == "__main__":
    unittest.main(verbosity=2)
