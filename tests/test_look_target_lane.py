"""The 2026-12-06 run: one bad art bible, twenty-six dead sessions, and no visible traceback.

Read from the actual artefacts:
  ~/.claude/tools/registry/projects/public/snake_03122026/.gamebuilder/art_bible.json
  ~/.claude/tools/registry/projects/public/snake_03122026/.gamebuilder/runlog/*.log

What the run showed, in the order the fixes are written here:

  1. The designer authored the look target with `post` as an *object* and a `background` colour list.
     `brief_block` does `", ".join(self.post[:4])`, and a dict has no integer keys:
     `KeyError: slice(None, 4, None)`.
  2. That raise happened inside every role's brief, so engineer, artist, QA and reviewer of seven
     features — about twenty-six sessions — died before their first turn. The loop reported the
     cascade as product failure and queue of `Fix: no captured verdict` features.
  3. The screen printed `Traceback (most recent call last): / File "/h…` — clipped to nothing — and
     the log line was clipped the same way, so the one fact that mattered (`art_direction.py:258`) was
     on neither plane.
  4. The crashed roles' close lines read `✗ qa 0t 0c 8m10s godot_cli_new_project ✓ 0s · …`: the wall
     and the tool tally of the *engineer's* eight-minute session, billed to sessions that never began.
     The ledger said `wall_s: 0.01` for the same rows.
  5. `memory 0 lesson(s), 0 of them repeats` — `role-crash` is a kind the store accepts and nothing
     wrote, so the run taught itself nothing about its own worst bug.
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gamebuilder.core.art_direction import ArtBible, BibleError, BibleStore, read_fields
from gamebuilder.core.stuck import repair_plan

# Verbatim, from `Workspace/snake_03122026/.gamebuilder/art_bible.json`.
RUN_BIBLE = {
    "title": "3D neon snake",
    "source": "derived from brief: 3D neon snake, 60fps, grid-locked AI food spawning",
    "style": "low-poly neon cyber; flat-shaded geometric forms with strong emissive edges",
    "palette": ["#0b0f1a", "#1b2a49", "#3fd6c9", "#7b2ff7", "#ffd166"],
    "background": ["#05070d", "#0b0f1a", "#101830"],
    "lighting": {"key": {"energy": 1.2, "color": "#ffffff"},
                 "fill": {"energy": 0.25, "color": "#1b2a49"}},
    "post": {"tonemap": "linear", "bloom_threshold": 0.8, "bloom_intensity": 1.5,
             "emission_strength_food": 2.0},
    "materials": ["emissive-tube", "glow-food", "dark-grid-floor"],
    "ui": "neon-stroked panels, high-contrast type",
    "readability": ["silhouette readable at 640x360", "foreground vs background contrast >= 4.5"],
    "budget": {"fps": 60, "frame_ms_p95": 16.6, "draw_calls": 50, "triangles": 5000},
}


class MalformedLookTargetTests(unittest.TestCase):
    """A look target the model authored is read, translated and answered — not crashed on."""

    def test_the_shape_that_killed_the_run_is_read_rather_than_raising(self):
        # the exact `post` that produced `KeyError: slice(None, 4, None)` at art_direction.py:258
        bible = ArtBible(post=RUN_BIBLE["post"])
        for role in ("engineer", "artist", "qa", "reviewer"):
            with self.subTest(role=role):
                block = bible.brief_block(role)
                self.assertIn("tonemap=linear", block, "the post stack must reach the role's brief")

    def test_the_frame_contract_the_designer_agreed_is_the_one_in_force(self):
        # `.gamebuilder/art_bible.json` carries `budget`, the dataclass field is `perf`: the run's
        # quality bar read `draw_calls` 1500 — the dataclass default — while the agreed contract said
        # 50, and the bar told the operator "perf.frame_ms_p95 is not set".
        fields, notes = read_fields(RUN_BIBLE)
        self.assertEqual(fields["perf"], {"fps": 60, "frame_ms_p95": 16.6,
                                          "draw_calls": 50, "triangles": 5000},
                         "the agreed frame contract was dropped and a default scored in its place")
        self.assertTrue(any("budget" in n for n in notes),
                        "reinterpreting an author's field name is said, not done silently")

    def test_background_colours_count_as_palette_and_say_so(self):
        fields, notes = read_fields(RUN_BIBLE)
        self.assertTrue(all(c in fields["palette"] for c in RUN_BIBLE["background"]),
                        "the frame's background tones are part of what the frame is judged against")
        self.assertTrue(any("background" in n for n in notes), "the merge is declared")

    def test_a_key_and_fill_written_as_energies_gives_the_ratio_the_bar_needs(self):
        # The AAA gate `lighting-key-fill-ratio-min` reads `lighting.key_to_fill`; the designer wrote
        # key/fill `energy` values instead, so the bar reported "key:fill is 0.0:1 — flat-lit", which
        # was a reading failure wearing a design verdict.
        fields, notes = read_fields(RUN_BIBLE)
        self.assertAlmostEqual(float(fields["lighting"]["key_to_fill"]), 4.8, places=1)
        self.assertTrue(any("key:fill" in n for n in notes))

    def test_fields_the_document_cannot_hold_are_named_not_swallowed(self):
        fields, notes = read_fields(RUN_BIBLE)
        for k in ("source", "style", "ui"):
            self.assertNotIn(k, fields)
        joined = " ".join(notes)
        for k in ("source", "style", "ui"):
            self.assertIn(k, joined, f"dropped author content must be named (rule 15): {k}")

    def test_no_shape_of_field_raises_in_the_store(self):
        for value in (RUN_BIBLE["post"], ["a", "b"], "flat", 7, None, {"k": "v"}):
            for field in ("post", "palette", "materials", "lighting", "camera", "perf", "feel"):
                with self.subTest(field=field, value=type(value).__name__):
                    fields, _ = read_fields({field: value, "title": "t"})
                    ArtBible(**fields).brief_block("artist")   # must not raise
                    ArtBible(**fields).critique_brief()
                    ArtBible(**fields).problems()

    def test_unreadable_bytes_are_refused_as_unreadable_not_as_an_empty_bible(self):
        # `ok: false, error: 'bible-unreadable'` is the shape the tool must answer with; a bible that
        # reads as "no fields" is an absence of knowledge, and must not be reported as an absence of a
        # look target (rule 15).
        with tempfile.TemporaryDirectory() as td:
            store = BibleStore(Path(td))
            store.path.parent.mkdir(parents=True, exist_ok=True)
            store.path.write_text(json.dumps({"notes": "pretty art please"}), encoding="utf-8")
            with self.assertRaises(BibleError) as cm:
                store.load()
            self.assertEqual(cm.exception.kind, "bible-unreadable")

    def test_a_hand_written_bible_still_lights_the_scene(self):
        # The run's `godot_cli_environment` answered `[no-target] no art bible to light from` twice,
        # the circuit breaker counted two identical failures and halted the engineer's session — while
        # the folder held a look target. `lighting_plan()` used to bail on `updated_ts == 0`, a
        # bookkeeping field the *store* sets, which a hand-written file never has.
        fields, _ = read_fields(RUN_BIBLE)
        bible = ArtBible(**fields)
        self.assertEqual(float(bible.updated_ts), 0.0, "authored by hand: no store timestamp")
        self.assertTrue(bible.lighting_plan(), "a real document must light the scene")


class RepairTitleTests(unittest.TestCase):
    def test_a_repair_of_a_repair_does_not_carry_the_parents_title(self):
        # The 2026-12-06 queue grew `Fix: no captured verdict (blocking Fix: no captured verdict
        # (blocking Initialize Godot Project with Scene Structure))` — each round pasted the previous
        # generated title in as though it named a feature of the game.
        first = repair_plan(["qa-unverified"], title="Initialize Godot Project with Scene Structure")
        nested = repair_plan(["qa-unverified"], title=first[0]["title"])
        self.assertNotIn("blocking Fix:", nested[0]["title"],
                         "a generated title names a task, not the thing being unblocked")
        self.assertLess(len(nested[0]["title"]), 120)


class CrashVisibilityTests(unittest.TestCase):
    def test_the_crash_note_names_the_line_that_raised(self):
        from gamebuilder.core.factory import _at_frame

        def boom():
            raise KeyError(slice(None, 4, None))          # the run's own exception

        try:
            boom()
        except KeyError as exc:
            note = f"KeyError: {exc}" + _at_frame(exc)
        self.assertIn("in boom", note, "the raising frame must be on the face of the record")
        self.assertIn(__file__.rsplit("/")[-1], note)

    def test_a_role_still_runs_when_the_look_target_cannot_be_rendered(self):
        # The whole team used to die here; now the brief says the target is unreadable, the operator
        # gets one line, and the session goes ahead.
        from unittest import mock

        from tests.test_factory import make
        with tempfile.TemporaryDirectory() as td:
            cfg, _ledger, gf = make(Path(td))
            gf.progress = mock.MagicMock()
            gf._bible = lambda: mock.Mock(
                brief_block=mock.Mock(side_effect=KeyError(slice(None, 4, None))))
            role = mock.Mock(role="qa")
            role.name = "qa"
            block = gf._bible_block(role)
            self.assertIn("LOOK TARGET UNREADABLE", block)
            self.assertIn("KeyError", block, "the role is told which read failed, in the words it got")
            printed = [c.args[0] for c in gf.progress.line.call_args_list]
            self.assertTrue(any("unreadable" in p for p in printed),
                            "the operator sees the degradation once (rule 20)")
            self.assertEqual(gf._bible_block(role) and len(gf._brief_said), 1,
                             "twenty-six sessions must not print twenty-six lines")

    def test_a_crash_writes_the_lesson_the_next_session_deserves(self):
        # `role-crash` existed as a kind and nothing wrote it: the run closed at
        # `memory 0 lesson(s), 0 of them repeats` with the same exception on screen twenty-six times.
        from unittest import mock

        from gamebuilder.core.autopilot import FeatureOutcome
        from gamebuilder.core.roadmap import Feature
        from tests.test_factory import make

        # The 2026-12-06 crash came from composing the brief; a raise anywhere in the session counts
        # the same way, so the cheapest faithful reproduction is a harness that dies with that error.
        with tempfile.TemporaryDirectory() as td:
            cfg, _ledger, gf = make(Path(td))
            gf.progress = mock.MagicMock()
            store = mock.MagicMock()
            store.retrieve.return_value = []
            gf._lessons = store
            ap = mock.MagicMock()
            ap._build_harness.side_effect = KeyError(slice(None, 4, None))
            role = mock.Mock(role="qa", turns=1, tools=[], forbidden=(), prompt="")
            role.name = "qa"          # `name=` on Mock() sets the repr, not the attribute
            feature = Feature(id="f1", title="T", detail="", acceptance="",
                              verify="godot_cli_test", priority="1", origin="test")
            out = FeatureOutcome(seq=0, feature_id=feature.id, title=feature.title)
            gf._run_role(ap, feature, "seed", role, out)
            kinds = [c.kwargs.get("kind") for c in store.note.call_args_list]
            self.assertIn("role-crash", kinds,
                          "the loop records its own crash as something to learn from")
            summary = " ".join(str(c.kwargs.get("summary", "")) for c in store.note.call_args_list)
            self.assertIn("KeyError", summary, "what it learned must name the exception")


class ProducerParityTests(unittest.TestCase):
    """AGENTS rule 21: a name a reader asks for is checked against the producer that writes it.

    Both halves of the 2026-12-06 failure were name bugs. `brief_block` sliced `post` as a list while
    the author had written an object; the frame contract was authored under `budget` and read back
    under `perf`, so a default scored in its place. A typo in an accessor name is the same bug wearing
    a coat: `spec("ligthting")` returns `{}` and the scene goes out unlit, silently.
    """

    #: Files allowed to hold a bible field without going through `entries()`/`spec()` — the document
    #: itself, which defines them, and nothing else.
    DEFENDERS = ("core/art_direction.py",)

    def test_every_accessor_name_is_a_field_the_producer_can_fill(self):
        from gamebuilder.core import art_direction as ad

        known = set(ad.ArtBible.__dataclass_fields__)
        root = Path(__file__).resolve().parents[1] / "gamebuilder"
        asked: set[tuple[str, str]] = set()
        for py in root.rglob("*.py"):
            for m in re.finditer(r'\.(?:spec|entries)\("([a-z_]+)"\)', py.read_text(encoding="utf-8")):
                asked.add((py.name, m.group(1)))
        self.assertTrue(asked, "the scan found no accessor calls — the pattern went stale")
        unknown = sorted(f"{f}: {n}" for f, n in asked if n not in known)
        self.assertFalse(unknown, f"accessors asking for fields nobody produces: {unknown}")

    def test_no_other_module_touches_a_bibles_fields_directly(self):
        root = Path(__file__).resolve().parents[1] / "gamebuilder"
        fields = "|".join(("palette", "post", "materials", "lighting", "camera", "feel", "perf",
                           "assets", "readability", "references"))
        offenders = []
        for py in root.rglob("*.py"):
            if any(py.name in d for d in self.DEFENDERS):
                continue
            text = py.read_text(encoding="utf-8")
            for m in re.finditer(rf"\b(?:bible|b)\.({fields})\b", text):
                offenders.append(f"{py.name}: bible.{m.group(1)}")
        self.assertFalse(offenders, f"producer-blind reads, each a KeyError waiting on a model: "
                                    f"{sorted(set(offenders))}")

    def test_the_fields_the_loader_translates_are_the_ones_the_writers_emit(self):
        # The designer's vocabulary (`budget`, `background`, key/fill energies) is a producer outside
        # this module: `core/production.py` and the designer's own tool. If one of them renames a key,
        # the alias map must follow, or the frame contract is dropped again and the perf gate silently
        # scores the default.
        from gamebuilder.core import art_direction as ad

        root = Path(__file__).resolve().parents[1] / "gamebuilder"
        emitted: set[str] = set()
        for name in ("core/production.py", "tools/art.py", "core/factory.py"):
            text = (root / name).read_text(encoding="utf-8")
            emitted |= set(re.findall(r'["\'](budget|background|post|materials|lighting|feel|perf)["\']',
                                      text))
        handled = set(ad.PERF_ALIASES) | {"budget", "background"} | set(ad.LIST_FIELDS) \
            | set(ad.MATERIAL_FIELDS) | set(ad.DICT_FIELDS)
        missing = sorted(e for e in emitted if e not in handled
                         and e not in ad.ArtBible.__dataclass_fields__)
        self.assertFalse(missing, f"authored keys no reader handles: {missing}")


if __name__ == "__main__":
    unittest.main()
